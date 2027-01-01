"""
统一网络服务 - 架构精简重构版本

整合所有网络管理器功能，提供统一的网络通信接口。
整合NetworkManager、UniversalNetworkConfigManager、SmartRetryManager等。
完全重构以符合15个核心服务的架构精简目标。
"""

import asyncio
import threading
import time
import json
import ssl
import socket
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Union, Callable, Tuple
from collections import deque, defaultdict
from urllib.parse import urlparse, urljoin
import aiohttp
import requests
from requests.adapters import HTTPAdapter
from requests.packages.urllib3.util.retry import Retry

from loguru import logger

from .base_service import BaseService
from ..events import EventBus, get_event_bus
from ..containers import ServiceContainer, get_service_container
from ..network.universal_network_config import UniversalNetworkConfig, PluginNetworkConfig, NetworkEndpoint
from .metrics_base import add_dict_interface
from core.cache_freshness import is_fresh_dt, is_fresh_ts


class RequestMethod(Enum):
    """HTTP请求方法"""
    GET = "GET"
    POST = "POST"
    PUT = "PUT"
    DELETE = "DELETE"
    PATCH = "PATCH"
    HEAD = "HEAD"
    OPTIONS = "OPTIONS"


class RequestPriority(Enum):
    """请求优先级"""
    CRITICAL = 0    # 关键请求
    HIGH = 1        # 高优先级
    NORMAL = 2      # 普通优先级
    LOW = 3         # 低优先级
    BACKGROUND = 4  # 后台请求


class CircuitState(Enum):
    """熔断器状态"""
    CLOSED = "closed"       # 关闭状态，正常工作
    OPEN = "open"           # 开启状态，拒绝请求
    HALF_OPEN = "half_open"  # 半开状态，测试连接


class RetryStrategy(Enum):
    """重试策略"""
    EXPONENTIAL = "exponential"  # 指数退避
    LINEAR = "linear"            # 线性延迟
    FIXED = "fixed"              # 固定延迟
    ADAPTIVE = "adaptive"        # 自适应策略


@dataclass
class NetworkRequest:
    """网络请求"""
    request_id: str
    method: RequestMethod
    url: str
    priority: RequestPriority = RequestPriority.NORMAL
    headers: Dict[str, str] = field(default_factory=dict)
    params: Dict[str, Any] = field(default_factory=dict)
    data: Optional[Any] = None
    json_data: Optional[Dict[str, Any]] = None
    timeout: float = 30.0
    retry_count: int = 3
    retry_strategy: RetryStrategy = RetryStrategy.EXPONENTIAL
    callback: Optional[Callable] = None
    created_at: datetime = field(default_factory=datetime.now)


@dataclass
class NetworkResponse:
    """网络响应"""
    request_id: str
    status_code: Optional[int] = None
    headers: Dict[str, str] = field(default_factory=dict)
    content: Optional[bytes] = None
    text: Optional[str] = None
    json_data: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    response_time: float = 0.0
    is_from_cache: bool = False
    timestamp: datetime = field(default_factory=datetime.now)


@dataclass
class ConnectionPoolConfig:
    """连接池配置"""
    pool_size: int = 20
    max_pool_size: int = 100
    pool_timeout: float = 30.0
    keep_alive_timeout: float = 300.0
    enable_ssl_verification: bool = True
    enable_compression: bool = True


@dataclass
class RateLimitConfig:
    """速率限制配置"""
    requests_per_second: float = 10.0
    requests_per_minute: float = 600.0
    burst_size: int = 20
    enable_adaptive: bool = True


@dataclass
class CircuitBreakerConfig:
    """熔断器配置"""
    failure_threshold: int = 5
    recovery_timeout: float = 60.0
    success_threshold: int = 3
    timeout: float = 30.0


@add_dict_interface
@dataclass
class NetworkMetrics:
    """网络服务指标"""
    # 基础指标字段（与BaseService一致）
    initialization_count: int = 0
    error_count: int = 0
    last_error: Optional[str] = None
    operation_count: int = 0
    
    # 网络服务特定字段
    total_requests: int = 0
    successful_requests: int = 0
    failed_requests: int = 0
    cached_requests: int = 0
    avg_response_time: float = 0.0
    active_connections: int = 0
    circuit_breaker_trips: int = 0
    rate_limit_hits: int = 0
    last_update: datetime = field(default_factory=datetime.now)


