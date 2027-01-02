#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
震荡类指标
包含MACD、RSI、KDJ等震荡类指标的计算函数
"""

import numpy as np
import pandas as pd
from typing import Tuple, Optional
import importlib
from ._common import (validated_copy, validate_period,
                      validate_bandwidth, validate_matype)

# 尝试导入TA-Lib
try:
    talib = importlib.import_module('talib')
    TALIB_AVAILABLE = True
except ImportError:
    talib = None
    TALIB_AVAILABLE = False

def calculate_macd(df: pd.DataFrame, fastperiod: int = 12, slowperiod: int = 26, signalperiod: int = 9) -> pd.DataFrame:
    """MACD via the single source (core.indicators.indicators_algorithm):
    recursive EMA, histogram = 2*(DIF-DEA) with or without TA-Lib."""
    fastperiod = validate_period('fastperiod', fastperiod)
    slowperiod = validate_period('slowperiod', slowperiod)
    signalperiod = validate_period('signalperiod', signalperiod)
    if fastperiod >= slowperiod:
        raise ValueError('MACD fastperiod 须 < slowperiod')
    result = validated_copy(df, ['close'])
    try:
        from core.indicators.indicators_algorithm import calc_macd
        dif, dea, hist = calc_macd(result['close'].astype('float64'),
                                   fast=fastperiod, slow=slowperiod,
                                   signal=signalperiod)
        result['MACD'] = dif.values
        result['MACDSignal'] = dea.values
        result['MACDHist'] = hist.values
    except ValueError:
        raise
    except Exception:
        for col in ['MACD', 'MACDSignal', 'MACDHist']:
            result[col] = pd.Series([float('nan')] * len(result), index=result.index)
    return result

def calculate_rsi(df: pd.DataFrame, timeperiod: int = 14) -> pd.DataFrame:
    """RSI via the single Wilder source: warmup NaN, flat -> 50,
    all-gain -> 100 (the old fallback returned NaN for all-gain/flat
    because avg_loss 0 was replaced with NaN)."""
    timeperiod = validate_period('timeperiod', timeperiod)
    result = validated_copy(df, ['close'])
    try:
        from core.indicators.indicators_algorithm import calc_rsi
        result['RSI'] = calc_rsi(result['close'].astype('float64'),
                                 n=timeperiod).values
    except ValueError:
        raise
    except Exception:
        result['RSI'] = pd.Series([float('nan')] * len(result), index=result.index)
    return result

def calculate_kdj(df: pd.DataFrame, fastk_period: int = 9, slowk_period: int = 3, slowd_period: int = 3) -> pd.DataFrame:
    """
    计算KDJ指标（委托给统一实现core.indicators.indicators_algorithm.calc_kdj_dataframe）

    参数:
        df: 包含high、low、close列的DataFrame
        fastk_period: RSV周期
        slowk_period: K值平滑周期
        slowd_period: D值平滑周期

    返回:
        DataFrame: 添加了K、D、J列的DataFrame
    """
    fastk_period = validate_period('fastk_period', fastk_period)
    slowk_period = validate_period('slowk_period', slowk_period)
    slowd_period = validate_period('slowd_period', slowd_period)
    from core.indicators.indicators_algorithm import calc_kdj_dataframe
    return calc_kdj_dataframe(validated_copy(df, ['high', 'low', 'close']),
                              n=fastk_period, m1=slowk_period, m2=slowd_period)

def calculate_cci(df: pd.DataFrame, timeperiod: int = 14) -> pd.DataFrame:
    """
    计算CCI指标

    参数:
        df: 包含high、low、close列的DataFrame
        timeperiod: 计算周期

    返回:
        DataFrame: 添加了CCI列的DataFrame
    """
    timeperiod = validate_period('timeperiod', timeperiod)
    result = validated_copy(df, ['high','low','close'])
    try:
        high = result['high']
        low = result['low']
        close = result['close']

        if TALIB_AVAILABLE:
            cci = talib.CCI(high.values, low.values,
                            close.values, timeperiod=timeperiod)
            result['CCI'] = pd.Series(cci, index=close.index)
        else:
            tp = (high + low + close) / 3
            tp_arr = tp.values
            ma = tp.rolling(window=timeperiod).mean()
            windows = np.lib.stride_tricks.sliding_window_view(tp_arr, timeperiod)
            wm = windows.mean(axis=1)
            mad = np.abs(windows - wm[:, np.newaxis]).mean(axis=1)
            md = np.full(len(tp_arr), np.nan)
            md[timeperiod - 1:] = mad
            md = pd.Series(md, index=tp.index)
            cci = (tp - ma) / (0.015 * md.replace(0, np.nan))
            result['CCI'] = cci

    except ValueError:
        raise
    except Exception as e:
        # 返回全NaN
        result['CCI'] = pd.Series([float('nan')] * len(result), index=result.index)

    return result

def calculate_stoch(df: pd.DataFrame, fastk_period: int = 5, slowk_period: int = 3, slowd_period: int = 3,
                    slowk_matype: int = 0, slowd_matype: int = 0) -> pd.DataFrame:
    """
    计算STOCH(随机指标)

    参数:
        df: 包含high、low、close列的DataFrame
        fastk_period: K值周期
        slowk_period: K值平滑周期
        slowk_matype: K值平滑类型
        slowd_period: D值周期
        slowd_matype: D值平滑类型

    返回:
        DataFrame: 添加了SlowK、SlowD列的DataFrame
    """
    fastk_period = validate_period('fastk_period', fastk_period)
    slowk_period = validate_period('slowk_period', slowk_period)
    slowd_period = validate_period('slowd_period', slowd_period)
    slowk_matype = validate_matype('slowk_matype', slowk_matype)
    slowd_matype = validate_matype('slowd_matype', slowd_matype)
    if not TALIB_AVAILABLE and (slowk_matype or slowd_matype):
        raise ValueError('无 TA-Lib 时仅支持 matype=0(SMA),拒绝静默冒充')
    result = validated_copy(df, ['high','low','close'])
    try:
        high = result['high']
        low = result['low']
        close = result['close']

        if TALIB_AVAILABLE:
            slowk, slowd = talib.STOCH(
                high.values,
                low.values,
                close.values,
                fastk_period=fastk_period,
                slowk_period=slowk_period,
                slowk_matype=slowk_matype,
                slowd_period=slowd_period,
                slowd_matype=slowd_matype
            )
            result['SlowK'] = pd.Series(slowk, index=close.index)
            result['SlowD'] = pd.Series(slowd, index=close.index)
        else:
            # 使用pandas实现
            # 计算最高价和最低价的滚动窗口
            low_min = low.rolling(window=fastk_period).min()
            high_max = high.rolling(window=fastk_period).max()

            # 计算FastK
            denom = high_max - low_min
            fastk = pd.Series(np.nan, index=close.index, dtype='float64')
            nonzero_mask = denom.notna() & (denom != 0)
            fastk[nonzero_mask] = 100 * ((close[nonzero_mask] - low_min[nonzero_mask]) / denom[nonzero_mask])
            fastk[denom == 0] = 50.0  # flat window: neutral

            # 计算SlowK (FastK的移动平均)
            if slowk_matype == 0:  # SMA
                slowk = fastk.rolling(window=slowk_period).mean()
            else:  # 默认使用SMA
                slowk = fastk.rolling(window=slowk_period).mean()

            # 计算SlowD (SlowK的移动平均)
            if slowd_matype == 0:  # SMA
                slowd = slowk.rolling(window=slowd_period).mean()
            else:  # 默认使用SMA
                slowd = slowk.rolling(window=slowd_period).mean()

            result['SlowK'] = slowk
            result['SlowD'] = slowd

    except ValueError:
        raise
    except Exception as e:
        # 返回全NaN
        for col in ['SlowK', 'SlowD']:
            result[col] = pd.Series([float('nan')] * len(result), index=result.index)

    return result
