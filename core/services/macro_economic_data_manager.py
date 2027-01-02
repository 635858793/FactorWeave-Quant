"""
宏观经济数据管理器

提供宏观经济指标数据的获取、存储、分析和相关性计算功能。
支持GDP、CPI、PMI、利率等核心经济指标的管理。

作者: FactorWeave-Quant增强团队
版本: 1.0
日期: 2025-09-21
"""

import asyncio
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any, Tuple, Union
from dataclasses import dataclass, field
from enum import Enum
import pandas as pd
import numpy as np
from collections import defaultdict

from loguru import logger
from core.database.duckdb_manager import DuckDBConnectionManager
import duckdb
from core.data_source_extensions import IDataSourcePlugin
from core.data_standardization_engine import DataStandardizationEngine
from core.data_validator import DataValidator
from core.cache_freshness import is_fresh_ts, is_fresh_age

logger = logger.bind(module=__name__)


class SimpleDuckDBManager:
    """简单的DuckDB管理器包装器"""

    def __init__(self, db_path: str = ":memory:"):
        self.db_path = db_path
        if db_path != ":memory:":
            import os
            parent = os.path.dirname(os.path.abspath(db_path))
            os.makedirs(parent, exist_ok=True)
        self.conn = duckdb.connect(db_path)

    def execute(self, query: str, params=None):
        """执行SQL语句"""
        return self.conn.execute(query, params or [])

    def query(self, query: str, params=None) -> pd.DataFrame:
        """执行查询并返回DataFrame"""
        return self.conn.execute(query, params or []).df()

    def execute_many(self, query: str, rows) -> None:
        """批量执行（此前缺失，落库必失败）"""
        if rows:
            self.conn.executemany(query, rows)

    def copy_from_dataframe(self, df: pd.DataFrame, table_name: str):
        """从DataFrame复制数据到表"""
        from core.quant_rules import validate_sql_identifier
        table_name = validate_sql_identifier(table_name)
        self.conn.register(f"temp_{table_name}", df)
        self.conn.execute(f"INSERT INTO {table_name} SELECT * FROM temp_{table_name}")
        self.conn.unregister(f"temp_{table_name}")


class EconomicIndicatorType(Enum):
    """经济指标类型"""
    GDP = "gdp"                          # 国内生产总值
    CPI = "cpi"                          # 消费者价格指数
    PPI = "ppi"                          # 生产者价格指数
    PMI = "pmi"                          # 采购经理指数
    UNEMPLOYMENT_RATE = "unemployment"    # 失业率
    INTEREST_RATE = "interest_rate"      # 利率
    MONEY_SUPPLY = "money_supply"        # 货币供应量
    EXCHANGE_RATE = "exchange_rate"      # 汇率
    TRADE_BALANCE = "trade_balance"      # 贸易平衡
    FISCAL_BALANCE = "fiscal_balance"    # 财政平衡
    INDUSTRIAL_PRODUCTION = "industrial_production"  # 工业生产指数
    RETAIL_SALES = "retail_sales"        # 零售销售
    HOUSING_STARTS = "housing_starts"    # 新屋开工
    CONSUMER_CONFIDENCE = "consumer_confidence"  # 消费者信心指数


class IndicatorFrequency(Enum):
    """指标频率"""
    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    QUARTERLY = "quarterly"
    ANNUALLY = "annually"


@dataclass
class EconomicIndicator:
    """经济指标数据结构"""
    indicator_type: EconomicIndicatorType
    country: str                         # 国家/地区
    value: float                         # 指标值
    period: str                          # 时间周期 (YYYY-MM-DD, YYYY-MM, YYYY-Q1, YYYY)
    frequency: IndicatorFrequency        # 数据频率

    # 元数据
    unit: str = ""                       # 单位
    source: str = ""                     # 数据源
    release_date: Optional[datetime] = None  # 发布日期
    release_date_estimated: bool = False  # 发布日期是否为保守估计（非官方）
    revision: int = 0                    # 修订次数

    # 质量信息
    is_preliminary: bool = False         # 是否为初值
    is_revised: bool = False             # 是否为修订值
    confidence_level: float = None        # 置信度: 缺失=None未评估,不编造满分

    # 时间信息
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)


@dataclass
class IndicatorCorrelation:
    """指标相关性"""
    indicator1: EconomicIndicatorType
    indicator2: EconomicIndicatorType
    correlation_coefficient: float       # 相关系数
    p_value: float                      # p值
    sample_size: int                    # 样本数量
    time_period: Tuple[datetime, datetime]  # 时间范围

    # 相关性类型
    correlation_type: str = "pearson"    # pearson, spearman, kendall
    lag_periods: int = 0                # 滞后期数

    # 统计信息
    is_significant: bool = False         # 是否显著
    confidence_interval: Tuple[float, float] = (0.0, 0.0)  # 置信区间

    calculated_at: datetime = field(default_factory=datetime.now)
    country: str = ''
    frequency: str = ''
    data_version: int = 0
    persisted: bool = False


