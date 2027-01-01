"""
FactorWeave-Quant 指标算法模块
提供技术指标计算功能，支持ta-lib和自定义实现

Indicator conventions (single source; library/data_calculations delegate):
- RSI: Wilder seeding, first value at index `n`, warmup NaN, flat -> 50,
  all-gain -> 100, all-loss -> 0. (TA-Lib branch kept; it seeds the same
  way except flat series, normalised below.)
- MACD: EMA adjust=False (recursive, Chinese-software style); histogram
  = 2*(DIF-DEA) everywhere, including the TA-Lib branch.
- KDJ: RSV over `n` bars (warmup NaN), K/D seeded at 50 with alpha=1/m
  recursion. Never TA-Lib STOCH (SMA smoothing != KDJ EMA smoothing, so
  results used to change with TA-Lib availability).
"""
try:
    from loguru import logger
except ImportError:  # headless: indicators must import without loguru
    import logging
    logger = logging.getLogger(__name__)

import numpy as np
import pandas as pd
from functools import lru_cache
import importlib

logger = logger

# 尝试导入ta-lib
try:
    talib = importlib.import_module('talib')
    TALIB_AVAILABLE = True
    logger.info("Ta-lib 库可用")
except ImportError:
    talib = None
    TALIB_AVAILABLE = False
    logger.warning("Ta-lib 库不可用，使用自定义实现")


# 渲染判组唯一来源（R282 统一 left_panel/middle_panel 判组口径）：
# 这些指标在 indicator_mixin 有专门渲染分支（MA/MACD/RSI/BOLL + 本地 KDJ），
# 其余一律走 TA-Lib 通用分支（talib 组）。
# 注意：CCI/OBV 不在此列（R242 起有意改走 talib 组 + TA-Lib 直算），
# left_panel 的 UI 分组（type）与渲染判组无关，事件只传递指标名。
BUILTIN_INDICATORS = frozenset({'MA', 'MACD', 'RSI', 'BOLL', 'KDJ'})


def get_talib_real_indicator_list():
    """获取Ta-lib指标列表（动态枚举：TA-Lib支持哪些图表指标就展示哪些，随TA-Lib版本自动扩展）

    R264 由硬编码46个改为动态枚举 talib.get_functions()：
    - 排除形态识别（CDL*，由形态识别系统处理）
    - 排除不适合图表叠加的非分析类（数学运算/数学变换/统计/周期/价格变换/MAVP）
    保留 Overlap/Momentum/Volume/Volatility/部分统计类 = 图表指标全集（约59个）。
    计算端 TALIB_OUTPUT_MAP（unified_indicator_service.py）已同步覆盖该全集，
    新增TA-Lib函数时：若属于保留类会自动进入列表，计算端补一行输出映射即可。
    """
    if TALIB_AVAILABLE and talib:
        try:
            # 不适合图表叠加的指标（Math/Stat/Cycle/PriceTransform/MAVP）
            excluded = {
                # Math Operators（数值运算，非行情分析指标）
                'ADD', 'DIV', 'MAX', 'MAXINDEX', 'MIN', 'MININDEX', 'MINMAX',
                'MINMAXINDEX', 'MULT', 'SUB', 'SUM',
                # Math Transform（数学变换）
                'ACOS', 'ASIN', 'ATAN', 'CEIL', 'COS', 'COSH', 'EXP', 'FLOOR',
                'LN', 'LOG10', 'SIN', 'SINH', 'SQRT', 'TAN', 'TANH',
                # Statistic Functions（统计类保留 LINEARREG*/STDDEV/TSF/VAR，排除双输入 BETA/CORREL）
                'BETA', 'CORREL',
                # Cycle Indicators（周期类，HT_TRENDLINE 已在 Overlap 中保留）
                'HT_DCPERIOD', 'HT_DCPHASE', 'HT_PHASOR', 'HT_SINE', 'HT_TRENDMODE',
                # Price Transform（价格变换，非分析指标）
                'AVGPRICE', 'MEDPRICE', 'TYPPRICE', 'WCLPRICE',
                # MAVP 需要周期数组参数，UI 无法配置
                'MAVP',
            }
            funcs = [f for f in talib.get_functions()
                     if not f.startswith('CDL') and f not in excluded]
            # R6: 扩展版 TA-Lib (250 函数含 SWAK_*/AC/AO 等) 会让列表
            # 出现计算端无输出映射的指标 (能选不能算)。列表只展示
            # TALIB_OUTPUT_MAP 已覆盖的指标, 保证能选必能算。
            try:
                from core.unified_indicator_service import TALIB_OUTPUT_MAP
                funcs = [f for f in funcs if f in TALIB_OUTPUT_MAP]
            except Exception:
                pass
            return funcs
        except Exception as e:
            logger.error(f"获取Ta-lib指标列表失败: {e}")

    # 返回默认指标列表
    return [
        'SMA', 'EMA', 'MACD', 'RSI', 'STOCH', 'BBANDS',
        'CCI', 'ADX', 'WILLR', 'MOM', 'ROC'
    ]


