# core/metrics/aggregation_service.py
import math
import time
from core.cache_freshness import is_fresh_ts
import threading
from typing import Dict, Any, List, Optional, Callable
from datetime import datetime, timedelta
from threading import Lock, Thread
import json

from ..events import EventBus
from .events import SystemResourceUpdated, ApplicationMetricRecorded
from .repository import MetricsRepository
from loguru import logger


class MetricsAggregationService:
    """
    指标聚合服务

    负责聚合和处理系统和应用程序性能指标，提供历史趋势分析和报警功能。
    """

    def __init__(self, event_bus: Optional[EventBus] = None, repository: Optional[MetricsRepository] = None):
        """
        初始化指标聚合服务

        Args:
            event_bus: 事件总线
            repository: 指标数据仓储
        """
        self.event_bus = event_bus
        self.repository = repository
        self.aggregation_interval = 60  # 聚合间隔（秒）

        # 移除硬编码的告警阈值，改为使用专业的告警规则引擎
        # 告警判断现在由 AlertRuleEngine 统一处理
        # self.alert_thresholds = {
        #     "cpu": 80.0,  # CPU使用率阈值
        #     "memory": 80.0,  # 内存使用率阈值
        #     "disk": 90.0,  # 磁盘使用率阈值
        #     "operation_time": 5.0,  # 操作响应时间阈值（秒）
        #     "error_rate": 0.1  # 错误率阈值
        # }

        # 资源指标缓存
        self.resource_metrics = {
            "cpu": [],
            "memory": [],
            "disk": []
        }

        # 应用指标缓存
        self.app_metrics: Dict[str, List[Dict[str, Any]]] = {}

        self._lock = Lock()
        self._disposed = False
        self._stop_event = threading.Event()
        self._aggregation_thread: Optional[Thread] = None

        # 注册事件处理器
        if self.event_bus:
            self.event_bus.subscribe(
                SystemResourceUpdated, self._handle_resource_update)
            self.event_bus.subscribe(
                ApplicationMetricRecorded, self._handle_app_metric)
            # R242-B-003 (2026-08-04): 'MetricsAggregated' 为合法数据快照事件 (60s 周期聚合发布,
            # aggregation_service.py:211), 当前无订阅者 (ORPHAN_PUB)。按 R8 §8.1 铁律 #1 显式注册,
            # 消除 publish 未注册 warning, 保留事件作为未来趋势/历史展示的现成数据通道
            # (dashboard 可经 get_recent_metrics() 主动读取, 无需事件订阅)
            self.event_bus.register_event_type(
                'MetricsAggregated', source='metrics_aggregation_service')

    def start(self) -> None:
        """启动聚合服务;dispose 后终态拒绝复活"""
        if getattr(self, '_disposed', False):
            raise RuntimeError("MetricsAggregationService 已 dispose(终态),拒绝 start 复活")
        if self._aggregation_thread is not None and self._aggregation_thread.is_alive():
            logger.warning("指标聚合服务已在运行")
            return

        self._stop_event.clear()
        self._aggregation_thread = Thread(
            target=self._aggregation_loop,
            daemon=True,
            name="MetricsAggregationThread"
        )
        self._aggregation_thread.start()
        logger.info("指标聚合服务已启动")

    def stop(self) -> bool:
        """停止聚合服务;未真停返False。"""
        if self._aggregation_thread is None or not self._aggregation_thread.is_alive():
            return True
        self._stop_event.set()
        self._aggregation_thread.join(timeout=5.0)
        if self._aggregation_thread.is_alive():
            logger.error("指标聚合线程未真停"); return False
        logger.info("指标聚合服务已停止"); return True

    @staticmethod
    def _valid_percent(v) -> bool:
        return (not isinstance(v, bool) and isinstance(v, (int, float))
                and math.isfinite(v) and 0.0 <= v <= 100.0)

    def _handle_resource_update(self, event: SystemResourceUpdated) -> bool:
        """处理资源更新;先全量校验后入缓存/落库,disk=None 跳过不崩,坏值整批拒绝无部分状态"""
        if getattr(self, '_disposed', False):
            return False
        cpu, mem, disk = event.cpu_percent, event.memory_percent, event.disk_percent
        if not self._valid_percent(cpu) or not self._valid_percent(mem) or (disk is not None and not self._valid_percent(disk)):
            logger.error(f"资源指标域外拒绝整批: cpu={cpu!r} memory={mem!r} disk={disk!r}")
            return False
        with self._lock:
            now = time.time()
            self.resource_metrics["cpu"].append({"value": float(cpu), "timestamp": now})
            self.resource_metrics["memory"].append({"value": float(mem), "timestamp": now})
            if disk is not None:
                self.resource_metrics["disk"].append({"value": float(disk), "timestamp": now})
            for _k in self.resource_metrics:
                del self.resource_metrics[_k][:-10000]
            self._check_resource_thresholds(event)
            if self.repository:
                self.repository.store_metric(metric_name="cpu_usage", value=float(cpu), category="system")
                self.repository.store_metric(metric_name="memory_usage", value=float(mem), category="system")
                if disk is not None:
                    self.repository.store_metric(metric_name="disk_usage", value=float(disk), category="system")
        return True

    MAX_OPERATION_KEYS = 512

    def _handle_app_metric(self, event: ApplicationMetricRecorded) -> bool:
        """处理应用指标;duration 域校验+was_successful strict_bool,先校验后入缓存/落库"""
        if getattr(self, '_disposed', False):
            return False
        from core.bool_parsing import strict_bool
        name, duration = event.operation_name, event.duration
        if not isinstance(name, str) or not name.strip():
            logger.error(f"应用指标拒绝空名: {name!r}")
            return False
        if (isinstance(duration, bool) or not isinstance(duration, (int, float))
                or not math.isfinite(duration) or duration < 0):
            logger.error(f"应用指标拒绝坏 duration: {duration!r}")
            return False
        success = strict_bool(event.was_successful)
        name = name.strip()
        with self._lock:
            if name not in self.app_metrics \
                    and len(self.app_metrics) >= self.MAX_OPERATION_KEYS:
                logger.error(f"operation 键基数超上限拒绝新键: {name!r}")
                return False
            self.app_metrics.setdefault(name, []).append(
                {"duration": float(duration), "success": success, "timestamp": time.time()})
            del self.app_metrics[name][:-10000]
            self._check_app_thresholds(event)
            if self.repository:
                self.repository.store_metric(
                    metric_name=f"operation.{name}", value=float(duration),
                    category="application", metadata={"success": str(success)})
        return True

    def _aggregation_loop(self) -> None:
        """聚合循环"""
        while not self._stop_event.is_set():
            try:
                # 等待下一个聚合间隔
                self._stop_event.wait(self.aggregation_interval)
                if self._stop_event.is_set():
                    break

                # 执行聚合
                self._aggregate_metrics()

            except Exception as e:
                logger.error(f"指标聚合过程中出错: {e}")

    def _aggregate_metrics(self) -> None:
        """聚合指标数据"""
        with self._lock:
            # 聚合资源指标
            aggregated_resources = self._aggregate_resource_metrics()

            # 聚合应用指标
            aggregated_apps = self._aggregate_app_metrics()

            # 清理旧数据
            self._clean_old_metrics()

            # 发布聚合结果
            if self.event_bus:
                try:
                    # 创建事件数据对象
                    event_data = {
                        "resources": aggregated_resources,
                        "applications": aggregated_apps,
                        "timestamp": time.time()
                    }
                    # 使用正确的参数调用 publish - 使用关键字参数而不是位置参数
                    self.event_bus.publish("MetricsAggregated", **event_data)
                except Exception as e:
                    logger.error(f"发布聚合指标事件失败: {e}")

    def _aggregate_resource_metrics(self) -> Dict[str, Dict[str, float]]:
        """
        聚合资源指标

        Returns:
            聚合结果
        """
        result = {}

        for resource_type, metrics in self.resource_metrics.items():
            if not metrics:
                continue

            # 计算平均值、最大值、最小值
            values = [m["value"] for m in metrics]
            result[resource_type] = {
                "avg": sum(values) / len(values),
                "max": max(values),
                "min": min(values),
                "count": len(values)
            }

        return result

    def _aggregate_app_metrics(self) -> Dict[str, Dict[str, Any]]:
        """
        聚合应用指标

        Returns:
            聚合结果
        """
        result = {}

        for operation_name, metrics in self.app_metrics.items():
            if not metrics:
                continue

            # 计算平均响应时间、最大响应时间、错误率
            durations = [m["duration"] for m in metrics]
            from core.bool_parsing import strict_bool as _sb
            success_count = sum(1 for m in metrics if _sb(m["success"]))

            result[operation_name] = {
                "avg_duration": sum(durations) / len(durations),
                "max_duration": max(durations),
                "min_duration": min(durations),
                "call_count": len(metrics),
                "error_count": len(metrics) - success_count,
                "error_rate": (len(metrics) - success_count) / len(metrics)
            }

        return result

    def _clean_old_metrics(self) -> None:
        """清理旧指标数据"""
        # 保留最近10分钟的数据
        cutoff_time = time.time() - (10 * 60)

        # 清理资源指标
        for resource_type in self.resource_metrics:
            self.resource_metrics[resource_type] = [
                m for m in self.resource_metrics[resource_type]
                if m["timestamp"] >= cutoff_time
            ]

        # 清理应用指标:过期后删空键,不残留基数
        for operation_name in list(self.app_metrics):
            _kept = [m for m in self.app_metrics[operation_name]
                     if m["timestamp"] >= cutoff_time]
            if _kept:
                self.app_metrics[operation_name] = _kept
            else:
                del self.app_metrics[operation_name]

    def _check_resource_thresholds(self, event: SystemResourceUpdated) -> None:
        """
        检查资源指标是否超过阈值

        注意：此方法已被重构，不再进行硬编码的阈值检查。
        告警判断现在由专业的 AlertRuleEngine 统一处理，支持：
        - 数据库配置的告警规则
        - 动态阈值调整
        - 规则优先级管理
        - 告警去重和静默期

        Args:
            event: 系统资源更新事件
        """
        # 移除硬编码的告警阈值检查逻辑
        # 告警判断现在由 AlertRuleEngine 统一处理
        # 这样可以避免重复告警，并支持更灵活的规则配置

        _disk = event.disk_percent
        logger.debug(f"资源指标更新: CPU={event.cpu_percent}%, "
                     f"内存={event.memory_percent}%, 磁盘={_disk}%")

        # 通过 EventBus 发出阈值超标告警事件，重新连通已废弃的告警调用链
        # 下游订阅者（如 AlertRuleEngine、UI通知组件）可监听这些事件进行处理
        if event.cpu_percent > 80 or event.memory_percent > 80 or (event.disk_percent is not None and event.disk_percent > 90):
            if self.event_bus:
                try:
                    self.event_bus.publish("ResourceThresholdExceeded",
                        cpu_percent=event.cpu_percent,
                        memory_percent=event.memory_percent,
                        disk_percent=event.disk_percent,
                        timestamp=time.time()
                    )
                    logger.debug(f"发布资源阈值超标告警: CPU={event.cpu_percent}%, "
                                 f"内存={event.memory_percent}%, 磁盘={event.disk_percent}%")
                except Exception as pub_error:
                    logger.error(f"发布资源告警事件失败: {pub_error}")

    def _check_app_thresholds(self, event: ApplicationMetricRecorded) -> None:
        """
        检查应用指标是否超过阈值

        注意：此方法已被重构，不再进行硬编码的阈值检查。
        应用指标告警判断现在由专业的 AlertRuleEngine 统一处理。

        Args:
            event: 应用指标记录事件
        """
        # 移除硬编码的应用指标告警阈值检查逻辑
        # 应用指标告警判断现在由 AlertRuleEngine 统一处理

        from core.bool_parsing import strict_bool as _sb2
        _success = _sb2(event.was_successful)
        logger.debug(f"应用指标记录: 操作={event.operation_name}, "
                     f"持续时间={event.duration}秒, 成功={_success}")

        # 通过 EventBus 发出应用指标阈值超标告警事件，重新连通已废弃的告警调用链
        if (isinstance(event.duration, (int, float)) and not isinstance(event.duration, bool) and event.duration > 5.0) or not _success:
            if self.event_bus:
                try:
                    self.event_bus.publish("ApplicationThresholdExceeded",
                        operation_name=event.operation_name,
                        duration=event.duration,
                        was_successful=_success,
                        timestamp=time.time()
                    )
                    logger.info(f"发布应用阈值超标告警: 操作={event.operation_name}, "
                                f"耗时={event.duration:.2f}秒, 成功={event.was_successful}")
                except Exception as pub_error:
                    logger.error(f"发布应用告警事件失败: {pub_error}")

    def set_aggregation_interval(self, interval: int) -> None:
        """
        设置聚合间隔

        Args:
            interval: 聚合间隔（秒）
        """
        if isinstance(interval, bool) or not isinstance(interval, int) \
                or not (1 <= interval <= 86400):
            raise ValueError(f"aggregation interval 须有界正整数[1,86400]: {interval!r}")
        if getattr(self, '_disposed', False):
            raise RuntimeError("MetricsAggregationService 已 dispose,拒绝改 interval")
        self.aggregation_interval = max(10, interval)  # 最小10秒

    # def set_alert_threshold(self, metric_name: str, value: float) -> bool:  # 已废弃
    def _deprecated_set_alert_threshold(self, metric_name: str, value: float) -> bool:
        """
        设置告警阈值

        注意：此方法已被废弃，告警阈值现在通过 AlertRuleEngine 管理。
        请使用 AlertRuleEngine 的配置接口来设置告警规则。

        Args:
            metric_name: 指标名称
            value: 阈值

        Returns:
            是否设置成功
        """
        logger.warning(f"set_alert_threshold 方法已废弃，请使用 AlertRuleEngine 配置告警规则")
        return False

    # def get_alert_thresholds(self) -> Dict[str, float]:  # 已废弃
    def _deprecated_get_alert_thresholds(self) -> Dict[str, float]:
        """
        获取告警阈值

        注意：此方法已被废弃，告警阈值现在通过 AlertRuleEngine 管理。
        请使用 AlertRuleEngine 的配置接口来获取告警规则。

        Returns:
            告警阈值字典
        """
        logger.warning(f"get_alert_thresholds 方法已废弃，请使用 AlertRuleEngine 获取告警规则")
        return {}

    def get_recent_metrics(self) -> Dict[str, Any]:
        """
        获取最近的指标数据

        Returns:
            指标数据
        """
        with self._lock:
            # 获取最近的资源指标
            recent_resources = {}
            _now = time.time()
            _oldest = None
            for resource_type, metrics in self.resource_metrics.items():
                if metrics and is_fresh_ts(metrics[-1]["timestamp"], 601, now=_now):
                    recent_resources[resource_type] = metrics[-1]["value"]
                    _oldest = metrics[-1]["timestamp"] if _oldest is None else min(_oldest, metrics[-1]["timestamp"])

            # 获取聚合的应用指标
            app_metrics = self._aggregate_app_metrics()

            return {
                "resources": recent_resources,
                "applications": app_metrics,
                # 数据自身时间戳,不盖当前时间冒充新鲜;无新鲜数据=None
                "timestamp": _oldest,
                "age_seconds": (_now - _oldest) if _oldest is not None else None,
            }

    def dispose(self) -> bool:
        """释放资源;终态,start 不得复活"""
        self._disposed = True
        _stopped = self.stop()

        # 取消事件订阅
        if self.event_bus:
            try:
                self.event_bus.unsubscribe(
                    SystemResourceUpdated, self._handle_resource_update)
                self.event_bus.unsubscribe(
                    ApplicationMetricRecorded, self._handle_app_metric)
            except Exception as e:
                logger.error(f"取消事件订阅失败: {e}")
        return _stopped
