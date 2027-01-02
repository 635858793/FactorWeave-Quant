"""迭代223 A路回归:身份门市场段/占位、订单缓存对账保护、
熔断布尔、缓存字节预算、校验器身份全等、过拟合降级披露、
策略重复互核/坏行隔离、信号坏行披露、嵌套候选递归校验。

口径:非法身份整批拒绝/degraded,合法裸码与带后缀同标的不误杀;
坏行计数+degraded/partial披露,不静默置0冒充正常。
(11 lifecycle ARCHIVED 语义待拍板,本文件不覆盖。)
"""
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace as NS

import numpy as np
import pandas as pd
import pytest


def _kdata(code, n=10):
    idx = pd.date_range(end=pd.Timestamp.now().normalize(),
                        periods=n, freq='B')
    return pd.DataFrame(
        {'open': [10.0] * n, 'high': [10.1] * n, 'low': [9.9] * n,
         'close': [10.0] * n, 'volume': [1000] * n,
         'code': [code] * n}, index=idx), idx


# ---- 1 execution_benchmarks 身份门 ----
@pytest.mark.parametrize('code', ['000001.SH', '600000.SZ', '600000.XX',
                                  'UNKNOWN', 'PENDING'])
def test_benchmark_identity_bad_rejected(code):
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    df, idx = _kdata(code)
    b = ExecutionBenchmarks()
    assert b.calculate_twap(df, idx[0].to_pydatetime(),
                            idx[-1].to_pydatetime()) is None
    assert b.last_twap_coverage == 0.0 and b.last_twap_degraded
    assert b.calculate_vwap(df, idx[0].to_pydatetime(),
                            idx[-1].to_pydatetime()) is None
    assert b.last_vwap_coverage == 0.0 and b.last_vwap_degraded


@pytest.mark.parametrize('code', ['600000.SH', '000001.SZ', '600000',
                                  '000001'])
def test_benchmark_identity_legit_ok(code):
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    df, idx = _kdata(code)
    b = ExecutionBenchmarks()
    assert b.calculate_twap(df, idx[0].to_pydatetime(),
                            idx[-1].to_pydatetime()) == pytest.approx(10.0)
    assert b.last_twap_coverage == 1.0 and not b.last_twap_degraded


def test_benchmark_cross_column_and_symbol_identity():
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    df, idx = _kdata('000001')
    df['symbol'] = '000001.SH'  # 裸码桥接错市场
    b = ExecutionBenchmarks()
    assert b.calculate_twap(df, idx[0].to_pydatetime(),
                            idx[-1].to_pydatetime()) is None
    df2, _ = _kdata('600000')
    df2['symbol'] = '600000.SH'  # 裸码+正确后缀合法
    assert b.calculate_twap(df2, idx[0].to_pydatetime(),
                            idx[-1].to_pydatetime()) is not None
    assert ExecutionBenchmarks._identity_bad(df2, 'UNKNOWN') is True
    assert ExecutionBenchmarks._identity_bad(df2, '600000') is False
    assert ExecutionBenchmarks._identity_bad(df2, '600000.SH') is False


# ---- 2 signal_generator 身份门 ----
def _signal_gen(signals=None):
    from backtest.strategy.signal_generator import SignalGenerator
    gen = SignalGenerator()
    gen._registry = object()
    gen._engine = NS(execute_strategy=lambda *a, **k: (
        signals or [], {'success': True,
                        'signals_count': len(signals or [])}))
    return gen


@pytest.mark.parametrize('code', ['000001.SH', 'UNKNOWN', '600000.XX'])
def test_signal_generator_bad_identity_rejected(code):
    df, _ = _kdata(code)
    df['close'] = 10.0
    with pytest.raises(RuntimeError):
        _signal_gen().generate_signals(df, 'S')