class MacroEconomicDataManager:
    """
    宏观经济数据管理器

    提供宏观经济数据管理功能：
    - 经济指标数据获取和存储
    - 数据标准化和验证
    - 指标相关性分析
    - 数据更新和同步
    - 历史数据查询
    """

    def __init__(self, data_standardizer=None, data_validator=None, db_path: str = "data/macro_economic.db"):
        self.duckdb_manager = SimpleDuckDBManager(db_path)
        self.data_standardizer = data_standardizer
        self.data_validator = data_validator

        # 数据源管理
        self.macro_plugins: Dict[str, IDataSourcePlugin] = {}

        # 缓存管理
        self._indicator_cache: Dict[str, List[EconomicIndicator]] = {}
        self._correlation_cache: Dict[str, IndicatorCorrelation] = {}
        self._macro_data_version = 0
        self._cache_ts = {}
        self._cache_ttl = 3600
        self.last_error = None

        # 配置
        self.supported_countries = ["CN", "US", "EU", "JP", "UK", "DE", "FR"]
        self.cache_ttl = timedelta(hours=6)  # 缓存6小时

        # 初始化数据库表
        self._initialize_database()

        logger.info("宏观经济数据管理器初始化完成")

    def _initialize_database(self):
        """初始化数据库表"""
        try:
            # 创建经济指标表
            create_indicators_table = """
            CREATE TABLE IF NOT EXISTS economic_indicators (
                id INTEGER PRIMARY KEY,
                indicator_type VARCHAR(50) NOT NULL,
                country VARCHAR(10) NOT NULL,
                value DOUBLE NOT NULL,
                period VARCHAR(20) NOT NULL,
                frequency VARCHAR(20) NOT NULL,
                unit VARCHAR(50),
                source VARCHAR(100),
                release_date TIMESTAMP,
                release_date_estimated BOOLEAN DEFAULT FALSE,
                revision INTEGER DEFAULT 0,
                is_preliminary BOOLEAN DEFAULT FALSE,
                is_revised BOOLEAN DEFAULT FALSE,
                confidence_level DOUBLE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(indicator_type, country, period, revision)
            );
            """

            # 创建指标相关性表
            create_correlations_table = """
            CREATE TABLE IF NOT EXISTS indicator_correlations (
                id INTEGER PRIMARY KEY,
                indicator1 VARCHAR(50) NOT NULL,
                indicator2 VARCHAR(50) NOT NULL,
                country VARCHAR(10) NOT NULL DEFAULT '',
                frequency VARCHAR(20) DEFAULT '',
                data_version INTEGER DEFAULT 0,
                correlation_coefficient DOUBLE NOT NULL,
                p_value DOUBLE NOT NULL,
                sample_size INTEGER NOT NULL,
                start_date TIMESTAMP NOT NULL,
                end_date TIMESTAMP NOT NULL,
                correlation_type VARCHAR(20) DEFAULT 'pearson',
                lag_periods INTEGER DEFAULT 0,
                is_significant BOOLEAN DEFAULT FALSE,
                confidence_interval_lower DOUBLE,
                confidence_interval_upper DOUBLE,
                calculated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(indicator1, indicator2, country, frequency, correlation_type, lag_periods, start_date, end_date)
            );
            """

            # 创建索引
            create_indicators_index = """
            CREATE INDEX IF NOT EXISTS idx_indicators_type_country_period 
            ON economic_indicators(indicator_type, country, period);
            """

            create_correlations_index = """
            CREATE INDEX IF NOT EXISTS idx_correlations_indicators 
            ON indicator_correlations(indicator1, indicator2);
            """

            # 执行SQL
            self.duckdb_manager.execute(create_indicators_table)
            # 旧表迁移：补 release_date_estimated 列
            self.duckdb_manager.execute(
                "ALTER TABLE economic_indicators ADD COLUMN IF NOT EXISTS "
                "release_date_estimated BOOLEAN DEFAULT FALSE")
            self.duckdb_manager.execute(create_correlations_table)
            for _col, _typ in (('country', "VARCHAR(10) DEFAULT ''"),
                               ('frequency', "VARCHAR(20) DEFAULT ''"),
                               ('data_version', 'INTEGER DEFAULT 0')):
                self.duckdb_manager.execute(
                    f"ALTER TABLE indicator_correlations ADD COLUMN IF NOT EXISTS {_col} {_typ}")
            self.duckdb_manager.execute(create_indicators_index)
            self.duckdb_manager.execute(create_correlations_index)

            logger.info("宏观经济数据库表初始化完成")

        except Exception as e:
            logger.error(f"初始化宏观经济数据库表失败: {e}")

    async def register_macro_plugin(self, plugin_id: str, plugin: IDataSourcePlugin):
        """注册宏观数据源插件"""
        try:
            self.macro_plugins[plugin_id] = plugin
            self._macro_data_version += 1
            self._correlation_cache.clear(); self._indicator_cache.clear()
            logger.info(f"宏观数据源插件已注册: {plugin_id}")
        except Exception as e:
            logger.error(f"注册宏观数据源插件失败: {plugin_id}, {e}")

    async def get_economic_indicator(self, indicator_type: EconomicIndicatorType, country: str,
                                     start_date: datetime, end_date: datetime,
                                     frequency: IndicatorFrequency = None,
                                     as_of: datetime = None) -> List[EconomicIndicator]:
        """
        获取经济指标数据。

        as_of（PIT 点时过滤）：只返回 release_date <= as_of 的记录，
        release_date 缺失的记录在 as_of 模式下 fail-closed 排除；
        同一 period 多个 revision 时只保留 as_of 时点已发布的最高 revision，
        防止用后来修订值回测过去（未来函数）。
        """
        try:
            cache_key = (f"{indicator_type.value}_{country}_{start_date.isoformat()}_{end_date.isoformat()}"
                         f"_{frequency.value if frequency else 'any'}"
                         f"_{as_of.isoformat() if as_of else 'latest'}")
            import time as _time
            if cache_key in self._indicator_cache and is_fresh_ts(self._cache_ts.get(cache_key,0), self._cache_ttl):
                import copy as _c
                return _c.deepcopy(self._indicator_cache[cache_key])  # PIT缓存不外泄活引用

            indicators = await self._query_indicators_from_db(
                indicator_type, country, start_date, end_date, frequency)

            _need_update = (not indicators) or self._need_data_update(indicators, end_date)
            _fetched = False
            if _need_update:
                new_indicators = await self._fetch_indicators_from_sources(
                    indicator_type, country, start_date, end_date, frequency)
                if new_indicators:
                    _fetched = True
                    await self._save_indicators_to_db(new_indicators)
                    # 落库后重查，拿到 revision/vintage 处理后的真实记录
                    indicators = await self._query_indicators_from_db(
                        indicator_type, country, start_date, end_date, frequency)

            if as_of is not None:
                indicators = [i for i in indicators
                              if i.release_date is not None and i.release_date <= as_of]
            indicators = self._deduplicate_and_sort_indicators(indicators)
            # 仅确认有数据或双源确认空才清错误;DB故障+外部空不包装成真无数据
            if indicators or not getattr(self, 'last_query_error', None):
                self.last_error = None
            else:
                self.last_error = self.last_query_error
            if indicators and not (_need_update and not _fetched):
                # 空/partial-stale(需更新未补齐)不入缓存防毒化
                import time as _time
                import copy as _c
                self._indicator_cache[cache_key] = _c.deepcopy(indicators)
                self._cache_ts[cache_key] = _time.time()
                while len(self._indicator_cache) > 256:
                    _old = next(iter(self._indicator_cache)); del self._indicator_cache[_old]; self._cache_ts.pop(_old, None)
            logger.info(f"经济指标获取完成: {indicator_type.value}-{country} {len(indicators)} 条"
                        + (f"（as_of={as_of.date()} PIT 过滤）" if as_of else ""))
            return indicators
        except Exception as e:
            logger.error(f"获取经济指标失败: {indicator_type.value} - {country}, {e}")
            self.last_error = str(e)
            return []

    async def _query_indicators_from_db(self, indicator_type: EconomicIndicatorType, country: str,
                                        start_date: datetime, end_date: datetime,
                                        frequency: IndicatorFrequency = None) -> List[EconomicIndicator]:
        """从数据库查询指标数据（按参考期结束日过滤，含全部 revision 供 PIT 选择）"""
        try:
            query = """
            SELECT indicator_type, country, value, period, frequency, unit, source,
                   release_date, COALESCE(release_date_estimated, FALSE), revision,
                   is_preliminary, is_revised, confidence_level, created_at, updated_at
            FROM economic_indicators
            WHERE indicator_type = ? AND country = ?
            """
            params = [indicator_type.value, country]
            if frequency:
                query += " AND frequency = ?"
                params.append(frequency.value)
            query += " ORDER BY period ASC, revision ASC"
            result = self.duckdb_manager.query(query, params)

            indicators = []
            self.last_query_dropped = 0
            for row in result.itertuples(index=False):
                if str(row[1]).strip().lower() != str(country).strip().lower() \
                        or str(row[0]).strip().lower() != indicator_type.value.lower():
                    self.last_query_dropped += 1
                    continue  # 身份不一致不盖章返回
                period_end = self._period_end(row[3])
                if period_end is None:
                    self.last_query_dropped += 1
                    self.last_period_error = f'unparseable_period:{row[3]!r}'
                    continue  # 不可解析不绕过区间过滤
                if not (start_date.date() <= period_end <= end_date.date()):
                    continue
                # 回读同写入侧校验:value 有限非bool、confidence 有限[0,1];
                # 坏行 dropped 计数,不洗进结果
                try:
                    if isinstance(row[2], bool):
                        raise ValueError('value bool')
                    _val = float(row[2])
                    if _val != _val or abs(_val) == float('inf'):
                        raise ValueError('value nonfinite')
                    _conf = None
                    if row[12] is not None and not pd.isna(row[12]):
                        if isinstance(row[12], bool):
                            raise ValueError('confidence bool')
                        _conf = float(row[12])
                        if _conf != _conf or abs(_conf) == float('inf') \
                                or not (0 <= _conf <= 1):
                            raise ValueError('confidence invalid')
                except (TypeError, ValueError) as _ve:
                    self.last_query_dropped += 1
                    self.last_query_error = f'bad_db_row_dropped:{_ve}'
                    continue
                indicators.append(EconomicIndicator(
                    indicator_type=EconomicIndicatorType(row[0]),
                    country=row[1], value=_val, period=row[3],
                    frequency=IndicatorFrequency(row[4]),
                    unit=row[5] or "", source=row[6] or "",
                    release_date=row[7] if not pd.isna(row[7]) else None,
                    release_date_estimated=bool(row[8]),
                    revision=int(row[9]) if row[9] is not None and not pd.isna(row[9]) else 0,
                    is_preliminary=bool(row[10]) if row[10] is not None and not pd.isna(row[10]) else False,
                    is_revised=bool(row[11]) if row[11] is not None and not pd.isna(row[11]) else False,
                    confidence_level=_conf,  # 已校验;空置信不编造满分
                    created_at=row[13] if row[13] is not None and not pd.isna(row[13]) else None,
                    updated_at=row[14] if row[14] is not None and not pd.isna(row[14]) else None,  # 空更新时间不冒充新鲜
                ))
            return indicators
        except Exception as e:
            logger.error(f"从数据库查询经济指标失败: {e}")
            self.last_query_error = str(e)
            return []

    @staticmethod
    def _period_end(period: str):
        """'2026-11'->月末;'2026-Q3'->季末;'2026'->年末;'2026-11-15'->当日;无法解析None"""
        import calendar as _cal
        from datetime import date as _date
        try:
            if period is None:
                return None
            _p = str(period).strip().replace('/', '-')
            if not _p:
                return None
            if "-Q" in _p.upper():
                year, quarter = _p.upper().split("-Q")
                _q = int(quarter)
                if not (1 <= _q <= 4):
                    return None
                month = _q * 3
                return _date(int(year), month, _cal.monthrange(int(year), month)[1])
            _parts = _p.split("-")
            if len(_parts) == 1:
                return _date(int(_parts[0]), 12, 31)
            if len(_parts) == 2:
                year, month = int(_parts[0]), int(_parts[1])
                if not (1 <= month <= 12):
                    return None
                return _date(year, month, _cal.monthrange(year, month)[1])
            if len(_parts) == 3:
                return _date(int(_parts[0]), int(_parts[1]), int(_parts[2][:2]))
            return None
        except (ValueError, IndexError, OverflowError):
            return None

    async def _fetch_indicators_from_sources(self, indicator_type: EconomicIndicatorType, country: str,
                                             start_date: datetime, end_date: datetime,
                                             frequency: IndicatorFrequency = None) -> List[EconomicIndicator]:
        """从数据源获取指标数据；每条记录经 model_converters 校验后才入管线"""
        indicators = []
        for plugin_id, plugin in self.macro_plugins.items():
            try:
                raw_data = await plugin.get_economic_indicator(
                    indicator_type.value, country, start_date, end_date,
                    frequency.value if frequency else None)
            except Exception as e:
                logger.error(f"从插件获取宏观数据失败: {plugin_id}, {e}")
                continue
            if not raw_data:
                logger.warning(f"宏观数据源 {plugin_id} 返回空: {indicator_type.value}-{country}")
                continue
            if self.data_standardizer is not None and hasattr(self.data_standardizer, "standardize_macro_data"):
                raw_data = self.data_standardizer.standardize_macro_data(raw_data, plugin_id)
            if self.data_validator is not None and hasattr(self.data_validator, "validate_macro_data"):
                if not self.data_validator.validate_macro_data(raw_data):
                    logger.warning(f"宏观数据验证失败，插件: {plugin_id}")
                    continue
            validated = []
            for item in raw_data:
                if isinstance(item, dict) and self._validate_via_model_converters(item):
                    validated.append(item)
            _converted = self._convert_to_indicators(validated, indicator_type, country)
            for _ind in _converted:
                _pe = self._period_end(_ind.period)
                if _pe is None or not (start_date.date() <= _pe <= end_date.date()):
                    self.last_convert_stats = getattr(self, 'last_convert_stats', {})
                    self.last_convert_stats['dropped_period_range'] = \
                        self.last_convert_stats.get('dropped_period_range', 0) + 1
                    continue
                indicators.append(_ind)
        return indicators

    @staticmethod
    def _validate_via_model_converters(item: Dict) -> bool:
        """用 MacroEconomicDataConverter 做字段/类型校验（缺校验字段的旧格式记录放行但标注）"""
        required = ("indicator_code", "indicator_name", "data_date", "frequency",
                    "value", "unit", "category")
        if not all(k in item for k in required):
            return True  # 旧插件格式：无转换器字段，靠 _convert_to_indicators 兜底
        try:
            from core.data.model_converters import MacroEconomicDataConverter
            MacroEconomicDataConverter.from_dict(dict(item))
            return True
        except Exception as e:
            logger.warning(f"宏观记录校验失败已丢弃 period={item.get('period')}: {e}")
            return False

    def _convert_to_indicators(self, data: List[Dict], indicator_type: EconomicIndicatorType, country: str) -> List[EconomicIndicator]:
        """转换并互核身份:country/indicator_code与请求不一致丢弃计数,不盖章。"""
        indicators = []
        _stats = {'dropped_identity': 0, 'dropped_period': 0, 'dropped_invalid': 0}
        self.last_convert_stats = _stats
        _country_alias = {'cn': 'cn', 'china': 'cn', '中国': 'cn', 'us': 'us',
                          'usa': 'us', 'united states': 'us', '美国': 'us'}
        def _norm_country(v):
            _s = str(v).strip().lower()
            return _country_alias.get(_s, _s)
        _code_alias = {'unemployment_rate': 'unemployment', 'unemployment': 'unemployment'}
        for item in data:
            try:
                if not isinstance(item, dict):
                    _stats['dropped_invalid'] += 1
                    continue
                _item_country = item.get('country')
                if _item_country not in (None, '') and \
                        _norm_country(_item_country) != _norm_country(country):
                    _stats['dropped_identity'] += 1
                    logger.warning(f"宏观身份不一致丢弃 country={_item_country!r} 请求={country!r}")
                    continue
                _code = item.get('indicator_code') or item.get('indicator_type') or item.get('indicator')
                if _code not in (None, ''):
                    _c = str(_code).strip().lower().replace('-', '_').replace(' ', '_')
                    _want = indicator_type.value.lower()
                    _name = indicator_type.name.lower()
                    _tokens = [t for t in _c.split('_') if t]
                    _ok = (_c in (_want, _name) or _code_alias.get(_c) == _want
                           or _want in _tokens or _name in _tokens
                           or _c.startswith(_want + '_') or _c.endswith('_' + _want))
                    if not _ok:
                        _stats['dropped_identity'] += 1
                        logger.warning(f"宏观身份不一致丢弃 indicator_code={_code!r} 请求={_want!r}")
                        continue
                _period = item.get('period')
                if _period in (None, ''):
                    _dd = item.get('data_date') or item.get('date')
                    _period = str(_dd)[:10] if _dd not in (None, '') else None
                if self._period_end(_period) is None:
                    _stats['dropped_period'] += 1
                    logger.warning(f"宏观period不可解析丢弃 period={_period!r}")
                    continue
                item = {**item, 'period': str(_period)}
                release_date = item.get('release_date')
                if isinstance(release_date, str):
                    release_date = datetime.fromisoformat(release_date)
                _val=item['value']
                if isinstance(_val,bool): raise ValueError('value bool')
                _val=float(_val)
                if _val!=_val or abs(_val)==float('inf'): raise ValueError('value nonfinite')
                _conf=item.get('confidence_level', None)
                if _conf is not None:
                    if isinstance(_conf,bool): raise ValueError('confidence bool')
                    _conf=float(_conf)
                    if _conf!=_conf or abs(_conf)==float('inf') or not (0<=_conf<=1):
                        raise ValueError('confidence invalid')
                indicators.append(EconomicIndicator(
                    indicator_type=indicator_type, country=country,
                    value=_val, period=item['period'],
                    frequency=IndicatorFrequency(item.get('frequency', 'monthly')),
                    unit=item.get('unit', ''), source=item.get('source', ''),
                    release_date=release_date,
                    release_date_estimated=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(item.get('release_date_estimated', False)),
                    revision=int(item.get('revision', 0)),
                    is_preliminary=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(item.get('is_preliminary', False)),
                    is_revised=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(item.get('is_revised', False)),
                    confidence_level=_conf,
                ))
            except Exception as e:
                _stats['dropped_invalid'] += 1
                logger.warning(f"跳过无法转换的宏观记录 {item.get('period') if isinstance(item, dict) else item!r}: {e}")
        return indicators

    async def _save_indicators_to_db(self, indicators: List[EconomicIndicator]):
        """保存指标数据（vintage 语义）。

        同 period 值未变 -> 只刷新 updated_at；
        值变化（源修订）-> 新增 revision+1 行，release_date 记为本次观测日，
        旧 revision 保留，PIT 查询按 as_of 选当时可见版本，防修订值泄漏回过去。
        初次回填为最新修订值 + 保守估计发布日，历史 PIT 精度以此为限（已标注）。
        """
        if not indicators:
            return
        now = datetime.now()
        inserted = revised = unchanged = 0
        try:
            for ind in indicators:
                existing = self.duckdb_manager.query(
                    "SELECT revision, value FROM economic_indicators "
                    "WHERE indicator_type=? AND country=? AND period=? "
                    "ORDER BY revision DESC LIMIT 1",
                    [ind.indicator_type.value, ind.country, ind.period])
                if len(existing) and float(existing.iloc[0]['value']) == ind.value:
                    self.duckdb_manager.execute(
                        "UPDATE economic_indicators SET updated_at=? "
                        "WHERE indicator_type=? AND country=? AND period=? AND revision=?",
                        [now, ind.indicator_type.value, ind.country, ind.period,
                         int(existing.iloc[0]['revision'])])
                    unchanged += 1
                    continue
                if len(existing):
                    revision = int(existing.iloc[0]['revision']) + 1
                    release_date = now  # 修订值自观测日起可见
                    estimated = False
                    is_revised = True
                    revised += 1
                else:
                    revision = ind.revision
                    release_date = ind.release_date
                    estimated = ind.release_date_estimated
                    is_revised = ind.is_revised
                    inserted += 1
                next_id = self.duckdb_manager.query(
                    "SELECT COALESCE(MAX(id), 0) + 1 AS nid FROM economic_indicators"
                ).iloc[0]['nid']
                self.duckdb_manager.execute(
                    "INSERT INTO economic_indicators (id, indicator_type, country, value, "
                    "period, frequency, unit, source, release_date, release_date_estimated, "
                    "revision, is_preliminary, is_revised, confidence_level, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [int(next_id), ind.indicator_type.value, ind.country, ind.value,
                     ind.period, ind.frequency.value, ind.unit, ind.source,
                     release_date, estimated, revision, ind.is_preliminary, is_revised,
                     ind.confidence_level, now, now])
            self._indicator_cache.clear(); self._correlation_cache.clear()
            self._macro_data_version += 1
            logger.info(f"宏观指标落库: 新增 {inserted} / 修订 {revised} / 未变 {unchanged}")
        except Exception as e:
            logger.error(f"保存经济指标到数据库失败: {e}")
            raise

    def _need_data_update(self, indicators: List[EconomicIndicator], end_date: datetime) -> bool:
        """检查是否需要更新数据"""
        try:
            if not indicators:
                return True

            # 更新时间未知=需更新,不冒充新鲜
            if any(x.updated_at is None for x in indicators):
                return True
            latest_indicator = max(indicators, key=lambda x: x.updated_at)
            time_diff = datetime.now() - latest_indicator.updated_at

            # 如果最后更新时间超过缓存TTL，需要更新
            if not is_fresh_age(time_diff.total_seconds(), self.cache_ttl):
                return True

            # 检查数据是否覆盖到结束日期
            latest_period = max(indicators, key=lambda x: x.period).period
            if latest_period < end_date.strftime('%Y-%m-%d'):
                return True

            return False

        except Exception as e:
            logger.error(f"检查数据更新需求失败: {e}")
            return True

    def _deduplicate_and_sort_indicators(self, indicators: List[EconomicIndicator]) -> List[EconomicIndicator]:
        """去重和排序指标数据"""
        try:
            # 按照指标类型、国家、周期、修订版本去重，保留最新的
            unique_indicators = {}

            for indicator in indicators:
                key = (indicator.indicator_type, indicator.country, indicator.period)
                if key not in unique_indicators or indicator.revision > unique_indicators[key].revision:
                    unique_indicators[key] = indicator

            # 按周期排序
            sorted_indicators = sorted(unique_indicators.values(), key=lambda x: x.period)

            return sorted_indicators

        except Exception as e:
            logger.error(f"去重和排序指标数据失败: {e}")
            return indicators

    async def calculate_indicator_correlation(self, indicator1: EconomicIndicatorType, indicator2: EconomicIndicatorType,
                                              country: str, start_date: datetime, end_date: datetime,
                                              correlation_type: str = "pearson", lag_periods: int = 0, frequency=None, as_of=None) -> Optional[IndicatorCorrelation]:
        """
        计算指标相关性

        Args:
            indicator1: 第一个指标
            indicator2: 第二个指标
            country: 国家代码
            start_date: 开始日期
            end_date: 结束日期
            correlation_type: 相关性类型 (pearson, spearman, kendall)
            lag_periods: 滞后期数

        Returns:
            IndicatorCorrelation: 相关性结果
        """
        try:
            logger.info(f"计算指标相关性: {indicator1.value} vs {indicator2.value} ({country})")

            # 检查缓存
            _srcs = ','.join(sorted(self.macro_plugins.keys()))
            cache_key = (f"{indicator1.value}_{indicator2.value}_{country}_{correlation_type}_{lag_periods}"
                         f"_{start_date.date()}_{end_date.date()}_f{frequency.value if frequency else 'any'}"
                         f"_asof{as_of.isoformat() if as_of else 'latest'}_v{self._macro_data_version}_src{_srcs}")
            import time as _time
            if cache_key in self._correlation_cache and is_fresh_ts(self._cache_ts.get('c:'+cache_key,0), self._cache_ttl):
                import copy as _c
                return _c.deepcopy(self._correlation_cache[cache_key])

            # 获取两个指标的数据
            data1 = await self.get_economic_indicator(indicator1, country, start_date, end_date, frequency=frequency, as_of=as_of)
            data2 = await self.get_economic_indicator(indicator2, country, start_date, end_date, frequency=frequency, as_of=as_of)

            if not data1 or not data2:
                logger.warning(f"指标数据不足，无法计算相关性")
                return None

            # 转换为DataFrame进行计算
            df1 = pd.DataFrame([{'period': ind.period, 'value': ind.value} for ind in data1])
            df2 = pd.DataFrame([{'period': ind.period, 'value': ind.value} for ind in data2])

            # 合并数据
            merged_df = pd.merge(df1, df2, on='period', suffixes=('_1', '_2')).sort_values('period').reset_index(drop=True)  # R3 lag needs chronological order

            if len(merged_df) < 3:
                logger.warning(f"有效数据点不足，无法计算相关性")
                return None

            # 应用滞后
            if lag_periods > 0:
                merged_df['value_2'] = merged_df['value_2'].shift(lag_periods)  # ind2 滞后 lag 期：用过去值，禁止 shift(-lag) 未来函数
                merged_df = merged_df.dropna()

            if len(merged_df) < 3:
                logger.warning(f"应用滞后后数据点不足，无法计算相关性")
                return None

            # 计算相关性
            values1 = merged_df['value_1'].values
            values2 = merged_df['value_2'].values

            if correlation_type == "pearson":
                correlation_coef, p_value = self._calculate_pearson_correlation(values1, values2)
            elif correlation_type == "spearman":
                correlation_coef, p_value = self._calculate_spearman_correlation(values1, values2)
            elif correlation_type == "kendall":
                correlation_coef, p_value = self._calculate_kendall_correlation(values1, values2)
            else:
                logger.error(f"不支持的相关性类型: {correlation_type}")
                return None

            import math as _math
            if not (_math.isfinite(correlation_coef) and _math.isfinite(p_value)):
                logger.warning("相关性为NaN/Inf(常数序列?),不缓存不落库")
                return None
            # 计算置信区间
            confidence_interval = self._calculate_confidence_interval(correlation_coef, len(merged_df))

            # 创建相关性对象
            correlation = IndicatorCorrelation(
                indicator1=indicator1,
                indicator2=indicator2,
                correlation_coefficient=correlation_coef,
                p_value=p_value,
                sample_size=len(merged_df),
                time_period=(start_date, end_date),
                correlation_type=correlation_type,
                lag_periods=lag_periods,
                is_significant=p_value < 0.05,
                confidence_interval=confidence_interval,
                country=country,
                frequency=frequency.value if frequency else '',
                data_version=self._macro_data_version
            )

            # 保存到数据库
            correlation.persisted = await self._save_correlation_to_db(correlation)

            # 更新缓存
            import copy as _c
            self._correlation_cache[cache_key] = _c.deepcopy(correlation)
            import time as _time; self._cache_ts['c:'+cache_key] = _time.time()
            while len(self._correlation_cache) > 256:
                _old = next(iter(self._correlation_cache)); del self._correlation_cache[_old]; self._cache_ts.pop('c:'+_old, None)

            logger.info(f"相关性计算完成: {correlation_coef:.4f} (p={p_value:.4f})")
            return correlation

        except Exception as e:
            logger.error(f"计算指标相关性失败: {e}")
            return None

    def _calculate_pearson_correlation(self, x: np.ndarray, y: np.ndarray) -> Tuple[float, float]:
        """计算皮尔逊相关系数"""
        try:
            from scipy.stats import pearsonr
            correlation, p_value = pearsonr(x, y)
            return float(correlation), float(p_value)
        except ImportError:
            correlation = np.corrcoef(x, y)[0, 1]
            n = len(x)
            from scipy.stats import t
            t_stat = correlation * np.sqrt((n - 2) / (1 - correlation**2))
            p_value = 2 * t.sf(abs(t_stat), df=n - 2)
            return float(correlation), float(p_value)

    def _calculate_spearman_correlation(self, x: np.ndarray, y: np.ndarray) -> Tuple[float, float]:
        """计算斯皮尔曼相关系数"""
        try:
            from scipy.stats import spearmanr
            correlation, p_value = spearmanr(x, y)
            return float(correlation), float(p_value)
        except ImportError:
            # 简化实现：使用排名后的皮尔逊相关
            from scipy.stats import rankdata
            rank_x = rankdata(x)
            rank_y = rankdata(y)
            return self._calculate_pearson_correlation(rank_x, rank_y)

    def _calculate_kendall_correlation(self, x: np.ndarray, y: np.ndarray) -> Tuple[float, float]:
        """计算肯德尔相关系数"""
        try:
            from scipy.stats import kendalltau
            correlation, p_value = kendalltau(x, y)
            return float(correlation), float(p_value)
        except ImportError:
            # 简化实现
            logger.warning("scipy未安装，使用简化的Kendall相关计算")
            return self._calculate_pearson_correlation(x, y)

    def _calculate_confidence_interval(self, correlation: float, sample_size: int, confidence_level: float = 0.95) -> Tuple[float, float]:
        """计算相关系数的置信区间"""
        try:
            if sample_size < 4 or not np.isfinite(correlation) or abs(correlation) >= 1:
                return (None, None)  # 样本不足/退化不冒充零宽确定区间

            # Fisher变换
            z = 0.5 * np.log((1 + correlation) / (1 - correlation))
            se = 1 / np.sqrt(sample_size - 3)

            # 置信区间
            alpha = 1 - confidence_level
            from scipy.stats import norm
            z_critical = norm.ppf(1 - alpha / 2)

            z_lower = z - z_critical * se
            z_upper = z + z_critical * se

            # 反Fisher变换
            r_lower = (np.exp(2 * z_lower) - 1) / (np.exp(2 * z_lower) + 1)
            r_upper = (np.exp(2 * z_upper) - 1) / (np.exp(2 * z_upper) + 1)

            return (float(r_lower), float(r_upper))

        except Exception as e:
            logger.error(f"计算置信区间失败: {e}")
            return (None, None)

    async def _save_correlation_to_db(self, correlation: IndicatorCorrelation) -> bool:
        """保存相关性;失败返False。先按country删同键再插,防旧唯一约束跨国覆盖。"""
        try:
            self.duckdb_manager.execute(
                "DELETE FROM indicator_correlations WHERE indicator1=? AND indicator2=? "
                "AND COALESCE(country,'')=? AND COALESCE(frequency,'')=? AND correlation_type=? "
                "AND lag_periods=? AND start_date=? AND end_date=?",
                [correlation.indicator1.value, correlation.indicator2.value,
                 correlation.country, correlation.frequency, correlation.correlation_type,
                 correlation.lag_periods, correlation.time_period[0], correlation.time_period[1]])
            self.duckdb_manager.execute(
                "INSERT INTO indicator_correlations (indicator1, indicator2, country, frequency, "
                "data_version, correlation_coefficient, p_value, sample_size, start_date, end_date, "
                "correlation_type, lag_periods, is_significant, confidence_interval_lower, "
                "confidence_interval_upper, calculated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [correlation.indicator1.value, correlation.indicator2.value, correlation.country,
                 correlation.frequency, correlation.data_version,
                 correlation.correlation_coefficient, correlation.p_value, correlation.sample_size,
                 correlation.time_period[0], correlation.time_period[1], correlation.correlation_type,
                 correlation.lag_periods, correlation.is_significant,
                 correlation.confidence_interval[0], correlation.confidence_interval[1],
                 correlation.calculated_at])
            return True
        except Exception as e:
            logger.error(f"保存相关性到数据库失败: {e}")
            return False

    def get_indicator_summary(self, country: str = None) -> Dict[str, Any]:
        """获取指标数据摘要"""
        try:
            query = """
            SELECT indicator_type, country, COUNT(*) as count,
                   MIN(period) as earliest_period, MAX(period) as latest_period,
                   AVG(value) as avg_value, MIN(value) as min_value, MAX(value) as max_value
            FROM economic_indicators
            """

            params = []
            if country:
                query += " WHERE country = ?"
                params.append(country)

            query += " GROUP BY indicator_type, country ORDER BY indicator_type, country"

            result = self.duckdb_manager.query(query, params)

            summary = {
                'total_indicators': len(result),
                'indicators_by_type': defaultdict(list),
                'countries': set(),
                'date_range': {'earliest': None, 'latest': None}
            }

            for row in result.itertuples(index=False):
                indicator_type, country_code, count, earliest, latest, avg_val, min_val, max_val = row

                summary['indicators_by_type'][indicator_type].append({
                    'country': country_code,
                    'count': count,
                    'earliest_period': earliest,
                    'latest_period': latest,
                    'avg_value': avg_val,
                    'min_value': min_val,
                    'max_value': max_val
                })

                summary['countries'].add(country_code)

                # 更新全局日期范围
                if not summary['date_range']['earliest'] or earliest < summary['date_range']['earliest']:
                    summary['date_range']['earliest'] = earliest
                if not summary['date_range']['latest'] or latest > summary['date_range']['latest']:
                    summary['date_range']['latest'] = latest

            summary['countries'] = list(summary['countries'])
            summary['indicators_by_type'] = dict(summary['indicators_by_type'])

            return summary

        except Exception as e:
            logger.error(f"获取指标摘要失败: {e}")
            return {'error': str(e), 'degraded': True}

    def cleanup_cache(self):
        """清理缓存"""
        try:
            self._indicator_cache.clear()
            self._correlation_cache.clear()
            self._cache_ts.clear()
            logger.info("宏观经济数据缓存已清理")
        except Exception as e:
            logger.error(f"清理缓存失败: {e}")

    def cleanup(self):
        """清理资源"""
        try:
            self.cleanup_cache()
            logger.info("宏观经济数据管理器资源清理完成")
        except Exception as e:
            logger.error(f"资源清理失败: {e}")


def create_default_macro_manager(db_path: str = "data/macro_economic.db") -> MacroEconomicDataManager:
    """创建接好 AkShare 宏观源的管理器（统一入口）"""
    from core.services.macro_akshare_source import AkShareMacroSource
    manager = MacroEconomicDataManager(db_path=db_path)
    manager.macro_plugins[AkShareMacroSource.plugin_id] = AkShareMacroSource()
    return manager


def refresh_macro_indicator_sync(manager: MacroEconomicDataManager,
                                 indicator_type: EconomicIndicatorType,
                                 country: str = "CN",
                                 as_of: datetime = None) -> List[EconomicIndicator]:
    """同步抓取+落库+查询（供 GUI/统一数据管理器等同步调用方）"""
    start = datetime(2000, 1, 1)
    end = datetime.now()
    return asyncio.run(manager.get_economic_indicator(
        indicator_type, country, start, end, as_of=as_of))
