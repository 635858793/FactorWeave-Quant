"""iter210 B路:未评估冒充/身份串号/坏值放行回归。"""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import asyncio
import threading
import types
from datetime import datetime, timedelta

import pytest


@pytest.fixture(scope="module")
def qapp():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


# 1 敞口
def _panel(positions=None, err=None, account="A1", mem=True):
    import sys
    sys.modules.pop("gui.widgets.trading_panel", None)  # conftest mock,真导入
    from gui.widgets.trading_panel import TradingPanel

    class Mon:
        def calculate_exposure(self, pos):
            from core.trading_engine import PositionType
            long_v = sum(p.quantity * p.current_price for p in pos
                         if p.position_type == PositionType.LONG)
            short_v = sum(p.quantity * p.current_price for p in pos
                          if p.position_type == PositionType.SHORT)
            return {"long": long_v, "short": short_v, "net": long_v - short_v,
                    "assessed": True}

    class AM:
        def get_account_positions(self, _a):
            if err:
                raise RuntimeError(err)
            return positions

    o = types.SimpleNamespace(
        _resolve_position_risk_monitor=lambda: Mon(),
        ctp_account_combo=types.SimpleNamespace(currentData=lambda: account),
        _service_container=types.SimpleNamespace(
            try_resolve=lambda cls: AM(), resolve=lambda cls: AM()),
        _portfolio=types.SimpleNamespace(positions={
            "x": types.SimpleNamespace(quantity=10, current_price=2)}) if mem else None,
        _exposure_query_error="stale")
    return TradingPanel, o


def _pos(side):
    return types.SimpleNamespace(
        side=types.SimpleNamespace(value=side), quantity=3, current_price=10)


def test_exposure_side_normalize_unknown_and_empty(qapp):
    TP, o = _panel([_pos(" LONG "), _pos("Short")])
    r = TP._compute_exposure(o)
    assert r["assessed"] is True and r["long"] == 30 and r["short"] == 30
    assert o._exposure_query_error is None
    TP, o = _panel([_pos("long"), _pos("weird")])
    r = TP._compute_exposure(o)
    assert r["assessed"] is False and r["degraded"] is True and r["net"] is None
    TP, o = _panel([])  # 已选账户空列表=真空仓,不回退内存20
    r = TP._compute_exposure(o)
    assert r == {"long": 0.0, "short": 0.0, "net": 0.0, "assessed": True}


def test_exposure_query_failure_no_memory_fallback(qapp):
    TP, o = _panel(err="boom")
    r = TP._compute_exposure(o)
    assert r["assessed"] is False and r["degraded"] is True and r["net"] is None
    assert o._exposure_query_error == "boom"  # 错误不被回退清掉
    TP, o = _panel(account=None)  # 未选账户内存持仓合法
    assert TP._compute_exposure(o)["long"] == 20


# 2/3 质量
def test_quality_model_previous_trend_time_duration_counts():
    from core.data.unified_quality_models import UnifiedDataQualityMetrics as M
    with pytest.raises(ValueError):
        M(data_source="s", table_name="t", previous_score=5)  # overall None也校验
    with pytest.raises(ValueError):
        M(data_source="s", table_name="t", previous_score=float("nan"))
    m = M(data_source="s", table_name="t", previous_score=0.5)
    assert m.overall_score is None and m.score_trend is None
    with pytest.raises(ValueError):
        M(data_source="s", table_name="t",
          check_timestamp=datetime.now() + timedelta(days=1))
    with pytest.raises(ValueError):
        M(data_source="s", table_name="t", check_duration=-1)
    with pytest.raises(ValueError):
        M(data_source="s", table_name="t", total_records=1, duplicate_records=2)
    with pytest.raises(ValueError):
        M(data_source="s", table_name="t", total_records=2, total_fields=3,
          null_records=7)
    # 合法:null单元格数<=total*fields不误杀
    M(data_source="s", table_name="t", total_records=2, total_fields=3,
      null_records=6, check_duration=0)


