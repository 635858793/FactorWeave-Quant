"""
板块数据服务模块

提供板块资金流数据的专门访问服务，包括排行榜查询、历史趋势分析、分时数据获取和历史数据导入功能。
基于现有的UnifiedDataManager和MultiLevelCacheManager构建，确保性能和可靠性。

作者: FactorWeave-Quant 开发团队
版本: 1.0.0
日期: 2025
"""

import numpy as np
import pandas as pd
from typing import Dict, Any, Optional, List, Union
from datetime import datetime, timedelta
from loguru import logger
import traceback

from ..database.table_manager import TableType, get_table_manager
from ..database.duckdb_manager import initialize_duckdb_manager
from ..plugin_types import AssetType, DataType
from ..tet_data_pipeline import TETDataPipeline, StandardQuery, StandardData
from ..performance.cache_manager import MultiLevelCacheManager


class SectorCacheKeys:
    """板块数据缓存键的具体定义"""

    # 板块排行榜缓存
    RANKING_PATTERN = "sector:ranking:{date}:{sort_by}"
    # 示例: "sector:ranking:2023-12-01:main_net_inflow"

    # 单板块历史趋势缓存
    TREND_PATTERN = "sector:trend:{sector_id}:{period_days}"
    # 示例: "sector:trend:BK0001:30"

    # 板块分时数据缓存
    INTRADAY_PATTERN = "sector:intraday:{sector_id}:{date}"
    # 示例: "sector:intraday:BK0001:2023-12-01"

    # 板块统计汇总缓存
    STATS_PATTERN = "sector:stats:{date}:{stat_type}"
    # 示例: "sector:stats:2023-12-01:daily_summary"

    # 实际TTL配置（秒）
    TTL_CONFIG = {
        'realtime_ranking': 300,     # 实时排行榜：5分钟过期
        'daily_trend': 3600,         # 日度趋势：1小时过期
        'intraday_detail': 1800,     # 分时明细：30分钟过期
        'historical_stats': 86400    # 历史统计：24小时过期
    }

    @staticmethod
    def get_ranking_key(date: str, sort_by: str = "main_net_inflow") -> str:
        """生成排行榜缓存键"""
        return f"sector:ranking:{date}:{sort_by}"

    @staticmethod
    def get_trend_key(sector_id: str, period_days: int) -> str:
        """生成趋势数据缓存键"""
        return f"sector:trend:{sector_id}:{period_days}"

    @staticmethod
    def get_intraday_key(sector_id: str, date: str) -> str:
        """生成分时数据缓存键"""
        return f"sector:intraday:{sector_id}:{date}"


