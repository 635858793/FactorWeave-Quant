from loguru import logger
"""
实时回测监控和报告系统
提供实时性能监控、动态报告生成、风险预警等功能
对标Bloomberg Terminal、Wind、聚宽等专业平台
"""

import numpy as np
import pandas as pd
import asyncio
import threading
import queue
import time
from typing import Dict, List, Optional, Any, Callable, Union
from datetime import datetime, timedelta
from dataclasses import dataclass, field
from enum import Enum
import psutil
from pathlib import Path
from core.database.unified_sqlite_access import UnifiedSQLiteAccess
import matplotlib.pyplot as plt
import seaborn as sns
from matplotlib.animation import FuncAnimation
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import plotly.express as px
from backtest.unified_backtest_engine import UnifiedRiskMetrics, BacktestLevel

class MonitoringLevel(Enum):
    """监控级别"""
    BASIC = "basic"              # 基础监控
    STANDARD = "standard"        # 标准监控
    ADVANCED = "advanced"        # 高级监控
    REAL_TIME = "real_time"      # 实时监控

class AlertLevel(Enum):
    """预警级别"""
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"
    EMERGENCY = "emergency"

@dataclass
class RealTimeMetrics:
    """实时指标数据类"""
    timestamp: datetime
    current_return: Optional[float]
    cumulative_return: Optional[float]
    current_drawdown: Optional[float]
    max_drawdown: Optional[float]
    sharpe_ratio: Optional[float]
    volatility: Optional[float]
    var_95: Optional[float]
    position_bars: Optional[int]  # 持仓非零bar数,非持仓个数
    trade_count: Optional[int]
    win_rate: Optional[float]
    profit_factor: Optional[float]

    # 性能指标
    execution_time: Optional[float]
    memory_usage: Optional[float]
    cpu_usage: Optional[float]
    returns_coverage: Optional[float] = None
    degraded: bool = False
    degraded_reason: Optional[str] = None  # iter213:降级原因披露

    @property
    def position_count(self):  # 兼容别名:实为position_bars
        return self.position_bars

@dataclass
class AlertMessage:
    """预警消息数据类"""
    timestamp: datetime
    level: AlertLevel
    category: str
    message: str
    metric_name: str
    current_value: Optional[float]
    threshold_value: Optional[float]
    recommendation: str

