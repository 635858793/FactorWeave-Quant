"""迭代36: 选型质量先验/类型错位、数据源先验衰减、截面指标部署门。"""
from types import SimpleNamespace


def _selector():
    from core.ai.intelligent_selection.intelligent_selector import IntelligentModelSelector
    return IntelligentModelSelector.__new__(IntelligentModelSelector)


def test_quality_no_prior_base_and_dict_input():
    sel = _selector()
    # 无数据 0, 不给0.8
    assert sel._assess_data_quality({}) == 0.0
    assert sel._assess_data_quality(SimpleNamespace(kline_data=None, market_data=None)) == 0.0
    # dict(processed_data)此前恒异常返0, 现按完整度
    full = {'kline_data': {f: 1 for f in ['open', 'high', 'low', 'close', 'volume']}}
    assert sel._assess_data_quality(full) == 1.0
    half = {'kline_data': {'open': 1, 'close': 1}}
    assert abs(sel._assess_data_quality(half) - 0.4) < 1e-9
    # 仅有数据存在不再恒0.8
    assert sel._assess_data_quality({'market_data': {'a': 1}}) == 0.2


def test_criteria_data_quality_type():
    from core.ai.intelligent_selection.selection_strategy import SelectionCriteria
    c = SelectionCriteria('x', {}, 0.0, 1000, 0.7, ['m'])
    assert c.data_quality == 0.0 and c.ensemble_size == 3


def test_prior_decays_with_samples():
    # 行为化:高先验源实测全失败后,应输给低先验但实测全成功源
    from core.ui_integration.smart_data_integration import (
        SmartDataIntegration, DataSourceInfo, DataSourcePriority)
    obj = SmartDataIntegration.__new__(SmartDataIntegration)
    hi = DataSourceInfo('hi', DataSourcePriority.PRIMARY, reliability_score=0.99,
                        quality_score=0.99, success_rate=0.99, latency_ms=100,
                        supported_data_types=['kline'], total_requests=1000,
                        failure_count=1000, avg_response_time=100)
    lo = DataSourceInfo('lo', DataSourcePriority.PRIMARY, reliability_score=0.5,
                        quality_score=0.5, success_rate=0.5, latency_ms=100,
                        supported_data_types=['kline'], total_requests=1000,
                        failure_count=0, avg_response_time=100)
    obj.data_sources = {'hi': hi, 'lo': lo}
    assert obj._select_optimal_data_source('600519', 'kline').name == 'lo'


def test_cross_sectional_metrics_cannot_deploy():
    from core.services.auto_training_pipeline import AutoTrainingPipeline, AutoTrainingConfig
    pipe = AutoTrainingPipeline.__new__(AutoTrainingPipeline)
    cfg = AutoTrainingConfig()
    ev = {'test_accuracy': 0.99, 'test_f1': 0.99,
          'majority_baseline_accuracy': 0.5, 'test_balanced_accuracy': 0.99,
          'test_basis': 'cross_sectional_code_order_not_temporal'}
    assert pipe._should_deploy_model(ev, cfg) is False
    cfg.allow_cross_sectional_deploy = True
    assert pipe._should_deploy_model(ev, cfg) is True
    cfg2 = AutoTrainingConfig()
    ev2 = {'test_accuracy': 0.99, 'test_f1': 0.99, 'test_basis': 'temporal_oos',
           'majority_baseline_accuracy': 0.5, 'test_balanced_accuracy': 0.99}
    assert pipe._should_deploy_model(ev2, cfg2) is True


def test_fallback_priority_not_string_order():
    from core.ui_integration.smart_data_integration import (
        SmartDataIntegration, DataSourceInfo, DataSourcePriority)
    obj = SmartDataIntegration.__new__(SmartDataIntegration)
    obj.data_sources = {
        'a': DataSourceInfo('a', DataSourcePriority.SECONDARY, supported_data_types=['kline']),
        'b': DataSourceInfo('b', DataSourcePriority.PRIMARY, supported_data_types=['kline']),
    }
    assert obj._get_fallback_source('600519', 'kline', None).name == 'b'


def test_screener_unknown_strategy_raises():
    import pytest
    from unittest.mock import MagicMock
    from core.stock_screener import StockScreener
    scr = StockScreener.__new__(StockScreener)
    scr.data_manager = MagicMock()
    scr.data_manager.get_stock_list.return_value = ['600519']
    with pytest.raises(ValueError):
        scr.screen_stocks('不存在的策略', None, {}, {}, {})


def test_majority_classifier_cannot_deploy():
    from core.services.auto_training_pipeline import AutoTrainingPipeline, AutoTrainingConfig
    pipe = AutoTrainingPipeline.__new__(AutoTrainingPipeline)
    cfg = AutoTrainingConfig(); cfg.allow_cross_sectional_deploy = True
    ev = {'test_accuracy': 0.90, 'test_f1': 0.85, 'test_basis': 'temporal_oos',
          'majority_baseline_accuracy': 0.90, 'test_balanced_accuracy': 0.5}
    assert pipe._should_deploy_model(ev, cfg) is False
    ev2 = dict(ev, test_accuracy=0.95, test_balanced_accuracy=0.8)
    assert pipe._should_deploy_model(ev2, cfg) is True
