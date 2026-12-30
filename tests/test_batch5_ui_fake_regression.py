"""Batch5 G3 UI: fabricated monitor metrics, fake success, version
single source, config save rollback, alert dialog crash, dead buttons."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest


@pytest.fixture(scope="module")
def qapp():
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app


def test_quality_provider_no_fabricated_metrics():
    from gui.widgets.enhanced_ui.data_quality_monitor_tab_real_data import (
        RealDataQualityProvider)
    p = RealDataQualityProvider()
    p._services_initialized = True  # no services wired
    metrics = p.get_quality_metrics()
    assert all(v is None for v in metrics.values())
    assert p.get_data_sources_quality() == []
    assert p.get_datatypes_quality() == []
    assert p.get_anomaly_stats() == {}
    assert p._count_records("kline") is None
    assert p._assess_datatype_quality("kline", 100000)["score"] is None


def test_index_constituents_labelled_example():
    import pathlib
    src = pathlib.Path(
        "gui/widgets/enhanced_data_import_widget.py").read_text()
    assert "沪深300示例（15只，非完整成分）" in src
    assert 'QRadioButton("沪深300成分股")' not in src


def test_optimizer_status_not_hardcoded_healthy():
    import pathlib
    src = pathlib.Path(
        "core/coordinators/main_window_coordinator.py").read_text()
    assert '"系统健康度": "良好"' not in src
    assert "未知（未接入健康检查）" in src
    # about dialog version from single source, not 2.0
    assert "版本：2.0" not in src
    assert "get_version()" in src


def test_cancel_unknown_task_not_fake_success():
    from core.services.strategy_service import StrategyService
    svc = StrategyService.__new__(StrategyService)
    svc._running_backtests = {}
    svc._backtest_tasks = {}
    svc._running_optimizations = {}
    svc._optimization_tasks = {}
    assert svc.cancel_backtest("nope") is False
    assert svc.cancel_optimization("nope") is False
    assert svc.cancel_batch_backtest(["nope"]) is False


def test_config_save_failure_rolls_back(tmp_path):
    from core.services.config_service import ConfigService
    svc = ConfigService.__new__(ConfigService)
    import threading
    svc._db_lock = threading.Lock()
    svc._config_data = {"ui": {"theme": "dark"}}
    svc._use_sqlite = True
    svc._config_file = str(tmp_path / "c.json")
    svc.emit_config_changed = lambda *a: None
    svc.emit_theme_changed = lambda *a: None
    svc._save_config_to_sqlite = lambda k, v: False
    assert svc.set("ui.theme", "light") is False
    assert svc._config_data["ui"]["theme"] == "dark"  # rolled back
    svc._save_config_to_sqlite = lambda k, v: True
    assert svc.set("ui.theme", "light") is True
    assert svc._config_data["ui"]["theme"] == "light"


def test_alert_channel_dialog_constructs(qapp):
    from gui.dialogs.external_alert_channel_config_dialog import (
        ExternalAlertChannelConfigDialog)
    dlg = ExternalAlertChannelConfigDialog("email", {}, None)
    assert dlg.channel_type == "email"
    dlg.close()


def test_alert_save_failure_not_marked_configured(qapp, monkeypatch):
    from gui.dialogs import external_alert_channel_config_dialog as m
    monkeypatch.setattr(m.QMessageBox, "warning",
                        staticmethod(lambda *a, **k: None))
    dlg = m.ExternalAlertChannelManagerDialog.__new__(
        m.ExternalAlertChannelManagerDialog)
    dlg.channel_configs = {}
    dlg.config_persistence = None
    dlg.on_channel_configured("email", {"x": 1})
    assert dlg.channel_configs == {}

    class _Fail:
        def save_channel_config(self, t, c):
            return False
    dlg.config_persistence = _Fail()
    dlg.on_channel_configured("email", {"x": 1})
    assert dlg.channel_configs == {}


def test_dead_buttons_disabled(qapp):
    from gui.widgets.intelligent_config_widget import (
        IntelligentConfigWidget)
    import inspect
    src = inspect.getsource(IntelligentConfigWidget.create_templates_tab)
    assert "setEnabled(False)" in src
    assert "未接入" in src


def test_perf_export_writes_file(qapp, tmp_path, monkeypatch):
    from gui.dialogs import performance_evaluation_dialog as m
    dlg = m.PerformanceEvaluationDialog.__new__(
        m.PerformanceEvaluationDialog)
    from PyQt5.QtWidgets import QTableWidget, QTableWidgetItem, QLabel
    dlg.detailed_table = QTableWidget(1, 2)
    dlg.detailed_table.setHorizontalHeaderLabels(["a", "b"])
    dlg.detailed_table.setItem(0, 0, QTableWidgetItem("1"))
    dlg.detailed_table.setItem(0, 1, QTableWidgetItem("2"))
    dlg.metric_labels = {"acc": QLabel("90%")}
    dlg.logger = __import__("loguru").logger
    out = tmp_path / "report.html"
    monkeypatch.setattr(
        m.QFileDialog, "getSaveFileName",
        staticmethod(lambda *a, **k: (str(out), "")))
    monkeypatch.setattr(
        m.QMessageBox, "information", staticmethod(lambda *a, **k: None))
    dlg.save_report()
    assert out.exists() and "90%" in out.read_text()
    out2 = tmp_path / "data.csv"
    monkeypatch.setattr(
        m.QFileDialog, "getSaveFileName",
        staticmethod(lambda *a, **k: (str(out2), "")))
    dlg.export_data()
    assert out2.exists() and "1" in out2.read_text()


def test_no_raw_exception_messagebox_left():
    import pathlib, re
    bad = []
    for p in pathlib.Path("gui").rglob("*.py"):
        for i, line in enumerate(p.read_text(errors="ignore").split("\n"), 1):
            if re.search(r'QMessageBox\.(warning|critical|information)'
                         r'\(.*\{str\(e\)\}|QMessageBox\.(warning|critical)'
                         r'\(.*\{e\}"', line):
                bad.append(f"{p}:{i}")
    assert bad == []
