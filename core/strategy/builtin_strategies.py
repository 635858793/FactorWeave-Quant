from loguru import logger
"""
内置策略实现 - 常用的技术指标策略

提供标准的技术分析策略实现
"""

from analysis.pattern_recognition import PatternRecognizer
import pandas as pd
import numpy as np
from typing import List, Dict, Any
from datetime import datetime

from .base_strategy import BaseStrategy, StrategySignal, StrategyType, SignalType
from .strategy_registry import register_strategy
from core.indicators.indicators_algorithm import calc_kdj, calc_macd, calc_rsi, calc_boll

@register_strategy("MA策略", {
    "category": "技术分析",
    "description": "基于移动平均线的趋势跟踪策略"
})
class MAStrategy(BaseStrategy):
    """移动平均线策略"""

    def __init__(self, name: str = "MA策略"):
        super().__init__(name, StrategyType.TECHNICAL)

    def _init_default_parameters(self):
        """初始化默认参数"""
        self.add_parameter("short_period", 5, int, "短期均线周期", 1, 100)
        self.add_parameter("long_period", 20, int, "长期均线周期", 1, 200)
        self.add_parameter("min_confidence", 0.6, float, "最小未校准评分(规则锚点分,非概率)", 0.0, 1.0)

    def generate_signals(self, data: pd.DataFrame) -> List[StrategySignal]:
        """生成移动平均线信号"""
        signals = []
        self.last_degraded=None
        if str(getattr(getattr(self,'status',None),'value',getattr(self,'status',''))).strip().lower() not in ('running','active'):
            self.last_degraded='strategy_stopped'; return signals
        _ok,_errs=self.validate_data(data)
        _pok,_perrs=self.validate_parameters()
        if not _ok or not _pok:
            self.last_degraded="invalid_data_or_params:"+";".join(_errs+_perrs); return signals

        short_period = self.get_parameter("short_period")
        long_period = self.get_parameter("long_period")
        min_confidence = self.get_parameter("min_confidence")

        if len(data) < long_period:
            self.last_degraded='insufficient_data'; return signals

        # 计算移动平均线
        data = data.copy()
        data['ma_short'] = data['close'].rolling(window=short_period).mean()
        data['ma_long'] = data['close'].rolling(window=long_period).mean()

        # 计算信号
        data['signal'] = 0.0
        data.loc[data['ma_short'] > data['ma_long'], 'signal'] = 1
        data.loc[data['ma_short'] < data['ma_long'], 'signal'] = -1
        data.loc[~(data['ma_short'].notna() & data['ma_long'].notna()
                   & data['close'].notna()), 'signal'] = float('nan')

        # 信号变化点:预热NaN段按0处理,首个有效bar的0->1入场不漏
        data['signal_change'] = data['signal'].fillna(0).diff()

        # R6: include warmup 0->1 first entry (change==1) / 0->-1.
        buy_mask = data['signal_change'].isin([1, 2])
        sell_mask = data['signal_change'].isin([-1, -2])
        signal_indices = data.index[buy_mask | sell_mask]
        if len(signal_indices) == 0:
            return signals

        for idx in signal_indices:
            i = data.index.get_loc(idx)
            if i < long_period - 1:  # first valid long-MA bar
                continue
            row = data.iloc[i]
            import math as _m
            if not _m.isfinite(row['close']) or row['close'] <= 0:
                continue
            sc = row['signal_change']
            confidence = self.calculate_confidence(data, i)
            if confidence < min_confidence:
                continue
            if sc > 0:
                signals.append(StrategySignal(
                    timestamp=idx, signal_type=SignalType.BUY, price=row['close'],
                    confidence=confidence, strategy_name=self.name, metadata=self._signal_metadata(data),
                    reason=f"短期MA({short_period})上穿长期MA({long_period})",
                    stop_loss=row['close'] * 0.95, take_profit=row['close'] * 1.1))
            elif sc < 0:
                signals.append(StrategySignal(
                    timestamp=idx, signal_type=SignalType.SELL, price=row['close'],
                    confidence=confidence, strategy_name=self.name, metadata=self._signal_metadata(data),
                    reason=f"短期MA({short_period})下穿长期MA({long_period})",
                    stop_loss=None, take_profit=None))

        return signals

    def calculate_confidence(self, data: pd.DataFrame, signal_index: int) -> float:
        """规则未校准评分(锚点+增量,非概率;门槛数值不变)"""
        if signal_index < 10:
            return 0.0  # 数据不足不编造0.5,低门槛下也不放行

        # 基于价格趋势强度和成交量计算置信度
        recent_data = data.iloc[signal_index-10:signal_index+1]

        # 价格变化幅度
        price_change = abs(recent_data['close'].iloc[-1] -
                           recent_data['close'].iloc[0]) / recent_data['close'].iloc[0]

        # 成交量变化
        volume_ratio = recent_data['volume'].iloc[-1] / \
            recent_data['volume'].mean(
        ) if recent_data['volume'].mean() > 0 else 1

        # 均线分离度
        ma_separation = abs(recent_data['ma_short'].iloc[-1] -
                            recent_data['ma_long'].iloc[-1]) / recent_data['ma_long'].iloc[-1]

        # 综合置信度: 旧式 (0.04+0.3+0.05)/3≈0.13 恒 < min_confidence 0.6 永不发信号。
        # 基准 0.45 + 趋势/量能/分离度增量, 强信号可达 >0.6, 弱信号仍被过滤。
        confidence = 0.45 + min(price_change * 2, 0.2) + min(max(volume_ratio - 1, 0) * 0.15, 0.15) + min(ma_separation * 5, 0.15)
        import math as _m
        return min(0.9, max(0.1, confidence)) if _m.isfinite(confidence) else 0.0

