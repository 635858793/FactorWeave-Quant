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


class TaskStatus(str, Enum):
    """任务状态"""
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMEOUT_UNKNOWN = "timeout_unknown"  # 超时但底层线程未结束, 非终态
    CANCELLING = "cancelling"  # 取消已请求未确认, 非终态(迭代121)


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
    """任务响应"""
    task_id: str
    status: TaskStatus
    message: str = ""
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None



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
        if _st in ('pending','running','cancelling','timeout_unknown') and self.completed_at is not None:
            raise ValueError(f'{_st}不得带completed_at')
        if _st in ('failed','cancelled'):
            if isinstance(self.result,dict) and self.result.get('success') is True:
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
                if _ist and _ist not in ('completed', 'success', 'ok', 'done'):
                    raise ValueError(f'completed内层状态非完成矛盾: {_ist}')
                if 'success' in self.result and self.result.get('success') is not True:
                    raise ValueError('completed内层success非True矛盾')
                if self.result.get('degraded') is True or str(self.result.get('degraded', '')).strip().lower() in ('true', '1'):
                    raise ValueError('completed内层degraded矛盾')
                if self.result.get('error'):
                    raise ValueError('completed内层error矛盾')
        _now = datetime.now(_tz.utc)
        for _t in (self.started_at, self.completed_at):
            if _t is not None:
                _tt = _t if _t.tzinfo else _t.replace(tzinfo=_tz.utc)
                if (_tt - _now).total_seconds() > 300:
                    raise ValueError('回执时间未来')
        if self.started_at is not None and self.completed_at is not None:
            _a = self.started_at if self.started_at.tzinfo else self.started_at.replace(tzinfo=_tz.utc)
            _b = self.completed_at if self.completed_at.tzinfo else self.completed_at.replace(tzinfo=_tz.utc)
            if _b < _a:
                raise ValueError('completed_at早于started_at')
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

    @field_validator("cpu_percent","memory_percent","uptime_seconds", mode="before")
    @classmethod
    def _strict_float(cls, v):
        if v is None: return v
        import math
        if isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v):
            raise ValueError("数值须有限非bool")
        return float(v)

    @field_validator("active_tasks","completed_tasks","failed_tasks", mode="before")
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
        if not self.node_id.strip() or self.node_id!=self.node_id.strip() or not self.node_name.strip():
            raise ValueError('node_id/node_name须非空白')
        if self.status not in ('healthy','degraded','unhealthy','unknown','active','inactive','unavailable','disabled','busy','overloaded'):
            raise ValueError(f'未知健康状态拒绝: {self.status}')
        if self.last_heartbeat is not None:
            from datetime import timezone as _tz
            _t=self.last_heartbeat if self.last_heartbeat.tzinfo else self.last_heartbeat.replace(tzinfo=_tz.utc)
            if (_t-datetime.now(_tz.utc)).total_seconds()>300:
                raise ValueError('last_heartbeat未来拒绝冒充健康')
        if self.status in ('healthy','active') and self.last_heartbeat is None:
            raise ValueError('healthy须有last_heartbeat,无指标不报健康')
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
        return self
