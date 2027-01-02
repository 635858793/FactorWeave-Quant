"""
订单监控器

负责实时监控订单状态（事件驱动 + 轻量级定时检查）
"""

from loguru import logger
from datetime import datetime, timedelta
from typing import List, Dict, Any, Optional
from dataclasses import dataclass
from enum import Enum
from collections import defaultdict, deque

from core.trading.order_models import Order, OrderStatus
from core.trading.order_repository import OrderRepository, get_order_repository
from core.containers import ServiceContainer
from core.events import EventBus


class AlertLevel(Enum):
    """告警级别"""
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


@dataclass
class OrderAlert:
    """订单告警"""
    alert_id: str
    order_id: str
    alert_level: AlertLevel
    alert_type: str
    alert_message: str
    alert_time: datetime
    order_info: Dict[str, Any]
    details: Dict[str, Any] = None

    def __post_init__(self):
        if self.details is None:
            self.details = {}

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'alert_id': self.alert_id,
            'order_id': self.order_id,
            'alert_level': self.alert_level.value,
            'alert_type': self.alert_type,
            'alert_message': self.alert_message,
            'alert_time': self.alert_time.isoformat(),
            'order_info': __import__('copy').deepcopy(self.order_info),
            'details': __import__('copy').deepcopy(self.details)
        }


