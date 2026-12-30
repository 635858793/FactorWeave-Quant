"""迭代44: 回测/优化取消终态不被覆盖、运行中 cancelling 未确认。"""
import asyncio
from types import SimpleNamespace


def _svc():
    from core.services.strategy_service import StrategyService
    return StrategyService.__new__(StrategyService)


def _bt_task(svc, tid="bt1"):
    from core.services.strategy_service import BacktestTask, BacktestStatus
    t = BacktestTask.__new__(BacktestTask)
    t.task_id = tid
    t.strategy_config = SimpleNamespace(strategy_id="s1", plugin_type="x", parameters={})
    t.market_data = None
    t.context = SimpleNamespace(symbol="600519")
    t.status = BacktestStatus.RUNNING
    t.progress = 0.0
    t.result = None
    t.error_message = None
    t.started_at = None
    t.completed_at = None
    t.cancel_requested = False
    svc._backtest_tasks = {tid: t}
    svc._running_backtests = {}
    return t


def test_cancel_backtest_terminal_false():
    from core.services.strategy_service import BacktestStatus
    svc = _svc(); t = _bt_task(svc)
    t.status = BacktestStatus.COMPLETED
    assert svc.cancel_backtest("bt1") is False
    assert t.status == BacktestStatus.COMPLETED
    assert svc.cancel_backtest("nope") is False


def test_cancel_backtest_pending_confirmed():
    from core.services.strategy_service import BacktestStatus
    svc = _svc(); t = _bt_task(svc)
    t.status = BacktestStatus.PENDING
    assert svc.cancel_backtest("bt1") is True
    assert t.status == BacktestStatus.CANCELLED and t.cancel_requested
    assert svc.cancel_backtest("bt1") is False  # 终态不重复报成功


def test_cancel_backtest_running_cancelling_then_terminal():
    from core.services.strategy_service import BacktestStatus
    svc = _svc(); t = _bt_task(svc)

    async def run():
        async def slow():
            await asyncio.sleep(30)
        task = asyncio.create_task(slow())
        svc._running_backtests["bt1"] = task
        assert svc.cancel_backtest("bt1") is True
        # 未确认: 不是 CANCELLED
        assert t.status == BacktestStatus.CANCELLING
        try:
            await task
        except asyncio.CancelledError:
            pass
        # 执行体确认路径: cancel_requested 时 _execute 直接落 CANCELLED
        await svc._execute_backtest("bt1")
        assert t.status == BacktestStatus.CANCELLED
    asyncio.run(run())


def test_execute_backtest_cancel_requested_discards():
    from core.services.strategy_service import BacktestStatus
    svc = _svc(); t = _bt_task(svc)
    t.cancel_requested = True
    asyncio.run(svc._execute_backtest("bt1"))
    assert t.status == BacktestStatus.CANCELLED and t.result is None


def test_cancel_optimization_terminal_and_pending():
    from core.services.strategy_service import OptimizationTask, OptimizationStatus
    svc = _svc()
    t = OptimizationTask.__new__(OptimizationTask)
    t.task_id = "op1"; t.status = OptimizationStatus.COMPLETED
    t.cancel_requested = False; t.completed_at = None
    svc._optimization_tasks = {"op1": t}; svc._running_optimizations = {}
    assert svc.cancel_optimization("op1") is False
    t.status = OptimizationStatus.PENDING
    assert svc.cancel_optimization("op1") is True
    assert t.status == OptimizationStatus.CANCELLED
    assert svc.cancel_optimization("op1") is False


def test_cancel_result_unconfirmed_downgraded_pending():
    from core.trading.trading_types import ExecutionResult, ExecutionStatus
    r = ExecutionResult(order_id="o1", status=ExecutionStatus.SUCCESS,
                        message="订单取消成功",
                        details={"operation": "cancel"})
    assert r.status == ExecutionStatus.PENDING
    assert r.details["cancel_confirmed"] is False
    r2 = ExecutionResult(order_id="o1", status=ExecutionStatus.SUCCESS,
                         details={"operation": "cancel", "cancel_confirmed": True})
    assert r2.status == ExecutionStatus.SUCCESS


def test_import_success_setter_no_side_effect():
    from core.importdata.models import TaskExecutionResult, TaskExecutionStatus
    r = TaskExecutionResult.__new__(TaskExecutionResult)
    r.status = TaskExecutionStatus.PARTIAL
    r.failed_records = 3
    r.success = False
    assert r.status == TaskExecutionStatus.PARTIAL and r.failed_records == 3
    r.success = True
    assert r.status == TaskExecutionStatus.PARTIAL and r.failed_records == 3
    assert r.success is False


def test_data_missing_no_fake_download_or_availability():
    from core.ui_integration.data_missing_manager import DataMissingManager
    m = DataMissingManager.__new__(DataMissingManager)
    assert m.get_plugin_availability() == {}


def test_maintenance_archive_not_completed():
    from core.database_maintenance_engine import (
        DatabaseMaintenanceEngine, MaintenanceTask, MaintenanceTaskType,
        MaintenanceStatus)
    eng = DatabaseMaintenanceEngine.__new__(DatabaseMaintenanceEngine)
    import threading
    eng.executor = None
    eng._engine_lock = threading.Lock()
    eng._maintenance_history = []
    eng._max_history_size = 10
    task = MaintenanceTask.__new__(MaintenanceTask)
    task.task_id = "t1"; task.task_type = MaintenanceTaskType.ARCHIVE
    task.status = MaintenanceStatus.PENDING; task.progress = 0.0
    task.result = None; task.error_message = None
    task.started_at = None; task.completed_at = None
    eng._execute_task_internal(task)
    assert task.status == MaintenanceStatus.FAILED


def test_neutral_scores_removed():
    import math
    import numpy as np
    from analysis.pattern_base import calculate_rsi
    assert math.isnan(calculate_rsi(np.array([1.0, 2.0])))


def test_fallback_selection_degraded_marked():
    from types import SimpleNamespace
    from core.ai.intelligent_selection.intelligent_selector import IntelligentModelSelector
    sel = IntelligentModelSelector.__new__(IntelligentModelSelector)
    sel.market_detector = SimpleNamespace(
        _get_default_market_state=lambda: SimpleNamespace())
    req = SimpleNamespace(available_models=["m1"])
    r = sel._get_fallback_result(req)
    assert r.selected_models[0].degraded is True
    assert r.selected_models[0].selection_mode == "fallback"
    assert r.selected_models[0].weight == 1.0
