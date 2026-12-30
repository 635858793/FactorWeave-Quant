"""迭代26: trend/wave编造、anomaly默认关、情绪计数、ai_prediction透传。"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pandas as pd


def _kdata(n=80):
    c = 10 + np.sin(np.arange(n) / 5.0)
    return pd.DataFrame({
        "open": c, "close": c, "high": c * 1.02, "low": c * 0.98,
        "volume": [100000] * n,
    }, index=pd.date_range("2024-01-01", periods=n, freq="B"))


def test_trend_key_levels_not_constant_percent():
    from gui.widgets.analysis_tabs.trend_tab import TrendAnalysisTab
    tab = TrendAnalysisTab.__new__(TrendAnalysisTab)
    tab.current_kdata = _kdata()
    tab.period_spin = type("S", (), {"value": staticmethod(lambda: 60)})()
    pred = tab._generate_trend_predictions()
    price = float(tab.current_kdata["close"].iloc[-1])
    kl = pred["key_levels"]
    assert kl["resistance"] != price * 1.04
    assert kl["support"] != price * 0.96
    assert pred["target_price_basis"] == "scenario_assumption_unvalidated"
    levels = tab._analyze_support_resistance()
    assert levels, "sin波应有极值"
    for lv in levels:
        assert lv["validity"] == "未验证"
        assert isinstance(lv["test_count"], int) and lv["test_count"] >= 1


def test_wave_zero_evidence_not_confirmed():
    from gui.widgets.analysis_tabs.wave_tab_pro import WaveAnalysisTabPro
    tab = WaveAnalysisTabPro.__new__(WaveAnalysisTabPro)
    tab.elliott_config = {"fibonacci_ratios": [0.382, 0.5, 0.618]}
    # 零振幅、无斐波那契命中:评分必须为0(旧版0.5+精度0.25恒确认)
    score = tab._calculate_wave_confidence(
        {"price": 10.0}, {"price": 10.0}, 0.0, 5,
        np.array([10.0, 10.0]), np.array([10.0, 10.0]))
    assert score == 0.0


def test_anomaly_auto_repair_default_off():
    from core.ai.data_anomaly_detector import AnomalyDetectionConfig, RepairResult
    assert AnomalyDetectionConfig().auto_repair_enabled is False
    assert RepairResult.__dataclass_fields__["confidence_calibrated"].default is False


def test_sentiment_counts_not_fabricated():
    from core.agents.sentiment_agent import SentimentAnalysisAgent
    agent = SentimentAnalysisAgent.__new__(SentimentAnalysisAgent)
    out = agent._calculate_sentiment_score(
        {"raw_data": {}}, {"momentum": 1.0})  # trend_strength缺失不补0.5
    assert out == 0.0
    from plugins.sentiment_data_sources.multi_source_sentiment_plugin import (
        MultiSourceSentimentPlugin)
    plugin = MultiSourceSentimentPlugin.__new__(MultiSourceSentimentPlugin)
    assert plugin._calculate_composite_score([]) is None


def test_ai_prediction_format_confidence_none():
    from core.services.ai_prediction_service import AIPredictionService, PredictionType
    svc = AIPredictionService.__new__(AIPredictionService)
    out = svc._format_prediction_result(2, 0.8, PredictionType.TREND)
    assert out["confidence"] is None
    assert out["score"] == 0.8
    assert out["confidence_calibrated"] is False


def test_data_router_prior_not_exposed_as_measured():
    from core.data_router import DataRouter
    router = DataRouter.__new__(DataRouter)
    router._data_sources = {}
    from core.data_router import DataSourceInfo, DataSource
    from core.plugin_types import AssetType
    info = DataSourceInfo(source=list(DataSource)[0], asset_types=[AssetType.STOCK_A],
                          data_types=[], success_rate=0.95)
    router._data_sources = {info.source: info}
    import threading
    router._router_lock = threading.RLock()
    st = router.get_data_sources_status()[info.source.value]
    assert st["success_rate"] is None
    assert st["prior_success_rate"] == 0.95
    assert st["is_available"] is None and st["verified"] is False
    assert router._estimate_latency(info.source) is None


def test_sector_style_theme_not_industry_relabel():
    from core.services.asset_fallback_loader import AssetFallbackLoader
    loader = AssetFallbackLoader.__new__(AssetFallbackLoader)
    assert loader._get_common_sectors("style").empty
    assert loader._get_common_sectors("theme").empty
    assert not loader._get_common_sectors("industry").empty


def test_quality_gate_default_on():
    from utils.config_types import DataConfig
    assert DataConfig().reject_low_quality_kline is True
    assert DataConfig.from_dict({}).reject_low_quality_kline is True