@register_strategy("MACD策略", {
    "category": "技术分析",
    "description": "基于MACD指标的金叉死叉策略"
})
class MACDStrategy(BaseStrategy):
    """MACD策略"""

    def __init__(self, name: str = "MACD策略"):
        super().__init__(name, StrategyType.TECHNICAL)

    def _init_default_parameters(self):
        """初始化默认参数"""
        self.add_parameter("fast_period", 12, int, "快线周期", 1, 50)
        self.add_parameter("slow_period", 26, int, "慢线周期", 1, 100)
        self.add_parameter("signal_period", 9, int, "信号线周期", 1, 30)
        self.add_parameter("min_confidence", 0.6, float, "最小未校准评分(规则锚点分,非概率)", 0.0, 1.0)

    def generate_signals(self, data: pd.DataFrame) -> List[StrategySignal]:
        """生成MACD信号"""
        signals = []
        self.last_degraded=None
        if str(getattr(getattr(self,'status',None),'value',getattr(self,'status',''))).strip().lower() not in ('running','active'):
            self.last_degraded='strategy_stopped'; return signals
        _ok,_errs=self.validate_data(data)
        _pok,_perrs=self.validate_parameters()
        if not _ok or not _pok:
            self.last_degraded="invalid_data_or_params:"+";".join(_errs+_perrs); return signals

        fast_period = self.get_parameter("fast_period")
        slow_period = self.get_parameter("slow_period")
        signal_period = self.get_parameter("signal_period")
        min_confidence = self.get_parameter("min_confidence")

        if len(data) < slow_period + signal_period:
            self.last_degraded='insufficient_data'; return signals

        # 计算MACD
        data = data.copy()
        data['macd'], data['signal_line'], data['histogram'] = calc_macd(
            data['close'], fast=fast_period, slow=slow_period, signal=signal_period)

        # 计算信号
        data['macd_signal'] = 0.0
        data.loc[data['macd'] > data['signal_line'], 'macd_signal'] = 1
        data.loc[data['macd'] < data['signal_line'], 'macd_signal'] = -1
        data.loc[~(data['macd'].notna() & data['signal_line'].notna()
                   & data['close'].notna()), 'macd_signal'] = float('nan')

        # 信号变化点
        data['signal_change'] = data['macd_signal'].diff()

        buy_mask = data['signal_change'].isin([1, 2])
        sell_mask = data['signal_change'].isin([-1, -2])
        signal_indices = data.index[buy_mask | sell_mask]
        if len(signal_indices) == 0:
            return signals

        start_pos = slow_period + signal_period
        for idx in signal_indices:
            i = data.index.get_loc(idx)
            if i < start_pos:
                continue
            row = data.iloc[i]
            import math as _m
            if not _m.isfinite(row['close']) or row['close'] <= 0:
                continue
            sc = row['signal_change']
            confidence = self.calculate_confidence(data, i)
            if confidence < min_confidence:
                continue
            if sc > 0:
                signals.append(StrategySignal(
                    timestamp=idx, signal_type=SignalType.BUY, price=row['close'],
                    confidence=confidence, strategy_name=self.name, metadata=self._signal_metadata(data),
                    reason="MACD金叉", stop_loss=row['close'] * 0.95,
                    take_profit=row['close'] * 1.1))
            elif sc < 0:
                signals.append(StrategySignal(
                    timestamp=idx, signal_type=SignalType.SELL, price=row['close'],
                    confidence=confidence, strategy_name=self.name, metadata=self._signal_metadata(data),
                    reason="MACD死叉", stop_loss=None,
                    take_profit=None))

        return signals

    def calculate_confidence(self, data: pd.DataFrame, signal_index: int) -> float:
        """规则未校准评分(锚点+增量,非概率;门槛数值不变)"""
        if signal_index < 10:
            return 0.0  # 数据不足不编造0.5,低门槛下也不放行

        recent_data = data.iloc[signal_index-10:signal_index+1]

        # MACD强度
        macd_strength = abs(
            recent_data['macd'].iloc[-1]) / recent_data['close'].iloc[-1]

        # 柱状图趋势
        histogram_trend = recent_data['histogram'].iloc[-1] - \
            recent_data['histogram'].iloc[-5]

        # 价格确认
        price_trend = (recent_data['close'].iloc[-1] -
                       recent_data['close'].iloc[-5]) / recent_data['close'].iloc[-5]

        confidence = 0.45 + min(macd_strength * 20, 0.2) + min(abs(price_trend) * 2, 0.2)
        import math as _m
        return min(0.9, max(0.1, confidence)) if _m.isfinite(confidence) else 0.0

