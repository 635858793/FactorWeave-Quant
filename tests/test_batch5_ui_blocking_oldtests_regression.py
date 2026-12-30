"""Batch5 G4: optimizer UI-thread blocking, ChartWidget redraw
throttle, and old-test remediation guards."""
import os
import pathlib
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest


@pytest.fixture(scope="module")
def qapp():
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app


def _pump_until(qapp, predicate, timeout_s=3.0):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    qapp.processEvents()
    return predicate()


def test_run_async_done_off_ui_thread(qapp):
    from gui.async_call_worker import run_async
    seen = {}
    call = run_async(lambda: 40 + 2,
                     on_done=lambda r: seen.update(result=r),
                     on_error=lambda e: seen.update(error=e),
                     timeout_ms=5_000)
    assert _pump_until(qapp, lambda: "result" in seen or "error" in seen)
    assert seen == {"result": 42}
    assert call._thread.wait(2_000)


def test_run_async_error_delivered(qapp):
    from gui.async_call_worker import run_async

    def boom():
        raise ValueError("nope")

    seen = {}
    call = run_async(boom,
                     on_done=lambda r: seen.update(result=r),
                     on_error=lambda e: seen.update(error=e),
                     timeout_ms=5_000)
    assert _pump_until(qapp, lambda: "error" in seen)
    assert isinstance(seen["error"], ValueError)
    assert "result" not in seen
    assert call._thread.wait(2_000)


def test_run_async_timeout_unblocks_and_drops_late_result(qapp):
    from gui.async_call_worker import run_async
    seen = {}

    def slow():
        time.sleep(0.35)
        return "late"

    started = time.time()
    call = run_async(slow,
                     on_done=lambda r: seen.update(result=r),
                     on_error=lambda e: seen.update(error=e),
                     timeout_ms=50)
    # Starting must not block the UI thread for the whole call.
    assert time.time() - started < 0.2
    assert _pump_until(qapp, lambda: "error" in seen)
    assert isinstance(seen["error"], TimeoutError)
    assert call._thread.wait(2_000)
    qapp.processEvents()
    assert "result" not in seen  # late result dropped after timeout


def test_optimizer_ui_handlers_do_not_block_on_future_result():
    for rel in ("gui/dialogs/system_optimizer_dialog.py",
                "gui/panels/system_optimizer_panel.py"):
        src = pathlib.Path(rel).read_text()
        assert "future.result" not in src, rel
        assert "ThreadPoolExecutor" not in src, rel
        assert "run_async" in src, rel
        assert "_service_ready" in src, rel


def test_chart_add_data_redraw_is_throttled(qapp):
    from PyQt5.QtWidgets import QWidget
    from gui.widgets.chart_widget import ChartWidget

    widget = ChartWidget.__new__(ChartWidget)
    QWidget.__init__(widget)
    redraws = []
    widget._draw_backtest_charts = lambda: redraws.append(1)
    try:
        for i in range(50):
            widget.add_data({"timestamp": i, "equity": 100.0 + i})
        assert len(widget._backtest_metrics) == 50
        # Burst coalesced: no synchronous redraw per point (was O(n^2)).
        assert redraws == []
        assert _pump_until(qapp, lambda: len(redraws) == 1)
        time.sleep(0.15)
        qapp.processEvents()
        assert len(redraws) == 1
        assert widget._backtest_redraw_count == 1
    finally:
        timer = getattr(widget, "_backtest_redraw_timer", None)
        if timer is not None:
            timer.stop()
        widget.deleteLater()
        qapp.processEvents()


def test_old_test_placeholders_are_explicit():
    # Empty placeholders must not silently collect zero tests again:
    # either a real smoke test or an explicit skip with a reason.
    for rel in ("tests/test_asset_type_migration.py",
                "tests/test_multi_asset_support_validation.py"):
        src = pathlib.Path(rel).read_text()
        assert "def test_" in src and "assert" in src, rel
    for rel in ("tests/test_comprehensive_check.py",
                "tests/test_comprehensive_check_final.py",
                "tests/test_comprehensive_check_v2.py"):
        src = pathlib.Path(rel).read_text()
        assert "pytest.mark.skip" in src and "empty placeholder" in src, rel
    for rel in ("tests/test_dbservice_init.py",
                "tests/test_order_db_connection.py",
                "tests/test_order_db_file.py",
                "tests/test_level2_sync.py",
                "tests/test_create_order_tables.py"):
        src = pathlib.Path(rel).read_text()
        assert "test_script_module_imports_without_side_effects" in src, rel
        assert "pytest.skip" in src, rel


def test_return_type_subset_has_real_asserts():
    # The 7-function subset converted in this batch: failure paths
    # raise instead of returning False (which pytest counted as pass).
    for rel in ("tests/test_account_improvements.py",
                "tests/test_account_improvements_simple.py",
                "tests/test_account_persistence.py"):
        src = pathlib.Path(rel).read_text()
        assert "return False" not in src, rel
        assert "return True" not in src, rel
        assert "assert" in src, rel
    src = pathlib.Path("tests/test_backtest_ui_quick.py").read_text()
    assert "assert failed == 0" in src
