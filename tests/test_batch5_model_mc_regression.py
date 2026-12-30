"""Batch5 G2: validation PnL long-only/non-overlap/real costs, CV
purge gap, feature warmup, MC block noise + equal allocation,
announcement next-day, AI score expiry."""
import numpy as np
import pandas as pd
import pytest


def test_announcement_not_usable_same_day():
    from core.quant_rules import pit_fundamental_ok
    assert not pit_fundamental_ok("2025-04-30", "2025-04-30")
    assert pit_fundamental_ok("2025-05-01", "2025-04-30")
    assert not pit_fundamental_ok("2025-04-30", None)


def _svc():
    from core.services.model_training_service import ModelTrainingService
    return ModelTrainingService.__new__(ModelTrainingService)


class _Estimator:
    def __init__(self, preds):
        self._preds = np.asarray(preds, dtype=float)

    def predict(self, features):
        return self._preds[:len(features)]


def _Model(preds):
    from core.services.model_training_service import (
        IncrementalTrainingModel)
    return IncrementalTrainingModel(
        "test", _Estimator(preds), is_classifier=True)


def test_validation_pnl_no_short_profits():
    svc = _svc()
    # prediction -1 while price falls: old code booked +10% short profit
    model = _Model([-1, -1, -1, -1])
    out = svc._calculate_cost_adjusted_metrics(
        model, np.zeros((4, 2)), np.array([-0.10] * 4), {})
    assert out["gross_return"] == 0.0
    assert out["allow_short"] is False
    out_short = svc._calculate_cost_adjusted_metrics(
        model, np.zeros((4, 2)), np.array([-0.10] * 4),
        {"allow_short": True})
    assert out_short["gross_return"] == pytest.approx(0.10)


def test_validation_pnl_non_overlapping_and_real_costs():
    svc = _svc()
    model = _Model([1] * 20)
    out = svc._calculate_cost_adjusted_metrics(
        model, np.zeros((20, 2)), np.full(20, 0.05),
        {"prediction_horizon": 5})
    assert out["validation_trades_sampled"] == 4  # 20/5 non-overlapping
    # entry+exit cost from CostModel, not flat 0.0005
    assert out["entry_cost_pct"] == pytest.approx(0.00025 + 0.00001 + 0.001)
    assert out["exit_cost_pct"] == pytest.approx(
        out["entry_cost_pct"] + 0.0005)
    assert out["net_return"] < out["gross_return"]


def test_walkforward_stats_compounded_and_active_winrate():
    svc = _svc()
    stats = svc._compute_walkforward_statistics(
        np.array([0.10, 0.0, -0.05, 0.0]), horizon=1)
    assert stats["total_return"] == pytest.approx(1.10 * 0.95 - 1)
    assert stats["win_rate"] == pytest.approx(0.5)  # flat days excluded
    assert stats["max_drawdown"] == pytest.approx(-0.05)


def test_auto_ml_cv_purge_gap():
    from core.services.auto_ml_optimizer import AutoMLOptimizer
    opt = AutoMLOptimizer("random_forest", cv=3, label_horizon=5)
    assert opt.label_horizon == 5
    # gap actually applied: capture cv object via cross_val_score patch
    import sklearn.model_selection as ms
    captured = {}
    orig = ms.cross_val_score

    def fake(model, X, y, cv=None, scoring=None, n_jobs=None):
        captured["gap"] = cv.gap
        captured["n_splits"] = cv.n_splits
        return np.array([0.5, 0.5, 0.5])

    ms.cross_val_score = fake
    try:
        score = opt._cross_validate(
            {}, np.zeros((30, 2)), np.zeros(30),
            lambda params: object())
    finally:
        ms.cross_val_score = orig
    assert score == 0.5
    assert captured["gap"] == 6  # horizon + 1


def test_feature_selection_purge_gap_param():
    import inspect
    from features.feature_selection import enhanced_feature_selection
    sig = inspect.signature(enhanced_feature_selection)
    assert "label_horizon" in sig.parameters


def test_training_features_warmup_dropped_and_scaled():
    from core.services.feature_engineering import FeatureEngineer
    n = 60
    close = np.linspace(100, 160, n)
    df = pd.DataFrame({
        "open": close, "high": close * 1.01, "low": close * 0.99,
        "close": close, "volume": np.full(n, 1e6)})
    out = FeatureEngineer().extract_training_features(df, horizon=5)
    assert out.notna().all().all()
    assert len(out) == n - 6 - 20
    # price_change relative (~0.01), not raw diff (~1.0)
    assert out["price_change"].abs().max() < 0.05
    assert out["avg_true_range"].abs().max() < 0.1


def test_mc_block_noise_and_equal_allocation():
    from core.services.ai_selection_backtest_service import (
        AISelectionBacktestService, AISelectionBacktestConfig)
    svc = AISelectionBacktestService.__new__(AISelectionBacktestService)
    dates = pd.date_range("2024-01-01", periods=20, freq="B")
    rows = []
    for sym in ("600001", "600002"):
        for d in dates:
            rows.append({"date": d, "symbol": sym, "close": 10.0,
                         "ai_signal": 1})
    signals = pd.DataFrame(rows)
    cfg = AISelectionBacktestConfig(
        initial_capital=100_000, position_size=0.5,
        monte_carlo_simulations=5, benchmark_symbol="000300")
    # simplified backtest: both names bought (equal allocation, the
    # second name is not starved by the first)
    res = svc._run_simplified_backtest(signals, signals.copy(), cfg)
    assert res["total_trades"] >= 2
    mc = svc._run_monte_carlo_simulation(signals, cfg, signals.copy())
    assert mc["noise_model"] == "block_constant_per_symbol"
    assert mc["simulations_count"] == 5


def test_ai_score_expiry():
    import inspect
    from core.services.ai_selection_backtest_service import (
        AISelectionBacktestService)
    sig = inspect.signature(
        AISelectionBacktestService._generate_ai_selection_signals)
    assert sig.parameters["score_valid_days"].default == 10
