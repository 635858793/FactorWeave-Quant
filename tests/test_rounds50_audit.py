"""Rounds 1-50 audit regression guards (plain-python runnable).

    python3 tests/test_rounds50_audit.py
"""
import datetime
import pathlib
import pickle
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np
import pandas as pd

from core.cost_model import CostModel
from core.quant_rules import (CorpAction, action_multiplier,
                              corp_action_from_dividend_event, is_suspended,
                              price_limit_pct, tradeability)
from core import risk_metrics as rm


def approx(a, b, tol=1e-9):
    return abs(float(a) - float(b)) <= tol


def test_cost_model_nan_guards_and_lot_step():
    cm = CostModel(allow_short=True)
    assert cm.can_open(float("nan"), 0) is False
    assert cm.round_down_lot(float("nan")) == 0.0
    assert cm.round_down_lot(float("inf")) == 0.0
    assert cm.affordable_shares(float("nan"), 10) == 0.0
    for fn in (lambda: cm.fees(float("nan"), True),
               lambda: cm.buy_cost(100, -10),
               lambda: cm.execution_price(0, True)):
        try:
            fn(); raise AssertionError("should raise")
        except ValueError:
            pass
    star = CostModel(lot_size=200, lot_step=1)   # 科创板 200起/1股递增
    assert star.round_down_lot(350) == 350
    assert star.round_down_lot(199) == 0
    main = CostModel()                            # 主板 100/100
    assert main.round_down_lot(350) == 300


def test_quant_rules_type_guards():
    assert price_limit_pct(688001.0) == 0.20     # float code, not BSE 30%
    assert price_limit_pct("300001") == 0.20
    assert is_suspended(tradestatus=0.0) is True
    assert is_suspended(tradestatus="0.0") is True
    t = tradeability("600000", 10.0, prev_close=float("nan"))
    assert not t.can_buy and not t.can_sell
    try:
        action_multiplier(CorpAction(datetime.date(2026, 1, 1),
                                     cash_per_share=float("nan")))
        raise AssertionError("should raise")
    except ValueError:
        pass

    class Ev:
        dividend_date = None
        announcement_date = "2026-01-01"
        stock_dividend = stock_split = bonus_shares = cash_dividend = 0
    try:
        corp_action_from_dividend_event(Ev())
        raise AssertionError("announcement date must not substitute ex-date")
    except ValueError:
        pass


def test_risk_metrics_guards():
    assert rm.sharpe_ratio([0.01] * 10) == 0.0   # was 8.6e16
    assert rm.sortino_ratio([0.01, 0.02, 0.01]) == float("inf")
    assert rm.calmar_ratio([0.01, 0.02]) == float("inf")
    for fn in (lambda: rm.var_cvar([0.01], confidence=1.5),
               lambda: rm.beta_alpha([0.01, 0.02], [0.01])):
        try:
            fn(); raise AssertionError("should raise")
        except ValueError:
            pass


def test_signal_filters_causal_and_nan():
    from signals.signal_filters import (apply_confirmed_reversal_filter,
                                       filter_signals_by_strength)
    df = pd.DataFrame({"signal": [1] * 7,
                       "trend_reversal": [0, 0, 0, 1, 0, 0, 0]})
    out = apply_confirmed_reversal_filter(df)
    # signals before the reversal bar must not be kept by future info
    assert list(out["reversal_filtered_signal"][:3]) == [0, 0, 0]
    assert out["reversal_filtered_signal"].iloc[3] == 1
    df2 = pd.DataFrame({"signal": [1, -1], "buy_prob": [np.nan, 0.9],
                        "sell_prob": [0.9, np.nan]})
    out2 = filter_signals_by_strength(df2)
    assert list(out2["filtered_signal"]) == [0, 0]  # NaN prob fails closed


def test_signal_generation_conflict_and_interval():
    from signals.signal_generation import (generate_enhanced_trading_signals,
                                           optimize_signal_generation)
    df = pd.DataFrame({"predictions": [0, 0, 0, 0],
                       "buy_prob": [0.9, 0.9, 0.7, 0.7],
                       "sell_prob": [0.8, 0.8, 0.95, 0.95],
                       "hold_prob": [0.0] * 4})
    out = generate_enhanced_trading_signals(df)
    # stronger side wins; 2-bar confirmation delay applies
    assert list(out["signal"]) == [0, 1, 1, -1]
    df2 = pd.DataFrame({"buy_prob": [0.9] * 12, "sell_prob": [0.0] * 12,
                        "hold_prob": [0.1] * 12})
    out2 = optimize_signal_generation(df2)
    # persistent state must not be punched into periodic fake exits
    assert (out2["optimized_signal"] == 1).all()


def test_market_regime_flat_rsi_and_percentile():
    from signals.market_regime import (detect_market_volatility,
                                       identify_trend_reversal)
    flat = pd.DataFrame({"close": [10.0] * 80})
    out = identify_trend_reversal(flat)
    assert out["rsi"].iloc[-1] == 50.0
    rng = np.random.default_rng(0)
    prices = 100 * np.cumprod(1 + rng.normal(0, 0.03, 60))
    out2 = detect_market_volatility(pd.DataFrame({"close": prices}), window=5)
    assert out2["vol_percentile"].iloc[30:].notna().all()
    assert (out2["vol_percentile"].iloc[30:] != 0.5).any()


def test_safe_pickle_blocks_eval_allows_frames():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "sp", ROOT / "utils" / "safe_pickle.py")
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)

    class E:
        def __reduce__(self):
            return (eval, ("40+2",))
    try:
        m.safe_loads(pickle.dumps(E()))
        raise AssertionError("eval pickle must be blocked")
    except pickle.UnpicklingError:
        pass
    df = m.safe_loads(pickle.dumps(pd.DataFrame({"x": [1, 2]})))
    assert list(df["x"]) == [1, 2]


def test_tenant_key_rotation():
    from core.api_tenancy import TenantStore
    store = TenantStore()
    _, raw1 = store.create("t1", "free")
    _, raw2 = store.create("t1", "free")
    assert store.authenticate(raw1) is None       # old key dies on re-create
    assert store.authenticate(raw2) is not None


def test_source_guards():
    def src(rel):
        return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")
    eng = src("backtest/unified_backtest_engine.py")
    assert "signal_array[i-1] if i > 0" in eng          # next-bar execution
    assert "exited_this_bar" in eng                     # no same-bar reopen
    assert "trade_state['position'] == 0" in eng        # risk gates opening only
    assert "position_changes.iloc[0]" in eng            # first-bar reconstruction
    opt = src("backtest/backtest_optimizer.py")
    assert "_tradeability_arrays(data, prices)" in opt  # risk path gated
    assert "np.cumprod(1.0 + returns)" in opt           # index-safe cumulative
    assert "capital[good_mask].iloc[-1]" not in opt     # no future backfill
    ultra = src("backtest/ultra_performance_optimizer.py")
    assert "已改串行CPU回测" in ultra                   # partition state reset
    batch = src("gui/enhanced_batch_analysis_methods.py")
    assert "_post_to_ui" in batch and "_batch_engine_local" in batch
    dlg = src("gui/dialogs/base_dialog.py")
    assert "_cleanup_on_exit" in dlg
    api = src("api_server.py")
    assert "secrets.token_urlsafe(32)" in api           # no hardcoded default key


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_")]
    failed = 0
    for name, fn in tests:
        try:
            fn(); print("PASS", name)
        except Exception as e:
            failed += 1; print("FAIL", name, repr(e))
    print(f"{len(tests)-failed}/{len(tests)} PASS")
    sys.exit(1 if failed else 0)
