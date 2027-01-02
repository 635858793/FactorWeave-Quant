"""iter215 B路11项回归:deep_analysis样本门、TaskResult degraded/非终态、
register_hook原子、热加载重复/回执、favorites、Kline空表/QueryParams、
crypto recent trades时间/切片、模板分组bounded/strict/重复/上限、
strict_bool/delay、公告别名/重复、任务中心status/progress。

GUI 用 QT_QPA_PLATFORM=offscreen 构造/调用,未真跑界面交互。
"""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import json
import logging
import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest


@pytest.fixture(scope="module")
def qapp():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


# ---- 1 deep_analysis ----
def test_1_deep_analysis_gates():
    from core.services.deep_analysis_service import (
        DeepAnalysisService, PerformanceMetric)
    for bad in (0, -1, True, "10", 1_000_001, float("nan")):
        with pytest.raises(ValueError):
            DeepAnalysisService(max_history_size=bad)
    s = DeepAnalysisService(max_history_size=100)
    assert s.record_metric("cpu", 50.0) is True
    for bad in (float("nan"), float("inf"), -1, True, "50", None):
        assert s.record_metric("cpu", bad) is False
    assert s.dropped_metric_count == 6
    assert s.record_operation_timing("op", 0.5) is True
    for bad in (float("nan"), -0.1, True, "1"):
        assert s.record_operation_timing("op", bad) is False
    assert s.dropped_timing_count == 4
    for bad_hours in (0, -1, True, "24", float("inf"), 99999):
        with pytest.raises(ValueError):
            s.predict_trends(hours=bad_hours)
        with pytest.raises(ValueError):
            s.detect_anomalies(hours=bad_hours)
    # 存量非有限样本不进统计并披露 dropped
    for v in (10.0, 20.0, 30.0, 40.0, 50.0):
        s.record_metric("mem", v)
    s.metrics_history.append(PerformanceMetric(
        timestamp=datetime.now(), metric_name="mem", value=float("nan")))
    s.metrics_history.append(PerformanceMetric(
        timestamp=datetime.now(), metric_name="mem", value=float("inf")))
    trend = s.predict_trends(hours=24)["mem"]
    assert trend["current"] == pytest.approx(30.0)
    assert trend["dropped_nonfinite"] == 2 and trend["degraded"] is True
    sysm = s.get_system_metrics()
    assert sysm["metrics"]["mem"]["avg"] == pytest.approx(30.0)
    assert sysm["dropped_nonfinite"] >= 2 and sysm["degraded"] is True
    # 合法不误杀
    assert s.predict_trends(hours=1) is not None
    assert s.detect_anomalies(hours=24) == []


# ---- 2 TaskResult ----
def test_2_task_result_degraded_and_nonterminal():
    from distributed_node.api.models import TaskResult, TaskStatus
    now = datetime.now()
    # degraded success=True 带 error/failed_count 矛盾
    for result in (
            {"degraded": True, "success": True, "error": "boom"},
            {"degraded": True, "success": True, "failed_count": 2},
            {"degraded": True, "ok": "true", "errors": ["x"]},
            {"status": "degraded", "success": True, "failed_count": 1},
            {"degraded": True, "success": "maybe"},
            {"degraded": True, "detail": {"success": True, "error": "x"}},
    ):
        with pytest.raises(Exception):
            TaskResult(task_id="t", status=TaskStatus.DEGRADED,
                       result=result, completed_at=now)
    # 合法 degraded:success=False+error、或无success带failed_count
    ok = TaskResult(task_id="t", status=TaskStatus.DEGRADED,
                    result={"degraded": True, "success": False,
                            "error": "partial", "failed_count": 1},
                    completed_at=now)
    assert ok.status == TaskStatus.DEGRADED
    ok2 = TaskResult(task_id="t", status=TaskStatus.DEGRADED,
                     result={"degraded": True, "failed_count": 1},
                     completed_at=now)
    assert ok2.result["failed_count"] == 1
    # pending/running 禁带终态内层结果(含嵌套)
    for status in (TaskStatus.PENDING, TaskStatus.RUNNING):
        for result in ({"success": True}, {"status": "completed"},
                       {"status": "failed"}, {"error": "boom"},
                       {"failed_count": 1},
                       {"detail": {"status": "completed"}}):
            with pytest.raises(Exception):
                TaskResult(task_id="t", status=status, result=result,
                           started_at=now if status == TaskStatus.RUNNING else None)
    # 合法非终态进度不误杀
    TaskResult(task_id="t", status=TaskStatus.RUNNING,
               result={"progress": 50}, started_at=now)
    TaskResult(task_id="t", status=TaskStatus.PENDING)


