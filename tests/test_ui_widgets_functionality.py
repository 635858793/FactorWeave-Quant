"""UI widget 存活回归 (1000轮2批次1 真断言改造)。

dynamic_risk/health/performance 三个 widget 已在死代码清理中删除,
旧测试 import 必失败却 return False 假通过。现断言: 已删模块确实
不存在、保留的 feature_control 真实可导入、协调器不再引用已删 widget。
"""
import importlib
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.mark.parametrize("mod", [
    "gui.widgets.dynamic_risk_adjustment_widget",
    "gui.widgets.health_monitor_widget",
    "gui.widgets.performance_monitor_widget",
])
def test_deleted_widgets_stay_deleted(mod):
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(mod)


def test_feature_control_widget_importable():
    mod = importlib.import_module("gui.widgets.feature_control_widget")
    assert hasattr(mod, "FeatureControlWidget")


def test_coordinator_no_deleted_widget_refs():
    src = open(os.path.join(
        ROOT, "core/coordinators/main_window_coordinator.py"),
        encoding="utf-8").read()
    assert "health_monitor_widget" not in src
    assert "performance_monitor_widget" not in src
    assert "dynamic_risk_adjustment_widget" not in src