def test_quality_monitor_coverage_none_and_summary_excludes_unassessed():
    import pandas as pd
    from core.data.unified_quality_models import (
        UnifiedDataQualityMetrics as M, QualityDimension as QD,
        QualityDimensionScore as QDS, QualityCheckStatus as QCS)
    from core.services.unified_data_quality_monitor import UnifiedDataQualityMonitor
    mon = object.__new__(UnifiedDataQualityMonitor)
    mon._cache_lock = threading.Lock()
    good = M(data_source="s", table_name="t", dimension_scores={
        QD.COMPLETENESS: QDS(dimension=QD.COMPLETENESS, score=0.8, weight=1,
                             status=QCS.COMPLETED)})
    mon._quality_cache = {"a": good, "b": M(data_source="s", table_name="t")}
    summ = mon.get_quality_summary()
    assert summ["assessed"] is True and summ["overall_score"] == 0.8
    assert summ["report_count"] == 1 and summ["unassessed_count"] == 1
    good.check_timestamp = datetime.now() - timedelta(days=2)
    assert mon.get_quality_summary()["assessed"] is False  # stale不冒充当前
    mon._quality_cache = {"b": M(data_source="s", table_name="t")}
    summ = mon.get_quality_summary()
    assert summ["assessed"] is False and summ["overall_score"] is None
    # 真跑check:空数据覆盖不足overall=None不报0
    mon2 = UnifiedDataQualityMonitor(enable_persistence=False,
                                     enable_real_time_monitoring=False)
    rep = mon2.check_data_quality(pd.DataFrame(), "s", "t")
    assert rep.overall_score is None and rep.degraded is True
    assert mon2.get_statistics()["unassessed_checks"] >= 1
    assert mon2.get_statistics()["average_score"] is None


# 4 策略身份
def test_strategy_update_identity_mismatch():
    from core.services.strategy_service import (
        StrategyService, StrategyTemplate, StrategyGroup)
    svc = object.__new__(StrategyService)
    svc._strategy_templates = {}
    svc._strategy_groups = {}
    svc._template_store_path = None
    tpl = StrategyTemplate(template_id="t1", name="n", description="d",
                           plugin_type="x", default_parameters={})
    assert svc.create_template(tpl)
    bad = StrategyTemplate(template_id="t2", name="n2", description="d",
                           plugin_type="x", default_parameters={})
    assert svc.update_template("t1", bad) is False
    assert svc.get_template("t1").name == "n"
    good = StrategyTemplate(template_id="t1", name="n2", description="d",
                            plugin_type="x", default_parameters={})
    assert svc.update_template("t1", good) is True
    assert svc.create_group(StrategyGroup(group_id="g1", name="g"))
    assert svc.update_group("g1", StrategyGroup(group_id="g2", name="x")) is False
    assert svc.update_group("g1", StrategyGroup(group_id="g1", name="x")) is True


# 5 路由
def _routing():
    from core.services.routing_rule_manager import (
        RoutingRuleManager, RoutingRuleConfig, RuleCondition,
        RuleConditionType, RuleOperator)

    class Cfg:
        def get(self, k, d=None):
            return {}

        def set(self, k, v):
            return True

    return RoutingRuleManager(Cfg()), RoutingRuleConfig, RuleCondition, \
        RuleConditionType, RuleOperator


def test_routing_validate_first_and_stats_none():
    rm, RC, Cond, CT, OP = _routing()
    bad = RC(rule_id="r1", name="n", description="d", preferred_sources=[],
             fallback_sources=[],
             conditions=[Cond(CT.SYMBOL, OP.EQUALS, "x")])
    assert rm.create_rule(bad) is False and "r1" not in rm.rules
    good = RC(rule_id="r2", name="n", description="d", preferred_sources=["a"],
              conditions=[Cond(CT.SYMBOL, OP.EQUALS, "x")])
    assert rm.create_rule(good) is True
    assert rm.update_rule("r2", {"min_quality_score": 5}) is False
    assert rm.rules["r2"].min_quality_score == 0.8  # 原规则不动
    assert rm.update_rule("r2", {"min_quality_score": 0.9}) is True
    stats = rm.get_rule_statistics()
    assert stats["rule_usage"]["r2"]["success_rate"] is None  # 无样本未评估


