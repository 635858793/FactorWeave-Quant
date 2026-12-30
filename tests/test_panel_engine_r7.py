"""R7 panel engine: gate masks must mirror scalar quant_rules exactly,
next-open execution, T+1, pending, native dividend booking."""
import numpy as np
import pandas as pd
import pytest

from backtest.panel_engine import (build_gate_masks, dividend_cross_check,
                                   ema_cross_signals, run_panel_backtest)
from core.quant_rules import limit_prices, tradeability


def test_masks_mirror_scalar_tradeability():
    rng = np.random.default_rng(7)
    codes = ["600519", "000001", "300750", "688001", "920001", "999999"]
    t_bars, n = 300, len(codes)
    prev = rng.uniform(5, 50, (t_bars, n))
    # prices clustered around limits to hit limit-up/down often
    price = prev * rng.choice([0.85, 0.9, 0.95, 1.0, 1.05, 1.1, 1.2, 1.3],
                               size=(t_bars, n))
    price[::37] = np.nan
    prev[::41] = np.nan
    volume = rng.uniform(0, 1e6, (t_bars, n))
    volume[::29] = 0
    is_st = rng.random((t_bars, n)) < 0.2
    masks = build_gate_masks(codes, price, prev_close=prev, volume=volume,
                             is_st=is_st)
    for i in range(t_bars):
        for j, code in enumerate(codes):
            exp = tradeability(code, float(price[i, j]),
                               None if not np.isfinite(prev[i, j]) else float(prev[i, j]),
                               float(volume[i, j]), None, bool(is_st[i, j]))
            assert masks.can_buy[i, j] == exp.can_buy, (i, j, code)
            assert masks.can_sell[i, j] == exp.can_sell, (i, j, code)
            up, down = limit_prices(float(prev[i, j]), code, bool(is_st[i, j])) \
                if np.isfinite(prev[i, j]) else (None, None)
            if up is None:
                assert np.isnan(masks.limit_up[i, j])
            else:
                assert masks.limit_up[i, j] == pytest.approx(up, abs=1e-9)
                assert masks.limit_down[i, j] == pytest.approx(down, abs=1e-9)


def _flat_panel(prices_open, prices_close):
    return (np.array(prices_open, dtype=float).reshape(-1, 1),
            np.array(prices_close, dtype=float).reshape(-1, 1))


def test_next_open_execution_and_close_mark():
    # signal at close bar0 -> buy at open bar1 (=10), mark close bar1 (=12)
    open_p, close_p = _flat_panel([10, 10, 10, 10], [10, 12, 12, 12])
    signals = np.array([[1.0], [0], [0], [0]])
    vol = np.full((4, 1), 1e6)
    r = run_panel_backtest(["600519"], open_p, close_p, signals, volume=vol,
                           initial_capital=100_000)
    assert r.trade_count[0] == 1
    assert r.positions[1, 0] > 0
    # equity bar1 reflects close 12 mark, not open 10
    assert r.equity[1, 0] > 100_000


def test_t_plus_1_and_pending_sell():
    # buy bar1, sell signal close bar1 -> executes open bar2 (T+1 ok);
    # same-bar sell is impossible by construction (signal t -> open t+1)
    open_p, close_p = _flat_panel([10, 10, 11, 11], [10, 10.5, 11, 11])
    signals = np.array([[1.0], [-1.0], [0], [0]])
    r = run_panel_backtest(["600519"], open_p, close_p, signals,
                           volume=np.full((4, 1), 1e6))
    assert r.trade_count[0] == 2
    assert r.positions[2, 0] == 0


def test_limit_up_blocks_buy_and_pending_retries():
    # bar1 open at limit-up (prev close 10 -> up 11.0): buy blocked,
    # pending retries bar2 open 10.5 and fills
    open_p, close_p = _flat_panel([10, 11.0, 10.5, 10.5], [10, 10.8, 10.5, 10.5])
    signals = np.array([[1.0], [0], [0], [0]])
    r = run_panel_backtest(["600519"], open_p, close_p, signals,
                           volume=np.full((4, 1), 1e6))
    assert r.positions[1, 0] == 0
    assert r.positions[2, 0] > 0
    assert r.trade_count[0] == 1


