from loguru import logger
from typing import Dict, List, Any, Optional, Callable, Tuple
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from itertools import product
import inspect
import random
import math

from core.strategy_extensions import TradingPerformanceMetrics


class OptimizationMethod(Enum):
    """参数优化方法"""
    GRID_SEARCH = "grid_search"
    RANDOM_SEARCH = "random_search"
    BAYESIAN = "bayesian"


class OptimizationObjective(Enum):
    """优化目标"""
    MAXIMIZE_SHARPE = "sharpe_ratio"
    MAXIMIZE_RETURN = "total_return"
    MINIMIZE_DRAWDOWN = "max_drawdown"
    MAXIMIZE_WIN_RATE = "win_rate"


@dataclass
class OptimizationResult:
    """单次优化结果"""
    parameters: Dict[str, Any]
    metrics: TradingPerformanceMetrics
    score: float
    rank: int


@dataclass
class OptimizationConfig:
    """优化配置"""
    method: OptimizationMethod = OptimizationMethod.GRID_SEARCH
    objective: OptimizationObjective = OptimizationObjective.MAXIMIZE_SHARPE
    max_iterations: int = 100
    n_jobs: int = 1
    cv_folds: int = 1
    early_stopping_rounds: int = 10
    random_seed: int = 42
    verbose: bool = True
    def __post_init__(self):
        from core.bool_parsing import strict_bool
        self.verbose=strict_bool(self.verbose,False)
        for _f in ('max_iterations','n_jobs','cv_folds','early_stopping_rounds'):
            _v=getattr(self,_f)
            if isinstance(_v,bool) or not isinstance(_v,int) or _v<1 or _v>100000:
                raise ValueError(f'{_f}须1..100000整数')
        if self.n_jobs!=1 or self.cv_folds!=1:
            raise ValueError('n_jobs/cv_folds未实现,拒绝假配置')
        if isinstance(self.random_seed,bool) or not isinstance(self.random_seed,int) or not (0<=self.random_seed<=2**31-1):
            raise ValueError('random_seed须0..2^31-1整数')
        if not isinstance(self.method,OptimizationMethod): raise ValueError('method无效')
        if not isinstance(self.objective,OptimizationObjective): raise ValueError('objective无效')


@dataclass
class OptimizationRun:
    """优化运行状态"""
    run_id: str
    config: OptimizationConfig
    start_time: datetime
    status: str = "pending"
    progress: float = 0.0
    current_iteration: int = 0
    total_iterations: int = 0
    best_result: Optional[OptimizationResult] = None
    results: List[OptimizationResult] = field(default_factory=list)
    error_message: Optional[str] = None
    end_time: Optional[datetime] = None  # 终态落点,duration不再永增
    overfitting_result: Optional[dict] = None



@dataclass
class WalkForwardWindow:
    """Walk-Forward Analysis 单个窗口结果"""
    window_index: int
    train_start: Any
    train_end: Any
    test_start: Any
    test_end: Any
    best_params: Dict[str, Any]
    train_metrics: Any
    test_metrics: Dict[str, Any]
    train_score: float = 0.0
    test_score: float = 0.0
    # Warmup bars actually prepended to the test slice (scored tail only)
    # and where that prefix starts; 0/None when warmup_bars=0.
    warmup_bars: int = 0
    warmup_start: Any = None
    # Per-bar OOS returns for the scored test tail, when the objective
    # exposes them (metrics.daily_returns); needed to splice overlapping
    # windows (step_size < test_size) without double-counting days.
    daily_returns: Optional[List[Tuple[Any, float]]] = None