def test_signal_generator_legit_and_signal_identity():
    df, idx = _kdata('000001')
    out = _signal_gen().generate_signals(df, 'S')
    assert (out['signal'] == 0).all()
    # 信号身份错市场段不得靠裸码桥接
    sig = NS(metadata={'symbol': '000001.SH'}, symbol=None,
             strategy_name='S', confidence=0.5, price=10.0,
             timestamp=idx[-1], signal_type=NS(value='buy'))
    with pytest.raises(RuntimeError):
        _signal_gen([sig]).generate_signals(df, 'S')
    sig2 = NS(metadata={'symbol': '000001.SZ'}, symbol=None,
              strategy_name='S', confidence=0.5, price=10.0,
              timestamp=idx[-1], signal_type=NS(value='buy'))
    out2 = _signal_gen([sig2]).generate_signals(df, 'S')
    assert out2['signal'].iloc[-1] == 1


# ---- 3 order_cache ----
def _order(oid='o1', status='submitted', metadata=None, **kw):
    d = dict(order_id=oid, asset_type='stock_a', account_id='a1',
             stock_code='600000.SH', order_quantity=100,
             order_price=10.0, filled_quantity=0, filled_price=0.0,
             order_status=status, metadata=metadata or {},
             update_time=None, strategy_id='s1')
    d.update(kw)
    return NS(**d)


def test_order_cache_reconcile_markers_protected():
    from core.trading.order_cache import OrderCache
    c = OrderCache()
    md = {'fill_pending_reconcile': True, 'reconcile_pending': True,
          'pending_reconcile': True, 'funds_settlement_pending': True,
          'reconciliation_required': True, 'persist_pending': True,
          'custom_reconcile_pending': True}
    assert c.set(_order(metadata=dict(md))) is True
    assert c.set(_order(metadata={})) is True  # 后到快照抹除
    got = c.get('o1')
    for k in md:
        assert got.metadata.get(k) is True, k


def test_order_cache_terminal_reserved_amount_immutable():
    from core.trading.order_cache import OrderCache
    c = OrderCache()
    base = dict(status='filled', filled_quantity=100,
                filled_price=10.0)
    assert c.set(_order(metadata={'reserved_amount': 1000.0},
                        **base)) is True
    assert c.set(_order(metadata={'reserved_amount': 9999.0},
                        **base)) is False  # 终态改账拒绝
    assert c.set(_order(metadata={}, **base)) is False  # 抹除拒绝
    assert c.set(_order(metadata={'reserved_amount': 1000.0},
                        **base)) is True  # 同值放行
    assert c.get('o1').metadata['reserved_amount'] == 1000.0


def test_order_cache_fractional_quantity_rejected():
    from core.trading.order_cache import OrderCache
    c = OrderCache()
    assert c.set(_order('o1', order_quantity=100.5)) is False
    assert c.set(_order('o2', filled_quantity=10.5)) is False
    assert c.set(_order('o3', order_quantity=100.0)) is True


# ---- 4 circuit breaker enable_* ----
@pytest.mark.parametrize('field', ['enable_slow_call_trip',
                                   'enable_adaptive_threshold',
                                   'enable_degradation'])
@pytest.mark.parametrize('bad', ['yes', '2', 2, 'garbage', 'on', None])
def test_circuit_breaker_illegal_bool_raises(field, bad):
    from core.risk.enhanced_circuit_breaker import CircuitBreakerConfig
    with pytest.raises(ValueError):
        CircuitBreakerConfig(**{field: bad})


@pytest.mark.parametrize('val,expected', [(True, True), (False, False),
                                          ('true', True), ('false', False),
                                          ('1', True), ('0', False),
                                          (1, True), (0, False)])
def test_circuit_breaker_legal_bool_ok(val, expected):
    from core.risk.enhanced_circuit_breaker import CircuitBreakerConfig
    assert CircuitBreakerConfig(
        enable_degradation=val).enable_degradation is expected


# ---- 5 SmartDataCache ----
class _Expander:
    """pickle 小、deepcopy 膨胀的不对称对象。"""
    def __deepcopy__(self, memo):
        return b'x' * (10 * 1024 * 1024)

    def __reduce_ex__(self, protocol):
        return (bytes, (b'',))


