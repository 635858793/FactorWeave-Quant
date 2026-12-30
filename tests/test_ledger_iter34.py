# -*- coding: utf-8 -*-
"""台账迭代34: 北交所market=2/load_kline整段单一复权/质量评估认索引/幂等指纹含order_type。"""
import os
from decimal import Decimal

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def test_tdx_bse_market2_mapping():
    from plugins.data_sources.stock.tongdaxin_plugin import TongdaxinStockPlugin
    p = TongdaxinStockPlugin.__new__(TongdaxinStockPlugin)
    assert p._convert_symbol_to_tdx_format('920799') == (2, '920799')
    assert p._convert_symbol_to_tdx_format('430047') == (2, '430047')
    assert p._convert_symbol_to_tdx_format('830799') == (2, '830799')
    assert p._convert_symbol_to_tdx_format('870866') == (2, '870866')
    assert p._convert_symbol_to_tdx_format('920799.BJ') == (2, '920799')
    assert p._convert_symbol_to_tdx_format('600519') == (1, '600519')
    assert p._convert_symbol_to_tdx_format('000001') == (0, '000001')
    assert p._is_a_stock('920799', 'BJ')
    assert p._is_a_stock('430047', 'BJ')
    assert not p._is_a_stock('600519', 'BJ')


def test_load_kline_single_adj_segment(tmp_path):
    """none 缺最后一天、qfq 全段:整段须单一 qfq,不逐日拼 none+qfq。"""
    import duckdb
    import pandas as pd
    from core.asset_database_manager import AssetSeparatedDatabaseManager
    from core.plugin_types import AssetType

    db = str(tmp_path / "t.duckdb")
    conn = duckdb.connect(db)
    conn.execute("""CREATE TABLE historical_kline_data (
        symbol VARCHAR, data_source VARCHAR, timestamp TIMESTAMP, frequency VARCHAR,
        adj_type VARCHAR, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
        volume BIGINT, amount DOUBLE, adj_close DOUBLE, adj_factor DOUBLE,
        updated_at TIMESTAMP)""")
    rows = []
    for day in range(1, 11):
        ts = f"2026-01-{day:02d} 00:00:00"
        rows.append(('600519', 'eastmoney', ts, '1d', 'qfq', 5, 6, 4, 5 + day * 0.1,
                     1000, 5000, 5, 0.5, '2026-02-01'))
        if day < 10:  # none 缺最后一天
            rows.append(('600519', 'eastmoney', ts, '1d', 'none', 10, 11, 9,
                         10 + day * 0.1, 1000, 10000, 10, 1.0, '2026-02-01'))
    conn.executemany(
        "INSERT INTO historical_kline_data VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.close()

    mgr = AssetSeparatedDatabaseManager.__new__(AssetSeparatedDatabaseManager)
    mgr._get_database_path = lambda asset_type: db
    mgr.config = type('C', (), {'pool_size': 1})()

    class _Pool:
        def get_connection(self):
            import contextlib
            return contextlib.closing(duckdb.connect(db, read_only=True))
    mgr.duckdb_manager = type('M', (), {'get_pool': lambda self, p, pool_size=1: _Pool()})()
    df = mgr.load_kline_data('600519', AssetType.STOCK_A, frequency='1d')
    assert len(df) == 10
    assert set(df['adj_type']) == {'qfq'}  # 整段单一口径,不跨日混复权


def test_quality_monitor_recognizes_datetime_index():
    """TET 变换把 datetime 挪进索引:常量 OHLCV 不得判全重复/时效0。"""
    import pandas as pd
    from core.risk.data_quality_monitor import DataQualityMonitor
    df = pd.DataFrame({
        'open': [10.0] * 10, 'high': [11.0] * 10, 'low': [9.0] * 10,
        'close': [10.5] * 10, 'volume': [1000] * 10, 'amount': [10500.0] * 10,
    }, index=pd.date_range('2026-01-01', periods=10, freq='D', name='datetime'))
    report = DataQualityMonitor().evaluate_data_quality(
        df, 'kline', {'backfill': True})
    assert report.metrics['uniqueness'] == 1.0
    assert 'timeliness' not in report.metrics  # 回填无期望截止日未评估,不编0.8
    assert report.overall_score >= 0.6


def test_create_order_fingerprint_includes_order_type():
    from core.services.trading_service import TradingService, OrderType, OrderSide
    svc = TradingService.__new__(TradingService)
    import threading
    svc._orders = {}
    svc._active_orders = {}
    svc._order_lock = threading.Lock()
    svc._trading_metrics = type('M', (), {'total_orders': 0, 'active_orders': 0})()
    ok, oid = svc.create_order('600000', 'x', OrderType.LIMIT, OrderSide.BUY,
                               100, Decimal('10.5'), client_order_id='K1')
    assert ok
    ok2, oid2 = svc.create_order('600000', 'x', OrderType.LIMIT, OrderSide.BUY,
                                 100, Decimal('10.5'), client_order_id='K1')
    assert ok2 and oid2 == oid  # 完全相同重试幂等命中
    ok3, msg3 = svc.create_order('600000', 'x', OrderType.MARKET, OrderSide.BUY,
                                 100, Decimal('10.5'), client_order_id='K1')
    assert not ok3 and 'conflict' in msg3  # 限价/市价同键是冲突,不静默返回原单


def test_order_service_idem_payload_conflict():
    """同键换相反卖单不得静默返回原买单;相同重试命中原单。"""
    from tests.test_order_fix import _service, _request
    from core.trading.order_models import OrderType, OrderCategory
    svc = _service()
    o1 = svc.create_order(_request(client_order_id='K1'))
    assert o1 is not None
    o2 = svc.create_order(_request(client_order_id='K1'))
    assert o2 is o1
    o3 = svc.create_order(_request(
        client_order_id='K1', stock_code='000001', order_type=OrderType.SELL,
        order_category=OrderCategory.MARKET, order_price=99.0,
        order_quantity=99900))
    assert o3 is None  # 载荷冲突拒绝,不冒充命中
    assert len(svc.repository.orders) == 1
    # 落盘兜底:新 service 空注册表,同键不同载荷同样拒绝
    svc2 = _service()
    svc2.repository = svc.repository
    assert svc2.create_order(_request(
        client_order_id='K1', order_quantity=200)) is None
    assert svc2.create_order(_request(client_order_id='K1')) is o1


def test_create_order_decimal_price_normalized():
    from core.services.trading_service import TradingService, OrderType, OrderSide
    import threading
    svc = TradingService.__new__(TradingService)
    svc._orders = {}; svc._active_orders = {}
    svc._order_lock = threading.RLock()
    svc._trading_metrics = type('M', (), {'total_orders': 0, 'active_orders': 0})()
    ok, oid = svc.create_order('600000', 'x', OrderType.LIMIT, OrderSide.BUY,
                               100, Decimal('10.00'), client_order_id='K2')
    assert ok
    ok2, oid2 = svc.create_order('600000', 'x', OrderType.LIMIT, OrderSide.BUY,
                                 100, Decimal('10.0'), client_order_id='K2')
    assert ok2 and oid2 == oid  # 10.00 与 10.0 同载荷,不误杀


def test_cumulative_pnl_equals_equity_minus_initial():
    import numpy as np
    import pandas as pd
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    close = [10, 10, 20, 20, 20, 20, 10, 10]
    data = pd.DataFrame({
        'open': close, 'high': close, 'low': close, 'close': close,
        'volume': [1000000] * 8,
        'signal': [0, 0, 1, 0, 0, 0, -1, 0],
    }, index=pd.date_range('2026-01-01', periods=8, freq='B'))
    eng = UnifiedBacktestEngine()
    res = eng._run_vectorized_backtest(data, 'signal', 'close', 100000, 1.0)
    assert 'cumulative_pnl' in res.columns
    # 恒等式逐 bar 成立,平仓后等于已实现累计,不归 0 抹掉
    assert np.allclose(res['cumulative_pnl'].values,
                       res['equity'].values - 100000)
    assert res['cumulative_pnl'].iloc[-1] < 0  # 20 买 10 卖真亏,不编造盈利


def test_optimizer_holdout_remainder_and_purge_guard():
    import numpy as np
    import pandas as pd
    import pytest
    from tests.test_batch5_quant_core_regression import _optimizer
    eng = _optimizer()
    n = 119
    data = pd.DataFrame({
        'date': pd.date_range('2024-01-01', periods=n, freq='B'),
        'close': 10 + np.cumsum(np.full(n, 0.05)),
        'volume': np.full(n, 1e6)})

    def strategy(df, fast=5):
        out = df.copy()
        out['signal'] = 1.0
        return out
    res = eng.optimize_strategy_parameters(
        data, strategy, {'fast': [3]}, cv_folds=5, purge_bars=5)
    r = res['all_results'][0]
    assert r['oos_available'] is True
    assert r['score_std'] is None
    with pytest.raises(ValueError):
        eng.optimize_strategy_parameters(
            data, strategy, {'fast': [3]}, cv_folds=5, purge_bars=35)
    with pytest.raises(ValueError):
        eng.optimize_strategy_parameters(
            data, strategy, {'fast': [3]}, cv_folds=0, purge_bars=0)
