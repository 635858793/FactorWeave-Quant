"""
基础服务模块

定义所有服务的基础接口和通用功能。
为架构精简重构提供增强的服务基类。
"""

import time
import threading
from abc import ABC, abstractmethod
from typing import Any, Dict, Optional, List
from datetime import datetime
from loguru import logger
from ..events import EventBus, get_event_bus



class BaseService(ABC):
    """
    基础服务接口

    所有业务服务都应该继承此类。
    为架构精简重构提供统一的服务基础设施。
    """

    def __init__(self, event_bus: Optional[EventBus] = None):
        """
        初始化基础服务

        Args:
            event_bus: 事件总线，如果为None则使用全局事件总线
        """
        # HVD-241-P1-B: event_bus or → is not None (EventBus __len__ falsy 陷阱, R240-P0-007)
        self._event_bus = event_bus if event_bus is not None else get_event_bus()
        self._initialized = False
        self._disposed = False
        self._name = self.__class__.__name__

        # 架构精简重构增强功能
        self._initialization_time: Optional[float] = None
        self._last_health_check: Optional[datetime] = None
        self._dependencies: List[str] = []
        self._service_id = f"{self._name}_{id(self)}"
        self._lock = threading.RLock()
        self._lifecycle_lock = threading.RLock()  # initialize/dispose串行化防竞态复活
        self._shutdown_event = threading.Event()
        self._metrics: Dict[str, Any] = {
            "initialization_count": 0,
            "error_count": 0,
            "last_error": None,
            "operation_count": 0
        }

    @property
    def name(self) -> str:
        """获取服务名称"""
        return self._name

    @property
    def initialized(self) -> bool:
        """检查服务是否已初始化"""
        return self._initialized

    @property
    def disposed(self) -> bool:
        """检查服务是否已释放"""
        return self._disposed

    @property
    def event_bus(self) -> EventBus:
        """获取事件总线"""
        return self._event_bus

    @property
    def service_id(self) -> str:
        """获取服务唯一标识"""
        return self._service_id

    @property
    def initialization_time(self) -> Optional[float]:
        """获取初始化时间（秒）"""
        return self._initialization_time

    @property
    def dependencies(self) -> List[str]:
        """获取服务依赖列表"""
        return self._dependencies.copy()

    @property
    def metrics(self) -> Dict[str, Any]:
        """获取服务指标 - 支持字典和对象类型"""
        with self._lock:
            # 支持多种metrics类型
            import copy as _c
            if isinstance(self._metrics, dict):
                return _c.deepcopy(self._metrics)
            elif hasattr(self._metrics, 'to_dict'):
                return _c.deepcopy(self._metrics.to_dict())
            elif hasattr(self._metrics, '__dict__'):
                return _c.deepcopy(vars(self._metrics))
            else:
                return {'metrics': str(self._metrics)}

    def initialize(self) -> None:
        with self._lifecycle_lock:
            return self._initialize_locked()

    def _initialize_locked(self) -> None:
        """
        初始化服务

        子类可以重写此方法来执行初始化逻辑。
        为架构精简重构提供增强的初始化流程。
        """
        if getattr(self,'_dispose_failed',False):
            raise RuntimeError(f"Service {self._name} dispose未完成,须先重试dispose")
        if self._initialized and not self._disposed:
            logger.warning(f"Service {self._name} is already initialized")
            return
        # dispose后复活须真重初始化(迭代109:此前_disposed与_initialized
        # 并存,子类线程/事件未重置致假活跃);失败恢复终态
        _was_disposed = self._disposed
        self._disposed = False
        self._shutdown_event.clear()  # dispose已set并等后台退出,复活才清

        start_time = time.time()

        try:
            with self._lock:
                self._metrics["initialization_count"] += 1

            logger.info(f"Initializing service {self._name} for architecture simplification")

            # 执行实际初始化
            self._do_initialize()

            # 记录初始化时间
            self._initialization_time = time.time() - start_time
            self._initialized = True
            self._last_health_check = datetime.now()

            logger.info(f"Service {self._name} initialized successfully in {self._initialization_time:.3f}s")

            # R292 修复: 服务生命周期事件先注册再发布, 消除启动期
            # "[EventBus] 未注册事件 publish" 警告刷屏 (R8 §8.1 铁律 #1)。
            # register_event_type 幂等, 动态覆盖所有当前及未来 BaseService 子类,
            # 避免在 service_bootstrap.ORPHAN_EVENT_TYPES 维护静态清单漏项。
            self._event_bus.register_event_type(
                f"service.{self._name}.initialized", source='base_service_lifecycle')
            self._event_bus.register_event_type(
                f"service.{self._name}.initialization_failed", source='base_service_lifecycle')

            # 发送初始化成功事件
            self._event_bus.publish(f"service.{self._name}.initialized",
                                    service_id=self._service_id,
                                    initialization_time=self._initialization_time
                                    )

        except Exception as e:
            self._disposed = _was_disposed
            self._initialized = False
            if _was_disposed: self._shutdown_event.set()
            with self._lock:
                self._metrics["error_count"] += 1
                self._metrics["last_error"] = str(e)

            logger.error(f"Failed to initialize service {self._name}: {e}")

            # 发送初始化失败事件
            self._event_bus.publish(f"service.{self._name}.initialization_failed",
                                    service_id=self._service_id,
                                    error=str(e)
                                    )
            raise

    def dispose(self) -> None:
        with self._lifecycle_lock:
            return self._dispose_locked()

    def _dispose_locked(self) -> None:
        """
        释放服务资源

        子类可以重写此方法来执行清理逻辑。
        """
        if self._disposed and not getattr(self,'_dispose_failed',False):
            logger.warning(f"Service {self._name} is already disposed")
            return
        # dispose失败后重试真再执行_do_dispose,不假成功

        self._shutdown_event.set()  # 先停后台循环,防dispose后继续写/挂起
        try:
            self._do_dispose()
            self._disposed = True
            self._dispose_failed=False; self._dispose_error=None
            self._initialized = False
            logger.info(f"Service {self._name} disposed successfully")
        except Exception as e:
            self._disposed=True; self._initialized=False
            self._dispose_failed=True; self._dispose_error=str(e)
            logger.error(f"Failed to dispose service {self._name}: {e}")
            raise

    def _do_initialize(self) -> None:
        """
        执行初始化逻辑

        子类应该重写此方法来实现具体的初始化逻辑。
        """
        pass

    def _do_dispose(self) -> None:
        """
        执行清理逻辑

        子类应该重写此方法来实现具体的清理逻辑。
        """
        pass

    def _ensure_initialized(self) -> None:
        """确保服务已初始化"""
        if not self._initialized or self._disposed:
            raise RuntimeError(f"Service {self._name} is not initialized")

    def _ensure_not_disposed(self) -> None:
        """确保服务未被释放"""
        if self._disposed:
            raise RuntimeError(f"Service {self._name} has been disposed")

    def __enter__(self):
        self.initialize()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.dispose()

    def perform_health_check(self) -> Dict[str, Any]:
        """
        执行健康检查

        Returns:
            健康检查结果
        """
        self._last_health_check = datetime.now()

        health_status = {
            "service_name": self._name,
            "service_id": self._service_id,
            "status": "healthy" if self._initialized and not self._disposed else "unhealthy",
            "initialized": self._initialized,
            "disposed": self._disposed,
            "initialization_time": self._initialization_time,
            "last_check": self._last_health_check.isoformat(),
            "metrics": self.metrics  # 这里调用属性，返回字典
        }

        # 子类可以重写此方法添加自定义健康检查
        try:
            custom_health = self._do_health_check()
            if not custom_health and health_status["status"] == "healthy":
                # 无子类探针: 初始化成功 != 健康, 降 degraded 明示
                health_status["status"] = "degraded"
                health_status["probe"] = "none"
            if custom_health:
                _base_status = health_status["status"]
                _identity={k:health_status[k] for k in ("service_id","service_name","initialized","disposed","initialization_time") if k in health_status}
                health_status.update(custom_health)
                health_status.update(_identity)
                if _base_status != "healthy":
                    health_status["status"] = _base_status  # 未初始化/已dispose不许子类覆盖为healthy
                elif custom_health.get("health_check_error") or custom_health.get("error"):
                    health_status["status"] = "degraded"  # 探针报错不许仍报healthy
                elif "status" not in custom_health:
                    # 子类只回指标 dict != 探针通过,降 degraded 明示
                    health_status["status"] = "degraded"
                    health_status["probe"] = "metrics_only"
                else:
                    # 状态白名单:未知状态(banana)不得原样发出;degraded 标记降级
                    _st = str(custom_health.get("status") or "").strip().lower()
                    from core.bool_parsing import strict_bool as _sb
                    if _st not in ("healthy", "degraded", "unhealthy", "unavailable", "error"):
                        health_status["status"] = "degraded"
                        health_status["probe"] = f"unknown_status:{_st or 'empty'}"
                    elif _st == "healthy" and (_sb(custom_health.get("degraded"))
                                                or _sb(custom_health.get("partial"))):
                        health_status["status"] = "degraded"  # healthy+degraded=True 矛盾降级
                    else:
                        health_status["status"] = _st
        except Exception as e:
            health_status["custom_health_error"] = str(e)
            if health_status["status"] == "healthy":
                health_status["status"] = "degraded"  # 健康检查异常不许仍报healthy
            with self._lock:
                self._metrics["error_count"] += 1
                self._metrics["last_error"] = str(e)

        return health_status

    def _do_health_check(self) -> Optional[Dict[str, Any]]:
        """
        执行自定义健康检查

        子类可以重写此方法来实现特定的健康检查逻辑。

        Returns:
            自定义健康检查结果，或None
        """
        return None

    def add_dependency(self, dependency_name: str) -> None:
        """
        添加服务依赖

        Args:
            dependency_name: 依赖的服务名称
        """
        if dependency_name not in self._dependencies:
            self._dependencies.append(dependency_name)
            logger.debug(f"Service {self._name} added dependency: {dependency_name}")

    def remove_dependency(self, dependency_name: str) -> None:
        """
        移除服务依赖

        Args:
            dependency_name: 依赖的服务名称
        """
        if dependency_name in self._dependencies:
            self._dependencies.remove(dependency_name)
            logger.debug(f"Service {self._name} removed dependency: {dependency_name}")

    def increment_operation_count(self) -> None:
        """增加操作计数"""
        with self._lock:
            self._metrics["operation_count"] += 1

    def get_service_info(self) -> Dict[str, Any]:
        """
        获取服务信息

        Returns:
            服务信息字典
        """
        return {
            "service_name": self._name,
            "service_id": self._service_id,
            "initialized": self._initialized,
            "disposed": self._disposed,
            "initialization_time": self._initialization_time,
            "dependencies": self.dependencies,
            "metrics": self.metrics,
            "last_health_check": self._last_health_check.isoformat() if self._last_health_check else None
        }


