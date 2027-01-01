"""
JIT加速的技术指标计算
统一的技术指标JIT优化模块，提供高性能的技术指标计算
"""

import numpy as np
from numba import njit, prange
from typing import Tuple, Dict, Any
import hashlib
import time

# 指标缓存:有界LRU+字节预算,进出深拷贝防活引用毒化
from collections import OrderedDict as _OrderedDict
_indicator_cache = _OrderedDict()
_cache_bytes = 0
_CACHE_MAX_ENTRIES = 256
_CACHE_MAX_BYTES = 64 * 1024 * 1024
_cache_lock = None
try:
    import threading
    _cache_lock = threading.Lock()
except ImportError:
    _cache_lock = None

def _value_nbytes(value) -> int:
    if isinstance(value, tuple):
        return sum(_value_nbytes(v) for v in value)
    return int(getattr(value, 'nbytes', 0) or 0)

def _copy_value(value):
    if isinstance(value, tuple):
        return tuple(_copy_value(v) for v in value)
    return value.copy() if hasattr(value, 'copy') else value

def _get_cache_key(data: 'np.ndarray', indicator_type: str, params: Dict[str, Any]) -> str:
    """生成缓存键(dtype/shape入键,同字节不同dtype/shape不串号)"""
    arr = np.asarray(data)
    data_hash = hashlib.md5(arr.tobytes(), usedforsecurity=False).hexdigest()
    params_str = str(sorted(params.items()))
    return f"{indicator_type}_{arr.dtype.str}_{arr.shape}_{data_hash}_{params_str}"

def _get_from_cache(cache_key: str) -> Any:
    if _cache_lock is None:
        v = _indicator_cache.get(cache_key)
        return _copy_value(v) if v is not None else None
    with _cache_lock:
        v = _indicator_cache.get(cache_key)
        if v is None:
            return None
        _indicator_cache.move_to_end(cache_key)
        return _copy_value(v)

def _set_cache(cache_key: str, value: Any):
    global _cache_bytes
    nbytes = _value_nbytes(value)
    if nbytes > _CACHE_MAX_BYTES:
        return
    stored = _copy_value(value)
    if _cache_lock is None:
        _indicator_cache[cache_key] = stored
        return
    with _cache_lock:
        if cache_key in _indicator_cache:
            _cache_bytes -= _value_nbytes(_indicator_cache[cache_key])
        _indicator_cache[cache_key] = stored
        _indicator_cache.move_to_end(cache_key)
        _cache_bytes += nbytes
        while _indicator_cache and (len(_indicator_cache) > _CACHE_MAX_ENTRIES
                                     or _cache_bytes > _CACHE_MAX_BYTES):
            _k, _v = _indicator_cache.popitem(last=False)
            _cache_bytes -= _value_nbytes(_v)
        if _cache_bytes < 0:
            _cache_bytes = 0

def clear_indicator_cache():
    global _cache_bytes
    if _cache_lock is None:
        _indicator_cache.clear(); _cache_bytes = 0; return
    with _cache_lock:
        _indicator_cache.clear(); _cache_bytes = 0

def get_cache_stats() -> Dict[str, Any]:
    if _cache_lock is None:
        return {'cache_size': len(_indicator_cache), 'cache_bytes': _cache_bytes,
                'cache_enabled': False}
    with _cache_lock:
        return {'cache_size': len(_indicator_cache), 'cache_bytes': _cache_bytes,
                'cache_enabled': True}

@njit(cache=True)
def calculate_sma_jit(prices: 'np.ndarray', period: int) -> 'np.ndarray':
    """
    计算简单移动平均（JIT优化版 - 滑动窗口O(n)）
    Args:
        prices: 价格数组
        period: 计算周期

    Returns:
        移动平均数组
    """
    n = len(prices)
    sma = np.full(n, np.nan, dtype=np.float64)  # warmup NaN, not 0

    if period <= 0 or n < period:
        return sma

    # NaN 毒化防护: 滑动和遇 NaN 旧版永久 NaN。维护窗口内 NaN 计数,
    # 含 NaN 的窗口输出 NaN, NaN 移出窗口后恢复。
    running_sum = 0.0
    nan_count = 0
    for i in range(period):
        if np.isnan(prices[i]) or np.isinf(prices[i]):
            nan_count += 1
        else:
            running_sum += prices[i]
    if nan_count == 0:
        sma[period - 1] = running_sum / period
    for i in range(period, n):
        out_v = prices[i - period]
        if np.isnan(out_v) or np.isinf(out_v):
            nan_count -= 1
        else:
            running_sum -= out_v
        in_v = prices[i]
        if np.isnan(in_v) or np.isinf(in_v):
            nan_count += 1
        else:
            running_sum += in_v
        if nan_count == 0:
            sma[i] = running_sum / period
    return sma

