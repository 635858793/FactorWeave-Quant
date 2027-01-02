"""
AI模型持续学习机制
实现AI模型的在线学习和持续优化，支持模型性能监控和自动更新
"""

from core.bool_parsing import strict_bool
from loguru import logger
import json
from core.strict_json import strict_json_loads
import pickle
import hashlib
from typing import Dict, List, Any, Optional, Tuple, Callable, Union
from dataclasses import dataclass, field, asdict
from enum import Enum
from datetime import datetime, timedelta
from pathlib import Path
import numpy as np
import pandas as pd
from collections import defaultdict, deque
import threading
import sqlite3
import os
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, Future
import queue
from core.cache_freshness import is_fresh_dt

class LearningMode(Enum):
    """学习模式"""
    OFFLINE = "offline"          # 离线学习
    ONLINE = "online"           # 在线学习
    INCREMENTAL = "incremental"  # 增量学习
    FEDERATED = "federated"     # 联邦学习
    TRANSFER = "transfer"       # 迁移学习


class ModelStatus(Enum):
    """模型状态"""
    TRAINING = "training"
    READY = "ready"
    UPDATING = "updating"
    ERROR = "error"
    DEPRECATED = "deprecated"


class LearningTrigger(Enum):
    """学习触发器"""
    SCHEDULE = "schedule"        # 定时触发
    PERFORMANCE = "performance"  # 性能下降触发
    DATA_DRIFT = "data_drift"   # 数据漂移触发
    MANUAL = "manual"           # 手动触发
    THRESHOLD = "threshold"     # 阈值触发


@dataclass
class ModelMetrics:
    """模型性能指标"""
    model_id: str
    version: str
    accuracy: float
    precision: float
    recall: float
    f1_score: float
    auc_score: Optional[float] = None
    mse: Optional[float] = None
    mae: Optional[float] = None
    custom_metrics: Dict[str, float] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=datetime.now)
    sample_count: int = 0
    training_time: Optional[float] = None
    inference_time: Optional[float] = None
    # 出处:自报metrics无评估出处不得进自动激活门;
    # evaluation_source如 temporal_oos/cross_sectional/manual,空=未声明
    evaluation_source: str = ""
    assessed: bool = False


@dataclass
class LearningTask:
    """学习任务"""
    task_id: str
    model_id: str
    learning_mode: LearningMode
    trigger: LearningTrigger
    data_source: str
    config: Dict[str, Any] = field(default_factory=dict)
    priority: int = 1  # 1-5, 5最高
    created_at: datetime = field(default_factory=datetime.now)
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    status: str = "pending"
    progress: float = 0.0
    error_message: Optional[str] = None
    result: Optional[Dict[str, Any]] = None


@dataclass
class ModelVersion:
    """模型版本"""
    model_id: str
    version: str
    file_path: str
    metrics: ModelMetrics
    config: Dict[str, Any] = field(default_factory=dict)
    metadata: Dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=datetime.now)
    is_active: bool = False
    is_baseline: bool = False


class DataDriftDetector:
    """数据漂移检测器"""

    def __init__(self, window_size: int = 1000, threshold: float = 0.1):
        if isinstance(window_size, bool) or not isinstance(window_size, int) or window_size < 100:
            raise ValueError(f"window_size须>=100整数(否则永不评估): {window_size!r}")
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) \
                or not np.isfinite(threshold) or not (0 <= threshold <= 1):
            raise ValueError(f"threshold须有限且∈[0,1]: {threshold!r}")
        self.window_size = window_size
        self.threshold = float(threshold)
        self.reference_data = deque(maxlen=window_size)
        self.current_data = deque(maxlen=window_size)
        self._lock = threading.Lock()

    def add_reference_sample(self, sample: Dict[str, Any]):
        """添加参考样本"""
        with self._lock:
            self.reference_data.append(sample)

    def add_current_sample(self, sample: Dict[str, Any]):
        """添加当前样本"""
        with self._lock:
            self.current_data.append(sample)

    def detect_drift(self) -> Dict[str, Any]:
        """检测数据漂移"""
        try:
            if len(self.reference_data) < 100 or len(self.current_data) < 100:
                return {
                    'drift_detected': None,
                    'drift_score': None,
                    'assessed': False,
                    'reason': 'insufficient_data'
                }

            # 转换为DataFrame进行分析
            ref_df = pd.DataFrame(list(self.reference_data))
            cur_df = pd.DataFrame(list(self.current_data))

            # 特征消失/新增本身即漂移,不得只取共同列掩盖
            common_columns = set(ref_df.columns) & set(cur_df.columns)
            _missing = sorted(set(ref_df.columns) ^ set(cur_df.columns))
            if not common_columns and not _missing:
                return {
                    'drift_detected': None,
                    'drift_score': None,
                    'assessed': False,
                    'reason': 'no_common_features'
                }
            ref_df = ref_df[list(common_columns)] if common_columns else ref_df.iloc[:, :0]
            cur_df = cur_df[list(common_columns)] if common_columns else cur_df.iloc[:, :0]

            # 计算统计差异
            drift_scores = {}

            for column in common_columns:
                if pd.api.types.is_numeric_dtype(ref_df[column]):
                    # 数值型特征：使用KS检验
                    drift_score = self._ks_test(ref_df[column], cur_df[column])
                else:
                    # 分类型特征：使用卡方检验
                    drift_score = self._chi_square_test(ref_df[column], cur_df[column])

                drift_scores[column] = drift_score

            for _mc in _missing:
                drift_scores[_mc] = 1.0
            _unassessed=[k for k,v in drift_scores.items() if v is None or not np.isfinite(float(v))]
            _assessed = [v for v in drift_scores.values()
                         if v is not None and np.isfinite(float(v))]
            if not _assessed:
                return {'drift_detected': None, 'drift_score': None,
                        'assessed': False,
                        'feature_drift_scores': drift_scores,
                        'threshold': self.threshold}
            overall_drift_score = float(np.mean(_assessed))
            _max_score = float(max(_assessed))
            # 单特征极端漂移不被均值稀释
            drift_detected = _max_score > self.threshold

            return {
                # iter178: NaN特征被排除后不得只对剩余特征报无漂移
                'drift_detected': drift_detected if not _unassessed else (True if drift_detected else None),
                'drift_score': overall_drift_score,
                'max_drift_score': _max_score,
                'assessed': not _unassessed,
                'partial': bool(_unassessed),
                'unassessed_features': _unassessed,
                'missing_features': _missing,
                'feature_drift_scores': drift_scores,
                'threshold': self.threshold,
                'sample_sizes': {
                    'reference': len(self.reference_data),
                    'current': len(self.current_data)
                }
            }

        except Exception as e:
            logger.error(f"数据漂移检测失败: {e}")
            # 异常=未知,不得报无漂移(消费者只看布尔会永不触发重训练)
            return {
                'drift_detected': None,
                'drift_score': None,
                'assessed': False,
                'error': str(e)
            }

    def _ks_test(self, ref_data: pd.Series, cur_data: pd.Series) -> float:
        """Kolmogorov-Smirnov检验"""
        try:
            from scipy import stats
            statistic, p_value = stats.ks_2samp(ref_data.dropna(), cur_data.dropna())
            return statistic
        except ImportError:
            # 如果没有scipy，使用简化的统计差异
            ref_mean = ref_data.mean()
            cur_mean = cur_data.mean()
            ref_std = ref_data.std()
            cur_std = cur_data.std()

            mean_diff = abs(ref_mean - cur_mean) / (ref_std + 1e-8)
            std_diff = abs(ref_std - cur_std) / (ref_std + 1e-8)

            return (mean_diff + std_diff) / 2

    def _chi_square_test(self, ref_data: pd.Series, cur_data: pd.Series) -> float:
        """卡方检验"""
        try:
            # 计算频率分布
            ref_counts = ref_data.value_counts(normalize=True)
            cur_counts = cur_data.value_counts(normalize=True)

            # 对齐索引
            all_categories = set(ref_counts.index) | set(cur_counts.index)

            ref_freq = [ref_counts.get(cat, 0) for cat in all_categories]
            cur_freq = [cur_counts.get(cat, 0) for cat in all_categories]

            # 计算卡方统计量
            chi_square = sum((r - c) ** 2 / (r + 1e-8) for r, c in zip(ref_freq, cur_freq))
            return chi_square / len(all_categories)

        except Exception as e:
            logger.error(f"卡方检验失败: {e}")
            return None  # 未评估不稀释成无漂移


