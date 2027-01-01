"""
统一数据服务 - 架构精简重构版本

统一所有数据管理器功能，提供单一的数据访问接口。
整合UnifiedDataManager、UniPluginDataManager等核心数据管理器。
完全重构以符合15个核心服务的架构精简目标。
"""

import asyncio
import threading
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any, Union, Callable, Set, Tuple, Type
from dataclasses import dataclass, field
from enum import Enum
from concurrent.futures import ThreadPoolExecutor, Future, as_completed
import pandas as pd
import numpy as np
import sqlite3
import os
import traceback
from collections import defaultdict

from loguru import logger

from .base_service import BaseService
from ..events import EventBus, DataUpdateEvent, get_event_bus
from ..containers import ServiceContainer, get_service_container
from ..plugin_types import AssetType, DataType, PluginType
from ..data_source_extensions import IDataSourcePlugin, PluginInfo, HealthCheckResult
from ..tet_data_pipeline import TETDataPipeline, StandardQuery, StandardData
from ..data_source_router import DataSourceRouter, RoutingStrategy
from ..plugin_manager import PluginManager
from ..plugin_center import PluginCenter
from ..tet_router_engine import TETRouterEngine
from ..data_quality_risk_manager import DataQualityRiskManager
from .metrics_base import add_dict_interface
from core.cache_freshness import is_fresh_dt


class DataAccessMode(Enum):
    """数据访问模式"""
    REAL_TIME = "real_time"
    CACHED = "cached"
    HYBRID = "hybrid"
    FALLBACK = "fallback"


class DataServiceStatus(Enum):
    """数据服务状态"""
    INITIALIZING = "initializing"
    READY = "ready"
    DEGRADED = "degraded"
    OFFLINE = "offline"
    MAINTENANCE = "maintenance"


class DataQualityLevel(Enum):
    """数据质量等级"""
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    UNKNOWN = "unknown"


@dataclass
class DataRequest:
    """统一数据请求"""
    request_id: str
    asset_type: AssetType
    data_type: DataType
    symbol: str
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None
    frequency: str = "1d"
    parameters: Dict[str, Any] = field(default_factory=dict)
    access_mode: DataAccessMode = DataAccessMode.HYBRID
    priority: int = 1
    timeout: Optional[float] = None
    callback: Optional[Callable] = None
    created_at: datetime = field(default_factory=datetime.now)

    def __post_init__(self):
        """后处理初始化"""
        if not self.end_date:
            self.end_date = datetime.now()
        if not self.start_date:
            self.start_date = self.end_date - timedelta(days=365)


@dataclass
class DataResponse:
    """统一数据响应"""
    request_id: str
    data: Optional[Any] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    quality: DataQualityLevel = DataQualityLevel.UNKNOWN
    source: Optional[str] = None
    cached: bool = False
    timestamp: datetime = field(default_factory=datetime.now)
    error: Optional[str] = None
    processing_time: float = 0.0


@add_dict_interface
@dataclass
class DataMetrics:
    """数据服务指标"""
    # 基础指标字段（与BaseService一致）
    initialization_count: int = 0
    error_count: int = 0
    last_error: Optional[str] = None
    operation_count: int = 0

    # 数据服务特定字段
    total_requests: int = 0
    successful_requests: int = 0
    failed_requests: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    avg_response_time: float = 0.0
    data_sources_active: int = 0
    data_sources_total: int = 0
    last_update: datetime = field(default_factory=datetime.now)


