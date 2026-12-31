"""迭代102回归: CAS/告警趋势/重复单副作用/缓存幽灵/容量。"""
import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace


def test_alert_trend_increasing_and_log_action():
    from core.services.alert_rule_engine import (
        AlertRuleEngine, AlertRule, RuleCondition, RuleConditionType,
        RuleAction, RuleActionType, AlertLevel)
    eng = AlertRuleEngine()
    rule = AlertRule(
        rule_id='r1', name='trend', description='',
        conditions=[RuleCondition(RuleConditionType.TREND, 'cpu',
                                  'increasing', 0, time_window_minutes=5)],
        actions=[RuleAction(RuleActionType.LOG, 'log')],
        level=AlertLevel.WARNING, cooldown_minutes=0,
        max_executions_per_hour=100)
    assert eng.add_rule(rule) is True
    out = []
    for v in (1, 2, 3, 4):
        out = asyncio.run(eng.evaluate_rules({'cpu': v}))
    assert out == ['r1']  # 趋势真触发且LOG动作不因枚举序列化恒失败


def test_alert_empty_rule_rejected():
    from core.services.alert_rule_engine import AlertRuleEngine, AlertRule
    eng = AlertRuleEngine()
    assert eng.add_rule(AlertRule('e', 'e', '', [], [])) is False


def test_mock_duplicate_no_side_effect():
    from core.trading.order_executor import MockTradingInterface
    from core.trading.order_models import Order, OrderType, OrderCategory, OrderStatus
    from core.plugin_types import AssetType

    def _mk():
        return Order(order_id='o1', strategy_id='s',
                     asset_type=AssetType.STOCK_A, stock_code='600519',
                     order_type=OrderType.BUY,
                     order_category=OrderCategory.MARKET, order_price=10.0,
                     order_quantity=100, order_status=OrderStatus.PENDING,
                     create_time=datetime.now(), update_time=datetime.now(),
                     account_id='a1')
    m = MockTradingInterface.__new__(MockTradingInterface)
    m._orders = {}; m._order_counter = 0; m._fill_records = []
    m._trading_engine = None; m._account_manager = None
    import threading; m._mock_lock = threading.RLock()
    o = _mk()
    r1 = m.submit_order(o)
    assert r1.status.value == 'simulated'
    n_fills, counter = len(m._fill_records), m._order_counter
    o2 = _mk()
    r2 = m.submit_order(o2)
    assert r2.error_code == 'DUPLICATE_ORDER_ID'
    assert len(m._fill_records) == n_fills
    assert m._order_counter == counter
    assert o2.filled_price in (None, 0, 0.0)


def test_ledger_metadata_cas_merge_whitelist():
    from core.trading.order_repository import OrderRepository
    repo = OrderRepository.__new__(OrderRepository)
    repo.cache = SimpleNamespace(update=lambda o: None)
    stored = {'metadata': json.dumps(
        {'reserved_released': 5.0, 'exchange_order_id': 'X1', 'keep': 1})}
    calls = []

    class DB:
        def fetch_all(self, sql, params, pool_name=None):
            return [dict(stored)]

        def execute_query(self, sql, params, pool_name=None):
            calls.append((sql, params))
            # CAS: 旧metadata须匹配
            assert params[2] == stored['metadata']
            stored['metadata'] = params[0]
            return 1
    import core.services.database_service as ds
    orig = ds.DatabaseService
    repo.service_container = SimpleNamespace(resolve=lambda cls: DB())
    order = SimpleNamespace(
        order_id='o1', asset_type=SimpleNamespace(value='STOCK'),
        metadata={'reserved_released': 8.0, 'exchange_order_id': 'HACK',
                  'evil': True})
    assert repo.update_order_ledger_metadata(order) is True
    merged = json.loads(stored['metadata'])
    assert merged['reserved_released'] == 8.0
    assert merged['exchange_order_id'] == 'X1'  # 非白名单不覆盖
    assert merged['keep'] == 1 and 'evil' not in merged


