"""迭代27: DB直读无分门、通达信假健康、情绪/RSI常数改score。"""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from datetime import datetime
import pandas as pd


def test_sentiment_confidence_constant_migrates_to_score():
    from plugins.sentiment_data_source_interface import SentimentData
    d = SentimentData(indicator_name="x", value=1.0, status="s", change=0.0,
                      signal="hold", suggestion="", timestamp=datetime.now(),
                      source="t", confidence=0.9)
    assert d.confidence is None
    assert d.score == 0.9
    assert d.confidence_calibrated is False
    d2 = SentimentData(indicator_name="x", value=1.0, status="s", change=0.0,
                       signal="hold", suggestion="", timestamp=datetime.now(),
                       source="t")
    assert d2.confidence is None and d2.score == 0.0


def test_technical_signal_rsi_constant_is_score():
    from core.services.analysis_service import TechnicalSignal, SignalType
    sig = TechnicalSignal(signal_id="1", symbol="600519", signal_type=SignalType.BUY,
                          strength=0.5, score=0.7, source_indicator="rsi")
    assert sig.confidence is None and sig.score == 0.7
    assert sig.confidence_calibrated is False
    src = open("core/services/analysis_service.py", encoding="utf-8").read()
    assert "confidence=0.7" not in src


def test_no_hardcoded_quality_fallback_scores(monkeypatch):
    # 行为:无分现场评估低分不放行(与源码守卫同测,防源码-only)
    from core.services.unified_data_manager import UnifiedDataManager
    udm = UnifiedDataManager.__new__(UnifiedDataManager)
    monkeypatch.setattr(udm, "_get_db_quality_score", lambda *a, **k: None)
    monkeypatch.setattr(udm, "_assess_kline_quality", lambda df: 0.0)
    assert udm._db_read_quality_ok(pd.DataFrame(), "600519", "1d", None) is False
    for f in ("core/services/unified_data_manager.py", "core/asset_database_manager.py"):
        src = open(f, encoding="utf-8").read()
        assert "THEN 60.0" not in src and "THEN 65.0" not in src and "ELSE 50.0" not in src, f


def test_db_read_gate_no_score_assesses(monkeypatch):
    from core.services.unified_data_manager import UnifiedDataManager
    udm = UnifiedDataManager.__new__(UnifiedDataManager)
    monkeypatch.setattr(udm, "_get_db_quality_score", lambda *a, **k: None)
    monkeypatch.setattr(udm, "_assess_kline_quality", lambda df: 90.0)
    assert udm._db_read_quality_ok(pd.DataFrame(), "600519", "1d", None) is True
    monkeypatch.setattr(udm, "_assess_kline_quality", lambda df: 10.0)
    assert udm._db_read_quality_ok(pd.DataFrame(), "600519", "1d", None) is False
    monkeypatch.setattr(udm, "_assess_kline_quality", lambda df: None)
    assert udm._db_read_quality_ok(pd.DataFrame(), "600519", "1d", None) is False


def test_tongdaxin_no_default_healthy():
    # 行为:无status统计上报unverified而非healthy
    import threading
    from plugins.data_sources.stock.tongdaxin_plugin import ConnectionPool
    pool = ConnectionPool.__new__(ConnectionPool)
    pool.lock = threading.RLock()
    pool.ip_usage_stats = {"1.2.3.4:7709": {"use_count": 0, "success_count": 0}}
    stats = pool.get_ip_usage_stats()
    assert stats["1.2.3.4:7709"]["status"] == "unverified"
    src = open("plugins/data_sources/stock/tongdaxin_plugin.py", encoding="utf-8").read()
    assert "get('status', 'healthy')" not in src
    assert "仍然认为连接成功" not in src
    assert "'unverified'" in src


def test_assumed_healthy_defaults_removed():
    from plugins.data_sources.stock.tencent_plugin import TencentStockPlugin
    plugin = TencentStockPlugin.__new__(TencentStockPlugin)
    assert plugin.is_connected() is False
    info = plugin.get_connection_info()
    assert info.is_connected is False and info.connection_time is None
    from distributed_node.api.models import NodeHealth
    node = NodeHealth(node_id="n1", node_name="n")
    assert node.status == "unknown" and node.last_heartbeat is None
    from core.data_router import DataSourceInfo, DataSource
    assert DataSourceInfo(source=DataSource.TONGDAXIN, asset_types=[], data_types=[]).is_available is False


def test_sentiment_composite_no_data_none():
    from plugins.sentiment_data_sources.exorde_sentiment_plugin import ExordeSentimentPlugin
    plugin = ExordeSentimentPlugin.__new__(ExordeSentimentPlugin)
    assert plugin._calculate_exorde_composite_score([]) is None
