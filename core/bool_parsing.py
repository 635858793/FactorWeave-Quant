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
# 与 success/ok=True 并存时可接受的正向 status(单独出现仍只认 _OK_STATUSES,
# 防把 ready/sent 等弱状态单独冒充成功;未知/pending/failed 一律冲突拒绝)
_OK_STATUSES_CROSS = _OK_STATUSES + (
    'complete', 'ready', 'sent', 'loaded', 'initialized', 'available',
    'valid', 'resolved', 'imported', 'evaluated', 'booked', 'filled',
    'created', 'updated', 'deleted', 'saved', 'persisted', 'applied',
    'accepted', 'passed', 'pass', 'up', 'online', 'connected', 'enabled',
    'true', '1')
_FAIL_STRINGS = ('false', '0', 'failed', 'failure', 'error', 'fail', 'unhealthy',
                 'degraded', 'unavailable', 'cancelled', 'canceled', 'timeout',
                 'pending', 'queued', 'processing', 'in_progress', 'submitted',
                 'unknown', 'partial', 'stale', 'reconciliation_required')
# 负向标记:非空/strict真即失败(error_code=500/failed='boom'/stale=True
# 不得被 success=True 或 payload_ok 洗白);0/''/'false'/False/None 为无错。
# iter214:补 timeout/cancelled/unknown/incomplete/truncated/
# result_unknown——超时/已取消/结果未知/不完整/截断与 success 并存
# 一律冲突,不得洗白成完整成功(数值 timeout 同样 fail-closed,
# 配置时长请用 timeout_s 等非标记键名)。
_NEGATIVE_KEYS = ('error', 'errors', 'error_code', 'error_message',
                  'failed', 'failure', 'reconciliation_required', 'stale',
                  'persist_pending', 'persist_failed', 'identity_conflict',
                  'is_degraded', '_degraded', '_error',
                  'timeout', 'cancelled', 'canceled', 'unknown',
                  'incomplete', 'truncated', 'result_unknown')
# 正向必备标记:出现即须 strict 真,False/'false'/0/None/歧义一律不算
# 完整成功。cancel_confirmed 全仓仅撤单 details 出现(已核),False=未确认;
# assessed=False=未评估;complete=False=未完整;passed=False=验证未通过
# (iter214:passed 与 success/ok 同级,True 可单独证明、False 必失败)。
_POSITIVE_KEYS = ('assessed', 'cancel_confirmed', 'complete', 'passed')
_MARKER_KEYS = ('success', 'ok', 'status', 'degraded', 'partial') \
    + _NEGATIVE_KEYS + _POSITIVE_KEYS


def _negative_marker_bad(value) -> bool:
    if value is None or value is False:
        return False
    if value is True:
        return True
    if isinstance(value, str):
        return value.strip().lower() not in ('', 'false', '0', 'none', 'null', 'no')
    _num = _as_number(value)
    if _num is not None:
        return _num != 0
    if isinstance(value, (int, float)):
        import math as _math
        return not _math.isfinite(value) or value != 0
    from decimal import Decimal as _Decimal
    if isinstance(value, _Decimal):
        return not value.is_finite() or value != 0
    if isinstance(value, (list, tuple, set, frozenset, dict)):
        return len(value) > 0
    return True  # 未知非空形态 fail-closed


def markers_bad(get, present) -> bool:
    """负向/降级/正向必备标记统一判定(不含 success/ok/status 本身)。

    局部入口(attrs/metadata/回执 details)统一走此口径,禁止各处
    truthiness/`is False`/`is True` 自创判定漏检 degraded=1、
    assessed='false'、error=dict 等形态。"""
    for _k in _NEGATIVE_KEYS:
        if present(_k) and _negative_marker_bad(get(_k)):
            return True
    for _k in ('degraded', 'partial'):
        if present(_k):
            _v = get(_k)
            if _v is None:
                continue
            if not is_valid_bool_value(_v) or strict_bool(_v):
                return True
    for _k in _POSITIVE_KEYS:
        if present(_k):
            _v = get(_k)
            if not is_valid_bool_value(_v) or not strict_bool(_v):
                return True
    return False


def mapping_markers_bad(mapping) -> bool:
    if not isinstance(mapping, dict):
        return True
    return markers_bad(mapping.get, lambda _k: _k in mapping)


