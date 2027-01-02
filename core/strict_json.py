"""严格 JSON 解析:重复键/非有限常量/溢出浮点一律拒绝。

裸 json.loads 后值覆盖前值,{"is_simulated":true,"is_simulated":false}
会把模拟标记洗成 false;NaN/Infinity/1e999 会把非有限值洗进
metadata/参数。所有落库回读的 metadata 解析统一走这里,失败由
调用方按既有口径降级(返空标记或抛错),不得静默取后值。
"""
import json
import math
import os


def _no_duplicate_keys(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f'JSON重复键拒绝: {key!r}')
        obj[key] = value
    return obj


def _bad_constant(const):
    raise ValueError(f'非严格JSON常量拒绝: {const}')


def _finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f'非有限浮点拒绝: {text}')
    return value


def strict_json_loads(text):
    """严格解析 JSON 文本;重复键(任意层级)/NaN/Infinity/溢出浮点抛 ValueError。"""
    return json.loads(
        text,
        object_pairs_hook=_no_duplicate_keys,
        parse_constant=_bad_constant,
        parse_float=_finite_float,
    )


def strict_json_load_file(path, max_bytes):
    """限大小严格读 JSON 文件(iter220B):先 stat 限大小,再 read(limit+1) 复核。

    用户导入/配置类文件不得无上限全量物化:超限在解析前拒绝,
    stat 与 read 之间文件被换大同样被 limit+1 复核拦下。
    max_bytes 须为正整数,由调用方按配置类自定并披露。
    """
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) \
            or max_bytes <= 0:
        raise ValueError(f'max_bytes 须正整数: {max_bytes!r}')
    _size = os.path.getsize(path)
    if _size > max_bytes:
        raise ValueError(
            f'JSON 文件过大拒绝导入: {_size} 字节 > 上限 {max_bytes} 字节')
    with open(path, 'rb') as _f:
        _raw = _f.read(max_bytes + 1)
    if len(_raw) > max_bytes:
        raise ValueError(
            f'JSON 文件过大拒绝导入: 超过上限 {max_bytes} 字节')
    return strict_json_loads(_raw.decode('utf-8'))


def reject_nonfinite_values(value, _depth=0):
    """已是 dict/list 的 metadata 递归查非有限浮点,命中抛 ValueError。

    JSON 文本路径已由 strict_json_loads 拦截;直传 dict 绕过文本
    解析时同样不得把 NaN/Infinity 洗进落盘 metadata。
    """
    if _depth > 64:
        raise ValueError('metadata嵌套过深拒绝')
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f'metadata非有限数值拒绝: {value!r}')
    elif isinstance(value, dict):
        for item in value.values():
            reject_nonfinite_values(item, _depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            reject_nonfinite_values(item, _depth + 1)
    return value
