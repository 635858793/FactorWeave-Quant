"""iter211b:身份串号/错票/坏规则加载/活对象/编造占位行/无界查询/假空历史回归。

GUI 用 QT_QPA_PLATFORM=offscreen 真构造控件走方法,未真跑界面交互(无鼠标/渲染断言)。
"""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import math
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime

import pandas as pd
import pytest


@pytest.fixture(scope="module")
def qapp():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


# ---- P2-1 signal_aggregator 身份互核 ----
def _kdata(symbol="600000"):
    return pd.DataFrame({
        "date": pd.date_range("2026-12-01", periods=3),
        "close": [10.0, 10.5, 11.0], "high": [10.2, 10.7, 11.2],
        "low": [9.8, 10.3, 10.8], "symbol": [symbol] * 3})


def test_p21_technical_identity_conflicts_no_signal(qapp):
    from gui.widgets.signal_aggregator import TechnicalSignalDetector as T
    det = T()
    # 别名冲突 / indicators 与 kdata 冲突 / macd 内冲突:返 None 且不产信号
    for ind in ({"symbol": "600000", "code": "000001", "rsi": 90},
                {"symbol": "000001", "rsi": 90},
                {"symbol": "600000", "stock_code": "000001.SZ", "rsi": 90},
                {"macd": {"symbol": "000001", "dif": 1.0, "dea": 0.5}, "rsi": 90}):
        assert T._extract_symbol(_kdata(), ind) is None
        assert det.detect_signals(_kdata(), ind) == []
    # kdata 多标的混表 + indicators 合法也不放行
    mixed = _kdata()
    mixed.loc[2, "symbol"] = "000001"
    assert det.detect_signals(mixed, {"symbol": "600000", "rsi": 90}) == []
    # 合法不误杀:裸码/带市场后缀同标的、占位空值忽略
    sigs = det.detect_signals(_kdata(), {"symbol": "600000.SH", "code": "600000",
                                         "stock_code": None, "rsi": 90})
    assert sigs and all(s.symbol == "600000.SH" for s in sigs)
    # 无身份仍按旧契约产信号(symbol=None),与冲突区分
    bare = _kdata().drop(columns=["symbol"])
    sigs = det.detect_signals(bare, {"rsi": 90})
    assert sigs and sigs[0].symbol is None


def test_p21_sentiment_identity_conflict_no_signal(qapp):
    from gui.widgets.signal_aggregator import SentimentSignalDetector as S
    det = S()
    assert det.detect_signals({"symbol": "600000", "code": "000001",
                               "fear_greed_index": 90}) == []
    assert det.detect_signals({"symbol": True, "code": "600000",
                               "fear_greed_index": 90}) == []
    sigs = det.detect_signals({"symbol": "600000.SH", "stock_code": "600000",
                               "fear_greed_index": 90})
    assert sigs and sigs[0].symbol == "600000.SH"
    sigs = det.detect_signals({"fear_greed_index": 90})  # 无身份旧契约
    assert sigs and sigs[0].symbol is None


# ---- P2-2 公告过滤后详情不错票 + 缺失重要性不假零 ----
def test_p22_announcement_detail_uses_filtered_list(qapp):
    from gui.widgets.enhanced_ui.fundamental_analysis_tab import FundamentalAnalysisTab
    tab = FundamentalAnalysisTab()
    try:
        tab.current_symbol = "600000"
        tab._ann_key = ("600000", "2026-01-01", "2026-12-31")
        tab.announcement_cache[tab._ann_key] = [
            {"symbol": "000001", "title": "WRONG", "date": "2026-12-01",
             "parsed_category": "其他", "importance_rating": 9, "content": "wrong"},
            {"symbol": "600000", "title": "RIGHT", "date": "2026-12-02",
             "parsed_category": "重大事项", "content": "right"},  # 无 importance
            {"symbol": "600000.SH", "title": "ZERO", "date": "2026-12-03",
             "parsed_category": "其他", "importance_rating": 0, "content": "zero"},
        ]
        tab._update_announcement_table()
        assert tab.announcement_table.rowCount() == 2
        assert tab.announcement_table.item(0, 1).text() == "RIGHT"
        tab.announcement_table.setCurrentCell(0, 0)
        tab._on_announcement_selected()
        assert tab.announcement_title.text() == "RIGHT"
        assert tab.key_info_labels["importance"].text() == "--"  # 缺失不假零
        tab.announcement_table.setCurrentCell(1, 0)
        tab._on_announcement_selected()
        assert tab.announcement_title.text() == "ZERO"
        assert tab.key_info_labels["importance"].text() == "0"  # 真实0照显
    finally:
        tab.deleteLater()


