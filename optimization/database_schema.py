from loguru import logger
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
优化系统数据库架构
管理算法版本、性能指标、优化日志等数据
"""

from core.database.unified_sqlite_access import UnifiedSQLiteAccess
import json
from datetime import datetime
from typing import Dict, List, Any, Optional
import threading
from core.bool_parsing import strict_bool
from core.strict_json import strict_json_loads


def _validate_limit(limit, cap=1000):
    """limit 须正整数并封顶:-1 在 SQLite 是全表,不得透传。"""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError(f'limit须正整数: {limit!r}')
    return min(limit, cap)


class OptimizationDatabaseManager:
    """优化系统数据库管理器 - 单例模式"""

    _instance = None
    _lock = threading.Lock()
    _initialized = False

    def __new__(cls, db_path: str = 'data/factorweave_system.sqlite'):
        """单例模式实现"""
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self, db_path: str = 'data/factorweave_system.sqlite'):
        # 避免重复初始化
        if OptimizationDatabaseManager._initialized:
            return

        self.db_path = db_path
        self.init_tables()
        OptimizationDatabaseManager._initialized = True

    def init_tables(self):
        """初始化数据库表"""
        # 检查是否已经初始化过
        if hasattr(self, '_tables_initialized'):
            return

        try:
            db = UnifiedSQLiteAccess.get_instance(self.db_path)
            with db.get_connection() as conn:
                cursor = conn.cursor()

                # 算法版本表
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS algorithm_versions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        pattern_id INTEGER,
                        pattern_name TEXT NOT NULL,
                        version_number INTEGER NOT NULL,
                        algorithm_code TEXT NOT NULL,
                        parameters TEXT,  -- JSON格式存储参数
                        created_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        created_by TEXT DEFAULT 'system',  -- 创建者
                        description TEXT,
                        is_active BOOLEAN DEFAULT 0,
                        parent_version_id INTEGER,
                        optimization_method TEXT DEFAULT 'manual',  -- manual, genetic, grid_search, bayesian
                        FOREIGN KEY (parent_version_id) REFERENCES algorithm_versions(id)
                    )
                ''')

                # 性能指标表
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS performance_metrics (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        version_id INTEGER NOT NULL,
                        pattern_name TEXT NOT NULL,
                        test_dataset_id TEXT,
                        test_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        true_positives INTEGER DEFAULT 0,
                        false_positives INTEGER DEFAULT 0,
                        true_negatives INTEGER DEFAULT 0,
                        false_negatives INTEGER DEFAULT 0,
                        precision REAL,
                        recall REAL,
                        f1_score REAL,
                        accuracy REAL,
                        execution_time REAL,  -- 秒
                        memory_usage REAL,    -- MB
                        cpu_usage REAL,       -- 百分比
                        signal_quality REAL,  -- 信号质量评分 0-1
                        confidence_avg REAL,  -- 平均置信度
                        confidence_std REAL,  -- 置信度标准差
                        patterns_found INTEGER DEFAULT 0,  -- 识别的形态数量
                        robustness_score REAL,             -- 鲁棒性评分
                        parameter_sensitivity REAL,        -- 参数敏感性
                        overall_score REAL,                 -- 综合评分
                        test_conditions TEXT,               -- JSON格式存储测试条件
                        FOREIGN KEY (version_id) REFERENCES algorithm_versions(id)
                    )
                ''')

                # 优化日志表
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS optimization_logs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        pattern_name TEXT NOT NULL,
                        optimization_session_id TEXT UNIQUE NOT NULL,
                        optimization_method TEXT NOT NULL,
                        start_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        end_time TIMESTAMP,
                        status TEXT DEFAULT 'running',  -- running, completed, failed, cancelled
                        initial_version_id INTEGER,
                        final_version_id INTEGER,
                        iterations INTEGER DEFAULT 0,
                        best_score REAL,
                        improvement_percentage REAL,
                        optimization_config TEXT,  -- JSON格式存储优化配置
                        optimization_log TEXT,     -- 详细日志
                        error_message TEXT,
                        FOREIGN KEY (initial_version_id) REFERENCES algorithm_versions(id),
                        FOREIGN KEY (final_version_id) REFERENCES algorithm_versions(id)
                    )
                ''')

                # 形态信息表
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS pattern_info (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        pattern_name TEXT UNIQUE NOT NULL,
                        chinese_name TEXT,
                        description TEXT,
                        category TEXT,
                        difficulty_level INTEGER DEFAULT 3,  -- 1-5
                        is_active BOOLEAN DEFAULT 1,
                        created_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        last_optimized TIMESTAMP,
                        optimization_count INTEGER DEFAULT 0,
                        best_score REAL DEFAULT 0.0,
                        avg_score REAL DEFAULT 0.0
                    )
                ''')

                # 优化任务队列表
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS optimization_queue (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        pattern_name TEXT NOT NULL,
                        priority INTEGER DEFAULT 5,
                        optimization_type TEXT NOT NULL,  -- auto, manual, scheduled
                        optimization_config TEXT,  -- JSON格式存储配置
                        status TEXT DEFAULT 'pending',  -- pending, running, completed, failed
                        created_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        started_time TIMESTAMP,
                        completed_time TIMESTAMP,
                        assigned_worker TEXT,
                        progress REAL DEFAULT 0.0,
                        estimated_duration INTEGER,  -- 预估时间（秒）
                        result_summary TEXT
                    )
                ''')

            # 检查并添加缺失的列（用于数据库迁移）
            self._migrate_database()

            # 标记表已初始化
            self._tables_initialized = True
            logger.info("优化系统数据库表初始化完成")

        except Exception as e:
            logger.info(f" 数据库初始化失败: {e}")
            # 不抛出异常，允许系统继续运行
        except Exception as e:
            logger.info(f" 优化系统数据库初始化异常: {e}")
            # 不抛出异常，允许系统继续运行

    def _migrate_database(self):
        """数据库迁移，添加缺失的列"""
        try:
            db = UnifiedSQLiteAccess.get_instance(self.db_path)
            with db.get_connection() as conn:
                cursor = conn.cursor()
                
                # 检查 algorithm_versions 表是否有 created_by 列
                cursor.execute("PRAGMA table_info(algorithm_versions)")
                columns = [row[1] for row in cursor.fetchall()]
                
                if 'created_by' not in columns:
                    logger.info("为 algorithm_versions 表添加 created_by 列")
                    cursor.execute('''
                        ALTER TABLE algorithm_versions 
                        ADD COLUMN created_by TEXT DEFAULT 'system'
                    ''')
                    logger.info("成功添加 created_by 列")
            
        except Exception as e:
            logger.error(f"数据库迁移失败: {e}")

    def save_algorithm_version(self, pattern_id: int, pattern_name: str,
                               algorithm_code: str, parameters: Dict[str, Any],
                               description: str = "", optimization_method: str = "manual",
                               parent_version_id: Optional[int] = None,
                               created_by: str = "system") -> int:
        """保存算法版本"""
        db = UnifiedSQLiteAccess.get_instance(self.db_path)
        with db.get_connection() as conn:
            cursor = conn.cursor()

            # 获取下一个版本号
            cursor.execute('''
                SELECT COALESCE(MAX(version_number), 0) + 1 
                FROM algorithm_versions 
                WHERE pattern_id = ?
            ''', (pattern_id,))
            version_number = cursor.fetchone()[0]

            # 插入新版本
            cursor.execute('''
                INSERT INTO algorithm_versions 
                (pattern_id, pattern_name, version_number, algorithm_code, parameters, 
                 created_by, description, parent_version_id, optimization_method)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (pattern_id, pattern_name, version_number, algorithm_code,
                  json.dumps(parameters), created_by, description, parent_version_id, optimization_method))

            version_id = cursor.lastrowid

        return version_id

    def get_algorithm_versions(self, pattern_name: str, limit: int = 10) -> List[Dict]:
        """获取算法版本列表"""
        limit = _validate_limit(limit)
        db = UnifiedSQLiteAccess.get_instance(self.db_path)
        with db.get_connection() as conn:
            cursor = conn.cursor()

            cursor.execute('''
                SELECT id, version_number, algorithm_code, parameters, created_time,
                       created_by, description, is_active, optimization_method
                FROM algorithm_versions 
                WHERE pattern_name = ?
                ORDER BY version_number DESC
                LIMIT ?
            ''', (pattern_name, limit))

            versions = []
            for row in cursor.fetchall():
                versions.append({
                    'id': row[0],
                    'version_number': row[1],
                    'algorithm_code': row[2],
                    'parameters': strict_json_loads(row[3]) if row[3] else {},
                    'created_time': row[4],
                    'created_by': row[5],
                    'description': row[6],
                    'is_active': strict_bool(row[7], default=False),  # 'false'不得假启用
                    'optimization_method': row[8]
                })

        return versions

    def save_performance_metrics(self, version_id: int, pattern_name: str,
                                 metrics: Dict[str, Any]) -> int:
        """保存性能指标"""
        db = UnifiedSQLiteAccess.get_instance(self.db_path)
        with db.get_connection() as conn:
            cursor = conn.cursor()

            cursor.execute('''
                INSERT INTO performance_metrics 
                (version_id, pattern_name, test_dataset_id, true_positives, false_positives,
                 true_negatives, false_negatives, precision, recall, f1_score, accuracy,
                 execution_time, memory_usage, cpu_usage, signal_quality, confidence_avg,
                 confidence_std, patterns_found, robustness_score, parameter_sensitivity,
                 overall_score, test_conditions)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                version_id, pattern_name, metrics.get('test_dataset_id'),
                metrics.get('true_positives', 0), metrics.get(
                    'false_positives', 0),
                metrics.get('true_negatives', 0), metrics.get(
                    'false_negatives', 0),
                metrics.get('precision'), metrics.get('recall'),
                metrics.get('f1_score'), metrics.get('accuracy'),
                metrics.get('execution_time'), metrics.get('memory_usage'),
                metrics.get('cpu_usage'), metrics.get('signal_quality'),
                metrics.get('confidence_avg'), metrics.get('confidence_std'),
                metrics.get('patterns_found'), metrics.get('robustness_score'),
                metrics.get('parameter_sensitivity'), metrics.get('overall_score'),
                json.dumps(metrics.get('test_conditions', {}))
            ))

            metric_id = cursor.lastrowid

        return metric_id

    def get_performance_history(self, pattern_name: str, limit: int = 50) -> List[Dict]:
        """获取性能历史记录"""
        limit = _validate_limit(limit)
        db = UnifiedSQLiteAccess.get_instance(self.db_path)
        with db.get_connection() as conn:
            cursor = conn.cursor()

            cursor.execute('''
                SELECT pm.*, av.version_number, av.optimization_method
                FROM performance_metrics pm
                JOIN algorithm_versions av ON pm.version_id = av.id
                WHERE pm.pattern_name = ?
                ORDER BY pm.test_time DESC
                LIMIT ?
            ''', (pattern_name, limit))

            history = []
            columns = [desc[0] for desc in cursor.description]
            for row in cursor.fetchall():
                record = dict(zip(columns, row))
                if record['test_conditions']:
                    record['test_conditions'] = strict_json_loads(
                        record['test_conditions'])
                history.append(record)

        return history

    def start_optimization_log(self, pattern_name: str, optimization_method: str,
                               initial_version_id: int, config: Dict[str, Any]) -> str:
        """开始优化日志记录"""
        import uuid
        session_id = str(uuid.uuid4())

        db = UnifiedSQLiteAccess.get_instance(self.db_path)
        with db.get_connection() as conn:
            cursor = conn.cursor()

            cursor.execute('''
                INSERT INTO optimization_logs 
                (pattern_name, optimization_session_id, optimization_method, 
                 start_time, status, initial_version_id, optimization_config)
                VALUES (?, ?, ?, ?, 'running', ?, ?)
            ''', (pattern_name, session_id, optimization_method,
                  datetime.now(), initial_version_id, json.dumps(config)))

        return session_id

    def update_optimization_log(self, session_id: str, **kwargs):
        """更新优化日志"""
        db = UnifiedSQLiteAccess.get_instance(self.db_path)
        with db.get_connection() as conn:
            cursor = conn.cursor()

            # 构建更新语句
            update_fields = []
            values = []

            for key, value in kwargs.items():
                if key in ['status', 'final_version_id', 'iterations', 'best_score',
                           'improvement_percentage', 'optimization_log', 'error_message']:
                    update_fields.append(f"{key} = ?")
                    values.append(value)

            if 'status' in kwargs and kwargs['status'] in ['completed', 'failed', 'cancelled']:
                update_fields.append("end_time = ?")
                values.append(datetime.now())

            if update_fields:
                values.append(session_id)
                cursor.execute(f'''
                    UPDATE optimization_logs 
                    SET {', '.join(update_fields)}
                    WHERE optimization_session_id = ?
                ''', values)

    def cleanup_old_versions(self, pattern_name: str, keep_count: int = 10):
        if isinstance(keep_count, bool) or not isinstance(keep_count, int) \
                or keep_count < 0:
            raise ValueError(f'keep_count须非负整数: {keep_count!r}')
        keep_count = min(keep_count, 100000)
        """清理旧版本，保留最近的版本"""
        db = UnifiedSQLiteAccess.get_instance(self.db_path)
        with db.get_connection() as conn:
            cursor = conn.cursor()

            # 获取要删除的版本ID
            cursor.execute('''
                SELECT id, is_active FROM algorithm_versions
                WHERE pattern_name = ?
                ORDER BY version_number DESC
            ''', (pattern_name,))

            _inactive = [row[0] for row in cursor.fetchall()
                         if not strict_bool(row[1], default=False)]
            old_version_ids = _inactive[keep_count:]

            if old_version_ids:
                # 删除相关的性能指标
                cursor.execute(f'''
                    DELETE FROM performance_metrics 
                    WHERE version_id IN ({','.join(['?'] * len(old_version_ids))})
                ''', old_version_ids)

                # 删除旧版本
                cursor.execute(f'''
                    DELETE FROM algorithm_versions 
                    WHERE id IN ({','.join(['?'] * len(old_version_ids))})
                ''', old_version_ids)

                logger.info(f" 清理了 {len(old_version_ids)} 个旧版本")

    def get_optimization_statistics(self) -> Dict[str, Any]:
        """获取优化统计信息"""
        db = UnifiedSQLiteAccess.get_instance(self.db_path)
        with db.get_connection() as conn:
            cursor = conn.cursor()

            stats = {}

            # 总版本数
            cursor.execute('SELECT COUNT(*) FROM algorithm_versions')
            stats['total_versions'] = cursor.fetchone()[0]

            # 活跃版本数
            cursor.execute('SELECT is_active FROM algorithm_versions')
            stats['active_versions'] = sum(
                1 for (v,) in cursor.fetchall()
                if strict_bool(v, default=False))

            # 优化任务统计
            cursor.execute('''
                SELECT status, COUNT(*) 
                FROM optimization_logs 
                GROUP BY status
            ''')
            stats['optimization_tasks'] = dict(cursor.fetchall())

            # 平均性能提升
            cursor.execute('''
                SELECT AVG(improvement_percentage) 
                FROM optimization_logs 
                WHERE status = 'completed' AND improvement_percentage IS NOT NULL
            ''')
            result = cursor.fetchone()[0]
            stats['avg_improvement'] = result if result else 0

            # 最佳性能形态
            cursor.execute('''
                SELECT pattern_name, MAX(overall_score) as best_score
                FROM performance_metrics 
                GROUP BY pattern_name 
                ORDER BY best_score DESC 
                LIMIT 10
            ''')
            stats['top_performers'] = [
                {'pattern': row[0], 'score': row[1]}
                for row in cursor.fetchall()
            ]

        return stats


def create_optimization_database():
    """创建优化系统数据库"""
    manager = OptimizationDatabaseManager()
    logger.info("优化系统数据库创建完成")
    return manager


if __name__ == "__main__":
    # 测试数据库创建
    create_optimization_database()
