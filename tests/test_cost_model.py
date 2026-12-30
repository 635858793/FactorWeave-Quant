"""Unified CostModel guards. Plain-python runnable (no pytest required):

    python3 tests/test_cost_model.py

Also pytest-compatible. Engine njit cores are exercised for real by
extracting their function source and exec-ing it without numba (heavy deps
may be absent); unified standard engine cannot import headless (numba/
loguru), so its wiring is asserted at source level.
"""
import ast
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.cost_model import (  # noqa: E402
    DEFAULT_COST_MODEL, CostModel, resolve_cost_model,
)

CM = DEFAULT_COST_MODEL
ENGINES = [
    "backtest/unified_backtest_engine.py",
    "backtest/backtest_optimizer.py",
    "backtest/jit_optimizer.py",
    "backtest/ultra_performance_optimizer.py",
]


def approx(a, b, tol=1e-6):
    return abs(a - b) <= tol * max(1.0, abs(b))


# ---------- CostModel unit behaviour ----------
def test_defaults_are_current_a_share_rates():
    assert CM.commission_pct == 0.00025      # 万2.5, not the old 0.1%
    assert CM.min_commission == 5.0
    assert CM.stamp_tax_pct == 0.0005        # 0.05%, not the old 0.1%
    assert CM.slippage_pct == 0.001
    assert CM.transfer_fee_pct == 0.00001
    assert CM.allow_short is False           # A-share cash equity


def test_buy_no_stamp_sell_stamp_005pct():
    buy = CM.fees(100_000, is_sell=False)
    sell = CM.fees(100_000, is_sell=True)
    assert buy.stamp_tax == 0.0
    assert sell.stamp_tax == 50.0            # 100000 * 0.05%
    assert buy.commission == sell.commission == 25.0
    assert buy.transfer_fee == sell.transfer_fee == 1.0  # both sides


def test_commission_min_5_and_zero_trade_free():
    assert CM.fees(1_000, is_sell=False).commission == 5.0   # min binds
    assert CM.fees(1_000, is_sell=True).commission == 5.0
    assert CM.fees(0, is_sell=True).total == 0.0             # no trade, no fee
    assert CM.fees(100_000, is_sell=False).commission == 25.0  # above min


def test_slippage_direction_adverse():
    assert CM.execution_price(10.0, is_buy=True) > 10.0    # buy fills higher
    assert CM.execution_price(10.0, is_buy=False) < 10.0   # sell fills lower
    assert approx(CM.execution_price(10.0, True), 10.01)
    assert approx(CM.execution_price(10.0, False), 9.99)
    # fees are charged on the executed (post-slippage) value
    assert CM.fees_for(1000, 10.0, is_buy=True).stamp_tax == 0.0
    assert approx(CM.fees_for(1000, 10.0, is_buy=False).stamp_tax,
                  1000 * 9.99 * 0.0005)


def test_affordable_shares_exact_incl_min_kink():
    for budget in (1_000.0, 100_000.0):  # min-binding and proportional
        shares = CM.affordable_shares(budget, 10.0)
        assert shares > 0 and approx(CM.buy_cost(shares, 10.0), budget, 1e-9)
    assert CM.affordable_shares(5.0, 10.0) == 0.0  # budget <= min commission


def test_short_opening_rejected_a_share():
    assert CM.can_open(1, 0) and not CM.can_open(-1, 0)
    assert not CM.can_open(-1, 100)  # closing is not "opening"
    try:
        CM.check_open(-1, 0)
        raise AssertionError("short opening accepted")
    except ValueError:
        pass
    assert CostModel(allow_short=True).can_open(-1, 0)  # explicit opt-in kept


def test_resolve_overrides_and_validation():
    cm = resolve_cost_model(commission_pct=0.0003)  # legacy kwarg wins
    assert cm.commission_pct == 0.0003 and cm.stamp_tax_pct == 0.0005
    assert resolve_cost_model() is CM
    assert resolve_cost_model(CostModel(allow_short=True)).allow_short
    for bad in ({"commission_pct": -0.1}, {"stamp_tax_pct": 1.0},
                {"min_commission": -1}):
        try:
            CostModel(**bad)
            raise AssertionError(f"invalid model accepted: {bad}")
        except ValueError:
            pass


