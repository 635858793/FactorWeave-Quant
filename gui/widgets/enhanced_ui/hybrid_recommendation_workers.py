"""
混合推荐异步工作线程

包含处理混合推荐API调用的异步工作线程类
"""

import json
import os
import requests
import time
from typing import Dict, Any, List, Optional

from PyQt5.QtCore import QRunnable, QThread, QObject, pyqtSignal, QTimer
from loguru import logger

# API服务器地址配置
API_BASE_URL = "http://localhost:8000"
API_TIMEOUT = 30  # API超时时间（秒）

def validate_api_base_url(url):
    """API基础URL校验:http/https+host,无userinfo/query/fragment/路径。"""
    from urllib.parse import urlparse
    if not isinstance(url, str) or not url.strip():
        raise ValueError('API URL须非空字符串')
    _p = urlparse(url.strip())
    if _p.scheme not in ('http', 'https') or not _p.hostname:
        raise ValueError(f'API URL非法: {url!r}')
    if _p.username or _p.password or _p.query or _p.fragment:
        raise ValueError('API URL不得含userinfo/query/fragment')
    if _p.path not in ('', '/'):
        raise ValueError(f'API URL不得含路径: {_p.path!r}')
    try:
        _port = _p.port
    except ValueError:
        raise ValueError(f'API URL端口非法: {url!r}')
    if _port is not None and not (1 <= _port <= 65535):
        raise ValueError('API URL端口须1..65535')
    return url.strip().rstrip('/')


def _request_capped_json(method, url, **kwargs):
    """封顶读取JSON;重定向逐跳复验且只允许同源,最多3跳。"""
    from urllib.parse import urljoin, urlparse
    from plugins.http_response_cap import response_json_capped, response_text_capped
    _origin = urlparse(url)
    _cur = url
    for _hop in range(4):
        _resp = requests.request(method, _cur, timeout=API_TIMEOUT,
                                 allow_redirects=False, stream=True, **kwargs)
        if _resp.status_code in (301, 302, 303, 307, 308):
            _loc = _resp.headers.get('Location')
            _resp.close()
            if not _loc or _hop == 3:
                return _resp.status_code, None, '重定向无Location/超3跳'
            _next = urljoin(_cur, _loc)
            _np = urlparse(_next)
            if (_np.scheme, _np.netloc) != (_origin.scheme, _origin.netloc):
                return _resp.status_code, None, '重定向跨源拒绝'
            validate_api_base_url(f'{_np.scheme}://{_np.netloc}')
            _cur = _next
            if _resp.status_code == 303:
                method = 'GET'; kwargs.pop('json', None)
            continue
        if _resp.status_code != 200:
            try:
                _txt = response_text_capped(_resp, cap=65536)
            except Exception:
                _txt = ''
            return _resp.status_code, None, _txt
        return 200, response_json_capped(_resp), None
    return 0, None, '重定向超限'


