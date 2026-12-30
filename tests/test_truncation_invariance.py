# -*- coding: utf-8 -*-
"""截断不变性:未来数据扰动不得改变前缀持仓/净值(前视行为化守卫)。"""
import os

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _data(n=300, seed=7):
    rng = np.random.default_rng(seed)
    prices = 100.0 * np.cumprod(1 + rng.normal(0, 0.01, n))
    signals = np.zeros(n)
    signals[::37] = 1
    signals[18::37] = -1
    return prices, signals


def _check(core):
    prices, signals = _data()
    pos, cap, ret = core(prices, signals, 100000.0, 1.0)
    cut = 150
    pos2, cap2, ret2 = core(prices[:cut], signals[:cut], 100000.0, 1.0)
    assert np.allclose(pos[:cut], pos2)
    assert np.allclose(cap[:cut], cap2)
    assert np.allclose(ret[:cut], ret2)
    # 未来扰动:前缀不变
    p3 = prices.copy(); p3[cut:] *= 3.0
    s3 = signals.copy(); s3[cut:] *= -1
    pos3, cap3, _ = core(p3, s3, 100000.0, 1.0)
    assert np.allclose(pos[:cut], pos3[:cut])
    assert np.allclose(cap[:cut], cap3[:cut])
    # 同 bar 信号不成交,次 bar 成交
    sig = np.zeros(50); sig[10] = 1
    pos4, _, _ = core(np.full(50, 10.0), sig, 100000.0, 1.0)
    assert pos4[10] == 0 and pos4[11] > 0


def test_jit_core_truncation_invariance():
    from backtest.jit_optimizer import optimized_backtest_core
    _check(optimized_backtest_core)


def test_ultra_core_truncation_invariance():
    from backtest.ultra_performance_optimizer import UltraPerformanceOptimizer
    _check(UltraPerformanceOptimizer._ultra_fast_backtest_core)
