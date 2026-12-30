"""订单数据库命名/查询真测试: 假DB捕获池名与参数, 不写真实库。"""
from datetime import datetime

from core.plugin_types import AssetType
from core.trading.order_models import Order, OrderType, OrderCategory, OrderStatus, OrderQuery
from core.trading.order_repository import OrderRepository
from core.events import EventBus


class _FakeDB:
    def __init__(self):
        self.calls = []

    def execute_query(self, sql, params=None, pool_name=None):
        self.calls.append(('exec', pool_name, params))
        return True

    def fetch_all(self, sql, params=None, pool_name=None):
        self.calls.append(('fetch', pool_name, params))
        return []


class _Container:
    def __init__(self, db):
        self._db = db

    def resolve(self, cls):
        return self._db


def _repo():
    db = _FakeDB()
    return OrderRepository(_Container(db), EventBus()), db


def _order(repo, asset_type, code):
    return Order(
        order_id=repo.generate_order_id(), strategy_id="test_strategy",
        asset_type=asset_type, stock_code=code, order_type=OrderType.BUY,
        order_category=OrderCategory.LIMIT, order_price=10.0, order_quantity=100,
        order_status=OrderStatus.PENDING, create_time=datetime.now(),
        update_time=datetime.now(), user_id="test_user", account_id="test_account")


def test_order_database_naming():
    repo, db = _repo()
    cases = [(AssetType.STOCK_A, "000001"), (AssetType.FUTURES, "IF2403")]
    pools = []
    for asset_type, code in cases:
        order = _order(repo, asset_type, code)
        assert repo.save_order(order) is True
        pools.append(repo._get_database_pool_name(asset_type))
    # 池名按资产类型分离且与实际写入池一致
    assert pools == ["stock_a_orders", "futures_orders"]
    assert [c[1] for c in db.calls if c[0] == 'exec'] == pools


def test_order_query():
    repo, db = _repo()
    orders = repo.query_orders(OrderQuery(asset_type=AssetType.STOCK_A))
    assert orders == []
    fetch = [c for c in db.calls if c[0] == 'fetch']
    assert len(fetch) == 1
    assert fetch[0][1] == "stock_a_orders"
    assert AssetType.STOCK_A.value in fetch[0][2]

    # DB故障: 默认返回空(展示路径), raise_on_error必须抛(风控路径不fail-open)
    class _BoomDB(_FakeDB):
        def fetch_all(self, sql, params=None, pool_name=None):
            raise RuntimeError("db down")
    repo2 = OrderRepository(_Container(_BoomDB()), EventBus())
    assert repo2.query_orders(OrderQuery(asset_type=AssetType.STOCK_A)) == []
    try:
        repo2.query_orders(OrderQuery(asset_type=AssetType.STOCK_A), raise_on_error=True)
        raise AssertionError("raise_on_error未抛错")
    except RuntimeError:
        pass
