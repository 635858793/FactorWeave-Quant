# 迭代91回归: NaN钳制满分/活引用毒化/字符串false启用/假成功
import math

import numpy as np
import pandas as pd
import pytest


def test_tenant_snapshot_mutation_no_quota_inflation():
    from core.api_tenancy import TenantStore
    st = TenantStore()
    t, raw = st.create('alice91', 'free')
    t.plan = 'pro'; t.is_admin = True
    a = st.authenticate(raw)
    assert a.plan == 'free' and a.is_admin is False
    a.plan = 'pro'
    ok, _ = st.meter(a, units=1001)
    assert ok is False  # free配额1000,篡改快照plan不扩容
    ok, info = st.meter(a, units=5)
    assert ok and info['used'] == 5
    st.refund(a, units=5)
    ok, info = st.meter(st.authenticate(raw), units=1000)
    assert ok and info['used'] == 1000


def test_model_training_allow_short_false_string():
    from core.services.model_training_service import ModelTrainingService
    fn = ModelTrainingService._long_only_signals
    preds = np.array([1.0, -1.0, 0.5])
    assert list(fn(preds, {'allow_short': 'false'})) == [1.0, 0.0, 1.0]
    assert list(fn(preds, {'allow_short': True})) == [1.0, -1.0, 1.0]
    assert list(fn(preds, {})) == [1.0, 0.0, 1.0]


def test_explainability_nan_not_full_score():
    from core.services.ai_explainability_service import AIExplainabilityService
    svc = AIExplainabilityService.__new__(AIExplainabilityService)
    assert svc._normalize_factor_value('ROE', float('nan')) == 0.0
    assert svc._normalize_factor_value('ROE', float('inf')) == 0.0
    assert svc._normalize_factor_value('ROE', 0.25) == pytest.approx(0.5)


def test_selector_nan_weight_keeps_default():
    from core.ai.intelligent_selection.intelligent_selector import IntelligentModelSelector
    sel = IntelligentModelSelector.__new__(IntelligentModelSelector)
    w = sel._apply_user_preferences(
        {'weights': {'a': float('nan'), 'b': 0.5}}, {'a': 0.5, 'b': 0.5})
    assert all(math.isfinite(v) for v in w.values())
    assert w['a'] > 0  # NaN不clamp成满权重1.0胜出


def test_recommendation_cold_start_nan_and_metrics_coverage():
    from core.services.recommendation_model_trainer import (
        NMFModelWrapper, RecommendationModelTrainer)
    mat = pd.DataFrame([[1.0, 0.0], [0.0, 1.0]],
                       index=['u1', 'u2'], columns=['i1', 'i2'])
    class FakeNMF:
        components_ = np.array([[float('nan'), 0.5]])
        def transform(self, X):
            return np.array([[1.0]])
    w = NMFModelWrapper(FakeNMF(), mat)
    pred = w.predict(pd.DataFrame([{'user_id': 'u1', 'item_id': 'i1'},
                                   {'user_id': 'ghost', 'item_id': 'i1'}]))
    assert math.isnan(pred[0]) and math.isnan(pred[1])  # 不满分不中性0.5
    tr = RecommendationModelTrainer.__new__(RecommendationModelTrainer)
    m = tr._calculate_metrics(np.array([1.0, 0.0]), np.array([1.0, np.nan]),
                              ['rmse', 'mae'])
    assert m['coverage'] == 0.5 and m['rmse'] == 0.0


def test_risk_beta_nan_extreme_not_low():
    from evaluation.risk_evaluation import RiskEvaluator, RiskLevel
    ev = RiskEvaluator.__new__(RiskEvaluator)
    beta = ev._calculate_beta(pd.Series([0.01, np.nan, -0.02]),
                              pd.Series([0.01, 0.02, -0.01]))
    assert math.isnan(beta)
    assert ev._determine_beta_risk_level(beta) == RiskLevel.EXTREME
    assert '未评估' in ev._get_beta_recommendation(RiskLevel.EXTREME, beta)


def test_ma_vwap_nan_params_rejected():
    from plugins.strategies.moving_average_strategy import MovingAverageStrategyPlugin
    ma = MovingAverageStrategyPlugin.__new__(MovingAverageStrategyPlugin)
    ok, _ = ma.validate_parameters({'stop_loss_pct': float('nan')})
    assert ok is False
    ok, _ = ma.validate_parameters({'stop_loss_pct': 0.05})
    assert ok is True
    from plugins.strategies.vwap_reversion_plugin import VWAPReversionPlugin
    vw = VWAPReversionPlugin.__new__(VWAPReversionPlugin)
    ok, _ = vw.validate_parameters({'deviation_threshold': float('nan')})
    assert ok is False


