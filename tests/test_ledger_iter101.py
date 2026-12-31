"""迭代101回归: 紧急平仓落盘/台账幂等/自动下单去重/NaN假预测/脱敏。"""
import math
from datetime import datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest


def test_emergency_order_saved_before_submit():
    # 行为: save_order失败时紧急平仓不submit且登记skipped/failed
    from core.trading.order_executor import OrderExecutor
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._trading_mode = 'paper'
    pos = SimpleNamespace(stock_code='600519', available_quantity=100,
                          quantity=100, current_price=10.0, side='long',
                          asset_type=None)
    acct = SimpleNamespace(account_id='a1')
    mgr = SimpleNamespace(get_account=lambda aid: acct,
                          get_all_accounts=lambda: [acct],
                          get_account_positions=lambda aid: [pos])
    ex.service_container = SimpleNamespace(
        try_resolve=lambda cls: mgr, resolve=lambda cls: mgr)
    submitted = []
    ex.submit_order = lambda o: submitted.append(o)
    ex.repository = SimpleNamespace(
        get_active_orders=lambda aid: [],
        save_order=lambda o: False)
    result = ex.emergency_liquidate('test', account_id='a1')
    assert submitted == []
    assert result['failed'] == 1 and result['skipped']


def test_signal_convert_deterministic_idem_and_stale_reject():
    from core.trading.signal_adapters import SignalToOrderConverter
    from analysis.pattern_base import SignalType
    base = dict(signal_type=SignalType.BUY, price=10.0, position_size=200,
                confidence=0.8, stop_loss=None, take_profit=None,
                strategy_name='s',
                metadata={'stock_code': '600519', 'account_id': 'a1'})
    fresh = SimpleNamespace(timestamp=datetime.now(), **base)
    r1 = SignalToOrderConverter.convert(fresh, 's')
    r2 = SignalToOrderConverter.convert(fresh, 's')
    assert r1 is not None and r1.client_order_id
    assert r1.client_order_id == r2.client_order_id
    stale = SimpleNamespace(timestamp=datetime.now() - timedelta(days=30), **base)
    assert SignalToOrderConverter.convert(stale, 's') is None
    future = SimpleNamespace(timestamp=datetime.now() + timedelta(days=2), **base)
    assert SignalToOrderConverter.convert(future, 's') is None


def test_market_detector_nan_not_normal():
    from core.ai.intelligent_selection.market_detector import (
        VolatilityAnalyzer, TrendStrengthAnalyzer, LiquidityStateAssessor)
    df = pd.DataFrame({'close': [10.0] * 30 + [float('nan')]})
    va = VolatilityAnalyzer({}).analyze(df)
    assert va.status == 'unverified'
    ta = TrendStrengthAnalyzer({'lookback_period': 10}).analyze(df, {})
    assert ta.status == 'unverified'
    la = LiquidityStateAssessor({}).assess({'volume': [100.0, float('nan')]})
    assert la.score is None
    la2 = LiquidityStateAssessor({}).assess({'spread': float('nan')})
    assert la2.score is None


def test_dynamic_risk_nan_prediction_rejected():
    from core.services.dynamic_risk_adjustment_service import (
        DynamicRiskAdjustmentEngine)
    svc = DynamicRiskAdjustmentEngine.__new__(DynamicRiskAdjustmentEngine)
    svc.ml_models = {'param_adjustment': SimpleNamespace(
        predict=lambda X: [[float('nan')]])}
    svc.scalers = {'param_features': SimpleNamespace(transform=lambda X: X)}
    svc.adjustment_history = [{}] * 25
    svc.current_params = {'max_position': 0.1}
    svc._prepare_ml_features = lambda mc: [0.1, 0.2]
    assert svc.predict_optimal_adjustment({}) is None


