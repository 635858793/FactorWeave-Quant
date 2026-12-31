import numpy as np, pandas as pd, pytest

def test_alert_fingerprint_level_and_config():
    from core.services.alert_deduplication_service import AlertMessage, AlertLevel, AlertDeduplicationService, DeduplicationConfig
    a=AlertMessage('1',AlertLevel.INFO,'c','m','s',metadata={'symbol':'600519'})
    b=AlertMessage('2',AlertLevel.CRITICAL,'c','m','s',metadata={'symbol':'600519'})
    c=AlertMessage('3',AlertLevel.INFO,'c','m','s',metadata={'symbol':'000001'})
    assert a.get_fingerprint()!=b.get_fingerprint()
    assert a.get_fingerprint()!=c.get_fingerprint()
    with pytest.raises(ValueError): AlertDeduplicationService(DeduplicationConfig(max_duplicates=0))
    with pytest.raises(ValueError): AlertDeduplicationService(DeduplicationConfig(time_window_minutes=0))

def test_selector_config_weights_and_atomic_update():
    from core.ai.intelligent_selection.config.selector_config import IntelligentSelectorConfig
    cfg=IntelligentSelectorConfig()
    # nested defaults constructed, weights align with calculators
    w=cfg.performance_evaluation.metric_weights
    assert 'mape' in w and 'sharpe_ratio' in w and 'mse' not in w
    with pytest.raises(ValueError): cfg.update(nonexistent_key=1)
    cfg.update(enable_cache='maybe'); assert cfg.enable_cache is False  # 歧义fail-closed

def test_evaluator_no_sample_none():
    from core.ai.intelligent_selection.performance_evaluator import PrecisionCalculator, MAPECalculator, SharpeRatioCalculator
    assert PrecisionCalculator().calculate([],[]) is None
    assert MAPECalculator().calculate([],[]) is None
    assert SharpeRatioCalculator().calculate([],[]) is None

def test_config_impact_nan_risk_highest():
    from core.ai.config_impact_analyzer import ConfigImpactAnalyzer
    a=ConfigImpactAnalyzer.__new__(ConfigImpactAnalyzer)
    assert a._calculate_overall_risk_score([])==1.0

def test_base_service_config_rollback():
    from core.services.base_service import ConfigurableService
    class S(ConfigurableService):
        def _on_config_updated(self): raise RuntimeError('boom')
    s=S.__new__(S); s._config={'a':1}; s._name='t'
    with pytest.raises(RuntimeError): s.update_config({'a':2})
    assert s._config=={'a':1}

def test_eastmoney_empty_marked():
    from plugins.data_sources.stock.eastmoney_plugin import _empty_marked
    d=_empty_marked('x'); assert d.empty and d.attrs.get('degraded') is True

def test_panel_duplicate_codes_rejected():
    from backtest.panel_engine import run_panel_backtest
    close=np.full((3,2),10.0); sig=np.zeros((3,2))
    with pytest.raises(ValueError):
        run_panel_backtest(['600519','600519'],close,close,sig)

def test_strategy_database_deserialize_false():
    from core.strategy.strategy_database import StrategyDatabaseManager
    db=StrategyDatabaseManager.__new__(StrategyDatabaseManager)
    # find deserialize helper name dynamically via behavior if exists
    fn=getattr(db,'_deserialize_value',None) or getattr(db,'_deserialize_parameter',None)
    if fn is None: pytest.skip('helper renamed')
    try:
        assert fn('false','bool') is False
    except TypeError:
        assert fn('false') is False