class SectorDataService:
    """
    板块数据服务类

    提供板块资金流数据的专门访问服务，集成缓存管理和数据库连接器。
    """

    def __init__(self, cache_manager: Optional[MultiLevelCacheManager] = None,
                 tet_pipeline: Optional[TETDataPipeline] = None):
        """
        初始化板块数据服务

        Args:
            cache_manager: 缓存管理器实例
            tet_pipeline: TET数据管道实例
        """
        self.cache_manager = cache_manager
        self.tet_pipeline = tet_pipeline
        self.table_manager = get_table_manager()
        self.duckdb_manager = initialize_duckdb_manager()
        self._initialized = False

        logger.info("SectorDataService 初始化完成")

    def initialize(self) -> bool:
        """
        初始化服务

        Returns:
            bool: 初始化是否成功
        """
        try:
            # 确保必要的表结构已创建
            self._ensure_sector_tables()
            self._disposed = False
            self._initialized = True
            logger.info("SectorDataService 初始化成功")
            return True
        except Exception as e:
            logger.error(f"SectorDataService 初始化失败: {e}")
            logger.error(traceback.format_exc())
            return False

    def _ensure_sector_tables(self):
        """确保板块资金流表已创建"""
        try:
            # 检查板块日度表
            daily_schema = self.table_manager.get_schema(TableType.SECTOR_FUND_FLOW_DAILY)
            if daily_schema is None:
                raise RuntimeError("板块日度资金流表结构未注册,拒绝假初始化")

            # 检查板块分时表
            intraday_schema = self.table_manager.get_schema(TableType.SECTOR_FUND_FLOW_INTRADAY)
            if intraday_schema is None:
                raise RuntimeError("板块分时资金流表结构未注册,拒绝假初始化")

            logger.info("板块资金流表结构验证通过")
        except Exception as e:
            logger.error(f"验证板块表结构失败: {e}")
            raise

    def _get_sector_database_path(self) -> str:
        """
        获取板块资金流数据所在数据库文件路径

        优先通过资产数据库管理器解析 SECTOR 资产类型的数据库文件；
        解析失败时降级为当前目录下的默认板块数据库文件。

        Returns:
            str: 数据库文件路径
        """
        try:
            from ..asset_database_manager import get_asset_database_manager
            return get_asset_database_manager().get_database_path(AssetType.SECTOR)
        except Exception as e:
            logger.warning(f"解析板块数据库路径失败，使用默认路径: {e}")
            return "sector_data.duckdb"

    @staticmethod
    def _restore_cached(cached_data):
        if isinstance(cached_data, dict) and 'records' in cached_data:
            _df = pd.DataFrame(cached_data['records'])
            _df.attrs.update(cached_data.get('attrs') or {})
            return _df
        return pd.DataFrame(cached_data)

    def _cache_sector(self, cache_key, data, ttl):
        if data.attrs.get('error') or data.attrs.get('partial') or data.attrs.get('degraded') or data.attrs.get('stale'):
            return
        self.cache_manager.set(cache_key, {'records': data.to_dict('records'), 'attrs': dict(data.attrs)}, ttl=ttl)

    def get_sector_fund_flow_ranking(self, date_range: str, sort_by: str = 'main_net_inflow') -> pd.DataFrame:
        """
        获取板块资金流排行榜

        Args:
            date_range: 时间范围，如 "today", "3d", "5d", "1m"
            sort_by: 排序字段，默认按主力净流入排序

        Returns:
            pd.DataFrame: 板块排行榜数据
        """
        try:
            # 解析日期范围
            target_date = self._parse_date_range(date_range)

            # 生成缓存键
            cache_key = SectorCacheKeys.get_ranking_key(target_date, sort_by)

            # 先尝试从缓存获取
            if self.cache_manager:
                cached_data = self.cache_manager.get(cache_key)
                if cached_data is not None:
                    logger.debug(f"从缓存获取板块排行榜数据: {cache_key}")
                    return self._restore_cached(cached_data)

            # 缓存未命中，从数据库查询
            data = self._query_ranking_from_database(target_date, sort_by)

            # 更新缓存
            if self.cache_manager and not data.empty:
                ttl = SectorCacheKeys.TTL_CONFIG['realtime_ranking']; ttl = timedelta(seconds=ttl) if hasattr(self.cache_manager,'_l1_cache') else ttl
                self._cache_sector(cache_key, data, ttl)
                logger.debug(f"板块排行榜数据已缓存: {cache_key}")

            return data

        except Exception as e:
            logger.error(f"获取板块资金流排行榜失败: {e}")
            logger.error(traceback.format_exc())
            _e=pd.DataFrame(); _e.attrs['error']=str(e); return _e

    def get_sector_historical_trend(self, sector_id: str, period: int = 30) -> pd.DataFrame:
        """
        获取单板块历史趋势数据

        Args:
            sector_id: 板块ID，如 "BK0001"
            period: 查询天数，默认30天

        Returns:
            pd.DataFrame: 板块历史趋势数据
        """
        try:
            # 生成缓存键
            cache_key = SectorCacheKeys.get_trend_key(sector_id, period) + ':' + datetime.now().strftime('%Y-%m-%d')

            # 先尝试从缓存获取
            if self.cache_manager:
                cached_data = self.cache_manager.get(cache_key)
                if cached_data is not None:
                    logger.debug(f"从缓存获取板块趋势数据: {cache_key}")
                    return self._restore_cached(cached_data)

            # 缓存未命中，从数据库查询
            data = self._query_trend_from_database(sector_id, period)

            # 更新缓存
            if self.cache_manager and not data.empty:
                ttl = SectorCacheKeys.TTL_CONFIG['daily_trend']; ttl = timedelta(seconds=ttl) if hasattr(self.cache_manager,'_l1_cache') else ttl
                self._cache_sector(cache_key, data, ttl)
                logger.debug(f"板块趋势数据已缓存: {cache_key}")

            return data

        except Exception as e:
            logger.error(f"获取板块历史趋势失败: sector_id={sector_id}, period={period}, error={e}")
            logger.error(traceback.format_exc())
            _e=pd.DataFrame(); _e.attrs['error']=str(e); return _e

    def get_sector_intraday_flow(self, sector_id: str, date: str) -> pd.DataFrame:
        """
        获取板块分时资金流数据

        Args:
            sector_id: 板块ID，如 "BK0001"
            date: 查询日期，格式 "YYYY-MM-DD"

        Returns:
            pd.DataFrame: 板块分时资金流数据
        """
        try:
            # 生成缓存键
            cache_key = SectorCacheKeys.get_intraday_key(sector_id, date)

            # 先尝试从缓存获取
            if self.cache_manager:
                cached_data = self.cache_manager.get(cache_key)
                if cached_data is not None:
                    logger.debug(f"从缓存获取板块分时数据: {cache_key}")
                    return self._restore_cached(cached_data)

            # 缓存未命中，从数据库查询
            data = self._query_intraday_from_database(sector_id, date)

            # 更新缓存
            if self.cache_manager and not data.empty:
                ttl = SectorCacheKeys.TTL_CONFIG['intraday_detail']; ttl = timedelta(seconds=ttl) if hasattr(self.cache_manager,'_l1_cache') else ttl
                self._cache_sector(cache_key, data, ttl)
                logger.debug(f"板块分时数据已缓存: {cache_key}")

            return data

        except Exception as e:
            logger.error(f"获取板块分时资金流失败: sector_id={sector_id}, date={date}, error={e}")
            logger.error(traceback.format_exc())
            _e=pd.DataFrame(); _e.attrs['error']=str(e); return _e

    def import_sector_historical_data(self, source: str, start_date: str, end_date: str) -> Dict[str, Any]:
        """
        导入板块历史数据

        Args:
            source: 数据源名称，如 "akshare", "eastmoney"
            start_date: 开始日期，格式 "YYYY-MM-DD"
            end_date: 结束日期，格式 "YYYY-MM-DD"

        Returns:
            Dict[str, Any]: 导入结果统计信息
        """
        try:
            logger.info(f"开始导入板块历史数据: source={source}, start_date={start_date}, end_date={end_date}")

            # 通过TET数据管道获取数据，失败时fallback到直接数据源
            result = None
            if self.tet_pipeline:
                result = self._import_via_tet_pipeline(source, start_date, end_date)
                from core.bool_parsing import strict_bool as _sbs
                if not isinstance(result, dict) or not _sbs(result.get('success'), default=False):
                    logger.warning(f"TET管道导入失败: {result.get('error', 'Unknown error')}, 回退到直接数据源")
                    result = self._import_via_direct_source(source, start_date, end_date)
            else:
                # 降级到直接数据源获取
                result = self._import_via_direct_source(source, start_date, end_date)

            logger.info(f"板块历史数据导入完成: {result}")
            return result

        except Exception as e:
            logger.error(f"导入板块历史数据失败: {e}")
            logger.error(traceback.format_exc())
            return {
                "success": False,
                "error": str(e),
                "processed_count": 0,
                "failed_count": 0
            }

    def _parse_date_range(self, date_range: str) -> str:
        """
        解析日期范围到具体日期

        Args:
            date_range: 日期范围字符串

        Returns:
            str: 目标日期，格式 "YYYY-MM-DD"
        """
        today = datetime.now().date()

        if date_range.lower() in ["today", "1d"]:
            return today.strftime("%Y-%m-%d")
        elif date_range.lower() in ["3d"]:
            return (today - timedelta(days=3)).strftime("%Y-%m-%d")
        elif date_range.lower() in ["7d"]:
            return (today - timedelta(days=7)).strftime("%Y-%m-%d")
        elif date_range.lower() in ["5d"]:
            return (today - timedelta(days=5)).strftime("%Y-%m-%d")
        elif date_range.lower() in ["10d"]:
            return (today - timedelta(days=10)).strftime("%Y-%m-%d")
        elif date_range.lower() in ["1m", "30d"]:
            return (today - timedelta(days=30)).strftime("%Y-%m-%d")
        else:
            datetime.strptime(date_range, "%Y-%m-%d")  # 非法口径抛错,不查空冒充暂无数据
            return date_range

    def _query_ranking_from_database(self, target_date: str, sort_by: str) -> pd.DataFrame:
        """
        从数据库查询板块排行榜数据

        Args:
            target_date: 目标日期
            sort_by: 排序字段

        Returns:
            pd.DataFrame: 查询结果
        """
        try:
            from core.quant_rules import validate_sql_identifier
            # API口径映射到表真实列;无对应列的口径不映射冒充
            sort_by = {'change_pct': 'avg_change_pct',
                       'large_inflow': 'large_order_net_inflow',
                       'medium_inflow': 'medium_order_net_inflow',
                       'small_inflow': 'small_order_net_inflow'}.get(sort_by, sort_by)
            sort_by = validate_sql_identifier(sort_by, allowlist={
                'main_net_inflow','retail_net_inflow','total_turnover','stock_count',
                'rise_count','fall_count','avg_change_pct','rank_by_amount',
                'rank_by_ratio','data_quality_score','trade_date',
                'large_order_net_inflow','medium_order_net_inflow',
                'small_order_net_inflow'})
            # 构造SQL查询（值走绑定参数，排序列走白名单）
            sql = f"""
            SELECT 
                sector_id,
                sector_name,
                sector_code,
                trade_date,
                main_net_inflow,
                retail_net_inflow,
                large_order_net_inflow AS large_inflow,
                medium_order_net_inflow AS medium_inflow,
                small_order_net_inflow AS small_inflow,
                avg_change_pct AS change_pct,
                total_turnover,
                stock_count,
                rise_count,
                fall_count,
                avg_change_pct,
                rank_by_amount,
                rank_by_ratio,
                data_source,
                data_quality_score
            FROM sector_fund_flow_daily 
            WHERE trade_date = ?
            ORDER BY {sort_by} DESC
            LIMIT 100
            """

            # 执行查询：通过DuckDB连接管理器执行SQL并返回DataFrame
            if not self.duckdb_manager:
                _e = pd.DataFrame(); _e.attrs['error'] = 'duckdb manager unavailable'; return _e

            with self.duckdb_manager.get_connection(self._get_sector_database_path()) as conn:
                df = conn.execute(sql, [target_date]).fetchdf()

            if df.empty:
                logger.debug(f"板块排行榜无数据: date={target_date}, sort_by={sort_by}")
            return df

        except Exception as e:
            # 表不存在属正常降级场景，仅记录warning；其余错误记录error
            if "does not exist" in str(e) or "Table with name" in str(e) or "Catalog Error" in str(e):
                logger.warning(f"板块资金流表不存在，返回空结果（降级）: {e}")
            else:
                logger.error(f"数据库查询板块排行榜失败: {e}")
            _e = pd.DataFrame(); _e.attrs['error'] = str(e); return _e

    def _query_trend_from_database(self, sector_id: str, period: int) -> pd.DataFrame:
        """
        从数据库查询板块趋势数据

        Args:
            sector_id: 板块ID
            period: 查询天数

        Returns:
            pd.DataFrame: 查询结果
        """
        try:
            # 计算开始日期
            end_date = datetime.now().date()
            start_date = end_date - timedelta(days=period)

            # 构造SQL查询
            sql = f"""
            SELECT 
                sector_id,
                sector_name,
                trade_date,
                main_net_inflow,
                retail_net_inflow,
                avg_change_pct,
                rank_by_amount,
                data_source
            FROM sector_fund_flow_daily 
            WHERE sector_id = ?
              AND trade_date >= ?
              AND trade_date <= ?
            ORDER BY trade_date ASC
            """

            # 执行查询：通过DuckDB连接管理器执行SQL并返回DataFrame
            if not self.duckdb_manager:
                _e = pd.DataFrame(); _e.attrs['error'] = 'duckdb manager unavailable'; return _e

            with self.duckdb_manager.get_connection(self._get_sector_database_path()) as conn:
                df = conn.execute(sql, [sector_id, str(start_date), str(end_date)]).fetchdf()

            if df.empty:
                logger.debug(f"板块趋势无数据: sector_id={sector_id}, period={period}")
            return df

        except Exception as e:
            # 表不存在属正常降级场景，仅记录warning；其余错误记录error
            if "does not exist" in str(e) or "Table with name" in str(e) or "Catalog Error" in str(e):
                logger.warning(f"板块资金流表不存在，返回空结果（降级）: {e}")
            else:
                logger.error(f"数据库查询板块趋势失败: {e}")
            _e = pd.DataFrame(); _e.attrs['error'] = str(e); return _e

    def _query_intraday_from_database(self, sector_id: str, date: str) -> pd.DataFrame:
        """
        从数据库查询板块分时数据

        Args:
            sector_id: 板块ID
            date: 查询日期

        Returns:
            pd.DataFrame: 查询结果
        """
        try:
            # 构造SQL查询
            sql = f"""
            SELECT 
                sector_id,
                trade_date,
                trade_time,
                cumulative_main_inflow,
                cumulative_retail_inflow,
                interval_main_inflow,
                interval_retail_inflow,
                main_inflow_speed,
                active_degree,
                data_source
            FROM sector_fund_flow_intraday 
            WHERE sector_id = ?
              AND trade_date = ?
            ORDER BY trade_time ASC
            """

            # 执行查询：通过DuckDB连接管理器执行SQL并返回DataFrame
            if not self.duckdb_manager:
                _e = pd.DataFrame(); _e.attrs['error'] = 'duckdb manager unavailable'; return _e

            with self.duckdb_manager.get_connection(self._get_sector_database_path()) as conn:
                df = conn.execute(sql, [sector_id, date]).fetchdf()

            if df.empty:
                logger.debug(f"板块分时无数据: sector_id={sector_id}, date={date}")
            return df

        except Exception as e:
            # 表不存在属正常降级场景，仅记录warning；其余错误记录error
            if "does not exist" in str(e) or "Table with name" in str(e) or "Catalog Error" in str(e):
                logger.warning(f"板块资金流表不存在，返回空结果（降级）: {e}")
            else:
                logger.error(f"数据库查询板块分时数据失败: {e}")
            _e = pd.DataFrame(); _e.attrs['error'] = str(e); return _e

    def _import_via_tet_pipeline(self, source: str, start_date: str, end_date: str) -> Dict[str, Any]:
        """
        通过TET数据管道导入数据

        Args:
            source: 数据源
            start_date: 开始日期
            end_date: 结束日期

        Returns:
            Dict[str, Any]: 导入结果
        """
        try:
            # 构造TET查询
            query = StandardQuery(
                asset_type=AssetType.SECTOR,
                data_type=DataType.SECTOR_FUND_FLOW,
                symbol="",  # 空表示所有板块
                extra_params={
                    "start_date": start_date,
                    "end_date": end_date,
                    "data_source": source
                }
            )

            # 执行TET管道处理
            result = self.tet_pipeline.process(query)

            if result and result.success:
                processed_count = self._batch_insert_sector_data(result.data)
                _src = len(result.data) if result.data is not None else 0
                _failed = max(0, _src - processed_count)
                return {
                    "success": processed_count > 0,
                    "degraded": _src == 0,
                    "status": "no_data" if _src == 0 else ("partial" if _failed else "ok"),
                    "processed_count": processed_count,
                    "failed_count": _failed,
                    "source": source,
                    "date_range": f"{start_date} to {end_date}"
                }
            else:
                logger.warning(f"TET管道处理失败: {result.error if result else 'Unknown error'}")
                return {
                    "success": False,
                    "error": result.error if result else "TET pipeline failed",
                    "processed_count": 0,
                    "failed_count": 1
                }

        except Exception as e:
            logger.error(f"TET管道导入失败: {e}")
            return {
                "success": False,
                "error": str(e),
                "processed_count": 0,
                "failed_count": 1
            }

    def _import_via_direct_source(self, source: str, start_date: str, end_date: str) -> Dict[str, Any]:
        """
        直接从数据源导入数据（降级方案）

        Args:
            source: 数据源
            start_date: 开始日期
            end_date: 结束日期

        Returns:
            Dict[str, Any]: 导入结果
        """
        try:
            logger.info(f"使用直接数据源导入: {source}")

            if source.lower() == "akshare":
                # 直连源只有今日快照: 请求 end_date 非今日时落库即把今日数据
                # 盖上历史日期毒化历史表, 拒绝并明示 degraded
                _today = datetime.now().strftime('%Y-%m-%d')
                _end = str(end_date or _today)[:10]
                if _end != _today:
                    return {"success": False, "status": "degraded",
                            "error": f"直连源仅今日快照({_today}), 请求 end_date={_end} 历史区间无真实历史数据, 拒绝落库",
                            "processed_count": 0, "failed_count": 1,
                            "source": source,
                            "date_range": f"{start_date} to {end_date}",
                            "actual_date": _today}
                from plugins.data_sources.stock.akshare_plugin import AKSharePlugin
                from core.plugin_types import AssetType

                akshare_plugin = AKSharePlugin()
                akshare_plugin.initialize()

                periods = ["今日"]  # 日度表无period列,多周期同表落库会重复毒化;5日/10日仅插件查询不落日度表
                total_processed = 0
                _failed_periods = []

                for period in periods:
                    try:
                        logger.info(f"获取{period}板块资金流数据...")
                        df = akshare_plugin.get_sector_fund_flow_data(data_type=period)

                        if df is not None and not df.empty:
                            processed_count = self._process_and_store_sector_data(df, period, start_date, end_date)
                            if processed_count < 0:
                                _failed_periods.append(period)
                                logger.error(f"{period}数据处理/入库失败")
                            else:
                                total_processed += processed_count
                                logger.info(f"{period}数据处理完成: {processed_count} 条")
                        else:
                            logger.warning(f"{period}未获取到数据")
                            _failed_periods.append(period)
                    except Exception as e:
                        logger.error(f"获取{period}数据失败: {e}")
                        _failed_periods.append(period)
                        continue

                return {
                    "success": total_processed > 0 and not _failed_periods,
                    "status": "partial" if total_processed > 0 and _failed_periods else ("ok" if total_processed > 0 else "no_data"),
                    "error": None if total_processed > 0 else "未获取到任何数据",
                    "processed_count": total_processed,
                    "failed_count": len(_failed_periods),
                    "failed_periods": _failed_periods,
                    "source": source,
                    "date_range": f"{start_date} to {end_date}"
                }

            else:
                logger.warning(f"暂不支持的数据源: {source}")
                return {
                    "success": False,
                    "error": f"不支持的数据源: {source}",
                    "processed_count": 0,
                    "failed_count": 1
                }

        except Exception as e:
            logger.error(f"直接数据源导入失败: {e}")
            return {
                "success": False,
                "error": str(e),
                "processed_count": 0,
                "failed_count": 1
            }

    def _process_and_store_sector_data(self, df: pd.DataFrame, period: str, start_date: str, end_date: str) -> int:
        """
        处理和存储板块数据

        Args:
            df: 原始数据DataFrame
            period: 数据周期
            start_date: 开始日期
            end_date: 结束日期

        Returns:
            int: 处理的数据条数
        """
        try:
            if df.empty:
                return 0

            # 标准化数据格式
            processed_df = self._standardize_sector_data(df, period, end_date=end_date)

            if processed_df.empty:
                return -1  # 非空源标准化后为空=失败,不冒充成功0条

            # 插入数据库
            return self._batch_insert_sector_data(processed_df)

        except Exception as e:
            logger.error(f"处理和存储板块数据失败: {e}")
            return -1  # 失败与真空0条区分,调用方记failed_periods

    def _standardize_sector_data(self, df: pd.DataFrame, period: str, end_date: str = None) -> pd.DataFrame:
        """
        标准化板块数据格式

        Args:
            df: 原始数据
            period: 数据周期

        Returns:
            pd.DataFrame: 标准化后的数据
        """
        try:
            if end_date:
                _ed = pd.to_datetime(end_date, errors='coerce')
                from core.future_gate import moment_is_future as _mif221
                if pd.isna(_ed) or _mif221(_ed, date_only=True):
                    logger.error(f'板块数据end_date非法/未来拒绝落库: {end_date!r}')
                    return pd.DataFrame()
            # 创建标准化数据框
            # 数据日期用请求 end_date(聚合区间终点),不用抓取当天冒充
            result = {}
            result['date'] = end_date or datetime.now().strftime('%Y-%m-%d')
            result['period'] = period
            result['created_at'] = datetime.now().isoformat()

            _name_col = '名称' if '名称' in df.columns else ('sector_name' if 'sector_name' in df.columns else None)
            _code_col = '代码' if '代码' in df.columns else ('sector_code' if 'sector_code' in df.columns else None)
            if _name_col is None:
                logger.error('板块数据缺名称列,拒绝落库空壳')
                return pd.DataFrame()
            result['sector_name'] = df[_name_col].fillna('').astype(str).str.strip()
            _codes = (df[_code_col].fillna('').astype(str).str.strip()
                      if _code_col else pd.Series('', index=df.index))
            # 无代码板块以名称为稳定身份,不得全塌缩成空code只剩1行
            result['sector_code'] = _codes.where(_codes != '', result['sector_name'])
            if 'data_source' in df.columns:
                result['data_source'] = df['data_source'].fillna('unknown')

            float_field_map = {
                '主力净流入': 'main_net_inflow',
                '主力净流入占比': 'main_net_inflow_ratio',
                '超大单净流入': 'super_large_net_inflow',
                '大单净流入': 'large_net_inflow',
                '中单净流入': 'medium_net_inflow',
                '小单净流入': 'small_net_inflow',
                '涨跌幅': 'change_percent',
                '换手率': 'turnover_rate',
                '成交量': 'volume',
                '成交额': 'amount',
            }
            _en_alias = {'main_net_inflow_ratio': 'main_net_inflow_pct'}
            for src_col, dst_col in float_field_map.items():
                _src = src_col if src_col in df.columns else (dst_col if dst_col in df.columns else _en_alias.get(dst_col))
                if _src and _src in df.columns:
                    _raw = df[_src]
                    if _raw.dtype == bool:
                        _raw = _raw.astype(object).where(~_raw.isna(), None)
                        _raw = pd.Series([None if isinstance(v, bool) else v for v in _raw],
                                         index=df.index)
                    _num = pd.to_numeric(_raw, errors='coerce')
                    result[dst_col] = _num.where(np.isfinite(_num.astype(float)))
                else:
                    result[dst_col] = pd.Series(float('nan'), index=df.index)
            _out = pd.DataFrame(result)
            _out = _out[_out['sector_name'].astype(str).str.strip() != '']
            _out = _out[_out['main_net_inflow'].notna()]
            _out = _out.drop_duplicates(subset=['sector_code'], keep='last')
            if _out.empty or _out['main_net_inflow'].isna().all():
                logger.error('板块数据名称为空或主力净流入全NaN,拒绝落库')
                return pd.DataFrame()
            return _out

        except Exception as e:
            logger.error(f"标准化板块数据失败: {e}")
            return pd.DataFrame()

    def _safe_float_convert(self, value) -> float:
        """安全转换为浮点数:缺失/非法/bool/Inf返NaN不编造0资金流"""
        try:
            if isinstance(value,bool) or value is None or pd.isna(value):
                return float('nan')
            if isinstance(value, str):
                # 处理百分比符号
                value = value.replace('%', '').replace(',', '')
                # 处理中文数字单位
                if '万' in value:
                    value = value.replace('万', '')
                    _r=float(value) * 10000
                elif '亿' in value:
                    value = value.replace('亿', '')
                    _r=float(value) * 100000000
                else:
                    _r=float(value)
            else:
                _r=float(value)
            import math as _m
            return _r if _m.isfinite(_r) else float('nan')
        except (ValueError, TypeError):
            return float('nan')

    def _batch_insert_sector_data(self, data: pd.DataFrame) -> int:
        """
        批量插入板块数据到数据库

        Args:
            data: 要插入的数据DataFrame

        Returns:
            int: 成功插入的记录数
        """
        _MAX_ROWS214 = 500000
        def _reject214(reason):
            self.last_batch_insert_error = reason
            logger.error(f'板块批量落库整批拒绝: {reason}')
            return 0
        try:
            self.last_batch_insert_error = None
            if data is None or not isinstance(data, pd.DataFrame):
                return _reject214('data非DataFrame')
            if data.empty:
                return 0
            if len(data) > _MAX_ROWS214:
                return _reject214(
                    f'行数{len(data)}超封顶{_MAX_ROWS214},拒绝全量物化落库(truncated=False,未部分插入)')
            if data.columns.duplicated().any():
                return _reject214('存在重复列名')
            data = data.copy()  # 不篡改调用方帧

            if not self.duckdb_manager:
                logger.warning("DuckDB管理器不可用，无法插入数据")
                return 0

            # 插入到日度表（主要用于板块资金流）
            table_name = "sector_fund_flow_daily"

            # ===== 列名对齐（P0-2 修复）=====
            if 'date' in data.columns and 'trade_date' not in data.columns:
                data = data.rename(columns={'date': 'trade_date'})
            if 'change_percent' in data.columns and 'avg_change_pct' not in data.columns:
                data = data.rename(columns={'change_percent': 'avg_change_pct'})
            if 'amount' in data.columns and 'total_turnover' not in data.columns:
                data = data.rename(columns={'amount': 'total_turnover'})

            for _req in ('sector_name', 'trade_date', 'main_net_inflow'):
                if _req not in data.columns:
                    return _reject214(f'缺必填列{_req}')
            # 身份列原始类型:须字符串/空, bool/数值不得 str() 洗成身份
            for _idc in ('sector_id', 'sector_code', 'sector_name', 'data_source'):
                if _idc in data.columns:
                    for _v in data[_idc].tolist():
                        if _v is None or (isinstance(_v, float) and _v != _v):
                            continue
                        if not isinstance(_v, str):
                            return _reject214(f'{_idc}含非字符串身份值{_v!r}')
            _names = data['sector_name'].fillna('').astype(str).str.strip()
            if (_names == '').any() or _names.str.lower().isin(
                    ['nan', 'none', 'null']).any():
                return _reject214('sector_name为空/非法')
            data['sector_name'] = _names
            _codes = (data['sector_code'].fillna('').astype(str).str.strip()
                      if 'sector_code' in data.columns
                      else pd.Series('', index=data.index))
            if 'sector_code' in data.columns:
                data['sector_code'] = _codes
            if 'sector_id' not in data.columns:
                data['sector_id'] = ''
            _sid = data['sector_id'].fillna('').astype(str).str.strip()
            # 身份互核:显式 sector_id 须等于 sector_code 或 sector_name
            # (无代码时以名称为身份);三者各说各话整批拒绝
            _explicit = _sid != ''
            _id_ok = (_sid == _codes) | (_sid == _names)
            if bool((_explicit & ~_id_ok).any()):
                _bad = data.loc[_explicit & ~_id_ok,
                                [c for c in ('sector_id', 'sector_code',
                                             'sector_name') if c in data.columns]]
                return _reject214(f'sector_id/code/name身份冲突: {_bad.head(3).to_dict("records")}')
            data['sector_id'] = _sid.where(_explicit, _codes).where(
                lambda s: s != '', _names)
            if (data['sector_id'].astype(str).str.strip() == '').any():
                return _reject214('sector_id身份为空')
            # 批内身份一致:同 id 不得对应多 code/name,同 code 不得对应多 name
            _ident = pd.DataFrame({'sid': data['sector_id'], 'code': _codes,
                                   'name': _names})
            for _key, _others in (('sid', ('code', 'name')), ('code', ('name',))):
                _sub = _ident[_ident[_key] != '']
                for _o in _others:
                    _nuniq = _sub.groupby(_key)[_o].nunique()
                    if bool((_nuniq > 1).any()):
                        return _reject214(f'批内{_key}对应多个{_o}身份冲突')
            if 'data_source' not in data.columns:
                data['data_source'] = 'unknown'  # 来源未知不冒充 akshare
            _srcs = data['data_source'].fillna('').astype(str).str.strip()
            if (_srcs == '').any():
                return _reject214('data_source为空')
            data['data_source'] = _srcs
            # 日期:可解析且不未来(纯日期>今天),垃圾/2999整批拒绝
            _dates = pd.to_datetime(data['trade_date'], errors='coerce')
            if _dates.isna().any():
                return _reject214('trade_date含不可解析值')
            from core.future_gate import axis_has_future as _ahf221
            if _ahf221(_dates, date_only=True):
                return _reject214('trade_date含未来日期')
            data['trade_date'] = _dates.dt.strftime('%Y-%m-%d')
            if 'created_at' in data.columns:
                _ca = pd.to_datetime(data['created_at'], errors='coerce')
                if _ca.isna().any() or _ahf221(_ca):
                    return _reject214('created_at不可解析/未来')
            # 数值:main 必有限非 bool;可选列 bool/inf 拒绝,NaN 视为缺失转 None
            import math as _math214
            for _nc in ('main_net_inflow', 'avg_change_pct', 'total_turnover'):
                if _nc not in data.columns:
                    continue
                _vals = []
                for _v in data[_nc].tolist():
                    if isinstance(_v, bool) or type(_v).__name__ == 'bool_':
                        return _reject214(f'{_nc}含bool数值')
                    try:
                        _f = float(_v) if _v is not None else float('nan')
                    except (TypeError, ValueError):
                        return _reject214(f'{_nc}含非数值{_v!r}')
                    if _math214.isinf(_f):
                        return _reject214(f'{_nc}含inf')
                    if _math214.isnan(_f):
                        if _nc == 'main_net_inflow':
                            return _reject214('main_net_inflow含NaN/缺失')
                        _vals.append(None)
                    else:
                        _vals.append(_f)
                data[_nc] = _vals

            # 最终插入列（全部为表结构真实存在的列）
            columns = [
                'sector_id', 'sector_name', 'sector_code', 'trade_date',
                'main_net_inflow', 'avg_change_pct', 'total_turnover',
                'data_source', 'created_at'
            ]
            columns = [c for c in columns if c in data.columns]

            placeholders = ', '.join(['?' for _ in columns])
            column_names = ', '.join(columns)

            insert_sql = f"""
                INSERT OR REPLACE INTO {table_name} ({column_names})
                VALUES ({placeholders})
            """

            # 准备批量插入的数据
            _key_cols=[c for c in ('sector_id','trade_date','data_source') if c in data.columns]
            if _key_cols:
                data = data.drop_duplicates(subset=_key_cols, keep='last')
            records = [tuple(x) for x in data[columns].values.tolist()]

            # 执行批量插入（get_connection 为上下文管理器，必须用 with 获取连接）
            with self.duckdb_manager.get_connection(self._get_sector_database_path()) as conn:
                # 显式事务:中途失败整批回滚,不部分落盘报全失败/重试重复插入
                conn.execute("BEGIN TRANSACTION")
                try:
                    conn.executemany(insert_sql, records)
                    conn.execute("COMMIT")
                except Exception:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    raise

            logger.info(f"成功插入 {len(records)} 条板块资金流数据到表 {table_name}")
            return len(records)

        except Exception as e:
            logger.error(f"批量插入板块数据失败: {e}")
            return 0

    def invalidate_sector_cache(self, sector_id: str) -> int:
        """失效指定板块缓存,返回真删除数;-1=失败/无缓存管理器(不假成功)"""
        if not self.cache_manager:
            return -1
        try:
            _cm = self.cache_manager
            _keys = set()
            for _attr, _store in (('_cache', getattr(_cm, '_cache', None)),
                                  ('_index', getattr(getattr(_cm, '_l2_cache', None), '_index', None)),
                                  ('_l1', getattr(getattr(_cm, '_l1_cache', None), '_cache', None))):
                if isinstance(_store, dict):
                    _keys |= {k for k in _store if sector_id in str(k) and 'sector' in str(k)}
            if hasattr(_cm, 'delete_pattern'):
                return int(_cm.delete_pattern(f"sector:*:{sector_id}:*"))
            _n = 0
            for _k in _keys:
                # CacheService键含命名空间前缀,delete需拆分;MultiLevel直接删
                if hasattr(_cm, '_l1_cache') and ':' in _k:
                    _ns, _orig = _k.split(':', 1)
                    if _cm.delete(_orig, namespace=_ns): _n += 1
                elif _cm.delete(_k):
                    _n += 1
            logger.info(f"已失效板块 {sector_id} 的 {_n} 个缓存条目")
            return _n
        except Exception as e:
            logger.error(f"失效板块缓存失败: sector_id={sector_id}, error={e}")
            return -1

    def get_service_status(self) -> Dict[str, Any]:
        """
        获取服务状态

        Returns:
            Dict[str, Any]: 服务状态信息
        """
        return {
            "initialized": self._initialized,
            "cache_manager_available": self.cache_manager is not None,
            "tet_pipeline_available": self.tet_pipeline is not None,
            "table_manager_available": self.table_manager is not None
        }

    def cleanup(self):
        """清理资源:置终态,清理后状态如实未初始化"""
        try:
            self._initialized = False
            self._disposed = True
            logger.info("SectorDataService 资源清理完成")
        except Exception as e:
            logger.error(f"SectorDataService 资源清理失败: {e}")


# 全局服务实例
_sector_data_service: Optional[SectorDataService] = None


def get_sector_data_service(cache_manager: Optional[MultiLevelCacheManager] = None,
                            tet_pipeline: Optional[TETDataPipeline] = None) -> SectorDataService:
    """
    获取板块数据服务的全局实例

    Args:
        cache_manager: 缓存管理器
        tet_pipeline: TET数据管道

    Returns:
        SectorDataService: 服务实例
    """
    global _sector_data_service

    if _sector_data_service is not None:
        if cache_manager is not None and _sector_data_service.cache_manager is not cache_manager:
            raise RuntimeError('SectorDataService单例已绑其他cache_manager,拒绝静默串绑')
        if tet_pipeline is not None and _sector_data_service.tet_pipeline is not tet_pipeline:
            raise RuntimeError('SectorDataService单例已绑其他tet_pipeline,拒绝静默串绑')
        return _sector_data_service
    _sector_data_service = SectorDataService(cache_manager, tet_pipeline)
    _sector_data_service.initialize()
    return _sector_data_service