@njit(cache=True)
def calculate_ema_jit(prices: 'np.ndarray', period: int) -> 'np.ndarray':
    """
    计算指数移动平均（JIT优化版）
    Args:
        prices: 价格数组
        period: 计算周期

    Returns:
        指数移动平均数组
    """
    n = len(prices)
    ema = np.full(n, np.nan, dtype=np.float64)
    if n == 0 or period <= 0:
        return ema
    multiplier = 2.0 / (period + 1.0)

    # R6: warmup bars are NaN (seeded internally), not tradable values.
    state = np.nan
    valid = 0
    for i in range(n):
        if np.isnan(prices[i]) or np.isinf(prices[i]):
            continue  # 非有限 bar 输出 NaN, 状态不毒化
        if np.isnan(state):
            state = prices[i]
        else:
            state = (prices[i] - state) * multiplier + state
        valid += 1
        if valid >= period:
            ema[i] = state
    return ema

@njit(cache=True)
def calculate_rsi_jit(prices: 'np.ndarray', period: int = 14) -> 'np.ndarray':
    """
    计算RSI指标（JIT优化版 - 合并循环+消除冗余SMA）
    Args:
        prices: 价格数组
        period: 计算周期

    Returns:
        RSI数组
    """
    n = len(prices)
    rsi = np.full(n, np.nan, dtype=np.float64)  # warmup NaN, not 0

    if period <= 0 or n < period + 1:
        return rsi

    # 流式 Wilder: NaN delta 跳过不毒化 (旧版 gains/losses 含 NaN 后 avg 永久 NaN);
    # 种子取前 period 个有效 delta。
    avg_gain = 0.0
    avg_loss = 0.0
    seed_count = 0
    seeded = False
    for i in range(1, n):
        if np.isnan(prices[i]) or np.isinf(prices[i]) or np.isnan(prices[i - 1]) or np.isinf(prices[i - 1]):
            continue
        delta = prices[i] - prices[i - 1]
        gain = delta if delta > 0 else 0.0
        loss = -delta if delta < 0 else 0.0
        if not seeded:
            avg_gain += gain; avg_loss += loss; seed_count += 1
            if seed_count < period:
                continue
            avg_gain /= period; avg_loss /= period; seeded = True
        else:
            avg_gain = (avg_gain * (period - 1) + gain) / period
            avg_loss = (avg_loss * (period - 1) + loss) / period
        if avg_loss == 0.0:
            rsi[i] = 100.0 if avg_gain > 0.0 else 50.0
        elif avg_gain == 0.0:
            rsi[i] = 0.0
        else:
            rsi[i] = 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))
    return rsi

@njit(cache=True)
def calculate_macd_jit(prices: 'np.ndarray', fast_period: int = 12, slow_period: int = 26, signal_period: int = 9) -> Tuple['np.ndarray', 'np.ndarray', 'np.ndarray']:
    """
    计算MACD指标（JIT优化版）
    Args:
        prices: 价格数组
        fast_period: 快速EMA周期
        slow_period: 慢速EMA周期
        signal_period: 信号线周期

    Returns:
        (MACD, Signal, Histogram)
    """
    if fast_period <= 0 or slow_period <= 0 or signal_period <= 0 or fast_period >= slow_period:
        _nan = np.full(len(prices), np.nan, dtype=np.float64)
        return _nan, _nan.copy(), _nan.copy()
    fast_ema = calculate_ema_jit(prices, fast_period)
    slow_ema = calculate_ema_jit(prices, slow_period)
    macd = fast_ema - slow_ema
    # signal EMA over the valid MACD segment only
    signal = np.full(len(prices), np.nan, dtype=np.float64)
    _start = slow_period - 1
    if len(prices) > _start:
        _seg = calculate_ema_jit(macd[_start:], signal_period)
        signal[_start:] = _seg
    histogram = 2.0 * (macd - signal)
    _warm = slow_period + signal_period - 2
    if _warm > 0:
        macd[:_warm] = np.nan
        signal[:_warm] = np.nan
        histogram[:_warm] = np.nan
    return macd, signal, histogram

