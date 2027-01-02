"""
风险事件订阅管理器

集中管理所有风险相关EventBus订阅，包括：
- 风险监控事件（来自RiskAlertSystem）
- 订单执行事件（来自OrderExecutor）
- 交易熔断事件

由ServiceContainer在应用启动时初始化，提供统一的订阅生命周期管理。

作者: FactorWeave-Quant团队
版本: 1.0
日期: 2025-05-24
"""

from typing import Dict, List, Optional, Tuple, Any
import threading
from loguru import logger

from core.events.event_bus import get_event_bus
from core.risk.compliance_audit_logger import ComplianceAuditLogger, get_audit_logger, EventType
from core.bool_parsing import strict_bool


class RiskEventSubscriber:
    """
    风险事件订阅管理器

    职责：
    1. 集中管理所有风险相关EventBus订阅
    2. 将风险事件路由到ComplianceAuditLogger进行合规审计
    3. 提供统一的订阅生命周期管理（订阅/取消/状态查询）
    """

    def __init__(self, audit_logger: Optional[ComplianceAuditLogger] = None):
        self._event_bus = get_event_bus()
        self._audit_logger = audit_logger or get_audit_logger()
        self._subscriptions: List[Tuple[str, Any]] = []
        self._initialized = False
        self._disposed = False
        self._init_lock = threading.RLock()
        self._generation = 0  # 世代:dispose递增,在途handler动作前复核防终态后平仓
        self._owns_audit_logger = audit_logger is None

        logger.info("RiskEventSubscriber初始化完成")

    def initialize(self):
        """初始化所有风险事件订阅"""
        with self._init_lock:
            return self._initialize_locked()

    def _initialize_locked(self):
        if getattr(self, '_disposed', False):
            raise RuntimeError('RiskEventSubscriber已dispose终态,拒绝复活订阅')
        if self._initialized:
            logger.warning("RiskEventSubscriber已经初始化，跳过重复初始化")
            return

        try:
            self._subscribe_risk_alert_events()
            self._subscribe_order_execution_events()
            self._subscribe_trading_events()
        except Exception:
            # 中途失败回滚已订阅,重试不双订阅(紧急平仓双触发)
            self.unsubscribe_all()
            raise
        self._initialized = True
        logger.info(f"RiskEventSubscriber初始化完成，共 {len(self._subscriptions)} 个EventBus订阅")

    def _action_generation(self):
        with self._init_lock:
            return None if self._disposed else self._generation

    def _generation_ok(self, gen) -> bool:
        with self._init_lock:
            return gen is not None and not self._disposed and gen == self._generation

    def _subscribe_risk_alert_events(self):
        risk_events = [
            ('risk.monitor', self._handle_risk_monitor),
            ('risk.reduce_position', self._handle_risk_reduce_position),
            ('risk.stop_trading', self._handle_risk_stop_trading),
            ('risk.emergency_liquidation', self._handle_risk_emergency_liquidation),
        ]

        for event_name, handler in risk_events:
            if (event_name, handler) in self._subscriptions:
                continue
            _receipt = self._event_bus.subscribe(event_name, handler)
            if not __import__('core.bool_parsing', fromlist=['receipt_ok']).receipt_ok(
                    _receipt, none_ok=True):
                raise RuntimeError(f'订阅回执失败: {event_name}={_receipt!r}')
            self._subscriptions.append((event_name, handler))
            logger.debug(f"RiskEventSubscriber订阅风险事件: {event_name}")

    def _subscribe_order_execution_events(self):
        order_events = [
            ('order.executed', self._handle_order_executed),
            ('order_submitted_success', self._handle_order_submitted_success),
            ('order_submitted_failed', self._handle_order_submitted_failed),
            ('order_filled', self._handle_order_filled),
            ('order_partially_filled', self._handle_order_partially_filled),
            ('order_cancelled', self._handle_order_cancelled),
            ('order_cancel_failed', self._handle_order_cancel_failed),
            ('order_terminal_state', self._handle_order_terminal_state),
            ('batch_orders_submitted_success', self._handle_batch_orders_success),
            ('batch_orders_submitted_failed', self._handle_batch_orders_failed),
        ]

        for event_name, handler in order_events:
            if (event_name, handler) in self._subscriptions:
                continue
            _receipt = self._event_bus.subscribe(event_name, handler)
            if not __import__('core.bool_parsing', fromlist=['receipt_ok']).receipt_ok(
                    _receipt, none_ok=True):
                raise RuntimeError(f'订阅回执失败: {event_name}={_receipt!r}')
            self._subscriptions.append((event_name, handler))
            logger.debug(f"RiskEventSubscriber订阅订单事件: {event_name}")

    def _subscribe_trading_events(self):
        trading_events = [
            ('trading_interface_circuit_breaker', self._handle_trading_circuit_breaker),
        ]

        for event_name, handler in trading_events:
            if (event_name, handler) in self._subscriptions:
                continue
            _receipt = self._event_bus.subscribe(event_name, handler)
            if not __import__('core.bool_parsing', fromlist=['receipt_ok']).receipt_ok(
                    _receipt, none_ok=True):
                raise RuntimeError(f'订阅回执失败: {event_name}={_receipt!r}')
            self._subscriptions.append((event_name, handler))
            logger.debug(f"RiskEventSubscriber订阅交易事件: {event_name}")

    def _handle_risk_monitor(self, event):
        if getattr(self,'_disposed',False): return
        logger.info(f"[RiskEventSubscriber] 收到风险监控事件: {getattr(event, 'alert', {})}")
        self._audit_logger._on_risk_monitor(event)

    def _handle_risk_reduce_position(self, event):
        if getattr(self,'_disposed',False): return
        logger.warning(f"[RiskEventSubscriber] 收到减仓事件: reduce_ratio={getattr(event, 'reduce_ratio', 0)}")
        # 自动减仓未接真执行(账户/比例/闸门待主人决策):仅告警,审计记未执行
        logger.critical("减仓事件仅告警未自动执行,需人工处理")
        self._audit_logger._on_risk_reduce_position(
            event, success=False,
            detail={'executed': False, 'reason': 'alert_only_auto_reduce_not_wired'})

    @staticmethod
    def _norm_account_id(value):
        if value is None or isinstance(value, bool):
            return None
        _s = str(value).strip()
        return _s or None

    _ACCOUNT_ALIASES = ('account_id', 'owner_id', 'user_id', 'id')

    @classmethod
    def _account_alias_scope(cls, obj):
        """单对象账户身份全列互核(iter221):account_id/owner_id/
        user_id/id 任一出现即须有效且全列一致;冲突或形态非法
        返回 (None, True) 作用域不可信,不得取首列。无任一列
        返回 (None, False)。"""
        if obj is None or isinstance(obj, (str, bytes, list, tuple, set)):
            return None, False
        _vals = set()
        for _k in cls._ACCOUNT_ALIASES:
            if isinstance(obj, dict):
                if _k not in obj or obj[_k] is None:
                    continue
                _v = obj[_k]
            else:
                if not hasattr(obj, _k):
                    continue
                _v = getattr(obj, _k)
                if _v is None:
                    continue
            _n = cls._norm_account_id(_v)
            if _n is None or isinstance(_v, (dict, list, tuple, set)):
                return None, True  # 身份列出现但空白/bool/容器=不可信
            _vals.add(_n)
        if len(_vals) > 1:
            return None, True
        return (next(iter(_vals)) if _vals else None), False

    @classmethod
    def _alert_account_id(cls, event):
        # alert 非 dict(字符串/列表/鸭子)不得 .get 崩溃:作用域未知返回 None,
        # 紧急平仓走只熔断路径,熔断/审计照常执行
        _alert = event.get('alert') if isinstance(event, dict) else getattr(event, 'alert', None)
        _val, _conflict = cls._account_alias_scope(_alert)
        return None if _conflict else _val

    @classmethod
    def _event_account_scope(cls, event):
        """返回 (account_id, conflict):event/alert 任一内部别名冲突,
        或两者账户不一致=冲突,作用域不可信,调用方只熔断+审计失败,
        不得任选其一撤单/平仓。"""
        _ev, _ev_conflict = cls._account_alias_scope(event)
        _alert = event.get('alert') if isinstance(event, dict) \
            else getattr(event, 'alert', None)
        _al, _al_conflict = cls._account_alias_scope(_alert)
        if _ev_conflict or _al_conflict:
            return None, True
        if _ev and _al and _ev != _al:
            return None, True
        return _ev or _al, False

    @classmethod
    def _single_account_id(cls, executor):
        """确认恰一账户并固定其 ID;未知/多账户/无 ID 返回 None。
        固定 ID 后显式传下游,TOCTOU 新增账户不得被 None=全账户一并平仓。"""
        if executor is None:
            return None
        try:
            from core.trading.account_manager import AccountManager as _AM
            _am = executor.service_container.try_resolve(_AM)
            _all = _am.get_all_accounts() if _am else []
            if isinstance(_all, (str, bytes, dict)) or _all is None:
                return None
            _all = list(_all)
            _live = [x for x in _all if x]
            if len(_live) != 1:
                return None
            _one = _live[0]
            if isinstance(_one, str):
                return cls._norm_account_id(_one)
            # 别名全列互核(iter221):account_id 与 id/owner/user
            # 冲突不得取首钉定,作用域未知只熔断
            _val, _conflict = cls._account_alias_scope(_one)
            return None if _conflict else _val
        except Exception:
            return None

    def _handle_risk_stop_trading(self, event):
        _gen = self._action_generation()
        if _gen is None:
            logger.error("RiskEventSubscriber已dispose,拒绝熔断事件"); return
        logger.warning(f"[RiskEventSubscriber] 收到停止交易事件: duration={getattr(event, 'duration_minutes', 30)}min")
        _ok, _detail = False, {}
        executor = self._resolve_executor()
        if executor is not None and not self._generation_ok(_gen):
            logger.error("RiskEventSubscriber已dispose,熔断动作前中止"); return
        _acct, _conflict = self._event_account_scope(event)
        if executor is not None:
            try:
                # 冲突时作用域不可信:只熔断(全账户保护性停开仓)+审计失败,
                # 不得任选 event/alert 其一冒充已按指定账户执行
                _hr = executor.halt_trading(
                    reason=f"停止交易事件 (duration={getattr(event, 'duration_minutes', 30)}min)",
                    duration_minutes=getattr(event, 'duration_minutes', 30),
                    account_id=None if _conflict else _acct)
                _halted = strict_bool(executor.is_halted(None if _conflict else _acct)) if hasattr(executor, 'is_halted') else (_hr is True)
                _detail = {'halted': _halted, 'account_id': _acct}
                if _conflict:
                    _detail['account_id_conflict'] = True
                    _detail['degraded'] = True
                _ok = _halted and not _conflict
                logger.critical("已执行风控响应: 熔断开仓(平仓豁免), 到期自动恢复")
            except Exception as e:
                _detail = {'error': str(e), 'account_id': _acct}
                if _conflict:
                    _detail['account_id_conflict'] = True
                logger.error(f"风控熔断执行失败: {e}")
        else:
            _detail = {'error': 'executor_unavailable', 'account_id': _acct}
            if _conflict:
                _detail['account_id_conflict'] = True
            logger.warning("OrderExecutor 不可用, 跳过熔断执行")
        self.last_stop_detail = _detail
        self._audit_logger._on_risk_stop_trading(event, success=_ok, detail=_detail)

    def _handle_risk_emergency_liquidation(self, event):
        _gen = self._action_generation()
        if _gen is None:
            logger.error("RiskEventSubscriber已dispose,拒绝紧急平仓事件"); return
        logger.critical(f"[RiskEventSubscriber] 收到紧急平仓事件: {getattr(event, 'alert', {})}")
        _detail = {}
        # 先熔断再撤单再平仓:先撤后熔断窗口内新开仓单不在已撤清单内。
        # event/alert 账户冲突=作用域不可信:只熔断+审计失败,不撤单平仓。
        _acct, _conflict = self._event_account_scope(event)
        executor = self._resolve_executor()
        if not self._generation_ok(_gen):
            logger.error("RiskEventSubscriber已dispose,紧急平仓动作前中止"); return
        _scope_unknown = False
        if not _acct and not _conflict:
            # 无账户时先确认恰一账户并固定其 ID 再熔断/撤单/平仓:
            # 仍传 None=全账户,确认后新增账户会被 TOCTOU 一并平仓
            _pinned = self._single_account_id(executor)
            if _pinned:
                _acct = _pinned
                _detail['account_scope_pinned'] = True
            else:
                _scope_unknown = True
        _detail['account_id'] = _acct
        if _conflict:
            _detail['account_id_conflict'] = True
            _detail['degraded'] = True
        if executor is not None:
            try:
                _halt_acct = None if (_conflict or _scope_unknown) else _acct
                _hr = executor.halt_trading(
                    reason="紧急平仓事件",
                    duration_minutes=getattr(event, 'duration_minutes', None),
                    account_id=_halt_acct)
                _detail['halted'] = strict_bool(executor.is_halted(_halt_acct)) if hasattr(executor, 'is_halted') else (_hr is True)
            except Exception as e:
                _detail['halt_error'] = str(e)
                logger.error(f"风控熔断执行失败: {e}")
        else:
            _detail['executor_error'] = 'executor_unavailable'
        if _conflict or _scope_unknown:
            # 账户作用域冲突/未知(查询失败/无管理器/空列表/多账户)一律只熔断,
            # 不得 fail-open 扩大到全部账户撤单/平仓
            if _scope_unknown:
                _detail['account_scope_missing'] = True
                _detail['account_scope_unknown'] = True
            logger.critical("紧急平仓事件账户冲突或作用域未知/多账户:只熔断,不扩大到全部账户撤单/平仓")
            self.last_emergency_detail = _detail
            self._audit_logger._on_risk_emergency_liquidation(event, success=False, detail=_detail)
            return
        order_service = self._resolve_order_service()
        if not self._generation_ok(_gen):
            logger.error("RiskEventSubscriber已dispose,撤单前中止"); return
        if order_service is not None:
            try:
                cancelled = order_service.cancel_all_active_orders(account_id=_acct)
                _detail['cancelled'] = cancelled
                _detail['cancel_detail'] = getattr(
                    order_service, 'last_cancel_all_detail', None)
                if cancelled is None or cancelled < 0:
                    logger.critical("风控响应: 活跃订单查询失败, 取消结果未知")
                else:
                    logger.critical(f"已执行风控响应: 取消活跃订单 {cancelled} 笔")
            except Exception as e:
                _detail['cancel_error'] = str(e)
                logger.error(f"取消活跃订单失败: {e}")
        else:
            _detail['cancel_error'] = 'order_service_unavailable'
            logger.warning("OrderService 不可用, 跳过平仓执行")
        if executor is not None and not self._generation_ok(_gen):
            logger.error("RiskEventSubscriber已dispose,平仓前中止"); return
        if executor is not None:
            try:
                result = executor.emergency_liquidate(reason="紧急平仓事件", account_id=_acct)
                _detail['liquidate'] = result
                logger.critical(f"紧急平仓单已生成: {result}")
            except Exception as e:
                _detail['liquidate_error'] = str(e)
                logger.critical(f"紧急平仓单生成失败: {e}")
        _liq = _detail.get('liquidate') or {}
        _cd = _detail.get('cancel_detail') or {}
        if not isinstance(_cd, dict):
            _cd = {'unknown': True}  # 回执形态未知不计撤单成功
        _cancel_ok = (isinstance(_detail.get('cancelled'), int) and not isinstance(_detail.get('cancelled'), bool)
                      and _detail['cancelled'] >= 0
                      and not _cd.get('unknown') and not _cd.get('failed')
                      and (_cd.get('total') is None
                           or _detail['cancelled'] >= _cd['total']))
        _sub = _liq.get('submitted') if isinstance(_liq, dict) else None
        _liq_ok = (bool(_liq) and isinstance(_liq,dict)
                   and ('success' not in _liq or strict_bool(_liq.get('success')))
                   and (_sub is None or (isinstance(_sub,int) and not isinstance(_sub,bool) and _sub >= 0))
                   and not strict_bool(_liq.get('degraded')) and not _liq.get('error')
                   and not _liq.get('failed') and not _liq.get('pending_reconcile')
                   and not _liq.get('skipped')
                   and not (_liq.get('positions') and not (isinstance(_sub,int) and _sub > 0)))
        _ok = strict_bool(_detail.get('halted')) and not _detail.get('liquidate_error') \
            and _cancel_ok and _liq_ok
        self.last_emergency_detail = _detail
        self._audit_logger._on_risk_emergency_liquidation(event, success=_ok, detail=_detail)

    def _resolve_executor(self):
        """防御式解析 OrderExecutor（未注册/不可用时返回 None）"""
        try:
            from core.containers import get_service_container
            container = get_service_container()
            if container is None:
                return None
            from core.trading.order_executor import OrderExecutor
            return container.try_resolve(OrderExecutor)
        except Exception as e:
            logger.warning(f"解析 OrderExecutor 失败: {e}")
            return None

    def _resolve_order_service(self):
        """防御式解析 OrderService（未注册/不可用时返回 None）"""
        try:
            from core.containers import get_service_container
            container = get_service_container()
            if container is None:
                return None
            from core.trading.order_service import OrderService
            return container.try_resolve(OrderService)
        except Exception as e:
            logger.warning(f"解析 OrderService 失败: {e}")
            return None

    def _handle_order_executed(self, event):
        if getattr(self,'_disposed',False): return
        logger.info(f"[RiskEventSubscriber] 订单执行: order_id={getattr(event, 'order_id', '')}")
        self._audit_logger._on_order_executed(event)

    def _handle_order_submitted_success(self, event):
        if getattr(self,'_disposed',False): return
        logger.info(f"[RiskEventSubscriber] 订单提交成功: order_id={getattr(event, 'order_id', '')}")
        self._audit_logger._on_order_submitted_success(event)

    def _handle_order_submitted_failed(self, event):
        if getattr(self,'_disposed',False): return
        logger.error(f"[RiskEventSubscriber] 订单提交失败: order_id={getattr(event, 'order_id', '')}, error={getattr(event, 'error', '')}")
        self._audit_logger._on_order_submitted_failed(event)

    def _handle_order_filled(self, event):
        if getattr(self,'_disposed',False): return
        logger.info(f"[RiskEventSubscriber] 订单成交: order_id={getattr(event, 'order_id', '')}, price={getattr(event, 'fill_price', 0)}")
        self._audit_logger._on_order_filled(event)

    def _handle_order_partially_filled(self, event):
        if getattr(self,'_disposed',False): return
        logger.info(f"[RiskEventSubscriber] 订单部分成交: order_id={getattr(event, 'order_id', '')}, qty={getattr(event, 'fill_quantity', 0)}")
        self._audit_logger._on_order_partially_filled(event)

    def _handle_order_cancelled(self, event):
        if getattr(self,'_disposed',False): return
        logger.info(f"[RiskEventSubscriber] 订单取消: order_id={getattr(event, 'order_id', '')}")
        self._audit_logger._on_order_cancelled(event)

    def _handle_order_cancel_failed(self, event):
        if getattr(self,'_disposed',False): return
        logger.error(f"[RiskEventSubscriber] 订单取消失败: order_id={getattr(event, 'order_id', '')}, error={getattr(event, 'error', '')}")
        self._audit_logger._on_order_cancel_failed(event)

    def _handle_order_terminal_state(self, event):
        if getattr(self,'_disposed',False): return
        logger.info(f"[RiskEventSubscriber] 订单终态: order_id={getattr(event, 'order_id', '')}, status={getattr(event, 'status', '')}")
        self._audit_logger._on_order_terminal_state(event)

    def _handle_batch_orders_success(self, event):
        if getattr(self,'_disposed',False): return
        logger.info(f"[RiskEventSubscriber] 批量订单成功: count={getattr(event, 'count', 0)}")
        self._audit_logger._on_batch_orders_success(event)

    def _handle_batch_orders_failed(self, event):
        if getattr(self,'_disposed',False): return
        logger.error(f"[RiskEventSubscriber] 批量订单失败: count={getattr(event, 'count', 0)}")
        self._audit_logger._on_batch_orders_failed(event)

    def _handle_trading_circuit_breaker(self, event):
        if getattr(self,'_disposed',False): return
        logger.critical(f"[RiskEventSubscriber] 交易接口熔断: asset_type={getattr(event, 'asset_type', '')}, consecutive_failures={getattr(event, 'consecutive_failures', 0)}")
        self._audit_logger._on_trading_circuit_breaker(event)

    def unsubscribe_all(self):
        """取消所有EventBus订阅;失败保留登记防 re-init 双订阅"""
        _failed = []
        for event_name, handler in self._subscriptions:
            try:
                _r = self._event_bus.unsubscribe(event_name, handler)
                if not __import__('core.bool_parsing', fromlist=['receipt_ok']).receipt_ok(
                        _r, none_ok=True):
                    raise RuntimeError('unsubscribe回执未确认')
                logger.debug(f"RiskEventSubscriber取消订阅: {event_name}")
            except Exception as e:
                logger.warning(f"RiskEventSubscriber取消订阅失败 {event_name}: {e}")
                _failed.append((event_name, handler))

        self._subscriptions = _failed
        self._initialized = False
        self._unsubscribe_failed = len(_failed)
        logger.info("RiskEventSubscriber已取消所有EventBus订阅")
        return len(_failed)

    def get_subscription_count(self) -> int:
        """获取当前订阅数量"""
        return len(self._subscriptions)

    def get_subscription_list(self) -> List[str]:
        """获取当前订阅的事件名称列表"""
        return [event_name for event_name, _ in self._subscriptions]

    def is_initialized(self) -> bool:
        """检查是否已初始化"""
        return self._initialized

    def dispose(self):
        """释放资源:先置终态递增世代(在途handler动作前复核中止),
        再退订/关审计;退订失败终态保留可重试退订不砖化订阅登记。
        与initialize共用_init_lock:dispose等待初始化完成,不留终态后订阅。"""
        with self._init_lock:
            return self._dispose_locked()

    def _dispose_locked(self):
        self._disposed = True
        self._generation = getattr(self, '_generation', 0) + 1
        if self.unsubscribe_all():
            logger.error("RiskEventSubscriber退订未完成,dispose未完成可重试")
            return False
        if self._audit_logger and getattr(self, '_owns_audit_logger', False):
            try:
                if self._audit_logger.close() is False:
                    logger.error("关闭审计日志记录器未完成: 仍有记录未落盘")
                    return False
            except Exception as e:
                logger.warning(f"关闭审计日志记录器失败: {e}")
                return False
        logger.info("RiskEventSubscriber已释放所有资源")
        return True