class PerformanceMonitor:
    """性能监控器"""

    def __init__(self, window_size: int = 100):
        self.window_size = window_size
        self.metrics_history = defaultdict(lambda: deque(maxlen=window_size))
        self.baseline_metrics = {}
        self._lock = threading.Lock()

    def record_metrics(self, model_id: str, metrics: ModelMetrics):
        """记录模型性能指标(身份/有限性校验,坏样本拒绝)"""
        import math as _m
        if getattr(metrics,'model_id',None)!=model_id:
            raise ValueError('metrics.model_id与键不一致拒绝串号')
        for _v in (metrics.accuracy,metrics.precision,metrics.recall,metrics.f1_score):
            if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v) or not (0<=_v<=1):
                raise ValueError('metrics数值须有限[0,1]')
        with self._lock:
            self.metrics_history[model_id].append(metrics)

    def set_baseline(self, model_id: str, metrics: ModelMetrics):
        """设置基线性能(数值校验同record_metrics,NaN基线不报无退化)"""
        import math as _m
        if getattr(metrics,'model_id',None)!=model_id:
            raise ValueError('baseline model_id不一致')
        for _v in (metrics.accuracy,metrics.precision,metrics.recall,metrics.f1_score):
            if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v) or not (0<=_v<=1):
                raise ValueError('baseline数值须有限[0,1]')
        self.baseline_metrics[model_id] = metrics

    def check_performance_degradation(self, model_id: str, threshold: float = 0.05) -> Dict[str, Any]:
        """检查性能退化"""
        try:
            import math as _m
            if isinstance(threshold,bool) or not isinstance(threshold,(int,float)) or not _m.isfinite(threshold) or threshold<0:
                return {'degradation_detected': None, 'assessed': False, 'error': 'threshold须有限非负'}
            if model_id not in self.metrics_history or len(self.metrics_history[model_id]) < 10:
                return {
                    'degradation_detected': None,
                    'assessed': False,
                    'reason': 'insufficient_data'
                }

            recent_metrics = list(self.metrics_history[model_id])[-10:]  # 最近10次
            baseline = self.baseline_metrics.get(model_id)

            if not baseline:
                # 使用历史最佳作为基线
                all_metrics = list(self.metrics_history[model_id])
                baseline = max(all_metrics, key=lambda x: x.accuracy)
                self.baseline_metrics[model_id] = baseline

            # 计算性能变化
            recent_accuracy = np.mean([m.accuracy for m in recent_metrics])
            baseline_accuracy = baseline.accuracy

            accuracy_drop = baseline_accuracy - recent_accuracy
            if not _m.isfinite(float(accuracy_drop)):
                return {'degradation_detected': None, 'assessed': False, 'error': 'accuracy_drop非有限未评估'}
            degradation_detected = accuracy_drop > threshold

            # 计算其他指标的变化
            metrics_comparison = {
                'accuracy': {
                    'baseline': baseline_accuracy,
                    'recent': recent_accuracy,
                    'change': -accuracy_drop
                },
                'precision': {
                    'baseline': baseline.precision,
                    'recent': np.mean([m.precision for m in recent_metrics]),
                    'change': np.mean([m.precision for m in recent_metrics]) - baseline.precision
                },
                'recall': {
                    'baseline': baseline.recall,
                    'recent': np.mean([m.recall for m in recent_metrics]),
                    'change': np.mean([m.recall for m in recent_metrics]) - baseline.recall
                }
            }

            return {
                'degradation_detected': degradation_detected,
                'accuracy_drop': accuracy_drop,
                'threshold': threshold,
                'metrics_comparison': metrics_comparison,
                'sample_count': len(recent_metrics)
            }

        except Exception as e:
            logger.error(f"性能退化检查失败: {e}")
            return {
                'degradation_detected': None,
                'assessed': False,
                'error': str(e)
            }

    def get_performance_trend(self, model_id: str) -> Dict[str, Any]:
        """获取性能趋势"""
        try:
            if model_id not in self.metrics_history:
                return {}

            metrics_list = list(self.metrics_history[model_id])
            if len(metrics_list) < 5:
                return {'trend': 'insufficient_data'}

            # 计算趋势
            accuracies = [m.accuracy for m in metrics_list]
            import math as _m
            if any(isinstance(a,bool) or not isinstance(a,(int,float)) or not _m.isfinite(a) for a in accuracies):
                return {'trend': 'unknown', 'assessed': False, 'sample_count': len(accuracies)}

            # 简单线性趋势
            x = np.arange(len(accuracies))
            slope = np.polyfit(x, accuracies, 1)[0]

            if slope > 0.001:
                trend = 'improving'
            elif slope < -0.001:
                trend = 'declining'
            else:
                trend = 'stable'

            return {
                'trend': trend,
                'slope': slope,
                'recent_accuracy': accuracies[-1],
                'best_accuracy': max(accuracies),
                'worst_accuracy': min(accuracies),
                'variance': np.var(accuracies),
                'sample_count': len(accuracies)
            }

        except Exception as e:
            logger.error(f"获取性能趋势失败: {e}")
            return {'error': str(e)}


