from loguru import logger
"""
数据仓库模块

提供统一的数据访问接口，支持多种数据源。
"""

import pandas as pd
from abc import ABC, abstractmethod
from typing import Dict, Any, List, Optional, Union, Tuple
import asyncio
import copy as _copy
import time as _time
from datetime import datetime
from dataclasses import dataclass

# 导入必要的数据模型
from .models import StockInfo, KlineData, MarketData, QueryParams
from core.cache_freshness import is_fresh_ts


# 废弃的DataManager类已删除，功能已集成到UnifiedDataManager
# 请使用: from core.services.unified_data_manager import UnifiedDataManager



def _valid_market_dict(d):
    """指数行情核心字段缺失/非有限/非正不得编0价盖now。"""
    import math as _m
    if not isinstance(d, dict) or not d.get('date'):
        return False
    for _k in ('open','high','low','close'):
        _v = d.get(_k)
        if not isinstance(_v,(int,float)) or isinstance(_v,bool) or not _m.isfinite(_v) or _v <= 0:
            return False
    for _k in ('volume','amount'):
        _v = d.get(_k)
        if _v is not None and (not isinstance(_v,(int,float)) or isinstance(_v,bool) or not _m.isfinite(_v) or _v < 0):
            return False
    return True


class BaseRepository(ABC):
    """数据仓库基类"""

    def __init__(self):
        self.logger = logger.bind(module=self.__class__.__name__)

    @abstractmethod
    def connect(self) -> bool:
        """连接数据源"""
        pass

    @abstractmethod
    def disconnect(self) -> None:
        """断开数据源连接"""
        pass

    @abstractmethod
    def is_connected(self) -> bool:
        """检查连接状态"""
        pass


