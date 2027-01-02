"""iter218b: 别名冲突/陈旧K线/ack/重复键/validator/AI策略schema/
性能构造/异常回读/训练预测回读/新浪列表/质量模型/节点过载。"""
import asyncio
import json
import math
import os
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pandas as pd
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


# ---------- 1. 交易别名冲突 ----------
def _trade_status(record):
    from gui.ui_components import AnalysisToolsPanel
    panel = AnalysisToolsPanel.__new__(AnalysisToolsPanel)
    seen = []
    panel.update_status = lambda msg, error=False: seen.append(msg)
    panel._on_trade_executed(record)
    return seen[-1]


def test_trade_alias_conflict_not_completed():
    base = {'type': 'buy', 'stock_code': '600000', 'quantity': 100, 'price': 10.0}
    msg = _trade_status({**base, 'status': 'filled', 'state': 'failed',
                         'broker_order_id': 'B1'})
    assert '未评估' in msg and '冲突' in msg
    msg = _trade_status({**base, 'status': 'filled', 'execution_mode': 'live',
                         'mode': 'paper', 'broker_order_id': 'B1'})
    assert '冲突' in msg
    msg = _trade_status({**base, 'status': 'filled', 'broker_order_id': 'B1',
                         'order_id': 'B2'})
    assert '冲突' in msg
    msg = _trade_status({**base, 'status': 'filled',
                         'broker_receipt': {'filled': True, 'order_id': 'B1'},
                         'receipt': {'filled': True, 'order_id': 'B2'}})
    assert '冲突' in msg
    # 合法一致别名不误杀
    msg = _trade_status({**base, 'status': 'filled', 'state': 'executed',
                         'execution_mode': 'live', 'mode': 'broker',
                         'broker_order_id': 'B1', 'order_id': 'B1'})
    assert msg.startswith('交易完成')


# ---------- 2. 陈旧K线 ----------
def test_market_detector_stale_kline():
    from core.ai.intelligent_selection.market_detector import (
        VolatilityAnalyzer, TrendStrengthAnalyzer, MarketRegimeClassifier)
    old = pd.DataFrame({
        'date': pd.date_range('2020-01-01', periods=60, freq='D'),
        'close': [10.0 + i * 0.1 for i in range(60)]})
    va = VolatilityAnalyzer({}).analyze(old)
    assert va.status == 'stale' and va.stale is True and va.degraded
    assert va.data_timestamp.year == 2020
    ta = TrendStrengthAnalyzer({}).analyze(old, {})
    assert ta.status == 'stale'
    ra = MarketRegimeClassifier({}).classify(old, va, ta)
    assert ra.status == 'stale' and ra.regime.value == 'unknown'
    fresh = pd.DataFrame({
        'date': pd.date_range(end=pd.Timestamp.now().normalize(), periods=60, freq='D'),
        'close': [10.0 + (i % 5) * 0.1 for i in range(60)]})
    va2 = VolatilityAnalyzer({}).analyze(fresh)
    assert va2.status == 'measured' and va2.stale is False
    assert va2.data_timestamp is not None


# ---------- 3+12. ack / TaskResponse / NodeHealth / bridge负载门 ----------
def test_task_ack_and_response_validation():
    from core.services.distributed_http_bridge import _validate_task_ack
    ok = json.dumps({'task_id': 't1', 'status': 'pending', 'message': '任务已入队'})
    assert _validate_task_ack(ok.encode(), 't1').status.value == 'pending'
    for bad in (
            json.dumps({'task_id': 'old', 'status': 'pending'}),
            json.dumps({'task_id': 't1', 'status': 'completed',
                        'completed_at': datetime.now().isoformat()}),
            json.dumps({'task_id': 't1', 'status': 'pending', 'error': 'boom'}),
            '{"task_id":"t1","task_id":"t1","status":"pending"}',
            json.dumps({'task_id': ' t1', 'status': 'pending'}),
            json.dumps({'task_id': 't1', 'status': 'pending',
                        'started_at': datetime.now().isoformat()}),
            'not-json'):
        with pytest.raises(Exception):
            _validate_task_ack(bad.encode(), 't1')
    from distributed_node.api.models import TaskResponse
    with pytest.raises(Exception):
        TaskResponse(task_id='t1', status='running')  # running须started_at
    with pytest.raises(Exception):
        TaskResponse(task_id='t1', status='pending', extra=1)


