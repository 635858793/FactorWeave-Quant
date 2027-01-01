"""迭代171回归:信号标准化/事件总线/身份伪造/风险假低估/缓存活引用/容器串号/行情插件/部署门。"""
import pandas as pd
import pytest


def _kline(n=40, symbol="600519.SH", start_price=100.0):
    dates = pd.date_range(end=pd.Timestamp.today().normalize(), periods=n, freq="D")
    close = [start_price + i * 0.5 for i in range(n)]
    return pd.DataFrame({
        "datetime": dates, "symbol": symbol,
        "open": close, "high": [c + 1 for c in close],
        "low": [c - 1 for c in close], "close": close,
        "volume": [1000] * n,
    })


def test_standardize_identity_conflict_rejects_batch():
    from core.utils.data_standardizer import DataStandardizer
    df = _kline()
    df.loc[5, "symbol"] = "000001.SZ"
    with pytest.raises(ValueError, match="身份"):
        DataStandardizer.standardize_kline_data(df, symbol="600519.SH")


def test_standardize_drops_future_and_bad_rows_with_partial_marker():
    from core.utils.data_standardizer import DataStandardizer
    df = _kline(10)
    future = df.iloc[[0]].copy()
    future["datetime"] = pd.Timestamp.today() + pd.Timedelta(days=30)
    bad = df.iloc[[1]].copy()
    bad["close"] = float("nan")
    bad["datetime"] = df["datetime"].iloc[1] + pd.Timedelta(hours=1)
    out = DataStandardizer.standardize_kline_data(
        pd.concat([df, future, bad], ignore_index=True), symbol="600519.SH")
    assert len(out) == 10
    assert out.attrs.get("partial") or out.attrs.get("dropped_rows")


def test_standardize_clean_frame_not_degraded():
    from core.utils.data_standardizer import DataStandardizer
    out = DataStandardizer.standardize_kline_data(_kline(10), symbol="600519.SH")
    assert len(out) == 10
    assert not out.attrs.get("partial")


def test_base_signal_calculate_works_and_labels_uncalibrated():
    from core.signal.factory import SignalFactory
    signals = SignalFactory.calculate_signals("base", _kline(60), symbol="600519.SH")
    assert isinstance(signals, list)
    for s in signals:
        assert s.confidence_calibrated is False


def test_factory_degraded_empty_raises_not_fake_no_signal():
    from core.signal.factory import SignalFactory
    bad = _kline(5)
    bad["symbol"] = "000001.SZ"
    with pytest.raises(Exception):
        SignalFactory.calculate_signals("base", bad, symbol="600519.SH")


def test_event_bus_handler_typeerror_single_execution():
    from core.events.event_bus import EventBus
    bus = EventBus(async_execution=False, deduplication_window=0)
    calls = []

    def handler(event):
        calls.append(1)
        raise TypeError("handler internal bug")

    bus.subscribe("t171", handler)
    receipt = bus.publish("t171", value=1)
    assert len(calls) == 1
    assert receipt.get("errors", 0) >= 1
    assert bus.get_stats().get("errors", 0) >= 1


def test_event_bus_dispose_terminal():
    from core.events.event_bus import EventBus
    bus = EventBus(async_execution=False, deduplication_window=0)
    bus.dispose()
    with pytest.raises(Exception):
        bus.subscribe("t171", lambda e: None)
    receipt = bus.publish("t171", value=1)
    assert receipt.get("disposed") is True


def test_event_bus_dedup_type_tagged():
    from core.events.event_bus import EventBus
    bus = EventBus(async_execution=False, deduplication_window=60)
    seen = []
    bus.subscribe("t171d", lambda e: seen.append(e))
    bus.publish("t171d", value=1)
    bus.publish("t171d", value="1")
    assert len(seen) == 2


def test_uni_plugin_unknown_code_not_fabricated_sz():
    from core.services.uni_plugin_data_manager import UniPluginDataManager
    mgr = UniPluginDataManager.__new__(UniPluginDataManager)
    norm = mgr._create_data_normalizer()
    out = norm.normalize_stock_list(
        [{"code": "999999", "name": "x"}, {"code": "600519", "name": "y"},
         {"code": "ABC123", "name": "z"}], "eastmoney")
    assert [str(r.get("code")) for r in out] == ["600519.SH"]
    out2 = norm.normalize_stock_list(
        [{"code": "000001", "name": "a", "market": "SH"}], "sina")
    assert out2[0]["code"] == "000001.SZ" and out2[0]["market"] == "SZ"


