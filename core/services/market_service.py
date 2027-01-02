"""
统一市场服务 - 架构精简重构版本

整合所有市场管理器功能，提供统一的市场数据和股票信息管理接口。
整合IndustryManager、StockManager、MarketDataManager等。
完全重构以符合15个核心服务的架构精简目标。
"""

import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, List, Optional, Union, Set, Tuple
from collections import defaultdict, deque
import json

from loguru import logger

from .base_service import BaseService
from ..events import EventBus, get_event_bus
from ..containers import ServiceContainer, get_service_container


class MarketType(Enum):
    """市场类型"""
    SHANGHAI = "SH"      # 上海证券交易所
    SHENZHEN = "SZ"      # 深圳证券交易所
    BEIJING = "BJ"       # 北京证券交易所
    HONGKONG = "HK"      # 香港交易所
    NASDAQ = "NASDAQ"    # 纳斯达克
    NYSE = "NYSE"        # 纽约证券交易所


class StockType(Enum):
    """股票类型"""
    STOCK = "stock"           # 普通股票
    INDEX = "index"           # 指数
    ETF = "etf"               # ETF基金
    BOND = "bond"             # 债券
    FUTURE = "future"         # 期货
    OPTION = "option"         # 期权
    CURRENCY = "currency"     # 货币


class IndustryLevel(Enum):
    """行业级别"""
    LEVEL1 = "level1"    # 一级行业
    LEVEL2 = "level2"    # 二级行业
    LEVEL3 = "level3"    # 三级行业


class DataSource(Enum):
    """数据源"""
    SINA = "sina"
    TENCENT = "tencent"
    EASTMONEY = "eastmoney"
    AKSHARE = "akshare"
    TUSHARE = "tushare"
    LOCAL = "local"


@dataclass
class StockInfo:
    """股票信息"""
    symbol: str
    name: str
    market: MarketType
    stock_type: StockType
    industry_code: Optional[str] = None
    industry_name: Optional[str] = None
    sector: Optional[str] = None
    listing_date: Optional[datetime] = None
    delisting_date: Optional[datetime] = None
    is_active: bool = True
    is_favorite: bool = False
    market_cap: Optional[Decimal] = None
    circulating_shares: Optional[int] = None
    total_shares: Optional[int] = None
    pe_ratio: Optional[float] = None
    pb_ratio: Optional[float] = None
    dividend_yield: Optional[float] = None
    last_update: datetime = field(default_factory=datetime.now)
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class IndustryInfo:
    """行业信息"""
    industry_code: str
    industry_name: str
    level: IndustryLevel
    parent_code: Optional[str] = None
    parent_name: Optional[str] = None
    stock_count: int = 0
    market_cap: Decimal = Decimal('0')
    avg_pe: Optional[float] = None
    avg_pb: Optional[float] = None
    performance_1d: Optional[float] = None
    performance_1w: Optional[float] = None
    performance_1m: Optional[float] = None
    performance_3m: Optional[float] = None
    performance_1y: Optional[float] = None
    last_update: datetime = field(default_factory=datetime.now)


@dataclass
class MarketQuote:
    """实时行情"""
    symbol: str
    name: str
    current_price: Decimal
    open_price: Decimal
    high_price: Decimal
    low_price: Decimal
    prev_close: Decimal
    volume: int
    amount: Decimal
    change: Decimal
    change_percent: float
    timestamp: datetime = field(default_factory=datetime.now)
    bid_price: Optional[Decimal] = None
    ask_price: Optional[Decimal] = None
    bid_volume: Optional[int] = None
    ask_volume: Optional[int] = None
    turnover_rate: Optional[float] = None


@dataclass
class MarketSnapshot:
    """市场快照"""
    market: MarketType
    timestamp: datetime
    total_stocks: int
    trading_stocks: int
    rising_stocks: int
    falling_stocks: int
    unchanged_stocks: int
    limit_up_stocks: int
    limit_down_stocks: int
    total_volume: int
    total_amount: Decimal
    avg_price_change: float
    market_sentiment: str  # 多头/空头/震荡


@dataclass
class WatchlistInfo:
    """自选股列表信息"""
    watchlist_id: str
    name: str
    symbols: Set[str] = field(default_factory=set)
    created_time: datetime = field(default_factory=datetime.now)
    updated_time: datetime = field(default_factory=datetime.now)
    description: str = ""
    tags: List[str] = field(default_factory=list)


@dataclass
class MarketMetrics:
    """市场服务指标"""
    total_stocks: int = 0
    active_stocks: int = 0
    total_industries: int = 0
    total_watchlists: int = 0
    quote_updates: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    data_refresh_count: int = 0
    avg_response_time: float = 0.0
    last_update: datetime = field(default_factory=datetime.now)



