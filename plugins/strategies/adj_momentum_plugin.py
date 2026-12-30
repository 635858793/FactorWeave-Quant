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
        return self._strategy_info
    
    def initialize_strategy(self, context: StrategyContext, parameters: Dict[str, Any]) -> bool:
        """初始化策略"""
        try:
            # 验证参数
            is_valid, error_msg = self.validate_parameters(parameters)
            if not is_valid:
                logger.error(f"参数验证失败: {error_msg}")
                return False
            
            # 设置参数
            self._parameters = parameters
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
        try:
            signals = []
            
            symbol = getattr(self, '_current_symbol', getattr(data, 'symbol', 'UNKNOWN') if hasattr(data, 'symbol') else 'UNKNOWN')
            
            # 检查数据是否包含复权价格列，如果没有，使用close列作为替代
            price_column = 'adj_close'
            if price_column not in data.columns or data[price_column].isnull().all():
                # 不假设adj=close,除权跳空会污染动量
                logger.warning(f"数据缺少adj_close列,不发信号: {symbol}")
                return []
            
            # 获取参数
            lookback = self._parameters.get('lookback_period', 20)
            threshold = self._parameters.get('signal_strength_threshold', 0.01)
            
            if price_column not in data.columns:
                logger.warning(f"数据缺少价格列(close/adj_close): {symbol}")
                return []
            data = data.copy()  # 不污染调用方 DataFrame
            data['momentum'] = data[price_column].pct_change(lookback)
            momentum_values = data['momentum'].values.astype(np.float64)
            # 只有 adj_close 时旧版 data['close'] 直接 KeyError 被吞成空信号
            close_values = data[price_column].values.astype(np.float64)
            date_index = data.index

            valid_mask = np.arange(len(data)) >= lookback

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
            logger.error(f"生成信号失败: {e}")
            return []
    
    def execute_trade(self, signal: Signal, context: StrategyContext) -> TradeResult:
        """执行交易"""
        try:
            # 创建交易结果
            trade_result = TradeResult(
                trade_id=f"trade_{datetime.now().timestamp()}_{signal.symbol}",
                symbol=signal.symbol,
                action=TradeAction.OPEN_LONG if signal.signal_type == SignalType.BUY else TradeAction.CLOSE_LONG,
                quantity=100,  # 简化处理，实际应根据资金和风险计算
                price=signal.price,
                timestamp=signal.timestamp,
                commission=signal.price * 100 * context.commission_rate,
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
                action=TradeAction.OPEN_LONG if signal.signal_type == SignalType.BUY else TradeAction.CLOSE_LONG,
                quantity=0,
                price=signal.price,
                timestamp=signal.timestamp,
                commission=0,
                status=TradeStatus.ERROR,
                error_message=str(e)
            )
    
    def update_position(self, trade_result: TradeResult, context: StrategyContext) -> Position:
        """更新持仓"""
        try:
            symbol = trade_result.symbol
            
            # 创建或更新持仓
            if symbol not in self._positions:
                self._positions[symbol] = {
                    'quantity': 0,
                    'avg_price': 0.0,
                    'current_price': trade_result.price
                }
            
            position_data = self._positions[symbol]
            
            if trade_result.action == TradeAction.OPEN_LONG:
                # 开仓
                total_cost = position_data['avg_price'] * position_data['quantity'] + trade_result.price * trade_result.quantity
                total_quantity = position_data['quantity'] + trade_result.quantity
                position_data['avg_price'] = total_cost / total_quantity if total_quantity > 0 else 0.0
                position_data['quantity'] = total_quantity
            elif trade_result.action == TradeAction.CLOSE_LONG:
                # 平仓
                position_data['quantity'] = max(0, position_data['quantity'] - trade_result.quantity)
                if position_data['quantity'] == 0:
                    position_data['avg_price'] = 0.0
            
            position_data['current_price'] = trade_result.price
            
            # 计算持仓信息
            market_value = position_data['quantity'] * position_data['current_price']
            unrealized_pnl = position_data['quantity'] * (position_data['current_price'] - position_data['avg_price'])
            
            # 创建持仓对象
            position = Position(
                symbol=symbol,
                quantity=position_data['quantity'],
                avg_price=position_data['avg_price'],
                current_price=position_data['current_price'],
                market_value=market_value,
                unrealized_pnl=unrealized_pnl,
                realized_pnl=0.0,  # 简化处理，实际应累加已平仓盈亏
                timestamp=trade_result.timestamp
            )
            
            logger.info(f"更新持仓成功: {symbol}, 持仓数量: {position.quantity}")
            return position
        except Exception as e:
            logger.error(f"更新持仓失败: {e}")
            raise
    
    def calculate_performance(self, context: StrategyContext) -> TradingPerformanceMetrics:
        """计算策略性能"""
        try:
            # 简化处理，实际应基于交易结果和持仓计算
            return TradingPerformanceMetrics(
                total_return=0.0,
                annual_return=0.0,
                sharpe_ratio=0.0,
                max_drawdown=0.0,
                win_rate=0.0,
                profit_factor=0.0,
                total_trades=len(self._trade_results),
                winning_trades=0,
                losing_trades=0,
                avg_win=0.0,
                avg_loss=0.0,
                start_date=context.start_date,
                end_date=context.end_date
            )
        except Exception as e:
            logger.error(f"计算性能指标失败: {e}")
            raise
    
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
                if not isinstance(value, int) or value < 1 or value > 200:
                    return False, "lookback_period必须是1-200之间的整数"
            
            if 'top_n' in parameters:
                value = parameters['top_n']
                if not isinstance(value, int) or value < 1 or value > 100:
                    return False, "top_n必须是1-100之间的整数"
            
            return True, "参数验证通过"
        except Exception as e:
            return False, f"参数验证失败: {e}"