def get_talib_category():
    """获取Ta-lib指标分类"""
    return {
        'Overlap Studies': [
            'BBANDS', 'DEMA', 'EMA', 'HT_TRENDLINE', 'KAMA', 'MA', 'MAMA',
            'MAVP', 'MIDPOINT', 'MIDPRICE', 'SAR', 'SAREXT', 'SMA', 'T3',
            'TEMA', 'TRIMA', 'WMA'
        ],
        'Momentum Indicators': [
            'ADX', 'ADXR', 'APO', 'AROON', 'AROONOSC', 'BOP', 'CCI', 'CMO',
            'DX', 'MACD', 'MACDEXT', 'MACDFIX', 'MFI', 'MINUS_DI', 'MINUS_DM',
            'MOM', 'PLUS_DI', 'PLUS_DM', 'PPO', 'ROC', 'ROCP', 'ROCR',
            'ROCR100', 'RSI', 'STOCH', 'STOCHF', 'STOCHRSI', 'TRIX', 'ULTOSC', 'WILLR'
        ],
        'Volume Indicators': [
            'AD', 'ADOSC', 'OBV'
        ],
        'Volatility Indicators': [
            'ATR', 'NATR', 'TRANGE'
        ],
        'Price Transform': [
            'AVGPRICE', 'MEDPRICE', 'TYPPRICE', 'WCLPRICE'
        ]
    }

# --- MA ---


def calc_ma(close: pd.Series, n: int) -> pd.Series:
    """计算移动平均线，优先用ta-lib，自动回退pandas实现"""
    try:
        if not isinstance(close, pd.Series):
            raise TypeError("calc_ma: close参数必须为pd.Series类型")
        if TALIB_AVAILABLE and talib:
            return pd.Series(talib.MA(close.values, timeperiod=n), index=close.index, name=f"MA{n}")
        else:
            return close.rolling(window=n).mean().rename(f"MA{n}")
    except Exception as e:
        logger.error(f"计算MA指标失败: {e}")
        return pd.Series([float('nan')] * len(close), index=close.index, name=f"MA{n}")

# --- MACD ---


def calc_macd(close: pd.Series, fast=12, slow=26, signal=9):
    """计算MACD指标"""
    if any(isinstance(x,bool) or not isinstance(x,int) or x<=0 for x in (fast,slow,signal)) or fast>=slow:
        raise ValueError('MACD周期须正int且fast<slow')
    try:
        if not isinstance(close, pd.Series):
            raise TypeError("calc_macd: close参数必须为pd.Series类型")
        if any(isinstance(x,bool) or not isinstance(x,int) or x<=0 for x in (fast,slow,signal)) or fast>=slow:
            raise ValueError('MACD周期须正int且fast<slow')
        _v=close.astype('float64').values
        if np.isinf(_v).any() or (np.isfinite(_v)&(_v<=0)).any():
            raise ValueError('MACD价格须有限正数(NaN暖机除外)')

        if TALIB_AVAILABLE and talib:
            macd, macdsignal, macdhist = talib.MACD(
                close.values.astype('float64'), fastperiod=fast,
                slowperiod=slow, signalperiod=signal)
            idx = close.index
            return (pd.Series(macd, index=idx, name="MACD"),
                    pd.Series(macdsignal, index=idx, name="MACD_signal"),
                    # TA-Lib hist is DIF-DEA; app convention is 2*(DIF-DEA)
                    pd.Series(2.0 * macdhist, index=idx, name="MACD_hist"))
        else:
            # Recursive EMA (adjust=False), matching Chinese software and
            # the JIT core; adjust=True weighted history differently.
            ema_fast = close.ewm(span=fast, adjust=False).mean()
            ema_slow = close.ewm(span=slow, adjust=False).mean()
            macd = ema_fast - ema_slow
            signal_line = macd.ewm(span=signal, adjust=False).mean()
            histogram = 2.0 * (macd - signal_line)
            _warm = slow + signal - 2  # TA-Lib warmup parity
            for _s in (macd, signal_line, histogram): _s.iloc[:_warm] = float('nan')
            return (macd.rename("MACD"),
                    signal_line.rename("MACD_signal"),
                    histogram.rename("MACD_hist"))
    except Exception as e:
        logger.error(f"计算MACD指标失败: {e}")
        idx = close.index if isinstance(close, pd.Series) else None
        empty_series = pd.Series([float('nan')] * len(close), index=idx)
        return (empty_series.rename("MACD"),
                empty_series.rename("MACD_signal"),
                empty_series.rename("MACD_hist"))

