"""
DuckDB连接池管理器 - 基于SQLAlchemy QueuePool

使用成熟的SQLAlchemy连接池实现线程安全的DuckDB连接管理。
解决多线程并发访问导致的 "INTERNAL Error: Attempted to dereference unique_ptr that is NULL" 问题。

作者: AI Assistant
日期: 2025-10-12
"""

import threading
import duckdb
from sqlalchemy.pool import QueuePool
from contextlib import contextmanager
from typing import Optional, List, Dict, Any
from loguru import logger
import pandas as pd

from core.bool_parsing import strict_bool


class DuckDBConnectionPool:
    """
    DuckDB连接池管理器

    特性:
    - 线程安全: 使用SQLAlchemy QueuePool实现
    - 连接重用: 避免频繁创建/销毁连接
    - 健康检查: 自动检测并回收失效连接
    - 超时控制: 避免无限等待
    - 自动回收: 定期回收长时间运行的连接

    使用示例:
        >>> pool = DuckDBConnectionPool("database.duckdb")
        >>> 
        >>> # 方式1: 使用上下文管理器
        >>> with pool.get_connection() as conn:
        ...     result = conn.execute("SELECT * FROM table").fetchdf()
        >>> 
        >>> # 方式2: 使用便捷方法
        >>> df = pool.execute_query("SELECT * FROM table")
    """

    def __init__(
        self,
        db_path: str,
        pool_size: int = 15,
        max_overflow: int = 100,
        timeout: float = 30.0,
        pool_recycle: int = 1800,
        pool_pre_ping: bool = True,
        use_lifo: bool = True
    ):
        """
        初始化连接池

        Args:
            db_path: 数据库文件路径
            pool_size: 连接池大小（保持的持久连接数），默认15（从5增加到15，支持批量查询）
            max_overflow: 允许的额外连接数，默认20（从10增加到100，支持高并发）
            timeout: 获取连接的超时时间（秒），默认30
            pool_recycle: 连接回收时间（秒），超过此时间的连接将被回收，默认1800（30分钟）
            pool_pre_ping: 是否在使用前检查连接有效性，默认True
            use_lifo: 是否使用后进先出（LIFO）策略，默认True（让空闲连接更容易被回收）
        """
        self.db_path = db_path
        self._lock = threading.RLock()
        self._closed = False
        self.last_query_error = None
        self.last_command_error = None
        self.last_error = None
        self.last_command_rowcount = None
        # pool_pre_ping 真实现:get_connection 借出前 SELECT 1 探活
        self.pool_pre_ping = strict_bool(pool_pre_ping, default=False)

        # 创建连接池
        self.pool = QueuePool(
            creator=self._create_connection,
            pool_size=pool_size,
            max_overflow=max_overflow,
            timeout=timeout,
            recycle=pool_recycle,
            # pre_ping参数在旧版本中不支持，移除
            use_lifo=use_lifo,
            echo=False,
            # 归还时 get_connection 显式 rollback 未提交事务,防状态泄漏;
            # QueuePool 的 reset_on_return='rollback' 对无事务连接会抛错,故手动
            reset_on_return=None
        )

        logger.info(
            f"DuckDB连接池已初始化 - "
            f"db_path={db_path}, "
            f"pool_size={pool_size}, "
            f"max_overflow={max_overflow}, "
            f"timeout={timeout}s, "
            f"recycle={pool_recycle}s"
        )

    def _create_connection(self):
        """
        创建新的DuckDB连接

        这个方法会被连接池调用来创建新连接。

        Returns:
            duckdb.DuckDBPyConnection: 新的数据库连接
        """
        try:
            conn = duckdb.connect(self.db_path, read_only=False)
            logger.debug(f"创建新的DuckDB连接: {self.db_path}")
            return conn
        except Exception as e:
            logger.error(f"创建DuckDB连接失败: {e}")
            raise

    @contextmanager
    def get_connection(self):
        """
        获取数据库连接（上下文管理器）

        这是获取连接的推荐方式，确保连接正确返回到池中。

        使用示例:
            with pool.get_connection() as conn:
                result = conn.execute("SELECT * FROM table").fetchdf()

        Yields:
            duckdb.DuckDBPyConnection: 数据库连接对象
        """
        if getattr(self, '_closed', False):
            raise RuntimeError("连接池已dispose,拒绝复活:须显式recreate()")
        conn = None
        try:
            conn = self.pool.connect()
            if getattr(self, 'pool_pre_ping', False):
                try:
                    conn.execute("SELECT 1").fetchone()
                except Exception:
                    # 探活失败:失效该连接并换一条再探,仍失败向上抛
                    try:
                        conn.invalidate()
                    except Exception:
                        pass
                    conn = self.pool.connect()
                    conn.execute("SELECT 1").fetchone()
            logger.debug("从连接池获取连接")
            yield conn
        except Exception as e:
            logger.error(f"使用连接时发生错误: {e}")
            raise
        finally:
            if conn is not None:
                try:
                    conn.rollback()  # 未提交事务回滚,防状态泄漏给下一借用者
                except Exception:
                    pass  # 无活跃事务(autocommit)时 DuckDB 抛错,忽略
                try:
                    conn.close()
                    logger.debug("连接已返回到连接池")
                except Exception as e:
                    logger.warning(f"返回连接到池时出错: {e}")

    def execute_query(self, sql: str, params: Optional[List] = None) -> pd.DataFrame:
        """
        执行查询并返回DataFrame

        这是执行SELECT查询的便捷方法。

        Args:
            sql: SQL查询语句
            params: 查询参数（可选）

        Returns:
            pandas.DataFrame: 查询结果

        使用示例:
            >>> df = pool.execute_query("SELECT * FROM historical_kline_data WHERE symbol = ?", ["000001"])
        """
        try:
            with self.get_connection() as conn:
                if params:
                    result = conn.execute(sql, params).fetchdf()
                else:
                    result = conn.execute(sql).fetchdf()
                self.last_query_error = None
                self.last_error = None
                return result
        except Exception as e:
            # 失败与真空结果区分:last_query_error 标记 + attrs,不冒充空表
            self.last_query_error = str(e)
            self.last_error = str(e)
            logger.error(f"查询执行失败: {e}")
            _df = pd.DataFrame()
            _df.attrs['error'] = str(e)
            _df.attrs['degraded'] = True
            return _df

    def execute_command(self, sql: str, params: Optional[List] = None):
        """
        执行命令（INSERT, UPDATE, DELETE等）

        Returns:
            int: 受影响行数(DML零行返回0披露,不冒充成功;DDL无行数返回1);
            失败返回 False 并置 last_command_error。
        """
        try:
            with self.get_connection() as conn:
                _rel = conn.execute(sql, params) if params else conn.execute(sql)
                _rc = getattr(_rel, 'rowcount', -1)
                if _rc is None or _rc < 0:
                    # DDL 等无行数:尝试取计数行,否则记1(已执行)
                    try:
                        _row = _rel.fetchone()
                        _rc = int(_row[0]) if _row and isinstance(_row[0], int) else 1
                    except Exception:
                        _rc = 1
                self.last_command_rowcount = int(_rc)
                self.last_command_error = None
                self.last_error = None
                return int(_rc)
        except Exception as e:
            self.last_command_error = str(e)
            self.last_error = str(e)
            self.last_command_rowcount = None
            logger.error(f"命令执行失败: {e}")
            return False

    def execute_many(self, sql: str, params_list: List[List]) -> bool:
        """
        批量执行命令

        Args:
            sql: SQL命令（包含占位符）
            params_list: 参数列表

        Returns:
            bool: 执行是否成功

        使用示例:
            >>> params = [[1, "a"], [2, "b"], [3, "c"]]
            >>> pool.execute_many("INSERT INTO table VALUES (?, ?)", params)
        """
        try:
            with self.get_connection() as conn:
                conn.executemany(sql, params_list)
                self.last_command_error = None
                return True
        except Exception as e:
            self.last_command_error = str(e)
            self.last_error = str(e)
            logger.error(f"批量执行失败: {e}")
            return False

    def get_pool_status(self) -> Dict[str, Any]:
        """
        获取连接池状态

        Returns:
            dict: 连接池状态信息，包含:
                - status: 连接池状态描述
                - pool_size: 连接池大小
                - checked_out: 已检出连接数
                - overflow: 溢出连接数
                - checked_in: 已检入连接数
        """
        try:
            status = self.pool.status()
            return {
                'status': status,
                'closed': getattr(self, '_closed', False),
                'pool_pre_ping': getattr(self, 'pool_pre_ping', None),
                'last_error': getattr(self, 'last_error', None),
                'pool_size': self.pool.size(),
                'checked_out': self.pool.checkedout(),
                'overflow': self.pool.overflow(),
                'checked_in': self.pool.checkedin()
            }
        except Exception as e:
            logger.error(f"获取连接池状态失败: {e}")
            return {
                'status': 'error',
                'error': str(e)
            }

    def log_pool_status(self):
        """记录连接池状态到日志"""
        status = self.get_pool_status()
        logger.info(f"连接池状态 - {status}")

    def dispose(self, close_connections: bool = True) -> bool:
        """
        销毁连接池，释放所有连接

        Args:
            close_connections: 是否关闭所有已检入的连接，默认True
        """
        try:
            self._closed = True  # 先置闸:dispose后不得自动复活,须recreate()
            if close_connections:
                self.pool.dispose()
                logger.info("连接池已销毁，所有连接已关闭")
            else:
                self.pool.dispose(_close=False)
                logger.info("连接池已解除引用（连接未关闭）")
            return True
        except Exception as e:
            logger.error(f"销毁连接池失败: {e}"); return False

    def recreate(self) -> bool:
        """
        重新创建连接池

        在dispose()后调用，创建一个新的连接池。
        """
        try:
            self.pool.recreate()
            self._closed = False
            logger.info("连接池已重新创建"); return True
        except Exception as e:
            logger.error(f"重新创建连接池失败: {e}"); return False

    def health_check(self) -> bool:
        """
        执行增强健康检查，验证数据库连接和元数据可访问性

        DuckDB 单文件锁限制，不做写测试（如 CREATE TEMP TABLE）。
        检查项:
        1. SELECT version() - 验证引擎响应
        2. SELECT COUNT(*) FROM information_schema.tables - 验证元数据可访问

        Returns:
            bool: 所有检查通过返回 True，否则返回 False
        """
        import time
        try:
            with self.get_connection() as conn:
                start = time.perf_counter()
                version = conn.execute("SELECT version()").fetchone()
                elapsed_version = time.perf_counter() - start

                start = time.perf_counter()
                table_count = conn.execute(
                    "SELECT COUNT(*) FROM information_schema.tables"
                ).fetchone()
                elapsed_meta = time.perf_counter() - start

                _tables = table_count[0] if table_count else 0
                logger.debug(
                    f"健康检查 - version={version[0] if version else 'unknown'}, "
                    f"tables={_tables}, "
                    f"version_elapsed={elapsed_version:.3f}s, meta_elapsed={elapsed_meta:.3f}s"
                )
                self._last_health_detail = {
                    'table_count': _tables, 'assessed': True,
                    'empty_database': _tables == 0}
                # 空库/错路径新建库不报健康
                return _tables > 0
        except Exception as e:
            logger.warning(f"健康检查失败: {e}")
            return False

    def __enter__(self):
        """支持上下文管理器协议"""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """支持上下文管理器协议"""
        self.dispose()
        return False

    def __del__(self):
        """析构时清理资源"""
        try:
            self.dispose()
        except Exception:
            pass


