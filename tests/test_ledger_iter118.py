"""迭代118行为回归:提交claim/UNKNOWN契约/绑定断言/回调队列/缓存毒化等。"""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pandas as pd


def test_pending_to_failed_transition_legal():
    from core.trading.order_models import VALID_TRANSITIONS, OrderStatus
    assert OrderStatus.FAILED in VALID_TRANSITIONS[OrderStatus.PENDING]


def test_service_dispatched_exception_unknown():
    from core.trading.order_service import OrderService
    from core.trading.order_models import OrderStatus
    from core.trading.trading_types import ExecutionStatus
    svc = OrderService.__new__(OrderService)
    svc._disposed = False
    order = SimpleNamespace(order_id='o1', order_status=OrderStatus.PENDING)
    svc.repository = SimpleNamespace(
        get_order=lambda oid, use_cache=True, raise_on_error=False: order)
    svc.validator = SimpleNamespace(
        validate_order=lambda o: SimpleNamespace(passed=True, message='', error_code=None))
    def _boom(o):
        raise RuntimeError('post dispatch')
    svc.executor = SimpleNamespace(submit_order=_boom, cancel_order=_boom)
    svc._get_order_lock = lambda oid: __import__('threading').RLock()
    svc._publish_safe = lambda *a, **k: None
    r = svc.submit_order('o1')
    assert r.status == ExecutionStatus.UNKNOWN
    assert r.details['reconciliation_required'] is True
    r2 = svc.cancel_order('o1')
    assert r2.status == ExecutionStatus.UNKNOWN


def test_claim_only_pending():
    from core.trading.order_repository import OrderRepository
    from core.trading.order_models import AssetType
    repo = OrderRepository.__new__(OrderRepository)
    repo.cache = SimpleNamespace(update=lambda o: None)
    repo._get_database_pool_name = lambda at: 'p'
    calls = []
    class DB:
        def execute_query(self, sql, params, pool_name=None):
            calls.append(sql)
            return SimpleNamespace(rowcount=0)
    repo.service_container = SimpleNamespace(resolve=lambda cls: DB())
    order = SimpleNamespace(order_id='o1', asset_type=AssetType.STOCK_A,
                            to_dict=lambda: {'update_time': 't', 'account_id': 'a',
                                             'metadata': {}, 'tags': []})
    assert repo.claim_order_submitted(order) is False
    assert "order_status='pending'" in calls[0]


def test_real_interface_unbound_rejected():
    from core.trading.interfaces.miniqmt_trading_interface import MiniQMTTradingInterface
    from core.trading.trading_types import ExecutionStatus
    iface = MiniQMTTradingInterface.__new__(MiniQMTTradingInterface)
    iface.bound_account_id = None
    iface._orders = {}
    order = SimpleNamespace(order_id='o1', account_id='a1')
    r = iface.submit_order(order)
    assert r.status == ExecutionStatus.FAILED
    assert r.error_code == 'ACCOUNT_MISMATCH'


def test_xtp_pending_callback_replay_and_fill_callback():
    from core.trading.interfaces.xtp_pro_trading_interface import XTPProTradingInterface
    from core.trading.order_models import OrderStatus
    iface = XTPProTradingInterface.__new__(XTPProTradingInterface)
    import threading
    iface._order_lock = threading.RLock()
    iface._orders = {}
    iface._exchange_order_map = {}
    iface.event_bus = None
    fills = []
    iface.fill_callback = lambda *a: fills.append(a)
    # 未匹配成交入队列不丢弃
    iface._on_trade_event(SimpleNamespace(order_xtp_id='X1', price=100000,
                                          quantity=100, trade_id='t1'))
    assert len(iface._pending_callbacks) == 1 and not fills
    order = SimpleNamespace(order_id='o1', account_id='a1',
                            order_status=OrderStatus.SUBMITTED,
                            filled_quantity=0, filled_price=0.0,
                            order_quantity=100, metadata={},
                            is_completed=False, remaining_quantity=100)
    iface._orders['o1'] = order
    assert iface.register_exchange_order_id('X1', 'o1') == 1
    assert order.filled_quantity == 100
    assert fills and fills[0][0] == 'o1' and fills[0][2] == 100


