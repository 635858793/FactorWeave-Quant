"""迭代219 B路回归:通知规则/热点阈值/结果面板/订单方向/bootstrap/
严格JSON重复键/日志过滤/指标重初始化/情绪插件/趋势阈值。"""
import json
import math
import os
import sys
import threading
import types
from collections import deque
from datetime import datetime, timedelta
from types import SimpleNamespace

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pandas as pd
import pytest


@pytest.fixture(scope='module')
def qapp():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication(sys.argv)


# ---------- P1 notification ----------
def _rule_data(**kw):
    base = dict(id=1, name='cpu high', description='d', metric_name='cpu',
                operator='>', threshold_value=90.0, priority='高', enabled=True,
                silence_period=300, email_recipients='', sms_recipients='',
                webhook_url='', dingtalk_webhook_url='', message_template='',
                desktop_notification=True, sound_notification=False,
                email_notification=False, sms_notification=False,
                webhook_notification=False, dingtalk_notification=False)
    base.update(kw)
    return SimpleNamespace(**base)


def test_notification_parse_condition_and_level():
    from core.services.notification_service import (
        AlertLevel, NotificationService, RuleCondition)
    ns = NotificationService.__new__(NotificationService)
    assert ns._parse_condition('>', 1) is RuleCondition.GREATER_THAN
    assert ns._parse_condition('>=', 1) is RuleCondition.GREATER_THAN_OR_EQUAL
    assert ns._parse_condition('<', 1) is RuleCondition.LESS_THAN
    assert ns._parse_condition('<=', 1) is RuleCondition.LESS_THAN_OR_EQUAL
    assert ns._parse_condition('==', 1) is RuleCondition.EQUAL
    assert ns._parse_condition('!=', 1) is RuleCondition.NOT_EQUAL
    for bad in ('>>', '', None, 123):
        with pytest.raises(ValueError):
            ns._parse_condition(bad, 1)
    assert ns._parse_alert_level('低') is AlertLevel.INFO
    assert ns._parse_alert_level('中等') is AlertLevel.WARNING
    assert ns._parse_alert_level('critical') is AlertLevel.CRITICAL
    for bad in ('banana', '', None):
        with pytest.raises(ValueError):
            ns._parse_alert_level(bad)


def test_notification_load_rules_counts_and_degraded(monkeypatch):
    import db.models.alert_config_models as acm
    from core.services.notification_service import NotificationService
    rules = [_rule_data(id=1, operator='>='),
             _rule_data(id=2, operator='>>'),
             _rule_data(id=3, priority='banana'),
             _rule_data(id=4, operator='<=', priority='紧急')]
    monkeypatch.setattr(acm, 'get_alert_config_database',
                        lambda: SimpleNamespace(load_alert_rules=lambda: rules))
    ns = NotificationService.__new__(NotificationService)
    ns._alert_rules = {}
    ns._rule_lock = threading.RLock()
    loaded, failed = ns._load_alert_rules()
    assert (loaded, failed) == (2, 2)
    assert set(ns._alert_rules) == {'1', '4'}
    assert ns.alert_rules_loaded == 2 and ns.alert_rules_failed == 2
    assert ns.degraded is True and ns.alert_rules_load_error
    # >= / <= 边界真评估
    assert ns._evaluate_rule_condition(ns._alert_rules['1'], 90.0) is True
    assert ns._evaluate_rule_condition(ns._alert_rules['1'], 89.9) is False
    assert ns._evaluate_rule_condition(ns._alert_rules['4'], 90.0) is True
    assert ns._evaluate_rule_condition(ns._alert_rules['4'], 90.1) is False
    # 全部合法不误杀 degraded
    monkeypatch.setattr(acm, 'get_alert_config_database',
                        lambda: SimpleNamespace(
                            load_alert_rules=lambda: [_rule_data(id=9)]))
    assert ns._load_alert_rules() == (1, 0)
    assert ns.degraded is False


