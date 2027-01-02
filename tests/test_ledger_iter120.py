"""迭代120行为回归:查单未对平不迁终态/miniQMT回调累计单源/注入券商号核对/认领防串单/落账重试。"""
import threading
from types import SimpleNamespace


def _order(**kw):
    from core.trading.order_models import OrderStatus
    base = dict(order_id='o1', account_id='a1', stock_code='600519',
                order_quantity=100, filled_quantity=0, filled_price=0.0,
                order_status=OrderStatus.SUBMITTED, metadata={})
    base.update(kw)
    o = SimpleNamespace(**base)
    o.can_transition_to = lambda s: True
    o.is_completed = False
    return o


def test_query_unbooked_delta_blocks_terminal_and_unfreeze():
    from core.trading.order_executor import OrderExecutor
    from core.trading.trading_types import ExecutionResult, ExecutionStatus
    from core.trading.order_models import OrderStatus
    e = OrderExecutor.__new__(OrderExecutor)
    order = _order()
    e.repository = SimpleNamespace(get_order=lambda oid, **k: order)
    e.trading_interface = SimpleNamespace(
        bound_account_id='a1',
        query_order_status=lambda oid, exchange_order_id=None: ExecutionResult(
            order_id=oid, status=ExecutionStatus.SUCCESS,
            details={'operation': 'query',  # iter214:裸SUCCESS降UNKNOWN
                     'order_status': 'cancelled', 'filled_quantity': 60,
                     'avg_price': None, 'source': 'broker'}))
    e._resolve_account_for_order = lambda o: SimpleNamespace(account_id='a1')
    e._get_trading_interface_for_account = lambda a: e.trading_interface
    e._trading_mode = 'paper'
    e._persist_order = lambda o: True
    unfrozen = []
    e._unfreeze_order_funds = lambda o: unfrozen.append(o.order_id) or True
    r = e.query_order_status('o1')
    assert order.order_status == OrderStatus.SUBMITTED  # 未迁终态
    assert unfrozen == []  # 未解冻
    assert r.details['degraded'] and r.details['reconciliation_required']
    assert order.metadata['reconciliation_required'] is True


def test_cumulative_fill_single_source_dedup_key():
    from core.trading.order_executor import OrderExecutor
    e = OrderExecutor.__new__(OrderExecutor)
    order = _order(filled_quantity=60, filled_price=10.0)
    e.repository = SimpleNamespace(get_order=lambda oid, **k: order)
    e._persist_order = lambda o: True
    calls = []
    e.handle_order_fill = lambda oid, p, q, fill_id=None: calls.append(
        (oid, p, q, fill_id)) or True
    assert e._on_broker_cumulative_fill('o1', 60, 10.0, 'ex1') is True
    assert calls == []  # 无增量不记
    assert e._on_broker_cumulative_fill('o1', 100, 11.0, 'ex1') is True
    assert calls and calls[0][2] == 40
    assert calls[0][3] == 'query:ex1:100'  # 与轮询查单同去重键
    assert e._on_broker_cumulative_fill('o1', 50, 11.0, 'ex1') is False  # 倒退


def test_miniqmt_callback_cumulative_then_status_and_disconnect():
    from core.trading.interfaces.miniqmt_trading_interface import (
        MiniQMTTradingInterface, MiniQMTConfig)
    i = MiniQMTTradingInterface.__new__(MiniQMTTradingInterface)
    i.config = MiniQMTConfig(account_id='acc1')
    i._orders = {}; i._connected = True; i._logged_in = True
    i.last_error = None; i._orders_snapshot = (0, [])
    seen = []
    i.cumulative_callback = lambda oid, cum, avg, ex: seen.append(
        ('cum', oid, cum, avg, ex)) or True
    i.status_callback = lambda oid, st, ex, fq: seen.append(
        ('st', oid, st, ex, fq)) or True
    i._on_stock_order(SimpleNamespace(
        account_id='acc1', order_id=123, order_remark='o1',
        order_status=56, traded_volume=100, traded_price=10.5))
    assert seen[0] == ('cum', 'o1', 100, 10.5, '123')
    assert seen[1] == ('st', 'o1', 'filled', '123', 100)
    # 账户不一致拒绝记账
    seen.clear()
    i._on_stock_order(SimpleNamespace(
        account_id='other', order_id=124, order_remark='o2',
        order_status=56, traded_volume=100, traded_price=10.5))
    assert seen == [] and i.last_error
    i._on_disconnected()
    assert i._connected is False and i._logged_in is False


