"""iter73: cron统一语义/TET熔断/告警热注册/推荐版本/API partial 回归。"""
from datetime import datetime, timedelta
from types import SimpleNamespace


def test_cron_or_semantics_and_full_coverage():
    from core.services import cron_match as c
    assert c.matches("0 9 1 * 1", datetime(2027, 1, 1, 9, 0))  # dom OR dow
    assert not c.matches("0 9 */1 * 1", datetime(2026, 12, 30, 9, 0))  # Wed
    assert c.matches("0 9 */2 * *", datetime(2027, 1, 1, 9, 0))
    assert not c.matches("0 9 */2 * *", datetime(2027, 1, 2, 9, 0))
    assert c.matches("2/20 9 * * *", datetime(2027, 1, 1, 9, 22))
    assert not c.is_valid("0 9 * * MON")
    assert c.has_match("0 9 29 2 *") and not c.has_match("0 9 31 2 *")
    assert c.next_time("0 9 29 2 *", datetime(2027, 1, 1)) == datetime(2028, 2, 29, 9, 0)


def test_cron_adjust_no_illegal_hour():
    from core.importdata.intelligent_config_manager import IntelligentConfigManager
    mgr = IntelligentConfigManager.__new__(IntelligentConfigManager)
    assert mgr._adjust_cron_schedule("0 18 * * 1-5", 30) == "30 18 * * 1-5"
    assert mgr._adjust_cron_schedule("45 23 * * *", 30) is None
    assert mgr._adjust_cron_schedule("*/15 9 * * *", 30) is None


def test_tet_circuit_breaker_not_bypassed():
    from core.tet_router_engine import TETRouterEngine
    eng = TETRouterEngine.__new__(TETRouterEngine)
    import threading
    eng._lock = threading.RLock()
    eng.registered_plugins = {}
    eng.plugin_health = {}
    eng.routing_decision_cache = {}
    eng.cache_ttl = 300
    eng._health_version = 0
    eng._config_version = 0
    eng.intelligent_routing_enabled = True
    eng.learning_rate = 0.1
    eng.circuit_breaker_thresholds = {'error_rate': 0.5, 'min_requests': 10,
                                      'timeout_seconds': 60, 'half_open_requests': 3,
                                      'recovery_threshold': 0.8}
    eng.plugin_performance_history = {}
    eng.plugin_load_balancing = {}
    eng.strategy_performance = {}
    eng._round_robin_index = 0
    eng.register_plugin('bad', object())
    eng.register_plugin('good', object())
    eng.plugin_health['bad']['circuit_breaker_until'] = datetime.now() + timedelta(seconds=60)
    ctx = SimpleNamespace(priority=50, quality_requirement=0.5, market=None)
    center = SimpleNamespace(plugin_metrics={}, plugin_capabilities={})
    assert eng.select_optimal_plugin(['bad', 'good'], ctx, center) == 'good'
    assert eng.select_optimal_plugin(['bad'], ctx, center) is None
    # 重注册不洗白熔断
    eng.register_plugin('bad', object())
    assert eng._is_circuit_breaker_open('bad')
    # 缓存键碰撞结构化 + 健康版本变化换键
    k1 = eng._generate_cache_key(['a_b', 'c'], ctx)
    k2 = eng._generate_cache_key(['a', 'b_c'], ctx)
    assert k1 != k2
    eng.update_plugin_health('good', True, 0.1)
    assert eng._generate_cache_key(['a_b', 'c'], ctx) != k1


def test_alert_register_dedup_and_reconcile():
    from core.services.external_alert_channels_service import ExternalAlertManager
    mgr = ExternalAlertManager.__new__(ExternalAlertManager)
    mgr._channels = []
    mgr._channel_configs = {}
    mgr._config_persistence = None
    ch = lambda name: SimpleNamespace(get_channel_name=lambda: name, is_available=lambda: True)
    assert mgr.register_channel(ch('邮件'))
    assert mgr.register_channel(ch('邮件'))
    assert len(mgr._channels) == 1


def test_recommendation_empty_model_not_trained(tmp_path):
    import pickle
    from core.services.smart_recommendation_engine import SmartRecommendationEngine
    eng = SmartRecommendationEngine.__new__(SmartRecommendationEngine)
    eng._model_trained = False
    eng._model_version = 0
    eng.recommendation_cache = {'k': [1]}
    eng.interactions = []
    p = tmp_path / 'm.pkl'
    with open(p, 'wb') as f:
        pickle.dump({'user_item_matrix': None}, f)
    assert eng.load_model(str(p)) is False
    assert eng._model_trained is False
    assert eng.save_model(str(tmp_path / 'x.pkl')) is False