class StockRepository(BaseRepository):
    """股票信息仓库"""

    _MAX_CACHE_SIZE = 5000

    def __init__(self, data_manager=None, uni_plugin_manager=None):
        super().__init__()
        self.uni_plugin_manager = uni_plugin_manager
        self.data_manager = data_manager
        self._stock_cache = {}

    def connect(self) -> bool:
        """连接数据源"""
        try:
            if self.data_manager is None:
                from core.services.unified_data_manager import get_unified_data_manager
                self.data_manager = get_unified_data_manager()
            if not any(callable(getattr(self.data_manager, m, None))
                       for m in ('get_stock_info','get_stock_list','get_kline_data','get_historical_data')):
                self.logger.error("stock data_manager无必需方法,不报已连接")
                return False
            return True
        except Exception as e:
            self.logger.error(f"Failed to connect stock repository: {e}")
            self._create_fallback_data_manager()
            return False  # fallback returns empty data; not a real connection

    def disconnect(self) -> None:
        """断开连接"""
        self._stock_cache.clear()

    def is_connected(self) -> bool:
        """检查连接状态（fallback 空管理器不算已连接）"""
        return self.data_manager is not None and not isinstance(
            self.data_manager, (FallbackDataManager, MinimalDataManager))

    def _create_fallback_data_manager(self) -> None:
        """创建备用数据管理器"""
        try:
            self.data_manager = FallbackDataManager()
            self.logger.info("Created fallback data manager")
        except Exception as e:
            self.logger.error(f"Failed to create fallback data manager: {e}")
            # 最后的备用方案
            self.data_manager = MinimalDataManager()

    def get_stock_info(self, stock_code: str) -> Optional[StockInfo]:
        """获取股票基本信息"""
        try:
            # 先检查缓存
            _hit = self._stock_cache.get(stock_code)
            if _hit is not None:
                _info, _ts = _hit if isinstance(_hit, tuple) else (_hit, 0)
                if is_fresh_ts(_ts, 900):  # 估值/市值15分钟TTL,不陈旧冒充新鲜
                    return _copy.deepcopy(_info)
                del self._stock_cache[stock_code]

            if not self.is_connected():
                self.connect()

            # 从数据管理器获取股票信息
            if hasattr(self.data_manager, 'get_stock_info'):
                stock_info_dict = self.data_manager.get_stock_info(stock_code)
            else:
                # 从股票列表中查找
                stock_list = self.data_manager.get_stock_list()
                stock_info_dict = None
                for stock in stock_list:
                    if stock.get('code') == stock_code:
                        stock_info_dict = stock
                        break

            if not stock_info_dict:
                return None

            # 转换为StockInfo对象
            stock_info = StockInfo(
                code=stock_info_dict.get('code', stock_code),
                name=stock_info_dict.get('name', ''),
                market=stock_info_dict.get('market', ''),
                industry=stock_info_dict.get('industry'),
                sector=stock_info_dict.get('sector'),
                list_date=stock_info_dict.get('list_date'),
                market_cap=stock_info_dict.get('market_cap'),
                pe_ratio=stock_info_dict.get('pe_ratio'),
                pb_ratio=stock_info_dict.get('pb_ratio')
            )

            # 缓存结果
            while len(self._stock_cache) >= getattr(self,'_MAX_CACHE_SIZE',5000): self._stock_cache.pop(next(iter(self._stock_cache)),None)
            self._stock_cache[stock_code] = (stock_info, _time.time())
            return _copy.deepcopy(stock_info)

        except Exception as e:
            self.logger.error(
                f"Failed to get stock info for {stock_code}: {e}")
            return None

    def get_stock_list(self, market: Optional[str] = None) -> List[StockInfo]:
        """获取股票列表"""
        try:
            if not self.is_connected():
                self.connect()

            # 安全获取底层方法；若不存在则切换到备用数据管理器
            get_list_fn = getattr(self.data_manager, 'get_stock_list', None)
            if get_list_fn is None:
                self.logger.warning("DataManager缺少get_stock_list方法，切换到备用数据管理器")
                self._create_fallback_data_manager()
                get_list_fn = getattr(self.data_manager, 'get_stock_list', None)
                if get_list_fn is None:
                    self.last_stock_list_error = 'get_stock_list方法缺失'
                    self.logger.error("备用数据管理器仍缺少get_stock_list方法，返回空列表")
                    return []

            try:
                raw_list = get_list_fn(market)
            except TypeError:
                raw_all = get_list_fn()
                if market:
                    raw_list = self._apply_market_filter(raw_all, market)
                else:
                    raw_list = raw_all

            stock_list: List[StockInfo] = []

            # 统一不同返回类型到StockInfo
            try:
                import pandas as pd
                if isinstance(raw_list, pd.DataFrame):
                    if raw_list.empty:
                        iter_items = []
                    else:
                        iter_items = raw_list.to_dict(orient='records')
                else:
                    iter_items = raw_list if raw_list is not None else []
            except Exception:
                iter_items = raw_list if raw_list is not None else []

            # 安全处理迭代项
            if iter_items is None:
                iter_items = []

            for item in iter_items:
                try:
                    if isinstance(item, StockInfo):
                        stock_info = item
                    elif hasattr(item, 'get'):
                        stock_info = StockInfo(
                            code=item.get('code', '') or item.get('symbol', ''),
                            name=item.get('name', ''),
                            market=item.get('market', ''),
                            industry=item.get('industry'),
                            sector=item.get('sector')
                        )
                    elif hasattr(item, 'code'):
                        stock_info = StockInfo(
                            code=getattr(item, 'code', ''),
                            name=getattr(item, 'name', ''),
                            market=getattr(item, 'market', ''),
                            industry=getattr(item, 'industry', None),
                            sector=getattr(item, 'sector', None)
                        )
                    elif isinstance(item, str):
                        stock_info = StockInfo(
                            code=item,
                            name='',
                            market='',
                            industry=None,
                            sector=None
                        )
                    else:
                        self.logger.warning(f"跳过不支持的股票数据类型: {type(item)}")
                        continue

                    stock_list.append(stock_info)
                except Exception as inner_e:
                    self.logger.warning(f"跳过异常股票项: {inner_e}")
                    continue

            _attrs = getattr(raw_list, 'attrs', {}) or {}
            self.last_stock_list_error = _attrs.get('error')
            self.last_stock_list_partial = bool(_attrs.get('partial') or _attrs.get('markets_missing'))
            return stock_list

        except Exception as e:
            self.last_stock_list_error = str(e)
            self.logger.error(f"Failed to get stock list: {e}")
            return []

    def search_stocks(self, keyword: str) -> List[StockInfo]:
        """搜索股票"""
        try:
            if not self.is_connected():
                self.connect()

            if hasattr(self.data_manager, 'search_stocks'):
                search_results = self.data_manager.search_stocks(keyword)
            else:
                search_results = self._search_stocks_fallback(keyword)

            stock_list = []

            for stock_dict in search_results:
                if isinstance(stock_dict, StockInfo):
                    stock_list.append(stock_dict)
                elif isinstance(stock_dict, str):
                    stock_info = StockInfo(
                        code=stock_dict,
                        name='',
                        market='',
                        industry=None,
                        sector=None
                    )
                elif hasattr(stock_dict, 'get'):
                    stock_info = StockInfo(
                        code=stock_dict.get('code', ''),
                        name=stock_dict.get('name', ''),
                        market=stock_dict.get('market', ''),
                        industry=stock_dict.get('industry'),
                        sector=stock_dict.get('sector')
                    )
                elif hasattr(stock_dict, 'code'):
                    stock_info = StockInfo(
                        code=getattr(stock_dict, 'code', ''),
                        name=getattr(stock_dict, 'name', ''),
                        market=getattr(stock_dict, 'market', ''),
                        industry=getattr(stock_dict, 'industry', None),
                        sector=getattr(stock_dict, 'sector', None)
                    )
                else:
                    self.logger.warning(f"Skipping unsupported stock data type: {type(stock_dict)}")
                    continue

                stock_list.append(stock_info)

            self.last_search_error = None
            return stock_list

        except Exception as e:
            self.logger.error(f"Failed to search stocks with keyword '{keyword}': {e}")
            self.last_search_error = str(e)
            return []

    def _search_stocks_fallback(self, keyword: str) -> List[Any]:
        keyword_lower = keyword.lower()

        get_list_fn = getattr(self.data_manager, 'get_stock_list', None)
        if get_list_fn is not None:
            try:
                raw = get_list_fn(keyword=keyword_lower)
                if raw is not None and (not hasattr(raw, 'empty') or not raw.empty):
                    # 上游可能忽略keyword返全量:后过滤,不拿全池冒充搜索结果
                    recs = self._normalize_to_records(raw)
                    def _hit(r):
                        if hasattr(r, 'get'):
                            c = r.get('code', '') or r.get('symbol', ''); n = r.get('name', '')
                        else:
                            c = getattr(r, 'code', ''); n = getattr(r, 'name', '')
                        return keyword_lower in str(c).lower() or keyword_lower in str(n).lower()
                    return [r for r in recs if _hit(r)]
            except TypeError:
                pass

        all_stocks = self.data_manager.get_stock_list()

        try:
            import pandas as pd
            if isinstance(all_stocks, pd.DataFrame):
                if all_stocks.empty:
                    return []
                code_col = 'code' if 'code' in all_stocks.columns else ('symbol' if 'symbol' in all_stocks.columns else None)
                name_col = 'name' if 'name' in all_stocks.columns else None

                if code_col and name_col:
                    mask = (
                        all_stocks[code_col].astype(str).str.lower().str.contains(keyword_lower, na=False) |
                        all_stocks[name_col].astype(str).str.lower().str.contains(keyword_lower, na=False)
                    )
                elif code_col:
                    mask = all_stocks[code_col].astype(str).str.lower().str.contains(keyword_lower, na=False)
                elif name_col:
                    mask = all_stocks[name_col].astype(str).str.lower().str.contains(keyword_lower, na=False)
                else:
                    mask = pd.Series(False, index=all_stocks.index)

                return all_stocks[mask].to_dict(orient='records')
        except Exception:
            pass

        search_results = []
        for stock in all_stocks:
            code = ''
            name = ''
            if hasattr(stock, 'get'):
                code = stock.get('code', '') or stock.get('symbol', '')
                name = stock.get('name', '')
            elif hasattr(stock, 'code'):
                code = getattr(stock, 'code', '')
                name = getattr(stock, 'name', '')
            elif isinstance(stock, str):
                code = stock

            if keyword_lower in str(code).lower() or keyword_lower in str(name).lower():
                search_results.append(stock)

        return search_results

    def _normalize_to_records(self, raw: Any) -> List[Any]:
        try:
            import pandas as pd
            if isinstance(raw, pd.DataFrame):
                return [] if raw.empty else raw.to_dict(orient='records')
            if isinstance(raw, list):
                return raw
            return [raw] if raw is not None else []
        except Exception:
            return raw if isinstance(raw, list) else []

    def _apply_market_filter(self, raw_all: Any, market: str) -> Any:
        market_lower = str(market).lower()

        try:
            import pandas as pd
            if isinstance(raw_all, pd.DataFrame):
                if raw_all.empty:
                    return raw_all
                if 'market' in raw_all.columns:
                    return raw_all[raw_all['market'].astype(str).str.lower() == market_lower]
                # 无 market 列不得原样返回全池冒充已过滤: 按代码前缀推导
                _code_col = 'code' if 'code' in raw_all.columns else ('symbol' if 'symbol' in raw_all.columns else None)
                if _code_col is None:
                    self.last_stock_list_error = 'market_filter_unapplied:no_market_or_code_column'
                    return raw_all.iloc[0:0]
                from core.quant_rules import infer_market as _infer
                _mask = raw_all[_code_col].map(
                    lambda c: (_infer(str(c)) or '').lower() == market_lower)
                return raw_all[_mask]
            if isinstance(raw_all, list) and len(raw_all) > 500:
                records = []
                for item in raw_all:
                    if hasattr(item, 'get'):
                        records.append({
                            'market': item.get('market', ''),
                            '_raw': item,
                        })
                    elif hasattr(item, 'market'):
                        records.append({
                            'market': getattr(item, 'market', ''),
                            '_raw': item,
                        })
                    else:
                        records.append({'market': '', '_raw': item})
                if not records:
                    return raw_all
                df = pd.DataFrame(records)
                filtered = df[df['market'].astype(str).str.lower() == market_lower]
                return [r['_raw'] for r in filtered.to_dict(orient='records')]
        except Exception:
            pass

        return [s for s in raw_all if (
            (hasattr(s, 'get') and str(s.get('market', '')).lower() == market_lower) or
            (hasattr(s, 'market') and str(getattr(s, 'market', '')).lower() == market_lower)
        )]

    def update_stock(self, stock_code: str, data: Dict[str, Any]) -> bool:
        """更新股票信息"""
        try:
            if not stock_code:
                self.logger.error("股票代码不能为空")
                return False

            # 只改缓存不落库不得报成功:先拿落库回执
            if not hasattr(self.data_manager, 'update_stock'):
                self.logger.warning("数据管理器不支持update_stock,缓存更新不冒充落库")
                return False
            if not self.data_manager.update_stock(stock_code, data):
                return False
            if stock_code in self._stock_cache:
                _c = self._stock_cache[stock_code]
                cached = _c[0] if isinstance(_c, tuple) else _c
                for key, value in data.items():
                    if hasattr(cached, key):
                        setattr(cached, key, value)
                while len(self._stock_cache) >= getattr(self,'_MAX_CACHE_SIZE',5000) and stock_code not in self._stock_cache: self._stock_cache.pop(next(iter(self._stock_cache)),None)
                self._stock_cache[stock_code] = (cached, _time.time())
            return True

        except Exception as e:
            self.logger.error(f"更新股票信息失败: {e}")
            return False

    def delete_stock(self, stock_code: str) -> bool:
        """删除股票信息"""
        try:
            if not stock_code:
                self.logger.error("股票代码不能为空")
                return False

            if stock_code in self._stock_cache:
                del self._stock_cache[stock_code]
                self.logger.debug(f"股票已从缓存删除: {stock_code}")

            if hasattr(self.data_manager, 'delete_stock'):
                return self.data_manager.delete_stock(stock_code)
            else:
                self.logger.warning("数据管理器不支持delete_stock方法")
                return False

        except Exception as e:
            self.logger.error(f"删除股票信息失败: {e}")
            return False

    def add_stock(self, stock_data: Dict[str, Any]) -> bool:
        """添加股票信息"""
        try:
            if not stock_data or 'code' not in stock_data:
                self.logger.error("股票数据无效，缺少code字段")
                return False

            stock_code = stock_data['code']

            if hasattr(self.data_manager, 'add_stock'):
                result = self.data_manager.add_stock(stock_data)
                if result:
                    self._stock_cache.clear()
                return result
            else:
                self.logger.warning("数据管理器不支持add_stock方法")
                return False

        except Exception as e:
            self.logger.error(f"添加股票信息失败: {e}")
            return False

    def batch_update_stocks(self, updates: List[Dict[str, Any]]) -> Tuple[int, int]:
        """批量更新股票信息"""
        success = 0
        failed = 0
        for update in updates:
            stock_code = update.get('code')
            if stock_code:
                if self.update_stock(stock_code, update):
                    success += 1
                else:
                    failed += 1
            else:
                failed += 1
        self.logger.info(f"批量更新完成: 成功={success}, 失败={failed}")
        return success, failed

    def batch_delete_stocks(self, stock_codes: List[str]) -> Tuple[int, int]:
        """批量删除股票"""
        success = 0
        failed = 0
        for stock_code in stock_codes:
            if self.delete_stock(stock_code):
                success += 1
            else:
                failed += 1
        self.logger.info(f"批量删除完成: 成功={success}, 失败={failed}")
        return success, failed

    def get_stocks_by_industry(self, industry: str) -> List[StockInfo]:
        """根据行业获取股票列表"""
        try:
            if not industry:
                return self.get_stock_list()

            get_list_fn = getattr(self.data_manager, 'get_stock_list', None)
            if get_list_fn is not None:
                try:
                    raw = get_list_fn(industry=industry)
                    if raw is not None and (not hasattr(raw, 'empty') or not raw.empty):
                        # R3: data_manager 可能忽略 industry 参数返回全量,
                        # 转换后统一后过滤, 不信任上游过滤。
                        converted = self._convert_raw_to_stock_list(raw)
                        il = industry.lower()
                        filtered = [x for x in converted
                                    if x.industry and il in x.industry.lower()]
                        if filtered:
                            return filtered
                        # industry全空无法证明上游真过滤,全池不得冒充行业结果;落到全量后过滤
                        if all(not x.industry for x in converted):
                            self.last_industry_error = 'industry_unverifiable'
                        else:
                            return filtered
                except TypeError:
                    pass

            all_stocks = self.get_stock_list()
            industry_lower = industry.lower()
            return [s for s in all_stocks if s.industry and industry_lower in s.industry.lower()]

        except Exception as e:
            self.last_industry_error = str(e)
            self.logger.error(f"按行业获取股票失败: {e}")
            return []

    def _convert_raw_to_stock_list(self, raw: Any) -> List[StockInfo]:
        try:
            import pandas as pd
            if isinstance(raw, pd.DataFrame):
                items = [] if raw.empty else raw.to_dict(orient='records')
            elif isinstance(raw, list):
                items = raw
            else:
                self.last_convert_error = f'未知股票列表类型: {type(raw).__name__}'
                return []

            stock_list = []
            for item in items:
                if isinstance(item, StockInfo):
                    stock_list.append(item)
                elif hasattr(item, 'get'):
                    stock_list.append(StockInfo(
                        code=item.get('code', '') or item.get('symbol', ''),
                        name=item.get('name', ''),
                        market=item.get('market', ''),
                        industry=item.get('industry'),
                        sector=item.get('sector')
                    ))
                elif hasattr(item, 'code'):
                    stock_list.append(StockInfo(
                        code=getattr(item, 'code', ''),
                        name=getattr(item, 'name', ''),
                        market=getattr(item, 'market', ''),
                        industry=getattr(item, 'industry', None),
                        sector=getattr(item, 'sector', None)
                    ))
            self.last_convert_error = None
            return stock_list
        except Exception as e:
            self.last_convert_error = str(e)
            return []

    def get_stocks_by_market(self, market: str) -> List[StockInfo]:
        """根据市场获取股票列表"""
        return self.get_stock_list(market)

    def clear_cache(self) -> None:
        """清除缓存"""
        self._stock_cache.clear()
        self.logger.debug("股票缓存已清除")


