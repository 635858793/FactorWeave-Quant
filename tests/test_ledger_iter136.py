import sys
import threading
import time
import types


def test_circuit_stale_inflight_no_close():
    from core.risk.enhanced_circuit_breaker import (
        EnhancedCircuitBreaker, CircuitBreakerConfig, CircuitState)
    cb = EnhancedCircuitBreaker('t136a', CircuitBreakerConfig(
        failure_threshold=2, success_threshold=1, timeout_seconds=0.01,
        minimum_calls=999))
    started, release = threading.Event(), threading.Event()
    def slow():
        started.set(); release.wait(5); return 1
    t = threading.Thread(target=lambda: cb.call(slow)); t.start()
    assert started.wait(5)
    for _ in range(2):
        try:
            cb.call(lambda: (_ for _ in ()).throw(RuntimeError('x')))
        except RuntimeError:
            pass
    assert cb.state == CircuitState.OPEN
    time.sleep(0.02)
    assert cb.can_execute() is True  # half-open probe reserved
    assert cb.state == CircuitState.HALF_OPEN
    release.set(); t.join(5)
    # stale closed-generation success must not close breaker nor steal probe
    assert cb.state == CircuitState.HALF_OPEN
    assert cb._half_open_reserved == 1


def test_circuit_manager_config_mismatch():
    from core.risk.enhanced_circuit_breaker import CircuitBreakerManager, CircuitBreakerConfig
    m = CircuitBreakerManager()
    m.get_or_create_circuit_breaker('a', CircuitBreakerConfig(failure_threshold=99))
    try:
        m.get_or_create_circuit_breaker('a', CircuitBreakerConfig(failure_threshold=1))
        raise AssertionError('should raise')
    except ValueError:
        pass


def test_engine_normalize_dict_key_types():
    from core.strategy.strategy_engine import StrategyEngine
    a = StrategyEngine._normalize_for_hash({1: 'a', '1': 'b'})
    b = StrategyEngine._normalize_for_hash({'1': 'b'})
    assert a != b


def test_engine_apply_params_unknown_rejected():
    from core.strategy.strategy_engine import StrategyEngine
    class S:
        parameters = {}
        def update_params(self, p):
            pass
    assert StrategyEngine._apply_params(S(), {'nope': 1}) == ['nope']


def test_cross_asset_validate_and_closed():
    from core.cross_asset_query_engine import (
        CrossAssetQueryEngine, CrossAssetQueryRequest, QueryType)
    from core.plugin_types import DataType
    for bad in (True, 1.9, '10', 10 ** 12):
        r = CrossAssetQueryRequest(query_type=QueryType.SINGLE_ASSET,
                                   data_type=list(DataType)[0], limit=bad)
        assert r.validate(), bad
    r = CrossAssetQueryRequest(query_type=QueryType.SINGLE_ASSET,
                               data_type=list(DataType)[0], offset=None)
    assert r.validate()
    r = CrossAssetQueryRequest(query_type=QueryType.SINGLE_ASSET,
                               data_type=list(DataType)[0], distinct='false',
                               parallel_execution='false')
    assert r.validate() == [] and r.distinct is False and r.parallel_execution is False
    e = CrossAssetQueryEngine.__new__(CrossAssetQueryEngine)
    e._closed = True
    res = e.execute_query(r)
    assert res.success is False and 'closed' in res.errors[0]


def test_cross_asset_all_missing_not_success():
    from core.cross_asset_query_engine import (
        CrossAssetQueryEngine, CrossAssetQueryRequest, QueryType)
    from core.plugin_types import DataType, AssetType
    e = CrossAssetQueryEngine.__new__(CrossAssetQueryEngine)
    e._closed = False; e._cache_hits = 0; e._cache_misses = 0
    e._query_cache = {}; e._cache_ttl_seconds = 300
    e._engine_lock = threading.RLock(); e._query_stats = {}
    e.asset_db_manager = types.SimpleNamespace(get_database_path=lambda a: None)
    e.asset_type_identifier = types.SimpleNamespace()
    r = CrossAssetQueryRequest(query_type=QueryType.SINGLE_ASSET,
                               data_type=list(DataType)[0],
                               asset_types=[AssetType.STOCK_A])
    res = e.execute_query(r)
    assert res.success is False and res.metadata.get('degraded') is True


def test_plugin_reload_bad_file_rollback_and_inactive(tmp_path, monkeypatch):
    from core.plugin_hot_reloader import PluginHotReloader, ReloadStatus
    mod = tmp_path / 'plug136.py'
    mod.write_text('class P:\n    V=1\n')
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop('plug136', None)
    r = PluginHotReloader(backup_dir=str(tmp_path / 'bk'))
    r.register_plugin('p136', 'plug136', 'P')
    assert r.reload_plugin('p136', force=True).status == ReloadStatus.SUCCESS
    assert r.get_plugin_info('p136').is_active is True
    # live-reference poison attempt on copy must not affect internal;
    # iter137: copy no longer exposes live instance at all
    info = r.get_plugin_info('p136'); info.is_active = False
    assert info.instance is None
    assert r.get_plugin_info('p136').is_active is True
    mod.write_text('class P:\n    V=2\nraise RuntimeError("bad")\n')
    res = r.reload_plugin('p136', force=True)
    assert res.status == ReloadStatus.FAILED
    # rollback restored loaded v1 source and reloaded it
    assert 'V=1' in mod.read_text()
    assert r.get_plugin_info('p136').is_active is True
    sys.modules.pop('plug136', None)


