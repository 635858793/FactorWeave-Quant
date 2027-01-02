from loguru import logger
"""
云端API服务模块

提供云端数据同步、配置管理、任务协调等功能。
"""

import json
import requests
import time
import threading
from typing import Dict, List, Optional, Any, Callable
from datetime import datetime, timedelta
from dataclasses import dataclass, asdict
from urllib.parse import urljoin
import hashlib
import hmac
import base64
from core.bool_parsing import receipt_ok as _receipt_ok
from core.strict_json import strict_json_loads as _strict_json_loads, reject_nonfinite_values as _reject_nonfinite



def _validate_cloud_api_url(api_url) -> str:
    """api_url 强制 https(loopback 除外),拒 userinfo/查询/片段/空白。"""
    if not isinstance(api_url, str) or not api_url.strip() or api_url != api_url.strip():
        raise ValueError('api_url须非空字符串无首尾空白')
    if any(c.isspace() or ord(c) < 32 for c in api_url) or '\\' in api_url:
        raise ValueError('api_url含空白/反斜杠拒绝')
    from urllib.parse import urlparse
    _u = urlparse(api_url)
    if _u.scheme not in ('http', 'https'):
        raise ValueError(f'api_url scheme须http/https: {_u.scheme!r}')
    if _u.username or _u.password or '@' in _u.netloc:
        raise ValueError('api_url不得带userinfo')
    if not _u.hostname:
        raise ValueError('api_url须带host')
    if _u.query or _u.fragment:
        raise ValueError('api_url不得带query/fragment')
    try:
        _port = _u.port
    except ValueError:
        raise ValueError('api_url端口非法')
    _host = _u.hostname.lower()
    _loopback = _host == 'localhost' or _host.endswith('.localhost')
    if not _loopback:
        try:
            import ipaddress
            _loopback = ipaddress.ip_address(_host).is_loopback
        except ValueError:
            _loopback = False
    if _u.scheme != 'https' and not _loopback:
        raise ValueError('api_url非loopback强制https,明文http拒绝')
    return api_url.rstrip('/')

@dataclass
class CloudConfig:
    """云端配置"""
    api_url: str
    api_key: str
    secret_key: str
    timeout: int = 30
    retry_count: int = 3
    sync_interval: int = 300  # 5分钟
    enable_ssl: bool = True
    def __post_init__(self):
        from core.bool_parsing import strict_bool, is_valid_bool_value
        if not is_valid_bool_value(self.enable_ssl):
            raise ValueError('enable_ssl须布尔')
        self.enable_ssl = strict_bool(self.enable_ssl)
        self.api_url = _validate_cloud_api_url(self.api_url)
    def get_auth_headers(self, method: str, path: str, timestamp: str) -> Dict[str, str]:
        """生成认证头"""
        message = f"{method.upper()}{path}{timestamp}"
        signature = hmac.new(
            self.secret_key.encode(),
            message.encode(),
            hashlib.sha256
        ).hexdigest()

        return {
            'Authorization': f'HMAC-SHA256 {self.api_key}:{signature}',
            'X-Timestamp': timestamp,
            'Content-Type': 'application/json'
        }

@dataclass
class SyncTask:
    """同步任务"""
    task_id: str
    task_type: str  # upload, download, sync
    resource_type: str  # config, data, strategy, indicator
    resource_id: str
    payload: Optional[Dict[str, Any]] = None
    status: str = "pending"  # pending, running, completed, failed
    progress: float = 0.0
    created_time: Optional[datetime] = None
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    error_message: Optional[str] = None

    def __post_init__(self):
        if self.created_time is None:
            self.created_time = datetime.now()

