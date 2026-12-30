"""批次8 策略P0/P1 回归: 未来函数/死阈值/假参数/两路径等价/JIT NaN。"""
import numpy as np
import pandas as pd
import pytest


def _vshape(n=200):
    t = np.arange(n)
    close = 100 - 0.3 * np.minimum(t, 80) + 0.35 * np.maximum(t - 80, 0) + np.sin(t / 3)
    return pd.DataFrame(
        {'open': close, 'high': close + .5, 'low': close - .5, 'close': close,
         'volume': np.full(n, 1000.), 'code': 'TEST'},
        index=pd.date_range('2025-01-01', periods=n))


def test_intelligent_atr_causal_and_cache_no_cross_stock():
    from analysis.intelligent_signal_calculator_optimized import IntelligentSignalCalculatorOptimized
    from analysis.pattern_base import SignalType
    calc = IntelligentSignalCalculatorOptimized(); calc.clear_cache()
    df = _vshape()
    a = calc._analyze_trend(df, 60)
    df2 = df.copy(); df2.iloc[61:, df2.columns.get_loc('high')] *= 3  # 未来 bar 改动
    calc.clear_cache()
    b = calc._analyze_trend(df2, 60)
    assert a == b  # ATR 不再取全样本尾部
    k1 = calc._get_cache_key(df, 60)
    df3 = df.copy(); df3['code'] = 'OTHER'
    assert calc._get_cache_key(df3, 60) != k1  # 缓存不串股
    df4 = df.copy(); df4.iloc[60, df4.columns.get_loc('high')] += 5
    assert calc._get_cache_key(df4, 60) != k1  # high 变化也失效


def test_pattern_direction_keyword_not_swallowed():
    from analysis.intelligent_signal_calculator_optimized import IntelligentSignalCalculatorOptimized
    from analysis.pattern_base import SignalType
    c = IntelligentSignalCalculatorOptimized()
    assert c._get_pattern_intrinsic_signal('看涨吞没', '') == SignalType.BUY
    assert c._get_pattern_intrinsic_signal('乌云盖顶', '') == SignalType.SELL
    assert c._get_pattern_intrinsic_signal('看跌吞没', '') == SignalType.SELL
    assert c._get_pattern_intrinsic_signal('双重底', '') == SignalType.BUY


def test_pattern_confirmation_not_before_extreme_known():
    from analysis.pattern_recognition import PatternRecognizer
    df = _vshape(120)
    rec = PatternRecognizer()
    for name in ('_detect_double_top', '_detect_double_bottom',
                 '_detect_head_shoulders_top', '_detect_triple_top'):
        for r in getattr(rec, name)(df):
            assert r['index'] >= r['start_index']
            assert r['end_index'] == r['index']


def test_builtin_strategies_actually_signal():
    from core.strategy.builtin_strategies import MAStrategy, RSIStrategy, KDJStrategy
    df = _vshape()
    for cls in (MAStrategy, RSIStrategy, KDJStrategy):
        sig = cls().generate_signals(df.copy())
        assert len(sig) >= 1, cls.__name__
        assert all(0.6 <= float(s.confidence) <= 0.9 for s in sig)


def test_pattern_strategy_field_fix():
    from core.strategy.builtin_strategies import PatternAnalysisStrategy
    # 锤头线构造: 小实体长下影
    n = 60; close = np.full(n, 100.0)
    df = pd.DataFrame({'open': close, 'high': close + 0.1, 'low': close - 0.1,
                       'close': close, 'volume': np.full(n, 1000.), 'code': 'TEST'},
                      index=pd.date_range('2025-01-01', periods=n))
    df.iloc[30] = [100.0, 100.05, 97.0, 100.1, 1000., 'TEST']
    sig = PatternAnalysisStrategy().generate_signals(df)
    assert any(s.signal_type.value == 'buy' for s in sig)


def test_enhanced_three_entrances_and_equivalence():
    from core.signal.factory import SignalFactory
    df = _vshape()
    sig = SignalFactory.create_signal('enhanced', {'n_fast': 5, 'n_slow': 20})
    batch = sig.calculate_signals_batch(df)
    assert batch.max() >= 0.4  # 阈值量纲可达
    s2 = SignalFactory.create_signal('enhanced', {'n_fast': 5, 'n_slow': 20})
    vals = [s2._calculate(df.iloc[:i + 1]) for i in range(len(df))]
    assert np.max(np.abs(np.array(vals) - batch)) == 0.0  # 实时=批量
    assert len(sig.calculate(df, 'TEST')) >= 1
    assert sig.calculate_signal(df)['signal'] == batch[-1]
    with pytest.raises(ValueError):
        SignalFactory.create_signal('enhanced', {'kdj_n': 9})  # 假参数报错
    with pytest.raises(ValueError):
        sig.update_params(unknown_param=1)


