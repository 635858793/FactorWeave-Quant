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
MAX_EXPR_LEN = 1024        # 表达式总长封顶,防解析放大
MAX_FIELD_ITEMS = 64       # 每字段元素数封顶(合法分钟全列60个不误杀)
MAX_ITEM_LEN = 32


def _parse_item(item, lo, hi):
    """返回 (start, end, step) 或抛 ValueError。"""
    item = item.strip()
    if not item or len(item) > MAX_ITEM_LEN:
        raise ValueError("空字段元素或元素过长")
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
    if not cron_expr or not isinstance(cron_expr, str) or not cron_expr.strip():
        raise ValueError("Cron表达式为空")
    if len(cron_expr) > MAX_EXPR_LEN:
        raise ValueError(f"Cron表达式超长>{MAX_EXPR_LEN}")
    parts = cron_expr.strip().split()
    if len(parts) != 5:
        raise ValueError(f"需要5个字段，当前有{len(parts)}个")
    fields = []
    for part, (lo, hi) in zip(parts, _RANGES):
        items = part.split(",")
        if len(items) > MAX_FIELD_ITEMS:
            raise ValueError(f"字段元素超上限{MAX_FIELD_ITEMS}")
        fields.append([_parse_item(it, lo, hi) for it in items])
    return fields


def is_valid(cron_expr):
    try:
        parse(cron_expr)
    except (ValueError, AttributeError):
        return False
    return has_match(cron_expr)  # 不可能日期(2月31日)不放行永不执行任务


def field_matches(value, field_expr, lo, hi):
    try:
        if not isinstance(field_expr, str) or len(field_expr) > MAX_EXPR_LEN:
            return False
        _parts = field_expr.split(',')
        if len(_parts) > MAX_FIELD_ITEMS:
            return False
        items=[_parse_item(it,lo,hi) for it in _parts]
    except ValueError:
        return False
    return _field_matches(value, items)

def _field_matches(value, items):
    return any(start <= value <= end and (value - start) % step == 0
               for start, end, step in items)


def _star_flags(cron_expr):
    """日/周字段是否以 * 开头(Vixie cron 星号判定:*/step 也算星号)。"""
    parts = str(cron_expr).strip().split()
    if len(parts) != 5:
        return False, False
    return parts[2].startswith('*'), parts[4].startswith('*')


def matches(cron_expr, when):
    """when 是否命中；表达式非法返回 False。"""
    try:
        fields = parse(cron_expr)
    except ValueError:
        return False
    return _matches_fields(fields, when, _star_flags(cron_expr))


def _matches_fields(fields, when, star_flags=(False, False)):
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
    # Vixie cron:字段以 * 开头(含 */step)即星号字段,任一星号取 AND
    # (步进仍生效);两者都非星号(1-31 全覆盖也算受限)才取 OR。
    # 旧版按全覆盖判定,1-31 被误判星号走 AND。
    dom_r = not star_flags[0]
    dow_r = not star_flags[1]
    dom_ok = _field_matches(when.day, dom)
    dv = when.isoweekday() % 7
    dow_ok = _field_matches(dv, dow) or (dv == 0 and _field_matches(7, dow))
    if dom_r and dow_r:
        return dom_ok or dow_ok
    return dom_ok and dow_ok  # 任一星号:AND,*/step 步进仍须命中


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
        if _matches_fields(fields, probe, _star_flags(cron_expr)):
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
