"""iter209 A路回归:持仓方向未知/指标列名/无价盈亏/operation同义词/
订单分析身份去重/优化终态/单策略缓存清理。"""
from datetime import datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest


# ---------- 1 未知/缺失持仓 side 不当多头 ----------
def _pos(side='long', **kw):
    d = dict(stock_code='600000', asset_type='stock_a', side=side,
             quantity=100, available_quantity=100, current_price=10.0,
             cost_price=9.0, market_value=1000.0, metadata={},
             contract_multiplier=1)
    d.update(kw)
    return SimpleNamespace(**d)


def _validator(positions, live=False):
    from core.trading.order_validator import OrderValidator
    v = OrderValidator.__new__(OrderValidator)
    v._config = {'trading_mode': 'live' if live else 'paper',
                 'live_mode': live}
    mgr = SimpleNamespace(
        get_account_positions=lambda aid: positions,
        get_account=lambda aid: SimpleNamespace(
            total_assets=1_000_000.0, balance=1_000_000.0,
            market_value=0.0))
    repo = SimpleNamespace(get_active_orders=lambda aid: [])

    def try_resolve(cls):
        return mgr if cls.__name__ == 'AccountManager' else repo
    v.service_container = SimpleNamespace(
        try_resolve=try_resolve, get_service=lambda name: None)
    v.event_bus = None
    return v, mgr


def _req(order_type='sell', qty=100):
    return SimpleNamespace(
        order_type=order_type, account_id='a1', stock_code='600000',
        asset_type='stock_a', order_quantity=qty, order_price=10.0,
        metadata={}, order_id='o1', contract_multiplier=1)


@pytest.mark.parametrize('side', ['garbage', None, '', 123])
def test_validator_unknown_side_no_closing_exemption(side):
    v, mgr = _validator([_pos(side)])
    assert v._effective_closing(_req(), mgr) is False


def test_validator_missing_side_no_closing_exemption():
    p = _pos()
    del p.side
    v, mgr = _validator([p])
    assert v._effective_closing(_req(), mgr) is False


@pytest.mark.parametrize('side,otype', [
    ('long', 'sell'), ('多头', 'sell'), ('buy', 'sell'),
    ('short', 'cover'), ('空头', 'cover')])
def test_validator_known_side_alias_closing_ok(side, otype):
    v, mgr = _validator([_pos(side)])
    assert v._effective_closing(_req(otype), mgr) is True


def test_validator_signed_unknown_side_unassessed_live():
    # 未知方向市值不得计多头:live 仓位限额核验拒绝(未评估)
    v, _ = _validator([_pos('garbage', market_value=900_000.0)], live=True)
    r = v._validate_order_value_limit(_req('buy'))
    assert r.passed is False
    assert r.error_code == 'POSITION_RATIO_UNKNOWN'


def _executor(positions, mode='live'):
    from core.trading.order_executor import OrderExecutor
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._trading_mode = mode
    mgr = SimpleNamespace(
        get_account_positions=lambda aid: positions,
        get_all_accounts=lambda: [SimpleNamespace(account_id='a1')],
        get_account=lambda aid: SimpleNamespace(account_id='a1'))
    ex.service_container = SimpleNamespace(
        try_resolve=lambda cls: mgr, resolve=lambda cls: mgr)
    return ex


@pytest.mark.parametrize('side', ['garbage', None])
def test_executor_unknown_side_closing_unassessed(side):
    ex = _executor([_pos(side)])
    closing, avail, err = ex._closing_position(_req())
    assert closing is True and avail == 0 and err


def test_executor_known_side_closing_ok():
    ex = _executor([_pos('多头')])
    assert ex._closing_position(_req()) == (True, 100, None)
    ex = _executor([_pos('short')])
    assert ex._closing_position(_req('cover')) == (True, 100, None)


