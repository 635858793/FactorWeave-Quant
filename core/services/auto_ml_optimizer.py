# -*- coding: utf-8 -*-
"""
AutoML超参数优化模块
支持贝叶斯优化、随机搜索和网格搜索
"""
from typing import Dict, Any, Optional, List, Callable, Tuple
from loguru import logger
import numpy as np
from dataclasses import dataclass, field
from enum import Enum
import copy
import time


class OptimizationMethod(Enum):
    BAYESIAN = "bayesian"
    RANDOM_SEARCH = "random_search"
    GRID_SEARCH = "grid_search"


class ObjectiveType(Enum):
    MAXIMIZE = "maximize"
    MINIMIZE = "minimize"


@dataclass
class ParameterSpace:
    """参数空间定义(构造校验:未知 type/坏界/空类别抛错,不静默 default)"""
    name: str
    type: str
    low: Optional[float] = None
    high: Optional[float] = None
    values: Optional[List[Any]] = None
    default: Any = None

    _TYPES = ('uniform', 'loguniform', 'categorical', 'int_uniform')

    def __post_init__(self):
        import math as _m
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError(f"ParameterSpace name非法: {self.name!r}")
        if self.type not in self._TYPES:
            raise ValueError(f"ParameterSpace未知type拒绝静默default: {self.type!r}")
        if self.type == 'categorical':
            if not isinstance(self.values, (list, tuple)) or len(self.values) == 0:
                raise ValueError("categorical values须非空list/tuple")
            self.values = list(self.values)
            if self.default is not None and self.default not in self.values:
                raise ValueError(f"categorical default不在values: {self.default!r}")
            return
        for _k, _v in (('low', self.low), ('high', self.high)):
            if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                    or not _m.isfinite(float(_v)):
                raise ValueError(f"{self.type} {_k}须有限数: {_v!r}")
        if not float(self.low) < float(self.high):
            raise ValueError(f"{self.type} 须low<high: {self.low!r}..{self.high!r}")
        if self.type == 'loguniform' and float(self.low) <= 0:
            raise ValueError(f"loguniform low须>0: {self.low!r}")
        if self.type == 'int_uniform':
            if int(self.low) != self.low or int(self.high) != self.high:
                raise ValueError(f"int_uniform界须整数: {self.low!r}..{self.high!r}")
            self.low, self.high = int(self.low), int(self.high)
        if self.default is not None and (
                isinstance(self.default, bool)
                or not isinstance(self.default, (int, float))
                or not _m.isfinite(float(self.default))):
            raise ValueError(f"default须有限数或None: {self.default!r}")

    def sample(self, method: str = "random", rng=None) -> Any:
        """从参数空间采样 (own Generator; never reseed global RNG)"""
        # 构造后被篡改的空间同样拒绝,不静默 default
        self.__post_init__()
        rng = rng if rng is not None else np.random.default_rng()
        if self.type == "uniform":
            return rng.uniform(self.low, self.high)
        elif self.type == "loguniform":
            return np.exp(rng.uniform(np.log(self.low), np.log(self.high)))
        elif self.type == "categorical":
            return self.values[int(rng.integers(0, len(self.values)))]
        elif self.type == "int_uniform":
            return int(rng.integers(self.low, self.high + 1))
        raise ValueError(f"ParameterSpace未知type: {self.type!r}")


@dataclass
class OptimizationResult:
    """优化结果"""
    best_params: Dict[str, Any]
    best_score: float
    all_trials: List[Dict[str, Any]]
    method: OptimizationMethod
    total_iterations: int
    elapsed_time: float


