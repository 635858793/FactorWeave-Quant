"""iter76: strategies信号契约/AutoJIT裸名串扰/并行回测失败消失回归。"""
import numpy as np
import pandas as pd
import pytest


class _MD:
    def __init__(self, df, symbol='600519'):
        self._df = df
        self.symbol = symbol

    def to_dataframe(self):
        return self._df.copy()


def _df(**cols):
    idx = pd.date_range('2026-01-01', periods=30, freq='D')
    base = {'close': np.linspace(10, 11, 30), 'high': np.linspace(10.1, 11.1, 30),
            'low': np.linspace(9.9, 10.9, 30)}
    base.update(cols)
    return pd.DataFrame(base, index=idx)


def test_strategies_adj_missing_adj_close_sets_signal_error():
    from strategies.adj_vwap_strategies import AdjMomentumPlugin
    p = AdjMomentumPlugin()
    assert p.generate_signals(_MD(_df()), None) == []
    assert p.last_signal_error == 'missing_adj_close'


def test_strategies_adj_nan_momentum_sets_signal_error():
    from strategies.adj_vwap_strategies import AdjMomentumPlugin
    p = AdjMomentumPlugin()
    adj = np.linspace(10, 11, 30)
    adj[-1] = np.nan
    df = _df(adj_close=adj)
    sig = p.generate_signals(_MD(df), None)
    # 动量 NaN 不得冒充无信号: 要么无信号带故障标记, 要么不发 NaN 价信号
    if not sig:
        assert p.last_signal_error
    else:
        assert all(np.isfinite(s.price) for s in sig)


def test_strategies_vwap_missing_turnover_sets_signal_error():
    from strategies.adj_vwap_strategies import VWAPReversionPlugin
    p = VWAPReversionPlugin()
    df = _df(vwap=np.linspace(10, 11, 30))
    assert p.generate_signals(_MD(df), None) == []
    assert p.last_signal_error == 'missing_turnover_rate'


def test_strategies_vwap_nan_deviation_sets_signal_error():
    from strategies.adj_vwap_strategies import VWAPReversionPlugin
    p = VWAPReversionPlugin()
    vwap = np.linspace(10, 11, 30)
    vwap[-2] = np.nan
    df = _df(vwap=vwap, turnover_rate=np.ones(30))
    sig = p.generate_signals(_MD(df), None)
    if not sig:
        assert p.last_signal_error
    else:
        assert all(np.isfinite(s.price) and np.isfinite(s.strength) for s in sig)


def test_auto_jit_same_bare_name_no_crosstalk():
    from backtest.auto_jit_decorator import auto_jit, auto_jit_instance
    auto_jit_instance.disable_jit()
    try:
        @auto_jit(name='iter76_dup')
        def f1(x):
            return x + 1

        @auto_jit(name='iter76_dup')
        def f2(x):
            return x + 100

        # 先注册者不得执行后注册者的函数体
        assert f1(1) == 2
        assert f2(1) == 101
    finally:
        auto_jit_instance.enable_jit()


def test_parallel_backtest_failure_not_disappearing():
    from backtest.backtest_optimizer import ParallelBacktestEngine
    eng = ParallelBacktestEngine(max_workers=2)
    df = pd.DataFrame({'close': np.linspace(10, 11, 30)})

    def strat(data, **params):
        if params.get('boom'):
            raise RuntimeError('boom')
        data = data.copy()
        data['signal'] = 0
        return data

    results = eng.run_parallel_backtest(
        {'600519': df}, strat, [{'boom': False}, {'boom': True}],
        use_processes=False)
    assert len(results) == 2
    failed = [v for v in results.values() if v.get('status') == 'failed']
    assert len(failed) == 1 and 'boom' in failed[0]['error']
    assert failed[0]['result'] is None


def test_parallel_duplicate_params_failure_not_overwritten():
    from backtest.backtest_optimizer import ParallelBacktestEngine
    eng = ParallelBacktestEngine(max_workers=2)
    df = pd.DataFrame({'close': np.linspace(10, 11, 30)})
    calls = {'n': 0}

    def strat(data, **params):
        calls['n'] += 1
        if calls['n'] == 1:
            raise RuntimeError('first fails')
        data = data.copy(); data['signal'] = 0
        return data

    # 完全相同参数两份: 一成一败不得共键覆写
    results = eng.run_parallel_backtest(
        {'600519': df}, strat, [{'x': 1}, {'x': 1}], use_processes=False)
    assert len(results) == 2
    assert sum(1 for v in results.values() if v.get('status') == 'failed') == 1