class ModelVersionManager:
    """模型版本管理器"""

    def __init__(self, storage_path: Optional[str] = None):
        self.storage_path = storage_path or self._get_default_storage_path()
        self.versions = {}  # model_id -> List[ModelVersion]
        self.active_versions = {}  # model_id -> version
        self._lock = threading.RLock()
        self._load_degraded = False
        Path(self.storage_path).mkdir(parents=True, exist_ok=True)
        self._load_versions()

    def _get_default_storage_path(self) -> str:
        """获取默认存储路径"""
        app_data_dir = Path.home() / ".FactorWeave-Quant" / "model_versions"
        app_data_dir.mkdir(parents=True, exist_ok=True)
        return str(app_data_dir)

    def _load_versions(self):
        """加载版本信息"""
        try:
            versions_file = Path(self.storage_path) / "versions.json"
            if versions_file.exists():
                from core.strict_json import strict_json_load_file as _sjf221
                data = _sjf221(versions_file, 1024 * 1024)

                for model_id, version_list in data.items():
                    self.versions[model_id] = []
                    for v_data in version_list:
                        # 重建ModelVersion对象
                        metrics_data = v_data['metrics']
                        metrics = ModelMetrics(
                            model_id=metrics_data['model_id'],
                            version=metrics_data['version'],
                            accuracy=metrics_data['accuracy'],
                            precision=metrics_data['precision'],
                            recall=metrics_data['recall'],
                            f1_score=metrics_data['f1_score'],
                            auc_score=metrics_data.get('auc_score'),
                            mse=metrics_data.get('mse'),
                            mae=metrics_data.get('mae'),
                            custom_metrics=metrics_data.get('custom_metrics', {}),
                            timestamp=datetime.fromisoformat(metrics_data['timestamp']),
                            sample_count=metrics_data.get('sample_count', 0),
                            training_time=metrics_data.get('training_time'),
                            inference_time=metrics_data.get('inference_time'),
                            evaluation_source=metrics_data.get('evaluation_source', ''),
                            assessed=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(metrics_data.get('assessed', False))
                        )

                        version = ModelVersion(
                            model_id=v_data['model_id'],
                            version=v_data['version'],
                            file_path=v_data['file_path'],
                            metrics=metrics,
                            config=v_data.get('config', {}),
                            metadata=v_data.get('metadata', {}),
                            created_at=datetime.fromisoformat(v_data['created_at']),
                            is_active=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(v_data.get('is_active', False)),
                            is_baseline=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(v_data.get('is_baseline', False))
                        )

                        if version.model_id != model_id:
                            self._load_degraded = True
                            logger.error(f"版本键与model_id不一致隔离: {model_id} vs {version.model_id}")
                            continue
                        if any(v.version == version.version for v in self.versions[model_id]):
                            self._load_degraded = True
                            logger.error(f"重复版本隔离: {model_id} v{version.version}")
                            continue
                        if version.is_active and any(v.is_active for v in self.versions[model_id]):
                            version.is_active = False
                            self._load_degraded = True
                            logger.error(f"多活跃版本降级为非活跃: {model_id} v{version.version}")
                        if not self._metrics_valid(version):
                            # 毒化条目隔离:NaN/超界/负样本不入册冒充可用
                            self._load_degraded = True
                            logger.error(f"版本加载校验失败隔离: {model_id} v{version.version}")
                            continue
                        self.versions[model_id].append(version)

                        if version.is_active:
                            self.active_versions[model_id] = version.version

                logger.info(f"已加载 {len(self.versions)} 个模型的版本信息")

        except Exception as e:
            logger.error(f"加载版本信息失败: {e}")
            self._load_degraded = True
            self.last_load_error = str(e)

    def _save_versions(self):
        """保存版本信息"""
        try:
            versions_file = Path(self.storage_path) / "versions.json"

            # 转换为可序列化的格式
            data = {}
            for model_id, version_list in self.versions.items():
                data[model_id] = []
                for version in version_list:
                    version_data = {
                        'model_id': version.model_id,
                        'version': version.version,
                        'file_path': version.file_path,
                        'metrics': {
                            'model_id': version.metrics.model_id,
                            'version': version.metrics.version,
                            'accuracy': version.metrics.accuracy,
                            'precision': version.metrics.precision,
                            'recall': version.metrics.recall,
                            'f1_score': version.metrics.f1_score,
                            'auc_score': version.metrics.auc_score,
                            'mse': version.metrics.mse,
                            'mae': version.metrics.mae,
                            'custom_metrics': version.metrics.custom_metrics,
                            'timestamp': version.metrics.timestamp.isoformat(),
                            'sample_count': version.metrics.sample_count,
                            'training_time': version.metrics.training_time,
                            'inference_time': version.metrics.inference_time,
                            'evaluation_source': version.metrics.evaluation_source,
                            'assessed': version.metrics.assessed
                        },
                        'config': version.config,
                        'metadata': version.metadata,
                        'created_at': version.created_at.isoformat(),
                        'is_active': version.is_active,
                        'is_baseline': version.is_baseline
                    }
                    data[model_id].append(version_data)

            if getattr(self, '_load_degraded', False):
                logger.error("版本表加载已降级,拒绝回写覆盖残缺状态")
                return False
            _tmp = versions_file.with_suffix(f'.json.{__import__("os").getpid()}.tmp')
            with open(_tmp, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2, ensure_ascii=False, allow_nan=False)  # iter178
            _tmp.replace(versions_file)
            return True
        except Exception as e:
            logger.error(f"保存版本信息失败: {e}")
            return False

    @staticmethod
    def _metrics_valid(version: ModelVersion) -> bool:
        """自报metrics合法性:数值有限且在[0,1]、样本数非负整数、
        metrics的model_id/version与版本一致。出处真实性无法在此证明,
        由assessed/evaluation_source声明+自动激活门把关。"""
        import math
        m = version.metrics
        if m is None or m.model_id != version.model_id or m.version != version.version:
            return False
        for v in (m.accuracy, m.precision, m.recall, m.f1_score):
            if not isinstance(v, (int, float)) or isinstance(v, bool) \
                    or not math.isfinite(v) or not (0.0 <= v <= 1.0):
                return False
        for v in (m.auc_score,):
            if v is not None and (isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) or not (0.0 <= v <= 1.0)):
                return False
        # iter178: assessed字符串'false'真值当已评估;mse/mae/custom NaN放行
        if not isinstance(m.assessed, bool):
            return False
        for v in (m.mse, m.mae, m.training_time, m.inference_time):
            if v is not None and (isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) or v<0):
                return False
        if not isinstance(m.custom_metrics, dict) or len(m.custom_metrics)>256:
            return False
        for _k,_v in m.custom_metrics.items():
            if not isinstance(_k,str) or isinstance(_v,bool) or not isinstance(_v,(int,float)) or not math.isfinite(_v):
                return False
        if not isinstance(m.sample_count, int) or isinstance(m.sample_count, bool) \
                or m.sample_count < 0:
            return False
        return True

    def add_version(self, version: ModelVersion) -> bool:
        """添加新版本"""
        if not self._metrics_valid(version):
            logger.error(f"拒绝添加版本:metrics非法或与版本不一致 {version.model_id} v{version.version}")
            return False
        # 禁止绕过证据门直接以活跃状态入库:激活只能走activate_version(留审计)
        if version.is_active:
            logger.warning(f"版本 {version.model_id} v{version.version} 以is_active入库被降为未激活,须显式激活")
            version.is_active = False
        try:
            with self._lock:
                if version.model_id not in self.versions:
                    self.versions[version.model_id] = []
                if any(v.version == version.version for v in self.versions[version.model_id]):
                    logger.error(f"拒绝重复版本身份: {version.model_id} v{version.version}")
                    return False
                self.versions[version.model_id].append(version)

                if not self._save_versions():
                    self.versions[version.model_id].remove(version)
                    return False  # 落盘失败不报添加成功
                return True

        except Exception as e:
            logger.error(f"添加模型版本失败: {e}")
            return False

    def remove_version(self, version: ModelVersion) -> bool:
        """摘除登记(原子替换失败回滚用);落盘失败恢复登记返False。"""
        with self._lock:
            _lst = self.versions.get(version.model_id, [])
            if version not in _lst:
                return False
            _lst.remove(version)
            if not self._save_versions():
                _lst.append(version)
                return False
            return True

    def get_active_version(self, model_id: str) -> Optional[ModelVersion]:
        """获取活跃版本"""
        if model_id not in self.versions:
            return None

        active_version_id = self.active_versions.get(model_id)
        if not active_version_id:
            return None

        for version in self.versions[model_id]:
            if version.version == active_version_id:
                import copy as _c; return _c.deepcopy(version)

        return None

    def get_best_version(self, model_id: str, metric: str = 'accuracy') -> Optional[ModelVersion]:
        """获取最佳版本"""
        if model_id not in self.versions:
            return None

        # 只在已评估版本里选最佳:自报未评估metrics不得冒充最佳
        versions = [v for v in self.versions[model_id] if v.metrics.assessed is True and self._metrics_valid(v)]  # iter178
        if not versions:
            return None

        # 根据指定指标选择最佳版本
        if metric == 'accuracy':
            import copy as _c; return _c.deepcopy(max(versions, key=lambda v: v.metrics.accuracy))
        elif metric == 'f1_score':
            import copy as _c; return _c.deepcopy(max(versions, key=lambda v: v.metrics.f1_score))
        elif metric == 'precision':
            import copy as _c; return _c.deepcopy(max(versions, key=lambda v: v.metrics.precision))
        elif metric == 'recall':
            import copy as _c; return _c.deepcopy(max(versions, key=lambda v: v.metrics.recall))
        else:
            # 未知指标不静默选最新版冒充最佳,也不返活引用
            logger.warning(f"get_best_version未知指标拒绝: {metric!r}")
            return None

    @classmethod
    def _activation_evidence(cls, version, min_samples: int = 1):
        """激活证据门统一判定,返回(硬门失败列表, 证据失败列表)。
        硬门:metadata非dict/文件不存在或空/metadata-only,override也不得绕;
        证据门:metrics非法/未评估/无评估出处/样本不足,默认拒绝。"""
        _hard, _soft = [], []
        if not isinstance(getattr(version, 'metadata', None), dict):
            _hard.append('metadata_not_dict')
        elif strict_bool(version.metadata.get('metadata_only')):
            _hard.append('metadata_only')
        _fp = Path(str(getattr(version, 'file_path', '') or ''))
        try:
            if not _fp.is_file() or _fp.stat().st_size <= 0:
                _hard.append('model_file_missing_or_empty')
        except OSError:
            _hard.append('model_file_missing_or_empty')
        if not cls._metrics_valid(version):
            _soft.append('metrics_invalid')
        else:
            _m = version.metrics
            if _m.assessed is not True:
                _soft.append('not_assessed')
            if not isinstance(_m.evaluation_source, str) or not _m.evaluation_source.strip():
                _soft.append('no_evaluation_source')
            if isinstance(_m.sample_count, bool) or not isinstance(_m.sample_count, int) \
                    or _m.sample_count < max(1, min_samples):
                _soft.append('insufficient_samples')
        return _hard, _soft

    def activate_version(self, model_id: str, version_id: str,
                         allow_unassessed_override: bool = False) -> bool:
        """激活指定版本;未评估默认拒绝,override须显式传True并标unassessed_override。"""
        try:
            with self._lock:
                if model_id not in self.versions:
                    return False

                # 找到目标版本
                target_version = None
                for version in self.versions[model_id]:
                    if version.version == version_id:
                        target_version = version
                        break

                if not target_version:
                    return False

                _hard, _soft = self._activation_evidence(target_version)
                _override = allow_unassessed_override is True
                if _hard or (_soft and not _override):
                    logger.error(f"激活拒绝(证据门): {model_id} v{version_id} hard={_hard} soft={_soft}")
                    return False
                prev_id = self.active_versions.get(model_id)
                prev_version = next((v for v in self.versions[model_id]
                                     if v.version == prev_id), None)
                _prev_flags = {id(v): v.is_active for v in self.versions[model_id]}
                _prev_meta = dict(target_version.metadata)
                for version in self.versions[model_id]:
                    version.is_active = False
                target_version.is_active = True
                self.active_versions[model_id] = version_id
                # 激活审计落盘:前后版本+指标对照,供回滚与追溯
                target_version.metadata['activation'] = {
                    'previous_version': prev_id,
                    'previous_accuracy': prev_version.metrics.accuracy if prev_version else None,
                    'previous_f1': prev_version.metrics.f1_score if prev_version else None,
                    'accuracy': target_version.metrics.accuracy,
                    'f1_score': target_version.metrics.f1_score,
                    'sample_count': target_version.metrics.sample_count,
                    'activated_at': datetime.now().isoformat(),
                    'unassessed_override': bool(_soft and _override),
                    'evidence_gaps': list(_soft),
                }
                if not self._save_versions():
                    # 落盘失败完整回滚内存状态,不报激活成功
                    for v in self.versions[model_id]:
                        v.is_active = _prev_flags.get(id(v), False)
                    target_version.metadata = _prev_meta
                    if prev_id is not None:
                        self.active_versions[model_id] = prev_id
                    else:
                        self.active_versions.pop(model_id, None)
                    return False
                return True

        except Exception as e:
            logger.error(f"激活模型版本失败: {e}")
            return False

    def get_version_history(self, model_id: str) -> List[ModelVersion]:
        """获取版本历史"""
        return __import__('copy').deepcopy(self.versions.get(model_id, []))

    def cleanup_old_versions(self, model_id: str, keep_count: int = 5) -> int:
        """清理旧版本;落盘失败返回-1并保留登记待对账,不报成功。"""
        if isinstance(keep_count,bool) or not isinstance(keep_count,int) or keep_count < 1:
            return -1
        with self._lock:
            try:
                if model_id not in self.versions:
                    return 0
                versions = self.versions[model_id]
                if len(versions) <= keep_count:
                    return 0
                versions = sorted(versions, key=lambda v: v.created_at, reverse=True)
                to_keep, to_remove = [], []
                _prev_active = None
                for _v in versions:
                    if _v.is_active:
                        _prev_active = (_v.metadata.get('activation') or {}).get('previous_version')
                for version in versions:
                    if version.is_active or version.is_baseline or version.version == _prev_active or len(to_keep) < keep_count:
                        to_keep.append(version)
                    else:
                        to_remove.append(version)
                removed, failed = [], []
                _root = Path(self.storage_path).resolve()
                for version in to_remove:
                    try:
                        _fp = Path(str(version.file_path)).resolve()
                        if _root not in _fp.parents and _fp != _root:
                            # 存储目录外文件只摘登记不删,防登记污染删任意文件
                            logger.error(f"版本文件在存储目录外,拒绝删除仅摘登记: {version.file_path}")
                            removed.append(version)
                            continue
                        if _fp.exists():
                            os.remove(_fp)
                        removed.append(version)
                    except Exception as e:
                        logger.error(f"删除模型文件失败 {version.file_path}: {e}")
                        failed.append(version)
                _old = self.versions[model_id]
                self.versions[model_id] = to_keep + failed
                if not self._save_versions():
                    # 文件已删但登记未落盘:保留登记(指向已删文件)待对账,明示失败
                    self.versions[model_id] = _old
                    logger.error("cleanup版本落盘失败,登记保留待对账")
                    return -1
                return len(removed)
            except Exception as e:
                logger.error(f"清理旧版本失败: {e}")
                return -1


