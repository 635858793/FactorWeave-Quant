"""
Data Completeness Checker Module

This module provides functionality to check the completeness of K-line data
by identifying missing dates and gaps in the data timeline.
"""

import asyncio
from loguru import logger
from datetime import datetime, timedelta
from typing import List, Dict, Set, Optional, Tuple
from dataclasses import dataclass

from ..data.models import KlineData, QueryParams
from ..database.duckdb_manager import DuckDBConnectionManager
from ..events.event_bus import EventBus
from ..events.types import DataIntegrityEvent




@dataclass
class CompletenessCheckResult:
    """Result of data completeness check"""
    symbol: str
    start_date: datetime
    end_date: datetime
    missing_dates: Set[datetime]
    completeness_percentage: Optional[float]  # 期望空=None unknown,不以0冒充
    status: str  # 'complete', 'partial', 'missing'
    latest_data_date: Optional[datetime] = None
    earliest_data_date: Optional[datetime] = None
    expected_count: int = 0
    # 'reference_bars' = 期望日期取自库内指数参考 bar (真实交易日);
    # 'weekday_approx' = 无参考数据, 仅工作日近似 (节假日会误报缺失, 明示)
    calendar_source: str = 'weekday_approx'
    # 台账 D5: 'full'=参考 bar 覆盖区间两端; 'partial'=参考 bar 只覆盖
    # 中段 (两端洞不可见); 'approx'=工作日近似 (节假日/停牌不可分)。
    # coverage != full 且无缺失时 status='unknown', 不冒充 complete。
    calendar_coverage: str = 'approx'
    unknown_dates: Set[datetime] = None
    holidays_applied: bool = False  # skip_holidays真应用(参考bar)才True
    degraded: bool = False
    evaluated: bool = True


@dataclass
class StockStatus:
    """Status information for a stock"""
    symbol: str
    name: str
    latest_date: datetime
    completeness: Optional[float]  # None=未知/故障,不以0冒充
    status: str
    missing_dates_count: int
    total_trading_days: int


