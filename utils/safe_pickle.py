"""
安全pickle加载工具模块

提供受限制的反序列化功能，通过 find_class 白名单机制防止任意代码执行。
白名单按 (module, name) 逐名放行：旧版放行全部 builtins，pickle 里
GLOBAL 'builtins eval' 即可任意代码执行，等于裸 pickle（已 PoC 验证）。
numpy/pandas 仍按模块前缀放行（缓存 DataFrame/ndarray 必需），因此
本工具只适用于本机自产缓存文件，不得用于不可信来源数据。
"""

import io
import pickle
from typing import Any, Dict, Set

SAFE_GLOBALS: Dict[str, Set[str]] = {
    'builtins': {
        'list', 'dict', 'set', 'frozenset', 'tuple', 'slice', 'range',
        'complex', 'bytearray', 'bytes',
    },
    'collections': {'OrderedDict', 'Counter', 'defaultdict', 'deque'},
    'datetime': {'datetime', 'date', 'time', 'timedelta', 'timezone',
                 'tzinfo'},
    'decimal': {'Decimal'},
    'numbers': set(),
    'dateutil.tz': {'tzutc', 'tzfile', 'tzrange', 'tzstr'},
    'dateutil.tz.tz': {'tzutc', 'tzfile', 'tzrange', 'tzstr'},
    'pytz': {'UTC', '_UTCclass', 'FixedOffset'},
    # pandas ArrowDtype DataFrame pickle 恢复 (逐名放行, 非前缀)
    'pyarrow.lib': {'_restore_array', '_restore_table', '_restore_record_batch',
                    '_restore_chunked_array', 'Array', 'Table', 'RecordBatch',
                    'ChunkedArray', 'Schema', 'Field', 'type_for_alias', 'py_buffer'},
    'pyarrow': {'Array', 'Table', 'RecordBatch', 'ChunkedArray', 'Schema',
                'Field', 'DataType'},
}

# Module-prefix allowlist for data containers only (ndarray/DataFrame).
SAFE_MODULE_PREFIXES = ('numpy.', 'numpy', 'pandas.', 'pandas')
# Even inside allowed prefixes these names are code-exec gadgets.
BLOCKED_NAMES = {'eval', 'exec', 'compile', '__import__', 'getattr',
                 'setattr', 'globals', 'locals', 'vars', 'open', 'input',
                 'system', 'popen', 'load', 'loads'}


class SafeUnpickler(pickle.Unpickler):
    def find_class(self, module: str, name: str) -> Any:
        if name in BLOCKED_NAMES:
            raise pickle.UnpicklingError(
                f"禁止反序列化: module={module}, name={name}")
        if name.startswith('_') and not module.startswith(('numpy', 'pandas')) \
                and module not in SAFE_GLOBALS:
            raise pickle.UnpicklingError(
                f"禁止反序列化: module={module}, name={name}")
        allowed = SAFE_GLOBALS.get(module)
        if allowed is not None:
            if name not in allowed:
                raise pickle.UnpicklingError(
                    f"禁止反序列化: module={module}, name={name}")
            return super().find_class(module, name)
        if module.startswith(SAFE_MODULE_PREFIXES):
            return super().find_class(module, name)
        raise pickle.UnpicklingError(
            f"禁止反序列化: module={module}, name={name}")


def safe_load(file, **kwargs) -> Any:
    """安全的pickle.load，使用受限类白名单"""
    unpickler = SafeUnpickler(file, **kwargs)
    return unpickler.load()


def safe_loads(data: bytes, **kwargs) -> Any:
    """安全的pickle.loads，使用受限类白名单"""
    return safe_load(io.BytesIO(data), **kwargs)