class OrderMonitor:
    """订单监控器（事件驱动 + 轻量级定时检查）"""

    # R237-P1 修复: 类级默认 _disposed (R235-D 标杆模式, 防御 __new__ 绕过 __init__ 的场景)
    _disposed = False

    def __init__(self, service_container: ServiceContainer, event_bus: EventBus):
        # R237-P1 修复: _disposed 标志 (R78 铁律 #6 幂等短路 + R233 §13.4 dispose 链)
        self._disposed = False
        self.service_container = service_container
        self.event_bus = event_bus

        self.repository: OrderRepository = None

        self._alerts = deque(maxlen=1000)  # 事件路径append也受上限,不靠check_orders截断
        self._monitoring_enabled = True

        # 优化：使用更长的检查间隔，因为主要依赖事件驱动
        self._check_interval = 300  # 检查间隔（秒）- 改为5分钟
        self._last_check_time = datetime.now()
        self.last_check_error = None  # 与真无告警区分

        # 跟踪订单的创建时间，用于超时检查
        self._order_create_times: Dict[str, datetime] = {}
        # 已提交超时从提交时间计,不从创建时间(长待处理后刚提交不误报)
        self._order_submit_times: Dict[str, datetime] = {}

        self._config = self._load_config()
        self._alerted_keys = {}  # key->alerted_at,恢复后可再告警
        self._initialize()
        self._reload_active_orders()

        logger.info("订单监控器初始化完成（事件驱动模式）")

    def _load_config(self) -> Dict[str, Any]:
        """加载配置"""
        return {
            'monitoring_enabled': True,
            'check_interval': 300,  # 检查间隔（秒）- 改为5分钟
            'pending_timeout': 300,  # 待处理超时（秒）
            'submitted_timeout': 600,  # 已提交超时（秒）
            'partial_fill_timeout': 900,  # 部分成交超时（秒）
            'enable_alerts': True,
            'alert_threshold': {
                'pending_orders': 10,
                'rejected_orders': 5,
                'cancelled_orders': 10
            }
        }

    _SUBSCRIPTIONS = ('order_created', 'order_submitted', 'order_filled',
                      'order_partially_filled', 'order_cancelled',
                      'order_submitted_failed', 'order_updated')

    def _handler_for(self, name):
        return getattr(self, '_on_' + name)

    def _subscription_counts(self):
        """每事件本监控器订阅份数;_handlers不可读返None(未知不冒充)。"""
        handlers = getattr(self.event_bus, '_handlers', None)
        if not isinstance(handlers, dict):
            return None
        return {n: sum(1 for h in handlers.get(n, [])
                       if getattr(h, 'handler', None) == self._handler_for(n))
                for n in self._SUBSCRIPTIONS}

    def _subscriptions_present(self) -> bool:
        _counts = self._subscription_counts()
        if _counts is None:
            return False
        return all(_counts[n] >= 1 for n in self._SUBSCRIPTIONS)

    def _initialize(self):
        """初始化/重订阅:只订缺失项(部分外部退订后不重复订其余项),
        订阅回执receipt_ok(none_ok);部分失败回滚本次新订项。"""
        self.repository = get_order_repository(self.service_container, self.event_bus)
        _counts = self._subscription_counts()
        _tracked = self.__dict__.setdefault('_subscribed_names', set())
        _missing = [n for n in self._SUBSCRIPTIONS
                    if (_counts[n] == 0 if _counts is not None
                        else n not in _tracked)]
        done = []
        try:
            for name in _missing:
                _r = self.event_bus.subscribe(name, self._handler_for(name))
                if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(_r, none_ok=True):
                    raise RuntimeError(f'subscribe回执失败:{name}:{_r!r}')
                done.append(name); _tracked.add(name)
        except Exception:
            for name in done:
                try:
                    self.event_bus.unsubscribe(name, self._handler_for(name))
                    _tracked.discard(name)
                except Exception:
                    pass
            raise
        logger.info("订单监控器已订阅所有订单事件")

    def _reload_active_orders(self):
        try:
            for _o in self.repository.get_active_orders():
                _k=(str(getattr(_o,'account_id','') or ''),str(getattr(getattr(_o,'asset_type',None),'value',getattr(_o,'asset_type','')) or ''),_o.order_id)
                if _k not in self._order_create_times and len(self._order_create_times)>=10000: self._tracking_evicted=getattr(self,'_tracking_evicted',0)+1; continue
                self._order_create_times.setdefault(_k, _o.create_time)
        except Exception as e:
            self.last_check_error = f'reload_active_failed:{e}'
            logger.error(self.last_check_error)

    def start_monitoring(self) -> bool:
        """开始监控; stop后重订阅, dispose后拒绝假启动"""
        if getattr(self, '_disposed', False):
            logger.error("订单监控已dispose,拒绝假启动")
            return False
        if getattr(self.event_bus, '_disposed', False):
            logger.error("事件总线已dispose,订单监控拒绝假启动")
            self.last_check_error = 'event_bus_disposed'
            return False
        if not self._monitoring_enabled or not self._subscriptions_present():
            # stop已退订/外部清订阅:重订阅并回读确认,不自报健康
            try:
                self._initialize()
            except Exception as e:
                self.last_check_error = f'start_monitoring_failed:{e}'
                logger.error(self.last_check_error)
                return False
            self._reload_active_orders()
            if not self._subscriptions_present():
                self.last_check_error = 'subscriptions_missing_after_start'
                logger.error(self.last_check_error)
                return False
        self._monitoring_enabled = True
        logger.info("订单监控已启动（事件驱动 + 轻量级定时检查）")
        return True

    def stop_monitoring(self) -> bool:
        """停止监控:逐事件循环退订至回读为0(重复订阅不残留),
        回执receipt_ok(none_ok);部分失败回滚本次已退项并报False。"""
        self._monitoring_enabled = False
        _removed = []  # 本次真退掉的份数,失败回滚按份数重订
        try:
            for _n in self._SUBSCRIPTIONS:
                _h = self._handler_for(_n)
                for _attempt in range(100):
                    _counts = self._subscription_counts()
                    if _counts is not None and _counts[_n] == 0:
                        break
                    _r = self.event_bus.unsubscribe(_n, _h)
                    if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(_r, none_ok=True):
                        raise RuntimeError(f'unsubscribe回执失败:{_n}:{_r!r}')
                    _removed.append(_n)
                    if _counts is None:
                        break  # 无回读面:一次回执成功即止,不盲目循环
                else:
                    raise RuntimeError(f'unsubscribe循环未退净:{_n}')
            _counts = self._subscription_counts()
            if _counts is not None and any(_counts[n] > 0 for n in self._SUBSCRIPTIONS):
                raise RuntimeError(f'stop后仍有订阅残留:{_counts}')
            self.__dict__.setdefault('_subscribed_names', set()).clear()
        except Exception as e:
            logger.error(f"取消订阅事件失败: {e}")
            _rb_failed = []
            for _n in _removed:
                try:
                    _r = self.event_bus.subscribe(_n, self._handler_for(_n))
                    if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(_r, none_ok=True):
                        _rb_failed.append(_n)
                    else:
                        self.__dict__.setdefault('_subscribed_names', set()).add(_n)
                except Exception:
                    _rb_failed.append(_n)
            # 回滚完整才恢复启用;不完整保持停用待start只订缺失修复
            self._monitoring_enabled = not _rb_failed
            self.last_check_error = f'stop_monitoring_partial:{e}' + (
                f';rollback_failed:{_rb_failed}' if _rb_failed else '')
            return False
        logger.info("订单监控已停止"); return True

    def dispose(self) -> bool:
        """R237-P1 修复: dispose 链 (R78 铁律 #6 幂等短路 + R233 §13.4 业务核心)

        释放订单监控器资源:
        1. _disposed 标志幂等短路 (重复 dispose 不抛错)
        2. 停止监控 + 取消全部 7 个事件订阅 (R8 §8.1 铁律 #1)
        3. 清空业务数据 _alerts / _order_create_times (内存泄漏防御)
        4. 失败仅 warning 不抛 (R117-HVD-69 P1 模板)
        """
        if self._disposed:
            return True
        try:
            if self.stop_monitoring() is False: return False
            self._alerts.clear(); self._order_create_times.clear()
        except Exception as e:
            # 停监控/退订失败不得阻断业务数据清空
            logger.warning(f"OrderMonitor.dispose 停监控失败: {e}", exc_info=True)
            return False
        self._disposed = True
        logger.info("订单监控器已释放"); return True

    def check_orders(self) -> List[OrderAlert]:
        """
        检查订单（轻量级：只检查超时订单）

        优化说明：
        - 不再查询所有活跃订单
        - 只检查已跟踪的订单是否超时
        - 大幅减少数据库查询
        """
        if not self._monitoring_enabled:
            self.last_check_error = 'monitoring_disabled'
            self.last_check_assessed = False
            return []

        try:
            logger.debug("开始轻量级订单超时检查")

            alerts = []

            # 优化：只检查可能超时的订单
            now = datetime.now()
            orders_to_check = []

            # 检查待处理超时
            pending_timeout = self._config['pending_timeout']
            for _key, create_time in self._order_create_times.items():
                order_id = _key[2] if isinstance(_key,tuple) else _key
                elapsed = (now - create_time).total_seconds()
                if elapsed > pending_timeout:
                    orders_to_check.append(order_id)

            _err_before = self.last_check_error
            self._reload_active_orders()
            _reload_failed = self.last_check_error not in (None, _err_before) or (
                self.last_check_error and str(self.last_check_error).startswith('reload_active_failed'))
            _snapshot = {}
            for _key in list(self._order_create_times.keys()):
                order_id = _key[2] if isinstance(_key,tuple) else _key
                _acct = _key[0] if isinstance(_key,tuple) and _key[0] else None
                try:
                    order = self.repository.get_order(order_id, raise_on_error=True, account_id=_acct)
                except Exception as _oe:
                    self.last_check_error = f'order_check_failed:{order_id}:{_oe}'
                    continue  # 单条坏单隔离,不拖死整轮
                _snapshot[_key] = order
                if order and order.is_active:
                    for _a in self._check_order_timeout(order, now) + self._check_abnormal_orders([order]):
                        _k = (getattr(order,'account_id',None), _a.order_id, _a.alert_type)
                        _prev = self._alerted_keys.get(_k)
                        if _prev is not None and 0 <= (now - _prev).total_seconds() < 3600:
                            continue
                        self._alerts.append(_a)
                        _sent=self._send_alert(_a)
                        if _sent is not False:
                            self._alerted_keys[_k] = now
                        alerts.append(_a)
            # 数量阈值告警(此前_check_order_quantity无活调用恒失效)
            try:
                for _a in self._check_order_quantity():
                    _k=(None,_a.order_id,_a.alert_type)
                    _prev=self._alerted_keys.get(_k)
                    if _prev is not None and 0 <= (now-_prev).total_seconds() < 3600:
                        continue
                    self._alerts.append(_a)
                    if self._send_alert(_a) is not False:
                        self._alerted_keys[_k]=now
                    alerts.append(_a)
            except Exception as _qe:
                self.last_check_error=f'quantity_check_failed:{_qe}'
                logger.error(f"订单数量检查失败: {_qe}")
            pass  # deque maxlen自动淘汰
            # 去重表过期清理防无限增长
            self._alerted_keys={k:v for k,v in self._alerted_keys.items() if (now-v).total_seconds()<86400}

            # 清理已完成的订单(复用本轮快照,不再2N查单)
            self._cleanup_completed_orders(_snapshot)

            self._last_check_time = datetime.now()
            if not _reload_failed and not str(self.last_check_error or '').startswith(('quantity_check_failed','order_check_failed')):
                self.last_check_error = None  # reload/数量失败不洗白错误标记
            logger.debug(f"轻量级订单检查完成: 发现 {len(alerts)} 个告警")
            return alerts

        except Exception as e:
            logger.error(f"检查订单异常: {e}")
            self.last_check_error = str(e)
            return []

    def _submitted_reference_time(self, order, now):
        """提交时间:事件记录>metadata submitted_at>execute_time>
        update_time>create_time。未来戳返回 (create_time, True)。"""
        _cands = []
        _reg = getattr(self, '_order_submit_times', None) or {}
        # 全身份匹配(account+asset+order_id):只比 order_id 会把同号
        # 其他账户的提交戳串进来假超时;身份不全不扩大匹配。
        _acct = str(getattr(order, 'account_id', '') or '')
        _at = getattr(order, 'asset_type', None)
        _at = str(getattr(_at, 'value', _at) or '')
        _oid = getattr(order, 'order_id', '')
        if _acct.strip() and _at.strip() and str(_oid).strip():
            _v = _reg.get((_acct, _at, _oid))
            if isinstance(_v, datetime):
                _cands.append(_v)
        _meta = getattr(order, 'metadata', None) or {}
        if isinstance(_meta, dict):
            for _k in ('submitted_at', 'submit_time', 'submitted_time'):
                _v = _meta.get(_k)
                if isinstance(_v, datetime):
                    _cands.append(_v)
                elif isinstance(_v, str) and _v.strip():
                    try:
                        _cands.append(datetime.fromisoformat(_v.strip()))
                    except ValueError:
                        pass
        for _attr in ('execute_time', 'update_time'):
            _v = getattr(order, _attr, None)
            if isinstance(_v, datetime):
                _cands.append(_v)
        _create = getattr(order, 'create_time', None)
        _valid = []
        for _v in _cands:
            try:
                if _create is not None and _v < _create:
                    continue
                _valid.append(_v)
            except TypeError:
                continue
        if not _valid:
            return _create, False
        _ref = min(_valid)  # 最早的提交证据,不被后续update刷新永鲜
        try:
            if (_ref - now).total_seconds() > 60:
                return _create, True
        except TypeError:
            return _create, True
        return _ref, False

    def _check_order_timeout(self, order: Order, now: datetime) -> List[OrderAlert]:
        """检查单个订单是否超时"""
        alerts = []

        elapsed_time = (now - order.create_time).total_seconds()
        if elapsed_time < -60:  # 未来创建时间:监控不得失明
            alerts.append(OrderAlert(
                alert_id=f"ALT{order.order_id}-future-ts", order_id=order.order_id,
                alert_level=AlertLevel.ERROR, alert_type="FUTURE_TIMESTAMP",
                alert_message=f"订单 {order.order_id} 创建时间在未来 ({elapsed_time:.0f}s),时钟/数据异常待核",
                alert_time=now,
                order_info={'order_id': order.order_id, 'stock_code': order.stock_code, 'elapsed_time': elapsed_time},
                details={'future_seconds': -elapsed_time}))
            return alerts

        if order.order_status == OrderStatus.PENDING:
            timeout = self._config['pending_timeout']
            if elapsed_time > timeout:
                alert = OrderAlert(
                    alert_id=f"ALT{datetime.now().strftime('%Y%m%d%H%M%S')}-{__import__('uuid').uuid4().hex[:8]}",
                    order_id=order.order_id,
                    alert_level=AlertLevel.WARNING,
                    alert_type="PENDING_TIMEOUT",
                    alert_message=f"订单 {order.order_id} 待处理超时 ({elapsed_time:.0f}s)",
                    alert_time=now,
                    order_info={
                        'order_id': order.order_id,
                        'stock_code': order.stock_code,
                        'order_type': order.order_type.value,
                        'order_quantity': order.order_quantity,
                        'elapsed_time': elapsed_time
                    },
                    details={'timeout': timeout}
                )
                alerts.append(alert)

        elif order.order_status == OrderStatus.SUBMITTED:
            timeout = self._config['submitted_timeout']
            _ref, _future = self._submitted_reference_time(order, now)
            if _future:
                alerts.append(OrderAlert(
                    alert_id=f"ALT{order.order_id}-future-submit",
                    order_id=order.order_id, alert_level=AlertLevel.WARNING,
                    alert_type="FUTURE_SUBMIT_TIME",
                    alert_message=f"订单 {order.order_id} 提交时间在未来,按创建时间计时",
                    alert_time=now, order_info={'order_id': order.order_id},
                    details={}))
            _elapsed = (now - _ref).total_seconds() if _ref else elapsed_time
            if _elapsed > timeout:
                alert = OrderAlert(
                    alert_id=f"ALT{datetime.now().strftime('%Y%m%d%H%M%S')}-{__import__('uuid').uuid4().hex[:8]}",
                    order_id=order.order_id,
                    alert_level=AlertLevel.ERROR,
                    alert_type="SUBMITTED_TIMEOUT",
                    alert_message=f"订单 {order.order_id} 已提交超时 ({_elapsed:.0f}s)",
                    alert_time=now,
                    order_info={
                        'order_id': order.order_id,
                        'stock_code': order.stock_code,
                        'order_type': order.order_type.value,
                        'order_quantity': order.order_quantity,
                        'elapsed_time': _elapsed
                    },
                    details={'timeout': timeout, 'reference': 'submitted_at'}
                )
                alerts.append(alert)

        elif order.order_status == OrderStatus.PARTIALLY_FILLED:
            timeout = self._config['partial_fill_timeout']
            _ref = order.update_time or order.create_time
            if _ref and (_ref - now).total_seconds() > 60:
                alerts.append(OrderAlert(
                    alert_id=f"ALT{order.order_id}-future", order_id=order.order_id,
                    alert_level=AlertLevel.WARNING, alert_type="FUTURE_UPDATE_TIME",
                    alert_message=f"订单 {order.order_id} update_time在未来,按create_time计时不得永鲜",
                    alert_time=now, order_info={'order_id': order.order_id}, details={}))
                _ref = order.create_time
            _elapsed = (now - _ref).total_seconds() if _ref else timeout + 1
            if _elapsed > timeout:
                alerts.append(OrderAlert(
                    alert_id=f"ALT{order.order_id}-partial",
                    order_id=order.order_id, alert_level=AlertLevel.WARNING,
                    alert_type="PARTIAL_FILL_TIMEOUT",
                    alert_message=f"订单 {order.order_id} 部分成交超时 ({_elapsed:.0f}s)",
                    alert_time=now,
                    order_info={'order_id': order.order_id, 'stock_code': order.stock_code, 'elapsed_time': _elapsed},
                    details={'timeout': timeout}))
        return alerts

    def _cleanup_completed_orders(self, _snapshot=None):
        """清理已完成的订单"""
        try:
            completed_statuses = [
                OrderStatus.FILLED,
                OrderStatus.CANCELLED,
                OrderStatus.REJECTED,
                OrderStatus.EXPIRED,
                OrderStatus.FAILED
            ]

            _now = datetime.now()
            for _key in list(self._order_create_times.keys()):
                order_id = _key[2] if isinstance(_key,tuple) else _key
                _acct = _key[0] if isinstance(_key,tuple) and _key[0] else None
                if _snapshot is not None and _key in _snapshot:
                    order = _snapshot[_key]
                else:
                    try:
                        order = self.repository.get_order(order_id, account_id=_acct)
                    except Exception:
                        continue
                if order and order.order_status in completed_statuses:
                    del self._order_create_times[_key]
                elif order is None and (_now - self._order_create_times[_key]).total_seconds() > 86400:
                    # 已删/查不到的订单条目超龄摘除,防无界+每轮全表查单
                    del self._order_create_times[_key]
                    self._tracking_evicted = getattr(self, '_tracking_evicted', 0) + 1

        except Exception as e:
            logger.error(f"清理已完成订单失败: {e}")

    def _check_timeout_orders(self, orders: List[Order]) -> List[OrderAlert]:
        """检查超时订单(与单单检查同一口径,已提交从提交时间计)"""
        now = datetime.now()
        alerts = []
        for order in orders:
            alerts.extend(self._check_order_timeout(order, now))
        return alerts


    @staticmethod
    def _price_abnormal(order) -> bool:
        """bool/非有限/负/超上限异常;市价单 price=0 合法不误报,
        限价单 <0.01(一分 tick 以下)异常。"""
        import math as _m
        _p = getattr(order, 'order_price', None)
        if isinstance(_p, bool) or not isinstance(_p, (int, float)) \
                or not _m.isfinite(float(_p)) or float(_p) < 0 or float(_p) > 1000000:
            return True
        if float(_p) < 0.01:
            _cat = getattr(order, 'order_category', None)
            _cat = str(getattr(_cat, 'value', _cat) or '').lower()
            if _cat != 'market':
                _meta = getattr(order, 'metadata', None) or {}
                _cat = str(_meta.get('order_category', '')).lower() if isinstance(_meta, dict) else ''
            return _cat != 'market'
        return False

    def _check_abnormal_orders(self, orders: List[Order]) -> List[OrderAlert]:
        """检查异常订单"""
        alerts = []
        now = datetime.now()

        for order in orders:
            # 检查部分成交超时
            if order.order_status == OrderStatus.PARTIALLY_FILLED:
                _ref = order.update_time
                if _ref and (_ref - now).total_seconds() > 60:
                    _ref = order.create_time  # 未来戳不得永鲜,按创建时间计超时
                elapsed_time = (now - _ref).total_seconds() if _ref else float('inf')
                timeout = self._config['partial_fill_timeout']

                if elapsed_time > timeout:
                    alert = OrderAlert(
                        alert_id=f"ALT{datetime.now().strftime('%Y%m%d%H%M%S')}-{__import__('uuid').uuid4().hex[:8]}",
                        order_id=order.order_id,
                        alert_level=AlertLevel.WARNING,
                        alert_type="PARTIAL_FILL_TIMEOUT",
                        alert_message=f"订单 {order.order_id} 部分成交超时 ({elapsed_time:.0f}s)",
                        alert_time=now,
                        order_info={
                            'order_id': order.order_id,
                            'stock_code': order.stock_code,
                            'filled_quantity': order.filled_quantity,
                            'order_quantity': order.order_quantity,
                            'fill_ratio': order.fill_ratio,
                            'elapsed_time': elapsed_time
                        },
                        details={'timeout': timeout}
                    )
                    alerts.append(alert)

            # 检查价格异常
            if self._price_abnormal(order):
                alert = OrderAlert(
                    alert_id=f"ALT{datetime.now().strftime('%Y%m%d%H%M%S')}-{__import__('uuid').uuid4().hex[:8]}",
                    order_id=order.order_id,
                    alert_level=AlertLevel.ERROR,
                    alert_type="ABNORMAL_PRICE",
                    alert_message=f"订单 {order.order_id} 价格异常: {order.order_price}",
                    alert_time=now,
                    order_info={
                        'order_id': order.order_id,
                        'stock_code': order.stock_code,
                        'order_price': order.order_price
                    }
                )
                alerts.append(alert)

        return alerts

    def _check_order_quantity(self) -> List[OrderAlert]:
        """检查订单数量"""
        alerts = []

        try:
            from core.trading.order_models import OrderQuery

            # 检查待处理订单数量(分页拉全:单页1000静默截断计数失真,迭代109)
            def _paged_count(_status, _cap, _since=None):
                try:
                    return len(self.repository.iter_orders(OrderQuery(
                        order_status=_status, start_time=_since, sort_order='asc'), max_total=_cap)), False
                except RuntimeError as _e:
                    if '上限' in str(_e):
                        return _cap + 1, True  # 至少 cap+1,非编造精确计数
                    raise  # DB 故障不伪造超阈值计数
            threshold = self._config['alert_threshold']['pending_orders']
            pending_count, _pending_trunc = _paged_count(OrderStatus.PENDING, int(threshold)+1)
            pending_orders = [None] * pending_count
            if len(pending_orders) > threshold:
                alert = OrderAlert(
                    alert_id=f"ALT{datetime.now().strftime('%Y%m%d%H%M%S')}-{__import__('uuid').uuid4().hex[:8]}",
                    order_id="SYSTEM",
                    alert_level=AlertLevel.WARNING,
                    alert_type="TOO_MANY_PENDING_ORDERS",
                    alert_message=f"待处理订单数量过多: {len(pending_orders)}",
                    alert_time=datetime.now(),
                    order_info={'pending_orders_count': len(pending_orders),
                                'count_at_least': _pending_trunc},
                    details={'threshold': threshold, 'truncated': _pending_trunc}
                )
                alerts.append(alert)

            # 检查被拒绝订单数量（最近1小时）
            one_hour_ago = datetime.now() - timedelta(hours=1)
            threshold = self._config['alert_threshold']['rejected_orders']
            _rej_count, _rej_trunc = _paged_count(
                OrderStatus.REJECTED, int(threshold)+1, _since=one_hour_ago)
            recent_rejected = [None] * _rej_count
            if len(recent_rejected) > threshold:
                alert = OrderAlert(
                    alert_id=f"ALT{datetime.now().strftime('%Y%m%d%H%M%S')}-{__import__('uuid').uuid4().hex[:8]}",
                    order_id="SYSTEM",
                    alert_level=AlertLevel.ERROR,
                    alert_type="TOO_MANY_REJECTED_ORDERS",
                    alert_message=f"最近1小时被拒绝订单数量过多: {len(recent_rejected)}",
                    alert_time=datetime.now(),
                    order_info={'rejected_orders_count': len(recent_rejected),
                                'count_at_least': _rej_trunc},
                    details={'threshold': threshold, 'time_range': '1 hour',
                             'truncated': _rej_trunc}
                )
                alerts.append(alert)

            # 其余已配置阈值真检查(cancelled 默认在列;submitted/partial/
            # failed/total 配置后生效,不再是死控件假应用)
            _thr_cfg = self._config.get('alert_threshold', {})
            _extra = [
                ('cancelled_orders', OrderStatus.CANCELLED, one_hour_ago, 'TOO_MANY_CANCELLED_ORDERS'),
                ('submitted_orders', OrderStatus.SUBMITTED, None, 'TOO_MANY_SUBMITTED_ORDERS'),
                ('partial_fill_orders', OrderStatus.PARTIALLY_FILLED, None, 'TOO_MANY_PARTIAL_FILL_ORDERS'),
                ('failed_orders', OrderStatus.FAILED, one_hour_ago, 'TOO_MANY_FAILED_ORDERS'),
            ]
            for _key, _status, _since, _atype in _extra:
                if _key not in _thr_cfg:
                    continue
                _thr = _thr_cfg[_key]
                _cnt, _trunc = _paged_count(_status, int(_thr) + 1, _since=_since)
                if _cnt > _thr:
                    alerts.append(OrderAlert(
                        alert_id=f"ALT{datetime.now().strftime('%Y%m%d%H%M%S')}-{__import__('uuid').uuid4().hex[:8]}",
                        order_id="SYSTEM", alert_level=AlertLevel.WARNING,
                        alert_type=_atype,
                        alert_message=f"{_key} 数量过多: {_cnt}",
                        alert_time=datetime.now(),
                        order_info={f'{_key}_count': _cnt, 'count_at_least': _trunc},
                        details={'threshold': _thr, 'truncated': _trunc}))
            if 'total_orders' in _thr_cfg:
                _thr = _thr_cfg['total_orders']
                _cnt, _trunc = _paged_count(None, int(_thr) + 1)
                if _cnt > _thr:
                    alerts.append(OrderAlert(
                        alert_id=f"ALT{datetime.now().strftime('%Y%m%d%H%M%S')}-{__import__('uuid').uuid4().hex[:8]}",
                        order_id="SYSTEM", alert_level=AlertLevel.WARNING,
                        alert_type="TOO_MANY_TOTAL_ORDERS",
                        alert_message=f"订单总数过多: {_cnt}",
                        alert_time=datetime.now(),
                        order_info={'total_orders_count': _cnt, 'count_at_least': _trunc},
                        details={'threshold': _thr, 'truncated': _trunc}))

        except Exception as e:
            # DB故障不得吞成计数0无异常假健康
            self.last_check_error = f'quantity_check_failed:{e}'
            logger.error(f"检查订单数量异常: {e}")
            raise

        return alerts

    def _send_alert(self, alert: OrderAlert):
        """发送告警"""
        from core.bool_parsing import strict_bool as _sb
        if not _sb(self._config.get('enable_alerts', True)):
            return False

        try:
            # 发布告警事件:回执有错标降级,不冒充已送达
            _receipt = self.event_bus.publish('order_alert', **alert.to_dict())
            from core.bool_parsing import receipt_delivered as _rd
            if not _rd(_receipt):
                self.last_alert_publish_error = f"order_alert: undelivered {_receipt!r}"
                logger.error(self.last_alert_publish_error)
                return False
            self.last_alert_publish_error = None
            # 根据告警级别记录日志
            if alert.alert_level == AlertLevel.INFO:
                logger.info(f"订单告警: {alert.alert_message}")
            elif alert.alert_level == AlertLevel.WARNING:
                logger.warning(f"订单告警: {alert.alert_message}")
            elif alert.alert_level == AlertLevel.ERROR:
                logger.error(f"订单告警: {alert.alert_message}")
            elif alert.alert_level == AlertLevel.CRITICAL:
                logger.critical(f"订单告警: {alert.alert_message}")

            return True
        except Exception as e:
            self.last_alert_publish_error = str(e)
            logger.error(f"发送告警异常: {e}")
            return False

    def get_alerts(self, limit: int = 100) -> List[OrderAlert]:
        """获取告警(limit<=0返回空,不返回全部;深拷贝防活引用)"""
        import copy as _copy
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            return []
        return _copy.deepcopy(list(self._alerts)[-limit:] if isinstance(limit,int) and not isinstance(limit,bool) and limit>0 else [])

    def get_alerts_by_order(self, order_id: str) -> List[OrderAlert]:
        """获取订单告警"""
        import copy as _copy
        return _copy.deepcopy([alert for alert in self._alerts if alert.order_id == order_id])

    def get_alerts_by_level(self, level: AlertLevel, limit: int = 100) -> List[OrderAlert]:
        """获取级别告警"""
        import copy as _copy
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            return []
        return _copy.deepcopy([alert for alert in self._alerts if alert.alert_level == level][-limit:] if isinstance(limit,int) and not isinstance(limit,bool) and limit>0 else [])

    def clear_old_alerts(self, days: int = 7):
        """清理旧告警;非法/异常返 -1(不假报删0条),days 上限3650。"""
        if isinstance(days,bool) or not isinstance(days,int) or days<0 or days>3650:
            logger.error(f"清理旧告警days非法: {days!r}"); return -1
        try:
            from datetime import timezone as _tz
            cutoff_time = datetime.now(_tz.utc) - timedelta(days=days)
            def _instant(_t):
                if not isinstance(_t, datetime):
                    raise ValueError(f'alert_time须datetime: {_t!r}')
                # naive 按本地时区解释、aware 按偏移,统一 UTC 瞬间比较
                return (_t if _t.tzinfo else _t.astimezone()).astimezone(_tz.utc)
            old_count = len(self._alerts)
            _kept = [a for a in self._alerts if _instant(a.alert_time) >= cutoff_time]
            self._alerts = deque(_kept, maxlen=1000)
            new_count = len(self._alerts)
            logger.info(f"清理旧告警: 删除 {old_count - new_count} 条，保留 {new_count} 条")
            return old_count-new_count
        except Exception as e:
            logger.error(f"清理旧告警异常: {e}")
            return -1

    def generate_monitoring_report(self) -> Dict[str, Any]:
        """生成监控报告(iter216):时间统一归一 aware UTC
        (naive 按本地时区解释),窗口 [now-1h, now]/[now-1d, now]
        未来告警/订单不计入最近窗口并标 degraded,aware 告警
        不再整份报告报错;非法时间逐条隔离计数。"""
        try:
            from core.trading.order_models import OrderQuery
            from datetime import timezone as _tz_om

            def _instant(_t):
                if not isinstance(_t, datetime):
                    return None
                return (_t if _t.tzinfo else _t.astimezone()).astimezone(_tz_om.utc)

            now = datetime.now(_tz_om.utc)
            one_hour_ago = now - timedelta(hours=1)
            one_day_ago = now - timedelta(days=1)
            _degraded = []

            active_orders = self.repository.get_active_orders()

            # 仓储查询仍传 naive 本地界(兼容存量比较),精确窗口
            # 过滤在下方按 UTC 瞬间做,未来订单排除
            _query_since = datetime.now() - timedelta(days=1)
            _fetched = list(self.repository.iter_orders(
                OrderQuery(start_time=_query_since, sort_order='asc')))
            daily_orders, _future_orders, _bad_orders = [], 0, 0
            for _o in _fetched:
                _ct = _instant(getattr(_o, 'create_time', None))
                if _ct is None:
                    _bad_orders += 1
                elif _ct > now:
                    _future_orders += 1
                elif _ct >= one_day_ago:
                    daily_orders.append(_o)
            recent_orders = [
                _o for _o in daily_orders
                if _instant(_o.create_time) >= one_hour_ago]
            if _future_orders:
                _degraded.append(f'future_orders_excluded:{_future_orders}')
            if _bad_orders:
                _degraded.append(f'invalid_order_time:{_bad_orders}')

            recent_alerts, _future_alerts, _bad_alerts = [], 0, 0
            for _a in list(self._alerts):
                _at = _instant(getattr(_a, 'alert_time', None))
                if _at is None:
                    _bad_alerts += 1
                elif _at > now:
                    _future_alerts += 1
                elif _at >= one_hour_ago:
                    recent_alerts.append(_a)
            if _future_alerts:
                _degraded.append(f'future_alerts_excluded:{_future_alerts}')
            if _bad_alerts:
                _degraded.append(f'invalid_alert_time:{_bad_alerts}')

            _last_check = getattr(self, '_last_check_time', None)
            report = {
                'report_time': now.isoformat(),
                'degraded': ';'.join(_degraded) or None,
                'active_orders': {
                    'total': len(active_orders),
                    'pending': len([o for o in active_orders if o.order_status == OrderStatus.PENDING]),
                    'submitted': len([o for o in active_orders if o.order_status == OrderStatus.SUBMITTED]),
                    'partially_filled': len([o for o in active_orders if o.order_status == OrderStatus.PARTIALLY_FILLED])
                },
                'recent_orders': {
                    'total': len(recent_orders),
                    'filled': len([o for o in recent_orders if o.order_status == OrderStatus.FILLED]),
                    'cancelled': len([o for o in recent_orders if o.order_status == OrderStatus.CANCELLED]),
                    'rejected': len([o for o in recent_orders if o.order_status == OrderStatus.REJECTED]),
                    'future_excluded': _future_orders
                },
                'daily_orders': {
                    'total': len(daily_orders),
                    'filled': len([o for o in daily_orders if o.order_status == OrderStatus.FILLED]),
                    'cancelled': len([o for o in daily_orders if o.order_status == OrderStatus.CANCELLED]),
                    'rejected': len([o for o in daily_orders if o.order_status == OrderStatus.REJECTED])
                },
                'alerts': {
                    'total': len(recent_alerts),
                    'info': len([a for a in recent_alerts if a.alert_level == AlertLevel.INFO]),
                    'warning': len([a for a in recent_alerts if a.alert_level == AlertLevel.WARNING]),
                    'error': len([a for a in recent_alerts if a.alert_level == AlertLevel.ERROR]),
                    'critical': len([a for a in recent_alerts if a.alert_level == AlertLevel.CRITICAL]),
                    'future_excluded': _future_alerts,
                    'invalid_time': _bad_alerts
                },
                'monitoring_status': {
                    'enabled': self._monitoring_enabled,
                    'last_check_time': (_last_check.isoformat()
                                        if isinstance(_last_check, datetime)
                                        else None),
                    'last_check_error': self.last_check_error,
                    'check_interval': self._config['check_interval']
                }
            }

            logger.info(f"生成监控报告: {report}")
            return report

        except Exception as e:
            logger.error(f"生成监控报告异常: {e}")
            return {'error': str(e), 'active_orders': None,
                    'degraded': f'report_failed:{e}'}

    def update_config(self, config: Dict[str, Any]) -> bool:
        import math as _m
        if not isinstance(config, dict):
            return False
        _allowed = {'pending_timeout','submitted_timeout','partial_fill_timeout','check_interval','enable_alerts','alert_threshold','monitoring_enabled'}
        _unknown = set(config) - _allowed
        if _unknown:
            logger.error(f"监控配置未知键拒绝假应用: {_unknown}")
            return False
        for _k in ('pending_timeout','submitted_timeout','partial_fill_timeout','check_interval'):
            if _k in config:
                _v = config[_k]
                # iter219:超时/间隔上界 30 天,1e308 落盘会让下游
                # timedelta(seconds=...) OverflowError;超限拒绝不改现值
                if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v) or _v <= 0 or _v > 86400 * 30:
                    logger.error(f"监控配置非法拒绝: {_k}={_v!r}")
                    return False
        _pending = dict(config)
        if 'enable_alerts' in _pending:
            from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
            if not _ivb(_pending['enable_alerts']):
                logger.error(f"监控配置非法拒绝(不改现值): enable_alerts={_pending['enable_alerts']!r}")
                return False
            _pending['enable_alerts'] = _sb(_pending['enable_alerts'])
        if 'alert_threshold' in _pending:
            if not isinstance(_pending['alert_threshold'], dict):
                return False
            _merged = dict(self._config.get('alert_threshold', {}))
            _thr_allowed = set(self._config.get('alert_threshold', {})) | {'pending_orders','submitted_orders','partial_fill_orders','total_orders','failed_orders'}
            for _k,_v in _pending['alert_threshold'].items():
                if _k not in _thr_allowed:
                    logger.error(f"监控阈值未知子键拒绝: {_k}")
                    return False
                if isinstance(_v,bool) or not isinstance(_v,int) or _v < 0 or _v > 199999:
                    logger.error(f"监控阈值须0..199999整数: {_k}={_v!r}")
                    return False
                _merged[_k] = _v
            _pending['alert_threshold'] = _merged
        if 'monitoring_enabled' in _pending:
            from core.bool_parsing import strict_bool as _sb2, is_valid_bool_value as _ivb2
            if not _ivb2(_pending['monitoring_enabled']):
                logger.error(f"监控配置非法拒绝(不改现值): monitoring_enabled={_pending['monitoring_enabled']!r}")
                return False
            _pending['monitoring_enabled']=_sb2(_pending['monitoring_enabled'])
        if getattr(self, '_disposed', False):
            logger.error("订单监控已dispose,拒绝改配置假启动")
            return False
        _old_config = __import__('copy').deepcopy(self._config)
        _old_interval = self._check_interval
        self._config.update(_pending)
        if 'monitoring_enabled' in _pending:
            # 启停必须走start/stop(重订阅/退订),直置标志=事件全死假健康
            _want=_pending['monitoring_enabled']
            if _want and not self._monitoring_enabled:
                if not self.start_monitoring():
                    self._config = _old_config; self._check_interval = _old_interval
                    return False
            elif not _want and self._monitoring_enabled:
                if not self.stop_monitoring():
                    self._config = _old_config; self._check_interval = _old_interval
                    return False
        if 'check_interval' in _pending:
            self._check_interval=_pending['check_interval']
        logger.info(f"订单监控器配置已更新: {_pending}")
        return True

    @staticmethod
    def _evkey(event, order_id):
        _d = getattr(event,'data',None) or {}
        _acct = getattr(event,'account_id',None) or (_d.get('account_id') if isinstance(_d,dict) else None) or ''
        _at = getattr(event,'asset_type',None) or (_d.get('asset_type') if isinstance(_d,dict) else None) or ''
        return (str(_acct), str(getattr(_at,'value',_at)), order_id)

    def _get_order_for_event(self, event, order_id):
        """事件查单必须带 account_id(+asset_type):同 order_id 跨账户
        串号告警是假告警。无账户身份不查单,标未评估。"""
        _acct, _at_raw, _oid = self._evkey(event, order_id)
        if not _acct.strip():
            self.last_check_error = (
                f'order_event_missing_account_id_unevaluated:{order_id}')
            return None
        _asset_type = None
        if _at_raw.strip():
            try:
                from core.plugin_types import AssetType as _AT
                _asset_type = next(
                    (a for a in _AT
                     if str(a.value).lower() == _at_raw.lower() or a.name.lower() == _at_raw.lower()), None)
            except Exception:
                _asset_type = None
            if _asset_type is None:
                self.last_check_error = (
                    f'order_event_unknown_asset_type_unevaluated:{_at_raw}')
                return None
        _get = self.repository.get_order
        try:
            import inspect as _ins
            _params = _ins.signature(_get).parameters
            _accepts = ('account_id' in _params or any(
                p.kind == _ins.Parameter.VAR_KEYWORD
                for p in _params.values()))
        except (TypeError, ValueError):
            _accepts = True
        if not _accepts:
            self.last_check_error = 'repository_get_order_no_account_scope_unevaluated'
            return None
        _order = _get(order_id, asset_type=_asset_type, account_id=_acct)
        if _order is not None:
            _o_acct = getattr(_order, 'account_id', None)
            if _o_acct is not None and str(_o_acct) != _acct:
                self.last_check_error = (
                    f'order_account_mismatch_unevaluated:{order_id}')
                return None
            if _asset_type is not None:
                _o_at = getattr(_order, 'asset_type', None)
                if _o_at is not None and str(
                        getattr(_o_at, 'value', _o_at)) != str(_asset_type.value):
                    self.last_check_error = (
                        f'order_asset_type_mismatch_unevaluated:{order_id}')
                    return None
        return _order
    def _on_order_created(self, event):
        if getattr(self,"_disposed",False) or not getattr(self,"_monitoring_enabled",False): return
        """订单创建事件处理（事件驱动：立即响应）"""
        order_id = event.order_id if hasattr(event, 'order_id') else event.data.get('order_id')
        logger.debug(f"监控器收到订单创建事件: {order_id}")

        # 优化：立即记录订单创建时间，用于后续超时检查
        _key = self._evkey(event, order_id)
        if _key not in self._order_create_times and len(self._order_create_times) >= 10000:
            _oldest = min(self._order_create_times, key=self._order_create_times.get)
            del self._order_create_times[_oldest]
            self._tracking_evicted = getattr(self, '_tracking_evicted', 0) + 1
        self._order_create_times.setdefault(_key, datetime.now())

    def _on_order_submitted(self, event):
        if getattr(self,"_disposed",False) or not getattr(self,"_monitoring_enabled",False): return
        """订单提交事件处理（事件驱动：立即响应）"""
        order_id = event.order_id if hasattr(event, 'order_id') else event.data.get('order_id')
        logger.debug(f"监控器收到订单提交事件: {order_id}")

        _k=self._evkey(event,order_id)
        if _k in self._order_create_times or len(self._order_create_times)<10000: self._order_create_times.setdefault(_k, datetime.now())
        else: self._tracking_evicted=getattr(self,'_tracking_evicted',0)+1
        _st = self.__dict__.setdefault('_order_submit_times', {})
        _evt_ts = getattr(event, 'timestamp', None)
        if not isinstance(_evt_ts, datetime):
            _data = getattr(event, 'data', None) or {}
            _evt_ts = _data.get('timestamp') if isinstance(_data, dict) else None
        if len(_st) < 10000 or _k in _st:
            _st.setdefault(_k, _evt_ts if isinstance(_evt_ts, datetime) else datetime.now())

    def _on_order_updated(self, event):
        if getattr(self,"_disposed",False) or not getattr(self,"_monitoring_enabled",False): return
        """订单更新事件处理（事件驱动：立即响应）"""
        order_id = event.order_id if hasattr(event, 'order_id') else event.data.get('order_id')
        logger.debug(f"监控器收到订单更新事件: {order_id}")

        # 优化：检查订单状态变化，立即检测异常
        try:
            order = self._get_order_for_event(event, order_id)
            if order:
                # 检查价格异常
                if self._price_abnormal(order):
                    alert = OrderAlert(
                        alert_id=f"ALT{datetime.now().strftime('%Y%m%d%H%M%S')}-{__import__('uuid').uuid4().hex[:8]}",
                        order_id=order_id,
                        alert_level=AlertLevel.ERROR,
                        alert_type="ABNORMAL_PRICE",
                        alert_message=f"订单 {order_id} 价格异常: {order.order_price}",
                        alert_time=datetime.now(),
                        order_info={
                            'order_id': order_id,
                            'stock_code': order.stock_code,
                            'order_price': order.order_price
                        }
                    )
                    self._alerts.append(alert)
                    self._send_alert(alert)

        except Exception as e:
            logger.error(f"处理订单更新事件失败: {e}")

    def _on_order_filled(self, event):
        if getattr(self,"_disposed",False) or not getattr(self,"_monitoring_enabled",False): return
        """订单成交事件处理（事件驱动：立即响应）"""
        order_id = event.order_id if hasattr(event, 'order_id') else event.data.get('order_id')
        logger.debug(f"监控器收到订单成交事件: {order_id}")

        # 优化：订单已成交，从跟踪列表中移除
        for _k in [k for k in self._order_create_times if k==self._evkey(event,order_id)]:  # 身份不全不扩大删除,防跨账户/资产串删
            del self._order_create_times[_k]
            (getattr(self, '_order_submit_times', None) or {}).pop(_k, None)

    def _on_order_partially_filled(self, event):
        if getattr(self,"_disposed",False) or not getattr(self,"_monitoring_enabled",False): return
        """订单部分成交事件处理（事件驱动：立即响应）"""
        order_id = event.order_id if hasattr(event, 'order_id') else event.data.get('order_id')
        logger.debug(f"监控器收到订单部分成交事件: {order_id}")

        # 优化：订单部分成交，检查是否超时
        try:
            order = self._get_order_for_event(event, order_id)
            if order:
                now = datetime.now()
                elapsed_time = (now - order.update_time).total_seconds()
                timeout = self._config['partial_fill_timeout']

                if elapsed_time > timeout:
                    alert = OrderAlert(
                        alert_id=f"ALT{datetime.now().strftime('%Y%m%d%H%M%S')}-{__import__('uuid').uuid4().hex[:8]}",
                        order_id=order_id,
                        alert_level=AlertLevel.WARNING,
                        alert_type="PARTIAL_FILL_TIMEOUT",
                        alert_message=f"订单 {order_id} 部分成交超时 ({elapsed_time:.0f}s)",
                        alert_time=now,
                        order_info={
                            'order_id': order_id,
                            'stock_code': order.stock_code,
                            'filled_quantity': order.filled_quantity,
                            'order_quantity': order.order_quantity,
                            'fill_ratio': order.fill_ratio,
                            'elapsed_time': elapsed_time
                        },
                        details={'timeout': timeout}
                    )
                    self._alerts.append(alert)
                    self._send_alert(alert)

        except Exception as e:
            logger.error(f"处理订单部分成交事件失败: {e}")

    def _on_order_cancelled(self, event):
        if getattr(self,"_disposed",False) or not getattr(self,"_monitoring_enabled",False): return
        """订单取消事件处理（事件驱动：立即响应）"""
        order_id = event.order_id if hasattr(event, 'order_id') else event.data.get('order_id')
        logger.debug(f"监控器收到订单取消事件: {order_id}")

        # 优化：订单已取消，从跟踪列表中移除
        for _k in [k for k in self._order_create_times if k==self._evkey(event,order_id)]:  # 身份不全不扩大删除,防跨账户/资产串删
            del self._order_create_times[_k]
            (getattr(self, '_order_submit_times', None) or {}).pop(_k, None)

    def _on_order_submitted_failed(self, event):
        if getattr(self,"_disposed",False) or not getattr(self,"_monitoring_enabled",False): return
        """订单提交失败事件处理（事件驱动：立即响应）"""
        order_id = event.order_id if hasattr(event, 'order_id') else event.data.get('order_id')
        error = event.error if hasattr(event, 'error') else event.data.get('error')

        logger.warning(f"监控器收到订单提交失败事件: {order_id} - {error}")

        # 优化：订单提交失败，从跟踪列表中移除
        for _k in [k for k in self._order_create_times if k==self._evkey(event,order_id)]:  # 身份不全不扩大删除,防跨账户/资产串删
            del self._order_create_times[_k]
            (getattr(self, '_order_submit_times', None) or {}).pop(_k, None)

        # 创建告警
        alert = OrderAlert(
            alert_id=f"ALT{datetime.now().strftime('%Y%m%d%H%M%S')}-{__import__('uuid').uuid4().hex[:8]}",
            order_id=order_id,
            alert_level=AlertLevel.ERROR,
            alert_type="ORDER_SUBMIT_FAILED",
            alert_message=f"订单提交失败: {error}",
            alert_time=datetime.now(),
            order_info={'order_id': order_id, 'error': error}
        )

        self._alerts.append(alert)
        self._send_alert(alert)