def _markers_verdict(get, present):
    """success/ok/status/error/errors/degraded/partial 全部出现标记互核。

    返回 True=有标记且一致成功, False=任一标记失败/冲突/歧义,
    None=无任何标记(由 payload_ok 口径决定)。
    """
    if not any(present(_k) for _k in _MARKER_KEYS):
        return None
    if markers_bad(get, present):
        return False  # 负向/降级/未评估/未确认/身份冲突不得冒充完整成功
    _bool_seen = False
    for _k in ('success', 'ok', 'passed'):
        if present(_k):
            _bool_seen = True
            _v = get(_k)
            if not is_valid_bool_value(_v) or not strict_bool(_v):
                return False
    if present('status'):
        _v = get('status')
        _v = getattr(_v, 'value', _v)  # 枚举 status 取 value
        if not isinstance(_v, str):
            return False
        _s = _v.strip().lower().replace('-', '_').replace(' ', '_')
        _allowed = _OK_STATUSES_CROSS if _bool_seen else _OK_STATUSES
        if _s not in _allowed:
            return False  # status 与 success 冲突/未知状态 fail-closed
    if _bool_seen or present('status'):
        return True
    # 只有 error/degraded 等负向标记且均为空/假:无正向证据,按无标记处理
    return None


def receipt_ok(receipt, *, none_ok=False, payload_ok=False) -> bool:
    """回执 strict 判定:生成器/协程(未执行)、失败 dict、"false" 字符串、
    error/degraded 标记一律不计成功(fail-closed)。

    none_ok: None 视为成功(void 初始化类)。
    payload_ok: 无成功/失败标记的数据载荷(dict 数据/对象)视为成功
                (批量处理返回数据类);带任一标记时仍 strict 全互核。
                未知字符串/非0/1数值即使 payload_ok 也不默认成功
                (状态/计数冒充回执);list/tuple 逐项判定,任一失败即失败。
    """
    import inspect as _inspect
    if _inspect.isawaitable(receipt) or hasattr(receipt, '__next__') \
            or hasattr(receipt, '__anext__'):
        # 未 await 的 Future/协程、未消费迭代器(map/filter/生成器)不是成功回执
        _close = getattr(receipt, 'close', None)
        if callable(_close) and (_inspect.isgenerator(receipt)
                                 or _inspect.iscoroutine(receipt)
                                 or _inspect.isasyncgen(receipt)):
            try:
                _close()
            except Exception:
                pass
        return False
    if receipt is None:
        return bool(none_ok)
    if isinstance(receipt, bool):
        return receipt
    _scalar = _as_number(receipt)  # numpy bool_/整数/浮点标量
    if _scalar is not None:
        import math as _math2
        return _math2.isfinite(_scalar) and _scalar == 1
    if isinstance(receipt, dict):
        if not receipt:
            return False
        _verdict = _markers_verdict(receipt.get, lambda _k: _k in receipt)
        return bool(payload_ok) if _verdict is None else _verdict
    if isinstance(receipt, str):
        _v = receipt.strip().lower()
        if _v in ('true', '1') or _v in _OK_STATUSES:
            return True
        return False  # 失败/未完成(pending等)/未知字符串一律不默认成功
    if isinstance(receipt, (int, float)):
        import math as _math
        if not _math.isfinite(receipt):
            return False  # inf/-inf/NaN 不计成功(payload_ok 也不行)
        if receipt == 1:
            return True
        if receipt == 0:
            return False
        return False  # 非0/1数值(计数/金额)不是成功回执
    # Decimal/numpy 标量等非 int/float 数值:非有限一律拒绝
    import numbers as _numbers
    from decimal import Decimal as _Decimal
    if isinstance(receipt, _Decimal):
        if not receipt.is_finite():
            return False
        if receipt == 1:
            return True
        if receipt == 0:
            return False
        return False  # 非0/1数值(计数/金额)不是成功回执
    if isinstance(receipt, _numbers.Real) and not isinstance(receipt, bool):
        import math as _math
        try:
            _f = float(receipt)
        except (TypeError, ValueError, OverflowError):
            return False
        if not _math.isfinite(_f):
            return False
        if _f == 1:
            return True
        if _f == 0:
            return False
        return False
    if isinstance(receipt, (list, tuple)):
        # 逐项判定:任一失败/未完成项不得被整表真值洗白;空表无证据
        return len(receipt) > 0 and all(
            receipt_ok(_item, payload_ok=payload_ok) for _item in receipt)
    # 鸭子对象:带标记属性须全部互核,否则按载荷口径;属性访问异常 fail-closed
    try:
        _present = {k: hasattr(receipt, k) for k in _MARKER_KEYS}
    except Exception:
        return False
    if any(_present.values()):
        try:
            _verdict = _markers_verdict(
                lambda _k: getattr(receipt, _k, None), lambda _k: _present[_k])
        except Exception:
            return False
        return bool(payload_ok) if _verdict is None else _verdict
    return bool(payload_ok)
