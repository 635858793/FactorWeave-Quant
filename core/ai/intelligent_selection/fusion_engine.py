"""
预测结果融合引擎

提供多种融合策略对多个模型的预测结果进行综合处理。
"""

from loguru import logger
import math
import numpy as np
from datetime import datetime
from typing import List, Dict, Any, Optional, Union
from dataclasses import dataclass
from enum import Enum

from .config.selector_config import FusionConfig
from .config.model_profiles import ModelProfile

class FusionMethod(Enum):
    """融合方法枚举"""
    WEIGHTED_AVERAGE = "weighted_average"
    VOTING = "voting"
    STACKING = "stacking"
    DYNAMIC_WEIGHT = "dynamic_weight"
    CONFIDENCE_BASED = "confidence_based"
    ADAPTIVE_FUSION = "adaptive_fusion"


@dataclass
class ModelPrediction:
    """模型预测结果。score 为误差一致性/稳定性等未校准评分，非概率。"""
    model_type: str
    prediction_value: float
    score: float
    timestamp: datetime
    metadata: Dict[str, Any] = None
    confidence: Any = None
    confidence_source: str = 'stability_consistency_uncalibrated'
    confidence_calibrated: bool = False


@dataclass
class EnsemblePredictionResult:
    """集成预测结果。score/vote_share 为未校准评分/投票份额，非概率。"""
    final_prediction: float
    score: float
    contributing_models: List[str]
    fusion_method: str
    individual_predictions: List[ModelPrediction]
    timestamp: datetime
    metadata: Dict[str, Any] = None
    confidence: Any = None
    vote_share: Any = None
    confidence_source: str = 'ensemble_score_uncalibrated'
    confidence_calibrated: bool = False



def _valid_predictions(predictions):
    """真实且有正评分的成员才进融合;dummy/零值/None/零分剔除,不等权回退。"""
    valid, excluded = [], []
    for pred in predictions or []:
        md = pred.metadata if isinstance(getattr(pred, 'metadata', None), dict) else {}
        score = getattr(pred, 'score', None)
        from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
        _ts = getattr(pred, 'timestamp', None)
        from datetime import timezone as _tz
        _now = datetime.now(_tz.utc)
        _ts_utc = _ts.astimezone(_tz.utc) if isinstance(_ts,datetime) and _ts.tzinfo is not None else (_ts.astimezone(_tz.utc) if isinstance(_ts,datetime) else None)  # naive按本地时区,勿当UTC
        _ts_ok = _ts_utc is not None and _ts_utc <= _now and (_now - _ts_utc).total_seconds() <= 7*86400
        # is_real须显式True且using_fallback显式False才进融合:
        # 缺字段/歧义值(1/"true"/None)一律excluded披露,不默认真实
        ok = (md.get('is_real') is True
              and md.get('using_fallback') is False
              and isinstance(score, (int, float)) and not isinstance(score, bool)
              and math.isfinite(score) and 0 < score <= 1
              and isinstance(pred.prediction_value, (int, float)) and not isinstance(pred.prediction_value, bool)
              and math.isfinite(pred.prediction_value) and _ts_ok)
        (valid if ok else excluded).append(pred)
    return valid, excluded


def _dedupe_predictions(valid):
    """同模型重复(iter221B):完全相同只留一条;冲突预测整组剔除,
    不挑最高分冒充该模型意见。返回 (kept, dup_excluded, reasons)。"""
    _groups = {}
    for _p in valid or []:
        _groups.setdefault(_p.model_type, []).append(_p)
    kept, dup_excluded, reasons = [], [], {}
    for _model, _group in _groups.items():
        if len(_group) == 1:
            kept.append(_group[0]); continue
        _sigs = {(float(_p.prediction_value), float(_p.score))
                 for _p in _group}
        if len(_sigs) == 1:
            kept.append(_group[0])
            dup_excluded.extend(_group[1:])
            reasons[_model] = 'duplicate_identical'
        else:
            dup_excluded.extend(_group)
            reasons[_model] = 'duplicate_conflict'
    return kept, dup_excluded, reasons


