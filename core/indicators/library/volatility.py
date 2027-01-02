#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
波动性类指标
包含ATR等波动性类指标的计算函数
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

def calculate_atr(df: pd.DataFrame, timeperiod: int = 14) -> pd.DataFrame:
    """
    计算ATR(Average True Range)指标

    参数:
        df: 包含high、low、close列的DataFrame
        timeperiod: 计算周期

    返回:
        DataFrame: 添加了ATR列的DataFrame
    """
    timeperiod = validate_period('timeperiod', timeperiod)
    result = validated_copy(df, ['high','low','close'])
    try:
        high = result['high']
        low = result['low']
        close = result['close']

        if TALIB_AVAILABLE:
            result['ATR'] = pd.Series(
                talib.ATR(high.values, low.values,
                          close.values, timeperiod=timeperiod),
                index=close.index
            )
        else:
            # 使用pandas实现
            # 计算真实范围(True Range)
            tr1 = high - low
            tr2 = (high - close.shift(1)).abs()
            tr3 = (low - close.shift(1)).abs()
            tr = pd.DataFrame({'tr1': tr1, 'tr2': tr2, 'tr3': tr3}).max(axis=1)

            # Wilder ATR: SMA of first `timeperiod` TRs (bars 1..period)
            # seeds the recursion; first value at index=timeperiod, as
            # TA-Lib. ewm-from-bar-1 understated early ATR.
            tr_arr = tr.values.astype('float64')
            atr_arr = np.full(len(tr_arr), np.nan)
            if len(tr_arr) > timeperiod and timeperiod > 0:
                atr_arr[timeperiod] = np.mean(tr_arr[1:timeperiod + 1])
                for i in range(timeperiod + 1, len(tr_arr)):
                    atr_arr[i] = (atr_arr[i - 1] * (timeperiod - 1)
                                  + tr_arr[i]) / timeperiod
            atr = pd.Series(atr_arr, index=close.index)

            result['ATR'] = atr

    except ValueError:
        raise
    except Exception as e:
        # 返回全NaN
        result['ATR'] = pd.Series([float('nan')] * len(result), index=result.index)

    return result

def calculate_natr(df: pd.DataFrame, timeperiod: int = 14) -> pd.DataFrame:
    """
    计算NATR(Normalized Average True Range)指标

    参数:
        df: 包含high、low、close列的DataFrame
        timeperiod: 计算周期

    返回:
        DataFrame: 添加了NATR列的DataFrame
    """
    timeperiod = validate_period('timeperiod', timeperiod)
    result = validated_copy(df, ['high','low','close'])
    try:
        high = result['high']
        low = result['low']
        close = result['close']

        if TALIB_AVAILABLE:
            result['NATR'] = pd.Series(
                talib.NATR(high.values, low.values,
                           close.values, timeperiod=timeperiod),
                index=close.index
            )
        else:
            # 使用pandas实现
            # 计算真实范围(True Range)
            tr1 = high - low
            tr2 = (high - close.shift(1)).abs()
            tr3 = (low - close.shift(1)).abs()
            tr = pd.DataFrame({'tr1': tr1, 'tr2': tr2, 'tr3': tr3}).max(axis=1)

            # Wilder ATR: SMA of first `timeperiod` TRs (bars 1..period)
            # seeds the recursion; first value at index=timeperiod, as
            # TA-Lib. ewm-from-bar-1 understated early ATR.
            tr_arr = tr.values.astype('float64')
            atr_arr = np.full(len(tr_arr), np.nan)
            if len(tr_arr) > timeperiod and timeperiod > 0:
                atr_arr[timeperiod] = np.mean(tr_arr[1:timeperiod + 1])
                for i in range(timeperiod + 1, len(tr_arr)):
                    atr_arr[i] = (atr_arr[i - 1] * (timeperiod - 1)
                                  + tr_arr[i]) / timeperiod
            atr = pd.Series(atr_arr, index=close.index)

            natr = 100 * atr / close.replace(0, np.nan)

            result['NATR'] = natr

    except ValueError:
        raise
    except Exception as e:
        # 返回全NaN
        result['NATR'] = pd.Series([float('nan')] * len(result), index=result.index)

    return result

def calculate_stddev(df: pd.DataFrame, timeperiod: int = 5, nbdev: float = 1.0) -> pd.DataFrame:
    """
    计算价格标准差

    参数:
        df: 包含close列的DataFrame
        timeperiod: 计算周期
        nbdev: 标准差倍数

    返回:
        DataFrame: 添加了STDDEV列的DataFrame
    """
    timeperiod = validate_period('timeperiod', timeperiod)
    nbdev = validate_bandwidth('nbdev', nbdev)
    result = validated_copy(df, ['close'])
    try:
        close = result['close']

        if TALIB_AVAILABLE:
            result['STDDEV'] = pd.Series(
                talib.STDDEV(close.values, timeperiod=timeperiod, nbdev=nbdev),
                index=close.index
            )
        else:
            # 使用pandas实现
            # Population std (ddof=0) like TA-Lib STDDEV/BBANDS
            stddev = close.rolling(window=timeperiod).std(ddof=0) * nbdev

            result['STDDEV'] = stddev

    except ValueError:
        raise
    except Exception as e:
        # 返回全NaN
        result['STDDEV'] = pd.Series([float('nan')] * len(result), index=result.index)

    return result