def test_data_service_cache_key_time_sensitive():
    from core.services.data_service import DataService, DataRequest
    from core.trading.order_models import AssetType
    from core.services.data_service import DataType
    svc = DataService.__new__(DataService)
    base = datetime(2026, 1, 1, 9, 30)
    r1 = DataRequest(request_id='1', asset_type=AssetType.STOCK_A,
                     data_type=list(DataType)[0], symbol='600519',
                     start_date=base, end_date=base + timedelta(hours=1),
                     frequency='1m')
    r2 = DataRequest(request_id='2', asset_type=AssetType.STOCK_A,
                     data_type=list(DataType)[0], symbol='600519',
                     start_date=base + timedelta(hours=2),
                     end_date=base + timedelta(hours=3), frequency='1m')
    assert svc._generate_cache_key(r1) != svc._generate_cache_key(r2)


def test_tz_aware_future_index_invalid():
    from data.data_loader import validate_stock_data as validate_kline_data
    idx = pd.date_range(pd.Timestamp.now(tz='Asia/Shanghai') + pd.Timedelta(days=10),
                        periods=3, freq='D')
    df = pd.DataFrame({'open': [1.] * 3, 'high': [1.] * 3, 'low': [1.] * 3,
                       'close': [1.] * 3, 'volume': [1.] * 3}, index=idx)
    r = validate_kline_data(df)
    assert r.is_valid is False


def test_consistency_all_nan_not_full():
    from core.services.enhanced_data_quality_monitor import EnhancedDataQualityMonitor
    m = EnhancedDataQualityMonitor.__new__(EnhancedDataQualityMonitor)
    df = pd.DataFrame({'price': [float('nan')] * 5, 'volume': [float('nan')] * 5})
    assert m._calculate_consistency(df, 's', 'kline_data') is None


def test_requeue_terminal_rejected():
    from core.services.distributed_service import DistributedTaskScheduler as DistributedService
    import threading
    svc = DistributedService.__new__(DistributedService)
    svc._lock = threading.RLock()
    svc.running_tasks = {}
    svc.task_queue = []
    task = SimpleNamespace(task_id='t1', status='completed', assigned_node='n',
                           error_message=None, priority=1,
                           created_time=datetime.now(), result_unknown=False,
                           cancel_requested=False)
    assert svc.requeue_task(task) is False
    task.status = 'pending'
    assert svc.requeue_task(task) is True


def test_health_probe_string_false_unhealthy():
    from core.bool_parsing import strict_bool
    assert strict_bool('false') is False
    assert strict_bool({'healthy': 'false'}.get('healthy')) is False


def test_validator_realized_pnl_futures_directions():
    from core.trading.order_validator import OrderValidator
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    def o(side, qty, price):
        return SimpleNamespace(order_type=side, asset_type='futures',
                               stock_code='IF', filled_quantity=qty,
                               filled_price=price, commission=0,
                               update_time=today + timedelta(hours=1))
    realized, unknown = OrderValidator._realized_pnl_today(
        [o('open_long', 10, 100), o('close_long', 10, 90),
         o('open_short', 10, 100), o('close_short', 10, 110)], today)
    assert realized == -200 and unknown is False


def test_disk_cache_rollback_failure_invalidates(tmp_path):
    from core.services.cache_service import DiskCache, CacheConfig
    cfg = CacheConfig()
    cfg.max_memory_mb = 1
    cache = DiskCache(cfg, str(tmp_path))
    assert cache.set('k', 'old') is True
    assert cache.get('k') == 'old'
    # 超预算新值被拒绝后旧值仍可读,不毒化
    assert cache.set('k', 'x' * (2 * 1024 * 1024)) is False
    assert cache.get('k') == 'old'
