"""iter217 B路8项回归:strict_bool半构造/spin量纲/严格JSON配置链/
区间统计schema/形态index=0/AI别名0/身份别名互核/图表队列判满。"""
import json
import os
import sys
import types
from collections import deque
from dataclasses import asdict
from types import SimpleNamespace

import pandas as pd
import pytest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')


@pytest.fixture(scope='session')
def qapp():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


# 1 strict_bool:setChecked 字符串不再 TypeError 半构造
def test_01_validation_dialog_string_bool(qapp):
    from PyQt5.QtWidgets import QPushButton
    from gui.dialogs.order_management_dialog import ValidationSettingsDialog
    validator = SimpleNamespace(_config={
        'validate_trading_time': 'true',
        'validate_order_value': 'false',
        'validate_funds': 'yes',      # 歧义 fail-closed -> False
        'validate_position': 1,
        'min_order_quantity': 100, 'max_order_quantity': 1000000,
        'min_order_price': 0.01, 'max_order_price': 1000000.0,
    })
    dlg = ValidationSettingsDialog(validator)
    assert dlg.validate_trading_time_checkbox.isChecked() is True
    assert dlg.validate_order_value_checkbox.isChecked() is False
    assert dlg.validate_funds_checkbox.isChecked() is False
    assert dlg.validate_position_checkbox.isChecked() is True
    # 构造完整:保存/取消按钮都在(此前 TypeError 后半构造缺失)
    texts = [b.text() for b in dlg.findChildren(QPushButton)]
    assert '保存' in texts and '取消' in texts
    # 合法 bool 不误杀
    validator._config.update(validate_trading_time=False,
                             validate_order_value=True)
    dlg2 = ValidationSettingsDialog(validator)
    assert dlg2.validate_trading_time_checkbox.isChecked() is False
    assert dlg2.validate_order_value_checkbox.isChecked() is True


def test_01_settings_mixed_precision_string_bool(qapp):
    from gui.dialogs.settings_dialog import SettingsDialog

    def make(mixed):
        config = {
            'appearance': {'font_size': 12},
            'behavior': {'language': '简体中文',
                         'auto_save': True, 'auto_load': False},
            'data': {'update_interval': 5, 'cache_size': 1000},
            'duckdb': {'memory_limit_gb': 8, 'thread_count': 4},
            'gpu': {'memory_fraction': 0.8, 'inter_op_threads': 4,
                    'intra_op_threads': 4, 'mixed_precision': mixed},
        }
        svc = SimpleNamespace(get_all=lambda: config)
        return SettingsDialog(config_service=svc)

    assert make('true').mixed_precision_checkbox.isChecked() is True
    assert make('false').mixed_precision_checkbox.isChecked() is False
    assert make('yes').mixed_precision_checkbox.isChecked() is False
    assert make(True).mixed_precision_checkbox.isChecked() is True


# 2 spin 量纲:默认配置往返不变,越界显式拒绝
def test_02_enhanced_config_default_roundtrip(qapp):
    from gui.dialogs.enhanced_config_management_dialog import (
        MonitoringConfig, MonitoringConfigWidget, RiskControlConfig,
        RiskControlConfigWidget, SystemConfig, SystemConfigWidget,
        TradingInterfaceConfig, TradingInterfaceConfigWidget)
    for widget_cls, cfg in [
            (RiskControlConfigWidget, RiskControlConfig()),
            (TradingInterfaceConfigWidget, TradingInterfaceConfig()),
            (MonitoringConfigWidget, MonitoringConfig()),
            (SystemConfigWidget, SystemConfig())]:
        assert widget_cls().get_config() == cfg
    risk = RiskControlConfigWidget()
    assert risk.max_daily_loss_spin.value() == pytest.approx(5.0)  # 5%
    assert risk.max_daily_loss_spin.suffix() == '%'
    trading = TradingInterfaceConfigWidget()
    assert trading.commission_rate_spin.value() == pytest.approx(0.03)
    assert trading.get_config().commission_rate == pytest.approx(0.0003)
    # 非默认合法值往返
    custom = RiskControlConfig(max_daily_loss=0.08, max_single_trade=0.25,
                               position_size_limit=0.5,
                               margin_call_threshold=0.35)
    assert RiskControlConfigWidget(config=custom).get_config() == custom


