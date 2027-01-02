"""iter207 A路:指标身份/域/参数、交易结果矛盾、指标服务、panel 等回归。"""
import json
import math
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest


# --- A1/A2/A3 指标 ---
def test_indicator_identity_ts_code_none_bool_dup():
    from core.indicators.library.trends import calculate_ma
    panel = pd.DataFrame({'close': [10., 11, 12],
                          'ts_code': ['600519.SH', '000001.SZ', '600519.SH']})
    with pytest.raises(ValueError):
        calculate_ma(panel, 2)
    with pytest.raises(ValueError):
        calculate_ma(pd.DataFrame({'close': [10., 11],
                                   'symbol': [None, '600519']}), 2)
    with pytest.raises(ValueError):
        calculate_ma(pd.DataFrame({'close': [10., 11],
                                   'symbol': [True, '600519']}), 2)
    with pytest.raises(ValueError):
        calculate_ma(pd.DataFrame({'close': [10., 11],
                                   'symbol': ['nan', 'nan']}), 2)
    dup = pd.DataFrame([[10., 99.], [11., 98.]], columns=['close', 'close'])
    with pytest.raises(ValueError):
        calculate_ma(dup, 2)
    mi = pd.DataFrame(
        {'close': [10., 11, 12]},
        index=pd.MultiIndex.from_tuples(
            [('600519.SH', 1), ('000001.SZ', 2), ('600519.SH', 3)],
            names=['ts_code', 't']))
    with pytest.raises(ValueError):
        calculate_ma(mi, 2)
    ok = calculate_ma(pd.DataFrame({'close': [10., 11, 12],
                                    'ts_code': ['600519.SH'] * 3}), 2)
    assert ok['MA'].iloc[-1] == 11.5


def test_indicator_domain_and_nan_warmup():
    from core.indicators.library.trends import calculate_ma
    from core.indicators.library.volumes import calculate_cmf, calculate_obv
    from core.indicators.library.oscillators import calculate_kdj
    with pytest.raises(ValueError):
        calculate_ma(pd.DataFrame({'close': [-1., 11]}), 2)
    with pytest.raises(ValueError):
        calculate_ma(pd.DataFrame({'close': [np.inf, 11]}), 2)
    warm = calculate_ma(pd.DataFrame({'close': [np.nan, 10., 11, 12]}), 2)
    assert warm['MA'].iloc[-1] == 11.5  # NaN 暖机合法不误杀
    with pytest.raises(ValueError):  # close>high 曾 CMF=21
        calculate_cmf(pd.DataFrame({'high': [10.] * 3, 'low': [9.] * 3,
                                    'close': [21.] * 3,
                                    'volume': [100.] * 3}), 2)
    with pytest.raises(ValueError):
        calculate_obv(pd.DataFrame({'close': [10., 11],
                                    'volume': [-5., 100]}))
    with pytest.raises(ValueError):  # KDJ close 越界
        calculate_kdj(pd.DataFrame({'high': [11.] * 5, 'low': [9.] * 5,
                                    'close': [12.] * 5}))
    from core.indicators.indicators_algorithm import calc_ma, calc_boll, calc_kdj
    with pytest.raises(ValueError):
        calc_ma(pd.Series([10., -1.]), 2)
    with pytest.raises(ValueError):
        calc_boll(pd.Series([10., 11, 12]), 2, p=-2)
    with pytest.raises(ValueError):
        calc_kdj(pd.Series([11.] * 5), pd.Series([9.] * 5),
                 pd.Series([12.] * 5))


def test_indicator_params_raise_not_silent_nan():
    from core.indicators.library.trends import calculate_ma, calculate_bbands
    from core.indicators.library.oscillators import calculate_kdj, calculate_stoch
    df = pd.DataFrame({'close': [10., 11, 12]})
    with pytest.raises(ValueError):
        calculate_ma(df, True)
    with pytest.raises(ValueError):
        calculate_ma(df, 0)
    with pytest.raises(ValueError):
        calculate_bbands(df, 2, nbdevup=-1)
    ohlc = pd.DataFrame({'high': [11.] * 5, 'low': [9.] * 5,
                         'close': [10.] * 5})
    with pytest.raises(ValueError):
        calculate_stoch(ohlc, slowk_matype=99)
    with pytest.raises(ValueError):
        calculate_kdj(ohlc, slowk_period=0.5)