def test_executor_position_groups_unknown_side_raises():
    ex = _executor([_pos(None)])
    with pytest.raises(ValueError):
        ex._position_groups('a1', '600000')
    ex = _executor([_pos('garbage')])
    assert ex._get_position('a1', '600000') == 0
    assert ex._tls().position_lookup_failed is True
    ex = _executor([_pos('多头')])
    assert ex._get_position('a1', '600000') == 100


def test_executor_closing_entry_unknown_side_none():
    ex = _executor([_pos('garbage')])
    assert ex._closing_entry_info(_req(), 'a1') is None
    ex = _executor([_pos('long')])
    info = ex._closing_entry_info(_req(), 'a1')
    assert info is not None and info['entry_value'] == 900.0


def test_emergency_liquidate_unknown_side_skipped_degraded():
    from core.plugin_types import AssetType
    unknown = _pos('garbage', asset_type=AssetType.STOCK_A)
    long_pos = _pos('long', asset_type=AssetType.STOCK_A,
                    stock_code='000001')
    short_pos = _pos('空头', asset_type=AssetType.STOCK_A,
                     stock_code='000002')
    ex = _executor([unknown, long_pos, short_pos], mode='paper')
    saved = []
    ex.repository = SimpleNamespace(
        save_order=lambda o: saved.append(o) or True,
        get_active_orders=lambda aid: [])
    ex.submit_order = lambda o: SimpleNamespace(status='simulated')
    r = ex.emergency_liquidate('test', account_id='a1')
    assert r['degraded'] is True
    assert r['submitted'] == 2
    assert any('方向未知' in s['reason'] for s in r['skipped'])
    types = {o.stock_code: str(o.order_type.value) for o in saved}
    assert types == {'000001': 'sell', '000002': 'cover'}


# ---------- 2 market_environment 真实列名 ----------
def _ohlcv(n=150):
    close = [100 + 0.3 * i + 2 * np.sin(i / 5) for i in range(n)]
    return pd.DataFrame({
        'open': close, 'high': [c + 1 for c in close],
        'low': [c - 1 for c in close], 'close': close,
        'volume': [1000] * n})


def test_market_environment_real_columns_regime_assessed():
    from core.market_environment import MarketEnvironment
    env = MarketEnvironment()
    env.analyze(_ohlcv())
    assert env.market_state['regime'] in ('bull', 'bear', 'neutral')
    assert env.degraded is False and env.last_error is None
    assert env.market_state['degraded'] is False


def test_market_environment_bad_data_degraded_disclosed():
    from core.market_environment import MarketEnvironment
    env = MarketEnvironment()
    assert env.analyze(pd.DataFrame({'x': [1, 2]})) is False
    assert env.market_state['regime'] == 'unknown'
    assert env.degraded is True and env.last_error
    assert env.market_state['degraded'] is True
    assert env.market_state['last_error']


def test_market_regime_missing_macd_columns_degraded():
    from core.market_environment import MarketEnvironment
    env = MarketEnvironment()
    n = 30
    env._analyze_market_regime({
        'rsi': pd.Series([50.0] * n),
        'macd': pd.DataFrame({'wrong': [1.0] * n}),
        'boll': pd.DataFrame({'BBUpper': [110.0] * n,
                              'BBMiddle': [100.0] * n,
                              'BBLower': [90.0] * n}),
        'close': pd.Series([100.0] * n)})
    assert env.market_state['regime'] == 'unknown'
    assert env.degraded is True and 'MACD' in env.last_error


def test_market_regime_real_macd_boll_columns():
    from core.market_environment import MarketEnvironment
    env = MarketEnvironment()
    n = 30
    env._analyze_market_regime({
        'rsi': pd.Series([50.0] * n),
        'macd': pd.DataFrame({'MACD': np.linspace(0, 1, n),
                              'MACDSignal': np.linspace(0, 0.5, n),
                              'MACDHist': np.linspace(0, 0.5, n)}),
        'boll': pd.DataFrame({'BBUpper': [110.0] * n,
                              'BBMiddle': [100.0] * n,
                              'BBLower': [90.0] * n}),
        'close': pd.Series([100.0] * n)})
    assert env.market_state['regime'] in ('bull', 'bear', 'neutral')
    assert env.degraded is False


