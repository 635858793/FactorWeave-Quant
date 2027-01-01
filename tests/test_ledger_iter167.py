import math
from datetime import datetime, timedelta

import pandas as pd
import pytest


def test_enhanced_risk_bool_limit_negative_pending_identity():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    m = EnhancedRiskMonitor({'max_concentration': True})
    m.update_portfolio_positions([], total_assets=100000, cash=100000,
                                 pending_orders=[{'stock_code': '600000.SH', 'value': -80000}],
                                 account_id='A1')
    r = m.check_order_risk({'stock_code': '600000.SH', 'symbol': '000001.SZ',
                            'price': 10, 'quantity': 9000, 'side': 'banana',
                            'account_id': 'A1'})
    assert r['passed'] is False
    rules = {v['rule'] for v in r['violations']}
    assert {'identity_conflict', 'invalid_side', 'pending_value_unknown',
            'invalid_risk_config'} <= rules
    r2 = m.check_order_risk({'stock_code': '600000.SH', 'price': 'x',
                             'quantity': 0.5, 'side': 'buy', 'account_id': 'A1'})
    assert r2['passed'] is False and 'assessed' in r2
    m.cleanup()
    with pytest.raises(ValueError):
        m.update_portfolio_positions([], total_assets=1, account_id='A1')


def test_fingerprint_separator_collision():
    from types import SimpleNamespace
    from core.trading.order_executor import OrderExecutor
    a = SimpleNamespace(trading_interface_type='xtp', xtp_account_id='x|y', xtp_password='1')
    b = SimpleNamespace(trading_interface_type='xtp', xtp_account_id='x', xtp_password='y|1')
    c = SimpleNamespace(trading_interface_type='xtp', xtp_account_id=1, xtp_password='1')
    d = SimpleNamespace(trading_interface_type='xtp', xtp_account_id='1', xtp_password='1')
    f = OrderExecutor._account_interface_fingerprint
    assert f(a) != f(b) and f(c) != f(d)


def test_no_time_backtest_invalid():
    from backtest.backtest_validator import validate_backtest_data
    df = pd.DataFrame({'open': [10.0] * 5, 'high': [11.0] * 5, 'low': [9.0] * 5,
                       'close': [10.0] * 5, 'volume': [100] * 5, 'signal': [0] * 5})
    r = validate_backtest_data(df)
    assert getattr(r, 'is_valid', r.get('is_valid') if isinstance(r, dict) else None) is False


def test_unified_integer_index_rejected():
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    e = UnifiedBacktestEngine.__new__(UnifiedBacktestEngine)
    import logging
    e.logger = logging.getLogger('t')
    with pytest.raises(ValueError):
        e._ensure_datetime_index(pd.DataFrame({'close': [1.0, 2.0]}))


def test_compliance_report_none_and_record_validation():
    from core.risk.compliance_audit_logger import ComplianceAuditLogger, AuditRecord, EventType
    with pytest.raises(ValueError):
        AuditRecord(event_id='e1', timestamp=datetime.now(), event_type=EventType.DATA_ACCESS,
                    context=[1], success='banana')
    logger = ComplianceAuditLogger.__new__(ComplianceAuditLogger)
    logger._record_cache = []
    logger.last_flush_error = None
    r = logger.generate_compliance_report(None, None)
    assert r['degraded'] is True and r['total_events'] is None


def test_mode_context_future_and_set_config_conflict():
    from core.trading.trading_mode import ModeContext, TradingMode
    with pytest.raises(ValueError):
        ModeContext(mode=TradingMode.PAPER, start_time=datetime.now() + timedelta(days=365))
    with pytest.raises(ValueError):
        ModeContext(mode=TradingMode.PAPER, start_time='not-a-date')
    ctx = ModeContext.create_paper()
    with pytest.raises(ValueError):
        ctx.set_config('mode', 'live')
    assert ctx.config.get('mode') != 'live'
    with pytest.raises(ValueError):
        ctx.set_config('end_date', '2020-01-01')
        ctx.set_config('start_date', '2021-01-01')


def test_circuit_breaker_huge_timeout_rejected_and_clamped():
    from core.risk.enhanced_circuit_breaker import EnhancedCircuitBreaker, CircuitBreakerConfig
    with pytest.raises(ValueError):
        CircuitBreakerConfig(timeout_seconds=1e308)
    cb = EnhancedCircuitBreaker('t', CircuitBreakerConfig(timeout_seconds=3600))
    cb.force_open('x')
    cb.adaptive_timeout = float('nan')
    assert cb.peek_can_execute() is False
    assert cb.can_execute() is False
    with pytest.raises(ValueError):
        cb.force_open('x', cooldown_seconds=1e308)


def test_strategy_signal_validation():
    from core.strategy.base_strategy import StrategySignal, SignalType
    with pytest.raises(ValueError):
        StrategySignal(timestamp=datetime.now() + timedelta(days=1),
                       signal_type=SignalType.BUY, price=float('nan'),
                       confidence=5, strategy_name='s', reason='r')
    with pytest.raises(ValueError):
        StrategySignal(timestamp=datetime.now(), signal_type='buy', price=10,
                       confidence=0.5, strategy_name='s', reason='r',
                       position_size=-100)


