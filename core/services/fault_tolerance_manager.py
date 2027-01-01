"""
故障容错管理器
提供高级的故障检测和自动恢复机制，支持节点健康监控和故障转移
"""

import asyncio
from loguru import logger
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Dict, List, Optional, Callable, Any, Set
from threading import Lock, Event
import threading

from core.enums import HealthStatus



class RecoveryAction(Enum):
    """恢复动作枚举"""
    RESTART_SERVICE = "restart_service"
    FAILOVER_NODE = "failover_node"
    SCALE_UP = "scale_up"
    ISOLATE_NODE = "isolate_node"
    NOTIFY_ADMIN = "notify_admin"
    AUTO_HEAL = "auto_heal"

@dataclass
class HealthMetrics:
    """健康指标数据类"""
    # None=未测量, 不以0冒充最健康 (错误率0/响应0是最优值)
    cpu_usage: Optional[float] = None
    memory_usage: Optional[float] = None
    disk_usage: Optional[float] = None
    network_latency: Optional[float] = None
    error_rate: Optional[float] = None
    response_time: Optional[float] = None
    active_connections: Optional[int] = None
    timestamp: datetime = field(default_factory=datetime.now)

@dataclass
class FailureEvent:
    """故障事件数据类"""
    node_id: str
    failure_type: str
    severity: str
    timestamp: datetime
    description: str
    metrics: Optional[HealthMetrics] = None
    recovery_actions: List[RecoveryAction] = field(default_factory=list)
    resolved: bool = False
    resolution_time: Optional[datetime] = None

@dataclass
class RecoveryPlan:
    """恢复计划数据类"""
    failure_event: FailureEvent
    actions: List[RecoveryAction]
    estimated_duration: float
    priority: int
    dependencies: List[str] = field(default_factory=list)
    created_at: datetime = field(default_factory=datetime.now)
    status: str = 'pending'  # pending/succeeded/failed/degraded
    action_results: Dict[str, bool] = field(default_factory=dict)

