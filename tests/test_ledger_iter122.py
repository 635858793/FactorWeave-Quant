"""迭代122行为回归:冻结重试重冻/账户状态闸/XTP表面与回调/CTP身份空快照/缓存毒化/容量/假零。"""
import threading
from types import SimpleNamespace


def _order(**kw):
    from core.trading.order_models import Order, OrderType, OrderCategory, OrderStatus
    from core.plugin_types import AssetType
    from datetime import datetime
    base = dict(order_id='o1', strategy_id='s1', asset_type=AssetType.STOCK_A,
                stock_code='600519', order_type=OrderType.BUY,
                order_category=OrderCategory.LIMIT, order_price=10.0,
                order_quantity=100, order_status=OrderStatus.PENDING,
                create_time=datetime.now(), update_time=datetime.now(),
                account_id='a1')
    base.update(kw)
    return Order(**base)


def test_released_reserve_refreezes_on_retry():
    from core.trading.order_executor import OrderExecutor
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._trading_mode = 'live'
    calls = []
    mgr = SimpleNamespace(freeze_cash=lambda aid, amt: calls.append(amt) or True)
    ex.service_container = SimpleNamespace(try_resolve=lambda cls: mgr)
    o = _order(metadata={'funds_reserved_verified': True, 'reserved_amount': 1000.0,
                         'reserved_released': 1000.0, 'reserved_settled': 0.0})
    assert ex._reserve_order_funds(o, SimpleNamespace(account_id='a1')) is None
    assert calls, "已释放冻结重试必须重新冻结"
    # 仍冻结未释放不重复冻
    calls.clear()
    assert ex._reserve_order_funds(o, SimpleNamespace(account_id='a1')) is None
    assert not calls


def test_short_requires_margin_ratio_and_reserves_margin():
    from core.trading.order_models import OrderType
    from core.trading.order_executor import OrderExecutor
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._trading_mode = 'live'
    calls = []
    mgr = SimpleNamespace(freeze_cash=lambda aid, amt: calls.append(amt) or True)
    ex.service_container = SimpleNamespace(try_resolve=lambda cls: mgr)
    o = _order(order_type=OrderType.SHORT)
    assert ex._reserve_order_funds(o, SimpleNamespace(account_id='a1'))
    o2 = _order(order_type=OrderType.SHORT, margin_ratio=0.5)
    assert ex._reserve_order_funds(o2, SimpleNamespace(account_id='a1')) is None
    assert 500 < calls[-1] < 510


def test_xtp_unverified_surface_never_real():
    import core.trading.interfaces.xtp_pro_trading_interface as mod
    mod.XTP_AVAILABLE = True
    mod.xtp_api = SimpleNamespace()  # 无官方TraderApi表面
    mod._xtp_import_attempted = True
    from core.trading.interfaces.xtp_pro_trading_interface import XTPProTradingInterface
    i = XTPProTradingInterface(account_id='a1', password='x', trade_server='h:1')
    i._connected = True
    i._xtp_api = SimpleNamespace(Login=lambda *a: 12345)
    assert i.login() is False
    assert i.is_real_broker is False and i.is_simulated is True


def test_xtp_official_status_and_qty_traded():
    import core.trading.interfaces.xtp_pro_trading_interface as mod
    mod.XTP_AVAILABLE = False
    from core.trading.interfaces.xtp_pro_trading_interface import XTPProTradingInterface
    from core.trading.order_models import OrderStatus
    i = XTPProTradingInterface.__new__(XTPProTradingInterface)
    i._orders = {}; i._order_lock = threading.RLock(); i._exchange_order_map = {}
    i.event_bus = None; i._pending_callbacks = []
    o = _order(order_status=OrderStatus.SUBMITTED)
    i._orders['o1'] = o; i._exchange_order_map['99'] = 'o1'
    i._on_order_event(SimpleNamespace(order_xtp_id=99, order_status=3,
                                      qty_traded=40, trade_amount=400.0))
    assert o.order_status == OrderStatus.CANCELLED  # 部成不再排队=终态
    assert o.filled_quantity == 40 and abs(o.filled_price - 10.0) < 1e-9


def test_xtp_trade_dedup_report_index_market():
    import core.trading.interfaces.xtp_pro_trading_interface as mod
    mod.XTP_AVAILABLE = False
    from core.trading.interfaces.xtp_pro_trading_interface import XTPProTradingInterface
    from core.trading.order_models import OrderStatus
    i = XTPProTradingInterface.__new__(XTPProTradingInterface)
    i._orders = {}; i._order_lock = threading.RLock(); i._exchange_order_map = {}
    i.event_bus = None; i._pending_callbacks = []
    o = _order(order_status=OrderStatus.SUBMITTED)
    i._orders['o1'] = o; i._exchange_order_map['99'] = 'o1'
    for ri in (1, 1, 2):
        i._on_trade_event(SimpleNamespace(order_xtp_id=99, price=10.0, quantity=10,
                                          report_index=ri, market=2, exec_id=''))
    assert o.filled_quantity == 20  # 空exec_id不误杀,report_index去重


def test_ctp_identity_and_empty_snapshot():
    from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
    from core.trading.interfaces.ctp_config import CTPConfig
    i = CTPTradingInterface.__new__(CTPTradingInterface)
    i.config = CTPConfig(use_simulation=True)
    # 类级不再预置真实身份
    assert CTPTradingInterface.is_real_broker is False
    i._api = SimpleNamespace(center=SimpleNamespace(positions={}, account=SimpleNamespace(balance=0, available=0)))
    i._logged_in = True; i._position_snapshot_ready = True; i._account_snapshot_ready = True
    i._position_snapshot_fp = None; i._account_snapshot_fp = None
    i._position_snapshot_at = None; i._account_snapshot_at = None
    i._snapshot_stale_seconds = 600; i._last_activity_at = None
    assert i.get_position() is None  # 空不冒充空仓防假清仓
    assert i.get_account() is None


def test_cacheable_attrs_and_uni_empty():
    from core.cache_freshness import attrs_cacheable
    assert attrs_cacheable({}) and attrs_cacheable(None)
    for bad in ({'error': 'x'}, {'stale': True}, {'complete': False},
                {'degraded': True}, {'status': 'error'}):
        assert not attrs_cacheable(bad)


def test_market_monitor_no_data_none():
    from datetime import datetime
    from gui.widgets.intelligent_model_selection.market_monitor import MarketStateMonitor
    m = MarketStateMonitor.__new__(MarketStateMonitor)
    st = m._get_no_data_market_state(datetime.now())
    assert st['volatility'] is None and st['liquidity'] is None
    assert st['trend_strength'] is None


def test_account_model_miniqmt_fields_roundtrip():
    from core.trading.account_models import Account, AccountStatus
    from datetime import datetime
    a = Account(account_id='a1', account_name='n', account_type='stock',
                status=AccountStatus.ACTIVE, balance=1, available_balance=1,
                frozen_balance=0, market_value=0, total_assets=1, profit_loss=0,
                profit_loss_ratio=0, create_time=datetime.now(), update_time=datetime.now(),
                miniqmt_userdata_path='/tmp/userdata_mini', miniqmt_session_id=7)
    b = Account.from_dict(a.to_dict())
    assert b.miniqmt_userdata_path == '/tmp/userdata_mini' and b.miniqmt_session_id == 7