def _health(**kw):
    from distributed_node.api.models import NodeHealth
    base = dict(node_id='n1', node_name='node1', status='healthy',
                cpu_percent=10.0, memory_percent=20.0, active_tasks=0,
                completed_tasks=1, failed_tasks=0, uptime_seconds=100.0,
                last_heartbeat=datetime.now())
    base.update(kw)
    return NodeHealth(**base)


def test_node_health_overload_and_bridge_gate():
    assert _health(cpu_percent=100.0, memory_percent=100.0).status == 'overloaded'
    assert _health(cpu_percent=81.0).status == 'overloaded'
    assert _health(memory_percent=91.0).status == 'overloaded'
    assert _health(active_tasks=4).status == 'busy'
    assert _health().status == 'healthy'
    # bridge硬门:自报healthy但满载(mock绕过模型)不选
    from core.services.distributed_http_bridge import DistributedHTTPBridge
    bridge = DistributedHTTPBridge.__new__(DistributedHTTPBridge)
    bridge.available_nodes = {'n1': {'node_id': 'n1', 'host': '10.0.0.1', 'port': 8000}}
    fake = SimpleNamespace(status='healthy', cpu_percent=100.0,
                           memory_percent=100.0, active_tasks=0)
    async def _fake_health(node):
        return fake
    bridge._get_node_health = _fake_health
    assert asyncio.run(bridge._select_best_node()) is None
    fake.cpu_percent, fake.memory_percent = 10.0, 20.0
    assert asyncio.run(bridge._select_best_node())['node_id'] == 'n1'


# ---------- 4. 配置重复键 / partial save ----------
def test_config_service_duplicate_key_rejected(tmp_path):
    from core.services.config_service import ConfigService
    svc = ConfigService.__new__(ConfigService)
    svc._setup_default_config()
    cfg = tmp_path / 'config.json'
    cfg.write_text('{"trading":{"interface_type":"simulation",'
                   '"interface_type":"live"}}', encoding='utf-8')
    svc._config_file = str(cfg)
    svc._load_degraded = False
    svc.last_load_error = None
    svc._load_config_from_file()
    assert svc._load_degraded is True
    assert svc._config_data['trading']['interface_type'] == 'simulation'


def test_sentiment_config_duplicate_and_partial(tmp_path):
    from plugins.sentiment_data_sources.config_base import (
        ConfigurablePlugin, PluginConfigField)

    class _P(ConfigurablePlugin):
        def get_config_schema(self):
            return [PluginConfigField('api_key', 'Key', 'string', '')]
        def get_default_config(self):
            return {'enabled': False, 'api_key': '', 'threshold': 0.5}
        def validate_config(self, config):
            if not isinstance(config.get('threshold'), (int, float)):
                return False, 'threshold'
            return True, ''

    cfg = tmp_path / 'p.json'
    cfg.write_text('{"enabled":false,"enabled":true,"api_key":"k"}',
                   encoding='utf-8')
    p = _P()
    loaded = p.load_config(str(cfg))
    assert loaded['enabled'] is False and 'load_error' in loaded
    # partial save合并:只改enabled不丢api_key/threshold
    cfg.write_text(json.dumps({'enabled': False, 'api_key': 'secret-key',
                               'threshold': 0.7}), encoding='utf-8')
    p2 = _P()
    p2.load_config(str(cfg))
    assert p2.save_config({'enabled': True}) is True
    saved = json.loads(cfg.read_text(encoding='utf-8'))
    assert saved['enabled'] is True and saved['api_key'] == 'secret-key'
    assert saved['threshold'] == 0.7
    assert p2.save_config({'threshold': float('nan')}) is False


# ---------- 5. 策略validator / 保存路径 ----------
@contextmanager
def _real_strategy_dialog():
    # conftest mock了该模块;pop后真导入,测完恢复mock不污染其他测试
    import importlib
    import sys
    _mock = sys.modules.pop('gui.dialogs.strategy_manager_dialog', None)
    try:
        yield importlib.import_module('gui.dialogs.strategy_manager_dialog')
    finally:
        if _mock is not None:
            sys.modules['gui.dialogs.strategy_manager_dialog'] = _mock


