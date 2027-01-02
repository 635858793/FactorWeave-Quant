from typing import Optional, Dict, Any, List
import pandas as pd
from .base_service import BaseService, CacheableService, ConfigurableService
from .negative_cache import NegativeCache
from loguru import logger


class IndexService(CacheableService, ConfigurableService):
    """
    指数服务
    
    负责指数数据的获取、缓存和管理，包括：
    - A股指数（上证指数、深证成指、创业板指、科创板指等）
    - 港股指数（恒生指数、恒生国企指数等）
    - 美股指数（道琼斯、纳斯达克、标普500等）
    - 指数行情数据
    - 指数成分股查询
    """
    
    def __init__(self, config: Optional[Dict[str, Any]] = None, cache_size: int = 100,
                 service_container=None, **kwargs):
        self.service_container = service_container
        
        filtered_kwargs = {k: v for k, v in kwargs.items() if k != 'service_container'}
        CacheableService.__init__(self, cache_size=cache_size, namespace='index_service', **filtered_kwargs)
        ConfigurableService.__init__(self, config=config, **filtered_kwargs)
        
        self._unified_data_manager = None
        self._index_list = []
        self._no_data_cache = NegativeCache()
        self._last_query_time = {}
        self.last_error = None
        self.last_list_degraded = False
        
    def _do_initialize(self) -> None:
        try:
            from .unified_data_manager import get_unified_data_manager
            self._unified_data_manager = get_unified_data_manager()
            if self._unified_data_manager:
                logger.info("IndexService 初始化成功，连接到 UnifiedDataManager")
            else:
                logger.warning("UnifiedDataManager 不可用，IndexService 将使用降级模式")
        except Exception as e:
            logger.warning(f"IndexService 初始化失败: {e}")
    
    def _ensure_initialized(self):
        if getattr(self,'_disposed',False):
            raise RuntimeError(f'{type(self).__name__}已dispose,普通读取不得隐式复活')
        if not self._initialized:
            self.initialize()
    
    def get_index_list(self, market: Optional[str] = None) -> List[Dict[str, Any]]:
        self._ensure_initialized()
        
        cache_key = "|".join(["index_list_", f"{len(str(market))}:{market}"])  # iter178 结构化键防拼接碰撞
        cached_result = self.get_from_cache(cache_key)
        if cached_result is not None:
            return __import__('copy').deepcopy(cached_result)
        
        try:
            if self._unified_data_manager:
                df = self._unified_data_manager.get_asset_list(asset_type='index', market=market or 'all')
                if df is not None and not df.empty:
                    index_list = df.to_dict('records')
                    self.last_list_attrs = dict(df.attrs)
                    if index_list and __import__('core.cache_freshness',fromlist=['attrs_cacheable']).attrs_cacheable(df.attrs):
                        self.set_to_cache(cache_key, index_list)
                    self._index_list = index_list
                    _deg = not __import__('core.cache_freshness',fromlist=['attrs_cacheable']).attrs_cacheable(df.attrs)
                    self.last_error = (df.attrs.get('error') or 'partial_index_list') if _deg else None
                    self.last_list_degraded = _deg
                    return __import__('copy').deepcopy(index_list)
                self.last_error = (df.attrs.get('error') if df is not None else None) or 'empty_index_list'
            else:
                self.last_error = 'udm_unavailable'
            # 静态目录降级明示,不冒充实时指数列表
            self.last_list_degraded = True
            return self._get_default_index_list(market)
        except Exception as e:
            logger.error(f"获取指数列表失败: {e}")
            self.last_error = str(e); self.last_list_degraded = True
            return self._get_default_index_list(market)
    
    def _get_default_index_list(self, market: Optional[str] = None) -> List[Dict[str, Any]]:
        default_indices = [
            {'code': '000001', 'name': '上证指数', 'market': 'SH'},
            {'code': '399001', 'name': '深证成指', 'market': 'SZ'},
            {'code': '399006', 'name': '创业板指', 'market': 'SZ'},
            {'code': '000688', 'name': '科创板指', 'market': 'SH'},
            {'code': '399300', 'name': '沪深300', 'market': 'SZ'},
            {'code': '000016', 'name': '上证50', 'market': 'SH'},
            {'code': '000905', 'name': '中证500', 'market': 'SH'},
            {'code': '399101', 'name': '中小板指', 'market': 'SZ'},
            {'code': 'HSI', 'name': '恒生指数', 'market': 'HK'},
            {'code': 'HSCCI', 'name': '恒生国企指数', 'market': 'HK'},
            {'code': 'DJI', 'name': '道琼斯工业指数', 'market': 'US'},
            {'code': 'IXIC', 'name': '纳斯达克综合指数', 'market': 'US'},
            {'code': 'SPX', 'name': '标普500', 'market': 'US'},
        ]
        
        if market and str(market).lower() != 'all':
            return [idx for idx in default_indices if idx['market'].upper() == str(market).upper()]
        return default_indices
    
    def get_kline_data(self, index_code: str, period: str = 'D', 
                       count: int = 365) -> pd.DataFrame:
        count = __import__('core.limit_validation',fromlist=['validate_limit']).validate_limit(count, allow_zero=False)  # iter178
        self._ensure_initialized()
        
        cache_key = "|".join(["index_kline_", f"{len(str(index_code))}:{index_code}", f"{len(str(period))}:{period}", f"{len(str(count))}:{count}"])  # iter178 结构化键防拼接碰撞
        cached_result = self.get_from_cache(cache_key)
        if cached_result is not None:
            cached_result = cached_result.copy()
            try:
                from .unified_data_manager import UnifiedDataManager as _UDM
                _UDM._stamp_kdata_attrs(cached_result, count, period)
            except Exception:
                pass
            return cached_result
        
        if cache_key in self._no_data_cache:  # iter220B 负缓存复用结构化键,裸拼接防碰撞
            _e = pd.DataFrame(); _e.attrs.update(error='negative_cached', stale=True)
            return _e
        
        try:
            if self._unified_data_manager:
                df = self._unified_data_manager.get_kline_data(
                    stock_code=index_code,
                    period=period,
                    count=count,
                    asset_type='index'
                )
                if df is not None and not df.empty:
                    if not (df.attrs.get('error') or df.attrs.get('partial') or df.attrs.get('degraded') or df.attrs.get('is_degraded') or df.attrs.get('stale')):
                        self.set_to_cache(cache_key, df)
                    _a=df.attrs
                    self.last_error = None if not (_a.get('partial') or _a.get('degraded') or _a.get('is_degraded') or _a.get('stale')) else 'degraded_kline'
                    return df
                else:
                    self.last_error = (df.attrs.get('error') if df is not None else None) or 'empty_kline'
                    self._no_data_cache.add(cache_key, reason=self.last_error)  # iter220B
            else:
                self.last_error = 'udm_unavailable'
            _e = pd.DataFrame(); _e.attrs.update(error=self.last_error, stale=True)
            return _e
        except Exception as e:
            logger.error(f"获取指数K线数据失败: {index_code}, {e}")
            self.last_error = str(e)
            _e = pd.DataFrame(); _e.attrs.update(error=str(e), stale=True)
            return _e
    
    def get_index_info(self, index_code: str) -> Optional[Dict[str, Any]]:
        self._ensure_initialized()
        
        cache_key = "|".join(["index_info_", f"{len(str(index_code))}:{index_code}"])  # iter178 结构化键防拼接碰撞
        cached_result = self.get_from_cache(cache_key)
        if cached_result is not None:
            return __import__('copy').deepcopy(cached_result)
        
        try:
            index_list = self.get_index_list()
            _cands=[idx for idx in index_list if isinstance(idx,dict) and (idx.get('code') == index_code or idx.get('symbol') == index_code)]
            _markets={str(c.get('market')) for c in _cands if c.get('market')}
            if len(_cands)>1 and len(_markets)>1:
                self.last_error='index_identity_ambiguous'; return None
            for idx in _cands:
                if idx.get('degraded') or idx.get('partial') or idx.get('error'):
                    continue
                self.set_to_cache(cache_key, idx)
                return __import__('copy').deepcopy(idx)
            
            for idx in self._get_default_index_list(None):
                if idx.get('code') == index_code:
                    self.last_list_degraded = True
                    return idx  # 硬编码目录不入info缓存冒充真实
            
            return None
        except Exception as e:
            logger.error(f"获取指数信息失败: {index_code}, {e}")
            self.last_error = str(e)
            return None
    
    def search_indices(self, keyword: str) -> List[Dict[str, Any]]:
        self._ensure_initialized()
        
        if not keyword:
            return []
        
        keyword = keyword.lower()
        index_list = self.get_index_list()
        
        results = [
            idx for idx in index_list
            if keyword in str(idx.get('name') or '').lower() or keyword in str(idx.get('code') or '').lower()
        ]
        
        if not results:
            default_list = self._get_default_index_list(None)
            results = [
                idx for idx in default_list
                if keyword in str(idx.get('name') or '').lower() or keyword in str(idx.get('code') or '').lower()
            ]
        
        return results
    
    def get_index_components(self, index_code: str) -> List[Dict[str, Any]]:
        self._ensure_initialized()
        cache_key = "|".join(["index_components_", f"{len(str(index_code))}:{index_code}"])  # iter178 结构化键防拼接碰撞
        cached_result = self.get_from_cache(cache_key)
        if cached_result is not None:
            return __import__('copy').deepcopy(cached_result)
        # Constituents/weights change at rebalances. A 3-stock hard-coded
        # sample must not be served as the full component list.
        if self._unified_data_manager and hasattr(self._unified_data_manager, 'get_index_components'):
            try:
                components = self._unified_data_manager.get_index_components(index_code)
                if components and isinstance(components,list) and not any(not isinstance(c,dict) or c.get('degraded') or c.get('partial') or c.get('error') or (c.get('index_code') and str(c.get('index_code'))!=str(index_code)) for c in components):
                    self.set_to_cache(cache_key, __import__('copy').deepcopy(components))
                    return __import__('copy').deepcopy(components)
            except Exception as e:
                logger.error(f"获取指数成分股失败: {index_code}, {e}")
                self.last_error = str(e)
                return []
        self.last_error = 'components_unavailable'
        logger.warning(f"指数 {index_code} 成分股无真实数据源，返回空列表")
        return []

    def get_realtime_quote(self, index_code: str) -> Optional[Dict[str, Any]]:
        self._ensure_initialized()
        
        try:
            kline_df = self.get_kline_data(index_code, period='D', count=1)
            if kline_df is not None and not kline_df.empty:
                latest = kline_df.iloc[-1]
                _open = latest.get('open'); _close = latest.get('close')
                import math as _m
                try: _open=float(_open); _close=float(_close)
                except (TypeError,ValueError): return None
                if isinstance(latest.get('open'),bool) or isinstance(latest.get('close'),bool) or not (_m.isfinite(_open) and _m.isfinite(_close)) or _open<=0 or _close<=0:
                    return None
                return {
                    'code': index_code,
                    'name': self.get_index_info(index_code).get('name', index_code) if self.get_index_info(index_code) else index_code,
                    'close': _close,
                    'open': _open,
                    'high': latest.get('high'),
                    'low': latest.get('low'),
                    'volume': latest.get('volume'),
                    'amount': latest.get('amount'),
                    'pct_change': ((_close - _open) / _open * 100) if _open else None,
                    'bar_date': str(latest.get('date')) if latest.get('date') is not None else None,
                    'is_realtime': False,
                    'stale': __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(kline_df.attrs.get('stale')),
                }
            return None
        except Exception as e:
            logger.error(f"获取指数实时行情失败: {index_code}, {e}")
            self.last_error = str(e)
            return None
    
    def clear_cache(self, index_code: Optional[str] = None):
        if index_code:
            self._no_data_cache.discard(
                f"index_kline_|{len(str(index_code))}:{index_code}")  # iter220B 结构化前缀精确清负缓存
        else:
            self._no_data_cache.clear()
            self._index_list = []
        super().clear_cache()


_index_service_instance = None


def get_index_service() -> IndexService:
    global _index_service_instance
    if _index_service_instance is None:
        _index_service_instance = IndexService()
    return _index_service_instance


def reset_index_service():
    global _index_service_instance
    if _index_service_instance:
        _index_service_instance.clear_cache()
    _index_service_instance = None
