"""台账迭代14回归:编造成功率/质量分未知维度/假成功判定/fail-closed。"""
import pandas as pd
import pytest


def test_quality_missing_columns_not_full_score():
    from core.services.enhanced_data_manager import DataQualityMonitor
    m = DataQualityMonitor.__new__(DataQualityMonitor)
    junk = pd.DataFrame({'foo': [1, 2, 3], 'bar': [4, 5, 6]})
    assert m._check_accuracy_enhanced(junk, 'kline') < 0.2
    assert m._check_timeliness(junk) is None
    assert m._check_consistency(junk, 'kline') is None
    assert m.calculate_quality_score(junk, 'kline', data_source='tushare') < 0.6


def test_quality_good_kline_still_high():
    from core.services.enhanced_data_manager import DataQualityMonitor
    m = DataQualityMonitor.__new__(DataQualityMonitor)
    df = pd.DataFrame({
        'datetime': pd.date_range(end=pd.Timestamp.now(), periods=5, freq='min'),
        'open': [10.] * 5, 'high': [11.] * 5, 'low': [9.] * 5,
        'close': [10.5] * 5, 'volume': [100] * 5})
    assert m.calculate_quality_score(df, 'kline') > 0.8


def test_unified_monitor_unknown_not_full():
    from core.services.unified_data_quality_monitor import UnifiedDataQualityMonitor
    mon = UnifiedDataQualityMonitor.__new__(UnifiedDataQualityMonitor)
    df = pd.DataFrame({'x': [1, 2]})
    r = mon._check_timeliness(df, {}, 'kline')
    assert r.score == 0.0 and r.passed is False
    r = mon._check_accuracy(df, {'numeric_columns': []}, 'kline')
    assert r.score == 0.0 and r.passed is False
    r = mon._check_conformity(df, {}, 'kline')
    assert r.score == 0.0 and r.passed is False


def test_unified_monitor_ohlc_error_deducts():
    from core.services.unified_data_quality_monitor import UnifiedDataQualityMonitor
    mon = UnifiedDataQualityMonitor.__new__(UnifiedDataQualityMonitor)
    df = pd.DataFrame({'open': [10.], 'high': [9.], 'low': [8.], 'close': [10.]})
    r = mon._check_accuracy(df, {'numeric_columns': ['open', 'high', 'low', 'close'],
                                 'ohlc_logic': True}, 'kline')
    assert r.score < 1.0


def test_router_unknown_source_fail_closed():
    from core.data_source_router import DataSourceRouter
    from core.plugin_types import DataType
    router = DataSourceRouter.__new__(DataSourceRouter)
    router.data_sources = {}
    assert router._supports_data_type('nope', DataType.HISTORICAL_KLINE) is False


def test_fund_flow_empty_not_success_source():
    pytest.importorskip('PyQt5.QtChart')
    from components.fund_flow import FundFlowWidget
    w = FundFlowWidget.__new__(FundFlowWidget)
    out = w._process_data_manager_result({})
    assert out['source'] == 'No_Data_Available'


def test_risk_confidence_insufficient_history_zero():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    m = EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    m._get_metric_history = lambda name, limit=20: []
    assert m._calculate_confidence('x', 1.0) == 0.0


def test_notification_accepts_metadata():
    import inspect
    from core.services.notification_service import NotificationService
    assert 'metadata' in inspect.signature(NotificationService.send_notification).parameters