# --- A4 ExecutionResult ---
def test_execution_result_conflicts():
    from core.trading.trading_types import ExecutionResult, ExecutionStatus
    r = ExecutionResult(order_id='o1', status=ExecutionStatus.SUCCESS,
                        details={'operation': b'submit'})
    assert r.status == ExecutionStatus.UNKNOWN  # bytes operation 不绕单号闸
    r = ExecutionResult(order_id='o1', status=ExecutionStatus.SUCCESS,
                        error_code='E1')
    assert r.status == ExecutionStatus.UNKNOWN
    r = ExecutionResult(order_id='o1', status=ExecutionStatus.SUCCESS,
                        details={'degraded': True})
    assert r.status == ExecutionStatus.UNKNOWN
    r = ExecutionResult(order_id='o1', status=ExecutionStatus.SUCCESS,
                        details={'success': False})
    assert r.status == ExecutionStatus.UNKNOWN
    with pytest.raises(ValueError):
        ExecutionResult(order_id='nan', status=ExecutionStatus.SUCCESS)
    with pytest.raises(ValueError):
        ExecutionResult(order_id='o1', status=ExecutionStatus.SUCCESS,
                        message=123)
    ok = ExecutionResult(order_id='o1', status=ExecutionStatus.SUCCESS,
                         exchange_order_id='EX123',
                         details={'operation': 'submit', 'success': True})
    assert ok.status == ExecutionStatus.SUCCESS


# --- A5 strategy_manager ---
def test_duplicate_strategy_list_none_fail_closed():
    from core.trading.strategy_manager import StrategyManager
    mgr = StrategyManager.__new__(StrategyManager)
    mgr.last_strategy_error = None
    svc_none = SimpleNamespace(get_all_strategy_configs=lambda: None)
    assert mgr._duplicate_strategy_conflict(svc_none, 's1', None) is True
    svc_empty = SimpleNamespace(get_all_strategy_configs=lambda: [])
    assert mgr._duplicate_strategy_conflict(svc_empty, 's1', None) is False


# --- A6/A15 adj_vwap ---
def _adj_ctx(symbol='600519'):
    from core.strategy_extensions import StrategyContext, TimeFrame
    return StrategyContext(symbol=symbol, timeframe=TimeFrame.DAILY,
                           start_date=datetime(2026, 1, 1),
                           end_date=datetime(2027, 2, 1),
                           initial_capital=100000.0,
                           commission_rate=0.0003, slippage=0.0)


def _adj_signal(symbol='600519', volume=100):
    from core.strategy_extensions import Signal, SignalType
    return Signal(symbol=symbol, signal_type=SignalType.BUY, strength=0.8,
                  price=10.0, volume=volume, timestamp=datetime.now())


def test_adj_vwap_execute_guard_and_cleanup_perf():
    from strategies.adj_vwap_strategies import AdjMomentumPlugin
    from core.strategy_extensions import TradeStatus
    p = AdjMomentumPlugin()
    ctx = _adj_ctx()
    assert p.execute_trade(_adj_signal(), ctx).status == TradeStatus.REJECTED
    assert p.initialize_strategy(ctx, {})
    assert p.execute_trade(_adj_signal(symbol='000001'),
                           ctx).status == TradeStatus.REJECTED
    assert p.execute_trade(_adj_signal(),
                           _adj_ctx('000001')).status == TradeStatus.REJECTED
    sig = _adj_signal()
    sig.volume = 0.5
    assert p.execute_trade(sig, ctx).status == TradeStatus.REJECTED
    ok = p.execute_trade(_adj_signal(), ctx)
    assert ok.status == TradeStatus.SIMULATED
    with pytest.raises(ValueError):
        p.calculate_performance(None)
    p.cleanup()
    assert p._disposed_trade_count == 1
    p.cleanup()  # 幂等不覆盖计数
    assert p._disposed_trade_count == 1


