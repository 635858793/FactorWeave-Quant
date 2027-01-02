"""
HTTP API插件模板

提供基于HTTP REST API的数据源插件标准实现，包括：
- requests.Session连接池复用
- 智能重试机制（指数退避）
- API限流处理
- 响应缓存
- 请求签名支持

适用于大多数基于HTTP API的数据源（如交易所API、金融数据API等）
"""

from typing import Dict, List, Optional, Any
from abc import abstractmethod
import time
import hashlib
import hmac
from datetime import datetime, timedelta
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from loguru import logger

from .base_plugin_template import BasePluginTemplate
from core.plugin_types import AssetType, DataType
from core.cache_freshness import is_fresh_ts
from plugins.http_response_cap import response_json_capped


class HTTPAPIPluginTemplate(BasePluginTemplate):
    """
    HTTP API插件模板

    提供基于HTTP REST API的标准实现
    """

    def __init__(self):
        """初始化HTTP API插件"""
        super().__init__()

        # HTTP Session（连接池）
        self.session = None

        # 默认配置（子类可覆盖）
        self.DEFAULT_HTTP_CONFIG = {
            'base_url': '',
            'api_key': '',
            'api_secret': '',
            'timeout': 30,
            'max_retries': 3,
            'retry_backoff_factor': 0.5,
            'pool_connections': 10,
            'pool_maxsize': 10,
            'cache_enabled': True,
            'cache_ttl': 300,  # 缓存5分钟
            'rate_limit_per_minute': 1200,
        }

        # 合并配置
        self.DEFAULT_CONFIG.update(self.DEFAULT_HTTP_CONFIG)

        # 缓存
        self._cache = {}
        self._cache_timestamps = {}

        # 限流
        self._request_times = []
        self._rate_limit = 1200  # 默认每分钟1200次

    def _get_default_config(self) -> Dict[str, Any]:
        """获取默认配置"""
        config = super()._get_default_config()
        # 在__init__期间，DEFAULT_HTTP_CONFIG可能还未定义，使用默认值
        if hasattr(self, 'DEFAULT_HTTP_CONFIG'):
            config.update(self.DEFAULT_HTTP_CONFIG)
        else:
            # 提供默认的HTTP配置
            config.update({
                'base_url': '',
                'api_key': '',
                'api_secret': '',
                'timeout': 30,
                'max_retries': 3,
                'retry_backoff_factor': 0.5,
                'pool_connections': 10,
                'pool_maxsize': 10,
                'cache_enabled': True,
                'cache_ttl': 300,
                'rate_limit_per_minute': 1200,
            })
        return config

    def _check_dependencies(self) -> bool:
        """检查依赖"""
        try:
            import requests
            return True
        except ImportError:
            self.logger.error("requests 库未安装")
            return False

    def _validate_config(self) -> bool:
        """验证配置"""
        if not super()._validate_config():
            return False

        # 验证base_url
        if not self.config.get('base_url'):
            self.logger.error("base_url 未配置")
            return False

        # 验证限流配置
        self._rate_limit = self.config.get('rate_limit_per_minute', 1200)
        if isinstance(self._rate_limit, bool) or not isinstance(self._rate_limit, int) or self._rate_limit <= 0:
            self.logger.error("rate_limit_per_minute 必须大于0")
            return False

        return True

    def _establish_connection(self) -> bool:
        """建立HTTP连接"""
        try:
            # 创建Session（连接池）
            self.session = requests.Session()

            # 配置连接池
            pool_connections = self.config.get('pool_connections', 10)
            pool_maxsize = self.config.get('pool_maxsize', 10)

            # 配置重试策略
            max_retries = self.config.get('max_retries', 3)
            retry_backoff_factor = self.config.get('retry_backoff_factor', 0.5)

            retry_strategy = Retry(
                total=max_retries,
                backoff_factor=retry_backoff_factor,
                status_forcelist=[429, 500, 502, 503, 504],
                allowed_methods=["HEAD", "GET", "OPTIONS"]  # urllib3>=2已移除method_whitelist;POST非幂等不自动重试
            )

            adapter = HTTPAdapter(
                pool_connections=pool_connections,
                pool_maxsize=pool_maxsize,
                max_retries=retry_strategy
            )

            self.session.mount("http://", adapter)
            self.session.mount("https://", adapter)

            # 设置默认headers
            self.session.headers.update(self._get_default_headers())

            # 测试连接
            return self._test_connection()

        except Exception as e:
            self.logger.error(f"建立HTTP连接失败: {e}")
            return False

    @abstractmethod
    def _get_default_headers(self) -> Dict[str, str]:
        """
        获取默认请求头

        子类应实现此方法，返回特定API所需的headers

        Returns:
            Dict[str, str]: 请求头字典
        """
        return {
            'User-Agent': f'FactorWeave-Quant/{self.version}',
            'Content-Type': 'application/json',
            'Accept': 'application/json'
        }

    @abstractmethod
    def _test_connection(self) -> bool:
        """
        测试连接

        子类应实现此方法，执行简单的API测试请求

        Returns:
            bool: 测试是否成功(基类未实现探针,默认未验证=False)
        """
        return False

    def _perform_health_check(self) -> bool:
        """执行健康检查"""
        if not self.session:
            return False

        return self._test_connection()

    def _cleanup(self):
        """清理资源"""
        if self.session:
            self.session.close()
            self.session = None

        # 清理缓存
        self._cache.clear()
        self._cache_timestamps.clear()

    @staticmethod
    def _result_ok(result) -> bool:
        """响应回执全标记互核:success=0/ok=False/errors/degraded/error_message/
        业务码非0 一律不计成功不入正缓存;无标记数据载荷才按载荷成功。"""
        if result is None or result == [] or result == {} or result == "":
            return False
        if isinstance(result, dict):
            if result.get('error_message'):
                return False
            for _k in ('code', 'retCode'):
                if _k in result and result.get(_k) is not None:
                    _v = result.get(_k)
                    if isinstance(_v, bool):
                        return False
                    _ok_codes = ('0', '200', '00000') if _k == 'code' else ('0',)
                    _norm = str(int(_v)) if isinstance(_v, float) and _v == int(_v) else str(_v).strip()
                    if _norm not in _ok_codes:
                        return False
            _probe = dict(result)
            # 数值/字符串200状态是HTTP语义成功,归一后交receipt_ok互核其余标记
            if _probe.get('status') in (200, '200'):
                _probe['status'] = 'ok'
            from core.bool_parsing import receipt_ok
            return receipt_ok(_probe, payload_ok=True)
        from core.bool_parsing import receipt_ok
        return receipt_ok(result, payload_ok=True)

    def _request(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict] = None,
        data: Optional[Dict] = None,
        headers: Optional[Dict] = None,
        signed: bool = False,
        use_cache: bool = True
    ) -> Optional[Dict]:
        """
        执行HTTP请求

        Args:
            method: HTTP方法（GET, POST等）
            endpoint: API端点
            params: URL参数
            data: 请求体数据
            headers: 额外的headers
            signed: 是否需要签名
            use_cache: 是否使用缓存

        Returns:
            Optional[Dict]: 响应数据，失败返回None
        """
        if not self.session:
            self.logger.error("Session未初始化")
            return None
        from core.bool_parsing import strict_bool as _strict_bool
        # 字符串"false"/垃圾值不得因真值启用缓存或签名(fail-closed)
        use_cache = _strict_bool(use_cache)
        signed = _strict_bool(signed)
        _cache_enabled = _strict_bool(self.config.get('cache_enabled', True))

        try:
            # 限流检查
            self._rate_limit_check()

            # 构建完整URL
            url = f"{self.config['base_url']}{endpoint}"

            # 缓存检查（仅GET请求）
            if method.upper() == 'GET' and use_cache and _cache_enabled:
                cached_data = self._get_cached(url, params, method=method, headers=headers, data=data)
                if cached_data is not None:
                    return cached_data

            # 签名（如果需要）
            if signed:
                params = self._sign_request(method, endpoint, params, data)

            # 合并headers
            request_headers = self.session.headers.copy()
            if headers:
                request_headers.update(headers)

            # 发送请求
            start_time = time.time()

            response = self.session.request(
                method=method,
                url=url,
                params=params,
                json=data,
                headers=request_headers,
                timeout=self.config.get('timeout', 30), stream=True
            , allow_redirects=False)

            response_time = time.time() - start_time

            # 检查响应状态
            if 300 <= response.status_code < 400:
                raise Exception(f'重定向拒绝(不跟随3xx): HTTP {response.status_code}')
            response.raise_for_status()

            # 解析响应
            result = response_json_capped(response)  # 流式封顶10MiB

            _is_ok = self._result_ok(result)
            if method.upper() == 'GET' and use_cache and _cache_enabled and _is_ok:
                self._set_cached(url, params, result, method=method, headers=headers, data_body=data)

            # 记录统计:错误/降级回执不记成功
            self._record_request(success=_is_ok, response_time=response_time)

            return result

        except requests.exceptions.HTTPError as e:
            self.logger.error(f"HTTP错误 {method} {endpoint}: {e}")
            self._record_request(success=False)
            self._handle_http_error(e)
            return None

        except requests.exceptions.RequestException as e:
            self.logger.error(f"请求异常 {method} {endpoint}: {e}")
            self._record_request(success=False)
            return None

        except Exception as e:
            self.logger.error(f"未知错误 {method} {endpoint}: {e}")
            self._record_request(success=False)
            return None

    def _rate_limit_check(self):
        """限流检查"""
        current_time = time.time()

        # 清理1分钟前的请求记录
        self._request_times = [
            t for t in self._request_times
            if current_time - t < 60
        ]

        # 检查是否超过限流
        if len(self._request_times) >= self._rate_limit:
            # 计算需要等待的时间
            oldest_request = self._request_times[0]
            wait_time = 60 - (current_time - oldest_request)

            if wait_time > 0:
                self.logger.warning(f"触发限流，等待 {wait_time:.2f} 秒")
                time.sleep(wait_time)

        # 记录本次请求时间
        self._request_times.append(current_time)

    @abstractmethod
    def _sign_request(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict] = None,
        data: Optional[Dict] = None
    ) -> Dict:
        """
        请求签名

        子类应实现此方法，根据特定API的签名规则进行签名

        Args:
            method: HTTP方法
            endpoint: API端点
            params: URL参数
            data: 请求体数据

        Returns:
            Dict: 签名后的参数（通常包括signature, timestamp等）
        """
        # 默认实现：无签名
        return params or {}

    def _handle_http_error(self, error: requests.exceptions.HTTPError):
        """
        处理HTTP错误

        Args:
            error: HTTP错误对象
        """
        status_code = error.response.status_code

        if status_code == 429:
            # 限流错误
            self.logger.warning("API限流，降低健康度")
            self._health_score = max(0.0, (self._health_score or 0.0) - 0.3)

        elif status_code == 401 or status_code == 403:
            # 认证错误
            self.logger.error("API认证失败，请检查API密钥")
            self._health_score = 0.0

        elif status_code >= 500:
            # 服务器错误
            self.logger.error("API服务器错误")
            self._health_score = max(0.0, (self._health_score or 0.0) - 0.2)

    def _get_cached(self, url: str, params: Optional[Dict] = None, method='GET', headers=None, data=None) -> Optional[Dict]:
        """获取缓存数据"""
        cache_key = self._generate_cache_key(url, params, method, headers, data)

        if cache_key in self._cache:
            timestamp = self._cache_timestamps.get(cache_key, 0)
            cache_ttl = self.config.get('cache_ttl', 300)

            if is_fresh_ts(timestamp, cache_ttl):
                if not self._result_ok(self._cache[cache_key]):
                    del self._cache[cache_key]
                    del self._cache_timestamps[cache_key]
                    return None  # 错误/降级缓存毒化条目不交付
                self.logger.debug(f"缓存命中: {cache_key}")
                return __import__('copy').deepcopy(self._cache[cache_key])
            else:
                # 缓存过期
                del self._cache[cache_key]
                del self._cache_timestamps[cache_key]

        return None

    def _set_cached(self, url: str, params: Optional[Dict], data: Dict, method='GET', headers=None, data_body=None, **kw):
        """设置缓存"""
        if not self._result_ok(data):
            return  # 错误/降级回执不入正缓存(直调亦然)
        cache_key = self._generate_cache_key(url, params, method, headers, data_body)
        self._cache[cache_key] = __import__('copy').deepcopy(data)
        self._cache_timestamps[cache_key] = time.time()

        # 限制缓存大小（LRU）
        if len(self._cache) > 1000:
            # 删除最旧的10%
            sorted_keys = sorted(
                self._cache_timestamps.keys(),
                key=lambda k: self._cache_timestamps[k]
            )
            for key in sorted_keys[:100]:
                del self._cache[key]
                del self._cache_timestamps[key]

    def _generate_cache_key(self, url: str, params: Optional[Dict] = None, method='GET', headers=None, data=None) -> str:
        """缓存键含method/headers摘要/body,剔除签名时变字段防查写不一致"""
        import hashlib as _hl, json as _json
        _p = {k: v for k, v in (params or {}).items()
              if str(k).lower() not in ('signature', 'sign', 'timestamp', 'recvwindow')}
        _h = _hl.sha256(_json.dumps(headers or {}, sort_keys=True, default=str).encode()).hexdigest()[:12]
        # 账户指纹:config api_key+session默认认证头哈希入键,切换账号不串缓存(不落明文)
        _auth = {str(k).lower(): str(v) for k, v in dict(getattr(getattr(self, 'session', None), 'headers', {}) or {}).items()
                 if str(k).lower() in ('x-api-key', 'authorization', 'api-key', 'apikey')}
        _acct = _hl.sha256(_json.dumps(
            {'api_key': str((getattr(self, 'config', {}) or {}).get('api_key') or ''),
             'base_url': str((getattr(self, 'config', {}) or {}).get('base_url') or ''),
             'auth_headers': _auth}, sort_keys=True).encode()).hexdigest()[:12]
        _b = _hl.sha256(_json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()[:12] if data else ''
        param_str = _hl.sha256(_json.dumps(_p, sort_keys=True, default=str).encode()).hexdigest()[:16]  # 参数注入不碰撞
        return f"{method.upper()} {url}?{param_str}#h={_h}#b={_b}#a={_acct}"

    def _generate_signature(self, message: str, secret: str) -> str:
        """
        生成HMAC-SHA256签名

        Args:
            message: 待签名消息
            secret: 密钥

        Returns:
            str: 签名（hex格式）
        """
        return hmac.new(
            secret.encode('utf-8'),
            message.encode('utf-8'),
            hashlib.sha256
        ).hexdigest()


# 使用示例
if __name__ == "__main__":
    # 子类应继承并实现抽象方法
    pass