_MARKET_ALIASES = {
    'SH': MarketType.SHANGHAI, 'SHANGHAI': MarketType.SHANGHAI,
    '上海': MarketType.SHANGHAI, 'SSE': MarketType.SHANGHAI,
    'SZ': MarketType.SHENZHEN, 'SHENZHEN': MarketType.SHENZHEN,
    '深圳': MarketType.SHENZHEN, 'SZSE': MarketType.SHENZHEN,
    'BJ': MarketType.BEIJING, 'BEIJING': MarketType.BEIJING,
    '北京': MarketType.BEIJING, 'BSE': MarketType.BEIJING,
}
_MARKET_SUFFIX = {MarketType.SHANGHAI: 'SH', MarketType.SHENZHEN: 'SZ',
                  MarketType.BEIJING: 'BJ'}


def _parse_stock_pool_rows(stock_list, industries=None):
    """股票池行解析(iter221B):身份/市场/活跃别名全互核,冲突整行拒绝。

    返回 (stocks, industry_map, rejected_count, reject_reasons)。
    代码后缀 SH 与 market=SZ 冲突拒绝;is_active/active/status 三别名
    不一致拒绝;重复身份冲突整组剔除(不静默后覆盖),完全相同重复
    保留首行并计数披露。
    """
    from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
    from core.symbol_identity import identity_conflict as _icf, parse_symbol as _ps
    industries = industries or {}
    stocks, industry_map, reasons = {}, {}, {}
    _poisoned = set()

    def _reject(reason):
        reasons[reason] = reasons.get(reason, 0) + 1

    for row in stock_list or []:
        if not isinstance(row, dict):
            _reject('not_dict'); continue
        _ids = [row[k] for k in ('code', 'symbol', 'stock_code', 'ts_code')
                if row.get(k) not in (None, '')]
        if not _ids:
            _reject('missing_code'); continue
        if any(isinstance(v, bool) or isinstance(v, float) for v in _ids):
            _reject('bad_code_type'); continue
        _ids = [f'{v:06d}' if isinstance(v, int) else str(v).strip()
                for v in _ids]
        if any(not v for v in _ids) or _icf(_ids):
            _reject('identity_conflict'); continue
        _mkts = []
        for _k in ('market', 'market_type', 'exchange'):
            if row.get(_k) not in (None, ''):
                _m = _MARKET_ALIASES.get(str(row[_k]).strip().upper()) \
                    or _MARKET_ALIASES.get(str(row[_k]).strip())
                if _m is None:
                    _mkts = None; break
                _mkts.append(_m)
        if not _mkts:
            _reject('unknown_market'); continue
        if len(set(_mkts)) > 1:
            _reject('market_alias_conflict'); continue
        market = _mkts[0]
        _suffix = _MARKET_SUFFIX[market]
        _code = _ids[0].upper()
        _explicit_mkt, _bare = _ps(_code)
        if _explicit_mkt == 'CONFLICT' or (
                _explicit_mkt in ('SH', 'SZ', 'BJ')
                and _explicit_mkt != _suffix):
            _reject('code_market_conflict'); continue
        _canon = f'{_bare}.{_suffix}' if _bare else _code
        if '.' not in _canon:
            _canon = f'{_canon}.{_suffix}'
        # 活跃三别名互核
        _act_vals = []
        _bad_act = False
        for _k in ('is_active', 'active'):
            if row.get(_k) is not None:
                if not _ivb(row[_k]):
                    _bad_act = True; break
                _act_vals.append(_sb(row[_k]))
        if _bad_act:
            _reject('bad_active_value'); continue
        if row.get('status') is not None and str(row['status']).strip() != '':
            _st = str(row['status']).strip().lower()
            if _st in ('active', 'trading', 'listed', '1', 'true'):
                _act_vals.append(True)
            elif _st in ('inactive', 'delisted', 'suspended', 'halted',
                         'disabled', '0', 'false'):
                _act_vals.append(False)
            else:
                _reject('unknown_status'); continue
        if row.get('delisting_date'):
            _act_vals.append(False)
        if len(set(_act_vals)) > 1:
            _reject('active_alias_conflict'); continue
        is_active = _act_vals[0] if _act_vals else False
        industry_code = row.get('industry_code')
        if industry_code is not None and (
                isinstance(industry_code, bool)
                or not isinstance(industry_code, (str, int))):
            _reject('bad_industry_code'); continue
        name = row.get('name', '')
        if not isinstance(name, str):
            _reject('bad_name'); continue
        stock = StockInfo(
            symbol=_canon, is_active=is_active, name=name, market=market,
            stock_type=StockType.STOCK, industry_code=industry_code,
            industry_name=(industries[industry_code].industry_name
                           if industry_code in industries else None))
        if _canon in _poisoned:
            _reject('duplicate_conflict'); continue
        if _canon in stocks:
            _old = stocks[_canon]
            if (_old.name, _old.market, _old.is_active,
                    _old.industry_code) == (name, market, is_active,
                                            industry_code):
                _reject('duplicate_identical'); continue
            # 冲突重复:整组剔除,不留先到者冒充权威
            del stocks[_canon]
            if _old.industry_code in industry_map:
                industry_map[_old.industry_code].discard(_canon)
            _poisoned.add(_canon)
            _reject('duplicate_conflict'); _reject('duplicate_conflict')
            continue
        stocks[_canon] = stock
        if industry_code:
            industry_map.setdefault(industry_code, set()).add(_canon)
    return stocks, industry_map, sum(reasons.values()), reasons