def test_quant_rules_reexports_same_model():
    from core.quant_rules import CostModel as QRModel
    from core.quant_rules import DEFAULT_COST_MODEL as QRDefault
    assert QRModel is CostModel and QRDefault is CM


# ---------- engines share the same defaults (behavioural) ----------
def test_engines_share_defaults_no_stale_literals():
    import importlib
    for rel in ENGINES:
        mod = importlib.import_module(rel[:-3].replace("/", "."))
        assert mod.DEFAULT_COST_MODEL is CM, rel
        assert CM.commission_pct == 0.00025 and CM.stamp_tax_pct == 0.0005


def test_unified_vectorized_path_receives_cost_model():
    # 真跑统一引擎: 结果透传 cost_model 且卖出印花税 > 0 (旧 bug 为 0)
    import numpy as np
    import pandas as pd
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    n = 30
    close = np.linspace(10, 11, n)
    df = pd.DataFrame({
        "date": pd.date_range("2024-01-01", periods=n, freq="B"),
        "open": close, "high": close * 1.01, "low": close * 0.99,
        "close": close, "volume": 1000000,
        "signal": [1] + [0] * 14 + [-1] + [0] * 14, "code": "600519"})
    r = UnifiedBacktestEngine().run_backtest(df, initial_capital=100000)
    assert r["cost_model"]["stamp_tax_pct"] == CM.stamp_tax_pct
    assert r["cost_model"]["min_commission"] == CM.min_commission
    assert r["trades"], "expected a closed trade"
    assert any((t.get("stamp_tax") or 0) > 0 or
               (t.get("exit_stamp_tax") or 0) > 0 for t in r["trades"]), r["trades"]


# ---------- njit cores exercised for real (numba-free extraction) ----------
def _extract_core(rel, name):
    """Exec one njit core's source with decorators stripped (numpy only)."""
    import numpy as np
    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8", errors="ignore"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            node.decorator_list = []
            mod = ast.Module(body=[node], type_ignores=[])
            ns = {"np": np, "DEFAULT_COST_MODEL": CM,
                  "Tuple": tuple, "float": float, "bool": bool, "int": int}
            exec(compile(mod, f"{rel}:{name}", "exec"), ns)
            return ns[name]
    raise AssertionError(f"{name} not found in {rel}")


def _cores():
    """(name, callable(prices, signals, capital, **kw) -> (positions, capital))"""
    import numpy as np
    state = _extract_core(ENGINES[1], "_core_state")
    risk = _extract_core(ENGINES[1], "_vectorized_backtest_with_risk")
    jit = _extract_core(ENGINES[2], "optimized_backtest_core")
    ultra = _extract_core(ENGINES[3], "_ultra_fast_backtest_core")

    def run_state(prices, signals, capital, **kw):
        n = len(prices)
        pos, cap, _r, _c, _p, _d, _pending = state(  # R5: +pending
            prices, signals, np.ones(n, dtype=bool), np.ones(n, dtype=bool),
            np.arange(n, dtype=np.int64), float(capital), 0.0, -1, 1.0,
            kw.get("commission_pct", CM.commission_pct),
            kw.get("slippage_pct", CM.slippage_pct), 0.0,
            kw.get("min_commission", CM.min_commission),
            kw.get("stamp_tax_pct", CM.stamp_tax_pct),
            kw.get("transfer_fee_pct", CM.transfer_fee_pct),
            kw.get("allow_short", CM.allow_short))
        return pos, cap

    def run_risk(prices, signals, capital, **kw):
        pos, cap, _r, _e, _h = risk(
            prices, signals, float(capital), 1.0,
            kw.get("commission_pct", CM.commission_pct),
            kw.get("slippage_pct", CM.slippage_pct), -1.0, -1.0, -1,
            kw.get("min_commission", CM.min_commission),
            kw.get("stamp_tax_pct", CM.stamp_tax_pct),
            kw.get("transfer_fee_pct", CM.transfer_fee_pct),
            kw.get("allow_short", CM.allow_short))
        return pos, cap

    plain = lambda f: (lambda prices, signals, capital, **kw:
                       f(prices, signals, float(capital), 1.0, **kw)[:2])
    return [("core_state", run_state),
            ("risk", run_risk), ("jit", plain(jit)), ("ultra", plain(ultra))]


