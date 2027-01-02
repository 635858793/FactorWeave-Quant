import math, types
import numpy as np
import pandas as pd
import pytest


def test_health_nan_not_healthy():
    from core.services.fault_tolerance_manager import HealthMonitor, HealthMetrics, HealthStatus
    h = HealthMonitor()
    m = HealthMetrics(cpu_usage=float('nan'), memory_usage=float('nan'),
                      disk_usage=float('nan'), network_latency=float('nan'),
                      error_rate=float('nan'), response_time=float('nan'))
    assert h._evaluate_health_status(m) == HealthStatus.UNKNOWN
    h.update_health_metrics('n1', m)
    assert h.get_node_health_trend('unknown-node')['status'] == 'no_data'
    assert 'unknown-node' not in h.health_history


def test_health_monitor_start_receipt():
    from core.services.fault_tolerance_manager import HealthMonitor
    h = HealthMonitor(check_interval=60)
    assert h.start_monitoring() is True
    assert h.start_monitoring() is True
    assert h.stop_monitoring() is True
    h.dispose()
    assert h.start_monitoring() is False


def test_quality_accuracy_inf_and_timeliness_grouping():
    from core.risk.data_quality_monitor import DataQualityMonitor
    q = DataQualityMonitor.__new__(DataQualityMonitor)
    df = pd.DataFrame({'open':[1.0],'high':[float('inf')],'low':[0.5],'close':[1.0]})
    assert q._assess_kline_accuracy(df) == 0.0
    df2 = pd.DataFrame({'open':[0.0],'high':[0.0],'low':[0.0],'close':[0.0]})
    assert q._assess_kline_accuracy(df2) == 0.0  # 不为负
    now = pd.Timestamp.now()
    df3 = pd.DataFrame({'symbol':['A','B'],
                        'datetime':[now, now - pd.Timedelta(days=365)]})
    q.thresholds = types.SimpleNamespace(timeliness_critical=600)
    assert q._assess_timeliness(df3, {}) == 0.0  # 陈旧标的不被新鲜掩盖


def test_risk_metrics_inf_to_none():
    from core.risk_metrics import summarize_returns
    out = summarize_returns([0.01, 0.02, 0.015])
    assert out['sortino_ratio'] is None or math.isfinite(out['sortino_ratio'])
    # iter206: assessed/degraded 口径统一,扩展指标缺失时 assessed=False,
    # 核心可读由 core_assessed/partially_assessed 披露
    assert out['assessed'] is False and out['degraded'] is True
    assert out['core_assessed'] is True and out['sample_size'] == 3
    assert summarize_returns([])['assessed'] is False


def test_halt_invalid_duration_fail_closed():
    from core.trading.order_executor import OrderExecutor
    e = OrderExecutor.__new__(OrderExecutor)
    e._halted = False; e._halt_until = None
    e.halt_trading('test', duration_minutes='false')
    assert e.is_halted() is True and e._halt_until is None
    e.resume_trading()
    e.halt_trading('test', duration_minutes=0)
    assert e.is_halted() is True and e._halt_until is None


def test_miniqmt_positions_false_not_empty():
    from core.trading.interfaces.miniqmt_trading_interface import MiniQMTTradingInterface
    i = MiniQMTTradingInterface.__new__(MiniQMTTradingInterface)
    i.bound_account_id = 'a1'; i._logged_in = True
    i.config = types.SimpleNamespace(account_id='a1')
    i._stock_account = lambda: object()
    i._trader = types.SimpleNamespace(query_stock_positions=lambda account: False)
    assert i.query_positions('a1') is None
    i._trader = types.SimpleNamespace(query_stock_positions=lambda account: [])
    assert i.query_positions('a1') == []
    i._trader = types.SimpleNamespace(
        query_stock_asset=lambda account: {'total_asset': float('nan'), 'cash': 1.0})
    assert 'error' in i.query_fund_info('a1')


def test_task_scheduler_string_false_and_empty():
    from core.services.task_scheduler import TaskScheduler
    s = TaskScheduler.__new__(TaskScheduler)
    s.task_executors = {'f': lambda d: {'success': 'false'}}
    task = types.SimpleNamespace(task_function='f', task_data={})
    assert s._run_task_function(task)[0] is False
    s.task_executors = {'f': lambda d: []}
    assert s._run_task_function(task)[0] is False
    s.task_executors = {'f': lambda d: {'success': True}}
    assert s._run_task_function(task)[0] is True


def test_latest_price_nat_rejected():
    from core.data.repository import KlineRepository
    r = KlineRepository.__new__(KlineRepository)
    r.is_connected = lambda: True
    df = pd.DataFrame({'close':[10.0], 'datetime':[pd.NaT]})
    r.get_kline_data = lambda params: types.SimpleNamespace(data=df)
    assert r.get_latest_price('600519') is None
    assert r.last_latest_price_error == 'invalid_date'


def test_portfolio_budget_rejects_union_blowup():
    from backtest.unified_backtest_engine import PortfolioBacktestEngine
    eng = PortfolioBacktestEngine()
    idx1 = pd.date_range('2020-01-01', periods=5000, freq='D')
    idx2 = pd.date_range('2030-01-01', periods=5000, freq='D')
    mk = lambda idx: pd.DataFrame({c:[1.0]*len(idx) for c in
        ('open','high','low','close','volume','amount','x','y','z','w')}, index=idx)
    data = {f'S{i}': mk(idx1 if i % 2 == 0 else idx2) for i in range(500)}
    weights = {k: 0.002 for k in data}
    with pytest.raises(ValueError, match='物化超预算'):
        eng.run_portfolio_backtest(data, weights)


def test_order_cache_stale_snapshot_rejected():
    from core.trading.order_cache import OrderCache
    from datetime import datetime, timedelta
    now = datetime.now()
    old = types.SimpleNamespace(order_status='submitted', filled_quantity=0,
        order_quantity=100, order_price=10.0, filled_price=None,
        stock_code='600519', account_id='a1', metadata={},
        update_time=now - timedelta(hours=1))
    new = types.SimpleNamespace(**{**old.__dict__, 'update_time': now})
    assert OrderCache._accepts(new, old) is False
    assert OrderCache._accepts(old, new) is True
