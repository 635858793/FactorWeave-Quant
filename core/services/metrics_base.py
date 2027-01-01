"""
Metrics基类 - 统一Metrics接口

字典接口只认 dataclass 字段表(非 dataclass 认实例 __dict__):
未知键/拼写错误抛 KeyError,不静默建字段;get 不返回方法对象。
"""

from typing import Any, Dict
from dataclasses import dataclass, asdict, fields as _dc_fields, is_dataclass
import copy as _copy


def _field_names(obj):
    if is_dataclass(obj) and not isinstance(obj, type):
        return [f.name for f in _dc_fields(obj)]
    return [k for k in vars(obj) if not k.startswith('_')]


def _check_key(obj, key):
    if not isinstance(key, str) or key not in _field_names(obj):
        raise KeyError(f"Metric '{key}' not found")
    return key


class _DictInterface:
    """共享字典接口实现,基类与装饰器版同型。"""

    def __getitem__(self, key: str) -> Any:
        return _copy.deepcopy(getattr(self, _check_key(self, key)))

    def __setitem__(self, key: str, value: Any):
        setattr(self, _check_key(self, key), value)

    def get(self, key: str, default: Any = None) -> Any:
        if not isinstance(key, str) or key not in _field_names(self):
            return _copy.deepcopy(default)
        return _copy.deepcopy(getattr(self, key, default))

    def keys(self):
        return _field_names(self)

    def values(self):
        return [_copy.deepcopy(getattr(self, k)) for k in _field_names(self)]

    def items(self):
        return [(k, _copy.deepcopy(getattr(self, k))) for k in _field_names(self)]

    def to_dict(self) -> Dict[str, Any]:
        try:
            return asdict(self)
        except TypeError:
            return {k: _copy.deepcopy(getattr(self, k))
                    for k in _field_names(self)}

    def update(self, _mapping=None, **kwargs):
        """批量更新:全键先校验,任一未知整批拒绝不落半成品。"""
        _items = {}
        if _mapping is not None:
            if not isinstance(_mapping, dict):
                raise TypeError("update 参数须 dict 或 kwargs")
            _items.update(_mapping)
        _items.update(kwargs)
        for key in _items:
            _check_key(self, key)
        for key, value in _items.items():
            setattr(self, key, value)

    def __repr__(self) -> str:
        metrics_str = ', '.join(f"{k}={v}" for k, v in self.items())
        return f"{self.__class__.__name__}({metrics_str})"


@dataclass
class MetricsBase(_DictInterface):
    """Metrics基类:子类以 dataclass 字段声明指标。"""


def add_dict_interface(metrics_class):
    """装饰器:为 Metrics 类添加与基类同型的字典接口。"""
    for _name in ('__getitem__', '__setitem__', 'get', 'to_dict',
                  'keys', 'values', 'items', 'update'):
        setattr(metrics_class, _name, getattr(_DictInterface, _name))
    return metrics_class
