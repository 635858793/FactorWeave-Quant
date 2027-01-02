"""iter209 B路:假成功/未评估冒充/坏数值进指标回归。"""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import math
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest


@pytest.fixture(scope="module")
def qapp():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


# 1 交易状态栏
def _trade_status(record):
    from types import SimpleNamespace
    from gui.ui_components import AnalysisToolsPanel
    msgs = []
    panel = SimpleNamespace(update_status=lambda m, error=False: msgs.append((m, error)))
    AnalysisToolsPanel._on_trade_executed(panel, record)
    return msgs[-1][0]


def test_trade_status_only_broker_receipt_is_complete():
    assert "本地记账" in _trade_status({'type': 'BUY', 'stock_code': '600000', 'local_only': True})
    # 'false' 字符串不得当本地记账,无回执也不得显交易完成
    s = _trade_status({'type': 'BUY', 'stock_code': '600000', 'local_only': 'false'})
    assert "未评估" in s and "交易完成" not in s.replace("未真实下单", "")
    assert "模拟" in _trade_status({'type': 'BUY', 'simulated': True, 'status': 'filled'})
    assert "失败" in _trade_status({'type': 'BUY', 'status': 'failed', 'local_only': True})
    assert "失败" in _trade_status({'type': 'BUY', 'success': 'false'})
    assert _trade_status({'type': 'BUY', 'stock_code': '600000', 'status': 'filled',
                           'broker_order_id': 'B1', 'price': 10, 'quantity': 100,
                           'amount': 1000}).startswith("交易完成")
    # 缺失数值不崩、不默认0冒充
    assert "未评估" in _trade_status({'type': 'BUY'})


# 2/3 质量模型
def _metrics_dict(**kw):
    d = {'data_source': 'x', 'table_name': 't', 'metric_date': '2026-01-01',
         'check_timestamp': '2026-01-01T00:00:00', 'overall_score': 0.99,
         'dimension_scores': {}, 'coverage': 0.0}
    d.update(kw)
    return d


def test_quality_no_dimension_unassessed_not_excellent():
    from core.data.unified_quality_models import UnifiedDataQualityMetrics, DataQuality
    m = UnifiedDataQualityMetrics.from_dict(_metrics_dict())
    assert m.overall_score is None
    assert m.quality_level == DataQuality.UNKNOWN
    assert m.degraded is True
    assert m.get_summary()['overall_score'] is None
    assert m.to_dict()['assessed'] is False
    # 往返:None 总分可恢复
    m2 = UnifiedDataQualityMetrics.from_dict(m.to_dict())
    assert m2.overall_score is None


def test_quality_low_coverage_and_skipped_summary():
    from core.data.unified_quality_models import (
        UnifiedDataQualityMetrics, QualityDimension, QualityCheckStatus, DataQuality)
    m = UnifiedDataQualityMetrics(data_source='x', table_name='t')
    m.add_dimension_score(QualityDimension.ACCURACY, 0.99, weight=1.0)
    m.add_dimension_score(QualityDimension.COMPLETENESS, 0.0, weight=3.0,
                          status=QualityCheckStatus.SKIPPED)
    assert m.coverage == 0.25 and m.overall_score is None
    assert m.quality_level == DataQuality.UNKNOWN and m.degraded is True
    summ = m.get_summary()['dimension_scores']
    assert summ['completeness'] == {'score': None, 'status': 'skipped'}
    assert summ['accuracy']['score'] == 0.99
    # 真0分已完成维度与SKIPPED区分
    m.add_dimension_score(QualityDimension.COMPLETENESS, 0.0, weight=3.0)
    assert m.overall_score is not None and float(m.overall_score) < 0.3
    assert m.get_summary()['dimension_scores']['completeness']['score'] == 0.0


