from loguru import logger
"""
Backtrader策略插件

集成Backtrader框架，提供：
- Backtrader策略开发框架
- 回测引擎
- 数据源适配
- 指标计算
- 订单管理
- 性能分析
"""

import pandas as pd
import numpy as np
from typing import Dict, List, Any, Optional, Union, Tuple
from datetime import datetime
from dataclasses import dataclass

# Backtrader相关导入
try:
    import backtrader as bt
    import backtrader.feeds as btfeeds
    import backtrader.indicators as btind
    BACKTRADER_AVAILABLE = True
except ImportError:
    BACKTRADER_AVAILABLE = False
    logger.warning("Backtrader未安装或无法导入，Backtrader策略插件将无法使用")

# 项目内部导入
from core.strategy_extensions import (
    IStrategyPlugin, StrategyInfo, ParameterDef, Signal, TradeResult, Position,
    TradingPerformanceMetrics, StandardMarketData, StrategyContext,
    StrategyType, SignalType, TradeAction, TradeStatus, RiskLevel,
    AssetType, TimeFrame
)

logger = logger

if BACKTRADER_AVAILABLE:
    class BacktraderDataFeed(btfeeds.PandasData):
        """Backtrader数据源适配器"""

        params = (
            ('datetime', None),
            ('open', 'open'),
            ('high', 'high'),
            ('low', 'low'),
            ('close', 'close'),
            ('volume', 'volume'),
            ('openinterest', None),
        )
else:
    # 如果Backtrader不可用，创建占位符类
    class BacktraderDataFeed:
        """Backtrader数据源适配器占位符"""
        pass

if BACKTRADER_AVAILABLE:
    class BaseBacktraderStrategy(bt.Strategy):
        """基础Backtrader策略类"""

        params = (
            ('period', 20),
            ('position_size', 100),
        )

        def __init__(self):
            super().__init__()
            self.signals = []
            self.trades = []

        def log(self, txt, dt=None):
            """日志记录"""
            dt = dt or self.datas[0].datetime.date(0)
            logger.debug(f'{dt.isoformat()}: {txt}')

        def notify_order(self, order):
            """订单状态通知"""
            if order.status in [order.Submitted, order.Accepted]:
                return

            if order.status in [order.Completed]:
                if order.isbuy():
                    self.log(f'BUY EXECUTED, Price: {order.executed.price:.2f}')
                elif order.issell():
                    self.log(f'SELL EXECUTED, Price: {order.executed.price:.2f}')
            elif order.status in [order.Canceled, order.Margin, order.Rejected]:
                self.log('Order Canceled/Margin/Rejected')

        def notify_trade(self, trade):
            """交易状态通知"""
            if not trade.isclosed:
                return

            self.log(f'OPERATION PROFIT, GROSS {trade.pnl:.2f}, NET {trade.pnlcomm:.2f}')

            trade_info = {
                'entry_date': trade.dtopen,
                'exit_date': trade.dtclose,
                'entry_price': trade.price,
                'exit_price': trade.price,
                'size': trade.size,
                'pnl': trade.pnl,
                'pnlcomm': trade.pnlcomm
            }
            self.trades.append(trade_info)

else:
    class BaseBacktraderStrategy:
        """Backtrader未安装占位:可import,实例化诚实抛错不冒充可用"""
        def __init__(self, *a, **k):
            raise RuntimeError("backtrader未安装,策略不可用")


class SMAStrategy(BaseBacktraderStrategy):
    """SMA交叉策略"""

    params = (
        ('short_period', 5),
        ('long_period', 20),
    )

    def __init__(self):
        super().__init__()
        self.sma_short = btind.SimpleMovingAverage(self.datas[0], period=self.params.short_period)
        self.sma_long = btind.SimpleMovingAverage(self.datas[0], period=self.params.long_period)
        self.crossover = btind.CrossOver(self.sma_short, self.sma_long)

    def next(self):
        if not self.position:
            if self.crossover > 0:  # 金叉
                self.buy(size=self.params.position_size)
                self.signals.append({
                    'date': self.datas[0].datetime.date(0),
                    'type': 'BUY',
                    'price': self.datas[0].close[0]
                })
        else:
            if self.crossover < 0:  # 死叉
                self.sell(size=self.params.position_size)
                self.signals.append({
                    'date': self.datas[0].datetime.date(0),
                    'type': 'SELL',
                    'price': self.datas[0].close[0]
                })


