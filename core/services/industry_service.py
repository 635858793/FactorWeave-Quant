from loguru import logger
"""
行业服务

提供行业数据的统一访问接口
"""

from typing import List, Dict, Any, Optional, Set
import copy as _copy
import time
from datetime import datetime
from .base_service import CacheableService, ConfigurableService
from ..events import DataUpdateEvent
from ..industry_manager import IndustryManager

# 直接导入管理器工厂以避免动态导入问题
try:
    from utils.manager_factory import get_industry_manager
    IMPORT_SUCCESS = True
except ImportError as e:
    logger.warning(f"无法导入 get_industry_manager: {e}")
    get_industry_manager = None
    IMPORT_SUCCESS = False


class IndustryService(CacheableService, ConfigurableService):
    """行业数据服务"""

    def __init__(self, service_container=None, event_bus=None,
                 cache_size: int = 1000, config: Dict[str, Any] = None, **kwargs):
        """
        初始化行业服务

        Args:
            service_container: 服务容器
            event_bus: 事件总线
            cache_size: 缓存大小
            config: 配置信息
        """
        logger.info("Initializing IndustryService...")

        # 分别初始化父类
        CacheableService.__init__(self, cache_size=cache_size, namespace='industry_service', **kwargs)
        ConfigurableService.__init__(self, config=config, **kwargs)

        self._industry_manager = None
        self._industries_cache = {}
        self._last_update_time = None
        self.last_query_error = None  # 查询失败标记, 与真空结果区分
        self.last_partial = False
        self.last_truncated_count = 0

    def _do_initialize(self) -> None:
        """初始化行业服务。真管理器不可用时保持 None，查询返回空并报错，
        绝不编造行业/成分股数据冒充真实数据。"""
        self._manager_error = None
        try:
            if not IMPORT_SUCCESS or get_industry_manager is None:
                self._mark_manager_unavailable("get_industry_manager 导入失败")
                return
            self._industry_manager = self._get_industry_manager_with_retry()
            if self._industry_manager is None:
                self._mark_manager_unavailable("无法获取真实行业管理器")
                return
            logger.info("Industry service initialized with real manager")
        except Exception as e:
            self._mark_manager_unavailable(f"行业服务初始化失败: {e}")

    def _mark_manager_unavailable(self, reason: str) -> None:
        self._industry_manager = None
        self._manager_error = reason
        logger.error(f"行业数据不可用: {reason}（返回空数据，不使用演示/假数据）")

    def _get_industry_manager_with_retry(self, max_retries: int = 3, retry_delay: float = 1.0) -> 'IndustryManager':
        """带重试机制的行业管理器获取"""
        last_error = None
        for attempt in range(max_retries):
            try:
                manager = get_industry_manager()
                if self._validate_manager_basic_function(manager):
                    return manager
                last_error = "Manager validation failed"
            except Exception as e:
                last_error = str(e)
                logger.warning(f"Failed to get industry manager on attempt {attempt + 1}: {e}")
                if attempt < max_retries - 1:
                    time.sleep(retry_delay)
                    retry_delay *= 1.5
        logger.error(f"Failed to get industry manager after {max_retries} attempts. Last error: {last_error}")
        return None

    def _validate_manager_basic_function(self, manager) -> bool:
        """验证管理器基本功能（只验接口存在，不触发更新等副作用）"""
        if getattr(manager, 'is_available', True) is False:
            logger.error("行业管理器为不可用占位，拒绝当作真实管理器")
            return False
        required_methods = ['get_industry_list', 'get_industry_stocks', 'update_industry_data']
        for method in required_methods:
            if not hasattr(manager, method):
                logger.warning(f"Industry manager missing required method: {method}")
                return False
        return True

    def get_industry_list(self, source: str = "eastmoney") -> List[Dict[str, Any]]:
        """
        获取行业列表

        Args:
            source: 数据源

        Returns:
            行业列表
        """
        self._ensure_initialized()

        cache_key = f"industry_list:{len(str(source))}:{source}"
        cached_result = self.get_from_cache(cache_key)
        if cached_result is not None:
            self.last_query_error = None
            self.last_partial = False
            return _copy.deepcopy(cached_result)

        try:
            if self._industry_manager:
                industries = self._industry_manager.get_industry_list(source)

                if industries:  # 空结果不入缓存, 防负缓存毒化;存副本防活引用
                    self.put_to_cache(cache_key, _copy.deepcopy(industries))
                self.last_query_error = getattr(self._industry_manager,'last_fetch_error',None) or (None if industries else 'empty_result')

                # 发布数据更新事件
                event = DataUpdateEvent(
                    data_type="industry_list",
                    update_info={
                        'source': source,
                        'count': len(industries) if industries else 0
                    }
                )
                try:
                    self.event_bus.publish(event)
                except Exception as _pe:
                    logger.warning(f"行业事件发布失败不影响取数结果: {_pe}")
                return _copy.deepcopy(industries) if industries else []
            else:
                logger.error(f"行业管理器不可用: {getattr(self, '_manager_error', None)}")
                self.last_query_error = f"manager_unavailable:{getattr(self, '_manager_error', None)}"
                return []

        except Exception as e:
            logger.error(f"Failed to get industry list from {source}: {e}")
            self.last_query_error = str(e)
            return []

    def get_industry_stocks(self, industry_code: str, source: str = "eastmoney") -> List[Dict[str, Any]]:
        """
        获取行业股票

        Args:
            industry_code: 行业代码
            source: 数据源

        Returns:
            行业股票列表
        """
        self._ensure_initialized()

        cache_key = f"industry_stocks:{len(str(industry_code))}:{industry_code}:{len(str(source))}:{source}"
        cached_result = self.get_from_cache(cache_key)
        if cached_result is not None:
            self.last_query_error = None
            self.last_partial = False
            return _copy.deepcopy(cached_result)

        try:
            if self._industry_manager:
                stocks = self._industry_manager.get_industry_stocks(
                    industry_code, source)

                if stocks:
                    self.put_to_cache(cache_key, _copy.deepcopy(stocks))
                self.last_query_error = getattr(self._industry_manager,'last_fetch_error',None) or (None if stocks else 'empty_result')

                return _copy.deepcopy(stocks) if stocks else []
            else:
                logger.error(f"行业管理器不可用: {getattr(self, '_manager_error', None)}")
                self.last_query_error = f"manager_unavailable:{getattr(self, '_manager_error', None)}"
                return []

        except Exception as e:
            logger.error(
                f"Failed to get industry stocks for {industry_code} from {source}: {e}")
            self.last_query_error = str(e)
            return []

    def get_industry_stocks_batch(self, industry_codes: List[str], source: str = "eastmoney") -> Dict[str, List[Dict[str, Any]]]:
        """
        批量获取行业股票（优化版 - 一次性遍历所有股票）

        Args:
            industry_codes: 行业代码列表
            source: 数据源

        Returns:
            Dict[industry_code, List[stock_info]]: 行业股票字典
        """
        self._ensure_initialized()

        if isinstance(industry_codes,(str,bytes)) or not isinstance(industry_codes,(list,tuple)):
            self.last_query_error='industry_codes须列表'
            self.last_partial=True; return {}
        if any(not isinstance(c, str) or not c.strip() for c in industry_codes):
            self.last_query_error='industry_codes须非空字符串列表'
            self.last_partial=True; return {}
        _all_codes=list(dict.fromkeys(str(c).strip() for c in industry_codes))
        # 截断披露(iter222B):此前 [:512] 静默丢弃且 last_partial 不置
        _truncated=_all_codes[512:]
        industry_codes=_all_codes[:512]
        self.last_truncated_count=len(_truncated)
        result = {}
        uncached_industries = []
        for industry_code in industry_codes:
            cache_key = f"industry_stocks:{len(str(industry_code))}:{industry_code}:{len(str(source))}:{source}"
            cached_result = self.get_from_cache(cache_key)
            if cached_result is not None:
                result[industry_code] = _copy.deepcopy(cached_result)
            else:
                uncached_industries.append(industry_code)

        if not uncached_industries:
            self.last_partial=bool(_truncated)
            self.last_query_error=(f'partial_truncated:{len(_truncated)}'
                                   if _truncated else None)
            return result

        try:
            if self._industry_manager:
                # 批量获取未缓存的行业股票
                batch_result = self._industry_manager.get_industry_stocks_batch(
                    uncached_industries, source)

                if not isinstance(batch_result, dict):
                    raise ValueError('行业批量结果须 dict')
                # 只收请求内行业,管理器多返的串号行业不入结果/缓存
                _extra=[c for c in batch_result if c not in uncached_industries]
                for industry_code in uncached_industries:
                    stocks = batch_result.get(industry_code)
                    if stocks:
                        cache_key = f"industry_stocks:{len(str(industry_code))}:{industry_code}:{len(str(source))}:{source}"
                        self.put_to_cache(cache_key, _copy.deepcopy(stocks))
                        result[industry_code] = _copy.deepcopy(stocks)
                _missing = [c for c in uncached_industries if not batch_result.get(c)]
                for _c in _missing:
                    result.setdefault(_c, [])
                self.last_partial = bool(_missing or _truncated or _extra)
                _parts=[]
                if _missing: _parts.append(f'partial_missing:{_missing}')
                if _truncated: _parts.append(f'partial_truncated:{len(_truncated)}')
                if _extra: _parts.append(f'partial_extra_dropped:{_extra}')
                self.last_query_error = getattr(self._industry_manager,'last_fetch_error',None) or (';'.join(_parts) if _parts else None)
                return result
            else:
                logger.error(f"行业管理器不可用: {getattr(self, '_manager_error', None)}")
                self.last_query_error = f"manager_unavailable:{getattr(self, '_manager_error', None)}"
                self.last_partial=True
                return {industry_code: [] for industry_code in industry_codes}

        except Exception as e:
            logger.error(
                f"Failed to get industry stocks batch from {source}: {e}")
            self.last_query_error = str(e)
            self.last_partial=True
            return {industry_code: [] for industry_code in industry_codes}

    def update_industry_data(self, source: str = "eastmoney") -> bool:
        """
        更新行业数据

        Args:
            source: 数据源

        Returns:
            是否更新成功
        """
        self._ensure_initialized()

        if source != 'eastmoney':
            self.last_query_error=f'unsupported_source:{source}'
            return False
        try:
            if self._industry_manager:
                from core.bool_parsing import receipt_ok as _rok
                success = _rok(self._industry_manager.update_industry_data(force=False))

                if success:
                    # 清除缓存
                    self.clear_cache()

                    # 发布数据更新事件
                    event = DataUpdateEvent(
                        data_type="industry_data_update",
                        update_info={
                            'source': source,
                            'success': True
                        }
                    )
                    try:
                        self.event_bus.publish(event)
                    except Exception as _pe:
                        logger.warning(f"行业更新事件发布失败不影响更新结果: {_pe}")
                    logger.info(
                        f"Industry data updated successfully from {source}")

                if not success:
                    self.last_query_error = getattr(self._industry_manager,'last_fetch_error',None) or 'update_failed'
                return success
            else:
                logger.error(f"行业管理器不可用: {getattr(self, '_manager_error', None)}")
                self.last_query_error = f"manager_unavailable:{getattr(self, '_manager_error', None)}"
                return False

        except Exception as e:
            logger.error(f"Failed to update industry data from {source}: {e}")
            self.last_query_error = str(e)
            return False

    def get_supported_sources(self) -> List[str]:
        """
        获取支持的数据源

        Returns:
            支持的数据源列表
        """
        self._ensure_initialized()

        try:
            if self._industry_manager:
                return _copy.deepcopy(self._industry_manager.get_supported_sources())
            logger.error(f"行业管理器不可用，无法获取支持数据源: {getattr(self, '_manager_error', None)}")
            return []

        except Exception as e:
            logger.error(f"Failed to get supported sources: {e}")
            self.last_query_error = str(e)
            return []

    def search_industries(self, keyword: str) -> List[Dict[str, Any]]:
        """
        搜索行业

        Args:
            keyword: 搜索关键词

        Returns:
            匹配的行业列表
        """
        self._ensure_initialized()

        try:
            # 获取所有行业
            all_industries = self.get_industry_list()

            # 过滤匹配的行业
            matched_industries = []
            keyword_lower = keyword.lower()

            for industry in all_industries:
                if (keyword_lower in industry.get('name', '').lower() or
                        keyword_lower in industry.get('code', '').lower()):
                    matched_industries.append(_copy.deepcopy(industry))

            return matched_industries

        except Exception as e:
            logger.error(
                f"Failed to search industries with keyword '{keyword}': {e}")
            self.last_query_error = str(e)
            return []

    def get_industry_info(self, industry_code: str, source: str = "eastmoney") -> Optional[Dict[str, Any]]:
        """
        获取行业信息

        Args:
            industry_code: 行业代码
            source: 数据源

        Returns:
            行业信息
        """
        self._ensure_initialized()

        try:
            industries = self.get_industry_list(source)

            for industry in industries:
                if industry.get('code') == industry_code:
                    return _copy.deepcopy(industry)

            return None

        except Exception as e:
            logger.error(
                f"Failed to get industry info for {industry_code}: {e}")
            self.last_query_error = str(e)
            return None

    def refresh_data(self) -> bool:
        """
        刷新数据

        Returns:
            是否刷新成功
        """
        try:
            # 先更新:失败不清缓存(保留旧数据),成功时update内已清缓存+发事件
            from core.bool_parsing import receipt_ok as _rok
            success = _rok(self.update_industry_data())

            if success:
                logger.info("Industry data refreshed successfully")
            else:
                logger.warning("Failed to refresh industry data")

            return success

        except Exception as e:
            logger.error(f"Failed to refresh industry data: {e}")
            self.last_query_error = str(e)
            return False

    def _do_dispose(self) -> None:
        """释放资源"""
        try:
            if self._industry_manager and hasattr(self._industry_manager, 'dispose'):
                self._industry_manager.dispose()

            self._industry_manager = None
            self._industries_cache.clear()

            logger.info("Industry service disposed")

        except Exception as e:
            logger.error(f"Error disposing industry service: {e}")
            raise  # 释放失败上抛,基类不置终态可重试

    def clear_cache(self, cache_type: str = 'all') -> None:
        """
        清除缓存

        Args:
            cache_type: 缓存类型 ('all', 'industry_list', 'industry_stocks')
        """
        if cache_type == 'all':
            super().clear_cache()
        else:
            super().clear_cache()
            logger.debug(f"Cleared {cache_type} cache")
