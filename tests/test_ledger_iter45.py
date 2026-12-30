"""迭代45: 取消未确认不落终态、终态不被取消覆盖、冷启动/健康地板。"""
from concurrent.futures import Future
from types import SimpleNamespace


def test_import_stop_running_cancelling_not_terminal():
    from core.importdata.import_execution_engine import DataImportExecutionEngine as ImportExecutionEngine
    from core.importdata.models import TaskExecutionStatus, TaskExecutionResult
    eng = ImportExecutionEngine.__new__(ImportExecutionEngine)
    import threading
    eng._task_lock = threading.Lock()
    fut = Future()
    fut.set_running_or_notify_cancel()
    result = TaskExecutionResult(task_id="t1", status=TaskExecutionStatus.RUNNING)
    eng._running_tasks = {"t1": fut}
    eng._task_results = {"t1": result}
    assert eng.stop_task("t1") is True
    assert result.status == TaskExecutionStatus.CANCELLING  # 未确认非终态


def test_async_cancel_completed_not_overwritten():
    from core.async_management.enhanced_async_manager import EnhancedAsyncManager, TaskStatus
    mgr = EnhancedAsyncManager.__new__(EnhancedAsyncManager)
    task = SimpleNamespace(status=TaskStatus.COMPLETED, metadata=SimpleNamespace(name="x"))
    mgr.active_tasks = {"a1": task}
    mgr.task_futures = {}
    mgr.stats = {"tasks_cancelled": 0}
    assert mgr.cancel_task("a1") is False
    assert task.status == TaskStatus.COMPLETED
    assert mgr.stats["tasks_cancelled"] == 0


def test_data_missing_pending_cancel_and_running_cancelling():
    from core.ui_integration.data_missing_manager import DataMissingManager
    mgr = DataMissingManager.__new__(DataMissingManager)
    t1 = SimpleNamespace(status="pending", _future=None)
    t2 = SimpleNamespace(status="running", _future=Future())
    t2._future.set_running_or_notify_cancel()
    mgr.download_tasks = {"p": t1, "r": t2}
    assert mgr.cancel_download_task("p") is True and t1.status == "cancelled"
    assert mgr.cancel_download_task("r") is True and t2.status == "cancelling"


def test_router_health_all_failed_capped():
    from core.data_source_router import DataSourceRouter, DataSourceMetrics
    from core.data_source_router import CircuitBreakerState
    r = DataSourceRouter.__new__(DataSourceRouter)
    m = DataSourceMetrics(total_requests=10, successful_requests=0,
                          failed_requests=10, avg_response_time_ms=0.0)
    r.metrics = {"s": m}
    r.circuit_breakers = {"s": SimpleNamespace(state=CircuitBreakerState.CLOSED)}
    r._update_health_score("s")
    assert m.health_score <= 0.1


def test_smart_cold_start_zero_not_neutral():
    import inspect
    from core.services import smart_recommendation_engine as m
    src = inspect.getsource(m.SmartRecommendationEngine._generate_popular_recommendations) \
        if hasattr(m.SmartRecommendationEngine, "_generate_popular_recommendations") else ""
    # 行为: 直接构造引擎最小状态跑热门推荐
    eng = m.SmartRecommendationEngine.__new__(m.SmartRecommendationEngine)
    from datetime import datetime
    item = SimpleNamespace(view_count=0, like_count=0, share_count=0,
                           created_at=datetime.now(), item_type="stock",
                           item_id="i1", title="t", description="d", metadata={})
    eng.content_items = {"i1": item}
    import asyncio
    recs = asyncio.run(eng._generate_popular_recommendations("u1", None, 5))
    assert recs and recs[0].score == 0.0
    assert recs[0].metadata.get("cold_start") is True


def test_risk_alert_missing_not_fabricated():
    from core.risk_alert import RiskAlertSystem
    sys_ = RiskAlertSystem()
    alerts = sys_.check_risk_alerts({"system_risk": {"cpu_usage": 0.5}})
    assert alerts == []  # 缺失不假阳性 sharpe
    assert sys_.last_unknown_count >= 5


def test_enhanced_risk_generate_preserves_alerts_on_error():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    mon = EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    mon.last_monitor_error = None
    def boom(metrics, predictions):
        raise RuntimeError("trend boom")
    mon._create_trend_alerts = boom
    alerts = mon._generate_intelligent_alerts([], {}, [])
    assert len(alerts) == 1 and "未评估" in alerts[0].title
    assert mon.last_monitor_error
