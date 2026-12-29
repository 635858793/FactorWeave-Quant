#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
指标适配器
用于将旧的指标计算接口适配到新的指标计算服务
"""

from loguru import logger
from core.unified_indicator_service import (
    get_unified_service,
    calculate_indicator,
    get_indicator_metadata,
    get_all_indicators_metadata,
    get_indicators_by_category,
    INDICATOR_ALIASES
)
from core.indicators.library.trends import calculate_ma
from core.indicators.library.oscillators import calculate_macd, calculate_rsi
import os
import sys
import pandas as pd
import numpy as np
from typing import Dict, List, Any, Optional, Union, Tuple

# 添加项目根目录到Python路径
sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..')))

# Loguru 日志配置已在全局配置中设置，无需额外配置


def ensure_float64_array(data: Union[pd.Series, np.ndarray, list]) -> np.ndarray:
    """
    确保数据转换为float64类型的numpy数组，用于TA-Lib函数调用
    
    TA-Lib的C实现要求所有输入数据必须是双精度浮点数（double/float64）类型。
    如果输入数据类型不正确（如int32, int64, object等），会抛出"input array type is not double"错误。
    
    Args:
        data: 输入数据，可以是pandas Series、numpy数组或列表
        
    Returns:
        np.ndarray: 转换为float64类型的numpy数组
        
    Examples:
        >>> close_prices = pd.Series([100, 101, 102], dtype='int64')
        >>> float_prices = ensure_float64_array(close_prices)
        >>> float_prices.dtype
        dtype('float64')
    """
    try:
        if isinstance(data, pd.Series):
            # pandas Series -> numpy array -> float64
            return data.values.astype(np.float64)
        elif isinstance(data, np.ndarray):
            # numpy array -> float64
            return data.astype(np.float64)
        elif isinstance(data, (list, tuple)):
            # list/tuple -> numpy array -> float64
            return np.array(data, dtype=np.float64)
        else:
            # 其他类型尝试转换
            logger.warning(f"未知数据类型 {type(data)}，尝试转换为float64数组")
            return np.asarray(data, dtype=np.float64)
    except Exception as e:
        logger.error(f"数据类型转换失败: {e}，数据类型: {type(data)}")
        raise ValueError(f"无法将数据转换为float64数组: {e}")


def prepare_talib_inputs(kdata: pd.DataFrame, required_inputs: List[str]) -> List[np.ndarray]:
    """
    从K线数据中准备TA-Lib函数所需的输入数组
    
    自动提取所需的列（如open, high, low, close, volume）并确保转换为float64类型。
    
    Args:
        kdata: K线数据DataFrame，必须包含required_inputs中指定的列
        required_inputs: 需要的输入列名列表，如['high', 'low', 'close', 'volume']
        
    Returns:
        List[np.ndarray]: 转换为float64类型的numpy数组列表
        
    Raises:
        ValueError: 如果kdata中缺少必要的列
        
    Examples:
        >>> kdata = pd.DataFrame({'high': [100, 101], 'low': [99, 100], 'close': [100, 101], 'volume': [1000, 1100]})
        >>> inputs = prepare_talib_inputs(kdata, ['high', 'low', 'close', 'volume'])
        >>> len(inputs)
        4
        >>> all(arr.dtype == np.float64 for arr in inputs)
        True
    """
    try:
        result = []
        for input_name in required_inputs:
            if input_name not in kdata.columns:
                raise ValueError(f"K线数据缺少必要列: {input_name}")
            
            # 转换为float64数组
            input_array = ensure_float64_array(kdata[input_name])
            result.append(input_array)
            
            logger.debug(f"准备TA-Lib输入 {input_name}: dtype={input_array.dtype}, shape={input_array.shape}")
        
        return result
    except Exception as e:
        logger.error(f"准备TA-Lib输入数据失败: {e}")
        raise

def get_indicator_english_name(name: str) -> str:
    """
    根据中文指标名称获取英文名称

    Args:
        name: 中文指标名称

    Returns:
        英文指标名称
    """
    try:
        all_metadata = get_all_indicators_metadata()

        # 检查metadata的数据类型
        if isinstance(all_metadata, list):
            # 如果是列表格式（来自unified_indicator_service）
            for indicator_metadata in all_metadata:
                if indicator_metadata.get('display_name') == name or indicator_metadata.get('name') == name:
                    return indicator_metadata.get('english_name', name)
        elif isinstance(all_metadata, dict):
            # 如果是字典格式（来自indicator_service）
            for indicator_name, indicator_metadata in all_metadata.items():
                if indicator_metadata.get('display_name') == name:
                    return indicator_name
        else:
            logger.info(f"警告：unexpected metadata type: {type(all_metadata)}")

        # 如果没有找到匹配的指标，尝试直接映射
        name_mapping = {
            "移动平均线": "MA",
            "指数移动平均": "EMA",
            "布林带": "BBANDS",
            "相对强弱指标": "RSI",
            "随机指标": "STOCH",
            "MACD指标": "MACD",
            "指数平滑异同移动平均线": "MACD",
            "威廉指标": "WILLR",
            "平均方向指数": "ADX",
            "商品通道指数": "CCI",
            "动量指标": "MOM",
            "变动率": "ROC",
            "平均真实范围": "ATR"
        }

        if name in name_mapping:
            return name_mapping[name]

        # 如果仍然没有找到，返回原名称
        return name

    except Exception as e:
        logger.info(f"获取指标英文名称失败: {e}")
        # 使用备用映射
        backup_mapping = {
            "移动平均线": "MA",
            "相对强弱指标": "RSI",
            "布林带": "BBANDS",
            "MACD指标": "MACD"
        }
        return backup_mapping.get(name, name)

def calc_talib_indicator(name: str, df: pd.DataFrame, params: Optional[Dict[str, Any]] = None) -> pd.DataFrame:
    """
    计算指标的适配函数，兼容旧的 calc_talib_indicator 接口

    参数:
        name: 指标名称
        df: 输入DataFrame，包含OHLCV数据
        params: 计算参数，如果为None则使用默认参数

    返回:
        DataFrame: 添加了指标列的DataFrame
    """
    try:
        return calculate_indicator(name, df, params)
    except Exception as e:
        logger.error(f"计算指标 {name} 时发生错误: {str(e)}")
        return df

def calc_ma(close: pd.Series, n: int) -> pd.Series:
    """
    计算MA指标的适配函数，兼容旧的 calc_ma 接口

    参数:
        close: 收盘价序列
        n: 周期

    返回:
        Series: MA序列
    """
    # 构造一个临时DataFrame
    df = pd.DataFrame({'close': close})

    # 直接使用新的指标算法库
    result = calculate_ma(df, timeperiod=n)

    # 返回MA序列
    if 'MA' in result.columns:
        return result['MA']
    else:
        return pd.Series([float('nan')] * len(close), index=close.index, name=f"MA{n}")

def calc_macd(close: pd.Series, fast=12, slow=26, signal=9) -> Tuple[pd.Series, pd.Series, pd.Series]:
    """
    计算MACD指标的适配函数，兼容旧的 calc_macd 接口

    参数:
        close: 收盘价序列
        fast: 快速EMA周期
        slow: 慢速EMA周期
        signal: 信号线周期

    返回:
        Tuple[Series, Series, Series]: MACD, Signal, Histogram
    """
    # 构造一个临时DataFrame
    df = pd.DataFrame({'close': close})

    # 直接使用新的指标算法库
    result = calculate_macd(df, fastperiod=fast,
                            slowperiod=slow, signalperiod=signal)

    # 返回MACD序列
    if 'MACD' in result.columns and 'MACDSignal' in result.columns and 'MACDHist' in result.columns:
        return (
            result['MACD'],
            result['MACDSignal'],
            result['MACDHist']
        )
    else:
        # 返回全NaN序列
        return (
            pd.Series([float('nan')] * len(close),
                      index=close.index, name="MACD"),
            pd.Series([float('nan')] * len(close),
                      index=close.index, name="MACD_signal"),
            pd.Series([float('nan')] * len(close),
                      index=close.index, name="MACD_hist")
        )

def calc_rsi(close: pd.Series, n=14) -> pd.Series:
    """
    计算RSI指标的适配函数，兼容旧的 calc_rsi 接口

    参数:
        close: 收盘价序列
        n: 周期

    返回:
        Series: RSI序列
    """
    # 构造一个临时DataFrame
    df = pd.DataFrame({'close': close})

    # 直接使用新的指标算法库
    result = calculate_rsi(df, timeperiod=n)

    # 返回RSI序列
    if 'RSI' in result.columns:
        return result['RSI']
    else:
        return pd.Series([float('nan')] * len(close), index=close.index, name=f"RSI{n}")

def calc_kdj(df: pd.DataFrame, n=9, m1=3, m2=3) -> Tuple[pd.Series, pd.Series, pd.Series]:
    """
    计算KDJ指标的适配函数（委托给统一实现core.indicators.indicators_algorithm.calc_kdj）

    参数:
        df: 输入DataFrame，包含high, low, close列
        n: K值周期
        m1: K值平滑周期
        m2: D值平滑周期

    返回:
        Tuple[Series, Series, Series]: K, D, J
    """
    from core.indicators.indicators_algorithm import calc_kdj as _calc_kdj
    return _calc_kdj(df['high'], df['low'], df['close'], n=n, m1=m1, m2=m2)

def calc_boll(close: pd.Series, n=20, p=2) -> Tuple[pd.Series, pd.Series, pd.Series]:
    """
    计算布林带指标的适配函数，兼容旧的 calc_boll 接口

    参数:
        close: 收盘价序列
        n: 周期
        p: 标准差倍数

    返回:
        Tuple[Series, Series, Series]: 中轨, 上轨, 下轨
    """
    # 构造一个临时DataFrame
    df = pd.DataFrame({'close': close})

    # 调用新的指标计算服务
    result = calculate_indicator('BBANDS', df, {
        'timeperiod': n,
        'nbdevup': p,
        'nbdevdn': p
    })

    # 返回布林带序列
    if 'BBMiddle' in result.columns and 'BBUpper' in result.columns and 'BBLower' in result.columns:
        return (
            result['BBMiddle'],
            result['BBUpper'],
            result['BBLower']
        )
    else:
        # 返回全NaN序列
        return (
            pd.Series([float('nan')] * len(close),
                      index=close.index, name="BOLL_mid"),
            pd.Series([float('nan')] * len(close),
                      index=close.index, name="BOLL_upper"),
            pd.Series([float('nan')] * len(close),
                      index=close.index, name="BOLL_lower")
        )

def calc_atr(df: pd.DataFrame, n=14) -> pd.Series:
    """
    计算ATR指标的适配函数，兼容旧的 calc_atr 接口

    参数:
        df: 输入DataFrame，包含high, low, close列
        n: 周期

    返回:
        Series: ATR序列
    """
    # 调用新的指标计算服务
    result = calculate_indicator('ATR', df, {'timeperiod': n})

    # 返回ATR序列
    if 'ATR' in result.columns:
        return result['ATR']
    else:
        return pd.Series([float('nan')] * len(df), index=df.index, name=f"ATR{n}")

def calc_obv(df: pd.DataFrame) -> pd.Series:
    """
    计算OBV指标的适配函数，兼容旧的 calc_obv 接口

    参数:
        df: 输入DataFrame，包含close, volume列

    返回:
        Series: OBV序列
    """
    # 调用新的指标计算服务
    result = calculate_indicator('OBV', df, {})

    # 返回OBV序列
    if 'OBV' in result.columns:
        return result['OBV']
    else:
        return pd.Series([float('nan')] * len(df), index=df.index, name="OBV")

def calc_cci(df: pd.DataFrame, n=14) -> pd.Series:
    """
    计算CCI指标的适配函数，兼容旧的 calc_cci 接口

    参数:
        df: 输入DataFrame，包含high, low, close列
        n: 周期

    返回:
        Series: CCI序列
    """
    # 调用新的指标计算服务
    result = calculate_indicator('CCI', df, {'timeperiod': n})

    # 返回CCI序列
    if 'CCI' in result.columns:
        return result['CCI']
    else:
        return pd.Series([float('nan')] * len(df), index=df.index, name=f"CCI{n}")

def calc_wr(df: pd.DataFrame, n=14) -> pd.Series:
    """
    计算Williams %R指标的适配函数

    参数:
        df: 输入DataFrame，包含high, low, close列
        n: 周期

    返回:
        Series: Williams %R序列
    """
    result = calculate_indicator('WILLR', df, {'timeperiod': n})

    if 'WILLR' in result.columns:
        return result['WILLR']
    else:
        return pd.Series([float('nan')] * len(df), index=df.index, name=f"WR{n}")

def get_talib_indicator_list() -> List[str]:
    """
    获取TA-Lib指标列表

    返回:
        List[str]: TA-Lib指标名称列表
    """
    try:
        # 尝试从新的指标系统获取
        all_metadata = get_all_indicators_metadata()

        # 检查返回的数据类型
        if isinstance(all_metadata, list):
            # 如果是列表格式（来自统一指标服务）
            # 获取技术指标，排除形态类
            talib_indicators = []
            for item in all_metadata:
                if item.get('is_builtin', True):
                    # 通过分类判断是否为形态指标
                    category = item.get('category', item.get('category_name', ''))
                    if category != '形态类':
                        indicator_name = item.get('display_name', item.get('name', ''))
                        if indicator_name:
                            talib_indicators.append(indicator_name)
        elif isinstance(all_metadata, dict):
            # 如果是字典格式（来自旧指标服务）
            talib_indicators = [name for name, meta in all_metadata.items()
                                if meta.get('is_builtin', True)]
        else:
            talib_indicators = []

        if talib_indicators:
            return sorted(talib_indicators)

        # 如果没有获取到，返回默认列表
        logger.warning("未获取到TA-Lib指标，使用默认列表")
        return [
            'MA', 'EMA', 'MACD', 'RSI', 'BBANDS', 'KDJ', 'CCI', 'ATR', 'OBV',
            'STOCH', 'WILLR', 'ROC', 'MOM', 'ADX', 'SAR', 'TRIX', 'MFI'
        ]

    except Exception as e:
        logger.error(f"获取TA-Lib指标列表失败: {e}")
        return ['MA', 'EMA', 'MACD', 'RSI', 'BBANDS']

def get_indicator_category_by_name(name: str) -> str:
    """
    根据指标名称获取指标分类

    参数:
        name: 指标名称

    返回:
        str: 指标分类
    """
    # 获取指标元数据
    metadata = get_indicator_metadata(name)

    # 如果指标不存在，返回"其他"
    if not metadata:
        return "其他"

    # 根据分类ID获取分类名称
    category_id = metadata.get('category_id', 6)  # 默认为"其他"

    # 分类ID到中文名称的映射
    category_map = {
        1: "趋势类",
        2: "震荡类",
        3: "成交量类",
        4: "波动性类",
        5: "形态类",
        6: "其他"
    }

    return category_map.get(category_id, "其他")

def get_talib_chinese_name(english_name: str) -> str:
    """
    获取TA-Lib指标的中文名称

    参数:
        english_name: 指标英文名称

    返回:
        str: 指标中文名称
    """
    # 获取指标元数据
    metadata = get_indicator_metadata(english_name)

    if metadata and 'display_name' in metadata:
        return metadata['display_name']

    # 如果没有找到，使用默认映射
    chinese_name_map = {
        'MA': '移动平均线',
        'SMA': '简单移动平均',
        'EMA': '指数移动平均',
        'WMA': '加权移动平均',
        'DEMA': '双重指数移动平均',
        'TEMA': '三重指数移动平均',
        'TRIMA': '三角移动平均',
        'KAMA': '考夫曼自适应移动平均',
        'MAMA': 'MESA自适应移动平均',
        'T3': '三重平滑移动平均',
        'MACD': 'MACD指标',
        'MACDEXT': 'MACD扩展',
        'MACDFIX': 'MACD修正',
        'RSI': '相对强弱指标',
        'BBANDS': '布林带',
        'BOLL': '布林带',  # 别名
        'KDJ': 'KDJ随机指标',
        'CCI': '商品通道指标',
        'ATR': '平均真实波幅',
        'NATR': '归一化平均真实波幅',
        'OBV': '能量潮指标',
        'STOCH': '随机震荡指标',
        'STOCHF': '快速随机指标',
        'STOCHRSI': 'RSI随机指标',
        'WILLR': '威廉指标',
        'ROC': '变动率指标',
        'ROCP': '变动率百分比',
        'ROCR': '变动率比率',
        'ROCR100': '变动率比率100',
        'MOM': '动量指标',
        'ADX': '平均方向性指标',
        'ADXR': '平均方向性指标均值',
        'APO': '绝对价格震荡',
        'AROON': '阿隆指标',
        'AROONOSC': '阿隆震荡',
        'BOP': '力量平衡',
        'CMO': '钱德动量',
        'DX': '方向性指标',
        'PLUS_DI': '正向方向指标',
        'MINUS_DI': '负向方向指标',
        'PLUS_DM': '正向方向变动',
        'MINUS_DM': '负向方向变动',
        'PPO': '价格动量指标',
        'TRIX': '三重指数平滑',
        'ULTOSC': '终极震荡指标',
        'SAR': '抛物线指标',
        'SAREXT': '抛物线扩展',
        'AD': '积累分布线',
        'ADOSC': '佳庆线',
        'MFI': '资金流量指标',
        'HT_TRENDLINE': '希尔伯特趋势线',
        'MIDPOINT': '中点价格',
        'MIDPRICE': '中间价',
        'LINEARREG': '线性回归',
        'LINEARREG_ANGLE': '线性回归角度',
        'LINEARREG_INTERCEPT': '线性回归截距',
        'LINEARREG_SLOPE': '线性回归斜率',
        'STDDEV': '标准差',
        'TSF': '时间序列预测',
        'VAR': '方差',
        'SWAK_2PHP': 'SWAK_2PHP指标',
        'SWAK_BP': 'SWAK_BP指标',
        'SWAK_HP': 'SWAK_HP指标',
        'CUMSUM': '累积和',
        'AC': '加速震荡',
        'AO': '动量震荡',
        'ASI': '累积摆动',
        'CG': '重心指标',
        'CHOP': '震荡指数',
        'CHOPTR': 'CHOPTR指标',
        'CMOU': 'CMOU指标',
        'COPPOCK': '科波克曲线',
        'CRSI': 'CRSI指标',
        'CTI': 'CTI指标',
        'DOSC': 'DOSC指标',
        'DPO': '去趋势价格震荡',
        'ER': 'ER指标',
        'ERI': 'ERI指标',
        'FISHER': '费雪变换',
        'FOSC': 'FOSC指标',
        'FRACTAL': '分形',
        'GATOR': '鳄鱼震荡',
        'IBS': 'IBS指标',
        'IMI': 'IMI指标',
        'KST': 'KST指标',
        'KSTEXT': 'KSTEXT指标',
        'MACDV': 'MACDV指标',
        'PSO': 'PSO指标',
        'PSY': '心理线',
        'QSTICK': 'QSTICK指标',
        'SI': 'SI指标',
        'SMI': 'SMI指标',
        'SQZMOM': 'SQZMOM指标',
        'STC': 'STC指标',
        'TSI': 'TSI指标',
        'VHF': 'VHF指标',
        'VORTEX': 'VORTEX指标',
        'WAD': 'WAD指标',
        'WAVETREND': 'WAVETREND指标',
        'ACCBANDS': 'ACCBANDS指标',
        'ALLIGATOR': '鳄鱼线',
        'ALMA': 'ALMA指标',
        'CE': 'CE指标',
        'CKSP': 'CKSP指标',
        'CPR': 'CPR指标',
        'DONCHIAN': '唐奇安通道',
        'FRAMA': 'FRAMA指标',
        'HMA': '船体均线',
        'ICHIMOKU': '一目均衡',
        'KC': '肯特纳通道',
        'MAENV': 'MAENV指标',
        'MCGD': 'MCGD指标',
        'RMA': 'RMA指标',
        'SSF': 'SSF指标',
        'SUPERTREND': '超级趋势',
        'SWAK_BUTTER': 'SWAK_BUTTER指标',
        'SWAK_GAUSS': 'SWAK_GAUSS指标',
        'VIDYA': 'VIDYA指标',
        'VWMA': 'VWMA指标',
        'ZIGZAG': '之字转向',
        'ZLEMA': 'ZLEMA指标',
        'AVGDEV': 'AVGDEV指标',
        'HA': '平均K线',
        'KURTOSIS': '峰度',
        'MEDIAN': '中位数',
        'PERCENTILE': 'PERCENTILE指标',
        'PERCENTRANK': 'PERCENTRANK指标',
        'SHARPE': '夏普比率',
        'SKEW': '偏度',
        'SORTINO': '索提诺比率',
        'ADR': 'ADR指标',
        'BBW': 'BBW指标',
        'CVI': 'CVI指标',
        'MASSI': 'MASSI指标',
        'PERCENTB': 'PERCENTB指标',
        'ROGERSSATCHELL': 'ROGERSSATCHELL指标',
        'RVI': 'RVI指标',
        'RVIR': 'RVIR指标',
        'ULCER': 'ULCER指标',
        'ULCER_ROLL': 'ULCER_ROLL指标',
        'CMF': '蔡金资金流',
        'EFI': 'EFI指标',
        'EMV': '简易波动',
        'KVO': 'KVO指标',
        'MARKETFI': 'MARKETFI指标',
        'NVI': '负成交量',
        'PVI': '正成交量',
        'PVO': 'PVO指标',
        'PVT': '价量趋势',
        'RVOL': 'RVOL指标',
        'VWAP': '成交量加权均价',
    }

    return chinese_name_map.get(english_name.upper(), english_name)

_MATYPE_CHOICES = ['SMA', 'EMA', 'WMA', 'DEMA', 'TEMA', 'TRIMA', 'KAMA', 'MAMA', 'T3']

# R282: TA-Lib 指标参数兜底配置（DB indicator_parameters 表无记录时使用，
# 覆盖 KAMA/MAMA/TEMA 等 42 项未种子指标，参数契约与 middle_panel._TALIB_DEFAULT_PARAMS 对齐）。
_FALLBACK_INDICATOR_CONFIGS: Dict[str, Dict[str, Any]] = {
    'MA': {'name': 'MA', 'display_name': '移动平均线', 'description': '简单移动平均线',
           'params': {'timeperiod': {'desc': '周期', 'default': 20, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'SMA': {'name': 'SMA', 'display_name': '简单移动平均', 'description': '简单移动平均线',
            'params': {'timeperiod': {'desc': '周期', 'default': 20, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'EMA': {'name': 'EMA', 'display_name': '指数移动平均', 'description': '指数移动平均线',
            'params': {'timeperiod': {'desc': '周期', 'default': 30, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'WMA': {'name': 'WMA', 'display_name': '加权移动平均', 'description': '加权移动平均线',
            'params': {'timeperiod': {'desc': '周期', 'default': 30, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'DEMA': {'name': 'DEMA', 'display_name': '双重指数移动平均', 'description': '双重指数移动平均线',
             'params': {'timeperiod': {'desc': '周期', 'default': 30, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'TEMA': {'name': 'TEMA', 'display_name': '三重指数移动平均', 'description': '三重指数移动平均线',
             'params': {'timeperiod': {'desc': '周期', 'default': 30, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'TRIMA': {'name': 'TRIMA', 'display_name': '三角移动平均', 'description': '三角移动平均线',
              'params': {'timeperiod': {'desc': '周期', 'default': 30, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'KAMA': {'name': 'KAMA', 'display_name': '考夫曼自适应移动平均', 'description': '考夫曼自适应移动平均线',
             'params': {'timeperiod': {'desc': '效率比周期', 'default': 10, 'min': 1, 'max': 1000, 'type': 'int'},
                        'fastlimit': {'desc': '快速平滑常数', 'default': 0.666, 'min': 0.01, 'max': 1.0, 'type': 'float'},
                        'slowlimit': {'desc': '慢速平滑常数', 'default': 0.0645, 'min': 0.01, 'max': 1.0, 'type': 'float'}}},
    'MAMA': {'name': 'MAMA', 'display_name': 'MESA自适应移动平均', 'description': 'MESA自适应移动平均',
             'params': {'fastlimit': {'desc': '快速限制', 'default': 0.5, 'min': 0.01, 'max': 1.0, 'type': 'float'},
                        'slowlimit': {'desc': '慢速限制', 'default': 0.05, 'min': 0.01, 'max': 1.0, 'type': 'float'}}},
    'T3': {'name': 'T3', 'display_name': '三重平滑移动平均', 'description': '三重平滑移动平均线',
           'params': {'timeperiod': {'desc': '周期', 'default': 5, 'min': 1, 'max': 1000, 'type': 'int'},
                      'vfactor': {'desc': '成交量因子', 'default': 0.7, 'min': 0.0, 'max': 1.0, 'type': 'float'}}},
    'MACD': {'name': 'MACD', 'display_name': 'MACD指标', 'description': '移动平均收敛发散指标',
             'params': {'fastperiod': {'desc': '快速周期', 'default': 12, 'min': 1, 'max': 100, 'type': 'int'},
                        'slowperiod': {'desc': '慢速周期', 'default': 26, 'min': 1, 'max': 500, 'type': 'int'},
                        'signalperiod': {'desc': '信号周期', 'default': 9, 'min': 1, 'max': 100, 'type': 'int'}}},
    'MACDEXT': {'name': 'MACDEXT', 'display_name': 'MACD扩展', 'description': '可定制均线类型的MACD',
                'params': {'fastperiod': {'desc': '快速周期', 'default': 12, 'min': 1, 'max': 100, 'type': 'int'},
                           'fastmatype': {'desc': '快速均线类型', 'default': 0, 'type': 'choice', 'choices': _MATYPE_CHOICES},
                           'slowperiod': {'desc': '慢速周期', 'default': 26, 'min': 1, 'max': 500, 'type': 'int'},
                           'slowmatype': {'desc': '慢速均线类型', 'default': 0, 'type': 'choice', 'choices': _MATYPE_CHOICES},
                           'signalperiod': {'desc': '信号周期', 'default': 9, 'min': 1, 'max': 100, 'type': 'int'},
                           'signalmatype': {'desc': '信号均线类型', 'default': 0, 'type': 'choice', 'choices': _MATYPE_CHOICES}}},
    'MACDFIX': {'name': 'MACDFIX', 'display_name': 'MACD修正', 'description': 'MACD固定均线类型',
                'params': {'signalperiod': {'desc': '信号周期', 'default': 9, 'min': 1, 'max': 100, 'type': 'int'}}},
    'RSI': {'name': 'RSI', 'display_name': '相对强弱指标', 'description': '相对强弱指标',
            'params': {'timeperiod': {'desc': '周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'STOCH': {'name': 'STOCH', 'display_name': '随机指标', 'description': '随机指标KD',
              'params': {'fastk_period': {'desc': '快速K周期', 'default': 5, 'min': 1, 'max': 100, 'type': 'int'},
                         'slowk_period': {'desc': '慢速K周期', 'default': 3, 'min': 1, 'max': 100, 'type': 'int'},
                         'slowk_matype': {'desc': '慢K均线类型', 'default': 0, 'type': 'choice', 'choices': _MATYPE_CHOICES},
                         'slowd_period': {'desc': '慢D周期', 'default': 3, 'min': 1, 'max': 100, 'type': 'int'},
                         'slowd_matype': {'desc': '慢D均线类型', 'default': 0, 'type': 'choice', 'choices': _MATYPE_CHOICES}}},
    'STOCHF': {'name': 'STOCHF', 'display_name': '快速随机指标', 'description': '快速随机指标',
               'params': {'fastk_period': {'desc': '快速K周期', 'default': 5, 'min': 1, 'max': 100, 'type': 'int'},
                          'fastd_period': {'desc': '快速D周期', 'default': 3, 'min': 1, 'max': 100, 'type': 'int'},
                          'fastd_matype': {'desc': '快速D均线类型', 'default': 0, 'type': 'choice', 'choices': _MATYPE_CHOICES}}},
    'STOCHRSI': {'name': 'STOCHRSI', 'display_name': 'RSI随机指标', 'description': 'RSI随机指标',
                 'params': {'timeperiod': {'desc': 'RSI周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'},
                            'fastk_period': {'desc': '快速K周期', 'default': 5, 'min': 1, 'max': 100, 'type': 'int'},
                            'fastd_period': {'desc': '快速D周期', 'default': 3, 'min': 1, 'max': 100, 'type': 'int'},
                            'fastd_matype': {'desc': '快速D均线类型', 'default': 0, 'type': 'choice', 'choices': _MATYPE_CHOICES}}},
    'BBANDS': {'name': 'BBANDS', 'display_name': '布林带', 'description': '布林带指标',
               'params': {'timeperiod': {'desc': '周期', 'default': 20, 'min': 1, 'max': 1000, 'type': 'int'},
                          'nbdevup': {'desc': '上带偏差', 'default': 2.0, 'min': 0.1, 'max': 10.0, 'type': 'float'},
                          'nbdevdn': {'desc': '下带偏差', 'default': 2.0, 'min': 0.1, 'max': 10.0, 'type': 'float'}}},
    'BOLL': {'name': 'BOLL', 'display_name': '布林带', 'description': '布林带指标',
             'params': {'timeperiod': {'desc': '周期', 'default': 5, 'min': 1, 'max': 1000, 'type': 'int'},
                        'nbdevup': {'desc': '上带倍数', 'default': 2.0, 'min': 0.1, 'max': 10.0, 'type': 'float'},
                        'nbdevdn': {'desc': '下带倍数', 'default': 2.0, 'min': 0.1, 'max': 10.0, 'type': 'float'}}},
    'ADX': {'name': 'ADX', 'display_name': '平均方向指数', 'description': '平均方向指数指标',
            'params': {'timeperiod': {'desc': '周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'ADXR': {'name': 'ADXR', 'display_name': '平均方向性指标均值', 'description': '平均方向性指标均值',
             'params': {'timeperiod': {'desc': '周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'APO': {'name': 'APO', 'display_name': '绝对价格震荡', 'description': '绝对价格震荡指标',
            'params': {'fastperiod': {'desc': '快速周期', 'default': 12, 'min': 1, 'max': 100, 'type': 'int'},
                       'slowperiod': {'desc': '慢速周期', 'default': 26, 'min': 1, 'max': 500, 'type': 'int'},
                       'matype': {'desc': '均线类型', 'default': 0, 'type': 'choice', 'choices': _MATYPE_CHOICES}}},
    'AROON': {'name': 'AROON', 'display_name': '阿隆指标', 'description': '阿隆指标',
              'params': {'timeperiod': {'desc': '周期', 'default': 25, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'AROONOSC': {'name': 'AROONOSC', 'display_name': '阿隆震荡', 'description': '阿隆震荡指标',
                 'params': {'timeperiod': {'desc': '周期', 'default': 25, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'ATR': {'name': 'ATR', 'display_name': '平均真实波幅', 'description': '平均真实波幅指标',
            'params': {'timeperiod': {'desc': '周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'NATR': {'name': 'NATR', 'display_name': '归一化平均真实波幅', 'description': '归一化平均真实波幅',
             'params': {'timeperiod': {'desc': '周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'TRANGE': {'name': 'TRANGE', 'display_name': '真实波幅', 'description': '真实波幅指标', 'params': {}},
    'CCI': {'name': 'CCI', 'display_name': '商品通道指数', 'description': '商品通道指数指标',
            'params': {'timeperiod': {'desc': '周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'CMO': {'name': 'CMO', 'display_name': '钱德动量', 'description': '钱德动量指标',
            'params': {'timeperiod': {'desc': '周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'DX': {'name': 'DX', 'display_name': '方向性指标', 'description': '方向性指标',
           'params': {'timeperiod': {'desc': '周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'PLUS_DI': {'name': 'PLUS_DI', 'display_name': '正向方向指标', 'description': '正向方向指标',
                'params': {'timeperiod': {'desc': '周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'MINUS_DI': {'name': 'MINUS_DI', 'display_name': '负向方向指标', 'description': '负向方向指标',
                 'params': {'timeperiod': {'desc': '周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'PLUS_DM': {'name': 'PLUS_DM', 'display_name': '正向方向变动', 'description': '正向方向变动',
                'params': {'timeperiod': {'desc': '周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'MINUS_DM': {'name': 'MINUS_DM', 'display_name': '负向方向变动', 'description': '负向方向变动',
                 'params': {'timeperiod': {'desc': '周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'PPO': {'name': 'PPO', 'display_name': '价格动量指标', 'description': '价格动量指标',
            'params': {'fastperiod': {'desc': '快线周期', 'default': 12, 'min': 1, 'max': 100, 'type': 'int'},
                       'slowperiod': {'desc': '慢线周期', 'default': 26, 'min': 1, 'max': 500, 'type': 'int'},
                       'matype': {'desc': '均线类型', 'default': 0, 'type': 'choice', 'choices': _MATYPE_CHOICES}}},
    'TRIX': {'name': 'TRIX', 'display_name': '三重指数平滑', 'description': '三重指数平滑指标',
             'params': {'timeperiod': {'desc': '周期', 'default': 30, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'ULTOSC': {'name': 'ULTOSC', 'display_name': '终极震荡指标', 'description': '终极震荡指标',
               'params': {'timeperiod1': {'desc': '周期1', 'default': 7, 'min': 1, 'max': 1000, 'type': 'int'},
                          'timeperiod2': {'desc': '周期2', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'},
                          'timeperiod3': {'desc': '周期3', 'default': 28, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'WILLR': {'name': 'WILLR', 'display_name': '威廉指标', 'description': '威廉指标',
              'params': {'timeperiod': {'desc': '周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'MOM': {'name': 'MOM', 'display_name': '动量指标', 'description': '动量指标',
            'params': {'timeperiod': {'desc': '周期', 'default': 10, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'ROC': {'name': 'ROC', 'display_name': '变动率指标', 'description': '变动率指标',
            'params': {'timeperiod': {'desc': '周期', 'default': 10, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'ROCP': {'name': 'ROCP', 'display_name': '变动率百分比', 'description': '变动率百分比',
             'params': {'timeperiod': {'desc': '周期', 'default': 10, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'ROCR': {'name': 'ROCR', 'display_name': '变动率比率', 'description': '变动率比率',
             'params': {'timeperiod': {'desc': '周期', 'default': 10, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'ROCR100': {'name': 'ROCR100', 'display_name': '变动率比率100', 'description': '变动率比率100',
                'params': {'timeperiod': {'desc': '周期', 'default': 10, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'AD': {'name': 'AD', 'display_name': '积累分布线', 'description': '积累分布线指标', 'params': {}},
    'ADOSC': {'name': 'ADOSC', 'display_name': '佳庆线', 'description': 'Chaikin A/D 振荡器指标',
              'params': {'fastperiod': {'desc': '快速周期', 'default': 3, 'min': 1, 'max': 50, 'type': 'int'},
                         'slowperiod': {'desc': '慢速周期', 'default': 10, 'min': 1, 'max': 100, 'type': 'int'}}},
    'OBV': {'name': 'OBV', 'display_name': '能量潮指标', 'description': '能量潮指标', 'params': {}},
    'MFI': {'name': 'MFI', 'display_name': '资金流量指标', 'description': '资金流量指标',
            'params': {'timeperiod': {'desc': '周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'BOP': {'name': 'BOP', 'display_name': '力量平衡', 'description': '力量平衡指标', 'params': {}},
    'HT_TRENDLINE': {'name': 'HT_TRENDLINE', 'display_name': '希尔伯特趋势线', 'description': '希尔伯特趋势线', 'params': {}},
    'MIDPOINT': {'name': 'MIDPOINT', 'display_name': '中点价格', 'description': '中点价格',
                 'params': {'timeperiod': {'desc': '周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'MIDPRICE': {'name': 'MIDPRICE', 'display_name': '中间价', 'description': '中间价',
                 'params': {'timeperiod': {'desc': '周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'LINEARREG': {'name': 'LINEARREG', 'display_name': '线性回归', 'description': '线性回归',
                  'params': {'timeperiod': {'desc': '周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'LINEARREG_ANGLE': {'name': 'LINEARREG_ANGLE', 'display_name': '线性回归角度', 'description': '线性回归角度',
                        'params': {'timeperiod': {'desc': '周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'LINEARREG_INTERCEPT': {'name': 'LINEARREG_INTERCEPT', 'display_name': '线性回归截距', 'description': '线性回归截距',
                            'params': {'timeperiod': {'desc': '周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'LINEARREG_SLOPE': {'name': 'LINEARREG_SLOPE', 'display_name': '线性回归斜率', 'description': '线性回归斜率',
                        'params': {'timeperiod': {'desc': '周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'STDDEV': {'name': 'STDDEV', 'display_name': '标准差', 'description': '标准差',
               'params': {'timeperiod': {'desc': '周期', 'default': 5, 'min': 1, 'max': 1000, 'type': 'int'},
                          'nbdev': {'desc': '偏差倍数', 'default': 1.0, 'min': 0.0, 'max': 10.0, 'type': 'float'}}},
    'TSF': {'name': 'TSF', 'display_name': '时间序列预测', 'description': '时间序列预测',
            'params': {'timeperiod': {'desc': '周期', 'default': 14, 'min': 1, 'max': 1000, 'type': 'int'}}},
    'VAR': {'name': 'VAR', 'display_name': '方差', 'description': '方差',
            'params': {'timeperiod': {'desc': '周期', 'default': 5, 'min': 1, 'max': 1000, 'type': 'int'},
                       'nbdev': {'desc': '偏差倍数', 'default': 1.0, 'min': 0.0, 'max': 10.0, 'type': 'float'}}},
    'SAR': {'name': 'SAR', 'display_name': '抛物线指标', 'description': '抛物线指标',
            'params': {'acceleration': {'desc': '加速因子', 'default': 0.02, 'min': 0.0, 'max': 1.0, 'type': 'float'},
                       'maximum': {'desc': '最大加速因子', 'default': 0.2, 'min': 0.0, 'max': 1.0, 'type': 'float'}}},
    'KDJ': {'name': 'KDJ', 'display_name': 'KDJ随机指标', 'description': 'KDJ随机指标',
            'params': {'fastk_period': {'desc': '快速K周期', 'default': 9, 'min': 1, 'max': 50, 'type': 'int'},
                       'slowk_period': {'desc': '慢速K周期', 'default': 3, 'min': 1, 'max': 50, 'type': 'int'},
                       'slowd_period': {'desc': '慢速D周期', 'default': 3, 'min': 1, 'max': 50, 'type': 'int'}}},
}


def get_indicator_params_config(english_name: str) -> Optional[Dict[str, Any]]:
    """
    获取指标参数配置

    参数:
        english_name: 指标英文名称

    返回:
        Dict[str, Any]: 指标参数配置，如果不存在则返回None
    """
    try:
        # 获取指标元数据
        metadata = get_indicator_metadata(english_name)

        if not metadata:
            # R282: DB 无记录（如 KAMA/MAMA/TEMA 等未种子指标）→ 兜底代码常量配置，
            # 修复参数对话框"无 tab/参数为空"问题（原来直接 return None 导致跳过）
            return _FALLBACK_INDICATOR_CONFIGS.get(english_name.upper())

        # 构建参数配置
        params_config = {}
        parameters = metadata.get('parameters', [])

        for param in parameters:
            if isinstance(param, dict):
                param_name = param.get('name', '')
                params_config[param_name] = {
                    'desc': param.get('display_name', param_name),
                    'default': param.get('default_value'),
                    'min': param.get('min_value'),
                    'max': param.get('max_value'),
                    'type': param.get('type', 'int')
                }
                # R245: 透传 choices（choice 类型参数如 matype 的枚举，供参数 UI 下拉框使用）
                if param.get('choices'):
                    params_config[param_name]['choices'] = param['choices']

        return {
            'name': english_name,
            'display_name': metadata.get('display_name', english_name),
            'description': metadata.get('description', ''),
            'params': params_config
        }

    except Exception as e:
        logger.error(f"获取指标 {english_name} 参数配置失败: {e}")
        return _FALLBACK_INDICATOR_CONFIGS.get(english_name.upper())

def get_indicator_default_params(indicator_name: str) -> dict:
    """
    获取指标默认参数

    参数:
        indicator_name: 指标名称

    返回:
        dict: 默认参数字典
    """
    # 获取参数配置
    config = get_indicator_params_config(indicator_name)

    # 提取默认值
    default_params = {}
    if config:
        for param_name, param_info in config.get("params", {}).items():
            default_params[param_name] = param_info.get("default")

    return default_params

def get_indicator_inputs(indicator_name: str) -> list:
    """
    获取指标所需的输入列

    参数:
        indicator_name: 指标名称

    返回:
        list: 输入列名列表
    """
    indicator_name = indicator_name.upper()

    # 处理指标别名
    try:
        indicator_aliases = INDICATOR_ALIASES if 'INDICATOR_ALIASES' in globals() else {}
    except (NameError, KeyError):
        indicator_aliases = {}

    if not indicator_aliases:
        # 导入INDICATOR_ALIASES
        try:
            from core.unified_indicator_service import INDICATOR_ALIASES as UNIFIED_ALIASES
            indicator_aliases = UNIFIED_ALIASES
        except ImportError:
            try:
                from core.indicator_service import INDICATOR_ALIASES as SERVICE_ALIASES
                indicator_aliases = SERVICE_ALIASES
            except ImportError:
                indicator_aliases = {}

    if indicator_aliases and indicator_name in indicator_aliases:
        indicator_name = indicator_aliases[indicator_name]

    # 预定义的输入映射 - 🔥 修复：补充所有缺失的TA-Lib指标输入映射（158个函数完整覆盖）
    input_mapping = {
        # ===== 趋势类指标 (Overlap Studies) =====
        'MA': ['close'],
        'SMA': ['close'],
        'EMA': ['close'],
        'DEMA': ['close'],
        'TEMA': ['close'],
        'WMA': ['close'],
        'TRIMA': ['close'],
        'KAMA': ['close'],
        'MAMA': ['close'],
        'T3': ['close'],
        'MAVP': ['close'],  # Moving Average with Variable Period
        'MACD': ['close'],
        'MACDEXT': ['close'],
        'MACDFIX': ['close'],
        'SAR': ['high', 'low'],
        'SAREXT': ['high', 'low'],

        # ===== 震荡类指标 (Momentum Indicators) =====
        'RSI': ['close'],
        'STOCHRSI': ['close'],
        'STOCH': ['high', 'low', 'close'],
        'STOCHF': ['high', 'low', 'close'],
        'CCI': ['high', 'low', 'close'],
        'CMO': ['close'],
        'WILLR': ['high', 'low', 'close'],
        'ULTOSC': ['high', 'low', 'close'],
        'BOP': ['open', 'high', 'low', 'close'],
        'MOM': ['close'],
        'ROC': ['close'],
        'ROCP': ['close'],
        'ROCR': ['close'],
        'ROCR100': ['close'],
        'APO': ['close'],
        'PPO': ['close'],

        # ===== 方向性指标 (Directional Movement) - 🔥 关键修复 =====
        'ADX': ['high', 'low', 'close'],
        'ADXR': ['high', 'low', 'close'],
        'DX': ['high', 'low', 'close'],
        'MINUS_DI': ['high', 'low', 'close'],
        'PLUS_DI': ['high', 'low', 'close'],
        'MINUS_DM': ['high', 'low'],
        'PLUS_DM': ['high', 'low'],

        # ===== Aroon指标系列 =====
        'AROON': ['high', 'low'],
        'AROONOSC': ['high', 'low'],

        # ===== 布林带相关 =====
        'BBANDS': ['close'],
        'BOLL': ['close'],

        # ===== 成交量类指标 (Volume Indicators) =====
        'OBV': ['close', 'volume'],
        'AD': ['high', 'low', 'close', 'volume'],
        'ADOSC': ['high', 'low', 'close', 'volume'],
        'MFI': ['high', 'low', 'close', 'volume'],
        'CMF': ['high', 'low', 'close', 'volume'],

        # ===== 波动性指标 (Volatility Indicators) =====
        'ATR': ['high', 'low', 'close'],
        'NATR': ['high', 'low', 'close'],
        'TRANGE': ['high', 'low', 'close'],

        # ===== KDJ随机指标 =====
        'KDJ': ['high', 'low', 'close'],

        # ===== 其他震荡/趋势指标 =====
        'TRIX': ['close'],
        'MESA': ['close'],

        # ===== Hilbert Transform系列 (Cycle Indicators) =====
        'HT_TRENDLINE': ['close'],
        'HT_SINE': ['close'],
        'HT_PHASOR': ['close'],
        'HT_DCPERIOD': ['close'],
        'HT_DCPHASE': ['close'],
        'HT_TRENDMODE': ['close'],

        # ===== 统计函数 (Statistic Functions) =====
        'BETA': ['close'],
        'CORREL': ['close'],
        'LINEARREG': ['close'],
        'LINEARREG_ANGLE': ['close'],
        'LINEARREG_INTERCEPT': ['close'],
        'LINEARREG_SLOPE': ['close'],
        'STDDEV': ['close'],
        'TSF': ['close'],
        'VAR': ['close'],

        # ===== 价格转换 (Price Transform) =====
        'AVGPRICE': ['open', 'high', 'low', 'close'],
        'MEDPRICE': ['high', 'low'],
        'MIDPOINT': ['close'],
        'MIDPRICE': ['high', 'low'],
        'TYPPRICE': ['high', 'low', 'close'],
        'WCLPRICE': ['high', 'low', 'close'],

        # ===== 数学转换 (Math Transform) =====
        'ACOS': ['close'],
        'ASIN': ['close'],
        'ATAN': ['close'],
        'CEIL': ['close'],
        'COS': ['close'],
        'COSH': ['close'],
        'EXP': ['close'],
        'FLOOR': ['close'],
        'LN': ['close'],
        'LOG10': ['close'],
        'SIN': ['close'],
        'SINH': ['close'],
        'SQRT': ['close'],
        'TAN': ['close'],
        'TANH': ['close'],

        # ===== 数学运算 (Math Operators) =====
        'ADD': ['close'],
        'DIV': ['close'],
        'MAX': ['close'],
        'MAXINDEX': ['close'],
        'MIN': ['close'],
        'MININDEX': ['close'],
        'MINMAX': ['close'],
        'MINMAXINDEX': ['close'],
        'MULT': ['close'],
        'SUB': ['close'],
        'SUM': ['close'],

        # ===== 形态识别 (Pattern Recognition) - 所有CDL函数都需要OHLC =====
        'CDL2CROWS': ['open', 'high', 'low', 'close'],
        'CDL3BLACKCROWS': ['open', 'high', 'low', 'close'],
        'CDL3INSIDE': ['open', 'high', 'low', 'close'],
        'CDL3LINESTRIKE': ['open', 'high', 'low', 'close'],
        'CDL3OUTSIDE': ['open', 'high', 'low', 'close'],
        'CDL3STARSINSOUTH': ['open', 'high', 'low', 'close'],
        'CDL3WHITESOLDIERS': ['open', 'high', 'low', 'close'],
        'CDLABANDONEDBABY': ['open', 'high', 'low', 'close'],
        'CDLADVANCEBLOCK': ['open', 'high', 'low', 'close'],
        'CDLBELTHOLD': ['open', 'high', 'low', 'close'],
        'CDLBREAKAWAY': ['open', 'high', 'low', 'close'],
        'CDLCLOSINGMARUBOZU': ['open', 'high', 'low', 'close'],
        'CDLCONCEALBABYSWALL': ['open', 'high', 'low', 'close'],
        'CDLCOUNTERATTACK': ['open', 'high', 'low', 'close'],
        'CDLDARKCLOUDCOVER': ['open', 'high', 'low', 'close'],
        'CDLDOJI': ['open', 'high', 'low', 'close'],
        'CDLDOJISTAR': ['open', 'high', 'low', 'close'],
        'CDLDRAGONFLYDOJI': ['open', 'high', 'low', 'close'],
        'CDLENGULFING': ['open', 'high', 'low', 'close'],
        'CDLEVENINGDOJISTAR': ['open', 'high', 'low', 'close'],
        'CDLEVENINGSTAR': ['open', 'high', 'low', 'close'],
        'CDLGAPSIDESIDEWHITE': ['open', 'high', 'low', 'close'],
        'CDLGRAVESTONEDOJI': ['open', 'high', 'low', 'close'],
        'CDLHAMMER': ['open', 'high', 'low', 'close'],
        'CDLHANGINGMAN': ['open', 'high', 'low', 'close'],
        'CDLHARAMI': ['open', 'high', 'low', 'close'],
        'CDLHARAMICROSS': ['open', 'high', 'low', 'close'],
        'CDLHIGHWAVE': ['open', 'high', 'low', 'close'],
        'CDLHIKKAKE': ['open', 'high', 'low', 'close'],
        'CDLHIKKAKEMOD': ['open', 'high', 'low', 'close'],
        'CDLHOMINGPIGEON': ['open', 'high', 'low', 'close'],
        'CDLIDENTICAL3CROWS': ['open', 'high', 'low', 'close'],
        'CDLINNECK': ['open', 'high', 'low', 'close'],
        'CDLINVERTEDHAMMER': ['open', 'high', 'low', 'close'],
        'CDLKICKING': ['open', 'high', 'low', 'close'],
        'CDLKICKINGBYLENGTH': ['open', 'high', 'low', 'close'],
        'CDLLADDERBOTTOM': ['open', 'high', 'low', 'close'],
        'CDLLONGLEGGEDDOJI': ['open', 'high', 'low', 'close'],
        'CDLLONGLINE': ['open', 'high', 'low', 'close'],
        'CDLMARUBOZU': ['open', 'high', 'low', 'close'],
        'CDLMATCHINGLOW': ['open', 'high', 'low', 'close'],
        'CDLMATHOLD': ['open', 'high', 'low', 'close'],
        'CDLMORNINGDOJISTAR': ['open', 'high', 'low', 'close'],
        'CDLMORNINGSTAR': ['open', 'high', 'low', 'close'],
        'CDLONNECK': ['open', 'high', 'low', 'close'],
        'CDLPIERCING': ['open', 'high', 'low', 'close'],
        'CDLRICKSHAWMAN': ['open', 'high', 'low', 'close'],
        'CDLRISEFALL3METHODS': ['open', 'high', 'low', 'close'],
        'CDLSEPARATINGLINES': ['open', 'high', 'low', 'close'],
        'CDLSHOOTINGSTAR': ['open', 'high', 'low', 'close'],
        'CDLSHORTLINE': ['open', 'high', 'low', 'close'],
        'CDLSPINNINGTOP': ['open', 'high', 'low', 'close'],
        'CDLSTALLEDPATTERN': ['open', 'high', 'low', 'close'],
        'CDLSTICKSANDWICH': ['open', 'high', 'low', 'close'],
        'CDLTAKURI': ['open', 'high', 'low', 'close'],
        'CDLTASUKIGAP': ['open', 'high', 'low', 'close'],
        'CDLTHRUSTING': ['open', 'high', 'low', 'close'],
        'CDLTRISTAR': ['open', 'high', 'low', 'close'],
        'CDLUNIQUE3RIVER': ['open', 'high', 'low', 'close'],
        'CDLUPSIDEGAP2CROWS': ['open', 'high', 'low', 'close'],
        'CDLXSIDEGAP3METHODS': ['open', 'high', 'low', 'close'],
    }

    if indicator_name in input_mapping:
        return input_mapping[indicator_name]

    # 尝试从数据库获取指标定义
    try:
        from db.models.indicator_models import IndicatorDatabase

        db_path = os.path.join(os.path.dirname(
            __file__), '..', 'data', 'indicators.sqlite')
        if os.path.exists(db_path):
            db = IndicatorDatabase(db_path)
            indicator = db.get_indicator_by_name(indicator_name)
            db.close()

            if indicator:
                # 根据指标实现判断输入
                for impl in indicator.implementations:
                    if impl.engine == 'talib':
                        # 大多数TA-Lib函数使用close
                        return ['close']
                    elif 'trends.calculate_' in impl.function_name:
                        if 'adx' in impl.function_name:
                            return ['high', 'low', 'close']
                        else:
                            return ['close']
                    elif 'oscillators.calculate_' in impl.function_name:
                        if 'kdj' in impl.function_name or 'stoch' in impl.function_name:
                            return ['high', 'low', 'close']
                        else:
                            return ['close']
                    elif 'volumes.calculate_' in impl.function_name:
                        return ['close', 'volume']
    except Exception as e:
        logger.warning(f"获取指标输入列失败: {str(e)}")

    # 默认返回close
    return ['close']

def get_all_indicators_by_category(use_chinese: bool = False) -> Dict[str, List[str]]:
    """
    获取按分类组织的所有指标列表，兼容旧接口

    参数:
        use_chinese: 是否使用中文分类名称

    返回:
        Dict[str, List[str]]: 分类名称到指标名称列表的映射
    """
    try:
        # 使用统一服务
        service = get_unified_service()
        categories = service.get_all_categories()

        result = {}
        for category in categories:
            category_key = category['display_name'] if use_chinese else category['name']
            indicators = service.get_indicators_by_category(category['name'])
            result[category_key] = [indicator['name'] for indicator in indicators]

        # 如果没有获取到指标，返回默认分类
        if not any(result.values()):
            logger.warning("未获取到指标数据，使用默认指标分类")
            if use_chinese:
                return {
                    "趋势类": ["MA", "EMA", "BBANDS", "SAR"],
                    "震荡类": ["RSI", "MACD", "STOCH", "CCI", "WILLR"],
                    "成交量类": ["OBV", "AD", "ADOSC"],
                    "波动性类": ["ATR", "NATR", "TRANGE"],
                    "其他": ["ROC", "MOM", "TRIX"]
                }
            else:
                return {
                    "trend": ["MA", "EMA", "BBANDS", "SAR"],
                    "oscillator": ["RSI", "MACD", "STOCH", "CCI", "WILLR"],
                    "volume": ["OBV", "AD", "ADOSC"],
                    "volatility": ["ATR", "NATR", "TRANGE"],
                    "other": ["ROC", "MOM", "TRIX"]
                }

        return result

    except Exception as e:
        logger.error(f"获取指标分类失败: {e}")
        # 返回默认分类
        if use_chinese:
            return {
                "趋势类": ["MA", "EMA", "MACD", "BBANDS"],
                "震荡类": ["RSI", "KDJ", "CCI"],
                "成交量类": ["OBV"],
                "其他": ["ATR", "ROC"]
            }
        else:
            return {
                "trend": ["MA", "EMA", "MACD", "BBANDS"],
                "oscillator": ["RSI", "KDJ", "CCI"],
                "volume": ["OBV"],
                "other": ["ATR", "ROC"]
            }
