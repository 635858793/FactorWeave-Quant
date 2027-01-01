"""
数据源插件重试助手

提供通用的重试机制和错误处理，包括反爬虫策略
"""

import time
import functools
import random
import threading
from typing import Callable, Any, Optional, Type, Tuple
from loguru import logger


# 全局频率限制器（线程安全）
class GlobalRateLimiter:
    """
    全局频率限制器
    避免并发请求过多触发API限流
    """

    def __init__(self, min_interval: float = 0.3):
        import math as _m
        if isinstance(min_interval, bool) or not isinstance(min_interval, (int, float)) or not _m.isfinite(min_interval) or min_interval < 0:
            raise ValueError(f'min_interval 须有限非负: {min_interval!r}')
        self.min_interval = float(min_interval)
        self.last_request_time = None  # 单调时钟戳,None=尚无请求
        self.lock = threading.Lock()

    def wait(self):
        """等待到合适的时间再发送请求(单调时钟:墙钟回拨/未来戳不锁死)"""
        with self.lock:
            now = time.monotonic()
            if self.last_request_time is not None:
                elapsed = now - self.last_request_time
                if elapsed < 0:
                    elapsed = 0.0  # 坏未来戳按刚请求过处理,至多等一个间隔
                if elapsed < self.min_interval:
                    time.sleep(self.min_interval - elapsed)
            self.last_request_time = time.monotonic()


# 全局限流器实例（所有API共享）- 调整为更保守的策略
_global_rate_limiter = GlobalRateLimiter(min_interval=1.0)


def set_global_rate_limit(min_interval: float):
    """
    设置全局请求最小间隔

    Args:
        min_interval: 最小请求间隔（秒），建议0.3-1.0秒

    Example:
        # 更保守的限流策略
        set_global_rate_limit(0.5)
    """
    global _global_rate_limiter
    _global_rate_limiter = GlobalRateLimiter(min_interval=min_interval)
    logger.info(f"全局请求频率限制已设置为: {min_interval}秒/请求")


# 常用User-Agent列表（模拟真实浏览器）
USER_AGENTS = [
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:121.0) Gecko/20100101 Firefox/121.0',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.1 Safari/605.1.15',
]


def get_random_headers():
    """
    获取随机请求头（反爬虫）

    Returns:
        包含常用请求头的字典
    """
    return {
        'User-Agent': random.choice(USER_AGENTS),
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
        'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
        'Accept-Encoding': 'gzip, deflate, br',
        'DNT': '1',
        'Connection': 'keep-alive',
        'Upgrade-Insecure-Requests': '1',
        'Sec-Fetch-Dest': 'document',
        'Sec-Fetch-Mode': 'navigate',
        'Sec-Fetch-Site': 'none',
        'Sec-Fetch-User': '?1',
        'Cache-Control': 'max-age=0',
    }


def get_conservative_headers():
    """
    获取保守的请求头（避免触发反爬虫机制）
    
    Returns:
        包含基本请求头的字典
    """
    return {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
        'Accept-Encoding': 'gzip, deflate',
        'Connection': 'keep-alive',
    }


def get_minimal_anti_crawler_headers():
    """
    获取最小化的反爬虫请求头（避免与现有headers冲突）
    
    Returns:
        包含必要反爬虫请求头的字典
    """
    return {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    }


def get_ultra_conservative_headers():
    """
    获取超保守的请求头（用于连接错误时的重试）
    
    Returns:
        包含最保守请求头的字典
    """
    return {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
        'Accept': 'text/html,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'zh-CN,zh;q=0.9',
        'Connection': 'keep-alive',
    }


def is_connection_error(exception):
    """连接错误判定:先看异常类型(连接/超时类),字符串只认具体连接
    短语;裸'timeout/network/socket'子串不算(配置类ValueError含
    timeout字样不得触发重试,尤其非幂等请求)。"""
    _names = {c.__name__ for c in type(exception).__mro__}
    if _names & {'ConnectionError', 'ConnectTimeout', 'ReadTimeout', 'Timeout',
                 'ChunkedEncodingError', 'ProtocolError', 'NewConnectionError',
                 'MaxRetryError', 'RemoteDisconnected', 'ConnectionResetError',
                 'ConnectionAbortedError', 'ConnectionRefusedError',
                 'BrokenPipeError', 'gaierror'}:
        return True
    if isinstance(exception, TimeoutError):
        return True
    error_str = str(exception).lower()
    return any(k in error_str for k in (
        'connection aborted', 'remote disconnected', 'connection refused',
        'connection reset', 'remote end closed', 'connection broken',
        'max retries exceeded', 'failed to establish a new connection'))

