"""
扩展服务 - 架构精简重构版本

提供扩展点管理、钩子机制和第三方集成功能。
与PluginService互补，PluginService管理插件，ExtensionService管理扩展点和钩子。

核心功能:
1. 扩展点注册和管理
2. 钩子（Hook）机制
3. 扩展生命周期管理
4. 第三方库集成支持
"""

import threading
from typing import Dict, List, Optional, Any, Callable, Set, Type
from dataclasses import dataclass, field
from datetime import datetime
from collections import defaultdict
from enum import Enum

from loguru import logger

from .base_service import BaseService
from ..events import EventBus, get_event_bus


class HookType(Enum):
    """钩子类型"""
    BEFORE = "before"  # 前置钩子
    AFTER = "after"    # 后置钩子
    AROUND = "around"  # 环绕钩子
    ERROR = "error"    # 错误钩子


class ExtensionPoint(Enum):
    """系统扩展点"""
    # 数据处理扩展点
    DATA_LOAD = "data.load"
    DATA_TRANSFORM = "data.transform"
    DATA_VALIDATE = "data.validate"
    DATA_EXPORT = "data.export"

    # 策略扩展点
    STRATEGY_INIT = "strategy.init"
    STRATEGY_EXECUTE = "strategy.execute"
    STRATEGY_FINALIZE = "strategy.finalize"

    # UI扩展点
    UI_PANEL_INIT = "ui.panel.init"
    UI_WIDGET_CREATE = "ui.widget.create"
    UI_MENU_BUILD = "ui.menu.build"

    # 交易扩展点
    TRADE_ORDER_CREATE = "trade.order.create"
    TRADE_ORDER_EXECUTE = "trade.order.execute"
    TRADE_ORDER_COMPLETE = "trade.order.complete"

    # 系统扩展点
    SYSTEM_STARTUP = "system.startup"
    SYSTEM_SHUTDOWN = "system.shutdown"
    SYSTEM_CONFIG_CHANGE = "system.config.change"


@dataclass
class Hook:
    """钩子定义"""
    name: str
    hook_type: HookType
    extension_point: ExtensionPoint
    callback: Callable
    priority: int = 0  # 优先级，数值越大越先执行
    enabled: bool = True
    metadata: Dict[str, Any] = field(default_factory=dict)
    registered_at: datetime = field(default_factory=datetime.now)


@dataclass
class Extension:
    """扩展定义"""
    name: str
    extension_point: ExtensionPoint
    handler: Callable
    description: str = ""
    version: str = "1.0.0"
    enabled: bool = True
    dependencies: List[str] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)
    registered_at: datetime = field(default_factory=datetime.now)


@dataclass
class ExtensionMetrics:
    """扩展服务指标"""
    total_extensions: int = 0
    total_hooks: int = 0
    active_extensions: int = 0
    active_hooks: int = 0
    hook_executions: int = 0
    failed_executions: int = 0
    attempted_executions: int = 0
    succeeded_executions: int = 0
    last_execution_time_ms: float = 0.0


