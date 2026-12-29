"""Quant/backtest/data chain audit regressions (2026-12-27).

Plain-python runnable (no pytest/loguru/numba/sklearn required):

    python3 tests/test_quant_data_audit.py

Each test pins a cross-validated bug: geometric annualisation, first-bar
drawdown, Sortino denominator, signed VaR, beta ddof, Wilder RSI seeding,
MACD histogram convention, KDJ seeding, ST board limits, NaN tradeability,
adjustment validation + dividend field mapping, causal signal filtering,
label contamination, PIT alignment, panel 串股 guard.
"""
import ast
import math
import pathlib
import sys
from datetime import date
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from core import risk_metrics as rm  # noqa: E402


def approx(a, b, tol=1e-9):
    return abs(a - b) <= tol * max(1.0, abs(b))


def _extract(rel, name, extra_globals=None):
    """Exec one njit function's source without numba."""
    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8", errors="ignore"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            node.decorator_list = []
            # strip annotations referencing np.ndarray etc. is unnecessary;
            # they evaluate fine with np in globals
            src = ast.unparse(node)
            from typing import Tuple
            g = {"np": np, "prange": range, "Tuple": Tuple}
            if extra_globals:
                g.update(extra_globals)
            exec(compile(src, f"{rel}:{name}", "exec"), g)  # noqa: S102
            return g[name]
    raise AssertionError(f"{name} not found in {rel}")


# ---------- risk metrics ----------
def test_annualized_return_is_geometric():
    r = [0.10, -0.10] * 126
    assert approx(rm.annualized_return(r), 0.99 ** 126 - 1, 1e-6)
    assert rm.annualized_return(r) < -0.7  # old formula reported 0.0


def test_max_drawdown_counts_first_bar():
    assert approx(rm.max_drawdown([-0.5, 0.0, 0.0]), 0.5)
    assert approx(rm.max_drawdown([0.1, -0.5]), 0.5)
    assert rm.max_drawdown([0.01, 0.02]) == 0.0
    assert rm.max_drawdown_duration([-0.1, -0.1, 0.3, -0.05]) == 2


def test_sortino_downside_over_all_bars():
    r = [0.01] * 9 + [-0.09]
    expected_dd = math.sqrt(0.09 ** 2 / 10) * math.sqrt(252)
    assert approx(rm.downside_deviation(r, target=0.0), expected_dd, 1e-12)


def test_var_signed_not_abs():
    var, cvar = rm.var_cvar([0.01, 0.02, 0.03, 0.04, 0.05] * 4, 0.95)
    assert var < 0 and cvar < 0  # all-gain: VaR is a gain, not a loss
    var, cvar = rm.var_cvar([-0.10] + [0.0] * 19, 0.95)
    assert var > 0 and cvar >= var - 1e-12


def test_beta_matching_ddof():
    rng = np.random.default_rng(0)
    b = rng.normal(0, 0.01, 20)
    beta, _alpha = rm.beta_alpha(2 * b, b, risk_free_rate=0.0)
    assert approx(beta, 2.0, 1e-9)  # was 2.105 with cov/var ddof mismatch


def test_sharpe_sample_std_and_rf():
    r = np.array([0.01, -0.005, 0.02, 0.0, 0.015] * 10)
    expected = (r.mean() - 0.02 / 252) / r.std(ddof=1) * math.sqrt(252)
    assert approx(rm.sharpe_ratio(r), expected, 1e-12)


def test_jit_metrics_mirror_risk_metrics():
    sharpe_jit = _extract("backtest/jit_optimizer.py",
                          "calculate_sharpe_ratio_jit")
    dd_jit = _extract("backtest/jit_optimizer.py",
                      "calculate_max_drawdown_jit")
    r = np.array([0.01, -0.02, 0.03, -0.005, 0.0] * 8)
    assert approx(sharpe_jit(r, 0.02), rm.sharpe_ratio(r), 1e-9)
    assert approx(dd_jit(np.array([-0.5, 0.0])), 0.5)  # positive, mirrors core


