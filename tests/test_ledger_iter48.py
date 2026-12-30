"""迭代48回归: get_system_metrics断链/删表假成功/部分复权success/
质量统计编造/duckdb影响行数/integration生产函数真跑。"""
import pandas as pd
import pytest


def test_get_system_metrics_no_sample_not_assessed():
    from core.services.deep_analysis_service import DeepAnalysisService
    svc = DeepAnalysisService()
    m = svc.get_system_metrics()
    assert m['assessed'] is False and m['sample_count'] == 0
    assert m['metrics'] == {} and m['operations'] == {}
    svc.record_metric('cpu_usage', 50.0)
    svc.record_metric('cpu_usage', 70.0)
    svc.record_operation_timing('import', 1.5)
    m = svc.get_system_metrics()
    assert m['assessed'] is True and m['sample_count'] == 2
    assert m['metrics']['cpu_usage']['latest'] == 70.0
    assert m['metrics']['cpu_usage']['avg'] == 60.0
    assert m['operations']['import']['call_count'] == 1


def test_performance_comparison_empty_period_none_not_zero():
    from core.services.deep_analysis_service import DeepAnalysisService
    svc = DeepAnalysisService()
    svc.record_metric('cpu_usage', 50.0)
    comp = svc.get_performance_comparison(days=3)
    # 只有今天有样本, 历史时段应为 None 不编造 0
    assert None in comp['cpu_usage']


def test_drop_table_query_failure_not_fake_success(tmp_path, monkeypatch):
    from core.database.table_manager import DynamicTableManager, TableType
    tm = DynamicTableManager()
    db = str(tmp_path / 't.duckdb')
    # 存在性查询故障: drop 不得报成功
    def boom(*a, **k):
        raise RuntimeError('db down')
    monkeypatch.setattr(tm, 'table_exists', boom)
    assert tm.drop_table(db, TableType.KLINE_DATA, 'plug', 'D') is False


def test_drop_table_real_roundtrip(tmp_path):
    from core.database.table_manager import DynamicTableManager, TableType
    tm = DynamicTableManager()
    db = str(tmp_path / 't.duckdb')
    name = tm.generate_table_name(TableType.KLINE_DATA, 'plug', 'D')
    with tm.connection_manager.get_connection(db) as conn:
        conn.execute(f'CREATE TABLE {name} (a INTEGER)')
    assert tm.table_exists(db, name) is True
    assert tm.drop_table(db, TableType.KLINE_DATA, 'plug', 'D') is True
    assert tm.table_exists(db, name) is False
    # 不存在时幂等 True (实查确认不存在, 非故障假成功)
    assert tm.drop_table(db, TableType.KLINE_DATA, 'plug', 'D') is True


def test_quality_statistics_no_fabrication():
    from core.importdata.import_execution_engine import DataImportExecutionEngine
    eng = DataImportExecutionEngine.__new__(DataImportExecutionEngine)
    eng.enable_data_quality_monitoring = True
    eng.data_quality_monitor = None
    stats = eng.get_data_quality_statistics()
    assert stats['assessed'] is False
    assert stats['average_quality_score'] is None
    assert stats['last_check_time'] is None
    assert stats['quality_checks_performed'] is None


def test_duckdb_update_delete_zero_rows_not_success(tmp_path):
    from core.database.duckdb_operations import DuckDBOperations
    ops = DuckDBOperations()
    db = str(tmp_path / 't.duckdb')
    with ops.connection_manager.get_connection(db) as conn:
        conn.execute('CREATE TABLE t (a INTEGER, b INTEGER)')
        conn.execute('INSERT INTO t VALUES (1, 10), (2, 20)')
    assert ops.update_data(db, 't', {'b': 11}, {'a': 1}) is True
    assert ops.update_data(db, 't', {'b': 99}, {'a': 999}) is False
    assert ops.delete_data(db, 't', {'a': 999}) is False
    assert ops.delete_data(db, 't', {'a': 2}) is True
    stats = ops.get_table_statistics(db, 't')
    assert stats['row_count'] == 1 and stats['table_size_estimated'] is True
    bad = ops.get_table_statistics(db, 'no_such_table_xyz')
    assert bad['assessed'] is False and bad['row_count'] is None


def test_production_completeness_missing_column_not_full():
    # integration Fix1 生产函数: 缺整列不得满分
    from core.gui.rendering.data_adapter import DataAdapter, DataSchema, DataFormat
    adapter = DataAdapter.__new__(DataAdapter)
    df = pd.DataFrame({'open': [1.0, 2.0], 'close': [1.0, None]})
    schema = DataSchema(name='t', format=DataFormat.OHLCV, required_columns=['open', 'close', 'volume'])
    val = adapter._calculate_completeness(df, schema)
    assert val == pytest.approx(0.5 * 2 / 3)


def test_production_aggregator_ohlcv():
    from core.events.aggregators import MarketDataAggregator
    agg = MarketDataAggregator.__new__(MarketDataAggregator)
    import threading
    from collections import defaultdict
    agg._lock = threading.Lock()
    agg._tick_data = defaultdict(list)
    assert agg.get_ohlcv('600519') is None  # 无 tick 不编造 0 价
    agg._tick_data['600519'] = [
        {'price': 10.0, 'volume': 100},
        {'price': 12.0, 'volume': 50},
        {'price': 11.0, 'volume': 25},
    ]
    ohlcv = agg.get_ohlcv('600519')
    assert ohlcv['open'] == 10.0 and ohlcv['high'] == 12.0
    assert ohlcv['low'] == 10.0 and ohlcv['close'] == 11.0
    assert ohlcv['volume'] == 175 and ohlcv['tick_count'] == 3
