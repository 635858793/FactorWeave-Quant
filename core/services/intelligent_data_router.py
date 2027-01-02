"""
智能数据路由器

提供智能数据源选择、负载均衡、故障转移等功能。
根据数据质量、响应时间、可用性等因素智能选择最优数据源。

作者: FactorWeave-Quant增强团队
版本: 1.0
日期: 2025-09-21
"""

import asyncio
from core.cache_freshness import is_fresh_age
import threading
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any, Tuple, Union
from dataclasses import dataclass, field
from enum import Enum
import pandas as pd

from loguru import logger
from core.plugin_types import AssetType, DataType
from core.data_source_extensions import IDataSourcePlugin, HealthCheckResult
from core.tet_data_pipeline import StandardQuery, StandardData

logger = logger.bind(module=__name__)


class RoutingStrategy(Enum):
    """路由策略"""
    QUALITY_FIRST = "quality_first"        # 质量优先
    SPEED_FIRST = "speed_first"            # 速度优先
    BALANCED = "balanced"                  # 平衡策略
    ROUND_ROBIN = "round_robin"            # 轮询
    FAILOVER = "failover"                  # 故障转移
    COST_OPTIMIZED = "cost_optimized"      # 成本优化


@dataclass
class DataSourceMetrics:
    """数据源性能指标"""
    plugin_id: str

    # 性能指标
    avg_response_time: float = 0.0      # 平均响应时间(秒)
    success_rate: float = 0.0           # 成功率(零样本未知,不满分)
    data_quality_score: float = 0.0     # 数据质量分数(零样本未知)
    availability: float = 0.0           # 可用性(零样本未知)

    # 统计信息
    total_requests: int = 0
    successful_requests: int = 0
    failed_requests: int = 0

    # 时间信息
    last_request_time: Optional[datetime] = None
    last_success_time: Optional[datetime] = None
    last_failure_time: Optional[datetime] = None

    # 健康状态
    is_healthy: bool = False  # 未探活不假设健康
    health_check_time: Optional[datetime] = None

    # 负载信息
    current_load: int = 0               # 当前并发请求数
    max_concurrent_requests: int = 10   # 最大并发请求数

    # 成本信息（可选）
    cost_per_request: float = 0.0       # 每请求成本
    quality_measured: bool = False      # 质量分是否真测过
    response_time_measured: bool = False  # avg_response_time=0 未测/真极速之分
    rate_limit: Optional[int] = None    # 速率限制（请求/分钟）

    def update_metrics(self, response_time: float, success: bool, quality_score: float = None):
        """更新性能指标: NaN/负/越界拒绝污染EMA (迭代112)"""
        import math as _m
        if isinstance(response_time,bool) or not isinstance(response_time,(int,float)) or not _m.isfinite(response_time) or response_time<0:
            response_time = None
        if quality_score is not None and (isinstance(quality_score,bool) or not isinstance(quality_score,(int,float)) or not _m.isfinite(quality_score) or not 0<=quality_score<=1):
            quality_score = None
        from core.bool_parsing import strict_bool as _sb
        success = _sb(success)
        self.total_requests += 1
        self.last_request_time = datetime.now()

        if success:
            self.successful_requests += 1
            self.last_success_time = datetime.now()

            # 更新平均响应时间（指数移动平均）
            alpha = 0.1  # 平滑因子
            if response_time is not None:
                if not self.response_time_measured:
                    self.avg_response_time = response_time
                else:
                    self.avg_response_time = alpha * response_time + (1 - alpha) * self.avg_response_time
                self.response_time_measured = True

            # 更新数据质量分数
            if quality_score is not None:
                if not self.quality_measured:
                    self.data_quality_score = quality_score  # 首测直赋,不被先行失败稀释
                else:
                    self.data_quality_score = alpha * quality_score + (1 - alpha) * self.data_quality_score
                self.quality_measured = True
        else:
            self.failed_requests += 1
            self.last_failure_time = datetime.now()

        # 更新成功率
        self.success_rate = self.successful_requests / self.total_requests if self.total_requests > 0 else 0.0


