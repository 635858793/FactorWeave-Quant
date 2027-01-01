#!/usr/bin/env python3
"""
断点续传管理器

提供任务断点续传功能，支持任务暂停、恢复和状态管理
"""

import asyncio
import threading
import json
import pickle
import os
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any, Callable
from dataclasses import dataclass, field
from enum import Enum
from PyQt5.QtCore import QObject, pyqtSignal, QTimer
from loguru import logger

# 配置管理
from core.importdata.import_config_manager import ImportTaskConfig
from core.database.table_manager import TableType

# 核心服务
from core.services.enhanced_duckdb_data_downloader import get_enhanced_duckdb_downloader
from core.services.incremental_data_analyzer import IncrementalDataAnalyzer
from core.services.incremental_update_recorder import IncrementalUpdateRecorder

# 数据库
from core.database.duckdb_manager import DuckDBConnectionManager


@dataclass
class BreakpointState:
    """断点状态"""
    task_id: str
    task_name: str
    data_type: str
    frequency: str
    symbols: List[str]
    completed_symbols: List[str] = field(default_factory=list)
    failed_symbols: List[str] = field(default_factory=list)
    skipped_symbols: List[str] = field(default_factory=list)
    progress: float = 0.0
    current_symbol: Optional[str] = None
    start_time: Optional[datetime] = None
    pause_time: Optional[datetime] = None
    resume_time: Optional[datetime] = None
    status: str = "ready"  # ready, running, paused, completed, failed, stopped
    metadata: Dict[str, Any] = field(default_factory=dict)
    strategy: str = "resume_from_failure"
    created_at: datetime = field(default_factory=datetime.now)
    last_updated: datetime = field(default_factory=datetime.now)


class ResumeStrategy(Enum):
    """续传策略"""
    RESUME_FROM_FAILURE = "resume_from_failure"  # 从失败的位置续传
    RESUME_FROM_NEXT = "resume_from_next"       # 从下一个续传
    FULL_RESTART = "full_restart"               # 完全重启
    MERGE_EXISTING = "merge_existing"            # 合并已有数据


