"""第三轮1000批次3: SQLite读锁/嵌套、后台循环、配置单表回归。"""
import sqlite3
import threading


def test_sqlite_read_only_does_not_block_writer_and_nesting(tmp_path):
    from core.database.unified_sqlite_access import UnifiedSQLiteAccess
    db = UnifiedSQLiteAccess(str(tmp_path / "t.db"))
    db.execute_write("CREATE TABLE t (x INTEGER)")
    db.execute_write("INSERT INTO t VALUES (1)")
    with db.get_connection(read_only=True) as conn:
        assert conn.execute("SELECT x FROM t").fetchone()[0] == 1
        # 嵌套重入不崩
        with db.get_connection(read_only=True) as inner:
            assert inner.execute("SELECT count(*) FROM t").fetchone()[0] == 1
        # 另一连接可写(读不持 RESERVED 锁)
        other = sqlite3.connect(str(tmp_path / "t.db"), timeout=2)
        other.execute("INSERT INTO t VALUES (2)")
        other.commit()
        other.close()
    assert db.execute("SELECT count(*) FROM t")[0][0] == 2


def test_background_loops_actually_start():
    # 三服务此前 _data_executor 不存在守卫恒假, 循环从未运行却打✓
    for mod_name, cls_name in [
            ("core.services.database_service", "DatabaseService"),
            ("core.services.cache_service", "CacheService"),
            ("core.services.plugin_service", "PluginService")]:
        import importlib
        cls = getattr(importlib.import_module(mod_name), cls_name)
        obj = cls.__new__(cls)
        started = []
        for loop in ("_checkpoint_loop", "_backup_loop", "_pool_maintenance_loop",
                     "_cleanup_loop", "_pattern_analysis_loop", "_persistence_loop",
                     "_health_check_loop"):
            setattr(obj, loop, lambda n=loop: started.append(n))
        obj._config = {"enable_access_pattern_analysis": True}
        cls._start_background_tasks(obj)
        assert started, f"{cls_name} 后台循环未启动"
        obj._data_executor.shutdown(wait=True)


def test_config_fallback_uses_app_config_single_table(tmp_path, monkeypatch):
    import utils.config_manager as cm
    monkeypatch.setattr(cm, "DB_PATH", str(tmp_path / "sys.db"))
    # 存量 config 表种子
    conn = sqlite3.connect(str(tmp_path / "sys.db"))
    conn.execute("CREATE TABLE config (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO config VALUES ('legacy', '\"v1\"')")
    conn.commit(); conn.close()
    mgr = cm.ConfigManager.__new__(cm.ConfigManager)
    mgr._config_service = None
    mgr._container_checked = False
    mgr._init_sqlite_fallback()
    mgr._ensure_config_service = lambda: None  # 隔离容器, 只测 fallback 单表
    assert mgr.get("legacy") == "v1"  # 迁移后可读
    assert mgr.set("new_key", 42) is True
    conn = sqlite3.connect(str(tmp_path / "sys.db"))
    rows = dict(conn.execute("SELECT key, value FROM app_config").fetchall())
    conn.close()
    assert rows["new_key"] == "42" and "legacy" in rows