# --- RSI ---


def calc_rsi(close: pd.Series, n: int = 14) -> pd.Series:
    """计算RSI指标"""
    try:
        if not isinstance(close, pd.Series):
            raise TypeError("calc_rsi: close参数必须为pd.Series类型")

        if isinstance(n,bool) or not isinstance(n,int) or n <= 0:
            raise ValueError(f"RSI period must be positive int: {n}")
        values = close.astype('float64').values
        if np.isinf(values).any() or (np.isfinite(values)&(values<=0)).any():
            return pd.Series(np.full(len(values),np.nan),index=close.index,name=f"RSI{n}")
        out = np.full(len(values), np.nan)
        if len(values) > n:
            deltas = np.diff(values)
            gains = np.where(deltas > 0, deltas, np.where(np.isnan(deltas), np.nan, 0.0))
            losses = np.where(deltas < 0, -deltas, np.where(np.isnan(deltas), np.nan, 0.0))
            # Wilder seeding: SMA of first n deltas, then recursion.
            # (ewm-from-bar-1 gave a value at bar 1 from a single delta.)
            # R6: seed after the last NaN in the warmup window; a single
            # NaN previously poisoned ~30 bars via NaN averages.
            _nan_idx = np.where(np.isnan(values[:n+1]))[0]
            _start = int(_nan_idx[-1]) if len(_nan_idx) else 0
            if len(values) <= _start + n:
                return pd.Series(out, index=close.index, name=f"RSI{n}")
            avg_gain = float(np.nanmean(gains[_start:_start+n]))
            avg_loss = float(np.nanmean(losses[_start:_start+n]))
            for i in range(_start + n, len(values)):
                if np.isnan(values[i]) or np.isnan(values[i-1]):
                    continue  # NaN bar: output NaN, Wilder state untouched
                if i > _start + n and not np.isnan(gains[i-1]):
                    avg_gain = (avg_gain * (n - 1) + gains[i - 1]) / n
                    avg_loss = (avg_loss * (n - 1) + losses[i - 1]) / n
                if avg_loss == 0.0:
                    out[i] = 100.0 if avg_gain > 0.0 else np.nan  # 平盘无方向未评估,不中性50
                elif avg_gain == 0.0:
                    out[i] = 0.0
                else:
                    out[i] = 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
        return pd.Series(out, index=close.index, name=f"RSI{n}")
    except Exception as e:
        logger.error(f"计算RSI指标失败: {e}")
        return pd.Series([float('nan')] * len(close), index=close.index, name=f"RSI{n}")

# --- BOLL (single source; population std like TA-Lib) ---
def calc_boll(close: pd.Series, n: int = 20, p: float = 2.0):
    """布林带单源实现: 中轨=SMA, 带宽=p*总体标准差(ddof=0)。
    旧多实现混用 ddof=1(pandas默认)/ddof=0(TA-Lib), 同数据带宽漂移。"""
    if not isinstance(close, pd.Series):
        raise TypeError("calc_boll: close参数必须为pd.Series类型")
    if n <= 0:
        raise ValueError(f"BOLL period must be > 0: {n}")
    mid = close.rolling(window=n).mean()
    std = close.rolling(window=n).std(ddof=0)
    return (mid.rename("BOLL_mid"), (mid + p * std).rename("BOLL_upper"),
            (mid - p * std).rename("BOLL_lower"))