class AutoMLOptimizer:
    """AutoML超参数优化器"""
    
    SUPPORTED_ALGORITHMS = {
        'xgboost': {
            'n_estimators': ParameterSpace('n_estimators', 'int_uniform', 50, 500, default=100),
            'max_depth': ParameterSpace('max_depth', 'int_uniform', 3, 12, default=6),
            'learning_rate': ParameterSpace('learning_rate', 'loguniform', 0.01, 0.3, default=0.1),
            'min_child_weight': ParameterSpace('min_child_weight', 'uniform', 1, 10, default=1),
            'subsample': ParameterSpace('subsample', 'uniform', 0.5, 1.0, default=1.0),
            'colsample_bytree': ParameterSpace('colsample_bytree', 'uniform', 0.5, 1.0, default=1.0),
            'reg_alpha': ParameterSpace('reg_alpha', 'loguniform', 1e-4, 10, default=0),
            'reg_lambda': ParameterSpace('reg_lambda', 'loguniform', 1e-4, 10, default=1),
        },
        'lightgbm': {
            'n_estimators': ParameterSpace('n_estimators', 'int_uniform', 50, 500, default=100),
            'max_depth': ParameterSpace('max_depth', 'int_uniform', 3, 12, default=6),
            'learning_rate': ParameterSpace('learning_rate', 'loguniform', 0.01, 0.3, default=0.1),
            'num_leaves': ParameterSpace('num_leaves', 'int_uniform', 20, 100, default=31),
            'min_child_samples': ParameterSpace('min_child_samples', 'int_uniform', 5, 50, default=20),
            'subsample': ParameterSpace('subsample', 'uniform', 0.5, 1.0, default=1.0),
            'colsample_bytree': ParameterSpace('colsample_bytree', 'uniform', 0.5, 1.0, default=1.0),
            'reg_alpha': ParameterSpace('reg_alpha', 'loguniform', 1e-4, 10, default=0),
            'reg_lambda': ParameterSpace('reg_lambda', 'loguniform', 1e-4, 10, default=0),
        },
        'random_forest': {
            'n_estimators': ParameterSpace('n_estimators', 'int_uniform', 50, 500, default=100),
            'max_depth': ParameterSpace('max_depth', 'int_uniform', 5, 30, default=10),
            'min_samples_split': ParameterSpace('min_samples_split', 'int_uniform', 2, 20, default=2),
            'min_samples_leaf': ParameterSpace('min_samples_leaf', 'int_uniform', 1, 10, default=1),
            'max_features': ParameterSpace('max_features', 'categorical', values=['sqrt', 'log2', None], default='sqrt'),
        },
        'gradient_boosting': {
            'n_estimators': ParameterSpace('n_estimators', 'int_uniform', 50, 500, default=100),
            'max_depth': ParameterSpace('max_depth', 'int_uniform', 3, 10, default=5),
            'learning_rate': ParameterSpace('learning_rate', 'loguniform', 0.01, 0.3, default=0.1),
            'min_samples_split': ParameterSpace('min_samples_split', 'int_uniform', 2, 20, default=2),
            'min_samples_leaf': ParameterSpace('min_samples_leaf', 'int_uniform', 1, 10, default=1),
            'subsample': ParameterSpace('subsample', 'uniform', 0.5, 1.0, default=1.0),
        },
        'svm': {
            'C': ParameterSpace('C', 'loguniform', 1e-3, 100, default=1.0),
            'kernel': ParameterSpace('kernel', 'categorical', values=['rbf', 'linear', 'poly'], default='rbf'),
            'gamma': ParameterSpace('gamma', 'categorical', values=['scale', 'auto', 0.01, 0.1, 1], default='scale'),
        },
        'sgd': {
            'alpha': ParameterSpace('alpha', 'loguniform', 1e-6, 1e-1, default=1e-4),
            'learning_rate': ParameterSpace('learning_rate', 'categorical', values=['constant', 'optimal', 'invscaling', 'adaptive'], default='constant'),
            'eta0': ParameterSpace('eta0', 'loguniform', 1e-4, 1, default=0.01),
            'penalty': ParameterSpace('penalty', 'categorical', values=['none', 'l1', 'l2', 'elasticnet'], default='l2'),
            'l1_ratio': ParameterSpace('l1_ratio', 'uniform', 0, 1, default=0.15),
        }
    }
    
    def __init__(
        self,
        algorithm: str,
        method: OptimizationMethod = OptimizationMethod.RANDOM_SEARCH,
        n_iter: int = 30,
        cv: int = 3,
        scoring: str = 'accuracy',
        objective: ObjectiveType = ObjectiveType.MAXIMIZE,
        random_state: int = 42,
        n_jobs: int = -1,
        label_horizon: int = 1
    ):
        # 构造校验:cv/label_horizon bool/inf/截断拒绝,不钳制冒充
        if isinstance(cv, bool) or (isinstance(cv, (int, float)) and not isinstance(cv, int)) \
                or (isinstance(cv, int) and not (2 <= cv <= 100)) \
                or (not isinstance(cv, int) and not callable(getattr(cv, 'split', None))):
            raise ValueError(f"cv须2..100整数或带split的CV对象: {cv!r}")
        if isinstance(label_horizon, bool) or not isinstance(label_horizon, int) \
                or not (0 <= label_horizon <= 1000):
            raise ValueError(f"label_horizon须0..1000整数: {label_horizon!r}")
        if not isinstance(method, OptimizationMethod):
            raise ValueError(f"method须OptimizationMethod: {method!r}")
        if not isinstance(objective, ObjectiveType):
            raise ValueError(f"objective须ObjectiveType: {objective!r}")
        if not isinstance(scoring, str) or not scoring.strip():
            raise ValueError(f"scoring须非空字符串: {scoring!r}")
        if random_state is not None and (isinstance(random_state, bool)
                or not isinstance(random_state, int) or random_state < 0):
            raise ValueError(f"random_state须非负整数或None: {random_state!r}")
        if isinstance(n_jobs, bool) or not isinstance(n_jobs, int) \
                or n_jobs == 0 or not (-1 <= n_jobs <= 64):
            raise ValueError(f"n_jobs须-1或1..64整数: {n_jobs!r}")
        self.algorithm = algorithm
        self.method = method
        self.n_iter = n_iter
        self.cv = cv
        self.scoring = scoring
        self.objective = objective
        self.random_state = random_state
        self.n_jobs = n_jobs
        # Label horizon (bars) for purge gap: a train label at t reads
        # prices to t+horizon+1 (entry t+1), so CV folds need
        # gap=horizon+1 or train labels peek into the test fold.
        self.label_horizon = label_horizon
        
        if algorithm not in self.SUPPORTED_ALGORITHMS:
            raise ValueError(f'未知algorithm拒绝空空间假成功: {algorithm}')
        if isinstance(n_iter,bool) or not isinstance(n_iter,int) or not 1<=n_iter<=10000:
            raise ValueError('n_iter须1..10000整数')
        import copy as _copy
        self.param_space = _copy.deepcopy(self.SUPPORTED_ALGORITHMS[algorithm])
        self.trials: List[Dict[str, Any]] = []
        self.best_score = -float('inf') if objective == ObjectiveType.MAXIMIZE else float('inf')
        self.best_params: Dict[str, Any] = {}
        
        self._rng = np.random.default_rng(random_state)
    
    def _sample_params(self) -> Dict[str, Any]:
        """随机采样参数"""
        params = {}
        for name, space in self.param_space.items():
            params[name] = space.sample(rng=self._rng)
        return params
    
    def _cross_validate(self, params: Dict[str, Any], X: np.ndarray, y: np.ndarray, 
                       model_factory: Callable) -> float:
        """交叉验证评估"""
        from sklearn.model_selection import TimeSeriesSplit, cross_val_score

        try:
            model = model_factory(params)
            # R7: int cv meant plain KFold — training folds included
            # future bars (time-series leakage). Always time-ordered.
            cv = TimeSeriesSplit(
                n_splits=self.cv,
                gap=self.label_horizon + 1 if self.label_horizon else 0,
            ) if isinstance(self.cv, int) else self.cv
            scores = cross_val_score(
                model, X, y,
                cv=cv,
                scoring=self.scoring,
                n_jobs=self.n_jobs
            )
            return float(np.mean(scores))
        except Exception as e:
            # R7: returning best_score masked CV failure as success and
            # poisoned the search. Fail closed with -inf.
            logger.warning(f"交叉验证失败: {e}")
            # 失败哨兵须与目标同向:MIN时-inf会被判最佳(编造)
            return float('-inf') if self.objective==ObjectiveType.MAXIMIZE else float('inf')
    
    def _build_search_space(self):
        """构建 skopt 搜索空间"""
        from skopt.space import Real, Integer, Categorical

        dimensions = []
        for name, space in self.param_space.items():
            if space.type == "uniform":
                dimensions.append(Real(space.low, space.high, name=name))
            elif space.type == "loguniform":
                dimensions.append(Real(space.low, space.high, prior="log-uniform", name=name))
            elif space.type == "categorical":
                dimensions.append(Categorical(space.values, name=name))
            elif space.type == "int_uniform":
                dimensions.append(Integer(space.low, space.high, name=name))
        return dimensions

    def _sample_params_from_skopt(self, skopt_params: list) -> Dict[str, Any]:
        params = {}
        for (name, space), val in zip(self.param_space.items(), skopt_params):
            if space.type == "int_uniform":
                params[name] = int(val)
            else:
                params[name] = val
        return params

    def optimize(
        self, 
        X: np.ndarray, 
        y: np.ndarray,
        model_factory: Callable[[Dict[str, Any]], Any],
        callbacks: Optional[List[Callable]] = None
    ) -> OptimizationResult:
        """
        执行超参数优化
        
        Args:
            X: 特征数据
            y: 标签数据
            model_factory: 模型工厂函数，接受参数返回模型实例
            callbacks: 迭代回调函数列表
            
        Returns:
            OptimizationResult: 优化结果
        """
        import time
        start_time = time.time()
        
        logger.info(f"开始{self.algorithm}超参数优化，方法: {self.method.value}, 迭代次数: {self.n_iter}")
        
        self.trials = []
        self.best_params = {}  # 二次优化不残留上一轮参数配本轮失败分数
        self.best_score = -float('inf') if self.objective == ObjectiveType.MAXIMIZE else float('inf')

        if self.method == OptimizationMethod.BAYESIAN:
            return self._bayesian_optimize(X, y, model_factory, callbacks, start_time)

        if self.method == OptimizationMethod.GRID_SEARCH:
            return self._grid_search(X, y, model_factory, callbacks, start_time)
        
        return self._random_search_optimize(X, y, model_factory, callbacks, start_time)

    def _bayesian_optimize(
        self,
        X: np.ndarray,
        y: np.ndarray,
        model_factory: Callable[[Dict[str, Any]], Any],
        callbacks: Optional[List[Callable]],
        start_time: float
    ) -> OptimizationResult:
        try:
            from skopt import gp_minimize
            from skopt.utils import use_named_args
            from skopt.callbacks import VerboseCallback
            _skopt_available = True
            logger.info("使用 skopt.gp_minimize 进行贝叶斯优化")
        except ImportError:
            _skopt_available = False
            logger.warning("skopt 不可用，降级到随机搜索")
            return self._random_search_optimize(X, y, model_factory, callbacks, start_time)

        try:
            dimensions = self._build_search_space()

            @use_named_args(dimensions)
            def objective(**params):
                score = self._cross_validate(params, X, y, model_factory)

                is_best = (
                    (self.objective == ObjectiveType.MAXIMIZE and score > self.best_score) or
                    (self.objective == ObjectiveType.MINIMIZE and score < self.best_score)
                )
                if is_best:
                    self.best_score = score
                    self.best_params = copy.deepcopy(params)
                    logger.info(f"贝叶斯优化: 新最佳分数 {score:.4f}, 参数: {params}")

                trial = {
                    'iteration': len(self.trials) + 1,
                    'params': copy.deepcopy(params),
                    'score': score,
                    'is_best': is_best
                }
                self.trials.append(trial)

                if callbacks:
                    for callback in callbacks:
                        try:
                            callback(len(self.trials), self.n_iter, params, score,
                                     self.best_params, self.best_score)
                        except Exception as e:
                            logger.warning(f"回调函数执行失败: {e}")

                _r = -score if self.objective == ObjectiveType.MAXIMIZE else score
                return _r if _r==_r and abs(_r)!=float('inf') else 1e18

            res = gp_minimize(
                objective,
                dimensions,
                n_calls=self.n_iter,
                n_initial_points=min(10, self.n_iter),
                random_state=self.random_state,
                n_jobs=1,
                verbose=False
            )

            elapsed_time = time.time() - start_time
            logger.info(f"贝叶斯优化完成，最佳分数: {self.best_score:.4f}, 最佳参数: {self.best_params}")

            return OptimizationResult(
                best_params=copy.deepcopy(self.best_params),
                best_score=self.best_score,
                all_trials=copy.deepcopy(self.trials),
                method=self.method,
                total_iterations=len(self.trials),
                elapsed_time=elapsed_time
            )

        except Exception as e:
            logger.warning(f"贝叶斯优化失败: {e}，降级到随机搜索")
            self.trials = []
            self.best_score = -float('inf') if self.objective == ObjectiveType.MAXIMIZE else float('inf')
            self.best_params = {}
            return self._random_search_optimize(X, y, model_factory, callbacks, start_time)

    def _random_search_optimize(
        self,
        X: np.ndarray,
        y: np.ndarray,
        model_factory: Callable[[Dict[str, Any]], Any],
        callbacks: Optional[List[Callable]],
        start_time: float
    ) -> OptimizationResult:
        import time

        for i in range(self.n_iter):
            params = self._sample_params()
            
            score = self._cross_validate(params, X, y, model_factory)
            
            is_best = (
                (self.objective == ObjectiveType.MAXIMIZE and score > self.best_score) or
                (self.objective == ObjectiveType.MINIMIZE and score < self.best_score)
            )
            
            if is_best:
                self.best_score = score
                self.best_params = copy.deepcopy(params)
                logger.info(f"迭代 {i+1}/{self.n_iter}: 新最佳分数 {score:.4f}, 参数: {params}")
            else:
                logger.debug(f"迭代 {i+1}/{self.n_iter}: 分数 {score:.4f}")
            
            trial = {
                'iteration': i + 1,
                'params': params,
                'score': score,
                'is_best': is_best
            }
            self.trials.append(trial)
            
            if callbacks:
                for callback in callbacks:
                    try:
                        callback(i + 1, self.n_iter, params, score, self.best_params, self.best_score)
                    except Exception as e:
                        logger.warning(f"回调函数执行失败: {e}")
        
        elapsed_time = time.time() - start_time
        
        logger.info(f"优化完成，最佳分数: {self.best_score:.4f}, 最佳参数: {self.best_params}")
        
        return OptimizationResult(
            best_params=copy.deepcopy(self.best_params),
            best_score=self.best_score,
            all_trials=copy.deepcopy(self.trials),
            method=self.method,
            total_iterations=self.n_iter,
            elapsed_time=elapsed_time
        )

    def _grid_search(
        self,
        X: np.ndarray,
        y: np.ndarray,
        model_factory: Callable[[Dict[str, Any]], Any],
        callbacks: Optional[List[Callable]],
        start_time: float
    ) -> OptimizationResult:
        import time
        from itertools import product

        param_names = list(self.param_space.keys())
        value_lists = []
        for name, space in self.param_space.items():
            if space.type == "categorical":
                value_lists.append(space.values)
            elif space.type == "int_uniform":
                step = max(1, (space.high - space.low) // min(10, self.n_iter))
                value_lists.append(list(range(int(space.low), int(space.high) + 1, step)))
            elif space.type in ("uniform", "loguniform"):
                value_lists.append(list(np.linspace(space.low, space.high, min(5, self.n_iter))))

        from itertools import islice
        _total_combos=1
        for _vl in value_lists: _total_combos*=len(_vl)
        total = min(_total_combos, self.n_iter)
        # 流式取前n个,禁全物化(默认空间171万组合)
        for i, combo in enumerate(islice(product(*value_lists), total)):
            params = {name: val for name, val in zip(param_names, combo)}
            if any(space.type == "int_uniform" for space in self.param_space.values()):
                params = {k: int(v) if self.param_space[k].type == "int_uniform" else v
                          for k, v in params.items()}

            score = self._cross_validate(params, X, y, model_factory)

            is_best = (
                (self.objective == ObjectiveType.MAXIMIZE and score > self.best_score) or
                (self.objective == ObjectiveType.MINIMIZE and score < self.best_score)
            )

            if is_best:
                self.best_score = score
                self.best_params = copy.deepcopy(params)
                logger.info(f"网格搜索 [{i+1}/{total}]: 新最佳分数 {score:.4f}, 参数: {params}")
            else:
                logger.debug(f"网格搜索 [{i+1}/{total}]: 分数 {score:.4f}")

            trial = {
                'iteration': i + 1,
                'params': params,
                'score': score,
                'is_best': is_best
            }
            self.trials.append(trial)

            if callbacks:
                for callback in callbacks:
                    try:
                        callback(i + 1, total, params, score, self.best_params, self.best_score)
                    except Exception as e:
                        logger.warning(f"回调函数执行失败: {e}")

        elapsed_time = time.time() - start_time
        logger.info(f"网格搜索完成，最佳分数: {self.best_score:.4f}, 最佳参数: {self.best_params}")

        return OptimizationResult(
            best_params=copy.deepcopy(self.best_params),
            best_score=self.best_score,
            all_trials=copy.deepcopy(self.trials),
            method=self.method,
            total_iterations=len(self.trials),
            elapsed_time=elapsed_time
        )
    
    def get_param_config(self) -> Dict[str, Any]:
        """获取当前参数配置"""
        return {
            'algorithm': self.algorithm,
            'method': self.method.value,
            'n_iter': self.n_iter,
            'cv': self.cv,
            'scoring': self.scoring,
            'objective': self.objective.value,
            'random_state': self.random_state
        }
    
    @classmethod
    def get_supported_algorithms(cls) -> List[str]:
        """获取支持的算法列表"""
        return list(cls.SUPPORTED_ALGORITHMS.keys())
    
    @classmethod
    def get_algorithm_params(cls, algorithm: str) -> Dict[str, ParameterSpace]:
        """获取指定算法的参数空间"""
        import copy as _c; return _c.deepcopy(cls.SUPPORTED_ALGORITHMS.get(algorithm, {}))
    
    @classmethod
    def register_algorithm(cls, name: str, param_space: Dict[str, ParameterSpace]):
        """注册新算法"""
        if name not in cls.SUPPORTED_ALGORITHMS and len(cls.SUPPORTED_ALGORITHMS)>=256: raise ValueError('算法表容量耗尽')
        import copy as _c; cls.SUPPORTED_ALGORITHMS[name] = _c.deepcopy(param_space)
        logger.info(f"已注册新算法: {name}")
