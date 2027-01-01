"""iter199 A路审计命中行为回归:数值 + degraded/assessed 断言。"""
import math
import time
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest


def test_p1_risk_manager_identity_and_fraction_signal():
    from core.risk_manager import RiskManager
    r = RiskManager(); r.initialize()
    assert r.check_trade(0.001, 10, 100000, stock_code='600000.SH', amount=1000) is False
    assert r.check_trade(1, 10, 100000, stock_code='', amount=1000) is False
    assert r.check_trade(1, 10, 100000, stock_code=None, amount=1000) is False
    assert r.check_trade(True, 10, 100000, stock_code='600000.SH', amount=1000) is False
    assert r.check_trade('1', 10, 100000, stock_code='600000.SH', amount=1000) is False
    assert r.check_trade(1, 10, 100000, stock_code='600000.SH', amount=1000) is True
    assert r.check_trade(0, 10, 100000, stock_code='600000.SH') is True


def test_p1_signal_generator_none_signals_not_zero():
    from backtest.strategy.signal_generator import SignalGenerator
    g = SignalGenerator()
    g._registry = object()
    g._engine = SimpleNamespace(execute_strategy=lambda *a, **k: (
        None, {'success': True, 'status': 'completed', 'signals_count': 0}))
    k = pd.DataFrame({'code': '600000.SH', 'close': [10.0, 11.0]})
    with pytest.raises(RuntimeError):
        g.generate_signals(k, 'S')
    g._engine = SimpleNamespace(execute_strategy=lambda *a, **k: (
        [], {'success': True, 'status': 'completed', 'signals_count': 0}))
    out = g.generate_signals(k, 'S')
    assert out['signal'].tolist() == [0, 0]


def test_p2_risk_metrics_zero_variance_and_overflow():
    from core import risk_metrics as rm
    assert math.isnan(rm.sharpe_ratio([0.01] * 10))
    out = rm.summarize_returns([0.01] * 10)
    assert out['sharpe_ratio'] is None and out['assessed'] is False
    assert out['degraded'] is True and out['sortino_ratio'] is None
    assert rm.sharpe_ratio([1e200, 2e200] * 5) == pytest.approx(45.1796, rel=1e-4)
    assert math.isfinite(rm.volatility([1e200, 2e200] * 5))
    assert math.isnan(rm.total_return([1e200] * 3))
    big = rm.summarize_returns([1e200, 2e200] * 5)
    assert big['total_return'] is None and big['degraded'] is True
    assert big['assessed'] is False
    assert rm.max_drawdown_duration([]) is None
    with pytest.raises(ValueError):
        rm.var_cvar([0.01, -0.02], '0.95')


def test_p2_jit_length_bool_overflow():
    from backtest.jit_optimizer import (optimized_backtest_core,
        calculate_sharpe_ratio_jit, batch_calculate_metrics, moving_average_jit)
    with pytest.raises(ValueError):
        optimized_backtest_core(np.array([10., 10, 10]), np.array([1., 0]), 10000, 0.5)
    with pytest.raises(ValueError):
        optimized_backtest_core(np.array([True, True, True]),
                                np.array([1., 0, -1]), 10000, 0.5)
    pos, cap, _ = optimized_backtest_core(
        np.array([10., 11, 12]), np.array([1., 0, -1]), 10000, 0.5)
    assert len(pos) == 3 and np.isfinite(cap).all()
    assert calculate_sharpe_ratio_jit(np.array([1e200, 2e200] * 5)) == pytest.approx(45.1796, rel=1e-4)
    batch = batch_calculate_metrics(np.array([[0.01] * 10, [0.01, -0.02] * 5]))
    assert np.isnan(batch[0]).all() and np.isfinite(batch[1]).all()
    ma = moving_average_jit(np.array([10., -5, 10, 10, 10]), 3)
    assert np.isnan(ma[2]) and ma[-1] == 10.0


def test_p2_execution_benchmarks_identity_and_expected_bars():
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    b = ExecutionBenchmarks()
    now = datetime.now() - timedelta(days=2)
    df = pd.DataFrame({'code': [True] * 3,
                       'datetime': [now, now + timedelta(hours=1), now + timedelta(hours=2)],
                       'close': [10., 11, 12], 'volume': [100, 100, 100]})
    assert b.calculate_twap(df, now, now + timedelta(hours=2)) is None
    df['code'] = '600000.SH'
    assert b.calculate_twap(df, now, now + timedelta(hours=2), expected_bars=0.5) is None
    assert b.last_twap_degraded == 'invalid_expected_bars'
    assert b.calculate_twap(df, now, now + timedelta(hours=2), expected_bars=3) == pytest.approx(11.0)


