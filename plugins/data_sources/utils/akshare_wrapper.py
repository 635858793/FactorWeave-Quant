"""
AKShare请求包装器

为AKShare添加反爬虫功能，包括：
- 自定义请求头
- 随机延迟
- 请求频率控制
"""

import time
import random
from typing import Any, Callable
from functools import wraps
from loguru import logger

try:
    import akshare as ak
    import requests
    AKSHARE_AVAILABLE = True
except ImportError:
    AKSHARE_AVAILABLE = False
    logger.warning("AKShare或requests未安装，包装器功能不可用")

from .retry_helper import get_random_headers, apply_anti_crawler_delay


class AKShareWrapper:
    """
    AKShare包装器 - 添加反爬虫功能
    
    使用方式:
        wrapper = AKShareWrapper()
        df = wrapper.stock_zh_a_hist(symbol="000001", period="daily")
    """
    
    def __init__(
        self, 
        enable_anti_crawler: bool = True,
        min_delay: float = 0.5,
        max_delay: float = 2.0,
        use_random_headers: bool = True
    ):
        """
        初始化包装器
        
        Args:
            enable_anti_crawler: 是否启用反爬虫功能
            min_delay: 最小请求间隔（秒）
            max_delay: 最大请求间隔（秒）
            use_random_headers: 是否使用随机请求头
        """
        if not AKSHARE_AVAILABLE:
            raise ImportError("AKShare未安装，无法使用包装器")
        import math as _m
        from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
        for _lbl, _v in (('enable_anti_crawler', enable_anti_crawler),
                         ('use_random_headers', use_random_headers)):
            if not _ivb(_v):
                raise ValueError(f'{_lbl}歧义: {_v!r}')
        for _lbl, _v in (('min_delay', min_delay), ('max_delay', max_delay)):
            if isinstance(_v, bool) or not isinstance(_v, (int, float)) or not _m.isfinite(_v) or not (0 <= _v <= 60):
                raise ValueError(f'{_lbl}须有限0..60: {_v!r}')
        if max_delay < min_delay:
            raise ValueError('max_delay<min_delay')
        self.enable_anti_crawler = _sb(enable_anti_crawler)
        self.min_delay = float(min_delay)
        self.max_delay = float(max_delay)
        self.use_random_headers = _sb(use_random_headers)
        self.last_request_time = 0
        
        # 配置requests会话（如果可能）
        if self.use_random_headers:
            self._setup_requests_session()
        
        logger.info(f"AKShareWrapper初始化 (反爬虫: {enable_anti_crawler}, 随机头: {use_random_headers})")
    
    def _setup_requests_session(self):
        """设置requests会话的默认请求头"""
        try:
            # 尝试修改requests的默认会话
            session = requests.Session()
            session.headers.update(get_random_headers())
            
            # 尝试将这个会话注入到akshare中（如果可能）
            # 注意：这可能不适用于所有版本的akshare
            if hasattr(ak, '_session'):
                ak._session = session
            
            logger.debug("已设置requests会话的自定义请求头")
        except Exception as e:
            logger.warning(f"设置requests会话失败: {e}")
    
    def _apply_rate_limit(self):
        """应用请求频率限制"""
        if not self.enable_anti_crawler:
            return
        
        # 计算距离上次请求的时间
        elapsed = time.time() - self.last_request_time
        min_interval = self.min_delay
        
        if elapsed < min_interval:
            wait_time = max(0.0, min(min_interval, min_interval - elapsed)) + random.uniform(0, max(0.0, self.max_delay - self.min_delay))
            logger.debug(f"频率限制: 等待{wait_time:.2f}秒")
            time.sleep(wait_time)
        
        self.last_request_time = time.time()
    
    def __getattr__(self, name: str) -> Callable:
        """
        动态代理AKShare的所有方法
        
        Args:
            name: AKShare函数名
        
        Returns:
            包装后的函数
        """
        _ALIASES = {
            'stock_zh_a_hist': 'stock_zh_a_hist_em',
            'stock_sector_fund_flow_rank': 'stock_fund_flow_sector_rank_em',
            'stock_sector_fund_flow_summary': 'stock_fund_flow_sector_summary_em',
        }
        if not hasattr(ak, name) and name in _ALIASES:
            name = _ALIASES[name]
        if not hasattr(ak, name):
            raise AttributeError(f"AKShare没有属性或方法: {name}")
        
        original_func = getattr(ak, name)
        
        @wraps(original_func)
        def wrapper(*args, **kwargs):
            # 应用频率限制（已包含反爬虫延迟逻辑，无需重复调用）
            self._apply_rate_limit()
            
            # 调用原始函数
            try:
                result = original_func(*args, **kwargs)
                return result
            except Exception as e:
                logger.warning(f"AKShare {name} 调用失败: {e}")
                raise
        
        return wrapper


_AK_PATCH_TOKEN = object()
_AK_PATCHED = {}


def patch_akshare_headers():
    """全局修补AKShare请求头:幂等(重复调用不叠层),headers复制补缺
    不覆盖调用方头,None归一,非mapping报错。"""
    if not AKSHARE_AVAILABLE:
        logger.warning("AKShare未安装，无法应用补丁")
        return False
    try:
        import requests
        if (_AK_PATCHED and requests.get is _AK_PATCHED.get('get')
                and requests.post is _AK_PATCHED.get('post')):
            return True
        original_get = requests.get
        original_post = requests.post

        def _merge_headers(kwargs):
            kwargs.setdefault('allow_redirects', False)  # 默认禁跟随3xx
            _h = kwargs.get('headers')
            if _h is None:
                kwargs['headers'] = get_random_headers()
            elif hasattr(_h, 'items'):
                _merged = dict(_h.items())
                _have = {str(k).lower() for k in _merged}
                for _k, _v in get_random_headers().items():
                    if _k.lower() not in _have:
                        _merged[_k] = _v
                kwargs['headers'] = _merged
            else:
                raise TypeError(f'headers须mapping或None: {type(_h).__name__}')
            return kwargs

        def patched_get(*args, **kwargs):
            return original_get(*args, **_merge_headers(kwargs))

        def patched_post(*args, **kwargs):
            return original_post(*args, **_merge_headers(kwargs))

        patched_get._xiami_ak_patch_token = _AK_PATCH_TOKEN
        patched_post._xiami_ak_patch_token = _AK_PATCH_TOKEN
        requests.get = patched_get
        requests.post = patched_post
        _AK_PATCHED.update(get=patched_get, post=patched_post,
                           orig_get=original_get, orig_post=original_post)
        logger.info("已为AKShare应用反爬虫请求头补丁")
        return True
    except Exception as e:
        logger.error(f"应用AKShare补丁失败: {e}")
        return False


# 自动应用补丁（可选）
# 如果需要全局生效，取消下面的注释
# if AKSHARE_AVAILABLE:
#     patch_akshare_headers()

