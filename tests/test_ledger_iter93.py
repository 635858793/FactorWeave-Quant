# 迭代93回归: 回调双计/活对象/紧急审计/查单故障/风控送达/持仓归一/缓存复活
import math
from datetime import datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest


def _order(qty=1000):
    from core.trading.order_models import Order, OrderStatus, OrderType
    from core.plugin_types import AssetType
    from core.trading.order_models import OrderCategory
    return Order(order_id='o1', strategy_id='s', asset_type=AssetType.FUTURES,
                 stock_code='rb2501', order_type=OrderType.BUY,
                 order_category=OrderCategory.LIMIT, order_price=10.0,
                 order_quantity=qty, order_status=OrderStatus.SUBMITTED,
                 create_time=datetime.now(), update_time=datetime.now(),
                 account_id='acc1', metadata={})


def test_ctp_order_then_trade_no_double_count():
    from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
    iface = CTPTradingInterface.__new__(CTPTradingInterface)
    import threading
    iface._order_lock = threading.RLock()
    iface._orders = {'o1': _order()}
    iface._exchange_order_map = {'x1': 'o1'}
    iface._processed_trades = set()
    iface.event_bus = None
    iface.bound_account_id = 'acc1'
    # 订单回调先到:累计100只对账不改量
    iface._on_order_data(SimpleNamespace(
        order_id='x1', status='PARTTRADED', traded_volume=100, volume=1000))
    assert iface._orders['o1'].filled_quantity == 0
    assert iface._orders['o1'].metadata.get('fill_pending_reconcile') is True
    # 成交回调增量记账,不双计成200
    iface._on_trade_data(SimpleNamespace(
        order_id='x1', trade_id='t1', price=10.0, volume=100))
    assert iface._orders['o1'].filled_quantity == 100
    assert not iface._orders['o1'].metadata.get('fill_pending_reconcile')
    # 终态累计落定
    _ref = iface._orders['o1']
    iface._on_order_data(SimpleNamespace(
        order_id='x1', status='ALLTRADED', traded_volume=1000, volume=1000))
    assert _ref.filled_quantity == 1000


def test_xtp_pro_order_then_trade_no_double_count():
    from core.trading.interfaces.xtp_pro_trading_interface import (
        XTPProTradingInterface)
    iface = XTPProTradingInterface.__new__(XTPProTradingInterface)
    import threading
    iface._order_lock = threading.RLock()
    iface._orders = {'o1': _order()}
    iface._exchange_order_map = {'9': 'o1'}
    iface.event_bus = None
    iface.account_id = 'acc1'
    iface.bound_account_id = 'acc1'
    iface._on_order_event(SimpleNamespace(
        order_xtp_id=9, order_status=51, filled_quantity=100, avg_price=10.0))
    assert iface._orders['o1'].filled_quantity == 0
    iface._on_trade_event(SimpleNamespace(
        order_xtp_id=9, trade_id='t1', price=100000, quantity=100))
    assert iface._orders['o1'].filled_quantity == 100


def test_emergency_audit_partial_cancel_not_success():
    from core.risk.risk_event_subscribers import RiskEventSubscriber
    sub = RiskEventSubscriber.__new__(RiskEventSubscriber)
    captured = {}
    sub._audit_logger = SimpleNamespace(
        _on_risk_emergency_liquidation=lambda e, success, detail:
        captured.update(success=success, detail=detail))
    sub._resolve_order_service = lambda: SimpleNamespace(
        cancel_all_active_orders=lambda: 1,
        last_cancel_all_detail={'total': 3, 'cancelled': 1, 'failed': 2,
                                'unknown': 0})
    sub._resolve_executor = lambda: SimpleNamespace(
        halt_trading=lambda **k: None, is_halted=lambda: True,
        emergency_liquidate=lambda reason='': {
            'submitted': 1, 'skipped': [], 'failed': 0,
            'pending_reconcile': 0, 'positions': 1, 'accounts': 1})
    sub._handle_risk_emergency_liquidation(SimpleNamespace(alert={}))
    assert captured['success'] is False


def test_emergency_audit_liquidate_failed_not_success():
    from core.risk.risk_event_subscribers import RiskEventSubscriber
    sub = RiskEventSubscriber.__new__(RiskEventSubscriber)
    captured = {}
    sub._audit_logger = SimpleNamespace(
        _on_risk_emergency_liquidation=lambda e, success, detail:
        captured.update(success=success))
    sub._resolve_order_service = lambda: SimpleNamespace(
        cancel_all_active_orders=lambda: 0,
        last_cancel_all_detail={'total': 0, 'cancelled': 0, 'failed': 0,
                                'unknown': 0})
    sub._resolve_executor = lambda: SimpleNamespace(
        halt_trading=lambda **k: None, is_halted=lambda: True,
        emergency_liquidate=lambda reason='': {
            'submitted': 0, 'skipped': [], 'failed': 1,
            'pending_reconcile': 0, 'positions': 1, 'accounts': 1})
    sub._handle_risk_emergency_liquidation(SimpleNamespace(alert={}))
    assert captured['success'] is False