class HealthMonitor:
    """健康监控器"""
    
    def __init__(self, check_interval: float = 30.0):
        import math as _m
        if isinstance(check_interval, bool) or not isinstance(check_interval, (int, float)) \
                or not _m.isfinite(float(check_interval)) \
                or not (0.1 <= float(check_interval) <= 86400):
            raise ValueError(f"check_interval须有限正数(0.1..86400秒): {check_interval!r}")
        self.check_interval = float(check_interval)
        self._cpu_primed = False  # psutil首调cpu_percent恒0.0无意义,须预热
        self.health_history: Dict[str, deque] = defaultdict(lambda: deque(maxlen=100))
        self.health_thresholds = {
            'cpu_usage': {'warning': 70.0, 'critical': 90.0},
            'memory_usage': {'warning': 80.0, 'critical': 95.0},
            'disk_usage': {'warning': 85.0, 'critical': 95.0},
            'network_latency': {'warning': 1000.0, 'critical': 5000.0},
            'error_rate': {'warning': 0.05, 'critical': 0.15},
            'response_time': {'warning': 2000.0, 'critical': 10000.0}
        }
        self.monitoring_active = False
        self.monitor_thread: Optional[threading.Thread] = None
        self.stop_event = Event()
        self.health_callbacks: List[Callable] = []
        
    def add_health_callback(self, callback: Callable[[str, HealthStatus, HealthMetrics], None]):
        """添加健康状态变化回调"""
        if callback not in self.health_callbacks and len(self.health_callbacks) < 128:
            self.health_callbacks.append(callback)
    
    def start_monitoring(self) -> bool:
        """开始健康监控;dispose后拒绝复活,线程真启动才报活跃。"""
        if getattr(self, '_disposed', False):
            logger.error("HealthMonitor已dispose,拒绝重新启动"); return False
        if self.monitoring_active and self.monitor_thread is not None \
                and self.monitor_thread.is_alive():
            return True
        self.stop_event.clear()
        self.monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
        try:
            self.monitor_thread.start()
        except Exception as e:
            self.monitoring_active = False; self.monitor_thread = None
            logger.error(f"健康监控线程启动失败: {e}"); return False
        self.monitoring_active = True
        logger.info("健康监控已启动"); return True
    
    def stop_monitoring(self) -> bool:
        """停止健康监控;未真停返False。"""
        if not self.monitoring_active:
            return True
        self.monitoring_active = False  # 先置状态,stop期间start不被吞/竞态
        self.stop_event.set()
        if self.monitor_thread and self.monitor_thread.is_alive():
            self.monitor_thread.join(timeout=5.0)
        if self.monitor_thread and self.monitor_thread.is_alive():
            logger.error("健康监控线程未真停"); return False
        self.monitoring_active = False
        logger.info("健康监控已停止"); return True

    def dispose(self) -> bool:
        """释放资源 (HVD-241-P0-C-4, R78 4 链标准)

        Why: 无 dispose 方法 (R241-C 子智能体 100% 确认); stop_monitoring 已具备
             全部能力 → dispose 一行委托; 幂等短路防重复
        Fix: _disposed 幂等 + 委托 stop_monitoring + 清空回调/历史; 失败仅 warning (R8 #7)
        TDD: tests/test_r241_p0c_dispose_chains_tools_cache.py T11
        """
        if getattr(self, '_disposed', False):
            return True
        try:
            if self.stop_monitoring() is False: return False
            self.health_callbacks = []
            self.health_history = defaultdict(lambda: deque(maxlen=100))
            self._disposed = True
            logger.info("HealthMonitor disposed")
        except Exception as e:
            logger.warning(f"HealthMonitor dispose 失败: {e}")
            return False
        return True
    
    def _monitor_loop(self):
        """监控循环"""
        while self.monitoring_active and not self.stop_event.is_set():
            try:
                self._collect_health_metrics()
                
            except Exception as e:
                logger.error(f"健康监控循环出错: {e}")
            
            self.stop_event.wait(self.check_interval)
    
    def _collect_health_metrics(self):
        """逐项采集本地指标:单项失败只该项unknown(None),不整组丢弃。

        CPU首调cpu_percent(interval=None)恒返回0.0(无基线),标None预热,
        次调起才报真值,禁止0%冒充最健康。
        """
        import math as _m
        def _pct(v):
            return float(v) if isinstance(v, (int, float)) and _m.isfinite(float(v)) \
                and 0 <= float(v) <= 100 else None
        try:
            import psutil
        except Exception as e:
            logger.warning(f"psutil不可用,本地健康指标全unknown: {e}")
            self.update_health_metrics("local", HealthMetrics())
            return
        cpu = memory = disk = None
        conns = None
        try:
            _raw_cpu = psutil.cpu_percent(interval=None)
            if not self._cpu_primed:
                self._cpu_primed = True
                cpu = None
            else:
                cpu = _pct(_raw_cpu)
        except Exception as e:
            logger.warning(f"CPU指标采集失败unknown: {e}")
        try:
            memory = _pct(psutil.virtual_memory().percent)
        except Exception as e:
            logger.warning(f"内存指标采集失败unknown: {e}")
        try:
            disk = _pct(psutil.disk_usage("/").percent)
        except Exception as e:
            logger.warning(f"磁盘指标采集失败unknown: {e}")
        try:
            _n = len(psutil.net_connections(kind="inet"))
            conns = _n if isinstance(_n, int) and _n >= 0 else None
        except Exception as e:
            logger.warning(f"连接数采集失败unknown: {e}")
        self.update_health_metrics("local", HealthMetrics(
            cpu_usage=cpu, memory_usage=memory, disk_usage=disk,
            active_connections=conns))

    def update_health_metrics(self, node_id: str, metrics: HealthMetrics):
        """更新节点健康指标"""
        try:
            # 记录历史数据
            if node_id not in self.health_history and len(self.health_history) >= 1000:
                self.health_history.pop(next(iter(self.health_history)), None)
            self.health_history[node_id].append(metrics)
            
            # 评估健康状态
            health_status = self._evaluate_health_status(metrics)
            
            # 触发回调
            for callback in self.health_callbacks:
                try:
                    callback(node_id, health_status, metrics)
                except Exception as e:
                    logger.error(f"健康状态回调执行失败: {e}")
            
            logger.debug(f"节点 {node_id} 健康状态: {health_status.value}")
            
        except Exception as e:
            logger.error(f"更新健康指标失败: {e}")
    
    def _evaluate_health_status(self, metrics: HealthMetrics) -> HealthStatus:
        """评估健康状态"""
        try:
            critical_count = 0
            warning_count = 0
            unknown_count = 0
            assessed_count = 0

            # 未来戳指标不可信,整体unknown不报平安
            _ts = getattr(metrics, 'timestamp', None)
            if not isinstance(_ts, datetime) or _ts > datetime.now() + timedelta(seconds=300):
                return HealthStatus.UNKNOWN
            _domains = {'cpu_usage': (0, 100), 'memory_usage': (0, 100),
                        'disk_usage': (0, 100), 'network_latency': (0, 1e9),
                        'error_rate': (0, 1), 'response_time': (0, 1e9)}
            # 检查各项指标 (None/NaN/越域=未测量, 不以0冒充最健康)
            for metric_name, thresholds in self.health_thresholds.items():
                value = getattr(metrics, metric_name, None)
                import math as _m
                _lo, _hi = _domains.get(metric_name, (0, float('inf')))
                if value is None or isinstance(value, bool) \
                        or not isinstance(value, (int, float)) \
                        or not _m.isfinite(float(value)) \
                        or not (_lo <= float(value) <= _hi):
                    unknown_count += 1
                    continue
                assessed_count += 1
                if value >= thresholds['critical']:
                    critical_count += 1
                elif value >= thresholds['warning']:
                    warning_count += 1
            
            # 判断整体状态
            if critical_count > 0:
                return HealthStatus.CRITICAL
            elif warning_count > 0:
                return HealthStatus.WARNING
            elif assessed_count == 0:
                return HealthStatus.UNKNOWN
            elif unknown_count > 0:
                return HealthStatus.DEGRADED  # 部分维度未评估, 不报全健康
            else:
                return HealthStatus.HEALTHY
                
        except Exception as e:
            logger.error(f"评估健康状态失败: {e}")
            return HealthStatus.UNKNOWN
    
    def get_node_health_trend(self, node_id: str, duration_minutes: int = 30) -> Dict[str, Any]:
        """获取节点健康趋势"""
        try:
            history = list(self.health_history.get(node_id, ()))
            if not history:
                return {'status': 'no_data'}
            
            # 过滤指定时间范围内的数据
            cutoff_time = datetime.now() - timedelta(minutes=duration_minutes)
            _now = datetime.now()
            recent_metrics = [m for m in history
                              if cutoff_time <= m.timestamp <= _now]
            
            if not recent_metrics:
                return {'status': 'insufficient_data'}
            
            # 计算趋势
            def _avg(attr):
                import math as _m
                vals = [getattr(m, attr) for m in recent_metrics
                        if isinstance(getattr(m, attr), (int, float))
                        and not isinstance(getattr(m, attr), bool)
                        and _m.isfinite(float(getattr(m, attr)))]
                return sum(vals) / len(vals) if vals else None
            trend_data = {
                'total_samples': len(recent_metrics),
                'time_range': duration_minutes,
                'avg_cpu': _avg('cpu_usage'),
                'avg_memory': _avg('memory_usage'),
                'avg_response_time': _avg('response_time'),
                'avg_error_rate': _avg('error_rate'),
                'status': 'unknown'  # 真状态见current_status,下方回填
            }
            
            # 判断趋势状态
            latest_metrics = max(recent_metrics, key=lambda m: m.timestamp)
            current_status = self._evaluate_health_status(latest_metrics)
            trend_data['current_status'] = current_status.value
            trend_data['status'] = current_status.value
            
            return trend_data
            
        except Exception as e:
            logger.error(f"获取健康趋势失败: {e}")
            return {'status': 'error', 'error': str(e)}

