"""
自动JIT装饰器模块
提供自动JIT优化功能，支持装饰器和自动发现机制
"""

import functools
import inspect
import time
import threading
from typing import Callable, Any, Dict, List, Optional, Tuple
from numba import njit
import numpy as np
from loguru import logger


class AutoJIT:
    """自动JIT优化装饰器类
    
    提供@auto_jit装饰器，自动为函数添加JIT优化功能
    支持运行时切换JIT优化，自动收集性能统计
    """
    
    _instance = None
    _lock = threading.Lock()
    
    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance
    
    def __init__(self):
        if self._initialized:
            return
            
        self._initialized = True
        self._jit_enabled = True
        self._jit_functions: Dict[str, Dict] = {}
        self._performance_stats: Dict[str, Dict] = {}
        self._lock = threading.Lock()
        
        logger.info("AutoJIT装饰器系统已初始化")
    
    def enable_jit(self):
        """启用JIT优化"""
        with self._lock:
            self._jit_enabled = True
            logger.info("AutoJIT优化已启用")
    
    def disable_jit(self):
        """禁用JIT优化"""
        with self._lock:
            self._jit_enabled = False
            logger.info("AutoJIT优化已禁用")
    
    def is_jit_enabled(self) -> bool:
        """检查JIT优化是否启用"""
        with self._lock:
            return self._jit_enabled
    
    def register_function(self, name: str, original_func: Callable, jit_func: Callable,
                          description: str = "", category: str = "general",
                          replace: bool = False):
        """注册JIT函数(iter216):同名同原函数异JIT/异描述默认拒绝
        静默覆盖,显式 replace=True 才换且统计双表同步清零;完全
        相同重注册幂等保计数;同名异原函数仍消歧新名不串扰。
        description须字符串、category须非空字符串。"""
        for _f in (original_func, jit_func):
            _u = _f
            while hasattr(_u, 'func'):
                _u = _u.func
            if not callable(_f) or inspect.iscoroutinefunction(_u) \
                    or inspect.isasyncgenfunction(_u) \
                    or inspect.isgeneratorfunction(_u):
                raise TypeError('AutoJIT注册须同步callable,async/生成器拒绝')
        if not isinstance(name, str) or not name.strip() \
                or len(name.strip()) > 512:
            raise ValueError('AutoJIT函数名须非空字符串')
        name = name.strip()
        if not isinstance(description, str) or len(description) > 1024:
            raise ValueError('AutoJIT description须字符串且≤1024')
        if not isinstance(category, str) or not category.strip() \
                or len(category.strip()) > 128:
            raise ValueError('AutoJIT category须非空字符串')
        category = category.strip()
        from core.bool_parsing import strict_bool as _sb_rf, \
            is_valid_bool_value as _ivb_rf
        if not _ivb_rf(replace):
            raise ValueError(f'replace须合法bool: {replace!r}')
        replace = _sb_rf(replace)
        with self._lock:
            _existing = self._jit_functions.get(name)
            if _existing is not None \
                    and _existing.get('original') is original_func:
                if _existing.get('jit') is jit_func \
                        and _existing.get('description') == description \
                        and _existing.get('category') == category:
                    return name  # 幂等:保 token 与双表计数
                if not replace:
                    raise ValueError(
                        f'AutoJIT同名异实现拒绝静默覆盖: {name}'
                        '(显式replace=True才换)')
            elif _existing is not None and not replace:
                # 裸名串扰防护:同名不同原函数消歧注册,不覆盖旧表
                _qual = f"{getattr(original_func, '__module__', '?')}." \
                        f"{getattr(original_func, '__qualname__', name)}"
                _base = f"{name}@{_qual}"
                name = _base
                _n = 2
                while name in self._jit_functions and \
                        self._jit_functions[name].get('original') is not original_func:
                    name = f"{_base}#{_n}"
                    _n += 1
                _existing = self._jit_functions.get(name)
                if _existing is not None:
                    if _existing.get('jit') is jit_func \
                            and _existing.get('description') == description \
                            and _existing.get('category') == category:
                        return name
                    raise ValueError(
                        f'AutoJIT同名异实现拒绝静默覆盖: {name}'
                        '(显式replace=True才换)')
            if name not in self._jit_functions and len(self._jit_functions) >= 512:
                raise ValueError('AutoJIT注册表超512上限拒绝注册')
            self._jit_functions[name] = {
                '_token': object(),
                'original': original_func,
                'jit': jit_func,
                'description': description,
                'category': category,
                'call_count': 0,
                'total_time': 0.0,
                'jit_time': 0.0,
                'original_time': 0.0
            }
            # 统计双表一致:新注册/replace 均清零 performance_stats,
            # 不再 entry 计数归零而 stats 保留旧账
            self._performance_stats[name] = {
                'calls': 0,
                'jit_calls': 0,
                'original_calls': 0,
                'total_time': 0.0,
                'jit_time': 0.0,
                'original_time': 0.0,
                'last_call_time': None
            }
            logger.info(f"已注册JIT函数: {name} ({category})")
            return name

    def unregister_function(self,name):
        if isinstance(name, str):
            name = name.strip()
        with self._lock:
            existed=name in self._jit_functions
            self._jit_functions.pop(name,None); self._performance_stats.pop(name,None)
            return existed
    def get_function(self, name: str) -> Optional[Callable]:
        """获取函数（自动选择JIT或原始版本）
        
        Args:
            name: 函数名称
            
        Returns:
            函数，如果不存在则返回None
        """
        if isinstance(name, str):
            name = name.strip()
        with self._lock:
            if name not in self._jit_functions:
                return None
            
            if self._jit_enabled:
                return self._jit_functions[name]['jit']
            else:
                return self._jit_functions[name]['original']
    
    def get_all_functions(self) -> Dict[str, Dict]:
        """获取所有注册的函数"""
        with self._lock:
            return __import__('copy').deepcopy(self._jit_functions)  # 内层dict隔离防换函数引用
    
    def get_performance_stats(self) -> Dict[str, Dict]:
        """获取性能统计信息"""
        with self._lock:
            return __import__('copy').deepcopy(self._performance_stats)
    
    def record_call(self, name: str, is_jit: bool, execution_time: float):
        """记录函数调用
        
        Args:
            name: 函数名称
            is_jit: 是否使用JIT版本
            execution_time: 执行时间
        """
        import math as _m
        if isinstance(execution_time, bool) or not isinstance(execution_time, (int, float)) \
                or not _m.isfinite(execution_time) or execution_time < 0:
            return
        from core.bool_parsing import strict_bool as _sb
        try:
            is_jit = _sb(is_jit)
        except Exception:
            return
        if isinstance(name, str):
            name = name.strip()
        with self._lock:
            if name not in self._performance_stats:
                return
            stats = self._performance_stats[name]
            stats['calls'] += 1
            _entry = self._jit_functions.get(name)
            if _entry is not None:
                _entry['call_count'] = stats['calls']
                _entry['total_time'] = stats['total_time'] + execution_time
                _entry['jit_time'] = stats['jit_time'] + (
                    execution_time if is_jit else 0.0)
                _entry['original_time'] = stats['original_time'] + (
                    0.0 if is_jit else execution_time)
            stats['total_time'] += execution_time
            stats['last_call_time'] = time.time()
            
            if is_jit:
                stats['jit_calls'] += 1
                stats['jit_time'] += execution_time
            else:
                stats['original_calls'] += 1
                stats['original_time'] += execution_time
    
    def get_summary(self) -> Dict[str, Any]:
        """获取JIT使用摘要"""
        with self._lock:
            total_calls = sum(s['calls'] for s in self._performance_stats.values())
            total_jit_calls = sum(s['jit_calls'] for s in self._performance_stats.values())
            total_original_calls = sum(s['original_calls'] for s in self._performance_stats.values())
            
            jit_usage_rate = (total_jit_calls / total_calls * 100) if total_calls > 0 else 0
            
            return {
                'total_functions': len(self._jit_functions),
                'total_calls': total_calls,
                'jit_calls': total_jit_calls,
                'original_calls': total_original_calls,
                'jit_usage_rate': jit_usage_rate,
                'jit_enabled': self._jit_enabled
            }


