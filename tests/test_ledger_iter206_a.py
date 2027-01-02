"""迭代206 A路:回执全标记互核/单调保护/身份严检等假成功修复回归。"""
import math
import threading
from collections import deque, OrderedDict
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest


def test_receipt_markers_expanded():
    from core.bool_parsing import receipt_ok
    for k, v in [('assessed', False), ('persist_pending', True),
                 ('cancel_confirmed', False), ('identity_conflict', True),
                 ('reconciliation_required', True), ('complete', False)]:
        assert receipt_ok({'success': True, k: v}) is False
    assert receipt_ok({'success': True, 'assessed': True,
                       'persist_pending': False, 'cancel_confirmed': True,
                       'identity_conflict': False}) is True
    from core.cache_freshness import attrs_cacheable
    for a in [{'success': False}, {'failed': True}, {'assessed': 'false'},
              {'degraded': 1}, {'error': {'x': 1}}]:
        assert attrs_cacheable(a) is False
    assert attrs_cacheable({'success': True, 'status': 'ready',
                            'degraded': 'false'}) is True


def _ctl(result=None, portfolio=None):
    from core.trading_controller import TradingController
    c = TradingController.__new__(TradingController)
    c._order_queue = deque(); c._order_queue_lock = threading.Lock()
    c._disposed = False; c._dead_letter = []; c.last_execute_results = []

    class Sig:
        def emit(self, *a):
            pass
    c.signal_updated = c.log_updated = c.risk_updated = Sig()

    class Svc:
        last_query_error = None

        def execute_signal(self, o):
            return result

        def get_portfolio(self):
            return portfolio
    c._trading_service = Svc()
    return c


def test_execute_orders_receipt_crosscheck():
    for res in [{'success': True, 'degraded': True},
                {'success': True, 'error_code': 'E1'},
                {'success': True, 'assessed': False},
                {'success': True, 'persist_pending': True},
                {'success': True, 'status': 'pending'},
                {'success': True, 'status': 'unknown'},
                {'success': True, 'status': 'partial'}]:
        c = _ctl(res); c._order_queue.append({})
        assert c.execute_orders()[0]['success'] is False
    for res in [{'success': True, 'status': 'filled'}, {'status': 'submitted'}]:
        c = _ctl(res); c._order_queue.append({})
        assert c.execute_orders()[0]['success'] is True


def test_check_risk_alias_and_asset_types():
    class PF:
        total_assets = 100000.0; market_value = 70000.0
    assert _ctl(portfolio=PF()).check_risk(
        {'side': 'buy', 'quantity': 100, 'volume': 100000, 'price': 10}) is False
    assert _ctl(portfolio=PF()).check_risk(
        {'side': 'buy', 'quantity': 1000, 'price': 1, 'limit_price': 100}) is False
    assert _ctl(portfolio=PF()).check_risk(
        {'side': 'buy', 'quantity': 100, 'volume': 100,
         'price': 10, 'limit_price': 10}) is True

    class PF2:
        total_assets = '100000'; market_value = 0
    assert _ctl(portfolio=PF2()).check_risk(
        {'side': 'buy', 'quantity': 1, 'price': 1}) is False


def test_risk_control_monotonic_calculate():
    from core.risk_control import RiskControlStrategy
    rc = RiskControlStrategy()
    m1 = {'market_risk': {'volatility': 0.01, 'beta': 1.0}}
    m2 = {'market_risk': {'volatility': 0.08, 'beta': 1.0}}
    v1 = rc.calculate_stop_loss('600000.SH', 10.0, 100, m1)
    v2 = rc.calculate_stop_loss('600000.SH', 10.0, 100, m2)
    assert v2 >= v1 - 1e-9 and rc.degraded
    assert rc.check_stop_loss_trigger('600000.SH', 100, 10.0, 9.5)[0] is True
    rc2 = RiskControlStrategy()
    t1 = rc2.calculate_take_profit('600000.SH', 10.0, 100, m1)
    t2 = rc2.calculate_take_profit('600000.SH', 10.0, 100, m2)
    assert t2 <= t1 + 1e-9 and rc2.degraded
    assert rc._metrics_identity_bad('600000.SH', {'degraded': 1}) is not None
    assert rc._metrics_identity_bad('600000.SH', {'assessed': 'false'}) is not None