# ---- 3 register_hook ----
def _ext_service():
    from core.services.extension_service import ExtensionService, ExtensionMetrics
    from collections import defaultdict
    s = ExtensionService.__new__(ExtensionService)
    s._hooks = defaultdict(list)
    s._extensions = defaultdict(list)
    s._extension_metrics = ExtensionMetrics()
    s._lock = threading.RLock()
    s._disposed = False
    return s


def test_3_register_hook_atomic():
    from core.services.extension_service import HookType, ExtensionPoint
    s = _ext_service()
    cb = lambda *a, **k: True
    assert s.register_hook("h1", HookType.BEFORE,
                           ExtensionPoint.DATA_LOAD, cb, priority=5) is True
    # 非法注册不留痕:旧钩子/指标不变
    for kw in (dict(name="", hook_type=HookType.BEFORE,
                    extension_point=ExtensionPoint.DATA_LOAD, callback=cb),
               dict(name="h1", hook_type="before",
                    extension_point=ExtensionPoint.DATA_LOAD, callback=cb),
               dict(name="h1", hook_type=HookType.BEFORE,
                    extension_point="data.load", callback=cb),
               dict(name="h1", hook_type=HookType.BEFORE,
                    extension_point=ExtensionPoint.DATA_LOAD, callback=None),
               dict(name="h1", hook_type=HookType.BEFORE,
                    extension_point=ExtensionPoint.DATA_LOAD, callback=cb,
                    priority=True),
               dict(name="h1", hook_type=HookType.BEFORE,
                    extension_point=ExtensionPoint.DATA_LOAD, callback=cb,
                    priority=1.5),
               dict(name="h1", hook_type=HookType.BEFORE,
                    extension_point=ExtensionPoint.DATA_LOAD, callback=cb,
                    priority="9")):
        assert s.register_hook(**kw) is False
    hooks = s._hooks[ExtensionPoint.DATA_LOAD]
    assert len(hooks) == 1 and hooks[0].priority == 5
    assert s._extension_metrics.total_hooks == 1
    # 同名跨 point 冲突报错
    assert s.register_hook("h1", HookType.AFTER,
                           ExtensionPoint.DATA_EXPORT, cb) is False
    assert not s._hooks[ExtensionPoint.DATA_EXPORT]
    # 同 point 同名合法替换
    assert s.register_hook("h1", HookType.AFTER,
                           ExtensionPoint.DATA_LOAD, cb, priority=7) is True
    assert s._hooks[ExtensionPoint.DATA_LOAD][0].priority == 7
    assert s._extension_metrics.total_hooks == 1


# ---- 4 alert hot loader ----
def _hot_loader(rules):
    from core.services.alert_rule_hot_loader import AlertRuleHotLoader
    loader = AlertRuleHotLoader.__new__(AlertRuleHotLoader)
    loader._rules_cache = {}
    loader._rules_hash = {}
    loader._update_callbacks = []
    loader._running = False
    loader._disposed = False
    loader.db = SimpleNamespace(load_alert_rules=lambda: rules)
    return loader


def test_4_hot_loader_dup_and_receipt():
    r1 = SimpleNamespace(id=1, name="a")
    r2 = SimpleNamespace(id=2, name="b")
    # 重复 id 整批拒绝:不回调不提交
    loader = _hot_loader([r1, SimpleNamespace(id=1, name="dup")])
    called = []
    loader._update_callbacks = [lambda rules: called.append(rules) or True]
    assert loader.force_reload() is False
    assert called == [] and loader._rules_cache == {}
    with pytest.raises(ValueError):
        loader._update_rules_cache([r1, SimpleNamespace(id="1", name="x")])
    # 回调 deepcopy:回调改规则不污染缓存
    loader = _hot_loader([r1, r2])
    def mutating(rules):
        rules[0].name = "mutated"
        return True
    loader._update_callbacks = [mutating]
    assert loader.force_reload() is True
    assert loader._rules_cache[1].name == "a"
    # 回执非 strict 成功不提交缓存
    for receipt in (None, False, "false", 0,
                    {"success": False}, {"success": True, "failed": ["x"]}):
        loader = _hot_loader([r1])
        loader._update_callbacks = [lambda rules, r=receipt: r]
        assert loader.force_reload() is False, receipt
        assert loader._rules_cache == {}
    # 合法 dict 回执(success True 无失败)提交
    loader = _hot_loader([r1])
    loader._update_callbacks = [lambda rules: {
        "success": True, "partial": False, "degraded": False, "failed": []}]
    assert loader.force_reload() is True
    assert set(loader._rules_cache) == {1}


