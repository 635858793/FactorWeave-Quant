#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
UI业务逻辑适配器

提供UI组件与业务逻辑服务之间的统一适配接口，实现：
- 服务发现和连接管理
- 数据格式转换和适配
- 状态同步和事件传播
- 错误处理和降级机制

作者: FactorWeave-Quant团队
版本: 1.0
"""

import threading
from typing import Dict, List, Any, Optional, Union, Callable, Type
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from abc import ABC, abstractmethod

from PyQt5.QtCore import QObject, pyqtSignal, QTimer, QThread
from PyQt5.QtWidgets import QApplication

# 导入核心服务
from loguru import logger
try:
    from core.containers.service_container import ServiceContainer
    try:
        from core.containers import get_service_container
    except ImportError:
        # 如果__init__.py没有导出，直接导入
        from core.containers.service_container import get_service_container

    from core.services.service_bootstrap import ServiceBootstrap
    from core.importdata.task_status_manager import TaskStatusManager
    from core.services.ai_prediction_service import AIPredictionService
    from core.performance.unified_performance_coordinator import UnifiedPerformanceCoordinator
    from core.services.unified_data_quality_monitor import UnifiedDataQualityMonitor
    # ImportOrchestrationService 不存在，暂时注释掉
    # from core.services.import_orchestration_service import ImportOrchestrationService
    from core.ai.user_behavior_learner import UserBehaviorLearner
    from core.ai.config_recommendation_engine import ConfigRecommendationEngine
    from core.ai.config_impact_analyzer import ConfigImpactAnalyzer
    from core.services.cache_service import CacheService
    # EnhancedDistributedService 不存在，使用 DistributedService
    from core.services.distributed_service import DistributedService as EnhancedDistributedService
    from core.ai.data_anomaly_detector import DataAnomalyDetector

    CORE_SERVICES_AVAILABLE = True
    # 标记编排服务不可用
    ImportOrchestrationService = None
    logger.info("UI适配器核心服务导入成功")

except ImportError as e:
    CORE_SERVICES_AVAILABLE = False
    ImportOrchestrationService = None
    logger.warning(f"核心服务导入失败: {e}")
    import traceback
    logger.warning(f"详细导入错误: {traceback.format_exc()}")
    # 尝试使用loguru记录详细错误
    try:
        from loguru import logger as loguru_logger
        loguru_logger.warning(f"UI适配器核心服务导入失败，具体错误: {e}")
        loguru_logger.warning(f"错误堆栈: {traceback.format_exc()}")
    except ImportError:
        pass

logger = logger.bind(module=__name__)


class ServiceStatus(Enum):
    """服务状态枚举"""
    UNKNOWN = "unknown"
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    ERROR = "error"
    INITIALIZING = "initializing"


@dataclass
class ServiceInfo:
    """服务信息"""
    name: str
    service_type: Type
    instance: Optional[Any] = None
    status: ServiceStatus = ServiceStatus.UNKNOWN
    last_check: Optional[datetime] = None
    error_message: Optional[str] = None
    retry_count: int = 0
    max_retries: int = 3


@dataclass
class UIDataModel:
    """UI数据模型基类"""
    timestamp: datetime = field(default_factory=datetime.now)
    source_service: Optional[str] = None
    is_cached: bool = False
    cache_expiry: Optional[datetime] = None
    stale: bool = False  # 陈旧数据必须显式透出,不得冒充新鲜
    fetch_error: Optional[str] = None


@dataclass
class TaskStatusUIModel(UIDataModel):
    """任务状态UI模型"""
    task_id: str = ""
    name: str = ""
    status: str = ""
    progress: float = 0.0
    estimated_completion: Optional[datetime] = None
    performance_metrics: Dict[str, Any] = field(default_factory=dict)
    dependencies: List[str] = field(default_factory=list)
    error_message: Optional[str] = None


@dataclass
class AIStatusUIModel(UIDataModel):
    """AI状态UI模型"""
    prediction_accuracy: Optional[float] = None
    learning_progress: Optional[float] = None
    data_quality_score: Optional[float] = None
    recommendations_count: int = 0
    anomaly_alerts_count: int = 0
    active_models: List[str] = field(default_factory=list)
    last_prediction_time: Optional[datetime] = None


@dataclass
class PerformanceUIModel(UIDataModel):
    """性能指标UI模型"""
    cpu_usage: float = 0.0
    memory_usage: float = 0.0
    cache_hit_rate: float = 0.0
    active_tasks: int = 0
    throughput: float = 0.0
    response_time: float = 0.0
    distributed_nodes: int = 0
    node_status: Dict[str, str] = field(default_factory=dict)


@dataclass
class QualityUIModel(UIDataModel):
    """数据质量UI模型"""
    overall_score: object = None
    completeness: object = None
    accuracy: object = None
    consistency: object = None
    timeliness: object = None
    validity: object = None
    assessed: bool = False
    anomaly_count: int = 0
    critical_issues: List[str] = field(default_factory=list)


class UIBusinessLogicAdapter(QObject):
    """UI业务逻辑适配器"""

    # 信号定义
    service_status_changed = pyqtSignal(str, str)  # service_name, status
    task_status_updated = pyqtSignal(object)  # TaskStatusUIModel
    ai_status_updated = pyqtSignal(object)  # AIStatusUIModel
    performance_updated = pyqtSignal(object)  # PerformanceUIModel
    quality_updated = pyqtSignal(object)  # QualityUIModel
    error_occurred = pyqtSignal(str, str)  # service_name, error_message

    def __init__(self, parent=None):
        super().__init__(parent)
        # 全类方法使用 self.logger，此前从未赋值，任一方法走到日志行即
        # AttributeError（2026-12-27 AI页签实测：get_current_task_config 等）
        self.logger = logger

        # 服务容器
        self.service_container: Optional[ServiceContainer] = None
        self.services: Dict[str, ServiceInfo] = {}

        # 状态管理
        self._lock = threading.RLock()
        self._initialized = False
        self._update_timer = QTimer()

        # 缓存管理
        self._cache: Dict[str, Any] = {}
        self._cache_stale: Dict[str, bool] = {}
        self.last_fetch_error = None
        self._cache_expiry: Dict[str, datetime] = {}
        self._cache_duration = timedelta(seconds=30)  # 默认30秒缓存

        # 初始化
        self._initialize_services()
        self._setup_update_timer()

    def _initialize_services(self):
        """初始化服务连接"""
        try:
            if not CORE_SERVICES_AVAILABLE:
                logger.warning("核心服务不可用，适配器将以降级模式运行")
                return

            # 获取服务容器
            self.service_container = get_service_container()

            # 定义需要适配的服务
            service_definitions = {
                'task_status_manager': TaskStatusManager,
                'ai_prediction_service': AIPredictionService,
                'performance_coordinator': UnifiedPerformanceCoordinator,
                'quality_monitor': UnifiedDataQualityMonitor,
                # 'orchestration_service': ImportOrchestrationService,  # 不存在，暂时禁用
                'behavior_learner': UserBehaviorLearner,
                'config_recommendation': ConfigRecommendationEngine,
                'config_impact_analyzer': ConfigImpactAnalyzer,
                'cache_service': CacheService,
                'distributed_service': EnhancedDistributedService,
                'anomaly_detector': DataAnomalyDetector
            }

            # 标记可选服务（未注册时不警告，不影响核心功能）
            self._optional_services = {
                'task_status_manager',
                'performance_coordinator', 'quality_monitor',
                'behavior_learner', 'config_recommendation',
                'config_impact_analyzer', 'cache_service',
                'distributed_service', 'anomaly_detector'
            }

            # 初始化服务信息
            for name, service_type in service_definitions.items():
                self.services[name] = ServiceInfo(
                    name=name,
                    service_type=service_type,
                    status=ServiceStatus.INITIALIZING
                )

            # 尝试连接服务
            self._discover_services()
            self._initialized = True

            logger.info("UI业务逻辑适配器初始化完成")

        except Exception as e:
            logger.error(f"适配器初始化失败: {e}")
            self._initialized = False

    def _discover_services(self):
        """服务发现"""
        with self._lock:
            for name, service_info in self.services.items():
                try:
                    # 尝试从服务容器获取服务实例
                    if self.service_container and self.service_container.is_registered(service_info.service_type):
                        instance = self.service_container.resolve(service_info.service_type)
                        service_info.instance = instance
                        # resolve 成功只证明已注册, 探针通过才 AVAILABLE
                        _probe = getattr(instance, 'health_check', None) or getattr(instance, 'is_healthy', None)
                        if callable(_probe):
                            try:
                                _ok = bool(_probe())
                            except Exception:
                                _ok = False
                            service_info.status = ServiceStatus.AVAILABLE if _ok else ServiceStatus.ERROR
                        else:
                            service_info.status = ServiceStatus.UNKNOWN
                        service_info.last_check = datetime.now()
                        service_info.retry_count = 0
                        self.service_status_changed.emit(name, service_info.status.value)

                    else:
                        service_info.status = ServiceStatus.UNAVAILABLE
                        service_info.error_message = "服务未注册"
                        # 只对非可选服务输出警告
                        if not hasattr(self, '_optional_services') or name not in self._optional_services:
                            logger.warning(f"服务 {name} 未注册")
                        else:
                            logger.debug(f"可选服务 {name} 未注册（不影响核心功能）")
                        self.service_status_changed.emit(name, "unavailable")

                except Exception as e:
                    service_info.status = ServiceStatus.ERROR
                    service_info.error_message = str(e)
                    service_info.retry_count += 1

                    logger.error(f"连接服务 {name} 失败: {e}")
                    self.error_occurred.emit(name, str(e))

    def _setup_update_timer(self):
        """设置更新定时器"""
        self._update_timer.timeout.connect(self._periodic_update)
        self._update_timer.start(1000)  # 每秒更新一次

    def _periodic_update(self):
        """定期更新数据"""
        if not self._initialized:
            return

        try:
            # 更新任务状态
            self._update_task_status()

            # 更新AI状态
            self._update_ai_status()

            # 更新性能指标
            self._update_performance_metrics()

            # 更新质量指标
            self._update_quality_metrics()

            # 检查服务健康状态
            self._check_service_health()

        except Exception as e:
            logger.error(f"定期更新失败: {e}")

    def _update_task_status(self):
        """更新任务状态"""
        try:
            task_manager = self._get_service('task_status_manager')
            if not task_manager:
                return

            # 获取任务状态数据
            tasks_data = self._get_cached_or_fetch('task_status',
                                                   lambda: self._fetch_task_status(task_manager))

            if tasks_data is not None and len(tasks_data) == 0:
                # 真空也要发信号清旧行,不得无限期残留
                self.task_status_updated.emit(TaskStatusUIModel(
                    task_id='', name='', status='无任务', progress=0.0,
                    source_service='task_status_manager',
                    stale=self._cache_stale.get('task_status', False),
                    fetch_error=self.last_fetch_error if self._cache_stale.get('task_status') else None))
            if tasks_data:
                for task_data in tasks_data:
                    ui_model = TaskStatusUIModel(
                        task_id=task_data.get('id', ''),
                        name=task_data.get('name', ''),
                        status=task_data.get('status', ''),
                        progress=task_data.get('progress', 0.0),
                        estimated_completion=task_data.get('estimated_completion'),
                        performance_metrics=task_data.get('metrics', {}),
                        dependencies=task_data.get('dependencies', []),
                        error_message=task_data.get('error'),
                        source_service='task_status_manager', stale=self._cache_stale.get('task_status', False), fetch_error=self.last_fetch_error if self._cache_stale.get('task_status') else None
                    )
                    self.task_status_updated.emit(ui_model)

        except Exception as e:
            logger.error(f"更新任务状态失败: {e}")

    def _update_ai_status(self):
        """更新AI状态"""
        try:
            ai_service = self._get_service('ai_prediction_service')
            behavior_learner = self._get_service('behavior_learner')

            if not (ai_service or behavior_learner):
                return

            # 获取AI状态数据
            ai_data = self._get_cached_or_fetch('ai_status',
                                                lambda: self._fetch_ai_status(ai_service, behavior_learner))

            if ai_data:
                ui_model = AIStatusUIModel(
                    prediction_accuracy=ai_data.get('accuracy', 0.0),
                    active_models=ai_data.get('active_models', []),
                    learning_progress=ai_data.get('learning_progress', 0.0),
                    recommendations_count=ai_data.get('recommendations_count', 0),
                    anomaly_alerts_count=ai_data.get('anomaly_alerts', 0),
                    last_prediction_time=ai_data.get('last_prediction'),
                    source_service='ai_services', stale=self._cache_stale.get('ai_status', False), fetch_error=self.last_fetch_error if self._cache_stale.get('ai_status') else None
                )
                self.ai_status_updated.emit(ui_model)

        except Exception as e:
            logger.error(f"更新AI状态失败: {e}")

    def _update_performance_metrics(self):
        """更新性能指标"""
        try:
            perf_coordinator = self._get_service('performance_coordinator')
            cache_coordinator = self._get_service('cache_coordinator')
            distributed_service = self._get_service('distributed_service')

            if not perf_coordinator:
                return

            # 获取性能数据
            perf_data = self._get_cached_or_fetch('performance',
                                                  lambda: self._fetch_performance_data(
                                                      perf_coordinator, cache_coordinator, distributed_service))

            if perf_data:
                ui_model = PerformanceUIModel(
                    cpu_usage=perf_data.get('cpu_usage', 0.0),
                    memory_usage=perf_data.get('memory_usage', 0.0),
                    cache_hit_rate=perf_data.get('cache_hit_rate', 0.0),
                    active_tasks=perf_data.get('active_tasks', 0),
                    throughput=perf_data.get('throughput', 0.0),
                    response_time=perf_data.get('response_time', 0.0),
                    distributed_nodes=perf_data.get('distributed_nodes', 0),
                    node_status=perf_data.get('node_status', {}),
                    source_service='performance_services', stale=self._cache_stale.get('performance', False), fetch_error=self.last_fetch_error if self._cache_stale.get('performance') else None
                )
                self.performance_updated.emit(ui_model)

        except Exception as e:
            logger.error(f"更新性能指标失败: {e}")

    def _update_quality_metrics(self):
        """更新质量指标"""
        try:
            quality_monitor = self._get_service('quality_monitor')
            anomaly_detector = self._get_service('anomaly_detector')

            if not quality_monitor:
                return

            # 获取质量数据
            quality_data = self._get_cached_or_fetch('quality',
                                                     lambda: self._fetch_quality_data(quality_monitor, anomaly_detector))

            if quality_data:
                ui_model = QualityUIModel(
                    overall_score=quality_data.get('overall_score'),
                    completeness=quality_data.get('completeness'),
                    accuracy=quality_data.get('accuracy'),
                    consistency=quality_data.get('consistency'),
                    timeliness=quality_data.get('timeliness'),
                    validity=quality_data.get('validity'),
                    assessed=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(quality_data.get('assessed', False)),
                    anomaly_count=quality_data.get('anomaly_count', 0),
                    critical_issues=quality_data.get('critical_issues', []),
                    source_service='quality_services', stale=self._cache_stale.get('quality', False), fetch_error=self.last_fetch_error if self._cache_stale.get('quality') else None
                )
                self.quality_updated.emit(ui_model)

        except Exception as e:
            logger.error(f"更新质量指标失败: {e}")

    def _check_service_health(self):
        """检查服务健康状态"""
        current_time = datetime.now()

        with self._lock:
            for name, service_info in self.services.items():
                if service_info.status in (ServiceStatus.ERROR, ServiceStatus.UNKNOWN, ServiceStatus.AVAILABLE) and service_info.retry_count < service_info.max_retries:
                    # 重试连接失败的服务
                    if not service_info.last_check or (current_time - service_info.last_check).total_seconds() > 30:
                        self._retry_service_connection(name, service_info)

    def _retry_service_connection(self, name: str, service_info: ServiceInfo):
        """重试服务连接"""
        try:
            if self.service_container and self.service_container.is_registered(service_info.service_type):
                instance = self.service_container.resolve(service_info.service_type)
                service_info.instance = instance
                service_info.status = ServiceStatus.AVAILABLE
                service_info.last_check = datetime.now()
                service_info.error_message = None

                logger.info(f"服务 {name} 重连成功")
                self.service_status_changed.emit(name, "available")

        except Exception as e:
            service_info.retry_count += 1
            service_info.last_check = datetime.now()
            logger.warning(f"服务 {name} 重连失败 (尝试 {service_info.retry_count}/{service_info.max_retries}): {e}")

    def _get_service(self, service_name: str) -> Optional[Any]:
        """获取服务实例"""
        with self._lock:
            service_info = self.services.get(service_name)
            if service_info and service_info.status == ServiceStatus.AVAILABLE:
                return service_info.instance
            return None

    def _get_cached_or_fetch(self, cache_key: str, fetch_func: Callable) -> Optional[Any]:
        """获取缓存数据或重新获取"""
        current_time = datetime.now()

        # 检查缓存
        if cache_key in self._cache:
            expiry_time = self._cache_expiry.get(cache_key)
            if expiry_time and current_time < expiry_time:
                self._cache_stale[cache_key] = False
                return __import__('copy').deepcopy(self._cache[cache_key])
        try:
            data = fetch_func()
            if data is None:
                raise RuntimeError(f"{cache_key} fetch返回None")
            if not data and self._cache.get(cache_key):
                # 空结果覆盖非空:可能是服务变空/故障,保留旧数据标陈旧,
                # 不静默清零也不让旧行冒充新鲜(空终态口径待主人定版)
                self._cache_stale[cache_key] = True
                self.last_fetch_error = 'empty_result_after_nonempty'
                return __import__('copy').deepcopy(self._cache[cache_key])
            self._cache[cache_key] = __import__('copy').deepcopy(data)
            self._cache_expiry[cache_key] = current_time + self._cache_duration
            self._cache_stale[cache_key] = False
            self.last_fetch_error = None
            return __import__('copy').deepcopy(data)
        except Exception as e:
            logger.error(f"获取数据失败 ({cache_key}): {e}")
            self._cache_stale[cache_key] = True
            self.last_fetch_error = str(e)
            _old=self._cache.get(cache_key)
            return __import__('copy').deepcopy(_old) if _old is not None else None

    def _fetch_task_status(self, task_manager) -> Optional[List[Dict[str, Any]]]:
        """获取任务状态数据"""
        try:
            if hasattr(task_manager, 'get_all_tasks'):
                tasks = task_manager.get_all_tasks()
                return [self._convert_task_to_dict(task) for task in tasks]
            return []
        except Exception as e:
            logger.error(f"获取任务状态失败: {e}")
            raise

    def _fetch_ai_status(self, ai_service, behavior_learner) -> Optional[Dict[str, Any]]:
        """获取AI状态数据"""
        try:
            data = {}

            if ai_service and hasattr(ai_service, 'get_model_status'):
                ai_status = ai_service.get_model_status()
                data.update({
                    'accuracy': ai_status.get('accuracy', 0.0),
                    'active_models': ai_status.get('active_models', []),
                    'last_prediction': ai_status.get('last_prediction_time')
                })

            if behavior_learner and hasattr(behavior_learner, 'get_learning_progress'):
                learning_data = behavior_learner.get_learning_progress()
                data.update({
                    'learning_progress': learning_data.get('progress', 0.0),
                    'recommendations_count': learning_data.get('recommendations', 0)
                })

            return data
        except Exception as e:
            logger.error(f"获取AI状态失败: {e}")
            raise

    def _fetch_performance_data(self, perf_coordinator, cache_coordinator, distributed_service) -> Optional[Dict[str, Any]]:
        """获取性能数据"""
        try:
            data = {}

            if perf_coordinator and hasattr(perf_coordinator, 'get_current_metrics'):
                metrics = perf_coordinator.get_current_metrics()
                data.update({
                    'cpu_usage': metrics.get('cpu_usage', 0.0),
                    'memory_usage': metrics.get('memory_usage', 0.0),
                    'active_tasks': metrics.get('active_tasks', 0),
                    'throughput': metrics.get('throughput', 0.0),
                    'response_time': metrics.get('response_time', 0.0)
                })

            if cache_coordinator and hasattr(cache_coordinator, 'get_cache_statistics'):
                cache_stats = cache_coordinator.get_cache_statistics()
                data['cache_hit_rate'] = cache_stats.get('hit_rate', 0.0)

            if distributed_service and hasattr(distributed_service, 'get_node_status'):
                node_status = distributed_service.get_node_status()
                data.update({
                    'distributed_nodes': len(node_status),
                    'node_status': node_status
                })

            return data
        except Exception as e:
            logger.error(f"获取性能数据失败: {e}")
            raise

    def _fetch_quality_data(self, quality_monitor, anomaly_detector) -> Optional[Dict[str, Any]]:
        """获取质量数据"""
        try:
            data = {}

            if quality_monitor and hasattr(quality_monitor, 'get_quality_summary'):
                quality_summary = quality_monitor.get_quality_summary()
                data.update({
                    'overall_score': quality_summary.get('overall_score'),
                    'completeness': quality_summary.get('completeness'),
                    'accuracy': quality_summary.get('accuracy'),
                    'consistency': quality_summary.get('consistency'),
                    'timeliness': quality_summary.get('timeliness'),
                    'validity': quality_summary.get('validity'),
                    'assessed': quality_summary.get('assessed', False)
                })

            if anomaly_detector and hasattr(anomaly_detector, 'get_anomaly_count'):
                data.update({
                    'anomaly_count': anomaly_detector.get_anomaly_count(),
                    'critical_issues': (anomaly_detector.get_critical_count()
                                        if hasattr(anomaly_detector, 'get_critical_count')
                                        else None),
                    'detection_status': getattr(anomaly_detector,
                                                'last_detection_status', 'unknown'),
                })
            else:
                data.update({'anomaly_count': None, 'critical_issues': None,
                             'detection_status': 'unavailable'})

            return data
        except Exception as e:
            logger.error(f"获取质量数据失败: {e}")
            raise

    def _convert_task_to_dict(self, task) -> Dict[str, Any]:
        """将任务对象转换为字典"""
        try:
            return {
                'id': getattr(task, 'id', ''),
                'name': getattr(task, 'name', ''),
                'status': getattr(task, 'status', ''),
                'progress': getattr(task, 'progress', 0.0),
                'estimated_completion': getattr(task, 'estimated_completion', None),
                'metrics': getattr(task, 'performance_metrics', {}),
                'dependencies': getattr(task, 'dependencies', []),
                'error': getattr(task, 'error_message', None)
            }
        except Exception as e:
            logger.error(f"转换任务数据失败: {e}")
            return {}

    # 公共接口方法

    def is_initialized(self) -> bool:
        """检查是否已初始化"""
        return self._initialized

    def get_service_status(self, service_name: str) -> ServiceStatus:
        """获取服务状态"""
        with self._lock:
            service_info = self.services.get(service_name)
            return service_info.status if service_info else ServiceStatus.UNKNOWN

    def get_all_service_status(self) -> Dict[str, ServiceStatus]:
        """获取所有服务状态"""
        with self._lock:
            return {name: info.status for name, info in self.services.items()}

    def execute_import_task(self, config: Dict[str, Any]) -> bool:
        """执行导入任务"""
        try:
            import_engine = self._get_service('unified_import_engine')
            if not import_engine:
                logger.error("导入引擎不可用")
                return False

            if hasattr(import_engine, 'execute_task'):
                return import_engine.execute_task(config)
            elif hasattr(import_engine, 'start_import'):
                return import_engine.start_import(config)
            else:
                logger.error("导入引擎不支持任务执行")
                return False

        except Exception as e:
            logger.error(f"执行导入任务失败: {e}")
            return False

    def create_import_task(self, task_config: Dict[str, Any]) -> Optional[str]:
        """创建导入任务"""
        try:
            import_engine = self._get_service('unified_import_engine')
            task_manager = self._get_service('task_status_manager')

            if not import_engine:
                logger.error("导入引擎不可用")
                return None

            # 创建任务
            if hasattr(import_engine, 'create_task'):
                task_id = import_engine.create_task(task_config)
            elif hasattr(task_manager, 'create_task'):
                task_id = task_manager.create_task(task_config)
            else:
                logger.error("无法创建任务：缺少相应方法")
                return None

            logger.info(f"创建导入任务成功: {task_id}")
            return task_id

        except Exception as e:
            logger.error(f"创建导入任务失败: {e}")
            return None

    def cancel_import_task(self, task_id: str) -> bool:
        """取消导入任务"""
        try:
            import_engine = self._get_service('unified_import_engine')
            task_manager = self._get_service('task_status_manager')

            success = False

            # 尝试通过导入引擎取消
            if import_engine and hasattr(import_engine, 'cancel_task'):
                success = import_engine.cancel_task(task_id)

            # 尝试通过任务管理器取消
            if not success and task_manager and hasattr(task_manager, 'cancel_task'):
                success = task_manager.cancel_task(task_id)

            if success:
                logger.info(f"取消导入任务成功: {task_id}")
            else:
                logger.warning(f"取消导入任务失败: {task_id}")

            return success

        except Exception as e:
            logger.error(f"取消导入任务失败: {e}")
            return False

    def pause_import_task(self, task_id: str) -> bool:
        """暂停导入任务"""
        try:
            import_engine = self._get_service('unified_import_engine')

            if not import_engine:
                logger.error("导入引擎不可用")
                return False

            if hasattr(import_engine, 'pause_task'):
                success = import_engine.pause_task(task_id)
                if success:
                    logger.info(f"暂停导入任务成功: {task_id}")
                return success
            else:
                logger.error("导入引擎不支持任务暂停")
                return False

        except Exception as e:
            logger.error(f"暂停导入任务失败: {e}")
            return False

    def resume_import_task(self, task_id: str) -> bool:
        """恢复导入任务"""
        try:
            import_engine = self._get_service('unified_import_engine')

            if not import_engine:
                logger.error("导入引擎不可用")
                return False

            if hasattr(import_engine, 'resume_task'):
                success = import_engine.resume_task(task_id)
                if success:
                    logger.info(f"恢复导入任务成功: {task_id}")
                return success
            else:
                logger.error("导入引擎不支持任务恢复")
                return False

        except Exception as e:
            logger.error(f"恢复导入任务失败: {e}")
            return False

    def get_task_details(self, task_id: str) -> Optional[Dict[str, Any]]:
        """获取任务详细信息"""
        try:
            task_manager = self._get_service('task_status_manager')

            if not task_manager:
                logger.error("任务管理器不可用")
                return None

            if hasattr(task_manager, 'get_task'):
                task = task_manager.get_task(task_id)
                if task:
                    return self._convert_task_to_dict(task)
            elif hasattr(task_manager, 'get_task_status'):
                return task_manager.get_task_status(task_id)

            return None

        except Exception as e:
            logger.error(f"获取任务详情失败: {e}")
            raise

    def get_import_engine_status(self) -> Dict[str, Any]:
        """获取导入引擎状态"""
        try:
            import_engine = self._get_service('unified_import_engine')

            if not import_engine:
                return {
                    'status': 'unavailable',
                    'message': '导入引擎不可用'
                }

            status_data = {
                'status': 'available',
                'engine_type': type(import_engine).__name__,
                'capabilities': []
            }

            # 检查引擎能力
            capabilities = []
            if hasattr(import_engine, 'execute_task'):
                capabilities.append('task_execution')
            if hasattr(import_engine, 'create_task'):
                capabilities.append('task_creation')
            if hasattr(import_engine, 'cancel_task'):
                capabilities.append('task_cancellation')
            if hasattr(import_engine, 'pause_task'):
                capabilities.append('task_pause')
            if hasattr(import_engine, 'resume_task'):
                capabilities.append('task_resume')
            if hasattr(import_engine, 'get_statistics'):
                capabilities.append('statistics')
                # 获取统计信息
                try:
                    stats = import_engine.get_statistics()
                    status_data['statistics'] = stats
                except Exception as e:
                    logger.debug(f"获取导入统计信息失败: {e}")

            status_data['capabilities'] = capabilities

            return status_data

        except Exception as e:
            logger.error(f"获取导入引擎状态失败: {e}")
            return {
                'status': 'error',
                'message': str(e)
            }

    def validate_import_config(self, config: Dict[str, Any]) -> Dict[str, Any]:
        """验证导入配置"""
        try:
            import_engine = self._get_service('unified_import_engine')

            if not import_engine:
                return {
                    'valid': False,
                    'errors': ['导入引擎不可用']
                }

            # 尝试验证配置
            if hasattr(import_engine, 'validate_config'):
                return import_engine.validate_config(config)
            elif hasattr(import_engine, 'check_config'):
                result = import_engine.check_config(config)
                return {
                    'valid': result,
                    'errors': [] if result else ['配置验证失败']
                }
            else:
                # 基础验证
                errors = []
                if not config.get('data_source'):
                    errors.append('缺少数据源配置')
                if not config.get('target_table'):
                    errors.append('缺少目标表配置')

                return {
                    'valid': len(errors) == 0,
                    'errors': errors
                }

        except Exception as e:
            logger.error(f"验证导入配置失败: {e}")
            return {
                'valid': False,
                'errors': [str(e)]
            }

    def get_ai_recommendations(self, context: Dict[str, Any]) -> List[Dict[str, Any]]:
        """获取AI推荐"""
        try:
            recommendation_engine = self._get_service('config_recommendation')
            if not recommendation_engine:
                return []

            if hasattr(recommendation_engine, 'get_recommendations'):
                return recommendation_engine.get_recommendations(context)
            return []

        except Exception as e:
            logger.error(f"获取AI推荐失败: {e}")
            return []

    def analyze_config_impact(self, config_changes: Dict[str, Any]) -> Dict[str, Any]:
        """分析配置影响"""
        try:
            impact_analyzer = self._get_service('config_impact_analyzer')
            if not impact_analyzer:
                return {}

            if hasattr(impact_analyzer, 'analyze_impact'):
                return impact_analyzer.analyze_impact(config_changes)
            return {}

        except Exception as e:
            logger.error(f"分析配置影响失败: {e}")
            return {}

    def refresh_services(self):
        """刷新服务连接"""
        self._discover_services()

    def set_cache_duration(self, seconds: int):
        """设置缓存持续时间"""
        self._cache_duration = timedelta(seconds=seconds)

    def clear_cache(self):
        """清除缓存"""
        self._cache.clear()
        self._cache_expiry.clear()

    def trigger_anomaly_detection(self) -> str:
        """触发异常检测"""
        try:
            anomaly_detector = self._get_service('anomaly_detector')
            if not anomaly_detector:
                return "异常检测服务不可用"

            if hasattr(anomaly_detector, 'detect_all_anomalies'):
                results = anomaly_detector.detect_all_anomalies({})
                report = f"异常检测完成，发现 {len(results)} 个异常"
                self.logger.info(f"异常检测触发成功: {report}")
                return report
            else:
                return "异常检测服务不支持批量检测"

        except Exception as e:
            self.logger.error(f"触发异常检测失败: {e}")
            return f"异常检测失败: {e}"

    def trigger_ai_model_retrain(self):
        """触发AI模型重新训练"""
        try:
            ai_service = self._get_service('ai_prediction_service')
            if not ai_service:
                self.logger.warning("AI预测服务不可用")
                return

            if hasattr(ai_service, 'retrain_models'):
                ai_service.retrain_models()
                self.logger.info("AI模型重新训练触发成功")
            else:
                self.logger.warning("AI预测服务不支持模型重训练")

        except Exception as e:
            self.logger.error(f"触发AI模型重新训练失败: {e}")
            raise

    def trigger_user_behavior_learning(self):
        """触发用户行为学习"""
        try:
            behavior_learner = self._get_service('behavior_learner')
            if not behavior_learner:
                self.logger.warning("用户行为学习器不可用")
                return

            if hasattr(behavior_learner, 'trigger_learning'):
                behavior_learner.trigger_learning()
                self.logger.info("用户行为学习触发成功")
            else:
                self.logger.warning("用户行为学习器不支持手动触发")

        except Exception as e:
            self.logger.error(f"触发用户行为学习失败: {e}")
            raise

    def trigger_global_ai_optimization(self):
        """触发全局AI优化"""
        try:
            # 触发多个AI优化服务
            services_triggered = []

            # 触发配置推荐优化
            recommendation_engine = self._get_service('config_recommendation')
            if recommendation_engine and hasattr(recommendation_engine, 'optimize_recommendations'):
                recommendation_engine.optimize_recommendations()
                services_triggered.append('config_recommendation')

            # 触发缓存优化
            cache_coordinator = self._get_service('cache_coordinator')
            if cache_coordinator and hasattr(cache_coordinator, 'optimize_cache_strategy'):
                cache_coordinator.optimize_cache_strategy()
                services_triggered.append('cache_coordinator')

            # 触发性能优化
            perf_coordinator = self._get_service('performance_coordinator')
            if perf_coordinator and hasattr(perf_coordinator, 'auto_optimize'):
                perf_coordinator.auto_optimize()
                services_triggered.append('performance_coordinator')

            if services_triggered:
                self.logger.info(f"全局AI优化触发成功，涉及服务: {services_triggered}")
            else:
                self.logger.warning("没有可用的AI优化服务")

        except Exception as e:
            self.logger.error(f"触发全局AI优化失败: {e}")
            raise

    # 新增：AI控制面板所需的方法

    def get_ai_model_status(self) -> Dict[str, Any]:
        """获取AI模型状态"""
        try:
            ai_service = self._get_service('ai_prediction_service')
            if not ai_service:
                return {
                    'available': False,
                    'models': [],
                    'accuracy': 0.0,
                    'total_predictions': 0
                }

            # 获取增强模型信息
            try:
                model_info = ai_service.get_enhanced_model_info()
                performance_metrics = model_info.get('performance_metrics', {})
                
                return {
                    'available': True,
                    'models': model_info.get('available_models', []),
                    'accuracy': performance_metrics.get('prediction_accuracy', 0.0),
                    'total_predictions': performance_metrics.get('total_predictions', 0),
                    'successful_predictions': performance_metrics.get('successful_predictions', 0),
                    'failed_predictions': performance_metrics.get('failed_predictions', 0),
                    'performance_metrics': performance_metrics
                }
            except Exception as e:
                self.logger.warning(f"获取增强模型信息失败: {e}")
                # 降级到基础模型信息
                model_info = ai_service.get_model_info()
                return {
                    'available': True,
                    'degraded': True,  # 增强信息取不到,降级标注不冒充完整
                    'models': model_info.get('available_models', []),
                    'accuracy': None,
                    'total_predictions': 0
                }

        except Exception as e:
            self.logger.error(f"获取AI模型状态失败: {e}")
            return {
                'available': False,
                'models': [],
                'accuracy': 0.0,
                'total_predictions': 0
            }

    def retrain_ai_models(self) -> bool:
        """重新训练AI模型"""
        try:
            ai_service = self._get_service('ai_prediction_service')
            if not ai_service:
                self.logger.warning("AI预测服务不可用")
                return False

            # 触发模型重训练（如果服务支持）
            if hasattr(ai_service, 'trigger_ai_model_retrain'):
                ai_service.trigger_ai_model_retrain()
                return True
            elif hasattr(ai_service, 'retrain_models'):
                ai_service.retrain_models()
                return True
            else:
                self.logger.warning("AI预测服务不支持模型重训练")
                return False

        except Exception as e:
            self.logger.error(f"重训练AI模型失败: {e}")
            return False

    def execute_ai_prediction(self, prediction_type: str, context: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """执行AI预测"""
        try:
            ai_service = self._get_service('ai_prediction_service')
            if not ai_service:
                self.logger.warning("AI预测服务不可用")
                return None

            # 修复：调用预测服务（predict方法签名是predict(prediction_type, data)）
            if hasattr(ai_service, 'predict'):
                # 修复：尝试将字符串转换为PredictionType枚举（如果可能）
                try:
                    from core.services.ai_prediction_service import PredictionType
                    # 如果prediction_type是字符串，尝试转换为枚举
                    if isinstance(prediction_type, str):
                        # 尝试找到匹配的PredictionType枚举值
                        prediction_type_enum = None
                        for pt in PredictionType:
                            if pt.value == prediction_type or str(pt) == prediction_type:
                                prediction_type_enum = pt
                                break
                        
                        if prediction_type_enum:
                            prediction_type = prediction_type_enum
                        # 如果找不到匹配的枚举，使用字符串
                except Exception as e:
                    self.logger.debug(f"无法转换prediction_type为枚举: {e}，使用字符串")
                
                # 修复：predict方法的第一个参数是prediction_type，第二个是data
                result = ai_service.predict(prediction_type, context)
                return result
            else:
                self.logger.warning("AI预测服务不支持预测功能")
                return None

        except Exception as e:
            self.logger.error(f"执行AI预测失败: {e}")
            return None

    def get_current_user_id(self) -> Optional[str]:
        """获取当前用户ID"""
        try:
            # 尝试从任务管理器或用户会话获取用户ID
            task_manager = self._get_service('task_status_manager')
            if task_manager and hasattr(task_manager, 'get_current_user_id'):
                return task_manager.get_current_user_id()
            # 返回默认用户ID
            return "default_user"
        except Exception as e:
            self.logger.warning(f"获取当前用户ID失败: {e}")
            return "default_user"

    def get_user_behavior_stats(self) -> Dict[str, Any]:
        """获取用户行为统计（基于真实数据）"""
        try:
            behavior_learner = self._get_service('behavior_learner')
            if not behavior_learner:
                return {
                    'available': False,
                    'stats': {}
                }

            # 修复：从UserBehaviorLearner获取真实数据
            # 修复：使用get_current_user_id方法获取用户ID
            user_id = self.get_current_user_id()
            
            # 尝试从用户画像获取真实数据
            if hasattr(behavior_learner, 'get_user_profile'):
                try:
                    profile = behavior_learner.get_user_profile(user_id, force_refresh=False)
                    if profile:
                        # 从真实的用户画像提取统计信息
                        behavior_analysis = None
                        if hasattr(behavior_learner, 'get_user_behavior_analysis'):
                            try:
                                behavior_analysis = behavior_learner.get_user_behavior_analysis(user_id, days=30)
                            except Exception as e:
                                self.logger.warning(f"获取行为分析失败: {e}")
                        
                        # 构建统计字典
                        stats = {
                            'total_actions': getattr(profile, 'total_actions', 0),
                            'total_sessions': getattr(profile, 'total_sessions', 0),
                            'preferred_patterns': getattr(profile, 'frequent_actions', []),
                            'preferences': getattr(profile, 'preferences', {}),
                            'skill_level': getattr(profile, 'skill_level', 0.0),
                            'activity_score': getattr(profile, 'activity_score', 0.0),
                            'last_updated': getattr(profile, 'updated_at', None),
                            'last_active': getattr(profile, 'last_active', None),
                        }
                        
                        # 从行为分析中提取额外信息
                        if behavior_analysis and isinstance(behavior_analysis, dict):
                            stats['frequent_actions'] = behavior_analysis.get('action_distribution', {})
                            stats['time_patterns'] = behavior_analysis.get('time_patterns', {})
                            stats['success_rate'] = behavior_analysis.get('success_rate', 0.0)
                        
                        # 获取推荐接受率（如果有推荐数据）
                        recommendation_acceptance_rate = 0.0
                        if hasattr(behavior_learner, 'get_user_recommendations'):
                            try:
                                recommendations = behavior_learner.get_user_recommendations(user_id, limit=10)
                                if recommendations:
                                    # 计算接受率（基于推荐反馈）
                                    accepted_count = sum(1 for r in recommendations if getattr(r, 'is_accepted', False))
                                    recommendation_acceptance_rate = accepted_count / len(recommendations) if recommendations else 0.0
                            except Exception as e:
                                self.logger.warning(f"获取推荐数据失败: {e}")
                        
                        stats['recommendation_acceptance_rate'] = recommendation_acceptance_rate
                        
                        return {
                            'available': True,
                            'stats': stats
                        }
                except Exception as e:
                    self.logger.warning(f"获取用户画像失败: {e}")
            
            # 降级：如果没有get_user_profile方法，返回空数据
            return {
                'available': False,
                'stats': {}
            }

        except Exception as e:
            self.logger.error(f"获取用户行为统计失败: {e}")
            return {
                'available': False,
                'stats': {}
            }

    def set_learning_mode(self, mode: str, enabled: bool) -> bool:
        """设置学习模式"""
        try:
            behavior_learner = self._get_service('behavior_learner')
            if not behavior_learner:
                self.logger.warning("用户行为学习器不可用")
                return False

            if hasattr(behavior_learner, 'set_learning_mode'):
                behavior_learner.set_learning_mode(mode, enabled)
                return True
            else:
                self.logger.warning("用户行为学习器不支持设置学习模式")
                return False

        except Exception as e:
            self.logger.error(f"设置学习模式失败: {e}")
            return False

    def get_config_recommendations(self, base_config: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """获取配置推荐"""
        try:
            recommendation_engine = self._get_service('config_recommendation')
            if not recommendation_engine:
                self.logger.warning("配置推荐引擎不可用")
                return None

            # 将字典转换为ImportTaskConfig对象
            from core.importdata.import_config_manager import ImportTaskConfig, DataFrequency, ImportMode
            from core.ai.config_recommendation_engine import RecommendationStrategy, OptimizationObjective

            task_config = ImportTaskConfig(
                task_id=base_config.get('task_id', 'recommendation_query'),
                name=base_config.get('name', '推荐查询'),
                symbols=base_config.get('symbols', []),
                data_source=base_config.get('data_source', 'akshare'),
                asset_type=base_config.get('asset_type', 'stock_a'),
                data_type=base_config.get('data_type', 'K线数据'),
                frequency=base_config.get('frequency', DataFrequency.DAILY),
                mode=base_config.get('mode', ImportMode.MANUAL),
                batch_size=base_config.get('batch_size', 100),
                max_workers=base_config.get('max_workers', 4)
            )

            # 获取推荐
            recommendation = recommendation_engine.recommend_config(
                base_config=task_config,
                strategy=RecommendationStrategy.BALANCED,
                objective=OptimizationObjective.MAXIMIZE_SUCCESS_RATE
            )

            # 转换为字典返回
            if recommendation:
                return {
                    'recommended_config': recommendation.recommended_config,
                    'confidence_score': recommendation.confidence_score,
                    'expected_performance': recommendation.expected_performance,
                    'optimization_rationale': recommendation.optimization_rationale,
                    'risk_assessment': recommendation.risk_assessment
                }
            else:
                return None

        except Exception as e:
            self.logger.error(f"获取配置推荐失败: {e}")
            raise

    def get_current_task_config(self):
        """获取当前任务配置"""
        try:
            # 尝试从导入引擎获取当前任务配置
            import_engine = self._get_service('unified_import_engine')
            if import_engine and hasattr(import_engine, 'get_current_task_config'):
                return import_engine.get_current_task_config()

            # 尝试从任务管理器获取
            task_manager = self._get_service('task_status_manager')
            if task_manager and hasattr(task_manager, 'get_current_task_config'):
                return task_manager.get_current_task_config()

            # 返回None表示无法获取
            self.logger.warning("无法获取当前任务配置")
            return None

        except Exception as e:
            self.logger.error(f"获取当前任务配置失败: {e}")
            raise

    def apply_task_config(self, config: Dict[str, Any]) -> bool:
        """应用任务配置"""
        try:
            import_engine = self._get_service('unified_import_engine')
            if not import_engine:
                self.logger.warning("导入引擎不可用")
                return False

            # 尝试应用配置
            if hasattr(import_engine, 'apply_task_config'):
                return import_engine.apply_task_config(config)
            elif hasattr(import_engine, 'update_task_config'):
                return import_engine.update_task_config(config)
            else:
                self.logger.warning("导入引擎不支持应用任务配置")
                return False

        except Exception as e:
            self.logger.error(f"应用任务配置失败: {e}")
            return False

    def update_task_config(self, config) -> bool:
        """更新任务配置"""
        try:
            import_engine = self._get_service('unified_import_engine')
            if not import_engine:
                self.logger.warning("导入引擎不可用")
                return False

            # 尝试更新配置
            if hasattr(import_engine, 'update_task_config'):
                return import_engine.update_task_config(config)
            else:
                self.logger.warning("导入引擎不支持更新任务配置")
                return False

        except Exception as e:
            self.logger.error(f"更新任务配置失败: {e}")
            return False

    def set_ai_enabled(self, enabled: bool) -> bool:
        """设置AI功能启用状态"""
        try:
            # 这里可以控制AI服务的启用/禁用
            # 目前只是记录状态，实际实现可以根据需求调整
            if enabled:
                # 启用AI服务
                ai_service = self._get_service('ai_prediction_service')
                if ai_service:
                    self.logger.info("AI功能已启用")
                    return True
                else:
                    self.logger.warning("AI预测服务不可用")
                    return False
            else:
                # 禁用AI服务（可选：可以停止服务或只是标记状态）
                self.logger.info("AI功能已禁用")
                return True

        except Exception as e:
            self.logger.error(f"设置AI功能状态失败: {e}")
            return False

    def save_ai_settings(self, settings: dict):
        """保存AI设置"""
        try:
            # 保存到缓存
            self._cache['ai_settings'] = settings
            self._cache_expiry['ai_settings'] = datetime.now() + timedelta(hours=24)

            # 这里应该保存到配置文件或数据库
            self.logger.info(f"AI设置已保存: {settings}")

        except Exception as e:
            self.logger.error(f"保存AI设置失败: {e}")
            raise

    def get_ai_service_status(self) -> 'AIStatusUIModel':
        """获取AI服务状态"""
        try:
            from datetime import datetime

            # 获取各个AI服务状态
            ai_service = self._get_service('ai_prediction_service')
            behavior_learner = self._get_service('behavior_learner')
            recommendation_engine = self._get_service('config_recommendation')
            anomaly_detector = self._get_service('anomaly_detector')

            # 从实际服务获取真实状态值
            actual_accuracy = 0.0
            actual_learning_progress = 0.0
            actual_active_models = []
            actual_recommendations_count = 0
            actual_anomaly_count = 0
            actual_last_prediction_time = None

            if ai_service and hasattr(ai_service, 'get_model_status'):
                try:
                    model_status = ai_service.get_model_status()
                    actual_accuracy = model_status.get('accuracy', 0.0)
                    actual_active_models = model_status.get('active_models', [])
                    actual_last_prediction_time = model_status.get('last_prediction_time')
                except Exception as e:
                    self.logger.warning(f"获取AI模型状态失败: {e}")

            if behavior_learner and hasattr(behavior_learner, 'get_learning_progress'):
                try:
                    learning_data = behavior_learner.get_learning_progress()
                    actual_learning_progress = learning_data.get('progress', 0.0)
                except Exception as e:
                    self.logger.warning(f"获取学习进度失败: {e}")

            if recommendation_engine and hasattr(recommendation_engine, 'get_recommendation_count'):
                try:
                    actual_recommendations_count = recommendation_engine.get_recommendation_count()
                except Exception as e:
                    self.logger.warning(f"获取推荐计数失败: {e}")

            if anomaly_detector and hasattr(anomaly_detector, 'get_anomaly_count'):
                try:
                    actual_anomaly_count = anomaly_detector.get_anomaly_count()
                except Exception as e:
                    self.logger.warning(f"获取异常计数失败: {e}")

            # 构建状态模型
            ai_status = AIStatusUIModel(
                prediction_accuracy=actual_accuracy if ai_service else 0.0,
                active_models=actual_active_models if ai_service else [],
                learning_progress=actual_learning_progress if behavior_learner else 0.0,
                recommendations_count=actual_recommendations_count if recommendation_engine else 0,
                anomaly_alerts_count=actual_anomaly_count if anomaly_detector else 0,
                last_prediction_time=actual_last_prediction_time if ai_service else None,
                source_service='ui_adapter'
            )

            # 添加额外的状态信息
            ai_status.core_service_status = "运行中" if ai_service else "不可用"
            ai_status.prediction_service_status = "运行中" if ai_service else "不可用"
            ai_status.learning_service_status = "运行中" if behavior_learner else "不可用"
            _det_status = getattr(anomaly_detector, 'last_detection_status', None) if anomaly_detector else None
            ai_status.anomaly_detection_status = (
                "不可用" if not anomaly_detector else
                "未检测" if _det_status in (None, 'never_run') else
                "检测失败" if _det_status in ('error', 'no_data') else
                "部分未评估" if _det_status == 'partial' else "运行中")
            ai_status.recommendation_engine_status = "运行中" if recommendation_engine else "不可用"
            ai_status.prediction_model_status = "正常" if ai_service else "不可用"
            ai_status.user_behavior_learner_status = "学习中" if behavior_learner else "不可用"
            ai_status.last_update_time = datetime.now()
            ai_status.model_version = ""
            ai_status.data_quality_score = None  # 未接质量汇总不写死0冒充极差

            return ai_status

        except Exception as e:
            self.logger.error(f"获取AI服务状态失败: {e}")
            # 返回默认状态
            return AIStatusUIModel(
                prediction_accuracy=None,
                active_models=[],
                learning_progress=None,
                recommendations_count=0,
                anomaly_alerts_count=0,
                source_service='ui_adapter'
            )

    def get_prediction_results(self, context: dict) -> List[dict]:
        """获取预测结果"""
        try:
            ai_service = self._get_service('ai_prediction_service')
            if not ai_service:
                return []

            if hasattr(ai_service, 'get_predictions'):
                return ai_service.get_predictions(context)
            elif hasattr(ai_service, 'predict'):
                result = ai_service.predict(context)
                return [result] if result else []
            else:
                return []

        except Exception as e:
            self.logger.error(f"获取预测结果失败: {e}")
            return []

    def get_cache_status(self) -> dict:
        """获取缓存状态"""
        try:
            cache_coordinator = self._get_service('cache_coordinator')
            if not cache_coordinator:
                return {
                    'hit_rate': 0.0,
                    'memory_usage': '0MB',
                    'total_entries': 0,
                    'adaptive_strategy': 'N/A',
                    'performance_score': 0.0
                }

            if hasattr(cache_coordinator, 'get_cache_statistics'):
                stats = cache_coordinator.get_cache_statistics()
                return {
                    'hit_rate': stats.get('hit_rate', 0.0),
                    'memory_usage': stats.get('memory_usage', '0MB'),
                    'total_entries': stats.get('total_entries', 0),
                    'adaptive_strategy': stats.get('strategy', 'N/A'),
                    'performance_score': stats.get('performance_score', 0.0)
                }
            else:
                logger.warning("get_cache_status: cache_coordinator 不支持 get_cache_statistics，返回零值")
                return {
                    'hit_rate': 0.0,
                    'memory_usage': '0MB',
                    'total_entries': 0,
                    'adaptive_strategy': 'N/A',
                    'performance_score': 0.0
                }

        except Exception as e:
            self.logger.error(f"获取缓存状态失败: {e}")
            return {}

    def get_distributed_status(self) -> dict:
        """获取分布式状态"""
        try:
            distributed_service = self._get_service('distributed_service')
            if not distributed_service:
                return {
                    'node_count': 0,
                    'active_nodes': 0,
                    'load_distribution': {},
                    'fault_status': 'unavailable',
                    'resource_utilization': 0.0
                }

            if hasattr(distributed_service, 'get_cluster_status'):
                status = distributed_service.get_cluster_status()
                return {
                    'node_count': status.get('total_nodes'),
                    'active_nodes': status.get('active_nodes'),
                    'load_distribution': status.get('load_distribution', {}),
                    'fault_status': status.get('fault_status', 'unknown'),
                    'resource_utilization': status.get('resource_utilization'),
                }
            else:
                logger.warning("get_distributed_status: distributed_service 不支持 get_cluster_status，返回零值")
                return {
                    'node_count': 0,
                    'active_nodes': 0,
                    'load_distribution': {},
                    'fault_status': 'unavailable',
                    'resource_utilization': 0.0
                }

        except Exception as e:
            self.logger.error(f"获取分布式状态失败: {e}")
            return {}

    def get_data_quality_status(self) -> dict:
        """获取数据质量状态"""
        try:
            quality_monitor = self._get_service('quality_monitor')
            anomaly_detector = self._get_service('anomaly_detector')

            if not quality_monitor:
                return {
                    'overall_score': None, 'completeness': None, 'accuracy': None,
                    'consistency': None, 'validity': None, 'anomaly_count': None,
                    'critical_issues': None, 'assessed': False
                }

            quality_data = {}

            if hasattr(quality_monitor, 'get_quality_summary'):
                summary = quality_monitor.get_quality_summary()
                quality_data.update({
                    'overall_score': summary.get('overall_score'),
                    'completeness': summary.get('completeness'),
                    'accuracy': summary.get('accuracy'),
                    'consistency': summary.get('consistency'),
                    'validity': summary.get('validity'),
                    'assessed': summary.get('assessed', False)
                })

            if anomaly_detector and hasattr(anomaly_detector, 'get_anomaly_count'):
                quality_data.update({
                    'anomaly_count': anomaly_detector.get_anomaly_count(),
                    'critical_issues': anomaly_detector.get_critical_count() if hasattr(anomaly_detector, 'get_critical_count') else None,
                    'detection_status': getattr(anomaly_detector, 'last_detection_status', 'unknown')
                })
            else:
                logger.warning("get_data_quality_status: anomaly_detector 不可用，返回未知")
                quality_data.update({
                    'anomaly_count': None,
                    'critical_issues': None,
                    'detection_status': 'unavailable'
                })

            return quality_data

        except Exception as e:
            self.logger.error(f"获取数据质量状态失败: {e}")
            return {'detection_status': 'error', 'error': str(e),
                    'anomaly_count': None, 'critical_issues': None,
                    'overall_score': None}

    def get_task_dependencies(self, task_id: str = None) -> dict:
        """获取任务依赖关系"""
        try:
            orchestration_service = self._get_service('orchestration_service')
            if not orchestration_service:
                logger.warning("get_task_dependencies: orchestration_service 不可用，返回空数据")
                return {}

            if hasattr(orchestration_service, 'get_task_dependencies'):
                return orchestration_service.get_task_dependencies(task_id)
            else:
                return {}

        except Exception as e:
            self.logger.error(f"获取任务依赖关系失败: {e}")
            return {}

    def update_task_dependencies(self, dependencies: dict):
        """更新任务依赖关系"""
        try:
            orchestration_service = self._get_service('orchestration_service')
            if not orchestration_service:
                self.logger.warning("编排服务不可用")
                return

            if hasattr(orchestration_service, 'update_dependencies'):
                orchestration_service.update_dependencies(dependencies)
                self.logger.info("任务依赖关系更新成功")
            else:
                self.logger.warning("编排服务不支持依赖关系更新")

        except Exception as e:
            self.logger.error(f"更新任务依赖关系失败: {e}")
            raise

    def get_scheduling_config(self) -> dict:
        """获取调度配置"""
        try:
            orchestration_service = self._get_service('orchestration_service')
            if not orchestration_service:
                return {
                    'max_concurrent_tasks': 0,
                    'priority_weights': {},
                    'auto_retry': False,
                    'retry_limit': 0,
                    'timeout_minutes': 0
                }

            if hasattr(orchestration_service, 'get_scheduling_config'):
                return orchestration_service.get_scheduling_config()
            else:
                logger.warning("get_scheduling_config: orchestration_service 不支持 get_scheduling_config，返回零值")
                return {
                    'max_concurrent_tasks': 0,
                    'priority_weights': {},
                    'auto_retry': False,
                    'retry_limit': 0,
                    'timeout_minutes': 0
                }

        except Exception as e:
            self.logger.error(f"获取调度配置失败: {e}")
            return {}

    def update_scheduling_config(self, config: dict):
        """更新调度配置"""
        try:
            orchestration_service = self._get_service('orchestration_service')
            if not orchestration_service:
                self.logger.warning("编排服务不可用")
                return

            if hasattr(orchestration_service, 'update_scheduling_config'):
                orchestration_service.update_scheduling_config(config)
                self.logger.info("调度配置更新成功")
            else:
                self.logger.warning("编排服务不支持调度配置更新")

        except Exception as e:
            self.logger.error(f"更新调度配置失败: {e}")
            raise


# 全局适配器实例
_adapter_instance: Optional[UIBusinessLogicAdapter] = None


def get_ui_adapter() -> UIBusinessLogicAdapter:
    """获取UI适配器实例（单例模式）"""
    global _adapter_instance

    if _adapter_instance is None:
        _adapter_instance = UIBusinessLogicAdapter()

    return _adapter_instance


def initialize_ui_adapter() -> UIBusinessLogicAdapter:
    """初始化UI适配器"""
    adapter = get_ui_adapter()
    if not adapter.is_initialized():
        adapter._initialize_services()
    return adapter
