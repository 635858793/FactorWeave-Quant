"""
智能模型选择器配置管理
"""

import os
import json
import copy as _copy170
import math as _math170

def _validate_nested170(name, value, defaults):
    if value is None:
        return _copy170.deepcopy(defaults)
    if not isinstance(value,dict):
        raise ValueError(f'{name}须dict')
    _unknown=set(value)-set(defaults)
    if _unknown:
        raise ValueError(f'{name}未知键拒绝假应用: {_unknown}')
    _out=_copy170.deepcopy(defaults)
    for _k,_v in value.items():
        _d=defaults[_k]
        if isinstance(_d,bool):
            from core.bool_parsing import strict_bool,is_valid_bool_value
            if not is_valid_bool_value(_v): raise ValueError(f'{name}.{_k}须布尔: {_v!r}')
            _out[_k]=strict_bool(_v)
        elif isinstance(_d,int):
            if isinstance(_v,bool) or not isinstance(_v,int) or _v<0 or _v>1000000:
                raise ValueError(f'{name}.{_k}须非负整数有界: {_v!r}')
            if _k in ('window_size','lookback_period','classification_period','max_models','min_contributors','max_latency') and _v<1:
                raise ValueError(f'{name}.{_k}须>=1')
            _out[_k]=_v
        elif isinstance(_d,float):
            if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _math170.isfinite(_v):
                raise ValueError(f'{name}.{_k}须有限数: {_v!r}')
            _out[_k]=float(_v)
        elif isinstance(_d,list):
            if not isinstance(_v,(list,tuple)) or len(_v)>1000: raise ValueError(f'{name}.{_k}须列表有界')
            _out[_k]=_copy170.deepcopy(list(_v))
        elif isinstance(_d,str):
            if not isinstance(_v,str) or not _v.strip() or len(_v)>200: raise ValueError(f'{name}.{_k}须非空字符串')
            _out[_k]=_v
        else:
            _out[_k]=_copy170.deepcopy(_v)
    return _out

from typing import Dict, Any, Optional
from dataclasses import dataclass, asdict
from pathlib import Path


@dataclass
class MarketDetectionConfig:
    """市场状态检测配置"""
    volatility: Dict[str, Any] = None
    trend: Dict[str, Any] = None
    regime: Dict[str, Any] = None
    liquidity: Dict[str, Any] = None
    
    def __post_init__(self):
        self.volatility=_validate_nested170('volatility',self.volatility,{'high_vol_threshold':0.25,'low_vol_threshold':0.05,'window_size':20,'normalize':True} if isinstance(self.volatility,dict) and 'normalize' in self.volatility else {'high_vol_threshold':0.25,'low_vol_threshold':0.05,'window_size':20})
        if not (0<=self.volatility['low_vol_threshold']<=self.volatility['high_vol_threshold']):
            raise ValueError('volatility阈值倒置')
        self.trend=_validate_nested170('trend',self.trend,{'strong_threshold':0.8,'weak_threshold':0.2,'lookback_period':50})
        if not (0<=self.trend['weak_threshold']<=self.trend['strong_threshold']<=1):
            raise ValueError('trend阈值倒置/越界')
        self.regime=_validate_nested170('regime',self.regime,{'classification_period':30})
        self.liquidity=_validate_nested170('liquidity',self.liquidity,{'low_threshold':0.3})


@dataclass
class PerformanceEvaluationConfig:
    """性能评估配置"""
    metric_weights: Dict[str, float] = None
    database: Dict[str, Any] = None
    evaluation_window: int = 100
    
    def __post_init__(self):
        if isinstance(self.evaluation_window,bool) or not isinstance(self.evaluation_window,int) or not (1<=self.evaluation_window<=1000000):
            raise ValueError('evaluation_window须正整数有界')
        if self.metric_weights is not None:
            self.metric_weights=_validate_nested170('metric_weights',self.metric_weights,{'accuracy':0.3,'precision':0.2,'recall':0.2,'f1_score':0.15,'mape':0.1,'sharpe_ratio':0.05})
            if any(v<0 for v in self.metric_weights.values()): raise ValueError('metric_weights不得负')
        if self.database is not None:
            self.database=_validate_nested170('database',self.database,{'type':'sqlite','path':'data/performance.sqlite'})
        if self.metric_weights is None:
            self.metric_weights = {
                'accuracy': 0.3,
                'precision': 0.2,
                'recall': 0.2,
                'f1_score': 0.15,
                'mape': 0.1,
                'sharpe_ratio': 0.05
            }
        
        if self.database is None:
            self.database = {
                'type': 'sqlite',
                'path': 'data/performance.sqlite'
            }