@njit(cache=True)
def calculate_bollinger_bands_jit(prices: 'np.ndarray', period: int = 20, num_std: float = 2.0) -> Tuple['np.ndarray', 'np.ndarray', 'np.ndarray']:
    """布林带:前缀和O(n)(原O(n*period)逐窗重算);含NaN窗口输出NaN。"""
    n = len(prices)
    upper = np.full(n, np.nan, dtype=np.float64)
    middle = np.full(n, np.nan, dtype=np.float64)
    lower = np.full(n, np.nan, dtype=np.float64)
    if period <= 0 or n < period or np.isnan(num_std) or np.isinf(num_std) or num_std < 0:
        return upper, middle, lower
    # 平移基准(首个有限价)降前缀和相消;方差平移不变
    ref = 0.0
    for i in range(n):
        if not (np.isnan(prices[i]) or np.isinf(prices[i])):
            ref = prices[i]; break
    pref = np.zeros(n + 1, dtype=np.float64)
    pref_sq = np.zeros(n + 1, dtype=np.float64)
    pref_nan = np.zeros(n + 1, dtype=np.int64)
    for i in range(n):
        v = prices[i]
        if np.isnan(v) or np.isinf(v):
            pref[i + 1] = pref[i]; pref_sq[i + 1] = pref_sq[i]
            pref_nan[i + 1] = pref_nan[i] + 1
        else:
            dv = v - ref
            pref[i + 1] = pref[i] + dv
            pref_sq[i + 1] = pref_sq[i] + dv * dv
            pref_nan[i + 1] = pref_nan[i]
    for i in range(period - 1, n):
        lo = i - period + 1
        if pref_nan[i + 1] - pref_nan[lo] > 0:
            continue
        ssum = pref[i + 1] - pref[lo]
        mean_d = ssum / period
        mean = ref + mean_d
        if period > 1:
            var = (pref_sq[i + 1] - pref_sq[lo] - ssum * mean_d) / (period - 1)
            if var < 0.0:
                # 超浮点容忍的负方差=数值不稳定,未评估不钳假零波动
                if var < -1e-9 * (1.0 + (pref_sq[i + 1] - pref_sq[lo]) / period):
                    continue
                var = 0.0
            std = np.sqrt(var)
        else:
            std = 0.0
        middle[i] = mean
        upper[i] = mean + num_std * std
        lower[i] = mean - num_std * std
    return upper, middle, lower

@njit(cache=True)
def calculate_atr_jit(high: 'np.ndarray', low: 'np.ndarray', close: 'np.ndarray', period: int = 14) -> 'np.ndarray':
    """
    计算平均真实波幅（JIT优化版）
    Args:
        high: 最高价数组
        low: 最低价数组
        close: 收盘价数组
        period: 计算周期

    Returns:
        ATR数组
    """
    n = len(close)
    atr = np.full(n, np.nan, dtype=np.float64)
    if period <= 0:
        return atr
    # 流式 Wilder ATR: NaN TR 跳过 (旧版 atr[i-1] NaN 后永久 NaN)
    state = 0.0
    seed_count = 0
    seeded = False
    for i in range(1, n):
        if np.isnan(high[i]) or np.isinf(high[i]) or np.isnan(low[i]) or np.isinf(low[i]) or np.isnan(close[i]) or np.isinf(close[i]) or np.isnan(close[i - 1]) or np.isinf(close[i - 1]):
            continue
        tr = max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1]))
        if not seeded:
            state += tr; seed_count += 1
            if seed_count < period:
                continue
            state /= period; seeded = True
        else:
            state = (state * (period - 1) + tr) / period
        atr[i] = state
    return atr

@njit(cache=True)
def _rolling_min_max(high, low, period):
    """单调队列滚动最高/最低O(n);窗口含NaN/Inf输出NaN。"""
    n = len(high)
    rmax = np.full(n, np.nan, dtype=np.float64)
    rmin = np.full(n, np.nan, dtype=np.float64)
    if period <= 0 or n < period:
        return rmax, rmin
    dq_max = np.empty(n, dtype=np.int64)
    dq_min = np.empty(n, dtype=np.int64)
    head_max = 0; tail_max = 0; head_min = 0; tail_min = 0
    bad = 0
    for i in range(n):
        hv = high[i]; lv = low[i]
        if np.isnan(hv) or np.isinf(hv) or np.isnan(lv) or np.isinf(lv):
            bad += 1
        else:
            while tail_max > head_max and high[dq_max[tail_max - 1]] <= hv:
                tail_max -= 1
            dq_max[tail_max] = i; tail_max += 1
            while tail_min > head_min and low[dq_min[tail_min - 1]] >= lv:
                tail_min -= 1
            dq_min[tail_min] = i; tail_min += 1
        out = i - period
        if out >= 0:
            if np.isnan(high[out]) or np.isinf(high[out]) or np.isnan(low[out]) or np.isinf(low[out]):
                bad -= 1
        while tail_max > head_max and dq_max[head_max] <= out:
            head_max += 1
        while tail_min > head_min and dq_min[head_min] <= out:
            head_min += 1
        if i >= period - 1 and bad == 0 and tail_max > head_max and tail_min > head_min:
            rmax[i] = high[dq_max[head_max]]
            rmin[i] = low[dq_min[head_min]]
    return rmax, rmin

