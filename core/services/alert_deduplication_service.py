"""
告警去重服务

提供告警消息去重、聚合和管理功能，避免重复告警对系统造成干扰。
支持基于时间窗口、消息内容、告警级别等多种去重策略。

作者: FactorWeave-Quant团队
版本: 1.0
日期: 2025-09-29
"""

import threading
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Set, Tuple, Any
from dataclasses import dataclass, field
from enum import Enum
from collections import defaultdict, deque
import hashlib
import json

from loguru import logger


class AlertLevel(Enum):
    """告警级别"""
    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


@dataclass
class AlertMessage:
    """告警消息"""
    id: str
    level: AlertLevel
    category: str
    message: str
    source: str
    timestamp: datetime = field(default_factory=datetime.now)
    metadata: Dict[str, Any] = field(default_factory=dict)
    is_resolved: bool = False
    resolution_time: Optional[datetime] = None

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典格式"""
        return {
            "id": self.id,
            "level": self.level.value,
            "category": self.category,
            "message": self.message,
            "source": self.source,
            "timestamp": self.timestamp.isoformat(),
            "metadata": __import__("copy").deepcopy(self.metadata),
            "is_resolved": self.is_resolved,
            "resolution_time": self.resolution_time.isoformat() if self.resolution_time else None
        }

    def get_fingerprint(self) -> str:
        """获取告警指纹用于去重"""
        _md=self.metadata or {}
        _key={k:_md.get(k) for k in ('symbol','account_id','rule_id','stock_code') if k in _md}
        _parts=[str(self.level.value),str(self.category),str(self.message),str(self.source),repr(sorted(_key.items()))]
        content = ''.join(f'{len(_p)}:{_p}' for _p in _parts)
        return hashlib.md5(content.encode(), usedforsecurity=False).hexdigest()


class DeduplicationStrategy(Enum):
    """去重策略"""
    TIME_WINDOW = "time_window"      # 时间窗口去重
    CONTENT_HASH = "content_hash"    # 内容哈希去重
    LEVEL_BASED = "level_based"      # 基于级别去重
    HYBRID = "hybrid"                # 混合策略


@dataclass
class DeduplicationConfig:
    """去重配置"""
    strategy: DeduplicationStrategy = DeduplicationStrategy.HYBRID
    time_window_minutes: int = 5
    max_duplicates: int = 10
    level_weights: Dict[AlertLevel, float] = field(default_factory=lambda: {
        AlertLevel.DEBUG: 0.1,
        AlertLevel.INFO: 0.3,
        AlertLevel.WARNING: 0.5,
        AlertLevel.ERROR: 0.8,
        AlertLevel.CRITICAL: 1.0
    })


class AlertDeduplicationService:
    MAX_ALERTS = 10000  # 硬上限:process内即淘汰,不等5分钟清理
    """
    告警去重服务

    提供智能的告警去重功能，避免重复告警对系统造成干扰。
    支持多种去重策略和配置选项。
    """

    def __init__(self, config: DeduplicationConfig = None):
        """
        初始化告警去重服务

        Args:
            config: 去重配置
        """
        self.config = config or DeduplicationConfig()
        import math as _m
        if isinstance(self.config.time_window_minutes,bool) or not isinstance(self.config.time_window_minutes,(int,float)) or not _m.isfinite(self.config.time_window_minutes) or self.config.time_window_minutes<=0: raise ValueError('time_window_minutes须正数')
        if isinstance(self.config.max_duplicates,bool) or not isinstance(self.config.max_duplicates,int) or self.config.max_duplicates<1: raise ValueError('max_duplicates须>=1')
        for _lv,_w in (self.config.level_weights or {}).items():
            if isinstance(_w,bool) or not isinstance(_w,(int,float)) or not _m.isfinite(_w) or not (0<=_w<=1): raise ValueError('level_weights须有限[0,1]')
        self._disposed=False
        self.logger = logger.bind(module="AlertDeduplicationService")

        # 告警存储
        self._alerts: Dict[str, AlertMessage] = {}
        self._fingerprint_index: Dict[str, set] = {}
        self._alert_history: deque = deque(maxlen=10000)

        # 去重统计
        self._dedup_stats = {
            "total_alerts": 0,
            "deduplicated_alerts": 0,
            "active_alerts": 0,
            "resolved_alerts": 0,
            "dropped_alerts": 0
        }

        # 线程安全
        self._lock = threading.RLock()

        # 清理定时器
        self._cleanup_timer = None
        self._start_cleanup_timer()

        self.logger.info("告警去重服务初始化完成")


    @staticmethod
    def _norm_identity(value):
        if value is None or isinstance(value, bool):
            return None
        try:
            if value != value:
                return None
        except Exception:
            pass
        text = str(value).strip().upper()
        if not text or text in ("NAN", "NONE", "NULL"):
            return None
        for suffix in (".SH", ".SZ", ".BJ", ".SS"):
            if text.endswith(suffix):
                text = text[:-len(suffix)]
        for prefix in ("SH", "SZ", "BJ"):
            if text.startswith(prefix) and text[len(prefix):].isdigit():
                text = text[len(prefix):]
        return text

    def _index(self):
        idx = getattr(self, '_fingerprint_index', None)
        if idx is None:
            idx = {}
            for aid, a in self._alerts.items():
                idx.setdefault(a.get_fingerprint(), set()).add(aid)
            self._fingerprint_index = idx
        return idx

    def _index_add(self, alert):
        self._index().setdefault(alert.get_fingerprint(), set()).add(alert.id)

    def _index_remove(self, alert):
        idx = self._index()
        fp = alert.get_fingerprint()
        ids = idx.get(fp)
        if ids:
            ids.discard(alert.id)
            if not ids:
                idx.pop(fp, None)

    def _same_fingerprint(self, alert):
        ids = self._index().get(alert.get_fingerprint(), ())
        return [self._alerts[i] for i in list(ids) if i in self._alerts]

    def _enforce_cap(self):
        cap = int(getattr(self, 'MAX_ALERTS', 10000))
        while len(self._alerts) >= cap:
            # 先淘汰最旧已解决,其次最旧非CRITICAL,最后最旧
            ordered = list(self._alerts.values())  # 插入序≈时间序,避免满容量时排序
            victim = next((a for a in ordered if a.is_resolved), None) \
                or next((a for a in ordered if a.level != AlertLevel.CRITICAL), None) \
                or (ordered[0] if ordered else None)
            if victim is None:
                break
            self._alerts.pop(victim.id, None)
            self._index_remove(victim)
            key = "resolved_alerts" if victim.is_resolved else "active_alerts"
            self._dedup_stats[key] = max(0, self._dedup_stats.get(key, 0) - 1)
            self._dedup_stats["dropped_alerts"] = self._dedup_stats.get("dropped_alerts", 0) + 1

    def process_alert(self, level: AlertLevel, category: str, message: str,
                      source: str, metadata: Dict[str, Any] = None) -> Optional[AlertMessage]:
        """
        处理告警消息

        Args:
            level: 告警级别
            category: 告警类别
            message: 告警消息
            source: 告警源
            metadata: 元数据

        Returns:
            AlertMessage: 如果是新告警则返回告警对象，如果被去重则返回None
        """
        with self._lock:
            if getattr(self,'_disposed',False): raise RuntimeError('告警去重服务已dispose拒绝复活')
            _md = metadata or {}
            if not isinstance(_md, dict):
                raise ValueError('告警metadata须为dict')
            _sym = self._norm_identity(_md.get('symbol')) if 'symbol' in _md else None
            _code = self._norm_identity(_md.get('stock_code')) if 'stock_code' in _md else None
            if ('symbol' in _md and _sym is None) or ('stock_code' in _md and _code is None):
                raise ValueError('告警身份非法(symbol/stock_code为空或NaN)')
            if _sym is not None and _code is not None and _sym != _code:
                raise ValueError(f'告警身份冲突: symbol={_md.get("symbol")!r} stock_code={_md.get("stock_code")!r}')
            if not isinstance(level, AlertLevel):
                raise ValueError(f'告警level非法: {level!r}')
            # 创建告警消息
            alert_id = self._generate_alert_id(level, category, message, source)
            alert = AlertMessage(
                id=alert_id,
                level=level,
                category=category,
                message=message,
                source=source,
                metadata=__import__('copy').deepcopy(metadata) if metadata else {}
            )

            # 检查是否需要去重
            if self._should_deduplicate(alert):
                self._dedup_stats["deduplicated_alerts"] += 1
                self.logger.debug(f"告警被去重: {alert.id}")
                return None

            # 存储告警(硬上限+指纹索引,O(同指纹)非O(n)全扫)
            self._enforce_cap()
            self._alerts[alert.id] = alert
            self._index_add(alert)
            self._alert_history.append(alert)

            # 更新统计
            self._dedup_stats["total_alerts"] += 1
            self._dedup_stats["active_alerts"] += 1

            self.logger.info(f"新告警: {alert.level.value} - {alert.category} - {alert.message}")
            return __import__('copy').deepcopy(alert)

    def resolve_alert(self, alert_id: str) -> bool:
        """
        解决告警

        Args:
            alert_id: 告警ID

        Returns:
            bool: 是否成功解决
        """
        with self._lock:
            if alert_id in self._alerts:
                alert = self._alerts[alert_id]
                if alert.is_resolved: return False
                alert.is_resolved = True
                alert.resolution_time = datetime.now()

                self._dedup_stats["active_alerts"] -= 1
                self._dedup_stats["resolved_alerts"] += 1

                self.logger.info(f"告警已解决: {alert_id}")
                return True

            return False

    def get_active_alerts(self, level: AlertLevel = None,
                          category: str = None) -> List[AlertMessage]:
        """
        获取活跃告警

        Args:
            level: 过滤级别
            category: 过滤类别

        Returns:
            List[AlertMessage]: 活跃告警列表
        """
        with self._lock:
            alerts = [alert for alert in self._alerts.values() if not alert.is_resolved]

            if level:
                alerts = [alert for alert in alerts if alert.level == level]

            if category:
                alerts = [alert for alert in alerts if alert.category == category]

            return __import__('copy').deepcopy(sorted(alerts, key=lambda x: x.timestamp, reverse=True))

    def get_alert_history(self, hours: int = 24) -> List[AlertMessage]:
        """
        获取告警历史

        Args:
            hours: 历史时间范围（小时）

        Returns:
            List[AlertMessage]: 历史告警列表
        """
        import math as _m
        if isinstance(hours,bool) or not isinstance(hours,(int,float)) or not _m.isfinite(hours) or hours < 0:
            raise ValueError(f'hours非法: {hours!r}')
        cutoff_time = datetime.now() - timedelta(hours=hours)

        with self._lock:
            history = [alert for alert in self._alert_history
                       if alert.timestamp >= cutoff_time]

            return __import__('copy').deepcopy(sorted(history, key=lambda x: x.timestamp, reverse=True))

    def get_statistics(self) -> Dict[str, Any]:
        """
        获取去重统计信息

        Returns:
            Dict[str, Any]: 统计信息
        """
        with self._lock:
            stats = self._dedup_stats.copy()

            # 计算去重率
            total = stats["total_alerts"] + stats["deduplicated_alerts"]
            if total > 0:
                stats["deduplication_rate"] = stats["deduplicated_alerts"] / total
            else:
                stats["deduplication_rate"] = 0.0

            # 添加级别分布
            level_distribution = defaultdict(int)
            for alert in self._alerts.values():
                level_distribution[alert.level.value] += 1

            stats["level_distribution"] = dict(level_distribution)
            stats["stored_alerts"] = len(self._alerts)
            stats["max_alerts"] = int(getattr(self, 'MAX_ALERTS', 10000))
            stats["active_alerts_actual"] = sum(1 for a in self._alerts.values() if not a.is_resolved)

            return stats

    def _should_deduplicate(self, alert: AlertMessage) -> bool:
        """
        判断是否应该去重

        Args:
            alert: 告警消息

        Returns:
            bool: 是否应该去重
        """
        _strat = self.config.strategy
        if isinstance(_strat, str):
            try: _strat = DeduplicationStrategy(_strat)
            except ValueError: return True  # 未知策略fail-closed去重不放行洪泛
            self.config.strategy = _strat
        if _strat == DeduplicationStrategy.TIME_WINDOW:
            return self._check_time_window_dedup(alert)
        elif _strat == DeduplicationStrategy.CONTENT_HASH:
            return self._check_content_hash_dedup(alert)
        elif _strat == DeduplicationStrategy.LEVEL_BASED:
            return self._check_level_based_dedup(alert)
        elif _strat == DeduplicationStrategy.HYBRID:
            return self._check_hybrid_dedup(alert)

        return False

    def _check_time_window_dedup(self, alert: AlertMessage) -> bool:
        """时间窗口去重检查"""
        fingerprint = alert.get_fingerprint()
        cutoff_time = datetime.now() - timedelta(minutes=self.config.time_window_minutes)

        # 检查相同指纹的告警
        similar_alerts = [
            a for a in self._same_fingerprint(alert)
            if a.timestamp >= cutoff_time and not a.is_resolved
        ]

        return len(similar_alerts) >= self.config.max_duplicates

    def _check_content_hash_dedup(self, alert: AlertMessage) -> bool:
        """内容哈希去重检查"""
        fingerprint = alert.get_fingerprint()

        # 检查是否存在相同指纹的活跃告警
        for existing_alert in self._same_fingerprint(alert):
            if not existing_alert.is_resolved:
                return True

        return False

    def _check_level_based_dedup(self, alert: AlertMessage) -> bool:
        """基于级别的去重检查"""
        # 高级别告警不去重
        if alert.level in [AlertLevel.ERROR, AlertLevel.CRITICAL]:
            return False

        # 低级别告警更容易被去重
        fingerprint = alert.get_fingerprint()
        level_weight = self.config.level_weights.get(alert.level, 0.5)
        max_allowed = max(1,int(self.config.max_duplicates * level_weight))

        similar_count = sum(1 for a in self._same_fingerprint(alert)
                            if not a.is_resolved)

        return similar_count >= max_allowed

    def _check_hybrid_dedup(self, alert: AlertMessage) -> bool:
        """混合策略去重检查"""
        # 结合时间窗口和级别策略
        return (self._check_time_window_dedup(alert) or
                self._check_level_based_dedup(alert))

    def _generate_alert_id(self, level: AlertLevel, category: str,
                           message: str, source: str) -> str:
        """生成告警ID"""
        import uuid as _uuid
        content = f"{level.value}:{category}:{message}:{source}:{time.time()}:{_uuid.uuid4().hex}"
        return hashlib.sha256(content.encode()).hexdigest()[:32]

    def _start_cleanup_timer(self) -> None:
        """启动清理定时器"""
        def cleanup():
            if getattr(self,'_disposed',False): return
            self._cleanup_expired_alerts()
            if getattr(self,'_disposed',False): return
            # 重新设置定时器
            self._cleanup_timer = threading.Timer(300, cleanup)  # 5分钟清理一次
            self._cleanup_timer.daemon = True
            self._cleanup_timer.start()

        self._cleanup_timer = threading.Timer(300, cleanup)
        self._cleanup_timer.daemon = True
        self._cleanup_timer.start()

    def _cleanup_expired_alerts(self) -> None:
        """清理过期告警"""
        with self._lock:
            cutoff_time = datetime.now() - timedelta(hours=24)
            expired_ids = []

            _unresolved_cutoff=datetime.now()-timedelta(days=7)
            for alert_id, alert in self._alerts.items():
                if (alert.timestamp < cutoff_time and alert.is_resolved) or alert.timestamp < _unresolved_cutoff:
                    expired_ids.append(alert_id)

            for alert_id in expired_ids:
                _a = self._alerts.pop(alert_id)
                self._index_remove(_a)
                if _a.is_resolved:
                    self._dedup_stats["resolved_alerts"] = max(0,self._dedup_stats["resolved_alerts"]-1)
                else:
                    self._dedup_stats["active_alerts"] = max(0,self._dedup_stats["active_alerts"]-1)
            _hist_cut = datetime.now() - timedelta(days=7)
            from collections import deque as _dq
            self._alert_history = _dq((a for a in self._alert_history if a.timestamp >= _hist_cut), maxlen=10000)
            while len(self._alerts) > 10000:
                _old = min(self._alerts.values(), key=lambda a: a.timestamp)
                if self._alerts.pop(_old.id, None) is None:
                    break  # 无进展保护防持锁死循环 (迭代112)
                self._index_remove(_old)
                _k = "resolved_alerts" if _old.is_resolved else "active_alerts"
                self._dedup_stats[_k] = max(0, self._dedup_stats[_k]-1)

            if expired_ids:
                self.logger.info(f"清理了 {len(expired_ids)} 个过期告警")

    def dispose(self) -> None:
        """清理资源"""
        self._disposed=True
        if self._cleanup_timer:
            self._cleanup_timer.cancel()

        self.logger.info("告警去重服务已停止")


# 全局服务实例
_alert_deduplication_service: Optional[AlertDeduplicationService] = None


def get_alert_deduplication_service(config: DeduplicationConfig = None) -> AlertDeduplicationService:
    """
    获取告警去重服务的全局实例

    Args:
        config: 去重配置

    Returns:
        AlertDeduplicationService: 服务实例
    """
    global _alert_deduplication_service

    if _alert_deduplication_service is None or getattr(_alert_deduplication_service,'_disposed',False):
        _alert_deduplication_service = AlertDeduplicationService(config)
    elif config is not None and config is not _alert_deduplication_service.config:
        raise ValueError('告警去重服务已初始化,新config不一致拒绝静默忽略')
    return _alert_deduplication_service


def initialize_alert_deduplication_service(config=None) -> AlertDeduplicationService:
    """
    初始化告警去重服务

    Args:
        config: 去重配置

    Returns:
        AlertDeduplicationService: 服务实例
    """
    global _alert_deduplication_service

    if _alert_deduplication_service is not None:
        _alert_deduplication_service.dispose()

    _alert_deduplication_service = AlertDeduplicationService(config)
    return _alert_deduplication_service
