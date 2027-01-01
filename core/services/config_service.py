from loguru import logger
"""
配置服务模块

负责应用配置的管理、持久化和同步。
集成了原ConfigManager、PluginConfigManager等的所有功能。
"""

import json
import os
import yaml
import threading
from typing import Dict, List, Optional, Any, Union
from pathlib import Path
from datetime import datetime
from .base_service import BaseService
from ..database.unified_sqlite_access import UnifiedSQLiteAccess

# PyQt5相关导入
try:
    from PyQt5.QtCore import QObject, pyqtSignal, QMutex, QMutexLocker
    PYQT5_AVAILABLE = True

    # 创建信号持有者类
    class ConfigSignals(QObject):
        """配置服务的信号类"""
        config_changed = pyqtSignal(str, object)
        theme_changed = pyqtSignal(str)

except ImportError:
    PYQT5_AVAILABLE = False
    # 创建模拟的QObject和pyqtSignal

    class QObject:
        def __init__(self):
            pass

    def pyqtSignal(*args, **kwargs):
        return lambda: None

    # 模拟的信号类
    class ConfigSignals(QObject):
        pass

# 导入配置类型
try:
    from utils.config_types import (
        ThemeConfig, ChartConfig, TradingConfig, DataConfig,
        UIConfig, LoggingConfig
    )
    from utils.theme_types import Theme
    from utils.theme_utils import load_theme_json_with_comments
except ImportError as e:
    logger.warning(f"配置类型导入失败: {e}")
    # 创建基本的配置类型
    ThemeConfig = dict
    ChartConfig = dict
    TradingConfig = dict
    DataConfig = dict
    UIConfig = dict
    LoggingConfig = dict
    Theme = dict

# 数据库路径
DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), 'data', 'factorweave_system.sqlite')


