#!/usr/bin/env python3
"""
定时任务执行服务

负责定时扫描和执行配置了定时规则的任务
"""

import time
import threading
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Set
from PyQt5.QtCore import QObject, pyqtSignal, QTimer
from loguru import logger

from core.bool_parsing import strict_bool, receipt_ok
from core.importdata.import_config_manager import ImportConfigManager
from core.services import cron_match


class CronParser:
    """Cron解析:统一委托 cron_match 单一语义源"""

    @staticmethod
    def _match_field(value, field_expr, lo, hi):
        return cron_match.field_matches(value, field_expr, lo, hi)

    @staticmethod
    def is_valid(cron_expr: str) -> bool:
        return cron_match.is_valid(cron_expr)

    @staticmethod
    def should_execute(cron_expr: str, last_executed: Optional[datetime], now: datetime) -> bool:
        if not cron_match.matches(cron_expr, now):
            return False
        if last_executed and last_executed.replace(second=0, microsecond=0) == now.replace(second=0, microsecond=0):
            return False
        return True


class ScheduledTaskExecutor(QObject):
    """定时任务执行器"""

    task_triggered = pyqtSignal(str, str)  # task_id, task_name
    task_executed = pyqtSignal(str, bool, str)  # task_id, success, message
    schedule_checked = pyqtSignal(int)  # checked_count

    def __init__(self, config_manager: ImportConfigManager = None):
        super().__init__()
        self.config_manager = config_manager or ImportConfigManager()
        self.import_engine = None
        self.running = False
        self.check_timer: Optional[QTimer] = None
        self.last_executed: Dict[str, datetime] = {}
        self._last_check: Optional[datetime] = None
        self.missed_runs: List[Dict] = []
        self._lock = threading.Lock()
        self._check_lock = threading.Lock()  # check_and_execute防并发重复执行

        logger.info("定时任务执行器初始化完成")

    def set_import_engine(self, import_engine):
        """设置导入引擎"""
        self.import_engine = import_engine
        logger.info("导入引擎已绑定到定时任务执行器")

    def start(self) -> bool:
        """启动:running且timer真active才报已运行;timer死了真重启,起不来返False。"""
        _timer = getattr(self, 'check_timer', None)
        if self.running and _timer is not None:
            try:
                if _timer.isActive():
                    logger.warning("定时任务执行器已在运行")
                    return True
            except Exception:
                pass
            logger.warning("定时任务执行器timer已死,尝试真重启")
        if not self._start_timer():
            self.running = False
            logger.error("定时任务执行器启动失败:定时器未创建/未激活")
            return False
        self.running = True
        logger.info("定时任务执行器已启动")
        return True

    def stop(self):
        """停止定时任务执行器"""
        self.running = False
        if self.check_timer:
            self.check_timer.stop()
            self.check_timer = None
        logger.info("定时任务执行器已停止")

    def _start_timer(self) -> bool:
        """启动定时检查,返回是否真建起定时器"""
        try:
            from PyQt5.QtWidgets import QApplication
            if QApplication.instance() is None:
                logger.warning("QApplication未初始化，无法创建定时器")
                return False
            if self.check_timer is None:
                self.check_timer = QTimer(self)
                self.check_timer.timeout.connect(self.check_and_execute)
            self.check_timer.start(60000)  # 每分钟检查一次
            return bool(self.check_timer.isActive())
        except Exception as e:
            logger.error(f"启动定时器失败: {e}")
            self.check_timer = None
            return False

    def check_and_execute(self):
        """检查并执行到期的任务"""
        if not self.running:
            return
        if not self._check_lock.acquire(blocking=False):
            logger.warning("定时检查已在执行,跳过并发重复扫描"); return
        try:
            self._check_and_execute_locked()
        finally:
            self._check_lock.release()

    def _check_and_execute_locked(self):
        try:
            tasks = self.config_manager.get_import_tasks()
            checked_count = 0
            scheduled_count = 0
            disabled_count = 0
            no_cron_count = 0
            now = datetime.now()
            _prev_check = self._last_check
            _any_fail=False

            for task in tasks:
                checked_count += 1

                if not strict_bool(getattr(task, 'enabled', False)):  # "false" 字符串不得照常执行
                    disabled_count += 1
                    continue

                if not hasattr(task, 'schedule_cron') or not task.schedule_cron:
                    no_cron_count += 1
                    continue

                scheduled_count += 1
                # 补跑窗口:上次检查后至现在逐分钟判,定时器漂移跨过命中分钟不丢失
                _due = None
                if _prev_check is not None:
                    _t = _prev_check.replace(second=0, microsecond=0) + timedelta(minutes=1)
                    _cap = now - timedelta(hours=24)
                    if _t < _cap:
                        logger.warning(f"定时检查间隔超过24h,更早漏跑不补: {task.task_id}")
                        _t = _cap.replace(second=0, microsecond=0)
                    while _t <= now:
                        if self._should_execute(task.schedule_cron, task.task_id, _t):
                            _due = _t; break
                        _t += timedelta(minutes=1)
                elif self._should_execute(task.schedule_cron, task.task_id, now):
                    _due = now
                if _due is not None:
                    if _due.replace(second=0, microsecond=0) < now.replace(second=0, microsecond=0):
                        if not any(m.get('task_id')==task.task_id and m.get('scheduled_at')==_due.isoformat() for m in self.missed_runs):
                            self.missed_runs.append({'task_id': task.task_id, 'scheduled_at': _due.isoformat(),
                                                 'detected_at': now.isoformat()})
                        del self.missed_runs[:-500]  # 有界台账,防长驻无界增长
                        logger.warning(f"定时任务漏跑补执行: {task.task_id} 应于{_due}执行")
                    try:
                        _ok=self._execute_task(task.task_id)
                    except Exception:
                        _ok=False
                    if _ok:
                        with self._lock: self.last_executed[task.task_id] = _due
                    else: _any_fail=True

            if not _any_fail: self._last_check = now
            if scheduled_count > 0:
                logger.info(f"定时任务检查: 共{checked_count}个任务, {scheduled_count}个定时任务, {disabled_count}个已禁用, {no_cron_count}个无定时配置")

            self.schedule_checked.emit(checked_count)

        except Exception as e:
            logger.error(f"检查定时任务失败: {e}")

    def _should_execute(self, cron_expr: str, task_id: str, now: datetime) -> bool:
        """判断任务是否应该执行"""
        try:
            with self._lock:
                last_exec = self.last_executed.get(task_id)

                if not CronParser.is_valid(cron_expr):
                    logger.warning(f"无效的Cron表达式: {cron_expr}")
                    return False

                return CronParser.should_execute(cron_expr, last_exec, now)

        except Exception as e:
            logger.error(f"判断任务执行失败: {e}")
            return False

    def _execute_task(self, task_id: str) -> bool:
        """执行任务"""
        try:
            task = self.config_manager.get_import_task(task_id)
            if not task:
                logger.error(f"任务不存在: {task_id}")
                self.task_executed.emit(task_id, False, "任务不存在")
                return False

            self.task_triggered.emit(task_id, task.name)
            logger.info(f"触发定时任务: {task.name} ({task_id})")

            if not self.import_engine:
                # 懒加载导入引擎：构造可能较慢且会连接增强服务，失败不影响定时器继续运行
                try:
                    from core.importdata.import_execution_engine import DataImportExecutionEngine
                    logger.info("导入引擎未设置，自动创建导入引擎实例...")
                    self.import_engine = DataImportExecutionEngine(
                        config_manager=self.config_manager,
                        max_workers=8
                    )
                    logger.info("导入引擎自动创建成功")
                except Exception as e:
                    logger.error(f"创建导入引擎失败: {e}")
                    self.task_executed.emit(task_id, False, f"导入引擎创建失败: {e}")
                    return False

            # 回执 strict 判定:生成器/协程/{"success":False}/"false" 不计成功,
            # 失败不更新 last_executed、不发成功信号(下方 else 分支)
            success = receipt_ok(self.import_engine.start_task(task_id))
            if success:
                with self._lock: self.last_executed[task_id]=datetime.now()
                logger.info(f"定时任务启动成功: {task_id}")
                self.task_executed.emit(task_id, True, "任务已启动")
            else:
                logger.error(f"定时任务启动失败: {task_id}")
                self.task_executed.emit(task_id, False, "任务启动失败")
            return success
        except Exception as e:
            logger.error(f"执行定时任务失败: {e}")
            self.task_executed.emit(task_id, False, str(e))
            return False

    def get_scheduled_tasks(self) -> List[Dict]:
        """获取定时任务;列表故障抛RuntimeError不返裸[]冒充无任务(无生产调用方依赖裸[])。"""
        try:
            tasks = self.config_manager.get_import_tasks()
            if tasks is None or isinstance(tasks, (str, bytes, dict)) \
                    or not isinstance(tasks, (list, tuple)):
                raise TypeError(f"get_import_tasks返回非法: {type(tasks).__name__}")
            scheduled = []
            for task in tasks:
                if hasattr(task, 'schedule_cron') and task.schedule_cron and strict_bool(getattr(task, 'enabled', False)):
                    scheduled.append({
                        'task_id': task.task_id,
                        'task_name': task.name,
                        'schedule_cron': task.schedule_cron,
                        'enabled': strict_bool(getattr(task, 'enabled', False)),
                        'data_source': task.data_source,
                        'asset_type': task.asset_type
                    })
            self.last_list_error = None
            return scheduled
        except Exception as e:
            self.last_list_error = str(e)
            logger.error(f"获取定时任务列表失败: {e}")
            raise RuntimeError(f"获取定时任务列表失败: {e}") from e

    def trigger_now(self, task_id: str) -> bool:
        """立即触发任务"""
        try:
            task = self.config_manager.get_import_task(task_id)
            if not task:
                logger.error(f"任务不存在: {task_id}")
                return False

            return bool(self._execute_task(task_id))

        except Exception as e:
            logger.error(f"立即触发任务失败: {e}")
            return False


_scheduled_task_executor: Optional[ScheduledTaskExecutor] = None
_executor_lock = threading.Lock()


def get_scheduled_task_executor() -> ScheduledTaskExecutor:
    """获取定时任务执行器实例"""
    global _scheduled_task_executor
    with _executor_lock:
        if _scheduled_task_executor is None:
            _scheduled_task_executor = ScheduledTaskExecutor()
        return _scheduled_task_executor


def start_scheduled_task_executor(import_engine=None):
    """启动定时任务执行器"""
    executor = get_scheduled_task_executor()
    if import_engine:
        executor.set_import_engine(import_engine)
    executor.start()
    return executor


def stop_scheduled_task_executor():
    """停止定时任务执行器"""
    global _scheduled_task_executor
    with _executor_lock:
        if _scheduled_task_executor:
            _scheduled_task_executor.stop()
            _scheduled_task_executor = None
