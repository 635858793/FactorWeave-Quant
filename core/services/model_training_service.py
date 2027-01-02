"""
模型训练服务

提供完整的模型训练管理功能，包括：
- 训练任务创建、执行、监控
- 模型评估
- 模型版本管理（完整功能）
"""

from dataclasses import dataclass
from loguru import logger
from typing import Dict, List, Optional, Any, Tuple
from datetime import datetime
from pathlib import Path
import json
import math
import pickle
from utils.safe_pickle import safe_loads
import shutil
import threading
from enum import Enum

from .base_service import BaseService
from ..containers import ServiceContainer, get_service_container
from ..events import EventBus, get_event_bus
from utils.imports import get_sklearn, np, pd, safe_import, sklearn_metrics
from core.bool_parsing import strict_bool as _strict_bool


def _cancel_requested(task) -> bool:
    """cancel_requested严格解析:'false'字符串不得触发停止,缺失/歧义默认False。"""
    if not isinstance(task, dict):
        return False
    _v = task.get('cancel_requested', False)
    _r = _strict_bool(_v, default=False)
    task['cancel_requested'] = _r  # 加载/读取时规范化回写
    return _r



def _mt_parse_time(v, name, *, required=False):
    """时间回读校验:可解析/不未来;required缺失拒绝。返回原值(字符串保留)。"""
    if v is None or (isinstance(v, str) and not v.strip()):
        if required:
            raise ValueError(f'{name}缺失拒绝')
        return None
    _dt = v
    if isinstance(v, str):
        try:
            _dt = datetime.fromisoformat(v.replace('Z', '+00:00'))
        except ValueError as _e:
            raise ValueError(f'{name}时间非法: {v!r}') from _e
    if not isinstance(_dt, datetime):
        raise ValueError(f'{name}须datetime/ISO字符串: {v!r}')
    from datetime import timezone as _tz
    _now = datetime.now(_tz.utc) if _dt.tzinfo else datetime.now()
    _vv = _dt.astimezone(_tz.utc) if _dt.tzinfo else _dt
    if (_vv - _now).total_seconds() > 300:
        raise ValueError(f'{name}不得为未来: {v!r}')
    return _dt

def _mt_strict_dict(v, name, *, allow_empty=False):
    from core.strict_json import strict_json_loads as _sj, reject_nonfinite_values as _rnf
    if v is None or (isinstance(v, str) and not v.strip()):
        if allow_empty:
            return {}
        raise ValueError(f'{name}缺失/空JSON拒绝')
    _out = _sj(v) if isinstance(v, str) else v
    if not isinstance(_out, dict):
        raise ValueError(f'{name}须dict: {type(_out).__name__}')
    _rnf(_out)
    return __import__('copy').deepcopy(_out)

def _mt_nonempty_str(v, name):
    if not isinstance(v, str) or not v.strip():
        raise ValueError(f'{name}须非空字符串: {v!r}')
    return v

def _validate_time_aliases(df):
    """训练 K 线时间别名全互核(iter222B):返回规范 DatetimeIndex 或 None。

    此前 _convert_to_dataframe 只取首个时间列排序,其余别名列
    未来/冲突/重复被忽略,trade_date 甚至不在候选内。无时间列返 None
    (由调用方决定),有则全列+DatetimeIndex 互核/未来/重复门。
    """
    if pd is None or df is None or len(df) == 0:
        return None
    _axes = []
    if isinstance(df.index, pd.DatetimeIndex):
        _axes.append(('index', df.index))
    for _c in ('datetime', 'date', 'time', 'timestamp', 'trade_date'):
        if _c in df.columns:
            _parsed = pd.to_datetime(df[_c], errors='coerce')
            if _parsed.isna().any():
                raise ValueError(f'训练数据时间列{_c}含不可解析/NaT')
            try:
                _axes.append((_c, pd.DatetimeIndex(_parsed)))
            except Exception as _e:
                raise ValueError(f'训练数据时间列{_c}时区混杂') from _e
    if not _axes:
        return None
    from core.future_gate import axis_has_future as _ahf_mt
    for _name, _times in _axes:
        if _times.isna().any():
            raise ValueError(f'训练数据时间{_name}含NaT')
        if _ahf_mt(_times):
            raise ValueError(f'训练数据时间{_name}含未来bar拒绝训练')
        if _times.duplicated().any():
            raise ValueError(f'训练数据时间{_name}重复拒绝训练')
    for _i in range(len(_axes)):
        for _j in range(_i + 1, len(_axes)):
            _a, _b = _axes[_i][1], _axes[_j][1]
            if len(_a) != len(_b) or (_a.tz is None) != (_b.tz is None):
                raise ValueError('训练数据时间别名长度/时区冲突')
            _an = _a.tz_convert('UTC').tz_localize(None) if _a.tz is not None else _a
            _bn = _b.tz_convert('UTC').tz_localize(None) if _b.tz is not None else _b
            if (_an.normalize() != _bn.normalize()).any():
                raise ValueError(
                    f'训练数据时间别名冲突:{_axes[_i][0]}vs{_axes[_j][0]}')
            _a_day = bool((_an == _an.normalize()).all()) if len(_an) else True
            _b_day = bool((_bn == _bn.normalize()).all()) if len(_bn) else True
            if not _a_day and not _b_day and bool(
                    (abs((_an - _bn).total_seconds()) > 1).any()):
                raise ValueError(
                    f'训练数据时间别名冲突:{_axes[_i][0]}vs{_axes[_j][0]}')
    return _axes[0][1]


def _validate_training_metadata(md):
    if not isinstance(md, dict):
        raise ValueError('training_metadata须dict')
    from core.strict_json import reject_nonfinite_values as _rnf
    _rnf(md)
    _vh = md.get('val_history', [])
    if isinstance(_vh, (str, bytes, dict)) or not isinstance(_vh, (list, tuple)):
        raise ValueError('val_history须list')
    for _x in _vh:
        _v = _x.get('val_loss', _x.get('loss')) if isinstance(_x, dict) else _x
        if _v is not None and (isinstance(_v, bool)
                               or not isinstance(_v, (int, float))
                               or not math.isfinite(_v)):
            raise ValueError(f'val_history含非有限值: {_x!r}')
    _bvl = md.get('best_val_loss')
    if _bvl is not None and (isinstance(_bvl, bool)
                             or not isinstance(_bvl, (int, float))
                             or not math.isfinite(_bvl)):
        raise ValueError(f'best_val_loss须有限或None: {_bvl!r}')
    _be = md.get('best_epoch')
    if _be is not None and (isinstance(_be, bool) or not isinstance(_be, int) or _be < 0):
        raise ValueError(f'best_epoch须非负整数或None: {_be!r}')
    return __import__('copy').deepcopy(md)

class TrainingTaskStatus(Enum):
    """训练任务状态"""
    PENDING = "pending"          # 待启动
    PREPARING = "preparing"      # 准备中
    TRAINING = "training"        # 训练中
    EVALUATING = "evaluating"    # 评估中
    COMPLETED = "completed"      # 已完成
    PAUSED = "paused"            # 已暂停
    FAILED = "failed"            # 已失败
    CANCELLED = "cancelled"       # 已取消


@dataclass
class IncrementalTrainingModel:
    """
    统一的增量训练模型封装，负责管理预处理器与基础估计器。
    """

    model_type: str
    estimator: Any
    is_classifier: bool
    is_incremental: bool
    classes: Optional[Any] = None
    imputer: Optional[Any] = None
    scaler: Optional[Any] = None
    trained_epochs: int = 0
    imputer_fitted: bool = False
    scaler_fitted: bool = False

    def __init__(self, model_type: str, estimator: Any, is_classifier: bool,
                 classes: Optional[Any] = None, imputer: Optional[Any] = None,
                 scaler: Optional[Any] = None, is_incremental: bool = True):
        """初始化模型封装器"""
        self.model_type = model_type
        self.estimator = estimator
        self.is_classifier = is_classifier
        self.is_incremental = is_incremental
        self.classes = classes
        self.imputer = imputer
        self.scaler = scaler
        self.trained_epochs = 0
        self.imputer_fitted = False
        self.scaler_fitted = False

    def _ensure_numpy(self, data: Any, dtype: Any = None) -> Any:
        if np is None:
            raise RuntimeError("NumPy不可用，无法执行模型训练")
        if data is None:
            raise ValueError("训练数据为空")
        array = np.asarray(data, dtype=dtype)
        if array.ndim == 1:
            array = array.reshape(-1, 1)
        return array

    def _prepare_features(self, features: Any, train_mode: bool = True) -> Any:
        X = self._ensure_numpy(features, dtype=np.float32)

        if self.imputer:
            if not self.imputer_fitted:
                if train_mode:
                    self.imputer.fit(X)
                    self.imputer_fitted = True
                else:
                    raise RuntimeError("Imputer尚未拟合，无法进行推理")
            X = self.imputer.transform(X)

        if self.scaler:
            if not self.scaler_fitted:
                if train_mode:
                    if self.is_incremental:
                        self.scaler.partial_fit(X)
                    else:
                        self.scaler.fit(X)
                    self.scaler_fitted = True
                else:
                    raise RuntimeError("Scaler尚未拟合，无法进行推理")
            elif train_mode:
                if self.is_incremental:
                    self.scaler.partial_fit(X)

            X = self.scaler.transform(X)

        return X

    def _prepare_targets(self, targets: Any) -> Any:
        target_dtype = np.int32 if self.is_classifier else np.float32
        y = self._ensure_numpy(targets, dtype=target_dtype).ravel()
        return y

    def fit(self, features: Any, targets: Any) -> float:
        """
        执行一次性完整训练（非增量），并返回该批次的损失指标。
        适用于不支持增量学习的模型（如RandomForest, XGBoost, LightGBM等）。
        """
        X = self._prepare_features(features, train_mode=True)
        y = self._prepare_targets(targets)

        if self.is_classifier:
            classes = self.classes
            if classes is None:
                classes = np.unique(y)
            self.estimator.fit(X, y)
        else:
            self.estimator.fit(X, y)

        self.trained_epochs += 1

        predictions = self.estimator.predict(X)
        if self.is_classifier:
            accuracy = float((predictions == y).mean())
            return max(0.0, 1.0 - accuracy)

        mse = float(np.mean((predictions - y) ** 2))
        return mse

    def partial_fit(self, features: Any, targets: Any) -> float:
        """
        对单个epoch执行训练，根据is_incremental选择增量或一次性训练方式。
        """
        if not self.is_incremental:
            return self.fit(features, targets)

        X = self._prepare_features(features, train_mode=True)
        y = self._prepare_targets(targets)

        if self.is_classifier:
            classes = self.classes
            if classes is None:
                classes = np.unique(y)

            if self.trained_epochs == 0:
                self.estimator.partial_fit(X, y, classes=classes)
            else:
                self.estimator.partial_fit(X, y)
        else:
            self.estimator.partial_fit(X, y)

        self.trained_epochs += 1

        predictions = self.estimator.predict(X)
        if self.is_classifier:
            accuracy = float((predictions == y).mean())
            return max(0.0, 1.0 - accuracy)

        mse = float(np.mean((predictions - y) ** 2))
        return mse

    def transform_features(self, features: Any) -> Any:
        """对推理阶段的特征进行转换（不再更新统计量）"""
        return self._prepare_features(features, train_mode=False)

    def predict(self, features: Any) -> Any:
        """使用训练好的模型进行预测"""
        X = self.transform_features(features)
        return self.estimator.predict(X)

    def predict_proba(self, features: Any) -> Optional[Any]:
        if not self.is_classifier:
            return None
        X = self.transform_features(features)
        if hasattr(self.estimator, "predict_proba"):
            return self.estimator.predict_proba(X)
        return None


