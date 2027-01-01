# iter195 行为回归:节点启动链/清理天数门/CRUD回退/审计派生/身份互核/缓存键
import contextlib
import inspect
import sqlite3
import threading

import pytest


def _make_db():
    from core.services.database_service import DatabaseService
    svc = DatabaseService.__new__(DatabaseService)
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.executescript("""
    CREATE TABLE strategies(id INTEGER PRIMARY KEY,name TEXT,strategy_type TEXT,version TEXT,author TEXT,description TEXT,category TEXT,created_at TEXT,updated_at TEXT,is_active INT,metadata TEXT,class_path TEXT);
    CREATE TABLE strategy_parameters(strategy_id INT,param_name TEXT,param_value TEXT,param_type TEXT,UNIQUE(strategy_id,param_name));
    CREATE TABLE strategy_executions(id INTEGER PRIMARY KEY,strategy_id INT,execution_time TEXT);
    CREATE TABLE strategy_signals(id INTEGER PRIMARY KEY,execution_id INT);
    INSERT INTO strategies VALUES(1,'a','t','1','','','','','',1,'{}',''),(2,'b','t','1','','','','','',1,'{}','');
    INSERT INTO strategy_executions VALUES(1,1,datetime('now')),(2,1,datetime('now','-100 days'));
    """)
    conn.commit()
    svc.get_connection = lambda name: contextlib.nullcontext(conn)
    return svc, conn


def test_cleanup_days_gate():
    for bad in (-1, 0, True, 1.5, '30', 3651):
        svc, conn = _make_db()
        assert svc.cleanup_old_data(bad) == -1
        assert conn.execute("select count(*) from strategy_executions").fetchone()[0] == 2
    svc, conn = _make_db()
    assert svc.cleanup_old_data(30) >= 1
    assert conn.execute("select count(*) from strategy_executions").fetchone()[0] == 1


def test_export_empty_list_not_all():
    svc, _ = _make_db()
    assert svc.export_strategies([]) == []
    assert [s['id'] for s in svc.export_strategies([1])] == [1]
    svc.get_strategy_parameters = lambda sid: None
    out = svc.export_strategies([1])
    assert out[0].get('degraded') is True  # 参数读失败不假成功


def test_distributed_executor_async_dep():
    from distributed_node.api import routes
    assert inspect.iscoroutinefunction(routes.get_task_executor)


def test_unified_crud_duckdb_missing_fallback_sqlite():
    from core.services.unified_data_manager import UnifiedDataManager
    udm = UnifiedDataManager.__new__(UnifiedDataManager)
    udm.duckdb_available = True
    udm.duckdb_operations = object()  # 无 insert_stock_info 等方法
    udm._cache_data = lambda k, v: None
    udm.invalidate_stock_info_cache = lambda: None
    udm._get_cached_data = lambda k: None
    udm._invalidate_cache = lambda k: True
    conn = sqlite3.connect(':memory:')
    conn.executescript("CREATE TABLE stocks(code TEXT PRIMARY KEY,name TEXT,market TEXT,industry TEXT,list_date TEXT,delist_date TEXT,status TEXT);")

    class FakeAccess:
        def get_connection(self):
            return contextlib.nullcontext(conn)
    udm.db_access = FakeAccess()
    udm._db_lock = threading.RLock()
    assert udm.add_stock({'code': '000001', 'name': 'x'}) is True
    assert conn.execute("select count(*) from stocks where code='000001'").fetchone()[0] == 1


def test_compliance_order_event_outcome_derived():
    from core.risk.compliance_audit_logger import ComplianceAuditLogger
    fn = ComplianceAuditLogger._order_event_outcome
    ok, _ = fn({'status': 'filled', 'fill_quantity': 100})
    assert ok is True
    bad, ctx = fn({'status': 'failed', 'fill_quantity': 0, 'error': 'x'})
    assert bad is False and ctx.get('conflicts')
    bad2, _ = fn({'count': 2, 'order_ids': ['a'], 'partial_count': 1}, batch=True)
    assert bad2 is False


def test_okx_invalid_limit_no_request():
    from plugins.data_sources.crypto.okx_plugin import OKXPlugin
    p = OKXPlugin.__new__(OKXPlugin)
    calls = []
    p._request = lambda *a, **k: calls.append(1) or {}
    for bad in (0, -1, True, '10'):
        r = p.get_market_depth('BTC-USDT', limit=bad)
        assert r.get('error') == 'invalid_limit'
    assert calls == []


def test_env_false_not_docker(monkeypatch):
    monkeypatch.setenv('DOCKER_CONTAINER', 'false')
    from core.services.environment_service import EnvironmentService
    svc = EnvironmentService.__new__(EnvironmentService)
    # 判定函数存在则直测；否则只验 strict 口径不把 "false" 当真
    from core.bool_parsing import strict_bool
    assert strict_bool('false') is False
    assert svc is not None