def test_diskcache_clear_only_own_index(tmp_path):
    from core.services.cache_service import DiskCache, CacheConfig
    cfg = CacheConfig()
    a = DiskCache(cfg, str(tmp_path))
    b = DiskCache(cfg, str(tmp_path))
    assert a.set('k1', {'v': 1})
    assert b.set('k2', {'v': 2})
    # b 索引只有 k2(各自加载时点),clear 不删 a 的文件
    assert b.clear() is True
    assert a.get('k1') == {'v': 1}


def test_sql_classify_write_variants():
    from core.services.database_service import classify_sql
    assert classify_sql("--x\nINSERT INTO t VALUES(1)")[0]
    assert classify_sql("/*c*/ WITH a AS (SELECT 1) DELETE FROM t")[0]
    assert classify_sql("WITH a AS (DELETE FROM t RETURNING *) SELECT * FROM a") == (True, True, False)
    assert classify_sql("SELECT * INTO t2 FROM t")[0]
    assert classify_sql("PRAGMA journal_mode=WAL")[0]
    assert classify_sql("PRAGMA table_info(t)") == (False, True, False)
    assert classify_sql("SELECT random()") == (False, True, False)
    assert classify_sql("COPY t FROM 'x'")[0] and classify_sql("TRUNCATE t")[0]
    assert classify_sql("SELECT 'into'") == (False, True, True)
    assert classify_sql("WHATEVER x")[0]  # unknown fail-closed


def test_db_query_cache_generation_and_deepcopy():
    from core.services.database_service import DatabaseService
    import threading
    svc = DatabaseService.__new__(DatabaseService)
    svc._query_cache = {}; svc._cache_generation = {}; svc._query_lock = threading.RLock()
    svc._config = {"cache_ttl": 300}
    k = svc._generate_query_cache_key("SELECT ?", [1], "p")
    assert k != svc._generate_query_cache_key("SELECT ?", ["1"], "p")
    svc._update_query_cache(k, [], generation=0, pool_name="p")
    assert svc._get_from_query_cache(k) is None  # 空结果不入缓存
    svc._update_query_cache(k, [{"a": 1}], generation=0, pool_name="p")
    got = svc._get_from_query_cache(k); got[0]["a"] = 99
    assert svc._get_from_query_cache(k)[0]["a"] == 1  # deepcopy
    svc._invalidate_query_cache("p")
    assert svc._get_from_query_cache(k) is None
    svc._update_query_cache(k, [{"a": 2}], generation=0, pool_name="p")  # 旧代际回填拒绝
    assert svc._get_from_query_cache(k) is None


def test_cross_asset_cache_key_typed_and_empty_not_cached():
    from core.cross_asset_query_engine import CrossAssetQueryEngine, QueryResult
    import threading
    eng = CrossAssetQueryEngine.__new__(CrossAssetQueryEngine)
    eng._query_cache = {}; eng._engine_lock = threading.RLock(); eng._cache_ttl_seconds = 60
    r1 = SimpleNamespace(filters={'x': 1}, parallel_execution=True)
    r2 = SimpleNamespace(filters={'x': '1'}, parallel_execution=True)
    # _generate_cache_key 期望 dataclass;用 filters 差异经 norm 直接验证 via request-like dataclass
    from dataclasses import dataclass, field
    @dataclass
    class Req:
        filters: dict = field(default_factory=dict)
        parallel_execution: bool = True
    assert eng._generate_cache_key(Req({'x': 1})) != eng._generate_cache_key(Req({'x': '1'}))
    eng._cache_result('k', QueryResult(success=True, total_records=0))
    assert eng._get_cached_result('k') is None


def test_node_explicit_id_wins_over_file(tmp_path, monkeypatch):
    monkeypatch.delenv('NODE_ID', raising=False)
    monkeypatch.setenv('NODE_ID_FILE', str(tmp_path / 'node_id'))
    (tmp_path / 'node_id').write_text('file-id')
    from distributed_node.node_config import NodeConfig
    cfg = NodeConfig(node_id='explicit-id', data_dir=str(tmp_path))
    assert cfg.persist_node_id() == 'explicit-id'
    assert (tmp_path / 'node_id').read_text() == 'explicit-id'
    cfg2 = NodeConfig(data_dir=str(tmp_path))
    assert cfg2.persist_node_id() == 'explicit-id'  # 无显式时文件优先


def test_diskcache_cleanup_returns_actual(tmp_path, monkeypatch):
    from core.services.cache_service import DiskCache, CacheConfig
    from datetime import timedelta
    dc = DiskCache(CacheConfig(), str(tmp_path))
    assert dc.set('a', 1, ttl=timedelta(seconds=-1))
    assert dc.set('b', 2, ttl=timedelta(seconds=-1))
    orig = dc.delete
    monkeypatch.setattr(dc, 'delete', lambda k: False if k == 'a' else orig(k))
    assert dc.cleanup_expired() == 1