class DataCompletenessChecker:
    """Service to check the completeness of K-line data"""

    def __init__(self, db_manager: DuckDBConnectionManager, event_bus: EventBus, db_path: str = None):
        self.db_manager = db_manager
        self.event_bus = event_bus
        self._cache = {}
        self._cache_ttl = 300  # 5 minutes
        # Use provided db_path or default to system database
        self.db_path = db_path or "data/databases/stock_a/stock_a_data.duckdb"  # 与资产分离落库同库, 查 analytics 库恒无 K 线表

    async def check_completeness(
        self,
        symbol: str,
        start_date: datetime,
        end_date: datetime,
        skip_weekends: bool = True,
        skip_holidays: bool = True
    ) -> CompletenessCheckResult:
        """
        Check data completeness for a single stock

        Args:
            symbol: Stock symbol
            start_date: Start date for completeness check
            end_date: End date for completeness check
            skip_weekends: Whether to skip weekends in trading calendar
            skip_holidays: Whether to skip holidays in trading calendar

        Returns:
            CompletenessCheckResult with detailed information about data completeness
        """
        if not isinstance(skip_weekends, bool) or not isinstance(skip_holidays, bool):
            raise ValueError("skip_weekends/skip_holidays须为bool")
        if start_date > end_date:
            raise ValueError("完整性检查start_date>end_date")
        try:
            existing_dates = await self._get_existing_data_dates(symbol, start_date, end_date)

            # Generate expected trading dates (真实参考 bar 优先)
            expected_dates, calendar_source, calendar_coverage, unknown_dates = \
                await self._expected_trading_dates(start_date, end_date, skip_weekends)

            # Calculate missing dates
            missing_dates = expected_dates - existing_dates
            completeness_percentage = ((len(expected_dates) - len(missing_dates)) / len(expected_dates) * 100 if expected_dates and calendar_coverage=='full' and not unknown_dates else None)

            _holidays_applied = (not skip_holidays) or calendar_source == 'reference_bars'
            _degraded = bool(skip_holidays and not _holidays_applied)
            if not expected_dates:
                status = 'unknown'
            elif len(missing_dates) == 0:
                status = 'complete' if calendar_coverage == 'full' and not unknown_dates else 'unknown'
            elif len(missing_dates) < len(expected_dates) * 0.1:  # Less than 10% missing
                status = 'partial'
            else:
                status = 'missing'

            # Get latest and earliest data dates
            latest_date = max(existing_dates) if existing_dates else None
            earliest_date = min(existing_dates) if existing_dates else None

            result = CompletenessCheckResult(
                symbol=symbol,
                start_date=start_date,
                end_date=end_date,
                missing_dates=missing_dates,
                completeness_percentage=completeness_percentage,
                status=status,
                latest_data_date=latest_date,
                earliest_data_date=earliest_date,
                expected_count=len(expected_dates),
                calendar_source=calendar_source,
                calendar_coverage=calendar_coverage,
                unknown_dates=unknown_dates,
                holidays_applied=_holidays_applied,
                degraded=_degraded,
                evaluated=bool(expected_dates) and calendar_coverage == 'full' and not unknown_dates and not _degraded
            )

            # Publish event
            self.event_bus.publish(DataIntegrityEvent(
                symbol=symbol,
                completeness=completeness_percentage,
                missing_count=len(missing_dates),
                total_count=len(expected_dates),
                status=status
            ))

            logger.info(f"Data completeness check {symbol}: {completeness_percentage} status={status}")
            return result

        except Exception as e:
            logger.error(f"Error checking completeness for {symbol}: {str(e)}")
            raise

    async def check_multiple_stocks_completeness(
        self,
        symbols: List[str],
        start_date: datetime,
        end_date: datetime,
        skip_weekends: bool = True,
        skip_holidays: bool = True
    ) -> Dict[str, CompletenessCheckResult]:
        """
        Check completeness for multiple stocks concurrently

        Args:
            symbols: List of stock symbols
            start_date: Start date for check
            end_date: End date for check
            skip_weekends: Whether to skip weekends
            skip_holidays: Whether to skip holidays

        Returns:
            Dictionary mapping symbols to their completeness results
        """
        tasks = []
        for symbol in symbols:
            task = self.check_completeness(symbol, start_date, end_date, skip_weekends, skip_holidays)
            tasks.append(task)

        results = await asyncio.gather(*tasks, return_exceptions=True)

        return_results = {}
        for i, result in enumerate(results):
            symbol = symbols[i]
            if isinstance(result, Exception):
                logger.error(f"Error checking completeness for {symbol}: {str(result)}")
                return_results[symbol] = CompletenessCheckResult(
                    symbol=symbol, start_date=start_date, end_date=end_date,
                    missing_dates=set(), completeness_percentage=None,
                    status='error', expected_count=0, unknown_dates=set(),
                    holidays_applied=False, degraded=True, evaluated=False)
                continue
            return_results[symbol] = result

        return return_results

    async def get_stock_status_batch(self, symbols: List[str], end_date: datetime) -> List[StockStatus]:
        """
        Get status information for multiple stocks

        Args:
            symbols: List of stock symbols
            end_date: End date for status check (defaults to today)

        Returns:
            List of StockStatus objects
        """
        status_list = []

        for symbol in symbols:
            try:
                # Get latest data date (查真表; db_manager 是连接管理器,
                # 无 get_latest_date, 旧调用恒 AttributeError)
                latest_date = await self.get_latest_date(symbol)

                # Get recent 30 days for completeness calculation
                start_date = end_date - timedelta(days=30)
                completeness_result = await self.check_completeness(
                    symbol, start_date, end_date, skip_holidays=True
                )

                # Estimate total trading days in the period
                trading_days = await self._estimate_trading_days_count(start_date, end_date)

                status = StockStatus(
                    symbol=symbol,
                    name="",  # To be populated by caller
                    latest_date=latest_date,  # 无数据=None, 不拿 end_date 冒充
                    completeness=completeness_result.completeness_percentage,
                    status=completeness_result.status,
                    missing_dates_count=len(completeness_result.missing_dates),
                    total_trading_days=trading_days
                )

                status_list.append(status)

            except Exception as e:
                logger.error(f"Error getting status for {symbol}: {str(e)}")
                # Add placeholder for failed stocks
                status_list.append(StockStatus(
                    symbol=symbol,
                    name="",
                    latest_date=None,
                    completeness=None,
                    status="error",
                    missing_dates_count=0,
                    total_trading_days=0
                ))

        return status_list

    async def get_missing_data_report(
        self,
        symbols: List[str],
        start_date: datetime,
        end_date: datetime,
        threshold: float = 0.1  # Only show stocks with more than 10% missing data
    ) -> Dict[str, Dict]:
        """
        Generate a detailed missing data report

        Args:
            symbols: List of stock symbols
            start_date: Start date for report
            end_date: End date for report
            threshold: Minimum missing percentage to include in report

        Returns:
            Dictionary with detailed missing data information
        """
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
            raise ValueError(f"threshold须为[0,1]有限数: {threshold!r}")
        import math as _m
        if not _m.isfinite(float(threshold)) or not (0 <= float(threshold) <= 1):
            raise ValueError(f"threshold须为[0,1]有限数: {threshold!r}")
        completeness_results = await self.check_multiple_stocks_completeness(
            symbols, start_date, end_date, skip_holidays=True
        )

        report = {}

        for symbol, result in completeness_results.items():
            _pct = result.completeness_percentage
            if result.status != 'complete' or (_pct is not None and _pct < (1 - threshold) * 100):
                missing_dates_list = sorted(list(result.missing_dates))

                # Group missing dates by contiguous periods
                missing_periods = self._group_missing_dates(missing_dates_list)

                report[symbol] = {
                    'completeness': result.completeness_percentage,
                    'missing_count': len(missing_dates_list),
                    'total_trading_days': result.expected_count,
                    'missing_periods': missing_periods,
                    'latest_date': result.latest_data_date,
                    'earliest_date': result.earliest_data_date,
                    'status': result.status,
                    'unknown_count': len(result.unknown_dates or set()),
                    'calendar_coverage': result.calendar_coverage,
                    'holidays_applied': getattr(result, 'holidays_applied', False),
                    'degraded': getattr(result, 'degraded', False),
                    'evaluated': getattr(result, 'evaluated', result.status == 'complete'),
                }

        return report

    # 参考指数: 其 bar 日期即真实交易日 (库内已有数据, 非编造日历)
    _REFERENCE_SYMBOLS = ('000001.SH', '399001.SZ', '000300.SH', '399006.SZ')

    def _query_dates(self, query, params):
        with self.db_manager.get_connection(self.db_path) as conn:
            return conn.execute(query, params).fetchall()

    async def get_latest_date(self, symbol: str, frequency: str = '1d') -> Optional[datetime]:
        """查 historical_kline_data 最新 timestamp; 表不存在/无数据=None,
        查询异常向上抛 (调用方不得把异常当无数据/已最新)。"""
        rows = self._query_dates(
            "SELECT MAX(timestamp) FROM historical_kline_data "
            "WHERE symbol = ? AND frequency = ?", (symbol, frequency))
        if rows and rows[0][0] is not None:
            v = rows[0][0]
            return v if isinstance(v, datetime) else datetime.fromisoformat(str(v))
        return None

    async def get_earliest_date(self, symbol: str, frequency: str = '1d') -> Optional[datetime]:
        rows = self._query_dates(
            "SELECT MIN(timestamp) FROM historical_kline_data "
            "WHERE symbol = ? AND frequency = ?", (symbol, frequency))
        if rows and rows[0][0] is not None:
            v = rows[0][0]
            return v if isinstance(v, datetime) else datetime.fromisoformat(str(v))
        return None

    async def _get_existing_data_dates(self, symbol: str, start_date: datetime, end_date: datetime,
                                       frequency: str = '1d') -> Set[datetime]:
        """已有 bar 日期 (日期粒度归一到零点; 真表 historical_kline_data,
        旧实现查不存在的 kline_data/datetime 列恒抛错)。"""
        rows = self._query_dates(
            "SELECT DISTINCT CAST(timestamp AS DATE) FROM historical_kline_data "
            "WHERE symbol = ? AND frequency = ? "
            "AND CAST(timestamp AS DATE) >= ? AND CAST(timestamp AS DATE) <= ?",
            (symbol, frequency, start_date.date(), end_date.date()))
        out = set()
        for (v,) in rows:
            if v is None:
                continue
            d = v.date() if isinstance(v, datetime) else v
            out.add(datetime(d.year, d.month, d.day))
        return out

    async def _expected_trading_dates(self, start_date, end_date, skip_weekends=True):
        """期望交易日: 优先库内参考指数真实 bar 日期; 无参考数据才退
        工作日近似并明示 calendar_source (旧实现编造元旦/国庆假日表,
        春节/清明等全漏, 完整性数字不可信)。"""
        try:
            placeholders = ','.join('?' * len(self._REFERENCE_SYMBOLS))
            rows = self._query_dates(
                f"SELECT DISTINCT CAST(timestamp AS DATE) FROM historical_kline_data "
                f"WHERE symbol IN ({placeholders}) AND frequency = '1d' "
                f"AND CAST(timestamp AS DATE) >= ? AND CAST(timestamp AS DATE) <= ?",
                (*self._REFERENCE_SYMBOLS, start_date.date(), end_date.date()))
            dates = set()
            for (v,) in rows:
                if v is None:
                    continue
                d = v.date() if isinstance(v, datetime) else v
                dates.add(datetime(d.year, d.month, d.day))
            if dates:
                weekdays = await self._generate_trading_calendar(
                    start_date, end_date, skip_weekends, False)
                unknown = weekdays - dates
                # 参考 bar 两端未覆盖的工作日 = 洞不可见区; 中段非参考日
                # 多为节假日, 不算 unknown。两端各容忍连续节假日 <=10 工作日
                edge_unknown = {d for d in unknown
                                if d < min(dates) or d > max(dates)}
                coverage = 'full' if not edge_unknown else 'partial'  # 边缘未知不得complete
                return dates, 'reference_bars', coverage, edge_unknown
        except Exception as e:
            logger.warning(f"参考交易日查询失败, 退工作日近似: {e}")
        dates = await self._generate_trading_calendar(
            start_date, end_date, skip_weekends, False)
        return dates, 'weekday_approx', 'approx', set()

    async def _generate_trading_calendar(
        self,
        start_date: datetime,
        end_date: datetime,
        skip_weekends: bool,
        skip_holidays: bool
    ) -> Set[datetime]:
        """
        Generate trading calendar for the date range

        Args:
            start_date: Start date
            end_date: End date
            skip_weekends: Whether to skip weekends
            skip_holidays: Whether to skip holidays

        Returns:
            Set of expected trading dates
        """
        trading_dates = set()
        # 日期粒度归一: 带时刻的 start/end 旧实现生成带时刻集合,
        # 与库内零点日期永不相等 -> 全报缺失
        current_date = datetime(start_date.year, start_date.month, start_date.day)
        end_day = datetime(end_date.year, end_date.month, end_date.day)

        while current_date <= end_day:
            # Skip weekends if requested
            if skip_weekends and current_date.weekday() >= 5:  # Saturday=5, Sunday=6
                current_date += timedelta(days=1)
                continue

            # 节假日无真实日历源: 不编造假日表 (skip_holidays 保留兼容,
            # 真实交易日走 _expected_trading_dates 参考 bar)
            trading_dates.add(current_date)
            current_date += timedelta(days=1)

        return trading_dates

    def _group_missing_dates(self, missing_dates: List[datetime]) -> List[Dict]:
        """
        Group missing dates into contiguous periods

        Args:
            missing_dates: List of sorted missing dates

        Returns:
            List of dictionaries with period info
        """
        if not missing_dates:
            return []

        periods = []
        current_period_start = missing_dates[0]
        previous_date = missing_dates[0]

        for date in missing_dates[1:]:
            if (date - previous_date).days > 1:  # Gap found
                periods.append({
                    'start': current_period_start,
                    'end': previous_date,
                    'duration': (previous_date - current_period_start).days + 1
                })
                current_period_start = date
            previous_date = date

        # Add the last period
        periods.append({
            'start': current_period_start,
            'end': previous_date,
            'duration': (previous_date - current_period_start).days + 1
        })

        return periods

    async def _estimate_trading_days_count(self, start_date: datetime, end_date: datetime) -> int:
        """
        Estimate the number of trading days in a period

        Args:
            start_date: Start date
            end_date: End date

        Returns:
            Estimated number of trading days
        """
        # 工作日计数 (近似上限; 旧式 years*250 对 30 天只给 20,
        # 且与 expected_count 口径不一致)
        d = datetime(start_date.year, start_date.month, start_date.day)
        end_day = datetime(end_date.year, end_date.month, end_date.day)
        n = 0
        while d <= end_day:
            if d.weekday() < 5:
                n += 1
            d += timedelta(days=1)
        return n

    def clear_cache(self):
        """Clear the internal cache"""
        self._cache.clear()
        logger.info("Data completeness checker cache cleared")

    def get_cache_stats(self) -> Dict:
        """Get cache statistics"""
        return {
            'cache_size': len(self._cache),
            'cache_ttl': self._cache_ttl
        }