def test_routing_compare_type_crosscheck():
    _, _, Cond, CT, OP = _routing()
    assert Cond(CT.CUSTOM, OP.EQUALS, 1, field_name="x").evaluate({"x": True}) is False
    assert Cond(CT.CUSTOM, OP.EQUALS, True, field_name="x").evaluate({"x": True}) is True
    assert Cond(CT.CUSTOM, OP.GREATER_THAN, 0, field_name="x").evaluate({"x": True}) is False
    assert Cond(CT.QUALITY_SCORE, OP.GREATER_EQUAL, 0.9).evaluate(
        {"quality_score": 0.95}) is True
    assert Cond(CT.SYMBOL, OP.CONTAINS, "").evaluate({"symbol": "abc"}) is False
    assert Cond(CT.SYMBOL, OP.CONTAINS, 1).evaluate({"symbol": "a1b"}) is False
    assert Cond(CT.SYMBOL, OP.CONTAINS, "b").evaluate({"symbol": "abc"}) is True
    assert Cond(CT.CUSTOM, OP.IN_LIST, [1, 2], field_name="x").evaluate({"x": True}) is False


# 6 资产
def test_asset_fetch_async_reload_cache_and_empty_filter():
    import pandas as pd
    from core.plugin_types import AssetType
    from core.services.asset_fallback_loader import AssetFallbackLoader
    al = AssetFallbackLoader(crypto_api_config={"enabled": True})
    al._fetch_crypto_from_api = lambda: pd.DataFrame(
        [{"code": "BTC", "name": "B", "market": "Global"}])
    assert al.reload_from_api(AssetType.CRYPTO) is True
    df = al.get_asset_list(AssetType.CRYPTO)  # 真写缓存可读
    assert list(df["code"]) == ["BTC"]
    assert al.reload_from_api(AssetType.STOCK_A) is False
    assert al.last_reload_error
    al2 = AssetFallbackLoader()
    seen = {}
    al2.get_asset_list = lambda at, market=None, **f: seen.update(f) or "ok"
    assert asyncio.run(al2.fetch_async(AssetType.CRYPTO, "US", status="active")) == "ok"
    assert seen == {"status": "active"}

    class SS:
        _initialized = True

        def get_stock_list(self):
            return pd.DataFrame([{"code": "1", "name": "a", "market": "SH",
                                  "status": "active"}])

    al3 = AssetFallbackLoader(stock_service=SS())
    df = al3.get_asset_list(AssetType.STOCK_A, market="SZ")
    assert df.empty and df.attrs.get("degraded") and df.attrs.get("error")
    df = al3.get_asset_list(AssetType.STOCK_A, status="delisted")
    assert df.empty and df.attrs.get("degraded") and "filter" in df.attrs.get("error", "")


# 7 插件 initialize
def test_yahoo_initialize_strict_no_half_apply(qapp):
    from plugins.data_sources.stock_international.yahoo_finance_plugin import (
        YahooFinanceDataSourcePlugin)
    y = YahooFinanceDataSourcePlugin()
    assert y.initialize({"bogus": 1}) is False and y.initialized is False
    assert y.initialize({"api_timeout": -5}) is False
    assert y._config["api_timeout"] == 30  # 不半应用
    assert y.initialize({"enabled": "false", "api_timeout": 10}) is False
    assert y.initialize({}) is False  # 不复活
    assert y.initialize({"enabled": True, "api_timeout": 10, "retry_count": 2}) is True
    assert y._config["api_timeout"] == 10
    y.shutdown()