class ModelTrainingService(BaseService):
    """模型训练服务"""

    @staticmethod
    def _safe_name(value, field="name") -> str:
        """task_id/model_type白名单:防路径穿越写任意.json/.pkl。"""
        import re as _re
        text = str(value) if value is not None else ""
        if not _re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", text) or ".." in text:
            raise ValueError(f"{field}非法(防路径穿越): {value!r}")
        return text

    @staticmethod
    def _inside(base: Path, target: Path) -> Path:
        base_r = Path(base).resolve()
        target_r = Path(target).resolve()
        if target_r != base_r and base_r not in target_r.parents:
            raise ValueError(f"路径逃逸存储目录: {target}")
        return target_r

    def __init__(self, service_container: Optional[ServiceContainer] = None,
                 event_bus: Optional[EventBus] = None):
        """
        初始化模型训练服务

        Args:
            service_container: 服务容器
            event_bus: 事件总线
        """
        super().__init__(event_bus)
        self._service_container = service_container or get_service_container()

        # 训练任务管理
        self._training_tasks: Dict[str, Dict[str, Any]] = {}
        self._task_lock = threading.RLock()

        # 模型版本管理
        self._model_versions: Dict[str, Dict[str, Any]] = {}
        self._version_lock = threading.RLock()

        # 训练线程管理
        self._training_threads: Dict[str, Any] = {}
        self._thread_lock = threading.RLock()

        # 训练日志管理
        self._training_logs: List[Dict[str, Any]] = []
        self._training_lock = threading.RLock()

        # 数据库服务（延迟获取）
        self._database_service = None

        # 机器学习依赖缓存
        self._ml_dependencies: Optional[Dict[str, Any]] = None

        # 模型存储路径
        self._model_storage_path = Path("models/trained")
        self._checkpoint_storage_path = Path("models/checkpoints")
        self._model_storage_path.mkdir(parents=True, exist_ok=True)
        self._checkpoint_storage_path.mkdir(parents=True, exist_ok=True)

        # 训练元数据存储
        self._metadata_storage_path = Path("data/training_metadata")
        self._metadata_storage_path.mkdir(parents=True, exist_ok=True)

        logger.info("ModelTrainingService initialized")

    def _do_dispose(self) -> None:
        """释放训练资源 (R240-P0-B, 2026-08-02)

        Why: 容器注册服务 (bootstrap L731 register SINGLETON), 4 RLock (L211/215/219/223)
              + training_thread (L871-878) 永不释放 → 进程退出线程/引用泄漏
             (子智能体 B 交叉验证确认 P0)
        Fix: join 训练线程 + 清空任务/版本/日志 + 解除容器/数据库/ML 依赖引用
        TDD: tests/test_r240_p0_dispose_container.py
        """
        try:
            # 1. join 并清空训练线程 (daemon 线程, 短超时避免阻塞关闭)
            threads = getattr(self, '_training_threads', None)
            _alive=[]
            if threads:
                for task_id, thread in list(threads.items()):
                    if thread is not None and thread.is_alive():
                        thread.join(timeout=2.0)
                    if thread is not None and thread.is_alive(): _alive.append(task_id)
                    else: del threads[task_id]
            if _alive: raise RuntimeError(f"训练线程未真停保留引用: {_alive}")

            # 2. 清空训练任务/模型版本/训练日志
            for attr in ('_training_tasks', '_model_versions', '_training_logs'):
                target = getattr(self, attr, None)
                if target is not None:
                    target.clear()

            # 3. 解除引用
            self._service_container = None
            self._database_service = None
            self._ml_dependencies = None

            logger.info("ModelTrainingService resources disposed")

        except Exception as e:
            logger.warning(f"ModelTrainingService _do_dispose 失败: {e}")
            raise  # 释放失败上抛,基类不置终态可重试

    def _do_initialize(self) -> None:
        """执行具体的初始化逻辑"""
        try:
            logger.info("Initializing ModelTrainingService...")

            # 获取数据库服务（可选）
            try:
                from .database_service import DatabaseService
                if self._service_container.is_registered(DatabaseService):
                    self._database_service = self._service_container.resolve(DatabaseService)
                    logger.info("DatabaseService已注册并已获取")
                else:
                    logger.warning("DatabaseService未在容器中注册，将使用直接数据库连接")
            except Exception as e:
                logger.warning(f"无法获取DatabaseService: {e}，将使用直接数据库连接")

            # 初始化数据库表
            self._initialize_database_tables()

            # 加载现有任务和版本
            self._load_existing_tasks()
            self._load_existing_versions()

            logger.info("ModelTrainingService initialized successfully")

        except Exception as e:
            logger.error(f"ModelTrainingService初始化失败: {e}")
            raise

    def _initialize_database_tables(self) -> None:
        """初始化数据库表结构"""
        try:
            if self._database_service:
                # 表已由DatabaseService统一创建，无需重复创建
                logger.info("模型训练相关表已由DatabaseService统一管理")
            else:
                logger.warning("DatabaseService不可用，但表结构应在初始化时已创建")

            logger.info("数据库表初始化完成")
        except Exception as e:
            logger.error(f"数据库表初始化失败: {e}")
            raise

    def _load_existing_tasks(self) -> None:
        """加载训练任务:strict JSON+状态/进度/时间一致性,坏行隔离,
        LIMIT 1001探截断标truncated/degraded不静默截断。"""
        self._training_tasks_truncated = False
        self._training_tasks_dropped = 0
        self._training_tasks_degraded = False
        try:
            if self._database_service:
                with self._database_service.get_connection("strategy_sqlite") as conn:
                    cursor = conn.cursor()
                    cursor.execute("SELECT * FROM training_tasks ORDER BY created_at DESC LIMIT 1001")
                    rows = cursor.fetchall()
                    self._training_tasks_truncated = len(rows) > 1000
                    self._training_tasks_degraded = self._training_tasks_truncated
                    rows = rows[:1000]
                    _statuses = {e.value for e in TrainingTaskStatus}
                    for row in rows:
                        try:
                            if len(row) < 12:
                                raise ValueError(f'训练任务行列数不足: {len(row)}')
                            task_id = _mt_nonempty_str(row[0], 'task_id')
                            if task_id in self._training_tasks:
                                raise ValueError(f'训练任务重复id: {task_id}')
                            _status = row[4]
                            if not isinstance(_status, str) \
                                    or _status.strip().lower() not in _statuses:
                                raise ValueError(f'训练任务status非法: {_status!r}')
                            _status = _status.strip().lower()
                            _progress = 0.0 if row[6] is None else row[6]
                            if isinstance(_progress, bool) \
                                    or not isinstance(_progress, (int, float)) \
                                    or not math.isfinite(_progress) \
                                    or not (0.0 <= _progress <= 100.0):
                                raise ValueError(f'训练任务progress须有限[0,100]: {row[6]!r}')
                            if row[2] is not None and not isinstance(row[2], str):
                                raise ValueError('task_description须字符串')
                            if row[7] is not None and not isinstance(row[7], str):
                                raise ValueError('error_message须字符串')
                            _created = _mt_parse_time(row[8], 'created_at', required=True)
                            _updated = _mt_parse_time(row[9], 'updated_at', required=True)
                            _started = _mt_parse_time(row[10], 'started_at')
                            _completed = _mt_parse_time(row[11], 'completed_at')
                            def _cmp(a, b):
                                return (a.tzinfo is None) == (b.tzinfo is None)
                            if not _cmp(_created, _updated) or _updated < _created:
                                raise ValueError('训练任务updated_at早于created_at/时区不一致')
                            if _started is not None and (not _cmp(_created, _started)
                                                         or _started < _created):
                                raise ValueError('训练任务started_at早于created_at')
                            if _completed is not None and _started is not None \
                                    and (not _cmp(_started, _completed)
                                         or _completed < _started):
                                raise ValueError('训练任务completed_at早于started_at')
                            if _status in ('pending', 'preparing') and _completed is not None:
                                raise ValueError(f'{_status}不得带completed_at')
                            if _status in ('training', 'evaluating', 'paused'):
                                if _started is None or _completed is not None:
                                    raise ValueError(f'{_status}须started_at且无completed_at')
                            if _status in ('completed', 'failed', 'cancelled') \
                                    and _completed is None:
                                raise ValueError(f'{_status}须completed_at')
                            self._training_tasks[task_id] = {
                                'task_id': task_id,
                                'task_name': _mt_nonempty_str(row[1], 'task_name'),
                                'task_description': row[2],
                                'model_type': _mt_nonempty_str(row[3], 'model_type'),
                                'status': _status,
                                'config': _mt_strict_dict(row[5], 'config'),
                                'progress': float(_progress),
                                'error_message': row[7],
                                'created_at': row[8],
                                'updated_at': row[9],
                                'started_at': row[10],
                                'completed_at': row[11],
                                'cancel_requested': False,
                                'training_metadata': self._load_training_metadata(task_id)
                            }
                        except Exception as _e:
                            self._training_tasks_dropped += 1
                            self._training_tasks_degraded = True
                            logger.warning(f"训练任务坏行隔离: {_e}")
            logger.info(f"加载了 {len(self._training_tasks)} 个现有训练任务")
        except Exception as e:
            logger.error(f"加载现有训练任务失败: {e}")
            raise

    def _get_metadata_file(self, task_id: str) -> Path:
        name = self._safe_name(task_id, "task_id")
        return self._inside(self._metadata_storage_path,
                            Path(self._metadata_storage_path) / f"{name}.json")

    def _persist_training_metadata(self, task_id: str, metadata: Dict[str, Any]) -> bool:
        try:
            metadata_path = self._get_metadata_file(task_id)
            metadata_path.parent.mkdir(parents=True, exist_ok=True)
            _tmp = metadata_path.with_name(metadata_path.name+f'.{__import__("os").getpid()}.{__import__("uuid").uuid4().hex}.tmp')
            with open(_tmp, 'w', encoding='utf-8') as f:
                json.dump(_validate_training_metadata(metadata), f, ensure_ascii=False, indent=2, allow_nan=False)
            _tmp.replace(metadata_path)
            return True
        except Exception as e:
            logger.warning(f"保存训练元数据失败({task_id}): {e}")
            return False

    def _load_training_metadata(self, task_id: str) -> Dict[str, Any]:
        try:
            metadata_path = self._get_metadata_file(task_id)
            if metadata_path.exists():
                from core.strict_json import strict_json_load_file as _sjf221
                return _validate_training_metadata(
                    _sjf221(metadata_path, 1024 * 1024))
        except Exception as e:
            logger.warning(f"加载训练元数据失败({task_id}): {e}")
            return {'val_history': [], 'best_val_loss': None, 'best_epoch': None,
                    'metadata_load_error': str(e)}
        return {'val_history': [], 'best_val_loss': None, 'best_epoch': None}

    def _load_existing_versions(self) -> None:
        """加载模型版本:strict JSON+身份/is_current一致性,坏行隔离,
        LIMIT 1001探截断标truncated/degraded。"""
        self._model_versions_truncated = False
        self._model_versions_dropped = 0
        self._model_versions_degraded = False
        try:
            if self._database_service:
                with self._database_service.get_connection("strategy_sqlite") as conn:
                    cursor = conn.cursor()
                    cursor.execute("SELECT * FROM model_versions ORDER BY created_at DESC LIMIT 1001")
                    rows = cursor.fetchall()
                    self._model_versions_truncated = len(rows) > 1000
                    self._model_versions_degraded = self._model_versions_truncated
                    rows = rows[:1000]
                    from core.bool_parsing import is_valid_bool_value as _ivb, strict_bool as _sb
                    _seen_numbers = set()
                    _current_by_type = set()
                    for row in rows:
                        try:
                            if len(row) < 11:
                                raise ValueError(f'模型版本行列数不足: {len(row)}')
                            version_id = _mt_nonempty_str(row[0], 'version_id')
                            if version_id in self._model_versions:
                                raise ValueError(f'模型版本重复id: {version_id}')
                            _number = _mt_nonempty_str(row[1], 'version_number')
                            if _number in _seen_numbers:
                                raise ValueError(f'模型版本重复version_number: {_number}')
                            _model_type = _mt_nonempty_str(row[2], 'model_type')
                            if row[4] is not None:
                                _mt_nonempty_str(row[4], 'training_task_id')
                            if not _ivb(row[7]):
                                raise ValueError(f'is_current须布尔: {row[7]!r}')
                            _is_current = _sb(row[7])
                            _mt_parse_time(row[8], 'created_at', required=True)
                            for _idx, _name in ((9, 'created_by'), (10, 'description')):
                                if row[_idx] is not None and not isinstance(row[_idx], str):
                                    raise ValueError(f'{_name}须字符串')
                            _metrics = _mt_strict_dict(row[5], 'performance_metrics',
                                                       allow_empty=True)
                            _config = _mt_strict_dict(row[6], 'config', allow_empty=True)
                            if _is_current and _model_type in _current_by_type:
                                # 同model_type多个current矛盾:后续降非current标degraded
                                _is_current = False
                                self._model_versions_degraded = True
                                logger.warning(f"模型版本多current降级: {_model_type}/{version_id}")
                            elif _is_current:
                                _current_by_type.add(_model_type)
                            _seen_numbers.add(_number)
                            _training_meta = _metrics.get('training_metadata')
                            if _training_meta is not None:
                                _training_meta = _validate_training_metadata(_training_meta)
                            elif _metrics.get('validation_curve'):
                                _training_meta = _validate_training_metadata(
                                    {'val_history': _metrics['validation_curve']})
                            else:
                                _training_meta = {}
                            self._model_versions[version_id] = {
                                'version_id': version_id,
                                'version_number': _number,
                                'model_type': _model_type,
                                'model_file_path': _mt_nonempty_str(row[3], 'model_file_path'),
                                'training_task_id': row[4],
                                'performance_metrics': _metrics,
                                'config': _config,
                                'is_current': _is_current,
                                'created_at': row[8],
                                'created_by': row[9],
                                'description': row[10],
                                'training_metadata': _training_meta,
                            }
                        except Exception as _e:
                            self._model_versions_dropped += 1
                            self._model_versions_degraded = True
                            logger.warning(f"模型版本坏行隔离: {_e}")
            logger.info(f"加载了 {len(self._model_versions)} 个现有模型版本")
        except Exception as e:
            logger.error(f"加载现有模型版本失败: {e}")
            raise

    def create_training_task(self, task_name: str, model_type: str,
                             config: Dict[str, Any],
                             task_description: str = "") -> str:
        """
        创建训练任务

        Args:
            task_name: 任务名称
            model_type: 模型类型
            config: 训练配置
            task_description: 任务描述

        Returns:
            任务ID
        """
        try:
            import uuid, copy as _copy
            self._safe_name(model_type, "model_type")
            task_id = str(uuid.uuid4())
            task_data = {
                'task_id': task_id,
                'task_name': task_name,
                'task_description': task_description,
                'model_type': model_type,
                'status': TrainingTaskStatus.PENDING.value,
                'config': _copy.deepcopy(config) if isinstance(config, dict) else config,
                'progress': 0.0,
                'error_message': None,
                'created_at': datetime.now().isoformat(),
                'updated_at': datetime.now().isoformat(),
                'started_at': None,
                'completed_at': None,
                'cancel_requested': False,
                'training_metadata': self._load_training_metadata(task_id)
            }

            with self._task_lock:
                self._training_tasks[task_id] = task_data

            try:
                self._save_task_to_database(task_data)
            except Exception:
                with self._task_lock:
                    self._training_tasks.pop(task_id, None)
                raise

            # 发布事件
            self._event_bus.publish("training.task.created", task_id=task_id, task_name=task_name)

            logger.info(f"创建训练任务成功: {task_id} - {task_name}")
            return task_id

        except Exception as e:
            logger.error(f"创建训练任务失败: {e}")
            raise

    def _save_task_to_database(self, task_data: Dict[str, Any]) -> None:
        """保存任务到数据库;无DB标persisted=False明示降级"""
        try:
            if not self._database_service:
                task_data['persisted'] = False
                logger.warning('数据库服务未初始化,训练任务仅内存未落盘')
                return
            if self._database_service:
                with self._database_service.get_connection("strategy_sqlite") as conn:
                    cursor = conn.cursor()
                    cursor.execute("""
                        INSERT OR REPLACE INTO training_tasks 
                        (task_id, task_name, task_description, model_type, status, 
                         config_json, progress, error_message, created_at, updated_at,
                         started_at, completed_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        task_data['task_id'],
                        task_data['task_name'],
                        task_data['task_description'],
                        task_data['model_type'],
                        task_data['status'],
                        json.dumps(task_data['config'], allow_nan=False),
                        task_data['progress'],
                        task_data['error_message'],
                        task_data['created_at'],
                        task_data['updated_at'],
                        task_data['started_at'],
                        task_data['completed_at']
                    ))
                    conn.commit()
        except Exception as e:
            logger.error(f"保存任务到数据库失败: {e}")
            raise

    def get_training_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        """
        获取训练任务信息

        Args:
            task_id: 任务ID

        Returns:
            任务信息字典，如果不存在返回None
        """
        with self._task_lock:
            import copy as _c; _t=self._training_tasks.get(task_id); return _c.deepcopy(_t) if _t is not None else None

    def get_all_tasks(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        获取所有训练任务

        Args:
            status: 可选的状态筛选

        Returns:
            任务列表
        """
        with self._task_lock:
            import copy as _c
            tasks = _c.deepcopy(list(self._training_tasks.values()))
            if status:
                tasks = [t for t in tasks if t['status'] == status]
            return tasks

    def update_task_status(self, task_id: str, status: TrainingTaskStatus,
                           progress: Optional[float] = None,
                           error_message: Optional[str] = None) -> None:
        """
        更新任务状态

        Args:
            task_id: 任务ID
            status: 新状态
            progress: 进度（0-100）
            error_message: 错误信息
        """
        try:
            with self._task_lock:
                if task_id not in self._training_tasks:
                    raise ValueError(f"任务不存在: {task_id}")

                task = self._training_tasks[task_id]
                _snapshot = dict(task)
                if not isinstance(status, TrainingTaskStatus):
                    raise ValueError(f"status非法: {status!r}")
                if progress is not None:
                    if isinstance(progress, bool) or not isinstance(progress, (int, float)) \
                            or not math.isfinite(float(progress)) or not (0 <= float(progress) <= 100):
                        raise ValueError(f"progress非法(须有限0-100): {progress!r}")
                    progress = float(progress)
                _terminal = {TrainingTaskStatus.COMPLETED.value, TrainingTaskStatus.FAILED.value, TrainingTaskStatus.CANCELLED.value}
                # DB 状态大小写规范化后判终态:COMPLETED 不得被改回 training
                _cur_status = str(getattr(task.get('status'), 'value',
                                          task.get('status')) or '').strip().lower()
                if _cur_status in _terminal:
                    logger.warning(f"终态不可覆盖(含同终态): {task_id} {task.get('status')} -> {status.value} 已拒绝")
                    return
                if _cancel_requested(task) and status != TrainingTaskStatus.CANCELLED:
                    # 取消请求优先: 进度/完成回写不得复活已请求取消的任务
                    status = TrainingTaskStatus.CANCELLED
                    progress = task.get('progress')
                task['status'] = status.value
                task['updated_at'] = datetime.now().isoformat()

                if progress is not None:
                    task['progress'] = progress

                if error_message:
                    task['error_message'] = error_message

                if status == TrainingTaskStatus.TRAINING and not task['started_at']:
                    task['started_at'] = datetime.now().isoformat()

                if status in [TrainingTaskStatus.COMPLETED, TrainingTaskStatus.FAILED, TrainingTaskStatus.CANCELLED]:
                    task['completed_at'] = datetime.now().isoformat()
                try:
                    self._save_task_to_database(__import__('copy').deepcopy(task))
                except Exception:
                    task.clear(); task.update(_snapshot)
                    raise

            # 发布事件
            self._event_bus.publish("training.task.status_changed",
                                    task_id=task_id,
                                    status=status.value,
                                    progress=progress)

            logger.debug(f"更新任务状态: {task_id} -> {status.value}")

        except Exception as e:
            logger.error(f"更新任务状态失败: {e}")
            raise

    def create_model_version(self, version_number: str, model_type: str,
                             model_file_path: str, training_task_id: Optional[str] = None,
                             performance_metrics: Optional[Dict[str, Any]] = None,
                             config: Optional[Dict[str, Any]] = None,
                             description: str = "",
                             training_metadata: Optional[Dict[str, Any]] = None) -> str:
        """
        创建模型版本

        Args:
            version_number: 版本号
            model_type: 模型类型
            model_file_path: 模型文件路径
            training_task_id: 关联的训练任务ID
            performance_metrics: 性能指标
            config: 模型配置
            description: 版本描述

        Returns:
            版本ID
        """
        try:
            import uuid, copy as _copy
            self._safe_name(model_type, "model_type")
            version_id = str(uuid.uuid4())
            metrics_payload = _copy.deepcopy(performance_metrics) if performance_metrics else {}
            _tm = _copy.deepcopy(training_metadata) if training_metadata else {}
            if _tm:
                metrics_payload.setdefault('training_metadata', _copy.deepcopy(_tm))
                metrics_payload.setdefault('validation_curve', _copy.deepcopy(_tm.get('val_history', [])))

            version_data = {
                'version_id': version_id,
                'version_number': version_number,
                'model_type': model_type,
                'model_file_path': str(model_file_path),
                'training_task_id': training_task_id,
                'performance_metrics': metrics_payload,
                'config': _copy.deepcopy(config) if config else {},
                'is_current': False,
                'created_at': datetime.now().isoformat(),
                'created_by': None,  # 可以后续添加用户信息
                'description': description,
                'training_metadata': _tm
            }

            with self._version_lock:
                # 检查版本号是否已存在
                for v in self._model_versions.values():
                    if v['version_number'] == version_number:
                        raise ValueError(f"版本号已存在: {version_number}")

                self._model_versions[version_id] = version_data

            try:
                self._save_version_to_database(version_data)
            except Exception:
                with self._version_lock:
                    self._model_versions.pop(version_id, None)
                raise

            # 发布事件
            self._event_bus.publish("model.version.created",
                                    version_id=version_id,
                                    version_number=version_number)

            logger.info(f"创建模型版本成功: {version_id} - {version_number}")
            return version_id

        except Exception as e:
            logger.error(f"创建模型版本失败: {e}")
            raise

    def _save_version_to_database(self, version_data: Dict[str, Any]) -> None:
        """保存版本到数据库;无DB标persisted=False"""
        try:
            if not self._database_service:
                version_data['persisted'] = False
                logger.warning('数据库服务未初始化,模型版本仅内存未落盘')
                return
            if self._database_service:
                with self._database_service.get_connection("strategy_sqlite") as conn:
                    cursor = conn.cursor()
                    cursor.execute("""
                        INSERT INTO model_versions 
                        (version_id, version_number, model_type, model_file_path,
                         training_task_id, performance_metrics_json, config_json,
                         is_current, created_at, created_by, description)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        version_data['version_id'],
                        version_data['version_number'],
                        version_data['model_type'],
                        version_data['model_file_path'],
                        version_data['training_task_id'],
                        json.dumps(version_data['performance_metrics'], allow_nan=False),
                        json.dumps(version_data['config'], allow_nan=False),
                        1 if version_data['is_current'] else 0,
                        version_data['created_at'],
                        version_data['created_by'],
                        version_data['description']
                    ))
                    conn.commit()
        except Exception as e:
            logger.error(f"保存版本到数据库失败: {e}")
            raise

    def get_model_version(self, version_id: str) -> Optional[Dict[str, Any]]:
        """
        获取模型版本信息

        Args:
            version_id: 版本ID

        Returns:
            版本信息字典，如果不存在返回None
        """
        with self._version_lock:
            import copy as _c; _v = self._model_versions.get(version_id)
            return _c.deepcopy(_v) if _v is not None else None

    def get_all_versions(self, model_type: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        获取所有模型版本

        Args:
            model_type: 可选的模型类型筛选

        Returns:
            版本列表
        """
        with self._version_lock:
            import copy as _c; versions = [_c.deepcopy(v) for v in self._model_versions.values()]
            if model_type:
                versions = [v for v in versions if v['model_type'] == model_type]
            return versions

    def set_current_version(self, version_id: str) -> None:
        """设置当前版本;DB落标记失败回滚active文件,不留文件/标记不一致。"""
        try:
            with self._version_lock:
                if version_id not in self._model_versions:
                    raise ValueError(f"版本不存在: {version_id}")
                try:
                    _mt = self._safe_name(self._model_versions[version_id].get('model_type'), "model_type")
                    _active = self._inside(self._model_storage_path / "active",
                                           Path(self._model_storage_path) / "active" / f"{_mt}.pkl")
                except Exception:
                    _mt = self._model_versions[version_id].get('model_type')
                    _active = None  # _activate将拒绝非法model_type
                _had_active = bool(_active and _active.exists())
                _old_bytes = _active.read_bytes() if _had_active else None
                if not self._activate_model_file(version_id):
                    raise RuntimeError(f"模型文件激活失败，未切换当前版本: {version_id}")
                _prev = {k: v.get('is_current') for k, v in self._model_versions.items()}
                for v in self._model_versions.values():
                    if v.get('model_type') == _mt:
                        v['is_current'] = False
                self._model_versions[version_id]['is_current'] = True
                try:
                    self._update_version_current_flag(version_id, True)
                except Exception:
                    for k, val in _prev.items():
                        self._model_versions[k]['is_current'] = val
                    # 回滚active文件(原子)
                    try:
                        if _active is None:
                            pass
                        elif _had_active:
                            _tmp = _active.with_name(_active.name + ".rollback.tmp")
                            _tmp.write_bytes(_old_bytes)
                            _tmp.replace(_active)
                        elif _active.exists():
                            _active.unlink()
                    except Exception as _rb:
                        logger.error(f"active文件回滚失败: {_rb}")
                    raise
            self._event_bus.publish("model.version.current_changed", version_id=version_id)
            logger.info(f"设置当前版本: {version_id}")
        except Exception as e:
            logger.error(f"设置当前版本失败: {e}")
            raise

    def _update_version_current_flag(self, version_id: str, is_current: bool) -> None:
        """更新版本的当前标记"""
        try:
            if not self._database_service:
                raise RuntimeError("无DB服务,当前版本标记无法落盘(仅本次运行)")
            with self._database_service.get_connection("strategy_sqlite") as conn:
                cursor = conn.cursor()
                _mt = (self._model_versions.get(version_id) or {}).get('model_type')
                if _mt is None:
                    _r = cursor.execute("SELECT model_type FROM model_versions WHERE version_id=?", (version_id,)).fetchone()
                    _mt = _r[0] if _r else None
                cursor.execute("UPDATE model_versions SET is_current = 0 WHERE model_type = ?", (_mt,))
                cursor.execute("UPDATE model_versions SET is_current = ? WHERE version_id = ?",
                               (1 if is_current else 0, version_id))
                if cursor.rowcount == 0:
                    conn.rollback()
                    raise RuntimeError(f"版本行不存在,当前标记零行: {version_id}")
                conn.commit()
        except Exception as e:
            logger.error(f"更新版本当前标记失败: {e}")
            raise

    def _activate_model_file(self, version_id: str) -> bool:
        """激活模型文件:model_type白名单+目录内断言+原子替换。"""
        try:
            version = self._model_versions.get(version_id)
            if not version:
                return False
            model_type = self._safe_name(version.get('model_type'), "model_type")
            source_path = Path(version['model_file_path'])
            if not source_path.exists() or not source_path.is_file():
                logger.warning(f"激活模型失败，文件不存在: {source_path}")
                return False
            active_dir = Path(self._model_storage_path) / "active"
            active_dir.mkdir(parents=True, exist_ok=True)
            dest_path = self._inside(active_dir, active_dir / f"{model_type}.pkl")
            import os as _os, uuid as _uuid
            _tmp = dest_path.with_name(f".{dest_path.name}.{_os.getpid()}.{_uuid.uuid4().hex}.tmp")
            shutil.copy2(source_path, _tmp)
            _tmp.replace(dest_path)
            logger.info(f"已激活模型文件: {dest_path}")
            return True
        except Exception as e:
            logger.warning(f"激活模型文件失败: {e}")
            return False

    def compare_versions(self, version_id1: str, version_id2: str) -> Dict[str, Any]:
        """
        对比两个模型版本

        Args:
            version_id1: 版本1 ID
            version_id2: 版本2 ID

        Returns:
            对比结果字典
        """
        try:
            with self._version_lock:
                v1 = self._model_versions.get(version_id1)
                v2 = self._model_versions.get(version_id2)

                if not v1 or not v2:
                    raise ValueError("版本不存在")

            import copy as _copy
            v1, v2 = _copy.deepcopy(v1), _copy.deepcopy(v2)
            comparison = {'version1': v1, 'version2': v2, 'differences': {}}
            metrics1 = _copy.deepcopy(v1.get('performance_metrics', {}))
            metrics2 = _copy.deepcopy(v2.get('performance_metrics', {}))

            comparison['differences']['performance'] = {
                'version1': metrics1,
                'version2': metrics2
            }

            # 对比配置
            config1 = _copy.deepcopy(v1.get('config', {}))
            config2 = _copy.deepcopy(v2.get('config', {}))

            comparison['differences']['config'] = {
                'version1': config1,
                'version2': config2
            }

            logger.info(f"版本对比完成: {version_id1} vs {version_id2}")
            return comparison

        except Exception as e:
            logger.error(f"版本对比失败: {e}")
            raise

    def rollback_to_version(self, version_id: str) -> None:
        """
        回滚到指定版本

        Args:
            version_id: 目标版本ID
        """
        try:
            with self._version_lock:
                if version_id not in self._model_versions:
                    raise ValueError(f"版本不存在: {version_id}")

            # 设置为目标版本为当前版本
            self.set_current_version(version_id)

            # 发布事件
            self._event_bus.publish("model.version.rolled_back",
                                    version_id=version_id)

            logger.info(f"回滚到版本: {version_id}")

        except Exception as e:
            logger.error(f"版本回滚失败: {e}")
            raise

    def log_training_event(self, task_id: str, log_level: str,
                           log_message: str, log_data: Optional[Dict[str, Any]] = None) -> None:
        """
        记录训练日志

        Args:
            task_id: 任务ID
            log_level: 日志级别
            log_message: 日志消息
            log_data: 日志数据
        """
        try:
            log_entry = {
                'training_task_id': task_id,
                'log_level': log_level,
                'log_message': log_message,
                'log_data': __import__('copy').deepcopy(log_data)
            }
            with self._training_lock:
                self._training_logs.append(log_entry)
                if len(self._training_logs) > 1000:
                    self._training_logs.pop(0)
            if self._database_service:
                with self._database_service.get_connection("strategy_sqlite") as conn:
                    cursor = conn.cursor()
                    cursor.execute("INSERT INTO training_logs (training_task_id, log_level, log_message, log_data_json) VALUES (?, ?, ?, ?)", (task_id, log_level, log_message, json.dumps(log_data, allow_nan=False)))
                    conn.commit()
        except Exception as e:
            logger.error(f"记录训练日志失败: {e}")
            raise

    def start_training(self, task_id: str) -> bool:
        """
        启动训练任务

        Args:
            task_id: 任务ID

        Returns:
            是否成功启动
        """
        try:
            with self._task_lock:
                if task_id not in self._training_tasks:
                    raise ValueError(f"任务不存在: {task_id}")

                task = self._training_tasks[task_id]
                if task['status'] != TrainingTaskStatus.PENDING.value:
                    raise ValueError(f"任务状态不允许启动: {task['status']}")

                # 更新状态为准备中
                self.update_task_status(task_id, TrainingTaskStatus.PREPARING, progress=0.0)

            # 在后台线程中执行训练
            training_thread = threading.Thread(
                target=self._execute_training,
                args=(task_id,),
                daemon=True
            )

            with self._thread_lock:
                self._training_threads[task_id] = training_thread

            training_thread.start()

            logger.info(f"训练任务启动成功: {task_id}")
            return True

        except Exception as e:
            logger.error(f"启动训练任务失败: {e}")
            try:
                with self._task_lock:
                    _exists = task_id in self._training_tasks
                    _st = self._training_tasks.get(task_id, {}).get('status')
                _st_norm = str(getattr(_st, 'value', _st) or '').strip().lower()
                if _exists and _st_norm not in (TrainingTaskStatus.COMPLETED.value,
                                           TrainingTaskStatus.FAILED.value,
                                           TrainingTaskStatus.CANCELLED.value):
                    self.update_task_status(task_id, TrainingTaskStatus.FAILED,
                                            error_message=str(e))
            except Exception:
                pass
            return False

    def _execute_training(self, task_id: str) -> None:
        """
        执行训练任务（在后台线程中运行）

        Args:
            task_id: 任务ID
        """
        try:
            task = self.get_training_task(task_id)
            if not task:
                raise ValueError(f"任务不存在: {task_id}")

            model_type = task['model_type']
            config = task['config']
            task_metadata = task.setdefault('training_metadata', self._load_training_metadata(task_id))
            task_metadata.setdefault('val_history', [])
            task_metadata.setdefault('best_val_loss', None)
            task_metadata.setdefault('best_epoch', None)
            task_metadata.setdefault('latest_val_loss', None)

            # 更新状态为训练中
            self.update_task_status(task_id, TrainingTaskStatus.TRAINING, progress=5.0)
            self.log_training_event(task_id, "INFO", "开始训练任务")

            # 准备训练数据
            self.log_training_event(task_id, "INFO", "准备训练数据...")
            training_data = self._prepare_training_data(model_type, config)
            self.update_task_status(task_id, TrainingTaskStatus.TRAINING, progress=15.0)

            # 初始化模型
            self.log_training_event(task_id, "INFO", "初始化模型...")
            model = self._initialize_model(model_type, config)
            self.update_task_status(task_id, TrainingTaskStatus.TRAINING, progress=20.0)

            split_data = self._split_training_validation(
                training_data.get('features', np.array([])),
                training_data.get('targets', np.array([])),
                training_data.get('future_returns', np.array([])),
                config
            )
            training_data.update(split_data)
            training_data['training_metadata'] = task_metadata

            train_dataset = {
                'features': training_data.get('train_features'),
                'targets': training_data.get('train_targets')
            }

            best_val_loss = float('inf')
            best_model_state: Optional[bytes] = None
            patience = int(config.get('early_stopping_patience', 5))
            min_delta = float(config.get('early_stopping_min_delta', 1e-4))
            patience_counter = 0
            best_epoch = -1

            # 执行训练循环
            self.log_training_event(task_id, "INFO", "开始训练循环...")
            epochs = config.get('epochs', 10)
            if not isinstance(epochs, int) or isinstance(epochs, bool) or epochs < 1:
                self.update_task_status(task_id, TrainingTaskStatus.FAILED)
                self.log_training_event(task_id, "ERROR", f"epochs非法({epochs}),拒绝零训练报完成")
                return
            batch_size = config.get('batch_size', 32)

            for epoch in range(epochs):
                if self._should_stop_training(task_id):
                    self.update_task_status(task_id, TrainingTaskStatus.CANCELLED)
                    return

                # 训练一个epoch
                loss = self._train_epoch(model, train_dataset, epoch, batch_size, config)
                if loss is None:
                    self.update_task_status(task_id, TrainingTaskStatus.FAILED)
                    self.log_training_event(task_id, "ERROR", "训练epoch无真实loss,终止任务")
                    return

                # 更新进度
                progress = 20.0 + (epoch + 1) / epochs * 60.0
                self.update_task_status(task_id, TrainingTaskStatus.TRAINING, progress=progress)

                # 记录训练日志
                self.log_training_event(task_id, "INFO", f"Epoch {epoch+1}/{epochs} 完成, Loss: {loss:.4f}",
                                        {'epoch': epoch+1, 'loss': loss})

                # 发布进度事件
                self._event_bus.publish("training.progress_updated",
                                        task_id=task_id,
                                        progress=progress,
                                        epoch=epoch+1,
                                        loss=loss)

                # 验证集监控与早停
                val_loss = self._compute_validation_loss(
                    model,
                    training_data.get('val_features'),
                    training_data.get('val_targets')
                )

                if val_loss is not None:
                    with self._task_lock:
                        task_ref = self._training_tasks.get(task_id, {})
                        metadata = task_ref.setdefault('training_metadata', {})
                        metadata.update({
                            'latest_val_loss': val_loss,
                            'best_val_loss': min(best_val_loss, val_loss),
                            'last_epoch': epoch + 1
                        })
                        history = metadata.setdefault('val_history', [])
                        history.append({
                            'epoch': epoch + 1,
                            'loss': val_loss,
                            'timestamp': datetime.now().isoformat()
                        })

                    improvement = best_val_loss - val_loss
                    if improvement > min_delta:
                        best_val_loss = val_loss
                        best_model_state = pickle.dumps(model)
                        best_epoch = epoch + 1
                        metadata['best_val_loss'] = best_val_loss
                        metadata['best_epoch'] = best_epoch
                        patience_counter = 0
                    else:
                        patience_counter += 1
                        if patience_counter >= patience:
                            self.log_training_event(
                                task_id, "INFO",
                                f"触发早停: patience={patience}, best_epoch={best_epoch or epoch+1}"
                            )
                            break

                    metadata['updated_at'] = datetime.now().isoformat()
                    if not self._persist_training_metadata(task_id, metadata):
                        metadata['metadata_persisted'] = False
                        self.log_training_event(task_id, "WARNING", "训练元数据落盘失败,重启可能丢失best_epoch")

            if self._should_stop_training(task_id):
                self.update_task_status(task_id, TrainingTaskStatus.CANCELLED)
                return
            # 评估模型
            self.update_task_status(task_id, TrainingTaskStatus.EVALUATING, progress=85.0)
            self.log_training_event(task_id, "INFO", "开始模型评估...")

            # Restore best model if needed
            if best_model_state:
                try:
                    model = safe_loads(best_model_state)
                    self.log_training_event(task_id, "INFO", f"加载最佳模型状态(验证Loss={best_val_loss:.6f})")
                except Exception as restore_err:
                    logger.warning(f"恢复最佳模型失败: {restore_err}")
            # 终态落盘用活对象:task_metadata是启动时深拷贝,覆盖会丢epoch中追加的val_history
            with self._task_lock:
                _live = self._training_tasks.get(task_id, {})
                _live_meta = _live.setdefault('training_metadata', {})
                if best_val_loss < float('inf'):
                    _live_meta['best_val_loss'] = best_val_loss
                    _live_meta['best_epoch'] = best_epoch
                task_metadata = __import__('copy').deepcopy(_live_meta)
            training_data['training_metadata'] = task_metadata
            if best_val_loss < float('inf'):
                if not self._persist_training_metadata(task_id, task_metadata):
                    with self._task_lock:
                        self._training_tasks.get(task_id, {}).setdefault(
                            'training_metadata', {})['metadata_persisted'] = False
                    self.log_training_event(task_id, "WARNING", "训练元数据终态落盘失败")

            metrics = self.evaluate_model(task_id, model, training_data, config)
            if not metrics or metrics.get('error') or metrics.get('validation_samples') == 0:
                self.update_task_status(task_id, TrainingTaskStatus.FAILED)
                self.log_training_event(task_id, "ERROR", "评估失败/零样本,不存模型不报完成")
                return

            if self._should_stop_training(task_id):
                self.update_task_status(task_id, TrainingTaskStatus.CANCELLED)
                return
            # 保存模型
            self.log_training_event(task_id, "INFO", "保存模型...")
            model_path = self.save_model(task_id, model, model_type, metrics, config)
            self.update_task_status(task_id, TrainingTaskStatus.TRAINING, progress=95.0)

            # 创建模型版本
            version_number = f"{model_type}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
            version_id = self.create_model_version(
                version_number=version_number,
                model_type=model_type,
                model_file_path=model_path,
                training_task_id=task_id,
                performance_metrics=metrics,
                config=config,
                description=f"训练任务 {task['task_name']} 生成的模型",
                training_metadata=task_metadata
            )

            # 完成任务
            self.update_task_status(task_id, TrainingTaskStatus.COMPLETED, progress=100.0)
            self.log_training_event(task_id, "INFO", f"训练任务完成，模型版本: {version_id}")

        except Exception as e:
            logger.error(f"执行训练任务失败: {task_id}, {e}")
            self.update_task_status(task_id, TrainingTaskStatus.FAILED,
                                    error_message=str(e))
            self.log_training_event(task_id, "ERROR", f"训练失败: {str(e)}")

    def _should_stop_training(self, task_id: str) -> bool:
        """检查是否应该停止训练"""
        task = self.get_training_task(task_id)
        if not task:
            return True
        return _cancel_requested(task) or task['status'] in [TrainingTaskStatus.CANCELLED.value,
                                  TrainingTaskStatus.FAILED.value]

    def _prepare_training_data(self, model_type: str, config: Dict[str, Any]) -> Dict[str, Any]:
        """
        准备训练数据：优先使用真实K线数据，不足时生成合成样本。
        """
        try:
            if np is None or pd is None:
                raise ImportError("NumPy/Pandas 未安装，无法构建训练数据集")

            data_config = config.get('data', {})
            symbol = data_config.get('symbol')
            start_date = data_config.get('start_date')
            end_date = data_config.get('end_date')
            horizon = max(1, int(config.get('prediction_horizon', data_config.get('prediction_horizon', 5))))
            min_samples = max(int(config.get('min_samples', 256)), horizon * 3)

            df = None
            if symbol:
                try:
                    from .unified_data_manager import UnifiedDataManager
                    data_manager = self._service_container.resolve(UnifiedDataManager)
                    if data_manager:
                        # 使用get_kdata_from_source方法，支持start_date和end_date参数
                        kdata = data_manager.get_kdata_from_source(
                            stock_code=symbol,
                            start_date=start_date,
                            end_date=end_date,
                            period='D'  # 默认使用日线数据
                        )
                        df = self._convert_to_dataframe(kdata)
                        if df is not None and not df.empty:
                            logger.info(f"成功获取{symbol}的K线数据，记录数: {len(df)}")
                        else:
                            logger.warning(f"获取{symbol}的K线数据为空")
                except Exception as data_err:
                    logger.error(f"从数据管理器获取数据失败: {data_err}", exc_info=True)

            if df is not None and symbol:
                # 身份全列互核含 ts_code/ticker(iter222B):此前 break 只核首列
                try:
                    from core.symbol_identity import (
                        validate_identity_columns as _vic_mt,
                        identity_conflict as _icf_mt,
                        is_valid_identity_value as _iviv_mt)
                    _vic_mt(df, expected=symbol)
                    if 'ticker' in df.columns:
                        _traw = list(df['ticker'])
                        if any(not _iviv_mt(v) for v in _traw) or _icf_mt(
                                list(dict.fromkeys(
                                    str(v).strip() for v in _traw)) + [symbol]):
                            raise ValueError('ticker身份冲突')
                except ValueError as _ie:
                    logger.error(f"训练数据身份不符: 请求{symbol} {_ie},拒绝训练")
                    return {'kdata': None, 'symbol': symbol,
                            'features': np.empty((0, 0)), 'targets': np.array([]),
                            'future_returns': np.array([]),
                            'source': 'identity_mismatch'}
            if df is None or len(df.index) < min_samples:
                if symbol:
                    logger.warning(
                        f"获取K线数据失败或数据量不足 "
                        f"(当前:{len(df.index) if df is not None else 0}条, 需要:{min_samples}条) "
                        f"- 符号:{symbol}, 日期范围:{start_date}至{end_date}，"
                        f"真实数据不足，无法训练 {model_type} 模型")
                else:
                    logger.warning(
                        f"未提供股票代码(symbol)，无法获取真实K线数据，"
                        f"无法训练 {model_type} 模型。请在训练配置中提供'data.symbol'参数。")
                empty_features = np.empty((0, 0))
                empty_targets = np.array([])
                return {
                    'kdata': None,
                    'symbol': symbol,
                    'features': empty_features,
                    'targets': empty_targets,
                    'future_returns': empty_targets,
                    'source': 'insufficient_data'
                }

            features, targets, future_returns = self._build_training_matrices(df, model_type, config, horizon)
            return {
                'kdata': df,
                'symbol': symbol,
                'features': features,
                'targets': targets,
                'future_returns': future_returns,
                'source': 'historical'
            }

        except Exception as e:
            logger.error(f"准备训练数据失败: {e}")
            empty_features = np.empty((0, 0)) if np is not None else []
            empty_targets = np.array([]) if np is not None else []
            empty_returns = np.array([]) if np is not None else []
            return {'kdata': None, 'features': empty_features, 'targets': empty_targets,
                    'future_returns': empty_returns, 'source': 'error'}

    def _build_training_matrices(self, df: 'pd.DataFrame', model_type: str,
                                 config: Dict[str, Any], horizon: int) -> Tuple[Any, Any, Any]:
        if pd is None or np is None:
            raise ImportError("NumPy/Pandas 未安装")

        feature_frame = self._extract_features(df, model_type, horizon)
        target_series, future_return_series = self._extract_targets(df, model_type, horizon, config)

        # 按索引对齐（标签 NaN 行已在 _extract_targets 丢弃，tail/min_len
        # 位置对齐会把特征错配到别的日期的标签上）
        common = feature_frame.index.intersection(target_series.index) \
            .intersection(future_return_series.index)
        if len(common) <= 0:
            raise ValueError("训练样本数量不足，无法训练模型")
        feature_frame = feature_frame.loc[common]
        target_series = target_series.loc[common]
        future_return_series = future_return_series.loc[common]
        valid = target_series.notna() & future_return_series.notna()
        feature_frame = feature_frame[valid]
        target_series = target_series[valid]
        future_return_series = future_return_series[valid]
        if len(feature_frame) <= 0:
            raise ValueError("训练样本数量不足，无法训练模型")

        features = feature_frame.to_numpy(dtype=np.float32)
        targets = target_series.to_numpy()
        future_returns = future_return_series.to_numpy(dtype=np.float32)
        return features, targets, future_returns

    def _convert_to_dataframe(self, kdata: Any) -> Optional['pd.DataFrame']:
        """将多种K线数据结构转换为标准DataFrame"""
        if pd is None or kdata is None:
            return None

        if isinstance(kdata, pd.DataFrame):
            df = kdata.copy()
        else:
            try:
                df = pd.DataFrame(kdata)
            except Exception:
                return None

        if df.empty:
            return None

        df.columns = [str(col).lower() for col in df.columns]
        required_cols = {'open', 'high', 'low', 'close'}
        if not required_cols.issubset(set(df.columns)):
            logger.warning(f"K线数据缺少必要列: {required_cols - set(df.columns)}")
            return None

        if 'volume' not in df.columns:
            df['volume'] = 0.0

        # 时间别名全互核/未来/重复门;坏时间整批拒绝不静默排序训练
        try:
            _times = _validate_time_aliases(df)
        except ValueError as _te:
            logger.warning(f"训练数据时间校验失败: {_te}")
            return None
        if _times is not None:
            df = df.assign(_mt_time=_times).sort_values('_mt_time') \
                   .drop(columns=['_mt_time'])

        df = df.reset_index(drop=True)
        return df

    def _generate_synthetic_training_data(self, model_type: str, config: Dict[str, Any]) -> Tuple[Any, Any]:
        logger.warning(f"真实数据不可用，无法为 {model_type} 生成训练数据，返回空结果")
        if np is None:
            return [], []
        return np.empty((0, 0)), np.array([])

    def _split_training_validation(self, features: Any, targets: Any, future_returns: Any,
                                   config: Dict[str, Any]) -> Dict[str, Any]:
        """顺序划分训练/验证集，避免未来信息泄露"""
        if np is None:
            raise RuntimeError("NumPy不可用，无法划分训练/验证集")

        if targets is None or future_returns is None \
                or len(targets) != len(features) or len(future_returns) != len(features):
            raise ValueError("训练特征/标签/收益长度不一致,身份错位拒绝划分")
        total = len(features)
        if total == 0:
            return {
                'train_features': np.empty((0, 0)),
                'train_targets': np.array([]),
                'train_future_returns': np.array([]),
                'val_features': np.empty((0, 0)),
                'val_targets': np.array([]),
                'val_future_returns': np.array([])
            }

        _vr = config.get('validation_ratio', 0.2)
        if isinstance(_vr, bool) or not isinstance(_vr, (int, float)) or not math.isfinite(float(_vr)):
            raise ValueError(f"validation_ratio非法: {_vr!r}")
        validation_ratio = min(max(float(_vr), 0.05), 0.4)
        val_size = max(1, int(total * validation_ratio))
        train_size = max(1, total - val_size)
        # Q17: purge the label horizon at the boundary. Entry is t+1 and
        # exit is t+horizon+1, so a training label at t reads prices up
        # to t+horizon+1: the last `horizon+1` training rows peek into
        # the validation window (old purge=horizon was off by one).
        _dc=config.get('data',{}) if isinstance(config.get('data',{}),dict) else {}
        horizon = int(config.get('prediction_horizon', config.get('horizon', _dc.get('prediction_horizon', _dc.get('horizon',0)))) or 0)
        purge = horizon + 1 if horizon > 0 else 0
        train_end = max(1, train_size - purge) if purge else train_size
        if purge and train_end >= train_size:
            train_end = train_size  # too little data to purge; keep 1+

        train_features = features[:train_end]
        train_targets = targets[:train_end]
        train_future_returns = future_returns[:train_end]

        val_features = features[train_size:]
        val_targets = targets[train_size:]
        val_future_returns = future_returns[train_size:]

        return {
            'train_features': train_features,
            'train_targets': train_targets,
            'train_future_returns': train_future_returns,
            'val_features': val_features,
            'val_targets': val_targets,
            'val_future_returns': val_future_returns
        }

    def _compute_validation_loss(self, model: Any, val_features: Any, val_targets: Any) -> Optional[float]:
        """计算验证集损失，用于早停"""
        if val_features is None or val_targets is None:
            return None
        if len(val_features) == 0 or len(val_targets) == 0:
            return None
        if not isinstance(model, IncrementalTrainingModel):
            return None

        try:
            predictions = model.predict(val_features)
            if model.is_classifier:
                accuracy = float((predictions == val_targets).mean())
                return max(0.0, 1.0 - accuracy)
            mse = float(np.mean((predictions - val_targets) ** 2))
            return mse
        except Exception as e:
            logger.warning(f"计算验证损失失败: {e}")
            return None

    @staticmethod
    def _long_only_signals(predictions: Any, config: Dict[str, Any]):
        """Validation PnL position mapping. A-share cash equity cannot
        short: a -1 prediction means FLAT, not a short position earning
        -return (old code booked short profits). allow_short=True in
        config opts into margin/futures semantics explicitly."""
        raw = np.sign(np.asarray(predictions, dtype=np.float64))
        if __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(config.get('allow_short')):  # 字符串'false'不得启用做空
            return raw
        return np.where(raw > 0, 1.0, 0.0)

    def _calculate_cost_adjusted_metrics(self, model: Any, features: Any,
                                         future_returns: Any, config: Dict[str, Any]) -> Dict[str, Any]:
        """验证 PnL: 长仓映射(默认不可做空)、非重叠 horizon 采样
        (重叠 horizon 每步全仓双计资金)、CostModel 真实往返成本
        (佣金+过户+滑点, 卖出加印花; 非扁平 cost_per_trade)。"""
        if not isinstance(model, IncrementalTrainingModel):
            return {}
        if features is None or future_returns is None:
            return {}
        if len(features) == 0 or len(future_returns) == 0:
            return {}

        try:
            if 'cost_per_trade' in config:
                _c = config['cost_per_trade']
                if isinstance(_c, bool) or not isinstance(_c, (int, float)) \
                        or not math.isfinite(float(_c)) or float(_c) < 0:
                    raise ValueError(f"cost_per_trade须有限且>=0,负成本造利润拒绝: {_c!r}")
            _hz = config.get('prediction_horizon', config.get('horizon', 1))
            if isinstance(_hz, bool) or not isinstance(_hz, (int, float)) \
                    or not math.isfinite(float(_hz)) or int(_hz) != float(_hz) or int(_hz) < 1:
                raise ValueError(f"prediction_horizon非法: {_hz!r}")
            predictions = model.predict(features)
            returns_array = np.asarray(future_returns, dtype=np.float64)
            signals = self._long_only_signals(predictions, config)
            if len(signals) != len(returns_array) or len(signals) != len(features):
                raise ValueError("预测/收益/特征长度不一致,身份错位拒绝评估")
            if not np.isfinite(returns_array).all() or not np.isfinite(np.asarray(predictions, dtype=np.float64)).all():
                raise ValueError("预测/收益含非有限值,拒绝评估")
            horizon = int(_hz)
            if horizon > 1:
                # Non-overlapping: overlapping horizon returns each
                # assume full capital for `horizon` bars, double-
                # counting capital horizon-fold.
                signals = signals[::horizon]
                returns_array = returns_array[::horizon]
            gross_returns = float(np.mean(signals * returns_array)) \
                if len(signals) else 0.0
            # Real round-trip cost components per unit position change:
            # entry = commission+transfer+slippage; exit adds stamp.
            from core.cost_model import DEFAULT_COST_MODEL as _cm
            _entry = _cm.commission_pct + _cm.transfer_fee_pct \
                + _cm.slippage_pct
            _exit = _entry + _cm.stamp_tax_pct
            if 'cost_per_trade' in config:
                _entry = _exit = float(config['cost_per_trade'])
            changes = np.diff(signals, prepend=0.0)
            # 拆多/空腿计费: 印花只对卖出腿(平多/开空)收。翻仓
            # +1->-1 是平多(卖,含印花)+开空(卖,含印花)两腿,
            # -1->+1 是平空(买)+开多(买)两腿均无印花;原按净
            # 变化符号计费把前者算2倍exit、后者2倍entry,口径错。
            _long = np.clip(signals, 0.0, None)
            _short = np.clip(-signals, 0.0, None)
            _dl = np.diff(_long, prepend=0.0)
            _ds = np.diff(_short, prepend=0.0)
            cost_steps = (
                np.where(_dl > 0, _dl * _entry, -_dl * _exit)
                + np.where(_ds > 0, _ds * _exit, -_ds * _entry))
            # terminal liquidation: 平多卖出含印花,平空买入无印花
            if len(signals) and signals[-1] != 0:
                cost_steps = cost_steps.copy()
                cost_steps[-1] += (_long[-1] * _exit
                                   + _short[-1] * _entry)
            cost_per_step = float(np.mean(cost_steps)) if len(cost_steps) else 0.0
            net_return = gross_returns - cost_per_step
            return {
                'gross_return': gross_returns,
                'net_return': net_return,
                'avg_trades_per_step': float(np.mean(np.abs(changes)))
                if len(changes) else 0.0,
                'cost_per_step': cost_per_step,
                'entry_cost_pct': _entry,
                'exit_cost_pct': _exit,
                'allow_short': __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(config.get('allow_short')),
                # 单位仓位口径无名义金额,最低佣金无法计入,明示
                'min_commission_applied': False,
                'non_overlapping_horizon': horizon,
                'validation_trades_sampled': int(len(signals)),
            }
        except ValueError:
            raise
        except Exception as e:
            logger.warning(f"成本模型评估失败: {e}")
            return {}

    def _compute_signal_returns(self, model: IncrementalTrainingModel,
                                predictions: Any, future_returns: Any) -> np.ndarray:
        returns_array = np.asarray(future_returns, dtype=np.float32)
        if len(returns_array) == 0:
            return returns_array

        # Long-only by default (see _long_only_signals); this helper
        # has no config, so it never books short profits.
        signal = np.where(np.asarray(predictions, dtype=np.float64) > 0,
                          1.0, 0.0)

        if len(signal) != len(returns_array):
            min_len = min(len(signal), len(returns_array))
            signal = signal[:min_len]
            returns_array = returns_array[:min_len]

        return signal * returns_array

    def _compute_walkforward_statistics(self, signal_returns: np.ndarray, horizon: int = 1) -> Dict[str, float]:
        if signal_returns is None or len(signal_returns) == 0:
            return {}

        if horizon and horizon>1:
            signal_returns = signal_returns[::int(horizon)]  # non-overlapping: overlapping horizon returns double-count
        # Compounded equity (cumsum understates compounding and its
        # drawdown is in return-points, not % of peak equity).
        equity = np.cumprod(1.0 + signal_returns)
        total_return = float(equity[-1] - 1.0) if len(equity) else 0.0
        mean_return = float(np.mean(signal_returns))
        std_return = float(np.std(signal_returns, ddof=1)) \
            if len(signal_returns) > 1 else 0.0
        sharpe = 0.0
        if std_return > 1e-9:
            # Q18: annualised Sharpe scales by sqrt(periods/year);
            # sqrt(n) is a t-statistic that grows with sample size.
            sharpe = float((mean_return / std_return) * math.sqrt(252/max(1,horizon)))

        peak = np.maximum.accumulate(
            np.concatenate(([1.0], equity)))[:-1] if len(equity) else equity
        peak = np.maximum(peak, equity) if len(equity) else peak
        drawdown = (equity - peak) / peak if len(equity) else equity
        max_drawdown = float(drawdown.min()) if len(drawdown) else 0.0
        # Win rate over ACTIVE (non-zero) periods only: flat periods
        # are not losses.
        active = signal_returns[signal_returns != 0]
        win_rate = float((active > 0).mean()) if len(active) else 0.0

        return {
            'total_return': total_return,
            'sharpe': sharpe,
            'max_drawdown': max_drawdown,
            'win_rate': win_rate
        }

    def _extract_features(self, df: 'pd.DataFrame', model_type: str, horizon: int) -> 'pd.DataFrame':
        """基于K线数据提取通用技术指标特征（统一特征库入口，勿再内嵌实现）"""
        try:
            if pd is None or np is None:
                raise ImportError("缺少Pandas或NumPy，无法提取特征")
            from core.services.feature_engineering import FeatureEngineer
            return FeatureEngineer().extract_training_features(df, horizon=horizon)
        except Exception as e:
            logger.error(f"提取特征失败: {e}")
            return pd.DataFrame() if pd is not None else []

    def _extract_targets(self, df: 'pd.DataFrame', model_type: str, horizon: int,
                         config: Dict[str, Any]) -> Tuple['pd.Series', 'pd.Series']:
        """根据模型类型生成训练目标与实际收益"""
        try:
            if pd is None or np is None:
                raise ImportError("缺少Pandas或NumPy，无法计算目标")

            # entry=t+1, exit=t+horizon+1: last valid t is n-horizon-2,
            # so truncate horizon+1 tail rows (old :-horizon kept one row
            # whose exit price does not exist and fillna(0) faked its label)
            if horizon + 1 >= len(df):
                raise ValueError(f"数据长度不足，无法生成预测视窗({horizon})")

            close = df['close'].astype(float)
            entry = close.shift(-1)  # signal at t close, enter next bar
            future_close = close.shift(-(horizon+1))
            future_return = (future_close - entry) / entry.replace(0, np.nan)

            aligned_future_return = future_return.iloc[:-(horizon + 1)]

            if model_type == 'price':
                target = (future_close - entry).iloc[:-(horizon + 1)]
            else:
                threshold = float(config.get('classification_threshold', 0.003))
                labels = np.where(future_return > threshold, 1.0,
                                  np.where(future_return < -threshold, -1.0, 0.0))
                # NaN future_return must stay NaN (np.where alone fakes it
                # into a neutral 0 label); dropped below, never fillna(0)
                labels = np.where(future_return.isna(), np.nan, labels)
                target = pd.Series(labels, index=df.index).iloc[:-(horizon + 1)]

            # Drop rows whose label/return is unknown instead of
            # fabricating 0 (fake neutral samples poison training)
            valid = target.notna() & aligned_future_return.notna()
            target = target[valid]
            aligned_future_return = aligned_future_return[valid]
            if model_type != 'price':
                target = target.astype(int)
            return target, aligned_future_return.astype(float)

        except Exception as e:
            logger.error(f"提取目标失败: {e}")
            empty_series = pd.Series(dtype=float) if pd is not None else []
            return empty_series, empty_series

    def _ensure_ml_dependencies(self) -> Dict[str, Any]:
        """按需加载scikit-learn组件和高级ML算法"""
        if self._ml_dependencies is not None:
            return self._ml_dependencies

        sklearn_modules = get_sklearn()
        if not sklearn_modules:
            raise ImportError("scikit-learn 未安装，无法初始化模型")

        linear_model = sklearn_modules.get('linear_model')
        preprocessing = sklearn_modules.get('preprocessing')
        ensemble = sklearn_modules.get('ensemble')
        svm_module = sklearn_modules.get('svm')
        impute_module = safe_import('sklearn.impute', required=False)
        
        xgboost = safe_import('xgboost', required=False)
        lightgbm = safe_import('lightgbm', required=False)

        dependencies = {
            'SGDClassifier': getattr(linear_model, 'SGDClassifier', None) if linear_model else None,
            'SGDRegressor': getattr(linear_model, 'SGDRegressor', None) if linear_model else None,
            'StandardScaler': getattr(preprocessing, 'StandardScaler', None) if preprocessing else None,
            'SimpleImputer': getattr(impute_module, 'SimpleImputer', None) if impute_module else None,
            'RandomForestClassifier': getattr(ensemble, 'RandomForestClassifier', None) if ensemble else None,
            'RandomForestRegressor': getattr(ensemble, 'RandomForestRegressor', None) if ensemble else None,
            'GradientBoostingClassifier': getattr(ensemble, 'GradientBoostingClassifier', None) if ensemble else None,
            'GradientBoostingRegressor': getattr(ensemble, 'GradientBoostingRegressor', None) if ensemble else None,
            'SVC': getattr(svm_module, 'SVC', None) if svm_module else None,
            'SVR': getattr(svm_module, 'SVR', None) if svm_module else None,
            'XGBClassifier': xgboost.XGBClassifier if xgboost else None,
            'XGBRegressor': xgboost.XGBRegressor if xgboost else None,
            'LGBMClassifier': lightgbm.LGBMClassifier if lightgbm else None,
            'LGBMRegressor': lightgbm.LGBMRegressor if lightgbm else None,
        }

        required = ['SGDClassifier', 'SGDRegressor', 'StandardScaler', 'SimpleImputer']
        missing = [name for name in required if dependencies.get(name) is None]
        if missing:
            raise ImportError(f"缺少必要的scikit-learn组件: {', '.join(missing)}")

        self._ml_dependencies = dependencies
        logger.info(f"ML依赖加载完成，可用算法: {[k for k,v in dependencies.items() if v is not None]}")
        return dependencies

    def _initialize_model(self, model_type: str, config: Dict[str, Any]):
        """
        初始化模型 - 支持多种算法

        Args:
            model_type: 模型类型
            config: 模型配置

        Returns:
            初始化的模型对象
        """
        try:
            dependencies = self._ensure_ml_dependencies()
            random_state = int(config.get('seed', 42))
            algorithm = config.get('algorithm', 'sgd')
            
            classifier_types = {"pattern", "trend", "sentiment", "risk", "volatility"}
            regressor_types = {"price"}
            
            is_classifier = model_type in classifier_types
            is_regressor = model_type in regressor_types
            
            if algorithm == 'xgboost':
                if is_classifier:
                    estimator = dependencies['XGBClassifier'](
                        n_estimators=config.get('n_estimators', 100),
                        max_depth=config.get('max_depth', 6),
                        learning_rate=config.get('learning_rate', 0.1),
                        random_state=random_state,
                        use_label_encoder=False,
                        eval_metric='logloss',
                        n_jobs=config.get('n_jobs', -1),
                        tree_method='hist'
                    )
                    classes = config.get('classes', [-1, 0, 1])
                    if np is not None:
                        classes = np.array(classes, dtype=np.int32)
                    model = IncrementalTrainingModel(
                        model_type=model_type,
                        estimator=estimator,
                        is_classifier=True,
                        classes=classes,
                        imputer=dependencies['SimpleImputer'](strategy='median'),
                        scaler=dependencies['StandardScaler'](),
                        is_incremental=False
                    )
                    logger.info(f"{model_type} 模型初始化完成（XGBoost分类器）")
                    return model
                else:
                    estimator = dependencies['XGBRegressor'](
                        n_estimators=config.get('n_estimators', 100),
                        max_depth=config.get('max_depth', 6),
                        learning_rate=config.get('learning_rate', 0.1),
                        random_state=random_state,
                        n_jobs=config.get('n_jobs', -1),
                        tree_method='hist'
                    )
                    model = IncrementalTrainingModel(
                        model_type=model_type,
                        estimator=estimator,
                        is_classifier=False,
                        imputer=dependencies['SimpleImputer'](strategy='median'),
                        scaler=dependencies['StandardScaler'](),
                        is_incremental=False
                    )
                    logger.info(f"{model_type} 模型初始化完成（XGBoost回归器）")
                    return model
            
            if algorithm == 'lightgbm':
                if is_classifier:
                    estimator = dependencies['LGBMClassifier'](
                        n_estimators=config.get('n_estimators', 100),
                        max_depth=config.get('max_depth', 6),
                        learning_rate=config.get('learning_rate', 0.1),
                        random_state=random_state,
                        verbose=-1
                    )
                    classes = config.get('classes', [-1, 0, 1])
                    if np is not None:
                        classes = np.array(classes, dtype=np.int32)
                    model = IncrementalTrainingModel(
                        model_type=model_type,
                        estimator=estimator,
                        is_classifier=True,
                        classes=classes,
                        imputer=dependencies['SimpleImputer'](strategy='median'),
                        scaler=dependencies['StandardScaler'](),
                        is_incremental=False
                    )
                    logger.info(f"{model_type} 模型初始化完成（LightGBM分类器）")
                    return model
                else:
                    estimator = dependencies['LGBMRegressor'](
                        n_estimators=config.get('n_estimators', 100),
                        max_depth=config.get('max_depth', 6),
                        learning_rate=config.get('learning_rate', 0.1),
                        random_state=random_state,
                        verbose=-1,
                        n_jobs=config.get('n_jobs', -1)
                    )
                    model = IncrementalTrainingModel(
                        model_type=model_type,
                        estimator=estimator,
                        is_classifier=False,
                        imputer=dependencies['SimpleImputer'](strategy='median'),
                        scaler=dependencies['StandardScaler'](),
                        is_incremental=False
                    )
                    logger.info(f"{model_type} 模型初始化完成（LightGBM回归器）")
                    return model
            
            if algorithm == 'random_forest':
                if is_classifier:
                    estimator = dependencies['RandomForestClassifier'](
                        n_estimators=config.get('n_estimators', 100),
                        max_depth=config.get('max_depth', 10),
                        random_state=random_state,
                        n_jobs=-1
                    )
                    classes = config.get('classes', [-1, 0, 1])
                    if np is not None:
                        classes = np.array(classes, dtype=np.int32)
                    model = IncrementalTrainingModel(
                        model_type=model_type,
                        estimator=estimator,
                        is_classifier=True,
                        classes=classes,
                        imputer=dependencies['SimpleImputer'](strategy='median'),
                        scaler=dependencies['StandardScaler'](),
                        is_incremental=False
                    )
                    logger.info(f"{model_type} 模型初始化完成（随机森林分类器）")
                    return model
                else:
                    estimator = dependencies['RandomForestRegressor'](
                        n_estimators=config.get('n_estimators', 100),
                        max_depth=config.get('max_depth', 10),
                        random_state=random_state,
                        n_jobs=config.get('n_jobs', -1)
                    )
                    model = IncrementalTrainingModel(
                        model_type=model_type,
                        estimator=estimator,
                        is_classifier=False,
                        imputer=dependencies['SimpleImputer'](strategy='median'),
                        scaler=dependencies['StandardScaler'](),
                        is_incremental=False
                    )
                    logger.info(f"{model_type} 模型初始化完成（随机森林回归器）")
                    return model
            
            if algorithm == 'gradient_boosting':
                if is_classifier:
                    estimator = dependencies['GradientBoostingClassifier'](
                        n_estimators=config.get('n_estimators', 100),
                        max_depth=config.get('max_depth', 5),
                        learning_rate=config.get('learning_rate', 0.1),
                        random_state=random_state,
                        n_iter_no_change=config.get('n_iter_no_change', 10),
                        validation_fraction=config.get('validation_fraction', 0.1)
                    )
                    classes = config.get('classes', [-1, 0, 1])
                    if np is not None:
                        classes = np.array(classes, dtype=np.int32)
                    model = IncrementalTrainingModel(
                        model_type=model_type,
                        estimator=estimator,
                        is_classifier=True,
                        classes=classes,
                        imputer=dependencies['SimpleImputer'](strategy='median'),
                        scaler=dependencies['StandardScaler'](),
                        is_incremental=False
                    )
                    logger.info(f"{model_type} 模型初始化完成（梯度提升分类器）")
                    return model
                else:
                    estimator = dependencies['GradientBoostingRegressor'](
                        n_estimators=config.get('n_estimators', 100),
                        max_depth=config.get('max_depth', 5),
                        learning_rate=config.get('learning_rate', 0.1),
                        random_state=random_state,
                        n_iter_no_change=config.get('n_iter_no_change', 10),
                        validation_fraction=config.get('validation_fraction', 0.1)
                    )
                    model = IncrementalTrainingModel(
                        model_type=model_type,
                        estimator=estimator,
                        is_classifier=False,
                        imputer=dependencies['SimpleImputer'](strategy='median'),
                        scaler=dependencies['StandardScaler'](),
                        is_incremental=False
                    )
                    logger.info(f"{model_type} 模型初始化完成（梯度提升回归器）")
                    return model
            
            if algorithm == 'svm':
                if is_classifier:
                    estimator = dependencies['SVC'](
                        kernel=config.get('kernel', 'rbf'),
                        C=config.get('C', 1.0),
                        gamma=config.get('gamma', 'scale'),
                        random_state=random_state,
                        probability=True,
                        cache_size=config.get('cache_size', 500)
                    )
                    classes = config.get('classes', [-1, 0, 1])
                    if np is not None:
                        classes = np.array(classes, dtype=np.int32)
                    model = IncrementalTrainingModel(
                        model_type=model_type,
                        estimator=estimator,
                        is_classifier=True,
                        classes=classes,
                        imputer=dependencies['SimpleImputer'](strategy='median'),
                        scaler=dependencies['StandardScaler'](),
                        is_incremental=False
                    )
                    logger.info(f"{model_type} 模型初始化完成（SVM分类器）")
                    return model
                else:
                    estimator = dependencies['SVR'](
                        kernel=config.get('kernel', 'rbf'),
                        C=config.get('C', 1.0),
                        gamma=config.get('gamma', 'scale'),
                        cache_size=config.get('cache_size', 500)
                    )
                    model = IncrementalTrainingModel(
                        model_type=model_type,
                        estimator=estimator,
                        is_classifier=False,
                        imputer=dependencies['SimpleImputer'](strategy='median'),
                        scaler=dependencies['StandardScaler'](),
                        is_incremental=False
                    )
                    logger.info(f"{model_type} 模型初始化完成（SVM回归器）")
                    return model
            
            if algorithm == 'sgd' or algorithm == 'linear':
                alpha = float(config.get('alpha', 1e-4))
                learning_rate = float(config.get('learning_rate', 0.01))
                
                if is_classifier:
                    sgd_classifier = dependencies['SGDClassifier']
                    if not sgd_classifier:
                        raise ImportError("SGDClassifier 不可用")

                    estimator = sgd_classifier(
                        loss=config.get('loss', 'log_loss'),
                        penalty=config.get('penalty', 'l2'),
                        alpha=alpha,
                        learning_rate=config.get('sgd_schedule', 'constant'),
                        eta0=learning_rate,
                        random_state=random_state,
                        max_iter=1,
                        warm_start=True
                    )

                    classes = config.get('classes', [-1, 0, 1])
                    if np is not None:
                        classes = np.array(classes, dtype=np.int32)

                    model = IncrementalTrainingModel(
                        model_type=model_type,
                        estimator=estimator,
                        is_classifier=True,
                        classes=classes,
                        imputer=dependencies['SimpleImputer'](strategy='median'),
                        scaler=dependencies['StandardScaler'](),
                        is_incremental=True
                    )
                    logger.info(f"{model_type} 模型初始化完成（SGD分类器）")
                    return model

                if is_regressor:
                    sgd_regressor = dependencies['SGDRegressor']
                    if not sgd_regressor:
                        raise ImportError("SGDRegressor 不可用")

                    estimator = sgd_regressor(
                        loss=config.get('loss', 'squared_error'),
                        penalty=config.get('penalty', 'l2'),
                        alpha=alpha,
                        learning_rate=config.get('sgd_schedule', 'invscaling'),
                        eta0=learning_rate,
                        random_state=random_state,
                        max_iter=1,
                        warm_start=True
                    )

                    model = IncrementalTrainingModel(
                        model_type=model_type,
                        estimator=estimator,
                        is_classifier=False,
                        imputer=dependencies['SimpleImputer'](strategy='median'),
                        scaler=dependencies['StandardScaler'](),
                        is_incremental=True
                    )
                    logger.info(f"{model_type} 模型初始化完成（SGD回归器）")
                    return model

            raise ValueError(f"不支持的算法类型: {algorithm}，支持的算法: sgd, xgboost, lightgbm, random_forest, gradient_boosting, svm")

        except Exception as e:
            logger.error(f"初始化模型失败: {e}")
            raise

    def _train_epoch(self, model, training_data: Dict[str, Any], epoch: int,
                     batch_size: int, config: Dict[str, Any]) -> float:
        """
        训练一个epoch
        """
        try:
            features = training_data.get('features')
            targets = training_data.get('targets')

            if isinstance(model, IncrementalTrainingModel):
                if features is None or targets is None or len(features) == 0:
                    raise ValueError("训练数据为空，无法执行增量训练")

                if len(features) != len(targets):
                    raise ValueError("训练特征/标签长度不一致,拒绝训练")
                if not getattr(model, 'is_incremental', True):
                    # 非增量整集fit一次:逐batch refit只学最后一批
                    return float(model.fit(features, targets))
                losses: List[float] = []
                for batch_features, batch_targets in self._iterate_batches(features, targets, batch_size):
                    batch_loss = model.partial_fit(batch_features, batch_targets)
                    losses.append(batch_loss)

                if not losses:
                    return None  # 无batch不编loss=1.0假训练

                if np is not None:
                    return float(np.mean(losses))
                return sum(losses) / len(losses)

            logger.warning(f"模型未迁移到增量训练，无法计算真实损失。请迁移模型以获取准确结果。")
            return None

        except Exception as e:
            logger.error(f"训练epoch失败: {e}")
            return None

    def _iterate_batches(self, features: Any, targets: Any, batch_size: int):
        """将训练数据按批次迭代输出"""
        if batch_size <= 0:
            batch_size = 32

        if np is not None:
            feature_array = np.asarray(features)
            target_array = np.asarray(targets)
        else:
            feature_array = features
            target_array = targets

        total = len(feature_array)
        for start in range(0, total, batch_size):
            end = min(start + batch_size, total)
            yield feature_array[start:end], target_array[start:end]

    def evaluate_model(self, task_id: str, model, training_data: Dict[str, Any],
                       config: Dict[str, Any]) -> Dict[str, Any]:
        """
        评估模型

        Args:
            task_id: 任务ID
            model: 模型对象
            training_data: 训练数据
            config: 评估配置

        Returns:
            评估指标字典
        """
        try:
            self.log_training_event(task_id, "INFO", "开始模型评估")
            evaluation_features = training_data.get('val_features')
            evaluation_targets = training_data.get('val_targets')
            evaluation_returns = training_data.get('val_future_returns')

            evaluation_scope = 'out_of_sample'
            if evaluation_features is None or len(evaluation_features) == 0:
                # 验证集为空回退训练集: 样本内评估必须明示, 不得冒充验证
                evaluation_scope = 'in_sample'
                evaluation_features = training_data.get('train_features')
                evaluation_targets = training_data.get('train_targets')
                evaluation_returns = training_data.get('train_future_returns')

            metrics: Dict[str, Any] = {
                'evaluated_at': datetime.now().isoformat(),
                'validation_samples': int(len(evaluation_features) if evaluation_features is not None else 0),
                'training_source': training_data.get('source'),
                'evaluation_scope': evaluation_scope,
            }

            if evaluation_features is not None and evaluation_targets is not None \
                    and len(evaluation_features) != len(evaluation_targets):
                raise ValueError("评估特征/标签长度不一致")
            if evaluation_returns is not None and evaluation_features is not None \
                    and len(evaluation_returns) != len(evaluation_features):
                raise ValueError("评估特征/收益长度不一致")
            if isinstance(model, IncrementalTrainingModel) and evaluation_features is not None \
                    and len(evaluation_features) > 0:
                predictions = model.predict(evaluation_features)
                if len(predictions) != len(evaluation_features):
                    raise ValueError("预测长度与评估样本不一致")

                if model.is_classifier and sklearn_metrics:
                    accuracy_fn = getattr(sklearn_metrics, 'accuracy_score', None)
                    precision_fn = getattr(sklearn_metrics, 'precision_score', None)
                    recall_fn = getattr(sklearn_metrics, 'recall_score', None)
                    f1_fn = getattr(sklearn_metrics, 'f1_score', None)

                    if accuracy_fn:
                        metrics['accuracy'] = float(accuracy_fn(evaluation_targets, predictions))
                    if precision_fn:
                        metrics['precision'] = float(precision_fn(evaluation_targets, predictions, average='macro', zero_division=0))
                    if recall_fn:
                        metrics['recall'] = float(recall_fn(evaluation_targets, predictions, average='macro', zero_division=0))
                    if f1_fn:
                        metrics['f1_score'] = float(f1_fn(evaluation_targets, predictions, average='macro', zero_division=0))
                elif not model.is_classifier and sklearn_metrics:
                    mse_fn = getattr(sklearn_metrics, 'mean_squared_error', None)
                    mae_fn = getattr(sklearn_metrics, 'mean_absolute_error', None)
                    if mse_fn:
                        metrics['mse'] = float(mse_fn(evaluation_targets, predictions))
                    if mae_fn:
                        metrics['mae'] = float(mae_fn(evaluation_targets, predictions))

                cost_metrics = self._calculate_cost_adjusted_metrics(
                    model,
                    evaluation_features,
                    evaluation_returns,
                    config
                )
                metrics.update(cost_metrics)
                if evaluation_returns is not None and len(evaluation_returns) == len(predictions):
                    walk_returns = self._compute_signal_returns(model, predictions, evaluation_returns)
                    walk_metrics = self._compute_walkforward_statistics(walk_returns, horizon=int(config.get('prediction_horizon', (config.get('data',{}) or {}).get('prediction_horizon',1)) or 1))
                    if walk_metrics:
                        # walk_forward 为信号毛收益未扣成本, 与净收益同框须标注口径
                        walk_metrics = {**walk_metrics, 'basis': 'gross', 'costs_included': False}
                        metrics['walk_forward'] = walk_metrics
            else:
                metrics['error'] = 'model_not_incremental_or_no_evaluation_data'
                metrics['degraded'] = True

            _metric_keys = {'accuracy', 'precision', 'recall', 'f1_score', 'mse', 'mae'}
            if not (_metric_keys & set(metrics)) and 'error' not in metrics:
                metrics['error'] = 'no_evaluation_metrics_computed'
                metrics['degraded'] = True
            metadata = training_data.get('training_metadata') or {}
            if metadata:
                metrics['validation_curve'] = metadata.get('val_history', [])
                metrics['best_val_loss'] = metadata.get('best_val_loss')

            self.log_training_event(task_id, "INFO", f"模型评估完成: {metrics}")
            return metrics

        except Exception as e:
            logger.error(f"评估模型失败: {e}")
            return {
                'error': str(e),
                'degraded': True,
                'evaluated_at': datetime.now().isoformat()
            }

    def save_model(self, task_id: str, model, model_type: str,
                   metrics: Dict[str, Any], config: Dict[str, Any]) -> str:
        """
        保存模型

        Args:
            task_id: 任务ID
            model: 模型对象
            model_type: 模型类型
            metrics: 性能指标
            config: 模型配置

        Returns:
            模型文件路径
        """
        try:
            # 生成模型文件名
            import uuid as _uuid, copy as _copy
            model_type = self._safe_name(model_type, "model_type")
            task_id = self._safe_name(task_id, "task_id")
            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            model_filename = f"{model_type}_{task_id}_{timestamp}_{_uuid.uuid4().hex[:8]}.pkl"
            Path(self._model_storage_path).mkdir(parents=True, exist_ok=True)
            model_path = self._inside(self._model_storage_path,
                                      Path(self._model_storage_path) / model_filename)
            metrics = _copy.deepcopy(metrics)
            config = _copy.deepcopy(config)

            # 这里应该保存实际的模型
            # 目前只保存元数据
            model_metadata = {
                'model_type': model_type,
                'task_id': task_id,
                'metrics': metrics,
                'config': config,
                'saved_at': datetime.now().isoformat()
            }

            _tmp_path=str(model_path)+f'.{__import__("os").getpid()}.{__import__("uuid").uuid4().hex}.tmp'
            with open(_tmp_path, 'wb') as f:
                pickle.dump({
                    'model': model,
                    'metadata': model_metadata
                }, f)

            self.log_training_event(task_id, "INFO", f"模型已保存: {model_path}")
            import os as _os; _os.replace(_tmp_path, model_path)
            return str(model_path)

        except Exception as e:
            logger.error(f"保存模型失败: {e}")
            raise

    def cancel_training(self, task_id: str) -> bool:
        """
        取消训练任务

        Args:
            task_id: 任务ID

        Returns:
            是否成功取消
        """
        try:
            with self._task_lock:
                if task_id not in self._training_tasks:
                    raise ValueError(f"任务不存在: {task_id}")

                task = self._training_tasks[task_id]
                if task['status'] not in [TrainingTaskStatus.PENDING.value,
                                          TrainingTaskStatus.PREPARING.value,
                                          TrainingTaskStatus.TRAINING.value,
                                          TrainingTaskStatus.EVALUATING.value]:
                    raise ValueError(f"任务状态不允许取消: {task['status']}")
                _was_pending = task['status'] == TrainingTaskStatus.PENDING.value
                task['cancel_requested'] = True
            if _was_pending:
                self.update_task_status(task_id, TrainingTaskStatus.CANCELLED)
                self.log_training_event(task_id, "INFO", "训练任务已取消(未启动)")
            else:
                # 运行中只请求取消, 线程在检查点真停后落 CANCELLED
                self.log_training_event(task_id, "INFO", "训练取消已请求,等待线程检查点停止")
            logger.info(f"训练取消已请求: {task_id}")
            return True

        except Exception as e:
            logger.error(f"取消训练任务失败: {e}")
            return False

    def delete_training_task(self, task_id: str) -> bool:
        """
        删除训练任务

        Args:
            task_id: 任务ID

        Returns:
            是否成功删除
        """
        try:
            with self._task_lock:
                if task_id not in self._training_tasks:
                    raise ValueError(f"任务不存在: {task_id}")

                task = self._training_tasks[task_id]
                if task['status'] in (TrainingTaskStatus.PENDING.value,
                        TrainingTaskStatus.PREPARING.value, TrainingTaskStatus.TRAINING.value,
                        TrainingTaskStatus.EVALUATING.value):
                    raise ValueError("活跃任务不能删除，请先取消并等待终态")
            # DB 先删成功才删内存/发事件,防重启复活
            if self._database_service:
                with self._database_service.get_connection("strategy_sqlite") as conn:
                    cursor = conn.cursor()
                    cursor.execute("DELETE FROM training_tasks WHERE task_id = ?", (task_id,))
                    cursor.execute("DELETE FROM training_logs WHERE training_task_id = ?", (task_id,))
                    conn.commit()
            with self._task_lock:
                self._training_tasks.pop(task_id, None)

            self._event_bus.publish("training.task.deleted", task_id=task_id)

            logger.info(f"训练任务已删除: {task_id}")
            return True

        except Exception as e:
            logger.error(f"删除训练任务失败: {e}")
            return False

    def get_training_progress(self, task_id: str) -> Optional[Dict[str, Any]]:
        """
        获取训练进度

        Args:
            task_id: 任务ID

        Returns:
            进度信息字典
        """
        task = self.get_training_task(task_id)
        if not task:
            return None

        return {
            'task_id': task_id,
            'status': task['status'],
            'progress': task['progress'],
            'error_message': task.get('error_message'),
            'started_at': task.get('started_at'),
            'updated_at': task.get('updated_at')
        }

    def get_training_logs(self, task_id: Optional[str] = None, limit: int = 200) -> List[Dict[str, Any]]:
        limit = __import__('core.limit_validation',fromlist=['validate_limit']).validate_limit(limit)
        """
        获取训练日志

        Args:
            task_id: 可选的任务ID，用于筛选
            limit: 返回的最大日志条数

        Returns:
            日志列表，按时间倒序
        """
        try:
            query = """
                SELECT training_task_id, log_level, log_message, log_data_json, created_at
                FROM training_logs
            """
            params: List[Any] = []
            if task_id:
                query += " WHERE training_task_id = ?"
                params.append(task_id)
            query += " ORDER BY log_id DESC LIMIT ?"
            params.append(limit)

            if self._database_service:
                with self._database_service.get_connection("strategy_sqlite") as conn:
                    cursor = conn.cursor()
                    cursor.execute(query, tuple(params))
                    rows = cursor.fetchall()
            else:
                logger.error("DatabaseService不可用，无法获取训练日志")
                return []

            logs: List[Dict[str, Any]] = []
            for row in rows:
                logs.append({
                    'training_task_id': row[0],
                    'log_level': row[1],
                    'log_message': row[2],
                    'log_data': (__import__('core.strict_json', fromlist=['strict_json_loads']).strict_json_loads(row[3]) if isinstance(row[3], str) else row[3]) if row[3] else None,
                    'created_at': row[4]
                })
            return logs
        except Exception as e:
            logger.error(f"获取训练日志失败: {e}")
            return []