def test_batch_empty_not_completed_and_avg_none():
    from backtest.backtest_optimizer import ProfessionalBacktestOptimizer
    opt = ProfessionalBacktestOptimizer()
    out = opt.run_batch_optimization({}, lambda d, **k: d, [{'x': 1}])
    assert out['status'] == 'no_data' and out['successful_runs'] == 0
    analysis = opt._analyze_batch_results(
        {'k': {'stock_code': '600519', 'params': {}, 'result': None,
               'status': 'failed', 'error': 'boom'}})
    assert analysis['avg_sharpe'] is None and analysis['avg_return'] is None
    assert analysis['best_performance'] is None


def test_plugins_insufficient_data_sets_signal_error():
    from plugins.strategies.adj_momentum_plugin import AdjMomentumPlugin
    p = AdjMomentumPlugin()
    df = pd.DataFrame({'adj_close': np.linspace(10, 11, 5)})
    assert p.generate_signals(df) == []
    assert p.last_signal_error == 'insufficient_data'


def test_system_optimizer_partial_and_zero_sample():
    from datetime import datetime
    from core.services.system_optimizer import OptimizationLevel, OptimizationResult
    r = OptimizationResult(start_time=datetime.now(), end_time=datetime.now(),
                           level=OptimizationLevel.LIGHT, errors=['x'])
    assert r.status == 'partial'
    assert r.success_rate is None
    r2 = OptimizationResult(start_time=datetime.now(), end_time=datetime.now(),
                            level=OptimizationLevel.LIGHT,
                            total_files_scanned=10, errors=['a'] * 20)
    assert r2.success_rate == 0.0


def test_container_shutdown_failure_retains_instance():
    from core.containers.unified_service_container import UnifiedServiceContainer

    class Bad:
        def dispose(self):
            raise RuntimeError('nope')

    class Good:
        disposed = False
        def dispose(self):
            self.disposed = True

    c = UnifiedServiceContainer()
    bad, good = Bad(), Good()
    c.register_instance(Bad, bad)
    c.register_instance(Good, good)
    assert c.shutdown_all_services() is False
    assert good.disposed
    assert c._instances.get(Bad) is bad  # 失败保留可重试
    assert Good not in c._instances


def test_duckdb_close_pools_failure_retained():
    from core.database.duckdb_manager import DuckDBConnectionManager
    mgr = DuckDBConnectionManager.__new__(DuckDBConnectionManager)
    import threading
    mgr._lock = threading.Lock()

    class BadPool:
        def close_all_connections(self):
            raise RuntimeError('busy')

    class GoodPool:
        def close_all_connections(self):
            pass

    mgr._pools = {'bad': BadPool(), 'good': GoodPool()}
    assert mgr.close_all_pools() is False
    assert 'bad' in mgr._pools and 'good' not in mgr._pools


def test_max_drawdown_empty_none_not_zero():
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    eng = UnifiedBacktestEngine.__new__(UnifiedBacktestEngine)
    assert eng._calculate_max_drawdown_from_equity(pd.Series([], dtype=float)) is None
    assert eng._calculate_max_drawdown_from_equity(
        pd.Series([np.nan, np.inf])) is None
    assert eng._calculate_max_drawdown_from_equity(
        pd.Series([100.0, 80.0])) == pytest.approx(0.2)


def test_db_health_failed_not_masked():
    from core.database_maintenance_engine import DatabaseMaintenanceEngine
    eng = DatabaseMaintenanceEngine.__new__(DatabaseMaintenanceEngine)
    out = eng._calculate_overall_health([
        {'performance_score': 100, 'issues': []},
        {'error': 'boom'},
    ])
    assert out['status'] != 'excellent'
    assert out['failed_count'] == 1 and out['database_count'] == 2
    assert out['score'] == 50.0


def test_health_summary_stale_not_healthy():
    from datetime import datetime, timedelta
    from core.services.service_health_monitor import (
        ServiceHealthMonitor, ServiceMetrics)
    mon = ServiceHealthMonitor.__new__(ServiceHealthMonitor)
    mon._check_interval = 30
    mon._monitoring_active = False
    mon._alerts = {}
    mon._service_metrics = {'svc': ServiceMetrics(
        service_name='svc', request_count=10, error_count=0,
        response_time_ms=10,
        timestamp=datetime.now() - timedelta(seconds=3600))}
    out = mon.get_health_summary()
    assert out['healthy_services'] == 0 and out['unknown_services'] == 1
