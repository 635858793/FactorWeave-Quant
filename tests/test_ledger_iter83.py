# 迭代83回归: 终态复活P0/订阅假成功/close ffill/partial派生缓存/活引用/格式化假0/统计查错池
import sqlite3
from datetime import datetime
from types import SimpleNamespace

import pandas as pd
import pytest


def test_db_write_returns_affected_rows_and_returning():
    from core.services.database_service import DatabaseConnection, DatabaseType
    conn = DatabaseConnection(sqlite3.connect(':memory:'), DatabaseType.SQLITE, 't')
    conn.execute("CREATE TABLE orders (order_id TEXT, order_status TEXT)")
    assert conn.execute("INSERT INTO orders VALUES ('o1','cancelled')") == 1
    # 终态守卫零行必须可判定(此前恒None,守卫永不触发致缓存复活)
    assert conn.execute(
        "UPDATE orders SET order_status='pending' WHERE order_id='o1'"
        " AND order_status NOT IN ('cancelled')") == 0
    rows = conn.execute(
        "UPDATE orders SET order_status='cancelled' WHERE order_id='o1' RETURNING order_id")
    assert rows == [{'order_id': 'o1'}]


def _order(status='filled', filled=100, qty=100, price=10.0):
    from core.trading.order_models import Order, OrderStatus, OrderType, OrderCategory
    from core.plugin_types import AssetType
    return Order(order_id='o1', strategy_id='s', asset_type=AssetType.STOCK_A,
                 stock_code='600519', order_type=OrderType.BUY,
                 order_category=OrderCategory.MARKET, order_price=price,
                 order_quantity=qty, order_status=OrderStatus(status),
                 create_time=datetime.now(), update_time=datetime.now(),
                 filled_quantity=filled, filled_price=price)


def test_terminal_order_key_fields_frozen_and_monotonic():
    from core.trading.order_repository import OrderRepository
    repo = OrderRepository.__new__(OrderRepository)
    cur = {'order_status': 'filled', 'stock_code': '600519', 'order_price': 10.0,
           'order_quantity': 100, 'filled_price': 10.0, 'commission': 0.0,
           'user_id': 'system', 'account_id': 'default', 'strategy_id': 's',
           'asset_type': 'stock_a', 'filled_quantity': 100,
           'order_type': 'buy', 'order_category': 'market', 'tags': [],
           'metadata': {}, 'error_message': None, 'error_code': None,
           'stop_price': None, 'execute_time': None,
           'contract_multiplier': 1, 'margin_ratio': 0.0,
           'strike_price': None, 'expiry_date': None, 'option_type': None}
    db = SimpleNamespace(fetch_all=lambda *a, **k: [dict(cur)])
    assert repo._guard_order_update(db, _order(), 'p') is True  # 幂等同值
    assert repo._guard_order_update(db, _order(price=9.0), 'p') is False  # 改成交价
    assert repo._guard_order_update(db, _order(status='pending', filled=0), 'p') is False
    assert repo._guard_order_update(db, _order(filled=101), 'p') is False  # 超委托量
    cur2 = dict(cur, order_status='partially_filled')
    db2 = SimpleNamespace(fetch_all=lambda *a, **k: [dict(cur2)])
    assert repo._guard_order_update(
        db2, _order(status='pending', filled=50), 'p') is False  # 状态倒退
    assert OrderRepository._affected_rows(None) is None
    assert OrderRepository._affected_rows(0) == 0


def test_level2_miniqmt_subscribe_no_connection_false():
    from plugins.data_sources.stock.level2_realtime_plugin import Level2RealtimePlugin
    p = Level2RealtimePlugin.__new__(Level2RealtimePlugin)
    p._connections, p._connection_status = {}, {}
    p._callbacks, p._subscriptions = {}, {}
    assert p.subscribe_realtime_data(['600519'], lambda *a: None) is False
    assert p._callbacks == {}
    assert p.unsubscribe_realtime_data(['600519']) is False

    from plugins.data_sources.stock.miniqmt_plugin import MiniQMTPlugin
    m = MiniQMTPlugin.__new__(MiniQMTPlugin)
    m._xtdata, m._callbacks, m._subscriptions = None, {}, {}
    m._push_running = False
    import logging
    m.logger = logging.getLogger('t')
    assert m.subscribe_realtime_data(['600519'], lambda *a: None) is False
    assert m.unsubscribe_realtime_data(['600519']) is False
    # 回执负数拒绝登记
    m._xtdata = SimpleNamespace(subscribe_quote=lambda **k: -1)
    assert m.subscribe_realtime_data(['600519'], lambda *a: None) is False
    assert m._callbacks == {}