@dataclass
class SelectionStrategyConfig:
    """选择策略配置"""
    decision_matrix: Dict[str, Any] = None
    constraints: Dict[str, Any] = None
    ensemble: Dict[str, Any] = None
    
    def __post_init__(self):
        if self.decision_matrix is not None:
            self.decision_matrix=_validate_nested170('decision_matrix',self.decision_matrix,{'method':'ahp','normalize':True})
        if self.constraints is not None:
            self.constraints=_validate_nested170('constraints',self.constraints,{'max_models':5,'min_accuracy':0.6,'max_latency':2000,'required_models':[]})
            if not (0<=self.constraints['min_accuracy']<=1): raise ValueError('min_accuracy须[0,1]')
        if self.ensemble is not None:
            self.ensemble=_validate_nested170('ensemble',self.ensemble,{'method':'weighted_average','confidence_threshold':0.7,'min_contributors':1})
            if not (0<=self.ensemble['confidence_threshold']<=1): raise ValueError('confidence_threshold须[0,1]')
        if self.decision_matrix is None:
            self.decision_matrix = {
                'method': 'ahp',  # Analytic Hierarchy Process
                'normalize': True
            }
        
        if self.constraints is None:
            self.constraints = {
                'max_models': 5,
                'min_accuracy': 0.6,
                'max_latency': 2000,
                'required_models': []
            }
        
        if self.ensemble is None:
            self.ensemble = {
                'method': 'weighted_average',
                'confidence_threshold': 0.7,
                'min_contributors': 1
            }


@dataclass
class FusionConfig:
    """融合引擎配置"""
    max_history_size: int = 100
    enable_adaptive_weights: bool = True
    confidence_threshold: float = 0.5
    
    # 各种融合策略的配置
    weighted_average: Dict[str, Any] = None
    voting: Dict[str, Any] = None
    stacking: Dict[str, Any] = None
    
    def __post_init__(self):
        import math as _m
        if isinstance(self.max_history_size,bool) or not isinstance(self.max_history_size,int) or not (1<=self.max_history_size<=100000):
            raise ValueError(f'max_history_size须正整数有界: {self.max_history_size!r}')
        if isinstance(self.confidence_threshold,bool) or not isinstance(self.confidence_threshold,(int,float)) or not _m.isfinite(self.confidence_threshold) or not (0<=self.confidence_threshold<=1):
            raise ValueError(f'confidence_threshold须[0,1]有限: {self.confidence_threshold!r}')
        from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
        if not _ivb(self.enable_adaptive_weights): raise ValueError('enable_adaptive_weights须布尔')
        self.enable_adaptive_weights=_sb(self.enable_adaptive_weights)
        if self.weighted_average is not None:
            self.weighted_average=_validate_nested170('weighted_average',self.weighted_average,{'normalize_weights':True,'confidence_weight':0.3,'performance_weight':0.7})
        if self.voting is not None:
            self.voting=_validate_nested170('voting',self.voting,{'method':'soft','weight_by_confidence':True})
        if self.stacking is not None:
            self.stacking=_validate_nested170('stacking',self.stacking,{'meta_learner':'linear','validation_split':0.2})
            if not (0<self.stacking['validation_split']<1): raise ValueError('validation_split须(0,1)')
        if self.weighted_average is None:
            self.weighted_average = {
                'normalize_weights': True,
                'confidence_weight': 0.3,
                'performance_weight': 0.7
            }
        
        if self.voting is None:
            self.voting = {
                'method': 'soft',
                'weight_by_confidence': True
            }
        
        if self.stacking is None:
            self.stacking = {
                'meta_learner': 'linear',
                'validation_split': 0.2
            }


