from loguru import logger
"""
策略生命周期管理器 - 完整的策略生命周期管理

提供策略从创建到终止的完整生命周期管理功能
"""

import threading
import warnings
from datetime import datetime, timedelta
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Dict, List, Any, Optional, Callable
import pandas as pd
import json

# Loguru导入已移除

from .base_strategy import BaseStrategy
from .strategy_registry import StrategyRegistry
from .strategy_factory import StrategyFactory
from .strategy_engine import StrategyEngine
from .parameter_manager import StrategyParameterManager, ParameterRange
from core.performance import UnifiedPerformanceMonitor as StrategyPerformanceEvaluator, PerformanceStats as StrategyMetrics

class LifecycleStage(Enum):
    """生命周期阶段"""
    CREATED = "created"                    # 已创建
    CONFIGURED = "configured"              # 已配置
    VALIDATED = "validated"                # 已验证
    DEPLOYED = "deployed"                  # 已部署
    RUNNING = "running"                    # 运行中
    PAUSED = "paused"                      # 已暂停
    OPTIMIZING = "optimizing"              # 优化中
    MONITORING = "monitoring"              # 监控中
    ARCHIVED = "archived"                  # 已归档
    TERMINATED = "terminated"              # 已终止

@dataclass
class StrategyLifecycleEvent:
    """策略生命周期事件"""
    timestamp: datetime
    stage: LifecycleStage
    strategy_name: str
    event_type: str
    details: Dict[str, Any] = field(default_factory=dict)
    success: bool = False
    error_message: Optional[str] = None

_STAGE_ORDER = [LifecycleStage.CREATED, LifecycleStage.CONFIGURED,
                LifecycleStage.VALIDATED, LifecycleStage.DEPLOYED,
                LifecycleStage.RUNNING, LifecycleStage.PAUSED,
                LifecycleStage.OPTIMIZING, LifecycleStage.MONITORING]
_ALLOWED_BACK = {(LifecycleStage.PAUSED, LifecycleStage.RUNNING),
                 (LifecycleStage.OPTIMIZING, LifecycleStage.RUNNING),
                 (LifecycleStage.MONITORING, LifecycleStage.RUNNING),
                 (LifecycleStage.RUNNING, LifecycleStage.PAUSED)}


def _stage_transition_allowed(old, new) -> bool:
    """同一转移表:add_event 与 update_strategy_stage 共用,
    直跳 RUNNING/终态复活/非法回退一律不允许。未知 old/new
    (非 LifecycleStage,如被直改成字符串/None)拒绝转移。"""
    if not isinstance(old, LifecycleStage) \
            or not isinstance(new, LifecycleStage):
        return False
    if old in (LifecycleStage.TERMINATED, LifecycleStage.ARCHIVED):
        return new == old
    if new in (LifecycleStage.TERMINATED, LifecycleStage.ARCHIVED):
        return True
    if old in _STAGE_ORDER and new in _STAGE_ORDER:
        if _STAGE_ORDER.index(new) > _STAGE_ORDER.index(old) + 1 \
                and not (new == LifecycleStage.MONITORING
                         and old == LifecycleStage.RUNNING):
            return False
        if _STAGE_ORDER.index(new) < _STAGE_ORDER.index(old) \
                and (old, new) not in _ALLOWED_BACK:
            return False
    return True


