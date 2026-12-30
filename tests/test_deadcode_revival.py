# -*- coding: utf-8 -*-
"""死代码高价值功能复活接线测试（2026-12-29）。

覆盖四优先项：统一特征库因果性、分类熔断防误熔断、宏观 PIT 过滤、
告警规则 dict->落库->引擎。全部离线，不打真实网络。
"""
import asyncio
import os
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _ohlcv(n=300, seed=7):
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    return pd.DataFrame({
        "open": close * 0.999, "high": close * 1.005, "low": close * 0.995,
        "close": close, "volume": rng.integers(1000, 9999, n).astype(float),
    })


# ---------- 优先1：统一特征库 ----------

def test_feature_engineering_causal_no_future_leak():
    """截断数据特征不变 = 无未来函数"""
    from core.services.feature_engineering import FeatureEngineer
    fe = FeatureEngineer()
    df = _ohlcv()
    full = fe.generate_features(df)
    trunc = fe.generate_features(df.iloc[:200])
    cols = [c for c in full.columns if c not in df.columns]
    assert len(cols) >= 40
    assert "mfi_volume" in cols  # 此前只在清单里从未生成
    pd.testing.assert_frame_equal(full.iloc[:200][cols], trunc[cols])


def test_training_features_causal_and_delegated():
    from core.services.feature_engineering import FeatureEngineer
    fe = FeatureEngineer()
    df = _ohlcv()
    full = fe.extract_training_features(df, horizon=5)
    trunc = fe.extract_training_features(df.iloc[:200], horizon=5)
    # warmup rows dropped (no fabricated fillna samples); causal:
    # truncated run equals the same-index prefix of the full run
    pd.testing.assert_frame_equal(full.iloc[:len(trunc)], trunc)
    # 内嵌实现已改调用统一库
    import inspect
    from core.services.model_training_service import ModelTrainingService
    from core.services.training_data_collector import TrainingDataCollector
    assert "FeatureEngineer" in inspect.getsource(ModelTrainingService._extract_features)
    assert "FeatureEngineer" in inspect.getsource(TrainingDataCollector._calculate_features)
    latest = fe.latest_feature_dict(df)
    assert {"rsi_14", "macd_signal", "volume_ratio", "price_position"} <= set(latest)


def test_feature_engineering_short_data_no_crash():
    from core.services.feature_engineering import FeatureEngineer
    out = FeatureEngineer().generate_features(_ohlcv(10))
    assert len(out) == 10


# ---------- 优先2：分类熔断 ----------

def _make_router():
    from core.data_source_router import DataSourceRouter
    from core.plugin_types import AssetType
    router = DataSourceRouter()
    adapter = MagicMock()
    adapter.get_plugin_info.return_value = SimpleNamespace(
        supported_asset_types=[AssetType.STOCK_A], supported_data_types=None)
    router.register_data_source("em", adapter)
    router.stop_health_check()
    return router


def test_circuit_business_error_does_not_fast_trip():
    """失败注入：无此标的等业务性失败不误熔断整个数据源"""
    from core.data_source_router import CircuitBreakerState
    router = _make_router()
    for _ in range(5):
        router.record_request_result("em", False, error="invalid symbol: XYZ 标的不存在")
    assert router.circuit_breakers["em"].state == CircuitBreakerState.CLOSED
    assert router._consecutive_failures.get("em", 0) == 0


def test_circuit_rate_limit_trips_immediately():
    from core.data_source_router import CircuitBreakerState
    router = _make_router()
    router.record_request_result("em", False, error="429 too many requests rate limit")
    assert router.circuit_breakers["em"].state == CircuitBreakerState.OPEN