class MACDStrategy(BaseBacktraderStrategy):
    """MACD策略"""

    params = (
        ('fast_period', 12),
        ('slow_period', 26),
        ('signal_period', 9),
    )

    def __init__(self):
        super().__init__()
        self.macd = btind.MACD(self.datas[0],
                               period_me1=self.params.fast_period,
                               period_me2=self.params.slow_period,
                               period_signal=self.params.signal_period)

    def next(self):
        if not self.position:
            if self.macd.macd[0] > self.macd.signal[0] and self.macd.macd[-1] <= self.macd.signal[-1]:
                self.buy(size=self.params.position_size)
                self.signals.append({
                    'date': self.datas[0].datetime.date(0),
                    'type': 'BUY',
                    'price': self.datas[0].close[0]
                })
        else:
            if self.macd.macd[0] < self.macd.signal[0] and self.macd.macd[-1] >= self.macd.signal[-1]:
                self.sell(size=self.params.position_size)
                self.signals.append({
                    'date': self.datas[0].datetime.date(0),
                    'type': 'SELL',
                    'price': self.datas[0].close[0]
                })


class RSIStrategy(BaseBacktraderStrategy):
    """RSI策略"""

    params = (
        ('rsi_period', 14),
        ('oversold', 30),
        ('overbought', 70),
    )

    def __init__(self):
        super().__init__()
        self.rsi = btind.RelativeStrengthIndex(self.datas[0], period=self.params.rsi_period)

    def next(self):
        if not self.position:
            if self.rsi[0] < self.params.oversold:
                self.buy(size=self.params.position_size)
                self.signals.append({
                    'date': self.datas[0].datetime.date(0),
                    'type': 'BUY',
                    'price': self.datas[0].close[0]
                })
        else:
            if self.rsi[0] > self.params.overbought:
                self.sell(size=self.params.position_size)
                self.signals.append({
                    'date': self.datas[0].datetime.date(0),
                    'type': 'SELL',
                    'price': self.datas[0].close[0]
                })


class BollingerBandsStrategy(BaseBacktraderStrategy):
    """布林带策略"""

    params = (
        ('period', 20),
        ('devfactor', 2.0),
    )

    def __init__(self):
        super().__init__()
        self.boll = btind.BollingerBands(self.datas[0],
                                         period=self.params.period,
                                         devfactor=self.params.devfactor)

    def next(self):
        if not self.position:
            if self.datas[0].close[0] < self.boll.lines.bot[0]:  # 价格跌破下轨
                self.buy(size=self.params.position_size)
                self.signals.append({
                    'date': self.datas[0].datetime.date(0),
                    'type': 'BUY',
                    'price': self.datas[0].close[0]
                })
        else:
            if self.datas[0].close[0] > self.boll.lines.top[0]:  # 价格突破上轨
                self.sell(size=self.params.position_size)
                self.signals.append({
                    'date': self.datas[0].datetime.date(0),
                    'type': 'SELL',
                    'price': self.datas[0].close[0]
                })


