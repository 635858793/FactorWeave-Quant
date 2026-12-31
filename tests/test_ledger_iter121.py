"""迭代121行为回归:XTP官方语义/CTP合约与持仓/接口价量/状态回调对平/strict_bool/假零。"""
import math
import threading
from types import SimpleNamespace


def _order(**kw):
    from core.trading.order_models import Order, OrderType, OrderCategory, OrderStatus
    from core.plugin_types import AssetType
    from datetime import datetime
    base = dict(order_id='o1', strategy_id='s1', asset_type=AssetType.STOCK_A,
                stock_code='600519', order_type=OrderType.BUY,
                order_category=OrderCategory.LIMIT, order_price=9.01,
                order_quantity=100, order_status=OrderStatus.PENDING,
                create_time=datetime.now(), update_time=datetime.now(),
                account_id='a1')
    base.update(kw)
    return Order(**base)


def _xtp(fake_api):
    import core.trading.interfaces.xtp_pro_trading_interface as _mod
    # 真实模式分支需 SDK 标志+字段类;注入假 SDK 验官方语义
    _mod.XTP_AVAILABLE = True
    _mod.xtp_api = SimpleNamespace(
        XTPOrderField=lambda: SimpleNamespace(),
        XTPOrderActionField=lambda: SimpleNamespace(),
        XTP_PRICE_TYPE_MARKET=2, XTP_PRICE_TYPE_LIMIT=1,
        XTP_ORDER_TYPE_MARKET=2, XTP_ORDER_TYPE_LIMIT=1,
        XTP_SIDE_BUY=1, XTP_SIDE_SELL=2,
        XTP_MARKET_TYPE_SH=2, XTP_MARKET_TYPE_SZ=1)
    from core.trading.interfaces.xtp_pro_trading_interface import XTPProTradingInterface
    i = XTPProTradingInterface.__new__(XTPProTradingInterface)
    i.account_id = 'a1'; i.bound_account_id = 'a1'; i.client_id = 1
    i._connected = True; i._logged_in = True; i.is_simulated = False
    i.is_real_broker = True; i._simulation_mode = False
    i._orders = {}; i._order_lock = threading.RLock()
    i._exchange_order_map = {}; i._xtp_api = fake_api
    i.event_bus = None; i._pending_callbacks = []
    return i


def test_xtp_insert_order_official_semantics_and_price():
    from core.trading.trading_types import ExecutionStatus
    captured = {}
    class Fake:
        def InsertOrder(self, req):
            captured['price'] = req.price
            captured['market'] = req.market
            captured['side'] = req.side
            return 777001  # 官方: 非0 order_xtp_id = 发送成功
    i = _xtp(Fake())
    r = i.submit_order(_order())
    assert r.status == ExecutionStatus.SUCCESS
    assert r.exchange_order_id == '777001'
    assert captured['price'] == 9.01  # double 元,不是 90100
    # 官方 market: SZ_A=1 SH_A=2, 600519 应为 2(模拟枚举同序)
    assert captured['market'] == 2
    assert i._exchange_order_map.get('777001') == 'o1'
    # 返回 0 = 发送失败
    class Fake0:
        def InsertOrder(self, req):
            return 0
    i2 = _xtp(Fake0())
    r2 = i2.submit_order(_order(order_id='o2'))
    assert r2.status == ExecutionStatus.FAILED


def test_xtp_cancel_official_semantics():
    from core.trading.trading_types import ExecutionStatus
    class Fake:
        def CancelOrder(self, req):
            return 555  # 非0 order_cancel_xtp_id = 发送成功
    i = _xtp(Fake())
    i._orders['o1'] = _order()
    i._exchange_order_map['777001'] = 'o1'
    r = i.cancel_order('o1')
    assert r.status == ExecutionStatus.PENDING
    assert r.details['order_cancel_xtp_id'] == '555'
    assert r.details['cancel_confirmed'] is False
    class Fake0:
        def CancelOrder(self, req):
            return 0
    i2 = _xtp(Fake0())
    i2._orders['o1'] = _order(); i2._exchange_order_map['777001'] = 'o1'
    assert i2.cancel_order('o1').status == ExecutionStatus.FAILED


