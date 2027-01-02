"""
预测准确性跟踪服务

提供完整的预测结果记录和准确性跟踪功能，包括：
- 预测结果记录
- 准确性计算
- 准确性统计和分析
"""

from loguru import logger
from typing import Dict, List, Optional, Any
from datetime import datetime, timedelta
from pathlib import Path
import json
import threading
from enum import Enum

from .base_service import BaseService
from ..containers import ServiceContainer, get_service_container
from ..events import EventBus, get_event_bus


class PredictionType(Enum):
    """预测类型"""
    PATTERN = "pattern"      # 形态预测
    TREND = "trend"         # 趋势预测
    PRICE = "price"         # 价格预测
    SENTIMENT = "sentiment" # 情绪预测



def _pt_parse_time(v, name, *, required=False):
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

def _pt_strict_dict(v, name):
    from core.strict_json import strict_json_loads as _sj, reject_nonfinite_values as _rnf
    if v is None or (isinstance(v, str) and not v.strip()):
        raise ValueError(f'{name}缺失/空JSON拒绝')
    _out = _sj(v) if isinstance(v, str) else v
    if not isinstance(_out, dict):
        raise ValueError(f'{name}须dict')
    _rnf(_out)
    return __import__('copy').deepcopy(_out)

def _pt_unit(v, name):
    import math as _m
    if isinstance(v, bool) or not isinstance(v, (int, float)) \
            or not _m.isfinite(v) or not (0.0 <= v <= 1.0):
        raise ValueError(f'{name}须有限非bool [0,1]: {v!r}')
    return float(v)

