#!/usr/bin/env python3
"""Cron 统一语义单一源。

GUI 验证/预览、ScheduledTaskExecutor、TaskScheduler 必须共用本模块，
禁止各写一套解析口径（曾出现 GUI 用 croniter 预览、执行器用 AND 语义，
预览时刻与真实执行不一致）。

支持子集（超出即校验失败，不静默接受后永不执行）：
- 5 字段：分 时 日 月 周；周 0/7=周日，1=周一..6=周六
- 每字段：* 、*/step（自字段最小值起步）、a、a-b、a-b/step、a/step（=a-max/step）
- 逗号列表，元素可为上述任一形式
- 不支持月份/星期英文名、L、?、@daily 等 croniter 扩展
- 日与周同时受限时按标准 cron 取 OR；其一为 * 时由另一字段决定
"""
from datetime import datetime, timedelta

_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


def _parse_item(item, lo, hi):
    """返回 (start, end, step) 或抛 ValueError。"""
    item = item.strip()
    if not item:
        raise ValueError("空字段元素")
    if "/" in item:
        base, step_s = item.rsplit("/", 1)
        if not step_s.isdigit() or int(step_s) < 1:
            raise ValueError(f"步长无效: {item}")
        step = int(step_s)
    else:
        base, step = item, 1
    if base == "*":
        return lo, hi, step
    if "-" in base:
        a, b = base.split("-", 1)
        if not (a.isdigit() and b.isdigit()):
            raise ValueError(f"范围无效: {item}")
        start, end = int(a), int(b)
    elif base.isdigit():
        start = int(base)
        end = hi if "/" in item else start
    else:
        raise ValueError(f"字段无效: {item}")
    if not (lo <= start <= end <= hi):
        raise ValueError(f"字段越界: {item}")
    return start, end, step


def parse(cron_expr):
    """解析为 5 个字段的 [(start,end,step),...] 列表，非法抛 ValueError。"""
    if not cron_expr or not str(cron_expr).strip():
        raise ValueError("Cron表达式为空")
    parts = str(cron_expr).strip().split()
    if len(parts) != 5:
        raise ValueError(f"需要5个字段，当前有{len(parts)}个")
    return [[_parse_item(it, lo, hi) for it in part.split(",")]
            for part, (lo, hi) in zip(parts, _RANGES)]


def is_valid(cron_expr):
    try:
        parse(cron_expr)
    except (ValueError, AttributeError):
        return False
    return has_match(cron_expr)  # 不可能日期(2月31日)不放行永不执行任务


def field_matches(value, field_expr, lo, hi):
    try:
        items=[_parse_item(it,lo,hi) for it in str(field_expr).split(',')]
    except ValueError:
        return False
    return _field_matches(value, items)

def _field_matches(value, items):
    return any(start <= value <= end and (value - start) % step == 0
               for start, end, step in items)


def matches(cron_expr, when):
    """when 是否命中；表达式非法返回 False。"""
    try:
        fields = parse(cron_expr)
    except ValueError:
        return False
    return _matches_fields(fields, when)


def _matches_fields(fields, when):
    minute, hour, dom, month, dow = fields
    if not _field_matches(when.minute, minute):
        return False
    if not _field_matches(when.hour, hour):
        return False
    if not _field_matches(when.month, month):
        return False
    def _full(items, lo, hi):
        vals = set()
        for a, b, st in items:
            vals.update(range(a, b + 1, st))
        return set(range(lo, hi + 1)) <= vals
    dom_r = not _full(dom, 1, 31)
    dow_r = not (_full(dow, 0, 6) or _full(dow, 1, 7))
    dom_ok = _field_matches(when.day, dom)
    dv = when.isoweekday() % 7
    dow_ok = _field_matches(dv, dow) or (dv == 0 and _field_matches(7, dow))
    if dom_r and dow_r:
        return dom_ok or dow_ok
    if dom_r:
        return dom_ok
    if dow_r:
        return dow_ok
    return True


def next_time(cron_expr, from_time=None):
    """严格晚于 from_time 的下一命中分钟;非法/四年内无匹配抛 ValueError(不可能日期如2月31日)。"""
    fields = parse(cron_expr)
    t = (from_time or datetime.now()).replace(second=0, microsecond=0)
    t += timedelta(minutes=1)
    # 按天跳步:先判日期字段,再在命中日内找时刻,避免逐分钟全量扫描阻塞 GUI
    minutes = sorted({v for a, b, st in fields[0] for v in range(a, b + 1, st)})
    hours = sorted({v for a, b, st in fields[1] for v in range(a, b + 1, st)})
    day = t.replace(hour=0, minute=0)
    for _ in range(366 * 4 + 2):
        probe = day.replace(hour=hours[0], minute=minutes[0])
        # 日期字段与时刻无关(分/时已单独枚举),用任一时刻探日期命中
        if _matches_fields(fields, probe):
            for h in hours:
                for m in minutes:
                    cand = day.replace(hour=h, minute=m)
                    if cand >= t:
                        return cand
        day += timedelta(days=1)
    raise ValueError(f"Cron表达式四年内无匹配时间(不可能日期?): {cron_expr}")


def has_match(cron_expr):
    """表达式是否存在真实命中时刻(不可能日期返回 False)。"""
    try:
        next_time(cron_expr, datetime(2027, 1, 1))
        return True
    except ValueError:
        return False