def test_p2_real_time_monitor_receipt_and_store_error():
    from backtest.real_time_backtest_monitor import RealTimeBacktestMonitor
    m = RealTimeBacktestMonitor.__new__(RealTimeBacktestMonitor)
    df = pd.DataFrame({'returns': [0.01, -0.02] * 15, 'position': [1] * 30})
    assert m._calculate_real_time_metrics(
        {'success': False, 'backtest_result': df}, time.time()) is None
    r = m._calculate_real_time_metrics(
        {'success': True, 'degraded': True, 'backtest_result': df}, time.time())
    assert r is not None and r.degraded is True
    m.metrics_history = [r]; m.alerts_history = []
    m.is_monitoring = True; m.monitor_thread = SimpleNamespace(is_alive=lambda: True)
    m.update_interval = 1.0; m.monitoring_level = SimpleNamespace(value='real_time')
    m.last_store_error = 'disk full'; m.last_metrics_store_error = None
    m.last_alerts_store_error = None
    summary = m.get_monitoring_summary()
    assert summary['status'] == 'degraded' and summary['store_error'] == 'disk full'


def test_p2_risk_control_zero_stale_capacity_nan_account():
    from core.risk_control import RiskControlStrategy
    rc = RiskControlStrategy()
    assert rc.calculate_stop_loss('600000.SH', 100, 100,
        {'market_risk': {'volatility': 0, 'beta': 1}}) == pytest.approx(95.0)
    assert rc.degraded is True
    assert rc.calculate_stop_loss('600000.SH', 100, 100,
        {'symbol': '000001.SZ', 'market_risk': {'volatility': 0.02, 'beta': 1}}) == pytest.approx(95.0)
    assert rc.last_degraded == 'risk_metrics_symbol_mismatch'
    rc.calculate_stop_loss('600000.SH', 100, 100,
        {'timestamp': '2020-01-01', 'market_risk': {'volatility': 0.02, 'beta': 1}})
    assert rc.last_degraded == 'risk_metrics_stale'
    rc2 = RiskControlStrategy(); rc2.stop_loss_levels = {i: 1 for i in range(4096)}
    assert rc2.set_stop_loss_level('600000.SH', 100, 100, 95) is False
    assert len(rc2.stop_loss_levels) == 4096
    with pytest.raises(ValueError):
        rc._level_key('600000.SH', 100, float('nan'), 100)


def test_p2_position_duplicate_and_money_equity_cap_close():
    from core.position_manager import PositionManager
    from core.trading_engine import Position, PositionType
    pm = PositionManager.__new__(PositionManager)
    p = Position(symbol='600000', quantity=100, avg_price=9, current_price=10,
                 position_type=PositionType.LONG)
    assert pm.calculate_exposure([p, p])['assessed'] is False
    assert pm.calculate_exposure([p])['net'] == 1000
    from core.money_manager import EnhancedMoneyManager
    mm = EnhancedMoneyManager()
    qty = mm.calculate_position_size(None, 10, 9, 1000000,
                                     {'equity': 10000, 'positions': {}})
    assert qty * 10 <= 10000  # 现金>>权益按权益预算
    mm.close()
    assert mm.calculate_position_size(None, 10, 9, 100000) == 0


def test_p2_signal_cumulative_stop_cooldown_and_regime_freshness():
    from signals.signal_generation import optimize_signal_generation
    close = 100 * (0.99 ** np.arange(30))
    df = pd.DataFrame({'buy_prob': 0.9, 'sell_prob': 0.05, 'hold_prob': 0.05,
                       'position': 1, 'close': close})
    out = optimize_signal_generation(df)
    sig = out['final_signal'].tolist()
    assert -1 in sig[:10]  # 慢跌累计>5%止损,非单日
    stop_bar = sig.index(-1)
    assert sig[stop_bar + 1:stop_bar + 6] == [0] * 5  # 冷却不重入
    assert out.attrs['stop_loss_events'][0]['reason'] == 'cumulative_drawdown'
    from signals.market_regime import detect_market_regime
    old = pd.DataFrame({'date': pd.date_range('2020-01-01', periods=250),
                        'close': np.linspace(10, 20, 250)})
    r = detect_market_regime(old, window=50, regime_window=5)
    assert r.attrs['degraded'] == 'stale_data' and r.attrs['as_of']
    empty = detect_market_regime(pd.DataFrame({'close': pd.Series([], dtype=float)}), window=5)
    assert empty.attrs['degraded'] == 'empty_input' and empty.attrs['assessed'] is False


def test_p2_base_strategy_tz_identity_date_only():
    from core.strategy.base_strategy import BaseStrategy
    class S(BaseStrategy):
        def generate_signals(self, data):
            return []
        def _init_default_parameters(self):
            pass
    s = S('t')
    idx = pd.date_range('2026-01-01 15:00', periods=3, tz='Asia/Shanghai')
    df = pd.DataFrame({'open': 10., 'high': 11., 'low': 9., 'close': 10.,
                       'volume': 100, 'code': '600000.SH',
                       'date': pd.to_datetime(['2026-01-01', '2026-01-02', '2026-01-03'])},
                      index=idx)
    assert s.validate_data(df) == (True, [])
    df['code'] = True
    ok, errs = s.validate_data(df)
    assert ok is False and any('non-string identity' in e for e in errs)