class BreakpointResumeManager(QObject):
    """断点续传管理器"""

    # 信号定义
    breakpoint_created = pyqtSignal(str, str)     # 任务ID, 任务名称
    task_paused = pyqtSignal(str, str)           # 任务ID, 暂停原因
    task_resumed = pyqtSignal(str)               # 任务ID
    task_completed = pyqtSignal(str, dict)       # 任务ID, 完成统计
    task_failed = pyqtSignal(str, str)           # 任务ID, 错误信息
    progress_updated = pyqtSignal(str, float, str)  # 任务ID, 进度, 状态信息

    def __init__(self, storage_path: str = "data/breakpoints", parent=None):
        super().__init__(parent)
        self.storage_path = storage_path
        self.breakpoints: Dict[str, BreakpointState] = {}
        self.running_tasks: Dict[str, asyncio.Task] = {}
        self.save_timer = None
        self._ensure_storage_directory()

    def _ensure_save_timer(self):
        """确保保存定时器已初始化"""
        if self.save_timer is None:
            from PyQt5.QtWidgets import QApplication
            if QApplication.instance() is None:
                logger.warning("QApplication未初始化，无法创建保存定时器")
                return
            self.save_timer = QTimer()
            self.save_timer.timeout.connect(self._auto_save_breakpoints)
            self.save_timer.start(30000)  # 每30秒自动保存一次

    def _ensure_storage_directory(self):
        """确保存储目录存在"""
        try:
            os.makedirs(self.storage_path, exist_ok=True)
            logger.info(f"断点续传存储目录已准备: {self.storage_path}")
        except Exception as e:
            logger.error(f"创建存储目录失败: {e}")

    def create_breakpoint(self,
                          task_id: str,
                          task_name: str,
                          data_type: str,
                          frequency: str,
                          symbols: List[str],
                          strategy: ResumeStrategy = ResumeStrategy.RESUME_FROM_FAILURE) -> str:
        """创建断点"""
        try:
            if not task_id or '/' in task_id or '\\' in task_id or '..' in task_id: raise ValueError('task_id非法')
            breakpoint_state = BreakpointState(
                task_id=task_id,
                task_name=task_name,
                data_type=data_type,
                frequency=frequency,
                symbols=list(dict.fromkeys(symbols)) if isinstance(symbols,(list,tuple)) and all(isinstance(s,str) and s for s in symbols) and len(symbols)<=10000 else (_ for _ in ()).throw(ValueError('symbols须list[str]上限10000,字符串逐字拆分拒绝')),
                strategy=strategy.value
            )

            if task_id in self.breakpoints:
                raise ValueError(f"断点已存在,拒绝覆盖: {task_id}")
            self.breakpoints[task_id] = breakpoint_state
            if not self._save_breakpoint(task_id):
                del self.breakpoints[task_id]
                raise IOError("断点保存失败,未创建")
            self.breakpoint_created.emit(task_id, task_name)
            logger.info(f"创建断点成功: {task_name} ({task_id})")

            return task_id

        except Exception as e:
            logger.error(f"创建断点失败: {e}")
            raise

    @staticmethod
    def _normalize_accounting(state) -> None:
        """单一记账口径:历史重复/重叠/越界去重,进度按已记账重算。"""
        state.symbols = list(dict.fromkeys(state.symbols or []))
        _syms = set(state.symbols)
        def _dedup(vals, exclude=()):
            return [s for s in dict.fromkeys(vals or []) if s in _syms and s not in exclude]
        state.completed_symbols = _dedup(state.completed_symbols)
        state.failed_symbols = _dedup(state.failed_symbols, set(state.completed_symbols))
        state.skipped_symbols = _dedup(state.skipped_symbols,
            set(state.completed_symbols) | set(state.failed_symbols))
        _accounted = (len(state.completed_symbols) + len(state.failed_symbols)
                      + len(state.skipped_symbols))
        state.progress = (_accounted / len(state.symbols) * 100.0) if state.symbols else 0.0
        if isinstance(state.metadata, dict):
            # 共享 last_download_date 会毒化后续标的,历史值只留痕不作起点
            if 'last_download_date' in state.metadata:
                state.metadata.pop('last_download_date', None)
                state.metadata['legacy_shared_last_download_date_ignored'] = True

    def start_task(self, task_id: str, resume_if_paused: bool = True) -> bool:
        """启动任务"""
        try:
            if task_id not in self.breakpoints:
                logger.error(f"断点不存在: {task_id}")
                return False

            breakpoint_state = self.breakpoints[task_id]

            from core.bool_parsing import strict_bool as _sb
            try: resume_if_paused=_sb(resume_if_paused)
            except Exception: return False
            if breakpoint_state.status == "paused" and not resume_if_paused:
                return False
            if breakpoint_state.status == "completed":
                logger.info(f"任务已完成，无需启动: {task_id}")
                return True
            if breakpoint_state.status not in ("ready", "paused", "failed", "partial"):
                logger.warning(f"状态 {breakpoint_state.status} 不可启动: {task_id}")
                return False
            if task_id in self.running_tasks and not self.running_tasks[task_id].done():
                return False
            from core.bool_parsing import receipt_ok as _rok
            return _rok(self._start_task(task_id))

        except Exception as e:
            logger.error(f"启动任务失败: {e}")
            return False

    def _start_task(self, task_id: str) -> bool:
        """启动新任务;明确回执:真启动/真完成 True,失败/部分 False。"""
        breakpoint_state = self.breakpoints.get(task_id)
        try:
            if breakpoint_state is None:
                return False
            self._normalize_accounting(breakpoint_state)

            # 更新任务状态
            breakpoint_state.status = "running"
            breakpoint_state.start_time = datetime.now()
            breakpoint_state.last_updated = datetime.now()

            # 获取需要下载的股票列表（排除已完成的）
            _retry_failed = breakpoint_state.strategy in ('resume_from_failure','full_restart','retry_failed')
            if breakpoint_state.strategy=='full_restart':
                breakpoint_state.completed_symbols=[]; breakpoint_state.failed_symbols=[]; breakpoint_state.skipped_symbols=[]; breakpoint_state.progress=0.0
            elif _retry_failed:
                breakpoint_state.failed_symbols=[]
            symbols_to_download = [s for s in dict.fromkeys(breakpoint_state.symbols)
                if s not in breakpoint_state.completed_symbols and s not in breakpoint_state.failed_symbols and s not in breakpoint_state.skipped_symbols]

            if not symbols_to_download:
                _done=len(breakpoint_state.completed_symbols); _fail=len(breakpoint_state.failed_symbols)
                _skip=len(breakpoint_state.skipped_symbols)
                if not breakpoint_state.symbols or (_done==0 and _fail>0):
                    breakpoint_state.status = "failed"
                elif _fail>0 or _skip>0:
                    breakpoint_state.status = "partial"
                else:
                    breakpoint_state.status = "completed"
                self._normalize_accounting(breakpoint_state)
                breakpoint_state.metadata['progress_persisted'] = self._save_breakpoint(task_id)
                if breakpoint_state.status != "completed":
                    self.task_failed.emit(task_id, f"任务{breakpoint_state.status}: completed={_done} failed={_fail}")
                    return False
                self.task_completed.emit(task_id, {
                    'completed': len(breakpoint_state.completed_symbols),
                    'failed': len(breakpoint_state.failed_symbols),
                    'skipped': len(breakpoint_state.skipped_symbols)
                })
                return True

            if not self._save_breakpoint(task_id):
                breakpoint_state.status = "failed"
                self.task_failed.emit(task_id, "断点running状态落盘失败,未启动")
                return False
            # 创建异步任务
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            task = loop.create_task(self._execute_download_with_breakpoint(task_id, symbols_to_download))

            # 保存任务引用
            self.running_tasks[task_id] = task

            # 在新线程中运行事件循环
            thread = threading.Thread(target=self._run_async_task, args=(loop, task), daemon=True)
            thread.start()
            # cancelling/paused 任务真结束时落终态,防永久卡 cancelling
            def _done(_t, _tid=task_id):
                _st = self.breakpoints.get(_tid)
                if _st is None:
                    return
                if _st.status == "cancelling":
                    _st.status = "stopped"; _st.last_updated = datetime.now()
                    _st.metadata['progress_persisted'] = self._save_breakpoint(_tid)
                self.running_tasks.pop(_tid, None) if self.running_tasks.get(_tid) is _t else None
            task.add_done_callback(_done)

            logger.info(f"任务启动成功: {task_id}")
            return True

        except Exception as e:
            logger.error(f"启动任务失败: {e}")
            if breakpoint_state is not None:
                breakpoint_state.status = "failed"
            self.task_failed.emit(task_id, str(e))
            return False

    def _run_async_task(self, loop: asyncio.AbstractEventLoop, task: asyncio.Task):
        """运行异步任务"""
        try:
            loop.run_until_complete(task)
        except Exception as e:
            logger.error(f"异步任务执行失败: {e}")
        finally:
            loop.close()

    async def _execute_download_with_breakpoint(self, task_id: str, symbols: List[str]):
        """执行带断点的下载"""
        try:
            breakpoint_state = self.breakpoints[task_id]

            # 获取服务
            downloader = get_enhanced_duckdb_downloader()
            if not downloader:
                raise Exception("无法获取数据下载器")

            total_symbols = len(symbols)
            for i, symbol in enumerate(symbols):
                # 检查任务是否被停止
                if breakpoint_state.status == "stopped":
                    logger.info(f"任务已停止: {task_id}")
                    break

                # 更新当前符号;进度只按已记账标的重算,不按循环下标冒充
                breakpoint_state.current_symbol = symbol
                self._normalize_accounting(breakpoint_state)
                progress = breakpoint_state.progress
                breakpoint_state.last_updated = datetime.now()

                # 发送进度信号
                self.progress_updated.emit(task_id, progress, f"正在下载: {symbol}")

                try:
                    # 执行下载
                    success = await downloader.download_single_symbol_with_breakpoint(
                        symbol,
                        data_type=breakpoint_state.data_type,
                        frequency=breakpoint_state.frequency,
                        resume_state=breakpoint_state
                    )

                    from core.bool_parsing import receipt_ok as _rok2
                    # 管理器为唯一记账方:下载器不得直接 append;此处去重互斥
                    if _rok2(success):
                        if symbol not in breakpoint_state.completed_symbols:
                            breakpoint_state.completed_symbols.append(symbol)
                        breakpoint_state.failed_symbols = [s for s in breakpoint_state.failed_symbols if s != symbol]
                        breakpoint_state.skipped_symbols = [s for s in breakpoint_state.skipped_symbols if s != symbol]
                        logger.info(f"下载成功: {symbol}")
                    else:
                        if symbol not in breakpoint_state.completed_symbols and symbol not in breakpoint_state.failed_symbols:
                            breakpoint_state.failed_symbols.append(symbol)
                        logger.warning(f"下载失败: {symbol}")

                except Exception as e:
                    if symbol not in breakpoint_state.completed_symbols and symbol not in breakpoint_state.failed_symbols:
                        breakpoint_state.failed_symbols.append(symbol)
                    logger.error(f"下载异常: {symbol}, {e}")
                self._normalize_accounting(breakpoint_state)
                breakpoint_state.last_updated = datetime.now()
                if not self._save_breakpoint(task_id):
                    breakpoint_state.metadata['progress_persisted'] = False
                    breakpoint_state.metadata['progress_persist_failures'] = breakpoint_state.metadata.get('progress_persist_failures', 0) + 1
                    logger.error(f"断点逐股落盘失败: {task_id} {symbol}")

            if breakpoint_state.status != "stopped":
                self._normalize_accounting(breakpoint_state)
                _done=len(breakpoint_state.completed_symbols); _fail=len(breakpoint_state.failed_symbols)
                _skip=len(breakpoint_state.skipped_symbols)
                _total=len(breakpoint_state.symbols)
                if _done+_fail+_skip >= _total and _total>0:
                    breakpoint_state.status = ("completed" if _fail==0 and _skip==0 else
                        "failed" if _done==0 and _fail>0 else "partial")
                    self._normalize_accounting(breakpoint_state)
                    breakpoint_state.metadata['progress_persisted'] = self._save_breakpoint(task_id)
                    self.task_completed.emit(task_id, {
                        'completed': _done, 'failed': _fail,
                        'skipped': len(breakpoint_state.skipped_symbols),
                        'status': breakpoint_state.status})
                    logger.info(f"任务终态 {breakpoint_state.status}: {task_id}")

        except asyncio.CancelledError:
            if breakpoint_state.status == "cancelling":
                breakpoint_state.status = "stopped"
            breakpoint_state.metadata['progress_persisted'] = self._save_breakpoint(task_id)
            raise
        except Exception as e:
            breakpoint_state.status = "failed"
            breakpoint_state.metadata['progress_persisted'] = self._save_breakpoint(task_id)
            self.task_failed.emit(task_id, str(e))
            logger.error(f"任务执行失败: {task_id}, {e}")

    def pause_task(self, task_id: str, reason: str = "用户手动暂停") -> bool:
        """暂停任务"""
        try:
            if task_id not in self.breakpoints:
                logger.error(f"断点不存在: {task_id}")
                return False

            breakpoint_state = self.breakpoints[task_id]

            if breakpoint_state.status == "running":
                # 迭代71: 先落盘paused再取消,保存失败恢复running不假暂停
                _old = (breakpoint_state.status, breakpoint_state.pause_time,
                        breakpoint_state.last_updated)
                breakpoint_state.status = "paused"
                breakpoint_state.pause_time = datetime.now()
                breakpoint_state.last_updated = datetime.now()
                if not self._save_breakpoint(task_id):
                    (breakpoint_state.status, breakpoint_state.pause_time,
                     breakpoint_state.last_updated) = _old
                    logger.error(f"暂停落盘失败,任务仍运行: {task_id}")
                    return False
                if task_id in self.running_tasks:
                    self.running_tasks[task_id].cancel()
                    # 保留引用至真结束(done回调清理),delete不得在unwind中删文件
                self.task_paused.emit(task_id, reason)
                logger.info(f"任务已暂停: {task_id}")

                return True
            else:
                logger.warning(f"任务状态不支持暂停: {breakpoint_state.status}")
                return False

        except Exception as e:
            logger.error(f"暂停任务失败: {e}")
            return False

    def resume_task(self, task_id: str, strategy: Optional[ResumeStrategy] = None) -> bool:
        """恢复任务"""
        try:
            if task_id not in self.breakpoints:
                logger.error(f"断点不存在: {task_id}")
                return False

            breakpoint_state = self.breakpoints[task_id]

            if breakpoint_state.status == "paused":
                _rt=self.running_tasks.get(task_id)
                if _rt is not None and not _rt.done(): return False
                _old=(breakpoint_state.strategy, breakpoint_state.resume_time, breakpoint_state.last_updated)
                if strategy:
                    breakpoint_state.strategy = strategy.value
                breakpoint_state.resume_time = datetime.now()
                breakpoint_state.last_updated = datetime.now()
                if not self._save_breakpoint(task_id):
                    (breakpoint_state.strategy, breakpoint_state.resume_time,
                     breakpoint_state.last_updated) = _old  # 半应用回滚
                    return False
                # 重新启动任务:仅真启动/真完成才发 resumed 并返 True
                from core.bool_parsing import receipt_ok as _rok3
                if not _rok3(self._start_task(task_id)):
                    logger.error(f"任务恢复启动失败,不发resumed: {task_id} status={breakpoint_state.status}")
                    return False
                self.task_resumed.emit(task_id)
                logger.info(f"任务已恢复: {task_id}")

                return True
            else:
                logger.warning(f"任务状态不支持恢复: {breakpoint_state.status}")
                return False

        except Exception as e:
            logger.error(f"恢复任务失败: {e}")
            return False

    def stop_task(self, task_id: str, reason: str = "用户手动停止") -> bool:
        """停止任务"""
        try:
            if task_id not in self.breakpoints:
                logger.error(f"断点不存在: {task_id}")
                return False

            breakpoint_state = self.breakpoints[task_id]

            if breakpoint_state.status in ["running", "paused"]:
                # 先请求取消, 未确认不落 stopped 终态
                _old_status = breakpoint_state.status
                _task = self.running_tasks.get(task_id)
                if _task is not None and not _task.done():
                    breakpoint_state.status = "cancelling"
                    breakpoint_state.last_updated = datetime.now()
                    if not self._save_breakpoint(task_id):
                        breakpoint_state.status = _old_status
                        logger.error(f"停止落盘失败,未取消任务: {task_id}")
                        return False
                    _task.cancel()
                    logger.info(f"任务停止已请求(未确认): {task_id}")
                    return False  # 未确认不报停止成功
                breakpoint_state.status = "stopped"
                breakpoint_state.last_updated = datetime.now()
                if not self._save_breakpoint(task_id):
                    breakpoint_state.status = _old_status
                    logger.error(f"停止落盘失败已回滚: {task_id}")
                    return False
                self.running_tasks.pop(task_id, None)
                logger.info(f"任务已停止: {task_id}")

                return True
            else:
                logger.warning(f"任务状态不支持停止: {breakpoint_state.status}")
                return False

        except Exception as e:
            logger.error(f"停止任务失败: {e}")
            return False

    def delete_breakpoint(self, task_id: str) -> bool:
        """删除断点"""
        try:
            if task_id not in self.breakpoints:
                return False
            _task = self.running_tasks.get(task_id)
            if _task is not None and not _task.done():
                _task.cancel()
                logger.warning(f"断点任务运行中,已请求取消,未确认前不删除: {task_id}")
                return False
            if not self._delete_breakpoint_file(task_id):
                return False
            del self.breakpoints[task_id]
            self.running_tasks.pop(task_id, None)
            logger.info(f"断点已删除: {task_id}")
            return True

        except Exception as e:
            logger.error(f"删除断点失败: {e}")
            return False

    def get_breakpoint_status(self, task_id: str) -> Optional[Dict[str, Any]]:
        """获取断点状态"""
        try:
            if task_id not in self.breakpoints:
                return None

            breakpoint_state = self.breakpoints[task_id]
            self._normalize_accounting(breakpoint_state)
            return {
                'task_id': breakpoint_state.task_id,
                'task_name': breakpoint_state.task_name,
                'data_type': breakpoint_state.data_type,
                'frequency': breakpoint_state.frequency,
                'total_symbols': len(breakpoint_state.symbols),
                'completed_symbols': len(breakpoint_state.completed_symbols),
                'failed_symbols': len(breakpoint_state.failed_symbols),
                'skipped_symbols': len(breakpoint_state.skipped_symbols),
                'progress': breakpoint_state.progress,
                'current_symbol': breakpoint_state.current_symbol,
                'status': breakpoint_state.status,
                'strategy': breakpoint_state.strategy,
                'start_time': breakpoint_state.start_time.isoformat() if breakpoint_state.start_time else None,
                'pause_time': breakpoint_state.pause_time.isoformat() if breakpoint_state.pause_time else None,
                'resume_time': breakpoint_state.resume_time.isoformat() if breakpoint_state.resume_time else None,
                'created_at': breakpoint_state.created_at.isoformat(),
                'last_updated': breakpoint_state.last_updated.isoformat()
            }
        except Exception as e:
            logger.error(f"获取断点状态失败: {e}")
            return None

    def get_all_breakpoints(self) -> List[Dict[str, Any]]:
        """获取所有断点; 异常返回None与空列表区分"""
        try:
            return [self.get_breakpoint_status(task_id) for task_id in list(self.breakpoints.keys())]
        except Exception as e:
            logger.error(f"获取所有断点失败: {e}")
            self.last_query_error=str(e)
            return None

    def _breakpoint_path(self, task_id: str) -> str:
        import re as _re
        if not isinstance(task_id,str) or not _re.fullmatch(r'[A-Za-z0-9_.-]+', task_id) or '..' in task_id:
            raise ValueError(f"非法task_id路径拒绝: {task_id!r}")
        _base=os.path.realpath(self.storage_path)
        _p=os.path.realpath(os.path.join(_base, f"{task_id}.json"))
        if os.path.dirname(_p)!=_base:
            raise ValueError("断点路径穿越拒绝")
        return _p

    def _save_breakpoint(self, task_id: str) -> bool:
        """保存断点(原子写,返回是否落盘)。"""
        try:
            # 确保定时器已初始化
            self._ensure_save_timer()

            if task_id not in self.breakpoints:
                return False

            breakpoint_state = self.breakpoints[task_id]
            file_path = self._breakpoint_path(task_id)

            # 序列化状态
            state_dict = {
                'task_id': breakpoint_state.task_id,
                'task_name': breakpoint_state.task_name,
                'data_type': breakpoint_state.data_type,
                'frequency': breakpoint_state.frequency,
                'symbols': breakpoint_state.symbols,
                'completed_symbols': breakpoint_state.completed_symbols,
                'failed_symbols': breakpoint_state.failed_symbols,
                'skipped_symbols': breakpoint_state.skipped_symbols,
                'progress': breakpoint_state.progress,
                'current_symbol': breakpoint_state.current_symbol,
                'status': breakpoint_state.status,
                'strategy': breakpoint_state.strategy,
                'metadata': breakpoint_state.metadata,
                'created_at': breakpoint_state.created_at.isoformat(),
                'last_updated': breakpoint_state.last_updated.isoformat(),
                'start_time': breakpoint_state.start_time.isoformat() if breakpoint_state.start_time else None,
                'pause_time': breakpoint_state.pause_time.isoformat() if breakpoint_state.pause_time else None,
                'resume_time': breakpoint_state.resume_time.isoformat() if breakpoint_state.resume_time else None
            }

            _tmp = file_path + f'.{__import__("os").getpid()}.{__import__("uuid").uuid4().hex}.tmp'
            with open(_tmp, 'w', encoding='utf-8') as f:
                json.dump(state_dict, f, ensure_ascii=False, indent=2)
            os.replace(_tmp, file_path)
            return True
        except Exception as e:
            logger.error(f"保存断点失败: {e}")
            return False

    def _load_breakpoint(self, task_id: str) -> Optional[BreakpointState]:
        """加载断点"""
        try:
            file_path = self._breakpoint_path(task_id)

            if not os.path.exists(file_path):
                return None

            with open(file_path, 'r', encoding='utf-8') as f:
                state_dict = json.load(f)

            # 加载校验:状态枚举/progress有限/completed子集/task_id一致,毒化文件不冒充终态
            import math as _m
            if state_dict.get('task_id') != task_id:
                raise ValueError(f"断点task_id与文件名不一致: {state_dict.get('task_id')}!={task_id}")
            if state_dict.get('status') not in ('ready','running','paused','completed','failed','stopped','partial','cancelling'):
                raise ValueError(f"断点status非法: {state_dict.get('status')!r}")
            _prog = state_dict.get('progress', 0.0)
            if isinstance(_prog,bool) or not isinstance(_prog,(int,float)) or not _m.isfinite(_prog) or not (0.0 <= _prog <= 100.0):
                raise ValueError(f"断点progress非法: {_prog!r}")
            _syms = state_dict.get('symbols')
            if not isinstance(_syms, list) or not _syms or len(_syms)>10000 or not all(isinstance(s,str) and s for s in _syms) or len(set(_syms))!=len(_syms):
                raise ValueError("断点symbols非法/空/重复/超限")
            if state_dict.get('strategy','resume_from_failure') not in ('resume_from_failure','resume_from_next','full_restart','merge_existing'):
                raise ValueError("断点strategy非法")
            if not isinstance(state_dict.get('metadata',{}),dict):
                raise ValueError("断点metadata须dict")
            for _tf in ('created_at','last_updated','start_time','pause_time','resume_time'):
                if state_dict.get(_tf):
                    _dt=datetime.fromisoformat(state_dict[_tf])
                    if _dt>datetime.now()+__import__('datetime').timedelta(minutes=5):
                        raise ValueError("断点时间戳未来")
            # 历史重复/重叠/越界:去重重算,不整批丢弃也不重复计数
            _clean={}
            _dropped_hist=0
            for _k in ('completed_symbols','failed_symbols','skipped_symbols'):
                _v = state_dict.get(_k, [])
                if not isinstance(_v, list) or not all(isinstance(s,str) for s in _v):
                    raise ValueError(f"断点{_k}须list[str]")
                _dedup=[s for s in dict.fromkeys(_v) if s in set(_syms)]
                _dropped_hist += len(_v)-len(_dedup)
                _clean[_k]=_dedup
            _clean['failed_symbols']=[s for s in _clean['failed_symbols'] if s not in set(_clean['completed_symbols'])]
            _clean['skipped_symbols']=[s for s in _clean['skipped_symbols']
                if s not in set(_clean['completed_symbols']) and s not in set(_clean['failed_symbols'])]
            _accounted=sum(len(_clean[_k]) for _k in _clean)
            _prog=_accounted/len(_syms)*100.0 if _syms else 0.0
            _st=state_dict.get('status')
            if _st=='completed' and (set(_clean['completed_symbols'])!=set(_syms) or _clean['failed_symbols'] or _clean['skipped_symbols']):
                _st='partial' if _clean['failed_symbols'] or _clean['skipped_symbols'] else 'paused'
            if _st=='partial' and not _clean['failed_symbols'] and not _clean['skipped_symbols']:
                _st='completed' if set(_clean['completed_symbols'])==set(_syms) else 'paused'
            if _st=='ready' and _accounted:
                _st='paused'
            state_dict['completed_symbols']=_clean['completed_symbols']
            state_dict['failed_symbols']=_clean['failed_symbols']
            state_dict['skipped_symbols']=_clean['skipped_symbols']
            state_dict['progress']=_prog
            state_dict['status']=_st
            if _dropped_hist:
                state_dict.setdefault('metadata',{})['history_duplicates_dropped']=_dropped_hist

            breakpoint_state = BreakpointState(
                task_id=state_dict['task_id'],
                task_name=state_dict['task_name'],
                data_type=state_dict['data_type'],
                frequency=state_dict['frequency'],
                symbols=state_dict['symbols'],
                completed_symbols=state_dict.get('completed_symbols', []),
                failed_symbols=state_dict.get('failed_symbols', []),
                skipped_symbols=state_dict.get('skipped_symbols', []),
                progress=state_dict.get('progress', 0.0),
                current_symbol=state_dict.get('current_symbol'),
                start_time=datetime.fromisoformat(state_dict['start_time']) if state_dict.get('start_time') else None,
                pause_time=datetime.fromisoformat(state_dict['pause_time']) if state_dict.get('pause_time') else None,
                resume_time=datetime.fromisoformat(state_dict['resume_time']) if state_dict.get('resume_time') else None,
                # 崩溃对账:文件里 running/cancelling 无活任务,降 paused 不假 running
                status=('paused' if state_dict['status'] in ('running', 'cancelling')
                        else state_dict['status']),
                strategy=state_dict.get('strategy', 'resume_from_failure'),
                metadata=state_dict.get('metadata', {}),
                created_at=datetime.fromisoformat(state_dict['created_at']),
                last_updated=datetime.fromisoformat(state_dict['last_updated'])
            )

            return breakpoint_state

        except Exception as e:
            logger.error(f"加载断点失败: {e}")
            return None

    def _delete_breakpoint_file(self, task_id: str) -> bool:
        try:
            file_path = self._breakpoint_path(task_id)
            if os.path.exists(file_path):
                os.remove(file_path)
            return not os.path.exists(file_path)
        except Exception as e:
            logger.error(f"删除断点文件失败: {e}")
            return False

    def _auto_save_breakpoints(self):
        """自动保存断点;失败计数留痕,不静默吞。"""
        _fail = []
        for task_id in list(self.breakpoints.keys()):
            if not self._save_breakpoint(task_id):
                _fail.append(task_id)
                _st = self.breakpoints.get(task_id)
                if _st is not None:
                    _st.metadata['progress_persisted'] = False
                    _st.metadata['auto_save_failures'] = _st.metadata.get('auto_save_failures', 0) + 1
        self.last_auto_save_failures = _fail
        if _fail:
            logger.error(f"断点自动保存失败: {_fail}")
        return not _fail

    def load_all_breakpoints(self) -> bool:
        """加载所有断点: 单读+失败清单+原子替换,部分失败不冒充全量"""
        if not os.path.exists(self.storage_path):
            self.last_load_failures=[]
            return True
        loaded={}; failures=[]
        try:
            filenames=os.listdir(self.storage_path)
        except Exception as e:
            self.last_load_error=str(e)
            logger.error(f"加载所有断点失败: {e}")
            return False
        for filename in filenames:
            if filename.endswith('.json'):
                task_id=filename[:-5]
                _bp=self._load_breakpoint(task_id)
                if _bp:
                    loaded[task_id]=_bp
                else:
                    failures.append(filename)
        self.breakpoints=loaded
        self.last_load_failures=failures
        if failures:
            logger.error(f"断点加载部分失败: {failures}")
        return not failures

    def validate_breakpoint(self, task_id: str) -> bool:
        """验证断点有效性"""
        try:
            if task_id not in self.breakpoints:
                return False

            breakpoint_state = self.breakpoints[task_id]

            # 检查必要字段
            required_fields = ['task_id', 'task_name', 'data_type', 'frequency', 'symbols', 'status']
            for field in required_fields:
                if not getattr(breakpoint_state, field, None):
                    return False

            return True

        except Exception as e:
            logger.error(f"验证断点失败: {e}")
            return False


# 服务工厂函数
def get_breakpoint_resume_manager() -> BreakpointResumeManager:
    """获取断点续传管理器"""
    return BreakpointResumeManager()