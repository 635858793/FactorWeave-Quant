"""
SQLite数据库连接配置工具

提供统一的数据库连接配置函数，包括：
- WAL（Write-Ahead Logging）模式
- 外键约束
- 性能优化参数

所有服务文件应使用 configure_connection() 来配置新建的SQLite连接。

版本: 1.0
作者: FactorWeave-Quant Team
日期: 2025-01-27
"""

import sqlite3
from typing import Optional

def configure_connection(conn: sqlite3.Connection) -> None:
    """
    配置数据库连接（WAL、外键、性能优化）并逐项回读校验。

    事务内PRAGMA journal_mode/foreign_keys等静默无效:先查in_transaction,
    在事务中直接抛错明示,不得假装已配置。:memory:不支持WAL,显式
    走内存模式(memory journal+其余pragma回读),不恒失败也不冒充WAL。
    """
    if conn.in_transaction:
        raise RuntimeError("configure_connection须在事务外调用:事务内PRAGMA静默无效,拒绝假配置")
    _mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()
    _mode = str(_mode[0]).lower() if _mode else ''
    if _mode == 'memory':
        pass  # :memory: 显式内存模式,无WAL
    elif _mode != 'wal':
        raise RuntimeError(f"WAL启用失败,实际模式={_mode!r}")
    for _pragma, _expect in (("synchronous=NORMAL", None),
                             ("foreign_keys=ON", 1),
                             ("cache_size=-64000", -64000),
                             ("busy_timeout=5000", 5000)):
        conn.execute(f"PRAGMA {_pragma}")
        _name = _pragma.split('=')[0]
        _row = conn.execute(f"PRAGMA {_name}").fetchone()
        _got = _row[0] if _row else None
        if _name == 'synchronous':
            _ok = _got in (1, '1', 'NORMAL', 'normal')
        else:
            _ok = _got == _expect
        if not _ok:
            raise RuntimeError(f"PRAGMA {_pragma} 回读不符: {_got!r}")

def create_configured_connection(db_path: str, check_same_thread: bool = False) -> sqlite3.Connection:
    """
    创建并配置SQLite连接的一站式函数

    Args:
        db_path: 数据库文件路径
        check_same_thread: 是否限制线程安全

    Returns:
        已配置的SQLite连接对象
    """
    if not isinstance(check_same_thread, bool):
        raise ValueError("check_same_thread 须为bool,字符串不反转语义")
    conn = sqlite3.connect(db_path, check_same_thread=check_same_thread)
    try:
        configure_connection(conn)
    except Exception:
        conn.close(); raise
    return conn
