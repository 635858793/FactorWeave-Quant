"""iter223B 回归:B路12项+node fallback,复现转预期+合法不误杀。"""
import json
import os
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
os.environ.setdefault('TZ', 'Asia/Shanghai')

import pandas as pd
import pytest


@pytest.fixture(scope='module')
def qapp():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


class _MsgBox:
    Yes = 1
    No = 2
    calls = []

    @classmethod
    def warning(cls, *a, **k):
        cls.calls.append(('warning', a))

    @classmethod
    def information(cls, *a, **k):
        cls.calls.append(('information', a))

    @classmethod
    def question(cls, *a, **k):
        cls.calls.append(('question', a))
        return cls.Yes

    @classmethod
    def critical(cls, *a, **k):
        cls.calls.append(('critical', a))


# ---- 1 cloud ----
def _cloud(body: bytes):
    from core.services.cloud_api_service import CloudAPIClient, CloudConfig
    client = CloudAPIClient.__new__(CloudAPIClient)
    client.config = CloudConfig(
        api_url='http://127.0.0.1:9', api_key='k', secret_key='s',
        timeout=5, retry_count=1)

    class _Resp:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            pass

        def close(self):
            pass

        def iter_content(self, chunk_size=65536):
            yield body

    client.session = SimpleNamespace(
        post=lambda url, **kw: _Resp(), get=lambda url, **kw: _Resp())
    return client


def test_1_cloud_dup_key_nan_rejected():
    # 重复键洗失败为成功
    c = _cloud(b'{"success":false,"success":true,"data":{"x":1}}')
    assert c.upload_config({'a': 1}) is False
    assert c.download_config() is None
    # NaN 入数据
    c = _cloud(b'{"success":true,"data":{"x":NaN}}')
    assert c.download_config() is None
    assert c.upload_config({'a': float('nan')}) is False
    # 合法不误杀
    c = _cloud(b'{"success":true,"data":{"x":1}}')
    assert c.upload_config({'a': 1}) is True
    assert c.download_config() == {'x': 1}


# ---- 2 strategy_service DB 回读 ----
def _strategy_service(rows, registered=()):
    from core.services.strategy_service import StrategyService
    svc = StrategyService.__new__(StrategyService)
    svc._strategy_configs = {}
    svc._load_skipped_ids = set()

    class _Conn:
        def execute(self, sql):
            return list(registered) if 'FROM strategies' in sql else list(rows)

    class _DB:
        @contextmanager
        def get_connection(self, name):
            yield _Conn()

    svc._get_database_service = lambda: _DB()
    svc._generate_default_strategies = lambda: None
    svc._load_strategy_configs()
    return svc


def _cfg_row(**over):
    row = {
        'owner_id': 'tenant1', 'strategy_id': 's1', 'plugin_type': 'custom',
        'parameters': '{"stop_loss": 0.05}', 'enabled': 1,
        'created_at': '2026-01-01T00:00:00',
        'updated_at': '2026-01-01T00:00:00',
        'metadata': '{"owner_id": "tenant1"}',
    }
    row.update(over)
    return row


def test_2_strategy_db_strict_and_owner_conflict():
    # 重复键翻 stop_loss 0.05->0.9 整行拒绝标 degraded
    svc = _strategy_service([_cfg_row(
        parameters='{"stop_loss":0.05,"stop_loss":0.9}')])
    assert svc._strategy_configs == {}
    assert svc._load_degraded is True and svc._load_skipped_rows == 1
    # NaN 参数
    svc = _strategy_service([_cfg_row(parameters='{"x":NaN}')])
    assert svc._strategy_configs == {} and svc._load_degraded is True
    # owner 别名冲突(rec vs metadata / metadata 内别名)
    svc = _strategy_service([_cfg_row(metadata='{"owner_id":"other"}')])
    assert svc._strategy_configs == {} and svc._load_degraded is True
    svc = _strategy_service([_cfg_row(
        metadata='{"owner_id":"tenant1","tenant_id":"other"}')])
    assert svc._strategy_configs == {}
    # 空 owner 洗租户归属
    svc = _strategy_service([_cfg_row(owner_id='')])
    assert svc._strategy_configs == {}
    # 合法不误杀
    svc = _strategy_service([_cfg_row()])
    cfg = svc._strategy_configs[('tenant1', 's1')]
    assert cfg.parameters == {'stop_loss': 0.05} and cfg.enabled is True
    assert svc._load_degraded is False


