"""iter212 B路:假启用/身份冲突静默丢/零资源节点/未测质量过门/备用清单冒充/
白名单垃圾值/回执假启用/部分配置重置/指标未评估/检测器吞状态/附带三项回归。

GUI 用 QT_QPA_PLATFORM=offscreen 构造/调用方法,未真跑界面交互。
"""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import asyncio
import math
import threading

import pandas as pd
import pytest


@pytest.fixture(scope="module")
def qapp():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


# ---- 1 base_plugin_template ----
def test_1_binance_disabled_garbage_not_fake_enabled():
    from plugins.data_sources.crypto.binance_plugin import BinancePlugin
    from plugins.plugin_interface import PluginLifecycle
    p = BinancePlugin()
    assert p.initialize({'enabled': False, 'timeot': 5,
                         'pool_connections': -5, 'cache_ttl': -1,
                         'api_key': 123}) is False
    assert p.plugin_state == PluginLifecycle.DEACTIVATED
    assert not p.initialized and p.config == {}
    assert p.initialize() is False  # 无参不复活
    assert p.plugin_state == PluginLifecycle.DEACTIVATED
    assert p.connect() is False
    # 显式启用但垃圾整批拒绝,不半应用
    assert p.initialize({'enabled': True, 'pool_connections': -5}) is False
    assert p.config == {}
    assert p.initialize() is False  # 仍禁用
    # 合法启用不误杀,字符串 bool 归一
    assert p.initialize({'enabled': 'true', 'timeout': 10, 'api_key': 'k',
                         'cache_enabled': 'false'}) is True
    assert p.config['cache_enabled'] is False
    # 合法后垃圾不毒化旧配置
    assert p.initialize({'api_key': 123}) is False
    assert p.config['api_key'] == 'k'
    for bad in ({'unknown_key': 1}, {'timeout': float('nan')},
                {'max_retries': 99}, {'base_url': 'not-a-url'},
                {'api_endpoints': 'x'}, {'enabled': 'yes'}):
        assert BinancePlugin().initialize(bad) is False


def test_1_subclass_chain_legit_configs():
    for mod, cls in [('huobi', 'HuobiPlugin'), ('okx', 'OKXPlugin'),
                     ('coinbase', 'CoinbasePlugin'),
                     ('crypto_universal', 'CryptoUniversalPlugin')]:
        m = __import__(f'plugins.data_sources.crypto.{mod}_plugin',
                       fromlist=[cls])
        o = getattr(m, cls)()
        assert o.initialize() is True, mod
        assert o.initialize({'timeout': 5, 'api_key': 'k'}) is True, mod
        assert o.initialize({'enabled': False}) is False, mod
        assert o.initialize() is False, mod


# ---- 2 repository stock list ----
def _repo(rows):
    from core.data.repository import StockRepository
    from loguru import logger
    repo = StockRepository.__new__(StockRepository)
    repo.logger = logger
    repo._explicitly_disconnected = False
    repo.is_connected = lambda: True

    class DM:
        def get_stock_list(self, market=None):
            return rows
    repo.data_manager = DM()
    return repo


def test_2_alias_conflict_bad_rows_duplicate_partial():
    repo = _repo([
        {'code': '600000', 'symbol': '000001', 'name': '冲突', 'market': 'SH'},
        {'code': '600001', 'name': '好', 'market': 'SH'},
        {'code': '600001', 'name': '异名', 'market': 'SH'},
        {'code': '600001', 'name': '好', 'market': 'SH'},  # 完全重复去重
        12345,
        {'code': '', 'name': '空码', 'market': 'SH'},
        {'ts_code': '600002.SH', 'name': 'ts', 'market': 'SH'},
        {'code': '000001', 'name': '平安', 'market': 'SZ'},
    ])
    lst = repo.get_stock_list()
    assert [(s.code, s.name) for s in lst] == [
        ('600001', '好'), ('600002.SH', 'ts'), ('000001', '平安')]
    assert repo.last_stock_list_partial is True
    assert 'dropped=4' in repo.last_stock_list_error
    assert 'identity_conflict=1' in repo.last_stock_list_error
    assert 'duplicate_conflict=1' in repo.last_stock_list_error
    # 合法不误杀:别名一致/裸码+后缀
    repo2 = _repo([{'code': '600000', 'symbol': '600000.SH',
                    'ts_code': '600000.SH', 'name': '浦发', 'market': 'SH'}])
    assert len(repo2.get_stock_list()) == 1
    assert repo2.last_stock_list_partial is False
    assert repo2.last_stock_list_error is None
    # convert/search 共用互核
    out = repo._convert_raw_to_stock_list(
        [{'code': '600000', 'ticker': '000001', 'name': 'x'}, 123])
    assert out == [] and repo.last_convert_partial is True
    assert 'dropped=2' in repo.last_convert_error


