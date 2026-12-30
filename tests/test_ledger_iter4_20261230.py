"""台账迭代4回归: B4无代码/is_st假设标注, G3样本标注, G10等权."""
import warnings

import numpy as np
import pandas as pd


def test_tradeability_arrays_warns_without_code_and_is_st():
    from backtest.backtest_optimizer import VectorizedBacktestEngine
    data = pd.DataFrame({'close': [10.0, 10.1], 'volume': [1000, 1000]})
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter('always')
        VectorizedBacktestEngine._tradeability_arrays(data, np.array([10.0, 10.1]))
    msgs = [str(x.message) for x in w]
    assert any('无股票代码' in m for m in msgs), msgs
    assert any('无is_st' in m for m in msgs), msgs


def test_tradeability_arrays_no_warn_with_code_and_is_st():
    from backtest.backtest_optimizer import VectorizedBacktestEngine
    data = pd.DataFrame({'close': [10.0, 10.1], 'volume': [1000, 1000],
                         'code': ['300001', '300001'],
                         'is_st': [False, False]})
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter('always')
        VectorizedBacktestEngine._tradeability_arrays(data, np.array([10.0, 10.1]))
    msgs = [str(x.message) for x in w]
    assert not any('无股票代码' in m or '无is_st' in m for m in msgs), msgs


def test_market_monitor_sample_scope_and_equal_weights_source():
    src = open('gui/widgets/intelligent_model_selection/market_monitor.py',
               encoding='utf-8').read()
    assert 'sample_scope' in src and '非全市场' in src
    src2 = open('gui/widgets/intelligent_model_selection/results_panel.py',
                encoding='utf-8').read()
    assert '基于历史性能的基础权重' not in src2
    assert '历史性能权重未接入' in src2


def test_template_group_writes_hold_lock():
    src = open('core/services/strategy_service.py', encoding='utf-8').read()
    # 六个写方法+两个读方法均持 _template_lock
    assert src.count("setdefault('_template_lock'") >= 8


def _executor_with_order(filled=0, qty=1000):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from core.trading.order_executor import OrderExecutor
    from core.trading.order_models import OrderStatus, OrderType
    from core.plugin_types import AssetType
    ex = OrderExecutor.__new__(OrderExecutor)
    order = SimpleNamespace(
        order_id='o1', stock_code='600519', order_type=OrderType.BUY,
        order_quantity=qty, filled_quantity=filled, filled_price=0.0,
        commission=0.0, order_status=OrderStatus.SUBMITTED,
        metadata={'exchange_order_id': '123'}, asset_type=AssetType.STOCK_A,
        update_time=None, account_id='a1')
    order.can_transition_to = lambda ns: True
    ex.repository = MagicMock()
    ex.repository.get_order.return_value = order
    ex.repository.get_order_fills.return_value = []
    ex.repository.update_order.return_value = True
    ex.repository.save_order_fill.return_value = True
    ex.event_bus = MagicMock()
    ex._resolve_account_for_order = lambda o: None
    return ex, order


def _iface(cum, avg, status='filled'):
    from unittest.mock import MagicMock
    from core.trading.trading_types import ExecutionResult, ExecutionStatus
    iface = MagicMock()
    iface.query_order_status.return_value = ExecutionResult(
        order_id='o1', status=ExecutionStatus.SUCCESS, message='ok',
        details={'order_status': status, 'filled_quantity': cum,
                 'avg_price': avg})
    return iface


def test_query_filled_reconciles_and_idempotent():
    from core.trading.order_models import OrderStatus
    ex, order = _executor_with_order()
    ex.trading_interface = _iface(1000, 10.0)
    ex.query_order_status('o1')
    assert order.filled_quantity == 1000
    assert order.order_status == OrderStatus.FILLED
    assert ex.repository.save_order_fill.call_count == 1
    # 重复查单 delta=0 不重复记账
    ex.query_order_status('o1')
    assert ex.repository.save_order_fill.call_count == 1
    assert order.filled_quantity == 1000


def test_query_partial_increment_only():
    ex, order = _executor_with_order()
    ex.trading_interface = _iface(400, 10.0, 'partially_filled')
    ex.query_order_status('o1')
    assert order.filled_quantity == 400
    ex.trading_interface = _iface(700, 10.3, 'partially_filled')
    ex.query_order_status('o1')
    assert order.filled_quantity == 700
    assert ex.repository.save_order_fill.call_count == 2


def test_query_filled_without_price_not_terminal():
    from core.trading.order_models import OrderStatus
    ex, order = _executor_with_order()
    ex.trading_interface = _iface(1000, None)
    ex.query_order_status('o1')
    assert order.filled_quantity == 0
    assert order.order_status != OrderStatus.FILLED
    assert order.metadata.get('reconcile_pending')


def test_pending_exposures_remainder_and_sell_excluded():
    from types import SimpleNamespace
    from core.trading.order_models import OrderStatus, OrderType
    ex, _ = _executor_with_order()
    mk = lambda st, ot, q, f: SimpleNamespace(
        order_status=st, order_type=ot, order_quantity=q,
        filled_quantity=f, order_price=10.0, stock_code='600519')
    ex.repository.get_active_orders.return_value = [
        mk(OrderStatus.PARTIALLY_FILLED, OrderType.BUY, 1000, 400),
        mk(OrderStatus.SUBMITTED, OrderType.SELL, 1000, 0),
        mk(OrderStatus.PENDING, OrderType.BUY, 1000, 0)]
    out = ex._pending_exposures('a1')
    assert out == [{'stock_code': '600519', 'value': 6000.0}]


def test_deep_learning_label_encoding_not_collapsed():
    src = open('models/deep_learning.py', encoding='utf-8').read()
    assert 'y_train_encoded[y_train_encoded == -1] = 0' not in src
    assert '_label_map = {-1: 0, 0: 1, 1: 2}' in src
    assert '非独立测试' in src
