# -*- coding: utf-8 -*-
"""Walk-forward warmup/overlap, UDM date pushdown + end_date anchoring,
survivorship-bias labelling. Offline, synthetic data only."""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest


# ---------------- walk-forward ----------------

def _wf_data(n=100):
    idx = pd.date_range("2024-01-01", periods=n, freq="D")
    return pd.DataFrame({"close": [100.0 + i for i in range(n)]}, index=idx)


def _metrics(total_return=0.0, daily=None):
    from core.strategy_extensions import TradingPerformanceMetrics
    m = TradingPerformanceMetrics()
    m.total_return = total_return
    m.sharpe_ratio = 1.0
    m.max_drawdown = 0.05
    m.win_rate = 0.5
    if daily is not None:
        m.daily_returns = daily
    return m


def test_warmup_prefix_passed_and_only_tail_scored():
    from backtest.strategy_optimizer import StrategyParameterOptimizer
    seen = []

    def factory(data, warmup_bars=0):
        seen.append((len(data), warmup_bars,
                     data.index[0], data.index[-1]))

        def objective(params):
            tail = data.iloc[warmup_bars:]
            daily = tail["close"].pct_change().fillna(0.0)
            ret = tail["close"].iloc[-1] / tail["close"].iloc[0] - 1
            return _metrics(ret, daily=list(daily)), ret
        return objective

    opt = StrategyParameterOptimizer()
    res = opt.walk_forward_optimization(
        _wf_data(), {"x": [1]}, factory, train_size=40, test_size=10,
        step_size=10, purge_bars=0, warmup_bars=15)
    assert len(res["windows"]) == 6
    w0 = res["windows"][0]
    assert w0.warmup_bars == 15
    assert w0.test_start == pd.Timestamp("2024-02-10")  # idx 40
    assert w0.warmup_start == pd.Timestamp("2024-01-26")  # idx 25
    # test slices seen by factory: 15 warmup + 10 tail
    test_calls = [c for c in seen if c[1] == 15]
    assert test_calls and all(c[0] == 25 for c in test_calls)
    # scored return is tail-only (140->149), not warmup-inclusive (125->149)
    assert w0.test_metrics["total_return"] == pytest.approx(149 / 140 - 1)
    assert res["aggregate_metrics"]["overlapping_windows"] is False


def test_plain_factory_with_warmup_raises_not_silent_contamination():
    from backtest.strategy_optimizer import StrategyParameterOptimizer

    def factory(data):  # cannot tell warmup from scored bars
        return lambda params: (_metrics(0.01), 0.01)

    opt = StrategyParameterOptimizer()
    with pytest.raises(ValueError, match="warmup_bars"):
        opt.walk_forward_optimization(
            _wf_data(), {"x": [1]}, factory, train_size=40, test_size=10,
            step_size=10, purge_bars=0, warmup_bars=15)
    # warmup_bars=0 keeps the old cold-start contract working
    res = opt.walk_forward_optimization(
        _wf_data(), {"x": [1]}, factory, train_size=40, test_size=10,
        step_size=10, purge_bars=0, warmup_bars=0)
    assert len(res["windows"]) == 6
    assert all(w.warmup_bars == 0 for w in res["windows"])


def test_overlapping_windows_spliced_per_day_not_compounded():
    from backtest.strategy_optimizer import StrategyParameterOptimizer

    def factory(data, warmup_bars=0):
        def objective(params):
            tail_len = len(data) - warmup_bars
            daily = [0.01] * tail_len
            return _metrics(1.01 ** tail_len - 1, daily=daily), 0.01
        return objective

    opt = StrategyParameterOptimizer()
    res = opt.walk_forward_optimization(
        _wf_data(), {"x": [1]}, factory, train_size=40, test_size=10,
        step_size=5, purge_bars=0, warmup_bars=5)
    agg = res["aggregate_metrics"]
    assert agg["overlapping_windows"] is True
    # union of test dates idx40..99 = 60 days, each counted once
    assert agg["oos_spliced_days"] == 60
    assert agg["compounded_oos_return"] == pytest.approx(1.01 ** 60 - 1)
    # NOT per-window compounding (11 windows x 10 days)
    assert agg["compounded_oos_return"] != pytest.approx(1.01 ** 110 - 1)


def test_overlapping_without_daily_returns_compounded_is_none():
    from backtest.strategy_optimizer import StrategyParameterOptimizer

    def factory(data, warmup_bars=0):
        return lambda params: (_metrics(0.05), 0.05)  # no daily_returns

    opt = StrategyParameterOptimizer()
    res = opt.walk_forward_optimization(
        _wf_data(), {"x": [1]}, factory, train_size=40, test_size=10,
        step_size=5, purge_bars=0, warmup_bars=5)
    agg = res["aggregate_metrics"]
    assert agg["overlapping_windows"] is True
    assert agg["compounded_oos_return"] is None  # fail-closed, no double count
    assert res["warnings"]