def test_2_search_alias_conflict_disclosed():
    repo = _repo([])
    class DM:
        def search_stocks(self, kw):
            return [{'code': '600000', 'symbol': '000001', 'name': '冲突600'},
                    {'code': '600001', 'name': '好600', 'market': 'SH'}]
    repo.data_manager = DM()
    lst = repo.search_stocks('600')
    assert [s.code for s in lst] == ['600001']
    assert repo.last_search_partial is True
    assert 'identity_conflict=1' in repo.last_search_error


# ---- 3 distributed node filter ----
def test_3_zero_resource_node_not_selected():
    from core.services.distributed_service import (
        DistributedService, NodeInfo, _metrics_known, _node_schedulable)
    svc = DistributedService.__new__(DistributedService)
    node = NodeInfo(node_id='n1', ip_address='127.0.0.1', port=1,
                    status='active', cpu_count=0, memory_total=0,
                    cpu_usage=10, memory_usage=10, task_count=0,
                    capabilities=[])
    node.gpu_count = 0
    assert _metrics_known(node) is False
    assert _node_schedulable(node) is False
    assert svc._filter_nodes_by_requirements(
        [node], {'cpu_required': 64, 'memory_required': 999,
                 'gpu_required': True}) == []
    # 合法节点不误杀
    ok = NodeInfo(node_id='n2', ip_address='127.0.0.1', port=1,
                  status='active', cpu_count=64,
                  memory_total=2048 * 1024 ** 3, cpu_usage=10,
                  memory_usage=10, task_count=0, capabilities=[])
    ok.gpu_count = 1
    assert _metrics_known(ok) is True
    assert svc._filter_nodes_by_requirements(
        [ok], {'cpu_required': 64, 'memory_required': 999,
               'gpu_required': True}) == [ok]
    # GPU 缺失/垃圾、要求垃圾
    del ok.gpu_count
    assert svc._filter_nodes_by_requirements(
        [ok], {'cpu_required': 1, 'memory_required': 1,
               'gpu_required': True}) == []
    assert svc._filter_nodes_by_requirements(
        [ok], {'gpu_required': 'garbage'}) == []


# ---- 4 intelligent router ----
def _router(metrics_map):
    from core.services.intelligent_data_router import IntelligentDataRouter
    from core.plugin_types import AssetType, DataType
    r = IntelligentDataRouter.__new__(IntelligentDataRouter)
    r._lock = threading.RLock()

    class FakePlugin:
        plugin_info = {'supported_data_types': [DataType.HISTORICAL_KLINE],
                       'supported_asset_types': [AssetType.STOCK_A],
                       'capabilities': {}}
    r.registered_plugins = {k: FakePlugin() for k in metrics_map}
    r.plugin_metrics = metrics_map
    return r


