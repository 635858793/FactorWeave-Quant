"""Rounds-100 quant lane regressions (Q1-Q34 subset), plain-python:

    python3 tests/test_rounds100_quant.py

No pytest/loguru/numba/talib required: loguru is stubbed, heavy modules
are exercised via AST extraction of the exact method under test.
"""
import ast
import importlib.util
import math
import pathlib
import sys
import types
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# ---- loguru stub (absent in this env) ------------------------------------
_loguru = types.ModuleType("loguru")


class _Logger:
    def __getattr__(self, _name):
        return lambda *a, **k: None


_loguru.logger = _Logger()
sys.modules.setdefault("loguru", _loguru)

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402


def approx(a, b, tol=1e-9):
    return abs(float(a) - float(b)) <= tol * max(1.0, abs(float(b)))


def extract(rel, name, extra=None, occurrence=0):
    """Exec one function/method source (decorators stripped)."""
    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8", errors="ignore"))
    seen = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            if seen < occurrence:
                seen += 1
                continue
            node.decorator_list = []
            node.returns = None
            for a in (list(node.args.args) + list(node.args.kwonlyargs)
                      + [node.args.vararg, node.args.kwarg]):
                if a is not None:
                    a.annotation = None
            g = {"np": np, "pd": pd, "math": math, "logger": _Logger(),
                 "Dict": dict, "Any": object, "Optional": object,
                 "Tuple": tuple, "List": list}
            if extra:
                g.update(extra)
            exec(compile(ast.unparse(node), f"{rel}:{name}", "exec"), g)  # noqa: S102
            return g[name]
    raise AssertionError(f"{name} not found in {rel}")


def panel():
    dates = pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-05",
                            "2026-01-06", "2026-01-06"])
    return pd.DataFrame({
        "datetime": dates,
        "symbol": ["600000", "600000", "000001", "000001", "000001"],
        "open": [10, 11, 20, 21, 22], "high": [10, 11, 20, 21, 22],
        "low": [10, 11, 20, 21, 22], "close": [10, 11, 20, 21, 22],
        "volume": [100, 100, 100, 100, 100]})


# Q1/Q2/Q24 ---------------------------------------------------------------
def test_q1_panel_dedup_keeps_both_symbols():
    from utils.data_preprocessing import kdata_preprocess
    out = kdata_preprocess(panel(), context="t")
    assert len(out) == 4, out  # only the true (symbol,date) dup dropped
    assert set(out["symbol"]) == {"600000", "000001"}
    dup = out[(out["symbol"] == "000001")]
    assert dup["close"].iloc[-1] == 22  # keep last


def test_q1_data_preprocess_panel():
    from data.data_preprocessing import preprocess_data
    df = panel().set_index("datetime")
    out = preprocess_data(df)
    assert len(out) == 4
    a = out[out["symbol"] == "600000"]["returns"].dropna()
    assert approx(a.iloc[0], 0.1)  # not vs other stock's close


def test_q2_missing_volume_is_nan_not_suspension_zero():
    from utils.data_preprocessing import kdata_preprocess
    df = panel().drop(columns=["volume", "symbol"]).drop_duplicates("datetime")
    out = kdata_preprocess(df, context="t")
    assert len(out) == 2  # rows kept
    assert out["volume"].isna().all()


def test_q24_no_dates_raises_instead_of_fabricating():
    from utils.data_preprocessing import kdata_preprocess
    df = pd.DataFrame({"open": [1, 2], "high": [1, 2], "low": [1, 2],
                       "close": [1, 2], "volume": [1, 1]})
    try:
        kdata_preprocess(df, context="t")
        raise AssertionError("should raise")
    except ValueError:
        pass


# Q3-Q6 AI selection -------------------------------------------------------
def test_q3_zero_score_is_no_signal():
    fn = extract("core/services/ai_selection_backtest_service.py",
                 "_generate_single_stock_signal")
    assert fn(None, "600000", None, None, None, score=0.0) == 0
    assert fn(None, "600000", None, None, None, score=0.2) == -1
    assert fn(None, "600000", None, None, None, score=0.9) == 1
    src = (ROOT / "core/services/ai_selection_backtest_service.py").read_text()
    assert "_valid & (data_filtered['score'] > 0)" in src