class KlineRepository(BaseRepository):
    """K线数据仓库（现代化TET模式）"""

    def __init__(self, asset_service=None, uni_plugin_manager=None):
        super().__init__()
        self.asset_service = asset_service
        self.uni_plugin_manager = uni_plugin_manager
        self.data_manager = None  # 备用兼容
        self._cache = {}  # 本地回退缓存
        self._unified_cache = None
        self._cache_namespace = 'kline_repository'
        self._connected_state = False
        self._init_unified_cache()

    def _init_unified_cache(self) -> None:
        """初始化统一缓存服务（强制）"""
        from core.services.cache_service import CacheService
        from core.containers import get_service_container
        
        container = get_service_container()
        if container and container.is_registered(CacheService):
            self._unified_cache = container.resolve(CacheService)
            self.logger.debug(f"KlineRepository 已连接到统一缓存服务，命名空间: {self._cache_namespace}")
        else:
            self._unified_cache = None
            logger.debug(f"{self.__class__.__name__} 统一缓存服务未注册，缓存功能降级为空操作")

    def connect(self) -> bool:
        """连接数据源（TET模式优先）"""
        try:
            if self.asset_service is None:
                # 首先尝试获取AssetService（TET模式）
                try:
                    from ..containers import get_service_container
                    from ..services import AssetService
                    container = get_service_container()
                    self.asset_service = container.resolve(AssetService)
                    self.logger.info("KlineRepository使用TET模式（AssetService）")

                    # 即使TET模式成功，也要准备传统模式的备用
                    if self.data_manager is None:
                        try:
                            from core.services.unified_data_manager import get_unified_data_manager
                            self.data_manager = get_unified_data_manager()
                            self.logger.debug("KlineRepository同时准备统一数据管理器作为备用")
                        except Exception as dm_e:
                            self.logger.warning(f" 无法创建备用统一数据管理器: {dm_e}")

                    self._connected_state = True
                    return True
                except Exception as e:
                    self.logger.warning(f" 无法获取AssetService，降级到传统模式: {e}")

            # 如果AssetService可用，优先使用(须真TET接口,通用data_manager不冒充)
            if self.asset_service is not None and callable(
                    getattr(self.asset_service, 'get_historical_data', None)):
                self._connected_state = True
                return True
            if self.asset_service is not None:
                self.logger.warning("asset_service无get_historical_data,非TET接口不算连接")
                self.asset_service = None

            # 降级到统一数据管理器
            if self.data_manager is None:
                try:
                    from core.services.unified_data_manager import get_unified_data_manager
                    self.data_manager = get_unified_data_manager()
                    self.logger.info("KlineRepository使用统一数据管理器")
                except ImportError:
                    self.logger.error("无法导入DataManager类")
                    return False
                except Exception as dm_e:
                    self.logger.error(f" 创建DataManager失败: {dm_e}")
                    # fallback 空管理器不算真连接(与 MarketRepository 一致, 批次10)
                    self._create_fallback_data_manager()
                    self._connected_state = False
                    return False

            self._connected_state = not isinstance(
                self.data_manager, (FallbackDataManager, MinimalDataManager))
            return self._connected_state
        except Exception as e:
            self.logger.error(f"Failed to connect kline repository: {e}")
            self._create_fallback_data_manager()
            self._connected_state = False
            return False

    def disconnect(self) -> int:
        """断开连接:清缓存+清连接态,返清除数,失败-1"""
        _r = self.clear_cache()
        if not (isinstance(_r, (int, float)) and _r < 0):
            self._connected_state = False
        return _r

    def is_connected(self) -> bool:
        """显式连接态:fallback/minimal降级管理器不算连接"""
        if not getattr(self, '_connected_state', False):
            return False
        if self.asset_service is not None and callable(
                getattr(self.asset_service, 'get_historical_data', None)):
            return True
        return self.data_manager is not None and not isinstance(
            self.data_manager, (FallbackDataManager, MinimalDataManager))

    def _create_fallback_data_manager(self) -> None:
        """创建备用数据管理器"""
        try:
            self.data_manager = FallbackDataManager()
            self.logger.info(
                "Created fallback data manager for kline repository")
        except Exception as e:
            self.logger.error(f"Failed to create fallback data manager: {e}")
            self.data_manager = MinimalDataManager()

    def _kline_df_quality_ok(self, df) -> bool:
        try:
            from core.data_quality_risk_manager import DataQualityRiskManager
            mgr = getattr(self, '_quality_manager', None)
            if mgr is None:
                mgr = DataQualityRiskManager(); self._quality_manager = mgr
            score = mgr.assess_quality(df, 'kline', {'backfill': True}).get('quality_score')
            return score is not None and float(score) >= 60.0
        except Exception:
            return False

    def get_kline_data(self, params: QueryParams) -> Optional[KlineData]:
        """获取K线数据（优化：支持多资产类型）"""
        try:
            # 验证参数
            if not params.validate():
                errors = params.get_validation_errors()
                error_detail = '; '.join(errors) if errors else '未知错误'
                self.logger.error(f"Invalid query params: {params} | 错误详情: {error_detail}")
                return None

            # 确定资产类型（默认为股票）
            from ..plugin_types import AssetType
            asset_type = params.asset_type if params.asset_type is not None else AssetType.STOCK_A

            # 生成缓存键（包含资产类型）
            cache_key = f"{asset_type.value}_{params.stock_code}_{params.period}_{params.start_date}_{params.end_date}_{params.count}_{getattr(params,'adjustment',None)}_{getattr(params,'data_source',None)}"

            # 检查缓存
            if getattr(self, '_unified_cache', None) is not None:
                cached_data = self._unified_cache.get(cache_key, namespace=getattr(self, '_cache_namespace', 'kline_repository'))
            else:
                cached_data = None
            if cached_data is not None:
                _cdf = getattr(cached_data, 'data', None)
                _ca = getattr(_cdf,'attrs',{}) or {} if _cdf is not None else {}
                if _cdf is not None and not getattr(_cdf, 'empty', True) \
                        and not (_ca.get('partial') or _ca.get('degraded') or _ca.get('is_degraded') or _ca.get('stale') or _ca.get('error') or (_ca.get('complete') is False or str(_ca.get('complete')).strip().lower() in ('false','0'))) \
                        and self._kline_df_quality_ok(_cdf):
                    self.logger.debug(f"缓存命中: {params.stock_code} ({asset_type.value})")
                    return cached_data
                self.logger.warning(f"缓存K线质量门未过,删坏条目回源重拉: {params.stock_code}")
                self._delete_cache_key(cache_key)

            if not self.is_connected():
                self.connect()

            # 优先使用TET模式（AssetService）
            kline_df = None
            if self.asset_service is not None:
                try:
                    self.logger.info(f"KlineRepository使用TET模式获取数据: {params.stock_code} ({asset_type.value})")

                    # 使用动态资产类型
                    kline_df = self.asset_service.get_historical_data(
                        symbol=params.stock_code,
                        asset_type=asset_type,  # 不再硬编码
                        start_date=params.start_date,
                        end_date=params.end_date,
                        count=params.count,
                        period=params.period,
                        provider=getattr(params, 'data_source', None),
                        adjustment=getattr(params, 'adjustment', None),
                    )

                    if kline_df is not None and not kline_df.empty:
                        self.logger.info(f"TET模式获取成功: {params.stock_code} ({asset_type.value}) | 数据源: AssetService | 记录数: {len(kline_df)}")
                    else:
                        self.logger.warning(f"⚠️  TET模式返回空数据: {params.stock_code} ({asset_type.value})")

                except Exception as e:
                    self.logger.warning(f"⚠️  TET模式获取失败: {params.stock_code} ({asset_type.value}) - {e}")
                    kline_df = None

            # 如果TET模式失败，降级到传统DataManager
            if (kline_df is None or (hasattr(kline_df, 'empty') and kline_df.empty)) \
                    and getattr(params, 'data_source', None):
                # 指定数据源未取到不得静默换源交付并按指定源缓存
                self.logger.error(f"指定数据源取数失败拒绝换源: {params.stock_code} source={params.data_source}")
                return None
            if kline_df is None or (hasattr(kline_df, 'empty') and kline_df.empty):
                self.logger.info(f"降级到传统模式: {params.stock_code} ({asset_type.value})")

                # 🔧 修复：懒初始化data_manager
                if self.data_manager is None:
                    try:
                        from core.services.unified_data_manager import get_unified_data_manager
                        self.data_manager = get_unified_data_manager()
                        self.logger.info(f"懒初始化UnifiedDataManager成功")
                    except Exception as init_error:
                        self.logger.error(f"✗ 无法初始化UnifiedDataManager: {init_error}")
                        return None

                # 兼容不同DataManager实现的命名：get_kdata 与 get_k_data
                dm_get_kdata = getattr(self.data_manager, 'get_kdata', None)
                if dm_get_kdata is None:
                    dm_get_kdata = getattr(self.data_manager, 'get_k_data', None)

                if dm_get_kdata is None:
                    available_methods = [method for method in dir(self.data_manager) if not method.startswith('_')]
                    self.logger.error(f"✗ DataManager缺少get_kdata/get_k_data方法，无法获取K线数据。"
                                      f"DataManager类型: {type(self.data_manager)}, "
                                      f"可用方法: {available_methods[:10] if available_methods else '无公开方法'}...")
                    return None

                # 从数据管理器获取K线数据（传递asset_type）
                try:
                    # 优先使用count，若DataManager实现支持start/end也能兼容
                    # 尝试传递asset_type参数（新版DataManager支持）
                    kline_df = dm_get_kdata(
                        params.stock_code,
                        params.period,
                        params.count or 365,
                        asset_type=asset_type,  # 传递资产类型
                        adjustment=getattr(params, 'adjustment', None),
                    )
                    if kline_df is not None:
                        self.logger.info(f"传统模式获取成功: {params.stock_code} ({asset_type.value}) | 数据源: DataManager | 记录数: {len(kline_df)}")
                except TypeError:
                    if getattr(params, 'adjustment', None) not in (None, 'none'):
                        # 指定复权而实现不支持:拒绝拿未复权价冒充并缓存
                        self.logger.error(f"取数实现不支持复权参数拒绝交付: {params.stock_code} adjustment={params.adjustment}")
                        return None
                    # 某些旧实现可能不支持asset_type参数，降级到仅传递基本参数
                    try:
                        kline_df = dm_get_kdata(
                            stock_code=params.stock_code,
                            period=params.period,
                            count=params.count or 365
                        )
                        if kline_df is not None:
                            self.logger.info(f"传统模式获取成功（不支持asset_type）: {params.stock_code} | 数据源: DataManager | 记录数: {len(kline_df)}")
                    except Exception as fallback_e:
                        self.logger.error(f"✗ 传统模式降级也失败: {params.stock_code} - {fallback_e}")
                        kline_df = None

            if kline_df is None or getattr(kline_df, 'empty', True):
                return None

            # 交付/缓存前校验标的/周期/复权与请求一致,错票错周期错复权不贴请求标签
            _sym_col = next((c for c in ('symbol', 'code', 'stock_code') if c in kline_df.columns), None)
            if _sym_col is not None:
                _syms = {str(v).strip().split('.')[0].split('_')[0] for v in kline_df[_sym_col].dropna().unique()}
                if _syms and _syms != {str(params.stock_code).strip().split('.')[0].split('_')[0]}:
                    self.logger.error(f"K线标的不一致拒绝交付: 请求{params.stock_code} 实际{_syms}")
                    return None
            _per_col = next((c for c in ('period', 'frequency', 'freq') if c in kline_df.columns), None)
            if _per_col is not None:
                from core.plugin_types import Period as _Period
                _pers = {_Period.normalize(str(v).strip()) for v in kline_df[_per_col].dropna().unique() if str(v).strip()}
                if _pers and _Period.normalize(str(params.period)) not in _pers:
                    self.logger.error(f"K线周期不一致拒绝交付: 请求{params.period} 实际{_pers}")
                    return None
            _req_adj = getattr(params, 'adjustment', None)
            if _req_adj is not None and 'adj_type' in kline_df.columns:
                _adjs = {str(v).strip().lower() or 'none' for v in kline_df['adj_type'].dropna().unique()}
                if _adjs and _adjs != {_req_adj}:
                    self.logger.error(f"K线复权口径不一致拒绝交付: 请求{_req_adj} 实际{_adjs}")
                    return None

            # 回退路径不传日期范围(迭代72): 交付/缓存前按请求范围过滤校验,
            # 范围外数据不得按范围键缓存冒充请求区间
            if params.start_date or params.end_date:
                _col = next((c for c in ('datetime','date','trade_date','time')
                             if c in kline_df.columns), None)
                if _col is None:
                    self.logger.error(f"K线无日期列无法校验范围,拒绝交付: {params.stock_code}")
                    return None
                import pandas as _pd
                _dates = _pd.to_datetime(kline_df[_col], errors='coerce')
                _mask = _dates.notna()
                if params.start_date:
                    _mask &= _dates >= _pd.to_datetime(params.start_date)
                if params.end_date:
                    _mask &= _dates <= _pd.to_datetime(params.end_date) + _pd.Timedelta(days=1) - _pd.Timedelta(seconds=1)
                kline_df = kline_df[_mask].copy()
                if kline_df.empty:
                    self.logger.warning(f"K线过滤后不在请求范围: {params.stock_code}")
                    return None
            if params.count and len(kline_df) > params.count:
                kline_df = kline_df.tail(params.count).copy()

            # 转换为KlineData对象
            kline_data = KlineData(
                stock_code=params.stock_code,
                period=params.period,
                data=kline_df,
                start_date=params.start_date,
                end_date=params.end_date,
                count=params.count
            )

            # 缓存结果:partial/degraded/stale/error/数量不足不入正缓存
            _ka = getattr(kline_df,'attrs',{}) or {}
            _short = bool(params.count and len(kline_df) < params.count and not (params.start_date or params.end_date))
            if _short:
                kline_df.attrs['partial'] = True
            if getattr(self, '_unified_cache', None) is not None and not (
                    _ka.get('partial') or _ka.get('degraded') or _ka.get('is_degraded')
                    or _ka.get('stale') or _ka.get('error') or (_ka.get('complete') is False or str(_ka.get('complete')).strip().lower() in ('false','0')) or _short):
                from datetime import timedelta
                self._unified_cache.set(cache_key, kline_data, ttl=timedelta(minutes=5), namespace=getattr(self, '_cache_namespace', 'kline_repository'))
            return kline_data

        except Exception as e:
            self.logger.error(f"Failed to get kline data: {e}")
            import traceback
            self.logger.error(traceback.format_exc())
            return None

    def get_latest_price(self, stock_code: str) -> Optional[float]:
        """获取最新价格"""
        try:
            if not self.is_connected():
                self.connect()

            # 获取最新一条K线数据
            params = QueryParams(stock_code=stock_code, period='D', count=1)
            kline_data = self.get_kline_data(params)

            if kline_data and not kline_data.data.empty:
                _df = kline_data.data
                if _df.attrs.get('stale') or _df.attrs.get('error'):
                    self.last_latest_price_error = _df.attrs.get('error') or 'stale'
                    return None
                _price = float(_df.iloc[-1]['close'])
                import math as _math
                if not (_math.isfinite(_price) and _price > 0):
                    self.last_latest_price_error = 'non_finite_price'
                    return None
                # 无戳时按日期列做4天年龄门,旧收盘不冒充最新价
                _col = 'datetime' if 'datetime' in _df.columns else ('date' if 'date' in _df.columns else None)
                if _col is None:
                    self.last_latest_price_error = 'no_date_column'  # 无日期无法验新鲜度,陈旧收盘不冒充最新价
                    return None
                if _col:
                    import pandas as _pd
                    _maxd = _pd.to_datetime(_df[_col], errors='coerce').max()
                    if _pd.isna(_maxd):
                        self.last_latest_price_error = 'invalid_date'
                        return None
                    _age = (_pd.Timestamp.now() - _maxd).total_seconds()/86400
                    if not __import__('math').isfinite(_age) or _age > 4 or _age < -1:
                        self.last_latest_price_error = 'stale'
                        return None
                return _price

            return None

        except Exception as e:
            self.logger.error(
                f"Failed to get latest price for {stock_code}: {e}")
            return None

    def update_kline(self, stock_code: str, period: str, data: pd.DataFrame) -> bool:
        """更新K线数据"""
        try:
            if not stock_code or not period:
                self.logger.error("股票代码和周期不能为空")
                return False

            # 落盘前先质检(迭代72: 此前先落盘后质检,坏数据已持久化;
            # 且同一份数据灌所有范围缓存,范围元数据与内容错配)
            if data is None or getattr(data, 'empty', True) \
                    or not self._kline_df_quality_ok(data):
                self.logger.warning(f"K线更新质量门未过,拒绝落盘: {stock_code}")
                return False
            if not hasattr(self.data_manager, 'update_kline') \
                    or not self.data_manager.update_kline(stock_code, period, data):
                self.logger.warning(f"K线落库无回执,拒绝报更新成功: {stock_code}")
                return False
            # 匹配缓存直接失效,下次按各自范围重拉,不整表替换
            _keys = [k for k in self._actual_cache_keys()
                     if f"_{stock_code}_{period}_" in k]
            for _k in _keys:
                if not self._delete_cache_key(_k):
                    self.logger.error(f"K线缓存失效失败: {_k}")
                    return False
            self.logger.debug(f"K线数据已更新（失效缓存{len(_keys)}键）: {stock_code} {period}")
            return True

        except Exception as e:
            self.logger.error(f"更新K线数据失败: {e}")
            return False

    def delete_kline(self, stock_code: str, period: str = None, start_date: str = None, end_date: str = None) -> bool:
        """删除K线数据"""
        try:
            if not stock_code:
                self.logger.error("股票代码不能为空")
                return False

            if True:
                _pat = f"_{stock_code}_{period}_" if period else f"_{stock_code}_"
                keys_to_delete = [k for k in self._actual_cache_keys() if _pat in k]
                for key in keys_to_delete:
                    if not self._delete_cache_key(key):
                        self.logger.error(f"K线缓存删除失败: {key}")
                        return False
                self.logger.debug(f"K线数据已从缓存删除: {stock_code} {period}")

            if hasattr(self.data_manager, 'delete_kline'):
                return self.data_manager.delete_kline(stock_code, period, start_date, end_date)
            else:
                self.logger.warning("数据管理器不支持delete_kline方法")
                return False

        except Exception as e:
            self.logger.error(f"删除K线数据失败: {e}")
            return False

    def add_kline(self, stock_code: str, period: str, data: pd.DataFrame) -> bool:
        """添加K线数据"""
        try:
            if not stock_code or not period or data.empty:
                self.logger.error("参数无效")
                return False

            if hasattr(self.data_manager, 'add_kline'):
                result = self.data_manager.add_kline(stock_code, period, data)
                if result:
                    # 失效统一缓存实际键,旧条目不得遮蔽新数据
                    if self.refresh_data(stock_code=stock_code, period=period) < 0:
                        self.logger.error("add_kline后缓存失效失败")
                        return False
                return result
            else:
                self.logger.warning("数据管理器不支持add_kline方法")
                return False

        except Exception as e:
            self.logger.error(f"添加K线数据失败: {e}")
            return False

    def batch_update_klines(self, updates: List[Dict[str, Any]]) -> Tuple[int, int]:
        """批量更新K线数据"""
        success = 0
        failed = 0
        for update in updates:
            stock_code = update.get('stock_code')
            period = update.get('period')
            data = update.get('data')
            if stock_code and period and data is not None:
                if self.update_kline(stock_code, period, data):
                    success += 1
                else:
                    failed += 1
            else:
                failed += 1
        self.logger.info(f"批量更新K线完成: 成功={success}, 失败={failed}")
        return success, failed

    def _actual_cache_keys(self) -> List[str]:
        """实际键:统一缓存命名空间扫实际键 + 本地回退 dict,不靠登记猜测"""
        keys = set(self._cache.keys())
        uc = getattr(self, '_unified_cache', None)
        if uc is not None and hasattr(uc, 'get_namespace_keys'):
            keys |= set(uc.get_namespace_keys(getattr(self, '_cache_namespace', 'kline_repository')))
        return list(keys)

    def _delete_cache_key(self, key: str) -> bool:
        ok = True
        if key in self._cache:
            del self._cache[key]
        uc = getattr(self, '_unified_cache', None)
        if uc is not None:
            # delete 返 False 可能键本不存在;以回读仍存在才算失败
            uc.delete(key, namespace=getattr(self, '_cache_namespace', 'kline_repository'))
            if uc.get(key, namespace=getattr(self, '_cache_namespace', 'kline_repository')) is not None:
                ok = False
        return ok

    def clear_cache(self) -> int:
        """清除缓存(统一命名空间实际键+本地),返实际清除数,失败 -1 不假清空"""
        try:
            local = len(self._cache); self._cache.clear()
            uc = getattr(self, '_unified_cache', None)
            if uc is None:
                return local
            cleared = uc.clear_namespace(getattr(self, '_cache_namespace', 'kline_repository'))
            if cleared is None or cleared < 0:
                self.logger.error("K线统一缓存清空失败")
                return -1
            return local + int(cleared)
        except Exception as e:
            self.logger.error(f"K线缓存清空失败: {e}")
            return -1

    def get_cached_symbols(self) -> List[str]:
        """获取已缓存的股票代码(扫实际键)"""
        symbols = set()
        _periods = {'D', 'W', 'M', '1m', '5m', '15m', '30m', '60m', 'daily', 'weekly', 'monthly'}
        for key in self._actual_cache_keys():
            parts = key.split('_')
            # 真键 {asset_type}_{code}_{period}_... asset含下划线(stock_a),
            # 代码是周期段前一段,原parts[1]恒取到'a'
            for i in range(1, len(parts)):
                if parts[i] in _periods:
                    symbols.add(parts[i - 1]); break
        return list(symbols)

    def refresh_data(self, stock_code: str = None, period: str = None) -> int:
        """刷新数据:扫实际键删除,返实际清除数,任一失败 -1"""
        try:
            if stock_code:
                keys = [k for k in self._actual_cache_keys() if f"_{stock_code}_" in k]
            elif period:
                keys = [k for k in self._actual_cache_keys() if f"_{period}_" in k]
            else:
                return self.clear_cache()
            count = 0
            for key in keys:
                if not self._delete_cache_key(key):
                    self.logger.error(f"K线缓存删除失败: {key}")
                    return -1
                count += 1
            self.logger.info(f"缓存已刷新: 清除{count}条记录")
            return count
        except Exception as e:
            self.logger.error(f"K线缓存刷新失败: {e}")
            return -1


