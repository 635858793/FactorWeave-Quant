"""统一 limit/分页校验:负 limit 在 SQLite=全表物化,必须入口拒绝。"""


def validate_limit(limit, *, max_limit=10000, allow_zero=True, name='limit'):
    lo = 0 if allow_zero else 1
    if isinstance(limit, bool) or not isinstance(limit, int) or not (lo <= limit <= max_limit):
        raise ValueError(f"{name}须为{lo}..{max_limit}整数: {limit!r}")
    return limit


def validate_page(page, page_size, *, max_page_size=1000):
    if isinstance(page, bool) or not isinstance(page, int) or not (1 <= page <= 100000):
        raise ValueError(f"page须为1..100000整数: {page!r}")
    validate_limit(page_size, max_limit=max_page_size, allow_zero=False, name='page_size')
    return page, page_size