def test_strategy_validator_nan_weights():
    with _real_strategy_dialog() as _mod:
        _check_validator(_mod.StrategyConfigValidator)


def _check_validator(V):
    assert V.validate_parameters('value', {'pe_threshold': float('nan')})[0] is False
    assert V.validate_parameters('value', {'pe_threshold': True})[0] is False
    assert V.validate_parameters('value', 'not-dict')[0] is False
    assert V.validate_parameters('value', {'pe_threshold': 15})[0] is True
    assert V.validate_weight_config(
        {'equal_weight': False, 'custom_weights': {'a': float('nan'), 'b': 1.0}})[0] is False
    assert V.validate_weight_config(
        {'equal_weight': False, 'custom_weights': {'a': -0.5, 'b': 1.5}})[0] is False
    assert V.validate_weight_config(
        {'equal_weight': False, 'custom_weights': {'a': 0.6, 'b': 0.4}})[0] is True
    assert V.validate_weight_config({'equal_weight': True, 'custom_weights': {}})[0] is True
    assert V.validate_risk_config({'max_position_size': float('inf')})[0] is False
    assert V.validate_risk_config({'max_position_size': 0.1})[0] is True


def test_strategy_editor_save_strict(qapp=None):
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    with _real_strategy_dialog() as _mod:
        _mod.show_user_error = lambda *a, **kw: None  # 模态弹窗offscreen会阻塞
        _check_editor(_mod.StrategyEditorWidget)


def _check_editor(StrategyEditorWidget):
    editor = StrategyEditorWidget(strategy_data={
        'name': 's', 'strategy_type': 'value',
        'parameters': {'pe_threshold': 15},
        'weight_config': {'equal_weight': True},
        'risk_config': {'max_position_size': 0.1, 'max_drawdown': 0.15,
                        'volatility_limit': 0.2}})
    emitted = []
    editor.strategy_changed.connect(emitted.append)
    editor.params_edit.setPlainText('{"pe_threshold":15,"pe_threshold":1}')
    editor._apply_changes()
    assert emitted == []
    editor.params_edit.setPlainText('{"pe_threshold": NaN}')
    editor._apply_changes()
    assert emitted == []
    editor.params_edit.setPlainText('{"pe_threshold": 15}')
    editor._apply_changes()
    assert len(emitted) == 1


# ---------- 6. AI策略schema ----------
class _FakeConn:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.calls = []
    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        if sql.strip().upper().startswith('UPDATE'):
            return [{'id': params[-1]}]
        return self.rows


def _db_service(rows=None):
    from core.services.database_service import DatabaseService
    svc = DatabaseService.__new__(DatabaseService)
    conn = _FakeConn(rows)
    @contextmanager
    def _get_connection(pool='analytics_duckdb'):
        yield conn
    svc.get_connection = _get_connection
    return svc, conn


def _ai_row(**kw):
    row = {'id': '550e8400-e29b-41d4-a716-446655440001', 'name': '动量',
           'description': '', 'strategy_type': 'momentum',
           'parameters': '{"lookback_period": 20}',
           'weight_config': '{"equal_weight": true}',
           'risk_config': '{"max_position_size": 0.1}',
           'performance_metrics': '{}', 'is_active': True, 'version': 1,
           'created_by': 'system', 'tags': '', 'status': 'active',
           'created_at': datetime(2026, 1, 1), 'updated_at': datetime(2026, 1, 2)}
    row.update(kw)
    return row


