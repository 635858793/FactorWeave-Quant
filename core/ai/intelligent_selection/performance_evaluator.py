"""
模型性能评估模块

提供历史性能跟踪、实时性能监控、模型可靠性评估和预测准确率分析功能
"""

import numpy as np
import math
import pandas as pd
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional, Union
from dataclasses import dataclass, asdict, field
from collections import deque
import json
from loguru import logger

from .config.selector_config import PerformanceEvaluationConfig
from core.database.unified_sqlite_access import UnifiedSQLiteAccess

def _perf_finite(v) -> bool:
    return (not isinstance(v, bool) and isinstance(v, (int, float))
            and math.isfinite(v))

def _perf_time(v, field_name) -> datetime:
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v.replace('Z', '+00:00'))
        except ValueError as _e:
            raise ValueError(f'{field_name}时间非法: {v!r}') from _e
    if not isinstance(v, datetime):
        raise ValueError(f'{field_name}须datetime: {v!r}')
    from datetime import timezone as _tz
    _now = datetime.now(_tz.utc) if v.tzinfo else datetime.now()
    _v = v.astimezone(_tz.utc) if v.tzinfo else v
    if (_v - _now).total_seconds() > 60:
        raise ValueError(f'{field_name}不得为未来: {v!r}')
    return v

@dataclass
class ModelMetrics:
    """模型指标"""
    accuracy: Optional[float] = None  # 未测为None,不填0冒充实测
    precision: Optional[float] = None
    recall: Optional[float] = None
    f1_score: Optional[float] = None
    mape: Optional[float] = None  # Mean Absolute Percentage Error
    sharpe_ratio: Optional[float] = None
    timestamp: datetime = field(default_factory=datetime.now)

    def __post_init__(self):
        for _f in ('accuracy', 'precision', 'recall', 'f1_score'):
            _v = getattr(self, _f)
            if _v is not None:
                if not _perf_finite(_v) or not (0.0 <= _v <= 1.0):
                    raise ValueError(f'{_f}须有限非bool [0,1]或None: {_v!r}')
                setattr(self, _f, float(_v))
        if self.mape is not None:
            if not _perf_finite(self.mape) or self.mape < 0:
                raise ValueError(f'mape须有限非bool非负或None: {self.mape!r}')
            self.mape = float(self.mape)
        if self.sharpe_ratio is not None:
            if not _perf_finite(self.sharpe_ratio):
                raise ValueError(f'sharpe_ratio须有限非bool或None: {self.sharpe_ratio!r}')
            self.sharpe_ratio = float(self.sharpe_ratio)
        self.timestamp = _perf_time(self.timestamp, 'metrics.timestamp')


