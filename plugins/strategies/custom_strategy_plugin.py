from loguru import logger
"""
自定义策略框架插件

提供策略开发基础框架，支持：
- Python策略开发
- 策略开发工具
- 策略模板
- 灵活的策略定制
"""

import pandas as pd
import numpy as np
from typing import Dict, List, Any, Optional, Union, Tuple, Callable
from datetime import datetime
from dataclasses import dataclass
import inspect
import importlib.util
from pathlib import Path

# 项目内部导入
from core.strategy_extensions import (
    IStrategyPlugin, StrategyInfo, ParameterDef, Signal, TradeResult, Position,
    TradingPerformanceMetrics, StandardMarketData, StrategyContext,
    StrategyType, SignalType, TradeAction, TradeStatus, RiskLevel,
    AssetType, TimeFrame
)
from core.trading.trading_mode import ModeAwareMixin

logger = logger


# 模板参数域(与插件 ParameterDef 一致):name -> (kind, min, max)
_TEMPLATE_PARAM_SPEC = {
    'sma_period': ('int', 5, 200),
    'ema_period': ('int', 5, 100),
    'rsi_period': ('int', 5, 50),
    'oversold_level': ('float', 10.0, 40.0),
    'overbought_level': ('float', 60.0, 90.0),
    'macd_fast': ('int', 5, 30),
    'macd_slow': ('int', 15, 50),
    'macd_signal': ('int', 5, 20),
    'bollinger_period': ('int', 10, 50),
    'bollinger_std': ('float', 1.0, 3.0),
    'position_size': ('int', 1, 10000),
}
_TEMPLATE_NAMES = ('TrendFollowing', 'MeanReversion', 'Momentum', 'BollingerBands')


def _validate_template_config(config):
    """模板 config 严格校验:未知键/bool/NaN/Inf/截断/域外拒绝,返回清洗副本。"""
    import copy as _copy, math as _m
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise ValueError(f"config须为dict: {type(config).__name__}")
    _unknown = set(config) - set(_TEMPLATE_PARAM_SPEC) - {'strategy_template'}
    if _unknown:
        raise ValueError(f"未知参数拒绝静默忽略: {sorted(map(str, _unknown))}")
    cleaned = {}
    if 'strategy_template' in config:
        _t = config['strategy_template']
        if _t not in _TEMPLATE_NAMES:
            raise ValueError(f"strategy_template非法: {_t!r}")
        cleaned['strategy_template'] = _t
    for _name, (_kind, _lo, _hi) in _TEMPLATE_PARAM_SPEC.items():
        if _name not in config:
            continue
        _v = config[_name]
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
    if cleaned.get('macd_fast', 12) >= cleaned.get('macd_slow', 26):
        raise ValueError("macd_fast须<macd_slow")
    if cleaned.get('oversold_level', 30.0) >= cleaned.get('overbought_level', 70.0):
        raise ValueError("oversold_level须<overbought_level")
    return _copy.deepcopy(cleaned)


