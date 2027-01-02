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
    """DataFrame/dict attrs 是否干净可入正缓存:统一走 bool_parsing
    全标记互核(success=False/failed=True/assessed=False/degraded=1/
    error=dict 等一律不可;degraded='false' 为未降级不误杀)。
    attrs 特有 status 白名单含 ready/complete 等弱状态。"""
    if not isinstance(attrs, dict):
        return attrs is None
    from core.bool_parsing import _markers_verdict, markers_bad
    if markers_bad(attrs.get, lambda _k: _k in attrs):
        return False
    _rest = dict(attrs)
    _st = _rest.pop('status', None)
    if _st is not None:
        _stv = getattr(_st, 'value', _st)
        if not isinstance(_stv, str) or _stv.strip().lower() not in (
                'ok', 'success', 'complete', 'completed', 'ready'):
            return False
    # success/ok 出现须 strict 真;仅负向标记且干净按无标记可缓存
    return _markers_verdict(_rest.get, lambda _k: _k in _rest) is not False


def attrs_degraded_reason(attrs):
    """data.attrs 降级原因统一判定(迭代212):attrs_cacheable 全标记
    互核 + 负向标记明细 + coverage/completeness 数值覆盖率。

    degraded/partial/stale/error/assessed=False/success=False/
    status 异常/dropped_rows>0/coverage<1 任一命中返原因串;
    degraded='false'/assessed=True/coverage=1.0/status='ok' 等
    干净标记返 None 不误杀。coverage 为 dict 等非数值形态不判
    (部分上游以 dict 披露覆盖区间,非覆盖率)。"""
    if not isinstance(attrs, dict) or not attrs:
        return None
    reasons = []
    try:
        if not attrs_cacheable(attrs):
            reasons.append('attrs_not_cacheable')
    except Exception:
        reasons.append('attrs_unverifiable')
    from core.bool_parsing import _negative_marker_bad
    for _k in ('degraded', 'partial', 'stale', 'is_degraded', '_degraded',
               'error', 'errors', 'error_code', 'dropped_rows',
               'dropped_bad_rows', 'failed', 'persist_pending',
               'identity_conflict', 'reconciliation_required'):
        if _k in attrs and _negative_marker_bad(attrs.get(_k)):
            reasons.append(f'{_k}={attrs.get(_k)!r}')
    for _k in ('coverage', 'completeness'):
        if _k not in attrs:
            continue
        _v = attrs.get(_k)
        if _v is None or isinstance(_v, (dict, list, tuple)):
            continue
        _num = _finite_number(_v)
        if _num is None or not (0.0 <= _num <= 1.0) or _num < 1.0 - 1e-9:
            reasons.append(f'{_k}={_v!r}')
    return ';'.join(dict.fromkeys(reasons)) or None