def test_suspension_blocks_both_and_unknown_code_fail_closed():
    open_p, close_p = _flat_panel([10, 10, 10], [10, 10, 10])
    signals = np.array([[1.0], [0], [0]])
    r = run_panel_backtest(["600519"], open_p, close_p, signals,
                           volume=np.array([[1e6], [0.0], [0.0]]))
    assert r.trade_count[0] == 0
    r2 = run_panel_backtest(["999999"], open_p, close_p, signals,
                            volume=np.full((3, 1), 1e6))
    assert r2.trade_count[0] == 0


def test_native_dividend_and_bonus_booking():
    # buy bar1 open 10; ex-date bar2: cash 0.5/share + 10送10 (bonus 1.0),
    # raw price halves to 5 on ex-date. Equity should be ~preserved.
    open_p, close_p = _flat_panel([10, 10, 5, 5], [10, 10, 5, 5])
    signals = np.array([[1.0], [0], [0], [0]])
    cash_div = np.zeros((4, 1)); cash_div[2, 0] = 0.5
    bonus = np.zeros((4, 1)); bonus[2, 0] = 1.0
    r = run_panel_backtest(["600519"], open_p, close_p, signals,
                           volume=np.full((4, 1), 1e6),
                           cash_div=cash_div, bonus_ratio=bonus,
                           initial_capital=100_000)
    shares_bought = r.positions[1, 0]
    assert r.positions[2, 0] == pytest.approx(shares_bought * 2)
    # div_received is NET of dividend tax (20% short holding, no dates);
    # gross stays available for reconciliation
    assert r.div_gross[0] == pytest.approx(shares_bought * 0.5)
    assert r.div_received[0] == pytest.approx(shares_bought * 0.5 * 0.8)
    assert r.div_tax_paid[0] == pytest.approx(shares_bought * 0.5 * 0.2)
    # 100k in, price halved but shares doubled + 0.5/share cash on top,
    # minus buy fees/slippage: equity clearly above the no-booking path
    r_none = run_panel_backtest(["600519"], open_p, close_p, signals,
                                volume=np.full((4, 1), 1e6),
                                initial_capital=100_000)
    assert r.final_equity[0] > r_none.final_equity[0] + 40_000


def test_dividend_cross_check_reconciles():
    # HFQ factor steps x2.1 on ex-date (ref 10, cash 0.5, bonus 1.0:
    # ex price=(10-0.5)/2=4.75, multiplier=10/4.75=2.105...)
    open_p, close_p = _flat_panel([10, 10, 4.75, 4.75, 4.75],
                                  [10, 10, 4.75, 4.75, 4.75])
    signals = np.array([[1.0], [0], [0], [-1.0], [0]])
    cash_div = np.zeros((5, 1)); cash_div[2, 0] = 0.5
    bonus = np.zeros((5, 1)); bonus[2, 0] = 1.0
    mult = 10.0 / 4.75
    factor = np.array([[1.0], [1.0], [mult], [mult], [mult]])
    out = dividend_cross_check(["600519"], open_p, close_p, signals,
                               cash_div, bonus, factor)
    # both paths book the same economics; residual is lot/min-commission
    # approximation on adjusted prices only
    assert abs(out["rel_diff"][0]) < 0.01
    assert out["raw_trade_count"][0] == out["adj_trade_count"][0] == 2


def test_ema_signals_match_pandas_and_no_lookahead():
    rng = np.random.default_rng(3)
    close = 10 * np.exp(np.cumsum(rng.normal(0, 0.01, (400, 5)), axis=0))
    sig = ema_cross_signals(close, 12, 26)
    for j in range(5):
        s = pd.Series(close[:, j])
        diff = s.ewm(span=12, adjust=False).mean() - s.ewm(span=26, adjust=False).mean()
        exp = np.zeros(400)
        d = diff.values
        for i in range(26, 400):
            if d[i - 1] <= 0 < d[i]:
                exp[i] = 1
            elif d[i - 1] >= 0 > d[i]:
                exp[i] = -1
        assert (sig[:, j] == exp).all()
    assert (sig[:26] == 0).all()
    # truncation invariance: future bars never change past signals
    sig_trunc = ema_cross_signals(close[:200], 12, 26)
    assert (sig[:200] == sig_trunc).all()