def test_02_enhanced_config_out_of_range_explicit(qapp):
    from gui.dialogs.enhanced_config_management_dialog import (
        RiskControlConfig, RiskControlConfigWidget,
        TradingInterfaceConfig, TradingInterfaceConfigWidget)
    with pytest.raises(ValueError):
        RiskControlConfigWidget(config=RiskControlConfig(max_daily_loss=0.9))
    with pytest.raises(ValueError):  # 超界面精度不静默舍入
        RiskControlConfigWidget(
            config=RiskControlConfig(max_daily_loss=0.050001))
    with pytest.raises(ValueError):
        TradingInterfaceConfigWidget(
            config=TradingInterfaceConfig(commission_rate=float('nan')))
    # 字符串 bool 归一,歧义 bool 拒绝
    w = RiskControlConfigWidget(
        config=RiskControlConfig(stop_loss_enabled='true'))
    assert w.stop_loss_checkbox.isChecked() is True
    assert w.get_config().stop_loss_enabled is True
    with pytest.raises(ValueError):
        RiskControlConfigWidget(
            config=RiskControlConfig(stop_loss_enabled='yes'))


# 3 严格 JSON + 逐字段预校验 + 一次性应用
def _full_config_data():
    from gui.dialogs.enhanced_config_management_dialog import (
        MonitoringConfig, RiskControlConfig, SystemConfig,
        TradingInterfaceConfig)
    return {
        'risk_control': asdict(RiskControlConfig(max_daily_loss=0.08)),
        'trading_interface': asdict(TradingInterfaceConfig()),
        'monitoring': asdict(MonitoringConfig()),
        'system': asdict(SystemConfig()),
    }


def _snapshot(dlg):
    return (dlg.risk_config_widget.get_config(),
            dlg.trading_config_widget.get_config(),
            dlg.monitoring_config_widget.get_config(),
            dlg.system_config_widget.get_config())


def test_03_enhanced_import_strict_and_atomic(qapp, tmp_path, monkeypatch):
    import gui.dialogs.enhanced_config_management_dialog as mod
    monkeypatch.setattr(mod, 'show_user_error', lambda *a, **k: None)
    messages = []
    monkeypatch.setattr(mod.QMessageBox, 'information',
                        staticmethod(lambda *a, **k: messages.append(a)))
    monkeypatch.setattr(mod.QMessageBox, 'warning',
                        staticmethod(lambda *a, **k: messages.append(a)))
    dlg = mod.EnhancedConfigManagementDialog()
    dlg.config_file = str(tmp_path / 'system_config.json')

    def do_import(text):
        path = tmp_path / 'import.json'
        path.write_text(text, encoding='utf-8')
        monkeypatch.setattr(
            mod.QFileDialog, 'getOpenFileName',
            staticmethod(lambda *a, **k: (str(path), '')))
        dlg._import_config()

    # 合法导入装入界面
    do_import(json.dumps(_full_config_data()))
    assert dlg.risk_config_widget.get_config().max_daily_loss == \
        pytest.approx(0.08)
    before = _snapshot(dlg)

    bad_texts = [
        # 重复键
        '{"risk_control": {"max_daily_loss": 0.08, "max_daily_loss": 0.01},'
        ' "trading_interface": {}, "monitoring": {}, "system": {}}',
        # NaN 常量
        json.dumps(_full_config_data()).replace('0.08', 'NaN'),
        # 越界
        json.dumps({**_full_config_data(),
                    'risk_control': {'max_daily_loss': 0.9}}),
        # 字符串数值不强转
        json.dumps({**_full_config_data(),
                    'risk_control': {'max_daily_loss': '0.08'}}),
        # 歧义 bool
        json.dumps({**_full_config_data(),
                    'risk_control': {'stop_loss_enabled': 'yes'}}),
        # 未知字段
        json.dumps({**_full_config_data(),
                    'risk_control': {'max_daily_los': 0.08}}),
        # 缺段
        json.dumps({'risk_control': {}}),
        # 非对象段
        json.dumps({**_full_config_data(), 'system': [1, 2]}),
        # 后段坏、前段合法改值:不得半应用
        json.dumps({**_full_config_data(),
                    'risk_control': {'max_daily_loss': 0.2},
                    'system': {'font_size': 999}}),
    ]
    for text in bad_texts:
        do_import(text)
        assert _snapshot(dlg) == before, text[:80]

    # _load_all_configs 同口径:坏文件保持原界面并返回 False
    bad = tmp_path / 'bad.json'
    bad.write_text('{"risk_control": {"max_daily_loss": 0.2},'
                   ' "system": {"cache_size": "big"}}', encoding='utf-8')
    dlg.config_file = str(bad)
    assert dlg._load_all_configs() is False
    assert _snapshot(dlg) == before
    # 部分段合法文件可加载
    good = tmp_path / 'good.json'
    good.write_text(json.dumps(
        {'risk_control': {'max_daily_loss': 0.12}}), encoding='utf-8')
    dlg.config_file = str(good)
    assert dlg._load_all_configs() is True
    assert dlg.risk_config_widget.get_config().max_daily_loss == \
        pytest.approx(0.12)