class AsyncBaseService(BaseService):
    """
    异步基础服务接口

    支持异步操作的服务应该继承此类。
    """

    async def initialize_async(self) -> None:
        """
        异步初始化服务;与同步版同守卫:dispose失败未重试成功前拒绝复活,
        全程持_lifecycle_lock与同步initialize/dispose串行化。
        """
        # threading RLock同线程可重入,协程交错须另加busy守卫防并发复活
        if getattr(self, '_async_lifecycle_busy', False):
            raise RuntimeError(f"Service {self._name} 异步生命周期操作进行中")
        self._async_lifecycle_busy = True
        try:
            with self._lifecycle_lock:
                await self._initialize_async_locked()
        finally:
            self._async_lifecycle_busy = False

    async def _initialize_async_locked(self) -> None:
        if getattr(self, '_dispose_failed', False):
            raise RuntimeError(f"Service {self._name} dispose未完成,须先重试dispose")
        if self._initialized and not self._disposed:
            logger.warning(f"Service {self._name} is already initialized")
            return
        _was_disposed = self._disposed
        self._disposed = False
        self._shutdown_event.clear()
        try:
            await self._do_initialize_async()
            self._initialized = True
            logger.info(
                f"Service {self._name} initialized successfully (async)")
        except Exception as e:
            self._disposed = _was_disposed
            self._initialized = False
            if _was_disposed:
                self._shutdown_event.set()
            logger.error(
                f"Failed to initialize service {self._name} (async): {e}")
            raise

    async def dispose_async(self) -> None:
        """
        异步释放服务资源;持_lifecycle_lock与initialize串行化,
        失败置_dispose_failed,重试成功才清标记。
        """
        if getattr(self, '_async_lifecycle_busy', False):
            raise RuntimeError(f"Service {self._name} 异步生命周期操作进行中")
        self._async_lifecycle_busy = True
        try:
            with self._lifecycle_lock:
                await self._dispose_async_locked()
        finally:
            self._async_lifecycle_busy = False

    async def _dispose_async_locked(self) -> None:
        if self._disposed and not getattr(self,'_dispose_failed',False):
            logger.warning(f"Service {self._name} is already disposed")
            return
        self._shutdown_event.set()
        try:
            await self._do_dispose_async()
            self._disposed = True
            self._dispose_failed=False; self._dispose_error=None
            self._initialized = False
            logger.info(f"Service {self._name} disposed successfully (async)")
        except Exception as e:
            self._disposed=True; self._initialized=False
            self._dispose_failed=True; self._dispose_error=str(e)
            logger.error(
                f"Failed to dispose service {self._name} (async): {e}")
            raise

    async def _do_initialize_async(self) -> None:
        """
        执行异步初始化逻辑

        子类应该重写此方法来实现具体的异步初始化逻辑。
        """
        pass

    async def _do_dispose_async(self) -> None:
        """
        执行异步清理逻辑

        子类应该重写此方法来实现具体的异步清理逻辑。
        """
        pass

    async def __aenter__(self):
        await self.initialize_async()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.dispose_async()


