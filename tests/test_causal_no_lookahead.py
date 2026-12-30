"""前视行为守卫:截断/未来扰动前缀不变,同bar信号次bar成交。"""
import numpy as np
import pandas as pd


def _frame(n=300, seed=7):
    rng = np.random.default_rng(seed)
    prices = 100.0 * np.cumprod(1 + rng.normal(0, 0.01, n))
    signals = np.zeros(n); signals[::37] = 1; signals[18::37] = -1
    return pd.DataFrame({'close': prices, 'signal': signals})


def _check_engine(run):
    df = _frame(); cut = 150
    full = run(df); pref = run(df.iloc[:cut].copy())
    assert np.allclose(full['position'].values[:cut], pref['position'].values)
    assert np.allclose(full['capital'].values[:cut], pref['capital'].values)
    df3 = df.copy(); df3.loc[cut:, 'close'] *= 3; df3.loc[cut:, 'signal'] *= -1
    pert = run(df3)
    assert np.allclose(full['position'].values[:cut], pert['position'].values[:cut])
    sig = pd.DataFrame({'close': np.full(50, 10.0),
                        'signal': [1.0 if i == 10 else 0.0 for i in range(50)]})
    out = run(sig)
    assert out['position'].values[10] == 0 and out['position'].values[11] > 0


def test_vectorized_engine_no_lookahead():
    from backtest.backtest_optimizer import VectorizedBacktestEngine
    eng = VectorizedBacktestEngine()
    _check_engine(lambda d: eng.run_vectorized_backtest(d))


def test_vectorized_risk_engine_no_lookahead():
    from backtest.backtest_optimizer import VectorizedBacktestEngine
    eng = VectorizedBacktestEngine()
    _check_engine(lambda d: eng.run_vectorized_backtest_with_risk(d))


def test_market_regime_no_lookahead():
    from signals.market_regime import detect_market_regime
    df = _frame(); cut = 150
    full = detect_market_regime(df, window=20, regime_window=5)
    pref = detect_market_regime(df.iloc[:cut].copy(), window=20, regime_window=5)
    assert np.allclose(full['market_state'].values[:cut], pref['market_state'].values, equal_nan=True)  # warmup未知NaN
    df3 = df.copy(); df3.loc[cut:, 'close'] *= 0.2
    pert = detect_market_regime(df3, window=20, regime_window=5)
    assert np.allclose(full['market_state'].values[:cut], pert['market_state'].values[:cut], equal_nan=True)