# ========================================
# 使用示例和测试
# ========================================

def example_basic_usage():
    """基础使用示例"""
    print("=== 基础使用示例 ===")

    # 创建连接池
    pool = DuckDBConnectionPool(
        db_path="./test_pool.duckdb",
        pool_size=3,
        max_overflow=5
    )

    # 创建测试表
    with pool.get_connection() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS test (id INTEGER, name VARCHAR)")
        conn.execute("INSERT INTO test VALUES (1, 'Alice'), (2, 'Bob')")

    # 查询数据
    df = pool.execute_query("SELECT * FROM test")
    print(f"查询结果:\n{df}")

    # 检查连接池状态
    status = pool.get_pool_status()
    print(f"连接池状态: {status}")

    # 清理
    pool.dispose()
    print("基础使用示例完成")


def example_concurrent_usage():
    """并发使用示例"""
    print("\n=== 并发使用示例 ===")

    import concurrent.futures

    pool = DuckDBConnectionPool("./test_pool.duckdb")

    def query_in_thread(thread_id: int):
        df = pool.execute_query("SELECT * FROM test")
        print(f"线程 {thread_id}: 查询到 {len(df)} 条记录")
        return len(df)

    # 10个线程并发查询
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        futures = [executor.submit(query_in_thread, i) for i in range(10)]
        results = [f.result() for f in futures]

    print(f"并发查询完成，总查询次数: {len(results)}")

    # 检查连接池状态
    pool.log_pool_status()
    pool.dispose()


if __name__ == "__main__":
    # 运行示例
    example_basic_usage()
    example_concurrent_usage()

    print("\n所有示例运行完成")