def test_q4_monte_carlo_minus_one_sells_not_buys():
    fn = extract("core/services/ai_selection_backtest_service.py",
                 "_run_simplified_backtest")
    cfg = SimpleNamespace(initial_capital=100000.0, position_size=0.5,
                          commission_pct=0.0, slippage_pct=0.0,
                          min_commission=0.0)
    sig = pd.DataFrame({
        "date": pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-07"]),
        "symbol": ["600000"] * 3, "close": [10.0, 10.0, 10.0],
        "ai_signal": [1, -1, -1]})
    r = fn(SimpleNamespace(), sig, None, cfg)
    # buy 5000 sh day1, sell day2, day3 -1 with no holding = no-op.
    # Old code bought again on -1 (trades>=2 buys, capital drained).
    assert r["total_trades"] == 2, r
    # 印花税/过户费仍扣: 50000*0.0005 + 双边过户费 ≈ 25.48
    assert approx(r["final_capital"], 99974.52, 1.0)


def test_q5_accuracy_is_realised_next_bar():
    fn = extract("core/services/ai_selection_backtest_service.py",
                 "_calculate_selection_accuracy")
    # t 信号 -> t+1 可交易入场 -> t+2 收益判定 (R6), 需 3 个交易日
    sig = pd.DataFrame({
        "date": pd.to_datetime(["2026-01-05"] * 2 + ["2026-01-06"] * 2
                               + ["2026-01-07"] * 2),
        "symbol": ["A", "B"] * 3,
        "close": [10.0, 10.0, 10.0, 10.0, 11.0, 9.0],
        "ai_signal": [1, 1, 0, 0, 0, 0], "confidence": [0.99] * 6})
    r = fn(SimpleNamespace(), sig)
    assert r["available"] and approx(r["signal_accuracy"], 0.5), r
    assert approx(r["precision"], 0.5)


def test_q6_attribution_and_personalization_not_fabricated():
    fn = extract("core/services/ai_selection_backtest_service.py",
                 "_calculate_factor_attribution")
    r = fn(SimpleNamespace(),
           pd.DataFrame({"returns": [0.01] * 10}), None)
    assert r["available"] is False  # no benchmark -> no fake specific=0
    bench = pd.DataFrame({"returns": [0.02, -0.01] * 5,
                          "benchmark_returns": [0.01, -0.005] * 5})
    r2 = fn(SimpleNamespace(), bench, None)
    assert r2["available"] and approx(r2["market"]["exposure"], 2.0, 1e-6)
    assert approx(r2["specific_return"], 0.0, 1e-9)
    src = (ROOT / "core/services/ai_selection_backtest_service.py").read_text()
    assert "experience_bonus_map" not in src
    assert "personalization_measured" in src


# Q7/Q8/Q15 ----------------------------------------------------------------
def test_q7_screener_cross_sectional_latest():
    src = (ROOT / "components/stock_screener.py").read_text()
    assert "groupby('code', sort=False).tail(1)" in src
    assert "all_df['score'] += all_df[feat].rank(" not in src
    assert "groupby('code', sort=False)['close']" in src


def test_q8_minimize_drawdown_picks_smallest():
    from backtest.strategy_optimizer import (
        OptimizationConfig, OptimizationObjective, StrategyParameterOptimizer,
        create_objective_function)
    svc = SimpleNamespace(run_backtest_with_params=lambda *a, **k: {
        "status": "completed",
        "metrics": SimpleNamespace(sharpe_ratio=1.0, total_return=0.1,
                                   max_drawdown=a[3]["dd"], win_rate=0.5)})
    obj = create_objective_function(
        svc, "s", None, None, OptimizationObjective.MINIMIZE_DRAWDOWN)
    opt = StrategyParameterOptimizer.__new__(StrategyParameterOptimizer)
    opt.logger = _Logger()
    opt._current_run = None
    cfg = OptimizationConfig(
        objective=OptimizationObjective.MINIMIZE_DRAWDOWN)
    run = StrategyParameterOptimizer.optimize(
        opt, obj, {"dd": [0.05, 0.40, 0.20]}, cfg)
    assert run.best_result.parameters["dd"] == 0.05, run.best_result


