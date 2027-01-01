import numpy as np
import pandas as pd


def validate_kline_df(df, start_date=None, end_date=None, limit=None):
    """整批校验:坏行/假空返带error标记空表,不冒充正常数据。"""
    def _err(msg):
        e = pd.DataFrame(); e.attrs['error'] = msg; return e
    if isinstance(limit, bool) or (limit is not None and (not isinstance(limit, int) or limit <= 0)):
        return _err('invalid_limit')
    if df is None or len(df) == 0:
        return _err('empty_kline')
    if not isinstance(df.index, pd.DatetimeIndex):
        return _err('invalid_kline_rows')  # 整数索引不得按epoch纳秒冒充日期
    idx = df.index
    _now = pd.Timestamp.now(tz=idx.tz) if idx.tz is not None else pd.Timestamp.now()
    if idx.isna().any() or idx.duplicated().any() or (idx > _now + pd.Timedelta(hours=1)).any():
        return _err('invalid_kline_rows')
    for _bound, _is_start in ((start_date,True),(end_date,False)):
        if _bound is not None:
            try:
                _b = pd.Timestamp(_bound)
            except Exception:
                return _err('invalid_date_bound')
            if idx.tz is not None and _b.tz is None:
                _b = _b.tz_localize(idx.tz)
            elif idx.tz is None and _b.tz is not None:
                _b = _b.tz_localize(None)
            if _is_start and (idx < _b).any():
                return _err('kline_before_start_date')
            if not _is_start and (idx > _b + pd.Timedelta(days=1)).any():
                return _err('kline_after_end_date')
    for c in ('open', 'high', 'low', 'close'):
        if c not in df.columns or df[c].dtype == bool or df[c].map(lambda x: isinstance(x,bool)).any():
            return _err('invalid_kline_rows')  # iter178 object列bool冒充价
        v = pd.to_numeric(df[c], errors='coerce')
        if v.isna().any() or not np.isfinite(v.astype(float)).all() or (v <= 0).any():
            return _err('invalid_kline_rows')
    o, h, l, c = (pd.to_numeric(df[x], errors='coerce') for x in ('open', 'high', 'low', 'close'))
    if not ((h >= l) & (h >= o) & (h >= c) & (l <= o) & (l <= c)).all():
        return _err('invalid_kline_rows')
    for c in ('volume', 'quote_volume', 'count', 'trade_count'):
        if c in df.columns:
            if df[c].dtype == bool or df[c].map(lambda x: isinstance(x,bool)).any():
                return _err('invalid_kline_rows')
            v = pd.to_numeric(df[c], errors='coerce')
            if v.isna().any() or not np.isfinite(v.astype(float)).all() or (v < 0).any():
                return _err('invalid_kline_rows')
    if start_date is not None:
        _sb=pd.Timestamp(start_date)
        _now2 = pd.Timestamp.now(tz=_sb.tz) if _sb.tz is not None else pd.Timestamp.now()
        if _sb > _now2 + pd.Timedelta(days=1):
            return _err('future_start_date')
    _out=df.sort_index()
    return _out.tail(limit) if limit is not None else _out


def validate_symbols_arg(symbols):
    """symbols须非字符串列表;返回规范列表或None(非法)。"""
    if symbols is None:
        return None
    if isinstance(symbols, (str, bytes)) or not isinstance(symbols, (list, tuple)):
        raise ValueError('symbols须为字符串列表拒绝逐字拆分')
    out = []
    for x in symbols:
        if not isinstance(x, str) or not x.strip():
            raise ValueError(f'symbols含非法项: {x!r}')
        out.append(x.strip())
    return out


def clean_ticker_df(df, symbols=None, price_col='price', symbol_col='symbol'):
    """实时价表清洗:按请求过滤、错票/坏价(bool/NaN/非正)剔除标partial,空带error。"""
    def _err(msg):
        e = pd.DataFrame(); e.attrs['error'] = msg; return e
    if df is None or len(df) == 0 or symbol_col not in df.columns or price_col not in df.columns:
        return _err('empty_or_missing_ticker')
    df = df.copy()
    _before = len(df)
    if symbols:
        _want = {str(x).strip().upper() for x in symbols}
        df = df[df[symbol_col].astype(str).str.strip().str.upper().isin(_want)]
    _bool = df[price_col].map(lambda x: isinstance(x, bool))
    _price = pd.to_numeric(df[price_col], errors='coerce')
    _good = ~_bool & np.isfinite(_price) & (_price > 0)
    df = df[_good].copy()
    df[price_col] = _price[_good]
    if df.empty:
        return _err('no_valid_ticker_rows')
    _missing = []
    if symbols:
        _got = {str(x).strip().upper() for x in df[symbol_col]}
        _missing = sorted({str(x).strip().upper() for x in symbols} - _got)
    if len(df) < _before or _missing:
        df.attrs['partial'] = True; df.attrs['degraded'] = True
        if _missing: df.attrs['missing_symbols'] = _missing
    return df.reset_index(drop=True)
