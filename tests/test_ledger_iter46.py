"""迭代46回归: except空返回长尾/质量None假优秀/风险规则缺数据/永久绿灯。"""
import types

import pandas as pd
import pytest


def test_pending_exposures_failure_raises_not_empty():
    from core.trading.order_executor import OrderExecutor
    ex = OrderExecutor.__new__(OrderExecutor)
    ex.repository = types.SimpleNamespace(
        get_active_orders=lambda account_id: (_ for _ in ()).throw(RuntimeError('db down')))
    with pytest.raises(RuntimeError):
        ex._pending_exposures('a1')


def test_pending_exposure_unknown_price_raises():
    from core.trading.order_executor import OrderExecutor
    ex = OrderExecutor.__new__(OrderExecutor)
    order = types.SimpleNamespace(
        order_status='submitted', order_type='buy', order_quantity=100,
        filled_quantity=0, order_price=None, stock_code='600519')
    ex.repository = types.SimpleNamespace(get_active_orders=lambda account_id: [order])
    with pytest.raises(ValueError):
        ex._pending_exposures('a1')


def test_check_risk_rules_missing_positions_unknown():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    m = EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    r = m.check_risk_rules({})
    assert r['status'] == 'UNKNOWN'
    assert r['risk_score'] is None
    assert r['assessed'] is False
    assert 'positions' in r['unknown']


def test_check_risk_rules_zero_value_positions_not_pass():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    m = EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    pos = [{'quantity': 0, 'price': 0}] * 3
    r = m.check_risk_rules({'positions': pos, 'portfolio_value': 100000})
    assert r['status'] != 'PASS'
    assert 'position_market_value' in r['unknown']


def test_check_risk_rules_explicit_empty_assessed():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    m = EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    r = m.check_risk_rules({'positions': [], 'portfolio_value': 100000})
    assert r['assessed'] is True
    assert r['status'] == 'WARNING'  # 分散度警告, 非未知


def test_health_metrics_unknown_not_healthy():
    from core.services.fault_tolerance_manager import (
        FailureDetector, HealthMetrics, HealthMonitor)
    from core.enums import HealthStatus
    hm = HealthMonitor.__new__(HealthMonitor)
    hm.health_thresholds = {
        'cpu_usage': {'warning': 80, 'critical': 95},
        'error_rate': {'warning': 0.05, 'critical': 0.15},
    }
    # 全未测量 -> UNKNOWN, 不报HEALTHY
    assert hm._evaluate_health_status(HealthMetrics()) == HealthStatus.UNKNOWN
    # 部分未评估 -> DEGRADED
    assert hm._evaluate_health_status(
        HealthMetrics(cpu_usage=10.0)) == HealthStatus.DEGRADED
    # 全实测正常 -> HEALTHY
    assert hm._evaluate_health_status(
        HealthMetrics(cpu_usage=10.0, error_rate=0.0)) == HealthStatus.HEALTHY
    fd = FailureDetector()
    assert fd.last_detection_error is None
    out = fd.detect_failures('n1', HealthMetrics())
    assert out == []
    assert 'error_rate' in fd.last_detection_unknown
    assert fd.last_detection_error is None


def test_data_anomaly_status_markers(tmp_path):
    from core.ai.data_anomaly_detector import DataAnomalyDetector
    det = DataAnomalyDetector(db_path=str(tmp_path / 'a.sqlite'))
    assert det.last_detection_status == 'never_run'
    assert det.detect_anomalies(pd.DataFrame(), 's', '600519', 'kline') == []
    assert det.last_detection_status == 'no_data'
    df = pd.DataFrame({'close': [10.0] * 30})
    det.detect_anomalies(df, 's', '600519', 'kline')
    assert det.last_detection_status in ('ok', 'partial')
    if det.last_detection_status == 'ok':
        assert det.last_detection_error is None
    assert det.get_anomaly_count() >= 0
    assert det.get_critical_count() >= 0
    stats = det.get_anomaly_statistics()
    assert stats['detection_status'] == det.last_detection_status


def test_trading_controller_risk_none_not_zero():
    from core.trading_controller import TradingController
    c = TradingController.__new__(TradingController)
    c.log_updated = types.SimpleNamespace(emit=lambda *a: None)
    c._trading_service = None
    c._trading_engine = None
    r = c.calculate_risk_metrics(None)
    assert r['max_drawdown'] is None and r['var_95'] is None
    assert r['assessed'] is False
    assert c.get_current_positions() is None


def test_db_error_rate_no_sample_none():
    from core.services.database_monitoring_service import DatabaseMonitoringService
    svc = DatabaseMonitoringService.__new__(DatabaseMonitoringService)
    svc._database_service = types.SimpleNamespace(_query_metrics={})
    assert svc._calculate_error_rate('p') is None
    assert svc._calculate_query_performance('p')['avg'] is None


def test_active_orders_db_failure_not_empty():
    from core.trading.order_repository import OrderRepository
    repo = OrderRepository.__new__(OrderRepository)
    repo.query_orders = lambda q, raise_on_error=False: (
        (_ for _ in ()).throw(RuntimeError('db down')) if raise_on_error else [])
    with pytest.raises(RuntimeError):
        repo.get_active_orders('a1')


def test_refresh_positions_db_failure_keeps_memory():
    from core.trading.account_manager import AccountManager
    am = AccountManager.__new__(AccountManager)
    import threading
    am._position_lock = threading.RLock()
    am._fund_info_lock = threading.RLock()
    am._positions = {'p1': object()}
    am._fund_infos = {'a1': object()}
    am.event_bus = types.SimpleNamespace(publish=lambda *a, **k: None)
    def boom(*a, **k):
        raise RuntimeError('db down')
    am.repository = types.SimpleNamespace(
        get_positions=boom, get_all_fund_infos=boom, get_accounts=boom)
    assert am.refresh_positions() is False
    assert 'p1' in am._positions  # 不清空
    assert am.refresh_fund_infos() is False
    assert 'a1' in am._fund_infos
    r = am.sync_all_from_database()
    assert r['positions'] == -1 and 'error' in r
    assert 'p1' in am._positions


def test_optimizer_metric_failure_none_not_best():
    from backtest.backtest_optimizer import ParallelBacktestEngine
    eng = ParallelBacktestEngine.__new__(ParallelBacktestEngine)
    eng.logger = types.SimpleNamespace(error=lambda *a: None)
    assert eng._calculate_optimization_metric(
        pd.DataFrame({'x': [1]}), 'sharpe_ratio') is None
    assert eng._calculate_optimization_metric(
        pd.DataFrame({'returns': []}), 'sharpe_ratio') is None