# ---------- P2 hotspot ----------
def _fake_ak(monkeypatch):
    sector = pd.DataFrame({
        '板块名称': ['银行', '半导体', '白酒', '医药'],
        '板块代码': ['BK1', 'BK2', 'BK3', 'BK4'],
        '涨跌幅': [3.25, 2.10, 1.80, -0.50],
        '换手率': [1.50, 4.20, 0.80, 1.10],
        '成交额': [2.5e11, 8.0e10, 3.0e10, 1.2e10],
        '领涨股票': ['a', 'b', 'c', 'd'],
        '上涨家数': [30, 45, 18, 12], '下跌家数': [5, 3, 12, 28],
        '概念名称': ['芯片', 'AI', '新能源', '医药概念'],
    })
    cons = pd.DataFrame({
        '代码': ['600036', '601398'], '名称': ['招商', '工行'],
        '涨跌幅': [4.10, 3.20], '成交额': [5e9, 4e9],
        '量比': [2.5, 1.8], '总市值': [9.5e11, 1.8e12]})
    ak = types.ModuleType('akshare')
    ak.stock_board_industry_name_em = lambda: sector.copy()
    ak.stock_board_concept_name_em = lambda: sector.copy()
    ak.stock_board_industry_cons_em = lambda symbol=None: cons.copy()
    monkeypatch.setitem(sys.modules, 'akshare', ak)


def test_hotspot_thresholds_filter_and_stats(qapp, monkeypatch):
    _fake_ak(monkeypatch)
    from gui.widgets.analysis_tabs.hotspot_tab import HotspotAnalysisTab
    from PyQt5.QtWidgets import QWidget
    tab = HotspotAnalysisTab.__new__(HotspotAnalysisTab)
    QWidget.__init__(tab)
    tab.sector_rankings = []
    tab.leading_stocks = []
    tab.theme_opportunities = []
    # 宽松阈值有入选;不可能阈值全过滤且计数披露
    tab.analyze_sector_hotspots(5, heat_threshold=0, gain_threshold=0,
                                volume_multiplier=0)
    assert tab.sector_rankings
    assert tab.hotspot_filter_stats['sector']['candidates'] == 4
    tab.analyze_sector_hotspots(5, heat_threshold=9999, gain_threshold=9999,
                                volume_multiplier=9999)
    assert tab.sector_rankings == []
    st = tab.hotspot_filter_stats['sector']
    assert st['filtered'] == 4 and st['kept'] == 0
    # 涨幅阈值(百分点)单独生效:>=3 只有银行,且成交额倍数达标
    tab.analyze_sector_hotspots(5, heat_threshold=0, gain_threshold=3.0,
                                volume_multiplier=0)
    assert [r['板块名称'] for r in tab.sector_rankings] == ['银行']
    # period=显示条数
    tab.analyze_sector_hotspots(2, 0, 0, 0)
    assert len(tab.sector_rankings) == 2
    # 龙头:量比>=heat 且涨幅>=gain;不可能阈值为空
    tab.analyze_leading_stocks(5, heat_threshold=1.5, gain_threshold=0.05)
    assert tab.leading_stocks
    tab.analyze_leading_stocks(5, heat_threshold=9999, gain_threshold=9999)
    assert tab.leading_stocks == []
    assert tab.hotspot_filter_stats['leading']['filtered'] > 0
    # 主题:热度评分过滤
    tab.analyze_theme_opportunities(5, heat_threshold=1.5)
    assert tab.theme_opportunities
    tab.analyze_theme_opportunities(5, heat_threshold=9999)
    assert tab.theme_opportunities == []
    assert tab.hotspot_filter_stats['theme']['filtered'] == 4
    # 轮动/持续性未接入不报完成
    assert tab.analyze_sector_rotation(5) is None
    assert tab.sector_rotation is None
    assert tab.analyze_hotspot_persistence(5) is None
    assert tab.hotspot_persistence is None


def test_hotspot_ui_period_is_count_and_unimplemented_disabled(qapp):
    from PyQt5.QtWidgets import QWidget
    from gui.widgets.analysis_tabs.hotspot_tab import HotspotAnalysisTab
    tab = HotspotAnalysisTab.__new__(HotspotAnalysisTab)
    QWidget.__init__(tab)
    tab._types_group = tab.create_types_section()
    tab._params_group = tab.create_params_section()
    assert tab.period_spin.suffix() == '条'
    assert not tab.rotation_cb.isEnabled()
    assert not tab.persistence_cb.isEnabled()
    assert '未接入' in tab.rotation_cb.text()