def test_quality_to_dict_deepcopy_no_poison():
    from core.data.unified_quality_models import UnifiedDataQualityMetrics, QualityDimension
    m = UnifiedDataQualityMetrics(data_source='x', table_name='t',
                                  recommendations=['a'])
    m.add_dimension_score(QualityDimension.ACCURACY, 0.9, details={'nested': [1]})
    d = m.to_dict()
    d['dimension_scores']['accuracy']['details']['nested'].append(99)
    d['recommendations'].append('poison')
    assert m.dimension_scores[QualityDimension.ACCURACY].details == {'nested': [1]}
    assert m.recommendations == ['a']


# 4 多Agent面板
def test_agent_panel_meta_separate_and_bad_metrics(qapp):
    from gui.widgets.bettafish_dashboard.multi_agent_status_panel import MultiAgentStatusPanel

    class Svc:
        def __init__(self, data): self.data = data
        def get_agents_status(self): return self.data

    good = {'agent_a': {'status': '运行中', 'cpu_usage': 50.0, 'memory_usage': 100.0,
                        'response_time': 0.5, 'error_rate': 1.0, 'success_rate': 99.0,
                        'throughput': 10.0, 'error_count': 2, 'performance_score': 90.0,
                        'disk_io': 1.0, 'network_io': 1.0, 'load_index': 0.5},
            'performance_history': {'agent_a': {'response_time': [0.1, float('nan')]}},
            'resource_history': {}, 'logs': [{'message': 'hi', 'level': 'INFO'}]}
    panel = MultiAgentStatusPanel(monitoring_service=Svc(good))
    panel._update_agents_data()
    assert list(panel._agents_data) == ['agent_a']
    assert 'logs' in panel._meta_data
    assert panel.agent_status_table.rowCount() == 1
    assert panel.agent_performance_table.rowCount() == 1
    assert panel.agent_logs_table.rowCount() == 1
    assert panel._data_stale is False

    bad = {'agent_a': {'status': '运行中', 'cpu_usage': True, 'memory_usage': float('inf'),
                       'response_time': -1.0, 'error_rate': -5.0, 'success_rate': 150.0,
                       'throughput': float('nan'), 'error_count': -1,
                       'performance_score': 101.0, 'disk_io': -1.0,
                       'network_io': 'x', 'load_index': None},
           'logs': 'not-a-list'}
    panel._monitoring_service = Svc(bad)
    panel._update_agents_data()
    assert panel.agent_status_table.item(0, 2).text() == '--'
    assert panel.agent_status_table.item(0, 5).text() == '--'
    assert panel.agent_performance_table.item(0, 3).text() == '--'
    assert panel.agent_logs_table.rowCount() == 0

    class Boom:
        def get_agents_status(self): raise RuntimeError('down')
    panel._monitoring_service = Boom()
    panel._update_agents_data()
    assert panel._data_stale is True
    assert panel.agent_status_table.rowCount() == 0  # 不保留陈旧表
    panel._update_timer.stop()


# 5 趋势预警
def test_trend_alerts_bad_rows_skipped():
    from gui.widgets.analysis_tabs.trend_tab import TrendAnalysisTab
    tab = TrendAnalysisTab.__new__(TrendAnalysisTab)
    tab.alert_settings = {'confidence_threshold': 0.8, 'strength_threshold': 60,
                          'high_confidence': True, 'trend_reversal': True}
    emitted = []
    class Sig:
        def emit(self, *a): emitted.append(a)
    tab.trend_alert = Sig(); tab.trend_reversal_detected = Sig()
    alerts = tab._generate_trend_alerts([
        {'confidence': None, 'strength': 90},
        {'confidence': True, 'strength': 90},
        {'confidence': float('nan'), 'strength': 90},
        {'confidence': float('inf'), 'strength': 90},
        {'confidence': 150, 'strength': 90},
        {'confidence': 90, 'strength': -1},
        'junk',
        {'confidence': '95%', 'strength': 90, 'direction': '上升'},
    ])
    assert len(alerts) == 1 and alerts[0]['confidence'] == 95.0
    assert tab._trend_alert_unassessed == 7


