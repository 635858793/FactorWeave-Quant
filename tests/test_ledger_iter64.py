import os, sys
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, '.')
import pandas as pd
from datetime import datetime, timedelta
from types import SimpleNamespace


def _udm():
    from core.services.unified_data_manager import UnifiedDataManager
    return UnifiedDataManager.__new__(UnifiedDataManager)


def test_fund_flow_all_fail_marked_no_fake_fresh():
    u = _udm(); u.tet_enabled = False; u.tet_pipeline = None
    r = u.get_fund_flow()
    assert r['error'] and r['partial'] is False
    assert r['market_flow']['timestamp'] is None
    assert r['market_flow']['market_status'] == 'unknown'
    assert u.last_fund_flow_error


def test_intraday_disabled_stamped():
    u = _udm(); u.tet_enabled = False; u.tet_pipeline = None
    df = u.get_intraday_data('600519')
    assert df.empty and df.attrs['error'] == 'tet_disabled' and df.attrs['stale'] is True
    assert u.last_intraday_error == 'tet_disabled'


def test_macro_unknown_indicator_stamped():
    u = _udm()
    df = u._get_macro_from_akshare('NOPE', 10)
    assert df.empty and 'unknown_indicator' in df.attrs['error']


def test_fundamental_unavailable_error_dict():
    u = _udm(); u._uni_plugin_manager = None
    u._create_uni_plugin_manager_if_needed = lambda: None
    r = u.get_fundamental_data('600519')
    assert r['_degraded'] is True and r['_error']
    rb = u.get_fundamental_data_batch(['600519'])
    assert rb['600519']['_error']


def test_sector_wrapper_stamped():
    u = _udm(); u._sector_data_service = None
    df = u.get_sector_fund_flow_ranking()
    assert df.empty and df.attrs['error'] == 'sector_service_unavailable'


def test_router_disabled_not_available_and_not_listed():
    from core.data_source_router import DataSourceRouter
    from core.plugin_types import AssetType
    r = DataSourceRouter.__new__(DataSourceRouter)
    import threading
    r._lock = threading.RLock(); r.asset_priorities = {}
    plugin = SimpleNamespace(enabled=False)
    adapter = SimpleNamespace(plugin=plugin,
        get_plugin_info=lambda: SimpleNamespace(supported_asset_types=[AssetType.STOCK_A]))
    r.data_sources = {'s1': adapter}
    r.circuit_breakers = {'s1': SimpleNamespace(can_execute=lambda: True)}
    assert r.is_data_source_available('s1') is False
    assert r._get_available_sources(AssetType.STOCK_A) == []


def test_router_ema_decay_and_probe_not_diluting():
    from core.data_source_router import DataSourceRouter, DataSourceMetrics
    import threading
    r = DataSourceRouter.__new__(DataSourceRouter)
    r._lock = threading.RLock()
    r.metrics = {'s': DataSourceMetrics()}
    r.circuit_breakers = {'s': SimpleNamespace(
        state=SimpleNamespace(name='CLOSED'), record_success=lambda ms=0: None,
        record_failure=lambda e=None, ms=0: __import__('core.risk.enhanced_circuit_breaker', fromlist=['FailureType']).FailureType.DATA_QUALITY)}
    # circuit state compare uses enum; patch _update to observe ema only
    for _ in range(20):
        r.record_request_result('s', True, 10)
    ema_after_success = r.metrics['s'].ema_success_rate
    for _ in range(5):
        r.record_request_result('s', False, 10, 'boom')
    assert r.metrics['s'].ema_success_rate < ema_after_success - 0.3
    total_before = r.metrics['s'].total_requests
    r.record_request_result('s', True, 5, from_health_check=True)
    assert r.metrics['s'].total_requests == total_before
    assert r.metrics['s'].probe_successes == 1


def test_tet_router_decision_cache_invalidated_on_failure():
    from core.tet_router_engine import TETRouterEngine
    e = TETRouterEngine.__new__(TETRouterEngine)
    import threading
    e._lock = threading.RLock(); e.plugin_health = {}
    e.routing_decision_cache = {'k': {'plugin_id': 'p1', 'timestamp': datetime.now()}}
    e.circuit_breaker_thresholds = {'min_requests': 10, 'error_rate': 0.5, 'timeout_seconds': 60}
    e.update_plugin_health('p1', False, 1.0)
    assert e.routing_decision_cache == {}
    assert e.plugin_health['p1']['ema_success_rate'] == 0.0


