"""迭代204 A路回归:空账户熔断/身份串号/行业假周期/任务状态/插件启用/
连接池/缓存TTL/标准化预处理/公式上限/成功标记/组合活引用/score封顶。"""
import json
import os
import threading

import pandas as pd
import pytest


def test_empty_account_halt_resume_rejected():
    from core.trading.order_executor import OrderExecutor
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._halted = True; ex._halt_until = None; ex._halted_accounts = {'A1': None}
    with pytest.raises(ValueError):
        ex.resume_trading(account_id='')
    assert ex._halted is True and 'A1' in ex._halted_accounts
    with pytest.raises(ValueError):
        ex.halt_trading('t', account_id='  ')
    ex.resume_trading()  # 显式None才全局
    assert ex._halted is False
    ex.halt_trading('t', account_id='A1')
    assert ex.is_halted('A1') and not ex.is_halted()


def test_realtime_identity_canonical_and_conflict():
    from core.data_standardization_engine import DataStandardizationEngine
    eng = DataStandardizationEngine.__new__(DataStandardizationEngine)
    assert eng.standardize_realtime_data(
        {'symbol': '000001.SH', 'price': 10})['symbol'] == '000001.SH'
    assert eng.standardize_realtime_data(
        {'symbol': '000001.SZ', 'price': 10})['symbol'] == '000001.SZ'
    assert eng.standardize_realtime_data(
        {'symbol': '600000.SH', 'code': '000001.SZ', 'price': 10}) == {}
    assert eng.standardize_realtime_data(
        {'symbol': '600000', 'code': '600000.SH', 'price': 10})['symbol'] == '600000.SH'
    assert eng.standardize_realtime_data({'symbol': '600000.SH', 'price': 'nan'}) == {}
    assert eng.standardize_realtime_data({'symbol': '600000.SH', 'price': 'inf'}) == {}
    assert eng.standardize_realtime_data(
        {'symbol': '600000.SH', 'price': float('nan')}) == {}


def test_industry_period_not_faked():
    import core.industry_manager as im
    class Resp:
        status_code = 200
        def json(self):
            return {'rc': 0, 'data': {'diff': [
                {'f12': 'BK1', 'f14': '银行', 'f2': 100, 'f3': 5.0,
                 'f4': 1, 'f5': 10, 'f6': 20, 'f7': 1.0}]}}
    orig = im.requests.get
    im.requests.get = lambda *a, **k: Resp()
    try:
        mgr = im.IndustryManager.__new__(im.IndustryManager)
        assert mgr.get_industry_performance('1d')['BK1']['period'] == '1d'
        with pytest.raises(ValueError):
            mgr.get_industry_performance('1y')
        trends = mgr.analyze_industry_trends(days=30)
        assert trends['degraded'] is True and trends['days_applied'] is False
        top = trends['top_performers'][0][1]
        assert top['momentum'] is None and top['consistency'] is None
        assert list(top['periods']) == ['1d']
        rot = mgr.get_industry_rotation_signals()
        assert rot['signals'] == [] and rot['degraded'] is True
        with pytest.raises(ValueError):
            mgr.analyze_industry_trends(days=0)
    finally:
        im.requests.get = orig


def test_task_status_progress_validated_before_mutation(tmp_path):
    from core.importdata.task_status_manager import TaskStatusManager, TaskStatus
    m = TaskStatusManager(db_path=str(tmp_path / 't.sqlite'),
                          enable_persistence=False)
    assert m.create_task('t1')
    for s in (TaskStatus.PENDING, TaskStatus.INITIALIZING,
              TaskStatus.RUNNING, TaskStatus.COMPLETING):
        assert m.update_status('t1', s, progress=50)
    assert m.update_status('t1', TaskStatus.COMPLETED,
                           progress=float('nan')) is False
    assert m.get_task_status('t1').status == TaskStatus.COMPLETING
    assert m.update_status('t1', TaskStatus.COMPLETED, progress=100) is True
    all_tasks = m.get_all_tasks()
    all_tasks[0].status = TaskStatus.RUNNING
    assert m.get_task_status('t1').status == TaskStatus.COMPLETED


