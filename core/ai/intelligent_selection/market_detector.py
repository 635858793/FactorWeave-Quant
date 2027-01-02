"""
市场状态检测模块

提供波动率分析、趋势强度分析、市场体制分类和流动性状态评估功能
"""

import numpy as np
import pandas as pd
from datetime import datetime
from typing import Dict, Any, Optional, List
from dataclasses import dataclass
from enum import Enum
from loguru import logger

from .config.selector_config import MarketDetectionConfig

class VolatilityState(Enum):
    """波动率状态"""
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    UNKNOWN = "unknown"  # 无数据未验证,不假设正常


class TrendStrengthState(Enum):
    """趋势强度状态"""
    WEAK = "weak"
    NORMAL = "normal"
    STRONG = "strong"
    UNKNOWN = "unknown"


class MarketRegime(Enum):
    """市场体制"""
    BULL = "bull"
    BEAR = "bear"
    SIDEWAYS = "sideways"
    VOLATILE = "volatile"
    STABLE = "stable"
    UNKNOWN = "unknown"


class LiquidityState(Enum):
    """流动性状态"""
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    UNKNOWN = "unknown"


@dataclass
class VolatilityAnalysis:
    """波动率分析结果"""
    level: VolatilityState
    historical_volatility: Optional[float]
    realized_volatility: Optional[float]
    volatility_ratio: Optional[float]
    timestamp: datetime
    status: str = 'measured'  # measured/unverified/stale
    data_timestamp: Optional[datetime] = None
    stale: Optional[bool] = None
    degraded: bool = False


@dataclass
class TrendStrengthAnalysis:
    """趋势强度分析结果"""
    level: TrendStrengthState
    strength: Optional[float]
    direction: str  # up, down, sideways, unknown
    timestamp: datetime
    score: Optional[float] = None  # |corr|未校准评分,非概率
    confidence: Optional[float] = None
    confidence_calibrated: bool = False
    status: str = 'measured'
    data_timestamp: Optional[datetime] = None
    stale: Optional[bool] = None
    degraded: bool = False


@dataclass
class MarketRegimeAnalysis:
    """市场体制分析结果"""
    regime: MarketRegime
    duration: Optional[int]  # 观测窗口天数,非体制持续天数
    characteristics: Dict[str, Any]
    timestamp: datetime
    score: Optional[float] = None  # 规则评分未校准,非概率
    confidence: Optional[float] = None
    confidence_calibrated: bool = False
    status: str = 'measured'
    data_timestamp: Optional[datetime] = None
    stale: Optional[bool] = None
    degraded: bool = False


@dataclass
class LiquidityAnalysis:
    """流动性分析结果"""
    level: LiquidityState
    score: Optional[float]
    factors: Dict[str, float]
    timestamp: datetime
    status: str = 'measured'
    data_timestamp: Optional[datetime] = None
    stale: Optional[bool] = None
    degraded: bool = False