def _exclusion_reasons(excluded, overrides=None):
    reasons = {}
    for p in excluded or []:
        if overrides and p.model_type in overrides:
            reasons[p.model_type] = overrides[p.model_type]
            continue
        md = p.metadata if isinstance(getattr(p, 'metadata', None), dict) else {}
        if md.get('is_real') is not True:
            reasons[p.model_type] = 'is_real_not_explicit_true'
        elif md.get('using_fallback') is not False:
            reasons[p.model_type] = 'using_fallback_not_explicit_false'
        else:
            reasons[p.model_type] = 'invalid_score_value_or_stale'
    return reasons


def _no_signal_result(method, predictions, excluded):
    return EnsemblePredictionResult(
        final_prediction=0.0, score=0.0, contributing_models=[],
        fusion_method=method, individual_predictions=list(predictions or []),
        timestamp=datetime.now(),
        metadata={'no_signal': True, 'coverage': 0.0, 'degraded': True,
                  'excluded_models': [p.model_type for p in excluded],
                    'excluded_reasons': _exclusion_reasons(excluded),
                  'excluded_reasons': _exclusion_reasons(excluded)})


class WeightedAverageFusion:
    """加权平均融合策略"""
    
    def __init__(self, config: FusionConfig):
        self.config = config
        self.weight_calculator = DynamicWeightCalculator(config)
    
    def fuse_predictions(self, predictions: List[ModelPrediction]) -> EnsemblePredictionResult:
        """加权平均融合"""
        try:
            predictions, excluded = _valid_predictions(predictions)
            predictions, _dup_ex, _dup_reasons = _dedupe_predictions(predictions)
            excluded = excluded + _dup_ex
            if not predictions:
                _r = _no_signal_result(FusionMethod.WEIGHTED_AVERAGE.value, predictions, excluded)
                _r.metadata['excluded_reasons'] = _exclusion_reasons(excluded, _dup_reasons)
                return _r
            # 计算动态权重
            weights = self.weight_calculator.calculate_weights(predictions)
            
            # 加权平均
            total_weight = sum(weights.values())
            if total_weight == 0:
                return _no_signal_result(FusionMethod.WEIGHTED_AVERAGE.value, predictions, excluded)
            
            weighted_sum = sum(
                pred.prediction_value * weights.get(pred.model_type, 0.0)
                for pred in predictions
            )
            missing_weights = [p.model_type for p in predictions if p.model_type not in weights]
            if missing_weights:
                logger.warning(f"以下模型在权重计算中缺失，将获得0权重: {missing_weights}")
            final_prediction = weighted_sum / total_weight
            
            # 计算综合未校准评分
            confidence = self._calculate_confidence(predictions, weights)
            
            # 贡献模型列表
            contributing_models = [pred.model_type for pred in predictions]
            
            return EnsemblePredictionResult(
                final_prediction=final_prediction,
                score=confidence,
                contributing_models=contributing_models,
                fusion_method=FusionMethod.WEIGHTED_AVERAGE.value,
                individual_predictions=predictions,
                timestamp=datetime.now(),
                metadata={
                    'weights': weights,
                    'weight_source': getattr(self.weight_calculator, 'last_weight_source', 'score_only'),
                    'coverage': len(predictions) / max(1, len(predictions) + len(excluded)),
                    'excluded_models': [p.model_type for p in excluded],
                    'excluded_reasons': _exclusion_reasons(excluded, _dup_reasons),
                    'method_specific': {
                        'total_weight': total_weight,
                        'prediction_count': len(predictions)
                    }
                }
            )
            
        except Exception as e:
            logger.error(f"加权平均融合失败: {e}")
            # 返回默认融合结果
            return self._get_fallback_result(predictions)
    
    def _calculate_confidence(self, predictions: List[ModelPrediction], 
                            weights: Dict[str, float]) -> float:
        """计算融合后的未校准评分（非概率）"""
        try:
            # 基于模型未校准评分和权重计算综合评分
            weighted_confidences = [
                pred.score * weights.get(pred.model_type, 0.0)
                for pred in predictions
            ]
            
            total_weight = sum(weights.values())
            if total_weight == 0:
                return 0.0  # 无权重不编造
            
            confidence = sum(weighted_confidences) / total_weight
            import math as _m
            return min(max(confidence, 0.0), 1.0) if _m.isfinite(confidence) else 0.0  # NaN不传播
            
        except Exception as e:
            logger.warning(f"计算融合置信度失败: {e}")
            return 0.0  # 无权重不编造
    
    def _get_fallback_result(self, predictions: List[ModelPrediction]) -> EnsemblePredictionResult:
        """获取融合失败时的默认结果"""
        if not predictions:
            return EnsemblePredictionResult(
                final_prediction=0.0,
                score=0.0,
                contributing_models=[],
                fusion_method=FusionMethod.WEIGHTED_AVERAGE.value,
                individual_predictions=[],
                timestamp=datetime.now()
            )
        
        predictions, excluded = _valid_predictions(predictions)
        predictions, _dup_ex, _dup_reasons = _dedupe_predictions(predictions)
        excluded = excluded + _dup_ex
        if not predictions:
            return _no_signal_result(FusionMethod.WEIGHTED_AVERAGE.value + "_fallback", predictions, excluded)
        _w = [float(p.score) for p in predictions]
        avg_prediction = float(np.average([p.prediction_value for p in predictions], weights=_w))
        avg_confidence = float(np.average(_w, weights=_w))
        
        return EnsemblePredictionResult(
            final_prediction=avg_prediction,
            score=avg_confidence,
            contributing_models=[p.model_type for p in predictions],
            fusion_method=FusionMethod.WEIGHTED_AVERAGE.value + "_fallback",
            individual_predictions=predictions,
            timestamp=datetime.now(),
            metadata={'fallback': True, 'degraded': True,
                      'excluded_models': [p.model_type for p in excluded],
                      'excluded_reasons': _exclusion_reasons(excluded, _dup_reasons)}
        )