# 全局AutoJIT实例
auto_jit_instance = AutoJIT()


def auto_jit(
    name: Optional[str] = None,
    description: str = "",
    category: str = "general",
    cache: bool = True,
    fastmath: bool = True,
    parallel: bool = False,
    replace: bool = False
):
    """自动JIT优化装饰器
    
    使用方法:
        @auto_jit()
        def my_function(x, y):
            return x + y
        
        @auto_jit(name="my_func", description="My function", category="math")
        def my_function(x, y):
            return x + y
    
    Args:
        name: 函数名称（可选，默认使用函数名）
        description: 函数描述
        category: 函数分类
        cache: 是否启用Numba缓存
        fastmath: 是否启用快速数学运算
        parallel: 是否启用并行计算
    
    Returns:
        装饰后的函数
    """
    from core.bool_parsing import strict_bool as _sbj, is_valid_bool_value as _ivj
    for _bn,_bv in (('cache',cache),('fastmath',fastmath),('parallel',parallel)):
        if not _ivj(_bv): raise ValueError(f'auto_jit {_bn}须bool拒绝字符串真值: {_bv!r}')
    cache, fastmath, parallel = _sbj(cache), _sbj(fastmath), _sbj(parallel)
    def decorator(func: Callable) -> Callable:
        import inspect as _ins
        _fn = func
        while hasattr(_fn, 'func'):
            _fn = _fn.func
        if _ins.iscoroutinefunction(_fn) or _ins.isasyncgenfunction(_fn) \
                or _ins.isgeneratorfunction(_fn):
            raise TypeError('auto_jit不支持async/生成器函数(提前计成功假账)')
        # 获取函数名称
        func_name = name if name is not None else f"{func.__module__}.{func.__qualname__}"
        
        # 创建JIT版本
        try:
            jit_func = njit(cache=cache, fastmath=fastmath, parallel=parallel)(func)
            jit_created = True
        except Exception as e:
            logger.warning(f"无法为函数 {func_name} 创建JIT版本: {e}")
            jit_func = func
            jit_created = False
        
        # 注册函数
        func_name = auto_jit_instance.register_function(
            name=func_name,
            original_func=func,
            jit_func=jit_func,
            description=description,
            category=category,
            replace=replace
        )
        
        _reg_token = None
        with auto_jit_instance._lock:
            _entry = auto_jit_instance._jit_functions.get(func_name)
            _reg_token = _entry.get('_token') if _entry else None

        # 创建包装函数
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            # 注销后同名重注册不得劫持旧wrapper执行新函数体
            with auto_jit_instance._lock:
                _cur = auto_jit_instance._jit_functions.get(func_name)
                if _cur is None or _cur.get('_token') is not _reg_token:
                    raise RuntimeError(f'JIT函数已注销/被替换,拒绝执行: {func_name}')
            selected_func = auto_jit_instance.get_function(func_name)
            if selected_func is None:
                raise RuntimeError(f'JIT函数已注销,拒绝执行: {func_name}')
            
            # 执行函数并记录性能
            start_time = time.time()
            try:
                result = selected_func(*args, **kwargs)
                if inspect.isawaitable(result) \
                        or hasattr(result, '__next__') \
                        or hasattr(result, '__anext__'):
                    _close = getattr(result, 'close', None)
                    if callable(_close):
                        try:
                            _close()
                        except Exception:
                            pass
                    raise TypeError(
                        'auto_jit函数返回生成器/协程未执行,拒绝提前计成功')
                execution_time = time.time() - start_time
                
                # 记录调用
                is_jit = (selected_func == jit_func) and jit_created
                auto_jit_instance.record_call(func_name, is_jit, execution_time)
                
                return result
            except Exception as e:
                logger.error(f"函数 {func_name} 执行失败: {e}")
                raise
        
        # 添加元数据
        wrapper._auto_jit_info = {
            'name': func_name,
            'description': description,
            'category': category,
            'jit_created': jit_created
        }
        
        return wrapper
    
    return decorator