# 6 订单簿
def test_order_book_normalize_sort_cross_bad_future(qapp):
    from gui.widgets.enhanced_ui.order_book_widget import OrderBookWidget, _norm_book
    bids, asks = _norm_book({'bids': [{'price': 9.9, 'volume': 10}, {'price': 10.0, 'volume': 5}],
                             'asks': [{'price': 10.2, 'volume': 7}, {'price': 10.1, 'volume': 3}]})
    assert [b['price'] for b in bids] == [10.0, 9.9]
    assert [a['price'] for a in asks] == [10.1, 10.2]
    assert _norm_book({'bids': [{'price': 10.2, 'volume': 1}],
                       'asks': [{'price': 10.1, 'volume': 1}]}) == (None, None)  # 交叉
    assert _norm_book({'bids': [{'price': 10.0, 'volume': float('nan')}],
                       'asks': [{'price': 10.1, 'volume': 1}]}) == (None, None)
    assert _norm_book({'bids': [{'price': 10.0, 'volume': '100'}],
                       'asks': [{'price': 10.1, 'volume': 1}]}) == (None, None)
    assert _norm_book({'bids': [{'price': 10.0, 'volume': -5}],
                       'asks': [{'price': 10.1, 'volume': 1}]}) == (None, None)

    w = OrderBookWidget()
    w.order_book_data = {'bids': [{'price': 9.9, 'volume': 10}, {'price': 10.0, 'volume': 5}],
                         'asks': [{'price': 10.2, 'volume': 7}, {'price': 10.1, 'volume': 3}],
                         'timestamp': datetime.now() + timedelta(days=1)}
    w._update_stats(); w._update_analysis_metrics()
    assert '15' in w.total_bid_volume.text()
    assert w.metrics_labels['spread'].text() == '0.10'
    assert '--' in w.update_time.text()  # 未来时间戳未评估
    w.order_book_data = {'bids': [{'price': 10.0, 'volume': float('nan')}],
                         'asks': [{'price': 10.1, 'volume': 1}]}
    w._update_stats(); w._update_analysis_metrics()
    assert '--' in w.total_bid_volume.text()
    assert w.metrics_labels['spread'].text() == '--'


# 7 持续学习激活门
def _version(tmp_path, name='v1', assessed=True, samples=100, source='temporal_oos',
             metadata=None, make_file=True):
    from core.ai.continuous_learning_manager import ModelMetrics, ModelVersion
    fp = tmp_path / f'{name}.pkl'
    if make_file:
        fp.write_bytes(b'model-bytes')
    return ModelVersion(
        model_id='m', version=name, file_path=str(fp),
        metrics=ModelMetrics(model_id='m', version=name, accuracy=0.9, precision=0.9,
                             recall=0.9, f1_score=0.9, sample_count=samples,
                             evaluation_source=source, assessed=assessed),
        metadata=metadata or {})


def test_activate_version_evidence_gate(tmp_path):
    from core.ai.continuous_learning_manager import ModelVersionManager
    vm = ModelVersionManager(storage_path=str(tmp_path / 'store'))
    assert vm.add_version(_version(tmp_path, 'good'))
    assert vm.activate_version('m', 'good') is True
    assert vm.get_active_version('m').metadata['activation']['unassessed_override'] is False

    assert vm.add_version(_version(tmp_path, 'unassessed', assessed=False, samples=0, source=''))
    assert vm.activate_version('m', 'unassessed') is False
    assert vm.get_active_version('m').version == 'good'
    # 显式override可激活但必须标记
    assert vm.activate_version('m', 'unassessed', allow_unassessed_override=True) is True
    act = vm.get_active_version('m').metadata['activation']
    assert act['unassessed_override'] is True and act['evidence_gaps']

    assert vm.add_version(_version(tmp_path, 'nofile', make_file=False))
    assert vm.activate_version('m', 'nofile', allow_unassessed_override=True) is False
    assert vm.add_version(_version(tmp_path, 'metaonly', metadata={'metadata_only': True}))
    assert vm.activate_version('m', 'metaonly', allow_unassessed_override=True) is False