def test_smart_cache_deepcopy_expansion_rejected():
    from backtest.async_io_manager import SmartDataCache
    sc = SmartDataCache(max_memory_mb=1)
    assert sc.put('k', b'old') is True
    assert sc.put('k', _Expander()) is False  # 超限不动旧条目
    assert sc.get('k') == b'old'
    assert sc.get_stats()['cache_size'] == 1
    assert sc.put('big', b'x' * (2 * 1024 * 1024)) is False
    assert sc.put('ok', b'x' * 1024) is True


def test_smart_cache_decimal_key_and_expired_stats():
    import time
    from backtest.async_io_manager import SmartDataCache
    sc = SmartDataCache(max_memory_mb=1)
    assert sc.put(Decimal('NaN'), 1) is False
    assert sc.put((Decimal('Infinity'),), 1) is False
    assert sc.put(Decimal('1.5'), 'v') is True
    assert sc.get(Decimal('1.5')) == 'v'
    sc2 = SmartDataCache(max_memory_mb=1)
    assert sc2.put('a', b'x' * 100, ttl=0) is True
    time.sleep(0.02)
    stats = sc2.get_stats()
    assert stats['cache_size'] == 0 and stats['memory_usage_mb'] == 0.0


# ---- 6 backtest_validator 身份全等 ----
def _validator_data(code='000001', n=60):
    idx = pd.date_range(end=pd.Timestamp.now().normalize(),
                        periods=n, freq='B')
    close = 10 + np.sin(np.arange(n) / 5.0)
    sig = np.zeros(n, dtype=int)
    sig[::10] = 1
    return pd.DataFrame(
        {'open': close, 'high': close * 1.01, 'low': close * 0.99,
         'close': close, 'volume': [10000] * n, 'signal': sig,
         'code': [code] * n}, index=idx), idx


@pytest.mark.parametrize('stock_code', ['000001.SH', '600000.XX',
                                        'UNKNOWN', 'PENDING'])
def test_validator_stock_code_illegal_error(stock_code):
    from backtest.backtest_validator import (
        ProfessionalBacktestValidator, BacktestValidationLevel)
    df, _ = _validator_data('000001')
    r = ProfessionalBacktestValidator(
        BacktestValidationLevel.BASIC).validate_backtest_data(
            df, stock_code=stock_code)
    assert r.is_valid is False
    assert any('stock_code' in e or '身份' in e for e in r.errors)


@pytest.mark.parametrize('stock_code', ['000001.SZ', '000001'])
def test_validator_bare_code_inferred_market_ok(stock_code):
    from backtest.backtest_validator import (
        ProfessionalBacktestValidator, BacktestValidationLevel)
    df, _ = _validator_data('000001')
    r = ProfessionalBacktestValidator(
        BacktestValidationLevel.BASIC).validate_backtest_data(
            df, stock_code=stock_code)
    assert not any('身份' in e or 'stock_code' in e for e in r.errors), \
        r.errors


def _trades(sym, idx, n=12):
    return [{'symbol': sym, 'price': 10.0 + i * 0.01, 'quantity': 100,
             'timestamp': str(idx[i].date()),
             'side': 'buy' if i % 2 == 0 else 'sell'}
            for i in range(n)]


@pytest.mark.parametrize('res_code,sym', [('000001', '000001.SH'),
                                          ('600000', '600000.XX'),
                                          ('600000.SH', 'UNKNOWN')])
def test_validator_trade_identity_illegal(res_code, sym):
    from backtest.backtest_validator import (
        ProfessionalBacktestValidator, BacktestValidationLevel)
    _, idx = _validator_data(res_code)
    n = len(idx)
    res = pd.DataFrame(
        {'equity': 100 * np.cumprod(1 + 0.001 * np.sin(np.arange(n))),
         'code': [res_code] * n}, index=idx)
    r = ProfessionalBacktestValidator(
        BacktestValidationLevel.BASIC).validate_backtest_results(
            res, _trades(sym, idx))
    assert r.is_valid is False and r.quality_score < 100
    assert any('trades' in e for e in r.errors)


@pytest.mark.parametrize('res_code,sym', [('000001', '000001.SZ'),
                                          ('000001.SZ', '000001'),
                                          ('600000.SH', '600000')])