@dataclass
class RoutingRule:
    """路由规则"""
    data_type: DataType
    asset_type: AssetType
    preferred_sources: List[str] = field(default_factory=list)
    fallback_sources: List[str] = field(default_factory=list)
    strategy: RoutingStrategy = RoutingStrategy.BALANCED

    # 条件配置
    min_quality_score: float = 0.8
    max_response_time: float = 5.0
    min_success_rate: float = 0.95

    # 权重配置
    quality_weight: float = 0.4
    speed_weight: float = 0.3
    availability_weight: float = 0.3


class IntelligentDataRouter:
    """
    智能数据路由器

    提供智能数据源选择功能：
    - 基于性能指标的智能路由
    - 负载均衡和故障转移
    - 动态健康检查
    - 路由规则配置
    - 性能监控和优化
    """

    def __init__(self):
        # 数据源管理
        self.registered_plugins: Dict[str, IDataSourcePlugin] = {}
        self.plugin_metrics: Dict[str, DataSourceMetrics] = {}

        # 路由配置
        self.routing_rules: Dict[Tuple[DataType, AssetType], RoutingRule] = {}
        self.default_strategy = RoutingStrategy.BALANCED

        # 监控状态
        self._monitoring_active = False
        self._monitor_thread = None
        self._stop_event = threading.Event()
        self._lock = threading.RLock()
        self._pending_tokens: Dict[str, str] = {}
        self._last_route_token = None

        # 性能统计
        self.routing_stats = {
            'total_routes': 0,
            'successful_routes': 0,
            'failed_routes': 0,
            'avg_routing_time': 0.0
        }

        logger.info("智能数据路由器初始化完成")

    def register_plugin(self, plugin_id: str, plugin: IDataSourcePlugin) -> Dict[str, Any]:
        """注册数据源插件;重复注册不重置指标,回执明示duplicate。"""
        try:
            if not isinstance(plugin_id, str) or not plugin_id.strip() or plugin is None:
                return {'success': False, 'plugin_id': plugin_id,
                        'error': 'plugin_id须非空字符串且plugin非None'}
            with self._lock:
                _existing = self.registered_plugins.get(plugin_id)
                if _existing is not None:
                    return {'success': _existing is plugin, 'plugin_id': plugin_id,
                            'duplicate': True,
                            'error': None if _existing is plugin else 'plugin_id已注册其他插件,拒绝覆盖重置指标'}
                self.registered_plugins[plugin_id] = plugin
                self.plugin_metrics[plugin_id] = DataSourceMetrics(plugin_id=plugin_id)
            logger.info(f"数据源插件已注册: {plugin_id}")
            return {'success': True, 'plugin_id': plugin_id, 'duplicate': False, 'error': None}
        except Exception as e:
            logger.error(f"注册数据源插件失败: {plugin_id}, {e}")
            return {'success': False, 'plugin_id': plugin_id, 'error': str(e)}

    def unregister_plugin(self, plugin_id: str) -> Dict[str, Any]:
        """注销数据源插件;未知id回执明示,不假成功。"""
        try:
            with self._lock:
                _known = plugin_id in self.registered_plugins
                self.registered_plugins.pop(plugin_id, None)
                self.plugin_metrics.pop(plugin_id, None)
                self._pending_tokens = {t: pid for t, pid in self._pending_tokens.items()
                                        if pid != plugin_id}
            if _known:
                logger.info(f"数据源插件已注销: {plugin_id}")
            return {'success': _known, 'plugin_id': plugin_id,
                    'error': None if _known else 'plugin_id未注册'}
        except Exception as e:
            logger.error(f"注销数据源插件失败: {plugin_id}, {e}")
            return {'success': False, 'plugin_id': plugin_id, 'error': str(e)}

    def begin_request(self, plugin_id: str):
        """预留负载并签发一次性上报令牌;未知插件返None。"""
        import uuid as _uuid
        with self._lock:
            if plugin_id not in self.plugin_metrics:
                return None
            _token = _uuid.uuid4().hex
            self._pending_tokens[_token] = plugin_id
            self.plugin_metrics[plugin_id].current_load += 1
            return _token

    def add_routing_rule(self, data_type: DataType, asset_type: AssetType, rule: RoutingRule):
        """添加路由规则"""
        try:
            key = (data_type, asset_type)
            self.routing_rules[key] = rule

            logger.info(f"路由规则已添加: {data_type.value} - {asset_type.value}")

        except Exception as e:
            logger.error(f"添加路由规则失败: {e}")

    def start_monitoring(self):
        """启动健康监控"""
        try:
            if self._monitoring_active:
                logger.warning("数据路由监控已在运行")
                return
            if self._monitor_thread is not None and self._monitor_thread.is_alive():
                logger.error("数据路由监控旧线程未停止,拒绝双开")
                return
            self._stop_event.clear()
            self._monitoring_active = True
            self._monitor_thread = threading.Thread(target=self._monitoring_loop, daemon=True)
            self._monitor_thread.start()

            logger.info("数据路由监控已启动")

        except Exception as e:
            logger.error(f"启动数据路由监控失败: {e}")

    def stop_monitoring(self) -> bool:
        """停止健康监控; stop_event中断等待,join后查活,仍活返False保留引用。"""
        self._monitoring_active = False
        self._stop_event.set()
        if self._monitor_thread:
            self._monitor_thread.join(timeout=5)
            if self._monitor_thread.is_alive():
                logger.error("数据路由监控线程超时未停止,保留引用拒绝重启双开")
                return False
            self._monitor_thread = None
        logger.info("数据路由监控已停止")
        return True

    def _monitoring_loop(self):
        """监控循环"""
        while self._monitoring_active:
            try:
                # 执行健康检查
                self._perform_health_checks()

                # 更新可用性指标
                self._update_availability_metrics()

                # 清理过期统计
                self._cleanup_old_stats()

                # 等待下一轮检查
                self._stop_event.wait(30)  # 每30秒检查一次

            except Exception as e:
                logger.error(f"路由监控循环异常: {e}")
                self._stop_event.wait(10)

    async def route_data_request(self, query: StandardQuery) -> Tuple[str, IDataSourcePlugin]:
        """
        智能路由数据请求

        Args:
            query: 标准查询对象

        Returns:
            Tuple[str, IDataSourcePlugin]: (插件ID, 插件实例)

        Raises:
            Exception: 无可用数据源时抛出异常
        """
        start_time = time.time()

        try:
            # 获取路由规则
            rule = self._get_routing_rule(query.data_type, query.asset_type)

            # 获取候选数据源
            candidates = self._get_candidate_plugins(query, rule)

            if not candidates:
                raise Exception(f"无可用数据源: {query.data_type.value} - {query.asset_type.value}")

            # 迭代112: 筛选复核+取对象+负载预留同临界区, 防并发超限/换对象串绑
            with self._lock:
                candidates = [c for c in candidates if self._is_plugin_suitable(c, query, rule)]
                if not candidates:
                    raise Exception(f"无可用数据源: {query.data_type.value} - {query.asset_type.value}")
                selected_plugin_id = self._select_optimal_plugin(candidates, rule)
                selected_plugin = self.registered_plugins[selected_plugin_id]
                self._last_route_token = self.begin_request(selected_plugin_id)

            # 更新统计
            routing_time = time.time() - start_time
            self._update_routing_stats(True, routing_time)

            logger.debug(f"数据请求路由完成: {selected_plugin_id} (耗时: {routing_time:.3f}s)")
            return selected_plugin_id, selected_plugin

        except Exception as e:
            routing_time = time.time() - start_time
            self._update_routing_stats(False, routing_time)
            logger.error(f"数据请求路由失败: {e}")
            raise

    def report_request_result(self, plugin_id: str, response_time: float, success: bool,
                              quality_score: float = None, request_token: str = None) -> Dict[str, Any]:
        """报告请求结果;带令牌一次性消费,无令牌须有未结负载,
        重复上报不重复计指标/扣他人负载。"""
        try:
            with self._lock:
                metrics = self.plugin_metrics.get(plugin_id)
                if metrics is None:
                    return {'success': False, 'plugin_id': plugin_id, 'error': 'plugin_id未注册'}
                if request_token is not None:
                    if self._pending_tokens.get(request_token) != plugin_id:
                        return {'success': False, 'plugin_id': plugin_id,
                                'duplicate': True, 'error': '上报令牌无效/已消费/与插件不符'}
                    del self._pending_tokens[request_token]
                elif metrics.current_load <= 0:
                    return {'success': False, 'plugin_id': plugin_id,
                            'duplicate': True, 'error': '无未结请求负载,拒绝无令牌重复上报'}
                metrics.update_metrics(response_time, success, quality_score)
                metrics.current_load = max(0, metrics.current_load - 1)
                logger.debug(f"请求结果已记录: {plugin_id} - 成功: {success}")
                return {'success': True, 'plugin_id': plugin_id, 'error': None}
        except Exception as e:
            logger.error(f"报告请求结果失败: {plugin_id}, {e}")
            return {'success': False, 'plugin_id': plugin_id, 'error': str(e)}

    def _get_routing_rule(self, data_type: DataType, asset_type: AssetType) -> RoutingRule:
        """获取路由规则"""
        key = (data_type, asset_type)

        if key in self.routing_rules:
            return __import__('copy').deepcopy(self.routing_rules[key])

        # 返回默认规则
        return RoutingRule(
            data_type=data_type,
            asset_type=asset_type,
            strategy=self.default_strategy
        )

    def _get_candidate_plugins(self, query: StandardQuery, rule: RoutingRule) -> List[str]:
        """获取候选插件列表"""
        candidates = []

        with self._lock:
            # 首先检查首选数据源
            for plugin_id in rule.preferred_sources:
                if self._is_plugin_suitable(plugin_id, query, rule):
                    candidates.append(plugin_id)

            # 如果首选数据源不够，检查所有注册的插件
            if len(candidates) < 2:
                for plugin_id in self.registered_plugins.keys():
                    if plugin_id not in candidates and self._is_plugin_suitable(plugin_id, query, rule):
                        candidates.append(plugin_id)

            # 最后检查备用数据源
            for plugin_id in rule.fallback_sources:
                if plugin_id not in candidates and self._is_plugin_suitable(plugin_id, query, rule):
                    candidates.append(plugin_id)

        return candidates

    @staticmethod
    def _capability_ok(plugin, query) -> bool:
        """能力互核:声明的data/asset types须含查询类型;未知/未声明
        fail-closed不suitable(不冒充支持)。"""
        try:
            _info = getattr(plugin, 'plugin_info', None)
            if callable(_info):
                _info = _info()
            if _info is None and hasattr(plugin, 'get_plugin_info'):
                _info = plugin.get_plugin_info()
            if _info is None:
                return False
            def _get(name):
                return _info.get(name) if isinstance(_info, dict) else getattr(_info, name, None)
            def _norm(v):
                return str(getattr(v, 'value', getattr(v, 'name', v))).strip().lower()
            _dts = _get('supported_data_types')
            _caps = _get('capabilities') or {}
            if not _dts and isinstance(_caps, dict):
                _dts = _caps.get('data_types') or _caps.get('supported_data_types')
            if not _dts:
                return False
            if _norm(query.data_type) not in {_norm(x) for x in _dts} and \
                    str(getattr(query.data_type, 'name', '')).lower() not in {_norm(x) for x in _dts}:
                return False
            _ats = _get('supported_asset_types')
            if _ats and _norm(query.asset_type) not in {_norm(x) for x in _ats} and \
                    str(getattr(query.asset_type, 'name', '')).lower() not in {_norm(x) for x in _ats}:
                return False
            return True
        except Exception:
            return False

    # 未测质量/响应时间的探索配额:配额内给予机会,超配额仍未测
    # 不得继续过 min_quality/max_response_time 门冒充已达标
    EXPLORATION_QUOTA = 10

    @staticmethod
    def _response_time_known(metrics) -> bool:
        import math as _m
        if getattr(metrics, 'response_time_measured', False):
            return True
        _avg = getattr(metrics, 'avg_response_time', None)
        return (isinstance(_avg, (int, float)) and not isinstance(_avg, bool)
                and _m.isfinite(_avg) and _avg > 0)

    @staticmethod
    def _quality_known(metrics) -> bool:
        # 真测标记或显式非零分(手工注入的已测分)才算已知;默认0=未测
        if getattr(metrics, 'quality_measured', False):
            return True
        _q = getattr(metrics, 'data_quality_score', None)
        import math as _m
        return (isinstance(_q, (int, float)) and not isinstance(_q, bool)
                and _m.isfinite(_q) and _q > 0)

    def _is_plugin_suitable(self, plugin_id: str, query: StandardQuery, rule: RoutingRule) -> bool:
        """检查插件是否适合处理查询(未测指标只在探索配额内放行)。"""
        try:
            if plugin_id not in self.registered_plugins:
                return False
            plugin = self.registered_plugins[plugin_id]
            if not self._capability_ok(plugin, query):
                return False
            metrics = self.plugin_metrics.get(plugin_id)
            if not metrics:
                return True  # 新插件，给予机会
            import math as _m
            _total = metrics.total_requests
            if isinstance(_total, bool) or not isinstance(_total, int) or _total < 0:
                return False
            if _total == 0:
                return True  # 零样本显式探索配额,不冒充已达标
            from core.bool_parsing import strict_bool as _sb_suit
            if not _sb_suit(metrics.is_healthy):
                return False
            _exploring = _total < self.EXPLORATION_QUOTA
            # 质量门:真测过按分判;未测超配额不 suitable(降级披露见报告)
            if self._quality_known(metrics):
                _q = metrics.data_quality_score
                if isinstance(_q, bool) or not isinstance(_q, (int, float)) \
                        or not _m.isfinite(_q) or not 0 <= _q <= 1 \
                        or _q < rule.min_quality_score:
                    return False
            elif rule.min_quality_score > 0 and not _exploring:
                self._note_unsuitable(plugin_id, 'quality_unmeasured_over_quota')
                return False
            # 响应时间门:avg=0 未知不得当极速过门
            if self._response_time_known(metrics):
                _avg = metrics.avg_response_time
                if isinstance(_avg, bool) or not isinstance(_avg, (int, float)) \
                        or not _m.isfinite(_avg) or _avg < 0 \
                        or _avg > rule.max_response_time:
                    return False
            elif not _exploring:
                self._note_unsuitable(plugin_id, 'response_time_unmeasured_over_quota')
                return False
            _sr = metrics.success_rate
            if isinstance(_sr, bool) or not isinstance(_sr, (int, float)) \
                    or not _m.isfinite(_sr) or not 0 <= _sr <= 1 \
                    or _sr < rule.min_success_rate:
                return False
            if metrics.current_load >= metrics.max_concurrent_requests:
                return False
            return True
        except Exception as e:
            logger.error(f"检查插件适用性失败: {plugin_id}, {e}")
            return False

    def _note_unsuitable(self, plugin_id, reason):
        try:
            if not hasattr(self, 'last_unsuitable_reasons'):
                self.last_unsuitable_reasons = {}
            self.last_unsuitable_reasons[plugin_id] = reason
        except Exception:
            pass

    def _select_optimal_plugin(self, candidates: List[str], rule: RoutingRule) -> str:
        """选择最优插件"""
        try:
            if not candidates:
                raise Exception("无候选插件")

            if len(candidates) == 1:
                return candidates[0]

            strategy = rule.strategy

            if strategy == RoutingStrategy.QUALITY_FIRST:
                return self._select_by_quality(candidates)

            elif strategy == RoutingStrategy.SPEED_FIRST:
                return self._select_by_speed(candidates)

            elif strategy == RoutingStrategy.BALANCED:
                return self._select_by_balanced_score(candidates, rule)

            elif strategy == RoutingStrategy.ROUND_ROBIN:
                return self._select_by_round_robin(candidates)

            elif strategy == RoutingStrategy.FAILOVER:
                return self._select_by_failover(candidates)

            elif strategy == RoutingStrategy.COST_OPTIMIZED:
                return self._select_by_cost(candidates)

            else:
                # 默认使用平衡策略
                return self._select_by_balanced_score(candidates, rule)

        except Exception as e:
            logger.error(f"选择最优插件失败: {e}")
            return candidates[0]  # 返回第一个候选插件

    def _select_by_quality(self, candidates: List[str]) -> str:
        """按质量选择"""
        best_plugin = candidates[0]
        best_score = 0.0

        with self._lock:
            for plugin_id in candidates:
                metrics = self.plugin_metrics.get(plugin_id)
                if metrics and metrics.data_quality_score > best_score:
                    best_score = metrics.data_quality_score
                    best_plugin = plugin_id

        return best_plugin

    def _select_by_speed(self, candidates: List[str]) -> str:
        """按速度选择"""
        best_plugin = candidates[0]
        best_time = float('inf')

        with self._lock:
            for plugin_id in candidates:
                metrics = self.plugin_metrics.get(plugin_id)
                if metrics and metrics.total_requests > 0 and self._response_time_known(metrics) and metrics.avg_response_time < best_time:
                    best_time = metrics.avg_response_time
                    best_plugin = plugin_id

        return best_plugin

    def _select_by_balanced_score(self, candidates: List[str], rule: RoutingRule) -> str:
        """按平衡分数选择"""
        best_plugin = candidates[0]
        best_score = -1.0

        with self._lock:
            for plugin_id in candidates:
                metrics = self.plugin_metrics.get(plugin_id)
                if not metrics:
                    continue

                # 计算综合分数:未测质量/响应时间记0,不以avg=0冒充极速
                quality_score = (metrics.data_quality_score * rule.quality_weight
                                 if self._quality_known(metrics) else 0.0)
                speed_score = ((1.0 / (1.0 + metrics.avg_response_time)) * rule.speed_weight
                               if self._response_time_known(metrics) else 0.0)

                # 可用性分数
                availability_score = metrics.success_rate * rule.availability_weight

                total_score = quality_score + speed_score + availability_score

                if total_score > best_score:
                    best_score = total_score
                    best_plugin = plugin_id

        return best_plugin

    def _select_by_round_robin(self, candidates: List[str]) -> str:
        """轮询选择"""
        # 简单的轮询实现
        current_time = int(time.time())
        index = current_time % len(candidates)
        return candidates[index]

    def _select_by_failover(self, candidates: List[str]) -> str:
        """故障转移选择"""
        # 选择成功率最高的
        best_plugin = candidates[0]
        best_success_rate = 0.0

        with self._lock:
            for plugin_id in candidates:
                metrics = self.plugin_metrics.get(plugin_id)
                if metrics and metrics.success_rate > best_success_rate:
                    best_success_rate = metrics.success_rate
                    best_plugin = plugin_id

        return best_plugin

    def _select_by_cost(self, candidates: List[str]) -> str:
        """按成本选择"""
        best_plugin = candidates[0]
        best_cost = float('inf')

        with self._lock:
            for plugin_id in candidates:
                metrics = self.plugin_metrics.get(plugin_id)
                if metrics and metrics.total_requests > 0 and metrics.cost_per_request < best_cost:
                    best_cost = metrics.cost_per_request
                    best_plugin = plugin_id

        return best_plugin

    def _perform_health_checks(self):
        """执行健康检查:兼容同步/协程health_check,strict_bool核
        is_healthy,无论成败更新health_check_time。"""
        from core.bool_parsing import strict_bool as _sb
        with self._lock:
            _items = list(self.registered_plugins.items())
        for plugin_id, plugin in _items:
            try:
                _res = plugin.health_check()
                import inspect as _ins
                if _ins.isawaitable(_res):
                    from utils.async_utils import run_async_blocking
                    _res = run_async_blocking(_res)
                _healthy_raw = (_res.get('is_healthy') if isinstance(_res, dict)
                                else getattr(_res, 'is_healthy', None))
                _healthy = _sb(_healthy_raw)
                _msg = (_res.get('message') if isinstance(_res, dict)
                        else getattr(_res, 'message', ''))
                with self._lock:
                    if plugin_id in self.plugin_metrics:
                        self.plugin_metrics[plugin_id].is_healthy = _healthy
                        self.plugin_metrics[plugin_id].health_check_time = datetime.now()
                if not _healthy:
                    logger.warning(f"插件健康检查失败: {plugin_id} - {_msg}")
            except Exception as e:
                logger.error(f"插件健康检查异常: {plugin_id}, {e}")
                with self._lock:
                    if plugin_id in self.plugin_metrics:
                        self.plugin_metrics[plugin_id].is_healthy = False
                        self.plugin_metrics[plugin_id].health_check_time = datetime.now()

    def _update_availability_metrics(self):
        """更新可用性指标"""
        try:
            current_time = datetime.now()

            with self._lock:
                for plugin_id, metrics in self.plugin_metrics.items():
                    # 计算最近1小时的可用性
                    if metrics.last_request_time:
                        time_diff = (current_time - metrics.last_request_time).total_seconds()

                        # 如果超过1小时没有请求，重置一些指标
                        if not is_fresh_age(time_diff, 3600):
                            metrics.current_load = 0

        except Exception as e:
            logger.error(f"更新可用性指标失败: {e}")

    def _cleanup_old_stats(self):
        """清理过期统计"""
        try:
            # 这里可以添加清理逻辑，比如清理过期的性能统计
            pass
        except Exception as e:
            logger.error(f"清理过期统计失败: {e}")

    def _update_routing_stats(self, success: bool, routing_time: float):
        """更新路由统计"""
        try:
            self.routing_stats['total_routes'] += 1

            if success:
                self.routing_stats['successful_routes'] += 1
            else:
                self.routing_stats['failed_routes'] += 1

            # 更新平均路由时间
            total_routes = self.routing_stats['total_routes']
            current_avg = self.routing_stats['avg_routing_time']
            self.routing_stats['avg_routing_time'] = (current_avg * (total_routes - 1) + routing_time) / total_routes

        except Exception as e:
            logger.error(f"更新路由统计失败: {e}")

    def get_plugin_metrics(self, plugin_id: str = None) -> Union[DataSourceMetrics, Dict[str, DataSourceMetrics]]:
        """获取插件性能指标"""
        try:
            with self._lock:
                if plugin_id:
                    return __import__('copy').deepcopy(self.plugin_metrics.get(plugin_id))
                else:
                    return __import__('copy').deepcopy(self.plugin_metrics)

        except Exception as e:
            logger.error(f"获取插件性能指标失败: {e}")
            self.last_error = str(e)
            return {'error': str(e), 'degraded': True} if not plugin_id else None

    def get_routing_stats(self) -> Dict[str, Any]:
        """获取路由统计"""
        try:
            stats = self.routing_stats.copy()

            # 计算成功率
            total_routes = stats['total_routes']
            if total_routes > 0:
                stats['success_rate'] = stats['successful_routes'] / total_routes
                stats['failure_rate'] = stats['failed_routes'] / total_routes
            else:
                # 无路由样本成功率未知,不得假零
                stats['success_rate'] = None
                stats['failure_rate'] = None

            return stats

        except Exception as e:
            logger.error(f"获取路由统计失败: {e}")
            return {'error': str(e), 'degraded': True}

    def generate_routing_report(self) -> Dict[str, Any]:
        """生成路由报告"""
        try:
            report = {
                'generated_at': datetime.now().isoformat(),
                'routing_statistics': self.get_routing_stats(),
                'plugin_metrics': {},
                'routing_rules_count': len(self.routing_rules),
                'registered_plugins_count': len(self.registered_plugins)
            }

            # 添加插件指标
            with self._lock:
                for plugin_id, metrics in self.plugin_metrics.items():
                    report['plugin_metrics'][plugin_id] = {
                        'avg_response_time': metrics.avg_response_time,
                        'success_rate': metrics.success_rate,
                        'data_quality_score': metrics.data_quality_score,
                        'availability': metrics.availability,
                        'total_requests': metrics.total_requests,
                        'sample_count': metrics.total_requests,
                        'measured': metrics.total_requests > 0,
                        'quality_measured': self._quality_known(metrics),
                        'response_time_measured': self._response_time_known(metrics),
                        'exploration_quota': self.EXPLORATION_QUOTA,
                        'degraded': bool(metrics.total_requests >= self.EXPLORATION_QUOTA
                                         and (not self._quality_known(metrics)
                                              or not self._response_time_known(metrics))),
                        'current_load': metrics.current_load,
                        'is_healthy': metrics.is_healthy,
                        'last_request_time': metrics.last_request_time.isoformat() if metrics.last_request_time else None
                    }

            return report

        except Exception as e:
            logger.error(f"生成路由报告失败: {e}")
            return {'error': f'生成报告失败: {e}'}

    def cleanup(self):
        """清理资源"""
        try:
            self.stop_monitoring()
            with self._lock:
                self.registered_plugins.clear()
                self.plugin_metrics.clear()
                self._pending_tokens.clear()
                self.routing_rules.clear()
            logger.info("智能数据路由器资源清理完成")
        except Exception as e:
            logger.error(f"资源清理失败: {e}")
