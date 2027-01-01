"""
核心信号系统基类 - 完全脱离 hikyuu 依赖

该模块提供了基于 pandas 和 TA-Lib 的信号计算系统，完全替代 hikyuu 信号基类。
支持标准 OHLCV 数据格式，兼容多种数据源。
"""

import numpy as np
import pandas as pd
from typing import Dict, Any, Optional, List, Tuple
from datetime import datetime
from dataclasses import dataclass, field

from core.services.enhanced_indicator_service import EnhancedIndicatorService
from core.utils.data_standardizer import DataStandardizer
from core.indicator_adapter import calc_ma, calc_macd, calc_rsi
from loguru import logger


@dataclass
class Signal:
    """标准信号数据结构"""
    symbol: str
    timestamp: datetime
    signal_type: str  # 'buy', 'sell', 'hold'
    price: float
    strength: float  # 0.0-1.0
    confidence: float  # 0.0-1.0
    metadata: Dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    confidence_calibrated: bool = False
    confidence_source: str = "uncalibrated"
    def __post_init__(self):
        import math as _m
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError(f"Signal symbol须非空字符串: {self.symbol!r}")
        self.symbol = self.symbol.strip()
        if not isinstance(self.signal_type, str) or self.signal_type.strip().lower() not in ('buy','sell','hold'):
            raise ValueError(f"Signal signal_type非法: {self.signal_type!r}")
        self.signal_type = self.signal_type.strip().lower()
        from datetime import date as _date
        if not isinstance(self.timestamp, _date):
            raise ValueError(f"Signal timestamp须日期时间: {self.timestamp!r}")
        if not isinstance(self.metadata, dict):
            raise ValueError("Signal metadata须dict")
        import copy as _cp
        self.metadata = _cp.deepcopy(self.metadata)  # 外部活引用不毒化
        from datetime import datetime as _dt, timedelta as _td
        _ts = self.timestamp if isinstance(self.timestamp, _dt) else _dt(self.timestamp.year, self.timestamp.month, self.timestamp.day)
        _now = _dt.now(_ts.tzinfo) if _ts.tzinfo else _dt.now()
        if _ts > _now + _td(days=1):
            raise ValueError(f"Signal timestamp未来拒绝: {self.timestamp!r}")
        _md_syms = [self.metadata[k] for k in ('symbol','stock_code','code','ts_code') if self.metadata.get(k)]
        if _md_syms:
            from core.symbol_identity import identity_conflict as _ic
            if _ic([self.symbol] + _md_syms):
                raise ValueError(f"Signal metadata身份与symbol冲突: {_md_syms!r} vs {self.symbol!r}")
        if not isinstance(self.reason, str):
            raise ValueError("Signal reason须字符串")
        from core.bool_parsing import strict_bool as _sb
        self.confidence_calibrated = _sb(self.confidence_calibrated)
        for _k in ('strength','confidence','price'):
            _v=getattr(self,_k)
            if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(float(_v)):
                raise ValueError(f"Signal {_k} 非有限数值: {_v!r}")
        if not (0.0<=float(self.strength)<=1.0) or not (0.0<=float(self.confidence)<=1.0):
            raise ValueError("Signal strength/confidence 须∈[0,1]")
        if float(self.price)<=0:
            raise ValueError("Signal price 须>0")