def test_model_status_not_ready_when_file_missing(tmp_path):
    from core.ai.continuous_learning_manager import (
        ContinuousLearningManager, ModelVersionManager)
    mgr = ContinuousLearningManager.__new__(ContinuousLearningManager)
    mgr.active_tasks = {}
    from core.ai.continuous_learning_manager import PerformanceMonitor
    mgr.performance_monitor = PerformanceMonitor()
    mgr.version_manager = ModelVersionManager(storage_path=str(tmp_path / 's2'))
    v = _version(tmp_path, 'gone')
    assert mgr.version_manager.add_version(v)
    assert mgr.version_manager.activate_version('m', 'gone') is True
    assert mgr._determine_model_status('m') == 'ready'
    os.remove(v.file_path)
    assert mgr._determine_model_status('m') == 'error'


# 8 图表缺失断线+容量
def test_chart_missing_metric_nan_and_cap(qapp):
    from gui.widgets.chart_widget import ChartWidget, _metric_or_nan, BACKTEST_METRICS_MAX
    assert math.isnan(_metric_or_nan(None))
    assert math.isnan(_metric_or_nan(True))
    assert math.isnan(_metric_or_nan(float('inf')))
    assert _metric_or_nan(0.0) == 0.0  # 真0保留
    from types import SimpleNamespace
    w = SimpleNamespace()
    ChartWidget._append_backtest_metrics(w, [{'timestamp': i} for i in range(BACKTEST_METRICS_MAX + 50)])
    assert len(w._backtest_metrics) == BACKTEST_METRICS_MAX
    assert w._backtest_metrics[0]['timestamp'] == 50


def test_backtest_incremental_respects_cap(qapp):
    from gui.widgets.backtest_widget import RealTimeChart
    from gui.widgets.chart_widget import ChartWidget
    chart = RealTimeChart.__new__(RealTimeChart)
    from types import SimpleNamespace
    chart.chart_widget = SimpleNamespace(
        _backtest_metrics=[{'timestamp': i} for i in range(990)],
        _draw_backtest_charts=lambda: None)
    chart.chart_widget._append_backtest_metrics = (
        lambda batch: ChartWidget._append_backtest_metrics(chart.chart_widget, batch))
    chart.pending_data = [{'timestamp': 1000 + i} for i in range(50)]
    chart.displayed_count = 0
    chart._batch_size = 50
    class Timer:
        def stop(self): pass
    chart.animation_timer = Timer()
    class Sig:
        def emit(self): pass
    chart.chart_display_completed = Sig()
    chart._incremental_update()
    assert len(chart.chart_widget._backtest_metrics) == 1000


# 9 形态/高亮
def test_pattern_and_highlight_validation(qapp):
    import pandas as pd
    from gui.widgets.chart_mixins.interaction_mixin import InteractionMixin
    import matplotlib
    matplotlib.use('Agg')
    from matplotlib.figure import Figure
    obj = InteractionMixin.__new__(InteractionMixin)
    obj.current_kdata = pd.DataFrame(
        {'open': [10.0] * 5, 'high': [11.0] * 5, 'low': [9.0] * 5, 'close': [10.0] * 5})
    obj.figure = Figure(); obj.price_ax = obj.figure.add_subplot(111)
    class Canvas:
        def draw_idle(self): pass
        def draw(self): pass
    obj.canvas = Canvas()
    obj.plot_patterns([
        {'index': 1, 'signal': 'buy', 'confidence': 0.9, 'pattern': 'a'},
        {'index': True, 'signal': 'buy', 'confidence': 0.9},
        {'index': 2, 'signal': 'buy', 'confidence': None},
        {'index': 3, 'signal': 'buy', 'confidence': 2.0},
        {'index': 99, 'signal': 'buy', 'confidence': 0.9},
        'junk',
    ])
    assert obj._pattern_valid_count == 1
    assert obj._pattern_invalid_count == 5
    xlim_before = obj.price_ax.get_xlim()
    obj.highlight_signals([{'index': None, 'price': None}, {'price': 10.0}, 'junk'])
    assert obj._highlight_invalid_count == 3
    assert obj.price_ax.get_xlim() == xlim_before  # 不落(0,0)缩放
    obj.highlight_signals([{'index': 2, 'price': 10.0, 'type': 'buy'}])
    assert obj._highlight_invalid_count == 0