def test_validator_trade_identity_legit(res_code, sym):
    from backtest.backtest_validator import (
        ProfessionalBacktestValidator, BacktestValidationLevel)
    _, idx = _validator_data(res_code)
    n = len(idx)
    res = pd.DataFrame(
        {'equity': 100 * np.cumprod(1 + 0.001 * np.sin(np.arange(n))),
         'code': [res_code] * n}, index=idx)
    r = ProfessionalBacktestValidator(
        BacktestValidationLevel.BASIC).validate_backtest_results(
            res, _trades(sym, idx))
    assert not any('trades' in e and ('坏' in e or '错票' in e)
                   for e in r.errors), r.errors


# ---- 7 overfitting WF 降级 ----
@pytest.mark.parametrize('wf', [
    {'aggregate_metrics': {'avg_sharpe': 0.9}, 'degraded': True},
    {'aggregate_metrics': {'avg_sharpe': 0.9}, 'status': 'unevaluated'},
    {'aggregate_metrics': {'avg_sharpe': 0.9}, 'skipped_windows': 3},
    {'aggregate_metrics': {'avg_sharpe': 0.9, 'degraded': True,
                           'unevaluated_windows': 2}},
    {'aggregate_metrics': {'avg_sharpe': 0.9}, 'partial': True},
])
def test_overfitting_wf_degraded_at_most_partial(wf):
    from backtest.strategy_optimizer import StrategyParameterOptimizer
    out = StrategyParameterOptimizer()._check_overfitting(
        {'sharpe_ratio': 1.0, 'train_bars': 1000, 'n_params': 2}, wf)
    assert out['status'] == 'partial'
    assert any('walk_forward' in w for w in out['warnings'])


def test_overfitting_wf_clean_evaluated():
    from backtest.strategy_optimizer import StrategyParameterOptimizer
    out = StrategyParameterOptimizer()._check_overfitting(
        {'sharpe_ratio': 1.0, 'train_bars': 1000, 'n_params': 2},
        {'aggregate_metrics': {'avg_sharpe': 0.9, 'degraded': False,
                               'unevaluated_windows': 0},
         'skipped_windows': 0, 'degraded': False})
    assert out['status'] == 'evaluated'


# ---- 8/9 strategy_manager ----
def _manager(cfgs):
    from core.trading.strategy_manager import StrategyManager
    m = StrategyManager()
    m._strategy_service = NS(
        get_all_strategy_configs=lambda: cfgs,
        get_strategy_config=lambda sid, owner_id='': cfgs[0])
    return m


def _cfg(sid='s1', owner='123', enabled=True, plugin='p'):
    return NS(strategy_id=sid, plugin_type=plugin,
              metadata={'owner_id': owner}, enabled=enabled)


def test_strategy_owner_type_bypass_conflict():
    cfgs = [_cfg(owner='123', enabled=True),
            _cfg(owner=123, enabled=False)]
    m = _manager(cfgs)
    assert m.get_strategy('s1', owner_id='123') is None
    m2 = _manager(cfgs)
    assert 's1' not in m2.get_all_strategies(owner_id='123')
    assert m2.last_conflicts == ['s1'] and m2.last_degraded


def test_strategy_whitespace_id_duplicate_conflict():
    cfgs = [_cfg(sid='s1', owner='', enabled=True),
            _cfg(sid=' s1 ', owner='', enabled=False)]
    m = _manager(cfgs)
    out = m.get_all_strategies()
    assert out == {} and m.last_conflicts == ['s1']
    m2 = _manager(cfgs)
    assert m2.get_strategy('s1') is None


def test_strategy_legit_normalized_query_ok():
    m = _manager([_cfg(owner='123', enabled=True)])
    s = m.get_strategy(' s1 ', owner_id=' 123 ')
    assert s is not None and s.strategy_id == 's1' and s.enabled
    m2 = _manager([_cfg(owner='123', enabled=True)])
    assert list(m2.get_all_strategies(owner_id='123')) == ['s1']
    assert m2.last_degraded is None


