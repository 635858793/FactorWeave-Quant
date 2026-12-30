"""R5 regression guards: adj readback, prev_close columns, pending,
announcement PIT, double refund, ai_recommend owner, tenant caps."""
import asyncio
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def src(p):
    return (ROOT / p).read_text(errors='ignore')


def test_r5_adj_readback_and_no_fake():
    s = src('core/services/unified_data_manager.py')
    assert 'adj_close, adj_factor, adj_source, prev_close, is_st, tradestatus' in s
    assert "WHEN 'none' THEN 0 WHEN 'qfq' THEN 1" in s  # tie-break, not hfq
    assert "df['amount'] = 0.0" not in s  # unknown != 0
    assert '_ensure_kline_columns' in s


def test_r5_prev_close_columns_and_upsert_conflict():
    assert 'prev_close DOUBLE' in src('core/asset_database_manager.py')
    assert "'prev_close', 'is_st', 'tradestatus'" in src('core/database/duckdb_operations.py')
    for p in ('core/database/duckdb_operations.py',
              'core/services/enhanced_duckdb_data_downloader.py'):
        assert "'frequency', 'adj_type']" in src(p), p  # conflict == PK


def test_r5_upsert_behavior_duckdb(tmp_path=None):
    import tempfile
    import duckdb
    import pandas as pd
    from core.database.duckdb_operations import DuckDBOperations
    with tempfile.TemporaryDirectory() as td:
        db = f'{td}/t.duckdb'
        conn = duckdb.connect(db)
        conn.execute("""CREATE TABLE historical_kline_data (
            symbol VARCHAR, data_source VARCHAR, timestamp TIMESTAMP,
            frequency VARCHAR, adj_type VARCHAR DEFAULT 'none',
            open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
            volume BIGINT, amount DOUBLE, adj_close DOUBLE,
            adj_factor DOUBLE, prev_close DOUBLE, is_st BOOLEAN,
            tradestatus SMALLINT,
            PRIMARY KEY (symbol, data_source, timestamp, frequency, adj_type))""")
        conn.close()
        df = pd.DataFrame([{
            'symbol': '600519', 'timestamp': '2026-01-05', 'open': 10,
            'high': 10, 'low': 10, 'close': 10, 'volume': 100,
            'amount': 1000, 'adj_type': 'qfq', 'adj_close': 8.0,
            'adj_factor': 0.8, 'prev_close': 9.0, 'is_st': True,
            'tradestatus': 1}])
        ops = DuckDBOperations()
        r1 = ops.insert_kline_data('600519', 'D', df, database_path=db)
        assert r1.success and r1.rows_inserted == 1, r1
        df2 = df.copy(); df2['close'] = 11.0
        r2 = ops.insert_kline_data('600519', 'D', df2, database_path=db)
        assert r2.success, r2  # upsert same PK updates, no Binder Error
        with ops.connection_manager.get_connection(db) as conn:
            rows = conn.execute(
                "SELECT close, adj_close, prev_close, is_st FROM historical_kline_data").fetchall()
        assert rows == [(11.0, 8.0, 9.0, True)], rows


def test_r5_pending_standard_and_risk_and_chunk():
    assert 'pending_signal' in src('backtest/unified_backtest_engine.py')
    s = src('backtest/backtest_optimizer.py')
    assert 'pending_risk_exit' in s and 'init_pending' in s
    assert 'carry_pending' in s


def test_r5_pending_vector_behavior():
    # limit-up bar blocks buy signal; next bar signal=0 must still buy
    import numpy as np
    import pandas as pd
    from backtest.backtest_optimizer import VectorizedBacktestEngine
    idx = pd.date_range('2026-01-05', periods=6, freq='B')
    df = pd.DataFrame({
        'close': [10.0, 11.0, 11.0, 11.5, 12.0, 12.0],
        'signal': [1, 0, 0, -1, 0, 0],
        'volume': [10000] * 6,
        'prev_close': [10.0, 10.0, 11.0, 11.0, 11.5, 12.0],
        'symbol': ['600519'] * 6,
    }, index=idx)
    eng = VectorizedBacktestEngine()
    out = eng.run_vectorized_backtest(df, code='600519')
    assert (out['position'] > 0).any(), out['position'].tolist()


def test_r5_announcement_pit():
    from core.quant_rules import pit_filter_records
    recs = [{'announcement_date': '2025-04-30'},
            {'announcement_date': None},
            {'announcement_date': '2025-01-01'}]
    assert len(pit_filter_records(recs, '2025-04-29')) == 1
    # announcement dated D is published after D close: not usable
    # for a D signal, usable next day
    assert len(pit_filter_records(recs, '2025-04-30')) == 1
    assert len(pit_filter_records(recs, '2025-05-01')) == 2
    s = src('plugins/data_sources/eastmoney_unified_plugin.py')
    assert 'RPT_F10_FINANCE_MAINFINADATA' in s and 'NOTICE_DATE' in s
    assert 'pit_filter_records' in src('core/services/fundamental_data_manager.py')


def test_r5_double_refund_once():
    from core.api_security import SecurityMiddleware

    class Tenants:
        refunds = 0
        def authenticate(self, k):
            class T: tenant_id = 't1'
            return T()
        def meter(self, t, units=1):  # R8: meter 按 units 预扣
            return True, {'month': '2026-12'}
        def refund(self, t, month=None, units=1):
            self.refunds += 1

    async def app(scope, receive, send):
        await receive()
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body',
                    'body': b'{"success": false}', 'more_body': False})
        raise RuntimeError('boom after error payload')

    tenants = Tenants()
    mw = SecurityMiddleware(app, tenants, lambda ip: True)
    sent = []
    async def receive():
        return {'type': 'http.request', 'body': b'{}', 'more_body': False}
    async def send(m):
        sent.append(m)
    scope = {'type': 'http', 'path': '/api/backtest', 'headers': [],
             'client': ('127.0.0.1', 1)}
    try:
        asyncio.run(mw(scope, receive, send))
        raise AssertionError('should raise')
    except RuntimeError:
        pass
    assert tenants.refunds == 1, tenants.refunds


def test_r5_ai_recommend_owner_and_caps():
    assert 'owner_id=_owner_id(request)' in src('api_server.py')
    s = src('core/services/strategy_service.py')
    assert 'def evaluate_strategy_performance(self, strategy_id: str, owner_id' in s
    assert '模板数已达上限200' in s and '分组数已达上限100' in s


if __name__ == '__main__':
    fns = [v for k, v in sorted(globals().items()) if k.startswith('test_')]
    for f in fns:
        f(); print('PASS', f.__name__)
    print(f'{len(fns)}/{len(fns)} PASS')
