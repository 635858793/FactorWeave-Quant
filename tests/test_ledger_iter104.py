"""迭代104回归: 查单串号/改单TOCTOU/账户合并/结算待重试/回测pending/
功能开关往返/节点禁用复活/缓存假开关/完整度分母。"""
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock


def test_feature_config_roundtrip(tmp_path):
    from core.services.feature_control_service import (
        FeatureControlService, FeatureStatus)
    p = str(tmp_path / 'feat.json')
    svc = FeatureControlService(p)
    svc.available_dependencies = {'event_bus', 'data_provider'}
    assert svc.disable_feature('bettafish') is True
    data = json.loads(open(p, encoding='utf-8').read())
    assert data['bettafish']['status'] == 'disabled'
    svc2 = FeatureControlService(p)
    assert svc2.features['bettafish'].status == FeatureStatus.DISABLED


def test_node_config_false_not_revived(tmp_path):
    from distributed_node.node_config import NodeConfig
    p = tmp_path / 'node.json'
    p.write_text(json.dumps({'auto_register': 'false', 'typo_field': 1}))
    cfg = NodeConfig.load_from_file(str(p))
    assert cfg.auto_register is False
    assert cfg.config_unknown_fields == ['typo_field']
    p.write_text('{broken')
    cfg2 = NodeConfig.load_from_file(str(p))
    assert cfg2.auto_register is False
    assert cfg2.config_load_error


def test_query_explicit_account_no_default_fallback():
    from core.trading.order_executor import OrderExecutor
    from core.trading.trading_types import ExecutionStatus
    ex = OrderExecutor.__new__(OrderExecutor)
    order = SimpleNamespace(order_id='o1', account_id='acct-A',
                            metadata={}, filled_quantity=0)
    ex.repository = MagicMock()
    ex.repository.get_order.return_value = order
    ex.trading_interface = MagicMock()  # 他人默认接口
    ex._resolve_account_for_order = lambda o: None
    r = ex.query_order_status('o1')
    assert r.status == ExecutionStatus.FAILED
    assert r.error_code == 'NO_ACCOUNT_INTERFACE'
    ex.trading_interface.query_order_status.assert_not_called()


def test_set_trading_mode_string_false():
    from core.trading.order_executor import OrderExecutor
    ex = OrderExecutor.__new__(OrderExecutor)
    ex.set_trading_mode('backtest', enable_risk_control='false')
    assert ex._risk_control_enabled is False
    ex.set_trading_mode('backtest', enable_risk_control='garbage')
    assert ex._risk_control_enabled is True  # 非法fail-closed


def test_modify_deducts_filled_during_cancel():
    from core.trading.order_service import OrderService
    from core.trading.order_models import OrderStatus
    from core.trading.trading_types import ExecutionResult, ExecutionStatus
    svc = OrderService.__new__(OrderService)
    svc.last_modify_result = None
    import threading
    svc._order_locks = {}
    svc._lock_manager_lock = threading.Lock()
    order = SimpleNamespace(
        order_id='o1', is_completed=False, order_status=OrderStatus.SUBMITTED,
        order_price=10.0, order_quantity=1000, filled_quantity=0,
        strategy_id='s', asset_type=SimpleNamespace(value='stock_a'),
        stock_code='000001', order_type=SimpleNamespace(value='buy'),
        order_category=SimpleNamespace(value='limit'), stop_price=None,
        user_id='u', account_id='a', tags=[], metadata={},
        contract_multiplier=1, margin_ratio=0, strike_price=None,
        expiry_date=None, option_type=None)
    fresh = SimpleNamespace(**{**order.__dict__, 'filled_quantity': 400})
    svc.repository = MagicMock()
    svc.repository.get_order.side_effect = [order, fresh]
    svc.cancel_order = lambda oid: ExecutionResult(
        order_id=oid, status=ExecutionStatus.SUCCESS, message='ok',
        details={'operation': 'cancel', 'cancel_confirmed': True})  # iter214
    captured = {}

    def fake_create(req):
        captured['qty'] = req.order_quantity
        return SimpleNamespace(order_id='o2')
    svc.create_order = fake_create
    svc.submit_order = lambda oid: ExecutionResult(
        order_id=oid, status=ExecutionStatus.SUCCESS, message='ok',
        exchange_order_id='EX2', details={'operation': 'submit'})  # iter214
    r = svc.modify_order_detailed('o1', new_quantity=1000)
    assert r['success'] is True
    assert captured['qty'] == 600  # 扣撤单期间成交400,不全量重报