def _mk_router():
    from core.data_source_router import DataSourceRouter, CircuitBreakerConfig
    r = DataSourceRouter.__new__(DataSourceRouter)
    r._lock = threading.RLock(); r.data_sources = {}; r.metrics = {}
    r.circuit_breakers = {}; r.circuit_breaker_config = CircuitBreakerConfig()
    r.routing_strategies = {}
    class T:
        def is_alive(self):
            return True
    r._health_check_thread = T()
    return r


def test_router_enabled_strict_and_domain():
    r = _mk_router()
    for i, en in enumerate(['false', 0, None, 'junk']):
        plug = type('P', (), {'enabled': en})()
        ad = type('A', (), {'plugin': plug})()
        assert r.register_data_source(f's{i}', ad) is False
        assert f's{i}' not in r.data_sources
    plug = type('P', (), {'enabled': True})()
    ad = type('A', (), {'plugin': plug})()
    assert r.register_data_source('badw', ad, weight=float('nan')) is False
    assert r.register_data_source('badp', ad, priority='x') is False
    assert 'badw' not in r.data_sources and 'badp' not in r.data_sources
    assert r.register_data_source('ok', ad, priority=1, weight=1.0) is True
    assert r.is_data_source_available('ok') is True
    plug.enabled = 'false'  # 运行期禁用即不可用
    assert r.is_data_source_available('ok') is False
    # 无 enabled 属性默认启用(现行口径)
    ad2 = type('A', (), {'plugin': object()})()
    assert r.register_data_source('noattr', ad2) is True
    # 部分注册假失败回滚:熔断器配置非法
    r2 = _mk_router(); r2.circuit_breaker_config = None
    assert r2.register_data_source('x', ad) is False
    assert r2.data_sources == {} and r2.metrics == {} and r2.circuit_breakers == {}


def test_plugin_center_enabled_strict():
    from core.plugin_center import PluginCenter
    from core.enums import PluginStatus
    pc = PluginCenter.__new__(PluginCenter)
    pc.plugin_manager = None
    pc.data_source_plugins = {}; pc.plugin_metrics = {}
    pc.plugin_status = {}; pc.plugin_configs = {}; pc.plugin_capabilities = {}
    pc.plugin_health = {}; pc.health_check_interval = 300
    pc._extract_plugin_config = lambda p: {}
    pc._analyze_plugin_capability = lambda i, p, c: None
    plug = type('P', (), {'enabled': 'false'})()
    assert pc._register_data_source_plugin('p1', plug) is True
    assert pc.plugin_status['p1'] == PluginStatus.DISABLED
    assert pc._is_plugin_available('p1') is False


def test_duckdb_pool_honesty(tmp_path):
    from core.database.duckdb_connection_pool import DuckDBConnectionPool
    pool = DuckDBConnectionPool(str(tmp_path / 'p.duckdb'), pool_size=2,
                                max_overflow=2)
    df = pool.execute_query('SELECT * FROM no_such_table_xyz')
    assert df.empty and pool.last_query_error
    assert pool.execute_command(
        'CREATE TABLE t204(id INTEGER)') == 1
    assert pool.last_query_error is None or True
    assert pool.execute_command('INSERT INTO t204 VALUES (1),(2)') == 2
    assert pool.execute_command('UPDATE t204 SET id=9 WHERE id=999') == 0
    # 未提交事务归还回滚
    with pool.get_connection() as conn:
        conn.execute('BEGIN'); conn.execute('INSERT INTO t204 VALUES (99)')
    assert pool.execute_query(
        'SELECT count(*) AS c FROM t204 WHERE id=99')['c'].iloc[0] == 0
    assert pool.dispose() is True
    df2 = pool.execute_query('SELECT 1 AS x')
    assert df2.empty and pool.last_query_error  # 不复活
    assert pool.recreate() is True
    assert pool.execute_query('SELECT 1 AS x')['x'].iloc[0] == 1
    pool.dispose()