@njit(cache=True)
def calculate_stochastic_jit(high: 'np.ndarray', low: 'np.ndarray', close: 'np.ndarray', k_period: int = 14, d_period: int = 3, smooth_period: int = 3) -> Tuple['np.ndarray', 'np.ndarray']:
    """随机指标:单调队列O(n);平窗中性50,含NaN窗口NaN。
    smooth_period>1 时对K做SMA平滑(慢速随机)后再算D;原参数被忽略是假配置。"""
    n = len(close)
    k = np.full(n, np.nan, dtype=np.float64)
    d = np.full(n, np.nan, dtype=np.float64)
    if k_period <= 0 or d_period <= 0 or smooth_period <= 0 or n < k_period:
        return k, d
    rmax, rmin = _rolling_min_max(high, low, k_period)
    for i in range(k_period - 1, n):
        if np.isnan(rmax[i]) or np.isnan(close[i]):
            continue
        if rmax[i] == rmin[i]:
            k[i] = 50.0
        else:
            k[i] = 100.0 * (close[i] - rmin[i]) / (rmax[i] - rmin[i])
    if smooth_period > 1:
        _ks = np.full(n, np.nan, dtype=np.float64)
        _run = 0.0; _bad = 0
        for i in range(n):
            if np.isnan(k[i]):
                _bad += 1
            else:
                _run += k[i]
            _out = i - smooth_period
            if _out >= 0:
                if np.isnan(k[_out]):
                    _bad -= 1
                else:
                    _run -= k[_out]
            if i >= smooth_period - 1 and _bad == 0:
                _ks[i] = _run / smooth_period
        k = _ks
    pref = np.zeros(n + 1, dtype=np.float64)
    pref_nan = np.zeros(n + 1, dtype=np.int64)
    for i in range(n):
        if np.isnan(k[i]):
            pref[i + 1] = pref[i]; pref_nan[i + 1] = pref_nan[i] + 1
        else:
            pref[i + 1] = pref[i] + k[i]; pref_nan[i + 1] = pref_nan[i]
    for i in range(k_period + d_period - 2, n):
        lo = i - d_period + 1
        if pref_nan[i + 1] - pref_nan[lo] == 0:
            d[i] = (pref[i + 1] - pref[lo]) / d_period
    return k, d

@njit(cache=True)
def calculate_williams_r_jit(high: 'np.ndarray', low: 'np.ndarray', close: 'np.ndarray', period: int = 14) -> 'np.ndarray':
    """Williams %R:单调队列O(n);平窗中性-50。"""
    n = len(close)
    williams_r = np.full(n, np.nan, dtype=np.float64)
    if period <= 0 or n < period:
        return williams_r
    rmax, rmin = _rolling_min_max(high, low, period)
    for i in range(period - 1, n):
        if np.isnan(rmax[i]) or np.isnan(close[i]):
            continue
        if rmax[i] == rmin[i]:
            williams_r[i] = -50.0
        else:
            williams_r[i] = -100.0 * (rmax[i] - close[i]) / (rmax[i] - rmin[i])
    return williams_r

