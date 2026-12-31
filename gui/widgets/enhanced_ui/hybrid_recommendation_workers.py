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

def get_api_base_url():
    """获取API基础URL，从配置服务加载"""
    try:
        from core.services.config_service import ConfigService
        from core.containers import get_service_container
        container = get_service_container()
        config_service = container.resolve(ConfigService)
        logger.info("从服务容器获取配置服务成功")

        api_url = config_service.get('hybrid_api.url', 'http://localhost:8000')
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
    """引擎条目(stock_code/reason/metadata.source)映射为卡片字段,缺失不编造"""
    if not isinstance(rec, dict):
        return None
    meta = rec.get('metadata') if isinstance(rec.get('metadata'), dict) else {}
    code = rec.get('stock_code') or rec.get('title') or rec.get('id')
    if not code:
        return None
    return {**rec, 'id': str(rec.get('id') or code), 'title': str(code),
            'description': rec.get('reason') or rec.get('description') or '',
            'source': meta.get('source') or rec.get('source') or 'unknown',
            'score': rec.get('score')}

def parse_hybrid_response(data):
    """返回 (recommendations, error_or_None);degraded/partial 带标记不冒充真空"""
    if not isinstance(data, dict):
        return [], '响应格式错误'
    status = data.get('status')
    inner = data.get('data') if isinstance(data.get('data'), dict) else data
    if status == 'error' or inner.get('status') == 'error':
        return [], str(inner.get('errors') or data.get('detail') or '推荐服务错误')
    recs = inner.get('recommendations')
    if recs is None:
        return [], '响应缺少 recommendations'
    out = [r for r in (normalize_recommendation(x) for x in recs) if r]
    if status in ('degraded', 'partial') or inner.get('degraded'):
        for r in out:
            r['degraded'] = True
        if not out:
            return [], f'推荐降级({status or "degraded"}),无可用结果'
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
            response = requests.post(url, json=self.params, headers=headers, timeout=API_TIMEOUT)

            if self.is_cancelled:
                self.logger.debug("请求执行期间被取消，丢弃结果")
                self.signals.finished.emit()
                return

            # 检查响应状态
            if response.status_code != 200:
                error_msg = f"API请求失败: {response.status_code} - {response.text}"
                self.logger.error(error_msg)
                self.signals.error_occurred.emit(error_msg)
                self.signals.finished.emit()
                return

            # 解析响应数据
            try:
                data = response.json()
                recommendations, _err = parse_hybrid_response(data)
                if _err:
                    self.signals.error_occurred.emit(_err)
                    self.signals.finished.emit()
                    return
                self.logger.debug(f"获取到 {len(recommendations)} 个推荐结果")
                
                # 通过信号传递推荐数据（只在后台线程中准备数据，不更新UI）
                self.signals.recommendations_ready.emit(recommendations)
            except json.JSONDecodeError as e:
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
            response = requests.post(url, json=_params, headers=headers, timeout=API_TIMEOUT)

            # 检查响应状态
            if response.status_code != 200:
                error_msg = f"缓存预热失败: {response.status_code} - {response.text}"
                self.logger.error(error_msg)
                self.signals.error_occurred.emit(error_msg)
                self.signals.finished.emit()
                return

            # 解析响应数据
            try:
                data = response.json()
                warmed = int(data.get('warmed_users') or 0) + int(data.get('warmed_stocks') or 0)
                failed = int(data.get('failed_users') or 0)
                if data.get('status') != 'success' or warmed == 0 or failed:
                    self.signals.error_occurred.emit(
                        f"缓存预热未完成: warmed={warmed} failed={failed}")
                    self.signals.finished.emit()
                    return
                message = data.get('message', '缓存预热完成')
                self.logger.info(message)
                if not self.is_cancelled:
                    self.signals.success.emit(message)
            except json.JSONDecodeError as e:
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
            response = requests.delete(url, headers=headers, timeout=API_TIMEOUT)

            # 检查响应状态
            if response.status_code != 200:
                error_msg = f"清空缓存失败: {response.status_code} - {response.text}"
                self.logger.error(error_msg)
                self.signals.error_occurred.emit(error_msg)
                self.signals.finished.emit()
                return

            # 解析响应数据
            try:
                data = response.json()
                if data.get('status') != 'success':
                    self.signals.error_occurred.emit('缓存清空未确认成功')
                    self.signals.finished.emit()
                    return
                message = data.get('message', '缓存清空完成')
                self.logger.info(message)
                if not self.is_cancelled:
                    self.signals.success.emit(message)
            except json.JSONDecodeError as e:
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
            response = requests.get(url, headers=headers, timeout=API_TIMEOUT)

            # 检查响应状态
            if response.status_code != 200:
                error_msg = f"获取缓存统计失败: {response.status_code} - {response.text}"
                self.logger.error(error_msg)
                self.signals.error_occurred.emit(error_msg)
                self.signals.finished.emit()
                return

            # 解析响应数据
            try:
                data = response.json()
                if data.get('status') != 'success':
                    self.stats_data = None
                    self.signals.error_occurred.emit(
                        data.get('message') or '缓存统计不可用(degraded)')
                    self.signals.finished.emit()
                    return
                self.stats_data = data.get('data') or data.get('statistics', {})
                message = data.get('message', '获取缓存统计成功')
                self.logger.info(message)
                if not self.is_cancelled:
                    self.signals.success.emit(message)
            except json.JSONDecodeError as e:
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