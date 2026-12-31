import sqlite3, types
import pandas as pd
import numpy as np

def test_generic_quality_all_nan_not_passing():
    from core.risk.data_quality_monitor import DataQualityMonitor
    m = DataQualityMonitor.__new__(DataQualityMonitor)
    df = pd.DataFrame({'a': [np.nan], 'b': [np.nan]})
    assert m._assess_generic_accuracy(df) == 0.0
    assert m._assess_validity(df, 'generic') == 0.0

def test_eastmoney_unknown_period_rejected():
    from plugins.data_sources.stock.eastmoney_plugin import EastMoneyStockPlugin
    p = EastMoneyStockPlugin.__new__(EastMoneyStockPlugin)
    import logging
    p.logger = types.SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None, error=lambda *a, **k: None)
    p.request_count = 0
    p._normalize_stock_code = lambda s: s
    out = p.get_kline_data('600519', period='3min')
    assert out.empty and out.attrs.get('error') == 'unknown_period'
    out2 = p.get_kdata('600519', freq='fortnightly')
    assert out2.empty and out2.attrs.get('error') == 'unknown_period'

def test_baostock_empty_marked():
    from plugins.data_sources.stock.baostock_plugin import _empty_marked
    d = _empty_marked()
    assert d.empty and d.attrs.get('error') and d.attrs.get('degraded')

def test_future_fundamental_rejected_by_validator():
    from data.data_loader import validate_fundamental_data
    df = pd.DataFrame([{'revenue': 1, 'net_income': 1, 'assets': 10,
                        'liabilities': 1, 'report_period': '2999-01-01'}])
    r = validate_fundamental_data(df)
    assert not r.is_valid

def test_db_execute_row_cap():
    from core.services.database_service import DatabaseConnection, DatabaseType
    conn = DatabaseConnection.__new__(DatabaseConnection)
    conn.db_type = DatabaseType.SQLITE
    conn.connection = sqlite3.connect(':memory:')
    conn.last_used = None; conn.query_count = 0
    conn.connection.execute("CREATE TABLE t(x)")
    conn.connection.executemany("INSERT INTO t VALUES(?)", [(i,) for i in range(10)])
    assert len(conn.execute("SELECT x FROM t", max_rows=20)) == 10
    try:
        conn.execute("SELECT x FROM t", max_rows=5)
        raise AssertionError('should raise')
    except ValueError:
        pass

def test_account_row_version_cas_same_timestamp():
    # 同update_time并发:旧version快照整行覆盖须零行冲突
    from core.trading.account_repository import AccountRepository
    repo = AccountRepository.__new__(AccountRepository)
    db = sqlite3.connect(':memory:'); db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE fund_infos(account_id TEXT PRIMARY KEY, total_balance REAL, update_time TEXT)")
    db.execute("INSERT INTO fund_infos VALUES('a', 100, '2026-01-01')")
    class FakeDB:
        def execute_query(self, sql, data, pool_name=None):
            cur = db.execute(sql, data); db.commit(); return cur.rowcount
    fake = FakeDB()
    cols = ['account_id', 'total_balance', 'update_time']
    data = {'account_id': 'a', 'total_balance': 200, 'update_time': '2026-01-01'}
    # 先迁移+首写(version 0->1)
    assert repo._upsert_cas(fake, 'fund_infos', 'account_id', cols, data,
                            {'row_version': 0}) == 1
    # 旧快照同时间戳再写(version仍0)须冲突零行
    data2 = dict(data, total_balance=999)
    assert repo._upsert_cas(fake, 'fund_infos', 'account_id', cols, data2,
                            {'row_version': 0}) == 0
    assert db.execute("SELECT total_balance FROM fund_infos").fetchone()[0] == 200

def test_anomaly_records_not_live_reference():
    from core.ai.data_anomaly_detector import DataAnomalyDetector
    d = DataAnomalyDetector.__new__(DataAnomalyDetector)
    rec = types.SimpleNamespace(anomaly_id='a1', severity='low',
                                detection_time=__import__('datetime').datetime.now(),
                                is_resolved=False, tags=['x'])
    d.anomaly_records = {'a1': rec}
    out = d.get_recent_anomalies()
    out[0].tags.append('y')
    assert rec.tags == ['x']

def test_asset_fallback_empty_marked():
    from core.services.asset_fallback_loader import _empty_assets
    d = _empty_assets()
    assert d.empty and d.attrs.get('error') and 'code' in d.columns

def test_cache_stats_max_size_present():
    from core.services.cache_service import CacheService
    svc = CacheService.__new__(CacheService)
    svc._l1_cache = None; svc._l2_cache = None
    svc._l1_config = types.SimpleNamespace(max_size=100)
    svc._l2_config = types.SimpleNamespace(max_size=200)
    svc._pattern_lock = __import__('threading').Lock()
    svc._hot_keys = set(); svc._cold_keys = set(); svc._access_patterns = {}
    assert svc.get_stats()['max_cache_size'] == 300
