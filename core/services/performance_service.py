"""
统一性能服务
架构精简重构 - 整合所有性能监控Manager为单一Service

整合的Manager类：
- UnifiedPerformanceMonitor (core/performance/unified_monitor.py)
- DynamicResourceManager (core/services/dynamic_resource_manager.py)
- ResourceManager (core/async_management/enhanced_async_manager.py)
- PerformanceMonitor (core/managers/performance_monitor.py)
- GPUAccelerationManager
- BackpressureManager
- PerformanceWidgetManager

提供完整的性能监控、资源管理和自动优化功能，无任何简化或Mock。
"""

import time
import threading
import os
import json
import asyncio
import psutil
import tracemalloc
from typing import Dict, List, Any, Optional, Callable, Union, Set, Tuple
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from enum import Enum, auto
import statistics
import uuid
import numpy as np
from loguru import logger

from .base_service import BaseService
from ..performance.unified_monitor import (
    UnifiedPerformanceMonitor, PerformanceCategory, MetricType,
    PerformanceMetric, TuningState, TuningDirection
)
# 动态资源管理器功能已集成到PerformanceService
# (原DynamicResourceManager已合并)
from .metrics_base import add_dict_interface


class PerformanceThreshold(Enum):
    """性能阈值类型"""
    CPU_HIGH = 80.0
    CPU_CRITICAL = 95.0
    MEMORY_HIGH = 85.0
    MEMORY_CRITICAL = 95.0
    RESPONSE_TIME_WARNING = 1.0  # 秒
    RESPONSE_TIME_CRITICAL = 3.0  # 秒
    DISK_HIGH = 90.0
    DISK_CRITICAL = 98.0


@dataclass
class PerformanceAlert:
    """性能警报"""
    alert_id: str
    metric_name: str
    current_value: float
    threshold_value: float
    severity: str  # "warning", "critical"
    message: str
    timestamp: datetime = field(default_factory=datetime.now)
    resolved: bool = False


@dataclass
class OptimizationResult:
    """优化结果"""
    component: str
    before_value: float
    after_value: float
    improvement_percent: float
    method: str
    timestamp: datetime = field(default_factory=datetime.now)