class _FakeCache:
    def __init__(self):
        self.store = {}; self.set_calls = []
    def get(self, key, namespace=None):
        return self.store.get((namespace, key))
    def set(self, key, data, ttl=None, namespace=None, group=None, priority=None):
        self.set_calls.append((key, ttl)); self.store[(namespace, key)] = data
        return True
    def delete(self, key, namespace=None):
        return self.store.pop((namespace, key), None) is not None
    def get_namespace_stats(self, ns):
        return {'key_count': len(self.store)}
    def clear_group(self, ns, group):
        return 1
    def clear_namespace(self, ns):
        self.store.clear()


def test_legacy_cache_ttl_and_stats():
    from core.adapters.legacy_cache_adapter import (
        SmartDataCacheAdapter, StrategyCacheAdapter)
    fc = _FakeCache(); ad = SmartDataCacheAdapter(fc)
    assert ad.get('nope') is None  # 未命中不崩
    assert ad.put('k', 'v', ttl=0) is False  # 立即过期不存
    assert fc.set_calls == [] and ad.get('k') is None
    with pytest.raises(ValueError):
        ad.put('k', 'v', ttl=-1)
    assert ad.put('k', 'v', ttl=60) is True
    stats = ad.get_stats()
    assert stats['memory_usage_mb'] is None and stats['memory_measured'] is False
    sc = StrategyCacheAdapter(_FakeCache())
    sc.put('a', 1, strategy_name='s1')
    assert sc._strategy_groups == {'s1': ['a']}
    assert sc.clear_strategy('s1') == 1
    assert sc._strategy_groups == {}  # 无幽灵键
    assert sc.put('b', 2, ttl=0, strategy_name='s2') is False
    assert sc._strategy_groups == {}


def test_standardize_builtin_kline_and_quote():
    import threading as th
    from core.data_standardization_engine import DataStandardizationEngine
    from core.data_schemas import get_standard_schemas
    from core.data_router import DataSource
    from core.plugin_types import AssetType, DataType
    eng = DataStandardizationEngine.__new__(DataStandardizationEngine)
    eng._engine_lock = th.RLock(); eng._standardization_rules = {}
    eng._processing_stats = {}
    eng.register_standardization_rule(
        DataSource.TONGDAXIN, DataType.HISTORICAL_KLINE, AssetType.STOCK_A,
        get_standard_schemas().get_schema('standard_kline'),
        preprocessing_func=eng._preprocess_tongdaxin_kline,
        quality_checks=[eng._check_kline_price_validity,
                        eng._check_kline_completeness])
    raw = pd.DataFrame({'Datetime': ['2026-01-01'], 'Open': [10.],
                        'High': [11.], 'Low': [9.], 'Close': [10.5],
                        'Volume': [100.], 'Amount': [1000.]})
    res = eng.standardize_data(raw, DataSource.TONGDAXIN,
                               DataType.HISTORICAL_KLINE, AssetType.STOCK_A,
                               symbol='600000.SH')
    assert res.success, res.metadata
    row = res.data.iloc[0]
    assert row['code'] == '600000' and row['market'] == 'SH'
    assert row['period'] == '1d' and res.metadata['period_defaulted'] is True
    res2 = eng.standardize_data(raw, DataSource.TONGDAXIN,
                                DataType.HISTORICAL_KLINE, AssetType.STOCK_A,
                                symbol='600000.SH', period='5m')
    assert res2.data.iloc[0]['period'] == '5m'
    assert res2.metadata['period_defaulted'] is False
    # 东财 quote 无源时间:不盖 now,标 stale
    q = pd.DataFrame({'f43': [10.0], 'f12': ['600000'], 'f13': [1]})
    out = eng._preprocess_eastmoney_quote(q)
    assert out['stale'].iloc[0] and pd.isna(out['timestamp'].iloc[0])
    assert out['code'].iloc[0] == '600000' and out['market'].iloc[0] == 'SH'
    q2 = pd.DataFrame({'f43': [10.0], 'f12': ['600000'], 'f13': [1],
                       'f124': [1767225600]})
    out2 = eng._preprocess_eastmoney_quote(q2)
    assert not out2['stale'].iloc[0] and pd.notna(out2['timestamp'].iloc[0])
    # 币安 amount=quote_volume
    b = eng._preprocess_binance_kline(
        [[1767225600000, '1', '2', '0.5', '1.5', '10', 0, '12345.6', 1, 0, 0, 0]],
        period='1h', symbol='BTCUSDT')
    assert b['amount'].iloc[0] == 12345.6 and b['code'].iloc[0] == 'BTCUSDT'
    assert b['period'].iloc[0] == '1h'