@register_strategy("RSI策略", {
    "category": "技术分析",
    "description": "基于RSI指标的超买超卖策略"
})
class RSIStrategy(BaseStrategy):
    """RSI策略"""

    def __init__(self, name: str = "RSI策略"):
        super().__init__(name, StrategyType.TECHNICAL)

    def _init_default_parameters(self):
        """初始化默认参数"""
        self.add_parameter("period", 14, int, "RSI周期", 1, 50)
        self.add_parameter("oversold", 30, float, "超卖阈值", 10, 40)
        self.add_parameter("overbought", 70, float, "超买阈值", 60, 90)
        self.add_parameter("min_confidence", 0.6, float, "最小未校准评分(规则锚点分,非概率)", 0.0, 1.0)

    def generate_signals(self, data: pd.DataFrame) -> List[StrategySignal]:
        """生成RSI信号"""
        signals = []
        self.last_degraded=None
        if str(getattr(getattr(self,'status',None),'value',getattr(self,'status',''))).strip().lower() not in ('running','active'):
            self.last_degraded='strategy_stopped'; return signals
        _ok,_errs=self.validate_data(data)
        _pok,_perrs=self.validate_parameters()
        if not _ok or not _pok:
            self.last_degraded="invalid_data_or_params:"+";".join(_errs+_perrs); return signals

        period = self.get_parameter("period")
        oversold = self.get_parameter("oversold")
        overbought = self.get_parameter("overbought")
        min_confidence = self.get_parameter("min_confidence")

        if len(data) < period + 1:
            self.last_degraded='insufficient_data'; return signals

        # 计算RSI
        data = data.copy()
        data['rsi'] = calc_rsi(data['close'], n=period)  # 单源 Wilder 口径

        data['prev_rsi'] = data['rsi'].shift(1)
        buy_mask = (data['prev_rsi'] <= oversold) & (data['rsi'] > oversold)
        sell_mask = (data['prev_rsi'] >= overbought) & (data['rsi'] < overbought)
        signal_indices = data.index[buy_mask | sell_mask]
        if len(signal_indices) == 0:
            return signals

        start_pos = period + 2
        for idx in signal_indices:
            i = data.index.get_loc(idx)
            if i < start_pos:
                continue
            row = data.iloc[i]
            confidence = self.calculate_confidence(data, i)
            if confidence < min_confidence:
                continue
            prev_rsi = data.iloc[i-1]['rsi']
            if prev_rsi <= oversold:
                signals.append(StrategySignal(
                    timestamp=idx, signal_type=SignalType.BUY, price=row['close'],
                    confidence=confidence, strategy_name=self.name, metadata=self._signal_metadata(data),
                    reason=f"RSI从超卖区({oversold})反弹",
                    stop_loss=row['close'] * 0.95, take_profit=row['close'] * 1.1))
            else:
                signals.append(StrategySignal(
                    timestamp=idx, signal_type=SignalType.SELL, price=row['close'],
                    confidence=confidence, strategy_name=self.name, metadata=self._signal_metadata(data),
                    reason=f"RSI从超买区({overbought})回落",
                    stop_loss=None, take_profit=None))

        return signals

    def calculate_confidence(self, data: pd.DataFrame, signal_index: int) -> float:
        """规则未校准评分(锚点+增量,非概率;门槛数值不变)"""
        import math as _m
        if signal_index < 10:
            return 0.0  # 数据不足不编造0.5,低门槛下也不放行
        if not all(_c in data.columns for _c in ('rsi', 'close')):
            return 0.0
        recent_data = data.iloc[signal_index-10:signal_index+1]
        current_rsi = recent_data['rsi'].iloc[-1]
        if isinstance(current_rsi, bool) or not _m.isfinite(float(current_rsi)):
            return 0.0
        # RSI 钳制[0,100]极值饱和,超界不反转评分
        _rsi_c = min(100.0, max(0.0, float(current_rsi)))
        rsi_extreme = 1.0 - min(_rsi_c, 100 - _rsi_c) / 50
        # 方向:超卖穿越买入/超买穿越卖出,以RSI中线判
        _direction = 1.0 if _rsi_c <= 50 else -1.0
        _close_now = float(recent_data['close'].iloc[-1])
        _close_ref = float(recent_data['close'].iloc[-3])
        if not (_m.isfinite(_close_now) and _m.isfinite(_close_ref)
                and _close_ref > 0):
            return 0.0
        price_change = (_close_now - _close_ref) / _close_ref
        # 价格确认计入:顺信号方向加分,逆向扣分(此前算而不用)
        _price_confirm = max(-0.15, min(0.10, _direction * price_change))
        # 成交量确认计入:放量加分,无量/缩量扣分;无量列中性
        _volume_confirm = 0.0
        if 'volume' in recent_data.columns:
            _vol = recent_data['volume'].astype(float)
            _vol_mean = float(_vol.mean()) if len(_vol) else 0.0
            _vol_now = float(_vol.iloc[-1]) if len(_vol) else 0.0
            if _m.isfinite(_vol_mean) and _vol_mean > 0 \
                    and _m.isfinite(_vol_now) and _vol_now >= 0:
                _ratio = _vol_now / _vol_mean
                _volume_confirm = 0.05 * (min(_ratio, 2.0) - 1.0) \
                    if _ratio >= 1 else -0.05 * (1.0 - _ratio)
            elif _vol_now == 0:
                _volume_confirm = -0.05
        confidence = 0.52 + rsi_extreme * 0.30 \
            + _price_confirm + _volume_confirm
        return min(0.9, max(0.1, confidence)) if _m.isfinite(confidence) else 0.0