_global_risk_subscriber: Optional[RiskEventSubscriber] = None
_global_risk_subscriber_lock = threading.RLock()


def get_risk_event_subscriber(audit_logger: Optional[ComplianceAuditLogger] = None) -> RiskEventSubscriber:
    """获取全局风险事件订阅管理器"""
    global _global_risk_subscriber
    with _global_risk_subscriber_lock:
        if _global_risk_subscriber is None or getattr(_global_risk_subscriber, '_disposed', False) \
                or not _global_risk_subscriber.is_initialized():
            if _global_risk_subscriber is not None and _global_risk_subscriber.get_subscription_count():
                # 残留订阅未退净:先重试退订,失败抛错不返死实例冒充健康
                if _global_risk_subscriber.unsubscribe_all():
                    raise RuntimeError('RiskEventSubscriber残留订阅退订失败,拒绝返死实例')
            _global_risk_subscriber = RiskEventSubscriber(audit_logger=audit_logger)
            _global_risk_subscriber.initialize()
        return _global_risk_subscriber


def reset_risk_event_subscriber():
    """重置全局风险事件订阅管理器"""
    global _global_risk_subscriber
    with _global_risk_subscriber_lock:
        if _global_risk_subscriber is not None:
            _failed = _global_risk_subscriber.unsubscribe_all()
            if _failed:
                raise RuntimeError(f"退订失败{_failed}项,保留全局登记防双订阅")
            _global_risk_subscriber = None