def _strict_count(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def get_api_base_url():
    """获取API基础URL，从配置服务加载"""
    try:
        from core.services.config_service import ConfigService
        from core.containers import get_service_container
        container = get_service_container()
        config_service = container.resolve(ConfigService)
        logger.info("从服务容器获取配置服务成功")

        api_url = validate_api_base_url(
            config_service.get('hybrid_api.url', 'http://localhost:8000'))
        logger.info(f"从配置加载API地址: {api_url}")
        return api_url
    except Exception as e:
        logger.warning(f"无法从配置服务获取API地址，使用默认值: {e}")
        return API_BASE_URL

def update_api_base_url():
    """更新全局API基础URL"""
    global API_BASE_URL
    API_BASE_URL = get_api_base_url()
    logger.info(f"API基础URL已更新为: {API_BASE_URL}")

def normalize_recommendation(rec):
    """引擎条目映射:身份别名互核,分数有限,计数真int非负,冲突拒绝。"""
    if not isinstance(rec, dict):
        return None
    meta = rec.get('metadata') if isinstance(rec.get('metadata'), dict) else {}
    _ids = [str(rec[k]).strip() for k in ('stock_code', 'symbol', 'code')
            if rec.get(k) is not None and str(rec[k]).strip()]
    if len(set(_ids)) > 1:
        return None
    code = _ids[0] if _ids else (rec.get('title') or rec.get('id'))
    if not code or not isinstance(code, (str, int)) or isinstance(code, bool):
        return None
    _score = rec.get('score')
    if _score is not None:
        import math as _m
        if isinstance(_score, bool) or not isinstance(_score, (int, float)) or not _m.isfinite(_score):
            return None
        _score = float(_score)
    for _ck in ('count', 'rank', 'total', 'recommendation_count'):
        if _ck in rec and rec[_ck] is not None and _strict_count(rec[_ck]) is None:
            return None
    _src_meta = meta.get('source'); _src = rec.get('source')
    _degraded = bool(_src_meta and _src and str(_src_meta) != str(_src))
    _out = {**rec, 'id': str(rec.get('id') or code), 'title': str(code),
            'description': rec.get('reason') or rec.get('description') or '',
            'source': _src_meta or _src or 'unknown', 'score': _score}
    if _degraded:
        _out['degraded'] = True
    return _out


def parse_hybrid_response(data):
    """返回 (recommendations, error_or_None);标记strict互核,坏项计数降级。"""
    if not isinstance(data, dict):
        return [], '响应格式错误'
    from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
    inner = data.get('data') if isinstance(data.get('data'), dict) else data
    for _layer in (data, inner):
        _st = str(_layer.get('status', '')).strip().lower()
        if _st in ('error', 'failed', 'failure'):
            return [], str(inner.get('errors') or data.get('detail') or '推荐服务错误')
        if 'success' in _layer and (not _ivb(_layer.get('success')) or not _sb(_layer.get('success'))):
            return [], str(_layer.get('error') or '推荐服务success非真')
        if _layer.get('error') or _layer.get('errors'):
            return [], str(_layer.get('error') or _layer.get('errors'))
    recs = inner.get('recommendations')
    if not isinstance(recs, list):
        return [], '响应缺少 recommendations 列表'
    _excess = max(0, len(recs) - 1000)
    out = [r for r in (normalize_recommendation(x) for x in recs[:1000]) if r]
    _dropped = len(recs[:1000]) - len(out)
    if recs and not out:
        return [], f'推荐条目全部无效(dropped={_dropped})'
    _degraded = _excess > 0 or _dropped > 0
    for _layer in (data, inner):
        for _k in ('degraded', 'partial'):
            if _k in _layer and _layer[_k] is not None:
                if not _ivb(_layer[_k]):
                    _degraded = True
                elif _sb(_layer[_k]):
                    _degraded = True
        if str(_layer.get('status', '')).strip().lower() in ('degraded', 'partial'):
            _degraded = True
    for _ck in ('count', 'total', 'total_count', 'recommendation_count'):
        if _ck in inner and inner[_ck] is not None:
            _cv = _strict_count(inner[_ck])
            if _cv is None or _cv < len(out):
                _degraded = True
    if _degraded:
        for r in out:
            r['degraded'] = True
            r['dropped_count'] = _dropped + _excess
        if not out:
            return [], '推荐降级,无可用结果'
    return out, None


class HybridRecommendationSignals(QObject):
    """混合推荐信号"""
    recommendations_ready = pyqtSignal(list)  # 推荐结果就绪信号
    error_occurred = pyqtSignal(str)  # 错误信号
    finished = pyqtSignal()  # 完成信号


class HybridRecommendationWorker(QRunnable):
    """混合推荐获取工作线程"""

    def __init__(self, params: Optional[Dict[str, Any]] = None):
        """初始化混合推荐工作线程

        Args:
            params: 推荐参数，如果为None则使用默认参数
        """
        super().__init__()
        self.params = params or {
            'user_id': 'default_user',
            'context': {'category': 'all'},
            'stock_codes': []
        }
        self.signals = HybridRecommendationSignals()
        self.is_cancelled = False
        self.logger = logger.bind(module=__name__)

    def run(self):
        """在后台线程中获取混合推荐数据"""
        if self.is_cancelled:
            self.logger.debug("请求已被取消，跳过执行")
            self.signals.finished.emit()
            return
        try:
            self.logger.debug("开始获取混合推荐数据")

            # 动态获取API地址
            current_api_url = get_api_base_url()
            url = f"{current_api_url}/api/hybrid/recommendation"
            headers = {'Content-Type': 'application/json'}

            # 在后台线程中发送请求（不涉及UI更新）
            _status, data, _err_text = _request_capped_json(
                'POST', url, json=self.params, headers=headers)
            if self.is_cancelled:
                self.signals.finished.emit()
                return
            if _status != 200:
                error_msg = f"API请求失败: {_status} - {_err_text}"
                self.logger.error(error_msg)
                self.signals.error_occurred.emit(error_msg)
                self.signals.finished.emit()
                return
            try:
                recommendations, _err = parse_hybrid_response(data)
                if _err:
                    self.signals.error_occurred.emit(_err)
                    self.signals.finished.emit()
                    return
                self.logger.debug(f"获取到 {len(recommendations)} 个推荐结果")
                
                # 通过信号传递推荐数据（只在后台线程中准备数据，不更新UI）
                self.signals.recommendations_ready.emit(recommendations)
            except (json.JSONDecodeError, ValueError) as e:
                error_msg = f"解析API响应失败: {str(e)}"
                self.logger.error(error_msg)
                self.signals.error_occurred.emit(error_msg)
            
            # 发送完成信号
            self.signals.finished.emit()

        except requests.RequestException as e:
            error_msg = f"API请求异常: {str(e)}"
            self.logger.error(error_msg)
            self.signals.error_occurred.emit(error_msg)
            self.signals.finished.emit()
        except Exception as e:
            error_msg = f"获取混合推荐失败: {str(e)}"
            self.logger.error(error_msg)
            self.signals.error_occurred.emit(error_msg)
            self.signals.finished.emit()

    def cancel(self):
        """取消请求"""
        self.is_cancelled = True
        self.logger.info(f"请求已标记为取消: {getattr(self, 'request_type', 'unknown')}")


class CacheManagementSignals(QObject):
    """缓存管理信号"""
    success = pyqtSignal(str)  # 成功信号
    error_occurred = pyqtSignal(str)  # 错误信号
    finished = pyqtSignal()  # 完成信号


class CacheWarmupWorker(QRunnable):
    """缓存预热工作线程"""

    def __init__(self, params: Optional[Dict[str, Any]] = None):
        """初始化缓存预热工作线程

        Args:
            params: 预热参数，如果为None则使用默认参数
        """
        super().__init__()
        self.params = params or {
            'user_id': 'default_user',
            'context': {'category': 'all'},
            'stock_codes': []
        }
        self.signals = CacheManagementSignals()
        self.is_cancelled = False
        self.logger = logger.bind(module=__name__)

    def run(self):
        """在后台线程中预热缓存"""
        try:
            self.logger.debug("开始预热缓存")
            if self.is_cancelled:
                self.signals.finished.emit()
                return

            # 构建API请求
            url = f"{get_api_base_url()}/api/hybrid/cache/warm"
            headers = {'Content-Type': 'application/json'}

            # 在后台线程中发送请求
            _params = dict(self.params or {})
            if 'user_ids' not in _params and _params.get('user_id'):
                _params['user_ids'] = [_params.pop('user_id')]
            _status, data, _err_text = _request_capped_json(
                'POST', url, json=_params, headers=headers)
            if _status != 200:
                error_msg = f"缓存预热失败: {_status} - {_err_text}"
                self.logger.error(error_msg)
                self.signals.error_occurred.emit(error_msg)
                self.signals.finished.emit()
                return
            try:
                if not isinstance(data, dict):
                    raise ValueError('缓存预热响应非dict')
                _wu, _ws, _fu = (_strict_count(data.get('warmed_users')),
                                 _strict_count(data.get('warmed_stocks')),
                                 _strict_count(data.get('failed_users')))
                if _wu is None or _ws is None or _fu is None:
                    self.signals.error_occurred.emit('缓存预热计数缺失/非法,不报完成')
                    self.signals.finished.emit()
                    return
                warmed = _wu + _ws
                failed = _fu
                if data.get('status') != 'success' or warmed == 0 or failed:
                    self.signals.error_occurred.emit(
                        f"缓存预热未完成: warmed={warmed} failed={failed}")
                    self.signals.finished.emit()
                    return
                message = data.get('message', '缓存预热完成')
                self.logger.info(message)
                if not self.is_cancelled:
                    self.signals.success.emit(message)
            except (json.JSONDecodeError, ValueError) as e:
                error_msg = f"解析API响应失败: {str(e)}"
                self.logger.error(error_msg)
                self.signals.error_occurred.emit(error_msg)
            
            # 发送完成信号
            self.signals.finished.emit()

        except requests.RequestException as e:
            error_msg = f"API请求异常: {str(e)}"
            self.logger.error(error_msg)
            self.signals.error_occurred.emit(error_msg)
            self.signals.finished.emit()
        except Exception as e:
            error_msg = f"缓存预热失败: {str(e)}"
            self.logger.error(error_msg)
            self.signals.error_occurred.emit(error_msg)
            self.signals.finished.emit()

    def cancel(self):
        """取消请求"""
        self.is_cancelled = True


class CacheClearWorker(QRunnable):
    """缓存清空工作线程"""

    def __init__(self):
        """初始化缓存清空工作线程"""
        super().__init__()
        self.signals = CacheManagementSignals()
        self.is_cancelled = False
        self.logger = logger.bind(module=__name__)

    def run(self):
        """在后台线程中清空缓存"""
        try:
            self.logger.debug("开始清空缓存")
            if self.is_cancelled:
                self.signals.finished.emit()
                return

            # 构建API请求
            url = f"{get_api_base_url()}/api/hybrid/cache"
            headers = {'Content-Type': 'application/json'}

            # 在后台线程中发送请求
            _status, data, _err_text = _request_capped_json(
                'DELETE', url, headers=headers)
            if _status != 200:
                error_msg = f"清空缓存失败: {_status} - {_err_text}"
                self.signals.error_occurred.emit(error_msg)
                self.signals.finished.emit()
                return
            try:
                if not isinstance(data, dict) or data.get('status') != 'success':
                    self.signals.error_occurred.emit('缓存清空未确认成功')
                    self.signals.finished.emit()
                    return
                message = data.get('message', '缓存清空完成')
                self.logger.info(message)
                if not self.is_cancelled:
                    self.signals.success.emit(message)
            except (json.JSONDecodeError, ValueError) as e:
                error_msg = f"解析API响应失败: {str(e)}"
                self.logger.error(error_msg)
                self.signals.error_occurred.emit(error_msg)
            
            # 发送完成信号
            self.signals.finished.emit()

        except requests.RequestException as e:
            error_msg = f"API请求异常: {str(e)}"
            self.logger.error(error_msg)
            self.signals.error_occurred.emit(error_msg)
            self.signals.finished.emit()
        except Exception as e:
            error_msg = f"清空缓存失败: {str(e)}"
            self.logger.error(error_msg)
            self.signals.error_occurred.emit(error_msg)
            self.signals.finished.emit()

    def cancel(self):
        """取消请求"""
        self.is_cancelled = True


class CacheStatsWorker(QRunnable):
    """缓存统计获取工作线程"""

    def __init__(self):
        """初始化缓存统计获取工作线程"""
        super().__init__()
        self.signals = CacheManagementSignals()
        self.stats_data = None
        self.is_cancelled = False
        self.logger = logger.bind(module=__name__)

    def run(self):
        """在后台线程中获取缓存统计信息"""
        try:
            self.logger.debug("开始获取缓存统计信息")
            if self.is_cancelled:
                self.signals.finished.emit()
                return

            # 构建API请求
            url = f"{get_api_base_url()}/api/hybrid/cache/stats"
            headers = {'Content-Type': 'application/json'}

            # 在后台线程中发送请求
            _status, data, _err_text = _request_capped_json(
                'GET', url, headers=headers)
            if _status != 200:
                error_msg = f"获取缓存统计失败: {_status} - {_err_text}"
                self.signals.error_occurred.emit(error_msg)
                self.signals.finished.emit()
                return
            try:
                if not isinstance(data, dict) or data.get('status') != 'success':
                    self.stats_data = None
                    self.signals.error_occurred.emit(
                        data.get('message') or '缓存统计不可用(degraded)')
                    self.signals.finished.emit()
                    return
                _sd, _ss = data.get('data'), data.get('statistics')
                if _sd is not None and _ss is not None and _sd != _ss:
                    self.stats_data = None
                    self.signals.error_occurred.emit('缓存统计别名冲突')
                    self.signals.finished.emit()
                    return
                self.stats_data = _sd if isinstance(_sd, dict) else (_ss if isinstance(_ss, dict) else None)
                if self.stats_data is None:
                    self.signals.error_occurred.emit('缓存统计数据缺失/非法')
                    self.signals.finished.emit()
                    return
                message = data.get('message', '获取缓存统计成功')
                self.logger.info(message)
                if not self.is_cancelled:
                    self.signals.success.emit(message)
            except (json.JSONDecodeError, ValueError) as e:
                error_msg = f"解析API响应失败: {str(e)}"
                self.logger.error(error_msg)
                self.signals.error_occurred.emit(error_msg)
            
            # 发送完成信号
            self.signals.finished.emit()

        except requests.RequestException as e:
            error_msg = f"API请求异常: {str(e)}"
            self.logger.error(error_msg)
            self.signals.error_occurred.emit(error_msg)
            self.signals.finished.emit()
        except Exception as e:
            error_msg = f"获取缓存统计失败: {str(e)}"
            self.logger.error(error_msg)
            self.signals.error_occurred.emit(error_msg)
            self.signals.finished.emit()

    def get_stats_data(self) -> Optional[Dict[str, Any]]:
        """获取统计数据

        Returns:
            缓存统计数据
        """
        import copy as _c; return _c.deepcopy(self.stats_data)

    def cancel(self):
        """取消请求"""
        self.is_cancelled = True