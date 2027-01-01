from loguru import logger
"""
数据访问门面

提供统一的数据访问入口，隐藏底层仓库的复杂性。
"""

from typing import List, Optional, Dict, Any
from datetime import datetime
import pandas as pd

from .models import StockInfo, KlineData, MarketData, QueryParams
from .repository import StockRepository, KlineRepository, MarketRepository


class DataAccess:
    """
    数据访问门面类

    提供统一的数据访问接口，内部使用仓库模式管理不同类型的数据。
    """

    def __init__(self, data_manager=None, uni_plugin_manager=None):
        """
        初始化数据访问层

        Args:
            data_manager: 数据管理器实例（可选，向后兼容）
            uni_plugin_manager: 统一插件数据管理器（优先使用）
        """
        from core.services.uni_plugin_data_manager import UniPluginDataManager
        
        # 设置数据管理器
        self.data_manager = data_manager
        
        # 优先使用UniPluginDataManager
        self.uni_plugin_manager = uni_plugin_manager

        # 初始化各个仓库 - 传入UniPluginDataManager
        self.stock_repo = StockRepository(data_manager, uni_plugin_manager)
        # 通用data_manager不是AssetService(TET),只有真TET接口才传asset_service
        _asset = data_manager if callable(getattr(data_manager, 'get_historical_data', None)) else None
        self.kline_repo = KlineRepository(asset_service=_asset, uni_plugin_manager=uni_plugin_manager)
        if _asset is None and data_manager is not None:
            self.kline_repo.data_manager = data_manager
        self.market_repo = MarketRepository(data_manager, uni_plugin_manager)

        # 连接状态
        self._connected = False
        self._explicitly_disconnected = False
        
        # 初始化logger
        self.logger = logger.bind(module=self.__class__.__name__)
    def _ensure_connected(self):
        if getattr(self,'_explicitly_disconnected',False):
            raise RuntimeError('data_access_disconnected')
        if not self.is_connected():
            if not self.connect():
                raise RuntimeError('data_access_connect_failed')
    def connect(self) -> bool:
        """连接所有数据源"""
        self._explicitly_disconnected = False
        try:
            stock_connected = self.stock_repo.connect()
            kline_connected = self.kline_repo.connect()
            market_connected = self.market_repo.connect()

            self._connected = stock_connected and kline_connected and market_connected

            if self._connected:
                self.logger.info("Data access layer connected successfully")
            else:
                self.logger.warning("Some repositories failed to connect")

            return self._connected

        except Exception as e:
            self.logger.error(f"Failed to connect data access layer: {e}")
            return False

    def disconnect(self) -> bool:
        """断开所有数据源连接;任一失败保留连接态返False。"""
        _errors=[]
        for _name,_repo in (('stock',self.stock_repo),('kline',self.kline_repo),('market',self.market_repo)):
            try:
                _r=_repo.disconnect()
                if _r is False or (isinstance(_r,(int,float)) and _r<0): raise RuntimeError(f'disconnect {_r}')
            except Exception as e: _errors.append(f"{_name}:{e}")
        self._explicitly_disconnected = True
        self._connected = False
        if _errors:
            self.logger.error(f"Data access disconnect未完成: {_errors}"); return False
        self.logger.info("Data access layer disconnected"); return True

    def is_connected(self) -> bool:
        if getattr(self,'_explicitly_disconnected',False):
            return False
        _flags=[]
        for _r in (self.stock_repo,self.kline_repo,self.market_repo):
            _v=getattr(_r,'_connected',None)
            if isinstance(_v,bool): _flags.append(_v)
        return bool(self._connected and (all(_flags) if _flags else True))

    # 股票相关方法
    def get_stock_info(self, stock_code: str) -> Optional[StockInfo]:
        """
        获取股票基本信息

        Args:
            stock_code: 股票代码

        Returns:
            股票信息对象或None
        """
        self._ensure_connected()

        return self.stock_repo.get_stock_info(stock_code)

    def get_stock_list(self, market: Optional[str] = None) -> List[StockInfo]:
        """
        获取股票列表

        Args:
            market: 市场代码（可选）

        Returns:
            股票信息列表
        """
        self._ensure_connected()

        _r = self.stock_repo.get_stock_list(market)
        self.last_stock_list_error = getattr(self.stock_repo,'last_stock_list_error',None)
        self.last_stock_list_partial = getattr(self.stock_repo,'last_stock_list_partial',False)
        return _r

    def search_stocks(self, keyword: str) -> List[StockInfo]:
        """
        搜索股票

        Args:
            keyword: 搜索关键词

        Returns:
            匹配的股票信息列表
        """
        self._ensure_connected()

        _r = self.stock_repo.search_stocks(keyword)
        self.last_search_error = getattr(self.stock_repo,'last_search_error',None)
        return _r

    # K线数据相关方法
    def get_kline_data(self, stock_code, period: str = 'D',
                       count: Optional[int] = None,
                       start_date: Optional[datetime] = None,
                       end_date: Optional[datetime] = None,
                       asset_type=None) -> Optional[KlineData]:
        """
        获取K线数据

        Args:
            stock_code: 股票代码或QueryParams对象
            period: 周期（1m/5m/15m/30m/1H/D/W/M）
            count: 数据条数
            start_date: 开始日期
            end_date: 结束日期
            asset_type: 资产类型（可选）

        Returns:
            K线数据对象或None
        """
        self._ensure_connected()

        from .models import QueryParams as QP
        if isinstance(stock_code, QP):
            params = stock_code
        else:
            params = QueryParams(
                stock_code=stock_code,
                period=period,
                count=count,
                start_date=start_date,
                end_date=end_date,
                asset_type=asset_type
            )

        return self.kline_repo.get_kline_data(params)

    def get_latest_price(self, stock_code: str) -> Optional[float]:
        """
        获取最新价格

        Args:
            stock_code: 股票代码

        Returns:
            最新价格或None
        """
        self._ensure_connected()

        return self.kline_repo.get_latest_price(stock_code)

    # 兼容性方法（保持与原有接口一致）
    def get_kdata(self, stock_code: str, period: str = 'D', count: int = 365, asset_type=None) -> pd.DataFrame:
        """
        获取K线数据（兼容性方法）

        Args:
            stock_code: 股票代码
            period: 周期
            count: 数据条数
            asset_type: 资产类型（可选）

        Returns:
            K线数据DataFrame
        """
        params = QueryParams(
            stock_code=stock_code,
            period=period,
            count=count,
            asset_type=asset_type
        )
        try:
            self._ensure_connected()
            kline_data = self.kline_repo.get_kline_data(params)
        except Exception as e:
            _df=pd.DataFrame(); _df.attrs['error']=str(e); return _df
        if kline_data and kline_data.data is not None:
            return kline_data.data.copy(deep=True)
        _df=pd.DataFrame(); _df.attrs['error']='empty'; return _df

    # 市场数据相关方法
    def get_market_data(self, index_code: str, date: Optional[datetime] = None) -> Optional[MarketData]:
        """
        获取市场数据

        Args:
            index_code: 指数代码
            date: 日期（可选）

        Returns:
            市场数据对象或None
        """
        self._ensure_connected()

        return self.market_repo.get_market_data(index_code, date)

    def get_market_indices(self) -> List[str]:
        """
        获取市场指数列表

        Returns:
            指数代码列表
        """
        self._ensure_connected()

        return self.market_repo.get_market_indices()

    # 基本面数据相关方法
    def get_fundamental_data(self, stock_code: str) -> Dict[str, Any]:
        """
        获取股票基本面数据（股本等）

        Args:
            stock_code: 股票代码

        Returns:
            Dict[str, Any]: 包含基本面数据的字典
                - total_shares: 总股本（股）
                - circulating_shares: 流通股本（股）
                - total_market_cap: 总市值（元）
                - circulating_market_cap: 流通市值（元）
                - industry: 所属行业
                - list_date: 上市日期（YYYYMMDD格式）
        """
        try:
            self._ensure_connected()

            # 优先使用UniPluginDataManager获取基本面数据
            if self.uni_plugin_manager:
                from core.plugin_types import AssetType
                fundamental_data = self.uni_plugin_manager.get_fundamental_data(
                    symbol=stock_code,
                    asset_type=AssetType.STOCK_A
                )
                
                if fundamental_data:
                    self.last_fundamental_error = None
                    self.logger.info(f"成功获取股票 {stock_code} 的基本面数据")
                    return fundamental_data

            self.last_fundamental_error = 'empty'
            self.logger.warning(f"无法获取股票 {stock_code} 的基本面数据")
            return {}

        except Exception as e:
            self.last_fundamental_error = str(e)
            self.logger.error(f"获取股票 {stock_code} 的基本面数据失败: {e}")
            return {}

    # 批量操作方法
    def get_multiple_kline_data(self, stock_codes: List[str],
                                period: str = 'D',
                                count: int = 365) -> Dict[str, KlineData]:
        """
        批量获取多只股票的K线数据

        Args:
            stock_codes: 股票代码列表
            period: 周期
            count: 数据条数

        Returns:
            股票代码到K线数据的映射
        """
        results = {}

        for stock_code in stock_codes:
            try:
                kline_data = self.get_kline_data(stock_code, period, count)
                if kline_data:
                    results[stock_code] = kline_data
            except Exception as e:
                self.logger.error(
                    f"Failed to get kline data for {stock_code}: {e}")

        return results

    def get_multiple_latest_prices(self, stock_codes: List[str]) -> Dict[str, float]:
        """
        批量获取多只股票的最新价格

        Args:
            stock_codes: 股票代码列表

        Returns:
            股票代码到最新价格的映射
        """
        results = {}

        for stock_code in stock_codes:
            try:
                price = self.get_latest_price(stock_code)
                if price is not None:
                    results[stock_code] = price
            except Exception as e:
                self.logger.error(
                    f"Failed to get latest price for {stock_code}: {e}")

        return results

    # 缓存管理方法
    def clear_cache(self) -> None:
        """清除所有缓存"""
        try:
            self.stock_repo._stock_cache.clear()
            self.kline_repo._cache.clear()
            self.market_repo._market_cache.clear()
            self.logger.info("All caches cleared"); return True
        except Exception as e:
            self.logger.error(f"Failed to clear cache: {e}"); return False

    def get_cache_stats(self) -> Dict[str, int]:
        """获取缓存统计信息"""
        return {
            'stock_cache_size': len(self.stock_repo._stock_cache),
            'kline_cache_size': len(self.kline_repo._cache),
            'market_cache_size': len(self.market_repo._market_cache)
        }
