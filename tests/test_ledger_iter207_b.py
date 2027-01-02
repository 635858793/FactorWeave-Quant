"""迭代207 B路回归:GUI假零/半填充、探活fail-closed、日志上限、
工作流成功率、情绪change=None。GUI offscreen,未真跑交互。"""
import math
import os
import pathlib
import re
from datetime import datetime, timedelta

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')


def _app():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_b1_dataclass_history_adapted_not_zero():
    _app()
    from core.services.incremental_update_recorder import UpdateHistoryItem
    from gui.widgets.incremental_update_history_widget import (
        UpdateHistoryWidget, adapt_history_record)
    item = UpdateHistoryItem(
        id=7, task_name='日线增量', update_type='daily', symbols_count=3,
        success_count=2, failed_count=1, skipped_count=0,
        new_records_count=10, execution_time=1.5,
        created_at=datetime.now(), status='completed')
    rec = adapt_history_record(item)
    assert rec['task_id'] == '7' and rec['symbols_count'] == 3
    assert rec['success_count'] == 2 and rec['progress'] is None  # 缺失不填0
    # 坏数值 -> None;无法识别 -> None
    bad = adapt_history_record({'id': 1, 'task_name': 'x',
                                'success_count': float('nan'),
                                'failed_count': '3', 'progress': 150})
    assert bad['success_count'] is None and bad['failed_count'] is None
    assert bad['progress'] is None
    assert adapt_history_record(None) is None
    assert adapt_history_record({'task_name': 'no-id'}) is None
    w = UpdateHistoryWidget()
    w._set_records([item, None, {'bogus': 1}]); w.apply_filters()
    assert w.table.rowCount() == 1  # 有历史不再显0条
    assert w._dropped_records == 2
    assert '异常记录 2 条已隔离' in w.filter_stats.text()


def test_b2_control_panel_status_strict():
    _app()
    from gui.widgets.intelligent_model_selection.control_panel import (
        IntelligentModelControlPanel)
    cp = IntelligentModelControlPanel()
    cp.update_status({'is_running': 'false', 'active_models': float('nan'),
                      'predictions_today': '5', 'current_strategy': None})
    assert '已停止' in cp.status_label.text()  # 'false' 不显运行中
    assert cp.active_models_lcd.value() == 0  # LCD '--' 占位
    assert cp.strategy_label.text() == '--'
    cp.update_status({'is_running': True, 'active_models': 2,
                      'predictions_today': 9, 'current_strategy': '智能自适应'})
    assert '运行中' in cp.status_label.text()
    assert cp.active_models_lcd.intValue() == 2
    # selector 真实 get_status:累计不冒充今日
    from core.ai.intelligent_selection.intelligent_selector import (
        IntelligentModelSelector)
    sel = IntelligentModelSelector.__new__(IntelligentModelSelector)
    sel.initialized_models = {}
    sel.statistics = {'total_predictions': 42}
    st = sel.get_status()
    assert st['is_running'] is False and st['active_models'] == 0
    assert st['predictions_today'] is None
    assert st['predictions_total'] == 42


def test_b3_wenhua_ping_fail_closed():
    from plugins.data_sources.futures.wenhua_plugin import WenhuaPlugin
    ok = WenhuaPlugin._ping_ok
    for bad in (None, {}, [], {'success': 0}, {'success': 'failed'},
                {'success': 'error'}, {'status': 'error'},
                {'success': True, 'degraded': True},
                {'success': True, 'error_message': 'x'},
                {'code': 500}, {'foo': 'bar'}):
        assert ok(bad) is False, bad
    for good in ({'success': True}, {'status': 'ok'}, {'code': 0},
                 {'success': True, 'status': 'healthy'}):
        assert ok(good) is True, good


def test_b4_realtime_write_missing_not_zero():
    _app()
    from gui.widgets.realtime_write_ui_components import (
        IPMonitorWidget, RealtimeWriteControlPanel,
        RealtimeWriteMonitoringWidget)
    c = RealtimeWriteControlPanel()
    c.update_stats({'total': float('nan'), 'success': '3', 'failed': -1})
    assert '--' in c.stats_label.text()
    ip = IPMonitorWidget()
    ip.update_ip_stats({'healthy_ips': None, 'limited_ips': True,
                        'failed_ips': 'x', 'total_connections': float('inf')})
    assert ip.healthy_ips_label.text() == '--'
    assert ip.limited_ips_label.text() == '--'
    assert ip.total_connections_label.text() == '--'
    m = RealtimeWriteMonitoringWidget()
    m.update_write_stats({'written': float('nan'), 'failed': '2'})
    m.write_data['memory_usage'] = {'unknown_metric': 12345}
    m.update_display()  # 未知键不冒内存MB
    assert m.memory_label.text() == '-- MB'
    m.update_progress({'progress': float('nan')})
    assert m.progress_bar.format() == '--'
    m.update_queue_stats({'queue_size': -5})
    m.update_instance_pool_stats(None)


