from loguru import logger
"""
情绪数据源插件基类
提供情绪分析数据获取的标准接口
"""

from abc import ABC, abstractmethod
from typing import Dict, Any, List, Optional, Union
from datetime import datetime, timedelta, timezone
import pandas as pd
import numpy as np
from dataclasses import dataclass

from core.plugin_types import PluginType, PluginCategory
from plugins.sentiment_data_source_interface import (
    ISentimentDataSource,
    SentimentData,
    SentimentResponse,
    SentimentStatus,
    TradingSignal
)

@dataclass
class SentimentPluginInfo:
    """情绪数据源插件信息结构"""
    name: str  # 中文显示名称
    version: str
    description: str  # 中文描述
    author: str
    plugin_type: str = "sentiment"  # 使用正确的插件类型
    category: str = "core"
    tags: List[str] = None

    def __post_init__(self):
        if self.tags is None:
            self.tags = []

# 移除本地重复定义的类，使用统一接口

class BaseSentimentPlugin(ISentimentDataSource):
    """情绪数据源插件实现基类(配置/校验语义,新插件继承此类)。

    与 plugins.sentiment_data_source_interface.InterfaceBaseSentimentPlugin
    (旧名同为 BaseSentimentPlugin)不是同一个类,勿串用。
    """

    _sentiment_base_variant = 'configurable_canonical'


    def __init__(self):
        self.context = None
        self.cache = {}
        self.cache_timeout = 300  # 5分钟缓存
        self.last_update = None
        # 创建本地logger作为备用
        self._local_logger = logger

    def _safe_log(self, level: str, message: str):
        """安全的日志记录方法"""
        try:
            getattr(logger, level, logger.info)(message)
        except Exception:
            logger.info(f"[{level.upper()}] {message}")

    def get_plugin_info(self) -> SentimentPluginInfo:
        """
        获取插件信息，包含中文名称和描述

        子类可以重写此方法以提供特定的插件信息，
        如果不重写，将使用metadata属性中的信息

        Returns:
            SentimentPluginInfo: 插件信息对象
        """
        try:
            # 获取metadata属性
            metadata = getattr(self, 'metadata', {})

            # 提取插件信息，优先使用metadata中的值
            name = metadata.get('name', self.__class__.__name__)
            version = metadata.get('version', '1.0.0')
            description = metadata.get('description', '')
            author = metadata.get('author', '')

            # 提取标签信息
            tags = metadata.get('tags', [])
            if isinstance(tags, str):
                tags = [tag.strip() for tag in tags.split(',') if tag.strip()]

            return SentimentPluginInfo(
                name=name,
                version=version,
                description=description,
                author=author,
                plugin_type="sentiment",
                category="core",
                tags=tags
            )
        except Exception as e:
            self._safe_log("warning", f"获取插件信息失败，使用默认信息: {e}")
            return SentimentPluginInfo(
                name=self.__class__.__name__,
                version="1.0.0",
                description="情绪数据源插件",
                author="Unknown",
                plugin_type="sentiment",
                category="core",
                tags=["情绪分析"]
            )

    def initialize(self, config: dict = None, context=None) -> bool:
        """初始化插件:真应用config;任一失败置_disposed清缓存且恢复旧config不半应用。"""
        import copy as _copy
        _old_config = _copy.deepcopy(getattr(self, 'config', None))
        _old__config = _copy.deepcopy(getattr(self, '_config', None))
        _had__config = hasattr(self, '_config')
        _old_cache_timeout = getattr(self, 'cache_timeout', 300)
        _old_context = getattr(self, 'context', None)

        def _fail(msg):
            self._safe_log("error", msg)
            # 失败终态:不可用+清缓存;config恢复旧值(无旧值则清空),未知键不污染
            self._disposed = True
            try:
                self.cache.clear()
            except Exception:
                self.cache = {}
            self._last_fetch_ok_at = None
            self.last_update = None
            self.config = _old_config if isinstance(_old_config, dict) else {}
            if _had__config:
                self._config = _old__config if isinstance(_old__config, dict) else {}
            self.cache_timeout = _old_cache_timeout
            self.context = _old_context
            return False

        try:
            if config is not None and not isinstance(config, dict):
                return _fail("插件配置须dict")
            if context is not None:
                self.context = context
            if config is not None:
                _new_config = _copy.deepcopy(config)
            elif getattr(self, 'context', None) is not None and hasattr(self.context, 'get_plugin_config'):
                plugin_info = self.get_plugin_info()
                _new_config = _copy.deepcopy(self.context.get_plugin_config(plugin_info.name) or {})
                if not isinstance(_new_config, dict):
                    return _fail("插件配置须dict")
            else:
                _new_config = {}
            _base_defaults = BaseSentimentPlugin.get_default_config(self)
            _defaults = {**_base_defaults, **self.get_default_config()}
            _unknown = set(_new_config) - set(_defaults) - {'enabled', 'load_error'}
            if _unknown:
                return _fail(f"未知配置键拒绝假应用: {sorted(_unknown)}")
            _merged = {**_defaults, **_new_config}
            _vr = self.validate_config(_merged)
            _vok = _vr[0] if isinstance(_vr, tuple) else _vr
            if _vok is not True:
                return _fail(f"插件配置校验失败拒绝初始化: {_new_config}")
            if BaseSentimentPlugin.validate_config(self, _merged) is not True:
                return _fail(f"插件基础配置校验失败拒绝初始化: {_new_config}")
            # 全部校验通过后才提交,避免半应用
            self.config = _merged
            if _had__config:
                _base = _old__config if isinstance(_old__config, dict) else {}
                self._config = {**_base, **_copy.deepcopy(self.config)}
            self.cache.clear()
            self._last_fetch_ok_at = None
            self.last_update = None
            self.cache_timeout = float(self.config['cache_timeout'])
            self._disposed = False
            return True
        except Exception as e:
            return _fail(f"插件初始化失败: {e}")

    def cleanup(self) -> None:
        """清理插件资源"""
        try:
            # 清理缓存与连接状态:cleanup后is_connected不得复活
            self.cache.clear()
            self._last_fetch_ok_at = None
            self.last_update = None
            self._disposed=True

            # 子类可以重写此方法进行特定的清理操作
            if hasattr(self, '_cleanup_resources'):
                self._cleanup_resources()

        except Exception as e:
            self._safe_log("error", f"插件清理失败: {e}")

    def test_connection(self) -> bool:
        """测试插件连接状态

        子类可以重写此方法实现具体的连接测试逻辑
        默认实现：轻量级连接测试，避免阻塞UI
        """
        try:
            # 方法1：如果子类实现了_test_connection方法，调用它
            if hasattr(self, '_test_connection'):
                from core.bool_parsing import receipt_ok as _rok
                return _rok(self._test_connection())

            # 方法2：快速连接测试（不执行耗时的数据获取）
            # 只检查基本配置和初始化状态
            if hasattr(self, 'config') and self.config:
                # 检查是否有API相关配置且已正确设置
                api_fields = ['api_key', 'access_token', 'secret_key', 'app_id']
                for field in api_fields:
                    if field in self.config:
                        # 如果有API配置字段，检查是否非空
                        if not self.config.get(field):
                            self._safe_log("info", f"插件配置不完整: {field} 为空")
                            return False
                        return False  # 有key≠连接正常,无探针未验证

            # 无探针/无配置证据: 未验证, 不假设连接正常
            return False

        except Exception as e:
            self._safe_log("warning", f"连接测试失败: {e}")
            return False

    def test_connection_async(self) -> bool:
        """异步连接测试（用于深度测试）

        此方法可以在后台线程中调用，执行更深入的连接测试
        """
        try:
            # 方法1：如果子类实现了_test_connection_async方法，调用它
            if hasattr(self, '_test_connection_async'):
                from core.bool_parsing import receipt_ok as _rok
                return _rok(self._test_connection_async())

            # 方法2：尝试获取测试数据（可能耗时）
            import threading
            import time

            result = [False]  # 使用列表以便在嵌套函数中修改

            def test_fetch():
                try:
                    test_response = self.fetch_sentiment_data()
                    from core.bool_parsing import strict_bool as _sb
                    result[0] = bool(test_response is not None
                        and _sb(getattr(test_response,'success',False))
                        and not _sb(getattr(test_response,'degraded',False))
                        and not _sb(getattr(test_response,'stale',False))
                        and getattr(test_response,'data',None))
                except Exception as e:
                    self._safe_log("debug", f"异步连接测试异常: {e}")
                    result[0] = False

            # 在单独线程中执行，避免阻塞
            test_thread = threading.Thread(target=test_fetch, daemon=True)
            test_thread.start()
            test_thread.join(timeout=5.0)  # 最多等待5秒

            if test_thread.is_alive():
                self._safe_log("info", "异步连接测试超时，判定未连接")
                return False

            return result[0]

        except Exception as e:
            self._safe_log("warning", f"异步连接测试失败: {e}")
            return False

    def is_connected(self) -> bool:
        """检查插件是否已连接

        默认实现：简单的状态检查
        子类可以重写此方法实现更精确的连接状态检查
        """
        try:
            # 方法1：如果子类实现了_is_connected方法，调用它
            if getattr(self,'_disposed',False):
                return False
            if hasattr(self, '_is_connected'):
                from core.bool_parsing import receipt_ok as _rok
                return _rok(self._is_connected())

            # 有Key/已初始化不算连接: 须真实fetch成功且新鲜(300s)
            from core.cache_freshness import is_fresh_dt
            return is_fresh_dt(getattr(self, '_last_fetch_ok_at', None), 300)

        except Exception as e:
            self._safe_log("warning", f"连接状态检查失败: {e}")
            return False

    def fetch_sentiment_data(self, use_cache: bool = True, **kwargs) -> SentimentResponse:
        """获取情绪数据(带缓存,调子类_raw;此前恒None假活)"""
        try:
            if getattr(self,'_disposed',False):
                return SentimentResponse(success=False, data=[], composite_score=None,
                    error_message='plugin_disposed', update_time=datetime.now())
            if kwargs:
                # 子类均不消费kwargs:传symbol/period拿到全局情绪是串号,拒绝
                return SentimentResponse(success=False, data=[],
                    composite_score=None,
                    error_message=f'unsupported_kwargs:{sorted(kwargs)}',
                    update_time=datetime.now())
            _en = getattr(self, 'is_enabled', None)
            _enabled = _en() if callable(_en) else (True if _en is None else __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(_en))
            if not _enabled:
                # 禁用后缓存不得继续交付旧成功结果
                self.cache.pop('sentiment_data', None)
                return SentimentResponse(success=False, data=[],
                    composite_score=None, error_message='plugin_disabled',
                    update_time=datetime.now())
            _cache_on = __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(use_cache) and __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool((getattr(self,'config',{}) or {}).get('enable_cache', True), default=True)
            if not _cache_on:
                self.cache.pop('sentiment_data', None)
            if _cache_on and self._is_cache_valid() and self.cache.get('sentiment_data'):
                import copy as _copy
                _out = _copy.deepcopy(self.cache['sentiment_data'])
                _ts = [d.timestamp for d in (_out.data or [])
                       if getattr(d, 'timestamp', None) is not None]
                def _naive(_t):
                    return _t.astimezone(timezone.utc).replace(tzinfo=None) \
                        if getattr(_t, 'tzinfo', None) is not None else _t
                _ts_n = [_naive(_t) for _t in _ts
                         if isinstance(_t, datetime)]
                _now_ref = (datetime.now(timezone.utc).replace(tzinfo=None)
                            if any(getattr(_t, 'tzinfo', None) is not None
                                   for _t in _ts) else datetime.now())
                _age = ((_now_ref - min(_ts_n)).total_seconds()
                        if _ts_n else None)
                _future = ((_now_ref - max(_ts_n)).total_seconds() < -60) if _ts_n else True
                if _age is None or _future or _age > 86400 or len(_ts) != len(_out.data or []):
                    self.cache.pop('sentiment_data', None)  # 命中复查每点年龄,陈旧不交付
                else:
                    _out.cache_used = True
                    return _out
            response = self._fetch_raw_sentiment_data(**kwargs)
            if response is None:
                return SentimentResponse(success=False, data=[],
                    composite_score=None, error_message='raw_fetch_returned_none',
                    update_time=datetime.now())
            _sb2=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool
            _cs=getattr(response,'composite_score',None)
            _bad_payload = (_sb2(getattr(response,'degraded',False)) or _sb2(getattr(response,'stale',False))
                or bool(getattr(response,'error_message',None))
                or (_cs is not None and (isinstance(_cs,bool) or not isinstance(_cs,(int,float)) or _cs!=_cs or abs(_cs)==float('inf') or not (-1<=_cs<=1)))
                or any(isinstance(getattr(d,'value',None),bool) or not isinstance(getattr(d,'value',None),(int,float)) or getattr(d,'value')!=getattr(d,'value') or abs(getattr(d,'value'))==float('inf')
                       or isinstance(getattr(d,'score',0),bool) or not isinstance(getattr(d,'score',0),(int,float)) or getattr(d,'score',0)!=getattr(d,'score',0) or abs(getattr(d,'score',0))==float('inf') or not (0<=getattr(d,'score',0)<=1)
                       for d in (getattr(response,'data',None) or [])))
            if _bad_payload and _sb2(getattr(response,'success',False)):
                response.degraded=True; response.stale=True
                self.cache.pop('sentiment_data',None)
                return response  # degraded/NaN不入成功缓存不刷连接新鲜度
            if _sb2(getattr(response, 'success', False)) and getattr(response, 'data', None):
                try:
                    _q = self.validate_data_quality(response.data)
                    response.quality_score = (float(_q) if isinstance(_q, (int, float)) and not isinstance(_q, bool) and _q == _q and abs(_q) != float('inf') else None)
                except Exception:
                    response.quality_score = None
                response.has_real_data = (getattr(response, 'data_quality', None) == 'real')
                # 陈旧数据不冒充新鲜连接(迭代102): 最新点>1天/未来标degraded
                _ts = [d.timestamp for d in response.data
                       if getattr(d, 'timestamp', None) is not None]
                def _naive(_t):
                    return _t.astimezone(timezone.utc).replace(tzinfo=None) \
                        if getattr(_t, 'tzinfo', None) is not None else _t
                _ts_n = [_naive(_t) for _t in _ts
                         if isinstance(_t, datetime)]
                _now_ref = (datetime.now(timezone.utc).replace(tzinfo=None)
                            if any(getattr(_t, 'tzinfo', None) is not None
                                   for _t in _ts) else datetime.now())
                _age = ((_now_ref - min(_ts_n)).total_seconds()
                        if _ts_n else None)
                _future = ((_now_ref - max(_ts_n)).total_seconds() < -60) if _ts_n else True
                if _age is None or _future or _age > 86400 or len(_ts) != len(response.data):
                    response.degraded = True
                    response.stale = True
                    self.cache.pop('sentiment_data', None)
                    return response
                self._last_fetch_ok_at = datetime.now()
                if _cache_on:
                    import copy as _copy
                    self.cache['sentiment_data'] = _copy.deepcopy(response)
                    self.last_update = datetime.now()
            else:
                self.cache.pop('sentiment_data', None)
            return response
        except Exception as e:
            return SentimentResponse(success=False, data=[],
                composite_score=None, error_message=f"获取情绪数据失败: {e}",
                update_time=datetime.now())

    @abstractmethod
    def _fetch_raw_sentiment_data(self, **kwargs) -> SentimentResponse:
        """
        获取原始情绪数据（子类实现）

        Args:
            **kwargs: 扩展参数

        Returns:
            SentimentResponse: 情绪数据响应
        """
        pass

    def _is_cache_valid(self) -> bool:
        """检查缓存是否有效"""
        if not self.last_update:
            return False

        _lu = self.last_update
        if getattr(_lu, 'tzinfo', None) is not None:
            _lu = _lu.astimezone(timezone.utc).replace(tzinfo=None)
            _now = datetime.now(timezone.utc).replace(tzinfo=None)
        else:
            _now = datetime.now()
        elapsed = (_now - _lu).total_seconds()
        return 0 <= elapsed < self.cache_timeout  # 未来last_update恒valid禁止

    def validate_data_quality(self, data: List[SentimentData]) -> float:
        """验证数据质量"""
        if not data:
            return 0.0

        quality_score = 0.0

        # 检查数据完整性
        def _fin(v):
            return not isinstance(v,bool) and isinstance(v,(int,float)) and v==v and abs(v)!=float('inf')
        complete_data = [d for d in data if _fin(d.value) and d.timestamp is not None]
        completeness = len(complete_data) / len(data)
        quality_score += completeness * 0.4

        # 检查数据时效性:tz-aware 与 naive 统一到 UTC naive 再比,
        # 不可解析时间戳标未知(不计新鲜、不崩)
        def _to_naive_utc(_t):
            if not isinstance(_t, datetime):
                return None
            if _t.tzinfo is not None:
                return _t.astimezone(timezone.utc).replace(tzinfo=None)
            return _t
        _now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        _now_local = datetime.now()
        _recent = 0
        _unknown_ts = 0
        for d in complete_data:
            _ts = _to_naive_utc(d.timestamp)
            if _ts is None:
                _unknown_ts += 1
                continue
            _ref = _now_utc if d.timestamp.tzinfo is not None else _now_local
            if 0 <= (_ref - _ts).total_seconds() < 86400:
                _recent += 1
        self.last_quality_unknown_ts = _unknown_ts
        timeliness = _recent / len(complete_data) if complete_data else 0
        quality_score += timeliness * 0.3

        # 检查数据置信度
        _scores=[float(d.score) for d in complete_data
                 if not isinstance(d.score,bool) and isinstance(d.score,(int,float))
                 and d.score==d.score and abs(d.score)!=float('inf')]
        avg_confidence = float(np.mean(_scores)) if _scores else 0.0
        avg_confidence = max(0.0, min(1.0, avg_confidence))
        quality_score += avg_confidence * 0.3
        if quality_score!=quality_score or abs(quality_score)==float('inf'):
            return 0.0
        return max(0.0, min(1.0, quality_score))

    def get_default_config(self) -> Dict[str, Any]:
        """获取默认配置"""
        return {
            "cache_timeout": 300,
            "retry_times": 3,
            "request_timeout": 30,
            "enable_cache": True,
            "data_source_priority": 1.0
        }

    def validate_config(self, config: Dict[str, Any]) -> bool:
        """验证配置"""
        try:
            import math as _math
            for _f in ("cache_timeout", "request_timeout"):
                _v = config.get(_f)
                if isinstance(_v, bool) or not isinstance(_v, (int, float)) or not _math.isfinite(_v) or _v <= 0:
                    return False
            _r = config.get("retry_times")
            if isinstance(_r, bool) or not isinstance(_r, int) or not (0 <= _r <= 10):
                return False
            if 'enable_cache' in config and not isinstance(config['enable_cache'], bool):
                return False
            return True
        except Exception:
            return False

    def _handle_plugin_error(self, error: Exception, operation: str) -> SentimentResponse:
        """处理插件错误"""
        error_msg = f"插件操作失败 [{operation}]: {str(error)}"
        self._safe_log("error", error_msg)

        return SentimentResponse(
            success=False,
            data=[],
            composite_score=None,  # 失败不补中性分
            error_message=error_msg,
            data_quality="error",
            update_time=datetime.now()
        )

