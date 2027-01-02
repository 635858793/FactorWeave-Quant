from loguru import logger
#!/usr/bin/env python3
"""
任务调度器

支持定时和计划任务功能，包括：
- Cron表达式调度
- 一次性定时任务
- 重复任务
- 任务依赖管理
- 任务历史记录
"""

import os
import time
import threading
import json
from core.strict_json import strict_json_loads
from typing import Dict, Any, Optional, List, Callable, Union
from datetime import datetime, timedelta
from enum import Enum
from dataclasses import dataclass, asdict
from pathlib import Path
import re
from PyQt5.QtCore import QObject, QTimer, pyqtSignal
from core.services import cron_match

_MAX_INTERVAL_SECONDS = 365 * 86400

def _normalize_dt(value, field="time"):
    """aware datetime转本地naive(保留时刻语义);非datetime拒绝。

    全调度链以本地naive now比较,aware原样落盘会比较抛错被吞假成功。
    """
    if not isinstance(value, datetime):
        raise ValueError(f"{field}必须datetime, got {type(value).__name__}")
    if value.tzinfo is not None and value.utcoffset() is not None:
        return value.astimezone().replace(tzinfo=None)
    return value

def _parse_dt(value, field="time"):
    return _normalize_dt(datetime.fromisoformat(value), field)

