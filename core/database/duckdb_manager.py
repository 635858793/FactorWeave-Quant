from loguru import logger
"""
DuckDB连接管理器

提供DuckDB数据库连接的统一管理，包括：
- 连接池管理
- 数据库初始化
- 性能配置应用
- 连接健康检查
- 异常处理和重连机制

作者: FactorWeave-Quant团队
版本: 1.0
"""

import duckdb
import threading
import time
from typing import Dict, Any, Optional, List
from pathlib import Path
from dataclasses import dataclass
from contextlib import contextmanager
from queue import Queue, Empty
import json
import os


def _duckdb_connect(db_path, read_only=False):
    """2026-12-26实测修复: DuckDB无法解析带认证的http_proxy环境变量,
    建连即InvalidInputException并拖死下载面板。建连期间临时移除代理变量。"""
    _saved = {}
    for _k in list(os.environ):
        if _k.lower() in ("http_proxy", "https_proxy", "all_proxy"):
            _saved[_k] = os.environ.pop(_k)
    try:
        return duckdb.connect(db_path, read_only=read_only)
    finally:
        os.environ.update(_saved)


@dataclass
class DuckDBConfig:
    """DuckDB配置参数"""
    memory_limit: str = '8GB'
    threads: str = 'auto'
    max_memory: str = '6GB'  # 修改为绝对单位，避免百分比解析错误
    checkpoint_threshold: str = '16MB'
    enable_progress_bar: bool = True
    enable_profiling: bool = False  # 禁用profiling以避免JSON输出污染日志
    preserve_insertion_order: bool = False
    enable_external_access: bool = True
    enable_fsst_vectors: bool = True  # 启用FSST字符串压缩
    compression: str = 'zstd'        # 使用ZSTD压缩

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典格式"""
        return {
            'memory_limit': self.memory_limit,
            'threads': self.threads,
            'max_memory': self.max_memory,
            'checkpoint_threshold': self.checkpoint_threshold,
            'enable_progress_bar': self.enable_progress_bar,
            'enable_profiling': self.enable_profiling,
            'preserve_insertion_order': self.preserve_insertion_order,
            'enable_external_access': self.enable_external_access,
            'enable_fsst_vectors': self.enable_fsst_vectors,
            'compression': self.compression
        }


@dataclass
class ConnectionInfo:
    """连接信息"""
    connection_id: str
    database_path: str
    created_at: float
    last_used_at: float
    is_active: bool
    query_count: int = 0
    error_count: int = 0


class DuckDBConnectionPool:
    """DuckDB连接池"""

    def __init__(self, database_path: str, pool_size: int = 50, config: DuckDBConfig = None):
        """
        初始化连接池

        Args:
            database_path: 数据库文件路径
            pool_size: 连接池大小（默认50，从原来的50保持不变，已经足够大）
            config: DuckDB配置
        """
        self.database_path = database_path
        self.pool_size = pool_size
        self.config = config or DuckDBConfig()

        # 连接池
        self._pool = Queue(maxsize=pool_size)
        self._all_connections: Dict[str, duckdb.DuckDBPyConnection] = {}
        self._connection_info: Dict[str, ConnectionInfo] = {}
        self._conn_id_mapping: Dict[int, str] = {}  # 连接对象ID到连接ID的映射

        # 线程锁
        self._lock = threading.RLock()

        # 统计信息
        self._total_connections = 0
        self._active_connections = 0

        # 初始化连接池
        self._initialize_pool()

        logger.info(f"DuckDB连接池初始化完成: {database_path}, 池大小: {pool_size}")

    def _initialize_pool(self):
        """初始化连接池"""
        try:
            # 确保数据库目录存在
            db_dir = Path(self.database_path).parent
            db_dir.mkdir(parents=True, exist_ok=True)

            # 创建初始连接 - 使用智能策略避免重复失败
            first_connection_failed = False
            for i in range(self.pool_size):
                # 如果第一个连接失败（通常是数据库文件损坏），不再尝试创建更多连接
                if first_connection_failed:
                    logger.warning(f"跳过剩余连接创建（首次连接失败），已创建 {i} 个连接")
                    break

                conn = self._create_connection()
                if conn:
                    self._pool.put(conn)
                elif i == 0:
                    # 第一个连接创建失败，标记并停止
                    first_connection_failed = True
                    logger.error("首次连接创建失败，停止初始化更多连接")

        except Exception as e:
            logger.error(f"连接池初始化失败: {e}")
            raise

    def _create_connection(self) -> Optional[duckdb.DuckDBPyConnection]:
        """创建新的数据库连接"""
        try:
            # 确保路径使用正确的编码
            db_path = str(Path(self.database_path).resolve())

            # 检查数据库文件是否存在
            db_file = Path(db_path)
            db_exists = db_file.exists()

            if db_exists:
                logger.debug(f"数据库文件已存在: {db_path}, 大小: {db_file.stat().st_size} bytes")
            else:
                logger.info(f"创建新数据库文件: {db_path}")

            # 创建连接 - 使用显式的UTF-8编码处理
            try:
                # DuckDB可能在读取现有数据库时遇到编码问题
                # 尝试使用read_only=False确保可以修复可能的编码问题

                # 捕获DuckDB的输出
                import sys
                import io
                old_stdout = sys.stdout
                old_stderr = sys.stderr
                captured_stdout = io.StringIO()
                captured_stderr = io.StringIO()

                try:
                    sys.stdout = captured_stdout
                    sys.stderr = captured_stderr
                    conn = _duckdb_connect(db_path, read_only=False)
                finally:
                    sys.stdout = old_stdout
                    sys.stderr = old_stderr

                    # 检查捕获的输出
                    stdout_content = captured_stdout.getvalue()
                    stderr_content = captured_stderr.getvalue()

                    if stdout_content and '{"result"' in stdout_content:
                        logger.warning(f"[DUCKDB OUTPUT] DuckDB connect() produced output: {stdout_content!r}")
                    if stderr_content and '{"result"' in stderr_content:
                        logger.warning(f"[DUCKDB ERROR] DuckDB connect() produced error: {stderr_content!r}")

            except UnicodeDecodeError as ude:
                # UTF-8解码错误 - 可能是数据库文件损坏或包含无效字符
                logger.error(f"UTF-8解码错误: {ude}")
                logger.error(f"数据库路径: {db_path}")

                # 如果是现有数据库文件损坏，尝试备份并重建
                if db_exists:
                    import os
                    backup_path = db_path + f".corrupted_backup_{int(time.time())}"
                    logger.warning(f"检测到数据库文件可能损坏，尝试处理: {backup_path}")

                    try:
                        # 尝试使用 os.replace 进行快速重命名（不复制）
                        # 这避免了读取损坏文件内容，也不会因为文件锁定而失败
                        os.replace(db_path, backup_path)
                        logger.info(f"已将损坏文件重命名为备份: {backup_path}")

                        # 尝试创建新的数据库
                        conn = _duckdb_connect(db_path, read_only=False)
                        logger.info("成功创建新数据库文件")

                    except PermissionError as pe:
                        # 文件被其他进程锁定，尝试直接删除
                        logger.warning(f"⚠️ 无法重命名文件（可能被锁定），尝试直接删除: {pe}")
                        # Never auto-delete a database file: quarantine only.
                        raise RuntimeError(f"database file locked/corrupt, manual recovery required: {db_path}")


                    except Exception as backup_error:
                        logger.error(f"❌ 处理损坏文件失败: {backup_error}")
                        logger.error(f"💡 解决方案: 请手动删除损坏的数据库文件: {db_path}")
                        # 不抛出异常，而是返回None，让上层处理
                        return None
                else:
                    # 新建数据库时出现编码错误，可能是路径问题
                    logger.error("创建新数据库时出现UTF-8编码错误")
                    logger.error("可能原因: 1) 路径包含特殊字符 2) 磁盘权限问题 3) 文件系统编码问题")
                    return None

            except Exception as conn_error:
                error_msg = str(conn_error)
                error_type = type(conn_error).__name__

                # 检查是否是WAL文件相关错误
                is_wal_error = (
                    'WAL' in error_msg or
                    'wal' in error_msg or
                    'Catalog' in error_msg and 'does not exist' in error_msg or
                    'Failure while replaying WAL file' in error_msg
                )

                if is_wal_error and db_exists:
                    logger.warning(f"检测到WAL文件错误: {error_type}: {error_msg}")
                    logger.warning(f"尝试清理WAL文件并重试...")

                    # 尝试清理WAL文件
                    wal_file = db_file.with_suffix('.duckdb.wal')
                    wal_shm_file = db_file.with_suffix('.duckdb-wal')

                    try:
                        # 删除WAL文件
                        for _wf in (wal_file, wal_shm_file):
                            if _wf.exists():
                                _bak = _wf.with_name(_wf.name + f".bak_{int(time.time())}")
                                logger.warning(f"隔离WAL文件(不删除): {_wf} -> {_bak}")
                                _wf.rename(_bak)

                        logger.info("WAL文件清理完成，重新尝试连接...")

                        # 重新尝试连接
                        conn = _duckdb_connect(db_path, read_only=False)
                        logger.info("成功连接数据库（清理WAL后）")

                    except Exception as wal_error:
                        logger.error(f"❌ 清理WAL文件失败: {wal_error}")
                        logger.error(f"💡 解决方案: 请手动删除WAL文件: {wal_file}")
                        # 继续抛出原始错误
                        raise conn_error
                else:
                    # 非WAL错误，直接抛出
                    logger.error(f"创建DuckDB连接时出错: {error_type}: {error_msg}")
                    raise

            # 生成连接ID
            conn_id = f"conn_{self._total_connections}_{int(time.time())}"

            # 应用配置
            self._apply_config(conn)

            # 记录连接信息
            with self._lock:
                self._all_connections[conn_id] = conn
                self._connection_info[conn_id] = ConnectionInfo(
                    connection_id=conn_id,
                    database_path=self.database_path,
                    created_at=time.time(),
                    last_used_at=time.time(),
                    is_active=True
                )
                self._total_connections += 1
                self._active_connections += 1

            # 使用字典来存储连接ID映射，而不是直接设置属性
            if not hasattr(self, '_conn_id_mapping'):
                self._conn_id_mapping = {}
            self._conn_id_mapping[id(conn)] = conn_id

            logger.debug(f"创建DuckDB连接: {conn_id}")
            return conn

        except Exception as e:
            logger.error(f"创建DuckDB连接失败: {e}")
            import traceback
            logger.error(f"错误堆栈: {traceback.format_exc()}")
            return None

    def _apply_config(self, conn: duckdb.DuckDBPyConnection):
        """应用配置到连接"""
        try:
            config_dict = self.config.to_dict()
            import re as _re
            for _k in ('memory_limit', 'max_memory', 'checkpoint_threshold'):
                if not _re.fullmatch(r"[0-9]+(\.[0-9]+)?\s*(KB|MB|GB|TB|B)?",
                                     str(config_dict.get(_k, '')), _re.I):
                    raise ValueError(f"invalid duckdb {_k}: {config_dict.get(_k)!r}")
            conn.execute(f"SET memory_limit='{config_dict['memory_limit']}'")

            if config_dict['threads'] != 'auto':
                conn.execute(f"SET threads={int(config_dict['threads'])}")

            conn.execute(f"SET max_memory='{config_dict['max_memory']}'")

            try:
                conn.execute(f"PRAGMA checkpoint_threshold='{config_dict['checkpoint_threshold']}'")
            except Exception as e:
                logger.warning(f"checkpoint_threshold配置失败: {e}")

            if config_dict['enable_progress_bar']:
                try:
                    conn.execute("SET enable_progress_bar=1")
                except Exception as e:
                    logger.warning(f"enable_progress_bar配置失败: {e}")

            if config_dict['enable_profiling']:
                try:
                    conn.execute("SET enable_profiling='no_output'")
                except Exception as e:
                    logger.warning(f"enable_profiling配置失败: {e}")

            try:
                conn.execute(f"SET preserve_insertion_order={str(config_dict['preserve_insertion_order']).lower()}")
            except Exception as e:
                logger.warning(f"preserve_insertion_order配置失败: {e}")

            if config_dict['enable_fsst_vectors']:
                try:
                    conn.execute("SET enable_fsst_vectors=true")
                except Exception as e:
                    logger.warning(f"enable_fsst_vectors配置失败: {e}")

            logger.debug("DuckDB配置应用完成")

        except Exception as e:
            logger.warning(f"应用DuckDB配置失败: {e}")

    @contextmanager
    def get_connection(self):
        """获取连接（上下文管理器）"""
        conn = None
        temp_connection = False
        has_error = True
        try:
            try:
                conn = self._pool.get(timeout=30)
            except Empty:
                logger.warning("连接池已满，创建临时连接")
                conn = self._create_connection()
                temp_connection = True
                if not conn:
                    raise Exception("无法创建数据库连接")

            # 更新连接信息
            if hasattr(self, '_conn_id_mapping') and id(conn) in self._conn_id_mapping:
                conn_id = self._conn_id_mapping[id(conn)]
                with self._lock:
                    if conn_id in self._connection_info:
                        self._connection_info[conn_id].last_used_at = time.time()
                        self._connection_info[conn_id].query_count += 1

            yield conn

            has_error = False

        except Exception as e:
            has_error = True

            # 记录错误
            if conn and hasattr(self, '_conn_id_mapping') and id(conn) in self._conn_id_mapping:
                conn_id = self._conn_id_mapping[id(conn)]
                with self._lock:
                    if conn_id in self._connection_info:
                        self._connection_info[conn_id].error_count += 1

            # 表不存在是正常的降级情况，使用debug级别
            if "does not exist" in str(e) or "Table with name" in str(e):
                logger.debug(f"数据库表不存在（正常降级）: {e}")
            else:
                logger.error(f"数据库连接使用错误: {e}")
            raise

        finally:
            if conn:
                if has_error:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass

                try:
                    conn.unregister('temp_batch')
                except Exception:
                    pass

                try:
                    if temp_connection:
                        try:
                            conn.close()
                        except Exception:
                            pass
                    elif self._is_connection_valid(conn):
                        try:
                            self._pool.put(conn)
                        except Exception:
                            try:
                                conn.close()
                            except Exception:
                                pass
                    else:
                        try:
                            new_conn = self._create_connection()
                            if new_conn:
                                self._pool.put(new_conn)
                        except Exception:
                            pass
                        finally:
                            try:
                                conn.close()
                            except Exception:
                                pass
                except Exception as e:
                    logger.error(f"归还连接到池中失败: {e}")
                    try:
                        conn.close()
                    except Exception:
                        pass

    def _is_connection_valid(self, conn: duckdb.DuckDBPyConnection) -> bool:
        """检查连接是否有效"""
        try:
            conn.execute("SELECT 1").fetchall()
            return True
        except Exception:
            return False

    def health_check(self) -> Dict[str, Any]:
        """健康检查（增强版：包含读写完整性验证）"""
        try:
            # 修复：先获取统计信息，再获取连接（避免health_check本身占用连接影响统计）
            with self._lock:
                available_connections = self._pool.qsize()
                total_connections = self._total_connections
                # 修复：活跃连接数 = 总连接数 - 池中可用连接数
                # 因为连接要么在池中（可用），要么正在使用（活跃）
                active_connections = max(0, total_connections - available_connections)

            # 执行增强健康检查查询
            with self.get_connection() as conn:
                # 1. DuckDB 版本验证（替代仅 SELECT 1）
                version_result = conn.execute("SELECT version()").fetchone()
                duckdb_version = version_result[0] if version_result else "unknown"

                # 2. 读写完整性测试：使用 TEMP TABLE（连接隔离，不影响其他连接）
                rw_test_passed = False
                rw_test_error = None
                rw_test_rows = None
                try:
                    conn.execute("DROP TABLE IF EXISTS _health_rw_test")
                    conn.execute("CREATE TEMP TABLE _health_rw_test (id INTEGER, value VARCHAR)")
                    conn.execute("INSERT INTO _health_rw_test VALUES (1, 'health_check')")
                    rw_rows = conn.execute(
                        "SELECT id, value FROM _health_rw_test").fetchall()
                    conn.execute("DROP TABLE IF EXISTS _health_rw_test")
                    rw_test_rows = len(rw_rows)
                    # 行数与回读值都校验, TEMP 探针不证明主库可写
                    rw_test_passed = rw_rows == [(1, 'health_check')]
                except Exception as rw_err:
                    rw_test_error = str(rw_err)
                    logger.warning(f"DuckDB 读写完整性测试失败，降级为只读模式: {rw_err}")
                    try:
                        conn.execute("DROP TABLE IF EXISTS _health_rw_test")
                    except Exception:
                        pass

                # 3. 获取数据库信息
                db_info = conn.execute("PRAGMA database_list").fetchall()
                _tc = conn.execute(
                    "SELECT COUNT(*) FROM information_schema.tables "
                    "WHERE table_catalog = current_database()").fetchone()
                main_table_count = _tc[0] if _tc else 0

                # 修复：健康检查完成后，重新获取统计信息（因为get_connection可能改变了连接状态）
                with self._lock:
                    available_connections_after = self._pool.qsize()
                    total_connections_after = self._total_connections
                    active_connections_after = max(0, total_connections_after - available_connections_after)

                    stats = {
                        # 读写测试失败不得硬编码 healthy(批次10)
                        # 空主库不报健康; TEMP探针过也不冒充主库可写已验
                        'status': ('healthy' if (rw_test_passed and main_table_count > 0)
                                   else 'degraded'),
                        'main_table_count': main_table_count,
                        'main_db_writable_verified': False,
                        'database_path': self.database_path,
                        'pool_size': self.pool_size,
                        'total_connections': total_connections_after,
                        'active_connections': active_connections_after,
                        'available_connections': available_connections_after,
                        'duckdb_version': duckdb_version,
                        'database_info': db_info,
                        'rw_test_passed': rw_test_passed,
                        'rw_test_rows': rw_test_rows if rw_test_passed else None,
                        'rw_test_error': rw_test_error,
                        'config': self.config.to_dict()
                    }

                return stats

        except Exception as e:
            logger.error(f"健康检查失败: {e}")
            # 修复：即使健康检查失败，也返回当前的连接池统计信息
            try:
                with self._lock:
                    available_connections = self._pool.qsize()
                    total_connections = self._total_connections
                    active_connections = max(0, total_connections - available_connections)
                    return {
                        'status': 'unhealthy',
                        'error': str(e),
                        'database_path': self.database_path,
                        'pool_size': self.pool_size,
                        'total_connections': total_connections,
                        'active_connections': active_connections,
                        'available_connections': available_connections
                    }
            except Exception:
                return {
                    'status': 'unhealthy',
                    'error': str(e),
                    'database_path': self.database_path
                }

    def get_connection_stats(self) -> List[Dict[str, Any]]:
        """获取连接统计信息"""
        with self._lock:
            return [
                {
                    'connection_id': info.connection_id,
                    'database_path': info.database_path,
                    'created_at': info.created_at,
                    'last_used_at': info.last_used_at,
                    'is_active': info.is_active,
                    'query_count': info.query_count,
                    'error_count': info.error_count,
                    'uptime_seconds': time.time() - info.created_at
                }
                for info in self._connection_info.values()
            ]

    def close_all_connections(self):
        """
        关闭所有连接（优雅关闭）

        执行流程：
        1. 提交所有未完成的事务
        2. 执行CHECKPOINT（将WAL合并到主文件）
        3. 关闭所有连接
        """
        _failed = []
        try:
            logger.info(f"关闭DuckDB连接池: {self.database_path}")
            logger.info(f"   活跃连接: {self._active_connections}/{self._total_connections}")

            with self._lock:
                # 1. 关闭池中的连接（带checkpoint）
                closed_from_pool = 0; _closed_ids=set()
                while not self._pool.empty():
                    try:
                        conn = self._pool.get_nowait()
                        # 提交事务
                        try:
                            conn.commit()
                        except Exception as _ce:
                            _failed.append(f'commit:{_ce}')

                        # 执行checkpoint（合并WAL）
                        try:
                            conn.execute("CHECKPOINT")
                            logger.debug(f"   Checkpoint完成")
                        except Exception as e:
                            _failed.append(f"checkpoint:{e}"); logger.warning(f"   ⚠️ Checkpoint失败: {e}")

                        # 关闭连接
                        conn.close(); _closed_ids.add(id(conn))
                        closed_from_pool += 1
                    except Empty:
                        break
                    except Exception as e:
                        _failed.append(f'pool_close:{e}')
                        logger.error(f"   ❌ 关闭连接失败: {e}")

                # 2. 关闭所有记录的连接
                closed_from_registry = 0
                for conn_id, conn in list(self._all_connections.items()):
                    if id(conn) in _closed_ids:
                        self._connection_info[conn_id].is_active = False
                        del self._all_connections[conn_id]
                        continue
                    try:
                        # 提交事务
                        try:
                            conn.commit()
                        except Exception as _ce:
                            _failed.append(f'commit:{conn_id}:{_ce}')
                        try:
                            conn.execute("CHECKPOINT")
                        except Exception as _ke:
                            _failed.append(f'checkpoint:{conn_id}:{_ke}')

                        # 关闭
                        conn.close()
                        self._connection_info[conn_id].is_active = False
                        del self._all_connections[conn_id]
                        closed_from_registry += 1
                    except Exception as e:
                        _failed.append(f'close:{conn_id}:{e}')
                        logger.error(f"   ❌ 关闭连接 {conn_id} 失败: {e}")

                self._active_connections = sum(1 for _i in self._connection_info.values() if _i.is_active)
                logger.info(f"   已关闭连接: 池={closed_from_pool}, 注册={closed_from_registry}")
            if _failed:
                logger.error(f"DuckDB连接池关闭未完成: {_failed}")
                return False
            return True
        except Exception as e:
            logger.error(f"关闭连接时出错: {e}")
            return False


class DuckDBConnectionManager:
    """DuckDB连接管理器"""

    def __init__(self, config_file: Optional[str] = None):
        """
        初始化连接管理器

        Args:
            config_file: 配置文件路径
        """
        self._pools: Dict[str, DuckDBConnectionPool] = {}
        self._lock = threading.RLock()
        self._config_file = config_file
        self._default_config = DuckDBConfig()

        # 加载配置
        if config_file and Path(config_file).exists():
            self._load_config()

        logger.info("DuckDB连接管理器初始化完成")

    def _load_config(self):
        """加载配置文件"""
        try:
            with open(self._config_file, 'r', encoding='utf-8') as f:
                config_data = json.load(f)

            # 更新默认配置
            if 'duckdb' in config_data:
                duckdb_config = config_data['duckdb']
                for key, value in duckdb_config.items():
                    if hasattr(self._default_config, key):
                        setattr(self._default_config, key, value)

            logger.info(f"配置文件加载完成: {self._config_file}")

        except Exception as e:
            logger.error(f"加载配置文件失败: {e}")

    def apply_default_config(self, config: DuckDBConfig) -> bool:
        """R288：应用默认 DuckDB 配置到管理器（GUI 配置真正生效入口）

        更新 _default_config 并重建所有已存在的连接池，使后续业务连接
        （get_pool/get_connection 的 config=None 分支）均使用新配置。

        背景：GUI 原先经 DuckDBPerformanceOptimizer 在自建独立连接上 SET 参数，
        与业务连接池完全脱节（"配置假生效"）；本方法是替代该路径的最小接入点——
        DuckDBConnectionPool._apply_config 本就会对每个池连接 SET 配置，只需把
        用户配置注入到这里。

        Args:
            config: manager 版 DuckDBConfig（memory_limit/threads 等）

        Returns:
            是否应用成功
        """
        try:
            with self._lock:
                self._default_config = config
                _apply_failed=False
                for db_path in list(self._pools.keys()):
                    try:
                        _r=self._pools[db_path].close_all_connections()
                        if _r is False: raise RuntimeError('旧连接池关闭未确认')
                        del self._pools[db_path]
                        logger.info(f"应用新配置，已移除旧连接池: {db_path}")
                    except Exception as e:
                        _apply_failed=True; logger.error(f"移除旧连接池失败 {db_path}: {e}")
            if _apply_failed:
                logger.error("DuckDB默认配置应用未完成:旧池关闭失败保留")
                return False
            logger.info(
                f"DuckDB 默认配置已应用: memory_limit={config.memory_limit}, "
                f"threads={config.threads}, compression={config.compression}")
            return True
        except Exception as e:
            logger.error(f"应用 DuckDB 默认配置失败: {e}")
            return False

    def get_pool(self, database_path: str, pool_size: int = 10,
                 config: Optional[DuckDBConfig] = None) -> DuckDBConnectionPool:
        """
        获取或创建连接池

        Args:
            database_path: 数据库文件路径
            pool_size: 连接池大小
            config: DuckDB配置

        Returns:
            DuckDB连接池
        """
        # 标准化路径
        database_path = str(Path(database_path).resolve())

        with self._lock:
            if database_path not in self._pools:
                # 使用提供的配置或默认配置
                pool_config = config or self._default_config

                # 创建新的连接池
                pool = DuckDBConnectionPool(
                    database_path=database_path,
                    pool_size=pool_size,
                    config=pool_config
                )

                self._pools[database_path] = pool
                logger.info(f"创建新的连接池: {database_path}")

            return self._pools[database_path]

    @contextmanager
    def get_connection(self, database_path: str, pool_size: int = 10,
                       config: Optional[DuckDBConfig] = None):
        """
        获取数据库连接

        Args:
            database_path: 数据库文件路径
            pool_size: 连接池大小 (R292-HVD-B: 15→10, 与 get_pool 默认 10、
                      AssetDatabaseConfig.pool_size 默认 10 对齐; 池由首个调用者
                      定容且池满有临时连接逃生通道, 真实并发同库 ≤2-4, 收敛无影响)
            config: DuckDB配置
        """
        pool = self.get_pool(database_path, pool_size, config)
        with pool.get_connection() as conn:
            yield conn

    def health_check_all(self) -> Dict[str, Dict[str, Any]]:
        """检查所有连接池的健康状态"""
        results = {}

        with self._lock:
            for db_path, pool in self._pools.items():
                try:
                    results[db_path] = pool.health_check()
                except Exception as e:
                    results[db_path] = {
                        'status': 'error',
                        'error': str(e)
                    }

        return results

    def get_all_stats(self) -> Dict[str, List[Dict[str, Any]]]:
        """获取所有连接池的统计信息"""
        results = {}

        with self._lock:
            for db_path, pool in self._pools.items():
                try:
                    results[db_path] = pool.get_connection_stats()
                except Exception as e:
                    logger.error(f"获取连接池统计信息失败 {db_path}: {e}")
                    results[db_path] = []

        return results

    def close_all_pools(self) -> bool:
        """关闭所有连接池; 失败池保留可重试, 全成才报关闭完成"""
        _failed = []
        with self._lock:
            for db_path, pool in list(self._pools.items()):
                try:
                    _r=pool.close_all_connections()
                    if _r is False: raise RuntimeError('连接池关闭未确认')
                    del self._pools[db_path]
                    logger.info(f"连接池已关闭: {db_path}")
                except Exception as e:
                    _failed.append(db_path)
                    logger.error(f"关闭连接池失败 {db_path}: {e}")

        if _failed:
            logger.error(f"DuckDB连接池关闭未完成,失败保留: {_failed}")
            return False
        logger.info("所有DuckDB连接池已关闭")
        return True

    def remove_pool(self, database_path: str) -> bool:
        """移除指定的连接池"""
        database_path = str(Path(database_path).resolve())

        with self._lock:
            if database_path in self._pools:
                try:
                    _r=self._pools[database_path].close_all_connections()
                    if _r is False: raise RuntimeError('连接池关闭未确认')
                    del self._pools[database_path]
                    logger.info(f"连接池已移除: {database_path}")
                    return True
                except Exception as e:
                    logger.error(f"移除连接池失败 {database_path}: {e}")
                    return False
            return True

    def restart_pool(self, database_path: str, pool_size: int = 10,
                    config: Optional[DuckDBConfig] = None) -> bool:
        """
        重启数据库连接池（用于DuckDB进入受限模式时）

        Args:
            database_path: 数据库文件路径
            pool_size: 连接池大小 (R292-HVD-B: 15→10 与全局默认对齐)
            config: DuckDB配置

        Returns:
            是否成功重启
        """
        database_path = str(Path(database_path).resolve())

        try:
            logger.warning(f"正在重启数据库连接池: {database_path}")

            with self._lock:
                # 关闭并移除旧的连接池
                if database_path in self._pools:
                    try:
                        _r=self._pools[database_path].close_all_connections()
                        if _r is False: raise RuntimeError('连接池关闭未确认')
                        del self._pools[database_path]
                        logger.info(f"旧连接池已关闭: {database_path}")
                    except Exception as e:
                        logger.error(f"关闭旧连接池失败: {e}")
                        return False

                # 创建新的连接池
                pool_config = config or self._default_config
                pool = DuckDBConnectionPool(
                    database_path=database_path,
                    pool_size=pool_size,
                    config=pool_config
                )

                self._pools[database_path] = pool
                logger.info(f"新连接池已创建: {database_path}")

            logger.info(f"数据库连接池重启成功: {database_path}")
            return True

        except Exception as e:
            logger.error(f"❌ 重启数据库连接池失败 {database_path}: {e}")
            return False

    def rebuild_all_pools(self, pool_size: int = 10,
                          config: Optional[DuckDBConfig] = None) -> bool:
        """重建所有连接池为新容量（HVD-E: update_pool_size 运行时立即生效）

        逐池 close_all_connections + 删除 + 按 pool_size 重建。整体持 _lock
        （RLock 可重入），池满连接有临时逃生通道（本类 get_connection 30s 超时
        分支），重建中断窗口内业务连接短暂排队、不会断连。

        教训: apply_default_config (L659) 重建时不传 pool_size → 新池落回
        DuckDBConnectionPool.__init__ 默认 50 (L73), 用户配置静默失效。
        本方法必须显式传 pool_size。重建失败的单池按"缺池自愈"处理——
        get_pool (L712) 下次调用会自动按新容量补建。

        Args:
            pool_size: 新连接池大小 (范围 5-100, 由调用方 update_pool_size 校验)
            config: DuckDBConfig, 缺省沿用 _default_config

        Returns:
            是否全部成功（单池失败不影响其余池）
        """
        try:
            pool_config = config or self._default_config
            db_paths = list(self._pools.keys())
            success = True

            with self._lock:
                for db_path in db_paths:
                    try:
                        _r=self._pools[db_path].close_all_connections()
                        if _r is False: raise RuntimeError('连接池关闭未确认')
                        del self._pools[db_path]
                    except Exception as e:
                        logger.error(f"重建前关闭旧连接池失败 {db_path}（下次 get_pool 自愈）: {e}")
                        success = False
                        continue

                    try:
                        pool = DuckDBConnectionPool(
                            database_path=db_path,
                            pool_size=pool_size,
                            config=pool_config,
                        )
                        self._pools[db_path] = pool
                        logger.info(f"连接池已按新容量重建: {db_path} (pool_size={pool_size})")
                    except Exception as e:
                        logger.error(f"重建连接池失败 {db_path}（缺池自愈兜底）: {e}")
                        success = False

            logger.info(f"全部连接池重建完成: pool_size={pool_size}, 池数={len(self._pools)}")
            return success

        except Exception as e:
            logger.error(f"重建全部连接池失败: {e}")
            return False


# 全局连接管理器实例
_connection_manager: Optional[DuckDBConnectionManager] = None
_manager_lock = threading.Lock()


def get_connection_manager(config_file: Optional[str] = None) -> DuckDBConnectionManager:
    """获取全局连接管理器实例"""
    global _connection_manager

    with _manager_lock:
        if _connection_manager is None:
            _connection_manager = DuckDBConnectionManager(config_file)

        return _connection_manager


def initialize_duckdb_manager(config_file: Optional[str] = None) -> DuckDBConnectionManager:
    """初始化DuckDB连接管理器 (R292-HVD-A: 幂等化)

    原实现在单例已存在时 close_all_pools + 替换 _connection_manager 引用,
    而 SectorDataService 懒加载 (sector_data_service.py:87) 在生产路径触发本函数,
    重建后已缓存单例引用的组件 (AssetSeparatedDatabaseManager, 现收敛为
    get_connection_manager() 单例) 会持有被关池的旧实例 → 运行时双实例双池。
    改为幂等复用: 单例已存在时直接返回, 强制重建需求可走
    apply_default_config (L659) / restart_pool (L799), 与 R288/R289 配置注入
    (settings_dialog.py:679 / service_bootstrap.py:320) 全部作用于同一单例。
    """
    global _connection_manager

    with _manager_lock:
        if _connection_manager is not None:
            return _connection_manager

        _connection_manager = DuckDBConnectionManager(config_file)
        logger.info("DuckDB连接管理器已初始化")

        return _connection_manager


def cleanup_duckdb_manager():
    """清理DuckDB连接管理器"""
    global _connection_manager

    with _manager_lock:
        if _connection_manager is not None:
            if _connection_manager.close_all_pools() is False:
                logger.error("DuckDB连接管理器清理未完成,保留单例可重试")
                return False
            _connection_manager = None
            logger.info("DuckDB连接管理器已清理")
        return True