def auto_jit_array(
    name: Optional[str] = None,
    description: str = "",
    category: str = "array",
    cache: bool = True,
    fastmath: bool = True,
    parallel: bool = True,
    replace: bool = False
):
    """自动JIT优化装饰器（数组操作专用）
    
    专门用于处理NumPy数组操作的JIT优化装饰器
    默认启用并行计算
    
    Args:
        name: 函数名称（可选，默认使用函数名）
        description: 函数描述
        category: 函数分类
        cache: 是否启用Numba缓存
        fastmath: 是否启用快速数学运算
        parallel: 是否启用并行计算
    
    Returns:
        装饰后的函数
    """
    return auto_jit(
        name=name,
        description=description,
        category=category,
        cache=cache,
        fastmath=fastmath,
        parallel=parallel,
        replace=replace
    )


def auto_jit_loop(
    name: Optional[str] = None,
    description: str = "",
    category: str = "loop",
    cache: bool = True,
    fastmath: bool = True,
    parallel: bool = False,
    replace: bool = False
):
    """自动JIT优化装饰器（循环密集型专用）
    
    专门用于处理循环密集型操作的JIT优化装饰器
    
    Args:
        name: 函数名称（可选，默认使用函数名）
        description: 函数描述
        category: 函数分类
        cache: 是否启用Numba缓存
        fastmath: 是否启用快速数学运算
        parallel: 是否启用并行计算
    
    Returns:
        装饰后的函数
    """
    return auto_jit(
        name=name,
        description=description,
        category=category,
        cache=cache,
        fastmath=fastmath,
        parallel=parallel,
        replace=replace
    )


