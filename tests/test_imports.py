# -*- coding: utf-8 -*-
"""导入冒烟 (批次7: 此前脚本式 print 且吞异常, pytest 零收集)。"""
import pytest

pytestmark = pytest.mark.filterwarnings(
    "error::pytest.PytestReturnNotNoneWarning")


def test_unified_performance_monitor_import_and_metrics():
    from core.performance.unified_monitor import UnifiedPerformanceMonitor
    monitor = UnifiedPerformanceMonitor()
    metrics = monitor.collect_all_metrics()
    assert isinstance(metrics, dict) and len(metrics) > 0


def test_application_metrics_service_import():
    from core.metrics.app_metrics_service import ApplicationMetricsService
    assert ApplicationMetricsService() is not None