def test_miniqmt_initialize_strict_no_half_apply(monkeypatch):
    import plugins.data_sources.stock.miniqmt_plugin as mm
    monkeypatch.setattr(mm, "_ensure_xtdata_loaded", lambda: True)
    q = mm.MiniQMTPlugin()
    assert q.initialize({"bogus": 1}) is False
    assert q.initialize({"port": 99999, "cache_ttl": 30}) is False
    assert q.config.port == 58610 and q.config.cache_ttl == 60
    assert q.initialize({"enabled": False, "port": 1234}) is False
    assert q.config.port == 58610
    assert q.initialize({}) is False
    assert q.initialize({"enabled": True, "port": 1234, "cache_ttl": 30}) is True
    assert q.config.port == 1234 and q.config.cache_ttl == 30


# 8 图表
def test_performance_chart_points_signature_series_cap(qapp):
    from gui.widgets.performance.components.performance_chart import (
        ModernPerformanceChart)
    c = ModernPerformanceChart()
    for v in [1.0, float("nan"), True, "x", float("inf"), None]:
        c.add_data_point("a", v)
    assert c.data_history["a"] == [1.0]
    c.max_series = 3
    for name in ["b", "c", "d"]:
        c.add_data_point(name, 2.0)
    assert list(c.data_history) == ["b", "c", "d"]  # 淘汰最旧a
    # 签名含系列名:同数换名触发重建判定
    import gui.widgets.performance.components.performance_chart as pc
    pc.MATPLOTLIB_AVAILABLE = True
    c._line_artists = [object()]
    c._line_sig = ("b", "c", "d")
    rebuilt = []
    c._rebuild_line_artists = lambda snap, colors, sig: rebuilt.append(sig)
    c._update_line_artists = lambda snap, colors: rebuilt.append("incremental")
    c.data_history.pop("b")
    c.add_data_point("e", 3.0)
    c._update_chart_line_blit(["#fff"])
    assert rebuilt and rebuilt[0] == ("c", "d", "e")


# 9 force_refresh
@pytest.mark.parametrize("modpath,clsname,method,cache_attr,time_attr,ttl_attr", [
    ("plugins.data_sources.crypto.okx_plugin", "OKXPlugin",
     "get_instruments_info", "_instruments_info", "_instruments_info_time",
     "_instruments_info_ttl"),
    ("plugins.data_sources.crypto.binance_plugin", "BinancePlugin",
     "get_exchange_info", "_exchange_info", "_exchange_info_time",
     "_exchange_info_ttl"),
    ("plugins.data_sources.crypto.coinbase_plugin", "CoinbasePlugin",
     "get_products_info", "_products_info", "_products_info_time",
     "_products_info_ttl"),
    ("plugins.data_sources.crypto.huobi_plugin", "HuobiPlugin",
     "get_symbols_info", "_symbols_info", "_symbols_info_time",
     "_symbols_info_ttl"),
    ("plugins.data_sources.futures.wenhua_plugin", "WenhuaPlugin",
     "get_instruments_info", "_instruments_info", "_instruments_info_time",
     "_instruments_info_ttl"),
])
def test_force_refresh_false_string_uses_cache(modpath, clsname, method,
                                               cache_attr, time_attr, ttl_attr):
    import importlib
    import time as _time
    cls = getattr(importlib.import_module(modpath), clsname, None)
    if cls is None:  # 类名以模块实际为准,找不到则跳过该参数化
        pytest.skip(f"{clsname} not found")
    obj = object.__new__(cls)
    calls = []
    obj._request = lambda *a, **k: calls.append(1) or {}
    obj.config = {"api_endpoints": {}}
    cached = {"SPOT": {"cached": 1}} if "okx" in modpath else \
        ([{"cached": 1}] if "coinbase" in modpath else
         {"data": [{"cached": 1}]} if "wenhua" in modpath else {"cached": 1})
    from loguru import logger as _lg
    obj.logger = _lg
    setattr(obj, cache_attr, cached)
    setattr(obj, time_attr, {"SPOT": _time.time()} if "okx" in modpath else _time.time())
    setattr(obj, ttl_attr, 3600)
    out = getattr(obj, method)(force_refresh="false")
    assert calls == [] and out  # 字符串false不强制刷新,走缓存
    out = getattr(obj, method)(force_refresh="garbage")
    assert calls == []


