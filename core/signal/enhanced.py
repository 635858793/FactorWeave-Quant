"""
增强的交易信号系统 - 无 hikyuu 依赖

完全基于 pandas 和 TA-Lib 实现，支持多因子、机器学习、信号权重、
技术/基本面/量价等多维度因子的综合信号系统。
"""

from core.bool_parsing import strict_bool
import numpy as np
import pandas as pd
from typing import Dict, Any, List, Optional, Tuple
from datetime import datetime
from dataclasses import dataclass, field

from .base import BaseSignal, Signal
from core.services.enhanced_indicator_service import EnhancedIndicatorService
from loguru import logger


@dataclass
class SignalStrength:
    """信号强度组件"""
    trend: float = 0.0
    momentum: float = 0.0
    volume: float = 0.0
    volatility: float = 0.0
    ml: float = 0.0
    total: float = 0.0
    
    def to_dict(self) -> Dict[str, float]:
        """转换为字典"""
        return {
            'trend': self.trend,
            'momentum': self.momentum,
            'volume': self.volume,
            'volatility': self.volatility,
            'ml': self.ml,
            'total': self.total
        }


class EnhancedSignal(BaseSignal):
    """
    增强的交易信号系统 - 无 hikyuu 依赖
    
    支持多因子、机器学习、信号权重、技术/基本面/量价等多维度因子。
    完全基于 pandas 和 TA-Lib 实现，替代原有的 hikyuu SignalBase 继承。
    """

    def __init__(self, name: str = "EnhancedSignal", params: Optional[Dict[str, Any]] = None):
        super().__init__(name)
        
        # 默认参数
        # 仅保留真正参与计算的参数 (旧版 kdj/boll/cci/obv/dmi/volume_ratio 等
        # 假参数从不被读取, 传入静默无效)。未知参数直接报错, 不假成功。
        default_params = {
            "n_fast": 12, "n_slow": 26, "n_signal": 9,
            "rsi_window": 14, "rsi_buy_threshold": 30, "rsi_sell_threshold": 70,
            "trend_strength": 0.02,
            # 信号量纲: base 上限 0.8 (MA金叉.3+MACD金叉.3+RSI.2), final≈base*0.8。
            # 旧默认 2.0 恒不可达, 三入口永不发信号。0.4 = 双金叉(0.48)或金叉+RSI(0.40)。
            "min_signal_strength": 0.4,
            "atr_period": 14,
            "enable_ml": False, "ml_model_path": None, "ml_features": [],
            "ml_threshold": 0.6, "ml_weight": 0.2,
        }
        
        if params and 'enable_ml' in params:
            params = dict(params); params['enable_ml'] = strict_bool(params['enable_ml'])
        if params:
            unknown = set(params) - set(default_params)
            if unknown:
                raise ValueError(f"EnhancedSignal 未知参数: {sorted(unknown)}")
            default_params.update(params)
        
        for key, value in default_params.items():
            self.set_param(key, value)
        
        # 增强信号特有属性
        self.signal_history: List[Tuple[datetime, int]] = []  # 历史信号
        self.last_signal = 0      # 上一个信号
        self.market_regime = "unknown"
        self.volatility = 0.0     # 市场波动率
        self._prev_macd_state = None  # MACD先前交叉状态: True=金叉, False=死叉, None=初始
        self._prev_ma_state = None    # MA先前交叉状态: True=金叉, False=死叉, None=初始
        self.ml_model = None
        try:
            from core.containers import get_service_container
            container = get_service_container()
            self._enhanced_indicator_service = container.resolve(EnhancedIndicatorService)
        except Exception:
            self._enhanced_indicator_service = EnhancedIndicatorService()
        
        # 加载机器学习模型
        if self.get_param("enable_ml") and self.get_param("ml_model_path"):
            self._load_ml_model()

    def _load_ml_model(self):
        """加载机器学习模型"""
        try:
            import joblib
            model_path = self.get_param("ml_model_path")
            if model_path:
                self.ml_model = joblib.load(model_path)
                logger.info(f"成功加载机器学习模型: {model_path}")
        except Exception as e:
            logger.warning(f"加载机器学习模型失败: {str(e)}")
            self.ml_model = None

    def _calculate_ml_signal(self, data: pd.DataFrame) -> float:
        """计算机器学习信号"""
        if not self.ml_model or not self.get_param("enable_ml"):
            return 0.0
        
        try:
            features = self._prepare_ml_features(data)
            if features is None or len(features) == 0:
                self.last_ml_error = 'ml_features_empty'
                self.last_ml_degraded = True
                return 0.0
            
            # 获取最后一个时间点的预测
            latest_features = features[-1:] if len(features) > 1 else features
            prediction = self.ml_model.predict_proba(latest_features)[:, 1]
            
            import math as _m
            _p = float(prediction[-1])
            _thr = self.get_param("ml_threshold")
            if not _m.isfinite(_p) or isinstance(_thr, bool) \
                    or not isinstance(_thr, (int, float)) or not _m.isfinite(_thr):
                self.last_ml_error = f'ml_prediction_non_finite:{_p!r}'
                self.last_ml_degraded = True
                return 0.0
            self.last_ml_error = None
            self.last_ml_degraded = False
            return _p if _p > _thr else 0.0
            
        except Exception as e:
            self.last_ml_error = str(e)
            self.last_ml_degraded = True
            logger.warning(f"机器学习信号计算错误(降级,非真中性): {str(e)}")
            return 0.0

    def _prepare_ml_features(self, data: pd.DataFrame) -> Optional[np.ndarray]:
        """准备机器学习特征"""
        try:
            features = []
            ml_features = self.get_param("ml_features", [])
            
            if not ml_features:
                # 默认特征
                ml_features = ["close", "volume", "rsi"]
            
            for feature_name in ml_features:
                if feature_name == "close":
                    features.append(data['close'].values)
                elif feature_name == "volume" and 'volume' in data.columns:
                    features.append(data['volume'].values)
                elif feature_name == "rsi":
                    rsi = self._enhanced_indicator_service.calculate_indicator(
                        'RSI', data, {'period': self.get_param("rsi_window")}
                    )
                    if rsi is not None and not rsi.empty:
                        features.append(rsi.values)
                # 可扩展更多特征
            
            if not features:
                return None
                
            # 确保所有特征长度一致
            min_length = min(len(f) for f in features)
            features = [f[:min_length] for f in features]
            
            return np.column_stack(features)
            
        except Exception as e:
            logger.warning(f"准备机器学习特征失败: {str(e)}")
            return None

    def clone(self) -> 'EnhancedSignal':
        """克隆增强信号实例"""
        cloned = EnhancedSignal(name=self.name)
        cloned._params = __import__('copy').deepcopy(self._params)
        cloned._cache = __import__('copy').deepcopy(self._cache)
        cloned.signal_history = __import__('copy').deepcopy(self.signal_history)
        cloned.last_signal = self.last_signal
        cloned.market_regime = self.market_regime
        cloned.volatility = self.volatility
        cloned._prev_macd_state = self._prev_macd_state
        cloned._prev_ma_state = self._prev_ma_state
        cloned.ml_model = self.ml_model
        return cloned

    # ---- 统一信号序列: 实时与批量共用同一实现 (旧版两套 RSI/EMA 口径漂移,
    # 实时还用上一根的 market_regime 缩放当根信号) ----
    def _signal_series(self, data: pd.DataFrame) -> np.ndarray:
        from core.indicators.indicators_algorithm import calc_macd, calc_rsi
        n = len(data)
        close = data['close'].astype(float)
        if not np.isfinite(close.values).all():
            self.degraded = True; self.partial = True
            self.last_error = 'non_finite_close'
        ma_fast = close.rolling(window=self.get_param("n_fast", 12)).mean()
        ma_slow = close.rolling(window=self.get_param("n_slow", 26)).mean()
        macd, macd_sig, _ = calc_macd(close, fast=self.get_param("n_fast", 12),
                                      slow=self.get_param("n_slow", 26),
                                      signal=self.get_param("n_signal", 9))
        rsi = calc_rsi(close, n=self.get_param("rsi_window", 14))
        base = np.zeros(n, dtype=np.float64)
        def _cross(a, b):
            bull = (a > b).fillna(False).values
            valid = (a.notna() & b.notna()).values
            prev = np.roll(bull, 1); prev[0] = bull[0]
            prev_valid = np.roll(valid, 1); prev_valid[0] = False
            golden = bull & ~prev & valid & prev_valid
            death = ~bull & prev & valid & prev_valid
            return golden, death
        for a, b in ((ma_fast, ma_slow), (macd, macd_sig)):
            g, d = _cross(a, b)
            base[g] += 0.3; base[d] -= 0.3
        rsi_v = rsi.values
        base[np.nan_to_num(rsi_v, nan=50.0) < self.get_param("rsi_buy_threshold", 30)] += 0.2
        base[np.nan_to_num(rsi_v, nan=50.0) > self.get_param("rsi_sell_threshold", 70)] -= 0.2
        # market regime 当根计算 (close vs ma_slow), 实时/批量一致
        rel = ((close - ma_slow) / ma_slow).values
        ts = self.get_param("trend_strength", 0.02)
        mult = np.where(rel > ts, 1.2, np.where(rel < -ts, 0.8, 1.0))
        mult = np.where(np.isnan(rel), 1.0, mult)
        ml_w = float(self.get_param("ml_weight", 0.2))
        final = base * (1 - ml_w) * mult
        if self.get_param("enable_ml") and self.ml_model and n:
            final[-1] += self._calculate_ml_signal(data) * ml_w
            if getattr(self, 'last_ml_degraded', False):
                self.degraded = True
        self._last_regime = ("bullish" if rel[-1] > ts else
                             "bearish" if rel[-1] < -ts else "neutral") if n and not np.isnan(rel[-1]) else "unknown"
        return final

    def _calculate(self, data: pd.DataFrame, record=None) -> float:
        if data is None or data.empty:
            return 0.0
        series = self._signal_series(data)
        signal_strength = float(series[-1])
        self.market_regime = getattr(self, '_last_regime', 'unknown')
        self.volatility = self._calculate_volatility_pandas(data)
        timestamp = data.index[-1]
        thr = float(self.get_param("min_signal_strength", 0.4))
        # 状态跃迁才记录; 回到中性重置 last_signal (旧版不重置, 一次买入后
        # 同方向信号被永久吞掉直到反向信号出现)
        state = 1 if signal_strength >= thr else -1 if signal_strength <= -thr else 0
        if state != 0 and state != self.last_signal:
            if record is not None:
                if state > 0 and hasattr(record, 'add_buy_signal'):
                    record.add_buy_signal(timestamp)
                elif state < 0 and hasattr(record, 'add_sell_signal'):
                    record.add_sell_signal(timestamp)
            self.signal_history.append((timestamp, state))
            self.signal_history = self.signal_history[-50:]
        self.last_signal = state
        return signal_strength

    def _calculate_volatility_pandas(self, data: pd.DataFrame) -> float:
        try:
            returns = data['close'].pct_change().dropna()
            w = self.get_param("atr_period", 14)
            if len(returns) >= w:
                v = returns.rolling(window=w).std().iloc[-1]
                if pd.isna(v):
                    self.last_volatility_error = 'insufficient_returns'; return None
                self.last_volatility_error = None
                return float(v)
            self.last_volatility_error = 'insufficient_returns'
            return None
        except Exception as e:
            self.last_volatility_error = str(e)
            return None

    def calculate_signal(self, data: pd.DataFrame) -> Dict[str, Any]:
        if data is None or data.empty:
            raise ValueError("EnhancedSignal: empty data")
        value = self._calculate(data)
        return {"signal": value, "degraded": bool(getattr(self, 'degraded', False)),
                "last_error": getattr(self, 'last_error', None),
                "volatility": self.volatility,
                "info": {"current_signal": value, "timestamp": data.index[-1],
                         "data_points": len(data), "market_regime": self.market_regime,
                         "min_signal_strength": self.get_param("min_signal_strength")}}

    def calculate_signals_batch(self, data: pd.DataFrame) -> np.ndarray:
        """批量信号序列, 与逐根 _calculate(data.iloc[:i+1]) 末值等价 (ML 除外:
        ML 只对最后一根预测, 历史根不回填)。"""
        if data is None or data.empty:
            return np.array([], dtype=np.float64)
        return self._signal_series(data)

    def calculate(self, data: pd.DataFrame, symbol: str = ""):
        """信号列表入口 (工厂 calculate_signals 走此路; 旧版继承基类
        _check_buy_signal 恒 None, enhanced 永远返回空列表)。只发状态跃迁。"""
        self.last_error = None; self.degraded = False; self.partial = False
        if data is None or len(data) == 0:
            self.last_error = 'insufficient_data'; self.degraded = True
            return []
        try:
            series = self.calculate_signals_batch(data)
        except Exception as e:
            self.last_error = str(e); self.degraded = True
            return []
        import math as _m
        thr = float(self.get_param("min_signal_strength", 0.4))
        if not _m.isfinite(thr):
            self.last_error = 'invalid_threshold'; self.degraded = True
            return []
        if getattr(self, 'last_ml_degraded', False):
            self.degraded = True
        out, state = [], 0
        for i, v in enumerate(series):
            if v is None or not _m.isfinite(float(v)):
                self.partial = True; continue
            cur = 1 if v >= thr else -1 if v <= -thr else 0
            if cur != 0 and cur != state:
                out.append(Signal(symbol=symbol, timestamp=data.index[i],
                                  signal_type='buy' if cur > 0 else 'sell',
                                  price=float(data['close'].iloc[i]),
                                  strength=min(abs(float(v)), 1.0),
                                  confidence=min(abs(float(v)), 1.0),
                                  reason='EnhancedSignal state transition'))
            state = cur
        return out

    def update_params(self, **params):
        unknown = set(params) - set(self._params)
        if unknown:
            raise ValueError(f"EnhancedSignal 未知参数: {sorted(unknown)}")
        import math as _m
        for key, value in params.items():
            if isinstance(value,bool) and not isinstance(self._params.get(key),bool):
                raise ValueError(f"EnhancedSignal 参数类型非法: {key}")
            if isinstance(value,(int,float)) and not _m.isfinite(value):
                raise ValueError(f"EnhancedSignal 参数非有限: {key}={value!r}")
        for key, value in params.items():
            self._params[key] = strict_bool(value) if key == 'enable_ml' else value
        if ("ml_model_path" in params or "enable_ml" in params) and strict_bool(self._params.get('enable_ml')):
            self._load_ml_model()
