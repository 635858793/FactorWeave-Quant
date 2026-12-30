"""台账 L7/L8/L9/L10 回归: 冻结预留/费用单源/限额默认开/提交复检。"""
from types import SimpleNamespace
from unittest.mock import MagicMock
from core.trading.order_validator import OrderValidator
from core.trading.order_models import OrderRequest, OrderType, OrderCategory
from core.plugin_types import AssetType

def _validator():
    v = OrderValidator.__new__(OrderValidator)
    v.service_container = None; v.event_bus = None
    v._config = v._load_config()
    return v

def test_position_limit_default_on():
    assert _validator()._config['validate_order_value'] is True

def test_paper_unavailable_downgrade_live_reject():
    v = _validator()
    req = OrderRequest(strategy_id='s', asset_type=AssetType.STOCK_A,
        stock_code='600519', order_type=OrderType.BUY,
        order_category=OrderCategory.LIMIT, order_price=10, order_quantity=100,
        account_id='default')
    assert v._validate_order_value_limit(req).passed  # paper明示降级
    req.metadata = {'trading_mode': 'live'}
    assert not v._validate_order_value_limit(req).passed

def test_reserve_and_release_only_reserved():
    from core.trading.order_executor import OrderExecutor
    ex = OrderExecutor.__new__(OrderExecutor)
    mgr = MagicMock(); mgr.freeze_cash.return_value = True
    mgr.unfreeze_cash.return_value = True
    ex.service_container = MagicMock()
    ex.service_container.try_resolve.return_value = mgr
    ex._trading_mode = 'live'
    order = SimpleNamespace(order_type=OrderType.BUY, order_price=10.0,
        order_quantity=1000, account_id='a1', metadata={},
        filled_quantity=0, order_category=OrderCategory.LIMIT)
    assert ex._reserve_order_funds(order, SimpleNamespace(account_id='a1')) is None
    amt = order.metadata['reserved_amount']
    assert amt > 10000  # 含费用
    mgr.freeze_cash.assert_called_once()
    # 重复预留不双冻
    assert ex._reserve_order_funds(order, SimpleNamespace(account_id='a1')) is None
    assert mgr.freeze_cash.call_count == 1
    ex._release_reserved_funds(order, fraction=0.5)
    ex._release_reserved_funds(order, fraction=1.0)
    total_unfrozen = sum(c.args[1] for c in mgr.unfreeze_cash.call_args_list)
    assert abs(total_unfrozen - amt) < 1e-6
    # 无预留不解冻
    order2 = SimpleNamespace(order_type=OrderType.BUY, order_price=10.0,
        order_quantity=100, account_id='a1', metadata={}, filled_quantity=0,
        order_category=OrderCategory.LIMIT)
    ex._unfreeze_order_funds(order2)
    assert mgr.unfreeze_cash.call_count == 2