class FailureDetector:
    """故障检测器"""
    
    def __init__(self):
        self.failure_patterns = {
            'high_error_rate': {'threshold': 0.1, 'duration': 300},  # 5分钟内错误率>10%
            'slow_response': {'threshold': 5000, 'duration': 180},   # 3分钟内响应时间>5秒
            'resource_exhaustion': {'cpu': 95, 'memory': 98, 'duration': 120},  # 2分钟内资源耗尽
            'connection_failure': {'threshold': 3, 'duration': 60}   # 1分钟内连接失败3次
        }
        self.detection_history: Dict[str, List[FailureEvent]] = defaultdict(list)
        self.active_failures: Dict[str, Set[str]] = defaultdict(set)
        self.lock = Lock()
        self.last_detection_error: Optional[str] = None
        self.last_detection_unknown: List[str] = []
        self.last_detection_degraded: bool = False
    
    def detect_failures(self, node_id: str, metrics: HealthMetrics) -> List[FailureEvent]:
        """检测故障"""
        detected_failures = []
        
        try:
            with self.lock:
                # 检查各种故障模式
                failures = []
                
                unknown = []
                import math as _m
                def _valid(v, lo, hi):
                    return isinstance(v, (int, float)) and not isinstance(v, bool) \
                        and _m.isfinite(float(v)) and lo <= float(v) <= hi
                # 时间戳:未来/过旧/非datetime进unknown degraded,不报平安
                _ts = getattr(metrics, 'timestamp', None)
                _now = datetime.now()
                if not isinstance(_ts, datetime) or _ts > _now + timedelta(seconds=60) \
                        or _ts < _now - timedelta(hours=1):
                    unknown.append('timestamp')
                # 高错误率检测 (None/NaN/越域=未测量, 不当0%健康)
                if not _valid(metrics.error_rate, 0, 1):
                    unknown.append('error_rate')
                elif metrics.error_rate > self.failure_patterns['high_error_rate']['threshold']:
                    failures.append(self._create_failure_event(
                        node_id, 'high_error_rate', 'critical',
                        f"错误率过高: {metrics.error_rate:.2%}", metrics
                    ))

                # 响应时间过慢检测
                if not _valid(metrics.response_time, 0, 1e9):
                    unknown.append('response_time')
                elif metrics.response_time > self.failure_patterns['slow_response']['threshold']:
                    failures.append(self._create_failure_event(
                        node_id, 'slow_response', 'warning',
                        f"响应时间过慢: {metrics.response_time:.0f}ms", metrics
                    ))

                # 资源耗尽检测(NaN/负值/超100=未知不报平安)
                if not _valid(metrics.cpu_usage, 0, 100):
                    unknown.append('cpu_usage')
                if not _valid(metrics.memory_usage, 0, 100):
                    unknown.append('memory_usage')
                if ((_valid(metrics.cpu_usage, 0, 100) and metrics.cpu_usage > self.failure_patterns['resource_exhaustion']['cpu']) or
                    (_valid(metrics.memory_usage, 0, 100) and metrics.memory_usage > self.failure_patterns['resource_exhaustion']['memory'])):
                    failures.append(self._create_failure_event(
                        node_id, 'resource_exhaustion', 'critical',
                        f"资源耗尽: CPU {metrics.cpu_usage}%, 内存 {metrics.memory_usage}%", metrics
                    ))

                # 过滤重复故障
                for failure in failures:
                    failure_key = f"{failure.failure_type}_{failure.severity}"
                    if failure_key not in self.active_failures[node_id]:
                        self.active_failures[node_id].add(failure_key)
                        self.detection_history[node_id].append(failure)

                        del self.detection_history[node_id][:-500]

                        while len(self.detection_history) > 1000:

                            _old = next((k for k in self.detection_history if k != node_id), None)

                            if _old is None: break

                            self.detection_history.pop(_old, None); self.active_failures.pop(_old, None)
                        detected_failures.append(failure)

                self.last_detection_error = None
                self.last_detection_unknown = unknown
                self.last_detection_degraded = bool(unknown)
                return detected_failures
                
        except Exception as e:
            logger.error(f"故障检测失败: {e}")
            self.last_detection_error = str(e)
            self.last_detection_degraded = True
            return []
    
    def _create_failure_event(self, node_id: str, failure_type: str, severity: str, 
                            description: str, metrics: HealthMetrics) -> FailureEvent:
        """创建故障事件"""
        return FailureEvent(
            node_id=node_id,
            failure_type=failure_type,
            severity=severity,
            timestamp=datetime.now(),
            description=description,
            metrics=metrics
        )
    
    def resolve_failure(self, node_id: str, failure_type: str, severity: str) -> Dict[str, Any]:
        """标记故障已解决,返回结构化回执。

        无匹配活跃故障不记已解决:status=not_found/already_resolved;
        异常 status=error。只有真有活跃故障被解决才 status=resolved。"""
        try:
            with self.lock:
                failure_key = f"{failure_type}_{severity}"
                _active = self.active_failures.get(node_id) or set()
                _history = self.detection_history.get(node_id) or []
                _open = [f for f in _history
                         if f.failure_type == failure_type
                         and f.severity == severity and not f.resolved]
                if failure_key not in _active and not _open:
                    _already = any(
                        f.failure_type == failure_type
                        and f.severity == severity and f.resolved
                        for f in _history)
                    return {'status': 'already_resolved' if _already else 'not_found',
                            'resolved': False, 'node_id': node_id,
                            'failure_type': failure_type, 'severity': severity,
                            'resolved_count': 0}
                _active.discard(failure_key)
                _now = datetime.now()
                for failure in _open:
                    failure.resolved = True
                    failure.resolution_time = _now
                logger.info(f"故障已解决: 节点 {node_id}, 类型 {failure_type} ({len(_open)}条)")
                return {'status': 'resolved', 'resolved': True,
                        'node_id': node_id, 'failure_type': failure_type,
                        'severity': severity, 'resolved_count': len(_open)}
        except Exception as e:
            logger.error(f"标记故障解决失败: {e}")
            return {'status': 'error', 'resolved': False, 'error': str(e),
                    'node_id': node_id, 'failure_type': failure_type,
                    'severity': severity, 'resolved_count': 0}

    def get_failure_statistics(self, node_id: Optional[str] = None) -> Dict[str, Any]:
        """获取故障统计信息"""
        try:
            with self.lock:
                if node_id:
                    failures = self.detection_history[node_id]
                    active = len(self.active_failures[node_id])
                else:
                    failures = []
                    for node_failures in self.detection_history.values():
                        failures.extend(node_failures)
                    active = sum(len(af) for af in self.active_failures.values())
                
                total_failures = len(failures)
                resolved_failures = sum(1 for f in failures if f.resolved)
                
                # 按类型统计
                failure_types = defaultdict(int)
                for failure in failures:
                    failure_types[failure.failure_type] += 1
                
                return {
                    'total_failures': total_failures,
                    'active_failures': active,
                    'resolved_failures': resolved_failures,
                    'resolution_rate': resolved_failures / total_failures if total_failures > 0 else 0,
                    'failure_types': dict(failure_types),
                    'node_id': node_id
                }
                
        except Exception as e:
            logger.error(f"获取故障统计失败: {e}")
            return {'error': str(e)}