class CustomStrategyBase:
    """自定义策略基类"""

    def __init__(self):
        self.name = "CustomStrategy"
        self.description = "自定义策略"
        self.parameters = {}
        self.positions = {}
        self.trades = []
        self.indicators = {}
        self._initialized = False

    def initialize(self, config: dict = None, parameters: dict = None) -> bool:
        """初始化策略:兼容 initialize(config) 与插件 initialize(context, parameters)。
        参数域校验不过返回 False 且不应用(不恒 True)。"""
        try:
            _cfg = parameters if parameters is not None else (
                config if isinstance(config, dict) or config is None else None)
            if _cfg is None and config is not None and parameters is None:
                return False
            self.parameters = _validate_template_config(_cfg)
            self._initialized = True
            return True
        except Exception as e:
            self._initialized = False
            logger.error(f"自定义策略模板初始化失败: {e}")
            return False

    def on_bar(self, market_data: StandardMarketData, context: StrategyContext) -> List[Signal]:
        """K线更新事件"""
        return []

    def calculate_indicators(self, df: pd.DataFrame) -> Dict[str, pd.Series]:
        """计算技术指标"""
        indicators = {}

        # 简单移动平均
        if 'sma_period' in self.parameters:
            period = self.parameters['sma_period']
            indicators['sma'] = df['close'].rolling(window=period).mean()

        # 指数移动平均
        if 'ema_period' in self.parameters:
            period = self.parameters['ema_period']
            indicators['ema'] = df['close'].ewm(span=period).mean()

        # RSI
        if 'rsi_period' in self.parameters:
            period = self.parameters['rsi_period']
            delta = df['close'].diff()
            gain = (delta.where(delta > 0, 0)).rolling(window=period).mean()
            loss = (-delta.where(delta < 0, 0)).rolling(window=period).mean()
            rs = gain / loss
            indicators['rsi'] = 100 - (100 / (1 + rs))

        # MACD
        if 'macd_fast' in self.parameters and 'macd_slow' in self.parameters:
            fast = self.parameters['macd_fast']
            slow = self.parameters['macd_slow']
            signal_period = self.parameters.get('macd_signal', 9)

            ema_fast = df['close'].ewm(span=fast).mean()
            ema_slow = df['close'].ewm(span=slow).mean()
            macd_line = ema_fast - ema_slow
            signal_line = macd_line.ewm(span=signal_period).mean()

            indicators['macd'] = macd_line
            indicators['macd_signal'] = signal_line
            indicators['macd_histogram'] = macd_line - signal_line

        # 布林带
        if 'bollinger_period' in self.parameters:
            period = self.parameters['bollinger_period']
            std_dev = self.parameters.get('bollinger_std', 2.0)

            sma = df['close'].rolling(window=period).mean()
            std = df['close'].rolling(window=period).std()

            indicators['bollinger_upper'] = sma + (std * std_dev)
            indicators['bollinger_middle'] = sma
            indicators['bollinger_lower'] = sma - (std * std_dev)

        return indicators

    def generate_signal(self, symbol: str, signal_type: SignalType, price: float,
                        timestamp: datetime, reason: str = "", strength: float = 1.0) -> Signal:
        """生成交易信号"""
        return Signal(
            symbol=symbol,
            signal_type=signal_type,
            strength=strength,
            timestamp=timestamp,
            price=price,
            reason=reason,
            metadata={'custom_strategy': True}
        )


class TrendFollowingTemplate(CustomStrategyBase):
    """趋势跟踪策略模板"""

    def __init__(self):
        super().__init__()
        self.name = "TrendFollowing"
        self.description = "基于移动平均线的趋势跟踪策略"

    def on_bar(self, market_data: StandardMarketData, context: StrategyContext) -> List[Signal]:
        """K线更新事件"""
        df = market_data.to_dataframe()
        if len(df) < 20:  # 需要足够的数据
            return []

        # 计算指标
        indicators = self.calculate_indicators(df)

        signals = []
        current_price = df['close'].iloc[-1]
        current_time = df.index[-1]

        if 'sma' in indicators:
            sma = indicators['sma']

            # 价格突破均线买入
            if (df['close'].iloc[-1] > sma.iloc[-1] and
                    df['close'].iloc[-2] <= sma.iloc[-2]):

                signal = self.generate_signal(
                    symbol=market_data.symbol,
                    signal_type=SignalType.BUY,
                    price=current_price,
                    timestamp=current_time,
                    reason="价格突破移动平均线"
                )
                signals.append(signal)

            # 价格跌破均线卖出
            elif (df['close'].iloc[-1] < sma.iloc[-1] and
                  df['close'].iloc[-2] >= sma.iloc[-2]):

                signal = self.generate_signal(
                    symbol=market_data.symbol,
                    signal_type=SignalType.SELL,
                    price=current_price,
                    timestamp=current_time,
                    reason="价格跌破移动平均线"
                )
                signals.append(signal)

        return signals