def test_jit_core_zero_share_buy_free_and_short_sized():
    core = _extract("backtest/jit_optimizer.py", "optimized_backtest_core",
                    {"DEFAULT_COST_MODEL": __import__(
                        "core.cost_model", fromlist=["x"]).DEFAULT_COST_MODEL})
    # budget <= min commission: no trade, no 5 CNY fee leak
    _pos, cap, _ret = core(np.array([10.0, 10.0, 10.0]),
                           np.array([1.0, 0.0, 0.0]), 4.0, 1.0)
    assert approx(cap[-1], 4.0)
    # short opening sized incl. fees: capital never goes negative
    pos, cap, _ret = core(np.array([10.0, 10.0, 10.0]),
                          np.array([-1.0, 0.0, 0.0]), 100000.0, 1.0,  # whole-lot: 1000 cannot open 1 lot at 10
                          allow_short=True)
    assert pos[1] < 0 and cap[1] >= 0


# ---------- indicators ----------
def test_rsi_wilder_seeding_and_edges():
    from core.indicators.indicators_algorithm import calc_rsi
    up = calc_rsi(pd.Series(np.arange(1.0, 40.0)))
    assert up.iloc[:14].isna().all() and up.iloc[-1] == 100.0
    flat = calc_rsi(pd.Series([10.0] * 40))
    assert flat.iloc[-1] == 50.0
    down = calc_rsi(pd.Series(np.arange(40.0, 1.0, -1.0)))
    assert down.iloc[-1] == 0.0
    from core.indicators.library.oscillators import calculate_rsi
    lib = calculate_rsi(pd.DataFrame({"close": np.arange(1.0, 40.0)}))
    assert lib["RSI"].iloc[-1] == 100.0  # was NaN


def test_macd_histogram_2x_everywhere():
    from core.indicators.indicators_algorithm import calc_macd
    from core.utils.data_calculations import calculate_macd
    close = pd.Series(np.linspace(10, 20, 60) + np.sin(np.arange(60)))
    dif, dea, hist = calc_macd(close)
    assert approx((hist / (dif - dea)).iloc[-1], 2.0, 1e-9)
    m = calculate_macd(close)
    assert approx(m["DIF"].iloc[-1], dif.iloc[-1], 1e-12)
    assert approx(m["MACD"].iloc[-1], hist.iloc[-1], 1e-12)


def test_kdj_seeded_50_warmup_nan():
    from core.indicators.indicators_algorithm import calc_kdj
    n = 30
    high = pd.Series(np.linspace(11, 20, n))
    k, d, j = calc_kdj(high, high - 2, high - 1)
    assert k.iloc[:8].isna().all() and not math.isnan(k.iloc[8])
    # RSV at bar 8 is 77.78; K = 2/3*50 + 1/3*77.78 (seeded, not = RSV)
    assert approx(k.iloc[8], 2 / 3 * 50 + 1 / 3 * 77.7778, 1e-3)
    assert approx(j.iloc[-1], 3 * k.iloc[-1] - 2 * d.iloc[-1], 1e-9)


def test_jit_indicators_warmup_nan_not_zero():
    sma = _extract("core/indicators/jit_indicators.py", "calculate_sma_jit")
    out = sma(np.arange(1.0, 30.0), 5)
    assert np.isnan(out[:4]).all() and approx(out[4], 3.0)
    rsi = _extract("core/indicators/jit_indicators.py", "calculate_rsi_jit")
    assert np.isnan(rsi(np.arange(1.0, 40.0), 14)[:14]).all()
    assert rsi(np.full(40, 10.0), 14)[-1] == 50.0
    ma = _extract("backtest/jit_optimizer.py", "moving_average_jit")
    assert np.isnan(ma(np.arange(1.0, 30.0), 5)[:4]).all()
    rsi2 = _extract("backtest/jit_optimizer.py", "rsi_jit")
    vals = rsi2(np.arange(1.0, 40.0), 14)
    assert np.isnan(vals[:14]).all() and vals[14] == 100.0