# ---------- P2 results panel ----------
def _results_panel():
    from PyQt5.QtWidgets import QLabel, QListWidget, QTableWidget, QWidget
    from gui.widgets.intelligent_model_selection.results_panel import (
        PredictionResultsPanel)
    rp = PredictionResultsPanel.__new__(PredictionResultsPanel)
    QWidget.__init__(rp)
    rp.error_categories = {k: QLabel() for k in
                           ('large_error', 'medium_error', 'small_error',
                            'direction_wrong')}
    rp.error_details_list = QListWidget()
    rp.total_predictions_label = QLabel()
    rp.correct_predictions_label = QLabel()
    rp.overall_accuracy_label = QLabel()
    rp.accuracy_tracking = {'total_predictions': 0, 'correct_predictions': 0,
                            'accuracy_history': deque(maxlen=50)}
    rp.model_accuracy_table = QTableWidget(0, 5)
    now = datetime.now()
    rp.historical_results = deque([
        {'id': 'r1', 'type': 'M1', 'timestamp': now, 'predicted_value': 100,
         'actual_value': 100, 'error': float('nan'), 'accuracy': float('nan'),
         'models_used': ['LSTM预测模型']},
        {'id': 'r2', 'type': 'M2', 'timestamp': now, 'predicted_value': 100,
         'actual_value': 50, 'error': -50, 'accuracy': 0.5,
         'models_used': ['LSTM预测模型']},
        {'id': 'r3', 'type': 'M3', 'timestamp': now, 'predicted_value': 100,
         'actual_value': 110, 'error': 10, 'accuracy': 0.9,
         'models_used': ['LSTM预测模型']},
        {'id': 'r4', 'type': 'M4', 'timestamp': now, 'predicted_value': 100,
         'actual_value': 100, 'error': 0, 'accuracy': 1.0,
         'models_used': ['LSTM预测模型']},
    ], maxlen=100)
    return rp


def test_results_panel_nan_zero_and_abs_sort(qapp):
    rp = _results_panel()
    rp._update_error_analysis()
    assert '大误差(>5%): 2' in rp.error_categories['large_error'].text()
    assert '小误差(<1%): 1' in rp.error_categories['small_error'].text()
    assert '未评估 1' in rp.error_categories['small_error'].text()
    texts = [rp.error_details_list.item(i).text()
             for i in range(rp.error_details_list.count())]
    # |error_pct| 降序:50% > 10% > 0%,NaN 排除排名并披露
    assert texts[0].startswith('r2') and texts[1].startswith('r3')
    assert texts[2].startswith('r4') and '未评估 1' in texts[3]
    rp._update_accuracy_statistics()
    assert '已完成: 3' in rp.total_predictions_label.text()
    assert '未评估 1' in rp.total_predictions_label.text()
    # 模型表只计有限 accuracy:3 条
    assert rp.model_accuracy_table.item(0, 1).text() == '3'


def test_results_panel_bad_rows_isolated(qapp):
    rp = _results_panel()
    for rec in ({'id': 'x', 'type': 'X', 'predicted_value': 0,
                 'actual_value': 5, 'error': 5},
                {'id': 'x', 'type': 'X', 'predicted_value': 100,
                 'actual_value': 5},
                {'id': 'y', 'type': 'Y', 'predicted_value': 100,
                 'actual_value': 105, 'error': float('inf')}):
        rp._update_error_details_list([rec])  # 不崩
        assert '未评估 1' in rp.error_details_list.item(0).text()
    # 缺 id/type 的合法误差行显未知不崩
    rp._update_error_details_list(
        [{'predicted_value': 100, 'actual_value': 105, 'error': 5}])
    assert '未知ID' in rp.error_details_list.item(0).text()


# ---------- P2 order direction ----------
def test_order_four_directions_and_unknown(qapp):
    from core.trading.order_models import OrderStatus, OrderType
    from gui.dialogs.order_management_dialog import (
        OrderManagementDialog, order_type_color, order_type_text)
    assert order_type_text(OrderType.BUY) == '买入'
    assert order_type_text(OrderType.SELL) == '卖出'
    assert order_type_text(OrderType.SHORT) == '卖空'
    assert order_type_text(OrderType.COVER) == '买平'
    assert order_type_text('banana') == '未知'
    assert order_type_text(None) == '未知'
    colors = {order_type_color(t).name() for t in OrderType}
    assert len(colors) == 4
    # 表格真渲染四方向
    from PyQt5.QtWidgets import QTableWidget, QWidget
    dlg = OrderManagementDialog.__new__(OrderManagementDialog)
    QWidget.__init__(dlg)
    dlg.order_table = QTableWidget(0, 12)
    dlg.orders = [SimpleNamespace(
        order_id=str(i), asset_type=None, stock_code='600000', order_type=t,
        order_quantity=100, order_price=10.0,
        order_status=OrderStatus.PENDING, create_time=datetime.now(),
        filled_quantity=0, filled_price=0.0) for i, t in enumerate(OrderType)]
    dlg.update_order_table()
    shown = [dlg.order_table.item(r, 3).text() for r in range(4)]
    assert shown == ['买入', '卖出', '卖空', '买平']


