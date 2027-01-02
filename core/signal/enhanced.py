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

def _validate_enhanced_params(p):
    import math as _m
    def _num(k):
        v=p.get(k)
        if isinstance(v,bool) or not isinstance(v,(int,float)) or not _m.isfinite(v):
            raise ValueError(f"EnhancedSignal 参数非法: {k}={v!r}")
        return float(v)
    if not (0 < _num('min_signal_strength') <= 1):
        raise ValueError("min_signal_strength 须∈(0,1],零阈值会零强度发buy")
    if not (0 <= _num('ml_weight') <= 1): raise ValueError("ml_weight 须∈[0,1]")
    if not (0 <= _num('ml_threshold') <= 1): raise ValueError("ml_threshold 须∈[0,1]")
    if not (0 <= _num('trend_strength') <= 1): raise ValueError("trend_strength 须∈[0,1]")
    for k in ('n_fast','n_slow','n_signal','rsi_window','atr_period'):
        v=p.get(k)
        if isinstance(v,bool) or not isinstance(v,int) or v<=0:
            raise ValueError(f"EnhancedSignal 周期须正整数: {k}={v!r}")
    if p['n_fast']>=p['n_slow']: raise ValueError("n_fast 须<n_slow")
    for k in ('rsi_buy_threshold','rsi_sell_threshold'):
        if not (0 <= _num(k) <= 100): raise ValueError(f"{k} 须∈[0,100]")
    if p['rsi_buy_threshold']>=p['rsi_sell_threshold']:
        raise ValueError("rsi_buy_threshold 须<rsi_sell_threshold")
    if not isinstance(p.get('ml_features',[]),(list,tuple)):
        raise ValueError("ml_features 须为列表")
    _mf = p.get('ml_features', [])
    if len(_mf) > 256 or any(not isinstance(_x, str) or not _x.strip()
                              for _x in _mf) \
            or len(set(_mf)) != len(_mf):
        raise ValueError("ml_features 须唯一非空字符串列表(<=256)")
    from core.bool_parsing import is_valid_bool_value as _ivb_ep
    if 'enable_ml' in p and not _ivb_ep(p['enable_ml']):
        raise ValueError(f"enable_ml须合法bool拒绝歧义值: {p['enable_ml']!r}")
    _mp = p.get('ml_model_path')
    if _mp is not None and (not isinstance(_mp, str) or not _mp.strip()):
        raise ValueError(f"ml_model_path须非空字符串或None: {_mp!r}")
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


def _axes_conflict(axes) -> bool:
    """多时间轴逐行互核:任一轴与首轴长度/tz/逐行值不一致即冲突,
    陈旧列不得被新鲜索引掩盖。"""
    import pandas as _pd
    if len(axes) < 2:
        return False
    def _norm(_s):
        _d = _pd.DatetimeIndex(_s)
        return _d.tz_convert('UTC').tz_localize(None) if _d.tz is not None else _d
    _ref = _pd.DatetimeIndex(axes[0])
    for _ax in axes[1:]:
        _oth = _pd.DatetimeIndex(_ax)
        if (_ref.tz is None) != (_oth.tz is None) or len(_ref) != len(_oth):
            return True
        if not (_norm(_ref).values == _norm(_oth).values).all():
            return True
    return False

