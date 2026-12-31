"""迭代108回归: 账户关停终态闸/仓储分页拉全/订单终态复活/告警假健康/
分析单次取数/残仓意图/胜率切片合并/分布式健康缓存串号/模板假健康/
未评估假零。GUI仅py_compile未真跑。"""
from types import SimpleNamespace

import pytest


def test_account_manager_shutdown_gates_writes():
    from core.trading.account_manager import AccountManager
    m = AccountManager.__new__(AccountManager)
    m._shutdown = True
    assert m.freeze_cash('a1', 100.0) is False
    assert m.unfreeze_cash('a1', 100.0) is False
    assert m.settle_frozen_cash('a1', 100.0, 90.0) is False
    assert m.update_available_balance('a1', 10.0) is False
    assert m.delete_position('p1') is False
    assert m.create_account(SimpleNamespace(account_id='a1')) is False
    assert m.delete_account('a1') is False
    assert m.refresh_accounts() is False
    assert m.sync_account_positions('a1') is False
    assert m.start_account_monitoring('a1') is False
    assert m.save_accounts([SimpleNamespace(account_id='a1')]) == {'a1': False}
    assert m.sync_all_from_database()['accounts'] == -1
    assert m.force_sync_all_positions() == {}


def test_repository_fetch_all_paged_no_silent_truncation():
    from core.trading.account_repository import AccountRepository
    repo = AccountRepository.__new__(AccountRepository)

    class FakeDB:
        def __init__(self, total):
            self.total = total
            self.calls = 0

        def fetch_all(self, sql, params=None, pool_name=None):
            self.calls += 1
            import re
            limit = int(re.search(r'LIMIT (\d+)', sql).group(1))
            offset = int(re.search(r'OFFSET (\d+)', sql).group(1))
            return [{'i': i} for i in range(offset, min(offset + limit, self.total))]

    rows = repo._fetch_all_paged(FakeDB(2500), "SELECT * FROM t ORDER BY id", {})
    assert len(rows) == 2500
    with pytest.raises(RuntimeError):
        repo._fetch_all_paged(FakeDB(300000), "SELECT * FROM t ORDER BY id", {}, cap=200000)


def test_order_service_delete_disposed_gate():
    from core.trading.order_service import OrderService
    svc = OrderService.__new__(OrderService)
    svc._disposed = True
    svc.last_query_error = None
    assert svc.delete_order('o1') is False
    assert svc.last_query_error == 'disposed'


def test_order_monitor_update_config_no_fake_start():
    from core.trading.order_monitor import OrderMonitor
    mon = OrderMonitor.__new__(OrderMonitor)
    mon._disposed = True
    mon._config = {}
    mon._monitoring_enabled = False
    assert mon.update_config({'monitoring_enabled': True}) is False
    assert mon._monitoring_enabled is False


def test_order_monitor_quantity_db_failure_not_healthy():
    from core.trading.order_monitor import OrderMonitor
    mon = OrderMonitor.__new__(OrderMonitor)
    mon._config = {'alert_threshold': {'pending_orders': 10, 'rejected_orders': 10}}
    mon.last_check_error = None

    def boom(query, raise_on_error=False):
        assert raise_on_error is True
        raise RuntimeError('db down')

    mon.repository = SimpleNamespace(query_orders=boom)
    with pytest.raises(RuntimeError):
        mon._check_order_quantity()
    assert str(mon.last_check_error).startswith('quantity_check_failed')


def test_analyzer_comprehensive_single_fetch():
    from core.trading.order_analyzer import OrderAnalyzer, AnalysisPeriod
    from datetime import datetime, timedelta
    an = OrderAnalyzer.__new__(OrderAnalyzer)
    calls = {'n': 0}

    def fake_query(start=None, end=None, **kw):
        calls['n'] += 1
        return []

    an._query_orders_paged = fake_query
    an._get_period_range = lambda p: (datetime.now() - timedelta(days=1), datetime.now())
    report = an.generate_comprehensive_report(AnalysisPeriod.DAY)
    assert report['success'] is True
    assert calls['n'] == 1