@register_strategy("KDJ策略", {
    "category": "技术分析",
    "description": "基于KDJ指标的金叉死叉策略"
})
class KDJStrategy(BaseStrategy):
    """KDJ策略"""

    def __init__(self, name: str = "KDJ策略"):
        super().__init__(name, StrategyType.TECHNICAL)

    def _init_default_parameters(self):
        """初始化默认参数"""
        self.add_parameter("period", 9, int, "KDJ周期", 1, 30)
        self.add_parameter("k_period", 3, int, "K值平滑周期", 1, 10)
        self.add_parameter("d_period", 3, int, "D值平滑周期", 1, 10)
        self.add_parameter("oversold", 20, float, "超卖阈值", 10, 30)
        self.add_parameter("overbought", 80, float, "超买阈值", 70, 90)
        self.add_parameter("min_confidence", 0.6, float, "最小未校准评分(规则锚点分,非概率)", 0.0, 1.0)

    def generate_signals(self, data: pd.DataFrame) -> List[StrategySignal]:
        """生成KDJ信号"""
        signals = []
        self.last_degraded=None
        if str(getattr(getattr(self,'status',None),'value',getattr(self,'status',''))).strip().lower() not in ('running','active'):
            self.last_degraded='strategy_stopped'; return signals
        _ok,_errs=self.validate_data(data)
        _pok,_perrs=self.validate_parameters()
        if not _ok or not _pok:
            self.last_degraded="invalid_data_or_params:"+";".join(_errs+_perrs); return signals

        period = self.get_parameter("period")
        k_period = self.get_parameter("k_period")
        d_period = self.get_parameter("d_period")
        oversold = self.get_parameter("oversold")
        overbought = self.get_parameter("overbought")
        min_confidence = self.get_parameter("min_confidence")

        if len(data) < period + k_period + d_period:
            self.last_degraded='insufficient_data'; return signals

        # 计算KDJ
        data = data.copy()
        data['k'], data['d'], data['j'] = calc_kdj(data['high'], data['low'], data['close'], n=period, m1=k_period, m2=d_period)

        data['prev_k'] = data['k'].shift(1)
        data['prev_d'] = data['d'].shift(1)
        buy_mask = (data['prev_k'] <= data['prev_d']) & (data['k'] > data['d']) & (data['k'] < oversold + 10)
        sell_mask = (data['prev_k'] >= data['prev_d']) & (data['k'] < data['d']) & (data['k'] > overbought - 10)
        signal_indices = data.index[buy_mask | sell_mask]
        if len(signal_indices) == 0:
            return signals

        start_pos = period + k_period + d_period + 2
        for idx in signal_indices:
            i = data.index.get_loc(idx)
            if i < start_pos:
                continue
            row = data.iloc[i]
            confidence = self.calculate_confidence(data, i)
            if confidence < min_confidence:
                continue
            prev_k = data.iloc[i-1]['k']
            prev_d = data.iloc[i-1]['d']
            if prev_k <= prev_d:
                signals.append(StrategySignal(
                    timestamp=idx, signal_type=SignalType.BUY, price=row['close'],
                    confidence=confidence, strategy_name=self.name, metadata=self._signal_metadata(data),
                    reason="KDJ金叉且处于超卖区",
                    stop_loss=row['close'] * 0.95, take_profit=row['close'] * 1.1))
            else:
                signals.append(StrategySignal(
                    timestamp=idx, signal_type=SignalType.SELL, price=row['close'],
                    confidence=confidence, strategy_name=self.name, metadata=self._signal_metadata(data),
                    reason="KDJ死叉且处于超买区",
                    stop_loss=None, take_profit=None))

        return signals

    def calculate_confidence(self, data: pd.DataFrame, signal_index: int) -> float:
        """规则未校准评分(锚点+增量,非概率;门槛数值不变)"""
        import math as _m
        if signal_index < 10:
            return 0.0
        if not all(_c in data.columns for _c in ('k', 'd', 'j', 'close')):
            return 0.0
        recent_data = data.iloc[signal_index-10:signal_index+1]
        _k = float(recent_data['k'].iloc[-1])
        _d = float(recent_data['d'].iloc[-1])
        _j = float(recent_data['j'].iloc[-1])
        if not all(_m.isfinite(_v) for _v in (_k, _d, _j)):
            return 0.0
        kd_separation = abs(_k - _d) / 100
        # J钳制[0,100]极值饱和:J=150与J=100同为极值,
        # 此前公式超界后极值分反转下降
        _j_c = min(100.0, max(0.0, _j))
        j_extreme = 1.0 - min(_j_c, 100 - _j_c) / 50
        _close_now = float(recent_data['close'].iloc[-1])
        _close_ref = float(recent_data['close'].iloc[-5])
        if not (_m.isfinite(_close_now) and _m.isfinite(_close_ref)
                and _close_ref > 0):
            return 0.0
        price_trend = (_close_now - _close_ref) / _close_ref
        # 价格确认方向化:低位金叉买入顺涨加分,高位死叉卖出顺跌加分
        _direction = 1.0 if _k <= 50 else -1.0
        _price_confirm = max(-0.10, min(0.10, _direction * price_trend * 2))
        confidence = 0.45 + min(kd_separation * 2, 0.15) \
            + j_extreme * 0.3 + _price_confirm
        return min(0.9, max(0.1, confidence)) if _m.isfinite(confidence) else 0.0

