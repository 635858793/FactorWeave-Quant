"""iter69: NaN方向编造/风险落LOW/查询假空/未评估零影响回归。"""
import math
import numpy as np
import pandas as pd
import pytest


def _ai_svc():
    from core.services.ai_prediction_service import AIPredictionService
    svc = AIPredictionService.__new__(AIPredictionService)
    svc._models = {}; svc._gpu_enabled = False
    svc.get_device_for_prediction = lambda: 'cpu'
    return svc


def test_ai_nan_kdata_not_sideways():
    svc = _ai_svc()
    k = pd.DataFrame({'close': [np.nan] * 30, 'volume': [100.0] * 30})
    with pytest.raises(ValueError):
        svc._predict_with_deep_learning(k)
    with pytest.raises(ValueError):
        svc._predict_with_statistical_method(k)
    with pytest.raises(ValueError):
        svc._pattern_feature_dict(pd.DataFrame({'close': [], 'volume': []}))
    bad_vol = pd.DataFrame({'close': [10.0] * 30, 'volume': [np.nan] * 30})
    with pytest.raises(ValueError):
        svc._pattern_feature_dict(bad_vol)


def test_ai_pattern_nan_confidence_unknown():
    svc = _ai_svc()
    k = pd.DataFrame({'close': list(range(10, 40)), 'volume': [100.0] * 30})
    pa = {'total_patterns': 2, 'bullish_signals': 2, 'bearish_signals': 0,
          'avg_confidence': float('nan')}
    for fn in (svc._predict_with_patterns_deep_learning,
               svc._predict_with_patterns_statistical,
               svc._predict_with_patterns_rule_based):
        r = fn(k, [{'confidence': float('nan')}], pa)
        assert r['direction'] is None and r['score'] is None
    r = svc._fallback_pattern_analysis([{}], [{}], [], pa)
    assert r['direction'] is None
    assert svc._extract_pattern_features_from_patterns(
        [{'confidence': float('nan')}]) == {}


def test_risk_nan_not_low():
    from types import SimpleNamespace
    from core.data_quality_risk_manager import DataQualityRiskManager, RiskLevel
    m = DataQualityRiskManager.__new__(DataQualityRiskManager)
    q = SimpleNamespace(quality_level=SimpleNamespace(name='GOOD'))
    assert m._determine_risk_level(float('nan'), q) == RiskLevel.CRITICAL
    assert m._determine_risk_level(None, q) == RiskLevel.CRITICAL
    from core.services.ai_selection_risk_control_service import (
        AISelectionRiskControlService, AIStockRiskMetrics)
    s = AISelectionRiskControlService.__new__(AISelectionRiskControlService)
    assert s._determine_risk_level(float('nan')) == 'CRITICAL'
    metrics = AIStockRiskMetrics(market_risk_score=0.1,
                                 liquidity_risk_score=float('nan'))
    assert s._calculate_overall_risk_score(metrics) == 1.0


def test_asset_db_query_error_marked():
    from core.asset_database_manager import AssetSeparatedDatabaseManager
    mgr = AssetSeparatedDatabaseManager.__new__(AssetSeparatedDatabaseManager)
    mgr.last_query_error = None
    def boom(*a, **k):
        raise RuntimeError('db down')
    mgr._get_database_path = boom
    assert mgr.get_latest_date('000001', 'stock_a') is None
    assert 'db down' in mgr.last_query_error
    mgr.last_query_error = None
    assert mgr.get_asset_metadata('000001', 'stock_a') is None
    assert 'db down' in mgr.last_query_error
    mgr.last_query_error = None
    assert mgr.get_asset_metadata_batch(['000001'], 'stock_a') == {}
    assert 'db down' in mgr.last_query_error
    mgr.config = type('C', (), {'pool_size': 1})()
    mgr.last_query_error = None
    df = mgr.load_kline_data('000001', 'stock_a')
    assert df.empty and 'db down' in df.attrs.get('error', '')
    assert 'db down' in mgr.last_query_error