class MarketRepository(BaseRepository):
    """市场数据仓库"""

    def __init__(self, data_manager=None, uni_plugin_manager=None):
        super().__init__()
        self.data_manager = data_manager
        self.uni_plugin_manager = uni_plugin_manager
        self._market_cache = {}

    def connect(self) -> bool:
        """连接数据源"""
        try:
            if self.data_manager is None:
                from core.services.unified_data_manager import get_unified_data_manager
                self.data_manager = get_unified_data_manager()
            if not any(callable(getattr(self.data_manager, m, None))
                       for m in ('get_market_data','get_market_data_range','get_index_data')):
                self.logger.error("market data_manager无必需方法,不报已连接")
                return False
            return True
        except Exception as e:
            self.logger.error(f"Failed to connect market repository: {e}")
            self._create_fallback_data_manager()
            return False  # fallback returns empty data; not a real connection

    def disconnect(self) -> None:
        """断开连接"""
        self._market_cache.clear()

    def is_connected(self) -> bool:
        """检查连接状态（fallback 空管理器不算已连接）"""
        return self.data_manager is not None and not isinstance(
            self.data_manager, (FallbackDataManager, MinimalDataManager))

    def _create_fallback_data_manager(self) -> None:
        """创建备用数据管理器"""
        try:
            self.data_manager = FallbackDataManager()
            self.logger.info(
                "Created fallback data manager for market repository")
        except Exception as e:
            self.logger.error(f"Failed to create fallback data manager: {e}")
            self.data_manager = MinimalDataManager()

    def get_market_data(self, index_code: str, date: Optional[datetime] = None) -> Optional[MarketData]:
        """获取市场数据"""
        try:
            if not self.is_connected():
                self.connect()

            # 从数据管理器获取市场数据
            market_dict = self.data_manager.get_market_data(index_code, date)
            if not market_dict:
                self.last_market_data_error = 'empty'
                return None
            if not _valid_market_dict(market_dict) or market_dict.get('volume') is None or market_dict.get('amount') is None:
                self.last_market_data_error = 'invalid_fields'
                self.logger.error(f"指数行情字段缺失/非法,拒绝编0价: {index_code}")
                return None
            if market_dict.get('index_code') and str(market_dict['index_code']) != str(index_code):
                self.last_market_data_error='index_code_mismatch'; return None
            try:
                _d=market_dict['date']; _d=_d if isinstance(_d,datetime) else datetime.fromisoformat(str(_d))
                if (_d.replace(tzinfo=None)-datetime.now()).total_seconds() > 86400:
                    self.last_market_data_error='future_date'; return None
            except Exception:
                self.last_market_data_error='invalid_date'; return None
            self.last_market_data_error = None

            # 转换为MarketData对象
            market_data = MarketData(
                date=market_dict.get('date', datetime.now()),
                index_code=market_dict.get('index_code', index_code),
                index_name=market_dict.get('index_name', ''),
                open=market_dict.get('open', 0.0),
                high=market_dict.get('high', 0.0),
                low=market_dict.get('low', 0.0),
                close=market_dict.get('close', 0.0),
                volume=market_dict.get('volume', 0.0),
                amount=market_dict.get('amount', 0.0),
                change=market_dict.get('change'),
                change_pct=market_dict.get('change_pct')
            )

            return market_data

        except Exception as e:
            self.last_market_data_error = str(e)
            self.logger.error(
                f"Failed to get market data for {index_code}: {e}")
            return None

    def get_market_indices(self) -> List[str]:
        """获取市场指数列表"""
        try:
            if not self.is_connected():
                self.connect()

            _idx = self.data_manager.get_market_indices()
            self.last_market_indices_error = None
            return _idx

        except Exception as e:
            self.last_market_indices_error = str(e)
            self.logger.error(f"Failed to get market indices: {e}")
            return []

    def update_market_data(self, index_code: str, data: Dict[str, Any]) -> bool:
        """更新市场数据"""
        try:
            if not index_code:
                self.logger.error("指数代码不能为空")
                return False

            cache_key = index_code
            if not hasattr(self.data_manager, 'update_market_data'):
                self.logger.warning("数据管理器不支持update_market_data,缓存更新不冒充落库")
                return False
            if not self.data_manager.update_market_data(index_code, data):
                return False
            if cache_key in self._market_cache:
                cached = self._market_cache[cache_key]
                for key, value in data.items():
                    if hasattr(cached, key):
                        setattr(cached, key, value)
            return True

        except Exception as e:
            self.logger.error(f"更新市场数据失败: {e}")
            return False

    def delete_market_data(self, index_code: str, date: datetime = None) -> bool:
        """删除市场数据"""
        try:
            if not index_code:
                self.logger.error("指数代码不能为空")
                return False

            if date:
                cache_key = f"{index_code}_{date.strftime('%Y%m%d')}"
            else:
                cache_key = index_code

            if cache_key in self._market_cache:
                del self._market_cache[cache_key]
                self.logger.debug(f"市场数据已从缓存删除: {cache_key}")

            if hasattr(self.data_manager, 'delete_market_data'):
                return self.data_manager.delete_market_data(index_code, date)
            else:
                self.logger.warning("数据管理器不支持delete_market_data方法")
                return False

        except Exception as e:
            self.logger.error(f"删除市场数据失败: {e}")
            return False

    def add_market_data(self, market_data: Dict[str, Any]) -> bool:
        """添加市场数据"""
        try:
            if not market_data or 'index_code' not in market_data:
                self.logger.error("市场数据无效，缺少index_code字段")
                return False

            index_code = market_data['index_code']

            if hasattr(self.data_manager, 'add_market_data'):
                result = self.data_manager.add_market_data(market_data)
                if result:
                    self._market_cache.clear()
                return result
            else:
                self.logger.warning("数据管理器不支持add_market_data方法")
                return False

        except Exception as e:
            self.logger.error(f"添加市场数据失败: {e}")
            return False

    def batch_update_market_data(self, updates: List[Dict[str, Any]]) -> Tuple[int, int]:
        """批量更新市场数据"""
        success = 0
        failed = 0
        for update in updates:
            index_code = update.get('index_code')
            if index_code:
                if self.update_market_data(index_code, update):
                    success += 1
                else:
                    failed += 1
            else:
                failed += 1
        self.logger.info(f"批量更新市场数据完成: 成功={success}, 失败={failed}")
        return success, failed

    def get_market_data_range(self, index_code: str, start_date: datetime, end_date: datetime) -> List[MarketData]:
        """获取指定时间段的市场数据"""
        try:
            if hasattr(self.data_manager, 'get_market_data_range'):
                raw_data = self.data_manager.get_market_data_range(index_code, start_date, end_date)
            else:
                self.logger.warning("数据管理器不支持get_market_data_range方法")
                return []

            result = []
            _dropped = 0
            for item in raw_data or []:
                if isinstance(item, MarketData):
                    _d = {'date': item.date, 'index_code': item.index_code,
                          'open': item.open, 'high': item.high, 'low': item.low,
                          'close': item.close, 'volume': item.volume,
                          'amount': item.amount}
                    if not _valid_market_dict(_d) or item.index_code != index_code \
                            or not (start_date <= item.date <= end_date):
                        _dropped += 1; continue
                    result.append(item)
                elif hasattr(item, 'get') and not _valid_market_dict(item):
                    _dropped += 1
                    continue
                elif hasattr(item, 'get'):
                    if item.get('index_code', index_code) != index_code \
                            or item.get('volume') is None or item.get('amount') is None:
                        _dropped += 1; continue
                    _dt = item.get('date')
                    try:
                        _dtv = _dt if isinstance(_dt, datetime) else datetime.fromisoformat(str(_dt))
                    except Exception:
                        _dropped += 1; continue
                    if not (start_date <= _dtv <= end_date):
                        _dropped += 1; continue
                    result.append(MarketData(
                        date=item.get('date', datetime.now()),
                        index_code=item.get('index_code', index_code),
                        index_name=item.get('index_name', ''),
                        open=item.get('open', 0.0),
                        high=item.get('high', 0.0),
                        low=item.get('low', 0.0),
                        close=item.get('close', 0.0),
                        volume=item.get('volume', 0.0),
                        amount=item.get('amount', 0.0),
                        change=item.get('change'),
                        change_pct=item.get('change_pct')
                    ))
            self.last_market_range_error = f'dropped_invalid:{_dropped}' if _dropped else None
            self.last_market_range_dropped = _dropped
            return result

        except Exception as e:
            self.last_market_range_error = str(e)
            self.logger.error(f"获取时间段市场数据失败: {e}")
            return []

    def clear_cache(self) -> None:
        """清除缓存"""
        self._market_cache.clear()
        self.logger.debug("市场数据缓存已清除")

    def refresh_market_indices(self) -> List[str]:
        """刷新市场指数列表"""
        try:
            indices = self.get_market_indices()
            self.logger.info(f"市场指数列表已刷新: {len(indices)}个指数")
            return indices
        except Exception as e:
            self.logger.error(f"刷新市场指数列表失败: {e}")
            return []