class ConfigurableService(BaseService):
    """
    可配置服务基类

    需要配置的服务应该继承此类。
    """

    def __init__(self, config: Optional[Dict[str, Any]] = None, event_bus: Optional[EventBus] = None):
        """
        初始化可配置服务

        Args:
            config: 服务配置
            event_bus: 事件总线
        """
        super().__init__(event_bus)
        self._config = __import__('copy').deepcopy(config) if config else {}

    @property
    def config(self) -> Dict[str, Any]:
        """获取服务配置"""
        return __import__('copy').deepcopy(self._config)

    def update_config(self, config: Dict[str, Any]) -> None:
        """
        更新服务配置

        Args:
            config: 新的配置
        """
        if not isinstance(config, dict): raise TypeError('config必须dict')
        # iter178: 未知键拼写假应用;白名单=初始配置键+子类CONFIG_KEYS
        _allowed=set(self._config)|set(getattr(self,'CONFIG_KEYS',()) or ())
        _unk=set(config)-_allowed
        if _unk:
            raise ValueError(f'update_config未知键拒绝(拼写?): {sorted(map(str,_unk))}')
        _old=__import__('copy').deepcopy(self._config)
        self._config.update(__import__('copy').deepcopy(config))
        try:
            self._on_config_updated()
        except Exception:
            self._config=_old; raise  # 回调失败回滚不半应用
        logger.debug(f"Updated config for service {self._name}")

    def get_config_value(self, key: str, default: Any = None) -> Any:
        """
        获取配置值

        Args:
            key: 配置键
            default: 默认值

        Returns:
            配置值
        """
        return __import__('copy').deepcopy(self._config.get(key, default))

    def _on_config_updated(self) -> None:
        """
        配置更新回调

        子类可以重写此方法来响应配置更新。
        """
        pass


