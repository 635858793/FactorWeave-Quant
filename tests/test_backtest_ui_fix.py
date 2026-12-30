"""回测 UI 跨线程更新回归 (1000轮2批次1 真断言改造)。

旧版零断言 return False 被 pytest 忽略; 且断言已不存在的
chart_widget.update_charts 字符串。现行机制: 工作线程经
request_ui_update 信号 QueuedConnection 回主线程 _on_backtest_completed,
图表走 equity_curve 推送路径。
"""
import inspect
import threading

from PyQt5.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt5.QtWidgets import QApplication


def _app():
    return QApplication.instance() or QApplication([])


def test_qtimer_in_main_thread():
    app = _app()
    fired = []
    QTimer.singleShot(0, lambda: fired.append(True))
    app.processEvents()
    assert fired == [True]


class _Emitter(QObject):
    request_ui_update = pyqtSignal(dict)


def test_worker_thread_signal_queued_to_main():
    app = _app()
    emitter = _Emitter()
    received = []
    main_ident = threading.get_ident()
    emitter.request_ui_update.connect(
        lambda payload: received.append((payload, threading.get_ident())),
        Qt.QueuedConnection)
    worker = threading.Thread(
        target=lambda: emitter.request_ui_update.emit({"total_return": 0.1}),
        daemon=True)
    worker.start()
    worker.join(timeout=2.0)
    for _ in range(50):
        app.processEvents()
        if received:
            break
    assert received == [({"total_return": 0.1}, main_ident)]


def test_backtest_widget_structure():
    from gui.widgets.backtest_widget import ProfessionalBacktestWidget
    for method in ("_on_backtest_completed", "_validate_backtest_results",
                   "start_monitoring", "stop_backtest"):
        assert hasattr(ProfessionalBacktestWidget, method), method
    src = inspect.getsource(ProfessionalBacktestWidget._on_backtest_completed)
    assert "metrics_panel.update_metrics" in src
    assert "equity_curve" in src  # 图表经净值曲线推送, 非旧 update_charts
    assert "control_panel.update_progress(100" in src


def test_monitoring_loop_flow():
    from gui.widgets.backtest_widget import ProfessionalBacktestWidget
    init_src = inspect.getsource(ProfessionalBacktestWidget.__init__)
    assert "request_ui_update.connect" in init_src
    assert "QueuedConnection" in init_src
    mon_src = inspect.getsource(ProfessionalBacktestWidget.start_monitoring)
    assert "request_ui_update.emit" in mon_src or "_on_backtest_completed" in mon_src