# ---- P2-3 路由规则加载逐条 validate ----
def test_p23_routing_rules_load_validates():
    from core.services.routing_rule_manager import RoutingRuleManager
    base = {"name": "n", "description": "d", "conditions": [],
            "preferred_sources": ["a"], "fallback_sources": [],
            "strategy": "balanced", "enabled": True,
            "priority": 10, "min_quality_score": 0.8,
            "quality_weight": 0.4, "speed_weight": 0.3,
            "availability_weight": 0.3}
    rules = {
        "good": dict(base),
        "nan_quality": dict(base, min_quality_score=float("nan")),
        "neg_weight": dict(base, quality_weight=-0.5, speed_weight=1.0,
                           availability_weight=0.5),
        "str_sources": dict(base, preferred_sources="abc"),
        "str_priority": dict(base, priority="1"),
        "inf_quality": dict(base, min_quality_score=math.inf),
    }

    class CS:
        def get(self, k, d=None):
            return rules if k == "routing_rules" else d

    mgr = RoutingRuleManager(CS())
    assert sorted(mgr.rules) == ["good"]  # 合法不误杀,坏规则全拒绝
    assert mgr.rules["good"].min_quality_score == 0.8
    assert mgr.last_error and len(mgr.last_load_errors) == 5
    for bad in ("nan_quality", "neg_weight", "str_sources", "str_priority"):
        assert bad in mgr.last_error


# ---- P2-4 get_quality_metrics 三分支 deepcopy ----
def test_p24_quality_metrics_deepcopy_all_branches():
    from core.services.enhanced_data_quality_monitor import (
        EnhancedDataQualityMonitor, QualityMetrics)
    mon = EnhancedDataQualityMonitor.__new__(EnhancedDataQualityMonitor)
    mon._lock = threading.RLock()
    q = QualityMetrics("s", "t", overall_score=0.5)
    q.quality_issues = ["x"]
    mon._quality_metrics = {"k": q}
    for args in (("s", "t"), ("s", None), (None, None)):
        out = mon.get_quality_metrics(*args)
        assert len(out) == 1 and out[0] is not q
        out[0].overall_score = 0.01
        out[0].quality_issues.append("y")
        assert q.overall_score == 0.5 and q.quality_issues == ["x"]


# ---- P2-5 无真实选股结果不编造占位行 ----
class _FakeConn:
    def __init__(self, rows, log):
        self.rows, self.log = rows, log

    def execute(self, sql, params=()):
        self.log.append(sql)
        return list(self.rows)


class _FakeDB:
    def __init__(self, rows):
        self.rows, self.log, self.saved = rows, [], None

    @contextmanager
    def get_connection(self, _name):
        yield _FakeConn(self.rows, self.log)

    def save_ai_explanations(self, explanations):
        self.saved = explanations