def test_risk_publish_no_handler_not_delivered(monkeypatch):
    import core.risk_alert as ra
    mgr = ra.RiskAlertSystem.__new__(ra.RiskAlertSystem)
    alert = {'message': 'x', 'level': 'critical'}
    fake_bus = SimpleNamespace(publish=lambda *a, **k: {
        'published': True, 'handlers': 0, 'handled': 0, 'errors': 0,
        'deduplicated': False})
    monkeypatch.setattr('core.events.event_bus.get_event_bus',
                        lambda: fake_bus)
    mgr._emergency_liquidation(alert)
    assert alert['action_delivered'] is False
    assert mgr.last_action_error


def test_normalize_position_object_deepcopy_and_short():
    from core.trading.account_manager import AccountManager
    from core.trading.account_models import Position, PositionSide
    from core.plugin_types import AssetType
    mgr = AccountManager.__new__(AccountManager)
    raw = Position(position_id='old', account_id='acc1',
                   asset_type=AssetType.FUTURES, stock_code='rb2501',
                   stock_name='rb', side=PositionSide.LONG, quantity=-5,
                   available_quantity=5, open_price=10.0, current_price=11.0,
                   market_value=55.0, cost_price=10.0, cost_value=50.0,
                   profit_loss=5.0, profit_loss_ratio=0.1,
                   open_time=datetime.now(), update_time=datetime.now())
    pos = mgr._normalize_broker_position(
        SimpleNamespace(account_id='acc1'), raw)
    assert pos is not raw and pos.quantity == 5
    assert pos.side == PositionSide.SHORT
    assert raw.quantity == -5  # 活对象未改写
    assert pos.position_id == 'acc1:futures:short:rb2501'


def test_normalize_position_future_open_time_rejected():
    from core.trading.account_manager import AccountManager
    mgr = AccountManager.__new__(AccountManager)
    raw = {'symbol': '000001', 'quantity': 100, 'available_quantity': 100,
           'avg_price': 10.0,
           'open_time': (datetime.now() + timedelta(days=1)).isoformat()}
    assert mgr._normalize_broker_position(
        SimpleNamespace(account_id='acc1'), raw) is None


def test_ctp_query_positions_unknown_cost_returns_none():
    from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
    iface = CTPTradingInterface.__new__(CTPTradingInterface)
    iface.bound_account_id = 'acc1'
    iface.get_position = lambda symbol=None: {
        'rb2501': {'long_pos': 2, 'short_pos': 0, 'long_frozen': 0,
                   'short_frozen': 0, 'long_price': None}}
    assert iface.query_positions('acc1') is None
    iface.get_position = lambda symbol=None: {
        'rb2501': {'long_pos': 2, 'short_pos': 0, 'long_frozen': 5,
                   'short_frozen': 0, 'long_price': 3500.0,
                   'last_price': 3510.0}}
    pos = iface.query_positions('acc1')
    assert pos[0].open_price == 3500.0 and pos[0].available_quantity == 0
    assert pos[0].metadata.get('reconciliation_required') is True


def test_strategy_cache_service_down_fail_closed():
    from core.trading.strategy_manager import StrategyManager
    import threading, time
    mgr = StrategyManager.__new__(StrategyManager)
    mgr._cache_lock = threading.RLock()
    mgr._strategy_cache = {('', 's1'): (SimpleNamespace(enabled=True),
                                        time.time())}
    mgr._get_strategy_service = lambda: None
    assert mgr.get_strategy('s1') is None


def test_param_custom_validator_not_cached():
    from core.strategy.parameter_manager import ParameterValidator
    pm = ParameterValidator.__new__(ParameterValidator)
    param = SimpleNamespace(name='p', param_type=int, min_value=None,
                            max_value=None, choices=None, required=False,
                            custom_validator=lambda v: v > 0)
    assert pm._generate_cache_key(param, 1) == ''


def test_ml_nan_prediction_degraded():
    from core.signal.enhanced import EnhancedSignal
    gen = EnhancedSignal.__new__(EnhancedSignal)
    gen.ml_model = SimpleNamespace(
        predict_proba=lambda x: [[0.5, float('nan')]])
    gen.get_param = lambda name, default=None: {
        'enable_ml': True, 'ml_threshold': 0.6}.get(name, default)
    gen._prepare_ml_features = lambda data: [[1.0]]
    assert gen._calculate_ml_signal(pd.DataFrame()) == 0.0
    assert gen.last_ml_degraded is True


def test_validate_data_future_with_unparseable():
    from core.strategy.base_strategy import BaseStrategy
    strat = SimpleNamespace(
        get_required_columns=lambda: ['close'])
    strat.validate_data = lambda df: BaseStrategy.validate_data(strat, df)
    df = pd.DataFrame({'close': [1.0, 2.0, 3.0]},
                      index=['2026-01-01', 'bad',
                             (datetime.now() + timedelta(days=30)).isoformat()])
    ok, errors = strat.validate_data(df)
    assert not ok and any('future' in e for e in errors)


