"""
服务容器模块

提供依赖注入容器的实现，负责服务的创建、管理和注入。
"""

import threading
import contextvars
from typing import Any, Callable, Dict, List, Optional, Type, TypeVar, Union
from .service_registry import ServiceRegistry, ServiceInfo, ServiceScope
from loguru import logger

T = TypeVar('T')


class ServiceContainer:
    """
    服务容器

    依赖注入系统的核心，负责服务的创建、管理和生命周期。
    """

    def __init__(self, registry: Optional[ServiceRegistry] = None):
        """
        初始化服务容器

        Args:
            registry: 服务注册表，如果为None则创建新的
        """
        self._registry = registry or ServiceRegistry()
        self._instances: Dict[Type, Any] = {}
        self._named_instances: Dict[Any, Any] = {}
        self._disposed = False
        self._scoped_instances: Dict[str, Dict[Type, Any]] = {}
        self._lock = threading.RLock()
        self._scope_var=contextvars.ContextVar('svc_scope',default=None)
        self._scope_stack=[]
        self._resolving: set = set()  # 用于检测循环依赖

    @property
    def registry(self) -> ServiceRegistry:
        """获取服务注册表"""
        return self._registry

    def register(self,
                 service_type: Type[T],
                 implementation: Union[Type[T], Callable[..., T], T] = None,
                 scope: ServiceScope = ServiceScope.SINGLETON,
                 name: str = "",
                 **kwargs) -> 'ServiceContainer':
        """
        注册服务

        Args:
            service_type: 服务类型
            implementation: 服务实现
            scope: 服务作用域
            name: 服务名称
            **kwargs: 其他参数

        Returns:
            服务容器实例（支持链式调用）
        """
        with self._lock:
            self._registry.register(
                service_type=service_type,
                implementation=implementation,
                scope=scope,
                name=name,
                **kwargs
            )
            self._invalidate(service_type, name)
            self._disposed = False
        return self

    def register_instance(self,
                          service_type: Type[T],
                          instance: T,
                          name: str = "") -> 'ServiceContainer':
        """
        注册服务实例

        Args:
            service_type: 服务类型
            instance: 服务实例
            name: 服务名称

        Returns:
            服务容器实例（支持链式调用）
        """
        with self._lock:
            self._registry.register_instance(service_type, instance, name)
            if not name or name == service_type.__name__:
                self._instances[service_type] = instance
            else:
                self._named_instances[(service_type, name)] = instance
            self._disposed = False
        return self

    def register_factory(self,
                         service_type: Type[T],
                         factory: Callable[..., T],
                         scope: ServiceScope = ServiceScope.SINGLETON,
                         name: str = "") -> 'ServiceContainer':
        """
        注册服务工厂

        Args:
            service_type: 服务类型
            factory: 工厂函数
            scope: 服务作用域
            name: 服务名称

        Returns:
            服务容器实例（支持链式调用）
        """
        with self._lock:
            self._registry.register_factory(service_type, factory, scope, name)
            self._invalidate(service_type, name)
            self._disposed = False
        return self

    def _invalidate(self, service_type, name=""):
        """重注册失效旧单例缓存(不 dispose,持有者自管),下次 resolve 用新实现。"""
        if not name or name == service_type.__name__:
            self._instances.pop(service_type, None)
        self._named_instances.pop((service_type, name), None)
        for _scope_instances in self._scoped_instances.values():
            _scope_instances.pop((service_type, name), None)
            if not name or name == service_type.__name__:
                _scope_instances.pop(service_type, None)

    def resolve(self, service_type: Type[T]) -> T:
        """
        解析服务

        Args:
            service_type: 服务类型

        Returns:
            服务实例

        Raises:
            ValueError: 如果服务未注册或解析失败
        """
        with self._lock:
            if getattr(self, '_disposed', False):
                raise ValueError("ServiceContainer 已 dispose,拒绝 resolve 复活已释放实例")
            # 检查循环依赖
            if service_type in self._resolving:
                raise ValueError(
                    f"Circular dependency detected for {service_type.__name__}")

            service_info = self._registry.get_service_info(service_type)
            if service_info is None:
                raise ValueError(
                    f"Service {service_type.__name__} is not registered")

            # 根据作用域获取或创建实例
            if service_info.scope == ServiceScope.SINGLETON:
                return self._get_singleton(service_info)
            elif service_info.scope == ServiceScope.SCOPED:
                return self._get_scoped(service_info)
            else:  # TRANSIENT
                return self._create_instance(service_info)

    def resolve_by_name(self, name: str) -> Any:
        """
        根据名称解析服务

        Args:
            name: 服务名称

        Returns:
            服务实例

        Raises:
            ValueError: 如果服务未注册或解析失败
        """
        service_info = self._registry.get_service_info_by_name(name)
        if service_info is None:
            raise ValueError(f"Service with name '{name}' is not registered")
        with self._lock:
            if getattr(self, '_disposed', False):
                raise ValueError("ServiceContainer 已 dispose,拒绝 resolve 复活已释放实例")
            # 按名解析用该命名记录本身,不经类型默认(同类型多命名不串号)
            if service_info.scope == ServiceScope.SINGLETON:
                return self._get_singleton(service_info)
            elif service_info.scope == ServiceScope.SCOPED:
                return self._get_scoped(service_info)
            else:
                return self._create_instance(service_info)

    def try_resolve(self, service_type: Type[T]) -> Optional[T]:
        """
        尝试解析服务，失败时返回None

        Args:
            service_type: 服务类型

        Returns:
            服务实例或None
        """
        try:
            return self.resolve(service_type)
        except Exception as e:
            logger.debug(
                f"Failed to resolve service {service_type.__name__}: {e}")
            return None

    def get_service(self, service_name_or_type: Union[str, Type[T]]) -> Optional[T]:
        """
        根据名称或类型获取服务（兼容性方法）

        Args:
            service_name_or_type: 服务名称或服务类型

        Returns:
            服务实例或None
        """
        try:
            if isinstance(service_name_or_type, str):
                return self.resolve_by_name(service_name_or_type)
            else:
                return self.resolve(service_name_or_type)
        except Exception as e:
            logger.debug(f"Failed to get service {service_name_or_type}: {e}")
            return None

    def is_registered(self, service_type: Type) -> bool:
        """
        检查服务是否已注册

        Args:
            service_type: 服务类型

        Returns:
            是否已注册
        """
        return self._registry.is_registered(service_type)

    def create_scope(self, scope_name: str) -> 'ServiceScope':
        """
        创建服务作用域

        Args:
            scope_name: 作用域名称

        Returns:
            服务作用域上下文管理器
        """
        return ServiceScopeContext(self, scope_name)

    def dispose(self) -> bool:
        """释放所有资源; 失败实例保留引用可重试, 全成才清表返True。
        成功后置终态:resolve 拒绝复活已 dispose 实例,重注册才解封。"""
        with self._lock:
            _failed = []
            _disposed_ids = set()
            for _cache in (self._instances, getattr(self, '_named_instances', {})):
                for _k, instance in list(_cache.items()):
                    if id(instance) in _disposed_ids:
                        del _cache[_k]
                        continue
                    if self._dispose_instance(instance):
                        _disposed_ids.add(id(instance))
                        del _cache[_k]
                    else:
                        _failed.append(str(_k))
            for _scope, scope_instances in list(self._scoped_instances.items()):
                for _k, instance in list(scope_instances.items()):
                    if id(instance) in _disposed_ids:
                        del scope_instances[_k]
                        continue
                    if self._dispose_instance(instance):
                        _disposed_ids.add(id(instance))
                        del scope_instances[_k]
                    else:
                        _failed.append(f"{_scope}:{_k}")
                if not scope_instances:
                    del self._scoped_instances[_scope]
            if _failed:
                logger.error(f"Service container dispose未完成,失败保留: {_failed}")
                return False
            # 注册表里 register_instance 的实例引用一并清,防 resolve 复活
            self._registry.clear_instance_refs(_disposed_ids)
            self._disposed = True
            logger.debug("Service container disposed")
            return True

    def get_all_services(self) -> List[ServiceInfo]:
        """
        获取所有已注册的服务

        Returns:
            服务信息列表
        """
        return self._registry.get_all_services()

    def auto_wire(self, cls: Type[T], *args, **kwargs) -> T:
        """
        自动装配类实例

        根据类的构造函数参数，自动从容器中注入依赖。
        这个功能来自于原始的core/service_container.py实现。

        Args:
            cls: 要实例化的类
            *args: 位置参数
            **kwargs: 关键字参数

        Returns:
            实例化的对象
        """
        import inspect

        # 获取构造函数的参数
        sig = inspect.signature(cls.__init__)
        params = list(sig.parameters.values())[1:]  # 跳过self参数

        # 尝试从容器中获取依赖
        injected_kwargs = {}
        for param in params:
            if param.name not in kwargs:
                # 尝试按类型解析
                if param.annotation != inspect.Parameter.empty:
                    try:
                        dependency = self.resolve(param.annotation)
                        injected_kwargs[param.name] = dependency
                    except Exception:
                        # 如果按类型解析失败，尝试按名称解析
                        if self._registry.get_service_info_by_name(param.name):
                            injected_kwargs[param.name] = self.resolve_by_name(
                                param.name)

        # 合并参数
        final_kwargs = {**injected_kwargs, **kwargs}

        return cls(*args, **final_kwargs)

    # 兼容旧的API
    def has(self, name: str) -> bool:
        """
        检查是否有服务（兼容旧API）

        Args:
            name: 服务名称

        Returns:
            是否存在服务
        """
        service_info = self._registry.get_service_info_by_name(name)
        return service_info is not None

    def get(self, name: str) -> Any:
        """
        根据名称获取服务（兼容旧API）

        Args:
            name: 服务名称

        Returns:
            服务实例
        """
        return self.resolve_by_name(name)

    def remove(self, name: str) -> bool:
        """
        移除服务（兼容旧API）:按命名精确处理,只 dispose 该命名记录的实例,
        不误杀同类型默认实例、不注销同类型其他命名记录。
        """
        service_info = self._registry.get_service_info_by_name(name)
        if service_info is None:
            return False
        service_type = service_info.service_type
        with self._lock:
            _is_default = self._registry.get_service_info(service_type) is service_info
            _targets = []  # (cache_dict, key, instance)
            if _is_default and service_type in self._instances:
                _targets.append((self._instances, service_type, self._instances[service_type]))
            _nkey = (service_type, name)
            if _nkey in self._named_instances:
                _targets.append((self._named_instances, _nkey, self._named_instances[_nkey]))
            for _scope_instances in self._scoped_instances.values():
                for _k in ((service_type, name),) + ((service_type,) if _is_default else ()):
                    if _k in _scope_instances:
                        _targets.append((_scope_instances, _k, _scope_instances[_k]))
            _seen = set()
            for _cache, _k, _inst in _targets:
                if id(_inst) in _seen:
                    continue
                _seen.add(id(_inst))
                if not self._dispose_instance(_inst):
                    logger.error(f"Remove service '{name}' dispose未确认,保留注册与引用")
                    return False
            success = self._registry.unregister_by_name(name)
            if success:
                for _cache, _k, _inst in _targets:
                    if _cache.get(_k) is _inst:
                        del _cache[_k]
                if service_info.instance is not None:
                    self._registry.clear_instance_refs({id(service_info.instance)})
                logger.debug(f"Removed service '{name}' ({service_type.__name__})")
            return success

    def clear(self) -> bool:
        """
        清空所有服务（兼容旧API）:dispose实例+清注册表,防终态后resolve复活
        """
        if self.dispose() is False:
            logger.error("Service container clear未完成,注册表保留"); return False
        self._registry.clear(); return True

    def get_service_names(self) -> List[str]:
        """
        获取所有已注册的服务名称（兼容旧API）

        Returns:
            服务名称列表
        """
        services = self._registry.get_all_services()
        return [s.name for s in services if s.name]

    def initialize_all(self) -> None:
        """
        初始化所有已注册的服务（兼容旧API）;dispose 后终态拒绝复活;
        initialize() 回执 strict 校验(False/'false'/生成器/协程=失败,汇总抛错)。
        """
        if getattr(self, '_disposed', False):
            raise RuntimeError("ServiceContainer 已 dispose(终态),initialize_all 拒绝复活")
        self._register_webgpu_services()
        _failures = []
        for service_info in self._registry.get_all_services():
            _label = service_info.name or service_info.service_type.__name__
            try:
                # 按命名记录解析,同类型多命名各自初始化不串号
                service = (self.resolve_by_name(service_info.name)
                           if service_info.name else self.resolve(service_info.service_type))
                if service is None:
                    _failures.append(f"{_label}: resolve 返回 None")
                    continue
                if hasattr(service, 'initialize'):
                    _r = service.initialize()
                    if not self._receipt_ok(_r):
                        _failures.append(f"{_label}: initialize 回执 {_r!r}")
                        logger.error(f"Service initialize 回执失败: {_label} -> {_r!r}")
                        continue
                    logger.debug(f"Service initialized: {_label}")
            except Exception as e:
                _failures.append(f"{_label}: {e}")
                logger.error(f"Failed to initialize service {_label}: {e}")
        if _failures:
            raise RuntimeError("initialize_all 部分失败: " + "; ".join(_failures))

    @staticmethod
    def _receipt_ok(result) -> bool:
        import inspect as _inspect
        if result is None or result is True:
            return True
        if _inspect.isgenerator(result) or _inspect.iscoroutine(result) or _inspect.isasyncgen(result):
            try:
                result.close()
            except Exception:
                pass
            return False  # 未执行的生成器/协程不是成功回执
        from core.bool_parsing import strict_bool
        return strict_bool(result)

    def _register_webgpu_services(self):
        """注册WebGPU相关服务到业务框架"""
        try:
            from core.webgpu import get_webgpu_manager
            from core.webgpu.manager import WebGPUManager

            self.register_factory(
                WebGPUManager,
                lambda: get_webgpu_manager(),
                scope=ServiceScope.SINGLETON
            )

            logger.info("WebGPU服务注册完成")

        except Exception as e:
            logger.error(f"❌ WebGPU服务注册失败: {e}")

    def _get_singleton(self, service_info: ServiceInfo) -> Any:
        """获取单例实例(默认按类型缓存,命名按(type,name)缓存)"""
        _is_default = (not service_info.name
                       or service_info.name == service_info.service_type.__name__
                       or self._registry.get_service_info(service_info.service_type) is service_info)
        _cache = self._instances if _is_default else self._named_instances
        _key = service_info.service_type if _is_default else (service_info.service_type, service_info.name)
        if _key in _cache:
            return _cache[_key]
        if service_info.instance is not None:
            _cache[_key] = service_info.instance
            return service_info.instance
        instance = self._create_instance(service_info)
        _cache[_key] = instance
        return instance

    def _get_scoped(self, service_info: ServiceInfo) -> Any:
        """获取作用域实例"""
        _scope=self._scope_var.get()
        if _scope is None:
            return self._get_singleton(service_info)
        scope_instances = self._scoped_instances.setdefault(_scope, {})
        _key = (service_info.service_type, service_info.name or "")
        if _key in scope_instances:
            return scope_instances[_key]
        if service_info.instance is not None:
            scope_instances[_key] = service_info.instance
            return service_info.instance
        instance = self._create_instance(service_info)
        scope_instances[_key] = instance
        return instance

    def _create_instance(self, service_info: ServiceInfo) -> Any:
        """创建服务实例"""
        self._resolving.add(service_info.service_type)

        try:
            if service_info.factory:
                # 使用工厂函数;返 None/错类型拒绝,不得缓存成单例假成功
                instance = self._call_factory(service_info.factory)
                if instance is None:
                    raise ValueError(f"工厂返回 None: {service_info.service_type.__name__}")
                if isinstance(service_info.service_type, type) and not isinstance(instance, service_info.service_type):
                    raise TypeError(
                        f"工厂返回错类型 {type(instance).__name__}, 期望 {service_info.service_type.__name__}")
            elif callable(service_info.implementation):
                # 使用构造函数
                instance = self._call_constructor(
                    service_info.implementation, service_info.dependencies)
            else:
                # 直接返回实例
                instance = service_info.implementation

            if instance is None:
                raise ValueError(f"创建实例为 None: {service_info.service_type.__name__}")
            logger.debug(
                f"Created instance of {service_info.service_type.__name__}")
            return instance

        finally:
            self._resolving.remove(service_info.service_type)

    def _call_factory(self, factory: Callable) -> Any:
        """调用工厂函数"""
        import inspect

        sig = inspect.signature(factory)
        kwargs = {}

        for param_name, param in sig.parameters.items():
            if param.annotation != inspect.Parameter.empty:
                dependency = self.resolve(param.annotation)
                kwargs[param_name] = dependency

        return factory(**kwargs)

    def _call_constructor(self, constructor: Type, dependencies: List[Type]) -> Any:
        """调用构造函数"""
        import inspect
        sig = inspect.signature(constructor.__init__)
        kwargs = {}

        for param_name, param in sig.parameters.items():
            if param_name == 'self':
                continue

            # 只处理依赖项
            if param.annotation in dependencies:
                dependency = self.resolve(param.annotation)
                kwargs[param_name] = dependency
            elif param.default != inspect.Parameter.empty:
                # 如果有默认值，使用默认值
                continue
            # 其他参数（如基本类型）不处理，使用默认值

        return constructor(**kwargs)

    def _dispose_instance(self, instance: Any) -> bool:
        """释放实例资源

        R238-P1-4: 扩展支持 cleanup/shutdown 4 链 (R233 §13.4 P0 必修 + R234 子组件释放 4 步法).
        修复前仅认 dispose/close, TradingEngine/TradingController 只有 cleanup → 容器关闭时永不清理.
        按序调用所有存在的清理方法, 每个失败仅 warning 不抛 (R78 幂等防御).
        """
        _ok = True
        for method_name in ('dispose', 'close', 'shutdown', 'cleanup'):
            if hasattr(instance, method_name):
                try:
                    method = getattr(instance, method_name)
                    # R222-B-2: classmethod descriptor 处理 (raw classmethod 在 __dict__ 中)
                    if isinstance(instance, type) and isinstance(method, classmethod):
                        _r = method.__func__(instance)
                    else:
                        _r = method()
                    if not self._receipt_ok(_r):
                        _ok = False
                        logger.error(f"{method_name} on instance 回执失败: {_r!r}")
                except Exception as e:
                    _ok = False
                    logger.error(f"Error calling {method_name} on instance: {e}")
        return _ok

    def _enter_scope(self, scope_name: str) -> None:
        self._scope_stack.append(self._scope_var.get())
        self._scope_var.set(scope_name)
        if scope_name not in self._scoped_instances:
            self._scoped_instances[scope_name] = {}

    def _exit_scope(self, scope_name: str) -> bool:
        """退出作用域;释放失败保留实例返False。"""
        _ok=True
        if scope_name in self._scoped_instances:
            for _k, instance in list(self._scoped_instances[scope_name].items()):
                if self._dispose_instance(instance):
                    del self._scoped_instances[scope_name][_k]
                else: _ok=False
            if not self._scoped_instances[scope_name]:
                del self._scoped_instances[scope_name]

        self._scope_var.set(self._scope_stack.pop() if self._scope_stack else None)
        return _ok

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.dispose()


class ServiceScopeContext:
    """
    服务作用域上下文管理器
    """

    def __init__(self, container: ServiceContainer, scope_name: str):
        self.container = container
        self.scope_name = scope_name

    def __enter__(self):
        self.container._enter_scope(self.scope_name)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.container._exit_scope(self.scope_name)


# 全局服务容器实例
_global_container: Optional[ServiceContainer] = None
_container_lock = threading.Lock()


def get_service_container() -> ServiceContainer:
    """
    获取全局服务容器实例

    Returns:
        服务容器实例
    """
    global _global_container

    with _container_lock:
        if _global_container is None:
            _global_container = ServiceContainer()
        return _global_container


def set_service_container(container: ServiceContainer) -> None:
    """
    设置全局服务容器

    Args:
        container: 服务容器实例
    """
    global _global_container

    with _container_lock:
        if _global_container is not None:
            _global_container.dispose()
        _global_container = container
