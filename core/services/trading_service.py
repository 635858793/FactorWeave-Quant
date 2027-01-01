"""
统一交易服务 - 架构精简重构版本

整合所有交易管理器功能，提供统一的交易执行和风险控制接口。
整合TradingManager、RiskManager、PositionManager、PortfolioManager等。
完全重构以符合15个核心服务的架构精简目标。
"""

import asyncio
import copy
import math
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, List, Optional, Union, Callable, Tuple
from collections import defaultdict, deque

from loguru import logger

from .base_service import BaseService
from ..events import EventBus, get_event_bus, TradeExecutedEvent, PositionUpdatedEvent
from ..containers import ServiceContainer, get_service_container



try:
    from ..trading.trading_mode import TradingMode, ModeContext, ModeAwareMixin
except (ImportError, ValueError):
    try:
        from core.trading.trading_mode import TradingMode, ModeContext, ModeAwareMixin
    except (ImportError, ValueError) as e:
        logger.warning(f"无法导入TradingMode/ModeAwareMixin: {e}，使用哑元回退")
        from enum import Enum as _Enum
        from dataclasses import dataclass as _dc, field as _f

        class TradingMode(_Enum):
            LIVE = "live"
            PAPER = "paper"
            BACKTEST = "backtest"

        @_dc
        class ModeContext:
            mode: TradingMode = TradingMode.BACKTEST
            config: dict = _f(default_factory=dict)
            metadata: dict = _f(default_factory=dict)

        class ModeAwareMixin:
            def set_mode(self, mode, **config):
                pass
            def get_mode(self):
                return TradingMode.BACKTEST

class OrderType(Enum):
    """订单类型"""
    MARKET = "market"  # 市价单
    LIMIT = "limit"    # 限价单
    STOP = "stop"      # 止损单


class OrderSide(Enum):
    """订单方向"""
    BUY = "buy"
    SELL = "sell"


class OrderStatus(Enum):
    """订单状态"""
    PENDING = "pending"      # 待成交
    FILLED = "filled"        # 已成交
    CANCELLED = "cancelled"  # 已取消
    REJECTED = "rejected"    # 已拒绝


class PositionType(Enum):
    """持仓类型"""
    LONG = "long"    # 多头
    SHORT = "short"  # 空头


@dataclass
class TradeRecord:
    """交易记录"""
    trade_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    symbol: str = ""
    stock_name: str = ""
    action: str = ""  # 'buy' or 'sell'
    quantity: int = 0
    price: float = 0.0
    timestamp: datetime = field(default_factory=datetime.now)
    status: str = "pending"  # 'pending', 'simulated', 'executed', 'failed'
    order_id: Optional[str] = None
    # 批次4: TradingService 是内存模拟盘, 成交一律 simulated=True,
    # status='simulated', UI 不得渲染为真实成交
    simulated: bool = True
    commission: float = 0.0
    total_amount: float = 0.0

    def __post_init__(self):
        """计算总金额"""
        if self.total_amount == 0.0:
            self.total_amount = self.quantity * self.price + self.commission


@dataclass
class TradingOrder:
    """交易订单"""
    order_id: str
    symbol: str
    symbol_name: str
    order_type: OrderType
    side: OrderSide
    quantity: int
    price: Optional[Decimal] = None
    status: OrderStatus = OrderStatus.PENDING
    created_time: datetime = field(default_factory=datetime.now)
    filled_time: Optional[datetime] = None
    filled_quantity: int = 0
    filled_price: Optional[Decimal] = None
    commission: Decimal = Decimal('0')
    account_id: Optional[str] = None  # 无默认账户:确认前必须显式指定,防串号

    @property
    def is_active(self) -> bool:
        """订单是否活跃"""
        return self.status == OrderStatus.PENDING


@dataclass
class Position:
    """持仓信息"""
    symbol: str
    symbol_name: str
    quantity: int  # 持仓数量
    cost_price: Decimal  # 成本价
    current_price: Optional[Decimal] = None  # 当前价
    market_value: Optional[Decimal] = None  # 市值
    profit_loss: Optional[Decimal] = None  # 盈亏
    profit_loss_ratio: Optional[float] = None  # 盈亏比例
    last_update: datetime = field(default_factory=datetime.now)
    available_quantity: Optional[int] = None  # T+1 sellable; None=legacy all sellable
    buy_date: Optional[object] = None

    @property
    def avg_cost(self) -> float:
        """平均成本价"""
        return float(self.cost_price) if self.cost_price else 0.0

    @property
    def profit_loss_pct(self) -> float:
        """盈亏比例百分比"""
        return float(self.profit_loss_ratio) if self.profit_loss_ratio else 0.0

    def update_market_data(self, current_price: Decimal):
        """更新市场数据"""
        self.current_price = current_price
        self.market_value = current_price * self.quantity
        cost_value = self.cost_price * self.quantity
        self.profit_loss = self.market_value - cost_value

        if cost_value > 0:
            self.profit_loss_ratio = float(self.profit_loss / cost_value) * 100
        else:
            self.profit_loss_ratio = 0.0

        self.last_update = datetime.now()


@dataclass
class Portfolio:
    """投资组合"""
    portfolio_id: str
    name: str
    positions: Dict[str, Position] = field(default_factory=dict)
    cash: Decimal = Decimal('0')
    total_cost: Decimal = Decimal('0')
    total_market_value: Decimal = Decimal('0')
    total_profit_loss: Decimal = Decimal('0')

    # 交易面板需要的属性
    @property
    def available_cash(self) -> Decimal:
        """可用资金 - 等同于现金余额"""
        return self.cash

    @property
    def total_assets(self) -> Decimal:
        """总资产 - 现金 + 持仓市值"""
        return self.cash + self.total_market_value

    @property
    def market_value(self) -> Decimal:
        """持仓市值 - 等同于总市值"""
        return self.total_market_value

    @property
    def total_profit_loss_pct(self) -> float:
        """总盈亏百分比"""
        if self.total_cost > 0:
            return float(self.total_profit_loss / self.total_cost) * 100
        return 0.0
    total_profit_loss_ratio: float = 0.0
    last_update: datetime = field(default_factory=datetime.now)

    def _recalculate(self):
        """重新计算组合指标"""
        # 确保所有计算都使用Decimal类型
        self.total_cost = Decimal(sum(pos.cost_price * pos.quantity for pos in self.positions.values()))

        # 计算持仓市值，确保使用Decimal
        # 现价×数量优先:旧market_value在加减仓后陈旧不得优先
        positions_value = Decimal(sum(
            (pos.current_price * pos.quantity if pos.current_price is not None
             else (pos.market_value if pos.market_value is not None
                   else pos.cost_price * pos.quantity))
            for pos in self.positions.values()
        ))
        # total_market_value 只含持仓市值;现金在 total_assets 中另加,
        # 此前现金双算致总资产/盈亏虚增、敞口失真
        self.total_market_value = positions_value

        # 盈亏计算，确保都是Decimal(持仓市值-持仓成本,不含现金)
        self.total_profit_loss = self.total_market_value - self.total_cost

        if self.total_cost > Decimal('0'):
            self.total_profit_loss_ratio = float(self.total_profit_loss / self.total_cost) * 100
        else:
            self.total_profit_loss_ratio = 0.0

        self.last_update = datetime.now()