def test_bond_fund_index_realtime_bar_date_and_markers():
    from core.services.bond_service import BondService
    from core.services.index_service import IndexService
    b = BondService.__new__(BondService)
    b._initialized = True; b.last_error = None
    b.get_kline_data = lambda code, period='D', count=1: pd.DataFrame(
        [{'date': '2026-12-29', 'open': 100.0, 'close': 101.0, 'volume': 5, 'amount': 6}])
    b.get_bond_info = lambda code: {'name': 'x'}
    q = b.get_realtime_quote('019547')
    assert q['is_realtime'] is False and q['bar_date'] == '2026-12-29'
    assert q['yield'] is None and abs(q['pct_change'] - 1.0) < 1e-9
    idx = IndexService.__new__(IndexService)
    lst = idx._get_default_index_list('all')
    assert len(lst) >= 10  # market=all 不再被过滤成空


def test_tet_cache_disabled_source_not_delivered():
    from core.tet_data_pipeline import TETDataPipeline
    from core.plugin_types import AssetType, DataType
    import logging
    pipe = TETDataPipeline.__new__(TETDataPipeline)
    pipe.logger = logging.getLogger('t')
    pipe._cache = {}
    from datetime import timedelta as td
    pipe._cache_ttl = td(minutes=5)
    pipe._stats = {'total_requests': 0, 'cache_hits': 0}
    pipe.router = SimpleNamespace(is_data_source_available=lambda s: False)
    result = SimpleNamespace(data=pd.DataFrame({'close': [1.0]}),
                             source_info={'provider': 'dead_src'}, metadata={})
    query = SimpleNamespace(symbol='600519', asset_type=AssetType.STOCK_A,
                            data_type=DataType.HISTORICAL_KLINE, period='D',
                            start_date=None, end_date=None, market=None,
                            provider=None, extra_params={})
    key = pipe._generate_cache_key(query)
    pipe._cache[key] = (result, datetime.now())
    # process 应因缓存源禁用而回源;回源无 transform 等设施会抛错,但不得交付缓存
    import pytest
    with pytest.raises(Exception):
        pipe.process(query)  # 回源设施缺失抛错,关键是不得交付禁用源缓存
    assert key not in pipe._cache


def test_fallback_loader_list_and_builtin_degraded():
    from core.services.asset_fallback_loader import AssetFallbackLoader
    from core.plugin_types import AssetType
    loader = AssetFallbackLoader.__new__(AssetFallbackLoader)
    loader.index_service = SimpleNamespace(
        get_index_list=lambda: [{'code': '000001', 'name': '上证指数', 'market': 'SH'}],
        last_list_degraded=False)
    loader.duckdb_manager = None
    df = loader._get_index_asset_list(AssetType.INDEX)
    assert len(df) == 1 and not df.attrs.get('degraded')
    loader.index_service = None
    df2 = loader._get_index_asset_list(AssetType.INDEX)
    assert df2.attrs.get('degraded') == 'builtin_sample' and df2.attrs.get('partial') is True


def test_quality_summary_zero_and_assessed():
    from core.services.unified_data_quality_monitor import UnifiedDataQualityMonitor
    import threading
    m = UnifiedDataQualityMonitor.__new__(UnifiedDataQualityMonitor)
    m._quality_cache = {}; m._cache_lock = threading.Lock()
    s0 = m.get_quality_summary()
    assert s0['assessed'] is False and s0['completeness'] is None
    from core.data.unified_quality_models import UnifiedDataQualityMetrics, QualityDimension
    r = UnifiedDataQualityMetrics(data_source='x', table_name='t')
    r.add_dimension_score(QualityDimension.COMPLETENESS, 0.9, 1.0)
    m._quality_cache['k'] = r
    s1 = m.get_quality_summary()
    assert s1['assessed'] is True and abs(s1['completeness'] - 0.9) < 1e-9
    assert s1['accuracy'] is None


def test_dividend_failure_refuses_fake_adjustment():
    from core.services.dividend_data_service import DividendDataService
    import pytest
    svc = DividendDataService.__new__(DividendDataService)
    svc._akshare = None; svc._memory_cache = {}; svc._memory_cache_time = {}
    with pytest.raises(RuntimeError):
        svc.get_adjustment_factor('600519', '2026-01-01', '2026-01-10')
    with pytest.raises(RuntimeError):
        svc.calculate_forward_adjustment(pd.Series([10.0]), '600519')


def test_funding_alert_none_on_no_data():
    from core.services.funding_rate_analysis_service import FundingRateAnalysisService
    svc = FundingRateAnalysisService.__new__(FundingRateAnalysisService)
    svc._ensure_initialized = lambda: None
    svc.increment_operation_count = lambda: None
    svc.get_funding_rate = lambda symbol, count=1: pd.DataFrame()
    svc._metrics = {}
    r = svc.check_funding_alert('BTC')
    assert r['alert'] is None and r['reason'] == 'no_data'
    t = svc.analyze_funding_trend('BTC')
    assert t['trend'] == 'unknown' and t['value'] is None and t['timestamp'] is None