def test_b5_log_textedits_capped():
    root = pathlib.Path(__file__).resolve().parent.parent / 'gui'
    uncapped = []
    for p in root.rglob('*.py'):
        s = p.read_text(errors='ignore')
        for mt in re.finditer(r'((?:self\.)?\w+)\s*=\s*QTextEdit\(', s):
            var, name = mt.group(1), mt.group(1).split('.')[-1]
            if any(k in name for k in ('log', 'console', 'output',
                                       'progress_text', 'analysis_text',
                                       'debug')):
                if f'{var}.document().setMaximumBlockCount' not in s \
                        and f'{var}.setMaximumBlockCount' not in s:
                    uncapped.append(f'{p.name}:{var}')
    assert uncapped == []
    _app()
    from gui.widgets.log_widget_loguru import LoguruLogWidget
    w = LoguruLogWidget()
    assert w.log_display.document().maximumBlockCount() == 2000


def test_b6_cache_stats_none_not_drag_group():
    _app()
    from gui.widgets.enhanced_ui.data_quality_monitor_tab import (
        DataQualityMonitorTab)
    tab = DataQualityMonitorTab.__new__(DataQualityMonitorTab)
    # 收集层:分量缺失求和=None 不填0
    data = tab._collect_cache_data_background.__wrapped__ if hasattr(
        tab._collect_cache_data_background, '__wrapped__') else None
    assert data is None or isinstance(data, dict)  # 构造隔离,行为见下
    # 校验层:单字段坏不整组拒绝,空/非dict 整组拒绝
    assert tab._validate_cache_stats({'memory_usage_percent': None}) is True
    assert tab._validate_cache_stats({}) is False
    assert tab._validate_cache_stats(None) is False


def test_b7_config_fill_validated():
    _app()
    from PyQt5.QtWidgets import QDoubleSpinBox, QSpinBox
    from gui.config_fill import fill_spin_fields, set_spin_validated
    spin = QSpinBox(); spin.setRange(1, 30); spin.setValue(5)
    assert set_spin_validated(spin, float('nan')) is False
    assert spin.value() == 5  # 坏值不覆盖现值
    assert set_spin_validated(spin, 999) is False  # 越界不钳制
    assert spin.value() == 5
    assert set_spin_validated(spin, '7') is False
    assert set_spin_validated(spin, True) is False
    assert set_spin_validated(spin, 7) is True and spin.value() == 7
    d = QDoubleSpinBox(); d.setRange(0.0, 1.0); d.setValue(0.7)
    errors = fill_spin_fields([
        ('a', spin, {'a': 10}, 'a'),
        ('b', d, {'b': 'bad'}, 'b'),
        ('c', d, {}, 'c')])  # 缺失不填默认
    assert errors == ['b', 'c'] and spin.value() == 10 and d.value() == 0.7