@njit(cache=True)
def batch_calculate_indicators_jit(prices: 'np.ndarray', high: 'np.ndarray', low: 'np.ndarray', close: 'np.ndarray', indicators: list) -> Dict[str, 'np.ndarray']:
    """
    批量计算技术指标（JIT优化版）
    Args:
        prices: 价格数组
        high: 最高价数组
        low: 最低价数组
        close: 收盘价数组
        indicators: 要计算的指标列表

    Returns:
        包含所有计算结果的字典
    """
    results = {}
    
    if 'sma' in indicators:
        results['sma'] = calculate_sma_jit(prices, 20)
    
    if 'ema' in indicators:
        results['ema'] = calculate_ema_jit(prices, 20)
    
    if 'rsi' in indicators:
        results['rsi'] = calculate_rsi_jit(prices, 14)
    
    if 'macd' in indicators:
        macd, signal, hist = calculate_macd_jit(prices)
        results['macd'] = macd
        results['macd_signal'] = signal
        results['macd_hist'] = hist
    
    if 'bollinger' in indicators:
        upper, middle, lower = calculate_bollinger_bands_jit(prices)
        results['bb_upper'] = upper
        results['bb_middle'] = middle
        results['bb_lower'] = lower
    
    if 'atr' in indicators:
        results['atr'] = calculate_atr_jit(high, low, close)
    
    if 'stochastic' in indicators:
        k, d = calculate_stochastic_jit(high, low, close)
        results['stoch_k'] = k
        results['stoch_d'] = d
    
    if 'williams_r' in indicators:
        results['williams_r'] = calculate_williams_r_jit(high, low, close)
    
    return results

def calculate_sma_with_cache(prices: 'np.ndarray', period: int = 20, use_cache: bool = True) -> 'np.ndarray':
    """
    计算简单移动平均（带缓存）

    Args:
        prices: 价格数组
        period: 计算周期
        use_cache: 是否使用缓存

    Returns:
        移动平均数组
    """
    from core.bool_parsing import strict_bool as _sb; use_cache=_sb(use_cache)
    if use_cache:
        cache_key = _get_cache_key(prices, 'sma', {'period': period})
        cached_result = _get_from_cache(cache_key)
        if cached_result is not None:
            return cached_result
    
    result = calculate_sma_jit(prices, period)
    
    if use_cache:
        _set_cache(cache_key, result)
    
    return result

def calculate_rsi_with_cache(prices: 'np.ndarray', period: int = 14, use_cache: bool = True) -> 'np.ndarray':
    """
    计算RSI指标（带缓存版）
    Args:
        prices: 价格数组
        period: 计算周期
        use_cache: 是否使用缓存

    Returns:
        RSI数组
    """
    from core.bool_parsing import strict_bool as _sb; use_cache=_sb(use_cache)
    if use_cache:
        cache_key = _get_cache_key(prices, 'rsi', {'period': period})
        cached_result = _get_from_cache(cache_key)
        if cached_result is not None:
            return cached_result
    
    result = calculate_rsi_jit(prices, period)
    
    if use_cache:
        _set_cache(cache_key, result)
    
    return result

def calculate_macd_with_cache(prices: 'np.ndarray', fast_period: int = 12, slow_period: int = 26, signal_period: int = 9, use_cache: bool = True) -> Tuple['np.ndarray', 'np.ndarray', 'np.ndarray']:
    """
    计算MACD指标（带缓存版）
    Args:
        prices: 价格数组
        fast_period: 快速EMA周期
        slow_period: 慢速EMA周期
        signal_period: 信号线周期
        use_cache: 是否使用缓存

    Returns:
        (MACD, Signal, Histogram)
    """
    from core.bool_parsing import strict_bool as _sb; use_cache=_sb(use_cache)
    if use_cache:
        cache_key = _get_cache_key(prices, 'macd', {'fast': fast_period, 'slow': slow_period, 'signal': signal_period})
        cached_result = _get_from_cache(cache_key)
        if cached_result is not None:
            return cached_result
    
    result = calculate_macd_jit(prices, fast_period, slow_period, signal_period)
    
    if use_cache:
        _set_cache(cache_key, result)
    
    return result

def benchmark_indicators_performance(prices: 'np.ndarray', high: 'np.ndarray', low: 'np.ndarray', close: 'np.ndarray', iterations: int = 100) -> Dict[str, float]:
    """
    基准测试JIT加速的性能提升

    Args:
        prices: 价格数组
        high: 最高价数组
        low: 最低价数组
        close: 收盘价数组
        iterations: 测试迭代次数

    Returns:
        性能提升统计
    """
    import time
    
    # 测试RSI
    start = time.time()
    for _ in range(iterations):
        _ = calculate_rsi_jit(prices, 14)
    jit_time = time.time() - start
    
    # 测试MACD
    start = time.time()
    for _ in range(iterations):
        _ = calculate_macd_jit(prices)
    macd_jit_time = time.time() - start
    
    return {
        'rsi_jit_time': jit_time,
        'macd_jit_time': macd_jit_time,
        'iterations': iterations
    }
