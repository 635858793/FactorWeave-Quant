"""
API数据模型定义

使用Pydantic进行数据验证和序列化
"""

import json
from typing import Dict, Any, Optional, List
from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from enum import Enum

# 节点资源上限 (R8): 单任务入参封顶, 防超大 task_data / symbols / timeout 占满节点。
# executor 侧复用同一组常量做纵深校验 (本地 fallback 不经 HTTP 模型)。
MAX_TASK_DATA_BYTES = 1_000_000
MAX_SYMBOLS = 10_000
MAX_SYMBOL_LEN = 32
MAX_TIMEOUT_SECONDS = 3600
MAX_TASK_ID_LEN = 256
MAX_HEARTBEAT_AGE_SECONDS = 120  # healthy/active心跳年龄上限(默认心跳10s)


def validate_task_data_caps(task_data: Any) -> Dict[str, Any]:
    """校验 task_data 资源上限, 超限抛 ValueError。HTTP 模型与 executor 共用。"""
    if not isinstance(task_data, dict):
        raise ValueError("task_data must be an object")
    # 增量估算:遍历中途超限即拒绝,不先完整序列化物化
    size = 0
    stack = [(task_data, 0)]
    while stack:
        obj, depth = stack.pop()
        if depth > 32:
            raise ValueError("task_data nesting too deep")
        if isinstance(obj, dict):
            size += 2 + len(obj)
            if size > MAX_TASK_DATA_BYTES or len(stack)+len(obj) > 200000:
                raise ValueError(f"task_data too large: >{MAX_TASK_DATA_BYTES} bytes")
            for k, v in obj.items():
                size += len(str(k).encode("utf-8")) + 4
                if size > MAX_TASK_DATA_BYTES or len(stack) > 200000:
                    raise ValueError(f"task_data too large: >{MAX_TASK_DATA_BYTES} bytes")
                stack.append((v, depth + 1))
        elif isinstance(obj, (list, tuple)):
            size += 2 + len(obj)
            if size > MAX_TASK_DATA_BYTES or len(stack)+len(obj) > 200000:
                raise ValueError(f"task_data too large: >{MAX_TASK_DATA_BYTES} bytes")
            # 分批压栈,校验器自身不先物化全部子节点
            for _i in range(0,len(obj),1024):
                stack.extend((v, depth + 1) for v in obj[_i:_i+1024])
                if len(stack) > 200000: raise ValueError("task_data too many nodes")
        elif isinstance(obj, str):
            size += len(obj.encode("utf-8")) + 2
        elif obj is None or isinstance(obj, bool):
            size += 5
        elif isinstance(obj, (int, float)):
            import math as _m
            if isinstance(obj,float) and not _m.isfinite(obj): raise ValueError("task_data non-finite float")
            if isinstance(obj,int) and abs(obj)>10**18: raise ValueError("task_data int too large")
            size += 24
        else:
            size += len(str(obj).encode("utf-8")) + 2
        if size > MAX_TASK_DATA_BYTES:
            raise ValueError(f"task_data too large: >{MAX_TASK_DATA_BYTES} bytes")
    symbols = task_data.get("symbols")
    if symbols is not None:
        if not isinstance(symbols, (list, tuple)):
            raise ValueError("symbols must be a list")
        if len(symbols) > MAX_SYMBOLS:
            raise ValueError(f"too many symbols: {len(symbols)} > {MAX_SYMBOLS}")
        for sym in symbols:
            if not isinstance(sym, str) or not sym.strip() or sym != sym.strip() or len(sym) > MAX_SYMBOL_LEN:
                raise ValueError(f"invalid symbol: {sym!r}")
        if len(set(symbols)) != len(symbols):
            raise ValueError("duplicate symbols")
    return task_data


