#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
增强版风险监控和预警系统

集成了AI预测、智能化分析和实时监控功能：
1. 智能风险预测和早期预警
2. 多维度风险指标监控
3. 自适应阈值调整
4. 风险传播分析
5. 智能风险控制建议
6. 实时风险仪表板

作者: FactorWeave-Quant团队
版本: 2.0 (增强智能化功能)
"""

import asyncio
from core.cache_freshness import is_fresh_ts
import json
from datetime import datetime, timedelta
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Dict, List, Optional, Any, Tuple, Callable
from concurrent.futures import ThreadPoolExecutor
import threading
import queue
import time

import numpy as np
import pandas as pd
from loguru import logger
from sklearn.ensemble import IsolationForest, RandomForestClassifier
from sklearn.preprocessing import StandardScaler
from sklearn.cluster import DBSCAN
import joblib

from core.database.unified_sqlite_access import UnifiedSQLiteAccess

try:
    from core.risk_alert import RiskAlertSystem
    from core.services.ai_prediction_service import AIPredictionService, PredictionType
    from core.services.enhanced_performance_bridge import EnhancedPerformanceBridge
    CORE_AVAILABLE = True
except ImportError as e:
    logger.warning(f"核心组件不可用: {e}")
    CORE_AVAILABLE = False


# 存量 resolved 可能是 NULL/'false'/'FALSE' 等旧值:只有明确真值
# (1/'true'/'1'/'yes')算已解决,其余一律按未解决活跃告警计,
# 防旧告警漏计冒充无活跃风险。
_RESOLVED_SQL = ("(COALESCE(resolved = 1, 0) OR "
                 "(typeof(resolved) = 'text' AND "
                 "lower(trim(resolved)) IN ('true', '1', 'yes')))")
_UNRESOLVED_SQL = f"(NOT {_RESOLVED_SQL})"


def _resolved_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in ('true', '1', 'yes')
    return False


class RiskLevel(Enum):
    """风险级别"""
    VERY_LOW = "very_low"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"
    EXTREME = "extreme"


class RiskCategory(Enum):
    """风险类别"""
    MARKET_RISK = "market_risk"
    CREDIT_RISK = "credit_risk"
    LIQUIDITY_RISK = "liquidity_risk"
    OPERATIONAL_RISK = "operational_risk"
    MODEL_RISK = "model_risk"
    CONCENTRATION_RISK = "concentration_risk"
    SYSTEMIC_RISK = "systemic_risk"
    SYSTEM_RISK = "system_risk"


class AlertPriority(Enum):
    """预警优先级"""
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"
    EMERGENCY = "emergency"


def _risk_finite_number(value, field_name, *, allow_none=False):
    """域校验:非bool有限数值(numpy/Decimal标量亦可),归一float。"""
    if value is None and allow_none:
        return None
    import math as _math
    from decimal import Decimal as _Decimal
    if isinstance(value, bool):
        raise ValueError(f'{field_name}须有限数值,不得为bool')
    if isinstance(value, _Decimal):
        if not value.is_finite():
            raise ValueError(f'{field_name}须有限数值:{value!r}')
        return float(value)
    # numpy标量不注册numbers ABC,按模块名识别不额外依赖
    if type(value).__module__.startswith('numpy'):
        try:
            value = float(value)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f'{field_name}须有限数值:{value!r}')
    if not isinstance(value, (int, float)) or not _math.isfinite(float(value)):
        raise ValueError(f'{field_name}须有限数值:{value!r}')
    return float(value)


def _risk_unit_interval(value, field_name):
    _v = _risk_finite_number(value, field_name)
    if not 0.0 <= _v <= 1.0:
        raise ValueError(f'{field_name}须在[0,1]:{value!r}')
    return _v


def _risk_nonempty_str(value, field_name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{field_name}须非空字符串')
    return value


def _risk_timestamp_not_future(value, field_name='timestamp'):
    if not isinstance(value, datetime):
        raise ValueError(f'{field_name}须datetime')
    _now = datetime.now(value.tzinfo) if value.tzinfo is not None else datetime.now()
    if value > _now:
        raise ValueError(f'{field_name}不得为未来时间:{value!r}')
    return value


def _risk_str_list(value, field_name):
    if not isinstance(value, (list, tuple)):
        raise ValueError(f'{field_name}须list[str]')
    return [_risk_nonempty_str(_v, field_name) for _v in value]



def _parse_risk_ts(value):
    """解析 timestamp/as_of 别名:datetime/ISO字符串/epoch;tz-aware 转换
    到本地 naive(不剥 tz 冒充本地);不可解析返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return value.astimezone().replace(tzinfo=None) if value.tzinfo else value
    from datetime import date as _date_cls
    if isinstance(value, _date_cls):
        return datetime(value.year, value.month, value.day)
    if isinstance(value, (int, float)):
        import math as _m
        if not _m.isfinite(float(value)):
            return None
        try:
            _f = float(value)
            return datetime.fromtimestamp(_f / 1000.0 if _f > 1e12 else _f)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str) and value.strip():
        try:
            _dt = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
        except ValueError:
            return None
        return _dt.astimezone().replace(tzinfo=None) if _dt.tzinfo else _dt
    return None


def _alias_ts(mapping):
    """别名戳互核:任一存在但不可解析/彼此差>1天/任一明显未来
    (>now+5min,统一未来门) => (None, True 冲突),未来别名不得被
    正常别名以 min() 掩盖(iter218);日期型 as_of 今天午夜+
    盘中 timestamp 均不未来,不误杀。无别名 => (None, False);
    否则 (最早戳, False)。"""
    if not isinstance(mapping, dict):
        return None, False
    _vals = []
    for _k in ('timestamp', 'as_of', 'asof', 'updated_at'):
        if _k in mapping and mapping.get(_k) is not None:
            _dt = _parse_risk_ts(mapping.get(_k))
            if _dt is None:
                return None, True
            _vals.append(_dt)
    if not _vals:
        return None, False
    if (max(_vals) - min(_vals)).total_seconds() > 86400:
        return None, True
    from core.future_gate import moment_is_future as _mif_alias
    if any(_mif_alias(_v) for _v in _vals):
        return None, True
    return min(_vals), False

@dataclass
class RiskMetric:
    """风险指标"""
    name: str
    value: float
    threshold: float
    level: RiskLevel
    category: RiskCategory
    timestamp: datetime = field(default_factory=datetime.now)
    confidence: float = 0.0  # 未校准评分,缺失不默认满格
    trend: str = "stable"  # increasing, decreasing, stable
    prediction: Optional[float] = None

    def __post_init__(self):
        self.name = _risk_nonempty_str(self.name, 'RiskMetric.name')
        self.value = _risk_finite_number(self.value, 'RiskMetric.value')
        self.threshold = _risk_finite_number(self.threshold, 'RiskMetric.threshold')
        if not isinstance(self.level, RiskLevel):
            raise ValueError('RiskMetric.level须RiskLevel')
        if not isinstance(self.category, RiskCategory):
            raise ValueError('RiskMetric.category须RiskCategory')
        _risk_timestamp_not_future(self.timestamp, 'RiskMetric.timestamp')
        self.confidence = _risk_unit_interval(self.confidence, 'RiskMetric.confidence')
        self.trend = _risk_nonempty_str(self.trend, 'RiskMetric.trend')
        self.prediction = _risk_finite_number(
            self.prediction, 'RiskMetric.prediction', allow_none=True)


@dataclass
class RiskAlert:
    """风险预警"""
    id: str
    title: str
    message: str
    level: RiskLevel
    priority: AlertPriority
    category: RiskCategory
    metrics: List[RiskMetric]
    timestamp: datetime = field(default_factory=datetime.now)
    resolved: bool = False
    resolution_time: Optional[datetime] = None
    resolution_action: Optional[str] = None
    impact_score: Optional[float] = 0.0  # None=未评估(合法),非None须有限
    recommendations: List[str] = field(default_factory=list)

    def __post_init__(self):
        self.id = _risk_nonempty_str(self.id, 'RiskAlert.id')
        self.title = _risk_nonempty_str(self.title, 'RiskAlert.title')
        self.message = _risk_nonempty_str(self.message, 'RiskAlert.message')
        if not isinstance(self.level, RiskLevel):
            raise ValueError('RiskAlert.level须RiskLevel')
        if not isinstance(self.priority, AlertPriority):
            raise ValueError('RiskAlert.priority须AlertPriority')
        if not isinstance(self.category, RiskCategory):
            raise ValueError('RiskAlert.category须RiskCategory')
        if not isinstance(self.metrics, (list, tuple)) or any(
                not isinstance(_m, RiskMetric) for _m in self.metrics):
            raise ValueError('RiskAlert.metrics须list[RiskMetric]')
        self.metrics = list(self.metrics)
        _risk_timestamp_not_future(self.timestamp, 'RiskAlert.timestamp')
        if not isinstance(self.resolved, bool):
            raise ValueError('RiskAlert.resolved须bool')
        if self.resolution_time is not None:
            _risk_timestamp_not_future(
                self.resolution_time, 'RiskAlert.resolution_time')
        if self.resolution_action is not None:
            _risk_nonempty_str(
                self.resolution_action, 'RiskAlert.resolution_action')
        self.impact_score = _risk_finite_number(
            self.impact_score, 'RiskAlert.impact_score', allow_none=True)
        if self.impact_score is not None and self.impact_score < 0:
            raise ValueError('RiskAlert.impact_score不得为负')
        self.recommendations = _risk_str_list(
            self.recommendations, 'RiskAlert.recommendations')


@dataclass
class RiskScenario:
    """风险情景"""
    name: str
    description: str
    probability: float
    impact: float
    risk_score: float
    affected_metrics: List[str]
    mitigation_strategies: List[str]
    timestamp: datetime = field(default_factory=datetime.now)

    def __post_init__(self):
        self.name = _risk_nonempty_str(self.name, 'RiskScenario.name')
        self.description = _risk_nonempty_str(
            self.description, 'RiskScenario.description')
        self.probability = _risk_unit_interval(
            self.probability, 'RiskScenario.probability')
        self.impact = _risk_finite_number(self.impact, 'RiskScenario.impact')
        self.risk_score = _risk_finite_number(
            self.risk_score, 'RiskScenario.risk_score')
        if self.impact < 0 or self.risk_score < 0:
            raise ValueError('RiskScenario.impact/risk_score不得为负')
        self.affected_metrics = _risk_str_list(
            self.affected_metrics, 'RiskScenario.affected_metrics')
        self.mitigation_strategies = _risk_str_list(
            self.mitigation_strategies, 'RiskScenario.mitigation_strategies')
        _risk_timestamp_not_future(self.timestamp, 'RiskScenario.timestamp')