def test_ai_strategy_schema_create_update_get():
    svc, conn = _db_service()
    sid = svc.create_ai_strategy({'name': 'x', 'strategy_type': 'momentum',
                                  'parameters': {'a': 1}})
    assert sid and 'NaN' not in str(conn.calls)
    for bad in ({'name': '', 'strategy_type': 'momentum'},
                {'name': 'x', 'strategy_type': 'nope'},
                {'name': 'x', 'status': 'nope'},
                {'name': 'x', 'parameters': {'a': float('nan')}},
                {'name': 'x', 'parameters': [1, 2]},
                {'name': 'x', 'risk_config': {'max_position_size': 2}},
                {'name': 'x', 'weight_config': {'equal_weight': False,
                                                'custom_weights': {'a': -1, 'b': 2}}},
                {'name': 'x', 'unknown_field': 1}):
        with pytest.raises(ValueError):
            svc.create_ai_strategy(bad)
    assert svc.update_ai_strategy(sid, {'parameters': {'b': 2}}) is True
    with pytest.raises(ValueError):
        svc.update_ai_strategy(sid, {'parameters': {'b': float('inf')}})
    with pytest.raises(ValueError):
        svc.update_ai_strategy(sid, {'bogus': 1})
    # 回读坏行隔离:重复键/NaN
    svc2, _ = _db_service([_ai_row(parameters='{"a":1,"a":2}')])
    assert svc2.get_ai_strategy('550e8400-e29b-41d4-a716-446655440001') is None
    assert svc2.last_ai_strategy_degraded is True
    svc3, _ = _db_service([_ai_row(), _ai_row(id='bad', parameters='{"a":NaN}')])
    rows = svc3.get_all_ai_strategies()
    assert len(rows) == 1 and svc3.last_ai_strategy_dropped == 1


# ---------- 7. 性能构造/回读 ----------
def test_model_performance_validation(tmp_path):
    from core.ai.intelligent_selection.performance_evaluator import (
        ModelMetrics, ModelPerformance, PerformanceDatabase)
    with pytest.raises(ValueError):
        ModelMetrics(accuracy=float('nan'))
    with pytest.raises(ValueError):
        ModelMetrics(accuracy=1.5)
    with pytest.raises(ValueError):
        ModelMetrics(accuracy=True)
    with pytest.raises(ValueError):
        ModelPerformance(model_type='', metrics=ModelMetrics(), composite_score=0.0)
    with pytest.raises(ValueError):
        ModelPerformance(model_type='m', metrics=ModelMetrics(accuracy=0.9),
                         composite_score=0.9, metric_coverage=0.3,
                         sample_size=10, assessed=True)
    ok = ModelPerformance(model_type='m', metrics=ModelMetrics(accuracy=0.9),
                          composite_score=0.27, metric_coverage=0.3,
                          sample_size=10, assessed=False)
    db = PerformanceDatabase({'path': str(tmp_path / 'perf.sqlite')})
    assert db.save_performance(ok) is True
    ok.composite_score = float('nan')  # 构造后改写,落盘重验拒绝
    assert db.save_performance(ok) is False
    # DB坏行:NaN指标JSON不assessed/隔离
    from core.database.unified_sqlite_access import UnifiedSQLiteAccess
    raw = UnifiedSQLiteAccess.get_instance(str(tmp_path / 'perf.sqlite'))
    with raw.get_connection() as conn:
        conn.cursor().execute(
            "INSERT INTO model_performance (model_type, metrics, composite_score,"
            " reliability_score, sample_size, evaluation_timestamp, assessed,"
            " metric_coverage) VALUES ('m', ?, 0.5, 0.5, 10, ?, 1, 1.0)",
            ('{"accuracy": NaN}', datetime.now().isoformat()))
    hist = db.get_performance_history('m', days=30)
    assert all(not h.assessed or h.composite_score != 0.5 for h in hist)
    assert db.last_history_dropped >= 1


# ---------- 8. 异常记录 ----------
def _anomaly(**kw):
    from core.ai.data_anomaly_detector import (
        AnomalyRecord, AnomalyType, AnomalySeverity)
    base = dict(anomaly_id='a1', anomaly_type=AnomalyType.OUTLIER,
                severity=AnomalySeverity.HIGH, description='d',
                data_source='sina', symbol='600000.SH', data_type='kline',
                affected_fields=['close'], anomaly_score=0.5,
                detection_time=datetime.now(), raw_data={})
    base.update(kw)
    return AnomalyRecord(**base)


