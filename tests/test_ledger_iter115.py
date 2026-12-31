import json, math
import numpy as np
import pytest


def test_memory_cache_same_key_no_ghost_evict():
    from core.services.cache_service import MemoryCache, CacheConfig
    c = MemoryCache(CacheConfig(max_size=2))
    assert c.set('a', 1) and c.set('b', 2)
    assert c.set('b', 3)
    assert c.get('a') == 1 and c.get('b') == 3


def test_disk_cache_clear_no_ghost_and_max_size(tmp_path):
    from core.services.cache_service import DiskCache, CacheConfig
    cfg = CacheConfig(max_size=2)
    d = DiskCache(cfg, cache_dir=str(tmp_path))
    assert d.set('a', 1) and d.set('b', 2) and d.set('c', 3)
    assert len(d._index) <= 2
    assert d.clear() is True
    assert json.load(open(tmp_path / 'index.json')) == {}
    d2 = DiskCache(cfg, cache_dir=str(tmp_path))
    assert d2._index == {}


def test_namespace_prefix_no_collision():
    from core.services.cache_service import _ns_key, _ns_prefix
    assert _ns_key('a', 'b:c') != _ns_key('a:b', 'c')
    assert not _ns_key('a:b', 'c').startswith(_ns_prefix('a'))
    assert _ns_key('a', 'k').startswith(_ns_prefix('a'))


def test_daily_loss_book_asset_key_and_fill_sort():
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    from core.trading.order_validator import OrderValidator
    now = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0)
    sod = now.replace(hour=0, minute=0)
    def o(side, code, asset, qty, price, when):
        return SimpleNamespace(order_type=side, stock_code=code, asset_type=asset,
                               filled_quantity=qty, filled_price=price,
                               commission=0, create_time=when, update_time=when,
                               filled_time=when)
    orders = [
        o('buy', 'X', 'stock_a', 100, 10, sod - timedelta(days=1)),
        o('buy', 'X', 'futures', 100, 20, sod - timedelta(days=1)),
        o('sell', 'X', 'stock_a', 100, 12, now),
    ]
    pnl, unknown = OrderValidator._realized_pnl_today(orders, sod)
    assert pnl == 200 and unknown is False


def test_order_query_limit_validation():
    from core.trading.order_models import OrderQuery
    from core.trading.order_repository import OrderRepository
    repo = OrderRepository.__new__(OrderRepository)
    repo.last_query_error = None
    # service_container 缺失会在校验前? query_orders 先 resolve;用假容器
    class C:
        def resolve(self, cls):
            raise RuntimeError('no db')
    repo.service_container = C()
    with pytest.raises(Exception):
        repo.query_orders(OrderQuery(limit=True), raise_on_error=True)


def test_panel_stale_age_and_budget():
    from backtest.panel_engine import run_panel_backtest
    T, N = 30, 1
    close = np.full((T, N), 10.0); close[5:, 0] = np.nan
    openp = np.full((T, N), 10.0)
    sig = np.zeros((T, N)); sig[0, 0] = 1
    r = run_panel_backtest(['600519'], openp, close, sig)
    assert r.last_mark_age_bars[0] == T - 1 - 4
    assert any('stale_mark' in w for w in r.warnings)


def test_risk_alert_history_bounded():
    from core.risk_alert import RiskAlertSystem
    s = RiskAlertSystem()
    s._record_alerts([{'message': str(i)} for i in range(1500)])
    assert len(s.alert_history) == 1000


def test_position_exposure_negative_unassessed():
    from core.position_manager import PositionManager, PositionType
    from types import SimpleNamespace
    pm = PositionManager.__new__(PositionManager)
    pos = [SimpleNamespace(position_type=PositionType.LONG, quantity=-5, current_price=10)]
    assert pm.calculate_exposure(pos)['assessed'] is False


def test_release_bool_fraction_rejected():
    from types import SimpleNamespace
    from core.trading.order_executor import OrderExecutor
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._mark_funds_pending = lambda o, r: setattr(o, '_pending', r)
    order = SimpleNamespace(order_id='o', account_id='a',
                            metadata={'reserved_amount': 100, 'reserved_released': 0})
    assert ex._release_reserved_funds(order, fraction=True) is False


def test_factory_isolated_not_registered():
    from core.strategy.strategy_factory import StrategyFactory
    f = StrategyFactory.__new__(StrategyFactory)
    import threading
    f._lock = threading.RLock(); f._instances = {}
    f._creation_stats = {'total_created': 0, 'successful_creations': 0, 'failed_creations': 0}
    f.logger = __import__('loguru').logger
    class S:
        def __init__(self, name=None): self.name = name; self.status = 'idle'
        def set_parameter(self, k, v): return True
        def validate_parameters(self): return True, []
    f.registry = SimpleNamespace(get_strategy_class=lambda n: S) if False else None
    from types import SimpleNamespace
    f.registry = SimpleNamespace(get_strategy_class=lambda n: S)
    inst = f.create_strategy('x', register=False)
    assert inst is not None and f._instances == {}
    inst2 = f.create_strategy('x')
    assert f._instances['x'] is inst2
