"""迭代110回归:事件回执/CAS/批量身份/优化状态/依赖版本/禁用导入/
工厂移除/配置半应用/缓存串号/假活跃/负limit。行为级。"""
from types import SimpleNamespace

import pandas as pd
import pytest


def test_publish_deduplicated_not_success(monkeypatch):
    import core.strategy.events as ev
    bus = SimpleNamespace(publish=lambda e: {'published': False, 'deduplicated': True, 'handlers': 0, 'errors': 0})
    monkeypatch.setattr(ev, 'get_event_bus', lambda: bus)
    before = dict(ev._event_metrics)
    assert ev.publish_strategy_event(SimpleNamespace(strategy_id='s')) is False
    assert ev.last_publish_error and 'publish_failed' in ev.last_publish_error
    assert ev._event_metrics == before


def test_cas_clause_covers_metadata_tags():
    from core.trading.order_repository import OrderRepository
    cur = {'order_status': 'submitted', 'update_time': 't', 'stock_code': '600000',
           'user_id': 'u', 'account_id': 'a', 'strategy_id': 's', 'asset_type': 'stock_a',
           'order_type': 'buy', 'order_category': 'open', 'metadata': '{"reserved_released":1}',
           'tags': '[]', 'filled_price': 10.0, 'commission': 1.0,
           'order_price': 10.0, 'order_quantity': 100, 'filled_quantity': 0}
    clause, params = OrderRepository._cas_clause(cur)
    for f in ('metadata', 'tags', 'filled_price', 'commission'):
        assert f in clause
    assert '{"reserved_released":1}' in params


def test_same_order_identity_user_strategy():
    from core.trading.order_repository import OrderRepository
    a = SimpleNamespace(account_id='a', stock_code='600000', order_quantity=100,
                        order_price=10.0, user_id='u1', strategy_id='s1')
    b = SimpleNamespace(account_id='a', stock_code='600000', order_quantity=100,
                        order_price=10.0, user_id='u2', strategy_id='s1')
    assert OrderRepository._same_order_identity(a, b) is False
    b.user_id = 'u1'; b.strategy_id = 's2'
    assert OrderRepository._same_order_identity(a, b) is False


def test_parallel_success_status_completed():
    from backtest.backtest_optimizer import ParallelBacktestEngine
    eng = ParallelBacktestEngine(max_workers=1)
    df = pd.DataFrame({'close': [10.0] * 30, 'signal': [0]*30, 'volume':[1000]*30})
    out = eng.run_parallel_backtest({'600000': df}, lambda d, **k: d, [{}])
    assert list(out.values())[0]['status'] == 'completed'


def test_execution_order_checks_version():
    from core.strategy.strategy_dependency_manager import (
        StrategyDependencyManager, DependencyType)
    m = StrategyDependencyManager()
    m.register_strategy('dep', '1.0.0')
    m.add_dependency('main', 'dep', DependencyType.REQUIRED, '>=2.0.0')
    ok, order = m.get_execution_order(['main'])
    assert ok is False and order == []


def test_factory_remove_running_without_stop_refused():
    from core.strategy.strategy_factory import StrategyFactory
    f = StrategyFactory.__new__(StrategyFactory)
    import threading
    f._lock = threading.RLock()
    f._instances = {'x': SimpleNamespace(status='running')}
    from loguru import logger as _lg; f.logger=_lg
    assert f.remove_strategy('x') is False
    assert 'x' in f._instances


def test_downloader_set_config_atomic():
    from core.services.enhanced_duckdb_data_downloader import EnhancedDuckDBDataDownloader
    d = EnhancedDuckDBDataDownloader.__new__(EnhancedDuckDBDataDownloader)
    from concurrent.futures import ThreadPoolExecutor
    d.config = {'max_workers': 2}
    d.executor = ThreadPoolExecutor(max_workers=2)
    try:
        with pytest.raises(ValueError):
            d.set_config({'max_workers': 'bad', 'other': 1})
        assert d.config == {'max_workers': 2}
        assert d.executor.submit(lambda: 1).result() == 1  # 旧池未关
    finally:
        d.executor.shutdown(wait=True)