def test_unassessed_impact_and_atr_none():
    from collections import deque
    from core.services.dynamic_risk_adjustment_service import (
        DynamicRiskAdjustmentEngine)
    s = DynamicRiskAdjustmentEngine.__new__(DynamicRiskAdjustmentEngine)
    s.performance_history = deque()
    assert s._calculate_performance_impact(None) is None
    from core.money_manager import EnhancedMoneyManager as MoneyManager
    mm = MoneyManager.__new__(MoneyManager)
    mm.get_param = lambda k, d=None: 14
    bad = pd.DataFrame({'high': [np.nan] * 20, 'low': [np.nan] * 20,
                        'close': [np.nan] * 20})
    assert mm._calculate_atr(bad) is None


def test_masking_fail_closed():
    from core.services.data_masking_service import DataMaskingService
    s = DataMaskingService.__new__(DataMaskingService)
    s._masking_rules = {'phone': s._mask_phone}
    s._custom_rules = {}; s._metrics = {'error_count': 0}
    s._ensure_initialized = lambda: None
    s.increment_operation_count = lambda: None
    class BadBus:
        def publish(self, *a, **k): raise RuntimeError('bus down')
    s._event_bus = BadBus()
    r = s.mask_data({'phone': '13812345678', 'mobile': '13900001111'},
                    ['phone', 'mobile'])
    assert '13812345678' not in str(r) and '13900001111' not in str(r)
    assert s.mask_value('13812345678', 'unknown_rule') == '***'
    assert s._mask_phone('12345') == '***'
    assert s._mask_email('not-an-email') == '***'


def test_container_terminal_no_revive():
    from core.containers.service_container import ServiceContainer
    class Svc:
        disposed = 0
        def dispose(self): Svc.disposed += 1
    c = ServiceContainer()
    c.register(Svc, Svc)
    a = c.resolve(Svc)
    c.clear()
    assert c.get_service_names() == []
    with pytest.raises(Exception):
        c.resolve(Svc)
    c2 = ServiceContainer()
    c2.register(Svc, Svc, name='svc')
    b = c2.resolve(Svc)
    assert c2.remove('svc') is True
    assert Svc.disposed >= 2
    c2.register(Svc, Svc, name='svc')
    assert c2.resolve(Svc) is not b


def test_explainer_no_fabricated_values():
    from core.services.model_explainer import ModelExplainer
    class M:
        coef_ = np.array([-0.5, 0.0, 0.25])
    ex = ModelExplainer.__new__(ModelExplainer)
    ex._model = M(); ex._feature_names = ['a', 'b', 'c']
    X = pd.DataFrame({'a': [9.0], 'b': [8.0], 'c': [7.0]})
    r = ex.explain_with_feature_importance(X)
    assert r.prediction is None and r.base_value is None
    by = {f.feature_name: f for f in r.feature_explanations}
    assert by['a'].feature_value == 9.0 and by['a'].direction == 'negative'
    assert by['a'].contribution == -0.5
    assert by['b'].direction == 'none'


def test_metrics_zero_sample_and_market_cap_nan():
    from core.metrics.app_metrics_service import OperationMetrics
    m = OperationMetrics(name='x')
    assert m.success_rate is None and m.avg_duration is None
    from core.services.market_cap_calculator import StockMarketCapCalculator
    calc = StockMarketCapCalculator()
    assert calc.calculate(float('nan'), {'total_shares': 100}).market_cap is None
    r = calc.calculate(10.0, {'circulating_shares': 100})
    assert r.market_cap is None
    assert r.alternative_metric == 'circulating_market_cap'
    assert r.alternative_value == 1000.0


def test_optimizer_failure_not_best_and_drift_unknown():
    from optimization.algorithm_optimizer import AlgorithmOptimizer
    opt = AlgorithmOptimizer.__new__(AlgorithmOptimizer)
    def boom(*a, **k): raise RuntimeError('eval fail')
    opt._create_temp_config = boom
    assert opt._evaluate_params(None, {}, [], 'sharpe_ratio') == float('-inf')
    from core.ai.continuous_learning_manager import DataDriftDetector
    d = DataDriftDetector.__new__(DataDriftDetector)
    assert d._chi_square_test(None, None) is None


def test_fusion_unknown_risk_not_medium():
    from core.agents.fusion_engine import SignalFusionEngine as FusionEngine
    fe = FusionEngine.__new__(FusionEngine)
    fe._score_of = lambda x: None
    fe._source_of = lambda x, d: d
    sigs = fe._extract_agent_signals(
        {'risk': {'risk_score': 0.95}})
    assert sigs and sigs[0].metadata['risk_level'] == 'UNKNOWN'
    assert sigs[0].signal_value == -0.8