# ---- 3 enhanced indicator ----
def _df(code='600000.SH', n=30):
    df = pd.DataFrame({
        'open': [10.0] * n, 'high': [11.0] * n, 'low': [9.0] * n,
        'close': [10.0 + i * 0.1 for i in range(n)],
        'volume': [1000.0] * n, 'code': [code] * n,
    })
    return df


def test_3_indicator_identity_and_cache_copy():
    from core.services.enhanced_indicator_service import (
        EnhancedIndicatorService)
    svc = EnhancedIndicatorService()
    # 参数 vs 身份列错票
    r = svc.calculate_indicator('SMA', _df(), symbol='000001.SZ')
    assert r.data is None and '身份冲突' in (r.error_message or '')
    # attrs vs 身份列错票
    df = _df()
    df.attrs['symbol'] = '000001.SZ'
    r = svc.calculate_indicator('SMA', df)
    assert r.data is None and '身份冲突' in (r.error_message or '')
    # 异后缀冲突
    r = svc.calculate_indicator('SMA', _df('000001.SH'), symbol='000001.SZ')
    assert r.data is None
    # 合法:裸码~带后缀同票
    r = svc.calculate_indicator('SMA', _df(), symbol='600000')
    assert r.data is not None and r.symbol == '600000.SH'
    # 返回活引用毒化缓存
    r.data['SMA'][0] = 99999.0
    hist = svc.get_indicator_history('SMA', symbol='600000.SH')
    assert hist and hist[0].data['SMA'][0] != 99999.0


# ---- 4 tdx widget ----
def test_4_tdx_strict_bool_response_future(qapp):
    from gui.widgets.tdx_server_manager_widget import TdxServerManagerWidget
    w = TdxServerManagerWidget()
    w.plugin = SimpleNamespace(server_list=[1])
    future = (datetime.now() + timedelta(days=30)).isoformat()
    w.update_server_table([
        {'available': 'false', 'is_current': 'false', 'host': 'h1',
         'port': 7709, 'response_time_ms': -5, 'status_text': 'x',
         'last_test': future},
        {'available': True, 'is_current': True, 'host': 'h2',
         'port': 7709, 'response_time_ms': 12, 'status_text': 'ok',
         'last_test': datetime.now().isoformat()},
    ])
    assert w.server_table.item(0, 0).text() == '●不可用'
    assert w.server_table.item(0, 3).text() == '未评估'
    assert '异常(未来)' in w.server_table.item(0, 5).text()
    assert '-' in w.server_table.item(0, 5).text()  # 显日期
    assert w.server_table.item(1, 0).text() == '★使用中'
    assert w.server_table.item(1, 3).text() == '12ms'
    w.close()


# ---- 5 trading signal panel ----
def test_5_signal_stale_bool_dismiss(qapp):
    from gui.widgets.bettafish_dashboard.trading_signal_panel import (
        TradingSignalPanel)
    stale = {'timestamp': datetime.now() - timedelta(days=365),
             'symbol': '600000', 'signal_type': 'BUY',
             'strength': True, 'score': True, 'status': '待确认'}
    agent = SimpleNamespace(get_trading_signals=lambda: [dict(stale)])
    panel = TradingSignalPanel(bettafish_agent=agent)
    panel._update_signals()
    assert '实时监控' not in panel.status_label.text()
    assert '陈旧' in panel.status_label.text()
    assert panel.signals_table.item(0, 3).text() == '—'
    assert panel.signals_table.item(0, 4).text() == '—'
    assert panel.total_signals_label.text() == '1'
    panel.signals_table.setCurrentCell(0, 0)
    panel._dismiss_signal()
    assert panel.total_signals_label.text() == '0'
    assert panel.buy_signals_label.text() == '0'
    # 合法新鲜信号显实时
    fresh = dict(stale, timestamp=datetime.now(), strength=0.8, score=0.9)
    agent.get_trading_signals = lambda: [fresh]
    panel._update_signals()
    assert '实时监控' in panel.status_label.text()
    assert panel.signals_table.item(0, 4).text() == '0.90'
    panel.close()


