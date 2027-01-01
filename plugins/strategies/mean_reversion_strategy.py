from loguru import logger
from typing import Dict, List, Any, Optional
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import pandas as pd
import numpy as np

from core.strategy_extensions import (
    IStrategyPlugin, StrategyInfo, StrategyContext, Signal, SignalType,
    TradeResult, TradeAction, TradeStatus, Position, TradingPerformanceMetrics, StrategyType,
    ParameterDef, RiskLevel, TimeFrame
)
from core.trading.trading_mode import ModeAwareMixin
from core.events import SignalGeneratedEvent, get_event_bus


_MEAN_PARAM_SPEC = {
    # name: (kind, default, min, max)
    'lookback_period': ('int', 20, 5, 200),
    'entry_threshold': ('float', 2.0, 0.5, 5.0),
    'exit_threshold': ('float', 0.5, 0.0, 2.0),
    'stop_loss_pct': ('float', 0.05, 0.01, 0.2),
    'take_profit_pct': ('float', 0.10, 0.02, 0.3),
    'position_size_pct': ('float', 0.1, 0.05, 0.5),
    'min_periods': ('int', 30, 1, 10000),
}


def _validate_mean_parameters(parameters):
    """严格校验:未知键/bool/NaN/Inf/截断/域外一律拒绝,返回清洗后 dict。"""
    import math as _m
    if parameters is None:
        parameters = {}
    if not isinstance(parameters, dict):
        raise ValueError(f"parameters须为dict: {type(parameters).__name__}")
    _unknown = set(parameters) - set(_MEAN_PARAM_SPEC)
    if _unknown:
        raise ValueError(f"未知参数拒绝静默忽略: {sorted(map(str, _unknown))}")
    cleaned = {}
    for _name, (_kind, _default, _lo, _hi) in _MEAN_PARAM_SPEC.items():
        _v = parameters.get(_name, _default)
        if isinstance(_v, bool):
            raise ValueError(f"{_name} bool不允许: {_v!r}")
        if _kind == 'int':
            if not isinstance(_v, int):
                raise ValueError(f"{_name}须严格整数(不截断): {_v!r}")
        else:
            if not isinstance(_v, (int, float)) or not _m.isfinite(float(_v)):
                raise ValueError(f"{_name}须有限数: {_v!r}")
            _v = float(_v)
        if not (_lo <= _v <= _hi):
            raise ValueError(f"{_name}域外[{_lo},{_hi}]: {_v!r}")
        cleaned[_name] = _v
    if cleaned['exit_threshold'] >= cleaned['entry_threshold']:
        raise ValueError("exit_threshold须<entry_threshold")
    return cleaned