def test_anomaly_record_validation():
    assert _anomaly(is_resolved='false').is_resolved is False
    with pytest.raises(ValueError):
        _anomaly(is_resolved='yes')
    with pytest.raises(ValueError):
        _anomaly(anomaly_score=float('nan'))
    with pytest.raises(ValueError):
        _anomaly(detection_time=datetime.now() + timedelta(days=1))
    with pytest.raises(ValueError):
        _anomaly(raw_data={'symbol': '000001.SZ'})
    with pytest.raises(ValueError):
        _anomaly(is_resolved=True)  # 无resolution_time
    with pytest.raises(ValueError):
        _anomaly(resolution_time=datetime.now())  # 未解决带解决时间
    now = datetime.now()
    rec = _anomaly(detection_time=now - timedelta(hours=1), is_resolved=True,
                   resolution_time=now)
    assert rec.is_resolved is True


# ---------- 9. 训练/预测回读 ----------
class _RowsConn:
    def __init__(self, rows):
        self._rows = rows
    def cursor(self):
        return self
    def execute(self, sql, params=None):
        self.sql = sql
        return self
    def fetchall(self):
        return self._rows


def _training_service(rows):
    from core.services.model_training_service import ModelTrainingService
    svc = ModelTrainingService.__new__(ModelTrainingService)
    svc._training_tasks = {}
    svc._model_versions = {}
    svc._load_training_metadata = lambda task_id: {'val_history': []}
    conn = _RowsConn(rows)
    svc._database_service = SimpleNamespace(
        get_connection=lambda pool: _cm(conn))
    return svc


@contextmanager
def _cm(obj):
    yield obj


def _task_row(overrides=None):
    row = ['t1', 'task', '', 'lstm', 'completed', '{"lr": 0.01}', 100.0, None,
           '2026-01-01T00:00:00', '2026-01-02T00:00:00',
           '2026-01-01T01:00:00', '2026-01-02T00:00:00']
    for k, v in (overrides or {}).items():
        row[k] = v
    return tuple(row)


def test_training_load_validation_and_truncation():
    svc = _training_service([_task_row(),
                             _task_row({0: 't2', 5: '{"lr": NaN}'}),
                             _task_row({0: 't3', 6: 150.0}),
                             _task_row({0: 't4', 4: 'bogus'}),
                             _task_row({0: 't5', 11: None})])
    svc._load_existing_tasks()
    assert list(svc._training_tasks) == ['t1']
    assert svc._training_tasks_dropped == 4
    assert svc._training_tasks_degraded is True
    many = [_task_row({0: f't{i}'}) for i in range(1001)]
    svc2 = _training_service(many)
    svc2._load_existing_tasks()
    assert svc2._training_tasks_truncated is True
    assert len(svc2._training_tasks) == 1000


def test_prediction_load_validation_and_truncation():
    import threading
    from core.services.prediction_tracking_service import PredictionTrackingService
    now = datetime.now().isoformat()
    good = ('r1', 'v1', 'price', now, '{"price": 10}', 0.8, None, None, None)
    bad_nan = ('r2', 'v1', 'price', now, '{"price": NaN}', 0.8, None, None, None)
    bad_conf = ('r3', 'v1', 'price', now, '{"price": 10}', 1.5, None, None, None)
    bad_future = ('r4', 'v1', 'price',
                  (datetime.now() + timedelta(days=1)).isoformat(),
                  '{"price": 10}', 0.8, None, None, None)
    bad_settle = ('r5', 'v1', 'price', now, '{"price": 10}', 0.8, None, 0.9, None)
    svc = PredictionTrackingService.__new__(PredictionTrackingService)
    svc._prediction_records = {}
    svc._record_lock = threading.RLock()
    conn = _RowsConn([good, bad_nan, bad_conf, bad_future, bad_settle])
    svc._database_service = SimpleNamespace(get_connection=lambda pool: _cm(conn))
    svc._load_existing_records(limit=500)
    assert list(svc._prediction_records) == ['r1']
    assert svc._records_dropped == 4
    svc2 = PredictionTrackingService.__new__(PredictionTrackingService)
    svc2._prediction_records = {}
    svc2._record_lock = threading.RLock()
    rows = [(f'r{i}', 'v1', 'price', now, '{"price": 10}', 0.8, None, None, None)
            for i in range(6)]
    conn2 = _RowsConn(rows)
    svc2._database_service = SimpleNamespace(get_connection=lambda pool: _cm(conn2))
    svc2._load_existing_records(limit=5)
    assert svc2._records_truncated is True and len(svc2._prediction_records) == 5


