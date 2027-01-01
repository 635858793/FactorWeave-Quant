from loguru import logger
"""
数据源智能路由模块

实现高可用的数据源路由策略，包括健康检查、负载均衡、故障切换等功能。
基于Circuit Breaker模式设计，确保系统的稳定性和高可用性。

作者: FactorWeave-Quant 开发团队
版本: 1.0.0
日期: 2024
"""

import time
import threading
from abc import ABC, abstractmethod
from typing import Dict, List, Optional, Any, Callable, Union, Tuple
from enum import Enum, auto
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import random
import pandas as pd
from collections import defaultdict, deque

# 导入项目模块
from .plugin_types import AssetType, DataType
from .bool_parsing import strict_bool


def _plugin_enabled(adapter) -> bool:
    """enabled 缺失默认启用(现行口径);显式 'false'/0/None/垃圾值禁用。"""
    _pl = getattr(adapter, 'plugin', adapter)
    if not hasattr(_pl, 'enabled'):
        return True
    return strict_bool(getattr(_pl, 'enabled'), default=False)
from .data_source_extensions import DataSourcePluginAdapter, HealthCheckResult


class RoutingStrategy(Enum):
    """路由策略枚举"""
    PRIORITY = "priority"                    # 优先级路由
    ROUND_ROBIN = "round_robin"              # 轮询路由
    WEIGHTED_ROUND_ROBIN = "weighted_round_robin"  # 加权轮询
    HEALTH_BASED = "health_based"            # 基于健康状态路由
    LEAST_CONNECTIONS = "least_connections"  # 最少连接数路由
    RANDOM = "random"                        # 随机路由
    CIRCUIT_BREAKER = "circuit_breaker"      # 熔断器路由


class CircuitBreakerState(Enum):
    """熔断器状态枚举"""
    CLOSED = "closed"        # 关闭状态，正常工作
    OPEN = "open"            # 开启状态，拒绝请求
    HALF_OPEN = "half_open"  # 半开状态，试探性请求


@dataclass
class DataSourceMetrics:
    """数据源性能指标"""
    total_requests: int = 0
    successful_requests: int = 0
    failed_requests: int = 0
    avg_response_time_ms: float = 0.0
    last_request_time: Optional[datetime] = None
    current_connections: int = 0
    health_score: float = 0.0        # 健康分数(零样本未知,不满分)
    weight: float = 1.0              # 权重
    ema_success_rate: Optional[float] = None  # 近期成功率EMA,防终身累计稀释新故障
    probe_successes: int = 0         # 探活成功单独记账,不进业务成功率
    probe_failures: int = 0

    @property
    def success_rate(self) -> float:
        """成功率"""
        if self.total_requests == 0:
            return 0.0  # 零样本成功率未知,不满分
        return self.successful_requests / self.total_requests

    @property
    def failure_rate(self) -> float:
        """失败率"""
        return 1.0 - self.success_rate


@dataclass
class CircuitBreakerConfig:
    """熔断器配置"""
    failure_threshold: int = 15          # 失败阈值
    failure_rate_threshold: float = 0.5  # 失败率阈值
    recovery_timeout_ms: int = 60000     # 恢复超时时间（毫秒）
    half_open_max_calls: int = 3         # 半开状态最大调用次数
    sliding_window_size: int = 10        # 滑动窗口大小
    timeout_ms: int = 5000               # 请求超时时间


@dataclass
class RoutingRequest:
    """路由请求"""
    asset_type: AssetType
    data_type: DataType
    symbol: str
    priority: int = 0
    timeout_ms: int = 5000
    retry_count: int = 0
    metadata: Dict[str, Any] = field(default_factory=dict)


class IRoutingStrategy(ABC):
    """路由策略接口"""

    @abstractmethod
    def select_data_source(self,
                           available_sources: List[str],
                           request: RoutingRequest,
                           metrics: Dict[str, DataSourceMetrics]) -> Optional[str]:
        """
        选择数据源

        Args:
            available_sources: 可用数据源列表
            request: 路由请求
            metrics: 数据源指标

        Returns:
            选中的数据源ID，如果没有可用数据源则返回None
        """
        pass


class PriorityRoutingStrategy(IRoutingStrategy):
    """优先级路由策略"""

    def __init__(self, priorities: Dict[str, int]):
        """
        初始化优先级路由策略

        Args:
            priorities: 数据源优先级映射 {source_id: priority}，数字越小优先级越高
        """
        self.priorities = priorities

    def select_data_source(self,
                           available_sources: List[str],
                           request: RoutingRequest,
                           metrics: Dict[str, DataSourceMetrics]) -> Optional[str]:
        if not available_sources:
            return None

        # 按优先级排序，考虑健康状态
        sorted_sources = sorted(
            available_sources,
            key=lambda x: (
                self.priorities.get(x, 999),  # 优先级（越小越优先）
                -metrics.get(x, DataSourceMetrics()).health_score  # 健康分数（越大越好）
            )
        )

        return sorted_sources[0]


class RoundRobinRoutingStrategy(IRoutingStrategy):
    """轮询路由策略"""

    def __init__(self):
        self._current_index = 0
        self._lock = threading.Lock()

    def select_data_source(self,
                           available_sources: List[str],
                           request: RoutingRequest,
                           metrics: Dict[str, DataSourceMetrics]) -> Optional[str]:
        if not available_sources:
            return None

        with self._lock:
            # 过滤健康的数据源
            healthy_sources = [
                source for source in available_sources
                if metrics.get(source, DataSourceMetrics()).health_score > 0.5
            ]

            if not healthy_sources:
                healthy_sources = available_sources  # 如果没有健康的，使用所有可用的

            source = healthy_sources[self._current_index % len(healthy_sources)]
            self._current_index += 1
            return source