class BacktraderStrategyPlugin(IStrategyPlugin):
    """Backtrader策略插件"""

    def __init__(self):
        self.cerebro = None
        self.strategy_class = None
        self.strategy_params = {}
        self.results = None
        self.current_positions = {}
        self.trade_history = []

    @property
    def plugin_info(self) -> Dict[str, Any]:
        """获取插件基本信息"""
        return {
            'name': 'Backtrader Strategy Plugin',
            'version': '1.0.0',
            'author': 'Backtrader Community',
            'description': 'Backtrader框架策略插件，提供专业的量化交易回测功能',
            'backtrader_available': BACKTRADER_AVAILABLE,
            'supported_strategies': ['SMA', 'MACD', 'RSI', 'BollingerBands'],
            'supported_features': [
                'backtesting', 'indicators', 'order_management',
                'performance_analysis', 'data_feeds'
            ]
        }

    def get_strategy_info(self) -> StrategyInfo:
        """获取策略信息"""
        return StrategyInfo(
            name="backtrader_strategy",
            display_name="Backtrader策略",
            description="基于Backtrader框架的量化交易策略，支持多种技术指标和回测功能",
            version="1.0.0",
            author="Backtrader Community",
            strategy_type=StrategyType.QUANTITATIVE,
            parameters=[
                ParameterDef("strategy_type", str, "SMA", "策略类型",
                             choices=["SMA", "MACD", "RSI", "BollingerBands"]),
                ParameterDef("short_period", int, 5, "短周期", 1, 50),
                ParameterDef("long_period", int, 20, "长周期", 10, 200),
                ParameterDef("rsi_period", int, 14, "RSI周期", 5, 50),
                ParameterDef("oversold", float, 30.0, "超卖水平", 10.0, 40.0),
                ParameterDef("overbought", float, 70.0, "超买水平", 60.0, 90.0),
                ParameterDef("position_size", int, 100, "仓位大小", 1, 10000),
                ParameterDef("initial_cash", float, 100000.0, "初始资金", 10000.0, 1000000.0),
            ],
            supported_assets=[AssetType.STOCK_A, AssetType.INDEX, AssetType.FUND],
            time_frames=[TimeFrame.DAY_1, TimeFrame.WEEK_1, TimeFrame.MONTH_1],
            risk_level=RiskLevel.MEDIUM,
            tags=["backtrader", "quantitative", "technical_analysis", "backtesting"]
        )

    def initialize_strategy(self, context: StrategyContext, parameters: Dict[str, Any]) -> bool:
        """初始化策略"""
        try:
            if not BACKTRADER_AVAILABLE:
                logger.error("Backtrader未安装，无法初始化策略")
                return False

            # 创建Cerebro引擎
            self.cerebro = bt.Cerebro()

            import math as _m
            _known={'strategy_type','short_period','long_period','rsi_period','oversold','overbought','position_size','initial_cash'}
            if not isinstance(parameters,dict) or set(parameters)-_known:
                logger.error(f"未知参数拒绝假应用: {sorted(set(parameters)-_known) if isinstance(parameters,dict) else parameters}")
                return False
            for _k,_lo,_hi in (('short_period',1,50),('long_period',10,200),('rsi_period',5,50),('position_size',1,10000)):
                if _k in parameters and (isinstance(parameters[_k],bool) or not isinstance(parameters[_k],int) or not (_lo<=parameters[_k]<=_hi)):
                    logger.error(f"{_k}须整数[{_lo},{_hi}]"); return False
            for _k,_lo,_hi in (('oversold',10,40),('overbought',60,90),('initial_cash',10000,1000000)):
                if _k in parameters and (isinstance(parameters[_k],bool) or not isinstance(parameters[_k],(int,float)) or not _m.isfinite(parameters[_k]) or not (_lo<=parameters[_k]<=_hi)):
                    logger.error(f"{_k}须有限[{_lo},{_hi}]"); return False
            if parameters.get('strategy_type','SMA') not in ('SMA','MACD','RSI','BollingerBands'):
                logger.error("strategy_type不在choices"); return False
            if isinstance(context.commission_rate,bool) or not isinstance(context.commission_rate,(int,float)) or not _m.isfinite(context.commission_rate) or not (0<=context.commission_rate<1):
                logger.error("commission_rate非法"); return False
            # 设置初始资金
            initial_cash = parameters.get('initial_cash', context.initial_capital)
            if isinstance(initial_cash,bool) or not isinstance(initial_cash,(int,float)) or not _m.isfinite(initial_cash) or initial_cash<=0:
                logger.error("initial_cash非法"); return False
            self._initial_cash = initial_cash
            self._commission_rate = context.commission_rate
            self.cerebro.broker.setcash(initial_cash)

            # 设置手续费
            self.cerebro.broker.setcommission(commission=context.commission_rate)

            # 选择策略类型
            strategy_type = parameters.get('strategy_type', 'SMA')

            if strategy_type == 'SMA':
                self.strategy_class = SMAStrategy
                self.strategy_params = {
                    'short_period': parameters.get('short_period', 5),
                    'long_period': parameters.get('long_period', 20),
                    'position_size': parameters.get('position_size', 100)
                }
            elif strategy_type == 'MACD':
                self.strategy_class = MACDStrategy
                self.strategy_params = {
                    'fast_period': parameters.get('short_period', 12),
                    'slow_period': parameters.get('long_period', 26),
                    'signal_period': 9,
                    'position_size': parameters.get('position_size', 100)
                }
            elif strategy_type == 'RSI':
                self.strategy_class = RSIStrategy
                self.strategy_params = {
                    'rsi_period': parameters.get('rsi_period', 14),
                    'oversold': parameters.get('oversold', 30.0),
                    'overbought': parameters.get('overbought', 70.0),
                    'position_size': parameters.get('position_size', 100)
                }
            elif strategy_type == 'BollingerBands':
                self.strategy_class = BollingerBandsStrategy
                self.strategy_params = {
                    'period': parameters.get('long_period', 20),
                    'devfactor': 2.0,
                    'position_size': parameters.get('position_size', 100)
                }
            else:
                logger.error(f"不支持的策略类型: {strategy_type}")
                return False

            # 添加策略到Cerebro
            self.cerebro.addstrategy(self.strategy_class, **self.strategy_params)

            # 添加分析器
            self.cerebro.addanalyzer(bt.analyzers.SharpeRatio, _name='sharpe')
            self.cerebro.addanalyzer(bt.analyzers.DrawDown, _name='drawdown')
            self.cerebro.addanalyzer(bt.analyzers.TradeAnalyzer, _name='trades')
            self.cerebro.addanalyzer(bt.analyzers.Returns, _name='returns')

            logger.info(f"Backtrader策略初始化成功: {strategy_type}")
            return True

        except Exception as e:
            logger.error(f"Backtrader策略初始化失败: {e}")
            return False

    def generate_signals(self, data: pd.DataFrame) -> List[Signal]:
        """生成交易信号"""
        try:
            if not BACKTRADER_AVAILABLE or not self.cerebro:
                return []

            symbol = getattr(self, '_current_symbol', 'UNKNOWN')

            # 每次重建Cerebro:旧feed累积会让datas[0]恒为首个标的串号出信号
            self.cerebro = bt.Cerebro()
            self.cerebro.broker.setcash(getattr(self, '_initial_cash', 100000.0))
            self.cerebro.broker.setcommission(commission=getattr(self, '_commission_rate', 0.0))
            self.cerebro.addstrategy(self.strategy_class, **self.strategy_params)
            self.cerebro.addanalyzer(bt.analyzers.SharpeRatio, _name='sharpe')
            self.cerebro.addanalyzer(bt.analyzers.DrawDown, _name='drawdown')
            self.cerebro.addanalyzer(bt.analyzers.TradeAnalyzer, _name='trades')
            self.cerebro.addanalyzer(bt.analyzers.Returns, _name='returns')
            data_feed = BacktraderDataFeed(dataname=data)
            self.cerebro.adddata(data_feed)

            # 运行回测
            self.results = self.cerebro.run()

            # 提取信号
            signals = []
            if self.results and len(self.results) > 0:
                strategy_result = self.results[0]

                # 从策略中获取信号
                for signal_info in strategy_result.signals:
                    signal_type = SignalType.BUY if signal_info['type'] == 'BUY' else SignalType.SELL

                    signal = Signal(
                        symbol=symbol,
                        signal_type=signal_type,
                        strength=1.0,
                        timestamp=datetime.combine(signal_info['date'], datetime.min.time()),
                        price=signal_info['price'],
                        reason=f"Backtrader {signal_info['type']} 信号",
                        metadata={'backtrader_strategy': True}
                    )
                    signals.append(signal)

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
                        symbol=symbol,
                        priority=1,
                        timestamp=datetime.now(),
                        source="backtrader_strategy",
                        data={'plugin_type': 'backtrader'}
                    )
                    get_event_bus().publish(event)
                except Exception as event_error:
                    logger.warning(f"发布Backtrader信号事件失败: {event_error}")

            return signals

        except Exception as e:
            logger.error(f"Backtrader信号生成失败: {e}")
            self.last_signal_error = str(e)
            return []

    def execute_trade(self, signal: Signal, context: StrategyContext) -> TradeResult:
        """执行交易"""
        try:
            from plugins.strategies._trade_guard import validate_trade_inputs as _vti, validate_quantity_total as _vqt
            _cap, _rate = _vti(signal, context)
            # 生成交易ID
            trade_id = f"backtrader_{signal.symbol}_{int(signal.timestamp.timestamp())}"

            # 确定交易动作
            from plugins.strategies._trade_guard import map_signal_action as _map
            action = _map(signal.signal_type, SignalType, TradeAction)

            quantity = self.strategy_params.get('position_size', 100)
            import math as _m
            _cap=getattr(context,'initial_capital',None)
            if action is None or isinstance(quantity,bool) or not isinstance(quantity,int) or not (1<=quantity<=10000) \
               or isinstance(signal.price,bool) or not isinstance(signal.price,(int,float)) or not _m.isfinite(signal.price) or signal.price<=0 \
               or isinstance(context.commission_rate,bool) or not isinstance(context.commission_rate,(int,float)) or not _m.isfinite(context.commission_rate) or not (0<=context.commission_rate<1) \
               or (_cap is not None and (isinstance(_cap,bool) or not isinstance(_cap,(int,float)) or not _m.isfinite(_cap) or _cap<=0)):
                return TradeResult(trade_id=f"error_{int(datetime.now().timestamp())}",symbol=signal.symbol,action=action or TradeAction.OPEN_LONG,quantity=0,price=signal.price if isinstance(signal.price,(int,float)) and _m.isfinite(signal.price) else 0,timestamp=signal.timestamp,commission=0,status=TradeStatus.ERROR,error_message='数量/价格/佣金/资金非法拒绝模拟成交')
            _vqt(quantity, signal.price, _cap)  # 显式数量总额不得超资金
            commission = signal.price * quantity * _rate

            # 创建交易结果
            trade_result = TradeResult(
                trade_id=trade_id,
                symbol=signal.symbol,
                action=action,
                quantity=quantity,
                price=signal.price,
                timestamp=signal.timestamp,
                commission=commission,
                status=TradeStatus.SIMULATED,
                metadata={'backtrader_strategy': True}
            )

            # 记录交易历史
            self.trade_history.append(trade_result)
            if len(self.trade_history) > 10000:
                del self.trade_history[:-10000]

            logger.info(f"Backtrader交易执行: {action.value} {signal.symbol} {quantity}@{signal.price}")
            return trade_result

        except Exception as e:
            logger.error(f"Backtrader交易执行失败: {e}")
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
            metadata={'backtrader_strategy': True, 'assessed': True}
        )

        # 更新持仓记录
        self.current_positions[symbol] = position

        return position

    def calculate_performance(self, context: StrategyContext) -> TradingPerformanceMetrics:
        """计算策略性能"""
        try:
            if not self.results or len(self.results) == 0:
                return TradingPerformanceMetrics(
                    total_return=None, annual_return=None, sharpe_ratio=None,
                    max_drawdown=None, win_rate=None, profit_factor=None,
                    total_trades=len(getattr(self, 'trade_history', []) or []),
                    winning_trades=0, losing_trades=0,
                    avg_win=None, avg_loss=None,
                    start_date=context.start_date, end_date=context.end_date,
                    metadata={'assessed': False}
                )

            strategy_result = self.results[0]

            # 获取分析结果
            sharpe_ratio = None
            max_drawdown = None
            total_return = None

            if hasattr(strategy_result.analyzers, 'sharpe'):
                sharpe_analysis = strategy_result.analyzers.sharpe.get_analysis()
                sharpe_ratio = sharpe_analysis.get('sharperatio')

            if hasattr(strategy_result.analyzers, 'drawdown'):
                drawdown_analysis = strategy_result.analyzers.drawdown.get_analysis()
                _dd = drawdown_analysis.get('max', {}).get('drawdown')
                max_drawdown = abs(_dd) / 100.0 if _dd is not None else None

            if hasattr(strategy_result.analyzers, 'returns'):
                returns_analysis = strategy_result.analyzers.returns.get_analysis()
                raw_total_return = returns_analysis.get('rtot')
                if hasattr(raw_total_return, 'iloc'):
                    total_return = float(raw_total_return.iloc[0]) if len(raw_total_return) > 0 else None
                else:
                    total_return = float(raw_total_return) if raw_total_return is not None else None

            # 交易分析
            total_trades = 0
            winning_trades = 0
            losing_trades = 0
            win_rate = None
            avg_win = None
            avg_loss = None
            profit_factor = None

            if hasattr(strategy_result.analyzers, 'trades'):
                trades_analysis = strategy_result.analyzers.trades.get_analysis()
                total_trades = trades_analysis.get('total', {}).get('total', 0) or 0
                winning_trades = trades_analysis.get('won', {}).get('total', 0) or 0
                losing_trades = trades_analysis.get('lost', {}).get('total', 0) or 0

                if total_trades > 0:
                    win_rate = winning_trades / total_trades

                avg_win = trades_analysis.get('won', {}).get('pnl', {}).get('average')
                _al = trades_analysis.get('lost', {}).get('pnl', {}).get('average')
                avg_loss = abs(_al) if _al is not None else None

                if avg_loss and avg_win is not None and losing_trades:
                    profit_factor = (avg_win * winning_trades) / (avg_loss * losing_trades)

            return TradingPerformanceMetrics(
                total_return=total_return,
                annual_return=None,  # 无年化口径不冒充总收益
                sharpe_ratio=sharpe_ratio,
                max_drawdown=max_drawdown,
                win_rate=win_rate,
                profit_factor=profit_factor,
                total_trades=total_trades,
                winning_trades=winning_trades,
                losing_trades=losing_trades,
                avg_win=avg_win,
                avg_loss=avg_loss,
                start_date=context.start_date,
                end_date=context.end_date,
                metadata={'backtrader_strategy': True}
            )

        except Exception as e:
            logger.error(f"Backtrader性能计算失败: {e}")
            return TradingPerformanceMetrics(
                total_return=None, annual_return=None, sharpe_ratio=None,
                max_drawdown=None, win_rate=None, profit_factor=None,
                total_trades=len(getattr(self, 'trade_history', []) or []),
                winning_trades=0, losing_trades=0,
                avg_win=None, avg_loss=None,
                start_date=context.start_date, end_date=context.end_date,
                metadata={'assessed': False, 'error': str(e)}
            )

    def cleanup(self) -> None:
        """清理资源"""
        try:
            self.current_positions.clear()
            self.trade_history.clear()
            self.strategy_params.clear()
            self.cerebro = None
            self.results = None

            logger.info("Backtrader策略资源清理完成")

        except Exception as e:
            logger.error(f"Backtrader策略清理失败: {e}")


# 导出的策略类
AVAILABLE_STRATEGIES = {
    'backtrader_sma': lambda: BacktraderStrategyPlugin(),
    'backtrader_macd': lambda: BacktraderStrategyPlugin(),
    'backtrader_rsi': lambda: BacktraderStrategyPlugin(),
    'backtrader_bollinger': lambda: BacktraderStrategyPlugin(),
}


def get_available_strategies() -> Dict[str, callable]:
    """获取可用的Backtrader策略"""
    if not BACKTRADER_AVAILABLE:
        return {}
    return __import__('copy').deepcopy(AVAILABLE_STRATEGIES)


def create_strategy(strategy_name: str) -> Optional[BacktraderStrategyPlugin]:
    """创建策略实例"""
    if strategy_name in AVAILABLE_STRATEGIES and BACKTRADER_AVAILABLE:
        return AVAILABLE_STRATEGIES[strategy_name]()
    return None
