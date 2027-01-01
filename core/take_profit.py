from abc import ABC, abstractmethod
import math
import numpy as np
import pandas as pd
from loguru import logger
from typing import Optional, Dict, Any
from core.services.enhanced_indicator_service import EnhancedIndicatorService
from core.utils.data_standardizer import DataStandardizer

class TakeProfitStrategy(ABC):
    """止盈策略抽象基类"""
    
    def __init__(self, name: str):
        self.name = name
        try:
            from core.containers import get_service_container
            container = get_service_container()
            self._indicator_service = container.resolve(EnhancedIndicatorService)
        except Exception:
            self._indicator_service = EnhancedIndicatorService()
        self._data_standardizer = DataStandardizer()
    
    @abstractmethod
    def calculate_profit_price(self, data: pd.DataFrame, current_price: float, 
                             position_info: Optional[Dict[str, Any]] = None) -> Optional[float]:
        """计算止盈价格; 组件全失败/数据不足返回 None, 不以 0 冒充有效止盈"""
        pass
    
    def get_param(self, key: str, default: Any = None) -> Any:
        """获取参数"""
        return getattr(self, f"_{key}", default)
    
    _ALLOWED_PARAMS = frozenset({
        'atr_period', 'atr_multiplier', 'atr_method', 'ma_period',
        'volatility_period', 'trailing_stop', 'trailing_profit',
        'profit_lock', 'volatility_factor', 'trend_factor', 'market_factor',
        'min_stop_loss', 'max_stop_loss', 'min_take_profit', 'max_take_profit'})

    def set_param(self, key: str, value: Any) -> None:
        # 白名单:内部属性(_indicator_service等)不得经set_param覆写
        if key not in self._ALLOWED_PARAMS or not hasattr(self, f"_{key}"):
            raise ValueError(f'未知参数拒绝假应用: {key}')
        # bool/字符串不得绕过数值校验(止损价曾算出0.0);字符串键仅方法类白名单
        if key.endswith('_method') or key in ('method','mode'):
            if not isinstance(value,str) or value not in ('sma','wilder','ema'): raise ValueError(f'{key}须sma/wilder/ema')
        elif isinstance(value,bool) or not isinstance(value,(int,float)):
            raise ValueError(f'{key}须有限数值')
        if isinstance(value,(int,float)) and not isinstance(value,bool):
            import math
            if not math.isfinite(value): raise ValueError(f'{key}须有限')
            if key.endswith('_period') and (not float(value).is_integer()
                    or not (1 <= float(value) <= 5000)):
                raise ValueError(f'{key}须1..5000整数')
            if 'multiplier' in key and not (0 < float(value) <= 100):
                raise ValueError(f'{key}须(0,100]')
            if any(s in key for s in ('pct','ratio','loss','profit','lock','trailing','factor')) and not (0 < float(value) < 1):
                raise ValueError(f'{key}比例须(0,1)')
        _old = getattr(self, f"_{key}")
        setattr(self, f"_{key}", value)
        _mn, _mx = getattr(self,'_min_take_profit',None), getattr(self,'_max_take_profit',None)
        if _mn is not None and _mx is not None and _mn > _mx:
            setattr(self, f"_{key}", _old)
            raise ValueError('min_take_profit不得大于max_take_profit')