class VotingFusion:
    """投票融合策略"""
    
    def __init__(self, config: FusionConfig):
        self.config = config
    
    def fuse_predictions(self, predictions: List[ModelPrediction]) -> EnsemblePredictionResult:
        """投票融合"""
        try:
            predictions, excluded = _valid_predictions(predictions)
            predictions, _dup_ex, _dup_reasons = _dedupe_predictions(predictions)
            excluded = excluded + _dup_ex
            if not predictions:
                _r = _no_signal_result(FusionMethod.VOTING.value, predictions, excluded)
                _r.metadata['excluded_reasons'] = _exclusion_reasons(excluded, _dup_reasons)
                return _r
            # 基于未校准评分进行加权投票
            weighted_votes = {}
            total_weight = 0
            
            for pred in predictions:
                weight = pred.score  # 未校准评分作票重
                weighted_votes[pred.prediction_value] = \
                    weighted_votes.get(pred.prediction_value, 0) + weight
                total_weight += weight
            
            if total_weight == 0:
                return _no_signal_result(FusionMethod.VOTING.value, predictions, excluded)
            
            # 选择得票最多的预测值
            final_prediction = max(weighted_votes.items(), key=lambda x: x[1])[0]
            
            # 获胜得票比例是投票份额，非校准置信度
            winning_votes = weighted_votes[final_prediction]
            confidence = winning_votes / total_weight if total_weight > 0 else 0.0
            
            return EnsemblePredictionResult(
                final_prediction=final_prediction,
                score=confidence,
                vote_share=confidence,
                confidence_source='vote_share_uncalibrated',
                contributing_models=[p.model_type for p in predictions],
                fusion_method=FusionMethod.VOTING.value,
                individual_predictions=predictions,
                timestamp=datetime.now(),
                metadata={
                    'coverage': len(predictions) / max(1, len(predictions) + len(excluded)),
                    'excluded_models': [p.model_type for p in excluded],
                    'excluded_reasons': _exclusion_reasons(excluded, _dup_reasons),
                    'vote_counts': weighted_votes,
                    'total_weight': total_weight,
                    'winning_votes': winning_votes
                }
            )
            
        except Exception as e:
            logger.error(f"投票融合失败: {e}")
            return self._get_fallback_result(predictions)
    
    def _get_fallback_result(self, predictions: List[ModelPrediction]) -> EnsemblePredictionResult:
        """获取融合失败时的默认结果"""
        if not predictions:
            return EnsemblePredictionResult(
                final_prediction=0.0,
                score=0.0,
                contributing_models=[],
                fusion_method=FusionMethod.VOTING.value,
                individual_predictions=[],
                timestamp=datetime.now()
            )
        
        predictions, excluded = _valid_predictions(predictions)
        predictions, _dup_ex, _dup_reasons = _dedupe_predictions(predictions)
        excluded = excluded + _dup_ex
        if not predictions:
            return _no_signal_result(FusionMethod.VOTING.value + "_fallback", predictions, excluded)
        # 使用多数预测值
        predictions_by_value = {}
        for pred in predictions:
            predictions_by_value[pred.prediction_value] = \
                predictions_by_value.get(pred.prediction_value, 0) + 1
        
        final_prediction = max(predictions_by_value.items(), key=lambda x: x[1])[0]
        confidence = predictions_by_value[final_prediction] / len(predictions)
        
        return EnsemblePredictionResult(
            final_prediction=final_prediction,
            score=confidence,
            contributing_models=[p.model_type for p in predictions],
            fusion_method=FusionMethod.VOTING.value + "_fallback",
            individual_predictions=predictions,
            timestamp=datetime.now(),
            metadata={'fallback': True, 'degraded': True,
                      'excluded_models': [p.model_type for p in excluded],
                      'excluded_reasons': _exclusion_reasons(excluded, _dup_reasons)}
        )