# 10 公告
def test_announcement_failure_placeholder_and_stats():
    from core.services.announcement_parser import AnnouncementParser
    ap = AnnouncementParser()
    res = ap.batch_parse_announcements(
        [{"title": "业绩预告", "content": "净利润增长"}, 123])
    assert res[1].parse_error and res[1].importance_level is None
    stats = ap.get_parsing_statistics(res)
    assert stats["failed_count"] == 1 and stats["assessed_count"] == 1
    assert stats["high_importance_count"] <= 1
    assert None not in stats["importance_distribution"]
    empty = ap.get_parsing_statistics([])
    assert empty["total"] == 0 and empty["assessed"] is False
    assert empty["average_confidence"] is None
    with pytest.raises(ValueError):
        ap.batch_parse_announcements([{"title": "a", "content": "b"}] * 10001)


# 11 定时
def test_scheduled_start_dead_timer_and_list_fault(qapp):
    from core.services.scheduled_task_executor import ScheduledTaskExecutor

    class CM:
        def get_import_tasks(self):
            raise RuntimeError("db down")

    ex = ScheduledTaskExecutor(config_manager=CM())
    ex.running = True
    ex.check_timer = None
    assert ex.start() is True and ex.check_timer.isActive()  # 死timer真重启
    ex.stop()
    with pytest.raises(RuntimeError):
        ex.get_scheduled_tasks()


# 12 智能配置
def test_intelligent_config_missing_and_refresh_failure(qapp):
    from PyQt5.QtWidgets import QComboBox, QTextEdit, QTreeWidget
    from gui.widgets.intelligent_config_widget import IntelligentConfigWidget
    w = IntelligentConfigWidget.__new__(IntelligentConfigWidget)
    w.statistics_text = QTextEdit()
    w.task_combo = QComboBox()
    w.templates_tree = QTreeWidget()
    w.current_task_id = "old"
    w.config_manager = types.SimpleNamespace(
        get_intelligent_statistics=lambda: {
            "intelligent_features": {"config_templates": 0,
                                     "active_recommendations": None},
            "tasks": {}, "data_sources": {}, "history_30_days": {}})
    assert w.refresh_statistics() is True
    text = w.statistics_text.toPlainText()
    assert "配置模板数量: 0" in text  # 真0不误杀
    assert "--(未评估)" in text  # 缺失/None不报0
    def _boom():
        raise RuntimeError("down")
    w.config_manager = types.SimpleNamespace(get_intelligent_statistics=_boom)
    assert w.refresh_statistics() is False
    assert "刷新失败" in w.statistics_text.toPlainText()
    assert "配置模板数量: 0" not in w.statistics_text.toPlainText()  # 不留旧值


# 13 cron / 异常
def test_cron_caps_and_anomaly_limit():
    from core.services import cron_match
    assert cron_match.is_valid("0 9 * * 1-5") is True
    assert cron_match.is_valid(",".join(str(i) for i in range(60)) + " * * * *") is True
    assert cron_match.is_valid(",".join(["1"] * 65) + " * * * *") is False
    assert cron_match.is_valid("1," * 600 + "1 * * * *") is False
    from core.ai.data_anomaly_detector import DataAnomalyDetector
    d = object.__new__(DataAnomalyDetector)
    d.anomaly_records = {}
    assert d.get_recent_anomalies(hours=-1) == []
    assert d.last_recent_query_status == "invalid_argument"
    assert d.get_recent_anomalies(limit=-5) == []
    assert d.last_recent_query_status == "invalid_argument"
    assert d.get_recent_anomalies(limit=10 ** 9) == []  # 封顶1000不崩
    assert d.last_recent_query_status == "ok"