@dataclass
class IntelligentSelectorConfig:
    """智能模型选择器主配置"""
    
    # 版本信息
    version: str = "1.0.0"
    
    # 缓存配置
    enable_cache: bool = True
    max_cache_size: int = 1000
    cache_ttl: int = 300  # 5分钟
    
    # 融合配置
    enable_fusion: bool = True
    max_ensemble_size: int = 3
    
    # 性能阈值
    performance_thresholds: Dict[str, float] = None
    
    # 各组件配置
    market_detection: MarketDetectionConfig = None
    performance_evaluation: PerformanceEvaluationConfig = None
    selection_strategy: SelectionStrategyConfig = None
    fusion: FusionConfig = None
    
    def __post_init__(self):
        if self.performance_thresholds is not None:
            self.performance_thresholds=_validate_nested170('performance_thresholds',self.performance_thresholds,{'accuracy_low':0.60,'accuracy_high':0.95,'latency_max':1000,'memory_max':512,'throughput_min':10})
            _pt=self.performance_thresholds
            if not (0<=_pt['accuracy_low']<=_pt['accuracy_high']<=1): raise ValueError('accuracy阈值倒置/越界')
        if self.performance_thresholds is None:
            self.performance_thresholds = {
                'accuracy_low': 0.60,
                'accuracy_high': 0.95,
                'latency_max': 1000,  # 毫秒
                'memory_max': 512,   # MB
                'throughput_min': 10  # 每秒预测次数
            }
        
        for _f,_cls in (('market_detection',MarketDetectionConfig),('performance_evaluation',PerformanceEvaluationConfig),('selection_strategy',SelectionStrategyConfig),('fusion',FusionConfig)):
            _v=getattr(self,_f)
            if isinstance(_v,dict):
                _unknown=set(_v)-set(_cls.__dataclass_fields__)
                if _unknown: raise ValueError(f'{_f}未知键: {_unknown}')
                setattr(self,_f,_cls(**_v))
        import math as _m
        if isinstance(self.cache_ttl,bool) or not isinstance(self.cache_ttl,(int,float)) or not _m.isfinite(self.cache_ttl) or not (0<self.cache_ttl<=86400):
            raise ValueError(f'cache_ttl须有限正数<=86400防缓存永生: {self.cache_ttl!r}')
        for _f,_hi in (('max_cache_size',1000000),('max_ensemble_size',100)):
            _v=getattr(self,_f)
            if isinstance(_v,bool) or not isinstance(_v,int) or not (1<=_v<=_hi):
                raise ValueError(f'{_f}须正整数有界: {_v!r}')
        from core.bool_parsing import strict_bool as _sb
        for _f in ('enable_cache','enable_fusion'):
            setattr(self,_f,_sb(getattr(self,_f)))
        if isinstance(self.fusion,FusionConfig):
            self.fusion.enable_adaptive_weights=_sb(self.fusion.enable_adaptive_weights)
        # 初始化各组件配置
        if self.market_detection is None:
            self.market_detection = MarketDetectionConfig()
        
        if self.performance_evaluation is None:
            self.performance_evaluation = PerformanceEvaluationConfig()
        
        if self.selection_strategy is None:
            self.selection_strategy = SelectionStrategyConfig()
        
        if self.fusion is None:
            self.fusion = FusionConfig()
    
    @classmethod
    def load_from_file(cls, config_path: str) -> 'IntelligentSelectorConfig':
        """从配置文件加载配置"""
        try:
            if os.path.getsize(config_path)>1024*1024:
                raise ValueError('配置文件超1MB拒绝物化')
            with open(config_path, 'r', encoding='utf-8') as f:
                config_data = json.load(f)
            if not isinstance(config_data,dict):
                raise ValueError('配置须dict')
            _unknown=set(config_data)-set(cls.__dataclass_fields__)
            if _unknown: raise ValueError(f'配置未知键: {_unknown}')
            from core.bool_parsing import strict_bool as _sb
            for _k in list(config_data):
                if isinstance(getattr(cls, _k, None), bool) or _k.startswith(('enable_','use_','is_')):
                    config_data[_k] = _sb(config_data[_k], default=getattr(cls, _k, False) if isinstance(getattr(cls,_k,None),bool) else False)
            return cls(**config_data)
        except Exception as e:
            raise ValueError(f"加载配置文件失败: {e}") from e
    
    def save_to_file(self, config_path: str):
        """保存配置到文件"""
        try:
            _dir = os.path.dirname(config_path)
            if _dir:
                os.makedirs(_dir, exist_ok=True)
            _tmp = config_path + f'.{__import__("os").getpid()}.{__import__("uuid").uuid4().hex}.tmp'
            with open(_tmp, 'w', encoding='utf-8') as f:
                json.dump(asdict(self), f, indent=2, ensure_ascii=False, allow_nan=False)
            os.replace(_tmp, config_path)
            return True
        except Exception as e:
            print(f"保存配置文件失败: {e}")
            return False
    
    def update(self, **kwargs):
        """更新配置参数(先校验后原子提交,未知键报错)"""
        import copy as _c
        _cand=_c.deepcopy(self)
        for key, value in kwargs.items():
            if not hasattr(_cand, key): raise ValueError(f'未知配置键: {key}')
            setattr(_cand, key, value)
        _cand.__post_init__()
        self.__dict__.update(_cand.__dict__)
    
    def get_config_dict(self) -> Dict[str, Any]:
        """获取配置字典"""
        return asdict(self)