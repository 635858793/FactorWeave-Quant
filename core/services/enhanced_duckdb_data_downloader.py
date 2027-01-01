"""
增强DuckDB数据下载服务

专门用于替代FactorWeave-Quant的数据下载功能，提供：
1. 历史K线数据下载和存储
2. 基本面数据下载和存储
3. 实时数据缓存和管理
4. 数据质量验证和清洗
5. 智能增量更新
6. 多数据源聚合

作者: FactorWeave-Quant 开发团队
版本: 2.0.0
日期: 2025
"""

import asyncio
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any, Union, Set, Tuple
import pandas as pd
import json
from loguru import logger
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from enum import Enum

from ..database.duckdb_manager import get_connection_manager
from ..database.duckdb_operations import get_duckdb_operations
from ..database.table_manager import DynamicTableManager, DEFAULT_FINANCIAL_PLUGIN
from ..plugin_types import AssetType, DataType
from ..tet_data_pipeline import StandardQuery, TETDataPipeline
from ..data_source_router import DataSourceRouter
from ..asset_database_manager import AssetSeparatedDatabaseManager
from .uni_plugin_data_manager import UniPluginDataManager
from .incremental_data_analyzer import IncrementalDataAnalyzer, DownloadStrategy
from .data_completeness_checker import DataCompletenessChecker
from .incremental_update_recorder import IncrementalUpdateRecorder, UpdateType, UpdateStatus

logger = logger.bind(module=__name__)