# 4 区间统计严格 JSON + schema
def test_04_interval_settings_schema(qapp, tmp_path, monkeypatch):
    import gui.dialogs.interval_stat_settings_dialog as mod
    settings_file = tmp_path / 'interval.json'
    monkeypatch.setattr(mod, 'SETTINGS_FILE', str(settings_file))

    bad_texts = [
        '{"periods": [5], "periods": [9]}',          # 重复键
        '{"strong_bull": NaN}',                       # NaN
        '{"periods": [-5]}',                          # 负周期
        '{"periods": [0]}',
        '{"periods": [100000]}',                      # 超上限
        '{"periods": [5, 5]}',                        # 重复周期
        '{"periods": []}',
        '[1, 2, 3]',                                  # 非对象
        '{"unknown_key": 1}',
        '{"score_weights": {"ret": 0.5}}',            # 权重和 != 1
        '{"score_weights": {"ret": 1.5}}',
        '{"font_size": "13"}',
        '{"strong_bull": 999}',
        '{"strong_bear": 15}',                        # 符号/范围错
    ]
    for text in bad_texts:
        settings_file.write_text(text, encoding='utf-8')
        assert mod.load_settings() == mod.DEFAULT_SETTINGS, text

    # 合法部分设置补齐默认
    settings_file.write_text('{"periods": [3, 7], "font_size": 14}',
                             encoding='utf-8')
    loaded = mod.load_settings()
    assert loaded['periods'] == [3, 7] and loaded['font_size'] == 14
    assert loaded['strong_bull'] == mod.DEFAULT_SETTINGS['strong_bull']

    # save 先校验:NaN/坏 schema 不落盘,原文件不变
    original = settings_file.read_text(encoding='utf-8')
    bad = dict(mod.DEFAULT_SETTINGS, strong_bull=float('nan'))
    assert mod.save_settings(bad) is False
    assert settings_file.read_text(encoding='utf-8') == original
    assert mod.save_settings({'periods': [-1]}) is False
    assert settings_file.read_text(encoding='utf-8') == original
    # 合法保存往返
    good = dict(mod.DEFAULT_SETTINGS, periods=[10, 30])
    assert mod.save_settings(good) is True
    assert mod.load_settings()['periods'] == [10, 30]


def test_04_interval_import_bad_not_persisted(qapp, tmp_path, monkeypatch):
    import gui.dialogs.interval_stat_settings_dialog as mod
    settings_file = tmp_path / 'interval.json'
    monkeypatch.setattr(mod, 'SETTINGS_FILE', str(settings_file))
    assert mod.save_settings(dict(mod.DEFAULT_SETTINGS, periods=[11]))
    original = settings_file.read_text(encoding='utf-8')
    monkeypatch.setattr(mod, 'show_user_error', lambda *a, **k: None)
    dlg = mod.IntervalStatSettingsDialog()
    assert dlg.settings['periods'] == [11]

    bad_import = tmp_path / 'bad_import.json'
    bad_import.write_text('{"periods": [-5], "score_weights": {"ret": NaN}}',
                          encoding='utf-8')
    monkeypatch.setattr(
        mod.QFileDialog, 'getOpenFileName',
        staticmethod(lambda *a, **k: (str(bad_import), '')))
    dlg.import_settings()
    assert settings_file.read_text(encoding='utf-8') == original
    assert dlg.settings['periods'] == [11]

    # add_period 上限
    warnings = []
    monkeypatch.setattr(mod.QMessageBox, 'warning',
                        staticmethod(lambda *a, **k: warnings.append(a)))
    count = dlg.period_list.count()
    dlg.period_input.setText(str(mod.MAX_PERIOD_DAYS + 1))
    dlg.add_period()
    assert dlg.period_list.count() == count and warnings
    dlg.period_input.setText('30')
    dlg.add_period()
    assert dlg.period_list.count() == count + 1