class ExtensionService(BaseService):
    """
    扩展服务 - 15核心服务之一

    职责:
    1. 扩展点注册和管理
    2. 钩子机制实现
    3. 扩展生命周期管理
    4. 第三方库集成支持

    与PluginService的区别:
    - PluginService: 管理独立的插件模块（如数据源插件）
    - ExtensionService: 管理系统扩展点和钩子（如在数据加载前后执行自定义逻辑）
    """

    def __init__(self):
        """初始化扩展服务"""
        super().__init__()

        # 扩展点管理
        self._extensions: Dict[ExtensionPoint, List[Extension]] = defaultdict(list)

        # 钩子管理
        self._hooks: Dict[ExtensionPoint, List[Hook]] = defaultdict(list)

        # 扩展点启用状态
        self._extension_point_enabled: Dict[ExtensionPoint, bool] = {}

        # 指标
        self._extension_metrics = ExtensionMetrics()

        # 事件总线
        self._event_bus: Optional[EventBus] = None

        # 线程安全
        self._lock = threading.RLock()

        logger.info("ExtensionService initialized for architecture simplification")

    def _do_initialize(self) -> None:
        """初始化扩展服务核心组件"""
        logger.info("Initializing ExtensionService core components...")

        # 1. 初始化事件总线
        self._event_bus = get_event_bus()
        logger.info("✓ Event bus connected")

        # 2. 初始化所有扩展点（默认启用）
        for point in ExtensionPoint:
            self._extension_point_enabled.setdefault(point, True)
        logger.info(f"✓ {len(ExtensionPoint)} extension points initialized")

        # 3. 注册系统默认钩子
        self._register_default_hooks()
        logger.info("✓ Default hooks registered")

        logger.info("ExtensionService initialized successfully")

    def _register_default_hooks(self):
        """注册系统默认钩子"""
        # 系统启动钩子
        self.register_hook(
            name="log_system_startup",
            hook_type=HookType.AFTER,
            extension_point=ExtensionPoint.SYSTEM_STARTUP,
            callback=lambda *args, **kwargs: logger.info("System startup completed"),
            priority=0
        )

        # 系统关闭钩子
        self.register_hook(
            name="log_system_shutdown",
            hook_type=HookType.BEFORE,
            extension_point=ExtensionPoint.SYSTEM_SHUTDOWN,
            callback=lambda *args, **kwargs: logger.info("System shutting down"),
            priority=0
        )

    def register_extension(
        self,
        name: str,
        extension_point: ExtensionPoint,
        handler: Callable,
        description: str = "",
        version: str = "1.0.0",
        dependencies: Optional[List[str]] = None,
        **metadata
    ) -> bool:
        """
        注册扩展

        Args:
            name: 扩展名称
            extension_point: 扩展点
            handler: 处理函数
            description: 描述
            version: 版本
            dependencies: 依赖的其他扩展
            **metadata: 元数据

        Returns:
            是否注册成功
        """
        if getattr(self,'_disposed',False): return False
        if not isinstance(name, str) or not name.strip() or not callable(handler):
            return False
        if dependencies is not None:
            if isinstance(dependencies, (str, bytes)) or not isinstance(
                    dependencies, (list, tuple)) or any(
                    not isinstance(d, str) or not d.strip() for d in dependencies):
                return False
            dependencies = list(dict.fromkeys(d.strip() for d in dependencies))
            if name.strip() in dependencies:
                return False  # 自依赖永不可满足
        name = name.strip()
        try:
            with self._lock:
                _old=[e for e in self._extensions[extension_point] if e.name==name]
                extension = Extension(
                    name=name,
                    extension_point=extension_point,
                    handler=handler,
                    description=description,
                    version=version,
                    dependencies=dependencies or [],
                    metadata=metadata
                )

                if _old: extension.enabled=_old[0].enabled
                _lst=self._extensions[extension_point]
                _replaced=any(e.name==name for e in _lst)
                _lst[:]=[e for e in _lst if e.name!=name]
                if len(_lst)>=512: return False
                _lst.append(extension)
                if not _replaced:
                    self._extension_metrics.total_extensions += 1
                    self._extension_metrics.active_extensions += 1

                logger.info(f"Extension registered: {name} at {extension_point.value}")
                return True

        except Exception as e:
            logger.error(f"Failed to register extension {name}: {e}")
            return False

    def register_hook(
        self,
        name: str,
        hook_type: HookType,
        extension_point: ExtensionPoint,
        callback: Callable,
        priority: int = 0,
        **metadata
    ) -> bool:
        """
        注册钩子

        Args:
            name: 钩子名称
            hook_type: 钩子类型
            extension_point: 扩展点
            callback: 回调函数
            priority: 优先级（越大越先执行）
            **metadata: 元数据

        Returns:
            是否注册成功
        """
        if getattr(self, '_disposed', False):
            return False
        # 注册前全校验:任一非法不触碰既有钩子/指标(原子替换失败不留痕)
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 128:
            logger.error(f"Hook name非法拒绝: {name!r}")
            return False
        name = name.strip()
        if not isinstance(hook_type, HookType):
            logger.error(f"Hook hook_type须HookType枚举拒绝: {hook_type!r}")
            return False
        if not isinstance(extension_point, ExtensionPoint):
            logger.error(f"Hook extension_point须ExtensionPoint枚举拒绝: {extension_point!r}")
            return False
        if not callable(callback):
            logger.error(f"Hook callback不可调用拒绝: {name}")
            return False
        if isinstance(priority, bool) or not isinstance(priority, int) \
                or not (-100000 <= priority <= 100000):
            logger.error(f"Hook priority须真int拒绝: {priority!r}")
            return False
        try:
            import copy as _copy
            _metadata = _copy.deepcopy(metadata)
            hook = Hook(
                name=name,
                hook_type=hook_type,
                extension_point=extension_point,
                callback=callback,
                priority=priority,
                metadata=_metadata
            )
            with self._lock:
                # 同名跨 extension_point 冲突报错,不静默双注册
                for _point, _hooks in self._hooks.items():
                    if _point is not extension_point and any(
                            h.name == name for h in _hooks):
                        logger.error(
                            f"Hook同名跨扩展点冲突拒绝: {name} 已在 {_point.value}")
                        return False
                _hl = self._hooks[extension_point]
                _oldh = [h for h in _hl if h.name == name]
                if not _oldh and len(_hl) >= 512:
                    return False
                if _oldh:
                    hook.enabled = _oldh[0].enabled
                # 构造新表后一次替换,失败路径不改原表
                _new_list = [h for h in _hl if h.name != name] + [hook]
                _new_list.sort(key=lambda h: h.priority, reverse=True)
                self._hooks[extension_point] = _new_list
                if not _oldh:
                    self._extension_metrics.total_hooks += 1
                    self._extension_metrics.active_hooks += 1
                logger.debug(f"Hook registered: {name} ({hook_type.value}) at {extension_point.value}")
                return True
        except Exception as e:
            logger.error(f"Failed to register hook {name}: {e}")
            return False

    def _dependency_status(self, ext):
        """依赖须存在且启用(其扩展点也启用);环依赖拒绝。返回(ok,缺失/禁用列表)。"""
        _by_name = {}
        for _point, _exts in self._extensions.items():
            for _e in _exts:
                _by_name.setdefault(_e.name, (_point, _e))
        _bad = []
        _seen = set()
        _stack = list(ext.dependencies or [])
        while _stack:
            _dep = _stack.pop()
            if _dep == ext.name:
                _bad.append(f"cycle:{_dep}")
                continue
            if _dep in _seen:
                continue
            _seen.add(_dep)
            _found = _by_name.get(_dep)
            if _found is None:
                _bad.append(f"missing:{_dep}")
                continue
            _point, _dep_ext = _found
            if _dep_ext.enabled is not True or not self._extension_point_enabled.get(_point, True):
                _bad.append(f"disabled:{_dep}")
                continue
            _stack.extend(_dep_ext.dependencies or [])
        return (not _bad), _bad

    def execute_extension_point(
        self,
        extension_point: ExtensionPoint,
        *args,
        **kwargs
    ) -> List[Any]:
        """
        执行扩展点

        Args:
            extension_point: 扩展点
            *args: 位置参数
            **kwargs: 关键字参数

        Returns:
            所有扩展的执行结果列表
        """
        results = []
        if getattr(self,'_disposed',False): return results
        with self._lock:
            # 检查扩展点是否启用
            if not self._extension_point_enabled.get(extension_point, True):
                logger.debug(f"Extension point {extension_point.value} is disabled")
                return results

            # 执行前置钩子
            self._execute_hooks(extension_point, HookType.BEFORE, *args, **kwargs)

            # 执行扩展(快照迭代;每扩展执行前复查,中途禁用/注销/disposed即停)
            extensions = list(self._extensions.get(extension_point, []))
            self.last_extension_degraded = []
            for ext in extensions:
                if getattr(self, '_disposed', False):
                    break
                if not self._extension_point_enabled.get(extension_point, True):
                    logger.debug(f"Extension point {extension_point.value} disabled mid-execution")
                    break
                if ext not in self._extensions.get(extension_point, []):
                    continue  # 已注销/被替换,不执行旧对象
                if ext.enabled is not True:
                    continue
                _dep_ok, _dep_bad = self._dependency_status(ext)
                if not _dep_ok:
                    self.last_extension_degraded.append(
                        {'extension': ext.name, 'dependencies': _dep_bad})
                    self.__dict__['skipped_executions'] = \
                        self.__dict__.get('skipped_executions', 0) + 1
                    logger.warning(
                        f"Extension {ext.name} skipped, dependencies unmet: {_dep_bad}")
                    continue

                self._extension_metrics.attempted_executions += 1
                try:
                    start_time = datetime.now()
                    result = ext.handler(*args, **kwargs)
                    # 同步扩展点:生成器消费核结果,协程未await拒绝,失败dict/"false"计失败
                    import inspect as _ins
                    from core.bool_parsing import receipt_ok as _rok
                    if _ins.iscoroutine(result) or _ins.isasyncgen(result):
                        try: result.close()
                        except Exception: pass
                        raise RuntimeError('同步扩展点返回未执行协程,拒绝计成功')
                    if _ins.isgenerator(result):
                        _vals = list(result)
                        if not _vals or any(isinstance(v, (bool, dict, str)) and not _rok(v) for v in _vals):
                            raise RuntimeError('生成器扩展执行结果非成功')
                        result = _vals[-1]
                    elif isinstance(result, (bool, dict, str)) and not _rok(result, payload_ok=True):
                        raise RuntimeError(f'扩展回执非成功: {result!r}')
                    elapsed = (datetime.now() - start_time).total_seconds() * 1000
                    results.append(result)
                    self._extension_metrics.hook_executions += 1
                    self._extension_metrics.succeeded_executions += 1
                    self._extension_metrics.last_execution_time_ms = elapsed
                    logger.debug(f"Extension executed: {ext.name} ({elapsed:.2f}ms)")
                except Exception as e:
                    logger.error(f"Extension execution failed: {ext.name} - {e}")
                    self._extension_metrics.failed_executions += 1

                    # 执行错误钩子
                    self._execute_hooks(
                        extension_point,
                        HookType.ERROR,
                        error=e,
                        extension=ext.name,
                        *args,
                        **kwargs
                    )

            # 执行后置钩子
            self._execute_hooks(
                extension_point,
                HookType.AFTER,
                results=results,
                *args,
                **kwargs
            )

        return results

    def _execute_hooks(
        self,
        extension_point: ExtensionPoint,
        hook_type: HookType,
        *args,
        **kwargs
    ):
        """执行指定类型的钩子"""
        hooks = [
            h for h in list(self._hooks.get(extension_point, []))
            if h.hook_type == hook_type and h.enabled is True
        ]

        for hook in hooks:
            if getattr(self, '_disposed', False):
                break
            if hook not in self._hooks.get(extension_point, []) \
                    or hook.enabled is not True:
                continue  # 中途禁用/注销的钩子不执行
            self._extension_metrics.attempted_executions += 1
            try:
                _r = hook.callback(*args, **kwargs)
                import inspect as _ins
                from core.bool_parsing import receipt_ok as _rok
                if _ins.iscoroutine(_r) or _ins.isasyncgen(_r):
                    try: _r.close()
                    except Exception: pass
                    raise RuntimeError('同步钩子返回未执行协程')
                if _ins.isgenerator(_r):
                    _vals = list(_r)
                    if not _vals or any(isinstance(v, (bool, dict, str)) and not _rok(v) for v in _vals):
                        raise RuntimeError('生成器钩子结果非成功')
                elif isinstance(_r, (bool, dict, str)) and not _rok(_r, payload_ok=True):
                    raise RuntimeError(f'钩子回执非成功: {_r!r}')
                self._extension_metrics.succeeded_executions += 1
                self._extension_metrics.hook_executions += 1
            except Exception as e:
                self._extension_metrics.failed_executions += 1
                logger.error(f"Hook execution failed: {hook.name} - {e}")

    def enable_extension_point(self, extension_point: ExtensionPoint):
        """启用扩展点"""
        with self._lock:
            self._extension_point_enabled[extension_point] = True
            logger.info(f"Extension point enabled: {extension_point.value}")

    def disable_extension_point(self, extension_point: ExtensionPoint):
        """禁用扩展点"""
        with self._lock:
            self._extension_point_enabled[extension_point] = False
            logger.info(f"Extension point disabled: {extension_point.value}")

    def get_extensions(self, extension_point: Optional[ExtensionPoint] = None) -> List[Extension]:
        """获取扩展列表"""
        with self._lock:
            if extension_point:
                import copy as _c; return _c.deepcopy(self._extensions.get(extension_point, []))

            all_extensions = []
            for exts in self._extensions.values():
                all_extensions.extend(exts)
            import copy as _c; return _c.deepcopy(all_extensions)

    def get_hooks(self, extension_point: Optional[ExtensionPoint] = None) -> List[Hook]:
        """获取钩子列表"""
        with self._lock:
            if extension_point:
                import copy as _c; return _c.deepcopy(self._hooks.get(extension_point, []))

            all_hooks = []
            for hooks in self._hooks.values():
                all_hooks.extend(hooks)
            import copy as _c; return _c.deepcopy(all_hooks)

    def unregister_extension(self, name: str, extension_point: ExtensionPoint) -> bool:
        """注销扩展"""
        with self._lock:
            extensions = self._extensions.get(extension_point, [])
            for i, ext in enumerate(extensions):
                if ext.name == name:
                    extensions.pop(i)
                    self._extension_metrics.active_extensions -= 1
                    logger.info(f"Extension unregistered: {name}")
                    return True
            return False

    def unregister_hook(self, name: str, extension_point: ExtensionPoint) -> bool:
        """注销钩子"""
        with self._lock:
            hooks = self._hooks.get(extension_point, [])
            for i, hook in enumerate(hooks):
                if hook.name == name:
                    hooks.pop(i)
                    self._extension_metrics.active_hooks -= 1
                    logger.debug(f"Hook unregistered: {name}")
                    return True
            return False

    def get_extension_metrics(self) -> Dict[str, Any]:
        """获取扩展服务指标"""
        with self._lock:
            return {
                'total_extensions': self._extension_metrics.total_extensions,
                'total_hooks': self._extension_metrics.total_hooks,
                'active_extensions': self._extension_metrics.active_extensions,
                'active_hooks': self._extension_metrics.active_hooks,
                'hook_executions': self._extension_metrics.hook_executions,
                'failed_executions': self._extension_metrics.failed_executions,
                'skipped_executions': self.__dict__.get('skipped_executions', 0),
                'degraded_extensions': list(getattr(self, 'last_extension_degraded', [])),
                'last_execution_time_ms': self._extension_metrics.last_execution_time_ms,
            }

    def dispose(self) -> None:
        try:
            with self._lock:
                self._extensions.clear(); self._hooks.clear()
                # 禁用墓碑保留,不清启用表防默认复活
                for _k in list(self._extension_point_enabled): self._extension_point_enabled[_k]=False
            try: super().dispose()
            except Exception: self._disposed=True; self._initialized=False
            logger.info("ExtensionService disposed successfully")
        except Exception as e:
            self._disposed=True; self._initialized=False
            logger.error(f"Error disposing ExtensionService: {e}")


# 便捷函数
def get_extension_service() -> ExtensionService:
    """获取扩展服务实例"""
    from ..containers import get_service_container
    container = get_service_container()
    return container.resolve(ExtensionService)
