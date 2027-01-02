from loguru import logger
#!/usr/bin/env python3
"""
进度持久化管理器

实现保存和恢复导入进度功能,包括:
- 任务进度保存
- 断点续传
- 进度状态管理
- 数据完整性检查
"""

import json
import sqlite3
import threading
from typing import Dict, Any, Optional, List
from datetime import datetime, timedelta
from pathlib import Path
from dataclasses import dataclass, asdict
from enum import Enum
from PyQt5.QtCore import QObject, QTimer, pyqtSignal
from ..database.unified_sqlite_access import UnifiedSQLiteAccess

class ProgressStatus(Enum):
    """进度状态"""
    PENDING = "pending"  # 待开始
    RUNNING = "running"  # 运行中
    PAUSED = "paused"  # 已暂停
    COMPLETED = "completed"  # 已完成
    FAILED = "failed"  # 已失败
    CANCELLED = "cancelled"  # 已取消

def _parse_progress_ts(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{field}须非空ISO时间字符串: {value!r}')
    try:
        ts = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
    except ValueError:
        raise ValueError(f'{field}不可解析: {value!r}')
    from ..future_gate import moment_is_future
    if moment_is_future(ts):
        raise ValueError(f'{field}为未来时间拒绝: {value!r}')
    return ts

def _check_count(value, field):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f'{field}须非负整数: {value!r}')
    return value

def _check_pct(value, field='progress_percentage'):
    import math as _math
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not _math.isfinite(float(value)) or not (0 <= float(value) <= 100):
        raise ValueError(f'{field}须有限0-100: {value!r}')
    return float(value)

def _check_json_dict(value, field):
    if not isinstance(value, dict):
        raise ValueError(f'{field}须dict: {type(value).__name__}')
    from ..strict_json import reject_nonfinite_values
    reject_nonfinite_values(value)
    json.dumps(value, ensure_ascii=False, allow_nan=False)  # 可序列化校验
    return value

def _validate_checkpoint(cp, expected_task_id=None):
    """检查点共用校验(iter224B):身份互核/计数/pct/未来时间/snapshot。"""
    if not isinstance(getattr(cp, 'checkpoint_id', None), str) or not cp.checkpoint_id.strip():
        raise ValueError(f'checkpoint_id须非空字符串: {getattr(cp, "checkpoint_id", None)!r}')
    if not isinstance(getattr(cp, 'task_id', None), str) or not cp.task_id.strip():
        raise ValueError(f'checkpoint task_id须非空字符串: {getattr(cp, "task_id", None)!r}')
    if expected_task_id is not None and cp.task_id != expected_task_id:
        raise ValueError(f'checkpoint task_id与任务不一致: {cp.task_id!r} != {expected_task_id!r}')
    if not isinstance(getattr(cp, 'status', None), ProgressStatus):
        raise ValueError(f'checkpoint status非法: {getattr(cp, "status", None)!r}')
    _parse_progress_ts(cp.timestamp, 'checkpoint timestamp')
    _check_pct(cp.progress_percentage)
    _check_count(cp.processed_count, 'processed_count')
    _check_count(cp.total_count, 'total_count')
    if cp.processed_count > cp.total_count:
        raise ValueError(f'checkpoint processed_count>total_count: {cp.processed_count}>{cp.total_count}')
    if not isinstance(cp.current_item, str):
        raise ValueError('checkpoint current_item须字符串')
    _check_json_dict(cp.data_snapshot, 'data_snapshot')
    return cp