# ---------- 3 trading_engine Position/盈亏/update_positions ----------
def test_position_with_qty_avg_price_zero_rejected():
    from core.trading_engine import Position, PositionType
    with pytest.raises(ValueError):
        Position('600000', PositionType.LONG, 100, 0.0, 10.0)
    # 空仓 avg=0 合法不误杀
    p = Position('600000', PositionType.EMPTY, 0, 0.0, 0.0)
    assert p.quantity == 0


def test_total_pnl_no_price_unassessed_not_zero():
    from core.trading_engine import Position, PositionType, TradingEngine
    e = TradingEngine.__new__(TradingEngine)
    e.positions = {'600000': Position(
        '600000', PositionType.LONG, 100, 9.0, 0.0)}
    assert e.get_portfolio_value() is None
    assert e.get_total_pnl() is None
    assert e.update_positions({'600000': 10.0}) is True
    assert e.get_total_pnl() == 100.0


@pytest.mark.parametrize('bad', [None, [('600000', 10.0)], '600000'])
def test_update_positions_non_dict_false_recorded(bad):
    from core.trading_engine import Position, PositionType, TradingEngine
    e = TradingEngine.__new__(TradingEngine)
    e.positions = {'600000': Position(
        '600000', PositionType.LONG, 100, 9.0, 10.0)}
    assert e.update_positions(bad) is False
    assert e.last_update_prices_error
    assert e.positions['600000'].current_price == 10.0


# ---------- 4 ExecutionResult operation 同义词 ----------
@pytest.mark.parametrize('op', ['order_submit', 'place_order', 'buy',
                                'sell', 'submit_order'])
def test_operation_submit_alias_no_exchange_id_unknown(op):
    from core.trading.trading_types import ExecutionResult, ExecutionStatus
    r = ExecutionResult('o1', ExecutionStatus.SUCCESS,
                        details={'operation': op})
    assert r.status is ExecutionStatus.UNKNOWN
    assert r.details['operation'] == 'submit'
    assert r.details['operation_raw'] == op


def test_operation_cancel_alias_unconfirmed_pending():
    from core.trading.trading_types import ExecutionResult, ExecutionStatus
    r = ExecutionResult('o1', ExecutionStatus.SUCCESS,
                        details={'operation': 'cancel_order'})
    assert r.status is ExecutionStatus.PENDING
    assert r.details['operation'] == 'cancel'
    r2 = ExecutionResult('o1', ExecutionStatus.SUCCESS, details={
        'operation': 'cancel_order', 'cancel_confirmed': True})
    assert r2.status is ExecutionStatus.SUCCESS


def test_operation_query_exempt_and_submit_with_id_ok():
    from core.trading.trading_types import ExecutionResult, ExecutionStatus
    r = ExecutionResult('o1', ExecutionStatus.SUCCESS,
                        details={'operation': 'query'})
    assert r.status is ExecutionStatus.SUCCESS
    r2 = ExecutionResult('o1', ExecutionStatus.SUCCESS,
                         exchange_order_id='EX123',
                         details={'operation': 'place_order'})
    assert r2.status is ExecutionStatus.SUCCESS


def test_operation_unknown_success_downgraded():
    from core.trading.trading_types import ExecutionResult, ExecutionStatus
    r = ExecutionResult('o1', ExecutionStatus.SUCCESS,
                        exchange_order_id='EX123',
                        details={'operation': 'frobnicate'})
    assert r.status is ExecutionStatus.UNKNOWN
    assert r.error_code == 'UNKNOWN_OPERATION'
    assert r.details['operation_unknown'] is True
    # 非 SUCCESS 未知 operation 不改状态
    r2 = ExecutionResult('o1', ExecutionStatus.FAILED,
                         details={'operation': 'frobnicate'})
    assert r2.status is ExecutionStatus.FAILED