@dataclass
class ModelPerformance:
    """模型性能数据"""
    model_type: str
    metrics: ModelMetrics
    composite_score: float
    reliability_score: Optional[float] = None  # 未测为None
    sample_size: int = 0
    evaluation_timestamp: datetime = field(default_factory=datetime.now)
    assessed: bool = False  # 零证据不得默认已评估
    metric_coverage: float = 0.0  # 已测指标权重占比,综合分按此封顶
    covered_metrics: List[str] = field(default_factory=list)

    def __post_init__(self):
        if not isinstance(self.model_type, str) or not self.model_type.strip():
            raise ValueError(f'model_type须非空字符串: {self.model_type!r}')
        self.model_type = self.model_type.strip()
        if not isinstance(self.metrics, ModelMetrics):
            raise ValueError('metrics须ModelMetrics')
        if not _perf_finite(self.composite_score) \
                or not (0.0 <= self.composite_score <= 1.0):
            raise ValueError(f'composite_score须有限非bool [0,1]: {self.composite_score!r}')
        self.composite_score = float(self.composite_score)
        if self.reliability_score is not None:
            if not _perf_finite(self.reliability_score) \
                    or not (0.0 <= self.reliability_score <= 1.0):
                raise ValueError(f'reliability_score须有限非bool [0,1]或None: {self.reliability_score!r}')
            self.reliability_score = float(self.reliability_score)
        if isinstance(self.sample_size, bool) or not isinstance(self.sample_size, int) \
                or self.sample_size < 0:
            raise ValueError(f'sample_size须非负整数: {self.sample_size!r}')
        self.evaluation_timestamp = _perf_time(
            self.evaluation_timestamp, 'evaluation_timestamp')
        from core.bool_parsing import is_valid_bool_value as _ivb, strict_bool as _sb
        if not _ivb(self.assessed):
            raise ValueError(f'assessed须布尔: {self.assessed!r}')
        self.assessed = _sb(self.assessed)
        if not _perf_finite(self.metric_coverage) \
                or not (0.0 <= self.metric_coverage <= 1.0):
            raise ValueError(f'metric_coverage须有限非bool [0,1]: {self.metric_coverage!r}')
        self.metric_coverage = float(self.metric_coverage)
        if isinstance(self.covered_metrics, (str, bytes, dict)) \
                or not isinstance(self.covered_metrics, (list, tuple)):
            raise ValueError('covered_metrics须list')
        _known = ('accuracy', 'precision', 'recall', 'f1_score', 'mape', 'sharpe_ratio')
        if any(_m not in _known for _m in self.covered_metrics) \
                or len(set(self.covered_metrics)) != len(self.covered_metrics):
            raise ValueError(f'covered_metrics非法/重复: {self.covered_metrics!r}')
        self.covered_metrics = list(self.covered_metrics)
        _measured = [_m for _m in _known if getattr(self.metrics, _m) is not None]
        if any(_m not in _measured for _m in self.covered_metrics):
            raise ValueError('covered_metrics含未测指标矛盾')
        # 综合分按覆盖封顶:assessed时composite不得超过coverage冒充全面评估
        # (未评估对象如摘要重构coverage未知,不以此误杀,消费方不得当assessed用)
        if self.assessed and self.composite_score > self.metric_coverage + 1e-9:
            raise ValueError(
                f'composite_score({self.composite_score})超过metric_coverage'
                f'({self.metric_coverage})矛盾')
        if self.assessed:
            if self.metric_coverage < 0.6 or self.sample_size < 5 or not _measured:
                raise ValueError('assessed须coverage>=0.6/sample>=5/有实测指标')

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典格式"""
        return {
            'model_type': self.model_type,
            'metrics': asdict(self.metrics),
            'composite_score': self.composite_score,
            'reliability_score': self.reliability_score,
            'sample_size': self.sample_size,
            'evaluation_timestamp': self.evaluation_timestamp.isoformat(),
            'assessed': self.assessed,
            'metric_coverage': self.metric_coverage,
            'covered_metrics': list(self.covered_metrics)
        }


_IDENTITY_KEYS = ('symbol', 'code', 'stock_code', 'ts_code', 'ticker')
_DATE_KEYS = ('date', 'datetime', 'trade_date', 'timestamp', 'time')

def _parse_pair_date(v):
    try:
        if v is None or isinstance(v, bool):
            return None
        if isinstance(v, datetime):
            return v.replace(tzinfo=None)
        from datetime import date as _date
        if isinstance(v, _date):
            return datetime(v.year, v.month, v.day)
        if isinstance(v, (int, float)):
            s = str(int(v))
            if len(s) == 8:
                return datetime.strptime(s, '%Y%m%d')
            if abs(v) >= 1e12:  # epoch ms
                return datetime.fromtimestamp(v / 1000)
            if abs(v) >= 1e9:  # epoch s
                return datetime.fromtimestamp(v)
            return None
        s = str(v).strip()
        if not s:
            return None
        if len(s) == 8 and s.isdigit():
            return datetime.strptime(s, '%Y%m%d')
        return datetime.fromisoformat(s.replace('Z', '+00:00')).replace(tzinfo=None)
    except Exception:
        return None

def _pair_identity_date_ok(pred, actual) -> bool:
    """逐行全身份列+全日期别名互核:任一侧带身份/日期而另一侧缺失、
    任一值冲突/不可解析即无效配对。两侧皆无(旧数据)才放行。"""
    if not isinstance(pred, dict) or not isinstance(actual, dict):
        return False
    _p_id = [pred[k] for k in _IDENTITY_KEYS if k in pred]
    _a_id = [actual[k] for k in _IDENTITY_KEYS if k in actual]
    if bool(_p_id) != bool(_a_id):
        return False
    if _p_id:
        from core.symbol_identity import identity_conflict
        if identity_conflict(_p_id + _a_id):
            return False
    _p_dt = [pred[k] for k in _DATE_KEYS if k in pred]
    _a_dt = [actual[k] for k in _DATE_KEYS if k in actual]
    if bool(_p_dt) != bool(_a_dt):
        return False
    if _p_dt:
        _parsed = [_parse_pair_date(v) for v in _p_dt + _a_dt]
        if any(v is None for v in _parsed) or len(set(_parsed)) != 1:
            return False
    return True

def _sanitize_pairs(predictions, actuals):
    """无效配对置 value=None 占位(保位置,不压缩成相邻方向样本)。"""
    if not isinstance(predictions, (list, tuple)) or not isinstance(actuals, (list, tuple)) \
            or len(predictions) != len(actuals):
        return [], [], 0
    _preds, _acts, _valid = [], [], 0
    for _p, _a in zip(predictions, actuals):
        if (_pair_identity_date_ok(_p, _a)
                and _valid_value(_p.get('value')) and _valid_value(_a.get('value'))):
            _preds.append(_p); _acts.append(_a); _valid += 1
        else:
            _preds.append({'value': None}); _acts.append({'value': None})
    return _preds, _acts, _valid

class AccuracyCalculator:
    """准确率计算器"""
    
    def calculate(self, predictions: List[Dict[str, Any]], 
                  actuals: List[Dict[str, Any]]) -> float:
        """计算准确率"""
        try:
            if len(predictions) != len(actuals) or len(predictions) == 0:
                return None  # 无样本未评估,不报0准确率
            predictions, actuals, _valid_pairs = _sanitize_pairs(predictions, actuals)
            if _valid_pairs == 0:
                return None

            # 按原始下标逐对判方向:无效相邻对跳过不压缩成相邻(防编造方向样本)
            if len(predictions) == 1:
                _p,_a = predictions[0],actuals[0]
                if not (isinstance(_p,dict) and isinstance(_a,dict)
                        and _valid_value(_p.get('value')) and _valid_value(_a.get('value'))
                        and _a.get('value') != 0):
                    return None
                return 1.0 if abs(_p['value']-_a['value'])/abs(_a['value']) <= 0.05 else 0.0
            correct = denom = 0
            for i in range(1, len(predictions)):
                _vals=[predictions[i].get('value') if isinstance(predictions[i],dict) else None,
                       predictions[i-1].get('value') if isinstance(predictions[i-1],dict) else None,
                       actuals[i].get('value') if isinstance(actuals[i],dict) else None,
                       actuals[i-1].get('value') if isinstance(actuals[i-1],dict) else None]
                if not all(_valid_value(v) for v in _vals):
                    continue
                denom += 1
                _pd = 1 if _vals[0]>_vals[1] else (-1 if _vals[0]<_vals[1] else 0)
                _ad = 1 if _vals[2]>_vals[3] else (-1 if _vals[2]<_vals[3] else 0)
                if _pd == _ad and _pd != 0:
                    correct += 1
            return correct / denom if denom > 0 else None
            
        except Exception as e:
            logger.error(f"准确率计算失败: {e}")
            return None  # 失败未评估不报0分


def _valid_value(v):
    return isinstance(v,(int,float)) and not isinstance(v,bool) and math.isfinite(v)

def _direction_counts(predictions, actuals):
    """方向分类计数: 正类=实际上涨, 预测正类=预测上涨。"""
    if len(predictions) != len(actuals):
        return None  # 长度不一致不静默截断
    predictions, actuals, _ = _sanitize_pairs(predictions, actuals)
    tp = fp = fn = 0
    for i in range(1, len(predictions)):
        _vals=[predictions[i].get('value'),predictions[i-1].get('value'),actuals[i].get('value'),actuals[i-1].get('value')]
        if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) for v in _vals): continue
        pred_up = _vals[0] > _vals[1]
        act_up = _vals[2] > _vals[3]
        if pred_up and act_up: tp += 1
        elif pred_up and not act_up: fp += 1
        elif act_up and not pred_up: fn += 1
    return tp, fp, fn


class PrecisionCalculator:
    """方向精确率 TP/(TP+FP) (此前 1-平均误差冒充)"""
    def calculate(self, predictions, actuals) -> float:
        _c = _direction_counts(predictions, actuals)
        if _c is None: return None
        tp, fp, _ = _c
        return tp / (tp + fp) if (tp + fp) else None


class RecallCalculator:
    """方向召回率 TP/(TP+FN) (此前样本数/100 冒充)"""
    def calculate(self, predictions, actuals) -> float:
        _c = _direction_counts(predictions, actuals)
        if _c is None: return None
        tp, _, fn = _c
        return tp / (tp + fn) if (tp + fn) else None


class F1ScoreCalculator:
    """F1分数计算器"""
    
    def calculate(self, predictions: List[Dict[str, Any]], 
                  actuals: List[Dict[str, Any]]) -> float:
        """计算F1分数"""
        try:
            precision_calc = PrecisionCalculator()
            recall_calc = RecallCalculator()
            
            precision = precision_calc.calculate(predictions, actuals)
            recall = recall_calc.calculate(predictions, actuals)
            
            if precision is None or recall is None:
                return None
            if precision + recall == 0:
                return 0.0  # 实测全错F1=0,不得冒充未评估抬综合分
            
            f1_score = 2 * (precision * recall) / (precision + recall)
            return f1_score
            
        except Exception as e:
            logger.error(f"F1分数计算失败: {e}")
            return None  # 失败未评估不报0分


class MAPECalculator:
    """平均绝对百分比误差计算器"""
    
    def calculate(self, predictions: List[Dict[str, Any]], 
                  actuals: List[Dict[str, Any]]) -> float:
        """计算MAPE"""
        try:
            if len(predictions) != len(actuals) or len(predictions) == 0:
                return None  # 无样本未评估
            predictions, actuals, _ = _sanitize_pairs(predictions, actuals)
            mape_sum = 0.0
            valid_count = 0
            
            for pred, actual in zip(predictions, actuals):
                pred_value = pred.get('value') if isinstance(pred,dict) else None
                actual_value = actual.get('value') if isinstance(actual,dict) else None
                if not _valid_value(pred_value) or not _valid_value(actual_value):
                    continue
                if actual_value != 0:
                    ape = abs(pred_value - actual_value) / abs(actual_value)
                    mape_sum += ape
                    valid_count += 1
            
            if valid_count == 0:
                return None
            
            mape = mape_sum / valid_count
            return mape
            
        except Exception as e:
            logger.error(f"MAPE计算失败: {e}")
            return None


class SharpeRatioCalculator:
    """夏普比率计算器"""
    
    def calculate(self, predictions: List[Dict[str, Any]], 
                  actuals: List[Dict[str, Any]]) -> float:
        """计算夏普比率"""
        try:
            if len(predictions) < 2 or len(predictions) != len(actuals):
                return None
            predictions, actuals, _ = _sanitize_pairs(predictions, actuals)
            # 计算收益率
            returns = []
            for i in range(1, len(predictions)):
                pred_value = predictions[i].get('value')
                prev_pred_value = predictions[i-1].get('value')
                actual_value = actuals[i].get('value')
                prev_actual_value = actuals[i-1].get('value')
                if not all(_valid_value(v) for v in (pred_value,prev_pred_value,actual_value,prev_actual_value)):
                    continue
                
                if prev_pred_value != 0 and prev_actual_value != 0:
                    pred_return = (pred_value - prev_pred_value) / prev_pred_value
                    actual_return = (actual_value - prev_actual_value) / prev_actual_value
                    
                    # 计算预测收益与实际收益的匹配度
                    # 策略收益: 按预测方向持有实际收益 (此前误差绝对值恒正假Sharpe)
                    returns.append((1 if pred_return > 0 else -1 if pred_return < 0 else 0) * actual_return)
            
            if not returns:
                return None
            
            # 假设无风险收益率为0
            mean_return = np.mean(returns)
            std_return = np.std(returns)
            
            if std_return == 0 or not np.isfinite(std_return):
                return None
            
            sharpe_ratio = mean_return / std_return
            return sharpe_ratio  # 单期口径, 不钳制不年化冒充
            
        except Exception as e:
            logger.error(f"夏普比率计算失败: {e}")
            return None  # 失败未评估不报0分


class PerformanceDatabase:
    """性能数据库"""
    
    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self.db_path = config.get('path', 'data/performance.sqlite') if isinstance(config, dict) else 'data/performance.sqlite'
        self._init_database()
    
    def _get_db(self) -> UnifiedSQLiteAccess:
        return UnifiedSQLiteAccess.get_instance(self.db_path)
    
    def _init_database(self):
        """初始化数据库"""
        try:
            import os
            os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
            
            db = self._get_db()
            with db.get_connection() as conn:
                cursor = conn.cursor()
                
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS model_performance (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        model_type TEXT NOT NULL,
                        metrics TEXT NOT NULL,
                        composite_score REAL NOT NULL,
                        reliability_score REAL,
                        sample_size INTEGER NOT NULL,
                        evaluation_timestamp TEXT NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                ''')
                try: cursor.execute('ALTER TABLE model_performance ADD COLUMN assessed INTEGER DEFAULT 0')
                except Exception: pass
                try: cursor.execute('ALTER TABLE model_performance ADD COLUMN metric_coverage REAL')
                except Exception: pass
        except Exception as e:
            logger.error(f"数据库初始化失败: {e}")
    
    def save_performance(self, performance: ModelPerformance):
        """保存性能数据:构造校验重验+allow_nan=False,NaN/Inf拒绝落盘。"""
        try:
            if not isinstance(performance, ModelPerformance):
                raise ValueError('performance须ModelPerformance')
            # 对象可能构造后被改写,落盘前整批重验
            performance = ModelPerformance(
                model_type=performance.model_type, metrics=ModelMetrics(
                    accuracy=performance.metrics.accuracy,
                    precision=performance.metrics.precision,
                    recall=performance.metrics.recall,
                    f1_score=performance.metrics.f1_score,
                    mape=performance.metrics.mape,
                    sharpe_ratio=performance.metrics.sharpe_ratio,
                    timestamp=performance.metrics.timestamp),
                composite_score=performance.composite_score,
                reliability_score=performance.reliability_score,
                sample_size=performance.sample_size,
                evaluation_timestamp=performance.evaluation_timestamp,
                assessed=performance.assessed,
                metric_coverage=performance.metric_coverage,
                covered_metrics=list(performance.covered_metrics))
            db = self._get_db()
            with db.get_connection() as conn:
                cursor = conn.cursor()
                
                _md=asdict(performance.metrics); _md['timestamp']=performance.metrics.timestamp.isoformat()
                cursor.execute('''
                    INSERT INTO model_performance
                    (model_type, metrics, composite_score, reliability_score, sample_size, evaluation_timestamp, assessed, metric_coverage)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    performance.model_type,
                    json.dumps(_md, allow_nan=False),
                    performance.composite_score,
                    performance.reliability_score,
                    performance.sample_size,
                    performance.evaluation_timestamp.isoformat(),
                    1 if performance.assessed else 0,
                    float(performance.metric_coverage)
                ))
            return True
            
        except Exception as e:
            logger.error(f"保存性能数据失败: {e}"); return False
    
    def get_performance_history(self, model_type: str, 
                               days: int = 30) -> List[ModelPerformance]:
        """获取历史性能数据"""
        if isinstance(days,bool) or not isinstance(days,int) or not (1<=days<=3650):
            raise ValueError(f'days须1..3650正整数: {days!r}')
        try:
            db = self._get_db()
            with db.get_connection() as conn:
                cursor = conn.cursor()
                
                since_date = (datetime.now() - timedelta(days=days)).isoformat()
                until_date = (datetime.now() + timedelta(seconds=60)).isoformat()
                cursor.execute('''
                    SELECT model_type, metrics, composite_score, reliability_score,
                           sample_size, evaluation_timestamp, assessed, metric_coverage
                    FROM model_performance
                    WHERE model_type = ? AND evaluation_timestamp >= ? AND evaluation_timestamp <= ?
                    ORDER BY evaluation_timestamp DESC
                    LIMIT 1001
                ''', (model_type, since_date, until_date))
                
                results = cursor.fetchall()
                self.last_history_truncated = len(results) > 1000
                results = results[:1000]
                
                performances = []; self.last_history_dropped=0
                from core.strict_json import strict_json_loads as _sj
                from core.bool_parsing import is_valid_bool_value as _ivb, strict_bool as _sb
                for row in results:
                    try:
                        if row[0] != model_type:
                            raise ValueError(f'性能历史model_type串号: {row[0]!r}!={model_type!r}')
                        metrics_dict = _sj(row[1]) if isinstance(row[1], str) else row[1]
                        if not isinstance(metrics_dict, dict):
                            raise ValueError('metrics须dict')
                        metrics = ModelMetrics(**metrics_dict)
                        _cov = row[7] if len(row) > 7 else None
                        if _cov is None:
                            # 旧行无coverage:按已测指标权重重算,不默认满覆盖
                            _w = {'accuracy': 0.3, 'precision': 0.2, 'recall': 0.2,
                                  'f1_score': 0.15, 'mape': 0.1, 'sharpe_ratio': 0.05}
                            _cov = sum(w for k, w in _w.items()
                                       if getattr(metrics, k, None) is not None) / sum(_w.values())
                        elif not _perf_finite(_cov) or not (0.0 <= _cov <= 1.0):
                            raise ValueError(f'metric_coverage坏行拒绝钳制: {_cov!r}')
                        _raw_assessed = row[6] if len(row) > 6 else None
                        if _raw_assessed is not None and not _ivb(_raw_assessed):
                            raise ValueError(f'assessed坏行拒绝: {_raw_assessed!r}')
                        _assessed = bool(_sb(_raw_assessed) if _raw_assessed is not None else False) \
                            and float(_cov) >= 0.6
                        # assessed还须sample>=5等构造一致性;不满足降未评估保留行
                        _sample = row[4]
                        if _assessed and (isinstance(_sample, bool)
                                          or not isinstance(_sample, int) or _sample < 5):
                            _assessed = False
                        performance = ModelPerformance(
                            model_type=row[0], metrics=metrics, composite_score=row[2],
                            reliability_score=row[3], sample_size=row[4],
                            evaluation_timestamp=row[5],
                            assessed=_assessed, metric_coverage=float(_cov),
                            covered_metrics=[k for k in ('accuracy','precision','recall','f1_score','mape','sharpe_ratio')
                                             if getattr(metrics, k, None) is not None])
                        performances.append(performance)
                    except Exception as _e:
                        self.last_history_dropped+=1; logger.warning(f"性能历史坏行隔离: {_e}")
                
                return performances
            
        except Exception as e:
            logger.error(f"获取历史性能数据失败: {e}")
            return []


class ModelPerformanceEvaluator:
    """模型性能评估器"""
    
    def __init__(self, config: PerformanceEvaluationConfig):
        self.config = config
        
        # 获取数据库配置
        db_config = config.database if config.database else {}
        self.performance_db = PerformanceDatabase(db_config)
        
        self.metric_calculators = {
            'accuracy': AccuracyCalculator(),
            'precision': PrecisionCalculator(),
            'recall': RecallCalculator(),
            'f1_score': F1ScoreCalculator(),
            'mape': MAPECalculator(),
            'sharpe_ratio': SharpeRatioCalculator()
        }
        
        # 缓存最近的结果
        self._recent_evaluations = deque(maxlen=100)
        
        logger.info("模型性能评估器初始化完成")
    
    def evaluate_model_performance(self,
                                 model_type: str,
                                 prediction_results: List[Dict[str, Any]],
                                 actual_results: List[Dict[str, Any]]) -> ModelPerformance:
        """评估模型性能"""
        
        try:
            if len(prediction_results) != len(actual_results):
                raise ValueError("预测结果与实际结果数量不匹配")
            
            if len(prediction_results) == 0:
                logger.warning("没有预测结果可评估")
                return self._get_default_performance(model_type)
            
            _sp, _sa, _valid_pairs = _sanitize_pairs(prediction_results, actual_results)
            self.last_valid_pair_count = _valid_pairs
            self.last_invalid_pair_count = len(prediction_results) - _valid_pairs
            # 计算各项指标(占位保位置,无效配对不进任何指标)
            prediction_results, actual_results = _sp, _sa
            metrics = {}
            for metric_name, calculator in self.metric_calculators.items():
                try:
                    metrics[metric_name] = calculator.calculate(
                        prediction_results, actual_results
                    )
                except Exception as e:
                    logger.warning(f"计算{metric_name}指标失败: {e}")
                    metrics[metric_name] = None
            
            # 计算综合评分
            composite_score = self._calculate_composite_score(metrics)
            
            # 评估可靠性
            reliability = self._assess_reliability(prediction_results, actual_results)
            
            performance = ModelPerformance(
                model_type=model_type,
                metrics=ModelMetrics(**metrics),
                composite_score=composite_score,
                reliability_score=reliability,
                sample_size=_valid_pairs,
                evaluation_timestamp=datetime.now(),
                assessed=(getattr(self, 'last_metric_coverage_ratio', 0.0) >= 0.6
                          and _valid_pairs >= 5),
                metric_coverage=getattr(self, 'last_metric_coverage_ratio', 0.0),
                covered_metrics=list(getattr(self, 'last_metric_coverage', []))
            )
            
            if not self.performance_db.save_performance(performance):
                performance.assessed=False; self.last_save_error='save_failed'
                logger.error('性能保存失败,结果标未评估不报完成')
            
            # 添加到缓存
            self._recent_evaluations.append(performance)
            
            logger.info(f"模型{model_type}性能评估完成: 综合评分={composite_score:.3f}, "
                       f"可靠性={reliability if reliability is None else round(reliability,3)}, 有效配对={_valid_pairs}")
            
            return performance
            
        except Exception as e:
            logger.error(f"模型性能评估失败: {e}")
            return self._get_default_performance(model_type)
    
    def _calculate_composite_score(self, metrics: Dict[str, float]) -> float:
        """计算综合评分"""
        weights = getattr(self.config, 'metric_weights', {
            'accuracy': 0.3,
            'precision': 0.2,
            'recall': 0.2,
            'f1_score': 0.15,
            'mape': 0.1,
            'sharpe_ratio': 0.05
        })
        
        score = 0.0
        total_weight = 0.0
        all_weight = 0.0
        self.last_metric_coverage=[]
        for metric_name, weight in weights.items():
            if isinstance(weight,bool) or not isinstance(weight,(int,float)) or not math.isfinite(weight) or weight<0:
                raise ValueError(f'指标权重非法: {metric_name}={weight!r}')
            all_weight += weight
            if metric_name in metrics and isinstance(metrics[metric_name],(int,float)) and not isinstance(metrics[metric_name],bool) and math.isfinite(metrics[metric_name]):
                self.last_metric_coverage.append(metric_name)
                normalized_value = self._normalize_metric(metric_name, metrics[metric_name])
                score += normalized_value * weight
                total_weight += weight
        # 按覆盖封顶:单指标满分不得重归一成综合满分
        self.last_metric_coverage_ratio = (total_weight / all_weight) if all_weight > 0 else 0.0
        return score / all_weight if all_weight > 0 else 0.0
    
    def _normalize_metric(self, metric_name: str, value: float) -> float:
        """标准化指标值;非有限记0不钳满分"""
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return 0.0
        if metric_name == 'mape':
            # MAPE越小越好，所以需要反转
            return max(0, 1 - value)
        elif metric_name == 'sharpe_ratio':
            # 夏普比率通常在-2到2之间
            return max(0, min(1, (value + 2) / 4))
        else:
            # 其他指标假设在0-1范围内
            return max(0, min(1, value))
    
    def _assess_reliability(self, predictions: List[Dict[str, Any]], 
                           actuals: List[Dict[str, Any]]) -> float:
        """误差一致性/稳定性评分（未校准，非概率可靠性）"""
        try:
            _, _, _valid_pairs = _sanitize_pairs(predictions, actuals)
            if _valid_pairs < 5:
                return None  # 有效配对太少未评估

            # 计算预测一致性
            consistency_score = self._calculate_consistency(predictions, actuals)
            
            # 计算稳定性
            stability_score = self._calculate_stability(predictions, actuals)
            
            # 综合评分
            if consistency_score is None or stability_score is None: return None
            reliability = (consistency_score * 0.6 + stability_score * 0.4)
            
            return max(0, min(1, reliability)) if math.isfinite(reliability) else 0.0
            
        except Exception as e:
            logger.error(f"稳定性评分失败: {e}")
            return None  # 失败未评估不报0分
    
    def _calculate_consistency(self, predictions: List[Dict[str, Any]], 
                              actuals: List[Dict[str, Any]]) -> float:
        """计算预测一致性"""
        predictions, actuals, _ = _sanitize_pairs(predictions, actuals)
        try:
            errors = [
                abs(pred.get('value') - actual.get('value')) / abs(actual.get('value'))
                for pred, actual in zip(predictions, actuals)
                if isinstance(pred,dict) and isinstance(actual,dict)
                and _valid_value(pred.get('value')) and _valid_value(actual.get('value'))
                and actual.get('value') != 0
            ]
            
            if not errors:
                return None  # 失败未评估不报0分
            
            # 一致性 = 1 - 误差变异系数
            mean_error = np.mean(errors)
            std_error = np.std(errors)
            
            if mean_error == 0:
                return 1.0
            
            cv = std_error / mean_error  # 变异系数
            consistency = max(0, 1 - cv)
            
            return consistency
            
        except Exception as e:
            logger.error(f"一致性计算失败: {e}")
            return None  # 失败未评估不报0分
    
    def _calculate_stability(self, predictions: List[Dict[str, Any]], 
                            actuals: List[Dict[str, Any]]) -> float:
        """计算稳定性"""
        predictions, actuals, _ = _sanitize_pairs(predictions, actuals)
        try:
            if len(predictions) < 3:
                return 0.0  # 样本太少不编造
            
            # 计算相邻预测的差异
            differences = []
            for i in range(1, len(predictions)):
                current_pred = predictions[i].get('value')
                prev_pred = predictions[i-1].get('value')
                current_actual = actuals[i].get('value')
                prev_actual = actuals[i-1].get('value')
                if not all(_valid_value(v) for v in (current_pred,prev_pred,current_actual,prev_actual)):
                    continue
                
                if prev_pred != 0 and prev_actual != 0:
                    pred_change = abs(current_pred - prev_pred) / abs(prev_pred)
                    actual_change = abs(current_actual - prev_actual) / abs(prev_actual)
                    
                    # 计算变化的一致性
                    change_consistency = 1 - abs(pred_change - actual_change)
                    differences.append(max(0, change_consistency))
            
            if not differences:
                return 0.0  # 无证据不编造
            
            stability = np.mean(differences)
            return max(0, min(1, stability)) if math.isfinite(stability) else 0.0
            
        except Exception as e:
            logger.error(f"稳定性计算失败: {e}")
            return None  # 失败未评估不报0分
    
    def _get_default_performance(self, model_type: str) -> ModelPerformance:
        """获取默认性能数据"""
        default_metrics = ModelMetrics(
            accuracy=0.0,
            precision=0.0,
            recall=0.0,
            f1_score=0.0,
            mape=1.0,
            sharpe_ratio=0.0,
            timestamp=datetime.now()
        )
        
        return ModelPerformance(
            model_type=model_type,
            metrics=default_metrics,
            composite_score=0.0,
            reliability_score=0.0,
            sample_size=0,
            evaluation_timestamp=datetime.now(),
            assessed=False  # 默认零分非实测
        )
    
    def get_performance_summary(self, model_type: str) -> Dict[str, Any]:
        """获取性能摘要:截断/剔除/陈旧必须披露(truncated/partial/degraded),
        evaluation_timestamp 透传最新一条原评估时间,不盖当前时间。"""
        try:
            history = self.performance_db.get_performance_history(model_type, days=30)
            from core.bool_parsing import strict_bool as _sb214
            _truncated = _sb214(getattr(self.performance_db,
                                         'last_history_truncated', False))
            _dropped_hist = getattr(self.performance_db,
                                    'last_history_dropped', 0)
            if isinstance(_dropped_hist, bool) or not isinstance(
                    _dropped_hist, int) or _dropped_hist < 0:
                _dropped_hist = 0
            if not history:
                return {
                    'model_type': model_type,
                    'available': False,
                    'truncated': _truncated,
                    'partial': bool(_truncated or _dropped_hist),
                    'degraded': bool(_truncated or _dropped_hist),
                    'dropped_history': _dropped_hist,
                    'message': '暂无性能数据'
                }

            # 逐行校验:NaN/超界/负样本/身份不符/时间非法剔除计数
            import math as _m
            _now = datetime.now()
            def _row_ok(p):
                _ts = getattr(p, 'evaluation_timestamp', None)
                return (getattr(p, 'assessed', False) is True
                        and getattr(p, 'model_type', model_type) == model_type
                        and isinstance(_ts, datetime)
                        and _ts <= _now + timedelta(seconds=60)
                        and isinstance(p.composite_score, (int, float))
                        and not isinstance(p.composite_score, bool)
                        and _m.isfinite(p.composite_score)
                        and 0 <= p.composite_score <= 1
                        and isinstance(p.reliability_score, (int, float))
                        and not isinstance(p.reliability_score, bool)
                        and _m.isfinite(p.reliability_score)
                        and 0 <= p.reliability_score <= 1
                        and isinstance(p.sample_size, int)
                        and not isinstance(p.sample_size, bool)
                        and p.sample_size > 0)
            _valid = [p for p in history if _row_ok(p)]
            _dropped = len(history) - len(_valid)
            history = sorted(_valid, key=lambda p: p.evaluation_timestamp,
                             reverse=True)
            if not history:
                return {'model_type': model_type, 'available': False,
                        'truncated': _truncated,
                        'partial': True, 'degraded': True,
                        'message': '性能记录全部非法已剔除',
                        'dropped_invalid': _dropped,
                        'dropped_history': _dropped_hist}
            scores = [p.composite_score for p in history]
            reliabilities = [p.reliability_score for p in history]
            sample_sizes = [p.sample_size for p in history]
            _latest = history[0].evaluation_timestamp
            _age_days = max(0.0, (_now - _latest).total_seconds() / 86400.0)
            _stale = _age_days > 7
            _partial = bool(_truncated or _dropped or _dropped_hist)
            summary = {
                'model_type': model_type,
                'available': True,
                'dropped_invalid': _dropped,
                'dropped_history': _dropped_hist,
                'truncated': _truncated,
                'partial': _partial,
                'degraded': bool(_partial or _stale),
                'stale': _stale,
                'evaluation_timestamp': _latest.isoformat(),
                'latest_evaluation_timestamp': _latest.isoformat(),
                'age_days': _age_days,
                'evaluation_count': len(history),
                'composite_score': {
                    'current': scores[0] if scores else 0.0,
                    'average': float(np.mean(scores)) if scores else 0.0,
                    'best': max(scores) if scores else 0.0,
                    'worst': min(scores) if scores else 0.0,
                    'trend': 'improving' if len(scores) > 1 and scores[0] > scores[-1] else 'declining' if len(scores) > 1 and scores[0] < scores[-1] else 'stable'
                },
                'reliability': {
                    'current': reliabilities[0] if reliabilities else 0.0,
                    'average': float(np.mean(reliabilities)) if reliabilities else 0.0
                },
                'sample_size': {
                    'total': sum(sample_sizes),
                    'average': float(np.mean(sample_sizes)) if sample_sizes else 0.0,
                    'recent': sample_sizes[0] if sample_sizes else 0
                }
            }

            return summary

        except Exception as e:
            logger.error(f"获取性能摘要失败: {e}")
            return {
                'model_type': model_type,
                'available': False,
                'truncated': False, 'partial': True, 'degraded': True,
                'message': f'获取性能摘要失败: {e}'
            }