def test_circuit_connection_failures_trip_and_recover():
    from core.data_source_router import CircuitBreakerState
    router = _make_router()
    for _ in range(3):
        router.record_request_result("em", False, error="connection refused")
    breaker = router.circuit_breakers["em"]
    assert breaker.state == CircuitBreakerState.OPEN
    assert not breaker.can_execute()
    breaker.last_failure_time = datetime.now() - timedelta(seconds=70)
    assert breaker.can_execute()
    assert breaker.state == CircuitBreakerState.HALF_OPEN
    for _ in range(3):
        router.record_request_result("em", True)
    assert breaker.state == CircuitBreakerState.CLOSED
    report = breaker.get_health_report()
    assert report["recent_failures"][-1]["type"] == "connection"


def test_circuit_failure_classification():
    from core.risk.enhanced_circuit_breaker import EnhancedCircuitBreaker, FailureType
    c = EnhancedCircuitBreaker.classify_failure
    assert c("request timeout") == FailureType.TIMEOUT
    assert c("429 rate limit") == FailureType.RATE_LIMIT
    assert c("invalid symbol") == FailureType.DATA_QUALITY
    assert c("connection reset") == FailureType.CONNECTION_ERROR
    assert c(None) == FailureType.UNKNOWN
    # 泛化空数据不豁免（源被封也返回空，R279 语义）
    assert c("empty data") != FailureType.DATA_QUALITY


def test_risk_gate_never_blocks_closing():
    """只拦开仓不拦平仓语义守住"""
    from core.quant_rules import risk_gate
    assert risk_gate("close_long", True)[0] is True
    assert risk_gate("buy", True)[0] is False


# ---------- 优先3：宏观层 PIT ----------

class _FakeMacroSource:
    async def get_economic_indicator(self, indicator_type, country, start, end, freq=None):
        base = dict(indicator_type=indicator_type, country=country, frequency="monthly",
                    unit="%", source="fake", release_date_estimated=True, revision=0,
                    is_preliminary=False, is_revised=False, confidence_level=0.9,
                    indicator_code="CN_CPI", indicator_name="CPI同比", category="CPI",
                    data_source="fake")
        return [
            {**base, "value": 0.9, "period": "2026-09", "data_date": "2026-09-30",
             "release_date": datetime(2026, 10, 15)},
            {**base, "value": 0.7, "period": "2026-10", "data_date": "2026-10-31",
             "release_date": datetime(2026, 11, 15)},
            {**base, "value": 0.6, "period": "2026-11", "data_date": "2026-11-30",
             "release_date": datetime(2026, 12, 15)},
        ]


def test_macro_pit_release_date_filter(tmp_path):
    from core.services.macro_economic_data_manager import (
        EconomicIndicatorType, MacroEconomicDataManager)
    manager = MacroEconomicDataManager(db_path=str(tmp_path / "macro.db"))
    manager.macro_plugins["fake"] = _FakeMacroSource()
    rows = asyncio.run(manager.get_economic_indicator(
        EconomicIndicatorType.CPI, "CN", datetime(2026, 1, 1), datetime(2026, 12, 31)))
    assert [r.period for r in rows] == ["2026-09", "2026-10", "2026-11"]
    pit = asyncio.run(manager.get_economic_indicator(
        EconomicIndicatorType.CPI, "CN", datetime(2026, 1, 1), datetime(2026, 12, 31),
        as_of=datetime(2026, 11, 1)))
    # 2026-10 期发布日 11-15，as_of 11-01 时不可见
    assert [r.period for r in pit] == ["2026-09"]
    assert pit[0].release_date_estimated is True


def test_macro_revision_vintage_no_leak(tmp_path):
    """源修订值新增 revision 行，旧值保留，PIT 不泄漏"""
    from core.services.macro_economic_data_manager import (
        EconomicIndicator, EconomicIndicatorType, IndicatorFrequency,
        MacroEconomicDataManager)
    manager = MacroEconomicDataManager(db_path=str(tmp_path / "macro.db"))

    def ind(value, release):
        return EconomicIndicator(
            indicator_type=EconomicIndicatorType.CPI, country="CN", value=value,
            period="2026-09", frequency=IndicatorFrequency.MONTHLY, unit="%",
            source="fake", release_date=release, release_date_estimated=True)

    asyncio.run(manager._save_indicators_to_db([ind(0.9, datetime(2026, 10, 15))]))
    asyncio.run(manager._save_indicators_to_db([ind(1.1, datetime(2026, 10, 15))]))  # 修订
    rows = asyncio.run(manager._query_indicators_from_db(
        EconomicIndicatorType.CPI, "CN", datetime(2026, 1, 1), datetime(2027, 1, 1)))
    assert [(r.revision, r.value) for r in rows] == [(0, 0.9), (1, 1.1)]
    assert rows[1].release_date > datetime(2026, 12, 1)  # 修订自观测日起可见