class DataService(BaseService):
    """
    统一数据服务 - 架构精简重构版本

    整合所有数据管理器功能：
    - UnifiedDataManager: 统一数据管理
    - UniPluginDataManager: 插件数据管理
    - 其他各类数据管理器

    提供统一的数据访问接口，支持：
    1. 多数据源管理和路由
    2. 智能缓存策略
    3. 实时和历史数据获取
    4. 数据质量管理
    5. 插件数据集成
    6. 异步和并发处理
    7. 性能监控和优化
    """

    def __init__(self, service_container: Optional[ServiceContainer] = None):
        """
        初始化数据服务

        Args:
            service_container: 服务容器
        """
        super().__init__()
        self.service_name = "DataService"

        # 依赖注入
        self._service_container = service_container or get_service_container()

        # 核心组件
        self._data_pipeline: Optional[TETDataPipeline] = None
        self._data_router: Optional[DataSourceRouter] = None
        self._plugin_manager: Optional[PluginManager] = None
        self._plugin_center: Optional[PluginCenter] = None
        self._tet_engine: Optional[TETRouterEngine] = None
        self._quality_manager: Optional[DataQualityRiskManager] = None

        # 状态管理
        self._status = DataServiceStatus.INITIALIZING
        self._metrics = DataMetrics()

        # 数据源管理
        self._data_sources: Dict[str, IDataSourcePlugin] = {}
        self._source_health: Dict[str, bool] = {}
        self._source_capabilities: Dict[str, Set[DataType]] = {}

        # 缓存系统 - 强制使用统一缓存服务
        self._cache: Dict[str, Any] = {}
        self._cache_lock = threading.Lock()
        self._cache_metadata: Dict[str, Dict[str, Any]] = {}
        self._cache_ttl_config: Dict[DataType, timedelta] = {
            DataType.REAL_TIME_QUOTE: timedelta(minutes=1),
            DataType.HISTORICAL_KLINE: timedelta(minutes=5),
            DataType.FUNDAMENTAL: timedelta(hours=6),
            DataType.NEWS: timedelta(minutes=15),
            DataType.SENTIMENT_DATA: timedelta(minutes=30),
            DataType.FUND_FLOW: timedelta(minutes=5),
            DataType.TECHNICAL_INDICATORS: timedelta(minutes=10)
        }
        self._unified_cache = None
        self._cache_namespace = 'data_service'
        self._init_unified_cache()

        # 请求管理
        self._pending_requests: Dict[str, DataRequest] = {}
        self._active_requests: Dict[str, DataRequest] = {}
        self._completed_requests: Dict[str, DataResponse] = {}
        self._request_futures: Dict[str, Future] = {}
        self._request_lock = threading.RLock()

        # 线程池管理（v2.4性能优化：增加工作线程）
        self._data_executor = ThreadPoolExecutor(
            max_workers=40,  # 从20增加到40
            thread_name_prefix="DataService-Worker"
        )
        self._cache_executor = ThreadPoolExecutor(
            max_workers=10,  # 从5增加到10
            thread_name_prefix="DataService-Cache"
        )

        # 订阅者管理
        self._data_subscribers: Dict[str, List[Callable]] = defaultdict(list)
        self._real_time_subscriptions: Set[str] = set()

        # 配置参数
        self._config = {
            "max_concurrent_requests": 50,
            "cache_cleanup_interval": 300,  # 5分钟
            "health_check_interval": 60,    # 1分钟
            "request_timeout": 30.0,        # 30秒
            "enable_cache": True,
            "enable_async_processing": True,
            "enable_data_quality_check": True
        }

        # 监控和统计
        self._start_time = datetime.now()
        self._last_health_check = datetime.now()
        self._performance_samples: List[float] = []

        logger.info("DataService initialized for architecture simplification")

    def _init_unified_cache(self) -> None:
        """初始化统一缓存服务（强制）"""
        from core.services.cache_service import CacheService
        
        if self._service_container and self._service_container.is_registered(CacheService):
            self._unified_cache = self._service_container.resolve(CacheService)
            logger.debug(f"DataService 已连接到统一缓存服务，命名空间: {self._cache_namespace}")
        else:
            self._unified_cache = None
            logger.debug(f"{self.__class__.__name__} 统一缓存服务未注册，缓存功能降级为空操作")

    def _do_initialize(self) -> None:
        """执行具体的初始化逻辑"""
        try:
            logger.info("Initializing DataService core components...")

            # 1. 初始化数据路由器
            self._initialize_data_router()

            # 2. 初始化TET数据管道
            self._initialize_data_pipeline()

            # 3. 初始化插件系统
            self._initialize_plugin_system()

            # 4. 初始化TET路由引擎
            self._initialize_tet_engine()

            # 5. 初始化质量管理器
            self._initialize_quality_manager()

            # 6. 发现和注册数据源
            self._discover_data_sources()

            # 7. 启动后台任务
            self._start_background_tasks()

            # 8. 验证系统健康状态(DEGRADED 不被无条件 READY 覆盖)
            self._validate_system_health()
            if self._status != DataServiceStatus.DEGRADED:
                self._status = DataServiceStatus.READY

            logger.info("DataService initialized successfully with full data management capabilities")

        except Exception as e:
            self._status = DataServiceStatus.OFFLINE
            logger.error(f"❌ Failed to initialize DataService: {e}")
            logger.error(traceback.format_exc())
            raise

    def _initialize_data_router(self) -> None:
        """初始化数据源路由器"""
        try:
            if self._service_container.is_registered(DataSourceRouter):
                self._data_router = self._service_container.resolve(DataSourceRouter)
                logger.info("✓ Using existing DataSourceRouter from container")
            else:
                self._data_router = DataSourceRouter()
                logger.info("✓ Created new DataSourceRouter")

        except Exception as e:
            logger.error(f"Failed to initialize data router: {e}")
            raise

    def _initialize_data_pipeline(self) -> None:
        """初始化TET数据管道"""
        try:
            if not self._data_router:
                raise ValueError("DataSourceRouter must be initialized first")

            self._data_pipeline = TETDataPipeline(self._data_router)
            logger.info("✓ TET Data Pipeline initialized")

        except Exception as e:
            logger.error(f"Failed to initialize data pipeline: {e}")
            raise

    def _initialize_plugin_system(self) -> None:
        """初始化插件系统"""
        try:
            # 获取或创建插件管理器
            if self._service_container.is_registered(PluginManager):
                self._plugin_manager = self._service_container.resolve(PluginManager)
                logger.info("✓ Using existing PluginManager from container")
            else:
                self._plugin_manager = PluginManager()
                logger.info("✓ Created new PluginManager")

            # 创建插件中心
            self._plugin_center = PluginCenter(self._plugin_manager)
            logger.info("✓ Plugin Center initialized")

        except Exception as e:
            logger.error(f"Failed to initialize plugin system: {e}")
            raise

    def _initialize_tet_engine(self) -> None:
        """初始化TET路由引擎"""
        try:
            if not self._data_router or not self._data_pipeline:
                raise ValueError("DataSourceRouter and TETDataPipeline must be initialized first")

            self._tet_engine = TETRouterEngine(self._data_router, self._data_pipeline)
            logger.info("✓ TET Router Engine initialized")

        except Exception as e:
            logger.error(f"Failed to initialize TET engine: {e}")
            raise

    def _initialize_quality_manager(self) -> None:
        try:
            from core.containers import get_service_container
            self._quality_manager = get_service_container().resolve(DataQualityRiskManager)
            logger.info("✓ Data Quality Risk Manager initialized (from container)")
        except Exception:
            try:
                self._quality_manager = DataQualityRiskManager()
                logger.info("✓ Data Quality Risk Manager initialized (fallback)")
            except Exception as e:
                logger.error(f"Failed to initialize quality manager: {e}")
                raise

    def _discover_data_sources(self) -> None:
        """发现和注册数据源"""
        try:
            if not self._plugin_center:
                logger.warning("Plugin center not available, skipping data source discovery")
                return

            # 发现并注册插件
            discovered_plugins = self._plugin_center.discover_and_register_plugins()

            # 遍历已注册的插件并添加到数据源
            for plugin_name, plugin_info in discovered_plugins.items():
                try:
                    # 获取插件实例
                    plugin = self._plugin_manager.get_plugin(plugin_name)
                    if plugin and hasattr(plugin, 'get_supported_data_types'):
                        # 注册到数据源管理
                        self._data_sources[plugin_name] = plugin
                        self._source_capabilities[plugin_name] = set(plugin.get_supported_data_types())
                        self._source_health[plugin_name] = None  # 注册未探活=未知

                        logger.info(f"✓ Registered data source: {plugin_name}")

                except Exception as e:
                    logger.warning(f"Failed to register data source {plugin_name}: {e}")

            self._metrics.data_sources_total = len(self._data_sources)
            self._metrics.data_sources_active = len([s for s in self._source_health.values() if s])

            logger.info(f"✓ Data source discovery completed: {len(self._data_sources)} sources found")

        except Exception as e:
            logger.error(f"Failed to discover data sources: {e}")

    def _start_background_tasks(self) -> None:
        """启动后台任务"""
        if getattr(self,'_bg_started',False):
            return
        try:
            if getattr(self._data_executor,'_shutdown',False):
                self._data_executor = ThreadPoolExecutor(max_workers=40, thread_name_prefix='DataService-Worker')
            if getattr(self._cache_executor,'_shutdown',False):
                self._cache_executor = ThreadPoolExecutor(max_workers=10, thread_name_prefix='DataService-Cache')
            self._bg_started=True
            # 启动缓存清理任务
            self._data_executor.submit(self._cache_cleanup_loop)

            # 启动健康检查任务
            self._data_executor.submit(self._health_check_loop)

            # 启动性能监控任务
            self._data_executor.submit(self._performance_monitoring_loop)

            logger.info("✓ Background tasks started")

        except Exception as e:
            self._bg_started=False; logger.error(f"Failed to start background tasks: {e}"); raise

    def _validate_system_health(self) -> None:
        """验证系统健康状态"""
        try:
            # 检查核心组件
            components = {
                "DataRouter": self._data_router,
                "DataPipeline": self._data_pipeline,
                "PluginManager": self._plugin_manager,
                "PluginCenter": self._plugin_center,
                "TETEngine": self._tet_engine,
                "QualityManager": self._quality_manager
            }

            healthy_components = 0
            for name, component in components.items():
                # 非 None 只证明对象存在,不证明可用;须有真实探针才报 Healthy
                _probe = getattr(component, 'health_check', None) if component is not None else None
                if component is not None and callable(_probe):
                    try:
                        _ok = _probe()
                        _ok = self._probe_healthy(_ok)
                    except Exception:
                        _ok = False
                    if _ok:
                        healthy_components += 1
                        logger.info(f"✓ {name}: Healthy (probe)")
                    else:
                        logger.warning(f"⚠ {name}: probe failed/degraded")
                elif component is not None:
                    logger.info(f"◐ {name}: present, health unverified (no probe)")
                else:
                    logger.warning(f"⚠ {name}: Not available")

            _present = sum(1 for c in components.values() if c is not None)
            if _present < 4:  # 至少需要4个核心组件存在(健康另计,不冒充)
                self._status = DataServiceStatus.DEGRADED
                logger.warning(f"System running in degraded mode: {healthy_components}/{len(components)} components healthy")
            else:
                logger.info(f"System components present: {_present}/{len(components)}, probe-healthy: {healthy_components}")

        except Exception as e:
            logger.error(f"System health validation failed: {e}")
            self._status = DataServiceStatus.DEGRADED

    def _cache_cleanup_loop(self) -> None:
        """缓存清理循环"""
        while not self._shutdown_event.is_set():
            try:
                self._cleanup_expired_cache()
                self._shutdown_event.wait(self._config["cache_cleanup_interval"])
            except Exception as e:
                logger.error(f"Error in cache cleanup loop: {e}")
                self._shutdown_event.wait(60)  # 出错时等待1分钟

    def _health_check_loop(self) -> None:
        """健康检查循环"""
        while not self._shutdown_event.is_set():
            try:
                self._perform_health_checks()
                self._shutdown_event.wait(self._config["health_check_interval"])
            except Exception as e:
                logger.error(f"Error in health check loop: {e}")
                self._shutdown_event.wait(60)

    def _performance_monitoring_loop(self) -> None:
        """性能监控循环"""
        while not self._shutdown_event.is_set():
            try:
                self._collect_performance_metrics()
                self._shutdown_event.wait(30)  # 每30秒收集一次
            except Exception as e:
                logger.error(f"Error in performance monitoring loop: {e}")
                self._shutdown_event.wait(60)

    @staticmethod
    def _probe_healthy(probe_result) -> bool:
        """健康探针 strict 判定:"false"/{"is_healthy":"false"}/degraded 不假健康。"""
        from core.bool_parsing import strict_bool as _sb
        if isinstance(probe_result, dict):
            if _sb(probe_result.get('degraded')):
                return False
            for _k in ('is_healthy', 'healthy', 'ok', 'success'):
                if _k in probe_result:
                    return _sb(probe_result.get(_k))
            if 'status' in probe_result:
                return str(probe_result.get('status') or '').strip().lower() in (
                    'ok', 'success', 'healthy', 'ready', 'running', 'active')
            return False
        if _sb(getattr(probe_result, 'degraded', None)):
            return False
        for _a in ('is_healthy', 'healthy', 'ok', 'success'):
            if hasattr(probe_result, _a):
                return _sb(getattr(probe_result, _a))
        if hasattr(probe_result, 'status'):
            _st = getattr(probe_result, 'status')
            _st = getattr(_st, 'value', _st)
            return str(_st or '').strip().lower() in (
                'ok', 'success', 'healthy', 'ready', 'running', 'active')
        return _sb(probe_result)

    @staticmethod
    def _identity_matches(data, expected_symbol, *extra_sources) -> bool:
        """结果身份与请求互核:任一身份来源(symbol/code/stock_code/ts_code,
        含 DataFrame 身份列/attrs/metadata/结果对象属性)与请求不一致即拒绝。
        无身份信息时不误杀(由上层其它门把关)。"""
        from core.symbol_identity import symbols_match, validate_identity_columns
        expected = str(expected_symbol or '').strip()
        candidates = []
        def _collect(src):
            if src is None:
                return
            if isinstance(src, dict):
                for _k in ('symbol', 'code', 'stock_code', 'ts_code'):
                    if src.get(_k) not in (None, ''):
                        candidates.append(src.get(_k))
            else:
                for _k in ('symbol', 'code', 'stock_code', 'ts_code'):
                    _v = getattr(src, _k, None)
                    if _v not in (None, ''):
                        candidates.append(_v)
        for _src in extra_sources:
            _collect(_src)
        _collect(getattr(data, 'attrs', None) if data is not None else None)
        if isinstance(data, dict):
            _collect(data)
        elif isinstance(data, (list, tuple)):
            for _row in data:
                if isinstance(_row, dict):
                    _collect(_row)
        if expected:
            for _cand in candidates:
                if not symbols_match(_cand, expected):
                    return False
        elif len(candidates) > 1:
            for _cand in candidates[1:]:
                if not symbols_match(_cand, candidates[0]):
                    return False
        if data is not None and hasattr(data, 'columns'):
            try:
                validate_identity_columns(data, expected=expected or None)
            except Exception:
                return False
        return True

    def _is_disposed(self) -> bool:
        return bool(getattr(self, '_disposed', False)) or (
            getattr(self, '_shutdown_event', None) is not None
            and self._shutdown_event.is_set())

    def get_data(self, request: DataRequest) -> DataResponse:
        """
        获取数据 - 主要接口方法

        Args:
            request: 数据请求

        Returns:
            数据响应
        """
        start_time = time.time()
        if self._is_disposed():
            return DataResponse(request_id=request.request_id,
                                error='service_disposed',
                                processing_time=0.0)
        try:
            with self._request_lock:
                self._metrics.total_requests += 1
                self._pending_requests[request.request_id] = request

            # 检查缓存
            if __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(self._config.get("enable_cache")) and request.access_mode in [DataAccessMode.CACHED, DataAccessMode.HYBRID]:
                cached_response = self._get_from_cache(request)
                if cached_response:
                    self._metrics.cache_hits += 1
                    self._metrics.successful_requests += 1
                    cached_response.processing_time = time.time() - start_time
                    with self._request_lock:
                        self._pending_requests.pop(request.request_id, None)
                        import copy as _cp2
                        _s=_cp2.copy(cached_response); _s.data=None
                        self._completed_requests[request.request_id]=_s
                        while len(self._completed_requests)>1000:
                            self._completed_requests.pop(next(iter(self._completed_requests)))
                    return cached_response
                else:
                    self._metrics.cache_misses += 1

            # 从数据源获取
            response = self._fetch_from_sources(request)

            # 更新缓存(迭代71: 空/错误/降级结果不入缓存防毒化)
            _d = response.data if response else None
            from core.bool_parsing import strict_bool as _sb_cache
            _cacheable = (response and response.error is None and _d is not None
                          and not (hasattr(_d, 'empty') and _d.empty)
                          and not (isinstance(_d, (list, dict, tuple, set)) and len(_d) == 0)
                          and not _sb_cache((response.metadata or {}).get('degraded'))
                          and not _sb_cache((response.metadata or {}).get('stale'))
                          and self._identity_matches(_d, request.symbol, response.metadata))
            if _cacheable and _sb_cache(self._config.get("enable_cache")):
                self._update_cache(request, response)

            # 更新统计
            if response and response.error is None:
                self._metrics.successful_requests += 1
            else:
                self._metrics.failed_requests += 1

            # 记录性能
            processing_time = time.time() - start_time
            response.processing_time = processing_time
            self._performance_samples.append(processing_time)

            # 更新平均响应时间
            if len(self._performance_samples) > 100:
                self._performance_samples = self._performance_samples[-100:]
            self._metrics.avg_response_time = np.mean(self._performance_samples)

            # 移动到已完成请求
            with self._request_lock:
                if request.request_id in self._pending_requests:
                    del self._pending_requests[request.request_id]
                import copy as _cp
                _summary = _cp.copy(response); _summary.data = None
                self._completed_requests[request.request_id] = _summary
                while len(self._completed_requests) > 1000:
                    self._completed_requests.pop(next(iter(self._completed_requests)))

            return response

        except Exception as e:
            self._metrics.failed_requests += 1
            error_response = DataResponse(
                request_id=request.request_id,
                error=str(e),
                processing_time=time.time() - start_time
            )

            with self._request_lock:
                if request.request_id in self._pending_requests:
                    del self._pending_requests[request.request_id]
                self._completed_requests[request.request_id] = error_response
                while len(self._completed_requests) > 1000:
                    self._completed_requests.pop(next(iter(self._completed_requests)))

            logger.error(f"Failed to get data for request {request.request_id}: {e}")
            return error_response

    def _get_from_cache(self, request: DataRequest) -> Optional[DataResponse]:
        """从缓存获取数据 - 使用统一缓存服务"""
        try:
            cache_key = self._generate_cache_key(request)
            ttl = self._cache_ttl_config.get(request.data_type, timedelta(minutes=5))

            if self._unified_cache is None:
                raise RuntimeError("统一缓存服务未初始化")

            cached_entry = self._unified_cache.get(cache_key, namespace=self._cache_namespace)
            if cached_entry is not None:
                data, timestamp, quality = cached_entry
                if not self._identity_matches(data, request.symbol):
                    logger.warning(f"缓存身份与请求不一致拒绝错票: {request.symbol}")
                    return None
                if is_fresh_dt(timestamp, ttl):
                    return DataResponse(
                        request_id=request.request_id,
                        data=data,
                        quality=quality,
                        cached=True,
                        timestamp=timestamp,
                        metadata=__import__('copy').deepcopy(self._cache_metadata.get(cache_key, {}).get('meta', {}) if isinstance(self._cache_metadata.get(cache_key), dict) and 'meta' in self._cache_metadata.get(cache_key, {}) else {})
                    )

            return None

        except Exception as e:
            logger.error(f"Error accessing cache for request {request.request_id}: {e}")
            return None

    def _fetch_from_sources(self, request: DataRequest) -> DataResponse:
        """从数据源获取数据"""
        try:
            # 根据数据类型选择合适的数据源
            suitable_sources = self._find_suitable_sources(request)

            if not suitable_sources:
                return DataResponse(
                    request_id=request.request_id,
                    error=f"No suitable data sources found for {request.data_type}"
                )

            # 尝试从首选数据源获取
            for source_name in suitable_sources:
                try:
                    source = self._data_sources[source_name]

                    # 使用TET引擎进行查询
                    if self._data_pipeline is not None:
                        # StandardQuery无frequency/parameters字段(恒TypeError被吞全源失败);
                        # 真传provider路由到该源,关TET内fallback防重复执行与健康误标
                        query = StandardQuery(
                            asset_type=request.asset_type,
                            data_type=request.data_type,
                            symbol=request.symbol,
                            start_date=request.start_date,
                            end_date=request.end_date,
                            period=request.frequency,
                            provider=source_name,
                            extra_params=dict(request.parameters or {}),
                            fallback_enabled=False
                        )

                        # TETRouterEngine 只做插件选择、无 execute_query;
                        # 真查询走 TETDataPipeline.process(此前恒 AttributeError
                        # 被吞并误标每个数据源不健康)
                        if self._data_pipeline is None:
                            raise RuntimeError('TETDataPipeline unavailable')
                        result = self._data_pipeline.process(query)
                        # 迭代71: 必须查success/error_message/空帧/attrs标记,
                        # 失败空结果不得包装成功入缓存毒化
                        _err = getattr(result, 'error_message', None) if result else 'no result'
                        _attrs = getattr(getattr(result, 'data', None), 'attrs', {}) or {}
                        _empty = result is None or result.data is None or (
                            hasattr(result.data, 'empty') and result.data.empty)
                        from core.bool_parsing import receipt_ok as _receipt_ok, strict_bool as _sb_res
                        _identity_ok = bool(result) and not _empty and self._identity_matches(
                            result.data, request.symbol,
                            getattr(result, 'metadata', None), result,
                            getattr(result, 'query', None))
                        if result and _receipt_ok(result) and not _err \
                                and not _attrs.get('error') and not _empty and _identity_ok:
                            quality = self._assess_data_quality(result.data, request)
                            _meta = dict(result.metadata or {})
                            if _sb_res(_attrs.get('partial')) or _sb_res(_attrs.get('degraded')):
                                _meta['degraded'] = True
                                _meta['partial'] = _sb_res(_attrs.get('partial'))
                            if _sb_res(_attrs.get('stale')):
                                _meta['stale'] = True
                                _meta['as_of'] = _attrs.get('as_of')
                            return DataResponse(
                                request_id=request.request_id,
                                data=result.data,
                                metadata=_meta,
                                quality=quality,
                                source=(_meta.get('source') or _attrs.get('source') or source_name),
                                timestamp=datetime.now()
                            )
                        logger.warning(
                            f"TET源 {source_name} 无可用数据 success="
                            f"{getattr(result, 'success', None)} empty={_empty} err={_err or _attrs.get('error')}")
                        self._source_health[source_name] = False
                        continue

                except Exception as e:
                    logger.warning(f"Failed to fetch from source {source_name}: {e}")
                    # 标记数据源不健康
                    self._source_health[source_name] = False
                    continue

            # 所有数据源都失败
            return DataResponse(
                request_id=request.request_id,
                error="All data sources failed to provide data"
            )

        except Exception as e:
            logger.error(f"Error fetching from sources: {e}")
            return DataResponse(
                request_id=request.request_id,
                error=str(e)
            )

    def _find_suitable_sources(self, request: DataRequest) -> List[str]:
        """查找合适的数据源"""
        suitable_sources = []

        for source_name, capabilities in self._source_capabilities.items():
            # 检查数据源是否支持请求的数据类型
            if request.data_type in capabilities:
                # 检查数据源健康状态
                if self._source_health.get(source_name) is not False:  # 未知可作候选,明确不健康才排除
                    suitable_sources.append(source_name)

        # 按优先级排序（这里可以加入更复杂的优先级逻辑）
        suitable_sources.sort()

        return suitable_sources

    def _assess_data_quality(self, data: Any, request: DataRequest) -> DataQualityLevel:
        """评估数据质量:单元格空值率(分母=行×列)+关键价格列有限正价比例。

        全NaN/垃圾帧不得 MEDIUM、非空不得恒 HIGH;无可评估价格列
        且空值率不高时诚实 UNKNOWN,不冒充已评估。
        """
        try:
            if data is None:
                return DataQualityLevel.UNKNOWN
            if not isinstance(data, pd.DataFrame):
                return DataQualityLevel.UNKNOWN  # 无列可评估,不冒充MEDIUM
            _rows, _cols = data.shape
            if _rows == 0 or _cols == 0:
                return DataQualityLevel.LOW
            import math as _math
            _bad_cells = 0
            _key_cols = {}  # 规范名 -> 列位置(防重名列)
            for _i, _c in enumerate(data.columns):
                _s = data.iloc[:, _i]
                _bad_cells += int(_s.isnull().sum())
                _bad_cells += int(_s.map(
                    lambda v: (isinstance(v, str) and not v.strip())
                    or (isinstance(v, float) and not _math.isfinite(v))).sum())
                _k = str(_c).strip().lower()
                if _k in ('open', 'high', 'low', 'close', 'price', 'last_price') \
                        and _k not in _key_cols:
                    _key_cols[_k] = _i
            _bad_rate = _bad_cells / (_rows * _cols)
            if not _key_cols:
                return (DataQualityLevel.LOW if _bad_rate > 0.3
                        else DataQualityLevel.UNKNOWN)
            # 关键列逐行:全部有限正价(且OHLC齐时高低关系成立)才算好行
            import numpy as _np
            _good = _np.ones(_rows, dtype=bool)
            _vals = {}
            for _k, _i in _key_cols.items():
                _s = data.iloc[:, _i]
                _num = pd.to_numeric(_s, errors='coerce').to_numpy(dtype=float)
                _vals[_k] = _num
                _is_bool = _s.map(lambda v: isinstance(v, (bool, _np.bool_))).to_numpy(dtype=bool)
                _good &= _np.isfinite(_num) & (_num > 0) & ~_is_bool
            if all(_k in _vals for _k in ('open', 'high', 'low', 'close')):
                _good &= (_vals['high'] >= _vals['low']) \
                    & (_vals['close'] <= _vals['high']) & (_vals['close'] >= _vals['low']) \
                    & (_vals['open'] <= _vals['high']) & (_vals['open'] >= _vals['low'])
            _good_rate = float(_good.sum()) / _rows
            if _bad_rate <= 0.05 and _good_rate >= 0.95:
                return DataQualityLevel.HIGH
            if _bad_rate <= 0.3 and _good_rate >= 0.7:
                return DataQualityLevel.MEDIUM
            return DataQualityLevel.LOW
        except Exception as e:
            logger.error(f"Error assessing data quality: {e}")
            return DataQualityLevel.UNKNOWN

    def _update_cache(self, request: DataRequest, response: DataResponse) -> None:
        """更新缓存 - 使用统一缓存服务"""
        if self._is_disposed():
            return
        if response is None or not self._identity_matches(
                response.data, request.symbol, response.metadata):
            logger.warning(f"结果身份与请求不一致拒绝入缓存错票: {request.symbol}")
            return
        try:
            cache_key = self._generate_cache_key(request)
            cache_entry = (response.data, response.timestamp, response.quality)
            ttl = self._cache_ttl_config.get(request.data_type, timedelta(minutes=5))

            if self._unified_cache is None:
                return

            if not __import__('core.bool_parsing', fromlist=['receipt_ok']).receipt_ok(self._unified_cache.set(cache_key, cache_entry, ttl=ttl, namespace=self._cache_namespace)):
                logger.error(f"缓存写入失败,不登记: {cache_key}")
                return
            self._cache_metadata[cache_key] = {'meta': __import__('copy').deepcopy(response.metadata or {}), 'ts': datetime.now()}

        except Exception as e:
            logger.error(f"Error updating cache: {e}")

    def _generate_cache_key(self, request: DataRequest) -> str:
        """生成缓存键"""
        key_parts = [
            str(request.asset_type.value if hasattr(request.asset_type, 'value') else request.asset_type),
            str(request.data_type.value if hasattr(request.data_type, 'value') else request.data_type),
            request.symbol,
            request.frequency,
            request.start_date.isoformat() if request.start_date else "",
            request.end_date.isoformat() if request.end_date else ""
        ]

        if request.parameters:
            import hashlib as _hl, json as _json
            def _typed(v):
                if isinstance(v,dict):
                    return {f"{type(k).__name__}:{k}":_typed(x) for k,x in v.items()}
                if isinstance(v,(list,tuple)): return [_typed(x) for x in v]
                return [type(v).__name__, v if isinstance(v,(str,int,float,bool)) or v is None else str(v)]
            key_parts.append(_hl.sha256(_json.dumps(_typed(request.parameters), sort_keys=True).encode()).hexdigest())
        return "|".join(f"{len(str(x))}:{x}" for x in key_parts)

    def _cleanup_expired_cache(self) -> None:
        """清理过期缓存 - 统一缓存服务自动管理TTL，此方法保留用于清理元数据"""
        try:
            expired_keys = [k for k in self._cache_metadata.keys() 
                          if self._unified_cache.get(k, namespace=self._cache_namespace) is None]
            
            for key in expired_keys:
                del self._cache_metadata[key]

            if expired_keys:
                logger.debug(f"Cleaned up {len(expired_keys)} expired cache metadata entries")

        except Exception as e:
            logger.error(f"Error in cache cleanup: {e}")

    def _perform_health_checks(self) -> None:
        """执行健康检查"""
        try:
            self._last_health_check = datetime.now()

            # 检查数据源健康状态
            active_sources = 0
            for source_name, source in self._data_sources.items():
                try:
                    if hasattr(source, 'health_check'):
                        health_result = source.health_check()
                        is_healthy = self._probe_healthy(health_result)
                    else:
                        is_healthy = False  # 无探针=未验证,不假设健康

                    self._source_health[source_name] = is_healthy
                    if is_healthy:
                        active_sources += 1

                except Exception as e:
                    logger.warning(f"Health check failed for source {source_name}: {e}")
                    self._source_health[source_name] = False

            self._metrics.data_sources_active = active_sources

            # 任一源不健康即降级,不以过半冒充全健康
            if not self._data_sources or active_sources == 0:
                self._status = DataServiceStatus.OFFLINE
            elif active_sources < len(self._data_sources):
                self._status = DataServiceStatus.DEGRADED
            else:
                self._status = DataServiceStatus.READY

        except Exception as e:
            logger.error(f"Error in health checks: {e}")

    def _collect_performance_metrics(self) -> None:
        """收集性能指标"""
        try:
            self._metrics.last_update = datetime.now()

            # 清理旧的性能样本
            if len(self._performance_samples) > 1000:
                self._performance_samples = self._performance_samples[-500:]

        except Exception as e:
            logger.error(f"Error collecting performance metrics: {e}")

    def _do_health_check(self) -> Dict[str, Any]:
        """执行健康检查(现场探针,不回缓存状态冒充新鲜)。"""
        try:
            self._perform_health_checks()
            return {
                "status": self._status.value,
                "data_sources_active": self._metrics.data_sources_active,
                "data_sources_total": self._metrics.data_sources_total,
                "cache_size": len(self._cache_metadata),
                "pending_requests": len(self._pending_requests),
                "active_requests": len(self._active_requests),
                "avg_response_time": self._metrics.avg_response_time,
                "uptime_seconds": (datetime.now() - self._start_time).total_seconds(),
                "last_health_check": self._last_health_check.isoformat()
            }
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def get_service_metrics(self) -> DataMetrics:
        """获取服务指标"""
        return __import__('copy').deepcopy(self._metrics)

    def get_cache_info(self) -> Dict[str, Any]:
        """获取缓存信息(大小扫实际键;零样本命中率 None 不冒充 0)"""
        with self._cache_lock:
            _actual = None
            if self._unified_cache is not None and hasattr(self._unified_cache, 'get_namespace_keys'):
                _actual = len(set(self._unified_cache.get_namespace_keys(self._cache_namespace))
                              | set(self._cache_metadata))
            _total = self._metrics.cache_hits + self._metrics.cache_misses
            return {
                "cache_size": _actual if _actual is not None else len(self._cache_metadata),
                "cache_hit_rate": (self._metrics.cache_hits / _total) if _total else None,
                "ttl_config": {str(k): str(v) for k, v in self._cache_ttl_config.items()}
            }

    def clear_cache(self, data_type: Optional[DataType] = None) -> int:
        """清理真缓存(unified namespace),返回实际清除数"""
        try:
            with self._cache_lock:
                if self._unified_cache is None:
                    self._cache_metadata.clear(); return 0
                if data_type is None:
                    cleared = self._unified_cache.clear_namespace(self._cache_namespace)
                    if cleared is None or cleared < 0:
                        logger.error("DataService缓存清空失败,保留metadata登记")
                        return -1
                    self._cache_metadata.clear()
                else:
                    dt = str(data_type.value if hasattr(data_type,'value') else data_type)
                    # 扫命名空间实际键,不靠metadata登记猜(重启后登记为空会假清空)
                    actual = set(self._unified_cache.get_namespace_keys(self._cache_namespace)) \
                        if hasattr(self._unified_cache, 'get_namespace_keys') else set()
                    keys=[k for k in (actual | set(self._cache_metadata)) if len(k.split('|'))>1 and k.split('|')[1]==dt]
                    cleared=0
                    for k in keys:
                        self._unified_cache.delete(k, namespace=self._cache_namespace)
                        if self._unified_cache.get(k, namespace=self._cache_namespace) is not None:
                            logger.error(f"DataService缓存删除失败保留登记: {k}")
                            return -1
                        cleared+=1
                        self._cache_metadata.pop(k,None)
                logger.info(f"Cleared {cleared} cache entries")
                return int(cleared or 0)
        except Exception as e:
            logger.error(f"Error clearing cache: {e}"); return -1

    def _do_dispose(self) -> None:
        """清理资源"""
        try:
            logger.info("Disposing DataService resources...")

            self._bg_started=False
            _errors=[]
            for _name,_ex in (('data',self._data_executor),('cache',self._cache_executor)):
                if _ex:
                    try: _ex.shutdown(wait=True)
                    except Exception as _e: _errors.append(f"{_name}:{_e}")
            if self.clear_cache() < 0:
                _errors.append('clear_cache<0')
            if _errors: raise RuntimeError(f"DataService dispose未完成: {_errors}")
            with self._cache_lock:
                self._cache.clear()

            # 清理请求
            with self._request_lock:
                self._pending_requests.clear()
                self._active_requests.clear()
                self._completed_requests.clear()

            logger.info("DataService disposed successfully")

        except Exception as e:
            logger.error(f"Error disposing DataService: {e}")
            raise  # 释放失败上抛,基类不置终态可重试

    @property
    def metrics(self) -> Dict[str, Any]:
        """返回数据服务指标的字典表示"""
        if not hasattr(self, '_data_metrics'):
            self._data_metrics = self._metrics

        return {
            'total_requests': self._data_metrics.total_requests,
            'successful_requests': self._data_metrics.successful_requests,
            'failed_requests': self._data_metrics.failed_requests,
            'cache_hits': self._data_metrics.cache_hits,
            'cache_misses': self._data_metrics.cache_misses,
            'avg_response_time': self._data_metrics.avg_response_time,
            'data_sources_active': self._data_metrics.data_sources_active,
            'data_sources_total': self._data_metrics.data_sources_total,
            'last_update': self._data_metrics.last_update.isoformat()
        }


# 便利函数
def create_data_request(symbol: str, data_type: DataType, asset_type: AssetType = AssetType.STOCK_A, **kwargs) -> DataRequest:
    """创建数据请求的便利函数"""
    import uuid

    return DataRequest(
        request_id=str(uuid.uuid4()),
        symbol=symbol,
        data_type=data_type,
        asset_type=asset_type,
        **kwargs
    )