# ---- 6/9 strategy manager dialog ----
@contextmanager
def _real_module(name):
    # conftest mock 了 strategy/model dialog;pop 后真导入,测完恢复
    import importlib
    import sys
    _mock = sys.modules.pop(name, None)
    try:
        yield importlib.import_module(name)
    finally:
        if _mock is not None:
            sys.modules[name] = _mock


def _strategy_dialog(monkeypatch, tmp_path, content, mod):
    mod.show_user_error = lambda *a, **k: None
    path = tmp_path / 'in.json'
    path.write_text(content, encoding='utf-8')
    _MsgBox.calls = []
    monkeypatch.setattr(mod, 'QMessageBox', _MsgBox)
    monkeypatch.setattr(
        mod, 'QFileDialog',
        SimpleNamespace(getOpenFileName=lambda *a, **k: (str(path), '')))
    dlg = mod.StrategyManagerDialog.__new__(mod.StrategyManagerDialog)
    calls = []
    dlg.strategy_service = SimpleNamespace(
        get_strategy_config=lambda sid: None,
        create_strategy_config=lambda **kw: calls.append(kw) or True,
        update_strategy_config=lambda *a, **kw: calls.append(kw) or True)
    dlg._load_strategies = lambda: None
    return dlg, calls


def test_6_strategy_import_strict(monkeypatch, tmp_path):
  with _real_module('gui.dialogs.strategy_manager_dialog') as mod:
    dlg, calls = _strategy_dialog(
        monkeypatch, tmp_path,
        '{"strategy_id":"s1","plugin_type":"custom",'
        '"enabled":false,"enabled":true,"parameters":{}}', mod)
    dlg._import_strategy()
    assert calls == []  # 拒绝不调用服务
    dlg, calls = _strategy_dialog(
        monkeypatch, tmp_path,
        '{"strategy_id":"s1","plugin_type":"custom",'
        '"parameters":{"x":NaN}}', mod)
    dlg._import_strategy()
    assert calls == []
    # 合法不误杀
    dlg, calls = _strategy_dialog(
        monkeypatch, tmp_path,
        '{"strategy_id":"s1","plugin_type":"custom",'
        '"enabled":true,"parameters":{"stop_loss":0.05}}', mod)
    dlg._import_strategy()
    assert len(calls) == 1 and calls[0]['enabled'] is True


def test_9_optimization_ranges_atomic(monkeypatch, tmp_path, qapp):
    with _real_module('gui.dialogs.strategy_manager_dialog') as mod:
        from PyQt5.QtWidgets import QTableWidget, QTableWidgetItem
        dlg, _ = _strategy_dialog(
            monkeypatch, tmp_path,
            '[{"name":"a","min":0,"max":1,"step":0.1,"type":"float"},'
            '{"name":"b","min":5,"max":1,"step":1,"type":"float"}]', mod)
        dlg.opt_param_table = QTableWidget(1, 5)
        for j, v in enumerate(['old', '0', '10', '1', 'float']):
            dlg.opt_param_table.setItem(0, j, QTableWidgetItem(v))
        dlg._import_optimization_ranges()
        # 坏行:旧表保留+弹窗
        assert dlg.opt_param_table.rowCount() == 1
        assert dlg.opt_param_table.item(0, 0).text() == 'old'
        assert any(c[0] == 'warning' for c in _MsgBox.calls)
        # 重复键拒绝保留旧表
        dlg, _ = _strategy_dialog(
            monkeypatch, tmp_path,
            '[{"name":"a","min":0,"min":9,"max":10,"step":1}]', mod)
        dlg.opt_param_table = QTableWidget(1, 5)
        dlg.opt_param_table.setItem(0, 0, QTableWidgetItem('old'))
        dlg._import_optimization_ranges()
        assert dlg.opt_param_table.item(0, 0).text() == 'old'
        # 合法整表替换
        dlg, _ = _strategy_dialog(
            monkeypatch, tmp_path,
            '[{"name":"a","min":0,"max":1,"step":0.1,"type":"float"},'
            '{"name":"n","min":1,"max":10,"step":1,"type":"int"}]', mod)
        dlg.opt_param_table = QTableWidget(1, 5)
        dlg.opt_param_table.setItem(0, 0, QTableWidgetItem('old'))
        dlg._import_optimization_ranges()
        assert dlg.opt_param_table.rowCount() == 2
        assert dlg.opt_param_table.item(1, 0).text() == 'n'
        assert dlg.opt_param_table.item(1, 2).text() == '10'