@dataclass
class StrategyInstance:
    """策略实例信息"""
    name: str
    strategy_class_name: str
    current_stage: LifecycleStage
    created_at: datetime
    last_updated: datetime
    configuration: Dict[str, Any] = field(default_factory=dict)
    performance_metrics: Optional[StrategyMetrics] = None
    execution_history: List[Dict[str, Any]] = field(default_factory=list)
    lifecycle_events: List[StrategyLifecycleEvent] = field(
        default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def add_event(self, stage: LifecycleStage, event_type: str,
                  details: Dict[str, Any] = None, success: bool = False,
                  error_message: str = None):
        """添加生命周期事件"""
        from core.bool_parsing import strict_bool as _sb
        success = _sb(success)
        if not isinstance(stage, LifecycleStage):
            stage = LifecycleStage(str(stage).strip().lower())
        if not isinstance(event_type, str) or not event_type.strip():
            raise ValueError('event_type须非空字符串')
        if details is not None and not isinstance(details, dict):
            raise ValueError('details须dict')
        # success 与失败标记互核(迭代215):error_message 非空或
        # details 带 success=False/degraded/error/status失败标记时
        # 不推进阶段,记失败事件返 False,不被 success=True 洗白
        _fail_marker = bool(
            error_message is not None
            and str(error_message).strip() != '')
        if details:
            from core.bool_parsing import (
                markers_bad as _mb_lc,
                is_valid_bool_value as _ivb_lc,
                strict_bool as _sb_lc)
            if _mb_lc(details.get,
                      lambda _k: _k in details
                      and details.get(_k) is not None):
                _fail_marker = True
            for _k in ('success', 'ok'):
                if details.get(_k) is not None and (
                        not _ivb_lc(details.get(_k))
                        or not _sb_lc(details.get(_k))):
                    _fail_marker = True
            # iter220:status/state/order_status 全别名互核,旧版只
            # 查 status,state/order_status=failed 被 success 洗白。
            # 任一别名失败态/未知/非字符串,或别名具体状态互相
            # 冲突(ok 泛称与 completed+filled 窄兼容除外)即失败。
            _canon_lc = {
                'success': 'ok', 'succeeded': 'ok', 'ok': 'ok',
                'done': 'completed', 'completed': 'completed',
                'complete': 'completed', 'running': 'running',
                'active': 'running', 'created': 'created',
                'configured': 'configured',
                'validated': 'validated', 'deployed': 'deployed',
                'paused': 'paused', 'optimizing': 'optimizing',
                'monitoring': 'monitoring', 'archived': 'archived',
                'terminated': 'terminated', 'stopped': 'stopped',
                'filled': 'filled',
                'partially_filled': 'partially_filled',
                'partial': 'partially_filled',
                'accepted': 'submitted', 'submitted': 'submitted',
                'pending': 'pending', 'queued': 'pending',
                'open': 'live', 'working': 'live', 'new': 'live',
                'ready': 'ready', 'healthy': 'ready',
                'enabled': 'ready',
                'failed': 'failed', 'failure': 'failed',
                'error': 'failed', 'cancelled': 'cancelled',
                'canceled': 'cancelled', 'rejected': 'rejected',
                'expired': 'expired', 'degraded': 'degraded',
                'unknown': 'unknown', 'timeout': 'timeout',
                'disabled': 'disabled',
            }
            _fail_canons = {'failed', 'cancelled', 'rejected',
                            'expired', 'degraded', 'unknown',
                            'timeout', 'disabled'}
            _alias_canons = set()
            for _ak in ('status', 'state', 'order_status'):
                if _ak not in details or details.get(_ak) is None:
                    continue
                _av = getattr(details[_ak], 'value', details[_ak])
                if not isinstance(_av, str) or not _av.strip():
                    _fail_marker = True
                    continue
                _canon = _canon_lc.get(
                    _av.strip().lower().replace('-', '_')
                    .replace(' ', '_'))
                if _canon is None or _canon in _fail_canons:
                    _fail_marker = True
                else:
                    _alias_canons.add(_canon)
            _specific_lc = _alias_canons - {'ok'}
            if len(_specific_lc) > 1 and _specific_lc not in (
                    {'completed', 'filled'}, {'ready', 'running'}):
                _fail_marker = True
        if success and _fail_marker:
            success = False
            error_message = error_message or (
                'success_with_failure_marker')
        # 成功事件执行同一转移表:非法迁移记失败事件、阶段不变、返False;
        # 未知 old stage 同样拒绝转移
        _illegal = success and not _stage_transition_allowed(
            self.current_stage, stage)
        if _illegal:
            success = False
            _old_label = getattr(self.current_stage, 'value',
                                 repr(self.current_stage))
            error_message = error_message or (
                f'illegal_stage_transition:{_old_label}'
                f'->{stage.value}')
        event = StrategyLifecycleEvent(
            timestamp=datetime.now(),
            stage=stage,
            strategy_name=self.name,
            event_type=event_type,
            details=__import__('copy').deepcopy(details or {}),
            success=success,
            error_message=error_message
        )
        self.lifecycle_events.append(event)
        del self.lifecycle_events[:-1000]
        del self.execution_history[:-1000]
        self.last_updated = datetime.now()

        if success:
            self.current_stage = stage
            return True
        return False

class StrategyLifecycleManager:
    """策略生命周期管理器 - 完整的策略生命周期管理"""

    def __init__(self):
        """初始化生命周期管理器"""
        self.logger = logger.bind(module=__name__)

        # 策略实例管理
        self._strategy_instances: Dict[str, StrategyInstance] = {}
        from collections import OrderedDict as _OD
        self._terminal_tombstones=_OD()
        self._lock = threading.RLock()

        # 监控和调度
        self._monitoring_enabled = False
        self._monitoring_thread: Optional[threading.Thread] = None
        self._monitoring_interval = 60  # 秒

        # 事件监听器
        self._event_listeners: List[Callable] = []

        # 统计信息
        self._lifecycle_stats = {
            'total_instances': 0,
            'active_instances': 0,
            'successful_deployments': None,  # 未接线未测,不报假0
            'failed_deployments': None,  # 未接线未测,不报假0
            'total_executions': None,  # 未接线未测,不报假0
            'optimization_runs': None  # 未接线未测,不报假0
        }

    def get_manager_stats(self) -> Dict[str, Any]:
        """获取管理器统计信息(按实例实算,不报假活)"""
        with self._lock:
            stats = dict(self._lifecycle_stats)
            stats['total_instances'] = len(self._strategy_instances)
            stats['active_instances'] = sum(
                1 for i in self._strategy_instances.values()
                if i.current_stage not in (LifecycleStage.TERMINATED, LifecycleStage.ARCHIVED))
            return stats

    def get_strategy_lifecycle(self, strategy_name: str) -> Optional[StrategyInstance]:
        """获取策略生命周期信息

        Args:
            strategy_name: 策略名称

        Returns:
            策略实例信息或None
        """
        if not isinstance(strategy_name, str) \
                or not strategy_name.strip():
            return None
        strategy_name = strategy_name.strip()  # 与注册同口径
        with self._lock:
            _inst = self._strategy_instances.get(strategy_name)
            import copy as _c
            return _c.deepcopy(_inst) if _inst is not None else None

    def register_strategy_instance(self, strategy: BaseStrategy) -> bool:
        if getattr(self, '_shutdown', False):
            self.logger.error("生命周期管理器已关闭,拒绝注册复活")
            return False
        """注册策略实例

        Args:
            strategy: 策略实例

        Returns:
            是否注册成功
        """
        _name = getattr(strategy, 'name', None)
        if isinstance(_name, str): _name = _name.strip()
        if strategy is None or not isinstance(_name, str) or not _name:
            self.logger.error(f"注册策略实例失败: strategy/name无效 {strategy!r}")
            return False
        # iter219:终态策略不得注册复活为 CREATED。status 存在时经
        # normalize 归一(枚举/字符串别名 terminated/failed/done 等);
        # 未知状态 fail-closed 拒绝;无 status 属性的轻量对象兼容放行。
        if hasattr(strategy, 'status') \
                and getattr(strategy, 'status') is not None:
            from .base_strategy import normalize_strategy_status, \
                StrategyStatus as _SS
            _st = normalize_strategy_status(strategy.status)
            if _st is None or _st in (_SS.STOPPED, _SS.COMPLETED,
                                      _SS.ERROR):
                self.logger.error(
                    f"终态/未知状态策略拒绝注册复活: {_name} "
                    f"{strategy.status!r}")
                return False
        try:
            with self._lock:
                if _name in self._strategy_instances or _name in getattr(self,'_terminal_tombstones',set()):
                    self.logger.warning(f"策略实例已存在/终态墓碑,拒绝复活: {strategy.name}")
                    return False
                if len(self._strategy_instances)>=512:
                    # evict oldest terminal first
                    _term=[k for k,v in self._strategy_instances.items() if v.current_stage in (LifecycleStage.TERMINATED,LifecycleStage.ARCHIVED)]
                    if not _term:
                        self.logger.error('生命周期注册表超512且无终态可淘汰'); return False
                    _evict=_term[:len(self._strategy_instances)-511]
                    if len(self._terminal_tombstones)+len([k for k in _evict if k not in self._terminal_tombstones])>4096:
                        self.logger.error('终态墓碑容量耗尽(4096),拒绝注册防静默遗忘终态'); return False
                    for _k in _evict:
                        del self._strategy_instances[_k]; self._terminal_tombstones[_k]=True
                instance = StrategyInstance(
                    name=_name,
                    strategy_class_name=type(strategy).__name__,
                    current_stage=LifecycleStage.CREATED,
                    created_at=datetime.now(),
                    last_updated=datetime.now(),
                    configuration=__import__('copy').deepcopy(strategy.get_parameters_dict()),
                    metadata=__import__('copy').deepcopy(strategy.metadata)
                )

                instance.add_event(
                    LifecycleStage.CREATED,
                    "strategy_registered",
                    {"strategy_class": type(strategy).__name__},
                    success=True
                )

                self._strategy_instances[_name] = instance
                self._lifecycle_stats['total_instances'] += 1
                self._lifecycle_stats['active_instances'] += 1

                self.logger.info(f"策略实例已注册: {strategy.name}")
                return True

        except Exception as e:
            self.logger.error(f"注册策略实例失败 {_name}: {e}")
            return False

    def update_strategy_stage(self, strategy_name: str, stage: LifecycleStage,
                              event_type: str = None, details: Dict[str, Any] = None,
                              success: bool = False) -> bool:
        if getattr(self, '_shutdown', False):
            return False
        """更新策略阶段

        Args:
            strategy_name: 策略名称
            stage: 新阶段
            event_type: 事件类型
            details: 事件详情

        Returns:
            是否更新成功
        """
        if not isinstance(strategy_name, str) \
                or not strategy_name.strip():
            return False
        strategy_name = strategy_name.strip()  # 与注册同口径
        try:
            with self._lock:
                if not isinstance(stage, LifecycleStage):
                    self.logger.warning(f"策略阶段类型非法拒绝: {stage!r}")
                    return False
                instance = self._strategy_instances.get(strategy_name)
                if not instance:
                    self.logger.warning(f"策略实例不存在: {strategy_name}")
                    return False

                _old = instance.current_stage
                if not isinstance(_old, LifecycleStage):
                    self.logger.warning(
                        f"策略当前阶段未知拒绝转移: {strategy_name} "
                        f"{_old!r}->{stage.value}")
                    return False
                from core.bool_parsing import strict_bool as _sb
                success = _sb(success)
                if success and not _stage_transition_allowed(_old, stage):
                    self.logger.warning(f"策略阶段非法迁移拒绝: {strategy_name} {_old.value}->{stage.value}")
                    return False
                _receipt = instance.add_event(
                    stage,
                    event_type or f"stage_changed_to_{stage.value}",
                    details or {},
                    success=success
                )
                if success and _receipt is not True:
                    # details 失败标记等致 add_event 未推进:如实返
                    # False,不假报阶段已更新
                    self.logger.warning(
                        f"策略 {strategy_name} 阶段事件未推进,"
                        f"阶段保持 {_old.value}")
                    return False
                if not success:
                    self.logger.warning(f"策略 {strategy_name} 阶段事件失败,阶段保持 {_old.value}")
                    return False
                if stage in (LifecycleStage.TERMINATED, LifecycleStage.ARCHIVED) and _old not in (LifecycleStage.TERMINATED, LifecycleStage.ARCHIVED):
                    self._lifecycle_stats['active_instances'] = max(0, self._lifecycle_stats['active_instances'] - 1)
                self.logger.debug(
                    f"策略 {strategy_name} 阶段更新: {_old.value} -> {stage.value}")
                return True

        except Exception as e:
            self.logger.error(f"更新策略阶段失败 {strategy_name}: {e}")
            return False

    def get_all_strategy_instances(self) -> Dict[str, StrategyInstance]:
        """获取所有策略实例"""
        with self._lock:
            import copy as _c
            return _c.deepcopy(self._strategy_instances)

    def remove_strategy_instance(self, strategy_name: str) -> bool:
        """移除策略实例

        Args:
            strategy_name: 策略名称

        Returns:
            是否移除成功
        """
        if getattr(self,'_shutdown',False):
            return False
        if not isinstance(strategy_name, str) \
                or not strategy_name.strip():
            return False
        strategy_name = strategy_name.strip()  # 与注册同口径
        try:
            with self._lock:
                if strategy_name in self._strategy_instances:
                    instance = self._strategy_instances[strategy_name]
                    _was_terminal = instance.current_stage in (
                        LifecycleStage.TERMINATED, LifecycleStage.ARCHIVED)
                    if (strategy_name not in self._terminal_tombstones
                            and len(self._terminal_tombstones)>=4096):
                        self.logger.error('终态墓碑容量耗尽(4096),拒绝移除防复活')
                        return False
                    _receipt = instance.add_event(
                        LifecycleStage.TERMINATED,
                        "strategy_removed",
                        success=True
                    )
                    if _receipt is not True:
                        # 终态迁移回执失败(如 ARCHIVED->TERMINATED
                        # 非法迁移):如实返 False 且保留实例,不假移除
                        self.last_remove_error = (
                            f'terminal_transition_failed:'
                            f'{instance.current_stage.value}->terminated')
                        self.logger.warning(
                            f"策略实例移除终态迁移失败保留实例: "
                            f"{strategy_name} {self.last_remove_error}")
                        return False
                    self.last_remove_error = None
                    del self._strategy_instances[strategy_name]
                    self._terminal_tombstones[strategy_name]=True  # 非终态移除同样留墓碑防同名复活
                    if not _was_terminal:
                        self._lifecycle_stats['active_instances'] = max(
                            0, self._lifecycle_stats['active_instances'] - 1)

                    self.logger.info(f"策略实例已移除: {strategy_name}")
                    return True
                else:
                    self.logger.warning(f"尝试移除不存在的策略实例: {strategy_name}")
                    return False

        except Exception as e:
            self.logger.error(f"移除策略实例失败 {strategy_name}: {e}")
            return False

    def stop_monitoring(self) -> bool:
        """停止监控,返回线程是否真停"""
        self._monitoring_enabled = False
        if self._monitoring_thread and self._monitoring_thread.is_alive():
            self._monitoring_thread.join(timeout=5)
            if self._monitoring_thread.is_alive():
                self.logger.warning("监控线程join超时未停")
                return False
        return True

    def shutdown(self) -> bool:
        """关闭,返回是否真关闭"""
        try:
            self._shutdown = True
            ok = self.stop_monitoring()
            if ok:
                self.logger.info("生命周期管理器已关闭")
            else:
                self.logger.warning("生命周期管理器关闭未完成:监控线程仍活")
            return ok
        except Exception as e:
            self.logger.error(f"关闭生命周期管理器失败: {e}")
            return False

    def __del__(self):
        """析构函数"""
        try:
            self.shutdown()
        except Exception:
            pass

# 全局生命周期管理器实例
_lifecycle_manager: Optional[StrategyLifecycleManager] = None
_manager_lock = threading.RLock()

def get_lifecycle_manager() -> StrategyLifecycleManager:
    """获取全局生命周期管理器实例

    Returns:
        生命周期管理器实例
    """
    global _lifecycle_manager

    with _manager_lock:
        if _lifecycle_manager is None:
            _lifecycle_manager = StrategyLifecycleManager()
        elif getattr(_lifecycle_manager, '_shutdown', False):
            _mt = getattr(_lifecycle_manager, '_monitoring_thread', None)
            if _mt is not None and _mt.is_alive():
                raise RuntimeError('旧生命周期管理器监控线程仍活,关闭未完成拒绝换新(防双管理器)')
            _old=_lifecycle_manager; _new=StrategyLifecycleManager()
            from collections import OrderedDict as _OD2; _new._terminal_tombstones=_OD2((k,True) for k in list(getattr(_old,'_terminal_tombstones',{}))+[k for k,v in _old._strategy_instances.items() if v.current_stage in (LifecycleStage.TERMINATED,LifecycleStage.ARCHIVED)]); _new._strategy_instances={k:v for k,v in _old._strategy_instances.items() if v.current_stage not in (LifecycleStage.TERMINATED,LifecycleStage.ARCHIVED)}
            for _v in _new._strategy_instances.values():
                if _v.current_stage in (LifecycleStage.RUNNING,LifecycleStage.DEPLOYED,LifecycleStage.OPTIMIZING,LifecycleStage.MONITORING):
                    _v.current_stage=LifecycleStage.PAUSED  # shutdown后不假运行复活,须显式重启
            _new._lifecycle_stats=dict(getattr(_old,'_lifecycle_stats',{})) or _new._lifecycle_stats
            _lifecycle_manager=_new

        return _lifecycle_manager

def initialize_lifecycle_manager() -> StrategyLifecycleManager:
    """初始化生命周期管理器

    Returns:
        生命周期管理器实例
    """
    global _lifecycle_manager

    with _manager_lock:
        if _lifecycle_manager is not None and _lifecycle_manager.shutdown() is False:
            raise RuntimeError('旧生命周期管理器关闭未完成,拒绝替换')
        _old=_lifecycle_manager; _lifecycle_manager = StrategyLifecycleManager()
        if _old is not None:
            from collections import OrderedDict as _OD2; _lifecycle_manager._terminal_tombstones=_OD2((k,True) for k in list(getattr(_old,'_terminal_tombstones',{}))+[k for k,v in _old._strategy_instances.items() if v.current_stage in (LifecycleStage.TERMINATED,LifecycleStage.ARCHIVED)]); _lifecycle_manager._strategy_instances={k:v for k,v in _old._strategy_instances.items() if v.current_stage not in (LifecycleStage.TERMINATED,LifecycleStage.ARCHIVED)}; _lifecycle_manager._lifecycle_stats=dict(getattr(_old,'_lifecycle_stats',{})) or _lifecycle_manager._lifecycle_stats
            for _v in _lifecycle_manager._strategy_instances.values():
                if _v.current_stage in (LifecycleStage.RUNNING,LifecycleStage.DEPLOYED,LifecycleStage.OPTIMIZING,LifecycleStage.MONITORING):
                    _v.current_stage=LifecycleStage.PAUSED
        return _lifecycle_manager