# 5 形态 index=0 不串 start_index 日期
def test_05_pattern_index_zero_date(qapp):
    import numpy as np
    from PyQt5.QtWidgets import QTableWidget
    from gui.widgets.analysis_tabs.pattern_tab_pro import PatternAnalysisTabPro
    tab = PatternAnalysisTabPro.__new__(PatternAnalysisTabPro)
    tab.patterns_table = QTableWidget(6, 10)
    kdata = pd.DataFrame(
        {'close': [1, 2, 3, 4, 5, 6]},
        index=pd.date_range('2026-01-01', periods=6))
    cases = [
        ({'index': 0, 'start_index': 5}, '2026-01-01'),
        ({'index': None, 'start_index': 2}, '2026-01-03'),
        ({'start_index': 1}, '2026-01-02'),
        ({'index': '0', 'start_index': 1}, ''),     # 非法不回退
        ({'index': 99, 'start_index': 1}, ''),      # 越界不回退
        ({'index': True, 'start_index': 1}, ''),    # bool 不当 1
    ]
    for row, (extra, expected) in enumerate(cases):
        pattern = {'pattern_name': '测试形态', 'signal': 'buy',
                   'score': 0.9, **extra}
        tab._fill_table_row(row, pattern, kdata)
        assert pattern['trigger_date'] == expected, extra
    pattern = {'pattern_name': '测试形态', 'signal': 'buy', 'score': 0.9,
               'index': np.int64(3)}
    tab.patterns_table.setRowCount(7)
    tab._fill_table_row(6, pattern, kdata)
    assert pattern['trigger_date'] == '2026-01-04'


