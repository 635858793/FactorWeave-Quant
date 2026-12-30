"""
订单验证器

负责订单有效性验证
"""

from loguru import logger
from datetime import datetime, time
from typing import Dict, Any, Optional
from dataclasses import dataclass

from core.trading.order_models import Order, OrderRequest, OrderType, OrderCategory, OrderStatus
from core.containers import ServiceContainer
from core.events import EventBus
from core.plugin_types import AssetType


@dataclass
class ValidationResult:
    """验证结果"""
    passed: bool
    message: str = ""
    error_code: Optional[str] = None
    details: Dict[str, Any] = None

    def __post_init__(self):
        if self.details is None:
            self.details = {}


class OrderValidator:
    """订单验证器"""

    def __init__(self, service_container: ServiceContainer, event_bus: EventBus):
        self.service_container = service_container
        self.event_bus = event_bus

        self._config = self._load_config()
        logger.info("订单验证器初始化完成")

    def _load_config(self) -> Dict[str, Any]:
        """加载配置"""
        return {
            'min_order_quantity': 100,
            'max_order_quantity': 1000000,
            'min_order_price': 0.01,
            'max_order_price': 1000000.0,
            'trading_hours': {
                'start': time(9, 30),
                'end': time(15, 0)
            },
            # 限额单源 core.quant_rules.RISK_LIMITS['live'] (批次7)
            'max_position_ratio': None,
            'max_daily_loss_ratio': None,
            'max_order_value_ratio': None,
            'live_mode': False,
            'validate_order_value': True,  # L8 仓位限额默认开启
            'validate_daily_loss': True
        }

    def validate_order_request(self, request: OrderRequest) -> ValidationResult:
        """验证订单请求"""
        try:
            # 1. 基础参数验证
            result = self._validate_basic_params(request)
            if not result.passed:
                return result

            # 2. 交易时间验证（可选，可配置）
            if self._config.get('validate_trading_time', False):
                result = self._validate_trading_time()
                if not result.passed:
                    return result

            # 3. 订单价值限制验证（可选，可配置）
            if self._config.get('validate_order_value', True):
                result = self._validate_order_value_limit(request)
                if not result.passed:
                    return result

            # 4. 单日最大亏损熔断 (R269-D1, 默认开启)
            if self._config.get('validate_daily_loss', True):
                result = self._validate_daily_loss_limit(request)
                if not result.passed:
                    return result

            logger.info(f"订单请求验证通过: {request.stock_code} {request.order_type.value}")
            return ValidationResult(passed=True)

        except Exception as e:
            logger.error(f"订单请求验证失败: {e}")
            return ValidationResult(
                passed=False,
                message=f"验证过程发生错误: {str(e)}",
                error_code="VALIDATION_ERROR"
            )

    def validate_order(self, order: Order) -> ValidationResult:
        """验证订单"""
        try:
            # 1. 基础参数验证
            result = self._validate_order_basic_params(order)
            if not result.passed:
                return result

            # 2. 订单状态验证
            result = self._validate_order_status(order)
            if not result.passed:
                return result

            # 3. 根据资产类型进行特定验证
            if order.asset_type == AssetType.FUTURES:
                result = self._validate_futures_order(order)
            elif order.asset_type == AssetType.OPTION:
                result = self._validate_option_order(order)
            elif order.asset_type in [AssetType.STOCK_A, AssetType.STOCK_B, AssetType.STOCK_H, 
                                    AssetType.STOCK_US, AssetType.STOCK_HK]:
                result = self._validate_stock_order(order)
            else:
                # 其他资产类型暂时通过基础验证
                logger.debug(f"资产类型 {order.asset_type.value} 暂时只进行基础验证")
                result = ValidationResult(passed=True)

            if not result.passed:
                return result

            # L8 提交时复检仓位+日亏损 (创建后亏损扩大/绕过create直调
            # submit 均须熔断; 平仓豁免在各检查内处理)
            try:
                from core.trading.order_models import OrderRequest
                _req = OrderRequest(
                    strategy_id=getattr(order, 'strategy_id', '') or '',
                    asset_type=order.asset_type, stock_code=order.stock_code,
                    order_type=order.order_type, order_category=order.order_category,
                    order_price=order.order_price, order_quantity=order.order_quantity,
                    account_id=getattr(order, 'account_id', 'default'),
                    metadata=dict(getattr(order, 'metadata', None) or {}))
                if self._config.get('validate_order_value', True):
                    result = self._validate_order_value_limit(_req)
                    if not result.passed:
                        return result
                if self._config.get('validate_daily_loss', True):
                    result = self._validate_daily_loss_limit(_req)
                    if not result.passed:
                        return result
            except Exception as e:
                if self._is_live(order):
                    return ValidationResult(passed=False,
                        message=f"实盘提交复检异常, 拒绝: {e}",
                        error_code="SUBMIT_RECHECK_FAILED")
                logger.warning(f"paper提交复检异常, 降级放行: {e}")

            logger.info(f"订单验证通过: {order.order_id} ({order.asset_type.value})")
            return ValidationResult(passed=True)

        except Exception as e:
            logger.error(f"订单验证失败: {e}")
            return ValidationResult(
                passed=False,
                message=f"验证过程发生错误: {str(e)}",
                error_code="VALIDATION_ERROR"
            )

    def _validate_basic_params(self, request: OrderRequest) -> ValidationResult:
        """验证基础参数"""
        # 验证订单数量
        if request.order_quantity < self._config['min_order_quantity']:
            return ValidationResult(
                passed=False,
                message=f"订单数量 {request.order_quantity} 小于最小值 {self._config['min_order_quantity']}",
                error_code="INVALID_QUANTITY",
                details={'min_quantity': self._config['min_order_quantity']}
            )

        if request.order_quantity > self._config['max_order_quantity']:
            return ValidationResult(
                passed=False,
                message=f"订单数量 {request.order_quantity} 超过最大值 {self._config['max_order_quantity']}",
                error_code="INVALID_QUANTITY",
                details={'max_quantity': self._config['max_order_quantity']}
            )

        # 验证订单价格
        if request.order_price < self._config['min_order_price']:
            return ValidationResult(
                passed=False,
                message=f"订单价格 {request.order_price} 小于最小值 {self._config['min_order_price']}",
                error_code="INVALID_PRICE",
                details={'min_price': self._config['min_order_price']}
            )

        if request.order_price > self._config['max_order_price']:
            return ValidationResult(
                passed=False,
                message=f"订单价格 {request.order_price} 超过最大值 {self._config['max_order_price']}",
                error_code="INVALID_PRICE",
                details={'max_price': self._config['max_order_price']}
            )

        # 验证止损价格
        if request.order_category in [OrderCategory.STOP, OrderCategory.STOP_LIMIT]:
            if request.stop_price is None:
                return ValidationResult(
                    passed=False,
                    message="止损订单必须指定止损价格",
                    error_code="MISSING_STOP_PRICE"
                )

            if request.stop_price <= 0:
                return ValidationResult(
                    passed=False,
                    message=f"止损价格 {request.stop_price} 必须大于0",
                    error_code="INVALID_STOP_PRICE"
                )

        return ValidationResult(passed=True)

    def _validate_order_basic_params(self, order: Order) -> ValidationResult:
        """验证订单基础参数"""
        # 验证订单数量
        if order.order_quantity <= 0:
            return ValidationResult(
                passed=False,
                message=f"订单数量必须大于0",
                error_code="INVALID_QUANTITY"
            )

        # 验证订单价格
        if order.order_price <= 0:
            return ValidationResult(
                passed=False,
                message=f"订单价格必须大于0",
                error_code="INVALID_PRICE"
            )

        # 验证已成交数量
        if order.filled_quantity < 0:
            return ValidationResult(
                passed=False,
                message=f"已成交数量不能为负数",
                error_code="INVALID_FILLED_QUANTITY"
            )

        if order.filled_quantity > order.order_quantity:
            return ValidationResult(
                passed=False,
                message=f"已成交数量 {order.filled_quantity} 超过订单数量 {order.order_quantity}",
                error_code="INVALID_FILLED_QUANTITY"
            )

        return ValidationResult(passed=True)

    def _validate_trading_time(self) -> ValidationResult:
        """验证交易时间"""
        from core.quant_rules import market_now
        now = market_now().time()  # 上海时区, 本机在海外不错位
        start_time = self._config['trading_hours']['start']
        end_time = self._config['trading_hours']['end']

        if not (start_time <= now <= end_time):
            return ValidationResult(
                passed=False,
                message=f"当前时间 {now} 不在交易时间内 ({start_time} - {end_time})",
                error_code="INVALID_TRADING_TIME",
                details={'trading_hours': f"{start_time} - {end_time}"}
            )

        return ValidationResult(passed=True)

    def _is_live(self, request) -> bool:
        meta = getattr(request, 'metadata', None) or {}
        return bool(self._config.get('live_mode')
                    or meta.get('trading_mode') == 'live'
                    or meta.get('live_mode'))

    def _account_manager(self):
        if not self.service_container:
            return None
        try:
            from core.trading.account_manager import AccountManager
            mgr = self.service_container.try_resolve(AccountManager)
            if mgr is not None:
                return mgr
        except Exception:
            pass
        try:
            return self.service_container.get_service('account_manager')
        except Exception:
            return None

    def _effective_closing(self, request, account_manager=None) -> bool:
        """sell/cover 且量<=可用持仓才算平仓; 超卖是开空不豁免。"""
        from core.quant_rules import is_closing_order
        if not is_closing_order(getattr(request, 'order_type', None)):
            return False
        mgr = account_manager or self._account_manager()
        if mgr is None or not getattr(request, 'account_id', None) \
                or request.account_id == 'default':
            # 无法核验持仓: paper 按平仓豁免(执行器通道再核验),
            # live 不豁免 (fail-closed)
            return not self._is_live(request)
        try:
            positions = mgr.get_account_positions(request.account_id) or []
        except Exception:
            return not self._is_live(request)
        side = str(getattr(request.order_type, 'value', request.order_type)).lower()
        want_short = side == 'cover'
        for pos in positions:
            if getattr(pos, 'stock_code', None) != request.stock_code:
                continue
            pos_side = str(getattr(getattr(pos, 'side', None), 'value',
                                   getattr(pos, 'side', 'long'))).lower()
            if want_short != (pos_side == 'short'):
                continue
            avail = getattr(pos, 'available_quantity', None)
            if avail is None:
                # 可用量未知:live 不假设全可卖(fail-closed),paper 保留旧口径
                avail = 0 if self._is_live(request) else getattr(pos, 'quantity', 0)
            return request.order_quantity <= int(avail or 0)
        return False

    def _validate_order_value_limit(self, request: OrderRequest) -> ValidationResult:
        """投后权重检查: 分母总资产(含现金), 单股+总仓单源限额 (批次7)。

        旧版: 分母可用资金、available_fund 字段不存在恒 inf、账户
        不可用/异常一律放行 (fail-open)。现: 平仓豁免; 开仓核验
        不可用即拒绝 (本检查被显式开启时)。
        """
        from core.quant_rules import risk_limits
        lim = risk_limits('live')
        if self._effective_closing(request):
            return ValidationResult(passed=True)
        def _unavail(msg, code):
            if self._is_live(request):
                return ValidationResult(passed=False, message=msg, error_code=code)
            return ValidationResult(passed=True,
                details={'warning': f'{msg} (paper降级放行, 未核验仓位限额)'})
        try:
            account_manager = self._account_manager()
            if account_manager is None:
                return _unavail("账户管理器不可用, 无法核验仓位限额",
                    "ACCOUNT_MANAGER_UNAVAILABLE")
            account_id = getattr(request, 'account_id', None)
            if not account_id or account_id == 'default':
                return _unavail("订单账户未指定, 禁止猜账户核验仓位",
                    "ACCOUNT_NOT_SPECIFIED")
            account = account_manager.get_account(account_id)
            if account is None:
                return _unavail(f"账户不存在: {account_id}", "ACCOUNT_NOT_FOUND")
            total_assets = float(getattr(account, 'total_assets', 0) or 0)
            if total_assets <= 0:
                total_assets = (float(getattr(account, 'balance', 0) or 0)
                                + float(getattr(account, 'market_value', 0) or 0))
            if total_assets <= 0:
                return _unavail("账户总资产未知/为零, 无法核验仓位限额",
                    "TOTAL_ASSETS_UNKNOWN")
            order_value = request.order_price * request.order_quantity
            side = str(getattr(request.order_type, 'value', request.order_type)).lower()
            delta = -order_value if side == 'short' else order_value
            positions = account_manager.get_account_positions(account_id) or []

            def _signed(pos):
                v = float(getattr(pos, 'market_value', 0) or 0)
                if not v:
                    v = float(getattr(pos, 'quantity', 0) or 0) * float(
                        getattr(pos, 'current_price', 0) or getattr(pos, 'open_price', 0) or 0)
                pos_side = str(getattr(getattr(pos, 'side', None), 'value',
                                       getattr(pos, 'side', 'long'))).lower()
                return -abs(v) if pos_side == 'short' else abs(v)

            # L10 同股持仓量非零但市值/价全0: 未知不得隐形放行
            if any(getattr(pos, 'stock_code', None) == request.stock_code
                   and float(getattr(pos, 'quantity', 0) or 0) != 0
                   and _signed(pos) == 0 for pos in positions):
                return _unavail("同股持仓价格未知(价0), 无法核验仓位限额",
                                "POSITION_PRICE_UNKNOWN")
            # L10 在途委托未成交余量计入(卖单不抵扣)
            _pend_single = _pend_total = 0.0
            try:
                from core.trading.order_repository import OrderRepository
                _repo = (self.service_container.try_resolve(OrderRepository)
                         if self.service_container else None)
                if _repo is not None:
                    for _o in _repo.get_active_orders(account_id) or []:
                        _st = str(getattr(_o.order_status, 'value',
                                          _o.order_status)).lower()
                        if _st not in ('submitted', 'partially_filled'):
                            continue
                        _sd = str(getattr(_o.order_type, 'value',
                                          _o.order_type)).lower()
                        if _sd in ('sell', 'cover', 'close', 'close_long',
                                   'close_short', 'reduce'):
                            continue
                        _rem = (int(_o.order_quantity or 0)
                                - int(_o.filled_quantity or 0))
                        if _rem <= 0 or not _o.order_price:
                            continue
                        _v = _rem * float(_o.order_price)
                        if _sd == 'short':
                            _v = -_v
                        _pend_total += abs(_v)
                        if _o.stock_code == request.stock_code:
                            _pend_single += _v
            except Exception as _e:
                logger.warning(f"在途敞口核验失败: {_e}")
                return _unavail("在途委托核验失败, 无法核验仓位限额",
                                "PENDING_ORDERS_UNKNOWN")
            existing_single = sum(_signed(pos) for pos in positions
                                  if getattr(pos, 'stock_code', None) == request.stock_code) + _pend_single
            post_single_ratio = abs(existing_single + delta) / total_assets
            max_single = self._config.get('max_position_ratio') or lim['max_single_position_ratio']
            if post_single_ratio > max_single:
                return ValidationResult(
                    passed=False,
                    message=(f"投后单股仓位 {post_single_ratio:.2%} 超过限额 "
                             f"{max_single:.0%} (分母总资产)"),
                    error_code="POSITION_VALUE_EXCEEDS_LIMIT",
                    details={'post_single_ratio': post_single_ratio,
                             'max_single_position_ratio': max_single,
                             'total_assets': total_assets})
            post_total_ratio = (sum(abs(_signed(pos)) for pos in positions)
                                + _pend_total + order_value) / total_assets
            if post_total_ratio > lim['max_total_position_ratio']:
                return ValidationResult(
                    passed=False,
                    message=(f"投后总仓位 {post_total_ratio:.2%} 超过限额 "
                             f"{lim['max_total_position_ratio']:.0%}"),
                    error_code="TOTAL_POSITION_EXCEEDS_LIMIT",
                    details={'post_total_ratio': post_total_ratio,
                             'total_assets': total_assets})
            return ValidationResult(passed=True)
        except Exception as e:
            logger.error(f"订单价值验证失败: {e}")
            return ValidationResult(
                passed=False, message=f"仓位限额核验异常, 拒绝开仓: {e}",
                error_code="ORDER_VALUE_CHECK_FAILED")

    @staticmethod
    def _realized_pnl_today(orders, start_of_day):
        """已实现盈亏(成本结转): 全历史成交建平均成本账, 只计今日平仓。

        旧版 Σ卖出全额-Σ买入全额: 当日买入记 -全额亏损、卖出记
        +全额盈利, 熔断口径完全反了。现: 买入只结转成本不计盈亏,
        卖出 realized=收入-结转成本-费; 开空同理, 平空 realized=
        (开仓价-平仓价)*量-费。卖量超过账面持仓(历史缺失)标 unknown。
        返回 (realized_today, unknown_cost: bool)。
        """
        long_book = {}   # code -> [qty, avg_cost]
        short_book = {}
        realized = 0.0
        unknown = False
        for order in sorted(orders, key=lambda o: getattr(o, 'create_time', None) or start_of_day):
            side = getattr(order, 'order_type', None)
            side = str(getattr(side, 'value', side)).lower()
            code = getattr(order, 'stock_code', '')
            qty = float(getattr(order, 'filled_quantity', 0) or 0)
            price = float(getattr(order, 'filled_price', 0) or 0)
            commission = float(getattr(order, 'commission', 0) or 0)
            if qty <= 0 or price <= 0:
                continue
            when = getattr(order, 'create_time', None)
            is_today = when is not None and when >= start_of_day
            if side == 'buy':
                book = long_book.setdefault(code, [0.0, 0.0])
                total_cost = book[0] * book[1] + qty * price + commission
                book[0] += qty
                book[1] = total_cost / book[0] if book[0] else 0.0
            elif side == 'short':
                book = short_book.setdefault(code, [0.0, 0.0])
                total_entry = book[0] * book[1] + qty * price - commission
                book[0] += qty
                book[1] = total_entry / book[0] if book[0] else 0.0
            elif side == 'sell':
                book = long_book.get(code, [0.0, 0.0])
                if qty > book[0] + 1e-9:
                    unknown = True
                    matched = book[0]
                else:
                    matched = qty
                if is_today and matched > 0:
                    realized += matched * price - matched * book[1] - commission
                book[0] = max(0.0, book[0] - qty)
                if book[0] == 0:
                    book[1] = 0.0
                long_book[code] = book
            elif side == 'cover':
                book = short_book.get(code, [0.0, 0.0])
                if qty > book[0] + 1e-9:
                    unknown = True
                    matched = book[0]
                else:
                    matched = qty
                if is_today and matched > 0:
                    realized += matched * book[1] - matched * price - commission
                book[0] = max(0.0, book[0] - qty)
                if book[0] == 0:
                    book[1] = 0.0
                short_book[code] = book
        return realized, unknown

    def _validate_daily_loss_limit(self, request: OrderRequest) -> ValidationResult:
        """单日亏损熔断 (批次7 重写口径)。

        PnL 两口径: 账户有日初权益 (metadata.day_start_equity) 时用
        权益变化 (含浮盈); 否则用已实现成本结转。平仓永不拦截。
        live 核验不可用 (账户缺失/总资产未知/成本历史缺失/异常)
        一律 fail-closed 拒绝开仓; paper 降级放行但 details 明示。
        """
        from core.quant_rules import risk_limits
        live = self._is_live(request)
        try:
            if self._effective_closing(request):
                return ValidationResult(passed=True)
            threshold = self._config.get('max_daily_loss_ratio') \
                or risk_limits('live')['max_daily_loss_ratio']
            if not threshold or threshold <= 0:
                return ValidationResult(passed=True)

            def _unavailable(msg, code):
                if live:
                    return ValidationResult(passed=False, message=msg, error_code=code)
                return ValidationResult(
                    passed=True, details={'warning': f'{msg} (paper降级放行, 未核验单日亏损)'})

            if request.account_id in (None, '', 'default'):
                return _unavailable("订单账户未指定, 无法核验单日亏损", "ACCOUNT_NOT_SPECIFIED")
            account_manager = self._account_manager()
            account = account_manager.get_account(request.account_id) if account_manager else None
            if not account:
                return _unavailable(f"账户不存在/管理器不可用: {request.account_id}",
                                    "ACCOUNT_NOT_FOUND")
            total_assets = float(getattr(account, 'total_assets', 0) or 0)
            if total_assets <= 0:
                total_assets = (float(getattr(account, 'balance', 0) or 0)
                                + float(getattr(account, 'market_value', 0) or 0))
            if total_assets <= 0:
                return _unavailable("账户总资产未知/为零, 无法核验单日亏损",
                                    "TOTAL_ASSETS_UNKNOWN")

            meta = getattr(account, 'metadata', None) or {}
            day_start = meta.get('day_start_equity') or meta.get('prev_total_assets')
            if day_start:
                daily_pnl = total_assets - float(day_start)
                pnl_source = 'equity_change'
                unknown_cost = False
                filled_count = 0
            else:
                from core.trading.order_repository import OrderRepository
                from core.trading.order_models import OrderQuery
                repo = self.service_container.try_resolve(OrderRepository) \
                    if self.service_container else None
                if not repo:
                    repo = OrderRepository(self.service_container, self.event_bus)
                from core.quant_rules import market_now
                now = market_now().replace(tzinfo=None)
                start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
                # 全历史已成交建成本账 (成本结转), 只计今日平仓盈亏
                orders = repo.query_orders(OrderQuery(
                    account_id=request.account_id,
                    order_statuses=[OrderStatus.FILLED],
                    start_time=None, end_time=now,
                ), raise_on_error=True)
                daily_pnl, unknown_cost = self._realized_pnl_today(orders, start_of_day)
                pnl_source = 'realized_cost_carryover'
                filled_count = len(orders)
                if unknown_cost:
                    return _unavailable("平仓成本历史缺失, 单日已实现盈亏不可核验",
                                        "PNL_COST_UNKNOWN")

            if daily_pnl >= 0:
                return ValidationResult(passed=True, details={
                    'daily_pnl': daily_pnl, 'pnl_source': pnl_source})
            _denom = float(day_start) if day_start else total_assets
            loss_ratio = abs(daily_pnl) / _denom if _denom > 0 else 1.0
            if loss_ratio > threshold:
                logger.warning(
                    f"单日亏损熔断: 账户{request.account_id} 当日盈亏 {daily_pnl:.2f} "
                    f"({pnl_source}) 占总资产 {loss_ratio:.2%} > 阈值 {threshold:.2%}, 拒绝开仓")
                return ValidationResult(
                    passed=False,
                    message=f"单日亏损超过熔断阈值({threshold:.0%}), 已停止开仓(平仓豁免)",
                    error_code="DAILY_LOSS_LIMIT_EXCEEDED",
                    details={'daily_pnl': daily_pnl, 'realized_pnl': daily_pnl, 'loss_ratio': loss_ratio,
                             'threshold': threshold, 'pnl_source': pnl_source,
                             'filled_orders': filled_count},
                )
            return ValidationResult(passed=True, details={
                'daily_pnl': daily_pnl, 'pnl_source': pnl_source})
        except Exception as e:
            if live:
                logger.critical(f"单日亏损熔断检查异常, live拒绝开仓: {e}")
                return ValidationResult(
                    passed=False, message=f"单日亏损核验异常, 拒绝开仓: {e}",
                    error_code="DAILY_LOSS_CHECK_FAILED")
            logger.warning(f"单日亏损熔断检查异常, paper降级放行(未核验): {e}")
            return ValidationResult(passed=True, details={
                'warning': f'单日亏损未核验(paper降级): {e}'})

    def _validate_order_status(self, order: Order) -> ValidationResult:
        """验证订单状态"""
        # 验证已完成订单不能修改
        if order.is_completed:
            return ValidationResult(
                passed=False,
                message=f"订单 {order.order_id} 已完成，不能修改",
                error_code="ORDER_COMPLETED"
            )

        return ValidationResult(passed=True)

    def update_config(self, config: Dict[str, Any]):
        """更新配置"""
        self._config.update(config)
        logger.info(f"订单验证器配置已更新: {config}")

    def _validate_futures_order(self, order: Order) -> ValidationResult:
        """验证期货订单"""
        try:
            # 验证保证金比例
            if order.margin_ratio < 0 or order.margin_ratio > 1:
                return ValidationResult(
                    passed=False,
                    message=f"保证金比例 {order.margin_ratio} 必须在0到1之间",
                    error_code="INVALID_MARGIN_RATIO",
                    details={'margin_ratio': order.margin_ratio}
                )

            # 验证合约乘数
            if order.contract_multiplier <= 0:
                return ValidationResult(
                    passed=False,
                    message=f"合约乘数 {order.contract_multiplier} 必须大于0",
                    error_code="INVALID_CONTRACT_MULTIPLIER",
                    details={'contract_multiplier': order.contract_multiplier}
                )

            logger.debug(f"期货订单验证通过: {order.order_id}")
            return ValidationResult(passed=True)

        except Exception as e:
            logger.error(f"期货订单验证失败: {e}")
            return ValidationResult(
                passed=False,
                message=f"期货订单验证失败: {str(e)}",
                error_code="FUTURES_VALIDATION_ERROR"
            )

    def _validate_option_order(self, order: Order) -> ValidationResult:
        """验证期权订单"""
        try:
            # 验证行权价
            if not order.strike_price or order.strike_price <= 0:
                return ValidationResult(
                    passed=False,
                    message=f"期权必须有行权价，当前行权价: {order.strike_price}",
                    error_code="MISSING_STRIKE_PRICE",
                    details={'strike_price': order.strike_price}
                )

            # 验证到期日
            if not order.expiry_date:
                return ValidationResult(
                    passed=False,
                    message="期权必须有到期日",
                    error_code="MISSING_EXPIRY_DATE"
                )

            # 验证到期日是否在未来
            if order.expiry_date <= datetime.now():
                return ValidationResult(
                    passed=False,
                    message=f"期权到期日 {order.expiry_date} 必须在未来",
                    error_code="INVALID_EXPIRY_DATE",
                    details={'expiry_date': order.expiry_date}
                )

            # 验证期权类型
            if order.option_type not in ["CALL", "PUT"]:
                return ValidationResult(
                    passed=False,
                    message=f"期权类型必须是CALL或PUT，当前类型: {order.option_type}",
                    error_code="INVALID_OPTION_TYPE",
                    details={'option_type': order.option_type}
                )

            logger.debug(f"期权订单验证通过: {order.order_id}")
            return ValidationResult(passed=True)

        except Exception as e:
            logger.error(f"期权订单验证失败: {e}")
            return ValidationResult(
                passed=False,
                message=f"期权订单验证失败: {str(e)}",
                error_code="OPTION_VALIDATION_ERROR"
            )

    def _validate_stock_order(self, order: Order) -> ValidationResult:
        """验证股票订单"""
        try:
            # 股票订单的额外验证
            # 验证订单数量是否为100的整数倍（A股最小交易单位）
            from core.quant_rules import is_closing_order as _is_closing
            if (order.asset_type == AssetType.STOCK_A
                    and not _is_closing(getattr(order, 'order_type', None))):
                _code = str(getattr(order, 'stock_code', '') or '')
                _qty = order.order_quantity
                # 科创板单笔>=200股、超过后以1股递增; 北交所>=100股1股递增;
                # 其余A股100整数倍 (此前一刀切: 688买100放行、201误拒)
                if _code.startswith(('688', '689')):
                    _bad = _qty < 200
                    _msg = f"科创板订单数量 {_qty} 不得低于200股"
                elif _code.startswith(('4', '8', '920')):
                    _bad = _qty < 100
                    _msg = f"北交所订单数量 {_qty} 不得低于100股"
                else:
                    _bad = _qty % 100 != 0
                    _msg = f"A股订单数量 {_qty} 必须是100的整数倍"
                if _bad:
                    return ValidationResult(
                        passed=False, message=_msg,
                        error_code="INVALID_QUANTITY",
                        details={'order_quantity': _qty})

            logger.debug(f"股票订单验证通过: {order.order_id}")
            return ValidationResult(passed=True)

        except Exception as e:
            logger.error(f"股票订单验证失败: {e}")
            return ValidationResult(
                passed=False,
                message=f"股票订单验证失败: {str(e)}",
                error_code="STOCK_VALIDATION_ERROR"
            )