class EnhancedRiskMonitor:
    """增强版风险监控系统"""

    # 白名单与真消费对齐:max_single_order_value/order_value_warn真读;
    # max_single_position/max_drawdown/var_limit只收不用已移除,传入拒绝未知
    _CONFIG_KEYS = frozenset({'db_path','monitoring_interval','alert_cooldown',
        'max_alerts_per_hour','max_position_snapshot_age_seconds',
        'max_order_age_seconds',
        'max_concentration','concentration_warn',
        'max_single_order_value','order_value_warn'})
    def __init__(self, config: Optional[Dict] = None):
        if config is not None and not isinstance(config, dict):
            raise ValueError('config须dict')
        _unknown = set((config or {}).keys()) - self._CONFIG_KEYS
        if _unknown:
            raise ValueError(f'未知配置键拒绝静默回退默认:{sorted(map(str,_unknown))}')
        self.config = dict(config or {})

        # 基础组件
        self.alert_system = RiskAlertSystem() if CORE_AVAILABLE else None
        try:
            if CORE_AVAILABLE:
                from core.containers import get_service_container
                container = get_service_container()
                self.ai_service = container.resolve(AIPredictionService)
            else:
                self.ai_service = None
        except Exception:
            self.ai_service = None

        # 智能化组件
        self.anomaly_detector = IsolationForest(contamination=0.1, random_state=42)
        self._anomaly_detector_fitted = False
        self._anomaly_detector_call_count = 0
        self._anomaly_detector_retrain_interval = 50
        self.risk_classifier = RandomForestClassifier(n_estimators=100, random_state=42)
        self.scaler = StandardScaler()
        self._scaler_window: List[np.ndarray] = []
        self._scaler_window_size = 100
        self._scaler_retrain_interval = 20
        self._scaler_call_count = 0

        # 监控状态先于DB初始化:DB失败须置error不被后续None覆盖假健康
        self.is_monitoring = False
        self.last_monitor_error = None
        self._db_init_error = None
        self.last_unknown_count = 0
        self._monitor_lock = threading.Lock()
        self._monitor_generation = 0
        self._monitor_stop_event = threading.Event()
        self._monitor_stop_event.set()

        # 数据存储
        self.db_path = Path(self.config.get('db_path', 'data/enhanced_risk_monitor.sqlite'))
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        except Exception as _me:
            self._db_init_error = f'db_init_failed:{_me}'
            self.last_monitor_error = self._db_init_error
            logger.error(f"风险监控DB目录创建失败: {_me}")
        else:
            self._init_database()

        # 预测缓存
        self._prediction_cache = {}  # 预测结果缓存
        self._cache_ttl = 300  # 缓存有效期（秒）
        self.monitoring_thread = None
        self.alert_queue = queue.Queue(maxsize=1000)
        self._alert_dropped = 0

        self._current_positions = []
        self._pending_orders = []
        self._synced_account_id = None
        self._positions_synced_at = None
        self._snapshot_lock = threading.RLock()  # 快照整组读写防撕裂(iter190)
        self._total_assets = None  # 集中度分母(总资产含现金, 批次7)
        self._cash = None

        self._alert_history = {}
        self._alert_history_lock = threading.Lock()
        self.metrics_history = []
        self.alerts_history = []

        # 自适应阈值
        self.adaptive_thresholds = {}
        self.threshold_update_interval = 3600  # 1小时更新一次阈值
        self.last_threshold_update = datetime.now()

        # 风险模型
        self.risk_models = {}
        self.model_performance = {}

        # 配置参数
        _mi = self.config.get('monitoring_interval', 30)
        import math as _m
        if isinstance(_mi, bool) or not isinstance(_mi, (int, float)) or not _m.isfinite(_mi) or _mi <= 0:
            logger.warning(f"monitoring_interval非法({_mi!r}),回退30秒")
            _inv = f"invalid_monitoring_interval:{_mi!r}"
            self.last_monitor_error = (
                f"{self.last_monitor_error};{_inv}"
                if getattr(self, 'last_monitor_error', None) else _inv)
            _mi = 30
        self.monitoring_interval = min(3600.0, max(1.0, float(_mi)))  # 钳制防忙循环/停止挂死
        _cd = self.config.get('alert_cooldown', 300)
        self.alert_cooldown = float(_cd) if isinstance(_cd,(int,float)) and not isinstance(_cd,bool) and _m.isfinite(_cd) and _cd >= 0 else 300.0
        _mh = self.config.get('max_alerts_per_hour', 10)
        self.max_alerts_per_hour = int(_mh) if isinstance(_mh,int) and not isinstance(_mh,bool) and _mh > 0 else 10
        self._alert_emit_times = []  # 近1小时已发告警时刻(上限真实施)
        self._alert_last_emit = {}  # (title,category)->时刻(冷却真实施,有界)
        self.last_latest_metrics_assessed = False  # 最新指标是否已评估

        logger.info("增强版风险监控系统初始化完成")

    def _init_database(self) -> bool:
        """初始化数据库;失败置_db_init_error/last_monitor_error返False。"""
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()

                # 风险指标表
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS risk_metrics (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        value REAL NOT NULL,
                        threshold REAL NOT NULL,
                        level TEXT NOT NULL,
                        category TEXT NOT NULL,
                        timestamp DATETIME NOT NULL,
                        confidence REAL DEFAULT 0.0,
                        trend TEXT DEFAULT 'stable',
                        prediction REAL
                    )
                ''')

                # 风险预警表
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS risk_alerts (
                        id TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        message TEXT NOT NULL,
                        level TEXT NOT NULL,
                        priority TEXT NOT NULL,
                        category TEXT NOT NULL,
                        timestamp DATETIME NOT NULL,
                        resolved BOOLEAN DEFAULT FALSE,
                        resolution_time DATETIME,
                        resolution_action TEXT,
                        impact_score REAL DEFAULT 0.0
                    )
                ''')

                # 风险情景表
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS risk_scenarios (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        description TEXT NOT NULL,
                        probability REAL NOT NULL,
                        impact REAL NOT NULL,
                        risk_score REAL NOT NULL,
                        affected_metrics TEXT,
                        mitigation_strategies TEXT,
                        timestamp DATETIME NOT NULL
                    )
                ''')

                # 自适应阈值表
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS adaptive_thresholds (
                        metric_name TEXT PRIMARY KEY,
                        threshold_value REAL NOT NULL,
                        confidence_interval REAL NOT NULL,
                        last_updated DATETIME NOT NULL,
                        update_count INTEGER DEFAULT 1
                    )
                ''')

            logger.info("风险监控数据库初始化完成")
            self._db_init_error = None
            if str(getattr(self, 'last_monitor_error', '') or '').startswith('db_init_failed'):
                self.last_monitor_error = None
            return True

        except Exception as e:
            self._db_init_error = f'db_init_failed:{e}'
            self.last_monitor_error = self._db_init_error
            logger.error(f"初始化数据库失败: {e}")
            return False

    def start_monitoring(self):
        """启动风险监控:start前复核DB,stop未确认(旧线程仍活)拒绝双循环。"""
        if getattr(self, '_disposed', False):
            logger.error("风险监控已cleanup拒绝复活")
            return False
        # DB复核在锁外:初始化失败/DB损坏不得假启动报健康
        if not self._init_database():
            self.is_monitoring = False
            logger.error(f"风险监控DB复核失败拒绝启动: {self._db_init_error}")
            return False
        with self._monitor_lock:
            _t = getattr(self, 'monitoring_thread', None)
            if _t is not None and _t.is_alive():
                if self.is_monitoring:
                    logger.warning("风险监控已在运行")
                    return True
                # stop未确认:旧循环仍活,新开即双循环,拒绝待其退出
                self.last_monitor_error = 'monitor_thread_not_stopped'
                logger.error("旧监控线程未停止确认,拒绝启动新循环")
                return False
            self._monitor_generation += 1
            _gen = self._monitor_generation
            _event = threading.Event()
            self._monitor_stop_event = _event
            self.is_monitoring = True
            self.monitoring_thread = threading.Thread(
                target=self._monitoring_loop, args=(_gen, _event), daemon=True)
            self.monitoring_thread.start()
        logger.info("增强版风险监控已启动")
        return True

    def stop_monitoring(self):
        """停止风险监控:set本代Event可中断sleep,递增generation,join查活。"""
        with self._monitor_lock:
            self.is_monitoring = False
            self._monitor_generation += 1
            _event = getattr(self, '_monitor_stop_event', None)
            if _event is not None:
                _event.set()
            _t = self.monitoring_thread
        if _t is not None and _t.is_alive() and _t is not threading.current_thread():
            _t.join(timeout=min(10.0, max(2.0, self.monitoring_interval + 1)))
        _alive = bool(_t and _t.is_alive())
        if _alive:
            self.last_monitor_error = "monitor_thread_not_stopped"
            logger.error("增强版风险监控停止未确认:线程仍活")
            return False
        logger.info("增强版风险监控已停止")
        return True

    def _put_alert(self, alert):
        # 冷却+每小时上限真实施(此前配置只存不用,循环无上限刷告警)
        _now = datetime.now()
        _times = [t for t in getattr(self, '_alert_emit_times', [])
                  if (_now - t).total_seconds() < 3600]
        self._alert_emit_times = _times
        if len(_times) >= getattr(self, 'max_alerts_per_hour', 10):
            self._alert_dropped = getattr(self, '_alert_dropped', 0) + 1
            return
        _key = (str(getattr(alert, 'title', '')), str(getattr(alert, 'category', '')))
        # 冷却表有界:过期键(已过冷却期)先清,仍超上限淘汰最旧,
        # 防任意 title 组合无界增长
        _cooldown = getattr(self, 'alert_cooldown', 300)
        _emit = getattr(self, '_alert_last_emit', None)
        if not isinstance(_emit, dict):
            _emit = self._alert_last_emit = {}
        if len(_emit) > 4096:  # 超限才全扫清理,常态 O(1)
            for _k in [k for k, t in _emit.items()
                       if not isinstance(t, datetime)
                       or (_now - t).total_seconds() >= _cooldown]:
                del _emit[_k]
        _last = _emit.get(_key)
        if _last is not None and (_now - _last).total_seconds() < _cooldown:
            self._alert_dropped = getattr(self, '_alert_dropped', 0) + 1
            return
        try:
            self.alert_queue.put_nowait(alert)
            _times.append(_now)
            _emit[_key] = _now
            while len(_emit) > 4096:
                del _emit[min(_emit, key=lambda k: _emit[k])]
        except queue.Full:
            self._alert_dropped = getattr(self, '_alert_dropped', 0) + 1

    def _monitoring_loop(self, _gen=None, _stop_event=None):
        """监控主循环:每阶段动作前复核generation/Event,
        sleep改Event.wait可中断,旧代不继续落盘/发告警。"""
        def _current():
            return (self.is_monitoring
                    and (_gen is None or _gen == self._monitor_generation)
                    and not (_stop_event is not None and _stop_event.is_set()))
        while _current():
            try:
                risk_metrics = self._collect_risk_metrics()
                if not _current():
                    break
                if self.alert_system and risk_metrics:
                    try:
                        system_alerts = self.alert_system.check_risk_alerts(risk_metrics)
                        self.last_unknown_count = getattr(self.alert_system, 'last_unknown_count', 0)
                        for _sa in system_alerts or []:
                            if not _current():
                                break
                            self._put_alert(_sa)
                        if system_alerts:
                            logger.info(f"RiskAlertSystem 检测到 {len(system_alerts)} 个业务风险预警")
                    except Exception as alert_error:
                        self.last_monitor_error = f"RiskAlertSystem 检查失败: {alert_error}"
                        logger.warning(self.last_monitor_error)
                if not _current():
                    break
                analyzed_metrics = self._analyze_risk_metrics(risk_metrics)
                if not _current():
                    break
                predicted_risks = self._predict_risk_trends(analyzed_metrics)
                if not _current():
                    break
                anomalies = self._detect_risk_anomalies(analyzed_metrics)
                if not _current():
                    break
                alerts = self._generate_intelligent_alerts(
                    analyzed_metrics, predicted_risks, anomalies
                )
                if not _current():
                    break
                if self._should_update_thresholds():
                    self._update_adaptive_thresholds(analyzed_metrics)
                if not _current():
                    break
                self._save_metrics(analyzed_metrics)
                if not _current():
                    break
                self._save_alerts(alerts)
                for alert in alerts:
                    if not _current():
                        break
                    self._put_alert(alert)
                if _stop_event is not None:
                    _stop_event.wait(self.monitoring_interval)
                else:
                    time.sleep(self.monitoring_interval)
            except Exception as e:
                if not _current():
                    break
                self.last_monitor_error = f"风险监控循环出错: {e}"
                logger.error(f"风险监控循环出错: {e}")
                if _stop_event is not None:
                    _stop_event.wait(self.monitoring_interval)
                else:
                    time.sleep(self.monitoring_interval)

    def _collect_risk_metrics(self) -> Dict[str, Any]:
        """收集风险指标"""
        try:
            base_metrics = {}

            # R268-F3: RiskMonitor.get_risk_metrics 死桥接已删除 (risk_control.py 原实现:
            # 恒 ImportError → 全 0 兜底, 且 _position_records 无任何数据源)。
            # 增强监控指标由下方 system_metrics + analyzed_metrics 构成。

            system_metrics = {}
            try:
                import psutil
                cpu_percent = psutil.cpu_percent(interval=0.1)
                memory = psutil.virtual_memory()
                disk = psutil.disk_usage('/')
                system_metrics = {
                    'system_risk': {
                        'cpu_usage': round(cpu_percent / 100.0, 4),
                        'memory_usage': round(memory.percent / 100.0, 4),
                        'disk_usage': round(disk.percent / 100.0, 4),
                    }
                }
            except ImportError:
                logger.warning("psutil不可用，无法获取系统性能指标")
            except Exception as sys_error:
                logger.warning(f"获取系统性能指标失败: {sys_error}")

            base_metrics.update(system_metrics)
            return base_metrics

        except Exception as e:
            self.last_monitor_error = f"收集风险指标失败: {e}"
            logger.error(f"收集风险指标失败: {e}")
            return {}

    def _analyze_risk_metrics(self, raw_metrics: Dict[str, Any]) -> List[RiskMetric]:
        """分析风险指标"""
        analyzed_metrics = []

        _errors = []
        for category, metrics in (raw_metrics or {}).items():
            for metric_name, value in (metrics or {}).items():
                try:
                    # 获取自适应阈值
                    threshold = self._get_adaptive_threshold(metric_name, value)

                    # 计算风险级别
                    risk_level = self._calculate_risk_level(value, threshold)

                    # 计算趋势
                    trend = self._calculate_trend(metric_name, value)

                    # 计算置信度
                    confidence = self._calculate_confidence(metric_name, value)

                    metric = RiskMetric(
                        name=metric_name,
                        value=value,
                        threshold=threshold,
                        level=risk_level,
                        category=RiskCategory(category.replace('_risk', '_risk')),
                        confidence=confidence,
                        trend=trend
                    )

                    analyzed_metrics.append(metric)
                except Exception as e:
                    _errors.append(f"{category}.{metric_name}: {e}")
                    logger.error(f"分析风险指标失败(跳过坏指标): {category}.{metric_name}: {e}")
        if _errors:
            self.last_monitor_error = "; ".join(_errors)
        elif not analyzed_metrics:
            # 采集为空(未启动/psutil失败)同样未评估, 不静默空转
            self.last_monitor_error = "风险指标全部未评估(采集为空)"
        else:
            self.last_monitor_error = None  # 成功轮次清零, 不永久报旧错
        return analyzed_metrics

    def _get_cached_prediction(self, prediction_type: str, cache_key: str):
        """获取缓存的预测结果"""
        import time
        current_time = time.time()

        if cache_key in self._prediction_cache:
            cached_result, timestamp = self._prediction_cache[cache_key]
            if is_fresh_ts(timestamp, self._cache_ttl, now=current_time):
                return __import__('copy').deepcopy(cached_result)
            del self._prediction_cache[cache_key]  # 过期即删不无界

        return None

    def _cache_prediction(self, cache_key: str, result):
        """缓存预测结果"""
        import time
        if cache_key not in self._prediction_cache and len(self._prediction_cache) >= 512:
            self._prediction_cache.pop(next(iter(self._prediction_cache)), None)
        self._prediction_cache[cache_key] = (__import__('copy').deepcopy(result), time.time())

    def _predict_risk_trends(self, metrics: List[RiskMetric]) -> Dict[str, float]:
        """预测风险趋势"""
        predictions = {}

        def _valid_prediction(result):
            """回执校验:(ok,value,reason)。predicted_value 必须存在且
            非 bool 有限数;缺失绝不用当前值冒充预测。缓存路径同校验。"""
            import math as _mp
            if not isinstance(result, dict):
                return False, None, 'prediction_receipt_invalid'
            # 全标记互核:success真但 status=degraded/pending、degraded/partial/
            # stale/failed 真、error_code 非空等冲突一律未评估(清 metric.prediction)
            if not __import__('core.bool_parsing', fromlist=['receipt_ok']).receipt_ok(result):
                return False, None, 'prediction_receipt_conflict_or_not_successful'
            if 'predicted_value' not in result:
                return False, None, 'predicted_value_missing'
            _pv = result.get('predicted_value')
            if isinstance(_pv, bool) or not isinstance(_pv, (int, float)) \
                    or not _mp.isfinite(float(_pv)):
                return False, None, 'predicted_value_invalid'
            return True, float(_pv), None

        _errors = []
        try:
            if not self.ai_service:
                for metric in metrics:
                    metric.prediction = None  # 无预测服务不留陈旧预测冒充本轮
                return predictions

            for metric in metrics:
                # 使用AI服务预测未来风险值

                _hist = self._get_metric_history(metric.name)
                _mkt = self._get_market_conditions()
                import hashlib as _hl, json as _json
                # 全量指纹:历史/市场条件不截断(截断尾部碰撞会串用旧预测);
                # category/threshold 入键(同名指标不同类/阈值不得共用缓存)
                _cat = getattr(getattr(metric, 'category', None), 'value',
                               getattr(metric, 'category', None))
                _fp = _hl.sha256(_json.dumps(
                    {'h': _hist, 'm': _mkt, 'name': metric.name,
                     'value': metric.value, 'category': str(_cat),
                     'threshold': getattr(metric, 'threshold', None)},
                    sort_keys=True, default=str).encode()).hexdigest()
                cache_key = (f"risk_forecast_{metric.name}_{_cat}_"
                             f"{getattr(metric, 'threshold', None)}_{metric.value}_{_fp}")

                # 尝试从缓存获取结果
                prediction_result = self._get_cached_prediction("RISK_FORECAST", cache_key)
                _from_cache = prediction_result is not None

                if prediction_result is None:
                    # 缓存未命中，进行预测
                    prediction_result = self.ai_service.predict(
                        PredictionType.RISK_FORECAST,
                        {
                            'metric_name': metric.name,
                            'current_value': metric.value,
                            'historical_data': _hist,
                            'market_conditions': _mkt
                        }
                    )

                _ok, _pv, _reason = _valid_prediction(prediction_result)
                if not _ok:
                    # 缺失/无效预测:跳过+记 error/degraded,不写
                    # metric.prediction(清陈旧值),更不用当前值冒充。
                    metric.prediction = None
                    if _from_cache:
                        # 毒化缓存淘汰,下轮重新预测,不反复交付坏回执
                        self._prediction_cache.pop(cache_key, None)
                    _errors.append(f"{metric.name}:{_reason}")
                    continue
                if not _from_cache:
                    self._cache_prediction(cache_key, prediction_result)
                predictions[metric.name] = _pv
                metric.prediction = _pv

            if _errors:
                self.last_monitor_error = (
                    '预测未评估(回执无效,不赋值): ' + '; '.join(_errors))
            return predictions

        except Exception as e:
            logger.error(f"预测风险趋势失败: {e}")
            self.last_monitor_error = f"预测风险趋势失败(未评估): {e}"
            return predictions

    def _detect_risk_anomalies(self, metrics: List[RiskMetric]) -> List[RiskMetric]:
        """检测风险异常"""
        anomalies = []

        try:
            if len(metrics) < 2:
                return anomalies

            # 准备数据
            metric_values = np.array([[m.value, m.confidence] for m in metrics])

            # 标准化 - 滚动窗口重新拟合，避免跨调用数据分布不一致
            self._scaler_call_count += 1
            for mv in metric_values:
                self._scaler_window.append(mv.copy())
            if len(self._scaler_window) > self._scaler_window_size:
                self._scaler_window = self._scaler_window[-self._scaler_window_size:]

            if (self._scaler_call_count % self._scaler_retrain_interval == 0
                    and len(self._scaler_window) >= self._scaler_retrain_interval):
                self.scaler.fit(np.array(self._scaler_window))
                normalized_values = self.scaler.transform(metric_values)
            elif hasattr(self.scaler, 'mean_'):
                normalized_values = self.scaler.transform(metric_values)
            else:
                self.scaler.fit(np.array(self._scaler_window))
                normalized_values = self.scaler.transform(metric_values)

            # 异常检测 - 定期重新训练避免检测退化
            self._anomaly_detector_call_count += 1
            if (self._anomaly_detector_call_count % self._anomaly_detector_retrain_interval == 0
                    and len(self._scaler_window) >= 10):
                anomaly_scores = self.anomaly_detector.fit_predict(normalized_values)
                logger.info(f"IsolationForest定期重新训练，调用次数: {self._anomaly_detector_call_count}")
            elif self._anomaly_detector_fitted:
                anomaly_scores = self.anomaly_detector.predict(normalized_values)
            else:
                anomaly_scores = self.anomaly_detector.fit_predict(normalized_values)
                self._anomaly_detector_fitted = True

            # 收集异常指标
            for i, score in enumerate(anomaly_scores):
                if score == -1:  # 异常
                    anomalies.append(metrics[i])

            return anomalies

        except Exception as e:
            logger.error(f"检测风险异常失败: {e}")
            self.last_monitor_error = f"检测风险异常失败(未评估): {e}"
            return []

    def _generate_intelligent_alerts(self, metrics: List[RiskMetric],
                                     predictions: Dict[str, float],
                                     anomalies: List[RiskMetric]) -> List[RiskAlert]:
        """生成智能预警"""
        alerts = []

        try:
            # 高风险指标预警
            high_risk_metrics = [m for m in metrics if m.level in [RiskLevel.HIGH, RiskLevel.CRITICAL, RiskLevel.EXTREME]]

            if high_risk_metrics:
                alert = self._create_high_risk_alert(high_risk_metrics)
                if alert:
                    alerts.append(alert)

            # 异常检测预警
            if anomalies:
                alert = self._create_anomaly_alert(anomalies)
                if alert:
                    alerts.append(alert)

            # 趋势预警
            trend_alerts = self._create_trend_alerts(metrics, predictions)
            alerts.extend(trend_alerts)

            # 组合风险预警
            portfolio_alert = self._create_portfolio_risk_alert(metrics)
            if portfolio_alert:
                alerts.append(portfolio_alert)

            return alerts

        except Exception as e:
            logger.error(f"生成智能预警失败: {e}")
            self.last_monitor_error = f"生成智能预警失败: {e}"
            alerts.append(RiskAlert(
                id=f"internal_error_{__import__('uuid').uuid4().hex}",
                title="风险预警生成失败(未评估)",
                message=f"智能预警生成异常, 已保留此前告警: {e}",
                level=RiskLevel.HIGH, priority=AlertPriority.CRITICAL,
                category=RiskCategory.SYSTEM_RISK if hasattr(RiskCategory, 'SYSTEM_RISK') else list(RiskCategory)[0],
                metrics=list(metrics or [])))
            return alerts

    def _create_high_risk_alert(self, high_risk_metrics: List[RiskMetric]) -> Optional[RiskAlert]:
        """创建高风险预警"""
        try:
            if not high_risk_metrics:
                return None

            # 计算综合风险分数
            risk_score = np.mean([self._metric_to_score(m) for m in high_risk_metrics])

            # 确定预警级别
            if risk_score > 0.9:
                priority = AlertPriority.EMERGENCY
                level = RiskLevel.EXTREME
            elif risk_score > 0.7:
                priority = AlertPriority.CRITICAL
                level = RiskLevel.CRITICAL
            else:
                priority = AlertPriority.WARNING
                level = RiskLevel.HIGH

            # 生成建议
            recommendations = self._generate_risk_recommendations(high_risk_metrics)

            for metric in high_risk_metrics:
                level = self._check_alert_escalation(metric.name, level)

            alert = RiskAlert(
                id=f"high_risk_{__import__('uuid').uuid4().hex}",
                title="高风险指标预警",
                message=f"检测到 {len(high_risk_metrics)} 个高风险指标，综合风险分数: {risk_score:.2f}",
                level=level,
                priority=priority,
                category=RiskCategory.SYSTEMIC_RISK,
                metrics=high_risk_metrics,
                impact_score=risk_score,
                recommendations=recommendations
            )

            return alert

        except Exception as e:
            # 高风险已检出但告警生成异常:记 last_monitor_error 并返未评估
            # 告警,不得返 None 冒充无高风险
            logger.error(f"创建高风险预警失败: {e}")
            self.last_monitor_error = f"高风险告警生成失败(未评估): {e}"
            try:
                return RiskAlert(
                    id=f"high_risk_unknown_{__import__('uuid').uuid4().hex}",
                    title="高风险指标预警未评估",
                    message=(f"检测到 {len(high_risk_metrics)} 个高风险指标但"
                             f"告警生成异常,风险未评估不得按无风险处理: {e}"),
                    level=RiskLevel.HIGH, priority=AlertPriority.CRITICAL,
                    category=RiskCategory.SYSTEMIC_RISK,
                    metrics=list(high_risk_metrics), impact_score=None,
                    recommendations=["立即人工核查高风险指标与告警链路"])
            except Exception:
                return None

    def _unassessed_alert(self, prefix, title, message, metrics,
                          category) -> Optional[RiskAlert]:
        """告警构造失败的未评估告警:记 last_monitor_error 并返显式
        未评估告警(impact_score=None),不得返 None 冒充无风险。
        metrics 只保留合法 RiskMetric;连未评估告警都建不了才返
        None,但错误标记已落。"""
        self.last_monitor_error = f"{title}(未评估): {message}"
        try:
            return RiskAlert(
                id=f"{prefix}_unknown_{__import__('uuid').uuid4().hex}",
                title=title, message=message,
                level=RiskLevel.HIGH, priority=AlertPriority.CRITICAL,
                category=category,
                metrics=[m for m in (metrics or [])
                         if isinstance(m, RiskMetric)],
                impact_score=None,
                recommendations=["立即人工核查风险指标与告警链路"])
        except Exception as e:
            logger.error(f"未评估告警构造亦失败: {e}")
            return None

    def _create_anomaly_alert(self, anomalies: List[RiskMetric]) -> Optional[RiskAlert]:
        """创建异常检测预警"""
        try:
            if not anomalies:
                return None

            alert = RiskAlert(
                id=f"anomaly_{__import__('uuid').uuid4().hex}",
                title="风险异常检测预警",
                message=f"检测到 {len(anomalies)} 个异常风险指标",
                level=RiskLevel.HIGH,
                priority=AlertPriority.WARNING,
                category=RiskCategory.MODEL_RISK,
                metrics=anomalies,
                impact_score=0.7,
                recommendations=[
                    "立即检查异常指标的数据来源",
                    "验证风险模型的准确性",
                    "考虑调整风险阈值",
                    "加强对异常指标的监控频率"
                ]
            )

            return alert

        except Exception as e:
            logger.error(f"创建异常检测预警失败: {e}")
            return self._unassessed_alert(
                'anomaly', '风险异常检测预警未评估',
                f"检测到异常指标但告警生成异常,风险未评估不得按无风险处理: {e}",
                anomalies, RiskCategory.MODEL_RISK)

    def _create_trend_alerts(self, metrics: List[RiskMetric],
                             predictions: Dict[str, float]) -> List[RiskAlert]:
        """创建趋势预警:逐指标隔离,非有限预测记未评估预警不静默无风险。"""
        import math as _math
        alerts = []
        for metric in metrics:
            if metric.name not in predictions:
                continue
            try:
                predicted_value = float(predictions[metric.name])
                current_value = float(metric.value)
            except Exception as e:
                logger.error(f"趋势预警指标{metric.name}解析失败: {e}")
                predicted_value = current_value = float('nan')
            if not (_math.isfinite(predicted_value) and _math.isfinite(current_value)):
                alerts.append(RiskAlert(
                    id=f"trend_unknown_{metric.name}_{__import__('uuid').uuid4().hex}",
                    title=f"{metric.name}风险趋势未评估",
                    message=f"{metric.name}预测/当前值非有限,趋势未评估不得按无风险处理",
                    level=RiskLevel.MEDIUM, priority=AlertPriority.WARNING,
                    category=metric.category, metrics=[metric],
                    impact_score=None,
                    recommendations=["检查预测与指标数据来源"]))
                continue
            change_rate = abs(predicted_value - current_value) / abs(current_value) if current_value != 0 else (0.0 if predicted_value == 0 else float('inf'))
            if change_rate > 0.3:
                direction = "上升" if predicted_value > current_value else "下降"
                alerts.append(RiskAlert(
                    id=f"trend_{metric.name}_{__import__('uuid').uuid4().hex}",
                    title=f"{metric.name}风险趋势预警",
                    message=f"预测{metric.name}将{direction} {change_rate:.1%}",
                    level=RiskLevel.MEDIUM, priority=AlertPriority.WARNING,
                    category=metric.category, metrics=[metric],
                    impact_score=min(change_rate, 1.0) if _math.isfinite(change_rate) else 1.0,
                    recommendations=["密切关注变化", "考虑提前采取风险控制措施",
                                     "评估对投资组合的潜在影响"]))
        return alerts

    def _create_portfolio_risk_alert(self, metrics: List[RiskMetric]) -> Optional[RiskAlert]:
        """创建组合风险预警"""
        try:
            # 计算组合整体风险分数
            import math as _math
            _scores = [self._metric_to_score(m) for m in metrics]
            _finite = [x for x in _scores if x is not None and _math.isfinite(x)]
            if metrics and len(_finite) < len(metrics):
                logger.warning(f"组合风险评分覆盖{len(_finite)}/{len(metrics)},非有限指标未评估")
            if metrics and not _finite:
                return self._unassessed_alert(
                    'portfolio', '投资组合整体风险预警未评估',
                    '组合指标评分全部非有限,风险未评估不得按无风险处理',
                    metrics, RiskCategory.SYSTEMIC_RISK)
            avg_score = sum(_finite) / len(metrics) if metrics else 0
            _worst = max(_finite) if _finite else 0

            # 平均或任一极端指标达门槛即预警(平均稀释不得吞极端风险)
            if avg_score > 0.6 or _worst >= 0.9:
                alert = RiskAlert(
                    id=f"portfolio_{__import__('uuid').uuid4().hex}",
                    title="投资组合整体风险预警",
                    message=f"投资组合整体风险水平较高，平均风险分数: {avg_score:.2f}",
                    level=RiskLevel.HIGH if avg_score > 0.8 else RiskLevel.MEDIUM,
                    priority=AlertPriority.CRITICAL if avg_score > 0.8 else AlertPriority.WARNING,
                    category=RiskCategory.SYSTEMIC_RISK,
                    metrics=metrics,
                    impact_score=avg_score,
                    recommendations=[
                        "考虑降低整体仓位",
                        "增加对冲策略",
                        "重新平衡投资组合",
                        "加强风险监控频率"
                    ]
                )

                return alert

            return None

        except Exception as e:
            logger.error(f"创建组合风险预警失败: {e}")
            if not metrics:
                self.last_monitor_error = f"创建组合风险预警失败: {e}"
                return None
            return self._unassessed_alert(
                'portfolio', '投资组合整体风险预警未评估',
                f"组合风险告警生成异常,风险未评估不得按无风险处理: {e}",
                metrics, RiskCategory.SYSTEMIC_RISK)

    def _get_adaptive_threshold(self, metric_name: str, current_value: float) -> float:
        """获取自适应阈值"""
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT threshold_value FROM adaptive_thresholds WHERE metric_name = ?",
                    (metric_name,)
                )
                result = cursor.fetchone()

                if result:
                    _d = self._get_default_threshold(metric_name)
                    _v = float(result[0])
                    # 自适应不得把阈值抬到爆表水平熄火告警:钳制[0.5,1.5]x默认
                    return min(1.5 * _d, max(0.5 * _d, _v)) if _v == _v and abs(_v) != float('inf') else _d
                else:
                    # 使用默认阈值
                    default_threshold = self._get_default_threshold(metric_name)
                    self._save_adaptive_threshold(metric_name, default_threshold)
                    return default_threshold

        except Exception as e:
            logger.error(f"获取自适应阈值失败: {e}")
            return self._get_default_threshold(metric_name)

    def _get_default_threshold(self, metric_name: str) -> float:
        """获取默认阈值"""
        default_thresholds = {
            'volatility': 0.3,
            'beta': 1.5,
            'var_95': 0.05,
            'es_95': 0.08,
            'bid_ask_spread': 0.005,
            'turnover_ratio': 0.5,
            'market_impact': 0.02,
            'herfindahl_index': 0.3,
            'max_position_weight': 0.2,
            'sector_concentration': 0.5,
            'cpu_usage': 0.8,
            'memory_usage': 0.8,
            'disk_usage': 0.9,
            'network_latency': 100
        }

        return default_thresholds.get(metric_name, 0.5)

    def _calculate_risk_level(self, value: float, threshold: float) -> RiskLevel:
        """计算风险级别"""
        import math as _m
        if value is None or threshold is None or isinstance(value,bool) or isinstance(threshold,bool) \
                or not _m.isfinite(float(value)) or float(value) < 0 \
                or not _m.isfinite(float(threshold)) or float(threshold) <= 0:
            return RiskLevel.EXTREME  # 未知/负指标不报极低风险,fail-closed
        ratio = value / threshold

        if ratio >= 2.0:
            return RiskLevel.EXTREME
        elif ratio >= 1.5:
            return RiskLevel.CRITICAL
        elif ratio >= 1.2:
            return RiskLevel.HIGH
        elif ratio >= 1.0:
            return RiskLevel.MEDIUM
        elif ratio >= 0.7:
            return RiskLevel.LOW
        else:
            return RiskLevel.VERY_LOW

    def _calculate_trend(self, metric_name: str, current_value: float) -> str:
        """计算趋势"""
        try:
            history = self._get_metric_history(metric_name, limit=5)
            if not history or len(history) < 2:
                return "unknown"
            # 迭代129: history最新在前,取最近3条升序并纳入当前值(此前方向反转)
            recent_values = [h['value'] for h in reversed(history[:3])
                             if h.get('value') is not None]
            import math as _mt
            if current_value is not None and _mt.isfinite(float(current_value)):
                recent_values.append(float(current_value))
            if len(recent_values) < 2:
                return "unknown"

            # 简单趋势计算
            if recent_values[-1] > recent_values[0] * 1.1:
                return "increasing"
            elif recent_values[-1] < recent_values[0] * 0.9:
                return "decreasing"
            else:
                return "stable"

        except Exception as e:
            logger.error(f"计算趋势失败: {e}")
            return "unknown"

    def _calculate_confidence(self, metric_name: str, value: float) -> float:
        """计算置信度"""
        try:
            # 基于历史数据的方差计算置信度
            history = self._get_metric_history(metric_name, limit=20)
            if not history or len(history) < 5:
                return 0.0  # 历史不足置信未知,不编造0.8

            values = [h['value'] for h in history]
            std_dev = np.std(values)
            mean_val = np.mean(values)

            # 标准化偏差，计算置信度
            if mean_val != 0:
                normalized_std = std_dev / abs(mean_val)
                confidence = max(0.0, 1.0 - normalized_std)
            else:
                confidence = 0.0  # 均值为0无法归一,不补0.5

            return min(1.0, confidence)

        except Exception as e:
            logger.error(f"计算置信度失败: {e}")
            return 0.0

    def _metric_to_score(self, metric: RiskMetric) -> float:
        """将风险指标转换为分数"""
        level_scores = {
            RiskLevel.VERY_LOW: 0.1,
            RiskLevel.LOW: 0.3,
            RiskLevel.MEDIUM: 0.5,
            RiskLevel.HIGH: 0.7,
            RiskLevel.CRITICAL: 0.9,
            RiskLevel.EXTREME: 1.0
        }

        _base = level_scores.get(metric.level, 1.0)
        _conf = metric.confidence
        # 置信未知/冷启动(0/非法)不是低风险证据:不稀释等级分;
        # 有置信时也只轻微缩放,高风险不得被乘到告警门槛以下
        if isinstance(_conf, bool) or not isinstance(_conf, (int, float)) or _conf != _conf or _conf <= 0:
            return _base
        return _base * (0.7 + 0.3 * min(float(_conf), 1.0))


    def _check_alert_escalation(self, metric_name: str, current_level: RiskLevel) -> RiskLevel:
        risk_order = [RiskLevel.VERY_LOW, RiskLevel.LOW, RiskLevel.MEDIUM,
                      RiskLevel.HIGH, RiskLevel.CRITICAL, RiskLevel.EXTREME]
        with self._alert_history_lock:
            history = list(self._alert_history.get(metric_name, []))
        if len(history) >= 3:
            last_three = history[-3:]
            if all(h['level'] == current_level for h in last_three):
                current_idx = risk_order.index(current_level)
                escalated_idx = min(current_idx + 1, len(risk_order) - 1)
                return risk_order[escalated_idx]
        return current_level


    def _generate_risk_recommendations(self, metrics: List[RiskMetric]) -> List[str]:
        """生成风险建议"""
        recommendations = []

        try:
            # 基于风险类别生成建议
            categories = set(m.category for m in metrics)

            for category in categories:
                if category == RiskCategory.MARKET_RISK:
                    recommendations.extend([
                        "考虑增加对冲策略",
                        "降低Beta敞口",
                        "分散投资到不同市场"
                    ])
                elif category == RiskCategory.LIQUIDITY_RISK:
                    recommendations.extend([
                        "增加现金储备",
                        "避免流动性差的资产",
                        "设置流动性缓冲"
                    ])
                elif category == RiskCategory.CONCENTRATION_RISK:
                    recommendations.extend([
                        "增加投资组合分散度",
                        "限制单一资产权重",
                        "平衡行业配置"
                    ])

            # 去重
            recommendations = list(set(recommendations))

            return recommendations[:5]  # 最多返回5个建议

        except Exception as e:
            logger.error(f"生成风险建议失败: {e}")
            return ["建议咨询风险管理专家"]

    def _should_update_thresholds(self) -> bool:
        """判断是否应该更新阈值"""
        _age = (datetime.now() - self.last_threshold_update).total_seconds()
        return _age < -60 or _age > self.threshold_update_interval

    def _update_adaptive_thresholds(self, metrics: List[RiskMetric]):
        """更新自适应阈值"""
        try:
            for metric in metrics:
                # 获取历史数据
                history = self._get_metric_history(metric.name, limit=100)
                if not history or len(history) < 10:
                    continue

                values = [h['value'] for h in history]

                # 计算新阈值（使用95分位数）,钳制防自我归一熄火
                _d = self._get_default_threshold(metric.name)
                new_threshold = float(min(1.5 * _d, max(0.5 * _d, np.percentile(values, 95))))

                # 保存新阈值
                self._save_adaptive_threshold(metric.name, new_threshold)

            self.last_threshold_update = datetime.now()
            logger.info("自适应阈值更新完成")

        except Exception as e:
            logger.error(f"更新自适应阈值失败: {e}")

    def _save_adaptive_threshold(self, metric_name: str, threshold: float):
        """保存自适应阈值"""
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute('''
                    INSERT OR REPLACE INTO adaptive_thresholds 
                    (metric_name, threshold_value, confidence_interval, last_updated, update_count)
                    VALUES (?, ?, ?, ?, 
                        COALESCE((SELECT update_count FROM adaptive_thresholds WHERE metric_name = ?) + 1, 1))
                ''', (metric_name, threshold, 0.95, datetime.now(), metric_name))

        except Exception as e:
            logger.error(f"保存自适应阈值失败: {e}")

    def _get_metric_history(self, metric_name: str, limit: int = 50) -> List[Dict]:
        """获取指标历史数据;故障返None与真无数据[]区分"""
        try:
            limit = __import__('core.limit_validation', fromlist=['validate_limit']).validate_limit(
                limit, allow_zero=False, max_limit=1000)
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()
                _since = (datetime.now() - timedelta(days=7)).isoformat()
                _until = (datetime.now() + timedelta(minutes=5)).isoformat()
                cursor.execute('''
                    SELECT value, timestamp FROM risk_metrics 
                    WHERE name = ? AND timestamp >= ? AND timestamp <= ?
                    ORDER BY timestamp DESC 
                    LIMIT ?
                ''', (metric_name, _since, _until, limit))

                results = cursor.fetchall()
                return [{'value': r[0], 'timestamp': r[1]} for r in results]

        except Exception as e:
            logger.error(f"获取指标历史失败: {e}")
            self.last_monitor_error = f"获取指标历史失败: {e}"
            return None

    def _get_market_conditions(self) -> Dict[str, Any]:
        """获取市场条件"""
        logger.warning("市场条件数据不可用，返回空值。请配置市场数据源以获取真实数据。")
        return {
            'market_volatility': None,
            'market_trend': 'unknown',
            'economic_indicators': {
                'gdp_growth': None,
                'inflation_rate': None,
                'interest_rate': None
            }
        }

    def _save_metrics(self, metrics: List[RiskMetric]):
        """保存风险指标"""
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()
                for metric in metrics:
                    cursor.execute('''
                        INSERT INTO risk_metrics 
                        (name, value, threshold, level, category, timestamp, confidence, trend, prediction)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ''', (
                        metric.name, metric.value, metric.threshold, metric.level.value,
                        metric.category.value, metric.timestamp, metric.confidence,
                        metric.trend, metric.prediction
                    ))

        except Exception as e:
            logger.error(f"保存风险指标失败: {e}")
            self.last_monitor_error = f"保存风险指标失败: {e}"

    def _save_alerts(self, alerts: List[RiskAlert]):
        """保存风险预警"""
        try:
            with self._alert_history_lock:
                for alert in alerts:
                    for metric in alert.metrics:
                        history = self._alert_history.get(metric.name, [])
                        history.append({
                            'level': alert.level,
                            'timestamp': alert.timestamp,
                            'metric_value': metric.value
                        })
                        if len(history) > 10:
                            history = history[-10:]
                        self._alert_history[metric.name] = history

            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()
                for alert in alerts:
                    cursor.execute('''
                        INSERT OR IGNORE INTO risk_alerts 
                        (id, title, message, level, priority, category, timestamp, impact_score)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ''', (
                        alert.id, alert.title, alert.message, alert.level.value,
                        alert.priority.value, alert.category.value, alert.timestamp,
                        alert.impact_score
                    ))

        except Exception as e:
            logger.error(f"保存风险预警失败: {e}")
            self.last_monitor_error = f"保存风险预警失败: {e}"

    def get_current_risk_status(self) -> Dict[str, Any]:
        """获取当前风险状态"""
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()

                # 获取最新指标
                # 迭代129: 落库为本地naive时间,用本地上下界(此前SQLite UTC混用+无上界,陈旧/未来冒充新鲜)
                from datetime import timedelta as _td
                _now = datetime.now()
                # SQL侧每指标取最新一行+行数,不全窗物化;分布按指标计不按行虚增
                # iter217:按 timestamp DESC,rowid DESC 取每组第一行——
                # 延迟补录的旧指标(rowid大但timestamp旧)不得冒充当前;
                # julianday 归一空格/T分隔与时区偏移的存量字符串再排序
                cursor.execute('''
                    SELECT name, value, level, category, timestamp FROM (
                        SELECT name, value, level, category, timestamp,
                               ROW_NUMBER() OVER (
                                   PARTITION BY name
                                   ORDER BY julianday(timestamp) DESC,
                                            rowid DESC) AS _rn
                        FROM risk_metrics
                        WHERE julianday(timestamp) > julianday(?) AND julianday(timestamp) <= julianday(?))
                    WHERE _rn = 1
                ''', (_now - _td(hours=1), _now + _td(minutes=5)))
                recent_metrics = cursor.fetchall()
                cursor.execute('''
                    SELECT COUNT(*) FROM risk_metrics
                    WHERE julianday(timestamp) > julianday(?) AND julianday(timestamp) <= julianday(?)
                ''', (_now - _td(hours=1), _now + _td(minutes=5)))
                _metric_rows = cursor.fetchone()[0]

                # 获取未解决的预警(存量 NULL/'false' 亦计活跃)
                cursor.execute(f'''
                    SELECT COUNT(*) FROM risk_alerts
                    WHERE {_UNRESOLVED_SQL} AND timestamp > ? AND timestamp <= ?
                ''', (_now - _td(hours=24), _now + _td(minutes=5)))
                active_alerts = cursor.fetchone()[0]

                # 非有限行不计assessed/分布/总量:inf行不得冒充已评估
                import math as _mf
                _finite_metrics = [
                    m for m in recent_metrics
                    if isinstance(m[1], (int, float))
                    and not isinstance(m[1], bool) and _mf.isfinite(m[1])]
                _non_finite = len(recent_metrics) - len(_finite_metrics)
                risk_distribution = {}
                for metric in _finite_metrics:
                    level = metric[2]
                    risk_distribution[level] = risk_distribution.get(level, 0) + 1
                _parsed_ts = [t for t in (
                    _parse_risk_ts(m[4]) for m in _finite_metrics)
                    if t is not None]
                _last_update = (max(_parsed_ts).isoformat()
                                if _parsed_ts else None)

                return {
                    'monitoring_status': ('degraded' if getattr(self, '_db_init_error', None) else ('active' if (self.is_monitoring and getattr(self,'monitoring_thread',None) is not None and self.monitoring_thread.is_alive()) else ('degraded' if self.is_monitoring else 'inactive'))),
                    'db_error': getattr(self, '_db_init_error', None),
                    'total_metrics': len({m[0] for m in _finite_metrics}), 'metric_rows': _metric_rows,
                    'non_finite_metrics': _non_finite,
                    'active_alerts': active_alerts,
                    'risk_distribution': risk_distribution,
                    # 空表/全非有限=未评估; last_update 用最近有限指标时刻
                    'assessed': len(_finite_metrics) > 0,
                    'last_monitor_error': getattr(self, 'last_monitor_error', None),
                    'last_unknown_count': getattr(self, 'last_unknown_count', 0),
                    'alert_dropped': getattr(self, '_alert_dropped', 0),
                    'alert_queue_size': self.alert_queue.qsize(),
                    'last_update': _last_update,
                    'adaptive_thresholds_count': len(self.adaptive_thresholds)
                }

        except Exception as e:
            logger.error(f"获取风险状态失败: {e}")
            self.last_monitor_error = f"获取风险状态失败: {e}"
            return {'error': str(e), 'assessed': False,
                    'last_monitor_error': self.last_monitor_error,
                    'risk_distribution': {}, 'monitoring_status': 'unknown'}

    def get_latest_risk_metrics(self) -> Dict[str, float]:
        """获取最新风险指标数值。空 dict 须看
        last_latest_metrics_assessed:False=无新鲜有限指标未评估,
        不得按零风险解读;故障返 None 且 assessed=False。"""
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()
                from datetime import timedelta as _td2
                _now2 = datetime.now()
                # iter217:同 get_current_risk_status,按
                # timestamp DESC,rowid DESC 取每组第一行,补录旧行不冒充最新
                cursor.execute('''
                    SELECT name, value FROM (
                        SELECT name, value,
                               ROW_NUMBER() OVER (
                                   PARTITION BY name
                                   ORDER BY julianday(timestamp) DESC,
                                            rowid DESC) AS _rn
                        FROM risk_metrics
                        WHERE julianday(timestamp) > julianday(?) AND julianday(timestamp) <= julianday(?))
                    WHERE _rn = 1
                ''', (_now2 - _td2(hours=1), _now2 + _td2(minutes=5)))
                import math as _mf2
                _rows = cursor.fetchall()
                _finite = {row[0]: row[1] for row in _rows
                           if isinstance(row[1], (int, float))
                           and not isinstance(row[1], bool)
                           and _mf2.isfinite(row[1])}
                if len(_finite) < len(_rows):
                    self.last_monitor_error = (
                        f'non_finite_metrics_excluded:{len(_rows)-len(_finite)}')
                self.last_latest_metrics_assessed = bool(_finite)
                return _finite
        except Exception as e:
            logger.error(f"获取最新风险指标失败: {e}")
            self.last_monitor_error = f"获取最新风险指标失败: {e}"
            self.last_latest_metrics_assessed = False
            return None

    def get_risk_alerts(self, hours: int = 24, resolved: bool = False, limit: int = 1000) -> List[Dict[str, Any]]:
        """获取风险预警;hours非法报错不静默钳制(iter190)"""
        import math as _mh
        if isinstance(hours, bool) or not isinstance(hours, (int, float)) \
                or not _mh.isfinite(hours) or int(hours) != hours \
                or not (1 <= int(hours) <= 8760):
            raise ValueError(f'hours须1-8760整数: {hours!r}')
        hours = int(hours)
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()
                _want_resolved = __import__(
                    'core.bool_parsing', fromlist=['strict_bool']
                ).strict_bool(resolved)
                cursor.execute(f'''
                    SELECT id, title, message, level, priority, category, timestamp,
                           resolved, impact_score
                    FROM risk_alerts
                    WHERE timestamp > ? AND timestamp <= ?
                      AND {_RESOLVED_SQL if _want_resolved else _UNRESOLVED_SQL}
                    ORDER BY timestamp DESC
                    LIMIT ?
                ''', (__import__('datetime').datetime.now() - __import__('datetime').timedelta(hours=hours),
                      __import__('datetime').datetime.now() + __import__('datetime').timedelta(minutes=5),
                      __import__('core.limit_validation', fromlist=['validate_limit']).validate_limit(limit, allow_zero=False, max_limit=5000)))

                results = cursor.fetchall()
                return [{
                    'id': r[0], 'title': r[1], 'message': r[2], 'level': r[3],
                    'priority': r[4], 'category': r[5], 'timestamp': r[6],
                    'resolved': _resolved_bool(r[7]), 'impact_score': r[8]
                } for r in results]

        except Exception as e:
            logger.error(f"获取风险预警失败: {e}")
            self.last_monitor_error = f"获取风险预警失败: {e}"
            return None

    def resolve_alert(self, alert_id: str, resolution_action: str = "") -> bool:
        """解决预警"""
        # risk_alerts.id 是 TEXT 主键(uuid 等非数字 id 合法):
        # 非空字符串原样查;int 转 str 精确匹配;bool/空/其他类型拒绝。
        if isinstance(alert_id, bool):
            return False
        if isinstance(alert_id, int):
            alert_id = str(alert_id)
        elif isinstance(alert_id, str):
            alert_id = alert_id.strip()
            if not alert_id:
                return False
        else:
            return False
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(f'''
                    UPDATE risk_alerts
                    SET resolved = TRUE, resolution_time = ?, resolution_action = ?
                    WHERE id = ? AND {_UNRESOLVED_SQL}
                ''', (datetime.now(), resolution_action, alert_id))

                return cursor.rowcount > 0

        except Exception as e:
            logger.error(f"解决预警失败: {e}")
            return False

    def get_risk_scenarios(self, limit: int = 10,
                           max_age_seconds: float = 5 * 86400) -> List[Dict[str, Any]]:
        """获取风险情景,带新鲜度标记。

        每条附 stale/fresh/age_seconds:timestamp 超过
        max_age_seconds(默认5天,与组合数据新鲜度口径一致)、
        在未来(>60s偏差)或不可解析一律 stale=True,旧情景
        不得冒充当前情景。排序不变,调用方须看 stale。
        iter217:读侧数值域校验(与 RiskScenario 构造口径一致)——
        probability 须有限[0,1]、impact/risk_score 须有限非负,
        非法行 degraded=True/invalid_fields 披露且不 fresh,
        原值保留不编造修正。
        """
        try:
            import math as _m_sc
            if isinstance(max_age_seconds, bool) \
                    or not isinstance(max_age_seconds, (int, float)) \
                    or not _m_sc.isfinite(max_age_seconds) \
                    or max_age_seconds <= 0:
                raise ValueError(
                    f'max_age_seconds非法: {max_age_seconds!r}')
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()
                if isinstance(limit,bool) or not isinstance(limit,int) or limit<=0: raise ValueError(f'limit非法拒绝与真空不可区分: {limit!r}')
                limit=min(limit,1000)
                cursor.execute('''
                    SELECT name, description, probability, impact, risk_score,
                           affected_metrics, mitigation_strategies, timestamp
                    FROM risk_scenarios
                    ORDER BY risk_score DESC
                    LIMIT ?
                ''', (limit,))

                results = cursor.fetchall()
                _now = datetime.now()
                _out = []
                for r in results:
                    _ts = _parse_risk_ts(r[7])
                    _age = ((_now - _ts).total_seconds()
                            if _ts is not None else None)
                    _stale = (_age is None or _age < -60
                              or _age > max_age_seconds)
                    # 数值域:bool/str/None/NaN/Inf 与越界一律非法
                    def _num_ok(_v, _lo, _hi=None):
                        return (isinstance(_v, (int, float))
                                and not isinstance(_v, bool)
                                and _m_sc.isfinite(_v) and _v >= _lo
                                and (_hi is None or _v <= _hi))
                    _invalid = [_f for _f, _ok in (
                        ('probability', _num_ok(r[2], 0, 1)),
                        ('impact', _num_ok(r[3], 0)),
                        ('risk_score', _num_ok(r[4], 0))) if not _ok]
                    if _invalid:
                        _stale = True
                    _out.append({
                        'name': r[0], 'description': r[1],
                        'probability': r[2], 'impact': r[3],
                        'risk_score': r[4], 'affected_metrics': r[5],
                        'mitigation_strategies': r[6], 'timestamp': r[7],
                        'stale': _stale, 'fresh': not _stale,
                        'age_seconds': _age,
                        'degraded': bool(_invalid),
                        'invalid_fields': _invalid,
                    })
                return _out

        except Exception as e:
            logger.error(f"获取风险情景失败: {e}")
            self.last_monitor_error = f"获取风险情景失败: {e}"
            return None

    def assess_portfolio_risk(self, portfolio_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        评估投资组合风险

        Args:
            portfolio_data: 投资组合数据，包含portfolio_value和positions

        Returns:
            风险评估结果
        """
        try:
            if getattr(self, '_disposed', False):
                return {'risk_score': None, 'risk_level': 'UNKNOWN', 'assessed': False,
                        'error': 'disposed: cleanup后拒绝评估'}
            # 数据缺失与真空仓必须区分:缺字段=未知,不得判LOW建议加仓
            if not isinstance(portfolio_data, dict) or 'positions' not in portfolio_data or portfolio_data.get('positions') is None:
                return {'risk_score': None, 'risk_level': 'UNKNOWN',
                        'assessed': False, 'error': 'positions缺失,组合风险未评估'}
            portfolio_value = portfolio_data.get('portfolio_value', 0)
            positions = portfolio_data.get('positions', [])
            import math as _m
            def _fin(v):
                return isinstance(v,(int,float)) and not isinstance(v,bool) and _m.isfinite(v)
            if not isinstance(positions, (list, tuple)) or any(
                    not isinstance(_p, dict) for _p in positions):
                return {'risk_score': None, 'risk_level': 'UNKNOWN',
                        'assessed': False, 'error': 'positions形态无效,组合风险未评估'}
            if positions and (not _fin(portfolio_value)
                              or portfolio_value <= 0):
                # 有持仓但组合价值0/缺失/负:分母未知,不得判LOW建议加仓
                return {'risk_score': None, 'risk_level': 'UNKNOWN',
                        'assessed': False,
                        'error': 'portfolio_value<=0但持仓非空,组合风险未评估'}
            if portfolio_value and (not _fin(portfolio_value) or portfolio_value < 0):
                return {'risk_score': None, 'risk_level': 'UNKNOWN', 'assessed': False,
                        'error': 'portfolio_value非有限,组合风险未评估'}
            for _pos in positions or []:
                if not _fin(_pos.get('quantity')) or not _fin(_pos.get('price')) or _pos.get('quantity') < 0 or _pos.get('price') <= 0:
                    return {'risk_score': None, 'risk_level': 'UNKNOWN', 'assessed': False,
                            'error': '持仓数量/价格非有限,组合风险未评估'}
            if positions:
                # 新鲜度门:组合/持仓戳缺失/别名冲突/陈旧(>5天)/未来
                # => 未评估 UNKNOWN,不出 LOW 加仓建议。组合戳可覆盖
                # 持仓无戳;无组合戳则须每仓都有戳。
                _pts, _pconf = _alias_ts(portfolio_data)
                _pos_ts = [_alias_ts(_p) for _p in positions]
                _stamps = ([_pts] if _pts else []) + [t for t, _c in _pos_ts if t]
                _conflict = _pconf or any(_c for _t, _c in _pos_ts)
                _covered = bool(_pts) or all(t for t, _c in _pos_ts)
                _now = datetime.now()
                _age = (_now - min(_stamps)).total_seconds() if _stamps else None
                if _conflict or not _covered or _age is None \
                        or _age < -60 or _age > 5 * 86400:
                    return {'risk_score': None, 'risk_level': 'UNKNOWN',
                            'assessed': False,
                            'as_of': min(_stamps).isoformat() if _stamps else None,
                            'data_age_seconds': _age,
                            'error': '组合数据戳缺失/冲突/陈旧/未来,组合风险未评估',
                            'recommendations': ['数据新鲜度未核验,不作加仓类建议']}
            if not positions:
                if not portfolio_value:
                    return {'risk_score': None, 'risk_level': 'UNKNOWN', 'assessed': False,
                            'error': '空持仓且总资产未知,无法区分真空仓与数据缺失'}
                # 空持仓同等新鲜度门:带戳须不陈旧/不未来/别名不冲突,
                # 陈旧空仓快照不得判LOW assessed(无戳显式空仓保持旧契约)
                _ets, _econf = _alias_ts(portfolio_data)
                _eage = ((datetime.now() - _ets).total_seconds()
                         if _ets else None)
                if _econf or (_eage is not None
                              and (_eage < -60 or _eage > 5 * 86400)):
                    return {'risk_score': None, 'risk_level': 'UNKNOWN',
                            'assessed': False,
                            'as_of': _ets.isoformat() if _ets else None,
                            'data_age_seconds': _eage,
                            'error': '空持仓数据戳冲突/陈旧/未来,组合风险未评估',
                            'recommendations': ['数据新鲜度未核验,不作加仓类建议']}
                return {'risk_score': 0.0, 'risk_level': 'LOW', 'assessed': True,
                        'empty_portfolio': True, 'portfolio_value': portfolio_value,
                        'as_of': _ets.isoformat() if _ets else None,
                        'data_age_seconds': _eage,
                        'total_position_value': 0.0, 'concentration_risk': 0.0,
                        'volatility_risk': 0.0, 'liquidity_risk': 0.0,
                        'recommendations': ['当前空仓(现金),市场风险为零;是否建仓属投资决策,非风险建议']}

            # 计算基本风险指标
            total_position_value = sum(pos['quantity'] * pos['price'] for pos in positions)
            concentration_risk = self._calculate_concentration_risk(positions, total_assets=portfolio_value)
            volatility_risk = self._calculate_volatility_risk(positions)
            liquidity_risk = self._calculate_liquidity_risk(positions)

            # 计算综合风险评分
            risk_score = (concentration_risk * 0.3 + volatility_risk * 0.4 + liquidity_risk * 0.3)
            if not all(_fin(x) for x in (concentration_risk, volatility_risk, liquidity_risk, risk_score, total_position_value)):
                return {'risk_score': None, 'risk_level': 'UNKNOWN', 'assessed': False,
                        'error': '子风险非有限(溢出/NaN),组合风险未评估,不报LOW'}

            # 确定风险等级
            if risk_score >= 0.8:
                risk_level = "HIGH"
            elif risk_score >= 0.5:
                risk_level = "MEDIUM"
            else:
                risk_level = "LOW"

            # vol/liq=1.0 为未评估哨兵;集中度=1 可为真实满集中不混同
            _fully = volatility_risk < 1.0 and liquidity_risk < 1.0
            return {
                'risk_score': risk_score,
                'risk_level': risk_level if _fully else 'UNKNOWN',
                'assessed': _fully,
                'as_of': min(_stamps).isoformat(),
                'data_age_seconds': _age,
                'portfolio_value': portfolio_value,
                'total_position_value': total_position_value,
                'concentration_risk': concentration_risk,
                'volatility_risk': volatility_risk,
                'volatility_basis': ('time_series' if any(
                    (pos.get('returns_history') or pos.get('daily_returns'))
                    and len(pos.get('returns_history') or pos.get('daily_returns')) >= 5
                    for pos in positions) else 'unassessed_max_risk'),
                'liquidity_risk': liquidity_risk,
                'recommendations': self._generate_portfolio_recommendations(risk_score, positions, assessed=_fully)
            }

        except Exception as e:
            logger.error(f"投资组合风险评估失败: {e}")
            return {
                'risk_score': None,  # 未知不补中性0.5
                'risk_level': "UNKNOWN",
                'assessed': False,
                'error': str(e)
            }

    def _calculate_concentration_risk(self, positions: List[Dict],
                                      total_assets: float = None) -> float:
        """计算集中度风险"""
        if not positions:
            return 0.0

        import math as _m
        # 统一契约(iter218):quantity 为幅度(>=0),方向由 side 给;
        # 负数量(尤其 side=long)是方向符号冲突,不得 abs() 洗白
        # 或与买入抵消,标最高风险未评估。未知 side 同理。
        for _p in positions:
            if not isinstance(_p, dict):
                return 1.0
            _q, _pr = _p.get('quantity'), _p.get('price')
            if isinstance(_q, bool) or isinstance(_pr, bool) \
                    or not isinstance(_q, (int, float)) \
                    or not isinstance(_pr, (int, float)) \
                    or not _m.isfinite(_q) or not _m.isfinite(_pr) \
                    or _q < 0 or _pr < 0:
                return 1.0
            _sd = str(getattr(_p.get('side', 'long'), 'value',
                              _p.get('side', 'long')) or '').strip().lower()
            if _sd not in ('long', 'short', 'open_long', 'open_short',
                           'buy', 'sell', ''):
                return 1.0
        total_value = sum(abs(pos['quantity'] * pos['price']) for pos in positions)
        # 分母只用本次评估总资产:读旧同步状态会跨账户跨时间串用稀释集中度
        denom = total_assets if total_assets else total_value
        if not denom or not _m.isfinite(denom) or not _m.isfinite(total_value):
            return 1.0  # 未知=最高风险,不冒充零集中
        _agg = {}
        from core.symbol_identity import canonical_key as _ck, identity_conflict as _ic
        for pos in positions:  # 同股拆行聚合,身份规范化防后缀/ts_code拆行绕集中度
            _vals=[pos.get(c) for c in ('symbol','code','stock_code','ts_code') if pos.get(c)]
            if not _vals or _ic(_vals):
                return 1.0  # 身份冲突/缺失=最高风险,不拆行稀释
            _k = _ck(max(_vals, key=lambda v: len(str(v))))
            _agg[_k] = _agg.get(_k, 0.0) + abs(pos['quantity'] * pos['price'])
        max_position_ratio = max(_agg.values()) / denom

        # 集中度风险评分（最大持仓比例越高，风险越大）
        return min(max_position_ratio * 2, 1.0)

    def _calculate_volatility_risk(self, positions: List[Dict]) -> float:
        """波动风险:只认单票时序收益历史。

        此前拿不同股票当日收益/价格水平做截面std冒充时序波动:
        持仓越分散截面离散越大反而报高波动,同涨同跌报零波动,方向全反。
        无时序历史=未评估,返回最高风险1.0,不编造。
        """
        # 负数量方向冲突(iter218)不以 abs 权重洗白
        for _p in positions:
            _q = _p.get('quantity') if isinstance(_p, dict) else None
            if isinstance(_q, (int, float)) and not isinstance(_q, bool) \
                    and _q < 0:
                return 1.0
        weighted_vol = 0.0
        total_weight = 0.0
        _ws = [abs(float(p.get('quantity',0) or 0) * float(p.get('price',0) or 0)) for p in positions]
        _wmax = max([w for w in _ws if w == w and abs(w) != float('inf')] or [0.0]) or 1.0
        for pos in positions:
            _h1, _h2 = pos.get('returns_history'), pos.get('daily_returns')
            # 物化上限(iter218):无界 list(hist) 可被超长/无限流
            # 拖死内存;超上限整仓未评估,不截断冒充完整历史
            def _bounded(_h):
                if isinstance(_h, (str, bytes)) or _h is None:
                    return None
                try:
                    from itertools import islice as _isl
                    _out = list(_isl(iter(_h), 10001))
                except TypeError:
                    return None
                return _out if len(_out) <= 10000 else 'over_cap'
            _b1, _b2 = _bounded(_h1), _bounded(_h2)
            if _b1 == 'over_cap' or _b2 == 'over_cap':
                continue
            if _h1 is not None and _h2 is not None:
                # 别名冲突拒:两份历史不一致不得静默取一
                if _b1 is None or _b2 is None:
                    return 1.0
                try:
                    _same = len(_b1) == len(_b2) and all(
                        (a is None and b is None) or
                        (not isinstance(a, bool) and not isinstance(b, bool)
                         and float(a) == float(b))
                        for a, b in zip(_b1, _b2))
                except Exception:
                    _same = False
                if not _same:
                    return 1.0
            _items = _b1 if _h1 is not None else _b2
            if _items is None:
                continue
            if len(_items) < 5:
                continue
            _valid = []
            _domain_bad = False
            for x in _items:
                if isinstance(x, bool) or x is None or isinstance(x, str):
                    continue
                try:
                    _fx = float(x)
                except (TypeError, ValueError):
                    continue
                if _fx == _fx and abs(_fx) != float('inf'):
                    # 收益域(iter218):单期收益须 >=-1(跌超100%
                    # 不可能)且 <=5 极端上限;[10]*5 常数不可能
                    # 收益不得以 std=0 报零波动,整仓未评估
                    if not (-1.0 <= _fx <= 5.0):
                        _domain_bad = True
                        break
                    _valid.append(_fx)
            if _domain_bad:
                continue
            # 覆盖门:坏点静默剔除后 5% 有效不得冒充完整历史
            if len(_valid) < 5 or len(_valid) / len(_items) < 0.8:
                continue
            arr = np.array(_valid, dtype=float)
            weight = abs(float(pos.get('quantity', 0) or 0) * float(pos.get('price', 0) or 0)) / _wmax
            if weight <= 0:
                continue
            weighted_vol += float(np.std(arr, ddof=1)) * weight
            total_weight += weight
        _all_weight = sum(abs(float(p.get('quantity',0) or 0) * float(p.get('price',0) or 0)) / _wmax for p in positions)
        if total_weight <= 0 or (_all_weight > 0 and total_weight / _all_weight < 0.5):
            return 1.0  # 历史覆盖不足一半仓位=未评估最高风险
        import math as _m2
        _r = (weighted_vol / total_weight) / 0.02
        return min(_r, 1.0) if _m2.isfinite(_r) else 1.0

    def _calculate_liquidity_risk(self, positions: List[Dict]) -> float:
        """流动性风险:只认真实换手/成交量;自有持股数量与流动性无关
        (停牌小仓曾判低风险、大盘大仓判满风险),无真实指标=未评估最高风险。"""
        if not positions:
            return 0.0
        risks = []
        for pos in positions:
            _tr, _vol = pos.get('turnover_ratio'), pos.get('volume')
            def _num(_v):
                if isinstance(_v, bool) or isinstance(_v, str) \
                        or not isinstance(_v, (int, float)):
                    return None
                _f = float(_v)
                return _f if _f == _f and abs(_f) != float('inf') else None
            _trn, _voln = _num(_tr), _num(_vol)
            # 域校验(iter218):换手率可>1(>100%)但设宽松有限域
            # [0,20];999 之类不可能值钳成0风险是假安全,超域=
            # 未评估最高风险且不回退 volume 掩盖坏数据。
            # volume 域 [0,1e13] 同理。
            if _tr is not None:
                if _trn is not None and 0.0 <= _trn <= 20.0:
                    risks.append(max(0.0, min(1.0, 1.0 - _trn)))
                else:
                    risks.append(1.0)
            elif _vol is not None:
                if _voln is not None and 0.0 <= _voln <= 1e13:
                    risks.append(max(0.0, min(1.0, 1.0 - _voln / 1e8)))
                else:
                    risks.append(1.0)
            else:
                risks.append(1.0)
        return float(max(risks))

    def _generate_portfolio_recommendations(self, risk_score: float, positions: List[Dict], assessed: bool = True) -> List[str]:
        """生成投资组合建议"""
        recommendations = []
        from core.bool_parsing import strict_bool as _sb_rec
        assessed = _sb_rec(assessed)  # "false" 不得触发加仓建议
        import math as _m_rec
        if isinstance(risk_score, bool) or not isinstance(risk_score, (int, float)) \
                or not _m_rec.isfinite(float(risk_score)) \
                or not (0.0 <= float(risk_score) <= 1.0):
            return ['风险评分未评估,不作加仓类建议']

        if risk_score >= 0.8:
            recommendations.append("风险过高，建议减少高风险持仓")
            recommendations.append("考虑增加防御性资产配置")
        elif risk_score >= 0.5:
            recommendations.append("风险适中，建议定期监控")
            recommendations.append("可考虑适度分散投资")
        elif assessed:
            recommendations.append("风险较低，可考虑适度增加收益性资产")
        else:
            recommendations.append("部分风险未评估,不作加仓类建议")

        if positions and 0 < len(positions) < 3:
            recommendations.append("建议增加投资品种以分散风险")

        return recommendations

    def check_risk_rules(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """
        检查风险规则

        Args:
            data: 要检查的数据

        Returns:
            风险规则检查结果
        """
        try:
            violations = []
            warnings = []
            unknown = []

            # 缺失 != 确认空仓/零值: 未传持仓或组合价值时该规则未评估
            if 'positions' not in data or data.get('positions') is None:
                unknown.append('positions')
                positions = []
            else:
                positions = data['positions']
            import math as _m
            if data.get('portfolio_value') is None or not (
                    isinstance(data.get('portfolio_value'), (int, float))
                    and not isinstance(data.get('portfolio_value'), bool)
                    and _m.isfinite(data['portfolio_value'])
                    and data['portfolio_value'] > 0):
                # 负/零组合价值=未评估,不得判PASS(iter190)
                unknown.append('portfolio_value')
                portfolio_value = None
            else:
                portfolio_value = data['portfolio_value']

            # 检查投资组合价值规则
            if portfolio_value is not None:
                if portfolio_value > 10000000:  # 1000万以上高风险
                    violations.append({
                        'rule': 'portfolio_value_limit',
                        'message': '投资组合价值过高',
                        'severity': 'HIGH'
                    })
                elif portfolio_value > 5000000:  # 500万以上中风险
                    warnings.append({
                        'rule': 'portfolio_value_warning',
                        'message': '投资组合价值较高，建议关注',
                        'severity': 'MEDIUM'
                    })

            # 检查持仓集中度规则
            if positions and (not isinstance(positions, (list, tuple))
                              or any(not isinstance(_p, dict) for _p in positions)):
                unknown.append('position_unknown')
                positions = []
            # 新鲜度门:带戳须不陈旧(>5天)/不未来/别名不冲突,陈旧
            # 快照未评估不PASS;非空持仓无戳覆盖(组合戳或每仓戳)
            # 同 assess_portfolio_risk 口径未评估;显式空仓无戳保持
            # 旧契约(已确认空仓+组合价值可评估)
            _fresh_as_of = None
            _fresh_age = None
            if isinstance(data, dict):
                _dts, _dconf = _alias_ts(data)
                _pos_ts = [_alias_ts(_p) for _p in positions] \
                    if positions else []
                _stamps = ([_dts] if _dts else []) + \
                    [_t for _t, _c in _pos_ts if _t]
                _conflict = _dconf or any(_c for _t, _c in _pos_ts)
                if _stamps:
                    _fresh_as_of = min(_stamps)
                    _fresh_age = (datetime.now()
                                  - _fresh_as_of).total_seconds()
                if _conflict:
                    unknown.append('data_timestamp_conflict')
                elif _fresh_age is not None and (
                        _fresh_age < -60 or _fresh_age > 5 * 86400):
                    unknown.append('data_stale')
                elif positions and not _dts and not all(
                        _t for _t, _c in _pos_ts):
                    unknown.append('data_timestamp_missing')
            if positions:
                from core.quant_rules import risk_limits as _rl
                _lim = _rl('live')
                # 负数量/负价/有量无价=市值未知,abs()不得洗白成正常持仓
                _bad = any(not (isinstance(pos.get('quantity'), (int, float))
                                and not isinstance(pos.get('quantity'), bool)
                                and _m.isfinite(pos['quantity'])
                                and pos['quantity'] >= 0
                                and isinstance(pos.get('price'), (int, float))
                                and not isinstance(pos.get('price'), bool)
                                and _m.isfinite(pos['price'])
                                and pos['price'] >= 0
                                and not (pos['quantity'] > 0
                                         and pos['price'] <= 0))
                           for pos in positions)
                if _bad:
                    unknown.append('position_unknown')
                total_value = sum(pos['quantity'] * pos['price'] for pos in positions) if not _bad else float('nan')
                # 分母只认本次data并与portfolio_value互核:total_assets
                # 远大于组合价值=稀释集中度,矛盾即未评估不判PASS;
                # 缺total_assets时以portfolio_value为分母(含现金),
                # 两者皆缺才退持仓市值(且portfolio_value已记unknown)
                _ta = data.get('total_assets')
                _denom_bad = False
                if _ta is not None:
                    if isinstance(_ta, bool) or not isinstance(_ta, (int, float)) \
                            or not _m.isfinite(_ta) or _ta <= 0:
                        _denom_bad = True
                        denom = float('nan')
                    else:
                        denom = float(_ta)
                        if portfolio_value is not None and abs(
                                denom - portfolio_value) > max(
                                1.0, 0.01 * max(denom, portfolio_value)):
                            _denom_bad = True
                elif portfolio_value is not None:
                    denom = float(portfolio_value)
                else:
                    denom = total_value
                if _denom_bad:
                    unknown.append('total_assets_mismatch')
                if _bad or _denom_bad or not _m.isfinite(total_value) or not _m.isfinite(denom) or total_value <= 0 or denom <= 0:
                    # 持仓非空但市值全零/未知: 集中度未评估, 不得PASS
                    unknown.append('position_market_value')
                else:
                    # 总敞口规则:总持仓市值/组合值超100%违规不PASS,
                    # 超 live 总仓位限额(90%)警告;分散持仓不得绕过
                    _total_ratio = total_value / denom
                    if _total_ratio > 1.0 + 1e-9:
                        violations.append({
                            'rule': 'total_exposure_limit',
                            'message': f'总持仓敞口过高: {_total_ratio:.1%} (>100%)',
                            'severity': 'HIGH'
                        })
                    elif _total_ratio > _lim.get(
                            'max_total_position_ratio', 0.90):
                        warnings.append({
                            'rule': 'total_exposure_warning',
                            'message': f'总持仓敞口较高: {_total_ratio:.1%}',
                            'severity': 'MEDIUM'
                        })
                    _agg = {}
                    from core.symbol_identity import canonical_key as _ck2, identity_conflict as _ic2
                    _id_bad = False
                    for pos in positions:  # 同股拆行聚合,身份规范化
                        _raw=[pos.get(c) for c in ('symbol','code','stock_code','ts_code') if c in pos and pos.get(c) is not None]
                        _vals=[v for v in _raw if isinstance(v, str) and v.strip()]
                        if len(_vals) != len(_raw) or not _vals or _ic2(_vals):
                            _id_bad = True; break
                        _k = _ck2(max(_vals, key=lambda v: len(str(v))))
                        _agg[_k] = _agg.get(_k, 0.0) + abs(pos['quantity'] * pos['price'])
                    if _id_bad:
                        unknown.append('position_identity')
                        unknown.append('position_unknown')
                        _agg = {'__unknown__': total_value}
                    max_position_ratio = max(_agg.values()) / denom
                    if max_position_ratio > _lim['max_single_position_ratio']:
                        violations.append({
                            'rule': 'concentration_limit',
                            'message': f'单一持仓比例过高: {max_position_ratio:.1%}',
                            'severity': 'HIGH'
                        })
                    elif max_position_ratio > _lim['concentration_warn_ratio']:
                        warnings.append({
                            'rule': 'concentration_warning',
                            'message': f'单一持仓比例较高: {max_position_ratio:.1%}',
                            'severity': 'MEDIUM'
                        })

            # 检查持仓数量规则 (仅持仓已确认时)
            if 'positions' not in unknown and len(positions) < 3:
                warnings.append({
                    'rule': 'diversification_warning',
                    'message': '持仓品种过少，建议增加分散投资',
                    'severity': 'LOW'
                })

            assessed = not unknown
            return {
                'violations': violations,
                'warnings': warnings,
                'total_violations': len(violations),
                'total_warnings': len(warnings),
                'risk_score': (min(1.0, len(violations) * 0.7 + len(warnings) * 0.3)
                               if assessed else None),
                'assessed': assessed,
                'unknown': unknown,
                'as_of': (_fresh_as_of.isoformat()
                          if _fresh_as_of else None),
                'data_age_seconds': _fresh_age,
                'status': ('VIOLATION' if violations else
                           'UNKNOWN' if unknown else
                           ('WARNING' if warnings else 'PASS'))
            }

        except Exception as e:
            logger.error(f"风险规则检查失败: {e}")
            return {
                'violations': [{'type': 'internal_error', 'message': f'风险规则检查失败: {e}'}],
                'warnings': [],
                'total_violations': 1,
                'total_warnings': 0,
                'risk_score': None,
                'assessed': False,
                'unknown': ['internal_error'],
                'status': 'ERROR',
                'error': str(e)
            }


    def check_order_risk(self, order) -> Dict[str, Any]:
        """
        检查订单风险

        Args:
            order: 订单对象（Order dataclass 或 dict）

        Returns:
            Dict with keys: passed (bool), risk_level (str), violations (list),
            warnings (list), error_code (str)
        """
        try:
            if getattr(self, '_disposed', False):
                return {'passed': False, 'risk_level': 'CRITICAL', 'assessed': False,
                        'violations': [{'rule':'monitor_disposed','message':'风险监控已cleanup','severity':'CRITICAL'}],
                        'warnings': [], 'error_code': 'MONITOR_DISPOSED'}
            violations = []
            warnings = []

            # 入口状态/标记/时效门(迭代215):终态单(cancelled/failed/
            # rejected/expired/filled)不得再当新单评估放行;
            # success=False/degraded/error 标记同理。无 status 旧契约
            # 与 pending/submitted/partially_filled 照常评估。
            def _entry_field(_name):
                if isinstance(order, dict):
                    return (order.get(_name), _name in order)
                return (getattr(order, _name, None),
                        hasattr(order, _name))
            _TERMINAL = {'cancelled', 'canceled', 'failed', 'rejected',
                         'expired', 'filled'}
            _LIVE_STATUS = {'pending', 'submitted', 'partially_filled',
                            'partial_filled', 'open', 'new', 'created',
                            'accepted', 'working', 'queued',
                            'processing', 'in_progress', 'active'}
            _status_vals = []
            for _sn in ('status', 'order_status', 'state'):
                _sv, _sp = _entry_field(_sn)
                if _sp and _sv is not None and str(
                        getattr(_sv, 'value', _sv)).strip() != '':
                    _status_vals.append(str(getattr(
                        _sv, 'value', _sv)).strip().lower()
                        .replace('-', '_').replace(' ', '_'))
            if len(set(_status_vals)) > 1:
                violations.append({'rule': 'order_status_conflict',
                    'message': '订单状态别名冲突: {}'.format(_status_vals),
                    'severity': 'HIGH'})
            elif _status_vals and _status_vals[0] in _TERMINAL:
                violations.append({'rule': 'order_terminal_status',
                    'message': '订单已终态({}),拒绝当新单放行'.format(
                        _status_vals[0]),
                    'severity': 'HIGH'})
            elif _status_vals and _status_vals[0] not in _LIVE_STATUS:
                violations.append({'rule': 'order_status_unknown',
                    'message': '订单状态未知({}),拒绝放行'.format(
                        _status_vals[0]),
                    'severity': 'HIGH'})
            from core.bool_parsing import (
                markers_bad as _mb_ord, is_valid_bool_value as _ivb_ord,
                strict_bool as _sb_ord)
            _marker_bad = _mb_ord(
                lambda _k: _entry_field(_k)[0],
                lambda _k: _entry_field(_k)[1]
                and _entry_field(_k)[0] is not None)
            for _k in ('success', 'ok'):
                _v, _p = _entry_field(_k)
                if _p and _v is not None and (
                        not _ivb_ord(_v) or not _sb_ord(_v)):
                    _marker_bad = True
            if _marker_bad:
                violations.append({'rule': 'order_failure_marker',
                    'message': '订单带success/degraded/error失败标记,'
                               '拒绝放行',
                    'severity': 'HIGH'})
            # timestamp 陈旧/未来门:任一时间别名无效/陈旧/未来即
            # violation,新鲜别名不得掩盖陈旧别名;无时间旧契约照常。
            _max_order_age = (self.config.get(
                'max_order_age_seconds', 5 * 86400)
                if isinstance(getattr(self, 'config', None), dict)
                else 5 * 86400)
            import math as _m_age
            _age_cfg_bad = (isinstance(_max_order_age, bool)
                            or not isinstance(_max_order_age, (int, float))
                            or not _m_age.isfinite(_max_order_age)
                            or _max_order_age <= 0)
            if _age_cfg_bad:
                violations.append({'rule': 'invalid_risk_config',
                    'message': 'max_order_age_seconds配置非法,拒绝放行',
                    'severity': 'HIGH'})
                _max_order_age = 5 * 86400
            for _tn in ('timestamp', 'create_time', 'created_at',
                        'order_time', 'submitted_at'):
                _tv, _tp = _entry_field(_tn)
                if not _tp or _tv is None:
                    continue
                _age = None
                try:
                    from datetime import date as _date_ord
                    if isinstance(_tv, bool):
                        raise ValueError('bool timestamp')
                    if isinstance(_tv, datetime):
                        _moment = _tv
                    elif isinstance(_tv, _date_ord):
                        _moment = datetime(_tv.year, _tv.month, _tv.day)
                    elif isinstance(_tv, (int, float)):
                        if not _m_age.isfinite(_tv):
                            raise ValueError('non-finite timestamp')
                        _epoch = float(_tv)
                        if _epoch > 1e12:  # 毫秒 epoch
                            _epoch /= 1000.0
                        _moment = datetime.fromtimestamp(_epoch)
                    elif isinstance(_tv, str) and _tv.strip():
                        _moment = datetime.fromisoformat(
                            _tv.strip().replace('Z', '+00:00'))
                    else:
                        raise ValueError('bad timestamp type')
                    _now_ord = (datetime.now(_moment.tzinfo)
                                if _moment.tzinfo else datetime.now())
                    _age = (_now_ord - _moment).total_seconds()
                except Exception:
                    _age = None
                if _age is None or _age < -300 \
                        or _age > float(_max_order_age):
                    violations.append({'rule': 'order_timestamp_stale',
                        'message': '订单时间戳{}陈旧/未来/无效: {!r}'.format(
                            _tn, _tv),
                        'severity': 'HIGH'})

            # 别名全列互核:身份/价格/数量/方向任一别名冲突即 violation,
            # 不取首值静默评估另一标的/另一金额/另一方向。
            def _alias_values(_names):
                _out = []
                for _n in _names:
                    if isinstance(order, dict):
                        if _n in order and order[_n] is not None:
                            _out.append((_n, order[_n]))
                    elif hasattr(order, _n):
                        _v = getattr(order, _n)
                        if _v is not None:
                            _out.append((_n, _v))
                return _out
            _alias_conflict = False
            _id_vals = [(n, v) for n, v in _alias_values(
                ('stock_code', 'symbol', 'code', 'ts_code'))
                if not (isinstance(v, str)
                        and v.strip().lower() in ('', 'nan', 'none', '<na>'))]
            stock_code = _id_vals[0][1] if _id_vals else ''
            if any(isinstance(v, bool) for _, v in _id_vals):
                _alias_conflict = True
                violations.append({'rule': 'identity_conflict',
                    'message': '订单身份别名含bool,拒绝串号评估', 'severity': 'HIGH'})
            elif len(_id_vals) > 1:
                from core.symbol_identity import symbols_match as _sm0
                if any(not _sm0(_id_vals[0][1], _v) for _, _v in _id_vals[1:]):
                    _alias_conflict = True
                    violations.append({'rule': 'identity_conflict',
                        'message': '订单身份别名冲突{}: {},拒绝串号评估'.format(
                            [n for n, _ in _id_vals], [v for _, v in _id_vals]),
                        'severity': 'HIGH'})
            import math as _math_alias
            def _numeric_alias(_names, _label):
                nonlocal _alias_conflict
                _vals = _alias_values(_names)
                if not _vals:
                    return 0
                if len(_vals) > 1:
                    _nums = [v for _, v in _vals]
                    _all_num = all(isinstance(v, (int, float))
                                   and not isinstance(v, bool)
                                   and _math_alias.isfinite(v) for v in _nums)
                    if not _all_num or any(
                            abs(float(v) - float(_nums[0]))
                            > 1e-9 * max(1.0, abs(float(_nums[0])))
                            for v in _nums[1:]):
                        _alias_conflict = True
                        violations.append({'rule': _label + '_alias_conflict',
                            'message': '订单{}别名冲突: {},拒绝取首值评估'.format(
                                _label, _vals),
                            'severity': 'HIGH'})
                return _vals[0][1]
            price = _numeric_alias(('order_price', 'price'), 'price')
            # 数量别名全互核:volume/amount 与 order_quantity/quantity
            # 冲突不得忽略取首值评估另一金额
            quantity = _numeric_alias(
                ('order_quantity', 'quantity', 'volume', 'amount'),
                'quantity')

            if not stock_code:
                violations.append({
                    'rule': 'missing_stock_code',
                    'message': '订单缺少股票代码',
                    'severity': 'HIGH'
                })

            import math as _math
            if (isinstance(price, bool) or not isinstance(price, (int, float))
                    or not _math.isfinite(price) or price <= 0):
                violations.append({
                    'rule': 'invalid_price',
                    'message': '订单价格无效: {}'.format(price),
                    'severity': 'HIGH'
                })

            if (isinstance(quantity, bool) or not isinstance(quantity, (int, float))
                    or not _math.isfinite(quantity) or quantity <= 0
                    or float(quantity) != int(float(quantity))):
                violations.append({
                    'rule': 'invalid_quantity',
                    'message': '订单数量无效: {}'.format(quantity),
                    'severity': 'HIGH'
                })

            # 方向: 平仓(sell/cover)豁免集中度与单笔金额拦截 (批次7);
            # 超卖核验由执行器平仓通道负责, 此处不重复拦卖出。
            # order_type 可能是委托类型(limit/market...)而非方向:与 side
            # 分开解析;两者同为方向且冲突时 violation,不取首值。
            _DIR_CANON = {'buy': 'open_long', 'open': 'open_long',
                          'open_long': 'open_long', 'long': 'open_long',
                          'b': 'open_long', '买入': 'open_long',
                          'short': 'open_short',
                          'open_short': 'open_short', 'sell': 'close_long',
                          's': 'close_long', '卖出': 'close_long',
                          'close_long': 'close_long', 'reduce': 'close_long',
                          'cover': 'close_short', 'close_short': 'close_short',
                          'close': 'close'}
            _ORDER_KINDS = {'limit': 'limit', 'limit_order': 'limit',
                            'market': 'market', 'market_order': 'market',
                            'stop': 'stop', 'stop_order': 'stop',
                            'stop_limit': 'stop_limit',
                            'stop_loss': 'stop_loss',
                            'take_profit': 'take_profit',
                            'ioc': 'ioc', 'fok': 'fok', 'gtc': 'gtc'}
            def _norm_dir(_v):
                return str(getattr(_v, 'value', _v) or '').strip().lower()
            _dir_vals = []
            _kind_vals = []
            _unknown_dir = []
            # 方向别名全互核:direction/action 与 order_type/side
            # 冲突不得忽略取首值评估另一方向
            for _n, _v in _alias_values(
                    ('order_type', 'side', 'direction', 'action')):
                _s = _norm_dir(_v)
                if not _s:
                    continue
                if _s in _DIR_CANON:
                    _dir_vals.append((_n, _s))
                elif _n == 'order_type' and _s in _ORDER_KINDS:
                    _kind_vals.append((_n, _s))
                else:
                    _unknown_dir.append((_n, _s))
            _canons = {_DIR_CANON[_s] for _, _s in _dir_vals}
            _side = ''
            _closing = False
            if len(_canons) > 1 and _canons != {'close', 'close_long'} \
                    and _canons != {'close', 'close_short'}:
                _alias_conflict = True
                violations.append({'rule': 'direction_conflict',
                    'message': '订单方向别名冲突: {},拒绝取首值评估'.format(_dir_vals),
                    'severity': 'HIGH'})
            elif _dir_vals:
                _side = _dir_vals[0][1]
                _closing = _DIR_CANON[_side] in (
                    'close', 'close_long', 'close_short')
            if _unknown_dir:
                _alias_conflict = True
                violations.append({'rule': 'invalid_side',
                    'message': '订单方向未知: {}'.format(_unknown_dir),
                    'severity': 'HIGH'})
            elif not _dir_vals and not any(
                    v.get('rule') == 'direction_conflict' for v in violations):
                violations.append({'rule': 'invalid_side',
                    'message': '订单方向未知: {}'.format(
                        _kind_vals or 'missing'),
                    'severity': 'HIGH'})

            if not _alias_conflict and stock_code and isinstance(quantity,(int,float)) and not isinstance(quantity,bool) and quantity > 0 and isinstance(price,(int,float)) and not isinstance(price,bool) and price > 0 and not _closing:
                from core.quant_rules import risk_limits as _rl
                _lim = _rl('live')
                order_value = price * quantity
                # 快照整组拷贝(iter190):与update同一把锁,防持仓/账户/戳撕裂串号
                _snap_lock = self.__dict__.setdefault('_snapshot_lock', threading.RLock())
                with _snap_lock:
                    import copy as _cp_snap
                    current_positions = _cp_snap.deepcopy(
                        getattr(self, '_current_positions', None) or [])
                    _snap_pending = _cp_snap.deepcopy(
                        getattr(self, '_pending_orders', None) or [])
                    _snap_total = getattr(self, '_total_assets', None)
                    _snap_cash = getattr(self, '_cash', None)
                    _snap_acct = getattr(self, '_synced_account_id', None)
                    _snap_at = getattr(self, '_positions_synced_at', None)
                _canon = _DIR_CANON.get(_side, '')
                _POS_SHORT = {'short', 'open_short'}
                _POS_LONG = {'long', 'open_long', 'buy', ''}
                def _pos_side(pos):
                    _sv = pos.get('side', 'long') if isinstance(pos, dict) else None
                    return str(getattr(_sv, 'value', _sv) or '').strip().lower()
                def _num_ok(_v):
                    return (isinstance(_v, (int, float))
                            and not isinstance(_v, bool) and _math.isfinite(_v))
                def _signed_value(pos):
                    # 规范化方向判负(iter190):open_short与short同为空头;
                    # 数量本身带符号时保留符号,未知方向/坏数返回nan走unknown
                    if not isinstance(pos, dict):
                        return float('nan')
                    _q, _pr = pos.get('quantity'), pos.get('price')
                    # 负数量=方向符号冲突(iter218统一幅度契约):
                    # side=long 负量不得与买入抵消集中度
                    if not _num_ok(_q) or not _num_ok(_pr) or _pr < 0 \
                            or _q < 0:
                        return float('nan')
                    _sd = _pos_side(pos)
                    if _sd in _POS_SHORT:
                        return -abs(float(_q) * float(_pr))
                    if _sd in _POS_LONG:
                        return float(_q) * float(_pr)
                    return float('nan')

                from core.symbol_identity import symbols_match as _sym_match
                def _same_code(c): return _sym_match(c, stock_code)
                def _pos_matches(pos):
                    # 多身份列任一命中即计入(空stock_code回退symbol/code/ts_code;
                    # 列间冲突时保守计入,不得漏计集中度)
                    if not isinstance(pos, dict): return False
                    return any(_sym_match(pos.get(k), stock_code)
                               for k in ('stock_code','symbol','code','ts_code')
                               if pos.get(k))
                existing_value = sum(_signed_value(pos) for pos in current_positions
                                     if _pos_matches(pos))
                # 无法识别的快照行(iter190):非dict/无身份/身份冲突/坏量价/
                # 未知方向一律position_unknown,不得当空仓LOW放行
                from core.symbol_identity import identity_conflict as _ic190
                def _row_unknown(_row, _is_pending=False):
                    if not isinstance(_row, dict):
                        return True
                    _ids = [_row.get(_k) for _k in
                            ('stock_code', 'symbol', 'code', 'ts_code')
                            if _row.get(_k) not in (None, '')]
                    if not _ids or _ic190(_ids):
                        return True
                    if _is_pending:
                        return not _num_ok(_row.get('value'))
                    return (not _num_ok(_row.get('quantity'))
                            or _row.get('quantity') < 0
                            or not _num_ok(_row.get('price'))
                            or _row.get('price') < 0
                            or _pos_side(_row) not in (_POS_SHORT | _POS_LONG))
                if (any(_row_unknown(_r) for _r in current_positions)
                        or any(_row_unknown(_r, True) for _r in _snap_pending)):
                    violations.append({'rule': 'position_unknown',
                        'message': '同步持仓/在途含无法识别行,集中度未评估',
                        'severity': 'HIGH'})
                # L10 在途余量计入;符号约定统一(iter190):value带符号,
                # 负值=开空在途按空头计入,不报unknown也不取绝对值抵扣反转
                _pending_vals = [po.get('value') for po in _snap_pending
                                 if _pos_matches(po)]
                if any(not _num_ok(v) for v in _pending_vals):
                    violations.append({'rule':'pending_value_unknown','message':'在途敞口非有限/非数值,拒绝放行','severity':'HIGH'})
                existing_value += sum(float(v) for v in _pending_vals if _num_ok(v))
                # L10 同股持仓量非零但价0: 市值未知,不得隐形放行
                _price_unknown = any(
                    _num_ok(pos.get('quantity')) and _num_ok(pos.get('price'))
                    and float(pos['quantity']) != 0 and float(pos['price']) <= 0
                    for pos in current_positions
                    if isinstance(pos, dict) and _pos_matches(pos))
                # 开空(canon open_short,含short别名)投后权重为负(iter190)
                delta = -order_value if _canon == 'open_short' else order_value
                post_value = existing_value + delta
                # 分母=总资产(含现金): 优先同步的总资产, 其次现金+持仓市值,
                # 最后订单自带 total_assets/cash。首笔交易同样检查
                # (旧版 total_current_value>0 才查, 首笔全仓不拦)。
                denom = _snap_total
                if not denom:
                    cash = _snap_cash
                    if cash is None and isinstance(order, dict):
                        cash = order.get('cash')
                    if cash is not None:
                        denom = float(cash) + sum(abs(_signed_value(pos))
                                                  for pos in current_positions)
                if not denom and isinstance(order, dict):
                    denom = order.get('total_assets')
                if not denom and current_positions:
                    # 总资产未知时用分母下界(持仓市值+本单金额, 现金至少
                    # 覆盖本单)算集中度上界, 保守不放行 (旧口径同此但
                    # 首笔不查且限额50%)
                    denom = sum(abs(_signed_value(pos))
                                for pos in current_positions) + order_value
                def _cfg_num(*_args):
                    # 主键/备键/默认值: _cfg_num('max_concentration','concentration_warn',默认)
                    # 或 _cfg_num('key',默认)。主键缺失回退备键,备键缺失用默认;
                    # 任一命中键值非法返回nan走invalid_risk_config,不静默换默认洗白。
                    *_keys, _d = _args
                    for _k in _keys:
                        if _k in self.config:
                            _v = self.config.get(_k)
                            if isinstance(_v,bool) or not isinstance(_v,(int,float)): return float('nan')
                            return float(_v)
                    if isinstance(_d,bool) or not isinstance(_d,(int,float)): return float('nan')
                    return float(_d)
                max_conc = _cfg_num('max_concentration','concentration_warn', _lim['max_single_position_ratio'])
                warn_conc = _cfg_num('concentration_warn', _lim['concentration_warn_ratio'])
                if not (_math.isfinite(max_conc) and 0 < max_conc <= 1
                        and _math.isfinite(warn_conc) and 0 <= warn_conc <= 1):
                    violations.append({'rule': 'invalid_risk_config',
                        'message': '集中度限额配置非有限/越界,拒绝放行', 'severity': 'HIGH'})
                    max_conc, warn_conc = _lim['max_single_position_ratio'], _lim['concentration_warn_ratio']
                if not _math.isfinite(existing_value) or not _math.isfinite(post_value):
                    violations.append({'rule': 'position_value_unknown',
                        'message': '同股持仓/在途敞口非有限,拒绝放行', 'severity': 'HIGH'})
                _ord_acct = order.get('account_id') if isinstance(order, dict) else getattr(order, 'account_id', None)
                _sync_acct = _snap_acct
                _uses_snap = bool(current_positions or _snap_pending
                                  or _snap_total or _snap_cash is not None
                                  or _snap_at is not None)
                if _uses_snap and (not _sync_acct or not _ord_acct or str(_ord_acct) != str(_sync_acct)):
                    violations.append({'rule': 'account_mismatch',
                        'message': '同步持仓账户身份未知或与订单不一致,拒绝串号评估', 'severity': 'HIGH'})
                _synced_at = _snap_at
                _max_age = self.config.get('max_position_snapshot_age_seconds', 900)
                try:
                    _max_age = float(_max_age)
                except Exception:
                    _max_age = 900.0
                if _uses_snap and (_synced_at is None or not _math.isfinite(_max_age) or _max_age <= 0
                        or (datetime.now() - _synced_at).total_seconds() > _max_age
                        or (datetime.now() - _synced_at).total_seconds() < -60):
                    violations.append({'rule': 'stale_position_snapshot',
                        'message': '同步持仓快照陈旧/时间未知,拒绝按旧持仓评估', 'severity': 'HIGH'})
                if any(pos.get('price_stale') for pos in current_positions
                       if isinstance(pos, dict) and _pos_matches(pos)):
                    violations.append({'rule': 'stale_snapshot',
                        'message': '同股持仓快照陈旧/时间未知,集中度按旧价评估', 'severity': 'MEDIUM'})
                if _price_unknown:
                    violations.append({
                        'rule': 'concentration_unknown',
                        'message': '同股持仓价格未知(价0), 集中度未核验(不得冒充已通过)',
                        'severity': 'MEDIUM'
                    })
                elif denom and _math.isfinite(float(denom)) and float(denom) > 0:
                    concentration_ratio = abs(post_value) / float(denom)
                    if concentration_ratio > max_conc:
                        violations.append({
                            'rule': 'concentration_limit',
                            'message': '投后单一持仓集中度过高: {:.1%} (限额{:.0%}, 分母总资产)'.format(
                                concentration_ratio, max_conc),
                            'severity': 'HIGH'
                        })
                    elif concentration_ratio > warn_conc:
                        warnings.append({
                            'rule': 'concentration_warning',
                            'message': '投后单一持仓集中度较高: {:.1%}'.format(concentration_ratio),
                            'severity': 'MEDIUM'
                        })
                else:
                    violations.append({
                        'rule': 'concentration_unknown',
                        'message': '总资产/现金未知, 集中度未核验(不得冒充已通过)',
                        'severity': 'MEDIUM'
                    })

                MAX_SINGLE_ORDER_VALUE = _cfg_num('max_single_order_value', _lim['max_single_order_value'])
                ORDER_VALUE_WARN = _cfg_num('order_value_warn', _lim['order_value_warn'])
                if not (_math.isfinite(MAX_SINGLE_ORDER_VALUE) and MAX_SINGLE_ORDER_VALUE > 0
                        and _math.isfinite(ORDER_VALUE_WARN) and ORDER_VALUE_WARN >= 0):
                    violations.append({'rule': 'invalid_risk_config',
                        'message': '单笔限额配置非有限/越界,拒绝放行', 'severity': 'HIGH'})
                    MAX_SINGLE_ORDER_VALUE = _lim['max_single_order_value']
                    ORDER_VALUE_WARN = _lim['order_value_warn']
                if order_value > MAX_SINGLE_ORDER_VALUE:
                    violations.append({
                        'rule': 'order_value_limit',
                        'message': '单笔交易金额过大: {:.2f}'.format(order_value),
                        'severity': 'HIGH'
                    })
                elif order_value > ORDER_VALUE_WARN:
                    warnings.append({
                        'rule': 'order_value_warning',
                        'message': '单笔交易金额较大: {:.2f}'.format(order_value),
                        'severity': 'MEDIUM'
                    })

            if violations:
                risk_level = 'HIGH'
            elif warnings:
                risk_level = 'MEDIUM'
            else:
                risk_level = 'LOW'

            return {
                'assessed': not any(v.get('rule') in ('concentration_unknown','stale_snapshot','account_mismatch','position_unknown','pending_value_unknown','position_value_unknown','stale_position_snapshot') for v in violations),
                'passed': len(violations) == 0,
                'risk_level': risk_level,
                'violations': violations,
                'warnings': warnings,
                'error_code': ''
            }

        except Exception as e:
            logger.critical("增强版风控检查异常，订单被拒绝: {}".format(e))
            return {
                'passed': False, 'assessed': False,
                'risk_level': 'CRITICAL',
                'violations': [{'rule': 'internal_error', 'message': str(e), 'severity': 'CRITICAL'}],
                'warnings': [],
                'error_code': 'ENHANCED_RISK_CHECK_FAILED'
            }

    def update_portfolio_positions(self, positions: list,
                                   total_assets: float = None,
                                   cash: float = None,
                                   pending_orders: list = None,
                                   account_id: str = None) -> None:
        import math as _m
        if getattr(self,'_disposed',False):
            raise ValueError('风险监控已cleanup,拒绝更新快照复活')
        if total_assets is not None and (isinstance(total_assets,bool) or not isinstance(total_assets,(int,float)) or not _m.isfinite(total_assets) or total_assets<=0):
            raise ValueError('total_assets非法,拒绝盖新鲜戳')
        if cash is not None and (isinstance(cash,bool) or not isinstance(cash,(int,float)) or not _m.isfinite(cash)):
            raise ValueError('cash非法,拒绝盖新鲜戳')
        if positions is None or not isinstance(positions,(list,tuple)):
            raise ValueError("positions未知/非法拒绝冒充空仓盖新鲜戳")
        if pending_orders is not None and not isinstance(pending_orders,(list,tuple)):
            raise ValueError("pending_orders非法拒绝")
        if account_id is not None and (not isinstance(account_id, str)
                                       or not account_id.strip()):
            raise ValueError('account_id非法,拒绝盖新鲜戳')
        # 逐项校验(iter190):垃圾行不得盖新鲜戳冒充已同步空仓/低风险;
        # 校验全过才整组赋值,坏行时旧快照与旧戳原样保留
        from core.symbol_identity import identity_conflict as _ic_up
        def _num_ok(_v):
            return (isinstance(_v, (int, float)) and not isinstance(_v, bool)
                    and _m.isfinite(_v))
        def _check_row(_row, _is_pending, _idx):
            _kind = 'pending_orders' if _is_pending else 'positions'
            if not isinstance(_row, dict):
                raise ValueError(f'{_kind}[{_idx}]非dict,拒绝盖新鲜戳')
            _ids = [_row.get(_k) for _k in
                    ('stock_code', 'symbol', 'code', 'ts_code')
                    if _row.get(_k) not in (None, '')]
            if not _ids or _ic_up(_ids):
                raise ValueError(f'{_kind}[{_idx}]身份缺失/冲突,拒绝盖新鲜戳')
            if _is_pending:
                # value带符号:负=开空在途(iter190统一约定),只须有限数值
                if not _num_ok(_row.get('value')):
                    raise ValueError(f'pending_orders[{_idx}].value非有限数值,拒绝盖新鲜戳')
                return
            if not _num_ok(_row.get('quantity')) or _row['quantity'] < 0:
                # 统一幅度契约(iter218):quantity>=0,方向由 side
                # 给;负数量与 assess/check_rules 口径一致拒绝,
                # 不得 side=long 负量入库后与买入抵消集中度
                raise ValueError(f'positions[{_idx}].quantity负数/非有限数值(方向符号冲突),拒绝盖新鲜戳')
            if not _num_ok(_row.get('price')) or _row['price'] < 0:
                raise ValueError(f'positions[{_idx}].price非有限/负价,拒绝盖新鲜戳')
            _sd = _row.get('side', 'long')
            _sd = str(getattr(_sd, 'value', _sd) or '').strip().lower()
            if _sd not in ('long', 'short', 'open_long', 'open_short', 'buy', ''):
                raise ValueError(f'positions[{_idx}].side未知方向{_sd!r},拒绝盖新鲜戳')
        for _i, _r in enumerate(positions):
            _check_row(_r, False, _i)
        for _i, _r in enumerate(pending_orders or []):
            _check_row(_r, True, _i)
        _new_positions = __import__('copy').deepcopy(list(positions))
        _new_pending = __import__('copy').deepcopy(list(pending_orders or []))
        _snap_lock = self.__dict__.setdefault('_snapshot_lock', threading.RLock())
        with _snap_lock:  # 整组原子赋值防撕裂(iter190)
            if getattr(self, '_disposed', False):
                raise ValueError('风险监控已cleanup,拒绝更新快照复活')
            self._current_positions = _new_positions
            # L10 在途委托未成交余量敞口 [{stock_code, value(带符号,负=开空)}]
            self._pending_orders = _new_pending
            self._synced_account_id = account_id
            self._positions_synced_at = datetime.now()
            self._total_assets = (float(total_assets) if total_assets is not None else None)
            self._cash = (float(cash) if cash is not None else None)


    def cleanup(self):
        """清理资源(终态,cleanup后拒绝复活)"""
        self._disposed = True
        try:
            self.stop_monitoring()
            logger.info("增强版风险监控系统清理完成")
        except Exception as e:
            logger.error(f"清理风险监控系统失败: {e}")


# 全局实例
_enhanced_risk_monitor = None
_enhanced_risk_monitor_lock = threading.Lock()


def get_enhanced_risk_monitor(config: Optional[Dict] = None) -> EnhancedRiskMonitor:
    """获取增强版风险监控实例;cleanup后重建,config不一致不静默串绑"""
    global _enhanced_risk_monitor
    with _enhanced_risk_monitor_lock:
        if _enhanced_risk_monitor is None or getattr(_enhanced_risk_monitor, '_disposed', False):
            _enhanced_risk_monitor = EnhancedRiskMonitor(config)
        elif config and dict(config) != dict(getattr(_enhanced_risk_monitor, 'config', {}) or {}):
            raise ValueError('增强风险监控单例已存在且config不一致,拒绝静默串绑旧配置')
        return _enhanced_risk_monitor


if __name__ == "__main__":
    # 测试代码
    monitor = get_enhanced_risk_monitor()
    monitor.start_monitoring()

    try:
        time.sleep(60)  # 运行1分钟
        status = monitor.get_current_risk_status()
        print(f"风险状态: {json.dumps(status, indent=2, ensure_ascii=False)}")

        alerts = monitor.get_risk_alerts()
        print(f"预警数量: {len(alerts)}")

    finally:
        monitor.cleanup()