def _validate_task_progress(progress):
    """任务进度共用校验(iter224B):save/load/from_dict同一口径。

    计数非负且和<=total(total=0时三计数须0);completed须total>0、
    processed+failed+skipped=total且pct=100,终态假计数不得落盘/回读;
    created/updated/checkpoint时间过future_gate;checkpoint身份互核。
    """
    if not isinstance(getattr(progress, 'task_id', None), str) or not progress.task_id.strip():
        raise ValueError(f'task_id须非空字符串: {getattr(progress, "task_id", None)!r}')
    for _f in ('task_name', 'task_type', 'current_phase', 'current_item'):
        if not isinstance(getattr(progress, _f, None), str):
            raise ValueError(f'{_f}须字符串')
    if not isinstance(getattr(progress, 'status', None), ProgressStatus):
        raise ValueError(f'status非法: {getattr(progress, "status", None)!r}')
    _created = _parse_progress_ts(progress.created_at, 'created_at')
    _updated = _parse_progress_ts(progress.updated_at, 'updated_at')
    if (_created.tzinfo is None) != (_updated.tzinfo is None):
        raise ValueError('created_at/updated_at时区口径不一致')
    if _updated < _created:
        raise ValueError('updated_at早于created_at')
    _check_count(progress.total_items, 'total_items')
    _check_count(progress.processed_items, 'processed_items')
    _check_count(progress.failed_items, 'failed_items')
    _check_count(progress.skipped_items, 'skipped_items')
    _done = progress.processed_items + progress.failed_items + progress.skipped_items
    if _done > progress.total_items:
        raise ValueError(f'计数和超过total: {_done}>{progress.total_items}')
    _pct = _check_pct(progress.progress_percentage)
    if progress.status is ProgressStatus.COMPLETED:
        if progress.total_items <= 0 or _done != progress.total_items:
            raise ValueError(f'completed计数未闭合: processed+failed+skipped={_done} total={progress.total_items}')
        if abs(_pct - 100.0) > 1e-9:
            raise ValueError(f'completed progress_percentage须100: {_pct}')
    _eta = getattr(progress, 'estimated_remaining_time', None)
    if _eta is not None:
        import math as _math
        if isinstance(_eta, bool) or not isinstance(_eta, (int, float)) \
                or not _math.isfinite(float(_eta)) or float(_eta) < 0:
            raise ValueError(f'estimated_remaining_time须有限非负或None: {_eta!r}')
    _check_json_dict(progress.metadata if progress.metadata is not None else {}, 'metadata')
    _cps = progress.checkpoints if progress.checkpoints is not None else []
    if not isinstance(_cps, list):
        raise ValueError('checkpoints须list')
    _seen = set()
    for _cp in _cps:
        _validate_checkpoint(_cp, expected_task_id=progress.task_id)
        if _cp.checkpoint_id in _seen:
            raise ValueError(f'重复checkpoint_id: {_cp.checkpoint_id}')
        _seen.add(_cp.checkpoint_id)
    return progress


@dataclass
class ProgressCheckpoint:
    """进度检查点"""
    checkpoint_id: str
    task_id: str
    timestamp: str
    progress_percentage: float
    current_item: str
    processed_count: int
    total_count: int
    data_snapshot: dict
    status: ProgressStatus

    def to_dict(self) -> dict:
        """转换为字典"""
        data = asdict(self)
        data['status'] = self.status.value
        return data

    @classmethod
    def from_dict(cls, data: dict) -> 'ProgressCheckpoint':
        """从字典创建(deepcopy不篡改入参,共用校验)"""
        if not isinstance(data, dict):
            raise ValueError('checkpoint data须dict')
        import copy as _copy
        data = _copy.deepcopy(data)
        status = ProgressStatus(data.pop('status'))
        return _validate_checkpoint(cls(status=status, **data))

@dataclass
class TaskProgress:
    """任务进度"""
    task_id: str
    task_name: str
    task_type: str
    created_at: str
    updated_at: str
    status: ProgressStatus

    # 进度信息
    total_items: int
    processed_items: int
    failed_items: int
    skipped_items: int
    progress_percentage: float

    # 当前状态
    current_phase: str
    current_item: str
    estimated_remaining_time: Optional[float] = None

    # 检查点列表
    checkpoints: List[ProgressCheckpoint] = None

    # 元数据
    metadata: dict = None

    def __post_init__(self):
        if self.checkpoints is None:
            self.checkpoints = []
        if self.metadata is None:
            self.metadata = {}

    def to_dict(self) -> dict:
        """转换为字典"""
        data = asdict(self)
        data['status'] = self.status.value
        data['checkpoints'] = [cp.to_dict() for cp in self.checkpoints]
        return data

    @classmethod
    def from_dict(cls, data: dict) -> 'TaskProgress':
        """从字典创建(deepcopy不篡改入参,共用校验含checkpoint互核)"""
        if not isinstance(data, dict):
            raise ValueError('task progress data须dict')
        import copy as _copy
        data = _copy.deepcopy(data)
        checkpoints_data = data.pop('checkpoints', [])
        if not isinstance(checkpoints_data, list):
            raise ValueError('checkpoints须list')
        status = ProgressStatus(data.pop('status'))
        checkpoints = [ProgressCheckpoint.from_dict(cp_data) for cp_data in checkpoints_data]
        return _validate_task_progress(
            cls(status=status, checkpoints=checkpoints, **data))