# --- A7 app_metrics ---
def test_app_metrics_load_atomic_and_thresholds(tmp_path):
    from core.metrics.app_metrics_service import ApplicationMetricsService
    svc = ApplicationMetricsService.__new__(ApplicationMetricsService)
    import threading
    svc.event_bus = None
    svc.metrics = {}
    svc._metrics_lock = threading.Lock()
    svc._enabled = True
    svc._metrics_file = tmp_path / 'm.json'
    svc._auto_persist = False
    svc._flush_interval = 30
    svc._flush_timer = None
    svc._dirty = False
    svc._lock = threading.Lock()
    svc._disposed = False
    good = {"name": "a", "total_duration": 2.0, "max_duration": 1.0,
            "call_count": 2, "error_count": 1,
            "last_execution_time": time.time() - 10}
    bad = dict(good, name="b", call_count=-1)
    svc._metrics_file.write_text(json.dumps(
        {"metrics": {"a": good, "b": bad}}))
    assert svc.load_metrics() is False
    assert svc.metrics == {}  # 不部分加载
    for mutate in ({"total_duration": float('nan')},
                   {"last_execution_time": time.time() + 99999},
                   {"error_count": 5}):
        row = dict(good, **mutate)
        svc._metrics_file.write_text(json.dumps({"metrics": {"a": row}}))
        assert svc.load_metrics() is False and svc.metrics == {}
    svc._metrics_file.write_text(json.dumps({"metrics": {"a": good}}))
    assert svc.load_metrics() is True and 'a' in svc.metrics
    assert svc.get_metrics('nope')['found'] is False
    with pytest.raises(ValueError):
        svc.get_slow_operations(float('nan'))
    with pytest.raises(ValueError):
        svc.get_error_prone_operations(float('nan'))
    svc._disposed = True
    svc.metrics.clear()
    assert svc.load_metrics() is False and svc.metrics == {}


# --- A8 repository ---
def test_metrics_repository(tmp_path):
    from core.metrics.repository import MetricsRepository
    with pytest.raises(ValueError):
        MetricsRepository(db_path=str(tmp_path / 'x.sqlite'), cache_size=-1)
    repo = MetricsRepository(db_path=str(tmp_path / 'm.sqlite'))
    assert repo.store_metric(' cpu ', 1.5, category=' system ')
    assert repo.query_metrics('cpu')[0]['value'] == 1.5  # strip 对称
    assert repo.query_metrics('cpu', start_time=0, end_time=0) == []
    with pytest.raises(ValueError):
        repo.query_historical_data(datetime.now() - timedelta(days=1),
                                   datetime.now(), table='nope')
    hist = repo.query_historical_data(datetime.now() - timedelta(days=1),
                                      datetime.now() + timedelta(days=1))
    # cpu_usage 未存时无行;存 cpu 后 mem/disk 缺失=None+degraded
    assert repo.store_metric('cpu_usage', 10.0, category='system')
    hist = repo.query_historical_data(datetime.now() - timedelta(days=1),
                                      datetime.now() + timedelta(days=1))
    assert hist and hist[0]['mem'] is None and hist[0]['degraded'] is True
    # 未来行不冒 latest
    from core.database.unified_sqlite_access import UnifiedSQLiteAccess
    db = UnifiedSQLiteAccess.get_instance(str(tmp_path / 'm.sqlite'))
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO metrics (metric_name,value,timestamp,category)"
            " VALUES ('cpu',99,?, 'system')", (int(time.time()) + 99999,))
        conn.execute(
            "INSERT INTO metrics (metric_name,value,timestamp,category)"
            " VALUES ('old',7,?, 'system')", (int(time.time()) - 7200,))
    latest = repo.get_latest_metric(' cpu ')
    assert latest['value'] == 1.5 and latest['stale'] is False
    old = repo.get_latest_metric('old')
    assert old['stale'] is True and old['age_seconds'] >= 7200
    assert repo.delete_metric(True) is False
    assert repo.query_metrics('cpu')  # id=1 未被删


# --- A9 trading_mode ---
def test_trading_mode_metadata_only_and_callback_rollback():
    from core.trading.trading_mode import (ModeContext, TradingMode,
                                           ModeAwareMixin)
    with pytest.raises(ValueError):
        ModeContext(mode=TradingMode.PAPER, metadata={'symbol': 12345})
    with pytest.raises(ValueError):
        ModeContext(mode=TradingMode.PAPER,
                    metadata={'start_date': '2999-01-01'})
    with pytest.raises(ValueError):
        ModeContext(mode=TradingMode.PAPER,
                    metadata={'start_date': '2026-02-01',
                              'end_date': '2026-01-01'})
    with pytest.raises(ValueError):
        ModeContext.create_paper(symbol='nan')

    class _M(ModeAwareMixin):
        def _on_mode_changed(self, ctx):
            if ctx is not None and ctx.mode == TradingMode.LIVE:
                raise RuntimeError('boom')

    m = _M()
    m.set_mode_context(ModeContext.create_paper())
    with pytest.raises(TypeError):
        m.set_mode_context({'mode': 'live'})
    assert m.trading_mode == TradingMode.PAPER  # 无半状态
    with pytest.raises(RuntimeError):
        m.set_mode_context(ModeContext.create_live())
    assert m.trading_mode == TradingMode.PAPER  # 回调失败回滚