def test_atr_wilder_seed():
    from core.indicators.library.volatility import calculate_atr
    df = pd.DataFrame({"high": [11.0] * 30, "low": [9.0] * 30,
                       "close": [10.0] * 30})
    atr = calculate_atr(df)["ATR"]
    assert math.isnan(atr.iloc[13]) and approx(atr.iloc[14], 2.0)


def test_panel_indicators_do_not_cross_symbols():
    from core.utils.data_calculations import calculate_technical_indicators
    n = 30
    a = pd.DataFrame({"symbol": "A", "open": 10.0, "high": 11.0, "low": 9.0,
                      "close": np.linspace(10, 20, n), "volume": 100.0})
    b = pd.DataFrame({"symbol": "B", "open": 100.0, "high": 101.0,
                      "low": 99.0, "close": np.linspace(100, 90, n),
                      "volume": 100.0})
    out = calculate_technical_indicators(pd.concat([a, b], ignore_index=True))
    ma5 = out.groupby("symbol")["MA5"].apply(lambda s: s.iloc[4])
    assert ma5["A"] < 20 and ma5["B"] > 90  # no 串股 contamination


def test_max_drawdown_recovery_date():
    from core.utils.data_calculations import calculate_max_drawdown
    res = calculate_max_drawdown(
        pd.Series([100.0, 50, 80, 100, 90], index=list("abcde")))
    assert res["peak_date"] == "a" and res["trough_date"] == "b"
    assert res["recovery_date"] == "d"


# ---------- trading rules / costs ----------
def test_st_limit_by_board():
    from core.quant_rules import price_limit_pct, limit_prices
    assert price_limit_pct("300001", is_st=True) == 0.20
    assert price_limit_pct("688001", is_st=True) == 0.20
    assert price_limit_pct("830001", is_st=True) == 0.30
    assert price_limit_pct("600001", is_st=True) == 0.05
    assert limit_prices(10.05, "600519") == (11.06, 9.05)  # half-up tick


def test_nan_price_not_tradeable():
    from core.quant_rules import tradeability
    t = tradeability("600519", float("nan"), 10.0, volume=100)
    assert not t.can_buy and not t.can_sell


def test_adjustment_validation():
    from core.quant_rules import CorpAction, adjustment_factors
    act = [CorpAction(date(2024, 3, 1), bonus_ratio=1.0)]
    # uppercase type normalised, qfq latest factor 1
    assert adjustment_factors(
        [date(2024, 1, 1), date(2024, 6, 1)], act, "QFQ") == [0.5, 1.0]
    for bad_dates, bad_type in (
            ([date(2024, 6, 1), date(2024, 1, 1)], "qfq"),
            ([date(2024, 1, 1)], "bogus")):
        try:
            adjustment_factors(bad_dates, act, bad_type)
            raise AssertionError("invalid adjustment accepted")
        except ValueError:
            pass


def test_dividend_event_mapping_no_double_count():
    from core.quant_rules import (action_multiplier,
                                  corp_action_from_dividend_event)
    e = SimpleNamespace(dividend_date="2024-06-01",
                        announcement_date="2024-05-01", cash_dividend=0.5,
                        stock_dividend=0.2, stock_split=0.3,
                        bonus_shares=0.5)
    a = corp_action_from_dividend_event(e, ref_close=10.0)
    assert a.bonus_ratio == 0.5 and a.rights_ratio == 0.0
    assert approx(action_multiplier(a), 10.0 / ((10.0 - 0.5) / 1.5), 1e-12)


def test_cost_model_rejects_nan_min_commission():
    from core.cost_model import CostModel
    try:
        CostModel(min_commission=float("nan"))
        raise AssertionError("NaN min_commission accepted")
    except ValueError:
        pass


# ---------- data chain ----------
def test_classification_labels_not_fabricated():
    from data.data_preprocessing import create_features_targets
    df = pd.DataFrame({"close": np.linspace(10, 20, 30),
                       "feat": np.arange(30.0)})
    x, y = create_features_targets(df, target_type="classification",
                                   lookahead_periods=5)
    assert len(x) == 25 and y.notna().all()  # last 5 unknown, dropped
    assert "close" not in x.columns


