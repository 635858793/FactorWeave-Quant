"""Rounds-100 UI / fake-data regression checks (static, plain-runnable).

Run: python3 tests/test_rounds100_ui.py   (also pytest-compatible)
No Qt import: asserts fabricated data / fake-success strings are gone and
the honest empty-state / disabled markers are present.
"""
import ast
import collections
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]


def read(rel):
    return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")


def assert_absent(rel, *needles):
    text = read(rel)
    for n in needles:
        assert n not in text, f"{rel} still contains fake marker: {n!r}"


def assert_present(rel, *needles):
    text = read(rel)
    for n in needles:
        assert n in text, f"{rel} missing honest marker: {n!r}"


def test_u1_fundamental_no_fabrication():
    rel = "gui/widgets/enhanced_ui/fundamental_analysis_tab.py"
    assert_absent(rel, "中信证券", "'overall_score': 75", "'investment_advice': '买入'",
                  "模拟数据填充", "模拟评级数据", "模拟综合分析")
    assert_present(rel, "数据不足，未生成建议", "暂无真实财务数据")


def test_u2_portfolio_empty_and_weight():
    rel = "gui/dialogs/portfolio_dialog.py"
    assert_absent(rel, "模拟加载组合数据", "模拟性能数据", "组合已保存", '"平安银行"')
    assert_present(rel, "未接入后端", "权重分母须为全部持仓市值")


def test_u3_llm_no_cross_provider_key():
    rel = "gui/dialogs/llm_config_dialog.py"
    assert_present(rel, "_clear_secret_fields", "测试不落盘", "_apply_config_to_form")
    # set_config only in save path (once)
    assert read(rel).count("set_config(config)") == 1


def test_u4_chart_renderer_only_own_slots():
    rel = "gui/widgets/chart_widget.py"
    assert_absent(rel, "renderer.blockSignals", "renderer.disconnect()")
    assert_present(rel, "只断本实例槽")


def test_u5_batch_selection_no_terminate():
    rel = "gui/widgets/enhanced_data_import_widget.py"
    assert_absent(rel, ".terminate()")
    assert_present(rel, "request_cancel", "协作取消")


def test_u6_u7_u8_fake_dialogs_disabled():
    assert_absent("gui/dialogs/indicator_market_dialog.py", "安装成功", "上传成功", "模拟安装")
    assert_present("gui/dialogs/indicator_market_dialog.py", "演示数据")
    assert_absent("gui/dialogs/version_manager_dialog.py", "使用模拟数据", "模拟创建")
    assert_present("gui/dialogs/version_manager_dialog.py", "版本管理后端不可用")
    assert_absent("gui/dialogs/cloud_api_dialog.py", "节点注册成功", "模拟注册", "api.factorweave.com")
    assert_present("gui/dialogs/cloud_api_dialog.py", "整页禁用")


def test_u9_simplified_import_no_fake_completion():
    rel = "gui/workflows/simplified_import_workflow.py"
    assert_absent(rel, "1,234 条", "优秀 (98.5%)", "数据导入成功完成", "预设配置已保存")
    assert_present(rel, "import_succeeded", "未执行导入")


def test_u10_u27_settings_honest():
    rel = "gui/dialogs/settings_dialog.py"
    assert_present(rel, "配置服务未接入", "_previewed_theme", "回滚主题预览", "仅保存")


def test_u11_ai_no_fabricated_metrics():
    rel = "gui/widgets/ai_features_control_panel.py"
    assert_absent(rel, "0.75", "timedelta(days=1)", "执行时间预测器")
    assert_present(rel, "准确率未知", "不按模型重复累加", "master_enabled", "_retrain_state")


def test_u12_history_no_sample():
    rel = "gui/dialogs/history_data_dialog.py"
    assert_absent(rel, "sample_stocks", "模拟导入过程", "模拟数据更新")
    assert_present(rel, "查询未执行", "get_kline_data")


def test_u13_u14_start_import_unified_uuid():
    rel = "gui/widgets/enhanced_data_import_widget.py"
    assert_absent(rel, "task_{int(datetime.now().timestamp())}")
    assert_present(rel, "_get_current_ui_config()", "uuid4", "_set_start_buttons_enabled",
                   "download_mode=cfg.get", "gap_threshold=cfg.get")


def test_u19_u21_u36_enhanced():
    rel = "gui/widgets/enhanced_data_import_widget.py"
    assert_absent(rel, "theme_changed.disconnect()", 'strftime("H:M:S")')
    assert_present(rel, "theme_changed.disconnect(self._on_theme_changed)",
                   'strftime("%H:%M:%S")', "先停后删", "保留最近 1000 行")


def test_u25_u26_chart_queue_and_debounce():
    assert_present("gui/widgets/chart_widget.py", "_pattern_render_timer", "QTimer(self)",
                   "def update(self, *args")
    assert_present("gui/widgets/chart_mixins/base_mixin.py", "_process_update_queue")
    assert_absent("gui/widgets/chart_widget.py", "_pattern_render_timer = QTimer.singleShot")


def test_u28_base_dialog_center_once():
    assert_present("gui/dialogs/base_dialog.py", "_centered_once", "_geometry_restored")


def test_u31_preferences_whitelist_atomic():
    rel = "gui/personalization/user_preferences_manager.py"
    assert_present(rel, "白名单过滤", "os.replace", ".tmp")


def test_u32_no_duplicate_methods():
    targets = [
        "gui/widgets/enhanced_data_import_widget.py",
        "gui/widgets/enhanced_ui/smart_recommendation_panel.py",
        "gui/widgets/performance/tabs/system_monitor_tab.py",
    ]
    for rel in targets:
        tree = ast.parse(read(rel))
        for cls in ast.walk(tree):
            if isinstance(cls, ast.ClassDef):
                names = [x.name for x in cls.body
                         if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef))]
                dup = [n for n, c in collections.Counter(names).items() if c > 1]
                assert not dup, f"{rel} {cls.name} duplicate methods {dup}"


def test_u33_currency_static_labelled():
    rel = "gui/tools/currency_converter.py"
    assert_absent(rel, "实时汇率", "汇率已更新到最新数据")
    assert_present(rel, "静态示例汇率（非实时")


def test_u42_qtimer_has_parent():
    offenders = []
    for p in (ROOT / "gui").rglob("*.py"):
        if "QTimer()" in p.read_text(encoding="utf-8", errors="ignore"):
            offenders.append(str(p.relative_to(ROOT)))
    assert not offenders, f"QTimer() without parent: {offenders}"


if __name__ == "__main__":
    tests = [(k, v) for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    for name, fn in tests:
        fn()
        print(f"PASS {name}")
    print(f"{len(tests)}/{len(tests)} passed")