def test_cancel_orders_batch_crosscheck():
    from core.trading.order_service import OrderService
    from core.trading.trading_types import ExecutionResult, ExecutionStatus

    def svc(res):
        s = OrderService.__new__(OrderService)
        s._disposed = False; s._disposing = False
        s._order_locks = {}; s._lock_manager_lock = threading.Lock()

        class Ex:
            def cancel_order(self, oid):
                return res
        s.executor = Ex(); s._publish_safe = lambda *a, **k: True
        return s

    ok_details = {'operation': 'cancel', 'cancel_confirmed': True}
    for res in [
            ExecutionResult(order_id='OTHER', status=ExecutionStatus.SUCCESS,
                            details=ok_details),
            ExecutionResult(order_id='A', status=ExecutionStatus.SUCCESS,
                            error_code='E1', details=ok_details),
            ExecutionResult(order_id='A', status=ExecutionStatus.SUCCESS,
                            details={**ok_details, 'degraded': True}),
            ExecutionResult(order_id='A', status=ExecutionStatus.SUCCESS,
                            details={**ok_details,
                                     'reconciliation_required': True})]:
        s = svc(res)
        assert s.cancel_orders_batch(['A']) == {'A': False}
        assert s.last_batch_cancel_detail['success'] == 0
    s = svc(ExecutionResult(order_id='A', status=ExecutionStatus.TIMEOUT))
    assert s.cancel_orders_batch(['A']) == {'A': False}
    assert s.last_batch_cancel_detail == {'success': 0, 'pending': 1, 'failed': 0}
    s = svc(ExecutionResult(order_id='A', status=ExecutionStatus.SUCCESS,
                            details=ok_details))
    assert s.cancel_orders_batch(['A']) == {'A': True}


def test_strategy_status_and_identity():
    from core.strategy.builtin_strategies import MAStrategy
    idx = pd.date_range(end=pd.Timestamp.now().normalize(), periods=30, freq='B')
    df = pd.DataFrame({'open': 10., 'high': 10.1, 'low': 9.9, 'close': 10.,
                       'volume': 1000}, index=idx)
    for st in ['stopped', 'terminated', 'completed', 'weird_unknown']:
        s = MAStrategy(); s.status = st
        assert s._start_with_event() is False and s.status == st
    s = MAStrategy(); s.status = 'completed'
    assert s._stop_with_event() is False and s.status == 'completed'
    s = MAStrategy(); s.status = 'terminated'
    assert s.generate_signals(df) == [] and s.last_degraded
    df2 = df.copy(); df2['symbol'] = 'true'
    assert s.validate_data(df2)[0] is False
    df3 = df.copy(); df3['symbol'] = '600000.SH'
    assert s.validate_data(df3)[0] is True


def test_strategy_engine_cache_identity():
    from core.strategy.strategy_engine import StrategyEngine
    from core.strategy.base_strategy import StrategySignal, SignalType

    def sig(md):
        return StrategySignal(
            timestamp=datetime.now() - timedelta(days=1),
            signal_type=SignalType.BUY, price=10, confidence=.5,
            strategy_name='S', reason='x', metadata=md)
    assert StrategyEngine._signals_valid([sig({'assessed': 'false'})], 'S') is False
    df = pd.DataFrame({'close': [10., 10.]},
                      index=pd.date_range(end=pd.Timestamp.now().normalize(),
                                          periods=2, freq='B'))
    assert StrategyEngine._cached_signals_valid(
        [sig({'symbol': True})], 'S', df) is False
    df2 = df.copy(); df2['symbol'] = '600000.SH'; df2['code'] = '000001.SZ'
    assert StrategyEngine._cached_signals_valid(
        [sig({'symbol': '600000.SH'})], 'S', df2) is False
    df3 = df.copy(); df3['symbol'] = '600000.SH'; df3['code'] = '600000'
    assert StrategyEngine._cached_signals_valid(
        [sig({'symbol': '600000.SH'})], 'S', df3) is True


def test_monitor_and_jit_and_stop_disconnect():
    import time
    from backtest.real_time_backtest_monitor import RealTimeBacktestMonitor
    mon = RealTimeBacktestMonitor.__new__(RealTimeBacktestMonitor)
    out = mon._calculate_real_time_metrics(
        {'total_return': float('nan'), 'max_drawdown': 2.0,
         'sharpe_ratio': float('inf'), 'volatility': -1, 'var_95': 0.1,
         'win_rate': 1.5, 'profit_factor': -2}, time.time())
    assert out.degraded is True and out.win_rate is None
    dfa = pd.DataFrame({'returns': [0.01, -0.01]})
    for attrs in [{'degraded': 1}, {'error': {'x': 1}}, {'assessed': 'false'}]:
        dfa.attrs = attrs
        assert mon._calculate_real_time_metrics(dfa, time.time()).degraded is True
    out = mon._calculate_real_time_metrics(
        {'total_return': 0.1, 'max_drawdown': 0.05, 'sharpe_ratio': 1.0,
         'volatility': 0.2, 'var_95': 0.03, 'win_rate': 0.6,
         'profit_factor': 1.5}, time.time())
    assert out.degraded is False

    from backtest.jit_optimizer import optimized_backtest_core
    for kw in [dict(initial_capital=-1, position_size=.5),
               dict(initial_capital=float('nan'), position_size=.5),
               dict(initial_capital=1000, position_size=2),
               dict(initial_capital=1000, position_size=.5, commission_pct=-0.1)]:
        with pytest.raises(ValueError):
            optimized_backtest_core(np.array([10., 11.]),
                                    np.array([1., 0.]), **kw)
    o = optimized_backtest_core(np.array([10., 11., 12.]),
                                np.array([1., 0., -1.]), 100000, .5)
    assert all(len(x) == 3 for x in o)

    from core.stop_loss import AdaptiveStopLoss
    from core.take_profit import AdaptiveTakeProfit
    dfs = pd.DataFrame({'open': 10., 'high': 10.2, 'low': 9.8, 'close': 10.,
                        'volume': 1000}, index=pd.RangeIndex(30))
    sl = AdaptiveStopLoss()
    assert sl.calculate_stop_price(dfs, 1000.0, {'position': 100}) is None
    assert 'disconnected' in sl.last_degraded
    sl = AdaptiveStopLoss()
    assert sl.calculate_stop_price(dfs, 10.0, {'position': 100}) is not None
    assert 'identity_missing' in sl.last_degraded
    assert 'time_axis_missing' in sl.last_degraded
    tp = AdaptiveTakeProfit()
    assert tp.calculate_profit_price(dfs, 1000.0, {'position': 100}) is None