class EnhancedDuckDBDataDownloader:
    """
    增强DuckDB数据下载器

    替代FactorWeave-Quant的核心数据获取功能，通过TET框架和插件系统
    实现多数据源的数据下载、存储和管理。新增智能增量下载功能。
    """

    def __init__(self, uni_plugin_manager: UniPluginDataManager,
                 tet_pipeline: TETDataPipeline = None,
                 data_source_router: DataSourceRouter = None,
                 incremental_analyzer: IncrementalDataAnalyzer = None,
                 completeness_checker: DataCompletenessChecker = None,
                 update_recorder: IncrementalUpdateRecorder = None):
        self.uni_plugin_manager = uni_plugin_manager
        self.tet_pipeline = tet_pipeline
        self.data_source_router = data_source_router
        self.incremental_analyzer = incremental_analyzer
        self.completeness_checker = completeness_checker
        self.update_recorder = update_recorder

        self.duckdb_manager = get_connection_manager()
        self.duckdb_operations = get_duckdb_operations()
        self.table_manager = DynamicTableManager()

        # 资产分离数据库管理器
        self.asset_db_manager = AssetSeparatedDatabaseManager.get_instance()

        # 确保数据库目录存在（路径由 asset_db_manager 锚定数据根）
        for asset_type in AssetType:
            db_path = self.asset_db_manager.get_database_path(asset_type)
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)

        # 配置参数
        self.config = {
            'batch_size': 100,
            'max_workers': 5,
            'retry_count': 3,
            'retry_delay': 1.0,
            'timeout': 30.0,
            'skip_weekends': True,
            'skip_holidays': True,
            'conflict_resolution': 'replace'
        }

        # 下载缓存
        self._download_cache = {}
        self.executor = ThreadPoolExecutor(max_workers=self.config['max_workers'])

        logger.info("EnhancedDuckDBDataDownloader 初始化完成")

    async def _retry_async_with_backoff(
        self,
        coro_func,
        max_retries: int = 3,
        initial_delay: float = 2.0,
        backoff_factor: float = 1.5,
        timeout: float = 30.0
    ):
        last_exception = None
        delay = initial_delay
        for attempt in range(max_retries):
            try:
                return await asyncio.wait_for(coro_func(), timeout=timeout)
            except asyncio.TimeoutError:
                last_exception = TimeoutError(f"操作超时 (>{timeout}秒)")
                logger.warning(f"请求超时 (尝试 {attempt + 1}/{max_retries})")
            except Exception as e:
                last_exception = e
                error_str = str(e).lower()
                is_transient = any(kw in error_str for kw in [
                    'connection', 'timeout', 'disconnect', 'refused',
                    'reset', 'broken pipe', 'timed out', 'aborted',
                    'closed connection', 'without response'
                ])
                if not is_transient and attempt < max_retries - 1:
                    raise
                logger.warning(f"下载请求失败 (尝试 {attempt + 1}/{max_retries}): {e}")
            if attempt < max_retries - 1:
                logger.info(f"等待 {delay:.1f} 秒后重试...")
                await asyncio.sleep(delay)
                delay *= backoff_factor
        raise last_exception

    async def download_historical_kline_data(self,
                                             symbols: List[str],
                                             period: str = 'D',
                                             start_date: Optional[datetime] = None,
                                             end_date: Optional[datetime] = None,
                                             asset_type: AssetType = AssetType.STOCK_A,
                                             force_update: bool = False) -> Dict[str, pd.DataFrame]:
        """
        下载历史K线数据到DuckDB

        Args:
            symbols: 股票代码列表
            period: 周期 (D, W, M, 1m, 5m, 15m, 30m, 60m)
            start_date: 开始日期
            end_date: 结束日期
            asset_type: 资产类型
            force_update: 强制更新

        Returns:
            Dict[symbol, DataFrame]: 下载的数据
        """
        logger.info(f"开始下载历史K线数据: {len(symbols)}只股票, 周期={period}")

        # 设置默认日期范围
        if not end_date:
            end_date = datetime.now()
        if not start_date:
            start_date = end_date - timedelta(days=365 * 2)  # 默认2年数据

        results = {}

        # Phase 1: 批量获取覆盖统计 (最新/最早/条数)
        coverage = {}
        if not force_update:
            coverage = await self._get_coverage_batch(symbols, period, asset_type)

        for symbol in symbols:
            try:
                # 检查是否需要更新
                if not force_update:
                    cov = coverage.get(symbol)
                    if cov and self._coverage_sufficient(cov, start_date, end_date, period):
                        logger.debug(f"股票 {symbol} 覆盖完整，跳过下载")
                        continue

                # 通过TET框架获取数据
                query = StandardQuery(
                    symbol=symbol,
                    data_type=DataType.HISTORICAL_KLINE,
                    asset_type=asset_type,
                    start_date=start_date,
                    end_date=end_date,
                    extra_params={'period': period}
                )

                context = self.uni_plugin_manager.create_request_context(query)
                data = await self.uni_plugin_manager.execute_data_request(context)

                if data is not None and not data.empty:
                    # 数据质量验证
                    cleaned_data = self._validate_and_clean_kline_data(data, symbol)

                    if not cleaned_data.empty:
                        # 存储到DuckDB
                        await self._store_kline_data_to_duckdb(cleaned_data, symbol, period, asset_type)
                        results[symbol] = cleaned_data
                        logger.info(f"成功下载并存储 {symbol} K线数据: {len(cleaned_data)} 条")
                    else:
                        logger.warning(f"股票 {symbol} 数据质量验证失败")
                else:
                    logger.warning(f"未获取到股票 {symbol} 的K线数据")

            except Exception as e:
                logger.error(f"下载股票 {symbol} K线数据失败: {e}")

        logger.info(f"历史K线数据下载完成: 成功 {len(results)}/{len(symbols)} 只股票")
        return results

    async def download_fundamental_data(self,
                                        symbols: List[str],
                                        data_types: List[str] = None,
                                        asset_type: AssetType = AssetType.STOCK_A) -> Dict[str, Dict[str, Any]]:
        """
        下载基本面数据到DuckDB

        Args:
            symbols: 股票代码列表
            data_types: 数据类型列表 ['financial_statement', 'announcement', 'analyst_rating']
            asset_type: 资产类型

        Returns:
            Dict[symbol, Dict[data_type, data]]: 下载的数据
        """
        if not data_types:
            data_types = ['financial_statement', 'announcement', 'analyst_rating']

        logger.info(f"开始下载基本面数据: {len(symbols)}只股票, 类型={data_types}")

        results = {}

        for symbol in symbols:
            symbol_results = {}

            for data_type in data_types:
                try:
                    # 构建查询
                    if data_type == 'financial_statement':
                        query_data_type = DataType.FINANCIAL_STATEMENT
                    elif data_type == 'announcement':
                        query_data_type = DataType.ANNOUNCEMENT
                    elif data_type == 'analyst_rating':
                        query_data_type = DataType.ANALYST_RATING
                    else:
                        continue

                    query = StandardQuery(
                        symbol=symbol,
                        data_type=query_data_type,
                        asset_type=asset_type,
                        extra_params={'periods': 4}  # 获取最近4期数据
                    )

                    context = self.uni_plugin_manager.create_request_context(query)
                    data = await self.uni_plugin_manager.execute_data_request(context)

                    if data is not None and not (hasattr(data, 'empty') and data.empty) \
                            and not (isinstance(data, (dict, list)) and len(data) == 0):
                        # 存储到DuckDB（失败向上抛，不计成功）
                        await self._store_fundamental_data_to_duckdb(data, symbol, data_type, asset_type)
                        symbol_results[data_type] = data
                        logger.debug(f"成功下载 {symbol} {data_type} 数据")
                    else:
                        logger.warning(f"未获取到 {symbol} {data_type} 数据")

                except Exception as e:
                    logger.error(f"下载 {symbol} {data_type} 数据失败: {e}")

            if symbol_results:
                results[symbol] = symbol_results

        logger.info(f"基本面数据下载完成: 成功 {len(results)}/{len(symbols)} 只股票")
        return results

    async def download_stock_list(self,
                                  market: str = 'all',
                                  asset_type: AssetType = AssetType.STOCK_A) -> pd.DataFrame:
        """
        下载股票列表到DuckDB

        Args:
            market: 市场代码 ('sh', 'sz', 'bj', 'all')
            asset_type: 资产类型

        Returns:
            DataFrame: 股票列表数据
        """
        logger.info(f"开始下载股票列表: 市场={market}")

        try:
            # 通过TET框架获取股票列表
            query = StandardQuery(
                symbol="",  # 股票列表不需要具体代码
                data_type=DataType.ASSET_LIST,
                asset_type=asset_type,
                extra_params={'market': market}
            )

            context = self.uni_plugin_manager.create_request_context(query)
            data = await self.uni_plugin_manager.execute_data_request(context)

            if data is not None and not data.empty:
                # 数据清洗和标准化
                cleaned_data = self._validate_and_clean_stock_list(data)
                if cleaned_data.empty:
                    logger.warning("股票列表清洗后为空，不落库")
                    return pd.DataFrame()

                # 存储到DuckDB（失败向上抛，外层返回空而非假成功）
                await self._store_stock_list_to_duckdb(cleaned_data, market, asset_type)

                logger.info(f"成功下载股票列表: {len(cleaned_data)} 只股票")
                return cleaned_data
            else:
                logger.warning("未获取到股票列表数据")
                return pd.DataFrame()

        except Exception as e:
            logger.error(f"下载股票列表失败: {e}")
            return pd.DataFrame()

    async def incremental_update_all_data(self,
                                          symbols: Optional[List[str]] = None,
                                          max_symbols: int = 100) -> Dict[str, Any]:
        """
        增量更新所有数据

        Args:
            symbols: 指定股票列表，None则自动获取
            max_symbols: 最大处理股票数量

        Returns:
            Dict: 更新结果统计
        """
        logger.info("开始增量更新所有数据")
        if isinstance(max_symbols,bool) or not isinstance(max_symbols,int) or not (1 <= max_symbols <= 10000):
            return {'kline_updated':0,'fundamental_updated':0,'errors':[f'max_symbols须1..10000正整数: {max_symbols!r}']}
        if symbols is not None:
            if isinstance(symbols,str) or not isinstance(symbols,(list,tuple)):
                return {'kline_updated':0,'fundamental_updated':0,'errors':['symbols须列表']}
            if len(symbols)==0:
                return {'kline_updated':0,'fundamental_updated':0,'errors':['symbols为空,no-op不扩全量'],'degraded':True}
            symbols=list(symbols)[:max_symbols]

        # 获取股票列表
        if not symbols:
            stock_df = await self.download_stock_list()
            if not stock_df.empty:
                symbols = stock_df['code'].head(max_symbols).tolist()
            else:
                logger.error("无法获取股票列表，增量更新失败")
                return {}

        results = {
            'kline_updated': 0,
            'fundamental_updated': 0,
            'errors': []
        }

        # 更新K线数据
        try:
            kline_results = await self.download_historical_kline_data(
                symbols=symbols,
                period='D',
                start_date=datetime.now() - timedelta(days=7),  # 最近一周
                force_update=False
            )
            results['kline_updated'] = len(kline_results)
        except Exception as e:
            results['errors'].append(f"K线数据更新失败: {e}")

        # 更新基本面数据
        try:
            fundamental_results = await self.download_fundamental_data(
                symbols=symbols[:20],  # 基本面数据更新较慢，限制数量
                data_types=['financial_statement']
            )
            results['fundamental_updated'] = len(fundamental_results)
        except Exception as e:
            results['errors'].append(f"基本面数据更新失败: {e}")

        logger.info(f"增量更新完成: K线={results['kline_updated']}, 基本面={results['fundamental_updated']}")
        return results

    async def download_incremental_data(
        self,
        symbols: List[str],
        end_date: datetime,
        strategy: DownloadStrategy = None,
        task_name: str = None,
        progress_callback: callable = None,
        period: str = "D",
        asset_type: AssetType = AssetType.STOCK_A
    ) -> Dict[str, Any]:
        """
        智能增量下载功能

        Args:
            symbols: 股票代码列表
            end_date: 结束日期
            strategy: 下载策略
            task_name: 任务名称
            progress_callback: 进度回调
            period: 周期（标准 Period 值，如 'D'/'W'/'M'/'5m'/'1H'，默认日线）
            asset_type: 资产类型（默认 A 股）

        Returns:
            Dict: 下载结果统计
        """
        start_time = datetime.now()

        if not self.incremental_analyzer or not self.completeness_checker or not self.update_recorder:
            # R254 修复：三组件缺失不再直接 raise，降级为朴素增量路径
            logger.warning(
                "智能增量下载组件缺失（incremental_analyzer/completeness_checker/update_recorder），"
                "降级为朴素增量路径（download_historical_kline_data + download_fundamental_data）"
            )
            return await self._degraded_incremental_download(symbols, end_date)

        if strategy is None:
            strategy = DownloadStrategy.LATEST_ONLY

        task_name = task_name or f"智能增量下载 - {datetime.now().strftime('%Y-%m-%d %H:%M')}"

        # 创建任务跟踪
        task_id = None
        if self.update_recorder:
            task_id = self.update_recorder.create_update_task(
                task_name=task_name,
                symbols=symbols,
                date_range=(end_date - timedelta(days=30), end_date),
                update_type=UpdateType.INCREMENTAL,
                strategy=strategy.value
            )
            # 开始任务
            self.update_recorder.start_task(task_id)

        try:
            # 分析增量需求
            download_plan = await self.incremental_analyzer.analyze_incremental_requirements(
                symbols, end_date, strategy,
                self.config['skip_weekends'], self.config['skip_holidays']
            )

            # 更新任务信息
            self.update_recorder.update_task_progress(
                task_id, 0, 0, 0, 0, 0, 0.0, download_plan.symbols_to_skip_reason
            )

            # 下载符号数据
            success_count = 0
            analysis_failed = getattr(download_plan, 'failed_symbols', {}) or {}
            failed_count = len(analysis_failed)
            skipped_count = len(download_plan.symbols_to_skip)
            total_records = 0

            if not download_plan.symbols_to_download:
                if failed_count:
                    # 分析全失败 != 完成: 如实 fail, 不报 complete
                    self.update_recorder.fail_task(
                        task_id, f"增量分析失败 {failed_count} 只: {analysis_failed}")
                else:
                    logger.info("没有需要下载的股票")
                    self.update_recorder.complete_task(task_id, 0, 0)
                return {
                    'task_id': task_id,
                    'success_count': success_count,
                    'failed_count': failed_count,
                    'skipped_count': skipped_count,
                    'total_records': total_records,
                    'execution_time': 0,
                    'errors': analysis_failed,
                }

            # 分批处理符号
            for i in range(0, len(download_plan.symbols_to_download), self.config['batch_size']):
                batch = download_plan.symbols_to_download[i:i + self.config['batch_size']]

                _segs = getattr(download_plan, 'download_segments', None)
                _miss = getattr(download_plan, 'missing_dates_by_symbol', None)
                if _segs:
                    batch_results = await self._download_symbol_batch(
                        batch, download_plan.download_ranges, strategy, period, asset_type,
                        download_segments=_segs, missing_dates_by_symbol=_miss)
                else:
                    batch_results = await self._download_symbol_batch(
                        batch, download_plan.download_ranges, strategy, period, asset_type
                    )

                # 更新统计信息
                success_count += batch_results['success_count']
                failed_count += batch_results['failed_count']
                skipped_count += batch_results.get('skipped_count', 0)
                total_records += batch_results['total_records']

                # 更新进度
                completed_symbols = success_count + failed_count
                total_symbols = len(download_plan.symbols_to_download)
                progress = (completed_symbols / total_symbols) * 100

                if self.update_recorder:
                    self.update_recorder.update_task_progress(
                        task_id, completed_symbols, success_count, failed_count,
                        skipped_count, total_records, progress
                    )

                # 调用进度回调
                if progress_callback:
                    progress_callback(progress, completed_symbols, total_symbols)

            # 完成任务: 有失败只如实标 failed, 不一律 complete
            execution_time = (datetime.now() - start_time).total_seconds()
            if self.update_recorder:
                if failed_count:
                    self.update_recorder.fail_task(
                        task_id,
                        f"增量下载部分失败: 成功{success_count} 失败{failed_count} "
                        f"跳过{skipped_count} 记录{total_records}")
                else:
                    self.update_recorder.complete_task(task_id, total_records, execution_time)

            return {
                'task_id': task_id,
                'success_count': success_count,
                'failed_count': failed_count,
                'skipped_count': skipped_count,
                'total_records': total_records,
                'execution_time': execution_time,
                'errors': analysis_failed,
            }

        except Exception as e:
            logger.error(f"智能增量下载失败: {str(e)}")
            if self.update_recorder:
                self.update_recorder.fail_task(task_id, str(e))
            raise

    async def _degraded_incremental_download(self, symbols: List[str], end_date: datetime) -> Dict[str, Any]:
        """降级增量下载：三组件缺失时复用朴素增量路径（download_historical_kline_data + download_fundamental_data）

        R254 修复：三组件缺失时不再 raise RuntimeError，走此降级路径保证下载链路可用。

        Returns:
            Dict: 与 download_incremental_data 主路径同构的结果统计（task_id=None）
        """
        start_time = datetime.now()
        success_count = 0
        failed_count = 0
        total_records = 0
        errors = []

        try:
            kline_results = await self.download_historical_kline_data(
                symbols=symbols,
                period='D',
                start_date=end_date - timedelta(days=30),
                end_date=end_date,
                force_update=False
            )
            # 成功只认实际拿到并落库的行数>0 的股票，不与基本面重复计数
            success_count = sum(1 for df in kline_results.values()
                                if df is not None and not df.empty)
            total_records += sum(len(df) for df in kline_results.values() if df is not None and not df.empty)
        except Exception as e:
            errors.append(f"K线数据更新失败: {e}")
            logger.error(f"降级增量下载 - K线数据更新失败: {e}")

        try:
            fundamental_results = await self.download_fundamental_data(
                symbols=symbols[:20],
                data_types=['financial_statement']
            )
            # 基本面结果不叠加进 success_count（同一股票会重复计数），仅记录
            logger.info(f"降级增量下载 - 基本面成功 {len(fundamental_results)} 只（不计入K线成功数）")
        except Exception as e:
            errors.append(f"基本面数据更新失败: {e}")
            logger.error(f"降级增量下载 - 基本面数据更新失败: {e}")

        failed_count = max(0, len(symbols) - success_count)
        execution_time = (datetime.now() - start_time).total_seconds()
        logger.warning(
            f"降级增量下载完成: 成功={success_count}, 失败={failed_count}, 记录数={total_records}, "
            f"耗时={execution_time:.2f}s, 错误={errors}"
        )
        return {
            'task_id': None,
            'success_count': success_count,
            'failed_count': failed_count,
            'skipped_count': 0,
            'total_records': total_records,
            'execution_time': execution_time,
            'errors': errors
        }

    async def _download_symbol_batch(
        self,
        symbols: List[str],
        download_ranges: Dict[str, Tuple[datetime, datetime]],
        strategy: DownloadStrategy,
        period: str = "D",
        asset_type: AssetType = AssetType.STOCK_A,
        download_segments=None,
        missing_dates_by_symbol=None
    ) -> Dict[str, int]:
        """
        下载一批符号数据

        Args:
            symbols: 股票符号列表
            download_ranges: 下载范围字典
            strategy: 下载策略
            period: 周期（标准 Period 值，默认日线）
            asset_type: 资产类型（默认 A 股）

        Returns:
            Dict: 批下载结果
        """
        success_count = 0
        failed_count = 0
        skipped_count = 0
        total_records = 0
        error_messages = {}

        # 创建下载任务
        tasks = []
        for symbol in symbols:
            segs = (download_segments or {}).get(symbol) or [download_ranges[symbol]]
            miss = (missing_dates_by_symbol or {}).get(symbol)
            tasks.append(self._download_symbol_segments(
                symbol, segs, strategy, period, asset_type, miss))

        # 并发执行任务
        results = await asyncio.gather(*tasks, return_exceptions=True)

        for i, result in enumerate(results):
            symbol = symbols[i]
            if isinstance(result, Exception):
                logger.error(f"下载 {symbol} 失败: {str(result)}")
                failed_count += 1
                error_messages[symbol] = str(result)
            elif result.get('status') == 'skipped':
                skipped_count += 1
            elif result.get('status') == 'failed':
                # 部分段成功/补后仍缺: 记录数计入但标的计失败, 不冒充成功
                failed_count += 1
                total_records += result.get('records_count', 0)
                error_messages[symbol] = result.get('error') or '下载失败'
            elif result.get('records_count', 0) > 0:
                success_count += 1
                total_records += result['records_count']
            else:
                # 0 行不是成功：空数据/清洗失败计 failed，不冒充 success
                failed_count += 1
                error_messages[symbol] = result.get('error') or '未获取到有效数据（0条记录）'

        # 存储错误消息
        if error_messages:
            self.update_recorder.update_task_progress(
                '', 0, success_count, failed_count, 0, 0, 0.0, error_messages
            )

        return {
            'success_count': success_count,
            'failed_count': failed_count,
            'skipped_count': skipped_count,
            'total_records': total_records
        }

    async def _download_symbol_segments(self, symbol, segments, strategy,
                                        period, asset_type, missing_dates=None):
        """逐段下载中间洞 + 补后复验。此前计划分段被压成单区间整段重下,
        且下完不复查缺失是否真补上就报成功。任一段失败即失败;
        复验仍缺原缺失日 -> 失败并报剩余天数 (停牌等无 bar 日如实暴露,
        不冒充补全)。单段无缺失清单时行为与旧单区间一致。"""
        total = 0
        for seg in segments:
            r = await self._download_single_symbol(symbol, seg, strategy, period, asset_type)
            if r.get('status') == 'skipped':
                return r
            if r.get('records_count', 0) <= 0:
                return {'records_count': total, 'status': 'failed',
                        'error': r.get('error') or f"{symbol} 段{seg}未获取到数据"}
            total += r['records_count']
        if missing_dates and self.completeness_checker is not None:
            lo, hi = min(missing_dates), max(missing_dates)
            chk = await self.completeness_checker.check_completeness(symbol, lo, hi)
            still = {datetime(d.year, d.month, d.day) for d in (chk.missing_dates or set())} & \
                    {datetime(d.year, d.month, d.day) for d in missing_dates}
            if still:
                return {'records_count': total, 'status': 'failed',
                        'error': f"{symbol} 补后复验仍缺{len(still)}日: "
                                 f"{sorted(d.date().isoformat() for d in still)[:5]}"}
        return {'records_count': total}

    async def _download_single_symbol(
        self,
        symbol: str,
        download_range: Tuple[datetime, datetime],
        strategy: DownloadStrategy,
        period: str = "D",
        asset_type: AssetType = AssetType.STOCK_A
    ) -> Dict[str, int]:
        """
        下载单个符号数据

        Args:
            symbol: 股票符号
            download_range: 下载范围
            strategy: 下载策略
            period: 周期（标准 Period 值，如 'D'/'W'/'M'/'5m'/'1H'，默认日线）
            asset_type: 资产类型（默认 A 股）

        Returns:
            Dict: 下载结果
        """
        start_date, end_date = download_range

        try:
            # R292 修复：period/asset_type 从调用方透传，不再硬编码日线 + A 股，
            # 否则分钟/周/月线或非 A 股资产的增量任务按日线 frequency 落库
            # 污染日线视图，或写入错误的数据库文件。
            from ..plugin_types import Period as _PeriodCls
            query_period = _PeriodCls.to_duckdb_frequency(period) if period else '1d'
            query = StandardQuery(
                symbol=symbol,
                data_type=DataType.HISTORICAL_KLINE,
                asset_type=asset_type,
                start_date=start_date,
                end_date=end_date,
                extra_params={'period': query_period}
            )

            if self.data_source_router:
                context = self.uni_plugin_manager.create_request_context(query)
                data = await self._retry_async_with_backoff(
                    lambda ctx=context: self.uni_plugin_manager.execute_data_request(ctx),
                    max_retries=self.config.get('retry_count', 3),
                    timeout=self.config.get('timeout', 30.0)
                )
            else:
                context = self.uni_plugin_manager.create_request_context(query)
                data = await self._retry_async_with_backoff(
                    lambda ctx=context: self.uni_plugin_manager.execute_data_request(ctx),
                    max_retries=self.config.get('retry_count', 3),
                    timeout=self.config.get('timeout', 30.0)
                )

            if data is None or (hasattr(data, 'empty') and data.empty):
                logger.warning(f"未获取到 {symbol} 的数据 (范围: {start_date} 到 {end_date})")
                return {'records_count': 0, 'status': 'failed',
                        'error': f"未获取到 {symbol} 的数据"}

            cleaned_data = self._validate_and_clean_kline_data(data, symbol)
            if cleaned_data.empty:
                logger.warning(f"{symbol} 数据质量验证失败")
                return {'records_count': 0, 'status': 'failed',
                        'error': f"{symbol} 数据质量验证失败"}

            records_count = await self._store_kline_data_incremental(
                cleaned_data, symbol, strategy, period, asset_type)
            if records_count <= 0:
                return {'records_count': 0, 'status': 'failed',
                        'error': f"{symbol} 落库0条记录"}

            logger.info(f"下载并存储 {symbol} 数据: {records_count} 条")

            return {'records_count': records_count}

        except Exception as e:
            logger.error(f"下载 {symbol} 数据失败: {str(e)}")
            raise

    async def download_incremental_update_all_data(
        self,
        days: int = 7,
        progress_callback: callable = None,
        period: str = "D",
        asset_type: AssetType = AssetType.STOCK_A
    ) -> Dict[str, Any]:
        """
        全量智能增量更新所有数据

        Args:
            days: 回溯天数
            progress_callback: 进度回调
            period: 周期（标准 Period 值，如 'D'/'W'/'M'/'5m'/'1H'，默认日线）
            asset_type: 资产类型（默认 A 股）

        Returns:
            Dict: 更新结果统计
        """
        end_date = datetime.now()
        start_date = end_date - timedelta(days=days)

        # 获取数据库中的所有股票代码
        try:
            stock_df = await self._get_symbols_from_database(asset_type)
            symbols = stock_df['code'].tolist() if not stock_df.empty else []
        except Exception as e:
            logger.error(f"获取股票列表失败: {e}")
            symbols = []

        if not symbols:
            logger.warning("数据库中没有找到股票")
            return {
                'success_count': 0,
                'failed_count': 0,
                'skipped_count': 0,
                'total_records': 0,
                'execution_time': 0
            }

        # 智能增量下载
        return await self.download_incremental_data(
            symbols=symbols,
            end_date=end_date,
            strategy=DownloadStrategy.LATEST_ONLY,
            task_name=f"全量增量更新 - {days} 天",
            progress_callback=progress_callback,
            period=period,
            asset_type=asset_type
        )

    async def check_and_fill_data_gaps(
        self,
        symbols: List[str],
        end_date: datetime,
        gap_threshold_days: int = 30,
        lookback_days: int = 365
    ) -> Dict[str, Any]:
        """
        检查并填充数据间隙

        Args:
            symbols: 股票代码列表
            end_date: 结束日期
            gap_threshold_days: 最大间隙天数

        Returns:
            Dict: 间隙填充结果
        """
        start_time = datetime.now()
        task_id = self.update_recorder.create_update_task(
            task_name=f"数据间隙填充 - {len(symbols)} 只股票",
            symbols=symbols,
            date_range=(end_date - timedelta(days=lookback_days), end_date),
            update_type=UpdateType.GAP_FILL,
            strategy="gap_fill"
        )

        self.update_recorder.start_task(task_id)

        try:
            success_count = 0
            failed_count = 0
            partial_count = 0
            ok_count = 0
            remaining_by_symbol = {}
            total_records = 0
            total_gaps_filled = 0

            for symbol in symbols:
                try:
                    if not self.completeness_checker:
                        raise RuntimeError("completeness_checker 未配置")

                    # 检查数据间隙
                    # 回望窗口与间隙阈值分离: 此前拿阈值30天当窗口,
                    # 30天前的洞永远看不见
                    _win_start = end_date - timedelta(days=lookback_days)
                    completeness_result = await self.completeness_checker.check_completeness(
                        symbol, _win_start, end_date
                    )

                    if not completeness_result.missing_dates:
                        if getattr(completeness_result, 'status', '') == 'unknown':
                            # 台账 D5: 日历覆盖不全, 无缺失不等于完整
                            logger.warning(f"{symbol} 日历覆盖不全, 完整性未知")
                            partial_count += 1
                            continue
                        logger.info(f"未发现 {symbol} 的数据间隙")
                        ok_count += 1
                        continue

                    # 填充间隙
                    download_range = (
                        min(completeness_result.missing_dates),
                        max(completeness_result.missing_dates)
                    )

                    raw_data = await self._download_single_symbol_data(
                        symbol, download_range, DownloadStrategy.GAP_FILL
                    )

                    if raw_data is None or raw_data.empty:
                        logger.warning(f"补洞未获取到 {symbol} 数据，间隙未填充")
                        failed_count += 1
                        continue
                    cleaned_data = self._validate_and_clean_kline_data(raw_data, symbol)
                    if cleaned_data.empty:
                        logger.warning(f"补洞 {symbol} 数据清洗后为空，间隙未填充")
                        failed_count += 1
                        continue
                    records_count = await self._store_kline_data_incremental(
                        cleaned_data, symbol, DownloadStrategy.GAP_FILL
                    )
                    if records_count <= 0:
                        logger.warning(f"补洞 {symbol} 落库0条，间隙未填充")
                        failed_count += 1
                        continue
                    total_records += records_count
                    # 补后复验: 落库>0不等于洞已填满(行可能落在非缺失日)
                    _recheck = await self.completeness_checker.check_completeness(
                        symbol, _win_start, end_date)
                    _remaining = list(getattr(_recheck, 'missing_dates', []) or [])
                    _filled = max(0, len(completeness_result.missing_dates)
                                  - len(_remaining))
                    total_gaps_filled += _filled
                    if _remaining:
                        partial_count += 1
                        remaining_by_symbol[symbol] = _remaining
                        logger.warning(
                            f"补洞 {symbol} 部分填充 {_filled}/"
                            f"{len(completeness_result.missing_dates)}, "
                            f"仍缺 {len(_remaining)}")
                    else:
                        success_count += 1
                        logger.info(f"填充 {symbol} 的 {_filled} 个间隙并复验通过")

                except Exception as e:
                    logger.error(f"填充 {symbol} 数据间隙失败: {str(e)}")
                    failed_count += 1

            # 完成任务
            execution_time = (datetime.now() - start_time).total_seconds()
            if failed_count or partial_count:
                # recorder无PARTIAL状态: 有失败/部分填充不报COMPLETED
                self.update_recorder.fail_task(
                    task_id,
                    f"gap_fill partial: success={success_count} ok={ok_count} "
                    f"partial={partial_count} failed={failed_count}")
            else:
                self.update_recorder.complete_task(
                    task_id, total_records, execution_time)

            return {
                'success_count': success_count,
                'failed_count': failed_count,
                'partial_count': partial_count,
                'ok_count': ok_count,
                'remaining_by_symbol': remaining_by_symbol,
                'total_records': total_records,
                'total_gaps_filled': total_gaps_filled,
                'execution_time': execution_time
            }

        except Exception as e:
            logger.error(f"数据间隙填充失败: {str(e)}")
            self.update_recorder.fail_task(task_id, str(e))
            raise

    async def _download_single_symbol_data(
        self,
        symbol: str,
        download_range: Tuple[datetime, datetime],
        strategy: DownloadStrategy,
        period: str = "D",
        asset_type: AssetType = AssetType.STOCK_A
    ) -> pd.DataFrame:
        """
        下载单个符号原始数据（辅助方法）

        Args:
            symbol: 股票符号
            download_range: 下载范围
            strategy: 下载策略
            period: 频率（标准 Period 值，如 'D'/'W'/'M'/'5m'/'15m'/'30m'/'1H'）

        Returns:
            DataFrame: 原始数据
        """
        start_date, end_date = download_range

        query = StandardQuery(
            symbol=symbol,
            data_type=DataType.HISTORICAL_KLINE,
            asset_type=asset_type,
            start_date=start_date,
            end_date=end_date,
            extra_params={'period': period}
        )

        if self.data_source_router:
            # R275: 原 get_best_data_source 方法不存在（全局无定义）→ AttributeError；
            # 改用 get_available_sources（含 R275 熔断过滤）取健康可用源
            try:
                available = self.data_source_router.get_available_sources(query)
            except Exception:
                available = []
            data_source = available[0] if available else None
            if data_source is None or not self.tet_pipeline:
                if not self.tet_pipeline:
                    raise RuntimeError("tet_pipeline 未配置")
                # 无健康可用源：降级走插件管理器统一执行
                context = self.uni_plugin_manager.create_request_context(query)
                data = await self.uni_plugin_manager.execute_data_request(context)
            else:
                data = await self.tet_pipeline.process_request(query, data_source)
        else:
            # 通过插件管理器获取
            context = self.uni_plugin_manager.create_request_context(query)
            data = await self.uni_plugin_manager.execute_data_request(context)

        return data if data is not None else pd.DataFrame()

    async def _get_symbols_from_database(self, asset_type: AssetType = AssetType.STOCK_A) -> pd.DataFrame:
        """从数据库获取股票列表"""
        try:
            db_path = self.asset_db_manager.get_database_path(asset_type)
            query = "SELECT DISTINCT code FROM stock_list WHERE market_filter IS NULL OR market_filter = 'all'"

            result = self.duckdb_operations.execute_query(db_path, query)
            df = result.data if hasattr(result, 'data') else (result.get('data') if isinstance(result, dict) else result)
            _succ = result.get('success') if isinstance(result, dict) else getattr(result, 'success', None)
            if not __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(_succ):
                _err = getattr(result, 'error_message', None) or (result.get('error') if isinstance(result, dict) else None) or 'success_not_true'
                logger.error(f"股票列表查询失败: {_err}")
                _e = pd.DataFrame(); _e.attrs.update(error=str(_err), stale=True)
                return _e
            return df if df is not None and not df.empty else pd.DataFrame()

        except Exception as e:
            logger.error(f"从数据库获取股票列表失败: {e}")
            return pd.DataFrame()

    async def _store_kline_data_incremental(
        self,
        data: pd.DataFrame,
        symbol: str,
        strategy: DownloadStrategy,
        period: str = "D",
        asset_type: AssetType = AssetType.STOCK_A
    ) -> int:
        """
        智能增量存储K线数据

        Args:
            data: K线数据
            symbol: 股票符号
            strategy: 下载策略
            period: 周期 (标准 Period 值, 默认日线)
            asset_type: 资产类型（默认 A 股）

        Returns:
            int: 存储的记录数
        """
        if data.empty:
            return 0

        # 增量直写与全量直写同门:低质不入库污染直读(此前兄弟方法漏网无门)
        try:
            from core.data_quality_risk_manager import DataQualityRiskManager
            _mgr = getattr(self, '_quality_manager', None)
            if _mgr is None:
                _mgr = DataQualityRiskManager(); self._quality_manager = _mgr
            _score = _mgr.assess_quality(data, 'kline', {'source': 'enhanced_downloader_incremental', 'backfill': True}).get('quality_score')
        except Exception as _qe:
            raise RuntimeError(f"K线质量评估失败(fail-closed): {symbol} {_qe}")
        if _score is None or float(_score) < 60.0:
            raise RuntimeError(f"K线质量门未过(score={_score}),拒绝增量入库: {symbol}")

        if 'datetime' in data.columns:
            data = data.sort_values('datetime')

        # R292 修复：db_path 使用传入的 asset_type，
        # 此前硬编码 STOCK_A 导致非 A 股资产增量数据写入错误数据库文件。
        db_path = self.asset_db_manager.get_database_path(asset_type)

        # R251 修复: 统一写入 historical_kline_data 表并完成列名映射,
        # 此前写入 kline_data_daily 表导致读取端(historical_kline_data)查不到数据
        store_data = self._prepare_kline_data_for_storage(data, symbol, period)
        if store_data.empty:
            raise ValueError(f"存储 {symbol} 数据失败: 列名无法映射到 historical_kline_data 表结构")

        result = self.duckdb_operations.insert_dataframe(
            database_path=db_path,
            table_name='historical_kline_data',
            data=store_data,
            batch_size=1000,
            upsert=True,
            conflict_columns=['symbol', 'data_source', 'timestamp', 'frequency', 'adj_type']  # R5: 与PK一致
        )

        if result.success and result.rows_inserted > 0:
            return result.rows_inserted
        # 落库失败/0行向上抛，由调用方计 failed，禁止静默当成功
        raise RuntimeError(
            f"批量存储 {symbol} 数据失败: rows_inserted={result.rows_inserted}, "
            f"failed_batches={len(result.failed_batches or [])}, 错误: {result.error_message}")

    def _validate_and_clean_kline_data(self, data: pd.DataFrame, symbol: str) -> pd.DataFrame:
        """验证和清洗K线数据"""
        try:
            if data.empty:
                return data

            # 必需字段检查
            required_fields = ['open', 'high', 'low', 'close', 'volume']
            missing_fields = [f for f in required_fields if f not in data.columns]
            if missing_fields:
                logger.warning(f"股票 {symbol} K线数据缺少字段: {missing_fields}")
                return pd.DataFrame()

            # 数据类型转换
            for field in required_fields:
                data[field] = pd.to_numeric(data[field], errors='coerce')

            # 身份列已有须全行与请求一致,禁止覆写错票
            from core.symbol_identity import symbols_match as _sm
            for _idc in ('symbol','code','stock_code','ts_code'):
                if _idc in data.columns:
                    _raw=data[_idc]; _ids=_raw.astype(str).str.strip()
                    if _raw.isna().any() or (_ids=='').any() or not all(_sm(_v, symbol) for _v in set(_ids)):
                        logger.warning(f"下载身份列{_idc}与请求{symbol}冲突整批拒绝")
                        return pd.DataFrame()
            import numpy as _np
            for _fc in required_fields+(['amount'] if 'amount' in data.columns else []):
                data[_fc]=pd.to_numeric(data[_fc],errors='coerce')
            _bad=data[required_fields].isna().any(axis=1)
            for _fc in ('open','high','low','close'):
                _bad|=(~_np.isfinite(data[_fc]))|(data[_fc]<=0)
            _bad|=(~_np.isfinite(data['volume']))|(data['volume']<0)
            if 'amount' in data.columns: _bad|=(~_np.isfinite(data['amount']))|(data['amount']<0)
            _bad|=(data['high']<data['low'])|(data['high']<data['open'])|(data['high']<data['close'])|(data['low']>data['open'])|(data['low']>data['close'])
            data=data[~_bad].copy()
            if 'symbol' not in data.columns:
                data['symbol'] = symbol

            return data

        except Exception as e:
            logger.error(f"K线数据验证失败 {symbol}: {e}")
            return pd.DataFrame()

    def _validate_and_clean_stock_list(self, data: pd.DataFrame) -> pd.DataFrame:
        """验证和清洗股票列表数据"""
        try:
            if data.empty:
                return data

            # 必需字段检查
            required_fields = ['code', 'name']
            for field in required_fields:
                if field not in data.columns:
                    logger.warning(f"股票列表缺少字段: {field}")
                    return pd.DataFrame()

            # 去重和清洗
            data = data.drop_duplicates(subset=['code'])
            data = data.dropna(subset=['code', 'name'])

            # 确保必要字段存在
            if 'market' not in data.columns:
                data['market'] = data['code'].str[:2]  # 从代码推断市场
            if 'industry' not in data.columns:
                data['industry'] = '其他'

            return data

        except Exception as e:
            logger.error(f"股票列表数据验证失败: {e}")
            return pd.DataFrame()

    async def _get_latest_data_dates_batch(self, symbols: List[str], period: str, asset_type: AssetType = AssetType.STOCK_A) -> Dict[str, datetime]:
        """批量获取多只股票的最新数据日期 (单次GROUP BY查询消除N+1)"""
        try:
            db_path = self.asset_db_manager.get_database_path(asset_type)
            if not db_path or not symbols:
                return {}

            # R251 修复: 统一读取 historical_kline_data 表, 并按 frequency 过滤(与写入端一致)
            from ..plugin_types import Period
            frequency = Period.to_duckdb_frequency(period)
            placeholders = ','.join(['?' for _ in symbols])
            query = f"""
                SELECT symbol, MAX(timestamp) as latest_date
                FROM historical_kline_data
                WHERE symbol IN ({placeholders}) AND frequency = ?
                GROUP BY symbol
            """
            params = symbols + [frequency]

            result = self.duckdb_operations.execute_query(db_path, query, params)
            df = result.data if hasattr(result, 'data') else result
            if df is not None and not df.empty:
                filtered = df.dropna(subset=['latest_date'])
                if not filtered.empty:
                    dates = pd.to_datetime(filtered['latest_date'])
                    return dict(zip(filtered['symbol'], dates))

        except Exception as e:
            logger.debug(f"批量获取最新数据日期失败: {e}")

        return {}

    @staticmethod
    def _coverage_sufficient(cov, start_date, end_date, period) -> bool:
        """跳过下载的覆盖判据: 最新够新 + 最早够旧 + 条数够密。
        旧实现只看最新日期: 最新是今天但历史全是洞也跳过。"""
        latest, earliest, count = cov
        if latest is None or earliest is None or not count:
            return False
        if (end_date - latest).days >= 1 and latest.date() < end_date.date():
            # 允许周末/假日: 最新距 end 超过 4 天才算不新
            if (end_date - latest).days > 4:
                return False
        if earliest.date() > start_date.date() + timedelta(days=7):
            return False
        # 期望条数粗估 (工作日 * 频率密度), 密度 <60% 视为有洞
        days = max(1, (end_date - start_date).days)
        # 分钟线同样走密度门(每交易日根数*工作日占比), 首尾各1行
        # 中间全洞不得判覆盖完整跳过下载; 未知周期宁可重下
        per_day = {'D': 0.68, 'W': 0.14, 'M': 0.033,
                   '1M': 240 * 0.68, '5M': 48 * 0.68, '15M': 16 * 0.68,
                   '30M': 8 * 0.68, '60M': 4 * 0.68, '1H': 4 * 0.68}.get(
            str(period).upper(), None)
        if per_day is None:
            return False
        expected = days * per_day
        return count >= expected * 0.6

    async def _get_coverage_batch(self, symbols, period, asset_type=AssetType.STOCK_A):
        """批量覆盖统计 {symbol: (latest, earliest, count)}; 查询失败
        返回 {} (不跳过任何标的, 而非假装已最新)。"""
        try:
            db_path = self.asset_db_manager.get_database_path(asset_type)
            if not db_path or not symbols:
                return {}
            from ..plugin_types import Period
            frequency = Period.to_duckdb_frequency(period)
            placeholders = ','.join(['?' for _ in symbols])
            # 按adj_type分组取最差覆盖:跨复权并集密度达标会误判完整跳过下载
            query = f"""
                SELECT symbol, MAX(timestamp), MIN(timestamp), COUNT(DISTINCT timestamp)
                FROM historical_kline_data
                WHERE symbol IN ({placeholders}) AND frequency = ?
                GROUP BY symbol, adj_type
            """
            result = self.duckdb_operations.execute_query(
                db_path, query, symbols + [frequency])
            df = result.data if hasattr(result, 'data') else result
            if df is None or (hasattr(df, 'empty') and df.empty):
                return {}
            out = {}
            for row in df.itertuples(index=False):
                _v = (pd.to_datetime(row[1]), pd.to_datetime(row[2]), int(row[3]))
                if row[0] not in out or _v[2] < out[row[0]][2]:
                    out[row[0]] = _v  # 最差复权口径
            return out
        except Exception as e:
            logger.warning(f"批量覆盖统计失败, 不跳过下载: {e}")
            return {}

    async def _get_latest_data_date(self, symbol: str, period: str, data_category: str, asset_type: AssetType = AssetType.STOCK_A) -> Optional[datetime]:
        """获取最新数据日期"""
        try:
            db_path = self.asset_db_manager.get_database_path(asset_type)
            if not db_path:
                return None

            # R251 修复: 统一读取 historical_kline_data 表, 并按 frequency 过滤(与写入端一致)
            from ..plugin_types import Period
            frequency = Period.to_duckdb_frequency(period)
            query = f"""
                SELECT MAX(timestamp) as latest_date 
                FROM historical_kline_data 
                WHERE symbol = ? AND frequency = ?
            """

            result = self.duckdb_operations.execute_query(db_path, query, [symbol, frequency])
            df = result.data if hasattr(result, 'data') else result
            if df is not None and not df.empty and pd.notna(df.iloc[0]['latest_date']):
                return pd.to_datetime(df.iloc[0]['latest_date'])

        except Exception as e:
            logger.debug(f"获取最新数据日期失败 {symbol}: {e}")

        return None

    async def _store_kline_data_to_duckdb(self, data: pd.DataFrame, symbol: str, period: str, asset_type: AssetType = AssetType.STOCK_A):
        """存储K线数据到DuckDB"""
        try:
            db_path = self.asset_db_manager.get_database_path(asset_type)

            # R251 修复: 统一写入 historical_kline_data 表并完成列名映射。
            # 此前使用 kline_data_{period} 动态表名, 读取端(historical_kline_data)查不到。
            # 统一表由 asset_database_manager 初始化时确保存在, 不再走动态表 ensure。
            table_name = 'historical_kline_data'

            # 直写前过统一质量门,低质不入库污染直读
            try:
                from core.data_quality_risk_manager import DataQualityRiskManager
                _mgr = getattr(self, '_quality_manager', None)
                if _mgr is None:
                    _mgr = DataQualityRiskManager(); self._quality_manager = _mgr
                _score = _mgr.assess_quality(data, 'kline', {'source': 'enhanced_downloader', 'backfill': True}).get('quality_score')
            except Exception as _qe:
                raise RuntimeError(f"K线质量评估失败(fail-closed): {symbol} {_qe}")
            if _score is None or float(_score) < 60.0:
                raise RuntimeError(f"K线质量门未过(score={_score}),拒绝入库: {symbol}")
            store_data = self._prepare_kline_data_for_storage(data, symbol, period)
            if store_data.empty:
                raise ValueError(f"存储K线数据失败 {symbol}: 列名无法映射到 {table_name} 表结构")

            # 插入数据
            result = self.duckdb_operations.insert_dataframe(
                database_path=db_path,
                table_name=table_name,
                data=store_data,
                upsert=True,
                conflict_columns=['symbol', 'data_source', 'timestamp', 'frequency', 'adj_type']  # R5: 与PK一致
            )

            if result.success and result.rows_inserted > 0:
                logger.debug(f"K线数据存储成功: {symbol}, {result.rows_inserted} 条")
                return result.rows_inserted
            raise RuntimeError(
                f"K线数据存储失败: {symbol}, rows_inserted={result.rows_inserted}, "
                f"错误: {result.error_message}")

        except Exception as e:
            logger.error(f"存储K线数据失败 {symbol}: {e}")
            raise

    def _prepare_kline_data_for_storage(self, data: pd.DataFrame, symbol: str, period: str) -> pd.DataFrame:
        """
        将K线DataFrame列名映射到 historical_kline_data 表结构 (R251 修复)

        - code → symbol, date/datetime → timestamp
        - 补充 symbol / timestamp / frequency / data_source 列
        - 仅保留表结构存在的列, 与读取端视图(expect symbol/timestamp/open/high/low/close/volume/amount)对齐
        """
        try:
            if data is None or data.empty:
                return data if data is not None else pd.DataFrame()

            prepared = data.copy()

            # R275: 兼容插件返回的 datetime 索引（东财/baostock 均 set_index('datetime')），
            # 否则下方列映射/时间列检测全部落空 → 落库失败
            if ('timestamp' not in prepared.columns
                    and 'datetime' not in prepared.columns
                    and 'date' not in prepared.columns
                    and (isinstance(prepared.index, pd.DatetimeIndex)
                         or prepared.index.name in ('datetime', 'date'))):
                prepared = prepared.reset_index()
                # R292 修复：无命名 DatetimeIndex reset_index 后新列为 'index'，
                # 统一改名为 datetime（与 unified_data_manager._persist_kdata_to_duckdb 一致），
                # 否则时间列检测落空 → 数据被静默丢弃（返回空 DataFrame）。
                if 'index' in prepared.columns and 'datetime' not in prepared.columns:
                    prepared = prepared.rename(columns={'index': 'datetime'})

            # 1. 列名统一映射: code→symbol, date/datetime→timestamp
            for src, dst in [('code', 'symbol'), ('date', 'timestamp'), ('datetime', 'timestamp')]:
                if src in prepared.columns and dst not in prepared.columns:
                    prepared = prepared.rename(columns={src: dst})

            # 2. 保证关键列存在
            if 'symbol' not in prepared.columns:
                prepared['symbol'] = symbol

            if 'timestamp' not in prepared.columns:
                if 'datetime' in prepared.columns:
                    prepared['timestamp'] = pd.to_datetime(prepared['datetime'])
                else:
                    logger.warning(f"K线数据缺少时间列: {list(prepared.columns)}")
                    return pd.DataFrame()
            else:
                prepared['timestamp'] = pd.to_datetime(prepared['timestamp'])

            if 'frequency' not in prepared.columns:
                from ..plugin_types import Period
                prepared['frequency'] = Period.to_duckdb_frequency(period)

            if 'data_source' not in prepared.columns:
                prepared['data_source'] = 'enhanced_duckdb_downloader'

            if 'adj_type' not in prepared.columns:
                prepared['adj_type'] = 'none'  # R5: PK/冲突列必需

            # 落库前硬门:身份/周期/时间/OHLC/量额与请求一致,错票不贴标
            import numpy as _np2
            from core.symbol_identity import symbols_match as _sm2
            _raw=prepared['symbol']; _ids=_raw.astype(str).str.strip()
            if _raw.isna().any() or (_ids=='').any() or not all(_sm2(_v, symbol) for _v in set(_ids)):
                logger.warning(f"落库身份与请求{symbol}冲突整批拒绝"); return pd.DataFrame()
            from ..plugin_types import Period as _Period
            _want_freq=_Period.to_duckdb_frequency(period)
            if set(prepared['frequency'].astype(str))!={str(_want_freq)}:
                logger.warning(f"落库frequency与请求{period}冲突整批拒绝"); return pd.DataFrame()
            _ts=pd.to_datetime(prepared['timestamp'],errors='coerce')
            if _ts.isna().any() or _ts.duplicated().any() or (_ts>pd.Timestamp.now()+pd.Timedelta(days=1)).any():
                logger.warning("落库时间坏/重复/未来整批拒绝"); return pd.DataFrame()
            prepared['timestamp']=_ts
            for _fc in ('open','high','low','close','volume'):
                if _fc not in prepared.columns: return pd.DataFrame()
                prepared[_fc]=pd.to_numeric(prepared[_fc],errors='coerce')
            _bad=prepared[['open','high','low','close','volume']].isna().any(axis=1)
            for _fc in ('open','high','low','close'): _bad|=(~_np2.isfinite(prepared[_fc]))|(prepared[_fc]<=0)
            _bad|=(~_np2.isfinite(prepared['volume']))|(prepared['volume']<0)
            _bad|=(prepared['high']<prepared['low'])|(prepared['high']<prepared['open'])|(prepared['high']<prepared['close'])|(prepared['low']>prepared['open'])|(prepared['low']>prepared['close'])
            if _bad.any():
                logger.warning(f"落库OHLC/量坏行{int(_bad.sum())}整批拒绝"); return pd.DataFrame()
            # 3. 仅保留表结构存在的列
            kline_columns = {
                'symbol', 'data_source', 'timestamp', 'frequency',
                'open', 'high', 'low', 'close', 'volume', 'amount',
                'turnover', 'adj_close', 'adj_factor', 'adj_type', 'adj_source',
                'turnover_rate', 'vwap',
                'prev_close', 'is_st', 'tradestatus',  # R5
            }
            keep_columns = [col for col in prepared.columns if col in kline_columns]
            return prepared[keep_columns].copy()

        except Exception as e:
            logger.error(f"K线数据落库列名映射失败 {symbol}: {e}")
            return pd.DataFrame()

    async def _store_fundamental_data_to_duckdb(self, data: Any, symbol: str, data_type: str, asset_type: AssetType = AssetType.STOCK_A):
        """存储基本面数据到DuckDB"""
        try:
            db_path = self.asset_db_manager.get_database_path(asset_type)

            # 数据类型字符串 -> TableType 枚举映射（保证 ensure 建表与 insert 使用同一表名）
            from ..database.table_manager import TableType
            table_type_map = {
                'financial_statement': TableType.FINANCIAL_STATEMENT,
                'announcement': TableType.ANNOUNCEMENT,
                'analyst_rating': None,  # 无对应TableType，保持原硬编码表名行为
            }
            table_type = table_type_map.get(data_type)
            if data_type not in table_type_map:
                raise ValueError(f"不支持的基本面数据类型: {data_type}")

            # 确保表存在（同步调用，返回实际表名；R257 起 financial/announcement 统一插件名）
            if table_type is not None:
                table_name = self.table_manager.ensure_table_exists(
                    db_path, table_type, DEFAULT_FINANCIAL_PLUGIN
                )
                if not table_name:
                    raise RuntimeError(f"创建基本面数据表失败: {data_type}")
            else:
                table_name = "analyst_ratings"

            # 转换数据格式
            if isinstance(data, dict):
                df = pd.DataFrame([data])
            elif isinstance(data, list):
                df = pd.DataFrame(data)
            else:
                df = data

            if 'symbol' in df.columns:
                _bad = df['symbol'].astype(str) != str(symbol)
                if _bad.any():
                    raise ValueError(f"基本面symbol逐行校验失败 {symbol}: 混入{sorted(set(df.loc[_bad,'symbol'].astype(str)))[:5]}")
            df['symbol'] = symbol

            # R258-P0 (交叉审查修正): 财务统一表主键 (symbol, report_date, report_type)
            # (table_manager.py:287), 表无 update_time 列 —— 此前补 update_time + 
            # conflict_columns=['symbol','update_time'] 引用不存在列 → ON CONFLICT Binder Error
            # → 全事务 ROLLBACK → 财务数据 0 行落库。防御性补齐主键列默认值 (插件标准输出
            # 已含 report_date/report_type: eastmoney_unified_plugin.py 财务输出同款)。
            # R3: missing report_date must NOT be fabricated as today
            # (PIT poison: historical fundamentals look freshly reported).
            if 'report_date' not in df.columns or df['report_date'].isna().all():
                # 公告/评级用各自真实日期列派生 report_date, 不编造今天
                for _dc in ('announcement_date', 'notice_date', 'date', 'rating_date'):
                    if _dc in df.columns and df[_dc].notna().any():
                        df['report_date'] = df[_dc]
                        break
                else:
                    raise ValueError(f"基本面缺 report_date, 拒绝落库 {symbol} {data_type}")
            if df['report_date'].isna().any():
                raise ValueError(f"基本面 report_date 含空行, 拒绝落库 {symbol} {data_type}")
            if 'report_type' not in df.columns or df['report_type'].isna().all():
                # 按报告期月份真实派生,不编造 annual 把季报标成年报
                _months = pd.to_datetime(df['report_date'], errors='coerce').dt.month
                if _months.isna().any():
                    raise ValueError(f"基本面 report_date 不可解析, 拒绝落库 {symbol}")
                df['report_type'] = _months.map(
                    {3: 'q1', 6: 'semiannual', 9: 'q3', 12: 'annual'}).fillna('other')

            # 插入数据
            result = self.duckdb_operations.insert_dataframe(
                database_path=db_path,
                table_name=table_name,
                data=df,
                upsert=True,
                conflict_columns=['symbol', 'report_date', 'report_type']
            )

            if result.success and result.rows_inserted > 0:
                logger.debug(f"基本面数据存储成功: {symbol} {data_type}")
                return result.rows_inserted
            raise RuntimeError(
                f"基本面数据存储失败: {symbol} {data_type}, "
                f"rows_inserted={result.rows_inserted}, 错误: {result.error_message}")

        except Exception as e:
            logger.error(f"存储基本面数据失败 {symbol} {data_type}: {e}")
            raise

    async def _store_stock_list_to_duckdb(self, data: pd.DataFrame, market: str, asset_type: AssetType = AssetType.STOCK_A):
        """存储股票列表到DuckDB"""
        try:
            db_path = self.asset_db_manager.get_database_path(asset_type)
            table_name = "stock_list"

            # stock_list 表由 asset_database_manager 初始化时确保存在；
            # 此前 await 同步 ensure_table_exists(且传 str 而非 TableType)
            # 必抛异常并被吞掉，股票列表从未真正落库却报成功。

            # 添加更新时间
            data['update_time'] = datetime.now()
            data['market_filter'] = market

            # 插入数据
            result = self.duckdb_operations.insert_dataframe(
                database_path=db_path,
                table_name=table_name,
                data=data,
                upsert=True,
                conflict_columns=['code']
            )

            if result.success and result.rows_inserted > 0:
                logger.debug(f"股票列表存储成功: {result.rows_inserted} 只股票")
                return result.rows_inserted
            raise RuntimeError(
                f"股票列表存储失败: rows_inserted={result.rows_inserted}, "
                f"错误: {result.error_message}")

        except Exception as e:
            logger.error(f"存储股票列表失败: {e}")
            raise

    async def get_data_statistics(self) -> Dict[str, Any]:
        """获取数据统计信息"""
        stats = {}

        try:
            for asset_type in AssetType:
                db_path = self.asset_db_manager.get_database_path(asset_type)
                if Path(db_path).exists():
                    db_size = Path(db_path).stat().st_size / (1024 * 1024)  # MB
                    tables_query = "SELECT table_name, estimated_size FROM duckdb_tables()"
                    tables_result = self.duckdb_operations.execute_query(db_path, tables_query)

                    stats[asset_type.value] = {
                        'db_size_mb': round(db_size, 2),
                        'tables': tables_result.to_dict('records') if not tables_result.empty else []
                    }
                else:
                    stats[asset_type.value] = {'db_size_mb': 0, 'tables': []}

        except Exception as e:
            logger.error(f"获取数据统计失败: {e}")

        return stats

    def set_config(self, config: Dict[str, Any]) -> bool:
        """更新下载配置:整批校验,新池建好才替换,失败不半应用。"""
        if not isinstance(config, dict):
            raise ValueError('config须dict')
        import copy as _copy, math as _math
        def _finite(v):
            if isinstance(v,dict): return all(_finite(x) for x in v.values())
            if isinstance(v,(list,tuple)): return all(_finite(x) for x in v)
            return not (isinstance(v,float) and not _math.isfinite(v))
        if not _finite(config):
            raise ValueError('config含非有限数值')
        _known={'batch_size','max_workers','retry_count','retry_delay','timeout','skip_weekends','skip_holidays','conflict_resolution'}
        if set(config)-_known:
            raise ValueError(f'未知配置键拒绝假应用: {sorted(set(config)-_known)}')
        for _k,_lo,_hi in (('batch_size',1,100000),('retry_count',0,20)):
            if _k in config and (isinstance(config[_k],bool) or not isinstance(config[_k],int) or not (_lo<=config[_k]<=_hi)):
                raise ValueError(f'{_k}须整数[{_lo},{_hi}]')
        for _k in ('retry_delay','timeout'):
            if _k in config and (isinstance(config[_k],bool) or not isinstance(config[_k],(int,float)) or not _math.isfinite(config[_k]) or config[_k]<=0 or config[_k]>3600):
                raise ValueError(f'{_k}须有限正数<=3600')
        for _k in ('skip_weekends','skip_holidays'):
            if _k in config and not isinstance(config[_k],bool):
                raise ValueError(f'{_k}须bool,字符串false不启用')
        if 'conflict_resolution' in config and config['conflict_resolution'] not in ('replace','ignore','fail'):
            raise ValueError('conflict_resolution须replace/ignore/fail')
        _new_executor=None
        if 'max_workers' in config:
            _mw=config['max_workers']
            if isinstance(_mw,bool) or not isinstance(_mw,int) or not (1<=_mw<=64):
                raise ValueError('max_workers须1-64整数')
            _new_executor=ThreadPoolExecutor(max_workers=_mw)
        _old_executor=self.executor
        self.config.update(_copy.deepcopy(config))
        if _new_executor is not None:
            self.executor=_new_executor
            _old_executor.shutdown(wait=True)
        logger.info(f"下载配置已更新: {config}")
        return True

    def get_config(self) -> Dict[str, Any]:
        """获取当前配置"""
        import copy as _c; return _c.deepcopy(self.config)

    def get_download_cache_stats(self) -> Dict:
        """获取下载缓存统计"""
        return {
            'cache_size': len(self._download_cache),
            'config': self.get_config()
        }

    def clear_download_cache(self):
        """清空下载缓存"""
        self._download_cache.clear()
        logger.info("下载缓存已清空")

    async def cleanup(self):
        """清理资源"""
        self.executor.shutdown(wait=True)
        self.clear_download_cache()
        logger.info("增强DuckDB数据下载器清理完成")

    async def download_single_symbol_with_breakpoint(self,
                                                     symbol: str,
                                                     data_type: str = "K线数据",
                                                     frequency: str = "日线",
                                                     resume_state: Optional[Any] = None) -> bool:
        """下载单个股票（支持断点续传）"""
        try:
            start_time = datetime.now()

            # 检查是否已经完成
            if resume_state and symbol in resume_state.completed_symbols:
                logger.info(f"跳过已完成股票: {symbol}")
                return True

            # 检查是否失败过（根据策略处理）
            if resume_state and symbol in resume_state.failed_symbols:
                strategy = getattr(resume_state, 'strategy', 'resume_from_failure')
                if strategy == 'full_restart':
                    # 清除失败记录，重新下载
                    if hasattr(resume_state, 'failed_symbols'):
                        resume_state.failed_symbols.remove(symbol)
                elif strategy == 'skip':
                    logger.info(f"跳过失败股票: {symbol}")
                    return False

            logger.info(f"开始下载股票: {symbol} ({data_type}, {frequency})")

            end_date = datetime.now()

            # 频率映射：兼容中文（日线/周线/月线/5分钟等）与标准 Period 值（D/W/M/5m/1H 等）
            from core.plugin_types import Period
            period = Period.normalize(frequency) if frequency else "D"
            valid_periods = {p.value for p in Period}
            if period not in valid_periods:
                logger.warning(f"无法识别的下载频率: {frequency}，回退为日线")
                period = "D"
            latest_db_date = await self._get_latest_data_date(symbol, period, "kline")
            if latest_db_date:
                start_date = latest_db_date + timedelta(days=1)
            else:
                start_date = end_date - timedelta(days=30)

            if resume_state and hasattr(resume_state, 'metadata'):
                metadata = resume_state.metadata
                if 'last_download_date' in metadata:
                    last_date = datetime.fromisoformat(metadata['last_download_date'])
                    start_date = last_date + timedelta(days=1)

            # 下载原始数据
            raw_data = await self._download_single_symbol_data(
                symbol, (start_date, end_date), DownloadStrategy.LATEST_ONLY, period
            )

            if raw_data is None or raw_data.empty:
                logger.warning(f"未获取到股票数据: {symbol}")
                return False

            # 清洗数据
            cleaned_data = self._validate_and_clean_kline_data(raw_data, symbol)
            if cleaned_data.empty:
                logger.warning(f"股票数据清洗后为空，不标记完成: {symbol}")
                if resume_state and symbol not in resume_state.failed_symbols:
                    resume_state.failed_symbols.append(symbol)
                return False

            # 增量存储数据（失败向上抛到外层计失败）
            records_count = await self._store_kline_data_incremental(
                cleaned_data, symbol, DownloadStrategy.LATEST_ONLY, period
            )
            if records_count <= 0:
                logger.warning(f"股票落库0条，不标记完成: {symbol}")
                if resume_state and symbol not in resume_state.failed_symbols:
                    resume_state.failed_symbols.append(symbol)
                return False

            # 更新断点状态
            if resume_state:
                resume_state.completed_symbols.append(symbol)
                resume_state.progress = (len(resume_state.completed_symbols) / len(resume_state.symbols)) * 100
                resume_state.last_updated = datetime.now()

                # 更新元数据
                if hasattr(resume_state, 'metadata'):
                    resume_state.metadata['last_download_date'] = end_date.isoformat()
                    resume_state.metadata['last_download_symbol'] = symbol
                    resume_state.metadata['records_count'] = records_count

            execution_time = (datetime.now() - start_time).total_seconds()
            logger.info(f"下载完成: {symbol}, 记录数: {records_count}, 耗时: {execution_time:.2f}s")

            return True

        except Exception as e:
            logger.error(f"下载股票失败: {symbol}, {e}")

            # 更新断点状态（失败记录）
            if resume_state:
                if symbol not in resume_state.failed_symbols:
                    resume_state.failed_symbols.append(symbol)
                resume_state.last_updated = datetime.now()

            return False


