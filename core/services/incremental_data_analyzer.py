"""
Incremental Data Analyzer Module

This module provides intelligent incremental download analysis by identifying
missing data ranges and generating optimal download plans.
"""

import asyncio
from loguru import logger
from datetime import datetime, timedelta
from typing import List, Dict, Set, Optional, Tuple
from dataclasses import dataclass
from enum import Enum

from ..data.models import QueryParams
from ..database.duckdb_manager import DuckDBConnectionManager
from ..events.event_bus import EventBus
from ..events.types import DataAnalysisEvent
from .data_completeness_checker import DataCompletenessChecker




class DownloadStrategy(Enum):
    """Download strategies for incremental updates"""
    LATEST_ONLY = "latest_only"  # Only download latest trading days
    MISSING_ONLY = "missing_only"  # Only download missing data
    GAP_FILL = "gap_fill"  # Fill all gaps in the data
    SMART_FILL = "smart_fill"  # Fill gaps based on data importance


@dataclass
class IncrementalAnalysisResult:
    """Result of incremental data analysis"""
    symbol: str
    download_strategy: DownloadStrategy
    download_range: Tuple[datetime, datetime]
    missing_dates: Set[datetime]
    skip_download: bool
    skip_reason: str
    estimated_records: int
    confidence_level: float
    analysis_timestamp: datetime
    # 中间洞逐段下载段 (start,end) 列表; 单区间时为 [download_range]
    download_segments: List[Tuple[datetime, datetime]] = None

    def __post_init__(self):
        if self.download_segments is None:
            self.download_segments = [self.download_range]


@dataclass
class DownloadPlan:
    """Download plan for multiple stocks"""
    total_symbols: int
    symbols_to_download: List[str]
    symbols_to_skip: List[str]
    symbols_to_skip_reason: Dict[str, str]
    total_missing_dates: int
    estimated_total_records: int
    download_ranges: Dict[str, Tuple[datetime, datetime]]
    analysis_timestamp: datetime
    # 分析异常的标的 (计失败, 不计 skip 冒充已最新/完成)
    failed_symbols: Dict[str, str] = None
    download_segments: Dict[str, List[Tuple[datetime, datetime]]] = None
    missing_dates_by_symbol: Dict[str, Set[datetime]] = None

    def __post_init__(self):
        if self.failed_symbols is None:
            self.failed_symbols = {}
        if self.download_segments is None:
            self.download_segments = {k: [v] for k, v in self.download_ranges.items()}
        if self.missing_dates_by_symbol is None:
            self.missing_dates_by_symbol = {}


@dataclass
class GapFillPlan:
    """Plan for filling data gaps"""
    symbol: str
    gap_periods: List[Dict]  # List of gap period dictionaries
    filling_strategy: str
    estimated_records: int
    priority: int  # 1=high, 2=medium, 3=low


