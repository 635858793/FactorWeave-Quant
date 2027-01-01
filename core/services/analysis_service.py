"""
统一分析服务 - 架构精简重构版本

整合所有分析管理器功能，提供统一的技术分析和指标计算接口。
整合AnalysisManager、IndicatorCombinationManager、UnifiedIndicatorService等。
完全重构以符合15个核心服务的架构精简目标。
"""

from core.bool_parsing import strict_bool
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, List, Optional, Union, Callable, Tuple, Set
from collections import defaultdict, deque
import numpy as np
import pandas as pd

from loguru import logger

from .base_service import BaseService
from ..events import EventBus, get_event_bus
from ..containers import ServiceContainer, get_service_container
from core.indicator_service import calculate_indicator, batch_calculate_indicators
from analysis.pattern_base import SignalType


class IndicatorType(Enum):
    """指标类型"""
    TREND = "trend"               # 趋势指标
    MOMENTUM = "momentum"         # 动量指标
    VOLATILITY = "volatility"     # 波动率指标
    VOLUME = "volume"             # 成交量指标
    OSCILLATOR = "oscillator"     # 振荡指标
    SUPPORT_RESISTANCE = "support_resistance"  # 支撑阻力
    PATTERN = "pattern"           # 形态识别
    CUSTOM = "custom"             # 自定义指标


class AnalysisType(Enum):
    """分析类型"""
    TECHNICAL = "technical"       # 技术分析
    FUNDAMENTAL = "fundamental"   # 基本面分析
    QUANTITATIVE = "quantitative"  # 量化分析
    SENTIMENT = "sentiment"       # 情绪分析
    STATISTICAL = "statistical"   # 统计分析


class TimeFrame(Enum):
    """时间周期"""
    MINUTE_1 = "1m"
    MINUTE_5 = "5m"
    MINUTE_15 = "15m"
    MINUTE_30 = "30m"
    HOUR_1 = "1h"
    HOUR_4 = "4h"
    DAILY = "1d"
    WEEKLY = "1w"
    MONTHLY = "1M"


@dataclass
class IndicatorValue:
    """指标值"""
    indicator_id: str
    symbol: str
    timestamp: datetime
    value: Union[float, Dict[str, float]]
    timeframe: TimeFrame
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class IndicatorConfig:
    """指标配置"""
    indicator_id: str
    name: str
    indicator_type: IndicatorType
    parameters: Dict[str, Any] = field(default_factory=dict)
    dependencies: List[str] = field(default_factory=list)
    enabled: bool = True
    cache_enabled: bool = True
    update_frequency: int = 60  # 更新频率（秒）


@dataclass
class TechnicalSignal:
    """技术信号"""
    signal_id: str
    symbol: str
    signal_type: SignalType
    strength: float  # 信号强度 0-1
    confidence: float = None  # 未校准,不冒充概率
    source_indicator: str = ''
    price_target: Optional[Decimal] = None
    stop_loss: Optional[Decimal] = None
    generated_time: datetime = field(default_factory=datetime.now)
    expiry_time: Optional[datetime] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    score: float = 0.0  # 未校准规则评分
    confidence_calibrated: bool = False

    def __post_init__(self):
        if self.confidence is not None:
            if not self.score:
                self.score = float(self.confidence)
            self.confidence = None


@dataclass
class AnalysisResult:
    """分析结果"""
    analysis_id: str
    symbol: str
    analysis_type: AnalysisType
    timeframe: TimeFrame
    result_data: Dict[str, Any]
    signals: List[TechnicalSignal] = field(default_factory=list)
    generated_time: datetime = field(default_factory=datetime.now)
    confidence: float = 0.0
    summary: str = ""


@dataclass
class MarketData:
    """市场数据"""
    symbol: str
    timestamp: datetime
    open_price: Decimal
    high_price: Decimal
    low_price: Decimal
    close_price: Decimal
    volume: int
    amount: Optional[Decimal] = None

    @property
    def ohlcv(self) -> Tuple[Decimal, Decimal, Decimal, Decimal, int]:
        """返回OHLCV元组"""
        return (self.open_price, self.high_price, self.low_price, self.close_price, self.volume)


@dataclass
class AnalysisMetrics:
    """分析服务指标"""
    total_indicators: int = 0
    active_indicators: int = 0
    calculated_indicators: int = 0
    total_signals: int = 0
    active_signals: int = 0
    total_analysis: int = 0  # 保留向后兼容
    total_analyses: int = 0  # 新字段：总分析次数
    failed_analyses: int = 0  # 新字段：失败分析次数
    cache_hits: int = 0
    cache_misses: int = 0
    avg_calculation_time: float = 0.0
    last_update: datetime = field(default_factory=datetime.now)


