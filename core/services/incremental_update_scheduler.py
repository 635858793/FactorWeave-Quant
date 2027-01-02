#!/usr/bin/env python3
"""
增量更新调度器

提供定时增量更新功能，支持智能调度和任务管理
"""

import asyncio
import json
from core.strict_json import strict_json_loads
import threading
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any
from dataclasses import dataclass, field, asdict
from enum import Enum
from pathlib import Path
from PyQt5.QtCore import QObject, pyqtSignal, QTimer
from loguru import logger
from concurrent.futures import ThreadPoolExecutor

from core.services.incremental_data_analyzer import IncrementalDataAnalyzer, DownloadStrategy
from core.services.enhanced_duckdb_data_downloader import EnhancedDuckDBDataDownloader
from core.services.incremental_update_recorder import IncrementalUpdateRecorder
from ..events import EventBus


class ScheduleType(Enum):
    """调度类型"""
    DAILY = "daily"          # 每日定时
    WEEKLY = "weekly"        # 每周定时
    MONTHLY = "monthly"      # 每月定时
    CUSTOM = "custom"        # 自定义调度
    MARKET_OPEN = "market_open"  # 市场开盘时
    MARKET_CLOSE = "market_close"  # 市场收盘时


@dataclass
class ScheduledTask:
    """定时任务配置"""
    task_id: str
    name: str
    symbols: List[str]
    data_type: str
    frequency: str
    schedule_time: str
    schedule_days: List[str]
    schedule_type: ScheduleType = ScheduleType.WEEKLY
    incremental_days: int = 7
    gap_threshold: int = 30
    download_strategy: DownloadStrategy = DownloadStrategy.LATEST_ONLY
    enabled: bool = True
    last_run: Optional[datetime] = None
    next_run: Optional[datetime] = None
    created_at: datetime = field(default_factory=datetime.now)