@dataclass
class TradingMetrics:
    """交易服务指标"""
    total_orders: int = 0
    filled_orders: int = 0
    cancelled_orders: int = 0
    active_orders: int = 0
    total_positions: int = 0
    total_volume: Decimal = Decimal('0')
    total_commission: Decimal = Decimal('0')
    last_update: datetime = field(default_factory=datetime.now)


class TradingService(BaseService, ModeAwareMixin):
    """
    统一交易服务 - 架构精简重构版本

    整合所有交易管理器功能：
    - TradingManager: 交易执行管理
    - RiskManager: 风险控制管理
    - PositionManager: 仓位管理
    - PortfolioManager: 投资组合管理
    """

    def __init__(self, service_container: Optional[ServiceContainer] = None):
        """初始化交易服务"""
        super().__init__()
        self.service_name = "TradingService"

        # 依赖注入
        self._service_container = service_container or get_service_container()

        # 事件总线
        self._event_bus = get_event_bus()

        # 延迟初始化 MarketService（避免循环依赖）
        self._market_service = None

        # 订单管理
        self._orders: Dict[str, TradingOrder] = {}
        self._active_orders: Dict[str, TradingOrder] = {}
        self._order_lock = threading.RLock()

        # 持仓管理
        self._positions: Dict[str, Position] = {}
        self._position_lock = threading.RLock()

        # 投资组合管理
        self._portfolios: Dict[str, Portfolio] = {}
        self._default_portfolio_id = "default"
        self._portfolio_lock = threading.RLock()

        # 交易历史记录
        self._trade_history: List[TradeRecord] = []
        self._trade_history_lock = threading.RLock()
        self.last_query_error = None  # 查询故障标记,空结果不得冒充真无

        # 交易配置
        self._trading_config = {
            "commission_rate": 0.001,  # 0.1%
            "min_commission": Decimal('5.0'),  # 最小佣金
            "enable_risk_control": True,
        }

        # 服务指标
        self._trading_metrics = TradingMetrics()

        # 线程和锁
        self._service_lock = threading.RLock()

        # CTP接口管理
        self._ctp_interfaces: Dict[str, Any] = {}
        self._ctp_market_interfaces: Dict[str, Any] = {}
        self._ctp_lock = threading.RLock()

        logger.info("TradingService initialized for architecture simplification")
        
        # 模式上下文（ModeAwareMixin 要求）
        self._current_mode_context: Optional[ModeContext] = None
        self._mode_config: Dict[str, Any] = {}

    def _do_initialize(self) -> None:
        """执行具体的初始化逻辑"""
        try:
            logger.info("Initializing TradingService core components...")

            # 初始化默认投资组合
            self._initialize_default_portfolio()

            # 初始化 MarketService
            try:
                from .market_service import MarketService
                self._market_service = self._service_container.resolve(MarketService)
                logger.info("✓ MarketService initialized in TradingService")
            except Exception as e:
                logger.warning(f"Failed to initialize MarketService: {e}, will use fallback pricing")

            logger.info("TradingService initialized successfully")

        except Exception as e:
            logger.error(f"❌ Failed to initialize TradingService: {e}")
            raise

    def set_mode(self, mode: TradingMode, **config) -> None:
        """
        设置交易模式
        
        Args:
            mode: 交易模式
            **config: 模式相关配置
        """
        if 'commission_rate' in config:
            _cr = config['commission_rate']
            if isinstance(_cr, bool) or not isinstance(_cr, (int, float)) or not math.isfinite(_cr) or not (0 <= _cr <= 0.01):
                raise ValueError(f"commission_rate须为[0,0.01]有限数: {_cr!r}")
        _prev_context = self._current_mode_context
        _prev_config = copy.deepcopy(self._mode_config)
        _prev_trading_config = copy.deepcopy(self._trading_config)
        config = copy.deepcopy(config)  # 浅引用:调用方后续改dict不得毒化已应用配置
        # ModeContext只收已知键(未知键拒绝假应用);全量config深拷贝留_mode_config
        try:
            from core.trading.trading_mode import _KNOWN_CONFIG_KEYS as _known_mk
        except Exception:
            _known_mk = frozenset(config)
        self._current_mode_context = ModeContext(
            mode=mode,
            config={k: copy.deepcopy(v) for k, v in config.items()
                    if k in _known_mk},
            metadata={'service': 'TradingService'}
        )
        self._mode_config = config
        logger.info(f"TradingService 设置为模式：{mode.value}")
        
        # 根据模式调整配置
        if mode == TradingMode.LIVE:
            self._trading_config["enable_risk_control"] = True
            self._trading_config["commission_rate"] = config.get("commission_rate", 0.001)
            logger.info("实盘模式：启用严格风控")
            _sync_ok = self._sync_order_executor_trading_mode('live')
        elif mode == TradingMode.PAPER:
            self._trading_config["enable_risk_control"] = True
            self._trading_config["commission_rate"] = config.get("commission_rate", 0.001)
            logger.info("模拟模式：启用风控但不实际下单")
            _sync_ok = self._sync_order_executor_trading_mode('paper')
        elif mode == TradingMode.BACKTEST:
            self._trading_config["enable_risk_control"] = __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(config.get("enable_risk_control", False), default=True)
            self._trading_config["commission_rate"] = config.get("commission_rate", 0.001)
            logger.info("回测模式：风控可选")
            _sync_ok = self._sync_order_executor_trading_mode('backtest')
        else:
            _sync_ok = False
        # 批次4: 模式同步失败 fail-closed —— 此前仅 warning, UI 显示实盘
        # 而执行器仍 paper (或反之) 双轨。同步失败回退原模式并抛错,
        # GUI 调用方已有 except 回退选择器。
        if not _sync_ok:
            self._current_mode_context = _prev_context
            self._mode_config = _prev_config
            self._trading_config = _prev_trading_config
            raise RuntimeError(
                f"交易模式同步到 OrderExecutor 失败, 已回退原模式: {mode.value}")

    def _sync_order_executor_trading_mode(self, mode: str) -> None:
        """R255-P0 联动: TradingService.set_mode 同步 OrderExecutor 模式闸门。

        OrderExecutor 默认 _trading_mode='paper' (order_executor.py:1518-1526),
        真实 CTP/XTP 接口在非 live 模式被 MODE_BLOCKED 拦截 (order_executor.py:1011-1027)。
        若 set_mode(LIVE) 不联动放行, 实盘下单路径永远被闸门拦截 →
        消除双实例割裂 (与 connect_ctp_account 注入 :1135-1148 同一容器通路)。
        OrderExecutor 未注册/解析失败时降级 warning, 不阻断主链路。

        R258-P0: 联动下发 enable_risk_control (本类 :342/:347/:352 写入的配置,
        此前 0 读取死代码) → order_executor._risk_control_enabled 开关生效,
        关闭时 _pre_trade_risk_check (order_executor.py:756-859) 快速放行。
        """
        try:
            from core.trading.order_executor import OrderExecutor
            resolve_executor = (getattr(self._service_container, 'try_resolve', None)
                                or getattr(self._service_container, 'resolve', None))
            if resolve_executor is None:
                logger.error("OrderExecutor 不可解析, 交易模式同步失败")
                return False
            executor = resolve_executor(OrderExecutor)
            if executor is not None and hasattr(executor, 'set_trading_mode'):
                _set_receipt = executor.set_trading_mode(
                    mode,
                    enable_risk_control=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self._trading_config.get("enable_risk_control", True), default=True),
                )
                # set回执strict(None=void合法,"false"/失败dict不算同步成功)
                if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(_set_receipt, none_ok=True):
                    logger.error(f"OrderExecutor set_trading_mode回执失败: {_set_receipt!r}")
                    return False
                # 回读须为字符串且等于目标;None/非字符串不得冒充已同步
                getter = getattr(executor, 'get_trading_mode', None)
                _readback = getter() if callable(getter) else None
                if not isinstance(_readback, str) or _readback != mode:
                    logger.error(f"OrderExecutor 模式回读不一致: {_readback!r} != {mode}")
                    return False
                return True
            logger.error("OrderExecutor 不可解析, 交易模式同步失败")
            return False
        except Exception as e:
            logger.error(f"OrderExecutor 交易模式联动失败: {e}")
            return False

    def get_mode(self) -> TradingMode:
        """获取当前交易模式"""
        if self._current_mode_context:
            return self._current_mode_context.mode
        return TradingMode.BACKTEST  # 默认回测模式

    def is_backtest_mode(self) -> bool:
        """是否为回测模式"""
        return self.get_mode() == TradingMode.BACKTEST

    def is_live_mode(self) -> bool:
        """是否为实盘模式"""
        return self.get_mode() == TradingMode.LIVE  # 批次4: PAPER 不是实盘

    def _initialize_default_portfolio(self) -> None:
        """初始化默认投资组合"""
        try:
            default_portfolio = Portfolio(
                portfolio_id=self._default_portfolio_id,
                name="默认投资组合",
                cash=Decimal('100000')  # 10万初始资金
            )

            with self._portfolio_lock:
                self._portfolios[self._default_portfolio_id] = default_portfolio

            logger.info("✓ Default portfolio initialized")

        except Exception as e:
            logger.error(f"Failed to initialize default portfolio: {e}")

    def create_order(self, symbol: str, symbol_name: str, order_type: OrderType,
                     side: OrderSide, quantity: int, price: Optional[Decimal] = None,
                     client_order_id: Optional[str] = None,
                     account_id: Optional[str] = None) -> Tuple[bool, str]:
        """创建订单. client_order_id 幂等: 同键重试返回原订单, 不重复下单."""
        if self.get_mode() == TradingMode.LIVE:
            return False, "模拟盘不支持真实下单,请走OrderService/券商链路"
        try:
            if isinstance(quantity,bool) or int(quantity)!=quantity or quantity<=0:
                return False, "quantity must be positive int"
            if price is not None and (not price.is_finite() or price<=0):
                return False, "price must be positive finite"
            # 指纹须含 order_type:限价/市价同键重试是载荷冲突,
            # 此前不含会静默返回原单冒充幂等命中。价格归一化:
            # Decimal('10.00') 与 Decimal('10.0') 是同一载荷,
            # str 直比会误杀合法重试。check-add 全程持锁防并发双创建。
            fingerprint=(symbol,str(order_type),str(side),int(quantity),account_id,
                         str(price.normalize()) if price is not None else None)
            with self._order_lock:
                if client_order_id:
                    seen=getattr(self,'_idem_seen',None)
                    if seen is None:
                        from collections import OrderedDict as _OD
                        seen=self._idem_seen=_OD()
                    if str(client_order_id) in seen:
                        oid,fp=seen[str(client_order_id)]
                        if oid not in self._orders:
                            del seen[str(client_order_id)]  # 旧单已清,不得假幂等命中
                        elif fp!=fingerprint: return False, "client_order_id conflict: payload differs"
                        else:
                            seen.move_to_end(str(client_order_id))
                            return True, oid
                order_id=str(uuid.uuid4())
                order = TradingOrder(order_id=order_id,symbol=symbol,symbol_name=symbol_name,order_type=order_type,side=side,quantity=int(quantity),price=price,account_id=account_id)
                if client_order_id:
                    self._idem_seen[str(client_order_id)]=(order_id,fingerprint)
                    while len(self._idem_seen)>10000: self._idem_seen.popitem(last=False)
                self._orders[order_id] = order
                self._active_orders[order_id] = order
                if len(self._orders)>10000:
                    for _oid in [k for k in self._orders if k not in self._active_orders][:len(self._orders)-10000]:
                        del self._orders[_oid]
                self._trading_metrics.total_orders += 1
                self._trading_metrics.active_orders += 1

            logger.info(f"Order created: {order_id} - {side.value} {quantity} {symbol}")
            return True, order_id

        except Exception as e:
            logger.error(f"Failed to create order: {e}")
            return False, f"Order creation failed: {e}"

    async def execute_buy_order(self, stock_code: str, stock_name: str, quantity: int, price: Optional[Decimal] = None, client_order_id: Optional[str]=None) -> TradeRecord:
        """
        执行买入订单

        Args:
            stock_code: 股票代码
            stock_name: 股票名称
            quantity: 买入数量
            price: 限价（可选），如果不提供则使用市价

        Returns:
            交易记录
        """
        try:
            # 获取当前价格
            if price is None:
                current_price = self._get_current_price(stock_code, stock_name)
                order_type = OrderType.MARKET
            else:
                current_price = price
                order_type = OrderType.LIMIT

            # 创建买入订单
            success, order_id = self.create_order(
                symbol=stock_code,
                symbol_name=stock_name,
                order_type=order_type,
                side=OrderSide.BUY,
                quantity=quantity,
                price=current_price, client_order_id=client_order_id
            )

            if not success:
                raise Exception(f"Failed to create buy order: {order_id}")

            # 执行订单
            success, message = self.execute_order(order_id, current_price)

            if not success:
                raise Exception(f"Failed to execute buy order: {message}")

            # 创建交易记录
            trade_record = TradeRecord(
                symbol=stock_code,
                stock_name=stock_name,
                action="buy",
                quantity=quantity,
                price=float(current_price),
                status="simulated",
                order_id=order_id,
                simulated=True
            )

            # 添加到交易历史
            self.add_trade_record(trade_record)

            logger.info(f"Buy order executed: {stock_code} {quantity} @ {current_price}")
            return trade_record

        except Exception as e:
            logger.error(f"Failed to execute buy order: {e}")
            raise

    async def execute_sell_order(self, stock_code: str, stock_name: str, quantity: int, price: Optional[Decimal] = None, client_order_id: Optional[str]=None) -> TradeRecord:
        """
        执行卖出订单

        Args:
            stock_code: 股票代码
            stock_name: 股票名称
            quantity: 卖出数量
            price: 限价（可选），如果不提供则使用市价

        Returns:
            交易记录
        """
        try:
            # 检查持仓
            position = self.get_position(stock_code)
            if not position or position.quantity < quantity:
                raise Exception(f"Insufficient position for {stock_code}")

            # 获取当前价格
            if price is None:
                current_price = self._get_current_price(stock_code, stock_name)
                order_type = OrderType.MARKET
            else:
                current_price = price
                order_type = OrderType.LIMIT

            # 创建卖出订单
            success, order_id = self.create_order(
                symbol=stock_code,
                symbol_name=stock_name,
                order_type=order_type,
                side=OrderSide.SELL,
                quantity=quantity,
                price=current_price, client_order_id=client_order_id
            )

            if not success:
                raise Exception(f"Failed to create sell order: {order_id}")

            # 执行订单
            success, message = self.execute_order(order_id, current_price)

            if not success:
                raise Exception(f"Failed to execute sell order: {message}")

            # 创建交易记录
            trade_record = TradeRecord(
                symbol=stock_code,
                stock_name=stock_name,
                action="sell",
                quantity=quantity,
                price=float(current_price),
                status="simulated",
                order_id=order_id,
                simulated=True
            )

            # 添加到交易历史
            self.add_trade_record(trade_record)

            logger.info(f"Sell order executed: {stock_code} {quantity} @ {current_price}")
            return trade_record

        except Exception as e:
            logger.error(f"Failed to execute sell order: {e}")
            raise

    def execute_order(self, order_id: str, filled_price: Decimal) -> Tuple[bool, str]:
        """执行订单(本地模拟成交;实盘模式拒绝,不得假成交)."""
        if self.get_mode() == TradingMode.LIVE:
            return False, "模拟盘不支持真实成交,请走OrderService/券商链路"
        try:
            with self._order_lock:
                if order_id not in self._orders:
                    return False, "Order not found"

                order = self._orders[order_id]
                if order.status == OrderStatus.FILLED:
                    return True, "Order already filled (idempotent retry)"
                if not order.is_active:
                    return False, f"Order is not active"
                if order.quantity<=0 or filled_price is None or not filled_price.is_finite() or filled_price<=0:
                    return False, "invalid quantity/price"
                if order.side==OrderSide.BUY:
                    if str(order.symbol).startswith(('688','689')):
                        if order.quantity<200: return False, "STAR lot >=200"
                    elif order.quantity%100!=0:
                        return False, "buy quantity must be lot of 100"
                if order.side==OrderSide.SELL:
                    pos=self._positions.get(order.symbol)
                    avail=0 if pos is None else (pos.quantity if pos.available_quantity is None else pos.available_quantity)
                    if order.quantity>avail: return False, "insufficient sellable quantity (T+1/oversell)"

                # 计算佣金
                trade_amount = filled_price * order.quantity
                commission = max(trade_amount * Decimal(str(self._trading_config["commission_rate"])), self._trading_config["min_commission"])
                commission += trade_amount * Decimal('0.00001')  # transfer fee
                if order.side==OrderSide.SELL:
                    commission += trade_amount * Decimal('0.0005')  # stamp tax sell-only
                pf=self._portfolios.get(self._default_portfolio_id)
                if pf is None:
                    # 组合未初始化不得无现金约束成交(fail-open)
                    return False, "portfolio not initialized"
                if order.side==OrderSide.BUY and trade_amount+commission>pf.cash:
                    return False, "insufficient cash"
                import copy as _copy
                _snap = (pf.cash, _copy.deepcopy(self._positions), _copy.deepcopy(self._trading_metrics),
                         order.filled_quantity, order.filled_price, order.commission, order.status,
                         order.filled_time, dict(self._active_orders))
                _new_cash = pf.cash + (-(trade_amount+commission) if order.side==OrderSide.BUY else (trade_amount-commission))
                if not _new_cash.is_finite():
                    return False, "cash would become non-finite"
                pf.cash = _new_cash

                # 更新订单
                order.filled_quantity = order.quantity
                order.filled_price = filled_price
                order.commission = commission
                order.status = OrderStatus.FILLED
                order.filled_time = datetime.now()

                if order_id in self._active_orders:
                    del self._active_orders[order_id]

                self._trading_metrics.filled_orders += 1
                self._trading_metrics.active_orders = len(self._active_orders)
                self._trading_metrics.total_volume += trade_amount
                self._trading_metrics.total_commission += commission
                if not self._update_position_from_trade(order, filled_price, commission):
                    (pf.cash, self._positions, self._trading_metrics,
                     order.filled_quantity, order.filled_price, order.commission,
                     order.status, order.filled_time, self._active_orders) = _snap
                    return False, "position update failed, rolled back"
                pf.positions = self._positions
                try:
                    pf._recalculate()
                except Exception as _re:
                    (pf.cash, self._positions, self._trading_metrics,
                     order.filled_quantity, order.filled_price, order.commission,
                     order.status, order.filled_time, self._active_orders) = _snap
                    pf.positions = self._positions
                    logger.error(f"组合重算失败已回滚成交: {_re}")
                    return False, "portfolio recalculate failed, rolled back"

            # 发布事件失败不得把已成交翻成失败
            try:
                self._event_bus.publish(TradeExecutedEvent(trade_record={
                    'order_id': order_id, 'symbol': order.symbol,
                    'side': str(order.side), 'quantity': order.quantity,
                    'price': float(filled_price), 'commission': float(commission)}))
            except Exception as _e:
                logger.warning(f"TradeExecutedEvent发布失败(已成交): {_e}")

            logger.info(f"Order executed: {order_id} - {order.quantity}@{filled_price}")
            return True, "Simulated order executed (local only, not broker fill)"

        except Exception as e:
            logger.error(f"Failed to execute order: {e}")
            return False, f"Order execution failed: {e}"

    def _update_position_from_trade(self, order: TradingOrder, filled_price: Decimal, commission: Decimal) -> bool:
        """从交易更新持仓"""
        try:
            with self._position_lock:
                if order.symbol not in self._positions:
                    if order.side == OrderSide.BUY:
                        position = Position(symbol=order.symbol,symbol_name=order.symbol_name,quantity=order.quantity,
                            cost_price=(filled_price*order.quantity+commission)/order.quantity,
                            current_price=filled_price,
                            market_value=filled_price*order.quantity,
                            available_quantity=0, buy_date=datetime.now().date())
                        self._positions[order.symbol] = position
                        self._trading_metrics.total_positions += 1
                else:
                    position = self._positions[order.symbol]

                    if order.side == OrderSide.BUY:
                        # 买入：增加持仓
                        old_cost = position.cost_price * position.quantity
                        new_cost = old_cost + (filled_price * order.quantity) + commission
                        new_quantity = position.quantity + order.quantity
                        position.cost_price = new_cost / new_quantity
                        if position.available_quantity is None: position.available_quantity=position.quantity
                        position.quantity = new_quantity
                        position.buy_date=datetime.now().date()
                        position.update_market_data(filled_price)

                    elif order.side == OrderSide.SELL:
                        position.quantity -= order.quantity
                        if position.available_quantity is not None:
                            position.available_quantity -= order.quantity

                        if position.quantity <= 0:
                            del self._positions[order.symbol]
                            self._trading_metrics.total_positions -= 1
                        else:
                            position.update_market_data(filled_price)

            try:
                _pos = self._positions.get(order.symbol)
                self._event_bus.publish(PositionUpdatedEvent(
                    portfolio=self._portfolios.get(self._default_portfolio_id),
                    updated_positions=[_pos] if _pos is not None else []))
            except Exception as _e:
                logger.warning(f"PositionUpdatedEvent发布失败: {_e}")

            return True
        except Exception as e:
            logger.error(f"Failed to update position from trade: {e}")
            return False

    def get_order(self, order_id: str) -> Optional[TradingOrder]:
        """获取订单信息"""
        with self._order_lock:
            _o = self._orders.get(order_id)
            return copy.deepcopy(_o) if _o is not None else None

    def get_active_orders(self) -> List[TradingOrder]:
        """获取活跃订单"""
        with self._order_lock:
            return copy.deepcopy(list(self._active_orders.values()))

    def get_position(self, symbol: str) -> Optional[Position]:
        """获取持仓信息"""
        with self._position_lock:
            _pos = self._positions.get(symbol)
            return copy.deepcopy(_pos) if _pos is not None else None

    def _get_current_price(self, stock_code: str, stock_name: str) -> Decimal:
        """
        获取当前价格

        优先级：
        1. 从 MarketService 获取实时行情
        2. 从持仓获取当前价格
        3. 抛出异常（不使用模拟数据）

        Args:
            stock_code: 股票代码
            stock_name: 股票名称

        Returns:
            当前价格

        Raises:
            ValueError: 无法获取价格时抛出
        """
        # 1. 尝试从 MarketService 获取实时行情
        if self._market_service:
            try:
                quote = self._market_service.get_quote(stock_code)
                if quote and quote.current_price:
                    logger.debug(f"Got real-time price for {stock_code}: {quote.current_price}")
                    return quote.current_price
            except Exception as e:
                logger.warning(f"Failed to get quote from MarketService: {e}")

        # 2. 尝试从持仓获取当前价格
        position = self.get_position(stock_code)
        if position and position.current_price:
            logger.debug(f"Got position price for {stock_code}: {position.current_price}")
            return position.current_price

        # 3. 无法获取价格，抛出异常
        error_msg = f"无法获取 {stock_code}({stock_name}) 的实时行情，请确保行情系统正常运行"
        logger.error(error_msg)
        raise ValueError(error_msg)

    def get_all_positions(self) -> Dict[str, Position]:
        """获取所有持仓"""
        with self._position_lock:
            return copy.deepcopy(self._positions)

    def update_market_data(self, symbol: str, price: Decimal):
        """更新市场数据"""
        try:
            with self._position_lock:
                if symbol in self._positions:
                    position = self._positions[symbol]
                    position.update_market_data(price)

        except Exception as e:
            logger.error(f"Failed to update market data: {e}")

    def get_trading_metrics(self) -> TradingMetrics:
        """获取交易指标"""
        with self._service_lock:
            return copy.deepcopy(self._trading_metrics)  # 读不刷时间,陈旧不冒充新鲜

    def get_performance_stats(self) -> Dict[str, Any]:
        """
        获取性能统计信息

        Returns:
            包含性能统计的字典
        """
        try:
            with self._service_lock:
                # 获取投资组合
                portfolio = self.get_portfolio()

                # 获取交易指标
                metrics = self.get_trading_metrics()

                # 口径:活跃订单+持仓数,不是策略数;不冒充策略统计
                active_orders_positions = len(self._active_orders) + len([p for p in self._positions.values() if p.quantity > 0])
                success_rate = (metrics.filled_orders / metrics.total_orders * 100
                                if metrics.total_orders > 0 else None)
                return {
                    'active_strategies': None, 'total_strategies': None,
                    'active_orders_positions': active_orders_positions,
                    'total_orders': metrics.total_orders,
                    'filled_orders': metrics.filled_orders,
                    'cancelled_orders': metrics.cancelled_orders,
                    'success_rate': success_rate,
                    'total_profit_loss': float(portfolio.total_profit_loss) if portfolio else None,
                    'total_profit_loss_pct': portfolio.total_profit_loss_pct if portfolio else None,
                    'win_rate': None, 'max_drawdown': None, 'sharpe_ratio': None,
                }

        except Exception as e:
            logger.error(f"Failed to get performance stats: {e}")
            return {'error': str(e), 'active_strategies': None, 'total_strategies': None,
                    'total_orders': None, 'filled_orders': None, 'cancelled_orders': None,
                    'success_rate': None, 'total_profit_loss': None,
                    'total_profit_loss_pct': None, 'win_rate': None,
                    'max_drawdown': None, 'sharpe_ratio': None}

    def _do_health_check(self) -> Dict[str, Any]:
        """执行健康检查"""
        try:
            return {
                "status": "unverified",  # 无券商探针不报healthy
                "verified": False,  # 仅进程存活,无券商连接探针
                "active_orders": len(self._active_orders),
                "total_positions": len(self._positions),
                "total_orders": self._trading_metrics.total_orders,
            }

        except Exception as e:
            return {"status": "error", "error": str(e)}

    def _do_dispose(self) -> None:
        """清理资源: 先断开全部券商接口查回执, 失败上抛(基类据此不置DISPOSED可重试);
        不得先抹订单/持仓记录而券商连接仍活。"""
        logger.info("Disposing TradingService resources...")
        errors = []
        with self._ctp_lock:
            for _aid, _iface in list(self._ctp_interfaces.items()):
                try:
                    if _iface.disconnect() is False:
                        errors.append(f'CTP交易接口断开未确认:{_aid}')
                    else:
                        del self._ctp_interfaces[_aid]
                except Exception as e:
                    errors.append(f'CTP交易接口断开异常:{_aid}:{e}')
            for _aid, _iface in list(self._ctp_market_interfaces.items()):
                try:
                    if _iface.disconnect() is False:
                        errors.append(f'CTP行情接口断开未确认:{_aid}')
                    else:
                        del self._ctp_market_interfaces[_aid]
                except Exception as e:
                    errors.append(f'CTP行情接口断开异常:{_aid}:{e}')
        if errors:
            raise RuntimeError(f"TradingService dispose未完成: {errors}")
        with self._order_lock:
            self._orders.clear()
            self._active_orders.clear()
            if getattr(self,'_idem_seen',None) is not None: self._idem_seen.clear()
        with self._position_lock:
            self._positions.clear()
        with self._portfolio_lock:
            self._portfolios.clear()
        logger.info("TradingService disposed successfully")

    def get_trade_history(self, limit: int = 50) -> List[TradeRecord]:
        """
        获取交易历史记录

        Args:
            limit: 返回记录数量限制，默认50条

        Returns:
            交易记录列表，按时间倒序排列
        """
        try:
            with self._trade_history_lock:
                # 按时间倒序排列，返回最近的记录
                sorted_history = sorted(
                    self._trade_history,
                    key=lambda x: x.timestamp,
                    reverse=True
                )
                if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
                    raise ValueError(f"limit须为非负整数: {limit!r}")
                self.last_query_error = None
                return copy.deepcopy(sorted_history[:limit])

        except Exception as e:
            self.last_query_error = str(e)
            logger.error(f"获取交易历史失败: {e}")
            return []

    def add_trade_record(self, trade_record: TradeRecord) -> None:
        """
        添加交易记录到历史

        Args:
            trade_record: 交易记录
        """
        try:
            with self._trade_history_lock:
                # 幂等:同order_id重试不得双记交易记录(execute_order幂等但记录曾每次追加)
                _oid = getattr(trade_record, 'order_id', None)
                if _oid and any(getattr(r, 'order_id', None) == _oid
                                for r in self._trade_history):
                    logger.debug(f"交易记录已存在,跳过重复添加: order_id={_oid}")
                    return
                self._trade_history.append(copy.deepcopy(trade_record))

                # 限制历史记录数量，避免内存过度使用
                max_history_size = 1000
                if len(self._trade_history) > max_history_size:
                    # 保留最新的记录
                    self._trade_history = sorted(
                        self._trade_history,
                        key=lambda x: x.timestamp,
                        reverse=True
                    )[:max_history_size]

            logger.debug(f"添加交易记录: {trade_record.trade_id}")

        except Exception as e:
            logger.error(f"添加交易记录失败: {e}")

    def clear_trade_history(self) -> None:
        """清空交易历史记录"""
        try:
            with self._trade_history_lock:
                self._trade_history.clear()
            logger.info("交易历史记录已清空")

        except Exception as e:
            logger.error(f"清空交易历史失败: {e}")

    def clear_all_positions(self) -> Tuple[bool, str]:
        """
        清空所有持仓

        Returns:
            (success, message) 成功标志和消息
        """
        try:
            with self._position_lock:
                if not self._positions:
                    return False, "没有持仓需要清空"

                # 获取所有持仓信息用于日志
                positions_info = [
                    f"{pos.symbol_name}({pos.symbol}): {pos.quantity}股"
                    for pos in self._positions.values()
                ]

                # 清空持仓
                self._positions.clear()
                self._trading_metrics.total_positions = 0

                # 更新存储组合本体(get_portfolio是deepcopy,改它不落存储)
                with self._portfolio_lock:
                    for portfolio in self._portfolios.values():
                        portfolio.positions.clear()
                        portfolio._recalculate()

                logger.info(f"已清空所有持仓: {', '.join(positions_info)}")
                return True, f"已清空 {len(positions_info)} 个本地持仓记录（未下卖单、未动现金，非真实平仓）"

        except Exception as e:
            logger.error(f"清空持仓失败: {e}")
            return False, f"清空持仓失败: {e}"

    def cancel_order(self, order_id: str) -> Tuple[bool, str]:
        """
        撤销订单

        Args:
            order_id: 订单ID

        Returns:
            (success, message) 成功标志和消息
        """
        try:
            if self.get_mode() == TradingMode.LIVE:
                return False, "模拟盘不支持真实撤单, 请走券商撤单链路"
            with self._order_lock:
                if order_id not in self._orders:
                    return False, f"订单 {order_id} 不存在"

                order = self._orders[order_id]

                if not order.is_active:
                    return False, f"订单 {order_id} 状态为 {order.status}，无法撤销"

                # 更新订单状态为已取消
                order.status = OrderStatus.CANCELLED

                if order_id in self._active_orders:
                    del self._active_orders[order_id]

                self._trading_metrics.cancelled_orders += 1
                self._trading_metrics.active_orders = len(self._active_orders)

                logger.info(f"模拟订单已撤销: {order_id}")
                return True, f"模拟订单 {order_id} 已撤销（未真实撤单）"

        except Exception as e:
            logger.error(f"撤销订单失败: {e}")
            return False, f"撤销订单失败: {e}"

    def get_portfolio(self, portfolio_id: Optional[str] = None) -> Optional[Portfolio]:
        """
        获取投资组合

        Args:
            portfolio_id: 投资组合ID，如果为None则返回默认组合

        Returns:
            投资组合对象，如果不存在则返回None
        """
        try:
            with self._portfolio_lock:
                target_id = portfolio_id or self._default_portfolio_id

                # 未知组合不自动生成10万假资金;默认组合仅初始化/显式创建
                if target_id not in self._portfolios:
                    self.last_query_error = f'portfolio_not_found:{target_id}'
                    return None

                self.last_query_error = None
                import copy as _copy
                return _copy.deepcopy(self._portfolios.get(target_id))  # 活引用隔离

        except Exception as e:
            self.last_query_error = str(e)
            logger.error(f"获取投资组合失败: {e}")
            return None

    def _create_default_portfolio(self, portfolio_id: str) -> Portfolio:
        """
        创建默认投资组合

        Args:
            portfolio_id: 投资组合ID

        Returns:
            创建的投资组合对象
        """
        try:
            portfolio = Portfolio(
                portfolio_id=portfolio_id,
                name=f"默认投资组合-{portfolio_id}",
                cash=Decimal('100000.0'),  # 默认10万资金
                total_cost=Decimal('0'),
                total_market_value=Decimal('0'),
                total_profit_loss=Decimal('0')
            )

            self._portfolios[portfolio_id] = portfolio
            logger.info(f"创建默认投资组合: {portfolio_id}")

            return portfolio

        except Exception as e:
            logger.error(f"创建默认投资组合失败: {e}")
            raise

    def get_all_portfolios(self) -> Dict[str, Portfolio]:
        """获取所有投资组合"""
        try:
            with self._portfolio_lock:
                self.last_query_error = None
                import copy as _copy
                return _copy.deepcopy(self._portfolios)

        except Exception as e:
            self.last_query_error = str(e)
            logger.error(f"获取所有投资组合失败: {e}")
            return {}

    def get_strategy_status(self, strategy_id: str) -> Optional[Dict[str, Any]]:
        """获取策略状态信息
        
        Args:
            strategy_id: 策略ID
            
        Returns:
            包含策略状态信息的字典，如果策略不存在则返回None
        """
        try:
            # 检查策略是否在策略配置中存在
            from ..containers import get_service_container
            container = get_service_container()
            
            try:
                from .strategy_service import StrategyService
                strategy_service = container.resolve(StrategyService)
                
                _cfg = strategy_service.get_strategy_config(strategy_id) if strategy_service else None
                if _cfg is not None:
                    config = _cfg
                    
                    # 返回策略状态信息
                    return {
                        'state': 'configured' if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(config.enabled) else 'disabled',
                        'strategy_id': strategy_id,
                        'plugin_type': config.plugin_type,
                        'enabled': __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(config.enabled),
                        'created_at': config.created_at.isoformat(),
                        'updated_at': config.updated_at.isoformat(),
                        'last_run': None,  # 可以后续扩展为实际的上次运行时间
                        'performance': None  # 可以后续扩展为实际性能数据
                    }
                else:
                    logger.warning(f"策略配置不存在: {strategy_id}")
                    return {
                        'state': 'not_found',
                        'strategy_id': strategy_id,
                        'error': 'Strategy configuration not found'
                    }
                    
            except Exception as e:
                logger.error(f"获取策略服务失败: {e}")
                # 如果无法获取策略服务，返回基本状态
                return {
                    'state': 'unknown',
                    'strategy_id': strategy_id,
                    'error': f'Strategy service unavailable: {str(e)}'
                }
                
        except Exception as e:
            logger.error(f"获取策略状态失败: {e}")
            return {
                'state': 'error',
                'strategy_id': strategy_id,
                'error': str(e)
            }


    # ==================== CTP接口管理 ====================

    def connect_ctp_account(self, account_id: str) -> Tuple[bool, str]:
        """
        连接CTP账户
        
        Args:
            account_id: 账户ID
            
        Returns:
            (success, message) 成功标志和消息
        """
        try:
            from core.trading.account_manager import AccountManager
            from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
            from core.trading.interfaces.ctp_market_interface import CTPMarketInterface
            from core.trading.interfaces.ctp_config import CTPConfig
            from core.trading.account_models import TradingInterfaceType
            
            account_manager = self._service_container.resolve(AccountManager)
            account = account_manager.get_account(account_id)
            
            if not account:
                return False, f"账户不存在: {account_id}"
            
            if account.trading_interface_type != TradingInterfaceType.CTP:
                return False, f"账户不是CTP类型: {account_id}"
            
            # 迭代127 P0: 身份按broker/front核实,禁止以account_id命名前缀判模拟
            # (真实柜台账户自命名simnow_前缀会标模拟,paper模式向真实前置真报单)
            from core.trading.order_executor import _ctp_simulation_identity
            is_simulation = _ctp_simulation_identity(account)
            if is_simulation is None:
                return False, f"CTP模拟身份无法核实(broker/front/显式字段冲突或未知),拒绝连接: {account_id}"
            
            config = CTPConfig(
                trade_front=account.ctp_trade_front,
                quote_front=account.ctp_quote_front,
                broker_id=account.ctp_broker_id,
                investor_id=account.ctp_investor_id,
                password=account.ctp_password,
                app_id=account.ctp_app_id,
                auth_code=account.ctp_auth_code,
                product_info=account.ctp_product_info,
                use_simulation=is_simulation
            )
            
            ctp_interface = CTPTradingInterface(config, self._event_bus)
            
            from core.bool_parsing import receipt_ok as _rok_ctp
            if not _rok_ctp(ctp_interface.connect()):
                return False, f"CTP交易接口连接失败: {account_id}，请确保CTP SDK已安装"

            if not _rok_ctp(ctp_interface.login()):
                return False, f"CTP交易接口登录失败: {account_id}，请检查账户配置"
            
            ctp_market_interface = CTPMarketInterface(config, self._event_bus)
            _market_ok = False
            if not _rok_ctp(ctp_market_interface.connect()):
                logger.warning(f"CTP行情接口连接失败: {account_id}，将继续使用交易接口")
            elif not _rok_ctp(ctp_market_interface.login()):
                logger.warning(f"CTP行情接口登录失败: {account_id}，将继续使用交易接口")
                ctp_market_interface.disconnect()
            else:
                _market_ok = True

            with self._ctp_lock:
                # 重连先断旧会话,防旧已登录会话泄漏且disconnect只断新者
                for _reg in (self._ctp_interfaces, self._ctp_market_interfaces):
                    _old = _reg.pop(account_id, None)
                    if _old is not None and _old.disconnect() is False:
                        _reg[account_id] = _old
                        ctp_interface.disconnect()
                        if _market_ok:
                            ctp_market_interface.disconnect()
                        return False, f"CTP旧会话断开未确认,拒绝重连覆盖: {account_id}"
                self._ctp_interfaces[account_id] = ctp_interface
                if _market_ok:
                    self._ctp_market_interfaces[account_id] = ctp_market_interface

            # R255-P0 双实例打通: 将已登录的 CTP 实例注入 OrderExecutor 账户缓存,
            # 下单路径复用本实例, 不再由 OrderExecutor 新建独立 CTP 接口 (避免
            # "CTP已连接"却用另一实例下单的割裂). OrderExecutor 不可解析时静默跳过.
            _inject_ok = False
            try:
                from core.trading.order_executor import OrderExecutor
                resolve_oe = getattr(
                    self._service_container, 'try_resolve', self._service_container.resolve)
                order_executor = resolve_oe(OrderExecutor)
                if order_executor is not None:
                    if order_executor.set_trading_interface(ctp_interface, account_id=account_id) is False:
                        logger.warning(f"CTP接口注入被拒绝(degraded): {account_id}")
                    else:
                        _inject_ok = True
                        logger.info(f"CTP交易接口已注入 OrderExecutor: {account_id}")
            except Exception as e:
                logger.warning(f"注入 CTP 接口到 OrderExecutor 失败(degraded): {e}")

            env_type = "SimNow模拟环境" if is_simulation else "实盘环境"
            if not _inject_ok:
                return True, f"CTP已登录但执行器注入未确认(degraded,下单路径未接通): {account_id} ({env_type})"
            if not _market_ok:
                logger.warning(f"CTP交易已连接但行情未连接(degraded): {account_id}")
                return True, f"CTP交易接口连接成功但行情未连接(degraded): {account_id} ({env_type})"
            logger.info(f"CTP账户连接成功: {account_id} ({env_type})")
            return True, f"CTP账户连接成功: {account_id} ({env_type})"
            
        except Exception as e:
            logger.error(f"连接CTP账户失败: {e}")
            return False, f"连接CTP账户失败: {e}"

    def disconnect_ctp_account(self, account_id: str) -> Tuple[bool, str]:
        """
        断开CTP账户连接
        
        Args:
            account_id: 账户ID
            
        Returns:
            (success, message) 成功标志和消息
        """
        try:
            with self._ctp_lock:
                was_connected = (account_id in self._ctp_interfaces
                                 or account_id in self._ctp_market_interfaces)
                _disc_errors = []
                if account_id in self._ctp_interfaces:
                    if self._ctp_interfaces[account_id].disconnect() is False:
                        _disc_errors.append('CTP交易接口断开未确认')
                    else:
                        del self._ctp_interfaces[account_id]

                if account_id in self._ctp_market_interfaces:
                    if self._ctp_market_interfaces[account_id].disconnect() is False:
                        _disc_errors.append('CTP行情接口断开未确认')
                    else:
                        del self._ctp_market_interfaces[account_id]
                if _disc_errors:
                    # 未确认断开保留注册表引用可重试,不报已断开
                    return False, f"CTP断开未确认,保留引用待重试: {_disc_errors}"

            # 同步注销注入 OrderExecutor 的同一实例,否则下单路径
            # 仍复用已断开接口(禁用复活)
            try:
                from core.trading.order_executor import OrderExecutor
                resolve_oe = getattr(
                    self._service_container, 'try_resolve', self._service_container.resolve)
                order_executor = resolve_oe(OrderExecutor)
                if order_executor is not None and hasattr(order_executor, 'clear_trading_interface'):
                    if order_executor.clear_trading_interface(account_id) is False:
                        return False, f"CTP已断开但执行器接口注销未确认,待对账: {account_id}"
            except Exception as e:
                logger.warning(f"注销 OrderExecutor CTP 接口失败: {e}")
                return False, f"CTP已断开但执行器接口注销失败,待对账: {e}"

            if not was_connected:
                return False, f"CTP账户未连接(already_disconnected): {account_id}"
            logger.info(f"CTP账户已断开: {account_id}")
            return True, f"CTP账户已断开: {account_id}"
            
        except Exception as e:
            logger.error(f"断开CTP账户失败: {e}")
            return False, f"断开CTP账户失败: {e}"

    def get_ctp_connection_status(self, account_id: str) -> dict:
        """
        获取CTP连接状态
        
        Args:
            account_id: 账户ID
            
        Returns:
            dict: 连接状态信息
        """
        try:
            with self._ctp_lock:
                def _real_connected(_iface):
                    if _iface is None:
                        return False
                    _v = getattr(_iface, 'is_connected', None)
                    if callable(_v):
                        try:
                            return bool(_v())
                        except Exception:
                            return False
                    if isinstance(_v, bool):
                        return _v
                    return bool(getattr(_iface, '_logged_in', False))
                trading_connected = _real_connected(self._ctp_interfaces.get(account_id))
                market_connected = _real_connected(self._ctp_market_interfaces.get(account_id))
                
                return {
                    'account_id': account_id,
                    'trading_connected': trading_connected,
                    'market_connected': market_connected,
                    'fully_connected': trading_connected and market_connected
                }
                
        except Exception as e:
            logger.error(f"获取CTP连接状态失败: {e}")
            return {
                'account_id': account_id,
                'trading_connected': False,
                'market_connected': False,
                'fully_connected': False,
                'error': str(e)
            }

    def subscribe_ctp_quote(self, account_id: str, symbols: List[str]) -> Tuple[bool, str]:
        """
        订阅CTP行情
        
        Args:
            account_id: 账户ID
            symbols: 合约代码列表
            
        Returns:
            (success, message) 成功标志和消息
        """
        try:
            with self._ctp_lock:
                if account_id not in self._ctp_market_interfaces:
                    return False, f"CTP行情接口未连接: {account_id}"
                
                ctp_market_interface = self._ctp_market_interfaces[account_id]
                success = ctp_market_interface.subscribe_quote(symbols)
                
                if success:
                    return True, f"订阅CTP行情成功: {len(symbols)} 个合约"
                else:
                    return False, "订阅CTP行情失败"
                    
        except Exception as e:
            logger.error(f"订阅CTP行情失败: {e}")
            return False, f"订阅CTP行情失败: {e}"

    def get_ctp_quote(self, account_id: str, symbol: str) -> Optional[Any]:
        """
        获取CTP行情数据
        
        Args:
            account_id: 账户ID
            symbol: 合约代码
            
        Returns:
            行情数据，如果不存在则返回 None
        """
        try:
            with self._ctp_lock:
                if account_id not in self._ctp_market_interfaces:
                    logger.warning(f"CTP行情接口未连接: {account_id}")
                    return None
                
                ctp_market_interface = self._ctp_market_interfaces[account_id]
                return ctp_market_interface.get_quote(symbol)
                
        except Exception as e:
            logger.error(f"获取CTP行情数据失败: {e}")
            return None