def _strict_bool_value(v):
    """真bool/0/1/'true'/'false'/'1'/'0'返回bool;歧义返回None。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, int) and v in (0, 1):
        return bool(v)
    if isinstance(v, str) and v.strip().lower() in ('true', 'false', '1', '0'):
        return v.strip().lower() in ('true', '1')
    return None


_COUNT_KEYS = ('failed_count', 'failed_nodes', 'error_count', 'errors_count',
               'failure_count', 'success_count',
               'imported_count', 'symbols_count', 'total_count', 'total_records',
               'completed_count', 'cancelled_count', 'partial_count')


def _result_marker_error(result, *, completed, _depth=0):
    """内层标记互核:degraded/partial/stale/complete歧义、计数非真int、
    success/ok与外层成败矛盾返回原因,否则None。"""
    if not isinstance(result, dict):
        return None
    for _k in ('success', 'ok'):
        if _k in result and result[_k] is not None:
            _v = _strict_bool_value(result[_k])
            if _v is None:
                return f'内层{_k}歧义: {result[_k]!r}'
            if completed and _v is not True:
                return f'completed内层{_k}非True矛盾'
            if not completed and _v is True:
                return f'failed内层{_k}=True矛盾'
    if completed:
        for _k in ('degraded', 'partial', 'stale'):
            if _k in result and result[_k] is not None:
                _v = _strict_bool_value(result[_k])
                if _v is None or _v:
                    return f'completed内层{_k}歧义/真矛盾: {result[_k]!r}'
        for _k in ('complete', 'registered', 'saved_to_db'):
            if _k in result and result[_k] is not None:
                _v = _strict_bool_value(result[_k])
                if _v is None or not _v:
                    return f'completed内层{_k}歧义/假矛盾: {result[_k]!r}'
        if 'is_mock' in result and result['is_mock'] is not None:
            _v = _strict_bool_value(result['is_mock'])
            if _v is None or _v:
                return f'completed内层is_mock歧义/真矛盾: {result["is_mock"]!r}'
    for _k in _COUNT_KEYS:
        if _k in result and result[_k] is not None:
            _v = result[_k]
            if isinstance(_v, bool) or not isinstance(_v, int) or _v < 0:
                return f'内层计数{_k}须真int非负: {_v!r}'
    if completed:
        for _k in ('failed_count', 'failed_nodes', 'error_count', 'errors_count', 'failure_count', 'partial_count', 'cancelled_count'):
            if isinstance(result.get(_k), int) and result[_k] > 0:
                return f'completed内层{_k}>0矛盾'
    # 计数互核:总数须等于分项和(齐全时)
    for _total, _parts in (('symbols_count', ('imported_count', 'failed_count')),
                           ('total_count', ('success_count', 'failed_count'))):
        if all(isinstance(result.get(_k), int) and not isinstance(result.get(_k), bool)
               for _k in (_total,) + _parts):
            if result[_total] != sum(result[_k] for _k in _parts):
                return f'内层计数互核失败: {_total}!={"+".join(_parts)}'
    # 成交价/量门:completed 结果含成交记录时价/量须有限正数,
    # NaN/负价/零量不得报 success(坏价 success=False 由外层落 FAILED)
    if completed:
        import math as _math
        _price_keys = ('fill_price', 'execution_price', 'trade_price', 'price')
        _qty_keys = ('quantity', 'qty', 'volume', 'filled_quantity')
        if any(_k in result for _k in _price_keys) and any(
                _k in result for _k in _qty_keys + ('symbol', 'action', 'side')):
            for _k in _price_keys:
                if _k in result and result[_k] is not None:
                    _v = result[_k]
                    if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                            or not _math.isfinite(_v) or _v <= 0:
                        return f'completed成交价{_k}须有限正数: {_v!r}'
            for _k in _qty_keys:
                if _k in result and result[_k] is not None:
                    _v = result[_k]
                    if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                            or not _math.isfinite(_v) or _v <= 0:
                        return f'completed成交量{_k}须有限正数: {_v!r}'
    # status/error 标记(嵌套层同样适用)
    _ist = str(result.get('status', '')).strip().lower() if result.get('status') is not None else ''
    if completed and _ist in ('failed','failure','error','degraded','partial','stale',
                              'unhealthy','cancelled','canceled','timeout','pending','running'):
        # 取消操作成功:status=cancelled 且 cancelled/confirmed 均 strict 真
        # 是操作完成而非任务完成矛盾;任一假/歧义仍拒绝
        if _ist in ('cancelled', 'canceled') \
                and _strict_bool_value(result.get('cancelled')) is True \
                and _strict_bool_value(result.get('confirmed')) is True:
            pass
        else:
            return f'completed内层status非完成矛盾: {_ist}'
    if completed and (result.get('error') or result.get('errors')):
        return 'completed内层error矛盾'
    if not completed and _ist in ('completed','success','ok','done','complete','healthy'):
        return f'failed内层status成功矛盾: {_ist}'
    # 深递归全查:未知键嵌套 dict/list 同样互核,不只查已知键;
    # 列表全查(不截断 1000),超深/超量/环引用拒绝(fail-closed)
    if _depth == 0:
        # 路径环检测:共享子对象(DAG)合法逐处全查,真环拒绝
        _stack = [(result, 0, False)]
        _path = set()
        _nodes = 0
        while _stack:
            _obj, _d, _exit = _stack.pop()
            if _exit:
                _path.discard(id(_obj))
                continue
            _nodes += 1
            if _nodes > 200000 or _d > 32:
                return '内层标记深查超限(深度/节点数)拒绝'
            if isinstance(_obj, (dict, list, tuple)):
                if id(_obj) in _path:
                    return '内层标记含环引用拒绝'
                _path.add(id(_obj))
                _stack.append((_obj, _d, True))
                if isinstance(_obj, dict):
                    if _obj is not result:
                        _ne = _result_marker_error(_obj, completed=completed, _depth=1)
                        if _ne:
                            return f'嵌套{_ne}'
                    _stack.extend((v, _d + 1, False) for v in _obj.values())
                else:
                    _stack.extend((v, _d + 1, False) for v in _obj)
    return None


def _nonfinite_error(obj):
    """深查非有限 float;超深/超量/环亦拒绝。"""
    import math as _m
    _stack = [(obj, 0, False)]
    _path = set()
    _nodes = 0
    while _stack:
        _o, _d, _exit = _stack.pop()
        if _exit:
            _path.discard(id(_o))
            continue
        _nodes += 1
        if _nodes > 200000 or _d > 32:
            return '数据深查超限拒绝'
        if isinstance(_o, (dict, list, tuple)):
            if id(_o) in _path:
                return '数据含环引用拒绝'
            _path.add(id(_o))
            _stack.append((_o, _d, True))
            _vals = _o.values() if isinstance(_o, dict) else _o
            _stack.extend((v, _d + 1, False) for v in _vals)
        elif isinstance(_o, float) and not _m.isfinite(_o):
            return '数据含NaN/Inf拒绝'
    return None


class TaskStatus(str, Enum):
    """任务状态"""
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMEOUT_UNKNOWN = "timeout_unknown"  # 超时但底层线程未结束, 非终态
    CANCELLING = "cancelling"  # 取消已请求未确认, 非终态(迭代121)
    DEGRADED = "degraded"  # 完成但降级(如本地fallback),非 completed 终态披露


class TaskType(str, Enum):
    """任务类型"""
    DATA_IMPORT = "data_import"
    ANALYSIS = "analysis"
    BACKTEST = "backtest"
    OPTIMIZATION = "optimization"
    CUSTOM = "custom"


class TaskRequest(BaseModel):
    """任务请求"""
    model_config = ConfigDict(extra='forbid', json_schema_extra={'example': {'task_id':'task_123456','task_type':'data_import','task_data':{'symbols':['000001.SZ','000002.SZ'],'data_source':'tongdaxin'},'priority':5,'timeout':300}})
    task_id: str = Field(..., min_length=1, max_length=MAX_TASK_ID_LEN, description="任务ID")
    task_type: TaskType = Field(..., description="任务类型")
    task_data: Dict[str, Any] = Field(default_factory=dict, description="任务数据")
    priority: int = Field(default=5, ge=1, le=10, description="任务优先级（1-10）")
    timeout: int = Field(default=300, ge=1, le=MAX_TIMEOUT_SECONDS, description="任务超时时间（秒）")

    @field_validator("task_id")
    @classmethod
    def _strip_id(cls, v):
        if not isinstance(v,str) or not v.strip() or v!=v.strip():
            raise ValueError('task_id须非空白无首尾空格')
        return v

    @field_validator("task_data")
    @classmethod
    def _cap_task_data(cls, v):
        return validate_task_data_caps(v)

    @field_validator("priority", "timeout", mode="before")
    @classmethod
    def _strict_int(cls, v):
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError("priority/timeout须整数,拒绝bool/浮点")
        return v



class TaskResponse(BaseModel):
    """任务响应(入队ack):extra拒绝、task_id无首尾空格、状态-时间一致。"""
    model_config = ConfigDict(extra='forbid')
    task_id: str = Field(..., min_length=1, max_length=MAX_TASK_ID_LEN)
    status: TaskStatus
    message: str = Field(default="", max_length=2000)
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None

    @field_validator("task_id", "message", mode="before")
    @classmethod
    def _strict_str(cls, v):
        if not isinstance(v, str):
            raise ValueError('task_id/message须字符串')
        return v

    @model_validator(mode='after')
    def _check_consistency(self):
        if not self.task_id.strip() or self.task_id != self.task_id.strip():
            raise ValueError('task_id须非空白无首尾空格')
        from datetime import timezone as _tz
        _now = datetime.now(_tz.utc)
        for _t in (self.started_at, self.completed_at):
            if _t is not None and (_t.astimezone(_tz.utc) - _now).total_seconds() > 300:
                raise ValueError('TaskResponse时间未来')
        if self.started_at is not None and self.completed_at is not None \
                and self.completed_at.astimezone(_tz.utc) < self.started_at.astimezone(_tz.utc):
            raise ValueError('completed_at早于started_at')
        _st = str(getattr(self.status, 'value', self.status))
        if _st == 'pending':
            if self.started_at is not None or self.completed_at is not None:
                raise ValueError('pending不得带started_at/completed_at')
        elif _st in ('running', 'cancelling', 'timeout_unknown'):
            if self.completed_at is not None:
                raise ValueError(f'{_st}不得带completed_at')
            if _st == 'running' and self.started_at is None:
                raise ValueError('running须started_at')
        elif _st in ('completed', 'degraded', 'failed', 'cancelled'):
            if self.completed_at is None:
                raise ValueError(f'{_st}须completed_at')
        return self



class TaskResult(BaseModel):
    """任务结果"""
    task_id: str
    status: TaskStatus
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    execution_time: float = Field(default=0.0, ge=0)

    @field_validator("execution_time", mode="before")
    @classmethod
    def _strict_exec_time(cls, v):
        import math as _m
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not _m.isfinite(v) or v < 0:
            raise ValueError('execution_time须有限非负非bool')
        return float(v)

    @model_validator(mode='after')
    def _check_consistency(self):
        import math as _m
        from datetime import timezone as _tz
        if isinstance(self.execution_time, bool) or not _m.isfinite(float(self.execution_time)):
            raise ValueError('execution_time须有限非负')
        if not isinstance(self.task_id,str) or not self.task_id.strip() or self.task_id!=self.task_id.strip():
            raise ValueError('task_id须非空白')
        _st = str(getattr(self.status, 'value', self.status))
        if self.result is not None:
            _nfe = _nonfinite_error(self.result)
            if _nfe:
                raise ValueError(f'TaskResult result{_nfe}')
        if self.started_at is None and float(self.execution_time) > 0:
            raise ValueError('无started_at不得带execution_time(时长无从互核)')
        if _st == 'degraded':
            if self.completed_at is None or not isinstance(self.result, dict) or not (
                    self.result.get('degraded') is True
                    or str(self.result.get('status', '')).strip().lower() == 'degraded'):
                raise ValueError('degraded须completed_at+内层degraded披露')
            # degraded 内层 success/ok 须 strict bool;success=True 与
            # error/errors/failed_count>0 等失败证据并存即矛盾,不得洗白
            for _k in ('success', 'ok'):
                if _k in self.result and self.result[_k] is not None:
                    _v = _strict_bool_value(self.result[_k])
                    if _v is None:
                        raise ValueError(f'degraded内层{_k}歧义: {self.result[_k]!r}')
                    if _v is True and (self.error or self.result.get('error')
                                       or self.result.get('errors')):
                        raise ValueError(f'degraded内层{_k}=True带error矛盾')
                    if _v is True:
                        for _ck in ('failed_count', 'failed_nodes', 'error_count',
                                    'errors_count', 'failure_count',
                                    'partial_count', 'cancelled_count'):
                            _cv = self.result.get(_ck)
                            if isinstance(_cv, bool) or (
                                    _cv is not None
                                    and (not isinstance(_cv, int) or _cv < 0)):
                                raise ValueError(f'degraded内层计数{_ck}须真int非负: {_cv!r}')
                            if isinstance(_cv, int) and _cv > 0:
                                raise ValueError(f'degraded内层{_k}=True带{_ck}>0矛盾')
            # 计数本身合法性(与 success 无关也须真int非负)
            for _ck in _COUNT_KEYS:
                _cv = self.result.get(_ck)
                if _cv is not None and (isinstance(_cv, bool)
                                        or not isinstance(_cv, int) or _cv < 0):
                    raise ValueError(f'degraded内层计数{_ck}须真int非负: {_cv!r}')
            # 嵌套层 success=True+error/failed_count 同样矛盾
            _stack_deg = [self.result]
            _seen_deg = set()
            while _stack_deg:
                _o = _stack_deg.pop()
                if id(_o) in _seen_deg:
                    continue
                _seen_deg.add(id(_o))
                if isinstance(_o, dict):
                    for _k in ('success', 'ok'):
                        if _k in _o and _o[_k] is not None:
                            _v = _strict_bool_value(_o[_k])
                            if _v is None:
                                raise ValueError(f'degraded嵌套{_k}歧义: {_o[_k]!r}')
                            if _v is True and (_o.get('error') or _o.get('errors')
                                               or any(isinstance(_o.get(_ck), int)
                                                      and not isinstance(_o.get(_ck), bool)
                                                      and _o[_ck] > 0
                                                      for _ck in ('failed_count',
                                                                  'failed_nodes',
                                                                  'error_count',
                                                                  'failure_count'))):
                                raise ValueError(f'degraded嵌套{_k}=True带error/failed_count矛盾')
                    _stack_deg.extend(_o.values())
                elif isinstance(_o, (list, tuple)):
                    _stack_deg.extend(_o)
            _ist_deg = str(self.result.get('status', '')).strip().lower()
            if _ist_deg in ('completed', 'success', 'ok', 'done', 'complete',
                            'healthy') and (
                    self.error or self.result.get('error')
                    or self.result.get('errors')
                    or any(isinstance(self.result.get(_ck), int)
                           and self.result[_ck] > 0
                           for _ck in ('failed_count', 'failed_nodes',
                                       'error_count', 'failure_count'))):
                raise ValueError('degraded内层status成功带error/failed_count矛盾')
        if _st in ('pending', 'running', 'cancelling', 'timeout_unknown'):
            if self.completed_at is not None:
                raise ValueError(f'{_st}不得带completed_at')
            # 非终态禁带终态内层结果:success/ok/status终态/error终态证据
            if isinstance(self.result, dict) and self.result:
                for _k in ('success', 'ok'):
                    if _k in self.result and self.result[_k] is not None:
                        raise ValueError(f'{_st}不得带终态内层{_k}')
                _ist_nr = str(self.result.get('status', '')).strip().lower()
                if _ist_nr in ('completed', 'success', 'ok', 'done', 'complete',
                               'failed', 'failure', 'error', 'degraded',
                               'partial', 'cancelled', 'canceled', 'timeout'):
                    raise ValueError(f'{_st}不得带终态内层status: {_ist_nr}')
                if self.result.get('error') or self.result.get('errors'):
                    raise ValueError(f'{_st}不得带终态内层error')
                for _ck in ('failed_count', 'error_count', 'failure_count',
                            'completed_count', 'cancelled_count'):
                    _cv = self.result.get(_ck)
                    if isinstance(_cv, int) and not isinstance(_cv, bool) and _cv > 0:
                        raise ValueError(f'{_st}不得带终态内层{_ck}>0')
                # 嵌套终态同样拒绝(终态结果藏进 detail 不得绕过)
                _stack_nr = [self.result]
                _seen_nr = set()
                while _stack_nr:
                    _o = _stack_nr.pop()
                    if id(_o) in _seen_nr:
                        continue
                    _seen_nr.add(id(_o))
                    if isinstance(_o, dict):
                        if _o is not self.result:
                            if any(_o.get(_k) is not None
                                   for _k in ('success', 'ok')):
                                raise ValueError(f'{_st}不得带嵌套终态success/ok')
                            _ns = str(_o.get('status', '')).strip().lower()
                            if _ns in ('completed', 'success', 'ok', 'done',
                                       'complete', 'failed', 'failure',
                                       'error', 'degraded', 'partial',
                                       'cancelled', 'canceled', 'timeout'):
                                raise ValueError(f'{_st}不得带嵌套终态status: {_ns}')
                        _stack_nr.extend(_o.values())
                    elif isinstance(_o, (list, tuple)):
                        _stack_nr.extend(_o)
        if _st in ('failed','cancelled'):
            _me = _result_marker_error(self.result, completed=False)
            if _me:
                raise ValueError(f'{_st}{_me}')
            if isinstance(self.result,dict) and str(self.result.get('status','')).strip().lower() in ('completed','success','ok','done','complete'):
                raise ValueError(f'{_st}内层success=True矛盾')
            if _st=='failed' and not (self.error or (isinstance(self.result,dict) and self.result.get('error'))):
                raise ValueError('failed须带error')
        if _st == 'completed':
            if not self.result:
                raise ValueError('completed空结果矛盾')
            if self.completed_at is None:
                raise ValueError('completed须completed_at')
            if self.error:
                raise ValueError('completed不得带error')
            if self.result is None:
                raise ValueError('completed空结果矛盾')
            if isinstance(self.result, dict):
                _ist = str(self.result.get('status', '')).strip().lower()
                if _ist and _ist not in ('completed', 'success', 'ok', 'done', 'complete'):
                    raise ValueError(f'completed内层状态非完成矛盾: {_ist}')
                _me = _result_marker_error(self.result, completed=True)
                if _me:
                    raise ValueError(_me)
                if self.result.get('error') or self.result.get('errors'):
                    raise ValueError('completed内层error矛盾')
                if 'saved_to_db' in self.result and _strict_bool_value(self.result.get('saved_to_db')) is not True:
                    raise ValueError('completed内层saved_to_db非True矛盾')
                # 结果深层非有限数值不得冒充完成
                _stack=[self.result]
                while _stack:
                    _o=_stack.pop()
                    if isinstance(_o,dict): _stack.extend(_o.values())
                    elif isinstance(_o,(list,tuple)): _stack.extend(_o)
                    elif isinstance(_o,float) and not _m.isfinite(_o):
                        raise ValueError('completed结果含NaN/Inf矛盾')
        _now = datetime.now(_tz.utc)
        for _t in (self.started_at, self.completed_at):
            if _t is not None:
                _tt = _t.astimezone(_tz.utc)  # naive按本地时区解释,不当UTC
                if (_tt - _now).total_seconds() > 300:
                    raise ValueError('回执时间未来')
        if self.started_at is not None and self.completed_at is not None:
            _a = self.started_at.astimezone(_tz.utc)
            _b = self.completed_at.astimezone(_tz.utc)
            if _b < _a:
                raise ValueError('completed_at早于started_at')
            # execution_time与墙钟互核:不得远超/远低于实际区间
            _dur = (_b - _a).total_seconds()
            if abs(float(self.execution_time) - _dur) > max(2.0, _dur * 0.1):
                raise ValueError(f'execution_time与起止时间不一致: {self.execution_time} vs {_dur:.3f}')
        elif self.started_at is not None:
            _age = (_now - self.started_at.astimezone(_tz.utc)).total_seconds()
            if float(self.execution_time) > _age + 2.0:
                raise ValueError('execution_time超过已运行墙钟')
        if _st == 'pending' and float(self.execution_time) > 0:
            raise ValueError('pending不得带execution_time')
        return self



class NodeHealth(BaseModel):
    """节点健康状态"""
    node_id: str
    node_name: str
    status: str = "unknown"  # 缺失不补健康
    cpu_percent: Optional[float] = Field(default=None, ge=0, le=100)
    memory_percent: Optional[float] = Field(default=None, ge=0, le=100)
    active_tasks: Optional[int] = Field(default=None, ge=0)
    completed_tasks: Optional[int] = Field(default=None, ge=0)
    failed_tasks: Optional[int] = Field(default=None, ge=0)
    uptime_seconds: Optional[float] = Field(default=None, ge=0)
    last_heartbeat: Optional[datetime] = None  # 缺失不补刚刚心跳
    capabilities: List[str] = Field(default_factory=list, max_length=64)
    cpu_count: Optional[int] = Field(default=None, ge=1, le=4096)
    memory_total: Optional[float] = Field(default=None, gt=0)

    @field_validator("cpu_percent","memory_percent","uptime_seconds", mode="before")
    @classmethod
    def _strict_float(cls, v):
        if v is None: return v
        import math
        if isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v):
            raise ValueError("数值须有限非bool")
        return float(v)

    @field_validator("active_tasks","completed_tasks","failed_tasks","cpu_count", mode="before")
    @classmethod
    def _strict_int(cls, v):
        if v is None: return v
        if isinstance(v,bool) or not isinstance(v,int): raise ValueError("计数须整数拒绝bool")
        return v

    @field_validator("capabilities")
    @classmethod
    def _cap_caps(cls, v):
        if any(not isinstance(x,str) or not x.strip() or len(x)>64 for x in v): raise ValueError("capabilities单项须1..64字符")
        if len(set(v))!=len(v): raise ValueError("capabilities重复")
        return v

    @model_validator(mode='after')
    def _check_health(self):
        if not self.node_id.strip() or self.node_id!=self.node_id.strip() \
                or not self.node_name.strip() or self.node_name!=self.node_name.strip():
            raise ValueError('node_id/node_name须非空白无首尾空格')
        if self.status not in ('healthy','degraded','unhealthy','unknown','active','inactive','unavailable','disabled','busy','overloaded'):
            raise ValueError(f'未知健康状态拒绝: {self.status}')
        _hb_age = None
        if self.last_heartbeat is not None:
            from datetime import timezone as _tz
            if self.last_heartbeat.tzinfo:
                _hb_age = (datetime.now(_tz.utc) - self.last_heartbeat).total_seconds()
            else:
                _hb_age = (datetime.now() - self.last_heartbeat).total_seconds()
            if _hb_age < -300:
                raise ValueError('last_heartbeat未来拒绝冒充健康')
        if self.status in ('healthy','active'):
            # 指标齐全才报healthy,缺任一应报degraded
            _missing = [k for k in ('cpu_percent','memory_percent','active_tasks',
                                    'completed_tasks','failed_tasks','uptime_seconds',
                                    'last_heartbeat') if getattr(self, k) is None]
            if _missing:
                raise ValueError(f'healthy指标不齐全应报degraded: {_missing}')
            if _hb_age is not None and _hb_age > MAX_HEARTBEAT_AGE_SECONDS:
                raise ValueError(f'healthy心跳陈旧拒绝: age={_hb_age:.0f}s>{MAX_HEARTBEAT_AGE_SECONDS}s')
            # 与routes阈值对齐(cpu>80默认max_cpu_percent/mem>90/
            # 内存占用>4096MB默认max_memory_mb):满载不得报healthy/active,
            # 降overloaded供bridge硬门排除,不抛错丢节点信息
            _mem_used_mb = None
            if self.memory_total and self.memory_percent is not None:
                _mem_used_mb = self.memory_total * self.memory_percent / 100.0 / (1024 * 1024)
            if (self.cpu_percent is not None and self.cpu_percent > 80.0) \
                    or (self.memory_percent is not None and self.memory_percent > 90.0) \
                    or (_mem_used_mb is not None and _mem_used_mb > 4096.0):
                self.status = 'overloaded'
            elif self.active_tasks is not None and self.active_tasks >= 4:
                # routes: active>=max_workers(默认4)报busy
                self.status = 'busy'
        return self



class NodeRegistration(BaseModel):
    """节点注册信息"""
    node_id: str = Field(min_length=1, max_length=128)
    node_name: str = Field(min_length=1, max_length=128)
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(ge=1, le=65535)
    capabilities: List[str] = Field(default_factory=list, max_length=64)
    max_workers: int = Field(default=4, ge=1, le=256)

    @field_validator("port","max_workers", mode="before")
    @classmethod
    def _strict_int(cls, v):
        if isinstance(v,bool) or not isinstance(v,int): raise ValueError("port/max_workers须整数拒绝bool")
        return v

    @field_validator("capabilities")
    @classmethod
    def _cap_caps(cls, v):
        if any(not isinstance(x,str) or not x.strip() or len(x)>64 for x in v): raise ValueError("capabilities单项须1..64字符")
        if len(set(v))!=len(v): raise ValueError("capabilities重复")
        return v

    @model_validator(mode='after')
    def _check_identity(self):
        for _k in ('node_id', 'node_name', 'host'):
            _v = getattr(self, _k)
            if not isinstance(_v, str) or not _v.strip() or _v != _v.strip():
                raise ValueError(f'{_k}须非空白无首尾空格')
        if any(c.isspace() for c in self.host) or '://' in self.host or '/' in self.host:
            raise ValueError('host须主机名/IP,不带协议/路径/空格')
        return self



class APIResponse(BaseModel):
    """统一API响应"""
    success: bool
    message: str = ""
    data: Optional[Dict[str, Any]] = None
    error: Optional[str] = None

    @field_validator("success", mode="before")
    @classmethod
    def _strict_success(cls, v):
        if not isinstance(v, bool):
            raise ValueError('success须bool,字符串false不启用')
        return v

    @model_validator(mode='after')
    def _check_mutex(self):
        if self.success and self.error:
            raise ValueError('success=True不得带error')
        if not self.success and not self.error and not self.message:
            raise ValueError('success=False须带error/message')
        if self.data is not None:
            _nfe = _nonfinite_error(self.data)
            if _nfe:
                raise ValueError(f'APIResponse data{_nfe}')
        # data内层标记与外层success互核
        if isinstance(self.data, dict):
            _me = _result_marker_error(self.data, completed=self.success)
            if _me:
                raise ValueError(f'APIResponse data标记矛盾: {_me}')
            _ist = str(self.data.get('status', '')).strip().lower()
            _cancel_ok = (_ist in ('cancelled', 'canceled')
                          and _strict_bool_value(self.data.get('cancelled')) is True
                          and _strict_bool_value(self.data.get('confirmed')) is True)
            if self.success and not _cancel_ok and (_ist in ('failed','failure','error','degraded','partial','stale','unhealthy','cancelled','canceled','timeout')
                                 or self.data.get('error') or self.data.get('errors')):
                raise ValueError('APIResponse success=True但data状态/错误矛盾')
            if not self.success and _ist in ('completed','success','ok','done','complete','healthy'):
                raise ValueError('APIResponse success=False但data状态成功矛盾')
        return self