def _validate_task_data(task_data):
    """task_data须JSON dict:深拷贝隔离活引用,非有限/非str键/不可序列化拒绝。"""
    if not isinstance(task_data, dict):
        raise ValueError(f"task_data必须dict, got {type(task_data).__name__}")
    import copy as _copy
    data = _copy.deepcopy(task_data)
    def _walk(v):
        if isinstance(v, dict):
            for k, x in v.items():
                if not isinstance(k, str):
                    raise ValueError("task_data键必须str(JSON落盘防静默变型)")
                _walk(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                _walk(x)
    _walk(data)
    json.dumps(data, allow_nan=False)  # NaN/Inf/不可序列化在此拒绝
    return data

def _validate_interval(interval_seconds):
    """有限正整数秒(bool/NaN/Inf/非整数拒绝),上限365天。"""
    import math as _m
    if isinstance(interval_seconds, bool) or not isinstance(interval_seconds, (int, float)):
        raise ValueError(f"interval_seconds必须正整数秒, got {interval_seconds!r}")
    if not _m.isfinite(float(interval_seconds)) or interval_seconds <= 0 \
            or float(interval_seconds) != int(float(interval_seconds)) \
            or interval_seconds > _MAX_INTERVAL_SECONDS:
        raise ValueError(f"interval_seconds非法(须1..{_MAX_INTERVAL_SECONDS}整数秒): {interval_seconds!r}")
    return int(interval_seconds)

def _validate_max_executions(max_executions):
    if max_executions is None:
        return None
    if isinstance(max_executions, bool) or not isinstance(max_executions, int) \
            or not (1 <= max_executions <= 1000000):
        raise ValueError(f"max_executions必须正整数: {max_executions!r}")
    return max_executions

class TaskType(Enum):
    """任务类型"""
    ONE_TIME = "one_time"  # 一次性任务
    RECURRING = "recurring"  # 重复任务
    CRON = "cron"  # Cron表达式任务
    INTERVAL = "interval"  # 间隔任务

class TaskStatus(Enum):
    """任务状态"""
    PENDING = "pending"  # 待执行
    RUNNING = "running"  # 执行中
    COMPLETED = "completed"  # 已完成
    FAILED = "failed"  # 执行失败
    CANCELLED = "cancelled"  # 已取消
    PAUSED = "paused"  # 已暂停

@dataclass
class TaskExecution:
    """任务执行记录"""
    execution_id: str
    scheduled_time: str
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    status: TaskStatus = TaskStatus.PENDING
    result: Optional[Any] = None
    error_message: Optional[str] = None

    def __post_init__(self):
        if not isinstance(self.execution_id, str) or not self.execution_id.strip():
            raise ValueError('execution_id须非空字符串')
        if isinstance(self.status, str):
            self.status = TaskStatus(self.status)
        if not isinstance(self.status, TaskStatus):
            raise ValueError(f'execution status非法: {self.status!r}')
        if not isinstance(self.scheduled_time, str):
            raise ValueError('scheduled_time须ISO字符串')
        _parse_dt(self.scheduled_time, 'scheduled_time')
        _times = {}
        for _f in ('start_time', 'end_time'):
            _v = getattr(self, _f)
            if _v is not None:
                if not isinstance(_v, str):
                    raise ValueError(f'{_f}须ISO字符串或None')
                _times[_f] = _parse_dt(_v, _f)
        if 'start_time' in _times and 'end_time' in _times \
                and _times['end_time'] < _times['start_time']:
            raise ValueError('execution end_time早于start_time')
        if self.error_message is not None and not isinstance(
                self.error_message, str):
            raise ValueError('error_message须字符串或None')

    def to_dict(self) -> dict:
        """转换为字典"""
        data = asdict(self)
        data['status'] = self.status.value
        return data

@dataclass
class ScheduledTask:
    """调度任务"""
    task_id: str
    name: str
    task_type: TaskType
    task_function: str  # 任务函数名称
    task_data: dict
    schedule_expression: Optional[str] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    interval_seconds: Optional[int] = None
    max_executions: Optional[int] = None
    status: TaskStatus = TaskStatus.PENDING
    created_at: str = None
    last_execution_at: Optional[str] = None
    next_execution_at: Optional[str] = None
    execution_count: int = 0
    cancel_requested: bool = False
    executions: List[TaskExecution] = None
    dependencies: List[str] = None

    def __post_init__(self):
        """新建与回读同口径校验(iter221B):坏记录整条拒绝计数披露,
        不接受 interval=-5/max=-1/count=-100/next=2999 类毒化记录。"""
        from core.bool_parsing import strict_bool, is_valid_bool_value
        if not is_valid_bool_value(self.cancel_requested):
            raise ValueError(f'cancel_requested非法: {self.cancel_requested!r}')
        self.cancel_requested = strict_bool(self.cancel_requested)
        for _f in ('task_id', 'name', 'task_function'):
            _v = getattr(self, _f)
            if not isinstance(_v, str) or not _v.strip() or len(_v) > 512:
                raise ValueError(f'{_f}须非空字符串')
        if isinstance(self.task_type, str):
            self.task_type = TaskType(self.task_type)
        if not isinstance(self.task_type, TaskType):
            raise ValueError(f'task_type非法: {self.task_type!r}')
        if isinstance(self.status, str):
            self.status = TaskStatus(self.status)
        if not isinstance(self.status, TaskStatus):
            raise ValueError(f'status非法: {self.status!r}')
        self.task_data = _validate_task_data(self.task_data)
        if self.schedule_expression is not None:
            if not isinstance(self.schedule_expression, str) \
                    or not self.schedule_expression.strip():
                raise ValueError('schedule_expression须非空字符串或None')
            if self.task_type is TaskType.CRON:
                cron_match.parse(self.schedule_expression)
        elif self.task_type is TaskType.CRON:
            raise ValueError('CRON任务须schedule_expression')
        if self.interval_seconds is not None:
            self.interval_seconds = _validate_interval(self.interval_seconds)
        elif self.task_type is TaskType.INTERVAL:
            raise ValueError('INTERVAL任务须interval_seconds')
        self.max_executions = _validate_max_executions(self.max_executions)
        if isinstance(self.execution_count, bool) or not isinstance(
                self.execution_count, int) \
                or not (0 <= self.execution_count <= 1000000):
            raise ValueError(f'execution_count须0..1000000整数: '
                             f'{self.execution_count!r}')
        if self.max_executions is not None \
                and self.execution_count > self.max_executions:
            raise ValueError('execution_count超过max_executions')
        _now = datetime.now()
        _parsed = {}
        for _f in ('start_time', 'end_time', 'created_at',
                   'last_execution_at', 'next_execution_at'):
            _v = getattr(self, _f)
            if _v is not None:
                if not isinstance(_v, str):
                    raise ValueError(f'{_f}须ISO字符串或None')
                _parsed[_f] = _parse_dt(_v, _f)
                setattr(self, _f, _parsed[_f].isoformat())
        if 'start_time' in _parsed and 'end_time' in _parsed \
                and _parsed['end_time'] <= _parsed['start_time']:
            raise ValueError('end_time须晚于start_time')
        for _f in ('created_at', 'last_execution_at'):
            if _f in _parsed and _parsed[_f] > _now + timedelta(minutes=5):
                raise ValueError(f'{_f}在未来拒绝')
        if 'next_execution_at' in _parsed and _parsed['next_execution_at'] \
                > _now + timedelta(days=3660):
            raise ValueError('next_execution_at过远(>10年)拒绝')
        if self.created_at is None:
            self.created_at = _now.isoformat()
        if self.executions is None:
            self.executions = []
        if not isinstance(self.executions, list) or len(self.executions) > 10000 \
                or not all(isinstance(e, TaskExecution)
                           for e in self.executions):
            raise ValueError('executions须TaskExecution列表')
        _exec_ids = [e.execution_id for e in self.executions]
        if len(set(_exec_ids)) != len(_exec_ids):
            raise ValueError('executions含重复execution_id')
        if self.dependencies is None:
            self.dependencies = []
        if not isinstance(self.dependencies, list) \
                or not all(isinstance(d, str) and d.strip()
                           for d in self.dependencies) \
                or len(set(self.dependencies)) != len(self.dependencies) \
                or self.task_id in self.dependencies:
            raise ValueError('dependencies须唯一非空字符串列表且不自依赖')

    def to_dict(self) -> dict:
        """转换为字典"""
        data = asdict(self)
        data['task_type'] = self.task_type.value
        data['status'] = self.status.value
        data['executions'] = [exec.to_dict() for exec in self.executions]
        return data

    @classmethod
    def from_dict(cls, data: dict) -> 'ScheduledTask':
        """从字典创建(深拷贝入参;未知/缺失键拒绝,与新建同口径校验)"""
        import copy as _copy
        if not isinstance(data, dict):
            raise ValueError('调度任务记录须dict')
        data = _copy.deepcopy(data)
        _allowed = {'task_id', 'name', 'task_type', 'task_function',
                    'task_data', 'schedule_expression', 'start_time',
                    'end_time', 'interval_seconds', 'max_executions',
                    'status', 'created_at', 'last_execution_at',
                    'next_execution_at', 'execution_count',
                    'cancel_requested', 'executions', 'dependencies'}
        _unknown = set(data) - _allowed
        if _unknown:
            raise ValueError(f'调度任务未知键拒绝: {sorted(_unknown)}')
        for _req in ('task_id', 'name', 'task_type', 'task_function',
                     'task_data', 'status'):
            if _req not in data:
                raise ValueError(f'调度任务缺{_req}')
        executions_data = data.pop('executions', [])
        if not isinstance(executions_data, list):
            raise ValueError('executions须list')
        executions = []
        for exec_data in executions_data:
            if not isinstance(exec_data, dict):
                raise ValueError('execution记录须dict')
            _e_allowed = {'execution_id', 'scheduled_time', 'start_time',
                          'end_time', 'status', 'result', 'error_message'}
            if set(exec_data) - _e_allowed:
                raise ValueError('execution未知键拒绝')
            if 'execution_id' not in exec_data \
                    or 'scheduled_time' not in exec_data:
                raise ValueError('execution缺必填字段')
            executions.append(TaskExecution(**exec_data))
        return cls(executions=executions, **data)

class CronParser:
    """Cron解析:统一委托 cron_match 单一语义源"""

    @staticmethod
    def _match_field(value, field_expr, lo, hi):
        return cron_match.field_matches(value, field_expr, lo, hi)

    @staticmethod
    def parse_cron(cron_expression: str) -> dict:
        cron_match.parse(cron_expression)
        parts = cron_expression.strip().split()
        return {'minute': parts[0], 'hour': parts[1], 'day': parts[2],
                'month': parts[3], 'weekday': parts[4]}

    @staticmethod
    def get_next_execution_time(cron_expression: str, from_time: datetime = None) -> datetime:
        return cron_match.next_time(cron_expression, from_time)

    @staticmethod
    def _matches_cron(check_time: datetime, cron_parts: dict) -> bool:
        expr = " ".join(cron_parts[k] for k in ('minute','hour','day','month','weekday'))
        return cron_match.matches(expr, check_time)


class TaskScheduler(QObject):
    """任务调度器"""

    # 信号定义
    task_added = pyqtSignal(str)  # 任务ID
    task_started = pyqtSignal(str, str)  # 任务ID, 执行ID
    task_completed = pyqtSignal(str, str, bool)  # 任务ID, 执行ID, 是否成功
    task_failed = pyqtSignal(str, str, str)  # 任务ID, 执行ID, 错误消息
    task_cancelled = pyqtSignal(str)  # 任务ID

    def __init__(self, storage_path: str = "cache/scheduled_tasks.json", parent=None):
        super().__init__(parent)
        self.storage_path = Path(storage_path)
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)

        self.tasks: Dict[str, ScheduledTask] = {}
        self.task_timers: Dict[str, QTimer] = {}
        self.task_executors: Dict[str, Callable] = {}
        self._load_incomplete = False
        self.last_load_bad_count = 0
        self.last_save_error = None
        self._save_lock = threading.RLock()  # 快照->落盘与变更->保存全程串行

        # 主调度定时器 - 延迟初始化
        self.scheduler_timer = None

        # 保存定时器 - 延迟初始化
        self.save_timer = None

        # 加载持久化任务
        self._load_tasks()

    def _ensure_timers(self):
        """确保定时器已初始化"""
        if self.scheduler_timer is None:
            from PyQt5.QtWidgets import QApplication
            if QApplication.instance() is None:
                logger.warning("QApplication未初始化，无法创建调度定时器")
                return
            self.scheduler_timer = QTimer()
            self.scheduler_timer.timeout.connect(self._check_scheduled_tasks)
            self.scheduler_timer.start(60000)  # 每分钟检查一次

        if self.save_timer is None:
            from PyQt5.QtWidgets import QApplication
            if QApplication.instance() is None:
                logger.warning("QApplication未初始化，无法创建保存定时器")
                return
            self.save_timer = QTimer()
            self.save_timer.timeout.connect(self._save_tasks)
            self.save_timer.start(300000)  # 每5分钟保存一次

    def _get_save_lock(self):
        return self.__dict__.setdefault('_save_lock', threading.RLock())

    def register_task_executor(self, function_name: str, executor: Callable):
        self.task_executors[function_name] = executor
        if getattr(self,'_pending_resume',False):
            self._pending_resume=False; self._resume_pending_tasks()
        logger.info(f"注册任务执行器: {function_name}")

    def schedule_one_time_task(self, task_id: str, name: str, function_name: str,
                               task_data: dict, execution_time: datetime) -> bool:
        """调度一次性任务"""
        try:
            execution_time = _normalize_dt(execution_time, "execution_time")
            task = ScheduledTask(
                task_id=task_id,
                name=name,
                task_type=TaskType.ONE_TIME,
                task_function=function_name,
                task_data=_validate_task_data(task_data),
                start_time=execution_time.isoformat(),
                next_execution_at=execution_time.isoformat(),
                max_executions=1
            )

            return self._add_task(task)

        except Exception as e:
            logger.error(f"调度一次性任务失败: {e}")
            return False

    def schedule_recurring_task(self, task_id: str, name: str, function_name: str,
                                task_data: dict, interval_seconds: int,
                                start_time: datetime = None, end_time: datetime = None,
                                max_executions: int = None) -> bool:
        """调度重复任务"""
        try:
            interval_seconds = _validate_interval(interval_seconds)
            max_executions = _validate_max_executions(max_executions)
            if start_time is None:
                start_time = datetime.now()
            start_time = _normalize_dt(start_time, "start_time")
            if end_time is not None:
                end_time = _normalize_dt(end_time, "end_time")
                if end_time <= start_time:
                    logger.error("调度重复任务失败: end_time须晚于start_time")
                    return False

            task = ScheduledTask(
                task_id=task_id,
                name=name,
                task_type=TaskType.INTERVAL,
                task_function=function_name,
                task_data=_validate_task_data(task_data),
                interval_seconds=interval_seconds,
                start_time=start_time.isoformat(),
                end_time=end_time.isoformat() if end_time else None,
                next_execution_at=start_time.isoformat(),
                max_executions=max_executions
            )

            return self._add_task(task)

        except Exception as e:
            logger.error(f"调度重复任务失败: {e}")
            return False

    def schedule_cron_task(self, task_id: str, name: str, function_name: str,
                           task_data: dict, cron_expression: str,
                           start_time: datetime = None, end_time: datetime = None) -> bool:
        """调度Cron任务"""
        try:
            if start_time is None:
                start_time = datetime.now()
            start_time = _normalize_dt(start_time, "start_time")
            if end_time is not None:
                end_time = _normalize_dt(end_time, "end_time")
                if end_time <= start_time:
                    logger.error("调度Cron任务失败: end_time须晚于start_time")
                    return False

            # 计算下次执行时间
            next_execution = CronParser.get_next_execution_time(cron_expression, start_time)

            task = ScheduledTask(
                task_id=task_id,
                name=name,
                task_type=TaskType.CRON,
                task_function=function_name,
                task_data=_validate_task_data(task_data),
                schedule_expression=cron_expression,
                start_time=start_time.isoformat(),
                end_time=end_time.isoformat() if end_time else None,
                next_execution_at=next_execution.isoformat()
            )

            return self._add_task(task)

        except Exception as e:
            logger.error(f"调度Cron任务失败: {e}")
            return False

    def cancel_task(self, task_id: str) -> bool:
        with self._get_save_lock():
            return self._cancel_task_impl(task_id)

    def _cancel_task_impl(self, task_id: str) -> bool:
        """取消任务"""
        try:
            if task_id not in self.tasks:
                logger.warning(f"任务不存在: {task_id}")
                return False

            task = self.tasks[task_id]
            if task.status in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED):
                return False
            prev_status = task.status
            task.cancel_requested = True
            if task.status == TaskStatus.RUNNING:
                if not self._save_tasks():
                    task.cancel_requested = False
                    return False
                logger.info(f"取消已请求(运行中): {task_id}")
                return True
            task.status = TaskStatus.CANCELLED
            if not self._save_tasks():
                # 迭代71: 先落盘后停定时器,失败回滚且定时器仍在
                task.status = prev_status
                task.cancel_requested = False
                return False
            if task_id in self.task_timers:
                self.task_timers[task_id].stop()
                del self.task_timers[task_id]
            self.task_cancelled.emit(task_id)
            logger.info(f"取消任务: {task_id}")
            return True

        except Exception as e:
            logger.error(f"取消任务失败: {e}")
            return False

    def pause_task(self, task_id: str) -> bool:
        with self._get_save_lock():
            return self._pause_task_impl(task_id)

    def _pause_task_impl(self, task_id: str) -> bool:
        """暂停任务"""
        try:
            if task_id not in self.tasks:
                return False

            task = self.tasks[task_id]
            if task.status == TaskStatus.PENDING:
                task.status = TaskStatus.PAUSED
                if not self._save_tasks():
                    task.status = TaskStatus.PENDING
                    return False

                # 取消定时器
                if task_id in self.task_timers:
                    self.task_timers[task_id].stop()
                    del self.task_timers[task_id]

                logger.info(f"暂停任务: {task_id}")
                return True

            return False

        except Exception as e:
            logger.error(f"暂停任务失败: {e}")
            return False

    def resume_task(self, task_id: str) -> bool:
        with self._get_save_lock():
            return self._resume_task_impl(task_id)

    def _resume_task_impl(self, task_id: str) -> bool:
        """恢复任务"""
        try:
            if task_id not in self.tasks:
                return False

            task = self.tasks[task_id]
            if task.status == TaskStatus.PAUSED:
                task.status = TaskStatus.PENDING
                if not self._save_tasks():
                    task.status = TaskStatus.PAUSED
                    return False
                from core.bool_parsing import receipt_ok as _rok
                if not _rok(self._schedule_next_execution(task)):
                    logger.error(f"恢复调度失败,不报恢复成功: {task_id} status={task.status}")
                    return False

                logger.info(f"恢复任务: {task_id}")
                return True

            return False

        except Exception as e:
            logger.error(f"恢复任务失败: {e}")
            return False

    def get_task_info(self, task_id: str) -> Optional[dict]:
        """获取任务信息"""
        if task_id in self.tasks:
            return self.tasks[task_id].to_dict()
        return None

    def get_all_tasks(self) -> List[dict]:
        """获取所有任务"""
        return [task.to_dict() for task in self.tasks.values()]

    def get_active_tasks(self) -> List[dict]:
        """获取活跃任务"""
        return [
            task.to_dict()
            for task in self.tasks.values()
            if task.status in [TaskStatus.PENDING, TaskStatus.RUNNING]
        ]

    def _add_task(self, task: ScheduledTask) -> bool:
        with self._get_save_lock():
            return self.__add_task_impl(task)

    def __add_task_impl(self, task: ScheduledTask) -> bool:
        """添加任务"""
        try:
            if task.task_id in self.tasks:
                logger.warning(f"任务已存在: {task.task_id}")
                return False

            self.tasks[task.task_id] = task
            if not self._save_tasks():
                del self.tasks[task.task_id]
                logger.error(f"添加任务落盘失败已回滚: {task.task_id}")
                return False
            self.task_added.emit(task.task_id)

            # 调度下次执行:失败不得返True假成功
            if not self._schedule_next_execution(task):
                logger.error(f"添加任务调度失败: {task.task_id}")
                return False

            logger.info(f"添加任务: {task.task_id}")
            return True

        except Exception as e:
            logger.error(f"添加任务失败: {e}")
            return False

    def _schedule_next_execution(self, task: ScheduledTask) -> bool:
        """调度下次执行;失败标FAILED返False,不吞错假成功。"""
        try:
            if task.status not in [TaskStatus.PENDING]:
                return task.status in (TaskStatus.COMPLETED, TaskStatus.RUNNING)

            if not task.next_execution_at:
                raise ValueError("next_execution_at缺失")

            next_time = _parse_dt(task.next_execution_at, "next_execution_at")
            task.next_execution_at = next_time.isoformat()
            now = datetime.now()

            if next_time <= now:
                # 立即执行
                self._execute_task(task.task_id)
            else:
                # 延迟执行
                # QTimer int毫秒上限约24.8天,远期任务分段唤醒复查不提前执行
                delay_ms = min(int((next_time - now).total_seconds() * 1000), 24 * 3600 * 1000)
                self._ensure_timers()
                timer = QTimer()
                timer.setSingleShot(True)
                timer.timeout.connect(lambda tid=task.task_id: self._on_timer_due(tid))
                timer.start(delay_ms)

                _old=self.task_timers.get(task.task_id)
                if _old is not None:
                    try: _old.stop()
                    except Exception: pass
                self.task_timers[task.task_id] = timer

                logger.info(f"调度任务 {task.task_id}，执行时间: {next_time}")
            return True

        except Exception as e:
            logger.error(f"调度任务执行失败: {e}")
            task.status = TaskStatus.FAILED
            task.next_execution_at = None
            self.last_save_error = f"schedule_failed:{task.task_id}:{e}"
            if not self._save_tasks():
                task.cancel_requested = True
            return False

    def _on_timer_due(self, task_id: str):
        task = self.tasks.get(task_id)
        if not task or task.status != TaskStatus.PENDING:
            return
        if getattr(task, 'cancel_requested', False):
            task.status = TaskStatus.CANCELLED
            task.next_execution_at = None
            self._save_tasks()
            return
        self.task_timers.pop(task_id, None)
        try:
            _next = _parse_dt(task.next_execution_at) if task.next_execution_at else None
        except Exception as e:
            logger.error(f"任务时间解析失败标FAILED: {task_id}: {e}")
            task.status = TaskStatus.FAILED; task.next_execution_at = None
            self._save_tasks()
            return
        if _next and _next > datetime.now():
            task.next_execution_at = _next.isoformat()
            self._schedule_next_execution(task)  # 分段唤醒未到期,继续等
            return
        self._execute_task(task_id)

    def _execute_task(self, task_id: str):
        """执行任务"""
        try:
            if task_id not in self.tasks:
                return

            task = self.tasks[task_id]

            # 检查任务状态(取消请求/终态不得复活重跑,迭代72)
            if task.status != TaskStatus.PENDING:
                return
            if getattr(task, 'cancel_requested', False):
                task.status = TaskStatus.CANCELLED
                task.next_execution_at = None
                self._save_tasks()
                return

            # 检查依赖
            if not self._check_dependencies(task):
                logger.warning(f"任务依赖未满足: {task_id}")
                # 删timer条目让周期检查在依赖满足后重试,不死等
                self.task_timers.pop(task_id, None)
                return

            # 创建执行记录
            execution_id = f"{task_id}_{int(time.time())}"
            execution = TaskExecution(
                execution_id=execution_id,
                scheduled_time=task.next_execution_at,
                start_time=datetime.now().isoformat(),
                status=TaskStatus.RUNNING
            )

            task.executions.append(execution)
            self._trim_executions()
            task.status = TaskStatus.RUNNING
            task.execution_count += 1
            task.last_execution_at = execution.start_time
            if not self._save_tasks():
                # 迭代71: RUNNING未落盘不执行,防崩溃重启重复执行
                task.status = TaskStatus.PENDING
                task.execution_count -= 1
                task.executions.pop()
                logger.error(f"执行前落盘失败,拒绝执行: {task_id}")
                return

            # 发送开始信号
            self.task_started.emit(task_id, execution_id)

            # 执行任务
            success, result, error_message = self._run_task_function(task)

            # 更新执行记录
            execution.end_time = datetime.now().isoformat()
            execution.result = result
            execution.error_message = error_message
            execution.status = TaskStatus.COMPLETED if success else TaskStatus.FAILED

            # 发送完成信号
            if success:
                self.task_completed.emit(task_id, execution_id, True)
            else:
                self.task_failed.emit(task_id, execution_id, error_message)

            self._calculate_next_execution(task, success=success)
            if not self._save_tasks():
                # 终态/下次时间未落盘: 标记待对账并停定时器防自动重跑
                task.cancel_requested = True
                self.last_save_error = task_id
                logger.error(f"执行终态落盘失败待对账,阻止重跑: {task_id}")

            # 清理定时器
            if task_id in self.task_timers:
                del self.task_timers[task_id]

        except Exception as e:
            logger.error(f"执行任务失败: {e}")
            if task_id in self.tasks:
                _t = self.tasks[task_id]
                _t.status = TaskStatus.FAILED
                for _ex in _t.executions:
                    if _ex.status == TaskStatus.RUNNING:
                        _ex.status = TaskStatus.FAILED
                        _ex.end_time = datetime.now().isoformat()
                        _ex.error_message = str(e)
                if not self._save_tasks():
                    _t.cancel_requested = True
                    self.last_save_error = task_id
                self.task_failed.emit(task_id, "", str(e))

    def _run_task_function(self, task: ScheduledTask) -> tuple[bool, Any, str]:
        """运行任务函数"""
        try:
            if task.task_function not in self.task_executors:
                return False, None, f"未找到任务执行器: {task.task_function}"

            executor = self.task_executors[task.task_function]
            import copy as _copy
            result = executor(_copy.deepcopy(task.task_data))
            return self._receipt_verdict(result)
        except Exception as e:
            return False, None, str(e)

    @staticmethod
    def _receipt_verdict(result):
        """执行回执核验:(success,result,error)。矛盾标记/Future未完成/
        负数NaN/[False]等一律失败;数值回执须有限正数;数据载荷dict
        无标记可成功但带标记全互核(receipt_ok)。"""
        import concurrent.futures as _cf
        import inspect as _inspect
        import math as _m
        # Future:已完成核内层结果,未完成/取消/异常拒绝(不阻塞调度线程等待)
        if isinstance(result, _cf.Future) or _inspect.isawaitable(result) \
                and hasattr(result, 'done') and hasattr(result, 'result'):
            if result.cancelled():
                return False, None, "任务执行Future已取消"
            if not result.done():
                return False, None, "任务执行返回未完成Future,拒绝假完成"
            _exc = result.exception()
            if _exc is not None:
                return False, None, f"任务执行Future异常: {_exc}"
            return TaskScheduler._receipt_verdict(result.result())
        if _inspect.isgenerator(result) or _inspect.iscoroutine(result) \
                or _inspect.isasyncgen(result):
            try:
                result.close()
            except Exception:
                pass
            return False, None, "任务执行返回生成器/协程未消费,拒绝假完成"
        if result is None:
            return False, result, "任务执行返回None无回执"
        if isinstance(result, bool):
            return (True, result, "") if result else (False, result, "任务执行返回False")
        # 数值回执:有限正数才成功(计数/金额),负数/零/NaN/Inf失败
        from decimal import Decimal as _Dec
        _num = None
        if isinstance(result, (int, float)):
            _num = float(result)
        elif isinstance(result, _Dec):
            _num = float(result) if result.is_finite() else float('nan')
        elif type(result).__module__.startswith('numpy') and hasattr(result, 'item'):
            try:
                _num = float(result)
            except (TypeError, ValueError, OverflowError):
                _num = float('nan')
        if _num is not None:
            if _m.isfinite(_num) and _num > 0:
                return True, result, ""
            return False, result, f"任务执行数值回执非有限正数: {result!r}"
        from core.bool_parsing import receipt_ok
        if receipt_ok(result, payload_ok=True):
            return True, result, ""
        _err = ""
        if isinstance(result, dict):
            _err = str(result.get('error') or result.get('error_message')
                       or result.get('message') or '')
        return False, result, _err or f"任务执行回执未通过核验: {type(result).__name__}"

    def _calculate_next_execution(self, task: ScheduledTask, success: bool = True):
        """计算下次执行时间"""
        if getattr(task, 'cancel_requested', False):
            task.status = TaskStatus.CANCELLED
            task.next_execution_at = None
            self.task_cancelled.emit(task.task_id)
            return
        try:
            # 检查是否已达到最大执行次数
            if task.max_executions and task.execution_count >= task.max_executions:
                # 失败终态不得变COMPLETED满足下游依赖
                task.status = TaskStatus.COMPLETED if success else TaskStatus.FAILED
                task.next_execution_at = None
                return

            now = datetime.now()

            # 检查结束时间
            if task.end_time:
                end_time = _parse_dt(task.end_time, "end_time")
                if now >= end_time:
                    task.status = TaskStatus.COMPLETED if success else TaskStatus.FAILED
                    task.next_execution_at = None
                    return

            # 根据任务类型计算下次执行时间
            if task.task_type == TaskType.ONE_TIME:
                task.status = TaskStatus.COMPLETED if success else TaskStatus.FAILED
                task.next_execution_at = None

            elif task.task_type == TaskType.INTERVAL:
                try:
                    task.interval_seconds = _validate_interval(task.interval_seconds)
                except ValueError:
                    task.interval_seconds = None
                if task.interval_seconds:
                    next_time = now + timedelta(seconds=task.interval_seconds)
                    task.next_execution_at = next_time.isoformat()
                    task.status = TaskStatus.PENDING
                    self._schedule_next_execution(task)
                else:
                    logger.error(f"INTERVAL任务无有效interval: {task.task_id}")
                    task.status = TaskStatus.FAILED
                    task.next_execution_at = None

            elif task.task_type == TaskType.CRON:
                if task.schedule_expression:
                    next_time = CronParser.get_next_execution_time(task.schedule_expression, now)
                    task.next_execution_at = next_time.isoformat()
                    task.status = TaskStatus.PENDING
                    self._schedule_next_execution(task)
                else:
                    logger.error(f"CRON任务无表达式: {task.task_id}")
                    task.status = TaskStatus.FAILED
                    task.next_execution_at = None

        except Exception as e:
            logger.error(f"计算下次执行时间失败: {e}")
            task.status = TaskStatus.FAILED

    def _check_dependencies(self, task: ScheduledTask) -> bool:
        """检查任务依赖"""
        try:
            for dep_task_id in task.dependencies:
                if dep_task_id not in self.tasks:
                    return False

                dep_task = self.tasks[dep_task_id]
                if dep_task.status not in [TaskStatus.COMPLETED]:
                    return False

            return True

        except Exception as e:
            logger.error(f"检查任务依赖失败: {e}")
            return False

    def _check_scheduled_tasks(self):
        """检查调度任务;逐任务隔离,aware归一,坏时间标FAILED不吞整轮。"""
        now = datetime.now()
        for task in list(self.tasks.values()):
            try:
                if not (task.status == TaskStatus.PENDING and task.next_execution_at
                        and task.task_id not in self.task_timers):
                    continue
                if getattr(task, 'cancel_requested', False):
                    continue
                next_time = _parse_dt(task.next_execution_at, "next_execution_at")
                task.next_execution_at = next_time.isoformat()
                if next_time <= now:
                    self._execute_task(task.task_id)
            except Exception as e:
                logger.error(f"检查调度任务失败标FAILED {task.task_id}: {e}")
                task.status = TaskStatus.FAILED
                task.next_execution_at = None
                if not self._save_tasks():
                    task.cancel_requested = True
                    self.last_save_error = task.task_id

    def _load_tasks(self):
        """加载持久化任务"""
        try:
            if self.storage_path.exists():
                from core.strict_json import strict_json_load_file as _sjf221
                data = _sjf221(self.storage_path, 1024 * 1024)

                if not isinstance(data, dict) or not isinstance(data.get('tasks', []), list):
                    raise ValueError("调度任务文件顶层结构非法")
                bad = 0
                for task_data in data.get('tasks', []):
                    try:
                        task = ScheduledTask.from_dict(dict(task_data))
                        if task.task_id in self.tasks:
                            bad += 1
                            logger.error(f"调度任务重复task_id拒绝覆盖: {task.task_id}")
                            continue
                        self.tasks[task.task_id] = task
                    except Exception as e:
                        bad += 1
                        logger.error(f"调度任务记录损坏已跳过: {e}")
                self.last_load_bad_count = bad
                if bad:
                    self._load_incomplete = True
                    logger.error(f"{bad}条调度任务记录损坏,保存前将备份原文件")
                logger.info(f"加载了 {len(self.tasks)} 个调度任务")
                self._recover_running()
                self._trim_executions()
                self._pending_resume=True  # 执行器注册后才恢复,防重启误杀

        except Exception as e:
            # 整体损坏也置 incomplete,下次保存前备份原件不无痕覆盖(迭代72)
            self._load_incomplete = True
            self.last_load_error = str(e)
            logger.error(f"加载调度任务失败: {e}")

    # 执行历史限长: 每任务保留最近 N 条终态, RUNNING 不裁
    _MAX_EXECUTIONS_PER_TASK = 50

    def _recover_running(self):
        """RUNNING 回收: 上次进程崩溃时在跑的执行不可能还在跑,
        标 interrupted; 任务未达上限回 PENDING 立即重排
        (at-least-once, 任务函数需幂等), 达上限标 FAILED。"""
        now = datetime.now()
        for task in self.tasks.values():
            interrupted = False
            for execution in task.executions:
                if execution.status == TaskStatus.RUNNING:
                    execution.status = TaskStatus.FAILED
                    execution.end_time = now.isoformat()
                    execution.error_message = (
                        'interrupted by restart; rescheduled')
                    interrupted = True
            if interrupted or task.status == TaskStatus.RUNNING:
                if getattr(task, 'cancel_requested', False):
                    task.status = TaskStatus.CANCELLED
                    task.next_execution_at = None
                elif task.status in (TaskStatus.COMPLETED, TaskStatus.FAILED,
                                     TaskStatus.CANCELLED):
                    pass  # 终态任务只修执行记录,不被RUNNING残留拉回重跑
                elif (task.max_executions
                        and task.execution_count >= task.max_executions):
                    task.status = TaskStatus.FAILED
                else:
                    task.status = TaskStatus.PENDING
                    task.next_execution_at = now.isoformat()

    def _trim_executions(self):
        for task in self.tasks.values():
            finished = [e for e in task.executions
                        if e.status != TaskStatus.RUNNING]
            if len(finished) <= self._MAX_EXECUTIONS_PER_TASK:
                continue
            keep = {id(e) for e in
                    finished[-self._MAX_EXECUTIONS_PER_TASK:]}
            task.executions = [
                e for e in task.executions
                if e.status == TaskStatus.RUNNING or id(e) in keep]

    def _save_tasks(self) -> bool:
        with self._get_save_lock():
            return self._save_tasks_locked()

    def _save_tasks_locked(self) -> bool:
        """保存任务到文件,返回是否真落盘"""
        try:
            self._trim_executions()
            data = {
                'tasks': [task.to_dict() for task in self.tasks.values()],
                'saved_at': datetime.now().isoformat()
            }
            # 原子写: 同目录临时文件 + fsync + os.replace,
            # 崩溃不写坏原文件 (旧: 直接覆盖, 半写即全丢)
            import tempfile
            directory = str(self.storage_path.parent)
            os.makedirs(directory, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(
                dir=directory, prefix='.tasks-', suffix='.tmp')
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)
                    f.flush()
                    os.fsync(f.fileno())
                if self._load_incomplete and self.storage_path.exists():
                    # 加载曾丢坏记录:覆盖前备份原文件,防坏条后任务永久丢弃无痕
                    import shutil
                    shutil.copy2(self.storage_path, str(self.storage_path) + '.pre-overwrite.bak')
                    self._load_incomplete = False
                os.replace(tmp_path, self.storage_path)
            except BaseException:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise

            self.last_save_error = None
            return True
        except Exception as e:
            logger.error(f"保存调度任务失败: {e}")
            self.last_save_error = str(e)
            return False

    def _resume_pending_tasks(self):
        """恢复待执行的任务"""
        try:
            for task in self.tasks.values():
                if task.status == TaskStatus.PENDING and not getattr(task, 'cancel_requested', False):
                    self._schedule_next_execution(task)

        except Exception as e:
            logger.error(f"恢复待执行任务失败: {e}")

# 全局服务实例
_task_scheduler = None

def get_task_scheduler() -> TaskScheduler:
    """获取任务调度器实例"""
    global _task_scheduler
    if _task_scheduler is None:
        _task_scheduler = TaskScheduler()
    return _task_scheduler
