"""严格 bool 解析:字符串 "false" 不得因真值强转复活启用。

只接受 True / 1 / 1.0 / "true" / "1"(及对称 False 集合);
缺失/歧义/其他值按 default(启用类开关 default=False fail-closed)。
"""


def _as_number(value):
    """numpy bool_/整数/浮点与 Decimal 归一为 Python 数值;其他返回 None。"""
    import numbers
    from decimal import Decimal
    if isinstance(value, bool):
        return None
    if isinstance(value, numbers.Integral):
        return float(value) if value in (0,1) else None
    if isinstance(value, numbers.Real):
        try:
            return float(value)
        except (OverflowError, ValueError):
            return None
    if isinstance(value, Decimal):
        return float(value) if value.is_finite() and value in (0,1) else None
    # numpy 标量不注册 numbers ABC(np.bool_/np.int64),按类型名识别不引入 numpy 依赖
    if type(value).__module__.startswith('numpy') and type(value).__name__ in (
            'bool_', 'bool', 'int8','int16','int32','int64','uint8','uint16','uint32','uint64',
            'float16','float32','float64'):
        try:
            return float(value)
        except (TypeError, ValueError, OverflowError):
            return None
    return None


def strict_bool(value, default=False) -> bool:
    if value is True:
        return True
    if value is False:
        return False
    _num = _as_number(value)
    if _num is not None:
        value = _num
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
    _num = _as_number(value)
    if _num is not None:
        return _num in (0, 1)
    if isinstance(value, (int, float)):
        return value in (0, 1)
    if isinstance(value, str):
        return value.strip().lower() in ("true", "false", "1", "0")
    return False

def receipt_delivered(receipt) -> bool:
    """事件回执真送达判定:published须strict真、errors须空、
    handlers=0且无async_pending/去重即无人接收。未知形态fail-closed。"""
    if isinstance(receipt,dict):
        # iter169: 缺字段/字符串字段 fail-closed, 空回执不得假报送达
        if 'published' not in receipt or not strict_bool(receipt.get('published')):
            return False
        _err = receipt.get('errors')
        if _err:
            return False
        if _err is not None and not isinstance(_err, (list, tuple, int)):
            return False  # errors 为计数 int 或列表, 0/空才算无错(真值已在上方拒绝)
        _h=receipt.get('handlers')
        if _h is None or isinstance(_h,bool) or not isinstance(_h,int) or _h<0:
            return False
        _async = receipt.get('async_pending')
        if _async is not None and (isinstance(_async,bool) or not isinstance(_async,int) or _async<0):
            return False
        _handled = receipt.get('handled')
        if _handled is not None and (isinstance(_handled,bool) or not isinstance(_handled,int) or _handled<0):
            return False
        # iter170: handlers 含死handler/被过滤者, handled=0 且无 async 即无人处理
        if (_handled or 0)==0 and not (_async or 0) and not strict_bool(receipt.get('deduplicated')):
            return False
        if _h==0 and not (_async or 0) and not strict_bool(receipt.get('deduplicated')):
            return False
        return True
    return receipt is True

_OK_STATUSES = ('ok', 'success', 'succeeded', 'done', 'completed', 'active',
                'healthy', 'registered', 'started', 'running')
_FAIL_STRINGS = ('false', '0', 'failed', 'failure', 'error', 'fail', 'unhealthy',
                 'degraded', 'unavailable', 'cancelled', 'canceled', 'timeout')


def receipt_ok(receipt, *, none_ok=False, payload_ok=False) -> bool:
    """回执 strict 判定:生成器/协程(未执行)、失败 dict、"false" 字符串、
    error/degraded 标记一律不计成功(fail-closed)。

    none_ok: None 视为成功(void 初始化类)。
    payload_ok: 无成功/失败标记的数据载荷(dict 数据/字符串/对象)视为成功
                (批量处理返回数据类);带 success/ok/status/error 标记时仍 strict 互核。
    """
    import inspect as _inspect
    if _inspect.isgenerator(receipt) or _inspect.iscoroutine(receipt) \
            or _inspect.isasyncgen(receipt):
        try:
            receipt.close()
        except Exception:
            pass
        return False  # 未执行的生成器/协程不是成功回执
    if receipt is None:
        return bool(none_ok)
    if isinstance(receipt, bool):
        return receipt
    if isinstance(receipt, dict):
        if not receipt:
            return False
        if receipt.get('error') or receipt.get('errors'):
            return False
        if strict_bool(receipt.get('degraded')) or strict_bool(receipt.get('partial')):
            return False
        for _k in ('success', 'ok'):
            if _k in receipt:
                return is_valid_bool_value(receipt[_k]) and strict_bool(receipt[_k])
        if 'status' in receipt:
            return str(receipt.get('status') or '').strip().lower() in _OK_STATUSES
        return bool(payload_ok)
    if isinstance(receipt, str):
        _v = receipt.strip().lower()
        if _v in ('true', '1', 'ok', 'success', 'succeeded', 'done', 'completed'):
            return True
        if _v in _FAIL_STRINGS or not _v:
            return False
        return bool(payload_ok)
    if isinstance(receipt, (int, float)):
        if receipt == 1:
            return True
        if receipt == 0:
            return False
        return bool(payload_ok) and receipt == receipt  # NaN 不计成功
    if isinstance(receipt, (list, tuple)):
        return bool(payload_ok) and len(receipt) > 0
    # 鸭子对象:带 success/ok/status/error 属性须互核,否则按载荷口径
    if any(hasattr(receipt, _a) for _a in ('success', 'ok', 'status', 'error', 'errors')):
        if getattr(receipt, 'error', None) or getattr(receipt, 'errors', None):
            return False
        if strict_bool(getattr(receipt, 'degraded', None)):
            return False
        for _a in ('success', 'ok'):
            if hasattr(receipt, _a):
                _v = getattr(receipt, _a)
                return is_valid_bool_value(_v) and strict_bool(_v)
        return str(getattr(receipt, 'status', '') or '').strip().lower() in _OK_STATUSES
    return bool(payload_ok)
