"""缓存新鲜度统一判定:未来时间戳不得永生新鲜。

历史问题:多处内部缓存用 ``age < ttl`` 单边判断,时间戳在未来时
age 为负恒小于 ttl,条目永不过期(时钟回拨/坏数据/伪造时间戳)。
统一口径:-60s 时钟偏差容忍 <= age < ttl;ttl<=0 视为已过期;
age/ttl 非有限(NaN/inf/bool/None)一律不新鲜(fail-closed)。
ttl=None 表示无过期上限,但未来时间戳仍不新鲜。
"""
import math
import time
from datetime import datetime, timedelta

SKEW_SECONDS = 60.0


def _finite_number(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, timedelta):
        value = value.total_seconds()
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def is_fresh_age(age_seconds, ttl_seconds, skew_seconds=SKEW_SECONDS) -> bool:
    """age 秒数是否在新鲜窗口内。ttl=None 无上限(未来戳仍拒)。"""
    age = _finite_number(age_seconds)
    skew = _finite_number(skew_seconds)
    if skew is None or skew < 0:
        return False
    if age is None or age < -skew:
        return False
    if ttl_seconds is None:
        return True
    ttl = _finite_number(ttl_seconds)
    if ttl is None or ttl <= 0:
        return False
    return age < ttl


def is_fresh_ts(timestamp, ttl_seconds, now=None, skew_seconds=SKEW_SECONDS) -> bool:
    """epoch 时间戳是否新鲜。"""
    ts = _finite_number(timestamp)
    if ts is None:
        return False
    current = time.time() if now is None else _finite_number(now)
    if current is None:
        return False
    return is_fresh_age(current - ts, ttl_seconds, skew_seconds)


def is_fresh_dt(moment, ttl, now=None, skew_seconds=SKEW_SECONDS) -> bool:
    """datetime 是否新鲜;ttl 可为 timedelta 或秒数。时区不一致 fail-closed。"""
    if not isinstance(moment, datetime):
        return False
    current = now if now is not None else (
        datetime.now(moment.tzinfo) if moment.tzinfo else datetime.now())
    try:
        age = (current - moment).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return False
    return is_fresh_age(age, ttl, skew_seconds)


def attrs_cacheable(attrs) -> bool:
    """DataFrame/dict attrs 是否干净可入正缓存:error/degraded/partial/
    stale/is_degraded/complete=False/status异常一律不可(防降级冒充新鲜)。"""
    if not isinstance(attrs, dict):
        return attrs is None
    if any(attrs.get(k) for k in ('error','errors','error_message','degraded','partial','stale','is_degraded','_degraded','_error')):
        return False
    # error_code 非空非0 即带错结果,不得入正缓存(0/'0'/0.0/''/None 为无错)
    if 'error_code' in attrs:
        _ec = attrs.get('error_code')
        if _ec is not None and _ec is not False:
            if isinstance(_ec, str):
                if _ec.strip() not in ('', '0'):
                    return False
            elif isinstance(_ec, (int, float)):
                import math as _m
                if not _m.isfinite(_ec) or _ec != 0:
                    return False
            else:
                return False
    if 'complete' in attrs:
        # complete 歧义(garbage/None/2/'yes')按未完整处理,只认 strict 真
        from core.bool_parsing import strict_bool as _sb
        if not _sb(attrs.get('complete')):
            return False
    _st = attrs.get('status')
    if _st is not None and str(_st).lower() not in ('ok','success','complete','completed','ready'):
        return False
    return True
