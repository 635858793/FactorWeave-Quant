# -*- coding: utf-8 -*-
"""R8 量化修复回归：AI 选股 PIT/缓存键、训练标签 off-by-one/NaN、
策略缓存键、Panel 入口校验。全部离线假数据管理器，不打真实网络。"""
import asyncio
import contextlib
import os
import threading
from datetime import datetime
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

SEL = datetime(2026, 1, 10)


def _price_df():
    dates = pd.to_datetime(["2026-01-08", "2026-01-09", "2026-01-10",
                            "2026-01-12", "2026-01-13"])  # 后两行是未来
    return pd.DataFrame({"datetime": dates, "close": [10., 11., 12., 99., 99.],
                         "volume": [1000.] * 5})


def _ai_service(data_manager):
    from core.services.ai_selection_integration_service import (
        AISelectionIntegrationService)
    svc = object.__new__(AISelectionIntegrationService)
    svc._data_manager = data_manager
    return svc


def _criteria(**kw):
    from core.services.ai_selection_integration_service import (
        StockSelectionCriteria)
    kw.setdefault("selection_date", SEL)
    return StockSelectionCriteria(**kw)


# ---------- 1. AI 选股 PIT ----------
def test_ai_batch_passes_end_date_and_clips_future():
    from core.utils.error_collector import ErrorCollector
    seen = {}

    class DM:
        async def get_historical_data_batch(self, symbols, period, start_date,
                                            end_date, count):
            seen.update(end_date=end_date, period=period, count=count)
            return {s: _price_df() for s in symbols}  # 取数层漏截未来行

    svc = _ai_service(DM())
    out = asyncio.run(svc._get_stock_data_batch(
        ["600519"], _criteria(time_period=90), ErrorCollector()))
    assert seen["end_date"] == SEL
    df = out["600519"]["price_data"]
    assert df["datetime"].max() <= pd.Timestamp(SEL)
    assert len(df) == 3 and df["close"].max() == 12.0


def test_ai_fallback_passes_end_date_and_clips_future():
    from core.utils.error_collector import ErrorCollector
    seen = {}

    class DM:  # 无 get_historical_data_batch -> 回退路径
        async def get_data_async(self, **kw):
            seen.update(kw)
            return _price_df()  # 回退取数忽略 end_date 返回未来行

    svc = _ai_service(DM())
    out = asyncio.run(svc._get_stock_data_batch(
        ["600519"], _criteria(), ErrorCollector()))
    assert seen["end_date"] == SEL
    df = out["600519"]["price_data"]
    assert df["datetime"].max() <= pd.Timestamp(SEL)
    assert len(df) == 3


def test_ai_clip_pit_fail_closed_without_dates():
    from core.services.ai_selection_integration_service import (
        AISelectionIntegrationService as S)
    assert S._clip_price_data_pit(pd.DataFrame({"close": [1.]}), SEL).empty
    idx_df = _price_df().set_index("datetime")
    clipped = S._clip_price_data_pit(idx_df, SEL)
    assert clipped.index.max() <= pd.Timestamp(SEL) and len(clipped) == 3


def test_ai_cache_key_covers_all_criteria_fields():
    from core.services.ai_selection_integration_service import (
        AISelectionIntegrationService as S, SelectionStrategy)
    base = S._selection_cache_key("strat", _criteria())
    assert base == S._selection_cache_key("strat", _criteria())
    variants = [
        _criteria(stock_codes=["600519"]),
        _criteria(stock_codes=["000001"]),
        _criteria(time_period=30),
        _criteria(data_period="W"),
        _criteria(strategy_type=SelectionStrategy.MOMENTUM_BASED),
        _criteria(sma_period=60),
        _criteria(rsi_min=30.0),
        _criteria(pe_ratio_max=20.0),
        _criteria(rebalance_frequency="weekly"),
        _criteria(selection_date=datetime(2026, 1, 11)),
    ]
    keys = {S._selection_cache_key("strat", v) for v in variants}
    assert base not in keys and len(keys) == len(variants)


# ---------- 2. 训练标签 off-by-one / NaN / VWAP ----------
def _training_service():
    from core.services.model_training_service import ModelTrainingService
    return object.__new__(ModelTrainingService)


def _ohlcv(close):
    close = np.asarray(close, dtype=float)
    return pd.DataFrame({"open": close, "high": close * 1.01,
                         "low": close * 0.99, "close": close,
                         "volume": np.full(len(close), 1000.0)})