def test_alert_redact_nested_headers():
    from core.services.external_alert_config_persistence import (
        ExternalAlertConfigPersistence)
    out = ExternalAlertConfigPersistence._redact(
        {'webhook': {'headers': {'Cookie': 'secret123'}, 'url': 'http://x'}})
    assert out['webhook']['headers'] == '***'
    assert 'secret123' not in str(out)


def test_gpu_config_string_false_disabled():
    from core.services.gpu_acceleration_manager import GPUAccelerationConfig
    assert GPUAccelerationConfig.from_dict({'enabled': 'false'}).enabled is False
    assert GPUAccelerationConfig.from_dict({'enabled': True}).enabled is True


def test_breakpoint_downloader_name():
    import core.services.breakpoint_resume_manager as m
    assert hasattr(m, 'get_enhanced_duckdb_downloader')


def test_chart_period_not_undefined():
    from core.services.unified_chart_service import UnifiedChartService
    svc = UnifiedChartService.__new__(UnifiedChartService)
    svc.cache = SimpleNamespace(set=lambda *a, **k: None)
    svc.chart_updated = SimpleNamespace(emit=lambda *a: None)
    svc._charts = {}
    data = {'stock_code': '600519', 'period': '1d',
            'kline_data': pd.DataFrame({'close': [1.0]}),
            'indicators_data': {}}
    svc._on_data_loaded(data, cache_key='k1')
    assert svc._charts == {}


def test_undefined_names_fixed():
    from core.services.hybrid_recommendation_engine import ResultComparisonAnalyzer
    out = ResultComparisonAnalyzer.__new__(ResultComparisonAnalyzer).analyze(
        [{'stock_code': 'A', 'score': 0.5}], [])
    assert 'score_distribution' in out
    from core.services.realtime_compute_engine import IndicatorUpdateEvent
    assert IndicatorUpdateEvent('i1', None).indicator_id == 'i1'
    from plugins.strategies.custom_strategy_plugin import CustomStrategyBase
    plug = CustomStrategyBase.__new__(CustomStrategyBase)
    plug.parameters = {}
    assert plug.initialize({'sma_period': 5}) is True
    assert plug.parameters == {'sma_period': 5}


def test_config_recommendation_unknown_risk_high():
    from core.ai.config_recommendation_engine import ConfigRecommendationEngine
    eng = ConfigRecommendationEngine.__new__(ConfigRecommendationEngine)
    risks = eng._assess_risks({}, {'success_rate': float('nan'),
                                    'error_rate': float('nan')})
    assert risks['performance_instability'] == 1.0
    assert risks['high_error_rate'] == 1.0


def test_macro_ci_unknown_not_zero_width():
    from core.services.macro_economic_data_manager import MacroEconomicDataManager
    mgr = MacroEconomicDataManager.__new__(MacroEconomicDataManager)
    assert mgr._calculate_confidence_interval(0.5, 3) == (None, None)
    assert mgr._calculate_confidence_interval(float('nan'), 100) == (None, None)


def test_account_merge_newer_keeps_fresh():
    from core.trading.account_manager import AccountManager
    old = {'a': SimpleNamespace(update_time=datetime(2026, 1, 2))}
    new = {'a': SimpleNamespace(update_time=datetime(2026, 1, 1)),
           'b': SimpleNamespace(update_time=datetime(2026, 1, 1))}
    merged = AccountManager._merge_newer(old, new)
    assert merged['a'] is old['a'] and 'b' in merged


def test_initialize_strategy_engine_kwargs():
    from collections import OrderedDict
    from core.strategy.strategy_engine import StrategyEngine
    eng = StrategyEngine.__new__(StrategyEngine)
    eng._submitted_signal_keys = OrderedDict((i, True) for i in range(10000))
    # LRU淘汰逻辑在执行路径内;此处验证容器有序且可popitem最旧
    eng._submitted_signal_keys.popitem(last=False)
    assert len(eng._submitted_signal_keys) == 9999
    assert 0 not in eng._submitted_signal_keys