class ConfigService(BaseService):
    """
    统一配置服务

    功能：
    1. 应用配置的管理、持久化和同步
    2. 支持JSON文件和SQLite数据库存储
    3. 支持PyQt5信号通知配置变更
    4. 支持插件配置管理
    5. 支持主题配置管理
    6. 支持交易、数据、UI等各类配置
    """

    def __init__(self, config_file: str = None, use_sqlite: bool = True, **kwargs):
        """
        初始化配置服务

        Args:
            config_file: 配置文件路径
            use_sqlite: 是否使用SQLite存储
            **kwargs: 其他参数
        """
        # 先初始化BaseService
        super().__init__(**kwargs)

        # 如果PyQt5可用，创建ConfigSignals实例用于信号
        self._qt_object = None
        if PYQT5_AVAILABLE:
            self._qt_object = ConfigSignals()

        self._config_file = config_file or 'config/app_config.json'
        self._use_sqlite = use_sqlite
        self._config_data = {}
        self._default_config = {}
        self._config_watchers = {}
        self._load_degraded = False
        self.last_load_error = None

        # SQLite相关
        self._db_path = DB_PATH
        self._db_lock = threading.RLock()

        # 初始化配置存储
        self._initialize_storage()

        # 加载默认配置
        self._load_default_config()

        # 加载现有配置
        self._load_config()

        logger.info(f"ConfigService初始化完成 - 文件: {self._config_file}, SQLite: {self._use_sqlite}")

    def emit_config_changed(self, key: str, value: Any):
        """发射配置变更信号"""
        if self._qt_object and hasattr(self._qt_object, 'config_changed'):
            self._qt_object.config_changed.emit(key, value)

    def emit_theme_changed(self, theme_name: str):
        """发射主题变更信号"""
        if self._qt_object and hasattr(self._qt_object, 'theme_changed'):
            self._qt_object.theme_changed.emit(theme_name)

    def connect_config_changed(self, slot):
        """连接配置变更信号"""
        if self._qt_object and hasattr(self._qt_object, 'config_changed'):
            self._qt_object.config_changed.connect(slot)

    def connect_theme_changed(self, slot):
        """连接主题变更信号"""
        if self._qt_object and hasattr(self._qt_object, 'theme_changed'):
            self._qt_object.theme_changed.connect(slot)

    def _initialize_storage(self):
        """初始化配置存储"""
        try:
            if self._use_sqlite:
                self._init_sqlite()

            # 确保配置目录存在
            config_path = Path(self._config_file)
            config_path.parent.mkdir(parents=True, exist_ok=True)

        except Exception as e:
            logger.error(f"初始化配置存储失败: {e}")

    def _load_default_config(self):
        """加载默认配置"""
        try:
            self._setup_default_config()
        except Exception as e:
            logger.error(f"加载默认配置失败: {e}")

    def _load_config(self):
        """加载配置"""
        try:
            if self._use_sqlite:
                self._load_config_from_sqlite()
            else:
                self._load_config_from_file()
        except Exception as e:
            logger.error(f"加载配置失败: {e}")

    def _init_sqlite(self):
        """初始化SQLite数据库"""
        try:
            db_dir = os.path.dirname(self._db_path)
            os.makedirs(db_dir, exist_ok=True)

            db = UnifiedSQLiteAccess.get_instance(self._db_path)
            with db.get_connection() as conn:
                cursor = conn.cursor()

                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS app_config (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        type TEXT DEFAULT 'str',
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                ''')

                logger.info("SQLite配置数据库初始化成功")

        except Exception as e:
            logger.error(f"SQLite数据库初始化失败: {e}")
            raise

    def _setup_default_config(self):
        """设置默认配置"""
        self._default_config = {
            'app': {
                'name': 'FactorWeave-Quant',
                'version': '2.0.0',
                'debug': False,
                'auto_save': True,
                'save_interval': 300
            },
            'ui': {
                'theme': 'default',
                'font_family': 'Microsoft YaHei',
                'font_size': 10,
                'window_opacity': 1.0,
                'auto_start': False
            },
            'data': {
                'update_interval': 2000,
                'cache_enabled': True,
                'cache_size': 1000,
                'data_sources': ['eastmoney', 'tushare']
            },
            'trading': {
                'commission_rate': 0.0003,
                'min_commission': 5.0,
                'slippage': 0.0001,
                'interface_type': 'simulation'
            },
            'risk': {
                'max_daily_loss': 0.05,
                'max_single_trade': 0.1,
                'max_positions': 10,
                'stop_loss_enabled': True
            },
            'logging': {
                'level': 'INFO',
                'max_files': 10,
                'file_size': '10MB'
            }
        }

    def _load_config_from_file(self):
        """从文件加载配置"""
        try:
            if os.path.exists(self._config_file):
                with open(self._config_file, 'r', encoding='utf-8') as f:
                    self._config_data = json.load(f)
                logger.info(f"从文件加载配置成功: {self._config_file}")
            else:
                import copy as _c; self._config_data = _c.deepcopy(self._default_config)
                self._save_config_to_file()
                logger.info("使用默认配置并保存到文件")
        except Exception as e:
            logger.error(f"从文件加载配置失败: {e}")
            self._load_degraded = True
            self.last_load_error = str(e)
            import copy as _c; self._config_data = _c.deepcopy(self._default_config)

    def _load_config_from_sqlite(self):
        """从SQLite加载配置"""
        try:
            db = UnifiedSQLiteAccess.get_instance(self._db_path)
            with db.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute('SELECT key, value, type FROM app_config')
                rows = cursor.fetchall()

                import copy as _c; self._config_data = _c.deepcopy(self._default_config)

                for key, value, value_type in rows:
                    try:
                        if value_type == 'null':
                            parsed_value = None
                        elif value_type == 'json':
                            parsed_value = json.loads(value)
                        elif value_type == 'int':
                            parsed_value = int(value)
                        elif value_type == 'float':
                            parsed_value = float(value)
                        elif value_type == 'bool':
                            parsed_value = value.lower() == 'true'
                        else:
                            parsed_value = value

                        keys = key.split('.')
                        current = self._config_data
                        for k in keys[:-1]:
                            if k not in current:
                                current[k] = {}
                            current = current[k]
                        current[keys[-1]] = parsed_value

                    except Exception as e:
                        logger.warning(f"解析配置项失败 {key}: {e}")
                        self._load_degraded=True; self.last_load_error=str(e)

                logger.info("从SQLite加载配置成功")

        except Exception as e:
            logger.error(f"从SQLite加载配置失败: {e}")
            self._load_degraded = True
            self.last_load_error = str(e)
            import copy as _c; self._config_data = _c.deepcopy(self._default_config)

    def _save_config_to_file(self) -> bool:
        """保存配置到文件"""
        try:
            _tmp=str(self._config_file)+f'.{__import__("os").getpid()}.{__import__("uuid").uuid4().hex}.tmp'
            with open(_tmp, 'w', encoding='utf-8') as f:
                json.dump(self._config_data, f, ensure_ascii=False, indent=2)
            __import__('os').replace(_tmp, self._config_file)
            logger.info(f"配置保存到文件成功: {self._config_file}")
            return True
        except Exception as e:
            logger.error(f"保存配置到文件失败: {e}")
            raise

    def _merge_config(self, target: Dict, source: Dict):
        """合并配置"""
        for key, value in source.items():
            if key in target and isinstance(target[key], dict) and isinstance(value, dict):
                self._merge_config(target[key], value)
            else:
                target[key] = __import__('copy').deepcopy(value)

    def cleanup(self) -> bool:
        """清理资源;保存失败返False并留last_save_error,不报完成。"""
        try:
            if self._load_degraded:
                logger.warning("配置加载曾降级,跳过退出回写防覆盖原配置")
                return False
            if not self._save_config():
                self.last_save_error = 'cleanup保存配置失败'
                logger.error("配置服务清理保存失败,变更可能丢失")
                return False
            logger.info("配置服务资源清理完成")
            return True
        except Exception as e:
            self.last_save_error = str(e)
            logger.error(f"配置服务清理失败: {e}")
            return False

    def _do_dispose(self) -> None:
        """释放配置服务资源 (HVD-241-P1-C, 2026-08-02)

        Why: 容器注册服务 (bootstrap L731 register SINGLETON) 经 BaseService.dispose
             调用 _do_dispose 释放资源，此前仅暴露 cleanup() 未桥接 dispose 链，
             导致容器 dispose 时配置不落盘 (R78 铁律 #6 dispose 幂等)
        Fix: 桥接 cleanup() 保存配置 + 解除引用
        TDD: tests/test_r241_p0_bg_tasks_and_api_fixes.py T14
        """
        try:
            # 保存配置 (幂等: 重复 dispose 由 BaseService.dispose _disposed 短路)
            _ok = self.cleanup()
            if not _ok:
                raise RuntimeError('ConfigService dispose 保存未成功')

            # 解除外部引用
            self._qt_object = None
            self._config_watchers = {}
            logger.info("ConfigService _do_dispose 完成")

        except Exception as e:
            logger.warning(f"ConfigService _do_dispose 失败: {e}")
            raise  # 释放失败上抛,基类不置终态可重试

    # 向后兼容性方法
    def get(self, key: str, default: Any = None) -> Any:
        """
        获取配置值（向后兼容性方法）

        Args:
            key: 配置键，支持点分隔的嵌套键如 'ui.theme'
            default: 默认值

        Returns:
            配置值
        """
        try:
            # 分割键路径
            keys = key.split('.')
            value = self._config_data

            for k in keys:
                if isinstance(value, dict) and k in value:
                    value = value[k]
                else:
                    return default

            return __import__('copy').deepcopy(value)

        except Exception as e:
            logger.error(f"获取配置失败 '{key}': {e}")
            return default

    def get_all(self) -> Dict[str, Any]:
        """
        获取所有配置（向后兼容性方法）

        Returns:
            所有配置的字典
        """
        try:
            return __import__('copy').deepcopy(self._config_data)
        except Exception as e:
            logger.error(f"获取所有配置失败: {e}")
            raise  # 空配置不得被消费者覆盖保存

    def set(self, key: str, value: Any, save: bool = True) -> bool:
        """
        设置配置值（向后兼容性方法）

        Args:
            key: 配置键
            value: 配置值
            save: 是否立即保存

        Returns:
            是否成功设置
        """
        try:
            # 内存修改+保存+回滚同一临界区,防并发set被回滚/后落盘覆盖
            with self._db_lock:
                keys = key.split('.')
                config = self._config_data
                for k in keys[:-1]:
                    if k not in config:
                        config[k] = {}
                    config = config[k]
                old_value = __import__('copy').deepcopy(config.get(keys[-1]))
                value=__import__('copy').deepcopy(value)
                config[keys[-1]] = value
                if save:
                    _saved = (self._save_config_to_sqlite(key, value)
                              if self._use_sqlite else self._save_config_to_file())
                    if not _saved:
                        if old_value is None:
                            config.pop(keys[-1], None)
                        else:
                            config[keys[-1]] = old_value
                        logger.error(f"配置保存失败已回滚: {key}")
                        return False

            # 发送变更信号
            if old_value != value:
                self.emit_config_changed(key, value)

                # 特殊处理主题变更
                if key == 'ui.theme':
                    self.emit_theme_changed(str(value))

            return True

        except Exception as e:
            logger.error(f"设置配置失败 '{key}': {e}")
            return False

    def _save_config_to_sqlite(self, key: str, value: Any) -> bool:
        """保存单个配置到SQLite; 返回是否成功(不吞错假保存)。"""
        try:
            if value is None:
                value_str, value_type = 'null', 'null'
            elif isinstance(value, (dict, list)):
                value_str = json.dumps(value, ensure_ascii=False)
                value_type = 'json'
            elif isinstance(value, bool):
                value_str = str(value).lower()
                value_type = 'bool'
            elif isinstance(value, int):
                value_str = str(value)
                value_type = 'int'
            elif isinstance(value, float):
                value_str = str(value)
                value_type = 'float'
            else:
                value_str = str(value)
                value_type = 'str'

            db = UnifiedSQLiteAccess.get_instance(self._db_path)
            with db.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("DELETE FROM app_config WHERE key LIKE ? ESCAPE '\\'", (key.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'.%',))
                cursor.execute('''
                    INSERT OR REPLACE INTO app_config (key, value, type, updated_at)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ''', (key, value_str, value_type))
                conn.commit()

            return True
        except Exception as e:
            logger.error(f"保存配置到SQLite失败 '{key}': {e}")
            return False

    def _save_config(self) -> bool:
        """保存所有配置; 返回是否成功。"""
        try:
            if self._use_sqlite:
                return bool(self._save_all_config_to_sqlite())
            return bool(self._save_config_to_file())
        except Exception as e:
            logger.error(f"保存配置失败: {e}")
            return False

    def _save_all_config_to_sqlite(self):
        """保存所有配置到SQLite"""
        with self._db_lock:
            return self._save_all_config_to_sqlite_locked()

    def _save_all_config_to_sqlite_locked(self):
        try:
            def flatten_dict(d, parent_key='', sep='.'):
                """扁平化字典"""
                items = []
                for k, v in d.items():
                    new_key = f"{parent_key}{sep}{k}" if parent_key else k
                    if isinstance(v, dict) and v:
                        items.extend(flatten_dict(v, new_key, sep=sep).items())
                    else:
                        items.append((new_key, v))  # 空dict保留不丢弃
                return dict(items)

            flat_config = flatten_dict(__import__('copy').deepcopy(self._config_data))

            operations = []
            for key, value in flat_config.items():
                if value is None:
                    value_str, value_type = 'null', 'null'
                elif isinstance(value, (dict, list)):
                    value_str = json.dumps(value, ensure_ascii=False)
                    value_type = 'json'
                elif isinstance(value, bool):
                    value_str = str(value).lower()
                    value_type = 'bool'
                elif isinstance(value, int):
                    value_str = str(value)
                    value_type = 'int'
                elif isinstance(value, float):
                    value_str = str(value)
                    value_type = 'float'
                else:
                    value_str = str(value)
                    value_type = 'str'

                operations.append((
                    '''INSERT OR REPLACE INTO app_config (key, value, type, updated_at) 
                       VALUES (?, ?, ?, CURRENT_TIMESTAMP)''',
                    (key, value_str, value_type)
                ))

            db = UnifiedSQLiteAccess.get_instance(self._db_path)
            if operations:
                db.execute_in_transaction(operations)
            # 差集删除:已删/重置键重启不复活(默认键保留由flat_config含默认)
            with db.get_connection() as conn:
                existing = {r[0] for r in conn.execute('SELECT key FROM app_config').fetchall()}
                stale = existing - set(flat_config.keys())
                if stale:
                    conn.executemany('DELETE FROM app_config WHERE key=?', [(k,) for k in stale])
                    conn.commit()
            return True
        except Exception as e:
            logger.error(f"保存所有配置到SQLite失败: {e}")
            return False