class MeanReversionTemplate(CustomStrategyBase):
    """均值回归策略模板"""

    def __init__(self):
        super().__init__()
        self.name = "MeanReversion"
        self.description = "基于RSI的均值回归策略"

    def on_bar(self, market_data: StandardMarketData, context: StrategyContext) -> List[Signal]:
        """K线更新事件"""
        df = market_data.to_dataframe()
        if len(df) < 20:
            return []

        # 计算指标
        indicators = self.calculate_indicators(df)

        signals = []
        current_price = df['close'].iloc[-1]
        current_time = df.index[-1]

        if 'rsi' in indicators:
            rsi = indicators['rsi']
            oversold = self.parameters.get('oversold_level', 30)
            overbought = self.parameters.get('overbought_level', 70)

            # RSI超卖买入
            if rsi.iloc[-1] < oversold:
                signal = self.generate_signal(
                    symbol=market_data.symbol,
                    signal_type=SignalType.BUY,
                    price=current_price,
                    timestamp=current_time,
                    reason=f"RSI超卖 ({rsi.iloc[-1]:.2f})"
                )
                signals.append(signal)

            # RSI超买卖出
            elif rsi.iloc[-1] > overbought:
                signal = self.generate_signal(
                    symbol=market_data.symbol,
                    signal_type=SignalType.SELL,
                    price=current_price,
                    timestamp=current_time,
                    reason=f"RSI超买 ({rsi.iloc[-1]:.2f})"
                )
                signals.append(signal)

        return signals


class MomentumTemplate(CustomStrategyBase):
    """动量策略模板"""

    def __init__(self):
        super().__init__()
        self.name = "Momentum"
        self.description = "基于MACD的动量策略"

    def on_bar(self, market_data: StandardMarketData, context: StrategyContext) -> List[Signal]:
        """K线更新事件"""
        df = market_data.to_dataframe()
        if len(df) < 30:
            return []

        # 计算指标
        indicators = self.calculate_indicators(df)

        signals = []
        current_price = df['close'].iloc[-1]
        current_time = df.index[-1]

        if 'macd' in indicators and 'macd_signal' in indicators:
            macd = indicators['macd']
            signal_line = indicators['macd_signal']

            # MACD金叉买入
            if (macd.iloc[-1] > signal_line.iloc[-1] and
                    macd.iloc[-2] <= signal_line.iloc[-2]):

                signal = self.generate_signal(
                    symbol=market_data.symbol,
                    signal_type=SignalType.BUY,
                    price=current_price,
                    timestamp=current_time,
                    reason="MACD金叉"
                )
                signals.append(signal)

            # MACD死叉卖出
            elif (macd.iloc[-1] < signal_line.iloc[-1] and
                  macd.iloc[-2] >= signal_line.iloc[-2]):

                signal = self.generate_signal(
                    symbol=market_data.symbol,
                    signal_type=SignalType.SELL,
                    price=current_price,
                    timestamp=current_time,
                    reason="MACD死叉"
                )
                signals.append(signal)

        return signals


class BollingerBandsTemplate(CustomStrategyBase):
    """布林带策略模板"""

    def __init__(self):
        super().__init__()
        self.name = "BollingerBands"
        self.description = "基于布林带的突破策略"

    def on_bar(self, market_data: StandardMarketData, context: StrategyContext) -> List[Signal]:
        """K线更新事件"""
        df = market_data.to_dataframe()
        if len(df) < 20:
            return []

        # 计算指标
        indicators = self.calculate_indicators(df)

        signals = []
        current_price = df['close'].iloc[-1]
        current_time = df.index[-1]

        if 'bollinger_upper' in indicators and 'bollinger_lower' in indicators:
            upper = indicators['bollinger_upper']
            lower = indicators['bollinger_lower']

            # 价格跌破下轨买入
            if (df['close'].iloc[-1] < lower.iloc[-1] and
                    df['close'].iloc[-2] >= lower.iloc[-2]):

                signal = self.generate_signal(
                    symbol=market_data.symbol,
                    signal_type=SignalType.BUY,
                    price=current_price,
                    timestamp=current_time,
                    reason="价格跌破布林带下轨"
                )
                signals.append(signal)

            # 价格突破上轨卖出
            elif (df['close'].iloc[-1] > upper.iloc[-1] and
                  df['close'].iloc[-2] <= upper.iloc[-2]):

                signal = self.generate_signal(
                    symbol=market_data.symbol,
                    signal_type=SignalType.SELL,
                    price=current_price,
                    timestamp=current_time,
                    reason="价格突破布林带上轨"
                )
                signals.append(signal)

        return signals