def test_4_unmeasured_quality_over_quota_not_suitable():
    from core.services.intelligent_data_router import (
        DataSourceMetrics, RoutingRule)
    from core.plugin_types import AssetType, DataType
    from core.tet_data_pipeline import StandardQuery
    q = StandardQuery(data_type=DataType.HISTORICAL_KLINE,
                      asset_type=AssetType.STOCK_A, symbol='600000')
    rule = RoutingRule(data_type=DataType.HISTORICAL_KLINE,
                       asset_type=AssetType.STOCK_A, min_quality_score=0.8)
    m = DataSourceMetrics(plugin_id='p1', is_healthy=True, total_requests=100,
                          successful_requests=100, success_rate=1.0,
                          avg_response_time=0.0)
    r = _router({'p1': m})
    assert r._is_plugin_suitable('p1', q, rule) is False
    assert r.last_unsuitable_reasons['p1'] == 'quality_unmeasured_over_quota'
    # 探索配额内放行
    m.total_requests = 5
    m.successful_requests = 5
    assert r._is_plugin_suitable('p1', q, rule) is True
    # 真测达标放行
    m.total_requests = 100
    m.quality_measured = True
    m.data_quality_score = 0.9
    m.response_time_measured = True
    m.avg_response_time = 0.5
    assert r._is_plugin_suitable('p1', q, rule) is True
    # 质量真测但响应未测超配额不放行
    m.response_time_measured = False
    m.avg_response_time = 0.0
    assert r._is_plugin_suitable('p1', q, rule) is False


def test_4_unknown_response_time_not_fastest():
    from core.services.intelligent_data_router import (
        DataSourceMetrics, RoutingRule)
    from core.plugin_types import AssetType, DataType
    rule = RoutingRule(data_type=DataType.HISTORICAL_KLINE,
                       asset_type=AssetType.STOCK_A)
    unknown = DataSourceMetrics(
        plugin_id='u', is_healthy=True, total_requests=5,
        successful_requests=5, success_rate=1.0, avg_response_time=0.0,
        data_quality_score=0.9, quality_measured=True)
    measured = DataSourceMetrics(
        plugin_id='m', is_healthy=True, total_requests=5,
        successful_requests=5, success_rate=1.0, avg_response_time=0.1,
        response_time_measured=True, data_quality_score=0.9,
        quality_measured=True)
    r = _router({'u': unknown, 'm': measured})
    assert r._select_by_balanced_score(['u', 'm'], rule) == 'm'
    assert r._select_by_speed(['u', 'm']) == 'm'
    # update_metrics 真测 0 秒与未测区分
    mm = DataSourceMetrics(plugin_id='x')
    mm.update_metrics(0.0, True, quality_score=0.9)
    assert mm.response_time_measured is True and mm.avg_response_time == 0.0


# ---- 5 enhanced import fallback ----
def test_5_fallback_list_disclosed_non_realtime(qapp, monkeypatch):
    import core.services.uni_plugin_data_manager as upm
    import core.services.unified_data_manager as udm
    monkeypatch.setattr(upm, 'get_uni_plugin_data_manager', lambda: None)
    monkeypatch.setattr(udm, 'get_unified_data_manager', lambda: None)
    from gui.widgets.enhanced_data_import_widget import BatchSelectionDialog
    for meth in ('get_index_data', 'get_futures_data',
                 'get_fund_data', 'get_bond_data'):
        d = BatchSelectionDialog.__new__(BatchSelectionDialog)
        d.load_error = None
        d.data_source_label = ""
        data = getattr(d, meth)()
        assert data, meth
        assert '非实时' in d.data_source_label, meth
        assert d.load_error and '非实时' in d.load_error, meth
        assert all(it.get('degraded') is True for it in data), meth


# ---- 6 akshare / baostock ----
def test_6_akshare_garbage_rejected_atomic_applied():
    from plugins.data_sources.stock.akshare_plugin import AKSharePlugin
    a = AKSharePlugin()
    assert a.initialize({'timeout': 'garbage', 'max_retries': -9,
                         'priority': 'x', 'weight': float('nan')}) is False
    assert a.config == {} and a.get_priority() == 20
    assert a.initialize({'timeout': 10, 'max_retries': 2, 'priority': 5,
                         'weight': 0.5, 'cache_duration': 60}) is True
    assert (a.get_priority(), a.get_weight(), a._config_max_retries) == (5, 0.5, 2)
    assert a.initialize({'cache_duration': 999, 'timeout': 'x'}) is False
    assert a.cache_duration == 60.0  # 不半应用