class RealTimeBacktestMonitor:
    """
    实时回测监控器
    提供实时性能监控、动态图表更新、风险预警等功能
    """

    def __init__(self,
                 monitoring_level: MonitoringLevel = MonitoringLevel.REAL_TIME,
                 update_interval: float = 1.0):
        """
        初始化实时监控器

        Args:
            monitoring_level: 监控级别
            update_interval: 更新间隔（秒）
            # log_manager: 已迁移到Loguru日志系统
        """
        import math as _m
        if isinstance(update_interval,bool) or not isinstance(update_interval,(int,float)) or not _m.isfinite(update_interval) or not (0 < update_interval <= 3600):
            raise ValueError(f"update_interval须有限正数<=3600: {update_interval!r}")
        if isinstance(monitoring_level, str):
            try: monitoring_level = MonitoringLevel(monitoring_level.lower())
            except Exception: raise ValueError(f"monitoring_level非法: {monitoring_level!r}")
        if not isinstance(monitoring_level, MonitoringLevel):
            raise ValueError(f"monitoring_level须MonitoringLevel枚举: {monitoring_level!r}")
        self.monitoring_level = monitoring_level
        self.update_interval = float(update_interval)
        # 纯Loguru架构，移除log_manager依赖

        # 数据存储
        self.metrics_history: List[RealTimeMetrics] = []
        self.alerts_history: List[AlertMessage] = []
        self.data_queue = queue.Queue(maxsize=10000)
        self.dropped_data_count = 0

        # 监控状态
        self.is_monitoring = False
        self.monitor_thread = None
        self._stop_event = threading.Event(); self._stop_event.set()
        self._generation = 0
        self._start_lock = threading.Lock()
        self.last_store_error = None
        self.last_metrics_store_error = None
        self.last_alerts_store_error = None
        self._store_count = 0
        self.last_start_error = None
        self.failed_chunks = 0
        self.monitor_failed = False
        self.last_monitor_error = None

        # 预警阈值
        self.alert_thresholds = self._initialize_alert_thresholds()

        # 数据库连接
        self.db_path = Path("data/backtest_monitor.sqlite")
        import uuid as _uuid
        self.run_id = _uuid.uuid4().hex[:16]
        self._initialize_database()

        # 图表配置
        self.chart_config = self._initialize_chart_config()

    def _initialize_alert_thresholds(self) -> Dict[str, Dict]:
        """初始化预警阈值"""
        return {
            "max_drawdown": {
                "warning": 0.10,    # 10%回撤预警
                "critical": 0.20,   # 20%回撤严重预警
                "emergency": 0.30   # 30%回撤紧急预警
            },
            "sharpe_ratio": {
                "warning": 0.5,     # Sharpe比率低于0.5预警
                "critical": 0.0,    # Sharpe比率为负严重预警
                "emergency": -1.0   # Sharpe比率低于-1紧急预警
            },
            "var_95": {
                # 带符号损失口径(同core.risk_metrics.var_cvar:正=亏损)
                "warning": 0.03,
                "critical": 0.05,
                "emergency": 0.10
            },
            "volatility": {
                "warning": 0.25,    # 年化波动率超过25%预警
                "critical": 0.40,   # 年化波动率超过40%严重预警
                "emergency": 0.60   # 年化波动率超过60%紧急预警
            },
            "win_rate": {
                "warning": 0.30,    # 胜率低于30%预警
                "critical": 0.20,   # 胜率低于20%严重预警
                "emergency": 0.10   # 胜率低于10%紧急预警
            }
        }

    def _initialize_database(self):
        """初始化数据库"""
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

            db = UnifiedSQLiteAccess.get_instance(str(self.db_path), enable_foreign_keys=False)
            with db.get_connection() as conn:
                # 创建指标历史表
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS metrics_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        timestamp TEXT NOT NULL,
                        current_return REAL,
                        cumulative_return REAL,
                        current_drawdown REAL,
                        max_drawdown REAL,
                        sharpe_ratio REAL,
                        volatility REAL,
                        var_95 REAL,
                        position_count INTEGER,
                        trade_count INTEGER,
                        win_rate REAL,
                        profit_factor REAL,
                        execution_time REAL,
                        memory_usage REAL,
                        cpu_usage REAL
                    )
                """)

                # 创建预警历史表
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS alerts_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        timestamp TEXT NOT NULL,
                        level TEXT NOT NULL,
                        category TEXT NOT NULL,
                        message TEXT NOT NULL,
                        metric_name TEXT NOT NULL,
                        current_value REAL,
                        threshold_value REAL,
                        recommendation TEXT
                    )
                """)
                for _t in ('metrics_history', 'alerts_history'):
                    _cols = [r[1] for r in conn.execute(f"PRAGMA table_info({_t})")]
                    if 'run_id' not in _cols:
                        conn.execute(f"ALTER TABLE {_t} ADD COLUMN run_id TEXT")

            self.last_store_error = None
            return True
        except Exception as e:
            logger.error(f"初始化数据库失败: {e}")
            self.last_store_error = str(e)
            return False

    def _initialize_chart_config(self) -> Dict[str, Any]:
        """初始化图表配置"""
        return {
            "theme": "plotly_dark",
            "color_palette": px.colors.qualitative.Set3,
            "figure_size": (1200, 800),
            "update_interval": 1000,  # 毫秒
            "max_points": 1000,       # 最大显示点数
            "chart_types": {
                "performance": ["cumulative_return", "drawdown"],
                "risk": ["sharpe_ratio", "volatility", "var_95"],
                "trading": ["win_rate", "profit_factor", "trade_count"],
                "system": ["execution_time", "memory_usage", "cpu_usage"]
            }
        }

    def start_monitoring(self, backtest_engine: Any, data: pd.DataFrame, **kwargs):
        """
        开始实时监控

        Args:
            backtest_engine: 回测引擎
            data: 回测数据
            **kwargs: 回测参数
        """
        _lock = getattr(self, '_start_lock', None)
        if _lock is None:
            _lock = self._start_lock = threading.Lock()
        if not _lock.acquire(blocking=False):
            self.last_start_error = 'already_running_or_stopping'
            return False
        try:
            # 启动前预检:引擎/数据/参数不合法不假启动(线程即死回执success)
            _pre = None
            if backtest_engine is None or not callable(getattr(backtest_engine, 'run_backtest', None)):
                _pre = 'backtest_engine_invalid'
            elif data is None or not hasattr(data, 'iloc') or len(data) == 0:
                _pre = 'data_empty_or_invalid'
            elif 'progress_callback' in kwargs and kwargs['progress_callback'] is not None \
                    and not callable(kwargs['progress_callback']):
                _pre = 'progress_callback_not_callable'
            else:
                import inspect as _ins
                try:
                    _params = _ins.signature(backtest_engine.run_backtest).parameters
                    _accept_all = any(p.kind == _ins.Parameter.VAR_KEYWORD for p in _params.values())
                    _unknown = [k for k in kwargs if k != 'progress_callback'
                                and not _accept_all and k not in _params]
                    if _unknown:
                        _pre = f'unknown_kwargs:{_unknown}'
                except (TypeError, ValueError):
                    pass
            if _pre:
                self.last_start_error = _pre
                logger.warning(f"实时监控启动预检失败: {_pre}")
                return False
            if self.is_monitoring or (self.monitor_thread and self.monitor_thread.is_alive()):
                logger.warning("监控已在运行/旧线程未停,拒绝双开")
                self.last_start_error = 'already_running_or_stopping'
                return False
            self._generation += 1
            _gen = self._generation
            import uuid as _uuid2
            self.run_id = _uuid2.uuid4().hex[:16]
            self._store_count = 0
            self._stop_event = threading.Event()
            _stop = self._stop_event
            self.is_monitoring = True
            self.failed_chunks = 0
            self.monitor_failed = False
            self.last_monitor_error = None
            self.metrics_history.clear()
            self.alerts_history.clear()
            try:
                while True: self.data_queue.get_nowait()
            except Exception: pass

            logger.info(
                f"开始实时监控 - 级别: {self.monitoring_level.value}")

            # 启动监控线程
            self.monitor_thread = threading.Thread(
                target=self._monitor_loop,
                args=(backtest_engine, data, _gen, _stop),
                kwargs=kwargs,
                daemon=False,  # 改为非守护线程，确保可以正确停止
                name=f"BacktestMonitor-{threading.get_ident()}"
            )
            self.monitor_thread.start()

            logger.info(f"实时监控已启动 - 线程ID: {self.monitor_thread.ident}")
            self.last_start_error = None
            return True
        except Exception as e:
            logger.error(f"启动监控失败: {e}")
            self.is_monitoring = False
            self.last_start_error = str(e)
            return False
        finally:
            _lock.release()

    def stop_monitoring(self, timeout: float = 10.0) -> bool:
        """停止监控;与 start 同锁串行:start 预检期 stop 等待其完成
        后再停新线程,不得先返 True 后仍启动。超时保留线程引用返False。"""
        _lock = getattr(self, '_start_lock', None)
        if _lock is None:
            _lock = self._start_lock = threading.Lock()
        if threading.current_thread() is getattr(self, 'monitor_thread', None):
            # 监控线程内自停:不持锁 join 自己
            self._stop_event.set(); self.is_monitoring = False
            return False
        with _lock:
            self._generation = getattr(self, '_generation', 0) + 1
            self._stop_event.set()
            self.is_monitoring = False
            thread_to_stop = self.monitor_thread
        if thread_to_stop is None or not thread_to_stop.is_alive():
            self.monitor_thread = None
            return True
        if thread_to_stop is threading.current_thread():
            return False
        thread_to_stop.join(timeout=timeout)
        if thread_to_stop.is_alive():
            logger.warning("监控线程未在超时内结束,保留引用拒绝重启")
            return False
        self.monitor_thread = None
        logger.info("监控已停止")
        return True

    def __enter__(self):
        """上下文管理器入口"""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """上下文管理器出口"""
        self.stop_monitoring()

    def get_latest_metrics(self) -> Optional[RealTimeMetrics]:
        """获取最新的监控指标"""
        if self.metrics_history:
            return __import__('copy').deepcopy(self.metrics_history[-1])
        return None

    def get_data_queue(self):
        """只返 put-only 代理:直握本体可 get()/clear() 抽走UI数据"""
        outer = self
        class _PutOnly:
            def put(self, item, *a, **k): return outer.put_data(item)
            def put_nowait(self, item): return outer.put_data(item)
            def qsize(self): return outer.data_queue.qsize()
        return _PutOnly()

    def put_data(self, item) -> bool:
        """向监控队列投递数据;满时计数丢弃不无界增长"""
        try:
            self.data_queue.put_nowait(item)
            return True
        except queue.Full:
            self.dropped_data_count += 1
            return False

    def _monitor_loop(self, backtest_engine: Any, data: pd.DataFrame, _gen=None, _stop=None, **kwargs):
        """监控循环"""
        thread_name = threading.current_thread().name
        logger.info(f"监控循环开始 - 线程: {thread_name}")

        try:
            chunk_size = max(100, len(data) // 100)  # 动态调整块大小
            # 首chunk不低于引擎最小样本252:此前首块100行必被引擎
            # 数据验证拒绝、整轮监控首chunk即死且无指标
            _min_first_chunk = min(252, len(data))
            processed_rows = 0

            while not (_stop and _stop.is_set()) and processed_rows < len(data):
                if _stop and _stop.is_set():
                    logger.info(f"收到停止信号，退出监控循环 - 线程: {thread_name}")
                    break

                start_time = time.time()

                # 处理数据块
                end_row = min(max(processed_rows + chunk_size,
                                  _min_first_chunk), len(data))
                chunk_data = data.iloc[:end_row].copy()

                # 按引擎签名透传(allow_short/enforce_risk_limits/cost_model等不得静默丢弃);
                # 未知参数拒绝,不在与请求不同的语义下运行
                import inspect as _inspect
                _params = _inspect.signature(backtest_engine.run_backtest).parameters
                _accept_all = any(p.kind == _inspect.Parameter.VAR_KEYWORD for p in _params.values())
                _unknown = [k for k in kwargs if k != 'progress_callback' and not _accept_all and k not in _params]
                if _unknown:
                    raise ValueError(f"监控回测未知参数拒绝静默丢弃: {_unknown}")
                filtered_kwargs = {k: v for k, v in kwargs.items() if k != 'progress_callback'}

                # 运行回测:单chunk失败计数续跑下一chunk,不整轮死;
                # 全部chunk失败在循环结束明确标monitor_failed
                try:
                    result = backtest_engine.run_backtest(
                        chunk_data, **filtered_kwargs)
                except Exception as _chunk_err:
                    self.failed_chunks = getattr(
                        self, 'failed_chunks', 0) + 1
                    self.last_monitor_error = (
                        f"chunk {processed_rows}-{end_row} 回测失败: "
                        f"{_chunk_err}")
                    logger.warning(self.last_monitor_error)
                    processed_rows = end_row
                    continue

                # 调用进度回调
                progress_callback = kwargs.get('progress_callback')
                if progress_callback and callable(progress_callback):
                    try:
                        progress_callback(end_row, len(data), result)
                    except Exception as e:
                        logger.warning(f"进度回调失败: {e}")

                if _stop and _stop.is_set():
                    logger.info(f"收到停止信号，退出监控循环 - 线程: {thread_name}")
                    break

                # 计算实时指标
                metrics = self._calculate_real_time_metrics(result, start_time)
                if metrics is None:
                    self.failed_chunks = getattr(self, 'failed_chunks', 0) + 1
                    self.last_monitor_error = f"chunk {processed_rows}-{end_row} 指标计算失败/无数据"
                    logger.warning(self.last_monitor_error)
                    processed_rows = end_row
                    continue

                # 检查预警
                alerts = self._check_alerts(metrics)

                # 存储数据
                self._store_metrics(metrics)
                self._store_alerts(alerts)

                # 更新历史记录
                self.metrics_history.append(metrics)
                self.alerts_history.extend(__import__('copy').deepcopy(alerts))
                _maxp=self.chart_config.get('max_points',1000)
                if isinstance(_maxp,bool) or not isinstance(_maxp,int) or _maxp<=0: _maxp=1000
                _maxp=min(_maxp,100000)
                if len(self.alerts_history)>_maxp: self.alerts_history=self.alerts_history[-_maxp:]
                if len(self.metrics_history) > _maxp:
                    self.metrics_history = self.metrics_history[-_maxp:]

                # 发送数据到队列（用于实时图表更新）
                try:
                    self.data_queue.put({
                        'type': 'metrics',
                        'data': metrics,
                        'progress': end_row / len(data) if len(data) else 1.0
                    }, timeout=1.0)  # 添加超时避免阻塞

                    if alerts:
                        self.data_queue.put({
                            'type': 'alerts',
                            'data': alerts
                        }, timeout=1.0)
                except queue.Full:
                    logger.warning("数据队列已满，跳过本次数据推送")

                processed_rows = end_row

                # 短暂休眠，给其他线程机会，同时允许更快响应停止信号
                time.sleep(0.01)

                # 控制更新频率
                elapsed = time.time() - start_time
                if elapsed < self.update_interval:
                    time.sleep(self.update_interval - elapsed)

        except Exception as e:
            logger.error(f"监控循环异常: {e}")
            self.last_monitor_error = str(e)
            self.monitor_failed = True
        finally:
            # 明确失败:有失败chunk且一条指标都没产出不得报no_data/
            # stopped冒充正常结束
            if getattr(self, 'failed_chunks', 0) and not self.metrics_history:
                self.monitor_failed = True
                if not self.last_monitor_error:
                    self.last_monitor_error = (
                        f"全部{self.failed_chunks}个chunk失败,无监控指标")
            if _gen is None or _gen == self._generation:
                self.is_monitoring = False

    def _calculate_real_time_metrics(self, backtest_result: Any, start_time: float) -> RealTimeMetrics:
        """计算实时指标"""
        _deg_reasons = []

        def _df_freshness(_df):
            """iter213:df末根超7天/未来不得冒新鲜timestamp=now交付,
            标degraded;无时间轴不判(纯returns帧合法)。"""
            _axes = []
            try:
                if isinstance(_df.index, pd.DatetimeIndex) and len(_df.index):
                    _axes.append(_df.index)
                for _tc in ('date', 'datetime', 'trade_date', 'timestamp', 'time'):
                    if _tc in _df.columns and len(_df):
                        _axes.append(pd.DatetimeIndex(
                            pd.to_datetime(_df[_tc], errors='coerce')))
            except Exception:
                return 'kdata_time_invalid'
            for _ax in _axes:
                if _ax.isna().any() or not _ax.is_monotonic_increasing:
                    return 'kdata_time_invalid'
                _now = (pd.Timestamp.now(tz=_ax.tz) if _ax.tz is not None
                        else pd.Timestamp.now())
                from core.future_gate import axis_has_future as _ahf_rt
                if _ahf_rt(_ax):
                    return 'kdata_time_future'
                if (_now - _ax[-1]) > pd.Timedelta(days=7):
                    return 'kdata_stale'
            return None

        try:
            # 处理不同的结果格式
            if isinstance(backtest_result, pd.DataFrame):
                result_df = backtest_result
                _fresh = _df_freshness(result_df)
                if _fresh:
                    _deg_reasons.append(_fresh)
                for _bc in ('returns','position'):
                    if _bc in result_df.columns and (result_df[_bc].dtype==bool
                            or (result_df[_bc].dtype==object and result_df[_bc].map(lambda v: isinstance(v,bool)).any())):
                        return None
                
                # 计算累计收益
                if 'returns' in result_df.columns and len(result_df) > 0:
                    _rv = pd.to_numeric(result_df['returns'], errors='coerce')
                    _rv = _rv[np.isfinite(_rv.astype(float)) & (_rv.astype(float) >= -1.0)]
                    cumulative_series = (1 + _rv).cumprod()
                    cumulative_return = float(cumulative_series.iloc[-1] - 1) if len(_rv) else None
                else:
                    cumulative_return = None
                
                # 计算当前回撤
                current_drawdown = None
                _max_dd = None
                if 'returns' in result_df.columns and len(result_df) > 0:
                    _rv2 = pd.to_numeric(result_df['returns'], errors='coerce')
                    _rv2 = _rv2[np.isfinite(_rv2.astype(float)) & (_rv2.astype(float) >= -1.0)]
                    if len(_rv2):
                        cumulative_series = (1 + _rv2).cumprod()
                        running_max = cumulative_series.cummax().clip(lower=1.0)
                        _dd_series = (cumulative_series - running_max) / running_max.replace(0, np.nan)
                        current_drawdown = float(_dd_series.iloc[-1]) if np.isfinite(_dd_series.iloc[-1]) else None
                        _max_dd = float(abs(_dd_series.min())) if _dd_series.notna().any() else None
                
                # 从DataFrame计算其他指标
                if 'position' in result_df.columns:
                    _pos = pd.to_numeric(result_df['position'], errors='coerce'); position_count = int((np.isfinite(_pos.astype(float)) & (_pos != 0)).sum())
                else:
                    position_count = None
                
                # 获取最新的单期收益
                if 'returns' in result_df.columns and len(result_df) > 0:
                    latest_return = result_df['returns'].iloc[-1]
                else:
                    latest_return = None
                
                # DataFrame分支:能从returns实测的算,算不了=None未知,不硬编码全零假安全
                from backtest.unified_backtest_engine import UnifiedRiskMetrics
                # 与累计收益同一有效行口径(有限且>=-1):<-100%行不得
                # 只进Sharpe/波动/VaR不进累计,口径分裂假指标
                _rets = (pd.to_numeric(result_df['returns'], errors='coerce')
                         if 'returns' in result_df.columns else pd.Series(dtype=float))
                _rets = _rets[np.isfinite(_rets.astype(float))
                              & (_rets.astype(float) >= -1.0)]
                _dvol = float(_rets.std()) if len(_rets) >= 2 else None
                _vol = _dvol*(252**0.5) if _dvol is not None else None
                _sharpe = (float(_rets.mean() / _dvol)*(252**0.5) if _dvol and _dvol > 0 else None)
                _var = float(-_rets.quantile(0.05)) if len(_rets) >= 20 else None
                # 无成交明细:正收益bar占比不是交易胜率,不冒充
                _win = None
                risk_metrics = UnifiedRiskMetrics(
                    total_return=cumulative_return,
                    max_drawdown=_max_dd,
                    annualized_return=None,
                    sharpe_ratio=_sharpe, sortino_ratio=None, volatility=_vol,
                    var_95=_var, win_rate=_win, profit_factor=None
                )
                trade_stats = {'total_trades': None}  # 无成交明细未知,不报0笔
                
            elif isinstance(backtest_result, dict):
                # 回执互核:失败/矛盾dict不得产正常指标;降级/部分完成
                # 透传degraded,不洗白成正常
                from core.bool_parsing import receipt_ok as _rok, strict_bool as _sb_rt, is_valid_bool_value as _ivb_rt, _negative_marker_bad as _nmb_rt
                _markers = ('success','ok','status','degraded','partial','error',
                            'errors','error_code','error_message','failed','stale',
                            'assessed','persist_pending','identity_conflict',
                            'reconciliation_required','cancel_confirmed','complete')
                _receipt_degraded = None
                if any(_k in backtest_result for _k in _markers):
                    _hard = False
                    for _k in ('success','ok'):
                        if _k in backtest_result and (not _ivb_rt(backtest_result.get(_k)) or not _sb_rt(backtest_result.get(_k))):
                            _hard = True
                    _st = backtest_result.get('status')
                    _st = getattr(_st, 'value', _st)
                    if isinstance(_st, str) and _st.strip().lower() in (
                            'failed','failure','error','fail','cancelled','canceled','timeout','unhealthy','unavailable'):
                        _hard = True
                    elif 'status' in backtest_result and not isinstance(_st, str):
                        _hard = True
                    for _k in ('error','errors','error_code','error_message','failed','stale'):
                        if _k in backtest_result and _nmb_rt(backtest_result.get(_k)):
                            _hard = True
                    if _hard:
                        logger.error(f"回测回执失败/矛盾,拒绝产正常指标: { {k: backtest_result.get(k) for k in _markers if k in backtest_result} }")
                        return None
                    from core.bool_parsing import markers_bad as _mb_rt
                    if _mb_rt(backtest_result.get,
                              lambda _k: _k in backtest_result):
                        _receipt_degraded = 'receipt_markers_bad'
                    if isinstance(_st, str) and _st.strip().lower() in ('degraded','partial','stale','unknown','pending','queued','processing','in_progress','submitted'):
                        _receipt_degraded = _receipt_degraded or f'status:{_st}'
                result_df = backtest_result.get('backtest_result', pd.DataFrame())
                if not isinstance(result_df, pd.DataFrame):
                    if result_df is None:
                        result_df = pd.DataFrame()
                    else:
                        logger.error('backtest_result非DataFrame,拒绝产指标')
                        return None
                risk_metrics = backtest_result.get('risk_metrics', None)
                # iter213:dict别名互核——risk_metrics对象/dict、扁平键、
                # trade_statistics、cumulative_return/total_trades别名
                # 双写冲突不得拼成一套正常指标,冲突标degraded保留主源;
                # 主源缺失时别名补位,非法别名不静默忽略
                import math as _m_alias
                def _alias_num(_v):
                    if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                            or not _m_alias.isfinite(float(_v)):
                        return None
                    return float(_v)
                def _alias_check(_name, _primary, _alias_present, _alias):
                    """返回应采用值;冲突/非法别名记degraded原因。"""
                    if not _alias_present or _alias is None:
                        return _primary
                    _an = _alias_num(_alias)
                    if _an is None:
                        _deg_reasons.append(f'alias_invalid:{_name}')
                        return _primary
                    _pn = _alias_num(_primary)
                    if _primary is not None and _pn is None:
                        _deg_reasons.append(f'alias_invalid:{_name}')
                        return _primary
                    if _pn is None:
                        return _an
                    if abs(_pn - _an) > 1e-6 + 1e-6 * max(abs(_pn), abs(_an)):
                        _deg_reasons.append(f'alias_conflict:{_name}')
                    return _primary
                _rm_fields = ('total_return', 'max_drawdown', 'sharpe_ratio',
                              'volatility', 'var_95', 'win_rate',
                              'profit_factor', 'current_drawdown')
                _rm_values = {}
                for _f in _rm_fields:
                    if isinstance(risk_metrics, dict):
                        _primary = risk_metrics.get(_f)
                    elif risk_metrics is not None:
                        _primary = getattr(risk_metrics, _f, None)
                    else:
                        _primary = None
                    _rm_values[_f] = _alias_check(
                        _f, _primary, _f in backtest_result,
                        backtest_result.get(_f))
                _rm_values['total_return'] = _alias_check(
                    'total_return', _rm_values.get('total_return'),
                    'cumulative_return' in backtest_result,
                    backtest_result.get('cumulative_return'))
                _ts_raw = backtest_result.get('trade_statistics')
                if _ts_raw is not None and not isinstance(_ts_raw, dict):
                    _deg_reasons.append('alias_invalid:trade_statistics')
                    _ts_raw = {}
                _ts = _ts_raw or {}
                for _f in ('win_rate', 'profit_factor'):
                    _rm_values[_f] = _alias_check(
                        _f, _rm_values.get(_f), _f in _ts, _ts.get(_f))
                _tt = _ts.get('total_trades') if 'total_trades' in _ts else None
                _tt = _alias_check('total_trades', _tt,
                                   'total_trades' in backtest_result,
                                   backtest_result.get('total_trades'))
                _tt = _alias_check('total_trades', _tt,
                                   'trade_count' in backtest_result,
                                   backtest_result.get('trade_count'))
                _tt = _alias_check('total_trades', _tt,
                                   'trade_count' in _ts, _ts.get('trade_count'))
                trade_stats = {'total_trades': _tt}
                # current_drawdown幅值不得超max_drawdown(拼指标信号)
                _cd_n, _md_n = (_alias_num(_rm_values.get('current_drawdown')),
                                _alias_num(_rm_values.get('max_drawdown')))
                if _cd_n is not None and _md_n is not None and \
                        abs(_cd_n) > abs(_md_n) + 1e-6:
                    _deg_reasons.append(
                        'alias_conflict:current_drawdown_exceeds_max')
                if risk_metrics is None or isinstance(risk_metrics, dict):
                    from backtest.unified_backtest_engine import UnifiedRiskMetrics
                    risk_metrics = UnifiedRiskMetrics(
                        total_return=_rm_values.get('total_return'),
                        max_drawdown=_rm_values.get('max_drawdown'),
                        sharpe_ratio=_rm_values.get('sharpe_ratio'),
                        volatility=_rm_values.get('volatility'),
                        var_95=_rm_values.get('var_95'),
                        win_rate=_rm_values.get('win_rate'),
                        profit_factor=_rm_values.get('profit_factor'))
                
                _fresh = _df_freshness(result_df)
                if _fresh:
                    _deg_reasons.append(_fresh)
                for _bc in ('returns','position'):
                    if _bc in result_df.columns and (result_df[_bc].dtype==bool or (result_df[_bc].dtype==object and result_df[_bc].map(lambda v: isinstance(v,bool)).any())):
                        return None
                # 计算累计收益
                if 'returns' in result_df.columns and len(result_df) > 0:
                    _rv = pd.to_numeric(result_df['returns'], errors='coerce')
                    _rv = _rv[np.isfinite(_rv.astype(float)) & (_rv.astype(float) >= -1.0)]
                    cumulative_series = (1 + _rv).cumprod()
                    cumulative_return = float(cumulative_series.iloc[-1] - 1) if len(_rv) else None
                    # iter213:df累计与total_return别名冲突=拼指标,降级
                    _tr_alias = _rm_values.get('total_return')
                    if cumulative_return is not None and isinstance(
                            _tr_alias, (int, float)) and not isinstance(
                            _tr_alias, bool) and abs(
                            cumulative_return - float(_tr_alias)) > (
                            1e-4 + 1e-4 * max(abs(cumulative_return),
                                               abs(float(_tr_alias)))):
                        _deg_reasons.append('alias_conflict:df_cumulative_vs_total_return')
                else:
                    cumulative_return = _rm_values.get('total_return')
                
                # 计算当前回撤
                current_drawdown = _rm_values.get('current_drawdown')
                
                # 获取最新的单期收益
                if 'returns' in result_df.columns and len(result_df) > 0:
                    latest_return = result_df['returns'].iloc[-1]
                else:
                    latest_return = None
                
                # 仓位计数
                if 'position' in result_df.columns:
                    _pos = pd.to_numeric(result_df['position'], errors='coerce'); position_count = int((np.isfinite(_pos.astype(float)) & (_pos != 0)).sum())
                else:
                    position_count = None
                    
            else:
                logger.error(f"未知回测结果类型 {type(backtest_result)},不产出全零指标")
                return None

            import math as _m
            if latest_return is not None:
                try: latest_return=float(latest_return)
                except Exception: latest_return=None
                if latest_return is not None and (not _m.isfinite(latest_return) or latest_return < -1.0): latest_return=None
            _cov=None; _deg=bool(_deg_reasons)
            _rd = locals().get('_receipt_degraded')
            if _rd:
                _deg = True
                _deg_reasons.append(str(_rd))
            try:
                _attrs = getattr(result_df, 'attrs', None) or {}
                if isinstance(_attrs, dict) and _attrs:
                    from core.bool_parsing import markers_bad as _mb_at, \
                        strict_bool as _sb_at, is_valid_bool_value as _ivb_at
                    if _mb_at(_attrs.get, lambda _k: _k in _attrs):
                        _deg = True
                    for _k in ('success', 'ok'):
                        if _k in _attrs and (not _ivb_at(_attrs.get(_k))
                                             or not _sb_at(_attrs.get(_k))):
                            _deg = True
                    _st_at = getattr(_attrs.get('status'), 'value',
                                     _attrs.get('status'))
                    if 'status' in _attrs and (not isinstance(_st_at, str)
                            or _st_at.strip().lower() not in (
                                'ok', 'success', 'complete', 'completed',
                                'ready')):
                        _deg = True
            except Exception:
                _deg = True
            try:
                if 'returns' in result_df.columns and len(result_df):
                    _all=pd.to_numeric(result_df['returns'],errors='coerce')
                    _av=_all.astype(float)
                    _cov=float((np.isfinite(_av) & (_av>=-1.0)).mean())
                    _deg=_deg or _cov<1.0  # 任一剔除(NaN/Inf/<-100%)即degraded,不覆盖回执降级
            except Exception: pass
            # 扁平/对象指标有限性与范围校验:NaN/Inf/越界(win_rate>1、
            # max_drawdown>1、volatility<0 等)标 degraded 并置 None,
            # 不得原样交付冒充正常指标
            def _metric(_v, _lo=None, _hi=None):
                nonlocal _deg
                if _v is None:
                    return None
                if isinstance(_v, bool) or type(_v).__name__ == 'bool_' \
                        or not isinstance(_v, (int, float)) \
                        or not _m.isfinite(float(_v)) \
                        or (_lo is not None and float(_v) < _lo) \
                        or (_hi is not None and float(_v) > _hi):
                    _deg = True
                    return None
                return float(_v)
            _rmv = locals().get('_rm_values') or {}
            def _rm_get(_f):
                return _rmv[_f] if _f in _rmv else getattr(risk_metrics, _f, None)
            cumulative_return = _metric(cumulative_return, _lo=-1.0)
            current_drawdown = _metric(current_drawdown, _lo=-1.0, _hi=1.0)
            _max_dd_out = _metric(_rm_get('max_drawdown'),
                                  _lo=0.0, _hi=1.0)
            _sharpe_out = _metric(_rm_get('sharpe_ratio'))
            _vol_out = _metric(_rm_get('volatility'), _lo=0.0)
            _var_out = _metric(_rm_get('var_95'), _lo=-1.0)
            _win_out = _metric(_rm_get('win_rate'),
                               _lo=0.0, _hi=1.0)
            _pf_out = _metric(_rm_get('profit_factor'),
                              _lo=0.0)
            _tc = trade_stats.get('total_trades') \
                if isinstance(trade_stats, dict) else None
            if _tc is not None and (isinstance(_tc, bool)
                    or not isinstance(_tc, (int, float))
                    or not _m.isfinite(float(_tc))
                    or float(_tc) != int(float(_tc)) or float(_tc) < 0):
                _deg = True
                _tc = None
            elif _tc is not None:
                _tc = int(_tc)
            # risk_metrics 对象自身降级标记透传
            try:
                from core.bool_parsing import markers_bad as _mb_rm
                if _mb_rm(lambda _k: getattr(risk_metrics, _k, None),
                          lambda _k: hasattr(risk_metrics, _k)):
                    _deg = True
            except Exception:
                _deg = True
            execution_time = time.time() - start_time
            memory_usage = self._get_memory_usage()
            cpu_usage = self._get_cpu_usage()

            return RealTimeMetrics(
                timestamp=datetime.now(),
                current_return=latest_return,
                cumulative_return=cumulative_return,
                current_drawdown=current_drawdown,
                max_drawdown=_max_dd_out,
                sharpe_ratio=_sharpe_out,
                volatility=_vol_out,
                var_95=_var_out,
                position_bars=position_count,
                trade_count=_tc,
                win_rate=_win_out,
                profit_factor=_pf_out,
                execution_time=execution_time,
                memory_usage=memory_usage,
                cpu_usage=cpu_usage, returns_coverage=_cov, degraded=_deg,
                degraded_reason=';'.join(dict.fromkeys(_deg_reasons)) or None
            )

        except Exception as e:
            logger.error(f"计算实时指标失败: {e}")
            return None  # 失败不产出全零假安全指标落库

    def _get_memory_usage(self) -> float:
        """获取内存使用率"""
        try:
            return psutil.virtual_memory().percent
        except Exception:
            return None

    def _get_cpu_usage(self) -> float:
        """获取CPU使用率"""
        try:
            return psutil.cpu_percent(interval=0.1)
        except Exception:
            return None

    def _check_alerts(self, metrics: RealTimeMetrics) -> List[AlertMessage]:
        """检查预警条件"""
        alerts = []

        try:
            # 检查最大回撤
            alerts.extend(self._check_metric_alert(
                "max_drawdown", metrics.max_drawdown, "风险管理",
                "最大回撤超过阈值", lambda cv, th: cv > th
            ))

            # 检查Sharpe比率
            alerts.extend(self._check_metric_alert(
                "sharpe_ratio", metrics.sharpe_ratio, "收益质量",
                "Sharpe比率低于阈值", lambda cv, th: cv < th
            ))

            # 检查VaR
            alerts.extend(self._check_metric_alert(
                "var_95", metrics.var_95, "风险管理",
                "VaR风险超过阈值", lambda cv, th: cv > th
            ))

            # 检查波动率
            alerts.extend(self._check_metric_alert(
                "volatility", metrics.volatility, "风险管理",
                "波动率超过阈值", lambda cv, th: cv > th
            ))

            # 检查胜率
            alerts.extend(self._check_metric_alert(
                "win_rate", metrics.win_rate, "交易质量",
                "胜率低于阈值", lambda cv, th: cv < th
            ))

        except Exception as e:
            logger.error(f"检查预警失败: {e}")

        return alerts

    def _check_metric_alert(self, metric_name: str, current_value: float,
                            category: str, message_template: str,
                            condition_func: Callable) -> List[AlertMessage]:
        """检查单个指标的预警"""
        alerts = []
        thresholds = self.alert_thresholds.get(metric_name, {})
        if current_value is None or isinstance(current_value,bool) or not isinstance(current_value,(int,float)) or not np.isfinite(current_value):
            return [AlertMessage(
                timestamp=datetime.now(), level=AlertLevel.WARNING,
                category="数据质量", message=f"{metric_name} 未评估,无法判断预警",
                metric_name=metric_name, current_value=None,
                threshold_value=None, recommendation="检查指标计算链路")]
        for level_name in ('emergency','critical','warning'):
            if level_name not in thresholds:
                continue
            threshold = thresholds[level_name]
            if condition_func(current_value, threshold):
                level = AlertLevel(level_name)

                alert = AlertMessage(
                    timestamp=datetime.now(),
                    level=level,
                    category=category,
                    message=f"{message_template}: {current_value:.4f}",
                    metric_name=metric_name,
                    current_value=current_value,
                    threshold_value=threshold,
                    recommendation=self._get_recommendation(metric_name, level)
                )
                alerts.append(alert)
                break  # 只触发最高级别的预警

        return alerts

    def _get_recommendation(self, metric_name: str, level: AlertLevel) -> str:
        """获取预警建议"""
        recommendations = {
            "max_drawdown": {
                AlertLevel.WARNING: "建议减少仓位或加强止损",
                AlertLevel.CRITICAL: "建议立即减仓并检查策略",
                AlertLevel.EMERGENCY: "建议停止交易并全面检查策略"
            },
            "sharpe_ratio": {
                AlertLevel.WARNING: "建议优化策略参数",
                AlertLevel.CRITICAL: "建议暂停策略并重新评估",
                AlertLevel.EMERGENCY: "建议停止策略并进行全面检查"
            },
            "var_95": {
                AlertLevel.WARNING: "建议关注风险控制",
                AlertLevel.CRITICAL: "建议加强风险管理措施",
                AlertLevel.EMERGENCY: "建议立即降低风险敞口"
            },
            "volatility": {
                AlertLevel.WARNING: "建议降低策略波动性",
                AlertLevel.CRITICAL: "建议调整策略参数降低波动",
                AlertLevel.EMERGENCY: "建议暂停高波动策略"
            },
            "win_rate": {
                AlertLevel.WARNING: "建议优化入场时机",
                AlertLevel.CRITICAL: "建议重新评估策略逻辑",
                AlertLevel.EMERGENCY: "建议停止策略并重新设计"
            }
        }

        return recommendations.get(metric_name, {}).get(level, "建议咨询专业人士")

    def _store_metrics(self, metrics: RealTimeMetrics):
        """存储指标到数据库"""
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path), enable_foreign_keys=False)
            with db.get_connection() as conn:
                conn.execute("""
                    INSERT INTO metrics_history (
                        run_id, timestamp, current_return, cumulative_return, current_drawdown,
                        max_drawdown, sharpe_ratio, volatility, var_95, position_count,
                        trade_count, win_rate, profit_factor, execution_time,
                        memory_usage, cpu_usage
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    self.run_id,
                    metrics.timestamp.isoformat(),
                    metrics.current_return,
                    metrics.cumulative_return,
                    metrics.current_drawdown,
                    metrics.max_drawdown,
                    metrics.sharpe_ratio,
                    metrics.volatility,
                    metrics.var_95,
                    metrics.position_bars,
                    metrics.trade_count,
                    metrics.win_rate,
                    metrics.profit_factor,
                    metrics.execution_time,
                    metrics.memory_usage,
                    metrics.cpu_usage
                ))
                # 保留策略低频执行(每100次),防每chunk全表扫描
                self._store_count = getattr(self, '_store_count', 0) + 1
                if self._store_count % 100 == 1:
                    conn.execute("DELETE FROM metrics_history WHERE timestamp < datetime('now','-30 days')")
                    conn.execute("DELETE FROM metrics_history WHERE id NOT IN (SELECT id FROM metrics_history ORDER BY id DESC LIMIT 100000)")

            self.last_metrics_store_error = None
            self.last_store_error = self.last_alerts_store_error
            return True
        except Exception as e:
            logger.error(f"存储指标失败: {e}")
            self.last_metrics_store_error = str(e)
            self.last_store_error = str(e)
            return False

    def _store_alerts(self, alerts: List[AlertMessage]):
        """存储预警到数据库"""
        try:
            if not alerts:
                return True

            db = UnifiedSQLiteAccess.get_instance(str(self.db_path), enable_foreign_keys=False)
            with db.get_connection() as conn:
                alert_data = [
                    (
                        alert.timestamp.isoformat(),
                        alert.level.value,
                        alert.category,
                        alert.message,
                        alert.metric_name,
                        alert.current_value,
                        alert.threshold_value,
                        alert.recommendation
                    )
                    for alert in alerts
                ]
                conn.executemany("""
                    INSERT INTO alerts_history (
                        run_id, timestamp, level, category, message, metric_name,
                        current_value, threshold_value, recommendation
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, [(self.run_id,) + tuple(a) for a in alert_data])
                if getattr(self, '_store_count', 0) % 100 == 1:
                    conn.execute("DELETE FROM alerts_history WHERE timestamp < datetime('now','-30 days')")
                    conn.execute("DELETE FROM alerts_history WHERE id NOT IN (SELECT id FROM alerts_history ORDER BY id DESC LIMIT 50000)")

            self.last_alerts_store_error = None
            self.last_store_error = self.last_metrics_store_error
            return True
        except Exception as e:
            logger.error(f"存储预警失败: {e}")
            self.last_alerts_store_error = str(e)
            self.last_store_error = str(e)
            return False

    def generate_real_time_dashboard(self, output_path: str = "reports/real_time_dashboard.html"):
        """生成实时仪表板"""
        try:
            if not self.metrics_history:
                logger.warning("没有监控数据，无法生成仪表板")
                self.last_dashboard_error='no_data'; return False

            # 创建子图
            fig = make_subplots(
                rows=3, cols=2,
                subplot_titles=[
                    "累积收益率", "回撤分析",
                    "风险指标", "交易统计",
                    "系统性能", "预警统计"
                ],
                specs=[
                    [{"secondary_y": False}, {"secondary_y": False}],
                    [{"secondary_y": True}, {"secondary_y": False}],
                    [{"secondary_y": True}, {"type": "bar"}]
                ]
            )

            # 准备数据
            timestamps = [m.timestamp for m in self.metrics_history]
            cumulative_returns = [
                m.cumulative_return for m in self.metrics_history]
            drawdowns = [m.current_drawdown for m in self.metrics_history]
            sharpe_ratios = [m.sharpe_ratio for m in self.metrics_history]
            volatilities = [m.volatility for m in self.metrics_history]
            win_rates = [m.win_rate for m in self.metrics_history]
            trade_counts = [m.trade_count for m in self.metrics_history]
            execution_times = [m.execution_time for m in self.metrics_history]
            memory_usages = [m.memory_usage for m in self.metrics_history]

            # 1. 累积收益率
            fig.add_trace(
                go.Scatter(x=timestamps, y=cumulative_returns,
                           name="累积收益率", line=dict(color="green")),
                row=1, col=1
            )

            # 2. 回撤分析
            fig.add_trace(
                go.Scatter(x=timestamps, y=drawdowns, name="当前回撤",
                           fill='tonexty', line=dict(color="red")),
                row=1, col=2
            )

            # 3. 风险指标
            fig.add_trace(
                go.Scatter(x=timestamps, y=sharpe_ratios,
                           name="Sharpe比率", line=dict(color="blue")),
                row=2, col=1
            )
            fig.add_trace(
                go.Scatter(x=timestamps, y=volatilities,
                           name="波动率", line=dict(color="orange")),
                row=2, col=1, secondary_y=True
            )

            # 4. 交易统计
            fig.add_trace(
                go.Scatter(x=timestamps, y=win_rates, name="胜率",
                           line=dict(color="purple")),
                row=2, col=2
            )

            # 5. 系统性能
            fig.add_trace(
                go.Scatter(x=timestamps, y=execution_times,
                           name="执行时间", line=dict(color="brown")),
                row=3, col=1
            )
            fig.add_trace(
                go.Scatter(x=timestamps, y=memory_usages,
                           name="内存使用", line=dict(color="pink")),
                row=3, col=1, secondary_y=True
            )

            # 6. 预警统计
            alert_counts = self._get_alert_statistics()
            fig.add_trace(
                go.Bar(x=list(alert_counts.keys()), y=list(
                    alert_counts.values()), name="预警次数"),
                row=3, col=2
            )

            # 更新布局
            fig.update_layout(
                title="实时回测监控仪表板",
                height=1000,
                showlegend=True,
                template=self.chart_config["theme"]
            )

            # 保存仪表板
            Path(output_path).parent.mkdir(parents=True, exist_ok=True)
            fig.write_html(output_path)

            logger.info(f"实时仪表板已生成: {output_path}")
            self.last_dashboard_error=None; return True
        except Exception as e:
            logger.error(f"生成实时仪表板失败: {e}")
            self.last_dashboard_error=str(e); return False

    def _get_alert_statistics(self) -> Dict[str, int]:
        """获取预警统计"""
        try:
            alert_counts = {}
            for alert in self.alerts_history:
                level = alert.level.value
                alert_counts[level] = alert_counts.get(level, 0) + 1
            self.last_alert_stats_error = None
            return alert_counts

        except Exception as e:
            self.last_alert_stats_error = str(e)
            return {'error': str(e), 'assessed': False}

    def generate_performance_report(self, output_path: str = "reports/performance_report.html") -> str:
        """生成性能报告"""
        try:
            if not self.metrics_history:
                self.last_report_error='no_data'; return "" 

            latest_metrics = self.metrics_history[-1]

            # 生成HTML报告
            html_content = f"""
            <!DOCTYPE html>
            <html>
            <head>
                <title>实时回测性能报告</title>
                <style>
                    body {{ font-family: Arial, sans-serif; margin: 20px; }}
                    .header {{ background-color: #f0f0f0; padding: 20px; border-radius: 5px; }}
                    .metrics {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 20px; margin: 20px 0; }}
                    .metric-card {{ background-color: #f9f9f9; padding: 15px; border-radius: 5px; border-left: 4px solid #007bff; }}
                    .alert {{ background-color: #fff3cd; border: 1px solid #ffeaa7; padding: 10px; margin: 10px 0; border-radius: 5px; }}
                    .critical {{ background-color: #f8d7da; border-color: #f5c6cb; }}
                    .emergency {{ background-color: #d1ecf1; border-color: #bee5eb; }}
                </style>
            </head>
            <body>
                <div class="header">
                    <h1>实时回测性能报告</h1>
                    <p>生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</p>
                    <p>监控级别: {self.monitoring_level.value}</p>
                </div>
                
                <h2>关键指标</h2>
                <div class="metrics">
                    <div class="metric-card">
                        <h3>累积收益率</h3>
                        <p>{latest_metrics.cumulative_return:.2%}</p>
                    </div>
                    <div class="metric-card">
                        <h3>最大回撤</h3>
                        <p>{latest_metrics.max_drawdown:.2%}</p>
                    </div>
                    <div class="metric-card">
                        <h3>Sharpe比率</h3>
                        <p>{latest_metrics.sharpe_ratio:.3f}</p>
                    </div>
                    <div class="metric-card">
                        <h3>年化波动率</h3>
                        <p>{latest_metrics.volatility:.2%}</p>
                    </div>
                    <div class="metric-card">
                        <h3>胜率</h3>
                        <p>{latest_metrics.win_rate:.2%}</p>
                    </div>
                    <div class="metric-card">
                        <h3>交易次数</h3>
                        <p>{latest_metrics.trade_count}</p>
                    </div>
                </div>
                
                <h2>系统性能</h2>
                <div class="metrics">
                    <div class="metric-card">
                        <h3>执行时间</h3>
                        <p>{latest_metrics.execution_time:.3f}秒</p>
                    </div>
                    <div class="metric-card">
                        <h3>内存使用</h3>
                        <p>{latest_metrics.memory_usage:.1f}%</p>
                    </div>
                    <div class="metric-card">
                        <h3>CPU使用</h3>
                        <p>{latest_metrics.cpu_usage:.1f}%</p>
                    </div>
                </div>
                
                <h2>最近预警</h2>
                {self._generate_alerts_html()}
                
            </body>
            </html>
            """

            # 保存报告
            Path(output_path).parent.mkdir(parents=True, exist_ok=True)
            with open(output_path, 'w', encoding='utf-8') as f:
                f.write(html_content)

            logger.info(f"性能报告已生成: {output_path}")
            return output_path

        except Exception as e:
            logger.error(f"生成性能报告失败: {e}")
            self.last_report_error=str(e); return ""

    def _generate_alerts_html(self) -> str:
        """生成预警HTML"""
        try:
            if not self.alerts_history:
                return "<p>暂无预警信息</p>"

            # 获取最近的预警（最多10条）
            recent_alerts = self.alerts_history[-10:]

            html = ""
            for alert in reversed(recent_alerts):  # 最新的在前
                css_class = "alert"
                if alert.level == AlertLevel.CRITICAL:
                    css_class += " critical"
                elif alert.level == AlertLevel.EMERGENCY:
                    css_class += " emergency"

                html += f"""
                <div class="{css_class}">
                    <strong>{alert.level.value.upper()}</strong> - {alert.category}<br>
                    {alert.message}<br>
                    <small>时间: {alert.timestamp.strftime('%Y-%m-%d %H:%M:%S')}</small><br>
                    <small>建议: {alert.recommendation}</small>
                </div>
                """

            return html

        except Exception:
            return "<p>预警信息加载失败</p>"

    def get_monitoring_summary(self) -> Dict[str, Any]:
        """获取监控摘要"""
        try:
            _store_err = (getattr(self, 'last_store_error', None)
                          or getattr(self, 'last_metrics_store_error', None)
                          or getattr(self, 'last_alerts_store_error', None))
            if not self.metrics_history:
                if getattr(self, 'monitor_failed', False) \
                        or (getattr(self, 'failed_chunks', 0)
                            and not self.is_monitoring):
                    return {"status": "failed",
                            "message": "监控回测失败,无指标产出",
                            "failed_chunks": getattr(
                                self, 'failed_chunks', 0),
                            "last_monitor_error": getattr(
                                self, 'last_monitor_error', None),
                            "degraded": True}
                if _store_err:
                    return {"status": "degraded", "message": "暂无监控数据且落盘失败未恢复",
                            "store_error": str(_store_err), "degraded": True}
                return {"status": "no_data", "message": "暂无监控数据"}

            latest = self.metrics_history[-1]
            def _fin_list(vals):
                import math as _m
                return [float(v) for v in vals if isinstance(v,(int,float)) and not isinstance(v,bool) and _m.isfinite(v)]
            returns = _fin_list([m.cumulative_return for m in self.metrics_history])
            drawdowns = _fin_list([m.max_drawdown for m in self.metrics_history])
            sharpe_ratios = _fin_list([m.sharpe_ratio for m in self.metrics_history])
            _now = datetime.now()
            _age = (_now - latest.timestamp).total_seconds() if latest.timestamp else None
            _thread_alive = bool(self.monitor_thread and self.monitor_thread.is_alive())
            _stale = _age is None or _age < -60 or _age > max(60.0, 10*float(getattr(self,'update_interval',1.0) or 1.0))
            _status = "active" if (self.is_monitoring and _thread_alive and not _stale) else ("degraded" if self.is_monitoring else "stopped")
            if _store_err or getattr(latest, 'degraded', False) \
                    or getattr(self, 'failed_chunks', 0):
                _status = "degraded"  # 未恢复落盘错误/降级指标/失败chunk不得报active
            if getattr(self, 'monitor_failed', False):
                _status = "failed"
            return {
                "status": _status,
                "degraded": bool(_store_err or getattr(latest, 'degraded', False)
                                 or getattr(self, 'failed_chunks', 0)),
                "failed_chunks": getattr(self, 'failed_chunks', 0),
                "last_monitor_error": getattr(
                    self, 'last_monitor_error', None),
                "store_error": str(_store_err) if _store_err else None,
                "thread_alive": _thread_alive,
                "latest_age_seconds": _age,
                "stale": _stale,
                "monitoring_level": self.monitoring_level.value,
                "data_points": len(self.metrics_history),
                "latest_metrics": {
                    "timestamp": latest.timestamp.isoformat(),
                    "cumulative_return": latest.cumulative_return,
                    "max_drawdown": latest.max_drawdown,
                    "sharpe_ratio": latest.sharpe_ratio,
                    "trade_count": latest.trade_count
                },
                "statistics": {
                    "avg_return": float(np.mean(returns)) if returns else None,
                    "max_return": max(returns) if returns else None,
                    "min_return": min(returns) if returns else None,
                    "avg_drawdown": float(np.mean(drawdowns)) if drawdowns else None,
                    "max_drawdown": max(drawdowns) if drawdowns else None,
                    "avg_sharpe": float(np.mean(sharpe_ratios)) if sharpe_ratios else None
                },
                "alerts": {
                    "total_alerts": len(self.alerts_history),
                    "recent_alerts": len([a for a in self.alerts_history if datetime.now() - timedelta(hours=1) <= a.timestamp <= datetime.now()])
                }
            }

        except Exception as e:
            logger.error(f"获取监控摘要失败: {e}")
            return {"status": "error", "message": str(e)}

# 便捷函数

def create_real_time_monitor(
        monitoring_level: MonitoringLevel = MonitoringLevel.REAL_TIME,
        update_interval: float = 1.0) -> RealTimeBacktestMonitor:
    """创建实时监控器"""
    return RealTimeBacktestMonitor(monitoring_level, update_interval)

def start_monitoring_session(
    backtest_engine: Any,
    data: pd.DataFrame,
    monitoring_level: MonitoringLevel = MonitoringLevel.REAL_TIME,
    **kwargs
) -> RealTimeBacktestMonitor:
    """启动监控会话"""
    monitor = create_real_time_monitor(monitoring_level)
    if not monitor.start_monitoring(backtest_engine, data, **kwargs):
        raise RuntimeError('监控启动失败,拒绝交付假active monitor')
    return monitor