# ---- 7 personalized profile ----
def _profile_engine(row):
    from core.ai.personalized_stock_selection_engine import (
        PersonalizedStockSelectionEngine)
    eng = PersonalizedStockSelectionEngine.__new__(
        PersonalizedStockSelectionEngine)
    eng._investment_profiles = {}
    eng._profile_cached_at = {}

    class _Cursor:
        def execute(self, *a):
            pass

        def fetchone(self):
            return row

    class _Conn:
        def cursor(self):
            return _Cursor()

    eng._db_instance = SimpleNamespace(
        get_connection=lambda: _ConnCtx(_Conn()))
    return eng


class _ConnCtx:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, *a):
        return False


def _profile_row(**over):
    row = ['u1', 'beginner', 0.5, 180, '["银行"]', '[]', '综合', 20,
           0.1, 'monthly', '{"score":0.5}', '[]', '{}',
           '2026-01-01T00:00:00', '2026-01-01T00:00:00', 'unknown']
    for idx, val in over.items():
        row[int(idx)] = val
    return tuple(row)


def test_7_profile_strict_json():
    # performance_history 重复键翻历史分
    eng = _profile_engine(_profile_row(
        **{'10': '{"score":0.1,"score":0.99}'}))
    assert eng.get_investment_profile('u1') is None
    # feedback_history 重复键
    eng = _profile_engine(_profile_row(
        **{'11': '[{"rating":1,"rating":5}]'}))
    assert eng.get_investment_profile('u1') is None
    # NaN
    eng = _profile_engine(_profile_row(**{'12': '{"p":NaN}'}))
    assert eng.get_investment_profile('u1') is None
    # 合法不误杀
    eng = _profile_engine(_profile_row())
    prof = eng.get_investment_profile('u1')
    assert prof is not None and prof.performance_history == {'score': 0.5}


# ---- 8 batch filter ----
def test_8_batch_filter_reversed_and_percent(qapp):
    from gui.dialogs.batch_filter_dialog import CompactAdvancedFilterDialog
    dlg = CompactAdvancedFilterDialog()
    emitted = []
    dlg.filters_applied.connect(lambda f: emitted.append(f))
    preview = []
    dlg.preview_requested.connect(lambda f: preview.append(f))
    dlg.change_min_spin.setValue(5.0)
    dlg.change_max_spin.setValue(-5.0)
    with pytest.raises(ValueError):
        dlg._collect_filter_conditions()
    dlg._update_preview()
    assert preview == []
    assert '区间非法' in dlg.preview_label.text()
    # matched>total 不显 250%
    dlg.update_preview_data(4, 10, None)
    assert '250' not in dlg.filtered_percent_label.text()
    assert '异常' in dlg.filtered_percent_label.text()
    # 合法
    dlg.change_min_spin.setValue(-5.0)
    dlg.change_max_spin.setValue(5.0)
    cond = dlg._collect_filter_conditions()
    assert cond['change_range'] == {'min': -5.0, 'max': 5.0}
    dlg.update_preview_data(10, 4, None)
    assert dlg.filtered_percent_label.text() == '过滤率: 40.0%'
    dlg.close()


# ---- 10 chart template ----
def test_10_chart_template_two_phase(monkeypatch, tmp_path, qapp):
    import gui.widgets.chart_mixins.export_mixin as mod
    from PyQt5.QtWidgets import QWidget

    class _Chart(QWidget, mod.ExportMixin):
        pass

    chart = _Chart()
    chart.current_period = 'D'
    chart.active_indicators = ['MA']
    chart._zoom_level = 1.0
    chart.crosshair_enabled = True
    chart.current_kdata = None
    _MsgBox.calls = []
    monkeypatch.setattr(mod, 'QMessageBox', _MsgBox)
    monkeypatch.setattr(mod, 'show_user_error', lambda *a, **k: None)

    def _load(content):
        path = tmp_path / 'tpl.json'
        path.write_text(content, encoding='utf-8')
        monkeypatch.setattr(
            mod, 'QFileDialog',
            SimpleNamespace(
                getOpenFileName=lambda *a, **k: (str(path), '')))
        return chart.load_chart_template()

    # 半应用:period 合法但 zoom 非法 -> 状态不变
    assert _load('{"period":"W","zoom_level":99}') is False
    assert chart.current_period == 'D'
    # 重复键
    assert _load('{"period":"W","period":"M"}') is False
    assert chart.current_period == 'D'
    # 未知字段拒绝
    assert _load('{"period":"W","evil":1}') is False
    assert chart.current_period == 'D'
    # 未消费字段披露部分应用
    assert _load('{"period":"W","style_config":{"up":"red"}}') is True
    assert chart.current_period == 'W'
    assert any('部分应用' in str(c) for c in _MsgBox.calls)
    # 合法全应用
    assert _load('{"period":"M","zoom_level":2,"crosshair_enabled":false,'
                 '"indicators":["RSI"]}') is True
    assert chart.current_period == 'M' and chart._zoom_level == 2
    assert chart.crosshair_enabled is False
    chart.close()