# --- KDJ ---


def calc_kdj(high: pd.Series, low: pd.Series, close: pd.Series, n: int = 9, m1: int = 3, m2: int = 3):
    """
    统一的KDJ指标计算函数（优先使用ta-lib，自动回退纯pandas实现）

    参数:
        high: 最高价序列
        low: 最低价序列
        close: 收盘价序列
        n: RSV计算周期（默认9）
        m1: K值平滑周期（默认3）
        m2: D值平滑周期（默认3）

    返回:
        Tuple[pd.Series, pd.Series, pd.Series]: (K, D, J) 序列
    """
    try:
        if n <= 0 or m1 <= 0 or m2 <= 0:
            raise ValueError(f"KDJ periods must be > 0: {n}/{m1}/{m2}")
        # Chinese KDJ: RSV, then K/D EMA recursion seeded at 50.
        # Not TA-Lib STOCH: its SMA smoothing gave different K/D whenever
        # TA-Lib happened to be installed.
        lowest_low = low.rolling(window=n).min()
        highest_high = high.rolling(window=n).max()
        denom = highest_high - lowest_low
        rsv = pd.Series(np.nan, index=close.index, dtype='float64')
        valid = denom.notna() & (denom != 0)
        rsv.loc[valid] = (100.0 * (close[valid] - lowest_low[valid])
                          / denom[valid])
        rsv.loc[denom == 0] = 50.0  # flat window: neutral RSV
        k_vals = np.full(len(close), np.nan)
        d_vals = np.full(len(close), np.nan)
        k_prev = d_prev = 50.0
        rsv_arr = rsv.values
        for i in range(len(close)):
            if np.isnan(rsv_arr[i]):
                continue  # warmup stays NaN; seed untouched
            k_prev = (1.0 - 1.0 / m1) * k_prev + rsv_arr[i] / m1
            d_prev = (1.0 - 1.0 / m2) * d_prev + k_prev / m2
            k_vals[i], d_vals[i] = k_prev, d_prev
        k = pd.Series(k_vals, index=close.index, name='K')
        d = pd.Series(d_vals, index=close.index, name='D')
        j = (3 * k - 2 * d).rename('J')
        return k, d, j
    except Exception as e:
        logger.error(f"计算KDJ指标失败: {e}")
        empty_series = pd.Series([float('nan')] * len(close), index=close.index)
        return (empty_series.rename('K'),
                empty_series.rename('D'),
                empty_series.rename('J'))


def calc_kdj_dataframe(df: pd.DataFrame, n: int = 9, m1: int = 3, m2: int = 3) -> pd.DataFrame:
    """
    统一的KDJ指标计算函数 - DataFrame输入/输出版本
    内部调用calc_kdj实现

    参数:
        df: 包含high、low、close列的DataFrame
        n: RSV计算周期（默认9）
        m1: K值平滑周期（默认3）
        m2: D值平滑周期（默认3）

    返回:
        DataFrame: 原始df加K、D、J列
    """
    k, d, j = calc_kdj(df['high'], df['low'], df['close'], n=n, m1=m1, m2=m2)
    result = df.copy()
    result['K'] = k
    result['D'] = d
    result['J'] = j
    return result


def calc_kdj_dict(high: pd.Series, low: pd.Series, close: pd.Series,
                  window: int = 9, k_smooth: int = 3, d_smooth: int = 3) -> dict:
    """
    统一的KDJ指标计算函数 - 字典输出版本
    内部调用calc_kdj实现

    参数:
        high: 最高价序列
        low: 最低价序列
        close: 收盘价序列
        window: RSV计算周期（默认9）
        k_smooth: K值平滑周期（默认3）
        d_smooth: D值平滑周期（默认3）

    返回:
        Dict[str, pd.Series]: {'K': ..., 'D': ..., 'J': ...}
    """
    k, d, j = calc_kdj(high, low, close, n=window, m1=k_smooth, m2=d_smooth)
    return {'K': k, 'D': d, 'J': j}


# 导出函数列表
__all__ = [
    'get_talib_real_indicator_list',
    'get_talib_category',
    'calc_ma',
    'calc_macd',
    'calc_rsi',
    'calc_boll',
    'calc_kdj',
    'calc_kdj_dataframe',
    'calc_kdj_dict',
    'TALIB_AVAILABLE'
]