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
import json
from typing import Dict, Any, Optional, List, Callable, Union
from datetime import datetime, timedelta
from enum import Enum
from dataclasses import dataclass, asdict
from pathlib import Path
import re
from PyQt5.QtCore import QObject, QTimer, pyqtSignal
from core.services import cron_match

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

    # 调度配置
    schedule_expression: Optional[str] = None  # Cron表达式或时间表达式
    start_time: Optional[str] = None  # 开始时间
    end_time: Optional[str] = None  # 结束时间
    interval_seconds: Optional[int] = None  # 间隔秒数
    max_executions: Optional[int] = None  # 最大执行次数

    # 任务状态
    status: TaskStatus = TaskStatus.PENDING
    created_at: str = None
    last_execution_at: Optional[str] = None
    next_execution_at: Optional[str] = None
    execution_count: int = 0
    cancel_requested: bool = False

    # 执行历史
    executions: List[TaskExecution] = None

    # 依赖关系
    dependencies: List[str] = None  # 依赖的任务ID列表

    def __post_init__(self):
        # 迭代121: 落盘 "false" 不得真值把任务当已取消跳过
        from core.bool_parsing import strict_bool
        self.cancel_requested = strict_bool(self.cancel_requested, default=False)
        if self.created_at is None:
            self.created_at = datetime.now().isoformat()
        if self.executions is None:
            self.executions = []
        if self.dependencies is None:
            self.dependencies = []

    def to_dict(self) -> dict:
        """转换为字典"""
        data = asdict(self)
        data['task_type'] = self.task_type.value
        data['status'] = self.status.value
        data['executions'] = [exec.to_dict() for exec in self.executions]
        return data

    @classmethod
    def from_dict(cls, data: dict) -> 'ScheduledTask':
        """从字典创建(深拷贝入参,不篡改调用方 dict)"""
        import copy as _copy
        data = _copy.deepcopy(data)
        executions_data = data.pop('executions', [])
        task_type = TaskType(data.pop('task_type'))
        status = TaskStatus(data.pop('status'))

        executions = []
        for exec_data in executions_data:
            exec_status = TaskStatus(exec_data.pop('status'))
            execution = TaskExecution(status=exec_status, **exec_data)
            executions.append(execution)

        task = cls(task_type=task_type, status=status, executions=executions, **data)
        return task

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
        self.last_save_error = None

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

    def register_task_executor(self, function_name: str, executor: Callable):
        self.task_executors[function_name] = executor
        if getattr(self,'_pending_resume',False):
            self._pending_resume=False; self._resume_pending_tasks()
        logger.info(f"注册任务执行器: {function_name}")

    def schedule_one_time_task(self, task_id: str, name: str, function_name: str,
                               task_data: dict, execution_time: datetime) -> bool:
        """调度一次性任务"""
        try:
            task = ScheduledTask(
                task_id=task_id,
                name=name,
                task_type=TaskType.ONE_TIME,
                task_function=function_name,
                task_data=task_data,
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
            if not interval_seconds or interval_seconds <= 0:
                logger.error(f"调度重复任务失败: interval_seconds必须>0, got {interval_seconds}")
                return False
            if start_time is None:
                start_time = datetime.now()

            task = ScheduledTask(
                task_id=task_id,
                name=name,
                task_type=TaskType.INTERVAL,
                task_function=function_name,
                task_data=task_data,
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

            # 计算下次执行时间
            next_execution = CronParser.get_next_execution_time(cron_expression, start_time)

            task = ScheduledTask(
                task_id=task_id,
                name=name,
                task_type=TaskType.CRON,
                task_function=function_name,
                task_data=task_data,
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
                self._schedule_next_execution(task)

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

            # 调度下次执行
            self._schedule_next_execution(task)

            logger.info(f"添加任务: {task.task_id}")
            return True

        except Exception as e:
            logger.error(f"添加任务失败: {e}")
            return False

    def _schedule_next_execution(self, task: ScheduledTask):
        """调度下次执行"""
        try:
            if task.status not in [TaskStatus.PENDING]:
                return

            if not task.next_execution_at:
                return

            next_time = datetime.fromisoformat(task.next_execution_at)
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

        except Exception as e:
            logger.error(f"调度任务执行失败: {e}")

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
        if task.next_execution_at and datetime.fromisoformat(task.next_execution_at) > datetime.now():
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
            result = executor(task.task_data)
            # 生成器/协程未真消费不算完成:拒绝并关闭防悬挂
            import inspect as _inspect
            if _inspect.isgenerator(result) or _inspect.iscoroutine(result) \
                    or _inspect.isasyncgen(result):
                try:
                    result.close()
                except Exception:
                    pass
                return False, None, "任务执行返回生成器/协程未消费,拒绝假完成"
            # 内层失败传播: False/{success|ok:False}/{status:failed} 不得翻COMPLETED
            if result is False:
                return False, result, "任务执行返回False"
            if result is None or (isinstance(result, (int, float))
                    and not isinstance(result, bool) and result == 0) or result == "":
                return False, result, "任务执行返回空/零无回执"
            if isinstance(result, (list, dict)) and len(result) == 0:
                return False, result, "任务执行返回空容器无回执"
            if isinstance(result, str) and result.strip().lower() in ('false','failed','error','0'):
                return False, result, "任务执行返回失败字符串"
            from core.bool_parsing import strict_bool as _sb
            if isinstance(result, dict):
                for _k in ('success', 'ok'):
                    if _k in result and not _sb(result.get(_k), default=False):
                        return False, result, str(result.get('error') or result.get('message') or '任务内层失败')
                if str(result.get('status', '')).strip().lower() in (
                        'failed', 'error', 'not_implemented', 'partial',
                        'degraded', 'cancelled', 'unknown', 'pending', 'running'):
                    return False, result, str(result.get('error') or result.get('message') or '任务内层失败')
                if result.get('error'):
                    return False, result, str(result.get('error'))
                if 'degraded' in result and _sb(result.get('degraded')):
                    return False, result, '任务内层 degraded'
            return True, result, ""

        except Exception as e:
            return False, None, str(e)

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
                end_time = datetime.fromisoformat(task.end_time)
                if now >= end_time:
                    task.status = TaskStatus.COMPLETED if success else TaskStatus.FAILED
                    task.next_execution_at = None
                    return

            # 根据任务类型计算下次执行时间
            if task.task_type == TaskType.ONE_TIME:
                task.status = TaskStatus.COMPLETED if success else TaskStatus.FAILED
                task.next_execution_at = None

            elif task.task_type == TaskType.INTERVAL:
                if task.interval_seconds and task.interval_seconds > 0:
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
        """检查调度任务"""
        try:
            now = datetime.now()

            for task in self.tasks.values():
                if (task.status == TaskStatus.PENDING and
                    task.next_execution_at and
                        task.task_id not in self.task_timers):

                    if getattr(task, 'cancel_requested', False):
                        continue
                    next_time = datetime.fromisoformat(task.next_execution_at)
                    if next_time <= now:
                        self._execute_task(task.task_id)

        except Exception as e:
            logger.error(f"检查调度任务失败: {e}")

    def _load_tasks(self):
        """加载持久化任务"""
        try:
            if self.storage_path.exists():
                with open(self.storage_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)

                bad = 0
                for task_data in data.get('tasks', []):
                    try:
                        task = ScheduledTask.from_dict(dict(task_data))
                        self.tasks[task.task_id] = task
                    except Exception as e:
                        bad += 1
                        logger.error(f"调度任务记录损坏已跳过: {e}")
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
                    json.dump(data, f, ensure_ascii=False, indent=2)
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