def discover_and_register(module_name: str, pattern: str = "calculate_") -> List[str]:
    """自动发现并注册模块中的函数
    
    Args:
        module_name: 模块名称
        pattern: 函数名匹配模式
    
    Returns:
        注册的函数名称列表
    """
    import importlib
    
    registered = []
    
    try:
        module = importlib.import_module(module_name)
        
        # 遍历模块中的所有函数
        for name, obj in inspect.getmembers(module, inspect.isfunction):
            if getattr(obj,'__module__',None)!=module_name: continue
            # 检查函数名是否匹配模式
            if str(pattern).lower() in name.lower():
                # 检查函数是否已经有auto_jit装饰器
                if hasattr(obj, '_auto_jit_info'):
                    logger.info(f"函数 {name} 已有auto_jit装饰器，跳过")
                    continue
                
                # 尝试创建JIT版本
                try:
                    # 自动添加装饰器
                    decorated_func = auto_jit(name=f"{module_name}.{name}", category="auto_discovered")(obj)
                    
                    # 替换模块中的函数
                    setattr(module, name, decorated_func)
                    
                    registered.append(name)
                    logger.info(f"自动发现并注册函数: {name}")
                except Exception as e:
                    logger.warning(f"无法为函数 {name} 创建JIT版本: {e}")
    
    except ImportError as e:
        logger.error(f"无法导入模块 {module_name}: {e}")
    
    return registered


def get_auto_jit_summary() -> Dict[str, Any]:
    """获取AutoJIT系统摘要"""
    return auto_jit_instance.get_summary()


def get_auto_jit_functions() -> Dict[str, Dict]:
    """获取所有AutoJIT函数"""
    return auto_jit_instance.get_all_functions()


def get_auto_jit_stats() -> Dict[str, Dict]:
    """获取AutoJIT性能统计"""
    return auto_jit_instance.get_performance_stats()


def enable_auto_jit():
    """启用AutoJIT优化"""
    auto_jit_instance.enable_jit()


def disable_auto_jit():
    """禁用AutoJIT优化"""
    auto_jit_instance.disable_jit()


def is_auto_jit_enabled() -> bool:
    """检查AutoJIT优化是否启用"""
    return auto_jit_instance.is_jit_enabled()