def apply_anti_crawler_delay(min_delay: float = 0.5, max_delay: float = 2.0):
    """
    应用随机延迟（模拟人类行为，避免触发反爬虫）

    Args:
        min_delay: 最小延迟（秒）
        max_delay: 最大延迟（秒）
    """
    import math as _m
    for _v in (min_delay, max_delay):
        if isinstance(_v, bool) or not isinstance(_v, (int, float)) or not _m.isfinite(_v) or _v < 0 or _v > 60:
            raise ValueError(f'delay须有限0..60: {_v!r}')
    if max_delay < min_delay:
        raise ValueError('max_delay<min_delay')
    time.sleep(random.uniform(float(min_delay), float(max_delay)))


class _GeneratorResultError(TypeError):
    pass


def retry_on_connection_error(
    max_retries: int = 3,
    initial_delay: float = 2.0,
    backoff_factor: float = 1.5,
    exceptions=None,
    default_return: Any = None,
    log_prefix: str = "API调用",
    use_anti_crawler: bool = True,
    default_return_factory=None,
):
    """重试装饰器:默认只重试连接/超时类异常,其他异常立即抛出不掩盖。

    exceptions=None 用连接/超时判定;显式传入才按其类型重试。
    default_return 每次失败 deepcopy 返回(活引用不污染),或用
    default_return_factory 现场构造。生成器/协程结果拒绝假成功。
    """
    import math as _m
    if isinstance(max_retries, bool) or not isinstance(max_retries, int) or not (1 <= max_retries <= 10):
        raise ValueError(f'max_retries 须1..10整数: {max_retries!r}')
    if isinstance(initial_delay, bool) or not isinstance(initial_delay, (int, float)) \
            or not _m.isfinite(initial_delay) or not (0 <= initial_delay <= 300):
        raise ValueError(f'initial_delay 须有限0..300: {initial_delay!r}')
    if isinstance(backoff_factor, bool) or not isinstance(backoff_factor, (int, float)) \
            or not _m.isfinite(backoff_factor) or not (0 <= backoff_factor <= 10):
        raise ValueError(f'backoff_factor 须有限0..10: {backoff_factor!r}')
    if exceptions is not None:
        if not isinstance(exceptions, tuple) or not exceptions or any(
                not (isinstance(e, type) and issubclass(e, BaseException)) for e in exceptions):
            raise ValueError(f'exceptions须异常类元组: {exceptions!r}')
    if default_return_factory is not None and not callable(default_return_factory):
        raise ValueError('default_return_factory须可调用')
    from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
    if not _ivb(use_anti_crawler):
        raise ValueError(f'use_anti_crawler歧义: {use_anti_crawler!r}')
    _anti = _sb(use_anti_crawler)

    def _default():
        if default_return_factory is not None:
            return default_return_factory()
        import copy as _copy
        return _copy.deepcopy(default_return)

    def decorator(func: Callable) -> Callable:
        import inspect as _inspect
        if _inspect.iscoroutinefunction(func) or _inspect.isasyncgenfunction(func):
            raise TypeError('retry_on_connection_error不支持协程/异步生成器函数')
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            retry_delay = float(initial_delay)
            for attempt in range(max_retries):
                try:
                    _global_rate_limiter.wait()
                    result = func(*args, **kwargs)
                    if _inspect.isawaitable(result) or hasattr(result, '__next__') or hasattr(result, '__anext__'):
                        _close = getattr(result, 'close', None)
                        if callable(_close):
                            try: _close()
                            except Exception: pass
                        raise _GeneratorResultError('被重试函数返回生成器/协程,未执行不计成功')
                    if attempt > 0:
                        logger.info(f"{log_prefix}成功 (重试{attempt}次后)")
                    return result
                except _GeneratorResultError:
                    raise
                except BaseException as e:
                    if isinstance(e, (KeyboardInterrupt, SystemExit)):
                        raise
                    _retryable = (is_connection_error(e) if exceptions is None
                                  else isinstance(e, exceptions))
                    if not _retryable:
                        raise
                    if attempt >= max_retries - 1:
                        logger.error(f"❌ {log_prefix}最终失败 (已重试{max_retries}次): {e}")
                        return _default()
                    logger.warning(f"⚠️  {log_prefix}失败 (尝试 {attempt + 1}/{max_retries}): {str(e)[:200]}")
                    _sleep = retry_delay + (random.uniform(0, 1.0) if _anti else 0)
                    time.sleep(min(_sleep, 300.0))
                    retry_delay = min(retry_delay * float(backoff_factor), 300.0)
            return _default()
        return wrapper
    return decorator