class CircuitBreaker:
    """简化的熔断器实现"""

    def __init__(self, config: CircuitBreakerConfig):
        self.config = config
        self.state = CircuitState.CLOSED
        self.failure_count = 0
        self.success_count = 0
        self.last_failure_time = None
        self.lock = threading.RLock()

    def can_execute(self) -> bool:
        """检查是否可以执行请求"""
        with self.lock:
            if self.state == CircuitState.CLOSED:
                return True
            elif self.state == CircuitState.OPEN:
                # 检查是否可以转为半开状态
                if (self.last_failure_time and
                        time.time() - self.last_failure_time > self.config.recovery_timeout):
                    self.state = CircuitState.HALF_OPEN
                    self.success_count = 0
                    self._half_open_inflight = 1
                    return True
                return False
            else:
                if getattr(self,'_half_open_inflight',0) >= 1:
                    return False
                self._half_open_inflight = getattr(self,'_half_open_inflight',0)+1
                return True

    def release_reservation(self):
        """归还half-open预留(未真正执行被限流等早退时调用,防永久卡HALF_OPEN)"""
        with self.lock:
            self._half_open_inflight = max(0, getattr(self, '_half_open_inflight', 0) - 1)

    def record_success(self):
        with self.lock:
            self._half_open_inflight = max(0,getattr(self,'_half_open_inflight',0)-1)
            if self.state == CircuitState.HALF_OPEN:
                self.success_count += 1
                if self.success_count >= self.config.success_threshold:
                    self.state = CircuitState.CLOSED
                    self.failure_count = 0
            elif self.state == CircuitState.CLOSED:
                self.failure_count = max(0, self.failure_count - 1)

    def record_failure(self):
        with self.lock:
            self._half_open_inflight = max(0,getattr(self,'_half_open_inflight',0)-1)
            self.failure_count += 1
            self.last_failure_time = time.time()

            if self.state == CircuitState.CLOSED:
                if self.failure_count >= self.config.failure_threshold:
                    self.state = CircuitState.OPEN
            elif self.state == CircuitState.HALF_OPEN:
                self.state = CircuitState.OPEN


class RateLimiter:
    """速率限制器"""

    def __init__(self, config: RateLimitConfig):
        import math as _m
        for _f in ('requests_per_second', 'requests_per_minute', 'burst_size'):
            _v = getattr(config, _f)
            if isinstance(_v, bool) or not isinstance(_v, (int, float)) or not _m.isfinite(float(_v)) or float(_v) <= 0:
                raise ValueError(f'RateLimitConfig.{_f}须有限正数: {_v!r}')
        self.config = config
        self.requests = deque()
        self.lock = threading.RLock()

    def can_proceed(self) -> bool:
        """检查是否可以继续请求(单调时钟窗口:墙钟回拨不清空窗,
        未来墙钟戳不锁死;单调未来/坏戳条目直接剔除)。"""
        with self.lock:
            now = time.monotonic()
            import math as _m
            self.requests = deque(
                t for t in self.requests
                if isinstance(t, (int, float)) and not isinstance(t, bool)
                and _m.isfinite(float(t)) and 0 <= now - float(t) <= 60)
            recent_requests = sum(
                1 for req_time in self.requests
                if is_fresh_ts(req_time, 1.0, now=now, skew_seconds=0))
            if recent_requests >= self.config.requests_per_second:
                return False
            if len(self.requests) >= self.config.requests_per_minute:
                return False
            very_recent = sum(1 for req_time in self.requests
                              if 0 <= now - req_time <= 0.1)
            if very_recent >= self.config.burst_size:
                return False
            return True

    def record_request(self):
        """记录请求"""
        with self.lock:
            self.requests.append(time.monotonic())

    def try_acquire(self) -> bool:
        """原子检查+记账,防can_proceed/record分锁TOCTOU超发"""
        with self.lock:
            if not self.can_proceed():
                return False
            self.requests.append(time.monotonic())
            return True