class ParameterGrid:
    """参数网格生成器"""
    
    def __init__(self, param_grid: Dict[str, Any]):
        if not isinstance(param_grid, dict) or not param_grid:
            # 空网格拒绝(iter190):{}生成[{}]假优化一组合
            raise ValueError(f'param_grid须非空dict: {type(param_grid).__name__}')
        for _k, _v in param_grid.items():
            if not isinstance(_k, str) or not _k.strip():
                raise ValueError(f'参数名须非空字符串: {_k!r}')
            # 规格只接受 list/tuple/range/dict:set 无序不可复现、
            # 协程/生成器未执行、标量/字符串不得冒充候选集。
            if not isinstance(_v, (list, tuple, range, dict)):
                raise ValueError(
                    f'参数{_k}规格须list/tuple/range/dict: '
                    f'{type(_v).__name__}')
            _cands = None
            if isinstance(_v, (list, tuple)):
                _cands = _v
            elif isinstance(_v, dict) and isinstance(
                    _v.get('values'), (list, tuple)):
                _cands = _v['values']
            if _cands is not None:
                import inspect as _ins
                for _c in _cands:
                    if isinstance(_c, (set, frozenset)) or _ins.iscoroutine(_c) \
                            or _ins.isgenerator(_c) or _ins.isasyncgen(_c):
                        _close = getattr(_c, 'close', None)
                        if callable(_close):
                            try:
                                _close()
                            except Exception:
                                pass
                        raise ValueError(
                            f'参数{_k}候选值类型非法: {type(_c).__name__}')
            if isinstance(_v, range) and len(_v) == 0:
                raise ValueError(f'参数{_k}候选为空,拒绝空网格')
            if _cands is not None and len(_cands) == 0:
                raise ValueError(f'参数{_k}候选为空,拒绝空网格')
            if isinstance(_v, dict):
                _unknown = set(_v) - {'start', 'end', 'step', 'values'}
                if _unknown:
                    raise ValueError(f'参数{_k}未知键拒绝静默忽略: {sorted(_unknown)}')
                if 'values' in _v and ('start' in _v or 'end' in _v):
                    raise ValueError(f'参数{_k} values与start/end并存拒绝吞值')
                if ('start' in _v) != ('end' in _v):
                    raise ValueError(f'参数{_k} start/end须成对')
                if 'values' not in _v and 'start' not in _v:
                    # {}/{'step':5} 无候选来源,不得把dict本身当候选值
                    raise ValueError(
                        f'参数{_k} dict规格须含values或start/end: '
                        f'{sorted(_v)}')
                if 'values' in _v and 'step' in _v:
                    raise ValueError(f'参数{_k} values与step并存拒绝吞值')
                if 'start' in _v:
                    for _f in ('start', 'end', 'step'):
                        _fv = _v.get(_f, 1)
                        if isinstance(_fv, bool) or not isinstance(_fv, int):
                            raise ValueError(f'参数{_k}.{_f}须整数: {_fv!r}')
                    if _v.get('step', 1) == 0:
                        raise ValueError(f'参数{_k}.step不能为0')
                    if len(range(_v['start'], _v['end'], _v.get('step', 1))) == 0:
                        raise ValueError(f'参数{_k}候选为空,拒绝空网格')
                if 'values' in _v and not isinstance(
                        _v['values'], (list, tuple, range)):
                    raise ValueError(f'参数{_k}.values须list/tuple/range')
                if 'values' in _v and len(_v['values']) == 0:
                    raise ValueError(f'参数{_k}候选为空,拒绝空网格')
        import copy as _cp; self.param_grid = _cp.deepcopy(param_grid)
    
    def total_count(self, cap=100000):
        total=1
        for v in self.param_grid.values():
            # count without expanding range/dict-range
            if isinstance(v,range): n=len(v)
            elif isinstance(v,dict) and 'start' in v and 'end' in v:
                step=v.get('step',1)
                if not step: raise ValueError('step不能为0')
                n=len(range(v['start'],v['end'],step))
            elif isinstance(v,dict) and 'values' in v: n=len(v['values'])
            elif isinstance(v,(list,tuple)): n=len(v)
            elif isinstance(v,dict):
                raise ValueError(f'参数dict规格须含values或start/end: {sorted(v)}')
            else: n=1
            if n==0: return 0
            total*=n
            if total>cap: return total
        return total
    def generate(self, max_combinations=100000) -> List[Dict[str, Any]]:
        if isinstance(max_combinations,bool) or not isinstance(max_combinations,int) or max_combinations<=0:
            raise ValueError('max_combinations须正整数')
        for _v in self.param_grid.values():
            _vals=_v.get('values') if isinstance(_v,dict) else _v
            if isinstance(_vals,(str,bytes)):
                raise ValueError('参数values不得为字符串')
        total=self.total_count(max_combinations)
        if total>max_combinations:
            raise ValueError(f'参数组合{total}超上限{max_combinations},拒绝全物化')
        import math as _m
        # 嵌套候选递归校验(iter223):[[nan]]/[[True]]/
        # [{'x':inf}] 不得绕顶层校验;[[1],[1]] 深等值重复
        # 同样拒绝,合法嵌套 [[1,2],[3]] 放行
        def _deep_check(_x, _depth=0):
            if _depth > 32:
                raise ValueError('参数候选嵌套过深拒绝')
            if isinstance(_x, bool) or type(_x).__name__ == 'bool_':
                raise ValueError('参数含bool拒绝(三搜索同门)')
            if isinstance(_x, float) and not _m.isfinite(_x):
                raise ValueError('参数含NaN/Inf拒绝')
            from decimal import Decimal as _Dec_pg
            if isinstance(_x, _Dec_pg) and not _x.is_finite():
                raise ValueError('参数含NaN/Inf拒绝')
            import inspect as _ins_pg
            if isinstance(_x, (set, frozenset)) \
                    or _ins_pg.iscoroutine(_x) or _ins_pg.isgenerator(_x) \
                    or _ins_pg.isasyncgen(_x):
                _close = getattr(_x, 'close', None)
                if callable(_close):
                    try:
                        _close()
                    except Exception:
                        pass
                raise ValueError(f'参数候选值类型非法: {type(_x).__name__}')
            if isinstance(_x, (list, tuple)):
                for _e in _x:
                    _deep_check(_e, _depth + 1)
            elif isinstance(_x, dict):
                for _dk, _dv in _x.items():
                    _deep_check(_dk, _depth + 1)
                    _deep_check(_dv, _depth + 1)
            elif hasattr(_x, 'dtype') and hasattr(_x, 'tolist'):
                # numpy 数组候选:逐元素同口径(标量数组tolist为标量)
                _deep_check(_x.tolist(), _depth + 1)
        def _deep_key(_x):
            if isinstance(_x, (list, tuple)):
                return ('seq', tuple(_deep_key(_e) for _e in _x))
            if isinstance(_x, dict):
                return ('dict', tuple(sorted(
                    ((_deep_key(_dk), _deep_key(_dv))
                     for _dk, _dv in _x.items()), key=repr)))
            if hasattr(_x, 'dtype') and hasattr(_x, 'tolist'):
                return ('arr', _deep_key(_x.tolist()))
            try:
                hash(_x)
            except Exception:
                return ('repr', repr(_x))
            # 1 与 1.0/Decimal(1) 等值碰撞同旧口径;类型名防 '1' 与 1 混同
            from decimal import Decimal as _Dec_key_pg
            return ('val', type(_x).__name__, _x) \
                if isinstance(_x, str) else ('num', _x) \
                if isinstance(_x, (int, float, _Dec_key_pg)) \
                else ('val', type(_x).__name__, _x)
        for _v in self.param_grid.values():
            _vals=_v.get('values') if isinstance(_v,dict) and 'values' in _v else (_v if isinstance(_v,(list,tuple)) else [_v])
            if isinstance(_vals, range):
                _vals = list(_vals)
            if isinstance(_vals,(list,tuple)):
                for _x in _vals:
                    _deep_check(_x)
                _seen=set()
                for x in _vals:
                    _k = _deep_key(x)
                    if _k in _seen:
                        raise ValueError(f'参数值重复/等值碰撞拒绝: {x!r}')
                    _seen.add(_k)
        keys = list(self.param_grid.keys())
        values = [self._expand(v) for v in self.param_grid.values()]
        combinations = list(product(*values))
        
        param_list = []
        import copy as _cp2
        for combo in combinations:
            param_dict = {}
            for i, key in enumerate(keys):
                param_dict[key] = _cp2.deepcopy(combo[i])  # 组合间不共享嵌套可变对象
            param_list.append(param_dict)
        
        return param_list
    
    def _expand(self, value):
        """展开参数值"""
        import copy as _cp
        if isinstance(value, (list,tuple)):
            return _cp.deepcopy(list(value))
        elif isinstance(value, range):
            return list(value)
        elif isinstance(value, dict):
            if 'start' in value and 'end' in value:
                _r = range(value['start'], value['end'], value.get('step', 1))
                if len(_r) > 1000000:
                    raise ValueError('单维候选超上限,拒绝全物化')
                return list(_r)
            elif 'values' in value:
                import copy as _cp; return _cp.deepcopy(list(value['values']))
            raise ValueError(
                f'参数dict规格须含values或start/end: {sorted(value)}')
        import copy as _cp; return [_cp.deepcopy(value)]


