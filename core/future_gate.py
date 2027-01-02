"""统一未来门(iter218, iter221B 扩 Series/mask/date_only):未来数据不得
进入信号/回测/风控计算。

口径(全仓一致,替代旧的容忍未来1天/1小时):
- 带时刻的时间戳 > now + 5 分钟(时钟偏差容差)即未来;
- 纯日期(午夜)日线:日期 > 今天即未来,今天午夜日线合法;
- date_only=True(报告期/公告日/trade_date 等纯日期语义列):只要
  normalize 后日期 > 今天即未来,不因临近午夜时明日午夜落在 5 分钟
  容差内而放行;
- tz-aware 按其自身时区取 now 比较,不剥 tz 冒充本地。
"""
from datetime import date as _date, datetime as _dt, timedelta as _td

FUTURE_TOLERANCE = _td(minutes=5)


def _as_datetime_index(vals):
    import pandas as pd
    if vals is None:
        return None
    if isinstance(vals, pd.Series):
        vals = vals.array
    if isinstance(vals, pd.DatetimeIndex):
        return vals
    try:
        return pd.DatetimeIndex(vals)
    except Exception:
        return None


def future_mask(vals, date_only=False):
    """逐元素未来标记(bool ndarray,与输入等长);NaT 不标未来(调用方另查)。

    Series 输入返回带原 index 的 Series,便于与 _bad 掩码做 | 运算。
    """
    import numpy as np
    import pandas as pd
    _is_series = isinstance(vals, pd.Series)
    _idx = _as_datetime_index(vals)
    if _idx is None or len(_idx) == 0:
        _empty = np.zeros(0 if _idx is None else len(_idx), dtype=bool)
        return pd.Series(_empty, index=vals.index) if _is_series else _empty
    _now = (pd.Timestamp.now(tz=_idx.tz) if _idx.tz is not None
            else pd.Timestamp.now())
    if date_only:
        _mask = np.asarray(_idx.normalize() > _now.normalize())
    else:
        _future = np.asarray(_idx > _now + pd.Timedelta(minutes=5))
        # 纯日期午夜且日期<=今天:合法日线(不因午夜标记误杀)
        _midnight_ok = np.asarray(
            (_idx == _idx.normalize())
            & (_idx.normalize() <= _now.normalize()))
        _mask = _future & ~_midnight_ok
    _mask = _mask & ~np.asarray(_idx.isna())
    return pd.Series(_mask, index=vals.index) if _is_series else _mask


def axis_has_future(vals, date_only=False) -> bool:
    """DatetimeIndex/Series 是否含未来值。NaT 由调用方另行校验。"""
    if vals is None:
        return False
    try:
        if len(vals) == 0:
            return False
    except TypeError:
        return True  # 非序列 fail-closed
    return bool(future_mask(vals, date_only=date_only).any())


def moment_is_future(ts, date_only=False) -> bool:
    """单个 date/datetime 是否未来。纯 date > 今天即未来。

    date_only=True 时 datetime 按其日期判(报告期语义):明日午夜
    即便落在 5 分钟容差内也算未来。
    """
    if isinstance(ts, _dt):
        _now = _dt.now(ts.tzinfo) if ts.tzinfo else _dt.now()
        if date_only:
            return ts.date() > _now.date()
        if ts <= _now + FUTURE_TOLERANCE:
            return False
        # 今天午夜的日期型标记合法
        if (ts.hour, ts.minute, ts.second, ts.microsecond) == (0, 0, 0, 0) \
                and ts.date() <= _now.date():
            return False
        return True
    if isinstance(ts, _date):
        return ts > _date.today()
    return True  # 非日期类型 fail-closed,由调用方决定拒绝方式
