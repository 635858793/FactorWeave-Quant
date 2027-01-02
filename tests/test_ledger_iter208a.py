"""iter208 A路回归:幂等空白变体/XTP半应用/Mock未知类型/
缓存键类型/风控未评估与旧告警/订单缓存过期计数。"""
import queue
import sqlite3
import threading
from collections import OrderedDict
from datetime import datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest


# ---------- 1 client_order_id 空白变体 ----------
def _order_service():
    from core.plugin_types import AssetType  # noqa: F401
    from core.trading.account_manager import AccountManager
    from core.trading.order_service import OrderService
    from core.trading.strategy_manager import StrategyManager

    svc = OrderService.__new__(OrderService)
    svc._disposed = False
    svc._lock_manager_lock = threading.Lock()
    svc._order_locks = {}
    svc._client_order_registry = OrderedDict()
    svc.validator = SimpleNamespace(
        validate_order_request=lambda r: SimpleNamespace(
            passed=True, message='', error_code=None))
    acct = SimpleNamespace(account_id='acc1', user_id='system')
    am = SimpleNamespace(
        get_account=lambda aid: acct if aid == 'acc1' else None)
    strat = SimpleNamespace(strategy_id='manual', enabled=True,
                            default_account_id='acc1', metadata={})
    sm = SimpleNamespace(
        get_strategy=lambda sid, owner_id=None: strat,
        get_all_strategies=lambda owner_id=None: {'manual': strat},
        last_error=None)

    def resolve(cls):
        if cls is AccountManager:
            return am
        if cls is StrategyManager:
            return sm
        raise ValueError(cls)

    svc.service_container = SimpleNamespace(resolve=resolve)
    svc.event_bus = SimpleNamespace(publish=lambda *a, **k: True,
                                    subscribe=lambda *a, **k: None)
    store, counter = {}, [0]

    def gen():
        counter[0] += 1
        return f'ord{counter[0]}'

    svc.repository = SimpleNamespace(
        generate_order_id=gen,
        save_order=lambda o: store.__setitem__(o.order_id, o) or True,
        get_order=lambda oid, **k: store.get(oid),
        iter_orders=lambda q, max_total=None: list(store.values()))
    return svc


def _request(cid=None, md=None):
    from core.plugin_types import AssetType
    from core.trading.order_models import (OrderCategory, OrderRequest,
                                           OrderType)
    return OrderRequest(
        strategy_id='manual', asset_type=AssetType.STOCK_A,
        stock_code='600000', order_type=OrderType.BUY,
        order_category=OrderCategory.LIMIT, order_price=10.0,
        order_quantity=100, user_id='system', account_id='acc1',
        metadata=md or {}, client_order_id=cid)


def test_client_order_id_whitespace_variant_idempotent():
    svc = _order_service()
    o1 = svc.create_order(_request(cid='abc'))
    o2 = svc.create_order(_request(cid=' abc '))
    assert o1 is not None and o2.order_id == o1.order_id  # 不双创建
    assert list(svc._client_order_registry) == ['acc1:abc']
    assert o1.client_order_id == 'abc'
    assert o1.metadata['client_order_id'] == 'abc'

    svc = _order_service()
    o1 = svc.create_order(_request(md={'client_order_id': ' abc '}))
    o2 = svc.create_order(_request(cid='abc'))
    assert o2.order_id == o1.order_id
    assert o1.metadata['client_order_id'] == 'abc'

    # 并发锁键规范一致
    assert svc._canonical_client_order_id(_request(cid=' abc ')) == \
        ('abc', False)


def test_client_order_id_invalid_rejected_legit_ok():
    svc = _order_service()
    assert svc.create_order(_request(md={'client_order_id': 123})) is None
    assert svc.create_order(_request(md={'client_order_id': '   '})) is None
    assert svc.create_order(_request(cid=123)) is None
    assert svc.create_order(
        _request(cid='a', md={'client_order_id': 'b'})) is None
    assert svc.create_order(
        _request(cid='123', md={'client_order_id': 123})) is None
    # 合法:无键、双处一致(带空白)不误杀
    assert svc.create_order(_request()) is not None
    ok = svc.create_order(_request(cid=' x1 ',
                                   md={'client_order_id': 'x1'}))
    assert ok is not None and ok.client_order_id == 'x1'


# ---------- 2 XTP/XTP Pro 凭据半应用 ----------
def _executor_with(iface, account):
    from core.plugin_types import AssetType
    from core.trading.order_executor import OrderExecutor
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._trading_interfaces = {AssetType.STOCK_A: iface}
    ex._interface_health = {AssetType.STOCK_A: {
        'connected': True, 'logged_in': True, 'last_error': None}}
    am = SimpleNamespace(get_all_accounts=lambda: [account])
    ex.service_container = SimpleNamespace(resolve=lambda cls: am)
    return ex


