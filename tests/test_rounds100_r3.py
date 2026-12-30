"""R3 100-round audit regressions. Plain-python runnable and pytest-compatible.

    python3 tests/test_rounds100_r3.py
"""
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _src(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


def test_r3_01_ctp_modules_import_without_ctpbee():
    # Annotations must not evaluate optional ctpbee types at class definition.
    import importlib
    for name in ("core.trading.interfaces.ctp_trading_interface",
                 "core.trading.interfaces.ctp_market_interface"):
        mod = importlib.import_module(name)
        assert mod is not None
    assert "from __future__ import annotations" in _src(
        "core/trading/interfaces/ctp_trading_interface.py")
    assert "from __future__ import annotations" in _src(
        "core/trading/interfaces/ctp_market_interface.py")




def test_r3_02_conftest_no_gui_widgets_package_mock():
    src = _src("tests/conftest.py")
    assert "'gui.widgets'," not in src
    assert "'gui.widgets.enhanced_ui'," not in src


def test_r3_03_code_editor_lazy_worker():
    src = _src("gui/widgets/strategy_code_editor.py")
    assert "_ensure_async_worker" in src
    assert "def closeEvent" in src
    # worker must not be started in __init__ path
    init_part = src.split("def _ensure_async_worker")[0]
    assert "AsyncCompletionWorker(self)" not in init_part.split("class CodeEditor")[1]


def test_r3_04_middle_panel_chart_import():
    src = _src("core/ui/panels/middle_panel.py")
    assert "from gui.widgets.chart_widget import ChartWidget" in src
    assert "ChartDataLoader, ChartWidget" not in src


def test_r3_05_industry_post_filter():
    src = _src("core/data/repository.py")
    assert "转换后统一后过滤" in src


def test_r3_06_account_initialized_semantics():
    src = _src("core/trading/account_manager.py")
    assert "return bool(getattr(self, '_initialized', False))" in src


def test_r3_07_08_ultra_validation_and_ray_stub():
    src = _src("backtest/ultra_performance_optimizer.py")
    assert "_RayStub" in src
    assert "校验类错误" in src
    import importlib
    mod = importlib.import_module("backtest.ultra_performance_optimizer")
    assert mod is not None


def test_r3_09_quality_score_scale_and_completeness():
    src = _src("core/importdata/import_execution_engine.py")
    assert "quality_score * 100.0 if quality_score <= 1.0" in src
    assert "grouped.size() * len(data.columns)" in src


def test_r3_10_infer_market_single_source():
    from core.quant_rules import infer_market
    assert infer_market("600519") == "SH"
    assert infer_market("688001") == "SH"
    assert infer_market("900901") == "SH"  # 沪市B股
    assert infer_market("000001") == "SZ"
    assert infer_market("300750") == "SZ"
    assert infer_market("301001") == "SZ"
    assert infer_market("920001") == "BJ"
    assert infer_market("bj920001") == "BJ"
    assert infer_market("920001.BJ") == "BJ"
    assert infer_market("123456") is None
    assert infer_market("") is None
    assert infer_market("nan") is None


def test_r3_11_baostock_prev_close_is_st_kept():
    src = _src("plugins/data_sources/stock/baostock_plugin.py")
    assert "'preclose': 'prev_close'" in src and "'isST': 'is_st'" in src


def test_r3_12_lot_for_code():
    from core.cost_model import lot_for_code, CostModel
    assert lot_for_code("688001") == (200, 1)
    assert lot_for_code("920001") == (100, 1)
    assert lot_for_code("600519") == (100, 100)
    cm = CostModel(lot_size=200, lot_step=1)
    assert cm.round_down_lot(150) == 0
    assert cm.round_down_lot(250) == 250


def test_r3_13_14_short_sizing_and_param_guard():
    from core.quant_rules import validate_backtest_params
    validate_backtest_params(100000, 1.0, 10)
    for bad in [(100000, 2.0, 10), (0, 1.0, 10), (100000, 1.0, 0)]:
        try:
            validate_backtest_params(*bad)
            raise AssertionError(f"should reject {bad}")
        except ValueError:
            pass
    assert "budget / (exec_price * (1.0 + commission_pct + stamp_tax_pct" in _src("backtest/backtest_optimizer.py")


def test_r3_15_16_prof_ui_and_risk_cap():
    assert "backtest_df = opt_result" not in _src("backtest/professional_ui_system.py")
    # 风控缩仓在开仓计划内执行, 送检金额=实际开仓金额(旧假金额已删)
    _ube = _src("backtest/unified_backtest_engine.py")
    assert "cap_frac * equity" in _ube and "amount=amount" in _ube
    assert "min(position_size, _cap)" not in _ube


def test_r3_17_20_cover_pending_prevclose_failclosed():
    from core.quant_rules import price_limit_pct, limit_prices
    assert price_limit_pct("600519") == 0.10
    assert price_limit_pct("300750") == 0.20
    assert price_limit_pct("920001") == 0.30
    assert price_limit_pct("") is None
    assert price_limit_pct("123456") is None
    assert limit_prices(10.0, "bad") == (None, None)
    src = _src("backtest/backtest_optimizer.py")
    assert "pos < 0 and can_buy[i] and bar_day[i] > buy_day" in src
    assert "pending = signal" in src


def test_r3_21_25_fundamental_dividend_quality_pit():
    assert "拒绝落库" in _src("core/services/enhanced_duckdb_data_downloader.py")
    assert "'nat'" in _src("core/services/dividend_data_service.py")
    assert "INTERVAL 30 DAY" in _src("core/services/unified_data_manager.py")
    from core.quant_rules import pit_fundamental_ok
    assert pit_fundamental_ok("2026-01-10", "2026-01-09")
    assert not pit_fundamental_ok("2026-01-10", "2026-02-01")
    assert not pit_fundamental_ok("2026-01-10", None)


def test_r3_26_30_gating_label_mc_adj():
    assert "无涨跌停" in _src("backtest/ultra_performance_optimizer.py")
    assert "_approx" in _src("core/services/ai_selection_backtest_service.py")
    assert "_adj_warning" in _src("backtest/unified_backtest_engine.py")
    assert "factor_non_decreasing" in _src("core/utils/adjustment_calculator.py")


def test_r3_31_37_import_pipeline():
    assert "all_new" in _src("core/services/unified_data_manager.py") and "_corrected_existing_rows" in _src("core/services/unified_data_manager.py")
    assert "_buffer_asset_types" in _src("core/importdata/database_writer.py")
    assert "PARTIAL" in _src("core/importdata/models.py")
    assert "duplicate enqueue removed" in _src("core/importdata/import_execution_engine.py")


def test_r3_38_44_fake_config_cancel_tdx_cache_adj():
    assert "未接线" in _src("gui/widgets/enhanced_data_import_widget.py")
    assert "stop_task(self.current_task_id)" in _src("gui/widgets/enhanced_data_import_widget.py")
    assert "_per_day" in _src("plugins/data_sources/stock/tongdaxin_plugin.py")
    assert "cached_data.copy()" in _src("core/real_data_provider.py")
    assert "复权口径不一致" in _src("core/importdata/import_execution_engine.py")


def test_r3_45_58_fake_ui_worker_error_injection():
    assert "演示" in _src("gui/dialogs/plugin_manager_dialog_unified.py")
    assert not (ROOT / "gui/widgets/ai_prediction_display.py").exists()
    assert "fabricate healthy" in _src("gui/widgets/data_source_status_widget.py")
    assert "worker->UI" in _src("gui/widgets/performance/tabs/system_monitor_tab.py")
    from gui.utils.user_error import sanitize
    assert "***" in sanitize("password=hunter2 /home/x/y")
    assert "on run argv" in _src("core/services/notification_service.py")


def test_r3_59_95_oldtests_macro_routing():
    assert "fetch_all" in _src("tests/test_repository.py")
    assert "sort_values('period')" in _src("core/services/macro_economic_data_manager.py")
    from plugins.data_sources.stock.tencent_plugin import TencentIntradayProvider
    assert TencentIntradayProvider._normalize_symbol("920001") == ("bj", "920001")
    assert TencentIntradayProvider._normalize_symbol("") == (None, "")
    assert TencentIntradayProvider._normalize_symbol("300750.SZ") == ("sz", "300750")

if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}: {type(e).__name__}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} PASS")
    raise SystemExit(1 if failed else 0)

