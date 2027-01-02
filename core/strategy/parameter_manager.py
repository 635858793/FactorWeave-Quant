from loguru import logger
"""
策略参数管理器 - 高性能参数验证、优化和管理

提供参数验证、优化建议、批量管理等功能，注重性能和准确性
"""

import copy
import pandas as pd
import numpy as np
from typing import Dict, List, Any, Optional, Union, Tuple, Callable
from datetime import datetime
import json
import threading
from pathlib import Path
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
import warnings

from scipy.optimize import differential_evolution

from .base_strategy import BaseStrategy, StrategyParameter

class ParameterOptimizationMethod(Enum):
    """参数优化方法"""
    GRID_SEARCH = "grid_search"          # 网格搜索
    RANDOM_SEARCH = "random_search"      # 随机搜索
    BAYESIAN = "bayesian"                # 贝叶斯优化
    GENETIC = "genetic"                  # 遗传算法
    PARTICLE_SWARM = "particle_swarm"    # 粒子群优化

@dataclass
class ParameterRange:
    """参数范围定义"""
    min_value: Union[int, float]
    max_value: Union[int, float]
    step: Optional[Union[int, float]] = None
    values: Optional[List[Any]] = None
    distribution: str = "uniform"  # uniform, normal, log_uniform

    def __post_init__(self):
        if self.values is not None:
            if isinstance(self.values, (str, bytes)) \
                    or not isinstance(self.values, (list, tuple)):
                raise ValueError(
                    f'ParameterRange values须list/tuple: {type(self.values).__name__}')
            if len(self.values) == 0:
                # 空候选集不得静默回退min/max网格冒充已指定候选
                raise ValueError('ParameterRange values不能为空')
            self.values = copy.deepcopy(list(self.values))

    def generate_values(self, count: int = 10, deterministic: bool = False) -> List[Any]:
        """生成参数值列表; 范围非有限/倒置抛错不生成NaN参数"""
        for _b in (self.min_value, self.max_value, self.step):
            if _b is not None and (isinstance(_b,bool) or not isinstance(_b,(int,float)) or _b!=_b or abs(_b)==float('inf')):
                raise ValueError('ParameterRange bound nonfinite')
        if self.min_value is not None and self.max_value is not None and self.min_value > self.max_value:
            raise ValueError('ParameterRange min>max')
        if self.values is not None and len(self.values) == 0:
            raise ValueError('ParameterRange values不能为空')
        if not self.values and (self.min_value is None or self.max_value is None):
            raise ValueError('ParameterRange无values时min/max必填有限数值')
        if isinstance(count,bool) or not isinstance(count,int) or count<1 or count>100000: raise ValueError('count无效')
        from core.bool_parsing import strict_bool as _sb
        if not isinstance(deterministic,bool):
            if isinstance(deterministic,str) and deterministic.strip().lower() in ('true','false','1','0'):
                deterministic=_sb(deterministic)
            else: raise ValueError('deterministic须bool')
        if self.step is not None and self.step<=0: raise ValueError('step须为正')
        if self.values:
            import copy as _c, math as _m
            if any(isinstance(v,(int,float)) and not isinstance(v,bool) and not _m.isfinite(v) for v in self.values):
                raise ValueError('ParameterRange values含非有限值')
            for v in self.values:
                if isinstance(v,bool) or not isinstance(v,(int,float)):
                    raise ValueError(f'ParameterRange values类型非法: {v!r}')
                if isinstance(v,(int,float)) and self.min_value is not None and self.max_value is not None and not (self.min_value<=v<=self.max_value):
                    raise ValueError(f'ParameterRange values域外: {v!r}')
            if len(set(map(repr,self.values)))!=len(self.values):
                raise ValueError('ParameterRange values重复')
            vals=self.values
            if len(vals)<=count: return _c.deepcopy(vals)
            if not deterministic:
                import random as _r
                return _c.deepcopy([_r.choice(vals) for _ in range(count)])
            step=len(vals)/count
            return _c.deepcopy([vals[int(i*step)] for i in range(count)])

        if self.distribution == "uniform":
            if deterministic:
                # 网格搜索须确定性含端点,无种子随机抽点名实不符不可复现
                if self.min_value is None or self.max_value is None:
                    raise ValueError('uniform要求min/max')
                if count == 1:
                    _vals = [self.min_value]
                elif isinstance(self.min_value, int) and isinstance(self.max_value, int):
                    _vals = sorted({int(round(self.min_value + (self.max_value - self.min_value) * i / (count - 1))) for i in range(count)})
                else:
                    _vals = [self.min_value + (self.max_value - self.min_value) * i / (count - 1) for i in range(count)]
                if self.step:
                    _vals = [min(self.max_value, self.min_value + round((v - self.min_value) / self.step) * self.step) for v in _vals]
                    _vals = list(dict.fromkeys(_vals))
                return _vals
            if isinstance(self.min_value, int) and isinstance(self.max_value, int):
                _vals = list(np.random.randint(self.min_value, self.max_value + 1, count))
            else:
                _vals = list(np.random.uniform(self.min_value, self.max_value, count))
            if self.step:
                _vals = [min(self.max_value, self.min_value + round((v - self.min_value) / self.step) * self.step) for v in _vals]
            return _vals
        elif self.distribution == "normal":
            if self.min_value==self.max_value:
                return [self.min_value]*count
            mean = (self.min_value + self.max_value) / 2
            std = (self.max_value - self.min_value) / 6
            if deterministic:
                from scipy.stats import norm as _norm
                _qs = [(i+0.5)/count for i in range(count)]
                return list(np.clip(_norm.ppf(_qs, mean, std), self.min_value, self.max_value))
            values = np.random.normal(mean, std, count)
            return list(np.clip(values, self.min_value, self.max_value))
        elif self.distribution == "log_uniform":
            if self.min_value is None or self.max_value is None or self.min_value<=0 or self.max_value<=0:
                raise ValueError('log_uniform要求min/max为正')
            log_min = np.log(self.min_value)
            log_max = np.log(self.max_value)
            if deterministic:
                log_values = np.linspace(log_min, log_max, count) if count>1 else np.array([log_min])
            else:
                log_values = np.random.uniform(log_min, log_max, count)
            return list(np.exp(log_values))

        raise ValueError(f'未知distribution拒绝静默空: {self.distribution!r}')

