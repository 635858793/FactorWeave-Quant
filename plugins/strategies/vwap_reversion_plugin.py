#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
VWAP均值回归策略插件

功能：
1. 基于VWAP的价格偏离度计算
2. 价格偏离VWAP时进行反向交易
3. 支持多种参数配置
4. 企业级插件架构
"""

from loguru import logger
import pandas as pd
import numpy as np
from typing import List,Tuple, Union
from datetime import datetime
from typing import Dict, Any

from core.strategy_extensions import (
    IStrategyPlugin,
    StrategyInfo,
    StrategyType,
    RiskLevel,
    TimeFrame,
    ParameterDef,
    Signal,
    SignalType,
    TradeResult,
    TradeAction,
    TradeStatus,
    Position,
    TradingPerformanceMetrics,
    StandardMarketData,
    StrategyContext
)
from core.plugin_types import AssetType


def _check_df_identity_time(df, *symbol_candidates):
    """身份/时间门:身份列与声明标的互核;时间索引单调/无重复/不未来(300s)。"""
    from core.symbol_identity import symbols_match, validate_identity_columns
    _declared = [str(c).strip() for c in symbol_candidates
                 if c is not None and str(c).strip()
                 and str(c).strip().upper() != 'UNKNOWN']
    for _c in _declared[1:]:
        if not symbols_match(_c, _declared[0]):
            return None, 'symbol_mismatch'
    _expected = _declared[0] if _declared else None
    try:
        validate_identity_columns(df, expected=_expected)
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


class VWAPReversionPlugin(IStrategyPlugin):
    """VWAP均值回归策略插件"""
    
    def __init__(self):
        """初始化策略插件"""
        self._strategy_info = self._create_strategy_info()
        self._parameters = {}
        self._context = None
        self._positions = {}
        self._trade_results = []
        self._initialized = False
        self._disposed = True

    @property
    def plugin_info(self) -> Dict[str, Any]:
        """获取插件基本信息"""
        return {
            "name": "vwap_reversion",
            "display_name": "VWAP均值回归策略",
            "version": "1.0.0",
            "author": "FactorWeave-Quant Team",
            "description": "价格偏离VWAP时进行反向交易",
            "compatibility": "hikyuu-ui v2.0+"
        }
    
    def _create_strategy_info(self) -> StrategyInfo:
        """创建策略信息"""
        return StrategyInfo(
            name="vwap_reversion",
            display_name="VWAP均值回归策略",
            description="价格偏离VWAP时进行反向交易",
            version="1.0.0",
            author="FactorWeave-Quant Team",
            strategy_type=StrategyType.MEAN_REVERSION,
            parameters=[
                ParameterDef(
                    name="deviation_threshold",
                    type=float,
                    default_value=0.02,
                    description="偏离阈值",
                    min_value=0.001,
                    max_value=0.1,
                    required=True
                ),
                ParameterDef(
                    name="hold_period",
                    type=int,
                    default_value=3,
                    description="持有周期",
                    min_value=1,
                    max_value=20,
                    required=True
                ),
                ParameterDef(
                    name="min_turnover_rate",
                    type=float,
                    default_value=0.5,
                    description="最小换手率",
                    min_value=0.1,
                    max_value=10.0,
                    required=False
                )
            ],
            supported_assets=[AssetType.STOCK_A, AssetType.STOCK_B, AssetType.STOCK_HK],
            time_frames=[
                TimeFrame.DAY_1,
                TimeFrame.WEEK_1
            ],
            risk_level=RiskLevel.MEDIUM,
            tags=["mean_reversion", "technical", "stock"],
            created_at=datetime.now(),
            updated_at=datetime.now()
        )
    
    def get_strategy_info(self) -> StrategyInfo:
        """获取策略信息"""
        return __import__('copy').deepcopy(self._strategy_info)
    
    def initialize_strategy(self, context: StrategyContext, parameters: Dict[str, Any]) -> bool:
        """初始化策略"""
        try:
            if not isinstance(parameters, dict):
                logger.error(f"参数须为dict: {type(parameters).__name__}")
                self._initialized = False; self._disposed = True
                return False
            # 深拷贝后验证(validate 会清洗回写),不持有调用方活引用/不改调用方
            _params = __import__('copy').deepcopy(parameters)
            is_valid, error_msg = self.validate_parameters(_params)
            if not is_valid:
                logger.error(f"参数验证失败: {error_msg}")
                self._initialized = False; self._disposed = True
                return False

            self._parameters = _params
            self._context = context
            self._positions = {}
            self._trade_results = []
            self._initialized = True
            self._disposed = False

            logger.info(f"VWAP均值回归策略初始化成功，参数: {self._parameters}")
            return True
        except Exception as e:
            self._initialized = False; self._disposed = True
            logger.error(f"策略初始化失败: {e}")
            return False
    
    def generate_signals(self, market_data: Union[StandardMarketData, pd.DataFrame], context: StrategyContext) -> List[Signal]:
        """生成交易信号"""
        self.last_signal_error = None
        if getattr(self, '_disposed', False) or (
                '_initialized' in self.__dict__ and not self._initialized):
            self.last_signal_error = 'disposed_or_uninitialized'
            return []
        try:
            signals = []

            # 处理不同类型的输入(df 深拷贝,不改调用方数据)
            if isinstance(market_data, pd.DataFrame):
                df = market_data.copy(deep=True)
                _declared = (getattr(context, 'symbol', None),)
            else:
                df = market_data.to_dataframe().copy(deep=True)
                _declared = (getattr(market_data, 'symbol', None),
                             getattr(context, 'symbol', None))
            symbol, _gate_err = _check_df_identity_time(df, *_declared)
            if _gate_err:
                self.last_signal_error = _gate_err
                return []
            
            logger.info(f"开始生成VWAP信号，数据长度: {len(df)}, 股票: {symbol}")
            
            # 检查数据是否包含必需的列
            required_cols = ['vwap', 'close', 'turnover_rate']
            missing_cols = [col for col in required_cols if col not in df.columns]
            if missing_cols:
                self.last_signal_error = f'missing_columns:{missing_cols}'
                logger.error(f"数据缺少必需列: {missing_cols}, 股票: {symbol}")
                return signals
            
            # 获取参数
            threshold = self._parameters.get('deviation_threshold', 0.02)
            min_turnover = self._parameters.get('min_turnover_rate', 0.5)
            
            logger.debug(f"VWAP策略参数: threshold={threshold}, min_turnover={min_turnover}")
            
            # 检查VWAP稳定性（跳过前20个数据点）
            vwap_stability_period = 20
            if len(df) <= vwap_stability_period:
                self.last_signal_error = 'insufficient_data'
                logger.warning(f"数据长度不足 {vwap_stability_period} 个周期，VWAP可能不稳定: {len(df)}")
                return signals
            
            # 计算偏离度
            df['vwap_deviation'] = (df['close'] - df['vwap']) / df['vwap']
            
            # 流动性过滤
            df['is_liquid'] = df['turnover_rate'] > min_turnover
            
            # 统计流动性
            liquid_count = df['is_liquid'].sum()
            logger.debug(f"流动性充足的数据点: {liquid_count}/{len(df)}")
            
            # 从稳定期开始生成信号（向量化条件判断）
            d_vals = df['vwap_deviation'].values
            c_vals = df['close'].values
            l_vals = df['is_liquid'].values
            vwap_stability_period = 20

            n = len(df)
            signals = []
            if not np.isfinite(np.asarray(d_vals[vwap_stability_period:], dtype=float)).any():
                self.last_signal_error = 'non_finite_deviation'
                return signals
            buy_count = sell_count = hold_count = 0

            for i in range(vwap_stability_period, n):
                deviation = d_vals[i]
                current_price = c_vals[i]
                is_liquid = l_vals[i]
                if isinstance(deviation, bool) or isinstance(current_price, bool) \
                        or not np.isfinite(deviation) or not np.isfinite(current_price) \
                        or current_price <= 0:
                    continue

                signal_type = SignalType.HOLD
                strength = 0.0
                reason = ""

                if is_liquid:
                    if deviation < -threshold:
                        signal_type = SignalType.BUY
                        strength = min(abs(deviation), 1.0)
                        reason = f"价格低于VWAP {abs(deviation):.4f}，且流动性充足"
                        buy_count += 1
                    elif deviation > threshold:
                        signal_type = SignalType.SELL
                        strength = min(deviation, 1.0)
                        reason = f"价格高于VWAP {deviation:.4f}，且流动性充足"
                        sell_count += 1
                    else:
                        hold_count += 1
                else:
                    hold_count += 1
                
                if signal_type != SignalType.HOLD:
                    current_date = df.index[i]
                    signal = Signal(
                        symbol=symbol,
                        signal_type=signal_type,
                        strength=strength,
                        timestamp=current_date,
                        price=current_price,
                        reason=reason,
                        metadata={
                            'vwap_deviation': deviation,
                            'is_liquid': is_liquid,
                            'deviation_threshold': threshold
                        }
                    )
                    signals.append(signal)
            
            logger.info(f"生成了 {len(signals)} 个信号: {symbol}, 买入={buy_count}, 卖出={sell_count}, 持有={hold_count}")
            
            # 发布信号生成事件
            if signals:
                try:
                    from core.events import SignalGeneratedEvent, get_event_bus
                    event = SignalGeneratedEvent(
                        strategy_id=self._strategy_info.name,
                        strategy_name=self._strategy_info.display_name,
                        signals=[{
                            'signal_type': s.signal_type.value,
                            'symbol': s.symbol,
                            'strength': s.strength,
                            'timestamp': s.timestamp.isoformat() if hasattr(s.timestamp, 'isoformat') else str(s.timestamp),
                            'price': s.price,
                            'reason': s.reason
                        } for s in signals],
                        symbol=symbol,
                        priority=1,
                        timestamp=datetime.now(),
                        source="vwap_reversion_strategy",
                        data={'plugin_type': 'vwap_reversion'}
                    )
                    get_event_bus().publish(event)
                except Exception as event_error:
                    logger.warning(f"发布VWAP策略信号事件失败: {event_error}")
            
            return signals
        except Exception as e:
            self.last_signal_error = str(e)
            logger.error(f"生成信号失败: {e}")
            return []
    
    def execute_trade(self, signal: Signal, context: StrategyContext) -> TradeResult:
        """执行交易"""
        _action = TradeAction.ADJUST
        try:
            from plugins.strategies._trade_guard import map_signal_action as _map, validate_trade_inputs as _vti
            _cap, _rate = _vti(signal, context)
            _action = _map(signal.signal_type, SignalType, TradeAction)
            # 数量按资金10%整手算,买不起一手拒绝成交不强凑100股
            import math as _m
            if not (_m.isfinite(signal.price) and signal.price > 0):
                raise ValueError(f"信号价格非法: {signal.price!r}")
            _alloc = getattr(context, 'initial_capital', 0) or 0
            quantity = int(_alloc * 0.1 / signal.price // 100) * 100
            if quantity < 100:
                raise ValueError(f"资金不足一手: alloc={_alloc} price={signal.price}")
            trade_result = TradeResult(
                trade_id=f"trade_{datetime.now().timestamp()}_{signal.symbol}",
                symbol=signal.symbol,
                action=_action,
                quantity=quantity,
                price=signal.price,
                timestamp=signal.timestamp,
                commission=signal.price * quantity * _rate,
                status=TradeStatus.SIMULATED,
                metadata={
                    'signal_strength': signal.strength,
                    'signal_reason': signal.reason,
                    'vwap_deviation': signal.metadata.get('vwap_deviation', 0.0)
                }
            )
            
            self._trade_results.append(trade_result)
            logger.info(f"执行交易成功: {trade_result.trade_id}")
            return trade_result
        except Exception as e:
            logger.error(f"执行交易失败: {e}")
            return TradeResult(
                trade_id=f"trade_{datetime.now().timestamp()}_{signal.symbol}",
                symbol=signal.symbol,
                action=_action,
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
        """清理资源(终态:cleanup 后 generate_signals 不得复活出信号)"""
        self._parameters = {}
        self._context = None
        self._positions = {}
        self._trade_results = []
        self._initialized = False
        self._disposed = True
        logger.info("策略资源清理完成")
    
    def validate_parameters(self, parameters: Dict[str, Any]) -> Tuple[bool, str]:
        """验证策略参数"""
        try:
            if not isinstance(parameters, dict):
                return False, f"parameters须为dict: {type(parameters).__name__}"
            # 调用父类的验证方法(未知键/bool/截断/域外由父类 strict 校验)
            result = super().validate_parameters(parameters)
            if not result[0]:
                return result
            
            # 自定义验证逻辑
            if 'deviation_threshold' in parameters:
                value = parameters['deviation_threshold']
                if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or abs(value) == float('inf') or value <= 0 or value > 0.1:
                    return False, "deviation_threshold必须是0-0.1之间的正数"
            
            if 'hold_period' in parameters:
                value = parameters['hold_period']
                if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > 20:
                    return False, "hold_period必须是1-20之间的整数"
            
            if 'min_turnover_rate' in parameters:
                value = parameters['min_turnover_rate']
                if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or abs(value) == float('inf') or value < 0.1 or value > 10.0:
                    return False, "min_turnover_rate必须是0.1-10.0之间的正数"
            
            return True, "参数验证通过"
        except Exception as e:
            return False, f"参数验证失败: {e}"