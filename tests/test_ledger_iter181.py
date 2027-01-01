import math
from datetime import datetime, timedelta

import pytest


def test_strict_bool_huge_int_no_overflow():
    from core.bool_parsing import strict_bool
    assert strict_bool(10**400) is False
    assert strict_bool(1) is True


def test_exchange_id_pseudo_rejected_no_crash():
    from core.trading.trading_types import is_valid_exchange_order_id, ExecutionResult, ExecutionStatus
    for bad in ('1e999', '9'*400, '1e5', '1_000', '+123'):
        assert is_valid_exchange_order_id(bad) is False
    r = ExecutionResult(order_id='o1', status=ExecutionStatus.SUCCESS,
                        exchange_order_id='1e999', details={'operation': 'submit'})
    assert r.status == ExecutionStatus.UNKNOWN


def test_normalize_submit_duck_receipt_no_bypass():
    from core.trading.order_executor import OrderExecutor
    from core.trading.trading_types import ExecutionStatus
    class O: order_id = 'o1'
    class R:
        order_id = 'o1'; status = 'success'; exchange_order_id = None
        message = ''; simulated = False; details = {'operation': 'query'}
    r = OrderExecutor._normalize_submit_result(O(), R(), 'real')
    assert r.status == ExecutionStatus.UNKNOWN


def test_miniqmt_local_id_none_no_claim():
    from core.trading.interfaces.miniqmt_trading_interface import MiniQMTTradingInterface
    obj = MiniQMTTradingInterface.__new__(MiniQMTTradingInterface)
    obj._orders = {'localA': {}, 'localB': {'exchange_order_id': 'EXB'}}
    assert obj._local_id_for({'order_remark': 'unknown', 'order_id': None}) is None
    assert obj._local_id_for({'order_remark': 'localA', 'order_id': 'EXB'}) is None
    assert obj._local_id_for({'order_remark': 'localB', 'order_id': 'EXB'}) == 'localB'


def test_account_fund_position_consistency():
    from core.trading.account_models import FundInfo, Position
    base = dict(account_id='a', total_balance=0, available_balance=1e9, frozen_balance=0,
                market_value=0, total_assets=0, profit_loss=0, profit_loss_ratio=0,
                margin_used=0, margin_available=0, maintenance_margin=0,
                update_time=datetime.now().isoformat())
    with pytest.raises(ValueError):
        FundInfo.from_dict(base)
    now = datetime.now().isoformat()
    pos = dict(position_id='', stock_code='', account_id='a', asset_type='stock_a',
               stock_name='x', side='long', quantity=1000, available_quantity=1000,
               open_price=10, current_price=0, market_value=999999, cost_price=10,
               cost_value=1, profit_loss=0, profit_loss_ratio=0,
               open_time=now, update_time=now)
    with pytest.raises(ValueError):
        Position.from_dict(pos)


def test_order_cache_future_and_commission():
    from core.trading.order_cache import OrderCache
    from core.trading.order_models import Order, OrderType, OrderCategory, OrderStatus
    from core.trading.account_models import AssetType
    def mk(**kw):
        d = dict(order_id='o1', strategy_id='s', asset_type=AssetType.STOCK_A,
                 stock_code='600000', order_type=OrderType.BUY,
                 order_category=OrderCategory.LIMIT, order_price=10.0,
                 order_quantity=100, order_status=OrderStatus.SUBMITTED,
                 create_time=datetime.now(), update_time=None,
                 user_id='u', account_id='a')
        d.update(kw); return Order(**d)
    c = OrderCache()
    assert c.set(mk())
    assert c.update(mk(update_time=datetime.now() + timedelta(days=365), commission=float('nan'))) is False
    o2 = mk(); o2.exchange_order_id = 'EX2'
    assert c.update(o2) is True
    o3 = mk(); o3.exchange_order_id = 'EX3'
    assert c.update(o3) is False


