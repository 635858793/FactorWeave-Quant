from loguru import logger
from typing import Dict, List, Any, Optional
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import pandas as pd
import numpy as np

from core.strategy_extensions import (
    IStrategyPlugin, StrategyInfo, StrategyContext, Signal, SignalType,
    TradeResult, TradeAction, Position, TradingPerformanceMetrics, StrategyType,
    ParameterDef, RiskLevel, TimeFrame
)
from core.trading.trading_mode import ModeAwareMixin
from core.events import SignalGeneratedEvent, get_event_bus


class MeanReversionConfig:
    """均值回归策略配置"""
    
    def __init__(
        self,
        lookback_period: int = 20,
        entry_threshold: float = 2.0,
        exit_threshold: float = 0.5,
        stop_loss_pct: float = 0.05,
        take_profit_pct: float = 0.10,
        position_size_pct: float = 0.1,
        min_periods: int = 30
    ):
        self.lookback_period = lookback_period
        self.entry_threshold = entry_threshold
        self.exit_threshold = exit_threshold
        self.stop_loss_pct = stop_loss_pct
        self.take_profit_pct = take_profit_pct
        self.position_size_pct = position_size_pct
        self.min_periods = min_periods


class MeanReversionStrategyPlugin(IStrategyPlugin):
    """
    均值回归策略插件
    
    策略逻辑:
    - 当价格偏离均值超过 entry_threshold 个标准差时产生信号
    - 价格回归均值时平仓
    
    特点:
    - 适合震荡市场
    - 有明确的止损止盈
    - 参数可配置
    """
    
    def __init__(self):
        # 初始化模式感知混入类
        ModeAwareMixin.__init__(self)
        
        self._initialized = False
        self._config: Optional[MeanReversionConfig] = None
        self._plugin_info = {
            "name": "mean_reversion",
            "version": "1.0.0",
            "author": "System",
            "description": "均值回归策略 - 基于价格偏离均值的交易策略",
            "strategy_type": "mean_reversion"
        }
        self._trade_history: List[TradeResult] = []
        self._positions = {}
        self.logger = logger.bind(module=self.__class__.__name__)
    
    @property
    def plugin_info(self) -> Dict[str, Any]:
        return __import__('copy').deepcopy(self._plugin_info)
    
    def get_strategy_info(self) -> StrategyInfo:
        return StrategyInfo(
            name="mean_reversion",
            display_name="均值回归策略",
            description="基于价格偏离均值的均值回归交易策略，适合震荡市场",
            version="1.0.0",
            author="System",
            strategy_type=StrategyType.MEAN_REVERSION,
            parameters=[
                ParameterDef(
                    name="lookback_period",
                    type=int,
                    default_value=20,
                    description="均值计算回看期",
                    min_value=5,
                    max_value=200
                ),
                ParameterDef(
                    name="entry_threshold",
                    type=float,
                    default_value=2.0,
                    description="入场阈值（标准差倍数）",
                    min_value=0.5,
                    max_value=5.0
                ),
                ParameterDef(
                    name="exit_threshold",
                    type=float,
                    default_value=0.5,
                    description="出场阈值（标准差倍数）",
                    min_value=0.0,
                    max_value=2.0
                ),
                ParameterDef(
                    name="stop_loss_pct",
                    type=float,
                    default_value=0.05,
                    description="止损比例",
                    min_value=0.01,
                    max_value=0.2
                ),
                ParameterDef(
                    name="take_profit_pct",
                    type=float,
                    default_value=0.10,
                    description="止盈比例",
                    min_value=0.02,
                    max_value=0.3
                ),
                ParameterDef(
                    name="position_size_pct",
                    type=float,
                    default_value=0.1,
                    description="仓位比例",
                    min_value=0.05,
                    max_value=0.5
                )
            ],
            supported_assets=[],
            time_frames=[TimeFrame.DAY_1, TimeFrame.HOUR_4, TimeFrame.HOUR_1],
            risk_level=RiskLevel.MEDIUM,
            tags=["均值回归", "震荡市场", "技术分析"]
        )
    
    def initialize_strategy(self, context: StrategyContext, parameters: Dict[str, Any]) -> bool:
        try:
            self._config = MeanReversionConfig(
                lookback_period=parameters.get('lookback_period', 20),
                entry_threshold=parameters.get('entry_threshold', 2.0),
                exit_threshold=parameters.get('exit_threshold', 0.5),
                stop_loss_pct=parameters.get('stop_loss_pct', 0.05),
                take_profit_pct=parameters.get('take_profit_pct', 0.10),
                position_size_pct=parameters.get('position_size_pct', 0.1)
            )
            self._initialized = True
            self.logger.info(f"均值回归策略初始化成功: lookback={self._config.lookback_period}, "
                           f"entry={self._config.entry_threshold}σ")
            return True
        except Exception as e:
            self.logger.error(f"均值回归策略初始化失败: {e}")
            return False
    
    def generate_signals(self, market_data, context: StrategyContext) -> List[Signal]:
        if not self._initialized or self._config is None:
            self.last_signal_error = 'strategy_not_initialized'
            return []
        
        try:
            # 处理不同类型的输入
            if isinstance(market_data, pd.DataFrame):
                df = market_data
            else:
                df = market_data.to_dataframe()
            
            if len(df) < self._config.min_periods:
                self.logger.warning(f"数据不足，需要至少 {self._config.min_periods} 个周期")
                self.last_signal_error = 'insufficient_data'
                return []
            
            signals = self._generate_signals_vectorized(df, market_data)
            self.last_signal_error = None
            return signals
            
        except Exception as e:
            self.logger.error(f"均值回归策略信号生成失败: {e}")
            self.last_signal_error = str(e)
            return []

    def _generate_signals_vectorized(
        self, df: pd.DataFrame, market_data
    ) -> List[Signal]:
        """向量化信号生成（性能优化）"""
        close = df['close']
        lookback = self._config.lookback_period
        entry_threshold = self._config.entry_threshold
        exit_threshold = self._config.exit_threshold

        mean = close.rolling(window=lookback).mean()
        std = close.rolling(window=lookback).std()
        z_score = (close - mean) / std

        z_vals = z_score.values
        close_vals = close.values
        mean_vals = mean.values
        std_vals = std.values

        n = len(df)
        valid_start = lookback

        buy_cond = z_vals < -entry_threshold
        sell_cond = z_vals > entry_threshold
        revert_cond = np.abs(z_vals) < exit_threshold

        signals = []
        position = 0

        for i in range(valid_start, n):
            z = z_vals[i]
            current_price = close_vals[i]
            timestamp = df.index[i]

            signal_type = SignalType.HOLD
            reason = ""

            if buy_cond[i] and position >= 0:
                signal_type = SignalType.BUY
                position = 1
                reason = f"价格低估: Z-score={z:.2f}"
            elif sell_cond[i] and position <= 0:
                signal_type = SignalType.SELL
                position = -1
                reason = f"价格高估: Z-score={z:.2f}"
            elif revert_cond[i] and position != 0:
                if position > 0:
                    signal_type = SignalType.SELL
                else:
                    signal_type = SignalType.BUY
                position = 0
                reason = f"价格回归: Z-score={z:.2f}"

            if signal_type != SignalType.HOLD:
                stop_loss = None
                take_profit = None

                if signal_type == SignalType.BUY:
                    stop_loss = current_price * (1 - self._config.stop_loss_pct)
                    take_profit = current_price * (1 + self._config.take_profit_pct)
                else:
                    stop_loss = current_price * (1 + self._config.stop_loss_pct)
                    take_profit = current_price * (1 - self._config.take_profit_pct)

                confidence = min(abs(z) / entry_threshold, 1.0)

                signal = Signal(
                    symbol=market_data.symbol,
                    signal_type=signal_type,
                    strength=confidence,
                    timestamp=timestamp,
                    price=current_price,
                    reason=reason,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                    metadata={
                        'z_score': z,
                        'mean': float(mean_vals[i]) if not np.isnan(mean_vals[i]) else 0,
                        'std': float(std_vals[i]) if not np.isnan(std_vals[i]) else 0
                    }
                )
                signals.append(signal)

        if signals:
            try:
                event = SignalGeneratedEvent(
                    strategy_id=self._plugin_info["name"],
                    strategy_name=self._plugin_info["display_name"],
                    signals=[{
                        'signal_type': s.signal_type.value,
                        'symbol': s.symbol,
                        'strength': s.strength,
                        'timestamp': s.timestamp.isoformat() if hasattr(s.timestamp, 'isoformat') else str(s.timestamp),
                        'price': s.price,
                        'reason': s.reason
                    } for s in signals],
                    symbol=market_data.symbol,
                    priority=1,
                    timestamp=datetime.now(),
                    source="mean_reversion_strategy",
                    data={
                        'plugin_type': 'mean_reversion',
                        'z_score_range': f"{z_score.min():.2f} ~ {z_score.max():.2f}" if hasattr(z_score, 'min') else "N/A"
                    }
                )
                get_event_bus().publish(event)
            except Exception as event_error:
                self.logger.warning(f"发布信号事件失败: {event_error}")

        return signals
    
    def execute_trade(self, signal: Signal, context: StrategyContext) -> TradeResult:
        try:
            if not self._config:
                raise ValueError("策略未配置position_size_pct,拒绝编造数量")
            import math as _m
            if not (_m.isfinite(signal.price) and signal.price > 0):
                raise ValueError(f"信号价格非法: {signal.price!r}")
            quantity = int(context.initial_capital * self._config.position_size_pct / signal.price // 100) * 100
            if quantity < 100:
                raise ValueError("资金不足一手,拒绝强凑100股成交")
            
            trade_id = f"mean_reversion_{signal.symbol}_{int(signal.timestamp.timestamp())}"
            
            if signal.signal_type == SignalType.BUY:
                action = TradeAction.OPEN_LONG
            elif signal.signal_type == SignalType.SELL:
                action = TradeAction.CLOSE_LONG
            else:
                action = TradeAction.ADJUST
            
            commission = signal.price * quantity * context.commission_rate
            
            trade_result = TradeResult(
                trade_id=trade_id,
                symbol=signal.symbol,
                action=action,
                quantity=quantity,
                price=signal.price,
                timestamp=signal.timestamp,
                commission=commission,
                status=None,
                metadata={
                    'signal_reason': signal.reason,
                    'stop_loss': signal.stop_loss,
                    'take_profit': signal.take_profit
                }
            )
            
            self._trade_history.append(trade_result)
            self.logger.info(f"均值回归交易执行: {action.value} {signal.symbol} {quantity}@{signal.price}")
            return trade_result
            
        except Exception as e:
            self.logger.error(f"均值回归策略交易执行失败: {e}")
            return TradeResult(
                trade_id=f"error_{int(datetime.now().timestamp())}",
                symbol=signal.symbol,
                action=TradeAction.ADJUST,
                quantity=0,
                price=signal.price,
                timestamp=signal.timestamp,
                commission=0,
                status=None,
                error_message=str(e)
            )
    
    def update_position(self, trade_result: TradeResult, context: StrategyContext) -> Position:
        """真实持仓簿:带符号数量,超平/不支持动作抛错,已实现盈亏累计"""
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
        trades = list(self._trade_history or [])
        from collections import defaultdict, deque
        queues = defaultdict(deque)
        profits = []
        for tr in trades:
            act = getattr(tr, 'action', None)
            sym = getattr(tr, 'symbol', None)
            qty = getattr(tr, 'quantity', 0) or 0
            price = getattr(tr, 'price', 0) or 0
            if act in (TradeAction.OPEN_LONG, TradeAction.OPEN_SHORT):
                queues[(sym, act)].append([qty, price])
            elif act in (TradeAction.CLOSE_LONG, TradeAction.CLOSE_SHORT):
                open_act = TradeAction.OPEN_LONG if act == TradeAction.CLOSE_LONG else TradeAction.OPEN_SHORT
                q = queues[(sym, open_act)]
                remaining = qty
                while remaining > 0 and q:
                    lot = q[0]
                    take = min(remaining, lot[0])
                    if act == TradeAction.CLOSE_LONG:
                        profits.append((price - lot[1]) * take)
                    else:
                        profits.append((lot[1] - price) * take)
                    lot[0] -= take; remaining -= take
                    if lot[0] <= 0:
                        q.popleft()
                if remaining > 0:
                    raise ValueError(f"平仓无对应开仓配对: {sym} 超{remaining}")
            else:
                raise ValueError(f"未知交易动作: {act!r}")
        wins = [p for p in profits if p > 0]
        losses = [p for p in profits if p < 0]
        flats = [p for p in profits if p == 0]
        capital = getattr(context, 'initial_capital', None)
        assessed = bool(profits)
        return TradingPerformanceMetrics(
            total_return=(sum(profits) / capital) if (assessed and capital) else None,
            annual_return=None, sharpe_ratio=None, max_drawdown=None,
            win_rate=(len(wins) / len(profits)) if assessed else None,
            profit_factor=(sum(wins) / abs(sum(losses))) if losses else None,
            total_trades=len(profits), winning_trades=len(wins),
            losing_trades=len(losses),
            avg_win=(sum(wins) / len(wins)) if wins else None,
            avg_loss=(sum(losses) / len(losses)) if losses else None,
            start_date=self._trade_history[0].timestamp if self._trade_history else context.start_date, end_date=self._trade_history[-1].timestamp if self._trade_history else context.end_date,
            metadata={'assessed': assessed, 'pairing': 'fifo_per_symbol',
                      'recorded_trades': len(trades), 'flat_trades': len(flats),
                      'realized_pnl': sum(profits) if assessed else None})

    def cleanup(self) -> None:
        self._initialized = False
        self._config = None
        self._trade_history.clear()
        self.logger.info("均值回归策略已清理")