# 6 AI prediction=0 不被 result 覆盖,冲突标冲突
def test_06_ai_prediction_zero_and_conflict(qapp, monkeypatch):
    import gui.widgets.ai_features_control_panel as mod
    from PyQt5.QtWidgets import QComboBox, QSlider
    from PyQt5.QtCore import Qt
    assert mod._resolve_prediction_value({'prediction': 0}) == (0, False)
    assert mod._resolve_prediction_value(
        {'prediction': 0, 'result': 0}) == (0, False)
    value, conflict = mod._resolve_prediction_value(
        {'prediction': 0, 'result': 5})
    assert conflict is True and '冲突' in value
    assert mod._resolve_prediction_value({'result': 3}) == (3, False)
    assert mod._resolve_prediction_value({}) == ('N/A', False)
    assert mod._resolve_prediction_value(
        {'prediction': None, 'result': 3}) == (3, False)

    monkeypatch.setattr(mod.QMessageBox, 'information',
                        staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(mod.QMessageBox, 'warning',
                        staticmethod(lambda *a, **k: None))

    def run(payload):
        panel = mod.PredictionDisplayWidget.__new__(
            mod.PredictionDisplayWidget)
        panel.ui_adapter = None
        panel.prediction_type_combo = QComboBox()
        panel.prediction_type_combo.addItem('执行时间预测')
        panel.confidence_slider = QSlider(Qt.Horizontal)
        panel.confidence_slider.setRange(50, 99)
        panel.confidence_slider.setValue(50)
        panel.ai_prediction_service = SimpleNamespace(
            predict=lambda *a, **k: payload)
        captured = []
        panel.add_prediction_result = captured.append
        panel.execute_prediction()
        assert len(captured) == 1
        return captured[0].result

    assert run({'prediction': 0, 'score': 0.9}) == '0.0 秒'
    assert '冲突' in run({'prediction': 0, 'result': 5, 'score': 0.9})
    assert run({'prediction': 2, 'result': 2, 'score': 0.9}) == '2.0 分钟'


# 7 身份别名互核
def test_07_trading_update_stock_identity(qapp, monkeypatch):
    if 'gui.widgets.trading_widget' not in sys.modules:
        from PyQt5.QtWidgets import QWidget as _QWidget
        stub = types.ModuleType('PyQt5.QtWebEngineWidgets')
        stub.QWebEngineView = _QWidget
        sys.modules.setdefault('PyQt5.QtWebEngineWidgets', stub)
    import gui.widgets.trading_widget as mod
    warnings = []
    monkeypatch.setattr(mod.QMessageBox, 'warning',
                        staticmethod(lambda *a, **k: warnings.append(a)))
    from PyQt5.QtWidgets import QWidget
    widget = mod.TradingWidget.__new__(mod.TradingWidget)
    QWidget.__init__(widget)
    widget.current_stock = '600000'
    calls = []
    widget.clear_data = lambda: calls.append('clear')
    widget.calculate_signals = lambda: calls.append('calc')

    # 无身份键:不得拿 name 首值当代码
    assert widget.update_stock({'name': '平安银行'}) is False
    assert widget.current_stock is None
    assert '身份' in widget.last_stock_identity_error
    # 别名冲突拒绝
    assert widget.update_stock(
        {'code': '600000', 'stock': '000001'}) is False
    assert widget.current_stock is None
    assert widget.update_stock(
        {'code': '600000', 'symbol': '000001'}) is False
    # 非字符串身份拒绝
    assert widget.update_stock({'code': 600000}) is False
    assert calls == [] and warnings
    # 一致别名/单别名/纯字符串合法不误杀
    assert widget.update_stock(
        {'code': '600000', 'stock': '600000', 'symbol': ' 600000 '}) is True
    assert widget.current_stock == '600000'
    assert widget.update_stock({'symbol': '000001'}) is True
    assert widget.current_stock == '000001'
    assert widget.update_stock({'code': '', 'symbol': '600519'}) is True
    assert widget.current_stock == '600519'
    assert widget.update_stock(' 000002 ') is True
    assert widget.current_stock == '000002'
    # 等价身份形式不误杀,市场冲突拒绝
    assert widget.update_stock(
        {'code': '600000', 'symbol': '600000.SH'}) is True
    assert widget.update_stock(
        {'code': '000001.SH', 'symbol': '000001.SZ'}) is False
    assert widget.update_stock({'code': 'true'}) is False
    assert calls == ['clear', 'calc'] * 5


def test_07_asset_selector_identity(qapp, monkeypatch):
    import gui.components.enhanced_asset_selector as mod
    from core.plugin_types import AssetType
    assert mod._resolve_asset_code({'code': '600000',
                                    'symbol': '600000'}) == ('600000', False)
    assert mod._resolve_asset_code({'code': '600000',
                                    'symbol': '000001'}) == (None, True)
    assert mod._resolve_asset_code({'symbol': '000001'}) == ('000001', False)
    assert mod._resolve_asset_code({'name': 'x'}) == (None, False)
    assert mod._resolve_asset_code(
        {'code': float('nan'), 'symbol': '600000'}) == ('600000', False)

    # 隔离真实 DuckDB,走 AssetService 分支
    monkeypatch.setitem(sys.modules, 'duckdb', None)
    assets = [
        {'code': '600000', 'symbol': '000001', 'name': '冲突票'},
        {'code': '600519', 'symbol': '600519', 'name': '一致票'},
        {'symbol': '000002', 'name': '单别名票'},
        {'name': '无身份票'},
    ]
    service = SimpleNamespace(
        get_asset_list=lambda *a, **k: assets)
    worker = mod.AssetSearchWorker(None, service)
    result = worker._perform_search('', AssetType.STOCK_A)
    assert [a['code'] for a in result] == ['600519', '000002']
    assert worker.last_asset_identity_conflicts == 1

    # UnifiedDataManager DataFrame 分支同口径
    df = pd.DataFrame([
        {'code': '600000', 'symbol': '000001', 'name': '冲突票'},
        {'code': '600519', 'symbol': '600519', 'name': '一致票'},
    ])
    manager = SimpleNamespace(get_asset_list=lambda **k: df)
    worker2 = mod.AssetSearchWorker(manager, None)
    result2 = worker2._perform_search('', AssetType.STOCK_A)
    assert [a['code'] for a in result2] == ['600519']
    assert worker2.last_asset_identity_conflicts == 1


# 8 图表队列判满:返回失败+计数+标记,不丢最旧
def test_08_chart_queue_full_not_silent(qapp):
    from PyQt5.QtCore import QMutex
    from gui.widgets.chart_mixins.base_mixin import BaseMixin
    from gui.widgets.chart_widget import ChartWidget

    from PyQt5.QtWidgets import QWidget
    for cls in (BaseMixin, ChartWidget):
        obj = cls.__new__(cls)
        if cls is ChartWidget:
            QWidget.__init__(obj)
        obj._update_lock = QMutex()
        obj._update_queue = deque(maxlen=2)
        executed = []
        assert obj.queue_update(executed.append, 'a') is True
        assert obj.queue_update(executed.append, 'b') is True
        assert obj.queue_update(executed.append, 'c') is False
        # 最旧任务未被静默丢弃,新任务被明确拒绝
        assert [args for _f, args in obj._update_queue] == [('a',), ('b',)]
        assert obj._update_queue_dropped_count == 1
        assert obj._update_queue_overflow is True
        assert obj.queue_update('not-callable') is False
        assert obj._update_queue_dropped_count == 2
        obj._process_update_queue()
        assert executed == ['a', 'b']
        # 排空后可继续入队
        assert obj.queue_update(executed.append, 'd') is True
        obj._process_update_queue()
        assert executed == ['a', 'b', 'd']