# ---------------- UDM clip / anchoring ----------------

def _udm():
    from core.services.unified_data_manager import UnifiedDataManager
    return object.__new__(UnifiedDataManager)


def test_clip_single_bound_and_fail_closed():
    from core.services.unified_data_manager import UnifiedDataManager as U
    df = pd.DataFrame({
        "datetime": pd.to_datetime(
            ["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04"]),
        "close": [1.0, 2.0, 3.0, 4.0]})
    # only end_date: old code required both bounds and leaked future rows
    out = U._clip_kdata_by_date(df, None, datetime(2024, 1, 2))
    assert list(out["close"]) == [1.0, 2.0]
    out = U._clip_kdata_by_date(df, datetime(2024, 1, 3), None)
    assert list(out["close"]) == [3.0, 4.0]
    # no bounds: passthrough
    assert len(U._clip_kdata_by_date(df, None, None)) == 4
    # bound given but no parseable dates: fail-closed empty
    nodate = pd.DataFrame({"close": [1.0, 2.0]})
    assert U._clip_kdata_by_date(nodate, None, datetime(2024, 1, 2)).empty


def test_request_data_and_get_data_async_anchor_to_end_date():
    udm = _udm()
    captured = {}

    async def fake_get_kdata(stock_code, period='D', count=365,
                             asset_type=None, start_date=None, end_date=None):
        captured.update(count=count, start_date=start_date, end_date=end_date)
        return pd.DataFrame({"close": [1.0]})

    udm._get_kdata = fake_get_kdata
    end = datetime(2024, 6, 30)
    asyncio.run(udm.request_data("600519", time_range="最近30天",
                                 end_date=end))
    assert captured["end_date"] == end  # not now
    assert captured["start_date"] == end - timedelta(days=30)

    # legacy kwargs path (ai_selection fallback passes end_date in dict)
    asyncio.run(udm.get_data_async(symbol="600519", time_range=90,
                                   end_date="2024-06-30"))
    assert captured["end_date"] == end
    assert captured["start_date"] == end - timedelta(days=90)

    # explicit start+end both honoured
    asyncio.run(udm.get_data_async(symbol="600519", time_range=365,
                                   start_date=datetime(2024, 1, 1),
                                   end_date=end))
    assert captured["start_date"] == datetime(2024, 1, 1)
    assert captured["end_date"] == end

    # invalid range fails closed (None), never re-anchors to now
    out = asyncio.run(udm.request_data(
        "600519", start_date=datetime(2024, 7, 1), end_date=end))
    assert out is None


def test_get_kdata_historical_end_uses_batch_and_clips():
    udm = _udm()
    udm.duckdb_available = True
    udm.duckdb_operations = object()
    captured = {}

    async def fake_batch(symbols, period, start_date, end_date, count,
                         asset_type=None):
        captured.update(symbols=symbols, start_date=start_date,
                        end_date=end_date, count=count)
        return {"600519": pd.DataFrame({
            "datetime": pd.to_datetime(
                ["2024-06-28", "2024-06-30", "2024-07-05"]),
            "close": [1.0, 2.0, 99.0]})}  # future row must be clipped

    udm.get_historical_data_batch = fake_batch
    out = asyncio.run(udm._get_kdata(
        "600519", period="D", count=90,
        start_date=datetime(2024, 4, 1), end_date=datetime(2024, 6, 30)))
    assert captured["end_date"] == datetime(2024, 6, 30)
    assert list(out["close"]) == [1.0, 2.0]


