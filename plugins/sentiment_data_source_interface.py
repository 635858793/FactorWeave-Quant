"""
情绪数据源插件接口定义

此模块定义了情绪数据源插件的标准接口和数据结构，
为创建情绪数据源插件提供了规范的基础架构。

主要组件：
- SentimentData: 单个情绪数据点的数据结构
- SentimentResponse: 情绪数据查询响应的数据结构
- ISentimentDataSource: 情绪数据源插件的抽象接口
- InterfaceBaseSentimentPlugin: 接口层基础类(旧名 BaseSentimentPlugin 为兼容别名;
  插件实现请用 plugins.sentiment_data_sources.base_sentiment_plugin.BaseSentimentPlugin,两者签名/语义不同勿串用)
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional, Union
from datetime import datetime, timedelta
import json
import math
import hashlib
from enum import Enum
from core.plugin_types import PluginType, PluginCategory
from core.cache_freshness import is_fresh_dt

class SentimentStatus(Enum):
    """情绪状态枚举"""
    EXTREMELY_BULLISH = "极度看涨"
    BULLISH = "看涨"
    NEUTRAL = "中性"
    BEARISH = "看跌"
    EXTREMELY_BEARISH = "极度看跌"
    UNKNOWN = "未知"

class TradingSignal(Enum):
    """交易信号枚举"""
    STRONG_BUY = "强烈买入"
    BUY = "买入"
    HOLD = "持有"
    SELL = "卖出"
    STRONG_SELL = "强烈卖出"
    NO_SIGNAL = "无信号"

@dataclass
class SentimentData:
    """情绪数据点结构"""
    indicator_name: str  # 指标名称
    value: float  # 数值
    status: str  # 状态描述
    change: Optional[float]  # 变化量;None=未评估(无前期数据),禁填0冒充无变化
    signal: str  # 交易信号
    suggestion: str  # 投资建议
    timestamp: datetime  # 时间戳
    source: str  # 数据源
    confidence: float = None  # 未校准,不冒充概率;规则权重见score
    score: float = 0.0  # 未校准规则评分(原confidence常数迁移)
    confidence_calibrated: bool = False
    color: str = "#808080"  # 显示颜色
    metadata: Dict[str, Any] = field(default_factory=dict)  # 额外元数据

    def __post_init__(self):
        import math as _m
        for _f in ('value','score'):
            _v=getattr(self,_f)
            if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(float(_v)):
                raise ValueError(f'SentimentData.{_f}须有限非bool数值')
        if self.change is not None and (isinstance(self.change,bool)
                or not isinstance(self.change,(int,float))
                or not _m.isfinite(float(self.change))):
            raise ValueError('SentimentData.change须有限非bool数值或None(未评估)')
        if self.confidence is not None:
            if isinstance(self.confidence,bool) or not isinstance(self.confidence,(int,float)) or not _m.isfinite(float(self.confidence)):
                raise ValueError('confidence须有限非bool数值')
            if not self.score:
                self.score = float(self.confidence)
            self.confidence = None
        if not (0.0 <= float(self.score) <= 1.0):
            raise ValueError('score须0..1规则权重')
        from datetime import datetime as _dt181, timedelta as _td181
        if not isinstance(self.timestamp, _dt181):
            raise ValueError('timestamp须datetime')
        _now = _dt181.now(self.timestamp.tzinfo) if self.timestamp.tzinfo else _dt181.now()
        if self.timestamp > _now + _td181(minutes=5):
            raise ValueError('timestamp在未来')
        if not isinstance(self.confidence_calibrated, bool):
            raise ValueError('confidence_calibrated须真bool')
        if not isinstance(self.metadata, dict) or len(self.metadata) > 100:
            raise ValueError('metadata须限容dict')
        self.metadata = __import__('copy').deepcopy(self.metadata)

@dataclass
class SentimentResponse:
    """情绪数据查询响应"""
    success: bool  # 是否成功
    data: List[SentimentData] = field(default_factory=list)  # 情绪数据列表
    composite_score: float = None  # 综合情绪评分,None=无数据未实测不补中性
    error_message: str = ""  # 错误信息
    data_quality: str = "unknown"  # 数据质量评级
    update_time: datetime = field(default_factory=datetime.now)  # 更新时间
    cache_used: bool = False  # 是否使用了缓存
    has_real_data: bool = False  # 是否包含真实数据（非模拟/假数据）
    quality_score: float = None  # 质量分数(与data_quality来源标签分离)

    def __post_init__(self):
        if not isinstance(self.success, bool):
            raise ValueError('success须真bool,字符串false不启用')
        if not isinstance(self.cache_used, bool) or not isinstance(self.has_real_data, bool):
            raise ValueError('cache_used/has_real_data须真bool')
        # 有限量程/成功error互斥/未来戳/数据点复验(构造后被改也拦)
        if self.error_message is None:
            self.error_message = ''
        if not isinstance(self.error_message, str):
            raise ValueError('error_message须字符串')
        if self.success and self.error_message.strip():
            raise ValueError('success=True不得带error_message')
        if not self.success and not self.error_message.strip():
            self.error_message = 'sentiment_fetch_failed'
        if not isinstance(self.data, list) or len(self.data) > 1000:
            raise ValueError('data须<=1000项列表')
        if self.success and not self.data:
            raise ValueError('success=True不得空data')
        if self.has_real_data and (not self.success or not self.data):
            raise ValueError('has_real_data与success/data矛盾')
        for _f, _lo, _hi in (('composite_score', -1.0, 1.0), ('quality_score', 0.0, 1.0)):
            _v = getattr(self, _f)
            if _v is not None and (isinstance(_v, bool) or not isinstance(_v, (int, float))
                                   or not math.isfinite(float(_v)) or not (_lo <= float(_v) <= _hi)):
                raise ValueError(f'{_f}须{_lo}..{_hi}有限数')
        if not isinstance(self.update_time, datetime):
            raise ValueError('update_time须datetime')
        _now = datetime.now(self.update_time.tzinfo) if self.update_time.tzinfo else datetime.now()
        if self.update_time > _now + timedelta(minutes=5):
            raise ValueError('update_time在未来')
        for _d in self.data:
            if not isinstance(_d, SentimentData):
                raise ValueError('data项须SentimentData')
            for _f in ('value', 'score'):
                _v = getattr(_d, _f)
                if isinstance(_v, bool) or not isinstance(_v, (int, float)) or not math.isfinite(float(_v)):
                    raise ValueError(f'data.{_f}须有限非bool数值')
            if _d.change is not None and (isinstance(_d.change, bool)
                    or not isinstance(_d.change, (int, float))
                    or not math.isfinite(float(_d.change))):
                raise ValueError('data.change须有限非bool数值或None(未评估)')
            if not (0.0 <= float(_d.score) <= 1.0):
                raise ValueError('data.score须0..1')
            if not isinstance(_d.timestamp, datetime):
                raise ValueError('data.timestamp须datetime')
            _ref = datetime.now(_d.timestamp.tzinfo) if _d.timestamp.tzinfo else datetime.now()
            if _d.timestamp > _ref + timedelta(minutes=5):
                raise ValueError('data.timestamp在未来')

class ISentimentDataSource(ABC):
    """情绪数据源插件接口"""

    @abstractmethod
    def fetch_sentiment_data(self) -> SentimentResponse:
        """
        获取情绪数据

        Returns:
            SentimentResponse: 包含情绪数据的响应对象
        """
        pass

    @abstractmethod
    def get_available_indicators(self) -> List[str]:
        """
        获取可用的情绪指标列表

        Returns:
            List[str]: 指标名称列表
        """
        pass

    @abstractmethod
    def validate_data_quality(self, data: List[SentimentData]) -> str:
        """
        验证数据质量

        Args:
            data: 待验证的情绪数据

        Returns:
            str: 数据质量评级 ('excellent', 'good', 'fair', 'poor')
        """
        pass

    def calculate_composite_sentiment(self,
                                      data: List[SentimentData],
                                      weights: Optional[Dict[str, float]] = None) -> float:
        """
        计算综合情绪评分

        Args:
            data: 情绪数据列表
            weights: 各指标权重，如果为None则使用默认权重

        Returns:
            float: 综合评分 (-1到1)
        """
        if not data:
            return None  # 无数据不补中性0

        # 默认权重
        default_weights = {
            '新闻情绪': 0.3,
            '微博情绪': 0.2,
            'VIX指数': 0.25,
            '消费者信心': 0.15,
            '外汇情绪': 0.1
        }

        if weights is None:
            weights = default_weights

        total_score = 0.0
        total_weight = 0.0

        for sentiment in data:
            if (isinstance(sentiment.value, bool)
                    or not isinstance(sentiment.value, (int, float))
                    or not math.isfinite(sentiment.value)):
                continue  # 非有限分量剔除,不钳成极端情绪
            indicator_name = sentiment.indicator_name
            weight = weights.get(indicator_name, 0.1)  # 默认权重
            if isinstance(weight,bool) or not isinstance(weight,(int,float)) or not math.isfinite(weight) or weight<0:
                continue  # 负/坏权重剔除不翻转复合分

            # 标准化情绪值到-1到1范围
            normalized_value = self._normalize_sentiment_value(sentiment.value, indicator_name)
            if normalized_value is None:
                continue

            # 考虑置信度
            _sc = sentiment.score
            if isinstance(_sc,bool) or not isinstance(_sc,(int,float)) or not math.isfinite(_sc) or _sc<0:
                continue
            confidence_factor = max(0.1, min(1.0, _sc))  # 未校准评分权重
            weighted_score = normalized_value * weight * confidence_factor

            total_score += weighted_score
            total_weight += weight * confidence_factor

        # 避免除零错误
        if total_weight == 0:
            return None  # 零权重不补中性0

        # 归一化到-1到1范围
        composite_score = total_score / total_weight
        return max(-1.0, min(1.0, composite_score)) if math.isfinite(composite_score) else None

    def _normalize_sentiment_value(self, value: float, indicator_name: str) -> float:
        """
        将情绪值标准化到-1到1范围

        Args:
            value: 原始值
            indicator_name: 指标名称

        Returns:
            float: 标准化后的值
        """
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value)):
            return None
        # 根据不同指标类型进行标准化
        if 'VIX' in indicator_name or '恐慌' in indicator_name:
            if value <= 0:
                return None  # VIX非正为坏数据,不归一成乐观
            # VIX类指标：高值表示恐慌（负面）
            if value >= 30:
                return -0.8  # 极度恐慌
            elif value >= 20:
                return -0.4  # 恐慌
            elif value <= 10:
                return 0.6   # 乐观
            else:
                return 0.2   # 中性偏乐观

        elif '消费者信心' in indicator_name:
            # 消费者信心指数：通常在80-120范围
            if value >= 110:
                return 0.8   # 非常乐观
            elif value >= 100:
                return 0.4   # 乐观
            elif value <= 80:
                return -0.6  # 悲观
            else:
                return 0.0   # 中性

        elif '情绪' in indicator_name:
            if not (0 <= value <= 100):
                return None  # 量程外剔除不钳极端
            return (value - 50) / 50
        else:
            if not (0 <= value <= 100):
                return None
            return (value - 50) / 50

    def get_sentiment_status(self, composite_score: float) -> str:
        """根据综合评分获取情绪状态"""
        if (isinstance(composite_score, bool)
                or not isinstance(composite_score, (int, float))
                or not math.isfinite(composite_score)):
            return 'unknown'
        if composite_score >= 0.6:
            return SentimentStatus.EXTREMELY_BULLISH.value
        elif composite_score >= 0.2:
            return SentimentStatus.BULLISH.value
        elif composite_score >= -0.2:
            return SentimentStatus.NEUTRAL.value
        elif composite_score >= -0.6:
            return SentimentStatus.BEARISH.value
        else:
            return SentimentStatus.EXTREMELY_BEARISH.value

    def get_trading_signal(self, composite_score: float) -> str:
        """根据综合评分获取交易信号"""
        if (isinstance(composite_score, bool)
                or not isinstance(composite_score, (int, float))
                or not math.isfinite(composite_score)):
            return 'unknown'
        if composite_score >= 0.7:
            return TradingSignal.STRONG_BUY.value
        elif composite_score >= 0.3:
            return TradingSignal.BUY.value
        elif composite_score >= -0.3:
            return TradingSignal.HOLD.value
        elif composite_score >= -0.7:
            return TradingSignal.SELL.value
        else:
            return TradingSignal.STRONG_SELL.value

    def get_investment_suggestion(self, composite_score: float) -> str:
        """根据综合评分获取投资建议"""
        import math as _m
        if isinstance(composite_score,bool) or not isinstance(composite_score,(int,float)) or not _m.isfinite(composite_score):
            return "市场情绪未知,无建议"
        if composite_score >= 0.6:
            return "市场情绪极度乐观，建议适当获利了结，防范风险"
        elif composite_score >= 0.2:
            return "市场情绪乐观，可考虑适度加仓"
        elif composite_score >= -0.2:
            return "市场情绪中性，建议保持现有仓位"
        elif composite_score >= -0.6:
            return "市场情绪悲观，建议减仓观望"
        else:
            return "市场情绪极度悲观，建议空仓或考虑抄底机会"

    def get_status_color(self, composite_score: float) -> str:
        """根据综合评分获取状态颜色"""
        import math as _m
        if isinstance(composite_score,bool) or not isinstance(composite_score,(int,float)) or not _m.isfinite(composite_score):
            return "#888888"
        if composite_score >= 0.6:
            return "#FF4444"  # 红色：极度乐观（警示）
        elif composite_score >= 0.2:
            return "#FF8800"  # 橙色：乐观
        elif composite_score >= -0.2:
            return "#FFAA00"  # 黄色：中性
        elif composite_score >= -0.6:
            return "#88AA00"  # 绿色：悲观
        else:
            return "#00AA44"  # 深绿色：极度悲观（可能是机会）

class InterfaceBaseSentimentPlugin(ISentimentDataSource):
    """接口层情绪插件基础类(缓存/启停语义)。

    与 plugins.sentiment_data_sources.base_sentiment_plugin.BaseSentimentPlugin
    同名不同义:后者是带配置/校验的插件实现基类,新插件应继承后者。
    本类旧名 BaseSentimentPlugin 保留为兼容别名,子类化时发 DeprecationWarning。
    """

    _sentiment_base_variant = 'interface_legacy'

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        import warnings
        warnings.warn(
            'InterfaceBaseSentimentPlugin(旧名 BaseSentimentPlugin)为接口层基类;'
            '插件实现请改用 plugins.sentiment_data_sources.base_sentiment_plugin'
            '.BaseSentimentPlugin,两者勿串用',
            DeprecationWarning, stacklevel=2)

    def __init__(self):
        super().__init__()
        self._cache: Dict[str, Any] = {}
        self._cache_duration = timedelta(minutes=5)  # 默认缓存5分钟
        self._last_fetch_time: Optional[datetime] = None

    def initialize(self, config: dict = None) -> bool:
        from core.bool_parsing import strict_bool
        if config and 'enabled' in config:
            self._enabled = strict_bool(config.get('enabled'), default=False)
            self._explicitly_disabled = not self._enabled
        elif getattr(self, '_explicitly_disabled', False) or getattr(self, '_cleaned_up', False):
            # 无参重初始化不得复活显式禁用/cleanup 终态
            self._enabled = False
        else:
            self._enabled = True
        self._cleaned_up = False if self._enabled else getattr(self, '_cleaned_up', False)
        return True  # 初始化成功(含成功禁用),禁用状态看 _enabled

    def cleanup(self) -> None:
        """清理插件资源:进入终态,无参 initialize 不复活。"""
        self._cache.clear()
        self._last_fetch_time = None
        self._enabled = False
        self._cleaned_up = True

    @staticmethod
    def _response_bad_reason(response):
        """对齐加固版(base_sentiment_plugin):陈旧(最旧点>1天)/未来(>60s)/
        error/degraded/stale/partial/composite非有限或越界/数据点非有限
        一律标降级,不缓存为成功。返回原因字符串或None。"""
        import math as _math
        from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
        if response is None or getattr(response, 'success', None) is not True:
            return 'not_success'
        if getattr(response, 'error_message', None) or getattr(response, 'error', None) \
                or getattr(response, 'errors', None):
            return 'error_message'
        for _k in ('degraded', 'stale', 'partial'):
            if hasattr(response, _k):
                _v = getattr(response, _k)
                if _v is not None and (not _ivb(_v) or _sb(_v)):
                    return _k
        if str(getattr(response, 'data_quality', '') or '').strip().lower() in (
                'degraded', 'stale', 'error', 'failed', 'partial'):
            return 'data_quality'
        _cs = getattr(response, 'composite_score', None)
        if _cs is not None and (isinstance(_cs, bool)
                                 or not isinstance(_cs, (int, float))
                                 or not _math.isfinite(float(_cs))
                                 or not (-1.0 <= float(_cs) <= 1.0)):
            return 'composite_invalid'
        _data = getattr(response, 'data', None)
        if not _data:
            return 'empty'
        _now = datetime.now()
        for _d in _data:
            for _f in ('value', 'score'):
                _v = getattr(_d, _f, None)
                if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                        or not _math.isfinite(float(_v)):
                    return f'data_{_f}_invalid'
            _ch = getattr(_d, 'change', None)
            if _ch is not None and (isinstance(_ch, bool)
                    or not isinstance(_ch, (int, float))
                    or not _math.isfinite(float(_ch))):
                return 'data_change_invalid'
            if not (0.0 <= float(_d.score) <= 1.0):
                return 'data_score_range'
            _ts = getattr(_d, 'timestamp', None)
            if not isinstance(_ts, datetime):
                return 'timestamp_invalid'
            _ref = datetime.now(_ts.tzinfo) if _ts.tzinfo else _now
            _age = (_ref - _ts).total_seconds()
            if _age < -60:
                return 'future'
            if _age > 86400:
                return 'stale'
        return None

    def fetch_sentiment_data(self) -> SentimentResponse:
        """
        获取情绪数据（带缓存）

        Returns:
            SentimentResponse: 情绪数据响应
        """
        if not getattr(self, '_enabled', True):
            self._cache.clear()
            return SentimentResponse(success=False, error_message='plugin_disabled')
        try:
            # 检查缓存是否有效(命中亦复查陈旧/错误/降级,毒化缓存不交付)
            if self._is_cache_valid():
                cached_response = self._cache.get('sentiment_data')
                if cached_response:
                    if self._response_bad_reason(cached_response) is None:
                        import copy as _copy
                        _out = _copy.deepcopy(cached_response)  # 不改缓存对象本身
                        _out.cache_used = True
                        return _out
                    self._cache.pop('sentiment_data', None)
                    self._last_fetch_time = None

            # 获取新数据
            response = self._fetch_raw_sentiment_data()
            if response is None:
                self._cache.pop('sentiment_data', None)
                return SentimentResponse(success=False, data=[],
                                         composite_score=None,
                                         error_message='raw_fetch_returned_none')

            # 陈旧/未来/error/degraded/composite非有限:标降级不缓存为成功
            _bad = self._response_bad_reason(response)
            if _bad is not None and getattr(response, 'success', None) is True:
                response.degraded = True
                response.stale = _bad in ('stale', 'future')
                if _bad == 'composite_invalid':
                    response.composite_score = None  # 非有限分不交付
                if not getattr(response, 'error_message', None):
                    response.error_message = f'degraded:{_bad}'
                response.has_real_data = False
                self._cache.pop('sentiment_data', None)
                self._last_fetch_error = response.error_message
                return response

            # 计算综合评分(success须真bool,字符串'false'不启用)
            if response.success is True and response.data:
                response.composite_score = self.calculate_composite_sentiment(response.data)
                if response.composite_score is None:
                    # 无可计算分量不冒充成功缓存
                    response.degraded = True
                    response.error_message = 'degraded:composite_unavailable'
                    response.has_real_data = False
                    self._cache.pop('sentiment_data', None)
                    self._last_fetch_error = response.error_message
                    return response
                # 质量分另设字段, 不覆写子类来源标签(real/simulated/...)
                try:
                    _q = self.validate_data_quality(response.data)
                    response.quality_score = (float(_q) if isinstance(_q, (int, float)) and not isinstance(_q, bool) and _q == _q and abs(_q) != float('inf') else None)
                except Exception:
                    response.quality_score = None
                response.has_real_data = (response.data_quality == 'real')

            if response.success is True and response.data:
                import copy as _copy
                self._cache['sentiment_data'] = _copy.deepcopy(response)
                self._last_fetch_time = datetime.now()
            else:
                self._cache.pop('sentiment_data',None); self._last_fetch_error=getattr(response,'error_message',None) or 'empty'

            return response

        except Exception as e:
            return SentimentResponse(
                success=False,
                error_message=f"获取情绪数据失败: {str(e)}",
                update_time=datetime.now()
            )

    @abstractmethod
    def _fetch_raw_sentiment_data(self) -> SentimentResponse:
        """
        获取原始情绪数据（子类实现）

        Returns:
            SentimentResponse: 原始情绪数据响应
        """
        pass

    def _is_cache_valid(self) -> bool:
        """检查缓存是否有效"""
        if self._last_fetch_time is None:
            return False

        return is_fresh_dt(self._last_fetch_time, self._cache_duration)

    def get_default_config(self) -> Dict[str, Any]:
        """获取默认配置"""
        return {
            'cache_duration_minutes': 5,
            'retry_attempts': 3,
            'timeout_seconds': 30,
            'enabled': True
        }

    def validate_config(self, config: Dict[str, Any]) -> bool:
        """验证配置有效性"""
        if not isinstance(config, dict) or 'enabled' not in config:
            return False
        from core.bool_parsing import strict_bool
        # 字符串 "false" 是合法禁用配置;无法解析的值拒绝
        return isinstance(config['enabled'], bool) or str(config['enabled']).strip().lower() in (
            'true','false','1','0','yes','no','on','off')


# 兼容别名:旧导入路径不破,但与实现层同名基类不是同一个类
BaseSentimentPlugin = InterfaceBaseSentimentPlugin