def test_vix_nan_rejected():
    from plugins.sentiment_data_sources.vix_sentiment_plugin import VIXSentimentPlugin
    p = VIXSentimentPlugin.__new__(VIXSentimentPlugin)
    with pytest.raises(ValueError):
        p._convert_vix_to_sentiment(float('nan'))


def test_sector_process_failure_minus_one():
    from core.services.sector_data_service import SectorDataService
    svc = SectorDataService.__new__(SectorDataService)
    svc._standardize_sector_data = lambda df, period, end_date=None: pd.DataFrame()
    assert svc._process_and_store_sector_data(
        pd.DataFrame({'a': [1]}), '今日', '2026-01-01', '2026-01-02') == -1
    def boom(df, period, end_date=None):
        raise RuntimeError('x')
    svc._standardize_sector_data = boom
    assert svc._process_and_store_sector_data(
        pd.DataFrame({'a': [1]}), '今日', '2026-01-01', '2026-01-02') == -1


def test_ai_selection_config_false_string_and_nan():
    from core.services.ai_selection_backtest_service import AISelectionBacktestConfig
    c = AISelectionBacktestConfig(enable_monte_carlo='false', enable_stress_test='false')
    assert c.enable_monte_carlo is False and c.enable_stress_test is False
    with pytest.raises(ValueError):
        AISelectionBacktestConfig(initial_capital=float('nan'))
    with pytest.raises(ValueError):
        AISelectionBacktestConfig(monte_carlo_simulations=0)


def test_jit_config_false_string_not_enabled(tmp_path):
    import yaml
    p = tmp_path / 'jit.yaml'
    p.write_text(yaml.safe_dump({'global': {'enabled': 'false', 'cache_enabled': 'false'},
                                 'auto_discovery': {'enabled': 'false'},
                                 'monitoring': {'enabled': 'false'},
                                 'cache_management': {'auto_cleanup': 'false'},
                                 'functions': [{'name': 'f', 'enabled': 'false'}]}))
    from backtest.jit_config_manager import JITConfigManager
    m = JITConfigManager(str(p))
    assert m.is_jit_enabled() is False and m.is_auto_discovery_enabled() is False
    assert m.is_monitoring_enabled() is False and m.get_enabled_functions() == []


def test_resource_manager_cleanup_honest_and_no_revival():
    from backtest.resource_manager import BacktestResourceManager
    rm = BacktestResourceManager()
    calls = []
    rm.register_cleanup_callback(lambda: calls.append(1))
    rm.register_cleanup_callback(lambda: (_ for _ in ()).throw(RuntimeError('boom')))
    assert rm.cleanup_all() is False and rm.last_cleanup_errors
    assert rm.cleanup_all() is False and calls == [1]  # 不重复执行
    with pytest.raises(RuntimeError):
        rm.register_cleanup_callback(lambda: None)


def test_realtime_alert_emergency_not_warning():
    from backtest.real_time_backtest_monitor import (
        RealTimeBacktestMonitor, AlertLevel)
    mon = RealTimeBacktestMonitor.__new__(RealTimeBacktestMonitor)
    mon.alert_thresholds = {'max_drawdown': {'warning': 0.10, 'critical': 0.20, 'emergency': 0.30}}
    alerts = mon._check_metric_alert('max_drawdown', 0.35, '风险', '回撤', lambda cv, th: cv > th)
    assert len(alerts) == 1 and alerts[0].level == AlertLevel.EMERGENCY


def test_unified_metrics_nan_returns_degraded():
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    eng = UnifiedBacktestEngine.__new__(UnifiedBacktestEngine)
    eng.trades = []; eng.results = None
    import logging
    from loguru import logger as _lg
    eng.logger = _lg
    res = pd.DataFrame({'returns': [0.01, np.nan, -0.02, 0.005],
                        'equity': [101.0, np.nan, 99.0, 99.5]})
    m = eng._calculate_unified_risk_metrics(res)
    assert m.metrics_status == 'degraded' and 'dropped_nonfinite' in (m.metrics_error or '')


def test_order_cache_terminal_field_overwrite_rejected():
    from core.trading.order_cache import OrderCache
    from datetime import datetime
    from core.trading.order_models import Order, OrderCategory, OrderStatus, OrderType
    from core.plugin_types import AssetType
    def mk(price):
        _now = datetime.now()
        return Order(order_id='O91', strategy_id='s', stock_code='600519',
                     order_type=OrderType.BUY, order_category=OrderCategory.LIMIT,
                     order_price=price, order_quantity=100, create_time=_now,
                     update_time=_now, filled_quantity=100,
                     order_status=OrderStatus.FILLED,
                     asset_type=AssetType.STOCK_A, account_id='a1')
    c = OrderCache()
    assert c.set(mk(10.0)) is True
    assert c.set(mk(99.0)) is False  # 同终态改价拒绝
    assert c.get('O91').order_price == 10.0