class RecoveryEngine:
    """恢复引擎"""
    
    def __init__(self):
        self.recovery_strategies = {
            'high_error_rate': [RecoveryAction.RESTART_SERVICE, RecoveryAction.FAILOVER_NODE],
            'slow_response': [RecoveryAction.SCALE_UP, RecoveryAction.AUTO_HEAL],
            'resource_exhaustion': [RecoveryAction.SCALE_UP, RecoveryAction.ISOLATE_NODE],
            'connection_failure': [RecoveryAction.RESTART_SERVICE, RecoveryAction.NOTIFY_ADMIN]
        }
        self.recovery_history: List[RecoveryPlan] = []
        self.active_recoveries: Dict[str, RecoveryPlan] = {}
        self.recovery_callbacks: Dict[RecoveryAction, Callable] = {}
        self.lock = Lock()
    
    def register_recovery_callback(self, action: RecoveryAction, callback: Callable):
        """注册恢复动作回调"""
        self.recovery_callbacks[action] = callback
    
    def create_recovery_plan(self, failure_event: FailureEvent) -> RecoveryPlan:
        """创建恢复计划"""
        try:
            # 根据故障类型选择恢复策略
            actions = self.recovery_strategies.get(
                failure_event.failure_type, 
                [RecoveryAction.NOTIFY_ADMIN]
            )
            
            # 根据严重程度调整优先级
            priority = 1 if failure_event.severity == 'critical' else 2
            
            # 估算恢复时间
            estimated_duration = self._estimate_recovery_duration(actions)
            
            recovery_plan = RecoveryPlan(
                failure_event=failure_event,
                actions=actions,
                estimated_duration=estimated_duration,
                priority=priority
            )
            
            return recovery_plan
            
        except Exception as e:
            logger.error(f"创建恢复计划失败: {e}")
            # 返回默认的通知管理员计划
            return RecoveryPlan(
                failure_event=failure_event,
                actions=[RecoveryAction.NOTIFY_ADMIN],
                estimated_duration=60.0,
                priority=3
            )
    
    @staticmethod
    def _run_recovery_callback(callback, event) -> bool:
        """回调回执strict判定;协程await、生成器消费核结果,"false"/失败dict不算恢复。"""
        import asyncio as _aio, inspect as _ins
        from core.bool_parsing import receipt_ok as _rok
        result = callback(event)
        if _ins.iscoroutine(result):
            try:
                _aio.get_running_loop()
            except RuntimeError:
                result = _aio.run(result)
            else:
                result.close()
                return False  # 同步上下文无法await,不假报恢复
            return _rok(result)
        if _ins.isgenerator(result):
            _last = None; _yielded = False
            for _v in result:
                _yielded = True; _last = _v
                if isinstance(_v, (bool, dict, str)) and not _rok(_v):
                    return False
            return _rok(_last) if _yielded else False
        if _ins.isasyncgen(result):
            return False
        return _rok(result)

    def execute_recovery_plan(self, recovery_plan: RecoveryPlan) -> bool:
        """执行恢复计划"""
        try:
            with self.lock:
                plan_id = f"{recovery_plan.failure_event.node_id}_{recovery_plan.failure_event.timestamp.timestamp()}"
                self.active_recoveries[plan_id] = recovery_plan
                self.recovery_history.append(recovery_plan)
                if len(self.recovery_history) > 500:
                    del self.recovery_history[:-500]
            
            logger.info(f"开始执行恢复计划: {plan_id}")
            
            success = bool(recovery_plan.actions)  # 空计划未执行不得报成功
            recovery_plan.action_results = {}
            for action in recovery_plan.actions:
                try:
                    if action in self.recovery_callbacks:
                        callback_success = self._run_recovery_callback(
                            self.recovery_callbacks[action], recovery_plan.failure_event)
                        recovery_plan.action_results[action.value] = bool(callback_success)
                        if not callback_success:
                            success = False
                            logger.warning(f"恢复动作失败: {action.value}")
                    else:
                        logger.warning(f"未找到恢复动作回调: {action.value}")
                        recovery_plan.action_results[action.value] = False
                        success = False
                        
                except Exception as e:
                    logger.error(f"执行恢复动作 {action.value} 失败: {e}")
                    recovery_plan.action_results[action.value] = False
                    success = False
            
            # 清理活跃恢复记录
            with self.lock:
                self.active_recoveries.pop(plan_id, None)
            
            _any_ok = any(recovery_plan.action_results.values())
            recovery_plan.status = 'succeeded' if success else ('degraded' if _any_ok else 'failed')
            if success:
                logger.info(f"恢复计划执行成功: {plan_id}")
            else:
                logger.error(f"恢复计划执行失败/degraded: {plan_id} {recovery_plan.action_results}")
            
            return success
            
        except Exception as e:
            logger.error(f"执行恢复计划失败: {e}")
            return False
    
    def _estimate_recovery_duration(self, actions: List[RecoveryAction]) -> float:
        """估算恢复时间（秒）"""
        duration_map = {
            RecoveryAction.RESTART_SERVICE: 30.0,
            RecoveryAction.FAILOVER_NODE: 120.0,
            RecoveryAction.SCALE_UP: 180.0,
            RecoveryAction.ISOLATE_NODE: 60.0,
            RecoveryAction.NOTIFY_ADMIN: 5.0,
            RecoveryAction.AUTO_HEAL: 90.0
        }
        
        return sum(duration_map.get(action, 60.0) for action in actions)
    
    def get_recovery_statistics(self) -> Dict[str, Any]:
        """获取恢复统计信息"""
        try:
            with self.lock:
                total_plans = len(self.recovery_history)
                active_plans = len(self.active_recoveries)
                
                # 统计恢复动作使用频率
                action_usage = defaultdict(int)
                for plan in self.recovery_history:
                    for action in plan.actions:
                        action_usage[action.value] += 1
                
                return {
                    'total_recovery_plans': total_plans,
                    'active_recovery_plans': active_plans,
                    'action_usage': dict(action_usage),
                    'average_duration': sum(p.estimated_duration for p in self.recovery_history) / total_plans if total_plans > 0 else 0
                }
                
        except Exception as e:
            logger.error(f"获取恢复统计失败: {e}")
            return {'error': str(e)}

