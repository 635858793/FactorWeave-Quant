from loguru import logger
"""
股票管理业务逻辑

负责股票相关的业务逻辑处理，包括：
- 股票筛选和搜索
- 股票信息管理
- 行业分类管理
- 自选股管理
"""

import copy
from typing import List, Optional, Dict, Any
from datetime import datetime

from ..data.models import StockInfo, QueryParams
from ..data.data_access import DataAccess
from core.cache_freshness import is_fresh_ts

class StockManager:
    """股票管理器"""

    def __init__(self, data_access: DataAccess):
        self.data_access = data_access
        self._favorites = set()  # 自选股列表
        self._industry_cache = []
        self._industry_cache_at = None
        self.last_favorites_error = None
        self.last_industries_error = None
        self.logger = logger.bind(module=self.__class__.__name__)

    def _verified_copy(self, stock_info, expected_code=None):
        """身份互核+深拷贝:is_favorite 只写副本,不污染共享对象;串号返 None"""
        if stock_info is None:
            return None
        code = getattr(stock_info, 'code', None)
        if not isinstance(code, str) or not code.strip():
            self.logger.error(f"股票信息缺身份 code: {stock_info!r}")
            return None
        if expected_code is not None and code.strip() != str(expected_code).strip():
            self.logger.error(f"股票身份串号: 请求 {expected_code!r} 返回 {code!r},拒绝")
            return None
        cp = copy.deepcopy(stock_info)
        cp.is_favorite = code.strip() in self._favorites
        return cp

    def get_stock_info(self, stock_code: str) -> Optional[StockInfo]:
        """
        获取股票基本信息

        Args:
            stock_code: 股票代码

        Returns:
            股票信息对象，如果不存在返回None
        """
        try:
            if not isinstance(stock_code, str) or not stock_code.strip():
                return None
            stock_info = self.data_access.get_stock_info(stock_code.strip())
            return self._verified_copy(stock_info, stock_code.strip())
        except Exception as e:
            self.logger.error(
                f"Failed to get stock info for {stock_code}: {e}")
            return None

    def get_stock_list(self, market: Optional[str] = None,
                       industry: Optional[str] = None) -> List[StockInfo]:
        """
        获取股票列表

        Args:
            market: 市场筛选（如'SH', 'SZ'）
            industry: 行业筛选

        Returns:
            股票信息列表
        """
        try:
            stock_list = self.data_access.get_stock_list(market)
            self.last_stock_list_error = getattr(self.data_access,'last_stock_list_error',None)
            self.last_stock_list_partial = getattr(self.data_access,'last_stock_list_partial',False)

            if industry:
                stock_list = [s for s in stock_list if getattr(s, 'industry', None) == industry]
            return [cp for cp in (self._verified_copy(s) for s in stock_list) if cp is not None]
        except Exception as e:
            self.logger.error(f"Failed to get stock list: {e}")
            self.last_stock_list_error = str(e)
            return []

    def search_stocks(self, keyword: str, limit: int = 50) -> List[StockInfo]:
        """
        搜索股票

        Args:
            keyword: 搜索关键词（股票代码或名称）
            limit: 返回结果数量限制

        Returns:
            匹配的股票信息列表
        """
        try:
            stock_list = self.data_access.search_stocks(keyword)
            self.last_search_error = getattr(self.data_access, 'last_search_error', None)

            # 限制返回数量
            stock_list = stock_list[:limit] if isinstance(limit,int) and not isinstance(limit,bool) and limit>0 else []

            return [cp for cp in (self._verified_copy(s) for s in stock_list) if cp is not None]
        except Exception as e:
            self.logger.error(
                f"Failed to search stocks with keyword '{keyword}': {e}")
            self.last_search_error = str(e)
            return []

    def add_to_favorites(self, stock_code: str) -> bool:
        """
        添加到自选股

        Args:
            stock_code: 股票代码

        Returns:
            是否添加成功
        """
        try:
            if not isinstance(stock_code, str) or not stock_code.strip():
                return False
            stock_code = stock_code.strip()
            stock_info = self.data_access.get_stock_info(stock_code)
            if self._verified_copy(stock_info, stock_code) is None:
                self.logger.warning(
                    f"Stock {stock_code} not found or identity mismatch, cannot add to favorites")
                return False
            self._favorites.add(stock_code)
            self.logger.info(f"Added {stock_code} to favorites")
            return True
        except Exception as e:
            self.logger.error(f"Failed to add {stock_code} to favorites: {e}")
            return False

    def remove_from_favorites(self, stock_code: str) -> bool:
        """
        从自选股中移除

        Args:
            stock_code: 股票代码

        Returns:
            是否移除成功
        """
        try:
            if stock_code in self._favorites:
                self._favorites.remove(stock_code)
                self.logger.info(f"Removed {stock_code} from favorites")
                return True
            else:
                self.logger.warning(f"Stock {stock_code} not in favorites")
                return False
        except Exception as e:
            self.logger.error(
                f"Failed to remove {stock_code} from favorites: {e}")
            return False

    def get_favorites(self) -> List[StockInfo]:
        """
        获取自选股列表

        Returns:
            自选股信息列表
        """
        try:
            favorites_list = []
            _missing = []
            _errors = []
            for stock_code in self._favorites:
                try:
                    stock_info = self.data_access.get_stock_info(stock_code)
                except Exception as e:
                    _errors.append(stock_code); _missing.append(stock_code)
                    self.last_favorites_error = str(e)
                    continue
                _cp = self._verified_copy(stock_info, stock_code)
                if _cp is not None:
                    _cp.is_favorite = True
                    favorites_list.append(_cp)
                else:
                    _missing.append(stock_code)
            self.last_favorites_missing = _missing
            self.last_favorites_partial = bool(_errors)
            if not _errors:
                self.last_favorites_error = None
            return favorites_list
        except Exception as e:
            self.last_favorites_error = str(e)
            self.logger.error(f"Failed to get favorites: {e}")
            return []

    def is_favorite(self, stock_code: str) -> bool:
        """
        检查是否为自选股

        Args:
            stock_code: 股票代码

        Returns:
            是否为自选股
        """
        return stock_code in self._favorites

    def get_industries(self) -> List[str]:
        """
        获取所有行业列表

        Returns:
            行业名称列表
        """
        try:
            import time as _time
            _fresh = (self._industry_cache and self._industry_cache_at
                      and is_fresh_ts(self._industry_cache_at, 3600))
            if not _fresh:
                stock_list = self.data_access.get_stock_list()
                industries = set()
                for stock in stock_list:
                    if stock.industry:
                        industries.add(stock.industry)
                if industries:
                    self._industry_cache = sorted(list(industries))
                    self._industry_cache_at = _time.time()
                else:
                    self.last_industries_error = 'empty_stock_list'
                    return list(self._industry_cache)
            self.last_industries_error = None
            return list(self._industry_cache)
        except Exception as e:
            self.last_industries_error = str(e)
            self.logger.error(f"Failed to get industries: {e}")
            return list(self._industry_cache)

    def get_stocks_by_industry(self, industry: str) -> List[StockInfo]:
        """
        按行业获取股票列表

        Args:
            industry: 行业名称

        Returns:
            该行业的股票列表
        """
        return self.get_stock_list(industry=industry)

    def validate_stock_code(self, stock_code: str) -> bool:
        """
        验证股票代码是否有效

        Args:
            stock_code: 股票代码

        Returns:
            是否有效
        """
        try:
            if not isinstance(stock_code, str) or not stock_code.strip():
                return False
            stock_info = self.data_access.get_stock_info(stock_code.strip())
            return self._verified_copy(stock_info, stock_code.strip()) is not None
        except Exception as e:
            self.logger.error(
                f"Failed to validate stock code {stock_code}: {e}")
            return False

    def get_stock_statistics(self) -> Dict[str, Any]:
        """
        获取股票统计信息

        Returns:
            统计信息字典
        """
        try:
            stock_list = self.data_access.get_stock_list()
            _err = getattr(self.data_access,'last_stock_list_error',None)
            if _err or (not stock_list and _err is not None):
                return {'total_stocks': None, 'error': _err, 'degraded': True,
                        'favorites_count': len(self._favorites),
                        'market_distribution': {}, 'industry_distribution': {},
                        'last_updated': None}

            # 按市场统计
            market_stats = {}
            industry_stats = {}

            for stock in stock_list:
                # 市场统计
                market = stock.market or 'Unknown'
                market_stats[market] = market_stats.get(market, 0) + 1

                # 行业统计
                industry = stock.industry or 'Unknown'
                industry_stats[industry] = industry_stats.get(industry, 0) + 1

            return {
                'total_stocks': len(stock_list),
                'favorites_count': len(self._favorites),
                'market_distribution': market_stats,
                'industry_distribution': industry_stats,
                'last_updated': datetime.now().isoformat()
            }
        except Exception as e:
            self.logger.error(f"Failed to get stock statistics: {e}")
            return {'total_stocks': None, 'error': str(e), 'degraded': True}

    def clear_cache(self) -> None:
        """清除缓存"""
        self._industry_cache.clear()
        self.logger.info("Stock manager cache cleared")