def test_extract_targets_truncates_horizon_plus_one():
    svc = _training_service()
    close = np.arange(10.0, 20.0)  # 10..19, n=10
    target, future = svc._extract_targets(_ohlcv(close), "regression", 2, {})
    # entry t+1, exit t+3: last valid t=6 -> 7 rows (旧实现 8 行含假标签)
    assert len(target) == 7 and len(future) == 7
    assert list(target.index) == list(range(7))
    # t=6: entry close[7]=17, exit close[9]=19
    assert future.iloc[-1] == pytest.approx((19 - 17) / 17)


def test_extract_targets_nan_label_dropped_not_zero_filled():
    svc = _training_service()
    close = np.arange(10.0, 22.0)
    close[5] = np.nan  # 毒化 t=2 (exit) 与 t=4 (entry) 的标签
    target, future = svc._extract_targets(_ohlcv(close), "classification", 2, {})
    assert 2 not in target.index and 4 not in target.index
    assert target.notna().all() and future.notna().all()
    assert set(target.unique()) <= {-1, 0, 1}


def test_build_training_matrices_aligns_after_nan_drop():
    svc = _training_service()
    rng = np.random.default_rng(3)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 60)))
    close[30] = np.nan
    feats, targets, future = svc._build_training_matrices(
        _ohlcv(close), "classification", {}, horizon=5)
    assert len(feats) == len(targets) == len(future)
    assert np.isfinite(future).all()
    # n=60, horizon=5 -> 54 个候选行，NaN 至少再丢 2 行
    assert len(targets) <= 52


def test_purge_is_horizon_plus_one():
    svc = _training_service()
    out = svc._split_training_validation(
        np.arange(100), np.arange(100), np.arange(100),
        {"validation_ratio": 0.2, "prediction_horizon": 5})
    assert len(out["val_features"]) == 20
    assert len(out["train_features"]) == 74  # 80 - (5+1)
    # 最后一个训练标签 t=73 出场 73+5+1=79 < 验证起点 80，不偷看
    assert out["train_features"][-1] == 73


def test_training_features_truncate_horizon_plus_one():
    from core.services.feature_engineering import FeatureEngineer
    df = _ohlcv(np.linspace(10, 20, 50))
    out = FeatureEngineer().extract_training_features(df, horizon=5)
    # horizon+1 tail truncation AND 20-bar warmup dropped
    assert len(out) == 50 - 6 - 20
    assert out.notna().all().all()


def test_vwap_rolling_window_forgets_old_bars():
    from core.services.feature_engineering import FeatureEngineer, FeatureType
    rng = np.random.default_rng(1)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 40)))
    df = _ohlcv(close)
    fe = FeatureEngineer()
    vwap_a = fe.generate_features(df, [FeatureType.VOLUME])["vwap"]
    df2 = df.copy()
    df2.loc[0, ["open", "high", "low", "close"]] *= 5
    df2.loc[0, "volume"] *= 100
    vwap_b = fe.generate_features(df2, [FeatureType.VOLUME])["vwap"]
    # 20 根滚动窗口：第 25 根起不再受第 0 根影响（全历史 cumsum 会永久污染）
    pd.testing.assert_series_equal(vwap_a.iloc[25:], vwap_b.iloc[25:])
    assert vwap_a.iloc[10] != vwap_b.iloc[10]  # 窗口内仍敏感，证明真在算


# ---------- 3. 策略缓存键 ----------
def test_strategy_data_hash_covers_middle_rows():
    from core.strategy.strategy_engine import StrategyEngine
    eng = object.__new__(StrategyEngine)
    eng.logger = SimpleNamespace(warning=lambda *a, **k: None)
    data = pd.DataFrame({"close": np.arange(50.0)})
    h1 = eng._generate_data_hash(data)
    changed = data.copy()
    changed.loc[25, "close"] = 999.0  # head/tail 不变
    assert eng._generate_data_hash(changed) != h1
    assert eng._generate_data_hash(data.copy()) == h1


def test_strategy_params_fingerprint_normalized():
    from core.strategy.strategy_engine import StrategyEngine as E
    a = SimpleNamespace(get_parameters_dict=lambda: {"x": 1, "y": (1, 2)})
    b = SimpleNamespace(get_parameters_dict=lambda: {"y": [1, 2], "x": 1})
    c = SimpleNamespace(get_parameters_dict=lambda: {"x": 2, "y": [1, 2]})
    d = SimpleNamespace(get_parameters_dict=lambda: {"x": "1", "y": [1, 2]})
    assert E._params_fingerprint(a) == E._params_fingerprint(b)
    assert E._params_fingerprint(a) != E._params_fingerprint(c)
    assert E._params_fingerprint(a) != E._params_fingerprint(d)


