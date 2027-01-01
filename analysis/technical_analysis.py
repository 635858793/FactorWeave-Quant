from loguru import logger
"""
Technical Analysis Module for Trading System
Provides various technical analysis tools and indicators
"""

import numpy as np
from typing import List, Dict, Tuple, Optional, Any
from datetime import datetime
import pandas as pd
try:
    import talib as ta
    TALIB_AVAILABLE = True
except ImportError:
    ta = None
    TALIB_AVAILABLE = False
from core.services.unified_data_manager import get_unified_data_manager

class TechnicalAnalyzer:
    """Technical analysis tools for trading system"""

    def __init__(self):
        self.cache = {}

    def analyze(self, kdata) -> Dict[str, Any]:
        """
        执行全面的技术分析

        Args:
            kdata: KData对象或DataFrame

        Returns:
            包含所有技术分析结果的字典
        """
        if isinstance(kdata, pd.DataFrame):
            df = kdata
        else:
            # 暂时保留转换逻辑，后续会被DataStandardizer替代
            data_manager = get_unified_data_manager()
            df = data_manager.kdata_to_df(kdata)

        trend_analysis = self.analyze_trend(df)
        momentum_analysis = self.analyze_momentum(df)
        support_resistance_analysis = self.analyze_support_resistance(df)

        return {
            **trend_analysis,
            **momentum_analysis,
            **support_resistance_analysis
        }

    def analyze_trend(self, data: pd.DataFrame) -> Dict[str, Any]:
        """分析趋势"""
        try:
            if 'close' not in data.columns or len(data) < 200:
                return {'trend_direction': 'UNKNOWN', 'trend_strength': None}

            # 使用多个移动平均线判断趋势
            ma_short = data['close'].rolling(20).mean()
            ma_medium = data['close'].rolling(50).mean()
            ma_long = data['close'].rolling(200).mean()

            current_price = data['close'].iloc[-1]
            _mas=[ma_short.iloc[-1],ma_medium.iloc[-1],ma_long.iloc[-1]]
            if not np.isfinite([current_price]+_mas).all():
                return {'trend_direction':'UNKNOWN','trend_strength':None,
                        'ma_alignment':{'ma20':None,'ma50':None,'ma200':None}}

            # 趋势方向判断
            if current_price > ma_short.iloc[-1] > ma_medium.iloc[-1] > ma_long.iloc[-1]:
                trend_direction = 'STRONG_UPTREND'
                trend_strength = 0.8
            elif current_price > ma_short.iloc[-1] > ma_medium.iloc[-1]:
                trend_direction = 'UPTREND'
                trend_strength = 0.6
            elif current_price < ma_short.iloc[-1] < ma_medium.iloc[-1] < ma_long.iloc[-1]:
                trend_direction = 'STRONG_DOWNTREND'
                trend_strength = -0.8
            elif current_price < ma_short.iloc[-1] < ma_medium.iloc[-1]:
                trend_direction = 'DOWNTREND'
                trend_strength = -0.6
            else:
                trend_direction = 'SIDEWAYS'
                trend_strength = 0.0

            # ADX趋势强度
            if 'adx' in data.columns:
                adx_value = data['adx'].iloc[-1]
                if not np.isfinite(adx_value):
                    return {'trend_direction':'UNKNOWN','trend_strength':None}
                if adx_value > 25:
                    trend_strength *= min(float(adx_value),100.0) / 50

            return {
                'trend_direction': trend_direction,
                'trend_strength': trend_strength,
                'ma_alignment': {
                    'ma20': ma_short.iloc[-1],
                    'ma50': ma_medium.iloc[-1],
                    'ma200': ma_long.iloc[-1]
                }
            }

        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"趋势分析失败: {e}")
            return {'trend_direction': 'UNKNOWN', 'trend_strength': None}

    def analyze_support_resistance(self, data: pd.DataFrame, window: int = 20) -> Dict[str, List[float]]:
        """寻找支撑阻力位"""
        try:
            if 'high' not in data.columns or 'low' not in data.columns:
                return {'support_levels': [], 'resistance_levels': []}

            support_levels = []
            resistance_levels = []

            highs = data['high'].rolling(window, center=False).max()
            lows = data['low'].rolling(window, center=False).min()

            window_slice = slice(window, len(data) - window) if len(data) > 2 * window else slice(0, 0)
            data_slice = data.iloc[window_slice]
            highs_slice = highs.iloc[window_slice]
            lows_slice = lows.iloc[window_slice]

            resistance_levels = data_slice.loc[data_slice['high'] == highs_slice, 'high'].tolist()
            support_levels = data_slice.loc[data_slice['low'] == lows_slice, 'low'].tolist()

            support_levels = sorted(list(set(support_levels)))[-5:]
            resistance_levels = sorted(list(set(resistance_levels)), reverse=True)[:5]

            return {
                'support_levels': support_levels,
                'resistance_levels': resistance_levels
            }

        except Exception as e:
            # logger.error(f"支撑阻力分析失败: {e}")
            return {'support_levels': [], 'resistance_levels': []}

    def analyze_momentum(self, kdata) -> Dict:
        """Analyze price momentum using various indicators
        Args:
            kdata: KData对象或DataFrame
        Returns:
            Dict containing momentum analysis results
        """
        try:
            if isinstance(kdata, pd.DataFrame):
                if 'close' not in kdata.columns:
                    return {'rsi': None, 'macd': None, 'macd_signal': None, 'macd_histogram': None, 'roc': None, 'momentum_score': None}
                closes = kdata['close'].values
                rsi = ta.RSI(closes, timeperiod=14)
                macd, macd_signal, macd_hist = ta.MACD(closes, fastperiod=12, slowperiod=26, signalperiod=9)
            else:
                closes = np.array([float(k.close) for k in kdata])
                rsi = ta.RSI(closes, timeperiod=14)
                macd, macd_signal, macd_hist = ta.MACD(closes, fastperiod=12, slowperiod=26, signalperiod=9)
            
            with np.errstate(divide='ignore',invalid='ignore'):
                roc = np.where(closes[:-1]>0, np.diff(closes)/np.where(closes[:-1]>0,closes[:-1],1)*100, np.nan)
            def _last(a):
                v=float(a[-1]) if len(a)>0 else float('nan')
                return v if np.isfinite(v) else None
            return {
                'rsi': _last(rsi), 'macd': _last(macd),
                'macd_signal': _last(macd_signal), 'macd_histogram': _last(macd_hist),
                'roc': _last(roc),
                'momentum_score': self._calculate_momentum_score(rsi, macd, roc, closes)
            }
        except Exception as e:
            return {'rsi':None,'macd':None,'macd_signal':None,'macd_histogram':None,
                    'roc':None,'momentum_score':None,'error':str(e),'assessed':False}

    def _calculate_momentum_score(self, rsi, macd, roc, closes) -> float:
        """Calculate overall momentum score

        Args:
            rsi: RSI indicator values
            macd: MACD indicator values
            roc: Rate of change values
            closes: Close prices

        Returns:
            Float value representing momentum score
        """
        try:
            # Handle NaN values and get last valid values
            rsi_val = rsi[-1] if len(rsi) > 0 and np.isfinite(rsi[-1]) else np.nan
            macd_val = macd[-1] if len(macd) > 0 and np.isfinite(macd[-1]) else np.nan
            
            if np.isnan(rsi_val) or np.isnan(macd_val):
                return None  # 分量缺失未评估,不填0冒充中性
            rsi_norm = (rsi_val - 50) / 50
            
            # Calculate MACD normalization using recent values
            macd_recent = macd[-10:] if len(macd) >= 10 else macd
            macd_recent = macd_recent[np.isfinite(macd_recent)]
            if len(macd_recent) == 0:
                return None
            macd_norm = (macd_val - np.mean(macd_recent)) / (np.std(macd_recent) + 1e-8)
            
            # Normalize ROC
            if len(roc) > 0:
                roc_recent = roc[-10:] if len(roc) >= 10 else roc
                roc_recent = roc_recent[np.isfinite(roc_recent)]
                if len(roc_recent) == 0 or not np.isfinite(roc[-1]):
                    return None
                roc_norm = (roc[-1] - np.mean(roc_recent)) / (np.std(roc_recent) + 1e-8)
            else:
                return None

            # Calculate weighted score
            score = (0.4 * rsi_norm +
                     0.4 * macd_norm +
                     0.2 * roc_norm)

            return float(np.clip(score, -1, 1)) if np.isfinite(score) else None
        except Exception:
            return None
