"""
订单执行器

负责订单执行与接口对接
"""

import math
import os
import threading
from loguru import logger
from datetime import datetime
from typing import Optional, Dict, Any, List
from enum import Enum
from dataclasses import dataclass

from core.trading.order_models import Order, OrderFill, OrderType, OrderStatus, OrderCategory
from core.trading.order_repository import OrderRepository, get_order_repository
from core.containers import ServiceContainer
from core.events import get_event_bus
from core.events.event_bus import EventBus
from core.plugin_types import AssetType
from core.trading.trading_types import ExecutionResult, ExecutionStatus, TradingInterface
# 注意：真实交易接口（XTP/CTP/miniQMT）不在模块级导入，改为延迟到实际使用/连接时加载，
# 避免模块导入链加载 C 扩展 (.pyd) 触发原生崩溃 (0xC0000005)。

from core.trading.account_models import TradingInterfaceType, Account
from typing import Optional



_SIMNOW_FRONTS = {
    "tcp://180.168.146.187:10130", "tcp://180.168.146.187:10132",
    "tcp://180.168.146.187:10134", "tcp://180.168.146.187:10201",
}

# 资金模型分类:衍生品开仓按保证金,现金资产买入全额;
# 资产未知时以 margin_ratio>0 判保证金开仓(兼容无 asset_type 的
# 期货单),开空卖出款受限入冻结、平仓释放保证金只结算实际盈亏/成本。
_DERIVATIVE_ASSETS = frozenset({'futures', 'option', 'commodity'})
_CASH_ASSETS = frozenset({
    'stock_a', 'stock_b', 'stock_h', 'stock_us', 'stock_hk',
    'fund', 'bond', 'crypto', 'forex', 'warrant', 'index',
    'sector', 'industry_sector', 'concept_sector'})
_OPEN_LONG_SIDES = frozenset({'buy', 'open_long', 'long', 'open'})
_OPEN_SHORT_SIDES = frozenset({'short', 'open_short'})
_CLOSE_LONG_SIDES = frozenset({'sell', 'close_long', 'close', 'reduce'})
_CLOSE_SHORT_SIDES = frozenset({'cover', 'close_short'})


_LONG_SIDE_ALIASES = frozenset({'long', 'buy', 'open_long', '多', '多头'})
_SHORT_SIDE_ALIASES = frozenset({'short', 'sell', 'open_short', '空', '空头'})


def _position_side(pos):
    """持仓方向归一化:只认 long/short 及明确别名(iter209)。

    未知/缺失/None/非字符串返 None=未评估,调用方不得当多头
    豁免/计数/生成平仓单。
    """
    _raw = getattr(pos, 'side', None)
    _raw = getattr(_raw, 'value', _raw)
    if not isinstance(_raw, str):
        return None
    _s = _raw.strip().lower()
    if _s in _LONG_SIDE_ALIASES:
        return 'long'
    if _s in _SHORT_SIDE_ALIASES:
        return 'short'
    return None


def _asset_str(obj) -> str:
    _at = getattr(obj, 'asset_type', None)
    return str(getattr(_at, 'value', _at) or '').strip().lower()


def _side_str(obj) -> str:
    _ot = getattr(obj, 'order_type', None)
    return str(getattr(_ot, 'value', _ot) or '').strip().lower()


