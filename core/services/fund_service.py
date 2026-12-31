from typing import Optional, Dict, Any, List
import pandas as pd
from .base_service import BaseService, CacheableService, ConfigurableService
from .negative_cache import NegativeCache
from loguru import logger


class FundService(CacheableService, ConfigurableService):
    """
    基金服务
    
    负责基金数据的获取、缓存和管理，包括：
    - 公募基金（股票型、债券型、混合型、货币型等）
    - 私募基金
    - 基金行情数据
    - 基金基本信息查询
    - 基金持仓查询
    """
    
    def __init__(self, config: Optional[Dict[str, Any]] = None, cache_size: int = 100,
                 service_container=None, **kwargs):
        self.service_container = service_container
        
        filtered_kwargs = {k: v for k, v in kwargs.items() if k != 'service_container'}
        CacheableService.__init__(self, cache_size=cache_size, namespace='fund_service', **filtered_kwargs)
        ConfigurableService.__init__(self, config=config, **filtered_kwargs)
        
        self._unified_data_manager = None
        self._fund_list = []
        self._no_data_cache = NegativeCache()
        self._last_query_time = {}
        self.last_error = None
        self.last_list_degraded = False
        
    def _do_initialize(self) -> None:
        try:
            from .unified_data_manager import get_unified_data_manager
            self._unified_data_manager = get_unified_data_manager()
            if self._unified_data_manager:
                logger.info("FundService 初始化成功，连接到 UnifiedDataManager")
            else:
                logger.warning("UnifiedDataManager 不可用，FundService 将使用降级模式")
        except Exception as e:
            logger.warning(f"FundService 初始化失败: {e}")
    
    def _ensure_initialized(self):
        if not self._initialized:
            self.initialize()
    
    def get_fund_list(self, fund_type: Optional[str] = None, 
                     market: str = 'all') -> List[Dict[str, Any]]:
        self._ensure_initialized()
        
        cache_key = f"fund_list_{fund_type}_{market}"
        cached_result = self.get_from_cache(cache_key)
        if cached_result is not None:
            return __import__('copy').deepcopy(cached_result)  # 缓存副本防毒化
        
        try:
            if self._unified_data_manager:
                df = self._unified_data_manager.get_asset_list(asset_type='fund', market=market)
                if df is not None and not df.empty:
                    fund_list = df.to_dict('records')
                    if fund_type:
                        fund_list = [f for f in fund_list if f.get('type') == fund_type]
                    self.last_list_attrs = dict(df.attrs)
                    if fund_list and __import__('core.cache_freshness',fromlist=['attrs_cacheable']).attrs_cacheable(df.attrs):
                        self.set_to_cache(cache_key, fund_list)
                    self._fund_list = fund_list
                    _deg = not __import__('core.cache_freshness',fromlist=['attrs_cacheable']).attrs_cacheable(df.attrs)
                    self.last_error = (df.attrs.get('error') or 'partial_fund_list') if _deg else None
                    self.last_list_degraded = _deg
                    logger.info(f"真实数据路径: 获取基金列表成功, 共 {len(fund_list)} 条")
                    return __import__('copy').deepcopy(fund_list)
                self.last_error = (df.attrs.get('error') if df is not None else None) or 'empty_fund_list'
            else:
                self.last_error = 'udm_unavailable'
            self.last_list_degraded = True
            logger.warning("降级路径: 无法获取真实基金列表")
            return self._get_default_fund_list(fund_type)
        except Exception as e:
            logger.error(f"获取基金列表失败: {e}")
            self.last_error = str(e); self.last_list_degraded = True
            return self._get_default_fund_list(fund_type)
    
    def _get_default_fund_list(self, fund_type: Optional[str] = None) -> List[Dict[str, Any]]:
        logger.warning("降级路径: 返回空基金列表，真实数据源不可用")
        return []
    
    def get_kline_data(self, fund_code: str, period: str = 'D', 
                       count: int = 365) -> pd.DataFrame:
        self._ensure_initialized()
        
        cache_key = f"fund_kline_{fund_code}_{period}_{count}"
        cached_result = self.get_from_cache(cache_key)
        if cached_result is not None:
            cached_result = cached_result.copy()
            try:
                from .unified_data_manager import UnifiedDataManager as _UDM
                _UDM._stamp_kdata_attrs(cached_result, count, period)
            except Exception:
                pass
            return __import__('copy').deepcopy(cached_result)  # 缓存副本防毒化
        
        if f'{fund_code}|{period}|{count}' in self._no_data_cache:
            _e = pd.DataFrame(); _e.attrs.update(error='negative_cached', stale=True)
            return _e
        
        try:
            if self._unified_data_manager:
                df = self._unified_data_manager.get_kline_data(
                    stock_code=fund_code,
                    period=period,
                    count=count,
                    asset_type='fund'
                )
                if df is not None and not df.empty:
                    _deg = bool(df.attrs.get('error') or df.attrs.get('partial') or df.attrs.get('degraded') or df.attrs.get('is_degraded') or df.attrs.get('stale'))
                    if not _deg:
                        self.set_to_cache(cache_key, df)
                    self.last_error = 'degraded_kline' if _deg else None
                    logger.info(f"真实数据路径: 获取基金 {fund_code} K线数据{'降级' if _deg else '成功'}, {len(df)} 条")
                    return df
                else:
                    self.last_error = (df.attrs.get('error') if df is not None else None) or 'empty_kline'
                    self._no_data_cache.add(f'{fund_code}|{period}|{count}', reason=self.last_error)
            
            logger.warning(f"降级路径: 基金 {fund_code} 无真实K线数据")
            _e = self._generate_mock_kline_data(fund_code, period, count)
            _e.attrs.update(error=getattr(self, 'last_error', None) or 'udm_unavailable', stale=True)
            return _e
        except Exception as e:
            logger.error(f"获取基金K线数据失败: {fund_code}, {e}")
            self.last_error = str(e)
            _e = self._generate_mock_kline_data(fund_code, period, count)
            _e.attrs.update(error=str(e), stale=True)
            return _e
    
    def _generate_mock_kline_data(self, fund_code: str, period: str, count: int) -> pd.DataFrame:
        logger.warning(f"降级路径: 基金 {fund_code} 无真实K线数据，返回空DataFrame")
        return pd.DataFrame()
    
    def get_fund_info(self, fund_code: str) -> Optional[Dict[str, Any]]:
        self._ensure_initialized()
        
        cache_key = f"fund_info_{fund_code}"
        cached_result = self.get_from_cache(cache_key)
        if cached_result is not None:
            return __import__('copy').deepcopy(cached_result)  # 缓存副本防毒化
        
        try:
            fund_list = self.get_fund_list()
            for fund in fund_list:
                if fund.get('code') == fund_code:
                    self.set_to_cache(cache_key, fund)
                    return fund
            
            for fund in self._get_default_fund_list(None):
                if fund.get('code') == fund_code:
                    self.set_to_cache(cache_key, fund)
                    return fund
            
            return None
        except Exception as e:
            logger.error(f"获取基金信息失败: {fund_code}, {e}")
            self.last_error = str(e)
            return None
    
    def search_funds(self, keyword: str) -> List[Dict[str, Any]]:
        self._ensure_initialized()
        
        if not keyword:
            return []
        
        keyword = keyword.lower()
        fund_list = self.get_fund_list()
        
        results = [
            fund for fund in fund_list
            if keyword in str(fund.get('name') or '').lower() or keyword in str(fund.get('code') or '').lower()
        ]
        
        return results
    
    def get_fund_nav_history(self, fund_code: str, 
                             start_date: Optional[str] = None,
                             end_date: Optional[str] = None) -> pd.DataFrame:
        self._ensure_initialized()
        
        cache_key = f"fund_nav_{fund_code}_{start_date}_{end_date}"
        cached_result = self.get_from_cache(cache_key)
        if cached_result is not None:
            return __import__('copy').deepcopy(cached_result)  # 缓存副本防毒化
        
        try:
            df = self.get_kline_data(fund_code, period='D', count=365)
            if start_date and not df.empty and 'date' in df.columns \
                    and str(df['date'].iloc[0]) > str(start_date):
                df = df.copy(); df.attrs.update(partial=True, partial_reason='nav_history_truncated_365')
            
            if start_date and not df.empty:
                df = df[df['date'] >= start_date]
            if end_date and not df.empty:
                df = df[df['date'] <= end_date]
            
            if not df.empty and not df.attrs.get('partial') and not df.attrs.get('degraded') and not df.attrs.get('error'):
                self.set_to_cache(cache_key, df)
            elif getattr(self, 'last_error', None):
                df = df.copy(); df.attrs.update(error=self.last_error, stale=True)
            return df
        except Exception as e:
            logger.error(f"获取基金净值历史失败: {fund_code}, {e}")
            self.last_error = str(e)
            _e = pd.DataFrame(); _e.attrs.update(error=str(e), stale=True)
            return _e
    
    def get_fund_holdings(self, fund_code: str, 
                         date: Optional[str] = None) -> List[Dict[str, Any]]:
        self._ensure_initialized()
        
        cache_key = f"fund_holdings_{fund_code}_{date}"
        cached_result = self.get_from_cache(cache_key)
        if cached_result is not None:
            return __import__('copy').deepcopy(cached_result)  # 缓存副本防毒化
        
        try:
            if self._unified_data_manager:
                holdings = self._unified_data_manager.get_fund_holdings(fund_code, date) if hasattr(self._unified_data_manager, 'get_fund_holdings') else None
                if holdings:
                    self.set_to_cache(cache_key, holdings)
                    logger.info(f"真实数据路径: 获取基金 {fund_code} 持仓数据成功")
                    return holdings
            
            self.last_error = 'holdings_unavailable'
            logger.warning(f"降级路径: 基金 {fund_code} 无真实持仓数据")
            return []
        except Exception as e:
            logger.warning(f"降级路径: 获取基金 {fund_code} 持仓数据失败: {e}")
            self.last_error = str(e)
            return []
    
    def calculate_fund_return(self, fund_code: str, 
                             days: int = 30) -> Optional[Dict[str, Any]]:
        self._ensure_initialized()
        
        try:
            df = self.get_kline_data(fund_code, period='D', count=days + 1)
            if df is None or df.empty or len(df) < 2:
                return None
            
            latest = df.iloc[-1]
            oldest = df.iloc[0]
            
            start_price = oldest.get('close', 0)
            end_price = latest.get('close', 0)
            
            if start_price == 0:
                return None
            
            total_return = (end_price - start_price) / start_price * 100
            _span = max(1, len(df) - 1)
            daily_return = total_return / _span
            
            return {
                'stale': bool(df.attrs.get('stale')),
                'as_of': df.attrs.get('as_of'),
                'actual_bars': len(df),
                'fund_code': fund_code,
                'fund_name': self.get_fund_info(fund_code).get('name', fund_code) if self.get_fund_info(fund_code) else fund_code,
                'start_date': oldest.get('date'),
                'end_date': latest.get('date'),
                'start_price': start_price,
                'end_price': end_price,
                'total_return': round(total_return, 2),
                'daily_return': round(daily_return, 4),
                'days': days,
            }
        except Exception as e:
            logger.error(f"计算基金收益失败: {fund_code}, {e}")
            return None
    
    def get_realtime_quote(self, fund_code: str) -> Optional[Dict[str, Any]]:
        self._ensure_initialized()
        
        try:
            kline_df = self.get_kline_data(fund_code, period='D', count=1)
            if kline_df is not None and not kline_df.empty:
                latest = kline_df.iloc[-1]
                _open = latest.get('open'); _close = latest.get('close')
                return {
                    'code': fund_code,
                    'name': self.get_fund_info(fund_code).get('name', fund_code) if self.get_fund_info(fund_code) else fund_code,
                    'net_value': _close,
                    'acc_value': None,  # 累计净值无真实数据源，不以单位净值倍数冒充
                    'pct_change': ((_close - _open) / _open * 100) if _open else None,
                    'bar_date': str(latest.get('date')) if latest.get('date') is not None else None,
                    'is_realtime': False,
                    'stale': bool(kline_df.attrs.get('stale')),
                }
            return None
        except Exception as e:
            logger.error(f"获取基金实时行情失败: {fund_code}, {e}")
            self.last_error = str(e)
            return None
    
    def clear_cache(self, fund_code: Optional[str] = None):
        if fund_code:
            self._no_data_cache.discard(fund_code)
        else:
            self._no_data_cache.clear()
            self._fund_list = []
        super().clear_cache()


_fund_service_instance = None


def get_fund_service() -> FundService:
    global _fund_service_instance
    if _fund_service_instance is None:
        _fund_service_instance = FundService()
    return _fund_service_instance


def reset_fund_service():
    global _fund_service_instance
    if _fund_service_instance:
        _fund_service_instance.clear_cache()
    _fund_service_instance = None