class FaultToleranceManager:
    """故障容错管理器主类"""
    
    def __init__(self, check_interval: float = 30.0):
        self.health_monitor = HealthMonitor(check_interval)
        self.failure_detector = FailureDetector()
        self.recovery_engine = RecoveryEngine()
        
        # 注册健康监控回调
        self.health_monitor.add_health_callback(self._on_health_status_change)
        
        # 注册默认恢复回调
        self._register_default_recovery_callbacks()
        
        self.enabled = False
        logger.info("故障容错管理器已初始化")
    
    def start(self):
        """启动故障容错管理;dispose后拒绝复活。"""
        if getattr(self, '_disposed', False):
            logger.error("FaultToleranceManager已dispose,拒绝重新启动"); return
        try:
            if self.health_monitor.start_monitoring() is not True:
                self.enabled = False
                logger.error("健康监控未真启动,故障容错不报已启动"); return
            self.enabled = True
            logger.info("故障容错管理已启动")
            
        except Exception as e:
            logger.error(f"启动故障容错管理失败: {e}")
            self.enabled = False
    
    def stop(self) -> bool:
        """停止故障容错管理;子监控未真停返False。"""
        try:
            if self.health_monitor.stop_monitoring() is False: return False
            self.enabled = False
            logger.info("故障容错管理已停止"); return True
        except Exception as e:
            logger.error(f"停止故障容错管理失败: {e}"); return False

    def dispose(self) -> bool:
        """释放资源 (HVD-241-P0-C-4, R78 4 链标准)

        Why: 无 dispose 方法 (R241-C 子智能体 100% 确认); stop() 已具备全部能力
             → dispose 委托 stop + 幂等短路; 失败仅 warning 不抛 (R8 铁律 #7)
        TDD: tests/test_r241_p0c_dispose_chains_tools_cache.py T10
        """
        if getattr(self, '_disposed', False):
            return True
        try:
            if self.stop() is False: return False
            if self.health_monitor.dispose() is False: return False
            self.enabled = False
            self._disposed = True
            logger.info("FaultToleranceManager disposed")
        except Exception as e:
            logger.warning(f"FaultToleranceManager dispose 失败: {e}")
            return False
        return True
    
    def update_node_health(self, node_id: str, metrics: HealthMetrics):
        """更新节点健康状态"""
        if not self.enabled:
            return
            
        self.health_monitor.update_health_metrics(node_id, metrics)
    
    def _on_health_status_change(self, node_id: str, status: HealthStatus, metrics: HealthMetrics):
        """健康状态变化回调"""
        try:
            if status in [HealthStatus.WARNING, HealthStatus.CRITICAL, HealthStatus.FAILED]:
                # 检测具体故障
                failures = self.failure_detector.detect_failures(node_id, metrics)
                if self.failure_detector.last_detection_error:
                    logger.error(f"故障检测未评估(node={node_id}): "
                                 f"{self.failure_detector.last_detection_error}")
                
                # 为每个故障创建和执行恢复计划
                for failure in failures:
                    recovery_plan = self.recovery_engine.create_recovery_plan(failure)
                    
                    # 异步执行恢复计划
                    threading.Thread(
                        target=self.recovery_engine.execute_recovery_plan,
                        args=(recovery_plan,),
                        daemon=True
                    ).start()
            
        except Exception as e:
            logger.error(f"处理健康状态变化失败: {e}")
    
    def _register_default_recovery_callbacks(self):
        """注册默认恢复回调"""
        
        def restart_service_callback(failure_event: FailureEvent) -> bool:
            """重启服务回调"""
            logger.info(f"执行服务重启: 节点 {failure_event.node_id}")
            # 这里应该实现实际的服务重启逻辑
            logger.warning('恢复动作未接入，未执行')
            return False
        
        def failover_node_callback(failure_event: FailureEvent) -> bool:
            """节点故障转移回调"""
            logger.info(f"执行节点故障转移: 节点 {failure_event.node_id}")
            # 这里应该实现实际的故障转移逻辑
            logger.warning('恢复动作未接入，未执行')
            return False
        
        def scale_up_callback(failure_event: FailureEvent) -> bool:
            """扩容回调"""
            logger.info(f"执行系统扩容: 节点 {failure_event.node_id}")
            # 这里应该实现实际的扩容逻辑
            logger.warning('恢复动作未接入，未执行')
            return False
        
        def isolate_node_callback(failure_event: FailureEvent) -> bool:
            """隔离节点回调"""
            logger.info(f"执行节点隔离: 节点 {failure_event.node_id}")
            # 这里应该实现实际的节点隔离逻辑
            logger.warning('恢复动作未接入，未执行')
            return False
        
        def notify_admin_callback(failure_event: FailureEvent) -> bool:
            """通知管理员回调"""
            logger.warning(f"通知管理员: 节点 {failure_event.node_id} 发生故障 - {failure_event.description}")
            # 这里应该实现实际的通知逻辑（邮件、短信、钉钉等）
            logger.warning('恢复动作未接入，未执行')
            return False
        
        def auto_heal_callback(failure_event: FailureEvent) -> bool:
            """自动修复回调"""
            logger.info(f"执行自动修复: 节点 {failure_event.node_id}")
            # 这里应该实现实际的自动修复逻辑
            logger.warning('恢复动作未接入，未执行')
            return False
        
        # 注册回调
        self.recovery_engine.register_recovery_callback(RecoveryAction.RESTART_SERVICE, restart_service_callback)
        self.recovery_engine.register_recovery_callback(RecoveryAction.FAILOVER_NODE, failover_node_callback)
        self.recovery_engine.register_recovery_callback(RecoveryAction.SCALE_UP, scale_up_callback)
        self.recovery_engine.register_recovery_callback(RecoveryAction.ISOLATE_NODE, isolate_node_callback)
        self.recovery_engine.register_recovery_callback(RecoveryAction.NOTIFY_ADMIN, notify_admin_callback)
        self.recovery_engine.register_recovery_callback(RecoveryAction.AUTO_HEAL, auto_heal_callback)
    
    def register_custom_recovery_callback(self, action: RecoveryAction, callback: Callable):
        """注册自定义恢复回调"""
        self.recovery_engine.register_recovery_callback(action, callback)
    
    def get_system_status(self) -> Dict[str, Any]:
        """获取系统整体状态"""
        try:
            failure_stats = self.failure_detector.get_failure_statistics()
            recovery_stats = self.recovery_engine.get_recovery_statistics()
            
            return {
                'enabled': self.enabled,
                'monitoring_active': self.health_monitor.monitoring_active,
                'failure_statistics': failure_stats,
                'detection_status': ('error' if self.failure_detector.last_detection_error
                                     else 'ok'),
                'last_detection_error': self.failure_detector.last_detection_error,
                'last_detection_unknown': list(self.failure_detector.last_detection_unknown),
                'recovery_statistics': recovery_stats,
                'timestamp': datetime.now().isoformat()
            }
            
        except Exception as e:
            logger.error(f"获取系统状态失败: {e}")
            return {'error': str(e)}
    
    def get_node_status(self, node_id: str) -> Dict[str, Any]:
        """获取特定节点状态"""
        try:
            health_trend = self.health_monitor.get_node_health_trend(node_id)
            failure_stats = self.failure_detector.get_failure_statistics(node_id)
            
            return {
                'node_id': node_id,
                'health_trend': health_trend,
                'failure_statistics': failure_stats,
                'detection_status': ('error' if self.failure_detector.last_detection_error
                                     else 'ok'),
                'last_detection_error': self.failure_detector.last_detection_error,
                'timestamp': datetime.now().isoformat()
            }
            
        except Exception as e:
            logger.error(f"获取节点状态失败: {e}")
            return {'error': str(e)}

# 全局实例
fault_tolerance_manager = FaultToleranceManager()

def get_fault_tolerance_manager() -> FaultToleranceManager:
    """获取故障容错管理器实例"""
    return fault_tolerance_manager