class IncrementalDataAnalyzer:
    """Service for analyzing incremental download requirements"""

    def __init__(self, db_manager: DuckDBConnectionManager, event_bus: EventBus, completeness_checker: DataCompletenessChecker):
        self.db_manager = db_manager
        self.event_bus = event_bus
        self.completeness_checker = completeness_checker

        # Configuration
        self.default_strategy = DownloadStrategy.LATEST_ONLY
        self.latest_days_to_download = 7  # Default: download last 7 days
        self.gap_fill_threshold = 30  # Maximum days to fill in one gap
        # 日常增量常只有 1-9 条新 bar; 旧阈值 10 把日常更新全挡掉报完成
        self.min_records_threshold = 1

    async def analyze_incremental_requirements(
        self,
        symbols: List[str],
        end_date: datetime,
        strategy: DownloadStrategy = None,
        skip_weekends: bool = True,
        skip_holidays: bool = True
    ) -> DownloadPlan:
        """
        Analyze incremental download requirements for multiple stocks

        Args:
            symbols: List of stock symbols to analyze
            end_date: End date for analysis (usually current date)
            strategy: Download strategy to use
            skip_weekends: Whether to skip weekends in calculations
            skip_holidays: Whether to skip holidays in calculations

        Returns:
            DownloadPlan with detailed analysis results
        """
        if strategy is None:
            strategy = self.default_strategy

        logger.info(f"Starting incremental analysis for {len(symbols)} stocks with strategy: {strategy.value}")

        symbols_to_download = []
        symbols_to_skip = []
        symbols_to_skip_reason = {}
        failed_symbols = {}
        download_ranges = {}
        download_segments = {}
        missing_by_symbol = {}
        total_missing_dates = 0
        estimated_total_records = 0

        analysis_timestamp = datetime.now()

        # Analyze each symbol
        analysis_tasks = []
        for symbol in symbols:
            task = self._analyze_single_symbol(
                symbol, end_date, strategy, skip_weekends, skip_holidays
            )
            analysis_tasks.append(task)

        results = await asyncio.gather(*analysis_tasks, return_exceptions=True)

        for i, result in enumerate(results):
            symbol = symbols[i]
            if isinstance(result, Exception):
                # 异常 != 已最新: 计失败, 禁止计 skip 让上层报完成
                logger.error(f"Error analyzing {symbol}: {str(result)}")
                failed_symbols[symbol] = f"Analysis failed: {str(result)}"
                continue

            if result.skip_download:
                symbols_to_skip.append(symbol)
                symbols_to_skip_reason[symbol] = result.skip_reason
            else:
                symbols_to_download.append(symbol)
                download_ranges[symbol] = result.download_range
                download_segments[symbol] = list(result.download_segments or [result.download_range])
                missing_by_symbol[symbol] = set(result.missing_dates or set())
                total_missing_dates += len(result.missing_dates)
                estimated_total_records += result.estimated_records

        # Create download plan
        download_plan = DownloadPlan(
            total_symbols=len(symbols),
            symbols_to_download=symbols_to_download,
            symbols_to_skip=symbols_to_skip,
            symbols_to_skip_reason=symbols_to_skip_reason,
            total_missing_dates=total_missing_dates,
            estimated_total_records=estimated_total_records,
            download_ranges=download_ranges,
            analysis_timestamp=analysis_timestamp,
            failed_symbols=failed_symbols,
            download_segments=download_segments,
            missing_dates_by_symbol=missing_by_symbol
        )

        # Publish analysis event
        self.event_bus.publish(DataAnalysisEvent(
            symbol="batch",
            analysis_type="incremental_requirements",
            total_symbols=len(symbols),
            symbols_to_download=len(symbols_to_download),
            symbols_to_skip=len(symbols_to_skip),
            estimated_records=estimated_total_records,
            strategy=strategy.value
        ))

        logger.info(f"Incremental analysis completed. Download: {len(symbols_to_download)}, Skip: {len(symbols_to_skip)}")
        return download_plan

    async def _get_latest_date(self, symbol: str):
        """最新 bar 日期。注入的 db_manager 是 DuckDBConnectionManager
        (无 get_latest_date), 旧调用恒 AttributeError -> 全标的异常
        -> 计 skip -> 智能增量永远不下载还报完成。改走完整性检查器
        查真表; 兼容真有 get_latest_date 的注入对象。"""
        checker = self.completeness_checker
        if checker is not None and hasattr(checker, 'get_latest_date'):
            return await checker.get_latest_date(symbol)
        fn = getattr(self.db_manager, 'get_latest_date', None)
        if fn is None:
            raise RuntimeError(
                'db_manager/completeness_checker 均无 get_latest_date, '
                '无法判断增量范围 (不假装已最新)')
        result = fn(symbol)
        if asyncio.iscoroutine(result):
            result = await result
        return result

    async def _gap_window_start(self, symbol, end_date):
        """中间洞扫描起点: 已有数据最早日 (上市前不算洞), 上限回望10年。"""
        floor = end_date - timedelta(days=3650)
        checker = self.completeness_checker
        if checker is not None and hasattr(checker, 'get_earliest_date'):
            earliest = await checker.get_earliest_date(symbol)
            if earliest is not None:
                return max(floor, earliest)
        return floor

    async def _analyze_single_symbol(
        self,
        symbol: str,
        end_date: datetime,
        strategy: DownloadStrategy,
        skip_weekends: bool,
        skip_holidays: bool
    ) -> IncrementalAnalysisResult:
        """
        Analyze incremental requirements for a single symbol

        Args:
            symbol: Stock symbol
            end_date: End date for analysis
            strategy: Download strategy
            skip_weekends: Whether to skip weekends
            skip_holidays: Whether to skip holidays

        Returns:
            IncrementalAnalysisResult with analysis results
        """
        try:
            # Get latest data date
            latest_date = await self._get_latest_date(symbol)

            # If no data exists, download from start to end
            if latest_date is None:
                return IncrementalAnalysisResult(
                    symbol=symbol,
                    download_strategy=strategy,
                    download_range=(end_date - timedelta(days=365), end_date),  # Last year
                    missing_dates=set(),
                    skip_download=False,
                    skip_reason="",
                    estimated_records=252,
                    confidence_level=0.9,
                    analysis_timestamp=datetime.now()
                )

            if latest_date.date() > end_date.date():
                raise ValueError(f"{symbol}最新bar在未来 {latest_date} > {end_date},隔离拒绝当已最新")
            if latest_date.date() == end_date.date() and strategy == DownloadStrategy.LATEST_ONLY:
                # skip前核覆盖/中间洞/身份:完整性未核实不skip、不给1.0
                _checker = self.completeness_checker
                if _checker is None or not hasattr(_checker, 'check_completeness'):
                    return IncrementalAnalysisResult(
                        symbol=symbol, download_strategy=strategy,
                        download_range=(latest_date, end_date), missing_dates=set(),
                        skip_download=False,
                        skip_reason="latest==end但完整性未核实,保守重下末日",
                        estimated_records=1, confidence_level=0.5,
                        analysis_timestamp=datetime.now())
                _window = await self._gap_window_start(symbol, end_date)
                _comp = await _checker.check_completeness(
                    symbol, _window, end_date, skip_weekends, skip_holidays)
                _comp_symbol = getattr(_comp, 'symbol', None)
                from core.symbol_identity import symbols_match as _sm
                if _comp_symbol is not None and not _sm(_comp_symbol, symbol):
                    raise ValueError(f"完整性结果身份{_comp_symbol}与{symbol}不一致")
                _missing = set(getattr(_comp, 'missing_dates', set()) or set())
                _evaluated = getattr(_comp, 'evaluated', None)
                if _evaluated is None:
                    _evaluated = getattr(_comp, 'status', None) == 'complete'
                if _missing or not _evaluated or getattr(_comp, 'degraded', False):
                    _start = min(_missing) if _missing else latest_date
                    return IncrementalAnalysisResult(
                        symbol=symbol, download_strategy=strategy,
                        download_range=(_start, end_date), missing_dates=_missing,
                        skip_download=False,
                        skip_reason=f"latest==end但中间洞/未评估 status={getattr(_comp,'status',None)} missing={len(_missing)}",
                        estimated_records=max(1, len(_missing)),
                        confidence_level=0.6 if _missing else 0.5,
                        download_segments=self._segments_from_missing(_missing) or [(_start, end_date)],
                        analysis_timestamp=datetime.now())
                return IncrementalAnalysisResult(
                    symbol=symbol, download_strategy=strategy,
                    download_range=(latest_date, latest_date), missing_dates=set(),
                    skip_download=True,
                    skip_reason="Data is already up to date (completeness verified)",
                    estimated_records=0, confidence_level=0.95,
                    analysis_timestamp=datetime.now())

            # Determine download range based on strategy
            download_range, missing_dates, download_segments = await self._calculate_download_range(
                symbol, latest_date, end_date, strategy, skip_weekends, skip_holidays
            )

            # Estimate records count
            estimated_records = (len(missing_dates) if missing_dates else
                                 await self._estimate_records_count(download_range, skip_weekends, skip_holidays))

            # Skip if too few records to download
            if estimated_records < self.min_records_threshold:
                return IncrementalAnalysisResult(
                    symbol=symbol,
                    download_strategy=strategy,
                    download_range=download_range,
                    missing_dates=missing_dates,
                    skip_download=True,
                    skip_reason=f"Only {estimated_records} records to download (threshold: {self.min_records_threshold})",
                    estimated_records=estimated_records,
                    confidence_level=0.8,
                    download_segments=download_segments,
                    analysis_timestamp=datetime.now()
                )

            # Check if download range is reasonable
            days_diff = (download_range[1] - download_range[0]).days
            if days_diff > 365:  # More than a year
                logger.warning(f"Large download range detected for {symbol}: {days_diff} days")

            return IncrementalAnalysisResult(
                symbol=symbol,
                download_strategy=strategy,
                download_range=download_range,
                missing_dates=missing_dates,
                skip_download=False,
                skip_reason="",
                estimated_records=estimated_records,
                confidence_level=0.9,
                download_segments=download_segments,
                analysis_timestamp=datetime.now()
            )

        except Exception as e:
            logger.error(f"Error analyzing {symbol}: {str(e)}")
            raise

    def _segments_from_missing(self, missing_dates):
        """缺失日 -> 逐段下载段: 连续日合并, 单段上限 gap_fill_threshold 天。
        此前计划分段在执行层被压成单区间 (min缺失..end), 已有数据被
        整段重下且超长洞无法逐段控制。"""
        if not missing_dates:
            return []
        cap = max(1, int(self.gap_fill_threshold or 30))
        days = sorted({datetime(d.year, d.month, d.day) for d in missing_dates})
        segments, start, prev = [], days[0], days[0]
        for d in days[1:]:
            if (d - prev).days == 1 and (d - start).days < cap:
                prev = d
                continue
            segments.append((start, prev))
            start = prev = d
        segments.append((start, prev))
        return segments

    async def _calculate_download_range(
        self,
        symbol: str,
        latest_date: datetime,
        end_date: datetime,
        strategy: DownloadStrategy,
        skip_weekends: bool,
        skip_holidays: bool
    ) -> Tuple[Tuple[datetime, datetime], Set[datetime]]:
        """
        Calculate the optimal download range based on strategy

        Args:
            symbol: Stock symbol
            latest_date: Latest data date
            end_date: End date for analysis
            strategy: Download strategy
            skip_weekends: Whether to skip weekends
            skip_holidays: Whether to skip holidays

        Returns:
            Tuple of (download_range, missing_dates)
        """
        if strategy == DownloadStrategy.LATEST_ONLY:
            # 从最新 bar 次日补到 end: 旧式 max(end-7天, latest+1)
            # 在 latest 落后 >7 天时把中间缺口永久跳过
            start_date = latest_date + timedelta(days=1)

        elif strategy == DownloadStrategy.MISSING_ONLY:
            # Check for missing data and fill gaps
            # 查近一年窗口内的洞 (只查 latest..end 查不到历史洞)
            window_start = await self._gap_window_start(symbol, end_date)
            completeness_result = await self.completeness_checker.check_completeness(
                symbol, window_start, end_date, skip_weekends, skip_holidays
            )
            start_date = min(completeness_result.missing_dates) if completeness_result.missing_dates else latest_date + timedelta(days=1)
            missing_dates = completeness_result.missing_dates

            return (start_date, end_date), missing_dates, self._segments_from_missing(missing_dates) or [(start_date, end_date)]

        elif strategy == DownloadStrategy.GAP_FILL:
            # Fill all gaps in the data
            window_start = await self._gap_window_start(symbol, end_date)
            completeness_result = await self.completeness_checker.check_completeness(
                symbol, window_start, end_date, skip_weekends, skip_holidays
            )
            start_date = min(completeness_result.missing_dates) if completeness_result.missing_dates else latest_date + timedelta(days=1)
            missing_dates = completeness_result.missing_dates

            return (start_date, end_date), missing_dates, self._segments_from_missing(missing_dates) or [(start_date, end_date)]

        elif strategy == DownloadStrategy.SMART_FILL:
            # Fill gaps based on importance (recent gaps filled first)
            gap_fill_plan = await self._create_gap_fill_plan(symbol, latest_date, end_date)
            if gap_fill_plan.gap_periods:
                start_date = gap_fill_plan.gap_periods[0]['start']
                missing_dates = set()
                for period in gap_fill_plan.gap_periods:
                    current_date = period['start']
                    while current_date <= period['end']:
                        missing_dates.add(current_date)
                        current_date += timedelta(days=1)
            else:
                start_date = latest_date + timedelta(days=1)
                missing_dates = set()

            return (start_date, end_date), missing_dates, self._segments_from_missing(missing_dates) or [(start_date, end_date)]

        else:
            raise ValueError(f"Unknown download strategy: {strategy}")

        # For strategies without detailed gap analysis, estimate missing dates
        missing_dates = await self._estimate_missing_dates(symbol, start_date, end_date, skip_weekends, skip_holidays)

        return (start_date, end_date), missing_dates, [(start_date, end_date)]

    async def _create_gap_fill_plan(self, symbol: str, latest_date: datetime, end_date: datetime) -> GapFillPlan:
        """
        Create a gap fill plan based on data importance

        Args:
            symbol: Stock symbol
            latest_date: Latest data date
            end_date: End date for analysis

        Returns:
            GapFillPlan with gap filling strategy
        """
        # Get missing data report
        missing_report = await self.completeness_checker.get_missing_data_report(
            [symbol], await self._gap_window_start(symbol, end_date),
            end_date, threshold=0.0  # 小洞也补, 1%阈值漏2-3天/年
        )

        if symbol not in missing_report:
            return GapFillPlan(symbol=symbol, gap_periods=[],
                               filling_strategy="no_gaps", estimated_records=0, priority=3)
        if missing_report[symbol].get('status') in ('unknown', 'error'):
            # 查不清不得当无缺口: 明示未判定,整窗保守补
            return GapFillPlan(symbol=symbol,
                               gap_periods=[{'start': await self._gap_window_start(symbol, end_date), 'end': end_date}],
                               filling_strategy="unknown_unjudged",
                               estimated_records=missing_report[symbol].get('missing_count', 0),
                               priority=2)

        gap_info = missing_report[symbol]
        # gap_fill_threshold 接线: 单段最大填充天数, 超长洞分段逐段补
        # (此前配置只写不读, UI/调度改阈值无任何效果)
        gap_periods = []
        _cap = max(1, int(self.gap_fill_threshold or 30))
        for _g in gap_info['missing_periods']:
            _start, _end = _g['start'], _g['end']
            while _start <= _end:
                _chunk_end = min(_end, _start + timedelta(days=_cap - 1))
                gap_periods.append({**_g, 'start': _start, 'end': _chunk_end})
                _start = _chunk_end + timedelta(days=1)

        # Prioritize recent gaps
        priority = 1 if gap_periods and end_date - max(g['end'] for g in gap_periods) < timedelta(days=30) else 2
        if len(gap_periods) > 3:
            priority = 3

        return GapFillPlan(
            symbol=symbol,
            gap_periods=gap_periods,
            filling_strategy="importance_based",
            estimated_records=gap_info['missing_count'],
            priority=priority
        )

    async def _estimate_missing_dates(
        self,
        symbol: str,
        start_date: datetime,
        end_date: datetime,
        skip_weekends: bool,
        skip_holidays: bool
    ) -> Set[datetime]:
        """
        Estimate missing dates in the download range

        Args:
            symbol: Stock symbol
            start_date: Start date for analysis
            end_date: End date for analysis
            skip_weekends: Whether to skip weekends
            skip_holidays: Whether to skip holidays

        Returns:
            Set of estimated missing dates
        """
        # Get existing dates in the range
        existing_dates = await self.completeness_checker._get_existing_data_dates(symbol, start_date, end_date)

        # 台账 D5: 与 checker 同口径走参考 bar; 工作日近似下节假日
        # 必误报缺失, unknown 不触发下载 (返回空, 不冒充真缺失)
        expected_dates, source, coverage, _unknown = \
            await self.completeness_checker._expected_trading_dates(
                start_date, end_date, skip_weekends)
        if source != 'reference_bars':
            return set()
        return expected_dates - existing_dates

    async def _estimate_records_count(
        self,
        download_range: Tuple[datetime, datetime],
        skip_weekends: bool,
        skip_holidays: bool
    ) -> int:
        """
        Estimate the number of records to download

        Args:
            download_range: (start_date, end_date) tuple
            skip_weekends: Whether to skip weekends
            skip_holidays: Whether to skip holidays

        Returns:
            Estimated number of records
        """
        start_date, end_date = download_range
        # 工作日计数: 旧式 years*250*0.8 对 7 天范围只估 3 条,
        # 叠加阈值 10 把日常增量全挡掉
        d = datetime(start_date.year, start_date.month, start_date.day)
        end_day = datetime(end_date.year, end_date.month, end_date.day)
        n = 0
        while d <= end_day:
            if not skip_weekends or d.weekday() < 5:
                n += 1
            d += timedelta(days=1)
        return n

    async def get_update_priority_analysis(
        self,
        symbols: List[str],
        end_date: datetime
    ) -> List[Tuple[str, int, str]]:
        """
        Analyze and prioritize symbols for update

        Args:
            symbols: List of stock symbols
            end_date: End date for analysis

        Returns:
            List of tuples (symbol, priority, reason)
        """
        priority_list = []

        for symbol in symbols:
            try:
                latest_date = await self._get_latest_date(symbol)
                days_since_latest = (end_date - latest_date).days if latest_date else float('inf')

                # Priority scoring(未来日期=数据异常,最高优先核查)
                if days_since_latest < -1:
                    priority = 1
                    reason = "Latest date in future (data anomaly)"
                elif days_since_latest > 7:
                    priority = 1  # High priority
                    reason = "Data is more than 7 days old"
                elif days_since_latest > 3:
                    priority = 2  # Medium priority
                    reason = "Data is 3-7 days old"
                elif days_since_latest > 1:
                    priority = 3  # Low priority
                    reason = "Data is 1-3 days old"
                else:
                    priority = 4  # No priority needed
                    reason = "Data is up to date"

                priority_list.append((symbol, priority, reason))

            except Exception as e:
                logger.error(f"Error analyzing priority for {symbol}: {str(e)}")
                priority_list.append((symbol, 1, f"Error (unknown, not up-to-date): {str(e)}"))

        # Sort by priority (1=high, 4=low)
        priority_list.sort(key=lambda x: x[1])

        return priority_list

    def set_download_strategy(self, strategy: DownloadStrategy):
        """Set the default download strategy"""
        self.default_strategy = strategy
        logger.info(f"Download strategy set to: {strategy.value}")

    def set_latest_days_to_download(self, days: int):
        """Set the number of days to download for latest_only strategy"""
        self.latest_days_to_download = days
        logger.info(f"Latest days to download set to: {days}")

    def set_gap_fill_threshold(self, days: int):
        """Set the maximum days to fill in one gap"""
        self.gap_fill_threshold = max(1, int(days))
        logger.info(f"Gap fill threshold set to: {days}")

    def set_min_records_threshold(self, threshold: int):
        """Set the minimum records threshold for download"""
        self.min_records_threshold = threshold
        logger.info(f"Minimum records threshold set to: {threshold}")