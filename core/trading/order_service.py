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
    Order, OrderRequest, OrderQuery, OrderType, OrderStatus, OrderCategory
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
        self.last_query_error = None  # 查询簇失败标记: []/None/{} 不得冒充真空
        self.analyzer: OrderAnalyzer = None

        # 并发控制：订单级别锁
        self._order_locks: Dict[str, threading.Lock] = {}
        self._lock_manager_lock = threading.Lock()
        # 批次4 幂等: (account_id, client_order_id) -> order_id 内存注册表,
        # 落盘侧 client_order_id 存 metadata, 重启后扫描账户订单兜底
        self._client_order_registry: Dict[str, str] = {}

        self._initialize()

        # 订阅订单终态事件，用于清理资源
        self.event_bus.subscribe('order_terminal_state', self._on_order_terminal_state)

        # 订阅订单验证失败事件，用于统一错误记录
        self.event_bus.subscribe('order_validation_failed', self._on_order_validation_failed)

        logger.info("订单服务初始化完成")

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
        self.monitor = OrderMonitor(self.service_container, self.event_bus)
        self.analyzer = OrderAnalyzer(self.service_container, self.event_bus)

    def _get_order_lock(self, order_id: str) -> threading.RLock:
        """获取订单级别的锁 (R272: RLock 可重入 — modify_order :496 在持锁内调
        cancel_order :402 同锁再取, threading.Lock 非重入会导致永久死锁)"""
        with self._lock_manager_lock:
            if order_id not in self._order_locks:
                self._order_locks[order_id] = threading.RLock()
            return self._order_locks[order_id]

    def _cleanup_order_lock(self, order_id: str):
        """清理订单锁"""
        with self._lock_manager_lock:
            if order_id in self._order_locks:
                del self._order_locks[order_id]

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
        return (str(getattr(obj, 'stock_code', '')),
                str(_enum(getattr(obj, 'order_type', None))),
                str(_enum(getattr(obj, 'order_category', None))),
                str(_enum(getattr(obj, 'asset_type', None))),
                int(getattr(obj, 'order_quantity', 0) or 0),
                _num(getattr(obj, 'order_price', None)),
                _num(getattr(obj, 'stop_price', None)))

    def create_order(self, request: OrderRequest) -> Optional[Order]:
        """创建订单。同 client_order_id 并发重试串行化,防双创建。"""
        client_order_id = (getattr(request, 'client_order_id', None)
                           or (request.metadata or {}).get('client_order_id'))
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
                self.event_bus.publish('order_validation_failed',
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
            if account_id == "default" or not account_manager.get_account(account_id):
                rescued = None
                if request.strategy_id and request.strategy_id != "default":
                    strategy = strategy_manager.get_strategy(request.strategy_id) if strategy_manager else None
                    if strategy and strategy.default_account_id:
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

            # 批次4 幂等: client_order_id 去重 (内存注册表 + 落盘扫描)
            client_order_id = (getattr(request, 'client_order_id', None)
                               or (request.metadata or {}).get('client_order_id'))
            if client_order_id:
                registry = getattr(self, '_client_order_registry', None)
                if registry is None:
                    registry = self._client_order_registry = {}
                key = f"{account_id}:{client_order_id}"
                _fp = self._payload_fingerprint(request)
                existing_id = registry.get(key)
                if existing_id:
                    existing = self.repository.get_order(existing_id)
                    if existing is not None:
                        if self._payload_fingerprint(existing) != _fp:
                            logger.error(
                                f"client_order_id 载荷冲突, 拒绝: {client_order_id} "
                                f"原单 {existing_id} 与新请求载荷不同")
                            return None
                        logger.info(f"client_order_id 幂等命中, 返回原订单: {existing_id}")
                        return existing
                try:
                    # 分页扫全账户订单:此前 limit=1000 截断,账户超1000单后
                    # 旧 client_order_id 查不到会重复下单。
                    _offset = 0
                    while True:
                        _page = self.repository.query_orders(
                            OrderQuery(account_id=account_id, limit=1000,
                                       offset=_offset),
                            raise_on_error=True) or []
                        for prev in _page:
                            prev_client = (getattr(prev, 'client_order_id', None)
                                           or (prev.metadata or {}).get('client_order_id'))
                            if prev_client == client_order_id:
                                if self._payload_fingerprint(prev) != _fp:
                                    logger.error(
                                        f"client_order_id 落盘载荷冲突, 拒绝: "
                                        f"{client_order_id} 原单 {prev.order_id}")
                                    return None
                                registry[key] = prev.order_id
                                logger.info(f"client_order_id 落盘幂等命中: {prev.order_id}")
                                return prev
                        if len(_page) < 1000:
                            break
                        _offset += len(_page)
                except Exception as e:
                    # 扫描失败拒绝创建:DB故障冒充无原单会重复下单
                    logger.error(f"client_order_id 落盘去重扫描失败,拒绝创建: {e}")
                    return None

            # 验证 strategy_id
            strategy_id = request.strategy_id
            if strategy_manager and (strategy_id == "default" or not strategy_manager.get_strategy(strategy_id)):
                strategies = strategy_manager.get_all_strategies()
                if strategies:
                    strategy_id = strategies[0].strategy_id
                    logger.info(f"使用系统默认策略: {strategy_id}")
                else:
                    logger.warning("系统中没有可用的策略，使用默认值")
                    strategy_id = "default"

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
                tags=request.tags,
                metadata={**(request.metadata or {}),
                          **({'client_order_id': client_order_id}
                             if client_order_id else {})},
                client_order_id=client_order_id
            )

            # 4. 保存订单
            if not self.repository.save_order(order):
                logger.error(f"订单保存失败: {order.order_id}")
                return None

            # 5. 验证订单是否已保存到数据库
            try:
                saved_order = self.repository.get_order(order.order_id, asset_type=order.asset_type, use_cache=False, raise_on_error=True)
            except Exception as e:
                # 查询故障 != 未保存: 订单可能已落库, 登记幂等防重试重复下单
                logger.error(f"订单保存验证查询故障(可能已落库): {order.order_id} - {e}")
                if client_order_id:
                    self._client_order_registry[f"{account_id}:{client_order_id}"] = order.order_id
                return order
            if not saved_order:
                logger.error(f"订单保存验证失败: {order.order_id} - 数据库中未找到订单")
                return None

            if client_order_id:
                self._client_order_registry[f"{account_id}:{client_order_id}"] = order.order_id
            logger.info(f"订单创建成功: {order.order_id}")

            # 6. 发布事件（确认保存成功后）
            self.event_bus.publish('order_created',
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
        lock = self._get_order_lock(order_id)
        try:
            with lock:
                logger.info(f"开始提交订单: {order_id}")
                order = self.repository.get_order(order_id)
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
                    if self.repository.update_order(order) is False:
                        # 迭代71: 终态未落盘不发终态事件,防重启复活可重报
                        return ExecutionResult(
                            order_id=order_id, status=ExecutionStatus.FAILED,
                            message=validation_result.message + "（终态落盘失败,待对账）",
                            error_code="PERSIST_FAILED",
                            details={"degraded": True, "reconciliation_required": True})
                    self._cleanup_order_lock(order_id)
                    self.event_bus.publish('order_terminal_state',
                        order_id=order.order_id,
                        terminal_state=order.order_status.value,
                        timestamp=datetime.now().isoformat())
                    self.event_bus.publish('order_rejected',
                        order_id=order_id, error=validation_result.message,
                        error_code=validation_result.error_code)
                    return ExecutionResult(
                        order_id=order_id, status=ExecutionStatus.FAILED,
                        message=validation_result.message,
                        error_code=validation_result.error_code)

                result = self.executor.submit_order(order)

                # 结果映射由 executor._apply_submit_result 落状态;
                # 此处只发事件: SUCCESS/SIMULATED 已报, PENDING/TIMEOUT/
                # UNKNOWN 结果未定保持 SUBMITTED 不标失败终态
                if result.status in (ExecutionStatus.SUCCESS,
                                     ExecutionStatus.SIMULATED):
                    self.event_bus.publish('order_submitted',
                        order_id=order_id,
                        exchange_order_id=result.exchange_order_id,
                        simulated=bool(getattr(result, 'simulated', False)))
                elif result.status in (ExecutionStatus.PENDING,
                                       ExecutionStatus.TIMEOUT,
                                       ExecutionStatus.UNKNOWN):
                    logger.warning(
                        f"报单结果未定保持 SUBMITTED: {order_id} "
                        f"{result.status.value} {result.message}")
                    self.event_bus.publish('order_submit_unknown',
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
                        if self.repository.update_order(order) is False:
                            result.details = {**(result.details or {}), 'degraded': True,
                                              'persist_pending': True,
                                              'reconciliation_required': True}
                            self.event_bus.publish('order_submit_failed',
                                order_id=order_id, error=result.message,
                                error_code=getattr(result, 'error_code', None))
                            return result
                    if order.order_status in (OrderStatus.FAILED,
                                              OrderStatus.REJECTED):
                        self._cleanup_order_lock(order_id)
                        self.event_bus.publish('order_terminal_state',
                            order_id=order.order_id,
                            terminal_state=order.order_status.value,
                            timestamp=datetime.now().isoformat())
                    self.event_bus.publish('order_submit_failed',
                        order_id=order_id, error=result.message,
                        error_code=getattr(result, 'error_code', None))
                return result
        except Exception as e:
            logger.error(f"提交订单异常: {e}")
            return ExecutionResult(
                order_id=order_id, status=ExecutionStatus.FAILED,
                message=f"提交订单异常: {str(e)}", error_code="SUBMIT_ERROR")

    def cancel_order(self, order_id: str) -> ExecutionResult:
        """取消订单（带并发控制）"""
        lock = self._get_order_lock(order_id)
        try:
            with lock:
                logger.info(f"开始取消订单: {order_id}")

                # 发布取消请求事件
                self.event_bus.publish('order_cancel_requested', order_id=order_id)

                result = self.executor.cancel_order(order_id)

                return result

        except Exception as e:
            logger.error(f"取消订单异常: {e}")
            return ExecutionResult(
                order_id=order_id,
                status=ExecutionStatus.FAILED,
                message=f"取消订单异常: {str(e)}",
                error_code="CANCEL_ERROR"
            )

    def cancel_orders_batch(self, order_ids: List[str]) -> Dict[str, bool]:
        """
        批量取消订单

        Args:
            order_ids: 订单ID列表

        Returns:
            Dict[str, bool]: 取消结果字典，key为order_id，value为是否成功
        """
        try:
            logger.info(f"开始批量取消订单: {len(order_ids)} 个订单")

            if not order_ids:
                return {}

            results = {}
            success_count = 0
            failed_count = 0

            # 批量发布取消请求事件
            for order_id in order_ids:
                try:
                    result = self.executor.cancel_order(order_id)
                    results[order_id] = (result.status == ExecutionStatus.SUCCESS)

                    if result.status in (ExecutionStatus.SUCCESS, ExecutionStatus.SIMULATED):
                        success_count += 1
                    else:
                        failed_count += 1

                except Exception as e:
                    logger.error(f"批量取消订单异常: {order_id} - {e}")
                    results[order_id] = False
                    failed_count += 1

            logger.info(f"批量取消订单完成: 成功 {success_count}, 失败 {failed_count}")

            # 发布批量取消事件
            if success_count > 0:
                self.event_bus.publish('batch_orders_cancelled',
                    count=success_count,
                    order_ids=[order_id for order_id, success in results.items() if success]
                )

            return results

        except Exception as e:
            logger.error(f"批量取消订单异常: {e}")
            return {order_id: False for order_id in order_ids}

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
        lock = self._get_order_lock(order_id)
        try:
            with lock:
                logger.info(f"开始修改订单: {order_id}")

                # 1. 获取订单
                order = self.repository.get_order(order_id)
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

                # 4. 取消原订单（先取消，再创建新订单，避免竞态）
                cancel_result = self.cancel_order(order_id)
                if cancel_result.status not in (ExecutionStatus.SUCCESS, ExecutionStatus.SIMULATED):
                    logger.error(f"取消原订单失败: {order_id}")
                    return _fail(f"取消原订单失败: {cancel_result.message}")
                _state['old_cancelled'] = True

                # 5. 创建新订单
                final_price = new_price if new_price is not None else order.order_price
                final_quantity = new_quantity if new_quantity is not None else order.order_quantity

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
                    tags=order.tags,
                    metadata={**order.metadata, 'modified_from_order_id': order.order_id}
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
                self.event_bus.publish('order_modified',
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
        try:
            result = self.repository.query_orders(query, raise_on_error=True)
            self.last_query_error = None
            return result
        except Exception as e:
            logger.error(f"查询订单异常: {e}")
            self.last_query_error = str(e)
            return []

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
            order = self.repository.get_order(order_id)
            if not order:
                logger.warning(f"订单不存在: {order_id}")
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
            return {}

    def delete_order(self, order_id: str) -> bool:
        """删除订单"""
        try:
            logger.info(f"开始删除订单: {order_id}")

            # 1. 获取订单
            order = self.repository.get_order(order_id)
            if not order:
                logger.error(f"订单不存在: {order_id}")
                return False

            # 2. 检查订单状态
            if order.is_active:
                logger.error(f"订单活跃中，不能删除: {order_id}")
                return False

            # 3. 删除订单
            success = self.repository.delete_order(order_id, order.asset_type)

            if success:
                logger.info(f"订单删除成功: {order_id}")

                # 4. 发布事件
                self.event_bus.publish('order_deleted', order_id=order_id)

            return success

        except Exception as e:
            logger.error(f"删除订单异常: {e}")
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
            self.last_batch_create_error = None
        except Exception as e:
            logger.error(f"批量创建订单异常: {e}")
            self.last_batch_create_error = str(e)
            failed_requests.extend(requests[len(orders) + len(failed_requests):])
        logger.info(f"批量创建订单完成: 成功 {len(orders)}, 失败 {len(failed_requests)}")
        self.event_bus.publish('batch_orders_created',
            total=len(requests), success=len(orders),
            failed=len(failed_requests),
            error=getattr(self, 'last_batch_create_error', None))
        return orders

    def cancel_all_active_orders(self, account_id: Optional[str] = None) -> int:
        """取消所有活跃订单"""
        try:
            logger.info(f"开始取消所有活跃订单")

            active_orders = self.get_active_orders(account_id)
            if self.last_active_orders_error:
                logger.error("活跃订单查询失败, 取消结果未知, 不报0成功")
                return -1
            cancelled_count = 0

            for order in active_orders:
                result = self.cancel_order(order.order_id)
                if result.status in (ExecutionStatus.SUCCESS, ExecutionStatus.SIMULATED):
                    cancelled_count += 1

            logger.info(f"取消活跃订单完成: {cancelled_count}/{len(active_orders)}")

            # 发布事件
            self.event_bus.publish('all_active_orders_cancelled',
                total=len(active_orders),
                cancelled=cancelled_count
            )

            return cancelled_count

        except Exception as e:
            logger.error(f"取消所有活跃订单异常: {e}")
            return -1  # 已撤笔数未知, 不报0成功

    def start_monitoring(self):
        """启动订单监控"""
        try:
            if self.monitor:
                self.monitor.start_monitoring()
                logger.info("订单监控已启动")
            else:
                logger.warning("订单监控器未初始化")
        except Exception as e:
            logger.error(f"启动订单监控失败: {e}")

    def stop_monitoring(self):
        """停止订单监控"""
        try:
            if self.monitor:
                self.monitor.stop_monitoring()
                logger.info("订单监控已停止")
            else:
                logger.warning("订单监控器未初始化")
        except Exception as e:
            logger.error(f"停止订单监控失败: {e}")

    def dispose(self):
        """R237-P1 修复: dispose 链 (R78 铁律 #6 幂等短路 + R233 §13.4 业务核心)

        释放订单服务资源:
        1. _disposed 标志幂等短路 (重复 dispose 不抛错)
        2. 取消全部 2 个事件订阅 (order_terminal_state / order_validation_failed, R8 §8.1 #1)
        3. 清空 _order_locks 订单级锁 (内存泄漏防御)
        4. 子组件统一释放: monitor.dispose() + executor.dispose() + analyzer.dispose() (R234 子组件释放 4 步法, R238-D-001 补全漏项)
        5. 失败仅 warning 不抛 (R117-HVD-69 P1 模板)
        """
        if self._disposed:
            return
        # 每步隔离: 任一退订/子组件失败不得阻断其余释放
        steps = [
            ('退订order_terminal_state', lambda: self.event_bus.unsubscribe(
                'order_terminal_state', self._on_order_terminal_state)),
            ('退订order_validation_failed', lambda: self.event_bus.unsubscribe(
                'order_validation_failed', self._on_order_validation_failed)),
        ]
        for name, step in steps:
            try:
                step()
            except Exception as e:
                logger.warning(f"OrderService.dispose {name}失败: {e}", exc_info=True)
        try:
            with self._lock_manager_lock:
                self._order_locks.clear()
            # R238-D-001 补全: OrderExecutor (5+ 交易接口连接) 与 OrderAnalyzer 子组件释放
            for name, comp in (('monitor', self.monitor),
                               ('executor', self.executor),
                               ('analyzer', self.analyzer)):
                if comp and hasattr(comp, 'dispose'):
                    try:
                        comp.dispose()
                    except Exception as e:
                        logger.warning(
                            f"OrderService.dispose {name}失败: {e}", exc_info=True)
        finally:
            self._disposed = True
        logger.info("订单服务已释放")

    def query_order_status(self, order_id: str):
        """查单对账入口; 此前 executor 对账逻辑生产零调用方。"""
        if self.executor is None:
            return None
        return self.executor.query_order_status(order_id)

    def reconcile_active_orders(self) -> int:
        """对活跃订单逐个查单对账, 返回处理数。"""
        count = 0
        _active = self.get_active_orders() or []
        if self.last_active_orders_error:
            self.last_check_error = self.last_active_orders_error
            return -1
        for order in _active:
            try:
                self.query_order_status(order.order_id)
                count += 1
            except Exception as e:
                logger.warning(f"查单对账失败 {order.order_id}: {e}")
        return count

    def check_orders(self):
        """检查订单状态; 失败时 last_check_error 区分真无告警"""
        try:
            # 先查单对账再告警检查, 否则状态/资金长期停旧值
            self.reconcile_active_orders()
            if self.monitor:
                alerts = self.monitor.check_orders()
                logger.info(f"订单检查完成: 发现 {len(alerts)} 个告警")
                return alerts
            else:
                logger.warning("订单监控器未初始化")
                self.last_check_error = "monitor_not_initialized"
                return []
        except Exception as e:
            logger.error(f"检查订单失败: {e}")
            self.last_check_error = str(e)
            return []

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
                return {}
        except Exception as e:
            logger.error(f"分析订单失败: {e}")
            return {}

    def analyze_slippage(self, period: str = "day") -> Dict[str, Any]:
        """分析滑点"""
        try:
            if self.analyzer:
                analysis = self.analyzer.analyze_slippage(period)
                logger.info(f"滑点分析完成: {period}")
                return analysis.to_dict() if hasattr(analysis, 'to_dict') else analysis
            else:
                logger.warning("订单分析器未初始化")
                return {}
        except Exception as e:
            logger.error(f"分析滑点失败: {e}")
            return {}

    def analyze_volume(self, period: str = "day") -> Dict[str, Any]:
        """分析成交量"""
        try:
            if self.analyzer:
                analysis = self.analyzer.analyze_volume(period)
                logger.info(f"成交量分析完成: {period}")
                return analysis.to_dict() if hasattr(analysis, 'to_dict') else analysis
            else:
                logger.warning("订单分析器未初始化")
                return {}
        except Exception as e:
            logger.error(f"分析成交量失败: {e}")
            return {}

    def analyze_efficiency(self, period: str = "day") -> Dict[str, Any]:
        """分析效率"""
        try:
            if self.analyzer:
                analysis = self.analyzer.analyze_order_efficiency(period)
                logger.info(f"效率分析完成: {period}")
                return analysis.to_dict() if hasattr(analysis, 'to_dict') else analysis
            else:
                logger.warning("订单分析器未初始化")
                return {}
        except Exception as e:
            logger.error(f"分析效率失败: {e}")
            return {}

    def analyze_order_path(self, order_id: str) -> Dict[str, Any]:
        """分析订单执行路径"""
        try:
            if self.analyzer:
                analysis = self.analyzer.analyze_order_path(order_id)
                logger.info(f"订单执行路径分析完成: {order_id}")
                return analysis
            else:
                logger.warning("订单分析器未初始化")
                return {}
        except Exception as e:
            logger.error(f"分析订单执行路径失败: {e}")
            return {}

    def analyze_order_cost(self, order_id: str) -> Dict[str, Any]:
        """分析订单成本"""
        try:
            if self.analyzer:
                analysis = self.analyzer.analyze_order_cost(order_id)
                logger.info(f"订单成本分析完成: {order_id}")
                return analysis
            else:
                logger.warning("订单分析器未初始化")
                return {}
        except Exception as e:
            logger.error(f"分析订单成本失败: {e}")
            return {}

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
                
                analysis_period = period_map.get(period.lower(), AnalysisPeriod.DAY)
                analysis = self.analyzer.analyze_order_timing(analysis_period)
                logger.info(f"订单时间特征分析完成: {period}")
                return analysis
            else:
                logger.warning("订单分析器未初始化")
                return {}
        except Exception as e:
            logger.error(f"分析订单时间特征失败: {e}")
            return {}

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
                return {}
        except Exception as e:
            logger.error(f"预测订单成交概率失败: {e}")
            return {}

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