@register_strategy("布林带策略", {
    "category": "技术分析",
    "description": "基于布林带的突破策略"
})
class BollingerBandsStrategy(BaseStrategy):
    """布林带策略"""

    def __init__(self, name: str = "布林带策略"):
        super().__init__(name, StrategyType.TECHNICAL)

    def _init_default_parameters(self):
        """初始化默认参数"""
        self.add_parameter("period", 20, int, "布林带周期", 5, 50)
        self.add_parameter("std_dev", 2.0, float, "标准差倍数", 1.0, 3.0)
        self.add_parameter("min_confidence", 0.6, float, "最小未校准评分(规则锚点分,非概率)", 0.0, 1.0)

    def generate_signals(self, data: pd.DataFrame) -> List[StrategySignal]:
        """生成布林带信号"""
        signals = []
        self.last_degraded=None
        if str(getattr(getattr(self,'status',None),'value',getattr(self,'status',''))).strip().lower() not in ('running','active'):
            self.last_degraded='strategy_stopped'; return signals
        _ok,_errs=self.validate_data(data)
        _pok,_perrs=self.validate_parameters()
        if not _ok or not _pok:
            self.last_degraded="invalid_data_or_params:"+";".join(_errs+_perrs); return signals

        period = self.get_parameter("period")
        std_dev = self.get_parameter("std_dev")
        min_confidence = self.get_parameter("min_confidence")

        if len(data) < period:
            self.last_degraded='insufficient_data'; return signals

        # 计算布林带
        data = data.copy()
        data['bb_middle'], data['bb_upper'], data['bb_lower'] = calc_boll(
            data['close'], n=period, p=std_dev)  # 单源 ddof=0

        data['prev_close'] = data['close'].shift(1)
        data['prev_bb_upper'] = data['bb_upper'].shift(1)
        data['prev_bb_lower'] = data['bb_lower'].shift(1)
        buy_mask = (data['prev_close'] <= data['prev_bb_lower']) & (data['close'] > data['bb_lower'])
        sell_mask = (data['prev_close'] >= data['prev_bb_upper']) & (data['close'] < data['bb_upper'])
        signal_indices = data.index[buy_mask | sell_mask]
        if len(signal_indices) == 0:
            return signals

        start_pos = period + 2
        for idx in signal_indices:
            i = data.index.get_loc(idx)
            if i < start_pos:
                continue
            row = data.iloc[i]
            close_price = row['close']
            confidence = self.calculate_confidence(data, i)
            if confidence < min_confidence:
                continue
            prev_close = row['prev_close']
            prev_bb_lower = row['prev_bb_lower']
            if prev_close <= prev_bb_lower:
                import math as _mb
                if not (_mb.isfinite(close_price) and close_price > 0):
                    continue
                _stop = row['bb_lower'] * 0.98
                if not (_mb.isfinite(_stop) and 0 < _stop < close_price):
                    _stop = close_price * 0.98; self.last_degraded='boll_stop_clamped'
                _tp = row['bb_middle']
                if not (_mb.isfinite(_tp) and _tp > close_price):
                    _tp = None; self.last_degraded='boll_tp_wrong_side_dropped'
                signals.append(StrategySignal(
                    timestamp=idx, signal_type=SignalType.BUY, price=close_price,
                    confidence=confidence, strategy_name=self.name, metadata=self._signal_metadata(data),
                    reason="价格从下轨反弹",
                    stop_loss=_stop, take_profit=_tp))
            else:
                signals.append(StrategySignal(
                    timestamp=idx, signal_type=SignalType.SELL, price=close_price,
                    confidence=confidence, strategy_name=self.name, metadata=self._signal_metadata(data),
                    reason="价格从上轨回落",
                    stop_loss=None, take_profit=None))

        return signals

    def calculate_confidence(self, data: pd.DataFrame, signal_index: int) -> float:
        """规则未校准评分(锚点+增量,非概率;门槛数值不变)"""
        if signal_index < 10:
            return 0.0  # 数据不足不编造0.5,低门槛下也不放行

        recent_data = data.iloc[signal_index-10:signal_index+1]

        # 布林带宽度（波动率）
        bb_width = (recent_data['bb_upper'].iloc[-1] -
                    recent_data['bb_lower'].iloc[-1]) / recent_data['bb_middle'].iloc[-1]

        # 价格位置
        price_position = (recent_data['close'].iloc[-1] - recent_data['bb_lower'].iloc[-1]) / \
            (recent_data['bb_upper'].iloc[-1] -
             recent_data['bb_lower'].iloc[-1])

        # 成交量确认
        volume_ratio = recent_data['volume'].iloc[-1] / \
            recent_data['volume'].mean(
        ) if recent_data['volume'].mean() > 0 else 1

        confidence = 0.45 + min(bb_width * 2, 0.15) + min(abs(0.5 - price_position), 0.5) * 0.3
        import math as _m
        return min(0.9, max(0.1, confidence)) if _m.isfinite(confidence) else 0.0

