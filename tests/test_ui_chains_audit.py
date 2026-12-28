"""UI PyQt chain audit guards (2026-12-27). Plain-python runnable:

    QT_QPA_PLATFORM=offscreen python3 tests/test_ui_chains_audit.py

Also pytest-compatible. GUI modules are loaded by file path so the
tests/conftest.py gui.widgets mocks do not block real instantiation;
loguru is stubbed only when absent. Source-level assertions cover chains
whose widgets need heavy deps (backtest/trading/coordinator).
"""
import importlib.util
import os
import pathlib
import sys
import types

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    import loguru  # noqa: F401
except ImportError:
    _m = types.ModuleType("loguru")

    class _L:
        def __getattr__(self, _n):
            return lambda *a, **k: None

        def bind(self, *a, **k):
            return self

        def opt(self, *a, **k):
            return self

    _m.logger = _L()
    sys.modules["loguru"] = _m

from core.cost_model import DEFAULT_COST_MODEL as CM  # noqa: E402


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _src(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


_APP = None


def _app():
    global _APP  # keep a reference: a GC'd QApplication aborts widget creation
    from PyQt5.QtWidgets import QApplication
    if _APP is None:
        _APP = QApplication.instance() or QApplication([])
    return _APP


# ---- source-level chain guards (heavy-dep widgets) ----

def test_no_stale_commission_defaults_in_gui():
    for rel in ("gui/widgets/backtest_widget.py", "gui/widgets/trading_widget.py",
                "gui/backtest_ui_launcher.py"):
        s = _src(rel)
        assert "commission_pct=params.get('commission_pct', 0.001)" not in s, rel
        assert "commission_rate', 0.001" not in s, rel
        assert "'commission_pct': 0.001" not in s, rel
        assert "0.00025" in s, rel  # CostModel 万2.5


def test_backtest_params_collect_slippage_and_percent_risk():
    s = _src("gui/widgets/backtest_widget.py")
    assert "'slippage_pct': (self.parent_widget.slippage.value() / 100" in s
    assert "self.commission_pct.setDecimals(3)" in s
    assert "self.commission_pct.setValue(0.025)" in s
    assert "self.max_drawdown_limit.setValue(20.0)" in s  # percent display
    assert "max_drawdown_limit.value() / 100" in s
    assert "_sync_date(self.control_panel.start_date, self.start_date)" in s


def test_toolbar_delegates_and_no_placeholder_save():
    s = _src("gui/tool_bar.py")
    assert "from gui.dialogs.calculator_dialog import CalculatorDialog" in s
    assert "from gui.dialogs.converter_dialog import ConverterDialog" in s
    assert "占位导出内容" not in s
    assert "'pandas' in dir()" not in s


def test_coordinator_injects_toolbar_receivers():
    s = _src("core/coordinators/main_window_coordinator.py")
    assert "main_window.show_settings = self._on_settings" in s
    assert "main_window.on_zoom_changed = self.on_zoom_changed" in s
    assert "def on_zoom_changed" in s
    assert "def set_zoom_level" in _src("gui/widgets/chart_mixins/zoom_mixin.py")


def test_price_sentinel_zero_not_clamped():
    # 0 = 无止损/未输入限价; min 0.01 钳位会使每单恒带 stop_price=0.01
    assert "stop_price_spin.setRange(0.0," in _src(
        "gui/dialogs/order_management_dialog.py")
    assert "price_spin.setRange(0.0," in _src("gui/widgets/trading_panel.py")


def test_menu_dead_action_not_silent():
    s = _src("gui/menu_bar.py")
    assert "action.triggered.connect(lambda: None)" not in s
    assert "菜单动作无处理方法已禁用" in s


# ---- real GUI instantiation (offscreen) ----

def test_commission_calculator_defaults_match_cost_model():
    _app()
    mod = _load("commission_calculator_audit", "gui/tools/commission_calculator.py")
    w = mod.CommissionCalculator()
    # percent units, not clamped: 万2.5 / 0.05% / 万0.1
    assert abs(w.commission_rate.value() - CM.commission_pct * 100) < 1e-9
    assert abs(w.stamp_tax_rate.value() - CM.stamp_tax_pct * 100) < 1e-9
    assert abs(w.transfer_fee_rate.value() - CM.transfer_fee_pct * 100) < 1e-9
    # default 10元 x 1000股 buy: commission max(2.5,5)=5, stamp 0, transfer 0.10
    assert w.commission_result.text() == "5.00 元", w.commission_result.text()
    assert w.stamp_tax_result.text() == "0.00 元"
    assert w.transfer_fee_result.text() == "0.10 元"
    w.trade_type.setCurrentText("卖出")  # auto-recalc: stamp 10000*0.05%=5
    assert w.stamp_tax_result.text() == "5.00 元", w.stamp_tax_result.text()
    w.close()


def test_adaptive_pool_threshold_percent_roundtrip():
    _app()
    for rel in ("gui/widgets/adaptive_pool_config_widget.py",
                "gui/widgets/adaptive_pool_config_widget_v2.py"):
        mod = _load("adaptive_audit_" + pathlib.Path(rel).stem, rel)
        w = mod.AdaptivePoolConfigWidget()
        assert w.scale_up_threshold_spin.value() == 80, rel
        assert w.scale_down_threshold_spin.value() == 30, rel
        assert w.overflow_threshold_spin.value() == 50, rel
        # load path: fraction 0.8 -> *100 must not clamp
        w.scale_up_threshold_spin.setValue(0.8 * 100)
        assert w.scale_up_threshold_spin.value() == 80, rel
        assert w.scale_up_threshold_spin.value() / 100 == 0.8, rel
        w.close()


def test_command_palette_duplicate_names_kept():
    _app()
    mod = _load("palette_audit", "gui/widgets/command_palette.py")
    p = mod.CommandPalette()
    hits = []
    p.register("数据 / 导出", lambda: hits.append(1))
    p.register("数据 / 导出", lambda: hits.append(2))
    assert len(p._actions) == 2
    p.close()


def test_task_center_clamp_and_buttons():
    _app()
    mod = _load("task_audit", "gui/widgets/task_center_panel.py")
    w = mod.TaskCenterPanel()
    w.upsert("a", "下载", 150, "运行")
    w.upsert("b", "回测", 33.333, "完成", detail="x")
    assert w.tree.topLevelItem(0).text(2) == "100%"
    assert w.tree.topLevelItem(1).text(2) == "33%"
    got = []
    w.cancel_requested.connect(got.append)
    w.tree.setCurrentItem(w.tree.topLevelItem(0))
    w.cancel_btn.click()
    assert got == ["a"], got
    w.clear_finished()
    assert w.tree.topLevelItemCount() == 1
    w.close()


def test_calculator_rejects_exponent_bomb():
    _app()
    # calculator_dialog imports .base_dialog relatively; load via package if
    # available, else source guard only (conftest mocks do not cover dialogs).
    try:
        from gui.dialogs.calculator_dialog import CalculatorDialog
    except Exception:
        assert "'**' in expression" in _src("gui/dialogs/calculator_dialog.py")
        return
    w = CalculatorDialog()
    for expr, want in [("1+2*3", "7"), ("9**9", "非法输入"), ("", "非法输入")]:
        w.display.setText(expr)
        w.calculator_button_clicked("=")
        assert w.display.text() == want, (expr, w.display.text())
    w.close()


def test_toolbar_fallback_is_none_not_crash():
    _app()
    s = _src("gui/tool_bar.py")
    assert "return None" in s.split("def _get_fallback_content")[1][:400]


if __name__ == "__main__":
    fns = [(n, f) for n, f in sorted(globals().items())
           if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in fns:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}: {e!r}")
    print(f"{len(fns) - failed}/{len(fns)} PASS")
    sys.exit(1 if failed else 0)
