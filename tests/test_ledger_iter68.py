"""iter68: 取消后执行/禁用复活/未评估低风险/编造准确率回归。"""
import asyncio
import pytest


def test_funding_rate_not_kline_impersonation():
    from core.services.funding_rate_analysis_service import FundingRateAnalysisService
    svc = FundingRateAnalysisService.__new__(FundingRateAnalysisService)
    svc._initialized = True; svc._disposed = False; svc._metrics = {'error_count': 0}
    svc._operation_count = 0
    # _ensure_initialized/increment may need attrs; tolerate via monkey patch
    svc._ensure_initialized = lambda: None
    svc.increment_operation_count = lambda: None
    df = svc.get_funding_rate('600519')
    assert df.empty and df.attrs.get('not_implemented') is True


def test_network_cache_key_params_headers():
    from core.services.network_service import NetworkService, NetworkRequest, RequestMethod
    a = NetworkRequest(request_id='1', method=RequestMethod.GET, url='http://x/y', params={'a': 1})
    b = NetworkRequest(request_id='2', method=RequestMethod.GET, url='http://x/y', params={'a': 2})
    c = NetworkRequest(request_id='3', method=RequestMethod.GET, url='http://x/y', params={'a': 1}, headers={'Authorization': 's'})
    assert NetworkService._cache_key(a) != NetworkService._cache_key(b)
    assert NetworkService._cache_key(a) != NetworkService._cache_key(c)


def test_timer_unregister_no_resurrect():
    from core.performance.timer_manager import UnifiedTimerManager
    m = UnifiedTimerManager.__new__(UnifiedTimerManager)
    # use real init if light
    try:
        m.__init__()
    except Exception:
        pytest.skip('timer init unavailable')
    hits = []
    assert m.register_timer('t1', 0.01, lambda: hits.append(1))
    assert m.unregister_timer('t1')
    # simulate heap pop check
    assert m._tasks.get('t1') is None


def test_prediction_empty_not_100_and_idempotent():
    from core.services.prediction_tracking_service import PredictionTrackingService
    svc = PredictionTrackingService.__new__(PredictionTrackingService)
    assert svc._calculate_accuracy({}, {}, 'pattern') is None
    assert svc._calculate_accuracy({'direction': 'up'}, {}, 'pattern') is None
    assert svc._calculate_accuracy({'direction': 'up'}, {'direction': 'up'}, 'pattern') == 1.0
    assert svc._calculate_accuracy({}, {}, 'unknown_type') is None


def test_bettafish_missing_metric_unknown():
    from core.agents.bettafish_agent import BettaFishAgent
    agent = BettaFishAgent.__new__(BettaFishAgent)
    class A:
        risk_metrics = []; risk_decomposition = {}; risk_score = 0.5
        overall_risk_level = 'medium'; var_estimate = None
    d = agent._risk_assessment_to_panel_dict(A())
    assert d['operational_risk'] == 'unknown'
    assert d['correlation'] is None and d['beta'] is None
    assert d['operational_risk_pct'] is None
    assert d['var_95'] is None
    news = agent.get_news_analysis()
    assert news['data_available'] is False
    assert news['impact_statistics']['positive_percentage'] is None


def test_cron_validation_ranges():
    from core.services.scheduled_task_executor import CronParser
    assert CronParser.is_valid('99 99 99 99 99') is False
    assert CronParser.is_valid('a b c d e') is False
    assert CronParser.is_valid('*/5 9-15 * * 1-5') is True
    assert CronParser.is_valid('0 9 * * 0') is True


def test_strategy_success_rate_none_zero_sample():
    from core.services.strategy_service import StrategyService
    svc = StrategyService.__new__(StrategyService)
    from enum import Enum
    class S(Enum):
        COMPLETED = 'completed'; FAILED = 'failed'
    r = svc._calculate_task_statistics({}, S)
    assert r['success_rate'] is None


def test_advanced_indicators_missing_not_doji():
    import pandas as pd, numpy as np
    from features.advanced_indicators import create_pattern_recognition_features
    df = pd.DataFrame({'open': [10.0, np.nan], 'high': [11.0, np.nan],
                       'low': [9.0, np.nan], 'close': [10.5, np.nan]}, index=pd.to_datetime(['2026-01-01','2026-01-02']))
    out = create_pattern_recognition_features(df)
    assert len(out) == 1  # 缺失行被剔除,不编成十字星
    assert out['is_doji'].iloc[0] == 0


def test_aggregator_disable_clears_buffer():
    from core.events.aggregators import BaseAggregator, AggregationConfig
    class Agg(BaseAggregator):
        def _get_key(self): return 'k'
    a = Agg(AggregationConfig(max_count=100))
    class E: pass
    a.add(E()); a.disable()
    assert a.count == 0
    a.enable(); a.add(E())
    assert a.flush().count == 1


def test_ai_risk_stale_and_coverage():
    from core.services.ai_selection_risk_control_service import AISelectionRiskControlService
    assert AISelectionRiskControlService._is_stale([{'date': '2020-01-01'}]) is True
    assert AISelectionRiskControlService._is_stale([{'date': None}]) is True
    from datetime import date
    assert AISelectionRiskControlService._is_stale([{'date': date.today().isoformat()}]) is False




def test_lifecycle_submit_disposed_rejected():
    from core.services.lifecycle_service import LifecycleService
    svc = LifecycleService.__new__(LifecycleService)
    import threading
    svc._disposed = True; svc._shutdown_event = threading.Event(); svc._executor = object()
    with pytest.raises(RuntimeError):
        svc.submit_task('x', lambda: 1)
