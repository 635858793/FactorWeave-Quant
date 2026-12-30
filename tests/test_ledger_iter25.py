"""迭代25: signal_aggregator/base_detector 字段名 + 回测校验 fail-closed。"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pandas as pd
import pytest
from unittest.mock import MagicMock


def _good(n=60):
    idx = pd.date_range("2024-01-01", periods=n, freq="B")
    c = np.linspace(10, 12, n)
    return pd.DataFrame(
        {"open": c, "high": c * 1.01, "low": c * 0.99, "close": c,
         "volume": [100000] * n, "signal": [1] + [0] * (n - 1)}, index=idx)


def test_trading_signal_score_not_confidence():
    from gui.widgets.signal_aggregator import TechnicalSignalDetector
    sigs = TechnicalSignalDetector().detect_signals(
        pd.DataFrame({"close": [1.0, 2.0]}), {"rsi": 90})
    assert len(sigs) == 1
    assert sigs[0].direction == "sell"
    assert sigs[0].score == pytest.approx((90 - 70) / 30)
    assert sigs[0].confidence is None
    assert sigs[0].confidence_calibrated is False


def test_base_detector_importable_and_score():
    # 既有断链: SignalType 不存在导致整模块 import 即崩
    from gui.widgets.signal_detectors.base_detector import SignalDetectorRegistry
    reg = SignalDetectorRegistry()
    assert set(reg.detectors) == {"fundamental", "volume"}
    out = reg.detect_all_signals({"fundamental": {"pe_ratio": 50, "roe": 20}})
    scores = sorted(s.score for s in out["fundamental"])
    assert scores == [pytest.approx(2 / 3), pytest.approx(2 / 3)]
    assert all(s.confidence is None for s in out["fundamental"])


def test_aggregator_overall_score_uncalibrated():
    from gui.widgets.signal_aggregator import SignalAggregator, AlertLevel
    agg = SignalAggregator()
    alerts = agg.process_data(
        pd.DataFrame({"close": [1.0, 2.0, 3.0]}), {"rsi": 90},
        {"fear_greed_index": 90})
    assert alerts
    assert all(a.score_calibrated is False for a in alerts)
    assert any(a.level == AlertLevel.DANGER for a in alerts)
    stats = agg.get_signal_statistics()
    assert stats["sell_signals"] == 2
    assert stats["average_score"] == pytest.approx(0.7833333, abs=1e-6)


def test_backtest_good_data_runs():
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    r = UnifiedBacktestEngine().run_backtest(_good())
    assert isinstance(r, dict) and r


@pytest.mark.parametrize("mutate", [
    lambda d: d.iloc[0:0],
    lambda d: d.drop(columns=["open"]),
    lambda d: d.assign(volume=[np.nan] + [100000] * 59),
])
def test_backtest_bad_data_rejected(mutate):
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    with pytest.raises(ValueError):
        UnifiedBacktestEngine().run_backtest(mutate(_good()))


def test_backtest_validator_unavailable_fail_closed():
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    e = UnifiedBacktestEngine()
    e.data_validator = None
    e._validator_error = "probe"
    with pytest.raises(ValueError, match="验证器不可用"):
        e.run_backtest(_good())


def test_backtest_validator_exception_fail_closed():
    from backtest.unified_backtest_engine import UnifiedBacktestEngine

    class Boom:
        def validate_backtest_data(self, *a, **k):
            raise RuntimeError("boom")

    e = UnifiedBacktestEngine()
    e.data_validator = Boom()
    with pytest.raises(ValueError, match="验证器执行失败"):
        e.run_backtest(_good())


def test_backtest_validator_bad_shape_fail_closed():
    from backtest.unified_backtest_engine import UnifiedBacktestEngine

    class NoIsValid:
        def validate_backtest_data(self, *a, **k):
            return object()

    e = UnifiedBacktestEngine()
    e.data_validator = NoIsValid()
    with pytest.raises(ValueError, match="数据验证失败"):
        e.run_backtest(_good())


def test_portfolio_unparseable_index_rejected():
    from backtest.unified_backtest_engine import PortfolioBacktestEngine
    df = _good(10)
    df.index = ["not-a-date"] * 10
    with pytest.raises(ValueError, match="索引不可解析"):
        PortfolioBacktestEngine().run_portfolio_backtest(
            {"600000": df}, {"600000": 1.0})


def test_completeness_production_missing_column_coverage():
    """Fix1 去复刻: 生产完整性缺整列按覆盖率扣分, 不冒充满分。"""
    from core.gui.rendering.data_adapter import DataAdapter, DataSchema, DataFormat
    adapter = DataAdapter.__new__(DataAdapter)
    schema = DataSchema(name="ohlcv", format=DataFormat.OHLCV,
                        required_columns=["open", "high", "low", "close", "volume"])
    full = pd.DataFrame({c: [1.0, 2.0] for c in schema.required_columns})
    assert adapter._calculate_completeness(full, schema) == 1.0
    missing_vol = full.drop(columns=["volume"])
    assert adapter._calculate_completeness(missing_vol, schema) == pytest.approx(0.8)
    with_nan = full.copy()
    with_nan.loc[0, "open"] = np.nan
    assert adapter._calculate_completeness(with_nan, schema) == pytest.approx(0.5)
    assert adapter._calculate_completeness(full.iloc[0:0], schema) == 0.0


def test_get_ohlcv_production_exact():
    """Fix8 去复刻: 生产 MarketDataAggregator.get_ohlcv 精确值。"""
    from core.events.aggregators import MarketDataAggregator
    agg = MarketDataAggregator.__new__(MarketDataAggregator)
    import threading
    from collections import defaultdict
    agg._lock = threading.RLock()
    agg._tick_data = defaultdict(list)
    assert agg.get_ohlcv("600000") is None
    agg._tick_data["600000"] = [
        {"price": 10.0, "volume": 100},
        {"price": 12.0, "high": 13.0, "low": 11.0, "volume": 200},
        {"price": 11.0, "volume": 300},
    ]
    r = agg.get_ohlcv("600000")
    assert (r["open"], r["high"], r["low"], r["close"],
            r["volume"], r["tick_count"]) == (10.0, 13.0, 10.0, 11.0, 600, 3)


def test_price_breakthrough_prior_bars():
    from gui.widgets.signal_aggregator import TechnicalSignalDetector
    n = 25
    df = pd.DataFrame({"open": [10.0] * n, "high": [10.0] * (n - 1) + [10.5],
                       "low": [9.0] * n, "close": [10.0] * (n - 1) + [10.4],
                       "volume": [1000] * n})
    sigs = TechnicalSignalDetector()._detect_price_breakthrough(
        df, pd.Timestamp("2026-12-30"))
    assert sigs is not None and sigs.direction == "buy" and sigs.score == 0.8
    flat = df.copy()
    flat.loc[n - 1, ["high", "close"]] = [10.0, 10.0]
    assert TechnicalSignalDetector()._detect_price_breakthrough(
        flat, pd.Timestamp("2026-12-30")) is None


def test_negative_pe_not_buy():
    from gui.widgets.signal_detectors.base_detector import FundamentalSignalDetector
    d = FundamentalSignalDetector()
    sig = d._detect_pe_signal(-5.0, pd.Timestamp("2026-12-30"))
    assert sig.direction == "sell" and "亏损" in sig.message
    assert d._detect_pe_signal(10.0, pd.Timestamp("2026-12-30")).direction == "buy"


def test_plugin_health_unverified_not_healthy():
    from core.services.plugin_service import PluginService, PluginLifecycle
    svc = PluginService.__new__(PluginService)
    meta = MagicMock()
    meta.state = PluginLifecycle.ACTIVATED
    svc._plugins = {"p1": meta, "p2": meta}
    svc._plugin_instances = {"p1": object(), "p2": MagicMock(
        health_check=lambda: MagicMock(is_healthy=True))}
    assert svc._check_plugin_health("p1") is None
    assert svc._check_plugin_health("p2") is True


def test_uni_plugin_no_method_not_connected():
    from core.services.uni_plugin_data_manager import UniPluginDataManager
    mgr = UniPluginDataManager.__new__(UniPluginDataManager)
    assert mgr._attempt_plugin_connection(object(), "x") is False

    class InitFail:
        def initialize(self):
            return False
    assert mgr._attempt_plugin_connection(InitFail(), "y") is False


def test_sentiment_base_no_probe_not_connected():
    from plugins.sentiment_data_sources.base_sentiment_plugin import (
        BaseSentimentPlugin)
    class Stub(BaseSentimentPlugin):
        def _fetch_raw_sentiment_data(self, **kwargs):
            return None
        def get_available_indicators(self):
            return []
    plugin = Stub.__new__(Stub)
    plugin.config = {}
    assert plugin.test_connection() is False
