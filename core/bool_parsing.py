"""严格 bool 解析:字符串 "false" 不得因真值强转复活启用。

只接受 True / 1 / 1.0 / "true" / "1"(及对称 False 集合);
缺失/歧义/其他值按 default(启用类开关 default=False fail-closed)。
"""


def strict_bool(value, default=False) -> bool:
    if value is True:
        return True
    if value is False:
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value == 1:
            return True
        if value == 0:
            return False
        return default
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("true", "1"):
            return True
        if v in ("false", "0"):
            return False
    return default


def is_valid_bool_value(value) -> bool:
    if isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return value in (0, 1)
    if isinstance(value, str):
        return value.strip().lower() in ("true", "false", "1", "0")
    return False
