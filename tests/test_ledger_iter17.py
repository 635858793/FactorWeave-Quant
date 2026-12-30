"""台账迭代17回归: 选模融合未校准评分不冒充置信度。"""
from datetime import datetime


def _pred(model, value, score):
    from core.ai.intelligent_selection.fusion_engine import ModelPrediction
    return ModelPrediction(model_type=model, prediction_value=value,
                           score=score, timestamp=datetime.now())


def test_voting_share_is_not_confidence():
    from core.ai.intelligent_selection.fusion_engine import (
        FusionMethod, PredictionFusionEngine)
    eng = PredictionFusionEngine()
    r = eng.fuse_predictions([_pred('a', 1.0, 0.9), _pred('b', 1.0, 0.1),
                              _pred('c', 0.0, 0.5)], FusionMethod.VOTING)
    assert r.confidence is None
    assert r.confidence_calibrated is False
    assert r.vote_share is not None and 0 < r.vote_share <= 1
    assert r.score == r.vote_share


def test_weighted_average_score_uncalibrated():
    from core.ai.intelligent_selection.fusion_engine import (
        FusionMethod, PredictionFusionEngine)
    eng = PredictionFusionEngine()
    r = eng.fuse_predictions([_pred('a', 10.0, 0.8), _pred('b', 20.0, 0.4)],
                             FusionMethod.WEIGHTED_AVERAGE)
    assert r.confidence is None and r.confidence_calibrated is False
    assert 0 <= r.score <= 1
    stats = eng.get_fusion_statistics()
    assert 'average_score' in stats and 'average_confidence' not in stats


def test_zero_score_voting_no_fabricated_half():
    from core.ai.intelligent_selection.fusion_engine import (
        FusionMethod, PredictionFusionEngine)
    eng = PredictionFusionEngine()
    r = eng.fuse_predictions([_pred('a', 1.0, 0.0), _pred('b', 0.0, 0.0)],
                             FusionMethod.VOTING)
    # 等权回退后份额 0.5 是真实投票份额, 但仍标注未校准
    assert r.confidence is None and r.vote_share == 0.5


def test_model_selection_stability_not_confidence():
    from core.ai.intelligent_selection.selection_strategy import ModelSelection
    s = ModelSelection(model_type='a', stability_score=0.7, weight=1.0,
                       selection_reason='x')
    d = s.to_dict()
    assert d['confidence'] is None
    assert d['stability_score'] == 0.7
    assert d['confidence_calibrated'] is False


def test_reliability_insufficient_samples_zero():
    from core.ai.intelligent_selection.performance_evaluator import (
        ModelPerformanceEvaluator)
    ev = ModelPerformanceEvaluator.__new__(ModelPerformanceEvaluator)
    assert ev._assess_reliability([{'value': 1}], [{'value': 1}]) == 0.0
    assert ev._calculate_stability([{'value': 1}], [{'value': 1}]) == 0.0


def test_risk_score_not_stuck_at_50():
    """风险指标 confidence 恒0 时等权计算, 不再恒回退50。"""
    from core.agents.risk_agent import RiskAssessmentAgent, RiskLevel, RiskMetric
    agent = RiskAssessmentAgent.__new__(RiskAssessmentAgent)
    metrics = [RiskMetric(name='a', value=1.0, risk_level=RiskLevel.VERY_HIGH, description='', threshold=1.0, current_vs_threshold=1.0),
               RiskMetric(name='b', value=1.0, risk_level=RiskLevel.VERY_HIGH, description='', threshold=1.0, current_vs_threshold=1.0)]
    assert all(m.confidence == 0.0 for m in metrics)
    assert agent._calculate_risk_score(metrics) == 90.0