def test_notification_false_not_enabled():
    from core.services.notification_service import AlertRule, RuleCondition, AlertLevel, NotificationService
    with pytest.raises(ValueError):
        AlertRule(rule_id='r', name='n', description='', metric_name='m',
                  condition=RuleCondition.GREATER_THAN, threshold_value=float('nan'),
                  alert_level=AlertLevel.INFO, channels='email', enabled='false')
    rule = AlertRule(rule_id='r', name='n', description='', metric_name='m',
                     condition=RuleCondition.GREATER_THAN, threshold_value=1.0,
                     alert_level=AlertLevel.INFO, channels=['email'], enabled='false')
    assert rule.enabled is False
    svc = NotificationService.__new__(NotificationService)
    import threading
    svc._alert_rules = {}; svc._rule_lock = threading.Lock()
    assert svc.add_alert_rule(rule)
    assert svc.get_all_alert_rules(enabled_only=True) == []
    assert svc.update_alert_rule('r', threshold_value=float('nan')) is False


def test_unified_market_identity_and_ohlc_gate():
    from core.services.unified_data_manager import UnifiedDataManager
    m = UnifiedDataManager.__new__(UnifiedDataManager)
    m.duckdb_available = False; m.duckdb_operations = None; m.db_access = None; m._db_lock = None
    assert m.update_stock('000001', {'code': '600000'}) is False
    assert m.add_market_data({'code': '000001', 'trade_date': '2999-01-01', 'open': 10,
                              'high': float('nan'), 'low': 9, 'close': 10, 'volume': -1}) is False
    assert m.add_market_data({'code': '000001', 'trade_date': '2026-01-01', 'close': 10}) is False


def test_asset_health_not_configured_not_error():
    from core.services.asset_service import AssetService
    class M:
        tet_enabled = True
        def health_check(self): return {'status': 'healthy'}
    class S:
        def health_check(self): return {'status': 'healthy'}
    svc = AssetService(M(), S(), None)
    svc.get_supported_asset_types = lambda: []
    svc.get_provider_info = lambda: [{'status': 'active'}]
    assert svc.health_check()['status'] == 'healthy'


def test_sentiment_score_domain():
    from plugins.sentiment_data_source_interface import SentimentData
    with pytest.raises(ValueError):
        SentimentData(indicator_name='x', value=50, status='', change=0, signal='',
                      suggestion='', timestamp=datetime.now(), source='s', score=-1)
    with pytest.raises(ValueError):
        SentimentData(indicator_name='x', value=50, status='', change=0, signal='',
                      suggestion='', timestamp=datetime.now() + timedelta(days=1),
                      source='s', score=0.5, confidence_calibrated='false')


def test_circuit_generator_not_success():
    from core.risk.enhanced_circuit_breaker import EnhancedCircuitBreaker
    cb = EnhancedCircuitBreaker('t181')
    def gen():
        yield 1
    with pytest.raises(TypeError):
        cb.call(gen)
    assert cb.metrics.successful_calls == 0


def test_audit_record_deepcopy_checksum():
    from core.risk.compliance_audit_logger import AuditRecord, EventType
    ctx = {'a': 1}
    r = AuditRecord(event_id='e1', timestamp=datetime.now(), event_type=EventType.DATA_ACCESS,
                    context=ctx, checksum='deadbeef')
    ctx['a'] = 999
    assert r.context['a'] == 1 and r.checksum != 'deadbeef'
    with pytest.raises(ValueError):
        AuditRecord(event_id=123, timestamp=datetime.now(), event_type=EventType.DATA_ACCESS)


def test_environment_detect_and_set_guard():
    from core.services.environment_service import EnvironmentService, EnvironmentType
    svc = EnvironmentService.__new__(EnvironmentService)
    svc._current_environment = EnvironmentType.LOCAL
    svc._environment_info = None
    assert svc.detect_environment() == {}
    with pytest.raises(ValueError):
        svc.set_environment('local')
    assert svc._current_environment == EnvironmentType.LOCAL