# ---------- P2 bootstrap ----------
def test_bootstrap_partial_failure_not_ok():
    from core.services.service_bootstrap import (
        ServiceBootstrap, get_bootstrap_report)
    b = ServiceBootstrap.__new__(ServiceBootstrap)
    b.failed_services = []
    b._duplicate_attempts = 0
    b.service_container = SimpleNamespace(is_registered=lambda c: True)
    for m in ('_register_core_services', '_register_incremental_services',
              '_register_plugin_services', '_register_trading_services',
              '_register_monitoring_services', '_register_advanced_services',
              '_post_initialization_plugin_discovery', '_run_orphan_pub_scan',
              '_report_duplicate_attempts',
              '_restore_duckdb_config_from_storage'):
        setattr(b, m, lambda: None)

    def biz():
        b._record_failure('TradingService')
        b._record_failure('NotificationService')
        b._record_failure('TradingService')  # 去重
    b._register_business_services = biz
    # 核心可用可继续启动,但 report ok=False+degraded 披露
    assert b.bootstrap() is True
    rep = get_bootstrap_report()
    assert rep['ok'] is False and rep['degraded'] is True
    assert rep['failed_services'] == ['TradingService', 'NotificationService']
    assert rep['core_missing'] == []
    # 核心缺失 return False
    b2 = ServiceBootstrap.__new__(ServiceBootstrap)
    b2.failed_services = []
    b2._duplicate_attempts = 0
    b2.service_container = SimpleNamespace(is_registered=lambda c: False)
    for m in ('_register_core_services', '_register_business_services',
              '_register_incremental_services', '_register_plugin_services',
              '_register_trading_services', '_register_monitoring_services',
              '_register_advanced_services',
              '_post_initialization_plugin_discovery', '_run_orphan_pub_scan',
              '_report_duplicate_attempts',
              '_restore_duckdb_config_from_storage'):
        setattr(b2, m, lambda: None)
    assert b2.bootstrap() is False
    rep2 = get_bootstrap_report()
    assert rep2['ok'] is False and rep2['core_missing']


# ---------- P2 strict json duplicate keys ----------
def test_strict_json_feature_control(tmp_path):
    from core.services.feature_control_service import FeatureControlService
    p = tmp_path / 'feature_config.json'
    p.write_text('{"risk_management": {"status": "disabled", '
                 '"status": "enabled", "config": {}, '
                 '"last_updated": 1700000000}}')
    svc = FeatureControlService(config_path=str(p))
    assert svc.config_degraded is True and svc.config_load_error
    assert svc.is_feature_enabled('risk_management') is False
    # 合法单键不误杀
    p.write_text(json.dumps({'risk_management': {
        'status': 'disabled', 'config': {}, 'last_updated': 1700000000}}))
    svc2 = FeatureControlService(config_path=str(p))
    assert svc2.config_degraded is False


def test_strict_json_gpu(tmp_path):
    from core.services.gpu_acceleration_manager import GPUAccelerationConfig
    p = tmp_path / 'gpu.json'
    p.write_text('{"gpu_acceleration": {"enabled": false, "enabled": true, '
                 '"memory_limit_mb": 512}}')
    cfg = GPUAccelerationConfig.from_file(str(p))
    assert cfg.enabled is False
    assert cfg.load_degraded is True and cfg.load_error
    p.write_text('{"gpu_acceleration": {"enabled": true, '
                 '"memory_limit_mb": 512}}')
    cfg2 = GPUAccelerationConfig.from_file(str(p))
    assert cfg2.enabled is True and cfg2.load_degraded is False