def _valid_multiplier(value):
    """合约乘数:有限正数才有效,非法返回 None(fail-closed不按1)。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(float(value)) or float(value) <= 0:
        return None
    return float(value)


def _order_multiplier(order):
    return _valid_multiplier(getattr(order, 'contract_multiplier', 1))


def _position_multiplier(pos):
    _mult = getattr(pos, 'contract_multiplier', None)
    if _mult is None:
        _md = getattr(pos, 'metadata', None) or {}
        _mult = _md.get('contract_multiplier', 1) if isinstance(_md, dict) else 1
    return _valid_multiplier(_mult)


def _margin_ratio_of(order):
    _mr = getattr(order, 'margin_ratio', 0)
    if isinstance(_mr, bool) or not isinstance(_mr, (int, float)) \
            or not math.isfinite(float(_mr)) or not (0 <= float(_mr) <= 1):
        return None
    return float(_mr)


def _funds_model(order) -> str:
    """按资产类型+开平语义选资金模型;非法保证金率返回 'invalid'。"""
    side, asset = _side_str(order), _asset_str(order)
    mr = _margin_ratio_of(order)
    if mr is None:
        return 'invalid'
    derivative = asset in _DERIVATIVE_ASSETS
    unknown = asset not in _DERIVATIVE_ASSETS and asset not in _CASH_ASSETS
    if side in _OPEN_LONG_SIDES:
        # 期货/期权开多按保证金;现金股票即使带 margin_ratio 仍全额
        # (融资口径未建模不得少冻);期权权利金单 margin_ratio=0 全额
        return 'margin_open' if mr > 0 and (derivative or unknown) else 'cash_buy'
    if side in _OPEN_SHORT_SIDES:
        if mr <= 0:
            return 'invalid'
        return 'margin_open_short' if derivative \
            else 'margin_open_short_restricted'
    if side in _CLOSE_LONG_SIDES:
        return 'margin_close_long' if derivative and mr > 0 else 'cash_sell'
    if side in _CLOSE_SHORT_SIDES:
        return 'margin_close_short' if derivative \
            else 'restricted_close_short'
    return 'invalid'


def _is_derivative_fee(order, model=None) -> bool:
    asset = _asset_str(order)
    if asset in _DERIVATIVE_ASSETS:
        return True
    # 资产未知但保证金模型+乘数!=1 按衍生品费用(不收印花/过户)
    mult = _order_multiplier(order)
    return asset not in _CASH_ASSETS and mult not in (None, 1.0) \
        and (model or _funds_model(order)).startswith('margin')

def _ctp_simulation_identity(account):
    """CTP模拟身份核实:显式字段优先(strict),否则broker=9999且front在SimNow清单=模拟,
    broker非9999=真实,其余未知None拒绝。防真实前置标模拟在paper模式真报单。"""
    from core.bool_parsing import strict_bool as _sb
    _broker = str(getattr(account, 'ctp_broker_id', '') or '').strip()
    _front = str(getattr(account, 'ctp_trade_front', '') or '').strip()
    _derived = None
    if _broker == '9999' and _front in _SIMNOW_FRONTS:
        _derived = True
    elif _broker and _broker != '9999':
        _derived = False
    _explicit = getattr(account, 'ctp_use_simulation', None)
    if _explicit is not None:
        _v = _explicit if isinstance(_explicit, bool) else _sb(_explicit, default=None)
        if _v is None:
            return None
        # 迭代125 P0: 显式值与broker/front推导冲突拒绝连接,不采信一侧
        if _derived is not None and _v != _derived:
            return None
        return _v
    return _derived

class MockTradingInterface(TradingInterface):
    """模拟交易接口 - 整合真实计算链路（AccountManager + TradingEngine）"""

    # R255-P0: Mock 接口标记 (模式闸门放行依据: _is_mock_interface=True → 不拦截)
    _is_mock_interface = True
    is_simulated = True
    is_real_broker = False
    _simulation_mode = True

    def __init__(self, service_container=None, event_bus=None):
        self._orders: Dict[str, Order] = {}
        self._order_counter = 0
        self._connected = True
        self._logged_in = True

        self._service_container = service_container
        # HVD-241-P1-B: event_bus or → is not None (EventBus __len__ falsy 陷阱, R240-P0-007)
        self._event_bus = event_bus if event_bus is not None else get_event_bus()
        self._trading_engine = None
        self._account_manager = None
        self._fill_records: List[Dict[str, Any]] = []
        self._mock_lock = threading.RLock()

        self._init_real_components()

    def _init_real_components(self):
        if self._service_container:
            try:
                from core.trading.account_manager import AccountManager
                self._account_manager = self._service_container.resolve(AccountManager)
                logger.info("MockTradingInterface: 使用真实AccountManager")
            except Exception as e:
                self._account_manager = None
                logger.warning(f"MockTradingInterface: AccountManager不可用，使用默认值: {e}")

            try:
                from core.trading_engine import TradingEngine
                self._trading_engine = TradingEngine(self._service_container, self._event_bus)
                logger.info("MockTradingInterface: 使用真实TradingEngine计算链路")
            except Exception as e:
                self._trading_engine = None
                logger.warning(f"MockTradingInterface: TradingEngine初始化失败，使用默认计算: {e}")

    def connect(self) -> bool:
        self._connected = True
        return True

    def login(self) -> bool:
        self._logged_in = True
        return True

    def disconnect(self):
        self._logged_in = False
        self._connected = False

    def submit_order(self, order: Order) -> ExecutionResult:
        with self.__dict__.setdefault('_mock_lock', threading.RLock()):
            return self._submit_order_locked(order)

    def _submit_order_locked(self, order: Order) -> ExecutionResult:
        """提交订单（整合真实计算：滑点 + 手续费 + TradingEngine同步）"""
        if (isinstance(order.order_quantity, bool) or not isinstance(order.order_quantity, int) or order.order_quantity <= 0
                or isinstance(order.order_price, bool) or not isinstance(order.order_price, (int, float))
                or not math.isfinite(order.order_price) or order.order_price <= 0
                or (order.stop_price is not None and (isinstance(order.stop_price, bool) or not isinstance(order.stop_price, (int, float)) or not math.isfinite(order.stop_price) or order.stop_price <= 0))):
            return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED,
                                   message="订单价格/数量无效,拒绝模拟成交", error_code="INVALID_ORDER")
        if not getattr(self,'_connected',False) or not getattr(self,'_logged_in',False):
            return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED, message='模拟接口未连接/未登录,拒绝成交', error_code='NOT_CONNECTED')
        # 未知 order_type/category 不得默认买入/限价模拟成交:
        # 只认枚举本体(构造后篡改/鸭子对象一律拒绝)
        if not isinstance(getattr(order, 'order_type', None), OrderType) \
                or not isinstance(getattr(order, 'order_category', None),
                                  OrderCategory):
            return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED,
                                   message='订单类型/类别未知,拒绝模拟成交', error_code='INVALID_ORDER_TYPE')
        if getattr(order,'is_completed',False):
            return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED, message='订单已终态,拒绝模拟成交', error_code='ORDER_TERMINAL')
        if order.order_id in self._orders:
            return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED, message='同order_id已登记拒绝覆写', error_code='DUPLICATE_ORDER_ID')
        try:
            self._order_counter += 1
            exchange_order_id = f"SIM-EXC{self._order_counter:08d}"

            commission_pct, slippage_pct = self._get_trading_config(order)
            asset_type = getattr(order, 'asset_type', None)
            is_sell = order.order_type in (OrderType.SELL, OrderType.SHORT)
            is_buy = order.order_type in (OrderType.BUY, OrderType.COVER)

            order_category_value = order.order_category.value
            is_market_order = (order.order_category is OrderCategory.MARKET)

            if is_market_order:
                spread_pct = 0.001
                if is_buy:
                    filled_price = order.order_price * (1.0 + spread_pct + slippage_pct)
                else:
                    filled_price = order.order_price * (1.0 - spread_pct - slippage_pct)
            else:
                if is_sell:
                    filled_price = order.order_price * (1.0 - slippage_pct)
                else:
                    filled_price = order.order_price * (1.0 + slippage_pct)
            # 限价单成交价不得突破限价:买/平空<=限价,卖/开空>=限价
            # (滑点只能在限价内改善,不能模拟出不可能的成交)
            if order_category_value.lower() in ('limit', 'stop_limit'):
                filled_price = min(filled_price, float(order.order_price)) \
                    if is_buy else max(filled_price, float(order.order_price))

            # 计算手续费(含合约乘数;衍生品不收印花/过户,与成交结算同源)
            _mult = _order_multiplier(order)
            if _mult is None:
                return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED,
                                       message="合约乘数非法,拒绝模拟成交", error_code="INVALID_MULTIPLIER")
            if self._trading_engine and asset_type:
                commission = self._trading_engine._calculate_cost(
                    filled_price, order.order_quantity * _mult, is_buy=is_buy, asset_type=asset_type
                )
            else:
                commission = filled_price * order.order_quantity * _mult * commission_pct

            # 记录成交信息到 TradingEngine 内置交易日志
            fill_record = {
                'fill_id': f"FILL_{exchange_order_id}",
                'order_id': order.order_id,
                'stock_code': order.stock_code,
                'fill_price': round(filled_price, 4),
                'fill_quantity': order.order_quantity,
                'commission': round(commission, 4),
                'fill_time': datetime.now(),
                'slippage_pct': slippage_pct,
                'commission_pct': commission_pct,
            }
            self._fill_records.append(fill_record)
            order.filled_price = filled_price
            order.commission = commission
            order.filled_quantity = order.order_quantity
            from core.trading.order_models import OrderStatus as _OS2
            order.order_status = _OS2.FILLED
            order.execute_time = datetime.now()

            if self._trading_engine:
                try:
                    from core.trading_engine import TradingSignal, SignalType
                    signal = TradingSignal(
                        symbol=order.stock_code,
                        signal_type=SignalType.BUY if is_buy else SignalType.SELL,
                        timestamp=datetime.now(),
                        price=filled_price,
                        volume=order.order_quantity,
                        asset_type=asset_type,
                    )
                    self._trading_engine.signals.append(signal)
                    logger.info(f"MockTradingInterface: 已同步订单到TradingEngine: {order.order_id}")
                except Exception as e:
                    logger.warning(f"MockTradingInterface: TradingEngine同步失败: {e}")

            self._orders[order.order_id] = __import__('copy').deepcopy(order)  # 快照防外部改写状态
            while len(self._orders) > 10000:
                self._orders.pop(next(iter(self._orders)))
            if len(self._fill_records) > 10000:
                del self._fill_records[:-10000]

            logger.info(
                f"MockTradingInterface: 订单提交 | {order.order_id} -> {exchange_order_id} | "
                f"请求价={order.order_price:.4f} 成交价={filled_price:.4f} "
                f"滑点={slippage_pct:.4%} 佣金={commission:.4f}"
            )

            return ExecutionResult(
                order_id=order.order_id,
                status=ExecutionStatus.SIMULATED,
                message=f"模拟成交（未真实下单, 滑点调整: {filled_price:.4f}）",
                exchange_order_id=exchange_order_id,
                simulated=True,
                details={
                    'filled_price': filled_price,
                    'commission': commission,
                    'slippage_pct': slippage_pct,
                    'commission_pct': commission_pct,
                    'operation': 'submit',
                    'simulated': True,
                }
            )

        except Exception as e:
            logger.error(f"模拟提交订单失败: {e}")
            return ExecutionResult(
                order_id=order.order_id,
                status=ExecutionStatus.FAILED,
                message=f"订单提交失败: {str(e)}",
                error_code="SUBMIT_FAILED"
            )

    def _get_trading_config(self, order=None):
        commission_pct = 0.0003
        slippage_pct = 0.0001

        try:
            if self._trading_engine and order and hasattr(order, 'asset_type') and order.asset_type:
                commission_pct = self._trading_engine.commission_rates.get(
                    order.asset_type, self._trading_engine.commission_rate
                )
        except Exception as e:
            logger.debug(f"获取资产类型佣金费率失败: {e}")

        try:
            from core.trading.trading_mode import ModeContext
            paper_ctx = ModeContext.create_paper()
            slippage_pct = paper_ctx.config.get('slippage', 0.0001)
            commission_pct = paper_ctx.config.get('commission_rate', commission_pct)
        except Exception as e:
            logger.debug(f"获取模拟交易滑点配置失败: {e}")

        import math as _m
        for _n,_v,_d in (('commission',commission_pct,0.0003),('slippage',slippage_pct,0.0001)):
            if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v) or not (0 <= _v < 1):
                logger.error(f"模拟{_n}配置非法回退默认: {_v!r}")
                if _n=='commission': commission_pct=_d
                else: slippage_pct=_d
        return commission_pct, slippage_pct

    def get_fill_records(self) -> List[Dict[str, Any]]:
        """获取Mock交易成交记录（模拟TradingEngine日志）"""
        import copy as _c; return _c.deepcopy(self._fill_records)

    def cancel_order(self, order_id: str) -> ExecutionResult:
        """取消订单（模拟）"""
        try:
            with self._mock_lock:
                if order_id not in self._orders:
                    return ExecutionResult(order_id=order_id, status=ExecutionStatus.FAILED,
                                           message="订单不存在", error_code="ORDER_NOT_FOUND")
                if self._orders[order_id].is_completed:
                    return ExecutionResult(order_id=order_id, status=ExecutionStatus.FAILED,
                                           message="订单已终态,不可撤单", error_code="ORDER_TERMINAL")
                from core.trading.order_models import OrderStatus as _OS
                self._orders[order_id].order_status = _OS.CANCELLED
                logger.info(f"模拟取消订单: {order_id}")
                return ExecutionResult(
                    order_id=order_id, status=ExecutionStatus.SIMULATED,
                    message="模拟撤单（未真实下单/撤单）", simulated=True,
                    details={'operation': 'cancel', 'simulated': True})
        except Exception as e:
            logger.error(f"模拟取消订单失败: {e}")
            return ExecutionResult(order_id=order_id, status=ExecutionStatus.FAILED,
                                   message=f"订单取消失败: {e}", error_code="CANCEL_FAILED")

    def query_order_status(self, order_id: str) -> ExecutionResult:
        """查询订单状态（模拟）"""
        try:
            if order_id in self._orders:
                order = self._orders[order_id]
                logger.debug(f"模拟查询订单状态: {order_id} -> {order.order_status.value}")
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.SIMULATED,
                    message="模拟查询（本地记录, 非券商回报）",
                    simulated=True,
                    details={'order_status': order.order_status.value,
                             'operation': 'query', 'simulated': True}
                )
            else:
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message="订单不存在",
                    error_code="ORDER_NOT_FOUND"
                )

        except Exception as e:
            logger.error(f"模拟查询订单状态失败: {e}")
            return ExecutionResult(
                order_id=order_id,
                status=ExecutionStatus.FAILED,
                message=f"查询失败: {str(e)}",
                error_code="QUERY_FAILED"
            )

    def query_fund_info(self, account_id: str):
        """查询账户资金信息（整合真实AccountManager）"""
        try:
            from core.trading.account_models import FundInfo

            if not account_id:
                return None  # 空账户不回落default串号
            if self._account_manager:
                account = self._account_manager.get_account(account_id)
                if not account:
                    return None  # 不存在账户不编造100万资金
                if account:
                    fund_info = self._account_manager.get_fund_info(account_id)
                    if fund_info:
                        logger.info(f"MockTradingInterface: 使用真实AccountManager查询资金: {account_id}")
                        return fund_info
                    logger.info(f"MockTradingInterface: 使用真实AccountManager查询资金（从Account构建）: {account_id}")
                    return FundInfo(
                        account_id=account_id,
                        total_balance=account.balance,  # balance含冻结,不再加frozen双计
                        available_balance=account.available_balance,
                        frozen_balance=account.frozen_balance,
                        market_value=account.market_value,
                        total_assets=account.total_assets,
                        profit_loss=account.profit_loss,
                        profit_loss_ratio=account.profit_loss_ratio,
                        margin_used=0.0,
                        margin_available=account.available_balance,
                        maintenance_margin=account.maintenance_margin,
                        # 本地快照保留 account.update_time 并标 stale,
                        # 不刷新 now 把陈旧资金洗成新鲜实时查询
                        update_time=account.update_time,
                        metadata={'source': 'local_snapshot', 'stale': True,
                                  'simulated': True, 'margin_assessed': False}
                    )

            logger.warning("MockTradingInterface: AccountManager不可用,资金未知不编造")
            return None
        except Exception as e:
            logger.error(f"模拟查询资金信息失败: {e}")
            return None

    def query_positions(self, account_id: str):
        """查询账户持仓信息（整合真实AccountManager）"""
        try:
            if not account_id:
                return None  # 空账户不回落default串号
            if self._account_manager:
                if not self._account_manager.get_account(account_id):
                    return None  # 不存在账户不冒充空仓[]
                positions = self._account_manager.get_account_positions(account_id)
                logger.info(f"MockTradingInterface: 使用真实AccountManager查询持仓: {account_id}, 持仓数={len(positions)}")
                return positions

            logger.warning("MockTradingInterface: AccountManager不可用, 返回None表示查询失败(不冒充空仓)")
            return None
        except Exception as e:
            logger.error(f"模拟查询持仓信息失败: {e}")
            return None


class OrderExecutor:
    """订单执行器"""

    # R238-D-001 修复: 类级默认 _disposed (R235-D 标杆模式, 防御 __new__ 绕过 __init__)
    _disposed = False

    def __init__(self, service_container: ServiceContainer, event_bus: EventBus):
        # R238-D-001 修复: _disposed 标志 (R78 铁律 #6 幂等短路)
        self._disposed = False
        self.service_container = service_container
        self.event_bus = event_bus

        self.repository: OrderRepository = None
        self.trading_interface: TradingInterface = None
        
        self._trading_interfaces: Dict[AssetType, TradingInterface] = {}
        self._account_interface_cache: Dict[str, TradingInterface] = {}
        self._interface_bind_lock = threading.RLock()

        # R255-P0 模式闸门: 默认 paper, 绝不默认 live (真实资金安全铁律)
        self._trading_mode = 'paper'

        # R258-P0: 风控开关 (默认开, 资金安全铁律)。
        # enable_risk_control 由 trading_service.set_mode 经 _sync_order_executor_trading_mode
        # (trading_service.py:357-374) 联动下发; 关闭时 _pre_trade_risk_check 快速放行。
        self._risk_control_enabled = True

        # R269-D2: 风控熔断暂停标志 (由 RiskEventSubscriber 在 stop_trading/紧急平仓
        # 事件时置位, 之后 _pre_trade_risk_check 拦截所有新订单)
        self._halted = False
        self._halted_accounts = {}  # account_id -> until(None=无限期);单账户熔断不扩大全账户

        # 批次4 幂等: 已报单键 (order_id / account+client_order_id) 与
        # 已处理成交键 (fill_id), 防重复 submit / 重复 fill 双记账。
        # 内存注册表 + 订单状态机 + 落盘 fills 查询三层 (重启后靠状态机
        # 与落盘 fill_id 兜底, 见 handle_order_fill)。
        from collections import OrderedDict as _OD
        self._submitted_keys = _OD()
        self._seen_fill_ids = _OD()
        import threading as _th0; self._submitted_keys_lock=_th0.Lock()

        self._initialize()

        logger.info("订单执行器初始化完成")

    def _publish_safe(self, event_name, **kwargs):
        """业务已提交后的通知发布:异常只记标记,不翻转成败防重试双下单。"""
        try:
            _bus = getattr(self, 'event_bus', None) or getattr(self, '_event_bus', None)
            if _bus is None:
                self.last_publish_error = f"{event_name}: no event bus"
                return None
            receipt = _bus.publish(event_name, **kwargs)
            from core.bool_parsing import receipt_delivered as _rd
            if not _rd(receipt):
                self.last_publish_error = f"{event_name}: receipt={receipt!r}"
            elif receipt is False:
                self.last_publish_error = f"{event_name}: publish_rejected"
            else:
                self.last_publish_error = None
            return receipt
        except Exception as e:
            self.last_publish_error = f"{event_name}: {e}"
            logger.error(f"事件发布失败(业务已提交不翻转): {event_name}: {e}")
            return None

    def _initialize(self):
        """初始化"""
        # R272-FIX: 改用模块级懒单例 (get_order_repository), 消除与
        # order_service/monitor/analyzer 的独立 OrderCache 割裂。
        # 此前直接 OrderRepository(...) 构造 → 独立缓存实例, executor 写穿
        # 自己的缓存, order_service 等走单例缓存读, 存在 300s TTL 陈旧读
        # (test_order_management_integration.test_06 实证: DB 已 CANCELLED,
        # 缓存滞留 SUBMITTED)。同 R255-P2 治理模式。
        self.repository = get_order_repository(self.service_container, self.event_bus)

        # 注册不同资产类型的交易接口
        self._register_trading_interfaces()

        # 默认交易接口：优先使用已注册的真实交易接口（XTP/CTP），不再默认实例化模拟接口
        if self._trading_interfaces:
            first_asset_type = next(iter(self._trading_interfaces))
            self.trading_interface = self._trading_interfaces[first_asset_type]
            logger.info(f"默认交易接口: {first_asset_type.value}（真实交易接口）")
        else:
            self.trading_interface = None
            logger.warning("未配置真实交易接口，下单功能不可用")

    def _register_trading_interfaces(self):
        """注册不同资产类型的交易接口"""
        # R255-P0 Mock 保护层: HIKYUU_TRADING_MOCK=1/true (测试/沙箱环境) 时
        # 追加注册 MockTradingInterface, 供测试与仿真走模拟成交, 不触真实接口
        self._mock_enabled = os.environ.get('HIKYUU_TRADING_MOCK', '').lower() in ('1', 'true')
        # 延迟导入真实交易接口（避免模块导入链加载 C 扩展 SDK；导入失败仅跳过对应接口）
        try:
            from core.trading.interfaces.xtp_pro_trading_interface import XTPProTradingInterface
        except ImportError:
            XTPProTradingInterface = None
            logger.warning("XTP Pro 交易接口不可用，跳过注册")
        try:
            from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
        except ImportError:
            CTPTradingInterface = None
            logger.warning("CTP 交易接口不可用，跳过注册")

        # 注册股票交易接口（XTP Pro）
        if XTPProTradingInterface is not None:
            self._trading_interfaces[AssetType.STOCK_A] = XTPProTradingInterface()
            self._trading_interfaces[AssetType.STOCK_B] = XTPProTradingInterface()
            self._trading_interfaces[AssetType.STOCK_H] = XTPProTradingInterface()
            self._trading_interfaces[AssetType.STOCK_US] = XTPProTradingInterface()
            self._trading_interfaces[AssetType.STOCK_HK] = XTPProTradingInterface()

        # 注册期货交易接口（CTP）
        if CTPTradingInterface is not None:
            self._trading_interfaces[AssetType.FUTURES] = CTPTradingInterface()

        # 注册期权交易接口（CTP）
        if CTPTradingInterface is not None:
            self._trading_interfaces[AssetType.OPTION] = CTPTradingInterface()
        
        # 加密货币/外汇/债券/商品/指数/基金/权证等资产类型暂无可用的真实交易接口，
        # 不再无条件注册模拟接口（模拟接口会干扰真实场景），待接入真实接口后按需注册。
        # 已移除: CRYPTO/FOREX/BOND/COMMODITY/INDEX/FUND/WARRANT → MockTradingInterface()

        # R255-P0: Mock 保护层 (仅 HIKYUU_TRADING_MOCK=1/true 时追加注册, 不替换真实接口)
        if self._mock_enabled:
            try:
                self._trading_interfaces[AssetType.FUND] = MockTradingInterface(
                    self.service_container, self.event_bus)
                self._trading_interfaces[AssetType.CRYPTO] = MockTradingInterface(
                    self.service_container, self.event_bus)
                logger.info("Mock 保护层: 已注册 MockTradingInterface (HIKYUU_TRADING_MOCK)")
            except Exception as e:
                logger.warning(f"Mock 保护层注册失败: {e}")

        logger.info("交易接口注册完成")

        # 交易接口健康状态跟踪
        self._interface_health: Dict[AssetType, Dict[str, Any]] = {}
        self._interface_failover_map: Dict[AssetType, List[AssetType]] = {}  # 故障转移映射
        self._max_retry_count = 3  # 最大重试次数
        self._retry_delay_ms = 500  # 重试延迟（毫秒）

        # 初始化所有交易接口
        self._initialize_trading_interfaces()

    def _initialize_trading_interfaces(self):
        """初始化所有交易接口，记录健康状态"""
        # 先从账户管理器获取账户信息
        self._load_account_info_to_interfaces()
        
        # 然后初始化所有交易接口
        for asset_type, interface in self._trading_interfaces.items():
            health_info = {
                "connected": False, 
                "logged_in": False, 
                "last_error": None, 
                "retry_count": 0,
                "last_health_check": None,
                "consecutive_failures": 0,  # 连续失败次数
                "circuit_breaker": False,  # 熔断状态
                "total_requests": 0,
                "failed_requests": 0
            }
            try:
                from core.bool_parsing import receipt_ok as _rok_init
                if _rok_init(interface.connect()):
                    logger.info(f"{asset_type.value} 交易接口连接成功")
                    health_info["connected"] = True
                    if _rok_init(interface.login()):
                        logger.info(f"{asset_type.value} 交易接口登录成功")
                        health_info["logged_in"] = True
                    else:
                        logger.warning(f"{asset_type.value} 交易接口登录失败")
                        health_info["last_error"] = "登录失败"
                else:
                    logger.warning(f"{asset_type.value} 交易接口连接失败")
                    health_info["last_error"] = "连接失败"
            except Exception as e:
                logger.error(f"{asset_type.value} 交易接口初始化失败: {e}")
                health_info["last_error"] = str(e)
            
            self._interface_health[asset_type] = health_info
        
        # 设置故障转移映射（当主接口失败时，切换到备用接口）
        self._setup_failover_mapping()

    def _apply_interface_credentials(self, interface, asset_type,
                                     bound_account_id, build_fields,
                                     label, allow_unbind=False,
                                     force_invalidate=False) -> bool:
        """原子灌 XTP/XTP Pro/CTP 凭据:先全量读取校验再变更。

        读取/校验失败不改任何字段(旧会话身份仍成立);确有变更时
        已登录/已连接接口先 disconnect(失败拒绝带活会话改绑定),
        变更前失效连接/登录健康与实盘身份,全部凭据写完才最后
        写 bound_account_id,写入失败回滚旧凭据+旧绑定且健康
        保持失效,防半应用新旧混合凭据冒充已登录/串号。
        无变更重载不失效健康(force_invalidate 除外:未知身份
        清理即使字段已空也须断开活会话)。凭据值允许 None
        (模拟模式)或 bool(use_simulation),其余非 str 拒绝。
        allow_unbind=True 时 bound_account_id 须为 None(解绑清理)。
        """
        try:
            fields = build_fields()
        except Exception as e:
            logger.error(f"{label}凭据读取失败,未变更接口: {e}")
            return False
        _bound_ok = (bound_account_id is None if allow_unbind else
                     isinstance(bound_account_id, str)
                     and bool(bound_account_id.strip()))
        if not _bound_ok \
                or not isinstance(fields, dict) or not fields \
                or any(v is not None and not isinstance(v, (str, bool))
                       for v in fields.values()):
            logger.error(f"{label}凭据校验失败,未变更接口: "
                         f"bound={bound_account_id!r}")
            return False
        _keys = list(fields) + ['bound_account_id']
        try:
            _snapshot = {k: getattr(interface, k, None) for k in _keys}
        except Exception as e:
            logger.error(f"{label}凭据快照失败,未变更接口: {e}")
            return False
        _new = dict(fields, bound_account_id=bound_account_id)
        from core.bool_parsing import strict_bool as _sb_cred
        _live = any(_sb_cred(getattr(interface, _f, None))
                    for _f in ('_connected', '_logged_in',
                               '_quote_connected'))
        if all(_snapshot[k] == _new[k] for k in _keys) \
                and not (force_invalidate and _live):
            if force_invalidate:
                # 字段已是目标态但健康可能仍标已登录:失效健康
                _health0 = getattr(self, '_interface_health', None)
                if not isinstance(_health0, dict):
                    _health0 = self._interface_health = {}
                _h0 = dict(_health0.get(asset_type) or {})
                _h0.update({'connected': False, 'logged_in': False,
                            'last_error': f'{label}身份未核实拒绝连接'})
                _health0[asset_type] = _h0
            return True
        _health = getattr(self, '_interface_health', None)
        if not isinstance(_health, dict):
            _health = self._interface_health = {}
        _h = dict(_health.get(asset_type) or {})
        # 已登录换绑/改凭据先断开活会话;断开失败不改任何绑定
        if _live:
            try:
                _disc = interface.disconnect()
            except Exception as e:
                _h['last_error'] = f'凭据变更前disconnect失败拒绝改绑定: {e}'
                _health[asset_type] = _h
                logger.error(f"{label}disconnect失败拒绝改绑定: {e}")
                return False
            from core.bool_parsing import receipt_ok as _rok_disc
            if not _rok_disc(_disc, none_ok=True):
                _h['last_error'] = '凭据变更前disconnect未确认拒绝改绑定'
                _health[asset_type] = _h
                logger.error(f"{label}disconnect未确认拒绝改绑定")
                return False
        # 变更前失效旧健康:新凭据未重连验证前不得沿用已登录
        for _flag in ('_connected', '_logged_in', '_quote_connected',
                      '_callbacks_ok', '_authenticated'):
            if hasattr(interface, _flag):
                try:
                    setattr(interface, _flag, False)
                except Exception:
                    pass
        try:
            interface.is_real_broker = False
            interface.is_simulated = True
            interface._simulation_mode = True
            interface._is_mock_interface = True
        except Exception:
            pass
        _h.update({'connected': False, 'logged_in': False,
                   'last_error': '凭据已更新待重连'})
        _health[asset_type] = _h
        try:
            # bound_account_id 最后写:中途失败绑定仍是旧账户
            for _k in list(fields) + ['bound_account_id']:
                setattr(interface, _k, _new[_k])
        except Exception as e:
            for _k in list(fields) + ['bound_account_id']:
                try:
                    setattr(interface, _k, _snapshot[_k])
                except Exception:
                    pass
            _h['last_error'] = f'凭据应用失败已回滚待重连: {e}'
            logger.error(f"{label}凭据应用失败已回滚: {e}")
            return False
        return True

    def _load_account_info_to_interfaces(self):
        """从账户管理器加载账户信息到交易接口"""
        try:
            # 延迟导入交易接口类（用于 isinstance 判断，避免模块导入链加载 C 扩展 SDK）
            from core.trading.interfaces.xtp_trading_interface import XTPTradingInterface
            from core.trading.interfaces.xtp_pro_trading_interface import XTPProTradingInterface
            from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
            from core.trading.account_manager import AccountManager
            
            account_manager = self.service_container.resolve(AccountManager)
            accounts = account_manager.get_all_accounts()
            
            for account in accounts:
                # 获取账户对应的资产类型
                asset_type = self._get_asset_type_for_account(account)
                
                if asset_type and asset_type in self._trading_interfaces:
                    trading_interface = self._trading_interfaces[asset_type]
                    _bound = getattr(trading_interface, 'bound_account_id', None)
                    if _bound and _bound != account.account_id:
                        logger.error(f"接口已绑定账户{_bound},拒绝覆写凭据串号:{account.account_id}")
                        continue
                    # 类型匹配确认后才绑定,防绑错接口后账户被拒
                    _type_ok = (
                        (account.trading_interface_type == TradingInterfaceType.XTP_PRO and isinstance(trading_interface, XTPProTradingInterface)) or
                        (account.trading_interface_type == TradingInterfaceType.CTP and isinstance(trading_interface, CTPTradingInterface)) or
                        (account.trading_interface_type == TradingInterfaceType.XTP and isinstance(trading_interface, XTPTradingInterface)))
                    if not _type_ok:
                        logger.error(f"账户接口类型与已装接口不匹配拒绝绑定: {account.account_id} {account.trading_interface_type}")
                        continue
                    if account.trading_interface_type == TradingInterfaceType.XTP_PRO:
                        if isinstance(trading_interface, XTPProTradingInterface):
                            if self._apply_interface_credentials(
                                    trading_interface, asset_type,
                                    account.account_id,
                                    lambda: {
                                        'account_id': account.xtp_account_id,
                                        'password': account.xtp_password,
                                        'server_address': account.xtp_server_address,
                                        'trade_server': account.xtp_server_address,
                                        'quote_server': account.xtp_server_address},
                                    'XTP Pro'):
                                logger.info(f"使用账户信息初始化XTP Pro接口: {account.account_id}")
                    elif account.trading_interface_type == TradingInterfaceType.CTP:
                        if isinstance(trading_interface, CTPTradingInterface):
                            # 身份先核实再灌凭据,全程走原子路径:先校验
                            # 快照、已登录先disconnect、失效健康、写完
                            # 才绑账户,失败回滚旧凭据健康保持失效。
                            # 未知时原子清旧凭据+解绑,不得带凭据进
                            # _initialize 的 connect/login 标健康。
                            _sim = _ctp_simulation_identity(account)
                            if _sim is None:
                                logger.error(f"CTP模拟身份未知拒绝绑定共享接口: {account.account_id}")
                                _cleared = self._apply_interface_credentials(
                                    trading_interface, asset_type, None,
                                    lambda: {k: None for k in (
                                        'broker_id', 'investor_id',
                                        'password', 'trade_front',
                                        'quote_front', 'app_id',
                                        'auth_code', 'product_info')},
                                    'CTP未知身份清理',
                                    allow_unbind=True,
                                    force_invalidate=True)
                                _h = self._interface_health.get(asset_type) or {}
                                _h.update({'connected': False,
                                           'logged_in': False})
                                if _cleared:
                                    _h['last_error'] = 'CTP模拟身份未知拒绝连接'
                                self._interface_health[asset_type] = _h
                                continue
                            if self._apply_interface_credentials(
                                    trading_interface, asset_type,
                                    account.account_id,
                                    lambda: {
                                        'broker_id': account.ctp_broker_id,
                                        'investor_id': account.ctp_investor_id,
                                        'password': account.ctp_password,
                                        'trade_front': account.ctp_trade_front,
                                        'quote_front': account.ctp_quote_front,
                                        'app_id': account.ctp_app_id,
                                        'auth_code': account.ctp_auth_code,
                                        'product_info': account.ctp_product_info,
                                        'use_simulation': _sim},
                                    'CTP'):
                                logger.info(f"使用账户信息初始化CTP接口: {account.account_id}, 机构: {account.institution_name}")
                    elif account.trading_interface_type == TradingInterfaceType.XTP:
                        if isinstance(trading_interface, XTPTradingInterface):
                            if self._apply_interface_credentials(
                                    trading_interface, asset_type,
                                    account.account_id,
                                    lambda: {
                                        'account_id': account.xtp_account_id,
                                        'password': account.xtp_password,
                                        'server_address': account.xtp_server_address},
                                    'XTP'):
                                logger.info(f"使用账户信息初始化XTP接口: {account.account_id}")
                    else:
                        trading_interface.bound_account_id = account.account_id
                        logger.debug(f"账户 {account.account_id} 使用模拟交易接口或自定义接口")
            
        except Exception as e:
            logger.error(f"加载账户信息到交易接口失败: {e}")
    def _get_asset_type_for_account(self, account):
        """根据账户元数据/接口类型推导资产类型,未知返None不硬编码STOCK_A"""
        from core.plugin_types import AssetType
        _meta = getattr(account, 'metadata', None) or {}
        _raw = _meta.get('asset_type')
        if _raw is not None:
            try:
                return _raw if isinstance(_raw, AssetType) else AssetType(str(_raw).lower())
            except ValueError:
                logger.error(f"账户资产类型未知拒绝猜测: {_raw!r}")
                return None
        _it = str(getattr(getattr(account, 'trading_interface_type', None), 'value',
                          getattr(account, 'trading_interface_type', ''))).lower()
        if 'ctp' in _it:
            return AssetType.FUTURES
        if 'xtp' in _it or 'miniqmt' in _it or 'qmt' in _it:
            return AssetType.STOCK_A
        return None
    
    def _setup_failover_mapping(self):
        """设置故障转移映射"""
        # 股票接口失败时，尝试使用模拟接口
        # 跨资产故障转移会跨账户/跨市场报单,禁止;接口不可用如实返None
        self._interface_failover_map.clear()
    
    def check_interface_health(self, asset_type: AssetType) -> Dict[str, Any]:
        """
        检查交易接口健康状态
        
        Args:
            asset_type: 资产类型
            
        Returns:
            健康状态信息
        """
        if asset_type not in self._interface_health:
            return {"connected": False, "connection_state": "unknown",
                    "error": "接口未初始化"}

        health = self._interface_health[asset_type]
        interface = self._trading_interfaces.get(asset_type)

        if not interface:
            health["connected"] = False
            health["connection_state"] = "unknown"
            health["last_error"] = "接口对象不存在"
            return __import__('copy').deepcopy(health)

        # 连接态字段存在性:is_real_broker 或身份未知且无连接态字段时,
        # 不得保留旧 connected=True 冒充健康;明确 paper/mock 不误杀
        _has_conn_field = (
            any(callable(getattr(interface, _n, None))
                for _n in ('is_connected', 'is_logged_in'))
            or any(hasattr(interface, _n)
                   for _n in ('_connected', '_logged_in', 'connected')))
        _explicit_paper = (getattr(interface, 'is_simulated', None) is True
                           or getattr(interface, 'is_real_broker', None) is False)
        if self._interface_disconnected(interface):
            health["connected"] = False
            health["logged_in"] = False
            health["connection_state"] = "disconnected"
            health["connected_unknown"] = False
            health["last_error"] = "接口已断开/未登录(复查)"
        elif not _has_conn_field and not _explicit_paper:
            health["connected"] = False
            health["logged_in"] = False
            health["connection_state"] = "unknown"
            health["connected_unknown"] = True
            health["last_error"] = "接口无连接态字段,连接状态未知(is_real_broker或身份未知)"
        elif health.get("connected") is False:
            # 外部重连成功双向回写:须连接态明确为True,未知不翻假健康
            def _explicit(n):
                v = getattr(interface, n, None)
                try: v = v() if callable(v) else v
                except Exception: return False
                return v is True
            if any(_explicit(n) for n in ('is_connected','is_logged_in','_connected','_logged_in','connected')):
                health["connected"] = True
                health["last_error"] = None
        # 如果处于熔断状态，尝试恢复
        if health.get("circuit_breaker") and health.get("consecutive_failures", 0) >= self._max_retry_count:
            logger.warning(f"{asset_type.value} 接口处于熔断状态，尝试恢复连接")
            self._try_reconnect_interface(asset_type)
            if self._interface_disconnected(interface):
                health["connected"] = False
                health["logged_in"] = False

        from datetime import datetime
        health["last_health_check"] = datetime.now().isoformat()
        health["is_simulated"] = getattr(interface,'is_simulated',None)
        health["is_real_broker"] = getattr(interface,'is_real_broker',None)
        health["bound_account_id"] = getattr(interface,'bound_account_id',None)
        _act=getattr(interface,'_last_activity_at',None)
        health["last_activity_at"]=_act.isoformat() if hasattr(_act,'isoformat') else _act
        if health.get("connected") is True:
            if not _has_conn_field and _explicit_paper:
                health["connection_state"] = "paper_no_connection_field"
            elif health.get("connection_state") in (None, "unknown", "disconnected"):
                health["connection_state"] = "connected"
            health["connected_unknown"] = False
        elif not _has_conn_field and _explicit_paper:
            health["connection_state"] = "paper_no_connection_field"
            health["connected_unknown"] = False
        return __import__('copy').deepcopy(health)
    
    def _try_reconnect_interface(self, asset_type: AssetType):
        """
        尝试重新连接交易接口
        
        Args:
            asset_type: 资产类型
        """
        health = self._interface_health[asset_type]
        interface = self._trading_interfaces.get(asset_type)
        
        if not interface:
            logger.error(f"无法重新连接：{asset_type.value} 接口对象不存在")
            return
        
        # 重连开始先清旧健康态:失败不得残留假健康放行
        health["connected"] = False; health["logged_in"] = False
        try:
            logger.info(f"尝试重新连接 {asset_type.value} 交易接口...")
            health["retry_count"] += 1
            if interface.connect() is True:
                health["connected"] = True
                if interface.login() is True:
                    health["logged_in"] = True
                    health["consecutive_failures"] = 0
                    health["circuit_breaker"] = False
                    health["last_error"] = None
                    logger.info(f"{asset_type.value} 接口重新连接成功")
                else:
                    health["logged_in"] = False
                    health["last_error"] = "重新登录失败"
                    health["consecutive_failures"] += 1
                    logger.warning(f"{asset_type.value} 接口重新登录失败")
            else:
                health["connected"] = False; health["logged_in"] = False
                health["last_error"] = "重新连接失败"
                logger.error(f"{asset_type.value} 接口重新连接失败")
                health["consecutive_failures"] += 1
                
                # 如果连续失败次数过多，触发熔断
                if health["consecutive_failures"] >= self._max_retry_count:
                    health["circuit_breaker"] = True
                    logger.error(f"{asset_type.value} 接口连续失败 {self._max_retry_count} 次，触发熔断")
                    self._publish_safe('trading_interface_circuit_breaker',
                        asset_type=asset_type.value,
                        consecutive_failures=health["consecutive_failures"]
                    )
                    
        except Exception as e:
            logger.error(f"重新连接 {asset_type.value} 接口异常: {e}")
            health["connected"] = False; health["logged_in"] = False
            health["last_error"] = str(e)
            health["consecutive_failures"] += 1
    def _get_trading_interface(self, asset_type: AssetType) -> TradingInterface:
        """根据资产类型获取对应的交易接口（带健康检查和故障转移）"""
        # 先检查健康状态
        health = self.check_interface_health(asset_type)
        
        # 如果主接口不可用，尝试故障转移
        if not health.get("connected") or not health.get("logged_in"):
            if health.get("circuit_breaker"):
                logger.warning(f"{asset_type.value} 接口处于熔断状态，尝试故障转移")
            
            # 尝试使用备用接口
            failover_list = self._interface_failover_map.get(asset_type, [])
            for backup_asset_type in failover_list:
                backup_health = self.check_interface_health(backup_asset_type)
                if backup_health.get("connected") and backup_health.get("logged_in"):
                    logger.info(f"使用备用接口: {backup_asset_type.value} 替代 {asset_type.value}")
                    return self._trading_interfaces.get(backup_asset_type)
            
            logger.error(f"所有接口都不可用: {asset_type.value}")
            return None
        
        return self._trading_interfaces.get(asset_type)

    def get_trading_interface(self, asset_type: AssetType) -> Optional[TradingInterface]:
        """公开: 根据资产类型获取交易接口 (薄封装, 消除跨类私有属性访问)

        R254-P1: account_manager 等外部组件经 OrderService 委托本方法获取接口,
        不再直接访问 _trading_interfaces 私有属性; 接口字段初始化已由
        _load_account_info_to_interfaces (order_executor.py:440-489) 内部负责,
        调用方无需再改写接口字段。健康检查仅记录状态 (容错, 不阻断返回)。

        Args:
            asset_type: 资产类型

        Returns:
            TradingInterface: 交易接口实例, 未注册该资产类型时返回 None
        """
        try:
            self.check_interface_health(asset_type)
        except Exception as e:
            logger.debug(f"交易接口健康检查异常(不影响获取): {asset_type}, 错误: {e}")
        return self._trading_interfaces.get(asset_type)

    def _validate_order_integrity(self, order: Order) -> Optional[str]:
        """
        验证订单对象的完整性
        Args:
            order: 订单对象
        Returns:
            Optional[str]: 如果验证失败返回错误信息，否则返回 None
        """
        try:
            # 验证必要字段
            required_fields = {
                'order_id': order.order_id,
                'strategy_id': order.strategy_id,
                'asset_type': order.asset_type,
                'stock_code': order.stock_code,
                'order_type': order.order_type,
                'order_category': order.order_category,
                'order_price': order.order_price,
                'order_quantity': order.order_quantity,
                'order_status': order.order_status,
                'create_time': order.create_time,
                'update_time': order.update_time,
                'account_id': order.account_id
            }
            for field_name, field_value in required_fields.items():
                if field_value is None:
                    return f"必要字段 {field_name} 为 None"
            # 未知 order_type/category 不得进方向判定默认买入
            if not isinstance(order.order_type, OrderType):
                return f"订单类型未知: {order.order_type!r}"
            if not isinstance(order.order_category, OrderCategory):
                return f"订单类别未知: {order.order_category!r}"
            # 验证数据类型和值
            if isinstance(order.order_price, bool) or not isinstance(order.order_price, (int, float)) or not math.isfinite(order.order_price) or order.order_price <= 0:
                return f"订单价格无效: {order.order_price}"
            if isinstance(order.order_quantity, bool) or not isinstance(order.order_quantity, int) or order.order_quantity <= 0:
                return f"订单数量无效: {order.order_quantity}"
            if order.stop_price is not None and (isinstance(order.stop_price, bool) or not isinstance(order.stop_price, (int, float)) or not math.isfinite(order.stop_price) or order.stop_price <= 0):
                return f"止损价格无效: {order.stop_price}"
            if not isinstance(order.stock_code, str) or len(order.stock_code) == 0:
                return f"股票代码无效: {order.stock_code}"
            # 验证账号ID
            if order.account_id == "default":
                logger.warning(f"订单 {order.order_id} 的 account_id 为 'default'，可能导致账号解析失败")
            # 验证策略ID
            if order.strategy_id == "default":
                logger.warning(f"订单 {order.order_id} 的 strategy_id 为 'default'，可能导致账号解析失败")
            logger.debug(f"订单完整性验证通过: {order.order_id}")
            return None
        except Exception as e:
            logger.error(f"验证订单完整性时发生异常: {e}")
            import traceback
            logger.error(f"错误堆栈:\n{traceback.format_exc()}")
            return f"验证异常: {str(e)}"
    def _resolve_account_for_order(self, order: Order) -> Optional[Account]:
        """
        解析订单使用的账号（三级优先级）
        Args:
            order: 订单对象
        Returns:
            Account: 账号对象，如果无法解析则返回 None
        """
        try:
            from core.trading.account_manager import AccountManager
            from core.trading.strategy_manager import StrategyManager
            account_manager = self.service_container.resolve(AccountManager)
            # StrategyManager 可选: 未注册时订单显式账户仍须可解析
            try:
                strategy_manager = self.service_container.resolve(StrategyManager)
            except Exception:
                strategy_manager = None
            logger.debug(f"开始解析订单账号: order_id={order.order_id}, account_id={order.account_id}, strategy_id={order.strategy_id}")
            # 优先级1：订单级别
            if order.account_id and order.account_id != "default":
                account = account_manager.get_account(order.account_id)
                if account:
                    logger.info(f"使用订单指定的账号: {account.account_id}")
                    return account
                else:
                    logger.error(f"订单显式指定账号不存在,拒绝串到策略默认账户: {order.account_id}")
                    return None
            # 优先级2：策略级别
            if order.strategy_id and order.strategy_id != "default":
                strategy = strategy_manager.get_strategy(order.strategy_id, owner_id=getattr(order, 'user_id', None)) if strategy_manager else None
                if strategy and __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(getattr(strategy, 'enabled', False)) and strategy.default_account_id:
                    account = account_manager.get_account(strategy.default_account_id)
                    if account:
                        logger.info(f"使用策略的默认账号: {account.account_id} (策略: {strategy.strategy_id})")
                        return account
                    else:
                        logger.warning(f"策略的默认账号不存在: {strategy.default_account_id} (策略: {strategy.strategy_id})")
                else:
                    logger.warning(f"策略不存在或没有默认账号: {order.strategy_id}")
            # 批次4 错账户修复: 禁止降级第一个账户下单。订单账户
            # default/不存在且策略无显式默认账户 → 拒绝, 不猜账户。
            logger.error(
                f"订单账户无法解析且禁止降级首账户: order={order.order_id} "
                f"account_id={order.account_id!r} strategy_id={order.strategy_id!r}")
            return None
        except Exception as e:
            logger.error(f"解析订单账号失败: {e}")
            logger.error(f"订单ID: {order.order_id}")
            import traceback
            logger.error(f"错误堆栈:\n{traceback.format_exc()}")
            return None

    def halt_trading(self, reason: str = "", duration_minutes=None, account_id=None) -> None:
        """风控熔断: 暂停开仓受理; 平仓走豁免通道永不拦截 (批次7)。

        duration_minutes 给定时到期自动恢复; 不给时须人工 resume_trading。
        account_id=None 才全局熔断;空字符串拒绝,不得落入全局分支。
        """
        if account_id is not None and not str(account_id).strip():
            raise ValueError("account_id为空字符串拒绝熔断:全局须显式传None")
        from datetime import timedelta
        import math as _m
        _dur = None
        if duration_minutes is not None:
            try:
                _dur = float(duration_minutes)
                if isinstance(duration_minutes, bool) or not _m.isfinite(_dur) or _dur <= 0 or _dur > 43200:
                    raise ValueError
            except (TypeError, ValueError):
                _dur = None  # 非法时长 fail-closed 无限期,不抛错中断风控链
                logger.error(f"halt时长非法按无限期熔断: {duration_minutes!r}")
        _new_until = (datetime.now() + timedelta(minutes=_dur) if _dur else None)
        if account_id is not None and str(account_id).strip():
            _acct=str(account_id).strip()
            _halts=getattr(self,'_halted_accounts',None)
            if _halts is None: _halts=self._halted_accounts={}
            _old=_halts.get(_acct, False)
            if _acct in _halts and (_old is None or (_new_until is not None and _old >= _new_until)):
                _new_until=_old
            _halts[_acct]=_new_until
            logger.critical(f"风控熔断已触发(账户{_acct}), 暂停该账户开仓 (平仓豁免): {reason}")
            return
        if getattr(self, '_halted', False):
            _old_until = getattr(self, '_halt_until', None)
            # 只延长不缩短:无限期(None)优先,较长到期优先;缩短须显式resume
            if _old_until is None or (_new_until is not None and _old_until >= _new_until):
                _new_until = _old_until
        self._halted = True
        self._halt_reason = reason
        self._halt_until = _new_until
        logger.critical(f"风控熔断已触发, 暂停开仓 (平仓豁免): {reason}"
                        + (f", {_dur}分钟后自动恢复" if _dur else ", 待人工恢复"))

    def resume_trading(self, account_id=None) -> None:
        """人工解除风控熔断, 恢复开仓受理。
        account_id=None 才解除全局;空字符串拒绝,不得误解全局熔断。"""
        if account_id is not None and not str(account_id).strip():
            raise ValueError("account_id为空字符串拒绝解除:全局须显式传None")
        if account_id is not None and str(account_id).strip():
            getattr(self,'_halted_accounts',{}).pop(str(account_id).strip(),None)
            logger.info(f"账户{account_id}风控熔断已人工解除")
            return
        if getattr(self, '_halted', False):
            self._halted = False
            self._halt_until = None
            logger.info("风控熔断已人工解除, 恢复订单受理")

    def is_halted(self, account_id=None) -> bool:
        """查询熔断状态; 到期自动恢复 (批次7, 旧版熔断无恢复路径)。
        account_id 给定时:全局熔断或该账户熔断任一生效即 True;
        不给时只查全局(单账户熔断不冒充全账户)。"""
        if account_id is not None and str(account_id).strip():
            _acct=str(account_id).strip()
            _halts=getattr(self,'_halted_accounts',{}) or {}
            if _acct in _halts:
                _until=_halts[_acct]
                if _until is not None and datetime.now() >= _until:
                    _halts.pop(_acct,None)
                else:
                    return True
        if not getattr(self, '_halted', False):
            return False
        until = getattr(self, '_halt_until', None)
        if until is not None and datetime.now() >= until:
            self._halted = False
            self._halt_until = None
            logger.info("风控熔断到期, 自动恢复开仓受理")
            return False
        return True

    def _closing_position(self, order):
        """平仓核验: 返回 (is_closing, available_qty, error)。

        sell 须有多头可用量 (available_quantity 已剔除当日买入=T+1),
        cover 须有空头可用量; 卖量>可用量不是平仓 (超卖/开空),
        不得走豁免通道。持仓数据不可用返回 error, 调用方按模式处置。
        标的用 symbol identity 匹配(SH600000=600000.SH,000001.SH!=SZ)。
        """
        from core.quant_rules import is_closing_order
        if not is_closing_order(getattr(order, 'order_type', None)):
            return False, 0, None
        side = _side_str(order)
        try:
            from core.trading.account_manager import AccountManager
            account_manager = self.service_container.try_resolve(AccountManager)
            if account_manager is None:
                account_manager = self.service_container.resolve(AccountManager)
            positions = account_manager.get_account_positions(order.account_id) or []
        except Exception as e:
            return True, 0, f"持仓数据不可用: {e}"
        want_short = side in _CLOSE_SHORT_SIDES
        from core.symbol_identity import symbols_match as _sm
        _total = 0
        _unknown_side = False
        for pos in positions:
            if not _sm(getattr(pos, 'stock_code', None),
                       getattr(order, 'stock_code', None)):
                continue
            _pat, _oat = _asset_str(pos), _asset_str(order)
            if _pat and _oat and _pat != _oat:
                continue  # 同代码不同资产类型不串用可用量
            pos_side = _position_side(pos)
            if pos_side is None:
                _unknown_side = True
                continue  # 方向未知/缺失不计可用量,不当多头豁免
            if want_short != (pos_side == 'short'):
                continue
            avail = getattr(pos, 'available_quantity', None)
            if avail is None:
                avail = (0 if getattr(self, '_trading_mode', 'paper') == 'live'
                         else getattr(pos, 'quantity', 0))
            if isinstance(avail, bool) or not isinstance(avail, (int, float)) \
                    or not math.isfinite(float(avail)) or float(avail) < 0 \
                    or float(avail) != int(float(avail)):
                return True, 0, f"可用量非法: {avail!r}"
            _total += int(avail)
        if _total <= 0 and _unknown_side:
            return True, 0, '持仓方向未知/缺失,平仓可用量未评估'
        return True, _total, None

    def _pending_closing_qty(self, order):
        """同账户/同标的/同资产/同平仓方向的活跃在途平仓余量。

        返回 (qty, error, warnings)。排除自身(order_id 相同);
        内存预留桥接检查通过到落 SUBMITTED 的窗口,与仓库在途
        按 order_id 去重不双扣。查询失败 error 非空,调用方
        fail-closed,不得假设在途为 0 双倍豁免超卖。
        """
        import time as _time
        warnings = []
        side = _side_str(order)
        want_short = side in _CLOSE_SHORT_SIDES
        account_id = getattr(order, 'account_id', None)
        self_id = str(getattr(order, 'order_id', '') or '')
        from core.symbol_identity import symbols_match as _sm

        def _same_closing(_o):
            _sd = _side_str(_o)
            if want_short != (_sd in _CLOSE_SHORT_SIDES):
                return False
            if _sd not in _CLOSE_LONG_SIDES and _sd not in _CLOSE_SHORT_SIDES:
                return False
            if not _sm(getattr(_o, 'stock_code', None),
                       getattr(order, 'stock_code', None)):
                return False
            _pat, _oat = _asset_str(_o), _asset_str(order)
            # 资产未知不能证明不同资产,保守同资产扣减防超卖
            if _pat and _oat and _pat != _oat:
                return False
            _acct = getattr(_o, 'account_id', None)
            if account_id and _acct and str(_acct) != str(account_id):
                return False
            return True

        def _remain(_o):
            _oq, _fq = getattr(_o, 'order_quantity', None), \
                getattr(_o, 'filled_quantity', 0)
            for _v in (_oq, _fq):
                if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                        or not math.isfinite(float(_v)) or float(_v) < 0 \
                        or float(_v) != int(float(_v)):
                    raise ValueError(f"在途平仓量非法: {_oq!r}/{_fq!r}")
            return max(0, int(_oq) - int(_fq))

        total = 0
        repo_ids = set()
        repo = getattr(self, 'repository', None)
        if repo is None or not account_id:
            if getattr(self, '_trading_mode', 'paper') == 'live':
                return 0, '实盘在途平仓查询不可用(仓库/账户缺失)', warnings
            warnings.append('在途平仓仓库查询不可用,paper仅内存预留核验')
        else:
            try:
                active = repo.get_active_orders(account_id) or []
                for _o in active:
                    _oid = str(getattr(_o, 'order_id', '') or '')
                    if _oid:
                        repo_ids.add(_oid)
                    if self_id and _oid == self_id:
                        continue
                    _st = str(getattr(getattr(_o, 'order_status', None),
                                      'value', getattr(_o, 'order_status', ''))).lower()
                    if _st not in ('pending', 'submitted', 'partially_filled'):
                        continue
                    if _same_closing(_o):
                        total += _remain(_o)
            except Exception as e:
                return 0, f'在途平仓查询失败: {e}', warnings
        # 内存预留(检查通过未落库窗口);与仓库同单去重
        _reg = self.__dict__.setdefault('_closing_reservations', {})
        _now = _time.time()
        for _key, _r in list(_reg.items()):
            if _now - _r['ts'] > 60:
                _reg.pop(_key, None)
                continue
            if _r.get('order_id') and _r['order_id'] in repo_ids:
                continue
            if self_id and _r.get('order_id') == self_id:
                continue
            if not self_id and _r.get('anon_key') == id(order):
                continue
            if str(_r.get('account_id') or '') != str(account_id or ''):
                continue
            if want_short != _r['want_short']:
                continue
            if not _sm(_r.get('stock_code'), getattr(order, 'stock_code', None)):
                continue
            if _r.get('asset_type') and _asset_str(order) \
                    and _r['asset_type'] != _asset_str(order):
                continue
            total += int(_r['quantity'])
        return total, None, warnings

    def _register_closing_reservation(self, order):
        import time as _time
        _reg = self.__dict__.setdefault('_closing_reservations', {})
        _now = _time.time()
        for _k in [k for k, v in _reg.items() if _now - v['ts'] > 60]:
            _reg.pop(_k, None)
        if len(_reg) >= 10000:
            _reg.pop(min(_reg, key=lambda k: _reg[k]['ts']), None)
        _oid = str(getattr(order, 'order_id', '') or '')
        _key = (str(getattr(order, 'account_id', '') or ''),
                _oid or f'anon:{id(order)}')
        _reg[_key] = {
            'order_id': _oid, 'anon_key': id(order),
            'account_id': getattr(order, 'account_id', None),
            'stock_code': getattr(order, 'stock_code', None),
            'asset_type': _asset_str(order),
            'want_short': _side_str(order) in _CLOSE_SHORT_SIDES,
            'quantity': int(order.order_quantity), 'ts': _now}

    def _closing_exempt_check(self, order, available_qty: int) -> Dict[str, Any]:
        """平仓豁免通道: 只查数量/T+1可用量/涨跌停 (批次7)。

        熔断、资金、集中度、止损/止盈触发均不得拦截平仓——
        旧版四重拦截把亏损持仓锁死在仓内。可用量须先扣同账户/
        同标的/同资产/同方向活跃在途平仓余量,两笔各卖满仓
        不得双双豁免超卖;在途查询失败 fail-closed。
        """
        warnings = []
        if isinstance(order.order_quantity, bool) or not isinstance(order.order_quantity, int) or order.order_quantity <= 0:
            return {'passed': False, 'reason': f"订单数量无效: {order.order_quantity}",
                    'warnings': warnings, 'error_code': 'INVALID_QUANTITY'}
        if isinstance(order.order_price, bool) or not isinstance(order.order_price, (int, float)) or not math.isfinite(order.order_price) or order.order_price <= 0:
            return {'passed': False, 'reason': f"订单价格无效: {order.order_price}",
                    'warnings': warnings, 'error_code': 'INVALID_PRICE'}
        if isinstance(available_qty, bool) or not isinstance(available_qty, (int, float)) \
                or not math.isfinite(float(available_qty)) or float(available_qty) < 0:
            return {'passed': False, 'reason': f"可用持仓非法: {available_qty!r}",
                    'warnings': warnings, 'error_code': 'POSITION_UNVERIFIED'}
        _pending, _perr, _pwarn = self._pending_closing_qty(order)
        warnings.extend(_pwarn)
        if _perr:
            return {'passed': False,
                    'reason': f'{_perr},拒绝平仓豁免防超卖',
                    'warnings': warnings, 'error_code': 'CLOSING_PENDING_UNKNOWN'}
        _effective_avail = int(available_qty) - _pending
        if order.order_quantity > _effective_avail:
            return {'passed': False,
                    'reason': (f"平仓量{order.order_quantity}超过可用持仓{_effective_avail}"
                               f"(可用{int(available_qty)}-在途平仓{_pending},含T+1当日买入不可卖), 拒绝超卖"),
                    'warnings': warnings, 'error_code': 'CLOSING_QTY_EXCEEDS_AVAILABLE'}
        meta = getattr(order, 'metadata', None) or {}
        prev_close = meta.get('prev_close') if isinstance(meta, dict) else None
        if prev_close:
            from core.quant_rules import tradeability
            side = _side_str(order)
            t = tradeability(order.stock_code, order.order_price,
                             prev_close=float(prev_close),
                             is_st=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(meta.get('is_st', False)))
            # 跌停卖不出/涨停买不回是市场状态, 如实拒绝并标注, 不冒充已平仓
            if side in _CLOSE_LONG_SIDES and not t.can_sell and t.reason == 'limit_down':
                return {'passed': False, 'reason': '跌停无法卖出平仓',
                        'warnings': warnings, 'error_code': 'LIMIT_DOWN'}
            if side in _CLOSE_SHORT_SIDES and not t.can_buy and t.reason == 'limit_up':
                return {'passed': False, 'reason': '涨停无法买入平空',
                        'warnings': warnings, 'error_code': 'LIMIT_UP'}
        else:
            warnings.append("prev_close缺失, 未查涨跌停")
        self._register_closing_reservation(order)
        return {'passed': True, 'reason': '平仓豁免通道', 'warnings': warnings,
                'closing_exempt': True, 'pending_closing_qty': _pending}

    def emergency_liquidate(self, reason: str = "", account_id: str = None) -> Dict[str, Any]:
        """紧急平仓: 为全部可用持仓生成平仓单并提交 (批次7)。

        旧版只撤单+熔断不卖, 持仓原样锁死。现: 多头生成 SELL、
        空头生成 COVER, 量=available_quantity (T+1可用), 价=现价;
        现价缺失的持仓如实跳过登记, 不编造价格。平仓单走豁免通道,
        熔断状态下仍可提交。
        """
        import uuid
        result = {'orders': [], 'submitted': 0, 'skipped': [], 'failed': 0,
                  'pending_reconcile': 0, 'accounts': 0, 'positions': 0,
                  'degraded': False}
        try:
            from core.trading.account_manager import AccountManager
            account_manager = self.service_container.try_resolve(AccountManager)
            if account_manager is None:
                account_manager = self.service_container.resolve(AccountManager)
            accounts = ([account_manager.get_account(account_id)] if account_id
                        else account_manager.get_all_accounts())
            _accts = [a for a in accounts if a]
            result['accounts'] = len(_accts)
            if not _accts:
                result['error'] = 'no_accounts_found'
            for account in _accts:
                positions = account_manager.get_account_positions(account.account_id) or []
                result['positions'] += len(positions)
                for pos in positions:
                  try:
                      if _position_side(pos) is None:
                          result['degraded'] = True
                          result['skipped'].append(
                              {'stock_code': getattr(pos, 'stock_code', None),
                               'reason': '持仓方向未知/缺失,紧急平仓跳过未评估(degraded)'})
                          continue
                      _avail = getattr(pos, 'available_quantity', None)
                      if _avail is None and getattr(self, '_trading_mode', 'paper') == 'live':
                          result['skipped'].append(
                              {'stock_code': pos.stock_code, 'reason': '可用量未知(live不假设全可卖)'})
                          continue
                      avail = int(_avail if _avail is not None
                                  else getattr(pos, 'quantity', 0) or 0)
                      # 扣在途平仓余量防重复紧急平仓双倍卖单
                      try:
                          _side0 = _position_side(pos)
                          _want_short = _side0 == 'short'
                          from core.symbol_identity import symbols_match as _sm_e
                          _repo_e = getattr(self, 'repository', None)
                          if _repo_e is None and getattr(self, '_trading_mode', 'paper') == 'live':
                              raise RuntimeError('订单仓库不可用(live不假设在途为0)')
                          for _o in (_repo_e.get_active_orders(account.account_id)
                                     if _repo_e is not None else []) or []:
                              if not _sm_e(getattr(_o, 'stock_code', None), pos.stock_code):
                                  continue
                              _pat, _oat = _asset_str(pos), _asset_str(_o)
                              if _pat and _oat and _pat != _oat:
                                  continue
                              _st_e = str(getattr(getattr(_o, 'order_status', None),
                                                  'value', getattr(_o, 'order_status', ''))).lower()
                              if _st_e not in ('pending', 'submitted', 'partially_filled'):
                                  continue
                              _os = _side_str(_o)
                              if _want_short == (_os in _CLOSE_SHORT_SIDES) and \
                                      (_os in _CLOSE_LONG_SIDES or _os in _CLOSE_SHORT_SIDES):
                                  _oq, _fq = _o.order_quantity, getattr(_o, 'filled_quantity', 0)
                                  if any(isinstance(_v, bool) or not isinstance(_v, (int, float))
                                         or not math.isfinite(float(_v)) or float(_v) < 0
                                         for _v in (_oq, _fq)):
                                      raise ValueError('在途平仓量非法')
                                  avail -= max(0, int(_oq) - int(_fq))
                      except Exception as _ie:
                          result['skipped'].append(
                              {'stock_code': pos.stock_code,
                               'reason': f'在途平仓查询失败不假设为0: {_ie}'})
                          continue
                      price = float(getattr(pos, 'current_price', 0) or 0)
                      if not math.isfinite(price):
                          result['skipped'].append({'stock_code': pos.stock_code, 'reason': '现价非有限, 不编造平仓价'})
                          continue
                      if avail <= 0:
                          result['skipped'].append(
                              {'stock_code': pos.stock_code, 'reason': '可用量为0(T+1或已冻结)'})
                          continue
                      if price <= 0:
                          result['skipped'].append(
                              {'stock_code': pos.stock_code, 'reason': '现价缺失, 不编造平仓价'})
                          continue
                      side = _position_side(pos)  # 上方已校验非None
                      order = Order(
                          order_id=f"EMERG-{uuid.uuid4().hex[:12]}",
                          strategy_id='emergency_liquidation',
                          asset_type=getattr(pos, 'asset_type', None) or AssetType.STOCK_A,
                          stock_code=pos.stock_code,
                          order_type=OrderType.COVER if side == 'short' else OrderType.SELL,
                          order_category=OrderCategory.LIMIT,
                          order_price=price, order_quantity=avail,
                          order_status=OrderStatus.PENDING,
                          create_time=datetime.now(), update_time=datetime.now(),
                          account_id=account.account_id,
                          contract_multiplier=int(_position_multiplier(pos) or 1),
                          margin_ratio=float((getattr(pos, 'metadata', None) or {}).get(
                              'margin_ratio', getattr(pos, 'margin_ratio', 0)) or 0)
                          if isinstance((getattr(pos, 'metadata', None) or {}).get(
                              'margin_ratio', getattr(pos, 'margin_ratio', 0)), (int, float))
                          and not isinstance((getattr(pos, 'metadata', None) or {}).get(
                              'margin_ratio', getattr(pos, 'margin_ratio', 0)), bool) else 0.0,
                          metadata={'emergency_liquidation': True, 'reason': reason})
                      # 迭代101 P0: 紧急平仓单此前从未落盘, submit的报单前
                      # SUBMITTED落盘闸对不存在订单UPDATE零行必拒, 紧急平仓
                      # 实际一笔都发不出去。先save_order并查返回值。
                      _saved = False
                      try:
                          _saved = self.repository.save_order(order) is True
                      except Exception as _se:
                          logger.critical(f"紧急平仓单落盘异常 {order.order_id}: {_se}")
                      if not _saved:
                          result['skipped'].append(
                              {'stock_code': pos.stock_code,
                               'reason': '紧急平仓单落盘失败, 拒绝报单防重复/孤儿单'})
                          result['failed'] += 1
                          continue
                      exec_result = self.submit_order(order)
                      result['orders'].append(
                          {'order_id': order.order_id, 'stock_code': pos.stock_code,
                           'quantity': avail, 'price': price,
                           'status': str(getattr(getattr(exec_result, 'status', None),
                                                 'value', getattr(exec_result, 'status', '')))})
                      _es = str(getattr(getattr(exec_result, 'status', None),
                                        'value', getattr(exec_result, 'status', ''))).lower()
                      if _es in ('success', 'simulated'):
                          result['submitted'] += 1
                      elif _es in ('failed', 'rejected', 'error'):
                          result.setdefault('failed', 0)
                          result['failed'] += 1
                      else:
                          result.setdefault('pending_reconcile', 0)
                          result['pending_reconcile'] += 1
                  except Exception as _pe:
                      result['skipped'].append({'stock_code': getattr(pos,'stock_code',None), 'reason': f'单持仓异常隔离不中断其余平仓: {_pe}'})
                      continue
            logger.critical(f"紧急平仓已生成{result['submitted']}笔平仓单, "
                            f"跳过{len(result['skipped'])}笔: {reason}")
        except Exception as e:
            logger.critical(f"紧急平仓生成失败: {e}")
            result['error'] = str(e)
        return result

    def _pre_trade_risk_check(self, order: Order) -> Dict[str, Any]:
        """
        交易前风控预检查（P0-2修复）
        
        在订单提交前进行风控检查，确保符合风控规则
        
        Args:
            order: 订单对象
            
        Returns:
            Dict[str, Any]: 包含 'passed' 和 'reason' 的检查结果
        """
        try:
            _is_live = getattr(self, '_trading_mode', 'paper') == 'live'
            # 批次7 平仓豁免通道: 熔断/资金/集中度/止损触发四重拦截
            # 曾全拦卖出, 把亏损持仓锁死。卖量<=可用持仓的平仓只查
            # 数量/T+1/涨跌停, 其余风控一律不拦。
            _closing, _avail, _closing_err = self._closing_position(order)
            if _closing and _closing_err is None:
                return self._closing_exempt_check(order, _avail)
            if _closing_err is not None and _is_live:
                return {'passed': False,
                        'reason': f'实盘平仓持仓核验失败, 拒绝报单: {_closing_err}',
                        'warnings': [], 'error_code': 'POSITION_UNVERIFIED'}
            # 熔断只拦开仓 (含超卖/开空), 即使风控开关关闭也不放行开仓
            if self.is_halted(getattr(order,'account_id',None)):
                return {'passed': False, 'reason': '风控熔断中, 已暂停开仓受理(平仓豁免)', 'warnings': [], 'error_code': 'RISK_HALTED'}

            # R258-P0: 风控开关 (trading_service.set_mode 经 set_trading_mode 联动下发)。
            # 关闭时快速放行, 不执行任何风控检查 (backtest 显式关闭用, 默认开启)
            if not getattr(self, '_risk_control_enabled', True):
                # 批次4: live 禁止关风控放行 (set_trading_mode 本已强制开启,
                # 此处防属性被绕过后 fail-open)
                if _is_live:
                    return {'passed': False, 'reason': '实盘模式风控被禁用, 拒绝报单',
                            'warnings': [], 'error_code': 'RISK_CONTROL_DISABLED_LIVE'}
                return {'passed': True, 'reason': '风控已禁用 (enable_risk_control=False)', 'warnings': []}

            result = {'passed': True, 'reason': '', 'warnings': []}
            
            try:
                from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
                # R252-F1: 使用 try_resolve 而非 resolve —— EnhancedRiskMonitor 未注册时
                # resolve 会抛 ValueError 导致所有订单被风控误拒, try_resolve 失败返回 None 跳过增强风控
                risk_monitor = self.service_container.try_resolve(EnhancedRiskMonitor)
                # 批次4: live 风控不可用 = 拒绝 (paper 仍降级基础检查)
                if _is_live and not (risk_monitor and hasattr(risk_monitor, 'check_order_risk')):
                    return {'passed': False, 'reason': '实盘增强风控不可用, 拒绝报单',
                            'warnings': [], 'error_code': 'RISK_MONITOR_UNAVAILABLE'}

                if risk_monitor and hasattr(risk_monitor, 'check_order_risk'):
                    # R268-F1: 同步账户实时持仓 → 集中度检查数据源。
                    # 不打通则 _current_positions 恒空 → 集中度限制永不执行。
                    # 迭代101: 同步+检查同一把锁, 防两账户并发串扰集中度
                    _risk_lock = self.__dict__.setdefault('_risk_sync_lock', __import__('threading').RLock())
                    _risk_lock.acquire()
                    try:
                        _sync_ok = self._sync_positions_to_risk_monitor(risk_monitor, order.account_id)
                        _risk_result_holder = [None]
                        if _sync_ok or not _is_live:
                            # 监控器按价*量算敞口:乘数单传量缩放副本,
                            # 名义敞口含乘数且不改原单量(副本乘数置1防双乘)
                            _mult_r = _order_multiplier(order)
                            if _mult_r is None:
                                raise ValueError('合约乘数非法,拒绝风控评估')
                            _risk_order = order
                            if _mult_r != 1.0:
                                import copy as _copy_r
                                _risk_order = _copy_r.copy(order)
                                _risk_order.order_quantity = int(order.order_quantity * _mult_r)
                                _risk_order.contract_multiplier = 1
                            _risk_result_holder[0] = risk_monitor.check_order_risk(_risk_order)
                            # iter169: 检查通过即在同一把锁内登记在途敞口预留,
                            # 防并发单在落SUBMITTED前窗口双双通过集中度(TOCTOU)
                            _side_r = str(getattr(order.order_type, 'value', order.order_type)).lower()
                            if (_side_r in ('buy', 'short', 'open_long', 'open_short')
                                    and isinstance(_risk_result_holder[0], dict)
                                    and __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(_risk_result_holder[0].get('passed'))):
                                import time as _time_r
                                _reg = self.__dict__.setdefault('_exposure_reservations', {})
                                _v = float(order.order_price) * int(order.order_quantity) * _mult_r
                                _reg[str(order.order_id)] = (str(order.account_id), order.stock_code,
                                    -_v if _side_r in ('short', 'open_short') else _v, _time_r.time())  # canon判负(iter190)
                                if len(_reg) > 10000:
                                    _now_r = _time_r.time()
                                    for _k in [k for k, v in _reg.items() if _now_r - v[3] > 180]:
                                        _reg.pop(_k, None)
                    finally:
                        _risk_lock.release()
                    if not _sync_ok and _is_live:
                        return {'passed': False, 'reason': '实盘持仓同步风控失败, 拒绝报单',
                                'warnings': [], 'error_code': 'POSITION_SYNC_FAILED'}
                    risk_result = _risk_result_holder[0] if _risk_result_holder[0] is not None else risk_monitor.check_order_risk(_risk_order if '_risk_order' in locals() else order)
                    _warns = risk_result.get('warnings') if isinstance(risk_result.get('warnings'),list) else []
                    result['warnings'].extend(_warns)
                    if _is_live and any('stale_snapshot' in str(w) for w in _warns):
                        return {'passed': False, 'reason': '实盘持仓快照陈旧, 拒绝开仓',
                                'warnings': result['warnings'],
                                'error_code': 'STALE_SNAPSHOT'}
                    if _is_live and any('concentration_unknown' in str(w) for w in _warns):
                        return {'passed': False, 'reason': '实盘集中度分母未知, 拒绝开仓',
                                'warnings': result['warnings'],
                                'error_code': 'CONCENTRATION_UNKNOWN'}
                    if not __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(risk_result.get('passed')):
                        result['passed'] = False
                        result['reason'] = risk_result.get('reason', '风控检查未通过')
                        logger.warning(f"风控检查拒绝订单: {order.order_id}, 原因: {result['reason']}")
                        return result
                        
            except ImportError:
                if _is_live:
                    return {'passed': False, 'reason': '实盘增强风控不可用, 拒绝报单',
                            'warnings': [], 'error_code': 'RISK_MONITOR_UNAVAILABLE'}
                logger.debug("EnhancedRiskMonitor不可用，跳过高级风控检查")
            except Exception as e:
                # 批次4: live 风控异常拒绝; paper 降级基础检查 (R252-F1)
                if _is_live:
                    logger.critical(f"实盘高级风控异常, 拒绝报单: {order.order_id}, 错误: {e}")
                    return {'passed': False, 'reason': f'实盘风控检查异常, 拒绝报单: {e}',
                            'warnings': [], 'error_code': 'RISK_CHECK_FAILED'}
                logger.warning(f"高级风控检查异常，降级跳过（不阻断交易）: {order.order_id}, 错误: {e}")
            
            try:
                from core.trading.account_manager import AccountManager
                account_manager = self.service_container.resolve(AccountManager)
                
                # 批次4 错账户: default/不存在账户禁止跳过资金检查后
                # 降级首账户; 策略显式默认账户在 _resolve 阶段处理,
                # 但风控必须针对最终账户 —— 此处订单账户无效即拒绝,
                # 调用方须先把显式账户写入订单。
                if not order.account_id or order.account_id == "default":
                    return {'passed': False,
                            'reason': '订单账户未指定(default), 禁止猜账户报单',
                            'warnings': [], 'error_code': 'ACCOUNT_NOT_SPECIFIED'}
                account = account_manager.get_account(order.account_id)
                if not account:
                    return {'passed': False,
                            'reason': f'订单账户不存在: {order.account_id}',
                            'warnings': [], 'error_code': 'ACCOUNT_NOT_FOUND'}
                if True:
                        _mult_f = _order_multiplier(order)
                        if _mult_f is None or _funds_model(order) == 'invalid':
                            return {'passed': False,
                                    'reason': '合约乘数/保证金率非法,拒绝报单',
                                    'warnings': [], 'error_code': 'INVALID_MULTIPLIER'}
                        # 资金预检按资金模型:衍生品开仓只需保证金,
                        # 现金买入全额名义额(含乘数);平仓已豁免
                        order_value = self._required_cash_estimate(order)
                        
                        # R268-F4: 修复资金检查 fail-open —— 原 `and account.available_cash` 使
                        # 可用资金为 0/None 时跳过校验 (0 资金也可下单)。0 → 拒绝, None → 告警。
                        # R273-F1: 原 hasattr(account, 'available_cash') 恒 False (真实 Account
                        # dataclass 仅有 available_balance, account_models.py:72) → 校验整体跳过。
                        # 现双字段兼容: 属性存在 → 直接用 (None = 资金未知 → 告警);
                        # 属性不存在 → 回退 available_balance (真实 Account 路径)。
                        available_funds = getattr(account, 'available_balance', None)
                        if available_funds is None:
                            available_funds = getattr(account, 'available_cash', None)
                        import math as _m
                        if available_funds is not None and (isinstance(available_funds,bool) or not isinstance(available_funds,(int,float)) or not _m.isfinite(available_funds)):
                            available_funds = None
                        if available_funds is None:
                            if _is_live:
                                return {'passed': False,
                                        'reason': '实盘账户可用资金未知, 拒绝报单',
                                        'warnings': [], 'error_code': 'FUNDS_UNKNOWN'}
                            result['warnings'].append("账户可用资金未知，无法校验资金充足性")
                        elif order_value > available_funds:
                            result['passed'] = False
                            result['reason'] = f"资金不足: 需要{order_value:.2f}, 可用{available_funds:.2f}"
                            return result
                        
                        if hasattr(account, 'position_limit') and account.position_limit:
                            # R268-F4: get_positions_by_account 在 AccountManager 中不存在
                            # (account_manager.py:604 实际方法为 get_account_positions) →
                            # AttributeError 被下方 :821 捕获 → 误拒所有设置了 position_limit 的账户。
                            positions = account_manager.get_account_positions(account.account_id)
                            if len(positions) >= account.position_limit:
                                result['warnings'].append(f"持仓数量接近限制: {len(positions)}/{account.position_limit}")
                                
            except Exception as e:
                logger.critical(f"账户风控检查异常，订单被拒绝: {order.order_id}, 错误: {e}")
                return {'passed': False, 'reason': f'账户风控检查异常，订单被拒绝: {str(e)}', 'warnings': [], 'error_code': 'RISK_CHECK_FAILED'}
            
            if isinstance(order.order_quantity, bool) or not isinstance(order.order_quantity, int) or order.order_quantity <= 0:
                result['passed'] = False
                result['reason'] = f"订单数量无效: {order.order_quantity}"
                return result
            if isinstance(order.order_price, bool) or not isinstance(order.order_price, (int, float)) or not math.isfinite(order.order_price) or order.order_price <= 0:
                result['passed'] = False
                result['reason'] = f"订单价格无效: {order.order_price}"
                return result
            # 集成核心风控模块 - 止损/止盈检查 (P0-4修复 + R269-D3 止损空转 + R270 止盈融入)
            try:
                from core.risk_control import RiskControlStrategy
                risk_ctrl = RiskControlStrategy()
                entry_price = self._get_avg_entry_price(order.account_id, order.stock_code, asset_type=getattr(order, 'asset_type', None))
                if getattr(self._tls(), 'entry_lookup_failed', False):
                    # 取数失败 != 无持仓: 实盘止损门不得静默消失
                    if _is_live:
                        return {'passed': False, 'reason': '实盘持仓入场价未知, 拒绝开仓',
                                'warnings': [], 'error_code': 'POSITION_UNKNOWN'}
                    result['warnings'].append('持仓入场价未知, 止损止盈检查未评估(paper)')
                if entry_price is not None and entry_price > 0:
                    position = self._get_position(order.account_id, order.stock_code, asset_type=getattr(order, 'asset_type', None))
                    if getattr(self._tls(), 'position_lookup_failed', False) and _is_live:
                        return {'passed': False, 'reason': '实盘持仓数量未知, 拒绝开仓',
                                'warnings': [], 'error_code': 'POSITION_UNKNOWN'}
                    # R269-D3: 修复止损检查空转 —— 原 stop_loss_levels 唯一填充点
                    # calculate_stop_loss (risk_control.py:135) 全库零调用 → 恒空 →
                    # check_stop_loss_trigger (risk_control.py:163-165) 恒放行。
                    # 此处先填充动态止损价 (PositionRiskMonitor 自适应优先, 降级保守值)。
                    if position != 0:
                        self._fill_stop_loss_level(risk_ctrl, order, entry_price, position, result['warnings'])
                    triggered, reason = risk_ctrl.check_stop_loss_trigger(
                        asset=order.stock_code,
                        position=position,
                        entry_price=entry_price,
                        current_price=order.order_price,
                        current_time=order.create_time, account_id=order.account_id
                    )
                    if triggered:
                        result['passed'] = False
                        result['reason'] = f"风控止损触发: {reason}"
                        return result
                    # R270: 止盈检查 (对称于止损, 激活 AdaptiveTakeProfit 生产消费)
                    if position != 0:
                        self._fill_take_profit_level(risk_ctrl, order, entry_price, position, result['warnings'])
                    tp_triggered, tp_reason = risk_ctrl.check_take_profit_trigger(
                        asset=order.stock_code,
                        position=position,
                        entry_price=entry_price,
                        current_price=order.order_price,
                        current_time=order.create_time, account_id=order.account_id
                    )
                    if tp_triggered:
                        result['passed'] = False
                        result['reason'] = f"风控止盈触发: {tp_reason}"
                        return result
            except ImportError:
                if _is_live:
                    return {'passed': False, 'reason': '实盘止损风控不可用, 拒绝开仓',
                            'warnings': [], 'error_code': 'RISK_MONITOR_UNAVAILABLE'}
                logger.debug("RiskControlStrategy不可用，跳过止损/止盈风控检查")
            except Exception as e:
                if _is_live:
                    return {'passed': False, 'reason': f'实盘止损风控异常, 拒绝开仓: {e}',
                            'warnings': [], 'error_code': 'RISK_CHECK_FAILED'}
                logger.warning(f"风控止损/止盈检查异常(paper降级): {e}")
            from core.quant_rules import risk_limits as _rl
            max_order_value = _rl('live')['max_single_order_value']
            _mult_cap = _order_multiplier(order)
            if _mult_cap is None:
                return {'passed': False, 'reason': '合约乘数非法,拒绝报单',
                        'warnings': result['warnings'],
                        'error_code': 'INVALID_MULTIPLIER'}
            order_value = order.order_price * order.order_quantity * _mult_cap
            if order_value > max_order_value:
                # 单笔上限硬拒(此前只警告,paper无硬上限);平仓已在函数头豁免
                return {'passed': False,
                        'reason': f'单笔订单金额超上限: {order_value:.2f} > {max_order_value:.2f}',
                        'warnings': result['warnings'],
                        'error_code': 'MAX_SINGLE_ORDER_VALUE'}
            
            if result['warnings']:
                logger.info(f"订单风控检查通过但有警告: {order.order_id}, 警告: {result['warnings']}")
            else:
                logger.debug(f"订单风控检查通过: {order.order_id}")
            
            return result
            
        except Exception as e:
            logger.critical(f"交易前风控检查异常，订单被拒绝: {order.order_id}, 错误: {e}")
            return {'passed': False, 'reason': f'风控检查异常，订单被拒绝: {str(e)}', 'warnings': [], 'error_code': 'RISK_CHECK_FAILED'}
    def _fill_stop_loss_level(self, risk_ctrl, order, entry_price: float, position: float, warnings=None) -> None:
        """R269-D3: 为 check_stop_loss_trigger 填充动态止损价 (修复止损空转)。

        优先使用 PositionRiskMonitor (AdaptiveStopLoss 五路融合, 需 K 线行情,
        数据不可用时降级固定比例); 组件不可用时降级 RiskControlStrategy 保守计算。
        仅填充不阻断 —— 填充失败由 check_stop_loss_trigger 固定比例兜底。
        """
        try:
            stop_price = None
            try:
                from core.trading.position_risk_monitor import PositionRiskMonitor
                monitor = None
                try:
                    if self.service_container is not None:
                        monitor = self.service_container.try_resolve(PositionRiskMonitor)
                except Exception:
                    monitor = None
                if monitor is None:
                    monitor = PositionRiskMonitor(self.service_container)
                # iter169: level 必须锚定 entry 派生, 不能用申报价派生再与申报价比较(恒不触发)
                stop_price = monitor.get_dynamic_stop_price(
                    stock_code=order.stock_code,
                    current_price=float(entry_price),
                    position=position,
                    position_info={'entry_price': entry_price},
                )
                if warnings is not None and getattr(monitor,'last_degraded',None):
                    warnings.append(f"动态止损降级({monitor.last_degraded}), 组件={getattr(monitor,'last_components',[])}")
            except Exception as e:
                logger.debug(f"自适应止损不可用, 降级 RiskControlStrategy: {e}")
            if stop_price is None or stop_price <= 0:
                # 降级: 保守默认波动率 (calculate_stop_loss risk_metrics 有缺省兜底)
                stop_price = risk_ctrl.calculate_stop_loss(
                    asset=order.stock_code,
                    price=entry_price,
                    position=position,
                    risk_metrics={}, account_id=order.account_id
                )
            if stop_price and stop_price > 0:
                # 不得比固定比例兜底(5%)更松, 否则填充反而顶掉兜底
                _fb = entry_price * (0.95 if position > 0 else 1.05)
                stop_price = max(float(stop_price), _fb) if position > 0 else min(float(stop_price), _fb)
                if not risk_ctrl.set_stop_loss_level(order.stock_code, position, entry_price, float(stop_price), account_id=order.account_id):
                    logger.warning(f"止损水平设置被拒(将由固定比例兜底): {order.stock_code} level={stop_price} entry={entry_price}")
                    if warnings is not None:
                        warnings.append('动态止损水平被拒, 已降级固定比例兜底')
        except Exception as e:
            logger.warning(f"填充止损水平失败(将由 check_stop_loss_trigger 兜底): {e}")

    def _fill_take_profit_level(self, risk_ctrl, order, entry_price: float, position: float, warnings=None) -> None:
        """R270: 为 check_take_profit_trigger 填充动态止盈价 (激活 AdaptiveTakeProfit 能力)。

        优先使用 PositionRiskMonitor.get_dynamic_take_profit (需 K 线行情,
        数据不可用时降级固定比例); 组件不可用时降级 RiskControlStrategy 保守计算。
        仅填充不阻断 —— 填充失败由 check_take_profit_trigger 固定比例兜底。
        """
        try:
            tp_price = None
            try:
                from core.trading.position_risk_monitor import PositionRiskMonitor
                monitor = None
                try:
                    if self.service_container is not None:
                        monitor = self.service_container.try_resolve(PositionRiskMonitor)
                except Exception:
                    monitor = None
                if monitor is None:
                    monitor = PositionRiskMonitor(self.service_container)
                tp_price = monitor.get_dynamic_take_profit(
                    stock_code=order.stock_code,
                    current_price=float(entry_price),
                    position=position,
                    position_info={'entry_price': entry_price},
                )
                if warnings is not None and getattr(monitor,'last_degraded',None):
                    warnings.append(f"动态止盈降级({monitor.last_degraded}), 组件={getattr(monitor,'last_components',[])}")
            except Exception as e:
                logger.debug(f"自适应止盈不可用, 降级 RiskControlStrategy: {e}")
            if tp_price is None or tp_price <= 0:
                # 降级: 保守默认波动率 (calculate_take_profit risk_metrics 有缺省兜底)
                tp_price = risk_ctrl.calculate_take_profit(
                    asset=order.stock_code,
                    price=entry_price,
                    position=position,
                    risk_metrics={}, account_id=order.account_id
                )
            if tp_price and tp_price > 0:
                _fb = entry_price * (1.05 if position > 0 else 0.95)
                tp_price = min(float(tp_price), _fb) if position > 0 else max(float(tp_price), _fb)
                if not risk_ctrl.set_take_profit_level(order.stock_code, position, entry_price, float(tp_price), account_id=order.account_id):
                    logger.warning(f"止盈水平设置被拒(将由固定比例兜底): {order.stock_code} level={tp_price} entry={entry_price}")
                    if warnings is not None:
                        warnings.append('动态止盈水平被拒, 已降级固定比例兜底')
        except Exception as e:
            logger.warning(f"填充止盈水平失败(将由 check_take_profit_trigger 兜底): {e}")

    def _pending_exposures(self, account_id):
        """L10 在途委托未成交余量敞口: 只计SUBMITTED/PARTIALLY的
        买入/开空余量, pending卖单不抵扣(可撤可失败不保守)。"""
        try:
            out = []
            for o in self.repository.get_active_orders(account_id) or []:
                st = str(getattr(o.order_status, 'value', o.order_status)).lower()
                if st not in ('submitted', 'partially_filled'):
                    continue
                side = str(getattr(o.order_type, 'value', o.order_type)).lower()
                if side in ('sell', 'cover', 'close', 'close_long',
                            'close_short', 'reduce'):
                    continue
                if side not in ('buy', 'open', 'open_long', 'long',
                                'short', 'open_short'):
                    # 未知方向在途不得默认多头计入(iter190)
                    raise ValueError(f"在途委托方向未知: {o.stock_code} {side!r}")
                remain = int(o.order_quantity or 0) - int(o.filled_quantity or 0)
                if remain <= 0:
                    continue
                import math as _math_pe
                if (isinstance(o.order_price, bool)
                        or not isinstance(o.order_price, (int, float))
                        or not _math_pe.isfinite(float(o.order_price))
                        or float(o.order_price) <= 0):
                    # 在途余量价格未知/负价=敞口未知或负敞口抵扣集中度
                    raise ValueError(f"在途委托价格未知或非正: {o.stock_code}")
                _mult_pe = _order_multiplier(o)
                if _mult_pe is None:
                    raise ValueError(f"在途委托合约乘数非法: {o.stock_code}")
                v = remain * float(o.order_price) * _mult_pe
                out.append({'stock_code': o.stock_code,
                            'value': -v if side in ('short', 'open_short') else v})  # canon判负(iter190)
            # iter169: 合并风控通过未落SUBMITTED的在途预留(180s过期, 与已落单去重)
            import time as _time_pe
            _reg = self.__dict__.get('_exposure_reservations') or {}
            _active_ids = {str(getattr(o, 'order_id', '')) for o in (self.repository.get_active_orders(account_id) or [])}
            for _oid, (_acct, _code, _val, _ts) in list(_reg.items()):
                if _time_pe.time() - _ts > 180:
                    _reg.pop(_oid, None); continue
                if _acct == str(account_id) and _oid not in _active_ids:
                    out.append({'stock_code': _code, 'value': _val})
            return out
        except Exception as e:
            # 异常返回空=在途敞口清零, 集中度低估假放行; 上抛由同步层判失败
            logger.warning(f"在途敞口计算失败: {e}")
            raise

    def _sync_positions_to_risk_monitor(self, risk_monitor, account_id: str) -> bool:
        """同步持仓+总资产+现金到风控监控器 (集中度分母含现金, 批次7)。

        返回是否同步成功; live 同步失败由调用方拒绝开仓 (旧版静默
        降级跳过, 集中度数据源恒空=限制永不执行)。
        """
        try:
            if not account_id or not hasattr(risk_monitor, 'update_portfolio_positions'):
                return False
            from core.trading.account_manager import AccountManager
            account_manager = self.service_container.try_resolve(AccountManager)
            if not account_manager:
                return False
            positions = account_manager.get_account_positions(account_id)
            if positions is None:
                return False  # 持仓未知不冒充空仓同步成功
            account = account_manager.get_account(account_id)
            if account is None:
                return False  # 未知账户不报同步成功
            import math as _math
            def _f(v):
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not _math.isfinite(v) or v < 0:
                    raise ValueError(f'账户资金非法: {v!r}')
                return float(v)
            for _p in positions:
                if _position_side(_p) is None:
                    return False  # 方向未知不以long同步风控,敞口未评估
                _f(getattr(_p, 'current_price', None))
                if not _p.current_price:
                    return False  # 现价未知不以成本价冒充同步
                if _position_multiplier(_p) is None:
                    return False  # 乘数非法敞口未知,同步失败不按1缩小
            total_assets = _f(getattr(account, 'total_assets', None))
            cash = _f(getattr(account, 'available_balance', None))
            from datetime import datetime as _dt
            def _age(_obj):
                _ut = getattr(_obj, 'update_time', None) or getattr(_obj, 'updated_at', None)
                if not isinstance(_ut, _dt):
                    return None
                try:
                    return (_dt.now(_ut.tzinfo) - _ut).total_seconds()
                except Exception:
                    return None
            _acct_age = _age(account)
            if _acct_age is None or _acct_age < -300 or _acct_age > 4 * 86400:
                return False  # 账户快照陈旧/未来/无时间:live由调用方拒绝开仓
            risk_monitor.update_portfolio_positions([
                {
                    'stock_code': p.stock_code,
                    # 量缩放含乘数:监控器价*量=名义敞口
                    'quantity': p.quantity * _position_multiplier(p),
                    'contract_multiplier': _position_multiplier(p),
                    'price': p.current_price,
                    'price_stale': (_age(p) is None or _age(p) < -300 or _age(p) > 900),
                    'fallback_price': (p.open_price or getattr(p, 'cost_price', None)),
                    'side': _position_side(p),
                }
                for p in positions
            ], total_assets=total_assets, cash=cash, account_id=account_id,
                pending_orders=self._pending_exposures(account_id))
            return True
        except Exception as e:
            logger.warning(f"同步持仓到风控监控器失败: {e}")
            return False

    def _wire_interface_callbacks(self, interface):
        """券商回调直达落账(迭代118 P0): 此前接口无 event_bus 且
        order_status_changed 无记账订阅者,成交只改接口内副本,DB 永不更新。"""
        if interface is None:
            return interface
        try:
            if getattr(interface, 'event_bus', None) is None:
                interface.event_bus = getattr(self, 'event_bus', None) or getattr(self, '_event_bus', None)
        except Exception:
            pass
        _iface_ref = interface
        _gen_ref = getattr(interface, '_session_generation', None)
        def _still_bound():
            nonlocal _gen_ref
            _bound = (getattr(self, 'trading_interface', None) is _iface_ref or
                      any(i is _iface_ref for i in
                          getattr(self, '_account_interface_cache', {}).values()))
            if not _bound:
                return False
            if getattr(_iface_ref, '_session_generation', None) != _gen_ref:
                # 重连后世代递增但接口仍是当前绑定且已连接:新会话回调合法,
                # 更新世代;断开态迟到回调仍拒绝
                _sb = __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool
                if _sb(getattr(_iface_ref, '_connected', None)) is not True or \
                        _sb(getattr(_iface_ref, '_logged_in', None)) is not True:
                    return False
                _gen_ref = getattr(_iface_ref, '_session_generation', None)
            return True
        def _fill(order_id, price, qty, trade_id, exchange_id):
            if not _still_bound():
                logger.warning(f"旧接口/旧会话成交回调拒绝落账待对账: {order_id}")
                return False
            _fid = f"broker:{exchange_id or order_id}:{trade_id}" if trade_id else None
            return self.handle_order_fill(order_id, price, qty, fill_id=_fid)
        def _status(order_id, status, exchange_id, filled_qty):
            if not _still_bound():
                return False
            return self._on_broker_order_status(order_id, status, exchange_id, filled_qty)
        def _cumulative(order_id, cum_qty, avg_price, exchange_id):
            if not _still_bound():
                return False
            return self._on_broker_cumulative_fill(
                order_id, cum_qty, avg_price, exchange_id)
        try:
            interface.fill_callback = _fill
            interface.status_callback = _status
            interface.cumulative_callback = _cumulative
        except Exception as e:
            logger.warning(f"接口回调接线失败: {e}")
            return None
        if (getattr(interface, 'fill_callback', None) is not _fill
                or getattr(interface, 'status_callback', None) is not _status
                or getattr(interface, 'cumulative_callback', None) is not _cumulative):
            logger.error("接口回调接线回读不一致,拒绝缓存使用(成交将永不落账)")
            return None
        return interface

    def _on_broker_cumulative_fill(self, order_id, cum_quantity,
                                   avg_price=None, exchange_order_id=None) -> bool:
        """券商累计成交量单源记账(miniQMT订单回调与轮询查单共用
        fill_id=query:{exchange}:{cum} 去重键, 防回调增量与轮询累计双计)。
        返回True=已对平(无增量或已记账); False=未对平待对账。"""
        try:
            order = self.repository.get_order(order_id, use_cache=False,
                                              raise_on_error=True)
            if order is None:
                logger.warning(f"累计成交回调订单不存在待对账: {order_id}")
                return False
            if isinstance(cum_quantity, bool):
                return False
            _cum = int(cum_quantity)
            if float(cum_quantity) != _cum:
                return False
            _prev = int(order.filled_quantity or 0)
            _delta = _cum - _prev
            if _cum < 0 or _cum > order.order_quantity or _delta < 0:
                logger.warning(f"累计成交量异常/倒退不记账待对账: {order_id} cum={cum_quantity!r}")
                order.metadata = dict(order.metadata or {})
                order.metadata['reconciliation_required'] = True
                self._persist_order(order)
                return False
            if _delta == 0:
                return True
            _prev_v = float(order.filled_price or 0) * _prev
            _inc = None
            if (isinstance(avg_price, (int, float))
                    and not isinstance(avg_price, bool)
                    and avg_price == avg_price
                    and abs(avg_price) != float('inf') and float(avg_price) > 0):
                _inc = (float(avg_price) * _cum - _prev_v) / _delta
            if not _inc or _inc <= 0:
                order.metadata = dict(order.metadata or {})
                order.metadata['reconcile_pending'] = {
                    'cum_filled': _cum, 'avg_price': avg_price}
                order.metadata['reconciliation_required'] = True
                self._persist_order(order)
                logger.warning(f"累计成交量{_cum}但均价不可用待对账: {order_id}")
                return False
            _booked = self.handle_order_fill(
                order_id, _inc, _delta,
                fill_id=f"query:{exchange_order_id or order_id}:{_cum}")
            order = self.repository.get_order(order_id) or order
            return bool(_booked or int(order.filled_quantity or 0) >= _cum)
        except Exception as e:
            logger.error(f"累计成交记账异常待对账: {order_id} {e}")
            return False

    def _on_broker_order_status(self, order_id, status, exchange_order_id=None,
                                filled_quantity=None) -> bool:
        """券商状态回调落盘: 终态迁移+解冻,非法迁移标对账不复活。"""
        try:
            order = self.repository.get_order(order_id, use_cache=False,
                                              raise_on_error=True)
            if order is None:
                logger.warning(f"券商状态回调订单不存在待对账: {order_id}")
                return False
            new_status = OrderStatus(str(status).lower())
            # 迭代123: 同状态也须核累计量,不得直接报对平漏记成交
            if order.order_status in (OrderStatus.FILLED, OrderStatus.CANCELLED,
                                      OrderStatus.REJECTED, OrderStatus.EXPIRED,
                                      OrderStatus.FAILED):
                logger.warning(f"终态订单券商迟到回调不复活: {order_id}")
                return False
            # 迭代121: 状态回调携带累计成交量与本地不一致时先对账,
            # 不得按陈旧本地量终态迁移/解冻(超解冻/漏记成交)
            if filled_quantity is not None:
                _fq_ok = (isinstance(filled_quantity, (int, float))
                          and not isinstance(filled_quantity, bool)
                          and float(filled_quantity) == int(filled_quantity)
                          and 0 <= int(filled_quantity) <= order.order_quantity)
                if not _fq_ok or int(filled_quantity) != int(order.filled_quantity or 0):
                    order.metadata = dict(order.metadata or {})
                    order.metadata['reconciliation_required'] = True
                    order.metadata['reconcile_pending'] = {
                        'cum_filled': filled_quantity,
                        'broker_status': new_status.value}
                    self._persist_order(order)
                    logger.warning(f"券商状态回调累计量未对平待对账: {order_id} broker={filled_quantity!r} local={order.filled_quantity}")
                    return False
            if new_status == OrderStatus.FILLED and int(order.filled_quantity or 0) < order.order_quantity:
                order.metadata = dict(order.metadata or {})
                order.metadata['reconciliation_required'] = True
                self._persist_order(order)
                logger.warning(f"券商报filled但本地量不足待对账: {order_id}")
                return False
            if order.order_status == new_status:
                return True
            if not order.can_transition_to(new_status):
                order.metadata = dict(order.metadata or {})
                order.metadata['reconciliation_required'] = True
                self._persist_order(order)
                logger.warning(f"券商状态非法迁移拦截待对账: {order_id} {order.order_status.value}->{new_status.value}")
                return False
            order.order_status = new_status
            order.update_time = datetime.now()
            if exchange_order_id:
                order.metadata = dict(order.metadata or {})
                order.metadata['exchange_order_id'] = str(exchange_order_id)
            if not self._persist_order(order):
                return False
            if new_status in (OrderStatus.CANCELLED, OrderStatus.REJECTED,
                              OrderStatus.EXPIRED, OrderStatus.FAILED):
                if not self._unfreeze_order_funds(order):
                    return False
                self._persist_order(order)
            return True
        except Exception as e:
            logger.error(f"券商状态回调落账异常待对账: {order_id} {e}")
            return False

    def _get_trading_interface_for_account(self, account: Account) -> Optional[TradingInterface]:
        # 迭代101: per-account锁防并发首单双建双登录缓存互相覆盖
        _locks = self.__dict__.setdefault('_interface_create_locks', {})
        _lk = _locks.setdefault(account.account_id, __import__('threading').RLock())
        with _lk:
            return self._get_trading_interface_for_account_locked(account)

    def _get_trading_interface_for_account_locked(self, account: Account) -> Optional[TradingInterface]:
        """
        根据账号获取交易接口（带缓存）
        Args:
            account: 账号对象
        Returns:
            TradingInterface: 交易接口，如果无法获取则返回 None
        """
        try:
            # 检查缓存(命中须复查连接态,已断开接口不得复用下单)
            if account.account_id in self._account_interface_cache:
                cached = self._account_interface_cache[account.account_id]
                _fp = self._account_interface_fingerprint(account)
                _cfp = getattr(cached, '_account_fingerprint', None)
                _atype = str(getattr(getattr(account,'trading_interface_type',None),'value',getattr(account,'trading_interface_type',''))).lower()
                if _cfp is None and _atype not in ('mock','paper','simulated',''):
                    logger.error(f"注入接口无指纹拒绝真实账户复用: {account.account_id}")
                    self.clear_trading_interface(account.account_id); return None
                if _cfp not in (None, _fp):
                    logger.warning(f"账户 {account.account_id} 接口配置已变更,注销旧连接")
                    self.clear_trading_interface(account.account_id)
                    return None
                _bound = getattr(cached, 'bound_account_id', None)
                if _bound and _bound != account.account_id:
                    logger.error(f"缓存接口绑定账户不匹配拒绝复用: {_bound}!={account.account_id}")
                    return None
                if self._interface_disconnected(cached):
                    logger.warning(f"账户 {account.account_id} 缓存交易接口已断开,注销")
                    self.clear_trading_interface(account.account_id)
                    return None
                return self._wire_interface_callbacks(cached)
            # 创建交易接口
            trading_interface = self._create_trading_interface_for_account(account)
            if trading_interface:
                trading_interface._account_fingerprint = self._account_interface_fingerprint(account)
                trading_interface.bound_account_id = account.account_id
                if self._wire_interface_callbacks(trading_interface) is None:
                    return None
                # 缓存交易接口
                self._account_interface_cache[account.account_id] = trading_interface
                logger.info(f"为账号 {account.account_id} 创建并缓存交易接口")
            return trading_interface
        except Exception as e:
            logger.error(f"获取账号 {account.account_id} 的交易接口失败: {e}")
            return None
    def _create_trading_interface_for_account(self, account: Account) -> Optional[TradingInterface]:
        """
        为账号创建交易接口
        Args:
            account: 账号对象
        Returns:
            TradingInterface: 交易接口，如果无法创建则返回 None
        """
        try:
            # 延迟导入交易接口类（避免模块导入链加载 C 扩展 SDK；导入失败由外层 except 兜底返回 None）
            from core.trading.interfaces.xtp_trading_interface import XTPTradingInterface
            from core.trading.interfaces.xtp_pro_trading_interface import XTPProTradingInterface
            from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface

            trading_interface_type = account.trading_interface_type

            if trading_interface_type == TradingInterfaceType.MOCK:
                logger.warning(f"账号 {account.account_id} 配置为模拟交易接口(MOCK)，已弃用模拟接口，下单功能不可用")
                return None

            elif trading_interface_type == TradingInterfaceType.XTP:
                interface = XTPTradingInterface()
                interface.account_id = account.xtp_account_id
                interface.password = account.xtp_password
                interface.server_address = account.xtp_server_address

            elif trading_interface_type == TradingInterfaceType.XTP_PRO:
                interface = XTPProTradingInterface()
                interface.account_id = account.xtp_account_id
                interface.password = account.xtp_password
                interface.server_address = account.xtp_server_address
                interface.client_id = getattr(account,'xtp_client_id',0) or 1
                interface.software_key = getattr(account,'xtp_software_key','')
                _td = getattr(account,'xtp_td_ip',''); _tdp = getattr(account,'xtp_td_port',0)
                _md = getattr(account,'xtp_md_ip',''); _mdp = getattr(account,'xtp_md_port',0)
                interface.trade_server = f"{_td}:{_tdp}" if _td and _tdp else account.xtp_server_address
                interface.quote_server = f"{_md}:{_mdp}" if _md and _mdp else None

            elif trading_interface_type == TradingInterfaceType.CTP:
                _sim = _ctp_simulation_identity(account)
                if _sim is None:
                    logger.error(f"账号 {account.account_id} CTP模拟身份未知拒绝连接(须显式ctp_use_simulation或SimNow broker/front核实)")
                    return None
                interface = CTPTradingInterface()
                interface.use_simulation = _sim
                interface.broker_id = account.ctp_broker_id
                interface.investor_id = account.ctp_investor_id
                interface.password = account.ctp_password
                interface.trade_front = account.ctp_trade_front
                interface.quote_front = account.ctp_quote_front
                interface.app_id = account.ctp_app_id
                interface.auth_code = account.ctp_auth_code
                interface.product_info = account.ctp_product_info

            elif trading_interface_type == TradingInterfaceType.MINIQMT:
                from core.trading.interfaces.miniqmt_trading_interface import MiniQMTConfig, MiniQMTTradingInterface
                config = MiniQMTConfig()
                config.account_id = account.miniqmt_account_id if hasattr(account, 'miniqmt_account_id') else account.account_id
                config.password = account.miniqmt_password if hasattr(account, 'miniqmt_password') else ""
                config.ip = getattr(account, 'miniqmt_ip', '') or ''
                config.port = int(getattr(account, 'miniqmt_port', 0) or 0)
                config.userdata_path = getattr(account, 'miniqmt_userdata_path', '') or ''
                if not str(config.userdata_path).strip():
                    logger.warning(f"账号 {account.account_id} miniQMT userdata_path未配置,拒绝连接(ip/port非官方参数)")
                    return None
                config.session_id = int(getattr(account, 'miniqmt_session_id', 0) or 0)
                interface = MiniQMTTradingInterface(config)

            else:
                logger.warning(f"未知的交易接口类型: {trading_interface_type.value}，无法创建交易接口")
                return None

            # 初始化交易接口:连接/登录失败不返回不缓存,首单不拿未登录接口报单
            try:
                from core.bool_parsing import receipt_ok as _rok_acct
                if not _rok_acct(interface.connect()):
                    logger.warning(f"账号 {account.account_id} 的交易接口连接失败")
                    return None
                logger.info(f"账号 {account.account_id} 的交易接口连接成功")
                if not _rok_acct(interface.login()):
                    logger.warning(f"账号 {account.account_id} 的交易接口登录失败")
                    return None
                logger.info(f"账号 {account.account_id} 的交易接口登录成功")
            except Exception as e:
                logger.error(f"账号 {account.account_id} 的交易接口初始化失败: {e}")
                return None

            return interface

        except Exception as e:
            logger.error(f"为账号 {account.account_id} 创建交易接口失败: {e}")
            return None

    # ---------- 批次4: 接口身份 / 结果归一 / 状态映射 ----------
    @staticmethod
    def _interface_identity(trading_interface) -> str:
        """显式身份契约判读 (is True 才认, MagicMock 属性不算数):
        'simulated' / 'real' / 'unknown'。不再靠类名猜真实接口。"""
        if trading_interface is None:
            return 'unknown'
        if (getattr(trading_interface, 'is_simulated', False) is True
                or getattr(trading_interface, '_is_mock_interface', False) is True
                or getattr(trading_interface, '_simulation_mode', False) is True):
            return 'simulated'
        if getattr(trading_interface, 'is_real_broker', False) is True:
            return 'real'
        return 'unknown'

    def _mode_gate_error(self, trading_interface) -> Optional[str]:
        """模式闸门 fail-closed: live 只放真实券商; 非 live 只放显式模拟;
        未知身份一律拒绝。返回 None=放行, 否则拒绝原因。"""
        identity = self._interface_identity(trading_interface)
        mode = getattr(self, '_trading_mode', 'paper')
        if mode == 'live':
            if identity != 'real':
                return (f"实盘模式拒绝{identity}接口报单"
                        f"({type(trading_interface).__name__}), 仅真实券商接口可报单")
            return None
        if identity == 'real':
            return "非实盘模式禁止真实接口下单（需显式切换实盘模式）"
        if identity == 'unknown':
            return (f"接口身份未知({type(trading_interface).__name__}), "
                    "未声明 is_simulated/is_real_broker, fail-closed 拒绝")
        return None

    @staticmethod
    def _normalize_submit_result(order, result, identity: str) -> ExecutionResult:
        """报单结果归一: 模拟→SIMULATED+SIM-标记; SUCCESS 无真实单号→
        UNKNOWN; 模拟接口回 SUCCESS 一律降 SIMULATED。"""
        if result is None:
            return ExecutionResult(
                order_id=order.order_id, status=ExecutionStatus.UNKNOWN,
                message="接口无返回, 结果未知, 禁止重复报单",
                error_code="NO_RESULT", details={"operation": "submit"})
        details = dict(getattr(result, 'details', None) or {})
        details['operation'] = 'submit'  # 回执自带operation不得绕无单号降级闸
        _rid = getattr(result, 'order_id', None)
        if _rid and str(_rid) != str(order.order_id):
            # 回执串单:他单单号/状态不得应用到本单,按UNKNOWN待对账
            details.update({'reconciliation_required': True,
                            'receipt_order_id_mismatch': str(_rid)})
            return ExecutionResult(
                order_id=order.order_id, status=ExecutionStatus.UNKNOWN,
                message=f"报单回执order_id不匹配({_rid}!={order.order_id}),待对账",
                error_code="RECEIPT_ORDER_ID_MISMATCH", details=details)
        from core.bool_parsing import strict_bool as _sb170
        simulated = (identity == 'simulated'
                     or _sb170(getattr(result, 'simulated', False))
                     or _sb170(details.get('simulated')))
        status = result.status
        if not isinstance(status, ExecutionStatus):
            try:
                status = ExecutionStatus(str(status).strip().lower())
            except Exception:
                status = ExecutionStatus.UNKNOWN
        exchange_id = getattr(result, 'exchange_order_id', None)
        from core.trading.trading_types import is_valid_exchange_order_id
        if not is_valid_exchange_order_id(exchange_id):
            exchange_id = None
        if simulated:
            details['simulated'] = True
            if status == ExecutionStatus.SUCCESS:
                status = ExecutionStatus.SIMULATED
            if exchange_id and not str(exchange_id).startswith('SIM-'):
                exchange_id = f"SIM-{exchange_id}"
        elif status == ExecutionStatus.SUCCESS and not exchange_id:
            status = ExecutionStatus.UNKNOWN
        return ExecutionResult(
            order_id=result.order_id or order.order_id, status=status,
            message=result.message or "",
            exchange_order_id=exchange_id,
            error_code=(getattr(result, 'error_code', None)
                        or ("NO_EXCHANGE_ORDER_ID"
                            if status == ExecutionStatus.UNKNOWN else None)),
            details=details, simulated=simulated)

    def _apply_submit_result(self, order, account, result) -> None:
        """结果→订单状态映射: PENDING/TIMEOUT/UNKNOWN 保持 SUBMITTED
        (结果未定, 禁止标 REJECTED 后重报); REJECTED/FAILED 才终态。"""
        _term = (OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED,
                 OrderStatus.EXPIRED, OrderStatus.FAILED)
        if order.order_status in _term:
            # 回调已置终态:回执不得覆盖复活,只登记对账
            order.metadata = dict(order.metadata or {})
            order.metadata['reconciliation_required'] = True
            order.metadata['submit_receipt_after_terminal'] = str(
                getattr(result.status, 'value', result.status))
            if result.exchange_order_id and not order.metadata.get('exchange_order_id'):
                order.metadata['exchange_order_id'] = result.exchange_order_id
            return
        order.update_time = datetime.now()
        order.metadata = dict(order.metadata or {})
        if result.exchange_order_id:
            order.metadata['exchange_order_id'] = result.exchange_order_id
        order.metadata['account_id'] = account.account_id
        order.metadata['simulated'] = __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(getattr(result, 'simulated', False))
        # execution_boundary 生产接线: 回执分类落盘, UI 按此渲染不冒充
        try:
            from core.execution_boundary import receipt_for_result
            receipt = receipt_for_result(order, result)
            order.metadata['execution_boundary'] = receipt.status.value
            order.metadata['execution_label'] = receipt.user_label
        except Exception as e:
            logger.warning(f"execution_boundary 回执分类失败: {e}")
            order.metadata['execution_boundary'] = 'not_submitted'
        if result.status in (ExecutionStatus.SUCCESS, ExecutionStatus.SIMULATED,
                             ExecutionStatus.PENDING, ExecutionStatus.TIMEOUT,
                             ExecutionStatus.UNKNOWN):
            if order.order_status != OrderStatus.PARTIALLY_FILLED:
                order.order_status = OrderStatus.SUBMITTED  # 部分成交回调已到,回执不降级
            order.execute_time = datetime.now()
            if result.status in (ExecutionStatus.PENDING, ExecutionStatus.TIMEOUT,
                                 ExecutionStatus.UNKNOWN):
                order.error_message = result.message
                order.error_code = result.error_code
                # UNKNOWN/PENDING/TIMEOUT 落待对账标记(迭代118):
                # 此前只在 result.details,重启后无从识别待对账单
                order.metadata['reconciliation_required'] = True
                order.metadata['submit_result_unknown'] = result.status.value
        elif result.status == ExecutionStatus.REJECTED:
            order.order_status = OrderStatus.REJECTED
            order.error_message = result.message
            order.error_code = result.error_code
        else:  # FAILED
            order.order_status = OrderStatus.FAILED
            order.error_message = result.message
            order.error_code = result.error_code


    @staticmethod
    def _remember_bounded(seen, keys, cap=50000):
        """去重集有界(迭代102): OrderedDict LRU淘汰最旧,兼容旧set。"""
        for _k in keys:
            if isinstance(seen, dict):
                seen[_k] = None
                seen.move_to_end(_k)
                while len(seen) > cap:
                    seen.popitem(last=False)
            else:
                seen.add(_k)
                while len(seen) > cap:
                    seen.pop()

    def _submit_gate(self, order) -> Optional[ExecutionResult]:
        """状态机+幂等闸门: 仅 PENDING 可报; 同 order/client 键重复拒绝。"""
        if order.order_status != OrderStatus.PENDING:
            return ExecutionResult(
                order_id=order.order_id, status=ExecutionStatus.FAILED,
                message=(f"订单状态 {order.order_status.value} 不可重复报单"
                         "（幂等闸门）"),
                error_code="DUPLICATE_SUBMIT",
                details={"operation": "submit",
                         "existing_status": order.order_status.value})
        keys = {f"order:{order.order_id}"}
        _md_gate = getattr(order, 'metadata', None)
        _raw_client = (getattr(order, 'client_order_id', None)
                       or (_md_gate.get('client_order_id')
                           if isinstance(_md_gate, dict) else None))
        # 空白变体规范后占键,防 'abc'/' abc ' 双报;非法类型不占键
        # (完整性校验/建单层已拒绝,此处不把 int 等转 str 冒充幂等键)
        client_id = _raw_client.strip() \
            if isinstance(_raw_client, str) and _raw_client.strip() else None
        if client_id:
            keys.add(f"client:{order.account_id}:{client_id}")
        import threading as _th
        lock = getattr(self, '_submitted_keys_lock', None)
        if lock is None:
            lock = self._submitted_keys_lock = _th.Lock()
        with lock:  # check-add原子,防并发双报
            seen = getattr(self, '_submitted_keys', None)
            if seen is None:
                from collections import OrderedDict as _OD2; seen = self._submitted_keys = _OD2()
            if keys & seen:
                return ExecutionResult(
                    order_id=order.order_id, status=ExecutionStatus.FAILED,
                    message="重复报单被幂等闸门拒绝（client_order_id/order_id 已报）",
                    error_code="DUPLICATE_SUBMIT",
                    details={"operation": "submit"})
            self._remember_bounded(seen, keys)
            order.metadata['_submit_keys'] = sorted(keys)
        return None

    def _release_submit_keys(self, order) -> None:
        """报单前失败(未发出)释放占键,合法重试不被误杀;已发出/未知不释放。"""
        keys = (order.metadata or {}).pop('_submit_keys', None)
        if not keys:
            return
        lock = getattr(self, '_submitted_keys_lock', None)
        seen = getattr(self, '_submitted_keys', set())
        def _drop():
            for _k in keys:
                if isinstance(seen, dict):
                    seen.pop(_k, None)
                else:
                    seen.discard(_k)
        if lock is not None:
            with lock:
                _drop()
        else:
            _drop()

    def submit_order(self, order: Order) -> ExecutionResult:
        """提交订单 (批次4 fail-closed: 账户/风控/接口身份/结果归一)"""
        if getattr(self, '_disposed', False) or getattr(self,'_disposing',False):
            return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED,
                                   message='执行器已dispose拒绝复活下单', error_code='DISPOSED')
        _dispatched = False
        try:
            logger.info(f"开始提交订单: {order.order_id} ({order.asset_type.value})")

            validation_error = self._validate_order_integrity(order)
            if validation_error:
                logger.error(f"订单完整性验证失败: {order.order_id} - {validation_error}")
                return ExecutionResult(
                    order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message=f"订单完整性验证失败: {validation_error}",
                    error_code="ORDER_VALIDATION_FAILED"
                )

            # 状态机+幂等闸门 (SUBMITTED 等状态禁止再 submit)
            gate = self._submit_gate(order)
            if gate is not None:
                logger.warning(f"幂等闸门拒绝: {order.order_id} - {gate.message}")
                return gate

            # 先解析显式账户 (订单账户或策略显式默认账户, 禁止首账户降级),
            # 写回订单后风控针对最终账户检查
            account = self._resolve_account_for_order(order)
            if not account:
                self._release_submit_keys(order)
                return ExecutionResult(
                    order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message="无法解析订单使用的账号（禁止降级首账户）",
                    error_code="ACCOUNT_NOT_FOUND"
                )
            order.account_id = account.account_id
            # 迭代122: 账户状态闸覆盖全部方向(sell/short此前绕过freeze间接闸)
            _ast = str(getattr(getattr(account, 'status', None), 'value',
                               getattr(account, 'status', ''))).lower()
            _side0 = str(getattr(order.order_type, 'value', order.order_type)).lower()
            _closing = _side0 in ('sell', 'close_long', 'cover', 'close_short', 'close')
            if _ast in ('closed', 'inactive') or (_ast == 'frozen' and not _closing) or (_ast not in ('active', 'frozen')):
                self._release_submit_keys(order)
                return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED,
                    message=f"账户状态{_ast or 'unknown'}拒绝报单", error_code="ACCOUNT_NOT_ACTIVE")

            risk_check_result = self._pre_trade_risk_check(order)
            if not risk_check_result['passed']:
                logger.warning(f"交易前风控检查未通过: {order.order_id} - {risk_check_result['reason']}")
                self._release_submit_keys(order)
                return ExecutionResult(
                    order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message=f"风控检查未通过: {risk_check_result['reason']}",
                    error_code=risk_check_result.get('error_code', 'RISK_CHECK_FAILED')
                )

            # L9 资金冻结预留: 买入开仓报单前原子冻结 价*量+预估费用,
            # 防批量/并发重复通过同一可用资金。冻结失败即拒绝。
            reserve_error = self._reserve_order_funds(order, account)
            if reserve_error:
                self._release_submit_keys(order)
                return ExecutionResult(
                    order_id=order.order_id, status=ExecutionStatus.FAILED,
                    message=reserve_error, error_code="FUNDS_RESERVE_FAILED")
            trading_interface = self._get_trading_interface_for_account(account)
            if not trading_interface:
                self._release_reserved_funds(order)
                self._release_submit_keys(order)
                logger.error(f"无法获取账号 {account.account_id} 的交易接口")
                return ExecutionResult(
                    order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message=f"无法获取账号 {account.account_id} 的交易接口",
                    error_code="INTERFACE_NOT_FOUND"
                )

            gate_error = self._mode_gate_error(trading_interface)
            if gate_error:
                self._release_reserved_funds(order)
                self._release_submit_keys(order)
                logger.error(f"订单 {order.order_id} 被模式闸门拦截: {gate_error}")
                order.order_status = OrderStatus.REJECTED
                order.error_message = gate_error
                order.update_time = datetime.now()
                _persist_ok = self._persist_order(order)
                return ExecutionResult(
                    order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message=gate_error,
                    error_code="MODE_BLOCKED",
                    details=None if _persist_ok else {
                        "degraded": True, "persist_pending": True,
                        "reconciliation_required": True}
                )

            health = self._interface_health.get(order.asset_type)
            if health:
                health["total_requests"] = health.get("total_requests", 0) + 1
            # per-account 熔断隔离(迭代118): 开仓单熔断期 fail-closed,
            # 平仓/撤单豁免;此前熔断只计数照常报单且跨账户污染
            _ah = self.__dict__.setdefault('_account_health', {}).setdefault(
                account.account_id, {'consecutive_failures': 0, 'circuit_breaker': False})
            if _ah.get('circuit_breaker') and str(getattr(order.order_type, 'value', order.order_type)).lower() in ('buy', 'short', 'open_long', 'open_short'):
                self._release_reserved_funds(order)
                self._release_submit_keys(order)
                return ExecutionResult(
                    order_id=order.order_id, status=ExecutionStatus.FAILED,
                    message="账户接口熔断中拒绝开仓报单", error_code="CIRCUIT_BREAKER")

            # 报单前落 SUBMITTED: 落盘失败拒绝报单(迭代71 P0: 此前不查返回值,
            # DB故障时库中仍PENDING,重启/重试可重复报单)
            order.order_status = OrderStatus.SUBMITTED
            order.update_time = datetime.now()
            _claim = getattr(self.repository, 'claim_order_submitted', None)
            _claimed_raw = _claim(order) if callable(_claim) else self._persist_order(order)
            from core.bool_parsing import receipt_ok as _rok_claim
            _claimed = _rok_claim(_claimed_raw, none_ok=False)
            if not _claimed:
                order.metadata = {**(order.metadata or {}),
                                  'reconciliation_required': True,
                                  'persist_pending': True}
                order.order_status = OrderStatus.PENDING
                self._release_reserved_funds(order)
                self._release_submit_keys(order)
                return ExecutionResult(
                    order_id=order.order_id, status=ExecutionStatus.FAILED,
                    message="报单前状态落盘失败,拒绝报单防重复下单",
                    error_code="PERSIST_FAILED",
                    details={"degraded": True, "reconciliation_required": True})

            identity = self._interface_identity(trading_interface)
            _dispatched = True  # 此后异常一律UNKNOWN待对账,禁止重报
            try:
                raw_result = trading_interface.submit_order(order)
            except Exception as e:
                # 已发出与否未知: UNKNOWN, 保持 SUBMITTED, 禁止重报
                logger.error(f"接口报单异常, 结果未知: {order.order_id} - {e}")
                raw_result = ExecutionResult(
                    order_id=order.order_id, status=ExecutionStatus.UNKNOWN,
                    message=f"报单异常结果未知: {e}",
                    error_code="SUBMIT_EXCEPTION",
                    details={"operation": "submit"})
            result = self._normalize_submit_result(order, raw_result, identity)
            self._apply_submit_result(order, account, result)
            if not self._persist_order(order):
                result.details = {**(result.details or {}), 'degraded': True,
                                  'persist_pending': True,
                                  'reconciliation_required': True}
                result.message = (result.message + "（报单后落盘失败,待对账,禁止重报）").strip()

            if result.status in (ExecutionStatus.SUCCESS, ExecutionStatus.SIMULATED):
                _ah['consecutive_failures'] = 0; _ah['circuit_breaker'] = False
                if health:
                    health["consecutive_failures"] = 0
                logger.info(
                    f"订单报单结果: {order.order_id} status={result.status.value} "
                    f"simulated={result.simulated} -> {result.exchange_order_id}, "
                    f"账号: {account.account_id}")
                # order.executed 只在真实成交记账时发布, 报单受理不冒充成交
                self._publish_safe('order_submitted_success',
                    order_id=order.order_id,
                    exchange_order_id=result.exchange_order_id,
                    asset_type=order.asset_type.value,
                    account_id=account.account_id,
                    simulated=result.simulated,
                )
            else:
                if health and result.status in (ExecutionStatus.FAILED,
                                                ExecutionStatus.REJECTED):
                    health["failed_requests"] = health.get("failed_requests", 0) + 1
                    health["consecutive_failures"] = health.get("consecutive_failures", 0) + 1
                    health["last_error"] = result.message
                    _ah['consecutive_failures'] = _ah.get('consecutive_failures', 0) + 1
                    if _ah['consecutive_failures'] >= self._max_retry_count:
                        _ah['circuit_breaker'] = True
                    if health["consecutive_failures"] >= self._max_retry_count:
                        health["circuit_breaker"] = True
                        logger.error(f"{order.asset_type.value} 接口连续失败 {health['consecutive_failures']} 次，触发熔断")
                        self._publish_safe('trading_interface_circuit_breaker',
                            asset_type=order.asset_type.value,
                            consecutive_failures=health["consecutive_failures"]
                        )
                logger.error(f"订单报单未成功: {order.order_id} status={result.status.value} - {result.message}, 账号: {account.account_id}")
                self._publish_safe('order_submitted_failed',
                    order_id=order.order_id,
                    error=result.message,
                    asset_type=order.asset_type.value,
                    account_id=account.account_id
                )
                if result.status in (ExecutionStatus.FAILED, ExecutionStatus.REJECTED):
                    _rel_ok = self._release_reserved_funds(order)
                    if not self._persist_order(order) or not _rel_ok:
                        result.details = {**(result.details or {}),
                                          'degraded': True, 'persist_pending': True,
                                          'reconciliation_required': True}
            return result

        except Exception as e:
            logger.error(f"提交订单异常: {e}")
            if _dispatched:
                return ExecutionResult(
                    order_id=order.order_id, status=ExecutionStatus.UNKNOWN,
                    message=f"报单后置处理异常结果未知待对账,禁止重报: {e}",
                    error_code="SUBMIT_UNKNOWN",
                    details={'operation': 'submit', 'reconciliation_required': True})
            # 未发出异常释放幂等占键与冻结,合法重试不被永久误杀
            try: self._release_reserved_funds(order)
            except Exception: pass
            try: self._release_submit_keys(order)
            except Exception: pass
            return ExecutionResult(
                order_id=order.order_id,
                status=ExecutionStatus.FAILED,
                message=f"提交订单异常: {str(e)}",
                error_code="EXECUTION_ERROR"
            )

    def submit_orders_batch(self, orders: List[Order]) -> List[ExecutionResult]:
        """批量提交订单 (逐单走单笔 fail-closed 全链, 不预置 SUBMITTED)"""
        try:
            logger.info(f"开始批量提交订单: {len(orders)} 个订单")
            if not orders:
                return []
            results = []
            for _o in orders:
                try:
                    results.append(self.submit_order(_o))
                except Exception as _be:  # 已得结果保留,异常单UNKNOWN不整批翻FAILED
                    results.append(ExecutionResult(
                        order_id=_o.order_id, status=ExecutionStatus.UNKNOWN,
                        message=f"批量报单异常结果未知待对账: {_be}",
                        error_code="SUBMIT_UNKNOWN",
                        details={'operation': 'submit', 'reconciliation_required': True}))
            success_orders = [r for r in results if r.status in
                              (ExecutionStatus.SUCCESS, ExecutionStatus.SIMULATED)]
            failed_orders = [r for r in results if r not in success_orders]
            if success_orders:
                self._publish_safe('batch_orders_submitted_success',
                    count=len(success_orders),
                    order_ids=[r.order_id for r in success_orders],
                    simulated=any(getattr(r,'simulated',False) is True for r in success_orders),
                    simulated_count=sum(1 for r in success_orders if getattr(r,'simulated',False) is True),
                    partial_count=sum(1 for r in success_orders if str(getattr(getattr(r,'status',None),'value',getattr(r,'status',''))).lower() not in ('success','simulated'))
                )
            if failed_orders:
                self._publish_safe('batch_orders_submitted_failed',
                    count=len(failed_orders),
                    order_ids=[r.order_id for r in failed_orders]
                )
            logger.info(f"批量订单提交完成: 成功 {len(success_orders)}, 失败 {len(failed_orders)}")
            return results
        except Exception as e:
            logger.error(f"批量提交订单异常: {e}")
            # 发布/统计等后置异常: 已报出结果不得整批翻FAILED诱发重报
            _done = {r.order_id: r for r in results} if 'results' in locals() else {}
            return [_done.get(order.order_id) or ExecutionResult(
                order_id=order.order_id, status=ExecutionStatus.UNKNOWN,
                message=f"批量提交异常结果未知待对账: {e}",
                error_code="BATCH_UNKNOWN",
                details={'operation': 'submit', 'reconciliation_required': True})
                for order in orders]

    def _order_stripe_lock(self, order_id):
        _stripes = self.__dict__.setdefault(
            '_fill_stripes', [threading.RLock() for _ in range(256)])
        return _stripes[hash(str(order_id)) % len(_stripes)]

    def cancel_order(self, order_id: str) -> ExecutionResult:
        with self._order_stripe_lock(order_id):
            return self._cancel_order_locked(order_id)

    def _cancel_order_locked(self, order_id: str) -> ExecutionResult:
        """取消订单"""
        if getattr(self, '_disposed', False) or getattr(self,'_disposing',False):
            return ExecutionResult(order_id=order_id, status=ExecutionStatus.FAILED,
                                   message='执行器已dispose拒绝撤单', error_code='DISPOSED')
        _dispatched = False
        try:
            logger.info(f"开始取消订单: {order_id}")

            # 1. 获取订单（遍历所有数据池）
            order = self.repository.get_order(order_id, asset_type=None, use_cache=False, raise_on_error=True)
            if not order:
                logger.error(f"订单取消失败: {order_id} - 订单不存在，可能原因：")
                logger.error(f"  1. 订单创建时保存失败但ID已生成")
                logger.error(f"  2. 订单被保存到了错误的数据池")
                logger.error(f"  3. 订单已被删除")
                logger.error(f"  4. 数据库事务问题导致订单未持久化")
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message="订单不存在",
                    error_code="ORDER_NOT_FOUND"
                )

            # 2. 检查订单状态
            if order.is_completed:
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message=f"订单已完成，不能取消",
                    error_code="ORDER_COMPLETED"
                )

            if (order.metadata or {}).get('cancel_requested') is True and (order.metadata or {}).get('cancel_confirmed') is not True:
                return ExecutionResult(order_id=order_id, status=ExecutionStatus.PENDING,
                    message="撤单已受理未确认,拒绝重复向券商重发", error_code="CANCEL_ALREADY_REQUESTED",
                    details={'operation':'cancel','cancel_confirmed':False,'duplicate':True})
            # 部分成交可撤剩余量 (A股规则; 此前直接拒绝)

            # 4. 获取交易接口: 账户缓存优先 (R256-P0: 与 submit 路径对齐,
            #    connect_ctp_account 注入的已登录实例), 未命中回退注册接口
            account = self._resolve_account_for_order(order)
            trading_interface = self._get_trading_interface_for_account(account) if account else None
            if trading_interface is None:
                # 撤单禁止通用/failover接口兜底:模拟撤单成功会假标CANCELLED
                return ExecutionResult(
                    order_id=order_id, status=ExecutionStatus.FAILED,
                    message="账户接口不可用,拒绝通用接口撤单",
                    error_code="NO_ACCOUNT_INTERFACE")
            _bound = getattr(trading_interface, 'bound_account_id', None)
            if not _bound and getattr(trading_interface,'is_real_broker',False) is True:
                return ExecutionResult(order_id=order_id, status=ExecutionStatus.FAILED,
                    message="真实接口未绑定账户,拒绝撤单", error_code="INTERFACE_UNBOUND")
            if _bound and account and _bound != account.account_id:
                return ExecutionResult(
                    order_id=order_id, status=ExecutionStatus.FAILED,
                    message=f"接口绑定账户不匹配({_bound}!={account.account_id}),拒绝撤单",
                    error_code="INTERFACE_ACCOUNT_MISMATCH")

            # R252-F6: 无可用交易接口时显式返回, 避免 None.cancel_order 抛 AttributeError
            if trading_interface is None:
                logger.error(f"取消订单失败: {order_id} - 无可用交易接口")
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message="无可用交易接口，无法撤销订单",
                    error_code="NO_TRADING_INTERFACE"
                )

            # 批次4: 撤单同样过身份闸门 (live 模拟接口撤单=假撤单)
            gate_error = self._mode_gate_error(trading_interface)
            if gate_error:
                return ExecutionResult(
                    order_id=order_id, status=ExecutionStatus.FAILED,
                    message=gate_error, error_code="MODE_BLOCKED")

            # 5. 提交取消请求
            _ex_id = (order.metadata or {}).get('exchange_order_id')
            _dispatched = True  # 此后异常UNKNOWN待对账不重发
            try:
                import inspect as _insp
                if 'exchange_order_id' in _insp.signature(
                        trading_interface.cancel_order).parameters:
                    result = trading_interface.cancel_order(
                        order_id, exchange_order_id=_ex_id)
                else:
                    result = trading_interface.cancel_order(order_id)
            except Exception as _cancel_exc:
                # 签名适配已在调用前完成;调用后异常可能已发出撤单,禁止重发,
                # 按UNKNOWN待对账,不落终态不解冻
                logger.error(f"撤单调用异常结果未知待对账: {order_id}: {_cancel_exc}")
                order.metadata = {**(order.metadata or {}),
                                  'cancel_requested': True,
                                  'cancel_confirmed': False,
                                  'reconciliation_required': True}
                order.update_time = datetime.now()
                self._persist_order(order)
                return ExecutionResult(
                    order_id=order_id, status=ExecutionStatus.UNKNOWN,
                    message=f"撤单结果未知待对账: {_cancel_exc}",
                    error_code="CANCEL_UNKNOWN",
                    details={'operation': 'cancel', 'cancel_confirmed': False,
                             'reconciliation_required': True})
            _rid = getattr(result, 'order_id', None)
            if _rid and str(_rid) != str(order_id):
                order.metadata = {**(order.metadata or {}),
                                  'cancel_requested': True,
                                  'cancel_confirmed': False,
                                  'reconciliation_required': True}
                order.update_time = datetime.now()
                self._persist_order(order)
                return ExecutionResult(
                    order_id=order_id, status=ExecutionStatus.UNKNOWN,
                    message=f"撤单回执order_id不匹配({_rid}!={order_id}),待对账",
                    error_code="RECEIPT_ORDER_ID_MISMATCH",
                    details={'operation': 'cancel', 'cancel_confirmed': False,
                             'reconciliation_required': True})
            _sim_attr = getattr(result, 'simulated', False)
            _sim_det = (result.details or {}).get('simulated', False) \
                if isinstance(getattr(result, 'details', None), dict) else 'invalid'
            if (getattr(self, '_trading_mode', 'paper') == 'live'
                    and (getattr(result, 'status', None) == ExecutionStatus.SIMULATED
                         or _sim_attr is not False or _sim_det is not False)):
                order.metadata = {**(order.metadata or {}),
                                  'cancel_requested': True,
                                  'cancel_confirmed': False,
                                  'reconciliation_required': True}
                order.update_time = datetime.now()
                self._persist_order(order)
                return ExecutionResult(
                    order_id=order_id, status=ExecutionStatus.UNKNOWN,
                    message="实盘撤单收到模拟回执,不落终态不解冻待对账",
                    error_code="SIMULATED_RECEIPT_IN_LIVE",
                    details={'operation': 'cancel', 'cancel_confirmed': False,
                             'reconciliation_required': True})
            if (self._interface_identity(trading_interface) == 'simulated'
                    and result.status == ExecutionStatus.SUCCESS):
                result.status = ExecutionStatus.SIMULATED
                result.simulated = True
            # 接口忘标 operation 也兜底: 真实撤单 SUCCESS 无确认一律降 PENDING
            if (result.status == ExecutionStatus.SUCCESS
                    and not result.simulated
                    and (result.details or {}).get('cancel_confirmed') is not True):
                result.status = ExecutionStatus.PENDING
                result.details = {**(result.details or {}),
                                  'operation': 'cancel',
                                  'cancel_confirmed': False}
                result.message = (result.message +
                                  "（撤单未确认, 禁止按已撤处理）").strip()

            # 6. 处理取消结果 (模拟撤单只改本地状态, 已显式标记)
            if result.status == ExecutionStatus.PENDING:
                # 撤单未确认: 不落终态、不解冻、不发终态事件, 等回报/查单确认
                order.metadata = {**(order.metadata or {}),
                                  'cancel_requested': True,
                                  'cancel_confirmed': False}
                order.update_time = datetime.now()
                if not self._persist_order(order):
                    result.details = {**(result.details or {}), 'degraded': True,
                                      'persist_pending': True,
                                      'reconciliation_required': True}
                    result.message = (result.message + "（取消标记落盘失败,待对账）").strip()
                self._publish_safe('order_cancel_requested',
                    order_id=order_id, account_id=order.account_id,
                    asset_type=order.asset_type.value)
                logger.info(f"撤单请求已受理未确认: {order_id}")
                return result
            if result.status in (ExecutionStatus.SUCCESS, ExecutionStatus.SIMULATED):
                order.order_status = OrderStatus.CANCELLED
                order.update_time = datetime.now()

                # 先解冻再落盘: reserved_released 台账须随订单持久化
                unfreeze_ok = self._unfreeze_order_funds(order)
                persist_ok = self._persist_order(order)
                if not persist_ok:
                    # 迭代71: 终态未落盘不发终态事件,防DB复活活跃单重复撤/解冻
                    result.details = {**(result.details or {}), 'degraded': True,
                                      'persist_pending': True,
                                      'reconciliation_required': True}
                    result.message = (result.message + "（撤单确认但终态落盘失败,待对账）").strip()
                    return result
                if not unfreeze_ok:
                    result.details = {**(result.details or {}),
                                      'funds_settlement_pending': True,
                                      'reconciliation_required': True,
                                      'degraded': True}
                    result.message = (result.message +
                                      "（撤单已确认但资金解冻失败,待对账）").strip()

                logger.info(f"订单取消成功: {order_id} ({order.asset_type.value})")

                # 发布订单终态事件，通知清理资源
                self._publish_safe('order_terminal_state',
                    order_id=order_id,
                    status=OrderStatus.CANCELLED.value
                )

                self._publish_safe('order_cancelled',
                    order_id=order_id,
                    account_id=order.account_id,
                    asset_type=order.asset_type.value
                )

                return result
            else:
                logger.error(f"订单取消失败: {order_id} ({order.asset_type.value}) - {result.message}")

                self._publish_safe('order_cancel_failed',
                    order_id=order_id,
                    error=result.message,
                    asset_type=order.asset_type.value
                )

                return result

        except Exception as e:
            logger.error(f"取消订单异常: {e}")
            if _dispatched:
                return ExecutionResult(
                    order_id=order_id, status=ExecutionStatus.UNKNOWN,
                    message=f"撤单后置处理异常结果未知待对账,禁止重发: {e}",
                    error_code="CANCEL_UNKNOWN",
                    details={'operation': 'cancel', 'cancel_confirmed': False,
                             'reconciliation_required': True})
            return ExecutionResult(
                order_id=order_id,
                status=ExecutionStatus.FAILED,
                message=f"取消订单异常: {str(e)}",
                error_code="EXECUTION_ERROR"
            )

    def query_order_status(self, order_id: str) -> ExecutionResult:
        with self._order_stripe_lock(order_id):
            return self._query_order_status_locked(order_id)

    def _query_order_status_locked(self, order_id: str) -> ExecutionResult:
        """查询订单状态"""
        try:
            # R252-F6: 未配置真实交易接口时 (self.trading_interface=None) 显式返回,
            # 避免 None.query_order_status 抛 AttributeError 被误判为订单状态异常
            order = self.repository.get_order(order_id, raise_on_error=True)
            if order is None:
                return ExecutionResult(order_id=order_id, status=ExecutionStatus.UNKNOWN,
                    message="本地无此订单,拒绝默认接口查单待对账", error_code="ORDER_NOT_FOUND_LOCAL",
                    details={'operation':'query','reconciliation_required':True,'degraded':True})
            _iface = self.trading_interface
            _acct = None
            if order is not None:
                _acct = self._resolve_account_for_order(order)
                _resolved = (self._get_trading_interface_for_account(_acct)
                             if _acct else None)
                if _resolved is not None:
                    _iface = _resolved
                elif order.account_id and order.account_id != 'default':
                    # 显式账户解析/接口失败禁止默认接口兜底查单:
                    # 错账户回报会记账/落终态/误解冻(与撤单对齐)
                    return ExecutionResult(
                        order_id=order_id, status=ExecutionStatus.FAILED,
                        message="账户接口不可用,拒绝通用接口查单对账",
                        error_code="NO_ACCOUNT_INTERFACE")
                _bound = getattr(_iface, 'bound_account_id', None) if _iface else None
                if not _bound and _iface is not None and getattr(_iface,'is_real_broker',False) is True:
                    return ExecutionResult(order_id=order_id, status=ExecutionStatus.FAILED,
                        message="真实接口未绑定账户,拒绝查单", error_code="INTERFACE_UNBOUND")
                if _bound and _acct and _bound != _acct.account_id:
                    return ExecutionResult(
                        order_id=order_id, status=ExecutionStatus.FAILED,
                        message=f"接口绑定账户不匹配({_bound}!={_acct.account_id}),拒绝查单",
                        error_code="INTERFACE_ACCOUNT_MISMATCH")
                if getattr(self, '_trading_mode', 'paper') == 'live' and _iface is not None:
                    _gate = self._mode_gate_error(_iface)
                    if _gate:
                        return ExecutionResult(
                            order_id=order_id, status=ExecutionStatus.FAILED,
                            message=_gate, error_code="MODE_BLOCKED")
            # None 闸门在账户接口解析之后: 默认接口缺失但账户缓存
            # 有可用接口(miniQMT)时仍可查单对账
            if _iface is None:
                logger.warning(f"无可用交易接口，无法查询订单状态: {order_id}")
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message="无可用交易接口，无法查询订单状态",
                    error_code="QUERY_ERROR"
                )
            _ex_id = ((order.metadata or {}).get('exchange_order_id')
                      if order is not None else None)
            try:
                import inspect as _insp
                if 'exchange_order_id' in _insp.signature(
                        _iface.query_order_status).parameters:
                    result = _iface.query_order_status(
                        order_id, exchange_order_id=_ex_id)
                else:
                    result = _iface.query_order_status(order_id)
            except TypeError:
                result = _iface.query_order_status(order_id)

            _rid = getattr(result, 'order_id', None)
            if _rid and str(_rid) != str(order_id):
                return ExecutionResult(
                    order_id=order_id, status=ExecutionStatus.UNKNOWN,
                    message=f"查单回执order_id不匹配({_rid}!={order_id}),不记账待对账",
                    error_code="RECEIPT_ORDER_ID_MISMATCH",
                    details={'operation': 'query',
                             'reconciliation_required': True,
                             'receipt_order_id_mismatch': str(_rid)})
            if (getattr(self, '_trading_mode', 'paper') == 'live'
                    and result.status == ExecutionStatus.SUCCESS
                    and (getattr(result, 'simulated', False) is True
                         or (result.details or {}).get('simulated') is True)):
                result.details = {**(result.details or {}), 'degraded': True,
                                  'reconciliation_required': True,
                                  'simulated_receipt_in_live': True}
                return result
            if result.status == ExecutionStatus.SUCCESS and (
                    (result.details or {}).get('stale')
                    or str((result.details or {}).get('source') or '')
                    .startswith('local')):
                # 本地陈旧快照只展示,不记账不迁移不解冻防自证对账
                result.details = {**(result.details or {}), 'degraded': True,
                                  'reconciliation_required': True,
                                  'stale_local_snapshot': True}
                return result
            if result.status == ExecutionStatus.SUCCESS:
                _unbooked = False
                if order:
                    # L11 对账先于状态迁移: 累计成交量增量记账,
                    # 否则先置终态后 handle_order_fill 终态闸拒绝补记。
                    _cum = (result.details or {}).get('filled_quantity')
                    _avg = (result.details or {}).get('avg_price')
                    if _cum is not None:
                        if isinstance(_cum, bool) or int(_cum) != _cum:
                            _cum_i = -1
                        else:
                            _cum_i = int(_cum)
                        _delta = _cum_i - int(order.filled_quantity or 0)
                        if _cum_i < 0 or _cum_i > order.order_quantity or _delta < 0:
                            _unbooked = True
                            result.details = {**(result.details or {}), 'degraded': True,
                                              'reconciliation_required': True}
                            logger.warning(
                                f"查单累计成交量异常/倒退, 不记账: {order_id} cum={_cum!r}")
                        elif _delta > 0:
                            _prev_q = int(order.filled_quantity or 0)
                            _prev_v = float(order.filled_price or 0) * _prev_q
                            _inc_price = None
                            if (isinstance(_avg, (int, float)) and not isinstance(_avg, bool)
                                    and _avg == _avg and abs(_avg) != float('inf') and float(_avg) > 0):
                                _inc_price = (float(_avg) * _cum_i
                                              - _prev_v) / _delta
                            if _inc_price and _inc_price > 0:
                                _booked = self.handle_order_fill(
                                    order_id, _inc_price, _delta,
                                    fill_id=f"query:{_ex_id or order_id}:{_cum_i}")
                                order = self.repository.get_order(order_id) or order
                                if not _booked and int(order.filled_quantity or 0) < _cum_i:
                                    _unbooked = True
                                    result.details = {**(result.details or {}),
                                                      'degraded': True,
                                                      'reconciliation_required': True}
                                    logger.warning(
                                        f"查单增量记账未成功, 不迁终态不解冻待对账: {order_id}")
                            else:
                                _unbooked = True
                                # 量>0但均价缺失/异常: 不编价, 标记待对账
                                order.metadata = dict(order.metadata or {})
                                order.metadata['reconcile_pending'] = {
                                    'cum_filled': _cum_i, 'avg_price': _avg}
                                order.metadata['reconciliation_required'] = True
                                result.details = {**(result.details or {}),
                                                  'degraded': True,
                                                  'reconciliation_required': True}
                                if not self._persist_order(order):
                                    result.details = {**(result.details or {}),
                                                      'degraded': True, 'persist_pending': True,
                                                      'reconciliation_required': True}
                                logger.warning(
                                    f"查单成交量{_cum_i}但均价不可用, 待对账: {order_id}")
                if _unbooked:
                    # 增量未对平禁止迁终态/解冻: 否则终态闸拒绝补记,
                    # 冻结按未记账本地量释放, 成交永久漏记(迭代120 P0)
                    if order is not None:
                        order.metadata = dict(order.metadata or {})
                        order.metadata['reconciliation_required'] = True
                        self._persist_order(order)
                    return result
                if order and 'order_status' in result.details:
                    new_status = OrderStatus(result.details['order_status'])
                    # 成交量未对平不静默终态(filled但量不足/待对账)
                    if (new_status == OrderStatus.FILLED
                            and int(order.filled_quantity or 0)
                            < order.order_quantity):
                        result.details = {**(result.details or {}), 'degraded': True,
                                          'reconciliation_required': True}
                        logger.warning(
                            f"查单报filled但本地成交量"
                            f"{order.filled_quantity}/{order.order_quantity}, "
                            f"不置终态待对账: {order_id}")
                        return result
                    if order.order_status != new_status:
                        if not order.can_transition_to(new_status):
                            result.details = {**(result.details or {}), 'degraded': True,
                                              'reconciliation_required': True,
                                              'illegal_transition': f"{order.order_status.value}->{new_status.value}"}
                            logger.warning(
                                f"非法订单状态迁移已拦截: {order_id} "
                                f"{order.order_status.value}->{new_status.value}")
                        else:
                            order.order_status = new_status
                            order.update_time = datetime.now()
                            if not self._persist_order(order):
                                result.details = {**(result.details or {}),
                                                  'degraded': True, 'persist_pending': True,
                                                  'reconciliation_required': True}
                                logger.error(f"查单终态落盘失败待对账: {order_id}")
                                return result
                            logger.info(f"订单状态更新: {order_id} -> {new_status.value}")
                            if new_status in (OrderStatus.CANCELLED,
                                              OrderStatus.REJECTED,
                                              OrderStatus.EXPIRED,
                                              OrderStatus.FAILED):
                                if not self._unfreeze_order_funds(order):
                                    result.details = {**(result.details or {}),
                                                      'funds_settlement_pending': True,
                                                      'reconciliation_required': True,
                                                      'degraded': True}
                                if not self._persist_order(order):
                                    result.details = {**(result.details or {}),
                                                      'degraded': True, 'persist_pending': True,
                                                      'reconciliation_required': True}

            return result

        except Exception as e:
            logger.error(f"查询订单状态异常: {e}")
            return ExecutionResult(
                order_id=order_id,
                status=ExecutionStatus.FAILED,
                message=f"查询订单状态异常: {str(e)}",
                error_code="QUERY_ERROR"
            )

    def handle_order_fill(self, order_id: str, fill_price: float,
                          fill_quantity: int, fill_id: str = None) -> bool:
        # per-order 锁: 并发查单/回报读同一本地量双计增量
        # 条带锁(迭代102): per-order锁表无界改256条带,碰撞仅多串行
        _stripes = self.__dict__.setdefault(
            '_fill_stripes', [threading.RLock() for _ in range(256)])
        _lock = _stripes[hash(str(order_id)) % len(_stripes)]
        with _lock:
            return self._handle_order_fill_locked(
                order_id, fill_price, fill_quantity, fill_id)

    def _handle_order_fill_locked(self, order_id: str, fill_price: float,
                          fill_quantity: int, fill_id: str = None) -> bool:
        """处理订单成交 (批次4 去重: fill_id 内存+落盘双查, 超量/终态拒绝)。

        无 fill_id 的旧调用无法跨重启去重, 仅靠状态机+超量闸兜底;
        券商回报接入时必须传 fill_id (成交编号)。
        返回True=已记账(勿重试,含待对账降级,见last_fill_result);
        False=未记账/去重。已落盘后异常不得报False诱发重试双计。
        """
        _booked_fill_id = None
        if getattr(self,'_disposed',False):
            logger.error(f"执行器已dispose成交回报无法记账待对账: {order_id} {fill_id}")
            self.last_fill_result={'degraded':True,'reconciliation_required':True,'error':'executor_disposed'}
            return False
        try:
            logger.info(f"处理订单成交: {order_id} - 价格: {fill_price}, 数量: {fill_quantity}, fill_id={fill_id}")
            if (isinstance(fill_quantity, bool) or not isinstance(fill_quantity, int)
                    or fill_quantity <= 0 or isinstance(fill_price, bool) or not isinstance(fill_price, (int, float)) or not math.isfinite(fill_price) or fill_price <= 0):
                logger.error(f"成交参数无效: qty={fill_quantity!r} price={fill_price!r}")
                return False
            seen = getattr(self, '_seen_fill_ids', None)
            if seen is None:
                from collections import OrderedDict as _OD3; seen = self._seen_fill_ids = _OD3()
            # 迭代101: 去重键带order_id, 不同订单同成交编号不误去重漏记
            _seen_key = (order_id, fill_id) if fill_id else None
            if _seen_key and _seen_key in seen:
                logger.warning(f"重复成交回报已去重: fill_id={fill_id}")
                return False

            order = self.repository.get_order(order_id, raise_on_error=True)
            if not order:
                logger.error(f"订单不存在: {order_id}")
                return False
            if order.order_status in (OrderStatus.FILLED, OrderStatus.CANCELLED,
                                      OrderStatus.REJECTED, OrderStatus.EXPIRED,
                                      OrderStatus.FAILED):
                logger.warning(f"终态订单拒绝成交记账: {order_id} {order.order_status.value}")
                return False
            if order.order_status == OrderStatus.PENDING:
                logger.error(f"未报单订单成交回报待对账拒绝记账: {order_id}")
                self.last_fill_result = {'status':'pending_not_dispatched','degraded':True,'reconciliation_required':True}
                return False
            if order.filled_quantity + fill_quantity > order.order_quantity:
                logger.error(
                    f"成交超量拒绝: {order_id} 已成交{order.filled_quantity}"
                    f"+{fill_quantity} > 委托{order.order_quantity}")
                return False
            # 落盘去重 (重启后内存注册表为空时靠此)
            if fill_id:
                try:
                    existing = self.repository.get_order_fills(order_id, order.asset_type, raise_on_error=True) or []
                    if any(getattr(fl, 'fill_id', None) == fill_id for fl in existing):
                        self._remember_bounded(seen, [_seen_key])
                        logger.warning(f"落盘已存在成交, 去重: fill_id={fill_id}")
                        return False
                except Exception as e:
                    logger.error(f"落盘成交去重查询失败, 拒绝记账防重复: {e}"); return False

            # 加权均价 (此前直接覆盖 filled_price, 部分成交均价失真)
            prev_qty = order.filled_quantity
            _orig_filled_price = order.filled_price
            if prev_qty > 0 and order.filled_price:
                order.filled_price = (
                    (order.filled_price * prev_qty + fill_price * fill_quantity)
                    / (prev_qty + fill_quantity))
            else:
                order.filled_price = fill_price
            # L7 成交费用走 CostModel 单源(现金最低5/印花卖出/过户双边;
            # 衍生品不收印花/过户/最低佣金),与冻结预估 _fee_estimate
            # 同源。部分成交按累计成交额(含合约乘数)算目标费用减已收,
            # 防逐笔最低佣金高估、期货费用按1缩小。
            side = _side_str(order)
            is_sell = side in _CLOSE_LONG_SIDES or side in _OPEN_SHORT_SIDES
            _mult_fill = _order_multiplier(order)
            if _mult_fill is None:
                logger.error(f"成交合约乘数非法拒绝记账: {order_id}")
                order.filled_price = _orig_filled_price
                self.last_fill_result = {'status': 'invalid_multiplier',
                                         'degraded': True,
                                         'reconciliation_required': True}
                return False
            cum_value = (order.filled_price * (prev_qty + fill_quantity)
                         if prev_qty > 0 else fill_price * fill_quantity) * _mult_fill
            try:
                target = self._fee_estimate(order, cum_value, is_sell=is_sell)
            except Exception:
                target = cum_value * self._get_commission_rate()
            fill_commission = max(0.0, target - float(order.commission or 0))
            fill = OrderFill(
                fill_id=fill_id or self.repository.generate_fill_id(),
                order_id=order_id,
                stock_code=order.stock_code,
                fill_price=fill_price,
                fill_quantity=fill_quantity,
                fill_time=datetime.now(),
                commission=fill_commission
            )
            # 先落 fill 再更新订单: 此前先记账后落盘, 落盘失败订单已
            # 记账, 重试双计/超量误拒。fill 落盘成功后重试靠 fill_id 去重。
            saved = self.repository.save_order_fill(fill, order.asset_type)
            from core.bool_parsing import receipt_ok as _rok_fill
            if not _rok_fill(saved, none_ok=False):
                logger.error(f"成交落盘回执未确认: {fill.fill_id} {saved!r}")
                order.filled_price = _orig_filled_price
                self.last_fill_result = {'status': 'fill_persist_unconfirmed',
                                         'fill_id': fill.fill_id, 'degraded': True,
                                         'reconciliation_required': True}
                return False
            self._remember_bounded(seen, [(order_id, fill.fill_id)])
            _booked_fill_id = fill.fill_id
            order.commission = float(order.commission or 0) + fill_commission
            order.filled_quantity += fill_quantity
            order.update_time = datetime.now()
            order.order_status = (OrderStatus.FILLED
                                  if order.filled_quantity >= order.order_quantity
                                  else OrderStatus.PARTIALLY_FILLED)
            if self.repository.update_order(order) is not True:
                logger.error(f"成交已落盘但订单更新失败, 待对账: {order_id} {fill.fill_id}")
                # 登记待结算队列:此前直接return跳过结算且无重试登记,
                # fill去重又拒绝重试,冻结永久泄漏。retry_persist_pending补跑。
                _pend = self.__dict__.setdefault('_pending_settlements', {})
                if len(_pend) >= 10000:
                    # 待结算资金事件禁止静默淘汰:保留全部+强告警待对账
                    logger.critical(f"待结算队列已满{len(_pend)}保留不淘汰: {fill.fill_id}")
                    self.last_pending_settlement_overflow = fill.fill_id
                _pend[fill.fill_id] = (order, fill_price, fill_quantity,
                                       fill_commission, prev_qty)
                self._mark_funds_pending(order, 'order_update_failed_settle_pending')
                self.last_fill_result = {'status': 'booked_pending_reconciliation',
                                         'fill_id': fill.fill_id, 'degraded': True,
                                         'reason': 'order_update_failed',
                                         'funds_settlement_pending': True}
                return True  # 已记账勿重试,待对账补结算
            # L11 成交结算: 买入扣冻结预留片(差额退可用), 卖出款入可用。
            # 此前成交只记账不结算, 冻结永久泄漏、卖出款不入账。
            settled_ok = self._settle_fill_funds(order, fill_price, fill_quantity,
                                    fill_commission, prev_qty)
            self._publish_safe('order.executed',
                order_id=order_id, account_id=order.account_id,
                stock_code=order.stock_code,
                order_price=getattr(order,'order_price',None),
                order_quantity=getattr(order,'order_quantity',None),
                exchange_order_id=getattr(order,'exchange_order_id',None),
                simulated=getattr(order,'metadata',{}).get('simulated') is True if isinstance(getattr(order,'metadata',None),dict) else False,
                filled_price=fill_price, filled_quantity=fill_quantity,
                funds_settlement_pending=not settled_ok,
                degraded=not settled_ok,
                asset_type=order.asset_type.value, timestamp=datetime.now())

            logger.info(f"订单成交处理完成: {order_id} ({order.asset_type.value}) - 已成交: {order.filled_quantity}/{order.order_quantity}")
            if order.order_status == OrderStatus.FILLED:
                self._publish_safe('order_terminal_state',
                    order_id=order_id, status=OrderStatus.FILLED.value)
                self._publish_safe('order_filled',
                    order_id=order_id, account_id=order.account_id,
                    fill_price=fill_price,
                    fill_quantity=fill_quantity, asset_type=order.asset_type.value)
            else:
                self._publish_safe('order_partially_filled',
                    order_id=order_id, account_id=order.account_id,
                    fill_price=fill_price,
                    fill_quantity=fill_quantity, asset_type=order.asset_type.value)
            self.last_fill_result = {'status': 'booked', 'fill_id': fill.fill_id,
                                     'degraded': not settled_ok}
            return True
        except Exception as e:
            logger.error(f"处理订单成交异常: {e}")
            if _booked_fill_id:
                self.last_fill_result = {'status': 'booked_pending_reconciliation',
                                         'fill_id': _booked_fill_id, 'degraded': True,
                                         'reason': str(e)}
                return True  # 已落盘记账,报False会诱发重试双计
            self.last_fill_result = {'status': 'not_booked', 'degraded': False, 'reason': str(e)}
            return False

    @staticmethod
    def _account_interface_fingerprint(account) -> str:
        import hashlib
        # 迭代101: 指纹须含全部连接身份字段, 否则改miniQMT/XTP/CTP
        # 地址/账号/密码后仍复用旧连接串号。只存哈希不存明文。
        _fields = ('xtp_account_id','xtp_password','xtp_server_address','xtp_client_id',
                   'xtp_td_ip','xtp_td_port','xtp_md_ip','xtp_md_port',
                   'ctp_investor_id','ctp_broker_id','ctp_password','ctp_trade_front',
                   'ctp_quote_front','ctp_app_id','ctp_auth_code','ctp_product_info',
                   'miniqmt_account_id','miniqmt_password','miniqmt_ip','miniqmt_port',
                   'miniqmt_path','miniqmt_session_id','xtp_protocol','xtp_software_key',
                   'xtp_software_version','auth_code','product_info','protocol',
                   'software_key','session_path','userdata_path','ctp_use_simulation','miniqmt_account_type','miniqmt_userdata_path')
        def _enc(_v):
            _s = '' if _v is None else str(_v)
            return f"{type(_v).__name__}:{len(_s)}:{_s}"
        _parts = [_enc(getattr(getattr(account, 'trading_interface_type', None), 'value',
                              getattr(account, 'trading_interface_type', '')))]
        _parts += [_enc(getattr(account, _f, '')) for _f in _fields]
        try:
            for _k in sorted(vars(account)):
                if any(_w in _k.lower() for _w in ('auth','protocol','software','session','path','front','server','password')) and _k not in _fields:
                    _parts.append(f"{len(_k)}:{_k}={_enc(getattr(account,_k,''))}")
        except Exception: pass
        return hashlib.sha256('|'.join(_parts).encode()).hexdigest()[:32]

    def set_trading_interface(self, trading_interface: TradingInterface,
                              account_id: Optional[str] = None):
        # 迭代112: 扫描-绑定同临界区防并发串绑 TOCTOU
        with self.__dict__.setdefault('_interface_bind_lock', threading.RLock()):
            return self._set_trading_interface_locked(trading_interface, account_id)

    def _set_trading_interface_locked(self, trading_interface: TradingInterface,
                              account_id: Optional[str] = None):
        """设置交易接口 (R255-P0: 支持按账户注入, 双实例打通)

        Args:
            trading_interface: 交易接口实例
            account_id: 可选账户ID, 提供时同时写入账户接口缓存,
                        下单路径 _get_trading_interface_for_account 优先复用
        """
        if getattr(self, '_disposed', False):
            logger.error('执行器已dispose拒绝注入接口复活'); return False
        if trading_interface is None:
            self.clear_trading_interface(account_id); return True
        _bound = getattr(trading_interface, 'bound_account_id', None)
        if not account_id and _bound:
            logger.error('已绑账户接口拒绝覆写全局默认串绑'); return False
        if not account_id and any(i is trading_interface for i in getattr(self,'_account_interface_cache',{}).values()):
            logger.error('已绑账户接口拒绝成全局默认'); return False
        if account_id and _bound and _bound != account_id:
            logger.error(f"注入接口绑定账户不匹配拒绝缓存: {_bound}!={account_id}"); return False
        # same object already cached for another account -> cross-account
        for _aid,_iface in list(getattr(self,'_account_interface_cache',{}).items()):
            if _iface is trading_interface and account_id and _aid!=account_id:
                logger.error('同一接口对象已绑其他账户拒绝串绑'); return False
        _old = self._account_interface_cache.get(account_id) if account_id else self.trading_interface
        if _old is not None and _old is not trading_interface:
            # don't disconnect if old still used by other account
            _others=[a for a,i in getattr(self,'_account_interface_cache',{}).items() if i is _old and a!=account_id]
            if not _others:
                try:
                    _d=getattr(_old,'disconnect',None)
                    if callable(_d) and not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(_d(), none_ok=True):
                        logger.error('旧接口断开未确认中止注入'); return False
                except Exception as e:
                    logger.error(f"旧接口断开失败中止注入: {e}"); return False
        # 迭代120 P0: 注入须核券商账号一致性并打指纹。此前只采信调用方
        # account_id 且不打指纹: 报注入成功,首单因无指纹被clear断开会话;
        # 若只补指纹不核券商号,错账户会话会被正式绑到本地账户串号报单。
        _account = None
        if account_id:
            try:
                from core.trading.account_manager import AccountManager
                _resolve = getattr(self.service_container, 'try_resolve',
                                   getattr(self.service_container, 'resolve', None))
                _mgr = _resolve(AccountManager) if _resolve else None
                _account = _mgr.get_account(account_id) if _mgr else None
            except Exception as e:
                logger.error(f"注入接口加载账户失败拒绝绑定: {account_id} {e}")
                return False
            _real = getattr(trading_interface, 'is_real_broker', False) is True
            if _account is None and _real:
                logger.error(f"真实券商接口注入账户不存在无法核券商号拒绝: {account_id}")
                return False
            if _account is not None:
                _cfg = getattr(trading_interface, 'config', None)
                # 只核接口自身身份字段(按属性存在性选,防CTP接口因无
                # xtp_account_id被误拒): miniQMT=config.account_id,
                # XTP=account_id, CTP=investor_id/broker_id
                _pairs = []
                if _cfg is not None and hasattr(_cfg, 'account_id'):
                    _pairs.append((getattr(_account, 'miniqmt_account_id', ''),
                                   getattr(_cfg, 'account_id', None)))
                if hasattr(trading_interface, 'account_id'):
                    _pairs.append((getattr(_account, 'xtp_account_id', ''),
                                   getattr(trading_interface, 'account_id', None)))
                if hasattr(trading_interface, 'investor_id') or (
                        _cfg is not None and hasattr(_cfg, 'investor_id')):
                    _pairs.append((getattr(_account, 'ctp_investor_id', ''),
                                   getattr(trading_interface, 'investor_id', None)
                                   or getattr(_cfg, 'investor_id', None)))
                    _pairs.append((getattr(_account, 'ctp_broker_id', ''),
                                   getattr(trading_interface, 'broker_id', None)
                                   or getattr(_cfg, 'broker_id', None)))
                for _expected, _actual in _pairs:
                    _expected = str(_expected or '').strip()
                    _actual = str(_actual or '').strip()
                    if _expected and _actual and _expected != _actual:
                        logger.error(
                            f"注入接口券商账号与账户记录不一致拒绝串绑: {account_id}")
                        return False
                    if _expected and not _actual and _real:
                        logger.error(
                            f"真实接口缺券商账号无法核对拒绝注入: {account_id}")
                        return False
        if self._wire_interface_callbacks(trading_interface) is None:
            return False
        if account_id:
            trading_interface.bound_account_id = account_id
            if _account is not None:
                trading_interface._account_fingerprint = \
                    self._account_interface_fingerprint(_account)
            self._account_interface_cache[account_id] = trading_interface
            # only set default if none or same account; don't hijack default
            if self.trading_interface is None:
                self.trading_interface = trading_interface
            logger.info(f"交易接口已更新并注入账户缓存: {account_id}")
        else:
            self.trading_interface = trading_interface
            logger.info("交易接口已更新")
        return True

    @staticmethod
    def _interface_disconnected(iface) -> bool:
        """真实券商接口连接态复查;无连接态字段的 paper/mock 不误杀"""
        from core.bool_parsing import strict_bool as _sb
        for name in ('is_connected', 'is_logged_in'):
            fn = getattr(iface, name, None)
            if callable(fn):
                try:
                    if _sb(fn(), default=False) is not True:
                        return True  # "false"/0/None/未知不算健康
                except Exception:
                    return True
        for name in ('_connected', '_logged_in', 'connected'):
            if hasattr(iface, name):
                _v = getattr(iface, name)
                if callable(_v):
                    continue
                if _sb(_v, default=False) is not True:
                    return True
        return False

    def _persist_order(self, order) -> bool:
        """落盘并登记待重试(迭代71: 落盘失败不得假装已持久化)。
        失败订单进 _persist_pending_orders, retry_persist_pending 可补写;
        内存状态保留,禁止据此重报/重复解冻。"""
        pending = self.__dict__.setdefault('_persist_pending_orders', {})
        if order.metadata and order.metadata.get('persist_pending'):
            order.metadata = {k: v for k, v in order.metadata.items()
                              if k != 'persist_pending'}
        try:
            ok = self.repository.update_order(order) is True
        except Exception as e:
            logger.error(f"订单落盘异常 {order.order_id}: {e}")
            ok = False
        if ok:
            pending.pop(order.order_id, None)
        else:
            order.metadata = {**(order.metadata or {}),
                              'persist_pending': True,
                              'reconciliation_required': True}
            pending[order.order_id] = order
            logger.error(f"订单落盘失败待对账: {order.order_id} status={order.order_status}")
        return ok

    def _persist_ledger(self, order) -> bool:
        """资金台账落盘: 先普通落盘, 终态被metadata冻结挡时走台账通道。"""
        if self._persist_order(order):
            return True
        _fn = getattr(self.repository, 'update_order_ledger_metadata', None)
        if _fn is None:
            return False
        try:
            if _fn(order) is True:
                pending = self.__dict__.setdefault('_persist_pending_orders', {})
                pending.pop(order.order_id, None)
                if order.metadata and order.metadata.get('persist_pending'):
                    order.metadata = {k: v for k, v in order.metadata.items()
                                      if k != 'persist_pending'}
                return True
        except Exception as e:
            logger.error(f"台账通道落盘异常 {order.order_id}: {e}")
        return False

    def retry_persist_pending(self) -> dict:
        """补写落盘失败订单,返回 {order_id: bool};顺带补跑待结算成交"""
        pending = self.__dict__.setdefault('_persist_pending_orders', {})
        result = {oid: self._persist_order(o) for oid, o in list(pending.items())}
        _ifaces = {id(i): i for i in
                   list(getattr(self, '_account_interface_cache', {}).values())
                   + ([self.trading_interface] if getattr(
                       self, 'trading_interface', None) is not None else [])}
        for _iface in _ifaces.values():
            self._wire_interface_callbacks(_iface)
            _retry = getattr(_iface, 'retry_pending_fill_bookings', None)
            if callable(_retry):
                try:
                    _retry()
                except Exception as e:
                    logger.warning(f"接口待落账成交重试失败: {e}")
        _settles = self.__dict__.setdefault('_pending_settlements', {})
        for _fid, (_o, _p, _q, _c, _prev) in list(_settles.items()):
            if _o.order_id in pending:
                continue  # 订单仍落不下去,结算台账同样不可信,继续待对账
            if self._settle_fill_funds(_o, _p, _q, _c, _prev):
                _settles.pop(_fid, None)
                if (_o.metadata or {}).get('funds_settlement_pending'):
                    _o.metadata = {k: v for k, v in _o.metadata.items()
                                   if k not in ('funds_settlement_pending',
                                                'funds_pending_reason')}
                    self._persist_order(_o)
        return result

    def clear_trading_interface(self, account_id: Optional[str] = None) -> bool:
        with self.__dict__.setdefault('_interface_bind_lock', threading.RLock()):
            return self._clear_trading_interface_locked(account_id)

    def _clear_trading_interface_locked(self, account_id: Optional[str] = None) -> bool:
        """注销已注入交易接口(账户缓存+默认接口),断开后防复用"""
        # 先断开确认再移除登记:断开失败保留登记防孤儿会话+重复登录
        cached = (self._account_interface_cache.get(account_id)
                  if account_id else None)
        _default_iface = self.trading_interface
        _target = cached
        if _target is None and account_id is not None and _default_iface is not None \
                and getattr(_default_iface, 'bound_account_id', None) == account_id:
            _target = _default_iface
        if _target is None and account_id is None:
            _target = _default_iface
        _shared_elsewhere = _target is not None and any(
            i is _target for k, i in self._account_interface_cache.items()
            if k != account_id)
        if _target is not None and not _shared_elsewhere:
            try:
                _d = getattr(_target, 'disconnect', None)
                if callable(_d) and not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(_d(), none_ok=True):
                    logger.error(f"接口断开未确认,保留登记待重试: account={account_id}")
                    self.last_interface_disconnect_error = account_id
                    return False
            except Exception as e:
                logger.error(f"接口断开异常,保留登记待重试: {e}")
                self.last_interface_disconnect_error = str(e)
                return False
        if _target is not None and not _shared_elsewhere:
            for _cb in ('fill_callback', 'status_callback', 'cumulative_callback'):
                try: setattr(_target, _cb, None)
                except Exception: pass
        removed = False
        if account_id and account_id in self._account_interface_cache:
            self._account_interface_cache.pop(account_id)
            removed = True
        if self.trading_interface is not None and (
                account_id is None or (cached is not None
                and self.trading_interface is cached)
                or getattr(self.trading_interface, 'bound_account_id', None) == account_id):
            self.trading_interface = None
            removed = True
        if removed:
            logger.info(f"交易接口已注销: account={account_id}")
        return removed

    # R255-P0 模式闸门 (真实资金安全): 默认 paper, 仅显式 set_trading_mode('live') 放行
    def set_trading_mode(self, mode: str, enable_risk_control: Optional[bool] = None) -> None:
        """设置交易模式 ('live'/'paper'/'backtest'), 未知模式回退 paper (绝不默认 live)

        R258-P0: 联动风控开关 _risk_control_enabled —— live/paper 强制开启 (资金安全铁律),
        backtest 由调用方显式 enable_risk_control 决定 (缺省保持当前值, 默认 True)。
        """
        normalized = str(mode or '').strip().lower()
        if normalized in ('live', 'paper', 'backtest'):
            self._trading_mode = normalized
            # 风控开关联动: live/paper 强制 True (资金安全铁律); backtest 显式值优先
            if normalized in ('live', 'paper'):
                self._risk_control_enabled = True
            elif enable_risk_control is not None:
                from core.bool_parsing import strict_bool as _sb
                # 字符串"false"不得启用;非法值 fail-closed 保持开启
                self._risk_control_enabled = _sb(enable_risk_control, default=True)
            logger.info(
                f"交易模式设置为: {normalized}, 风控={self._risk_control_enabled}")
        else:
            self._trading_mode = 'paper'
            self._risk_control_enabled = True
            logger.warning(f"未知交易模式 {mode!r}, 回退为 paper (禁止实盘)")

    def get_trading_mode(self) -> str:
        """获取当前交易模式 (默认 'paper')"""
        return getattr(self, '_trading_mode', 'paper')

    def _is_real_trading_interface(self, trading_interface) -> bool:
        """真实券商接口判读 (批次4: 显式身份契约, 不再靠类名子串;
        改名/子类真实接口只要声明 is_real_broker=True 即被闸门识别,
        未声明身份的接口在 _mode_gate_error 处 fail-closed 拒绝)。"""
        return self._interface_identity(trading_interface) == 'real'

    def _tls(self):
        # 单次调用状态(查询失败标志/成交记账结果)走线程本地,
        # 并发报单不得互相覆盖清掉对方的失败标志
        _t = self.__dict__.get('_call_tls')
        if _t is None:
            _t = threading.local()
            self.__dict__['_call_tls'] = _t
        return _t

    @property
    def last_fill_result(self):
        return getattr(self._tls(), 'last_fill_result', None)

    @last_fill_result.setter
    def last_fill_result(self, value):
        self._tls().last_fill_result = value

    def _position_groups(self, account_id, stock_code, asset_type=None,
                         side=None):
        """按(资产,方向)分组持仓;返回 (groups, error)。

        groups: {(asset_str, 'long'/'short'): [pos,...]}。
        资产未知持仓单独成组(''),不与已知资产混合冒充同资产。
        """
        from core.trading.account_manager import AccountManager
        account_manager = self.service_container.resolve(AccountManager)
        positions = account_manager.get_account_positions(account_id)
        if positions is None:
            raise ValueError('持仓查询返回None,未知不冒充空仓')
        from core.symbol_identity import symbols_match as _sm
        _want_asset = str(getattr(asset_type, 'value', asset_type) or '').strip().lower()
        _want_side = str(getattr(side, 'value', side) or '').strip().lower()
        if _want_side in _LONG_SIDE_ALIASES:
            _want_side = 'long'
        elif _want_side in _SHORT_SIDE_ALIASES:
            _want_side = 'short'
        elif _want_side:
            raise ValueError(f'查询方向未知: {_want_side!r}')
        groups = {}
        for pos in positions:
            if not _sm(getattr(pos, 'stock_code', None), stock_code):
                continue
            _pat = _asset_str(pos)
            if _want_asset and _pat and _pat != _want_asset:
                continue
            pos_side = _position_side(pos)
            if pos_side is None:
                raise ValueError(
                    f"持仓方向未知/缺失: {getattr(pos, 'side', None)!r}")
            if _want_side and pos_side != _want_side:
                continue
            _q = getattr(pos, 'quantity', None)
            if isinstance(_q, bool) or not isinstance(_q, (int, float)) \
                    or not math.isfinite(float(_q)) or float(_q) < 0 \
                    or float(_q) != int(float(_q)):
                raise ValueError(f'持仓量非法: {_q!r}')
            if int(_q) == 0:
                continue
            groups.setdefault((_pat, pos_side), []).append(pos)
        # 指定资产时:未知资产组与已知组并存=无法证明同资产,歧义
        if _want_asset and any(k[0] == '' for k in groups) \
                and any(k[0] == _want_asset for k in groups):
            raise ValueError('同标的未知资产持仓与指定资产并存,未评估')
        return groups

    def _get_position(self, account_id: str, stock_code: str,
                      asset_type=None, side=None) -> int:
        """带资产+方向维度的持仓量(多正空负)。

        未指定方向且同资产多空并存(锁仓)、或未指定资产且跨资产
        并存时显式未评估(position_lookup_failed=True,返0),
        不净额放行止损/风控。
        """
        self._tls().position_lookup_failed = False
        self._tls().position_unassessed_reason = None
        try:
            groups = self._position_groups(account_id, stock_code,
                                           asset_type, side)
            if not groups:
                return 0
            _assets = {k[0] for k in groups}
            _sides = {k[1] for k in groups}
            if side is None and len(_sides) > 1:
                raise ValueError('同标的多空锁仓,净额未评估')
            if asset_type is None and len(_assets) > 1:
                raise ValueError('同标的跨资产持仓,混合未评估')
            _net = 0
            for (_pat, pos_side), _poss in groups.items():
                _qty = sum(int(p.quantity) for p in _poss)
                _net += -_qty if pos_side == 'short' else _qty
            return _net
        except Exception as e:
            self._tls().position_lookup_failed = True
            self._tls().position_unassessed_reason = str(e)
            logger.warning(f"获取持仓数量失败/未评估: {e}")
            return 0

    def _get_avg_entry_price(self, account_id: str, stock_code: str,
                             asset_type=None, side=None) -> Optional[float]:
        """带资产+方向维度的加权入场价;锁仓/跨资产/成本缺失
        显式未评估(entry_lookup_failed=True,返None),不混合均价。"""
        self._tls().entry_lookup_failed = False
        self._tls().entry_unassessed_reason = None
        try:
            groups = self._position_groups(account_id, stock_code,
                                           asset_type, side)
            if not groups:
                return None
            _assets = {k[0] for k in groups}
            _sides = {k[1] for k in groups}
            if side is None and len(_sides) > 1:
                raise ValueError('同标的多空锁仓,入场价未评估')
            if asset_type is None and len(_assets) > 1:
                raise ValueError('同标的跨资产持仓,入场价混合未评估')
            _num = _den = 0.0
            for _poss in groups.values():
                for pos in _poss:
                    _c = getattr(pos, 'cost_price', None)
                    if isinstance(_c, bool) or not isinstance(_c, (int, float)) \
                            or not math.isfinite(float(_c)) or float(_c) <= 0:
                        raise ValueError('持仓成本价缺失/非法,入场价未评估')
                    _q = float(pos.quantity)
                    _num += float(_c) * _q
                    _den += _q
            return (_num / _den) if _den > 0 else None
        except Exception as e:
            self._tls().entry_lookup_failed = True
            self._tls().entry_unassessed_reason = str(e)
            logger.warning(f"获取平均入场价失败/未评估: {e}")
            return None

    def _get_commission_rate(self) -> float:
        """获取手续费率（从配置读取，默认万三）"""
        try:
            from core.config import config_manager
            trading_cfg = config_manager.get('trading', {})
            _r = trading_cfg.get('commission_rate', 0.0003)
            if isinstance(_r,bool) or not isinstance(_r,(int,float)) or not math.isfinite(_r) or not 0 <= _r <= 0.1:
                self.last_commission_rate_error = f'invalid:{_r!r}'
                logger.error(f"佣金率配置非法回退默认并标记: {_r!r}")
                return 0.0003
            self.last_commission_rate_error = None
            return float(_r)
        except Exception as e:
            self.last_commission_rate_error = str(e)
            logger.warning(f"读取佣金率配置失败，回退默认 0.0003，成本测算可能偏差: {e}")
            return 0.0003

    def _fee_estimate(self, order, value, is_sell: bool) -> float:
        """费用单源:现金资产 CostModel(最低5/印花卖出/过户双边),
        衍生品不收印花/过户/最低佣金。冻结预估与成交结算共用。"""
        from core.cost_model import CostModel
        _deriv = _is_derivative_fee(order)
        return CostModel(
            commission_pct=self._get_commission_rate(),
            stamp_tax_pct=0.0 if _deriv else 0.0005,
            transfer_fee_pct=0.0 if _deriv else 0.00001,
            min_commission=0.0 if _deriv else 5.0).fees(
            float(value), is_sell=bool(is_sell)).total

    def _required_cash_estimate(self, order) -> float:
        """资金预检所需可用现金(不含费用,与历史口径一致):
        保证金开仓=名义额*保证金率,现金买入/超卖=全额名义额,
        平仓短缺未知时 cover 全额保守、sell 0(平仓已豁免)。"""
        _mult = _order_multiplier(order)
        if _mult is None:
            raise ValueError('合约乘数非法')
        _value = float(order.order_price) * int(order.order_quantity) * _mult
        _model = _funds_model(order)
        if _model.startswith('margin_open'):
            return _value * float(_margin_ratio_of(order) or 0)
        if _model in ('margin_close_long', 'cash_sell'):
            return 0.0
        return _value

    def _closing_entry_info(self, order, account_id):
        """平仓入场信息:返回 dict 或 None(未知)。

        entry_value=入场价*委托量*乘数,margin_amount=对应保证金
        (订单保证金率优先,缺失用持仓 metadata),restricted=
        受限卖出款(现金开空入场名义额)。持仓量不足/成本缺失/
        乘数不一致/查询失败一律 None,调用方按模式处置。
        """
        try:
            from core.trading.account_manager import AccountManager
            mgr = self.service_container.try_resolve(AccountManager) \
                if hasattr(self.service_container, 'try_resolve') else None
            if mgr is None or not hasattr(mgr, 'get_account_positions'):
                return None
            positions = mgr.get_account_positions(account_id)
            if positions is None:
                return None
            side = _side_str(order)
            want_short = side in _CLOSE_SHORT_SIDES
            from core.symbol_identity import symbols_match as _sm
            _mult = _order_multiplier(order)
            if _mult is None:
                return None
            _qty_total = 0
            _entry_num = 0.0
            _margin_num = 0.0
            _order_mr = _margin_ratio_of(order) or 0.0
            for pos in positions:
                if not _sm(getattr(pos, 'stock_code', None),
                           getattr(order, 'stock_code', None)):
                    continue
                _pat, _oat = _asset_str(pos), _asset_str(order)
                if _pat and _oat and _pat != _oat:
                    continue
                pos_side = _position_side(pos)
                if pos_side is None:
                    continue  # 方向未知不计入场量,不足则返None未评估
                if want_short != (pos_side == 'short'):
                    continue
                _q = getattr(pos, 'quantity', None)
                _c = getattr(pos, 'cost_price', None)
                if isinstance(_q, bool) or not isinstance(_q, (int, float)) \
                        or not math.isfinite(float(_q)) or float(_q) <= 0:
                    continue
                if isinstance(_c, bool) or not isinstance(_c, (int, float)) \
                        or not math.isfinite(float(_c)) or float(_c) <= 0:
                    return None  # 成本缺失入场未知,不猜
                _pmult = _position_multiplier(pos)
                if _pmult is None or abs(_pmult - _mult) > 1e-9:
                    return None
                _mr = _order_mr
                if _mr <= 0:
                    _md = getattr(pos, 'metadata', None) or {}
                    _cand = _md.get('margin_ratio') if isinstance(_md, dict) else None
                    if _cand is None:
                        _cand = getattr(pos, 'margin_ratio', None)
                    if isinstance(_cand, (int, float)) \
                            and not isinstance(_cand, bool) \
                            and math.isfinite(float(_cand)) \
                            and 0 < float(_cand) <= 1:
                        _mr = float(_cand)
                _qty_total += int(_q)
                _entry_num += float(_c) * int(_q) * _mult
                _margin_num += float(_c) * int(_q) * _mult * _mr
            if _qty_total < int(order.order_quantity) or _qty_total <= 0:
                return None
            _scale = int(order.order_quantity) / _qty_total
            return {'entry_value': _entry_num * _scale,
                    'margin_amount': _margin_num * _scale,
                    'restricted_amount': _entry_num * _scale,
                    'position_qty': _qty_total}
        except Exception as e:
            logger.warning(f"平仓入场信息查询失败: {e}")
            return None

    def _reserve_order_funds(self, order, account) -> Optional[str]:
        """按资金模型冻结预留;返回错误信息或 None。

        现金买入全额+费用;衍生品/开空保证金+费用;平仓只冻
        预计短缺(保证金+预计盈亏-费用为负的部分),不全额冻结
        名义额。旧冻结只剩小额不得跳过整单冻结:剩余不足补冻
        差额;指纹不一致先释放旧剩余再整单重冻。
        """
        side = _side_str(order)
        model = _funds_model(order)
        if model == 'cash_sell':
            return None
        if model == 'invalid':
            return "方向/保证金率非法,拒绝报单(开空须保证金率)"
        try:
            _mult = _order_multiplier(order)
            if _mult is None:
                return "合约乘数非法,拒绝按1冻结"
            _px, _qty = order.order_price, order.order_quantity
            if (isinstance(_px, bool) or not isinstance(_px, (int, float))
                    or not math.isfinite(_px) or _px <= 0
                    or isinstance(_qty, bool) or not isinstance(_qty, (int, float))
                    or not math.isfinite(_qty) or _qty <= 0
                    or float(_qty) != int(_qty)):
                return "订单价量非法,拒绝冻结报单"
            _qty = int(_qty)
            value = float(_px) * _qty * _mult
            is_sell_fee = side in _OPEN_SHORT_SIDES or side in _CLOSE_LONG_SIDES
            fees = self._fee_estimate(order, value, is_sell=is_sell_fee)
            margin_amount = 0.0
            close_info = None
            if model == 'cash_buy':
                amount = value + fees
            elif model.startswith('margin_open'):
                margin_amount = value * float(_margin_ratio_of(order) or 0)
                amount = margin_amount + fees
            else:  # 平仓:只冻预计短缺
                close_info = self._closing_entry_info(
                    order, getattr(account, 'account_id', None)
                    or getattr(order, 'account_id', None))
                if close_info is None:
                    if getattr(self, '_trading_mode', 'paper') == 'live':
                        return "实盘平仓入场成本未知,拒绝报单防保证金误结算"
                    # paper 入场未知降级:cover 全额现金模型,
                    # 衍生品 sell 按卖出款入账,均明示模型
                    if side in _CLOSE_SHORT_SIDES:
                        model = 'cash_close_fallback'
                        amount = value + fees
                    else:
                        order.metadata = {
                            **(order.metadata or {}),
                            'reserved_funds_model':
                                'cash_sell_fallback_entry_unknown',
                            'funds_model_degraded': 'entry_unknown_paper'}
                        return None
                else:
                    _est_pnl = (value - close_info['entry_value']) \
                        if side in _CLOSE_LONG_SIDES \
                        else (close_info['entry_value'] - value)
                    _est_release = close_info['margin_amount'] + _est_pnl - fees
                    amount = max(0.0, -_est_release)
                    margin_amount = close_info['margin_amount']
            _fp = {'reserved_account_id': str(getattr(account, 'account_id', '') or ''),
                   'reserved_stock_code': str(getattr(order, 'stock_code', '') or ''),
                   'reserved_side': side,
                   'reserved_order_price': float(_px),
                   'reserved_order_quantity': _qty,
                   'reserved_contract_multiplier': float(_mult),
                   'reserved_asset_type': _asset_str(order),
                   'reserved_margin_ratio': float(_margin_ratio_of(order) or 0),
                   'reserved_funds_model': model}
            if close_info is not None:
                _fp['close_entry_value'] = float(close_info['entry_value'])
                _fp['close_margin_amount'] = float(close_info['margin_amount'])
                _fp['close_restricted_amount'] = float(
                    close_info['restricted_amount'])
            _meta = dict(order.metadata or {})
            _res = _meta.get('reserved_amount')
            _rel = _meta.get('reserved_released') or 0
            _set = _meta.get('reserved_settled') or 0
            _ledger_ok = all(isinstance(_v, (int, float))
                             and not isinstance(_v, bool)
                             and math.isfinite(_v) and _v >= 0
                             for _v in (_res if _res is not None else 0, _rel, _set))
            _remaining = 0.0
            _identity_changed = False
            if _meta.get('funds_reserved_verified') is True and _ledger_ok \
                    and _res is not None:
                _remaining = max(0.0, float(_res) - float(_rel) - float(_set))
                for _k, _v in _fp.items():
                    if _k in _meta and _meta.get(_k) != _v:
                        if _k == 'reserved_stock_code':
                            from core.symbol_identity import symbols_match as _sm_r
                            if _sm_r(str(_meta.get(_k)), str(_v)):
                                continue
                        if isinstance(_v, float) and isinstance(
                                _meta.get(_k), (int, float)) \
                                and abs(float(_meta[_k]) - _v) <= 1e-6:
                            continue
                        _identity_changed = True
                        break
                if not _identity_changed and _remaining >= amount - 1e-9:
                    # 冻结足额(含平仓短缺为0)且身份一致,防重复冻结;
                    # 同步模型台账字段
                    order.metadata = {**_meta, **_fp,
                                      'reserved_margin_amount': float(margin_amount),
                                      'reserved_fee_estimate': float(fees)}
                    return None
            from core.trading.account_manager import AccountManager
            mgr = self.service_container.try_resolve(AccountManager) \
                if hasattr(self.service_container, 'try_resolve') else None
            if mgr is None or not hasattr(mgr, 'freeze_cash'):
                if getattr(self, '_trading_mode', 'paper') == 'live':
                    return "实盘资金冻结不可用, 拒绝报单"
                if amount <= 1e-9 and close_info is not None:
                    order.metadata = {**_meta, **_fp,
                                      'reserved_amount': 0.0,
                                      'reserved_margin_amount': float(margin_amount),
                                      'reserved_fee_estimate': float(fees),
                                      'funds_reserved_verified': True}
                    return None
                order.metadata = {**_meta, **_fp,
                                  'reserved_amount': float(_res or 0) if _ledger_ok else 0.0,
                                  'reserved_margin_amount': float(margin_amount),
                                  'reserved_fee_estimate': float(fees),
                                  'funds_reserved_verified': bool(_remaining > 0),
                                  'reserve_skipped': 'account_manager_unavailable_paper'}
                return None
            from core.bool_parsing import receipt_ok as _rok_r
            if _identity_changed and _remaining > 0:
                _old_acct = str(_meta.get('reserved_account_id')
                                or _fp['reserved_account_id'])
                if not hasattr(mgr, 'unfreeze_cash') or not _rok_r(
                        mgr.unfreeze_cash(_old_acct, _remaining), none_ok=False):
                    return "旧冻结释放失败,拒绝整单重冻待对账"
                _remaining = 0.0
                _meta = {**_meta, 'reserved_amount': 0.0,
                         'reserved_released': 0.0, 'reserved_settled': 0.0,
                         'margin_held_amount': 0.0,
                         'restricted_proceeds_amount': 0.0,
                         'close_settled_qty': 0, 'sell_settled_qty': 0,
                         'funds_reserved_verified': False}
                _res = _rel = _set = 0.0
            _to_freeze = amount - _remaining
            if _to_freeze > 1e-9:
                if not _rok_r(mgr.freeze_cash(account.account_id, _to_freeze),
                              none_ok=False):
                    return (f"资金冻结失败: 需要{amount:.2f}(已有{_remaining:.2f},"
                            f"补冻{_to_freeze:.2f},含预估费用{fees:.2f},模型{model})")
            if _remaining > 0 and not _identity_changed:
                order.metadata = {**_meta, **_fp,
                                  'reserved_amount': float(_res) + max(0.0, _to_freeze),
                                  'reserved_margin_amount': float(margin_amount),
                                  'reserved_fee_estimate': float(fees),
                                  'funds_reserved_verified': True}
            else:
                order.metadata = {**_meta, **_fp, 'reserved_amount': amount,
                                  'reserved_margin_amount': float(margin_amount),
                                  'reserved_fee_estimate': float(fees),
                                  'funds_reserved_verified': True,
                                  'reserved_released': 0.0,
                                  'reserved_settled': 0.0,
                                  'margin_held_amount': 0.0,
                                  'restricted_proceeds_amount': 0.0,
                                  'close_settled_qty': 0,
                                  'sell_settled_qty': 0}
            return None
        except Exception as e:
            if getattr(self, '_trading_mode', 'paper') == 'live':
                return f"实盘资金冻结异常, 拒绝报单: {e}"
            logger.warning(f"paper资金冻结异常, 跳过预留: {e}")
            return None

    def _mark_funds_pending(self, order, reason: str) -> None:
        order.metadata = {**(order.metadata or {}),
                          'funds_settlement_pending': True,
                          'reconciliation_required': True,
                          'funds_pending_reason': reason}
        try:
            if not self._persist_order(order):
                logger.error("资金待对账标记落盘失败,已登记待补写")
        except Exception as _e:
            logger.error(f"资金待对账标记落盘异常: {_e}")

    def _settle_fill_funds(self, order, fill_price, fill_quantity,
                           fill_commission, prev_filled) -> bool:
        """成交资金结算,按预留时记录的资金模型分流。

        现金买入扣冻结片付全额;保证金开仓冻结片恰结算一次
        (保证金转持仓继续冻结,费用实扣,开空卖出款入冻结受限
        不入可用);现金平多卖出款入可用;保证金平仓释放对应
        保证金只结算实际盈亏减费用;受限平空以受限款+保证金
        扣实际买回成本。部分成交按量比例切片,台账先落盘后
        动钱,重复结算幂等不双计。
        """
        try:
            if not order.account_id or order.account_id == 'default':
                self._mark_funds_pending(order, 'settle_no_account')
                return False
            from core.trading.account_manager import AccountManager
            mgr = self.service_container.try_resolve(AccountManager) \
                if hasattr(self.service_container, 'try_resolve') else None
            if mgr is None:
                self._mark_funds_pending(order, 'account_manager_unavailable')
                return False
            side = _side_str(order)
            _mult = _order_multiplier(order)
            if _mult is None:
                self._mark_funds_pending(order, 'settle_bad_multiplier')
                return False
            if isinstance(fill_commission, bool) \
                    or not isinstance(fill_commission, (int, float)) \
                    or not math.isfinite(float(fill_commission)) \
                    or float(fill_commission) < 0:
                self._mark_funds_pending(order, 'settle_bad_commission')
                return False
            fill_commission = float(fill_commission)
            value = float(fill_price) * int(fill_quantity) * _mult
            meta = dict(order.metadata or {})
            model = meta.get('reserved_funds_model') or _funds_model(order)
            # 存量订单无模型记录:cover 已全额冻结按现金模型结算,
            # 衍生品 buy 已全额冻结(远超保证金)按现金模型,
            # 不把旧冻结片误转保证金留泄漏
            if 'reserved_funds_model' not in meta:
                _res0 = meta.get('reserved_amount') or 0
                if side in _CLOSE_SHORT_SIDES and _res0:
                    model = 'cash_close_fallback'
                elif model == 'margin_open' and _res0:
                    _mr0 = float(_margin_ratio_of(order) or 0)
                    _est = float(order.order_price or 0) \
                        * int(order.order_quantity or 0) * _mult * _mr0
                    if float(_res0) > _est * 1.5 + 100:
                        model = 'cash_buy'
            if model == 'invalid':
                # 存量开空单已冻结保证金但无 margin_ratio 记录:
                # 按受限模型结算不 stranded 冻结片
                if side in _OPEN_SHORT_SIDES and (meta.get('reserved_amount') or 0):
                    model = 'margin_open_short' if _asset_str(order) in _DERIVATIVE_ASSETS \
                        else 'margin_open_short_restricted'
                else:
                    self._mark_funds_pending(order, f'settle_invalid_model:{side}')
                    return False

            def _ledger_num(key):
                _v = meta.get(key) or 0
                if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                        or not math.isfinite(float(_v)) or float(_v) < 0:
                    raise ValueError(f'台账{key}非法: {_v!r}')
                return float(_v)

            try:
                reserved = _ledger_num('reserved_amount')
                released = _ledger_num('reserved_released')
                settled = _ledger_num('reserved_settled')
            except ValueError as _ve:
                self._mark_funds_pending(order, f'settle_ledger_bad:{_ve}')
                return False
            remaining = max(0.0, reserved - released - settled)
            _oq = int(order.order_quantity)
            _target_qty = int(prev_filled) + int(fill_quantity)
            _is_final = _target_qty >= _oq

            def _slice(total):
                """本笔切片:按累计量比例,末笔取余防舍入泄漏。"""
                if _is_final:
                    return max(0.0, total - total * int(prev_filled) / max(1, _oq))
                return total * int(fill_quantity) / max(1, _oq)

            def _persist_or_rollback(new_meta, old_meta, reason):
                order.metadata = new_meta
                if self._persist_ledger(order):
                    return True
                order.metadata = old_meta
                self._mark_funds_pending(order, reason)
                return False

            # ---- 现金卖出平多:卖出款入可用(幂等量台账) ----
            if model in ('cash_sell', 'cash_sell_fallback_entry_unknown'):
                _done_qty = int(_ledger_num('sell_settled_qty'))
                if _target_qty <= _done_qty:
                    return True
                _new = {**meta, 'sell_settled_qty': _target_qty,
                        'reserved_funds_model': model}
                if not _persist_or_rollback(_new, meta,
                                            'sell_ledger_persist_failed'):
                    return False
                if hasattr(mgr, 'update_available_balance') \
                        and mgr.update_available_balance(
                            order.account_id, value - fill_commission):
                    return True
                order.metadata = meta
                self._persist_ledger(order)
                self._mark_funds_pending(order, 'update_available_balance_failed')
                return False

            # ---- 保证金平仓 / 受限平空 ----
            if model in ('margin_close_long', 'margin_close_short',
                         'restricted_close_short'):
                _done_qty = int(_ledger_num('close_settled_qty'))
                if _target_qty <= _done_qty:
                    return True
                try:
                    _entry_total = _ledger_num('close_entry_value')
                    _margin_total = _ledger_num('close_margin_amount')
                except ValueError as _ve:
                    self._mark_funds_pending(order, f'settle_ledger_bad:{_ve}')
                    return False
                if _entry_total <= 0:
                    self._mark_funds_pending(order, 'close_entry_unknown_settle')
                    return False
                _entry_slice = _slice(_entry_total)
                _margin_slice = _slice(_margin_total)
                _shortfall_slice = remaining if _is_final else min(
                    remaining, _slice(reserved))
                _new = {**meta, 'close_settled_qty': _target_qty,
                        'reserved_settled': settled + _shortfall_slice,
                        'reserved_funds_model': model}
                if not _persist_or_rollback(_new, meta,
                                            'close_ledger_persist_failed'):
                    return False
                _ok = False
                if model == 'restricted_close_short':
                    # 受限卖出款+保证金+短缺冻结扣实际买回成本
                    _release = _entry_slice + _margin_slice + _shortfall_slice
                    _ok = hasattr(mgr, 'settle_frozen_cash') and \
                        mgr.settle_frozen_cash(
                            order.account_id, _release,
                            value + fill_commission)
                else:
                    _pnl = (value - _entry_slice) \
                        if model == 'margin_close_long' \
                        else (_entry_slice - value)
                    _release = _margin_slice + _shortfall_slice
                    _delta = _pnl - fill_commission
                    if hasattr(mgr, 'settle_margin_close'):
                        _ok = mgr.settle_margin_close(
                            order.account_id, _release, _delta)
                    else:
                        _ok = True
                        if _release > 0:
                            _ok = hasattr(mgr, 'unfreeze_cash') and \
                                mgr.unfreeze_cash(order.account_id, _release)
                        if _ok and _delta != 0:
                            _ok = hasattr(mgr, 'update_available_balance') and \
                                mgr.update_available_balance(
                                    order.account_id, _delta)
                            if not _ok and _release > 0 \
                                    and hasattr(mgr, 'freeze_cash'):
                                mgr.freeze_cash(order.account_id, _release)
                if _ok:
                    return True
                order.metadata = meta
                self._persist_ledger(order)
                self._mark_funds_pending(order, 'margin_close_settle_failed')
                return False

            # ---- 现金买入 / 现金平空回退:扣冻结片付实际成本 ----
            if model in ('cash_buy', 'cash_close_fallback'):
                if remaining <= 0:
                    if reserved > 0:
                        return True
                    self._mark_funds_pending(order, 'no_reserved_amount_to_settle')
                    return False
                slice_amt = remaining if _is_final else min(
                    remaining, _slice(reserved))
                _new = {**meta, 'reserved_settled': settled + slice_amt,
                        'reserved_funds_model': model}
                if not _persist_or_rollback(_new, meta,
                                            'settle_ledger_persist_failed'):
                    return False
                if hasattr(mgr, 'settle_frozen_cash') and mgr.settle_frozen_cash(
                        order.account_id, slice_amt, value + fill_commission):
                    return True
                order.metadata = meta
                self._persist_ledger(order)
                self._mark_funds_pending(order, 'settle_frozen_cash_failed')
                return False

            # ---- 保证金开仓(多/空):冻结片恰结算一次 ----
            if model in ('margin_open', 'margin_open_short',
                         'margin_open_short_restricted'):
                if remaining <= 0:
                    if reserved > 0:
                        return True
                    self._mark_funds_pending(order, 'no_reserved_amount_to_settle')
                    return False
                slice_amt = remaining if _is_final else min(
                    remaining, _slice(reserved))
                try:
                    _margin_total = _ledger_num('reserved_margin_amount')
                    _held = _ledger_num('margin_held_amount')
                    _restricted_held = _ledger_num('restricted_proceeds_amount')
                except ValueError as _ve:
                    self._mark_funds_pending(order, f'settle_ledger_bad:{_ve}')
                    return False
                if _margin_total > 0:
                    _margin_slice = min(slice_amt, _slice(_margin_total)
                                        if not _is_final else
                                        max(0.0, _margin_total
                                            - _margin_total * int(prev_filled)
                                            / max(1, _oq)))
                else:
                    # 存量无保证金拆分:预留片扣实际费用余为保证金
                    _margin_slice = max(0.0, slice_amt - fill_commission)
                _fee_part = slice_amt - _margin_slice
                # 实际费用超预估部分从保证金扣,保证金持有相应减少
                _held_slice = max(0.0, _margin_slice
                                  - max(0.0, fill_commission - _fee_part))
                _restricted = value if model == 'margin_open_short_restricted' \
                    else 0.0
                _new = {**meta,
                        'reserved_settled': settled + slice_amt,
                        'margin_held_amount': _held + _held_slice,
                        'restricted_proceeds_amount':
                            _restricted_held + _restricted,
                        'reserved_funds_model': model}
                if not _persist_or_rollback(_new, meta,
                                            'margin_open_ledger_persist_failed'):
                    return False
                _ok = False
                _degraded = None
                if hasattr(mgr, 'settle_margin_open'):
                    _ok = mgr.settle_margin_open(
                        order.account_id, slice_amt, fill_commission,
                        _held_slice, _restricted)
                else:
                    # 旧管理器原语序列:受限款先入可用再冻结,
                    # 费用预估片结算扣实际费用,保证金留冻结
                    _ok = True
                    if _restricted > 0:
                        if hasattr(mgr, 'freeze_cash') and hasattr(
                                mgr, 'update_available_balance'):
                            _ok = mgr.update_available_balance(
                                order.account_id, _restricted)
                            if _ok:
                                _ok = mgr.freeze_cash(
                                    order.account_id, _restricted)
                                if not _ok:
                                    mgr.update_available_balance(
                                        order.account_id, -_restricted)
                        else:
                            _degraded = 'restricted_proceeds_ledger_only'
                    if _ok:
                        _settle_part = slice_amt - _held_slice
                        _ok = hasattr(mgr, 'settle_frozen_cash') and \
                            mgr.settle_frozen_cash(
                                order.account_id, _settle_part,
                                fill_commission)
                        if not _ok and _restricted > 0 \
                                and hasattr(mgr, 'freeze_cash'):
                            # 回滚受限款冻结/入账
                            if hasattr(mgr, 'unfreeze_cash'):
                                mgr.unfreeze_cash(order.account_id, _restricted)
                            mgr.update_available_balance(
                                order.account_id, -_restricted)
                if _ok:
                    if _degraded:
                        order.metadata = {**(order.metadata or {}),
                                          'funds_model_degraded': _degraded}
                        self._persist_ledger(order)
                    return True
                order.metadata = meta
                self._persist_ledger(order)
                self._mark_funds_pending(order, 'margin_open_settle_failed')
                return False

            self._mark_funds_pending(order, f'unknown_model:{model}:{side}')
            return False
        except Exception as e:
            logger.warning(f"成交资金结算失败, 待对账: {e}")
            self._mark_funds_pending(order, f'settle_exception:{e}')
            return False

    def _release_reserved_funds(self, order, fraction: float = 1.0) -> bool:
        """只释放本单预留的未释放部分; 无预留记录绝不解冻(防挪用他单冻结)。"""
        try:
            meta = order.metadata or {}
            if any(isinstance(meta.get(k), bool) for k in ('reserved_amount','reserved_released','reserved_settled')) or isinstance(fraction, bool):
                self._mark_funds_pending(order, 'reserved_bool_rejected')
                return False
            reserved = float(meta.get('reserved_amount') or 0)
            released = float(meta.get('reserved_released') or 0)
            settled = float(meta.get('reserved_settled') or 0)
            if not (math.isfinite(reserved) and math.isfinite(released) and math.isfinite(settled)
                    and reserved >= 0 and released >= 0 and settled >= 0
                    and released + settled <= reserved + 1e-9
                    and isinstance(fraction,(int,float)) and math.isfinite(float(fraction))):
                self._mark_funds_pending(order, 'reserved_amount_nonfinite')
                return False
            remaining = max(0.0, reserved - released - settled)  # 已结算片不得再解冻
            amount = remaining * max(0.0, min(1.0, fraction))
            if amount <= 0:
                return True
            if not order.account_id or order.account_id == 'default':
                self._mark_funds_pending(order, 'release_no_account')
                return False
            from core.trading.account_manager import AccountManager
            mgr = self.service_container.try_resolve(AccountManager) \
                if hasattr(self.service_container, 'try_resolve') else None
            if mgr is None or not hasattr(mgr, 'unfreeze_cash'):
                self._mark_funds_pending(order, 'unfreeze_unavailable')
                return False
            # 迭代101: 先落盘解冻台账再动钱。此前先解冻后落盘, 落盘失败
            # 重试撤单从DB重载旧released再解冻一遍, 挪用他单冻结。
            _reg = self.__dict__.setdefault('_released_ledger_registry', {})
            _reg_key = (getattr(order, 'asset_type', None), order.account_id,
                        order.order_id, round(released + amount, 6))
            if _reg_key in _reg:
                order.metadata = {**meta, 'reserved_released': released + amount}
                return True  # 本进程已解冻过同一片, 幂等不重复动钱
            order.metadata = {**meta, 'reserved_released': released + amount}
            if not self._persist_ledger(order):
                _exists = None
                try:
                    _exists = self.repository.get_order(order.order_id, order.asset_type)
                except Exception:
                    _exists = None
                if _exists is not None:
                    order.metadata = dict(meta)
                    self._mark_funds_pending(order, 'release_ledger_persist_failed')
                    return False
                # DB无此单(未落盘路径): 靠进程内登记防重复, 继续解冻
            if mgr.unfreeze_cash(order.account_id, amount):
                _reg[_reg_key] = True
                if len(_reg) > 10000:
                    _reg.pop(next(iter(_reg)), None)
                return True
            order.metadata = dict(meta)
            self._persist_ledger(order)
            self._mark_funds_pending(order, 'unfreeze_cash_failed')
            return False
        except Exception as e:
            logger.warning(f"释放预留资金失败: {e}")
            self._mark_funds_pending(order, f'unfreeze_exception:{e}')
            return False

    def _unfreeze_order_funds(self, order) -> bool:
        """撤单/终态释放未成交余量冻结。

        remaining 已扣除已结算的成交片,故全额释放 remaining;
        此前再乘未成交比例双重折扣,部分成交撤余量冻结泄漏。
        已成交保证金/受限款不在 reserved remaining 内,不误放。
        """
        try:
            account_id = getattr(order, 'account_id', None)
            if not account_id or account_id == 'default':
                _meta0 = order.metadata or {}
                if float(_meta0.get('reserved_amount') or 0) > 0:
                    self._mark_funds_pending(order, 'unfreeze_no_account')
                    return False
                return True
            ok = self._release_reserved_funds(order, fraction=1.0)
            logger.info(f"订单取消，释放预留余量: account={account_id}")
            return ok
        except Exception as e:
            logger.warning(f"解冻订单资金失败: {e}")
            self._mark_funds_pending(order, f'unfreeze_exception:{e}')
            return False

    # R238-D-001 修复: 4 链 dispose (R233 §13.4 业务核心 P0 必修 + R78 铁律 #6 幂等短路)
    def dispose(self) -> bool:
        """释放订单执行器资源; disconnect 失败保留接口引用可重试,
        全成才置 _disposed 并报释放完成。"""
        if self._disposed:
            return True
        self._disposing = True  # 先关闸拒新单,防dispose窗口报单/双报
        _failed = []
        try:
            self.retry_persist_pending()
        except Exception as e:
            _failed.append(f'persist_flush:{e}')
        if self.__dict__.get('_persist_pending_orders') or self.__dict__.get('_pending_settlements'):
            _failed.append('persist_pending_unflushed')

        for asset_type, interface in list(self._trading_interfaces.items()):
            try:
                if interface is not None and hasattr(interface, 'disconnect'):
                    if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(interface.disconnect(), none_ok=True):
                        raise RuntimeError('disconnect返回失败')
                del self._trading_interfaces[asset_type]
            except Exception as e:
                label = getattr(asset_type, 'value', asset_type)
                _failed.append(str(label))
                logger.warning(f"{label} 交易接口释放失败(保留引用可重试): {e}")

        if self.trading_interface is not None and hasattr(self.trading_interface, 'disconnect'):
            try:
                if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(self.trading_interface.disconnect(), none_ok=True):
                    raise RuntimeError('disconnect返回失败')
                self.trading_interface = None
            except Exception as e:
                _failed.append('default')
                logger.warning(f"默认交易接口释放失败(保留引用可重试): {e}")
        elif self.trading_interface is not None:
            self.trading_interface = None

        for _acct, _iface in list(getattr(self,'_account_interface_cache',{}).items()):
            try:
                if _iface is not None and hasattr(_iface,'disconnect') and not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(_iface.disconnect(), none_ok=True):
                    raise RuntimeError('disconnect返回失败')
                del self._account_interface_cache[_acct]
            except Exception as e:
                _failed.append(f'account:{_acct}')
                logger.warning(f"账户接口释放失败(保留可重试): {_acct} {e}")
        if _failed:
            logger.error(f"订单执行器释放未完成,失败接口: {_failed}")
            return False
        self._account_interface_cache.clear()
        self._interface_health.clear()
        self._interface_failover_map.clear()
        self.repository = None
        self._disposed = True
        logger.info("订单执行器资源已释放")
        return True

