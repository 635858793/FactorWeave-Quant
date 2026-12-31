import sqlite3, types
import numpy as np
import pandas as pd
import pytest


def test_duckdb_cap_not_bypassed_by_fallback():
    duckdb = pytest.importorskip('duckdb')
    from core.services.database_service import DatabaseConnection, DatabaseType
    conn = DatabaseConnection.__new__(DatabaseConnection)
    conn.db_type = DatabaseType.DUCKDB
    conn.connection = duckdb.connect(':memory:')
    conn.last_used = None; conn.query_count = 0
    conn.connection.execute("CREATE TABLE t AS SELECT range AS x FROM range(10)")
    assert len(conn.execute("SELECT x FROM t", max_rows=20)) == 10
    with pytest.raises(ValueError):
        conn.execute("SELECT x FROM t", max_rows=5)


def test_fault_tolerance_dispose_no_revival():
    from core.services.fault_tolerance_manager import FaultToleranceManager
    m = FaultToleranceManager(check_interval=60)
    m.start()
    assert m.enabled
    assert m.dispose() is True
    m.start()  # dispose后拒绝复活
    assert not m.enabled
    assert not m.health_monitor.monitoring_active
    assert m.dispose() is True


def test_quality_empty_report_not_success():
    from core.services.quality_report_generator import QualityReportGenerator
    g = QualityReportGenerator.__new__(QualityReportGenerator)
    cfg = types.SimpleNamespace(
        format=types.SimpleNamespace(value='json'),
        report_type=types.SimpleNamespace(value='daily'))
    r = g._generate_empty_report(cfg)
    assert r['success'] is False and r['empty'] is True and r['degraded'] is True


def test_attrs_complete_string_false_not_cacheable():
    from core.cache_freshness import attrs_cacheable
    assert attrs_cacheable({'complete': 'false'}) is False
    assert attrs_cacheable({'complete': False}) is False
    assert attrs_cacheable({'complete': True}) is True
    assert attrs_cacheable({}) is True


def test_claim_identity_cas_rejects_hijack():
    from core.trading.order_repository import OrderRepository
    from core.trading.order_models import Order, AssetType, OrderType, OrderCategory, OrderStatus
    from datetime import datetime
    repo = OrderRepository.__new__(OrderRepository)
    repo.cache = types.SimpleNamespace(update=lambda o: None)
    repo._get_database_pool_name = lambda at: 'p'
    db = sqlite3.connect(':memory:')
    db.execute("""CREATE TABLE orders(order_id TEXT, order_status TEXT, update_time TEXT,
        metadata TEXT, tags TEXT, account_id TEXT, user_id TEXT, stock_code TEXT,
        strategy_id TEXT, asset_type TEXT, order_type TEXT, order_category TEXT,
        order_quantity INT, order_price REAL)""")
    db.execute("INSERT INTO orders VALUES('o1','pending','2026-01-01','{}','[]','a1','u1','600519','s1','stock_a','buy','limit',100,10.0)")
    db.commit()
    class FakeDB:
        def execute_query(self, sql, params, pool_name=None):
            cur = db.execute(sql, params); db.commit(); return cur.rowcount
    repo.service_container = types.SimpleNamespace(resolve=lambda cls: FakeDB())
    repo._affected_rows = lambda r: r
    base = dict(order_id='o1', strategy_id='s1', asset_type=AssetType.STOCK_A,
                stock_code='600519', order_type=OrderType.BUY,
                order_category=OrderCategory.LIMIT, order_price=10.0,
                order_quantity=100, user_id='u1', account_id='a1', order_status=OrderStatus.PENDING, create_time=datetime.now(), update_time=datetime.now())
    hijack = Order(**{**base, 'account_id': 'evil', 'stock_code': '000001'})
    assert repo.claim_order_submitted(hijack) is False
    assert db.execute("SELECT order_status, account_id FROM orders").fetchone() == ('pending', 'a1')
    assert repo.claim_order_submitted(Order(**base)) is True
    assert db.execute("SELECT order_status FROM orders").fetchone()[0] == 'submitted'


def test_trading_service_live_rejects_local_fill():
    from core.services.trading_service import TradingService
    from core.trading.trading_mode import TradingMode, ModeContext
    s = TradingService.__new__(TradingService)
    s._current_mode_context = ModeContext(mode=TradingMode.LIVE)
    s._orders = {}
    ok, msg = s.create_order(symbol='600519', symbol_name='x',
                             order_type=types.SimpleNamespace(),
                             side=types.SimpleNamespace(), quantity=100)
    assert ok is False and '模拟盘' in msg
    from decimal import Decimal
    ok2, msg2 = s.execute_order('o1', Decimal('10'))
    assert ok2 is False and '模拟盘' in msg2


def test_miniqmt_cancel_snapshot_failure_rejected():
    from core.trading.interfaces.miniqmt_trading_interface import MiniQMTTradingInterface
    from core.trading.trading_types import ExecutionStatus
    i = MiniQMTTradingInterface.__new__(MiniQMTTradingInterface)
    i._logged_in = True
    i._orders = {}
    i.config = types.SimpleNamespace(account_id='acc1')
    i.logger = types.SimpleNamespace(info=lambda *a, **k: None, error=lambda *a, **k: None, warning=lambda *a, **k: None)
    def boom(max_age=2.0):
        raise RuntimeError('snapshot down')
    i._query_orders_cached = boom
    called = []
    i._trader = types.SimpleNamespace(cancel_order_stock=lambda **k: called.append(k) or 0)
    i._stock_account = lambda: object()
    r = i.cancel_order('local1', exchange_order_id=12345)
    assert r.status == ExecutionStatus.FAILED and not called


def test_panel_empty_performance_nan_not_zero():
    from backtest.panel_engine import PanelResult
    r = PanelResult.__new__(PanelResult)
    r.equity = np.zeros((0, 2)); r.codes = ['a', 'b']; r.trade_count = np.zeros(2)
    p = r.performance(100000.0)
    assert np.isnan(p['total_return']).all() and p['assessed'] is False


def test_tencent_empty_marked(monkeypatch):
    from plugins.data_sources.stock.tencent_plugin import TencentIntradayProvider
    import plugins.data_sources.stock.tencent_plugin as tp
    monkeypatch.setattr(tp.requests, 'get', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('down')))
    df = TencentIntradayProvider.fetch_intraday('600519')
    assert df.empty and df.attrs.get('error') and df.attrs.get('degraded')