@pytest.mark.parametrize('cls_name,type_name', [
    ('XTPTradingInterface', 'XTP'),
    ('XTPProTradingInterface', 'XTP_PRO')])
def test_xtp_credentials_atomic_and_health_invalidated(cls_name, type_name):
    from core.plugin_types import AssetType
    from core.trading.account_manager import TradingInterfaceType
    import core.trading.interfaces.xtp_pro_trading_interface as pro_mod
    import core.trading.interfaces.xtp_trading_interface as xtp_mod
    cls = getattr(xtp_mod if cls_name.startswith('XTPTrading')
                  else pro_mod, cls_name)
    ttype = getattr(TradingInterfaceType, type_name)

    def fresh_iface():
        iface = cls.__new__(cls)
        iface.bound_account_id = 'acc1'
        iface._connected = iface._logged_in = True
        iface.account_id, iface.password = 'OLD', 'oldpw'
        iface.server_address = 'old:1'
        iface.trade_server = iface.quote_server = 'old:1'
        iface._quote_connected = True
        return iface

    # 凭据读取抛错:零变更,旧健康保留(旧会话仍成立)
    class BadAcct:
        account_id = 'acc1'
        trading_interface_type = ttype
        institution_name = 'inst'
        xtp_account_id = 'NEW'
        xtp_server_address = 'new:2'
        metadata = {}

        @property
        def xtp_password(self):
            raise RuntimeError('cred boom')

    iface = fresh_iface()
    ex = _executor_with(iface, BadAcct())
    ex._load_account_info_to_interfaces()
    assert (iface.account_id, iface.password, iface.server_address) == \
        ('OLD', 'oldpw', 'old:1')
    assert iface._connected and iface._logged_in
    assert ex._interface_health[AssetType.STOCK_A]['logged_in'] is True

    # 凭据类型非法:零变更
    iface = fresh_iface()
    bad_type = SimpleNamespace(
        account_id='acc1', trading_interface_type=ttype,
        institution_name='i', xtp_account_id='NEW', xtp_password=123,
        xtp_server_address='new:2', metadata={})
    _executor_with(iface, bad_type)._load_account_info_to_interfaces()
    assert iface.account_id == 'OLD' and iface._logged_in

    # 正常变更:全量应用且健康失效待重连
    iface = fresh_iface()
    good = SimpleNamespace(
        account_id='acc1', trading_interface_type=ttype,
        institution_name='i', xtp_account_id='NEW', xtp_password='newpw',
        xtp_server_address='new:2', metadata={})
    ex = _executor_with(iface, good)
    ex._load_account_info_to_interfaces()
    assert (iface.account_id, iface.password, iface.server_address) == \
        ('NEW', 'newpw', 'new:2')
    assert iface.bound_account_id == 'acc1'
    assert not iface._connected and not iface._logged_in
    health = ex._interface_health[AssetType.STOCK_A]
    assert health['connected'] is False and health['logged_in'] is False

    # 无变更重载:不失效健康
    iface._connected = iface._logged_in = True
    ex._interface_health[AssetType.STOCK_A] = {
        'connected': True, 'logged_in': True, 'last_error': None}
    ex._load_account_info_to_interfaces()
    assert iface._connected and iface._logged_in


def test_xtp_write_failure_rolls_back():
    from core.plugin_types import AssetType
    from core.trading.order_executor import OrderExecutor

    class FlakyIface:
        def __init__(self):
            object.__setattr__(self, '_connected', True)
            object.__setattr__(self, '_logged_in', True)
            object.__setattr__(self, 'bound_account_id', 'acc1')
            object.__setattr__(self, 'account_id', 'OLD')
            object.__setattr__(self, 'password', 'oldpw')

        def __setattr__(self, name, value):
            if name == 'password' and value == 'newpw':
                raise RuntimeError('write boom')
            object.__setattr__(self, name, value)

    ex = OrderExecutor.__new__(OrderExecutor)
    ex._interface_health = {AssetType.STOCK_A: {
        'connected': True, 'logged_in': True, 'last_error': None}}
    iface = FlakyIface()
    ok = ex._apply_interface_credentials(
        iface, AssetType.STOCK_A, 'acc1',
        lambda: {'account_id': 'NEW', 'password': 'newpw'}, 'XTP')
    assert ok is False
    assert iface.account_id == 'OLD' and iface.password == 'oldpw'
    assert not iface._connected and not iface._logged_in  # 健康保持失效
    assert ex._interface_health[AssetType.STOCK_A]['logged_in'] is False


