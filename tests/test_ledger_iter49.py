"""迭代49回归: drop探活不建库/record_count口径/入队落盘分字段/
订单tags-metadata序列化/update零行。"""
import pandas as pd


def test_table_exists_missing_db_no_file_created(tmp_path):
    from core.database.table_manager import DynamicTableManager, TableType
    tm = DynamicTableManager()
    db = tmp_path / 'nope.duckdb'
    assert tm.table_exists(str(db), 'whatever') is False
    assert not db.exists()  # 探活不得创建空库文件
    assert tm.drop_table(str(db), TableType.KLINE_DATA, 'plug', 'D') is True
    assert not db.exists()  # drop 打错路径不留空库


def test_import_record_count_bars_not_tripled():
    # 三复权变体入队: record_count=唯一K线数, rows_enqueued=3N, persisted未确认
    from unittest.mock import MagicMock
    from core.importdata.import_execution_engine import DataImportExecutionEngine
    eng = DataImportExecutionEngine.__new__(DataImportExecutionEngine)
    eng.enable_data_quality_monitoring = False
    eng._task_results = {}
    eng._get_plugin_adjustment_types = lambda ds=None: ['none', 'qfq', 'hfq']
    kdata = pd.DataFrame({
        'datetime': pd.date_range('2026-01-01', periods=10),
        'open': 10.0, 'high': 11.0, 'low': 9.0, 'close': 10.0, 'volume': 100})
    eng.real_data_provider = MagicMock()
    eng.real_data_provider.get_real_kdata.return_value = kdata.copy()
    def _calc(symbol, df, adj):
        out = df.copy(); out['adj_type'] = adj; return out
    eng._calculate_adjustment_local_fast = _calc
    eng._save_kdata_to_database = lambda s, d, c: True
    eng.db_writer_thread = MagicMock()
    eng.db_writer_thread.write_queue.qsize.return_value = 0
    cfg = MagicMock()
    cfg.task_id = 't1'; cfg.data_source = 'eastmoney'
    cfg.frequency.value = '1d'; cfg.asset_type = 'stock_a'
    cfg.start_date = '2026-01-01'; cfg.end_date = '2026-01-10'
    cfg.enable_fundamental_download = False
    cfg.data_usage = 'research'
    cfg.download_mode = 'full'
    cfg.description = ''
    res = eng._import_single_symbol_kline('600519', 0, 1, cfg)
    assert res['success'] is True
    assert res['record_count'] == 10
    assert res['rows_enqueued'] == 30
    assert res['adj_variants'] == ['none', 'qfq', 'hfq']
    assert res['enqueued'] is True and res['persisted'] is None


def test_trading_service_no_portfolio_rejects():
    # N-A: 组合未初始化不得无现金约束成交
    from decimal import Decimal
    from core.services.trading_service import TradingService, OrderType, OrderSide
    svc = TradingService()  # 不初始化组合
    ok, oid = svc.create_order('600519', 'x', OrderType.LIMIT, OrderSide.BUY,
                               100000, Decimal('10'))
    assert ok is True
    done, msg = svc.execute_order(oid, Decimal('10'))
    assert done is False and 'portfolio not initialized' in msg
    assert svc.get_position('600519') is None


def test_xtp_query_positions_failure_none_not_empty():
    # N-C: 未登录/失败返回 None, 同步层据此不删本地持仓
    from core.trading.interfaces.xtp_trading_interface import XTPTradingInterface
    from core.trading.interfaces.xtp_pro_trading_interface import XTPProTradingInterface
    for cls in (XTPTradingInterface, XTPProTradingInterface):
        inst = cls.__new__(cls)
        inst._logged_in = False
        assert inst.query_positions('acc1') is None


def test_mock_query_positions_no_manager_none():
    from core.trading.order_executor import MockTradingInterface
    inst = MockTradingInterface.__new__(MockTradingInterface)
    inst._account_manager = None
    assert inst.query_positions('acc1') is None


def test_circuit_breaker_zero_sample_health_none():
    import asyncio
    from types import SimpleNamespace
    from core.interfaces.circuit_breaker import ICircuitBreaker as CircuitBreaker
    async def _metrics():
        return SimpleNamespace(total_calls=0, success_rate=0.0, avg_response_time=0.0)
    fake = SimpleNamespace(get_metrics=_metrics)
    assert asyncio.run(CircuitBreaker.get_health_score(fake)) is None


def test_empty_insert_not_success(tmp_path):
    from core.database.duckdb_operations import DuckDBOperations
    ops = DuckDBOperations()
    res = ops.insert_kline_data('600519', 'D', pd.DataFrame(),
                                database_path=str(tmp_path / 't.duckdb'))
    assert res.success is False and res.rows_inserted == 0
    res2 = ops.insert_dataframe(str(tmp_path / 't.duckdb'), 't', pd.DataFrame())
    assert res2.success is False and res2.rows_inserted == 0
