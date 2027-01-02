"""iter214 B路10项回归:重定向禁跟随、strict_json、submit_task终态、
板块批落库互核、字段映射bool/身份/时间、板块导入回执、GUI wait超时、
available strict显示、选型陈旧降级、摘要截断披露。

GUI 用 QT_QPA_PLATFORM=offscreen 构造/调用,未真跑界面交互。
"""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import threading
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pandas as pd
import pytest


@pytest.fixture(scope="module")
def qapp():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


# ---- 1 重定向禁跟随 ----
def test_1_no_bare_redirect_follow():
    import ast
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    files = [
        "plugins/data_sources/templates/http_api_plugin_template.py",
        "plugins/data_sources/stock/sina_plugin.py",
        "plugins/data_sources/stock_international/yahoo_finance_plugin.py",
        "plugins/data_sources/stock/tencent_plugin.py",
        "plugins/data_sources/crypto/crypto_universal_plugin.py",
        "plugins/data_sources/stock/eastmoney_plugin.py",
        "plugins/data_sources/eastmoney_unified_plugin.py",
        "plugins/sentiment_data_sources/exorde_sentiment_plugin.py",
        "plugins/sentiment_data_sources/fmp_sentiment_plugin.py",
        "plugins/sentiment_data_sources/vix_sentiment_plugin.py",
        "core/industry_manager.py",
        "core/coordinators/main_window_coordinator.py",
        "components/ai_market_news.py",
        "core/network/akshare_network_config.py",
    ]
    for fp in files:
        tree = ast.parse((root / fp).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            if not isinstance(f, ast.Attribute):
                continue
            if f.attr not in ("get", "post", "request", "head"):
                continue
            recv = ast.unparse(f.value)
            if not any(k in recv for k in ("session", "requests")):
                continue
            if any(kw.arg is None for kw in node.keywords):
                continue  # **kwargs 由入口 setdefault 注入
            assert any(kw.arg == "allow_redirects" for kw in node.keywords), \
                f"{fp}:{node.lineno} 裸跟随重定向"


def test_1_template_3xx_is_failure():
    # 模板 _make_request:307 不重发 body/凭据头,按失败返 None
    import importlib.util
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    src = (root / "plugins/data_sources/templates/"
           "http_api_plugin_template.py").read_text(encoding="utf-8")
    assert "allow_redirects=False" in src
    assert "300 <= response.status_code < 400" in src


# ---- 2 strict_json ----
def test_2_strict_json_sites():
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    for fp in ("core/services/distributed_http_bridge.py",
               "plugins/plugin_market.py",
               "core/services/distributed_service.py"):
        src = (root / fp).read_text(encoding="utf-8")
        assert "json.loads" not in src and "json.load(" not in src, fp
        assert "strict_json_loads" in src, fp
    from plugins.plugin_market import _response_json_capped
    resp = MagicMock()
    resp.headers = {}
    resp.content = b'{"verified": false, "verified": true}'
    with pytest.raises(ValueError):
        _response_json_capped(resp)
    resp.content = b'{"verified": true, "x": NaN}'
    with pytest.raises(ValueError):
        _response_json_capped(resp)
    resp.content = b'{"verified": true}'
    assert _response_json_capped(resp) == {"verified": True}


# ---- 3 submit_task ----
def _sched():
    from core.services.distributed_service import DistributedTaskScheduler
    s = DistributedTaskScheduler.__new__(DistributedTaskScheduler)
    s.task_queue = []
    s.running_tasks = {}
    s.completed_tasks = []
    s.nodes = {}
    s._lock = threading.RLock()
    return s


def test_3_submit_task_terminal_rejected():
    from core.services.distributed_service import DistributedTask
    s = _sched()
    for kw in ({"status": "completed"}, {"status": "cancelled"},
               {"status": "failed"}, {"status": "running"},
               {"cancel_requested": True}, {"result_unknown": True},
               {"cancel_requested": "false"}, {"priority": float("nan")},
               {"priority": 0}, {"priority": 11}, {"priority": True},
               {"priority": "5"}, {"task_id": ""}, {"task_type": " "},
               {"task_data": []}):
        base = dict(task_id="t1", task_type="x", task_data={})
        base.update(kw)
        with pytest.raises(ValueError):
            s.submit_task(DistributedTask(**base))
    assert s.task_queue == []
    # 合法不误杀 + task_data 深拷贝
    data = {"a": [1]}
    t = DistributedTask(task_id="ok", task_type="x", task_data=data,
                        priority=5.0)
    assert s.submit_task(t) == "ok"
    data["a"].append(2)
    assert s.task_queue[0].task_data == {"a": [1]}
    assert s.task_queue[0].priority == 5


# ---- 4 板块批落库 ----
def _sector_svc():
    from core.services.sector_data_service import SectorDataService
    svc = SectorDataService.__new__(SectorDataService)
    svc.duckdb_manager = MagicMock()
    conn = MagicMock()
    svc.duckdb_manager.get_connection.return_value.__enter__.return_value = conn
    svc._get_sector_database_path = lambda: ":memory:"
    return svc, conn


def _sector_df(**over):
    row = {"sector_id": "BK0001", "sector_code": "BK0001",
           "sector_name": "房地产", "trade_date": "2026-01-01",
           "main_net_inflow": 100.0, "avg_change_pct": 1.0,
           "total_turnover": 2.0, "data_source": "akshare",
           "created_at": "2026-01-01T10:00:00"}
    row.update(over)
    return pd.DataFrame([row])


def test_4_sector_batch_identity_and_values():
    svc, conn = _sector_svc()
    assert svc._batch_insert_sector_data(_sector_df()) == 1
    assert conn.executemany.called
    for over in ({"sector_id": "AAA", "sector_code": "BBB",
                  "sector_name": "CCC"},
                 {"trade_date": "2999-01-01"},
                 {"trade_date": "garbage"},
                 {"main_net_inflow": float("nan")},
                 {"main_net_inflow": True},
                 {"avg_change_pct": float("inf")},
                 {"sector_name": ""}):
        svc2, conn2 = _sector_svc()
        assert svc2._batch_insert_sector_data(_sector_df(**over)) == 0, over
        assert not conn2.executemany.called
        assert svc2.last_batch_insert_error
    # 无 sector_id 以 code 为身份合法;可选列 NaN 缺失不误杀
    svc3, _ = _sector_svc()
    df = _sector_df(avg_change_pct=float("nan")).drop(columns=["sector_id"])
    assert svc3._batch_insert_sector_data(df) == 1
    # 行数封顶披露整批拒绝
    svc4, conn4 = _sector_svc()
    big = pd.DataFrame({"sector_name": ["x"] * 500001})
    assert svc4._batch_insert_sector_data(big) == 0
    assert "封顶" in svc4.last_batch_insert_error
    assert not conn4.executemany.called


# ---- 5 字段映射校验 ----
def test_5_field_mapping_bool_identity_time():
    from core.data.field_mapping_engine import DataType, FieldMappingEngine
    e = FieldMappingEngine.__new__(FieldMappingEngine)
    import logging
    e.logger = logging.getLogger("t214")
    base = {"open": [1.0], "high": [2.0], "low": [0.5], "close": [1.5],
            "volume": [10], "symbol": ["600000"], "ts_code": ["600000.SH"],
            "datetime": ["2026-01-01"]}
    assert e.validate_mapping_result(pd.DataFrame(base),
                                     DataType.HISTORICAL_KLINE)
    for over in ({"open": [True]}, {"close": [False]},
                 {"ts_code": ["000001.SZ"]}, {"symbol": ["600000.SZ"]},
                 {"datetime": ["garbage"]}, {"datetime": [True]}):
        df = pd.DataFrame({**base, **over})
        assert not e.validate_mapping_result(df, DataType.HISTORICAL_KLINE), over


# ---- 6 板块导入回执 ----
def test_6_sector_import_receipt(monkeypatch):
    import api_server
    svc = MagicMock()
    monkeypatch.setattr(api_server.data_manager,
                        "get_sector_fund_flow_service", lambda: svc)
    params = {"source": "akshare", "start_date": "2026-01-01",
              "end_date": "2026-01-31"}
    good = {"success": True, "status": "ok", "processed_count": 10,
            "failed_count": 0, "source": "akshare",
            "date_range": "2026-01-01 to 2026-01-31", "error": None}
    svc.import_sector_historical_data.return_value = dict(good)
    r = api_server.import_sector_historical_data(dict(params))
    assert r["status"] == "success" and r["partial"] is False
    for over in ({"error": "boom"}, {"degraded": True}, {"partial": True},
                 {"source": "eastmoney"}, {"source": None},
                 {"date_range": "2025-01-01 to 2025-01-31"},
                 {"date_range": None}):
        svc.import_sector_historical_data.return_value = {**good, **over}
        r = api_server.import_sector_historical_data(dict(params))
        assert r["status"] == "partial", over
        assert r["message"] != "导入成功"
    svc.import_sector_historical_data.return_value = {
        **good, "error": "boom"}
    r = api_server.import_sector_historical_data(dict(params))
    assert r["error"] == "boom"  # error 透传
    svc.import_sector_historical_data.return_value = {
        "success": False, "error": "down", "processed_count": 0,
        "failed_count": 1}
    r = api_server.import_sector_historical_data(dict(params))
    assert r["status"] == "error" and r["error"] == "down"


# ---- 7 GUI wait 超时 ----
def test_7_history_dialog_wait_timeout(qapp):
    from gui.dialogs.history_data_dialog import HistoryDataDialog
    dlg = HistoryDataDialog.__new__(HistoryDataDialog)
    from PyQt5.QtWidgets import QPushButton, QProgressBar, QTextEdit
    dlg.start_update_button = QPushButton()
    dlg.stop_update_button = QPushButton()
    dlg.progress_bar = QProgressBar()
    dlg.update_log = QTextEdit()
    thread = MagicMock()
    thread.isRunning.return_value = True
    thread.wait.return_value = False  # 超时未停
    dlg.update_thread = thread
    dlg._stop_update()
    assert not dlg.start_update_button.isEnabled()
    assert dlg.stop_update_button.isEnabled()
    assert "停止中" in dlg.update_log.toPlainText()
    # 真停后启用开始
    thread.wait.return_value = True
    dlg._stop_update()
    assert dlg.start_update_button.isEnabled()
    assert "已停止" in dlg.update_log.toPlainText()


def test_7_sector_flow_wait_checked():
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    src = (root / "gui/widgets/analysis_tabs/"
           "sector_flow_tab_pro.py").read_text(encoding="utf-8")
    assert "if not download_worker.wait(5000)" in src
    assert "if not download_worker.wait(3000)" in src
    assert "停止中" in src


# ---- 8 available 显示 ----
def test_8_nodes_table_available_strict(qapp):
    from gui.widgets.enhanced_data_import_widget import (
        EnhancedDataImportWidget)
    w = EnhancedDataImportWidget.__new__(EnhancedDataImportWidget)
    from PyQt5.QtWidgets import QTableWidget
    w.nodes_table = QTableWidget(0, 4)
    w.update_nodes_table([
        {"node_id": "a", "available": "false", "task_count": 1},
        {"node_id": "b", "available": True, "task_count": -1},
        {"node_id": "c", "available": "yes", "task_count": True},
        {"node_id": "d", "task_count": 2},
    ])
    texts = [w.nodes_table.item(r, 3).text() for r in range(4)]
    assert texts == ["不可用", "可用", "未知", "未知"]
    counts = [w.nodes_table.item(r, 2).text() for r in range(4)]
    assert counts == ["1", "未知", "未知", "2"]


def test_8_cache_overview_available_strict(qapp):
    from gui.widgets.enhanced_ui.data_quality_monitor_tab import (
        DataQualityMonitorTab)
    tab = DataQualityMonitorTab.__new__(DataQualityMonitorTab)
    from PyQt5.QtWidgets import QLabel, QTableWidget
    tab.cache_overview_table = QTableWidget(3, 4)
    tab.namespace_stats_label = QLabel()
    tab._update_cache_overview_panel(
        {"unified_cache": {"available": "false", "stats": {}},
         "namespace_stats": {}})
    assert "不可用" in tab.cache_overview_table.item(0, 2).text()
    tab._update_cache_overview_panel(
        {"unified_cache": {"available": "yes", "stats": {}},
         "namespace_stats": {}})
    assert "未知" in tab.cache_overview_table.item(0, 2).text()


# ---- 9/10 选型与摘要 ----
def _summary(**over):
    base = {"model_type": "m1", "available": True,
            "composite_score": {"current": 0.9},
            "reliability": {"current": 0.9},
            "sample_size": {"recent": 10},
            "evaluation_timestamp": datetime.now().isoformat()}
    base.update(over)
    return base


def _strategy(summary):
    from core.ai.intelligent_selection.selection_strategy import (
        ModelSelectionStrategy)
    obj = ModelSelectionStrategy.__new__(ModelSelectionStrategy)
    obj.performance_evaluator = MagicMock()
    obj.performance_evaluator.get_performance_summary.return_value = summary
    return obj


def test_9_selection_available_and_stale():
    assert _strategy(_summary(available="false")) \
        ._get_historical_performance(["m1"]) == {}
    assert _strategy(_summary(available="yes")) \
        ._get_historical_performance(["m1"]) == {}
    fresh = _strategy(_summary())._get_historical_performance(["m1"])["m1"]
    assert fresh.composite_score == pytest.approx(0.9)
    assert fresh.degraded is False
    old_ts = datetime.now() - timedelta(days=10)
    stale = _strategy(_summary(evaluation_timestamp=old_ts.isoformat())) \
        ._get_historical_performance(["m1"])["m1"]
    assert stale.evaluation_timestamp == old_ts  # 透传原时间不盖现在
    assert stale.composite_score == pytest.approx(0.9 * 0.8)
    assert stale.degraded is True and stale.stale is True
    ancient = datetime.now() - timedelta(days=40)
    assert _strategy(_summary(evaluation_timestamp=ancient.isoformat())) \
        ._get_historical_performance(["m1"]) == {}
    assert _strategy(_summary(evaluation_timestamp=None)) \
        ._get_historical_performance(["m1"]) == {}


def test_10_summary_truncated_disclosed_and_downgrade():
    from core.ai.intelligent_selection.performance_evaluator import (
        ModelPerformanceEvaluator)
    ev = ModelPerformanceEvaluator.__new__(ModelPerformanceEvaluator)
    ev.performance_db = MagicMock()
    p = MagicMock()
    p.assessed = True
    p.model_type = "m1"
    p.composite_score = 0.8
    p.reliability_score = 0.7
    p.sample_size = 10
    p.evaluation_timestamp = datetime.now() - timedelta(days=1)
    ev.performance_db.get_performance_history.return_value = [p]
    ev.performance_db.last_history_truncated = True
    ev.performance_db.last_history_dropped = 2
    summ = ev.get_performance_summary("m1")
    assert summ["truncated"] is True
    assert summ["partial"] is True and summ["degraded"] is True
    assert summ["evaluation_timestamp"] == \
        p.evaluation_timestamp.isoformat()
    # 截断摘要进选型降级
    perf = _strategy(_summary(truncated=True, partial=True)) \
        ._get_historical_performance(["m1"])["m1"]
    assert perf.composite_score == pytest.approx(0.9 * 0.8)
    assert perf.truncated is True and perf.degraded is True
