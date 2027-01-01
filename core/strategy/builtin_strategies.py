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
        if str(getattr(getattr(self,'status',None),'value',getattr(self,'status',''))).lower() in ('stopped','error','disabled','inactive','paused','completed'):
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
                    confidence=confidence, strategy_name=self.name,
                    reason=f"短期MA({short_period})上穿长期MA({long_period})",
                    stop_loss=row['close'] * 0.95, take_profit=row['close'] * 1.1))
            elif sc < 0:
                signals.append(StrategySignal(
                    timestamp=idx, signal_type=SignalType.SELL, price=row['close'],
                    confidence=confidence, strategy_name=self.name,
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
        if str(getattr(getattr(self,'status',None),'value',getattr(self,'status',''))).lower() in ('stopped','error','disabled','inactive','paused','completed'):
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
                    confidence=confidence, strategy_name=self.name,
                    reason="MACD金叉", stop_loss=row['close'] * 0.95,
                    take_profit=row['close'] * 1.1))
            elif sc < 0:
                signals.append(StrategySignal(
                    timestamp=idx, signal_type=SignalType.SELL, price=row['close'],
                    confidence=confidence, strategy_name=self.name,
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
        if str(getattr(getattr(self,'status',None),'value',getattr(self,'status',''))).lower() in ('stopped','error','disabled','inactive','paused','completed'):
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
                    confidence=confidence, strategy_name=self.name,
                    reason=f"RSI从超卖区({oversold})反弹",
                    stop_loss=row['close'] * 0.95, take_profit=row['close'] * 1.1))
            else:
                signals.append(StrategySignal(
                    timestamp=idx, signal_type=SignalType.SELL, price=row['close'],
                    confidence=confidence, strategy_name=self.name,
                    reason=f"RSI从超买区({overbought})回落",
                    stop_loss=None, take_profit=None))

        return signals

    def calculate_confidence(self, data: pd.DataFrame, signal_index: int) -> float:
        """规则未校准评分(锚点+增量,非概率;门槛数值不变)"""
        if signal_index < 10:
            return 0.0  # 数据不足不编造0.5,低门槛下也不放行

        recent_data = data.iloc[signal_index-10:signal_index+1]

        # RSI极值程度
        current_rsi = recent_data['rsi'].iloc[-1]
        # 旧式 min(rsi,100-rsi)/50 在极值处=0、中性=1, 与注释完全相反
        rsi_extreme = 1.0 - min(current_rsi, 100 - current_rsi) / 50

        # 价格确认
        price_change = (recent_data['close'].iloc[-1] -
                        recent_data['close'].iloc[-3]) / recent_data['close'].iloc[-3]

        # 成交量确认
        volume_ratio = recent_data['volume'].iloc[-1] / \
            recent_data['volume'].mean(
        ) if recent_data['volume'].mean() > 0 else 1

        confidence = 0.52 + rsi_extreme * 0.30  # 穿越点 RSI≈30, extreme≈0.4 + min(abs(price_change) * 2, 0.15)
        import math as _m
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
        if str(getattr(getattr(self,'status',None),'value',getattr(self,'status',''))).lower() in ('stopped','error','disabled','inactive','paused','completed'):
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
                    confidence=confidence, strategy_name=self.name,
                    reason="KDJ金叉且处于超卖区",
                    stop_loss=row['close'] * 0.95, take_profit=row['close'] * 1.1))
            else:
                signals.append(StrategySignal(
                    timestamp=idx, signal_type=SignalType.SELL, price=row['close'],
                    confidence=confidence, strategy_name=self.name,
                    reason="KDJ死叉且处于超买区",
                    stop_loss=None, take_profit=None))

        return signals

    def calculate_confidence(self, data: pd.DataFrame, signal_index: int) -> float:
        """规则未校准评分(锚点+增量,非概率;门槛数值不变)"""
        if signal_index < 10:
            return 0.0  # 数据不足不编造0.5,低门槛下也不放行

        recent_data = data.iloc[signal_index-10:signal_index+1]

        # KD值分离度
        kd_separation = abs(
            recent_data['k'].iloc[-1] - recent_data['d'].iloc[-1]) / 100

        # J值极值程度
        _j = recent_data['j'].iloc[-1]
        j_extreme = 1.0 - min(abs(_j), abs(100 - _j)) / 50  # 旧式极值处=0, 反了

        # 价格确认
        price_trend = (recent_data['close'].iloc[-1] -
                       recent_data['close'].iloc[-5]) / recent_data['close'].iloc[-5]

        confidence = 0.45 + min(kd_separation * 2, 0.15) + max(j_extreme, 0) * 0.3 + min(abs(price_trend) * 2, 0.1)
        import math as _m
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
        if str(getattr(getattr(self,'status',None),'value',getattr(self,'status',''))).lower() in ('stopped','error','disabled','inactive','paused','completed'):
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
                    confidence=confidence, strategy_name=self.name,
                    reason="价格从下轨反弹",
                    stop_loss=_stop, take_profit=_tp))
            else:
                signals.append(StrategySignal(
                    timestamp=idx, signal_type=SignalType.SELL, price=close_price,
                    confidence=confidence, strategy_name=self.name,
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

    def generate_signals(self, data: pd.DataFrame) -> List[StrategySignal]:
        """生成形态分析信号"""
        signals = []
        self.last_degraded=None
        if str(getattr(getattr(self,'status',None),'value',getattr(self,'status',''))).lower() in ('stopped','error','disabled','inactive','paused','completed'):
            self.last_degraded='strategy_stopped'; return signals
        _ok,_errs=self.validate_data(data)
        _pok,_perrs=self.validate_parameters()
        if not _ok or not _pok:
            self.last_degraded="invalid_data_or_params:"+";".join(_errs+_perrs); return signals
        if 'code' not in data.columns:
            # 尝试从其他地方获取股票代码，但这应该是数据准备阶段的工作
            # logger.warning("K线数据缺少'code'列，形态分析可能不准确")
            self.last_degraded='code_missing'; return signals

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
            signals.append(StrategySignal(
                timestamp=data.index[pos], signal_type=sig_type,
                price=_px,
                confidence=float(_cf),
                strategy_name=self.name,
                reason=str(getattr(result, 'pattern_name', '未知形态'))))
        return signals