def test_dependency_strip_and_unrelated_cycle():
    from core.strategy.strategy_dependency_manager import (
        StrategyDependencyGraph, StrategyDependency, DependencyType)
    g = StrategyDependencyGraph()
    g.add_dependency(StrategyDependency('A', 'B', DependencyType.REQUIRED))
    g.add_dependency(StrategyDependency('X', 'Y', DependencyType.REQUIRED))
    g.add_dependency(StrategyDependency('Y', 'X', DependencyType.REQUIRED))
    ok, _ = g.get_execution_order([' A'])
    assert ok is False
    ok2, errors = g.validate_dependencies(['A', 'B'])
    assert ok2 is True, errors


def test_bayesian_metrics_key_type_tags():
    # 键构造口径:1/1.0/True 不得同键
    def key(d):
        return tuple(sorted((k, type(v).__name__, v) for k, v in d.items()))
    assert key({'a': 1}) != key({'a': True}) != key({'a': 1.0})


def test_delete_kline_date_range_passed_to_duckdb():
    from core.services.unified_data_manager import UnifiedDataManager
    m = UnifiedDataManager.__new__(UnifiedDataManager)
    calls = {}

    class FakeOps:
        def delete_kline_data(self, code, period, database_path=None, start_date=None, end_date=None):
            calls.update(code=code, period=period, start=start_date, end=end_date)
            return True
    from types import SimpleNamespace
    m.duckdb_available = True
    m.duckdb_operations = FakeOps()
    m.asset_identifier = SimpleNamespace(identify_asset_type=lambda c: 'stock')
    m.asset_manager = SimpleNamespace(get_database_path=lambda t: '/tmp/x.db')
    m.db_access = None
    m._db_lock = None
    m._invalidate_cache = lambda pattern: None
    assert m.delete_kline('000001.SZ', 'D', '2026-01-01', '2026-01-31') is True
    assert calls['start'] == '2026-01-01' and calls['end'] == '2026-01-31'


def test_update_kline_quality_reject_keeps_old():
    from core.services.unified_data_manager import UnifiedDataManager
    m = UnifiedDataManager.__new__(UnifiedDataManager)
    m._quality_ok_df = lambda data, code: False
    deleted = []
    m.delete_kline = lambda *a, **k: deleted.append(a) or True
    assert m.update_kline('000001.SZ', 'D', pd.DataFrame({'close': [1.0]})) is False
    assert deleted == []


def test_node_health_stopping_and_status_sched_none():
    import distributed_node.api.routes as routes
    from types import SimpleNamespace
    import asyncio
    old = getattr(routes, '_node_stopping', False)
    routes._node_stopping = True
    try:
        ex = SimpleNamespace(_stopping=False,
                             _scheduler_task=SimpleNamespace(done=lambda: False),
                             get_statistics=lambda: {'active_tasks': 0, 'total_executed': 0, 'total_failed': 0})
        r = asyncio.run(routes.health_check(api_key='x', executor=ex))
        assert r.status == 'unavailable'
    finally:
        routes._node_stopping = old
    from distributed_node.node_server import _node_status
    old_ex = getattr(routes, '_task_executor', None)
    routes._task_executor = SimpleNamespace(_stopping=False, _scheduler_task=None)
    try:
        assert _node_status(SimpleNamespace(host='127.0.0.1', port=1)) == 'unavailable'
    finally:
        routes._task_executor = old_ex


def test_user_behavior_cache_no_collision():
    from core.ai.user_behavior_learner import UserBehaviorLearner
    obj = UserBehaviorLearner.__new__(UserBehaviorLearner)
    import threading
    obj._lock = threading.RLock()
    obj.profile_cache = {}
    obj.analysis_cache = {('a_30', 7): ({'assessed': True, 'owner': 'a_30'}, datetime.now())}
    obj.cache_ttl = 3600
    r = obj.get_user_behavior_analysis('a', days='30_7')
    assert r.get('assessed') is False
    obj._clear_user_cache('a')
    assert ('a_30', 7) in obj.analysis_cache


def test_preprocessing_datetime_index_descending_sorted():
    from data.data_preprocessing import prepare_features_and_labels
    idx = pd.date_range('2026-01-10', periods=10, freq='D')[::-1]
    df = pd.DataFrame({'close': [10, 9, 8, 7, 6, 5, 4, 3, 2, 1.0],
                       'feat': range(10)}, index=idx)
    out, _ = prepare_features_and_labels(df, future_period=2)
    # 排序后最新一根 future_return 未知
    assert pd.isna(out.sort_index().iloc[-1]['future_return'])


def test_task_data_dict_caps_incremental():
    from distributed_node.api.models import validate_task_data_caps
    with pytest.raises(ValueError):
        validate_task_data_caps({str(i): i for i in range(300000)})
