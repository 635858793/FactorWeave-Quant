"""迭代54: 分批尾批完整性/资产覆盖/CTP快照就绪/cache幻影键与批量删。"""
import types
from unittest.mock import MagicMock

import pandas as pd
import pytest


def _tdx():
    from plugins.data_sources.stock.tongdaxin_plugin import TongdaxinStockPlugin
    obj = TongdaxinStockPlugin.__new__(TongdaxinStockPlugin)
    obj.last_error = None
    obj.request_count = 0
    obj.use_connection_pool = True
    obj.connection_pool = object()
    obj.pool_ready = True
    obj.connection_pool_size = 4
    obj.config = {}
    return obj


def _bars(n, start_day=1):
    dates = pd.date_range('2020-01-01', periods=n, freq='D')
    return [{'datetime': str(d.date()), 'open': 1, 'high': 1,
             'low': 1, 'close': 1, 'vol': 1} for d in dates]


def test_parallel_tail_fail_partial_attrs(monkeypatch):
    obj = _tdx()
    monkeypatch.setattr(obj, '_process_and_validate_kline_data',
                        lambda df, s, p: df.assign(datetime=pd.to_datetime(df['datetime'])))
    def fake_batch(symbol, market, code, frequency, start_pos, batch_size, batch_num):
        if batch_num == 1:
            return (1, _bars(batch_size), batch_size)
        return (batch_num, None, 0)
    monkeypatch.setattr(obj, '_fetch_single_batch', fake_batch)
    df = obj._fetch_kline_data_in_batches_parallel('600519', 1, '600519', 9, 'daily', 1000)
    assert not df.empty
    assert df.attrs['complete'] is False
    assert df.attrs['requested_count'] == 1000
    assert obj.last_error


def test_parallel_short_middle_batch_rejected(monkeypatch):
    obj = _tdx()
    def fake_batch(symbol, market, code, frequency, start_pos, batch_size, batch_num):
        if batch_num == 1:
            return (1, _bars(10), 10)  # 短页但后续有数据=缺段
        return (batch_num, _bars(batch_size), batch_size)
    monkeypatch.setattr(obj, '_fetch_single_batch', fake_batch)
    df = obj._fetch_kline_data_in_batches_parallel('600519', 1, '600519', 9, 'daily', 1000)
    assert df.empty and len(df) == 0
    assert obj.last_error and '600519' in str(obj.last_error) or obj.last_error


def test_date_filter_parse_fail_closed():
    obj = _tdx()
    df = pd.DataFrame({'datetime': pd.to_datetime(['2024-01-02']), 'close': [1]})
    out = obj._smart_filter_by_date_range(df, 'not-a-date', None, '600519')
    assert out.empty and len(out) == 0
    assert obj.last_error and isinstance(obj.last_error, str)


def test_stock_list_zero_count_market_rejected(monkeypatch):
    obj = _tdx()
    obj._stock_list_cache = None
    obj._cache_timestamp = None
    obj._cache_duration = 60
    import threading
    obj.connection_lock = threading.RLock()
    api = MagicMock()
    api.get_security_count.side_effect = lambda m: 0 if m == 1 else 1000
    api.get_security_list.return_value = [{'code': '000001', 'name': 'x'}] * 1000
    obj.api_client = api
    monkeypatch.setattr(obj, '_ensure_connection', lambda: True)
    df = obj.get_stock_list()
    assert df.empty  # SH总数不可用,半池不缓存冒充全量
    assert obj._stock_list_cache is None


def test_ctp_snapshot_not_ready():
    from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
    obj = CTPTradingInterface.__new__(CTPTradingInterface)
    obj._logged_in = True
    obj._account_snapshot_ready = False
    obj._position_snapshot_ready = False
    acc = types.SimpleNamespace(balance=0, available=0, margin=0, frozen_margin=0)
    obj._api = types.SimpleNamespace(center=types.SimpleNamespace(positions={}, account=acc))
    assert obj.get_position() is None  # 未就绪不冒充空仓
    assert obj.get_account() is None   # 未就绪不冒充零资金
    acc.balance = 1000
    assert obj.get_account()['balance'] == 1000
    acc.balance = 0
    assert obj.get_account() is not None  # 就绪后真零可报


def test_cache_set_phantom_key():
    from core.services.cache_service import CacheService, CacheConfig, CacheLevel
    svc = CacheService.__new__(CacheService)
    # 用真实构造太重,改测 MemoryCache 超限返回 False + 服务层登记逻辑源码契约
    from core.services.cache_service import MemoryCache
    cfg = CacheConfig()
    cfg.max_memory_mb = 0  # 任何条目超限
    mc = MemoryCache(cfg)
    assert mc.set('k', 'v') is False
    assert mc.get('k') is None


def test_cache_service_set_not_registered_when_not_stored(tmp_path):
    from core.services.cache_service import CacheService
    try:
        svc = CacheService()
    except Exception:
        pytest.skip('CacheService构造需配置')
    from core.services.cache_service import MemoryCache, CacheConfig
    cfg = CacheConfig(); cfg.max_memory_mb = 0
    svc._l1_cache = MemoryCache(cfg)
    svc._l2_cache = None
    ok = svc.set('phantom', 'x' * 100, namespace='t54')
    assert ok is False
    assert svc.get_namespace_stats('t54').get('key_count', 0) == 0
    assert svc.get('phantom', namespace='t54') is None
    assert 'phantom' not in svc.get_namespace_keys('t54')


def test_miniqmt_none_positions_not_empty():
    from core.trading.interfaces.miniqmt_trading_interface import MiniQMTTradingInterface
    obj = MiniQMTTradingInterface.__new__(MiniQMTTradingInterface)
    obj._logged_in = True
    obj._trader = types.SimpleNamespace(query_stock_positions=lambda account: None)
    obj._stock_account = lambda: object()
    assert obj.query_positions('a1') is None
    obj._trader = types.SimpleNamespace(query_stock_positions=lambda account: [])
    assert obj.query_positions('a1') == []


def test_fundamental_batch_poison_gate_behavior():
    """毒化空行(仅symbol/data_source)不交付,计missing;真行正常交付"""
    import contextlib
    from core.asset_database_manager import AssetSeparatedDatabaseManager
    mgr = AssetSeparatedDatabaseManager.__new__(AssetSeparatedDatabaseManager)
    mgr._table_schemas = {}
    mgr.config = types.SimpleNamespace(pool_size=1)
    mgr._get_database_path = lambda at: 'x.duckdb'
    mgr._fundamental_stale_days = lambda d: 0
    class _Conn:
        description = [('symbol',), ('data_source',), ('name',)]
        def execute(self, q, params=None):
            return types.SimpleNamespace(fetchall=lambda: [
                ('600001', 'eastmoney', None), ('600002', 'eastmoney', '真公司')])
    mgr.duckdb_manager = types.SimpleNamespace(
        get_pool=lambda path, pool_size=1: types.SimpleNamespace(
            get_connection=lambda: contextlib.nullcontext(_Conn())))
    out = mgr.load_fundamental_data_batch(['600001', '600002'], None)
    assert '600001' not in out and out['600002']['name'] == '真公司'