class WeightedRoundRobinRoutingStrategy(IRoutingStrategy):
    """加权轮询路由策略"""

    def __init__(self, weights: Dict[str, float]):
        """
        初始化加权轮询策略

        Args:
            weights: 数据源权重映射 {source_id: weight}
        """
        self.weights = weights
        self._current_weights = {}
        self._lock = threading.Lock()

    def select_data_source(self,
                           available_sources: List[str],
                           request: RoutingRequest,
                           metrics: Dict[str, DataSourceMetrics]) -> Optional[str]:
        if not available_sources:
            return None

        with self._lock:
            # 更新当前权重
            total_weight = 0
            for source in available_sources:
                weight = self.weights.get(source, 1.0)
                health_score = metrics.get(source, DataSourceMetrics()).health_score
                effective_weight = weight * health_score

                self._current_weights[source] = self._current_weights.get(source, 0) + effective_weight
                total_weight += effective_weight

            if total_weight == 0:
                return available_sources[0]

            # 选择当前权重最大的数据源
            selected = max(available_sources, key=lambda x: self._current_weights.get(x, 0))

            # 减少选中数据源的当前权重
            self._current_weights[selected] -= total_weight

            return selected


class HealthBasedRoutingStrategy(IRoutingStrategy):
    """基于健康状态的路由策略"""

    def select_data_source(self,
                           available_sources: List[str],
                           request: RoutingRequest,
                           metrics: Dict[str, DataSourceMetrics]) -> Optional[str]:
        if not available_sources:
            return None

        # 根据健康分数和响应时间选择最佳数据源
        def scoring_function(source_id: str) -> float:
            metric = metrics.get(source_id, DataSourceMetrics())
            # 综合健康分数、成功率和响应时间
            health_score = metric.health_score * 0.4
            success_rate_score = metric.success_rate * 0.4
            # 响应时间越低越好，转换为分数
            response_time_score = (max(0, 1 - metric.avg_response_time_ms / 10000) * 0.2
                                   if metric.successful_requests > 0 else 0.0)

            return health_score + success_rate_score + response_time_score

        return max(available_sources, key=scoring_function)


class CircuitBreaker:
    """熔断器（分类熔断版）：委托 core.risk.enhanced_circuit_breaker。

    保留原公开 API（state/failure_count/last_failure_time/half_open_calls/
    request_history/can_execute/record_success/record_failure/force_open），
    内部状态机、故障分类、降级与指标由 EnhancedCircuitBreaker 承担。
    慢调用熔断关闭（数据源下载天然慢，防误熔断）；自适应阈值关闭（行为可预测）；
    失败率按最近 sliding_window_size 次调用计算（与原计数窗口口径一致）。
    """

    def __init__(self, source_id: str, config: CircuitBreakerConfig):
        from core.risk.enhanced_circuit_breaker import (
            EnhancedCircuitBreaker, CircuitBreakerConfig as EnhancedConfig)
        self.source_id = source_id
        self.config = config
        self.request_history = deque(maxlen=config.sliding_window_size)
        self._lock = threading.RLock()
        self._enhanced = EnhancedCircuitBreaker(source_id, EnhancedConfig(
            failure_threshold=config.failure_threshold,
            success_threshold=config.half_open_max_calls,
            timeout_seconds=config.recovery_timeout_ms / 1000.0,
            failure_rate_threshold=config.failure_rate_threshold,
            minimum_calls=config.sliding_window_size,
            window_max_calls=config.sliding_window_size,
            half_open_max_calls=config.half_open_max_calls,
            enable_adaptive_threshold=False,
            enable_slow_call_trip=False,
            rate_limit_cooldown_seconds=config.recovery_timeout_ms / 1000.0,
        ))

    @property
    def state(self) -> CircuitBreakerState:
        return CircuitBreakerState(self._enhanced.state.value)

    @state.setter
    def state(self, value: CircuitBreakerState) -> None:
        from core.risk.enhanced_circuit_breaker import CircuitState
        self._enhanced.state = CircuitState(value.value)

    @property
    def failure_count(self) -> int:
        return sum(1 for ok in self.request_history if not ok)

    @failure_count.setter
    def failure_count(self, value: int) -> None:
        # 兼容旧代码赋值：仅清零语义有意义（恢复时），其余忽略
        if value == 0:
            self.request_history = deque(
                (True for _ in self.request_history), maxlen=self.config.sliding_window_size)

    @property
    def last_failure_time(self):
        return self._enhanced.last_failure_time

    @last_failure_time.setter
    def last_failure_time(self, value) -> None:
        self._enhanced.last_failure_time = value

    @property
    def half_open_calls(self) -> int:
        return self._enhanced.half_open_calls

    @half_open_calls.setter
    def half_open_calls(self, value: int) -> None:
        self._enhanced.half_open_calls = value

    def can_execute(self) -> bool:
        """检查是否可以执行请求(预留半开名额)"""
        return self._enhanced.can_execute()

    def peek_can_execute(self) -> bool:
        return self._enhanced.peek_can_execute()

    def record_success(self, response_time_ms: float = 0):
        """记录成功请求"""
        with self._lock:
            self.request_history.append(True)
            self._enhanced.record_success(response_time_ms / 1000.0)

    def record_failure(self, error=None, response_time_ms: float = 0):
        """记录失败请求，返回故障分类（FailureType）"""
        with self._lock:
            self.request_history.append(False)
            return self._enhanced.record_failure(error, response_time_ms / 1000.0)

    def force_open(self, reason: str = "确定性故障即时熔断", cooldown_seconds: float = None) -> None:
        """立即开启熔断（确定性故障如连接失败/超时，不等滑动窗口统计）"""
        with self._lock:
            for _ in range(self.config.sliding_window_size):
                self.request_history.append(False)
            self._enhanced.force_open(reason, cooldown_seconds=cooldown_seconds)

    def get_health_report(self) -> Dict[str, Any]:
        """分类熔断健康报告（含故障类型分布与降级级别）"""
        return self._enhanced.get_health_report()