class CacheableService(BaseService):
    """
    可缓存服务基类

    需要缓存功能的服务应该继承此类。
    强制使用统一的 CacheService，不提供独立缓存回退。
    """

    def __init__(self, cache_size: int = 100, event_bus: Optional[EventBus] = None,
                 namespace: Optional[str] = None):
        """
        初始化可缓存服务

        Args:
            cache_size: 缓存大小（已废弃，保留参数兼容性）
            event_bus: 事件总线
            namespace: 缓存命名空间（用于统一缓存服务）
        """
        super().__init__(event_bus)
        self._cache_size = cache_size
        self._cache_hits = 0
        self._cache_misses = 0
        self._cache_write_failures = 0
        self.last_cache_error = None
        self._namespace = namespace or self.__class__.__name__.lower().replace('service', '')
        self._unified_cache = None

        self._init_unified_cache()

    def _init_unified_cache(self) -> None:
        """初始化统一缓存服务（强制的优雅降级）"""
        from core.containers import get_service_container
        from core.services.cache_service import CacheService

        container = get_service_container()
        if container and container.is_registered(CacheService):
            self._unified_cache = container.resolve(CacheService)
            logger.debug(f"{self.__class__.__name__} 已连接到统一缓存服务，命名空间: {self._namespace}")
        else:
            self._unified_cache = None
            logger.debug(f"{self.__class__.__name__} 统一缓存服务未注册，缓存功能降级为空操作")

    _CACHE_MISS = object()

    def get_from_cache(self, key: str) -> Optional[Any]:
        """读缓存:空值([],{},0,False,None)命中与 miss 区分(iter222B)。

        此前以 value is not None 判命中,缓存的 None/空结果与未命中
        不可分且误计 miss;读异常记录 last_cache_error 后按 miss 回源,
        不让缓存故障毒化业务取数。
        """
        if getattr(self,'_disposed',False):
            self.last_cache_error = 'disposed'
            return None  # iter178 dispose后不读旧缓存
        if self._unified_cache is None:
            self._cache_misses += 1
            self.last_cache_error = 'cache_unavailable'
            return None
        try:
            try:
                value = self._unified_cache.get(
                    key, default=self._CACHE_MISS, namespace=self._namespace)
            except TypeError:
                value = self._unified_cache.get(key, namespace=self._namespace)
                if value is None:
                    value = self._CACHE_MISS
        except Exception as e:
            self._cache_misses += 1
            self.last_cache_error = f'cache_get_failed:{type(e).__name__}'
            logger.warning(f"缓存读取失败按miss回源: {e}")
            return None
        if value is self._CACHE_MISS:
            self._cache_misses += 1
            return None
        self._cache_hits += 1
        self.last_cache_error = None
        return value

    def put_to_cache(self, key: str, value: Any, ttl: Optional[Any] = None) -> bool:
        """写缓存返回真回执(iter222B):此前恒 None,统一缓存不可用/
        set 返回 False 全被吞,调用方误以为已缓存。"""
        if getattr(self,'_disposed',False):
            raise RuntimeError('服务已dispose,拒绝写缓存')
        from datetime import timedelta
        ttl_delta = timedelta(days=1)  # 默认1天,禁止永不过期陈旧冒新鲜
        if ttl is not None:
            # iter178: ttl非法静默默认1天假应用,改抛错
            if isinstance(ttl, bool):
                raise ValueError(f'ttl非法: {ttl!r}')
            elif isinstance(ttl, (int, float)) and ttl==ttl and abs(ttl)!=float('inf') and ttl>0:
                ttl_delta = timedelta(seconds=min(ttl, 30*86400))
            elif isinstance(ttl, timedelta) and ttl.total_seconds()>0:
                ttl_delta = min(ttl, timedelta(days=30))
            else:
                raise ValueError(f'ttl非法: {ttl!r}')
        if self._unified_cache is None:
            self._cache_write_failures += 1
            self.last_cache_error = 'cache_unavailable'
            return False
        try:
            _ok = self._unified_cache.set(
                key, value, ttl=ttl_delta, namespace=self._namespace)
        except Exception as e:
            self._cache_write_failures += 1
            self.last_cache_error = f'cache_set_failed:{type(e).__name__}'
            logger.warning(f"缓存写入失败: {e}")
            return False
        from core.bool_parsing import receipt_ok as _rok_cache
        if not _rok_cache(_ok):
            self._cache_write_failures += 1
            self.last_cache_error = 'cache_set_rejected'
            return False
        self.last_cache_error = None
        return True

    def set_to_cache(self, key: str, value: Any, ttl: Optional[Any] = None) -> bool:
        """Backward-compatible alias used by bond/fund/index services."""
        return self.put_to_cache(key, value, ttl=ttl)

    def clear_cache(self) -> bool:
        if self._unified_cache is None:
            return False
        _n = self._unified_cache.clear_namespace(self._namespace)
        if _n < 0:
            logger.error(f"统一缓存命名空间 {self._namespace} 清空失败")
            return False
        logger.debug(f"统一缓存命名空间 {self._namespace} 已清空")
        return True

    def get_cache_stats(self) -> Dict[str, Any]:
        """
        获取缓存统计信息

        Returns:
            缓存统计信息
        """
        total_requests = self._cache_hits + self._cache_misses
        # 无请求时 hit_rate 未评估(None),不以 0 冒充实测命中率
        hit_rate = self._cache_hits / total_requests if total_requests > 0 else None

        stats = {
            'cache_hits': self._cache_hits,
            'cache_misses': self._cache_misses,
            'cache_write_failures': getattr(self, '_cache_write_failures', 0),
            'cache_available': self._unified_cache is not None,
            'last_cache_error': getattr(self, 'last_cache_error', None),
            'hit_rate': hit_rate,
            'namespace': self._namespace,
        }

        if self._unified_cache:
            try:
                ns_stats = self._unified_cache.get_namespace_stats(self._namespace)
                if ns_stats:
                    stats['unified_cache_stats'] = ns_stats
            except Exception as e:
                logger.debug(f"获取统一缓存统计失败: {e}")

        return stats

    def _do_dispose(self) -> None:
        """清理缓存资源"""
        self.clear_cache()
        super()._do_dispose()