@dataclass
class ParameterOptimizationResult:
    """参数优化结果"""
    best_parameters: Dict[str, Any]
    best_score: float
    optimization_history: List[Dict[str, Any]] = field(default_factory=list)
    total_evaluations: int = 0
    optimization_time: float = 0.0
    convergence_info: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None  # 故障原因(迭代102: 不与无最优混同)
    failed_combinations: int = 0
    total_combinations: int = 0
    partial: bool = False

class ParameterValidator:
    """高性能参数验证器"""

    def __init__(self):
        """初始化验证器"""
        self._validation_cache: Dict[str, bool] = {}
        self._cache_lock = threading.RLock()
        self._validation_stats = {
            'total_validations': 0,
            'cache_hits': 0,
            'validation_errors': 0
        }

    def validate_parameter(self, param: StrategyParameter, value: Any,
                           use_cache: bool = True) -> Tuple[bool, str]:
        """验证单个参数

        Args:
            param: 参数定义
            value: 参数值
            use_cache: 是否使用缓存

        Returns:
            (是否有效, 错误信息)
        """
        from core.bool_parsing import strict_bool as _sb
        use_cache = _sb(use_cache)
        cache_key = None
        if use_cache:
            cache_key = self._generate_cache_key(param, value)
            with self._cache_lock:
                if cache_key and cache_key in self._validation_cache:
                    self._validation_stats['cache_hits'] += 1
                    _v = self._validation_cache[cache_key]
                    return _v if isinstance(_v, tuple) else (_v, "")

        self._validation_stats['total_validations'] += 1

        try:
            # 基本类型检查
            if not self._validate_type(param, value):
                error_msg = f"Type mismatch: expected {param.param_type.__name__}, got {type(value).__name__}"
                self._cache_result(cache_key, False, use_cache, error_msg)
                return False, error_msg

            # 范围检查
            if not self._validate_range(param, value):
                error_msg = f"Value {value} out of range [{param.min_value}, {param.max_value}]"
                self._cache_result(cache_key, False, use_cache, error_msg)
                return False, error_msg

            # 选择检查
            if not self._validate_choices(param, value):
                error_msg = f"Value {value} not in allowed choices {param.choices}"
                self._cache_result(cache_key, False, use_cache, error_msg)
                return False, error_msg

            # 自定义验证
            if not self._validate_custom(param, value):
                error_msg = f"Custom validation failed for value {value}"
                self._cache_result(cache_key, False, use_cache, error_msg)
                return False, error_msg

            self._cache_result(cache_key, True, use_cache)
            return True, ""

        except Exception as e:
            self._validation_stats['validation_errors'] += 1
            error_msg = f"Validation error: {str(e)}"
            # 异常结果不缓存,防瞬时故障毒化后续校验
            return False, error_msg

    def validate_parameters_batch(self, parameters: Dict[str, StrategyParameter],
                                  values: Dict[str, Any]) -> Tuple[bool, Dict[str, str]]:
        """批量验证参数"""
        errors = {}
        for _k in values:
            if _k not in parameters:
                errors[_k] = f"Unknown parameter '{_k}'"
        for param_name, param in parameters.items():
            if param_name in values:
                valid, error = self.validate_parameter(
                    param, values[param_name])
                if not valid:
                    errors[param_name] = error
            elif param.required:
                errors[param_name] = f"Required parameter '{param_name}' is missing"

        return len(errors) == 0, errors

    def _validate_type(self, param: StrategyParameter, value: Any) -> bool:
        """验证类型"""
        if param.param_type == type(None) and value is None:
            return True

        if param.param_type in (int, float) and isinstance(value, (int, float)):
            if isinstance(value, bool):
                return False
            import math as _m
            if not _m.isfinite(value):
                return False
            if param.param_type is int and int(value) != value:
                return False  # int参数不接受1.5
            return True

        return isinstance(value, param.param_type) and not (
            isinstance(value, bool) and param.param_type is not bool)

    def _validate_range(self, param: StrategyParameter, value: Any) -> bool:
        """验证范围"""
        import math as _m
        for _b in (param.min_value, param.max_value):
            if _b is not None and (isinstance(_b,bool) or not isinstance(_b,(int,float)) or not _m.isfinite(_b)):
                return False
        if isinstance(value,(int,float)) and not _m.isfinite(value):
            return False
        if param.min_value is not None and value < param.min_value:
            return False
        if param.max_value is not None and value > param.max_value:
            return False
        return True

    def _validate_choices(self, param: StrategyParameter, value: Any) -> bool:
        """验证选择:choices须list/tuple/set,字符串不做子串匹配"""
        if param.choices is None:
            return True
        if not isinstance(param.choices, (list, tuple, set, frozenset)):
            return False
        return any(value is c or (type(value) is type(c) and value == c) for c in param.choices)

    def _validate_custom(self, param: StrategyParameter, value: Any) -> bool:
        """自定义验证:有validator必须真跑,无validator才放行"""
        validator = getattr(param, 'custom_validator', None)
        if validator is None:
            return True
        result = validator(value)
        return result is True

    def _generate_cache_key(self, param: StrategyParameter, value: Any) -> str:
        """生成缓存键;带custom_validator不缓存(id复用/闭包状态串号)"""
        if getattr(param, 'custom_validator', None) is not None:
            return ''
        _pt = param.param_type
        def _tn(_t): return f"{getattr(_t,'__module__','')}.{getattr(_t,'__qualname__',getattr(_t,'__name__',str(_t)))}"
        _pt_name = _tn(_pt) if isinstance(_pt,type) else (','.join(_tn(t) for t in _pt) if isinstance(_pt,(tuple,list)) else str(_pt))
        def _tag(_v):
            # 全字段带类型标记(iter190):min=0与'0'、required=True与'True'、
            # choices=[1]与['1']/1与True不得同键串号
            if isinstance(_v, (list, tuple)):
                return f"{type(_v).__name__}[{','.join(_tag(_x) for _x in _v)}]"
            if isinstance(_v, (set, frozenset)):
                return f"{type(_v).__name__}{{{','.join(sorted(_tag(_x) for _x in _v))}}}"
            if isinstance(_v, dict):
                return 'dict{' + ','.join(
                    f"{_tag(_k)}:{_tag(_v[_k])}" for _k in sorted(_v, key=repr)) + '}'
            return f"{_tn(type(_v))}:{_v!r}"
        key_data = (f"{_tag(param.name)}_{_pt_name}_{_tag(value)}_"
                    f"{_tag(param.min_value)}_{_tag(param.max_value)}_"
                    f"{_tag(getattr(param,'choices',None))}_"
                    f"{_tag(getattr(param,'required',None))}")
        return hashlib.md5(key_data.encode(), usedforsecurity=False).hexdigest()[:16]

    def _cache_result(self, cache_key: str, result: bool, use_cache: bool, error: str = ""):
        """缓存验证结果(含失败原因,命中不丢原因)"""
        if use_cache and cache_key:
            with self._cache_lock:
                self._validation_cache[cache_key] = (result, error)
                while len(self._validation_cache) > 10000:
                    self._validation_cache.pop(next(iter(self._validation_cache)))

    def clear_cache(self):
        """清空缓存"""
        with self._cache_lock:
            self._validation_cache.clear()

    def get_validation_stats(self) -> Dict[str, Any]:
        """获取验证统计"""
        stats = self._validation_stats.copy()
        total = stats['total_validations'] + stats['cache_hits']  # total仅计未命中,分母须含命中否则>1
        if total > 0:
            stats['cache_hit_rate'] = stats['cache_hits'] / total
            stats['error_rate'] = stats['validation_errors'] / total
        else:
            stats['cache_hit_rate'] = 0.0
            stats['error_rate'] = 0.0

        with self._cache_lock:
            stats['cache_size'] = len(self._validation_cache)

        return stats

