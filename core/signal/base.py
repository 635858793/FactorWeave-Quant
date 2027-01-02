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
        from core.future_gate import moment_is_future as _mif_sig
        if _mif_sig(self.timestamp):
            raise ValueError(f"Signal timestamp未来拒绝: {self.timestamp!r}")
        _md_syms = [self.metadata[k] for k in ('symbol','stock_code','code','ts_code') if self.metadata.get(k)]
        if _md_syms:
            from core.symbol_identity import identity_conflict as _ic
            if _ic([self.symbol] + _md_syms):
                raise ValueError(f"Signal metadata身份与symbol冲突: {_md_syms!r} vs {self.symbol!r}")
        if not isinstance(self.reason, str):
            raise ValueError("Signal reason须字符串")
        from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb_sig
        if not _ivb_sig(self.confidence_calibrated):
            raise ValueError(
                f'confidence_calibrated须合法bool: {self.confidence_calibrated!r}')
        self.confidence_calibrated = _sb(self.confidence_calibrated)
        # 来源白名单+交叉核对:calibrated=True 只认真校准来源,
        # 'uncalibrated' 等未校准来源不得冒充已校准概率
        _src = self.confidence_source
        if not isinstance(_src, str) or not _src.strip():
            raise ValueError(f'confidence_source须非空字符串: {_src!r}')
        _src = _src.strip().lower()
        self.confidence_source = _src
        _calibrated_sources = {'platt_calibrated', 'isotonic_calibrated',
                               'temperature_calibrated',
                               'conformal_calibrated', 'calibrated'}
        _uncalibrated_ok = (
            _src == 'uncalibrated'
            or _src.endswith(('_uncalibrated', '_unvalidated',
                              '_unmeasured')))
        if self.confidence_calibrated:
            if _src not in _calibrated_sources:
                raise ValueError(
                    f'confidence_calibrated=True但来源未校准/不在白名单: {_src!r}')
        elif not _uncalibrated_ok:
            raise ValueError(
                f'confidence_source不在未校准白名单: {_src!r}')
        _md_src = self.metadata.get('confidence_source')
        if _md_src is not None and str(_md_src).strip().lower() != _src:
            raise ValueError('metadata.confidence_source与字段冲突')
        if 'confidence_calibrated' in self.metadata:
            _md_cal = self.metadata['confidence_calibrated']
            if not _ivb_sig(_md_cal) or _sb(_md_cal) != self.confidence_calibrated:
                raise ValueError('metadata.confidence_calibrated与字段冲突')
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
        self._buy_signals.clear(); self._sell_signals.clear()
        self._buy_signal_times.clear(); self._sell_signal_times.clear()  # 时间表同步清,失败路径不留旧残留
        if not isinstance(symbol, str) or not symbol.strip():
            # 空symbol(iter190):返[]须标degraded,不得冒充无信号正常
            self.last_error = 'missing_symbol'
            self.degraded = True
            return []
        symbol = symbol.strip()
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
                
            # 清空之前的信号(时间表同步)
            self._buy_signals.clear()
            self._sell_signals.clear()
            self._buy_signal_times.clear()
            self._sell_signal_times.clear()
            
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
                
                # 同bar买卖双发冲突消解:先双评估再按强度(次置信)保留
                # 一方并标degraded;强度置信全等则双弃,不双发假信号
                _cands = {}; _conflict = False
                for _kind, _checker in (('buy', self._check_buy_signal),
                                        ('sell', self._check_sell_signal)):
                    _sig = _checker(data, indicators, i)
                    if _sig and self._valid_unit(_sig.get('strength')) is not None \
                            and self._valid_unit(_sig.get('confidence')) is not None:
                        _cands[_kind] = _sig
                if len(_cands) == 2:
                    _conflict = True
                    self.degraded = True; self.partial = True
                    _bs = (float(_cands['buy']['strength']),
                           float(_cands['buy']['confidence']))
                    _ss = (float(_cands['sell']['strength']),
                           float(_cands['sell']['confidence']))
                    if _bs == _ss:
                        self.last_error = 'same_bar_buy_sell_conflict_tie_both_dropped'
                        _cands = {}
                    else:
                        _winner = 'buy' if _bs > _ss else 'sell'
                        self.last_error = (
                            f'same_bar_buy_sell_conflict_resolved_by_strength:{_winner}')
                        _cands = {_winner: _cands[_winner]}
                for _kind, _sig in _cands.items():
                    _meta = __import__('copy').deepcopy(_sig.get('metadata', {}))
                    if isinstance(_meta, dict) and _conflict:
                        _meta.setdefault('conflict_resolved', True)
                    signals.append(Signal(
                        symbol=symbol,
                        timestamp=timestamp,
                        signal_type=_kind,
                        price=current_price,
                        strength=self._valid_unit(_sig.get('strength')),
                        confidence=self._valid_unit(_sig.get('confidence')),
                        metadata=_meta,
                        reason=_sig.get('reason', '')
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

    _MAX_SIGNAL_RECORDS = 10000  # 信号表/时间表容量上限(防无界物化)

    def _append_capped(self, table, item):
        """容量上限:超限淘汰最旧并计数披露(_signal_records_evicted),
        不无界增长;与仓内缓存淘汰最旧惯例一致,不抛错打断长回测。"""
        table.append(item)
        _overflow = len(table) - self._MAX_SIGNAL_RECORDS
        if _overflow > 0:
            del table[:_overflow]
            self._signal_records_evicted = getattr(
                self, '_signal_records_evicted', 0) + _overflow

    def _record_signals(self, signals: List[Signal]):
        """记录信号到内部存储"""
        for signal in signals:
            # 深拷贝记录:与返回对象共享活引用会被调用方改写历史
            _rec = __import__('copy').deepcopy(signal)
            if _rec.signal_type == 'buy':
                self._append_capped(self._buy_signals, _rec)
                self._append_capped(self._buy_signal_times, _rec.timestamp)
            elif _rec.signal_type == 'sell':
                self._append_capped(self._sell_signals, _rec)
                self._append_capped(self._sell_signal_times, _rec.timestamp)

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
        if not hasattr(self, f'_{kind}_signals'):
            setattr(self, f'_{kind}_signals', [])
        # 未来时间戳入表拒绝(iter190/218):Signal构造后被改时间
        # 同样拦截;统一未来门与Signal.__post_init__一致
        from core.future_gate import moment_is_future as _mif_add
        _ts190 = when.timestamp if isinstance(when, Signal) else when
        if isinstance(_ts190, _date) and _mif_add(_ts190):
            raise ValueError(f"add_{kind}_signal 未来时间戳拒绝入表: {_ts190!r}")
        if isinstance(when, Signal):
            # 入表前全字段域校验:构造后被改坏的 Signal(symbol=''/
            # price<0/strength>1/confidence=NaN 等)重构触发
            # __post_init__ 全校验,坏信号拒绝入表不冒充真记录
            try:
                _rec = Signal(
                    symbol=when.symbol, timestamp=when.timestamp,
                    signal_type=when.signal_type, price=when.price,
                    strength=when.strength, confidence=when.confidence,
                    metadata=__import__('copy').deepcopy(when.metadata),
                    reason=when.reason,
                    confidence_calibrated=when.confidence_calibrated,
                    confidence_source=when.confidence_source)
            except Exception as _ve:
                raise ValueError(
                    f"add_{kind}_signal 信号字段域校验失败拒绝入表: {_ve}")
            if _rec.signal_type != kind:
                raise ValueError(f"add_{kind}_signal 收到 {_rec.signal_type} 信号,方向冲突拒绝记录")
            self._append_capped(getattr(self, f'_{kind}_signals'), _rec)
            self._append_capped(getattr(self, _times_attr), _rec.timestamp)
        elif isinstance(when, _date):
            self._append_capped(getattr(self, _times_attr), when)
        else:
            raise TypeError(f"add_{kind}_signal 须 Signal 或日期时间,收到: {when!r}")

    def add_buy_signal(self, datetime):
        """添加买入信号 - 兼容性方法(真记录)"""
        self._add_signal_record(datetime, 'buy')

    def add_sell_signal(self, datetime):
        """添加卖出信号 - 兼容性方法(真记录)"""
        self._add_signal_record(datetime, 'sell')
    