# ---------- 3 Mock 未知 order_type/category ----------
def _order(oid='m1', order_type=None, category=None, stop_price=None):
    from core.plugin_types import AssetType
    from core.trading.order_models import (Order, OrderCategory,
                                           OrderStatus, OrderType)
    return Order(
        order_id=oid, strategy_id='manual', asset_type=AssetType.STOCK_A,
        stock_code='600000', order_type=order_type or OrderType.BUY,
        order_category=category or OrderCategory.LIMIT,
        order_price=10.0, order_quantity=100,
        order_status=OrderStatus.PENDING, create_time=datetime.now(),
        update_time=datetime.now(), user_id='system', account_id='acc1',
        stop_price=stop_price)


def _mock():
    from core.trading.order_executor import MockTradingInterface
    mock = MockTradingInterface.__new__(MockTradingInterface)
    mock._orders, mock._order_counter = {}, 0
    mock._connected = mock._logged_in = True
    mock._trading_engine = mock._account_manager = None
    mock._fill_records = []
    mock._mock_lock = threading.RLock()
    return mock


def test_mock_unknown_type_category_rejected():
    from core.trading.order_executor import OrderExecutor
    from core.trading.order_models import OrderCategory, OrderType
    from core.trading.trading_types import ExecutionStatus

    mock = _mock()
    for oid, mutate in [
            ('u1', lambda o: setattr(o, 'order_type',
                                     SimpleNamespace(value='weird'))),
            ('u2', lambda o: setattr(o, 'order_category',
                                     SimpleNamespace(value='iceberg'))),
            ('u3', lambda o: setattr(o, 'order_type', 'sell'))]:
        order = _order(oid)
        mutate(order)
        result = mock.submit_order(order)
        assert result.status == ExecutionStatus.FAILED, oid
        assert result.error_code == 'INVALID_ORDER_TYPE'
    assert mock._orders == {}

    ex = OrderExecutor.__new__(OrderExecutor)
    bad = _order('u4')
    bad.order_type = SimpleNamespace(value='weird')
    assert ex._validate_order_integrity(bad) is not None
    bad = _order('u5')
    bad.order_category = SimpleNamespace(value='weird')
    assert ex._validate_order_integrity(bad) is not None

    # 合法四方向不误杀
    for i, otype in enumerate(OrderType):
        result = mock.submit_order(_order(f'ok{i}', order_type=otype))
        assert result.status == ExecutionStatus.SIMULATED, otype
    for i, cat in enumerate(OrderCategory):
        order = _order(
            f'cat{i}', category=cat,
            stop_price=9.0 if cat in (OrderCategory.STOP,
                                      OrderCategory.STOP_LIMIT) else None)
        result = mock.submit_order(order)
        assert result.status == ExecutionStatus.SIMULATED, cat
    assert ex._validate_order_integrity(_order('okv')) is None


# ---------- 4 get_cache_key 类型指纹 ----------
def test_cache_key_type_sensitive_and_streaming_index():
    from core.strategy.base_strategy import BaseStrategy

    class _S(BaseStrategy):
        def _init_default_parameters(self):
            pass

        def generate_signals(self, data):
            return []

    strat = _S.__new__(_S)
    strat.name, strat.metadata = 't', {}
    strat._cache, strat.parameters = {}, {}
    df = pd.DataFrame({'close': [10.0, 11.0]})
    keys = set()
    for value in (1, '1', True, 1.0, [1], (1,)):
        df.attrs = {'foo': value}
        keys.add(strat.get_cache_key(df))
    assert len(keys) == 6  # 类型不同不得同键

    df.attrs = {}
    strat.custom = 1
    k_int = strat.get_cache_key(df)
    strat.custom = '1'
    assert strat.get_cache_key(df) != k_int
    del strat.custom

    assert strat.get_cache_key(df) == strat.get_cache_key(df.copy())
    str_index = pd.DataFrame({'close': [10.0, 11.0]}, index=['0', '1'])
    assert strat.get_cache_key(df) != strat.get_cache_key(str_index)
    big = pd.DataFrame(
        {'close': range(50000)},
        index=[f'2020-01-01-{i}' for i in range(50000)])
    assert strat.get_cache_key(big) != strat.get_cache_key(big.iloc[::-1])


# ---------- 5 增强风控 ----------
def _monitor(tmp_path):
    from core.risk_monitoring.enhanced_risk_monitor import \
        EnhancedRiskMonitor
    mon = EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    mon.db_path = str(tmp_path / 'risk.db')
    mon.last_monitor_error = None
    mon.last_latest_metrics_assessed = False
    mon._alert_last_emit, mon._alert_emit_times = {}, []
    mon.alert_cooldown, mon.max_alerts_per_hour = 300.0, 100000
    mon.alert_queue = queue.Queue(maxsize=100000)
    mon.is_monitoring, mon.monitoring_thread = False, None
    mon.adaptive_thresholds, mon._db_init_error = {}, None
    mon.last_unknown_count, mon._alert_dropped = 0, 0
    assert mon._init_database()
    return mon


