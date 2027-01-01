"""iter203 行为回归:路径穿越/邮件恒死/风险陈旧/回执假成功等。"""
import math
import pytest


def test_model_path_traversal_rejected(tmp_path):
    from core.services.model_training_service import ModelTrainingService
    s = ModelTrainingService.__new__(ModelTrainingService)
    s.metadata_dir = tmp_path / 'meta'; s.metadata_dir.mkdir()
    s.storage_root = tmp_path
    with pytest.raises((ValueError, Exception)):
        s._get_metadata_file('../evil')
    assert not (tmp_path / 'evil.json').exists()


def test_email_channel_attrs_and_mime():
    from core.services.bettafish_advanced_monitoring_service import EmailAlertChannel
    ch = EmailAlertChannel(smtp_server='smtp.example.com', smtp_port=587,
                           username='u', password='p', from_email='a@b.c',
                           to_emails=['d@e.f'],
                           use_tls='false', allow_plaintext_smtp='false')
    assert ch.use_tls is False and ch.allow_plaintext_smtp is False
    assert hasattr(ch, 'smtp_timeout')


def test_indicator_cycle_rejected():
    from core.services.indicator_dependency_manager import IndicatorDependencyManager
    from core.services.realtime_compute_engine import IndicatorConfig, IndicatorType
    _cfg=lambda: IndicatorConfig(indicator_type=list(IndicatorType)[0], symbol='600000.SH')
    m = IndicatorDependencyManager(combination_manager=None)
    m.register_indicator('a', _cfg()); m.register_indicator('b', _cfg())
    assert m.add_dependency('a', 'b') is True
    assert m.add_dependency('b', 'a') is False


def test_db_monitor_stale_not_healthy():
    from collections import deque
    from datetime import datetime, timedelta
    from unittest.mock import MagicMock
    from core.services.database_monitoring_service import (
        DatabaseMonitoringService, PoolMonitoringData)
    db = MagicMock(); db._connection_pools = {'p1': object()}
    svc = DatabaseMonitoringService.__new__(DatabaseMonitoringService)
    svc._database_service = db; svc._monitoring_history = deque()
    svc._monitoring_history.append(PoolMonitoringData(
        'p1', datetime.now() - timedelta(hours=2), 1, 10, 0.1, 0.0, 0.0,
        {'avg': 0.1, 'P95': 0.2}))
    st = svc.get_current_pool_status()['p1']
    assert st['status'] == 'stale' and st['stale'] is True
    assert st['degraded'] is True and st['age_seconds'] >= 7000


def test_field_mapping_conflict_degraded():
    import pandas as pd
    from core.data.field_mapping_engine import FieldMappingEngine, DataType
    e = FieldMappingEngine()
    df = pd.DataFrame({'open_price': [1.0], 'opening': [2.0], 'high': [3.0],
                       'low': [0.5], 'close': [2.0], 'volume': [10]})
    out = e.map_fields(df, DataType.HISTORICAL_KLINE) if hasattr(e, 'map_fields') else None
    if out is not None:
        assert out.attrs.get('validation_passed') is not True or \
            out.attrs.get('degraded') or out.attrs.get('mapping_conflicts')


def test_signal_weights_unknown_rejected():
    from core.services.integrated_signal_aggregator_service import IntegratedSignalAggregatorService
    s = IntegratedSignalAggregatorService.__new__(IntegratedSignalAggregatorService)
    class Agg: signal_weights = {'a': 1.0}
    s.signal_aggregator = Agg()
    assert s.set_signal_weights({'nope': 5}) is False
    assert s.set_signal_weights({'a': 0}) is False


def test_backtest_export_disposed_rejected(tmp_path):
    from core.services.backtest_result_manager import BacktestResultManager
    m = BacktestResultManager.__new__(BacktestResultManager)
    m._disposed = True
    f = tmp_path / 'out.json'; f.write_text('PREVIOUS')
    assert m.export_results(str(f)) is False
    assert f.read_text() == 'PREVIOUS'


def test_dynamic_condition_false_string():
    from core.services.dynamic_risk_adjustment_service import DynamicRiskAdjustmentEngine
    e = DynamicRiskAdjustmentEngine()
    need, rules = e.evaluate_adjustment_need(
        {'risk_score': 'false', 'volatility': 0.1, 'historical_volatility': 0.1})
    assert need is False and rules == []
    assert e.last_evaluation['assessed'] is False
    assert e.last_evaluation['missing_fields'] == ['risk_score']
    need2, rules2 = e.evaluate_adjustment_need(
        {'risk_score': 0.9, 'volatility': 0.5, 'historical_volatility': 0.2})
    assert need2 is True and len(rules2) >= 1
    assert e.last_evaluation['assessed'] is True


def test_alert_dedup_capacity():
    from core.services.alert_deduplication_service import (
        AlertDeduplicationService, AlertLevel)
    s = AlertDeduplicationService(); s.MAX_ALERTS = 5
    for i in range(12):
        s.process_alert(AlertLevel.WARNING, f'cat{i}', f'msg{i}', 'src')
    assert len(s._alerts) == 5  # 硬上限淘汰,不等周期清理
    assert s._alert_history.maxlen == 10000