def test_win_rate_merges_partial_slices():
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    eng = UnifiedBacktestEngine.__new__(UnifiedBacktestEngine)
    eng.results = None
    eng.trades = [
        # 一笔交易切三片: +30 +30 -10 = +50 赢一笔
        {'entry_date': '2026-01-01', 'entry_price': 10.0, 'position': 1,
         'exit_date': '2026-01-02', 'trade_profit': 30.0, 'partial_close': True},
        {'entry_date': '2026-01-01', 'entry_price': 10.0, 'position': 1,
         'exit_date': '2026-01-03', 'trade_profit': 30.0, 'partial_close': True},
        {'entry_date': '2026-01-01', 'entry_price': 10.0, 'position': 1,
         'exit_date': '2026-01-04', 'trade_profit': -10.0},
        # 另一笔亏损
        {'entry_date': '2026-02-01', 'entry_price': 20.0, 'position': 1,
         'exit_date': '2026-02-02', 'trade_profit': -5.0},
        # 未平仓不计
        {'entry_date': '2026-03-01', 'entry_price': 30.0, 'position': 1,
         'trade_profit': 999.0},
    ]
    stats = eng._calculate_trade_statistics()
    assert stats['win_rate'] == 0.5


def test_bridge_health_cache_endpoint_key_and_invalidate():
    from core.services.distributed_http_bridge import DistributedHTTPBridge
    bridge = DistributedHTTPBridge.__new__(DistributedHTTPBridge)
    bridge.available_nodes = {}
    bridge.node_health_cache = {'n1@10.0.0.1:8000': object(), 'n2@10.0.0.2:8000': object()}
    bridge._health_fetched_at = {'n1@10.0.0.1:8000': 0.0, 'n2@10.0.0.2:8000': 0.0}
    bridge.add_node('n1', '10.0.0.9', 9000)
    assert 'n1@10.0.0.1:8000' not in bridge.node_health_cache
    assert 'n2@10.0.0.2:8000' in bridge.node_health_cache
    bridge.remove_node('n2')
    assert bridge.node_health_cache == {}


def test_derivative_order_missing_multiplier_rejected():
    from core.trading.order_models import Order
    base = dict(order_id='o1', strategy_id='s1', asset_type='futures',
                stock_code='IF2601', order_type='buy', order_category='limit',
                order_price=4000.0, order_quantity=1, order_status='pending',
                create_time='2026-01-01T09:30:00', update_time='2026-01-01T09:30:00',
                user_id='u1', account_id='a1')
    with pytest.raises(ValueError):
        Order.from_dict(dict(base))
    ok = dict(base, contract_multiplier=300, margin_ratio=0.12)
    assert Order.from_dict(ok).contract_multiplier == 300


def test_execution_stats_unmeasured_none_not_zero():
    from db.models.performance_history_models import PerformanceHistoryManager
    mgr = PerformanceHistoryManager.__new__(PerformanceHistoryManager)
    rec = SimpleNamespace(latency_ms=0, slippage_pct=0, trading_cost_pct=0,
                          execution_quality_score=0, order_status='filled')
    mgr.get_execution_history = lambda *a, **k: [rec]
    stats = mgr.get_execution_statistics(days=30)
    assert stats['avg_latency'] is None
    assert stats['avg_slippage'] is None
    assert stats['avg_cost'] is None
    assert stats['fill_rate'] == 100.0


def test_lifecycle_shutdown_gate_and_recreate():
    from core.strategy.lifecycle_manager import (
        StrategyLifecycleManager, get_lifecycle_manager, initialize_lifecycle_manager)
    mgr = initialize_lifecycle_manager()
    assert mgr.shutdown() is True
    assert mgr.register_strategy_instance(SimpleNamespace(name='s1')) is False
    fresh = get_lifecycle_manager()
    assert fresh is not mgr
    assert getattr(fresh, '_shutdown', False) is False
