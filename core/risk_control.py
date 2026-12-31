import math
import numpy as np
import pandas as pd
from typing import Dict, List, Optional, Tuple
from datetime import datetime
from loguru import logger

class RiskControlStrategy:
    def __init__(self, params: Optional[Dict] = None):
        self.params = params or {}
        self.risk_budget = {}  # 风险预算分配
        self.position_limits = {}  # 持仓限制
        self.hedge_positions = {}  # 对冲头寸
        self.stop_loss_levels = {}  # 止损水平
        self.take_profit_levels = {}  # 止盈水平 (R270: 对称于止损)
        self.risk_metrics_history = []  # 风险指标历史

    def calculate_stop_loss(self, asset: str, price: float,
                            position: float, risk_metrics: Dict) -> float:
        """计算动态止损水平"""
        try:
            if isinstance(price,bool) or isinstance(position,bool) or not math.isfinite(price) or not math.isfinite(position) or price <= 0:
                raise ValueError(f"止损入参非法 price={price!r} position={position!r}")
            market_risk = (risk_metrics or {}).get('market_risk', {})
            volatility = market_risk.get('volatility')
            beta = market_risk.get('beta')
            if not (isinstance(volatility, (int, float)) and not isinstance(volatility,bool) and math.isfinite(volatility)
                    and volatility >= 0 and isinstance(beta, (int, float)) and not isinstance(beta,bool)
                    and math.isfinite(beta)):
                # 风险指标缺失不假设中性:按5%保守止损(与触发兜底同口径)
                base_stop = price * 0.95 if position > 0 else price * 1.05 if position < 0 else price
                self.stop_loss_levels[asset] = base_stop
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

            self.stop_loss_levels[asset] = base_stop

            return base_stop

        except Exception as e:
            logger.error(f"计算止损水平时出错: {str(e)}")
            if isinstance(price,bool) or not isinstance(price,(int,float)) or not math.isfinite(price) or price <= 0:
                raise
            return price * 1.1 if (isinstance(position,(int,float)) and not isinstance(position,bool) and math.isfinite(position) and position < 0) else price * 0.9

    def calculate_take_profit(self, asset: str, price: float,
                              position: float, risk_metrics: Dict) -> float:
        """计算动态止盈水平 (R270: 对称于 calculate_stop_loss)"""
        try:
            if isinstance(price,bool) or isinstance(position,bool) or not math.isfinite(price) or not math.isfinite(position) or price <= 0:
                raise ValueError(f"止盈入参非法 price={price!r} position={position!r}")
            market_risk = (risk_metrics or {}).get('market_risk', {})
            volatility = market_risk.get('volatility')
            beta = market_risk.get('beta')
            if not (isinstance(volatility, (int, float)) and not isinstance(volatility,bool) and math.isfinite(volatility)
                    and volatility >= 0 and isinstance(beta, (int, float)) and not isinstance(beta,bool)
                    and math.isfinite(beta)):
                base_tp = price * 1.05 if position > 0 else price * 0.95 if position < 0 else price
                self.take_profit_levels[asset] = base_tp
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

            self.take_profit_levels[asset] = base_tp

            return base_tp

        except Exception as e:
            logger.error(f"计算止盈水平时出错: {str(e)}")
            if isinstance(price,bool) or not isinstance(price,(int,float)) or not math.isfinite(price) or price <= 0:
                raise
            return price * 0.9 if (isinstance(position,(int,float)) and not isinstance(position,bool) and math.isfinite(position) and position < 0) else price * 1.1

    def check_stop_loss_trigger(self, asset: str, position: float,
                                 entry_price: float, current_price: float,
                                 current_time: Optional[datetime] = None) -> Tuple[bool, str]:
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
            if position == 0 or entry_price <= 0 or current_price <= 0:
                return False, ""

            stop_price = self.stop_loss_levels.get(asset)
            if stop_price is None or not math.isfinite(stop_price) or stop_price <= 0:
                # R269-D3: 防御兜底 —— 无填充止损水平时按固定比例降级
                # (多头 -5% / 空头 +5%), 消除"空 level 恒放行"空转 (原 :163-165 直接放行)。
                # 注: 动态止损价由 order_executor._fill_stop_loss_level 正常路径填充。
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
                                  current_time: Optional[datetime] = None) -> Tuple[bool, str]:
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
            if position == 0 or entry_price <= 0 or current_price <= 0:
                return False, ""

            tp_price = self.take_profit_levels.get(asset)
            if tp_price is None or not math.isfinite(tp_price) or tp_price <= 0:
                # 无填充止盈水平时固定比例兜底 (多头 +5% / 空头 -5%)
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

    def _detect_market_regime(self, risk_metrics: Dict) -> str:
        """检测市场状态"""
        try:
            market_risk = risk_metrics.get('market_risk', {})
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