def test_xtp_claim_ticker_mismatch_no_guess_and_fill_retry():
    from core.trading.interfaces.xtp_pro_trading_interface import (
        XTPProTradingInterface)
    from core.trading.order_models import OrderStatus
    i = XTPProTradingInterface.__new__(XTPProTradingInterface)
    i._order_lock = threading.RLock(); i._exchange_order_map = {}
    i._pending_callbacks = []
    i._orders = {'o1': SimpleNamespace(
        order_status=OrderStatus.SUBMITTED, metadata={},
        stock_code='600519', order_quantity=100)}
    i._on_order_event(SimpleNamespace(
        order_xtp_id=99, order_status=999, filled_quantity=0,
        avg_price=0, ticker='000001', quantity=100))
    assert '99' not in i._exchange_order_map  # 标的不一致不猜
    # 成交落账失败保留重试,成功后清空
    i._pending_fill_bookings = [('o1', 10.0, 60, 't1', '99')]
    i.fill_callback = lambda *a: False
    assert i.retry_pending_fill_bookings() == 0
    assert len(i._pending_fill_bookings) == 1
    i.fill_callback = lambda *a: True
    assert i.retry_pending_fill_bookings() == 1
    assert i._pending_fill_bookings == []


def test_ctp_terminal_status_callback_false_retains_local():
    from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
    from core.trading.order_models import OrderStatus
    i = CTPTradingInterface.__new__(CTPTradingInterface)
    i._order_lock = threading.RLock()
    order = _order(order_status=OrderStatus.SUBMITTED)
    i._orders = {'o1': order}; i._exchange_order_map = {'x1': 'o1'}
    i.event_bus = None; i.last_error = None
    i.status_callback = lambda *a: False
    i._on_order_data(SimpleNamespace(
        order_id='x1', status='ALLTRADED', traded_volume=100, volume=100))
    assert 'o1' in i._orders and i._exchange_order_map.get('x1') == 'o1'
    assert order.metadata['reconciliation_required'] is True


def test_inject_broker_account_mismatch_refused_and_fingerprint_set():
    from core.trading.order_executor import OrderExecutor
    from core.trading.account_manager import AccountManager
    e = OrderExecutor.__new__(OrderExecutor)
    e._disposed = False; e._account_interface_cache = {}
    e.trading_interface = None
    account = SimpleNamespace(
        account_id='a1', miniqmt_account_id='broker1',
        xtp_account_id='', ctp_investor_id='', ctp_broker_id='',
        trading_interface_type=SimpleNamespace(value='miniqmt'))
    mgr = SimpleNamespace(get_account=lambda aid: account)
    e.service_container = SimpleNamespace(
        try_resolve=lambda cls: mgr if cls is AccountManager else None)
    e._wire_interface_callbacks = lambda iface: iface
    bad = SimpleNamespace(is_real_broker=True,
                          config=SimpleNamespace(account_id='broker2'))
    assert e.set_trading_interface(bad, account_id='a1') is False
    assert 'a1' not in e._account_interface_cache
    good = SimpleNamespace(is_real_broker=True,
                           config=SimpleNamespace(account_id='broker1'))
    assert e.set_trading_interface(good, account_id='a1') is True
    assert good.bound_account_id == 'a1'
    assert good._account_fingerprint  # 注入打指纹,首单不被clear断开


def test_network_service_fields_and_history_cap():
    from core.services.network_service import NetworkService
    svc = NetworkService.__new__(NetworkService)
    import threading
    from datetime import timedelta
    svc._response_cache = {}; svc._cache_lock = threading.RLock()
    svc._request_history = {str(i): object() for i in range(1005)}
    svc._request_lock = threading.RLock(); svc._active_requests = {}
    svc._cache_ttl = timedelta(minutes=5)
    assert svc.clear_cache() == 0
    svc._perform_cleanup()  # 不抛AttributeError
    assert len(svc._request_history) <= 1005



def test_websocket_template_no_fake_success():
    from plugins.data_sources.templates.websocket_plugin_template import (
        WebSocketPluginTemplate)
    class _Stub(WebSocketPluginTemplate):
        def _route_message(self, data): pass
        def _build_subscribe_message(self, c, s): return None
        def _build_unsubscribe_message(self, c, s): return None
        def _on_ws_open(self, ws): pass
        def _get_default_config(self): return {}
        def _check_dependencies(self): return True
        def _establish_connection(self): return False
        def _perform_health_check(self): return False
        def _cleanup(self): pass
        def get_supported_asset_types(self): return []
        def get_supported_data_types(self): return []
        def get_kdata(self, *a, **k): return None
    obj = _Stub.__new__(_Stub)
    import logging
    obj.logger = logging.getLogger('t'); obj.subscriptions = {}; obj.callbacks = {}
    obj.connections = {}
    obj._build_subscribe_message = lambda c, s: None
    assert obj.subscribe('kline', 'BTC') is False
    assert obj.subscriptions == {}
    obj._build_subscribe_message = lambda c, s: 'msg'
    assert obj.subscribe('kline', 'BTC') is False  # 无连接不假成功
    assert obj.subscriptions == {}


def test_plugin_empty_error_marks():
    from core.services.legacy_datasource_adapter import LegacyDataSourceAdapter
    class Bad:
        def get_kdata(self, **kw):
            raise RuntimeError('boom-source')
    ad = LegacyDataSourceAdapter.__new__(LegacyDataSourceAdapter)
    ad.legacy_source = Bad(); ad.source_id = 'bad'
    df = ad.get_kdata('600519')
    assert df.empty and df.attrs.get('error') == 'boom-source'
    assert ad.last_error == 'boom-source'