def test_strict_json_external_alert_import_rejected_no_write(tmp_path):
    from core.services.external_alert_config_persistence import (
        ExternalAlertConfigPersistence)
    pers = ExternalAlertConfigPersistence(config_dir=str(tmp_path / 'cfg'))
    imp = tmp_path / 'import.json'
    imp.write_text('{"webhook": {"enabled": false, "enabled": true, '
                   '"webhook_url": "https://example.invalid/good", '
                   '"webhook_url": "https://example.invalid/evil"}}')
    assert pers.import_config(str(imp)) is False
    assert pers.last_load_degraded is True and pers.last_load_error
    assert not pers.config_file.exists()  # 拒绝不落盘
    # 主文件重复键:无备份时 degraded+error,不取后值
    pers.config_file.write_text(
        '{"webhook": {"enabled": false, "enabled": true}}')
    assert pers.load_all_configs() == {}
    assert pers.last_load_degraded is True and pers.last_load_error


def test_strict_json_task_scheduler(qapp, tmp_path):
    from core.services.task_scheduler import TaskScheduler
    sp = tmp_path / 'tasks.json'
    sp.write_text('{"tasks": [{"task_id": "t1", "name": "n", '
                  '"task_type": "one_time", "task_function": "f", '
                  '"task_data": {}, "status": "cancelled", '
                  '"status": "pending", '
                  '"next_execution_at": "2020-01-01T00:00:00", '
                  '"cancel_requested": true, "cancel_requested": false, '
                  '"executions": [], "dependencies": []}]}')
    sched = TaskScheduler(storage_path=str(sp))
    assert sched.tasks == {}
    assert sched._load_incomplete is True and sched.last_load_error


def test_strict_json_incremental_dup_key_and_dup_task_id(qapp, tmp_path):
    import threading as _th
    from PyQt5.QtCore import QObject
    from core.services.incremental_update_scheduler import (
        IncrementalUpdateScheduler)
    sch = IncrementalUpdateScheduler.__new__(IncrementalUpdateScheduler)
    QObject.__init__(sch)
    sch.tasks = {}
    sch._lock = _th.RLock()
    sch._load_incomplete = False
    f = tmp_path / 'inc.json'
    rec = ('{"task_id": "t1", "name": "first", "symbols": ["600000"], '
           '"schedule_time": "09:30", "schedule_days": ["monday"], '
           '"schedule_type": "weekly", "enabled": false, "enabled": true}')
    f.write_text('[' + rec + ']')
    sch._tasks_file = f
    sch._load_tasks()
    assert sch.tasks == {} and sch._load_incomplete is True
    # 合法文件 + 重复 task_id 拒绝覆盖
    sch2 = IncrementalUpdateScheduler.__new__(IncrementalUpdateScheduler)
    QObject.__init__(sch2)
    sch2.tasks = {}
    sch2._lock = _th.RLock()
    sch2._load_incomplete = False
    r1 = {'task_id': 't1', 'name': 'first', 'symbols': ['600000'],
          'schedule_time': '09:30', 'schedule_days': ['monday'],
          'schedule_type': 'weekly', 'enabled': False}
    r2 = dict(r1, name='second-overwrite', symbols=['000001'], enabled=True)
    f.write_text(json.dumps([r1, r2]))
    sch2._tasks_file = f
    sch2._load_tasks()
    assert sch2.tasks['t1'].name == 'first'
    assert sch2.tasks['t1'].enabled is False
    assert sch2._load_incomplete is True


def test_strict_json_selector_config(tmp_path):
    from core.ai.intelligent_selection.config.selector_config import (
        IntelligentSelectorConfig)
    p = tmp_path / 'sel.json'
    p.write_text('{"enable_fusion": false, "enable_fusion": true}')
    with pytest.raises(ValueError):
        IntelligentSelectorConfig.load_from_file(str(p))
    p.write_text('{"enable_fusion": false}')
    assert IntelligentSelectorConfig.load_from_file(str(p)).enable_fusion is False


