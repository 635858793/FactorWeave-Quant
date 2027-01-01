"""
单例保护机制

用于确保关键组件只有一个实例，避免重复初始化问题。
"""

import threading
from typing import Dict, Any, Type
from loguru import logger


def _snap_equal(a, b) -> bool:
    """单例参数快照比较:NaN与NaN等同,1与True不同(类型敏感)。"""
    import math as _math
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, float) and isinstance(b, float):
        return (_math.isnan(a) and _math.isnan(b)) or a == b
    if isinstance(a, (list, tuple)) or isinstance(b, (list, tuple)):
        return type(a) is type(b) and len(a) == len(b) and all(
            _snap_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) or isinstance(b, dict):
        return isinstance(a, dict) and isinstance(b, dict) and len(a) == len(b) and all(
            k in b and _snap_equal(v, b[k]) for k, v in a.items())
    if isinstance(a, (set, frozenset)) or isinstance(b, (set, frozenset)):
        return type(a) is type(b) and len(a) == len(b) and all(
            any(_snap_equal(x, y) for y in b) for x in a)
    if type(a) is not type(b) and not (isinstance(a, (int, float)) and isinstance(b, (int, float))):
        return False
    try:
        return bool(a == b)
    except Exception:
        return a is b


class SingletonMeta(type):
    """
    线程安全的单例元类

    确保每个类只能有一个实例，防止重复初始化。
    """
    _instances: Dict[Type, Any] = {}
    _instance_args: Dict[Type, Any] = {}
    _lock = threading.Lock()

    def __call__(cls, *args, **kwargs):
        """
        控制实例创建，确保单例
        """
        import copy as _copy
        _snap = (_copy.deepcopy(args), tuple(sorted((k, _copy.deepcopy(v)) for k, v in kwargs.items())))
        with cls._lock:
            if cls not in cls._instances:
                cls._instances[cls] = super().__call__(*args, **kwargs)
                cls._instance_args[cls] = _snap  # 深拷贝快照:活引用改配置不改判定基准
            elif (args or kwargs) and not _snap_equal(cls._instance_args.get(cls), _snap):
                raise RuntimeError(f"{cls.__name__}单例已以不同参数初始化,拒绝静默忽略新配置")
        return cls._instances[cls]

    @classmethod
    def clear_instance(mcs, cls: Type):
        """清除指定类的单例实例（用于测试）"""
        with mcs._lock:
            _old = mcs._instances.pop(cls, None); mcs._instance_args.pop(cls, None)
        if _old is not None:
            for _m in ('cleanup', 'shutdown', 'close', 'stop'):
                _fn = getattr(_old, _m, None)
                if callable(_fn):
                    try:
                        _fn()
                    except Exception as e:
                        logger.warning(f"单例旧实例{_m}失败: {e}")
                    break
            logger.info(f"🗑️ 已清除单例实例: {cls.__name__}")

    @classmethod
    def get_instances(mcs) -> Dict[str, Any]:
        """获取所有单例实例（用于调试）"""
        return {cls.__name__: instance for cls, instance in mcs._instances.items()}


class InitializationTracker:
    """
    初始化跟踪器

    跟踪组件的初始化状态，防止重复初始化。
    """
    _initialized_components: Dict[str, bool] = {}
    _lock = threading.Lock()
    _component_locks: Dict[str, threading.Lock] = {}

    @classmethod
    def component_lock(cls, component_name: str) -> threading.Lock:
        with cls._lock:
            if component_name not in cls._component_locks and len(cls._component_locks) >= 4096:
                raise RuntimeError('初始化跟踪条目超4096上限拒绝新增')
            return cls._component_locks.setdefault(component_name, threading.Lock())

    @classmethod
    def mark_initialized(cls, component_name: str):
        """标记组件为已初始化"""
        with cls._lock:
            cls._initialized_components[component_name] = True
            logger.info(f"组件已标记为已初始化: {component_name}")

    @classmethod
    def is_initialized(cls, component_name: str) -> bool:
        """检查组件是否已初始化"""
        return cls._initialized_components.get(component_name, False)

    @classmethod
    def reset_component(cls, component_name: str):
        """重置组件初始化状态（用于测试）"""
        with cls._lock:
            if component_name in cls._initialized_components:
                del cls._initialized_components[component_name]
                logger.info(f"已重置组件初始化状态: {component_name}")

    @classmethod
    def get_status(cls) -> Dict[str, bool]:
        """获取所有组件的初始化状态"""
        return cls._initialized_components.copy()


def ensure_single_initialization(component_name: str):
    """
    装饰器：确保方法只执行一次

    Args:
        component_name: 组件名称
    """
    def decorator(func):
        def wrapper(*args, **kwargs):
            _key = f"{component_name}#{id(args[0]) if args else 'global'}"
            if args:
                # id复用防护:对象回收时清跟踪,新对象同id不误判已初始化
                try:
                    import weakref as _wr
                    _wr.finalize(args[0], InitializationTracker.reset_component, _key)
                except TypeError:
                    pass
            with InitializationTracker.component_lock(_key):
                if InitializationTracker.is_initialized(_key):
                    logger.warning(f" 组件 {component_name} 已初始化，跳过重复初始化")
                    return None
                result = func(*args, **kwargs)
                # 回执 strict 判定:生成器/协程/{"ok":False}/{"status":"failed"}/
                # {"error":...}/"false" 不标记已初始化,保留可重试;None(void)算成功
                from core.bool_parsing import receipt_ok as _receipt_ok
                if not _receipt_ok(result, none_ok=True, payload_ok=True):
                    logger.error(f"组件初始化失败不标记: {component_name}")
                    return result
                InitializationTracker.mark_initialized(_key)
                return result
        return wrapper
    return decorator


# 示例用法
if __name__ == "__main__":
    # 测试单例保护
    class TestService(metaclass=SingletonMeta):
        def __init__(self, name):
            self.name = name
            print(f"创建 {name}")

    # 创建实例
    service1 = TestService("Service1")
    service2 = TestService("Service2")  # 应该返回同一个实例

    print(f"service1 is service2: {service1 is service2}")
    print(f"实例: {SingletonMeta.get_instances()}")