def test_xtp_unknown_side_category_and_bad_price_rejected_not_dispatched():
    from core.trading.trading_types import ExecutionStatus
    from core.trading.order_models import OrderType, OrderCategory
    calls = []
    class Fake:
        def InsertOrder(self, req):
            calls.append(req); return 1
    i = _xtp(Fake())
    assert i.submit_order(_order(order_type=OrderType.SHORT)).status == ExecutionStatus.FAILED
    assert i.submit_order(_order(order_id='o2', order_category=OrderCategory.STOP)).status == ExecutionStatus.FAILED
    assert i.submit_order(_order(order_id='o3', order_price=float('nan'))).status == ExecutionStatus.FAILED
    assert i.submit_order(_order(order_id='o4', order_quantity=0)).status == ExecutionStatus.FAILED
    assert calls == []  # 参数非法不发出


def test_xtp_query_async_int_and_init_status_degrade():
    from core.trading.trading_types import ExecutionStatus
    class Fake:
        def QueryOrderByXTPID(self, xid):
            return 0  # 官方异步: int 返回,数据走回调
        def QueryAsset(self):
            return 0
        def QueryPosition(self):
            return 0
    i = _xtp(Fake())
    i._orders['o1'] = _order()
    i._exchange_order_map['777001'] = 'o1'
    r = i.query_order_status('o1')
    assert r.details['source'] == 'local' and r.details['stale'] is True
    assert i.query_fund_info('a1') is None
    assert i.query_positions('a1') is None
    assert i.query_fund_info('other') is None  # 绑定账户串号拒绝


def test_ctp_unknown_contract_rejected_and_nan_position_batch_none():
    from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
    from core.trading.trading_types import ExecutionStatus
    i = CTPTradingInterface.__new__(CTPTradingInterface)
    i._contracts = {}; i._orders = {}; i._order_lock = threading.RLock()
    i._exchange_order_map = {}; i._api = SimpleNamespace()
    i._logged_in = True; i.bound_account_id = 'a1'; i.last_error = None
    assert i._resolve_origin('rb2510') is None  # 不冒充 SHFE
    r = i.submit_order(_order(stock_code='rb2510'))
    assert r.status in (ExecutionStatus.REJECTED, ExecutionStatus.FAILED)
    # NaN 持仓量整批 None,不把真仓同步成空仓
    i.get_position = lambda symbol=None: {
        'rb2510': {'long_pos': float('nan'), 'short_pos': 0,
                   'long_price': 3500.0, 'last_price': 3510.0}}
    assert i.query_positions('a1') is None
    i.get_position = lambda symbol=None: {
        'rb2510': {'long_pos': -1, 'short_pos': 0,
                   'long_price': 3500.0, 'last_price': 3510.0}}
    assert i.query_positions('a1') is None


def test_ctp_trade_no_id_not_deduped_partial_status():
    from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
    from core.trading.order_models import OrderStatus
    i = CTPTradingInterface.__new__(CTPTradingInterface)
    order = _order(order_quantity=100)
    order.metadata = {}
    i._orders = {'o1': order}; i._order_lock = threading.RLock()
    i._exchange_order_map = {'ex1': 'o1'}
    i._processed_trades = {}
    i.event_bus = None; i.fill_callback = None; i.last_error = None
    trade = SimpleNamespace(order_id='ex1', price=10.0, volume=30,
                            trade_id=None, time='09:30:00')
    i._on_trade_data(trade)
    i._on_trade_data(trade)  # 同价同量同秒合法第二笔不得被合成键误杀
    assert order.filled_quantity == 60
    assert order.order_status == OrderStatus.PARTIALLY_FILLED
    assert order.metadata.get('reconciliation_required') is True
    # bool 价格拒绝
    i._on_trade_data(SimpleNamespace(order_id='ex1', price=True, volume=10,
                                     trade_id='t9', time='09:31:00'))
    assert order.filled_quantity == 60