# ---- 5 favorites ----
def _stock_service(tmp_path, monkeypatch):
    from core.services.stock_service import StockService
    s = StockService.__new__(StockService)
    s._favorites = set()
    s._stock_manager = None
    s.last_error = None
    f = tmp_path / "favorites.json"
    monkeypatch.setenv("FACTOR_FAVORITES_FILE", str(f))
    return s, f


def test_5_favorites_strict(tmp_path, monkeypatch):
    s, f = _stock_service(tmp_path, monkeypatch)
    f.write_text(json.dumps({"favorites": ["600000.SH", "000001.SZ"]}),
                 encoding="utf-8")
    s._load_favorites()
    assert s._favorites == {"600000.SH", "000001.SZ"}
    assert s._favorites_load_failed is False
    for payload in (
            '{"favorites": ["600000.SH"], "favorites": ["000001.SZ"]}',
            json.dumps({"favorites": "600000.SH"}),
            json.dumps({"favorites": [600000]}),
            json.dumps({"favorites": [True]}),
            json.dumps({"favorites": ["600000.SH", "600000.SH"]}),
            json.dumps({"favorites": ["600000", "600000.SH"]}),
            json.dumps({"favorites": ["SH600000.SH"]}),
            json.dumps({"other": []}),
            json.dumps({"favorites": [" 600000.SH"]}),
    ):
        f.write_text(payload, encoding="utf-8")
        s._load_favorites()
        assert s._favorites_load_failed is True, payload
        assert s._save_favorites() is False  # 禁覆盖毒化原文件
        assert f.read_text(encoding="utf-8") == payload
    # bounded read
    f.write_bytes(b'{"favorites": ["' + b"6" * (1024 * 1024) + b'"]}')
    s._load_favorites()
    assert s._favorites_load_failed is True
    # 不同标的不误杀
    f.write_text(json.dumps({"favorites": ["600000.SH", "601318.SH"]}),
                 encoding="utf-8")
    s._load_favorites()
    assert s._favorites == {"600000.SH", "601318.SH"}
    assert s._favorites_load_failed is False


# ---- 6 KlineData / QueryParams ----
def test_6_kline_empty_and_query_params():
    from core.data.models import KlineData, QueryParams
    cols = ["open", "high", "low", "close", "volume"]
    empty = pd.DataFrame(columns=cols)
    kd = KlineData(stock_code="600000.SH", period="D", data=empty)
    assert kd.count == 0 and kd.data.attrs.get("degraded") is True
    # 空表缺 required columns 拒绝
    with pytest.raises(ValueError):
        KlineData(stock_code="600000.SH", period="D",
                  data=pd.DataFrame(columns=["open"]))
    # 空表 attrs 身份冲突拒绝
    bad = pd.DataFrame(columns=cols)
    bad.attrs["symbol"] = "000001.SZ"
    with pytest.raises(ValueError):
        KlineData(stock_code="600000.SH", period="D", data=bad)
    good = pd.DataFrame(columns=cols)
    good.attrs["symbol"] = "600000.SH"
    KlineData(stock_code="600000.SH", period="D", data=good)
    # QueryParams 身份/未来日期/不mutate
    assert QueryParams(stock_code="600000.SH", period="1min").validate() is True
    assert QueryParams(stock_code="SH600000.SZ").validate() is False
    assert QueryParams(stock_code="600000.XX").validate() is False
    assert QueryParams(stock_code="true").validate() is False
    future = datetime.now() + timedelta(days=30)
    assert QueryParams(stock_code="600000", end_date=future).validate() is False
    assert QueryParams(stock_code="600000", start_date=future).validate() is False
    qp = QueryParams(stock_code="600000", period="1min", count=10)
    before = (qp.stock_code, qp.period, qp.start_date, qp.end_date, qp.count)
    assert qp.validate() is True
    after = (qp.stock_code, qp.period, qp.start_date, qp.end_date, qp.count)
    assert before == after and qp.period == "1m"


# ---- 7 crypto recent trades ----
def _coinbase(rows):
    from plugins.data_sources.crypto.coinbase_plugin import CoinbasePlugin
    p = CoinbasePlugin.__new__(CoinbasePlugin)
    p.config = {"api_endpoints": {"trades": "/products/{product_id}/trades"}}
    p.logger = logging.getLogger("test-cb")
    p.last_error = None
    p._request = lambda *a, **k: rows
    return p