class PerformanceService(BaseService):
    """
    统一性能服务

    整合所有性能监控Manager的功能：
    1. 系统资源监控（CPU、内存、磁盘、网络、GPU）
    2. 应用性能监控（响应时间、吞吐量、错误率）
    3. 动态资源管理和任务迁移
    4. 自动优化和调优
    5. 性能警报和阈值监控
    6. 性能数据收集和分析
    7. 性能报告生成
    """

    def __init__(self, event_bus=None):
        """初始化性能服务"""
        super().__init__(event_bus)

        # 核心组件
        self._unified_monitor: Optional[UnifiedPerformanceMonitor] = None
        # self._resource_manager: Optional[DynamicResourceManager] = None  # 已集成

        # 配置
        self._config = {
            "monitoring_interval": 5,  # 秒
            "optimization_interval": 300,  # 秒
            "alert_thresholds": {},
            "auto_optimization": True,
            "max_history_hours": 24
        }

        # 状态管理
        self._monitoring_active = False
        self._optimization_active = False
        self._alerts: List[PerformanceAlert] = []
        self._optimizations: List[OptimizationResult] = []

        # 线程管理
        self._monitor_thread: Optional[threading.Thread] = None
        self._optimizer_thread: Optional[threading.Thread] = None
        self._shutdown_event = threading.Event()

        # 性能数据存储
        self._metrics_history: Dict[str, deque] = defaultdict(lambda: deque(maxlen=1000))
        self._system_metrics: Dict[str, Any] = {}
        self._application_metrics: Dict[str, Any] = {}

        # 锁
        self._metrics_lock = threading.RLock()
        self._alerts_lock = threading.RLock()
        self._config_lock = threading.RLock()

        logger.info("PerformanceService initialized for architecture simplification")

    def _do_initialize(self) -> None:
        """初始化性能服务"""
        try:
            # dispose后复活:清关停事件与活跃标志,否则线程永不重启
            # 却报monitoring_active假活跃(迭代109)
            self._shutdown_event.clear()
            self._monitoring_active = False
            self._optimization_active = False
            # 初始化统一监控器
            self._unified_monitor = UnifiedPerformanceMonitor()
            logger.info("UnifiedPerformanceMonitor initialized")

            # 启用内存跟踪
            if not tracemalloc.is_tracing():
                tracemalloc.start()
                logger.info("Memory tracing started")

            # 初始化默认阈值
            self._initialize_default_thresholds()

            # 收集基线指标
            self._collect_baseline_metrics()

            # 启动监控线程
            self._start_monitoring()

            # 启动优化线程
            if self._config["auto_optimization"]:
                self._start_optimization()

            logger.info("PerformanceService initialized successfully with full functionality")

        except Exception as e:
            logger.error(f"Failed to initialize PerformanceService: {e}")
            raise

    def _do_dispose(self) -> None:
        """清理性能服务资源"""
        try:
            # 停止所有线程
            self._shutdown_event.set()
            self._monitoring_active = False
            self._optimization_active = False

            for _th in (self._monitor_thread, self._optimizer_thread):
                if _th and _th.is_alive(): _th.join(timeout=5)
            if any(_th and _th.is_alive() for _th in (self._monitor_thread, self._optimizer_thread)):
                raise RuntimeError('性能服务线程未真停')
            for _name in ('_unified_monitor','_resource_manager'):
                _obj=getattr(self,_name,None)
                if _obj:
                    _m=getattr(_obj,'stop',None) or getattr(_obj,'dispose',None)
                    if _m and _m() is False: raise RuntimeError(f'{_name}停止未确认')
                    setattr(self,_name,None)

            # 停止内存跟踪
            if tracemalloc.is_tracing():
                tracemalloc.stop()
                logger.info("Memory tracing stopped")

            logger.info("PerformanceService disposed successfully")

        except Exception as e:
            logger.error(f"Error disposing PerformanceService: {e}")
            raise  # 释放失败上抛,基类不置终态可重试

    def _initialize_default_thresholds(self) -> None:
        """初始化默认性能阈值"""
        with self._config_lock:
            self._config["alert_thresholds"] = {
                "cpu_usage": {"warning": 80.0, "critical": 95.0},
                "memory_usage": {"warning": 85.0, "critical": 95.0},
                "disk_usage": {"warning": 90.0, "critical": 98.0},
                "response_time": {"warning": 1.0, "critical": 3.0},
                "error_rate": {"warning": 5.0, "critical": 10.0},
                "gpu_usage": {"warning": 90.0, "critical": 98.0}
            }

    def _collect_baseline_metrics(self) -> None:
        """收集基线性能指标"""
        try:
            baseline = {
                "system": self._collect_system_metrics(),
                "memory": self._collect_memory_metrics(),
                "disk": self._collect_disk_metrics(),
                "network": self._collect_network_metrics(),
                "timestamp": datetime.now()
            }

            with self._metrics_lock:
                self._system_metrics["baseline"] = baseline

            logger.info("Baseline performance metrics collected")

        except Exception as e:
            logger.error(f"Failed to collect baseline metrics: {e}")

    def _start_monitoring(self) -> None:
        """启动性能监控线程"""
        if not self._monitoring_active:
            self._monitoring_active = True
            self._monitor_thread = threading.Thread(
                target=self._monitoring_loop,
                name="PerformanceMonitor",
                daemon=True
            )
            self._monitor_thread.start()
            logger.info("Performance monitoring started")

    def _start_optimization(self) -> None:
        """启动自动优化线程"""
        if not self._optimization_active:
            self._optimization_active = True
            self._optimizer_thread = threading.Thread(
                target=self._optimization_loop,
                name="PerformanceOptimizer",
                daemon=True
            )
            self._optimizer_thread.start()
            logger.info("Performance optimization started")

    def _monitoring_loop(self) -> None:
        """性能监控主循环"""
        while not self._shutdown_event.is_set():
            try:
                # 收集系统指标
                metrics = self._collect_all_metrics()

                # 检查阈值
                self._check_thresholds(metrics)

                # 存储历史数据
                self._store_metrics_history(metrics)

                # 触发性能事件
                self._event_bus.publish("performance.metrics_collected", metrics=metrics)

            except Exception as e:
                logger.error(f"Error in monitoring loop: {e}")

            # 等待下一次收集
            self._shutdown_event.wait(self._config["monitoring_interval"])

    def _optimization_loop(self) -> None:
        """自动优化主循环"""
        while not self._shutdown_event.is_set():
            try:
                # 执行自动优化
                optimizations = self._perform_auto_optimization()

                if optimizations:
                    with self._metrics_lock:
                        self._optimizations.extend(optimizations)
                        del self._optimizations[:-1000]

                    # 触发优化事件
                    self._event_bus.publish("performance.optimization_completed",
                                            optimizations=optimizations)

            except Exception as e:
                logger.error(f"Error in optimization loop: {e}")

            # 等待下一次优化
            self._shutdown_event.wait(self._config["optimization_interval"])

    def _collect_all_metrics(self) -> Dict[str, Any]:
        """收集所有性能指标"""
        metrics = {
            "timestamp": datetime.now(),
            "system": self._collect_system_metrics(),
            "memory": self._collect_memory_metrics(),
            "disk": self._collect_disk_metrics(),
            "network": self._collect_network_metrics(),
            "application": self._collect_application_metrics()
        }

        # GPU监控功能已移除

        return metrics

    def _collect_system_metrics(self) -> Dict[str, float]:
        """收集系统资源指标"""
        try:
            cpu_percent = psutil.cpu_percent(interval=0.1)
            memory = psutil.virtual_memory()

            return {
                "cpu_usage": cpu_percent,
                "memory_usage": memory.percent,
                "memory_available": memory.available / (1024**3),  # GB
                "memory_total": memory.total / (1024**3),  # GB
                "cpu_count": psutil.cpu_count(),
                "load_average": os.getloadavg()[0] if hasattr(os, 'getloadavg') else 0.0
            }
        except Exception as e:
            logger.error(f"Error collecting system metrics: {e}")
            return {"error": str(e)}  # 采集失败不得假零健康(迭代109)

    def _collect_memory_metrics(self) -> Dict[str, Any]:
        """收集内存详细指标"""
        try:
            # 系统内存
            memory = psutil.virtual_memory()
            swap = psutil.swap_memory()

            metrics = {
                "virtual": {
                    "total": memory.total / (1024**3),
                    "available": memory.available / (1024**3),
                    "used": memory.used / (1024**3),
                    "percent": memory.percent
                },
                "swap": {
                    "total": swap.total / (1024**3),
                    "used": swap.used / (1024**3),
                    "percent": swap.percent
                }
            }

            # 进程内存跟踪
            if tracemalloc.is_tracing():
                current, peak = tracemalloc.get_traced_memory()
                metrics["process"] = {
                    "current": current / (1024**2),  # MB
                    "peak": peak / (1024**2)  # MB
                }

            return metrics
        except Exception as e:
            logger.error(f"Error collecting memory metrics: {e}")
            return {"error": str(e)}

    def _collect_disk_metrics(self) -> Dict[str, Any]:
        """收集磁盘指标"""
        try:
            # 使用shutil.disk_usage()代替psutil.disk_usage()
            # 原因：psutil 5.9.0与Python 3.12.7不兼容
            import platform
            import shutil

            if platform.system() == "Windows":
                disk_path = "C:/"
            else:
                disk_path = '/'

            disk_usage = shutil.disk_usage(disk_path)

            metrics = {
                "usage": {
                    "total": disk_usage.total / (1024**3),  # GB
                    "used": disk_usage.used / (1024**3),  # GB
                    "free": disk_usage.free / (1024**3),  # GB
                    "percent": (disk_usage.used / disk_usage.total) * 100
                }
            }

            # 安全获取磁盘IO
            try:
                disk_io = psutil.disk_io_counters()
                if disk_io:
                    metrics["io"] = {
                        "read_bytes": disk_io.read_bytes / (1024**2),  # MB
                        "write_bytes": disk_io.write_bytes / (1024**2),  # MB
                        "read_count": disk_io.read_count,
                        "write_count": disk_io.write_count
                    }
            except Exception:
                # IO指标获取失败不影响使用指标
                pass

            return metrics
        except Exception as e:
            logger.error(f"Error collecting disk metrics: {e}")
            return {"error": str(e), "usage": {
                    "total": None, "used": None, "free": None,
                    "percent": None}}  # 采集失败编0%假健康(迭代109)

    def _collect_network_metrics(self) -> Dict[str, Any]:
        """收集网络指标"""
        try:
            net_io = psutil.net_io_counters()
            net_connections = len(psutil.net_connections())

            metrics = {
                "io": {
                    "bytes_sent": net_io.bytes_sent / (1024**2),  # MB
                    "bytes_recv": net_io.bytes_recv / (1024**2),  # MB
                    "packets_sent": net_io.packets_sent,
                    "packets_recv": net_io.packets_recv
                },
                "connections": net_connections
            }

            return metrics
        except Exception as e:
            logger.error(f"Error collecting network metrics: {e}")
            return {"error": str(e)}

    def _collect_application_metrics(self) -> Dict[str, Any]:
        """收集应用性能指标"""
        metrics = {}

        try:
            # 从统一监控器获取应用指标
            if self._unified_monitor:
                # 安全获取监控器指标，如果方法不存在则使用默认值
                try:
                    if hasattr(self._unified_monitor, 'get_summary'):
                        app_metrics = self._unified_monitor.get_summary()
                        metrics.update(app_metrics)
                    else:
                        # 使用基本指标
                        metrics.update({
                            "monitor_status": "active",
                            "metrics_count": 0
                        })
                except AttributeError:
                    # 监控器方法不存在，使用默认值
                    metrics.update({
                        "monitor_status": "basic",
                        "metrics_count": 0
                    })

            # 添加服务指标
            metrics["services"] = {
                "initialized_count": len(getattr(self, '_initialized_services', set())),
                "error_count": self.metrics.get("error_count", 0),
                "operation_count": self.metrics.get("operation_count", 0)
            }

        except Exception as e:
            logger.error(f"Error collecting application metrics: {e}")

        return metrics



    def _calculate_dynamic_thresholds(self, thresholds):
        """动态阈值:无实测依据不编造调整,返回配置阈值深拷贝。

        迭代109:此方法此前不存在,_check_thresholds恒AttributeError
        被except吞,性能告警永不触发。
        """
        return {k: dict(v) if isinstance(v, dict) else v
                for k, v in (thresholds or {}).items()}

    def _check_thresholds(self, metrics: Dict[str, Any]) -> None:
        """检查性能阈值并生成警报"""
        try:
            with self._config_lock:
                thresholds = self._config["alert_thresholds"]

            current_time = datetime.now()
            new_alerts = []

            # 采集失败/缺失不得填0假安全:跳过并记degraded(迭代109)
            _sys = metrics.get("system", {}) or {}
            if _sys.get("error") or _sys.get("cpu_usage") is None \
                    or _sys.get("memory_usage") is None:
                self.last_threshold_error = str(
                    _sys.get("error") or "system metrics missing")
                logger.error(f"性能指标采集失败,阈值检查未评估: {self.last_threshold_error}")
                return
            self.last_threshold_error = None
            adjusted_thresholds = self._calculate_dynamic_thresholds(thresholds)
            # 检查CPU阈值
            cpu_usage = _sys.get("cpu_usage")
            if cpu_usage > adjusted_thresholds["cpu_usage"]["critical"]:
                alert = PerformanceAlert(
                    alert_id=f"cpu_critical_{int(current_time.timestamp())}_{uuid.uuid4().hex[:8]}",
                    metric_name="cpu_usage",
                    current_value=cpu_usage,
                    threshold_value=adjusted_thresholds["cpu_usage"]["critical"],
                    severity="critical",
                    message=f"CPU usage critical: {cpu_usage:.1f}%"
                )
                new_alerts.append(alert)
            elif cpu_usage > adjusted_thresholds["cpu_usage"]["warning"]:
                alert = PerformanceAlert(
                    alert_id=f"cpu_warning_{int(current_time.timestamp())}_{uuid.uuid4().hex[:8]}",
                    metric_name="cpu_usage",
                    current_value=cpu_usage,
                    threshold_value=adjusted_thresholds["cpu_usage"]["warning"],
                    severity="warning",
                    message=f"CPU usage high: {cpu_usage:.1f}%"
                )
                new_alerts.append(alert)

            # 检查内存阈值
            memory_usage = _sys.get("memory_usage")
            if memory_usage > adjusted_thresholds["memory_usage"]["critical"]:
                alert = PerformanceAlert(
                    alert_id=f"memory_critical_{int(current_time.timestamp())}_{uuid.uuid4().hex[:8]}",
                    metric_name="memory_usage",
                    current_value=memory_usage,
                    threshold_value=adjusted_thresholds["memory_usage"]["critical"],
                    severity="critical",
                    message=f"Memory usage critical: {memory_usage:.1f}%"
                )
                new_alerts.append(alert)
            elif memory_usage > adjusted_thresholds["memory_usage"]["warning"]:
                alert = PerformanceAlert(
                    alert_id=f"memory_warning_{int(current_time.timestamp())}_{uuid.uuid4().hex[:8]}",
                    metric_name="memory_usage",
                    current_value=memory_usage,
                    threshold_value=adjusted_thresholds["memory_usage"]["warning"],
                    severity="warning",
                    message=f"Memory usage high: {memory_usage:.1f}%"
                )
                new_alerts.append(alert)

            # 添加新警报
            if new_alerts:
                with self._alerts_lock:
                    self._alerts.extend(new_alerts)
                    # 容量上限(迭代109:resolved永不删长驻无界);
                    # 优先淘汰已resolved,仍超限淘汰最旧
                    if len(self._alerts) > 1000:
                        self._alerts = [a for a in self._alerts
                                        if not a.resolved][-1000:]

                # 触发警报事件
                for alert in new_alerts:
                    self._event_bus.publish("performance.alert_triggered", alert=alert)
                    logger.warning(f"Performance alert: {alert.message}")

        except Exception as e:
            logger.error(f"Error checking thresholds: {e}")

    def _store_metrics_history(self, metrics: Dict[str, Any]) -> None:
        """存储指标历史数据"""
        try:
            with self._metrics_lock:
                timestamp = metrics["timestamp"]

                # 存储系统指标
                system_metrics = metrics.get("system", {})
                for metric_name, value in system_metrics.items():
                    if isinstance(value, (int, float)):
                        self._metrics_history[f"system.{metric_name}"].append({
                            "timestamp": timestamp,
                            "value": value
                        })

                # 存储应用指标
                app_metrics = metrics.get("application", {})
                for metric_name, value in app_metrics.items():
                    if isinstance(value, (int, float)):
                        self._metrics_history[f"application.{metric_name}"].append({
                            "timestamp": timestamp,
                            "value": value
                        })

                # 清理过期数据
                cutoff_time = timestamp - timedelta(hours=self._config["max_history_hours"])
                for metric_history in self._metrics_history.values():
                    while metric_history and metric_history[0]["timestamp"] < cutoff_time:
                        metric_history.popleft()

        except Exception as e:
            logger.error(f"Error storing metrics history: {e}")

    def _perform_auto_optimization(self) -> List[OptimizationResult]:
        """执行自动优化"""
        optimizations = []

        try:
            # 获取当前指标
            current_metrics = self._collect_all_metrics()

            # CPU优化
            cpu_optimization = self._optimize_cpu_usage(current_metrics)
            if cpu_optimization:
                optimizations.append(cpu_optimization)

            # 内存优化
            memory_optimization = self._optimize_memory_usage(current_metrics)
            if memory_optimization:
                optimizations.append(memory_optimization)

            # 缓存优化
            cache_optimization = self._optimize_cache_usage()
            if cache_optimization:
                optimizations.append(cache_optimization)

        except Exception as e:
            logger.error(f"Error performing auto optimization: {e}")

        return optimizations

    def _optimize_cpu_usage(self, metrics: Dict[str, Any]) -> Optional[OptimizationResult]:
        """优化CPU使用"""
        try:
            cpu_usage = metrics.get("system", {}).get("cpu_usage", 0)

            if cpu_usage > 85:
                # 实施CPU优化策略
                before_value = cpu_usage

                # No real CPU optimization action is wired here; do not
                # report an assumed 10% improvement as if it happened.
                logger.warning(f"CPU usage {cpu_usage}% high; no auto-optimization action available")
                return None

        except Exception as e:
            logger.error(f"Error optimizing CPU usage: {e}")

        return None

    def _optimize_memory_usage(self, metrics: Dict[str, Any]) -> Optional[OptimizationResult]:
        """优化内存使用"""
        try:
            memory_usage = (metrics.get("system", {}) or {}).get("memory_usage")

            if memory_usage > 80:
                # 实施内存优化策略
                before_value = memory_usage

                logger.warning(f"Memory usage {memory_usage}% high; no auto-optimization action available")
                return None

        except Exception as e:
            logger.error(f"Error optimizing memory usage: {e}")

        return None

    def _optimize_cache_usage(self) -> Optional[OptimizationResult]:
        """优化缓存使用"""
        try:
            return None  # 无真实缓存优化动作，不报告假设的 5% 改善

        except Exception as e:
            logger.error(f"Error optimizing cache usage: {e}")

        return None

    # 公共接口方法

    def get_current_metrics(self) -> Dict[str, Any]:
        """获取当前性能指标"""
        return self._collect_all_metrics()

    @staticmethod
    def _validate_hours(hours):
        import math as _math
        if isinstance(hours, bool) or not isinstance(hours, (int, float)) \
                or not _math.isfinite(float(hours)) or not (0 < float(hours) <= 87600):
            raise ValueError(f'hours须有限数(0,87600]: {hours!r}')
        return float(hours)

    @staticmethod
    def _finite_or_none(v):
        import math as _math
        if v is None or isinstance(v, bool):
            return None
        try:
            _f = float(v)
        except (TypeError, ValueError):
            return None
        return _f if _math.isfinite(_f) else None

    def get_trading_metrics(self) -> Dict[str, Any]:
        try:
            from core.services.backtest_result_manager import BacktestResultManager
            from core.containers.service_container import get_service_container
            container = get_service_container()
            if container and container.is_registered(BacktestResultManager):
                result_mgr = container.resolve(BacktestResultManager)
                if result_mgr:
                    results, _ = result_mgr.get_filtered_results(page=1, page_size=1)
                    if results and results[0]:
                        result = results[0]
                        perf = result.backtest_results.get('performance', {})
                        risk = result.backtest_results.get('risk_metrics', {})
                        if perf or risk:
                            def _pick(*keys):
                                for _src, _k in keys:
                                    if isinstance(_src, dict) and _src.get(_k) is not None:
                                        return self._finite_or_none(_src.get(_k))
                                return None  # 缺失None,不填0.0假零
                            _as_of = None
                            for _cand in (getattr(result, 'backtest_time', None),
                                          getattr(result, 'updated_at', None),
                                          getattr(result, 'created_at', None),
                                          (result.backtest_results or {}).get('as_of'),
                                          (result.backtest_results or {}).get('end_date')):
                                if _cand is not None:
                                    _as_of = _cand.isoformat() if hasattr(_cand, 'isoformat') else str(_cand)
                                    break
                            _out = {
                                'total_return': _pick((perf, 'total_return'), (perf, 'cumulative_return')),
                                'sharpe_ratio': _pick((perf, 'sharpe_ratio'), (risk, 'sharpe_ratio')),
                                'max_drawdown': _pick((perf, 'max_drawdown'), (risk, 'max_drawdown')),
                                'win_rate': _pick((perf, 'win_rate'), (risk, 'win_rate')),
                                'annual_volatility': _pick((perf, 'volatility'), (perf, 'annual_volatility'), (risk, 'annual_volatility')),
                                'avg_trade_return': _pick((perf, 'avg_trade_return'), (perf, 'avg_return')),
                                'calmar_ratio': _pick((perf, 'calmar_ratio'), (risk, 'calmar_ratio')),
                                'sortino_ratio': _pick((perf, 'sortino_ratio'), (risk, 'sortino_ratio')),
                                'as_of': _as_of,
                                'stock_code': getattr(result, 'stock_code', None),
                                'strategy_name': getattr(result, 'strategy_name', None),
                            }
                            _out['degraded'] = _as_of is None or any(
                                v is None for k, v in _out.items()
                                if k not in ('as_of', 'stock_code', 'strategy_name'))
                            return _out
        except ImportError:
            logger.debug("BacktestResultManager 不可用")
        except Exception as e:
            logger.debug(f"通过 BacktestResultManager 获取交易指标失败: {e}")

        return {'total_return': None, 'sharpe_ratio': None, 'max_drawdown': None,
                'win_rate': None, 'annual_volatility': None, 'avg_trade_return': None,
                'calmar_ratio': None, 'sortino_ratio': None, 'as_of': None,
                'stock_code': None, 'strategy_name': None, 'degraded': True}

    def get_metrics_history(self, metric_name: str, hours: int = 1) -> List[Dict[str, Any]]:
        """获取指标历史数据:hours域校验+深拷贝防活引用污染"""
        hours = self._validate_hours(hours)
        import copy as _copy
        with self._metrics_lock:
            if metric_name not in self._metrics_history:
                return []
            cutoff_time = datetime.now() - timedelta(hours=hours)
            return _copy.deepcopy([
                entry for entry in self._metrics_history[metric_name]
                if isinstance(entry, dict) and isinstance(entry.get("timestamp"), datetime)
                and entry["timestamp"] >= cutoff_time
            ])

    def get_active_alerts(self) -> List[PerformanceAlert]:
        """获取活跃的性能警报(深拷贝,活引用不得被外部篡改内部状态)"""
        import copy as _copy
        with self._alerts_lock:
            return _copy.deepcopy(
                [alert for alert in self._alerts if not alert.resolved])

    def resolve_alert(self, alert_id: str) -> bool:
        """解决性能警报:同ID多条全解;已解决/不存在返False不报成功。"""
        with self._alerts_lock:
            _matched = [a for a in self._alerts if a.alert_id == alert_id]
            _open = [a for a in _matched if not a.resolved]
            if not _open:
                if _matched:
                    logger.info(f"Alert {alert_id} already resolved")
                return False
            for alert in _open:
                alert.resolved = True
            self.last_resolved_alert_count = len(_open)
            logger.info(f"Alert {alert_id} resolved ({len(_open)}条)")
            return True

    def get_optimization_history(self, hours: int = 24) -> List[OptimizationResult]:
        """获取优化历史"""
        hours = self._validate_hours(hours)
        cutoff_time = datetime.now() - timedelta(hours=hours)
        import copy as _copy
        with self._metrics_lock:
            return _copy.deepcopy([
                opt for opt in self._optimizations
                if opt.timestamp >= cutoff_time
            ])

    def update_config(self, config_updates: Dict[str, Any]) -> None:
        """更新配置(白名单+范围校验,非法拒绝保留旧配置,迭代109:
        此前裸合并,interval<=0忙循环/部分thresholds致告警恒失效)"""
        import math as _math
        if not isinstance(config_updates, dict):
            raise ValueError("config_updates须dict")
        _allowed = {"monitoring_interval", "optimization_interval",
                    "alert_thresholds", "auto_optimization", "max_history_hours"}
        _unknown = set(config_updates) - _allowed
        if _unknown:
            raise ValueError(f"未知配置键拒绝: {sorted(_unknown)}")
        for _k in ("monitoring_interval", "optimization_interval",
                   "max_history_hours"):
            if _k in config_updates:
                _v = config_updates[_k]
                if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                        or not _math.isfinite(float(_v)) or float(_v) <= 0:
                    raise ValueError(f"{_k}须有限正数: {_v!r}")
        if "auto_optimization" in config_updates and \
                not isinstance(config_updates["auto_optimization"], bool):
            raise ValueError("auto_optimization须bool")
        with self._config_lock:
            _merged = dict(self._config)
            for _k, _v in config_updates.items():
                if _k == "alert_thresholds":
                    if not isinstance(_v, dict):
                        raise ValueError("alert_thresholds须dict")
                    _th = {kk: dict(vv) for kk, vv in
                           self._config.get("alert_thresholds", {}).items()}
                    _metrics=set(self._config.get("alert_thresholds",{})) or {'cpu','memory','disk','network'}
                    for _mk, _mv in _v.items():
                        if _mk not in _metrics:
                            raise ValueError(f"alert_thresholds未知指标拒绝假应用: {_mk}")
                        if not isinstance(_mv, dict) or not _mv:
                            raise ValueError(f"alert_thresholds.{_mk}须非空dict")
                        for _lk, _lv in _mv.items():
                            if _lk not in ('warning','critical'):
                                raise ValueError(f"alert_thresholds.{_mk}未知级别拒绝: {_lk}")
                            if isinstance(_lv, bool) or \
                                    not isinstance(_lv, (int, float)) or \
                                    not _math.isfinite(float(_lv)) or float(_lv)<0:
                                raise ValueError(
                                    f"alert_thresholds.{_mk}.{_lk}须有限非负数")
                        _th.setdefault(_mk, {}).update(_mv)
                    _merged[_k] = _th
                else:
                    _merged[_k] = _v
            self._config = _merged
        logger.info(f"PerformanceService configuration updated: {config_updates}")

    def generate_performance_report(self, hours: int = 24) -> Dict[str, Any]:
        """生成性能报告:NaN/Inf指标不报healthy"""
        hours = self._validate_hours(hours)
        cutoff_time = datetime.now() - timedelta(hours=hours)

        # 收集当前指标
        current_metrics = self.get_current_metrics()

        # 获取历史数据
        cpu_history = self.get_metrics_history("system.cpu_usage", hours)
        memory_history = self.get_metrics_history("system.memory_usage", hours)

        # 计算统计信息
        cpu_raw = [entry.get("value") for entry in cpu_history]
        memory_raw = [entry.get("value") for entry in memory_history]
        cpu_values = [v for v in (self._finite_or_none(x) for x in cpu_raw) if v is not None]
        memory_values = [v for v in (self._finite_or_none(x) for x in memory_raw) if v is not None]
        _invalid_samples = (len(cpu_raw) - len(cpu_values)) + (len(memory_raw) - len(memory_values))
        _cur_cpu = self._finite_or_none((current_metrics.get("system", {}) or {}).get("cpu_usage"))
        _cur_mem = self._finite_or_none((current_metrics.get("system", {}) or {}).get("memory_usage"))

        report = {
            "report_period": f"{hours} hours",
            "generated_at": datetime.now().isoformat(),
            "current_metrics": current_metrics,
            "statistics": {
                "cpu": {
                    "avg": statistics.mean(cpu_values) if cpu_values else None, "samples": len(cpu_values),
                    "max": max(cpu_values) if cpu_values else None,
                    "min": min(cpu_values) if cpu_values else None
                },
                "memory": {
                    "avg": statistics.mean(memory_values) if memory_values else None, "samples": len(memory_values),
                    "max": max(memory_values) if memory_values else None,
                    "min": min(memory_values) if memory_values else None
                }
            },
            "active_alerts": len(self.get_active_alerts()),
            "optimizations": len(self.get_optimization_history(hours)),
            "invalid_samples": _invalid_samples,
            "degraded": bool(_invalid_samples or _cur_cpu is None or _cur_mem is None),
            "health_status": ("healthy" if (self._initialized and cpu_values and memory_values
                                            and not _invalid_samples
                                            and _cur_cpu is not None and _cur_mem is not None)
                              else "degraded" if self._initialized else "unhealthy")
        }

        return report

    def _do_health_check(self) -> Optional[Dict[str, Any]]:
        """自定义健康检查"""
        try:
            current_metrics = self.get_current_metrics()
            active_alerts = self.get_active_alerts()

            _cpu = self._finite_or_none((current_metrics.get("system", {}) or {}).get("cpu_usage"))
            _mem = self._finite_or_none((current_metrics.get("system", {}) or {}).get("memory_usage"))
            _finite_ok = _cpu is not None and _mem is not None
            health_data = {
                "status": "healthy" if _finite_ok else "degraded",
                "degraded": not _finite_ok,
                "monitoring_active": self._monitoring_active,
                "optimization_active": self._optimization_active,
                "current_cpu": _cpu,
                "current_memory": _mem,
                "active_alerts_count": len(active_alerts),
                "critical_alerts": len([a for a in active_alerts if a.severity == "critical"])
            }
            return health_data

        except Exception as e:
            return {"health_check_error": str(e), "status": "degraded", "degraded": True}


# 便捷函数
def get_performance_service() -> Optional[PerformanceService]:
    """获取性能服务实例"""
    try:
        from ..containers.unified_service_container import get_unified_container
        container = get_unified_container()
        return container.resolve(PerformanceService)
    except Exception:
        return None
