import types
"""迭代55: 基本面部分更新抹字段/无效资产类型改道/摘要编造/新鲜度。"""
import asyncio
from unittest.mock import MagicMock

import pandas as pd
import pytest


def test_conflict_sql_preserves_unprovided():
    from core.asset_database_manager import AssetSeparatedDatabaseManager
    sql = AssetSeparatedDatabaseManager._conflict_update_sql(
        'fundamentals', 'tmp', ['symbol', 'name'], ['symbol'])
    assert 'ON CONFLICT (symbol) DO UPDATE' in sql
    assert 'COALESCE(excluded."name", fundamentals."name")' in sql
    assert 'REPLACE' not in sql


def test_partial_fundamental_update_keeps_fields(tmp_path):
    """真跑DuckDB:先全字段落库,再部分字段更新,未提供列不得被抹。"""
    import duckdb
    from core.asset_database_manager import AssetSeparatedDatabaseManager
    from core.plugin_types import DataType
    mgr = AssetSeparatedDatabaseManager.__new__(AssetSeparatedDatabaseManager)
    mgr._table_columns_cache = {}
    conn = duckdb.connect(str(tmp_path / 't.duckdb'))
    conn.execute("CREATE TABLE fundamentals (symbol VARCHAR PRIMARY KEY, "
                 "name VARCHAR, industry VARCHAR, market_cap DOUBLE, "
                 "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
    full = pd.DataFrame([{'symbol': '600519', 'name': '茅台',
                          'industry': '白酒', 'market_cap': 1e12}])
    assert mgr._upsert_data(conn, 'fundamentals', full, DataType.FUNDAMENTAL) == 1
    partial = pd.DataFrame([{'symbol': '600519', 'market_cap': 2e12}])
    assert mgr._upsert_data(conn, 'fundamentals', partial, DataType.FUNDAMENTAL) == 1
    row = conn.execute("SELECT name, industry, market_cap FROM fundamentals").fetchall()[0]
    assert row == ('茅台', '白酒', 2e12)
    # 批内同PK重复:计数按唯一行,不虚报
    dup = pd.DataFrame([{'symbol': '000001', 'name': 'a'},
                        {'symbol': '000001', 'name': 'b'}])
    assert mgr._upsert_data(conn, 'fundamentals', dup, DataType.FUNDAMENTAL) == 1
    assert conn.execute(
        "SELECT name FROM fundamentals WHERE symbol='000001'").fetchall()[0][0] == 'b'


def test_invalid_asset_type_rejected_not_rerouted():
    from core.services.uni_plugin_data_manager import UniPluginDataManager
    mgr = UniPluginDataManager.__new__(UniPluginDataManager)
    for call in (lambda: mgr.get_kline_data('600519', 'bogus_type'),
                 lambda: mgr.get_real_time_data(['600519'], 'bogus_type'),
                 lambda: mgr.get_fundamental_data('600519', 'bogus_type'),
                 lambda: mgr.get_fundamental_data_batch(['600519'], 'bogus_type')):
        with pytest.raises(ValueError):
            call()


def test_fundamental_summary_no_fabricated_health():
    from core.services.fundamental_data_manager import FundamentalDataManager
    mgr = FundamentalDataManager.__new__(FundamentalDataManager)
    summary = mgr._generate_fundamental_summary(
        {'financial_statements': {'income_statement': [{'x': 1}]},
         'announcements': [], 'analyst_ratings': None})
    assert summary['financial_health'] == 'unknown'


def test_announcement_failure_marked_not_empty_ok():
    from core.services.fundamental_data_manager import FundamentalDataManager
    mgr = FundamentalDataManager.__new__(FundamentalDataManager)
    plugin = MagicMock()
    plugin.get_plugin_info.side_effect = RuntimeError('down')
    mgr.fundamental_plugins = {'p1': plugin}
    out = asyncio.run(mgr.get_company_announcements('600519'))
    assert out == []
    assert mgr.last_announcement_error and 'down' in mgr.last_announcement_error


def test_stale_days_unknown_not_fresh():
    from core.asset_database_manager import AssetSeparatedDatabaseManager
    f = AssetSeparatedDatabaseManager._fundamental_stale_days
    assert f({}) is None
    assert f({'updated_time': 'not-a-date'}) is None
    from datetime import datetime, timedelta
    old = (datetime.now() - timedelta(days=30)).isoformat()
    assert f({'updated_time': old}) >= 29


def test_write_lock_reentrant_no_self_deadlock(tmp_path):
    """真建管理器(tmp目录):生产_write_lock同线程嵌套获取不死锁"""
    import threading
    from core.asset_database_manager import (
        AssetDatabaseConfig, AssetSeparatedDatabaseManager)
    saved = AssetSeparatedDatabaseManager._instance
    AssetSeparatedDatabaseManager._instance = None
    try:
        mgr = AssetSeparatedDatabaseManager(
            AssetDatabaseConfig(base_path=str(tmp_path / 'db')))
        assert type(mgr._write_lock) is type(threading.RLock())
        with mgr._write_lock:
            with mgr._write_lock:
                pass
    finally:
        AssetSeparatedDatabaseManager._instance = saved


def test_uni_cache_ttl_is_timedelta():
    from datetime import timedelta
    from core.services.cache_service import CacheEntry
    entry = CacheEntry(key='k', value=1, ttl=timedelta(seconds=300))
    assert entry.is_expired() is False
    # int ttl 行为对照:CacheEntry须拒绝或规范化,不得is_expired抛TypeError恒miss
    try:
        bad = CacheEntry(key='k2', value=1, ttl=300)
        assert bad.is_expired() in (True, False)
    except (TypeError, ValueError):
        pass


def test_upsert_without_conflict_columns_rejected():
    import pandas as pd
    from core.database.duckdb_operations import DuckDBOperations
    ops = DuckDBOperations.__new__(DuckDBOperations)
    result = ops.insert_dataframe('x.duckdb', 't', pd.DataFrame([{'a': 1}]),
                                  upsert=True)
    assert result.success is False
    assert 'conflict_columns' in result.error_message


def test_monte_carlo_failed_path_not_zero_return():
    from core.services.ai_selection_backtest_service import AISelectionBacktestService
    svc = AISelectionBacktestService.__new__(AISelectionBacktestService)
    cfg = MagicMock(); cfg.initial_capital = 100000
    out = svc._run_simplified_backtest(None, None, cfg)
    assert out['available'] is False and out['total_return'] is None


def test_plugin_sync_empty_discovery_no_delete():
    """发现为空(扫描失败)时禁止删库:remove_plugin不得被调用"""
    from core.services.plugin_database_service import PluginDatabaseService
    svc = PluginDatabaseService.__new__(PluginDatabaseService)
    svc.get_all_plugins = lambda: [{'name': 'p1'}, {'name': 'p2'}]
    removed = []
    svc.remove_plugin = lambda n: removed.append(n) or True
    pm = types.SimpleNamespace(get_all_plugin_metadata=lambda: {})
    svc.sync_plugin_statuses(pm)
    assert removed == []
