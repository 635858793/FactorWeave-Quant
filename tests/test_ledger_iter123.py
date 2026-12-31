"""迭代123行为回归:券商身份旁路/冻结乘数/插件假就绪/及时性未来戳/假活跃。"""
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


def test_ctp_use_simulation_ambiguous_defaults_simulated():
    from core.trading.interfaces.ctp_config import CTPConfig, CTPConfigManager
    assert CTPConfig(use_simulation=None).use_simulation is True
    assert CTPConfig(use_simulation='yes').use_simulation is True
    assert CTPConfig(use_simulation='false').use_simulation is False
    assert CTPConfig(use_simulation=False).use_simulation is False
    mgr = CTPConfigManager()
    assert mgr.load_from_dict({'use_simulation': None}).use_simulation is True
    assert mgr.load_from_dict({'use_simulation': 'false'}).use_simulation is False


def test_xtp_login_no_external_bypass_and_query_bound():
    import core.trading.interfaces.xtp_pro_trading_interface as mod
    from core.trading.interfaces.xtp_pro_trading_interface import XTPProTradingInterface
    mod.XTP_AVAILABLE = True; mod._xtp_import_attempted = True
    mod.xtp_api = SimpleNamespace(CreateTraderApi=lambda: None,
                                  RegisterSpi=lambda *a: None,
                                  SubscribePublicTopic=lambda *a: None)
    i = XTPProTradingInterface.__new__(XTPProTradingInterface)
    i.account_id = 'a1'; i.password = 'x'; i.client_id = 1
    i._connected = True; i._logged_in = False
    i.is_simulated = True; i.is_real_broker = False
    i._simulation_mode = True; i._is_mock_interface = True
    i._sdk_surface_verified = 'false'  # 外部真值不得旁路
    i._xtp_api = SimpleNamespace(Login=lambda *a: 12345)
    assert i.login() is False
    assert i.is_real_broker is False
    # 未绑定查询拒绝串号
    i.bound_account_id = None; i._logged_in = True
    assert i.query_fund_info('a1') is None
    assert i.query_positions('a1') is None
    # 终态单不可重提
    from core.trading.order_models import OrderStatus
    from core.trading.trading_types import ExecutionStatus
    i._orders = {}; i._order_lock = threading.RLock(); i._exchange_order_map = {}
    i.bound_account_id = 'a1'; i._connected = True
    r = i.submit_order(_order(order_status=OrderStatus.FILLED))
    assert r.status == ExecutionStatus.FAILED


def test_reserve_and_settle_use_contract_multiplier():
    from core.trading.order_executor import OrderExecutor
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._trading_mode = 'live'
    ex._get_commission_rate = lambda: 0.0
    frozen = {}
    class Mgr:
        def freeze_cash(self, acct, amount):
            frozen['amount'] = amount; return True
    ex.service_container = SimpleNamespace(try_resolve=lambda cls: Mgr())
    order = _order(contract_multiplier=10, margin_ratio=0.1)
    order.metadata = {'reserved_settled': 999.0, 'sell_settled_qty': 50}
    acct = SimpleNamespace(account_id='a1')
    assert ex._reserve_order_funds(order, acct) is None
    assert frozen['amount'] > 10.0 * 100 * 10  # 价*量*乘数+费用,不是按1冻1000
    assert order.metadata['reserved_settled'] == 0.0
    assert order.metadata['sell_settled_qty'] == 0
    # 无账户结算不报成功
    ex._mark_funds_pending = lambda o, r: None
    o2 = _order(account_id='default')
    assert ex._settle_fill_funds(o2, 10.0, 100, 0.0, 0) is False


def test_ctp_position_multiplier_and_profit_assessed():
    from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
    i = CTPTradingInterface.__new__(CTPTradingInterface)
    i.bound_account_id = 'a1'; i.last_error = None
    i._contracts = {'rb2510.SHFE': SimpleNamespace(size=10)}
    i._position_snapshot_at = None
    i.get_position = lambda symbol=None: {
        'rb2510': {'long_pos': 2, 'short_pos': 0, 'long_price': 3500.0,
                   'last_price': 3510.0, 'long_frozen': 0}}
    pos = i.query_positions('a1')
    assert pos and pos[0].market_value == 2 * 10 * 3510.0
    assert pos[0].cost_value == 2 * 10 * 3500.0
    assert pos[0].metadata['profit_assessed'] is False
    # 乘数未知整批 None 不按1算
    i._contracts = {}
    assert i.query_positions('a1') is None


