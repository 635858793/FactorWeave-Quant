"""订单创建账号/策略字段与 fail-closed 回归 (1000轮2批次1 真断言改造)。

旧版零断言 return True/False, pytest 忽略返回值致假通过; 且未配账号时
create_order 按批次4 fail-closed 返回 None, 旧测试仍报通过。
现用 fake AccountManager + 内存 repository 隔离, 真断言字段与拒绝路径。
"""
from core.containers import ServiceContainer
from core.events import EventBus
from core.plugin_types import AssetType
from core.trading.account_manager import AccountManager
from core.trading.order_models import OrderCategory, OrderRequest, OrderType
from core.trading.order_service import OrderService


class _FakeAccount:
    def __init__(self, account_id):
        self.account_id = account_id


class _FakeAccountManager:
    def __init__(self, ids):
        self._ids = set(ids)

    def get_account(self, account_id):
        return _FakeAccount(account_id) if account_id in self._ids else None


class _MemRepo:
    def __init__(self):
        self.orders = {}
        self._n = 0

    def generate_order_id(self):
        self._n += 1
        return f"test-order-{self._n}"

    def save_order(self, order):
        self.orders[order.order_id] = order
        return True

    def get_order(self, order_id, **kw):
        return self.orders.get(order_id)

    def query_orders(self, query, raise_on_error=False):
        return [o for o in self.orders.values()
                if not query.account_id or o.account_id == query.account_id]


def _service(account_ids=("test_account",)):
    container = ServiceContainer()
    bus = EventBus(async_execution=False, deduplication_window=0.5,
                   enable_history=True)
    container.register(EventBus, bus)
    container.register(AccountManager, _FakeAccountManager(account_ids))
    svc = OrderService(container, bus)
    svc.repository = _MemRepo()
    return svc


def _request(**over):
    kw = dict(strategy_id="test_strategy", asset_type=AssetType.STOCK_A,
              stock_code="600000", order_type=OrderType.BUY,
              order_category=OrderCategory.LIMIT, order_price=10.50,
              order_quantity=100, user_id="test_user",
              account_id="test_account")
    kw.update(over)
    return OrderRequest(**kw)


def test_order_creation_with_valid_account():
    svc = _service()
    order = svc.create_order(_request())
    assert order is not None
    assert order.account_id == "test_account"
    assert order.strategy_id == "test_strategy"
    assert order.stock_code == "600000"
    assert order.order_price == 10.50
    assert order.order_quantity == 100
    assert svc.repository.get_order(order.order_id) is order


def test_order_creation_with_default_account_rejected():
    svc = _service()
    assert svc.create_order(_request(strategy_id="default",
                                     account_id="default")) is None
    assert svc.repository.orders == {}


def test_order_creation_unknown_account_rejected():
    svc = _service()
    assert svc.create_order(_request(account_id="ghost")) is None
    assert svc.repository.orders == {}


def test_order_integrity_validation():
    svc = _service()
    assert svc.create_order(_request(order_quantity=0)) is None
    assert svc.create_order(_request(order_price=-1)) is None
    assert svc.repository.orders == {}


def test_order_save_failure_returns_none():
    svc = _service()
    svc.repository.save_order = lambda order: False
    assert svc.create_order(_request()) is None