@register_strategy("形态分析策略", {
    "category": "形态识别",
    "description": "基于K线形态识别的策略"
})
class PatternAnalysisStrategy(BaseStrategy):
    """形态分析策略"""

    def __init__(self, name: str = "形态分析策略"):
        super().__init__(name, StrategyType.PATTERN)
        self.recognizer = PatternRecognizer()

    def _init_default_parameters(self):
        """形态分析策略无额外参数"""
        pass

    @staticmethod
    def _pattern_receipt_matches(result, data, pos) -> bool:
        """回执全字段与 data 第 pos 根 bar 互核。"""
        import math as _m
        import numbers as _numbers
        try:
            # index/start/end:整数域内、start<=index<=end
            _idx = getattr(result, 'index', None)
            _start = getattr(result, 'start_index', None)
            _end = getattr(result, 'end_index', None)
            for _v in (_idx, _start, _end):
                if _v is not None and (isinstance(_v, bool)
                        or not isinstance(_v, _numbers.Integral)
                        or not (0 <= int(_v) < len(data))):
                    return False
            if _start is not None and _end is not None and int(_start) > int(_end):
                return False
            if _idx is not None and _start is not None and int(_idx) < int(_start):
                return False
            if _idx is not None and _end is not None and int(_idx) > int(_end):
                return False
            if _end is not None and int(_end) != pos:
                return False
            # 名称/类别/score/extra_data 形态
            for _f in ('pattern_name', 'pattern_type', 'pattern_category',
                       'confidence_level'):
                _v = getattr(result, _f, None)
                if _v is not None and (not isinstance(_v, str) or not _v.strip()):
                    return False
            _score = getattr(result, 'score', None)
            if _score is not None and (isinstance(_score, bool)
                    or not isinstance(_score, (int, float))
                    or not _m.isfinite(float(_score))
                    or not (0.0 <= float(_score) <= 1.0)):
                return False
            _extra = getattr(result, 'extra_data', None)
            if _extra is not None and not isinstance(_extra, dict):
                return False
            # 身份:回执/extra 带标的须与 data 身份列匹配(错市场不合并)
            from core.symbol_identity import symbols_match as _sm
            _data_ids = [str(data[c].iloc[pos]) for c in
                         ('code', 'symbol', 'stock_code', 'ts_code')
                         if c in data.columns]
            _rcpt_ids = [getattr(result, c, None) for c in
                         ('code', 'symbol', 'stock_code', 'ts_code')]
            if isinstance(_extra, dict):
                _rcpt_ids += [_extra.get(c) for c in
                              ('code', 'symbol', 'stock_code', 'ts_code')]
                for _k in ('index', 'start_index', 'end_index'):
                    _ev = _extra.get(_k)
                    _rv = getattr(result, _k, None)
                    if _ev is not None and _rv is not None and int(_ev) != int(_rv):
                        return False
            for _rid in _rcpt_ids:
                if _rid is not None and str(_rid).strip() and _data_ids \
                        and not any(_sm(str(_rid), _d) for _d in _data_ids):
                    return False
            # price:须落在该 bar [low, high] 内(doji 类为 (open+close)/2);
            # 无 OHLC 时与 close 偏差 <=20%
            _rp = getattr(result, 'price', None)
            if isinstance(_extra, dict) and _extra.get('price') is not None:
                if _rp is None:
                    _rp = _extra.get('price')
                elif float(_extra['price']) != float(_rp):
                    return False
            if _rp is not None:
                if isinstance(_rp, bool) or not isinstance(_rp, (int, float)) \
                        or not _m.isfinite(float(_rp)) or float(_rp) <= 0:
                    return False
                _close = float(data['close'].iloc[pos])
                if 'low' in data.columns and 'high' in data.columns:
                    _lo = float(data['low'].iloc[pos])
                    _hi = float(data['high'].iloc[pos])
                    if not (_lo * (1 - 1e-9) <= float(_rp) <= _hi * (1 + 1e-9)):
                        return False
                elif abs(float(_rp) - _close) / _close > 0.2:
                    return False
            # iter220:全部时间别名逐一互核。旧版只取 datetime_val
            # 首值,extra/其它别名冲突日期被忽略。回执属性与
            # extra_data 的 datetime_val/datetime/date/timestamp/
            # trade_date/time 任一存在须可解析、彼此不冲突且与
            # 该 bar 时间轴一致;无时间轴可核则拒绝。纯时分秒
            # time 只核时刻,不编造日期。
            def _parse(_v):
                if isinstance(_v, bool) or _v is None:
                    return None
                if isinstance(_v, (int, float)) or \
                        type(_v).__module__.startswith('numpy'):
                    try:
                        _fv = float(_v)
                    except (TypeError, ValueError):
                        _s = str(_v).strip()
                        _ts = pd.to_datetime(_s, errors='coerce')
                        return None if pd.isna(_ts) else pd.Timestamp(_ts)
                    _s = str(int(_fv)) if _fv == int(_fv) else ''
                    if len(_s) == 8:
                        return pd.Timestamp(pd.to_datetime(_s, format='%Y%m%d'))
                    if len(_s) == 14:
                        return pd.Timestamp(pd.to_datetime(_s, format='%Y%m%d%H%M%S'))
                    return None
                _s = str(_v).strip()
                if _s.isdigit() and len(_s) in (8, 14):
                    return _parse(int(_s))
                _ts = pd.to_datetime(_s, errors='coerce')
                return None if pd.isna(_ts) else pd.Timestamp(_ts)

            def _pure_time(_v):
                """纯时分秒返回当日秒数,否则 None。"""
                import re as _re_t
                from datetime import time as _time_t
                if isinstance(_v, _time_t):
                    return (_v.hour * 3600 + _v.minute * 60
                            + _v.second + _v.microsecond / 1e6)
                if isinstance(_v, str):
                    _m = _re_t.fullmatch(
                        r'(\d{1,2}):(\d{2})(?::(\d{2}))?', _v.strip())
                    if _m:
                        _h, _mi, _se = (int(_m.group(1)),
                                        int(_m.group(2)),
                                        int(_m.group(3) or 0))
                        if _h < 24 and _mi < 60 and _se < 60:
                            return _h * 3600 + _mi * 60 + _se
                return None

            _time_keys = ('datetime_val', 'datetime', 'date',
                          'timestamp', 'trade_date', 'time')
            _alias_raw = []
            for _tk in _time_keys:
                if hasattr(result, _tk):
                    _alias_raw.append((_tk, getattr(result, _tk)))
                if isinstance(_extra, dict) and _tk in _extra:
                    _alias_raw.append((_tk, _extra.get(_tk)))
            _wants = []
            _want_times_only = []
            for _tk, _tv in _alias_raw:
                if _tv is None or (isinstance(_tv, str)
                                   and not _tv.strip()):
                    continue
                _pt = _pure_time(_tv) if _tk == 'time' else None
                if _pt is not None:
                    _want_times_only.append(_pt)
                    continue
                _parsed = _parse(_tv)
                if _parsed is None:
                    return False
                _wants.append(_parsed)
            if _wants or _want_times_only:
                _bar_times = []
                _bar_times_only = []
                if isinstance(data.index, pd.DatetimeIndex):
                    _bar_times.append(pd.Timestamp(data.index[pos]))
                for _dc in ('datetime', 'date', 'timestamp',
                            'trade_date', 'time'):
                    if _dc in data.columns:
                        _bv = data[_dc].iloc[pos]
                        _bpt = _pure_time(_bv) if _dc == 'time' else None
                        if _bpt is not None:
                            _bar_times_only.append(_bpt)
                            continue
                        _bt = _parse(_bv)
                        if _bt is None:
                            return False
                        _bar_times.append(_bt)
                if not _bar_times:
                    return False

                def _compat(_a, _b):
                    if (_a.tzinfo is None) != (_b.tzinfo is None):
                        # 一边带时区一边不带:按墙钟比日期/时刻
                        if _a.normalize().tz_localize(None) != \
                                _b.normalize().tz_localize(None):
                            return False
                        _a_day = _a == _a.normalize()
                        _b_day = _b == _b.normalize()
                        if _a_day or _b_day:
                            return True
                        _a_s = (_a.hour * 3600 + _a.minute * 60
                                + _a.second)
                        _b_s = (_b.hour * 3600 + _b.minute * 60
                                + _b.second)
                        return abs(_a_s - _b_s) <= 1
                    if _a.normalize() != _b.normalize():
                        return False
                    _a_day = _a == _a.normalize()
                    _b_day = _b == _b.normalize()
                    if not _a_day and not _b_day and \
                            abs((_a - _b).total_seconds()) > 1:
                        return False
                    return True

                # 别名彼此冲突(同日不同时刻等)拒绝
                for _i in range(len(_wants)):
                    for _j in range(_i + 1, len(_wants)):
                        if not _compat(_wants[_i], _wants[_j]):
                            return False
                for _want in _wants:
                    for _bt in _bar_times:
                        if not _compat(_bt, _want):
                            return False
                    # bar 纯时刻列与回执时刻互核
                    if _want != _want.normalize():
                        _ws = (_want.hour * 3600 + _want.minute * 60
                               + _want.second)
                        if any(abs(_ws - _bs) > 1
                               for _bs in _bar_times_only):
                            return False
                for _pt in _want_times_only:
                    if any(abs(_pt - _bs) > 1
                           for _bs in _bar_times_only):
                        return False
                    for _bt in _bar_times:
                        if _bt != _bt.normalize():
                            _bs = (_bt.hour * 3600 + _bt.minute * 60
                                   + _bt.second)
                            if abs(_pt - _bs) > 1:
                                return False
                    for _want in _wants:
                        if _want != _want.normalize():
                            _ws = (_want.hour * 3600
                                   + _want.minute * 60 + _want.second)
                            if abs(_pt - _ws) > 1:
                                return False
            return True
        except Exception:
            return False

    def generate_signals(self, data: pd.DataFrame) -> List[StrategySignal]:
        """生成形态分析信号"""
        signals = []
        self.last_degraded=None
        if str(getattr(getattr(self,'status',None),'value',getattr(self,'status',''))).strip().lower() not in ('running','active'):
            self.last_degraded='strategy_stopped'; return signals
        _ok,_errs=self.validate_data(data)
        _pok,_perrs=self.validate_parameters()
        if not _ok or not _pok:
            self.last_degraded="invalid_data_or_params:"+";".join(_errs+_perrs); return signals
        # iter216:身份由 validate_data 统一要求(任一身份列唯一),
        # 不再只认 'code' 列误杀 symbol/stock_code/ts_code 合法数据

        # R6: recognizer has recognize()/recognize_patterns(), not
        # recognize_all(); the AttributeError was swallowed upstream
        # and produced all-zero signals.
        pattern_results = self.recognizer.recognize(data)
        for result in pattern_results:
            # PatternResult 字段是 index/end_index/datetime_val/signal_type(enum),
            # 无 end_date/timestamp/pattern_name 外的旧假设 -> 旧版恒零信号
            pos = getattr(result, 'end_index', None)
            if pos is None:
                pos = getattr(result, 'index', None)
            # 鸭子回执严格校验:end_index 须非 bool 整数(浮点不截断冒充)
            import numbers as _numbers
            if isinstance(pos, bool) or not isinstance(pos, _numbers.Integral) \
                    or not (0 <= int(pos) < len(data)):
                self.last_degraded = 'pattern_receipt_invalid'; continue
            pos = int(pos)
            raw = str(getattr(getattr(result, 'signal_type', ''), 'value',
                              getattr(result, 'signal_type', ''))).strip().lower()
            # 精确枚举白名单,子串不判方向(not_buy 不得→BUY)
            _dir_map = {'buy': SignalType.BUY, 'strong_buy': SignalType.BUY,
                        'bullish': SignalType.BUY,
                        'sell': SignalType.SELL, 'strong_sell': SignalType.SELL,
                        'bearish': SignalType.SELL}
            if raw in ('hold', 'neutral', ''):
                continue
            sig_type = _dir_map.get(raw)
            if sig_type is None:
                self.last_degraded = 'pattern_receipt_invalid'; continue
            _px = float(data['close'].iloc[pos])
            _cf = getattr(result, 'confidence', 0.0)
            if not (_px == _px and abs(_px) != float('inf') and _px > 0):
                self.last_degraded = 'pattern_receipt_invalid'; continue
            # confidence 越界拒绝,不钳制冒充合法
            if isinstance(_cf, bool) or not isinstance(_cf, (int, float)) or _cf != _cf \
                    or abs(_cf) == float('inf') or not (0.0 <= float(_cf) <= 1.0):
                self.last_degraded = 'pattern_receipt_invalid'; continue
            # 全字段互核:错位回执(datetime 2020/price999/start>end)
            # 不得被重锚成合法信号,任一字段与 bar 不符即跳过
            if not self._pattern_receipt_matches(result, data, pos):
                self.last_degraded = 'pattern_receipt_invalid'; continue
            signals.append(StrategySignal(
                timestamp=data.index[pos], signal_type=sig_type,
                price=_px,
                confidence=float(_cf),
                strategy_name=self.name, metadata=self._signal_metadata(data),
                reason=str(getattr(result, 'pattern_name', '未知形态'))))
        return signals