# ---------- 5 order_analyzer 身份去重 ----------
def _analyzer():
    from core.trading.order_analyzer import OrderAnalyzer
    a = OrderAnalyzer.__new__(OrderAnalyzer)
    a.repository = None
    return a


def _aorder(account='a1', oid='o1', asset=None, **kw):
    from core.plugin_types import AssetType
    from core.trading.order_models import OrderStatus, OrderType
    now = datetime.now() - timedelta(hours=1)
    d = dict(order_id=oid, account_id=account,
             asset_type=asset or AssetType.STOCK_A,
             stock_code='600000', order_type=OrderType.BUY,
             order_status=OrderStatus.FILLED,
             create_time=now, execute_time=now + timedelta(seconds=5),
             order_quantity=100, filled_quantity=100,
             order_price=10.0, filled_price=10.0,
             total_value=1000.0, filled_value=1000.0,
             commission=1.0, fill_ratio=1.0, contract_multiplier=1)
    d.update(kw)
    return SimpleNamespace(**d)


def test_analyzer_cross_account_same_order_id_not_deduped():
    a = _analyzer()
    r = a.analyze_order_execution(
        _orders=[_aorder('a1', 'o1'), _aorder('a2', 'o1')])
    assert r.total_orders == 2
    assert r.eligible_count == 2 and r.bad_count == 0
    assert r.coverage == 1.0


def test_analyzer_same_identity_duplicate_counted_bad():
    a = _analyzer()
    r = a.analyze_order_execution(
        _orders=[_aorder('a1', 'o1'), _aorder('a1', 'o1')])
    assert r.total_orders == 1
    assert r.eligible_count == 2 and r.bad_count == 1
    assert r.coverage == 0.5


def test_analyzer_missing_identity_bad_and_all_bad_preserved():
    a = _analyzer()
    r = a.analyze_order_execution(
        _orders=[_aorder('a1', 'o1'), _aorder(None, 'o2')])
    assert r.total_orders == 2 and r.bad_count == 1 and r.coverage == 0.5
    r2 = a.analyze_order_execution(_orders=[_aorder(None, 'o2')])
    assert r2.total_orders == 1
    assert r2.eligible_count == 1 and r2.bad_count == 1
    assert r2.coverage == 0.0


def test_analyzer_by_asset_dedup_no_double_count():
    a = _analyzer()
    r = a.analyze_by_asset_type(
        _orders=[_aorder('a1', 'o1'), _aorder('a1', 'o1')])
    one = r['stock_a']
    assert one.total_orders == 1
    assert one.eligible_count == 2 and one.bad_count == 1
    assert one.coverage == 0.5
    r2 = a.analyze_by_asset_type(
        _orders=[_aorder('a1', 'o1'), _aorder('a2', 'o1')])
    assert r2['stock_a'].total_orders == 2
    assert r2['stock_a'].coverage == 1.0


def test_analyzer_volume_all_bad_preserves_counts():
    a = _analyzer()
    r = a.analyze_volume(_orders=[
        _aorder('a1', 'o1', filled_quantity=-1),
        _aorder('a1', 'o2', filled_quantity=float('nan'))])
    assert r.eligible_count == 2 and r.bad_count == 2
    assert r.coverage == 0.0 and r.total_volume == 0


# ---------- 6 strategy_optimizer 终态 ----------
def _metrics():
    return SimpleNamespace(total_return=0.1, sharpe_ratio=1.0,
                           max_drawdown=0.1, win_rate=0.6)


def test_optimizer_completed_end_time_and_report_best():
    from backtest.strategy_optimizer import StrategyParameterOptimizer
    opt = StrategyParameterOptimizer()
    run = opt.optimize(lambda p: (_metrics(), float(p['x'])),
                       {'x': [1, 2]})
    assert run.status == 'completed' and run.end_time is not None
    rep1 = opt.get_optimization_report()
    rep2 = opt.get_optimization_report()
    assert rep1['assessed'] is True
    assert rep1['best_parameters'] == {'x': 2}
    assert rep1['duration_seconds'] == rep2['duration_seconds']
    assert opt.get_best_parameters() == [{'x': 2}, {'x': 1}]


