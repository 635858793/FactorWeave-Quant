"""
双均线策略插件

基于 IStrategyPlugin (core.strategy_extensions) 实现的经典双均线交叉策略。
与系统的主要策略框架对齐，支持完整的策略生命周期管理。
"""

import numpy as np
from loguru import logger
import pandas as pd
from typing import Dict, Any, List, Optional, Tuple, Union
from dataclasses import dataclass, field
from datetime import datetime

from PyQt5.QtWidgets import QWidget, QFormLayout, QSpinBox, QComboBox

from core.strategy_extensions import (
    IStrategyPlugin, Signal, TradeResult, Position, TradingPerformanceMetrics,
    StandardMarketData, StrategyContext, SignalType, TradeAction, TradeStatus,
    ParameterDef, StrategyType, RiskLevel
)
from core.trading.trading_mode import ModeAwareMixin
from core.plugin_types import PluginType


@dataclass
class MAStrategyConfig:
    """双均线策略配置"""
    fast_period: int = 5
    slow_period: int = 20
    ma_type: str = 'SMA'
    stop_loss_pct: float = 0.05
    take_profit_pct: float = 0.10


class MovingAverageStrategyPlugin(IStrategyPlugin):
    """双均线策略插件"""
    
    def __init__(self):
        # 初始化模式感知混入类
        ModeAwareMixin.__init__(self)
        
        self._config = MAStrategyConfig()
        self._initialized = False
        self._positions = {}
        self._trade_results = []
        self._plugin_info = {
            "name": "moving_average",
            "version": "3.0.0",
            "display_name": "双均线策略",
            "description": "经典双均线交叉策略，基于快慢均线生成交易信号",
            "author": "FactorWeave 团队",
            "strategy_type": StrategyType.TREND_FOLLOWING,
            "risk_level": RiskLevel.MEDIUM
        }

    @property
    def plugin_info(self) -> Dict[str, Any]:
        return {
            "name": self._plugin_info["name"],
            "version": self._plugin_info["version"],
            "display_name": self._plugin_info["display_name"],
            "description": self._plugin_info["description"],
            "author": self._plugin_info["author"],
            "strategy_type": self._plugin_info["strategy_type"].value,
            "risk_level": self._plugin_info["risk_level"].value,
            "tags": ["技术指标", "趋势跟踪", "均线交叉"]
        }

    def get_strategy_info(self) -> 'StrategyInfo':
        from core.strategy_extensions import StrategyInfo
        return StrategyInfo(
            name=self._plugin_info["name"],
            display_name=self._plugin_info["display_name"],
            description=self._plugin_info["description"],
            version=self._plugin_info["version"],
            author=self._plugin_info["author"],
            strategy_type=self._plugin_info["strategy_type"],
            risk_level=self._plugin_info["risk_level"],
            parameters=self.get_parameters(),
            tags=["技术指标", "趋势跟踪", "均线交叉"]
        )

    def get_parameters(self) -> List[ParameterDef]:
        return [
            ParameterDef(
                name="fast_period",
                type=int,
                default_value=5,
                description="快速均线周期",
                min_value=1,
                max_value=50,
                required=True
            ),
            ParameterDef(
                name="slow_period",
                type=int,
                default_value=20,
                description="慢速均线周期",
                min_value=2,
                max_value=200,
                required=True
            ),
            ParameterDef(
                name="ma_type",
                type=str,
                default_value="SMA",
                description="均线类型",
                choices=["SMA", "EMA"],
                required=True
            ),
            ParameterDef(
                name="stop_loss_pct",
                type=float,
                default_value=0.05,
                description="止损百分比",
                min_value=0.0,
                max_value=0.5,
                required=False
            ),
            ParameterDef(
                name="take_profit_pct",
                type=float,
                default_value=0.10,
                description="止盈百分比",
                min_value=0.0,
                max_value=1.0,
                required=False
            )
        ]

    def validate_parameters(self, parameters: Dict[str, Any]) -> Tuple[bool, str]:
        try:
            if not isinstance(parameters, dict):
                return False, f"parameters须为dict: {type(parameters).__name__}"
            _unknown = set(parameters) - {'fast_period', 'slow_period', 'ma_type',
                                          'stop_loss_pct', 'take_profit_pct'}
            if _unknown:
                return False, f"未知参数拒绝静默忽略: {sorted(map(str, _unknown))}"
            fast_period = parameters.get('fast_period', 5)
            slow_period = parameters.get('slow_period', 20)
            for _n, _v in (('fast_period', fast_period), ('slow_period', slow_period)):
                if isinstance(_v, bool) or not isinstance(_v, int):
                    return False, f"{_n}须严格整数(不截断/bool不允许): {_v!r}"
            ma_type = parameters.get('ma_type', 'SMA')
            
            if not (1 <= fast_period <= 50):
                return False, f"快速周期必须在1-50之间，当前值: {fast_period}"
            if not (2 <= slow_period <= 200):
                return False, f"慢速周期必须在2-200之间，当前值: {slow_period}"
            if fast_period >= slow_period:
                return False, f"快速周期必须小于慢速周期，当前: {fast_period} >= {slow_period}"
            if ma_type not in ['SMA', 'EMA']:
                return False, f"均线类型必须是SMA或EMA，当前值: {ma_type}"
            for _k, _d, _hi in (('stop_loss_pct', 0.05, 0.5), ('take_profit_pct', 0.10, 1.0)):
                _v = parameters.get(_k, _d)
                if isinstance(_v, bool) or not isinstance(_v, (int, float)) or _v != _v or abs(_v) == float('inf') or not (0 <= _v <= _hi):
                    return False, f"{_k}必须是0-{_hi}有限数，当前值: {_v!r}"  # NaN静默无止损拒绝

            return True, ""
        except Exception as e:
            return False, f"参数验证异常: {str(e)}"

    def initialize_strategy(self, context: StrategyContext, parameters: Dict[str, Any]) -> bool:
        valid, error_msg = self.validate_parameters(parameters)
        if not valid:
            self._initialized = False
            return False
        
        try:
            self._config = MAStrategyConfig(
                fast_period=parameters.get('fast_period', 5),
                slow_period=parameters.get('slow_period', 20),
                ma_type=parameters.get('ma_type', 'SMA'),
                stop_loss_pct=float(parameters.get('stop_loss_pct', 0.05)),
                take_profit_pct=float(parameters.get('take_profit_pct', 0.10))
            )
            self._initialized = True
            return True
        except Exception:
            self._initialized = False
            return False

    def _generate_signals_vectorized(
        self, close_prices: pd.Series, fast_ma: pd.Series, slow_ma: pd.Series,
        data: pd.DataFrame, symbol: str, start_idx: int
    ) -> List[Signal]:
        """向量化信号生成"""

        f_vals = fast_ma.values
        s_vals = slow_ma.values
        f_prev = np.roll(f_vals, 1)
        s_prev = np.roll(s_vals, 1)
        f_prev[start_idx] = s_prev[start_idx]

        golden_cross = (f_prev <= s_prev) & (f_vals > s_vals)
        dead_cross = (f_prev >= s_prev) & (f_vals < s_vals)

        close_vals = close_prices.values

        signals = []
        position = 0
        buy_count = 0
        sell_count = 0

        for i in range(start_idx, len(data)):
            if pd.isna([f_vals[i], s_vals[i]]).any():
                continue

            timestamp = data.index[i]
            current_price = close_vals[i]

            signal_type = SignalType.HOLD
            reason = ""

            if golden_cross[i] and position <= 0:
                signal_type = SignalType.BUY
                position = 1
                reason = f"金叉：快速均线 ({f_vals[i]:.2f}) 上穿慢速均线 ({s_vals[i]:.2f})"
                buy_count += 1
            elif dead_cross[i] and position >= 0:
                signal_type = SignalType.SELL
                position = -1
                reason = f"死叉：快速均线 ({f_vals[i]:.2f}) 下穿慢速均线 ({s_vals[i]:.2f})"
                sell_count += 1

            if signal_type != SignalType.HOLD:
                stop_loss = current_price * (1 - self._config.stop_loss_pct) if self._config.stop_loss_pct > 0 else None
                take_profit = current_price * (1 + self._config.take_profit_pct) if self._config.take_profit_pct > 0 else None

                confidence = min(abs(f_vals[i] - s_vals[i]) / s_vals[i] * 10, 1.0) if s_vals[i] else 0.0

                signal = Signal(
                    symbol=symbol,
                    signal_type=signal_type,
                    strength=1.0,
                    timestamp=timestamp,
                    price=current_price,
                    reason=reason,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                    score=confidence
                )
                signals.append(signal)

        checked_count = len(data) - start_idx
        logger.info(f"双均线策略信号生成完成(向量化) - 检查了{checked_count}个数据点，生成{len(signals)}个信号（买入：{buy_count}, 卖出：{sell_count}）")
        return signals

    def generate_signals(self, market_data: Union[StandardMarketData, pd.DataFrame], 
                        context: StrategyContext) -> List[Signal]:
        if not self._initialized:
            raise RuntimeError("双均线策略未初始化")
        
        # 处理不同类型的输入
        if isinstance(market_data, pd.DataFrame):
            data = market_data
            symbol = context.symbol if hasattr(context, 'symbol') else "unknown"
        else:
            data = market_data.to_dataframe()
            symbol = market_data.symbol
        
        if len(data) < self._config.slow_period:
            self.last_signal_error = 'insufficient_data'
            raise ValueError(f"数据长度不足，需要至少{self._config.slow_period}个数据点")
        self.last_signal_error = None
        import numpy as _np
        if not _np.isfinite(pd.to_numeric(data['close'], errors='coerce')).all():
            self.last_signal_error = 'non_finite_close'
            raise ValueError("收盘价含NaN/Inf,拒绝静默跳过冒充无交叉")

        close_prices = data['close']
        if self._config.ma_type == 'EMA':
            fast_ma = self._calculate_ema(close_prices, self._config.fast_period)
            slow_ma = self._calculate_ema(close_prices, self._config.slow_period)
        else:
            fast_ma = self._calculate_sma(close_prices, self._config.fast_period)
            slow_ma = self._calculate_sma(close_prices, self._config.slow_period)

        start_idx = max(self._config.slow_period, 1)
        logger.info(f"双均线策略开始生成信号(向量化) - 数据量：{len(data)}, 起始索引：{start_idx}")

        signals = self._generate_signals_vectorized(
            close_prices, fast_ma, slow_ma, data, symbol, start_idx
        )
        
        if not signals:
            logger.warning(f"双均线策略未生成任何信号 - 可能原因：1.市场无明显均线交叉 2.信号条件过于严格 3.数据量不足")
        
        # 发布信号生成事件
        if signals:
            try:
                from core.events import SignalGeneratedEvent, get_event_bus
                event = SignalGeneratedEvent(
                    strategy_id=self._plugin_info["name"],
                    strategy_name=self._plugin_info["display_name"],
                    signals=[{
                        'signal_type': s.signal_type.value,
                        'symbol': s.symbol,
                        'strength': getattr(s, 'confidence', s.strength),
                        'timestamp': s.timestamp.isoformat() if hasattr(s.timestamp, 'isoformat') else str(s.timestamp),
                        'price': s.price,
                        'reason': s.reason
                    } for s in signals],
                    symbol=symbol,
                    priority=1,
                    timestamp=datetime.now(),
                    source="moving_average_strategy",
                    data={'plugin_type': 'moving_average'}
                )
                get_event_bus().publish(event)
            except Exception as event_error:
                logger.warning(f"发布均线策略信号事件失败: {event_error}")
        
        return signals

    def execute_trade(self, signal: Signal, context: StrategyContext) -> TradeResult:
        from plugins.strategies._trade_guard import map_signal_action as _map, validate_trade_inputs as _vti
        _cap, _rate = _vti(signal, context)
        trade_action = _map(signal.signal_type, SignalType, TradeAction)
        
        import math as _m
        if trade_action is None:
            raise ValueError(f"信号类型不执行: {signal.signal_type}")
        if isinstance(signal.price,bool) or not isinstance(signal.price,(int,float)) or not (_m.isfinite(signal.price) and signal.price > 0):
            raise ValueError(f"信号价格非法: {signal.price!r}")
        for _v,_n in ((context.initial_capital,'initial_capital'),(context.commission_rate,'commission_rate')):
            if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v):
                raise ValueError(f"{_n}非法: {_v!r}")
        if context.initial_capital<=0 or not (0<=context.commission_rate<1):
            raise ValueError("资金须正/佣金率须[0,1),负佣金不倒贴赚钱")
        quantity = int(context.initial_capital * 0.1 / signal.price // 100) * 100
        if quantity < 100:
            raise ValueError("资金不足一手,拒绝强凑100股成交")
        
        commission = signal.price * quantity * context.commission_rate
        
        return TradeResult(
            trade_id=f"ma_{signal.symbol}_{int(signal.timestamp.timestamp())}",
            symbol=signal.symbol,
            action=trade_action,
            quantity=quantity,
            price=signal.price,
            timestamp=signal.timestamp,
            commission=commission,
            status=TradeStatus.SIMULATED,
            metadata={
                "strategy": "moving_average",
                "confidence": signal.confidence, "score": signal.score,
                "reason": signal.reason
            }
        )

    def update_position(self, trade_result: TradeResult, context: StrategyContext) -> Position:
        """真实持仓簿:带符号数量,超平/不支持动作抛错,已实现盈亏累计"""
        from plugins.strategies._trade_guard import validate_filled as _vf
        _vf(trade_result, TradeStatus)
        book = getattr(self, '_positions', None)
        if book is None:
            book = self._positions = {}
        symbol = trade_result.symbol
        qty = trade_result.quantity
        if isinstance(qty, bool) or not isinstance(qty, (int, float)) or qty <= 0:
            raise ValueError(f"成交数量非法: {qty!r}")
        price = trade_result.price
        if isinstance(price, bool) or not isinstance(price, (int, float)) or price <= 0:
            raise ValueError(f"成交价格非法: {price!r}")
        pos = book.setdefault(symbol, {'quantity': 0.0, 'avg_price': 0.0, 'current_price': price, 'realized_pnl': 0.0})
        cur = pos['quantity']
        act = trade_result.action
        if act == TradeAction.OPEN_LONG:
            if cur < 0:
                raise ValueError("空头持仓下开多须先平空,拒绝静默反手")
            pos['avg_price'] = (pos['avg_price'] * cur + price * qty) / (cur + qty)
            pos['quantity'] = cur + qty
        elif act == TradeAction.OPEN_SHORT:
            if cur > 0:
                raise ValueError("多头持仓下开空须先平多,拒绝静默反手")
            pos['avg_price'] = (pos['avg_price'] * (-cur) + price * qty) / ((-cur) + qty)
            pos['quantity'] = cur - qty
        elif act == TradeAction.CLOSE_LONG:
            if cur <= 0 or qty > cur:
                raise ValueError(f"平多超持仓: 持仓{cur} 平{qty}")
            pos['realized_pnl'] += (price - pos['avg_price']) * qty
            pos['quantity'] = cur - qty
            if pos['quantity'] == 0:
                pos['avg_price'] = 0.0
        elif act == TradeAction.CLOSE_SHORT:
            if cur >= 0 or qty > -cur:
                raise ValueError(f"平空超持仓: 持仓{cur} 平{qty}")
            pos['realized_pnl'] += (pos['avg_price'] - price) * qty
            pos['quantity'] = cur + qty
            if pos['quantity'] == 0:
                pos['avg_price'] = 0.0
        else:
            raise ValueError(f"不支持的持仓动作: {act!r},拒绝静默吞单")
        pos['current_price'] = price
        q = pos['quantity']
        return Position(
            symbol=symbol, quantity=q, avg_price=pos['avg_price'],
            current_price=price, market_value=q * price,
            unrealized_pnl=q * (price - pos['avg_price']) if q else 0.0,
            realized_pnl=pos['realized_pnl'], timestamp=trade_result.timestamp,
            metadata={'assessed': True})

    def calculate_performance(self, context: StrategyContext) -> TradingPerformanceMetrics:
        """按标的FIFO开平配对真算;无配对/无净值曲线指标未评估None,不编造全零"""
        trades = list(self._trade_results or [])
        from plugins.strategies._trade_guard import fifo_profits as _fifo
        profits, _fifo_meta = _fifo(trades, TradeAction, TradeStatus)
        wins = [p for p in profits if p > 0]
        losses = [p for p in profits if p < 0]
        flats = [p for p in profits if p == 0]
        capital = getattr(context, 'initial_capital', None)
        assessed = bool(profits) and not _fifo_meta['partial']
        return TradingPerformanceMetrics(
            total_return=(sum(profits) / capital) if (assessed and capital) else None,
            annual_return=None, sharpe_ratio=None, max_drawdown=None,
            win_rate=(len(wins) / len(profits)) if assessed else None,
            profit_factor=(sum(wins) / abs(sum(losses))) if losses else None,
            total_trades=len(profits), winning_trades=len(wins),
            losing_trades=len(losses),
            avg_win=(sum(wins) / len(wins)) if wins else None,
            avg_loss=(sum(losses) / len(losses)) if losses else None,
            start_date=context.start_date, end_date=context.end_date,
            metadata={'assessed': assessed, 'pairing': 'fifo_per_symbol',
                      'recorded_trades': len(trades), 'flat_trades': len(flats),
                      'realized_pnl': sum(profits) if profits else None, **_fifo_meta})

    def cleanup(self) -> None:
        self._initialized = False

    def _calculate_sma(self, data: pd.Series, period: int) -> pd.Series:
        return data.rolling(window=period, min_periods=1).mean()

    def _calculate_ema(self, data: pd.Series, period: int) -> pd.Series:
        return data.ewm(span=period, adjust=False).mean()

    def get_config_schema(self) -> Dict[str, Any]:
        return {
            'type': 'object',
            'properties': {
                'fast_period': {'type': 'integer', 'minimum': 1, 'maximum': 50, 'default': 5, 'title': '快速均线周期'},
                'slow_period': {'type': 'integer', 'minimum': 2, 'maximum': 200, 'default': 20, 'title': '慢速均线周期'},
                'ma_type': {'type': 'string', 'enum': ['SMA', 'EMA'], 'default': 'SMA', 'title': '均线类型'},
                'stop_loss_pct': {'type': 'number', 'minimum': 0.0, 'maximum': 0.5, 'default': 0.05, 'title': '止损百分比'},
                'take_profit_pct': {'type': 'number', 'minimum': 0.0, 'maximum': 1.0, 'default': 0.10, 'title': '止盈百分比'}
            },
            'required': ['fast_period', 'slow_period', 'ma_type'],
            'additionalProperties': False
        }

    def create_config_widget(self, parent: Optional[QWidget] = None) -> QWidget:
        widget = QWidget(parent)
        layout = QFormLayout(widget)
        
        fast_box = QSpinBox()
        fast_box.setRange(1, 50)
        fast_box.setValue(self._config.fast_period)
        
        slow_box = QSpinBox()
        slow_box.setRange(2, 200)
        slow_box.setValue(self._config.slow_period)
        
        ma_type_combo = QComboBox()
        ma_type_combo.addItems(['SMA', 'EMA'])
        ma_type_combo.setCurrentText(self._config.ma_type)
        
        layout.addRow("快速均线周期:", fast_box)
        layout.addRow("慢速均线周期:", slow_box)
        layout.addRow("均线类型:", ma_type_combo)

        def on_change():
            new_cfg = {
                'fast_period': fast_box.value(),
                'slow_period': slow_box.value(),
                'ma_type': ma_type_combo.currentText()
            }
            valid, _ = self.validate_parameters(new_cfg)
            if valid:
                self._config.fast_period = fast_box.value()
                self._config.slow_period = slow_box.value()
                self._config.ma_type = ma_type_combo.currentText()
        
        fast_box.valueChanged.connect(on_change)
        slow_box.valueChanged.connect(on_change)
        ma_type_combo.currentTextChanged.connect(on_change)
        
        return widget