class NetworkService(BaseService):
    """
    统一网络服务 - 架构精简重构版本

    整合所有网络管理器功能：
    - NetworkManager: 网络通信管理
    - UniversalNetworkConfigManager: 网络配置管理
    - SmartRetryManager: 智能重试管理
    - CircuitBreakerManager: 熔断器管理
    - ProxyManager: 代理管理
    - 其他网络相关组件

    提供统一的网络通信接口，支持：
    1. HTTP/HTTPS请求管理和连接池
    2. 智能重试策略和自适应算法
    3. 熔断器保护和故障隔离
    4. 请求队列和优先级管理
    5. 速率限制和流量控制
    6. 代理配置和自动切换
    7. 网络健康监控和性能统计
    8. 异步和同步请求支持
    """

    def __init__(self, service_container: Optional[ServiceContainer] = None):
        """
        初始化网络服务

        Args:
            service_container: 服务容器
        """
        super().__init__()
        self.service_name = "NetworkService"

        # 依赖注入
        self._service_container = service_container or get_service_container()

        # 核心组件
        self._config_manager: Optional[UniversalNetworkConfig] = None

        # 连接池和会话管理
        self._session: Optional[requests.Session] = None
        self._async_session: Optional[aiohttp.ClientSession] = None
        self._connection_pool_config = ConnectionPoolConfig()

        # 熔断器管理
        self._circuit_breakers: Dict[str, CircuitBreaker] = {}
        self._circuit_breaker_config = CircuitBreakerConfig()

        # 速率限制
        self._rate_limiters: Dict[str, RateLimiter] = {}
        self._global_rate_limiter: RateLimiter = None
        self._rate_limit_config = RateLimitConfig()

        # 请求管理
        self._request_queue: deque = deque()
        self._active_requests: Dict[str, NetworkRequest] = {}
        self._request_history: Dict[str, NetworkResponse] = {}
        self._request_lock = threading.RLock()

        # 缓存系统 - 强制使用统一缓存服务
        self._cache_ttl = timedelta(minutes=5)
        # 遗留本地缓存字段(清理/健康/dispose引用):此前未初始化必抛AttributeError
        self._response_cache = {}
        self._cache_lock = threading.RLock()
        self._bg_stop = threading.Event()
        self._bg_thread = None
        self._unified_cache = None
        self._cache_namespace = 'network_service'
        self._init_unified_cache()

        # 重试管理
        self._retry_configs: Dict[str, Dict[str, Any]] = {}

        # 服务指标 - 区分BaseService的基础指标和NetworkService的业务指标
        self._network_metrics = NetworkMetrics()
        self._performance_samples: List[float] = []

        # 配置参数
        self._config = {
            "enable_cache": True,
            "enable_circuit_breaker": True,
            "enable_rate_limiting": True,
            "enable_retry": True,
            "enable_async": True,
            "default_timeout": 30.0,
            "max_retry_attempts": 3,
            "connection_pool_size": 20,
            "enable_ssl_verification": True,
            "user_agent": "NetworkService/1.0",
            "enable_compression": True,
            "enable_keep_alive": True,
            "allow_private_network": False  # SSRF:内网默认拦截,显式开启才放行
        }

        # 线程和锁
        self._service_lock = threading.RLock()

        # 监控和统计
        self._start_time = datetime.now()
        self._last_cleanup = datetime.now()

        logger.info("NetworkService initialized for architecture simplification")

    def _init_unified_cache(self) -> None:
        """初始化统一缓存服务（强制）"""
        from core.services.cache_service import CacheService
        
        if self._service_container and self._service_container.is_registered(CacheService):
            self._unified_cache = self._service_container.resolve(CacheService)
            logger.debug(f"NetworkService 已连接到统一缓存服务，命名空间: {self._cache_namespace}")
        else:
            self._unified_cache = None
            logger.debug(f"{self.__class__.__name__} 统一缓存服务未注册，缓存功能降级为空操作")

    def _do_initialize(self) -> None:
        """执行具体的初始化逻辑"""
        try:
            logger.info("Initializing NetworkService core components...")

            # 1. 初始化网络配置管理器
            self._initialize_config_manager()

            # 2. 初始化连接池和会话
            self._initialize_sessions()

            # 3. 初始化速率限制器
            self._initialize_rate_limiters()

            # 4. 初始化熔断器
            self._initialize_circuit_breakers()

            # 5. 启动后台任务
            self._start_background_tasks()

            # 6. 验证网络连接
            self._validate_network_connectivity()

            logger.info("NetworkService initialized successfully with comprehensive network management")

        except Exception as e:
            logger.error(f"❌ Failed to initialize NetworkService: {e}")
            raise

    def _initialize_config_manager(self) -> None:
        """初始化配置管理器"""
        try:
            self._config_manager = UniversalNetworkConfig()
            logger.info("✓ Network config manager initialized")

        except Exception as e:
            logger.error(f"Failed to initialize config manager: {e}")
            raise

    def _initialize_sessions(self) -> None:
        """初始化会话和连接池"""
        try:
            # 初始化同步会话
            self._session = requests.Session()

            # 配置重试策略
            retry_strategy = Retry(
                total=self._config["max_retry_attempts"],
                backoff_factor=1,
                status_forcelist=[429, 500, 502, 503, 504],
                allowed_methods=["HEAD", "GET", "OPTIONS", "PUT", "DELETE"],
            )

            adapter = HTTPAdapter(
                pool_connections=self._connection_pool_config.pool_size,
                pool_maxsize=self._connection_pool_config.max_pool_size,
                max_retries=retry_strategy
            )

            self._session.mount("http://", adapter)
            self._session.mount("https://", adapter)

            # 设置默认头部
            self._session.headers.update({
                'User-Agent': self._config["user_agent"],
                'Accept': 'application/json, text/plain, */*',
                'Accept-Encoding': 'gzip, deflate' if self._config["enable_compression"] else 'identity',
                'Connection': 'keep-alive' if self._config["enable_keep_alive"] else 'close'
            })

            logger.info("✓ HTTP sessions initialized")

        except Exception as e:
            logger.error(f"Failed to initialize sessions: {e}")
            raise

    def _initialize_rate_limiters(self) -> None:
        """初始化速率限制器"""
        try:
            if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self._config.get('enable_rate_limiting',True),default=True):
                self._global_rate_limiter = RateLimiter(self._rate_limit_config)
                logger.info("✓ Rate limiters initialized")
            else:
                logger.info("✓ Rate limiting disabled")

        except Exception as e:
            logger.error(f"Failed to initialize rate limiters: {e}")

    def _initialize_circuit_breakers(self) -> None:
        """初始化熔断器"""
        try:
            if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self._config.get('enable_circuit_breaker',True),default=True):
                # 为不同的主机创建熔断器
                logger.info("✓ Circuit breakers initialized")
            else:
                logger.info("✓ Circuit breakers disabled")

        except Exception as e:
            logger.error(f"Failed to initialize circuit breakers: {e}")

    def _start_background_tasks(self) -> None:
        """启动后台清理/健康线程(此前只打日志假启动,历史无界增长)"""
        if getattr(self, '_bg_thread', None) is not None and self._bg_thread.is_alive():
            return
        self._bg_stop.clear()
        def _loop():
            while not self._bg_stop.wait(60):
                self._cleanup_loop()
                self._health_check_loop()
        self._bg_thread = threading.Thread(
            target=_loop, name='network-service-bg', daemon=True)
        self._bg_thread.start()
        logger.info("✓ Background tasks started")

    def _validate_network_connectivity(self) -> None:
        """验证网络连接"""
        try:
            # 测试基本连接
            test_urls = [
                "https://httpbin.org/status/200",
                "https://www.google.com",
                "https://www.baidu.com"
            ]

            successful_tests = 0
            for url in test_urls:
                try:
                    response = self.make_request(
                        method=RequestMethod.HEAD,
                        url=url,
                        timeout=5.0,
                        retry_count=1
                    )
                    if response and not response.error:
                        successful_tests += 1
                        break  # 只要有一个成功就行
                except Exception:
                    continue

            if successful_tests == 0:
                logger.warning("Network connectivity validation failed - no test URLs reachable")
            else:
                logger.info("✓ Network connectivity validated")

        except Exception as e:
            logger.warning(f"Network connectivity validation error: {e}")

    def _validate_request_url(self, url):
        """scheme 白名单 + 内网拦截:仅 http/https、无 userinfo、
        host 解析结果任一为非公网 IP 即拒绝(allow_private_network 除外)。
        注:DNS 解析与实际连接间仍有 rebinding 窗口,无法在此层完全消除。"""
        if not isinstance(url, str) or not url.strip() or url != url.strip():
            raise ValueError('url须非空字符串无首尾空白')
        if any(c.isspace() or ord(c) < 32 for c in url) or '\\' in url:
            raise ValueError('url含空白/反斜杠拒绝')
        _u = urlparse(url)
        if _u.scheme not in ('http', 'https'):
            raise ValueError(f'url scheme不在白名单: {_u.scheme!r}')
        if _u.username or _u.password or '@' in _u.netloc:
            raise ValueError('url不得带userinfo')
        if not _u.hostname:
            raise ValueError('url须带host')
        try:
            _port = _u.port
        except ValueError:
            raise ValueError('url端口非法')
        from core.bool_parsing import strict_bool as _sb
        if _sb((getattr(self, '_config', {}) or {}).get('allow_private_network', False), default=False):
            return _u
        _host = _u.hostname.lower().rstrip('.')
        if _host == 'localhost' or _host.endswith('.localhost') or _host.endswith('.local'):
            raise ValueError(f'内网host拦截: {_host}')
        import ipaddress
        _ips = []
        try:
            _ips = [ipaddress.ip_address(_host)]
        except ValueError:
            try:
                _infos = socket.getaddrinfo(_host, _port or (443 if _u.scheme == 'https' else 80),
                                            proto=socket.IPPROTO_TCP)
            except Exception:
                # 解析失败时传输层同样会失败;放行至传输层报错,
                # 不因离线/mock 环境误杀(rebinding 窗口见 docstring)
                return _u
            for _info in _infos:
                try:
                    _ips.append(ipaddress.ip_address(_info[4][0]))
                except Exception:
                    raise ValueError(f'host解析结果非法拒绝: {_host}')
        # 内网拦截清单:私网/回环/链路本地/CGNAT/ULA/组播/未指定;
        # 198.18/15 等 fake-IP 代理段不误杀公网域名
        _blocked = [ipaddress.ip_network(n) for n in (
            '0.0.0.0/8', '10.0.0.0/8', '127.0.0.0/8', '169.254.0.0/16',
            '172.16.0.0/12', '192.168.0.0/16', '100.64.0.0/10',
            '::1/128', '::/128', 'fe80::/10', 'fc00::/7')]
        def _is_blocked(_ip):
            return _ip.is_multicast or _ip.is_unspecified or any(
                _ip.version == _net.version and _ip in _net for _net in _blocked)
        if not _ips or any(_is_blocked(_ip) for _ip in _ips):
            raise ValueError(f'内网地址拦截: {_host} -> {_ips}')
        return _u

    def make_request(self, method: RequestMethod, url: str, **kwargs) -> NetworkResponse:
        """
        发起网络请求 - 主要接口方法

        Args:
            method: HTTP方法
            url: 请求URL
            **kwargs: 其他请求参数

        Returns:
            网络响应
        """
        import uuid
        from core.bool_parsing import strict_bool as _sb; _bypass_cache = _sb(kwargs.pop('bypass_cache', False), default=False)
        request_id = str(uuid.uuid4())
        start_time = time.time()

        try:
            # 创建请求对象
            request = NetworkRequest(
                request_id=request_id,
                method=method,
                url=url,
                **kwargs
            )

            with self._request_lock:
                self._network_metrics.total_requests += 1
                self._active_requests[request_id] = request

            self._validate_request_url(url)
            _has_cookie = any(str(k).lower()=='cookie' for k in (kwargs.get('headers') or {})) or bool(getattr(getattr(self,'_session',None),'cookies',None) and len(self._session.cookies))
            if _has_cookie: _bypass_cache=True
            if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self._config.get('enable_cache',True),default=True) and method == RequestMethod.GET and not _bypass_cache:
                cached_response = self._get_from_cache(self._cache_key(request))
                if cached_response:
                    self._network_metrics.cached_requests += 1
                    with self._request_lock:
                        self._active_requests.pop(request_id, None)
                    return cached_response

            # 获取主机名用于熔断器和速率限制
            host = urlparse(url).netloc

            # 检查熔断器
            if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self._config.get('enable_circuit_breaker',True),default=True):
                circuit_breaker = self._get_circuit_breaker(host)
                if not circuit_breaker.can_execute():
                    error_response = NetworkResponse(
                        request_id=request_id,
                        error="Circuit breaker is open",
                        response_time=time.time() - start_time
                    )
                    self._network_metrics.circuit_breaker_trips += 1
                    with self._request_lock:
                        self._active_requests.pop(request_id, None)
                    return error_response

            # 检查速率限制
            if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self._config.get('enable_rate_limiting',True),default=True) and self._global_rate_limiter:
                if not self._global_rate_limiter.try_acquire():
                    error_response = NetworkResponse(
                        request_id=request_id,
                        error="Rate limit exceeded",
                        response_time=time.time() - start_time
                    )
                    self._network_metrics.rate_limit_hits += 1
                    try:
                        _cb=locals().get('circuit_breaker')
                        if _cb is not None and hasattr(_cb,'release_reservation'): _cb.release_reservation()
                    except Exception: pass
                    with self._request_lock:
                        self._active_requests.pop(request_id, None)
                    return error_response

            response = self._execute_request(request)
            _rc = getattr(request,'retry_count',0)
            if isinstance(_rc,bool) or not isinstance(_rc,int): _rc=0
            _rc=max(0,min(_rc,10))
            from core.bool_parsing import strict_bool as _sb2
            # 非幂等方法不自动重试(防重复下单/创建);retry_count为总尝试上限口径
            if _sb2(self._config.get("enable_retry",True),default=True) and method in (
                    RequestMethod.GET, RequestMethod.HEAD, RequestMethod.OPTIONS,
                    RequestMethod.PUT, RequestMethod.DELETE):
                for _ in range(max(0, _rc - 1)):
                    if not response.error: break
                    response = self._execute_request(request)

            # 更新熔断器状态
            if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self._config.get('enable_circuit_breaker',True),default=True):
                circuit_breaker = self._get_circuit_breaker(host)
                if response.error:
                    circuit_breaker.record_failure()
                else:
                    circuit_breaker.record_success()

            # 更新缓存
            if (__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self._config.get('enable_cache',True),default=True) and method == RequestMethod.GET and not _bypass_cache and
                    response and not response.error and getattr(response,'status_code',200) == 200
                    and not any(t in str((response.headers or {}).get('Cache-Control','')).lower() for t in ('no-store','private'))
                    and not (response.headers or {}).get('Set-Cookie')):
                self._update_cache(self._cache_key(request), response)

            # 更新统计
            execution_time = time.time() - start_time
            response.response_time = execution_time

            if response.error:
                self._network_metrics.failed_requests += 1
            else:
                self._network_metrics.successful_requests += 1

            # 更新性能统计
            self._performance_samples.append(execution_time)
            if len(self._performance_samples) > 1000:
                self._performance_samples = self._performance_samples[-500:]

            if self._performance_samples:
                self._network_metrics.avg_response_time = sum(self._performance_samples) / len(self._performance_samples)

            # 移动到历史记录
            with self._request_lock:
                if request_id in self._active_requests:
                    del self._active_requests[request_id]
                self._request_history[request_id] = response
                while len(self._request_history) > 1000:
                    self._request_history.pop(next(iter(self._request_history)))

            return response

        except Exception as e:
            error_response = NetworkResponse(
                request_id=request_id,
                error=str(e),
                response_time=time.time() - start_time
            )

            self._network_metrics.failed_requests += 1

            with self._request_lock:
                if request_id in self._active_requests:
                    del self._active_requests[request_id]
                self._request_history[request_id] = error_response
                while len(self._request_history) > 1000:
                    self._request_history.pop(next(iter(self._request_history)))

            logger.error(f"Request failed: {e}")
            return error_response

    def _execute_request(self, request: NetworkRequest) -> NetworkResponse:
        """执行实际的网络请求"""
        try:
            if self._session is None:
                return NetworkResponse(
                    request_id=request.request_id,
                    error="HTTP session not initialized"
                )

            import math as _m
            _to = request.timeout
            if _to is None:
                _to = self._config.get("default_timeout", 30.0)
            if isinstance(_to, bool) or not isinstance(_to, (int, float)) or not _m.isfinite(float(_to)) or not (0 < float(_to) <= 300):
                return NetworkResponse(request_id=request.request_id,
                                       error=f"timeout须有限(0,300]秒: {request.timeout!r}")
            self._validate_request_url(request.url)
            _method = request.method.value
            _url = request.url
            _headers = dict(request.headers or {})
            _data, _json = request.data, request.json_data
            response = None
            for _hop in range(6):
                kwargs = {
                    'timeout': float(_to),
                    'stream': True,
                    'headers': _headers,
                    'verify': self._config["enable_ssl_verification"],
                    'allow_redirects': False,
                }
                if request.params and _hop == 0:
                    kwargs['params'] = request.params
                if _data:
                    kwargs['data'] = _data
                if _json:
                    kwargs['json'] = _json
                response = self._session.request(method=_method, url=_url, **kwargs)
                _status = getattr(response, 'status_code', None)
                if _status not in (301, 302, 303, 307, 308):
                    break
                _loc = (response.headers or {}).get('Location') or (response.headers or {}).get('location')
                try:
                    response.close()
                except Exception:
                    pass
                if not _loc:
                    return NetworkResponse(request_id=request.request_id,
                                           error=f"HTTP {_status} redirect without Location")
                if _hop == 5:
                    return NetworkResponse(request_id=request.request_id,
                                           error="redirect次数超限(>5)")
                _next = urljoin(_url, _loc)
                self._validate_request_url(_next)  # 重定向复核 scheme/内网
                if urlparse(_next).hostname != urlparse(_url).hostname:
                    _headers = {k: v for k, v in _headers.items()
                                if str(k).lower() not in ('authorization', 'cookie')}
                if _status == 303 or (_status in (301, 302) and _method == 'POST'):
                    _method, _data, _json = 'GET', None, None
                    _headers = {k: v for k, v in _headers.items()
                                if str(k).lower() not in ('content-type', 'content-length')}
                _url = _next

            # 流式读取封顶10MiB,防响应体无上限物化
            _cap = 10 * 1024 * 1024
            _chunks, _size = [], 0
            if not callable(getattr(response, 'iter_content', None)):
                _raw = response.content or b''
                if len(_raw) > _cap:
                    return NetworkResponse(request_id=request.request_id,
                                           error="响应体超10MiB上限")
                _chunks = [_raw]
            try:
                for _chunk in (response.iter_content(chunk_size=65536) if _chunks == [] else []):
                    if not _chunk:
                        continue
                    _size += len(_chunk)
                    if _size > _cap:
                        return NetworkResponse(request_id=request.request_id,
                                               error="响应体超10MiB上限")
                    _chunks.append(_chunk)
            finally:
                try: response.close()
                except Exception: pass
            _content = b''.join(_chunks)
            _text = _content.decode(response.encoding or 'utf-8', errors='replace')
            # 构建响应对象
            network_response = NetworkResponse(
                request_id=request.request_id,
                status_code=response.status_code,
                headers=dict(response.headers),
                content=_content,
                text=_text,
                timestamp=datetime.now()
            )

            # 尝试解析JSON
            try:
                if response.headers.get('content-type', '').startswith('application/json'):
                    network_response.json_data = json.loads(_text)
            except Exception:
                pass

            # 检查状态码
            if response.status_code >= 400:
                network_response.error = f"HTTP {response.status_code}: {response.reason}"

            return network_response

        except Exception as e:
            return NetworkResponse(
                request_id=request.request_id,
                error=str(e)
            )

    def _get_circuit_breaker(self, host: str) -> CircuitBreaker:
        """获取主机的熔断器"""
        if host not in self._circuit_breakers:
            if len(self._circuit_breakers) >= 1000:
                # 优先淘汰CLOSED,无可淘汰拒绝新建用临时熔断器不入表
                for _h,_cb in list(self._circuit_breakers.items()):
                    if str(getattr(getattr(_cb,'state',None),'value',getattr(_cb,'state',''))).lower() in ('closed','close'):
                        self._circuit_breakers.pop(_h,None); break
                else:
                    return CircuitBreaker(self._circuit_breaker_config)
            self._circuit_breakers[host] = CircuitBreaker(self._circuit_breaker_config)
        return self._circuit_breakers[host]

    @staticmethod
    def _cache_key(request) -> str:
        import hashlib, json as _json
        def norm(v):
            try: return _json.dumps(v,sort_keys=True,default=str)
            except Exception: return repr(v)
        headers={str(k).lower():hashlib.sha256(str(v).encode()).hexdigest() for k,v in (request.headers or {}).items()}
        raw='|'.join([str(request.method),request.url,norm(request.params),norm(headers),norm(request.data),norm(request.json_data)])
        return hashlib.sha256(raw.encode()).hexdigest()
    def _get_from_cache(self, url: str) -> Optional[NetworkResponse]:
        """从缓存获取响应 - 使用统一缓存服务"""
        try:
            if self._unified_cache is None:
                raise RuntimeError("统一缓存服务未初始化")

            cached_entry = self._unified_cache.get(url, namespace=self._cache_namespace)
            if cached_entry is not None:
                response, timestamp = cached_entry
                if is_fresh_dt(timestamp, self._cache_ttl):
                    import copy as _copy; response=_copy.deepcopy(response); response.is_from_cache=True; return response

            return None

        except Exception as e:
            logger.error(f"Error accessing cache: {e}")
            return None

    def _update_cache(self, url: str, response: NetworkResponse) -> None:
        """更新缓存 - 使用统一缓存服务"""
        try:
            if self._unified_cache is None:
                return

            import copy as _cp; cache_entry = (_cp.deepcopy(response), datetime.now())
            self._unified_cache.set(url, cache_entry, ttl=self._cache_ttl, namespace=self._cache_namespace)

        except Exception as e:
            logger.error(f"Error updating cache: {e}")

    def _cleanup_loop(self) -> None:
        """清理循环"""
        try:
            self._perform_cleanup()
            logger.debug("Cleanup operation completed")
        except Exception as e:
            logger.error(f"Error in cleanup loop: {e}")

    def _health_check_loop(self) -> None:
        """健康检查循环"""
        try:
            self._perform_health_check()
            logger.debug("Health check completed")
        except Exception as e:
            logger.error(f"Error in health check loop: {e}")

    def _perform_cleanup(self) -> None:
        """执行清理"""
        try:
            current_time = datetime.now()

            # 清理过期缓存
            with self._cache_lock:
                expired_urls = []
                for url, (response, timestamp) in self._response_cache.items():
                    if current_time - timestamp > self._cache_ttl:
                        expired_urls.append(url)

                for url in expired_urls:
                    del self._response_cache[url]

                if expired_urls:
                    logger.debug(f"Cleaned up {len(expired_urls)} expired cache entries")

            # 清理旧的请求历史
            with self._request_lock:
                cutoff_time = current_time - timedelta(hours=1)
                old_requests = []

                for req_id, response in self._request_history.items():
                    if response.timestamp < cutoff_time:
                        old_requests.append(req_id)

                for req_id in old_requests:
                    del self._request_history[req_id]

                if old_requests:
                    logger.debug(f"Cleaned up {len(old_requests)} old request records")

            self._last_cleanup = current_time

        except Exception as e:
            logger.error(f"Cleanup operation failed: {e}")

    def _perform_health_check(self) -> None:
        """执行健康检查"""
        try:
            # 检查连接池状态
            if self._session:
                # 检查会话是否正常
                pass

            # 检查熔断器状态
            open_circuits = sum(1 for cb in self._circuit_breakers.values()
                                if cb.state == CircuitState.OPEN)

            if open_circuits > 0:
                logger.warning(f"{open_circuits} circuit breakers are open")

            # 更新活跃连接数
            self._network_metrics.active_connections = len(self._active_requests)

        except Exception as e:
            logger.error(f"Health check failed: {e}")

    # 公共接口方法

    def get(self, url: str, **kwargs) -> NetworkResponse:
        """GET请求"""
        return self.make_request(RequestMethod.GET, url, **kwargs)

    def post(self, url: str, **kwargs) -> NetworkResponse:
        """POST请求"""
        return self.make_request(RequestMethod.POST, url, **kwargs)

    def put(self, url: str, **kwargs) -> NetworkResponse:
        """PUT请求"""
        return self.make_request(RequestMethod.PUT, url, **kwargs)

    def delete(self, url: str, **kwargs) -> NetworkResponse:
        """DELETE请求"""
        return self.make_request(RequestMethod.DELETE, url, **kwargs)

    def get_metrics(self) -> NetworkMetrics:
        """获取网络服务指标"""
        with self._service_lock:
            return __import__('copy').deepcopy(self._network_metrics)  # 读时不盖新鲜戳,副本防毒化

    @property
    def metrics(self) -> Dict[str, Any]:
        """获取服务指标（字典格式）"""
        # 重写BaseService的metrics属性以返回字典格式，合并基础指标和网络指标
        base_metrics = super().metrics
        network_metrics_obj = self.get_metrics()

        # 合并基础指标和网络指标
        combined_metrics = base_metrics.copy()
        combined_metrics.update({
            "total_requests": network_metrics_obj.total_requests,
            "successful_requests": network_metrics_obj.successful_requests,
            "failed_requests": network_metrics_obj.failed_requests,
            "cached_requests": network_metrics_obj.cached_requests,
            "avg_response_time": network_metrics_obj.avg_response_time,
            "active_connections": network_metrics_obj.active_connections,
            "circuit_breaker_trips": network_metrics_obj.circuit_breaker_trips,
            "rate_limit_hits": network_metrics_obj.rate_limit_hits,
            "network_last_update": network_metrics_obj.last_update.isoformat()
        })

        return combined_metrics

    def get_circuit_breaker_status(self) -> Dict[str, str]:
        """获取熔断器状态"""
        return {host: cb.state.value for host, cb in self._circuit_breakers.items()}

    def clear_cache(self) -> int:
        """清理缓存(统一缓存命名空间,非死字典)"""
        with self._cache_lock:
            cleared_count = len(self._response_cache)
            self._response_cache.clear()
            if getattr(self,'_unified_cache',None) is not None:
                try:
                    _n = self._unified_cache.clear_namespace(self._cache_namespace)
                    if isinstance(_n,int): cleared_count += _n
                except Exception as e:
                    logger.warning(f"统一缓存清理失败: {e}")
            logger.info(f"Cleared {cleared_count} cache entries")
            return cleared_count

    def _do_health_check(self) -> Dict[str, Any]:
        """执行健康检查"""
        try:
            # 测试网络连接
            connectivity_test = False
            try:
                response = self.get("https://httpbin.org/status/200", timeout=5.0, bypass_cache=True)
                connectivity_test = (response and not response.error)
            except Exception:
                pass

            circuit_status = self.get_circuit_breaker_status()
            open_circuits = sum(1 for state in circuit_status.values() if state == "open")

            return {
                "status": "healthy" if connectivity_test else "degraded",
                "connectivity_test": connectivity_test,
                "active_requests": len(self._active_requests),
                "cached_responses": getattr(self._network_metrics,"cached_requests",0),
                "circuit_breakers": len(self._circuit_breakers),
                "open_circuits": open_circuits,
                "total_requests": self._network_metrics.total_requests,
                "success_rate": (
                    self._network_metrics.successful_requests / self._network_metrics.total_requests * 100 if self._network_metrics.total_requests else None
                ),
                "avg_response_time": self._network_metrics.avg_response_time,
                "uptime_seconds": (datetime.now() - self._start_time).total_seconds()
            }

        except Exception as e:
            return {"status": "error", "error": str(e)}

    def _do_dispose(self) -> None:
        """清理资源"""
        try:
            logger.info("Disposing NetworkService resources...")
            _stop = getattr(self, '_bg_stop', None)
            if _stop is not None:
                _stop.set()
            _t = getattr(self, '_bg_thread', None)
            if _t is not None and _t.is_alive():
                _t.join(timeout=5)
                if _t.is_alive():
                    raise RuntimeError('网络后台线程未确认停止')

            # 关闭会话
            if self._session:
                self._session.close()
                logger.info("HTTP session closed")

            if self._async_session:
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    asyncio.run(self._async_session.close())
                else:
                    raise RuntimeError('异步会话需在事件循环内await关闭,同步dispose未确认')
                self._async_session = None
                logger.info("Async session closed")

            # 清理缓存
            with self._cache_lock:
                self._response_cache.clear()

            # 清理请求历史
            with self._request_lock:
                self._active_requests.clear()
                self._request_history.clear()

            logger.info("NetworkService disposed successfully")

        except Exception as e:
            logger.error(f"Error disposing NetworkService: {e}")
            raise  # 释放失败上抛,基类不置终态可重试


# 便利函数
def create_network_request(method: str, url: str, **kwargs) -> NetworkRequest:
    """创建网络请求的便利函数"""
    import uuid

    return NetworkRequest(
        request_id=str(uuid.uuid4()),
        method=RequestMethod(method.upper()),
        url=url,
        **kwargs
    )
