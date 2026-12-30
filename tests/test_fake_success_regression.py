"""假成功/假数据回归：行业假回退、下载计数、落库失败、补洞、历史清除。

无 GUI 实例化；对话框/选股/悬空 import 用源码断言覆盖。
"""
import asyncio
import pathlib
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _src(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


# ---------- 1. 行业假回退 ----------
def test_factory_unavailable_manager_returns_empty_not_fake():
    from utils.manager_factory import ManagerFactory
    mgr = ManagerFactory.__new__(ManagerFactory)._create_simple_industry_manager()
    assert mgr.get_industry_list() == []
    assert mgr.get_industry_stocks("BK0001") == []
    assert mgr.get_industry_stocks_batch(["A", "B"]) == {"A": [], "B": []}
    assert mgr.update_industry_data() is False
    assert mgr.get_supported_sources() == []
    assert mgr.get_industry("BK0001") is None


def test_industry_service_unavailable_manager_empty_and_update_false():
    import core.services.industry_service as m
    from utils.manager_factory import ManagerFactory
    placeholder = ManagerFactory.__new__(ManagerFactory)._create_simple_industry_manager()
    with patch.object(m, "get_industry_manager", return_value=placeholder):
        svc = m.IndustryService()
        svc.initialize()
        assert svc.get_industry_list() == []
        assert svc.get_industry_stocks("BK0001") == []
        assert svc.update_industry_data() is False
        assert svc.refresh_data() is False
        assert svc.get_supported_sources() == []


def test_no_hardcoded_industry_fallback_in_source():
    for rel in ("core/services/industry_service.py", "utils/manager_factory.py"):
        src = _src(rel)
        assert "BK0001" not in src and "FallbackIndustryManager" not in src


# ---------- 2. 下载计数 / 落库失败 / 补洞 ----------
def _downloader():
    from core.services.enhanced_duckdb_data_downloader import EnhancedDuckDBDataDownloader
    d = EnhancedDuckDBDataDownloader.__new__(EnhancedDuckDBDataDownloader)
    d.config = {"batch_size": 10, "retry_count": 1, "timeout": 1.0,
                "skip_weekends": True, "skip_holidays": True}
    d.update_recorder = SimpleNamespace(
        update_task_progress=lambda *a, **k: None,
        create_update_task=lambda **k: "t1",
        start_task=lambda tid: None,
        complete_task=lambda *a, **k: None,
        fail_task=lambda *a, **k: None,
    )
    return d


def test_batch_zero_rows_not_success_skipped_explicit():
    d = _downloader()
    outcomes = {
        "A": {"records_count": 5},
        "B": {"records_count": 0, "status": "failed", "error": "empty"},
        "C": {"records_count": 0, "status": "skipped"},
        "D": RuntimeError("boom"),
    }

    async def fake_single(symbol, rng, strategy, period="D", asset_type=None):
        out = outcomes[symbol]
        if isinstance(out, Exception):
            raise out
        return out

    d._download_single_symbol = fake_single
    ranges = {s: (datetime(2026, 1, 1), datetime(2026, 1, 2)) for s in outcomes}
    res = asyncio.run(d._download_symbol_batch(list(outcomes), ranges, None))
    assert res == {"success_count": 1, "failed_count": 2,
                   "skipped_count": 1, "total_records": 5}


def test_store_incremental_failure_raises():
    d = _downloader()
    d.asset_db_manager = SimpleNamespace(get_database_path=lambda at: "/tmp/x.duckdb")
    d._prepare_kline_data_for_storage = lambda data, sym, period: data
    d.duckdb_operations = SimpleNamespace(insert_dataframe=lambda **k: SimpleNamespace(
        success=False, rows_inserted=0, failed_batches=[1], error_message="disk full"))
    df = pd.DataFrame({"close": [1.0]})
    with pytest.raises(RuntimeError, match="disk full"):
        asyncio.run(d._store_kline_data_incremental(df, "000001", None))


def test_store_kline_to_duckdb_failure_raises_not_swallowed():
    d = _downloader()
    d.asset_db_manager = SimpleNamespace(get_database_path=lambda at: "/tmp/x.duckdb")
    d._prepare_kline_data_for_storage = lambda data, sym, period: data
    d.duckdb_operations = SimpleNamespace(insert_dataframe=lambda **k: SimpleNamespace(
        success=True, rows_inserted=0, failed_batches=[], error_message="0 rows"))
    df = pd.DataFrame({"close": [1.0]})
    with pytest.raises(RuntimeError):
        asyncio.run(d._store_kline_data_to_duckdb(df, "000001", "D"))


def test_gap_fill_empty_data_not_counted():
    d = _downloader()
    missing = [datetime(2026, 1, 1) + timedelta(days=i) for i in range(3)]
    d.completeness_checker = SimpleNamespace(
        check_completeness=lambda *a: _coro(SimpleNamespace(missing_dates=missing)))
    d._download_single_symbol_data = lambda *a, **k: _coro(pd.DataFrame())
    res = asyncio.run(d.check_and_fill_data_gaps(["000001"], datetime(2026, 1, 10)))
    assert res["success_count"] == 0
    assert res["failed_count"] == 1
    assert res["total_gaps_filled"] == 0
    assert res["total_records"] == 0


def test_gap_fill_counts_only_stored_rows():
    d = _downloader()
    missing = [datetime(2026, 1, 1) + timedelta(days=i) for i in range(5)]
    d.completeness_checker = SimpleNamespace(
        check_completeness=lambda *a: _coro(SimpleNamespace(missing_dates=missing)))
    raw = pd.DataFrame({"open": [1.0], "high": [1.0], "low": [1.0],
                        "close": [1.0], "volume": [10]})
    d._download_single_symbol_data = lambda *a, **k: _coro(raw)
    d._store_kline_data_incremental = lambda *a, **k: _coro(2)
    res = asyncio.run(d.check_and_fill_data_gaps(["000001"], datetime(2026, 1, 10)))
    # 复验仍缺5(mock checker不变): 部分填充不报成功, 已填按复验差计0
    assert res["success_count"] == 0
    assert res["partial_count"] == 1
    assert res["total_gaps_filled"] == 0
    assert res["total_records"] == 2


async def _coro(value):
    return value


def test_degraded_success_not_double_counted():
    d = _downloader()
    d.download_historical_kline_data = lambda **k: _coro(
        {"000001": pd.DataFrame({"close": [1.0, 2.0]})})
    d.download_fundamental_data = lambda **k: _coro({"000001": {"financial_statement": {}}})
    res = asyncio.run(d._degraded_incremental_download(
        ["000001", "000002"], datetime(2026, 1, 10)))
    assert res["success_count"] == 1
    assert res["failed_count"] == 1
    assert res["total_records"] == 2


# ---------- 3. 清除导入历史真实删除 ----------
def test_clear_history_really_deletes(tmp_path):
    from core.importdata.import_config_manager import ImportConfigManager, ImportProgress, ImportStatus
    mgr = ImportConfigManager(db_path=str(tmp_path / "sys.sqlite"))
    assert mgr.save_history(ImportProgress(
        task_id="t1", status=ImportStatus.COMPLETED, total_records=1,
        imported_records=1, error_count=0,
        start_time="2026-01-01", end_time="2026-01-01")) is True
    assert len(mgr.get_history()) == 1
    assert mgr.clear_history() == 1
    assert mgr.get_history() == []


# ---------- 4. GUI 源码断言（不实例化 GUI） ----------
def test_data_dialog_no_fake_paths():
    src = _src("gui/dialogs/data_management_dialog_unified.py")
    assert '["000001", "000002", "600000", "600036"]' not in src
    assert "provider.import_stock_data(" not in src
    assert "get_market_data" not in src
    assert "import_stock_data_with_validation(" in src
    assert "get_real_kdata(" in src
    assert "imported == 0" in src and "import_failed.emit" in src
    assert "export_failed.emit" in src
    assert "clear_history()" in src


def test_sentiment_selector_no_hardcoded_fallback():
    src = _src("components/sentiment_stock_selector.py")
    assert "600519 贵州茅台" not in src and "300750" not in src


def test_no_dangling_imports():
    assert "enhanced_stock_pool_settings_dialog import" not in _src(
        "gui/widgets/performance/tabs/strategy_performance_tab.py")
    assert "sentiment_data_service import" not in _src("components/market_sentiment.py")
