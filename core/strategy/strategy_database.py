from core.bool_parsing import strict_bool
from loguru import logger
#!/usr/bin/env python3
"""
策略数据库管理器

提供策略的数据库存储、查询、修改、导入和删除功能
已统一接入DatabaseService，使用连接池管理
"""

import sqlite3
import json
import pickle
from typing import Dict, List, Optional, Any, Tuple
from datetime import datetime
from pathlib import Path
import threading
from contextlib import contextmanager

from core.system_adapters import get_config, get_data_validator
from .base_strategy import BaseStrategy, StrategySignal, StrategyParameter

ALLOWED_CLASS_PREFIXES=('core.strategy.','strategies.','plugins.strategies.')
def is_allowed_class_path(class_path):
    return bool(class_path) and '.' in class_path and class_path.startswith(ALLOWED_CLASS_PREFIXES)
def _strict_json_loads(text):
    """拒重复键/NaN/Infinity 常量与溢出浮点(1e999),不把后值覆盖
    或非有限 metadata 洗进导出;统一走 core.strict_json。"""
    from core.strict_json import strict_json_loads
    return strict_json_loads(text)


class StrategyDatabaseManager:
    """策略数据库管理器 - 统一接入DatabaseService"""

    # 导出总参数行预算:单策略10001行x5000策略无总量上限会物化数千万行
    _EXPORT_MAX_PARAMETER_ROWS = 100000
    _EXPORT_MAX_STRATEGIES = 5000
    # iter217:参数写入上限——单策略<=10000(读侧10001行截断披露,
    # 写20000读回截断是静默丢参数);导入总量与导出预算同口径
    # <=100000。超限写入前整批拒绝,不落盘/不删旧参数。
    _MAX_PARAMETERS_PER_STRATEGY = 10000
    _IMPORT_MAX_PARAMETER_ROWS = 100000

    @classmethod
    def _validate_parameter_count(cls, parameters, context='parameters'):
        """写入前校验参数数:非dict/超单策略上限抛ValueError。"""
        if not isinstance(parameters, dict):
            raise ValueError(f'{context}须dict: {type(parameters).__name__}')
        if len(parameters) > cls._MAX_PARAMETERS_PER_STRATEGY:
            raise ValueError(
                f'{context}参数数{len(parameters)}超单策略上限'
                f'{cls._MAX_PARAMETERS_PER_STRATEGY},整批拒绝不落盘')

    def __init__(self, database_service):
        """
        初始化数据库管理器

        Args:
            database_service: DatabaseService实例，用于连接池管理（必填）
        """
        if database_service is None:
            raise ValueError("database_service参数不能为None，StrategyDatabaseManager必须通过DatabaseService管理")

        self.logger = logger.bind(module="strategy_database")
        self.config = get_config()
        self.validator = get_data_validator()

        self._database_service = database_service
        self._pool_name = "strategy_sqlite"
        self._lock = threading.RLock()
        self._writes_since_cleanup = 0
        self.last_cleanup_error = None

        self._init_database()
        self.logger.info("策略数据库管理器初始化完成，使用DatabaseService连接池")

    def _init_database(self):
        """初始化数据库表结构"""
        with self._get_connection() as conn:
            cursor = conn.cursor()

            # 策略基本信息表
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS strategies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE NOT NULL,
                    strategy_type TEXT NOT NULL,
                    version TEXT NOT NULL DEFAULT '1.0.0',
                    author TEXT DEFAULT '',
                    description TEXT DEFAULT '',
                    category TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    is_active BOOLEAN DEFAULT 1,
                    metadata TEXT DEFAULT '{}',
                    class_path TEXT NOT NULL
                )
            ''')

            # 策略参数表
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS strategy_parameters (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    strategy_id INTEGER NOT NULL,
                    param_name TEXT NOT NULL,
                    param_value TEXT NOT NULL,
                    param_type TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    min_value TEXT DEFAULT NULL,
                    max_value TEXT DEFAULT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (strategy_id) REFERENCES strategies (id) ON DELETE CASCADE,
                    UNIQUE(strategy_id, param_name)
                )
            ''')

            # 策略执行历史表
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS strategy_executions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    strategy_id INTEGER NOT NULL,
                    execution_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    data_hash TEXT NOT NULL,
                    signals_count INTEGER DEFAULT 0,
                    execution_duration REAL DEFAULT 0.0,
                    success BOOLEAN DEFAULT 1,
                    error_message TEXT DEFAULT NULL,
                    performance_metrics TEXT DEFAULT '{}',
                    FOREIGN KEY (strategy_id) REFERENCES strategies (id) ON DELETE CASCADE
                )
            ''')

            # 策略信号表
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS strategy_signals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    execution_id INTEGER NOT NULL,
                    timestamp TIMESTAMP NOT NULL,
                    signal_type TEXT NOT NULL,
                    price REAL NOT NULL,
                    confidence REAL NOT NULL,
                    reason TEXT DEFAULT '',
                    stop_loss REAL DEFAULT NULL,
                    take_profit REAL DEFAULT NULL,
                    metadata TEXT DEFAULT '{}',
                    FOREIGN KEY (execution_id) REFERENCES strategy_executions (id) ON DELETE CASCADE
                )
            ''')

            # 创建索引提高查询性能
            cursor.execute(
                'CREATE INDEX IF NOT EXISTS idx_strategies_name ON strategies (name)')
            cursor.execute(
                'CREATE INDEX IF NOT EXISTS idx_strategies_type ON strategies (strategy_type)')
            cursor.execute(
                'CREATE INDEX IF NOT EXISTS idx_strategies_category ON strategies (category)')
            cursor.execute(
                'CREATE INDEX IF NOT EXISTS idx_executions_strategy ON strategy_executions (strategy_id)')
            cursor.execute(
                'CREATE INDEX IF NOT EXISTS idx_signals_execution ON strategy_signals (execution_id)')
            cursor.execute(
                'CREATE INDEX IF NOT EXISTS idx_signals_timestamp ON strategy_signals (timestamp)')

            conn.commit()

    @contextmanager
    def _get_connection(self, auto_commit=True):
        """获取数据库连接 - 通过DatabaseService连接池"""
        with self._lock:
            with self._database_service.get_connection(self._pool_name) as db_conn:
                conn = db_conn.connection
                conn.row_factory = sqlite3.Row
                try:
                    yield conn
                    if strict_bool(auto_commit):  # "false" 不得提交
                        conn.commit()
                except Exception as e:
                    conn.rollback()
                    raise
                
    @contextmanager
    def transaction(self):
        """事务上下文管理器 - 通过DatabaseService连接池"""
        with self._lock:
            with self._database_service.get_connection(self._pool_name) as db_conn:
                conn = db_conn.connection
                conn.row_factory = sqlite3.Row
                try:
                    yield conn
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    logger.error(f"事务执行失败，已回滚: {e}")
                    raise

    def register_strategy(self, strategy_class: type, metadata: Dict[str, Any]) -> int:
        """
        注册策略到数据库

        Args:
            strategy_class: 策略类
            metadata: 策略元数据

        Returns:
            策略ID
        """
        try:
            # 验证策略类
            if not issubclass(strategy_class, BaseStrategy):
                raise ValueError(f"策略类必须继承自BaseStrategy: {strategy_class}")

            # 提取策略信息
            strategy_name = metadata.get('name', strategy_class.__name__)
            class_path = f"{strategy_class.__module__}.{strategy_class.__name__}"
            # iter217:参数数写入前校验,超限整批拒绝不落盘
            if metadata.get('parameters') is not None:
                self._validate_parameter_count(
                    metadata.get('parameters'), 'register parameters')

            with self._get_connection() as conn:
                cursor = conn.cursor()

                # 检查策略是否已存在
                cursor.execute(
                    'SELECT id, is_active FROM strategies WHERE name = ?', (strategy_name,))
                existing = cursor.fetchone()
                if existing and not strict_bool(existing['is_active']):
                    self.logger.warning(f"已禁用策略重注册拒绝: {strategy_name}")
                    self.last_register_disabled = strategy_name
                    raise ValueError(f"策略已禁用,拒绝重注册: {strategy_name}")

                if existing:
                    # 更新现有策略
                    strategy_id = existing['id']
                    cursor.execute('''
                        UPDATE strategies SET
                            strategy_type = ?, version = ?, author = ?, description = ?,
                            category = ?, updated_at = CURRENT_TIMESTAMP, metadata = ?, class_path = ?
                        WHERE id = ? AND is_active = 1
                    ''', (
                        metadata.get('strategy_type', 'CUSTOM'),
                        metadata.get('version', '1.0.0'),
                        metadata.get('author', ''),
                        metadata.get('description', ''),
                        metadata.get('category', ''),
                        json.dumps(metadata, allow_nan=False),
                        class_path,
                        strategy_id
                    ))
                    if cursor.rowcount != 1:
                        raise ValueError(
                            f"策略并发禁用/不存在,注册CAS拒绝: {strategy_name}")
                    self.logger.info(
                        f"更新策略: {strategy_name} (ID: {strategy_id})")
                else:
                    # 插入新策略
                    cursor.execute('''
                        INSERT INTO strategies (name, strategy_type, version, author, description, category, metadata, class_path)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ''', (
                        strategy_name,
                        metadata.get('strategy_type', 'CUSTOM'),
                        metadata.get('version', '1.0.0'),
                        metadata.get('author', ''),
                        metadata.get('description', ''),
                        metadata.get('category', ''),
                        json.dumps(metadata, allow_nan=False),
                        class_path
                    ))
                    strategy_id = cursor.lastrowid
                    self.logger.info(
                        f"注册新策略: {strategy_name} (ID: {strategy_id})")

                _params = metadata.get('parameters')
                if isinstance(_params, dict) and (_params or metadata.get('clear_parameters') is True):
                    cursor.execute('DELETE FROM strategy_parameters WHERE strategy_id=?',(strategy_id,))
                    for _pn,_pv in _params.items():
                        _val=_pv.get('value') if isinstance(_pv,dict) else _pv
                        _pt=(_pv.get('type') if isinstance(_pv,dict) else None) or type(_val).__name__
                        cursor.execute("INSERT INTO strategy_parameters (strategy_id,param_name,param_value,param_type,description,min_value,max_value) VALUES (?,?,?,?,?,?,?)",
                            (strategy_id,_pn,self._serialize_value(_val),_pt,(_pv.get('description','') if isinstance(_pv,dict) else ''),
                             self._serialize_value(_pv.get('min_value')) if isinstance(_pv,dict) and _pv.get('min_value') is not None else None,
                             self._serialize_value(_pv.get('max_value')) if isinstance(_pv,dict) and _pv.get('max_value') is not None else None))
                return strategy_id

        except Exception as e:
            self.logger.error(f"注册策略失败 {strategy_class}: {e}")
            raise

    def get_strategy_info(self, strategy_name: str) -> Optional[Dict[str, Any]]:
        """
        获取策略信息

        Args:
            strategy_name: 策略名称

        Returns:
            策略信息字典
        """
        try:
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    '''SELECT id, name, strategy_type, version, author, description,
                              category, created_at, updated_at, is_active, metadata, class_path
                       FROM strategies WHERE name = ? AND is_active = 1''', (strategy_name,))
                row = cursor.fetchone()

                if row:
                    strategy_info = dict(row)
                    strategy_info['metadata'] = _strict_json_loads(
                        strategy_info['metadata'])

                    # 获取参数信息:多取1行探截断,超上限必须披露
                    # parameters_truncated,不得静默少参数冒充完整
                    cursor.execute('''
                        SELECT param_name, param_value, param_type, description, min_value, max_value
                        FROM strategy_parameters WHERE strategy_id = ?
                        ORDER BY param_name LIMIT 10002
                    ''', (strategy_info['id'],))
                    _param_rows = cursor.fetchall()
                    _params_truncated = len(_param_rows) > 10001
                    if _params_truncated:
                        _param_rows = _param_rows[:10001]

                    parameters = {}
                    for param_row in _param_rows:
                        param_dict = dict(param_row)
                        param_name = param_dict['param_name']
                        parameters[param_name] = {
                            'value': self._deserialize_value(param_dict['param_value'], param_dict['param_type']),
                            'type': param_dict['param_type'],
                            'description': param_dict['description'],
                            'min_value': self._deserialize_value(param_dict['min_value'], param_dict['param_type']) if param_dict['min_value'] not in (None,'') else None,
                            'max_value': self._deserialize_value(param_dict['max_value'], param_dict['param_type']) if param_dict['max_value'] not in (None,'') else None
                        }

                    strategy_info['parameters'] = parameters
                    strategy_info['parameters_truncated'] = _params_truncated
                    if _params_truncated:
                        strategy_info['parameters_limit'] = 10001
                        self.last_parameters_truncated = True
                    else:
                        self.last_parameters_truncated = False
                    self.last_get_strategy_error = None
                    return strategy_info

                return None

        except Exception as e:
            self.logger.error(f"获取策略信息失败 {strategy_name}: {e}")
            self.last_get_strategy_error = str(e)
            return None

    def list_strategies(self, category: Optional[str] = None, strategy_type: Optional[str] = None, limit: int = 5000) -> List[Dict[str, Any]]:
        """
        列出策略

        Args:
            category: 策略分类过滤
            strategy_type: 策略类型过滤

        Returns:
            策略信息列表
        """
        try:
            with self._get_connection() as conn:
                cursor = conn.cursor()

                query = '''SELECT id, name, strategy_type, version, author, description,
                              category, created_at, updated_at, is_active, metadata, class_path
                           FROM strategies WHERE is_active = 1'''
                params = []

                if category:
                    query += ' AND category = ?'
                    params.append(category)

                if strategy_type:
                    query += ' AND strategy_type = ?'
                    params.append(strategy_type)

                _lim = (_ for _ in ()).throw(ValueError('limit非法')) if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0 else min(limit, 5000)
                query += f' ORDER BY name LIMIT {_lim + 1}'

                cursor.execute(query, params)
                strategies = []

                _rows = cursor.fetchall()
                self.last_list_truncated = len(_rows) > _lim
                for row in _rows[:_lim]:
                    strategy_info = dict(row)
                    try:
                        strategy_info['metadata'] = _strict_json_loads(
                            strategy_info['metadata']) if strategy_info.get('metadata') else {}
                    except Exception:
                        # 一行坏JSON不毒化整批:保留行并标记
                        strategy_info['metadata'] = {}
                        strategy_info['metadata_error'] = 'invalid_json'
                    strategies.append(strategy_info)

                self.last_list_strategies_error = None
                return strategies

        except Exception as e:
            self.logger.error(f"列出策略失败: {e}")
            self.last_list_strategies_error = str(e)
            return None  # 故障与真无策略[]区分

    def save_strategy_parameters(self, strategy_name: str, parameters: Dict[str, StrategyParameter]):
        """
        保存策略参数

        Args:
            strategy_name: 策略名称
            parameters: 参数字典
        """
        # iter217:写入前校验,超限整批拒绝且不删旧参数
        self._validate_parameter_count(parameters, 'save parameters')
        try:
            with self._get_connection() as conn:
                cursor = conn.cursor()

                # 获取策略ID
                cursor.execute(
                    'SELECT id, is_active FROM strategies WHERE name = ?', (strategy_name,))
                row = cursor.fetchone()
                if not row:
                    raise ValueError(f"策略不存在: {strategy_name}")
                if not strict_bool(row['is_active']):
                    raise ValueError(f"已禁用策略拒绝改参数: {strategy_name}")
                if not parameters:
                    raise ValueError("空参数集拒绝整表替换删光参数")

                strategy_id = row['id']

                # 跨进程CAS:写入带 is_active=1 条件,禁用并发发生则整批拒绝
                cursor.execute(
                    'UPDATE strategies SET updated_at = CURRENT_TIMESTAMP '
                    'WHERE id = ? AND is_active = 1', (strategy_id,))
                if cursor.rowcount != 1:
                    raise ValueError(f"已禁用策略拒绝改参数(CAS): {strategy_name}")

                # 删除现有参数
                cursor.execute(
                    'DELETE FROM strategy_parameters WHERE strategy_id = ?', (strategy_id,))

                # 插入新参数
                for param_name, param in parameters.items():
                    cursor.execute('''
                        INSERT INTO strategy_parameters 
                        (strategy_id, param_name, param_value, param_type, description, min_value, max_value)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    ''', (
                        strategy_id,
                        param_name,
                        self._serialize_value(param.value),
                        param.param_type.__name__,
                        param.description,
                        self._serialize_value(
                            param.min_value) if param.min_value is not None else None,
                        self._serialize_value(
                            param.max_value) if param.max_value is not None else None
                    ))

                conn.commit()
                self.logger.info(
                    f"保存策略参数: {strategy_name} ({len(parameters)}个参数)")

        except Exception as e:
            self.logger.error(f"保存策略参数失败 {strategy_name}: {e}")
            raise

    def save_execution_result(self, strategy_name: str, data_hash: str, signals: List[StrategySignal],
                              execution_time: float, success: bool, error_message: Optional[str] = None,
                              performance_metrics: Optional[Dict[str, Any]] = None) -> int:
        """
        保存策略执行结果

        Args:
            strategy_name: 策略名称
            data_hash: 数据哈希
            signals: 生成的信号列表
            execution_time: 执行时间
            success: 是否成功
            error_message: 错误信息
            performance_metrics: 性能指标

        Returns:
            执行记录ID
        """
        import math as _m
        success = strict_bool(success)
        if isinstance(execution_time,bool) or not isinstance(execution_time,(int,float)) or not _m.isfinite(execution_time) or execution_time<0:
            raise ValueError('execution_time非法')
        if signals is None:
            signals = []
        if not isinstance(signals, (list, tuple)):
            raise ValueError('signals须列表')
        signals = list(signals)
        if len(signals) > 100000:
            raise ValueError(f'signals超100000上限拒绝落盘: {len(signals)}')
        from datetime import datetime as _dt, timedelta as _td
        for _s in signals:
            _price = getattr(_s, 'price', None)
            if isinstance(_price, bool) or not isinstance(_price, (int, float)) \
                    or not _m.isfinite(_price) or _price <= 0:
                raise ValueError(f'信号price须有限正数拒绝落盘: {_price!r}')
            _conf = getattr(_s, 'confidence', None)
            if isinstance(_conf, bool) or not isinstance(_conf, (int, float)) \
                    or not _m.isfinite(_conf) or not (0 <= _conf <= 1):
                raise ValueError(f'信号confidence须[0,1]拒绝落盘: {_conf!r}')
            _ts=getattr(_s,'timestamp',None)
            if _ts is not None and _ts > _dt.now(_ts.tzinfo)+_td(seconds=60):
                raise ValueError('信号timestamp在未来拒绝落盘')
        try:
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    'SELECT id, is_active FROM strategies WHERE name = ?', (strategy_name,))
                row = cursor.fetchone()
                if not row:
                    raise ValueError(f"策略不存在: {strategy_name}")
                if not strict_bool(row['is_active']):
                    raise ValueError(f"已禁用策略拒绝保存执行结果: {strategy_name}")
                strategy_id = row['id']
                # 跨进程CAS:写入带 is_active=1 条件,禁用并发发生则拒绝
                cursor.execute(
                    'UPDATE strategies SET updated_at = CURRENT_TIMESTAMP '
                    'WHERE id = ? AND is_active = 1', (strategy_id,))
                if cursor.rowcount != 1:
                    raise ValueError(f"已禁用策略拒绝保存执行结果(CAS): {strategy_name}")
                # 插入执行记录
                cursor.execute('''
                    INSERT INTO strategy_executions
                    (strategy_id, execution_time, data_hash, signals_count, execution_duration, success, error_message, performance_metrics)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    strategy_id,
                    __import__('datetime').datetime.now().isoformat(),  # 与引擎本地naive同口径,不用UTC默认
                    data_hash,
                    len(signals),
                    execution_time,
                    success,
                    error_message,
                    json.dumps(performance_metrics or {}, allow_nan=False)
                ))

                execution_id = cursor.lastrowid

                # 插入信号记录(分批,上限100000已在落盘门校验)
                for _off in range(0, len(signals), 1000):
                    signal_data = []
                    for signal in signals[_off:_off + 1000]:
                        signal_data.append((
                            execution_id,
                            signal.timestamp.isoformat(),
                            signal.signal_type.value,
                            signal.price,
                            signal.confidence,
                            signal.reason,
                            signal.stop_loss,
                            signal.take_profit,
                            json.dumps(signal.metadata if hasattr(
                                signal, 'metadata') else {}, allow_nan=False)
                        ))
                    cursor.executemany('''
                        INSERT INTO strategy_signals
                        (execution_id, timestamp, signal_type, price, confidence, reason, stop_loss, take_profit, metadata)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ''', signal_data)

                conn.commit()
                self.logger.info(
                    f"保存执行结果: {strategy_name} (执行ID: {execution_id}, 信号数: {len(signals)})")
                # 周期清理(迭代109:此前只有atexit关停调用,长驻进程
                # executions+signals无界增长);每500次写入触发一次
                with self._lock:
                    self._writes_since_cleanup += 1
                    _due = self._writes_since_cleanup >= 500
                    if _due:
                        self._writes_since_cleanup = 0
                if _due:
                    try:
                        self.cleanup_old_data(30)
                    except Exception as _ce:
                        self.last_cleanup_error = str(_ce)
                        self.logger.error(f"周期清理旧数据失败: {_ce}")
                return execution_id

        except Exception as e:
            self.logger.error(f"保存执行结果失败 {strategy_name}: {e}")
            raise

    def delete_strategy(self, strategy_name: str) -> bool:
        """
        删除策略（软删除）

        Args:
            strategy_name: 策略名称

        Returns:
            是否删除成功
        """
        try:
            with self._get_connection() as conn:
                cursor = conn.cursor()

                cursor.execute(
                    'UPDATE strategies SET is_active = 0 WHERE name = ? AND is_active = 1', (strategy_name,))

                if cursor.rowcount > 0:
                    conn.commit()
                    self.logger.info(f"删除策略: {strategy_name}")
                    return True
                else:
                    self.logger.warning(f"策略不存在: {strategy_name}")
                    return False

        except Exception as e:
            self.logger.error(f"删除策略失败 {strategy_name}: {e}")
            return False

    def import_strategies(self, strategies_data):
        success_count=failure_count=0
        # iter217:导入总量预检——全批参数行超预算整批拒绝不落盘
        # (单策略超限在逐条写入前校验,该条失败不影响其余合法条)
        strategies_data = list(strategies_data)
        _total_params = sum(
            len(_sd.get('parameters'))
            for _sd in strategies_data
            if isinstance(_sd, dict)
            and isinstance(_sd.get('parameters'), dict))
        if _total_params > self._IMPORT_MAX_PARAMETER_ROWS:
            self.last_import_error = (
                f'import_parameter_rows_exceeded:{_total_params}>'
                f'{self._IMPORT_MAX_PARAMETER_ROWS},请分批导入')
            self.logger.error(self.last_import_error)
            return 0, len(strategies_data)
        self.last_import_error = None
        for strategy_data in strategies_data:
            try:
                if not self.validator.validate_strategy_data(strategy_data):
                    failure_count+=1; continue
                class_path=strategy_data.get('class_path','') or ''
                if not class_path or not is_allowed_class_path(class_path):
                    self.logger.warning(f"拒绝非白名单 class_path: {class_path}")
                    failure_count+=1; continue
                # iter217:单策略参数数写入前校验,超限该条整批拒绝
                # 不落盘(策略行也不写/不改,旧参数保留)
                if strategy_data.get('parameters') is not None:
                    self._validate_parameter_count(
                        strategy_data.get('parameters'),
                        'import parameters')
                with self._get_connection() as conn:
                    cur=conn.cursor()
                    cur.execute('SELECT id,is_active FROM strategies WHERE name=?',(strategy_data['name'],))
                    row=cur.fetchone()
                    vals=(strategy_data.get('strategy_type','CUSTOM'),strategy_data.get('version','1.0.0'),
                          strategy_data.get('author',''),strategy_data.get('description',''),
                          strategy_data.get('category',''),json.dumps(strategy_data.get('metadata',{}), allow_nan=False),class_path)
                    _cur_active = strict_bool(row['is_active'] if hasattr(row,'keys') else row[1]) if row else None
                    _explicit_active = 'is_active' in strategy_data
                    if _explicit_active:
                        from core.bool_parsing import is_valid_bool_value as _ivb_sd
                        if not _ivb_sd(strategy_data.get('is_active')):
                            raise ValueError(f"is_active非法拒绝导入: {strategy_data.get('is_active')!r}")
                    if row and not _cur_active and not _explicit_active:
                        raise ValueError('已禁用策略拒绝导入改写')
                    if row:
                        sid=row['id'] if hasattr(row,'keys') else row[0]
                        if _explicit_active:
                            # 显式迁移:可禁用已启用/启用已禁用,CAS 核当前态+rowcount
                            _target = 1 if strict_bool(strategy_data.get('is_active')) else 0
                            cur.execute("UPDATE strategies SET strategy_type=?,version=?,author=?,description=?,category=?,metadata=?,class_path=?,is_active=?,updated_at=CURRENT_TIMESTAMP WHERE id=? AND is_active=?",vals+(_target,sid,1 if _cur_active else 0))
                        else:
                            cur.execute("UPDATE strategies SET strategy_type=?,version=?,author=?,description=?,category=?,metadata=?,class_path=?,updated_at=CURRENT_TIMESTAMP WHERE id=? AND is_active=1",vals+(sid,))  # 无显式字段导入不复活已禁用/不禁用
                        if cur.rowcount != 1:
                            raise ValueError('策略导入状态迁移CAS失败(rowcount!=1)')
                    else:
                        cur.execute("INSERT INTO strategies (name,strategy_type,version,author,description,category,metadata,class_path,is_active) VALUES (?,?,?,?,?,?,?,?,?)",(strategy_data['name'],)+vals+(1 if strict_bool(strategy_data.get('is_active', False)) else 0,))
                        sid=cur.lastrowid
                    params=strategy_data.get('parameters')
                    if params is not None and (params or strategy_data.get('clear_parameters') is True):
                        if not isinstance(params,dict): raise ValueError('parameters须dict')
                        cur.execute('DELETE FROM strategy_parameters WHERE strategy_id=?',(sid,))
                        for pname,pv in params.items():
                            if isinstance(pv,dict):
                                value=pv.get('value'); ptype=pv.get('type') or type(value).__name__
                                desc=pv.get('description',''); mn=pv.get('min_value'); mx=pv.get('max_value')
                            else:
                                value=pv; ptype=type(value).__name__; desc=''; mn=mx=None
                            cur.execute("INSERT INTO strategy_parameters (strategy_id,param_name,param_value,param_type,description,min_value,max_value) VALUES (?,?,?,?,?,?,?)",
                                (sid,pname,self._serialize_value(value),ptype,desc,
                                 self._serialize_value(mn) if mn is not None else None,
                                 self._serialize_value(mx) if mx is not None else None))
                    conn.commit(); success_count+=1
            except Exception as e:
                self.logger.error(f"导入策略失败 {strategy_data.get('name','Unknown')}: {e}"); failure_count+=1
        return success_count,failure_count

    def export_strategies(self, strategy_names: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """
        导出策略数据

        Args:
            strategy_names: 要导出的策略名称列表，如果为None则导出所有策略

        Returns:
            策略数据列表
        """
        self.last_export_truncated = False
        self.last_parameters_truncated = False
        self.last_export_error = None
        self.last_export_missing = []
        try:
            with self._get_connection() as conn:
                cursor = conn.cursor()

                if strategy_names is not None and (isinstance(strategy_names,(str,bytes)) or not isinstance(strategy_names,(list,tuple))):
                    self.last_export_error='strategy_names须列表'; return None
                if strategy_names is not None and len(strategy_names)==0:
                    return []  # 空选择不导出全部
                if strategy_names:
                    strategy_names=list(dict.fromkeys(strategy_names))
                    if len(strategy_names) > 5000:
                        self.last_export_error = 'strategy_names超5000上限'
                        return None
                    # 分块查询防SQLite变量上限
                    strategies = []
                    for _i in range(0, len(strategy_names), 500):
                        _chunk = list(strategy_names[_i:_i + 500])
                        placeholders = ','.join(['?' for _ in _chunk])
                        cursor.execute(f'''
                            SELECT id, name, strategy_type, version, author, description,
                                  category, created_at, updated_at, is_active, metadata, class_path
                            FROM strategies WHERE name IN ({placeholders})
                        ''', _chunk)
                        strategies.extend(cursor.fetchall())
                else:
                    cursor.execute(
                        '''SELECT id, name, strategy_type, version, author, description,
                              category, created_at, updated_at, is_active, metadata, class_path
                           FROM strategies LIMIT 5001''')  # 导出含禁用:备份恢复不得丢禁用策略
                    strategies = cursor.fetchall()
                    if len(strategies) > 5000:
                        self.last_export_error = '策略数超5000导出上限,请分批指定strategy_names'
                        return None
                if len(strategies) > self._EXPORT_MAX_STRATEGIES:
                    self.last_export_error = (
                        f'export_strategies_exceeded:{len(strategies)}>'
                        f'{self._EXPORT_MAX_STRATEGIES},请分批指定strategy_names')
                    return None
                # 总参数行预算预检:超限整体拒绝(last_export_error披露),
                # 不截断成部分导出冒充全量
                _budget = self._EXPORT_MAX_PARAMETER_ROWS
                _ids = [dict(_r).get('id') for _r in strategies]
                _total_param_rows = 0
                for _i in range(0, len(_ids), 500):
                    _chunk_ids = _ids[_i:_i + 500]
                    _ph = ','.join(['?' for _ in _chunk_ids])
                    cursor.execute(
                        f'SELECT COUNT(*) FROM strategy_parameters '
                        f'WHERE strategy_id IN ({_ph})', _chunk_ids)
                    _total_param_rows += int(cursor.fetchone()[0])
                    if _total_param_rows > _budget:
                        self.last_export_error = (
                            f'export_parameter_rows_exceeded:'
                            f'{_total_param_rows}>{_budget},请分批导出')
                        self.last_export_truncated = True
                        return None
                exported_data = []
                self.last_export_missing = []
                if strategy_names:
                    _found = {dict(_r).get('name') for _r in strategies}
                    self.last_export_missing = [_n for _n in strategy_names
                                                if _n not in _found]
                    if self.last_export_missing:
                        # 部分缺失披露,不静默少导出报全量成功
                        self.last_export_error = (
                            f"missing_strategies:{self.last_export_missing}")
                        self.logger.warning(
                            f"导出缺失策略: {self.last_export_missing}")
                _fetched_param_rows = 0
                for strategy in strategies:
                    strategy_data = dict(strategy)

                    # 获取参数:多取1行探截断(LIMIT 10002),超限披露不静默少参数
                    cursor.execute('''
                        SELECT param_name, param_value, param_type, description, min_value, max_value
                        FROM strategy_parameters WHERE strategy_id = ?
                        ORDER BY param_name LIMIT 10002
                    ''', (strategy['id'],))
                    parameters = cursor.fetchall()
                    _fetched_param_rows += len(parameters)
                    if _fetched_param_rows > _budget + len(strategies):
                        # 预检后并发新增突破预算:整体拒绝不部分导出
                        self.last_export_error = (
                            f'export_parameter_rows_exceeded:'
                            f'{_fetched_param_rows}>{_budget},请分批导出')
                        self.last_export_truncated = True
                        return None
                    _exp_params_truncated = len(parameters) > 10001
                    if _exp_params_truncated:
                        parameters = parameters[:10001]

                    _params, _dup_params = {}, []
                    for param in parameters:
                        if param['param_name'] in _params:
                            _dup_params.append(param['param_name'])
                            continue  # 冲突保留首行并披露,不静默覆盖
                        _params[param['param_name']] = {
                            'value': self._deserialize_value(param['param_value'], param['param_type']),
                            'type': param['param_type'],
                            'description': param['description'],
                            'min_value': self._deserialize_value(param['min_value'], param['param_type']) if param['min_value'] else None,
                            'max_value': self._deserialize_value(param['max_value'], param['param_type']) if param['max_value'] else None
                        }
                    strategy_data['parameters'] = _params
                    if _exp_params_truncated:
                        strategy_data['parameters_truncated'] = True
                        strategy_data['parameters_limit'] = 10001
                        self.last_export_truncated = True
                        self.last_parameters_truncated = True
                        self.last_export_error = (
                            f"parameters_truncated:{strategy_data.get('name')}")
                    if _dup_params:
                        strategy_data['parameters_error'] = (
                            f'duplicate_param_rows:{sorted(set(_dup_params))}')
                        self.last_export_error = strategy_data['parameters_error']

                    # 解析元数据
                    try:
                        strategy_data['metadata'] = _strict_json_loads(
                            strategy_data['metadata'])
                    except (json.JSONDecodeError, TypeError, ValueError) as _me:
                        strategy_data['metadata'] = {}
                        strategy_data['metadata_error'] = str(_me)
                        self.last_export_error = f"metadata_error:{strategy_data.get('name')}:{_me}"

                    exported_data.append(strategy_data)

                self.logger.info(f"成功导出 {len(exported_data)} 个策略")
                return exported_data

        except Exception as e:
            self.logger.error(f"导出策略失败: {e}")
            self.last_export_error = str(e)
            return None

    def export_strategy(self, strategy_name: str, output_path: Optional[str] = None) -> bool:
        """
        导出单个策略到文件

        Args:
            strategy_name: 策略名称
            output_path: 输出文件路径，如果为None则返回数据

        Returns:
            是否导出成功
        """
        try:
            # 导出策略数据
            strategy_data = self.export_strategies([strategy_name])
            if not strategy_data:
                self.logger.error(f"策略不存在或导出失败: {strategy_name}")
                return False

            strategy_info = strategy_data[0]
            if (getattr(self, 'last_export_missing', None)
                    or getattr(self, 'last_export_truncated', False)
                    or getattr(self, 'last_parameters_truncated', False)
                    or strategy_info.get('metadata_error')
                    or strategy_info.get('parameters_error')
                    or strategy_info.get('parameters_truncated')
                    or getattr(self, 'last_export_error', None)):
                self.logger.error(
                    f"策略导出不完整拒绝报成功: {strategy_name} "
                    f"missing={getattr(self,'last_export_missing',None)} "
                    f"error={getattr(self,'last_export_error',None)}")
                return False

            if not output_path:
                self.last_export_error = 'output_path_required'
                return False
            if output_path:
                # 保存到文件
                output_file = Path(output_path)
                output_file.parent.mkdir(parents=True, exist_ok=True)
                # 先 allow_nan=False 序列化(metadata/参数 NaN 在此失败),
                # 再同目录 tmp+replace 原子落盘
                _text = json.dumps(strategy_info, ensure_ascii=False,
                                   indent=2, default=str, allow_nan=False)
                import os as _os, tempfile as _tf
                _fd, _tmp = _tf.mkstemp(dir=str(output_file.parent),
                                        prefix='.tmp_export_', suffix='.tmp')
                try:
                    with _os.fdopen(_fd, 'w', encoding='utf-8') as f:
                        f.write(_text)
                    _os.replace(_tmp, output_file)
                except Exception:
                    try:
                        _os.unlink(_tmp)
                    except OSError:
                        pass
                    raise

                self.logger.info(f"策略已导出到文件: {output_path}")

            return True

        except Exception as e:
            self.logger.error(f"导出策略失败 {strategy_name}: {e}")
            return False

    def get_execution_history(self, strategy_name: str, limit: int = 100) -> List[Dict[str, Any]]:
        """
        获取策略执行历史

        Args:
            strategy_name: 策略名称
            limit: 返回记录数限制

        Returns:
            执行历史列表
        """
        if isinstance(limit,bool) or not isinstance(limit,int) or limit<=0:
            self.last_history_error='limit须正整数'; return None
        limit=min(limit,10000)
        try:
            with self._get_connection() as conn:
                cursor = conn.cursor()

                cursor.execute('''
                    SELECT e.*, s.name as strategy_name
                    FROM strategy_executions e
                    JOIN strategies s ON e.strategy_id = s.id
                    WHERE s.name = ?
                    ORDER BY e.execution_time DESC
                    LIMIT ?
                ''', (strategy_name, limit))

                executions = []
                for row in cursor.fetchall():
                    execution = dict(row)
                    try:
                        execution['performance_metrics'] = _strict_json_loads(
                            execution['performance_metrics']) if execution.get('performance_metrics') else {}
                    except Exception:
                        execution['performance_metrics'] = {}
                        execution['metrics_error'] = 'invalid_json'
                    executions.append(execution)

                return executions

        except Exception as e:
            self.logger.error(f"获取执行历史失败 {strategy_name}: {e}")
            self.last_history_error = str(e)
            return None

    def cleanup_old_data(self, days: int = 30):
        """
        清理旧数据

        Args:
            days: 保留天数
        """
        if isinstance(days,bool) or not isinstance(days,int) or not (1<=days<=3650): raise ValueError('days须1..3650整数,拒绝清全部')
        with self._get_connection() as conn:
            cursor = conn.cursor()
            # 新行本地naive带T,存量行DB默认CURRENT_TIMESTAMP为UTC空格
            # 格式;单一字符串cutoff对两类行一提前一延迟约1-1.5天
            # (迭代109),按格式分段cutoff各用同口径比较
            from datetime import datetime as _dt, timedelta as _td, timezone as _tz
            _cutoff_local = (_dt.now() - _td(days=days)).isoformat()
            _cutoff_utc = (_dt.now(_tz.utc) - _td(days=days)).strftime('%Y-%m-%d %H:%M:%S')
            _expired = ("((execution_time LIKE '%T%' AND execution_time < ?) "
                        "OR (execution_time NOT LIKE '%T%' AND execution_time < ?))")
            cursor.execute(
                f"DELETE FROM strategy_signals WHERE execution_id IN "
                f"(SELECT id FROM strategy_executions WHERE {_expired})",
                (_cutoff_local, _cutoff_utc))
            _sig_deleted = cursor.rowcount
            cursor.execute(
                f"DELETE FROM strategy_executions WHERE {_expired}",
                (_cutoff_local, _cutoff_utc))
            deleted_count = cursor.rowcount
            # 孤儿信号(执行行已被旧版清理删掉)此前永不回收
            cursor.execute(
                "DELETE FROM strategy_signals WHERE execution_id NOT IN "
                "(SELECT id FROM strategy_executions)")
            _orphan_deleted = cursor.rowcount
            conn.commit()
            self.last_cleanup_error = None
            self.logger.info(f"清理旧数据完成: 删除 {deleted_count} 条执行记录, {_sig_deleted} 条信号记录, {_orphan_deleted} 条孤儿信号")
            return deleted_count

    def _serialize_value(self, value: Any) -> str:
        """序列化值"""
        if value is None:
            return ''
        import math as _m
        if isinstance(value,float) and not _m.isfinite(value): raise ValueError('参数非有限拒绝落盘')
        return json.dumps(value, allow_nan=False)

    def _deserialize_value(self, value_str: str, param_type: str) -> Any:
        """反序列化值"""
        if not value_str:
            return None

        try:
            value = _strict_json_loads(value_str)

            # 类型转换
            if param_type == 'int':
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ValueError(f'int参数类型不符拒绝截断: {value!r}')
                return value
            elif param_type == 'float':
                if isinstance(value,bool) or not isinstance(value,(int,float)):
                    raise ValueError(f'float参数类型不符: {value!r}')
                import math as _m; _v=float(value)
                if not _m.isfinite(_v): raise ValueError('参数非有限')
                return _v
            elif param_type == 'bool':
                return strict_bool(value)
            elif param_type == 'str':
                if not isinstance(value, str):
                    raise ValueError(f'str参数类型不符: {value!r}')
                return value
            else:
                return value

        except (json.JSONDecodeError, ValueError, TypeError):
            # 旧裸值按类型严格解析,'false'不得真值启用;无法解析抛错不毒化
            if param_type=='bool': return strict_bool(value_str)
            if param_type=='int':
                _v = int(value_str)
                if str(_v) != value_str.strip():
                    raise ValueError(f'int参数截断拒绝: {value_str!r}')
                return _v
            if param_type=='float':
                import math as _m; _v=float(value_str)
                if not _m.isfinite(_v): raise ValueError('参数非有限')
                return _v
            if param_type=='str': return value_str
            raise ValueError(f'参数反序列化失败: {param_type}={value_str!r}')

    def get_database_stats(self) -> Dict[str, Any]:
        """获取数据库统计信息"""
        try:
            with self._get_connection() as conn:
                cursor = conn.cursor()

                stats = {}

                # 策略统计
                cursor.execute(
                    'SELECT COUNT(*) as count FROM strategies WHERE is_active = 1')
                stats['active_strategies'] = cursor.fetchone()['count']

                cursor.execute(
                    'SELECT COUNT(*) as count FROM strategies WHERE is_active = 0')
                stats['deleted_strategies'] = cursor.fetchone()['count']

                # 执行统计
                cursor.execute(
                    'SELECT COUNT(*) as count FROM strategy_executions')
                stats['total_executions'] = cursor.fetchone()['count']

                cursor.execute(
                    'SELECT COUNT(*) as count FROM strategy_executions WHERE success = 1')
                stats['successful_executions'] = cursor.fetchone()['count']

                # 信号统计
                cursor.execute(
                    'SELECT COUNT(*) as count FROM strategy_signals')
                stats['total_signals'] = cursor.fetchone()['count']

                # 数据库大小
                cursor.execute(
                    "SELECT page_count * page_size as size FROM pragma_page_count(), pragma_page_size()")
                stats['database_size_bytes'] = cursor.fetchone()['size']

                return stats

        except Exception as e:
            self.logger.error(f"获取数据库统计失败: {e}")
            return {'assessed': False, 'error': str(e)}

# 全局单例实例
_strategy_db_manager = None
_db_lock = threading.Lock()

def initialize_strategy_database(database_service) -> StrategyDatabaseManager:
    """初始化策略数据库管理器
    
    Args:
        database_service: DatabaseService实例（必填）
    """
    global _strategy_db_manager

    with _db_lock:
        _strategy_db_manager = StrategyDatabaseManager(database_service=database_service)

    return _strategy_db_manager


def get_strategy_database_manager(database_service=None) -> StrategyDatabaseManager:
    """获取策略数据库管理器单例
    
    Args:
        database_service: DatabaseService实例（首次调用时必填，后续调用可为None）
    """
    global _strategy_db_manager

    if _strategy_db_manager is not None:
        return _strategy_db_manager
    
    if database_service is None:
        raise ValueError("首次调用get_strategy_database_manager必须传入database_service")
    
    with _db_lock:
        if _strategy_db_manager is None:
            _strategy_db_manager = StrategyDatabaseManager(database_service=database_service)

    return _strategy_db_manager
