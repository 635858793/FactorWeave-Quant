"""迭代119行为回归:待对账重放/认领/dispose屏障/对账计数/周期串号/队列上限/覆盖重归一。"""
import threading
from types import SimpleNamespace


def test_ctp_replay_failure_retained_and_overflow_counted():
    from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
    i = CTPTradingInterface.__new__(CTPTradingInterface)
    i._order_lock = threading.RLock(); i._exchange_order_map = {}; i._pending_callbacks = []
    i._queue_pending_callback('order', {'order_id': 'x1'})
    def boom(o): raise RuntimeError('replay fail')
    i._on_order_data = boom
    assert i.register_exchange_order_id('x1', 'o1') == 0
    assert len(i._pending_callbacks) == 1  # 失败保留不丢
    i._pending_callbacks = [('order', {'order_id': 'a'})] * 10000
    i._queue_pending_callback('order', {'order_id': 'b'})
    assert i._pending_callback_dropped == 1 and len(i._pending_callbacks) == 10000


def test_xtp_claim_single_awaiting_only():
    from core.trading.interfaces.xtp_pro_trading_interface import XTPProTradingInterface
    from core.trading.order_models import OrderStatus
    i = XTPProTradingInterface.__new__(XTPProTradingInterface)
    i._order_lock = threading.RLock(); i._exchange_order_map = {}
    i._orders = {'o1': SimpleNamespace(order_status=OrderStatus.SUBMITTED, metadata={},
                                       stock_code='600519', order_quantity=100)}
    i._pending_callbacks = []
    # 无ticker/quantity不猜认领(迭代122防串单)
    i._on_order_event(SimpleNamespace(order_xtp_id=98, order_status=999,
                                      filled_quantity=0, avg_price=0))
    assert '98' not in i._exchange_order_map
    i._on_order_event(SimpleNamespace(order_xtp_id=99, order_status=999,
                                      filled_quantity=0, avg_price=0,
                                      ticker='600519', quantity=100))
    assert i._exchange_order_map.get('99') == 'o1'
    # 两笔待认领歧义不猜
    i._exchange_order_map = {}
    i._orders = {'o1': SimpleNamespace(order_status=OrderStatus.SUBMITTED, metadata={}),
                 'o2': SimpleNamespace(order_status=OrderStatus.SUBMITTED, metadata={})}
    i._pending_callbacks = []
    i._on_order_event(SimpleNamespace(order_xtp_id=100, order_status=999,
                                      filled_quantity=0, avg_price=0))
    assert '100' not in i._exchange_order_map and len(i._pending_callbacks) == 1


def test_miniqmt_remark_claim():
    from core.trading.interfaces.miniqmt_trading_interface import MiniQMTTradingInterface
    i = MiniQMTTradingInterface.__new__(MiniQMTTradingInterface)
    i._orders = {}; i.last_error = None
    i._stock_account = lambda: 'acc'
    i._trader = SimpleNamespace(query_stock_orders=lambda account=None: [
        SimpleNamespace(order_id=123, order_remark='o1'),
        SimpleNamespace(order_id=124, order_remark='other')])
    assert i._claim_by_remark('o1') == 123
    assert i._orders['o1']['exchange_order_id'] == 123
    assert i._claim_by_remark('missing') is None


def test_executor_dispose_gate_and_flush_block():
    from core.trading.order_executor import OrderExecutor
    from core.trading.trading_types import ExecutionStatus
    e = OrderExecutor.__new__(OrderExecutor)
    e._disposed = False; e._disposing = True
    r = e.submit_order(SimpleNamespace(order_id='o1'))
    assert r.status == ExecutionStatus.FAILED and r.error_code == 'DISPOSED'
    # dispose先关闸+flush未清拒绝完成
    e2 = OrderExecutor.__new__(OrderExecutor)
    e2._disposed = False; e2._trading_interfaces = {}; e2.trading_interface = None
    e2._account_interface_cache = {}; e2._interface_health = {}; e2._interface_failover_map = {}
    e2.repository = object()
    e2._persist_pending_orders = {'o1': object()}; e2._pending_settlements = {}
    e2.retry_persist_pending = lambda: {}
    assert e2.dispose() is False and e2._disposing is True and e2.repository is not None


def test_reconcile_degraded_not_counted_resolved():
    from core.trading.order_service import OrderService
    from core.trading.trading_types import ExecutionStatus
    svc = OrderService.__new__(OrderService)
    svc._disposed = False
    svc._get_active_orders_checked = lambda account_id=None: ([SimpleNamespace(order_id='o1', metadata={})], None)
    svc.repository = SimpleNamespace(iter_orders=lambda q, max_total=0: [])
    svc.query_order_status = lambda oid: SimpleNamespace(
        status=ExecutionStatus.SUCCESS, details={'stale': True, 'reconciliation_required': True})
    assert svc.reconcile_active_orders() == 0
    assert svc.last_reconcile_detail['degraded'] == 1
    assert svc.last_reconcile_error


def test_plugin_unknown_interval_and_empty_error():
    from plugins.data_sources.crypto.binance_plugin import BinancePlugin, _empty_error_df
    df = _empty_error_df(SimpleNamespace(last_error='boom'))
    assert df.empty and df.attrs['error'] == 'boom' and df.attrs['degraded']
    p = BinancePlugin.__new__(BinancePlugin)
    p.config = {'interval_mapping': {'daily': '1d'}, 'api_endpoints': {'klines': 'x'}}
    p.last_error = None; import logging; p.logger = logging.getLogger('t')
    out = p.get_kdata('BTCUSDT', interval='weekly')
    assert out.empty and 'unsupported_interval' in str(out.attrs.get('error', '')) or out.attrs.get('degraded')


def test_distributed_queue_cap():
    from core.services.distributed_service import DistributedTaskScheduler, DistributedTask
    s = DistributedTaskScheduler.__new__(DistributedTaskScheduler)
    s._lock = threading.RLock(); s.task_queue = [SimpleNamespace(task_id=f't{i}') for i in range(10000)]
    s.running_tasks = {}; s.completed_tasks = []
    try:
        s.submit_task(DistributedTask(task_id='new', task_type='x', task_data={}))
        assert False, 'should reject'
    except RuntimeError as e:
        assert 'queue_full' in str(e)


def test_value_strategy_renormalize_missing_optional():
    from core.services.ai_selection_integration_service import AISelectionIntegrationService
    svc = AISelectionIntegrationService.__new__(AISelectionIntegrationService)
    svc._require_fundamental_coverage = lambda data, fields, name: data
    data = {
        'A': {'fundamental_data': {'pe_ratio': 5, 'pb_ratio': 0.5}},  # 满分但缺可选
        'B': {'fundamental_data': {'pe_ratio': 5, 'pb_ratio': 0.5, 'dividend_yield': 0.0,
                                   'industry_pb': 1.0, 'fcf_yield': 0.0}},
    }
    crit = SimpleNamespace(fundamental_indicators=None, max_stocks=10)
    selected, scores = svc._value_strategy(data, crit)
    assert abs(scores['A']-100.0) < 1e-9  # 重归一
    assert svc.last_value_coverage['A'] < 1.0 and svc.last_value_coverage['B'] == 1.0
