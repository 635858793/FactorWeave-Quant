"""Causal backtest guards: no same-bar execution, no future-return filtering."""
import pathlib
ROOT = pathlib.Path(__file__).resolve().parents[1]

def test_backtest_cores_execute_prior_bar_signal():
    for rel in ["backtest/backtest_optimizer.py","backtest/jit_optimizer.py","backtest/ultra_performance_optimizer.py"]:
        src=(ROOT/rel).read_text(encoding="utf-8",errors="ignore")
        assert "signal = signals[i]" not in src, rel
        assert "signals[i-1]" in src, rel

def test_market_regime_no_future_cancel():
    src=(ROOT/"signals/market_regime.py").read_text(encoding="utf-8",errors="ignore")
    assert "shift(-5)" not in src
    assert "future_5d_ret" not in src
