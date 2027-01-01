#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
复权价格动量策略插件

功能：
1. 基于复权价格计算动量
2. 生成买入卖出信号
3. 支持多种参数配置
4. 企业级插件架构
"""

from loguru import logger
import pandas as pd
import numpy as np
from typing import List,Tuple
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


class AdjMomentumPlugin(IStrategyPlugin):
    """复权价格动量策略插件"""
    
    def __init__(self):
        """初始化策略插件"""
        self._strategy_info = self._create_strategy_info()
        self._disposed=True
        self._parameters = {}
        self._context = None
        self._positions = {}
        self._trade_results = []
    
    @property
    def plugin_info(self) -> Dict[str, Any]:
        """获取插件基本信息"""
        return {
            "name": "adj_momentum",
            "display_name": "复权价格动量策略",
            "version": "1.0.0",
            "author": "FactorWeave-Quant Team",
            "description": "基于复权价格计算真实动量，选择动量最强的股票",
            "compatibility": "hikyuu-ui v2.0+"
        }
    
    def _create_strategy_info(self) -> StrategyInfo:
        """创建策略信息"""
        return StrategyInfo(
            name="adj_momentum",
            display_name="复权价格动量策略",
            description="基于复权价格计算真实动量，选择动量最强的股票",
            version="1.0.0",
            author="FactorWeave-Quant Team",
            strategy_type=StrategyType.MOMENTUM,
            parameters=[
                ParameterDef(
                    name="lookback_period",
                    type=int,
                    default_value=20,
                    description="动量计算周期",
                    min_value=1,
                    max_value=200,
                    required=True
                ),
                ParameterDef(
                    name="top_n",
                    type=int,
                    default_value=10,
                    description="选择前N只股票",
                    min_value=1,
                    max_value=100,
                    required=True
                ),
                ParameterDef(
                    name="signal_strength_threshold",
                    type=float,
                    default_value=0.01,
                    description="信号强度阈值",
                    min_value=0.0,
                    max_value=0.1,
                    required=False
                )
            ],
            supported_assets=[AssetType.STOCK_A],
            time_frames=[
                TimeFrame.DAY_1,
                TimeFrame.WEEK_1,
                TimeFrame.MONTH_1
            ],
            risk_level=RiskLevel.MEDIUM,
            tags=["momentum", "technical", "stock"],
            created_at=datetime.now(),
            updated_at=datetime.now()
        )
    
    def get_strategy_info(self) -> StrategyInfo:
        """获取策略信息"""
        return __import__('copy').deepcopy(self._strategy_info)
    
    def initialize_strategy(self, context: StrategyContext, parameters: Dict[str, Any]) -> bool:
        """初始化策略"""
        try:
            # 验证参数
            is_valid, error_msg = self.validate_parameters(parameters)
            if not is_valid:
                logger.error(f"参数验证失败: {error_msg}")
                self._disposed = True
                return False
            
            # 设置参数
            self._parameters = __import__('copy').deepcopy(parameters)
            self._disposed=False
            self._context = context
            self._positions = {}
            self._trade_results = []
            
            logger.info(f"复权价格动量策略初始化成功，参数: {self._parameters}")
            return True
        except Exception as e:
            logger.error(f"策略初始化失败: {e}")
            return False
    
    def generate_signals(self, data: pd.DataFrame) -> List[Signal]:
        """生成交易信号"""
        self.last_signal_error = None
        try:
            signals = []
            if getattr(self,'_disposed',False) or not getattr(self,'_parameters',None):
                self.last_signal_error='disposed_or_uninitialized'; return []
            # 全身份列逐行互核(含 ts_code):任一行未知/冲突整批拒绝,
            # 不只查首列、不 dropna 放行半数 NaN 身份行
            from core.symbol_identity import validate_identity_columns as _vic
            _cur = getattr(self, '_current_symbol', None)
            try:
                _canon = _vic(data, expected=_cur or None)
            except Exception:
                self.last_signal_error='identity_missing_or_conflict'; return []
            _id_cols = [c for c in ('symbol','code','stock_code','ts_code')
                        if c in data.columns]
            _dsym = str(data[_id_cols[0]].iloc[0]).strip() if _id_cols and len(data) else None
            symbol = _cur or _dsym
            if not symbol or str(symbol).strip().upper()=='UNKNOWN' or _canon is None and not _cur:
                self.last_signal_error='symbol_unknown_or_mismatch'; return []
            
            # 检查数据是否包含复权价格列，如果没有，使用close列作为替代
            price_column = 'adj_close'
            if price_column not in data.columns or data[price_column].isnull().all():
                # 不假设adj=close,除权跳空会污染动量;故障须置标记不冒充无信号
                self.last_signal_error = 'missing_adj_close'
                logger.warning(f"数据缺少adj_close列,不发信号: {symbol}")
                return []
            
            # 获取参数
            lookback = self._parameters.get('lookback_period', 20)
            threshold = self._parameters.get('signal_strength_threshold', 0.01)
            
            if price_column not in data.columns:
                self.last_signal_error = 'missing_price_column'
                logger.warning(f"数据缺少价格列(close/adj_close): {symbol}")
                return []
            data = data.copy()  # 不污染调用方 DataFrame
            data['momentum'] = data[price_column].pct_change(lookback)
            momentum_values = data['momentum'].values.astype(np.float64)
            # 只有 adj_close 时旧版 data['close'] 直接 KeyError 被吞成空信号
            close_values = data[price_column].values.astype(np.float64)
            date_index = data.index

            valid_mask = np.arange(len(data)) >= lookback
            if len(data) <= lookback:
                self.last_signal_error = 'insufficient_data'
                return []
            if not np.isfinite(momentum_values[valid_mask]).any():
                self.last_signal_error = 'non_finite_momentum'
                return []

            # 状态跃迁才发: 旧版动量持续超阈值每根重复发买入信号
            state = np.where(momentum_values > threshold, 1,
                             np.where(momentum_values < -threshold, -1, 0))
            state[~valid_mask] = 0
            prev = np.roll(state, 1); prev[0] = 0
            buy_mask = valid_mask & (state == 1) & (prev != 1)
            sell_mask = valid_mask & (state == -1) & (prev != -1)

            for i in np.where(buy_mask)[0]:
                momentum = float(momentum_values[i])
                signal = Signal(
                    symbol=symbol,
                    signal_type=SignalType.BUY,
                    strength=min(momentum, 1.0),
                    timestamp=date_index[i],
                    price=float(close_values[i]),
                    reason=f"动量为正且超过阈值: {momentum:.4f}",
                    metadata={
                        'momentum': momentum,
                        'lookback_period': lookback,
                        'price_column': price_column
                    }
                )
                signals.append(signal)

            for i in np.where(sell_mask)[0]:
                momentum = float(momentum_values[i])
                signal = Signal(
                    symbol=symbol,
                    signal_type=SignalType.SELL,
                    strength=min(abs(momentum), 1.0),
                    timestamp=date_index[i],
                    price=float(close_values[i]),
                    reason=f"动量为负且超过阈值: {momentum:.4f}",
                    metadata={
                        'momentum': momentum,
                        'lookback_period': lookback,
                        'price_column': price_column
                    }
                )
                signals.append(signal)
            
            logger.info(f"生成了 {len(signals)} 个信号: {symbol}")
            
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
                        source="adj_momentum_strategy",
                        data={'plugin_type': 'adj_momentum'}
                    )
                    get_event_bus().publish(event)
                except Exception as event_error:
                    logger.warning(f"发布动量策略信号事件失败: {event_error}")
            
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
                    'signal_reason': signal.reason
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
        """清理资源"""
        self._parameters = {}
        self._context = None
        self._positions = {}
        self._trade_results = []
        logger.info("策略资源清理完成")
    
    def validate_parameters(self, parameters: Dict[str, Any]) -> Tuple[bool, str]:
        """验证策略参数"""
        try:
            # 调用父类的验证方法
            result = super().validate_parameters(parameters)
            if not result[0]:
                return result
            
            # 自定义验证逻辑
            if 'lookback_period' in parameters:
                value = parameters['lookback_period']
                if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > 200:
                    return False, "lookback_period必须是1-200之间的整数"
            
            if 'top_n' in parameters:
                value = parameters['top_n']
                if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > 100:
                    return False, "top_n必须是1-100之间的整数"
            
            return True, "参数验证通过"
        except Exception as e:
            return False, f"参数验证失败: {e}"