# 全局实例管理
_enhanced_duckdb_downloader: Optional[EnhancedDuckDBDataDownloader] = None


def get_enhanced_duckdb_downloader(uni_plugin_manager: UniPluginDataManager = None) -> EnhancedDuckDBDataDownloader:
    """获取增强DuckDB数据下载器实例"""
    global _enhanced_duckdb_downloader

    if _enhanced_duckdb_downloader is not None:
        if uni_plugin_manager is not None and \
                _enhanced_duckdb_downloader.uni_plugin_manager is not uni_plugin_manager:
            raise RuntimeError('EnhancedDuckDBDataDownloader单例已绑其他uni_plugin_manager,拒绝静默串绑')
        return _enhanced_duckdb_downloader
    if _enhanced_duckdb_downloader is None:
        if uni_plugin_manager is None:
            raise ValueError("首次创建需要提供 uni_plugin_manager")

        # R254 修复：三组件未显式传入时，尝试从服务容器 resolve，
        # 避免 unified_data_manager 持有的裸实例与容器完整实例分裂
        incremental_analyzer = None
        completeness_checker = None
        update_recorder = None
        try:
            from core.containers import get_service_container
            from .incremental_data_analyzer import IncrementalDataAnalyzer
            from .data_completeness_checker import DataCompletenessChecker
            from .incremental_update_recorder import IncrementalUpdateRecorder
            container = get_service_container()
            if container is not None:
                if container.is_registered(IncrementalDataAnalyzer):
                    incremental_analyzer = container.resolve(IncrementalDataAnalyzer)
                if container.is_registered(DataCompletenessChecker):
                    completeness_checker = container.resolve(DataCompletenessChecker)
                if container.is_registered(IncrementalUpdateRecorder):
                    update_recorder = container.resolve(IncrementalUpdateRecorder)
        except Exception as e:
            logger.warning(f"从服务容器解析增量组件失败，保持 None（走降级路径）: {e}")

        _enhanced_duckdb_downloader = EnhancedDuckDBDataDownloader(
            uni_plugin_manager,
            incremental_analyzer=incremental_analyzer,
            completeness_checker=completeness_checker,
            update_recorder=update_recorder
        )

    return _enhanced_duckdb_downloader


def cleanup_enhanced_duckdb_downloader():
    """清理增强DuckDB数据下载器:真关停旧实例,不只置None留僵尸"""
    global _enhanced_duckdb_downloader
    _inst, _enhanced_duckdb_downloader = _enhanced_duckdb_downloader, None
    if _inst is not None:
        _cleanup = getattr(_inst, 'cleanup', None)
        if callable(_cleanup):
            _r = _cleanup()
            if _r is not None and hasattr(_r, '__await__'):
                import asyncio as _aio
                try:
                    _aio.get_running_loop()
                    _aio.ensure_future(_r)
                except RuntimeError:
                    _aio.run(_r)
