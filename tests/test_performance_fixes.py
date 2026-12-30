"""性能监控回归 (1000轮2批次1 真断言改造, 按现行 API)。"""
import time

import pandas as pd


def test_unified_monitor():
    from core.performance.unified_monitor import UnifiedPerformanceMonitor
    monitor = UnifiedPerformanceMonitor()
    metrics = monitor.collect_all_metrics()
    assert isinstance(metrics, dict)
    # 无收益数据不编造策略指标
    assert monitor.evaluate_strategy_performance(pd.Series(dtype=float)) == {}
    out = monitor.evaluate_strategy_performance(
        pd.Series([0.01, -0.005, 0.02, 0.0, 0.015]))
    assert isinstance(out, dict) and out


def test_app_metrics_service():
    from core.metrics.app_metrics_service import ApplicationMetricsService
    service = ApplicationMetricsService()

    @service.measure("test_operation")
    def test_func():
        return "test"

    assert test_func() == "test"


def test_timer_consistency():
    start = time.perf_counter()
    time.sleep(0.01)
    elapsed = time.perf_counter() - start
    assert 0.005 <= elapsed < 1.0