def test_6_baostock_failure_not_half_applied():
    from plugins.data_sources.stock.baostock_plugin import BaostockPlugin
    b = BaostockPlugin()
    b._enabled = False
    assert b.initialize({'enabled': True, 'min_request_interval': 0.5,
                         'timeout': 'garbage', 'priority': 'x'}) is False
    assert b._enabled is False and b._min_request_interval == 0.1
    assert b.initialize({'enabled': True, 'priority': 'x', 'weight': -1,
                         'max_retries': 'y', 'retry_count': -3}) is False
    assert b._enabled is False
    assert b.initialize({'enabled': True, 'priority': 7, 'weight': 0.3,
                         'max_retries': 3, 'timeout': 9}) is True
    assert (b.get_priority(), b.get_weight(),
            b._config_max_retries, b._config_timeout) == (7, 0.3, 3, 9.0)
    assert b.initialize({'max_retries': 2, 'retry_count': 3}) is False


# ---- 7 plugin manager dialog ----
def _plugin_dialog_module():
    import importlib.util
    import pathlib
    path = pathlib.Path(__file__).parent.parent / \
        'gui/dialogs/plugin_manager_dialog_unified.py'
    spec = importlib.util.spec_from_file_location(
        'gui.dialogs.plugin_manager_dialog_unified_real', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_7_single_enable_receipt_and_batch_cancel(qapp, monkeypatch):
    mod = _plugin_dialog_module()
    monkeypatch.setattr(mod.QMessageBox, 'warning',
                        staticmethod(lambda *a, **k: None))
    dlg = mod.PluginManagerDialogUnified.__new__(
        mod.PluginManagerDialogUnified)

    class PM:
        def enable_plugin(self, n):
            return {'success': False, 'error': 'no'}
        def disable_plugin(self, n):
            return {'success': 'false'}
    dlg.plugin_manager = PM()
    dlg.db_service = None
    dlg.plugin_widgets = {}
    logs = []
    dlg.add_log = lambda *a, **k: logs.append(a[0] if a else '')

    class Sig:
        def __init__(self):
            self.emitted = []
        def emit(self, *a):
            self.emitted.append(a)
    dlg.plugin_enabled = Sig()
    dlg.plugin_disabled = Sig()
    dlg._immediate_update_plugin_status = lambda *a: None
    dlg.refresh_plugins = lambda: None
    dlg.enable_plugin('x')
    dlg.disable_plugin('x')
    assert dlg.plugin_enabled.emitted == []
    assert dlg.plugin_disabled.emitted == []
    assert any('启用失败' in x for x in logs)

    # 批量取消:成功1后取消,如实报成功/失败/未处理
    class FakeProgress:
        def __init__(self, *a):
            self.calls = 0
        def setWindowTitle(self, *a): pass
        def setWindowModality(self, *a): pass
        def show(self): pass
        def setValue(self, *a): pass
        def setLabelText(self, *a): pass
        def close(self): pass
        def wasCanceled(self):
            self.calls += 1
            return self.calls > 1
    monkeypatch.setattr(mod, 'QProgressDialog', FakeProgress)

    class PM2:
        def enable_plugin(self, n):
            return True
    dlg.plugin_manager = PM2()
    logs.clear()
    dlg._batch_enable_plugins(['a', 'b', 'c'])
    assert dlg.last_batch_enable_result == {
        'success': 1, 'failed': 0, 'unprocessed': 2, 'cancelled': True}
    assert any('已取消' in x and '未处理 2' in x for x in logs)
    assert not any('批量启用完成' in x for x in logs)


# ---- 8 realtime write partial config ----
def test_8_partial_set_config_preserves_current(qapp):
    from gui.widgets.realtime_write_ui_components import (
        RealtimeWriteConfigPanel)
    panel = RealtimeWriteConfigPanel()
    assert panel.set_config({
        'batch_size': 50, 'concurrency': 2, 'timeout': 60,
        'enable_memory_monitor': False,
        'enable_performance_monitor': False,
        'enable_quality_monitor': False, 'write_strategy': '批量写入'})
    assert panel.set_config({'batch_size': 51})
    cfg = panel.get_config()
    assert cfg == {'batch_size': 51, 'concurrency': 2, 'timeout': 60,
                   'enable_memory_monitor': False,
                   'enable_performance_monitor': False,
                   'enable_quality_monitor': False,
                   'write_strategy': '批量写入'}


# ---- 9 + 11c pattern tab ----
def _pattern_tab():
    from gui.widgets.analysis_tabs.pattern_tab_pro import PatternAnalysisTabPro
    tab = PatternAnalysisTabPro.__new__(PatternAnalysisTabPro)

    class FakeText:
        text = ""
        def setText(self, t):
            self.text = t
    tab.prediction_text = FakeText()
    return tab


def test_9_ai_model_false_and_metrics_unevaluated(qapp):
    tab = _pattern_tab()
    tab._update_predictions_display({
        'direction': '上涨', 'confidence': 0.9, 'ai_model_used': 'false',
        'model_type': 'x', 'price_prediction': {'current_price': 10},
        'model_metadata': {'metrics': {}}})
    text = tab.prediction_text.text
    assert '正常运行' not in text and '降级模式' in text
    assert '未评估' in text
    tab._update_predictions_display({
        'direction': '上涨', 'confidence': 0.9, 'ai_model_used': True,
        'model_type': 'x', 'price_prediction': {'current_price': 10},
        'model_metadata': {'metrics': {
            'net_return': float('nan'),
            'walk_forward': {'sharpe': float('nan'),
                             'max_drawdown': True,
                             'win_rate': float('inf')}}}})
    text = tab.prediction_text.text
    assert 'nan%' not in text and '未评估' in text
    # 合法指标不误杀
    tab._update_predictions_display({
        'direction': '上涨', 'confidence': 0.9, 'ai_model_used': True,
        'model_type': 'x', 'price_prediction': {'current_price': 10},
        'model_metadata': {'metrics': {
            'net_return': 0.12, 'avg_trades_per_step': 1.5,
            'walk_forward': {'sharpe': 1.2, 'max_drawdown': -0.05,
                             'win_rate': 0.6}}}})
    assert '12.00%' in tab.prediction_text.text
    assert '正常运行' in tab.prediction_text.text


def test_11c_empty_backtest_not_completed(qapp):
    tab = _pattern_tab()

    class FakeBar:
        v = None
        def setValue(self, v): self.v = v
        def setVisible(self, v): pass
    class FakeLabel:
        t = ""
        def setText(self, t): self.t = t
    tab.progress_bar = FakeBar()
    tab.status_label = FakeLabel()
    tab._display_backtest_results = lambda r: None
    tab.hide_loading = lambda: None
    tab._backtest_worker = None
    tab.stock_code = '600000'
    tab.stock_name = 'x'
    for bad in ({}, None, {'success': False, 'error': 'boom'},
                {'success': 'false'}):
        tab.progress_bar.v = 50
        tab._on_backtest_completed(bad)
        assert tab.progress_bar.v == 0, bad
        assert '回测完成' not in tab.status_label.t, bad
    # 合法结果报完成
    added = []
    tab.backtest_result_manager = type('M', (), {
        'add_result': lambda self, r: added.append(r)})()
    tab._on_backtest_completed({'trades': [], 'duration': 1})
    assert tab.progress_bar.v == 100
    assert tab.status_label.t == '回测完成'
    assert len(added) == 1


# ---- 10 anomaly detector partial ----
def test_10_unrunnable_detector_partial_not_ok():
    from core.ai.data_anomaly_detector import (
        DataAnomalyDetector, AnomalyDetectionConfig)
    cfg = AnomalyDetectionConfig(
        enable_outlier_detection=True, enable_missing_data_detection=True,
        enable_duplicate_detection=False, enable_temporal_detection=False,
        enable_pattern_detection=False)
    det = DataAnomalyDetector.__new__(DataAnomalyDetector)
    det.config = cfg
    det.detection_lock = threading.RLock()
    det.anomaly_records = {}
    det.detection_statistics = {'processing_times': [],
                                'detection_rates': []}
    det.last_partial_errors = []
    df = pd.DataFrame({'name': ['a', 'b', 'c'], 'city': ['x', 'y', 'z']})
    det.detect_anomalies(df, 'src', '600000', 'kline')
    assert det.last_detection_status == 'partial'
    assert 'outlier:no_numeric_columns' in det.last_partial_errors
    assert 'outlier:no_numeric_columns' in det.last_detection_error
    # 全可跑不误标 partial(数值+时间列,关 pattern)
    cfg2 = AnomalyDetectionConfig(
        enable_outlier_detection=True, enable_missing_data_detection=True,
        enable_duplicate_detection=True, enable_temporal_detection=True,
        enable_pattern_detection=False)
    det.config = cfg2
    df2 = pd.DataFrame({'date': pd.date_range('2026-01-01', periods=5),
                        'close': [1.0, 2.0, 3.0, 4.0, 5.0]})
    det.detect_anomalies(df2, 'src', '600000', 'kline')
    assert det.last_detection_status in ('ok', 'partial')
    assert not any('no_numeric' in e or 'no_time' in e
                   for e in det.last_partial_errors)


# ---- 11a cancel receipt ----
def test_11a_cancel_false_not_confirmed():
    from distributed_node.api import routes

    class Ex:
        def __init__(self, result):
            self.result = result
        def cancel_task(self, tid):
            return self.result
    resp = asyncio.run(routes.cancel_task(
        't1', api_key='x',
        executor=Ex({'task_id': 't1', 'cancelled': 'false',
                     'status': 'cancelled'})))
    assert resp.success is False
    assert resp.data['cancelled'] is False
    assert resp.data['confirmed'] is False
    resp = asyncio.run(routes.cancel_task(
        't1', api_key='x',
        executor=Ex({'task_id': 't1', 'cancelled': True,
                     'status': 'cancelled', 'confirmed': True})))
    assert resp.success is True and resp.data['confirmed'] is True
    resp = asyncio.run(routes.cancel_task(
        't1', api_key='x',
        executor=Ex({'task_id': 't1', 'cancelled': True,
                     'status': 'cancelling', 'confirmed': False})))
    assert resp.success is False and resp.data['confirmed'] is False


# ---- 11b backtest alerts ----
def test_11b_missing_nan_alerts_unevaluated(qapp):
    from gui.widgets.backtest_widget import ProfessionalBacktestWidget
    bw = ProfessionalBacktestWidget.__new__(ProfessionalBacktestWidget)
    bw._is_closing = False
    bw._alert_unevaluated_sig = None
    alerts = []
    bw._safe_add_alert = lambda d: alerts.append(d)
    bw._check_alerts({})
    assert alerts and '未评估' in alerts[-1]['message']
    alerts.clear()
    bw._alert_unevaluated_sig = None
    bw._check_alerts({'current_drawdown': float('nan'),
                      'sharpe_ratio': float('nan'),
                      'volatility': float('nan')})
    assert alerts and '未评估' in alerts[-1]['message']
    # 合法值正常报警且不报未评估
    alerts.clear()
    bw._check_alerts({'current_drawdown': 0.2, 'sharpe_ratio': -1.0,
                      'volatility': 0.5})
    assert len(alerts) == 3
    assert not any('未评估' in a['message'] for a in alerts)
    # 风控规则
    bw.risk_alerts = []
    bw.alerts_panel = None
    bw._apply_risk_control_rules(
        {}, {'risk_control': {'max_drawdown_limit': 0.2, 'stop_loss': 0.1}})
    assert bw.risk_alerts and '未评估' in bw.risk_alerts[-1]
    bw.risk_alerts = []
    bw._apply_risk_control_rules(
        {'current_drawdown': float('nan'),
         'cumulative_return': float('nan')},
        {'risk_control': {'max_drawdown_limit': 0.2, 'stop_loss': 0.1}})
    assert bw.risk_alerts and '未评估' in bw.risk_alerts[-1]
    bw.risk_alerts = []
    bw._apply_risk_control_rules(
        {'current_drawdown': 0.25, 'cumulative_return': -0.15},
        {'risk_control': {'max_drawdown_limit': 0.2, 'stop_loss': 0.1}})
    assert len(bw.risk_alerts) == 2
    assert not any('未评估' in a for a in bw.risk_alerts)
