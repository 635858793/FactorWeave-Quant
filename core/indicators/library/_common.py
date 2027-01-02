"""指标库共享输入校验:身份互核、panel 跨票拒绝、价格/量域校验、参数校验。

域口径(迭代207):价格非 NaN 值须有限正数,volume 非 NaN 值须有限非负,
low<=open/close<=high(仅核参与计算的列,NaN 暖机行跳过不误杀);
身份列(含 ts_code)每行须非空非占位非 bool 且全表同票。
参数非法抛 ValueError,不静默全 NaN。
"""
import math

import numpy as np
import pandas as pd

_IDENTITY_COLS = ('symbol', 'code', 'stock_code', 'ts_code', 'asset_code')
_PRICE_COLS = frozenset({'open', 'high', 'low', 'close', 'adj_open',
                         'adj_high', 'adj_low', 'adj_close', 'price'})
_VOLUME_COLS = frozenset({'volume', 'amount', 'vol'})


def validate_period(name, value):
    """周期须非 bool 正整数(np 整数可),返回 int。"""
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)) \
            or int(value) <= 0:
        raise ValueError(f"{name} 须为正整数周期: {value!r}")
    return int(value)


def validate_bandwidth(name, value):
    """带宽/倍数须有限非负数(负带宽布林上下轨反转拒绝)。"""
    if isinstance(value, bool) or not isinstance(
            value, (int, float, np.integer, np.floating)) \
            or not math.isfinite(float(value)) or float(value) < 0:
        raise ValueError(f"{name} 须为有限非负数: {value!r}")
    return float(value)


def validate_matype(name, value):
    """TA-Lib matype 须 0..8 整数。"""
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)) \
            or not (0 <= int(value) <= 8):
        raise ValueError(f"{name} 须为 0..8 的 matype 整数: {value!r}")
    return int(value)


def _identity_values_ok(values, where):
    from core.symbol_identity import is_valid_identity_value, identity_conflict
    vals = list(values)
    for v in vals:
        if not is_valid_identity_value(v):
            raise ValueError(f"身份列 {where} 含空/占位/bool/非字符串身份: {v!r}")
    if vals and identity_conflict(vals):
        raise ValueError(
            f"panel 多 symbol 拒绝跨票计算: {where}={sorted({str(v) for v in vals})[:5]}")
    return vals


def validate_price_values(values, name):
    """价格域:NaN 暖机放行,inf/非正拒绝。"""
    arr = np.asarray(values, dtype='float64')
    if np.isinf(arr).any():
        raise ValueError(f"{name} 含 inf 价格,拒绝计算")
    finite = arr[np.isfinite(arr)]
    if finite.size and (finite <= 0).any():
        raise ValueError(f"{name} 含非正价格,拒绝计算")


def validate_volume_values(values, name):
    arr = np.asarray(values, dtype='float64')
    if np.isinf(arr).any():
        raise ValueError(f"{name} 含 inf 量,拒绝计算")
    finite = arr[np.isfinite(arr)]
    if finite.size and (finite < 0).any():
        raise ValueError(f"{name} 含负量,拒绝计算")


def validate_ohlc_relations(result, columns):
    """参与计算的 OHLC 列互核(NaN 行跳过)。"""
    cols = set(columns)
    eps = 1e-9

    def _check(lo_name, hi_name):
        if lo_name in cols and hi_name in cols:
            lo = result[lo_name].to_numpy(dtype='float64')
            hi = result[hi_name].to_numpy(dtype='float64')
            both = np.isfinite(lo) & np.isfinite(hi)
            if both.any() and (lo[both] > hi[both]
                                + eps * np.maximum(1.0, np.abs(hi[both]))).any():
                raise ValueError(f"OHLC 关系非法: {lo_name}>{hi_name},拒绝计算")

    for pair in (('low', 'high'), ('low', 'open'), ('low', 'close'),
                 ('open', 'high'), ('close', 'high'),
                 ('adj_low', 'adj_high'), ('adj_close', 'adj_high'),
                 ('adj_low', 'adj_close')):
        _check(*pair)


def validated_copy(df: pd.DataFrame, columns) -> pd.DataFrame:
    if not isinstance(df, pd.DataFrame):
        raise ValueError(f"df 须为 DataFrame: {type(df).__name__}")
    columns = list(columns)
    if df.columns.has_duplicates:
        dup = {c for c in df.columns[df.columns.duplicated()]}
        bad = dup & (set(_IDENTITY_COLS) | set(columns))
        if bad:
            raise ValueError(f"重复列拒绝计算: {sorted(map(str, bad))}")
    seen_identity = []
    for col in _IDENTITY_COLS:
        if col in df.columns:
            seen_identity.extend(_identity_values_ok(list(df[col]), col))
    if isinstance(df.index, pd.MultiIndex):
        for i, name in enumerate(df.index.names):
            if name in _IDENTITY_COLS:
                seen_identity.extend(_identity_values_ok(
                    list(df.index.get_level_values(i)), f"index {name}"))
    elif df.index.name in _IDENTITY_COLS:
        seen_identity.extend(_identity_values_ok(
            list(df.index), f"index {df.index.name}"))
    if seen_identity:
        from core.symbol_identity import identity_conflict
        if identity_conflict(seen_identity):
            raise ValueError("panel 多 symbol 拒绝跨票计算: 身份列/index 互斥")
    result = df.copy()
    for col in columns:
        if col not in result.columns:
            raise ValueError(f"缺列 {col}")
        s = result[col]
        if not isinstance(s, pd.Series):
            raise ValueError(f"重复列拒绝计算: {col}")
        if s.dtype == bool or str(s.dtype) == 'boolean':
            raise ValueError(f"{col} 为 bool 类型,拒绝当价格/量计算")
        if s.dtype == object and any(
                isinstance(v, (bool, np.bool_)) for v in s.dropna()):
            raise ValueError(f"{col} 含 bool 值,拒绝当价格/量计算")
        try:
            result[col] = pd.to_numeric(s, errors='raise').astype('float64')
        except (ValueError, TypeError) as e:
            raise ValueError(f"{col} 非数值列拒绝计算: {e}") from e
        if col in _PRICE_COLS:
            validate_price_values(result[col].to_numpy(), col)
        elif col in _VOLUME_COLS:
            validate_volume_values(result[col].to_numpy(), col)
        elif np.isinf(result[col].to_numpy(dtype='float64')).any():
            raise ValueError(f"{col} 含 inf,拒绝计算")
    validate_ohlc_relations(result, columns)
    return result