def _parse_axis(data, col):
    import pandas as _pd
    _dc = data[col]
    if _pd.api.types.is_numeric_dtype(_dc) and not _pd.api.types.is_bool_dtype(_dc):
        _txt = _dc.map(lambda _v: str(int(_v)) if _pd.notna(_v) and float(_v) == int(float(_v)) else str(_v))
        return _pd.to_datetime(_txt, format='%Y%m%d', errors='coerce')
    return _pd.to_datetime(_dc, errors='coerce')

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
            from core.bool_parsing import is_valid_bool_value as _ivb_init
            if not _ivb_init(params['enable_ml']):
                raise ValueError(
                    f"enable_ml须合法bool拒绝歧义值: {params['enable_ml']!r}")
            params = dict(params); params['enable_ml'] = strict_bool(params['enable_ml'])
        if params:
            unknown = set(params) - set(default_params)
            if unknown:
                raise ValueError(f"EnhancedSignal 未知参数: {sorted(unknown)}")
            default_params.update(__import__('copy').deepcopy(params))  # list 参数不留活引用
        _validate_enhanced_params(default_params)
        
        self._params = {}  # 清基类残留假参数(kdj/boll等Enhanced不消费)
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
        
        self.last_ml_error = None
        self.last_ml_degraded = False
        self.degraded = False
        # 加载机器学习模型
        if self.get_param("enable_ml"):
            if self.get_param("ml_model_path"):
                self._load_ml_model()
            else:
                self.last_ml_error = 'ml_enabled_without_model_path'
                self.last_ml_degraded = True
                self.degraded = True

    _ALLOWED_PARAMS={'n_fast','n_slow','n_signal','rsi_window','rsi_buy_threshold','rsi_sell_threshold','trend_strength','min_signal_strength','atr_period','enable_ml','ml_model_path','ml_features','ml_threshold','ml_weight'}
    def set_param(self, name, value):
        if name not in self._ALLOWED_PARAMS:
            raise ValueError(f"EnhancedSignal 未知参数: {name}")
        if name=='enable_ml':
            from core.bool_parsing import is_valid_bool_value as _ivb_sp
            if not _ivb_sp(value):
                raise ValueError(f"enable_ml须合法bool拒绝歧义值: {value!r}")
            value=strict_bool(value)
        _merged=dict(getattr(self,'_params',{}) or {})
        # 初始化阶段参数未齐时只校验已知键的单值域,齐后全量校验
        _merged[name]=value
        _required={'min_signal_strength','ml_weight','ml_threshold','trend_strength','n_fast','n_slow','n_signal','rsi_window','atr_period','rsi_buy_threshold','rsi_sell_threshold'}
        if _required.issubset(_merged):
            _validate_enhanced_params(_merged)
        super().set_param(name, value)
        # 初始化完成后改 enable_ml/ml_model_path 须真加载或标 degraded,
        # 不得静默退化纯技术信号(__init__ 阶段 ml_model 属性未建则跳过)
        if name in ('enable_ml', 'ml_model_path') and hasattr(self, 'ml_model'):
            if strict_bool(self._params.get('enable_ml')):
                self._load_ml_model()
            else:
                self.last_ml_degraded = False
                self.last_ml_error = None
                if str(getattr(self, 'last_error', '') or '').startswith('ml_'):
                    self.last_error = None; self.degraded = False

    def _refresh_ml_degraded(self):
        """enable_ml无模型/加载失败的degraded入口不得清掉:
        入口重置degraded后按ML状态重标。"""
        if strict_bool(self.get_param("enable_ml")) and (
                getattr(self, 'ml_model', None) is None
                or getattr(self, 'last_ml_degraded', False)):
            self.last_ml_degraded = True
            if not getattr(self, 'last_ml_error', None):
                self.last_ml_error = 'ml_enabled_without_model'
            self.degraded = True
            if not getattr(self, 'last_error', None):
                self.last_error = self.last_ml_error
            return True
        return False

    def _load_ml_model(self):
        """加载机器学习模型"""
        try:
            import joblib
            model_path = self.get_param("ml_model_path")
            if not model_path:
                self.ml_model = None
                self.last_ml_error = 'ml_enabled_without_model_path'
                self.last_ml_degraded = True
                self.degraded = True
                return
            self.ml_model = joblib.load(model_path)
            self.last_ml_error = None
            self.last_ml_degraded = False
            logger.info(f"成功加载机器学习模型: {model_path}")
        except Exception as e:
            logger.warning(f"加载机器学习模型失败: {str(e)}")
            self.ml_model = None
            self.last_ml_error = f'ml_load_failed:{e}'
            self.last_ml_degraded = True
            self.degraded = True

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
            _proba = self.ml_model.predict_proba(latest_features)
            _proba = np.asarray(_proba, dtype=float)
            if _proba.ndim != 2 or _proba.shape[1] < 2:
                self.last_ml_error = 'ml_proba_shape_invalid'
                self.last_ml_degraded = True
                return 0.0
            _classes = list(getattr(self.ml_model, 'classes_', [0, 1]))
            if len(set(map(repr,_classes))) != len(_classes) or len(_classes) != _proba.shape[1]:
                self.last_ml_error = 'ml_classes_mismatch'; self.last_ml_degraded = True
                return 0.0
            if not np.isfinite(_proba).all() or (_proba < 0).any() or (_proba > 1).any() \
                    or not np.allclose(_proba.sum(axis=1), 1.0, atol=1e-3):
                self.last_ml_error = 'ml_proba_not_distribution'; self.last_ml_degraded = True
                return 0.0
            _pos = None
            for _i, _c in enumerate(_classes):
                _cn = _c.item() if hasattr(_c,'item') else _c
                if _cn is True or (isinstance(_cn,(int,float)) and not isinstance(_cn,bool) and _cn == 1) \
                        or (isinstance(_cn,str) and _cn.lower() in ('buy','long','positive','up')):
                    _pos = _i; break
            if _pos is None or _pos >= _proba.shape[1]:
                # classes_无正类:第1列语义任意,不得把强买入读成弱信号
                self.last_ml_error = f'ml_positive_class_missing:{_classes!r}'
                self.last_ml_degraded = True
                return 0.0
            prediction = _proba[:, _pos]
            
            import math as _m
            _p = float(prediction[-1])
            _thr = self.get_param("ml_threshold")
            if not _m.isfinite(_p) or not (0.0 <= _p <= 1.0) or isinstance(_thr, bool) \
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
                    features.append(np.asarray(data['close'].values,dtype=float))
                elif feature_name == "volume":
                    if 'volume' not in data.columns:
                        raise ValueError("ml_features 含 volume 但数据无 volume 列")
                    features.append(np.asarray(data['volume'].values,dtype=float))
                elif feature_name == "rsi":
                    rsi = self._enhanced_indicator_service.calculate_indicator(
                        'RSI', data, {'period': self.get_param("rsi_window")}
                    )
                    if rsi is None or rsi.empty:
                        raise ValueError("ml_features rsi 计算为空")
                    features.append(np.asarray(rsi.values,dtype=float))
                else:
                    raise ValueError(f"未知 ml_feature 静默少列拒绝: {feature_name!r}")
            if not features:
                return None
            # 尾部对齐:最新bar必须对应最新特征,禁止从头截断拿陈旧行预测
            min_length = min(len(f) for f in features)
            if min_length==0: return None
            features = [f[-min_length:] for f in features]
            _arr=np.column_stack(features)
            if not np.isfinite(_arr[-1]).all():
                raise ValueError("最新特征含NaN/Inf拒绝预测")
            
            return np.column_stack(features)
            
        except ValueError:
            raise  # 未知特征/缺列拒绝,不静默少列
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
        cloned.last_ml_error = getattr(self, 'last_ml_error', None)
        cloned.last_ml_degraded = bool(getattr(self, 'last_ml_degraded', False))
        if cloned.get_param("enable_ml") and cloned.ml_model is None:
            cloned.last_ml_degraded = True
            cloned.last_ml_error = cloned.last_ml_error or 'ml_enabled_without_model'
        cloned.degraded = bool(getattr(self, 'degraded', False)) or cloned.last_ml_degraded
        # 状态身份与 last_signal/history 同步复制,克隆后换标的重置逻辑不串号
        cloned._state_symbol = getattr(self, '_state_symbol', None)
        cloned._buy_signals = __import__('copy').deepcopy(getattr(self, '_buy_signals', []))
        cloned._sell_signals = __import__('copy').deepcopy(getattr(self, '_sell_signals', []))
        cloned._buy_signal_times = __import__('copy').deepcopy(getattr(self, '_buy_signal_times', []))
        cloned._sell_signal_times = __import__('copy').deepcopy(getattr(self, '_sell_signal_times', []))
        cloned.last_error = getattr(self, 'last_error', None)
        cloned.partial = bool(getattr(self, 'partial', False))
        cloned.last_volatility_error = getattr(self, 'last_volatility_error', None)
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
        _rsi_ok = np.isfinite(rsi_v)  # RSI 未就绪 NaN 不填 50 中性发信号
        base[_rsi_ok & (rsi_v < self.get_param("rsi_buy_threshold", 30))] += 0.2
        base[_rsi_ok & (rsi_v > self.get_param("rsi_sell_threshold", 70))] -= 0.2
        # market regime 当根计算 (close vs ma_slow), 实时/批量一致
        rel = ((close - ma_slow) / ma_slow).values
        ts = self.get_param("trend_strength", 0.02)
        # regime 乘数方向对齐:顺势信号放大、逆势信号抑制。
        # 此前 bullish 无条件1.2放大卖出信号,bearish 0.8抑制卖出
        mult = np.ones(n, dtype=np.float64)
        _bull = rel > ts
        _bear = rel < -ts
        mult[_bull] = np.where(base[_bull] >= 0, 1.2, 0.8)
        mult[_bear] = np.where(base[_bear] <= 0, 1.2, 0.8)
        mult = np.where(np.isnan(rel), 1.0, mult)
        ml_w = float(self.get_param("ml_weight", 0.2))
        final = base * (1 - ml_w) * mult
        if self.get_param("enable_ml") and n:
            if self.ml_model:
                final[-1] += self._calculate_ml_signal(data) * ml_w
            self._refresh_ml_degraded()
        self._last_regime = ("bullish" if rel[-1] > ts else
                             "bearish" if rel[-1] < -ts else "neutral") if n and not np.isnan(rel[-1]) else "unknown"
        return final

    @staticmethod
    def _last_bar_timestamp(data):
        """已校验时间轴末值:DatetimeIndex 或日期列解析末值;
        无时间轴/轴冲突/不可解析返回 None,不得用 RangeIndex 冒充。"""
        try:
            if data is None or len(data) == 0:
                return None
            _axes = []
            if isinstance(data.index, pd.DatetimeIndex):
                if data.index.isna().any():
                    return None
                _axes.append(pd.Series(data.index))
            for _dc in ('timestamp', 'datetime', 'date', 'trade_date'):
                if _dc in data.columns:
                    _ax = _parse_axis(data, _dc)
                    if _ax.isna().any():
                        return None
                    _axes.append(_ax)
            if not _axes or _axes_conflict(_axes):
                return None
            return pd.Timestamp(_axes[0].iloc[-1])
        except Exception:
            return None

    def _calculate(self, data: pd.DataFrame, record=None) -> float:
        if data is None or data.empty:
            return 0.0
        series = self._signal_series(data)
        signal_strength = float(series[-1])
        self.market_regime = getattr(self, '_last_regime', 'unknown')
        self.volatility = self._calculate_volatility_pandas(data)
        if self.volatility is None:
            # 未评估不假完整:atr_period=1/样本不足时 volatility=None 须披露
            self.degraded = True; self.partial = True
            if not getattr(self, 'last_error', None):
                self.last_error = f"volatility_unassessed:{getattr(self, 'last_volatility_error', None)}"
        timestamp = self._last_bar_timestamp(data)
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

    def _close_guard(self, data) -> bool:
        try:
            _c = data['close']
            if _c.dtype == bool or (_c.dtype==object and _c.map(lambda v: isinstance(v,bool)).any()):
                return False
            _v = _c.astype(float)
            return bool(np.isfinite(_v.values).all() and (_v > 0).all())
        except Exception:
            return False

    @staticmethod
    def _attrs_degraded_reason(data):
        """data.attrs 降级披露(迭代212):degraded/assessed=False/
        coverage<1/partial 等命中返原因串,信号须标 degraded/
        partial 不得冒充干净数据出信号。"""
        try:
            from core.cache_freshness import attrs_degraded_reason
            return attrs_degraded_reason(getattr(data, 'attrs', None))
        except Exception:
            return 'attrs_unverifiable'

    def _apply_attrs_degraded(self, data):
        _reason = self._attrs_degraded_reason(data)
        self._last_attrs_degraded = _reason
        if _reason:
            self.degraded = True
            self.partial = True
            if not getattr(self, 'last_error', None):
                self.last_error = f'attrs_degraded:{_reason}'
        return _reason

    def _entry_guard(self, data, symbol=""):
        """入口守卫:身份唯一确定+全身份列互核+时间轴可解析/单调/无重复/不未来。
        返回(symbol, error);error非None时调用方须降级拒发。换标的重置状态防串号。"""
        self.last_error = None; self.degraded = False; self.partial = False
        self._last_attrs_degraded = None
        self._refresh_ml_degraded()
        if data is None or len(data) == 0:
            return symbol, 'insufficient_data'
        if not symbol:
            for _ic in ('symbol', 'stock_code', 'code', 'ts_code'):
                if _ic in data.columns:
                    _vals = [str(v).strip() for v in data[_ic].dropna().unique() if str(v).strip()]
                    if len(_vals) == 1:
                        symbol = _vals[0]; break
                    if len(_vals) > 1:
                        return symbol, 'identity_panel_rejected'
            if not symbol:
                return symbol, 'symbol_missing'
        if getattr(self, '_state_symbol', None) not in (None, symbol):
            self.last_signal = 0; self.signal_history = []
            self._prev_macd_state = None; self._prev_ma_state = None
        self._state_symbol = symbol
        try:
            import pandas as _pd
            _axes = []
            if isinstance(data.index, _pd.DatetimeIndex):
                _axes.append(_pd.Series(data.index))
            for _dc in ('timestamp', 'datetime', 'date', 'trade_date'):
                if _dc in data.columns:
                    _axes.append(_parse_axis(data, _dc))
            if not _axes:
                return symbol, 'no_datetime_axis'
            if _axes_conflict(_axes):
                return symbol, 'datetime_axes_conflict'
            for _ax in _axes:
                if _ax.isna().any() or _ax.duplicated().any() or not _ax.is_monotonic_increasing:
                    return symbol, 'datetime_axis_invalid'
                from core.future_gate import axis_has_future as _ahf221
                if _ahf221(_ax):
                    return symbol, 'future_timestamp'
            from core.symbol_identity import validate_identity_columns
            validate_identity_columns(data, expected=symbol)
        except Exception as _e:
            return symbol, f'entry_guard:{_e}'
        return symbol, None

    @staticmethod
    def _is_stale_data(data) -> bool:
        """陈旧判定(单入口/批量同口径):全时间轴末根超7天或不可解析
        即陈旧,标 degraded/stale_data 不冒充新鲜(值仍返回供回测
        等价性,下游须认 degraded)。"""
        try:
            import pandas as _pd
            _lasts = []
            if isinstance(data.index, _pd.DatetimeIndex):
                _lasts.append(_pd.Timestamp(data.index.max()))
            for _dc in ('timestamp', 'datetime', 'date', 'trade_date'):
                if _dc in data.columns:
                    _lasts.append(_pd.Timestamp(_parse_axis(data, _dc).max()))
            if not _lasts:
                return True
            for _last in _lasts:
                if _pd.isna(_last):
                    return True
                _now = _pd.Timestamp.now(tz=_last.tzinfo) \
                    if _last.tzinfo is not None else _pd.Timestamp.now()
                if _now - _last > _pd.Timedelta(days=7):
                    return True
            return False
        except Exception:
            return True

    def calculate_signal(self, data: pd.DataFrame, symbol: str = "") -> Dict[str, Any]:
        if data is None or data.empty:
            raise ValueError("EnhancedSignal: empty data")
        symbol, _err = self._entry_guard(data, symbol)
        _stale = self._is_stale_data(data) if _err is None else False
        if _err is not None:
            self.degraded = True; self.last_error = _err
            return {"signal": 0.0, "degraded": True, "last_error": _err,
                    "volatility": None, "info": {"current_signal": 0.0,
                    "timestamp": self._last_bar_timestamp(data), "data_points": len(data),
                    "market_regime": "unknown", "symbol": symbol,
                    "min_signal_strength": self.get_param("min_signal_strength")}}
        if not self._close_guard(data):
            self.degraded = True; self.last_error = 'non_finite_or_nonpositive_close'
            return {"signal": 0.0, "degraded": True, "last_error": self.last_error,
                    "volatility": None, "info": {"current_signal": 0.0,
                    "timestamp": self._last_bar_timestamp(data), "data_points": len(data),
                    "market_regime": "unknown",
                    "min_signal_strength": self.get_param("min_signal_strength")}}
        import math as _m
        _thr=self.get_param("min_signal_strength",0.4)
        if isinstance(_thr,bool) or not isinstance(_thr,(int,float)) or not _m.isfinite(_thr) or not (0<_thr<=1):
            self.degraded=True; self.last_error='invalid_threshold'
            return {"signal": 0.0, "degraded": True, "last_error": self.last_error,
                    "volatility": None, "info": {"current_signal":0.0,"timestamp":self._last_bar_timestamp(data),
                    "data_points":len(data),"market_regime":"unknown","min_signal_strength":_thr}}
        value = self._calculate(data)
        self._refresh_ml_degraded()
        if _stale:
            self.degraded = True
            if not self.last_error:
                self.last_error = 'stale_data'
        self._apply_attrs_degraded(data)
        return {"signal": value, "degraded": bool(getattr(self, 'degraded', False)),
                "partial": bool(getattr(self, 'partial', False)),
                "last_error": getattr(self, 'last_error', None),
                "volatility": self.volatility,
                "info": {"current_signal": value, "timestamp": self._last_bar_timestamp(data),
                         "data_points": len(data), "market_regime": self.market_regime,
                         "min_signal_strength": self.get_param("min_signal_strength")}}

    def calculate_signals_batch(self, data: pd.DataFrame, symbol: str = "") -> np.ndarray:
        """批量信号序列, 与逐根 _calculate(data.iloc[:i+1]) 末值等价 (ML 除外:
        ML 只对最后一根预测, 历史根不回填)。"""
        if data is None or data.empty:
            self.degraded = True; self.partial = True
            self.last_error = 'insufficient_data'
            return np.array([], dtype=np.float64)
        _sym, _err = self._entry_guard(data, symbol)
        if _err is not None:
            self.degraded = True; self.last_error = _err
            return np.zeros(len(data), dtype=np.float64)
        if not self._close_guard(data):
            self.degraded = True; self.last_error = 'non_finite_or_nonpositive_close'
            return np.zeros(len(data), dtype=np.float64)
        _out = self._signal_series(data)
        self._refresh_ml_degraded()
        # 批量同等陈旧披露:陈旧数据出非零信号须标 degraded/stale_data
        if self._is_stale_data(data):
            self.degraded = True
            if not self.last_error:
                self.last_error = 'stale_data'
        self._apply_attrs_degraded(data)
        return _out

    def calculate(self, data: pd.DataFrame, symbol: str = ""):
        """信号列表入口 (工厂 calculate_signals 走此路; 旧版继承基类
        _check_buy_signal 恒 None, enhanced 永远返回空列表)。只发状态跃迁。"""
        self.last_error = None; self.degraded = False; self.partial = False
        self._refresh_ml_degraded()
        if symbol and getattr(self,'_state_symbol',None) not in (None,symbol):
            self.last_signal=0; self.signal_history=[]; self._prev_macd_state=None; self._prev_ma_state=None
        if symbol: self._state_symbol=symbol
        if data is None or len(data) == 0:
            self.last_error = 'insufficient_data'; self.degraded = True
            return []
        # 身份:空symbol须能从身份列唯一确定,否则信号无身份拒绝
        if not symbol:
            for _ic in ('symbol','stock_code','code','ts_code'):
                if _ic in data.columns:
                    _vals = [str(v).strip() for v in data[_ic].dropna().unique() if str(v).strip()]
                    if len(_vals) == 1:
                        symbol = _vals[0]; break
            if not symbol:
                self.last_error = 'symbol_missing'; self.degraded = True
                return []
            self._state_symbol = symbol
        # 时间轴:须可解析/单调/无重复/不未来(tz-aware按其时区比);无日期轴降级不崩
        try:
            import pandas as _pd
            _axes = []
            if isinstance(data.index, _pd.DatetimeIndex):
                _axes.append(_pd.Series(data.index))
            for _dc in ('timestamp','datetime','date','trade_date'):
                if _dc in data.columns:
                    _axes.append(_parse_axis(data, _dc))
            if not _axes:
                self.last_error = 'no_datetime_axis'; self.degraded = True
                return []
            if _axes_conflict(_axes):
                self.last_error = 'datetime_axes_conflict'; self.degraded = True
                return []
            for _ax in _axes:
                if _ax.isna().any() or _ax.duplicated().any() or not _ax.is_monotonic_increasing:
                    self.last_error = 'datetime_axis_invalid'; self.degraded = True
                    return []
                from core.future_gate import axis_has_future as _ahf221
                if _ahf221(_ax):
                    self.last_error = 'future_timestamp'; self.degraded = True
                    return []
        except Exception as _te:
            self.last_error = f'datetime_axis_error:{_te}'; self.degraded = True
            return []
        try:
            from core.symbol_identity import validate_identity_columns
            validate_identity_columns(data, expected=symbol or None)
            if data['close'].dtype == bool or (data['close'].dtype==object and data['close'].map(lambda v: isinstance(v,bool)).any()):
                raise ValueError('bool_close')
            _close = data['close'].astype(float)
            if not np.isfinite(_close.values).all() or (_close <= 0).any():
                raise ValueError('non_finite_or_nonpositive_close')
            series = self.calculate_signals_batch(data, symbol)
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
        # 时间戳取已校验时间轴(DatetimeIndex优先,否则日期列),不用RangeIndex冒充
        import pandas as _pd3
        if isinstance(data.index, _pd3.DatetimeIndex):
            _ts_axis = _pd3.Series(data.index)
        else:
            _ts_axis = next(_parse_axis(data, _dc)
                            for _dc in ('timestamp', 'datetime', 'date', 'trade_date')
                            if _dc in data.columns)
        # 陈旧披露与calculate_signal一致:末根超7天标degraded/stale_data
        try:
            _last_ts = _pd3.Timestamp(_ts_axis.max())
            _now_ts = _pd3.Timestamp.now(tz=_last_ts.tzinfo) if _last_ts.tzinfo is not None else _pd3.Timestamp.now()
            if _pd3.isna(_last_ts) or _now_ts - _last_ts > _pd3.Timedelta(days=7):
                self.degraded = True
                if not self.last_error:
                    self.last_error = 'stale_data'
        except Exception:
            self.degraded = True
            if not self.last_error:
                self.last_error = 'stale_data'
        _attrs_reason = self._apply_attrs_degraded(data)
        out, state = [], 0
        for i, v in enumerate(series):
            if v is None or not _m.isfinite(float(v)):
                self.partial = True; continue
            cur = 1 if v >= thr else -1 if v <= -thr else 0
            if cur != 0 and cur != state:
                out.append(Signal(symbol=symbol, timestamp=_ts_axis.iloc[i],
                                  signal_type='buy' if cur > 0 else 'sell',
                                  price=float(data['close'].iloc[i]),
                                  strength=min(abs(float(v)), 1.0),
                                  confidence=min(abs(float(v)), 1.0),
                                  confidence_calibrated=False,
                                  confidence_source='strength_uncalibrated',
                                  metadata={'confidence_source': 'strength_uncalibrated',
                                            'confidence_calibrated': False,
                                            **({'degraded': True,
                                                'partial': True,
                                                'data_degraded': _attrs_reason}
                                               if _attrs_reason else {})},
                                  reason='EnhancedSignal state transition'))
            state = cur
        return out

    def update_params(self, **params):
        # 整批先校验后应用原子:任一参数非法(含 enable_ml='maybe'/
        # object())整批拒绝,已校验参数不先行落盘
        unknown = set(params) - self._ALLOWED_PARAMS
        if unknown:
            raise ValueError(f"EnhancedSignal 未知参数: {sorted(unknown)}")
        import math as _m
        from core.bool_parsing import is_valid_bool_value as _ivb_up
        _prepared = {}
        for key, value in params.items():
            if key == 'enable_ml':
                if not _ivb_up(value):
                    raise ValueError(
                        f"enable_ml须合法bool拒绝歧义值: {value!r}")
                _prepared[key] = strict_bool(value)
                continue
            if isinstance(value, bool) \
                    and not isinstance(self._params.get(key), bool):
                raise ValueError(f"EnhancedSignal 参数类型非法: {key}")
            if isinstance(value, (int, float)) and not _m.isfinite(value):
                raise ValueError(f"EnhancedSignal 参数非有限: {key}={value!r}")
            _prepared[key] = __import__('copy').deepcopy(value)
        _merged = dict(self._params); _merged.update(_prepared)
        _validate_enhanced_params(_merged)
        _old_params = self._params
        try:
            self._params = _merged
        except Exception:
            self._params = _old_params
            raise
        if "ml_model_path" in params or "enable_ml" in params:
            if strict_bool(self._params.get('enable_ml')):
                self._load_ml_model()
            else:
                self.last_ml_degraded = False
                self.last_ml_error = None
                if str(getattr(self, 'last_error', '') or '').startswith('ml_'):
                    self.last_error = None; self.degraded = False
