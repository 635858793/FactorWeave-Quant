from loguru import logger
#!/usr/bin/env python3
"""
FactorWeave-Quant策略管理系统

统一的策略管理、执行和评估框架
集成数据库存储，使用系统统一组件
"""

import atexit
from typing import Dict, List, Optional, Any, Type

from core.system_adapters import get_config
from core.containers import get_service_container

from .base_strategy import (
    BaseStrategy, StrategySignal, StrategyParameter, StrategyType, SignalType
)
from .strategy_registry import (
    StrategyRegistry, get_strategy_registry, register_strategy
)
from .strategy_engine import (
    StrategyEngine, get_strategy_engine, initialize_strategy_engine
)
from .strategy_factory import (
    StrategyFactory, get_strategy_factory
)
from .parameter_manager import (
    StrategyParameterManager, ParameterValidator, get_parameter_manager
)
from core.performance import get_performance_monitor as get_performance_evaluator
from .lifecycle_manager import (
    StrategyLifecycleManager, get_lifecycle_manager
)
from .strategy_database import (
    StrategyDatabaseManager, get_strategy_database_manager, initialize_strategy_database
)
from .builtin_strategies import *

__version__ = "2.0.0"
__author__ = "FactorWeave 团队"

_managers_initialized = False
logger = logger.bind(module=__name__)