def test_broker_status_callback_unbooked_cumulative_blocks_terminal():
    from core.trading.order_executor import OrderExecutor
    from core.trading.order_models import OrderStatus
    e = OrderExecutor.__new__(OrderExecutor)
    order = _order(order_status=OrderStatus.SUBMITTED)
    order.filled_quantity = 0; order.metadata = {}
    e.repository = SimpleNamespace(get_order=lambda oid, **k: order)
    e._persist_order = lambda o: True
    unfrozen = []
    e._unfreeze_order_funds = lambda o: unfrozen.append(o.order_id) or True
    # 券商报 cancelled 但累计成交 60 本地未记账:不迁终态不解冻
    assert e._on_broker_order_status('o1', 'cancelled', 'ex1', 60) is False
    assert order.order_status == OrderStatus.SUBMITTED
    assert unfrozen == []
    assert order.metadata['reconciliation_required'] is True
    # 对平后可迁
    order.filled_quantity = 60
    assert e._on_broker_order_status('o1', 'cancelled', 'ex1', 60) is True
    assert order.order_status == OrderStatus.CANCELLED
    assert unfrozen == ['o1']


def test_pending_can_jump_to_filled():
    from core.trading.order_models import OrderStatus
    o = _order()
    assert o.can_transition_to(OrderStatus.PARTIALLY_FILLED)
    assert o.can_transition_to(OrderStatus.FILLED)


def test_miniqmt_code_suffix_and_bad_price():
    from core.trading.interfaces.miniqmt_trading_interface import MiniQMTTradingInterface
    from core.trading.trading_types import ExecutionStatus
    i = MiniQMTTradingInterface.__new__(MiniQMTTradingInterface)
    i.bound_account_id = 'a1'; i._orders = {}; i._logged_in = True
    i._stats = {'failed_orders': 0, 'total_orders': 0, 'successful_orders': 0}
    i.logger = SimpleNamespace(info=lambda *a, **k: None,
                               error=lambda *a, **k: None,
                               warning=lambda *a, **k: None)
    captured = {}
    i._trader = SimpleNamespace(order_stock=lambda **kw: captured.update(kw) or 12345)
    i._stock_account = lambda: 'acc'
    i._convert_order_side = lambda t: 23
    i._convert_order_type = lambda c: 11
    i._invalidate_orders_snapshot = lambda: None
    r = i.submit_order(_order())
    assert r.status == ExecutionStatus.SUCCESS
    assert captured['stock_code'] == '600519.SH'
    assert captured['price'] == 9.01
    r2 = i.submit_order(_order(order_id='o2', order_price=0))
    assert r2.status == ExecutionStatus.FAILED
    r3 = i.submit_order(_order(order_id='o3', stock_code='999999'))
    assert r3.status == ExecutionStatus.FAILED


def test_strict_bool_configs():
    from core.importdata.import_config_manager import ImportTaskConfig, DataFrequency, ImportMode
    c = ImportTaskConfig(task_id='t', name='n', data_source='x', asset_type='stock',
                         data_type='K线数据', symbols=[], frequency=DataFrequency.DAILY,
                         mode=ImportMode.MANUAL, enabled='false',
                         enable_fundamental_download='false', distributed='false',
                         force_full_update='false', ai_optimization='false',
                         validate_data='false')
    assert c.enabled is False and c.enable_fundamental_download is False
    assert c.distributed is False and c.force_full_update is False
    assert c.ai_optimization is False and c.validate_data is False
    from core.services.auto_training_pipeline import AutoTrainingConfig
    a = AutoTrainingConfig(auto_deploy='false',
                           allow_unsafe_pickle_deploy='false',
                           allow_cross_sectional_deploy='false',
                           schedule_enabled='false')
    assert a.auto_deploy is False and a.allow_unsafe_pickle_deploy is False
    assert a.allow_cross_sectional_deploy is False and a.schedule_enabled is False
    from core.ai.data_anomaly_detector import AnomalyDetectionConfig
    assert AnomalyDetectionConfig(auto_repair_enabled='false').auto_repair_enabled is False
    from plugins.plugin_market import PluginInfo
    p = PluginInfo.from_dict({'metadata': {'name': 'x'},
                              'verified': 'false', 'featured': 'false'})
    assert p.verified is False and p.featured is False
    from core.services.task_scheduler import ScheduledTask, TaskType
    t = ScheduledTask(task_id='t1', name='n', task_type=TaskType.CUSTOM
                      if hasattr(TaskType, 'CUSTOM') else list(TaskType)[0],
                      task_function='f', task_data={}, cancel_requested='false')
    assert t.cancel_requested is False


