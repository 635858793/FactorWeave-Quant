"""迭代31回归:非K线落库门/failover换源/quality_requirement/timeliness/uniqueness/按源记分。"""
import pandas as pd


def test_non_kline_gate_rejects_low_quality():
    from core.asset_database_manager import AssetSeparatedDatabaseManager as M
    gate = M._non_kline_quality_gate
    assert gate(pd.DataFrame([{'symbol': '600519', 'pe': 20.0}]))[0]
    assert not gate(pd.DataFrame([{'symbol': None, 'pe': None}]))[0]
    assert not gate(pd.DataFrame([{'symbol': '', 'pe': 20.0}]))[0]
    sparse = pd.DataFrame([{'symbol': '600519', 'a': None, 'b': None, 'c': None}])
    assert not gate(sparse)[0]
    dup = pd.DataFrame([{'symbol': '600519', 'pe': 20.0}] * 4)
    assert not gate(dup)[0]


def test_store_invalid_type_string_rejected():
    from unittest.mock import MagicMock
    from core.asset_database_manager import AssetSeparatedDatabaseManager
    mgr = object.__new__(AssetSeparatedDatabaseManager)
    df = pd.DataFrame([{'symbol': '600519', 'pe': 20.0}])
    assert mgr.store_standardized_data(df, 'not_a_type', 'fundamental') is False
    assert mgr.store_standardized_data(df, 'stock_a', 'not_a_type') is False


def test_per_source_grouping_not_diluted():
    from unittest.mock import MagicMock
    from core.asset_database_manager import AssetSeparatedDatabaseManager
    mgr = object.__new__(AssetSeparatedDatabaseManager)
    mgr._get_quality_manager = lambda: MagicMock(
        assess_quality=lambda grp, *a, **k: {
            'quality_score': 90 if grp['data_source'].iloc[0] == 'good' else 10,
            'completeness': 100, 'issues': 0})
    mgr._validate_kline_data_quality = lambda grp: (True, [])
    df = pd.DataFrame({
        'symbol': ['600519'] * 4,
        'data_source': ['good', 'good', 'bad', 'bad'],
        'frequency': ['1d'] * 4, 'close': [1.0] * 4})
    recs = mgr._evaluate_quality_per_symbol(df)
    assert len(recs) == 2
    by_src = {r['source']: r['score'] for r in recs}
    assert by_src == {'good': 90.0, 'bad': 10.0}


def test_uniqueness_key_duplicates_cap_score():
    from core.risk.data_quality_monitor import DataQualityMonitor
    m = DataQualityMonitor()
    n = 20
    base = [10.0 + i * 0.01 for i in range(n)]
    df = pd.DataFrame({
        'symbol': ['600519'] * n,
        'timestamp': pd.date_range('2026-12-01', periods=n),
        'open': base, 'high': [b + .1 for b in base],
        'low': [b - .1 for b in base], 'close': base, 'volume': [1000] * n})
    assert m._assess_uniqueness(df) == 1.0
    # 同日不同价冲突重复:整行不重复,业务键重复一半
    dup = pd.concat([df, df.assign(close=[99.0] * n)], ignore_index=True)
    assert m._assess_uniqueness(dup) == 0.5
    report = m.evaluate_data_quality(dup, 'kline', {'backfill': True})
    assert report.metrics['uniqueness'] == 0.5
    assert report.overall_score <= 0.5


def test_timeliness_no_timestamp_not_fresh():
    from core.gui.rendering.data_adapter import DataAdapter
    adapter = object.__new__(DataAdapter)
    assert adapter._calculate_timeliness(pd.DataFrame({'close': [1.0]})) == 0.0
    old = pd.DataFrame({'timestamp': [pd.Timestamp('2020-01-01')]})
    assert adapter._calculate_timeliness(old) == 0.0


def _failover_manager(results):
    """results: {plugin_id: (result, quality_score, is_valid)}"""
    from unittest.mock import MagicMock
    from core.services.uni_plugin_data_manager import UniPluginDataManager
    mgr = object.__new__(UniPluginDataManager)
    mgr.plugin_center = MagicMock()
    mgr.plugin_center.get_plugin.side_effect = lambda pid: MagicMock(
        get_kline_data=lambda **k: None)
    mgr._check_plugin_connection = lambda p, pid: True
    mgr.tet_engine = MagicMock()
    mgr.risk_manager = MagicMock()

    def execute(plugin_id, method, data_type=None, **kw):
        result, score, valid = results[plugin_id]
        v = type('V', (), {'is_valid': valid, 'quality_score': score,
                           'plugin_id': plugin_id})()
        return result, v
    mgr.risk_manager.execute_with_monitoring.side_effect = execute
    return mgr