def test_strategy_hot_update_clears_cache_and_replays(monkeypatch):
    import core.strategy.strategy_engine as se

    calls = {"gen": 0, "invalidated": []}

    class FakeStrategy:
        def __init__(self):
            self.parameters = {"window": SimpleNamespace(value=5)}

        def get_parameters_dict(self):
            return {"window": self.parameters["window"].value}

        def set_parameter(self, k, v):
            self.parameters[k].value = v
            return True

        def get_required_columns(self):
            return ["close"]

        def generate_signals(self, data):
            calls["gen"] += 1
            return [self.parameters["window"].value]

    class FakeCache:
        def __init__(self):
            self.store = {}

        def get(self, k):
            return self.store.get(k)

        def put(self, k, v, **kw):
            self.store[k] = v

        def invalidate_by_strategy(self, name):
            calls["invalidated"].append(name)
            self.store.clear()

        def clear(self):
            self.store.clear()

    monkeypatch.setattr(se, "get_strategy_factory",
                        lambda: SimpleNamespace(
                            create_strategy=lambda name: FakeStrategy()))
    eng = object.__new__(se.StrategyEngine)
    eng.logger = SimpleNamespace(info=lambda *a, **k: None,
                                 debug=lambda *a, **k: None,
                                 warning=lambda *a, **k: None,
                                 error=lambda *a, **k: None)
    eng.cache = FakeCache()
    eng._strategy_update_lock = threading.RLock()
    eng._stats_lock = threading.Lock()
    eng._execution_stats = {"total_executions": 0, "successful_executions": 0,
                            "failed_executions": 0, "total_execution_time": 0.0,
                            "cache_hits": 0, "cache_misses": 0}
    eng._strategy_params_override = {}
    eng._code_fingerprint_cache = {}
    eng._auto_submit_orders = False
    eng.performance_monitor = SimpleNamespace(
        measure_time=lambda name: contextlib.nullcontext())
    eng.database_service = None
    eng._database_service_initialized = True

    data = pd.DataFrame({"close": [1.0, 2.0, 3.0]})
    sig1, _ = eng.execute_strategy("fake", data, save_to_db=False)
    sig2, info2 = eng.execute_strategy("fake", data, save_to_db=False)
    assert sig1 == [5] and info2["cache_hit"] and calls["gen"] == 1

    assert eng.update_strategy_params("fake", {"window": 20})
    assert calls["invalidated"] == ["fake"]
    sig3, info3 = eng.execute_strategy("fake", data, save_to_db=False)
    # 热更新真正生效（新实例重放覆盖）且不命中旧参数缓存
    assert sig3 == [20] and not info3["cache_hit"] and calls["gen"] == 2


# ---------- 4. Panel 入口校验 ----------
def _panel(signals, **kw):
    from backtest.panel_engine import run_panel_backtest
    n = len(signals)
    price = np.full((n, 1), 10.0)
    return run_panel_backtest(["600519"], price, price.copy(),
                              np.asarray(signals, dtype=float).reshape(-1, 1),
                              volume=np.full((n, 1), 1e6), **kw)


@pytest.mark.parametrize("bad", [2.0, 0.5, -1.5, np.nan, np.inf])
def test_panel_rejects_illegal_signals(bad):
    with pytest.raises(ValueError, match="signals"):
        _panel([1.0, bad, 0.0, 0.0])


@pytest.mark.parametrize("field,bad", [("cash_div", np.nan),
                                       ("cash_div", np.inf),
                                       ("bonus_ratio", np.nan),
                                       ("bonus_ratio", -np.inf),
                                       ("bonus_ratio", -1.0)])
def test_panel_rejects_nonfinite_corporate_actions(field, bad):
    arr = np.zeros((4, 1))
    arr[2, 0] = bad
    with pytest.raises(ValueError, match=field):
        _panel([1.0, 0.0, 0.0, 0.0], **{field: arr})


def test_panel_valid_inputs_still_run():
    r = _panel([1.0, 0.0, -1.0, 0.0],
               cash_div=np.zeros((4, 1)), bonus_ratio=np.zeros((4, 1)))
    assert r.trade_count[0] == 2


def test_ai_explanation_fallback_pit():
    from core.utils.error_collector import ErrorCollector
    seen = {}

    class DM:  # 无批量方法 -> 解释回退逐个取数
        async def get_data_async(self, **kw):
            seen.update(kw)
            return _price_df()

        async def get_fundamental_data(self, code):
            return {}

    svc = _ai_service(DM())
    out = asyncio.run(svc._get_stock_data_batch_for_explanation(
        ["600519"], _criteria(), ErrorCollector()))
    assert seen["end_date"] == SEL
    df = out["600519"]["price_data"]
    assert df["datetime"].max() <= pd.Timestamp(SEL) and len(df) == 3
