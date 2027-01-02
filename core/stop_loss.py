from abc import ABC, abstractmethod
import math
import numpy as np
import pandas as pd
from loguru import logger
from typing import Optional, Dict, Any, Tuple
from core.services.enhanced_indicator_service import EnhancedIndicatorService
from core.utils.data_standardizer import DataStandardizer

class StopLossStrategy(ABC):
    """止损策略抽象基类"""
    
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
    def calculate_stop_price(self, data: pd.DataFrame, current_price: float,
                           position_info: Optional[Dict[str, Any]] = None) -> Optional[float]:
        """计算止损价格; 组件全失败/数据不足返回 None, 不以 0 冒充有效止损"""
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
        _mn, _mx = getattr(self,'_min_stop_loss',None), getattr(self,'_max_stop_loss',None)
        if _mn is not None and _mx is not None and _mn > _mx:
            setattr(self, f"_{key}", _old)
            raise ValueError('min_stop_loss不得大于max_stop_loss')

class AdaptiveStopLoss(StopLossStrategy):
    """
    自适应止损策略
    基于技术指标和风险控制的智能止损系统
    """

    def __init__(self, params=None):
        super(AdaptiveStopLoss, self).__init__("AdaptiveStopLoss")

        # 设置默认参数
        self._atr_period = 14         # ATR周期
        self._atr_multiplier = 2      # ATR倍数
        self._atr_method = 'sma'      # ATR计算方法: 'sma'/'wilder'/'ema'
        self._ma_period = 20          # 均线周期
        self._volatility_period = 20  # 波动率计算周期
        self._min_stop_loss = 0.02    # 最小止损比例
        self._max_stop_loss = 0.1     # 最大止损比例
        self._trailing_stop = 0.03    # 跟踪止损比例
        self._profit_lock = 0.05      # 盈利锁定比例
        self._volatility_factor = 0.5  # 波动率因子
        self._trend_factor = 0.3      # 趋势因子
        self._market_factor = 0.2     # 市场因子

        if params is not None and not isinstance(params, dict): raise ValueError('params须dict或None')
        if params is not None and isinstance(params, dict):
            for key, value in params.items():
                self.set_param(key, value)
        if self._min_stop_loss > self._max_stop_loss:
            raise ValueError('min_stop_loss不得大于max_stop_loss')

        # 初始化持仓信息
        self.positions = {}  # 记录每个持仓的止损信息

    def calculate_stop_price(self, data: pd.DataFrame, current_price: float,
                           position_info: Optional[Dict[str, Any]] = None) -> Optional[float]:
        """计算止损价格; 无有效组件返回 None(调用方降级固定比例)"""
        try:
            # 1. 检查数据有效性:直调最低校验(身份/时间/方向/OHLC),
            # 不借错票/未来/乱序K线或平仓方向算止损
            self.last_degraded = None; self.last_components = []
            if data is None or not hasattr(data, 'columns') or data.empty or isinstance(current_price,bool) or not isinstance(current_price,(int,float)) or not math.isfinite(current_price) or current_price <= 0:
                self.last_degraded = 'invalid_input'
                return None
            if position_info is not None and not isinstance(position_info, dict):
                self.last_degraded = 'position_info_not_dict'
                return None
            _pos_raw = position_info or {}
            # 方向:显式持仓量为0/bool/冲突=未评估拒绝,不默认多头
            _qty_keys = [k for k in ('position','quantity','qty','shares','volume')
                         if _pos_raw.get(k) is not None]
            if _qty_keys:
                for _k in _qty_keys:
                    _v = _pos_raw.get(_k)
                    if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                            or not math.isfinite(float(_v)) or float(_v) == 0:
                        self.last_degraded = 'invalid_position_direction'
                        return None
            for _k in ('entry_price','highest_price','lowest_price'):
                _v = _pos_raw.get(_k)
                if _v is not None and (isinstance(_v, bool)
                        or not isinstance(_v, (int, float))
                        or not math.isfinite(float(_v)) or float(_v) <= 0):
                    self.last_degraded = f'invalid_{_k}'
                    return None
            # 身份:数据身份列须单值字符串,与position_info标的互核
            # 重复守卫列(iter218):两个 code 列时 data['code'] 变
            # DataFrame,list() 取到列名冒充身份绕互核,入口拒绝
            if data.columns.has_duplicates:
                _dup = {c for c in data.columns[data.columns.duplicated()]}
                if _dup & {'code', 'symbol', 'stock_code', 'ts_code',
                           'date', 'datetime', 'trade_date', 'timestamp',
                           'time', 'open', 'high', 'low', 'close'}:
                    self.last_degraded = 'kdata_duplicate_columns'
                    return None
            _data_ids = []
            for _idc in ('code','symbol','stock_code','ts_code'):
                if _idc in data.columns:
                    _raw = list(data[_idc])
                    from core.symbol_identity import is_valid_identity_value as _iiv_sl
                    if any(not _iiv_sl(v) for v in _raw):
                        self.last_degraded = 'kdata_identity_type_invalid'
                        return None
                    _vals = {v.strip().upper() for v in _raw}
                    if len(_vals) != 1:
                        self.last_degraded = 'kdata_multi_symbol'
                        return None
                    _data_ids.extend(_vals)
            _pos_ids = [_pos_raw.get(k) for k in ('symbol','stock_code','code','ts_code')
                        if _pos_raw.get(k) is not None]
            from core.symbol_identity import is_valid_identity_value as _iiv_pos
            if _pos_ids and any(not _iiv_pos(v) for v in _pos_ids):
                self.last_degraded = 'position_identity_type_invalid'
                return None
            # 身份全列两两互核:数据身份列之间、持仓身份列之间、数据
            # 与持仓之间任一冲突拒绝(position 无 symbol 时数据
            # code=600000.SH 与 symbol=000001.SZ 并存不得照算)
            _all_ids = list(_data_ids) + [str(v) for v in _pos_ids]
            if len(_all_ids) > 1:
                from core.symbol_identity import symbols_match as _sm_sl
                if any(not _sm_sl(_all_ids[_i], _all_ids[_j])
                       for _i in range(len(_all_ids))
                       for _j in range(_i + 1, len(_all_ids))):
                    self.last_degraded = 'symbol_mismatch'
                    return None
            _last_bar_times = []  # iter213陈旧门:末根时刻收集
            # 时间轴:存在则须单调无重复不未来(tz统一比较)
            for _tc in ('date','datetime','trade_date','timestamp','time'):
                if _tc in data.columns:
                    try:
                        _ax = pd.DatetimeIndex(pd.to_datetime(data[_tc], errors='coerce'))
                    except Exception:
                        self.last_degraded = f'kdata_time_invalid:{_tc}'
                        return None
                    if _ax.isna().any() or _ax.duplicated().any() \
                            or not _ax.is_monotonic_increasing:
                        self.last_degraded = f'kdata_time_invalid:{_tc}'
                        return None
                    _now = pd.Timestamp.now(tz=_ax.tz) if _ax.tz is not None else pd.Timestamp.now()
                    from core.future_gate import axis_has_future as _ahf
                    if _ahf(_ax):
                        self.last_degraded = f'kdata_time_future:{_tc}'
                        return None
                    if len(_ax):
                        _last_bar_times.append((_ax[-1], _now))
            if isinstance(data.index, pd.DatetimeIndex):
                if data.index.isna().any() or data.index.duplicated().any() \
                        or not data.index.is_monotonic_increasing:
                    self.last_degraded = 'kdata_index_time_invalid'
                    return None
                _now_idx = (pd.Timestamp.now(tz=data.index.tz)
                            if data.index.tz is not None
                            else pd.Timestamp.now())
                from core.future_gate import axis_has_future as _ahf_idx
                if _ahf_idx(data.index):
                    self.last_degraded = 'kdata_index_time_future'
                    return None
                if len(data.index):
                    _last_bar_times.append((data.index[-1], _now_idx))
            # OHLC全行有限正数且一致,坏价不进ATR/MA融合
            if not all(c in data.columns for c in ('high','low','close')):
                self.last_degraded = 'kdata_ohlc_missing'
                return None
            _num = {}
            for _c in ('open','high','low','close'):
                if _c not in data.columns:
                    continue
                if data[_c].dtype == bool or (data[_c].dtype == object
                        and data[_c].map(lambda v: isinstance(v, bool)).any()):
                    self.last_degraded = 'kdata_price_bool'
                    return None
                _v = pd.to_numeric(data[_c], errors='coerce')
                if not bool((_v.notna() & np.isfinite(_v) & (_v > 0)).all()):
                    self.last_degraded = 'kdata_price_invalid'
                    return None
                _num[_c] = _v
            if bool(((_num['high'] < _num['low']) | (_num['close'] > _num['high'])
                     | (_num['close'] < _num['low'])).any()):
                self.last_degraded = 'kdata_ohlc_inconsistent'
                return None
            # 缺身份/时间轴披露降级(不冒充已核身份的自适应融合);
            # 现价与末根 close 脱节(>5倍/<1/5,错票/复权口径混杂)
            # 拒绝融合,2~5倍披露降级
            _missing = []
            if not _all_ids:
                _missing.append('identity_missing')
            if not any(_tc in data.columns for _tc in
                       ('date', 'datetime', 'trade_date', 'timestamp', 'time')) \
                    and not isinstance(data.index, pd.DatetimeIndex):
                _missing.append('time_axis_missing')
            # iter213:末根>10天陈旧K线仍出价但标kdata_stale,
            # 不冒充新鲜数据融合(2015年数据degraded=None假新鲜)
            if any((_now_t - _last_t) > pd.Timedelta(days=10)
                   for _last_t, _now_t in _last_bar_times):
                _missing.append('kdata_stale')
            _last_close = float(_num['close'].iloc[-1])
            _ratio = float(current_price) / _last_close if _last_close > 0 else 0.0
            if not (0.2 <= _ratio <= 5.0):
                self.last_degraded = (
                    f'current_price_disconnected_from_close:ratio={_ratio:.4g}')
                self.last_components = []
                return None
            if not (0.5 <= _ratio <= 2.0):
                _missing.append('current_price_deviates_from_close')

            # 2. 获取或初始化持仓信息(深拷贝,不改写调用方dict防跨账户串最高价)
            import copy as _cp
            position = _cp.deepcopy(position_info) if isinstance(position_info, dict) else {}

            # 3. 计算技术指标
            atr = self._calculate_atr(data)
            ma = self._calculate_ma(data)
            volatility = self._calculate_volatility(data)
            # 方向由持仓符号定, 不由趋势定 (批次7)
            from core.quant_rules import position_direction
            trend = position_direction(position)
            if trend == 0:
                # 显式 flat/零量/方向冲突:空仓无止损方向,拒绝
                # 按默认多头算止损(迭代215)
                self.last_degraded = 'invalid_position_direction'
                self.last_components = []
                return None

            # 4. 计算不同类型的止损价格
            _had_real_extreme = bool(position.get('highest_price') or position.get('lowest_price'))
            stops = {
                'atr': self._calculate_atr_stop(current_price, atr, trend),
                'ma': self._calculate_ma_stop(current_price, ma),
                'trailing': self._calculate_trailing_stop(current_price, position, trend),
                'volatility': self._calculate_volatility_stop(current_price, volatility, trend),
                'fixed': self._calculate_fixed_stop(current_price, trend)
            }

            # 组件可用性披露: trailing 现价自填最高价属合成, 数据驱动组件
            # (atr/ma/volatility) 全失败时不得冒充自适应融合
            def _right_side(v):
                return v is not None and math.isfinite(v) and v>0 and ((trend>0 and v<current_price) or (trend<0 and v>current_price))
            _all=[k for k in ('atr','ma','trailing','volatility')
                    if stops.get(k) is not None and math.isfinite(stops[k]) and stops[k]>0]
            _valid=[k for k in _all if _right_side(stops[k])]
            _wrong=[k for k in _all if k not in _valid]
            _data_driven=[k for k in _valid if k!='trailing']
            _synthetic_trailing = not _had_real_extreme
            self.last_components=_valid
            _deg_parts = []
            if _wrong:
                _deg_parts.append('wrong_side_component_dropped:'+','.join(_wrong))
            if not _data_driven:
                _deg_parts.append('trailing_only_synthetic'
                                  if _synthetic_trailing else 'trailing_only')
            _deg_parts.extend(_missing)
            self.last_degraded = ';'.join(_deg_parts) or None
            # 5. 选择最终的止损价格
            stop_price = self._select_stop_price(current_price, stops, position, trend)
            if stop_price is None:
                return None

            # 6. 更新持仓信息
            self._update_position_info(current_price, stop_price, position)

            return stop_price

        except Exception as e:
            logger.error(f"止损价格计算错误: {str(e)}")
            self.last_components=[]; self.last_degraded='calculation_failed'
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
        """计算移动平均; 样本不足/NaN 返回 None 不冒充 0 价"""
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

    def _get_position_info(self, position_key: str) -> Dict[str, Any]:
        """获取持仓信息"""
        try:
            if position_key not in self.positions:
                self.positions[position_key] = {
                    'entry_price': 0.0,
                    'highest_price': 0.0,
                    'lowest_price': 0.0,
                    'last_stop_price': 0.0,
                    'last_update': None
                }

            return __import__('copy').deepcopy(self.positions[position_key])

        except Exception as e:
            logger.error(f"获取持仓信息错误: {str(e)}")
            self.last_position_info_error = str(e)
            return {}

    def _calculate_atr_stop(self, price: float, atr: Optional[float], trend: int) -> Optional[float]:
        """计算ATR止损价格; ATR 无效返回 None 不参与融合"""
        if atr is None or not math.isfinite(atr) or atr <= 0:
            return None
        try:
            stop_distance = atr * self.get_param("atr_multiplier")
            if trend > 0:
                return price - stop_distance
            else:
                return price + stop_distance
        except Exception as e:
            logger.error(f"ATR止损计算错误: {str(e)}")
            return None

    def _calculate_ma_stop(self, price: float, ma: Optional[float]) -> Optional[float]:
        """计算均线止损价格; MA 无效返回 None"""
        if ma is None or not math.isfinite(ma) or ma <= 0:
            return None
        try:
            return float(ma)
        except Exception as e:
            logger.error(f"均线止损计算错误: {str(e)}")
            return None

    def _calculate_trailing_stop(self, price: float, position: Dict[str, Any], trend: int = 1) -> float:
        """计算跟踪止损价格"""
        try:
            if trend < 0:
                if price < position.get('lowest_price', price):
                    position['lowest_price'] = price
                lowest_price = position.get('lowest_price', price)
                stop_distance = lowest_price * self.get_param("trailing_stop")
                return lowest_price + stop_distance
            if price > position.get('highest_price', price):
                position['highest_price'] = price
            highest_price = position.get('highest_price', price)
            stop_distance = highest_price * self.get_param("trailing_stop")
            return highest_price - stop_distance

        except Exception as e:
            logger.error(f"跟踪止损计算错误: {str(e)}")
            return None

    def _calculate_volatility_stop(self, price: float, volatility: Optional[float], trend: int = 1) -> Optional[float]:
        """计算波动率止损价格; 波动率无效返回 None"""
        if volatility is None or not math.isfinite(volatility) or volatility <= 0:
            return None
        try:
            stop_distance = price * volatility * self.get_param("volatility_factor")
            if trend < 0:
                return price + stop_distance
            return price - stop_distance
        except Exception as e:
            logger.error(f"波动率止损计算错误: {str(e)}")
            return None

    def _calculate_fixed_stop(self, price: float, trend: int = 1) -> float:
        """计算固定止损价格"""
        try:
            if trend < 0:
                return price * (1 + self.get_param("min_stop_loss"))
            return price * (1 - self.get_param("min_stop_loss"))
        except Exception as e:
            logger.error(f"固定止损计算错误: {str(e)}")
            return None

    def _select_stop_price(self, price: float, stops: Dict[str, Optional[float]],
                          position: Dict[str, Any], trend: int) -> Optional[float]:
        """选择最终的止损价格; 失败组件(None/非有限/<=0)剔除, 全失败返回 None,
        不再以 0 参与 min 后被钳成最宽止损冒充自适应结果"""
        try:
            valid = [float(v) for k in ('atr', 'ma', 'trailing', 'volatility')
                     if (v := stops.get(k)) is not None and math.isfinite(v) and v > 0
                     and ((trend > 0 and v < price) or (trend < 0 and v > price))]
            if not valid:
                return None
            stop_price = min(valid) if trend > 0 else max(valid)

            if trend < 0:
                min_stop = price * (1 + self.get_param("min_stop_loss"))
                max_stop = price * (1 + self.get_param("max_stop_loss"))
            else:
                min_stop = price * (1 - self.get_param("max_stop_loss"))
                max_stop = price * (1 - self.get_param("min_stop_loss"))
            stop_price = max(min_stop, min(stop_price, max_stop))

            entry_price = position.get('entry_price', price)
            if not entry_price or not math.isfinite(entry_price) or entry_price <= 0:
                entry_price = price
            if trend < 0:
                if price < entry_price:
                    profit_ratio = (entry_price - price) / entry_price
                    if profit_ratio > self.get_param("profit_lock"):
                        lock_price = entry_price * (1 - self.get_param("profit_lock"))
                        stop_price = min(stop_price, lock_price)  # 空头收紧取min
            else:
                if price > entry_price:
                    profit_ratio = (price - entry_price) / entry_price
                    if profit_ratio > self.get_param("profit_lock"):
                        lock_price = entry_price * (1 + self.get_param("profit_lock"))
                        stop_price = max(stop_price, lock_price)

            return stop_price

        except Exception as e:
            logger.error(f"选择止损价格错误: {str(e)}")
            return None

    def _update_position_info(self, current_price: float, stop_price: float, 
                            position: Dict[str, Any]) -> None:
        """更新持仓信息"""
        try:
            if not position.get('entry_price'):
                position['entry_price'] = current_price
                position['highest_price'] = current_price
                position['lowest_price'] = current_price

            position['last_stop_price'] = stop_price

            if current_price > position.get('highest_price', current_price):
                position['highest_price'] = current_price
            if current_price < position.get('lowest_price', current_price):
                position['lowest_price'] = current_price

        except Exception as e:
            logger.error(f"更新持仓信息错误: {str(e)}")