class BaseSignal:
    """
    信号系统基类 - 无 hikyuu 依赖
    
    替代原有的 hikyuu SignalBase，提供纯 pandas + TA-Lib 的信号计算能力。
    支持标准 OHLCV 数据格式的信号生成和评估。
    """

    def __init__(self, name: str = "BaseSignal"):
        self.name = name
        self._params = {}
        self._cache = {}
        try:
            from core.containers import get_service_container
            container = get_service_container()
            self._indicator_service = container.resolve(EnhancedIndicatorService)
        except Exception:
            self._indicator_service = EnhancedIndicatorService()
        self._data_standardizer = DataStandardizer()
        
        # 信号存储
        self._buy_signals: List[Signal] = []
        self._sell_signals: List[Signal] = []
        self._buy_signal_times: List[datetime] = []
        self._sell_signal_times: List[datetime] = []
        
        # 默认参数
        self._set_default_params()

    def _set_default_params(self):
        """设置默认参数"""
        default_params = {
            "n_fast": 12,
            "n_slow": 26,
            "n_signal": 9,
            "rsi_window": 14,
            "kdj_n": 9,
            "boll_n": 20,
            "atr_n": 14,
            "volume_threshold": 1.5
        }
        self._params.update(default_params)

    def clone(self) -> 'BaseSignal':
        """克隆信号实例"""
        cloned = self.__class__(name=self.name)
        cloned._params = __import__('copy').deepcopy(self._params)
        cloned._cache = __import__('copy').deepcopy(self._cache)
        cloned._buy_signals = __import__('copy').deepcopy(getattr(self, '_buy_signals', []))
        cloned._sell_signals = __import__('copy').deepcopy(getattr(self, '_sell_signals', []))
        cloned._buy_signal_times = __import__('copy').deepcopy(getattr(self, '_buy_signal_times', []))
        cloned._sell_signal_times = __import__('copy').deepcopy(getattr(self, '_sell_signal_times', []))
        cloned.last_error = getattr(self, 'last_error', None)
        cloned.degraded = bool(getattr(self, 'degraded', False))
        cloned.partial = bool(getattr(self, 'partial', False))
        return cloned

    def calculate(self, data: pd.DataFrame, symbol: str = "") -> List[Signal]:
        """
        计算交易信号 - 主要接口
        
        Args:
            data: 标准 OHLCV 数据
            symbol: 交易标的代码
            
        Returns:
            List[Signal]: 计算得到的交易信号列表
        """
        self.last_error = None
        self.degraded = False
        self.partial = False
        self._buy_signals.clear(); self._sell_signals.clear()  # 失败路径不留旧信号残留
        try:
            # 数据验证和标准化
            if data is None or len(data) == 0:
                logger.warning(f"信号计算收到空数据，直接返回 - {symbol}")
                self.last_error = 'insufficient_data'
                self.degraded = True
                return []
            
            # 标准化数据格式
            standardized_data = self._data_standardizer.standardize_kline_data(
                data, symbol, "D"
            )
            
            # 标准化剔除坏行/未来行须披露降级,不得报完整
            _attrs = getattr(standardized_data, 'attrs', {}) or {}
            if _attrs.get('partial') or _attrs.get('degraded') or _attrs.get('dropped_rows'):
                self.partial = True
                self.degraded = True
                self.last_error = 'standardize_partial:dropped_rows={}'.format(_attrs.get('dropped_rows'))
            if standardized_data is None or len(standardized_data) == 0:
                logger.warning(f"数据标准化失败 - {symbol}")
                self.last_error = 'standardize_failed'
                self.degraded = True
                return []
                
            # 清空之前的信号
            self._buy_signals.clear()
            self._sell_signals.clear()
            
            # 计算技术指标
            indicators = self._calculate_indicators(standardized_data)
            
            # 生成交易信号
            signals = self._generate_signals(standardized_data, indicators, symbol)
            
            # 记录信号
            self._record_signals(signals)
            
            return signals
            
        except Exception as e:
            logger.error(f"信号计算失败 {symbol}: {str(e)}")
            self.last_error = str(e)
            self.degraded = True
            return []

    def _calculate_indicators(self, data: pd.DataFrame) -> Dict[str, pd.DataFrame]:
        """计算技术指标"""
        try:
            # 使用增强指标服务计算指标
            indicators = {}
            
            # MA 指标
            indicators['ma_fast'] = self._indicator_service.calculate_indicator(
                'MA', data, {'period': self.get_param("n_fast", 12)}
            )
            indicators['ma_slow'] = self._indicator_service.calculate_indicator(
                'MA', data, {'period': self.get_param("n_slow", 26)}
            )
            
            # MACD 指标
            indicators['macd'] = self._indicator_service.calculate_indicator(
                'MACD', data, {
                    'fastperiod': self.get_param("n_fast", 12),
                    'slowperiod': self.get_param("n_slow", 26),
                    'signalperiod': self.get_param("n_signal", 9)
                }
            )
            
            # RSI 指标
            indicators['rsi'] = self._indicator_service.calculate_indicator(
                'RSI', data, {'period': self.get_param("rsi_window", 14)}
            )
            
            # KDJ 指标
            indicators['kdj'] = self._indicator_service.calculate_indicator(
                'KDJ', data, {'n': self.get_param("kdj_n", 9)}
            )
            
            # 布林带指标
            indicators['boll'] = self._indicator_service.calculate_indicator(
                'BOLL', data, {'timeperiod': self.get_param("boll_n", 20)}
            )
            
            # ATR 指标
            indicators['atr'] = self._indicator_service.calculate_indicator(
                'ATR', data, {'timeperiod': self.get_param("atr_n", 14)}
            )
            
            return indicators
            
        except Exception as e:
            logger.error(f"技术指标计算失败: {str(e)}")
            self.last_error = str(e)
            self.degraded = True
            return {}

    def _generate_signals(self, data: pd.DataFrame, indicators: Dict[str, pd.DataFrame], symbol: str) -> List[Signal]:
        """生成交易信号"""
        signals = []
        
        try:
            n = len(data)
            if n < max(self.get_param("n_slow", 26), self.get_param("rsi_window", 14)):
                logger.warning(f"数据长度不足，无法生成信号: {n}")
                self.last_error = 'insufficient_data'
                self.degraded = True
                return signals
            
            for i in range(1, n):
                timestamp = data.index[i]
                current_price = data['close'].iloc[i]
                import math as _m
                if not isinstance(current_price, (int, float)) or isinstance(current_price, bool) or not _m.isfinite(float(current_price)) or float(current_price) <= 0:
                    self.degraded = True; self.partial = True
                    self.last_error = 'non_finite_close'
                    continue
                
                # 评估买入信号
                buy_signal = self._check_buy_signal(data, indicators, i)
                if buy_signal and self._valid_unit(buy_signal.get('strength')) is not None \
                        and self._valid_unit(buy_signal.get('confidence')) is not None:
                    signals.append(Signal(
                        symbol=symbol,
                        timestamp=timestamp,
                        signal_type='buy',
                        price=current_price,
                        strength=self._valid_unit(buy_signal.get('strength')),
                        confidence=self._valid_unit(buy_signal.get('confidence')),
                        metadata=__import__('copy').deepcopy(buy_signal.get('metadata', {})),
                        reason=buy_signal.get('reason', '')
                    ))
                
                # 评估卖出信号
                sell_signal = self._check_sell_signal(data, indicators, i)
                if sell_signal and self._valid_unit(sell_signal.get('strength')) is not None \
                        and self._valid_unit(sell_signal.get('confidence')) is not None:
                    signals.append(Signal(
                        symbol=symbol,
                        timestamp=timestamp,
                        signal_type='sell',
                        price=current_price,
                        strength=self._valid_unit(sell_signal.get('strength')),
                        confidence=self._valid_unit(sell_signal.get('confidence')),
                        metadata=__import__('copy').deepcopy(sell_signal.get('metadata', {})),
                        reason=sell_signal.get('reason', '')
                    ))
                    
        except Exception as e:
            logger.error(f"信号生成失败: {str(e)}")
            self.last_error = str(e)
            self.degraded = True
            self.partial = bool(signals)

        return signals

    def _valid_unit(self, v):
        import math as _m
        if isinstance(v,bool) or not isinstance(v,(int,float)) or not _m.isfinite(float(v)) or not (0.0<=float(v)<=1.0):
            self.degraded=True; self.partial=True; self.last_error='invalid_signal_strength_or_confidence'
            return None  # 无效强度不发零强度信号冒充可交易
        return float(v)

    def _check_buy_signal(self, data: pd.DataFrame, indicators: Dict[str, pd.DataFrame], i: int) -> Optional[Dict[str, Any]]:
        """检查买入信号条件 - 默认返回空，子类可重写"""
        return None

    def _check_sell_signal(self, data: pd.DataFrame, indicators: Dict[str, pd.DataFrame], i: int) -> Optional[Dict[str, Any]]:
        """检查卖出信号条件 - 默认返回空，子类可重写"""
        return None

    def _record_signals(self, signals: List[Signal]):
        """记录信号到内部存储"""
        for signal in signals:
            # 深拷贝记录:与返回对象共享活引用会被调用方改写历史
            _rec = __import__('copy').deepcopy(signal)
            if _rec.signal_type == 'buy':
                self._buy_signals.append(_rec)
            elif _rec.signal_type == 'sell':
                self._sell_signals.append(_rec)

    # 参数管理方法
    def set_param(self, name: str, value: Any):
        """设置参数:只许已有键且类型与现值一致,拼写/坏值不假应用"""
        if name not in self._params:
            if name in getattr(self, '_ALLOWED_PARAMS', ()):
                self._params[name] = __import__('copy').deepcopy(value)  # 子类白名单参数首次注册,不留活引用
                return
            raise ValueError(f"未知参数拒绝假应用: {name}")
        _cur = self._params[name]
        import math as _m
        if isinstance(_cur, bool):
            from core.bool_parsing import strict_bool as _sb
            value = _sb(value)
        elif isinstance(_cur, int):
            if isinstance(value, bool) or not isinstance(value, int) or not (1 <= value <= 10000):
                raise ValueError(f"参数{name}须∈[1,10000]整数: {value!r}")
            _merged = dict(self._params); _merged[name] = value
            if 'n_fast' in _merged and 'n_slow' in _merged and _merged['n_fast'] >= _merged['n_slow']:
                raise ValueError("n_fast须<n_slow")
        elif isinstance(_cur, float):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not _m.isfinite(value):
                raise ValueError(f"参数{name}须有限数值: {value!r}")
            value = float(value)
        elif isinstance(_cur, str):
            if not isinstance(value, str):
                raise ValueError(f"参数{name}须字符串: {value!r}")
        self._params[name] = __import__('copy').deepcopy(value)  # list/dict 参数不留活引用

    def get_param(self, name: str, default: Any = None) -> Any:
        """获取参数(深拷贝防活引用毒化)"""
        return __import__('copy').deepcopy(self._params.get(name, default))

    def get_params(self) -> Dict[str, Any]:
        """获取所有参数"""
        return __import__('copy').deepcopy(self._params)

    # 信号访问方法
    def get_buy_signals(self) -> List[Signal]:
        """获取所有买入信号"""
        return __import__('copy').deepcopy(self._buy_signals)

    def get_sell_signals(self) -> List[Signal]:
        """获取所有卖出信号"""
        return __import__('copy').deepcopy(self._sell_signals)

    def get_all_signals(self) -> List[Signal]:
        """获取所有信号"""
        return __import__('copy').deepcopy(self._buy_signals + self._sell_signals)

    # 兼容性方法 - 为了向下兼容
    def _add_signal_record(self, when, kind):
        # 真记录不假记录:Signal 入信号表,时间戳入时间表,其它类型抛错
        from datetime import date as _date
        _times_attr = f'_{kind}_signal_times'
        if not hasattr(self, _times_attr):
            setattr(self, _times_attr, [])
        if isinstance(when, Signal):
            if when.signal_type != kind:
                raise ValueError(f"add_{kind}_signal 收到 {when.signal_type} 信号,方向冲突拒绝记录")
            getattr(self, f'_{kind}_signals').append(__import__('copy').deepcopy(when))
        elif isinstance(when, _date):
            getattr(self, _times_attr).append(when)
        else:
            raise TypeError(f"add_{kind}_signal 须 Signal 或日期时间,收到: {when!r}")

    def add_buy_signal(self, datetime):
        """添加买入信号 - 兼容性方法(真记录)"""
        self._add_signal_record(datetime, 'buy')

    def add_sell_signal(self, datetime):
        """添加卖出信号 - 兼容性方法(真记录)"""
        self._add_signal_record(datetime, 'sell')
    