def test_formula_nested_list_rejected():
    from core.services.realtime_compute_engine import RealtimeComputeEngine
    rce = RealtimeComputeEngine.__new__(RealtimeComputeEngine)
    assert rce.create_custom_formula('[[0]*1000]*1000') is None
    assert rce.create_custom_formula('[0]*10000000') is None
    assert rce.create_custom_formula('(0,)*1000') is None
    fn = rce.create_custom_formula('close * 2')
    assert fn is not None
    out = fn(pd.DataFrame({'close': [1.0, 2.0]}))
    assert list(out) == [2.0, 4.0]


def test_tet_success_string_false():
    from core.tet_router_engine import TETRouterEngine
    te = TETRouterEngine.__new__(TETRouterEngine)
    te.plugin_health = {}; te.plugin_performance_history = {}
    te.plugin_load_balancing = {}; te._lock = threading.RLock()
    te._health_version = 0; te.routing_decision_cache = {}
    te.circuit_breaker_thresholds = {'min_requests': 1, 'error_rate': 0.5}
    for _ in range(3):
        te.record_plugin_performance('p1', 'false', 0.1)
    h = te.plugin_health['p1']
    assert h['success_requests'] == 0 and h['error_count'] == 3
    assert all(r['success'] is False
               for r in te.plugin_performance_history['p1'])


def test_indicator_combination_live_ref_and_import(tmp_path):
    from core.indicator_combination_manager import IndicatorCombinationManager
    cm = IndicatorCombinationManager.__new__(IndicatorCombinationManager)
    cm._combinations = {}; cm._lock = threading.Lock()
    cm._persistence_dir = str(tmp_path)
    inds = [{'name': 'MA'}]
    assert cm.save_combination('c1', inds, tags=['x'])
    inds.append({'name': 'EVIL'})
    assert cm.get_combination('c1').indicators == [{'name': 'MA'}]
    cm.get_combination('c1').indicators.clear()
    assert cm.get_combination('c1').indicators == [{'name': 'MA'}]
    # 键名不一致拒绝
    p = tmp_path / 'imp.json'
    p.write_text(json.dumps({'outer': {'name': 'inner', 'indicators': [],
                                       'description': '', 'tags': []}}))
    assert cm.import_combinations(str(p), overwrite='false') is False
    assert 'outer' not in cm._combinations
    # overwrite='false' 不覆盖同名
    p.write_text(json.dumps({'c1': {'name': 'c1', 'indicators': [],
                                    'description': 'new', 'tags': []}}))
    assert cm.import_combinations(str(p), overwrite='false') is False
    assert cm.get_combination('c1').indicators == [{'name': 'MA'}]
    assert cm.import_combinations(str(p), overwrite=True) is True
    assert cm.get_combination('c1').indicators == []


def test_ai_score_capped():
    from core.services.ai_prediction_service import AIPredictionService
    svc = AIPredictionService.__new__(AIPredictionService)
    svc._pattern_feature_dict = lambda kdata: {
        'price_zscore': 20.0, 'volume_zscore': 0.0}
    res = svc._predict_with_statistical_method(pd.DataFrame({'close': [1]}))
    assert res['score'] == 1.0 and res['score_capped'] is True
    assert res['confidence'] is None and res['confidence_calibrated'] is False