class ProgressDatabase:
    """进度数据库管理器"""

    def __init__(self, db_path: str = "data/factorweave_system.sqlite"):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_database()

    def _init_database(self):
        """初始化数据库"""
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                conn.execute('''
                    CREATE TABLE IF NOT EXISTS task_progress (
                        task_id TEXT PRIMARY KEY,
                        task_name TEXT NOT NULL,
                        task_type TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        status TEXT NOT NULL,
                        total_items INTEGER DEFAULT 0,
                        processed_items INTEGER DEFAULT 0,
                        failed_items INTEGER DEFAULT 0,
                        skipped_items INTEGER DEFAULT 0,
                        progress_percentage REAL DEFAULT 0.0,
                        current_phase TEXT DEFAULT '',
                        current_item TEXT DEFAULT '',
                        estimated_remaining_time REAL,
                        metadata TEXT DEFAULT '{}'
                    )
                ''')

                conn.execute('''
                    CREATE TABLE IF NOT EXISTS progress_checkpoints (
                        checkpoint_id TEXT PRIMARY KEY,
                        task_id TEXT NOT NULL,
                        timestamp TEXT NOT NULL,
                        progress_percentage REAL NOT NULL,
                        current_item TEXT NOT NULL,
                        processed_count INTEGER NOT NULL,
                        total_count INTEGER NOT NULL,
                        data_snapshot TEXT NOT NULL,
                        status TEXT NOT NULL,
                        FOREIGN KEY (task_id) REFERENCES task_progress (task_id)
                    )
                ''')

                conn.execute('''
                    CREATE INDEX IF NOT EXISTS idx_task_progress_status 
                    ON task_progress (status)
                ''')

                conn.execute('''
                    CREATE INDEX IF NOT EXISTS idx_checkpoints_task_id 
                    ON progress_checkpoints (task_id, timestamp)
                ''')

        except Exception as e:
            logger.error(f"初始化进度数据库失败: {e}")
            raise

    def save_progress(self, progress: TaskProgress) -> bool:
        """保存任务进度"""
        try:
            _validate_task_progress(progress)  # iter224B 假计数/未来时间不落盘
            with self._lock:
                db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
                with db.get_connection() as conn:
                    # 未来updated_at拒绝落盘,防压住后续正常写入
                    try:
                        _upd = datetime.fromisoformat(str(progress.updated_at).replace('Z', '+00:00'))
                    except Exception:
                        logger.error(f"updated_at不可解析拒绝: {progress.updated_at!r}")
                        return False
                    _now = datetime.now(_upd.tzinfo) if _upd.tzinfo else datetime.now()
                    if (_upd - _now).total_seconds() > 300:
                        logger.error(f"updated_at未来拒绝: {progress.updated_at!r}")
                        return False
                    _ex = conn.execute("SELECT status, updated_at FROM task_progress WHERE task_id=?", (progress.task_id,)).fetchone()
                    if _ex is not None:
                        _term = ('completed','failed','cancelled')
                        # 已存终态拒绝变更为另一终态/非终态;同终态幂等除外
                        if _ex[0] in _term and progress.status.value != _ex[0]:
                            return False
                        if str(progress.updated_at) < str(_ex[1]):
                            return False
                    conn.execute('''
                        INSERT OR REPLACE INTO task_progress 
                        (task_id, task_name, task_type, created_at, updated_at, status,
                         total_items, processed_items, failed_items, skipped_items,
                         progress_percentage, current_phase, current_item, 
                         estimated_remaining_time, metadata)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ''', (
                        progress.task_id, progress.task_name, progress.task_type,
                        progress.created_at, progress.updated_at, progress.status.value,
                        progress.total_items, progress.processed_items,
                        progress.failed_items, progress.skipped_items,
                        progress.progress_percentage, progress.current_phase,
                        progress.current_item, progress.estimated_remaining_time,
                        json.dumps(progress.metadata, ensure_ascii=False, allow_nan=False)
                    ))

                    # 保存检查点
                    for checkpoint in progress.checkpoints:
                        conn.execute('''
                            INSERT OR REPLACE INTO progress_checkpoints
                            (checkpoint_id, task_id, timestamp, progress_percentage,
                             current_item, processed_count, total_count, 
                             data_snapshot, status)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ''', (
                            checkpoint.checkpoint_id, checkpoint.task_id,
                            checkpoint.timestamp, checkpoint.progress_percentage,
                            checkpoint.current_item, checkpoint.processed_count,
                            checkpoint.total_count, json.dumps(checkpoint.data_snapshot, ensure_ascii=False, allow_nan=False),
                            checkpoint.status.value
                        ))

                    return True

        except Exception as e:
            logger.error(f"保存任务进度失败: {e}")
            return False

    def load_progress(self, task_id: str) -> Optional[TaskProgress]:
        """加载任务进度"""
        try:
            with self._lock:
                db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
                with db.get_connection() as conn:
                    # 加载任务进度
                    cursor = conn.execute('''
                        SELECT * FROM task_progress WHERE task_id = ?
                    ''', (task_id,))

                    row = cursor.fetchone()
                    if not row:
                        return None

                    # 加载检查点
                    checkpoints_cursor = conn.execute('''
                        SELECT * FROM progress_checkpoints 
                        WHERE task_id = ? ORDER BY timestamp DESC LIMIT 1000
                    ''', (task_id,))

                    checkpoints = []
                    for cp_row in checkpoints_cursor.fetchall():
                        checkpoint = ProgressCheckpoint(
                            checkpoint_id=cp_row['checkpoint_id'],
                            task_id=cp_row['task_id'],
                            timestamp=cp_row['timestamp'],
                            progress_percentage=cp_row['progress_percentage'],
                            current_item=cp_row['current_item'],
                            processed_count=cp_row['processed_count'],
                            total_count=cp_row['total_count'],
                            data_snapshot=__import__('core.strict_json', fromlist=['strict_json_loads']).strict_json_loads(cp_row['data_snapshot']),
                            status=ProgressStatus(cp_row['status'])
                        )
                        checkpoints.append(checkpoint)

                    checkpoints.reverse()
                    progress = TaskProgress(
                        task_id=row['task_id'],
                        task_name=row['task_name'],
                        task_type=row['task_type'],
                        created_at=row['created_at'],
                        updated_at=row['updated_at'],
                        status=ProgressStatus(row['status']),
                        total_items=row['total_items'],
                        processed_items=row['processed_items'],
                        failed_items=row['failed_items'],
                        skipped_items=row['skipped_items'],
                        progress_percentage=row['progress_percentage'],
                        current_phase=row['current_phase'],
                        current_item=row['current_item'],
                        estimated_remaining_time=row['estimated_remaining_time'],
                        checkpoints=checkpoints,
                        metadata=__import__('core.strict_json', fromlist=['strict_json_loads']).strict_json_loads(row['metadata'])
                    )

                    if progress.task_id != task_id:
                        raise ValueError(f'回读task_id不一致: {progress.task_id!r} != {task_id!r}')
                    return _validate_task_progress(progress)

        except Exception as e:
            logger.error(f"加载任务进度失败: {e}")
            return None

    def delete_progress(self, task_id: str) -> bool:
        """删除任务进度"""
        try:
            with self._lock:
                db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
                with db.get_connection() as conn:
                    conn.execute('DELETE FROM progress_checkpoints WHERE task_id = ?', (task_id,))
                    _c=conn.execute('DELETE FROM task_progress WHERE task_id = ?', (task_id,))
                    getattr(self,'active_progress',{}).pop(task_id,None)
                    return _c.rowcount>0

        except Exception as e:
            logger.error(f"删除任务进度失败: {e}")
            return False

    def get_all_progress(self) -> List[TaskProgress]:
        """获取所有任务进度"""
        try:
            with self._lock:
                db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
                with db.get_connection() as conn:
                    cursor = conn.execute('SELECT task_id FROM task_progress ORDER BY updated_at DESC LIMIT 1000')
                    task_ids = [row['task_id'] for row in cursor.fetchall()]

                    return [x for x in (self.load_progress(t) for t in task_ids) if x]

        except Exception as e:
            logger.error(f"获取所有任务进度失败: {e}")
            return []

    def cleanup_old_progress(self, days: int = 30) -> int:
        """清理旧的进度记录"""
        if isinstance(days,bool) or not isinstance(days,int) or not (1 <= days <= 3650):
            return 0
        try:
            cutoff_date = (datetime.now() - timedelta(days=days)).isoformat()

            with self._lock:
                db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
                with db.get_connection() as conn:
                    # 删除旧的已完成任务
                    cursor = conn.execute('''
                        DELETE FROM progress_checkpoints 
                        WHERE task_id IN (
                            SELECT task_id FROM task_progress 
                            WHERE status IN ('completed', 'failed', 'cancelled') 
                            AND updated_at < ?
                        )
                    ''', (cutoff_date,))

                    deleted_checkpoints = cursor.rowcount

                    cursor = conn.execute('''
                        DELETE FROM task_progress 
                        WHERE status IN ('completed', 'failed', 'cancelled') 
                        AND updated_at < ?
                    ''', (cutoff_date,))

                    deleted_tasks = cursor.rowcount

                    logger.info(f"清理了 {deleted_tasks} 个旧任务和 {deleted_checkpoints} 个检查点")
                    return deleted_tasks

        except Exception as e:
            logger.error(f"清理旧进度记录失败: {e}")
            return 0