def initialize_strategy_system(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    初始化策略管理系统

    Args:
        config: 系统配置，如果为None则使用默认配置

    Returns:
        初始化的管理器实例字典
    """
    global _managers_initialized

    if _managers_initialized:
        logger.warning("策略系统已经初始化")
        return get_system_managers()

    try:
        logger.info("开始初始化策略管理系统...")

        # 获取配置
        system_config = get_config()
        if config:
            system_config.update(config)

        strategy_config = system_config.get('strategy_system', {})

        # 初始化数据库管理器 - 从ServiceContainer获取DatabaseService
        from core.services.database_service import DatabaseService
        try:
            container = get_service_container()
            database_service = container.try_resolve(DatabaseService)
            if database_service is None:
                raise ValueError("DatabaseService未在ServiceContainer中注册")
        except Exception as e:
            logger.error(f"无法获取DatabaseService: {e}")
            raise

        db_manager = initialize_strategy_database(database_service)
        logger.info("数据库管理器初始化完成")

        # 初始化策略注册器
        registry = get_strategy_registry()
        logger.info("策略注册器初始化完成")

        # 初始化执行引擎
        engine_config = strategy_config.get('engine', {})
        engine = initialize_strategy_engine(
            max_workers=engine_config.get('max_workers'),
            cache_size=engine_config.get('cache_size', 1000),
            cache_ttl=engine_config.get('cache_ttl', 3600)
        )
        logger.info("策略执行引擎初始化完成")

        # 初始化其他管理器
        factory = get_strategy_factory()
        parameter_manager = get_parameter_manager()
        performance_evaluator = get_performance_evaluator()
        lifecycle_manager = get_lifecycle_manager()

        logger.info("所有管理器初始化完成")

        # 自动发现和注册内置策略
        _register_builtin_strategies(registry)

        # 自动发现外部策略
        discovery_config = strategy_config.get('discovery', {})
        if __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(discovery_config.get('auto_discover', True)):
            search_paths = discovery_config.get('paths', ['strategies'])
            discovered_count = registry.auto_discover_strategies(search_paths)
            logger.info(f"自动发现策略: {discovered_count}个")

        _managers_initialized = True

        # 注册清理函数
        atexit.register(shutdown_strategy_system)

        managers = get_system_managers()
        logger.info("策略管理系统初始化完成")

        return managers

    except Exception as e:
        logger.error(f"策略管理系统初始化失败: {e}")
        raise


def get_system_managers() -> Dict[str, Any]:
    """
    获取系统管理器实例

    Returns:
        管理器实例字典
    """
    return {
        'database': get_strategy_database_manager(),
        'registry': get_strategy_registry(),
        'engine': get_strategy_engine(),
        'factory': get_strategy_factory(),
        'parameter_manager': get_parameter_manager(),
        'performance_evaluator': get_performance_evaluator(),
        'lifecycle_manager': get_lifecycle_manager()
    }


def get_system_stats() -> Dict[str, Any]:
    """
    获取系统统计信息

    Returns:
        系统统计信息
    """
    try:
        managers = get_system_managers()

        stats = {
            'version': __version__,
            'initialized': _managers_initialized,
            'registry': managers['registry'].get_registry_stats(),
            'engine': managers['engine'].get_engine_stats(),
            'database': managers['database'].get_database_stats(),
            'factory': managers['factory'].get_factory_stats(),
            'parameter_manager': managers['parameter_manager'].get_manager_stats(),
            'performance_evaluator': managers['performance_evaluator'].get_evaluator_stats(),
            'lifecycle_manager': managers['lifecycle_manager'].get_manager_stats()
        }

        return stats

    except Exception as e:
        logger.error(f"获取系统统计失败: {e}")
        return {'error': str(e)}


def shutdown_strategy_system():
    """关闭策略管理系统"""
    global _managers_initialized

    if not _managers_initialized:
        return

    try:
        logger.info("正在关闭策略管理系统...")

        # 获取管理器
        managers = get_system_managers()

        # 关闭执行引擎
        managers['engine'].shutdown(wait=True)
        logger.info("策略执行引擎已关闭")

        # 关闭生命周期管理器
        managers['lifecycle_manager'].shutdown()
        logger.info("生命周期管理器已关闭")

        # 清理数据库连接
        try:
            managers['database'].cleanup_old_data()
        except Exception as e:
            logger.warning(f"数据库清理失败: {e}")

        _managers_initialized = False
        logger.info("策略管理系统已关闭")

    except Exception as e:
        logger.error(f"关闭策略管理系统失败: {e}")


def _register_builtin_strategies(registry: StrategyRegistry):
    """注册内置策略"""
    try:
        # 内置策略会通过装饰器自动注册
        # 这里只需要确保模块被导入
        from .strategy_registry import process_pending_registrations
        process_pending_registrations()
        builtin_strategies = [
            'MA策略', 'MACD策略', 'RSI策略',
            'KDJ策略', '布林带策略', '形态分析策略'
        ]

        registered_count = 0
        for strategy_name in builtin_strategies:
            if registry.get_strategy_class(strategy_name):
                registered_count += 1

        logger.info(f"内置策略注册完成: {registered_count}个")

    except Exception as e:
        logger.warning(f"注册内置策略失败: {e}")

# 便捷函数


def create_strategy(strategy_name: str, **kwargs) -> Optional[BaseStrategy]:
    """
    创建策略实例

    Args:
        strategy_name: 策略名称
        **kwargs: 策略参数

    Returns:
        策略实例或None
    """
    try:
        factory = get_strategy_factory()
        return factory.create_strategy(strategy_name, **kwargs)
    except Exception as e:
        logger.error(f"创建策略实例失败 {strategy_name}: {e}")
        return None


def execute_strategy(strategy_name: str, data, **kwargs) -> tuple:
    """
    执行策略

    Args:
        strategy_name: 策略名称
        data: 市场数据
        **kwargs: 执行参数

    Returns:
        (信号列表, 执行信息)
    """
    try:
        engine = get_strategy_engine()
        return engine.execute_strategy(strategy_name, data, **kwargs)
    except Exception as e:
        logger.error(f"执行策略失败 {strategy_name}: {e}")
        return [], {'success': False, 'error_message': str(e)}


def list_strategies(category: Optional[str] = None,
                    strategy_type: Optional[StrategyType] = None) -> List[str]:
    """
    列出可用策略

    Args:
        category: 策略分类过滤
        strategy_type: 策略类型过滤

    Returns:
        策略名称列表
    """
    try:
        registry = get_strategy_registry()
        _r = registry.list_strategies(category=category, strategy_type=strategy_type)
        list_strategies.last_error = None
        return _r
    except Exception as e:
        logger.error(f"列出策略失败: {e}")
        list_strategies.last_error = str(e)
        return []


def list_available_strategies() -> List[str]:
    """
    列出所有可用策略（简化版本）

    Returns:
        策略名称列表
    """
    return list_strategies()


def get_strategy_info(strategy_name: str) -> Optional[Dict[str, Any]]:
    """
    获取策略信息

    Args:
        strategy_name: 策略名称

    Returns:
        策略信息字典或None
    """
    try:
        registry = get_strategy_registry()
        return registry.get_strategy_metadata(strategy_name)
    except Exception as e:
        logger.error(f"获取策略信息失败 {strategy_name}: {e}")
        return None


def optimize_strategy_parameters(strategy_name: str, data,
                                 parameter_ranges: Dict[str, Any],
                                 objective_function=None,
                                 **kwargs) -> Dict[str, Any]:
    """
    优化策略参数(迭代212:旧版把策略名当实例且缺 objective_function
    恒 TypeError 失败)。

    Args:
        strategy_name: 已注册策略名称(经 factory 建实例),或
            BaseStrategy 实例直传
        data: 市场数据
        parameter_ranges: {参数名: ParameterRange | (min, max) |
            [候选值...] | {'min_value'/'min', 'max_value'/'max',
            'step', 'values'}}
        objective_function: 必填,签名 (signals, data) -> float
            分数(越大越优);缺失明确报错,不假装优化过
        **kwargs: method(grid_search/random_search/bayesian/
            genetic/particle_swarm 或枚举)、max_evaluations、
            parallel、strategy_kwargs(factory 建实例参数)

    Returns:
        dict: success/best_parameters/best_score/total_evaluations/
        failed_combinations/partial/error_message
    """
    try:
        if objective_function is None:
            objective_function = kwargs.pop('objective_function', None)
        if not callable(objective_function):
            return {'success': False,
                    'error': 'objective_function_required',
                    'error_message': 'objective_function 必填: '
                                     '(signals, data) -> float 分数函数'}
        _unknown = set(kwargs) - {'method', 'max_evaluations',
                                  'parallel', 'strategy_kwargs'}
        if _unknown:
            return {'success': False,
                    'error': 'unknown_kwargs',
                    'error_message': f'未知优化参数拒绝假应用: '
                                     f'{sorted(_unknown)}'}
        if not isinstance(parameter_ranges, dict) or not parameter_ranges:
            return {'success': False, 'error': 'invalid_parameter_ranges',
                    'error_message': 'parameter_ranges 须非空 dict'}
        from .parameter_manager import (
            ParameterRange, ParameterOptimizationMethod)
        import math as _m_spec

        def _invalid_range(_name, _why):
            return {'success': False,
                    'error': 'invalid_parameter_range',
                    'error_message': f'参数 {_name} 范围非法: {_why}'}

        def _spec_num(_v):
            """有限数值归一(float),bool/字符串/NaN/inf 返回 None。"""
            if isinstance(_v, bool):
                return None
            import numbers as _nums_spec
            from decimal import Decimal as _Dec_spec
            if isinstance(_v, (_nums_spec.Real, _Dec_spec)) or (
                    type(_v).__module__.startswith('numpy')
                    and type(_v).__name__ in (
                        'float16', 'float32', 'float64', 'int8',
                        'int16', 'int32', 'int64', 'uint8', 'uint16',
                        'uint32', 'uint64')):
                try:
                    _f = float(_v)
                except (TypeError, ValueError, OverflowError):
                    return None
                return _f if _m_spec.isfinite(_f) else None
            return None

        def _check_range(_name, _lo, _hi, _step, _vals):
            """返回错误说明或 None;values 须数值有限不重复且在界内。"""
            if _step is not None:
                _sf = _spec_num(_step)
                if _sf is None or _sf <= 0:
                    return f'step 须正有限数值: {_step!r}'
            _lof = _spec_num(_lo) if _lo is not None else None
            _hif = _spec_num(_hi) if _hi is not None else None
            if _lo is not None and _lof is None:
                return f'min 须有限数值: {_lo!r}'
            if _hi is not None and _hif is None:
                return f'max 须有限数值: {_hi!r}'
            if _lof is not None and _hif is not None and _lof > _hif:
                return f'min>max: {_lo!r}>{_hi!r}'
            if _vals is not None:
                if isinstance(_vals, (str, bytes)) or not isinstance(
                        _vals, (list, tuple)) or not _vals:
                    return f'values 须非空数值列表: {_vals!r}'
                _vf = [_spec_num(_v) for _v in _vals]
                if any(_v is None for _v in _vf):
                    return f'values 含非有限/非数值: {_vals!r}'
                if len(set(_vf)) != len(_vf):
                    return f'values 重复: {_vals!r}'
                if _lof is not None and min(_vf) < _lof:
                    return f'values 小于 min: {_vals!r}'
                if _hif is not None and max(_vf) > _hif:
                    return f'values 大于 max: {_vals!r}'
            elif _lof is None or _hif is None:
                return '无 values 时 min/max 必填'
            return None

        _ranges = {}
        for _raw_name, _spec in parameter_ranges.items():
            if not isinstance(_raw_name, str) \
                    or not _raw_name.strip():
                return _invalid_range(_raw_name, '参数名须非空字符串')
            _name = _raw_name.strip()
            if _name in _ranges:
                return _invalid_range(
                    _raw_name, '参数名 strip 后与已有参数冲突')
            if isinstance(_spec, ParameterRange):
                _err = _check_range(_name, _spec.min_value,
                                    _spec.max_value, _spec.step,
                                    _spec.values)
                if _err is None and _spec.distribution not in (
                        'uniform', 'normal', 'log_uniform'):
                    _err = f'distribution 未知: {_spec.distribution!r}'
                if _err is not None:
                    return _invalid_range(_name, _err)
                _ranges[_name] = _spec
            elif isinstance(_spec, dict):
                # iter220:spec 键白名单,未知键不得静默忽略假应用;
                # min/min_value、max/max_value 别名冲突不得静默
                # 取首值,等值/一侧 None 才兼容
                _spec_keys = {'values', 'min_value', 'min',
                              'max_value', 'max', 'step'}
                _unknown_spec = set(_spec) - _spec_keys
                if _unknown_spec:
                    return _invalid_range(
                        _name, f'未知 spec 键: '
                               f'{sorted(map(str, _unknown_spec))}')
                _bounds = {}
                for _canon, _aliases in (
                        ('min', ('min_value', 'min')),
                        ('max', ('max_value', 'max'))):
                    _present = [_spec[_a] for _a in _aliases
                                if _a in _spec
                                and _spec[_a] is not None]
                    _nums = [_spec_num(_v) for _v in _present]
                    if any(_v is None for _v in _nums):
                        return _invalid_range(
                            _name, f'{_canon} 别名须有限数值: '
                                   f'{_present!r}')
                    if len(set(_nums)) > 1:
                        return _invalid_range(
                            _name, f'{_canon} 别名冲突: {_present!r}')
                    _bounds[_canon] = _present[0] if _present else None
                _vals = _spec.get('values')
                _lo, _hi = _bounds['min'], _bounds['max']
                _err = _check_range(_name, _lo, _hi,
                                    _spec.get('step'), _vals)
                if _err is not None:
                    return _invalid_range(_name, _err)
                if _vals is not None and (_lo is None or _hi is None):
                    _lo = min(_vals) if _lo is None else _lo
                    _hi = max(_vals) if _hi is None else _hi
                _ranges[_name] = ParameterRange(
                    min_value=_lo, max_value=_hi,
                    step=_spec.get('step'), values=_vals)
            elif isinstance(_spec, (list, tuple)) and len(_spec) == 2 \
                    and all(_spec_num(_v) is not None for _v in _spec):
                _err = _check_range(_name, _spec[0], _spec[1],
                                    None, None)
                if _err is not None:
                    return _invalid_range(_name, _err)
                _ranges[_name] = ParameterRange(
                    min_value=_spec[0], max_value=_spec[1])
            elif isinstance(_spec, (list, tuple)) and len(_spec) > 2:
                _err = _check_range(_name, None, None, None,
                                    list(_spec))
                if _err is not None:
                    return _invalid_range(_name, _err)
                _ranges[_name] = ParameterRange(
                    min_value=min(_spec), max_value=max(_spec),
                    values=list(_spec))
            else:
                return {'success': False,
                        'error': 'invalid_parameter_range',
                        'error_message': f'参数 {_name} 范围形态非法: '
                                         f'{_spec!r}'}
        _method = kwargs.get('method',
                             ParameterOptimizationMethod.GRID_SEARCH)
        if isinstance(_method, str):
            try:
                _method = ParameterOptimizationMethod(_method)
            except ValueError:
                return {'success': False, 'error': 'invalid_method',
                        'error_message': f'未知优化方法: {_method!r}'}
        if isinstance(strategy_name, BaseStrategy):
            _strategy = strategy_name
            _label = strategy_name.name
        else:
            _strategy = create_strategy(
                strategy_name, **(kwargs.get('strategy_kwargs') or {}))
            _label = strategy_name
            if _strategy is None:
                return {'success': False, 'error': 'unknown_strategy',
                        'error_message': f'策略未注册或创建失败: '
                                         f'{strategy_name!r}'}
        parameter_manager = get_parameter_manager()
        _result = parameter_manager.optimize_parameters(
            _strategy, data, _ranges, objective_function,
            method=_method,
            max_evaluations=kwargs.get('max_evaluations', 100),
            parallel=kwargs.get('parallel', True))
        import math as _m_opt
        _best_score = _result.best_score
        _success = bool(_result.best_parameters) \
            and _result.error is None \
            and isinstance(_best_score, (int, float)) \
            and _m_opt.isfinite(float(_best_score))
        return {'success': _success,
                'strategy_name': _label,
                'best_parameters': dict(_result.best_parameters or {}),
                'best_score': (float(_best_score) if _success else None),
                'total_evaluations': _result.total_evaluations,
                'failed_combinations': _result.failed_combinations,
                'partial': bool(_result.partial),
                'error_message': _result.error}
    except Exception as e:
        logger.error(f"参数优化失败 {strategy_name}: {e}")
        return {'success': False, 'error_message': str(e)}


def evaluate_strategy_performance(strategy_name: str, signals: List[StrategySignal],
                                  data, **kwargs) -> Dict[str, Any]:
    """
    评估策略性能

    Args:
        strategy_name: 策略名称
        signals: 策略信号
        data: 市场数据
        **kwargs: 评估参数

    Returns:
        性能评估结果
    """
    try:
        evaluator = get_performance_evaluator()
        metrics = evaluator.evaluate_strategy_performance(
            signals, data, **kwargs)
        result = metrics.to_dict()
        result['strategy_name'] = strategy_name
        from core.bool_parsing import strict_bool as _sb
        result['success'] = _sb(result.get('assessed')) and not _sb(result.get('degraded'))
        return result
    except Exception as e:
        logger.error(f"性能评估失败 {strategy_name}: {e}")
        return {'success': False, 'error_message': str(e), 'strategy_name': strategy_name}


# 导出的公共接口
__all__ = [
    # 核心类
    'BaseStrategy', 'StrategySignal', 'StrategyParameter', 'StrategyType', 'SignalType',
    'StrategyRegistry', 'StrategyEngine', 'StrategyFactory',
    'StrategyParameterManager', 'ParameterValidator',
    'StrategyLifecycleManager', 'StrategyDatabaseManager',

    # 装饰器
    'register_strategy',

    # 管理器获取函数
    'get_strategy_registry', 'get_strategy_engine', 'get_strategy_factory',
    'get_parameter_manager', 'get_performance_evaluator', 'get_lifecycle_manager',
    'get_strategy_database_manager',

    # 系统管理函数
    'initialize_strategy_system', 'get_system_managers', 'get_system_stats',
    'shutdown_strategy_system',

    # 便捷函数
    'create_strategy', 'execute_strategy', 'list_strategies', 'get_strategy_info',
    'optimize_strategy_parameters', 'evaluate_strategy_performance',

    # 版本信息
    '__version__', '__author__'
]