class CustomStrategyPlugin(IStrategyPlugin):
    """自定义策略框架插件"""

    def __init__(self):
        # 初始化模式感知混入类
        ModeAwareMixin.__init__(self)
        
        self.strategy_instance = None
        self.strategy_type = "TrendFollowing"
        self.current_positions = {}
        self.trade_history = []

        # 可用的策略模板
        self.strategy_templates = {
            'TrendFollowing': TrendFollowingTemplate,
            'MeanReversion': MeanReversionTemplate,
            'Momentum': MomentumTemplate,
            'BollingerBands': BollingerBandsTemplate,
        }

    @property
    def plugin_info(self) -> Dict[str, Any]:
        """获取插件基本信息"""
        return {
            'name': 'Custom Strategy Plugin',
            'version': '1.0.0',
            'author': 'Custom Framework',
            'description': '自定义策略框架插件，提供灵活的Python策略开发环境',
            'supported_templates': list(self.strategy_templates.keys()),
            'supported_features': [
                'python_development', 'technical_indicators', 'strategy_templates',
                'flexible_customization', 'backtesting'
            ]
        }

    def get_strategy_info(self) -> StrategyInfo:
        """获取策略信息"""
        return StrategyInfo(
            name="custom_strategy",
            display_name="自定义策略",
            description="灵活的Python策略开发框架，支持多种策略模板和自定义开发",
            version="1.0.0",
            author="Custom Framework",
            strategy_type=StrategyType.CUSTOM,
            parameters=[
                ParameterDef("strategy_template", str, "TrendFollowing", "策略模板",
                             choices=list(self.strategy_templates.keys())),
                ParameterDef("sma_period", int, 20, "SMA周期", 5, 200),
                ParameterDef("ema_period", int, 12, "EMA周期", 5, 100),
                ParameterDef("rsi_period", int, 14, "RSI周期", 5, 50),
                ParameterDef("oversold_level", float, 30.0, "超卖水平", 10.0, 40.0),
                ParameterDef("overbought_level", float, 70.0, "超买水平", 60.0, 90.0),
                ParameterDef("macd_fast", int, 12, "MACD快线", 5, 30),
                ParameterDef("macd_slow", int, 26, "MACD慢线", 15, 50),
                ParameterDef("macd_signal", int, 9, "MACD信号线", 5, 20),
                ParameterDef("bollinger_period", int, 20, "布林带周期", 10, 50),
                ParameterDef("bollinger_std", float, 2.0, "布林带标准差", 1.0, 3.0),
                ParameterDef("position_size", int, 100, "仓位大小", 1, 10000),
            ],
            supported_assets=[AssetType.STOCK_A, AssetType.INDEX, AssetType.FUND, AssetType.CRYPTO],
            time_frames=[TimeFrame.MINUTE_1, TimeFrame.MINUTE_5, TimeFrame.MINUTE_15,
                         TimeFrame.MINUTE_30, TimeFrame.HOUR_1, TimeFrame.DAY_1],
            risk_level=RiskLevel.MEDIUM,
            tags=["custom", "python", "flexible", "templates"]
        )

    def initialize_strategy(self, context: StrategyContext, parameters: Dict[str, Any]) -> bool:
        """初始化策略"""
        try:
            if parameters is None:
                parameters = {}
            if not isinstance(parameters, dict):
                logger.error(f"参数须为dict: {type(parameters).__name__}")
                self.strategy_instance = None
                return False
            # 先整批校验(未知键/域外拒绝),再选模板
            _cleaned = _validate_template_config(parameters)
            template_name = _cleaned.get('strategy_template', 'TrendFollowing')

            if template_name not in self.strategy_templates:
                logger.error(f"不支持的策略模板: {template_name}")
                self.strategy_instance = None
                return False

            strategy_class = self.strategy_templates[template_name]
            _instance = strategy_class()

            # 回执 strict:"false"/{"success":False} 不假成功
            from core.bool_parsing import receipt_ok as _receipt_ok
            success = _receipt_ok(_instance.initialize(context, _cleaned))

            if success:
                self.strategy_instance = _instance
                self.strategy_type = template_name
                logger.info(f"自定义策略初始化成功: {template_name}")
            else:
                self.strategy_instance = None
                logger.error(f"自定义策略初始化回执失败: {template_name}")

            return success

        except Exception as e:
            self.strategy_instance = None
            logger.error(f"自定义策略初始化失败: {e}")
            return False

    def generate_signals(self, market_data: Union[StandardMarketData, pd.DataFrame], context: StrategyContext) -> List[Signal]:
        """生成交易信号"""
        try:
            if not self.strategy_instance:
                return []

            # 处理不同类型的输入
            if isinstance(market_data, pd.DataFrame):
                # 如果输入是DataFrame，转换为StandardMarketData
                standard_market_data = StandardMarketData.from_dataframe(
                    market_data, 
                    symbol=context.symbol if hasattr(context, 'symbol') else "unknown"
                )
            else:
                standard_market_data = market_data

            # 调用策略实例的信号生成方法
            signals = self.strategy_instance.on_bar(standard_market_data, context)

            # 发布信号生成事件
            if signals:
                try:
                    from core.events import SignalGeneratedEvent, get_event_bus
                    event = SignalGeneratedEvent(
                        strategy_id=self.get_strategy_info().name,
                        strategy_name=self.get_strategy_info().display_name,
                        signals=[{
                            'signal_type': s.signal_type.value,
                            'symbol': s.symbol,
                            'strength': s.strength,
                            'timestamp': s.timestamp.isoformat() if hasattr(s.timestamp, 'isoformat') else str(s.timestamp),
                            'price': s.price,
                            'reason': s.reason
                        } for s in signals],
                        symbol=standard_market_data.symbol,
                        priority=1,
                        timestamp=datetime.now(),
                        source="custom_strategy",
                        data={'plugin_type': 'custom', 'template': self.strategy_type}
                    )
                    get_event_bus().publish(event)
                except Exception as event_error:
                    logger.warning(f"发布自定义策略信号事件失败: {event_error}")

            return signals

        except Exception as e:
            logger.error(f"自定义策略信号生成失败: {e}")
            self.last_signal_error = str(e)
            return []

    def execute_trade(self, signal: Signal, context: StrategyContext) -> TradeResult:
        """执行交易"""
        try:
            from plugins.strategies._trade_guard import validate_trade_inputs as _vti, validate_quantity_total as _vqt
            _cap, _rate = _vti(signal, context)
            # 生成交易ID
            trade_id = f"custom_{signal.symbol}_{int(signal.timestamp.timestamp())}"

            # 确定交易动作
            from plugins.strategies._trade_guard import map_signal_action as _map
            action = _map(signal.signal_type, SignalType, TradeAction)

            # 计算交易数量:显式参数须过资金门,无参数按资金10%整手
            import math as _m
            if not (_m.isfinite(signal.price) and signal.price > 0):
                raise ValueError(f"信号价格非法: {signal.price!r}")
            _explicit = None
            if self.strategy_instance and hasattr(self.strategy_instance, 'parameters'):
                _explicit = self.strategy_instance.parameters.get('position_size')
            if _explicit is not None:
                if isinstance(_explicit, bool) or not isinstance(_explicit, int):
                    raise ValueError(f"显式仓位须整数股: {_explicit!r}")
                position_size = _explicit
                _vqt(position_size, signal.price, _cap)
            else:
                position_size = int((context.initial_capital or 0) * 0.1 / signal.price // 100) * 100
                if position_size < 100:
                    raise ValueError("资金不足一手,拒绝编造100股成交")

            # 计算手续费
            commission = signal.price * position_size * _rate

            # 创建交易结果
            trade_result = TradeResult(
                trade_id=trade_id,
                symbol=signal.symbol,
                action=action,
                quantity=position_size,
                price=signal.price,
                timestamp=signal.timestamp,
                commission=commission,
                status=TradeStatus.SIMULATED,
                metadata={'custom_strategy': True, 'template': self.strategy_type}
            )

            # 记录交易历史
            self.trade_history.append(trade_result)
            del self.trade_history[:-10000]  # 历史有界

            logger.info(f"自定义策略交易执行: {action.value} {signal.symbol} {position_size}@{signal.price}")
            return trade_result

        except Exception as e:
            logger.error(f"自定义策略交易执行失败: {e}")
            return TradeResult(
                trade_id=f"error_{int(datetime.now().timestamp())}",
                symbol=signal.symbol,
                action=TradeAction.OPEN_LONG,
                quantity=0,
                price=signal.price,
                timestamp=signal.timestamp,
                commission=0,
                status=TradeStatus.ERROR,
                error_message=str(e)
            )

    def update_position(self, trade_result: TradeResult, context: StrategyContext) -> Position:
        """更新持仓"""
        from plugins.strategies._trade_guard import validate_filled as _vf
        _vf(trade_result, TradeStatus)
        if trade_result.action not in (TradeAction.OPEN_LONG, TradeAction.CLOSE_LONG):
            raise ValueError(f"不支持的持仓动作拒绝静默吞单: {trade_result.action!r}")
        symbol = trade_result.symbol

        # 获取当前持仓
        current_position = self.current_positions.get(symbol)
        _realized = float(getattr(current_position, 'realized_pnl', 0) or 0) if current_position else 0.0

        if current_position is None:
            # 新建持仓
            if trade_result.action in [TradeAction.OPEN_LONG, TradeAction.OPEN_SHORT]:
                quantity = trade_result.quantity
                avg_price = trade_result.price
            else:
                raise ValueError('无持仓平仓拒绝静默建零仓')
        else:
            # 更新现有持仓
            if trade_result.action == TradeAction.OPEN_LONG:
                # 加仓
                total_cost = (current_position.quantity * current_position.avg_price +
                              trade_result.quantity * trade_result.price)
                quantity = current_position.quantity + trade_result.quantity
                avg_price = total_cost / quantity if quantity > 0 else 0
            elif trade_result.action == TradeAction.CLOSE_LONG:
                # 减仓
                if trade_result.quantity > current_position.quantity:
                    raise ValueError('平多超持仓,拒绝钳零掩盖超卖')
                _realized += (trade_result.price - current_position.avg_price) * trade_result.quantity
                quantity = current_position.quantity - trade_result.quantity
                avg_price = current_position.avg_price
            else:
                quantity = current_position.quantity
                avg_price = current_position.avg_price

        # 计算市值和盈亏
        current_price = trade_result.price
        market_value = quantity * current_price
        unrealized_pnl = (current_price - avg_price) * quantity if quantity > 0 else 0

        # 创建新的持仓对象
        position = Position(
            symbol=symbol,
            quantity=quantity,
            avg_price=avg_price,
            current_price=current_price,
            market_value=market_value,
            unrealized_pnl=unrealized_pnl,
            realized_pnl=_realized,
            timestamp=trade_result.timestamp,
            metadata={'custom_strategy': True, 'template': self.strategy_type, 'assessed': True}
        )

        # 更新持仓记录
        self.current_positions[symbol] = position

        return position

    def calculate_performance(self, context: StrategyContext) -> TradingPerformanceMetrics:
        """按标的FIFO开平配对真算;无配对/无净值曲线指标未评估None,不编造全零"""
        trades = list(self.trade_history or [])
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
        try:
            self.current_positions.clear()
            if hasattr(self,'positions'): self.positions.clear()
            self.trade_history.clear()
            self.strategy_instance = None

            logger.info("自定义策略资源清理完成")

        except Exception as e:
            logger.error(f"自定义策略清理失败: {e}")

    def load_custom_strategy(self, strategy_file: str) -> bool:
        """加载自定义策略文件"""
        try:
            strategy_path = Path(strategy_file)
            if not strategy_path.exists():
                logger.error(f"策略文件不存在: {strategy_file}")
                return False

            # 动态加载策略模块
            spec = importlib.util.spec_from_file_location("custom_strategy", strategy_path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)

            # 查找策略类
            for name, obj in inspect.getmembers(module):
                if (inspect.isclass(obj) and
                    issubclass(obj, CustomStrategyBase) and
                        obj != CustomStrategyBase):

                    self.strategy_instance = obj()
                    logger.info(f"成功加载自定义策略: {name}")
                    return True

            logger.error("未找到有效的策略类")
            return False

        except Exception as e:
            logger.error(f"加载自定义策略失败: {e}")
            return False


# 导出的策略类
AVAILABLE_STRATEGIES = {
    'custom_trend_following': lambda: CustomStrategyPlugin(),
    'custom_mean_reversion': lambda: CustomStrategyPlugin(),
    'custom_momentum': lambda: CustomStrategyPlugin(),
    'custom_bollinger_bands': lambda: CustomStrategyPlugin(),
}


def get_available_strategies() -> Dict[str, callable]:
    """获取可用的自定义策略(副本,活引用不得污染全局注册表)"""
    return __import__('copy').deepcopy(AVAILABLE_STRATEGIES)


def create_strategy(strategy_name: str) -> Optional[CustomStrategyPlugin]:
    """创建策略实例"""
    if strategy_name in AVAILABLE_STRATEGIES:
        return AVAILABLE_STRATEGIES[strategy_name]()
    return None