class PredictionTrackingService(BaseService):
    """预测准确性跟踪服务"""

    def __init__(self, service_container: Optional[ServiceContainer] = None,
                 event_bus: Optional[EventBus] = None):
        """
        初始化预测跟踪服务

        Args:
            service_container: 服务容器
            event_bus: 事件总线
        """
        super().__init__(event_bus)
        self._service_container = service_container or get_service_container()

        # 预测记录管理
        self._prediction_records: Dict[str, Dict[str, Any]] = {}
        self._record_lock = threading.RLock()

        # 准确性统计缓存
        self._accuracy_statistics: Dict[str, Dict[str, Any]] = {}
        self._statistics_lock = threading.RLock()

        # 数据库服务（延迟获取）
        self._database_service = None

        logger.info("PredictionTrackingService initialized")

    def _do_initialize(self) -> None:
        """执行具体的初始化逻辑"""
        try:
            logger.info("Initializing PredictionTrackingService...")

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

            # 加载现有记录和统计，保证重启后状态一致
            self._load_existing_records()
            self._load_existing_statistics()

            logger.info("PredictionTrackingService initialized successfully")

        except Exception as e:
            logger.error(f"PredictionTrackingService初始化失败: {e}")
            raise

    def _initialize_database_tables(self) -> None:
        """初始化数据库表结构"""
        try:
            if self._database_service:
                # 使用DatabaseService创建表（使用strategy_sqlite数据库）
                with self._database_service.get_connection("strategy_sqlite") as conn:
                    self._create_prediction_records_table(conn)
                    self._create_accuracy_statistics_table(conn)
            else:
                logger.error("DatabaseService不可用，无法初始化预测跟踪表")
                raise RuntimeError("DatabaseService不可用，无法初始化预测跟踪表")

            logger.info("数据库表初始化完成")
        except Exception as e:
            logger.error(f"数据库表初始化失败: {e}")
            raise

    def _create_prediction_records_table(self, conn) -> None:
        """创建预测记录表"""
        try:
            cursor = conn.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS prediction_records (
                    record_id TEXT PRIMARY KEY,
                    model_version_id TEXT NOT NULL,
                    prediction_type TEXT NOT NULL,
                    prediction_time TIMESTAMP NOT NULL,
                    prediction_result_json TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    actual_result_json TEXT,
                    accuracy REAL,
                    calculated_at TIMESTAMP,
                    FOREIGN KEY (model_version_id) REFERENCES model_versions(version_id)
                )
            """)
            
            # 创建索引以提高查询性能
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_prediction_records_model_version 
                ON prediction_records(model_version_id)
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_prediction_records_type_time 
                ON prediction_records(prediction_type, prediction_time)
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_prediction_records_time 
                ON prediction_records(prediction_time)
            """)
            
            conn.commit()
            logger.debug("prediction_records表创建成功")
        except Exception as e:
            logger.error(f"创建prediction_records表失败: {e}")
            raise

    def _create_accuracy_statistics_table(self, conn) -> None:
        """创建准确性统计表"""
        try:
            cursor = conn.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS accuracy_statistics (
                    stat_id TEXT PRIMARY KEY,
                    model_version_id TEXT NOT NULL,
                    prediction_type TEXT NOT NULL,
                    time_period TEXT NOT NULL,
                    total_predictions INTEGER DEFAULT 0,
                    correct_predictions INTEGER DEFAULT 0,
                    accuracy_rate REAL DEFAULT 0.0,
                    avg_confidence REAL DEFAULT 0.0,
                    calculated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (model_version_id) REFERENCES model_versions(version_id),
                    UNIQUE(model_version_id, prediction_type, time_period)
                )
            """)
            
            # 创建索引
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_accuracy_statistics_model_version 
                ON accuracy_statistics(model_version_id)
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_accuracy_statistics_type_period 
                ON accuracy_statistics(prediction_type, time_period)
            """)
            
            conn.commit()
            logger.debug("accuracy_statistics表创建成功")
        except Exception as e:
            logger.error(f"创建accuracy_statistics表失败: {e}")
            raise

    def _make_stat_key(self, model_version_id: str, prediction_type: str, time_period: str) -> str:
        """生成统计缓存的唯一键"""
        _parts=[str(model_version_id or ''),str(prediction_type or ''),str(time_period or '')]
        return '|'.join(f"{len(x)}:{x}" for x in _parts)  # 长度前缀防下划线拼接串号

    def _load_existing_statistics(self) -> None:
        """加载准确性统计:域/勾稽校验坏行隔离,LIMIT探截断标degraded。"""
        self._statistics_truncated = False
        self._statistics_dropped = 0
        self._statistics_degraded = False
        try:
            if self._database_service:
                with self._database_service.get_connection("strategy_sqlite") as conn:
                    cursor = conn.cursor()
                    cursor.execute("SELECT * FROM accuracy_statistics LIMIT 10001")
                    rows = cursor.fetchall()
                    self._statistics_truncated = len(rows) > 10000
                    self._statistics_degraded = self._statistics_truncated
                    rows = rows[:10000]
                    _types = {e.value for e in PredictionType}
                    for row in rows:
                        try:
                            if len(row) < 9:
                                raise ValueError('统计行列数不足')
                            for _idx, _name in ((0, 'stat_id'), (1, 'model_version_id'),
                                                (3, 'time_period')):
                                if not isinstance(row[_idx], str) or not row[_idx].strip():
                                    raise ValueError(f'{_name}须非空字符串')
                            if row[2] not in _types:
                                raise ValueError(f'prediction_type非法: {row[2]!r}')
                            for _idx, _name in ((4, 'total_predictions'),
                                                (5, 'correct_predictions')):
                                if isinstance(row[_idx], bool) \
                                        or not isinstance(row[_idx], int) or row[_idx] < 0:
                                    raise ValueError(f'{_name}须非负整数: {row[_idx]!r}')
                            if row[5] > row[4]:
                                raise ValueError('correct_predictions超过total_predictions')
                            _acc = _pt_unit(row[6], 'accuracy_rate')
                            if row[4] > 0 and abs(_acc - row[5] / row[4]) > 1e-6:
                                raise ValueError('accuracy_rate与correct/total不一致')
                            if row[4] == 0 and _acc != 0.0:
                                raise ValueError('零样本accuracy_rate须0')
                            _conf = _pt_unit(row[7], 'avg_confidence')
                            _pt_parse_time(row[8], 'calculated_at')
                            stat_key = self._make_stat_key(row[1], row[2], row[3])
                            if stat_key in self._accuracy_statistics:
                                raise ValueError(f'准确性统计重复键: {stat_key}')
                            self._accuracy_statistics[stat_key] = {
                                'stat_id': row[0],
                                'model_version_id': row[1],
                                'prediction_type': row[2],
                                'time_period': row[3],
                                'total_predictions': row[4],
                                'correct_predictions': row[5],
                                'accuracy_rate': _acc,
                                'avg_confidence': _conf,
                                'calculated_at': row[8]
                            }
                        except Exception as _e:
                            self._statistics_dropped += 1
                            self._statistics_degraded = True
                            logger.warning(f"准确性统计坏行隔离: {_e}")
            else:
                logger.error("DatabaseService不可用，无法加载准确性统计")
                raise RuntimeError("DatabaseService不可用，无法加载准确性统计")
            logger.info(f"加载了 {len(self._accuracy_statistics)} 个现有准确性统计")
        except Exception as e:
            self._statistics_load_failed = True
            logger.warning(f"加载现有准确性统计失败: {e}")

    def _load_existing_records(self, limit: int = 500) -> None:
        """加载预测记录:strict JSON+域/时间/结算一致性,坏行隔离,
        LIMIT+1探截断标truncated/degraded不静默截断。"""
        limit = __import__('core.limit_validation',fromlist=['validate_limit']).validate_limit(limit)
        self._records_truncated = False
        self._records_dropped = 0
        self._records_degraded = False
        try:
            if self._database_service:
                with self._database_service.get_connection("strategy_sqlite") as conn:
                    cursor = conn.cursor()
                    cursor.execute("""
                        SELECT record_id, model_version_id, prediction_type, prediction_time,
                               prediction_result_json, confidence, actual_result_json, accuracy, calculated_at
                        FROM prediction_records
                        ORDER BY prediction_time DESC
                        LIMIT ?
                    """, (limit + 1,))
                    rows = cursor.fetchall()
            else:
                logger.error("DatabaseService不可用，无法加载历史预测记录")
                raise RuntimeError("DatabaseService不可用，无法加载历史预测记录")
            self._records_truncated = len(rows) > limit
            self._records_degraded = self._records_truncated
            rows = rows[:limit]
            _types = {e.value for e in PredictionType}
            with self._record_lock:
                for row in rows:
                    try:
                        if len(row) < 9:
                            raise ValueError('预测记录行列数不足')
                        record_id = row[0]
                        if not isinstance(record_id, str) or not record_id.strip():
                            raise ValueError(f'record_id非法: {record_id!r}')
                        if record_id in self._prediction_records:
                            raise ValueError(f'预测记录重复id: {record_id}')
                        if not isinstance(row[1], str) or not row[1].strip():
                            raise ValueError(f'model_version_id非法: {row[1]!r}')
                        if row[2] not in _types:
                            raise ValueError(f'prediction_type非法: {row[2]!r}')
                        _pred_time = _pt_parse_time(row[3], 'prediction_time', required=True)
                        _pred = _pt_strict_dict(row[4], 'prediction_result')
                        _conf = _pt_unit(row[5], 'confidence')
                        _actual = None
                        if row[6] is not None:
                            _actual = _pt_strict_dict(row[6], 'actual_result')
                        _acc = None if row[7] is None else _pt_unit(row[7], 'accuracy')
                        _calc = _pt_parse_time(row[8], 'calculated_at')
                        if _actual is None:
                            if _acc is not None or _calc is not None:
                                raise ValueError('未结算不得带accuracy/calculated_at')
                        else:
                            if _calc is None:
                                raise ValueError('已结算须calculated_at')
                            if (_calc.tzinfo is None) != (_pred_time.tzinfo is None) \
                                    or _calc < _pred_time:
                                raise ValueError('calculated_at早于prediction_time')
                            _p_ids = [_pred[k] for k in ('symbol', 'code', 'stock_code', 'ts_code')
                                      if _pred.get(k) is not None]
                            _a_ids = [_actual[k] for k in ('symbol', 'code', 'stock_code', 'ts_code')
                                      if _actual.get(k) is not None]
                            if _p_ids and _a_ids:
                                from core.symbol_identity import identity_conflict as _idc
                                if _idc(_p_ids + _a_ids):
                                    raise ValueError('prediction/actual身份串号')
                        self._prediction_records[record_id] = {
                            'record_id': record_id,
                            'model_version_id': row[1],
                            'prediction_type': row[2],
                            'prediction_time': row[3],
                            'prediction_result': _pred,
                            'confidence': _conf,
                            'actual_result': _actual,
                            'accuracy': _acc,
                            'calculated_at': row[8]
                        }
                    except Exception as _e:
                        self._records_dropped += 1
                        self._records_degraded = True
                        logger.warning(f"预测记录坏行隔离: {_e}")
            logger.info(f"加载了 {len(self._prediction_records)} 条历史预测记录")
        except Exception as e:
            self._records_load_failed = True
            logger.warning(f"加载历史预测记录失败: {e}")

    def record_prediction(self, model_version_id: str, prediction_type: str,
                         prediction_result: Dict[str, Any],
                         confidence: float) -> str:
        """
        记录预测结果

        Args:
            model_version_id: 模型版本ID
            prediction_type: 预测类型
            prediction_result: 预测结果字典
            confidence: 置信度

        Returns:
            记录ID
        """
        import math as _m
        if not str(model_version_id or '').strip() or not str(prediction_type or '').strip() or not isinstance(prediction_result,dict):
            raise ValueError('model/type/result非法')
        if isinstance(confidence,bool) or not isinstance(confidence,(int,float)) or not _m.isfinite(confidence) or not (0<=confidence<=1):
            raise ValueError('confidence须有限[0,1]')
        if prediction_type not in {e.value for e in PredictionType}:
            raise ValueError(f'prediction_type非法: {prediction_type!r}')
        __import__('core.strict_json', fromlist=['reject_nonfinite_values']).reject_nonfinite_values(prediction_result)
        try:
            import uuid
            record_id = str(uuid.uuid4())

            record_data = {
                'record_id': record_id,
                'model_version_id': model_version_id,
                'prediction_type': prediction_type,
                'prediction_time': datetime.now().isoformat(),
                'prediction_result': prediction_result,
                'confidence': confidence,
                'actual_result': None,
                'accuracy': None,
                'calculated_at': None
            }

            record_data['prediction_result']=__import__('copy').deepcopy(prediction_result)
            self._save_prediction_to_database(record_data)
            with self._record_lock:
                self._prediction_records[record_id] = record_data
                while len(self._prediction_records) > 5000:
                    _old=next((k for k,v in self._prediction_records.items() if v.get('actual_result') is not None), None)
                    if _old is None:
                        _old=next(iter(self._prediction_records))  # 未结算也硬上限防无界增长
                        self._unsettled_evicted=getattr(self,'_unsettled_evicted',0)+1
                    self._prediction_records.pop(_old)

            # 发布事件
            self._event_bus.publish("prediction.recorded",
                                    record_id=record_id,
                                    model_version_id=model_version_id,
                                    prediction_type=prediction_type)

            logger.debug(f"记录预测结果: {record_id}")
            return record_id

        except Exception as e:
            logger.error(f"记录预测结果失败: {e}")
            raise

    def _save_prediction_to_database(self, record_data: Dict[str, Any]) -> None:
        """保存预测记录到数据库"""
        try:
            if self._database_service:
                with self._database_service.get_connection("strategy_sqlite") as conn:
                    cursor = conn.cursor()
                    cursor.execute("""
                        INSERT INTO prediction_records 
                        (record_id, model_version_id, prediction_type, prediction_time,
                         prediction_result_json, confidence, actual_result_json, accuracy, calculated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        record_data['record_id'],
                        record_data['model_version_id'],
                        record_data['prediction_type'],
                        record_data['prediction_time'],
                        json.dumps(record_data['prediction_result'], allow_nan=False),
                        record_data['confidence'],
                        json.dumps(record_data['actual_result'], allow_nan=False) if record_data['actual_result'] is not None else None,
                        record_data['accuracy'],
                        record_data['calculated_at']
                    ))
                    conn.commit()
            else:
                logger.error("DatabaseService不可用，无法保存预测记录")
                raise RuntimeError("DatabaseService不可用，无法保存预测记录")
        except Exception as e:
            logger.error(f"保存预测记录到数据库失败: {e}")
            raise

    def update_accuracy(self, record_id: str, actual_result: Dict[str, Any]) -> float:
        """
        更新预测准确性

        Args:
            record_id: 记录ID
            actual_result: 实际结果

        Returns:
            计算出的准确性
        """
        try:
            with self._record_lock:
                if record_id not in self._prediction_records:
                    raise ValueError(f"预测记录不存在: {record_id}")

                record = self._prediction_records[record_id]
                if record.get('actual_result') is not None:
                    return record.get('accuracy')  # 已结算(含未评估)幂等,防换actual刷准确率
                record['actual_result'] = actual_result

                # 计算准确性
                accuracy = self._calculate_accuracy(
                    record['prediction_result'],
                    actual_result,
                    record['prediction_type']
                )
                record['accuracy'] = accuracy
                record['calculated_at'] = datetime.now().isoformat()

                try:
                    self._update_prediction_accuracy_in_database(record_id, actual_result, accuracy)
                    if getattr(self,'_statistics_load_failed',False): raise RuntimeError('统计加载失败禁止回写覆盖')
                    self._update_statistics(record)
                except Exception:
                    with self._record_lock:
                        record['actual_result']=None; record['accuracy']=None; record['calculated_at']=None
                    raise

            # 发布事件
            self._event_bus.publish("prediction.accuracy_updated",
                                    record_id=record_id,
                                    accuracy=accuracy)

            logger.debug(f"更新预测准确性: {record_id} -> {accuracy}")
            return accuracy

        except Exception as e:
            logger.error(f"更新预测准确性失败: {e}")
            raise

    def _calculate_accuracy(self, prediction_result: Dict[str, Any],
                            actual_result: Dict[str, Any],
                            prediction_type: str) -> float:
        """
        计算预测准确性

        Args:
            prediction_result: 预测结果
            actual_result: 实际结果
            prediction_type: 预测类型

        Returns:
            准确性（0-1之间）
        """
        try:
            if prediction_type == PredictionType.PATTERN.value:
                # 形态预测：比较方向
                pred_direction = prediction_result.get('direction')
                actual_direction = actual_result.get('direction')
                if not pred_direction or not actual_direction: return None
                return 1.0 if pred_direction == actual_direction else 0.0

            elif prediction_type == PredictionType.TREND.value:
                # 趋势预测：比较趋势方向
                pred_trend = prediction_result.get('trend')
                actual_trend = actual_result.get('trend')
                if not pred_trend or not actual_trend: return None
                return 1.0 if pred_trend == actual_trend else 0.0

            elif prediction_type == PredictionType.PRICE.value:
                # 价格预测：计算价格误差
                pred_price = prediction_result.get('price')
                actual_price = actual_result.get('price')
                import math as _m
                if (isinstance(pred_price,bool) or isinstance(actual_price,bool)
                    or not isinstance(pred_price,(int,float)) or not isinstance(actual_price,(int,float))
                    or not _m.isfinite(pred_price) or not _m.isfinite(actual_price)
                    or pred_price <= 0 or actual_price <= 0):
                    return None
                error = abs(pred_price - actual_price) / actual_price
                # 误差越小，准确性越高（误差5%以内算准确）
                return max(0.0, 1.0 - error * 2) if error <= 0.05 else 0.0

            else:
                # 默认：比较主要字段
                if not prediction_result or not actual_result: return None
                return 1.0 if prediction_result == actual_result else 0.0

        except Exception as e:
            logger.warning(f"计算准确性失败: {e}")
            return None

    def _update_prediction_accuracy_in_database(self, record_id: str,
                                               actual_result: Dict[str, Any],
                                               accuracy: float) -> None:
        """更新数据库中的预测准确性"""
        try:
            if self._database_service:
                with self._database_service.get_connection("strategy_sqlite") as conn:
                    cursor = conn.cursor()
                    cursor.execute("""
                        UPDATE prediction_records 
                        SET actual_result_json = ?, accuracy = ?, calculated_at = ?
                        WHERE record_id = ? AND actual_result_json IS NULL
                    """, (
                        json.dumps(actual_result, allow_nan=False),
                        accuracy,
                        datetime.now().isoformat(),
                        record_id
                    ))
                    if cursor.rowcount != 1:
                        conn.rollback(); raise ValueError(f"预测记录不存在或已结算: {record_id}")
                    conn.commit()
            else:
                logger.error("DatabaseService不可用，无法更新预测准确性")
                raise RuntimeError("DatabaseService不可用，无法更新预测准确性")
        except Exception as e:
            logger.error(f"更新数据库中的预测准确性失败: {e}")
            raise

    def _update_statistics(self, record: Dict[str, Any]) -> None:
        if record.get('accuracy') is None: return  # 未评估不入分母
        import math as _m
        _c=record.get('confidence'); _a=record.get('accuracy')
        if isinstance(_c,bool) or not isinstance(_c,(int,float)) or not _m.isfinite(_c) or not (0<=_c<=1) or isinstance(_a,bool) or not _m.isfinite(_a):
            raise ValueError('confidence/accuracy非法,统计不计数')
        """更新准确性统计"""
        try:
            model_version_id = record['model_version_id']
            prediction_type = record['prediction_type']
            
            # 确定时间周期（日/周/月）
            prediction_time = datetime.fromisoformat(record['prediction_time'])
            time_period = prediction_time.strftime('%Y-%m-%d')  # 按日统计
            
            stat_key = self._make_stat_key(model_version_id, prediction_type, time_period)
            import copy as _cp; _snap=_cp.deepcopy(self._accuracy_statistics.get(stat_key))
            
            with self._statistics_lock:
                if stat_key not in self._accuracy_statistics:
                    import uuid
                    stat_id = str(uuid.uuid4())
                    self._accuracy_statistics[stat_key] = {
                        'stat_id': stat_id,
                        'model_version_id': model_version_id,
                        'prediction_type': prediction_type,
                        'time_period': time_period,
                        'total_predictions': 0,
                        'correct_predictions': 0,
                        'accuracy_rate': 0.0,
                        'avg_confidence': 0.0,
                        'calculated_at': datetime.now().isoformat()
                    }
                
                stat = self._accuracy_statistics[stat_key]
                stat['total_predictions'] += 1
                
                if record['accuracy'] and record['accuracy'] > 0.5:  # 准确性大于50%算正确
                    stat['correct_predictions'] += 1
                
                # 重新计算准确率
                stat['accuracy_rate'] = stat['correct_predictions'] / stat['total_predictions'] if stat['total_predictions'] > 0 else 0.0
                
                # 更新平均置信度（简化计算）
                stat['avg_confidence'] = (stat['avg_confidence'] * (stat['total_predictions'] - 1) + record['confidence']) / stat['total_predictions']
                stat['calculated_at'] = datetime.now().isoformat()
            
            # 保存到数据库
            self._save_statistics_to_database(self._accuracy_statistics[stat_key])

        except Exception as e:
            with self._statistics_lock:
                if '_snap' in locals() and _snap is not None: self._accuracy_statistics[stat_key]=_snap
                elif 'stat_key' in locals(): self._accuracy_statistics.pop(stat_key,None)
            logger.error(f"更新统计失败: {e}"); raise

    def _save_statistics_to_database(self, stat_data: Dict[str, Any]) -> None:
        """保存统计到数据库"""
        try:
            if self._database_service:
                with self._database_service.get_connection("strategy_sqlite") as conn:
                    cursor = conn.cursor()
                    cursor.execute("""
                        INSERT OR REPLACE INTO accuracy_statistics 
                        (stat_id, model_version_id, prediction_type, time_period,
                         total_predictions, correct_predictions, accuracy_rate, avg_confidence, calculated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        stat_data['stat_id'],
                        stat_data['model_version_id'],
                        stat_data['prediction_type'],
                        stat_data['time_period'],
                        stat_data['total_predictions'],
                        stat_data['correct_predictions'],
                        stat_data['accuracy_rate'],
                        stat_data['avg_confidence'],
                        stat_data['calculated_at']
                    ))
                    conn.commit()
            else:
                logger.error("DatabaseService不可用，无法保存统计")
                raise RuntimeError("DatabaseService不可用，无法保存统计")
        except Exception as e:
            logger.error(f"保存统计到数据库失败: {e}")
            raise

    def get_accuracy_statistics(self, model_version_id: Optional[str] = None,
                               prediction_type: Optional[str] = None,
                               time_period: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        获取准确性统计

        Args:
            model_version_id: 可选的模型版本ID筛选
            prediction_type: 可选的预测类型筛选
            time_period: 可选的时间周期筛选

        Returns:
            统计列表
        """
        with self._statistics_lock:
            stats = list(self._accuracy_statistics.values())
            
            if model_version_id:
                stats = [s for s in stats if s['model_version_id'] == model_version_id]
            
            if prediction_type:
                stats = [s for s in stats if s['prediction_type'] == prediction_type]
            
            if time_period:
                stats = [s for s in stats if s['time_period'] == time_period]
            
            import copy as _cp; return _cp.deepcopy(stats)

    def get_accuracy_trend(self, model_version_id: str, prediction_type: str,
                          days: int = 30) -> List[Dict[str, Any]]:
        """
        获取准确性趋势

        Args:
            model_version_id: 模型版本ID
            prediction_type: 预测类型
            days: 天数

        Returns:
            趋势数据列表
        """
        try:
            end_date = datetime.now()
            start_date = end_date - timedelta(days=days)
            
            stats = self.get_accuracy_statistics(
                model_version_id=model_version_id,
                prediction_type=prediction_type
            )
            
            # 按时间排序
            trend_data = []
            for stat in stats:
                try:
                    stat_date = datetime.fromisoformat(stat['time_period'])
                    if start_date <= stat_date <= end_date:
                        trend_data.append({
                            'date': stat['time_period'],
                            'accuracy_rate': stat['accuracy_rate'],
                            'total_predictions': stat['total_predictions'],
                            'correct_predictions': stat['correct_predictions'],
                            'avg_confidence': stat['avg_confidence']
                        })
                except Exception:
                    continue
            
            # 按日期排序
            trend_data.sort(key=lambda x: x['date'])
            
            return trend_data

        except Exception as e:
            logger.error(f"获取准确性趋势失败: {e}")
            return []

    def get_prediction_records(self, model_version_id: Optional[str] = None,
                              prediction_type: Optional[str] = None,
                              limit: int = 100) -> List[Dict[str, Any]]:
        """
        获取预测记录

        Args:
            model_version_id: 可选的模型版本ID筛选
            prediction_type: 可选的预测类型筛选
            limit: 返回记录数限制

        Returns:
            预测记录列表
        """
        with self._record_lock:
            records = list(self._prediction_records.values())
            
            if model_version_id:
                records = [r for r in records if r['model_version_id'] == model_version_id]
            
            if prediction_type:
                records = [r for r in records if r['prediction_type'] == prediction_type]
            
            # 按时间倒序排序
            records.sort(key=lambda x: x['prediction_time'], reverse=True)
            
            return __import__('copy').deepcopy(records[:(limit if isinstance(limit,int) and not isinstance(limit,bool) and limit>0 else 0)])

