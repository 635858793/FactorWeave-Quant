from typing import Optional, Dict, Any, List
import pandas as pd
from .base_service import BaseService, CacheableService, ConfigurableService
from .negative_cache import NegativeCache
from loguru import logger


class BondService(CacheableService, ConfigurableService):
    """
    债券服务
    
    负责债券数据的获取、缓存和管理，包括：
    - 国债（国债期货、国债ETF）
    - 企业债（公司债、可转债）
    - 地方政府债
    - 债券行情数据
    - 债券基本信息查询
    - 债券收益率曲线
    """
    
    def __init__(self, config: Optional[Dict[str, Any]] = None, cache_size: int = 100,
                 service_container=None, **kwargs):
        self.service_container = service_container
        
        filtered_kwargs = {k: v for k, v in kwargs.items() if k != 'service_container'}
        CacheableService.__init__(self, cache_size=cache_size, namespace='bond_service', **filtered_kwargs)
        ConfigurableService.__init__(self, config=config, **filtered_kwargs)
        
        self._unified_data_manager = None
        self._bond_list = []
        self._no_data_cache = NegativeCache()
        self._last_query_time = {}
        self.last_error = None
        self.last_list_degraded = False
        
    def _do_initialize(self) -> None:
        try:
            from .unified_data_manager import get_unified_data_manager
            self._unified_data_manager = get_unified_data_manager()
            if self._unified_data_manager:
                logger.info("BondService 初始化成功，连接到 UnifiedDataManager")
            else:
                logger.warning("UnifiedDataManager 不可用，BondService 将使用降级模式")
        except Exception as e:
            logger.warning(f"BondService 初始化失败: {e}")
    
    def _ensure_initialized(self):
        if getattr(self,'_disposed',False):
            raise RuntimeError(f'{type(self).__name__}已dispose,普通读取不得隐式复活')
        if not self._initialized:
            self.initialize()
    
    def get_bond_list(self, bond_type: Optional[str] = None,
                     market: str = 'all') -> List[Dict[str, Any]]:
        self._ensure_initialized()
        
        cache_key = "|".join(["bond_list_", f"{len(str(bond_type))}:{bond_type}", f"{len(str(market))}:{market}"])  # iter178 结构化键防拼接碰撞
        cached_result = self.get_from_cache(cache_key)
        if cached_result is not None:
            return __import__('copy').deepcopy(cached_result)  # 缓存副本防毒化
        
        try:
            if self._unified_data_manager:
                df = self._unified_data_manager.get_asset_list(asset_type='bond', market=market)
                if df is not None and not df.empty:
                    bond_list = df.to_dict('records')
                    if bond_type:
                        bond_list = [b for b in bond_list if b.get('type') == bond_type]
                    self.last_list_attrs = dict(df.attrs)
                    if bond_list and __import__('core.cache_freshness',fromlist=['attrs_cacheable']).attrs_cacheable(df.attrs):
                        self.set_to_cache(cache_key, bond_list)
                    self._bond_list = bond_list
                    from core.bool_parsing import strict_bool as _sb_deg
                    _deg = _sb_deg(df.attrs.get('partial')) or _sb_deg(df.attrs.get('degraded')) or bool(df.attrs.get('error'))
                    # partial/degraded透传:残缺列表不冒充完整(过滤后非空/为空同理)
                    self.last_error = (df.attrs.get('error') or 'partial_bond_list') if _deg else None
                    self.last_list_degraded = _deg
                    return __import__('copy').deepcopy(bond_list)
                self.last_error = (df.attrs.get('error') if df is not None else None) or 'empty_bond_list'
            else:
                self.last_error = 'udm_unavailable'
            self.last_list_degraded = True
            return self._get_default_bond_list(bond_type)
        except Exception as e:
            logger.error(f"获取债券列表失败: {e}")
            self.last_error = str(e); self.last_list_degraded = True
            return self._get_default_bond_list(bond_type)
    
    def _get_default_bond_list(self, bond_type: Optional[str] = None) -> List[Dict[str, Any]]:
        # No hard-coded prices/yields: without a real data source the honest
        # answer is an empty list, not stale invented quotes.
        logger.warning("债券数据源不可用，返回空列表（不使用硬编码价格/收益率）")
        return []

    def get_kline_data(self, bond_code: str, period: str = 'D',
                       count: int = 365) -> pd.DataFrame:
        count = __import__('core.limit_validation',fromlist=['validate_limit']).validate_limit(count, allow_zero=False)  # iter178
        self._ensure_initialized()
        
        cache_key = "|".join(["bond_kline_", f"{len(str(bond_code))}:{bond_code}", f"{len(str(period))}:{period}", f"{len(str(count))}:{count}"])  # iter178 结构化键防拼接碰撞
        cached_result = self.get_from_cache(cache_key)
        if cached_result is not None:
            cached_result = cached_result.copy()
            try:
                from .unified_data_manager import UnifiedDataManager as _UDM
                _UDM._stamp_kdata_attrs(cached_result, count, period)
            except Exception:
                pass
            return __import__('copy').deepcopy(cached_result)  # 缓存副本防毒化
        
        if cache_key in self._no_data_cache:  # iter220B 负缓存复用结构化键,裸拼接防碰撞
            _e = pd.DataFrame(); _e.attrs.update(error='negative_cached', stale=True)
            return _e
        
        try:
            if self._unified_data_manager:
                df = self._unified_data_manager.get_kline_data(
                    stock_code=bond_code,
                    period=period,
                    count=count,
                    asset_type='bond'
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
            
            _e = self._generate_mock_kline_data(bond_code, period, count)
            _e.attrs.update(error=getattr(self, 'last_error', None) or 'udm_unavailable', stale=True)
            return _e
        except Exception as e:
            logger.error(f"获取债券K线数据失败: {bond_code}, {e}")
            self.last_error = str(e)
            _e = self._generate_mock_kline_data(bond_code, period, count)
            _e.attrs.update(error=str(e), stale=True)
            return _e
    
    def _generate_mock_kline_data(self, bond_code: str, period: str, count: int) -> pd.DataFrame:
        logger.warning(f"债券K线数据不可用({bond_code})，返回空DataFrame。请配置数据源以获取真实数据。")
        return pd.DataFrame(columns=['date', 'open', 'high', 'low', 'close', 'volume', 'amount'])
    
    def get_bond_info(self, bond_code: str) -> Optional[Dict[str, Any]]:
        self._ensure_initialized()
        
        cache_key = "|".join(["bond_info_", f"{len(str(bond_code))}:{bond_code}"])  # iter178 结构化键防拼接碰撞
        cached_result = self.get_from_cache(cache_key)
        if cached_result is not None:
            return __import__('copy').deepcopy(cached_result)  # 缓存副本防毒化
        
        try:
            bond_list = self.get_bond_list()
            for bond in bond_list:
                if bond.get('code') == bond_code:
                    self.set_to_cache(cache_key, __import__('copy').deepcopy(bond))
                    return __import__('copy').deepcopy(bond)
            
            for bond in self._get_default_bond_list(None):
                if bond.get('code') == bond_code:
                    self.set_to_cache(cache_key, __import__('copy').deepcopy(bond))
                    return __import__('copy').deepcopy(bond)
            
            return None
        except Exception as e:
            logger.error(f"获取债券信息失败: {bond_code}, {e}")
            self.last_error = str(e)
            return None
    
    def search_bonds(self, keyword: str) -> List[Dict[str, Any]]:
        self._ensure_initialized()
        
        if not keyword:
            return []
        
        keyword = keyword.lower()
        bond_list = self.get_bond_list()
        
        results = [
            bond for bond in bond_list
            if keyword in str(bond.get('name') or '').lower() or keyword in str(bond.get('code') or '').lower()
        ]
        
        if not results:
            default_list = self._get_default_bond_list(None)
            results = [
                bond for bond in default_list
                if keyword in str(bond.get('name') or '').lower() or keyword in str(bond.get('code') or '').lower()
            ]
        
        return results
    
    def get_yield_curve(self, bond_type: Optional[str] = None) -> pd.DataFrame:
        self._ensure_initialized()
        
        cache_key = "|".join(["yield_curve_", f"{len(str(bond_type))}:{bond_type}"])  # iter178 结构化键防拼接碰撞
        cached_result = self.get_from_cache(cache_key)
        if cached_result is not None:
            return __import__('copy').deepcopy(cached_result)  # 缓存副本防毒化
        
        try:
            bonds = self.get_bond_list(bond_type=bond_type)
            if not bonds:
                bonds = self._get_default_bond_list(bond_type)
            
            _list_degraded = bool(getattr(self, 'last_list_degraded', False))
            yield_data = []
            for bond in bonds:
                _y, _m = bond.get('yield'), bond.get('maturity')
                if _y is not None and _m is not None \
                        and bond.get('code') and bond.get('name') \
                        and isinstance(_y, (int, float)) and not isinstance(_y, bool) and _y == _y and abs(_y) != float('inf') \
                        and isinstance(_m, (int, float)) and not isinstance(_m, bool) and _m == _m and abs(_m) != float('inf'):
                    yield_data.append({
                        'maturity': bond['maturity'],
                        'yield': bond['yield'],
                        'bond_code': bond['code'],
                        'bond_name': bond['name'],
                        'bond_type': bond.get('type', '未知'),
                    })
            
            df = pd.DataFrame(yield_data)
            if not df.empty:
                df = df.sort_values('maturity')
                if _list_degraded:
                    df.attrs.update(partial=True, degraded=True)  # 局部变量判定,不靠共享last_error并发串扰
                else:
                    self.set_to_cache(cache_key, df)
            elif getattr(self, 'last_error', None):
                df.attrs.update(error=self.last_error, stale=True)
            return df
        except Exception as e:
            logger.error(f"获取收益率曲线失败: {e}")
            self.last_error = str(e)
            _e = pd.DataFrame(); _e.attrs.update(error=str(e), stale=True)
            return _e
    
    def calculate_bond_duration(self, bond_code: str,
                               yield_to_maturity: Optional[float] = None) -> Optional[Dict[str, Any]]:
        self._ensure_initialized()
        # Duration needs coupon schedule/cash-flow dates; bond_info only has
        # maturity/yield snapshots, so any number here would be fabricated.
        logger.warning(f"债券 {bond_code} 缺少票息现金流日程，无法真实计算久期")
        return None

    def get_bond_conversion_price(self, convertible_code: str) -> Optional[Dict[str, Any]]:
        self._ensure_initialized()
        # Conversion terms change with corporate actions; no live source is
        # wired here, so do not serve a stale hard-coded map.
        logger.warning(f"可转债 {convertible_code} 转股条款无真实数据源，返回 None")
        return None

    def get_realtime_quote(self, bond_code: str) -> Optional[Dict[str, Any]]:
        self._ensure_initialized()
        
        try:
            kline_df = self.get_kline_data(bond_code, period='D', count=1)
            if kline_df is not None and not kline_df.empty:
                latest = kline_df.iloc[-1]
                bond_info = self.get_bond_info(bond_code)
                _open = latest.get('open'); _close = latest.get('close')
                import math as _math
                if not (isinstance(_close, (int, float)) and not isinstance(_close, bool)
                        and _math.isfinite(float(_close)) and float(_close) > 0):
                    self.last_error = 'non_finite_bond_price'
                    return None
                if not (isinstance(_open, (int, float)) and not isinstance(_open, bool)
                        and _math.isfinite(float(_open)) and float(_open) > 0):
                    _open = None
                return {
                    'code': bond_code,
                    'name': bond_info.get('name', bond_code) if bond_info else bond_code,
                    'price': _close,
                    'yield': bond_info.get('yield') if bond_info else None,
                    # iter178: open冒充昨收口径明示;量额坏值置None不透传
                    'pct_change': ((_close - _open) / _open * 100) if _open else None,
                    'pct_change_basis': 'open_not_pre_close',
                    'volume': latest.get('volume') if isinstance(latest.get('volume'),(int,float)) and not isinstance(latest.get('volume'),bool) and _math.isfinite(float(latest.get('volume'))) and float(latest.get('volume'))>=0 else None,
                    'amount': latest.get('amount') if isinstance(latest.get('amount'),(int,float)) and not isinstance(latest.get('amount'),bool) and _math.isfinite(float(latest.get('amount'))) and float(latest.get('amount'))>=0 else None,
                    # 日线收盘冒充实时须明示bar日期/陈旧
                    'bar_date': str(latest.get('date')) if latest.get('date') is not None else None,
                    'is_realtime': False,
                    'stale': __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(kline_df.attrs.get('stale')),
                }
            return None
        except Exception as e:
            logger.error(f"获取债券实时行情失败: {bond_code}, {e}")
            self.last_error = str(e)
            return None
    
    def calculate_bond_return(self, bond_code: str,
                            days: int = 30) -> Optional[Dict[str, Any]]:
        if isinstance(days,bool) or not isinstance(days,int) or days<=0 or days>3650:
            self.last_error='invalid_days'; return None  # iter178
        self._ensure_initialized()
        
        try:
            df = self.get_kline_data(bond_code, period='D', count=days + 1)
            if df is None or df.empty or len(df) < 2:
                return None
            
            latest = df.iloc[-1]
            oldest = df.iloc[0]
            
            start_price = oldest.get('close', 0)
            end_price = latest.get('close', 0)
            import math as _math
            if not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                       and _math.isfinite(float(v)) and float(v) > 0
                       for v in (start_price, end_price)):
                return None  # NaN/Inf价格不产出NaN收益冒充成功
            
            total_return = (end_price - start_price) / start_price * 100
            bond_info = self.get_bond_info(bond_code)
            
            return {
                'stale': __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(df.attrs.get('stale')),
                'as_of': df.attrs.get('as_of'),
                'bond_code': bond_code,
                'bond_name': bond_info.get('name', bond_code) if bond_info else bond_code,
                'start_date': oldest.get('date'),
                'end_date': latest.get('date'),
                'start_price': start_price,
                'end_price': end_price,
                'total_return': round(total_return, 2),
                'annual_yield': bond_info.get('yield') if bond_info else None,
                'days': days,
            }
        except Exception as e:
            logger.error(f"计算债券收益失败: {bond_code}, {e}")
            return None
    
    def clear_cache(self, bond_code: Optional[str] = None):
        if bond_code is not None and (not isinstance(bond_code,str) or not bond_code.strip()):
            raise ValueError('bond_code须非空字符串或None(全清)')
        if bond_code is not None:
            self._no_data_cache.discard(
                f"bond_kline_|{len(str(bond_code))}:{bond_code}")  # iter220B 结构化前缀精确清负缓存
            # iter169: 正缓存同 fund/index 整命名空间清, 不假清后返旧K线
        else:
            self._no_data_cache.clear()
        self._bond_list = []
        super().clear_cache()


_bond_service_instance = None


def get_bond_service() -> BondService:
    global _bond_service_instance
    if _bond_service_instance is None:
        _bond_service_instance = BondService()
    return _bond_service_instance


def reset_bond_service():
    global _bond_service_instance
    if _bond_service_instance:
        _bond_service_instance.clear_cache()
    _bond_service_instance = None
