import math
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd


def parse_source_timestamp(raw):
    """统一解析交易所源时间戳为 epoch 秒;无戳/非法/bool/非正返 None。

    数字按量级识别 s/ms/us/ns;字符串数字同口径;ISO 字符串按其时区
    解析,无时区 ISO 按 UTC(交易所时间戳惯例)。不把缺失洗成 0/now。
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, datetime):
        _dt = raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
        _v = _dt.timestamp()
        return _v if math.isfinite(_v) and _v > 0 else None
    if isinstance(raw, str):
        _s = raw.strip()
        if not _s or _s in ('-', 'None', 'nan', 'NaN'):
            return None
        try:
            raw = float(_s)
        except ValueError:
            try:
                _dt = datetime.fromisoformat(_s.replace('Z', '+00:00').replace('z', '+00:00'))
            except ValueError:
                return None
            if _dt.tzinfo is None:
                _dt = _dt.replace(tzinfo=timezone.utc)
            _v = _dt.timestamp()
            return _v if math.isfinite(_v) and _v > 0 else None
    if not isinstance(raw, (int, float)):
        return None
    _v = float(raw)
    if not math.isfinite(_v) or _v <= 0:
        return None
    _abs = abs(_v)
    if _abs >= 1e17:
        _v /= 1e9
    elif _abs >= 1e14:
        _v /= 1e6
    elif _abs >= 1e11:
        _v /= 1e3
    return _v


def depth_timestamp_flags(raw, now=None, max_age_seconds=60.0, future_skew_seconds=5.0):
    """盘口源戳新鲜度:未来>5s 或超龄60s 置 stale/degraded;
    无戳/不可解析置 stale_unknown/degraded,不冒充新鲜。"""
    _now = time.time() if now is None else float(now)
    _ts = parse_source_timestamp(raw)
    if _ts is None:
        return {'stale': False, 'stale_unknown': True, 'degraded': True,
                'timestamp_status': 'stale_unknown', 'timestamp_age_seconds': None}
    _age = _now - _ts
    if _age < -future_skew_seconds:
        return {'stale': True, 'stale_unknown': False, 'degraded': True,
                'timestamp_status': 'future', 'timestamp_age_seconds': _age}
    if _age > max_age_seconds:
        return {'stale': True, 'stale_unknown': False, 'degraded': True,
                'timestamp_status': 'stale', 'timestamp_age_seconds': _age}
    return {'stale': False, 'stale_unknown': False, 'degraded': False,
            'timestamp_status': 'fresh', 'timestamp_age_seconds': _age}


def depth_alias_flags(response, keys, now=None):
    """盘口时间戳别名互核(iter221B):多别名解析后相差>1秒或任一
    不可解析判冲突,标 degraded/stale_unknown 不静默取首。

    返回 (flags, chosen_raw_or_None, conflict_bool)。
    """
    _present = [(k, response.get(k)) for k in keys
                if isinstance(response, dict)
                and response.get(k) not in (None, '')]
    if not _present:
        return depth_timestamp_flags(None, now=now), None, False
    _parsed = [parse_source_timestamp(v) for _k, v in _present]
    if any(v is None for v in _parsed) or (
            len(_parsed) > 1 and max(_parsed) - min(_parsed) > 1.0):
        return ({'stale': False, 'stale_unknown': True, 'degraded': True,
                 'timestamp_status': 'timestamp_alias_conflict',
                 'timestamp_age_seconds': None}, None, True)
    return depth_timestamp_flags(_present[0][1], now=now), _present[0][1], False


def valid_sequence_id(value):
    """lastUpdateId/sequence 校验:非负整数(数字字符串可)返 int,否则 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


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
    from core.future_gate import axis_has_future as _ahf221
    if idx.isna().any() or idx.duplicated().any() or _ahf221(idx):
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
        from core.future_gate import moment_is_future as _mif221
        if _mif221(_sb):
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
