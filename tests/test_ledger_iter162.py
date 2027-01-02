"""迭代162行为回归:身份后缀/台账串号/节点墓碑/未来戳/failed排名/bool全列。"""
import math
from datetime import datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest


def test_symbol_identity_suffix_must_match():
    from core.symbol_identity import symbols_match as m
    assert not m('000001.SH', '000001.SZ')
    assert not m('SZ000001', '000001.SH')
    assert m('000001', '000001.SZ') and m('SH600000', '600000.SH')
    assert not m('SH600000.SZ', '600000.SH')


def test_hard_gate_rejects_wrong_market():
    from core.services.unified_data_manager import UnifiedDataManager
    mgr = object.__new__(UnifiedDataManager)
    df = pd.DataFrame({'symbol': ['000001.SH'], 'open': [10.], 'high': [11.],
                       'low': [9.], 'close': [10.], 'volume': [100],
                       'date': ['2026-01-02']})
    assert mgr._kline_hard_gate_ok(df, '000001.SZ') is False
    assert mgr._kline_hard_gate_ok(df, '000001.SH') is True
    assert mgr._kline_hard_gate_ok(df, '000001') is True


def test_professional_ui_importable():
    from backtest.professional_ui_system import ProfessionalUISystem, UITheme
    assert UITheme.PROFESSIONAL_DARK['success'] == '#10B981'  # 缩进错误回归:整模块须可导入
    assert callable(ProfessionalUISystem._render_real_time_monitor)


def test_config_impact_no_undefined_name():
    from core.ai.config_impact_analyzer import ConfigImpactAnalyzer
    a = object.__new__(ConfigImpactAnalyzer)
    a._get_performance_baseline = lambda o, c: {'execution_time': 10.0, 'is_default': 'false'}
    a._predict_metric_change = lambda m, ch, v, c: v * 1.1
    a._calculate_prediction_confidence = lambda m, ch, c: 0.5
    a._determine_impact_severity = lambda m, p: 'low'
    preds = a._predict_impacts(None, None, [], None)
    assert len(preds) == 6 and all(p.score == 0.5 for p in preds)


def test_node_expired_revive_but_tombstone_not():
    from core.services.distributed_service import DistributedTaskScheduler, NodeInfo
    svc = object.__new__(DistributedTaskScheduler)
    import threading
    svc.nodes = {}; svc._lock = threading.RLock()
    n = NodeInfo(node_id='n1', ip_address='10.0.0.2', port=9000, status='inactive',
                 cpu_usage=10.0, memory_usage=20.0, task_count=0)  # active须指标齐全
    n.expired = True
    svc.nodes['n1'] = n
    assert svc.node_heartbeat({'node_id': 'n1', 'host': '10.0.0.2', 'port': 9000,
                               'status': 'active'}) is True
    assert n.status == 'active' and n.expired is False
    # busy/overloaded 被显式 active 清除
    n.status = 'overloaded'
    assert svc.node_heartbeat({'node_id': 'n1', 'status': 'active'}) is True
    assert n.status == 'active'
    # 告别墓碑不复活
    n.status = 'inactive'; n.expired = False
    assert svc.node_heartbeat({'node_id': 'n1', 'status': 'active'}) is False
    assert n.status == 'inactive'


def test_add_node_rejected_does_not_move_endpoint():
    from core.services.distributed_service import DistributedTaskScheduler, NodeInfo
    import threading
    svc = object.__new__(DistributedTaskScheduler)
    svc.nodes = {}; svc._lock = threading.RLock()
    old = NodeInfo(node_id='n1', ip_address='10.0.0.2', port=9000, status='disabled')
    svc.nodes['n1'] = old
    new = NodeInfo(node_id='n1', ip_address='10.0.0.9', port=9999, status='active',
                   capabilities=['analysis'])
    assert svc.add_node(node=new) is False
    assert old.ip_address == '10.0.0.2' and old.port == 9000