# ---------- 10. 新浪列表 ----------
def test_sina_stock_list_sanitized(monkeypatch):
    from plugins.data_sources.stock.sina_plugin import SinaPlugin
    plugin = SinaPlugin.__new__(SinaPlugin)
    plugin.config = SimpleNamespace(timeout=5)
    plugin.logger = SimpleNamespace(info=lambda *a: None, debug=lambda *a: None,
                                    warning=lambda *a: None, error=lambda *a: None)
    page1 = [
        {'symbol': 'sh600000', 'code': '600000', 'name': '浦发银行',
         'trade': '10.5', 'changepercent': '1.2', 'volume': '1000'},
        {'symbol': 'sh600000', 'code': '600000', 'name': '浦发银行',
         'trade': '10.6', 'changepercent': '1.3', 'volume': '1000'},
        {'symbol': 'sz000001', 'code': '000001', 'name': 123,
         'trade': '-3', 'changepercent': '-150', 'volume': '-5'},
    ]
    pages = [json.dumps(page1, ensure_ascii=False), '[]']
    class _Resp:
        status_code = 200
        encoding = 'utf-8'
        def __init__(self, text):
            self._text = text
    calls = {'n': 0}
    def _get(url, params=None, **kw):
        text = pages[min(calls['n'], len(pages) - 1)]
        calls['n'] += 1
        return _Resp(text)
    plugin._session = SimpleNamespace(get=_get)
    import plugins.data_sources.stock.sina_plugin as sina_mod
    monkeypatch.setattr(sina_mod, '_sina_text_capped', lambda r: r._text)
    stocks = plugin._get_stock_list()
    assert [s['symbol'] for s in stocks] == ['600000.SH', '000001.SZ']
    assert plugin.last_partial is True
    bad = stocks[1]
    assert bad['trade'] is None and bad['volume'] is None
    assert bad['changepercent'] is None and bad['name'] == ''
    assert all(s.get('partial') for s in stocks)


# ---------- 11. 质量模型 ----------
def test_quality_models_true_zero_and_times():
    from core.data.unified_quality_models import (
        UnifiedDataQualityMetrics, QualityDimension, QualityDimensionScore,
        QualityCheckStatus, QualityIssue, QualityIssueLevel)
    m = UnifiedDataQualityMetrics(
        data_source='sina', table_name='kline',
        previous_score=Decimal('0'))
    assert m.to_dict()['previous_score'] == 0.0
    with pytest.raises(ValueError):
        UnifiedDataQualityMetrics(data_source='s', table_name='t',
                                  metric_date=date.today() + timedelta(days=1))
    pending = QualityDimensionScore(
        dimension=QualityDimension.COMPLETENESS, score=0.9,
        status=QualityCheckStatus.PENDING)
    assert pending.weighted_score is None
    done = QualityDimensionScore(
        dimension=QualityDimension.COMPLETENESS, score=0.0,
        status=QualityCheckStatus.COMPLETED)
    assert done.weighted_score == 0.0
    now = datetime.now()
    with pytest.raises(ValueError):
        QualityIssue(issue_id='i1', dimension=QualityDimension.ACCURACY,
                     level=QualityIssueLevel.HIGH, title='t', description='d',
                     created_at=now, is_resolved=True,
                     resolved_at=now - timedelta(hours=1))
    with pytest.raises(ValueError):
        QualityIssue(issue_id='i1', dimension=QualityDimension.ACCURACY,
                     level=QualityIssueLevel.HIGH, title='t', description='d',
                     created_at=now, is_resolved=False, resolved_at=now)
    issue = QualityIssue(issue_id='i1', dimension=QualityDimension.ACCURACY,
                         level=QualityIssueLevel.HIGH, title='t',
                         description='d', created_at=now)
    m2 = UnifiedDataQualityMetrics(data_source='s', table_name='t', issues=[issue])
    got = m2.get_high_priority_issues()
    got[0].title = 'mutated'
    assert m2.issues[0].title == 't'
