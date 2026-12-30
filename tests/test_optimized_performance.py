"""统一引擎性能/风控回归 (1000轮2批次1 真断言改造)。

旧版 50 万行只 print 耗时无断言且超时。现默认小规模真断言结果
结构与风控退出, 大规模档位标 slow 手动跑。
"""
import time

import numpy as np
import pandas as pd
import pytest


def create_test_data(n_rows: int, seed: int = 42) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.date_range('2020-01-01', periods=n_rows, freq='5min')
    prices = np.maximum(100 + np.cumsum(rng.standard_normal(n_rows) * 0.5), 10)
    data = pd.DataFrame({
        'date': dates, 'open': prices, 'high': prices, 'low': prices,
        'close': prices, 'volume': rng.integers(1000, 100000, n_rows),
        'signal': rng.choice([-1, 0, 1], size=n_rows, p=[0.1, 0.8, 0.1]),
    })
    return data.set_index('date')


def test_optimized_engine():
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    for size in (1000, 10000):
        data = create_test_data(size)
        for risk in (dict(stop_loss_pct=None, take_profit_pct=None,
                          max_holding_periods=None),
                     dict(stop_loss_pct=0.05, take_profit_pct=0.10,
                          max_holding_periods=10)):
            engine = UnifiedBacktestEngine(use_vectorized_engine=True,
                                           auto_select_engine=True,
                                           execution_model='fixed')
            start = time.perf_counter()
            result = engine.run_backtest(
                data, signal_col='signal', price_col='close',
                initial_capital=100000, **risk)
            elapsed = time.perf_counter() - start
            assert isinstance(result, dict) and len(result['equity_curve']) == size
            assert elapsed < 30, f"{size} rows took {elapsed:.1f}s"


@pytest.mark.slow
def test_optimized_engine_large():
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    data = create_test_data(250000)
    engine = UnifiedBacktestEngine(use_vectorized_engine=True)
    result = engine.run_backtest(data, signal_col='signal', price_col='close',
                                 initial_capital=100000, stop_loss_pct=0.05,
                                 take_profit_pct=0.10, max_holding_periods=10)
    assert len(result['equity_curve']) == 250000


def test_risk_functions():
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    n = 5000
    dates = pd.date_range('2020-01-01', periods=n, freq='5min')
    prices = np.zeros(n)
    prices[0] = 100
    for i in range(1, n):
        prices[i] = prices[i - 1] * (0.99 if i % 50 < 25 else 1.005)
    signals = np.zeros(n)
    signals[100] = 1
    data = pd.DataFrame({'date': dates, 'close': prices,
                         'signal': signals}).set_index('date')
    engine = UnifiedBacktestEngine(use_vectorized_engine=True)
    result = engine.run_backtest(
        data, signal_col='signal', price_col='close', initial_capital=100000,
        stop_loss_pct=0.03, take_profit_pct=None, max_holding_periods=None)
    assert isinstance(result, dict) and len(result['equity_curve']) == n
    reasons = [t.get('exit_reason') for t in result.get('trades', [])]
    assert any(r and 'stop' in str(r).lower() or '止损' in str(r)
               for r in reasons), f"止损应触发退出, trades={reasons}"
