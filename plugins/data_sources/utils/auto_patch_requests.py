"""
自动为所有HTTP请求添加反爬虫功能

在插件加载时自动应用，无需修改每个插件
"""

import functools
from loguru import logger

try:
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
    REQUESTS_AVAILABLE = True
except ImportError:
    REQUESTS_AVAILABLE = False
    logger.warning("requests库未安装")

from .retry_helper import (
    get_random_headers, get_conservative_headers, get_minimal_anti_crawler_headers,
    get_ultra_conservative_headers, is_connection_error
)


# 标记是否已应用补丁
_PATCH_APPLIED = False
_ORIGINALS = {}
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_ALL_METHODS = _IDEMPOTENT_METHODS | {"POST", "PUT", "DELETE", "PATCH", "TRACE", "CONNECT"}

# 全局Session对象（带连接池和重试策略）
_GLOBAL_SESSION = None
_PATCHED_FUNCS = {}
_PATCH_TOKEN = object()


def _validated_config():
    """配置白名单+数值域校验:未知键/timeout='false'等拒绝,不直通。"""
    import math as _m
    _allowed = {'enable_connection_pool', 'pool_connections', 'pool_maxsize',
                'max_retries', 'timeout', 'log_level', 'retry_backoff_factor'}
    _unknown = sorted(set(AUTO_PATCH_CONFIG) - _allowed)
    if _unknown:
        raise ValueError(f'AUTO_PATCH_CONFIG未知键: {_unknown}')
    from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
    _cfg = dict(AUTO_PATCH_CONFIG)
    if not _ivb(_cfg.get('enable_connection_pool', True)):
        raise ValueError('enable_connection_pool歧义')
    _cfg['enable_connection_pool'] = _sb(_cfg.get('enable_connection_pool', True), default=True)
    for _k, _lo, _hi in (('pool_connections', 1, 1000), ('pool_maxsize', 1, 10000),
                         ('max_retries', 0, 10)):
        _v = _cfg.get(_k)
        if isinstance(_v, bool) or not isinstance(_v, int) or not (_lo <= _v <= _hi):
            raise ValueError(f'{_k}须{_lo}..{_hi}整数: {_v!r}')
    _t = _cfg.get('timeout', 30)
    if isinstance(_t, bool) or not isinstance(_t, (int, float)) or not _m.isfinite(_t) or not (0 < _t <= 300):
        raise ValueError(f'timeout须有限0..300: {_t!r}')
    _bf = _cfg.get('retry_backoff_factor', 1.0)
    if isinstance(_bf, bool) or not isinstance(_bf, (int, float)) or not _m.isfinite(_bf) or not (0 <= _bf <= 10):
        raise ValueError(f'retry_backoff_factor须有限0..10: {_bf!r}')
    if _cfg.get('log_level', 'debug') not in ('debug', 'info', 'warning', 'error'):
        raise ValueError(f"log_level非法: {_cfg.get('log_level')!r}")
    return _cfg


def _validate_timeout(_t):
    import math as _m
    if _t is None:
        return _validated_config()['timeout']
    _vals = _t if isinstance(_t, tuple) else (_t,)
    if isinstance(_t, tuple) and len(_t) != 2:
        raise ValueError(f'timeout元组须2元: {_t!r}')
    for _v in _vals:
        if isinstance(_v, bool) or not isinstance(_v, (int, float)) or not _m.isfinite(_v) or not (0 < _v <= 3600):
            raise ValueError(f'timeout须有限正数: {_t!r}')
    return _t

# 配置选项
AUTO_PATCH_CONFIG = {
    'enable_connection_pool': True,   # 是否使用连接池
    'pool_connections': 10,            # 连接池大小
    'pool_maxsize': 20,                # 最大连接数
    'max_retries': 3,                  # 最大重试次数
    'timeout': 30,                     # 默认超时（秒）
    'log_level': 'debug',              # 日志级别：debug, info, warning, error
    'retry_backoff_factor': 1.0,       # 重试指数退避因子
}