# ---- 11 feature control spin ----
def test_11_feature_spin_no_clamp(qapp):
    from gui.widgets.feature_control_widget import FeatureConfigDialog
    cfg = SimpleNamespace(name='f', config={
        'neg': -5, 'big': 99999, 'precise': 0.123456,
        'normal': 3, 'ratio': 0.5})
    dlg = FeatureConfigDialog(cfg)
    assert dlg.config_widgets['neg'].value() == -5
    assert dlg.config_widgets['big'].value() == 99999
    assert dlg.config_widgets['precise'].value() == pytest.approx(0.123456)
    assert dlg.config_widgets['normal'].value() == 3
    dlg.close()


# ---- 12 model training template ----
def test_12_model_template_receipt(qapp):
  with _real_module('gui.dialogs.model_training_dialog') as _mod:
    dlg = _mod.CreateTrainingTaskDialog()
    old_model = dlg.model_type_combo.currentText()
    receipt = dlg._apply_template({
        'task_name': 't1', 'model_type': 'no_such_model',
        'config': {'algorithm': 'no_such_algo',
                   'params': {'n_estimators': 200, 'bogus': 1},
                   'epochs': 20}})
    assert 'task_name' in receipt['applied']
    assert 'epochs' in receipt['applied']
    assert any('model_type' in u for u in receipt['unapplied'])
    assert any('algorithm' in u for u in receipt['unapplied'])
    assert dlg.model_type_combo.currentText() == old_model
    # params 真应用(算法合法时)
    receipt = dlg._apply_template({
        'model_type': 'trend',
        'config': {'algorithm': 'xgboost',
                   'params': {'n_estimators': 321, 'subsample': 0.8}}})
    assert receipt['unapplied'] == [] and receipt['unknown'] == []
    assert dlg.n_estimators_spin.value() == 321
    assert dlg.subsample_spin.value() == pytest.approx(0.8)
    assert dlg.get_task_data()['config']['params']['n_estimators'] == 321
    dlg.close()


def test_12_model_template_load_dup_key(monkeypatch, tmp_path, qapp):
  with _real_module('gui.dialogs.model_training_dialog') as mod:
    mod.show_user_error = lambda *a, **k: None
    from PyQt5.QtWidgets import QFileDialog as RealFD
    path = tmp_path / 'tpl.json'
    path.write_text('{"task_name":"a","task_name":"b"}', encoding='utf-8')
    dlg = mod.CreateTrainingTaskDialog()
    dlg.task_name_edit.setText('orig')
    monkeypatch.setattr(
        RealFD, 'getOpenFileName',
        staticmethod(lambda *a, **k: (str(path), '')))
    _MsgBox.calls = []
    monkeypatch.setattr(mod, 'QMessageBox', _MsgBox)
    dlg.load_template()
    assert dlg.task_name_edit.text() == 'orig'
    assert not any('模板已加载' in str(c) for c in _MsgBox.calls)
    dlg.close()


# ---- 附带 node fallback strict 口径 ----
def test_node_json_capped_strict():
    from distributed_node.node_server import _json_capped

    class _Resp:
        def __init__(self, body):
            self.body = body

        def iter_content(self, chunk_size=65536):
            yield self.body

        def close(self):
            pass

    with pytest.raises(ValueError):
        _json_capped(_Resp(b'{"success":false,"success":true}'))
    with pytest.raises(ValueError):
        _json_capped(_Resp(b'{"x":NaN}'))
    assert _json_capped(_Resp(b'{"x":1}')) == {'x': 1}