class AnalysisService(BaseService):
    """
    统一分析服务 - 架构精简重构版本

    整合所有分析管理器功能：
    - AnalysisManager: 技术分析管理
    - IndicatorCombinationManager: 指标组合管理
    - UnifiedIndicatorService: 统一指标服务
    - IndicatorDependencyManager: 指标依赖管理
    - RealtimeComputeEngine: 实时计算引擎
    - CustomIndicatorManager: 自定义指标管理

    提供统一的分析接口，支持：
    1. 技术指标计算和管理
    2. 指标组合和依赖分析
    3. 技术信号生成和跟踪
    4. 实时数据分析
    5. 自定义指标开发
    6. 分析结果缓存和优化
    7. 多时间框架分析
    8. 量化分析和回测
    """

    def __init__(self, service_container: Optional[ServiceContainer] = None):
        """初始化分析服务"""
        super().__init__()
        self.service_name = "AnalysisService"

        # 依赖注入
        self._service_container = service_container or get_service_container()

        # 指标管理
        self._indicators: Dict[str, IndicatorConfig] = {}
        self._indicator_values: Dict[str, Dict[str, IndicatorValue]] = defaultdict(dict)
        self._indicator_lock = threading.RLock()

        # 信号管理
        self._signals: Dict[str, TechnicalSignal] = {}
        self._active_signals: Dict[str, TechnicalSignal] = {}
        self._signal_history: List[TechnicalSignal] = []
        self._signal_lock = threading.RLock()

        # 分析结果管理
        self._analysis_results: Dict[str, AnalysisResult] = {}
        self._analysis_lock = threading.RLock()

        # 市场数据缓存
        self._market_data: Dict[str, Dict[TimeFrame, List[MarketData]]] = defaultdict(lambda: defaultdict(list))
        self._market_data_lock = threading.RLock()

        # 统一缓存服务（强制）
        self._unified_cache = None
        self._cache_namespace = 'analysis_service'
        self._init_unified_cache()

        # 分析配置
        self._analysis_config = {
            "enable_real_time": True,
            "cache_size": 10000,
            "max_history_days": 365,
            "calculation_timeout": 30.0,
            "enable_parallel_calculation": True,
            "default_timeframe": TimeFrame.DAILY,
            "signal_expiry_hours": 24,
        }

        # 服务指标
        self._analysis_metrics = AnalysisMetrics()

        # 线程和锁
        self._service_lock = threading.RLock()

        logger.info("AnalysisService initialized for architecture simplification")

    def _init_unified_cache(self) -> None:
        """初始化统一缓存服务（强制）"""
        from core.services.cache_service import CacheService
        
        if self._service_container and self._service_container.is_registered(CacheService):
            self._unified_cache = self._service_container.resolve(CacheService)
            logger.debug(f"AnalysisService 已连接到统一缓存服务，命名空间: {self._cache_namespace}")
        else:
            self._unified_cache = None
            logger.debug(f"{self.__class__.__name__} 统一缓存服务未注册，缓存功能降级为空操作")

    def _get_from_cache(self, key: str, cache_type: str = 'indicator') -> Optional[Any]:
        """从缓存获取数据 - 使用统一缓存服务"""
        if self._unified_cache is None:
            return None
        
        namespaced_key = f"{cache_type}:{key}"
        return self._unified_cache.get(namespaced_key, namespace=self._cache_namespace)

    def _put_to_cache(self, key: str, value: Any, cache_type: str = 'indicator', ttl: Optional[Any] = None) -> None:
        """将数据放入缓存 - 使用统一缓存服务"""
        if self._unified_cache is None:
            return
        namespaced_key = f"{cache_type}:{key}"
        ttl_delta = None
        if ttl is not None:
            if isinstance(ttl, (int, float)):
                ttl_delta = timedelta(seconds=ttl)
            elif isinstance(ttl, timedelta):
                ttl_delta = ttl
        self._unified_cache.set(namespaced_key, value, ttl=ttl_delta, namespace=self._cache_namespace)

    def _do_initialize(self) -> None:
        """执行具体的初始化逻辑"""
        try:
            logger.info("Initializing AnalysisService core components...")

            # 1. 初始化基础指标
            self._initialize_basic_indicators()

            # 2. 加载分析配置
            self._load_analysis_config()

            # 3. 启动实时计算引擎
            self._start_calculation_engine()

            logger.info("AnalysisService initialized successfully")

        except Exception as e:
            logger.error(f"[ERROR] Failed to initialize AnalysisService: {e}")
            raise

    def _initialize_basic_indicators(self) -> None:
        """初始化基础指标"""
        try:
            # 移动平均线指标
            ma_indicators = [
                IndicatorConfig("ma_5", "5日移动平均", IndicatorType.TREND, {"period": 5}),
                IndicatorConfig("ma_10", "10日移动平均", IndicatorType.TREND, {"period": 10}),
                IndicatorConfig("ma_20", "20日移动平均", IndicatorType.TREND, {"period": 20}),
                IndicatorConfig("ma_50", "50日移动平均", IndicatorType.TREND, {"period": 50}),
                IndicatorConfig("ma_200", "200日移动平均", IndicatorType.TREND, {"period": 200}),
            ]

            # 技术指标
            tech_indicators = [
                IndicatorConfig("rsi", "相对强弱指数", IndicatorType.MOMENTUM, {"period": 14}),
                IndicatorConfig("macd", "MACD", IndicatorType.MOMENTUM, {"fast": 12, "slow": 26, "signal": 9}),
                IndicatorConfig("bollinger", "布林带", IndicatorType.VOLATILITY, {"period": 20, "std": 2}),
                IndicatorConfig("kdj", "KDJ", IndicatorType.OSCILLATOR, {"k_period": 9, "d_period": 3}),
                IndicatorConfig("volume_ma", "成交量均线", IndicatorType.VOLUME, {"period": 20}),
            ]

            with self._indicator_lock:
                for indicator in ma_indicators + tech_indicators:
                    self._indicators[indicator.indicator_id] = indicator
                    self._analysis_metrics.total_indicators += 1
                    if indicator.enabled:
                        self._analysis_metrics.active_indicators += 1

            logger.info("Basic indicators initialized")

        except Exception as e:
            logger.error(f"Failed to initialize basic indicators: {e}")

    def _load_analysis_config(self) -> None:
        """加载分析配置"""
        try:
            # 这里可以从配置服务加载配置
            logger.info("Analysis configuration loaded")

        except Exception as e:
            logger.error(f"Failed to load analysis config: {e}")

    def _start_calculation_engine(self) -> None:
        """启动计算引擎"""
        try:
            # 在真实环境中会启动后台线程进行实时计算
            logger.info("Calculation engine started")

        except Exception as e:
            logger.error(f"Failed to start calculation engine: {e}")

    # 指标管理接口

    def register_indicator(self, config: IndicatorConfig) -> bool:
        """注册指标"""
        try:
            from core.bool_parsing import strict_bool as _sb
            config.enabled = _sb(config.enabled, default=False)
            with self._indicator_lock:
                _old = self._indicators.get(config.indicator_id)
                if _old is None:
                    self._analysis_metrics.total_indicators += 1
                elif _sb(_old.enabled, default=False):
                    self._analysis_metrics.active_indicators -= 1
                self._indicators[config.indicator_id] = config
                if config.enabled:
                    self._analysis_metrics.active_indicators += 1

            logger.info(f"Indicator registered: {config.indicator_id}")
            return True

        except Exception as e:
            logger.error(f"Failed to register indicator {config.indicator_id}: {e}")
            return False

    def calculate_indicator(self, indicator_id: str, symbol: str,
                            timeframe: TimeFrame = TimeFrame.DAILY,
                            start_date: Optional[datetime] = None,
                            end_date: Optional[datetime] = None) -> List[IndicatorValue]:
        """计算指标"""
        try:
            if indicator_id not in self._indicators:
                logger.error(f"Indicator {indicator_id} not found")
                self.last_calculate_error = f"indicator_not_found:{indicator_id}"
                return []

            config = self._indicators[indicator_id]
            if not strict_bool(getattr(config, 'enabled', True)):
                logger.warning(f"Indicator {indicator_id} disabled, refuse calculate")
                self.last_calculate_error = f"indicator_disabled:{indicator_id}"
                return []

            # 获取市场数据
            market_data = self._get_market_data(symbol, timeframe, start_date, end_date)
            if not market_data:
                self.last_calculate_error = f"no_market_data:{symbol}"
                return []

            # 计算指标值
            values = self._compute_indicator_values(config, market_data)

            # 缓存结果(迭代71: 空结果不入缓存;键含日期与参数防错配)
            if values:
                _params = getattr(config, 'parameters', None) or getattr(config, 'params', None) or {}
                cache_key = (f"{indicator_id}_{symbol}_{timeframe.value}_"
                             f"{start_date}_{end_date}_{sorted(_params.items()) if isinstance(_params, dict) else _params}")
                self._put_to_cache(cache_key, __import__('copy').deepcopy(values), cache_type='indicator')
            _bucket = self._indicator_values[indicator_id]
            for value in values:
                # deepcopy入桶:调用方改返回对象不得毒化指标桶/信号源
                _bucket[f"{symbol}_{timeframe.value}_{value.timestamp}"] = \
                    __import__('copy').deepcopy(value)
            while len(_bucket) > 10000:  # 迭代127: 指标值容量上限
                _bucket.pop(next(iter(_bucket)), None)

            self._analysis_metrics.calculated_indicators += 1
            self.last_calculate_error = None if values else f"no_indicator_values:{indicator_id}:{symbol}"
            logger.info(f"Calculated indicator {indicator_id} for {symbol}")
            return __import__('copy').deepcopy(values)

        except Exception as e:
            logger.error(f"Failed to calculate indicator {indicator_id}: {e}")
            self.last_calculate_error = f"calculate_failed:{indicator_id}:{type(e).__name__}"
            return []

    def _compute_indicator_values(self, config: IndicatorConfig, market_data: List[MarketData]) -> List[IndicatorValue]:
        """计算指标值的核心逻辑"""
        try:
            values = []

            if config.indicator_type == IndicatorType.TREND:
                values = self._calculate_trend_indicator(config, market_data)
            elif config.indicator_type == IndicatorType.MOMENTUM:
                values = self._calculate_momentum_indicator(config, market_data)
            elif config.indicator_type == IndicatorType.VOLATILITY:
                values = self._calculate_volatility_indicator(config, market_data)
            elif config.indicator_type == IndicatorType.VOLUME:
                values = self._calculate_volume_indicator(config, market_data)
            elif config.indicator_type == IndicatorType.OSCILLATOR:
                values = self._calculate_oscillator_indicator(config, market_data)
            else:
                logger.warning(f"Unsupported indicator type: {config.indicator_type}")

            return values

        except Exception as e:
            logger.error(f"Failed to compute indicator values: {e}")
            return []

    def _calculate_trend_indicator(self, config: IndicatorConfig, market_data: List[MarketData]) -> List[IndicatorValue]:
        """计算趋势指标"""
        values = []
        if "ma" in config.indicator_id:
            period = config.parameters.get("period", 20)
            prices = np.array([float(data.close_price) for data in market_data])

            if len(prices) >= period:
                ma_values = np.convolve(prices, np.ones(period) / period, mode='valid')
                for idx, ma_value in enumerate(ma_values):
                    data_idx = period - 1 + idx
                    values.append(IndicatorValue(
                        indicator_id=config.indicator_id,
                        symbol=market_data[data_idx].symbol,
                        timestamp=market_data[data_idx].timestamp,
                        value=float(ma_value),
                        timeframe=TimeFrame.DAILY
                    ))

        return values

    def _calculate_momentum_indicator(self, config: IndicatorConfig, market_data: List[MarketData]) -> List[IndicatorValue]:
        """计算动量指标"""
        values = []
        if config.indicator_id == "rsi":
            period = config.parameters.get("period", 14)
            values = self._calculate_rsi(market_data, period)
        elif config.indicator_id == "macd":
            fast = config.parameters.get("fast", 12)
            slow = config.parameters.get("slow", 26)
            signal = config.parameters.get("signal", 9)
            values = self._calculate_macd(market_data, fast, slow, signal)

        return values

    def _calculate_rsi(self, market_data: List[MarketData], period: int) -> List[IndicatorValue]:
        """计算RSI - 统一服务优先, 结果无效(含 None/空/无列)时回退本地计算"""
        values = []
        if len(market_data) < period + 1:
            return values

        try:
            df = pd.DataFrame([{
                'close': float(data.close_price),
                'high': float(data.high_price) if hasattr(data, 'high_price') else float(data.close_price),
                'low': float(data.low_price) if hasattr(data, 'low_price') else float(data.close_price),
                'volume': float(data.volume) if hasattr(data, 'volume') else 0
            } for data in market_data])

            result = calculate_indicator('RSI', df, timeperiod=period)

            if isinstance(result, pd.DataFrame) and 'RSI' in result.columns:
                rsi_values = result['RSI'].values
                for i, rsi_val in enumerate(rsi_values):
                    if not np.isnan(rsi_val) and i < len(market_data):
                        values.append(IndicatorValue(
                            indicator_id="rsi",
                            symbol=market_data[i].symbol,
                            timestamp=market_data[i].timestamp,
                            value=rsi_val,
                            timeframe=TimeFrame.DAILY
                        ))
                if values:
                    return values
                logger.warning("统一服务计算RSI返回空结果，使用本地计算")
            else:
                logger.warning("统一服务计算RSI返回无效结果，使用本地计算")
        except Exception as e:
            logger.warning(f"统一服务计算RSI失败，使用本地计算: {e}")

        # 本地计算回退
        prices = np.array([float(data.close_price) for data in market_data])

        if len(prices) < period + 1:
            return values

        deltas = np.diff(prices)
        gains = np.where(deltas > 0, deltas, 0.0)
        losses = np.where(deltas < 0, -deltas, 0.0)

        avg_gains = np.convolve(gains, np.ones(period) / period, mode='valid')
        avg_losses = np.convolve(losses, np.ones(period) / period, mode='valid')

        rsi_values = np.full(len(avg_gains), np.nan)  # 平盘无信号,不报100假超买
        valid_mask = avg_losses != 0
        rsi_values[(avg_losses == 0) & (avg_gains > 0)] = 100.0
        rs = np.divide(avg_gains, avg_losses, where=valid_mask, out=np.zeros_like(avg_gains))
        rsi_values[valid_mask] = 100.0 - (100.0 / (1.0 + rs[valid_mask]))

        for idx, rsi_val in enumerate(rsi_values):
            if rsi_val != rsi_val:
                continue
            data_idx = period + idx
            if data_idx < len(market_data):
                values.append(IndicatorValue(
                    indicator_id="rsi",
                    symbol=market_data[data_idx].symbol,
                    timestamp=market_data[data_idx].timestamp,
                    value=float(rsi_val),
                    timeframe=TimeFrame.DAILY
                ))

        return values

    def _calculate_macd(self, market_data: List[MarketData], fast: int, slow: int, signal: int) -> List[IndicatorValue]:
        """计算MACD - 统一服务优先, 结果无效(含 None/空)时回退本地计算"""
        values = []

        try:
            df = pd.DataFrame([{
                'close': float(data.close_price),
                'high': float(data.high_price) if hasattr(data, 'high_price') else float(data.close_price),
                'low': float(data.low_price) if hasattr(data, 'low_price') else float(data.close_price),
                'volume': float(data.volume) if hasattr(data, 'volume') else 0
            } for data in market_data])

            result = calculate_indicator('MACD', df, fastperiod=fast, slowperiod=slow, signalperiod=signal)

            if isinstance(result, pd.DataFrame):
                macd_values = result.get('MACD', pd.Series())
                signal_values = result.get('MACDSignal', pd.Series())
                hist_values = result.get('MACDHist', pd.Series())

                for i in range(len(market_data)):
                    if i < len(macd_values) and i < len(signal_values) and i < len(hist_values):
                        macd_val = macd_values.iloc[i] if i < len(macd_values) else np.nan
                        signal_val = signal_values.iloc[i] if i < len(signal_values) else np.nan
                        hist_val = hist_values.iloc[i] if i < len(hist_values) else np.nan

                        if not (np.isnan(macd_val) or np.isnan(signal_val) or np.isnan(hist_val)):
                            values.append(IndicatorValue(
                                indicator_id="macd",
                                symbol=market_data[i].symbol,
                                timestamp=market_data[i].timestamp,
                                value={
                                    "macd": float(macd_val),
                                    "signal": float(signal_val),
                                    "histogram": float(hist_val)
                                },
                                timeframe=TimeFrame.DAILY
                            ))
                if values:
                    return values
                logger.warning("统一服务计算MACD返回空结果，使用本地计算")
            else:
                logger.warning("统一服务计算MACD返回无效结果，使用本地计算")
        except Exception as e:
            logger.warning(f"统一服务计算MACD失败，使用本地计算: {e}")

        # 本地计算回退
        prices = [float(data.close_price) for data in market_data]

        if len(prices) < slow:
            return values

        ema_fast = self._calculate_ema(prices, fast)
        ema_slow = self._calculate_ema(prices, slow)

        macd_line = [fast_val - slow_val for fast_val, slow_val in zip(ema_fast, ema_slow)]
        signal_line = self._calculate_ema(macd_line, signal)
        histogram = [macd - sig for macd, sig in zip(macd_line, signal_line)]

        for i, data in enumerate(market_data):
            if i < len(macd_line) and i < len(signal_line) and i < len(histogram):
                values.append(IndicatorValue(
                    indicator_id="macd",
                    symbol=data.symbol,
                    timestamp=data.timestamp,
                    value={
                        "macd": macd_line[i],
                        "signal": signal_line[i],
                        "histogram": histogram[i]
                    },
                    timeframe=TimeFrame.DAILY
                ))

        return values

    def _calculate_ema(self, prices: List[float], period: int) -> List[float]:
        """计算指数移动平均（向量化）"""
        if not prices or len(prices) < period:
            return []

        return pd.Series(prices).ewm(span=period, adjust=False).mean().tolist()

    def _calculate_volatility_indicator(self, config: IndicatorConfig, market_data: List[MarketData]) -> List[IndicatorValue]:
        """计算波动率指标"""
        values = []
        if config.indicator_id == "bollinger":
            period = config.parameters.get("period", 20)
            std_dev = config.parameters.get("std", 2)
            values = self._calculate_bollinger_bands(market_data, period, std_dev)

        return values

    def _calculate_bollinger_bands(self, market_data: List[MarketData], period: int, std_dev: int) -> List[IndicatorValue]:
        """计算布林带（向量化）"""
        values = []
        prices = pd.Series([float(data.close_price) for data in market_data])

        if len(prices) < period:
            return values

        ma = prices.rolling(window=period).mean().values
        std = prices.rolling(window=period).std(ddof=0).values

        for i in range(period - 1, len(market_data)):
            values.append(IndicatorValue(
                indicator_id="bollinger",
                symbol=market_data[i].symbol,
                timestamp=market_data[i].timestamp,
                value={
                    "upper": float(ma[i] + std_dev * std[i]),
                    "middle": float(ma[i]),
                    "lower": float(ma[i] - std_dev * std[i])
                },
                timeframe=TimeFrame.DAILY
            ))

        return values

    def _calculate_volume_indicator(self, config: IndicatorConfig, market_data: List[MarketData]) -> List[IndicatorValue]:
        """计算成交量指标"""
        values = []
        # 简化实现
        return values

    def _calculate_oscillator_indicator(self, config: IndicatorConfig, market_data: List[MarketData]) -> List[IndicatorValue]:
        """计算振荡指标"""
        values = []
        # 简化实现
        return values

    # 信号生成接口

    # 指标新鲜窗口:按周期给数根K线容忍(日线覆盖周末/短假期),
    # 超窗=陈旧不得生成新鲜 active signal;未来戳除60s时钟偏差外拒绝。
    _SIGNAL_MAX_AGE = {
        TimeFrame.MINUTE_1: timedelta(minutes=30),
        TimeFrame.MINUTE_5: timedelta(hours=2),
        TimeFrame.MINUTE_15: timedelta(hours=4),
        TimeFrame.MINUTE_30: timedelta(hours=8),
        TimeFrame.HOUR_1: timedelta(hours=24),
        TimeFrame.HOUR_4: timedelta(hours=72),
        TimeFrame.DAILY: timedelta(days=7),
        TimeFrame.WEEKLY: timedelta(days=21),
        TimeFrame.MONTHLY: timedelta(days=62),
    }

    def generate_signals(self, symbol: str, timeframe: TimeFrame = TimeFrame.DAILY) -> List[TechnicalSignal]:
        """生成技术信号"""
        try:
            signals = []
            if isinstance(timeframe, str):
                timeframe = TimeFrame(timeframe)
            if not isinstance(symbol, str) or not symbol.strip():
                self.last_signal_error = f"indicator_invalid_symbol:{symbol!r}"
                self.last_signal_degraded = True
                return []

            # 获取指标值
            rsi_values = self.get_indicator_values("rsi", symbol, timeframe)
            ma_values = self.get_indicator_values("ma_20", symbol, timeframe)
            # 未预计算/无指标值=未评估,与真实评估后无信号区分
            _reject = None
            latest_rsi = rsi_values[-1] if rsi_values else None
            if latest_rsi is None:
                _reject = f"indicator_missing:rsi:{symbol}"
            else:
                import math as _math
                from core.symbol_identity import symbols_match as _symbols_match
                _v = getattr(latest_rsi, 'value', None)
                _ts = getattr(latest_rsi, 'timestamp', None)
                if getattr(latest_rsi, 'indicator_id', None) != 'rsi' or \
                        not _symbols_match(getattr(latest_rsi, 'symbol', None), symbol):
                    _reject = f"indicator_symbol_mismatch:rsi:{symbol}"
                elif isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                        or not _math.isfinite(float(_v)) or not (0.0 <= float(_v) <= 100.0):
                    _reject = f"indicator_invalid_value:rsi:{symbol}"
                elif not isinstance(_ts, datetime):
                    _reject = f"indicator_invalid_timestamp:rsi:{symbol}"
                else:
                    from core.cache_freshness import is_fresh_dt as _is_fresh_dt
                    _max_age = self._SIGNAL_MAX_AGE.get(timeframe, timedelta(days=7))
                    if not _is_fresh_dt(_ts, _max_age):
                        _now = datetime.now(_ts.tzinfo) if _ts.tzinfo else datetime.now()
                        _age_s = (_now - _ts).total_seconds()
                        _reject = (f"indicator_future:rsi:{symbol}" if _age_s < -60
                                   else f"indicator_stale:rsi:{symbol}")
            self.last_signal_error = _reject
            self.last_signal_degraded = _reject is not None

            if latest_rsi is not None and _reject is None:
                _rsi_v = float(latest_rsi.value)
                _meta = {"rsi_value": _rsi_v,
                         "rsi_timestamp": latest_rsi.timestamp.isoformat(),
                         "stale": False, "degraded": False}
                # RSI超买超卖信号
                if _rsi_v > 70:
                    signals.append(TechnicalSignal(
                        signal_id=str(uuid.uuid4()),
                        symbol=symbol,
                        signal_type=SignalType.SELL,
                        strength=min((_rsi_v - 70) / 30, 1.0),
                        score=0.7,  # RSI规则先验未校准
                        source_indicator="rsi",
                        metadata=dict(_meta)
                    ))
                elif _rsi_v < 30:
                    signals.append(TechnicalSignal(
                        signal_id=str(uuid.uuid4()),
                        symbol=symbol,
                        signal_type=SignalType.BUY,
                        strength=min((30 - _rsi_v) / 30, 1.0),
                        score=0.7,  # RSI规则先验未校准
                        source_indicator="rsi",
                        metadata=dict(_meta)
                    ))

            # 存储信号
            with self._signal_lock:
                # 迭代127: 信号过期真执行+总量封顶
                _cfg = getattr(self, '_analysis_config', None) or {}
                _exp_h = (_cfg.get('signal_expiry_hours', 24) if isinstance(_cfg, dict) else getattr(_cfg, 'signal_expiry_hours', 24)) or 24
                _cut = datetime.now() - timedelta(hours=float(_exp_h))
                for _sid in [k for k, v in self._active_signals.items()
                             if getattr(v, 'generated_time', None) and v.generated_time < _cut]:
                    self._active_signals.pop(_sid, None)
                for signal in signals:
                    self._signals[signal.signal_id] = signal
                    self._active_signals[signal.signal_id] = signal
                while len(self._signals) > 10000:
                    self._signals.pop(next(iter(self._signals)), None)
                while len(self._active_signals) > 10000:
                    self._active_signals.pop(next(iter(self._active_signals)), None)
                    self._analysis_metrics.total_signals += 1
                    self._analysis_metrics.active_signals += 1

            logger.info(f"Generated {len(signals)} signals for {symbol}")
            return signals

        except Exception as e:
            logger.error(f"Failed to generate signals for {symbol}: {e}")
            self.last_signal_error = str(e)
            self.last_signal_degraded = True
            return []

    # 数据管理接口

    def add_market_data(self, data: MarketData, timeframe: TimeFrame = TimeFrame.DAILY) -> bool:
        """添加市场数据:校验 symbol/时间/有限正价后 deepcopy 入桶。

        活引用入桶会让调用方事后改价/改 symbol 毒化内部数据;
        无效数据拒绝入桶并记 last_market_data_error,返回 False 不假成功。
        """
        try:
            import math as _math
            if isinstance(timeframe, str):
                timeframe = TimeFrame(timeframe)
            if not isinstance(timeframe, TimeFrame):
                raise ValueError(f"invalid timeframe: {timeframe!r}")
            _symbol = getattr(data, 'symbol', None)
            if not isinstance(_symbol, str) or not _symbol.strip():
                raise ValueError(f"invalid symbol: {_symbol!r}")
            _ts = getattr(data, 'timestamp', None)
            if not isinstance(_ts, datetime):
                raise ValueError(f"invalid timestamp: {_ts!r}")
            _now = datetime.now(_ts.tzinfo) if _ts.tzinfo else datetime.now()
            if (_ts - _now).total_seconds() > 60:
                raise ValueError(f"future timestamp: {_ts!r}")

            def _pos_price(_name):
                _v = getattr(data, _name, None)
                if isinstance(_v, bool) or _v is None:
                    raise ValueError(f"invalid {_name}: {_v!r}")
                try:
                    _f = float(_v)
                except (TypeError, ValueError, OverflowError):
                    raise ValueError(f"invalid {_name}: {_v!r}")
                # Decimal NaN/Infinity 经 float 同样非有限;字符串价格拒绝
                if isinstance(_v, str) or not _math.isfinite(_f) or _f <= 0:
                    raise ValueError(f"invalid {_name}: {_v!r}")
                return _f

            _o, _h = _pos_price('open_price'), _pos_price('high_price')
            _l, _c = _pos_price('low_price'), _pos_price('close_price')
            if _h < _l:
                raise ValueError(f"high<low: {_h}<{_l}")
            _vol = getattr(data, 'volume', None)
            if isinstance(_vol, bool) or _vol is None or isinstance(_vol, str):
                raise ValueError(f"invalid volume: {_vol!r}")
            try:
                _vol_f = float(_vol)
            except (TypeError, ValueError, OverflowError):
                raise ValueError(f"invalid volume: {_vol!r}")
            if not _math.isfinite(_vol_f) or _vol_f < 0:
                raise ValueError(f"invalid volume: {_vol!r}")
            _amt = getattr(data, 'amount', None)
            if _amt is not None:
                if isinstance(_amt, bool) or isinstance(_amt, str):
                    raise ValueError(f"invalid amount: {_amt!r}")
                try:
                    _amt_f = float(_amt)
                except (TypeError, ValueError, OverflowError):
                    raise ValueError(f"invalid amount: {_amt!r}")
                if not _math.isfinite(_amt_f) or _amt_f < 0:
                    raise ValueError(f"invalid amount: {_amt!r}")

            _stored = __import__('copy').deepcopy(data)
            _stored.symbol = _symbol.strip()
            with self._market_data_lock:
                _bucket = self._market_data[_stored.symbol][timeframe]
                _bucket.append(_stored)
                # 保持数据量限制
                max_records = 1000
                if len(_bucket) > max_records:
                    self._market_data[_stored.symbol][timeframe] = _bucket[-max_records:]
            self.last_market_data_error = None
            return True
        except Exception as e:
            logger.error(f"Failed to add market data: {e}")
            self.last_market_data_error = str(e)
            return False

    def _get_market_data(self, symbol: str, timeframe: TimeFrame,
                         start_date: Optional[datetime] = None,
                         end_date: Optional[datetime] = None) -> List[MarketData]:
        """获取市场数据(所有返回分支 deepcopy,调用方改动不毒化内部桶)"""
        with self._market_data_lock:
            data = self._market_data.get(symbol, {}).get(timeframe, [])

            if start_date or end_date:
                filtered_data = []
                for d in data:
                    if start_date and d.timestamp < start_date:
                        continue
                    if end_date and d.timestamp > end_date:
                        continue
                    filtered_data.append(d)
                return __import__('copy').deepcopy(filtered_data)

            return __import__('copy').deepcopy(list(data))  # 迭代127: 不直返内部list

    # 公共接口方法

    def get_indicator_values(self, indicator_id: str, symbol: str,
                             timeframe: TimeFrame = TimeFrame.DAILY) -> List[IndicatorValue]:
        """获取指标值"""
        from core.bool_parsing import strict_bool as _sb
        _cfg = self._indicators.get(indicator_id)
        if _cfg is not None and not _sb(_cfg.enabled, default=False):
            return []  # 禁用指标不交付陈旧值
        with self._indicator_lock:
            indicator_data = self._indicator_values.get(indicator_id, {})
            values = []
            _prefix = f"{symbol}_{timeframe.value}_"  # 迭代127: 结构化键精确匹配防子串串号
            for key, value in indicator_data.items():
                if key.startswith(_prefix):
                    values.append(value)
            return __import__('copy').deepcopy(sorted(values, key=lambda x: x.timestamp))

    def get_signals(self, symbol: Optional[str] = None, active_only: bool = True) -> List[TechnicalSignal]:
        """获取信号"""
        with self._signal_lock:
            signals = list(self._active_signals.values()) if active_only else list(self._signals.values())
            if symbol:
                signals = [s for s in signals if s.symbol == symbol]
            return __import__('copy').deepcopy(signals)

    def get_analysis_metrics(self) -> AnalysisMetrics:
        """获取分析指标"""
        with self._service_lock:
            return __import__('copy').deepcopy(self._analysis_metrics)  # 读时不盖新鲜戳,副本防毒化
    
    async def cancel_previous_requests(self):
        """取消所有先前的分析请求（与ChartService保持接口一致）"""
        # AnalysisService目前主要是同步操作，没有长期运行的异步请求
        # 此方法提供接口兼容性，实际上清空缓存和待处理任务
        try:
            with self._analysis_lock:
                # 清理过期的分析结果缓存
                logger.debug("清理分析服务缓存")
                # 实际的取消逻辑可以在未来扩展
        except Exception as e:
            logger.error(f"取消分析请求时出错: {e}")
    
    async def analyze_stock(
        self, 
        stock_code: str, 
        analysis_type: str = 'comprehensive',
        kline_data: Optional[Any] = None,
        **kwargs
    ) -> Dict[str, Any]:
        """
        分析股票数据（异步接口）
        
        Args:
            stock_code: 股票代码
            analysis_type: 分析类型（comprehensive, technical, fundamental等）
            kline_data: K线数据（可选，如果提供则直接使用）
            **kwargs: 其他参数
        
        Returns:
            包含分析结果的字典
        """
        try:
            logger.info(f"开始分析股票: {stock_code}, 类型: {analysis_type}")
            
            result = {}
            
            # 如果提供了K线数据，进行技术指标计算
            if kline_data is not None and hasattr(kline_data, '__len__') and len(kline_data) > 0:
                try:
                    # 将K线数据转换为MarketData列表，复用现有指标计算能力
                    market_data_list = self._convert_kline_to_market_data(
                        stock_code, kline_data)

                    if not market_data_list:
                        logger.warning(f"K线数据无法转换为MarketData: {stock_code}")
                        result['data_available'] = False
                    else:
                        indicators = {}

                        # 简单移动平均线 (MA5/MA10/MA20/MA60)
                        for period in (5, 10, 20, 60):
                            ma_values = self._calculate_sma(market_data_list, period)
                            if ma_values:
                                indicators[f'ma{period}'] = ma_values

                        # RSI(14)
                        rsi_values = self._calculate_rsi(market_data_list, 14)
                        if rsi_values:
                            indicators['rsi'] = rsi_values

                        # MACD(12,26,9)
                        macd_values = self._calculate_macd(market_data_list, 12, 26, 9)
                        if macd_values:
                            indicators['macd'] = macd_values

                        # 布林带(20,2)
                        boll_values = self._calculate_bollinger_bands(market_data_list, 20, 2)
                        if boll_values:
                            indicators['boll'] = boll_values

                        result['indicators'] = indicators
                        result['technical_analysis'] = self._build_technical_summary(
                            market_data_list, indicators)
                        result['data_available'] = True

                        logger.info(
                            f"股票 {stock_code} 分析完成，数据条数: {len(kline_data)}，"
                            f"计算指标: {list(indicators.keys())}")

                except Exception as e:
                    logger.warning(f"处理K线数据时出错: {e}")
                    result['data_available'] = False
            else:
                logger.warning(f"未提供有效的K线数据: {stock_code}")
                result['data_available'] = False
            
            # 更新分析指标
            with self._service_lock:
                self._analysis_metrics.total_analyses += 1
            
            return result
            
        except Exception as e:
            logger.error(f"分析股票 {stock_code} 失败: {e}", exc_info=True)
            with self._service_lock:
                self._analysis_metrics.failed_analyses += 1
            return {
                'error': 'analysis failed',
                'data_available': False
            }

    def _convert_kline_to_market_data(self, symbol: str,
                                      kline_data: Any) -> List[MarketData]:
        """将K线DataFrame/列表转换为MarketData列表，供指标计算使用"""
        market_data_list = []
        try:
            if isinstance(kline_data, pd.DataFrame):
                df = kline_data.copy()
            elif isinstance(kline_data, list) and kline_data:
                df = pd.DataFrame(kline_data)
            elif isinstance(kline_data, dict) and kline_data:
                # 列式 {col: [..]} 与API计量口径一致, 此前恒转空致degraded扣费
                df = pd.DataFrame(kline_data)
            else:
                return market_data_list

            # 识别日期列（标准化后通常为 date/datetime/time）
            date_col = None
            for col in ('date', 'datetime', 'time', 'trade_date', '日期'):
                if col in df.columns:
                    date_col = col
                    break
            if date_col is None and isinstance(df.index, pd.DatetimeIndex):
                df = df.reset_index()
                date_col = df.columns[0]

            # 统一为小写列名
            df.columns = [str(c).lower() for c in df.columns]
            date_col = date_col.lower() if date_col else None

            # 身份/坏行整批门:行内身份列存在则全行核对,错票不贴
            # 请求标签;OHLC有限为正且关系成立、量额非负、日期
            # 不未来/不重复/严格递增,任一坏行整批拒绝不冒充完整
            # 全身份列(含 ts_code)逐行互核且与请求标的一致才贴标签:
            # 任一行未知/冲突/错票整批拒绝,不只取首身份列
            _id_cols = [c for c in ('symbol', 'code', 'stock_code', 'ts_code')
                        if c in df.columns]
            if _id_cols:
                from core.symbol_identity import identity_conflict as _ic, symbols_match as _sm
                for _i in range(len(df)):
                    _vals = [df[c].iloc[_i] for c in _id_cols]
                    if any(v is None or str(v).strip() in ('', 'nan', 'None', 'NaN', '<NA>')
                           for v in _vals) or _ic(_vals) \
                            or not all(_sm(v, symbol) for v in _vals):
                        logger.warning(f"分析{symbol}行内身份不一致整批拒绝: {_vals!r}")
                        return []
            if date_col is None or date_col not in df.columns:
                return []
            _times = pd.to_datetime(df[date_col], errors='coerce')
            if (_times.isna().any() or _times.duplicated().any()
                    or not _times.is_monotonic_increasing
                    or (_times > pd.Timestamp.now()
                        + pd.Timedelta(days=1)).any()):
                logger.warning(f"分析{symbol}日期坏行/未来/重复/乱序整批拒绝")
                return []
            _ohlc = {}
            for _c in ('open', 'high', 'low', 'close'):
                if _c not in df.columns:
                    return []
                _v = pd.to_numeric(df[_c], errors='coerce')
                if not (_v.notna() & np.isfinite(_v) & (_v > 0)).all():
                    logger.warning(f"分析{symbol} OHLC坏行整批拒绝")
                    return []
                _ohlc[_c] = _v
            if not ((_ohlc['high'] >= _ohlc['low'])
                    & (_ohlc['high'] >= _ohlc['open'])
                    & (_ohlc['high'] >= _ohlc['close'])
                    & (_ohlc['low'] <= _ohlc['open'])
                    & (_ohlc['low'] <= _ohlc['close'])).all():
                logger.warning(f"分析{symbol} OHLC关系坏行整批拒绝")
                return []
            for _c in ('volume', 'amount'):
                if _c in df.columns:
                    _v = pd.to_numeric(df[_c], errors='coerce')
                    if not (_v.notna() & np.isfinite(_v) & (_v >= 0)).all():
                        logger.warning(f"分析{symbol}量额坏行整批拒绝")
                        return []

            for _, row in df.iterrows():
                try:
                    timestamp = None
                    if date_col and date_col in df.columns:
                        raw_date = row.get(date_col)
                        if raw_date is not None and not (
                                isinstance(raw_date, float) and pd.isna(raw_date)):
                            timestamp = pd.to_datetime(raw_date)
                    if timestamp is None or pd.isna(timestamp):
                        continue  # 无日期不得刷now冒充新鲜

                    def _num(key: str) -> Optional[float]:
                        val = row.get(key)
                        if val is None:
                            return None
                        if isinstance(val, (float, np.floating)) and np.isnan(val):
                            return None
                        try:
                            return float(val)
                        except (TypeError, ValueError):
                            return None

                    close = _num('close')
                    if close is None:
                        continue

                    market_data_list.append(MarketData(
                        symbol=symbol,
                        timestamp=timestamp.to_pydatetime() if hasattr(timestamp, 'to_pydatetime') else timestamp,
                        open_price=Decimal(str(_num('open') or close)),
                        high_price=Decimal(str(_num('high') or close)),
                        low_price=Decimal(str(_num('low') or close)),
                        close_price=Decimal(str(close)),
                        volume=int(_num('volume') or 0),
                        amount=Decimal(str(_num('amount'))) if _num('amount') is not None else None,
                    ))
                except Exception:
                    continue
        except Exception as e:
            logger.debug(f"K线数据转换为MarketData失败: {e}")
        return market_data_list

    def _calculate_sma(self, market_data: List[MarketData],
                       period: int) -> List[IndicatorValue]:
        """计算简单移动平均线(SMA)"""
        values = []
        prices = np.array([float(d.close_price) for d in market_data])
        if len(prices) < period:
            return values
        ma_values = np.convolve(prices, np.ones(period) / period, mode='valid')
        for idx, ma_value in enumerate(ma_values):
            data_idx = period - 1 + idx
            values.append(IndicatorValue(
                indicator_id=f"ma{period}",
                symbol=market_data[data_idx].symbol,
                timestamp=market_data[data_idx].timestamp,
                value=float(ma_value),
                timeframe=TimeFrame.DAILY,
            ))
        return values

    def _build_technical_summary(self, market_data: List[MarketData],
                                 indicators: Dict[str, Any]) -> Dict[str, Any]:
        """基于指标生成技术分析摘要（趋势与信号）"""
        signals = []
        trend = 'unknown'

        if not market_data:
            return {'trend': trend, 'signals': signals}

        latest_close = float(market_data[-1].close_price)

        # 趋势判断：收盘价与 MA20 的相对位置
        ma20 = indicators.get('ma20', [])
        if ma20:
            last_ma20 = float(ma20[-1].value)
            trend = 'up' if latest_close > last_ma20 else 'down'
            signals.append({
                'name': 'MA20',
                'signal': 'bullish' if latest_close > last_ma20 else 'bearish',
                'desc': f"收盘价 {'高于' if latest_close > last_ma20 else '低于'} MA20({last_ma20:.2f})",
            })

        # RSI 超买超卖
        rsi = indicators.get('rsi', [])
        if rsi:
            last_rsi = float(rsi[-1].value)
            if last_rsi >= 70:
                signals.append({'name': 'RSI', 'signal': 'overbought',
                                'desc': f'RSI(14)={last_rsi:.1f} 超买'})
            elif last_rsi <= 30:
                signals.append({'name': 'RSI', 'signal': 'oversold',
                                'desc': f'RSI(14)={last_rsi:.1f} 超卖'})

        # MACD 柱状图方向
        macd = indicators.get('macd', [])
        if macd:
            last_macd = macd[-1].value
            if isinstance(last_macd, dict):
                hist = last_macd.get('histogram', 0)
                signals.append({
                    'name': 'MACD',
                    'signal': 'bullish' if hist > 0 else 'bearish',
                    'desc': f'MACD柱={hist:.4f}',
                })

        return {'trend': trend, 'signals': signals}

    def _do_health_check(self) -> Dict[str, Any]:
        """执行健康检查"""
        try:
            cache_stats = self._unified_cache.get_namespace_stats(self._cache_namespace) if self._unified_cache else {}
            return {
                "status": "unverified" if self._indicators else "degraded", "verified": False,
                "total_indicators": len(self._indicators),
                "active_indicators": self._analysis_metrics.active_indicators,
                "total_signals": len(self._signals),
                "active_signals": len(self._active_signals),
                "cache_stats": cache_stats,
            }

        except Exception as e:
            return {"status": "error", "error": str(e)}

    def _do_dispose(self) -> None:
        """清理资源"""
        try:
            logger.info("Disposing AnalysisService resources...")

            with self._indicator_lock:
                self._indicators.clear()
                self._indicator_values.clear()

            with self._signal_lock:
                self._signals.clear()
                self._active_signals.clear()

            with self._analysis_lock:
                self._analysis_results.clear()

            with self._market_data_lock:
                self._market_data.clear()

            if self._unified_cache:
                self._unified_cache.clear_namespace(self._cache_namespace)

            logger.info("AnalysisService disposed successfully")

        except Exception as e:
            logger.error(f"Error disposing AnalysisService: {e}")
            raise  # 释放失败上抛,基类不置终态可重试