class AdaptiveTakeProfit(TakeProfitStrategy):
    """
    自适应止盈策略
    基于pandas DataFrame的自定义止盈策略
    """

    def __init__(self, params: Optional[Dict[str, Any]] = None):
        super(AdaptiveTakeProfit, self).__init__("AdaptiveTakeProfit")

        # 设置默认参数
        self._atr_period = 14         # ATR周期
        self._atr_multiplier = 2      # ATR倍数
        self._atr_method = "sma"      # ATR计算方法: 'sma'/'wilder'/'ema'
        self._ma_period = 20          # 均线周期
        self._volatility_period = 20  # 波动率计算周期
        self._min_take_profit = 0.02  # 最小止盈比例
        self._max_take_profit = 0.2   # 最大止盈比例
        self._trailing_profit = 0.03  # 跟踪止盈比例
        self._profit_lock = 0.05      # 盈利锁定比例
        self._volatility_factor = 0.5  # 波动率因子
        self._trend_factor = 0.3      # 趋势因子
        self._market_factor = 0.2     # 市场因子

        # R269-D3: 支持参数覆盖 (与 AdaptiveStopLoss/EnhancedMoneyManager 构造对齐)
        if params is not None and not isinstance(params, dict): raise ValueError('params须dict或None')
        if params is not None and isinstance(params, dict):
            for key, value in params.items():
                self.set_param(key, value)
        if self.get_param('min_take_profit') > self.get_param('max_take_profit'):
            raise ValueError('min_take_profit不得大于max_take_profit')

    def calculate_profit_price(self, data: pd.DataFrame, current_price: float, 
                             position_info: Optional[Dict[str, Any]] = None) -> Optional[float]:
        """计算止盈价格; 无有效组件返回 None(调用方降级固定比例)"""
        self.last_components = []
        self.last_degraded = 'calculation_failed'
        try:
            if data is None or data.empty or isinstance(current_price,bool) or not isinstance(current_price,(int,float)) or not math.isfinite(current_price) or current_price <= 0:
                return None
            import copy as _cp
            position_info = _cp.deepcopy(position_info) if isinstance(position_info, dict) else {}

            # 1. 计算技术指标
            atr = self._calculate_atr(data)
            ma = self._calculate_ma(data)
            volatility = self._calculate_volatility(data)
            # 方向由持仓符号定, 不由趋势定 (批次7)
            from core.quant_rules import position_direction
            trend = position_direction(position_info)

            # 2. 计算不同类型的止盈价格
            _had_real_extreme = bool(position_info.get('highest_price') or position_info.get('lowest_price'))
            profits = {
                'atr': self._calculate_atr_profit(current_price, atr, trend),
                'ma': self._calculate_ma_profit(current_price, ma, trend),
                'trailing': self._calculate_trailing_profit(current_price, position_info, trend),
                'volatility': self._calculate_volatility_profit(current_price, volatility, trend),
                'fixed': self._calculate_fixed_profit(current_price, trend)
            }

            def _right_side(v):
                return v is not None and math.isfinite(v) and v>0 and ((v>current_price) if trend>0 else (v<current_price))
            _wrong=[k for k in ('atr','ma','trailing','volatility')
                    if profits.get(k) is not None and math.isfinite(profits[k]) and profits[k]>0 and not _right_side(profits[k])]
            _valid=[k for k in ('atr','ma','trailing','volatility') if _right_side(profits.get(k))]
            for _k in _wrong: profits[_k]=None  # 错边组件剔除,不计有效融合
            _data_driven=[k for k in _valid if k!='trailing']
            _synthetic_trailing = not _had_real_extreme
            self.last_components=_valid
            _deg=(None if _data_driven else
                ('trailing_only_synthetic' if _synthetic_trailing else 'trailing_only'))
            if _wrong:
                _deg=((_deg+';') if _deg else '')+'wrong_side_components:'+','.join(_wrong)
            self.last_degraded=_deg
            # 3. 选择最终的止盈价格
            profit_price = self._select_profit_price(
                current_price, profits, position_info, trend)

            return profit_price

        except Exception as e:
            logger.error(f"止盈价格计算错误: {str(e)}")
            return None

    def _calculate_atr(self, data: pd.DataFrame, method: str = None) -> Optional[float]:
        """
        ATR计算，支持三种平滑方式：
          - 'sma':   简单移动平均SMA（当前默认，与旧版兼容）
          - 'wilder': Wilder平滑（标准ATR，与indicator库JIT版一致）
          - 'ema':    指数移动平均EMA（与indicator库ewm版一致）
        """
        try:
            if method is None:
                method = self.get_param("atr_method", "sma")

            high = data['high'].values
            low = data['low'].values
            close = data['close'].values

            tr = np.maximum(
                high[1:] - low[1:],
                np.maximum(
                    np.abs(high[1:] - close[:-1]),
                    np.abs(low[1:] - close[:-1])
                )
            )

            period = self.get_param("atr_period")
            if len(tr) < period or not np.all(np.isfinite(tr[-period:])):
                return None
            if method == 'wilder':
                atr = self._wilder_atr(tr, period)
            elif method == 'ema':
                atr = self._ema_atr(tr, period)
            else:
                atr = np.mean(tr[-period:])
            return float(atr) if atr is not None and math.isfinite(atr) and atr > 0 else None
        except Exception as e:
            logger.error(f"ATR计算错误: {str(e)}")
            return None

    def _wilder_atr(self, tr: np.ndarray, period: int) -> float:
        tr_series = pd.Series(tr)
        atr = tr_series.iloc[:period].mean()
        for i in range(period, len(tr_series)):
            atr = (atr * (period - 1) + tr_series.iloc[i]) / period
        return atr

    def _ema_atr(self, tr: np.ndarray, period: int) -> float:
        tr_series = pd.Series(tr)
        return tr_series.ewm(span=period, adjust=False).mean().iloc[-1]

    def _calculate_ma(self, data: pd.DataFrame) -> Optional[float]:
        """计算移动平均; 样本不足/NaN 返回 None"""
        try:
            period = self.get_param("ma_period")
            if len(data) < period:
                return None
            ma = data['close'].rolling(window=period).mean().iloc[-1]
            return float(ma) if ma is not None and math.isfinite(ma) and ma > 0 else None
        except Exception as e:
            logger.error(f"MA计算错误: {str(e)}")
            return None

    def _calculate_volatility(self, data: pd.DataFrame) -> Optional[float]:
        """计算波动率; 样本不足/NaN 返回 None"""
        try:
            period = self.get_param("volatility_period")
            if len(data) <= period:
                return None
            returns = data['close'].pct_change()
            vol = returns.rolling(window=period).std().iloc[-1]
            return float(vol) if vol is not None and math.isfinite(vol) and vol > 0 else None
        except Exception as e:
            logger.error(f"波动率计算错误: {str(e)}")
            return None

    def _calculate_trend(self, data: pd.DataFrame) -> int:
        """计算趋势"""
        try:
            ma = data['close'].rolling(window=self.get_param("ma_period")).mean()
            _last, _ma = data['close'].iloc[-1], ma.iloc[-1]
            if _last is None or _ma is None or not math.isfinite(_last) or not math.isfinite(_ma):
                return None
            return 1 if _last > _ma else -1
        except Exception as e:
            logger.error(f"趋势计算错误: {str(e)}")
            return None  # 失败不返中性0,方向判定不得自相矛盾

    def _calculate_atr_profit(self, price: float, atr: Optional[float], trend: int) -> Optional[float]:
        """计算ATR止盈价格; ATR 无效返回 None 不参与融合"""
        if atr is None or not math.isfinite(atr) or atr <= 0:
            return None
        try:
            profit_distance = atr * self.get_param("atr_multiplier")
            if trend > 0:
                return price + profit_distance
            else:
                return price - profit_distance
        except Exception as e:
            logger.error(f"ATR止盈计算错误: {str(e)}")
            return None

    def _calculate_ma_profit(self, price: float, ma: Optional[float], trend: int) -> Optional[float]:
        """计算均线止盈价格; MA 无效返回 None"""
        if ma is None or not math.isfinite(ma) or ma <= 0:
            return None
        try:
            profit_distance = self.get_param("min_take_profit")
            if trend > 0:
                return ma * (1 + profit_distance)
            else:
                return ma * (1 - profit_distance)
        except Exception as e:
            logger.error(f"均线止盈计算错误: {str(e)}")
            return None

    def _calculate_trailing_profit(self, price: float, position_info: Dict[str, Any], trend: int) -> float:
        """计算跟踪止盈价格"""
        try:
            trailing_pct = self.get_param("trailing_profit")
            if trend > 0:
                highest_price = position_info.get('highest_price', price)
                if price > highest_price:
                    highest_price = price
                    position_info['highest_price'] = highest_price
                return highest_price * (1 - trailing_pct)
            else:
                lowest_price = position_info.get('lowest_price', price)
                if price < lowest_price:
                    lowest_price = price
                    position_info['lowest_price'] = lowest_price
                return lowest_price * (1 + trailing_pct)
        except Exception as e:
            logger.error(f"跟踪止盈计算错误: {str(e)}")
            return None

    def _calculate_volatility_profit(self, price: float, volatility: Optional[float], trend: int = 1) -> Optional[float]:
        """计算波动率止盈价格; 波动率无效返回 None"""
        if volatility is None or not math.isfinite(volatility) or volatility <= 0:
            return None
        try:
            profit_distance = price * volatility * self.get_param("volatility_factor")
            if trend < 0:
                return price - profit_distance
            return price + profit_distance
        except Exception as e:
            logger.error(f"波动率止盈计算错误: {str(e)}")
            return None

    def _calculate_fixed_profit(self, price: float, trend: int = 1) -> float:
        """计算固定止盈价格"""
        try:
            if trend < 0:
                return price * (1 - self.get_param("min_take_profit"))
            return price * (1 + self.get_param("min_take_profit"))
        except Exception as e:
            logger.error(f"固定止盈计算错误: {str(e)}")
            return None

    def _select_profit_price(self, price: float, profits: Dict[str, Optional[float]],
                           position_info: Dict[str, Any], trend: int) -> Optional[float]:
        """选择最终的止盈价格; 失败组件剔除, 全失败返回 None,
        不再以 0 参与 min 后被钳成最宽止盈冒充自适应结果"""
        try:
            if trend == 0:
                return None  # 方向未评估不按多头出止盈价
            entry_price = position_info.get('entry_price', price)
            if not entry_price or not math.isfinite(entry_price) or entry_price <= 0:
                entry_price = price
            valid = [float(v) for k in ('atr', 'ma', 'trailing', 'volatility')
                     if (v := profits.get(k)) is not None and math.isfinite(v) and v > 0]
            if not valid:
                return None
            profit_price = max(valid) if trend > 0 else min(valid)

            if trend < 0:
                min_profit = price * (1 - self.get_param("max_take_profit"))
                max_profit = price * (1 - self.get_param("min_take_profit"))
            else:
                min_profit = price * (1 + self.get_param("min_take_profit"))
                max_profit = price * (1 + self.get_param("max_take_profit"))
            profit_price = min(max_profit, max(profit_price, min_profit))

            if trend < 0:
                if price < entry_price:
                    profit_ratio = (entry_price - price) / entry_price
                    if profit_ratio > self.get_param("profit_lock"):
                        lock_price = entry_price * (1 - self.get_param("profit_lock"))
                        profit_price = min(profit_price, lock_price)
            else:
                if price > entry_price:
                    profit_ratio = (price - entry_price) / entry_price
                    if profit_ratio > self.get_param("profit_lock"):
                        lock_price = entry_price * (1 + self.get_param("profit_lock"))
                        profit_price = max(profit_price, lock_price)

            # wrong-side:止盈位不得越过现价到错误侧(会立即假触发)
            if trend < 0 and profit_price >= price:
                profit_price = price * (1 - self.get_param("min_take_profit"))
            elif trend > 0 and profit_price <= price:
                profit_price = price * (1 + self.get_param("min_take_profit"))
            return profit_price

        except Exception as e:
            logger.error(f"选择止盈价格错误: {str(e)}")
            return None