class FallbackDataManager:
    """备用数据管理器 - 提供基本的数据获取功能"""

    def __init__(self):
        self.logger = logger.bind(module=self.__class__.__name__)
        self.logger.info("FallbackDataManager初始化")

    def get_kdata(self, stock_code: str, period: str = 'D', count: int = 365) -> pd.DataFrame:
        """获取K线数据"""
        self.logger.warning(f"FallbackDataManager: 无法获取K线数据 {stock_code}")
        return pd.DataFrame()

    def get_k_data(self, stock_code: str, period: str = 'D', count: int = 365) -> pd.DataFrame:
        """获取K线数据（兼容接口）"""
        return self.get_kdata(stock_code, period, count)

    def get_stock_info(self, stock_code: str) -> Dict[str, Any]:
        """获取股票信息"""
        self.logger.warning(f"FallbackDataManager: 无法获取股票信息 {stock_code}")
        return {}

    def get_stock_list(self, market: str = 'all') -> List[Dict[str, Any]]:
        """获取股票列表"""
        self.logger.warning("FallbackDataManager: 无法获取股票列表")
        return []


class MinimalDataManager:
    """最小数据管理器 - 最后的备用方案"""

    def __init__(self):
        self.logger = logger.bind(module=self.__class__.__name__)
        self.logger.info("MinimalDataManager初始化")

    def get_kdata(self, stock_code: str, period: str = 'D', count: int = 365) -> pd.DataFrame:
        """获取K线数据"""
        self.logger.error(f"MinimalDataManager: 系统无法获取数据 {stock_code}")
        return pd.DataFrame()

    def get_k_data(self, stock_code: str, period: str = 'D', count: int = 365) -> pd.DataFrame:
        """获取K线数据（兼容接口）"""
        return self.get_kdata(stock_code, period, count)

    def get_stock_info(self, stock_code: str) -> Dict[str, Any]:
        """获取股票信息"""
        self.logger.error(f"MinimalDataManager: 系统无法获取股票信息 {stock_code}")
        return {}

    def get_stock_list(self, market: str = 'all') -> List[Dict[str, Any]]:
        """获取股票列表"""
        self.logger.error("MinimalDataManager: 系统无法获取股票列表")
        return []
