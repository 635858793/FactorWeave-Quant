"""指标库共享输入校验:bool 价格拒绝、panel 多 symbol 拒绝、int 正常转 float 计算。"""
import numpy as np
import pandas as pd

_IDENTITY_COLS = ('symbol', 'code', 'stock_code', 'asset_code')


def validated_copy(df: pd.DataFrame, columns) -> pd.DataFrame:
    if not isinstance(df, pd.DataFrame):
        raise ValueError(f"df 须为 DataFrame: {type(df).__name__}")
    for col in _IDENTITY_COLS:
        if col in df.columns:
            vals = df[col].dropna().astype(str).str.strip()
            vals = vals[vals != '']
            if vals.nunique() > 1:
                raise ValueError(
                    f"panel 多 symbol 拒绝跨票计算: {col}={sorted(vals.unique())[:5]}")
    if isinstance(df.index, pd.MultiIndex):
        for i, name in enumerate(df.index.names):
            if name in _IDENTITY_COLS and df.index.get_level_values(i).nunique() > 1:
                raise ValueError(f"panel 多 symbol 拒绝跨票计算: index {name}")
    result = df.copy()
    for col in columns:
        if col not in result.columns:
            raise ValueError(f"缺列 {col}")
        s = result[col]
        if s.dtype == bool or str(s.dtype) == 'boolean':
            raise ValueError(f"{col} 为 bool 类型,拒绝当价格/量计算")
        if s.dtype == object and any(isinstance(v, (bool, np.bool_)) for v in s.dropna()):
            raise ValueError(f"{col} 含 bool 值,拒绝当价格/量计算")
        result[col] = pd.to_numeric(s, errors='raise').astype('float64')
    return result