class DataSourceRouter:
    """
    数据源智能路由器

    实现多种路由策略，支持健康检查、负载均衡、故障切换等功能。
    基于Circuit Breaker模式确保系统高可用性。
    """

    def __init__(self,
                 default_strategy: RoutingStrategy = RoutingStrategy.PRIORITY,
                 circuit_breaker_config: Optional[CircuitBreakerConfig] = None,
                 health_check_interval: int = 30):
        """
        初始化数据源路由器

        Args:
            default_strategy: 默认路由策略
            circuit_breaker_config: 熔断器配置
            health_check_interval: 健康检查间隔（秒）
        """
        self.default_strategy = default_strategy
        self.circuit_breaker_config = circuit_breaker_config or CircuitBreakerConfig()
        self.health_check_interval = health_check_interval

        # 数据源管理
        self.data_sources: Dict[str, DataSourcePluginAdapter] = {}
        self.metrics: Dict[str, DataSourceMetrics] = {}
        self.circuit_breakers: Dict[str, CircuitBreaker] = {}

        # R279 快速失败熔断：连续失败计数（无需等待统计型滑动窗口即熔断）
        self._consecutive_failures: Dict[str, int] = {}
        self._fast_fail_threshold = 3  # 连续失败 3 次即视为确定性故障，即时熔断

        # 路由策略
        self.routing_strategies: Dict[RoutingStrategy, IRoutingStrategy] = {}
        self._init_default_strategies()

        # 数据源优先级配置
        self.asset_priorities: Dict[AssetType, List[str]] = {}

        # 线程安全
        self._lock = threading.RLock()

        # 健康检查线程
        self._health_check_thread = None
        self._health_check_stop_event = threading.Event()

        # 事件回调
        self.on_source_health_changed: Optional[Callable[[str, bool], None]] = None
        self.on_routing_failed: Optional[Callable[[RoutingRequest, str], None]] = None

        logger.info("DataSourceRouter初始化完成")

    def _init_default_strategies(self):
        """初始化默认路由策略"""
        self.routing_strategies[RoutingStrategy.ROUND_ROBIN] = RoundRobinRoutingStrategy()
        self.routing_strategies[RoutingStrategy.HEALTH_BASED] = HealthBasedRoutingStrategy()

    def register_data_source(self,
                             source_id: str,
                             adapter: DataSourcePluginAdapter,
                             priority: int = 0,
                             weight: float = 1.0) -> bool:
        """
        注册数据源

        Args:
            source_id: 数据源ID
            adapter: 数据源适配器
            priority: 优先级（数字越小优先级越高）
            weight: 权重

        Returns:
            bool: 注册是否成功
        """
        # 全校验后提交:域外 priority/weight/禁用/空ID 一律拒绝,不部分注册
        import math as _math
        if not isinstance(source_id, str) or not source_id.strip() or adapter is None:
            logger.warning(f"数据源注册参数无效拒绝: {source_id!r}")
            return False
        if isinstance(priority, bool) or not isinstance(priority, int):
            logger.warning(f"数据源 priority 非整数拒绝: {source_id} {priority!r}")
            return False
        if isinstance(weight, bool) or not isinstance(weight, (int, float)) \
                or not _math.isfinite(weight) or weight < 0:
            logger.warning(f"数据源 weight 域外拒绝: {source_id} {weight!r}")
            return False
        if not _plugin_enabled(adapter):
            logger.warning(f"禁用数据源拒绝注册: {source_id}")
            return False
        weight = float(weight)
        _snap = None
        try:
            with self._lock:
                if source_id in self.data_sources:
                    logger.warning(f"数据源 {source_id} 已存在，将被覆盖")
                # 预构建可能失败的对象(熔断器配置非法等),失败时尚未改任何表
                _new_breaker = (None if source_id in self.circuit_breakers
                                else CircuitBreaker(source_id, self.circuit_breaker_config))
                _new_metrics = (None if source_id in self.metrics
                                else DataSourceMetrics(weight=weight))
                _prio_strat = self.routing_strategies.get(RoutingStrategy.PRIORITY) \
                    or PriorityRoutingStrategy({})
                _wrr_strat = self.routing_strategies.get(RoutingStrategy.WEIGHTED_ROUND_ROBIN) \
                    or WeightedRoundRobinRoutingStrategy({})
                # 快照供异常回滚(假失败不得留部分注册)
                _snap = (
                    self.data_sources.get(source_id), source_id in self.data_sources,
                    self.metrics.get(source_id), source_id in self.metrics,
                    getattr(self.metrics.get(source_id), 'weight', None),
                    self.circuit_breakers.get(source_id), source_id in self.circuit_breakers,
                    dict(_prio_strat.priorities), dict(_wrr_strat.weights),
                    RoutingStrategy.PRIORITY in self.routing_strategies,
                    RoutingStrategy.WEIGHTED_ROUND_ROBIN in self.routing_strategies)
                self.data_sources[source_id] = adapter
                if _new_metrics is not None:
                    self.metrics[source_id] = _new_metrics
                else:
                    self.metrics[source_id].weight = weight  # 重注册保留失败历史,防洗白
                # R279:重复注册保留既有熔断器(含OPEN状态与失败历史),不重置洗白
                if _new_breaker is not None:
                    self.circuit_breakers[source_id] = _new_breaker
                self.routing_strategies[RoutingStrategy.PRIORITY] = _prio_strat
                _prio_strat.priorities[source_id] = priority
                self.routing_strategies[RoutingStrategy.WEIGHTED_ROUND_ROBIN] = _wrr_strat
                _wrr_strat.weights[source_id] = weight

                logger.info(f"数据源 {source_id} 注册成功，优先级: {priority}, 权重: {weight}")

                # 启动健康检查线程（如果尚未启动）
                if not self._health_check_thread or not self._health_check_thread.is_alive():
                    self._start_health_check()

                return True

        except Exception as e:
            if _snap is not None:
                try:
                    with self._lock:
                        (_old_ad, _had_ad, _old_m, _had_m, _old_w, _old_cb, _had_cb,
                         _old_prio, _old_wrr, _had_prio, _had_wrr) = _snap
                        for _d, _had, _old in ((self.data_sources, _had_ad, _old_ad),
                                               (self.metrics, _had_m, _old_m),
                                               (self.circuit_breakers, _had_cb, _old_cb)):
                            if _had:
                                _d[source_id] = _old
                            else:
                                _d.pop(source_id, None)
                        if _had_m and _old_m is not None:
                            _old_m.weight = _old_w
                        for _key, _had, _old_map, _attr in (
                                (RoutingStrategy.PRIORITY, _had_prio, _old_prio, 'priorities'),
                                (RoutingStrategy.WEIGHTED_ROUND_ROBIN, _had_wrr, _old_wrr, 'weights')):
                            if _had:
                                setattr(self.routing_strategies[_key], _attr, _old_map)
                            else:
                                self.routing_strategies.pop(_key, None)
                except Exception:
                    pass
            logger.error(f"注册数据源 {source_id} 失败(已回滚): {str(e)}")
            return False

    def unregister_data_source(self, source_id: str) -> bool:
        """
        注销数据源

        Args:
            source_id: 数据源ID

        Returns:
            bool: 注销是否成功
        """
        try:
            with self._lock:
                if source_id not in self.data_sources:
                    logger.warning(f"数据源 {source_id} 不存在")
                    return False

                # 移除数据源
                del self.data_sources[source_id]
                del self.metrics[source_id]
                del self.circuit_breakers[source_id]

                # 从优先级配置中移除
                for asset_type in self.asset_priorities:
                    if source_id in self.asset_priorities[asset_type]:
                        self.asset_priorities[asset_type].remove(source_id)

                logger.info(f"数据源 {source_id} 注销成功")
                return True

        except Exception as e:
            logger.error(f"注销数据源 {source_id} 失败: {str(e)}")
            return False

    def get_data_source(self, source_id: str) -> Optional[DataSourcePluginAdapter]:
        """
        获取指定ID的数据源

        Args:
            source_id: 数据源ID

        Returns:
            Optional[DataSourcePluginAdapter]: 数据源适配器，如果不存在则返回None
        """
        try:
            with self._lock:
                adapter = self.data_sources.get(source_id)
                if adapter:
                    logger.debug(f"获取数据源 {source_id} 成功")
                    return adapter
                else:
                    logger.debug(f"数据源 {source_id} 不存在")
                    return None
        except Exception as e:
            logger.error(f"获取数据源 {source_id} 失败: {str(e)}")
            return None

    def get_all_data_sources(self) -> Dict[str, DataSourcePluginAdapter]:
        """
        获取所有注册的数据源

        Returns:
            Dict[str, DataSourcePluginAdapter]: 所有数据源的字典
        """
        try:
            with self._lock:
                return self.data_sources.copy()
        except Exception as e:
            logger.error(f"获取所有数据源失败: {str(e)}")
            return {}

    def is_data_source_available(self, source_id: str) -> bool:
        """
        检查数据源是否可用

        Args:
            source_id: 数据源ID

        Returns:
            bool: 是否可用
        """
        try:
            with self._lock:
                if source_id not in self.data_sources:
                    return False
                if not _plugin_enabled(self.data_sources[source_id]):
                    return False

                circuit_breaker = self.circuit_breakers.get(source_id)
                if not circuit_breaker:
                    return False

                return circuit_breaker.peek_can_execute() if hasattr(circuit_breaker,'peek_can_execute') else circuit_breaker.can_execute()
        except Exception as e:
            logger.error(f"检查数据源 {source_id} 可用性失败: {str(e)}")
            return False

    def set_asset_priorities(self, asset_type: AssetType, priorities: List[str]) -> None:
        """
        设置资产类型的数据源优先级

        Args:
            asset_type: 资产类型
            priorities: 数据源ID列表，按优先级排序
        """
        with self._lock:
            # 验证数据源是否存在
            valid_priorities = [sid for sid in priorities if sid in self.data_sources]
            self.asset_priorities[asset_type] = valid_priorities

            # 更新优先级策略
            if RoutingStrategy.PRIORITY in self.routing_strategies:
                priority_map = {}
                for i, source_id in enumerate(valid_priorities):
                    priority_map[source_id] = i
                self.routing_strategies[RoutingStrategy.PRIORITY] = PriorityRoutingStrategy(priority_map)

            logger.info(f"设置 {asset_type.value} 数据源优先级: {valid_priorities}")

    def route_request(self,
                      request: RoutingRequest,
                      strategy: Optional[RoutingStrategy] = None) -> Optional[str]:
        """
        路由请求到合适的数据源

        Args:
            request: 路由请求
            strategy: 路由策略（可选，默认使用配置的策略）

        Returns:
            选中的数据源ID，如果没有可用数据源则返回None
        """
        try:
            # 锁内只做快照; adapter.is_connected 可能触发网络探测,
            # 持锁探测会堵死 register/record 等所有路由操作
            with self._lock:
                available_sources = self._get_available_sources(request.asset_type)
                if not available_sources:
                    logger.warning(f"没有支持 {request.asset_type.value} 的数据源")
                    return None
                healthy_sources = [
                    source_id for source_id in available_sources
                    if self.circuit_breakers[source_id].peek_can_execute()
                ]
                adapters = {sid: self.data_sources.get(sid)
                            for sid in healthy_sources}
                metrics_snapshot = dict(self.metrics)
                routing_strategy = strategy or self.default_strategy
                strategy_impl = self.routing_strategies.get(routing_strategy)
                if not strategy_impl:
                    strategy_impl = self.routing_strategies.get(
                        RoutingStrategy.PRIORITY)
            if not healthy_sources:
                logger.warning(f"所有支持 {request.asset_type.value} 的数据源都不可用")
                return None
            if True:
                ready_sources = []
                for source_id in healthy_sources:
                    try:
                        adapter = adapters.get(source_id)
                        if adapter and adapter.is_connected():
                            ready_sources.append(source_id)
                        else:
                            logger.debug(f"数据源 {source_id} 尚未就绪，跳过")
                    except Exception as e:
                        logger.warning(f"检查数据源 {source_id} 就绪状态失败: {e}")

                if not ready_sources:
                    self.last_routing_error = 'no_connected_source'
                    logger.warning("没有已连接数据源,断连源不冒充就绪")
                    return None

                if not strategy_impl:
                    for _sid in ready_sources:
                        if self.circuit_breakers[_sid].can_execute():
                            return _sid
                    return None
                selected_source = strategy_impl.select_data_source(
                    ready_sources, request, metrics_snapshot
                )
                # 选中即原子预留半开名额(此前只peek,半开并发全放行);
                # 预留失败改选其余就绪源,全失败返回None
                if selected_source:
                    _cb=self.circuit_breakers.get(selected_source)
                    if _cb is not None and not _cb.can_execute():
                        _alt=[s2 for s2 in ready_sources if s2!=selected_source and self.circuit_breakers[s2].can_execute()]
                        selected_source=_alt[0] if _alt else None
                if selected_source:
                    logger.debug(f"路由策略 {routing_strategy.value} 选择数据源: {selected_source}")

                return selected_source

        except Exception as e:
            logger.error(f"路由请求失败: {str(e)}")
            if self.on_routing_failed:
                self.on_routing_failed(request, str(e))
            return None

    def record_request_result(self,
                              source_id: str,
                              success: bool,
                              response_time_ms: float = 0,
                              error: Optional[str] = None,
                              from_health_check: bool = False) -> None:
        """
        记录请求结果

        Args:
            source_id: 数据源ID
            success: 是否成功
            response_time_ms: 响应时间（毫秒）
            error: 错误信息（可选）
            from_health_check: 是否为健康检查线程产生的探测结果（R283）
        """
        try:
            with self._lock:
                if source_id not in self.metrics:
                    return

                metrics = self.metrics[source_id]
                circuit_breaker = self.circuit_breakers[source_id]

                if from_health_check and success:
                    # 探活浅成功单独记账:不进业务成功率/EMA,防稀释真实取数失败
                    metrics.probe_successes += 1
                    return
                if from_health_check and not success:
                    metrics.probe_failures += 1

                # 更新指标
                metrics.total_requests += 1
                _ema_alpha = 0.2
                _outcome = 1.0 if success else 0.0
                metrics.ema_success_rate = (_outcome if metrics.ema_success_rate is None
                    else metrics.ema_success_rate * (1 - _ema_alpha) + _outcome * _ema_alpha)
                metrics.last_request_time = datetime.now()

                if success:
                    metrics.successful_requests += 1
                    # R283: 健康检查成功不推进熔断状态机、不清零连续失败计数。
                    # 1) 不清零 _consecutive_failures：健康检查线程每 30s 探测成功会把
                    #    快速熔断计数永久清零，真实故障源的连续失败永远到不了阈值；
                    # 2) 不调 record_success：HALF_OPEN 下 3 次成功会将熔断器恢复 CLOSED，
                    #    30s 探测周期 + 60s 恢复期 ≈ 90s 内"治愈"已熔断源，导致切换股票
                    #    时已发现不可用的源再次全量扫描。熔断恢复只能由真实业务请求成功触发。
                    if not from_health_check:
                        circuit_breaker.record_success(response_time_ms)
                        self._consecutive_failures[source_id] = 0
                else:
                    metrics.failed_requests += 1
                    failure_type = circuit_breaker.record_failure(error, response_time_ms)
                    # 分类熔断：业务性失败（无此标的/参数错误等 DATA_QUALITY）不计入
                    # 快速熔断连续计数，防单个坏标的误熔断整个数据源；只进统计窗口。
                    # 限流（RATE_LIMIT）立即熔断冷却，避免继续打爆配额。
                    # 其余源级/未知故障沿用 R279：连续失败达阈值即时熔断。
                    from core.risk.enhanced_circuit_breaker import FailureType
                    if failure_type == FailureType.RATE_LIMIT:
                        logger.warning(f"数据源 {source_id} 被限流，立即熔断冷却")
                        circuit_breaker.force_open("数据源限流")
                        self._consecutive_failures[source_id] = 0
                    elif failure_type == FailureType.DATA_QUALITY:
                        logger.debug(f"数据源 {source_id} 业务性失败（{error}），不计快速熔断")
                    else:
                        consecutive = self._consecutive_failures.get(source_id, 0) + 1
                        self._consecutive_failures[source_id] = consecutive
                        if consecutive >= self._fast_fail_threshold:
                            logger.warning(
                                f"数据源 {source_id} 连续失败 {consecutive} 次"
                                f"（{failure_type.value}），触发快速熔断")
                            circuit_breaker.force_open(f"连续失败: {failure_type.value}")
                            self._consecutive_failures[source_id] = 0

                # 更新平均响应时间
                if response_time_ms > 0:
                    current_avg = metrics.avg_response_time_ms
                    total_success = metrics.successful_requests
                    if total_success > 0:
                        metrics.avg_response_time_ms = (
                            (current_avg * (total_success - 1) + response_time_ms) / total_success
                        )

                # 更新健康分数
                self._update_health_score(source_id)

        except Exception as e:
            logger.error(f"记录请求结果失败: {str(e)}")

    def mark_unavailable(self, source_id: str) -> None:
        """R277: 标记数据源即时不可用（连接失败等确定性故障）

        TET failover 中数据源连接失败（RemoteDisconnected 等）属于确定性故障，
        不应等待滑动窗口统计熔断。此处直接开启熔断器并更新健康分数，
        后续 get_available_sources 的 can_execute 过滤将剔除该源。
        """
        try:
            with self._lock:
                breaker = self.circuit_breakers.get(source_id)
                if breaker is not None:
                    breaker.force_open()
                metrics = self.metrics.get(source_id)
                if metrics is not None:
                    metrics.total_requests += 1
                    metrics.failed_requests += 1
                    metrics.ema_success_rate = (0.0 if metrics.ema_success_rate is None
                        else metrics.ema_success_rate * 0.8)
                    metrics.last_request_time = datetime.now()
                self._consecutive_failures[source_id] = 0  # R279: 已即时熔断，清零连续计数
                self._update_health_score(source_id)
                logger.warning(f"数据源 {source_id} 已标记不可用（确定性故障即时熔断）")
        except Exception as e:
            logger.error(f"标记数据源不可用失败 {source_id}: {e}")

    def get_source_metrics(self, source_id: str) -> Optional[DataSourceMetrics]:
        """获取数据源指标"""
        with self._lock:
            _m = self.metrics.get(source_id)
            return __import__('copy').deepcopy(_m) if _m is not None else None

    def get_all_metrics(self) -> Dict[str, DataSourceMetrics]:
        """获取所有数据源指标"""
        with self._lock:
            return __import__('copy').deepcopy(self.metrics)

    def get_circuit_breaker_state(self, source_id: str) -> Optional[CircuitBreakerState]:
        """获取熔断器状态"""
        with self._lock:
            circuit_breaker = self.circuit_breakers.get(source_id)
            return circuit_breaker.state if circuit_breaker else None

    def get_available_sources(self, routing_request) -> List[str]:
        """
        获取可用的数据源列表（公共接口）

        Args:
            routing_request: 路由请求对象，包含asset_type、data_type等信息

        Returns:
            List[str]: 可用数据源ID列表
        """
        try:
            asset_type = routing_request.asset_type
            data_type = getattr(routing_request, 'data_type', None)
            sources = self._get_available_sources(asset_type, data_type)
            # R275 修复：健康检测未在 TET 主链路生效——熔断过滤此前只存在于
            # route_request（仅 deprecated GUI 使用），TET failover 走本方法时
            # 仍会把熔断/不健康的插件纳入候选尝试。此处统一过滤 can_execute。
            healthy_sources = [
                sid for sid in sources
                if self.circuit_breakers.get(sid) is not None
                and self.circuit_breakers[sid].peek_can_execute()
            ]
            if healthy_sources:
                return healthy_sources
            if sources:
                logger.warning(f"数据源 {sources} 全部处于熔断状态，TET failover 将快速失败")
            return healthy_sources
        except Exception as e:
            logger.error(f"获取可用数据源失败: {e}")
            self.last_routing_error = str(e)
            return []

    def get_prioritized_sources(self, routing_request) -> List[str]:
        """R286 修复1：获取按"健康度 + 质量画像"排序的数据源候选列表

        与 get_available_sources（仅熔断过滤、默认源恒第一）不同：
        候选源按 健康度(health_score/success_rate/response_time) 与
        DataQualityRiskManager.get_source_risk_profile 近 7 天平均质量分
        加权排序，质量/健康度高者优先尝试——failover 不再是"顺序碰运气"，
        而是"优先使用被验证过的优质数据源"。

        Args:
            routing_request: 路由请求对象，包含asset_type、data_type等信息

        Returns:
            List[str]: 按质量/健康度降序的可用数据源ID列表
        """
        try:
            asset_type = routing_request.asset_type
            data_type = getattr(routing_request, 'data_type', None)
            sources = self._get_available_sources(asset_type, data_type)
            healthy_sources = [
                sid for sid in sources
                if self.circuit_breakers.get(sid) is not None
                and self.circuit_breakers[sid].peek_can_execute()
            ]
            if not healthy_sources:
                if sources:
                    logger.warning(f"数据源 {sources} 全部处于熔断状态，TET failover 将快速失败")
                return healthy_sources

            # 各源近 7 天平均质量分（0-1），无画像记0不给中性分
            quality_scores = self._get_source_quality_scores()

            def sort_key(source_id: str) -> Tuple[float, float]:
                metric = self.metrics.get(source_id, DataSourceMetrics())
                # 健康度：health_score + success_rate + 响应时间（与 HealthBasedRoutingStrategy 同构）
                _speed = (max(0.0, 1.0 - metric.avg_response_time_ms / 10000.0)
                          if metric.total_requests > 0
                          and metric.avg_response_time_ms > 0 else 0.0)
                health = (metric.health_score * 0.4
                          + metric.success_rate * 0.4 + _speed * 0.2)
                # 无质量画像不给中性0.5参与排序,未知排实测之后
                quality = quality_scores.get(source_id, 0.0)
                # 综合分：健康度为主(0.6)，质量画像为辅(0.4)；tie-break 用健康度
                return (health * 0.6 + quality * 0.4, health)

            prioritized = sorted(healthy_sources, key=sort_key, reverse=True)
            if prioritized != healthy_sources:
                logger.debug(f"R286 数据源质量加权排序: {prioritized}")
            return prioritized
        except Exception as e:
            logger.error(f"获取优先级数据源失败: {e}")
            self.last_routing_error = str(e)
            return []

    def _get_source_quality_scores(self) -> Dict[str, float]:
        """R286 修复1：各数据源近 7 天平均质量分（0-1 归一化）

        数据来源：DataQualityRiskManager.get_source_risk_profile 聚合的
        risk_history（由 EnhancedDataQualityMonitor.monitor_data_quality
        在 TET 主链路按真实数据源写入）。无画像/评估失败 → 不入表,排序记0。
        """
        scores: Dict[str, float] = {}
        try:
            from core.data_quality_risk_manager import DataQualityRiskManager
            risk_manager = getattr(self, '_quality_manager', None)
            if risk_manager is None:
                risk_manager = DataQualityRiskManager()
                self._quality_manager = risk_manager
            for sid in self.data_sources:
                try:
                    profile = risk_manager.get_source_risk_profile(sid, days=7)
                    avg = profile.get('average_quality_score')
                    if avg is not None:
                        import math as _m
                        if _m.isfinite(float(avg)): scores[sid] = max(0.0, min(1.0, float(avg)))
                except Exception as source_error:
                    logger.debug(f"获取数据源 {sid} 质量画像失败: {source_error}")
        except Exception as e:
            logger.debug(f"初始化质量画像管理器失败: {e}")
        return scores

    def _get_available_sources(self, asset_type: AssetType,
                               data_type: Optional[DataType] = None) -> List[str]:
        """获取支持指定资产类型（及数据能力）的数据源

        R275：原实现仅按 asset_type 过滤，导致"仅实时"插件（如 level2）被列入
        历史 K 线候选、以及"仅历史"插件进入实时行情候选，逐一尝试失败后不仅
        浪费 per_source_timeout，还被误记失败而熔断。此处增加数据能力维度过滤。
        """
        available = []

        # 首先尝试使用配置的优先级
        if asset_type in self.asset_priorities:
            for sid in self.asset_priorities[asset_type]:
                if sid not in self.data_sources:
                    continue
                if not _plugin_enabled(self.data_sources[sid]):
                    continue
                try:
                    if asset_type not in self.data_sources[sid].get_plugin_info().supported_asset_types:
                        continue
                except Exception:
                    continue
                if data_type is None or self._supports_data_type(sid, data_type):
                    available.append(sid)

        # 然后检查其他支持该资产类型的数据源
        for source_id, adapter in self.data_sources.items():
            if source_id not in available:
                if not _plugin_enabled(adapter):
                    continue
                try:
                    logger.debug(f"正在检查数据源 {source_id} 的插件信息...")
                    plugin_info = adapter.get_plugin_info()
                    logger.debug(f"数据源 {source_id} 插件信息获取成功，支持的资产类型: {plugin_info.supported_asset_types}")
                    if asset_type in plugin_info.supported_asset_types:
                        if data_type is not None and not self._supports_data_type(source_id, data_type):
                            logger.debug(f"数据源 {source_id} 不支持数据类型 {data_type}，跳过")
                            continue
                        available.append(source_id)
                        logger.debug(f"数据源 {source_id} 支持资产类型 {asset_type}")
                except Exception as e:
                    # R280 修复：部分注册对象并非完整插件实现（如 Level2Config/MiniQMTConfig
                    # 配置类、CryptoSentimentPlugin/ExordeSentimentPlugin 缺 plugin_info），
                    # get_plugin_info 抛 AttributeError。此类源无法确认支持该资产类型 → 跳过。
                    # 此前此处打印完整 traceback + 适配器类型调试信息，每次请求刷屏 ERROR。
                    logger.debug(f"数据源 {source_id} 无法获取插件信息（视为不支持，跳过）: {e}")

        return available

    def _supports_data_type(self, source_id: str, data_type: DataType) -> bool:
        """判断数据源是否声明支持指定数据类型

        无法确认支持时 fail-closed 返回 False，与资产类型分支一致，
        未知源不纳入可用集（此前 fail-open 会把未知源当支持）。
        """
        try:
            adapter = self.data_sources.get(source_id)
            if adapter is None:
                return False
            plugin_info = adapter.get_plugin_info()
            supported = getattr(plugin_info, 'supported_data_types', None)
            if not supported:
                return False
            if data_type in supported:
                return True
            # 兼容字符串声明（如 'historical_kline'）
            return any(str(dt).lower() == data_type.value.lower()
                       or (isinstance(dt, str) and dt.lower() == data_type.value.lower())
                       for dt in supported)
        except Exception:
            return False

    def has_data_source(self, source_id: str) -> bool:
        """
        检查是否存在指定的数据源

        Args:
            source_id: 数据源ID

        Returns:
            bool: 数据源是否存在
        """
        return source_id in self.data_sources

    def _update_health_score(self, source_id: str) -> None:
        """更新健康分数"""
        metrics = self.metrics[source_id]
        circuit_breaker = self.circuit_breakers[source_id]

        # 基于成功率和熔断器状态计算健康分数
        success_rate_score = (metrics.ema_success_rate if metrics.ema_success_rate is not None
                              else metrics.success_rate)

        # 熔断器状态影响
        if circuit_breaker.state == CircuitBreakerState.OPEN:
            circuit_breaker_score = 0.0
        elif circuit_breaker.state == CircuitBreakerState.HALF_OPEN:
            circuit_breaker_score = 0.5
        else:
            circuit_breaker_score = 1.0

        # 响应时间: 无成功样本记0, 失败不更新均值恒0不得满分
        response_time_score = (max(0, 1 - metrics.avg_response_time_ms / 10000)
                               if metrics.successful_requests > 0 else 0.0)
        metrics.health_score = (
            success_rate_score * 0.5 +
            circuit_breaker_score * 0.3 +
            response_time_score * 0.2
        )
        if metrics.total_requests > 0 and metrics.successful_requests == 0:
            metrics.health_score = min(metrics.health_score, 0.1)

    def _start_health_check(self) -> None:
        """启动健康检查线程"""
        if self._health_check_thread and self._health_check_thread.is_alive():
            return

        self._health_check_stop_event.clear()
        self._health_check_thread = threading.Thread(
            target=self._health_check_worker,
            name="DataSourceRouter-HealthCheck",
            daemon=True
        )
        self._health_check_thread.start()
        logger.info("健康检查线程已启动")

    def _health_check_worker(self) -> None:
        """健康检查工作线程"""
        while not self._health_check_stop_event.wait(self.health_check_interval):
            try:
                # 快照后锁外探测: health_check 是网络调用 (最长10s),
                # 持锁逐个探测堵死全部路由/注册/记录
                with self._lock:
                    snapshot = list(self.data_sources.items())
                if True:
                    for source_id, adapter in snapshot:
                        try:
                            # 执行健康检查
                            start_time = time.time()
                            health_result = adapter.health_check()
                            response_time = (time.time() - start_time) * 1000

                            # 记录结果（R283: 标记为健康检查来源，成功不清零真实请求的连续失败计数）
                            self.record_request_result(
                                source_id,
                                health_result.is_healthy,
                                response_time,
                                health_result.message,
                                from_health_check=True
                            )

                            # 触发健康状态变化事件
                            if self.on_source_health_changed:
                                self.on_source_health_changed(source_id, health_result.is_healthy)

                        except Exception as e:
                            logger.error(f"数据源 {source_id} 健康检查失败: {str(e)}")
                            self.record_request_result(source_id, False, 0, str(e), from_health_check=True)

            except Exception as e:
                logger.error(f"健康检查工作线程异常: {str(e)}")

    def stop_health_check(self) -> bool:
        """停止健康检查; join后查活,仍活返False保留引用。"""
        if self._health_check_thread:
            self._health_check_stop_event.set()
            self._health_check_thread.join(timeout=5)
            if self._health_check_thread.is_alive():
                logger.error("健康检查线程超时未停止,保留引用")
                return False
            self._health_check_thread = None
            logger.info("健康检查线程已停止")
        return True

    def shutdown(self) -> bool:
        """关闭路由器: 先逐源disconnect查回执,失败保留该源返False。"""
        logger.info("DataSourceRouter正在关闭...")
        _ok = self.stop_health_check()
        with self._lock:
            for _sid, _src in list(self.data_sources.items()):
                _disc = getattr(_src, 'disconnect', None)
                try:
                    if callable(_disc) and _disc() is False:
                        logger.error(f"数据源断开未确认,保留: {_sid}")
                        _ok = False
                        continue
                except Exception as e:
                    logger.error(f"数据源断开异常,保留: {_sid}: {e}")
                    _ok = False
                    continue
                del self.data_sources[_sid]
                self.metrics.pop(_sid, None)
                self.circuit_breakers.pop(_sid, None)
        if not _ok:
            logger.error("DataSourceRouter关闭未完成")
            return False
        logger.info("DataSourceRouter已关闭")
        return True


# 导出的公共接口
__all__ = [
    'DataSourceRouter',
    'RoutingStrategy',
    'CircuitBreakerState',
    'CircuitBreakerConfig',
    'RoutingRequest',
    'DataSourceMetrics',
    'IRoutingStrategy',
    'PriorityRoutingStrategy',
    'RoundRobinRoutingStrategy',
    'WeightedRoundRobinRoutingStrategy',
    'HealthBasedRoutingStrategy',
    'CircuitBreaker'
]
