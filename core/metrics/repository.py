# core/metrics/repository.py
import math
import threading
from pathlib import Path
from typing import List, Tuple, Dict, Any, Optional
import datetime
import json
import time
from threading import Lock
from loguru import logger

from ..database.unified_sqlite_access import UnifiedSQLiteAccess


# 获取项目根目录的绝对路径
try:
    PROJECT_ROOT = Path(__file__).resolve().parents[2]
except IndexError:
    PROJECT_ROOT = Path.cwd()

DB_FILE = PROJECT_ROOT / "db" / "metrics.sqlite"  # 导入期不建目录,首次使用时建

class MetricsRepository:
    """
    指标数据仓储

    负责存储和检索系统性能指标数据，支持内存缓存和数据库持久化。
    """

    def __init__(self, db_path: str = "data/metrics.sqlite", cache_size: int = 1000):
        """
        初始化指标数据仓储

        Args:
            db_path: 数据库文件路径
            cache_size: 内存缓存大小
        """
        if isinstance(cache_size, bool) or not isinstance(cache_size, int) \
                or not (0 <= cache_size <= 1000000):
            raise ValueError(f"cache_size 须非负整数: {cache_size!r}")
        self.db_path = db_path
        self.cache_size = cache_size
        self.cache = {}
        self.lock = Lock()
        self._init_database()

    def _init_database(self):
        """初始化数据库表结构"""
        try:
            db = UnifiedSQLiteAccess.get_instance(self.db_path)
            with db.get_connection() as conn:
                cursor = conn.cursor()

                # 创建指标数据表
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS metrics (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        metric_name TEXT NOT NULL,
                        value REAL NOT NULL,
                        timestamp INTEGER NOT NULL,
                        category TEXT,
                        metadata TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                ''')

                # 创建索引
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_metrics_name_time ON metrics(metric_name, timestamp)')
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_metrics_category ON metrics(category)')

            logger.info("数据库初始化完成")

        except Exception as e:
            logger.error(f"数据库初始化失败: {e}")
            raise  # 坏路径不假成功构造,上抛由调用方处理

    @staticmethod
    def _valid_metric(metric_name, value) -> bool:
        return (isinstance(metric_name, str) and bool(metric_name.strip())
                and not isinstance(value, bool) and isinstance(value, (int, float))
                and math.isfinite(value))

    @staticmethod
    def _norm_name(metric_name) -> str:
        if not isinstance(metric_name, str) or not metric_name.strip():
            raise ValueError(f"metric_name 须非空字符串: {metric_name!r}")
        return metric_name.strip()

    @staticmethod
    def _norm_category(category):
        if category is None:
            return None
        if not isinstance(category, str):
            raise ValueError(f"category 须字符串或 None: {category!r}")
        return category.strip() or None

    @staticmethod
    def _valid_id(metric_id) -> bool:
        return not isinstance(metric_id, bool) and isinstance(metric_id, int) \
            and metric_id > 0

    def store_metric(self, metric_name: str, value: float, category: str = None, metadata: Dict = None) -> bool:
        """存储单个指标;成功 True/失败 False,NaN/bool/空名拒绝"""
        if not self._valid_metric(metric_name, value):
            logger.error(f"存储指标拒绝: name={metric_name!r} value={value!r}")
            return False
        try:
            timestamp = int(time.time())
            metadata_json = json.dumps(metadata) if metadata else None
            db = UnifiedSQLiteAccess.get_instance(self.db_path)
            with db.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "INSERT INTO metrics (metric_name, value, timestamp, category, metadata)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (metric_name.strip(), float(value), timestamp,
                     self._norm_category(category), metadata_json))
            return True
        except Exception as e:
            logger.error(f"存储指标失败: {e}")
            return False

    def update_metric(self, metric_id: int, value: float, metadata: Dict = None) -> bool:
        """更新单个指标"""
        if not self._valid_id(metric_id):
            logger.error(f"更新指标拒绝坏 id: {metric_id!r}")
            return False
        if not self._valid_metric("value", value):
            logger.error(f"更新指标拒绝坏值: {value!r}")
            return False
        try:
            timestamp = int(time.time())
            metadata_json = json.dumps(metadata) if metadata else None

            db = UnifiedSQLiteAccess.get_instance(self.db_path)
            with db.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute('''
                    UPDATE metrics
                    SET value = ?, timestamp = ?, metadata = ?
                    WHERE id = ?
                ''', (value, timestamp, metadata_json, metric_id))

                if cursor.rowcount > 0:
                    logger.debug(f"指标更新成功: id={metric_id}, value={value}")
                    return True
                else:
                    logger.warning(f"指标未找到: id={metric_id}")
                    return False

        except Exception as e:
            logger.error(f"更新指标失败: {e}")
            return False

    def delete_metric(self, metric_id: int) -> bool:
        """删除单个指标:id 须非 bool 正整数(True 不得删 id=1)。"""
        if not self._valid_id(metric_id):
            logger.error(f"删除指标拒绝坏 id: {metric_id!r}")
            return False
        try:
            db = UnifiedSQLiteAccess.get_instance(self.db_path)
            with db.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("DELETE FROM metrics WHERE id = ?", (metric_id,))

                if cursor.rowcount > 0:
                    logger.debug(f"指标删除成功: id={metric_id}")
                    return True
                else:
                    logger.warning(f"指标未找到: id={metric_id}")
                    return False

        except Exception as e:
            logger.error(f"删除指标失败: {e}")
            return False

    def query_metrics(self,
                      metric_name: str,
                      start_time: Optional[int] = None,
                      end_time: Optional[int] = None,
                      category: Optional[str] = None,
                      limit: int = 1000) -> List[Dict[str, Any]]:
        """
        查询指标数据

        Args:
            metric_name: 指标名称
            start_time: 开始时间戳
            end_time: 结束时间戳
            category: 指标分类
            limit: 返回记录数限制

        Returns:
            指标数据列表
        """
        from core.limit_validation import validate_limit
        limit = validate_limit(limit)  # 负 limit=全表,入口拒绝不吞成 []
        metric_name = self._norm_name(metric_name)
        category = self._norm_category(category)
        for _nm, _ts in (("start_time", start_time), ("end_time", end_time)):
            if _ts is not None and (isinstance(_ts, bool)
                                    or not isinstance(_ts, (int, float))
                                    or not math.isfinite(_ts) or _ts < 0):
                raise ValueError(f"{_nm} 须有限非负时间戳: {_ts!r}")
        if start_time is not None and end_time is not None and start_time > end_time:
            raise ValueError("start_time>end_time 倒置拒绝")
        try:
            db = UnifiedSQLiteAccess.get_instance(self.db_path)
            with db.get_connection() as conn:
                cursor = conn.cursor()

                query = "SELECT * FROM metrics WHERE metric_name = ?"
                params = [metric_name]

                if start_time is not None:
                    query += " AND timestamp >= ?"
                    params.append(start_time)

                if end_time is not None:
                    query += " AND timestamp <= ?"
                    params.append(end_time)

                if category is not None:
                    query += " AND category = ?"
                    params.append(category)

                query += " ORDER BY timestamp DESC LIMIT ?"
                params.append(limit)

                cursor.execute(query, params)
                rows = cursor.fetchall()

                columns = [desc[0] for desc in cursor.description]
                return [dict(zip(columns, row)) for row in rows]

        except Exception as e:
            logger.error(f"查询指标失败: {e}")
            return []

    def query_historical_data(self,
                              start_time: datetime.datetime,
                              end_time: datetime.datetime,
                              table: str = "resource_metrics_summary",
                              operation_name: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        查询历史数据

        Args:
            start_time: 开始时间
            end_time: 结束时间
            table: 数据表名
            operation_name: 操作名称

        Returns:
            历史数据列表
        """
        if table not in ("resource_metrics_summary", "app_metrics_summary"):
            raise ValueError(f"未知 table 拒绝裸返 []: {table!r}")
        if not isinstance(start_time, datetime.datetime) \
                or not isinstance(end_time, datetime.datetime) \
                or start_time > end_time:
            raise ValueError("start_time/end_time 须 datetime 且不倒置")
        try:
            start_timestamp = int(start_time.timestamp())
            end_timestamp = int(end_time.timestamp())

            if table == "resource_metrics_summary":
                # 查询系统资源数据
                cpu_data = self.query_metrics("cpu_usage", start_timestamp, end_timestamp, "system")
                memory_data = self.query_metrics("memory_usage", start_timestamp, end_timestamp, "system")
                disk_data = self.query_metrics("disk_usage", start_timestamp, end_timestamp, "system")

                # 合并数据
                result = []
                for cpu_item in cpu_data:
                    timestamp = cpu_item['timestamp']

                    # 查找对应时间的内存和磁盘数据
                    memory_value = next((m['value'] for m in memory_data if abs(m['timestamp'] - timestamp) < 60), None)
                    disk_value = next((d['value'] for d in disk_data if abs(d['timestamp'] - timestamp) < 60), None)
                    _missing = [k for k, v in (('mem', memory_value),
                                                ('disk', disk_value)) if v is None]
                    result.append({
                        'id': cpu_item['id'],
                        't_stamp': datetime.datetime.fromtimestamp(timestamp).isoformat(),
                        'cpu': cpu_item['value'],
                        'mem': memory_value,  # 缺失=None 不假零
                        'disk': disk_value,
                        'degraded': bool(_missing),
                        'missing': _missing,
                    })

                return result

            elif table == "app_metrics_summary":
                # 查询应用性能数据
                db = UnifiedSQLiteAccess.get_instance(self.db_path)
                with db.get_connection() as conn:
                    cursor = conn.cursor()

                    query = '''
                        SELECT MIN(id), MAX(timestamp), metric_name,
                               AVG(value), MAX(value), COUNT(*)
                        FROM metrics
                        WHERE timestamp BETWEEN ? AND ?
                        AND category = 'application'
                    '''
                    params = [start_timestamp, end_timestamp]

                    if operation_name:
                        query += " AND metric_name LIKE ?"
                        params.append(f"%{operation_name}%")

                    query += " GROUP BY metric_name"
                    cursor.execute(query, params)
                    rows = cursor.fetchall()

                    result = []
                    for row in rows:
                        result.append({
                            'id': row[0],
                            't_stamp': datetime.datetime.fromtimestamp(row[1]).isoformat(),
                            'operation': row[2],
                            'avg_duration': row[3],
                            'max_duration': row[4],
                            'call_count': row[5],
                            'error_count': None  # metrics 表无错误标记，不编造 0
                        })

                    return result

            raise ValueError(f"未知 table: {table!r}")

        except ValueError:
            raise
        except Exception as e:
            logger.error(f"查询历史数据失败: {e}")
            return []

    def get_latest_metric(self, metric_name: str, category: str = None) -> Optional[Dict[str, Any]]:
        """获取最新指标:排除未来行,标注 age_seconds/stale/degraded。"""
        metric_name = self._norm_name(metric_name)
        category = self._norm_category(category)
        _now = int(time.time())
        try:
            db = UnifiedSQLiteAccess.get_instance(self.db_path)
            with db.get_connection() as conn:
                cursor = conn.cursor()

                query = ("SELECT * FROM metrics WHERE metric_name = ?"
                         " AND timestamp <= ?")
                params = [metric_name, _now + 60]

                if category is not None:
                    query += " AND category = ?"
                    params.append(category)

                query += " ORDER BY timestamp DESC LIMIT 1"

                cursor.execute(query, params)
                row = cursor.fetchone()

                if row:
                    columns = [desc[0] for desc in cursor.description]
                    _d = dict(zip(columns, row))
                    _age = max(0, _now - int(_d['timestamp']))
                    _d['age_seconds'] = _age
                    _d['stale'] = _age > 600
                    _d['degraded'] = _d['stale']
                    return _d

                return None

        except Exception as e:
            logger.error(f"获取最新指标失败: {e}")
            return None

    def cleanup_old_data(self, days: int = 30) -> int:
        """清理旧数据;days 须正整数(负/零会删光),返回删除数"""
        if isinstance(days, bool) or not isinstance(days, int) or days < 1:
            raise ValueError(f"days 须为正整数: {days!r}")
        cutoff_time = int(time.time()) - (days * 24 * 3600)
        db = UnifiedSQLiteAccess.get_instance(self.db_path)
        with db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM metrics WHERE timestamp < ?", (cutoff_time,))
            deleted_count = cursor.rowcount
        logger.info(f"清理了 {deleted_count} 条旧数据")
        return deleted_count
