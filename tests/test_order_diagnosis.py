"""订单诊断回归 (1000轮2批次1 真断言改造, 隔离不连真实全局容器/DB)。"""
from datetime import datetime

from core.containers import ServiceContainer
from core.events import EventBus
from core.plugin_types import AssetType
from core.trading.account_manager import AccountManager
from core.trading.order_models import (Order, OrderCategory, OrderRequest,
                                       OrderStatus, OrderType)
from core.trading.order_service import OrderService
from tests.test_order_fix import _FakeAccountManager, _MemRepo, _request, _service


def test_order_service_creation():
    svc = _service()
    assert svc.validator is not None
    assert svc.repository is not None


def test_order_request_validation():
    assert _request().validate()
    assert not _request(order_quantity=0).validate()
    assert not _request(stock_code="").validate()


def test_order_creation():
    svc = _service()
    order = svc.create_order(_request())
    assert order is not None and order.order_status == OrderStatus.PENDING


def test_order_repository_roundtrip():
    repo = _MemRepo()
    order = Order(
        order_id=repo.generate_order_id(), strategy_id="s1",
        asset_type=AssetType.STOCK_A, stock_code="600000",
        order_type=OrderType.BUY, order_category=OrderCategory.LIMIT,
        order_price=10.5, order_quantity=100,
        order_status=OrderStatus.PENDING, create_time=datetime.now(),
        update_time=datetime.now(), user_id="test_user",
        account_id="test_account")
    assert repo.save_order(order)
    got = repo.get_order(order.order_id)
    assert got is order and got.asset_type == AssetType.STOCK_A


def test_no_account_manager_fail_closed():
    container = ServiceContainer()
    bus = EventBus(async_execution=False)
    container.register(EventBus, bus)
    svc = OrderService(container, bus)
    svc.repository = _MemRepo()
    assert svc.create_order(_request()) is None