def test_basic_indicators_price_nan_not_ffilled():
    pytest.importorskip('talib')
    from features.basic_indicators import add_basic_indicators
    n = 30
    df = pd.DataFrame({
        'open': [10.0] * n, 'high': [10.5] * n, 'low': [9.5] * n,
        'close': [10.0] * (n - 1) + [float('nan')], 'volume': [1000] * n})
    out = add_basic_indicators(df)
    assert pd.isna(out['close'].iloc[-1])  # 停牌close不变陈旧价


def test_cache_isolation_copies():
    from core.performance.cache_manager import MultiLevelCacheManager
    c = MultiLevelCacheManager()
    df = pd.DataFrame({'close': [1.0]})
    c.set('k', df)
    df.loc[0, 'close'] = 999.0  # 生产者事后改不毒化
    got = c.get('k')
    assert got['close'].iloc[0] == 1.0
    got.loc[0, 'close'] = 555.0  # 消费者改不毒化
    assert c.get('k')['close'].iloc[0] == 1.0


def test_yahoo_payload_and_summary_partial():
    from plugins.data_sources.stock_international.yahoo_finance_plugin import (
        YahooFinanceDataSourcePlugin)
    bad = SimpleNamespace(json=lambda: {'finance': {'result': None, 'error': {'x': 1}}})
    good = SimpleNamespace(json=lambda: {'finance': {'result': [{'a': 1}], 'error': None}})
    html = SimpleNamespace(json=lambda: (_ for _ in ()).throw(ValueError('html')))
    assert YahooFinanceDataSourcePlugin._payload_ok(bad) is False
    assert YahooFinanceDataSourcePlugin._payload_ok(good) is True
    assert YahooFinanceDataSourcePlugin._payload_ok(html) is False


def test_order_risk_unassessed_not_low():
    from core.trading.order_analyzer import OrderAnalyzer
    from core.plugin_types import AssetType
    a = OrderAnalyzer.__new__(OrderAnalyzer)
    order = SimpleNamespace(order_price=10.0, order_quantity=100,
                            execute_time=None, create_time=datetime.now(),
                            asset_type=AssetType.STOCK_A)
    a.repository = SimpleNamespace(
        get_order=lambda oid: order,
        get_order_fills=lambda oid, at: [])
    r = a.analyze_order_risk('o1')
    assert r['market_risk'] is None and r['execution_risk'] is None
    assert r['coverage'] == 0.5 and r['assessed'] is True
    assert set(r['unassessed']) == {'market_risk', 'execution_risk'}


def test_routing_import_empty_and_overwrite_rollback():
    from core.services.routing_rule_manager import RoutingRuleManager
    m = RoutingRuleManager.__new__(RoutingRuleManager)
    m.rules = {}
    r = m.import_rules({'rules': {}}, overwrite=True)
    assert r['success_count'] == 0 and r['error_count'] == 1
    assert m._generate_cache_key({'x': object()}) != 'default'


def test_risk_rows_dict_normalized_and_degraded_flag():
    from core.services.ai_selection_risk_control_service import (
        AISelectionRiskControlService, AIStockRiskMetrics)
    svc = AISelectionRiskControlService.__new__(AISelectionRiskControlService)
    svc._database_service = SimpleNamespace(
        execute_query=lambda q, p: [{'symbol': '600519', 'market_cap': 5}])
    rows = svc._rows("SELECT symbol, market_cap FROM t WHERE symbol IN (?)"
                     " AND date=(SELECT MAX(date) FROM t WHERE symbol IN (?))",
                     ['600519'])
    assert rows == [('600519', 5)]  # dict行转tuple+参数补齐
    m = AIStockRiskMetrics(overall_risk_score=1.0, risk_level='CRITICAL',
                           degraded=True, data_error='no table')
    assert m.to_dict()['degraded'] is True