# 10 增强模型
def test_enhanced_models_ratios_table_and_calcs():
    from core.data.enhanced_models import (
        FinancialStatement, ReportType, calculate_financial_ratios,
        generate_table_name, calculate_change_pct, calculate_amplitude,
        calculate_turnover_rate)
    fs = FinancialStatement(symbol='600000', report_date=date(2025, 12, 31),
                            report_type=ReportType.ANNUAL,
                            net_profit=Decimal(10), shareholders_equity=Decimal(100),
                            roe=Decimal('0.99'), roa=Decimal('0.88'))
    out = calculate_financial_ratios(fs)
    assert out.roe == Decimal('0.1')
    assert out.plugin_specific_data['ratio_provenance']['roe'] == 'computed'
    # total_assets缺失:源roa保留并标provenance,不冒充计算
    assert out.roa == Decimal('0.88')
    assert out.plugin_specific_data['ratio_provenance']['roa'] == 'source_unverified'
    # 不可算且无源值:清陈旧为None
    fs2 = FinancialStatement(symbol='600000', report_date=date(2025, 12, 31),
                             report_type=ReportType.ANNUAL, current_ratio=None)
    out2 = calculate_financial_ratios(fs2)
    assert out2.current_ratio is None
    assert out2.plugin_specific_data['ratio_provenance']['current_ratio'] == 'unassessed'

    assert generate_table_name('plug', 'kline', '1d') == 'kline_plug_1d'
    for bad in [(None, 'kline'), ('plug', None), ('', 'kline'), ('plug', 'kline', '')]:
        with pytest.raises(ValueError):
            generate_table_name(*bad)
    assert calculate_change_pct(Decimal(11), Decimal(10)) == Decimal(10)
    assert calculate_change_pct(Decimal('nan'), Decimal(10)) is None
    assert calculate_change_pct(Decimal(-1), Decimal(10)) is None
    assert calculate_change_pct(Decimal(11), Decimal(-10)) is None
    assert calculate_amplitude(Decimal(9), Decimal(11), Decimal(10)) is None
    assert calculate_turnover_rate(-100, 1000) is None
    assert calculate_turnover_rate(100, 0) is None
    assert calculate_turnover_rate(float('nan'), 1000) is None
    assert calculate_turnover_rate(100, 1000) == Decimal('0.1')


# 11 环境脱敏(不记录任何密钥值,仅假值)
def test_environment_sensitive_filter():
    from core.services.environment_service import EnvironmentService
    svc = EnvironmentService.__new__(EnvironmentService)
    svc._env_vars = {
        'APP_NAME': 'factor', 'REGION': 'nz',
        'DB_PWD': 'x', 'JWT_SIGNING': 'x', 'ENCRYPTION_MATERIAL': 'x',
        'MNEMONIC_PHRASE': 'x', 'WEBHOOK_URL': 'x', 'OTP_CODE': 'x',
        'SEED_PHRASE': 'x', 'BEARER_VALUE': 'x',
        'PLAIN_DSN': 'postgres://user:pass@host/db',
        'PLAIN_CFG': 'host=db;password=x',
        'PLAIN_JWT': 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signaturepart',
    }
    svc._sensitive_vars = set()
    import threading
    svc._env_lock = threading.RLock()
    out = svc.get_all_environment_variables()
    assert out == {'APP_NAME': 'factor', 'REGION': 'nz'}


# 12 cancel_requested 严格解析
def test_cancel_requested_strict_bool():
    from core.services.model_training_service import _cancel_requested
    assert _cancel_requested({'cancel_requested': 'false'}) is False
    assert _cancel_requested({'cancel_requested': 'true'}) is True
    assert _cancel_requested({'cancel_requested': True}) is True
    assert _cancel_requested({}) is False
    assert _cancel_requested({'cancel_requested': 'junk'}) is False
    task = {'cancel_requested': 'false'}
    _cancel_requested(task)
    assert task['cancel_requested'] is False  # 规范化回写