def _binance(rows):
    from plugins.data_sources.crypto.binance_plugin import BinancePlugin
    p = BinancePlugin.__new__(BinancePlugin)
    p.config = {"api_endpoints": {"trades": "/api/v3/trades"}}
    p.logger = logging.getLogger("test-bn")
    p.last_error = None
    p._request = lambda *a, **k: rows
    return p


def _iso(ts):
    return datetime.fromtimestamp(ts).astimezone().isoformat()


def test_7_recent_trades_time_and_slice():
    now = time.time()
    fresh = [{"product_id": "BTC-USD", "time": _iso(now - 5),
              "price": "100", "size": "1"}]
    df = _coinbase(fresh).get_recent_trades("BTC-USD", limit=10)
    assert len(df) == 1 and not df.attrs.get("degraded")
    stale = [{"product_id": "BTC-USD", "time": _iso(now - 3600),
              "price": "100", "size": "1"}]
    df = _coinbase(stale).get_recent_trades("BTC-USD", limit=10)
    assert df.attrs.get("degraded") is True and df.attrs.get("stale") is True
    future = [{"product_id": "BTC-USD", "time": _iso(now + 3600),
               "price": "100", "size": "1"}]
    df = _coinbase(future).get_recent_trades("BTC-USD", limit=10)
    assert df.attrs.get("degraded") is True
    assert df.attrs.get("timestamp_status") == "future"
    notime = [{"product_id": "BTC-USD", "price": "100", "size": "1"}]
    df = _coinbase(notime).get_recent_trades("BTC-USD", limit=10)
    assert df.attrs.get("degraded") is True
    assert df.attrs.get("stale_unknown") is True

    def bn_rows(ts_ms, n=1):
        return [{"time": ts_ms, "price": "100", "qty": "1"} for _ in range(n)]
    df = _binance(bn_rows(int((now - 5) * 1000))).get_recent_trades("BTCUSDT", limit=10)
    assert len(df) == 1 and not df.attrs.get("degraded")
    df = _binance(bn_rows(int((now - 3600) * 1000))).get_recent_trades("BTCUSDT", limit=10)
    assert df.attrs.get("degraded") is True and df.attrs.get("stale") is True
    df = _binance(bn_rows(int((now + 3600) * 1000))).get_recent_trades("BTCUSDT", limit=10)
    assert df.attrs.get("timestamp_status") == "future"
    assert df.attrs.get("degraded") is True
    # 超 limit 切片标 partial
    df = _binance(bn_rows(int((now - 5) * 1000), n=5)).get_recent_trades(
        "BTCUSDT", limit=2)
    assert len(df) == 2 and df.attrs.get("partial") is True
    assert df.attrs.get("truncated") is True
    # limit>1000 请求被钳标 partial
    df = _binance(bn_rows(int((now - 5) * 1000))).get_recent_trades(
        "BTCUSDT", limit=2000)
    assert df.attrs.get("partial") is True


# ---- 8 模板/分组 ----
def test_8_plugin_service_bounded_dup(tmp_path):
    from core.services.plugin_service import PluginService, PluginMetadata
    from core.plugin_types import PluginType, PluginPriority
    from core.enums import PluginLifecycle
    s = PluginService.__new__(PluginService)
    s._plugins = {}
    s._plugins_by_type = {}
    s._plugins_by_state = {}
    s._plugins_by_priority = {}
    from collections import defaultdict
    s._plugins_by_type = defaultdict(list)
    s._plugins_by_state = defaultdict(list)
    s._plugins_by_priority = defaultdict(list)
    s._plugin_lock = threading.RLock()
    s._config = {}
    s._search_paths = [tmp_path]
    s._record_event = lambda *a, **k: None
    # 重复键配置拒绝计bad
    (tmp_path / "plugin_config.json").write_text(
        '{"global": {"a": 1}, "global": {"a": 2}}', encoding="utf-8")
    s._load_plugin_configs()
    assert s._load_bad_count >= 1 and s._load_degraded is True
    assert "a" not in s._config
    # 坏 plugin.json 不回退掩盖
    plug = tmp_path / "plug1"
    plug.mkdir()
    (plug / "plugin.json").write_text(
        '{"name": "x", "name": "y"}', encoding="utf-8")
    assert s._load_plugin_info(plug) is None
    # 重复身份计bad保留首个
    def meta(name):
        return PluginMetadata(
            plugin_id="p1", name=name, version="1", description="",
            author="a", plugin_type=PluginType.DATA_SOURCE,
            state=PluginLifecycle.DISCOVERED, priority=PluginPriority.NORMAL)
    s._register_plugin(meta("first"))
    bad_before = s._load_bad_count
    s._register_plugin(meta("second"))
    assert s._plugins["p1"].name == "first"
    assert s._load_bad_count == bad_before + 1


