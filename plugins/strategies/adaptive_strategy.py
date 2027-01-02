from loguru import logger
#!/usr/bin/env python3
"""
自适应策略模块

完全脱离 hikyuu 依赖，基于 pandas 的纯 Python 自适应交易策略
支持止损止盈、趋势识别、波动率调整等功能
"""

import numpy as np
from typing import List, Dict, Any, Optional
import pandas as pd
from datetime import datetime, timedelta

# 移除 hikyuu 依赖，纯 pandas 实现
try:
    import talib
    TALIB_AVAILABLE = True
except ImportError:
    TALIB_AVAILABLE = False
    logger.warning("TA-Lib 不可用，将使用内置指标计算")

# 导入统一策略管理系统
from core.strategy.base_strategy import BaseStrategy, StrategySignal, SignalType, StrategyType
from core.strategy import register_strategy


@register_strategy("AdaptivePandas", metadata={
    "description": "完全基于pandas的自适应止损止盈策略",
    "author": "FactorWeave-Quant 团队",
    "version": "3.0.2",
    "category": "adaptive",
    "dependencies": ["pandas", "numpy"],
    "hikyuu_free": True
})
class AdaptivePandasStrategy(BaseStrategy):
    """基于pandas的自适应策略，无需外部依赖"""

    def __init__(self, name: str = "AdaptivePandas"):
        super().__init__(name, StrategyType.CUSTOM)
        self._init_default_parameters()
        self._ta_lib_available = TALIB_AVAILABLE
        from collections import deque as _dq
        self._calculation_history = _dq(maxlen=500)
        
        # 添加plugin_info属性以实现IStrategyPlugin接口
        self._plugin_info = {
            "name": "AdaptivePandasStrategy",
            "display_name": "自适应止损止盈策略",
            "description": "基于pandas的自适应交易策略，支持止损止盈、趋势识别、波动率调整等功能",
            "version": "3.0.2",
            "author": "FactorWeave-Quant 团队",
            "strategy_type": "adaptive",
            "supported_assets": ["stock"],
            "risk_level": "medium",
            "tags": ["adaptive", "stop_loss", "take_profit", "pandas"],
            "dependencies": ["pandas", "numpy"],
            "hikyuu_free": True
        }

    @property
    def plugin_info(self) -> Dict[str, Any]:
        """获取插件基本信息"""
        return __import__('copy').deepcopy(self._plugin_info)

    def _init_default_parameters(self):
        """初始化默认参数"""
        # 资金管理参数
        self.add_parameter("init_cash", 100000, int, "初始资金", 10000, 1000000)
        self.add_parameter("fixed_count", 100, int, "固定股数", 10, 1000)

        # 性能优化参数
        self.add_parameter(
            "vectorized_enabled", 
            True, 
            bool, 
            "启用向量化优化（性能提升 10-100 倍）"
        )
        
        self.add_parameter(
            "check_mode", 
            "hybrid", 
            str, 
            "检查模式：backtest(完整) / live(性能) / hybrid(平衡)",
            choices=["backtest", "live", "hybrid"]
        )
        
        self.add_parameter(
            "lookback_window", 
            200, 
            int, 
            "回溯窗口大小（check_mode=live 时使用）",
            50, 
            1000
        )

        # 止损参数
        self.add_parameter("atr_period", 14, int, "ATR 周期", 5, 30)
        self.add_parameter("atr_multiplier", 2.0, float, "ATR 倍数", 1.0, 5.0)
        self.add_parameter("volatility_factor", 0.5, float, "波动率因子", 0.1, 1.0)
        self.add_parameter("trend_factor", 0.3, float, "趋势因子", 0.1, 1.0)
        self.add_parameter("market_factor", 0.2, float, "市场因子", 0.1, 1.0)
        self.add_parameter("min_stop_loss", 0.02, float, "最小止损", 0.01, 0.1)
        self.add_parameter("max_stop_loss", 0.1, float, "最大止损", 0.05, 0.2)
        self.add_parameter("fixed_stop_loss", 0.05, float, "固定止损", 0.02, 0.1)

        # 止盈参数
        self.add_parameter("ma_period", 20, int, "移动平均周期", 5, 50)
        self.add_parameter("volatility_period", 20, int, "波动率周期", 5, 50)
        self.add_parameter("min_take_profit", 0.05, float, "最小止盈", 0.02, 0.2)
        self.add_parameter("max_take_profit", 0.2, float, "最大止盈", 0.1, 0.5)
        self.add_parameter("trailing_profit", 0.03, float, "跟踪止盈", 0.01, 0.1)
        self.add_parameter("profit_lock", 0.05, float, "利润锁定", 0.02, 0.1)

        # 滑点参数
        self.add_parameter("slippage_percent", 0.01,
                           float, "滑点百分比", 0.001, 0.05)

        # 信号阈值参数（可配置）
        self.add_parameter("signal_threshold_backtest", 0.45, float, "回测信号阈值", 0.2, 0.8)
        self.add_parameter("signal_threshold_live", 0.6, float, "实盘信号阈值", 0.3, 0.9)

    def generate_signals(self, data: pd.DataFrame, context=None) -> List[StrategySignal]:
        """
        生成交易信号

        完全基于 pandas 实现的自适应策略信号生成
        """
        signals = []
        self.last_signal_error = None
        if data is None or len(data) < 50:
            logger.warning("数据量不足，需要至少 50 条记录，返回空信号")
            self.last_signal_error = 'insufficient_data'
            return signals
        
        try:
            # 根据模式调整信号生成逻辑
            if self.mode_context and self.mode_context.mode.is_live:
                # is_live含PAPER(语义统一需主人决策):日志按真实模式区分,不冒充实盘
                logger.info("实盘模式：启用严格信号条件和性能优化" if self.mode_context.mode.is_real_trading else "模拟模式：启用严格信号条件(非实盘,不实际下单)")
                check_mode = 'live'
                lookback_window = max(50, self.get_parameter('lookback_window', 50))
                signal_threshold = self.get_parameter('signal_threshold_live', 0.6)  # 实盘信号阈值（可配置）
            else:
                # 回测模式：使用标准信号条件和完整计算
                logger.info("回测模式：使用完整计算")
                check_mode = 'backtest'
                lookback_window = self.get_parameter('lookback_window', 30)
                signal_threshold = self.get_parameter('signal_threshold_backtest', 0.45)  # 回测信号阈值（可配置）
            
            # 计算技术指标
            indicators = self._calculate_technical_indicators(data)
            
            # 检查是否启用向量化优化
            if self.get_parameter('vectorized_enabled', True):
                logger.info("使用向量化信号生成（性能优化）")
                signals = self._vectorized_generate_signals(
                    data, 
                    indicators,
                    check_mode=check_mode,
                    lookback_window=lookback_window,
                    signal_threshold=signal_threshold
                )
            else:
                logger.info("使用循环信号生成（兼容模式）")
                signals = self._loop_generate_signals(
                    data,
                    indicators,
                    check_mode=check_mode,
                    lookback_window=lookback_window,
                    signal_threshold=signal_threshold
                )
            
            # 状态跃迁去重: 条件持续成立时每根重复发同向信号 -> 只留方向变化
            signals = sorted(signals, key=lambda x: x.timestamp)
            deduped, last_type = [], None
            for _sig in signals:
                if _sig.signal_type != last_type:
                    deduped.append(_sig); last_type = _sig.signal_type
            signals = deduped
            self._calculation_history.append({
                'timestamp': datetime.now(),
                'signals_generated': len(signals),
                'data_points': len(data),
                'ta_lib_used': self._ta_lib_available,
                'vectorized_enabled': self.get_parameter('vectorized_enabled', True),
                'mode': self.trading_mode.value if self.trading_mode else 'unknown',
                'check_mode': check_mode,
                'lookback_window': lookback_window
            })
            
            # 发布信号生成事件
            if signals:
                self._trigger_signal_generated_event(signals)
            else:
                logger.warning(f"未生成任何信号 - 可能原因：1.信号条件过于严格 2.市场无明显趋势 3.指标值不满足阈值")
            
        except Exception as e:
            logger.error(f"pandas 自适应策略信号生成失败：{e}", exc_info=True)
            self.last_signal_error = str(e)
            return []
        return signals

    def _calculate_technical_indicators(self, data: pd.DataFrame) -> pd.DataFrame:
        """技术指标: MACD/RSI/布林单源委托 indicators_algorithm
        (旧版 TA-Lib/pandas 两套口径随环境漂移); ma_period/atr_period 真生效。"""
        from core.indicators.indicators_algorithm import calc_macd, calc_rsi, calc_boll
        indicators = pd.DataFrame(index=data.index)
        close, high, low = data['close'], data['high'], data['low']
        ma_p = int(self.get_parameter("ma_period", 20) or 20)
        atr_p = int(self.get_parameter("atr_period", 14) or 14)
        indicators['ma_20'] = close.rolling(window=ma_p).mean()
        indicators['ma_50'] = close.rolling(window=50).mean()
        indicators['ema_12'] = close.ewm(span=12, adjust=False).mean()
        indicators['ema_26'] = close.ewm(span=26, adjust=False).mean()
        indicators['rsi_14'] = calc_rsi(close, n=14)
        tr = pd.concat([high - low, (high - close.shift(1)).abs(),
                        (low - close.shift(1)).abs()], axis=1).max(axis=1)
        indicators['atr_14'] = tr.rolling(window=atr_p).mean()
        indicators['macd'], indicators['macd_signal'], indicators['macd_hist'] = calc_macd(close)
        indicators['boll_middle'], indicators['boll_upper'], indicators['boll_lower'] = calc_boll(close, n=20, p=2)
        return indicators

    def _calculate_adaptive_stop_loss(self, atr: float, price: float) -> float:
        """计算自适应止损百分比"""
        try:
            import math as _m
            _lo=float(self.get_parameter("min_stop_loss",0.01)); _hi=float(self.get_parameter("max_stop_loss",0.1))
            if not (_m.isfinite(atr) and _m.isfinite(price) and price>0):
                return min(max(float(self.get_parameter("fixed_stop_loss",0.05)),_lo),_hi)
            atr_pct = atr / price
            atr_multiplier = float(self.get_parameter("atr_multiplier", 2.0))
            volatility_factor = float(self.get_parameter("volatility_factor", 0.5))
            if not all(_m.isfinite(v) for v in (atr_multiplier,volatility_factor,_lo,_hi)):
                return min(max(0.05,_lo if _m.isfinite(_lo) else 0.01),_hi if _m.isfinite(_hi) else 0.1)
            adaptive_stop = max(atr_pct * atr_multiplier, _lo) * (1 + volatility_factor)
            return min(max(adaptive_stop,_lo),_hi)  # 放大后终钳,不突破上限
            
        except Exception as e:
            logger.error(f"自适应止损计算失败: {e}")
            return self.get_parameter("fixed_stop_loss", 0.05)

    def _calculate_adaptive_take_profit(self, rsi: float, macd: float):
        """计算自适应止盈百分比;rsi/macd/参数非有限或非数值返回 None
        (未评估),调用方须跳过信号,不得以 base*0.9 冒充已评估。"""
        import math as _m
        def _fin(v):
            if isinstance(v, bool):
                return None
            try:
                fv = float(v)
            except (TypeError, ValueError):
                return None
            return fv if _m.isfinite(fv) else None
        rsi_f, macd_f = _fin(rsi), _fin(macd)
        base_take_profit = _fin(self.get_parameter("min_take_profit", 0.05))
        max_take_profit = _fin(self.get_parameter("max_take_profit", 0.2))
        if None in (rsi_f, macd_f, base_take_profit, max_take_profit):
            return None
        rsi_factor = 1.5 if rsi_f < 30 else 0.8 if rsi_f > 70 else 1.0
        macd_factor = 1.2 if macd_f > 0 else 0.9
        adaptive_take_profit = base_take_profit * rsi_factor * macd_factor
        return min(adaptive_take_profit, max_take_profit)

    def _evaluate_signal_conditions(self, data: pd.DataFrame, indicators: pd.DataFrame, index: int, threshold: float = None) -> Dict[str, Any]:
        """评估信号条件"""
        try:
            if index < 20:
                return {'buy_signal': False, 'sell_signal': False, 'confidence': 0.0, 'reason': '数据不足'}
                
            current_ma = indicators['ma_20'].iloc[index]
            prev_ma = indicators['ma_20'].iloc[index-1] if index > 0 else current_ma
            current_price = data['close'].iloc[index]
            current_rsi = indicators['rsi_14'].iloc[index]
            current_macd = indicators['macd'].iloc[index]
            current_macd_signal = indicators['macd_signal'].iloc[index]
            current_boll_upper = indicators['boll_upper'].iloc[index]
            current_boll_lower = indicators['boll_lower'].iloc[index]
            
            # 移动平均线趋势信号
            ma_trend_bull = current_price > current_ma and current_ma > prev_ma
            ma_trend_bear = current_price < current_ma and current_ma < prev_ma
            
            # MACD信号
            macd_bull = current_macd > current_macd_signal and (index < 1 or indicators['macd'].iloc[index-1] <= indicators['macd_signal'].iloc[index-1])
            macd_bear = current_macd < current_macd_signal and (index < 1 or indicators['macd'].iloc[index-1] >= indicators['macd_signal'].iloc[index-1])
            
            # RSI信号
            rsi_oversold = current_rsi < 30
            rsi_overbought = current_rsi > 70
            
            # 布林带信号
            boll_breakout_upper = current_price > current_boll_upper
            boll_breakout_lower = current_price < current_boll_lower
            
            # 综合信号判断
            buy_conditions = []
            sell_conditions = []
            buy_score = 0.0
            sell_score = 0.0  # 买卖分开计分: 旧版共用一池, 反向条件也给本方向加分
            
            # 买入条件
            if ma_trend_bull:
                buy_conditions.append("MA趋势向上")
                buy_score += 0.25
            if macd_bull:
                buy_conditions.append("MACD金叉")
                buy_score += 0.25
            if rsi_oversold:
                buy_conditions.append("RSI超卖反弹")
                buy_score += 0.2
            if boll_breakout_lower:
                buy_conditions.append("布林带反弹")
                buy_score += 0.15

            # 卖出条件
            if ma_trend_bear:
                sell_conditions.append("MA趋势向下")
                sell_score += 0.25
            if macd_bear:
                sell_conditions.append("MACD死叉")
                sell_score += 0.25
            if rsi_overbought:
                sell_conditions.append("RSI超买回调")
                sell_score += 0.2
            if boll_breakout_upper:
                sell_conditions.append("布林带突破")
                sell_score += 0.15

            # 信号阈值 - 根据模式调整（使用可配置参数）
            if threshold is None:
                is_live_mode = self.mode_context and self.mode_context.mode.is_live if self.mode_context else False
                threshold = self.get_parameter('signal_threshold_live', 0.6) if is_live_mode else self.get_parameter('signal_threshold_backtest', 0.45)
            buy_signal = len(buy_conditions) >= 2 and buy_score >= threshold
            sell_signal = len(sell_conditions) >= 2 and sell_score >= threshold
            # 冲突时取分高者 (与向量化路径一致)
            if buy_signal and sell_signal:
                if buy_score >= sell_score:
                    sell_signal = False
                else:
                    buy_signal = False
            return {
                'buy_signal': buy_signal,
                'sell_signal': sell_signal,
                'confidence': buy_score if buy_signal else sell_score if sell_signal else max(buy_score, sell_score),
                'reason': '+'.join(buy_conditions) if buy_signal else '+'.join(sell_conditions) if sell_signal else '信号不足'
            }
            
        except Exception as e:
            logger.error(f"信号条件评估失败: {e}")
            return {'buy_signal': False, 'sell_signal': False, 'confidence': 0.0, 'reason': '计算错误'}

    def calculate_performance(self, context) -> 'PerformanceMetrics':
        """无真实成交记录时不编造绩效 (旧版按参数公式估算收益率/胜率/夏普,
        参数回显冒充回测结果)。返回全零, total_trades=0 表示未实测。"""
        from core.strategy_extensions import TradingPerformanceMetrics
        return TradingPerformanceMetrics(
            total_return=None, annual_return=None, sharpe_ratio=None,
            max_drawdown=None, win_rate=None, profit_factor=None,
            total_trades=0, winning_trades=0, losing_trades=0,
            avg_win=None, avg_loss=None,
            start_date=getattr(context, 'start_date', None),
            end_date=getattr(context, 'end_date', None),
            metadata={'assessed': False})

    def _vectorized_generate_signals(
        self, 
        data: pd.DataFrame, 
        indicators: pd.DataFrame,
        check_mode: Optional[str] = None,
        lookback_window: Optional[int] = None,
        signal_threshold: Optional[float] = None
    ) -> List[StrategySignal]:
        """向量化信号生成方法
        
        Args:
            data: 市场数据
            indicators: 技术指标
            check_mode: 检查模式（backtest/live/hybrid），优先使用此参数，否则从配置获取
            lookback_window: 回溯窗口，优先使用此参数，否则从配置获取
            signal_threshold: 信号阈值，优先使用此参数，否则使用默认值
        """
        try:
            signals = []
            
            # 找到 MA20 第一个有效索引
            ma_valid_indices = indicators['ma_20'].notna()
            if ma_valid_indices.any():
                first_valid_idx = int(ma_valid_indices.argmax())
            else:
                first_valid_idx = 20
            
            # 使用传入的参数或从配置获取
            check_mode = check_mode or self.get_parameter('check_mode', 'hybrid')
            lookback_window = lookback_window or self.get_parameter('lookback_window', 200)
            threshold = signal_threshold if signal_threshold is not None else 0.45  # 默认回测阈值
            
            # 智能自适应窗口（支持模式切换）
            total_bars = len(data)
            
            if check_mode == 'live':
                lookback = min(lookback_window, total_bars - first_valid_idx)
                start_idx = max(first_valid_idx, total_bars - lookback)
            else:
                # backtest/hybrid 用完整历史: 旧版截断到最后200/500根,
                # 回测结果随数据长度漂移且早期信号全丢
                start_idx = first_valid_idx
            
            logger.info(f"向量化信号生成 - 模式：{check_mode}, 数据量：{len(data)}, 窗口：{lookback_window}, 起始索引：{start_idx}")
            
            # 准备向量化数据
            close_prices = data['close'].values[start_idx:]
            ma_20 = indicators['ma_20'].values[start_idx:]
            ma_50 = indicators['ma_50'].values[start_idx:] if 'ma_50' in indicators.columns else pd.Series([50]*len(data), index=data.index).values[start_idx:]
            macd = indicators['macd'].values[start_idx:]
            macd_signal = indicators['macd_signal'].values[start_idx:]
            rsi = indicators['rsi_14'].values[start_idx:]
            boll_upper = indicators['boll_upper'].values[start_idx:]
            boll_lower = indicators['boll_lower'].values[start_idx:]
            
            # 计算 MA 趋势（向量化）
            ma_trend_bull = (close_prices > ma_20) & (ma_20 > np.roll(ma_20, 1))
            ma_trend_bear = (close_prices < ma_20) & (ma_20 < np.roll(ma_20, 1))
            ma_trend_bull[0] = False  # 第一个点无法计算
            ma_trend_bear[0] = False
            
            # 2. MACD 信号（向量化）- 修复边界条件
            # 注意：roll 后第一个点是最后一个点的值，需要特殊处理
            prev_macd = np.roll(macd, 1)
            prev_macd_signal = np.roll(macd_signal, 1)
            prev_macd[0] = prev_macd_signal[0]  # 第一个点设为相等，确保条件为 False
            prev_macd_signal[0] = prev_macd_signal[0]
            
            macd_bull = (macd > macd_signal) & (prev_macd <= prev_macd_signal)
            macd_bear = (macd < macd_signal) & (prev_macd >= prev_macd_signal)
            
            # RSI 信号（向量化）
            rsi_oversold = rsi < 30
            rsi_overbought = rsi > 70
            
            # 布林带信号（向量化）
            boll_breakout_upper = close_prices > boll_upper
            boll_breakout_lower = close_prices < boll_lower
            
            # 综合信号评分（向量化）
            buy_scores = np.zeros(len(close_prices))
            sell_scores = np.zeros(len(close_prices))
            
            # 买入评分
            buy_scores += ma_trend_bull.astype(float) * 0.25
            buy_scores += macd_bull.astype(float) * 0.25
            buy_scores += rsi_oversold.astype(float) * 0.2
            buy_scores += boll_breakout_lower.astype(float) * 0.15
            
            # 卖出评分
            sell_scores += ma_trend_bear.astype(float) * 0.25
            sell_scores += macd_bear.astype(float) * 0.25
            sell_scores += rsi_overbought.astype(float) * 0.2
            sell_scores += boll_breakout_upper.astype(float) * 0.15
            
            # 使用传入的信号阈值
            threshold = threshold if threshold is not None else 0.45  # 默认回测阈值
            logger.info(f"向量化信号生成使用阈值：{threshold}")
            
            # 调试信息：输出指标统计
            logger.info(f"指标统计 - MA趋势向上: {np.sum(ma_trend_bull)}, MA趋势向下: {np.sum(ma_trend_bear)}")
            logger.info(f"指标统计 - MACD金叉: {np.sum(macd_bull)}, MACD死叉: {np.sum(macd_bear)}")
            logger.info(f"指标统计 - RSI超卖: {np.sum(rsi_oversold)}, RSI超买: {np.sum(rsi_overbought)}")
            logger.info(f"指标统计 - 布林带下轨突破: {np.sum(boll_breakout_lower)}, 布林带上轨突破: {np.sum(boll_breakout_upper)}")
            logger.info(f"评分统计 - 买入最高分: {np.max(buy_scores):.2f}, 卖出最高分: {np.max(sell_scores):.2f}")
            logger.info(f"评分统计 - 买入分数>=阈值: {np.sum(buy_scores >= threshold)}, 卖出分数>=阈值: {np.sum(sell_scores >= threshold)}")
            
            # 找出所有买入和卖出信号（互斥处理）
            buy_counts = (ma_trend_bull.astype(int) + macd_bull.astype(int)
                          + rsi_oversold.astype(int) + boll_breakout_lower.astype(int))
            sell_counts = (ma_trend_bear.astype(int) + macd_bear.astype(int)
                           + rsi_overbought.astype(int) + boll_breakout_upper.astype(int))
            buy_candidates = np.where((buy_scores >= threshold) & (buy_counts >= 2))[0]
            sell_candidates = np.where((sell_scores >= threshold) & (sell_counts >= 2))[0]
            
            # 应用互斥逻辑：如果某个点同时满足买入和卖出，选择分数高的
            final_buy_indices = []
            final_sell_indices = []
            
            buy_set = set(buy_candidates)
            sell_set = set(sell_candidates)
            
            # 冲突点：同时满足买入和卖出
            conflict_indices = buy_set & sell_set
            
            for idx in buy_candidates:
                if idx in conflict_indices:
                    # 冲突时选择分数高的
                    if buy_scores[idx] >= sell_scores[idx]:
                        final_buy_indices.append(idx)
                else:
                    final_buy_indices.append(idx)
            
            for idx in sell_candidates:
                if idx in conflict_indices:
                    # 冲突时选择分数高的
                    if sell_scores[idx] > buy_scores[idx]:
                        final_sell_indices.append(idx)
                else:
                    final_sell_indices.append(idx)
            
            # 生成买入信号
            for idx in final_buy_indices:
                i = start_idx + idx
                current_idx = data.index[i]
                current_price = close_prices[idx]
                
                # 计算自适应止损止盈
                current_atr = indicators['atr_14'].iloc[i] if not pd.isna(indicators['atr_14'].iloc[i]) else current_price * 0.02
                current_rsi = rsi[idx]
                current_macd = macd[idx]
                
                stop_loss_pct = self._calculate_adaptive_stop_loss(current_atr, current_price)
                take_profit_pct = self._calculate_adaptive_take_profit(current_rsi, current_macd)
                if take_profit_pct is None:
                    continue  # 指标未评估,不生成信号
                
                # 生成买入原因
                reasons = []
                if ma_trend_bull[idx]: reasons.append("MA 趋势向上")
                if macd_bull[idx]: reasons.append("MACD 金叉")
                if rsi_oversold[idx]: reasons.append("RSI 超卖反弹")
                if boll_breakout_lower[idx]: reasons.append("布林带反弹")
                
                confidence = min(buy_scores[idx] * 1.2, 0.95)
                
                signals.append(StrategySignal(
                    timestamp=current_idx,
                    signal_type=SignalType.BUY,
                    price=current_price,
                    confidence=confidence,
                    strategy_name=self.name,
                    reason=f"多指标共振买入：{'+'.join(reasons)}",
                    stop_loss=current_price * (1 - stop_loss_pct),
                    take_profit=current_price * (1 + take_profit_pct)
                ))
            
            # 生成卖出信号
            for idx in final_sell_indices:
                i = start_idx + idx
                current_idx = data.index[i]
                current_price = close_prices[idx]
                
                # 计算自适应止损止盈
                current_atr = indicators['atr_14'].iloc[i] if not pd.isna(indicators['atr_14'].iloc[i]) else current_price * 0.02
                current_rsi = rsi[idx]
                current_macd = macd[idx]
                
                stop_loss_pct = self._calculate_adaptive_stop_loss(current_atr, current_price)
                take_profit_pct = self._calculate_adaptive_take_profit(current_rsi, current_macd)
                if take_profit_pct is None:
                    continue  # 指标未评估,不生成信号
                
                # 生成卖出原因
                reasons = []
                if ma_trend_bear[idx]: reasons.append("MA 趋势向下")
                if macd_bear[idx]: reasons.append("MACD 死叉")
                if rsi_overbought[idx]: reasons.append("RSI 超买回调")
                if boll_breakout_upper[idx]: reasons.append("布林带突破")
                
                confidence = min(sell_scores[idx] * 1.2, 0.95)
                
                signals.append(StrategySignal(
                    timestamp=current_idx,
                    signal_type=SignalType.SELL,
                    price=current_price,
                    confidence=confidence,
                    strategy_name=self.name,
                    reason=f"多指标共振卖出：{'+'.join(reasons)}",
                    stop_loss=current_price * (1 + stop_loss_pct),
                    take_profit=current_price * (1 - take_profit_pct)
                ))
            
            logger.info(f"向量化信号生成完成 - 生成{len(signals)}个信号")
            return signals
            
        except Exception as e:
            logger.error(f"向量化信号生成失败：{e}", exc_info=True)
            self.last_signal_error = str(e)
            return []
    
    def _loop_generate_signals(
        self, 
        data: pd.DataFrame, 
        indicators: pd.DataFrame,
        check_mode: Optional[str] = None,
        lookback_window: Optional[int] = None,
        signal_threshold: Optional[float] = None
    ) -> List[StrategySignal]:
        """循环版本信号生成方法（保留作为 fallback）
        
        Args:
            data: 市场数据
            indicators: 技术指标
            check_mode: 检查模式（backtest/live/hybrid），优先使用此参数，否则从配置获取
            lookback_window: 回溯窗口，优先使用此参数，否则从配置获取
            signal_threshold: 信号阈值，优先使用此参数，否则使用默认值
        """
        try:
            signals = []
            
            # 找到 MA20 第一个有效索引
            ma_valid_indices = indicators['ma_20'].notna()
            if ma_valid_indices.any():
                first_valid_idx = int(ma_valid_indices.argmax())
            else:
                first_valid_idx = 20
            
            # 使用传入的参数或从配置获取
            check_mode = check_mode or self.get_parameter('check_mode', 'hybrid')
            lookback_window = lookback_window or self.get_parameter('lookback_window', 200)
            threshold = signal_threshold if signal_threshold is not None else 0.45  # 默认回测阈值
            
            # 智能自适应窗口（支持模式切换）
            total_bars = len(data)
            
            if check_mode == 'live':
                lookback = min(lookback_window, total_bars - first_valid_idx)
                start_idx = max(first_valid_idx, total_bars - lookback)
            else:
                # backtest/hybrid 用完整历史: 旧版截断到最后200/500根,
                # 回测结果随数据长度漂移且早期信号全丢
                start_idx = first_valid_idx
            
            logger.info(f"循环信号生成 - 模式：{check_mode}, 数据量：{len(data)}, 窗口：{lookback_window}, 起始索引：{start_idx}")
            
            signal_count = 0
            buy_count = 0
            sell_count = 0
            
            for i in range(start_idx, len(data)):
                current_idx = data.index[i]
                current_price = data['close'].iloc[i]
                signal_count += 1
                
                # 获取当前指标值
                current_ma = indicators['ma_20'].iloc[i]
                current_atr = indicators['atr_14'].iloc[i]
                current_rsi = indicators['rsi_14'].iloc[i]
                current_macd = indicators['macd'].iloc[i]
                
                if pd.isna([current_ma, current_atr, current_rsi, current_macd]).any():
                    logger.debug(f"跳过 index={i} - 指标值为 NaN")
                    continue
                
                # 计算自适应止损止盈
                stop_loss_pct = self._calculate_adaptive_stop_loss(
                    current_atr, current_price)
                take_profit_pct = self._calculate_adaptive_take_profit(
                    current_rsi, current_macd)
                if take_profit_pct is None:
                    continue  # 指标未评估,不生成信号
                
                # 信号条件判断
                signal_conditions = self._evaluate_signal_conditions(
                    data, indicators, i, threshold=threshold)
                
                if signal_conditions['buy_signal']:
                    buy_count += 1
                    confidence = min(signal_conditions['confidence'] * 1.2, 0.95)
                    signals.append(StrategySignal(
                        timestamp=current_idx,
                        signal_type=SignalType.BUY,
                        price=current_price,
                        confidence=confidence,
                        strategy_name=self.name,
                        reason=f"多指标共振买入：{signal_conditions['reason']}",
                        stop_loss=current_price * (1 - stop_loss_pct),
                        take_profit=current_price * (1 + take_profit_pct)
                    ))
                    
                elif signal_conditions['sell_signal']:
                    sell_count += 1
                    confidence = min(signal_conditions['confidence'] * 1.2, 0.95)
                    signals.append(StrategySignal(
                        timestamp=current_idx,
                        signal_type=SignalType.SELL,
                        price=current_price,
                        confidence=confidence,
                        strategy_name=self.name,
                        reason=f"多指标共振卖出：{signal_conditions['reason']}",
                        stop_loss=current_price * (1 + stop_loss_pct),
                        take_profit=current_price * (1 - take_profit_pct)
                    ))
            
            logger.info(f"循环信号生成完成 - 检查了{signal_count}个数据点，生成{len(signals)}个信号（买入：{buy_count}, 卖出：{sell_count}）")
            return signals
            
        except Exception as e:
            logger.error(f"循环信号生成失败：{e}", exc_info=True)
            self.last_signal_error = str(e)
            return []
    
    def calculate_confidence(self, data: pd.DataFrame, signal_index: int) -> float:
        """计算信号置信度"""
        try:
            if len(data) < 20 or signal_index < 0 or signal_index >= len(data):
                return 0.0  # 数据不足未评估,不给中性置信
                
            indicators = self._calculate_technical_indicators(data)
            conditions = self._evaluate_signal_conditions(data, indicators, signal_index)
            return conditions['confidence']
            
        except Exception as e:
            logger.error(f"置信度计算失败：{e}")
            return 0.0

    def get_required_columns(self) -> List[str]:
        return ['open', 'high', 'low', 'close', 'volume']

    def initialize_strategy(self, context, parameters=None):
        try:
            if parameters is None:
                parameters = {}
            if not isinstance(parameters, dict):
                logger.error(f"参数须为dict: {type(parameters).__name__}")
                return False
            _unknown = set(parameters) - set(self.parameters)
            if _unknown:
                logger.error(f"未知参数拒绝静默忽略: {sorted(map(str, _unknown))}")
                return False
            # 整批应用:任一 set_parameter 失败回滚,不半应用冒充成功
            _snapshot = self.get_parameters_dict()
            from core.bool_parsing import strict_bool as _sb_set
            for param_name, param_value in parameters.items():
                if not _sb_set(self.set_parameter(param_name, param_value)):
                    for _k, _v in _snapshot.items():
                        if _k in self.parameters:
                            self.parameters[_k].value = __import__('copy').deepcopy(_v)
                    logger.error(f"参数设置失败已回滚: {param_name}={param_value!r}")
                    return False

            logger.info(f"策略初始化成功: {self.name}")
            return True
        except Exception as e:
            logger.error(f"策略初始化失败: {e}")
            return False

    def get_strategy_info(self):
        """获取策略信息"""
        from core.strategy_extensions import StrategyInfo, ParameterDef
        
        # 调用父类方法获取 StrategyInfo 对象
        strategy_info = super().get_strategy_info()
        
        # 如果返回的是 StrategyInfo 对象，则创建新的对象并添加额外信息
        if isinstance(strategy_info, StrategyInfo):
            # 创建新的参数定义列表，添加额外的元数据
            parameter_defs = list(strategy_info.parameters)
            
            
            # 扩展标签列表
            extended_tags = list(strategy_info.tags) if strategy_info.tags else []
            extended_tags.extend(["technical_indicators", "adaptive_features"])
            
            # 创建新的 StrategyInfo 对象
            new_strategy_info = StrategyInfo(
                name=strategy_info.name,
                display_name=strategy_info.display_name,
                description=strategy_info.description,
                version=strategy_info.version,
                author=strategy_info.author,
                strategy_type=strategy_info.strategy_type,
                parameters=parameter_defs,
                supported_assets=strategy_info.supported_assets,
                time_frames=strategy_info.time_frames,
                risk_level=strategy_info.risk_level,
                tags=extended_tags,
                created_at=strategy_info.created_at,
                updated_at=strategy_info.updated_at
            )
            
            # 将额外信息存储在 metadata 字段中（通过 tags 传递）
            return new_strategy_info
        else:
            # 如果返回的是字典（向后兼容），则更新字典
            strategy_info.update({
                "ta_lib_available": self._ta_lib_available,
                "technical_indicators": [
                    "MA", "EMA", "RSI", "MACD", "ATR", "Bollinger Bands"
                ],
                "signal_components": {
                    "trend_analysis": "MA Trend",
                    "momentum_analysis": "MACD Cross",
                    "oscillator_analysis": "RSI Levels",
                    "volatility_analysis": "Bollinger Bands"
                },
                "adaptive_features": {
                    "stop_loss": "ATR-based adaptive",
                    "take_profit": "RSI+MACD adaptive",
                    "signal_confidence": "Multi-indicator scoring"
                }
            })
            return strategy_info


def create_adaptive_strategy():
    """创建自适应pandas策略（向后兼容函数）"""
    strategy = AdaptivePandasStrategy()
    return strategy


def create_adaptive_pandas_strategy(name: str = "AdaptivePandas", **kwargs) -> AdaptivePandasStrategy:
    """创建自适应pandas策略实例"""
    strategy = AdaptivePandasStrategy(name)

    # 设置参数
    for param_name, param_value in kwargs.items():
        if strategy.get_parameter(param_name) is not None:
            strategy.set_parameter(param_name, param_value)

    return strategy


# 已废弃：create_adaptive_hikyuu_strategy函数已被移除，请使用create_adaptive_pandas_strategy