def get_global_session():
    """
    获取全局Session对象（带连接池和自动重试）
    
    使用AUTO_PATCH_CONFIG配置：
    - 连接池大小：可配置
    - 最大重试：可配置
    - 重试状态码：429, 500, 502, 503, 504
    - 连接超时：可配置
    - Keep-Alive：启用
    """
    global _GLOBAL_SESSION
    
    _cfg = _validated_config()
    if _GLOBAL_SESSION is None and _cfg['enable_connection_pool']:
        _GLOBAL_SESSION = requests.Session()
        retry_strategy = Retry(
            total=_cfg['max_retries'],
            backoff_factor=_cfg['retry_backoff_factor'],
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["HEAD", "GET", "OPTIONS"]  # 非幂等方法不自动重试,防重复下单/写入
        )
        
        # 配置HTTP和HTTPS适配器
        adapter = HTTPAdapter(
            pool_connections=_cfg['pool_connections'],
            pool_maxsize=_cfg['pool_maxsize'],
            max_retries=retry_strategy,
            pool_block=False  # 连接池满时不阻塞
        )
        
        _GLOBAL_SESSION.mount("http://", adapter)
        _GLOBAL_SESSION.mount("https://", adapter)
        
        # 设置Keep-Alive
        _GLOBAL_SESSION.headers.update({'Connection': 'keep-alive'})
        
        logger.debug(f"创建全局Session对象（连接池:{_cfg['pool_connections']}, "
                    f"最大重试:{_cfg['max_retries']}, 超时:{_cfg['timeout']}秒）")
    
    return _GLOBAL_SESSION


def _request_method(args, kwargs, explicit=None):
    if explicit:
        return str(explicit).upper()
    if kwargs.get('method'):
        return str(kwargs['method']).upper()
    for a in args[:2]:
        if isinstance(a, str) and a.upper() in _ALL_METHODS:
            return a.upper()
    return "GET"


def _has_idempotency_key(headers):
    if not headers:
        return False
    try:
        items = headers.items()
    except AttributeError:
        return False
    return any(str(k).lower() in ("idempotency-key", "x-idempotency-key")
               and v not in (None, "") for k, v in items)


def _smart_request_with_retry(original_func, *args, _method=None, **kwargs):
    """智能请求:仅幂等方法(或带幂等键)自动重试;headers复制补缺不改
    调用方,None归一,非mapping报错不静默丢鉴权头;流式body不deepcopy
    且不重试(已消费无法重发);timeout严格校验。"""
    _validated_config()
    method = _request_method(args, kwargs, _method)
    caller_headers = kwargs.get('headers')
    if caller_headers is None:
        base_headers = {}
    elif hasattr(caller_headers, 'items'):
        base_headers = dict(caller_headers.items())
        for _k in base_headers:
            if not isinstance(_k, str):
                raise TypeError(f'headers键须字符串: {_k!r}')
    else:
        raise TypeError(f'headers须mapping或None: {type(caller_headers).__name__}')
    _timeout = _validate_timeout(kwargs.get('timeout'))
    _stream_body = any(hasattr(kwargs.get(_k), '__next__')
                       for _k in ('data', 'files', 'json'))
    retryable = (method in _IDEMPOTENT_METHODS or _has_idempotency_key(base_headers)) and not _stream_body
    max_retries = 2 if retryable else 0
    retry_delay = 1.0
    for attempt in range(max_retries + 1):
        try:
            current_kwargs = dict(kwargs)  # 浅拷贝:流对象原样传递不deepcopy
            current_kwargs['timeout'] = _timeout
            current_kwargs.setdefault('allow_redirects', False)  # 默认禁跟随3xx,防凭据头跨主机泄露
            base = dict(base_headers)
            if attempt == 0:
                fill = (get_conservative_headers() if not base
                        else get_minimal_anti_crawler_headers())
            else:
                logger.debug("连接错误，使用超保守请求头补缺重试")
                import time
                time.sleep(retry_delay * attempt)
                fill = get_ultra_conservative_headers()
            _have = {str(k).lower() for k in base}
            for key, value in fill.items():
                if key.lower() not in _have:
                    base[key] = value
            current_kwargs['headers'] = base
            return original_func(*args, **current_kwargs)
        except (TypeError, ValueError):
            raise
        except Exception as e:
            if is_connection_error(e) and attempt < max_retries:
                logger.debug(f"检测到连接错误，准备重试 (尝试 {attempt + 1}/{max_retries + 1}): {str(e)[:100]}")
                continue
            if is_connection_error(e):
                log_level = _validated_config().get('log_level', 'debug')
                error_msg = f"连接错误重试失败，已尝试 {attempt + 1} 次: {str(e)[:150]}"
                getattr(logger, log_level if log_level in
                        ('error', 'warning', 'info') else 'debug')(error_msg)
            raise


