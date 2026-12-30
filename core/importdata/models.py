from loguru import logger
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional
from datetime import datetime
import pandas as pd


@dataclass
class WriteTask:
    """数据库写入任务"""
    buffer_key: str  # 缓冲区键（asset_type_task_id）
    data: pd.DataFrame  # 待写入数据
    asset_type: Any  # 资产类型
    data_type: Any  # 数据类型
    priority: int = 0  # 优先级（暂未使用）


class TaskExecutionStatus(Enum):
    """任务执行状态"""
    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    PARTIAL = "partial"  # R3: some symbols failed
    FAILED = "failed"
    CANCELLING = "cancelling"  # 已请求取消, 线程未确认停止, 非终态
    CANCELLED = "cancelled"


@dataclass
class TaskExecutionResult:
    """任务执行结果"""
    task_id: str
    status: TaskExecutionStatus
    total_records: int = 0
    processed_records: int = 0
    failed_records: int = 0  # 单位: 股票/任务项(与processed/total同单位)
    failed_rows: int = 0  # 单位: 数据行(落盘失败行数, 不与failed_records混加)
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    error_message: Optional[str] = None
    execution_time: float = 0.0
    processed_symbols_list: List[str] = field(default_factory=list)

    @property
    def progress(self) -> float:
        """计算进度百分比"""
        if self.total_records == 0:
            return 0.0
        return (self.processed_records / self.total_records) * 100

    @property
    def success(self) -> bool:
        """判断任务是否成功完成"""
        return (self.status == TaskExecutionStatus.COMPLETED and self.failed_records == 0
                and self.failed_rows == 0 and (self.total_records or 0) > 0
                and (self.processed_records or 0) > 0)

    @success.setter
    def success(self, value: bool):
        """兼容旧赋值: 只读派生, 不篡改 status/failed_records
        (旧实现把 PARTIAL 改 FAILED、清失败数冒充全成功)。"""
        pass

    @property
    def progress_percentage(self) -> float:
        """进度百分比（兼容属性）"""
        return self.progress
