"""Batch5 (401-500) quant core: win_rate, WF purge/carry, panel
drawdown seed / limit-block / dividend tax / liquidation, stamp tax
history, unified limit-cross block + stop label."""
import numpy as np
import pandas as pd
import pytest

from core.cost_model import (DEFAULT_COST_MODEL, CostModel,
                             stamp_tax_rate_for_date)


def test_stamp_tax_history_segmentation():
    assert stamp_tax_rate_for_date("2023-08-27") == 0.001
    assert stamp_tax_rate_for_date("2023-08-28") == 0.0005
    assert stamp_tax_rate_for_date("20200101") == 0.001
    cm = DEFAULT_COST_MODEL
    assert cm.fees(100_000, is_sell=True,
                   trade_date="2022-01-04").stamp_tax == pytest.approx(100)
    assert cm.fees(100_000, is_sell=True,
                   trade_date="2024-01-04").stamp_tax == pytest.approx(50)
    # custom rate respected for all dates; buy side never pays
    custom = CostModel(stamp_tax_pct=0.002)
    assert custom.fees(100_000, is_sell=True,
                       trade_date="2022-01-04").stamp_tax == pytest.approx(200)
    assert cm.fees(100_000, is_sell=False,
                   trade_date="2022-01-04").stamp_tax == 0.0
    # non-date index does not crash / pick cheaper silently beyond base
    assert cm.fees(100_000, is_sell=True, trade_date=7).stamp_tax == \
        pytest.approx(50)


def _optimizer():
    from backtest.backtest_optimizer import ParallelBacktestEngine
    return ParallelBacktestEngine()


def test_win_rate_not_constant_zero():
    eng = _optimizer()
    # one winning closed trade, one losing
    df = pd.DataFrame({
        "position": [0, 100, 100, 0, 0, 100, 0],
        "capital": [1000, 990, 1100, 1100, 1100, 1050, 900],
        "returns": [0, -0.01, 0.11, 0, 0, -0.045, -0.14],
    })
    assert eng._calculate_optimization_metric(df, "win_rate") == 0.5
    flat = df.assign(position=0)
    assert eng._calculate_optimization_metric(flat, "win_rate") == 0.0
    with pytest.raises(ValueError):
        eng._calculate_optimization_metric(df, "bogus_metric")


def test_walk_forward_purge_and_warmup_carry():
    eng = _optimizer()
    n = 120
    dates = pd.date_range("2024-01-01", periods=n, freq="B")
    close = 10 + np.cumsum(np.full(n, 0.05))
    data = pd.DataFrame({"date": dates, "close": close,
                         "volume": np.full(n, 1e6)})

    def strategy(df, fast=5):
        out = df.copy()
        ma = out["close"].rolling(fast).mean()
        out["signal"] = np.where(out["close"] > ma, 1.0, 0.0)
        out.loc[out.index[:fast], "signal"] = 0.0
        # periodic sells so trades close inside every segment
        idx = np.arange(len(out))
        out.loc[idx % 30 == 29, "signal"] = -1.0
        return out

    res = eng.optimize_strategy_parameters(
        data, strategy, {"fast": [3, 10]},
        optimization_metric="win_rate", cv_folds=3, purge_bars=5)
    assert res["best_params"] is not None
    assert res["purge_bars"] == 5
    for r in res["all_results"]:
        assert r["selection_basis"] == "train_union_segment"
        # 只评最后一折 holdout(前折在选参段内冒充 OOS 已改),
        # 单折 score_std 未评估为 None 不编造 0 稳定
        assert len(r["test_fold_scores"]) == 1
        assert r["score_std"] is None
        assert r["oos_available"] is True
        assert r["strategy_saw_full_sample"] is True
    # winning strategy on a rising series: win_rate must be > 0 for
    # at least the best combo (was identically 0.0 before)
    assert res["best_score"] > 0


def test_panel_drawdown_seeded_with_initial_capital():
    from backtest.panel_engine import PanelResult
    eq = np.array([[90_000.0], [95_000.0], [80_000.0]])
    r = PanelResult(equity=eq, positions=np.zeros((3, 1)),
                    trade_count=np.zeros(1, dtype=int),
                    fees_paid=np.zeros(1), div_received=np.zeros(1),
                    codes=["600519"], cash_end=np.array([80_000.0]),
                    last_mark=np.array([10.0]))
    perf = r.performance(100_000)
    # peak=100k initial -> dd=(100-80)/100=20%, not (95-80)/95
    assert perf["max_drawdown"][0] == pytest.approx(0.20)