class StrategyParameterOptimizer:
    """
    策略参数优化器
    
    支持多种优化方法:
    - 网格搜索 (Grid Search)
    - 随机搜索 (Random Search)
    - 贝叶斯优化 (Bayesian Optimization)
    """
    
    def __init__(self):
        self.logger = logger.bind(module=self.__class__.__name__)
        self._current_run: Optional[OptimizationRun] = None
        import threading as _th
        self._optimize_lock = _th.RLock()
        self._rng = random.Random(42)
        self._optimize_depth = 0
    
    def optimize(self, objective_function, param_grid, config=None, train_bars=0, n_params=0, walk_forward_result=None):
        # Serialize: _current_run/_rng are instance state; concurrent
        # optimize() overwrote each other (lock existed but was never used).
        with self._optimize_lock:
            nested = self._optimize_depth > 0
            prev_run, prev_rng = self._current_run, self._rng
            self._optimize_depth += 1
            try:
                return self._optimize_impl(objective_function, param_grid, config, train_bars, n_params, walk_forward_result)
            finally:
                self._optimize_depth -= 1
                if nested:
                    self._current_run, self._rng = prev_run, prev_rng

    def _optimize_impl(
        self,
        objective_function: Callable[[Dict[str, Any]], Tuple[TradingPerformanceMetrics, float]],
        param_grid: Dict[str, Any],
        config: Optional[OptimizationConfig] = None,
        train_bars: int = 0,
        n_params: int = 0,
        walk_forward_result: Optional[dict] = None
    ) -> OptimizationRun:
        """
        执行参数优化
        
        Args:
            objective_function: 目标函数，输入参数，返回(性能指标, 得分)
            param_grid: 参数网格
            config: 优化配置
            train_bars: 训练集K线数量，用于过拟合检测
            n_params: 优化参数数量，用于过拟合检测
            walk_forward_result: Walk-Forward结果，用于过拟合IS/OOS对比
            
        Returns:
            OptimizationRun: 优化结果
        """
        if config is None:
            config = OptimizationConfig()
        
        import uuid as _uuid
        run_id = f"opt_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{_uuid.uuid4().hex[:8]}"
        run = OptimizationRun(
            run_id=run_id,
            config=config,
            start_time=datetime.now(),
            status="running"
        )
        
        self._current_run = run
        
        try:
            self._rng = random.Random(config.random_seed)  # 独立随机源,不污染全局
            
            if config.method == OptimizationMethod.GRID_SEARCH:
                results = self._grid_search(objective_function, param_grid, run, config)
            elif config.method == OptimizationMethod.RANDOM_SEARCH:
                results = self._random_search(objective_function, param_grid, config, run)
            elif config.method == OptimizationMethod.BAYESIAN:
                results = self._bayesian_optimization(objective_function, param_grid, config, run)
            else:
                raise ValueError(f"不支持的优化方法: {config.method}")
            
            import math as _math
            def _ok(r):
                if isinstance(r.score,bool) or not isinstance(r.score,(int,float)) or not _math.isfinite(r.score): return False
                m=r.metrics
                if m is None: return False
                for _f in ('total_return','sharpe_ratio','max_drawdown','win_rate'):
                    _v=getattr(m,_f,None)
                    if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _math.isfinite(_v): return False
                if not (0<=m.win_rate<=1): return False
                if not (0<=abs(m.max_drawdown)<=1): return False
                if m.total_return < -1: return False
                return True
            _finite = [r for r in results if _ok(r)]
            for _rank,_r in enumerate(sorted(_finite,key=lambda x:x.score,reverse=True),1):
                _r.rank=_rank  # rank为实际排名非迭代序号
            _nonfinite = len(results) - len(_finite)
            results = _finite
            run.results = results
            total = getattr(run, 'total_iterations', 0) or 0
            failed = (max(0, total - len(results)) if total else (0 if results else 1))
            run.failed_combinations = failed
            run.total_combinations = total
            if not results:
                run.status = "failed"
                run.error_message = f"全部 {total} 个参数组合失败/空网格,无可用结果"
            elif failed:
                run.status = "partial"
                run.error_message = f"{failed}/{total} 个参数组合失败,结果为部分集"
            else:
                run.status = "completed"
            run.progress = (len(results) / total) if total else (1.0 if results else 0.0)
            
            if results:
                # Q8: every objective's score is oriented higher=better
                # (MINIMIZE_DRAWDOWN scores -max_drawdown in
                # create_objective_function). Taking min() here was a
                # second negation that selected the LARGEST drawdown.
                run.best_result = max(results, key=lambda x: x.score)
            
            self.logger.info(f"优化完成: {len(results)} 个组合, 最佳得分: {run.best_result.score if run.best_result else 'N/A'}")

            if run.best_result and run.best_result.metrics:
                train_result = {
                    'sharpe_ratio': run.best_result.metrics.sharpe_ratio,
                    'train_bars': train_bars,
                    'n_params': n_params,
                }
                run.overfitting_result = self._check_overfitting(train_result, walk_forward_result)
                if run.overfitting_result.get('is_overfit'):
                    self.logger.warning(f"过拟合风险检测: {run.overfitting_result['warnings']}")
                elif run.overfitting_result.get('warnings'):
                    self.logger.info(f"过拟合提示: {run.overfitting_result['warnings']}")
            
        except Exception as e:
            run.status = "failed"
            run.error_message = str(e)
            self.logger.error(f"优化失败: {e}")

        # 终态统一落 end_time;failed 不交付 best(与
        # get_best_parameters 返空口径一致,iter209)
        if run.status in ('failed', 'partial', 'completed'):
            if run.end_time is None:
                run.end_time = datetime.now()
            if run.status == 'failed':
                run.best_result = None

        import copy as _copy
        return _copy.deepcopy(run)  # 活引用返回可毒化_current_run/历史
    
    def _grid_search(
        self,
        objective_function: Callable,
        param_grid: Dict[str, Any],
        run: OptimizationRun,
        config=None
    ) -> List[OptimizationResult]:
        grid = ParameterGrid(param_grid)
        _cap=config.max_iterations if config else 100000
        if grid.total_count(_cap)>_cap:
            raise ValueError(f'网格组合超max_iterations={_cap},拒绝执行')
        param_combinations = grid.generate(_cap)
        
        run.total_iterations = len(param_combinations)
        results = []
        
        for i, params in enumerate(param_combinations):
            try:
                import copy as _cp_params
                metrics, score = objective_function(_cp_params.deepcopy(params))
                
                result = OptimizationResult(
                    parameters=_cp_params.deepcopy(params),
                    metrics=_cp_params.deepcopy(metrics),
                    score=score,
                    rank=i + 1
                )
                results.append(result)
                
                run.current_iteration = i + 1
                run.progress = (i + 1) / len(param_combinations)
                
                if run.config.verbose:
                    self.logger.info(f"网格搜索 [{i+1}/{len(param_combinations)}]: score={score}")
                    
            except Exception as e:
                self.logger.warning(f"参数组合 {params} 执行失败: {e}")
        
        return results
    
    def _random_search(
        self,
        objective_function: Callable,
        param_grid: Dict[str, Any],
        config: OptimizationConfig,
        run: OptimizationRun
    ) -> List[OptimizationResult]:
        """随机搜索"""
        param_combinations = self._generate_random_params(param_grid, config.max_iterations)
        
        run.total_iterations = len(param_combinations)
        results = []
        
        for i, params in enumerate(param_combinations):
            try:
                import copy as _cp_params
                metrics, score = objective_function(_cp_params.deepcopy(params))
                
                result = OptimizationResult(
                    parameters=_cp_params.deepcopy(params),
                    metrics=_cp_params.deepcopy(metrics),
                    score=score,
                    rank=i + 1
                )
                results.append(result)
                
                run.current_iteration = i + 1
                run.progress = (i + 1) / len(param_combinations)
                
                if run.config.verbose:
                    self.logger.info(f"随机搜索 [{i+1}/{len(param_combinations)}]: score={score}")
                    
            except Exception as e:
                self.logger.warning(f"参数组合 {params} 执行失败: {e}")
        
        return results
    
    def _generate_random_params(
        self,
        param_grid: Dict[str, Any],
        n_samples: int
    ) -> List[Dict[str, Any]]:
        """生成随机参数组合"""
        if isinstance(n_samples,bool) or not isinstance(n_samples,int) or n_samples<1 or n_samples>100000:
            raise ValueError('n_samples无效')
        grid=ParameterGrid(param_grid)
        import math as _m
        for _v in param_grid.values():
            _vals=_v.get('values') if isinstance(_v,dict) and 'values' in _v else _v
            if isinstance(_vals,(str,bytes)):
                raise ValueError('参数values不得为字符串')
            if isinstance(_vals,(list,tuple)) and any(isinstance(x,bool) or (isinstance(x,float) and not _m.isfinite(x)) for x in _vals):
                raise ValueError('参数含bool/NaN/Inf拒绝')
        if grid.total_count(n_samples)<=n_samples:
            return grid.generate(n_samples)
        keys=list(param_grid.keys())
        # 迭代112: range/等差dict索引访问, 单维大range不物化
        def _dim(v):
            if isinstance(v, range):
                if len(v)==0: raise ValueError('参数维度为空')
                return (len(v), lambda i, v=v: v[i])
            if isinstance(v, dict) and {'start','end'} <= set(v):
                _r=range(v['start'], v['end'], v.get('step', 1))
                if len(_r)==0: raise ValueError('参数维度为空')
                return (len(_r), lambda i, _r=_r: _r[i])
            if isinstance(v, dict) and 'values' in v and isinstance(v['values'], range):
                _r=v['values']
                if len(_r)==0: raise ValueError('参数维度为空')
                if len(_r)>1000000: raise ValueError('单维候选超上限')
                return (len(_r), lambda i, _r=_r: _r[i])
            if isinstance(v, dict) and 'values' in v and isinstance(v['values'], (list,tuple)) and len(v['values'])>1000000:
                raise ValueError('单维候选超上限')
            _e=grid._expand(v)
            if not _e: raise ValueError('参数维度为空')
            if len(_e)>1000000: raise ValueError('单维候选超上限')
            return (len(_e), lambda i, _e=_e: _e[i])
        dims=[_dim(v) for v in param_grid.values()]
        seen=set(); out=[]
        for _ in range(n_samples*20):
            if len(out)>=n_samples: break
            combo=tuple(get(self._rng.randrange(n)) for n,get in dims)
            try:
                if combo in seen: continue
                seen.add(combo)
            except TypeError: pass
            import copy as _cp170
            out.append(_cp170.deepcopy(dict(zip(keys,combo))))
        return out
    
    @staticmethod
    def _expand_param_values(value):
        """展开参数值; 大range只返首尾界供规格转换, 不全物化 (迭代112)"""
        if isinstance(value, list):
            if len(value)>1000000: raise ValueError('单维候选超上限')
            return value
        elif isinstance(value, range):
            if len(value)==0: return []
            return list(value) if len(value)<=1000000 else [value[0], value[-1]]
        elif isinstance(value, dict):
            if 'start' in value and 'end' in value:
                _r=range(value['start'], value['end'], value.get('step', 1))
                if len(_r)==0: return []
                return list(_r) if len(_r)<=1000000 else [_r[0], _r[-1]]
            elif 'values' in value:
                if isinstance(value['values'],(str,bytes)) or not isinstance(value['values'],(list,tuple,range)):
                    raise ValueError('参数values须为列表')
                if len(value['values'])>1000000: raise ValueError('单维候选超上限')
                return list(value['values'])
        return [value]

    def _param_grid_to_specs(self, param_grid: Dict[str, Any]):
        """将 param_grid 转换为 BayesianOptimizer 的 ParameterSpec 列表"""
        from core.optimization import ParameterSpec, OptParameterType

        specs = []
        for name, values in param_grid.items():
            expanded = self._expand_param_values(values)
            if not expanded:
                raise ValueError(f"参数维度 {name} 展开为空,拒绝静默丢维度报completed")
            import math as _m
            if any(isinstance(v, bool) or (isinstance(v, float) and not _m.isfinite(v)) for v in expanded):
                raise ValueError(f"参数维度 {name} 含bool/NaN/Inf拒绝")
            # 离散候选集(list/tuple/values列表/标量)必须 ORDINAL values
            # 规格:展开成连续/整数区间会选到网格外参数,冒充网格内选优。
            # 只有 range/start-end 步长1 的真区间才用 DISCRETE bounds;
            # 步长!=1 的 range 同样是候选集,走 ORDINAL。
            _is_candidate = (
                isinstance(values, (list, tuple))
                or (isinstance(values, dict) and 'values' in values
                    and isinstance(values['values'], (list, tuple)))
                or not isinstance(values, (range, dict)))
            _step = None
            if isinstance(values, range):
                _step = values.step
            elif isinstance(values, dict) and 'values' in values \
                    and isinstance(values['values'], range):
                _step = values['values'].step
            elif isinstance(values, dict) and {'start', 'end'} <= set(values):
                _step = values.get('step', 1)
            if _is_candidate or (_step is not None and _step != 1):
                if not _is_candidate and _step != 1:
                    # _expand 对超大 range 只返首尾,ORDINAL 会丢中间候选
                    try:
                        if isinstance(values, range):
                            _full_len = len(values)
                        elif isinstance(values.get('values'), range):
                            _full_len = len(values['values'])
                        else:
                            _full_len = len(range(
                                values['start'], values['end'], _step))
                    except Exception:
                        _full_len = None
                    if _full_len is None or _full_len > 1000000 \
                            or _full_len != len(expanded):
                        raise ValueError(
                            f"参数维度 {name} 步长网格过大,拒绝展开搜索空间")
                import copy as _cp_spec
                specs.append(ParameterSpec(
                    name, OptParameterType.ORDINAL,
                    values=_cp_spec.deepcopy(list(expanded))
                ))
            elif all(isinstance(v, int) for v in expanded):
                specs.append(ParameterSpec(
                    name, OptParameterType.DISCRETE,
                    bounds=(int(min(expanded)), int(max(expanded)))
                ))
            else:
                import copy as _cp_spec
                specs.append(ParameterSpec(
                    name, OptParameterType.ORDINAL,
                    values=_cp_spec.deepcopy(list(expanded))
                ))
        return specs

    def _bayesian_optimization(
        self,
        objective_function: Callable,
        param_grid: Dict[str, Any],
        config: OptimizationConfig,
        run: OptimizationRun
    ) -> List[OptimizationResult]:
        """贝叶斯优化：使用统一 BayesianOptimizer 模块（GP+EI+GP重置+最近邻降级）"""
        from core.optimization import BayesianOptimizer, AcquisitionFunction

        run.total_iterations = config.max_iterations
        specs = self._param_grid_to_specs(param_grid)
        if not specs:
            raise ValueError('贝叶斯优化参数网格为空,拒绝[{}]假优化(iter190)')

        # scores are higher=better for every objective (drawdown=-abs(dd))

        metrics_map = {}

        def wrapped_objective(**kwargs):
            params_dict = kwargs
            metrics, score = objective_function(params_dict)
            key = tuple(sorted((k,type(v).__name__,v) for k,v in params_dict.items()))
            metrics_map[key] = __import__('copy').deepcopy(metrics)
            return score

        optimizer = BayesianOptimizer(
            specs,
            acquisition=AcquisitionFunction.EI,
            random_state=config.random_seed if config.random_seed is not None else 42,
        )

        result = optimizer.optimize(
            wrapped_objective,
            n_calls=config.max_iterations,
            maximize=True,
            early_stopping_rounds=config.early_stopping_rounds,
        )

        results = []
        for i, trial in enumerate(result.trials):
            key = tuple(sorted((k,type(v).__name__,v) for k,v in trial.params.items()))
            metrics = metrics_map.get(key)
            results.append(OptimizationResult(
                parameters=__import__('copy').deepcopy(trial.params),
                metrics=__import__('copy').deepcopy(metrics),
                score=trial.score,
                rank=i + 1,
            ))
            run.current_iteration = i + 1
            run.progress = (i + 1) / config.max_iterations

        return results
    
    def get_best_parameters(self, n_top: int = 5) -> List[Dict[str, Any]]:
        """获取最佳参数组合"""
        if isinstance(n_top, bool) or not isinstance(n_top, int) or n_top <= 0:
            return []
        run = self._current_run
        if not run or not run.results:
            return []
        if getattr(run, 'status', None) == 'failed':
            return []  # failed终态不得交付best参数
        import math as _math
        _res = [r for r in list(run.results)
                if isinstance(r.score, (int, float)) and not isinstance(r.score, bool)
                and _math.isfinite(r.score)]
        if not _res:
            return []

        sorted_results = sorted(_res, key=lambda x: x.score, reverse=True)
        
        import copy as _copy
        return [_copy.deepcopy(r.parameters) for r in sorted_results[:n_top]]
    
    def get_optimization_report(self) -> Optional[Dict[str, Any]]:
        """获取优化报告"""
        if not self._current_run:
            return None
        
        run = self._current_run
        
        _terminal = run.status in ('failed', 'partial', 'completed')
        _end = getattr(run, 'end_time', None)
        if _terminal and _end is not None:
            _duration = (_end - run.start_time).total_seconds()
        elif _terminal:
            _duration = None  # 终态无end_time:时长未评估,不以now永增冒充
        else:
            _duration = (datetime.now() - run.start_time).total_seconds()
        _failed = run.status == 'failed'
        report = {
            'run_id': run.run_id,
            'method': run.config.method.value,
            'objective': run.config.objective.value,
            'status': run.status,
            'total_iterations': run.total_iterations,
            'completed_iterations': run.current_iteration,
            'progress': run.progress,
            'duration_seconds': _duration,
            'end_time': _end.isoformat() if _end is not None else None,
            'assessed': bool(not _failed and run.best_result
                             and run.best_result.metrics is not None),
            'best_score': None,
            'best_parameters': None,
            'best_metrics': None,
        }

        if not _failed and run.best_result and run.best_result.metrics is not None:
            report['best_score'] = run.best_result.score
            import copy as _copy
            report['best_parameters'] = _copy.deepcopy(run.best_result.parameters)
            report['best_metrics'] = {
                'total_return': run.best_result.metrics.total_return,
                'sharpe_ratio': run.best_result.metrics.sharpe_ratio,
                'max_drawdown': run.best_result.metrics.max_drawdown,
                'win_rate': run.best_result.metrics.win_rate,
            }
        
        if run.error_message:
            report['error'] = run.error_message
        
        return report

    @staticmethod
    def _factory_warmup_mode(factory: Callable) -> Optional[str]:
        """How ``factory`` accepts the warmup contract, or None.

        Supported signatures:
          factory(data, warmup_bars=n)  -- first n rows are warmup prefix,
                                           score only the tail
          factory(data, score_start=idx) -- rows before idx are warmup
        **kwargs-only factories are NOT trusted: receiving kwargs does
        not prove tail-only scoring (ignored kwargs score warmup as OOS).
        A plain factory(data) cannot tell warmup from scored bars, so
        feeding it a warmup prefix would silently score in-sample bars
        as OOS; walk_forward_optimization refuses that combination.
        """
        try:
            params = inspect.signature(factory).parameters
        except (TypeError, ValueError):
            return None
        if "warmup_bars" in params:
            return "warmup_bars"
        if "score_start" in params:
            return "score_start"
        return None

    def _make_objective(self, factory, data_slice, warmup_bars: int,
                        mode: Optional[str]):
        if mode == "warmup_bars":
            return factory(data_slice, warmup_bars=warmup_bars)
        if mode == "score_start":
            return factory(data_slice, score_start=warmup_bars)
        return factory(data_slice)

    @staticmethod
    def _extract_daily_returns(metrics, test_index, test_size):
        """Normalise metrics.daily_returns to [(date, ret), ...] for the
        scored tail, or None when absent/misaligned (fail-closed: the
        caller must then not compound overlapping windows)."""
        raw = getattr(metrics, "daily_returns", None)
        if raw is None and isinstance(metrics, dict):
            raw = metrics.get("daily_returns")
        if raw is None:
            return None
        try:
            if hasattr(raw, "items"):  # Series or dict date -> return
                items = list(raw.items())
            else:  # sequence aligned to the test tail
                values = list(raw)
                if len(values) != test_size:
                    return None
                items = list(zip(test_index, values))
            out = []
            test_dates = set(test_index)
            for date, ret in items:
                if date not in test_dates:
                    return None  # dates outside scored tail: untrusted
                if isinstance(ret, bool) or isinstance(ret, str):
                    return None
                ret = float(ret)
                if not math.isfinite(ret) or ret < -1.0:
                    return None
                out.append((date, ret))
            if len(out) != test_size or len({d for d, _ in out}) != test_size:
                return None  # 重复日漏日:日期集合须与test tail完全相等
            pos = {d: i for i, d in enumerate(test_index)}
            out.sort(key=lambda kv: pos[kv[0]])
            return out
        except Exception:
            return None

    def walk_forward_optimization(
        self,
        data,
        param_grid: Dict[str, Any],
        objective_function_factory: Callable,
        train_size: int = 252,
        test_size: int = 63,
        step_size: int = 63,
        anchored: bool = True,
        purge_bars: int = 5,
        warmup_bars: int = 60,
        config: Optional[OptimizationConfig] = None
    ) -> Dict[str, Any]:
        """Walk-forward optimisation.

        Warmup: each test slice is ``warmup prefix + test tail`` where
        the prefix is the ``warmup_bars`` bars immediately before the
        test window (fewer at the series start). The factory must
        declare it scores only the tail -- factory(data, warmup_bars=n)
        or factory(data, score_start=n) (see _factory_warmup_mode).
        With warmup_bars > 0 and a plain factory(data) this raises
        instead of silently scoring in-sample warmup bars as OOS;
        pass warmup_bars=0 to keep the old cold-start behaviour.

        Overlap: step_size < test_size makes test windows overlap.
        Compounding per-window total_return would then count the
        overlapped days repeatedly, so aggregate compounded_oos_return
        is spliced per day (each OOS date counted once, first window
        wins) from metrics.daily_returns; when any window lacks usable
        daily returns it is None with overlapping_windows=True rather
        than a double-counted number. Use step_size >= test_size for
        plain per-window compounding.
        """
        if config is None:
            config = OptimizationConfig()
        for _n,_v in (('train_size',train_size),('test_size',test_size),('step_size',step_size),('purge_bars',purge_bars),('warmup_bars',warmup_bars)):
            if isinstance(_v,bool) or not isinstance(_v,int):
                raise ValueError(f"{_n} must be int")
        if train_size <= 0 or test_size <= 0 or step_size <= 0:
            raise ValueError("train/test/step sizes must be positive")
        if hasattr(data, 'columns'):
            from core.symbol_identity import validate_identity_columns as _vic
            _vic(data)  # 身份列冲突拒绝产出OOS结论
        if purge_bars < 0 or purge_bars >= train_size:
            raise ValueError("purge_bars must be in [0, train_size)")
        if warmup_bars < 0:
            raise ValueError("warmup_bars must be >= 0")
        # purge_bars: drop the last purge_bars of train so labels whose
        # horizon reaches into the test window cannot leak (set >= label
        # horizon, e.g. 5 for 5-day forward-return labels).

        mode = self._factory_warmup_mode(objective_function_factory)
        if warmup_bars > 0 and mode is None:
            raise ValueError(
                "warmup_bars>0 requires objective_function_factory to "
                "accept warmup_bars= or score_start= so only the test "
                "tail is scored; a plain factory(data) would score the "
                "in-sample warmup prefix as OOS. Update the factory or "
                "pass warmup_bars=0 for cold-start scoring.")

        # 单序列校验:面板(code-major)行切分会用未来截面选参评过去
        if hasattr(data, 'columns'):
            for _idc in ('code','symbol','stock_code','ts_code'):
                if _idc in data.columns and data[_idc].nunique(dropna=False) > 1:
                    raise ValueError('walk_forward 只接受单标的序列,面板须按日期切分')
            import pandas as _pd
            def _parse_wf_axis(_col):
                _s = data[_col]
                if _pd.api.types.is_numeric_dtype(_s) and not _pd.api.types.is_bool_dtype(_s):
                    # 数值YYYYMMDD须按%Y%m%d解析,裸to_datetime会变1970绕未来门
                    _txt = _s.map(lambda _v: str(int(_v)) if _pd.notna(_v) and float(_v) == int(float(_v)) else str(_v))
                    return _pd.to_datetime(_txt, format='%Y%m%d', errors='coerce')
                return _pd.to_datetime(_s, errors='coerce')
            _wf_axes = {}
            for _dc in ('date','datetime','trade_date','timestamp','time'):
                if _dc in data.columns:
                    _d = _parse_wf_axis(_dc)
                    _wf_axes[_dc] = _d
                    if _d.isna().any() or not _d.is_monotonic_increasing or _d.duplicated().any():
                        raise ValueError('walk_forward 日期列须严格递增且唯一')
                    from core.future_gate import axis_has_future as _ahf221
                    if _ahf221(_d, date_only=_dc in ('date','trade_date')):
                        raise ValueError('walk_forward 含未来日期,拒绝冒充样本外')
            # DatetimeIndex与日期列/日期列之间逐行互核,陈旧或冲突列不被掩盖
            _wf_refs = []
            if isinstance(data.index, _pd.DatetimeIndex):
                _wf_refs.append(('index', _pd.Series(data.index)))
            _wf_refs.extend(_wf_axes.items())
            if len(_wf_refs) > 1:
                def _wf_norm(_s):
                    _di = _pd.DatetimeIndex(_s)
                    return _di.tz_convert('UTC').tz_localize(None) if _di.tz is not None else _di
                _ref_name, _ref = _wf_refs[0]
                for _oth_name, _oth in _wf_refs[1:]:
                    if (_pd.DatetimeIndex(_ref).tz is None) != (_pd.DatetimeIndex(_oth).tz is None) \
                            or len(_ref) != len(_oth) \
                            or not (_wf_norm(_ref).values == _wf_norm(_oth).values).all():
                        raise ValueError(f'walk_forward 时间轴冲突: {_ref_name} vs {_oth_name}')
        _idx = getattr(data, 'index', None)
        if _idx is not None and len(_idx) > 1:
            if not _idx.is_monotonic_increasing or _idx.has_duplicates:
                raise ValueError('walk_forward 数据索引须严格递增且唯一')
            try:
                import pandas as _pd2
                from core.future_gate import axis_has_future as _ahf221
                if isinstance(_idx, _pd2.DatetimeIndex) and _ahf221(_idx):
                        raise ValueError('walk_forward 含未来日期,拒绝冒充样本外')
            except ValueError:
                raise
            except Exception:
                pass
        results: Dict[str, Any] = {
            "windows": [],
            "skipped_windows": 0,
            "oos_performance": [],
            "optimized_params": [],
            "aggregate_metrics": {},
            "warmup_bars": warmup_bars,
            "train_size": train_size,
            "test_size": test_size,
            "step_size": step_size,
            "overlapping_windows": step_size < test_size,
            "warnings": [],
        }
        if warmup_bars > 0:
            # 台账 B9: warmup 前缀含样本内 bar, factory 若在前缀内建仓,
            # 种子仓位带入 OOS 段 (入场价/成本在样本内)。指标预热合法
            # (PIT 已知), 仓位种子须披露, 不冒充纯 OOS 冷启动。
            results["warnings"].append(
                "warmup prefix is in-sample: indicator warmup is PIT-legal, "
                "but any position seeded inside the prefix carries into "
                "the OOS tail; OOS metrics are not cold-start pure")
            results["warmup_position_seeding"] = True
        if step_size < test_size:
            results["warnings"].append(
                "step_size < test_size: test windows overlap; "
                "compounded_oos_return is spliced per OOS day from "
                "daily_returns (None if unavailable), never compounded "
                "from overlapping window returns")

        from core.bool_parsing import strict_bool as _sb
        anchored = _sb(anchored)
        total_bars = len(data)
        _est_windows = max(0, (total_bars - train_size - test_size) // step_size + 1) if total_bars >= train_size + test_size else 0
        if _est_windows > 500:
            raise ValueError(f"walk_forward窗口数{_est_windows}超500预算,加大step_size")
        _oos_positions = set()
        start_idx = 0
        window_index = 0

        while start_idx + train_size + test_size <= total_bars:
            train_end = start_idx + train_size - purge_bars
            if anchored:
                train_data = data.iloc[:train_end]
            else:
                train_data = data.iloc[start_idx:train_end]

            test_start_idx = start_idx + train_size
            # Warmup prefix: bars immediately before the test window so
            # indicators/positions are not cold-started at the boundary.
            # The factory scores only the tail (warmup_bars/score_start);
            # warmup bars themselves are never part of OOS metrics.
            actual_warmup = min(warmup_bars, test_start_idx)
            test_data = data.iloc[test_start_idx - actual_warmup:
                                  test_start_idx + test_size]
            test_tail_index = data.index[test_start_idx:
                                         test_start_idx + test_size]

            train_objective = self._make_objective(
                objective_function_factory, train_data, 0, mode)
            train_run = self.optimize(train_objective, param_grid, config)

            if train_run.best_result is None:
                self.logger.warning(f"窗口 {window_index}: 训练段优化未找到有效结果，跳过")
                results["skipped_windows"] += 1
                results["warnings"].append(
                    f"window {window_index} skipped: no valid train result; "
                    "aggregate ratios exclude it (selection bias disclosed)")
                start_idx += step_size
                window_index += 1
                continue

            best_params = train_run.best_result.parameters
            train_score = train_run.best_result.score

            test_objective = self._make_objective(
                objective_function_factory, test_data, actual_warmup, mode)
            test_metrics, test_score = test_objective(best_params)
            daily_returns = self._extract_daily_returns(
                test_metrics, test_tail_index, test_size)

            oos_result = {
                "sharpe": test_metrics.sharpe_ratio,
                "total_return": test_metrics.total_return,
                "max_drawdown": test_metrics.max_drawdown,
                "win_rate": test_metrics.win_rate,
                "score": test_score,
                "warmup_bars": actual_warmup,
                "daily_returns": daily_returns,
            }

            train_data_index = train_data.index

            window = WalkForwardWindow(
                window_index=window_index,
                train_start=train_data_index[0],
                train_end=train_data_index[-1],
                test_start=test_tail_index[0],
                test_end=test_tail_index[-1],
                best_params=__import__('copy').deepcopy(best_params),
                train_metrics=train_run.best_result.metrics,
                test_metrics={k: v for k, v in oos_result.items()
                              if k != "daily_returns"},
                train_score=train_score,
                test_score=test_score,
                warmup_bars=actual_warmup,
                warmup_start=(test_data.index[0]
                              if actual_warmup > 0 else None),
                daily_returns=daily_returns,
            )

            _oos_positions.update(range(test_start_idx, test_start_idx + test_size))
            results["windows"].append(window)
            results["oos_performance"].append(oos_result)
            results["optimized_params"].append(__import__('copy').deepcopy(best_params))

            self.logger.info(
                f"窗口 {window_index}: "
                f"训练={train_data_index[0]}~{train_data_index[-1]} "
                f"warmup={actual_warmup}根 "
                f"测试={test_tail_index[0]}~{test_tail_index[-1]} "
                f"训练得分={train_score:.4f} OOS得分={test_score:.4f}"
            )

            start_idx += step_size
            window_index += 1

        if results["windows"]:
            results["aggregate_metrics"] = self._calculate_aggregate_metrics(results)
            results["aggregate_metrics"]["skipped_windows"] = \
                results["skipped_windows"]
            # oos_days=唯一OOS日数(重叠窗口不重复计);窗口根数和另报
            results["aggregate_metrics"]["oos_days"] = len(_oos_positions)
            results["aggregate_metrics"]["oos_window_bars"] = \
                test_size * len(results["windows"])
            import math as _m
            _valid=[w for w in results["oos_performance"] if all(self._metric_in_domain(k, w.get(k)) for k in ('sharpe','total_return','max_drawdown','win_rate','score'))]
            if len(_valid)<len(results["oos_performance"]):
                results["warnings"].append(f"{len(results['oos_performance'])-len(_valid)} OOS windows have non-finite/out-of-domain metrics (unevaluated)")
                results["degraded"]=True
            if not _valid:
                results["status"]="unevaluated"; results["degraded"]=True
        else:
            results["warnings"].append(
                "no walk-forward windows produced; aggregate_metrics empty "
                "is NOT a successful OOS evaluation")

        return results

    def evaluate_with_params(
        self,
        objective_function: Callable[[Dict[str, Any]], Tuple[TradingPerformanceMetrics, float]],
        params: Dict[str, Any]
    ) -> Dict[str, Any]:
        import copy as _cp_eval, math as _m_eval
        metrics, score = objective_function(_cp_eval.deepcopy(params))
        _raw = {
            "sharpe": getattr(metrics, 'sharpe_ratio', None),
            "total_return": getattr(metrics, 'total_return', None),
            "max_drawdown": getattr(metrics, 'max_drawdown', None),
            "win_rate": getattr(metrics, 'win_rate', None),
            "score": score,
        }
        _out, _bad = {}, []
        for _k, _v in _raw.items():
            if not self._metric_in_domain(_k, _v):
                _out[_k] = None  # NaN/Inf/bool/域外未评估,不原样交付假指标
                _bad.append(_k)
            else:
                _out[_k] = float(_v)
        _out['degraded'] = bool(_bad)
        _out['status'] = ('unevaluated' if len(_bad) == len(_raw)
                          else 'partial' if _bad else 'evaluated')
        if _bad:
            _out['unevaluated_fields'] = _bad
        return _out

    @staticmethod
    def _metric_in_domain(key, value) -> bool:
        """指标域(iter218):win_rate∈[0,1]、max_drawdown 幅度
        ∈[0,1](负号约定归一)、total_return>=-1(跌超100%
        不可能)、sharpe/score 有限。域外=不可能指标。"""
        import math as _m_dom
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not _m_dom.isfinite(float(value)):
            return False
        _v = float(value)
        if key == 'win_rate':
            return 0.0 <= _v <= 1.0
        if key == 'max_drawdown':
            return abs(_v) <= 1.0
        if key == 'total_return':
            return _v >= -1.0
        return True

    def _calculate_aggregate_metrics(self, results: Dict[str, Any]) -> Dict[str, Any]:
        windows = results.get("windows", [])
        if not windows:
            return {}

        total_windows = len(windows)
        import math as _m
        # 域外窗口整窗 unevaluated 不进聚合(iter218):win_rate=2/
        # max_drawdown=5/total_return=-2 之类不可能指标的窗口,
        # 其余指标也不得混入平均/复利冒充 OOS 表现
        _good_windows = [
            w for w in windows
            if isinstance(getattr(w, 'test_metrics', None), dict)
            and all(self._metric_in_domain(_k, w.test_metrics.get(_k))
                    for _k in ('sharpe', 'total_return',
                               'max_drawdown', 'win_rate'))]
        _unevaluated_windows = total_windows - len(_good_windows)
        def _valid(key):
            return [float(w.test_metrics[key]) for w in _good_windows]
        sharpe_values = _valid("sharpe")
        return_values = _valid("total_return")
        # 回撤生产口径为正幅度;负号约定归一为幅度,混合符号不抵消
        max_dd_values = [abs(v) for v in _valid("max_drawdown")]
        win_rate_values = _valid("win_rate")
        profitable_windows = sum(1 for v in return_values if v > 0)
        def _avg(vals):
            return sum(vals) / len(vals) if vals else None  # 缺失不填0进平均
        avg_sharpe = _avg(sharpe_values)
        avg_return = _avg(return_values)
        avg_max_dd = _avg(max_dd_values)
        avg_win_rate = _avg(win_rate_values)

        # Compounded OOS return and worst window DD: averages alone hide
        # both (avg DD understates the worst window; avg return is not
        # what sequential OOS windows earn).
        overlapping = __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(results.get("overlapping_windows"))
        spliced_daily = None
        if overlapping:
            # Splice per OOS day: each date counted once (first window
            # wins, i.e. the model actually live on that day). Any
            # window without usable daily returns -> fail-closed None,
            # never compound overlapping window total_returns.
            seen = {}
            for w in windows:
                if not w.daily_returns:
                    seen = None
                    break
                for date, ret in w.daily_returns:
                    if date not in seen:
                        seen[date] = ret
            if seen:
                try:
                    spliced_daily = sorted(seen.items(),
                                           key=lambda kv: kv[0])
                except TypeError:  # mixed-type index labels
                    spliced_daily = sorted(seen.items(),
                                           key=lambda kv: str(kv[0]))
                if any(isinstance(ret, bool)
                       or not isinstance(ret, (int, float))
                       or not _m.isfinite(float(ret))
                       or float(ret) < -1.0
                       for _, ret in spliced_daily) \
                        or _unevaluated_windows:
                    compounded_oos = None  # 不可能日收益/域外窗不复利
                else:
                    compounded = 1.0
                    for _, ret in spliced_daily:
                        compounded *= (1.0 + ret)
                    compounded_oos = compounded - 1.0
            else:
                compounded_oos = None
        elif len(return_values) == total_windows:
            compounded = 1.0
            for v in return_values:
                compounded *= (1.0 + v)
            compounded_oos = compounded - 1.0
        else:
            compounded_oos = None  # 有窗口缺失收益不复利冒充全程
        if _unevaluated_windows:
            spliced_daily = None  # 域外窗在内拼接日收益不交付冒充OOS
        return {
            "total_windows": total_windows,
            "unevaluated_windows": _unevaluated_windows,
            "degraded": bool(_unevaluated_windows),
            "profitable_windows": profitable_windows,
            "profitable_ratio": profitable_windows / len(return_values) if return_values else None,
            "valid_counts": {"sharpe": len(sharpe_values), "total_return": len(return_values), "max_drawdown": len(max_dd_values), "win_rate": len(win_rate_values)},
            "avg_sharpe": avg_sharpe,
            "avg_total_return": avg_return,
            "compounded_oos_return": compounded_oos,
            "overlapping_windows": overlapping,
            "oos_spliced_days": (len(spliced_daily)
                                 if spliced_daily else None),  # 无daily=None未评估,不冒充0
            "oos_daily_returns": spliced_daily,
            "avg_max_drawdown": avg_max_dd,
            "worst_max_drawdown": max(max_dd_values) if max_dd_values else None,
            "avg_win_rate": avg_win_rate,
            "min_sharpe": min(sharpe_values) if sharpe_values else None,
            "max_sharpe": max(sharpe_values) if sharpe_values else None,
            "min_return": min(return_values) if return_values else None,
            "max_return": max(return_values) if return_values else None,
            "sharpe_std": self._calculate_std(sharpe_values),
            "return_std": self._calculate_std(return_values),
        }

    def _calculate_std(self, values: List[float]):
        if not values:
            return None
        mean = sum(values) / len(values)
        variance = sum((v - mean) ** 2 for v in values) / len(values)
        return variance ** 0.5

    def _check_overfitting(self, train_result: dict, walk_forward_result: dict = None) -> dict:
        """过拟合检查(iter190类型校验+口径标注):启发式(Sharpe异常/
        数据参数比)只是partial,样本外对比才是evaluated;
        类型非法一律unevaluated不抛TypeError也不假False。"""
        warnings = []
        basis = []
        is_overfit = False
        import math as _m
        def _uneval(_msg):
            return {'is_overfit': None, 'status': 'unevaluated',
                    'basis': basis, 'warnings': warnings + [_msg]}
        if not isinstance(train_result, dict):
            return _uneval('train_result须dict,过拟合未评估')
        if walk_forward_result is not None and not isinstance(walk_forward_result, dict):
            return _uneval('walk_forward_result须dict/None,过拟合未评估')
        train_sharpe = train_result.get('sharpe_ratio')  # 缺失=None未评估,不默认0判不过拟合
        if not isinstance(train_sharpe, (int, float)) or isinstance(train_sharpe, bool) or not _m.isfinite(train_sharpe):
            return _uneval('训练Sharpe非有限/非数值,过拟合未评估')
        def _count(_name):
            _v = train_result.get(_name, 0)
            if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                    or not _m.isfinite(_v) or _v < 0 or int(_v) != _v:
                return None
            return int(_v)
        train_bars, n_params = _count('train_bars'), _count('n_params')
        if train_bars is None or n_params is None:
            return _uneval('train_bars/n_params须非负整数,过拟合未评估')
        basis.append('train_sharpe_heuristic')
        if train_sharpe > 3.0:
            warnings.append(f'训练集Sharpe={train_sharpe:.2f}异常高，可能过拟合')
            is_overfit = True
        if train_bars > 0 and n_params > 0:
            basis.append('bars_per_param_ratio')
            if train_bars / n_params < 30:
                warnings.append(f'数据点/参数比={train_bars/n_params:.1f}<30，过拟合风险高')
                is_overfit = True
        _oos_evaluated = False
        _wf_degraded = False
        if walk_forward_result:
            _agg = walk_forward_result.get('aggregate_metrics', {})
            if _agg is None:
                _agg = {}
            if not isinstance(_agg, dict):
                return _uneval('aggregate_metrics须dict,过拟合未评估')
            # WF 降级/未评估/跳过窗口不得报 evaluated(iter223):
            # degraded/status/skipped/unevaluated 任一出现至多
            # partial 并 warning 披露,不被 avg_sharpe 洗白
            from core.bool_parsing import markers_bad as _mb_wf
            _wf_reasons = []
            if _mb_wf(walk_forward_result.get,
                      lambda _k: _k in walk_forward_result) \
                    or _mb_wf(_agg.get, lambda _k: _k in _agg):
                _wf_reasons.append('degraded标记')
            for _src in (walk_forward_result, _agg):
                _st_wf = _src.get('status')
                if isinstance(_st_wf, str) and _st_wf.strip().lower() \
                        in ('unevaluated', 'partial', 'skipped',
                            'degraded', 'failed', 'incomplete'):
                    _wf_reasons.append(f'status={_st_wf.strip().lower()}')
                for _ck_wf in ('skipped_windows', 'unevaluated_windows',
                               'skipped', 'unevaluated'):
                    _cv_wf = _src.get(_ck_wf)
                    if isinstance(_cv_wf, bool):
                        if _cv_wf:
                            _wf_reasons.append(_ck_wf)
                    elif isinstance(_cv_wf, (int, float)) \
                            and _m.isfinite(_cv_wf) and _cv_wf > 0:
                        _wf_reasons.append(f'{_ck_wf}={_cv_wf:g}')
                    elif _cv_wf is not None and _ck_wf in _src \
                            and not isinstance(_cv_wf, (int, float)):
                        _wf_reasons.append(f'{_ck_wf}非法')
            if _wf_reasons:
                _wf_degraded = True
                warnings.append(
                    'walk_forward降级/跳过('
                    + ','.join(dict.fromkeys(_wf_reasons))
                    + '),过拟合至多partial评估')
            basis.append('walk_forward_oos')
            oos_sharpe = _agg.get('avg_sharpe')
            if oos_sharpe is not None and (not isinstance(oos_sharpe, (int, float)) or isinstance(oos_sharpe, bool) or not _m.isfinite(oos_sharpe)):
                warnings.append('样本外Sharpe非有限,无法验证过拟合'); is_overfit = True; oos_sharpe = None
            if oos_sharpe is None:
                warnings.append('样本外Sharpe缺失，无法验证过拟合')
                is_overfit = True
            else:
                _oos_evaluated = True
                if oos_sharpe <= 0:
                    warnings.append(
                        f'样本外Sharpe={oos_sharpe:.2f}<=0，样本内收益样本外不成立，严重过拟合')
                    is_overfit = True
                elif train_sharpe > 0:
                    degradation = (train_sharpe - oos_sharpe) / train_sharpe
                    if degradation > 0.5:
                        warnings.append(f'样本外Sharpe退化{degradation:.0%}，严重过拟合')
                        is_overfit = True
                    elif degradation > 0.3:
                        warnings.append(f'样本外Sharpe退化{degradation:.0%}，可能存在过拟合')
            oos_return = _agg.get('compounded_oos_return', _agg.get('avg_total_return'))
            if oos_return is not None and (not isinstance(oos_return, (int, float)) or isinstance(oos_return, bool) or not _m.isfinite(oos_return)):
                warnings.append('样本外收益非有限,无法验证'); is_overfit = True
            elif oos_return is not None and oos_return < 0:
                warnings.append(
                    f'样本外复合收益={oos_return:.2%}<0，策略样本外亏损')
                is_overfit = True
        if _oos_evaluated and not _wf_degraded:
            return {'is_overfit': is_overfit, 'status': 'evaluated',
                    'basis': basis, 'warnings': warnings}
        if walk_forward_result:
            # 有WF但OOS缺失/非有限:已报警,口径仍非完整评估
            return {'is_overfit': is_overfit, 'status': 'partial',
                    'basis': basis, 'warnings': warnings}
        if train_bars > 0 and n_params > 0 or train_sharpe > 3.0:
            warnings.append('无样本外验证,仅启发式检查(partial),不得当完整过拟合评估')
            return {'is_overfit': is_overfit, 'status': 'partial',
                    'basis': basis, 'warnings': warnings}
        return {'is_overfit': None, 'status': 'unevaluated', 'basis': basis,
                'warnings': warnings + ['无样本外/样本量信息,过拟合未评估']}



def create_objective_function(
    strategy_service,
    strategy_id: str,
    market_data,
    context,
    objective: OptimizationObjective = OptimizationObjective.MAXIMIZE_SHARPE
) -> Callable[[Dict[str, Any]], Tuple[TradingPerformanceMetrics, float]]:
    """创建目标函数"""
    
    def objective_function(params: Dict[str, Any]) -> Tuple[TradingPerformanceMetrics, float]:
        try:
            result = strategy_service.run_backtest_with_params(
                strategy_id, market_data, context, params
            )
            
            # 完整回执互核:status=completed但success=False/degraded/
            # partial/error并存不得选优,异常抛错计失败组合
            from core.bool_parsing import receipt_ok as _rok_obj
            if isinstance(result, dict) and result.get('status') == 'completed' \
                    and _rok_obj(result):
                metrics = result.get('metrics')
                if metrics is None:
                    raise RuntimeError('objective: completed but metrics missing')
                
                if objective == OptimizationObjective.MAXIMIZE_SHARPE:
                    score = metrics.sharpe_ratio
                elif objective == OptimizationObjective.MAXIMIZE_RETURN:
                    score = metrics.total_return
                elif objective == OptimizationObjective.MINIMIZE_DRAWDOWN:
                    # higher=better; abs() so sign convention of
                    # max_drawdown (positive fraction vs negative)
                    # cannot flip the ranking
                    score = -abs(metrics.max_drawdown)
                elif objective == OptimizationObjective.MAXIMIZE_WIN_RATE:
                    score = metrics.win_rate
                else:
                    raise ValueError(f"未知优化目标拒绝静默回退Sharpe: {objective!r}")
                
                import math as _m_obj
                if isinstance(score, bool) or not isinstance(score, (int, float)) \
                        or not _m_obj.isfinite(float(score)):
                    raise RuntimeError(f'objective: score非有限拒绝选优: {score!r}')
                return metrics, float(score)
            else:
                _st = result.get('status') if isinstance(result, dict) else type(result).__name__
                raise RuntimeError(f"objective: backtest not completed/receipt conflict: {_st}")
        except Exception as e:
            logger.error(f"目标函数执行失败: {e}")
            raise
    
    return objective_function