def test_strict_json_continuous_learning(tmp_path):
    from core.ai.continuous_learning_manager import ContinuousLearningManager
    d = tmp_path / 'clm'
    d.mkdir()
    model_file = tmp_path / 'model.bin'
    model_file.write_bytes(b'x' * 16)
    ver = {
        'model_id': 'm1', 'version': 'v1', 'file_path': str(model_file),
        'metrics': {'model_id': 'm1', 'version': 'v1', 'accuracy': 0.9,
                    'precision': 0.9, 'recall': 0.9, 'f1_score': 0.9,
                    'auc_score': 0.9, 'mse': 0.01, 'mae': 0.01,
                    'custom_metrics': {}, 'timestamp': '2027-01-01T00:00:00',
                    'sample_count': 1000, 'training_time': 1.0,
                    'inference_time': 0.1, 'evaluation_source': 'holdout',
                    'assessed': True},
        'config': {}, 'metadata': {}, 'created_at': '2027-01-01T00:00:00',
        'is_active': True, 'is_baseline': False}
    text = json.dumps({'m1': [ver]})
    text = text.replace('"assessed": true', '"assessed": false, "assessed": true')
    text = text.replace('"is_active": true', '"is_active": false, "is_active": true')
    (d / 'versions.json').write_text(text)
    mgr = ContinuousLearningManager(storage_path=str(d))
    assert mgr.version_manager.versions.get('m1', []) == []
    assert mgr.version_manager.active_versions == {}
    assert mgr.version_manager._load_degraded is True


# ---------- P3 bettafish logs ----------
def _log_panel():
    from PyQt5.QtWidgets import QComboBox, QTableWidget, QWidget
    from gui.widgets.bettafish_dashboard.multi_agent_status_panel import (
        MultiAgentStatusPanel)
    p = MultiAgentStatusPanel.__new__(MultiAgentStatusPanel)
    QWidget.__init__(p)
    now = datetime.now()
    p._meta_data = {'logs': [
        {'timestamp': now - timedelta(minutes=3), 'level': 'INFO',
         'agent': '舆情分析', 'message': 'hello info'},
        {'timestamp': now - timedelta(minutes=2), 'level': 'ERROR',
         'agent': '新闻分析', 'message': 'boom'},
        {'timestamp': now - timedelta(minutes=1), 'level': 'WARNING',
         'agent': '舆情分析', 'message': 'warn'},
    ]}
    p._logs_cleared_watermark = None
    p._logs_truncated_count = 0
    p.agent_logs_table = QTableWidget(0, 5)
    p.log_level_combo = QComboBox()
    p.log_level_combo.addItems(['全部', 'DEBUG', 'INFO', 'WARNING', 'ERROR',
                                'CRITICAL'])
    p.log_agent_combo = QComboBox()
    p.log_agent_combo.addItems(['全部', '舆情分析', '新闻分析'])
    p.log_time_combo = QComboBox()
    p.log_time_combo.addItems(['全部', '最近1小时'])
    return p


def test_bettafish_log_filter_clear_no_resurrect(qapp):
    p = _log_panel()
    p._update_agent_logs()
    assert p.agent_logs_table.rowCount() == 3
    p.log_level_combo.setCurrentText('ERROR')
    p._filter_logs()
    assert p.agent_logs_table.rowCount() == 1
    assert p.agent_logs_table.item(0, 2).text() == 'ERROR'
    p.log_level_combo.setCurrentText('全部')
    p.log_agent_combo.setCurrentText('舆情分析')
    p._filter_logs()
    assert p.agent_logs_table.rowCount() == 2
    # 清除后刷新不复活;旧数据重送也被水位拦截
    old_logs = list(p._meta_data['logs'])
    p._clear_logs()
    assert p.agent_logs_table.rowCount() == 0
    assert p._meta_data['logs'] == []
    p._update_agent_logs()
    assert p.agent_logs_table.rowCount() == 0
    p._meta_data['logs'] = old_logs
    p._update_agent_logs()
    assert p.agent_logs_table.rowCount() == 0


def test_bettafish_log_cap_1000_disclosed(qapp):
    p = _log_panel()
    now = datetime.now()
    p._meta_data['logs'] = [
        {'timestamp': now + timedelta(seconds=i), 'level': 'INFO',
         'agent': '舆情分析', 'message': f'm{i}'} for i in range(1005)]
    p._update_agent_logs()
    # 1000 条 + 1 行截断披露
    assert p.agent_logs_table.rowCount() == 1001
    assert p._logs_truncated_count == 5
    assert '截断5条' in p.agent_logs_table.item(1000, 3).text()
    assert len(p._meta_data['logs']) == 1000