class DynamicWeightCalculator:
    """动态权重计算器"""
    
    def __init__(self, config: FusionConfig):
        self.config = config
        self.historical_performance = {}  # 仅实测历史性能(model->(value,samples)),先验不入此缓存
        self.last_weight_source = 'score_only'
    
    def calculate_weights(self, predictions: List[ModelPrediction]) -> Dict[str, float]:
        """基于历史性能动态计算权重"""
        try:
            weights = {}
            
            sources = set()
            for pred in predictions:
                measured = self._get_model_performance(pred.model_type)
                score = pred.score if not isinstance(pred.score, bool) and isinstance(pred.score, (int, float)) and math.isfinite(pred.score) else 0.0
                if measured is not None:
                    weight = measured * max(0.0, score); sources.add('measured_performance_x_score')
                else:
                    weight = max(0.0, score); sources.add('score_only_no_measured_history')
                weights[pred.model_type] = weight
            self.last_weight_source = '+'.join(sorted(sources)) if sources else 'score_only'
            
            # 归一化权重
            total_weight = sum(weights.values())
            if total_weight > 0:
                weights = {k: v / total_weight for k, v in weights.items()}
            else:
                weights = {pred.model_type: 0.0 for pred in predictions}  # 全零分不等权冒充
            return weights
        except Exception as e:
            logger.warning(f"动态权重计算失败: {e}")
            return {pred.model_type: 0.0 for pred in predictions}
    
    def record_measured_performance(self, model_type: str, value: float, samples: int):
        """仅实测历史性能可入缓存;先验表不再冒充历史。"""
        if isinstance(samples,int) and not isinstance(samples,bool) and samples > 0 and isinstance(value, (int, float)) and not isinstance(value,bool) and math.isfinite(value) and 0 <= float(value) <= 1:
            self.historical_performance[model_type] = (max(0.0, min(1.0, float(value))), int(samples))

    def _get_model_performance(self, model_type: str):
        entry = self.historical_performance.get(model_type)
        if isinstance(entry, tuple) and len(entry) == 2 and entry[1] > 0:
            return entry[0]
        return None  # 无实测历史:不用先验表冒充


