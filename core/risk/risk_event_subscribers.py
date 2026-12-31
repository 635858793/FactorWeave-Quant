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
from loguru import logger

from core.events.event_bus import get_event_bus
from core.risk.compliance_audit_logger import ComplianceAuditLogger, get_audit_logger, EventType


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

        logger.info("RiskEventSubscriber初始化完成")

    def initialize(self):
        """初始化所有风险事件订阅"""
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
            self._event_bus.subscribe(event_name, handler)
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
            self._event_bus.subscribe(event_name, handler)
            self._subscriptions.append((event_name, handler))
            logger.debug(f"RiskEventSubscriber订阅订单事件: {event_name}")

    def _subscribe_trading_events(self):
        trading_events = [
            ('trading_interface_circuit_breaker', self._handle_trading_circuit_breaker),
        ]

        for event_name, handler in trading_events:
            if (event_name, handler) in self._subscriptions:
                continue
            self._event_bus.subscribe(event_name, handler)
            self._subscriptions.append((event_name, handler))
            logger.debug(f"RiskEventSubscriber订阅交易事件: {event_name}")

    def _handle_risk_monitor(self, event):
        logger.info(f"[RiskEventSubscriber] 收到风险监控事件: {getattr(event, 'alert', {})}")
        self._audit_logger._on_risk_monitor(event)

    def _handle_risk_reduce_position(self, event):
        logger.warning(f"[RiskEventSubscriber] 收到减仓事件: reduce_ratio={getattr(event, 'reduce_ratio', 0)}")
        # 自动减仓未接真执行(账户/比例/闸门待主人决策):仅告警,审计记未执行
        logger.critical("减仓事件仅告警未自动执行,需人工处理")
        self._audit_logger._on_risk_reduce_position(
            event, success=False,
            detail={'executed': False, 'reason': 'alert_only_auto_reduce_not_wired'})

    def _handle_risk_stop_trading(self, event):
        logger.warning(f"[RiskEventSubscriber] 收到停止交易事件: duration={getattr(event, 'duration_minutes', 30)}min")
        _ok, _detail = False, {}
        executor = self._resolve_executor()
        if executor is not None:
            try:
                executor.halt_trading(
                    reason=f"停止交易事件 (duration={getattr(event, 'duration_minutes', 30)}min)",
                    duration_minutes=getattr(event, 'duration_minutes', 30))
                _ok = bool(executor.is_halted()) if hasattr(executor, 'is_halted') else True
                _detail = {'halted': _ok}
                logger.critical("已执行风控响应: 熔断开仓(平仓豁免), 到期自动恢复")
            except Exception as e:
                _detail = {'error': str(e)}
                logger.error(f"风控熔断执行失败: {e}")
        else:
            _detail = {'error': 'executor_unavailable'}
            logger.warning("OrderExecutor 不可用, 跳过熔断执行")
        self._audit_logger._on_risk_stop_trading(event, success=_ok, detail=_detail)

    def _handle_risk_emergency_liquidation(self, event):
        logger.critical(f"[RiskEventSubscriber] 收到紧急平仓事件: {getattr(event, 'alert', {})}")
        _detail = {}
        # 先熔断再撤单再平仓:先撤后熔断窗口内新开仓单不在已撤清单内
        executor = self._resolve_executor()
        if executor is not None:
            try:
                executor.halt_trading(
                    reason="紧急平仓事件",
                    duration_minutes=getattr(event, 'duration_minutes', None))
                _detail['halted'] = bool(executor.is_halted()) if hasattr(executor, 'is_halted') else True
            except Exception as e:
                _detail['halt_error'] = str(e)
                logger.error(f"风控熔断执行失败: {e}")
        else:
            _detail['executor_error'] = 'executor_unavailable'
        order_service = self._resolve_order_service()
        if order_service is not None:
            try:
                cancelled = order_service.cancel_all_active_orders()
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
        if executor is not None:
            try:
                result = executor.emergency_liquidate(reason="紧急平仓事件")
                _detail['liquidate'] = result
                logger.critical(f"紧急平仓单已生成: {result}")
            except Exception as e:
                _detail['liquidate_error'] = str(e)
                logger.critical(f"紧急平仓单生成失败: {e}")
        _liq = _detail.get('liquidate') or {}
        _cd = _detail.get('cancel_detail') or {}
        _cancel_ok = (isinstance(_detail.get('cancelled'), int)
                      and _detail['cancelled'] >= 0
                      and not _cd.get('unknown') and not _cd.get('failed')
                      and (_cd.get('total') is None
                           or _detail['cancelled'] >= _cd['total']))
        _liq_ok = (bool(_liq) and not _liq.get('error')
                   and not _liq.get('failed') and not _liq.get('pending_reconcile')
                   and not _liq.get('skipped')
                   and not (_liq.get('positions') and not _liq.get('submitted')))
        _ok = bool(_detail.get('halted')) and not _detail.get('liquidate_error') \
            and _cancel_ok and _liq_ok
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
        logger.info(f"[RiskEventSubscriber] 订单执行: order_id={getattr(event, 'order_id', '')}")
        self._audit_logger._on_order_executed(event)

    def _handle_order_submitted_success(self, event):
        logger.info(f"[RiskEventSubscriber] 订单提交成功: order_id={getattr(event, 'order_id', '')}")
        self._audit_logger._on_order_submitted_success(event)

    def _handle_order_submitted_failed(self, event):
        logger.error(f"[RiskEventSubscriber] 订单提交失败: order_id={getattr(event, 'order_id', '')}, error={getattr(event, 'error', '')}")
        self._audit_logger._on_order_submitted_failed(event)

    def _handle_order_filled(self, event):
        logger.info(f"[RiskEventSubscriber] 订单成交: order_id={getattr(event, 'order_id', '')}, price={getattr(event, 'fill_price', 0)}")
        self._audit_logger._on_order_filled(event)

    def _handle_order_partially_filled(self, event):
        logger.info(f"[RiskEventSubscriber] 订单部分成交: order_id={getattr(event, 'order_id', '')}, qty={getattr(event, 'fill_quantity', 0)}")
        self._audit_logger._on_order_partially_filled(event)

    def _handle_order_cancelled(self, event):
        logger.info(f"[RiskEventSubscriber] 订单取消: order_id={getattr(event, 'order_id', '')}")
        self._audit_logger._on_order_cancelled(event)

    def _handle_order_cancel_failed(self, event):
        logger.error(f"[RiskEventSubscriber] 订单取消失败: order_id={getattr(event, 'order_id', '')}, error={getattr(event, 'error', '')}")
        self._audit_logger._on_order_cancel_failed(event)

    def _handle_order_terminal_state(self, event):
        logger.info(f"[RiskEventSubscriber] 订单终态: order_id={getattr(event, 'order_id', '')}, status={getattr(event, 'status', '')}")
        self._audit_logger._on_order_terminal_state(event)

    def _handle_batch_orders_success(self, event):
        logger.info(f"[RiskEventSubscriber] 批量订单成功: count={getattr(event, 'count', 0)}")
        self._audit_logger._on_batch_orders_success(event)

    def _handle_batch_orders_failed(self, event):
        logger.error(f"[RiskEventSubscriber] 批量订单失败: count={getattr(event, 'count', 0)}")
        self._audit_logger._on_batch_orders_failed(event)

    def _handle_trading_circuit_breaker(self, event):
        logger.critical(f"[RiskEventSubscriber] 交易接口熔断: asset_type={getattr(event, 'asset_type', '')}, consecutive_failures={getattr(event, 'consecutive_failures', 0)}")
        self._audit_logger._on_trading_circuit_breaker(event)

    def unsubscribe_all(self):
        """取消所有EventBus订阅;失败保留登记防 re-init 双订阅"""
        _failed = []
        for event_name, handler in self._subscriptions:
            try:
                self._event_bus.unsubscribe(event_name, handler)
                logger.debug(f"RiskEventSubscriber取消订阅: {event_name}")
            except Exception as e:
                logger.warning(f"RiskEventSubscriber取消订阅失败 {event_name}: {e}")
                _failed.append((event_name, handler))

        self._subscriptions = _failed
        self._initialized = bool(_failed)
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
        """释放资源（兼容ServiceContainer的dispose模式）"""
        self._disposed = True
        self.unsubscribe_all()
        if self._audit_logger:
            try:
                self._audit_logger.close()
            except Exception as e:
                logger.warning(f"关闭审计日志记录器失败: {e}")
        logger.info("RiskEventSubscriber已释放所有资源")


_global_risk_subscriber: Optional[RiskEventSubscriber] = None


def get_risk_event_subscriber(audit_logger: Optional[ComplianceAuditLogger] = None) -> RiskEventSubscriber:
    """获取全局风险事件订阅管理器"""
    global _global_risk_subscriber
    if _global_risk_subscriber is None or getattr(_global_risk_subscriber, '_disposed', False) \
            or not _global_risk_subscriber.is_initialized():
        if _global_risk_subscriber is not None and _global_risk_subscriber.get_subscription_count():
            return _global_risk_subscriber  # 退订失败登记未清,不新建防双订阅
        _global_risk_subscriber = RiskEventSubscriber(audit_logger=audit_logger)
        _global_risk_subscriber.initialize()
    return _global_risk_subscriber


def reset_risk_event_subscriber():
    """重置全局风险事件订阅管理器"""
    global _global_risk_subscriber
    if _global_risk_subscriber is not None:
        _failed = _global_risk_subscriber.unsubscribe_all()
        if _failed:
            raise RuntimeError(f"退订失败{_failed}项,保留全局登记防双订阅")
        _global_risk_subscriber = None