def test_ledger_requires_account_and_sell_key_whitelisted():
    from core.trading.order_repository import OrderRepository
    assert 'sell_settled_qty' in OrderRepository._LEDGER_KEYS
    repo = object.__new__(OrderRepository)
    repo.service_container = SimpleNamespace(resolve=lambda c: (_ for _ in ()).throw(AssertionError))
    order = SimpleNamespace(account_id=None, asset_type='stock_a', order_id='O1',
                            metadata={'sell_settled_qty': 100})
    # 无账户在查DB前拒绝( resolve 不应被调用到fetch;此处resolve先行故只验不抛串号)
    try:
        assert repo.update_order_ledger_metadata(order) is False
    except AssertionError:
        pytest.fail('无账户应在DB访问前拒绝')


def test_same_order_identity_direction_asset():
    from core.trading.order_repository import OrderRepository
    base = dict(account_id='A1', stock_code='600000', order_quantity=100,
                user_id='u', strategy_id='s', order_price=10.0, stop_price=None)
    a = SimpleNamespace(**base, order_type='buy', asset_type='stock_a', order_category='normal')
    b = SimpleNamespace(**base, order_type='sell', asset_type='futures', order_category='normal')
    assert OrderRepository._same_order_identity(a, b) is False
    assert OrderRepository._same_order_identity(a, a) is True


def test_batch_failed_not_best():
    from backtest.backtest_optimizer import ProfessionalBacktestOptimizer
    opt = object.__new__(ProfessionalBacktestOptimizer)
    res = {'k1': {'status': 'failed', 'stock_code': '600000', 'params': {},
                  'result': pd.DataFrame({'returns': [0.01, 0.02, 0.03]})}}
    out = opt._analyze_batch_results(res)
    assert out['best_performance'] is None and out['degraded'] is True
    assert out['skipped_failed'] == 1


def test_optimizer_rejects_string_values_and_bool_score():
    from backtest.strategy_optimizer import StrategyParameterOptimizer
    opt = StrategyParameterOptimizer()
    with pytest.raises(ValueError):
        opt._generate_random_params({'x': {'values': 'abc'}, 'y': list(range(50))}, 5)
    with pytest.raises(ValueError):
        opt._param_grid_to_specs({'x': [float('nan'), 1.0]})
    with pytest.raises(ValueError):
        opt._param_grid_to_specs({'x': [True, False]})


def test_order_cache_param_validation_and_pending_reprice():
    from core.trading.order_cache import OrderCache
    with pytest.raises(ValueError):
        OrderCache(ttl_seconds=float('inf'))
    with pytest.raises(ValueError):
        OrderCache(max_size=float('nan'))
    cache = OrderCache()
    now = datetime.now()
    o1 = SimpleNamespace(order_id='O1', asset_type='stock_a', account_id='A1',
                         stock_code='600000', order_quantity=100, order_price=10.0,
                         order_type='buy', strategy_id='s', user_id='u',
                         order_status='pending', filled_quantity=0,
                         filled_price=None, metadata={}, update_time=now)
    assert cache.set(o1) is True
    o2 = SimpleNamespace(**{**o1.__dict__, 'order_price': 11.0,
                            'update_time': now + timedelta(seconds=10)})
    assert cache.update(o2) is True
    assert cache.get('O1', 'stock_a', 'A1').order_price == 11.0


def test_macro_validator_none():
    from data.data_loader import validate_macroeconomic_data
    r = validate_macroeconomic_data(None)
    assert r.is_valid is False


def test_explain_history_suffix_query():
    from contextlib import contextmanager
    from core.services.ai_explainability_service import AIExplainabilityService
    svc = object.__new__(AIExplainabilityService)
    captured = {}

    class _Conn:
        def execute(self, sql, params):
            captured['params'] = params
            return SimpleNamespace(fetchall=lambda: [{'id': 1}])

    @contextmanager
    def _get_conn(name):
        yield _Conn()
    svc._database_service = SimpleNamespace(get_connection=_get_conn)
    rows = svc.get_explanation_history('000001', days=30)
    assert rows == [{'id': 1}]
    # unique_id={result_id}_{stock_code}:须后缀匹配,不得前缀
    assert captured['params'][0].endswith('_000001')
    assert not captured['params'][0].startswith('000001')
