# -*- coding: utf-8 -*-
"""collect_all_metrics / evaluate_strategy_performance 冒烟真断言。

旧版是模块级打印脚本 (0 个 test_, 收集时执行、无断言)。
"""
import pandas as pd

from core.performance.unified_monitor import UnifiedPerformanceMonitor


# 批次6棘轮: 本文件已清 return 型假通过, 回归即 error
import pytest as _pytest
pytestmark = _pytest.mark.filterwarnings(
    'error::pytest.PytestReturnNotNoneWarning')

def test_collect_all_metrics_returns_dict():
    monitor = UnifiedPerformanceMonitor()
    metrics = monitor.collect_all_metrics()
    assert isinstance(metrics, dict)
    assert metrics, 'collect_all_metrics returned empty'


def test_evaluate_strategy_performance_empty_data():
    monitor = UnifiedPerformanceMonitor()
    result = monitor.evaluate_strategy_performance(
        pd.Series(dtype=float), None)
    # 空数据如实返回 {} (不编造指标)
    assert result == {}
    nonempty = monitor.evaluate_strategy_performance(
        pd.Series([0.01, -0.02, 0.03, 0.005]), None)
    assert isinstance(nonempty, dict) and nonempty
