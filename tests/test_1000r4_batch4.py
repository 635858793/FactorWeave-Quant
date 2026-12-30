"""批次4: 存量短名行合并迁移 + 读侧canonical优先级。"""
import duckdb
from core.asset_database_manager import AssetSeparatedDatabaseManager


def _conn():
    conn = duckdb.connect(":memory:")
    conn.execute("""CREATE TABLE historical_kline_data(
        symbol VARCHAR, data_source VARCHAR, timestamp TIMESTAMP,
        frequency VARCHAR DEFAULT '1d', adj_type VARCHAR DEFAULT 'none',
        open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(symbol,data_source,timestamp,frequency,adj_type))""")
    conn.execute("""CREATE TABLE monitor_latest(
        symbol VARCHAR, data_source VARCHAR, frequency VARCHAR DEFAULT '1d',
        check_date DATE, quality_score DECIMAL(5,2),
        PRIMARY KEY(symbol,data_source,frequency))""")
    return conn


def test_merge_short_rows_keeps_canonical_and_renames_rest():
    conn = _conn()
    # 同键短名+全id双行 -> 保留全id; 无冲突短名 -> 改名
    conn.execute("INSERT INTO historical_kline_data(symbol,data_source,timestamp,frequency,adj_type,open,high,low,close,updated_at) VALUES ('600519','tongdaxin','2026-01-05','1d','none',1,1,1,10,'2026-01-05')")
    conn.execute("INSERT INTO historical_kline_data(symbol,data_source,timestamp,frequency,adj_type,open,high,low,close,updated_at) VALUES ('600519','data_sources.stock.tongdaxin_plugin','2026-01-05','1d','none',1,1,1,11,'2026-01-06')")
    conn.execute("INSERT INTO historical_kline_data(symbol,data_source,timestamp,frequency,adj_type,open,high,low,close) VALUES ('000001','通达信','2026-01-05','1d','none',1,1,1,12)")
    mgr = object.__new__(AssetSeparatedDatabaseManager)
    assert mgr._merge_legacy_source_rows(conn) == 2
    rows = conn.execute("SELECT symbol,data_source,close FROM historical_kline_data ORDER BY symbol").fetchall()
    assert rows == [('000001','data_sources.stock.tongdaxin_plugin',12.0),
                    ('600519','data_sources.stock.tongdaxin_plugin',11.0)]
    assert mgr._merge_legacy_source_rows(conn) == 0  # 幂等


def test_merge_monitor_latest_keeps_newest():
    conn = _conn()
    conn.execute("INSERT INTO monitor_latest VALUES ('600519','akshare','1d','2026-01-06',90)")
    conn.execute("INSERT INTO monitor_latest VALUES ('600519','data_sources.stock.akshare_plugin','1d','2026-01-05',80)")
    mgr = object.__new__(AssetSeparatedDatabaseManager)
    mgr._merge_legacy_source_rows(conn)
    rows = conn.execute("SELECT data_source,quality_score FROM monitor_latest").fetchall()
    assert rows == [('data_sources.stock.akshare_plugin', 90)]


def test_view_case_recognizes_canonical():
    mgr = object.__new__(AssetSeparatedDatabaseManager)
    schemas = mgr._initialize_table_schemas()
    view = schemas['unified_best_quality_kline']
    assert "data_sources.stock.tongdaxin_plugin" in view
    assert "data_sources.stock.akshare_plugin" in view


def test_gap_threshold_chunks_long_gap():
    import asyncio
    from datetime import datetime, timedelta
    from core.services.incremental_data_analyzer import IncrementalDataAnalyzer

    class FakeChecker:
        async def get_missing_data_report(self, symbols, start, end, threshold=0.0):
            return {symbols[0]: {'missing_periods': [
                {'start': datetime(2026, 1, 1), 'end': datetime(2026, 3, 1)}],
                'missing_count': 60}}
    analyzer = object.__new__(IncrementalDataAnalyzer)
    analyzer.completeness_checker = FakeChecker()
    analyzer.gap_fill_threshold = 30
    async def _window(symbol, end):
        return datetime(2025, 1, 1)
    analyzer._gap_window_start = _window
    plan = asyncio.run(analyzer._create_gap_fill_plan(
        '600519', datetime(2026, 3, 2), datetime(2026, 3, 2)))
    assert len(plan.gap_periods) == 2
    for g in plan.gap_periods:
        assert (g['end'] - g['start']).days < 30
    assert plan.gap_periods[0]['start'] == datetime(2026, 1, 1)
    assert plan.gap_periods[-1]['end'] == datetime(2026, 3, 1)


def test_merge_keeps_newer_short_row_and_nan_guard():
    conn = _conn()
    conn.execute("INSERT INTO historical_kline_data(symbol,data_source,timestamp,frequency,adj_type,open,high,low,close,updated_at) VALUES ('600519','tongdaxin','2026-01-05','1d','none',1,1,1,99,'2026-02-01')")
    conn.execute("INSERT INTO historical_kline_data(symbol,data_source,timestamp,frequency,adj_type,open,high,low,close,updated_at) VALUES ('600519','data_sources.stock.tongdaxin_plugin','2026-01-05','1d','none',1,1,1,11,'2026-01-06')")
    mgr = object.__new__(AssetSeparatedDatabaseManager)
    mgr._merge_legacy_source_rows(conn)
    rows = conn.execute("SELECT data_source,close FROM historical_kline_data").fetchall()
    assert rows == [('data_sources.stock.tongdaxin_plugin', 99.0)]
    from core.data.source_canonical import canonical_source
    assert canonical_source(float('nan')) is None
    assert canonical_source(' AKShare数据源插件 ') == 'data_sources.stock.akshare_plugin'