def _mgr_locked(fn):
    from functools import wraps
    @wraps(fn)
    def _wrap(self,*a,**k):
        with self._mgr_lock:
            return fn(self,*a,**k)
    return _wrap

class ProgressPersistenceManager(QObject):
    """进度持久化管理器"""

    # 信号定义
    progress_saved = pyqtSignal(str)  # 任务ID
    progress_loaded = pyqtSignal(str, dict)  # 任务ID, 进度数据
    checkpoint_created = pyqtSignal(str, str)  # 任务ID, 检查点ID

    def __init__(self, db_path: str = "data/factorweave_system.sqlite", parent=None):
        super().__init__(parent)
        self.db = ProgressDatabase(db_path)
        self.active_progress: Dict[str, TaskProgress] = {}
        self._mgr_lock = threading.RLock()

        # 自动保存定时器 - 延迟初始化
        self.auto_save_timer = None

        # 清理定时器 - 延迟初始化
        self.cleanup_timer = None

    def _ensure_timers(self):
        """确保定时器已初始化"""
        if self.auto_save_timer is None:
            from PyQt5.QtWidgets import QApplication
            if QApplication.instance() is None:
                logger.warning("QApplication未初始化，无法创建自动保存定时器")
                return
            self.auto_save_timer = QTimer()
            self.auto_save_timer.timeout.connect(self._auto_save_all)
            self.auto_save_timer.start(30000)  # 每30秒自动保存

        if self.cleanup_timer is None:
            from PyQt5.QtWidgets import QApplication
            if QApplication.instance() is None:
                logger.warning("QApplication未初始化，无法创建清理定时器")
                return
            self.cleanup_timer = QTimer()
            self.cleanup_timer.timeout.connect(self._cleanup_old_progress)
            self.cleanup_timer.start(24 * 60 * 60 * 1000)  # 每24小时清理一次

    @_mgr_locked
    def create_task_progress(self, task_id: str, task_name: str, task_type: str,
                             total_items: int = 0) -> TaskProgress:
        """创建任务进度"""
        try:
            _check_count(total_items, 'total_items')
            if not isinstance(task_id, str) or not task_id.strip():
                raise ValueError(f'task_id须非空字符串: {task_id!r}')
            now = datetime.now().isoformat()

            progress = TaskProgress(
                task_id=task_id,
                task_name=task_name,
                task_type=task_type,
                created_at=now,
                updated_at=now,
                status=ProgressStatus.PENDING,
                total_items=total_items,
                processed_items=0,
                failed_items=0,
                skipped_items=0,
                progress_percentage=0.0,
                current_phase="初始化",
                current_item=""
            )

            if task_id in self.active_progress or self.load_progress(task_id) is not None:
                raise ValueError(f"任务进度已存在,拒绝覆盖: {task_id}")
            self.active_progress[task_id] = progress
            if not self.save_progress(task_id):
                del self.active_progress[task_id]
                raise IOError("任务进度保存失败,未创建")
            logger.info(f"创建任务进度: {task_id}")
            return __import__('copy').deepcopy(progress)

        except Exception as e:
            logger.error(f"创建任务进度失败: {e}")
            raise

    @_mgr_locked
    def update_progress(self, task_id: str, processed_items: int = None,
                        failed_items: int = None, current_phase: str = None,
                        current_item: str = None, metadata: dict = None) -> bool:
        """更新任务进度"""
        try:
            if task_id not in self.active_progress:
                logger.warning(f"任务进度不存在: {task_id}")
                return False

            progress = self.active_progress[task_id]
            if progress.status in (ProgressStatus.COMPLETED,ProgressStatus.FAILED,ProgressStatus.CANCELLED):
                return False
            for _v in (processed_items,failed_items):
                if _v is not None and (isinstance(_v,bool) or not isinstance(_v,int) or _v<0 or (progress.total_items>0 and _v>progress.total_items)):
                    return False
            _new_processed = processed_items if processed_items is not None else progress.processed_items
            _new_failed = failed_items if failed_items is not None else progress.failed_items
            if _new_processed + _new_failed + progress.skipped_items > progress.total_items:
                return False  # 计数和超total不污染内存态
            if metadata is not None:
                _check_json_dict({**progress.metadata, **metadata}, 'metadata')
            progress.updated_at = datetime.now().isoformat()

            if processed_items is not None:
                progress.processed_items = processed_items

            if failed_items is not None:
                progress.failed_items = failed_items

            if current_phase is not None:
                progress.current_phase = current_phase

            if current_item is not None:
                progress.current_item = current_item

            if metadata is not None:
                progress.metadata.update(metadata)

            # 计算进度百分比
            if progress.total_items > 0:
                progress.progress_percentage = (progress.processed_items / progress.total_items) * 100

            self._estimate_remaining_time(progress)
            return self.save_progress(task_id)

        except Exception as e:
            logger.error(f"更新任务进度失败: {e}")
            return False

    def create_checkpoint(self, task_id: str, data_snapshot: dict = None) -> Optional[str]:
        """创建进度检查点"""
        try:
            if task_id not in self.active_progress:
                return None

            progress = self.active_progress[task_id]
            import uuid as _uuid; checkpoint_id = f"{task_id}_cp_{int(datetime.now().timestamp())}_{_uuid.uuid4().hex[:8]}"

            checkpoint = ProgressCheckpoint(
                checkpoint_id=checkpoint_id,
                task_id=task_id,
                timestamp=datetime.now().isoformat(),
                progress_percentage=progress.progress_percentage,
                current_item=progress.current_item,
                processed_count=progress.processed_items,
                total_count=progress.total_items,
                data_snapshot=__import__('copy').deepcopy(data_snapshot or {}),
                status=progress.status
            )

            progress.checkpoints.append(checkpoint)

            # 限制检查点数量
            if len(progress.checkpoints) > 50:
                progress.checkpoints = progress.checkpoints[-50:]

            if not self.save_progress(task_id):
                progress.checkpoints.remove(checkpoint); return None
            self.checkpoint_created.emit(task_id, checkpoint_id)
            logger.info(f"创建检查点: {checkpoint_id}")

            return checkpoint_id

        except Exception as e:
            logger.error(f"创建检查点失败: {e}")
            return None

    def restore_from_checkpoint(self, task_id: str, checkpoint_id: str = None) -> Optional[dict]:
        """从检查点恢复"""
        try:
            progress = self.load_progress(task_id)
            if not progress:
                return None
            if progress.status in (ProgressStatus.COMPLETED, ProgressStatus.FAILED, ProgressStatus.CANCELLED):
                logger.warning(f"终态任务不可恢复为暂停: {task_id} {progress.status}")
                return None

            if checkpoint_id:
                # 恢复到指定检查点
                checkpoint = None
                for cp in progress.checkpoints:
                    if cp.checkpoint_id == checkpoint_id:
                        checkpoint = cp
                        break

                if not checkpoint:
                    logger.warning(f"检查点不存在: {checkpoint_id}")
                    return None
            else:
                # 恢复到最新检查点
                if not progress.checkpoints:
                    logger.warning(f"没有可用的检查点: {task_id}")
                    return None

                checkpoint = progress.checkpoints[-1]

            # 恢复进度状态
            progress.processed_items = checkpoint.processed_count
            progress.current_item = checkpoint.current_item
            progress.progress_percentage = checkpoint.progress_percentage
            progress.status = ProgressStatus.PAUSED  # 恢复后设为暂停状态
            progress.updated_at = datetime.now().isoformat()

            self.active_progress[task_id] = progress
            if not self.save_progress(task_id):
                logger.warning(f"恢复状态保存失败: {task_id}")
                return None
            logger.info(f"从检查点恢复任务: {task_id} -> {checkpoint.checkpoint_id}")

            return {
                'task_progress': progress.to_dict(),
                'checkpoint_data': __import__('copy').deepcopy(checkpoint.data_snapshot)
            }

        except Exception as e:
            logger.error(f"从检查点恢复失败: {e}")
            return None

    @_mgr_locked
    def save_progress(self, task_id: str) -> bool:
        """保存任务进度"""
        try:
            # 确保定时器已初始化
            self._ensure_timers()

            if task_id not in self.active_progress:
                return False

            progress = self.active_progress[task_id]
            success = self.db.save_progress(progress)

            if success:
                self.progress_saved.emit(task_id)

            return success

        except Exception as e:
            logger.error(f"保存任务进度失败: {e}")
            return False

    @_mgr_locked
    def load_progress(self, task_id: str) -> Optional[TaskProgress]:
        """加载任务进度"""
        try:
            progress = self.db.load_progress(task_id)
            _cur = self.active_progress.get(task_id)
            _term = (ProgressStatus.COMPLETED,ProgressStatus.FAILED,ProgressStatus.CANCELLED)
            if _cur is not None and (_cur.status in _term or progress is None
                    or str(getattr(_cur,'updated_at','')) >= str(getattr(progress,'updated_at',''))):
                return __import__('copy').deepcopy(_cur)
            if progress:
                self.active_progress[task_id] = progress
                self.progress_loaded.emit(task_id, progress.to_dict())
                return __import__('copy').deepcopy(progress)
            return None

        except Exception as e:
            logger.error(f"加载任务进度失败: {e}")
            return None

    @_mgr_locked
    def complete_task(self, task_id: str, success: bool = False) -> bool:
        """完成任务"""
        try:
            if task_id not in self.active_progress:
                return False

            progress = self.active_progress[task_id]
            from core.bool_parsing import strict_bool as _sb; success = _sb(success)
            if success and not getattr(progress,'total_items',0):
                logger.error(f"complete_task拒绝: total=0不得COMPLETED假完成 {task_id}"); success=False
            if success and (getattr(progress, 'failed_items', 0) or
                            (getattr(progress, 'total_items', 0) and
                             getattr(progress, 'processed_items', 0) < progress.total_items)):
                logger.error(f"complete_task拒绝: 有失败/未处理项不得COMPLETED {task_id}")
                success = False
            if progress.status in (ProgressStatus.COMPLETED, ProgressStatus.FAILED,
                                   ProgressStatus.CANCELLED):
                return False  # 终态不可覆盖
            import copy as _copy
            _snap = _copy.deepcopy(progress)
            progress.status = ProgressStatus.COMPLETED if success else ProgressStatus.FAILED
            progress.updated_at = datetime.now().isoformat()
            if success:
                progress.progress_percentage = 100.0
                progress.current_phase = "已完成"
            else:
                progress.current_phase = "执行失败"
            if not self.save_progress(task_id):
                # 迭代71: 终态落盘失败回滚,防重启列为可恢复
                self.active_progress[task_id] = _snap
                logger.error(f"完成终态落盘失败已回滚: {task_id}")
                return False
            return True

        except Exception as e:
            logger.error(f"完成任务失败: {e}")
            return False

    @_mgr_locked
    def cancel_task(self, task_id: str) -> bool:
        """取消任务"""
        try:
            if task_id not in self.active_progress:
                return False

            progress = self.active_progress[task_id]
            if progress.status in (ProgressStatus.COMPLETED, ProgressStatus.FAILED,
                                   ProgressStatus.CANCELLED):
                return False  # 终态不可覆盖
            import copy as _copy
            _snap = _copy.deepcopy(progress)
            progress.status = ProgressStatus.CANCELLED
            progress.updated_at = datetime.now().isoformat()
            progress.current_phase = "已取消"
            if not self.save_progress(task_id):
                self.active_progress[task_id] = _snap
                logger.error(f"取消终态落盘失败已回滚: {task_id}")
                return False
            return True

        except Exception as e:
            logger.error(f"取消任务失败: {e}")
            return False

    def get_resumable_tasks(self) -> List[dict]:
        """获取可恢复的任务"""
        try:
            all_progress = self.db.get_all_progress()
            resumable = []

            for progress in all_progress:
                if progress.status in [ProgressStatus.PAUSED, ProgressStatus.RUNNING]:
                    if progress.checkpoints:  # 有检查点才能恢复
                        resumable.append(progress.to_dict())

            return resumable

        except Exception as e:
            logger.error(f"获取可恢复任务失败: {e}")
            return []

    def _estimate_remaining_time(self, progress: TaskProgress):
        """估算剩余时间"""
        try:
            if progress.processed_items <= 0 or progress.total_items <= 0:
                return

            # 计算处理速度（基于最近的检查点）
            if len(progress.checkpoints) >= 2:
                recent_checkpoints = progress.checkpoints[-2:]

                time1 = datetime.fromisoformat(recent_checkpoints[0].timestamp)
                time2 = datetime.fromisoformat(recent_checkpoints[1].timestamp)

                time_diff = (time2 - time1).total_seconds()
                items_diff = recent_checkpoints[1].processed_count - recent_checkpoints[0].processed_count

                if time_diff > 0 and items_diff > 0:
                    items_per_second = items_diff / time_diff
                    remaining_items = progress.total_items - progress.processed_items
                    progress.estimated_remaining_time = remaining_items / items_per_second

        except Exception as e:
            logger.error(f"估算剩余时间失败: {e}")

    def _auto_save_all(self):
        """自动保存所有活跃进度"""
        try:
            for task_id in list(self.active_progress.keys()):
                self.save_progress(task_id)
        except Exception as e:
            logger.error(f"自动保存失败: {e}")

    def _cleanup_old_progress(self):
        """清理旧的进度记录"""
        try:
            self.db.cleanup_old_progress()
        except Exception as e:
            logger.error(f"清理旧进度记录失败: {e}")

# 全局服务实例
_progress_persistence_manager = None

def get_progress_persistence_manager() -> ProgressPersistenceManager:
    """获取进度持久化管理器实例"""
    global _progress_persistence_manager
    if _progress_persistence_manager is None:
        _progress_persistence_manager = ProgressPersistenceManager()
    return _progress_persistence_manager