def test_enhanced_risk_zero_confidence_not_dilute_high():
    from core.risk_monitoring.enhanced_risk_monitor import (
        EnhancedRiskMonitor, RiskMetric, RiskLevel, RiskCategory)
    mon = EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    metric = RiskMetric(name="m", value=1.0, threshold=0.5,
                        level=RiskLevel.EXTREME, category=RiskCategory.MARKET_RISK,
                        confidence=0.0)
    assert mon._metric_to_score(metric) == 1.0
    metric.confidence = True
    assert mon._metric_to_score(metric) == 1.0


def test_circuit_breaker_coroutine_not_fake_success():
    from core.risk.enhanced_circuit_breaker import EnhancedCircuitBreaker
    breaker = EnhancedCircuitBreaker("t171")

    async def coro():
        return 1

    with pytest.raises(TypeError):
        breaker.call(coro)


def test_container_named_same_type_no_crosstalk_and_dispose_terminal():
    from core.containers.service_container import ServiceContainer

    class Svc:
        def __init__(self, tag):
            self.tag = tag

    c = ServiceContainer()
    c.register_instance(Svc, Svc("alpha"), name="alpha")
    c.register_instance(Svc, Svc("beta"), name="beta")
    assert c.resolve_by_name("alpha").tag == "alpha"
    assert c.resolve_by_name("beta").tag == "beta"
    c.dispose()
    with pytest.raises(Exception):
        c.resolve_by_name("alpha")


def test_tet_cache_deep_copy_isolation():
    from datetime import timedelta
    from core.tet_data_pipeline import TETDataPipeline, StandardData, StandardQuery
    from core.plugin_types import AssetType, DataType
    pipe = TETDataPipeline.__new__(TETDataPipeline)
    pipe._cache = {}
    pipe._cache_ttl = timedelta(minutes=5)
    query = StandardQuery(symbol="600519.SH", asset_type=AssetType.STOCK_A,
                          data_type=DataType.HISTORICAL_KLINE)
    data = StandardData(data=_kline(3), metadata={}, source_info={},
                        query=query, success=True)
    pipe._set_to_cache("k171", data)
    got = pipe._get_from_cache("k171")
    got.data.iloc[0, got.data.columns.get_loc("close")] = -999
    assert pipe._get_from_cache("k171").data["close"].iloc[0] != -999
    data.data.iloc[0, data.data.columns.get_loc("close")] = -888
    assert pipe._get_from_cache("k171").data["close"].iloc[0] != -888


def test_auto_training_deploy_gate_rejects_bool_metrics():
    from core.services.auto_training_pipeline import AutoTrainingConfig, AutoTrainingPipeline
    pipe = AutoTrainingPipeline.__new__(AutoTrainingPipeline)
    cfg = AutoTrainingConfig()
    result = {
        "test_accuracy": True, "test_f1": True,
        "majority_baseline_accuracy": 0.5, "test_balanced_accuracy": 0.9,
        "test_sample_count": 100, "test_basis": "temporal_oos",
    }
    assert pipe._should_deploy_model(result, cfg) is False
    result.update(test_accuracy=0.95, test_f1=0.95)
    assert pipe._should_deploy_model(result, cfg) is True


def test_auto_training_mutated_string_false_not_enable():
    from core.services.auto_training_pipeline import AutoTrainingConfig, AutoTrainingPipeline
    pipe = AutoTrainingPipeline.__new__(AutoTrainingPipeline)
    cfg = AutoTrainingConfig()
    cfg.allow_cross_sectional_deploy = "false"
    result = {
        "test_accuracy": 0.95, "test_f1": 0.95,
        "majority_baseline_accuracy": 0.5, "test_balanced_accuracy": 0.9,
        "test_sample_count": 100, "test_basis": "cross_sectional",
    }
    assert pipe._should_deploy_model(result, cfg) is False


def test_tencent_missing_trade_date_not_fabricated_today():
    from plugins.data_sources.stock.tencent_plugin import TencentIntradayProvider
    rows, trade_date = TencentIntradayProvider._parse_payload(
        {"code": 0, "data": {"sh600519": {"data": {"data": ["0930 10 100 1000"]}}}},
        "sh600519")
    assert trade_date is None
    rows2, date2 = TencentIntradayProvider._parse_payload(
        {"code": 1, "data": {}}, "sh600519")
    assert rows2 == [] and date2 is None
    qt = ["1", "x", "000001", "10", "9.5"] + ["0"] * 30
    payload = {"data": {"sh600519": {"qt": {"sh600519": qt}}}}
    assert TencentIntradayProvider._parse_prev_close(payload, "sh600519") is None
