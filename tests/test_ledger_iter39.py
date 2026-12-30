"""迭代39:auto_training面板日期切分purge/组合空仓语义。"""
from datetime import datetime, timedelta
from types import SimpleNamespace


def _sample(day_offset, label_end_offset=None):
    base = datetime(2025, 1, 1)
    return SimpleNamespace(
        timestamp=base + timedelta(days=day_offset),
        label_end_timestamp=(base + timedelta(days=label_end_offset)
                             if label_end_offset is not None else None))


def test_temporal_split_purges_label_overlap():
    from core.services.auto_training_pipeline import AutoTrainingPipeline
    samples = [_sample(d, d + 20) for d in range(0, 100, 5)]
    ds = SimpleNamespace(samples=samples)
    train_idx, test_idx, basis = AutoTrainingPipeline._temporal_split_indices(ds)
    assert basis == 'temporal_oos'
    test_start = min(samples[i].timestamp for i in test_idx)
    assert all(samples[i].label_end_timestamp < test_start for i in train_idx)
    assert train_idx and test_idx


def test_temporal_split_insufficient_dates_not_temporal():
    from core.services.auto_training_pipeline import AutoTrainingPipeline
    ds = SimpleNamespace(samples=[_sample(0, 20)] * 10)
    _, _, basis = AutoTrainingPipeline._temporal_split_indices(ds)
    assert basis != 'temporal_oos'


def test_temporal_cv_splits_purged():
    from core.services.auto_training_pipeline import AutoTrainingPipeline
    samples = [_sample(d, d + 20) for d in range(0, 200, 5)]
    splits = AutoTrainingPipeline._temporal_cv_splits(SimpleNamespace(samples=samples))
    assert splits
    for train_idx, test_idx in splits:
        test_start = min(samples[i].timestamp for i in test_idx)
        assert all(samples[i].label_end_timestamp < test_start for i in train_idx)


def _monitor():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    return EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)


def test_portfolio_missing_positions_unknown():
    r = _monitor().assess_portfolio_risk({'portfolio_value': 100000})
    assert r['risk_score'] is None and r['risk_level'] == 'UNKNOWN'
    assert r['assessed'] is False


def test_portfolio_empty_unknown_value_unknown():
    r = _monitor().assess_portfolio_risk({'positions': []})
    assert r['risk_score'] is None and r['assessed'] is False


def test_portfolio_true_empty_cash_zero_no_add_advice():
    r = _monitor().assess_portfolio_risk(
        {'positions': [], 'portfolio_value': 100000})
    assert r['risk_score'] == 0.0 and r['empty_portfolio'] is True
    assert not any('增加' in x for x in r['recommendations'])


def test_purge_missing_label_end_downgrades_basis():
    from core.services.auto_training_pipeline import AutoTrainingPipeline
    samples = [_sample(d) for d in range(0, 100, 5)]
    _, _, basis = AutoTrainingPipeline._temporal_split_indices(
        SimpleNamespace(samples=samples))
    assert basis == 'temporal_unpurged_label_end_missing'


def test_performance_default_not_assessed_and_metrics_construct():
    from core.ai.intelligent_selection.performance_evaluator import ModelMetrics
    m = ModelMetrics(accuracy=.5, precision=.5, recall=.5, f1_score=.5,
                     mape=.1, sharpe_ratio=0.0)
    assert m.timestamp.year >= 2025 and m.accuracy == .5
    from core.ai.intelligent_selection.performance_evaluator import ModelPerformanceEvaluator
    ev = ModelPerformanceEvaluator.__new__(ModelPerformanceEvaluator)
    d = ev._get_default_performance('x')
    assert d.assessed is False and d.sample_size == 0


def test_risk_evaluation_empty_unknown():
    from evaluation.risk_evaluation import RiskEvaluator
    ev = RiskEvaluator.__new__(RiskEvaluator)
    assert ev._calculate_overall_risk_level({}) == 'UNKNOWN'