def test_q15_oos_negative_alarms():
    fn = extract("backtest/strategy_optimizer.py", "_check_overfitting")
    r = fn(SimpleNamespace(), {"sharpe_ratio": 2.0},
           {"aggregate_metrics": {"avg_sharpe": -0.5,
                                  "compounded_oos_return": -0.2}})
    assert r["is_overfit"] and len(r["warnings"]) >= 2, r
    r2 = fn(SimpleNamespace(), {"sharpe_ratio": 2.0},
            {"aggregate_metrics": {}})
    assert r2["is_overfit"]  # missing OOS also alarms


# Q9-Q13 unified engine (source + portfolio behaviour) ---------------------
def test_q9_q10_q11_q12_unified_guards():
    src = (ROOT / "backtest/unified_backtest_engine.py").read_text()
    assert "_tradeability_at(results, i, price)" in src
    assert "min(max(float(px), float(lo)), float(hi))" in src  # clamp
    assert "min(trade_state.get('initial_capital'" in src       # non-compound
    assert "position_size must be in (0, 1]" in src
    assert "改用标准引擎(不静默忽略)" in src


def test_q12_q13_portfolio_weights_and_union():
    # PortfolioBacktestEngine is importable only with numba/psutil stack;
    # extract the two methods and run them for real.
    align = extract("backtest/unified_backtest_engine.py",
                    "_align_portfolio_data")
    run_src = (ROOT / "backtest/unified_backtest_engine.py").read_text()
    assert "weights sum must be in (0,1]" in run_src
    idx_a = pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-07"])
    idx_b = pd.to_datetime(["2026-01-06", "2026-01-07", "2026-01-08"])
    data = {"A": pd.DataFrame({"close": [10.0, 11.0, 12.0]}, index=idx_a),
            "B": pd.DataFrame({"close": [20.0, 22.0, 24.0]}, index=idx_b)}
    aligned = align(SimpleNamespace(logger=_Logger()), data)
    assert len(aligned["A"]) == 4 and len(aligned["B"]) == 4  # union
    assert aligned["A"]["close"].iloc[-1] == 12.0   # ffill, not truncated
    assert aligned["A"]["returns"].iloc[-1] == 0.0  # filled bar earns 0


# Q17/Q18 ML ----------------------------------------------------------------
def test_q17_purge_horizon():
    fn = extract("core/services/model_training_service.py",
                 "_split_training_validation")
    n = 100
    out = fn(SimpleNamespace(), np.arange(n), np.arange(n), np.arange(n),
             {"validation_ratio": 0.2, "prediction_horizon": 5})
    assert len(out["val_features"]) == 20
    assert len(out["train_features"]) == 74  # 80 - (5+1) purged: exit t+h+1
    assert out["train_features"][-1] == 73


def test_q18_cost_units_and_sharpe_annualisation():
    class _FakeModel:
        is_classifier = True
        def predict(self, X):
            return np.ones(len(X))
    cost = extract("core/services/model_training_service.py",
                   "_calculate_cost_adjusted_metrics",
                   {"IncrementalTrainingModel": _FakeModel})
    model = _FakeModel()
    # gross mean = 0.01/step; one entry change over 100 steps ->
    # cost/step = 0.001 * 0.01, NOT 0.001 total.
    _los = extract("core/services/model_training_service.py",
                   "_long_only_signals")
    _self = SimpleNamespace(_long_only_signals=_los)  # staticmethod
    r = cost(_self, model, np.zeros((100, 1)),
             np.full(100, 0.01), {"cost_per_trade": 0.001})
    # 入场+终端清仓两次成本 /100 步
    assert approx(r["net_return"], 0.01 - 2 * 0.001 * 0.01, 1e-7), r
    stats = extract("core/services/model_training_service.py",
                    "_compute_walkforward_statistics")
    rets = np.tile([0.02, -0.01], 500)  # n=1000
    s = stats(SimpleNamespace(), rets)
    expect = rets.mean() / rets.std(ddof=1) * math.sqrt(252)  # 样本标准差
    assert approx(s["sharpe"], expect, 1e-6), (s, expect)