def test_optimizer_failed_no_best_end_time_duration_stable():
    from backtest.strategy_optimizer import StrategyParameterOptimizer

    def boom(p):
        raise RuntimeError('boom')
    opt = StrategyParameterOptimizer()
    run = opt.optimize(boom, {'x': [1, 2]})
    assert run.status == 'failed' and run.best_result is None
    assert run.end_time is not None
    rep1 = opt.get_optimization_report()
    rep2 = opt.get_optimization_report()
    assert rep1['assessed'] is False
    assert rep1['best_parameters'] is None
    assert rep1['best_score'] is None and rep1['best_metrics'] is None
    assert rep1['duration_seconds'] == rep2['duration_seconds']
    assert opt.get_best_parameters() == []


def test_optimizer_manual_failed_run_report_hides_best():
    from backtest.strategy_optimizer import (OptimizationConfig,
                                             OptimizationResult,
                                             OptimizationRun,
                                             StrategyParameterOptimizer)
    opt = StrategyParameterOptimizer()
    run = OptimizationRun(
        run_id='r1', config=OptimizationConfig(),
        start_time=datetime.now() - timedelta(hours=1), status='failed',
        best_result=OptimizationResult({'x': 1}, _metrics(), 1.0, 1),
        results=[OptimizationResult({'x': 1}, _metrics(), 1.0, 1)])
    opt._current_run = run
    rep = opt.get_optimization_report()
    assert rep['assessed'] is False and rep['best_parameters'] is None
    assert rep['duration_seconds'] is None  # 终态无end_time不永增冒充
    assert opt.get_best_parameters() == []


def test_optimizer_partial_keeps_best():
    from backtest.strategy_optimizer import StrategyParameterOptimizer

    def obj(p):
        if p['x'] == 1:
            raise RuntimeError('bad combo')
        return _metrics(), float(p['x'])
    opt = StrategyParameterOptimizer()
    run = opt.optimize(obj, {'x': [1, 2]})
    assert run.status == 'partial' and run.end_time is not None
    rep = opt.get_optimization_report()
    assert rep['assessed'] is True and rep['best_parameters'] == {'x': 2}


# ---------- 7 strategy_engine 单策略缓存清理 ----------
def _engine(cache):
    from loguru import logger
    from core.strategy.strategy_engine import StrategyEngine
    e = StrategyEngine.__new__(StrategyEngine)
    e.logger = logger
    e.cache = cache
    return e


def test_clear_cache_per_strategy_via_clear_strategy():
    calls = []
    cache = SimpleNamespace(
        clear=lambda: calls.append('full'),
        clear_strategy=lambda name: calls.append(('one', name)) or 3)
    e = _engine(cache)
    assert e.clear_cache('s1') is True
    assert calls == [('one', 's1')]  # 不全清
    assert e.last_cache_clear_degraded is None


def test_clear_cache_unsupported_adapter_refuses_full_clear():
    calls = []
    cache = SimpleNamespace(clear=lambda: calls.append('full'))
    e = _engine(cache)
    assert e.clear_cache('s1') is False
    assert calls == []  # 拒绝全清冒充单策略清理
    assert e.last_cache_clear_degraded
    assert e.clear_cache('') is False and calls == []
    assert e.clear_cache() is True and calls == ['full']


def test_clear_cache_real_adapter_only_that_strategy():
    from core.adapters.legacy_cache_adapter import StrategyCacheAdapter
    from core.services.cache_service import CacheService
    svc = CacheService()
    svc.initialize()
    adapter = StrategyCacheAdapter(svc, 'strategy_test209')
    adapter.put('k1', 'v1', strategy_name='s1')
    adapter.put('k2', 'v2', strategy_name='s2')
    e = _engine(adapter)
    assert e.clear_cache('s1') is True
    assert adapter.get('k1') is None
    assert adapter.get('k2') == 'v2'
