"""
API数据模型定义

使用Pydantic进行数据验证和序列化
"""

import json
from typing import Dict, Any, Optional, List
from datetime import datetime
from pydantic import BaseModel, Field, field_validator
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
    try:
        size = len(json.dumps(task_data, ensure_ascii=False, default=str).encode("utf-8"))
    except (TypeError, ValueError) as e:
        raise ValueError(f"task_data not serializable: {e}") from e
    if size > MAX_TASK_DATA_BYTES:
        raise ValueError(f"task_data too large: {size} > {MAX_TASK_DATA_BYTES} bytes")
    symbols = task_data.get("symbols")
    if symbols is not None:
        if not isinstance(symbols, (list, tuple)):
            raise ValueError("symbols must be a list")
        if len(symbols) > MAX_SYMBOLS:
            raise ValueError(f"too many symbols: {len(symbols)} > {MAX_SYMBOLS}")
        for sym in symbols:
            if not isinstance(sym, str) or not sym or len(sym) > MAX_SYMBOL_LEN:
                raise ValueError(f"invalid symbol: {sym!r}")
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
    task_id: str = Field(..., min_length=1, max_length=MAX_TASK_ID_LEN, description="任务ID")
    task_type: TaskType = Field(..., description="任务类型")
    task_data: Dict[str, Any] = Field(default_factory=dict, description="任务数据")
    priority: int = Field(default=5, ge=1, le=10, description="任务优先级（1-10）")
    timeout: int = Field(default=300, ge=1, le=MAX_TIMEOUT_SECONDS, description="任务超时时间（秒）")

    @field_validator("task_data")
    @classmethod
    def _cap_task_data(cls, v):
        return validate_task_data_caps(v)

    class Config:
        json_schema_extra = {
            "example": {
                "task_id": "task_123456",
                "task_type": "data_import",
                "task_data": {
                    "symbols": ["000001.SZ", "000002.SZ"],
                    "data_source": "tongdaxin"
                },
                "priority": 5,
                "timeout": 300
            }
        }


class TaskResponse(BaseModel):
    """任务响应"""
    task_id: str
    status: TaskStatus
    message: str = ""
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None

    class Config:
        json_schema_extra = {
            "example": {
                "task_id": "task_123456",
                "status": "running",
                "message": "任务正在执行中",
                "started_at": "2025-10-23T23:00:00",
                "completed_at": None
            }
        }


class TaskResult(BaseModel):
    """任务结果"""
    task_id: str
    status: TaskStatus
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    execution_time: float = 0.0

    class Config:
        json_schema_extra = {
            "example": {
                "task_id": "task_123456",
                "status": "completed",
                "result": {"records_imported": 500, "symbols_count": 2},
                "error": None,
                "started_at": "2025-10-23T23:00:00",
                "completed_at": "2025-10-23T23:05:00",
                "execution_time": 300.5
            }
        }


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
    last_heartbeat: datetime = None  # 缺失不补刚刚心跳
    capabilities: List[str] = Field(default_factory=list)

    class Config:
        json_schema_extra = {
            "example": {
                "node_id": "node_001",
                "node_name": "Worker Node 1",
                "status": "healthy",
                "cpu_percent": 45.2,
                "memory_percent": 60.5,
                "active_tasks": 2,
                "completed_tasks": 150,
                "failed_tasks": 3,
                "uptime_seconds": 86400.0,
                "last_heartbeat": "2025-10-23T23:20:00"
            }
        }


class NodeRegistration(BaseModel):
    """节点注册信息"""
    node_id: str = Field(min_length=1, max_length=128)
    node_name: str = Field(min_length=1, max_length=128)
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(ge=1, le=65535)
    capabilities: List[str] = Field(default_factory=list, max_length=64)
    max_workers: int = Field(default=4, ge=1, le=256)

    class Config:
        json_schema_extra = {
            "example": {
                "node_id": "node_001",
                "node_name": "Worker Node 1",
                "host": "192.168.1.100",
                "port": 8900,
                "capabilities": ["data_import", "analysis", "backtest"],
                "max_workers": 4
            }
        }


class APIResponse(BaseModel):
    """统一API响应"""
    success: bool
    message: str = ""
    data: Optional[Dict[str, Any]] = None
    error: Optional[str] = None

    class Config:
        json_schema_extra = {
            "example": {
                "success": True,
                "message": "操作成功",
                "data": {"task_id": "task_123456"},
                "error": None
            }
        }