def test_plugin_is_ready_calls_probe_and_cleanup_not_fake_success():
    from plugins.plugin_interface import IDataSourcePlugin
    from core.enums.plugin_state import PluginLifecycle
    # 用最小子类验证基类逻辑
    # 行为:构造未初始化实例手工置状态
    class _Stub(IDataSourcePlugin):
        @property
        def metadata(self): return None
        def initialize(self, config=None): return True
        def cleanup(self): pass
        def fetch_data(self, *a, **k): return None
        def get_data_source_name(self): return 'stub'
        def get_supported_data_types(self): return []
    obj = object.__new__(_Stub)
    obj.plugin_state = PluginLifecycle.CONNECTED
    obj._probe_ok_at = None
    obj.is_connected = lambda: False
    assert obj.is_ready() is False
    obj.is_connected = lambda: True
    assert obj.is_ready() is True
    del obj.is_connected
    assert obj.is_ready() is False  # 无探针不冒充


def test_network_active_requests_no_leak_on_cache_hit():
    from core.services.network_service import NetworkService, RequestMethod, NetworkResponse
    svc = NetworkService.__new__(NetworkService)
    svc._request_lock = threading.Lock()
    svc._active_requests = {}
    svc._request_history = {}
    svc._network_metrics = SimpleNamespace(total_requests=0, cached_requests=0,
                                           circuit_breaker_trips=0, rate_limit_hits=0)
    svc._config = {'enable_cache': True, 'enable_circuit_breaker': False,
                   'enable_rate_limiting': False}
    svc._get_from_cache = lambda key: NetworkResponse(request_id='x')
    svc._cache_key = lambda req: 'k'
    r = svc.make_request(RequestMethod.GET, 'http://example.com/a')
    assert r is not None
    assert svc._active_requests == {}  # 缓存命中不泄漏活跃登记


def test_timeliness_future_and_nat_not_full_score():
    import pandas as pd
    from datetime import datetime, timedelta
    from core.services.enhanced_data_manager import DataQualityMonitor
    m = DataQualityMonitor.__new__(DataQualityMonitor)
    future = pd.DataFrame({'datetime': [datetime.now() + timedelta(days=1)]})
    assert m._check_timeliness(future) is None
    nat = pd.DataFrame({'datetime': [pd.NaT]})
    assert m._check_timeliness(nat) is None
    from core.services.unified_data_quality_monitor import UnifiedDataQualityMonitor
    u = UnifiedDataQualityMonitor.__new__(UnifiedDataQualityMonitor)
    res = u._check_timeliness(future.rename(columns={'datetime': 'date'}), {}, 'stock')
    assert res.passed is False and res.score == 0.0
    res2 = u._check_timeliness(nat.rename(columns={'datetime': 'date'}), {}, 'stock')
    assert res2.passed is False


def test_continuous_learning_stopped_trigger_rejected_and_restart_rebuilds():
    import queue
    from core.ai.continuous_learning_manager import ContinuousLearningManager, LearningTrigger
    m = ContinuousLearningManager.__new__(ContinuousLearningManager)
    m.learning_tasks = queue.PriorityQueue(maxsize=10)
    m.active_tasks = {}; m._task_seq = 0; m.is_running = False
    m._generate_task_id = lambda mid: 't1'
    assert m.trigger_learning('a', LearningTrigger.MANUAL) == ""
    assert m.learning_tasks.qsize() == 0
    # start 重建已关停 executor
    from concurrent.futures import ThreadPoolExecutor
    m.task_executor = ThreadPoolExecutor(max_workers=1)
    m.task_executor.shutdown(wait=True)
    m.scheduler_thread = None
    m._scheduler_loop = lambda: None
    m.start()
    assert m.is_running is True
    assert not m.task_executor._shutdown
    m.is_running = False
    m.task_executor.shutdown(wait=True)


def test_account_status_unknown_rejected_and_same_status_cumulative_checked():
    from core.trading.account_manager import AccountManager
    mgr = AccountManager.__new__(AccountManager)
    mgr._shutdown = False
    mgr._account_lock = threading.RLock()
    acct = SimpleNamespace(status='', available_balance=1000.0, frozen_balance=0.0,
                           balance=1000.0, update_time=None)
    mgr._accounts = {'a1': acct}
    mgr._account_finite = lambda a: True
    mgr._finite_amount = lambda amt, **kw: True
    assert mgr.freeze_cash('a1', 100.0) is False  # 空状态不放行
    acct.status = 'weird'
    assert mgr.freeze_cash('a1', 100.0) is False
    assert mgr.unfreeze_cash('a1', 100.0) is False