class CloudAPIClient:
    """云端API客户端"""

    def __init__(self, config: CloudConfig):
        """
        初始化云端API客户端

        Args:
            config: 云端配置
        """
        self.config = config
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'FactorWeave-Quant /2.0 Cloud Client'
        })

        # 配置SSL验证
        if not config.enable_ssl:
            # R238-NEW-P1-CWE-295 修复 (2026-08-01): 显式告警 + 禁止生产环境禁用 SSL
            # Why: verify=False 时 HMAC 凭据明文传输 (CWE-295, CVSS 5.9), R51 #5 显式记录降级日志
            # Fix: 保留配置兼容测试环境, 但强制显式 warning (不静默) + 环境变量守卫生产环境
            import os as _os
            _env = _os.environ.get('HIKYUU_APP_ENV', 'dev').lower()
            if _env in ('prod', 'production'):
                raise RuntimeError(
                    "cloud_api_service: enable_ssl=False 在生产环境禁用 (CWE-295 拒绝, "
                    "HMAC 凭据明文传输风险). 请配置 enable_ssl=True 或设置 HIKYUU_APP_ENV=dev"
                )
            self.session.verify = False
            logger.warning(
                "[CWE-295 显式降级] cloud_api_service: enable_ssl=False, SSL 验证已禁用, "
                "HMAC 凭据将明文传输. 仅限测试环境, 生产环境必须 enable_ssl=True"
            )

    def _make_request(self, method: str, endpoint: str, data: Optional[Dict] = None, params: Optional[Dict] = None) -> Dict[str, Any]:
        """
        发送API请求

        Args:
            method: HTTP方法
            endpoint: API端点
            data: 请求数据

        Returns:
            响应数据
        """
        # urljoin with a leading-slash endpoint discards any path prefix in
        # api_url (e.g. https://host/prefix + /api/v1 -> https://host/api/v1).
        _base = _validate_cloud_api_url(self.config.api_url)  # 防事后改写绕过
        if not isinstance(endpoint, str) or not endpoint.strip() or '://' in endpoint \
                or endpoint.startswith('//') or '\\' in endpoint \
                or any(c.isspace() for c in endpoint):
            raise ValueError(f'endpoint非法拒绝: {endpoint!r}')
        url = _base + '/' + endpoint.lstrip('/')

        # iter223B: 出站 NaN/Infinity 不得洗进云端数据(服务端回成功也不算)
        if data is not None:
            _reject_nonfinite(data)
        if params is not None:
            _reject_nonfinite(params)
        _rc=self.config.retry_count
        if isinstance(_rc,bool) or not isinstance(_rc,int) or not (1<=_rc<=10):
            raise ValueError('retry_count须1..10整数')
        _to=self.config.timeout
        import math as _m
        if isinstance(_to,bool) or not isinstance(_to,(int,float)) or not _m.isfinite(_to) or not (0<_to<=300):
            raise ValueError(f'timeout须有限0..300秒: {_to!r}')
        # 非幂等方法带稳定幂等键:服务端已处理但回500/断连时重试不重复创建
        import uuid as _uuid
        _idem = _uuid.uuid4().hex if method.upper() in ('POST', 'PATCH') else None
        for attempt in range(_rc):
            try:
                headers = self.config.get_auth_headers(method, endpoint, str(int(time.time())))
                if _idem:
                    headers['Idempotency-Key'] = _idem
                _fn = getattr(self.session, method.lower(), None)
                if _fn is None:
                    raise ValueError(f"不支持的HTTP方法: {method}")
                _kw = {'headers': headers, 'allow_redirects': False,
                       'stream': True, 'timeout': self.config.timeout}
                if method.upper() == 'GET':
                    _kw['params'] = params
                elif method.upper() in ('POST', 'PUT'):
                    _kw['json'] = data
                # 兼容自定义 session 包装器:仅传其签名支持的参数
                # (真实 requests.Session 支持全部,重定向/流式封顶生效)
                try:
                    import inspect as _inspect
                    _sig = _inspect.signature(_fn)
                    if not any(_pp.kind == _inspect.Parameter.VAR_KEYWORD
                               for _pp in _sig.parameters.values()):
                        _kw = {k: v for k, v in _kw.items() if k in _sig.parameters}
                except (TypeError, ValueError):
                    pass
                response = _fn(url, **_kw)

                if 300 <= response.status_code < 400:
                    response.close()
                    raise ValueError(f'云端API重定向拒绝: HTTP {response.status_code}')
                response.raise_for_status()
                _clen = response.headers.get('Content-Length') if response.headers else None
                try:
                    if _clen is not None and int(_clen) > 10 * 1024 * 1024:
                        raise ValueError('云端响应体超10MiB上限')
                except (TypeError, ValueError) as _e:
                    if '超10MiB' in str(_e):
                        raise
                _chunks = []; _total = 0
                for _chunk in response.iter_content(chunk_size=65536):
                    if not _chunk: continue
                    _total += len(_chunk)
                    if _total > 10 * 1024 * 1024:
                        response.close(); raise ValueError('云端响应体超10MiB上限')
                    _chunks.append(_chunk)
                # iter223B: 重复键(success false->true)/NaN 严格拒绝,
                # 上传走 except 返 False、下载返 None,不洗失败为成功
                _body = _strict_json_loads(b''.join(_chunks).decode('utf-8'))
                if not isinstance(_body, dict):
                    raise ValueError(f"云端响应非dict协议错误: {type(_body).__name__}")
                return _body

            except requests.exceptions.HTTPError as e:
                status = e.response.status_code if e.response is not None else None
                logger.warning(f"API请求失败 HTTP {status} (尝试 {attempt + 1}/{self.config.retry_count})")
                if status is not None and 400 <= status < 500 and status != 429:
                    raise  # client errors will not heal by retrying
                if attempt == _rc - 1:
                    raise
                time.sleep(2 ** attempt)
            except requests.exceptions.RequestException as e:
                logger.warning(
                    f"API请求失败 (尝试 {attempt + 1}/{self.config.retry_count}): {e}")
                if attempt == _rc - 1:
                    raise
                time.sleep(2 ** attempt)  # 指数退避

    def upload_config(self, config_data: Dict[str, Any]) -> bool:
        """上传配置"""
        try:
            response = self._make_request(
                'POST', '/api/v1/config', config_data)
            return _receipt_ok(response)
        except Exception as e:
            logger.error(f"上传配置失败: {e}")
            return False

    def download_config(self) -> Optional[Dict[str, Any]]:
        """下载配置"""
        try:
            response = self._make_request('GET', '/api/v1/config')
            if not _receipt_ok(response) or not isinstance(response.get('data'), dict) or not response.get('data'):
                logger.error(f"下载配置服务端失败/缺data: {response.get('error')}")
                return None
            return response['data']
        except Exception as e:
            logger.error(f"下载配置失败: {e}")
            return None

    def upload_strategy(self, strategy_data: Dict[str, Any]) -> bool:
        """上传策略"""
        try:
            response = self._make_request(
                'POST', '/api/v1/strategies', strategy_data)
            return _receipt_ok(response)
        except Exception as e:
            logger.error(f"上传策略失败: {e}")
            return False

    def download_strategies(self) -> Optional[List[Dict[str, Any]]]:
        """下载策略列表；失败返回 None（与真实空列表区分）。"""
        try:
            response = self._make_request('GET', '/api/v1/strategies')
            if not _receipt_ok(response) or not isinstance(response.get('data'), list) or not response.get('data'):
                logger.error(f"下载策略服务端失败/缺data: {response.get('error')}")
                return None
            return response['data']
        except Exception as e:
            logger.error(f"下载策略失败: {e}")
            return None

    def upload_indicator(self, indicator_data: Dict[str, Any]) -> bool:
        """上传指标"""
        try:
            response = self._make_request(
                'POST', '/api/v1/indicators', indicator_data)
            return _receipt_ok(response)
        except Exception as e:
            logger.error(f"上传指标失败: {e}")
            return False

    def download_indicators(self) -> Optional[List[Dict[str, Any]]]:
        """下载指标列表；失败返回 None（与真实空列表区分）。"""
        try:
            response = self._make_request('GET', '/api/v1/indicators')
            if not _receipt_ok(response) or not isinstance(response.get('data'), list) or not response.get('data'):
                logger.error(f"下载指标服务端失败/缺data: {response.get('error')}")
                return None
            return response['data']
        except Exception as e:
            logger.error(f"下载指标失败: {e}")
            return None

    def sync_data(self, data_type: str, last_sync: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
        """同步数据"""
        try:
            params = {'type': data_type}
            if last_sync:
                params['since'] = last_sync.isoformat()

            response = self._make_request('GET', '/api/v1/sync', params=params)
            if not _receipt_ok(response) or not isinstance(response.get('data'), dict) or not response.get('data'):
                logger.error("同步数据服务端失败/缺data")
                return None
            return response['data']
        except Exception as e:
            logger.error(f"同步数据失败: {e}")
            return None

    def get_server_status(self) -> Optional[Dict[str, Any]]:
        """获取服务器状态"""
        try:
            response = self._make_request('GET', '/api/v1/status')
            if not _receipt_ok(response) or not isinstance(response.get('data'), dict) or not response.get('data'):
                logger.error("服务器状态服务端失败/缺data")
                return None
            return response['data']
        except Exception as e:
            logger.error(f"获取服务器状态失败: {e}")
            return None

class CloudSyncManager:
    """云端同步管理器"""

    def __init__(self, config: CloudConfig):
        """
        初始化云端同步管理器

        Args:
            config: 云端配置
        """
        self.config = config
        self.client = CloudAPIClient(config)
        self.sync_tasks: List[SyncTask] = []
        self.running = False
        self.sync_thread = None
        self._stop_event = threading.Event()
        self._start_lock = threading.Lock()
        self.last_sync_time = None

        # 回调函数
        self.sync_callbacks: List[Callable] = []

    def add_sync_callback(self, callback: Callable):
        """添加同步回调"""
        if callback not in self.sync_callbacks and len(self.sync_callbacks) < 128:
            self.sync_callbacks.append(callback)

    def start_sync(self) -> bool:
        """启动自动同步;旧线程未真停时拒绝启动,防双循环。"""
        with self._start_lock:
            if self.sync_thread is not None and self.sync_thread.is_alive():
                if self.running:
                    return True
                logger.error("云同步旧线程尚未停止,拒绝启动第二循环")
                return False
            self._stop_event.clear()
            self.running = True
            self.sync_thread = threading.Thread(
                target=self._sync_loop, daemon=True)
            self.sync_thread.start()
            logger.info("云端同步服务已启动")
            return True

    def stop_sync(self, timeout: float = 10) -> bool:
        """停止自动同步;线程未真结束不报已停止(假完成)。"""
        self.running = False
        self._stop_event.set()
        if self.sync_thread:
            self.sync_thread.join(timeout=timeout)
            if self.sync_thread.is_alive():
                logger.error("云同步线程超时未停止,仍在运行")
                return False
        logger.info("云端同步服务已停止")
        return True

    def _sync_loop(self):
        """同步循环"""
        while self.running:
            try:
                # 执行同步任务
                self._execute_sync_tasks()

                # 自动同步
                if self._should_auto_sync():
                    self._auto_sync()

                self._stop_event.wait(60)  # 可中断等待,停机不假等60s

            except Exception as e:
                logger.error(f"同步循环错误: {e}")
                self._stop_event.wait(60)

    def _should_auto_sync(self) -> bool:
        """判断是否应该自动同步"""
        if not self.last_sync_time:
            return True

        elapsed = (datetime.now() - self.last_sync_time).total_seconds()
        _si=self.config.sync_interval
        if isinstance(_si,bool) or not isinstance(_si,(int,float)) or _si!=_si or abs(_si)==float('inf') or _si<=0:
            return False
        return elapsed < -60 or elapsed >= _si

    def _auto_sync(self):
        """自动同步"""
        try:
            results = [self.sync_config(), self.sync_strategies(), self.sync_indicators()]
            if not all(results):
                logger.warning(f"自动同步部分失败: {results}，不推进 last_sync_time")
                return
            self.last_sync_time = datetime.now()
            logger.info("自动同步完成")

        except Exception as e:
            logger.error(f"自动同步失败: {e}")

    def sync_config(self) -> bool:
        """同步配置"""
        try:
            # 下载云端配置
            cloud_config = self.client.download_config()
            if not cloud_config:
                return False  # None/空dict/空list均判失败,不报同步成功
            if not self.sync_callbacks:
                logger.error('云同步无回调应用数据,不得报成功')
                return False
            if True:  # 真实空配置也要回调清空,不跳过
                _cb_ok = True
                # 触发配置更新回调
                for callback in self.sync_callbacks:
                    try:
                        _r = callback('config_updated', cloud_config)
                        if not _receipt_ok(_r, none_ok=True): _cb_ok = False
                    except Exception as e:
                        logger.error(f"配置更新回调失败: {e}")
                        _cb_ok = False
                if not _cb_ok:
                    return False  # 回调未应用 != 同步成功,不推进last_sync_time

            return True

        except Exception as e:
            logger.error(f"同步配置失败: {e}")
            return False

    def sync_strategies(self) -> bool:
        """同步策略"""
        try:
            # 下载云端策略
            cloud_strategies = self.client.download_strategies()
            if not cloud_strategies:
                return False  # None/空dict/空list均判失败,不报同步成功
            if not self.sync_callbacks:
                logger.error('云同步无回调应用数据,不得报成功')
                return False
            if True:
                _cb_ok = True
                # 触发策略更新回调
                for callback in self.sync_callbacks:
                    try:
                        _r = callback('strategies_updated', cloud_strategies)
                        if not _receipt_ok(_r, none_ok=True): _cb_ok = False
                    except Exception as e:
                        logger.error(f"策略更新回调失败: {e}")
                        _cb_ok = False
                if not _cb_ok:
                    return False

            return True

        except Exception as e:
            logger.error(f"同步策略失败: {e}")
            return False

    def sync_indicators(self) -> bool:
        """同步指标"""
        try:
            # 下载云端指标
            cloud_indicators = self.client.download_indicators()
            if not cloud_indicators:
                return False  # None/空dict/空list均判失败,不报同步成功
            if not self.sync_callbacks:
                logger.error('云同步无回调应用数据,不得报成功')
                return False
            if True:
                _cb_ok = True
                # 触发指标更新回调
                for callback in self.sync_callbacks:
                    try:
                        _r = callback('indicators_updated', cloud_indicators)
                        if not _receipt_ok(_r, none_ok=True): _cb_ok = False
                    except Exception as e:
                        logger.error(f"指标更新回调失败: {e}")
                        _cb_ok = False
                if not _cb_ok:
                    return False

            return True

        except Exception as e:
            logger.error(f"同步指标失败: {e}")
            return False

    def _execute_sync_tasks(self):
        """执行同步任务"""
        pending_tasks = [
            task for task in self.sync_tasks if task.status == "pending"]

        for task in pending_tasks:
            if self._stop_event.is_set():
                logger.info("云同步停止中,剩余pending任务不再执行")
                break
            try:
                task.status = "running"
                task.start_time = datetime.now()

                if task.task_type == "upload":
                    self._execute_upload_task(task)
                elif task.task_type == "download":
                    self._execute_download_task(task)
                elif task.task_type == "sync":
                    self._execute_sync_task(task)
                else:
                    raise ValueError(f"不支持的任务类型: {task.task_type}")

                task.status = "completed"
                task.end_time = datetime.now()
                task.progress = 100.0

            except Exception as e:
                logger.error(f"执行同步任务失败: {e}")
                task.status = "failed"
                task.error_message = str(e)
                task.end_time = datetime.now()

    def _execute_upload_task(self, task: SyncTask):
        """执行上传任务；必须携带真实 payload，绝不上传模拟数据。"""
        if not isinstance(task.payload, dict) or not task.payload:
            raise ValueError("上传任务缺少真实 payload，拒绝上传模拟/空数据")
        data = {"id": task.resource_id, "type": task.resource_type, "data": task.payload}
        if task.resource_type == "config":
            success = self.client.upload_config(data)
        elif task.resource_type == "strategy":
            success = self.client.upload_strategy(data)
        elif task.resource_type == "indicator":
            success = self.client.upload_indicator(data)
        else:
            raise ValueError(f"不支持的资源类型: {task.resource_type}")
        if not _receipt_ok(success):
            raise Exception("上传失败(回执未确认)")

    def _execute_download_task(self, task: SyncTask):
        """执行下载任务"""
        _rt = {'strategy': 'strategies', 'indicator': 'indicators'}.get(
            task.resource_type, task.resource_type)
        if _rt == "config":
            data = self.client.download_config()
        elif _rt == "strategies":
            data = self.client.download_strategies()
        elif _rt == "indicators":
            data = self.client.download_indicators()
        else:
            raise ValueError(f"不支持的资源类型: {task.resource_type}")

        if not data:
            raise Exception("下载失败(空dict/list不报completed)")
        if not self.sync_callbacks:
            raise Exception("下载完成但无回调应用数据,不得报完成")

        # 触发下载完成回调:回调失败必须传播,不得假完成
        _cb_errors = []
        for callback in self.sync_callbacks:
            try:
                if not _receipt_ok(callback(f'{task.resource_type}_downloaded', data), none_ok=True):
                    _cb_errors.append('callback receipt not ok')
            except Exception as e:
                logger.error(f"下载回调失败: {e}")
                _cb_errors.append(str(e))
        if _cb_errors:
            raise Exception(f"下载回调失败({len(_cb_errors)}个): {_cb_errors[0]}")

    def _execute_sync_task(self, task: SyncTask):
        """执行同步任务"""
        _rt = {'strategy': 'strategies', 'indicator': 'indicators'}.get(
            task.resource_type, task.resource_type)
        if _rt == "config":
            ok = self.sync_config()
        elif _rt == "strategies":
            ok = self.sync_strategies()
        elif _rt == "indicators":
            ok = self.sync_indicators()
        else:
            ok = False
        if not _receipt_ok(ok):
            raise Exception(f"同步失败: {task.resource_type}")

    def submit_upload_task(self, resource_type: str, resource_id: str,
                           payload: Optional[Dict[str, Any]] = None) -> str:
        """提交上传任务；payload 必填（真实数据），无 payload 直接拒绝。"""
        if not isinstance(payload, dict) or not payload:
            raise ValueError("submit_upload_task 需要非空真实 payload")
        task = SyncTask(
            task_id=f"upload_{resource_type}_{resource_id}_{__import__('uuid').uuid4().hex[:12]}",
            task_type="upload",
            resource_type=resource_type,
            resource_id=resource_id,
            payload=__import__('copy').deepcopy(payload),
        )

        if len([t for t in self.sync_tasks if t.status=='pending'])>=1000:
            raise ValueError('pending任务超上限')
        self.sync_tasks.append(task)
        self._prune_sync_tasks()
        logger.info(f"提交上传任务: {task.task_id}")
        return task.task_id

    def submit_download_task(self, resource_type: str, resource_id: str = "all") -> str:
        """提交下载任务"""
        task = SyncTask(
            task_id=f"download_{resource_type}_{resource_id}_{__import__('uuid').uuid4().hex[:12]}",
            task_type="download",
            resource_type=resource_type,
            resource_id=resource_id
        )

        if len([t for t in self.sync_tasks if t.status=='pending'])>=1000:
            raise ValueError('pending任务超上限')
        self.sync_tasks.append(task)
        self._prune_sync_tasks()
        logger.info(f"提交下载任务: {task.task_id}")
        return task.task_id

    def _prune_sync_tasks(self, cap=1000):
        # 终态任务限长+清payload,活跃任务不淘汰
        for t in self.sync_tasks:
            if t.status in ('completed', 'failed', 'cancelled'):
                t.payload = None
        while len(self.sync_tasks) > cap:
            _i = next((i for i, t in enumerate(self.sync_tasks)
                       if t.status in ('completed', 'failed', 'cancelled')), None)
            if _i is None:
                break
            self.sync_tasks.pop(_i)

    def get_task_status(self, task_id: str) -> Optional[SyncTask]:
        """获取任务状态"""
        for task in self.sync_tasks:
            if task.task_id == task_id:
                return __import__('copy').deepcopy(task)
        return None

    def get_sync_status(self) -> Dict[str, Any]:
        """获取同步状态"""
        return {
            "running": bool(self.running and self.sync_thread is not None and self.sync_thread.is_alive()),
            "thread_alive": bool(self.sync_thread is not None and self.sync_thread.is_alive()),
            "stopping": bool(not self.running and self.sync_thread is not None and self.sync_thread.is_alive()),
            "last_sync": self.last_sync_time.isoformat() if self.last_sync_time else None,
            "pending_tasks": len([t for t in self.sync_tasks if t.status == "pending"]),
            "running_tasks": len([t for t in self.sync_tasks if t.status == "running"]),
            "completed_tasks": len([t for t in self.sync_tasks if t.status == "completed"]),
            "failed_tasks": len([t for t in self.sync_tasks if t.status == "failed"])
        }

class CloudAPIService:
    """云端API服务主类"""

    def __init__(self, config: CloudConfig):
        """
        初始化云端API服务

        Args:
            config: 云端配置
        """
        self.config = config
        self.client = CloudAPIClient(config)
        self.sync_manager = CloudSyncManager(config)

    def start_service(self) -> bool:
        """启动服务"""
        ok = self.sync_manager.start_sync()
        if ok:
            logger.info("云端API服务已启动")
        return ok

    def stop_service(self) -> bool:
        """停止服务;未真停不报已停止"""
        return self.sync_manager.stop_sync()
        logger.info("云端API服务已停止")

    def test_connection(self) -> bool:
        """测试连接"""
        try:
            status = self.client.get_server_status()
            return status.get('status') == 'online'
        except Exception as e:
            logger.error(f"连接测试失败: {e}")
            return False

    def get_service_info(self) -> Dict[str, Any]:
        """获取服务信息"""
        return {
            "api_url": self.config.api_url,
            "connected": self.test_connection(),
            "sync_status": self.sync_manager.get_sync_status()
        }