def test_prepare_features_latest_label_nan_no_mutation():
    from data.data_preprocessing import prepare_features_and_labels
    df = pd.DataFrame({"close": np.linspace(10, 20, 30),
                       "feat": np.arange(30.0)})
    out, _cols = prepare_features_and_labels(df, future_period=5)
    assert out["target"].tail(5).isna().all()
    assert "target" not in df.columns  # caller frame untouched


def test_preprocess_dedup_and_negative_volume():
    from data.data_preprocessing import preprocess_data
    d = pd.DataFrame({
        "date": ["2024-01-02", "2024-01-02", "2024-01-03"],
        "open": [10, 10, 10], "high": [11, 11, 11], "low": [9, 9, 9],
        "close": [10, 10.5, 10], "volume": [100, -5, 100]})
    out = preprocess_data(d)
    assert len(out) == 2 and out["close"].iloc[0] == 10.5
    assert math.isnan(out["volume"].iloc[0])  # not abs(-5)=5


def test_missing_fill_is_causal_only():
    from data.data_loader import handle_missing_data
    out = handle_missing_data(pd.DataFrame({"close": [np.nan, 10, np.nan, 12]}))
    vals = out["close"].tolist()
    assert math.isnan(vals[0]) and vals[2] == 10.0  # ffill, no interp/0


def test_fundamental_alignment_pit_lag():
    from data.data_loader import align_and_process_data
    q = pd.DataFrame({"roe": [0.1, 0.2]},
                     index=pd.to_datetime(["2024-03-31", "2024-06-30"]))
    aligned = align_and_process_data(q, "Q", "ffill",
                                     availability_lag_days=45)
    # Q1 value effective 2024-05-15, not 2024-04-01
    assert aligned.index.min() == pd.Timestamp("2024-05-15")
    assert aligned["roe"].iloc[0] == 0.1


# ---------- signals ----------
def test_signal_min_hold_is_causal_and_position_flattens():
    from signals.signal_generation import generate_enhanced_trading_signals
    df = pd.DataFrame({"predictions": [1, 0, 0, 1, 1, 1, 0, -1, -1, 0]})
    out = generate_enhanced_trading_signals(df)
    # single-bar buy at 0 never confirms; confirmed buy at bar 4
    assert out["signal"].tolist() == [0, 0, 0, 0, 1, 1, 0, 0, -1, 0]
    assert out["position"].tolist() == [0, 0, 0, 0, 1, 1, 0, 0, -1, 0]
    # causality: truncating the future must not change past signals
    full = generate_enhanced_trading_signals(
        pd.DataFrame({"predictions": [1, 1, 0, 1, 0, 0]}))["signal"].tolist()
    trunc = generate_enhanced_trading_signals(
        pd.DataFrame({"predictions": [1, 1, 0, 1]}))["signal"].tolist()
    assert full[:4] == trunc


def test_market_regime_no_crash():
    from signals.market_regime import detect_market_regime
    out = detect_market_regime(
        pd.DataFrame({"close": np.linspace(10, 20, 300)}), window=200)
    assert out["market_state"].iloc[-1] == 1


# ---------- wiring (source level, heavy deps absent) ----------
def test_unified_engine_uses_risk_metrics():
    src = (ROOT / "backtest/unified_backtest_engine.py").read_text(
        encoding="utf-8", errors="ignore")
    assert "risk_metrics" in src
    assert "(1 + returns.mean()) ** 252" not in src
    assert "abs(float(np.percentile" not in src
    assert "_period_rebalance" in src  # weights drift within period


def test_api_and_trading_engine_current_rates():
    api = (ROOT / "api_server.py").read_text(encoding="utf-8", errors="ignore")
    assert "params.get('commission_pct', 0.001)" not in api
    te = (ROOT / "core/trading_engine.py").read_text(
        encoding="utf-8", errors="ignore")
    assert "AssetType.STOCK_A: 0.0005" in te
    assert "stamp_tax_rate = 0.001" not in te


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}: {type(exc).__name__}: {exc}")
    print(f"{len(tests) - failed}/{len(tests)} PASS")
    sys.exit(1 if failed else 0)