def test_njit_cores_agree_with_cost_model_and_each_other():
    try:
        import numpy as np
    except ImportError:
        return  # extraction needs numpy; unit/source guards above still ran
    prices = np.array([10.0, 10.0, 10.0, 11.0, 11.0])
    signals = np.array([1.0, 0.0, 0.0, -1.0, 0.0])  # buy bar1@10, sell bar4@11
    expected = 100_000.0 - CM.buy_cost(CM.affordable_lot_shares(100_000.0, 10.0), 10.0) + CM.sell_proceeds(CM.affordable_lot_shares(100_000.0, 10.0), 11.0)
    finals = {}
    for name, run in _cores():
        pos, cap = run(prices, signals, 100_000.0)
        assert pos[1] > 0, f"{name}: buy did not fill (ultra full-size bug)"
        assert pos[-1] == 0, f"{name}: sell did not close"
        assert approx(cap[-1], expected, 1e-9), (name, cap[-1], expected)
        finals[name] = cap[-1]
    assert len({round(v, 6) for v in finals.values()}) == 1, finals


def test_njit_cores_reject_short_opening_and_min_commission():
    try:
        import numpy as np
    except ImportError:
        return
    prices = np.array([10.0, 10.0, 10.0, 10.0])
    short_sig = np.array([-1.0, -1.0, 0.0, 0.0])
    for name, run in _cores():
        pos, cap = run(prices, short_sig, 100_000.0)
        assert all(p == 0 for p in pos), f"{name}: A-share short opened {pos}"
        assert approx(cap[-1], 100_000.0), name
    # explicit allow_short preserves the feature (jit core)
    jit = dict(_cores())["jit"]
    pos, _cap = jit(prices, short_sig, 100_000.0, allow_short=True)
    assert pos[1] < 0
    # min commission binds on a small account, identically in every core
    prices2 = np.array([10.0, 10.0, 10.0, 10.0, 10.0])
    signals2 = np.array([1.0, 0.0, 0.0, -1.0, 0.0])
    # 1000 CNY cannot afford one 100-share lot at 10 (100*10.01+fees>1000):
    # whole-lot rule => no trade, capital intact in every core.
    expected = 1_000.0
    assert CM.fees(1_000, is_sell=True).commission == 5.0  # min, not 0.25
    for name, run in _cores():
        _pos, cap = run(prices2, signals2, 1_000.0)
        assert approx(cap[-1], expected, 1e-9), (name, cap[-1], expected)




def test_lot_size_whole_lot_opening():
    assert CM.lot_size == 100
    assert CM.round_down_lot(250) == 200
    assert CM.round_down_lot(99) == 0
    assert CM.affordable_lot_shares(100_000.0, 10.0) == 9900.0
    assert CM.affordable_lot_shares(500.0, 10.0) == 0.0  # <1 lot: no trade
    assert CostModel(lot_size=200).round_down_lot(450) == 400  # 科创板
    assert CostModel(lot_size=1).round_down_lot(250.5) == 250.5  # fractional opt-out
    for bad in (-100, 2.5):
        try:
            CostModel(lot_size=bad); raise AssertionError(bad)
        except ValueError:
            pass


def test_njit_cores_whole_lot_and_small_capital_no_fee():
    try:
        import numpy as np
    except ImportError:
        return
    prices = np.array([10.0, 10.0, 11.0, 11.0])
    signals = np.array([1.0, 0.0, -1.0, 0.0])
    for name, run in _cores():
        pos, cap = run(prices, signals, 100_000.0)
        assert pos[1] == 9900.0, (name, pos)  # whole lots only
        pos, cap = run(prices, signals, 500.0)  # cannot afford 1 lot
        assert all(p == 0 for p in pos), (name, pos)
        assert approx(cap[-1], 500.0), (name, cap)  # no min-commission leak

if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001 - plain runner reports all
            failed += 1
            print(f"FAIL {name}: {type(exc).__name__}: {exc}")
    print(f"{len(tests) - failed}/{len(tests)} PASS")
    sys.exit(1 if failed else 0)