def patch_requests_globally():
    """
    全局补丁requests库，为所有HTTP请求添加反爬虫功能
    
    这个函数会修改requests.get和requests.post的默认行为：
    1. 自动添加浏览器请求头
    2. 保留用户自定义的请求头
    
    Returns:
        bool: 是否成功应用补丁
    """
    global _PATCH_APPLIED
    _validated_config()
    if _PATCH_APPLIED:
        _in_sync = (REQUESTS_AVAILABLE and _PATCHED_FUNCS
                    and requests.get is _PATCHED_FUNCS.get('get')
                    and requests.post is _PATCHED_FUNCS.get('post')
                    and requests.request is _PATCHED_FUNCS.get('request')
                    and requests.Session.request is _PATCHED_FUNCS.get('session_request'))
        if _in_sync:
            logger.debug("requests补丁已经应用，跳过")
            return True
        logger.warning("requests补丁状态脱节(外部替换),重新应用")
        _PATCH_APPLIED = False
        _PATCHED_FUNCS.clear()
    
    if not REQUESTS_AVAILABLE:
        logger.warning("requests库不可用，无法应用补丁")
        return False
    
    try:
        # 保存原始函数
        original_get = requests.get
        original_post = requests.post
        original_request = requests.request
        
        @functools.wraps(original_get)
        def patched_get(*args, **kwargs):
            """修补后的requests.get - 智能反爬虫策略"""
            return _smart_request_with_retry(original_get, *args, _method="GET", **kwargs)
        
        @functools.wraps(original_post)
        def patched_post(*args, **kwargs):
            """修补后的requests.post - 智能反爬虫策略"""
            return _smart_request_with_retry(original_post, *args, _method="POST", **kwargs)
        
        @functools.wraps(original_request)
        def patched_request(*args, **kwargs):
            """修补后的requests.request - 智能反爬虫策略"""
            return _smart_request_with_retry(original_request, *args, **kwargs)
        
        _ORIGINALS.update(get=original_get, post=original_post,
                          request=original_request,
                          session_request=requests.Session.request)
        # 应用补丁
        requests.get = patched_get
        requests.post = patched_post
        requests.request = patched_request
        
        # 也修补Session类
        original_session_request = requests.Session.request
        
        @functools.wraps(original_session_request)
        def patched_session_request(self, *args, **kwargs):
            """修补后的Session.request - 智能反爬虫策略"""
            return _smart_request_with_retry(original_session_request, self, *args, **kwargs)
        
        requests.Session.request = patched_session_request
        for _fn in (patched_get, patched_post, patched_request, patched_session_request):
            _fn._xiami_patch_token = _PATCH_TOKEN
        _PATCHED_FUNCS.update(get=patched_get, post=patched_post,
                              request=patched_request,
                              session_request=patched_session_request)
        _PATCH_APPLIED = True
        logger.info("已为所有HTTP请求应用反爬虫补丁（requests库）")
        return True
        
    except Exception as e:
        logger.error(f"应用requests补丁失败: {e}")
        return False


def unpatch_requests():
    """恢复requests原始函数(opt-out);未打补丁时返False。"""
    global _PATCH_APPLIED
    if not _PATCH_APPLIED or not REQUESTS_AVAILABLE:
        return False
    if not (requests.get is _PATCHED_FUNCS.get('get')
            and requests.post is _PATCHED_FUNCS.get('post')
            and requests.request is _PATCHED_FUNCS.get('request')
            and requests.Session.request is _PATCHED_FUNCS.get('session_request')):
        logger.warning("requests补丁已脱节,不覆盖外部函数")
        _PATCH_APPLIED = False
        _PATCHED_FUNCS.clear()
        return False
    requests.get = _ORIGINALS['get']
    requests.post = _ORIGINALS['post']
    requests.request = _ORIGINALS['request']
    requests.Session.request = _ORIGINALS['session_request']
    _PATCH_APPLIED = False
    _PATCHED_FUNCS.clear()
    logger.info("已恢复requests原始函数")
    return True


# 自动应用补丁
# 当这个模块被导入时，自动应用
if REQUESTS_AVAILABLE:
    patch_requests_globally()