def test_order_cas_clause_covers_status_identity():
    from core.trading.order_repository import OrderRepository
    cur = {'order_status': 'submitted', 'update_time': '2026-01-01',
           'stock_code': '600519', 'user_id': 'u', 'account_id': 'a',
           'strategy_id': 's', 'asset_type': 'stock', 'order_type': 'buy',
           'order_category': 'limit', 'order_price': 10.0,
           'order_quantity': 100, 'filled_quantity': 0}
    sql, params = OrderRepository._cas_clause(cur)
    assert 'order_status = ?' in sql and 'update_time = ?' in sql
    assert 'stock_code = ?' in sql and 'order_price = ?' in sql
    assert len(params) == sql.count('?')


def test_account_upsert_cas_sql():
    from core.trading.account_repository import AccountRepository
    repo = AccountRepository.__new__(AccountRepository)
    seen = {}

    class DB:
        def execute_query(self, sql, data, pool_name=None):
            seen['sql'] = sql
            return 1
    repo._upsert_cas(DB(), 'accounts', 'account_id',
                     ['account_id', 'status', 'update_time'],
                     {'account_id': 'a', 'status': 'active',
                      'update_time': '2026-01-02'},
                     {'status': 'active'},
                     " AND lower(COALESCE(status,'')) <> 'closed'")
    assert seen['sql'].startswith('UPDATE accounts')
    assert "status" in seen['sql'] and 'closed' in seen['sql']
    assert 'update_time <=' in seen['sql']
    repo._upsert_cas(DB(), 'accounts', 'account_id',
                     ['account_id', 'status', 'update_time'],
                     {'account_id': 'a', 'status': 'active',
                      'update_time': '2026-01-02'}, None)
    assert seen['sql'].startswith('INSERT INTO accounts')
    assert 'REPLACE' not in seen['sql']


def test_diskcache_poison_index_self_heal(tmp_path):
    from core.services.cache_service import DiskCache, CacheConfig
    (tmp_path / 'index.json').write_text(json.dumps(
        {'good': {'size': 1}, 'bad': 'oops', 'bad2': 42}))
    dc = DiskCache(CacheConfig(), cache_dir=str(tmp_path))
    assert set(dc._index) == {'good'}
    assert dc.set('k', {'v': 1}) is True
    assert dc.get('k') == {'v': 1}
    assert dc.get('bad') is None


def test_hybrid_results_prune_error_path():
    from core.services.hybrid_recommendation_engine import (
        HybridRecommendationEngine)
    eng = HybridRecommendationEngine.__new__(HybridRecommendationEngine)
    import time
    eng._results = {f'r{i}': {'expires': time.time() - 1}
                    for i in range(5)}
    eng._results['new'] = {'expires': time.time() + 600}
    eng._prune_results()
    assert set(eng._results) == {'new'}


def test_meter_select_stocks_denser():
    from core.api_security import SecurityMiddleware
    body = json.dumps({'stock_data': [{'a': 1}] * 20000}).encode()
    assert SecurityMiddleware._meter_units(
        '/api/ai/select_stocks', body) == 20


def test_code_fingerprint_uncacheable():
    from core.strategy.strategy_engine import StrategyEngine
    eng = StrategyEngine.__new__(StrategyEngine)
    eng._code_fingerprint_cache = {}
    _ns = {'__name__': 'nonexistent_dyn_xyz'}
    exec('class Dyn:\n    pass', _ns)
    cls = _ns['Dyn']
    fp1 = eng._code_fingerprint(cls())
    fp2 = eng._code_fingerprint(cls())
    assert fp1.startswith('uncacheable:') and fp1 != fp2


def test_parameter_optimize_error_field():
    from core.strategy.parameter_manager import StrategyParameterManager
    mgr = StrategyParameterManager.__new__(StrategyParameterManager)
    mgr._stats = {'optimizations_run': 0}
    mgr._optimization_history = []
    import threading; mgr._lock = threading.RLock()
    mgr._grid_search_optimization = lambda *a: (_ for _ in ()).throw(
        RuntimeError('boom'))
    from core.strategy.parameter_manager import ParameterOptimizationMethod
    res = mgr.optimize_parameters(
        None, None, {}, lambda *a: 0,
        method=ParameterOptimizationMethod.GRID_SEARCH)
    assert res.error == 'boom' and res.best_parameters == {}


def test_remember_bounded_lru():
    from collections import OrderedDict
    from core.trading.order_executor import OrderExecutor
    seen = OrderedDict()
    OrderExecutor._remember_bounded(seen, range(10), cap=5)
    assert list(seen) == [5, 6, 7, 8, 9]