def test_ultra_validator_identity():
    from backtest.ultra_performance_optimizer import UltraPerformanceOptimizer
    u = UltraPerformanceOptimizer.__new__(UltraPerformanceOptimizer)
    u.cache = OrderedDict(); u.cache_stats = {'hits': 0, 'misses': 0}
    u._cache_lock = threading.Lock(); u._cache_bytes = 0
    u.config = {'cache_size': 10, 'cache_max_bytes': 10 ** 9}
    for val in [True, 'true', 600000, 600000.0]:
        d = pd.DataFrame(
            {'close': [10., 10.1], 'signal': [0, 1], 'symbol': [val, val]},
            index=pd.date_range(end=pd.Timestamp.now().normalize(),
                                periods=2, freq='B'))
        with pytest.raises(ValueError):
            u._preprocess_data(d)
    from backtest.backtest_validator import ProfessionalBacktestValidator
    idx = pd.date_range(end=pd.Timestamp.now().normalize(), periods=300, freq='B')
    for val in [True, 'true', 600000, 600000.0]:
        d = pd.DataFrame({'open': 10., 'high': 10.1, 'low': 9.9, 'close': 10.,
                          'volume': 1000, 'signal': 0, 'symbol': val}, index=idx)
        r = ProfessionalBacktestValidator().validate_backtest_data(d)
        assert r.is_valid is False and r.quality_score <= 40


def test_order_analyzer_dedup_and_reconcile():
    from core.trading.order_analyzer import (
        OrderAnalyzer, AnalysisPeriod, _report_exportable, _chart_section)
    from core.trading.order_models import OrderType, OrderStatus
    assert _report_exportable({'assessed': 'false', 'x': 1}) is not None
    assert _chart_section({'assessed': 'false', 's': {'a': 1}}, 's', ['a']) is None
    an = OrderAnalyzer.__new__(OrderAnalyzer)
    st = datetime.now() - timedelta(days=1)
    en = datetime.now() + timedelta(days=1)

    class Duck:
        pass

    def duck(oid='A', **over):
        d = Duck()
        d.order_id = oid; d.order_status = OrderStatus.FILLED
        d.create_time = st + timedelta(hours=1)
        d.execute_time = en - timedelta(hours=1)
        d.filled_quantity = 100; d.order_quantity = 100; d.fill_ratio = 1.0
        d.total_value = 1000.; d.filled_value = 1010.; d.commission = 1.
        d.filled_price = 10.1; d.order_price = 10.
        d.contract_multiplier = 1; d.order_type = OrderType.BUY
        d.__dict__.update(over)
        return d

    res = an.analyze_order_execution(
        AnalysisPeriod.CUSTOM, st, en, _orders=[duck(), duck()])
    assert res.total_orders == 1 and res.bad_count >= 1
    res = an.analyze_order_execution(
        AnalysisPeriod.CUSTOM, st, en,
        _orders=[duck('B', fill_ratio=float('nan'))])
    assert res.bad_count >= 1
    res = an.analyze_order_execution(
        AnalysisPeriod.CUSTOM, st, en,
        _orders=[duck('C', total_value=999999.)])
    assert res.bad_count >= 1
    res = an.analyze_slippage(
        AnalysisPeriod.CUSTOM, st, en, _orders=[duck('D', order_type='weird')])
    assert res.sample_count == 0 and res.bad_count >= 1


def test_risk_metrics_alert_account():
    from core.risk_metrics import summarize_returns
    out = summarize_returns([0.01, 0.02, 0.015])
    assert not (out['assessed'] and out['degraded'])
    assert out['core_assessed'] is True and out['partially_assessed'] is True
    out = summarize_returns([0.01, -0.01, 0.02, -0.005, 0.015])
    assert out['assessed'] is True and out['degraded'] is False
    out = summarize_returns([0.01, float('nan'), -0.01, 0.02, -0.005])
    assert out['assessed'] is False and out['dropped_nonfinite'] == 1

    from core.risk_alert import RiskAlertSystem
    ra = RiskAlertSystem.__new__(RiskAlertSystem); ra.alert_history = []
    out = ra.analyze_alert_history()
    assert out['assessed'] is False and out['total'] == 0

    from core.trading.account_manager import AccountManager
    am = AccountManager.__new__(AccountManager)
    am._initialized = 'false'
    assert am.is_initialized() is False
    am._initialized = True
    assert am.is_initialized() is True
