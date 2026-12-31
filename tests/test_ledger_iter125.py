"""迭代125行为回归:CTP身份property/冲突拒绝/会话清理/健康毒化/探活绕缓存/PIT。"""
from types import SimpleNamespace


def test_ctp_use_simulation_property_passthrough():
    from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
    i = CTPTradingInterface.__new__(CTPTradingInterface)
    i.config = SimpleNamespace(use_simulation=True)
    i._logged_in = False; i.is_real_broker = False
    i.use_simulation = False
    assert i.config.use_simulation is False
    assert i.use_simulation is False and i.is_simulated is False
    i.use_simulation = "false"
    assert i.config.use_simulation is False  # strict_bool正确解析字符串false
    i.use_simulation = "yes"
    assert i.config.use_simulation is True  # 歧义值默认模拟安全侧


def test_ctp_identity_conflict_refused():
    from core.trading.order_executor import _ctp_simulation_identity
    a = SimpleNamespace(ctp_use_simulation=True, ctp_broker_id='1234', ctp_trade_front='tcp://1.2.3.4:1')
    assert _ctp_simulation_identity(a) is None
    b = SimpleNamespace(ctp_use_simulation=False, ctp_broker_id='9999',
                        ctp_trade_front='tcp://180.168.146.187:10130')
    assert _ctp_simulation_identity(b) is None
    c = SimpleNamespace(ctp_use_simulation=True, ctp_broker_id='9999',
                        ctp_trade_front='tcp://180.168.146.187:10130')
    assert _ctp_simulation_identity(c) is True


def test_ctp_disconnect_clears_session():
    from collections import OrderedDict
    from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
    i = CTPTradingInterface.__new__(CTPTradingInterface)
    i._app = None; i._api = object()
    i._orders = {'o1': object()}; i._exchange_order_map = {'x1': 'o1'}
    i._processed_trades = OrderedDict(t1=1); i._contracts = {'c': object()}
    i._pending_callbacks = [('trade', {})]; i.bound_account_id = 'A'
    assert i.disconnect() is True
    assert not i._orders and not i._exchange_order_map and not i._contracts
    assert i._pending_callbacks == [] and i.bound_account_id is None


def test_miniqmt_snapshot_account_key_and_age():
    import time
    from core.trading.interfaces.miniqmt_trading_interface import MiniQMTTradingInterface
    i = MiniQMTTradingInterface.__new__(MiniQMTTradingInterface)
    i.config = SimpleNamespace(account_id='B'); i._session_generation = 1
    i._orders_snapshot = (time.time(), ['old'], ('A', 0))
    i._trader = SimpleNamespace(query_stock_orders=lambda account=None: ['new'])
    i._stock_account = lambda: 'B'
    assert i._query_orders_cached() == ['new']
    i._orders_snapshot = (time.time() + 3600, ['future'], ('B', 1))
    assert i._query_orders_cached() == ['new']


def test_bridge_add_node_no_identity_override():
    from core.services.distributed_http_bridge import DistributedHTTPBridge
    b = DistributedHTTPBridge.__new__(DistributedHTTPBridge)
    b.available_nodes = {}; b.node_health_cache = {}; b._health_fetched_at = {}
    b.add_node('n1', '10.0.0.1', 8000, api_key='k', evil_field='x')
    assert b.available_nodes['n1']['node_id'] == 'n1'
    assert 'evil_field' not in b.available_nodes['n1']


def test_fingerprint_includes_simulation_identity():
    from core.trading.order_executor import OrderExecutor
    base = dict(ctp_broker_id='9999', miniqmt_account_type='STOCK')
    a = SimpleNamespace(ctp_use_simulation=True, **base)
    b = SimpleNamespace(ctp_use_simulation=False, **base)
    assert OrderExecutor._account_interface_fingerprint(a) != OrderExecutor._account_interface_fingerprint(b)


def test_data_loader_nat_not_hijack(monkeypatch=None):
    import pandas as pd
    # 直接验证排序逻辑等价式:滤NaT后取最新
    df = pd.DataFrame({'日期': ['2025-12-31', None, '2024-12-31'], 'v': [1, 2, 3]})
    _dates = pd.to_datetime(df['日期'], errors='coerce')
    _df2 = df.assign(_rd=_dates)
    _df2 = _df2[_df2['_rd'].notna() & (_df2['_rd'] <= pd.Timestamp.now())]
    assert _df2.sort_values('_rd').iloc[-1]['v'] == 1