def test_indicator_single_source():
    from core.indicator_adapter import calc_macd as a, calc_rsi as b, calc_boll as d
    from core.indicators.indicators_algorithm import calc_macd as a2, calc_rsi as b2, calc_boll as d2
    c = pd.Series(100 + np.cumsum(np.random.default_rng(1).normal(0, 1, 80)))
    assert np.allclose(a(c)[0].dropna(), a2(c)[0].dropna())
    assert np.allclose(b(c).dropna(), b2(c).dropna())
    assert np.allclose(d(c)[1].dropna(), d2(c)[1].dropna())


def test_jit_nan_not_poisoned():
    from core.indicators.jit_indicators import (calculate_sma_jit, calculate_ema_jit,
        calculate_rsi_jit, calculate_macd_jit, calculate_atr_jit)
    x = np.linspace(100, 120, 60); x[30] = np.nan
    for y in (calculate_sma_jit(x, 10), calculate_ema_jit(x, 10),
              calculate_rsi_jit(x, 14), calculate_macd_jit(x)[0],
              calculate_atr_jit(x + 1, x - 1, x, 14)):
        assert np.isnan(y[30]) and np.isfinite(y[-5:]).all()


def test_vwap_signal_lagged_one_bar():
    from examples.strategies.vwap_mean_reversion_strategy import VWAPMeanReversionStrategy
    n = 30; close = np.full(n, 100.0); close[10] = 90.0
    df = pd.DataFrame({'close': close, 'high': close + 1, 'low': close - 1,
                       'volume': np.full(n, 1000.), 'vwap': np.full(n, 100.0),
                       'amount': np.full(n, 100000.), 'turnover_rate': np.full(n, 1.0),
                       'datetime': pd.date_range('2025-01-01', periods=n)})
    out = VWAPMeanReversionStrategy().generate_signals(df.copy())
    assert not out['buy_signal'].iloc[10] and out['buy_signal'].iloc[11]


def test_momentum_plugin_adj_only_and_transition():
    from plugins.strategies.adj_momentum_plugin import AdjMomentumPlugin
    n = 80; close = 100 + np.arange(n) * 0.5
    df = pd.DataFrame({'adj_close': close}, index=pd.date_range('2025-01-01', periods=n))
    p = AdjMomentumPlugin(); p._parameters = {'lookback_period': 10, 'signal_strength_threshold': 0.01}
    sig = p.generate_signals(df)
    assert len(sig) == 1 and sig[0].signal_type.value == 'buy'  # 不 KeyError, 不重复发
    assert 'momentum' not in df.columns  # 不污染输入


def test_adaptive_paths_equivalent_and_no_fake_perf():
    from plugins.strategies.adaptive_strategy import AdaptivePandasStrategy
    rng = np.random.default_rng(7); n = 600
    close = 100 + np.cumsum(rng.normal(0, 1, n))
    df = pd.DataFrame({'open': close, 'high': close + 1, 'low': close - 1,
                       'close': close, 'volume': np.full(n, 1000.)},
                      index=pd.date_range('2023-01-01', periods=n))
    a = AdaptivePandasStrategy(); a.set_parameter('vectorized_enabled', True)
    b = AdaptivePandasStrategy(); b.set_parameter('vectorized_enabled', False)
    kv = [(str(s.timestamp), s.signal_type.value) for s in a.generate_signals(df.copy())]
    kl = [(str(s.timestamp), s.signal_type.value) for s in b.generate_signals(df.copy())]
    assert kv == kl and len(kv) >= 1
    # 回测不截断: 早期信号存在 (600根旧版只看最后200)
    assert kv[0][0] < '2023-06-01'
    perf = a.calculate_performance(None)
    assert perf.total_return == 0.0 and perf.total_trades == 0
    # 参数回显: default 不随当前值变
    a.set_parameter('ma_period', 30)
    info = a.get_strategy_info()
    mp = [p for p in info.parameters if p.name == 'ma_period'][0]
    assert mp.default_value == 20
    assert not any(p.name == 'ta_lib_available' for p in info.parameters)


def test_engine_apply_params_rejects_unknown():
    from core.strategy.strategy_engine import StrategyEngine
    from core.strategy.builtin_strategies import MAStrategy
    st = MAStrategy()
    assert StrategyEngine._apply_params(st, {'short_period': 7}) == []
    assert st.get_parameter('short_period') == 7
    assert StrategyEngine._apply_params(st, {'nope': 1}) == ['nope']
    assert StrategyEngine._apply_params(st, {'short_period': 99999}) == ['short_period']
