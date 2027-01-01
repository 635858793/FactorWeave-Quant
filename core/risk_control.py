import math
import numpy as np
import pandas as pd
from typing import Dict, List, Optional, Tuple
from datetime import datetime
from loguru import logger

class RiskControlStrategy:
    _PARAM_KEYS = frozenset({'stop_loss_pct', 'take_profit_pct'})

    @classmethod
    def _validate_params(cls, params):
        if params is not None and not isinstance(params, dict):
            raise ValueError('RiskControlStrategy params须dict或None')
        _params = params or {}
        _unknown = set(_params) - cls._PARAM_KEYS
        if _unknown:
            raise ValueError(f'RiskControlStrategy未知参数拒绝假应用: {_unknown}')
        for _k in cls._PARAM_KEYS:
            if _k in _params:
                _v = _params[_k]
                if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                        or not math.isfinite(_v) or not (0 < _v < 1):
                    raise ValueError(f'{_k}须(0,1)有限数值: {_v!r}')
        return _params

    def __init__(self, params: Optional[Dict] = None):
        # 深拷贝:构造后外部改原 dict 不得绕校验改止损比例
        import copy as _copy
        self.params = _copy.deepcopy(self._validate_params(params))
        self.last_degraded = None
        self.degraded = False
        self.risk_budget = {}  # 风险预算分配
        self.position_limits = {}  # 持仓限制
        self.hedge_positions = {}  # 对冲头寸
        self.stop_loss_levels = {}  # 止损水平
        self.take_profit_levels = {}  # 止盈水平 (R270: 对称于止损)
        self.risk_metrics_history = []  # 风险指标历史

    def set_params(self, params):
        """受控 setter:校验+深拷贝,坏值抛错不静默吞。"""
        import copy as _copy
        self.params = _copy.deepcopy(self._validate_params(params))
        self.last_degraded = None
        self.degraded = False
        return True

    def _validated_pct(self, key, default=0.05):
        """使用前校验:params 被直接改坏时披露 degraded 并抛错,
        不得吞成 10% 兜底冒充已按配置止损。"""
        try:
            _params = self._validate_params(self.params)
        except ValueError:
            self.last_degraded = f'invalid_params:{key}'
            self.degraded = True
            raise
        return float(_params.get(key, default))

    @staticmethod
    def _market_risk(risk_metrics):
        if not isinstance(risk_metrics, dict):
            return {}
        _mr = risk_metrics.get('market_risk', {})
        return _mr if isinstance(_mr, dict) else {}

    def _level_key(self, asset, position, account_id=None, entry_price=None):
        _dir = 'long' if position > 0 else 'short' if position < 0 else 'flat'
        return ('' if account_id is None else str(account_id), str(asset), _dir,
                round(float(entry_price), 8) if entry_price else None)

    @staticmethod
    def _put_level(table, key, value):
        if key not in table and len(table) >= 4096:
            table.pop(next(iter(table)), None)
        table[key] = value

    def calculate_stop_loss(self, asset: str, price: float,
                            position: float, risk_metrics: Dict, account_id=None) -> float:
        """计算动态止损水平"""
        self._validated_pct('stop_loss_pct', 0.05)  # 坏参数抛错,不进10%兜底
        self.last_degraded = None; self.degraded = False
        try:
            if isinstance(price,bool) or isinstance(position,bool) or not math.isfinite(price) or not math.isfinite(position) or price <= 0:
                raise ValueError(f"止损入参非法 price={price!r} position={position!r}")
            market_risk = self._market_risk(risk_metrics)
            volatility = market_risk.get('volatility')
            beta = market_risk.get('beta')
            if not (isinstance(volatility, (int, float)) and not isinstance(volatility,bool) and math.isfinite(volatility)
                    and volatility >= 0 and isinstance(beta, (int, float)) and not isinstance(beta,bool)
                    and math.isfinite(beta)):
                self.last_degraded = 'risk_metrics_missing_conservative_pct'
                self.degraded = True
                # 风险指标缺失不假设中性:按5%保守止损(与触发兜底同口径)
                _pct = self._validated_pct('stop_loss_pct', 0.05)
                base_stop = price * (1-_pct) if position > 0 else price * (1+_pct) if position < 0 else price
                if position != 0: self._put_level(self.stop_loss_levels, self._level_key(asset, position, account_id, price), base_stop)
                return base_stop
            if position > 0:
                base_stop = max(price * (1 - volatility * abs(beta)), price * 0.80)
            elif position < 0:
                base_stop = min(price * (1 + volatility * abs(beta)), price * 1.20)
            else:
                base_stop = price

            # 方向由持仓符号定: 调整作用于止损距离, 不得把止损价
            # 推过现价到错误一侧 (旧版统一乘系数, 空头熊市反而放宽)
            direction = 1 if position > 0 else -1 if position < 0 else 0
            if direction:
                distance = abs(price - base_stop)
                _limit = self.position_limits.get(asset, 1.0)
                position_ratio = (abs(position) / _limit
                                  if isinstance(_limit, (int, float))
                                  and math.isfinite(_limit) and _limit > 0 else 1.0)
                if position_ratio > 0.8:
                    distance *= 0.8  # 重仓收紧止损距离
                market_regime = self._detect_market_regime(risk_metrics)
                # 逆势持仓收紧: 多头遇熊 / 空头遇牛
                if market_regime == 'unknown' or \
                        (direction > 0 and market_regime == 'bear') or \
                        (direction < 0 and market_regime == 'bull'):
                    distance *= 0.8  # 状态未知按逆势收紧,不假设中性
                distance = max(distance, price * 0.01)  # 距离地板1%,防零距离入场即触发
                base_stop = price - direction * distance

            if position != 0: self._put_level(self.stop_loss_levels, self._level_key(asset, position, account_id, price), base_stop)

            return base_stop

        except Exception as e:
            self.last_degraded = f'stop_loss_fallback:{type(e).__name__}'
            self.degraded = True
            logger.error(f"计算止损水平时出错: {str(e)}")
            if isinstance(price,bool) or not isinstance(price,(int,float)) or not math.isfinite(price) or price <= 0:
                raise
            return price * 1.1 if (isinstance(position,(int,float)) and not isinstance(position,bool) and math.isfinite(position) and position < 0) else price * 0.9

    def calculate_take_profit(self, asset: str, price: float,
                              position: float, risk_metrics: Dict, account_id=None) -> float:
        """计算动态止盈水平 (R270: 对称于 calculate_stop_loss)"""
        self._validated_pct('take_profit_pct', 0.05)
        self.last_degraded = None; self.degraded = False
        try:
            if isinstance(price,bool) or isinstance(position,bool) or not math.isfinite(price) or not math.isfinite(position) or price <= 0:
                raise ValueError(f"止盈入参非法 price={price!r} position={position!r}")
            market_risk = self._market_risk(risk_metrics)
            volatility = market_risk.get('volatility')
            beta = market_risk.get('beta')
            if not (isinstance(volatility, (int, float)) and not isinstance(volatility,bool) and math.isfinite(volatility)
                    and volatility >= 0 and isinstance(beta, (int, float)) and not isinstance(beta,bool)
                    and math.isfinite(beta)):
                self.last_degraded = 'risk_metrics_missing_conservative_pct'
                self.degraded = True
                _pct = self._validated_pct('take_profit_pct', 0.05)
                base_tp = price * (1+_pct) if position > 0 else price * (1-_pct) if position < 0 else price
                if position != 0: self._put_level(self.take_profit_levels, self._level_key(asset, position, account_id, price), base_tp)
                return base_tp
            if position > 0:
                base_tp = min(price * (1 + volatility * abs(beta)), price * 1.20)
            elif position < 0:
                base_tp = max(price * (1 - volatility * abs(beta)), price * 0.80)
            else:
                base_tp = price

            direction = 1 if position > 0 else -1 if position < 0 else 0
            if direction:
                distance = abs(base_tp - price)
                market_regime = self._detect_market_regime(risk_metrics)
                if (direction > 0 and market_regime == 'bull') or \
                        (direction < 0 and market_regime == 'bear'):
                    distance *= 1.05  # 顺势放宽止盈距离
                distance = max(distance, price * 0.01)
                base_tp = price + direction * distance

            if position != 0: self._put_level(self.take_profit_levels, self._level_key(asset, position, account_id, price), base_tp)

            return base_tp

        except Exception as e:
            self.last_degraded = f'take_profit_fallback:{type(e).__name__}'
            self.degraded = True
            logger.error(f"计算止盈水平时出错: {str(e)}")
            if isinstance(price,bool) or not isinstance(price,(int,float)) or not math.isfinite(price) or price <= 0:
                raise
            return price * 0.9 if (isinstance(position,(int,float)) and not isinstance(position,bool) and math.isfinite(position) and position < 0) else price * 1.1

    def check_stop_loss_trigger(self, asset: str, position: float,
                                 entry_price: float, current_price: float,
                                 current_time: Optional[datetime] = None, account_id=None) -> Tuple[bool, str]:
        """
        检查是否触发止损（供回测与实盘共同使用）

        Args:
            asset: 资产标识
            position: 当前持仓（正=多头，负=空头）
            entry_price: 入场价格
            current_price: 当前价格
            current_time: 当前时间（可选）

        Returns:
            Tuple[bool, str]: (是否触发止损, 触发原因)
        """
        try:
            if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) for v in (position, entry_price, current_price)):
                return True, "入参非有限,按触发处理需人工核查"
            if position == 0:
                return False, ""
            if entry_price <= 0 or current_price <= 0:
                return True, "价格非正未知,按触发处理需人工核查"

            stop_price = self.stop_loss_levels.get(self._level_key(asset, position, account_id, entry_price))
            if stop_price is None or not math.isfinite(stop_price) or stop_price <= 0 or (position > 0 and stop_price >= entry_price) or (position < 0 and stop_price <= entry_price):
                # R269-D3: 防御兜底 —— 无填充止损水平时按固定比例降级
                # (多头 -5% / 空头 +5%), 消除"空 level 恒放行"空转 (原 :163-165 直接放行)。
                # 注: 动态止损价由 order_executor._fill_stop_loss_level 正常路径填充。
                self.last_degraded = 'stop_loss_level_missing_fixed_5pct'
                self.degraded = True
                stop_price = entry_price * (1 - 0.05) if position > 0 else entry_price * (1 + 0.05)

            if position > 0:
                if current_price <= stop_price:
                    loss_pct = (current_price - entry_price) / entry_price
                    return True, f"多头止损触发: 当前价{current_price:.4f} <= 止损价{stop_price:.4f} ({loss_pct:.2%})"
            elif position < 0:
                if current_price >= stop_price:
                    loss_pct = (entry_price - current_price) / entry_price
                    return True, f"空头止损触发: 当前价{current_price:.4f} >= 止损价{stop_price:.4f} ({loss_pct:.2%})"

            return False, ""

        except Exception as e:
            # fail-closed: 检查异常按已触发处置 (拦开仓; 平仓走豁免通道不经此)
            logger.error(f"检查止损触发时出错: {str(e)}")
            return True, f"止损检查异常(fail-closed): {str(e)}"

    def check_take_profit_trigger(self, asset: str, position: float,
                                  entry_price: float, current_price: float,
                                  current_time: Optional[datetime] = None, account_id=None) -> Tuple[bool, str]:
        """
        检查是否触发止盈 (R270: 对称于 check_stop_loss_trigger)

        语义: 已有持仓时, 现价已达止盈目标价 → 应止盈出场而非继续追价开仓,
        触发则拒绝该订单。无填充止盈水平时按固定比例兜底 (+5%/-5%)。

        Returns:
            Tuple[bool, str]: (是否触发止盈, 触发原因)
        """
        try:
            if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) for v in (position, entry_price, current_price)):
                return True, "入参非有限,按触发处理需人工核查"
            if position == 0:
                return False, ""
            if entry_price <= 0 or current_price <= 0:
                return True, "价格非正未知,按触发处理需人工核查"

            tp_price = self.take_profit_levels.get(self._level_key(asset, position, account_id, entry_price))
            if tp_price is None or not math.isfinite(tp_price) or tp_price <= 0 or (position > 0 and tp_price <= entry_price) or (position < 0 and tp_price >= entry_price):
                # 无填充止盈水平时固定比例兜底 (多头 +5% / 空头 -5%)
                self.last_degraded = 'take_profit_level_missing_fixed_5pct'
                self.degraded = True
                tp_price = entry_price * (1 + 0.05) if position > 0 else entry_price * (1 - 0.05)

            if position > 0:
                if current_price >= tp_price:
                    gain_pct = (current_price - entry_price) / entry_price
                    return True, f"多头止盈触发: 当前价{current_price:.4f} >= 止盈价{tp_price:.4f} ({gain_pct:.2%})"
            elif position < 0:
                if current_price <= tp_price:
                    gain_pct = (entry_price - current_price) / entry_price
                    return True, f"空头止盈触发: 当前价{current_price:.4f} <= 止盈价{tp_price:.4f} ({gain_pct:.2%})"

            return False, ""

        except Exception as e:
            logger.error(f"检查止盈触发时出错: {str(e)}")
            return True, f"止盈检查异常(fail-closed): {str(e)}"

    def set_stop_loss_level(self, asset, position, entry_price, level, account_id=None):
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
               for v in (position, entry_price, level)):
            return False
        if position == 0 or entry_price <= 0 or level <= 0:
            return False
        if (position > 0 and level >= entry_price) or (position < 0 and level <= entry_price):
            return False
        self._put_level(self.stop_loss_levels, self._level_key(asset, position, account_id, entry_price), float(level))
        return True

    def set_take_profit_level(self, asset, position, entry_price, level, account_id=None):
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
               for v in (position, entry_price, level)):
            return False
        if position == 0 or entry_price <= 0 or level <= 0:
            return False
        if (position > 0 and level <= entry_price) or (position < 0 and level >= entry_price):
            return False
        self._put_level(self.take_profit_levels, self._level_key(asset, position, account_id, entry_price), float(level))
        return True

    def _detect_market_regime(self, risk_metrics: Dict) -> str:
        """检测市场状态"""
        try:
            market_risk = self._market_risk(risk_metrics)
            beta = market_risk.get('beta')
            volatility = market_risk.get('volatility')
            if not (isinstance(beta, (int, float)) and math.isfinite(beta)
                    and isinstance(volatility, (int, float))
                    and math.isfinite(volatility) and volatility >= 0):
                return 'unknown'  # 缺失/NaN 不假设中性市场

            if beta > 1.2 and volatility > 0.25:
                return 'bear'
            elif beta < 0.8 and volatility < 0.15:
                return 'bull'
            else:
                return 'neutral'

        except Exception as e:
            logger.error(f"检测市场状态时出错: {str(e)}")
            return 'unknown'