def test_8_plugin_sdk(tmp_path):
    from plugins.development.plugin_sdk import PluginSDK
    sdk = PluginSDK(str(tmp_path / "ws"))
    # list_projects 默认值不编造 + 重复身份计bad
    for dirname, cfg in (
            ("a", {"name": "dup", "version": "1.0"}),
            ("b", {"name": "dup", "version": "2.0"}),
            ("c", {}),
            ("d", '{"name": "x", "name": "y"}')):
        d = sdk.projects_dir / dirname
        d.mkdir(parents=True)
        (d / "plugin.json").write_text(
            cfg if isinstance(cfg, str) else json.dumps(cfg), encoding="utf-8")
    projects = sdk.list_projects()
    names = [p["name"] for p in projects]
    assert names.count("dup") == 1
    assert sdk.last_list_projects_bad >= 2
    assert sdk.last_list_projects_degraded is True
    empty_cfg = [p for p in projects if p["name"] is None]
    assert empty_cfg and empty_cfg[0]["version"] is None
    assert empty_cfg[0]["degraded"] is True
    # test_plugin 封顶:超上限不全跑标 degraded(上限调小真跑验证)
    assert PluginSDK._MAX_TEST_FILES == 50
    sdk._MAX_TEST_FILES = 2
    proj = tmp_path / "proj"
    (proj / "tests").mkdir(parents=True)
    for i in range(3):
        (proj / "tests" / f"test_{i:02d}.py").write_text(
            "def test_ok():\n    assert True\n", encoding="utf-8")
    result = sdk.test_plugin(str(proj))
    assert result["degraded"] is True and result["truncated"] is True
    assert result["passed"] is False
    assert len(result["tests"]) == 2
    # validate 重复键 plugin.json 不 valid
    proj2 = tmp_path / "proj2"
    proj2.mkdir()
    (proj2 / "plugin.json").write_text(
        '{"name": "x", "name": "y", "version": "1", '
        '"main_module": "m", "main_class": "C"}', encoding="utf-8")
    (proj2 / "m.py").write_text("class C:\n    pass\n", encoding="utf-8")
    assert sdk.validate_plugin_project(str(proj2))["valid"] is False


def test_8_strategy_templates_groups(tmp_path):
    from core.services.strategy_service import StrategyService
    s = StrategyService.__new__(StrategyService)
    s._strategy_templates = {}
    s._strategy_groups = {}
    s._template_lock = threading.RLock()
    store = tmp_path / "store.json"
    s._template_store_path = store
    tpl = {"template_id": "t1", "name": "T", "description": "",
           "plugin_type": "factorweave", "default_parameters": {}}
    grp = {"group_id": "g1", "name": "G"}
    store.write_text(json.dumps(
        {"templates": [tpl, dict(tpl)], "groups": [grp, dict(grp)]}),
        encoding="utf-8")
    s._load_custom_templates_groups()
    assert len(s._strategy_templates) == 1 and len(s._strategy_groups) == 1
    assert s._template_load_bad_count == 2
    assert s._template_load_degraded is True
    # 重复键整文件拒绝保留已有
    s2 = StrategyService.__new__(StrategyService)
    s2._strategy_templates = {}
    s2._strategy_groups = {}
    s2._template_lock = threading.RLock()
    s2._template_store_path = store
    store.write_text('{"templates": [], "templates": []}', encoding="utf-8")
    s2._load_custom_templates_groups()
    assert s2._template_load_degraded is True
    # 列表上限
    many = [dict(tpl, template_id=f"t{i}") for i in range(1005)]
    store.write_text(json.dumps({"templates": many, "groups": []}),
                     encoding="utf-8")
    s3 = StrategyService.__new__(StrategyService)
    s3._strategy_templates = {}
    s3._strategy_groups = {}
    s3._template_lock = threading.RLock()
    s3._template_store_path = store
    s3._load_custom_templates_groups()
    assert len(s3._strategy_templates) == 1000
    assert s3._template_load_bad_count >= 5
    # import_template 重复键/缺必填不编造
    imp = tmp_path / "imp.json"
    imp.write_text('{"template_id": "x", "template_id": "y"}', encoding="utf-8")
    assert s.import_template(str(imp)) is None
    imp.write_text(json.dumps({"name": "no-id"}), encoding="utf-8")
    assert s.import_template(str(imp)) is None
    imp.write_text(json.dumps(dict(tpl, template_id="t-imported")),
                   encoding="utf-8")
    assert s.import_template(str(imp)) is not None