def test_strategy_reloader_unknown_no_lock_poison():
    from core.strategy.strategy_hot_reloader import StrategyHotReloader, ReloadStatus
    r = StrategyHotReloader()
    for i in range(5000):
        assert r.reload_strategy(f'ghost{i}').status == ReloadStatus.FAILED
    assert len(r._strategy_locks) == 0


def test_account_query_bad_limit():
    from core.trading.account_manager import AccountManager
    from core.trading.account_models import AccountQuery
    m = AccountManager.__new__(AccountManager)
    m._account_lock = threading.RLock(); m._accounts = {}; m.last_query_error = None
    assert m.query_accounts(AccountQuery(limit=1.5)) == []
    assert m.last_query_error
    assert m.query_accounts(AccountQuery(sort_by='nope')) == []
    assert m.last_query_error


def test_compliance_success_string_false():
    from core.risk.compliance_audit_logger import ComplianceAuditLogger
    seen = []
    obj = ComplianceAuditLogger.__new__(ComplianceAuditLogger)
    obj._log_record = lambda rec: seen.append(rec)
    ev = types.SimpleNamespace(alert={}, reduce_ratio=0.5, timestamp='')
    obj._on_risk_reduce_position(ev, success='false')
    assert seen[0].success is False


def test_quality_gate_nan_rejected():
    import pandas as pd
    from core.services.unified_data_manager import UnifiedDataManager
    m = UnifiedDataManager.__new__(UnifiedDataManager)
    m._read_quality_manager = types.SimpleNamespace(
        assess_quality=lambda *a, **k: {'quality_score': float('nan')})
    assert m._assess_kline_quality(pd.DataFrame({'close': [1]})) is None
    m._quality_score_cache = {}; m._quality_cache_lock = threading.Lock()
    m._set_quality_score_to_cache('600000', 'D', '', '2999-01-01', 99)
    assert m._quality_score_cache == {}
    m._set_quality_score_to_cache('600000', 'D', '', '', float('nan'))
    assert m._quality_score_cache == {}


def test_limit_validation_cluster():
    from core.limit_validation import validate_limit, validate_page
    for bad in (-1, True, 1.5, 'x', None, 10001):
        try:
            validate_limit(bad); raise AssertionError(bad)
        except ValueError:
            pass
    assert validate_limit(0) == 0
    try:
        validate_page(1, 0); raise AssertionError('page_size')
    except ValueError:
        pass
    from core.services.database_service import DatabaseService
    d = DatabaseService.__new__(DatabaseService)
    try:
        d.get_latest_selection_results('s', limit=-1); raise AssertionError('neg')
    except ValueError:
        pass
    try:
        d.get_selection_result_by_result_id('short'); raise AssertionError('id')
    except ValueError:
        pass


def test_alert_persistence_validation(tmp_path):
    from core.services.external_alert_config_persistence import ExternalAlertConfigPersistence
    p = ExternalAlertConfigPersistence(str(tmp_path))
    assert p.save_all_configs({}) is False
    assert p.save_channel_config('evil', {}) is False
    assert p.save_channel_config('email', 'notdict') is False
    assert p.save_channel_config('email', {'host': 'x'}) is True
    # corrupt main, newest backup corrupt, older good -> restore older
    import json
    (tmp_path / 'backups' / 'channel_configs_20260102.json').write_text('{bad')
    (tmp_path / 'backups' / 'channel_configs_20260101.json').write_text(
        json.dumps({'sms': {'k': 1}}))
    p.config_file.write_text('{bad')
    assert p.load_all_configs() == {'sms': {'k': 1}}


def test_bootstrap_class_set_per_container():
    from core.services.service_bootstrap import ServiceBootstrap
    class Svc:
        pass
    class FakeContainer:
        def __init__(self):
            self.reg = {}
        def is_registered(self, t):
            return t in self.reg
        def register(self, t, impl=None, scope=None, name=''):
            self.reg[t] = impl or t
    b1 = ServiceBootstrap.__new__(ServiceBootstrap)
    b1.service_container = FakeContainer(); b1._instance_registered_services = set()
    b1._duplicate_attempts = 0; b1.failed_services = []
    assert b1._safe_register_service(Svc) is True
    b2 = ServiceBootstrap.__new__(ServiceBootstrap)
    b2.service_container = FakeContainer(); b2._instance_registered_services = set()
    b2._duplicate_attempts = 0; b2.failed_services = []
    assert b2._safe_register_service(Svc) is True
    assert Svc in b2.service_container.reg


def test_realtime_specified_plugin_missing():
    import asyncio
    from core.services.enhanced_realtime_data_manager import EnhancedRealtimeDataManager
    from core.plugin_types import DataType, AssetType
    m = EnhancedRealtimeDataManager.__new__(EnhancedRealtimeDataManager)
    m.realtime_plugins = {'default_plugin': object()}
    m.uni_plugin_manager = None
    try:
        asyncio.run(m.subscribe_realtime_data(
            ['600000'], [DataType.TICK_DATA], AssetType.STOCK_A,
            source_plugin_id='missing'))
        raise AssertionError('should raise')
    except ValueError:
        pass