def test_strategy_bad_row_isolated_good_delivered():
    bad = NS(strategy_id='bad', metadata={'owner_id': ''},
             enabled=True)  # 缺 plugin_type
    good = _cfg(sid='good', owner='', enabled=True)
    m = _manager([bad, good])
    out = m.get_all_strategies()
    assert list(out) == ['good']
    assert m.last_skipped >= 1 and m.last_degraded
    assert 'skipped_bad_configs' in m.last_degraded


# ---- 10 signals 坏行披露 ----
def test_signal_filters_bad_rows_disclosed():
    from signals.signal_filters import (
        filter_signals_by_strength, filter_signals_by_market_regime)
    # iter224a:buy+sell 概率和>1 现标 prob_bad_rows 杀行,
    # 本用例测 signal 坏行披露,sell_prob 改合法值。
    df = pd.DataFrame({'signal': [2, np.nan, -2, 1],
                       'buy_prob': [0.9] * 4, 'sell_prob': [0.05] * 4})
    out = filter_signals_by_strength(df)
    assert list(out['filtered_signal']) == [0, 0, 0, 1]
    assert 'signal_bad_rows' in out.attrs['degraded']
    assert out.attrs['signal_bad_rows'] == 3
    assert out.attrs['partial'] is True
    df2 = pd.DataFrame({'signal': [1, 1, -1],
                        'market_state': [99, 0, 0]})
    out2 = filter_signals_by_market_regime(df2, regime_col='market_state')
    assert list(out2['filtered_by_regime']) == [0, 1, -1]
    assert 'market_state_bad_rows' in out2.attrs['degraded']
    assert out2.attrs['market_state_bad_rows'] == 1
    # 合法输入不误标
    df3 = pd.DataFrame({'signal': [1, -1], 'buy_prob': [0.9, 0.1],
                        'sell_prob': [0.1, 0.9]})
    out3 = filter_signals_by_strength(df3)
    assert 'degraded' not in out3.attrs


def test_signal_generation_market_state_bad_disclosed():
    from signals.signal_generation import (
        generate_enhanced_trading_signals, optimize_signal_generation)
    df = pd.DataFrame(
        {'date': ['2026-01-01', '2026-01-02', '2026-01-03'],
         'buy_prob': [0.9] * 3, 'sell_prob': [0.05] * 3,
         'market_state': [99, 0, 0]})
    out = generate_enhanced_trading_signals(df)
    assert out['signal'].iloc[0] == 0
    assert 'market_state_bad_rows' in out.attrs['degraded']
    assert out.attrs['market_state_bad_rows'] == 1
    assert out.attrs['partial'] is True and out.attrs['stale'] is True
    df_ok = df.copy()
    df_ok['market_state'] = [0, 0, 0]
    out_ok = generate_enhanced_trading_signals(df_ok)
    assert 'degraded' not in out_ok.attrs
    df_opt = pd.DataFrame(
        {'buy_prob': [0.9] * 3, 'sell_prob': [0.05] * 3,
         'hold_prob': [0.05] * 3, 'market_state': [99, 0, 0]})
    out_opt = optimize_signal_generation(df_opt)
    assert 'market_state_invalid' in out_opt.attrs['degraded']
    assert out_opt.attrs['market_state_bad_rows'] == 1


# ---- 12 ParameterGrid 嵌套候选 ----
@pytest.mark.parametrize('grid', [
    {'x': [[float('nan')]]},
    {'x': [[True]]},
    {'x': [[1], [1]]},
    {'x': [{'x': float('inf')}]},
    {'x': [(float('-inf'),)]},
    {'x': {'values': [[float('nan')]]}},
])
def test_parameter_grid_nested_poison_rejected(grid):
    from backtest.strategy_optimizer import ParameterGrid
    with pytest.raises(ValueError):
        ParameterGrid(grid).generate()


def test_parameter_grid_nested_legit_ok():
    from backtest.strategy_optimizer import ParameterGrid
    assert ParameterGrid({'x': [[1, 2], [3]]}).generate() == [
        {'x': [1, 2]}, {'x': [3]}]
    assert ParameterGrid({'x': [{'a': 1}, {'a': 2}]}).generate() == [
        {'x': {'a': 1}}, {'x': {'a': 2}}]