def batch_retry_wrapper(
    func: Callable,
    items: list,
    max_retries: int = 2,
    item_name: str = "项目"
) -> Tuple[list, list]:
    """
    批量处理的重试包装器

    对列表中的每个项目应用函数，对失败的项目进行重试

    Args:
        func: 处理单个项目的函数
        items: 要处理的项目列表
        max_retries: 每个项目的最大重试次数
        item_name: 项目名称（用于日志）

    Returns:
        (成功列表, 失败列表)

    Example:
        def download_stock(symbol):
            return fetch_data(symbol)

        success, failed = batch_retry_wrapper(
            download_stock,
            ['000001', '000002', '000003'],
            max_retries=2,
            item_name="股票"
        )
    """
    if not callable(func):
        raise ValueError('func须可调用')
    if isinstance(max_retries, bool) or not isinstance(max_retries, int) or not (0 <= max_retries <= 10):
        raise ValueError(f'max_retries须0..10整数: {max_retries!r}')
    if isinstance(items, (str, bytes, dict)) or items is None:
        raise ValueError('items须可迭代集合(非字符串/dict)')
    try:
        _items = list(items)
    except TypeError:
        raise ValueError('items须可迭代')
    if len(_items) > 100000:
        raise ValueError('items超上限100000')
    success_items = []
    failed_items = []
    retry_queue = list(_items)

    for attempt in range(max_retries + 1):
        if not retry_queue:
            break

        if attempt > 0:
            logger.info(f"重试失败的{len(retry_queue)}个{item_name} (第{attempt}次重试)")

        current_failed = []

        for item in retry_queue:
            try:
                result = func(item)
                # 回执 strict 判定:None/False/"false"/失败dict/生成器/协程进 failed,
                # 无失败标记的数据载荷计成功
                from core.bool_parsing import receipt_ok as _receipt_ok
                if _receipt_ok(result, payload_ok=True):
                    success_items.append((item, result))
                else:
                    current_failed.append(item)
            except Exception as e:
                logger.warning(f"{item_name} {item} 处理失败: {e}")
                current_failed.append(item)

        retry_queue = current_failed

        if retry_queue and attempt < max_retries:
            delay = 3 * (attempt + 1)  # 递增延迟
            logger.info(f"等待{delay}秒后重试...")
            time.sleep(delay)

    failed_items = retry_queue

    if failed_items:
        logger.warning(f"⚠️  批量处理完成: 成功{len(success_items)}, 失败{len(failed_items)}")
    else:
        logger.info(f"批量处理全部成功: {len(success_items)}个{item_name}")

    return success_items, failed_items


def with_timeout(timeout_seconds: float = 30):
    """
    超时装饰器

    Args:
        timeout_seconds: 超时时间（秒）

    Example:
        @with_timeout(timeout_seconds=30)
        def slow_function():
            # 长时间运行的函数
            pass
    """
    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            import signal

            def timeout_handler(signum, frame):
                raise TimeoutError(f"函数执行超时 (>{timeout_seconds}秒)")

            import math as _m
            if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or not _m.isfinite(timeout_seconds) or timeout_seconds <= 0:
                raise ValueError(f'timeout_seconds 须有限正数: {timeout_seconds!r}')
            # 设置超时信号(iter169: setitimer 支持亚秒, alarm 截断<1s为禁用)
            old_handler = signal.signal(signal.SIGALRM, timeout_handler)
            signal.setitimer(signal.ITIMER_REAL, float(timeout_seconds))

            try:
                result = func(*args, **kwargs)
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, old_handler)

            return result

        return wrapper
    return decorator


def log_execution_time(func: Callable) -> Callable:
    """
    记录函数执行时间的装饰器

    Example:
        @log_execution_time
        def fetch_data():
            # ...
            pass
    """
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        import time
        start_time = time.monotonic()

        try:
            result = func(*args, **kwargs)
            elapsed = time.monotonic() - start_time
            logger.debug(f"⏱️  {func.__name__} 执行时间: {elapsed:.2f}秒")
            return result
        except Exception as e:
            elapsed = time.monotonic() - start_time
            logger.error(f"❌ {func.__name__} 失败 (耗时{elapsed:.2f}秒): {e}")
            raise

    return wrapper