def test_p25_no_fabricated_selection_result():
    from core.services.ai_explainability_service import AIExplainabilityService
    svc = AIExplainabilityService.__new__(AIExplainabilityService)
    svc._database_service = _FakeDB(rows=[])
    assert svc._get_or_create_selection_result_id(
        "600000", datetime(2026, 12, 30)) is None
    assert not any("INSERT" in s.upper() for s in svc._database_service.log)
    # 调用方处理 None 不崩、不保存
    import types
    exp = types.SimpleNamespace(stock_code="600000",
                                created_at=datetime(2026, 12, 30), factors=[])
    svc._save_explanation_to_db(exp, None)
    assert svc._database_service.saved is None
    # 真实结果照常返回
    svc._database_service = _FakeDB(rows=[{"id": "real-1"}])
    assert svc._get_or_create_selection_result_id(
        "600000", datetime(2026, 12, 30)) == "real-1"
    assert not any("INSERT" in s.upper() for s in svc._database_service.log)


# ---- P3-1 config_impact 两查询 LIMIT + truncated ----
def test_p31_config_impact_history_truncated(tmp_path):
    db = tmp_path / "impact.sqlite"
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE config_performance_history (config_hash TEXT,"
                 " performance_data TEXT, execution_time REAL, success_rate REAL,"
                 " error_rate REAL, throughput REAL, created_at TEXT)")
    conn.execute("CREATE TABLE auto_optimization_logs (config_id TEXT,"
                 " optimization_type TEXT, original_config TEXT,"
                 " optimized_config TEXT, performance_improvement REAL,"
                 " success INTEGER, created_at TEXT)")
    for i in range(5):
        conn.execute("INSERT INTO config_performance_history VALUES (?,?,?,?,?,?,?)",
                     (f"h{i}", "{}", 1.0, 0.9, 0.1, 10.0, now))
        conn.execute("INSERT INTO auto_optimization_logs VALUES (?,?,?,?,?,?,?)",
                     (f"c{i}", "t", "{}", "{}", 0.1, 1, now))
    conn.commit(); conn.close()

    from core.ai.config_impact_analyzer import ConfigImpactAnalyzer
    an = ConfigImpactAnalyzer(db_path=str(db))
    assert len(an.historical_performance) == 5  # cap 内合法全量不误杀
    assert an.historical_data_truncated is False
    an._HISTORY_CAP = 2
    an._load_historical_data()
    assert len(an.historical_performance) == 2
    assert len(an.historical_changes) == 2
    assert an.historical_performance_truncated is True
    assert an.historical_changes_truncated is True
    assert an.historical_data_truncated is True
    assert an.historical_performance.attrs.get("truncated") is True


# ---- P3-2 质量历史异常 degraded vs 真空 ----
def test_p32_quality_history_degraded_vs_empty(tmp_path):
    from core.services.unified_data_quality_monitor import UnifiedDataQualityMonitor

    # 真空历史:建好表无行,不误标
    ok = UnifiedDataQualityMonitor(db_path=str(tmp_path / "ok.sqlite"))
    assert ok.get_quality_history("s", "t") == []
    assert ok.last_history_degraded is False and ok.last_history_error is None
    trends = ok.get_quality_trends("s", "t")
    assert trends["check_count"] == 0
    assert trends["degraded"] is False and trends["error"] is None

    # DB 异常:表不存在的库(绕过 init 建表)
    bad = UnifiedDataQualityMonitor.__new__(UnifiedDataQualityMonitor)
    bad.enable_persistence = True
    bad._persistence_init_failed = False
    bad.db_path = str(tmp_path / "no_table.sqlite")
    sqlite3.connect(bad.db_path).close()
    assert bad.get_quality_history("s", "t") == []
    assert bad.last_history_degraded is True and bad.last_history_error
    assert bad.last_error == bad.last_history_error
    trends = bad.get_quality_trends("s", "t")
    assert trends["check_count"] == 0
    assert trends["degraded"] is True and trends["error"]

    # 主动禁用持久化=真无历史不误标
    off = UnifiedDataQualityMonitor(
        db_path=str(tmp_path / "off.sqlite"), enable_persistence=False)
    trends = off.get_quality_trends("s", "t")
    assert trends["degraded"] is False and trends["error"] is None