# ---- 9 strict_bool / delay ----
def test_9_strict_bool_and_delay(qapp):
    from core.ai.user_behavior_learner import UserBehaviorLearner
    learner = UserBehaviorLearner.__new__(UserBehaviorLearner)
    learner.profile_cache = {"u1": (SimpleNamespace(tag="cached"), datetime.now())}
    learner.cache_ttl = 3600
    learner._lock = threading.RLock()
    # force_refresh='false' 不绕缓存
    got = learner.get_user_profile("u1", force_refresh="false")
    assert got.tag == "cached"
    got = learner.get_user_profile("u1", force_refresh=False)
    assert got.tag == "cached"

    from PyQt5.QtWidgets import QWidget
    from gui.utils.responsive_layout_manager import ResponsiveLayoutManager
    w = QWidget()
    mgr = ResponsiveLayoutManager(w)
    mgr.enable_responsive_layout("false")
    assert mgr.is_enabled is False
    mgr.enable_responsive_layout("true")
    assert mgr.is_enabled is True
    mgr.enable_responsive_layout(0)
    assert mgr.is_enabled is False
    for bad in (True, "100", 100.5, float("nan"), None):
        with pytest.raises(ValueError):
            mgr.set_update_delay(bad)
    mgr.set_update_delay(10)
    assert mgr.update_delay == 50
    mgr.set_update_delay(999999)
    assert mgr.update_delay == 10000
    mgr.set_update_delay(200)
    assert mgr.update_delay == 200


# ---- 10 公告 batch ----
def test_10_announcement_batch_identity():
    from core.services.announcement_parser import AnnouncementParser
    p = AnnouncementParser.__new__(AnnouncementParser)
    # 绕过 __init__ 词典:直接 stub parse_announcement 的分类依赖不可行,
    # 用真实构造( jieba 缺失有替代)
    p = AnnouncementParser()
    rows = [
        {"id": 1, "symbol": "600000.SH", "stock_code": "000001.SZ",
         "title": "业绩预告", "content": "净利润增长"},
        {"id": 2, "source_id": 3, "symbol": "600000.SH",
         "title": "业绩预告", "content": "净利润增长"},
        {"id": 4, "symbol": "600000.SH", "code": "600000",
         "title": "业绩预告", "content": "净利润增长"},
        {"id": 4, "symbol": "000001.SZ",
         "title": "业绩预告", "content": "净利润增长"},
    ]
    results = p.batch_parse_announcements(rows)
    assert results[0].parse_error and "身份别名冲突" in results[0].parse_error
    assert results[1].parse_error and "source_id别名冲突" in results[1].parse_error
    assert not results[2].parse_error and not results[2].degraded
    assert results[3].degraded is True
    assert results[3].duplicate_source_id is True
    stats = p.get_parsing_statistics(results)
    assert stats["degraded_count"] >= 1 and stats["degraded"] is True


# ---- 11 任务中心 ----
def test_11_task_center_status_progress(qapp):
    from gui.widgets.task_center_panel import TaskCenterPanel
    panel = TaskCenterPanel()
    panel.upsert("t1", "任务1", progress=50, status=" completed ")
    assert panel._items["t1"].text(1) == "完成"
    assert panel._items["t1"].text(2) == "50%"
    # 终态同义归一后不复活
    panel.upsert("t1", "任务1", progress=10, status="运行中")
    assert panel._items["t1"].text(1) == "完成"
    panel.upsert("t2", "任务2", progress=True, status="running")
    assert panel._items["t2"].text(1) == "运行"
    assert panel._items["t2"].text(2) == "—"
    panel.upsert("t3", "任务3", progress="50", status=" FAILED ")
    assert panel._items["t3"].text(1) == "失败"
    assert panel._items["t3"].text(2) == "—"
    panel.upsert("t4", "任务4", progress=33.6, status="已取消")
    assert panel._items["t4"].text(1) == "已取消"
    assert panel._items["t4"].text(2) == "34%"
    panel.clear_finished()
    assert "t1" not in panel._items and "t3" not in panel._items
    assert "t2" in panel._items