class IncrementalUpdateScheduler(QObject):
    """增量更新调度器"""

    # 信号定义
    task_scheduled = pyqtSignal(str, str)
    task_started = pyqtSignal(str)
    task_completed = pyqtSignal(str, dict)
    task_failed = pyqtSignal(str, str)
    task_enabled = pyqtSignal(str, bool)
    schedule_updated = pyqtSignal()

    TASKS_FILE = "config/scheduled_tasks.json"

    def __init__(self,
                 analyzer: IncrementalDataAnalyzer,
                 downloader: EnhancedDuckDBDataDownloader,
                 recorder: IncrementalUpdateRecorder,
                 event_bus: EventBus,
                 parent=None):
        super().__init__(parent)
        self.analyzer = analyzer
        self.downloader = downloader
        self.recorder = recorder
        self.event_bus = event_bus
        self.tasks: Dict[str, ScheduledTask] = {}
        self.running = False
        self.executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="IncrementalScheduler")
        self.check_timer = None
        self._lock = threading.RLock()
        self._save_lock = threading.RLock()  # 快照->落盘与变更->保存全程串行,旧快照不复活已删任务
        self._tasks_file = Path(self.TASKS_FILE)
        self._load_incomplete = False
        self.last_save_error = None
        self._futures = set()
        self._init_scheduler()

    def _ensure_check_timer(self):
        """确保检查定时器已初始化"""
        if self.check_timer is None:
            from PyQt5.QtWidgets import QApplication
            if QApplication.instance() is None:
                logger.warning("QApplication未初始化，无法创建检查定时器")
                return
            self.check_timer = QTimer()
            self.check_timer.timeout.connect(self._check_scheduled_tasks)
            self.check_timer.start(60000)  # 1分钟检查一次

    def _init_scheduler(self):
        """初始化调度器"""
        try:
            self._load_tasks()
            logger.info("增量更新调度器初始化完成")

        except Exception as e:
            logger.error(f"调度器初始化失败: {e}")

    def _get_save_lock(self):
        # __new__ 构造(测试)无 __init__ 时懒建;dict.setdefault 原子,竞态只胜一个
        return self.__dict__.setdefault('_save_lock', threading.RLock())

    def create_scheduled_task(self, *args, **kwargs):
        with self._get_save_lock():
            return self._create_scheduled_task_impl(*args, **kwargs)

    def _create_scheduled_task_impl(self,
                             name: str,
                             symbols: List[str],
                             data_type: str = "K线数据",
                             frequency: str = "日线",
                             schedule_time: str = "09:30",
                             schedule_days: List[str] = None,
                             schedule_type: ScheduleType = ScheduleType.WEEKLY,
                             incremental_days: int = 7,
                             gap_threshold: int = 30,
                             download_strategy=None,
                             enabled: bool = True) -> str:
        """创建定时任务"""
        try:
            from core.bool_parsing import strict_bool as _sb
            enabled=_sb(enabled, default=False)
            if isinstance(symbols,(str,bytes)) or not isinstance(symbols,(list,tuple)) or not symbols or len(symbols)>10000 or any(not isinstance(s,str) or not s.strip() or len(s)>32 for s in symbols):
                raise ValueError('symbols须非空字符串列表')
            symbols=list(dict.fromkeys(s.strip() for s in symbols))
            if schedule_days is not None:
                if isinstance(schedule_days,(str,bytes)) or not isinstance(schedule_days,(list,tuple)) or len(schedule_days)>7:
                    raise ValueError('schedule_days须列表')
                schedule_days=list(schedule_days)
            for _k,_v,_hi in (('incremental_days',incremental_days,3650),('gap_threshold',gap_threshold,3650)):
                if isinstance(_v,bool) or not isinstance(_v,int) or not (0<=_v<=_hi):
                    raise ValueError(f'{_k}须整数[0,{_hi}]')
            if schedule_days is None:
                schedule_days = ["monday", "tuesday", "wednesday", "thursday", "friday"]
            # 无效时间/星期拒绝建任务,不编造成09:30/周一至周五
            _parts = str(schedule_time).split(':')
            if len(_parts) != 2 or not (0 <= int(_parts[0]) <= 23 and 0 <= int(_parts[1]) <= 59):
                raise ValueError(f"无效schedule_time: {schedule_time}")
            _valid_days = {'monday','tuesday','wednesday','thursday','friday','saturday','sunday'}
            if schedule_type == ScheduleType.WEEKLY:
                if not schedule_days or any(str(d).lower() not in _valid_days for d in schedule_days):
                    raise ValueError(f"无效schedule_days: {schedule_days}")
            import uuid
            task_id = f"scheduled_task_{uuid.uuid4().hex[:16]}"

            task = ScheduledTask(
                task_id=task_id,
                name=name,
                symbols=symbols,
                data_type=data_type,
                frequency=frequency,
                schedule_time=schedule_time,
                schedule_days=schedule_days,
                schedule_type=schedule_type,
                incremental_days=incremental_days,
                gap_threshold=gap_threshold,
                download_strategy=(download_strategy if isinstance(download_strategy, DownloadStrategy)
                    else DownloadStrategy(str(download_strategy).lower())
                    if download_strategy else DownloadStrategy.LATEST_ONLY),
                enabled=enabled
            )

            self.tasks[task_id] = task
            self._setup_task_schedule(task)
            if task.enabled and task.next_run is None:
                del self.tasks[task_id]
                raise ValueError(f"任务调度时间无效,无法计算next_run: {schedule_time} {schedule_days}")
            if not self._save_tasks():
                del self.tasks[task_id]
                raise IOError(f"定时任务落盘失败: {self.last_save_error}")
            self.task_scheduled.emit(task_id, name)
            logger.info(f"创建定时任务成功: {name} ({task_id})")

            return task_id

        except Exception as e:
            logger.error(f"创建定时任务失败: {e}")
            raise

    def _setup_task_schedule(self, task: ScheduledTask):
        """设置任务调度"""
        try:
            if not task.enabled:
                return

            # 计算下一次运行时间
            task.next_run = self._calculate_next_run_time(task)
            logger.info(f"任务 {task.task_id} 已调度，下次运行时间: {task.next_run}")

        except Exception as e:
            logger.error(f"设置任务调度失败: {e}")

    def _execute_scheduled_task(self, task_id: str):
        """执行定时任务"""
        try:
            if task_id not in self.tasks:
                logger.error(f"任务不存在: {task_id}")
                return

            task = self.tasks[task_id]
            if not task.enabled:
                logger.info(f"任务已禁用，跳过执行: {task_id}")
                return

            # 提交前先推进 next_run: 任务跑>60s 时每分钟检查不再重复提交;
            # 失败路径同样已推进, 不再无限重试风暴
            with self._lock:
                task.last_run = datetime.now()
                task.next_run = self._calculate_next_run_time(task)
            self.task_started.emit(task_id)
            logger.info(f"开始执行定时任务: {task.name}")
            _fut = self.executor.submit(self._execute_task_in_thread, task)
            self._futures.add(_fut)
            _fut.add_done_callback(self._futures.discard)

        except Exception as e:
            self.task_failed.emit(task_id, str(e))
            logger.error(f"定时任务执行失败: {e}")

    def _execute_task_in_thread(self, task: ScheduledTask):
        """在线程中执行任务"""
        try:
            # 创建新的事件循环
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)

            try:
                success_stats = loop.run_until_complete(self._execute_incremental_update(task))

                # 更新任务执行时间
                with self._lock:
                    task.last_run = datetime.now()
                    task.next_run = self._calculate_next_run_time(task)
                
                _saved = self._save_tasks()
                if task.task_id in getattr(self, '_cancelled_inflight', set()):
                    return  # 禁用/删除后完成不发成功不重排
                if not _saved:
                    self.task_failed.emit(task.task_id, "任务进度落盘失败待对账")
                    return
                _failed = int((success_stats or {}).get('failed_count', 0) or 0)
                if not success_stats or _failed > 0:
                    self.task_failed.emit(task.task_id,
                        f"增量更新失败: failed_count={_failed}")
                    return
                self.task_completed.emit(task.task_id, {
                    'success': True,
                    'success_count': success_stats.get('success_count', 0),
                    'failed_count': success_stats.get('failed_count', 0),
                    'skipped_count': success_stats.get('skipped_count', 0),
                    'timestamp': datetime.now().isoformat()
                })

                logger.info(f"定时任务执行完成: {task.name}")

            finally:
                loop.close()

        except Exception as e:
            self.task_failed.emit(task.task_id, str(e))
            logger.error(f"定时任务执行失败: {e}")

    async def _execute_incremental_update(self, task: ScheduledTask):
        """执行增量更新"""
        try:
            from core.plugin_types import DataFrequency, Period

            period_to_data_freq = {
                Period.DAY.value: DataFrequency.DAILY,
                Period.WEEK.value: DataFrequency.WEEKLY,
                Period.MONTH.value: DataFrequency.MONTHLY,
                Period.MIN5.value: DataFrequency.MINUTE_5,
                Period.MIN15.value: DataFrequency.MINUTE_15,
                Period.MIN30.value: DataFrequency.MINUTE_30,
                Period.MIN60.value: DataFrequency.HOUR_1
            }
            period_value = Period.normalize(task.frequency)
            frequency = period_to_data_freq.get(period_value, DataFrequency.DAILY)
            end_date = datetime.now()

            # 任务 gap_threshold 接线到分析器 (此前只存不用)
            if hasattr(self.analyzer, 'set_gap_fill_threshold'):
                self.analyzer.set_gap_fill_threshold(task.gap_threshold)
            download_plan = await self.analyzer.analyze_incremental_requirements(
                task.symbols,
                end_date,
                strategy=task.download_strategy,
                skip_weekends=True,
                skip_holidays=True
            )

            task_id = self.recorder.create_update_task(
                task_name=task.name,
                symbols=download_plan.symbols_to_download,
                date_range=(end_date - timedelta(days=task.incremental_days), end_date),
                update_type=self.recorder.UpdateType.SCHEDULED,
                strategy=task.download_strategy.value
            )

            if not self.recorder.start_task(task_id):
                raise RuntimeError(f"增量任务启动失败: {task_id}")
            if not download_plan.symbols_to_download:
                # 计划为空=已最新,不回退全量重下冒充增量
                if not self.recorder.complete_task(task_id, 0, 0.0):
                    raise RuntimeError(f"增量空任务完成判定失败: {task_id}")
                return {'success_count': 0, 'failed_count': 0,
                        'skipped_count': len(task.symbols or []),
                        'total_records': 0, 'no_work': True}
            success_stats = await self.downloader.download_incremental_data(
                symbols=download_plan.symbols_to_download,
                end_date=end_date,
                strategy=task.download_strategy,
                period=period_value,
            )

            # D6 failed 不再假 complete: 有失败/空结果走 fail_task
            failed = int((success_stats or {}).get('failed_count', 0) or 0)
            _succ = int((success_stats or {}).get('success_count', 0) or 0)
            _skip = int((success_stats or {}).get('skipped_count', 0) or 0)
            _need = len(download_plan.symbols_to_download)
            if not success_stats or failed > 0 or _succ + _skip < _need:
                self.recorder.fail_task(
                    task_id, f"增量更新未全覆盖: success={_succ} skipped={_skip} need={_need} failed={failed}")
                if success_stats is not None:
                    success_stats = dict(success_stats)
                    success_stats['failed_count'] = max(failed, _need - _succ - _skip)
                    success_stats['degraded'] = True
            else:
                # 同步覆盖计数到recorder再判定完成(此前success恒0靠不查覆盖蒙混)
                try:
                    self.recorder.update_task_progress(
                        task_id, _succ + _skip, _succ, 0, _skip,
                        int(success_stats.get('total_records', 0) or 0), 100.0)
                except Exception:
                    pass
                if not self.recorder.complete_task(
                    task_id,
                    success_stats.get('total_records', 0),
                    success_stats.get('execution_time', 0.0)
                ):
                    raise RuntimeError(f"增量任务完成判定失败: {task_id}")
            return success_stats

        except Exception as e:
            logger.error(f"增量更新执行失败: {e}")
            try:
                if 'task_id' in locals():
                    self.recorder.fail_task(task_id, str(e))
            except Exception:
                pass
            raise

    def _calculate_next_run_time(self, task: ScheduledTask) -> Optional[datetime]:
        """计算下次运行时间"""
        try:
            now = datetime.now()
            try:
                parts = str(task.schedule_time).split(':')
                hour, minute = int(parts[0]), int(parts[1])
                if not (0 <= hour <= 23 and 0 <= minute <= 59):
                    raise ValueError(task.schedule_time)
            except (ValueError, IndexError, TypeError):
                logger.error(f"无效schedule_time不编造默认: {task.schedule_time}")
                return None

            if task.schedule_type == ScheduleType.DAILY:
                next_run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if next_run <= now:
                    next_run += timedelta(days=1)
                return next_run

            elif task.schedule_type == ScheduleType.WEEKLY:
                weekday_map = {
                    'monday': 0, 'tuesday': 1, 'wednesday': 2,
                    'thursday': 3, 'friday': 4, 'saturday': 5, 'sunday': 6
                }
                allowed_days = [weekday_map.get(d.lower(), -1) for d in task.schedule_days]
                allowed_days = [d for d in allowed_days if d >= 0]
                if not allowed_days:
                    logger.error(f"WEEKLY无有效星期不编造周一至周五: {task.schedule_days}")
                    return None

                next_run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if next_run <= now:
                    next_run += timedelta(days=1)
                while next_run.weekday() not in allowed_days:
                    next_run += timedelta(days=1)
                return next_run

            elif task.schedule_type == ScheduleType.MONTHLY:
                next_run = now.replace(day=1, hour=hour, minute=minute, second=0, microsecond=0)
                if next_run <= now:
                    if now.month == 12:
                        next_run = next_run.replace(year=now.year + 1, month=1)
                    else:
                        next_run = next_run.replace(month=now.month + 1)
                return next_run

            elif task.schedule_type == ScheduleType.MARKET_OPEN:
                next_run = now.replace(hour=9, minute=30, second=0, microsecond=0)
                if next_run <= now:
                    next_run += timedelta(days=1)
                while next_run.weekday() not in [0, 1, 2, 3, 4]:
                    next_run += timedelta(days=1)
                return next_run

            elif task.schedule_type == ScheduleType.MARKET_CLOSE:
                next_run = now.replace(hour=15, minute=0, second=0, microsecond=0)
                if next_run <= now:
                    next_run += timedelta(days=1)
                while next_run.weekday() not in [0, 1, 2, 3, 4]:
                    next_run += timedelta(days=1)
                return next_run

            elif task.schedule_type == ScheduleType.CUSTOM:
                next_run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if next_run <= now:
                    next_run += timedelta(days=1)
                return next_run

            return None

        except Exception as e:
            logger.error(f"计算下次运行时间失败: {e}")
            return None

    def _daily_market_open_task(self):
        """每日市场开盘任务"""
        logger.info("执行每日市场开盘检查任务")
        self._execute_all_enabled_tasks()

    def _daily_market_close_task(self):
        """每日市场收盘任务"""
        logger.info("执行每日市场收盘更新任务")
        self._execute_all_enabled_tasks()

    def _weekly_update_task(self):
        """每周更新任务"""
        logger.info("执行每周更新任务")
        self._execute_all_enabled_tasks()

    def _monthly_update_task(self):
        """每月更新任务"""
        logger.info("执行每月更新任务")
        self._execute_all_enabled_tasks()

    def _execute_all_enabled_tasks(self):
        """执行所有启用的任务"""
        for task_id, task in self.tasks.items():
            if task.enabled:
                self._execute_scheduled_task(task_id)

    def _check_scheduled_tasks(self):
        """检查定时任务（每分钟调用）"""
        try:
            now = datetime.now()
            
            tasks_to_execute = []
            with self._lock:
                for task_id, task in self.tasks.items():
                    if task.enabled and task.next_run and now >= task.next_run:
                        tasks_to_execute.append(task_id)

            for task_id in tasks_to_execute:
                logger.info(f"定时任务准备执行: {self.tasks[task_id].name}")
                self._execute_scheduled_task(task_id)

        except Exception as e:
            logger.error(f"检查定时任务失败: {e}")

    def enable_task(self, task_id: str) -> bool:
        with self._get_save_lock():
            return self._enable_task_impl(task_id)

    def _enable_task_impl(self, task_id: str) -> bool:
        """启用任务"""
        try:
            if task_id in self.tasks:
                task = self.tasks[task_id]
                prev_next = task.next_run
                task.enabled = True
                task.next_run = self._calculate_next_run_time(task)  # 启用重算,不留None/过去时间
                if task.next_run is None:
                    task.enabled = False
                    task.next_run = prev_next
                    logger.error(f"启用失败:调度时间无效 {task_id}")
                    return False
                if not self._save_tasks():
                    task.enabled = False
                    task.next_run = prev_next
                    return False
                self.__dict__.setdefault('_cancelled_inflight', set()).discard(task_id)
                self.task_enabled.emit(task_id, True)
                logger.info(f"任务已启用: {task_id}")
                return True
            return False
        except Exception as e:
            logger.error(f"启用任务失败: {e}")
            return False

    def disable_task(self, task_id: str) -> bool:
        with self._get_save_lock():
            return self._disable_task_impl(task_id)

    def _disable_task_impl(self, task_id: str) -> bool:
        """禁用任务"""
        try:
            if task_id in self.tasks:
                self.__dict__.setdefault('_cancelled_inflight', set()).add(task_id)
                self.tasks[task_id].enabled = False
                if not self._save_tasks():
                    self.tasks[task_id].enabled = True
                    return False
                self.task_enabled.emit(task_id, False)
                logger.info(f"任务已禁用: {task_id}")
                return True
            return False
        except Exception as e:
            logger.error(f"禁用任务失败: {e}")
            return False

    def delete_task(self, task_id: str) -> bool:
        with self._get_save_lock():
            return self._delete_task_impl(task_id)

    def _delete_task_impl(self, task_id: str) -> bool:
        """删除任务"""
        try:
            if task_id in self.tasks:
                self.__dict__.setdefault('_cancelled_inflight', set()).add(task_id)
                removed = self.tasks.pop(task_id)
                if not self._save_tasks():  # delete本身落盘,重启不复活
                    self.tasks[task_id] = removed
                    return False
                logger.info(f"任务已删除: {task_id}")
                self.schedule_updated.emit()
                return True
            return False
        except Exception as e:
            logger.error(f"删除任务失败: {e}")
            return False

    def get_task_status(self, task_id: str) -> Optional[Dict[str, Any]]:
        """获取任务状态"""
        try:
            if task_id not in self.tasks:
                return None

            task = self.tasks[task_id]
            return {
                'task_id': task.task_id,
                'name': task.name,
                'enabled': task.enabled,
                'last_run': task.last_run.isoformat() if task.last_run else None,
                'next_run': task.next_run.isoformat() if task.next_run else None,
                'created_at': task.created_at.isoformat(),
                'symbols': list(task.symbols),
                'symbols_count': len(task.symbols),
                'data_type': task.data_type,
                'frequency': task.frequency,
                'schedule_type': task.schedule_type,
                'schedule_time': task.schedule_time,
                'schedule_days': list(task.schedule_days) if task.schedule_days else task.schedule_days,
                'incremental_days': task.incremental_days,
                'gap_threshold': task.gap_threshold,
                'download_strategy': task.download_strategy.value
            }
        except Exception as e:
            logger.error(f"获取任务状态失败: {e}")
            raise  # 故障与任务不存在不可混

    def get_all_tasks(self) -> List[Dict[str, Any]]:
        """获取所有任务"""
        try:
            tasks = []
            for task_id, task in self.tasks.items():
                tasks.append(self.get_task_status(task_id))
            return tasks
        except Exception as e:
            logger.error(f"获取所有任务失败: {e}")
            raise  # 故障不冒充无任务

    def start_scheduler(self) -> bool:
        """启动调度器; 返回是否处于运行态 (失败不假报成功)。"""
        try:
            if not self.running:
                if getattr(self.executor, '_shutdown', False):
                    self.executor = ThreadPoolExecutor(
                        max_workers=4, thread_name_prefix="IncrementalScheduler")
                self._ensure_check_timer()
                if self.check_timer is None:
                    logger.error("增量更新调度器启动失败:检查定时器未创建")
                    self.running = False
                    return False
                self.running = True
                logger.info("增量更新调度器已启动")
            return bool(self.running)
        except Exception as e:
            self.running = False
            logger.error(f"启动调度器失败: {e}")
            return False

    def stop_scheduler(self) -> bool:
        """停止调度器; 返回是否已停止。"""
        try:
            if self.running:
                self.running = False
                if self.check_timer:
                    self.check_timer.stop()
                    self.check_timer = None
                in_flight = sum(1 for f in list(self._futures) if not f.done())
                self.executor.shutdown(wait=False)
                if not self._save_tasks():
                    return False
                if in_flight:
                    logger.warning(f"增量更新调度器已停调度,但{in_flight}个在跑任务未结束")
                    return False  # 不假报已完全停止
                logger.info("增量更新调度器已停止")
            return not self.running
        except Exception as e:
            logger.error(f"停止调度器失败: {e}")
            return False
    
    def _save_tasks(self) -> bool:
        with self._get_save_lock():
            return self._save_tasks_locked()

    def _save_tasks_locked(self) -> bool:
        """保存任务到文件,返回是否真落盘"""
        try:
            self._tasks_file.parent.mkdir(parents=True, exist_ok=True)
            
            tasks_data = []
            with self._lock:
                for task in self.tasks.values():
                    task_dict = {
                        'task_id': task.task_id,
                        'name': task.name,
                        'symbols': list(task.symbols),
                        'data_type': task.data_type,
                        'frequency': task.frequency,
                        'schedule_time': task.schedule_time,
                        'schedule_days': list(task.schedule_days) if task.schedule_days else task.schedule_days,
                        'schedule_type': task.schedule_type.value if task.schedule_type else None,
                        'incremental_days': task.incremental_days,
                        'gap_threshold': task.gap_threshold,
                        'download_strategy': task.download_strategy.value,
                        'enabled': task.enabled,
                        'last_run': task.last_run.isoformat() if task.last_run else None,
                        'next_run': task.next_run.isoformat() if task.next_run else None,
                        'created_at': task.created_at.isoformat() if task.created_at else None
                    }
                    tasks_data.append(task_dict)
            
            import os, tempfile
            if self._load_incomplete and self._tasks_file.exists():
                import shutil
                shutil.copy2(self._tasks_file, str(self._tasks_file) + '.pre-overwrite.bak')
                self._load_incomplete = False
            fd, tmp = tempfile.mkstemp(dir=str(self._tasks_file.parent), prefix='.sched-', suffix='.tmp')
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    json.dump(tasks_data, f, ensure_ascii=False, indent=2, allow_nan=False)
                    f.flush(); os.fsync(f.fileno())
                os.replace(tmp, self._tasks_file)
            except BaseException:
                try: os.unlink(tmp)
                except OSError: pass
                raise
            self.last_save_error = None
            logger.info(f"已保存 {len(tasks_data)} 个定时任务到 {self._tasks_file}")
            return True
        except Exception as e:
            logger.error(f"保存任务失败: {e}")
            self.last_save_error = str(e)
            return False
    
    def _load_tasks(self):
        """从文件加载任务"""
        try:
            if not self._tasks_file.exists():
                logger.info("任务文件不存在，跳过加载")
                return
            
            from core.strict_json import strict_json_load_file as _sjf221
            tasks_data = _sjf221(self._tasks_file, 1024 * 1024)
            
            if not isinstance(tasks_data, list):
                raise ValueError("增量任务文件顶层须list")
            bad = 0
            with self._lock:
                for task_dict in tasks_data:
                  try:
                    schedule_type_value = task_dict.get('schedule_type')
                    schedule_type = ScheduleType(schedule_type_value) if schedule_type_value else ScheduleType.WEEKLY
                    
                    task = ScheduledTask(
                        task_id=task_dict['task_id'],
                        name=task_dict['name'],
                        symbols=task_dict.get('symbols', []),
                        data_type=task_dict.get('data_type', 'K线数据'),
                        frequency=task_dict.get('frequency', '日线'),
                        schedule_time=task_dict.get('schedule_time', '09:30'),
                        schedule_days=task_dict.get('schedule_days', []),
                        schedule_type=schedule_type,
                        incremental_days=task_dict.get('incremental_days', 7),
                        gap_threshold=task_dict.get('gap_threshold', 30),
                        download_strategy=(DownloadStrategy(task_dict['download_strategy'])
                            if task_dict.get('download_strategy') in
                            [e.value for e in DownloadStrategy]
                            else DownloadStrategy.LATEST_ONLY),
                        enabled=(task_dict.get('enabled') is True or task_dict.get('enabled') == 1 or str(task_dict.get('enabled')).lower() in ('true','1')),
                        last_run=datetime.fromisoformat(task_dict['last_run']) if task_dict.get('last_run') else None,
                        next_run=datetime.fromisoformat(task_dict['next_run']) if task_dict.get('next_run') else None,
                        created_at=datetime.fromisoformat(task_dict['created_at']) if task_dict.get('created_at') else datetime.now()
                    )
                    
                    if task.task_id in self.tasks:
                        bad += 1
                        logger.error(f"增量任务重复task_id拒绝覆盖: {task.task_id}")
                        continue
                    self.tasks[task.task_id] = task

                    if task.enabled and task.next_run is None:
                        task.next_run = self._calculate_next_run_time(task)
                        if task.next_run is None:
                            task.enabled = False
                            logger.error(f"启用任务无合法next_run已禁用: {task.task_id}")
                  except Exception as e:
                    bad += 1
                    logger.error(f"定时任务记录损坏已跳过: {e}")
            if bad:
                self._load_incomplete = True
                logger.error(f"{bad}条定时任务记录损坏,保存前将备份原文件")
            logger.info(f"已加载 {len(self.tasks)} 个定时任务")
            
        except Exception as e:
            self._load_incomplete = True
            self.last_load_error = str(e)
            logger.error(f"加载任务失败: {e}")

    def remove_task(self, task_id: str) -> bool:
        """删除任务并保存"""
        return self.delete_task(task_id)  # delete已落盘