def test_bias_risk_unknown_not_diluted():
    from core.services.ai_selection_risk_control_service import AISelectionRiskControlService
    s = AISelectionRiskControlService.__new__(AISelectionRiskControlService)
    s._get_sector_data = lambda stocks: []
    s._get_market_cap_data = lambda stocks: [{'market_cap': 5e10}]
    # 行业未知=1.0 不得被市值低偏见均值稀释
    assert s._assess_bias_risk(['600519'], None) == 1.0
    # 偏好:仅 style 且子检查失败=1.0,renormalize 后仍 1.0
    s._check_style_based_selection = lambda stocks, style: 1.0
    profile = SimpleNamespace(investment_style='value', risk_tolerance=None,
                              preferred_sectors=None)
    assert s._assess_preference_bias(['600519'], profile) == 1.0


def test_execution_result_details_isolated_and_id_entropy():
    from core.trading.trading_types import ExecutionResult, ExecutionStatus
    d = {'operation': 'query', 'nested': {'x': 1}}
    r = ExecutionResult(order_id='o1', status=ExecutionStatus.SUCCESS, details=d)
    r.details['nested']['x'] = 99
    assert d['nested']['x'] == 1  # 不改写调用方 dict
    from core.trading.order_repository import OrderRepository
    repo = OrderRepository.__new__(OrderRepository)
    oid = repo.generate_order_id()
    assert len(oid) >= 3 + 14 + 16


def test_stats_except_error_marker_and_router_none_rate():
    from core.services.intelligent_data_router import IntelligentDataRouter
    r = IntelligentDataRouter.__new__(IntelligentDataRouter)
    r.routing_stats = {'total_routes': 0, 'successful_routes': 0,
                       'failed_routes': 0, 'avg_routing_time': 0.0}
    stats = r.get_routing_stats()
    assert stats['success_rate'] is None and stats['failure_rate'] is None
    from core.services.cache_service import CacheService
    c = CacheService.__new__(CacheService)
    # 触发异常路径:无内部结构
    out = c.get_unified_stats()
    assert isinstance(out, dict) and out.get('error') and out.get('degraded')


def test_level2_unsubscribed_not_injected():
    from plugins.data_sources.stock.level2_realtime_plugin import Level2RealtimePlugin
    p = Level2RealtimePlugin.__new__(Level2RealtimePlugin)
    p._quote_cache = {}; p._tick_cache = {}; p._callbacks = {}
    p._subscriptions = {'sina': ['600519']}
    p.config = SimpleNamespace(data_buffer_size=100)
    p._handle_sina_message({'symbol': '999999', 'price': 10.0, 'volume': 1})
    assert '999999' not in p._quote_cache
    assert p.get_supported_symbols() == ['600519']
    p._handle_sina_message({'symbol': '600519', 'price': 10.0, 'volume': 1})
    assert '600519' in p._quote_cache


def test_disk_cache_set_rejects_unreadable_custom_class(tmp_path):
    from core.services.cache_service import DiskCache, CacheConfig
    dc = DiskCache(CacheConfig(), cache_dir=str(tmp_path))
    class Custom:
        pass
    assert dc.set('k1', Custom()) is False  # 写成功读不回不得报成功
    assert dc.get('k1') is None
    assert dc.set('k2', {'a': 1}) is True
    assert dc.get('k2') == {'a': 1}