def _check_df_identity_time(df, *symbol_candidates):
    """身份/时间门:返回 (symbol, error)。身份列与声明标的互核;
    时间索引须可解析/单调/无重复/不未来(容忍300s时钟偏差,与仓内口径一致)。"""
    from core.symbol_identity import symbols_match, validate_identity_columns
    _declared = [str(c).strip() for c in symbol_candidates
                 if c is not None and str(c).strip()
                 and str(c).strip().upper() != 'UNKNOWN']
    for _c in _declared[1:]:
        if not symbols_match(_c, _declared[0]):
            return None, 'symbol_mismatch'
    _expected = _declared[0] if _declared else None
    try:
        _canon = validate_identity_columns(df, expected=_expected)
    except Exception:
        return None, 'identity_missing_or_conflict'
    _id_cols = [c for c in ('symbol', 'code', 'stock_code', 'ts_code') if c in df.columns]
    _df_symbol = str(df[_id_cols[0]].iloc[0]).strip() if _id_cols and len(df) else None
    symbol = _expected or _df_symbol
    if not symbol:
        return None, 'symbol_unknown'
    _idx = df.index
    _times = None
    if isinstance(_idx, pd.DatetimeIndex):
        _times = _idx
    elif len(_idx) and (_idx.dtype == object or str(getattr(_idx, 'dtype', '')) in ('str', 'string')):
        _parsed = pd.to_datetime(pd.Series(list(_idx)), errors='coerce')
        if _parsed.notna().all():
            _times = pd.DatetimeIndex(_parsed)
        elif _parsed.notna().any():
            return None, 'time_index_unparseable'
    if _times is not None:
        if _times.hasnans or _times.duplicated().any() or not _times.is_monotonic_increasing:
            return None, 'time_index_invalid'
        _now = pd.Timestamp.now(tz=_times.tz) if _times.tz is not None else pd.Timestamp.now()
        if len(_times) and _times.max() > _now + pd.Timedelta(seconds=300):
            return None, 'future_time_index'
    return symbol, None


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
        _c = _validate_mean_parameters({
            'lookback_period': lookback_period,
            'entry_threshold': entry_threshold,
            'exit_threshold': exit_threshold,
            'stop_loss_pct': stop_loss_pct,
            'take_profit_pct': take_profit_pct,
            'position_size_pct': position_size_pct,
            'min_periods': min_periods,
        })
        self.lookback_period = _c['lookback_period']
        self.entry_threshold = _c['entry_threshold']
        self.exit_threshold = _c['exit_threshold']
        self.stop_loss_pct = _c['stop_loss_pct']
        self.take_profit_pct = _c['take_profit_pct']
        self.position_size_pct = _c['position_size_pct']
        self.min_periods = _c['min_periods']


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
    
    def validate_parameters(self, parameters: Dict[str, Any]):
        try:
            _validate_mean_parameters(parameters)
            return True, ""
        except Exception as e:
            return False, str(e)

    def initialize_strategy(self, context: StrategyContext, parameters: Dict[str, Any]) -> bool:
        try:
            _cleaned = _validate_mean_parameters(parameters)
            self._config = MeanReversionConfig(**_cleaned)
            self._initialized = True
            self.logger.info(f"均值回归策略初始化成功: lookback={self._config.lookback_period}, "
                           f"entry={self._config.entry_threshold}σ")
            return True
        except Exception as e:
            self._initialized = False
            self._config = None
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
            
            # DataFrame.symbol 是列 Series 不是标的属性,勿误作声明身份
            _declared = ((getattr(context, 'symbol', None),)
                         if isinstance(market_data, pd.DataFrame)
                         else (getattr(market_data, 'symbol', None),
                               getattr(context, 'symbol', None)))
            _symbol, _gate_err = _check_df_identity_time(df, *_declared)
            if _gate_err:
                self.last_signal_error = _gate_err
                return []
            if 'close' not in df.columns or str(df['close'].dtype) == 'bool':
                self.last_signal_error = 'missing_or_bool_close'
                return []
            _need = max(self._config.min_periods, self._config.lookback_period + 1)
            if len(df) < _need:
                self.logger.warning(f"数据不足，需要至少 {_need} 个周期")
                self.last_signal_error = 'insufficient_data'
                return []

            signals = self._generate_signals_vectorized(df, market_data, _symbol)
            self.last_signal_error = None
            return signals
            
        except Exception as e:
            self.logger.error(f"均值回归策略信号生成失败: {e}")
            self.last_signal_error = str(e)
            return []

    def _generate_signals_vectorized(
        self, df: pd.DataFrame, market_data, symbol=None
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
                    symbol=symbol or getattr(market_data, 'symbol', None),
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
                    strategy_name=self._plugin_info.get("display_name", self._plugin_info["name"]),
                    signals=[{
                        'signal_type': s.signal_type.value,
                        'symbol': s.symbol,
                        'strength': s.strength,
                        'timestamp': s.timestamp.isoformat() if hasattr(s.timestamp, 'isoformat') else str(s.timestamp),
                        'price': s.price,
                        'reason': s.reason
                    } for s in signals],
                    symbol=symbol or getattr(market_data, 'symbol', None),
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
            from plugins.strategies._trade_guard import validate_trade_inputs as _vti, validate_quantity_total as _vqt
            _cap, _rate = _vti(signal, context)
            import math as _m
            if not (_m.isfinite(signal.price) and signal.price > 0):
                raise ValueError(f"信号价格非法: {signal.price!r}")
            _pct = self._config.position_size_pct
            if isinstance(_pct, bool) or not isinstance(_pct, (int, float)) or not _m.isfinite(_pct) or _pct <= 0:
                raise ValueError(f"position_size_pct非法: {_pct!r}")
            quantity = int(_cap * _pct / signal.price // 100) * 100
            if quantity < 100:
                raise ValueError("资金不足一手,拒绝强凑100股成交")
            _vqt(quantity, signal.price, _cap)
            
            import uuid as _u
            trade_id = f"mean_reversion_{signal.symbol}_{int(signal.timestamp.timestamp())}_{_u.uuid4().hex[:8]}"
            
            from plugins.strategies._trade_guard import map_signal_action as _map
            action = _map(signal.signal_type, SignalType, TradeAction)
            
            commission = signal.price * quantity * _rate
            
            trade_result = TradeResult(
                trade_id=trade_id,
                symbol=signal.symbol,
                action=action,
                quantity=quantity,
                price=signal.price,
                timestamp=signal.timestamp,
                commission=commission,
                status=TradeStatus.SIMULATED,
                metadata={
                    'signal_reason': signal.reason,
                    'stop_loss': signal.stop_loss,
                    'take_profit': signal.take_profit
                }
            )
            
            self._trade_history.append(trade_result)
            del self._trade_history[:-10000]  # 历史有界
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
                status=TradeStatus.ERROR,
                error_message=str(e)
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
        trades = list(self._trade_history or [])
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
            start_date=self._trade_history[0].timestamp if self._trade_history else context.start_date, end_date=self._trade_history[-1].timestamp if self._trade_history else context.end_date,
            metadata={'assessed': assessed, 'pairing': 'fifo_per_symbol',
                      'recorded_trades': len(trades), 'flat_trades': len(flats),
                      'realized_pnl': sum(profits) if profits else None, **_fifo_meta})

    def cleanup(self) -> None:
        self._initialized = False
        self._config = None
        self._trade_history.clear()
        if hasattr(self,'_positions'): self._positions.clear()
        self.logger.info("均值回归策略已清理")

