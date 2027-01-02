"""
订单服务

负责订单生命周期管理
"""

from loguru import logger
from datetime import datetime
from typing import List, Optional, Dict, Any
from uuid import uuid4
import threading

from core.trading.order_models import (
    Order, OrderRequest, OrderQuery, OrderType, OrderStatus, OrderCategory,
    strip_internal_order_metadata
)
from core.trading.order_validator import OrderValidator, ValidationResult
from core.trading.order_repository import OrderRepository, get_order_repository
from core.trading.order_executor import OrderExecutor, ExecutionResult
from core.trading.trading_types import ExecutionStatus
from core.trading.order_monitor import OrderMonitor
from core.trading.order_analyzer import OrderAnalyzer
from core.containers import ServiceContainer
from core.events import EventBus


class OrderService:
    """订单服务"""

    # R237-P1 修复: 类级默认 _disposed (R235-D 标杆模式, 防御 __new__ 绕过 __init__ 的场景)
    _disposed = False

    @property
    def last_query_error(self):
        return getattr(getattr(self, '_tls', None), 'last_query_error', None)

    @last_query_error.setter
    def last_query_error(self, value):
        if not hasattr(self, '_tls'):
            self._tls = threading.local()
        self._tls.last_query_error = value

    def __init__(self, service_container: ServiceContainer, event_bus: EventBus):
        # R237-P1 修复: _disposed 标志 (R78 铁律 #6 幂等短路 + R233 §13.4 dispose 链)
        self._disposed = False
        self.service_container = service_container
        self.event_bus = event_bus

        self.validator: OrderValidator = None
        self.repository: OrderRepository = None
        self.executor: OrderExecutor = None
        self.monitor: OrderMonitor = None
        self.last_check_error = None
        self.last_active_orders_error = None
        self.last_batch_create_error = None
        self._tls = threading.local()
        self.last_query_error = None  # 查询簇失败标记(线程隔离): []/None/{} 不得冒充真空
        self.analyzer: OrderAnalyzer = None

        # 并发控制：订单级别锁
        self._order_locks: Dict[str, threading.Lock] = {}
        self._lock_manager_lock = threading.Lock()
        # 批次4 幂等: (account_id, client_order_id) -> order_id 内存注册表,
        # 落盘侧 client_order_id 存 metadata, 重启后扫描账户订单兜底
        from collections import OrderedDict as _OD
        self._client_order_registry = _OD()  # 有界LRU,淘汰靠落盘扫描兜底

        self._initialize()

        # 订阅订单终态事件，用于清理资源
        self.event_bus.subscribe('order_terminal_state', self._on_order_terminal_state)

        # 订阅订单验证失败事件，用于统一错误记录
        self.event_bus.subscribe('order_validation_failed', self._on_order_validation_failed)

        logger.info("订单服务初始化完成")

    def _publish_safe(self, event_name, **kwargs):
        """业务已提交后的通知发布:异常只记标记,不翻转成败防重试双写/双下单。"""
        try:
            receipt = self.event_bus.publish(event_name, **kwargs)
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
        self.validator = OrderValidator(self.service_container, self.event_bus)
        # R255-P2: 共用模块级单例, 保证 OrderCache 一致性
        self.repository = get_order_repository(self.service_container, self.event_bus)
        # R256-P0: 复用容器单例 (connect_ctp_account 注入的目标), 消除双实例割裂
        try:
            self.executor = self.service_container.try_resolve(OrderExecutor) or OrderExecutor(self.service_container, self.event_bus)
        except Exception:
            self.executor = OrderExecutor(self.service_container, self.event_bus)
        try:
            self.validator.set_executor(self.executor)
            self.last_validator_inject_error = None
        except Exception as e:
            self.last_validator_inject_error = str(e)
            logger.error(f"validator注入executor失败,is_live判定可能降级: {e}")
        self.monitor = OrderMonitor(self.service_container, self.event_bus)
        self.analyzer = OrderAnalyzer(self.service_container, self.event_bus)

    def _get_order_lock(self, order_id: str) -> threading.RLock:
        """订单级条带锁(迭代102): RLock可重入;原per-order锁表持锁摘除
        后新进入者拿新锁并发进临界区,且锁表无界。256条带同单同锁。"""
        stripes = self.__dict__.get('_order_lock_stripes')
        if stripes is None:
            with self._lock_manager_lock:
                stripes = self.__dict__.setdefault(
                    '_order_lock_stripes',
                    [threading.RLock() for _ in range(256)])
        return stripes[hash(str(order_id)) % len(stripes)]

    def _cleanup_order_lock(self, order_id: str):
        """条带锁无需清理(迭代102);保留接口兼容。"""
        return None

    @staticmethod
    def _payload_fingerprint(obj) -> tuple:
        """幂等载荷指纹:同 client_order_id 换载荷(买卖/代码/量/价/
        类别/止损价任一不同)是冲突,不得静默返回原单冒充命中。"""
        from decimal import Decimal, InvalidOperation
        def _num(v):
            if v is None:
                return None
            try:
                return str(Decimal(str(v)).normalize())
            except (InvalidOperation, ValueError):
                return str(v)
        def _enum(v):
            return getattr(v, 'value', v)
        return (str(getattr(obj, 'strategy_id', '') or ''),
                str(getattr(obj, 'user_id', '') or ''),
                str(getattr(obj, 'stock_code', '')),
                str(_enum(getattr(obj, 'order_type', None))),
                str(_enum(getattr(obj, 'order_category', None))),
                str(_enum(getattr(obj, 'asset_type', None))),
                int(getattr(obj, 'order_quantity', 0) or 0),
                _num(getattr(obj, 'order_price', None)),
                _num(getattr(obj, 'stop_price', None)),
                str(getattr(obj, 'account_id', '') or ''),
                _num(getattr(obj, 'contract_multiplier', None)),
                _num(getattr(obj, 'margin_ratio', None)),
                _num(getattr(obj, 'strike_price', None)),
                str(getattr(obj, 'expiry_date', '') or ''),
                str(_enum(getattr(obj, 'option_type', None)) or ''))

    @staticmethod
    def _strategy_still_enabled(strategy_manager, request) -> bool:
        sid = getattr(request, 'strategy_id', None)
        if sid in (None, '', 'default', 'manual', 'emergency_liquidation'):
            return True
        if strategy_manager is None:
            logger.error("StrategyManager不可用, 幂等命中拒绝返回防绕过治理")
            return False
        _s = strategy_manager.get_strategy(sid, owner_id=getattr(request, 'user_id', None))
        if _s is None or not __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(getattr(_s, 'enabled', False)):
            logger.error(f"策略不存在/已禁用, 幂等命中拒绝复活: {sid}")
            return False
        return True

    def _remember_client_order(self, key, order_id, cap=50000):
        from collections import OrderedDict
        reg = getattr(self, '_client_order_registry', None)
        if not isinstance(reg, OrderedDict):
            reg = self._client_order_registry = OrderedDict(reg or {})
        reg[key] = order_id
        reg.move_to_end(key)
        while len(reg) > cap:
            reg.popitem(last=False)

    @staticmethod
    def _canonical_client_order_id(obj):
        """规范 client_order_id:返 (规范值或None, 是否非法)。

        属性与 metadata 两处任一存在都须是非空字符串,两处都有须
        strip 后一致;锁键/注册表/落盘扫描/metadata 全用规范值,
        防 'abc' 与 ' abc ' 空白变体绕并发锁与幂等去重双创建。
        """
        _md = getattr(obj, 'metadata', None)
        _vals = []
        for _raw in (getattr(obj, 'client_order_id', None),
                     _md.get('client_order_id') if isinstance(_md, dict)
                     else None):
            if _raw is None:
                continue
            if not isinstance(_raw, str) or not _raw.strip():
                return None, True
            _vals.append(_raw.strip())
        if len(set(_vals)) > 1:
            return None, True
        return (_vals[0] if _vals else None), False

    def create_order(self, request: OrderRequest) -> Optional[Order]:
        """创建订单。同 client_order_id 并发重试串行化,防双创建。"""
        if getattr(self, '_disposed', False) or getattr(self,'_disposing',False):
            logger.error('OrderService已dispose拒绝创建复活'); return None
        client_order_id, _invalid = self._canonical_client_order_id(request)
        if _invalid:
            logger.error('client_order_id 非法(须非空字符串且与metadata一致),拒绝创建')
            return None
        if client_order_id:
            with self._get_order_lock(f"client:{client_order_id}"):
                return self._create_order_impl(request)
        return self._create_order_impl(request)

    def _create_order_impl(self, request: OrderRequest) -> Optional[Order]:
        try:
            logger.info(f"开始创建订单: {request.stock_code} {request.order_type.value} {request.order_quantity}")

            # 1. 验证订单请求
            if not request.validate():
                logger.error(f"订单请求参数无效")
                return None

            # 2. 执行订单验证
            validation_result = self.validator.validate_order_request(request)
            if not validation_result.passed:
                logger.error(f"订单验证失败: stock={request.stock_code}, error={validation_result.message}, code={validation_result.error_code}")
                self._publish_safe('order_validation_failed',
                    strategy_id=request.strategy_id,
                    stock_code=request.stock_code,
                    error=validation_result.message,
                    error_code=validation_result.error_code
                )
                return None

            # 3. 验证并获取有效的账号信息
            from core.trading.account_manager import AccountManager
            from core.trading.strategy_manager import StrategyManager
            
            try:
                account_manager = self.service_container.resolve(AccountManager)
            except ValueError as e:
                logger.error(f"AccountManager 未注册到服务容器: {e}")
                logger.error("将跳过账号验证，使用请求中的账号信息")
                account_manager = None
            
            try:
                strategy_manager = self.service_container.resolve(StrategyManager)
            except ValueError as e:
                logger.error(f"StrategyManager 未注册到服务容器: {e}")
                logger.error("将跳过策略验证，使用请求中的策略信息")
                strategy_manager = None
            
            # 验证 account_id (批次4 错账户修复: default/不存在只允许
            # 策略显式默认账户救援, 禁止降级第一个账户; 账户管理器
            # 不可用同样拒绝, 不跳过验证猜账户)
            account_id = request.account_id
            if account_manager is None:
                logger.error("AccountManager 不可用, 拒绝创建订单（禁止猜账户）")
                return None
            if account_id and account_id != "default" and not account_manager.get_account(account_id):
                logger.error(f"订单显式指定账户不存在,拒绝串到策略默认账户: {account_id!r}")
                return None
            if account_id == "default" or not account_id or not account_manager.get_account(account_id):
                rescued = None
                if request.strategy_id and request.strategy_id != "default":
                    strategy = strategy_manager.get_strategy(request.strategy_id, owner_id=request.user_id) if strategy_manager else None
                    if strategy and __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(getattr(strategy, 'enabled', False)) and strategy.default_account_id:
                        account = account_manager.get_account(strategy.default_account_id)
                        if account:
                            rescued = account.account_id
                            logger.info(f"使用策略的默认账号: {rescued}")
                if rescued:
                    account_id = rescued
                else:
                    logger.error(
                        f"订单账户无效且无策略显式默认账户, 拒绝创建: "
                        f"account_id={request.account_id!r}")
                    return None

            # 迭代101: 账户归属校验。此前只查账户存在, 多用户场景传他人
            # account_id即可用他人账户下单。user_id为空/system为单机豁免。
            _req_user = str(getattr(request, 'user_id', '') or '').strip()
            if _req_user and _req_user != 'system':
                _acct_obj = account_manager.get_account(account_id)
                _owner = str(getattr(_acct_obj, 'user_id', '') or '').strip()
                if _owner and _owner != _req_user:
                    logger.error(f"账户归属不匹配拒绝建单: account={account_id} owner={_owner} requester={_req_user}")
                    return None

            # 批次4 幂等: client_order_id 去重 (内存注册表 + 落盘扫描)
            client_order_id, _cid_invalid = \
                self._canonical_client_order_id(request)
            if _cid_invalid:
                logger.error('client_order_id 非法,拒绝创建')
                return None
            if client_order_id:
                registry = getattr(self, '_client_order_registry', None)
                if registry is None:
                    registry = self._client_order_registry = {}
                key = f"{account_id}:{client_order_id}"
                # iter169: 指纹须用解析后 account/strategy, 否则 default 救援后
                # 相同重试与原单指纹恒不等被误判载荷冲突
                import copy as _copy
                _req_norm = _copy.copy(request)
                _req_norm.account_id = account_id
                if getattr(request, 'strategy_id', None) == 'default' and strategy_manager:
                    try:
                        from core.bool_parsing import strict_bool as _sb_fp
                        _defs = [x for x in strategy_manager.get_all_strategies(owner_id=request.user_id).values()
                                 if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(getattr(x, 'enabled', False))
                                 and _sb_fp((x.metadata or {}).get('is_default', False))]
                        if len(_defs) == 1:
                            _req_norm.strategy_id = _defs[0].strategy_id
                    except Exception:
                        pass
                _fp = self._payload_fingerprint(_req_norm)
                existing_id = registry.get(key)
                if existing_id:
                    existing = self.repository.get_order(existing_id, raise_on_error=True)
                    if existing is not None:
                        if self._payload_fingerprint(existing) != _fp:
                            logger.error(
                                f"client_order_id 载荷冲突, 拒绝: {client_order_id} "
                                f"原单 {existing_id} 与新请求载荷不同")
                            return None
                        # 迭代101: 幂等命中前查策略禁用, 防禁用后重试复活待报单
                        if not self._strategy_still_enabled(strategy_manager, request):
                            return None
                        logger.info(f"client_order_id 幂等命中, 返回原订单: {existing_id}")
                        return existing
                try:
                    # 分页扫全账户订单:此前 limit=1000 截断,账户超1000单后
                    # 旧 client_order_id 查不到会重复下单。
                    for prev in self.repository.iter_orders(
                            OrderQuery(account_id=account_id, sort_order='asc'), max_total=200000):
                        # 存量订单 metadata 可能带空白变体,规范后比对;
                        # 存量非法值不与合法规范值相等,不误命中
                        prev_client, _prev_invalid = \
                            self._canonical_client_order_id(prev)
                        if not _prev_invalid \
                                and prev_client == client_order_id:
                            if self._payload_fingerprint(prev) != _fp:
                                logger.error(
                                    f"client_order_id 落盘载荷冲突, 拒绝: "
                                    f"{client_order_id} 原单 {prev.order_id}")
                                return None
                            if not self._strategy_still_enabled(strategy_manager, request):
                                return None
                            self._remember_client_order(key, prev.order_id)
                            logger.info(f"client_order_id 落盘幂等命中: {prev.order_id}")
                            return prev
                except Exception as e:
                    # 扫描失败拒绝创建:DB故障冒充无原单会重复下单
                    logger.error(f"client_order_id 落盘去重扫描失败,拒绝创建: {e}")
                    return None

            # 验证 strategy_id: 禁用/不存在拒绝; default 只认显式标记
            # metadata.is_default 且 enabled 的唯一策略, 禁止任意首个冒充默认
            strategy_id = request.strategy_id
            _reserved_strategies = {'manual', 'emergency_liquidation'}
            if strategy_manager is None and strategy_id not in _reserved_strategies:
                logger.error("StrategyManager 不可用, 拒绝创建订单（禁止跳过策略治理）")
                return None
            if strategy_manager:
                if strategy_id == "default":
                    _all_strats = strategy_manager.get_all_strategies(owner_id=request.user_id)
                    if getattr(strategy_manager, 'last_error', None):
                        logger.error(f"策略列表故障拒绝默认解析防串号: {strategy_manager.last_error}")
                        return None
                    from core.bool_parsing import strict_bool as _sb_def
                    _defaults = [s for s in _all_strats.values()
                                 if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(getattr(s, 'enabled', False))
                                 and _sb_def((s.metadata or {}).get('is_default', False))]
                    if len(_defaults) == 1:
                        strategy_id = _defaults[0].strategy_id
                        logger.info(f"使用显式默认策略: {strategy_id}")
                    else:
                        logger.error(f"无唯一显式默认策略(候选{len(_defaults)}), 拒绝创建订单")
                        return None
                else:
                    _strat = strategy_manager.get_strategy(strategy_id, owner_id=request.user_id)
                    if _strat is None and strategy_id not in _reserved_strategies:
                        logger.error(f"策略不存在/查询故障, 拒绝创建订单: {strategy_id} "
                                     f"last_error={getattr(strategy_manager, 'last_error', None)}")
                        return None
                    if _strat is not None and not __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(getattr(_strat, 'enabled', False)):
                        logger.error(f"策略已禁用, 拒绝创建订单: {strategy_id}")
                        return None

            # 4. 创建订单对象
            order = Order(
                order_id=self.repository.generate_order_id(),
                strategy_id=strategy_id,
                asset_type=request.asset_type,
                stock_code=request.stock_code,
                order_type=request.order_type,
                order_category=request.order_category,
                order_price=request.order_price,
                order_quantity=request.order_quantity,
                order_status=OrderStatus.PENDING,
                create_time=datetime.now(),
                update_time=datetime.now(),
                stop_price=request.stop_price,
                user_id=request.user_id,
                account_id=account_id,
                tags=list(request.tags or []),
                contract_multiplier=request.contract_multiplier,
                margin_ratio=request.margin_ratio,
                strike_price=request.strike_price,
                expiry_date=request.expiry_date,
                option_type=request.option_type,
                # 调用方metadata剥离内部台账键,防预置冻结证明/模拟标记绕门
                metadata={**strip_internal_order_metadata(request.metadata),
                          **({'client_order_id': client_order_id}
                             if client_order_id else {})},
                client_order_id=client_order_id
            )

            # 4. 保存订单
            if not __import__('core.bool_parsing', fromlist=['receipt_ok']).receipt_ok(
                    self.repository.save_order(order), none_ok=False):
                logger.error(f"订单保存失败: {order.order_id}")
                return None

            # 5. 验证订单是否已保存到数据库
            try:
                saved_order = self.repository.get_order(order.order_id, asset_type=order.asset_type, use_cache=False, raise_on_error=True)
            except Exception as e:
                # 查询故障 != 未保存: 订单可能已落库, 登记幂等防重试重复下单
                logger.error(f"订单保存验证查询故障(可能已落库): {order.order_id} - {e}")
                if client_order_id:
                    self._remember_client_order(f"{account_id}:{client_order_id}", order.order_id)
                return order
            if not saved_order:
                logger.error(f"订单保存验证失败: {order.order_id} - 数据库中未找到订单")
                return None

            if client_order_id:
                self._remember_client_order(f"{account_id}:{client_order_id}", order.order_id)
            logger.info(f"订单创建成功: {order.order_id}")

            # 6. 发布事件（确认保存成功后）
            self._publish_safe('order_created',
                order_id=order.order_id,
                strategy_id=request.strategy_id,
                stock_code=request.stock_code,
                order_type=request.order_type.value,
                order_quantity=request.order_quantity
            )

            return order

        except Exception as e:
            logger.error(f"创建订单异常: {e}")
            return None

    def create_orders_batch(self, requests: List[OrderRequest]) -> List[Order]:
        """批量创建订单: 逐单走 create_order 全校验 (批次4: 此前批量路径
        跳过账户验证, default 账户订单可落库后降级首账户)。"""
        orders = []
        for request in requests or []:
            order = self.create_order(request)
            if order is not None:
                orders.append(order)
        logger.info(f"批量创建订单完成: 成功 {len(orders)}, "
                    f"失败 {len(requests or []) - len(orders)}")
        return orders

    def submit_order(self, order_id: str) -> ExecutionResult:
        """提交订单（带并发控制 + 批次4 状态机闸门/结果映射）"""
        if getattr(self, '_disposed', False) or getattr(self,'_disposing',False):
            return ExecutionResult(order_id=order_id, status=ExecutionStatus.FAILED,
                                   message='OrderService已dispose拒绝提交', error_code='DISPOSED')
        lock = self._get_order_lock(order_id)
        _dispatched = False
        try:
            with lock:
                logger.info(f"开始提交订单: {order_id}")
                order = self.repository.get_order(order_id, use_cache=False, raise_on_error=True)
                if not order:
                    logger.error(f"订单不存在: {order_id}")
                    return ExecutionResult(
                        order_id=order_id, status=ExecutionStatus.FAILED,
                        message="订单不存在", error_code="ORDER_NOT_FOUND")

                # 状态机闸门: 仅 PENDING 可 submit, SUBMITTED/终态重复
                # submit 一律拒绝 (幂等, 防双报)
                if order.order_status != OrderStatus.PENDING:
                    logger.warning(
                        f"重复 submit 被闸门拒绝: {order_id} "
                        f"status={order.order_status.value}")
                    return ExecutionResult(
                        order_id=order_id, status=ExecutionStatus.FAILED,
                        message=(f"订单状态 {order.order_status.value} "
                                 "不可重复报单（幂等闸门）"),
                        error_code="DUPLICATE_SUBMIT",
                        details={"existing_status": order.order_status.value})

                validation_result = self.validator.validate_order(order)
                if not validation_result.passed:
                    logger.error(f"订单验证失败: {validation_result.message}")
                    order.order_status = OrderStatus.REJECTED
                    order.error_message = validation_result.message
                    order.error_code = getattr(validation_result, 'error_code', None)
                    order.update_time = datetime.now()
                    if not __import__('core.bool_parsing', fromlist=['receipt_ok']).receipt_ok(
                            self.repository.update_order(order), none_ok=False):
                        # 迭代71: 终态未落盘不发终态事件,防重启复活可重报
                        order.metadata = {**(order.metadata or {}),
                                          'persist_pending': True,
                                          'reconciliation_required': True}
                        return ExecutionResult(
                            order_id=order_id, status=ExecutionStatus.FAILED,
                            message=validation_result.message + "（终态落盘失败,待对账）",
                            error_code="PERSIST_FAILED",
                            details={"degraded": True, "reconciliation_required": True})
                    self._cleanup_order_lock(order_id)
                    self._publish_safe('order_terminal_state',
                        order_id=order.order_id,
                        terminal_state=order.order_status.value,
                        timestamp=datetime.now().isoformat())
                    self._publish_safe('order_rejected',
                        order_id=order_id, error=validation_result.message,
                        error_code=validation_result.error_code)
                    return ExecutionResult(
                        order_id=order_id, status=ExecutionStatus.FAILED,
                        message=validation_result.message,
                        error_code=validation_result.error_code)

                _dispatched = True  # 此后异常结果未知,禁止翻FAILED诱发重报
                result = self.executor.submit_order(order)

                # 结果映射由 executor._apply_submit_result 落状态;
                # 此处只发事件: SUCCESS/SIMULATED 已报, PENDING/TIMEOUT/
                # UNKNOWN 结果未定保持 SUBMITTED 不标失败终态
                if result.status in (ExecutionStatus.SUCCESS,
                                     ExecutionStatus.SIMULATED):
                    self._publish_safe('order_submitted',
                        order_id=order_id,
                        exchange_order_id=result.exchange_order_id,
                        simulated=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(getattr(result, 'simulated', False)))
                elif result.status in (ExecutionStatus.PENDING,
                                       ExecutionStatus.TIMEOUT,
                                       ExecutionStatus.UNKNOWN):
                    logger.warning(
                        f"报单结果未定保持 SUBMITTED: {order_id} "
                        f"{result.status.value} {result.message}")
                    self._publish_safe('order_submit_unknown',
                        order_id=order_id, error=result.message,
                        error_code=getattr(result, 'error_code', None))
                else:
                    # 执行失败落盘: executor 早期拒绝(风控/账户/接口)不改订单状态,
                    # 此处统一写终态+error_code, 否则订单停 PENDING 可重复报单
                    if order.order_status not in (OrderStatus.FAILED,
                                                  OrderStatus.REJECTED):
                        order.order_status = OrderStatus.FAILED
                        order.error_message = result.message
                        order.error_code = getattr(result, 'error_code', None)
                        order.update_time = datetime.now()
                        if not __import__('core.bool_parsing', fromlist=['receipt_ok']).receipt_ok(
                                self.repository.update_order(order), none_ok=False):
                            order.metadata = {**(order.metadata or {}),
                                              'persist_pending': True,
                                              'reconciliation_required': True}
                            result.details = {**(result.details or {}), 'degraded': True,
                                              'persist_pending': True,
                                              'reconciliation_required': True}
                            self._publish_safe('order_submit_failed',
                                order_id=order_id, error=result.message,
                                error_code=getattr(result, 'error_code', None))
                            return result
                    if order.order_status in (OrderStatus.FAILED,
                                              OrderStatus.REJECTED):
                        self._cleanup_order_lock(order_id)
                        self._publish_safe('order_terminal_state',
                            order_id=order.order_id,
                            terminal_state=order.order_status.value,
                            timestamp=datetime.now().isoformat())
                    self._publish_safe('order_submit_failed',
                        order_id=order_id, error=result.message,
                        error_code=getattr(result, 'error_code', None))
                return result
        except Exception as e:
            logger.error(f"提交订单异常: {e}")
            if _dispatched:
                return ExecutionResult(
                    order_id=order_id, status=ExecutionStatus.UNKNOWN,
                    message=f"报单后置处理异常结果未知待对账,禁止重报: {e}",
                    error_code="SUBMIT_UNKNOWN",
                    details={'operation': 'submit', 'reconciliation_required': True})
            return ExecutionResult(
                order_id=order_id, status=ExecutionStatus.FAILED,
                message=f"提交订单异常: {str(e)}", error_code="SUBMIT_ERROR")

    def cancel_order(self, order_id: str) -> ExecutionResult:
        """取消订单（带并发控制）"""
        if getattr(self, '_disposed', False) or getattr(self,'_disposing',False):
            return ExecutionResult(order_id=order_id, status=ExecutionStatus.FAILED,
                                   message='OrderService已dispose拒绝撤单', error_code='DISPOSED')
        lock = self._get_order_lock(order_id)
        _dispatched = False
        try:
            with lock:
                logger.info(f"开始取消订单: {order_id}")

                # 发布取消请求事件
                self._publish_safe('order_cancel_requested', order_id=order_id)

                _dispatched = True
                result = self.executor.cancel_order(order_id)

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
                error_code="CANCEL_ERROR"
            )

    @staticmethod
    def _classify_cancel_result(order_id, result) -> str:
        """撤单回执分类 success/pending/failed:身份须与请求一致,
        error_code/失败标记计 failed,degraded/partial/persist_pending/
        reconciliation_required/cancel 未确认计 pending(不报成功、
        不诱发重试),TIMEOUT/PENDING/UNKNOWN 计 pending。"""
        from core.bool_parsing import markers_bad as _mb_co, \
            _negative_marker_bad as _nmb_co, strict_bool as _sb_co, \
            is_valid_bool_value as _ivb_co
        if isinstance(result, dict):
            _get = result.get
            _present = lambda _k: _k in result
        elif result is None or isinstance(result, (bool, str, int, float)):
            return 'failed'
        else:
            _get = lambda _k: getattr(result, _k, None)
            _present = lambda _k: hasattr(result, _k)
        _rid = _get('order_id')
        if not isinstance(_rid, str) or _rid.strip() != str(order_id).strip():
            return 'failed'  # 错单回执不得记到本单
        _status = _get('status')
        _stv = getattr(_status, 'value', _status)
        if not isinstance(_stv, str):
            return 'failed'
        _stv = _stv.strip().lower()
        if _present('error_code') and _nmb_co(_get('error_code')):
            # 超时类错误码与 TIMEOUT 同口径 pending,其余失败证据计 failed
            return 'pending' if _stv in ('timeout', 'pending', 'unknown') \
                else 'failed'
        _details = _get('details') if _present('details') else None
        if _details is not None and not isinstance(_details, dict):
            return 'failed'
        _details = _details or {}
        # details 负向/降级标记:pending 类(待对账/落盘/降级)不报成功
        _pending_keys = ('degraded', 'partial', 'persist_pending',
                         'reconciliation_required', 'is_degraded')
        _detail_pending = any(
            _k in _details and _mb_co(
                _details.get, lambda _kk, _k=_k: _kk == _k)
            for _k in _pending_keys)
        _detail_bad = _mb_co(_details.get, lambda _k: _k in _details)
        _top_bad = _mb_co(_get, _present)
        if _stv in ('pending', 'unknown', 'timeout'):
            return 'pending'
        if _stv in ('success', 'simulated'):
            if _detail_pending or _top_bad:
                # 顶层 degraded 等同 details;cancel_confirmed=False
                # 由 _top_bad/_detail_bad 覆盖(模拟撤单除外见下)
                if _stv == 'simulated' and not _detail_pending \
                        and _details.get('cancel_confirmed') is False \
                        and not _mb_co(
                            {k: v for k, v in _details.items()
                             if k != 'cancel_confirmed'}.get,
                            lambda _k: _k in _details
                            and _k != 'cancel_confirmed'):
                    return 'success'
                return 'pending'
            if _detail_bad:
                if _stv == 'simulated' \
                        and set(_details) <= {'operation', 'cancel_confirmed',
                                              'simulated'} \
                        and _details.get('cancel_confirmed') is False:
                    return 'success'  # 模拟撤单本无券商确认
                return 'pending'
            for _k in ('success', 'ok'):
                if _present(_k) and (not _ivb_co(_get(_k))
                                     or not _sb_co(_get(_k))):
                    return 'failed'
            return 'success'
        return 'failed'

    def cancel_orders_batch(self, order_ids: List[str]) -> Dict[str, bool]:
        """
        批量取消订单

        Args:
            order_ids: 订单ID列表

        Returns:
            Dict[str, bool]: 取消结果字典，key为order_id，value为是否成功
        """
        # 入口重置(iter190):空列表/早退不得留陈旧回执冒充本次结果
        self.last_batch_cancel_detail = {'success':0,'pending':0,'failed':0}
        if getattr(self,'_disposed',False) or getattr(self,'_disposing',False):
            self.last_batch_cancel_detail = {'success':0,'pending':0,'failed':0,'error':'disposed'}
            return {}
        if not isinstance(order_ids,(list,tuple)) or len(order_ids)>1000 or any(not isinstance(x,str) or not x.strip() for x in order_ids):
            self.last_batch_cancel_detail = {'success':0,'pending':0,'failed':0,'error':'invalid_order_ids'}
            return {}
        order_ids = list(dict.fromkeys(order_ids))
        try:
            logger.info(f"开始批量取消订单: {len(order_ids)} 个订单")
            if not order_ids:
                self.last_batch_cancel_detail = {'success':0,'pending':0,'failed':0}
                return {}

            results = {}
            success_count = 0
            failed_count = 0
            pending_count = 0

            # 批量发布取消请求事件
            for order_id in order_ids:
                try:
                    # 迭代101: 批量撤单此前绕过单订单锁, 与submit/modify竞态
                    with self._get_order_lock(order_id):
                        result = self.executor.cancel_order(order_id)
                    # 全标记互核:只看 status 会把错 order_id/error_code/
                    # details.degraded/reconciliation_required 报成功。
                    # TIMEOUT=结果未知计 pending 防误重试重复撤单。
                    _cls = self._classify_cancel_result(order_id, result)
                    results[order_id] = _cls == 'success'
                    if _cls == 'success':
                        success_count += 1
                    elif _cls == 'pending':
                        pending_count += 1  # 已受理未确认 != 失败,防调用方误重试
                    else:
                        failed_count += 1

                except Exception as e:
                    logger.error(f"批量取消订单异常: {order_id} - {e}")
                    results[order_id] = False
                    failed_count += 1

            self.last_batch_cancel_detail = {'success': success_count,
                'pending': pending_count, 'failed': failed_count}
            logger.info(f"批量取消订单完成: 成功 {success_count}, 待确认 {pending_count}, 失败 {failed_count}")

            # 发布批量取消事件:发布失败不把已撤订单全报失败诱发重试
            if success_count > 0:
                try:
                    self._publish_safe('batch_orders_cancelled',
                        count=success_count,
                        order_ids=[order_id for order_id, success in results.items() if success]
                    )
                except Exception as e:
                    logger.error(f"批量取消事件发布失败(取消结果不变): {e}")

            return results

        except Exception as e:
            logger.error(f"批量取消订单异常: {e}")
            return {order_id: False for order_id in order_ids} if isinstance(order_ids,(list,tuple)) else {}

    def modify_order(self, order_id: str, new_price: Optional[float] = None,
                   new_quantity: Optional[int] = None) -> bool:
        return bool(self.modify_order_detailed(order_id, new_price, new_quantity).get('success'))

    def modify_order_detailed(self, order_id: str, new_price: Optional[float] = None,
                   new_quantity: Optional[int] = None) -> dict:
        """改单结构化结果(迭代71: 部分成功不得统一报失败诱发重试重复下单)"""
        _state = {'success': False, 'old_order_id': order_id, 'old_cancelled': False,
                  'new_order_id': None, 'new_status': None, 'partial': False, 'error': None}
        def _fail(msg):
            _state['error'] = msg
            _state['partial'] = bool(_state['old_cancelled'] or _state['new_order_id'])
            self.last_modify_result = dict(_state)
            return dict(_state)
        if new_price is None and new_quantity is None:
            # 双None无改动(iter190):拒绝/no-op,不得撤单重报制造新单
            return _fail('改单未指定新价格/新数量,拒绝撤单重报')
        lock = self._get_order_lock(order_id)
        try:
            with lock:
                logger.info(f"开始修改订单: {order_id}")

                # 1. 获取订单
                order = self.repository.get_order(order_id, use_cache=False, raise_on_error=True)
                if not order:
                    logger.error(f"订单不存在: {order_id}")
                    return _fail('modify_failed')

                # 2. 验证订单状态
                if order.is_completed:
                    logger.error(f"订单已完成，不能修改: {order_id}")
                    return _fail('modify_failed')

                # 3. 检查部分成交状态
                if order.order_status == OrderStatus.PARTIALLY_FILLED:
                    logger.error(f"订单部分成交，不能修改: {order_id}")
                    return _fail('modify_failed')

                # 3.5 撤前校验新价量:非法不先撤原单
                import math as _m
                if new_price is not None and (isinstance(new_price, bool)
                        or not isinstance(new_price, (int, float))
                        or not _m.isfinite(new_price) or new_price <= 0):
                    return _fail(f'新价格非法未撤原单: {new_price!r}')
                if new_quantity is not None and (isinstance(new_quantity, bool)
                        or not isinstance(new_quantity, int) or new_quantity <= 0):
                    return _fail(f'新数量非法未撤原单: {new_quantity!r}')

                # 4. 取消原订单（先取消，再创建新订单，避免竞态）
                cancel_result = self.cancel_order(order_id)
                if cancel_result.status not in (ExecutionStatus.SUCCESS, ExecutionStatus.SIMULATED):
                    logger.error(f"取消原订单失败: {order_id}")
                    return _fail(f"取消原订单失败: {cancel_result.message}")
                _cd = getattr(cancel_result, 'details', None) or {}
                if _cd.get('degraded') or _cd.get('persist_pending') or _cd.get('reconciliation_required'):
                    return _fail("旧单撤单降级/落盘待对账,中止改单报新单防重启双活跃单")
                _state['old_cancelled'] = True

                # 撤单期间成交可能到达(TOCTOU):重读已成交量,
                # 新单扣减已成交防全量重报超敞口/重复冻结
                _fresh = self.repository.get_order(order_id, raise_on_error=True) or order
                _filled = int(getattr(_fresh, 'filled_quantity', 0) or 0)
                _state['old_filled_quantity'] = _filled

                # 5. 创建新订单
                final_price = new_price if new_price is not None else order.order_price
                final_quantity = new_quantity if new_quantity is not None else order.order_quantity
                if _filled > 0:
                    final_quantity = int(final_quantity) - _filled
                    if final_quantity <= 0:
                        return _fail(f'旧单已成交{_filled}覆盖新单量,中止改单防重复报单')

                new_request = OrderRequest(
                    strategy_id=order.strategy_id,
                    # R272: 补 asset_type —— OrderRequest 必填字段, 缺失导致撤单重下
                    # 构造时抛异常 (test_05_modify_order 实证), 订单修改链路必失败
                    asset_type=order.asset_type,
                    stock_code=order.stock_code,
                    order_type=order.order_type,
                    order_category=order.order_category,
                    order_price=final_price,
                    order_quantity=final_quantity,
                    stop_price=order.stop_price,
                    user_id=order.user_id,
                    account_id=order.account_id,
                    tags=list(order.tags or []),
                    # 合约身份字段随旧单带入(非旧单状态):乘数/保证金/行权价等丢弃会改口径
                    contract_multiplier=order.contract_multiplier,
                    margin_ratio=order.margin_ratio,
                    strike_price=order.strike_price,
                    expiry_date=order.expiry_date,
                    option_type=order.option_type,
                    # 改单不得继承旧 client_order_id(旧单已撤, 继承必幂等冲突/返回旧单)
                    # 改单只带业务字段:内部执行/成交/对账状态一律不继承
                    metadata={k: v for k, v in strip_internal_order_metadata(order.metadata).items()
                              if k != 'client_order_id'} | {
                        'modified_from_order_id': order.order_id,
                        'client_order_id': f"modify-{order.order_id}-{__import__('uuid').uuid4().hex[:12]}"}
                )

                new_order = self.create_order(new_request)
                if not new_order:
                    logger.error(f"创建新订单失败(旧单已撤)")
                    return _fail('旧单已撤但创建新订单失败,勿重试改单')
                _state['new_order_id'] = new_order.order_id

                # 6. 提交新订单
                result = self.submit_order(new_order.order_id)
                _state['new_status'] = result.status.value
                if result.status not in (ExecutionStatus.SUCCESS, ExecutionStatus.SIMULATED):
                    logger.error(f"提交新订单失败: {new_order.order_id}")
                    return _fail(f"旧单已撤,新单{new_order.order_id}提交未成功({result.status.value}),勿重试改单")

                logger.info(f"订单修改成功: {order_id} -> {new_order.order_id}")

                # 7. 发布事件
                self._publish_safe('order_modified',
                    old_order_id=order_id,
                    new_order_id=new_order.order_id
                )

                _state['success'] = True
                self.last_modify_result = dict(_state)
                return dict(_state)

        except Exception as e:
            logger.error(f"修改订单异常: {e}")
            return _fail(f"修改订单异常: {e}")

    def get_order(self, order_id: str) -> Optional[Order]:
        """获取订单; 失败返回None但标记last_query_error与真不存在区分"""
        try:
            order = self.repository.get_order(order_id, raise_on_error=True)
            self.last_query_error = None
            return order
        except Exception as e:
            logger.error(f"获取订单异常: {e}")
            self.last_query_error = str(e)
            return None

    def query_orders(self, query: OrderQuery) -> List[Order]:
        """查询订单"""
        if getattr(self, '_disposed', False) or getattr(self,'_disposing',False):
            self.last_query_error = 'disposed'; return []
        try:
            result = self.repository.query_orders(query, raise_on_error=True)
            self.last_query_error = None
            return result
        except Exception as e:
            logger.error(f"查询订单异常: {e}")
            self.last_query_error = str(e)
            return []

    def _get_active_orders_checked(self, account_id=None):
        # 返回值携带成败:共享last_*字段并发下可串户致撤单假成功
        try:
            orders = self.repository.get_active_orders(account_id)
            self.last_active_orders_error = None
            return orders, None
        except Exception as e:
            logger.error(f"获取活跃订单异常: {e}")
            self.last_active_orders_error = str(e)
            return [], str(e)

    def get_active_orders(self, account_id: Optional[str] = None) -> List[Order]:
        """获取活跃订单; 失败返回[]供展示, 但标记last_active_orders_error
        与真无活跃订单区分, 撤单/对账消费方必须查标记。"""
        try:
            orders = self.repository.get_active_orders(account_id)
            self.last_active_orders_error = None
            return orders
        except Exception as e:
            logger.error(f"获取活跃订单异常: {e}")
            self.last_active_orders_error = str(e)
            return []

    def get_trading_interface_for_account(self, account) -> Optional[Any]:
        """按账户取接口(与下单同路:指纹/绑定/连接态校验)。
        资产注册表单例仅一只账户时才可用,多账户/miniQMT同步须走此路。"""
        try:
            if self.executor is None:
                return None
            fn = getattr(self.executor, '_get_trading_interface_for_account', None)
            return fn(account) if callable(fn) else None
        except Exception as e:
            logger.warning(f"按账户取交易接口失败: {e}")
            return None

    def get_trading_interface(self, asset_type) -> Optional[Any]:
        """获取指定资产类型的交易接口 (R254-P1: 委托 OrderExecutor 公开接口)

        Why: account_manager 此前跨类访问 OrderExecutor._trading_interfaces 私有属性
        并改写接口字段 (account_manager.py:934-955, 与 order_executor.py:440-489 的
        _load_account_info_to_interfaces 重复)。统一经本公开方法委托获取, 接口字段
        初始化由 OrderExecutor 内部负责。

        Args:
            asset_type: 资产类型 (core.plugin_types.AssetType)

        Returns:
            TradingInterface: 交易接口实例, executor 不可用或未注册时返回 None
        """
        try:
            if self.executor is None:
                return None
            return self.executor.get_trading_interface(asset_type)
        except Exception as e:
            logger.error(f"获取交易接口异常: {e}")
            return None

    def get_orders_by_strategy(self, strategy_id: str, limit: int = 100) -> List[Order]:
        """获取策略订单"""
        try:
            result = self.repository.get_orders_by_strategy(strategy_id, limit, raise_on_error=True)
            self.last_query_error = None
            return result
        except Exception as e:
            logger.error(f"获取策略订单异常: {e}")
            self.last_query_error = str(e)
            return []

    def get_orders_by_stock(self, stock_code: str, limit: int = 100) -> List[Order]:
        """获取股票订单"""
        try:
            result = self.repository.get_orders_by_stock(stock_code, limit, raise_on_error=True)
            self.last_query_error = None
            return result
        except Exception as e:
            logger.error(f"获取股票订单异常: {e}")
            self.last_query_error = str(e)
            return []

    def get_order_fills(self, order_id: str) -> List:
        """获取订单成交记录"""
        try:
            order = self.repository.get_order(order_id, raise_on_error=True)
            if not order:
                logger.warning(f"订单不存在: {order_id}")
                self.last_query_error = 'order_not_found'
                return []
            
            fills = self.repository.get_order_fills(order_id, order.asset_type, raise_on_error=True)
            self.last_query_error = None
            return fills
        except Exception as e:
            logger.error(f"获取订单成交记录异常: {e}")
            self.last_query_error = str(e)
            return []

    def get_order_statistics(self, query: OrderQuery) -> Dict[str, Any]:
        """获取订单统计"""
        try:
            result = self.repository.get_order_statistics(query, raise_on_error=True)
            self.last_query_error = None
            return result
        except Exception as e:
            logger.error(f"获取订单统计异常: {e}")
            self.last_query_error = str(e)
            return {'error': str(e), 'assessed': False}

    def delete_order(self, order_id: str) -> bool:
        """删除订单"""
        if getattr(self, '_disposed', False) or getattr(self,'_disposing',False):
            self.last_query_error = 'disposed'
            logger.error("订单服务已dispose,拒绝删单")
            return False
        try:
            logger.info(f"开始删除订单: {order_id}")

            # 1. 获取订单
            order = self.repository.get_order(order_id, raise_on_error=True)
            if not order:
                logger.error(f"订单不存在: {order_id}")
                return False

            # 2. 检查订单状态
            if order.is_active:
                logger.error(f"订单活跃中，不能删除: {order_id}")
                return False

            # 3. 删除订单:仓储回执 receipt_ok 确认后才发事件/报成功,
            # "false"/error dict/生成器(未执行)不得走成功路径
            from core.bool_parsing import receipt_ok as _rok_del
            _receipt = self.repository.delete_order(order_id, order.asset_type)
            success = _rok_del(_receipt)
            if success:
                logger.info(f"订单删除成功: {order_id}")
                self.last_query_error = None
                # 4. 发布事件
                self._publish_safe('order_deleted', order_id=order_id)
            else:
                self.last_query_error = f'delete_order_receipt_invalid:{type(_receipt).__name__}'
                logger.error(f"订单删除回执不合格拒绝报成功: {order_id} {_receipt!r}")
            return bool(success)

        except Exception as e:
            logger.error(f"删除订单异常: {e}")
            self.last_query_error = str(e)
            return False

    def batch_create_orders(self, requests: List[OrderRequest]) -> List[Order]:
        """批量创建订单; 中途异常返回已建部分并标记, 防重试重复下单"""
        orders = []
        failed_requests = []
        try:
            logger.info(f"开始批量创建订单: {len(requests)} 个")
            for request in requests:
                order = self.create_order(request)
                if order:
                    orders.append(order)
                else:
                    failed_requests.append(request)
            self.last_batch_create_error = f'failed_{len(failed_requests)}' if failed_requests else None
        except Exception as e:
            logger.error(f"批量创建订单异常: {e}")
            self.last_batch_create_error = str(e)
            failed_requests.extend(requests[len(orders) + len(failed_requests):])
        logger.info(f"批量创建订单完成: 成功 {len(orders)}, 失败 {len(failed_requests)}")
        self._publish_safe('batch_orders_created',
            total=len(requests), success=len(orders),
            failed=len(failed_requests),
            error=getattr(self, 'last_batch_create_error', None))
        return orders

    def cancel_all_active_orders(self, account_id: Optional[str] = None) -> int:
        """取消所有活跃订单"""
        try:
            logger.info(f"开始取消所有活跃订单")

            active_orders, _err = self._get_active_orders_checked(account_id)
            if _err:
                logger.error("活跃订单查询失败, 取消结果未知, 不报0成功")
                self.last_cancel_all_detail = {'total': None, 'cancelled': 0,
                    'failed': None, 'unknown': True, 'error': _err}
                return -1
            cancelled_count = 0
            _failed = _unknown = 0
            for order in active_orders:
                result = self.cancel_order(order.order_id)
                if result.status in (ExecutionStatus.SUCCESS, ExecutionStatus.SIMULATED):
                    cancelled_count += 1
                elif result.status in (ExecutionStatus.UNKNOWN, ExecutionStatus.PENDING,
                                       ExecutionStatus.TIMEOUT):
                    _unknown += 1
                else:
                    _failed += 1
            self.last_cancel_all_detail = {'total': len(active_orders),
                'cancelled': cancelled_count, 'failed': _failed,
                'unknown': _unknown}

            logger.info(f"取消活跃订单完成: {cancelled_count}/{len(active_orders)}")

            # 发布事件
            self._publish_safe('all_active_orders_cancelled',
                total=len(active_orders),
                cancelled=cancelled_count
            )

            return cancelled_count

        except Exception as e:
            logger.error(f"取消所有活跃订单异常: {e}")
            self.last_cancel_all_detail = {'total': None, 'cancelled': 0,
                'failed': None, 'unknown': True, 'error': str(e)}
            return -1  # 已撤笔数未知, 不报0成功

    def start_monitoring(self) -> bool:
        """启动订单监控;子回执receipt_ok(none_ok)才报已启动并透传bool。"""
        try:
            if self.monitor:
                _r = self.monitor.start_monitoring()
                if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(_r, none_ok=True):
                    self.last_monitor_error = f'start_monitoring_receipt_failed:{_r!r}'
                    logger.error(f"订单监控启动未确认: {_r!r}")
                    return False
                self.last_monitor_error = None
                logger.info("订单监控已启动")
                return True
            logger.warning("订单监控器未初始化")
            self.last_monitor_error = 'monitor_not_initialized'
            return False
        except Exception as e:
            self.last_monitor_error = f'start_monitoring_failed:{e}'
            logger.error(f"启动订单监控失败: {e}")
            return False

    def stop_monitoring(self) -> bool:
        """停止订单监控;子回执False不假报已停止"""
        try:
            if self.monitor:
                _ok = self.monitor.stop_monitoring()
                if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(_ok, none_ok=True):
                    logger.warning("订单监控停止未确认(退订失败/已恢复启用)")
                    return False
                logger.info("订单监控已停止")
                return True
            logger.warning("订单监控器未初始化")
            return False
        except Exception as e:
            logger.error(f"停止订单监控失败: {e}")
            return False

    def dispose(self) -> bool:
        """R237-P1 修复: dispose 链 (R78 铁律 #6 幂等短路 + R233 §13.4 业务核心)

        释放订单服务资源:
        1. _disposed 标志幂等短路 (重复 dispose 不抛错)
        2. 取消全部 2 个事件订阅 (order_terminal_state / order_validation_failed, R8 §8.1 #1)
        3. 清空 _order_locks 订单级锁 (内存泄漏防御)
        4. 子组件统一释放: monitor.dispose() + executor.dispose() + analyzer.dispose() (R234 子组件释放 4 步法, R238-D-001 补全漏项)
        5. 失败仅 warning 不抛 (R117-HVD-69 P1 模板)
        """
        if self._disposed:
            return True
        self._disposing=True  # 先关闸;锁表最后清,防在途与新单双锁双报
        _errors=[]
        steps = [
            ('退订order_terminal_state', lambda: self.event_bus.unsubscribe(
                'order_terminal_state', self._on_order_terminal_state)),
            ('退订order_validation_failed', lambda: self.event_bus.unsubscribe(
                'order_validation_failed', self._on_order_validation_failed)),
        ]
        for name, step in steps:
            try:
                if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(step(), none_ok=True):
                    raise RuntimeError('unsubscribe回执失败')
            except Exception as e:
                logger.warning(f"OrderService.dispose {name}失败: {e}", exc_info=True); _errors.append(name)
        try:
            # R238-D-001 补全: OrderExecutor (5+ 交易接口连接) 与 OrderAnalyzer 子组件释放
            for name, comp in (('monitor', self.monitor),
                               ('executor', self.executor),
                               ('analyzer', self.analyzer)):
                if comp and hasattr(comp, 'dispose'):
                    try:
                        if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(comp.dispose(), none_ok=True): _errors.append(name)
                    except Exception as e:
                        _errors.append(name)
                        logger.warning(f"OrderService.dispose {name}失败: {e}", exc_info=True)
        except Exception as e:
            _errors.append(str(e))
        if _errors:
            logger.error(f"订单服务释放未完成: {_errors}"); return False
        with self._lock_manager_lock:
            self._order_locks.clear()
        self._disposed = True
        logger.info("订单服务已释放"); return True

    def query_order_status(self, order_id: str):
        """查单对账入口; 此前 executor 对账逻辑生产零调用方。"""
        if self.executor is None:
            return None
        return self.executor.query_order_status(order_id)

    def reconcile_active_orders(self) -> int:
        """对活跃+终态待对账订单逐个查单, 返回真对平数;失败/降级不计成功。"""
        _active, _err = self._get_active_orders_checked()
        if _err:
            self.last_check_error = _err
            return -1
        _orders=list(_active); _seen={o.order_id for o in _orders}
        _scan_err = None
        try:  # 终态但标reconciliation_required的单也须消费,否则永不对账
            from core.trading.order_repository import OrderQuery as _OQ
            for _o in self.repository.iter_orders(_OQ(sort_order='asc'), max_total=200000):
                _md=getattr(_o,'metadata',None) or {}
                if _o.order_id not in _seen and (_md.get('reconciliation_required') or _md.get('fill_pending_reconcile')):
                    _orders.append(_o); _seen.add(_o.order_id)
        except Exception as e:
            _scan_err=f'terminal_reconcile_scan_failed:{e}'
            self.last_reconcile_error=_scan_err
            logger.warning(f"终态待对账扫描失败: {e}")
        # 扫描失败 error 不得被本轮清零洗白
        _scan_failed = _scan_err is not None
        _resolved=_failed=_degraded=0
        from core.bool_parsing import strict_bool as _sb_rec, \
            is_valid_bool_value as _vb_rec, markers_bad as _mb_rec
        _terminal_ok = ('filled', 'cancelled', 'canceled', 'expired')
        for order in _orders:
            try:
                _r=self.query_order_status(order.order_id)
                if _r is None:
                    _failed+=1; continue
                # 错单号回执不得对平本单(分类在标记互核后:
                # 带降级标记计 degraded,否则计 failed)
                _rid = getattr(_r, 'order_id', None)
                _id_ok = isinstance(_rid, str) and \
                    _rid.strip() == str(order.order_id).strip()
                _st=str(getattr(getattr(_r,'status',None),'value',getattr(_r,'status','')) or '').strip().lower()
                _det=getattr(_r,'details',None)
                if _det is None:
                    _det = {}
                if not isinstance(_det, dict):
                    _degraded+=1; continue
                # 标记 strict 互核:degraded/stale/reconciliation_
                # required/error/partial 等真值或歧义一律降级,
                # 'false'/False 不误杀;success/ok 出现须 strict 真
                _marker_bad = _mb_rec(_det.get, lambda _k: _k in _det)
                for _k in ('success', 'ok'):
                    if _k in _det and (not _vb_rec(_det.get(_k))
                                       or not _sb_rec(_det.get(_k))):
                        _marker_bad = True
                _sim = getattr(_r, 'simulated', None)
                if (_sim is not None and (not _vb_rec(_sim) or _sb_rec(_sim))) \
                        or ('simulated' in _det and (
                            not _vb_rec(_det.get('simulated'))
                            or _sb_rec(_det.get('simulated')))):
                    _marker_bad = True  # 模拟回执不对平真实待对账单
                if getattr(_r, 'error_code', None):
                    _marker_bad = True
                _ost = _det.get('order_status', _det.get('status'))
                _ost = str(getattr(_ost, 'value', _ost) or '').strip().lower()
                if _marker_bad:
                    _degraded+=1
                elif not _id_ok:
                    _failed+=1
                    logger.warning(f"查单回执order_id不匹配拒绝resolved: {_rid!r}!={order.order_id!r}")
                elif _st in _terminal_ok and _ost in ('', _st) + _terminal_ok:
                    _resolved+=1  # 明确终态(拒单/失败不算对平)
                elif _st in ('success', 'succeeded', 'ok', 'completed', 'done') \
                        and _ost in _terminal_ok:
                    _resolved+=1  # 成功查单+明确终态才对平
                elif _st in ('failed', 'error', 'rejected'):
                    _failed+=1
                else:
                    # pending/timeout/simulated/submitted/partially_
                    # filled/unknown/无终态的success:未对平,降级保留
                    _degraded+=1
            except Exception as e:
                _failed+=1
                logger.warning(f"查单对账失败 {order.order_id}: {e}")
        self.last_reconcile_detail={'resolved':_resolved,'failed':_failed,'degraded':_degraded,'total':len(_orders)}
        if _failed or _degraded or _scan_failed:
            self.last_reconcile_error=(
                f'reconcile_incomplete:failed={_failed},degraded={_degraded}'
                + (f';{_scan_err}' if _scan_failed else ''))
        else:
            self.last_reconcile_error=None
        return _resolved

    def check_orders(self):
        """检查订单状态; 失败时 last_check_error 区分真无告警"""
        try:
            # 先查单对账再告警检查, 否则状态/资金长期停旧值
            try:
                if self.executor is not None and hasattr(self.executor,'retry_persist_pending'):
                    self.executor.retry_persist_pending()
            except Exception as _e:
                self.last_check_error=f'persist_retry_failed:{_e}'
                return {'success': False, 'error': self.last_check_error, 'alerts': []}
            _rec = self.reconcile_active_orders()
            if getattr(self,'last_reconcile_error',None):
                self.last_check_error=self.last_reconcile_error
                return {'success': False, 'error': self.last_check_error, 'alerts': [],
                        'reconcile': getattr(self,'last_reconcile_detail',None)}
            if _rec is not None and _rec < 0:
                self.last_check_error = getattr(self, 'last_check_error', None) or 'reconcile_failed'
                return {'success': False, 'error': self.last_check_error, 'alerts': []}
            if self.monitor:
                alerts = self.monitor.check_orders()
                _merr = getattr(self.monitor, 'last_check_error', None)
                if _merr:
                    self.last_check_error = _merr
                    return {'success': False, 'error': _merr, 'alerts': alerts or []}
                self.last_check_error = None
                logger.info(f"订单检查完成: 发现 {len(alerts)} 个告警")
                return alerts
            else:
                logger.warning("订单监控器未初始化")
                self.last_check_error = "monitor_not_initialized"
                return {'success': False, 'error': 'monitor_not_initialized', 'alerts': []}
        except Exception as e:
            logger.error(f"检查订单失败: {e}")
            self.last_check_error = str(e)
            return {'success': False, 'error': str(e), 'alerts': []}

    def get_order_alerts(self, limit: int = 100) -> List:
        """获取订单告警"""
        try:
            if self.monitor:
                return self.monitor.get_alerts(limit=limit)
            else:
                logger.warning("订单监控器未初始化")
                self.last_check_error = "订单监控器未初始化"
                return None
        except Exception as e:
            logger.error(f"获取订单告警失败: {e}")
            self.last_check_error = str(e)
            return None

    def analyze_orders(self, period: str = "day") -> Dict[str, Any]:
        """分析订单"""
        try:
            if self.analyzer:
                analysis = self.analyzer.analyze_order_execution(period)
                logger.info(f"订单分析完成: {period}")
                return analysis.to_dict() if hasattr(analysis, 'to_dict') else analysis
            else:
                logger.warning("订单分析器未初始化")
                self.last_analysis_error = "analyzer_not_initialized"
                return {'error': 'analyzer_not_initialized', 'assessed': False}
        except Exception as e:
            logger.error(f"分析订单失败: {e}")
            self.last_analysis_error = str(e)
            return {'error': str(e), 'assessed': False}

    def analyze_slippage(self, period: str = "day") -> Dict[str, Any]:
        """分析滑点"""
        try:
            if self.analyzer:
                analysis = self.analyzer.analyze_slippage(period)
                logger.info(f"滑点分析完成: {period}")
                return analysis.to_dict() if hasattr(analysis, 'to_dict') else analysis
            else:
                logger.warning("订单分析器未初始化")
                self.last_analysis_error = "analyzer_not_initialized"
                return {'error': 'analyzer_not_initialized', 'assessed': False}
        except Exception as e:
            logger.error(f"分析滑点失败: {e}")
            self.last_analysis_error = str(e)
            return {'error': str(e), 'assessed': False}

    def analyze_volume(self, period: str = "day") -> Dict[str, Any]:
        """分析成交量"""
        try:
            if self.analyzer:
                analysis = self.analyzer.analyze_volume(period)
                logger.info(f"成交量分析完成: {period}")
                return analysis.to_dict() if hasattr(analysis, 'to_dict') else analysis
            else:
                logger.warning("订单分析器未初始化")
                self.last_analysis_error = "analyzer_not_initialized"
                return {'error': 'analyzer_not_initialized', 'assessed': False}
        except Exception as e:
            logger.error(f"分析成交量失败: {e}")
            self.last_analysis_error = str(e)
            return {'error': str(e), 'assessed': False}

    def analyze_efficiency(self, period: str = "day") -> Dict[str, Any]:
        """分析效率"""
        try:
            if self.analyzer:
                analysis = self.analyzer.analyze_order_efficiency(period)
                logger.info(f"效率分析完成: {period}")
                return analysis.to_dict() if hasattr(analysis, 'to_dict') else analysis
            else:
                logger.warning("订单分析器未初始化")
                self.last_analysis_error = "analyzer_not_initialized"
                return {'error': 'analyzer_not_initialized', 'assessed': False}
        except Exception as e:
            logger.error(f"分析效率失败: {e}")
            self.last_analysis_error = str(e)
            return {'error': str(e), 'assessed': False}

    def analyze_order_path(self, order_id: str) -> Dict[str, Any]:
        """分析订单执行路径"""
        try:
            if self.analyzer:
                analysis = self.analyzer.analyze_order_path(order_id)
                logger.info(f"订单执行路径分析完成: {order_id}")
                return analysis
            else:
                logger.warning("订单分析器未初始化")
                self.last_analysis_error = "analyzer_not_initialized"
                return {'error': 'analyzer_not_initialized', 'assessed': False}
        except Exception as e:
            logger.error(f"分析订单执行路径失败: {e}")
            self.last_analysis_error = str(e)
            return {'error': str(e), 'assessed': False}

    def analyze_order_cost(self, order_id: str) -> Dict[str, Any]:
        """分析订单成本"""
        try:
            if self.analyzer:
                analysis = self.analyzer.analyze_order_cost(order_id)
                logger.info(f"订单成本分析完成: {order_id}")
                return analysis
            else:
                logger.warning("订单分析器未初始化")
                self.last_analysis_error = "analyzer_not_initialized"
                return {'error': 'analyzer_not_initialized', 'assessed': False}
        except Exception as e:
            logger.error(f"分析订单成本失败: {e}")
            self.last_analysis_error = str(e)
            return {'error': str(e), 'assessed': False}

    def analyze_order_timing(self, period: str = "day") -> Dict[str, Any]:
        """分析订单时间特征"""
        try:
            if self.analyzer:
                from core.trading.order_analyzer import AnalysisPeriod
                
                # 将字符串转换为AnalysisPeriod枚举
                period_map = {
                    "hour": AnalysisPeriod.HOUR,
                    "day": AnalysisPeriod.DAY,
                    "week": AnalysisPeriod.WEEK,
                    "month": AnalysisPeriod.MONTH,
                    "custom": AnalysisPeriod.CUSTOM
                }
                
                _p = str(period).strip().lower()
                if _p not in period_map:
                    raise ValueError(f"未知分析周期: {period!r}")
                analysis_period = period_map[_p]
                analysis = self.analyzer.analyze_order_timing(analysis_period)
                logger.info(f"订单时间特征分析完成: {period}")
                return analysis
            else:
                logger.warning("订单分析器未初始化")
                self.last_analysis_error = "analyzer_not_initialized"
                return {'error': 'analyzer_not_initialized', 'assessed': False}
        except Exception as e:
            logger.error(f"分析订单时间特征失败: {e}")
            self.last_analysis_error = str(e)
            return {'error': str(e), 'assessed': False}

    def analyze_order_risk(self, order_id: str) -> Dict[str, Any]:
        """分析订单风险"""
        try:
            if self.analyzer:
                analysis = self.analyzer.analyze_order_risk(order_id)
                logger.info(f"订单风险分析完成: {order_id}")
                return analysis
            else:
                logger.warning("订单分析器未初始化")
                return {'error': '订单分析器未初始化', 'assessed': False}
        except Exception as e:
            logger.error(f"分析订单风险失败: {e}")
            return {'error': str(e), 'assessed': False}

    def predict_order_fill_probability(self, order_request: Dict[str, Any]) -> Dict[str, Any]:
        """预测订单成交概率"""
        try:
            if self.analyzer:
                prediction = self.analyzer.predict_order_fill_probability(order_request)
                logger.info(f"订单成交概率预测完成")
                return prediction
            else:
                logger.warning("订单分析器未初始化")
                self.last_analysis_error = "analyzer_not_initialized"
                return {'error': 'analyzer_not_initialized', 'assessed': False}
        except Exception as e:
            logger.error(f"预测订单成交概率失败: {e}")
            self.last_analysis_error = str(e)
            return {'error': str(e), 'assessed': False}

    def _on_order_terminal_state(self, order_id: str, status: str):
        """处理订单终态事件，清理相关资源"""
        try:
            # 订单达到终态（FILLED/CANCELLED/REJECTED/EXPIRED），清理锁
            self._cleanup_order_lock(order_id)
            logger.debug(f"订单达到终态，已清理锁: {order_id} ({status})")
        except Exception as e:
            logger.error(f"清理订单终态资源失败: {order_id} - {e}")

    def _on_order_validation_failed(self, strategy_id: str, stock_code: str, error: str, error_code: str):
        """处理订单验证失败事件，统一记录错误日志"""
        try:
            logger.warning(f"订单验证失败 - 策略: {strategy_id}, 股票: {stock_code}, "
                          f"错误码: {error_code}, 错误: {error}")
        except Exception as e:
            logger.error(f"处理订单验证失败事件异常: {e}")