def _metric(name='m', level=None):
    from core.risk_monitoring.enhanced_risk_monitor import (
        RiskCategory, RiskLevel, RiskMetric)
    return RiskMetric(name=name, value=0.9, threshold=0.5,
                      level=level or RiskLevel.HIGH,
                      category=RiskCategory.MARKET_RISK)


def test_risk_alert_construction_failure_unassessed(tmp_path):
    mon = _monitor(tmp_path)
    alert = mon._create_anomaly_alert([object()])
    assert alert is not None and alert.impact_score is None
    assert '未评估' in alert.title
    assert mon.last_monitor_error and '未评估' in mon.last_monitor_error
    assert mon._create_anomaly_alert([]) is None  # 真无异常不误报

    bad = _metric()
    bad.level = ['x']  # 篡改致评分抛错
    mon.last_monitor_error = None
    alert = mon._create_portfolio_risk_alert([bad])
    assert alert is not None and alert.impact_score is None
    assert '未评估' in alert.title and mon.last_monitor_error
    assert mon._create_portfolio_risk_alert([]) is None
    low = _metric(level=__import__(
        'core.risk_monitoring.enhanced_risk_monitor',
        fromlist=['RiskLevel']).RiskLevel.VERY_LOW)
    assert mon._create_portfolio_risk_alert([low]) is None


def test_latest_metrics_empty_assessed_marker(tmp_path):
    mon = _monitor(tmp_path)
    assert mon.get_latest_risk_metrics() == {}
    assert mon.last_latest_metrics_assessed is False
    conn = sqlite3.connect(mon.db_path)
    conn.execute(
        "INSERT INTO risk_metrics(name,value,threshold,level,category,"
        "timestamp) VALUES('good',0.5,1,'low','market_risk',?)",
        (str(datetime.now()),))
    conn.commit()
    conn.close()
    assert mon.get_latest_risk_metrics() == {'good': 0.5}
    assert mon.last_latest_metrics_assessed is True


def test_legacy_resolved_values_counted_active(tmp_path):
    mon = _monitor(tmp_path)
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    conn = sqlite3.connect(mon.db_path)
    for i, rv in enumerate([0, None, 'false', 'FALSE', 1, 'true']):
        conn.execute(
            "INSERT INTO risk_alerts(id,title,message,level,priority,"
            "category,timestamp,resolved,impact_score) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (f'a{i}', 't', 'm', 'high', 'warning', 'market_risk',
             now, rv, 0.5))
    conn.commit()
    conn.close()
    assert mon.get_current_risk_status()['active_alerts'] == 4
    active = mon.get_risk_alerts(resolved=False)
    assert {r['id'] for r in active} == {'a0', 'a1', 'a2', 'a3'}
    assert all(r['resolved'] is False for r in active)
    done = mon.get_risk_alerts(resolved=True)
    assert {r['id'] for r in done} == {'a4', 'a5'}
    assert mon.resolve_alert('a2') is True   # 'false' 可解决
    assert mon.resolve_alert('a1') is True   # NULL 可解决
    assert mon.resolve_alert('a4') is False  # 已解决不重复
    assert mon.get_current_risk_status()['active_alerts'] == 2


def test_alert_cooldown_table_bounded(tmp_path):
    mon = _monitor(tmp_path)
    for i in range(5000):
        mon._put_alert(SimpleNamespace(title=f't{i}', category='c'))
    assert len(mon._alert_last_emit) <= 4096
    # 冷却仍生效:同键立即重发被丢弃
    mon2 = _monitor(tmp_path / 'b')
    alert = SimpleNamespace(title='same', category='c')
    mon2._put_alert(alert)
    mon2._put_alert(alert)
    assert mon2.alert_queue.qsize() == 1
    assert mon2._alert_dropped == 1


# ---------- 6 order_cache.size ----------
def test_order_cache_size_excludes_expired():
    from core.trading.order_cache import OrderCache
    cache = OrderCache(ttl_seconds=60, max_size=100)
    assert cache.set(_order('c1')) is True
    assert cache.set(_order('c2')) is True
    assert cache.size() == 2
    for key in list(cache._timestamps):
        cache._timestamps[key] = datetime.now() - timedelta(seconds=3600)
    assert cache.size() == 0
    assert cache.get('c1') is None
    # 新鲜条目不误杀
    assert cache.set(_order('c3')) is True
    assert cache.size() == 1