def test_macro_period_parse_and_unsupported():
    from core.services.macro_akshare_source import _parse_period, fetch_macro_records
    assert _parse_period("2026年11月份", "monthly")[0] == "2026-11"
    assert _parse_period("2026年第1-3季度", "quarterly")[0] == "2026-Q3"
    with pytest.raises(ValueError):
        fetch_macro_records("unemployment", "CN")  # 未接入明说，不编数据
    with pytest.raises(ValueError):
        fetch_macro_records("cpi", "US")


# ---------- 优先4：告警规则 UI 接线 ----------

@pytest.fixture(scope="module")
def qapp():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_alert_rule_dialog_to_engine(qapp, tmp_path):
    from core.services.alert_rule_engine import AlertRuleEngine
    import core.services.alert_rule_engine as eng_mod
    engine = AlertRuleEngine()
    old = eng_mod._alert_rule_engine
    eng_mod._alert_rule_engine = engine
    try:
        from gui.dialogs.alert_rule_dialog import AlertRuleDialog, AlertRuleListWidget
        dlg = AlertRuleDialog()
        dlg.rule_name.setText("CPU过高告警")
        dlg.metric_type.setCurrentText("CPU使用率")
        dlg.threshold_value.setValue(90)
        dlg.email_notify.setChecked(False)
        data = dlg.get_rule_data()

        widget = AlertRuleListWidget(db_path=str(tmp_path / "alert.sqlite"))
        widget.on_rule_saved(data)
        assert widget.rules_tree.topLevelItemCount() == 1
        assert widget.rules[0]["name"] == "CPU过高告警"  # 落库回读
        rules = engine.list_rules()
        assert len(rules) == 1 and rules[0].conditions[0].threshold_value == 90.0
        triggered = asyncio.run(engine.evaluate_rules({"CPU使用率": 95.0}))
        assert triggered == [rules[0].rule_id]
    finally:
        eng_mod._alert_rule_engine = old


def test_alert_email_action_not_fake_success():
    from core.services.alert_rule_engine import RuleAction, RuleActionType
    action = RuleAction(action_type=RuleActionType.EMAIL, target="a@example.com")
    assert asyncio.run(action.execute({"rule_name": "x"})) is False
    bad_webhook = RuleAction(action_type=RuleActionType.WEBHOOK, target="ftp://x")
    assert asyncio.run(bad_webhook.execute({"rule_name": "x"})) is False


def test_menu_has_revival_entries(qapp):
    from gui.menu_bar import MainMenuBar
    mb = MainMenuBar()
    for attr in ("alert_rule_action", "cache_monitor_action",
                 "intelligent_config_action", "interval_stat_settings_action"):
        action = getattr(mb, attr)
        assert action.isEnabled(), attr


# ---------- 附带：level2/baostock 标注 ----------

def test_level2_labeled_not_connected():
    from plugins.data_sources.stock.level2_realtime_plugin import Level2RealtimePlugin
    plugin = Level2RealtimePlugin()
    assert plugin.connect() is False
    assert "未接入" in plugin.get_description()
    assert plugin.health_check().is_healthy is False


def test_baostock_health_honest_when_not_connected():
    from plugins.data_sources.stock.baostock_plugin import BaostockPlugin
    health = BaostockPlugin().health_check()
    assert health.is_healthy is False  # 未连接不报假健康