class PredictionFusionEngine:
    """预测结果融合引擎"""
    
    def __init__(self, config: FusionConfig = None):
        self.config = config or FusionConfig()
        self.fusion_strategies = {
            FusionMethod.WEIGHTED_AVERAGE: WeightedAverageFusion(self.config),
            FusionMethod.VOTING: VotingFusion(self.config)
        }
        self.fusion_history = []  # 缓存融合历史
    
    def fuse_predictions(self, 
                        predictions: List[ModelPrediction],
                        method: FusionMethod = FusionMethod.WEIGHTED_AVERAGE) -> EnsemblePredictionResult:
        """融合预测结果"""
        try:
            if not predictions:
                logger.warning("没有预测结果可融合")
                return EnsemblePredictionResult(
                    final_prediction=0.0,
                    score=0.0,
                    contributing_models=[],
                    fusion_method=method.value,
                    individual_predictions=[],
                    timestamp=datetime.now(),
                    metadata={'no_signal': True, 'degraded': True, 'error': 'no_predictions'}
                )
            
            if len(predictions) == 1:
                _valid, _excluded = _valid_predictions(predictions)
                if not _valid:
                    return _no_signal_result(method.value + "_single", predictions, _excluded)
                pred = _valid[0]
                return EnsemblePredictionResult(
                    final_prediction=pred.prediction_value,
                    score=max(0.0, min(1.0, float(pred.score))),
                    contributing_models=[pred.model_type],
                    fusion_method=method.value + "_single",
                    individual_predictions=predictions,
                    timestamp=datetime.now()
                )
            
            # 选择融合策略
            if method in self.fusion_strategies:
                strategy = self.fusion_strategies[method]
                result = strategy.fuse_predictions(predictions)
            else:
                raise ValueError(f"不支持的融合方法: {method},拒绝静默降级加权平均")
            
            # 历史存副本:调用方改返回值/预测对象不毒化历史(iter221B)
            self.fusion_history.append(__import__('copy').deepcopy(result))
            
            # 限制历史记录大小
            while len(self.fusion_history) > self.config.max_history_size:
                self.fusion_history.pop(0)
            
            logger.info(f"预测融合完成: 方法={method.value}, "
                       f"模型数量={len(predictions)}, "
                       f"最终预测={result.final_prediction:.4f}, "
                       f"未校准评分={result.score:.3f}")
            
            return result
            
        except Exception as e:
            logger.error(f"预测融合失败: {e}")
            return EnsemblePredictionResult(
                final_prediction=0.0,
                score=0.0,
                contributing_models=[],
                fusion_method=method.value + "_error",
                individual_predictions=predictions,
                timestamp=datetime.now(),
                metadata={'error': str(e)}
            )
    
    def add_fusion_strategy(self, method: FusionMethod, strategy):
        """添加新的融合策略"""
        self.fusion_strategies[method] = strategy
        logger.info(f"添加融合策略: {method.value}")
    
    def get_fusion_history(self, limit: int = 10) -> List[EnsemblePredictionResult]:
        """获取融合历史记录"""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            return []
        return __import__('copy').deepcopy(self.fusion_history[-limit:] if isinstance(limit,int) and not isinstance(limit,bool) and limit>0 else []) if self.fusion_history else []
    
    def get_fusion_statistics(self) -> Dict[str, Any]:
        """获取融合统计信息"""
        if not self.fusion_history:
            return {'total_fusions': 0}
        
        confidences = [result.score for result in self.fusion_history]
        method_counts = {}
        
        for result in self.fusion_history:
            method = result.fusion_method
            method_counts[method] = method_counts.get(method, 0) + 1
        
        return {
            'total_fusions': len(self.fusion_history),
            'average_score': np.mean(confidences),
            'confidence_calibrated': False,
            'score_std': np.std(confidences),
            'method_distribution': method_counts,
            'latest_fusion': self.fusion_history[-1].timestamp.isoformat() if self.fusion_history else None
        }