def test_batch_date_filter_pushed_before_row_number(tmp_path):
    import duckdb
    db = str(tmp_path / "kline.duckdb")
    conn = duckdb.connect(db)
    conn.execute("""
        CREATE TABLE historical_kline_data (
            symbol VARCHAR, timestamp TIMESTAMP, open DOUBLE, high DOUBLE,
            low DOUBLE, close DOUBLE, volume DOUBLE, amount DOUBLE,
            adj_type VARCHAR, adj_close DOUBLE, adj_factor DOUBLE,
            adj_source VARCHAR, prev_close DOUBLE, is_st BOOLEAN,
            tradestatus VARCHAR, frequency VARCHAR, data_source VARCHAR,
            updated_at TIMESTAMP)""")
    conn.execute("""
        CREATE TABLE data_quality_monitor (
            symbol VARCHAR, data_source VARCHAR, check_date DATE,
            frequency VARCHAR, quality_score DOUBLE)""")
    dates = pd.date_range("2024-01-01", periods=200, freq="D")
    rows = [("600519", d.to_pydatetime(), 10.0, 10.0, 10.0, 10.0 + i,
             1000.0, 10000.0, "none", 10.0 + i, 1.0, "test", 10.0,
             False, "1", "1d", "test", datetime(2024, 8, 1))
            for i, d in enumerate(dates)]
    conn.executemany(
        "INSERT INTO historical_kline_data VALUES (?,?,?,?,?,?,?,?,?,"
        "?,?,?,?,?,?,?,?,?)", rows)
    conn.close()

    udm = _udm()
    udm.duckdb_available = True
    udm.duckdb_operations = object()
    udm.asset_manager = SimpleNamespace(
        get_database_path=lambda asset_type: db)
    udm._ensure_kline_columns = lambda path: None

    @contextmanager
    def get_connection(path):
        c = duckdb.connect(path)
        try:
            yield c
        finally:
            c.close()

    udm.duckdb_manager = SimpleNamespace(get_connection=get_connection)

    end = datetime(2024, 3, 1)  # idx 60, well before latest bar idx199
    out = asyncio.run(udm.get_historical_data_batch(
        symbols=["600519"], period="D", start_date=None, end_date=end,
        count=10))
    df = out["600519"]
    # old code: rn<=10 over full history then date filter -> 0 rows
    assert len(df) == 10
    assert pd.to_datetime(df["datetime"]).max() == pd.Timestamp(end)

    out = asyncio.run(udm.get_historical_data_batch(
        symbols=["600519"], period="D",
        start_date=datetime(2024, 2, 1), end_date=end, count=365))
    df = out["600519"]
    assert pd.to_datetime(df["datetime"]).min() == pd.Timestamp("2024-02-01")
    assert pd.to_datetime(df["datetime"]).max() == pd.Timestamp(end)
    assert len(df) == 30  # Feb 2024 is a leap month: 29 + Mar 1


# ---------------- survivorship bias ----------------

def test_survivorship_metadata_historical_vs_current():
    from core.services.ai_selection_integration_service import (
        survivorship_bias_metadata)
    hist = survivorship_bias_metadata(
        pool_source="stock_list_current",
        selection_date=datetime(2020, 1, 1), candidate_count=100)
    assert hist["survivorship_bias_warning"] is True
    assert hist["constituent_effective_date"] is None  # not fabricated
    assert hist["constituent_effective_date_known"] is False
    assert hist["pit_universe_available"] is False
    assert hist["universe_snapshot_date"]  # pool obtained now, recorded

    today = survivorship_bias_metadata(
        pool_source="stock_list_current", selection_date=datetime.now())
    assert today["survivorship_bias_warning"] is False

    hard = survivorship_bias_metadata(
        pool_source="hardcoded_fixed_pool",
        selection_date=datetime(2020, 1, 1), hardcoded_pool=True)
    assert hard["survivorship_bias_warning"] is True
    assert hard["hardcoded_pool"] is True


def test_execute_selection_labels_historical_candidate_pool():
    from core.services.ai_selection_integration_service import (
        AISelectionIntegrationService, StockSelectionCriteria)
    from core.utils.error_collector import ErrorCollector
    svc = object.__new__(AISelectionIntegrationService)
    svc._strategies = {}

    async def fake_batch(codes, criteria, ec):
        return {c: {"price_data": pd.DataFrame({"close": [1.0]})}
                for c in codes}

    async def fake_run(func, stock_data, criteria, ec):
        return ["600519"], {"600519": 90.0}, {}

    svc._get_stock_data_batch = fake_batch
    svc._run_strategy = fake_run
    svc._calculate_weights = lambda sel, scores, criteria: {"600519": 1.0}
    criteria = StockSelectionCriteria(
        stock_codes=["600519"], selection_date=datetime(2020, 1, 1))
    result = asyncio.run(svc._execute_selection(
        "strat", criteria, ErrorCollector()))
    assert result.survivorship_bias_warning is True
    assert result.universe_metadata["pool_source"] == \
        "criteria_stock_codes_user_supplied"
    assert result.universe_metadata["constituent_effective_date"] is None
    assert result.universe_metadata["candidate_count"] == 1


def test_backtest_hardcoded_pool_labelled():
    from core.services.ai_selection_backtest_service import (
        AISelectionBacktestService, AISelectionBacktestResult)
    svc = object.__new__(AISelectionBacktestService)
    svc.database_service = SimpleNamespace(
        execute_query=lambda q, params, pool_name=None: [
            {"symbol": "000001", "date": "2020-01-02", "open": 1.0,
             "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0,
             "amount": 1.0}])
    df = svc._get_historical_data(datetime(2020, 1, 1),
                                  datetime(2020, 12, 31), "000300")
    assert df is not None and len(df) == 1
    meta = svc._last_universe_metadata
    assert meta["survivorship_bias_warning"] is True
    assert meta["pool_source"] == "hardcoded_fixed_pool"
    assert meta["symbols"] == ["000001", "000002", "600000", "600036",
                               "000300"]
    assert meta["constituent_effective_date"] is None
    # result dataclass defaults to warning (hardcoded pool is the only path)
    assert AISelectionBacktestResult.__dataclass_fields__[
        "survivorship_bias_warning"].default is True
