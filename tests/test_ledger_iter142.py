"""迭代142 回归:缓存缩容/预算/命名空间/租户竞态/身份核对。"""
import math
import pytest


def test_memory_cache_nan_budget_rejected():
    from core.services.cache_service import CacheConfig, MemoryCache
    cfg = CacheConfig(max_size=10)
    cfg.max_memory_mb = float('nan')
    assert MemoryCache(cfg).set('k', 'v') is False


def test_cache_shrink_deducts_bytes_and_disk(tmp_path):
    from core.services.cache_service import CacheConfig, MemoryCache, DiskCache
    mc = MemoryCache(CacheConfig(max_size=10))
    for i in range(5):
        assert mc.set(f'k{i}', 'x' * 100)
    mc.config.max_size = 2
    # 通过服务层同款 delete 缩容,字节统计须同步扣减
    while len(mc._cache) > 2:
        assert mc.delete(next(iter(mc._cache)))
    assert mc.get_stats().total_size == sum(e.size for e in mc._cache.values())
    dc = DiskCache(CacheConfig(max_size=10), cache_dir=str(tmp_path))
    for i in range(4):
        assert dc.set(f'd{i}', {'v': i})
    dc.config.max_size = 1
    while len(dc._index) > 1:
        assert dc.delete(next(iter(dc._index)))
    assert len(dc._index) == 1


def test_disk_oversize_keeps_old_value(tmp_path):
    from core.services.cache_service import CacheConfig, DiskCache
    cfg = CacheConfig(max_size=10, max_memory_mb=1)
    dc = DiskCache(cfg, cache_dir=str(tmp_path))
    assert dc.set('k', {'v': 1})
    assert dc.set('k', 'x' * (2 * 1024 * 1024)) is False
    assert dc.get('k') == {'v': 1}


def test_negative_cache_huge_ttl_rejected():
    from core.services.negative_cache import NegativeCache
    nc = NegativeCache()
    nc.add('k', ttl=1e308)
    assert 'k' not in nc
    nc.add('k2', ttl=60)
    assert 'k2' in nc


def test_tenant_create_if_absent_no_rotate(tmp_path):
    from core.api_tenancy import TenantStore
    store = TenantStore(str(tmp_path / 't.db'))
    t1, raw1 = store.create_if_absent('acme', 'free')
    with pytest.raises(ValueError):
        store.create_if_absent('acme', 'free')
    # 第二个 store 实例(跨 worker)同样不得静默轮换
    store2 = TenantStore(str(tmp_path / 't.db'))
    with pytest.raises(ValueError):
        store2.create_if_absent('acme', 'free')
    assert store.authenticate(raw1) is not None


def test_unified_provider_reinit_clears_adapters():
    from unittest.mock import MagicMock
    from core.services.unified_cache_provider import UnifiedCacheProvider
    p = UnifiedCacheProvider.__new__(UnifiedCacheProvider)
    p._cache_service = MagicMock()
    p._adapters = {'smart_cache:x': object()}
    p._initialized = True
    new_svc = MagicMock()
    p.initialize(new_svc)
    assert p._adapters == {}
    assert p._cache_service is new_svc


def test_duckdb_limit_validation():
    from core.database.duckdb_operations import DuckDBOperations, QueryFilter
    ops = DuckDBOperations.__new__(DuckDBOperations)
    with pytest.raises(ValueError):
        ops._build_query_sql('t', QueryFilter(limit=-1))
    with pytest.raises(ValueError):
        ops._build_query_sql('t', QueryFilter(limit=True))
    sql, _ = ops._build_query_sql('t', QueryFilter(limit=10))
    assert 'LIMIT 10' in sql


def test_distributed_enqueue_no_loop_rejected():
    from distributed_node.task_executor import TaskExecutor, TaskType
    ex = TaskExecutor()
    with pytest.raises(RuntimeError):
        ex.enqueue_task('t1', TaskType.DATA_IMPORT, {})
    assert 't1' not in ex.queued_tasks


def test_compliance_retention_floor(tmp_path):
    from core.risk.compliance_audit_logger import ComplianceAuditLogger
    lg = ComplianceAuditLogger(db_path=str(tmp_path / 'a.db'))
    with pytest.raises(ValueError):
        lg.cleanup_old_records(older_than_days=0)


def test_registry_unregister_string_false_tombstones():
    from core.strategy.strategy_registry import StrategyRegistry
    reg = StrategyRegistry()
    reg._strategies['s1'] = object
    reg._metadata['s1'] = {}
    assert reg.unregister('s1', for_reload="false") is True
    assert 's1' in reg._tombstones


def test_validity_score_clamped():
    import pandas as pd
    from core.risk.data_quality_monitor import DataQualityMonitor
    df = pd.DataFrame({'open': [-1., -1], 'high': [-1., -1], 'low': [-1., -1],
                       'close': [-1., -1], 'volume': [-1., float('nan')]})
    score = DataQualityMonitor()._assess_validity(df, 'kline')
    assert 0.0 <= score <= 1.0


def test_benchmark_overflow_none():
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    r = ExecutionBenchmarks().calculate_implementation_shortfall(1.0, 1e308, 10**6)
    assert r['implementation_shortfall'] is None or r['shortfall_amount'] is None


def test_circuit_fake_record_no_consume():
    import threading
    from core.risk.enhanced_circuit_breaker import EnhancedCircuitBreaker, CircuitState
    cb = EnhancedCircuitBreaker('t')
    cb.state = CircuitState.HALF_OPEN
    cb.config.success_threshold = 1
    cb.config.half_open_max_calls = 3
    assert cb.can_execute() is True
    # 其他线程无预留 record 不得冒领关断
    t = threading.Thread(target=lambda: cb.record_success())
    t.start(); t.join()
    assert cb.state == CircuitState.HALF_OPEN
    cb.record_success()  # 本线程自己的预留
    assert cb.state == CircuitState.CLOSED