class StrategyParameterManager:
    """策略参数管理器 - 高性能参数管理和优化"""

    def __init__(self, max_workers: int = os.cpu_count() * 2):
        """初始化参数管理器

        Args:
            max_workers: 最大工作线程数
        """
        self.validator = ParameterValidator()
        if isinstance(max_workers,bool) or not isinstance(max_workers,int) or max_workers<=0: raise ValueError('max_workers须正整数')
        self.max_workers = min(max_workers,64)
        self.executor = ThreadPoolExecutor(max_workers=self.max_workers)

        # 参数模板和预设
        self._parameter_templates: Dict[str, Dict[str, StrategyParameter]] = {}
        self._parameter_presets: Dict[str, Dict[str, Any]] = {}

        # 优化历史
        self._optimization_history: List[ParameterOptimizationResult] = []

        # 线程安全锁
        self._lock = threading.RLock()

        # 性能统计
        self._stats = {
            'optimizations_run': 0,
            'parameters_validated': 0,
            'templates_created': 0,
            'presets_saved': 0
        }

    _MAX_TEMPLATES = 1024
    _MAX_PRESETS = 1024

    @staticmethod
    def _valid_entry_name(name, kind):
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f'{kind}名称须非空字符串')
        return name.strip()

    def register_parameter_template(self, template_name: str,
                                    parameters: Dict[str, StrategyParameter]):
        """注册参数模板:名称非空、上限1024、覆盖不计新增。"""
        if getattr(self, '_shutdown', False):
            raise RuntimeError('参数管理器已关闭,拒绝注册复活')
        template_name = self._valid_entry_name(template_name, '模板')
        if not isinstance(parameters, dict) or len(parameters) > 1024:
            raise ValueError('模板参数须dict且不超过1024项')
        with self._lock:
            _is_new = template_name not in self._parameter_templates
            if _is_new and len(self._parameter_templates) >= self._MAX_TEMPLATES:
                raise ValueError('参数模板超1024上限拒绝新增')
            self._parameter_templates[template_name] = __import__('copy').deepcopy(parameters)
            if _is_new:
                self._stats['templates_created'] += 1

    def get_parameter_template(self, template_name: str) -> Optional[Dict[str, StrategyParameter]]:
        """获取参数模板"""
        if not isinstance(template_name, str) or not template_name.strip():
            return None
        with self._lock:
            _v=self._parameter_templates.get(template_name.strip())
            return __import__('copy').deepcopy(_v) if _v is not None else None

    def save_parameter_preset(self, preset_name: str, parameters: Dict[str, Any]):
        """保存参数预设:名称非空、上限1024、覆盖不计新增。"""
        if getattr(self, '_shutdown', False):
            raise RuntimeError('参数管理器已关闭,拒绝保存复活')
        preset_name = self._valid_entry_name(preset_name, '预设')
        if not isinstance(parameters, dict) or len(parameters) > 1024:
            raise ValueError('预设参数须dict且不超过1024项')
        with self._lock:
            _is_new = preset_name not in self._parameter_presets
            if _is_new and len(self._parameter_presets) >= self._MAX_PRESETS:
                raise ValueError('参数预设超1024上限拒绝新增')
            self._parameter_presets[preset_name] = __import__('copy').deepcopy(parameters)
            if _is_new:
                self._stats['presets_saved'] += 1

    def load_parameter_preset(self, preset_name: str) -> Optional[Dict[str, Any]]:
        """加载参数预设"""
        if not isinstance(preset_name, str) or not preset_name.strip():
            return None
        with self._lock:
            _v=self._parameter_presets.get(preset_name.strip())
            return __import__('copy').deepcopy(_v) if _v is not None else None

    def validate_strategy_parameters(self, strategy: BaseStrategy,
                                     parameters: Dict[str, Any]) -> Tuple[bool, Dict[str, str]]:
        """验证策略参数"""
        self._stats['parameters_validated'] += 1
        # 添加防御性编程，检查strategy是否有parameters属性
        if hasattr(strategy, 'parameters'):
            return self.validator.validate_parameters_batch(strategy.parameters, parameters)
        if parameters:
            return False, {k: 'strategy无参数定义,未知参数拒绝' for k in parameters}
        return True, {}

    def optimize_parameters(self, strategy: BaseStrategy,
                            data: pd.DataFrame,
                            parameter_ranges: Dict[str, ParameterRange],
                            objective_function: Callable,
                            method: ParameterOptimizationMethod = ParameterOptimizationMethod.GRID_SEARCH,
                            max_evaluations: int = 100,
                            parallel: bool = True) -> ParameterOptimizationResult:
        """优化策略参数

        Args:
            strategy: 策略实例
            data: 历史数据
            parameter_ranges: 参数范围定义
            objective_function: 目标函数
            method: 优化方法
            max_evaluations: 最大评估次数
            parallel: 是否并行执行

        Returns:
            优化结果
        """
        if getattr(self, '_shutdown', False):
            raise RuntimeError('ParameterManager已关停,拒绝优化(迭代109)')
        if not isinstance(method, ParameterOptimizationMethod):
            raise ValueError(f'未知优化方法: {method!r}')
        if isinstance(max_evaluations,bool) or not isinstance(max_evaluations,int) or not (1<=max_evaluations<=100000):
            raise ValueError('max_evaluations须1-100000整数')
        if not isinstance(parameter_ranges, dict):
            raise ValueError('parameter_ranges须dict')
        parallel=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(parallel)
        start_time = datetime.now()
        self._stats['optimizations_run'] += 1

        try:
            if not parameter_ranges and method not in (
                    ParameterOptimizationMethod.GRID_SEARCH,
                    ParameterOptimizationMethod.RANDOM_SEARCH):
                # 零参数统一空基线(iter218):grid/random 本就评估
                # 空基线(成功却被误报 all_evaluations_failed,见
                # 下方 error 守卫),bayesian/genetic/pso 此前直接
                # -inf;现后三法一致评估一次空参数基线,成功不写
                # error,评估失败走下方 except 如实报 error
                _score = self._evaluate_parameters(
                    strategy, data, {}, objective_function)
                result = ParameterOptimizationResult(
                    best_parameters={}, best_score=_score,
                    optimization_history=[
                        {'parameters': {}, 'score': _score}],
                    total_evaluations=1, total_combinations=1)
            elif method == ParameterOptimizationMethod.GRID_SEARCH:
                result = self._grid_search_optimization(
                    strategy, data, parameter_ranges, objective_function,
                    max_evaluations, parallel
                )
            elif method == ParameterOptimizationMethod.RANDOM_SEARCH:
                result = self._random_search_optimization(
                    strategy, data, parameter_ranges, objective_function,
                    max_evaluations, parallel
                )
            elif method == ParameterOptimizationMethod.BAYESIAN:
                result = self._bayesian_optimization(
                    strategy, data, parameter_ranges, objective_function,
                    max_evaluations, parallel
                )
            elif method == ParameterOptimizationMethod.GENETIC:
                result = self._genetic_algorithm(
                    strategy, data, parameter_ranges, objective_function,
                    max_evaluations, parallel
                )
            elif method == ParameterOptimizationMethod.PARTICLE_SWARM:
                result = self._particle_swarm(
                    strategy, data, parameter_ranges, objective_function,
                    max_evaluations, parallel
                )
            else:
                raise ValueError(f'未知优化方法: {method!r}')

            if parameter_ranges and not result.best_parameters \
                    and result.error is None:
                result.error='all_evaluations_failed_or_no_valid_best'
            result.optimization_time = (
                datetime.now() - start_time).total_seconds()

            # 保存优化历史
            import copy as _copy
            with self._lock:
                self._optimization_history.append(_copy.deepcopy(result))
                del self._optimization_history[:-100]
            return _copy.deepcopy(result)

        except Exception as e:
            logger.error(f"参数优化失败: {e}")
            return ParameterOptimizationResult(
                best_parameters={},
                best_score=float('-inf'),
                total_evaluations=0,
                optimization_time=(datetime.now() - start_time).total_seconds(),
                error=str(e),
            )

    def _grid_search_optimization(self, strategy: BaseStrategy, data: pd.DataFrame,
                                  parameter_ranges: Dict[str, ParameterRange],
                                  objective_function: Callable,
                                  max_evaluations: int, parallel: bool) -> ParameterOptimizationResult:
        """网格搜索优化"""
        # 生成参数组合
        param_combinations = self._generate_parameter_combinations(
            parameter_ranges, max_evaluations)

        best_score = float('-inf')
        best_params = {}
        evaluation_history = []
        failed = 0
        import math as _math
        def _record(params, score):
            nonlocal best_score, best_params, failed
            if score is None or not _math.isfinite(float(score)):
                failed += 1
                return
            evaluation_history.append({'parameters': params, 'score': score})
            if score > best_score:
                best_score = score
                best_params = params.copy()
        if parallel and len(param_combinations) > 1:
            # 有界窗口提交,防全量入队无界;超时取消
            _window = 32
            _pending = []
            _it = iter(param_combinations)
            def _submit_next():
                try:
                    _params = next(_it)
                except StopIteration:
                    return False
                _pending.append((self.executor.submit(
                    self._evaluate_parameters, strategy, data, _params,
                    objective_function), _params))
                return True
            for _ in range(min(_window, len(param_combinations))):
                _submit_next()
            while _pending:
                future, params = _pending.pop(0)
                try:
                    _record(params, future.result(timeout=30))
                except Exception as e:
                    future.cancel()
                    failed += 1
                    warnings.warn(f"Parameter evaluation failed: {e}")
                _submit_next()
        else:
            for params in param_combinations:
                try:
                    _record(params, self._evaluate_parameters(
                        strategy, data, params, objective_function))
                except Exception as e:
                    failed += 1
                    warnings.warn(f"Parameter evaluation failed: {e}")
        return ParameterOptimizationResult(
            best_parameters=best_params,
            best_score=best_score,
            optimization_history=evaluation_history,
            total_evaluations=len(evaluation_history),
            failed_combinations=failed,
            total_combinations=getattr(self,'last_grid_true_total',len(param_combinations)),
            partial=failed > 0 or bool(getattr(self,'last_grid_truncated',False)),
        )

    def _random_search_optimization(self, strategy: BaseStrategy, data: pd.DataFrame,
                                    parameter_ranges: Dict[str, ParameterRange],
                                    objective_function: Callable,
                                    max_evaluations: int, parallel: bool) -> ParameterOptimizationResult:
        """随机搜索优化"""
        param_combinations = []

        for _ in range(max_evaluations):
            params = {}
            for param_name, param_range in parameter_ranges.items():
                values = param_range.generate_values(1)
                if values:
                    params[param_name] = values[0]
            param_combinations.append(params)

        best_score = float('-inf')
        best_params = {}
        evaluation_history = []
        failed = 0
        import math as _math
        def _record(params, score):
            nonlocal best_score, best_params, failed
            if score is None or not _math.isfinite(float(score)):
                failed += 1
                return
            evaluation_history.append({'parameters': params, 'score': score})
            if score > best_score:
                best_score = score
                best_params = params.copy()
        if parallel and len(param_combinations) > 1:
            _window = 32
            _pending = []
            _it = iter(param_combinations)
            def _submit_next():
                try:
                    _params = next(_it)
                except StopIteration:
                    return False
                _pending.append((self.executor.submit(
                    self._evaluate_parameters, strategy, data, _params,
                    objective_function), _params))
                return True
            for _ in range(min(_window, len(param_combinations))):
                _submit_next()
            while _pending:
                future, params = _pending.pop(0)
                try:
                    _record(params, future.result(timeout=30))
                except Exception as e:
                    future.cancel()
                    failed += 1
                    warnings.warn(f"Parameter evaluation failed: {e}")
                _submit_next()
        else:
            for params in param_combinations:
                try:
                    _record(params, self._evaluate_parameters(
                        strategy, data, params, objective_function))
                except Exception as e:
                    failed += 1
                    warnings.warn(f"Parameter evaluation failed: {e}")
        return ParameterOptimizationResult(
            best_parameters=best_params,
            best_score=best_score,
            optimization_history=evaluation_history,
            total_evaluations=len(evaluation_history),
            failed_combinations=failed,
            total_combinations=len(param_combinations),
            partial=failed > 0,
        )

    def _bayesian_optimization(self, strategy: BaseStrategy, data: pd.DataFrame,
                               parameter_ranges: Dict[str, ParameterRange],
                               objective_function: Callable,
                               max_evaluations: int, parallel: bool) -> ParameterOptimizationResult:
        """基于统一 BayesianOptimizer 模块的贝叶斯优化（GP+UCB, kappa=2.576）"""
        from core.optimization import BayesianOptimizer, ParameterSpec, OptParameterType, AcquisitionFunction

        param_names = list(parameter_ranges.keys())
        n_params = len(param_names)
        if n_params == 0:
            return ParameterOptimizationResult(
                best_parameters={}, best_score=float('-inf'),
                optimization_history=[], total_evaluations=0
            )

        specs = []
        for name in param_names:
            pr = parameter_ranges[name]
            is_int = isinstance(pr.min_value, int) and isinstance(pr.max_value, int)
            if pr.values:
                specs.append(ParameterSpec(name, OptParameterType.ORDINAL, values=pr.values))
            elif is_int:
                specs.append(ParameterSpec(name, OptParameterType.DISCRETE,
                             bounds=(int(pr.min_value), int(pr.max_value))))
            else:
                specs.append(ParameterSpec(name, OptParameterType.CONTINUOUS,
                             bounds=(float(pr.min_value), float(pr.max_value))))

        evaluation_history = []
        _failed = [0]

        def wrapped_objective(**kwargs):
            try:
                score = float(self._evaluate_parameters(strategy, data, kwargs, objective_function))
            except Exception:
                _failed[0] += 1
                raise
            import math as _mb
            if not _mb.isfinite(score):
                _failed[0] += 1
                raise ValueError('bayesian score非有限')
            evaluation_history.append({'parameters': kwargs.copy(), 'score': score})
            return score

        n_initial = max(5, n_params * 2)

        optimizer = BayesianOptimizer(
            specs,
            acquisition=AcquisitionFunction.UCB,
            kappa_ucb=2.576,
            random_state=42,
        )

        result = optimizer.optimize(
            wrapped_objective,
            n_calls=max_evaluations,
            n_initial_points=n_initial,
            n_candidates_per_iter=min(5000, 1000 * n_params),
            maximize=True,
        )

        # best 逐项复核:键集/域/score有限且与历史 argmax 一致,不一致
        # 以历史为准重算;partial/failed/total 回填不报假完整
        import math as _mb2
        _best_params = getattr(result, 'best_params', None)
        _best_score = getattr(result, 'best_score', None)
        _hist_best = max(evaluation_history, key=lambda _h: _h['score']) if evaluation_history else None
        def _in_domain(_name, _v):
            _pr = parameter_ranges[_name]
            if isinstance(_v, bool) or not isinstance(_v, (int, float)) or not _mb2.isfinite(float(_v)):
                return False
            if _pr.values:
                return any(float(_v) == float(_x) for _x in _pr.values
                           if isinstance(_x, (int, float)) and not isinstance(_x, bool))
            return float(_pr.min_value) - 1e-9 <= float(_v) <= float(_pr.max_value) + 1e-9
        _best_ok = (isinstance(_best_params, dict)
                    and set(_best_params) == set(param_names)
                    and all(_in_domain(_n, _best_params[_n]) for _n in param_names)
                    and isinstance(_best_score, (int, float))
                    and not isinstance(_best_score, bool)
                    and _mb2.isfinite(float(_best_score))
                    and _hist_best is not None
                    and abs(float(_best_score) - float(_hist_best['score'])) <= 1e-9
                    and all(abs(float(_best_params[_n]) - float(_hist_best['parameters'][_n])) <= 1e-9
                            for _n in param_names))
        if not _best_ok:
            if _hist_best is not None:
                _best_params = dict(_hist_best['parameters'])
                _best_score = float(_hist_best['score'])
            else:
                _best_params, _best_score = {}, float('-inf')
        _partial = bool(_failed[0] or len(evaluation_history) < max_evaluations
                        or not _best_ok)
        return ParameterOptimizationResult(
            best_parameters=_best_params,
            best_score=float(_best_score),
            optimization_history=evaluation_history,
            total_evaluations=len(evaluation_history),
            failed_combinations=int(_failed[0]),
            total_combinations=int(max_evaluations),
            partial=_partial,
            error=None if evaluation_history else 'bayesian_no_successful_evaluations',
            convergence_info={'method': 'gaussian_process_bayesian', 'n_initial': n_initial,
                            'n_iter': max(1, max_evaluations - n_initial)}
        )

    def _genetic_algorithm(self, strategy: BaseStrategy, data: pd.DataFrame,
                           parameter_ranges: Dict[str, ParameterRange],
                           objective_function: Callable,
                           max_evaluations: int, parallel: bool) -> ParameterOptimizationResult:
        """基于scipy.optimize.differential_evolution的遗传算法（差分进化）优化"""
        param_names = list(parameter_ranges.keys())
        if not param_names:
            return ParameterOptimizationResult(
                best_parameters={}, best_score=float('-inf'),
                optimization_history=[], total_evaluations=0
            )

        bounds = []
        int_mask = []
        for name in param_names:
            pr = parameter_ranges[name]
            if pr.values:
                # 离散values域:搜索空间=索引,评估时投影回values,
                # 最佳不得是域外连续值
                pr.generate_values(1)  # 复用values合法性校验
                bounds.append((0.0, float(len(pr.values) - 1)))
                int_mask.append(True)
            else:
                bounds.append((float(pr.min_value), float(pr.max_value)))
                int_mask.append(isinstance(pr.min_value, int) and isinstance(pr.max_value, int))

        evaluation_history = []
        best_score_val = float('-inf')
        best_params_val = {}

        _budget = {'used': 0, 'skipped': 0}
        def obj_func(x):
            if _budget['used'] >= max_evaluations:
                _budget['skipped'] += 1
                return 1e18  # 超预算不评估,惩罚值不冒充分数
            _budget['used'] += 1
            params = {}
            for i, name in enumerate(param_names):
                raw_val = float(x[i])
                _pr = parameter_ranges[name]
                if _pr.values:
                    _idx = min(len(_pr.values) - 1, max(0, int(round(raw_val))))
                    params[name] = _pr.values[_idx]
                else:
                    params[name] = int(round(raw_val)) if int_mask[i] else raw_val

            score = float(self._evaluate_parameters(strategy, data, params, objective_function))
            evaluation_history.append({'parameters': params.copy(), 'score': score})

            nonlocal best_score_val, best_params_val
            if score > best_score_val:
                best_score_val = score
                best_params_val = params.copy()

            return -score

        # scipy popsize是每维倍数:实际种群=popsize*n_params,预算须按此反推
        pop_size = max(1, min(15, max_evaluations // max(1, len(param_names) * 2)))
        max_iter = max(1, int(max_evaluations / (pop_size * len(param_names))) - 1)

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            _ = differential_evolution(
                obj_func,
                bounds,
                maxiter=max_iter,
                popsize=pop_size,
                mutation=(0.5, 1.0),
                recombination=0.7,
                seed=None,
                polish=False,
                workers=1
            )

        return ParameterOptimizationResult(
            best_parameters=best_params_val,
            best_score=best_score_val,
            optimization_history=evaluation_history,
            total_evaluations=len(evaluation_history),
            failed_combinations=_budget['skipped'],
            total_combinations=_budget['used'] + _budget['skipped'],
            partial=_budget['skipped'] > 0,
            convergence_info={'method': 'differential_evolution', 'pop_size': pop_size,
                            'max_iter': max_iter}
        )

    def _particle_swarm(self, strategy: BaseStrategy, data: pd.DataFrame,
                         parameter_ranges: Dict[str, ParameterRange],
                         objective_function: Callable,
                         max_evaluations: int, parallel: bool) -> ParameterOptimizationResult:
        """粒子群优化"""
        param_names = list(parameter_ranges.keys())
        if not param_names:
            return ParameterOptimizationResult(
                best_parameters={}, best_score=float('-inf'),
                optimization_history=[], total_evaluations=0
            )

        n_particles = max(1, min(15, max_evaluations))  # 预算硬截断,小预算不超评
        w = 0.7
        c1 = 1.5
        c2 = 2.0
        evaluation_history = []

        def _random_params():
            params = {}
            for pn, pr in parameter_ranges.items():
                vals = pr.generate_values(1)
                if vals:
                    params[pn] = float(vals[0])
            return params

        def _bounds(pr):
            _lo = pr.min_value if pr.min_value is not None else min(pr.values)
            _hi = pr.max_value if pr.max_value is not None else max(pr.values)
            return float(_lo), float(_hi)

        def _project(pn, value):
            # values 离散域:投影回最近的合法 values(保留原值类型),
            # 粒子连续位置不得以域外值评估/出参。
            pr = parameter_ranges[pn]
            if pr.values:
                pr.generate_values(1)  # 复用 values 合法性校验
                return min(pr.values, key=lambda v: (abs(float(v) - float(value)), float(v)))
            _lo, _hi = _bounds(pr)
            _v = float(np.clip(value, _lo, _hi))
            if isinstance(pr.min_value, int) and isinstance(pr.max_value, int):
                return int(round(_v))
            return _v

        def _random_velocity():
            velocity = {}
            for pn, pr in parameter_ranges.items():
                _lo, _hi = _bounds(pr)
                scale = (_hi - _lo) * 0.1
                velocity[pn] = np.random.uniform(-scale, scale) if scale else 0.0
            return velocity

        def _clip_params(params):
            return {pn: _project(pn, params[pn]) for pn in parameter_ranges}

        def _evaluate_particle(params):
            projected = {pn: _project(pn, params[pn])
                         for pn in parameter_ranges}
            score = self._evaluate_parameters(strategy, data, projected, objective_function)
            evaluation_history.append({'parameters': dict(projected), 'score': score})
            return score

        _failed = [0]
        particles = [_clip_params(_random_params())
                     for _ in range(n_particles)]
        velocities = [_random_velocity() for _ in range(n_particles)]
        personal_best = [p.copy() for p in particles]
        personal_best_scores = []

        for i, p in enumerate(particles):
            try:
                personal_best_scores.append(_evaluate_particle(p))
            except Exception as e:
                _failed[0] += 1
                warnings.warn(f"PSO initial evaluation failed: {e}")
                personal_best_scores.append(float('-inf'))

        best_idx = int(np.argmax(personal_best_scores))
        global_best = particles[best_idx].copy()
        global_best_score = personal_best_scores[best_idx]

        iterations = max(0, (max_evaluations - n_particles) // n_particles)
        for _ in range(iterations):
            for i in range(n_particles):
                for pn in param_names:
                    r1, r2 = np.random.random(), np.random.random()
                    velocities[i][pn] = (
                        w * velocities[i][pn]
                        + c1 * r1 * (personal_best[i][pn] - particles[i][pn])
                        + c2 * r2 * (global_best[pn] - particles[i][pn])
                    )
                    particles[i][pn] = particles[i][pn] + velocities[i][pn]

                particles[i] = _clip_params(particles[i])

            for i, p in enumerate(particles):
                try:
                    score = _evaluate_particle(p)
                except Exception as e:
                    _failed[0] += 1
                    warnings.warn(f"PSO iteration evaluation failed: {e}")
                    continue
                if score is None or not np.isfinite(score):
                    _failed[0] += 1
                    continue

                if score > personal_best_scores[i]:
                    personal_best_scores[i] = score
                    personal_best[i] = p.copy()

                if score > global_best_score:
                    global_best_score = score
                    global_best = p.copy()

        _finite = [h for h in evaluation_history
                   if h['score'] is not None and np.isfinite(h['score'])]
        _failed[0] += len(evaluation_history) - len(_finite) - sum(
            1 for h in evaluation_history if h['score'] is not None and not np.isfinite(h['score']))
        best = max(_finite, key=lambda x: x['score']) if _finite else {'parameters': {}, 'score': float('-inf')}
        # best 出参域校验:values 域参数必须 ∈ values,连续参数必须在
        # [min,max];评估已投影,此处兜底投影不让域外值冒充最优出参。
        _best_params = {}
        for _pn, _pv in dict(best['parameters']).items():
            _pr = parameter_ranges.get(_pn)
            if _pr is not None and _pr.values and _pv not in _pr.values:
                _best_params[_pn] = _project(_pn, _pv)
            elif _pr is not None and not _pr.values:
                _lo, _hi = _bounds(_pr)
                _best_params[_pn] = _project(_pn, _pv) \
                    if not (_lo <= float(_pv) <= _hi) else _pv
            else:
                _best_params[_pn] = _pv
        _total = len(evaluation_history) + _failed[0]
        return ParameterOptimizationResult(
            best_parameters=_best_params,
            best_score=best['score'],
            optimization_history=evaluation_history,
            total_evaluations=len(evaluation_history),
            failed_combinations=_failed[0],
            total_combinations=_total,
            partial=_failed[0] > 0,
            error=None if _finite else 'pso_all_evaluations_failed',
        )

    def _generate_parameter_combinations(self, parameter_ranges: Dict[str, ParameterRange],
                                         max_combinations: int) -> List[Dict[str, Any]]:
        """生成参数组合"""
        if isinstance(max_combinations,bool) or not isinstance(max_combinations,int) or max_combinations<=0:
            raise ValueError(f"max_combinations须为正整数: {max_combinations!r}")
        combinations = []
        param_names = list(parameter_ranges.keys())

        if not param_names:
            return [{}]

        # 预算分配:贪心增配使乘积<=预算且尽量用满,避免一参截断一参浪费致重复组合
        _caps = {}
        for _n in param_names:
            _r = parameter_ranges[_n]
            _caps[_n] = len(_r.values) if _r.values else max_combinations
        _counts = {n: 1 for n in param_names}
        def _prod(cs):
            _p=1
            for v in cs.values(): _p*=v
            return _p
        while True:
            _best=None
            for _n in param_names:
                if _counts[_n] < _caps[_n]:
                    _trial=dict(_counts); _trial[_n]+=1
                    if _prod(_trial) <= max_combinations:
                        _ratio=_caps[_n]/_counts[_n]
                        if _best is None or _ratio>_best[0]: _best=(_ratio,_n)
            if _best is None: break
            _counts[_best[1]]+=1
        param_values = {}
        for param_name, param_range in parameter_ranges.items():
            param_values[param_name] = param_range.generate_values(
                _counts[param_name], deterministic=True)

        # 生成组合（简化版，避免笛卡尔积过大）
        import itertools

        value_lists = [param_values[name] for name in param_names]
        _total=1
        for _l in value_lists: _total*=len(_l)
        self.last_grid_total=_total
        _true=1
        for _n in param_names:
            _r=parameter_ranges[_n]
            _true*=len(_r.values) if _r.values else len(param_values[_n])
        self.last_grid_true_total=_true
        _dropped=any(
            (parameter_ranges[n].values and len(parameter_ranges[n].values)>len(param_values[n]))
            or (not parameter_ranges[n].values and parameter_ranges[n].min_value is not None
                and parameter_ranges[n].max_value is not None
                and parameter_ranges[n].min_value!=parameter_ranges[n].max_value
                and len(param_values[n])<2)
            for n in param_names)
        self.last_grid_truncated=_total>max_combinations or _dropped
        if self.last_grid_truncated:
            # stride index decode without materializing product
            _picked=[]
            _step=_total/max_combinations
            for i in range(max_combinations):
                idx=int(i*_step); combo=[]
                for _l in reversed(value_lists):
                    combo.append(_l[idx%len(_l)]); idx//=len(_l)
                _picked.append(tuple(reversed(combo)))
        else:
            _picked=list(itertools.product(*value_lists))
        _seen=set()
        for combination in _picked:
            _key=repr(combination)
            if _key in _seen: continue
            _seen.add(_key)
            combinations.append(dict(zip(param_names, combination)))
        return combinations[:max_combinations]

    def _evaluate_parameters(self, strategy: BaseStrategy, data: pd.DataFrame,
                             parameters: Dict[str, Any], objective_function: Callable) -> float:
        """评估参数组合"""
        strategy_copy = copy.deepcopy(strategy)
        data = data.copy(deep=True) if hasattr(data,'copy') else copy.deepcopy(data)

        for param_name, param_value in parameters.items():
            if not __import__('core.bool_parsing', fromlist=['receipt_ok']).receipt_ok(
                    strategy_copy.set_parameter(param_name, param_value)):
                raise ValueError(f'参数未生效不归因评分: {param_name}={param_value!r}')
        signals = strategy_copy.generate_signals(data)
        score = objective_function(signals, data)
        if isinstance(score,bool):
            raise ValueError('objective bool')
        _s=float(score)
        if _s!=_s or abs(_s)==float('inf'):
            raise ValueError('objective nonfinite不得选优胜出')
        return _s

    def get_optimization_history(self) -> List[ParameterOptimizationResult]:
        """获取优化历史(深副本)"""
        with self._lock:
            return __import__('copy').deepcopy(self._optimization_history)

    def clear_optimization_history(self):
        """清空优化历史"""
        with self._lock:
            self._optimization_history.clear()

    def export_parameters(self, filepath: Union[str, Path],
                          parameters: Dict[str, Any]) -> bool:
        """导出参数到文件"""
        try:
            if not isinstance(parameters,dict): raise ValueError('parameters须dict')
            if not parameters:
                self.last_export_error = 'empty_parameters'
                raise ValueError('空参数拒绝导出{}冒充成功')
            def _depth(v, _d=0):
                if _d > 32: raise ValueError('参数嵌套超32层')
                if isinstance(v, dict):
                    if any(not isinstance(_k, str) for _k in v):
                        raise ValueError('参数键须字符串')
                    for _x in v.values(): _depth(_x, _d + 1)
                elif isinstance(v, (list, tuple)):
                    for _x in v: _depth(_x, _d + 1)
            _depth(parameters)
            _text = json.dumps(parameters, indent=2, ensure_ascii=False, allow_nan=False)  # 不可JSON/NaN拒绝,不静默转字符串
            if len(_text.encode('utf-8')) > 10 * 1024 * 1024:
                raise ValueError('参数导出超10MB上限')
            # mkstemp O_EXCL 随机名(iter218):固定 .tmp 可被预置
            # symlink 跟随覆盖 victim;同目录建临时文件保证
            # os.replace 原子同文件系统,失败清理不留残tmp
            import tempfile as _tf
            _dir = os.path.dirname(os.path.abspath(str(filepath)))
            _fd, _tmp = _tf.mkstemp(dir=_dir, prefix='.params-',
                                    suffix='.tmp')
            try:
                with os.fdopen(_fd, 'w', encoding='utf-8') as f:
                    f.write(_text)
                os.replace(_tmp, filepath)
            except BaseException:
                try:
                    os.unlink(_tmp)
                except OSError:
                    pass
                raise
            return True
        except Exception as e:
            warnings.warn(f"Failed to export parameters: {e}")
            return False

    def import_parameters(self, filepath: Union[str, Path]) -> Optional[Dict[str, Any]]:
        """从文件导入参数"""
        try:
            import os as _os_imp
            if _os_imp.path.getsize(filepath) > 10 * 1024 * 1024:
                raise ValueError('参数文件超10MB上限')
            def _no_dup(pairs):
                _out = {}
                for _k, _v in pairs:
                    if _k in _out:
                        raise ValueError(f'参数文件重复键拒绝静默覆盖: {_k!r}')
                    _out[_k] = _v
                return _out
            with open(filepath, 'r', encoding='utf-8') as f:
                _d=json.load(f, object_pairs_hook=_no_dup,
                             parse_constant=lambda c: (_ for _ in ()).throw(ValueError(f'非有限常量{c}')))
            if not isinstance(_d,dict) or not _d:
                raise ValueError('参数文件须非空dict')
            import math as _m
            def _chk(v, _depth=0):
                if _depth > 32: raise ValueError('参数嵌套超32层')
                if isinstance(v,float) and not _m.isfinite(v): raise ValueError('参数非有限')
                if isinstance(v,dict):
                    if len(v) > 10000: raise ValueError('参数键数超上限')
                    for x in v.values(): _chk(x, _depth + 1)
                if isinstance(v,list):
                    if len(v) > 100000: raise ValueError('参数列表超上限')
                    for x in v: _chk(x, _depth + 1)
            _chk(_d); return _d
        except Exception as e:
            warnings.warn(f"Failed to import parameters: {e}")
            return None

    def get_manager_stats(self) -> Dict[str, Any]:
        """获取管理器统计"""
        stats = self._stats.copy()
        stats.update(self.validator.get_validation_stats())

        with self._lock:
            stats['optimization_history_size'] = len(
                self._optimization_history)
            stats['parameter_templates'] = len(self._parameter_templates)
            stats['parameter_presets'] = len(self._parameter_presets)

        return stats

    def shutdown(self):
        """关闭管理器"""
        if getattr(self, '_shutdown', False):
            return
        self._shutdown = True
        self.executor.shutdown(wait=True)
        self.validator.clear_cache()

    def __del__(self):
        """析构函数"""
        try:
            self.shutdown()
        except Exception as e:
            logger.debug(f"参数管理器shutdown失败: {e}")

# 全局参数管理器实例
_parameter_manager: Optional[StrategyParameterManager] = None
_manager_lock = threading.RLock()

def get_parameter_manager() -> StrategyParameterManager:
    """获取全局参数管理器实例

    Returns:
        参数管理器实例
    """
    global _parameter_manager

    with _manager_lock:
        if _parameter_manager is not None and getattr(_parameter_manager, '_shutdown', False):
            raise RuntimeError('参数管理器已shutdown,get不复活;须显式initialize_parameter_manager()重建')
        if _parameter_manager is None:
            _parameter_manager = StrategyParameterManager()

        return _parameter_manager

def initialize_parameter_manager() -> StrategyParameterManager:
    """初始化参数管理器

    Returns:
        参数管理器实例
    """
    global _parameter_manager

    with _manager_lock:
        _old=_parameter_manager
        _parameter_manager = StrategyParameterManager()
        if _old is not None:
            try: _old.shutdown()
            except Exception: pass
        return _parameter_manager