class ContinuousLearningManager:
    """持续学习管理器主类"""

    def __init__(self, storage_path: Optional[str] = None):
        self.storage_path = storage_path or self._get_default_storage_path()

        # 核心组件
        self.drift_detector = DataDriftDetector()
        self._drift_detectors={}
        self._task_seq=0
        self.performance_monitor = PerformanceMonitor()
        self.version_manager = ModelVersionManager(self.storage_path)

        # 学习任务管理
        self.learning_tasks = queue.PriorityQueue(maxsize=1000)
        self.active_tasks = {}
        self.task_executor = ThreadPoolExecutor(max_workers=2)

        # 配置
        self.config = {
            'drift_threshold': 0.1,
            'performance_threshold': 0.05,
            'learning_schedule': '0 2 * * *',  # 每天凌晨2点
            'max_concurrent_tasks': 2,
            'model_retention_count': 5,
            'auto_activation': True
        }

        # 状态
        self.is_running = False
        self.scheduler_thread = None
        self._lock = threading.Lock()

        logger.info("持续学习管理器已初始化")

    def _get_default_storage_path(self) -> str:
        """获取默认存储路径"""
        app_data_dir = Path.home() / ".FactorWeave-Quant" / "continuous_learning"
        app_data_dir.mkdir(parents=True, exist_ok=True)
        return str(app_data_dir)

    def start(self):
        """启动持续学习服务;旧调度线程未真停拒绝双调度"""
        try:
            if self.is_running:
                logger.warning("持续学习服务已在运行")
                return False
            if self.scheduler_thread and self.scheduler_thread.is_alive():
                logger.error("旧调度线程未真停,拒绝双调度"); return False
            self._sched_gen=getattr(self,'_sched_gen',0)+1

            # stop 后 executor 已关停,start 须真重建防假运行丢任务
            if getattr(self.task_executor, '_shutdown', False):
                self.task_executor = ThreadPoolExecutor(max_workers=2)
            self.is_running = True

            # 启动调度器线程
            _gen=self._sched_gen
            self.scheduler_thread = threading.Thread(target=lambda: self._scheduler_loop(_gen), daemon=True)
            self.scheduler_thread.start()

            logger.info("持续学习服务已启动"); return True

        except Exception as e:
            self.is_running=False
            logger.error(f"启动持续学习服务失败: {e}"); return False

    def stop(self) -> bool:
        """停止持续学习服务;调度线程未真停不关执行器返False。"""
        try:
            self.is_running = False
            if self.scheduler_thread:
                self.scheduler_thread.join(timeout=5)
            if self.scheduler_thread and self.scheduler_thread.is_alive():
                logger.error("持续学习调度线程未真停"); return False
            # 清排队残留:stop后start不跑陈旧任务
            _cleared=0
            while True:
                try:
                    _p,_s,_t=self.learning_tasks.get_nowait()
                    _t.status='cancelled'; _cleared+=1
                except Exception:
                    break
            self.last_stop_cleared=_cleared
            self.task_executor.shutdown(wait=True)
            logger.info("持续学习服务已停止"); return True
        except Exception as e:
            logger.error(f"停止持续学习服务失败: {e}"); return False

    def add_training_sample(self, model_id: str, sample: Dict[str, Any], is_reference: bool = False):
        """添加训练样本"""
        try:
            if model_id not in self._drift_detectors and len(self._drift_detectors)>=1000:
                logger.error("漂移检测器注册表已达上限1000,拒绝新model"); return
            _det=self._drift_detectors.setdefault(model_id, DataDriftDetector())
            from core.bool_parsing import strict_bool as _sb
            if _sb(is_reference, default=False): _det.add_reference_sample(__import__('copy').deepcopy(sample))
            else: _det.add_current_sample(__import__('copy').deepcopy(sample))

            # 检查是否需要触发学习
            self._check_learning_triggers(model_id)

        except Exception as e:
            logger.error(f"添加训练样本失败: {e}")

    def record_prediction_metrics(self, model_id: str, metrics: ModelMetrics):
        """记录预测性能指标"""
        try:
            self.performance_monitor.record_metrics(model_id, metrics)

            # 检查性能退化
            degradation_result = self.performance_monitor.check_performance_degradation(model_id)

            if degradation_result.get('degradation_detected', False):
                logger.warning(f"检测到模型 {model_id} 性能退化: {degradation_result}")

                # 触发重训练
                self.trigger_learning(
                    model_id=model_id,
                    trigger=LearningTrigger.PERFORMANCE,
                    priority=4,
                    config={'reason': 'performance_degradation', 'details': degradation_result}
                )

        except Exception as e:
            logger.error(f"记录预测性能指标失败: {e}")

    def trigger_learning(self, model_id: str, trigger: LearningTrigger,
                         learning_mode: LearningMode = LearningMode.INCREMENTAL,
                         priority: int = 1, config: Optional[Dict[str, Any]] = None) -> str:
        """触发学习任务;停机拒绝不堆陈旧任务"""
        try:
            if not getattr(self,'is_running',True):
                logger.warning("持续学习未运行,拒绝触发")
                return ""
            if self.learning_tasks.full():
                logger.warning("持续学习队列已满,拒绝触发")
                return ""
            if isinstance(priority,bool) or not isinstance(priority,int) or not (1<=priority<=5):
                logger.warning("priority须1..5整数,拒绝触发"); return ""
            if config is not None and not isinstance(config,dict):
                logger.warning("config须dict,拒绝触发"); return ""
            if not isinstance(model_id,str) or not model_id.strip() or len(model_id)>128:
                logger.warning("model_id须非空字符串,拒绝触发"); return ""
            if not isinstance(trigger,LearningTrigger):
                logger.warning(f"trigger须LearningTrigger枚举,拒绝入队: {trigger!r}"); return ""
            if not isinstance(learning_mode,LearningMode):
                logger.warning(f"learning_mode须LearningMode枚举,拒绝入队: {learning_mode!r}"); return "" 
            config=__import__('copy').deepcopy(config or {})
            # 同model已有活跃/排队任务去重
            _queued=[t for _,_,t in list(getattr(self.learning_tasks,'queue',[]))] if hasattr(self.learning_tasks,'queue') else []
            if any(t.model_id == model_id for t in list(getattr(self,'active_tasks',{}).values())+_queued):
                logger.warning(f"模型已有活跃学习任务,去重拒绝: {model_id}")
                return "" 
            task_id = self._generate_task_id(model_id)

            task = LearningTask(
                task_id=task_id,
                model_id=model_id,
                learning_mode=learning_mode,
                trigger=trigger,
                data_source="continuous_learning",
                config=config or {},
                priority=priority
            )

            # 添加到任务队列（优先级队列，数字越小优先级越高）
            self._task_seq+=1; self.learning_tasks.put((6 - priority, self._task_seq, task))

            logger.info(f"已触发学习任务: {task_id} (模型: {model_id}, 触发器: {trigger.value})")

            return task_id

        except Exception as e:
            logger.error(f"触发学习任务失败: {e}")
            return ""

    def get_model_status(self, model_id: str) -> Dict[str, Any]:
        """获取模型状态"""
        try:
            # 获取活跃版本
            active_version = self.version_manager.get_active_version(model_id)

            # 获取性能趋势
            performance_trend = self.performance_monitor.get_performance_trend(model_id)

            # 检查数据漂移
            drift_result = self._drift_detectors.get(model_id, self.drift_detector).detect_drift() if model_id in self._drift_detectors else {'drift_detected':None,'assessed':False}

            # 检查性能退化
            degradation_result = self.performance_monitor.check_performance_degradation(model_id)

            # 获取版本历史
            version_history = self.version_manager.get_version_history(model_id)

            return {
                'model_id': model_id,
                'active_version': active_version.version if active_version else None,
                'total_versions': len(version_history),
                'performance_trend': performance_trend,
                'drift_status': drift_result,
                'degradation_status': degradation_result,
                'last_training': version_history[-1].created_at.isoformat() if version_history else None,
                'active_tasks': [task_id for task_id, task in self.active_tasks.items() if task.model_id == model_id],
                'status': self._determine_model_status(model_id),
                'unassessed_override': bool(
                    active_version and isinstance(active_version.metadata, dict)
                    and isinstance(active_version.metadata.get('activation'), dict)
                    and active_version.metadata['activation'].get('unassessed_override') is True)
            }

        except Exception as e:
            logger.error(f"获取模型状态失败: {e}")
            return {'error': str(e)}

    def _scheduler_loop(self, _gen=None):
        """调度器循环(世代守卫,旧线程不复活)"""
        while self.is_running and (_gen is None or _gen==getattr(self,'_sched_gen',None)):
            try:
                # 处理学习任务
                self._process_learning_tasks()

                # 定期检查
                self._periodic_checks()

                # 休眠
                time.sleep(60)  # 每分钟检查一次

            except Exception as e:
                logger.error(f"调度器循环错误: {e}")
                time.sleep(60)

    def _process_learning_tasks(self):
        """处理学习任务"""
        try:
            # 检查是否有可用的执行器
            if len(self.active_tasks) >= self.config['max_concurrent_tasks']:
                return

            # 从队列获取任务
            if not self.learning_tasks.empty():
                try:
                    priority, _seq, task = self.learning_tasks.get_nowait()

                    # 终态任务不复活重跑
                    if str(getattr(task, 'status', '')).lower() in (
                            'completed', 'failed', 'cancelled', 'canceled', 'error'):
                        logger.warning(f"终态学习任务跳过不重跑: {task.task_id} status={task.status}")
                        return
                    if task.task_id in self.active_tasks:
                        logger.warning(f"学习任务已活跃拒绝重复提交: {task.task_id}")
                        return
                    # 先登记 active 再提交:submit/回调注册异常时清理,不泄漏配额
                    self.active_tasks[task.task_id] = task
                    try:
                        future = self.task_executor.submit(self._execute_learning_task, task)
                        future.add_done_callback(lambda f: self._on_task_completed(task.task_id, f))
                    except Exception:
                        self.active_tasks.pop(task.task_id, None)
                        task.status = 'failed'
                        raise

                    logger.info(f"开始执行学习任务: {task.task_id}")

                except queue.Empty:
                    pass

        except Exception as e:
            logger.error(f"处理学习任务失败: {e}")

    def _execute_learning_task(self, task: LearningTask) -> Dict[str, Any]:
        """执行学习任务(终态不复活:completed/failed/cancelled 拒绝重跑)"""
        if str(getattr(task, 'status', '')).lower() in (
                'completed', 'failed', 'cancelled', 'canceled', 'error'):
            logger.warning(f"终态学习任务拒绝重跑: {task.task_id} status={task.status}")
            return {'success': False, 'error': f'terminal_task_not_rerunnable:{task.status}',
                    'terminal': True}
        try:
            task.started_at = datetime.now()
            task.status = "running"

            logger.info(f"执行学习任务: {task.task_id} (模型: {task.model_id})")

            result = self._compute_baseline_training(task)

            task.completed_at = datetime.now()
            task.status = "completed" if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(result.get('success')) else "failed"
            if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(result.get('success')):
                task.progress = 1.0
            task.result = result

            # 如果训练成功，创建新版本
            if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(result.get('success')):
                self._create_new_model_version(task, result)

            return result

        except Exception as e:
            logger.error(f"执行学习任务失败: {e}")
            task.status = "failed"
            task.error_message = str(e)
            return {'success': False, 'error': str(e)}

    def _compute_baseline_training(self, task: LearningTask) -> Dict[str, Any]:
        """检查是否可以执行训练（需要真实数据源支持）"""
        try:
            logger.warning(
                f"持续学习管理器无法执行真实模型训练：缺少真实训练数据源。"
                f"模型ID: {task.model_id}, 触发: {task.trigger.value}"
            )

            current_version = self.version_manager.get_best_version(task.model_id)
            if current_version:
                logger.info(
                    f"模型 {task.model_id} 当前最佳版本: {current_version.version}, "
                    f"准确率: {current_version.metrics.accuracy:.4f}。跳过训练，保持当前版本。"
                )
            else:
                logger.warning(
                    f"模型 {task.model_id} 没有现有版本，且无训练数据可用，无法创建新版本。"
                )

            return {
                'success': False,
                'error': '缺少真实训练数据源，无法执行模型训练',
                'learning_mode': task.learning_mode.value,
                'training_skipped': True
            }

        except Exception as e:
            logger.error(f"训练准备失败: {e}")
            return {'success': False, 'error': str(e)}

    def _create_new_model_version(self, task: LearningTask, result: Dict[str, Any]):
        """创建新模型版本"""
        try:
            metrics = result['metrics']

            # 生成模型文件路径
            import re as _re
            if not _re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', str(task.model_id)) or '..' in str(task.model_id):
                raise ValueError('model_id路径身份非法')
            if not _re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', str(metrics.version)) or '..' in str(metrics.version):
                raise ValueError('version路径身份非法')
            # 先身份/重复校验再写任何文件:错票metrics/重复版本不得覆写旧模型文件
            if getattr(metrics, 'model_id', None) != task.model_id:
                logger.error(f"新版本身份不一致拒绝: task={task.model_id} metrics={getattr(metrics,'model_id',None)}")
                return
            for _rk in ('model_id', 'version'):
                if _rk in result and str(result[_rk]) != str(getattr(task, 'model_id', None) if _rk == 'model_id' else metrics.version):
                    logger.error(f"新版本result身份不一致拒绝: {_rk}={result[_rk]!r}")
                    return
            if any(v.version == metrics.version
                   for v in self.version_manager.versions.get(task.model_id, [])):
                logger.error(f"重复版本拒绝覆写: {task.model_id} v{metrics.version}")
                return
            model_dir = Path(self.storage_path) / "models" / task.model_id
            model_file = model_dir / f"model_{metrics.version}.pkl"
            if model_file.exists():
                logger.error(f"版本文件已存在拒绝覆写(孤儿/重复): {model_file}")
                return
            model_dir.mkdir(parents=True, exist_ok=True)

            _model_obj=result.get('model') or result.get('model_obj')
            model_data = {
                'model_id': task.model_id,
                'version': metrics.version,
                'training_config': task.config,
                'metrics': asdict(metrics),
                'model': _model_obj,
                'feature_schema': result.get('feature_schema') or result.get('feature_columns'),
                'metadata_only': _model_obj is None,
                'created_at': datetime.now().isoformat()
            }
            if _model_obj is None:
                logger.warning(f"持续学习版本无模型本体,仅元数据不可激活: {task.model_id}")

            # 临时文件写:登记成功后原子替换,任一步失败删临时不留半成品冒充版本
            import os as _os, uuid as _uuid
            _tmp_file = model_dir / f".model_{metrics.version}.{_os.getpid()}.{_uuid.uuid4().hex[:8]}.tmp"
            try:
                with open(_tmp_file, 'wb') as f:
                    pickle.dump(model_data, f)
            except Exception:
                _tmp_file.unlink(missing_ok=True)
                raise

            # 创建版本记录
            version = ModelVersion(
                model_id=task.model_id,
                version=metrics.version,
                file_path=str(model_file),
                metrics=metrics,
                config=task.config,
                metadata={
                    'learning_mode': task.learning_mode.value,
                    'trigger': task.trigger.value,
                    'task_id': task.task_id,
                    'metadata_only': _model_obj is None,
                },
                is_active=False,  # 新版本默认不激活
                is_baseline=False
            )

            # 添加版本:登记成功才原子替换到正式文件;登记失败删临时
            if not self.version_manager.add_version(version):
                _tmp_file.unlink(missing_ok=True)
                logger.error(f"新版本落盘失败,不激活: {task.model_id} v{metrics.version}")
                return
            try:
                _tmp_file.replace(model_file)
            except Exception as _re:
                _tmp_file.unlink(missing_ok=True)
                self.version_manager.remove_version(version)
                logger.error(f"新版本原子替换失败已回滚登记: {task.model_id} v{metrics.version}: {_re}")
                return

            # 自动激活门:默认开去留待主人决策,但激活前必须过证据门——
            # 无样本/指标非法/仅 accuracy 单指标胜出不得自动换模型。
            if _model_obj is not None and strict_bool(self.config.get('auto_activation', True)):
                current_active = self.version_manager.get_active_version(task.model_id)
                _ms = self.config.get('auto_activation_min_samples', 30)
                min_samples = _ms if isinstance(_ms, int) and not isinstance(_ms, bool) and _ms >= 1 else 30
                _hard, _soft = self.version_manager._activation_evidence(version, min_samples)
                if _hard or _soft:
                    logger.warning(
                        f"自动激活被证据门拒绝: {task.model_id} v{metrics.version} "
                        f"hard={_hard} soft={_soft},保持未激活")
                elif not current_active:
                    logger.warning(
                        f"自动激活跳过: {task.model_id} v{metrics.version} 无现行激活版本作基线对照,保持未激活待人工确认")
                elif (metrics.accuracy > current_active.metrics.accuracy
                      and metrics.f1_score >= current_active.metrics.f1_score):
                    if self.version_manager.activate_version(task.model_id, metrics.version):
                        logger.info(f"自动激活新版本: {task.model_id} v{metrics.version}")
                    else:
                        logger.error(f"自动激活落盘失败,未激活: {task.model_id} v{metrics.version}")
                else:
                    logger.info(
                        f"自动激活跳过: {task.model_id} v{metrics.version} "
                        f"accuracy/f1 未同时胜出现行版本,保持未激活")

            # 清理旧版本
            removed_count = self.version_manager.cleanup_old_versions(
                task.model_id,
                self.config.get('model_retention_count', 5)
            )

            if removed_count > 0:
                logger.info(f"清理了 {removed_count} 个旧版本")

        except Exception as e:
            logger.error(f"创建新模型版本失败: {e}")

    def _on_task_completed(self, task_id: str, future: Future):
        """任务完成回调(future 异常/取消也必须清理 active,不占配额泄漏)"""
        task = self.active_tasks.pop(task_id, None)
        try:
            result = future.result()
            if task is not None:
                _success = __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(
                    result.get('success') if isinstance(result, dict) else None)
                if str(getattr(task, 'status', '')).lower() not in (
                        'completed', 'failed', 'cancelled', 'canceled', 'error'):
                    task.status = 'completed' if _success else 'failed'
                    task.completed_at = task.completed_at or datetime.now()
                if _success:
                    logger.info(f"学习任务完成: {task_id} (模型: {task.model_id})")
                else:
                    logger.error(f"学习任务失败: {task_id} - {result.get('error', 'Unknown error') if isinstance(result, dict) else result!r}")
        except Exception as e:
            # future 异常/取消:任务置失败终态,active 已在上方清理
            if task is not None and str(getattr(task, 'status', '')).lower() not in (
                    'completed', 'failed', 'cancelled', 'canceled', 'error'):
                task.status = 'failed'
                task.error_message = str(e)
                task.completed_at = task.completed_at or datetime.now()
            logger.error(f"任务完成回调失败(active已清理): {e}")

    def _periodic_checks(self):
        """定期检查"""
        try:
            # 检查所有模型的数据漂移和性能退化
            for model_id in self.version_manager.versions.keys():
                self._check_learning_triggers(model_id)

        except Exception as e:
            logger.error(f"定期检查失败: {e}")

    def _check_learning_triggers(self, model_id: str):
        """检查学习触发条件"""
        try:
            # 检查数据漂移
            drift_result = self._drift_detectors.get(model_id, self.drift_detector).detect_drift() if model_id in self._drift_detectors else {'drift_detected':None,'assessed':False}
            if drift_result.get('drift_detected', False):
                # 实例级冷却(类级共享串号)+锁+上限;入队成功才占位
                import threading as _th
                if '_trigger_lock' not in self.__dict__:
                    self._trigger_lock = _th.Lock(); self._last_trigger_at = {}
                _now = datetime.now()
                with self._trigger_lock:
                    _last = self._last_trigger_at.get(model_id)
                    if _last and is_fresh_dt(_last, 3600, now=_now):
                        return
                if any(t.model_id == model_id for t in self.active_tasks.values()):
                    return
                logger.info(f"检测到数据漂移: {model_id}")
                _tid = self.trigger_learning(
                    model_id=model_id,
                    trigger=LearningTrigger.DATA_DRIFT,
                    priority=3,
                    config={'drift_result': drift_result}
                )
                if _tid:
                    with self._trigger_lock:
                        self._last_trigger_at[model_id] = _now
                        while len(self._last_trigger_at) > 1024:
                            self._last_trigger_at.pop(next(iter(self._last_trigger_at)))

            # 性能退化检查在record_prediction_metrics中处理

        except Exception as e:
            logger.error(f"检查学习触发条件失败: {e}")

    def _determine_model_status(self, model_id: str) -> str:
        """确定模型状态"""
        try:
            # 检查是否有活跃任务
            active_task_count = sum(1 for task in self.active_tasks.values() if task.model_id == model_id)
            if active_task_count > 0:
                return ModelStatus.TRAINING.value

            # 检查是否有活跃版本:文件不存在/metadata-only/未评估(无override标记)不报READY
            active_version = self.version_manager.get_active_version(model_id)
            if not active_version:
                return ModelStatus.ERROR.value
            _hard, _soft = self.version_manager._activation_evidence(active_version)
            _act = active_version.metadata.get('activation') if isinstance(active_version.metadata, dict) else None
            _overridden = isinstance(_act, dict) and _act.get('unassessed_override') is True
            if _hard or (_soft and not _overridden):
                return ModelStatus.ERROR.value

            # 检查性能状态
            degradation_result = self.performance_monitor.check_performance_degradation(model_id)
            if degradation_result.get('degradation_detected', False):
                return ModelStatus.DEPRECATED.value

            return ModelStatus.READY.value

        except Exception as e:
            logger.error(f"确定模型状态失败: {e}")
            return ModelStatus.ERROR.value

    def _generate_task_id(self, model_id: str) -> str:
        import uuid as _u
        return f"{model_id}_task_{_u.uuid4().hex[:16]}"

    def _generate_version_id(self) -> str:
        import uuid as _u
        return f"v_{_u.uuid4().hex[:16]}"

    def get_learning_statistics(self) -> Dict[str, Any]:
        """获取学习统计信息"""
        try:
            total_models = len(self.version_manager.versions)
            total_versions = sum(len(versions) for versions in self.version_manager.versions.values())
            active_tasks = len(self.active_tasks)
            pending_tasks = self.learning_tasks.qsize()

            # 计算平均性能提升
            performance_improvements = []
            for model_id, versions in self.version_manager.versions.items():
                if len(versions) > 1:
                    sorted_versions = sorted(versions, key=lambda v: v.created_at)
                    latest = sorted_versions[-1]
                    baseline = sorted_versions[0]
                    improvement = latest.metrics.accuracy - baseline.metrics.accuracy
                    performance_improvements.append(improvement)

            avg_improvement = np.mean(performance_improvements) if performance_improvements else 0.0

            return {
                'total_models': total_models,
                'total_versions': total_versions,
                'active_tasks': active_tasks,
                'pending_tasks': pending_tasks,
                'average_performance_improvement': avg_improvement,
                'service_status': 'running' if self.is_running else 'stopped',
                'config': __import__('copy').deepcopy(self.config)
            }

        except Exception as e:
            logger.error(f"获取学习统计信息失败: {e}")
            return {'error': str(e)}


# 全局实例
continuous_learning_manager = None


def get_continuous_learning_manager(storage_path: Optional[str] = None) -> ContinuousLearningManager:
    """获取持续学习管理器实例"""
    global continuous_learning_manager

    if continuous_learning_manager is not None:
        if storage_path is not None and str(storage_path) != str(continuous_learning_manager.storage_path):
            raise RuntimeError('ContinuousLearningManager单例已绑其他storage_path,拒绝静默串绑')
        return continuous_learning_manager
    continuous_learning_manager = ContinuousLearningManager(storage_path)
    return continuous_learning_manager


def start_continuous_learning():
    """启动持续学习服务的便捷函数"""
    manager = get_continuous_learning_manager()
    manager.start()


def stop_continuous_learning():
    """停止持续学习服务的便捷函数"""
    manager = get_continuous_learning_manager()
    manager.stop()