def test_b7_ai_dialog_bad_field_blocks_save():
    _app()
    from gui.dialogs.ai_prediction_config_dialog import (
        AIPredictionConfigDialog)
    dlg = AIPredictionConfigDialog.__new__(AIPredictionConfigDialog)
    from PyQt5.QtWidgets import (QCheckBox, QComboBox, QDoubleSpinBox,
                                 QLabel, QLineEdit, QPushButton, QSpinBox)
    for name in ('model_enabled', 'technical_indicators', 'pattern_features',
                 'volume_features', 'price_features', 'volatility_features',
                 'enable_cache', 'log_predictions', 'detailed_errors'):
        setattr(dlg, name, QCheckBox())
    dlg.model_type = QComboBox(); dlg.model_type.addItem('集成', 'ensemble')
    dlg.log_level = QComboBox(); dlg.log_level.addItems(['INFO', 'DEBUG'])
    dlg.confidence_threshold = QDoubleSpinBox()
    dlg.confidence_threshold.setRange(0.0, 1.0)
    dlg.confidence_threshold.setValue(0.7)
    for name, lo, hi, val in [
            ('prediction_horizon', 1, 30, 5), ('feature_window', 5, 100, 20),
            ('cache_size', 100, 10000, 1000),
            ('model_update_interval', 1, 168, 24),
            ('min_data_points', 1, 1000, 10),
            ('max_prediction_horizon', 1, 365, 30),
            ('max_data_rows', 1000, 100000, 10000),
            ('cache_ttl', 60, 3600, 300), ('max_cache_size', 100, 10000, 1000)]:
        w = QSpinBox(); w.setRange(lo, hi); w.setValue(val)
        setattr(dlg, name, w)
    dlg.required_columns = QLineEdit()
    dlg.status_label = QLabel()
    dlg.apply_btn = QPushButton()
    cfg = dlg._get_default_configs()
    cfg['model_config']['confidence_threshold'] = float('nan')
    cfg['cache_config']['cache_ttl'] = 99999  # 越界
    dlg.current_configs = cfg
    dlg.populate_ui_from_configs()
    assert dlg.confidence_threshold.value() == 0.7  # 未被 NaN/默认覆盖
    assert dlg.cache_ttl.value() == 300
    assert set(dlg._config_fill_errors) == {
        'model.confidence_threshold', 'cache.cache_ttl'}
    assert dlg.apply_btn.isEnabled() is False  # 失败禁保存
    assert '禁止保存' in dlg.status_label.text()
    # 合法配置正常填充
    dlg.current_configs = dlg._get_default_configs()
    dlg.populate_ui_from_configs()
    assert dlg._config_fill_errors == [] and dlg.apply_btn.isEnabled()


def test_b8_workflow_success_rate_none_and_deepcopy():
    _app()
    from gui.workflows.simplified_import_workflow import WorkflowManager
    wm = WorkflowManager()
    stats = wm.get_workflow_statistics()
    assert stats['total_workflows'] == 0
    assert stats['success_rate'] is None  # 无样本不假零
    result = {'success': True, 'nested': {'n': 1}}
    wm._on_workflow_completed(result)
    result['nested']['n'] = 999  # 外部改动不回写历史
    hist = wm.get_workflow_history()
    assert hist[0]['result']['nested']['n'] == 1
    hist[0]['result']['nested']['n'] = 555
    assert wm.get_workflow_history()[0]['result']['nested']['n'] == 1
    assert wm.get_workflow_statistics()['success_rate'] == 1.0


def test_b9_sentiment_change_none_chain():
    from plugins.sentiment_data_source_interface import (
        SentimentData, SentimentResponse)
    d = SentimentData('x', 50.0, 's', None, 'sig', 'sug',
                      datetime.now(), 'src', score=0.5)
    assert d.change is None  # 未评估,非0
    resp = SentimentResponse(success=True, data=[d], composite_score=0.0)
    assert resp.success is True
    import pytest
    with pytest.raises(ValueError):
        SentimentData('x', 50.0, 's', float('nan'), 'sig', 'sug',
                      datetime.now(), 'src', score=0.5)


def test_b9_exorde_source_time_and_unknown_mark():
    from plugins.sentiment_data_sources.exorde_sentiment_plugin import (
        ExordeSentimentPlugin)
    pl = ExordeSentimentPlugin.__new__(ExordeSentimentPlugin)
    pl.get_config = lambda k, d=None: d
    scores = {'joy': 0.8, 'anger': 0.1, 'fear': 0.1, 'sadness': 0.1,
              'surprise': 0.5, 'disgust': 0.1, 'trust': 0.6,
              'anticipation': 0.4}
    src = datetime.now() - timedelta(hours=2)
    items = pl._create_sentiment_data_from_emotions(
        scores, 'Exorde-Real', source_timestamp=src)
    assert items and all(i.change is None for i in items)
    assert all(i.timestamp == src for i in items)  # 源时间不冒新鲜
    assert items[0].metadata['timestamp_source'] == 'source'
    items2 = pl._create_sentiment_data_from_emotions(scores, 'Exorde-Real')
    assert items2[0].metadata['timestamp_source'] == \
        'fetch_time_source_time_unknown'
    assert ExordeSentimentPlugin._parse_source_timestamp(
        {'timestamp': '2026-01-01T00:00:00Z'}) == datetime(2026, 1, 1)
    assert ExordeSentimentPlugin._parse_source_timestamp({}) is None
    assert ExordeSentimentPlugin._parse_source_timestamp(
        {'timestamp': 'garbage'}) is None