# Q20/Q21 risk ---------------------------------------------------------------
def test_q20_cvar_ties_mass_weighted():
    from core.risk_metrics import var_cvar
    # 90 bars +1%, 5 bars 0% (ties at threshold), 5 bars -10%.
    r = np.array([0.01] * 90 + [0.0] * 5 + [-0.10] * 5)
    var, cvar = var_cvar(r, 0.95)
    # alpha=5%: tail is exactly the five -10% bars -> CVaR=10%.
    # Old <=threshold included the 0% ties and diluted it.
    assert approx(cvar, 0.10, 1e-9), (var, cvar)


def test_q21_sharpe_ci_annualised_se():
    from core.performance.professional_risk_metrics import (
        ProfessionalRiskMetrics)
    rng = np.random.RandomState(0)
    rets = pd.Series(rng.normal(0.001, 0.01, 252))
    out = ProfessionalRiskMetrics().calculate_sharpe_ratio_enhanced(rets)
    sr, n, f = out["sharpe_ratio"], 252, 252
    expect = 1.959964 * math.sqrt((f + 0.5 * sr ** 2) / n)
    assert approx(out["confidence_interval_95"], expect, 1e-4), out


# Q22/Q23 features ------------------------------------------------------------
def test_q22_adx_not_all_nan_and_q23_warmup_nan():
    spec = importlib.util.spec_from_file_location(
        "advanced_indicators", ROOT / "features/advanced_indicators.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    create_market_regime_features = mod.create_market_regime_features
    n = 80
    close = 100 + np.cumsum(np.random.RandomState(1).normal(0.3, 1, n))
    df = pd.DataFrame({
        "open": close, "high": close + 1, "low": close - 1,
        "close": close, "volume": np.full(n, 1000.0)},
        index=pd.date_range("2026-01-01", periods=n, freq="D"))
    out = create_market_regime_features(df.copy())
    assert out["adx"].notna().sum() > 20, out["adx"].tail()
    src_b = (ROOT / "features/basic_indicators.py").read_text()
    src_a = (ROOT / "features/advanced_indicators.py").read_text()
    assert ".fillna(method='ffill').fillna(0)" not in src_b
    assert ".fillna(method='ffill').fillna(0)" not in src_a


# Q27/Q28/Q29 ------------------------------------------------------------------
def test_q27_chunk_boundary_return():
    core = extract("backtest/backtest_optimizer.py", "_core_state",
                   {"DEFAULT_COST_MODEL": SimpleNamespace(
                       commission_pct=0.0, slippage_pct=0.0,
                       min_commission=0.0, stamp_tax_pct=0.0,
                       transfer_fee_pct=0.0, allow_short=False, lot_size=1)})
    prices = np.array([11.0, 12.1])
    signals = np.array([0.0, 0.0])
    ones = np.ones(2, dtype=bool)
    pos, cap, rets, *_ = core(
        prices, signals, ones, ones, np.array([1, 2]),
        1000.0, 100.0, 0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        False, 1.0, 1.0, prev_equity=2000.0)
    # cash 1000 + held 100 sh: equity 2100 vs prev close 2000 -> +5%
    assert approx(rets[0], 0.05, 1e-9), (cap, rets)
    src = (ROOT / "backtest/backtest_optimizer.py").read_text()
    assert "result['returns'] = result['capital'].pct_change()" in src


def test_q28_ultra_cache_key_and_dropna():
    key = extract("backtest/ultra_performance_optimizer.py",
                  "_data_cache_key", {"hashlib": __import__("hashlib")})
    a = pd.DataFrame({"close": [1.0, 2.0], "signal": [1, 0]})
    b = pd.DataFrame({"close": [1.0, 2.0], "other": [1, 0]})
    c = a.copy(); c.index = [10, 11]
    assert key(a) != key(b) and key(a) != key(c) and key(a) == key(a.copy())
    src = (ROOT / "backtest/ultra_performance_optimizer.py").read_text()
    assert "dropna(subset=_need)" not in src  # R2: no time compression


def test_q29_lot_step_in_njit_args_and_cores():
    from core.cost_model import CostModel
    star = CostModel(lot_size=200, lot_step=1)
    args = star.as_njit_args()
    assert len(args) == 8 and args[-2] == 200 and args[-1] == 1
    for rel in ("backtest/backtest_optimizer.py", "backtest/jit_optimizer.py",
                "backtest/ultra_performance_optimizer.py"):
        src = (ROOT / rel).read_text()
        assert "lot_step" in src and "floor(shares / lot_size)" not in src, rel
    # STAR rounding in a real extracted core: budget buys ~350 shares
    core = extract("backtest/jit_optimizer.py", "optimized_backtest_core",
                   {"DEFAULT_COST_MODEL": CostModel()})
    prices = np.array([10.0, 10.0, 10.0])
    signals = np.array([1.0, 0.0, 0.0])
    pos, cap, rets = core(prices, signals, 3500.0, 1.0,
                          0.0, 0.0, 0.0, 0.0, 0.0, False, 200.0, 1.0)
    assert pos[1] == 350.0, pos  # not floored to 200


# Q31/Q32/Q34 ------------------------------------------------------------------
def test_q31_money_manager_cash_cap():
    fn = extract("core/money_manager.py", "calculate_position_size", occurrence=1)
    fake = SimpleNamespace(
        get_param=lambda k, d=None: {"risk_per_trade": 0.02,
                                     "max_position": 0.8}.get(k, d),
        _calculate_position_scale=lambda: 1.0)
    # stop 1 cent away: risk size huge, cash cap = 100k*0.8/10 = 8000
    assert fn(fake, None, 10.0, 9.99, 100000.0) == 8000
    assert fn(fake, None, 10.0, 10.0, 100000.0) == 0   # zero risk/share
    assert fn(fake, None, 0.0, 9.0, 100000.0) == 0


def test_q32_risk_manager_reset_and_closing():
    from core.risk_manager import RiskManager
    rm = RiskManager()
    rm.initialize()
    assert rm.check_trade(1, 10.0, 100000.0) is True
    rm.peak_equity = 200000.0
    rm.current_positions = {"600000": {"amount": 50000}}
    # closing is never blocked, even in deep drawdown
    assert rm.check_trade(-1, 5.0, 50000.0, is_closing=True) is True
    assert rm.check_trade(-1, 5.0, 50000.0, stock_code="600000") is True
    rm.reset()
    assert rm.peak_equity == 0 and rm.current_positions == {}


def test_q34_st_single_source_and_beijing_prefixes():
    spec = importlib.util.spec_from_file_location(
        "limit_price", ROOT / "core/rendering/limit_price.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.get_limit_rate("600001", "*ST x") == 5.0    # main ST
    assert mod.get_limit_rate("300001", "*ST x") == 20.0   # ChiNext ST
    assert mod.get_limit_rate("688001", "*ST x") == 20.0   # STAR ST
    assert mod.get_limit_rate("920001", "*ST x") == 30.0   # Beijing ST
    assert mod.get_limit_rate("430047") == 30.0
    fn = extract("core/services/stock_service.py", "_check_market_match")
    for code in ("bj430047", "bj920001", "bj830001"):
        assert fn(SimpleNamespace(), code, "北交所") is True, code
    assert fn(SimpleNamespace(), "sh600519", "北交所") is False


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_")]
    failed = 0
    for name, fn in tests:
        try:
            fn(); print("PASS", name)
        except Exception as e:  # noqa: BLE001
            failed += 1; print("FAIL", name, repr(e))
    print(f"{len(tests)-failed}/{len(tests)} PASS")
    sys.exit(1 if failed else 0)
