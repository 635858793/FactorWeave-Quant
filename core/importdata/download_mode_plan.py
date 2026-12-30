"""导入 download_mode 分派计划（纯函数，可测）。

此前 UI 单选 full/incremental/smart_fill/gap_fill 只存进
ImportTaskConfig.download_mode，执行引擎从不读取，四种模式实际
全按全量区间下载。此模块把模式翻译成实际下载段列表。
"""
from datetime import date, datetime, timedelta
from typing import Iterable, List, Tuple

Segment = Tuple[date, date]


def _to_date(v) -> date:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return datetime.strptime(str(v)[:10], "%Y-%m-%d").date()


def _segments_from_missing(missing: List[date], cap: int) -> List[Segment]:
    if not missing:
        return []
    cap = max(1, int(cap or 30))
    days = sorted(set(missing))
    segs, start, prev = [], days[0], days[0]
    for d in days[1:]:
        if (d - prev).days == 1 and (d - start).days < cap:
            prev = d
            continue
        segs.append((start, prev))
        start = prev = d
    segs.append((start, prev))
    return segs


def plan_download_segments(mode, start, end, existing_dates: Iterable = (),
                           incremental_days: int = 7, gap_threshold: int = 30,
                           completion_strategy: str = "全部补全") -> List[Segment]:
    """返回实际应下载的日期段；空列表=无缺失、无需下载。

    - full: 整区间一段
    - incremental: 仅最近 incremental_days 天窗口（与任务区间取交）
    - gap_fill: 区间内缺失工作日逐段，单段上限 gap_threshold 天
    - smart_fill: 同 gap_fill，但 completion_strategy=仅最近30天 时
      只补最近 30 天内的洞；仅重要数据 无重要性数据源，按全部补全
      处理并由调用方日志明示（不编造重要性排序）
    未知模式抛 ValueError，不静默当全量。
    """
    s, e = _to_date(start), _to_date(end)
    if e < s:
        raise ValueError(f"结束日期早于开始日期: {s}..{e}")
    mode = str(mode or "full").strip().lower()
    if mode == "full":
        return [(s, e)]
    if mode == "incremental":
        days = max(1, int(incremental_days or 7))
        return [(max(s, e - timedelta(days=days - 1)), e)]
    if mode in ("gap_fill", "smart_fill"):
        lo = s
        if mode == "smart_fill" and str(completion_strategy).strip() == "仅最近30天":
            lo = max(s, e - timedelta(days=29))
        existing = {_to_date(d) for d in (existing_dates or ())}
        missing, cur = [], lo
        while cur <= e:
            if cur.weekday() < 5 and cur not in existing:
                missing.append(cur)
            cur += timedelta(days=1)
        return _segments_from_missing(missing, gap_threshold)
    raise ValueError(f"未知 download_mode: {mode!r}")
