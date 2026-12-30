"""
JIT加速的技术指标计算
统一的技术指标JIT优化模块，提供高性能的技术指标计算
"""

import numpy as np
from numba import njit, prange
from typing import Tuple, Dict, Any
import hashlib
import time

# 指标缓存
_indicator_cache = {}
_cache_lock = None
try:
    import threading
    _cache_lock = threading.Lock()
except ImportError:
    _cache_lock = None

def _get_cache_key(data: 'np.ndarray', indicator_type: str, params: Dict[str, Any]) -> str:
    """生成缓存键"""
    data_hash = hashlib.md5(data.tobytes(), usedforsecurity=False).hexdigest()
    params_str = str(sorted(params.items()))
    return f"{indicator_type}_{data_hash}_{params_str}"

def _get_from_cache(cache_key: str) -> Any:
    """从缓存获取结果"""
    if _cache_lock is None:
        return _indicator_cache.get(cache_key)
    
    with _cache_lock:
        return _indicator_cache.get(cache_key)

def _set_cache(cache_key: str, value: Any):
    """设置缓存"""
    if _cache_lock is None:
        _indicator_cache[cache_key] = value
        return
    
    with _cache_lock:
        _indicator_cache[cache_key] = value

def clear_indicator_cache():
    """清理指标缓存"""
    if _cache_lock is None:
        _indicator_cache.clear()
        return
    
    with _cache_lock:
        _indicator_cache.clear()

def get_cache_stats() -> Dict[str, Any]:
    """获取缓存统计信息"""
    if _cache_lock is None:
        return {
            'cache_size': len(_indicator_cache),
            'cache_enabled': False
        }
    
    with _cache_lock:
        return {
            'cache_size': len(_indicator_cache),
            'cache_enabled': True
        }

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
        if np.isnan(prices[i]):
            nan_count += 1
        else:
            running_sum += prices[i]
    if nan_count == 0:
        sma[period - 1] = running_sum / period
    for i in range(period, n):
        out_v = prices[i - period]
        if np.isnan(out_v):
            nan_count -= 1
        else:
            running_sum -= out_v
        in_v = prices[i]
        if np.isnan(in_v):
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
        if np.isnan(prices[i]):
            continue  # NaN bar 输出 NaN, 状态不毒化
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
        if np.isnan(prices[i]) or np.isnan(prices[i - 1]):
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

@njit(cache=True, parallel=True)
def calculate_bollinger_bands_jit(prices: 'np.ndarray', period: int = 20, num_std: float = 2.0) -> Tuple['np.ndarray', 'np.ndarray', 'np.ndarray']:
    """
    计算布林带（JIT优化版 - 并行化窗口计算）
    Args:
        prices: 价格数组
        period: 计算周期
        num_std: 标准差倍数

    Returns:
        (Upper, Middle, Lower)
    """
    n = len(prices)
    upper = np.full(n, np.nan, dtype=np.float64)
    middle = np.full(n, np.nan, dtype=np.float64)
    lower = np.full(n, np.nan, dtype=np.float64)
    
    for i in prange(period - 1, n):
        window = prices[i - period + 1:i + 1]
        middle[i] = np.mean(window)
        # numba np.std has no ddof kwarg; sample std (ddof=1, pandas) by hand.
        # The ddof version never compiled, so JIT precompile always failed.
        if period > 1:
            var = 0.0
            for k in range(period):
                d = window[k] - middle[i]
                var += d * d
            std = np.sqrt(var / (period - 1))
        else:
            std = 0.0
        upper[i] = middle[i] + num_std * std
        lower[i] = middle[i] - num_std * std
    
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
    # 流式 Wilder ATR: NaN TR 跳过 (旧版 atr[i-1] NaN 后永久 NaN)
    state = 0.0
    seed_count = 0
    seeded = False
    for i in range(1, n):
        if np.isnan(high[i]) or np.isnan(low[i]) or np.isnan(close[i]) or np.isnan(close[i - 1]):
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

@njit(cache=True, parallel=True)
def calculate_stochastic_jit(high: 'np.ndarray', low: 'np.ndarray', close: 'np.ndarray', k_period: int = 14, d_period: int = 3, smooth_period: int = 3) -> Tuple['np.ndarray', 'np.ndarray']:
    """
    计算随机指标（JIT优化版）
    Args:
        high: 最高价数组
        low: 最低价数组
        close: 收盘价数组
        k_period: K值周期
        d_period: D值周期
        smooth_period: 平滑周期

    Returns:
        (K, D)
    """
    n = len(close)
    k = np.full(n, np.nan, dtype=np.float64)
    d = np.full(n, np.nan, dtype=np.float64)

    for i in prange(k_period - 1, n):
        window_high = np.max(high[i - k_period + 1:i + 1])
        window_low = np.min(low[i - k_period + 1:i + 1])

        if window_high == window_low:
            k[i] = 50.0  # flat window: neutral, not 100
        else:
            k[i] = 100.0 * (close[i] - window_low) / (window_high - window_low)

    # D averages only valid K (warmup zeros used to drag it down)
    for i in prange(k_period + d_period - 2, n):
        d[i] = np.mean(k[i - d_period + 1:i + 1])
    
    return k, d

@njit(cache=True, parallel=True)
def calculate_williams_r_jit(high: 'np.ndarray', low: 'np.ndarray', close: 'np.ndarray', period: int = 14) -> 'np.ndarray':
    """
    计算威廉指标（JIT优化版 - 并行化窗口计算）
    Args:
        high: 最高价数组
        low: 最低价数组
        close: 收盘价数组
        period: 计算周期

    Returns:
        Williams %R数组
    """
    n = len(close)
    williams_r = np.full(n, np.nan, dtype=np.float64)
    
    for i in prange(period - 1, n):
        window_high = np.max(high[i - period + 1:i + 1])
        window_low = np.min(low[i - period + 1:i + 1])
        
        if window_high == window_low:
            williams_r[i] = -50.0  # flat window: neutral
        else:
            williams_r[i] = -100.0 * (window_high - close[i]) / (window_high - window_low)
    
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