# --- A10 aggregation ---
def test_aggregation_caps_dispose_interval():
    from core.metrics.aggregation_service import MetricsAggregationService
    from core.metrics.events import ApplicationMetricRecorded
    svc = MetricsAggregationService()
    svc.app_metrics = {f'op{i}': [] for i in range(512)}
    ev = ApplicationMetricRecorded(operation_name='new_op', duration=0.1,
                                   was_successful=True)
    assert svc._handle_app_metric(ev) is False
    assert 'new_op' not in svc.app_metrics
    svc.app_metrics = {'old': [{'duration': 1, 'success': True,
                                'timestamp': time.time() - 99999}]}
    svc._clean_old_metrics()
    assert svc.app_metrics == {}  # 空键删除
    with pytest.raises(ValueError):
        svc.set_aggregation_interval(10 ** 12)
    with pytest.raises(ValueError):
        svc.set_aggregation_interval(1.5)
    svc.set_aggregation_interval(60)
    svc.dispose()
    assert svc._handle_app_metric(ev) is False
    assert svc.app_metrics == {}


# --- A11 signal_adapters ---
def test_signal_adapters_placeholder_and_blank():
    from core.strategy.base_strategy import StrategySignal
    from analysis.pattern_base import SignalType
    from core.trading.signal_adapters import (convert_strategy_to_trading_signal,
                                             SignalToOrderConverter)

    def _sig(metadata):
        return StrategySignal(strategy_name='s', signal_type=SignalType.BUY,
                              timestamp=datetime.now(), price=10.0,
                              confidence=0.8, reason='r', position_size=100,
                              metadata=metadata)
    with pytest.raises(ValueError):
        convert_strategy_to_trading_signal(_sig({}), symbol='nan')
    with pytest.raises(ValueError):
        convert_strategy_to_trading_signal(
            _sig({'stock_code': False}), symbol='600519')
    ok = convert_strategy_to_trading_signal(
        _sig({'stock_code': '   '}), symbol='600519')
    assert ok.symbol == '600519'
    # converter:空白 stock_code 不挡合法 symbol
    sig = _sig({'stock_code': '   ', 'symbol': '600519',
                'account_id': 'a1', 'user_id': 'u1'})
    order = SignalToOrderConverter.convert(sig, 's')
    assert order is not None and order.stock_code == '600519'
    sig2 = _sig({'stock_code': False, 'symbol': '600519',
                 'account_id': 'a1', 'user_id': 'u1'})
    assert SignalToOrderConverter.convert(sig2, 's') is None
    sig3 = _sig({'stock_code': 'nan', 'account_id': 'a1', 'user_id': 'u1'})
    assert SignalToOrderConverter.convert(sig3, 's') is None


# --- A12 panel ---
def test_panel_alias_string_price_ema_int():
    from backtest.panel_engine import build_gate_masks, ema_cross_signals
    price = np.array([[10., 10.], [10., 10.]])
    with pytest.raises(ValueError):
        build_gate_masks(['600519', '600519.SH'], price, prev_close=price)
    with pytest.raises(ValueError):
        build_gate_masks(['600519'], np.array([['10.'], ['11.']]),
                         prev_close=np.array([[10.], [10.]]))
    m = build_gate_masks(['600519.SH', '000001.SZ'], price, prev_close=price)
    assert m.can_buy.shape == (2, 2)  # 不同票不误杀
    with pytest.raises(ValueError):
        ema_cross_signals(np.ones((30, 1)) * 10, fast=2.0, slow=5)


# --- A13/A14 ---
def test_circuit_breaker_name_and_resource_registration():
    from core.risk.enhanced_circuit_breaker import (EnhancedCircuitBreaker,
                                                    CircuitBreakerManager)
    for bad in (None, True, '', '   ', 123):
        with pytest.raises(ValueError):
            EnhancedCircuitBreaker(bad)
        with pytest.raises(ValueError):
            CircuitBreakerManager().get_or_create_circuit_breaker(bad)
    assert EnhancedCircuitBreaker(' x ').name == 'x'
    from backtest.resource_manager import BacktestResourceManager
    rm = BacktestResourceManager()
    for fn in (lambda: rm.register_resource(object()),
               lambda: rm.register_resource(None),
               lambda: rm.register_resource(object(), cleanup_func=123),
               lambda: rm.register_temp_file(123),
               lambda: rm.register_thread(object()),
               lambda: rm.register_cleanup_callback(123)):
        with pytest.raises(TypeError):
            fn()
    assert rm._resources == [] and rm._temp_files == []
    rm.register_cleanup_callback(lambda: None)
    assert rm.cleanup_all() is True
