#!/usr/bin/env python3
"""
性能数据桥接服务

负责将系统中各个性能监控组件的数据桥接到深度分析服务，
确保深度分析功能能够获得实时的性能数据。
"""

import time
import threading
from typing import Dict, Any, Optional
from datetime import datetime, timedelta
from loguru import logger

from core.services.deep_analysis_service import get_deep_analysis_service
from core.events import EventBus, get_event_bus
from core.metrics.events import ApplicationMetricRecorded, SystemResourceUpdated


class PerformanceDataBridge:
    """性能数据桥接器"""

    def __init__(self, event_bus: Optional[EventBus] = None):
        # HVD-241-P1-B: event_bus or → is not None (EventBus __len__ falsy 陷阱, R240-P0-007)
        self.event_bus = event_bus if event_bus is not None else get_event_bus()
        self.deep_analysis_service = get_deep_analysis_service()
        self._running = False
        self._collection_thread = None
        self._last_collection_time = None

        # 数据收集间隔（秒）
        self.collection_interval = 10

        # 事件处理器注册
        self._register_event_handlers()

        logger.info("性能数据桥接器初始化完成")

    def _register_event_handlers(self):
        """注册事件处理器"""
        try:
            # 监听应用指标事件
            self.event_bus.subscribe(ApplicationMetricRecorded, self._handle_application_metric)

            # 监听系统资源更新事件
            self.event_bus.subscribe(SystemResourceUpdated, self._handle_system_resource)

            logger.info("性能数据桥接器事件处理器注册完成")
        except Exception as e:
            logger.error(f"注册事件处理器失败: {str(e)}")

    def _handle_application_metric(self, event: ApplicationMetricRecorded):
        """处理应用指标事件"""
        try:
            # 将应用指标转发到深度分析服务
            self.deep_analysis_service.record_operation_timing(
                event.operation_name,
                event.duration
            )

            # 记录成功率相关指标
            success_rate = 1.0 if event.was_successful else 0.0
            self.deep_analysis_service.record_metric(
                f"{event.operation_name}_success_rate",
                success_rate,
                "application"
            )

            logger.debug(f"应用指标已桥接: {event.operation_name} - {event.duration:.3f}s")

        except Exception as e:
            logger.error(f"处理应用指标事件失败: {str(e)}")

    def _handle_system_resource(self, event: SystemResourceUpdated):
        """处理系统资源更新事件"""
        try:
            # 将系统资源指标转发到深度分析服务
            self.deep_analysis_service.record_metric("cpu_usage", event.cpu_percent, "system")
            self.deep_analysis_service.record_metric("memory_usage", event.memory_percent, "system")
            self.deep_analysis_service.record_metric("disk_usage", event.disk_percent, "system")

            logger.debug(f"系统资源已桥接: CPU={event.cpu_percent:.1f}%, MEM={event.memory_percent:.1f}%, DISK={event.disk_percent:.1f}%")

        except Exception as e:
            logger.error(f"处理系统资源事件失败: {str(e)}")

    def start_active_collection(self):
        """开始主动数据收集"""
        if self._running:
            logger.warning("性能数据收集已在运行")
            return

        self._running = True
        self._collection_thread = threading.Thread(
            target=self._collection_loop,
            name="PerformanceDataCollection",
            daemon=True
        )
        self._collection_thread.start()

        logger.info("性能数据主动收集已启动")

    def stop_active_collection(self) -> bool:
        """停止主动数据收集;未真停返False。"""
        if not self._running and not (self._collection_thread and self._collection_thread.is_alive()):
            return True
        self._running = False
        if self._collection_thread and self._collection_thread.is_alive():
            self._collection_thread.join(timeout=5)
        if self._collection_thread and self._collection_thread.is_alive():
            logger.error("性能数据收集线程未真停"); return False
        logger.info("性能数据主动收集已停止"); return True

    def _collection_loop(self):
        """数据收集循环"""
        logger.info("性能数据收集循环启动")

        while self._running:
            try:
                _ok_sys = self._collect_system_metrics()
                _ok_app = self._collect_application_metrics()
                # 两路皆失败不更新新鲜戳;须真bool True才算采集成功
                if _ok_sys is True or _ok_app is True:
                    self._last_collection_time = datetime.now()

                time.sleep(self.collection_interval)

            except Exception as e:
                logger.error(f"数据收集循环错误: {str(e)}")
                time.sleep(1)  # 错误时短暂延迟

    def _collect_system_metrics(self):
        """收集系统指标"""
        try:
            import psutil

            # CPU使用率
            cpu_percent = psutil.cpu_percent(interval=0.1)
            self.deep_analysis_service.record_metric("cpu_usage", cpu_percent, "system")

            # 内存使用率
            memory = psutil.virtual_memory()
            self.deep_analysis_service.record_metric("memory_usage", memory.percent, "system")

            # 磁盘使用率（Windows兼容）
            import os
            if os.name == 'nt':  # Windows
                disk = psutil.disk_usage('C:')
            else:  # Unix/Linux
                disk = psutil.disk_usage('/')
            disk_percent = (disk.used / disk.total) * 100
            self.deep_analysis_service.record_metric("disk_usage", disk_percent, "system")
            return True

        except ImportError:
            # iter169: 无 psutil 不编造 0.0 指标
            logger.warning("psutil 不可用, 系统指标未评估不记录")
            return False

        except Exception as e:
            try:
                logger.error(f"收集系统指标失败: {str(e)}")
            except Exception:
                # 如果logger.error也失败，使用最基本的记录方式
                logger.info("收集系统指标时发生错误")
            return False

    def _collect_application_metrics(self):
        """收集应用指标;任一路真采集到并记录才返True,两路皆无/失败返False"""
        _collected = False
        try:
            from core.performance.unified_monitor import get_performance_monitor
            monitor = get_performance_monitor()
            if monitor and hasattr(monitor, 'stats') and monitor.stats:
                for name, stats in monitor.stats.items():
                    if hasattr(stats, 'avg_time') and stats.avg_time > 0:
                        self.deep_analysis_service.record_operation_timing(
                            name, stats.avg_time)
                        _collected = True
                if _collected:
                    logger.debug(f"应用指标收集完成: {len(monitor.stats)} 个操作")
        except Exception as e:
            logger.debug(f"收集应用指标时出现问题: {str(e)}")
        try:
            from core.containers import get_service_container
            from core.metrics.app_metrics_service import ApplicationMetricsService
            container = get_service_container()
            if container:
                try:
                    app_metrics = container.resolve(ApplicationMetricsService)
                    metrics = app_metrics.get_metrics()
                    if isinstance(metrics, dict):
                        for name, metric_data in metrics.items():
                            if not isinstance(metric_data, dict):
                                continue
                            avg_duration = metric_data.get('avg_duration', 0)
                            if isinstance(avg_duration, (int, float)) and not isinstance(avg_duration, bool) and avg_duration > 0:
                                self.deep_analysis_service.record_operation_timing(
                                    name, avg_duration)
                                _collected = True
                        if _collected:
                            logger.debug(f"应用服务指标收集完成: {len(metrics)} 个操作")
                except Exception as e:
                    logger.debug(f"应用指标服务不可用: {str(e)}")
        except Exception as e:
            logger.debug(f"收集应用服务指标时出现问题: {str(e)}")
        return _collected is True

    def get_status(self) -> Dict[str, Any]:
        """获取桥接器状态"""
        metrics_count = len(self.deep_analysis_service.metrics_history)
        operations_count = sum(len(timings) for timings in self.deep_analysis_service.operation_timings.values())

        return {
            "running": self._running,
            "last_collection": self._last_collection_time.isoformat() if self._last_collection_time else None,
            "metrics_count": metrics_count,
            "operations_count": operations_count,
            "collection_interval": self.collection_interval
        }


# 全局实例
_performance_bridge = None


def get_performance_bridge() -> PerformanceDataBridge:
    """获取性能数据桥接器实例"""
    global _performance_bridge
    if _performance_bridge is None:
        _performance_bridge = PerformanceDataBridge()
    return _performance_bridge


def initialize_performance_bridge(auto_start: bool = True) -> PerformanceDataBridge:
    """初始化性能数据桥接器"""
    bridge = get_performance_bridge()

    from core.bool_parsing import strict_bool as _sb_bridge
    if _sb_bridge(auto_start):
        bridge.start_active_collection()

    logger.info("性能数据桥接器初始化完成")
    return bridge


if __name__ == "__main__":
    # 测试代码
    bridge = initialize_performance_bridge()

    # 等待一段时间让数据收集
    time.sleep(5)

    # 显示状态
    status = bridge.get_status()
    logger.info(f"桥接器状态: {status}")

    # 测试深度分析功能
    analysis_service = get_deep_analysis_service()
    bottlenecks = analysis_service.analyze_bottlenecks()
    logger.info(f"瓶颈分析结果: {len(bottlenecks)} 个瓶颈")

    # 停止收集
    bridge.stop_active_collection()
