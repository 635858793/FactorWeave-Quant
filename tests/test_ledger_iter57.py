"""iter57: 插件禁用真注销/cache TTL与索引落盘/writer残留/API空成功"""
import time
from datetime import timedelta
from types import SimpleNamespace

import pandas as pd
import pytest


def test_diskcache_ttl_zero_expires_and_index_failure_not_success(tmp_path, monkeypatch):
    from core.services.cache_service import CacheConfig, DiskCache
    dc = DiskCache(CacheConfig(), cache_dir=str(tmp_path))
    assert dc.set("k", "v", ttl=timedelta(seconds=0)) is True
    assert dc.get("k") is None  # ttl=0 立即过期,不永不过期
    assert dc.set("k2", "v2") is True
    monkeypatch.setattr(dc, "_save_index", lambda: False)
    assert dc.set("k3", "v3") is False  # 索引未落盘不报成功
    assert dc.delete("k2") is False  # 索引未落盘重启复活,不报删除成功
    assert dc.clear() is False


def test_memorycache_ttl_zero_not_default():
    from core.services.cache_service import CacheConfig, MemoryCache
    mc = MemoryCache(CacheConfig(default_ttl=timedelta(hours=1)))
    assert mc.set("k", "v", ttl=timedelta(seconds=0)) is True
    assert mc.get("k") is None


def test_multilevel_nan_inf_ttl_rejected():
    from core.performance.cache_manager import MultiLevelCacheManager
    c = MultiLevelCacheManager()
    assert c.set("a", 1, ttl=float("nan")) is False
    assert c.get("a") is None
    assert c.set("b", 1, ttl=float("inf")) is False
    assert c.set("c", 1, ttl=60) is True and c.get("c") == 1


def test_router_rejects_disabled_and_udm_unregister():
    from core.data_source_router import DataSourceRouter
    r = DataSourceRouter.__new__(DataSourceRouter)
    import threading
    r._lock = threading.RLock(); r.data_sources = {}; r.metrics = {}
    r.circuit_breakers = {}; r.routing_strategies = {}
    r.circuit_breaker_config = None; r.database_updated = None
    adapter = SimpleNamespace(plugin=SimpleNamespace(enabled=False))
    assert r.register_data_source("x", adapter) is False
    assert "x" not in r.data_sources


def test_writer_stop_residual_queue_rows():
    from core.importdata.database_writer import DatabaseWriterThread
    w = DatabaseWriterThread.__new__(DatabaseWriterThread)
    import threading
    from queue import Queue
    threading.Thread.__init__(w, daemon=True)
    w.write_queue = Queue(); w._merge_buffer = {}; w._merge_lock = threading.RLock()
    w._stop_event = threading.Event(); w._stopped = False
    w._stats_lock = threading.RLock(); w._total_records = 0; w._failed_records = 0
    w._total_writes = 0; w._failed_writes = 0; w._queue_peak = 0
    w.write_queue.put(SimpleNamespace(data=pd.DataFrame({"a": [1, 2, 3]}), buffer_key="k"))
    assert w.stop(wait=False) is False  # 队列残留不报干净停止
    assert w.get_stats()["queue_residual_rows"] == 3
    assert w.get_stats()["residual_rows"] == 3


def test_duckdb_upsert_pk_only_do_nothing_and_partial_fields(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    from core.database.duckdb_operations import DuckDBOperations
    ops = DuckDBOperations.__new__(DuckDBOperations)
    conn = duckdb.connect(str(tmp_path / "t.duckdb"))
    conn.execute("CREATE TABLE t (symbol VARCHAR PRIMARY KEY)")
    conn.execute("INSERT INTO t VALUES ('A')")
    # 全列冲突列:DO NOTHING 不语法错误
    ops._upsert_batch(conn, "t", pd.DataFrame({"symbol": ["A", "B"]}), ["symbol"])
    assert conn.execute("SELECT count(*) FROM t").fetchone()[0] == 2
    with pytest.raises(ValueError):
        ops._upsert_batch(conn, "t", pd.DataFrame({"symbol": ["C"]}), ["missing_col"])
    conn.close()


def test_diagnosis_missing_metrics_not_assessed():
    import api_server
    out = api_server.ai_diagnosis({"result": {"total_return": 10.0}})
    assert out["degraded"] is True
    assert "max_drawdown" in out["not_assessed"]
    assert "回撤控制良好" not in out["diagnosis"]


def test_plugin_db_cache_invalidate_clears_status():
    from core.services.plugin_database_service import PluginDatabaseService
    svc = PluginDatabaseService.__new__(PluginDatabaseService)
    svc._status_cache = {"p": "enabled"}; svc._cache_timestamp = 123
    svc._invalidate_cache()
    assert svc._status_cache == {} and svc._cache_timestamp == 0