def test_okx_cache_keyed_by_inst_type():
    from plugins.data_sources.crypto.okx_plugin import OKXPlugin
    p = OKXPlugin.__new__(OKXPlugin)
    p.config = {'api_endpoints': {'instruments': '/x'}}
    p._instruments_info = {}; p._instruments_info_time = {}; p._instruments_info_ttl = 3600
    p.logger = SimpleNamespace(info=lambda *a, **k: None, error=lambda *a, **k: None)
    calls = []
    def _req(method, endpoint, params=None):
        calls.append(params['instType'])
        return {'code': '0', 'data': [{'instId': params['instType']}]}
    p._request = _req
    assert p.get_instruments_info('SPOT')['data'][0]['instId'] == 'SPOT'
    assert p.get_instruments_info('SWAP')['data'][0]['instId'] == 'SWAP'
    assert calls == ['SPOT', 'SWAP']


def test_binance_error_not_cached_first_return_isolated():
    from plugins.data_sources.crypto.binance_plugin import BinancePlugin
    p = BinancePlugin.__new__(BinancePlugin)
    p.config = {'api_endpoints': {'exchange_info': '/x'}}
    p._exchange_info = None; p._exchange_info_time = 0; p._exchange_info_ttl = 3600
    p.logger = SimpleNamespace(info=lambda *a, **k: None, error=lambda *a, **k: None)
    p._request = lambda m, e: {'code': -1000, 'msg': 'err'}
    assert p.get_exchange_info() == {} and p.last_error
    p._request = lambda m, e: {'symbols': [{'symbol': 'BTCUSDT'}]}
    out = p.get_exchange_info(force_refresh=True)
    out['symbols'].append({'symbol': 'HACK'})
    assert len(p.get_exchange_info()['symbols']) == 1


def test_market_service_live_reference_and_update_whitelist():
    from core.services.market_service import MarketService, StockInfo, MarketType, StockType
    import threading
    from collections import defaultdict
    s = MarketService.__new__(MarketService)
    s._stock_lock = threading.RLock(); s._stocks = {}; s._industry_stocks = defaultdict(set)
    s._market_metrics = SimpleNamespace(total_stocks=0, active_stocks=0, cache_hits=0, cache_misses=0)
    stock = StockInfo(symbol='600000', name='x', market=MarketType.SHANGHAI,
                      stock_type=StockType.STOCK, industry_code='010000')
    assert s.add_stock(stock)
    stock.name = 'hacked'
    got = s.get_stock_info('600000')
    assert got.name == 'x'
    got.name = 'hacked2'
    assert s.get_stock_info('600000').name == 'x'
    assert s.update_stock_info('600000', market='SZ') is False
    assert s.update_stock_info('600000', is_active='false') is True
    assert s.get_stock_info('600000').is_active is False
    assert s.search_stocks(limit=-1) == []


def test_asset_status_not_hardcoded_active():
    from core.services.asset_service import AssetService
    from core.plugin_types import AssetType
    s = AssetService.__new__(AssetService)
    out = s._standardize_asset_list(
        [{'symbol': '600000', 'name': 'x'}, {'symbol': '000001', 'status': 'suspended'}],
        AssetType.STOCK_A)
    assert out[0]['status'] == 'unknown'
    assert out[1]['status'] == 'suspended'


def test_negative_limit_no_tail_drop():
    import asyncio
    from core.services.tdx_server_discovery import TdxServerDiscoveryService
    d = TdxServerDiscoveryService.__new__(TdxServerDiscoveryService)
    async def _disc(include_online=True, test_connectivity=True):
        return [{'status': 'available', 'response_time': float(i)} for i in range(5)]
    d.discover_servers = _disc
    assert asyncio.run(d.get_fastest_servers(limit=-1)) == []
    assert len(asyncio.run(d.get_fastest_servers(limit=2))) == 2


def test_extension_reregister_metrics_not_inflated():
    from core.services.extension_service import ExtensionService, ExtensionPoint
    s = ExtensionService()
    pt = list(ExtensionPoint)[0]
    assert s.register_extension('e1', pt, lambda: 1)
    assert s.register_extension('e1', pt, lambda: 2)
    m = s.get_extension_metrics()
    total = m.get('total_extensions', m.get('total', None))
    if total is not None:
        assert total == 1
    exts = s.get_extensions(pt)
    exts[0].enabled = 'false'
    assert s.get_extensions(pt)[0].enabled is True
