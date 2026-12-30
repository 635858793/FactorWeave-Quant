"""批次6 G1: 智能增量/完整性检查回归 (真 DuckDB 临时库)。"""
import asyncio
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import duckdb
import pytest

from core.services.data_completeness_checker import DataCompletenessChecker
from core.services.incremental_data_analyzer import (
    DownloadStrategy, IncrementalDataAnalyzer)
from core.services.enhanced_duckdb_data_downloader import (
    EnhancedDuckDBDataDownloader)


class _ConnMgr:
    """模拟注入的 DuckDBConnectionManager: 只有 get_connection,
    没有 get_latest_date (旧 bug 根源)。"""
    def __init__(self, path):
        self.path = path

    def get_connection(self, db_path):
        return duckdb.connect(self.path)


@pytest.fixture()
def db_path(tmp_path):
    path = str(tmp_path / 't.duckdb')
    conn = duckdb.connect(path)
    conn.execute(
        "CREATE TABLE historical_kline_data (symbol VARCHAR, "
        "data_source VARCHAR, timestamp TIMESTAMP, frequency VARCHAR, "
        "adj_type VARCHAR, open DOUBLE, high DOUBLE, low DOUBLE, "
        "close DOUBLE, volume BIGINT)")
    # 参考指数 + 目标股: 2026-12-21..25 工作日, 目标缺 23 日
    for d in (21, 22, 23, 24, 25):
        conn.execute(
            "INSERT INTO historical_kline_data VALUES "
            "('000001.SH','x',?,'1d','none',1,1,1,1,100)",
            [datetime(2026, 12, d)])
    for d in (21, 22, 24, 25):
        conn.execute(
            "INSERT INTO historical_kline_data VALUES "
            "('600519','x',?,'1d','none',1,1,1,1,100)",
            [datetime(2026, 12, d, 15, 0)])  # 带时刻, 日期粒度应归一
    conn.close()
    return path


def _checker(db_path):
    return DataCompletenessChecker(
        db_manager=_ConnMgr(db_path), event_bus=MagicMock(),
        db_path=db_path)


def test_completeness_real_table_and_calendar(db_path):
    checker = _checker(db_path)
    result = asyncio.run(checker.check_completeness(
        '600519', datetime(2026, 12, 21, 9, 30),
        datetime(2026, 12, 25, 15, 0)))
    assert result.calendar_source == 'reference_bars'
    assert result.expected_count == 5
    assert result.missing_dates == {datetime(2026, 12, 23)}
    assert result.completeness_percentage == pytest.approx(80.0)
    assert result.latest_data_date == datetime(2026, 12, 25)


def test_missing_report_total_not_double(db_path):
    checker = _checker(db_path)
    report = asyncio.run(checker.get_missing_data_report(
        ['600519'], datetime(2026, 12, 21), datetime(2026, 12, 25),
        threshold=0.01))
    assert report['600519']['missing_count'] == 1
    assert report['600519']['total_trading_days'] == 5  # 旧: missing*2=2


def test_analyzer_daily_increment_not_blocked(db_path):
    """最新落后 3 天 (日常增量) 必须下载, 不被阈值10/估算挡掉;
    且注入连接管理器 (无 get_latest_date) 不再恒异常。"""
    checker = _checker(db_path)
    analyzer = IncrementalDataAnalyzer(
        db_manager=_ConnMgr(db_path), event_bus=MagicMock(),
        completeness_checker=checker)
    plan = asyncio.run(analyzer.analyze_incremental_requirements(
        ['600519'], datetime(2026, 12, 28),
        DownloadStrategy.LATEST_ONLY))
    assert plan.symbols_to_download == ['600519']
    assert plan.failed_symbols == {}
    start, _ = plan.download_ranges['600519']
    assert start.date() == datetime(2026, 12, 26).date()


def test_analyzer_long_gap_fully_covered(db_path):
    """落后 >7 天: 起点=latest+1, 中间缺口不被 7 天窗口跳过。"""
    checker = _checker(db_path)
    analyzer = IncrementalDataAnalyzer(
        db_manager=_ConnMgr(db_path), event_bus=MagicMock(),
        completeness_checker=checker)
    plan = asyncio.run(analyzer.analyze_incremental_requirements(
        ['600519'], datetime(2027, 1, 20),
        DownloadStrategy.LATEST_ONLY))
    start, _ = plan.download_ranges['600519']
    assert start.date() == datetime(2026, 12, 26).date()


def test_analyzer_exception_counts_failed_not_skip():
    checker = MagicMock()
    async def boom(symbol):
        raise RuntimeError('db down')
    checker.get_latest_date = boom
    analyzer = IncrementalDataAnalyzer(
        db_manager=MagicMock(spec=[]), event_bus=MagicMock(),
        completeness_checker=checker)
    plan = asyncio.run(analyzer.analyze_incremental_requirements(
        ['600519'], datetime(2026, 12, 28),
        DownloadStrategy.LATEST_ONLY))
    assert plan.symbols_to_skip == []
    assert '600519' in plan.failed_symbols


def test_coverage_sufficient_requires_density():
    end = datetime(2026, 12, 25)
    start = end - timedelta(days=365)
    # 最新是今天但只有 10 条 (历史全是洞) -> 不跳过
    assert not EnhancedDuckDBDataDownloader._coverage_sufficient(
        (end, start, 10), start, end, 'D')
    # 覆盖完整 -> 跳过
    assert EnhancedDuckDBDataDownloader._coverage_sufficient(
        (end, start, 240), start, end, 'D')
    # 最早不够旧 -> 不跳过
    assert not EnhancedDuckDBDataDownloader._coverage_sufficient(
        (end, end - timedelta(days=30), 240), start, end, 'D')
