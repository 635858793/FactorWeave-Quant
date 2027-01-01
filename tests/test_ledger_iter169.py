# iter169 行为级回归
import numpy as np
import pytest

def test_stop_loss_gate_anchored_entry():
    from core.risk_control import RiskControlStrategy
    rc = RiskControlStrategy()
    level = max(10 * 0.98, 10 * 0.95)
    assert rc.set_stop_loss_level('000001', 100, 10.0, level, account_id='acc1')
    trig, _ = rc.check_stop_loss_trigger('000001', 100, 10.0, 9.4, account_id='acc1')
    assert trig is True
    trig2, _ = rc.check_take_profit_trigger('000001', 100, 10.0, 11.0, account_id='acc1')
    assert trig2 is True

def test_receipt_delivered_strict():
    from core.bool_parsing import receipt_delivered
    assert receipt_delivered({}) is False
    assert receipt_delivered({'published': True, 'handlers': 0, 'async_pending': 'false', 'errors': 0}) is False
    assert receipt_delivered({'published': True, 'handlers': 0.5, 'errors': 0}) is False
    assert receipt_delivered({'published': True, 'handlers': '1', 'errors': 0}) is False
    assert receipt_delivered({'published': True, 'handlers': 1, 'handled': 1, 'errors': 0}) is True
    assert receipt_delivered({'published': True, 'handlers': 2, 'handled': 2, 'errors': []}) is True

def test_evaluator_labels_and_proba():
    from core.ai.intelligent_selection.enhanced_model_evaluator import EnhancedModelEvaluator
    from types import SimpleNamespace
    ev = EnhancedModelEvaluator(base_evaluator=SimpleNamespace(config={}))
    m = ev._evaluate_classification(np.array([-1, 1, -1, 1]), np.array([-1, 1, 1, 1]),
                                    np.array([[0.9, 0.1], [0.2, 0.8], [0.4, 0.6], [0.1, 0.9]]))
    assert m.classification_metrics['true_negative'] == 1
    assert 'roc_auc' in m.classification_metrics
    assert m.degraded is None
    bad = ev._evaluate_classification(np.array([0, 2]), np.array([0, 2]))
    assert bad.degraded and bad.classification_metrics == {}

def test_explainer_multiclass_and_nan():
    from core.services.model_explainer import ModelExplainer
    import pandas as pd
    class M:
        coef_ = np.array([[10.0, 0.0], [0.0, 1.0], [5.0, 5.0]])
    r = ModelExplainer(M(), ['f1', 'f2']).explain_with_feature_importance(pd.DataFrame({'f1': [1.0], 'f2': [2.0]}))
    assert len(r.feature_explanations) == 2
    assert r.metadata['importance_values'] == pytest.approx([5.0, 2.0])
    class M2:
        feature_importances_ = np.array([np.nan, 0.5, 0.1])
    r2 = ModelExplainer(M2(), ['a', 'b']).explain_with_feature_importance(pd.DataFrame({'a': [1.0], 'b': [2.0]}))
    assert r2.top_features == [] and r2.metadata.get('status') == 'degraded'

def test_retry_helper_guards():
    from plugins.data_sources.utils.retry_helper import retry_on_connection_error, GlobalRateLimiter, with_timeout
    with pytest.raises(ValueError):
        retry_on_connection_error(max_retries=0)
    with pytest.raises(ValueError):
        GlobalRateLimiter(min_interval=float('nan'))
    @with_timeout(0.2)
    def slow():
        import time; time.sleep(1.0); return 'done'
    with pytest.raises(TimeoutError):
        slow()

def test_talib_validate_no_metadata():
    from plugins.indicators.talib_indicators_plugin import TALibIndicatorsPlugin
    p = TALibIndicatorsPlugin()
    assert p.update_network_config(None) is False
    ok, _ = p.validate_parameters('DEMA', {'timeperiod': True, 'bogus': 1})
    assert ok is False
    ok2, _ = p.validate_parameters('DEMA', {'timeperiod': 30})
    assert ok2 is True