def _ctx(requirement=0.8):
    from core.plugin_types import AssetType, DataType
    from core.services.uni_plugin_data_manager import RequestContext
    return RequestContext(asset_type=AssetType.STOCK_A,
                          data_type=DataType.HISTORICAL_KLINE,
                          symbol='600519', quality_requirement=requirement)


def test_quality_requirement_enforced_failover():
    good = pd.DataFrame({'close': [10.0]})
    mgr = _failover_manager({'low': (good, 0.7, True),
                             'high': (good, 0.95, True)})
    mgr._persist_fetched_data = lambda *a: True
    result, validation = mgr._execute_with_failover(
        ['low', 'high'], 'low', 'get_kline_data', _ctx(0.8), {})
    assert validation.plugin_id == 'high'


def test_persist_rejected_low_quality_failover():
    bad = pd.DataFrame({'close': [0.0]})
    good = pd.DataFrame({'close': [10.0]})
    mgr = _failover_manager({'bad': (bad, 0.95, True),
                             'good': (good, 0.95, True)})
    mgr._persist_fetched_data = lambda ctx, p, r, v: v.plugin_id == 'good'
    mgr._kline_quality_ok = lambda df: float(df['close'].iloc[0]) > 0
    result, validation = mgr._execute_with_failover(
        ['bad', 'good'], 'bad', 'get_kline_data', _ctx(0.8), {})
    assert validation.plugin_id == 'good'


def test_timeliness_fetch_time_not_data_time():
    from datetime import datetime, timedelta
    from core.risk.data_quality_monitor import DataQualityMonitor
    m = DataQualityMonitor()
    old = pd.DataFrame({'date': [pd.Timestamp('2020-01-01')], 'close': [1.0]})
    # 取数时刻=现在不得把旧数据算成新鲜
    assert m._assess_timeliness(old, {'fetch_time': datetime.now()}) == 0.0
    assert m._assess_timeliness(old, {'timestamp': datetime.now()}) == 0.0
    future = pd.DataFrame({'date': [pd.Timestamp.now() + timedelta(days=30)],
                           'close': [1.0]})
    assert m._assess_timeliness(future, {'backfill': True}) == 0.0
    assert m._assess_timeliness(future, {}) == 0.0


def test_validity_non_kline_not_constant_full():
    from core.risk.data_quality_monitor import DataQualityMonitor
    m = DataQualityMonitor()
    bad = pd.DataFrame({'pe': [float('inf'), 20.0]})
    assert m._assess_validity(bad, 'fundamental') == 0.5
    good = pd.DataFrame({'pe': [20.0, 21.0]})
    assert m._assess_validity(good, 'fundamental') == 1.0


def test_tet_unknown_plugin_not_full_health():
    from unittest.mock import MagicMock
    from core.tet_router_engine import TETRouterEngine
    eng = object.__new__(TETRouterEngine)
    eng.plugin_health = {}
    eng.plugin_performance_history = {}
    center = MagicMock(spec=[])  # 无指标无能力
    assert eng._calculate_health_score('unknown', center) == 0.0
    assert eng._calculate_performance_score('unknown') == 0.0
    assert eng._calculate_context_match_score('unknown', MagicMock(), center) == 0.0
    eng.circuit_breaker_thresholds = {'min_requests': 10, 'error_rate': 0.5}
    eng.plugin_health = {'x': {'total_requests': 20, 'success_requests': 0}}
    assert eng._circuit_breaker_strategy(['x'], MagicMock(), center) is None


def test_risk_neutral_defaults_removed():
    from core.agents.risk_agent import RiskAssessmentAgent
    agent = object.__new__(RiskAssessmentAgent)
    assert agent._calculate_risk_score([]) == 100.0  # 未评估按最高风险
    from core.services.integrated_signal_aggregator_service import TETDataProvider
    svc = object.__new__(TETDataProvider)
    assert svc._calculate_rsi(pd.Series([], dtype=float)) is None


def test_selection_missing_not_neutral():
    from core.ai.intelligent_selection.selection_strategy import (
        ConstraintHandler, SelectionCriteria)
    handler = ConstraintHandler({'constraints': {'max_latency': 100}})
    assert handler.apply_constraints([{'latency': None}], None) == []
    assert handler.apply_constraints([{'latency': 50}], None) != []
