from loguru import logger
"""
回测结果管理器

功能：
1. 存储、管理和分发回测结果
2. 支持内存存储、DuckDB存储和JSON文件存储
3. 提供添加、获取、删除回测结果的方法
4. 支持事件通知机制
5. 支持文件 I/O 线程安全
6. DuckDB 优先，JSON 作为后备
"""

import os
import json
from typing import Dict, Any, List, Optional, Tuple
from dataclasses import dataclass, asdict
from threading import RLock
from contextlib import contextmanager
from filelock import FileLock

from core.events import EventBus, get_event_bus, AnalysisCompleteEvent
from core.services.cache_service import CacheService
from core.strict_json import strict_json_loads

@dataclass
class BacktestResult:
    """回测结果数据类"""
    stock_code: str  # 股票代码
    stock_name: str  # 股票名称
    strategy_name: str  # 策略名称
    backtest_time: float  # 回测时间戳
    backtest_results: Dict[str, Any]  # 回测结果
    trades: List[Dict[str, Any]]  # 交易记录
    duration: float  # 回测耗时（秒）
    is_professional: bool = False  # 是否为专业回测

    def __post_init__(self):
        # 直构校验:空code/未来时间/NaN results/任意trades/is_professional="false"
        import math as _m, time as _t
        if not isinstance(self.stock_code, str) or not self.stock_code.strip():
            raise ValueError(f'stock_code须非空字符串: {self.stock_code!r}')
        self.stock_code = self.stock_code.strip()
        if not isinstance(self.stock_name, str):
            raise ValueError('stock_name须字符串')
        if not isinstance(self.strategy_name, str) or not self.strategy_name.strip():
            raise ValueError(f'strategy_name须非空字符串: {self.strategy_name!r}')
        self.strategy_name = self.strategy_name.strip()  # 与stock_code同口径(iter221)
        for _f in ('backtest_time', 'duration'):
            _v = getattr(self, _f)
            if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                    or not _m.isfinite(_v) or _v < 0:
                raise ValueError(f'{_f}须有限非负: {_v!r}')
            setattr(self, _f, float(_v))
        if self.backtest_time <= 0 or self.backtest_time > _t.time() + 300:
            raise ValueError(f'backtest_time未来/非法: {self.backtest_time!r}')
        if not isinstance(self.backtest_results, dict):
            raise ValueError('backtest_results须dict')
        if not isinstance(self.trades, list) or not all(
                isinstance(t, dict) for t in self.trades):
            raise ValueError('trades须list[dict]')
        if len(self.trades) > 100000:
            raise ValueError('trades超100000上限')
        _budget = [100000]  # 总节点预算:breadth 无上限拒绝
        def _norm(v, depth=0):
            if depth > 20:
                raise ValueError('backtest_results嵌套过深')
            _budget[0] -= 1
            if _budget[0] < 0:
                raise ValueError('backtest_results/trades 节点超100000上限')
            if v is None or isinstance(v, (bool, str)):
                if isinstance(v, str) and len(v) > 1000000:
                    raise ValueError('字符串超长拒绝')
                return v
            if isinstance(v, int):
                return v
            if isinstance(v, float):
                if not _m.isfinite(v):
                    raise ValueError('backtest_results/trades含NaN/Inf拒绝')
                return v
            if isinstance(v, dict):
                out = {}
                for _k, _x in v.items():
                    if not isinstance(_k, str):
                        raise ValueError('backtest_results键须字符串')
                    out[_k] = _norm(_x, depth + 1)
                return out
            if isinstance(v, (list, tuple)):
                return [_norm(_x, depth + 1) for _x in v]
            # numpy/Decimal/Enum/datetime 归一为 JSON 原生,不靠 default=str
            if type(v).__module__.startswith('numpy'):
                return _norm(v.item(), depth + 1)
            from decimal import Decimal as _Dec
            if isinstance(v, _Dec):
                if not v.is_finite():
                    raise ValueError('Decimal非有限拒绝')
                return float(v)
            from enum import Enum as _Enum
            if isinstance(v, _Enum):
                return _norm(v.value, depth + 1)
            import datetime as _dtm
            if isinstance(v, (_dtm.datetime, _dtm.date)):
                return v.isoformat()
            raise ValueError(f'backtest_results/trades含不可序列化值: {type(v).__name__}')
        self.backtest_results = _norm(self.backtest_results)
        self.trades = _norm(self.trades)
        from core.bool_parsing import is_valid_bool_value as _ibv, strict_bool as _sb12
        if not _ibv(self.is_professional):
            raise ValueError(f'is_professional非法: {self.is_professional!r}')
        self.is_professional = _sb12(self.is_professional)

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典格式"""
        return asdict(self)
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'BacktestResult':
        """从字典创建实例(严格校验,坏数据抛错不毒化)"""
        import math as _m
        if not isinstance(data, dict):
            raise ValueError('BacktestResult data非dict')
        _allowed = {'stock_code','stock_name','strategy_name','backtest_time','backtest_results','trades','duration','is_professional'}
        _extra = set(data) - _allowed
        if _extra:
            raise ValueError(f'BacktestResult未知字段: {_extra}')
        for _k in ('stock_code','strategy_name'):
            if not isinstance(data.get(_k), str) or not data[_k]:
                raise ValueError(f'BacktestResult {_k}非法')
        for _k in ('backtest_time','duration'):
            _v = data.get(_k)
            if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v) or _v < 0:
                raise ValueError(f'BacktestResult {_k}非法: {_v!r}')
        if not isinstance(data.get('backtest_results', {}), dict) or not isinstance(data.get('trades', []), list):
            raise ValueError('BacktestResult results/trades类型非法')
        from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ibv2
        if not _ibv2(data.get('is_professional', False)):
            raise ValueError('BacktestResult is_professional非法')
        if not isinstance(data.get('stock_name', ''), str):
            raise ValueError('BacktestResult stock_name须字符串')
        return cls(stock_code=data['stock_code'], stock_name=data.get('stock_name',''),
                   strategy_name=data['strategy_name'], backtest_time=float(data['backtest_time']),
                   backtest_results=data.get('backtest_results',{}), trades=data.get('trades',[]),
                   duration=float(data['duration']), is_professional=_sb(data.get('is_professional', False)))


class BacktestResultManager:
    """回测结果管理器 - DuckDB优先存储"""
    
    _TABLE_NAME = "backtest_results"
    _DB_FILE = "data/factorweave_backtest.duckdb"
    
    def __init__(self, event_bus: Optional[EventBus] = None, cache_service: Optional[CacheService] = None):
        """初始化回测结果管理器
        
        Args:
            event_bus: 事件总线实例，用于发布回测结果更新事件
            cache_service: 缓存服务实例，用于持久化存储
        """
        # HVD-241-P1-B: event_bus or → is not None (EventBus __len__ falsy 陷阱, R240-P0-007)
        self._event_bus = event_bus if event_bus is not None else get_event_bus()
        self._cache_service = cache_service
        
        self._results: Dict[str, List[BacktestResult]] = {}
        self._max_stock_keys = 1000  # distinct stock key上限,超限淘汰最旧
        self.degraded = False
        self.last_query_error = None
        self.last_query_dropped = 0
        self.last_evicted_stock = None
        self._lock = RLock()  # add/delete 持锁调用 _save_to_json 再入锁, Lock 必死锁
        
        self._duckdb_available = False
        self._duckdb_ops = None
        self._active_duckdb_ctx = None  # 兼容旧属性,不再单槽归还
        self._duckdb_ctx_by_conn = {}
        self._duckdb_ctx_lock = RLock()
        
        self._persistence_enabled = True
        self._persistence_dir = os.path.join("data", "backtest_results")
        
        self._init_duckdb()
        self._init_persistence_dir()
        self.load_results()
        
        # R239-P0-003 幂等标志 (R78 铁律 #6)
        self._disposed = False
        
        logger.info("BacktestResultManager初始化完成")

    def dispose(self) -> bool:
        """释放资源 (R239-P0-003, 2026-08-02)

        Why: 容器注册服务 (service_bootstrap.py:652-659), DuckDB 连接池引用
             永不关闭 → 进程退出时连接泄漏 (子智能体 A 交叉验证确认 P0)
        Fix: R78 4 链标准 — _disposed 幂等短路 + 关闭 DuckDB 连接池
             + 清空内存结果 + 解除 event_bus/cache 引用
        TDD: tests/test_r239_p0_dispose_chains.py
        """
        if getattr(self, '_disposed', False):
            return True
        try:
            # HVD-241-P0-C: DuckDB 假修复块已删除 (R241-C 子智能体 + 主智能体交叉验证)
            # Why: 池级批量关闭方法是 DuckDBConnectionPool (duckdb_manager.py:550) 的能力,
            #      get_connection_manager() 返回的 DuckDBConnectionManager (L620) 无此法
            #      → getattr 返回 None → 静默 no-op (R85 假修复);
            #      且 DuckDB 硬约束: dispose 严禁调 cleanup_duckdb_manager/close_all_pools,
            #      全局连接收尾统一交 main.py:364 注册的 shutdown_handler

            # 2. 清空内存结果
            lock = getattr(self, '_lock', None)
            if lock is not None:
                with lock:
                    self._results.clear()
            else:
                self._results.clear()

            # 3. 解除引用
            self._event_bus = None
            self._cache_service = None
            self._connection_manager = None
            self._active_duckdb_ctx = None
            for _ctx in list(getattr(self, '_duckdb_ctx_by_conn', {}).values()):
                try: _ctx.__exit__(None, None, None)
                except Exception: pass
            if hasattr(self, '_duckdb_ctx_by_conn'):
                self._duckdb_ctx_by_conn.clear()

            self._disposed = True
            logger.info("BacktestResultManager disposed")

        except Exception as e:
            logger.warning(f"BacktestResultManager dispose 失败: {e}")
            return False
        return True
    
    def _init_duckdb(self) -> None:
        """初始化 DuckDB 连接和表结构"""
        try:
            from core.database.duckdb_manager import get_connection_manager
            self._connection_manager = get_connection_manager()
            from core.paths import resolve_data_path
            self._db_path = str(resolve_data_path(self._DB_FILE))
            self._duckdb_available = True
            self._ensure_table_exists()
            logger.info("BacktestResultManager DuckDB 初始化成功")
        except Exception as e:
            logger.warning(f"BacktestResultManager DuckDB 初始化失败，将使用 JSON 存储: {e}")
            self._duckdb_available = False
    
    def _get_duckdb_connection(self):
        """获取 DuckDB 连接:ctx 按 conn 身份登记(局部映射),
        并发借出不互相覆盖归还。"""
        if not self._duckdb_available:
            return None
        try:
            ctx = self._connection_manager.get_connection(self._db_path)
            conn = ctx.__enter__()
            if not hasattr(self, '_duckdb_ctx_by_conn'):
                self._duckdb_ctx_by_conn = {}; self._duckdb_ctx_lock = RLock()
            with self._duckdb_ctx_lock:
                self._duckdb_ctx_by_conn[id(conn)] = (conn, ctx)
            return conn
        except Exception as e:
            logger.warning(f"获取 DuckDB 连接失败: {e}")
            return None

    def _release_duckdb_connection(self, conn):
        """释放:只归还该 conn 对应的 ctx;未知 conn 不借新 ctx 冒充归还。"""
        if not conn:
            return False
        try:
            _map = getattr(self, '_duckdb_ctx_by_conn', None) or {}
            _lock = getattr(self, '_duckdb_ctx_lock', None)
            if _lock is not None:
                with _lock:
                    _entry = _map.pop(id(conn), None)
            else:
                _entry = _map.pop(id(conn), None)
            if _entry is None or _entry[0] is not conn:
                logger.warning("DuckDB 连接无对应 ctx 登记,拒绝错归还")
                self.degraded = True
                self.last_query_error = 'duckdb_ctx_unknown_connection'
                return False
            _entry[1].__exit__(None, None, None)
            return True
        except Exception as e:
            logger.warning(f"释放 DuckDB 连接失败: {e}")
            self.degraded = True
            self.last_query_error = f'duckdb_ctx_release_failed:{e}'
            return False

    def _execute_sql(self, sql: str, params: list = None) -> Any:
        """执行 SQL 并返回结果"""
        conn = self._get_duckdb_connection()
        if not conn:
            raise RuntimeError('DuckDB connection unavailable')  # 不得(None,None)冒充写成功
        
        try:
            cursor = conn.cursor()
            if params:
                cursor.execute(sql, params)
            else:
                cursor.execute(sql)
            
            if sql.strip().upper().startswith('SELECT'):
                columns = [desc[0] for desc in cursor.description]
                _cap = 200000
                data = cursor.fetchmany(_cap + 1)
                if len(data) > _cap:
                    raise ValueError(f'回测结果查询超{_cap}行上限,请分页/加条件')
                result = (columns, data)
            else:
                conn.commit()
                result = (None, None)
            return result
        except Exception as e:
            logger.error(f"SQL执行失败: {sql[:100]}... 错误: {e}")
            try:
                conn.rollback()
            except Exception as rb_e:
                logger.warning(f"SQL失败后回滚也失败，连接状态可能不一致: {rb_e}")
            raise
        finally:
            self._release_duckdb_connection(conn)
    
    def _ensure_table_exists(self) -> None:
        """确保回测结果表存在"""
        if not self._duckdb_available:
            return
        
        try:
            create_sql = f"""
            CREATE TABLE IF NOT EXISTS {self._TABLE_NAME} (
                id BIGINT,
                stock_code VARCHAR(10),
                stock_name VARCHAR(50),
                strategy_name VARCHAR(100),
                backtest_time TIMESTAMP,
                backtest_results JSON,
                trades JSON,
                duration DOUBLE,
                is_professional BOOLEAN,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
            self._execute_sql(create_sql)
            
            index_sql_list = [
                f"CREATE INDEX IF NOT EXISTS idx_backtest_stock_code ON {self._TABLE_NAME}(stock_code)",
                f"CREATE INDEX IF NOT EXISTS idx_backtest_strategy ON {self._TABLE_NAME}(strategy_name)",
                f"CREATE INDEX IF NOT EXISTS idx_backtest_time ON {self._TABLE_NAME}(backtest_time)"
            ]
            for index_sql in index_sql_list:
                self._execute_sql(index_sql)
            logger.debug(f"回测结果表 {self._TABLE_NAME} 已确保存在")
        except Exception as e:
            logger.error(f"创建回测结果表失败: {e}")
            self._duckdb_available = False
    
    def _init_persistence_dir(self) -> None:
        """初始化持久化目录（JSON 后备）"""
        try:
            if not os.path.exists(self._persistence_dir):
                os.makedirs(self._persistence_dir)
        except Exception as e:
            logger.error(f"初始化持久化目录失败: {e}")
    
    @staticmethod
    def _revalidate_result(result):
        """入内存/落盘前整体复验(iter221):构造后变异
        (backtest_time改未来、is_professional改"false"字符串、
        results塞NaN等)不得落盘毒化重载。重跑构造校验生成
        规范副本;is_professional 须严格 bool 类型(构造期字符串
        形态已归一为bool,字符串出现即变异)。失败返 None。"""
        try:
            if not isinstance(result, BacktestResult):
                return None
            if not isinstance(result.is_professional, bool):
                return None
            return BacktestResult(
                stock_code=result.stock_code,
                stock_name=result.stock_name,
                strategy_name=result.strategy_name,
                backtest_time=result.backtest_time,
                backtest_results=__import__('copy').deepcopy(
                    result.backtest_results),
                trades=__import__('copy').deepcopy(result.trades),
                duration=result.duration,
                is_professional=result.is_professional)
        except Exception:
            return None

    def add_result(self, result: BacktestResult) -> bool:
        """添加回测结果

        Args:
            result: 回测结果实例
        """
        if getattr(self, '_disposed', False):
            logger.error('BacktestResultManager已dispose,拒绝add复活')
            return False
        result = self._revalidate_result(result)
        if result is None:
            self.last_add_error = 'backtest_result_revalidation_failed'
            logger.error('回测结果复验失败拒绝入内存/落盘,不污染既有持久化')
            return False
        with self._lock:
            # iter220:变更前整体快照。旧版落盘失败只 remove 新
            # 结果,stock-key 淘汰的旧股票、10 条截断丢弃的旧结果
            # 连带丢失且新 key 空表残留;失败须整体恢复原状。
            _snap_results = {c: list(rs)
                             for c, rs in self._results.items()}
            _snap_evicted = getattr(self, 'last_evicted_stock', None)
            if result.stock_code not in self._results:
                if len(self._results) >= self._max_stock_keys:
                    _oldest = min(self._results, key=lambda c: max(
                        (r.backtest_time for r in self._results[c]), default=0))
                    del self._results[_oldest]
                    self.last_evicted_stock = _oldest
                    logger.warning(f"回测结果stock key超{self._max_stock_keys}上限淘汰最旧: {_oldest}")
                self._results[result.stock_code] = []

            self._results[result.stock_code].append(result)
            self._results[result.stock_code].sort(key=lambda r: r.backtest_time)
            if len(self._results[result.stock_code]) > 10:
                self._results[result.stock_code] = self._results[result.stock_code][-10:]

            try:
                _persisted = self._save_to_db(result)
            except Exception as _se:
                logger.error(f"回测结果落盘异常: {_se}")
                _persisted = False
            if not _persisted:
                self._results = _snap_results
                self.last_evicted_stock = _snap_evicted
        if not _persisted:
            logger.error(f"回测结果落盘失败已整体恢复内存, 不发完成事件: {result.stock_code}")
            return False
        try:
            if self._event_bus is None:
                raise RuntimeError('event bus disposed')
            self._event_bus.publish(AnalysisCompleteEvent(
                stock_code=result.stock_code,
                analysis_type="backtest",
                results={"backtest": {
                    "is_professional": result.is_professional,
                    "results": __import__('copy').deepcopy(result.backtest_results),
                    "trades": __import__('copy').deepcopy(result.trades)}}))
        except Exception as _pe:  # 已落盘,发布失败不翻转成败防重试双份
            self.last_publish_error = str(_pe)
            logger.warning(f"回测完成事件发布失败(已落盘): {_pe}")
        
        logger.info(f"添加回测结果: {result.stock_code} - {result.strategy_name}")
        return True
    
    def _save_to_db(self, result: BacktestResult) -> bool:
        """保存单条结果到 DuckDB"""
        result = self._revalidate_result(result)
        if result is None:
            logger.error('回测结果落盘前复验失败拒绝写入')
            return False
        if not self._duckdb_available:
            return self._save_to_json(result.stock_code)
        
        try:
            import datetime
            insert_sql = f"""
            INSERT INTO {self._TABLE_NAME} 
            (stock_code, stock_name, strategy_name, backtest_time, 
             backtest_results, trades, duration, is_professional)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """
            params = [
                result.stock_code,
                result.stock_name,
                result.strategy_name,
                datetime.datetime.fromtimestamp(result.backtest_time),
                json.dumps(result.backtest_results, allow_nan=False),
                json.dumps(result.trades, allow_nan=False),
                result.duration,
                result.is_professional
            ]
            self._execute_sql(insert_sql, params)
            logger.debug(f"保存回测结果到 DuckDB: {result.stock_code}")
            return True
        except Exception as e:
            logger.warning(f"保存到 DuckDB 失败，回退到 JSON: {e}")
            self.degraded = True; self.last_query_error = f'db_save_fallback_json:{e}'
            return self._save_to_json(result.stock_code)
    
    def _safe_persistence_path(self, stock_code: str):
        import re as _re
        code = str(stock_code or '')
        if not _re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', code) or '..' in code:
            return None
        base = os.path.realpath(self._persistence_dir)
        path = os.path.realpath(os.path.join(base, f"{code}.json"))
        return path if os.path.dirname(path) == base else None

    def _save_to_json(self, stock_code: str) -> bool:
        """保存到 JSON 文件（后备方案）"""
        try:
            file_path = self._safe_persistence_path(stock_code)
            if file_path is None:
                logger.error(f"股票代码含路径字符拒绝写文件: {stock_code!r}")
                return False
            lock_path = file_path + ".lock"
            
            lock = FileLock(lock_path, timeout=10)
            with lock:
                with self._lock:
                    results = self._results.get(stock_code, [])
                    # 落盘前逐条复验(iter221):内存中被变异毒化的
                    # 条目不得写盘污染既有持久化
                    _checked = [self._revalidate_result(r) for r in results]
                    if any(r is None for r in _checked):
                        logger.error('回测结果含复验失败条目拒绝写JSON')
                        return False
                    results_dict = [result.to_dict() for result in _checked]
                
                import tempfile as _tf
                _fd, _tmp = _tf.mkstemp(dir=os.path.dirname(file_path), suffix='.tmp')
                try:
                    with os.fdopen(_fd, 'w', encoding='utf-8') as f:
                        json.dump(results_dict, f, ensure_ascii=False, indent=2, allow_nan=False)
                        f.flush(); os.fsync(f.fileno())
                    os.replace(_tmp, file_path)
                except Exception:
                    try: os.unlink(_tmp)
                    except OSError: pass
                    raise
            
            logger.debug(f"保存回测结果到文件: {file_path}")
            return True
        except Exception as e:
            logger.error(f"保存回测结果失败: {e}")
            return False
    
    def get_latest_result(self, stock_code: str) -> Optional[BacktestResult]:
        """获取最新的回测结果
        
        Args:
            stock_code: 股票代码
            
        Returns:
            最新的回测结果，如果没有则返回None
        """
        # stock_code strip归一(iter221):' 600000 ' 不得假空
        stock_code = stock_code.strip() if isinstance(stock_code, str) else stock_code
        with self._lock:
            if stock_code in self._results and self._results[stock_code]:
                return __import__('copy').deepcopy(self._results[stock_code][-1])
            return None
    
    def get_results(self, stock_code: str) -> List[BacktestResult]:
        """获取指定股票的所有回测结果
        
        Args:
            stock_code: 股票代码
            
        Returns:
            回测结果列表
        """
        stock_code = stock_code.strip() if isinstance(stock_code, str) else stock_code
        with self._lock:
            return __import__('copy').deepcopy(list(self._results.get(stock_code, [])))
    
    def clear_results(self, stock_code: Optional[str] = None) -> bool:
        """清空回测结果
        
        Args:
            stock_code: 股票代码，如果为None则清空所有结果
        """
        if getattr(self, '_disposed', False):
            return False
        if stock_code is not None and (not isinstance(stock_code,str) or not stock_code.strip()):
            raise ValueError('stock_code须非空字符串或None(全清)')
        if isinstance(stock_code, str):
            stock_code = stock_code.strip()
        ok = True
        with self._lock:
            import copy as _copy
            _snap = _copy.deepcopy(self._results)
            if stock_code is not None:
                ok = self._delete_from_db(stock_code) and ok
                ok = self._delete_persistence_file(stock_code) and ok
                if ok:
                    self._results.pop(stock_code, None)
            else:
                ok = self._delete_all_from_db() and ok
                ok = self._delete_all_persistence_files() and ok
                if ok:
                    self._results.clear()
            if not ok:
                self._results = _snap  # 删除失败恢复内存,防界面清空重启复活不一致
        logger.info(f"清空回测结果: {stock_code if stock_code else '所有'} ok={ok}")
        return ok
    
    def _delete_from_db(self, stock_code: str) -> bool:
        """从 DuckDB 删除指定股票的结果; 失败返回 False 不吞"""
        if not self._duckdb_available:
            return True
        try:
            delete_sql = f"DELETE FROM {self._TABLE_NAME} WHERE stock_code = ?"
            self._execute_sql(delete_sql, [stock_code])
            return True
        except Exception as e:
            logger.warning(f"从 DuckDB 删除失败: {e}")
            return False
    
    def _delete_one_from_db(self, result) -> bool:
        """只删一条匹配行;无匹配行视为已不在DB(不删其他历史)。"""
        if not self._duckdb_available:
            return True
        try:
            import datetime
            self._execute_sql(
                f"DELETE FROM {self._TABLE_NAME} WHERE rowid IN ("
                f"SELECT rowid FROM {self._TABLE_NAME} "
                f"WHERE stock_code = ? AND strategy_name = ? AND backtest_time = ? "
                f"ORDER BY rowid LIMIT 1)",
                [result.stock_code, result.strategy_name,
                 datetime.datetime.fromtimestamp(result.backtest_time)])
            return True
        except Exception as e:
            logger.warning(f"从 DuckDB 删除单条失败: {e}")
            self.degraded = True; self.last_query_error = str(e)
            return False

    def _delete_all_from_db(self) -> bool:
        """从 DuckDB 清空结果; 失败返回 False 不吞"""
        if not self._duckdb_available:
            return True
        try:
            delete_sql = f"DELETE FROM {self._TABLE_NAME}"
            self._execute_sql(delete_sql)
            return True
        except Exception as e:
            logger.warning(f"从 DuckDB 清空失败: {e}")
            return False
    
    def delete_result(self, stock_code: str, result_index: int) -> bool:
        """删除指定股票的指定回测结果
        
        Args:
            stock_code: 股票代码
            result_index: 回测结果索引
            
        Returns:
            是否删除成功
        """
        if getattr(self,'_disposed',False): return False
        if isinstance(result_index,bool) or not isinstance(result_index,int): return False
        stock_code = stock_code.strip() if isinstance(stock_code, str) else stock_code
        with self._lock:
            if stock_code in self._results and 0 <= result_index < len(self._results[stock_code]):
                _removed = self._results[stock_code][result_index]
                del self._results[stock_code][result_index]
                # 同步 DB:只删目标行(rowid子查询LIMIT1,按code+strategy+time
                # 身份定位),不得删该股全部历史再回写内存9条丢DB-only历史
                ok = True
                if self._duckdb_available:
                    ok = self._delete_one_from_db(_removed) and ok
                ok = self._save_to_json(stock_code) and ok
                if not ok:
                    self._results[stock_code].insert(result_index, _removed)
                logger.info(f"删除回测结果: {stock_code} 第{result_index}条 ok={ok}")
                return ok
            logger.warning(f"删除回测结果失败: {stock_code} 索引{result_index}无效")
            return False
    

    @staticmethod
    def _metric(result, keys, nested):
        # iter221:同义别名全列互核——avg_return=0.9 与
        # total_return=-0.5 并存冲突时指标未评估(None),
        # 过滤不匹配,不得取首假通过。任一别名形态非法
        # (bool/非数值/非有限)同样未评估,不跳过取次列。
        d=result.backtest_results if isinstance(result.backtest_results,dict) else {}
        _vals=[]
        _sources=[d]+[d.get(sec) for sec,_ks in nested]
        _key_groups=[keys]+[ks for _sec,ks in nested]
        for _src,_ks in zip(_sources,_key_groups):
            if not isinstance(_src,dict):
                continue
            for k in _ks:
                if k in _src and _src[k] is not None:
                    if isinstance(_src[k], bool):
                        return None
                    try:
                        _v=float(_src[k])
                    except (TypeError,ValueError):
                        return None
                    if _v!=_v or abs(_v)==float('inf'):
                        return None
                    _vals.append(_v)
        if not _vals:
            return None
        if max(_vals)-min(_vals) > 1e-6 + 1e-9*max(1.0,abs(max(_vals))):
            return None
        return _vals[0]

    @classmethod
    def _matches(cls,result,min_return,max_return,min_success_rate,max_success_rate):
        import math as _m
        for _b in (min_return,max_return,min_success_rate,max_success_rate):
            if _b is not None and (isinstance(_b,bool) or not isinstance(_b,(int,float)) or not _m.isfinite(float(_b))):
                return False  # NaN过滤界不等于无过滤
        # DB/内存同一口径; 缺指标时有过滤条件即不匹配(旧内存缺省0/DB忽略过滤)
        if min_return is not None or max_return is not None:
            v=cls._metric(result,['avg_return','total_return'],[('risk_metrics',['总收益率','total_return']),('performance',['total_return','avg_return'])])
            if v is None or (min_return is not None and v<min_return) or (max_return is not None and v>max_return): return False
        if min_success_rate is not None or max_success_rate is not None:
            v=cls._metric(result,['success_rate','win_rate'],[('performance',['win_rate','success_rate']),('risk_metrics',['胜率','win_rate'])])
            if v is None or (min_success_rate is not None and v<min_success_rate) or (max_success_rate is not None and v>max_success_rate): return False
        return True

    def get_filtered_results(self, stock_code: Optional[str] = None, 
                          strategy_name: Optional[str] = None, 
                          start_time: Optional[float] = None, 
                          end_time: Optional[float] = None,
                          min_return: Optional[float] = None,
                          max_return: Optional[float] = None,
                          min_success_rate: Optional[float] = None,
                          max_success_rate: Optional[float] = None,
                          page: int = 1,
                          page_size: int = 10) -> Tuple[List[BacktestResult], int]:
        """获取过滤后的回测结果，支持分页
        
        Args:
            stock_code: 股票代码，None表示所有股票
            strategy_name: 策略名称，支持模糊匹配
            start_time: 开始时间戳
            end_time: 结束时间戳
            min_return: 最小收益率
            max_return: 最大收益率
            min_success_rate: 最小成功率
            max_success_rate: 最大成功率
            page: 页码，从1开始
            page_size: 每页大小
            
        Returns:
            (过滤后的回测结果列表, 总结果数)
        """
        if getattr(self, '_disposed', False):
            return [], 0
        # 空过滤不得扩大为全表;分页非法不得静默重置假应用
        for _n, _v in (('stock_code', stock_code), ('strategy_name', strategy_name)):
            if _v is not None and (not isinstance(_v, str) or not _v.strip()):
                raise ValueError(f'{_n}须非空字符串或None: {_v!r}')
        stock_code = stock_code.strip() if isinstance(stock_code, str) else stock_code
        strategy_name = strategy_name.strip() if isinstance(strategy_name, str) else strategy_name
        if isinstance(page,bool) or not isinstance(page,int) or page < 1:
            raise ValueError(f'page须正整数: {page!r}')
        if isinstance(page_size,bool) or not isinstance(page_size,int) \
                or not (1 <= page_size <= 1000):
            raise ValueError(f'page_size须1..1000: {page_size!r}')
        if start_time is not None and end_time is not None and start_time > end_time:
            raise ValueError('start_time>end_time')
        for _lo, _hi, _n in ((min_return, max_return, 'return'),
                             (min_success_rate, max_success_rate, 'success_rate')):
            if _lo is not None and _hi is not None and _lo > _hi:
                raise ValueError(f'min_{_n}>max_{_n}')
        for _v in (min_success_rate, max_success_rate):
            if _v is not None and isinstance(_v, (int, float)) \
                    and not isinstance(_v, bool) and not (0.0 <= float(_v) <= 1.0):
                raise ValueError(f'success_rate界须[0,1]: {_v!r}')
        import math as _mf
        for _n,_v in (('start_time',start_time),('end_time',end_time),('min_return',min_return),('max_return',max_return),('min_success_rate',min_success_rate),('max_success_rate',max_success_rate)):
            if _v is not None and (isinstance(_v,(bool,str)) or not isinstance(_v,(int,float)) or not _mf.isfinite(_v)):
                raise ValueError(f'{_n}须有限数值: {_v!r}')
        
        if self._duckdb_available:
            return self._get_filtered_from_db(
                stock_code, strategy_name, start_time, end_time,
                min_return, max_return, min_success_rate, max_success_rate,
                page, page_size
            )
        else:
            return self._get_filtered_from_memory(
                stock_code, strategy_name, start_time, end_time,
                min_return, max_return, min_success_rate, max_success_rate,
                page, page_size
            )
    
    def _get_filtered_from_db(self, stock_code: Optional[str], strategy_name: Optional[str],
                              start_time: Optional[float], end_time: Optional[float],
                              min_return: Optional[float], max_return: Optional[float],
                              min_success_rate: Optional[float], max_success_rate: Optional[float],
                              page: int, page_size: int) -> Tuple[List[BacktestResult], int]:
        """从 DuckDB 获取过滤后的结果"""
        try:
            import datetime
            
            conditions = []
            params = []
            
            if stock_code:
                conditions.append("stock_code = ?")
                params.append(stock_code)
            
            if strategy_name:
                conditions.append("strategy_name LIKE ? ESCAPE '\\'")
                params.append("%" + strategy_name.replace('\\','\\\\').replace('%','\\%').replace('_','\\_') + "%")
            if start_time is not None:
                conditions.append("backtest_time >= ?")
                params.append(datetime.datetime.fromtimestamp(start_time))
            
            if end_time is not None:
                conditions.append("backtest_time <= ?")
                params.append(datetime.datetime.fromtimestamp(end_time))
            
            where_clause = " AND ".join(conditions) if conditions else "1=1"
            _has_metric_filter = any(v is not None for v in (min_return,max_return,min_success_rate,max_success_rate))
            _offset=(page-1)*page_size
            if not _has_metric_filter:
                # 无 JSON 内过滤:SQL 直接 COUNT+LIMIT/OFFSET,不全表物化大 JSON
                _cc,_cd=self._execute_sql(f"SELECT COUNT(*) FROM {self._TABLE_NAME} WHERE {where_clause}", params)
                _total=int(_cd[0][0]) if _cd else 0
                select_sql = f"SELECT * FROM {self._TABLE_NAME} WHERE {where_clause} ORDER BY backtest_time DESC LIMIT ? OFFSET ?"
                columns, data = self._execute_sql(select_sql, params+[page_size,_offset])
            results = []
            self.last_query_dropped = 0
            if not _has_metric_filter and columns and data:
                for row in data:
                  try:
                    row_dict = dict(zip(columns, row))
                    backtest_results = strict_json_loads(row_dict['backtest_results']) if row_dict.get('backtest_results') else {}
                    trades = strict_json_loads(row_dict['trades']) if row_dict.get('trades') else []
                    bt_time = row_dict['backtest_time']
                    bt_timestamp = bt_time.timestamp() if isinstance(bt_time, datetime.datetime) else float(bt_time)
                    results.append(BacktestResult(
                        stock_code=row_dict['stock_code'], stock_name=row_dict.get('stock_name', ''),
                        strategy_name=row_dict.get('strategy_name', ''), backtest_time=bt_timestamp,
                        backtest_results=backtest_results, trades=trades,
                        duration=float(row_dict.get('duration', 0)),
                        is_professional=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(row_dict.get('is_professional', False))))
                  except Exception as _re:
                    # 坏行(重复键/NaN洗收益等)跳过计数,不整查回退内存冒充
                    self.last_query_dropped += 1
                    self.degraded = True
                    self.last_query_error = f'bad_db_row_skipped:{_re}'
                    continue
            if not _has_metric_filter:
                if self.last_query_dropped:
                    _total = max(0, _total - self.last_query_dropped)
                return results, _total
            else:
                # return/success 在 JSON 内:分批扫描轻列(不含trades),
                # 只保留当页匹配+计数,不全物化全部结果对象
                _batch = 1000
                _scan_offset = 0
                total = 0
                _page = []
                while True:
                    select_sql = (f"SELECT rowid AS _rowid, stock_code, stock_name, strategy_name,"
                                  f" backtest_time, backtest_results, duration, is_professional"
                                  f" FROM {self._TABLE_NAME} WHERE {where_clause}"
                                  f" ORDER BY backtest_time DESC, rowid DESC LIMIT ? OFFSET ?")
                    columns, data = self._execute_sql(
                        select_sql, params + [_batch, _scan_offset])
                    if not data:
                        break
                    for row in data:
                        row_dict = dict(zip(columns, row))
                        try:
                            _br = strict_json_loads(row_dict['backtest_results']) if row_dict.get('backtest_results') else {}
                            _bt = row_dict['backtest_time']
                            _r = BacktestResult(
                                stock_code=row_dict['stock_code'],
                                stock_name=row_dict.get('stock_name', '') or '',
                                strategy_name=row_dict.get('strategy_name', ''),
                                backtest_time=_bt.timestamp() if isinstance(_bt, datetime.datetime) else float(_bt),
                                backtest_results=_br, trades=[],
                                duration=float(row_dict.get('duration', 0) or 0),
                                is_professional=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(row_dict.get('is_professional', False)))
                        except Exception as _re:
                            self.last_query_dropped += 1
                            self.degraded = True
                            self.last_query_error = f'bad_db_row_skipped:{_re}'
                            continue
                        if self._matches(_r, min_return, max_return,
                                         min_success_rate, max_success_rate):
                            if _offset <= total < _offset + page_size:
                                _page.append((row_dict.get('_rowid'), _r))
                            total += 1
                    _scan_offset += len(data)
                    if len(data) < _batch:
                        break
                if _page:
                    _ids = [rid for rid, _ in _page]
                    _ph = ",".join("?" * len(_ids))
                    _tc, _td = self._execute_sql(
                        f"SELECT rowid AS _rowid, trades FROM {self._TABLE_NAME} WHERE rowid IN ({_ph})", _ids)
                    _tmap = {dict(zip(_tc, row))['_rowid']: dict(zip(_tc, row)).get('trades') for row in (_td or [])}
                    _kept = []
                    for rid, r in _page:
                        try:
                            _tj = _tmap.get(rid)
                            _tr = strict_json_loads(_tj) if _tj else []
                            if not isinstance(_tr, list) or not all(isinstance(t, dict) for t in _tr):
                                raise ValueError('DB trades形态非法')
                            r.trades = _tr
                            _kept.append(r)
                        except Exception as _re:
                            self.last_query_dropped += 1
                            self.degraded = True
                            self.last_query_error = f'bad_db_row_skipped:{_re}'
                            total = max(0, total - 1)
                    return _kept, total
                return [r for _, r in _page], total
        except Exception as e:
            logger.warning(f"DuckDB 查询失败，回退到内存: {e}")
            self.degraded = True; self.last_query_error = f'db_query_fallback_memory:{e}'
            return self._get_filtered_from_memory(
                stock_code, strategy_name, start_time, end_time,
                min_return, max_return, min_success_rate, max_success_rate,
                page, page_size
            )
    
    def _get_filtered_from_memory(self, stock_code: Optional[str], strategy_name: Optional[str],
                                   start_time: Optional[float], end_time: Optional[float],
                                   min_return: Optional[float], max_return: Optional[float],
                                   min_success_rate: Optional[float], max_success_rate: Optional[float],
                                   page: int, page_size: int) -> Tuple[List[BacktestResult], int]:
        """从内存获取过滤后的结果"""
        with self._lock:
            all_results = []
            stocks_to_check = [stock_code] if stock_code else self._results.keys()
            
            for sc in stocks_to_check:
                if sc in self._results:
                    for result in self._results[sc]:
                        if strategy_name and strategy_name not in result.strategy_name:
                            continue
                        if start_time is not None and result.backtest_time < start_time:
                            continue
                        if end_time is not None and result.backtest_time > end_time:
                            continue
                        
                        if not self._matches(result,min_return,max_return,min_success_rate,max_success_rate):
                            continue
                        all_results.append(result)
            
            all_results.sort(key=lambda x: x.backtest_time, reverse=True)
            
            total = len(all_results)
            start = (page - 1) * page_size
            end = start + page_size
            paginated_results = all_results[start:end]
            
            return __import__('copy').deepcopy(paginated_results), total
    
    def export_results(self, 
                    file_path: str, 
                    file_format: str = 'json',
                    **filter_params) -> bool:
        """导出回测结果
        
        Args:
            file_path: 文件路径
            file_format: 文件格式，支持json、csv、excel
            **filter_params: 过滤参数
            
        Returns:
            是否导出成功
        """
        if getattr(self, '_disposed', False):
            logger.error('BacktestResultManager已dispose,拒绝export覆盖旧文件')
            self.last_export_error = 'disposed'
            return False
        if file_format not in ('json', 'csv', 'excel'):
            logger.error(f"不支持的导出格式: {file_format}")
            return False
        if not isinstance(file_path, str) or not file_path.strip():
            return False
        try:
            # get_filtered_results 单页上限1000, 旧导出请求10000被截断; 按 total 分页取全
            filter_params.pop('page',None); filter_params.pop('page_size',None)
            results,total=self.get_filtered_results(**filter_params,page=1,page_size=1000)
            page=2
            while len(results)<total:
                batch,_=self.get_filtered_results(**filter_params,page=page,page_size=1000)
                if not batch:
                    logger.error(f'导出分页中断 {len(results)}/{total},不报完整成功')
                    return False
                results.extend(batch); page+=1
            
            export_data = [result.to_dict() for result in results]
            # 原子写:失败不覆盖旧导出
            import tempfile as _tf
            _dir = os.path.dirname(os.path.abspath(file_path))
            _fd, _tmp = _tf.mkstemp(dir=_dir, suffix='.tmp')
            os.close(_fd)
            try:
                if file_format == 'json':
                    with open(_tmp, 'w', encoding='utf-8') as f:
                        json.dump(export_data, f, ensure_ascii=False, indent=2, allow_nan=False)
                        f.flush(); os.fsync(f.fileno())
                elif file_format == 'csv':
                    import pandas as pd
                    pd.json_normalize(export_data).to_csv(
                        _tmp, index=False, encoding='utf-8-sig')
                else:
                    import pandas as pd
                    pd.json_normalize(export_data).to_excel(_tmp, index=False)
                os.replace(_tmp, file_path)
            except Exception:
                try: os.unlink(_tmp)
                except OSError: pass
                raise
            
            logger.info(f"导出回测结果成功: {file_path}")
            return True
        except Exception as e:
            logger.error(f"导出回测结果失败: {e}")
            return False
    
    def load_results(self) -> bool:
        """从 DuckDB 加载回测结果到内存; 空结果清旧,失败标degraded不清冒充"""
        if getattr(self, '_disposed', False):
            return False
        if not self._duckdb_available:
            return self._load_from_json()
        try:
            import datetime
            select_sql = f"""SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY stock_code ORDER BY backtest_time DESC) AS _rn FROM {self._TABLE_NAME}) WHERE _rn<=10 ORDER BY stock_code, backtest_time ASC"""
            columns, data = self._execute_sql(select_sql)
            _bad_rows = 0
            self.last_query_dropped = 0
            stock_results: Dict[str, List[BacktestResult]] = {}
            for row in (data or []):
              try:
                row_dict = dict(zip(columns, row))
                backtest_results = strict_json_loads(row_dict['backtest_results']) if row_dict.get('backtest_results') else {}
                trades = strict_json_loads(row_dict['trades']) if row_dict.get('trades') else []
                bt_time = row_dict['backtest_time']
                bt_timestamp = bt_time.timestamp() if isinstance(bt_time, datetime.datetime) else float(bt_time)
                _loaded_r = BacktestResult(
                    stock_code=row_dict['stock_code'], stock_name=row_dict.get('stock_name', ''),
                    strategy_name=row_dict.get('strategy_name', ''), backtest_time=bt_timestamp,
                    backtest_results=backtest_results, trades=trades,
                    duration=float(row_dict.get('duration', 0) or 0),
                    is_professional=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(row_dict.get('is_professional', False)))
                stock_results.setdefault(_loaded_r.stock_code, []).append(_loaded_r)
              except Exception as _re:
                _bad_rows += 1
                self.last_query_dropped = _bad_rows
                self.degraded = True
                self.last_query_error = f'bad_db_row_skipped:{_re}'
                continue
            for sc in stock_results:
                stock_results[sc] = sorted(stock_results[sc], key=lambda r: r.backtest_time)[-10:]
            if len(stock_results) > self._max_stock_keys:
                _keep = sorted(stock_results, key=lambda c: max(
                    (r.backtest_time for r in stock_results[c]), default=0),
                    reverse=True)[:self._max_stock_keys]
                stock_results = {c: stock_results[c] for c in _keep}
                self.degraded = True
                self.last_query_error = 'stock_keys_capped_on_load'
            with self._lock:
                self._results = stock_results  # 空也替换,旧内存不得冒充当前
            self.last_load_error = None
            self.last_load_failures = [f'bad_db_rows:{_bad_rows}'] if _bad_rows else []
            logger.info(f"从 DuckDB 加载回测结果: {len(self._results)} 个股票, 坏行{_bad_rows}")
            return _bad_rows == 0  # 坏行跳过=partial,不报完整成功
        except Exception as e:
            self.last_load_error = str(e)
            self.degraded = True; self.last_query_error = f'db_load_fallback_json:{e}'
            logger.warning(f"从 DuckDB 加载失败，回退到 JSON: {e}")
            return self._load_from_json()

    def _load_from_json(self) -> bool:
        """从 JSON 加载; 单文件损坏隔离其余继续,失败清单留痕,原子替换"""
        if getattr(self, '_disposed', False):
            return False
        loaded: Dict[str, List[BacktestResult]] = {}
        failures = []
        try:
            filenames = os.listdir(self._persistence_dir)
        except Exception as e:
            self.last_load_error = str(e)
            logger.error(f"加载回测结果失败: {e}")
            return False
        for filename in filenames:
            if not filename.endswith('.json'):
                continue
            stock_code = filename[:-5]
            file_path = os.path.join(self._persistence_dir, filename)
            try:
                with FileLock(file_path + ".lock", timeout=10):
                    with open(file_path, 'r', encoding='utf-8') as f:
                        results_dict = strict_json_loads(f.read())
                _items = [BacktestResult.from_dict(d) for d in results_dict]
                if any(r.stock_code != stock_code for r in _items):
                    raise ValueError(f'文件内stock_code与文件名不一致: {filename}')
                loaded[stock_code] = sorted(_items, key=lambda r: r.backtest_time)[-10:]
            except Exception as e:
                failures.append(filename)
                logger.error(f"回测结果文件损坏跳过: {filename}: {e}")
        if len(loaded) > self._max_stock_keys:
            _keep = sorted(loaded, key=lambda c: max(
                (r.backtest_time for r in loaded[c]), default=0),
                reverse=True)[:self._max_stock_keys]
            loaded = {c: loaded[c] for c in _keep}
            failures.append('stock_keys_capped_on_load')
        with self._lock:
            self._results = loaded
        self.last_load_failures = failures
        if failures:
            self.degraded = True
        logger.info(f"从 JSON 加载回测结果: {len(loaded)} 个股票, 损坏{len(failures)}")
        return not failures

    def _delete_persistence_file(self, stock_code: str) -> bool:
        """删除指定股票的持久化文件"""
        try:
            file_path = self._safe_persistence_path(stock_code)
            if file_path is None:
                logger.error(f"股票代码含路径字符拒绝删文件: {stock_code!r}")
                return False
            if os.path.exists(file_path):
                os.remove(file_path)
                logger.debug(f"删除回测结果文件: {file_path}")
                lock_path = file_path + ".lock"
                if os.path.exists(lock_path):
                    os.remove(lock_path)
            return True
        except Exception as e:
            logger.error(f"删除回测结果文件失败: {e}")
            return False
    
    def _delete_all_persistence_files(self) -> bool:
        """删除所有持久化文件"""
        try:
            for filename in os.listdir(self._persistence_dir):
                if filename.endswith('.json'):
                    file_path = os.path.join(self._persistence_dir, filename)
                    os.remove(file_path)
                    lock_path = file_path + ".lock"
                    if os.path.exists(lock_path):
                        os.remove(lock_path)
            logger.debug("删除所有回测结果文件")
            return True
        except Exception as e:
            logger.error(f"删除所有回测结果文件失败: {e}")
            return False