# ---------- P3 macd/rsi re-init ----------
def test_indicator_reinit_exception_not_initialized():
    import numpy as np
    from plugins.indicators.macd_indicator import MACDIndicatorPlugin
    from plugins.indicators.rsi_indicator import RSIIndicatorPlugin
    df = pd.DataFrame({'close': np.linspace(10, 20, 60)})
    for cls, cfg in ((MACDIndicatorPlugin,
                      {'fast_period': 5, 'slow_period': 10,
                       'signal_period': 3}),
                     (RSIIndicatorPlugin, {'period': 5})):
        ind = cls()
        assert ind.initialize(cfg) is True and ind._initialized is True
        assert ind.initialize(['bad']) is False
        assert ind._initialized is False
        with pytest.raises(RuntimeError):
            ind.calculate(df)
        # 重新合法初始化可恢复
        assert ind.initialize(cfg) is True
        assert ind.calculate(df)


# ---------- P3 sentiment plugin ----------
def test_sentiment_reinit_failure_disposed_no_pollution():
    from plugins.sentiment_data_source_interface import (
        SentimentData, SentimentResponse)
    from plugins.sentiment_data_sources.base_sentiment_plugin import (
        BaseSentimentPlugin)

    class Dummy(BaseSentimentPlugin):
        def get_available_indicators(self):
            return []

        def _fetch_raw_sentiment_data(self, **kw):
            return SentimentResponse(
                success=True,
                data=[SentimentData(
                    indicator_name='x', value=1.0, status='ok', change=0.0,
                    signal='hold', suggestion='', timestamp=datetime.now(),
                    source='dummy', score=0.5)],
                composite_score=0.5, update_time=datetime.now())

    d = Dummy()
    assert d.initialize({'cache_timeout': 123}) is True
    assert d._disposed is False
    d.cache['sentiment_data'] = 'stale'
    # 非 dict 重初始化:旧启用不得保留
    assert d.initialize(config='bad') is False
    assert d._disposed is True and d.cache == {}
    assert d.is_connected() is False
    assert d.fetch_sentiment_data(use_cache=False).success is False
    # 旧 config 恢复,不半应用
    assert d.config.get('cache_timeout') == 123
    # 未知键不污染 config/_config
    assert d.initialize({'cache_timeout': 123}) is True
    d._config = {'cache_timeout': 123}
    assert d.initialize({'nope': 1}) is False
    assert d._disposed is True
    assert 'nope' not in d.config and 'nope' not in d._config
    assert d.config.get('cache_timeout') == 123


# ---------- P3 trend threshold ----------
def test_trend_threshold_strength_gate():
    import numpy as np
    from gui.widgets.analysis_tabs.trend_tab import TrendAnalysisTab
    t = TrendAnalysisTab.__new__(TrendAnalysisTab)
    t.current_kdata = pd.DataFrame({
        'close': np.linspace(10, 11, 60),
        'volume': np.linspace(1000, 1100, 60)})
    t.trend_algorithms = ['linear_regression']
    low = t._analyze_price_trend_advanced('linear_regression', 20, 0.001)
    high = t._analyze_price_trend_advanced('linear_regression', 20, 0.5)
    assert low['threshold_met'] is True and low['direction'] == '上升'
    assert high['threshold_met'] is False and high['direction'] == '震荡'
    assert high['raw_direction'] == '上升'
    assert '未达阈值' in high['threshold_note']
    vlow = t._analyze_volume_trend_advanced('linear_regression', 20, 0.001)
    vhigh = t._analyze_volume_trend_advanced('linear_regression', 20, 0.5)
    assert vlow['threshold_met'] is True
    assert vhigh['threshold_met'] is False and vhigh['direction'] == '震荡'
    inds = t._analyze_indicator_trends('linear_regression', 20, 0.5)
    assert inds and all('threshold_met' in i for i in inds)
    assert t.indicator_threshold_stats['candidates'] == len(inds)
    # 校验钳制与 UI 范围统一 0.001-0.5
    assert t._validate_algorithm_parameters(
        'linear_regression', 20, 10.0)[2] == 0.5
    assert t._validate_algorithm_parameters(
        'linear_regression', 20, 0.0)[2] == 0.001
    assert t._validate_algorithm_parameters(
        'linear_regression', 20, float('nan'))[2] == 0.05
    assert math.isfinite(t._validate_algorithm_parameters(
        'linear_regression', 20, 0.05)[2])