def test_bar_days_approx_disclosure():
    from backtest.backtest_optimizer import VectorizedBacktestEngine
    df = pd.DataFrame({'close': [1.0, 2.0]})
    assert VectorizedBacktestEngine._bar_days_approx(df) is True
    df2 = pd.DataFrame({'close': [1.0, 2.0]},
                       index=pd.to_datetime(['2026-01-01', '2026-01-02']))
    assert VectorizedBacktestEngine._bar_days_approx(df2) is False


def test_migration_progress_nan_rejected():
    from core.migration.migration_monitor import MigrationMonitor
    mon = MigrationMonitor.__new__(MigrationMonitor)
    mon.tasks = {'t1': SimpleNamespace(progress_percentage=0)}
    mon.task_callbacks = []
    import logging
    mon.logger = logging.getLogger('t')
    with pytest.raises(ValueError):
        mon.update_task_progress('t1', float('nan'))
    assert mon.tasks['t1'].progress_percentage == 0


def test_alert_history_deepcopy():
    from core.risk_alert import RiskAlertSystem
    mgr = RiskAlertSystem.__new__(RiskAlertSystem)
    mgr.alert_history = [{'timestamp': datetime.now(),
                          'alert': {'level': 'high'}}]
    h = mgr.get_alert_history()
    h[0]['alert']['level'] = 'low'
    assert mgr.alert_history[0]['alert']['level'] == 'high'


def test_alert_all_actions_fail_no_cooldown():
    import asyncio
    from core.services.alert_rule_engine import AlertRule
    rule = AlertRule.__new__(AlertRule)
    rule.name = 'r'; rule.rule_id = 'r1'; rule.level = 'high'
    rule.category = 'x'; rule.description = ''; rule.tags = []
    rule.conditions = []
    rule.enabled = True; rule.last_execution = None
    rule.cooldown_minutes = 5; rule.execution_count = 0
    rule.max_executions_per_hour = 10
    rule.last_reset_hour = datetime.now().hour
    rule.unknown_evaluations = 0
    async def _fail(ctx):
        raise RuntimeError('down')
    rule.actions = [SimpleNamespace(execute=_fail)]
    rule.mark_executed = lambda: (_ for _ in ()).throw(
        AssertionError('must not mark'))
    assert asyncio.run(rule.evaluate_and_execute({})) is False
    assert rule.last_action_error


def test_hybrid_owner_mismatch_wait_path_none():
    import asyncio, time
    from core.services.hybrid_recommendation_engine import (
        HybridRecommendationEngine)
    eng = HybridRecommendationEngine.__new__(HybridRecommendationEngine)
    eng._results = {'q1': {'owner_id': 'alice', 'expires': time.time() + 60,
                           'result': {'recommendations': [1]}}}
    eng.pending_requests = {'q1': {'owner_id': 'alice'}}
    async def _wait(rid, timeout):
        return SimpleNamespace(user_id='u', hybrid_recommendations=[1],
                               processing_time=1.0, timestamp='t')
    eng._wait_for_recommendation_completion = _wait
    assert asyncio.run(eng.get_recommendation_by_request_id(
        'q1', owner_id='bob')) is None
    # 无stored降级不洗白
    eng._results = {}
    r = asyncio.run(eng.get_recommendation_by_request_id(
        'q1', owner_id='alice'))
    assert r['status'] == 'unknown' and r['degraded'] is True


def test_eastmoney_safe_float_dash_nan():
    from plugins.data_sources.stock.eastmoney_plugin import (
        EastMoneyStockPlugin)
    import math as _m
    assert _m.isnan(EastMoneyStockPlugin._safe_float('-'))
    assert _m.isnan(EastMoneyStockPlugin._safe_float(None))
    assert EastMoneyStockPlugin._safe_float('250', 100) == 2.5
    assert EastMoneyStockPlugin._safe_float(0) == 0.0


def test_distributed_cancel_string_false():
    import asyncio
    from core.services.distributed_http_bridge import DistributedHTTPBridge
    bridge = DistributedHTTPBridge.__new__(DistributedHTTPBridge)
    bridge.available_nodes = {'n1': {'node_id': 'n1', 'host': '10.0.0.1',
                                    'port': 9}}
    bridge._headers = lambda node: {}
    class _Resp:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return {'success': 'false'}
    bridge.http_client = SimpleNamespace(
        post=lambda *a, **k: _coro(_Resp()))
    async def _coro(v):
        return v
    bridge.http_client = SimpleNamespace(post=lambda *a, **k: _coro(_Resp()))
    import core.services.distributed_http_bridge as mod
    orig = mod._assert_node_url_safe
    mod._assert_node_url_safe = lambda url: None
    try:
        r = asyncio.run(bridge.cancel_task('t1'))
    finally:
        mod._assert_node_url_safe = orig
    assert r['cancelled'] is False


def test_ai_feature_volume_missing_degraded():
    from core.services.ai_prediction_service import AIPredictionService
    svc = AIPredictionService.__new__(AIPredictionService)
    df = pd.DataFrame({'close': [10.0 + i * 0.01 for i in range(25)]})
    feats = svc._pattern_feature_dict(df)
    assert 'volume_missing' in feats['_degraded_features']