def test_p2_optimizers_receipt_degraded_best():
    from backtest.strategy_optimizer import create_objective_function
    svc = SimpleNamespace(run_backtest_with_params=lambda *a: {
        'status': 'completed', 'success': False,
        'metrics': SimpleNamespace(sharpe_ratio=9)})
    with pytest.raises(RuntimeError):
        create_objective_function(svc, 's', None, None)({})
    from backtest.backtest_optimizer import ProfessionalBacktestOptimizer
    opt = ProfessionalBacktestOptimizer.__new__(ProfessionalBacktestOptimizer)
    res = {'a': {'status': 'completed', 'degraded': True, 'coverage': 0.5,
                 'result': pd.DataFrame({'returns': [0.1] * 10})},
           'b': {'status': 'completed',
                 'result': pd.DataFrame({'returns': [0.01, -0.005] * 10})}}
    a = opt._analyze_batch_results(res)
    assert a['best_performance']['key'] == 'b'
    assert a['degraded'] is True and a['skipped_degraded'] == 1 and a['coverage'] == 0.5


def test_p2_resource_subclass_payload_and_strategy_manager_disposed():
    from backtest.resource_manager import SmartDataManager
    class B(bytes):
        pass
    b = B(b'x'); b.payload = ['y' * 10000]
    assert SmartDataManager._estimate_bytes(b) > 10000
    class L(list):
        pass
    l = L([1]); l.payload = ['y' * 10000]
    assert SmartDataManager._estimate_bytes(l) > 10000
    from core.trading.strategy_manager import StrategyManager
    sm = StrategyManager(); sm.dispose()
    sm.service_container = object(); sm._strategy_service = object()
    assert sm.get_strategy('x') is None and sm.get_all_strategies() == {}


def test_p2_position_risk_monitor_kdata_attrs_dislocated_tz():
    import threading
    from core.trading.position_risk_monitor import PositionRiskMonitor
    m = PositionRiskMonitor.__new__(PositionRiskMonitor)
    m._tls = threading.local(); m.last_degraded = None
    dates = pd.date_range(end=pd.Timestamp.now().normalize(), periods=30)
    df = pd.DataFrame({'date': dates, 'code': '600000.SH', 'open': 10.,
                       'high': 11., 'low': 9., 'close': 10., 'volume': 1000})
    assert m._kdata_usable(df, '600000.SH', 10.0) is True
    df2 = df.copy(); df2.attrs['degraded'] = 'partial_rows'
    assert m._kdata_usable(df2, '600000.SH', 10.0) is False
    assert 'kdata_attrs_degraded' in m.last_degraded
    assert m._kdata_usable(df, '600000.SH', 100.0) is False
    assert m.last_degraded == 'kdata_price_dislocated'
    df3 = df.copy()
    df3['date'] = dates.tz_localize('Asia/Shanghai')
    assert m._kdata_usable(df3, '600000.SH', 10.0) is True


def test_p3_stop_loss_events_trading_mode():
    from core.stop_loss import AdaptiveStopLoss
    sl = AdaptiveStopLoss()
    df = pd.DataFrame({'code': '600000.SH', 'open': 10., 'high': 11.,
                       'low': 9., 'close': 10.},
                      index=pd.date_range(end=pd.Timestamp.now().normalize(), periods=30))
    assert sl.calculate_stop_price(df, 10., {'position': 0}) is None
    assert sl.last_degraded == 'invalid_position_direction'
    assert sl.calculate_stop_price(df, 10., {'position': 100, 'symbol': '000001.SZ'}) is None
    assert sl.last_degraded == 'symbol_mismatch'
    from core.strategy import events as ev
    ev.reset_event_metrics()
    ev._update_metrics(SimpleNamespace(strategy_id='', trade_result=None, error_message=''))
    assert ev.get_event_metrics()['trades_executed'] == 0
    assert ev.get_event_metrics()['errors_occurred'] == 0
    with pytest.raises(ValueError):
        ev.create_signal_generated_event('s', 'n', [None])
    from core.trading.trading_mode import ModeContext, TradingMode
    c = ModeContext.create_backtest(start_date=20260101, end_date=date(2026, 2, 1))
    assert c.config['start_date'] == '2026-01-01'
    assert c.config['end_date'] == '2026-02-01'
    assert c.is_live() is False  # is_live语义不改
    with pytest.raises(ValueError):
        ModeContext(mode=TradingMode.BACKTEST, metadata={'mode': 'live'})
    with pytest.raises(ValueError):
        c.set_metadata('is_live', True)