def test_panel_limit_slippage_cross_blocks_not_clamps():
    from backtest.panel_engine import run_panel_backtest
    # prev close 10 -> limit up 11.0; open 10.995 is below limit
    # (can_buy) but +0.1% slippage crosses 11.0: old code clamped
    # fill at 11.0, now no fill that bar, pending retries next bar.
    open_p = np.array([[10.0], [10.995], [10.5], [10.5]])
    close_p = np.array([[10.0], [10.99], [10.5], [10.5]])
    signals = np.array([[1.0], [0], [0], [0]])
    r = run_panel_backtest(["600519"], open_p, close_p, signals,
                           volume=np.full((4, 1), 1e6))
    assert r.positions[1, 0] == 0
    assert r.positions[2, 0] > 0
    assert r.trade_count[0] == 1


def test_panel_dividend_tax_and_liquidation():
    from backtest.panel_engine import run_panel_backtest
    open_p = np.array([[10.0], [10.0], [10.0], [10.0]])
    close_p = open_p.copy()
    signals = np.array([[1.0], [0], [0], [0]])
    div = np.zeros((4, 1)); div[2, 0] = 1.0
    dates = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]
    r = run_panel_backtest(["600519"], open_p, close_p, signals,
                           volume=np.full((4, 1), 1e6), cash_div=div,
                           dates=dates, initial_capital=100_000)
    # held 1 day -> 20% dividend tax
    assert r.div_tax_paid[0] == pytest.approx(r.div_gross[0] * 0.20)
    perf = r.performance(100_000)
    # open position at end: liquidation < mark, costs deducted
    assert perf["liquidation_equity"][0] < perf["final_equity"][0]
    assert perf["liquidation_cost"][0] > 0
    assert perf["total_return"][0] < perf["mark_total_return"][0]
    # long holding >365d -> 0% tax
    dates2 = ["2022-01-03", "2022-01-04", "2023-06-01", "2023-06-02"]
    r2 = run_panel_backtest(["600519"], open_p, close_p, signals,
                            volume=np.full((4, 1), 1e6), cash_div=div,
                            dates=dates2, initial_capital=100_000)
    assert r2.div_tax_paid[0] == pytest.approx(0.0)


def test_panel_stamp_tax_history_by_dates():
    from backtest.panel_engine import run_panel_backtest
    open_p = np.array([[10.0], [10.0], [10.0], [10.0]])
    signals = np.array([[1.0], [-1.0], [0], [0]])
    kw = dict(volume=np.full((4, 1), 1e6), initial_capital=100_000)
    pre = run_panel_backtest(["600519"], open_p, open_p.copy(), signals,
                             dates=["2022-01-03", "2022-01-04",
                                    "2022-01-05", "2022-01-06"], **kw)
    post = run_panel_backtest(["600519"], open_p, open_p.copy(), signals,
                              dates=["2024-01-02", "2024-01-03",
                                     "2024-01-04", "2024-01-05"], **kw)
    # sell stamp 0.1% pre-cut vs 0.05% post: pre fees higher by
    # ~0.05% of ~100k trade value
    assert pre.fees_paid[0] - post.fees_paid[0] == pytest.approx(50, abs=2)


def test_vectorized_limit_cross_blocks_and_stamp_history():
    from backtest.backtest_optimizer import VectorizedBacktestEngine
    eng = VectorizedBacktestEngine()
    df = pd.DataFrame({
        "date": pd.to_datetime(["2022-01-03", "2022-01-04",
                                "2022-01-05", "2022-01-06"]),
        "close": [10.0, 10.995, 10.5, 10.5],
        "signal": [1.0, 0, 0, 0],
        "volume": [1e6] * 4,
    })
    out = eng.run_vectorized_backtest(df)
    assert out["position"].iloc[1] == 0  # slippage crosses limit-up
    assert out["position"].iloc[2] > 0   # pending retry fills


def test_unified_stop_label_and_limit_cross():
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    eng = UnifiedBacktestEngine()
    state = {"position": 1, "entry_price": 10.0, "holding_periods": 3}
    triggered, reason = eng._check_exit_conditions(
        state, 9.0, stop_loss_pct=0.05, take_profit_pct=None,
        max_holding_periods=None)
    # B7 口径:收盘触损次 bar 成交,标签明示 next-bar 不冒充同 bar
    assert triggered and "next-bar" in reason
    df = pd.DataFrame({
        "date": pd.to_datetime(["2024-01-02", "2024-01-03"]),
        "close": [10.0, 10.995], "volume": [1e6, 1e6],
    })
    # exec 10.995*1.001 > limit up 11.0 -> crosses
    assert eng._exec_crosses_limit(df, 1, 10.995 * 1.001, is_buy=True)
    assert not eng._exec_crosses_limit(df, 1, 10.5, is_buy=True)