class MarketService(BaseService):
    """
    统一市场服务 - 架构精简重构版本

    整合所有市场管理器功能：
    - IndustryManager: 行业分类管理
    - StockManager: 股票信息管理
    - MarketDataManager: 市场数据管理
    - WatchlistManager: 自选股管理
    - QuoteManager: 实时行情管理
    - SectorManager: 板块管理

    提供统一的市场接口，支持：
    1. 股票信息查询和管理
    2. 行业分类和板块分析
    3. 实时行情数据获取
    4. 自选股列表管理
    5. 市场数据缓存和更新
    6. 多数据源整合
    7. 市场统计和分析
    8. 股票筛选和搜索
    """

    def __init__(self, service_container: Optional[ServiceContainer] = None):
        """初始化市场服务"""
        super().__init__()
        self.service_name = "MarketService"

        # 依赖注入
        self._service_container = service_container or get_service_container()

        # 股票信息管理
        self._stocks: Dict[str, StockInfo] = {}
        self._stock_cache: Dict[str, Any] = {}
        self._stock_lock = threading.RLock()

        # 行业信息管理
        self._industries: Dict[str, IndustryInfo] = {}
        self._industry_hierarchy: Dict[str, List[str]] = {}  # 行业层级关系
        self._industry_stocks: Dict[str, Set[str]] = defaultdict(set)  # 行业股票映射
        self._industry_lock = threading.RLock()

        # 实时行情管理
        self._quotes: Dict[str, MarketQuote] = {}
        self._quote_subscriptions: Set[str] = set()
        self._quote_lock = threading.RLock()

        # 自选股管理
        self._watchlists: Dict[str, WatchlistInfo] = {}
        self._default_watchlist_id = "default"
        self._watchlist_lock = threading.RLock()

        # 市场快照
        self._market_snapshots: Dict[MarketType, MarketSnapshot] = {}
        self._snapshot_lock = threading.RLock()

        # 市场配置
        self._market_config = {
            "default_market": MarketType.SHANGHAI,
            "data_sources": [DataSource.SINA, DataSource.TENCENT],
            "cache_expiry_minutes": 5,
            "quote_update_interval": 3,  # 行情更新间隔(秒)
            "enable_real_time": True,
            "max_cache_size": 10000,
            "enable_industry_analysis": True,
            "trading_hours": {
                "morning_start": "09:30",
                "morning_end": "11:30",
                "afternoon_start": "13:00",
                "afternoon_end": "15:00"
            }
        }

        self.last_stock_pool_rejected = 0
        self.last_stock_pool_reject_reasons = {}
        self.last_stock_pool_degraded = False

        # 服务指标
        self._market_metrics = MarketMetrics()

        # 线程和锁
        self._service_lock = threading.RLock()

        logger.info("MarketService initialized for architecture simplification")

    def _do_initialize(self) -> None:
        """执行具体的初始化逻辑"""
        try:
            logger.info("Initializing MarketService core components...")

            # 1. 初始化基础行业分类
            self._initialize_basic_industries()

            # 2. 初始化默认自选股列表
            self._initialize_default_watchlist()

            # 3. 加载股票基础数据
            self._load_basic_stocks()

            # 4. 启动实时行情更新
            self._start_quote_updates()

            logger.info("MarketService initialized successfully")

        except Exception as e:
            logger.error(f"❌ Failed to initialize MarketService: {e}")
            raise

    def _initialize_basic_industries(self) -> None:
        """初始化基础行业分类"""
        try:
            # 一级行业分类
            level1_industries = [
                ("010000", "农林牧渔", IndustryLevel.LEVEL1),
                ("020000", "采掘", IndustryLevel.LEVEL1),
                ("030000", "化工", IndustryLevel.LEVEL1),
                ("040000", "钢铁", IndustryLevel.LEVEL1),
                ("050000", "有色金属", IndustryLevel.LEVEL1),
                ("060000", "电子", IndustryLevel.LEVEL1),
                ("070000", "家用电器", IndustryLevel.LEVEL1),
                ("080000", "食品饮料", IndustryLevel.LEVEL1),
                ("090000", "纺织服装", IndustryLevel.LEVEL1),
                ("100000", "轻工制造", IndustryLevel.LEVEL1),
                ("110000", "医药生物", IndustryLevel.LEVEL1),
                ("120000", "公用事业", IndustryLevel.LEVEL1),
                ("130000", "交通运输", IndustryLevel.LEVEL1),
                ("140000", "房地产", IndustryLevel.LEVEL1),
                ("150000", "商业贸易", IndustryLevel.LEVEL1),
                ("160000", "休闲服务", IndustryLevel.LEVEL1),
                ("170000", "综合", IndustryLevel.LEVEL1),
                ("180000", "建筑材料", IndustryLevel.LEVEL1),
                ("190000", "建筑装饰", IndustryLevel.LEVEL1),
                ("200000", "电气设备", IndustryLevel.LEVEL1),
                ("210000", "国防军工", IndustryLevel.LEVEL1),
                ("220000", "计算机", IndustryLevel.LEVEL1),
                ("230000", "传媒", IndustryLevel.LEVEL1),
                ("240000", "通信", IndustryLevel.LEVEL1),
                ("250000", "银行", IndustryLevel.LEVEL1),
                ("260000", "非银金融", IndustryLevel.LEVEL1),
                ("270000", "汽车", IndustryLevel.LEVEL1),
                ("280000", "机械设备", IndustryLevel.LEVEL1),
            ]

            with self._industry_lock:
                for code, name, level in level1_industries:
                    industry = IndustryInfo(
                        industry_code=code,
                        industry_name=name,
                        level=level
                    )
                    self._industries[code] = industry
                    self._market_metrics.total_industries += 1

            logger.info("✓ Basic industries initialized")

        except Exception as e:
            logger.error(f"Failed to initialize basic industries: {e}")

    def _initialize_default_watchlist(self) -> None:
        """初始化默认自选股列表"""
        try:
            default_watchlist = WatchlistInfo(
                watchlist_id=self._default_watchlist_id,
                name="默认自选股",
                description="系统默认自选股列表"
            )

            with self._watchlist_lock:
                self._watchlists[self._default_watchlist_id] = default_watchlist
                self._market_metrics.total_watchlists += 1

            logger.info("✓ Default watchlist initialized")

        except Exception as e:
            logger.error(f"Failed to initialize default watchlist: {e}")

    def _load_basic_stocks(self) -> None:
        """加载基础股票数据 - 从真实数据源获取"""
        try:
            logger.info("尝试从真实数据源加载股票数据...")
            
            try:
                from core.real_data_provider import get_real_data_provider
                provider = get_real_data_provider()
                stock_list = provider.get_real_stock_list()
                
                if stock_list:
                    _new_stocks, _new_industry, _rej, _reasons = \
                        _parse_stock_pool_rows(stock_list, self._industries)
                    self.last_stock_pool_rejected = _rej
                    self.last_stock_pool_reject_reasons = _reasons
                    self.last_stock_pool_degraded = bool(_rej)
                    if _rej:
                        logger.warning(f"股票池拒绝{_rej}行(身份/别名冲突等): {_reasons}")
                    with self._stock_lock:
                        if _new_stocks:
                            self._stocks = _new_stocks
                            self._industry_stocks = defaultdict(
                                set, {k: set(v) for k, v in _new_industry.items()})
                            self._market_metrics.total_stocks = len(self._stocks)
                            self._market_metrics.active_stocks = sum(1 for x in self._stocks.values() if getattr(x, 'is_active', False) is True)
                    if _new_stocks:
                        logger.info(f"真实数据路径: 加载 {len(_new_stocks)} 只股票成功, 拒绝{_rej}行")
                        return
                    logger.warning("股票池全行被拒绝,未加载")
                
                logger.warning("RealDataProvider 返回空列表")
                    
            except ImportError as e:
                logger.warning(f"RealDataProvider 不可用: {e}")
            except Exception as e:
                logger.warning(f"RealDataProvider 加载失败: {e}")
            
            logger.warning("降级路径: 无法从真实数据源加载股票数据，股票列表为空")
            
        except Exception as e:
            logger.error(f"Failed to load basic stocks: {e}")

    def _start_quote_updates(self) -> None:
        """启动行情更新"""
        try:
            # 在真实环境中会启动后台线程更新行情
            logger.info("✓ Quote updates started")

        except Exception as e:
            logger.error(f"Failed to start quote updates: {e}")

    # 股票信息接口

    def _resolve_key(self, symbol):
        """规范键解析:精确命中优先;裸码仅唯一匹配才解析,同码多市场歧义返回None。"""
        if not isinstance(symbol, str) or not symbol.strip():
            return None
        s = symbol.strip().upper()
        if s in self._stocks:
            return s
        from core.symbol_identity import symbols_match as _sm
        _hits = [k for k in self._stocks if _sm(k, s)]
        return _hits[0] if len(_hits) == 1 else None

    def get_stock_info(self, symbol: str) -> Optional[StockInfo]:
        """获取股票信息"""
        with self._stock_lock:
            _k = self._resolve_key(symbol)
            stock = self._stocks.get(_k) if _k else None
            if stock:
                self._market_metrics.cache_hits += 1
            else:
                self._market_metrics.cache_misses += 1
            import copy as _c; return _c.deepcopy(stock)

    def search_stocks(self, keyword: str = "", market: Optional[MarketType] = None,
                      industry_code: Optional[str] = None, stock_type: Optional[StockType] = None,
                      limit: int = 100) -> List[StockInfo]:
        """搜索股票"""
        try:
            if isinstance(limit,bool) or not isinstance(limit,int) or limit<=0:
                return []
            limit=min(limit,10000)
            results = []

            with self._stock_lock:
                for stock in self._stocks.values():
                    # 市场筛选
                    if market and stock.market != market:
                        continue

                    # 行业筛选
                    if industry_code and stock.industry_code != industry_code:
                        continue

                    # 股票类型筛选
                    if stock_type and stock.stock_type != stock_type:
                        continue

                    # 关键词搜索
                    if keyword:
                        if (keyword.upper() not in stock.symbol.upper() and
                                keyword not in stock.name):
                            continue

                    results.append(stock)

                    if len(results) >= limit:
                        break

            logger.info(f"Found {len(results)} stocks for search: {keyword}")
            import copy as _c; return _c.deepcopy(results)

        except Exception as e:
            logger.error(f"Failed to search stocks: {e}")
            return []

    def add_stock(self, stock: StockInfo) -> bool:
        """添加股票"""
        try:
            import copy as _c; stock=_c.deepcopy(stock)
            from core.bool_parsing import strict_bool as _sb
            stock.is_active=_sb(stock.is_active); stock.is_favorite=_sb(stock.is_favorite)
            if '.' not in str(stock.symbol) and getattr(stock,'market',None) is not None:
                _suf={'SHANGHAI':'SH','SHENZHEN':'SZ','BEIJING':'BJ'}.get(stock.market.name, getattr(stock.market,'value',''))
                if _suf: stock.symbol=f"{stock.symbol}.{_suf}"
            with self._stock_lock:
                _old=self._stocks.get(stock.symbol)
                if _old is not None and _old.industry_code:
                    self._industry_stocks[_old.industry_code].discard(stock.symbol)
                self._stocks[stock.symbol] = stock
                self._market_metrics.total_stocks = len(self._stocks)
                self._market_metrics.active_stocks = sum(1 for x in self._stocks.values() if getattr(x, 'is_active', False) is True)

                # 更新行业股票映射
                if stock.industry_code:
                    self._industry_stocks[stock.industry_code].add(stock.symbol)

            logger.info(f"Stock added: {stock.symbol} - {stock.name}")
            return True

        except Exception as e:
            logger.error(f"Failed to add stock {stock.symbol}: {e}")
            return False

    def update_stock_info(self, symbol: str, **kwargs) -> bool:
        """更新股票信息"""
        try:
            with self._stock_lock:
                symbol = self._resolve_key(symbol)
                if symbol is None:
                    return False
                stock = self._stocks[symbol]
                _allowed={'name','industry_code','industry_name','sector','listing_date','delisting_date','is_active','is_favorite','market_cap','circulating_shares','total_shares','pe_ratio','pb_ratio','dividend_yield','metadata'}
                _unknown=set(kwargs)-_allowed
                if _unknown:
                    self.last_update_error=f'unknown_fields:{sorted(_unknown)}'; return False
                import copy as _c
                _vals=_c.deepcopy(kwargs)
                from core.bool_parsing import strict_bool as _sb
                for _bk in ('is_active','is_favorite'):
                    if _bk in _vals: _vals[_bk]=_sb(_vals[_bk])
                _old_industry=stock.industry_code
                for key, value in _vals.items():
                    setattr(stock, key, value)
                if stock.industry_code != _old_industry:
                    if _old_industry: self._industry_stocks[_old_industry].discard(symbol)
                    if stock.industry_code: self._industry_stocks[stock.industry_code].add(symbol)
                self._market_metrics.total_stocks=len(self._stocks)
                self._market_metrics.active_stocks=sum(1 for x in self._stocks.values() if x.is_active is True)
                stock.last_update = datetime.now()

            logger.info(f"Stock info updated: {symbol}")
            return True

        except Exception as e:
            logger.error(f"Failed to update stock info {symbol}: {e}")
            return False

    # 行业信息接口

    def get_industry_info(self, industry_code: str) -> Optional[IndustryInfo]:
        """获取行业信息"""
        with self._industry_lock:
            return __import__('copy').deepcopy(self._industries.get(industry_code))

    def get_industry_stocks(self, industry_code: str) -> List[StockInfo]:
        """获取行业内股票"""
        try:
            stocks = []
            symbols = self._industry_stocks.get(industry_code, set())

            with self._stock_lock:
                for symbol in symbols:
                    if symbol in self._stocks:
                        stocks.append(self._stocks[symbol])

            return __import__('copy').deepcopy(stocks)

        except Exception as e:
            logger.error(f"Failed to get industry stocks {industry_code}: {e}")
            return []

    def get_all_industries(self, level: Optional[IndustryLevel] = None) -> List[IndustryInfo]:
        """获取所有行业"""
        with self._industry_lock:
            industries = list(self._industries.values())
            if level:
                industries = [ind for ind in industries if ind.level == level]
            import copy as _c; return _c.deepcopy(industries)

    def update_industry_stats(self, industry_code: str) -> bool:
        """更新行业统计数据"""
        try:
            with self._industry_lock:
                if industry_code not in self._industries:
                    return False

                industry = self._industries[industry_code]
                stocks = self.get_industry_stocks(industry_code)

                # 更新股票数量
                industry.stock_count = len(stocks)

                # 计算市值等统计数据
                total_market_cap = Decimal('0')
                pe_ratios = []
                pb_ratios = []

                for stock in stocks:
                    if stock.market_cap:
                        total_market_cap += stock.market_cap
                    if stock.pe_ratio:
                        pe_ratios.append(stock.pe_ratio)
                    if stock.pb_ratio:
                        pb_ratios.append(stock.pb_ratio)

                industry.market_cap = total_market_cap
                industry.avg_pe = sum(pe_ratios) / len(pe_ratios) if pe_ratios else None
                industry.avg_pb = sum(pb_ratios) / len(pb_ratios) if pb_ratios else None
                industry.last_update = datetime.now()

            logger.info(f"Industry stats updated: {industry_code}")
            return True

        except Exception as e:
            logger.error(f"Failed to update industry stats {industry_code}: {e}")
            return False

    # 实时行情接口

    def get_quote(self, symbol: str) -> Optional[MarketQuote]:
        """获取实时行情: 超60秒陈旧报价不冒充实时, 返回副本防活引用毒化"""
        import copy as _copy
        with self._quote_lock:
            q = self._quotes.get(symbol)
            if q is None:
                return None
            _age = (datetime.now() - q.timestamp).total_seconds() if q.timestamp else None
            if _age is None or _age < 0 or _age > 60:
                self.last_quote_stale = {symbol: _age}
                return None
            return _copy.deepcopy(q)

    def update_quote(self, quote: MarketQuote) -> bool:
        """更新实时行情"""
        try:
            # 非有限价/旧盖新拒绝;bool/空身份/无时间戳/NaN涨跌幅拒绝
            if not isinstance(getattr(quote,'symbol',None), str) or not quote.symbol.strip():
                return False
            if isinstance(quote.current_price, bool) or quote.timestamp is None:
                return False
            try:
                _p = float(quote.current_price)
                _cp = float(quote.change_percent) if quote.change_percent is not None else None
            except (TypeError, ValueError):
                return False
            import math as _m
            if isinstance(quote.change_percent, bool) or not _m.isfinite(_p) or _p <= 0 \
                    or (_cp is not None and not _m.isfinite(_cp)):
                return False
            from datetime import timedelta as _td
            if quote.timestamp and quote.timestamp > datetime.now(quote.timestamp.tzinfo) + _td(seconds=60):
                return False  # 未来行情拒绝
            with self._quote_lock:
                _old = self._quotes.get(quote.symbol)
                if _old is not None and _old.timestamp and quote.timestamp < _old.timestamp:
                    return False
                import copy as _copy
                self._quotes[quote.symbol] = _copy.deepcopy(quote)  # 活引用毒化隔离
                self._market_metrics.quote_updates += 1
            if hasattr(self, '_event_bus'):
                try:
                    self._event_bus.publish("market.quote_updated",
                                            symbol=quote.symbol,
                                            price=float(quote.current_price),
                                            change_percent=quote.change_percent)
                except Exception as _pe:
                    # 已入库,发布失败单独标记不报整体失败诱发重复计数
                    self.last_quote_publish_error = str(_pe)
            return True

        except Exception as e:
            logger.error(f"Failed to update quote {quote.symbol}: {e}")
            return False

    def subscribe_quote(self, symbol: str) -> bool:
        """订阅行情: 无真实上游订阅通道时明示 local_only, 不假报已订阅实时源"""
        try:
            with self._quote_lock:
                if len(self._quote_subscriptions) >= 5000 and symbol not in self._quote_subscriptions:
                    return False
                self._quote_subscriptions.add(symbol)
            self.last_subscribe_local_only = True
            logger.warning(f"Quote subscribed local-only (no upstream feed): {symbol}")
            return False  # 迭代127: 无上游通道不与真订阅同形报成功

        except Exception as e:
            logger.error(f"Failed to subscribe quote {symbol}: {e}")
            return False

    def unsubscribe_quote(self, symbol: str) -> bool:
        """取消订阅行情"""
        try:
            with self._quote_lock:
                if symbol not in self._quote_subscriptions:
                    return False
                self._quote_subscriptions.discard(symbol)
            logger.info(f"Quote unsubscribed: {symbol}")
            return True

        except Exception as e:
            logger.error(f"Failed to unsubscribe quote {symbol}: {e}")
            return False

    def get_subscribed_quotes(self) -> List[MarketQuote]:
        """获取已订阅的行情"""
        quotes = []
        with self._quote_lock:
            for symbol in self._quote_subscriptions:
                q = self._quotes.get(symbol)
                if q is None:
                    continue
                _age = (datetime.now() - q.timestamp).total_seconds() if q.timestamp else None
                if _age is None or _age < 0 or _age > 60:
                    continue  # 与get_quote同一陈旧门
                quotes.append(__import__('copy').deepcopy(q))
        return quotes

    # 自选股接口

    def create_watchlist(self, name: str, description: str = "") -> str:
        """创建自选股列表"""
        try:
            watchlist_id = str(uuid.uuid4())
            watchlist = WatchlistInfo(
                watchlist_id=watchlist_id,
                name=name,
                description=description
            )

            with self._watchlist_lock:
                self._watchlists[watchlist_id] = watchlist
                self._market_metrics.total_watchlists += 1

            logger.info(f"Watchlist created: {watchlist_id} - {name}")
            return watchlist_id

        except Exception as e:
            logger.error(f"Failed to create watchlist: {e}")
            return ""

    def add_to_watchlist(self, watchlist_id: str, symbol: str) -> bool:
        """添加股票到自选股"""
        try:
            with self._watchlist_lock:
                if watchlist_id not in self._watchlists:
                    return False

                watchlist = self._watchlists[watchlist_id]
                watchlist.symbols.add(symbol)
                watchlist.updated_time = datetime.now()

                # 更新股票的自选股标记
                with self._stock_lock:
                    if symbol in self._stocks:
                        self._stocks[symbol].is_favorite = True

            logger.info(f"Stock {symbol} added to watchlist {watchlist_id}")
            return True

        except Exception as e:
            logger.error(f"Failed to add {symbol} to watchlist {watchlist_id}: {e}")
            return False

    def remove_from_watchlist(self, watchlist_id: str, symbol: str) -> bool:
        """从自选股移除股票"""
        try:
            with self._watchlist_lock:
                if watchlist_id not in self._watchlists:
                    return False

                watchlist = self._watchlists[watchlist_id]
                watchlist.symbols.discard(symbol)
                watchlist.updated_time = datetime.now()

                # 检查是否在其他自选股列表中
                is_in_other_watchlist = any(
                    symbol in wl.symbols
                    for wl_id, wl in self._watchlists.items()
                    if wl_id != watchlist_id
                )

                # 更新股票的自选股标记
                if not is_in_other_watchlist:
                    with self._stock_lock:
                        if symbol in self._stocks:
                            self._stocks[symbol].is_favorite = False

            logger.info(f"Stock {symbol} removed from watchlist {watchlist_id}")
            return True

        except Exception as e:
            logger.error(f"Failed to remove {symbol} from watchlist {watchlist_id}: {e}")
            return False

    def get_watchlist(self, watchlist_id: str = None) -> Optional[WatchlistInfo]:
        """获取自选股列表"""
        watchlist_id = watchlist_id or self._default_watchlist_id
        with self._watchlist_lock:
            return __import__('copy').deepcopy(self._watchlists.get(watchlist_id))

    def get_all_watchlists(self) -> List[WatchlistInfo]:
        """获取所有自选股列表"""
        with self._watchlist_lock:
            return __import__('copy').deepcopy(list(self._watchlists.values()))

    def get_watchlist_stocks(self, watchlist_id: str = None) -> List[StockInfo]:
        """获取自选股列表中的股票"""
        watchlist_id = watchlist_id or self._default_watchlist_id
        stocks = []

        with self._watchlist_lock:
            if watchlist_id in self._watchlists:
                symbols = self._watchlists[watchlist_id].symbols

                with self._stock_lock:
                    for symbol in symbols:
                        if symbol in self._stocks:
                            stocks.append(self._stocks[symbol])

        return __import__('copy').deepcopy(stocks)

    # 市场统计接口

    def get_market_snapshot(self, market: MarketType) -> Optional[MarketSnapshot]:
        """获取市场快照"""
        with self._snapshot_lock:
            return __import__('copy').deepcopy(self._market_snapshots.get(market))

    def update_market_snapshot(self, snapshot: MarketSnapshot) -> bool:
        """更新市场快照"""
        try:
            with self._snapshot_lock:
                self._market_snapshots[snapshot.market] = snapshot

            logger.info(f"Market snapshot updated: {snapshot.market.value}")
            return True

        except Exception as e:
            logger.error(f"Failed to update market snapshot: {e}")
            return False

    # 公共接口方法

    def get_market_metrics(self) -> MarketMetrics:
        """获取市场服务指标"""
        with self._service_lock:
            return __import__('copy').deepcopy(self._market_metrics)  # 读时不盖戳+副本防毒化

    def refresh_data(self, force: bool = False) -> bool:
        """刷新数据 - 从真实数据源重新加载"""
        try:
            logger.info("Refreshing market data...")
            
            try:
                from core.real_data_provider import get_real_data_provider
                provider = get_real_data_provider()
                stock_list = provider.get_real_stock_list()
                
                if stock_list:
                    # 半池不得覆盖全池:已有大池时新列表骤减拒绝替换
                    if len(self._stocks) > 100 and len(stock_list) < len(self._stocks) * 0.5:
                        logger.warning("刷新列表疑似截断,保留旧池不覆盖")
                        return False
                    _new_stocks, _new_industry, _rej, _reasons = \
                        _parse_stock_pool_rows(stock_list, self._industries)
                    self.last_stock_pool_rejected = _rej
                    self.last_stock_pool_reject_reasons = _reasons
                    self.last_stock_pool_degraded = bool(_rej)
                    if _rej:
                        logger.warning(f"股票池刷新拒绝{_rej}行: {_reasons}")
                    if not _new_stocks:
                        return False
                    with self._stock_lock:
                        self._stocks = _new_stocks
                        self._industry_stocks = _new_industry  # 整表重建,旧行业成员不残留
                    self._market_metrics.last_update = datetime.now()
                    self._market_metrics.data_refresh_count += 1
                    self._market_metrics.total_stocks = len(self._stocks)
                    self._market_metrics.active_stocks = sum(1 for x in self._stocks.values() if getattr(x, 'is_active', False) is True)
                    logger.info(f"真实数据路径: 市场数据刷新完成, 共 {len(self._stocks)} 只股票, 拒绝{_rej}行")
                    return True
                
                logger.warning("降级路径: RealDataProvider 返回空, 数据刷新未执行")
                
            except ImportError as e:
                logger.warning(f"降级路径: RealDataProvider 不可用: {e}")
            except Exception as e:
                logger.warning(f"降级路径: RealDataProvider 刷新失败: {e}")
            
            self._market_metrics.data_refresh_count += 1
            return False

        except Exception as e:
            logger.error(f"Failed to refresh market data: {e}")
            return False

    def _do_health_check(self) -> Dict[str, Any]:
        """执行健康检查"""
        try:
            return {
                "status": "unverified" if self._stocks else "degraded", "verified": False,
                "total_stocks": len(self._stocks),
                "active_stocks": self._market_metrics.active_stocks,
                "total_industries": len(self._industries),
                "total_watchlists": len(self._watchlists),
                "quote_subscriptions": len(self._quote_subscriptions),
                "cached_quotes": len(self._quotes),
            }

        except Exception as e:
            return {"status": "error", "error": str(e)}

    def _do_dispose(self) -> None:
        """清理资源"""
        try:
            logger.info("Disposing MarketService resources...")

            with self._stock_lock:
                self._stocks.clear()
                self._stock_cache.clear()

            with self._industry_lock:
                self._industries.clear()
                self._industry_hierarchy.clear()
                self._industry_stocks.clear()

            with self._quote_lock:
                self._quotes.clear()
                self._quote_subscriptions.clear()

            with self._watchlist_lock:
                self._watchlists.clear()

            with self._snapshot_lock:
                self._market_snapshots.clear()

            logger.info("MarketService disposed successfully")

        except Exception as e:
            logger.error(f"Error disposing MarketService: {e}")
            raise  # 释放失败上抛,基类不置终态可重试