def test_update_account_preserves_frozen():
    from core.trading.account_manager import AccountManager
    mgr = AccountManager.__new__(AccountManager)
    import threading, copy
    mgr._account_lock = threading.RLock()
    cur = SimpleNamespace(account_id='a', account_name='old', status='active',
                          available_balance=500.0, frozen_balance=500.0,
                          market_value=0.0, total_assets=1000.0,
                          profit_loss=0.0, profit_loss_ratio=0.0,
                          metadata={'is_simulated': True}, user_id='owner',
                          create_time=datetime(2026, 1, 1), trading_day='',
                          margin_ratio=0.0, maintenance_margin=0.0)
    mgr._accounts = {'a': copy.deepcopy(cur)}
    saved = {}
    mgr._save_account_safe = lambda acc: saved.update(acc=copy.deepcopy(acc)) or True
    mgr._publish_safe = lambda *a, **k: None
    stale = copy.deepcopy(cur)
    stale.account_name = 'new'
    stale.available_balance = 1000.0  # 陈旧快照:冻结前
    stale.frozen_balance = 0.0
    stale.metadata = {}
    stale.user_id = 'system'
    # iter210:余额与现值不同显式拒绝(不再静默忽略返True假成功),不落库
    assert mgr.update_account(stale) is False
    assert 'acc' not in saved
    assert mgr._accounts['a'].frozen_balance == 500.0
    assert mgr._accounts['a'].available_balance == 500.0
    # 同余额只改配置字段放行,metadata/user_id仍保留现值
    ok = copy.deepcopy(cur)
    ok.account_name = 'new'
    ok.metadata = {}
    ok.user_id = 'system'
    assert mgr.update_account(ok) is True
    assert saved['acc'].metadata == {'is_simulated': True}
    assert saved['acc'].user_id == 'owner'
    assert saved['acc'].account_name == 'new'


def test_completeness_denominator():
    from core.services.ai_selection_risk_control_service import (
        AISelectionRiskControlService)
    svc = AISelectionRiskControlService.__new__(AISelectionRiskControlService)
    svc._database_service = object()
    stocks = [f'00000{i}' for i in range(10)]
    svc._rows = lambda q, params: [(s, 1, 1, 1, 1, 1) for s in stocks]
    assert svc._check_fundamental_data_completeness(stocks) == 1.0
    assert svc._check_technical_data_completeness(stocks) == 1.0
    svc._rows = lambda q, params: [(stocks[0], 1, 1, 1, 1, 1)]
    assert abs(svc._check_fundamental_data_completeness(stocks) - 0.1) < 1e-9


def test_adj_vwap_failed_close_no_zero_position():
    from strategies.adj_vwap_strategies import _apply_position
    from core.strategy_extensions import TradeAction
    plugin = SimpleNamespace(positions={}, _applied_trade_ids=[])
    tr = SimpleNamespace(status='filled', price=10.0, quantity=100,
                         trade_id='t1', symbol='000001',
                         action=TradeAction.CLOSE_LONG,
                         timestamp=datetime.now())
    try:
        _apply_position(plugin, tr)
        raise AssertionError('should raise')
    except ValueError:
        pass
    assert '000001' not in plugin.positions


def test_distributed_tombstone_bounded_and_reuse():
    from distributed_node.task_executor import TaskExecutor, TaskResult, TaskStatus
    ex = TaskExecutor.__new__(TaskExecutor)
    ex.completed_tasks = {}
    ex._cancel_requested = {}
    for i in range(10005):
        ex._remember_cancel(f't{i}')
    assert len(ex._cancel_requested) == 10000
    assert 't0' not in ex._cancel_requested
    for i in range(1005):
        ex._store_completed(f'c{i}', TaskResult(
            task_id=f'c{i}', status=TaskStatus.COMPLETED))
    assert len(ex.completed_tasks) == 1000


def test_udm_cache_disabled_gate():
    from core.services.unified_data_manager import UnifiedDataManager
    mgr = UnifiedDataManager.__new__(UnifiedDataManager)
    mgr.cache_enabled = False
    mgr.multi_cache = MagicMock()
    mgr.cache_manager = MagicMock()
    mgr._stats = {}
    assert mgr._get_cached_data('k') is None
    mgr.multi_cache.get.assert_not_called()
    mgr._cache_data('k', MagicMock(empty=False, attrs={}))
    mgr.multi_cache.set.assert_not_called()


def test_panel_pending_age_not_reset():
    # 买信号被量门挡30bar后恢复:pending已过期(>20)不得成交;
    # age每重试重置的旧bug会在恢复bar按陈旧意图成交
    import numpy as np
    from backtest.panel_engine import run_panel_backtest
    n = 40
    prices = np.full((n, 1), 10.0)
    signals = np.zeros((n, 1)); signals[0, 0] = 1.0
    volume = np.zeros((n, 1)); volume[35:, 0] = 100000.0
    out = run_panel_backtest(['000001'], prices, prices, signals,
                             volume=volume, initial_capital=100000.0)
    assert out.trade_count[0] == 0
    assert out.positions[-1, 0] == 0