@dataclass
class MarketState:
    """市场状态综合信息"""
    volatility: VolatilityAnalysis
    trend_strength: TrendStrengthAnalysis
    market_regime: MarketRegimeAnalysis
    liquidity: LiquidityAnalysis
    timestamp: datetime
    data_timestamp: Optional[datetime] = None
    stale: Optional[bool] = None
    degraded: bool = False
    status: str = 'measured'

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典格式"""
        return {
            'volatility': {
                'level': self.volatility.level.value,
                'historical_volatility': self.volatility.historical_volatility,
                'realized_volatility': self.volatility.realized_volatility,
                'volatility_ratio': self.volatility.volatility_ratio, 'status': self.volatility.status,
                'data_timestamp': self.volatility.data_timestamp.isoformat() if self.volatility.data_timestamp else None,
                'stale': self.volatility.stale, 'degraded': self.volatility.degraded
            },
            'trend_strength': {
                'level': self.trend_strength.level.value,
                'strength': self.trend_strength.strength,
                'direction': self.trend_strength.direction,
                'confidence': None, 'score': self.trend_strength.score, 'confidence_calibrated': False, 'status': self.trend_strength.status,
                'data_timestamp': self.trend_strength.data_timestamp.isoformat() if self.trend_strength.data_timestamp else None,
                'stale': self.trend_strength.stale, 'degraded': self.trend_strength.degraded
            },
            'market_regime': {
                'regime': self.market_regime.regime.value,
                'confidence': None, 'score': self.market_regime.score, 'confidence_calibrated': False, 'status': self.market_regime.status,
                'data_timestamp': self.market_regime.data_timestamp.isoformat() if self.market_regime.data_timestamp else None,
                'stale': self.market_regime.stale, 'degraded': self.market_regime.degraded,
                'duration': self.market_regime.duration,
                'characteristics': __import__('copy').deepcopy(self.market_regime.characteristics)
            },
            'liquidity': {
                'level': self.liquidity.level.value,
                'score': self.liquidity.score,
                'factors': __import__('copy').deepcopy(self.liquidity.factors), 'status': self.liquidity.status,
                'data_timestamp': self.liquidity.data_timestamp.isoformat() if self.liquidity.data_timestamp else None,
                'stale': self.liquidity.stale, 'degraded': self.liquidity.degraded
            },
            'timestamp': self.timestamp.isoformat(),
            'data_timestamp': self.data_timestamp.isoformat() if self.data_timestamp else None,
            'stale': self.stale, 'degraded': self.degraded, 'status': self.status
        }



_DEFAULT_MAX_DATA_AGE_DAYS = 14  # 日线含长假窗口;陈旧K线不得盖当前时间报measured

def _max_age_days(config) -> Optional[float]:
    _v = (config or {}).get('max_data_age_days', _DEFAULT_MAX_DATA_AGE_DAYS) \
        if isinstance(config, dict) else _DEFAULT_MAX_DATA_AGE_DAYS
    import math as _m
    if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
            or not _m.isfinite(_v) or _v <= 0:
        return None
    return float(_v)

def _freshness(kdata, max_age_days=_DEFAULT_MAX_DATA_AGE_DAYS):
    """返回 (data_timestamp, stale):无时间信息 stale=None(未知不冒充新鲜);
    多时间列末值冲突/不可解析 stale=True;末值超龄 stale=True。"""
    try:
        _lasts = []
        for _c in ('date', 'timestamp', 'time', 'datetime'):
            if _c in kdata.columns:
                _ts = pd.to_datetime(kdata[_c], errors='coerce')
                if _ts.isna().any() or len(_ts) == 0:
                    return None, True
                _lasts.append(_ts.iloc[-1])
        if isinstance(kdata.index, pd.DatetimeIndex) and len(kdata.index):
            _lasts.append(kdata.index[-1])
        _attrs = getattr(kdata, 'attrs', {}) or {}
        for _k in ('data_timestamp', 'as_of', 'timestamp'):
            if _attrs.get(_k) is not None:
                _v = pd.to_datetime(_attrs[_k], errors='coerce')
                if pd.isna(_v):
                    return None, True
                _lasts.append(_v)
                break
        if not _lasts:
            return None, None
        _norm = []
        for _t in _lasts:
            _t = pd.Timestamp(_t)
            if _t.tzinfo is not None:
                _t = _t.tz_convert('Asia/Shanghai').tz_localize(None)
            _norm.append(_t)
        if max(_norm) - min(_norm) > pd.Timedelta(days=1):
            return min(_norm).to_pydatetime(), True
        _last = max(_norm)
        _age = (pd.Timestamp.now() - _last).total_seconds() / 86400.0
        return _last.to_pydatetime(), bool(_age > float(max_age_days))
    except Exception:
        return None, True

def _panel_ok(kdata) -> bool:
    """身份单标的+时间单调不未来;多标的拼接/倒序/未来不得报measured。"""
    try:
        # 全身份列跨列互核(各列单值但彼此错票也拒绝)+attrs身份/降级标记互核
        from core.symbol_identity import validate_identity_columns, identity_conflict
        _attrs = getattr(kdata, 'attrs', {}) or {}
        _attr_ids = [_attrs[k] for k in ('symbol','stock_code','code','ts_code')
                     if _attrs.get(k) is not None and str(_attrs.get(k)).strip()]
        if _attr_ids and identity_conflict(_attr_ids):
            return False
        if any(c in kdata.columns for c in ('symbol','stock_code','code','ts_code')):
            validate_identity_columns(kdata, expected=_attr_ids[0] if _attr_ids else None)
        from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
        for _k in ('degraded','partial','stale'):
            if _k in _attrs and _attrs[_k] is not None and (not _ivb(_attrs[_k]) or _sb(_attrs[_k])):
                return False
        if 'complete' in _attrs and _attrs['complete'] is not None \
                and (not _ivb(_attrs['complete']) or not _sb(_attrs['complete'])):
            return False
        if _attrs.get('error') or _attrs.get('errors'):
            return False
        _tcol=next((c for c in ('date','timestamp','time','datetime') if c in kdata.columns),None)
        if _tcol is not None:
            _ts=pd.to_datetime(kdata[_tcol],errors='coerce')
            if _ts.isna().any() or not _ts.is_monotonic_increasing or _ts.duplicated().any():
                return False
            from core.future_gate import axis_has_future as _ahf221
            if _ahf221(_ts, date_only=_tcol in ('date',)):
                return False
        elif isinstance(kdata.index,pd.DatetimeIndex):
            if not kdata.index.is_monotonic_increasing or kdata.index.has_duplicates:
                return False
            from core.future_gate import axis_has_future as _ahf221
            if _ahf221(kdata.index):
                return False
        return True
    except Exception:
        return False

class VolatilityAnalyzer:
    """波动率分析器"""
    
    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self.high_threshold = config.get('high_vol_threshold', 0.25)
        self.low_threshold = config.get('low_vol_threshold', 0.05)
        self.window_size = config.get('window_size', 20)
        import math as _m
        if isinstance(self.window_size,bool) or not isinstance(self.window_size,int) or self.window_size<=0: self.window_size=None
        if any(isinstance(x,bool) or not isinstance(x,(int,float)) or not _m.isfinite(x) or x<0 for x in (self.high_threshold,self.low_threshold)) or not (self.low_threshold<self.high_threshold):
            self.high_threshold=self.low_threshold=None
    
    def analyze(self, kdata: pd.DataFrame) -> VolatilityAnalysis:
        """分析波动率状态"""
        try:
            _max_age = _max_age_days(self.config)
            _data_ts, _stale = _freshness(kdata, _max_age or _DEFAULT_MAX_DATA_AGE_DAYS)
            if _max_age is None or _stale:
                return self._get_default_analysis(_data_ts, _stale)
            if self.window_size is None or self.high_threshold is None or len(kdata) < self.window_size or not _panel_ok(kdata):
                return self._get_default_analysis(_data_ts, _stale)
            # 迭代101: NaN/Inf收盘价不得判NORMAL measured
            _close = pd.to_numeric(kdata['close'], errors='coerce')
            if not np.isfinite(_close.to_numpy(dtype=float)).all() or (_close <= 0).any():
                return self._get_default_analysis()
            # 计算收益率
            returns = _close.pct_change().dropna()
            
            # 计算历史波动率
            historical_vol = returns.std() * np.sqrt(252)
            
            # 计算实现波动率（短期）
            realized_vol = returns.tail(self.window_size).std() * np.sqrt(252)
            if not (np.isfinite(historical_vol) and np.isfinite(realized_vol)):
                return self._get_default_analysis()
            
            # 波动率状态分类
            if historical_vol > self.high_threshold:
                level = VolatilityState.HIGH
            elif historical_vol < self.low_threshold:
                level = VolatilityState.LOW
            else:
                level = VolatilityState.NORMAL
            
            return VolatilityAnalysis(
                level=level,
                historical_volatility=historical_vol,
                realized_volatility=realized_vol,
                volatility_ratio=realized_vol / historical_vol if historical_vol > 0 else None,
                timestamp=datetime.now(), data_timestamp=_data_ts, stale=_stale,
                degraded=_stale is None
            )
            
        except Exception as e:
            logger.error(f"波动率分析失败: {e}")
            return self._get_default_analysis()
    
    def _get_default_analysis(self, data_timestamp=None, stale=None) -> VolatilityAnalysis:
        """获取默认分析结果"""
        return VolatilityAnalysis(
            level=VolatilityState.UNKNOWN,
            historical_volatility=None,
            realized_volatility=None,
            volatility_ratio=None,
            timestamp=datetime.now(),
            status='stale' if stale else 'unverified',
            data_timestamp=data_timestamp, stale=stale, degraded=True
        )


class TrendStrengthAnalyzer:
    """趋势强度分析器"""
    
    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self.strong_threshold = config.get('strong_threshold', 0.8)
        self.weak_threshold = config.get('weak_threshold', 0.2)
        self.lookback_period = config.get('lookback_period', 50)
        import math as _m
        if isinstance(self.lookback_period,bool) or not isinstance(self.lookback_period,int) or self.lookback_period<2: self.lookback_period=None
        if any(isinstance(x,bool) or not isinstance(x,(int,float)) or not _m.isfinite(x) or x<0 for x in (self.strong_threshold,self.weak_threshold)) or not (self.weak_threshold<self.strong_threshold):
            self.strong_threshold=self.weak_threshold=None
    
    def analyze(self, kdata: pd.DataFrame, market_data: Dict[str, Any]) -> TrendStrengthAnalysis:
        """分析趋势强度"""
        try:
            _max_age = _max_age_days(self.config)
            _data_ts, _stale = _freshness(kdata, _max_age or _DEFAULT_MAX_DATA_AGE_DAYS)
            if _max_age is None or _stale:
                return self._get_default_analysis(_data_ts, _stale)
            if self.lookback_period is None or self.strong_threshold is None or len(kdata) < self.lookback_period or not _panel_ok(kdata):
                return self._get_default_analysis(_data_ts, _stale)
            close_prices = pd.to_numeric(kdata['close'], errors='coerce').tail(self.lookback_period)
            if not np.isfinite(close_prices.to_numpy(dtype=float)).all() or (close_prices <= 0).any():
                return self._get_default_analysis()
            # 计算线性回归斜率
            x = np.arange(len(close_prices))
            y = close_prices.values
            slope, intercept = np.polyfit(x, y, 1)
            
            # 标准化斜率
            normalized_slope = slope / close_prices.mean()
            
            # 计算趋势强度
            strength = abs(normalized_slope)
            
            # 判断趋势方向
            if slope > 0:
                direction = 'up'
            elif slope < 0:
                direction = 'down'
            else:
                direction = 'sideways'
            
            # 趋势强度分类
            if strength > self.strong_threshold:
                level = TrendStrengthState.STRONG
            elif strength < self.weak_threshold:
                level = TrendStrengthState.WEAK
            else:
                level = TrendStrengthState.NORMAL
            
            # 计算置信度
            correlation = np.corrcoef(x, y)[0, 1]
            score = abs(correlation) if not np.isnan(correlation) else None
            
            return TrendStrengthAnalysis(
                level=level,
                strength=strength,
                direction=direction,
                score=score,
                timestamp=datetime.now(), data_timestamp=_data_ts, stale=_stale,
                degraded=_stale is None
            )
            
        except Exception as e:
            logger.error(f"趋势强度分析失败: {e}")
            return self._get_default_analysis()
    
    def _get_default_analysis(self, data_timestamp=None, stale=None) -> TrendStrengthAnalysis:
        """获取默认分析结果"""
        return TrendStrengthAnalysis(
            level=TrendStrengthState.UNKNOWN,
            strength=None,
            direction='unknown',
            timestamp=datetime.now(),
            status='stale' if stale else 'unverified',
            data_timestamp=data_timestamp, stale=stale, degraded=True
        )


class MarketRegimeClassifier:
    """市场体制分类器"""
    
    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self.classification_period = config.get('classification_period', 30)
        if isinstance(self.classification_period,bool) or not isinstance(self.classification_period,int) or self.classification_period<2: self.classification_period=None
    
    def classify(self, kdata: pd.DataFrame, 
                volatility_analysis: VolatilityAnalysis,
                trend_analysis: TrendStrengthAnalysis) -> MarketRegimeAnalysis:
        """分类市场体制"""
        try:
            _max_age = _max_age_days(self.config)
            _data_ts, _stale = _freshness(kdata, _max_age or _DEFAULT_MAX_DATA_AGE_DAYS)
            if _max_age is None or _stale:
                return self._get_default_analysis(_data_ts, _stale)
            if (self.classification_period is None or len(kdata) < self.classification_period
                    or volatility_analysis.status != 'measured'
                    or trend_analysis.status != 'measured'
                    or getattr(volatility_analysis, 'stale', None)
                    or getattr(trend_analysis, 'stale', None)):
                return self._get_default_analysis(_data_ts, _stale)
            
            close_prices = pd.to_numeric(kdata['close'],errors='coerce').tail(self.classification_period)
            if not np.isfinite(close_prices.to_numpy(dtype=float)).all() or (close_prices<=0).any():
                return self._get_default_analysis()
            # 计算总收益率
            total_return = (close_prices.iloc[-1] - close_prices.iloc[0]) / close_prices.iloc[0]
            if not np.isfinite(total_return):
                return self._get_default_analysis()
            
            # 分析特征
            characteristics = {
                'volatility_level': volatility_analysis.level.value,
                'trend_strength': trend_analysis.strength,
                'trend_direction': trend_analysis.direction,
                'total_return': total_return,
                'realized_vol': volatility_analysis.realized_volatility
            }
            
            # 体制分类逻辑
            if total_return > 0.1 and trend_analysis.direction == 'up':
                regime = MarketRegime.BULL
                score = min(1.0, abs(total_return) * 2)
            elif total_return < -0.1 and trend_analysis.direction == 'down':
                regime = MarketRegime.BEAR
                score = min(1.0, abs(total_return) * 2)
            elif volatility_analysis.level == VolatilityState.HIGH:
                regime = MarketRegime.VOLATILE
                score = min(1.0, volatility_analysis.realized_volatility or 0.0)
            elif abs(total_return) < 0.05:
                regime = MarketRegime.SIDEWAYS
                score = max(0.0, 1.0 - abs(total_return) / 0.05)
            else:
                regime = MarketRegime.STABLE
                score = min(1.0, abs(total_return))
            
            return MarketRegimeAnalysis(
                regime=regime,
                score=score,
                duration=self.classification_period,
                characteristics=characteristics,
                timestamp=datetime.now(), data_timestamp=_data_ts, stale=_stale,
                degraded=_stale is None
            )
            
        except Exception as e:
            logger.error(f"市场体制分类失败: {e}")
            return self._get_default_analysis()
    
    def _get_default_analysis(self, data_timestamp=None, stale=None) -> MarketRegimeAnalysis:
        """获取默认分析结果"""
        return MarketRegimeAnalysis(
            regime=MarketRegime.UNKNOWN,
            duration=None,
            characteristics={},
            timestamp=datetime.now(),
            status='stale' if stale else 'unverified',
            data_timestamp=data_timestamp, stale=stale, degraded=True
        )


class LiquidityStateAssessor:
    """流动性状态评估器"""
    
    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self.low_threshold = config.get('low_threshold', 0.3)
    
    def assess(self, market_data: Dict[str, Any]) -> LiquidityAnalysis:
        """评估流动性状态"""
        _data_ts, _stale = None, None
        try:
            if isinstance(market_data, dict):
                for _k in ('data_timestamp', 'timestamp', 'as_of', 'date'):
                    if market_data.get(_k) is not None:
                        _v = pd.to_datetime(market_data[_k], errors='coerce')
                        if pd.isna(_v):
                            return self._get_default_analysis(None, True)
                        _v = pd.Timestamp(_v)
                        if _v.tzinfo is not None:
                            _v = _v.tz_convert('Asia/Shanghai').tz_localize(None)
                        _data_ts = _v.to_pydatetime()
                        _max_age = _max_age_days(self.config)
                        if _max_age is None:
                            return self._get_default_analysis(_data_ts, True)
                        _stale = bool((datetime.now() - _data_ts).total_seconds()
                                      / 86400.0 > _max_age)
                        if _stale:
                            return self._get_default_analysis(_data_ts, True)
                        break
            factors = {}
            _scores = []  # 只用实测因子,不给中性地板
            
            # 基于成交量的评估
            if 'volume' in market_data:
                volume = market_data['volume']
                if isinstance(volume, (list, np.ndarray)) and len(volume) > 0:
                    if any(isinstance(v,bool) for v in list(volume)):
                        return self._get_default_analysis()
                    avg_volume = np.mean(volume)
                    recent_volume = volume[-1] if len(volume) > 0 else avg_volume
                    
                    if not (np.isfinite(avg_volume) and np.isfinite(recent_volume)) or avg_volume <= 0 or recent_volume < 0:
                        return self._get_default_analysis()
                    volume_ratio = recent_volume / avg_volume
                    volume_score = min(volume_ratio, 2.0) / 2.0  # 归一化到0-1
                    factors['volume_ratio'] = volume_ratio
                    _scores.append((volume_score, 0.6))
            
            # 基于价差的评估（如果有相关数据）
            if 'spread' in market_data:
                spread = market_data['spread']
                if isinstance(spread, bool) or not isinstance(spread, (int, float)) or not np.isfinite(spread) or spread < 0:
                    return self._get_default_analysis()
                spread_score = max(0, 1 - spread * 10)  # 假设价差越小流动性越好
                factors['spread_score'] = spread_score
                _scores.append((spread_score, 0.4))
            
            if not _scores:
                return self._get_default_analysis()
            score = sum(s * w for s, w in _scores) / sum(w for _, w in _scores)
            if not np.isfinite(score):
                return self._get_default_analysis()
            # 流动性状态分类
            if score < self.low_threshold:
                level = LiquidityState.LOW
            elif score > 0.7:
                level = LiquidityState.HIGH
            else:
                level = LiquidityState.NORMAL
            
            return LiquidityAnalysis(
                level=level,
                score=score,
                factors=factors,
                timestamp=datetime.now(), data_timestamp=_data_ts, stale=_stale,
                degraded=_stale is None
            )
            
        except Exception as e:
            logger.error(f"流动性评估失败: {e}")
            return self._get_default_analysis()
    
    def _get_default_analysis(self, data_timestamp=None, stale=None) -> LiquidityAnalysis:
        """获取默认分析结果"""
        return LiquidityAnalysis(
            level=LiquidityState.UNKNOWN,
            score=None,
            factors={},
            timestamp=datetime.now(),
            status='stale' if stale else 'unverified',
            data_timestamp=data_timestamp, stale=stale, degraded=True
        )


class MarketStateDetector:
    """市场状态检测器"""
    
    def __init__(self, config: MarketDetectionConfig):
        self.config = config
        
        # 获取各组件的配置字典
        volatility_config = config.volatility if config.volatility else {}
        trend_config = config.trend if config.trend else {}
        regime_config = config.regime if config.regime else {}
        liquidity_config = config.liquidity if config.liquidity else {}
        
        self.volatility_analyzer = VolatilityAnalyzer(volatility_config)
        self.trend_analyzer = TrendStrengthAnalyzer(trend_config)
        self.regime_classifier = MarketRegimeClassifier(regime_config)
        self.liquidity_assessor = LiquidityStateAssessor(liquidity_config)
        
        logger.info("市场状态检测器初始化完成")
    
    def detect_market_state(self, 
                          kdata: pd.DataFrame,
                          market_data: Dict[str, Any]) -> MarketState:
        """综合检测市场状态"""
        try:
            # 波动率分析
            volatility = self.volatility_analyzer.analyze(kdata)
            
            # 趋势强度分析  
            trend_strength = self.trend_analyzer.analyze(kdata, market_data)
            
            # 市场体制分类
            market_regime = self.regime_classifier.classify(
                kdata, volatility, trend_strength
            )
            
            # 流动性状态评估
            liquidity = self.liquidity_assessor.assess(market_data)
            
            _data_ts, _stale = _freshness(kdata)
            _degraded = bool(_stale or _stale is None
                             or any(getattr(_c, 'status', None) != 'measured'
                                    for _c in (volatility, trend_strength,
                                               market_regime, liquidity)))
            market_state = MarketState(
                volatility=volatility,
                trend_strength=trend_strength,
                market_regime=market_regime,
                liquidity=liquidity,
                timestamp=datetime.now(),
                data_timestamp=_data_ts, stale=_stale, degraded=_degraded,
                status='stale' if _stale else ('degraded' if _degraded else 'measured')
            )
            
            logger.debug(f"市场状态检测完成: {market_regime.regime.value}, "
                        f"波动率: {volatility.level.value}, "
                        f"趋势强度: {trend_strength.level.value}")
            
            return market_state
            
        except Exception as e:
            logger.error(f"市场状态检测失败: {e}")
            return self._get_default_market_state()
    
    def _get_default_market_state(self) -> MarketState:
        """获取默认市场状态"""
        default_volatility = VolatilityAnalysis(
            level=VolatilityState.UNKNOWN,
            historical_volatility=None,
            realized_volatility=None,
            volatility_ratio=None,
            timestamp=datetime.now(), status='unverified'
        )
        
        default_trend = TrendStrengthAnalysis(
            level=TrendStrengthState.UNKNOWN,
            strength=None,
            direction='unknown',
            timestamp=datetime.now(), status='unverified'
        )
        
        default_regime = MarketRegimeAnalysis(
            regime=MarketRegime.UNKNOWN,
            duration=None,
            characteristics={},
            timestamp=datetime.now(), status='unverified'
        )
        
        default_liquidity = LiquidityAnalysis(
            level=LiquidityState.UNKNOWN,
            score=None,
            factors={},
            timestamp=datetime.now(), status='unverified'
        )
        
        return MarketState(
            volatility=default_volatility,
            trend_strength=default_trend,
            market_regime=default_regime,
            liquidity=default_liquidity,
            timestamp=datetime.now(), stale=None, degraded=True, status='unverified'
        )