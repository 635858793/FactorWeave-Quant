"""迭代139 回归:终态复活/串号/未知放行/身份绑定。"""
from types import SimpleNamespace
import pandas as pd


def _order(status='pending', oid='O1'):
    from core.trading.order_models import Order, OrderStatus, OrderType, OrderCategory
    from core.plugin_types import AssetType
    from datetime import datetime
    return Order(order_id=oid, strategy_id='s1', asset_type=AssetType.STOCK_A,
                 stock_code='600000', order_type=OrderType.BUY,
                 order_category=OrderCategory.LIMIT,
                 order_quantity=100, order_price=10.0,
                 order_status=OrderStatus(status), account_id='A1',
                 create_time=datetime.now(), update_time=datetime.now())


def test_mock_disconnect_terminal_and_fill_state():
    from core.trading.order_executor import MockTradingInterface
    m = MockTradingInterface.__new__(MockTradingInterface)
    m._orders = {}; m._order_counter = 0; m._connected = True; m._logged_in = True
    m._trading_engine = None; m._account_manager = None; m._fill_records = []
    import threading; m._mock_lock = threading.RLock()
    o = _order()
    r = m.submit_order(o)
    assert r.status.value == 'simulated'
    assert o.filled_quantity == 100 and o.order_status.value == 'filled'
    assert m.cancel_order('O1').status.value == 'failed'
    assert m.submit_order(_order('filled', 'O2')).status.value == 'failed'
    m.disconnect()
    assert m.submit_order(_order('pending', 'O3')).status.value == 'failed'
    assert m.query_fund_info('A1') is None


def test_controller_unknown_amount_and_cleanup():
    from core.trading_controller import TradingController
    from collections import deque
    import threading
    c = TradingController.__new__(TradingController)
    c.log_updated = SimpleNamespace(emit=lambda *a: None)
    c.risk_updated = SimpleNamespace(emit=lambda *a: None)
    c.signal_updated = SimpleNamespace(emit=lambda *a: None)
    c._disposed = False
    c._order_queue = deque(maxlen=1000); c._order_queue_lock = threading.Lock()
    c._trading_service = SimpleNamespace(
        last_query_error=None,
        get_portfolio=lambda: SimpleNamespace(total_assets=100.0, market_value=70.0),
        execute_signal=lambda o: {'success': False})
    assert c.check_risk({'side': 'buy'}) is False
    assert c.check_risk({'side': 'buy', 'quantity': 1, 'price': 1.0}) is True
    c._order_queue.append({'side': 'buy', 'quantity': 1, 'price': 1})
    c.execute_orders()  # success False 不报成功且队列消费
    assert len(c._order_queue) == 0
    c.cleanup()
    assert c.handle_signal({'side': 'buy', 'quantity': 1, 'price': 1}) is False
    assert c.check_risk({'side': 'buy', 'quantity': 1, 'price': 1}) is False


def test_risk_alert_empty_and_bad_section():
    from core.risk_alert import RiskAlertSystem
    s = RiskAlertSystem()
    alerts = s.check_risk_alerts({'market_risk': {}, 'sector_risk': {},
                                  'liquidity_risk': {}, 'var': 0, 'es': 0,
                                  'correlation_risk': {}, 'tail_risk': {}})
    assert s.last_unknown_count >= 5
    alerts2 = s.check_risk_alerts({'market_risk': 'bad', 'var': 0.5, 'es': 0.6})
    assert isinstance(alerts2, list)


def test_quality_empty_symbol_not_excellent():
    from core.risk.data_quality_monitor import DataQualityMonitor
    from datetime import datetime
    mon = DataQualityMonitor()
    df = pd.DataFrame({'symbol': [''], 'price': [10.0], 'timestamp': [datetime.now()]})
    rep = mon.assess_data_quality(df, 'quote') if hasattr(mon, 'assess_data_quality') else None
    if rep is None:
        assert mon._assess_validity(df, 'quote') < 1.0
        assert mon._assess_completeness(df) < 1.0
    else:
        assert rep.overall_score < 1.0


def test_money_manager_account_switch_resets_peak():
    from core.money_manager import EnhancedMoneyManager
    m = EnhancedMoneyManager()
    m.update_portfolio_state(equity=1000000, positions={}, account_id='A')
    snap = m.update_portfolio_state(equity=100000, positions={}, account_id='B')
    assert snap['peak_equity'] == 100000 and snap['current_drawdown'] == 0
    m.update_portfolio_state(equity=0, positions={}, account_id='B')
    assert m._calculate_position_scale() == 0.0


def test_batch_cancel_validation():
    from core.trading.order_service import OrderService
    svc = OrderService.__new__(OrderService)
    svc._disposed = False; svc._disposing = False
    assert svc.cancel_orders_batch("ORD123") == {}
    svc._disposed = True
    assert svc.cancel_orders_batch(["A"]) == {}


def test_tenant_create_if_absent_no_rotate():
    from core.api_tenancy import TenantStore
    import pytest
    store = TenantStore()
    snap, raw = store.create_if_absent('tenant139', 'free')
    assert raw
    with pytest.raises(ValueError):
        store.create_if_absent('tenant139', 'free')


def test_progress_terminal_not_revived_and_cleanup_days(tmp_path):
    from core.services.progress_persistence_manager import (
        ProgressPersistenceManager, TaskProgress, ProgressStatus)
    from datetime import datetime
    mgr = ProgressPersistenceManager(db_path=str(tmp_path / 'p.db'))
    now = datetime.now().isoformat()
    _kw = dict(total_items=1, processed_items=1, failed_items=0, skipped_items=0,
               progress_percentage=100.0, current_phase='done', current_item='')
    done = TaskProgress(task_id='t1', task_name='x', task_type='y',
                        created_at=now, updated_at=now,
                        status=ProgressStatus.COMPLETED, **_kw)
    assert mgr.db.save_progress(done) is True
    stale = TaskProgress(task_id='t1', task_name='x', task_type='y',
                         created_at=now, updated_at=now,
                         status=ProgressStatus.RUNNING, **_kw)
    assert mgr.db.save_progress(stale) is False
    assert mgr.db.load_progress('t1').status == ProgressStatus.COMPLETED
    assert mgr.db.cleanup_old_progress(days=-1) == 0
    assert mgr.db.load_progress('t1') is not None


def test_distributed_inactive_not_revived_endpoint_bound():
    from core.services.distributed_service import DistributedTaskScheduler
    import threading
    sch = DistributedTaskScheduler.__new__(DistributedTaskScheduler)
    sch.nodes = {}; sch._lock = threading.RLock()
    node = sch.register_node({'node_id': 'n1', 'host': '10.0.0.1', 'port': 9000})
    assert node.status == 'active' and not getattr(node, 'api_key', None)
    try:
        sch.register_node({'node_id': 'n1', 'host': '10.0.0.2', 'port': 9000})
        assert False
    except ValueError:
        pass
    node.status = 'inactive'
    assert sch.node_heartbeat({'node_id': 'n1'}) is False
    assert node.status == 'inactive'


def test_query_params_count_validation():
    from core.data.models import QueryParams
    assert QueryParams(stock_code='600000', count=-5).validate() is False
    assert QueryParams(stock_code='600000', count=10).validate() is True
    assert QueryParams(stock_code=123, count=10).validate() is False
