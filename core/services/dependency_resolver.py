"""
服务依赖解析器

实现服务依赖关系管理和循环依赖检测
"""

import threading
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional, Set, Type
from loguru import logger

from .base_service import BaseService
from ..containers import ServiceContainer, get_service_container
from ..events import EventBus, get_event_bus


def _node_name(node) -> str:
    return getattr(node, "__name__", None) or str(node)


def _normalize_deps(deps):
    """字符串是单个依赖,不是字符迭代;非迭代单值同理。"""
    if deps is None:
        return []
    if isinstance(deps, (str, bytes)) or not hasattr(deps, "__iter__"):
        return [deps]
    return list(deps)


class DependencyType(Enum):
    """依赖类型"""
    REQUIRED = "required"
    OPTIONAL = "optional"
    WEAK = "weak"


class ServiceState(Enum):
    """服务状态"""
    UNINITIALIZED = "uninitialized"
    INITIALIZING = "initializing"
    INITIALIZED = "initialized"
    FAILED = "failed"


@dataclass
class ServiceNode:
    """服务节点"""
    service_type: Type
    service_name: str
    dependencies: Set[Type]
    dependents: Set[Type]
    state: ServiceState = ServiceState.UNINITIALIZED
    initialization_order: int = -1


@dataclass
class CircularDependency:
    """循环依赖"""
    cycle_path: List[Type]
    severity: str = "ERROR"
    suggestion: str = ""


class DependencyResolver:
    """服务依赖解析器"""

    def __init__(self,
                 service_container: Optional[ServiceContainer] = None,
                 event_bus: Optional[EventBus] = None):
        """初始化依赖解析器"""
        self._service_container = service_container or get_service_container()
        # HVD-241-P1-B: event_bus or → is not None (EventBus __len__ falsy 陷阱, R240-P0-007)
        self._event_bus = event_bus if event_bus is not None else get_event_bus()

        self._dependency_graph: Dict[Type, ServiceNode] = {}
        self._lock = threading.RLock()

        logger.info("Dependency resolver initialized")

    def register_service(self,
                         service_type: Type,
                         dependencies: Optional[List[Type]] = None,
                         service_name: Optional[str] = None) -> None:
        """注册服务及其依赖;重注册以新依赖集为准(旧边同步撤销)。"""
        with self._lock:
            node = self._dependency_graph.get(service_type)
            if node is None:
                node = ServiceNode(service_type=service_type,
                                   service_name=service_name or _node_name(service_type),
                                   dependencies=set(), dependents=set())
                self._dependency_graph[service_type] = node
            elif service_name:
                node.service_name = service_name
            if dependencies is not None:
                new_deps = set(_normalize_deps(dependencies))
                for old in list(node.dependencies - new_deps):
                    node.dependencies.discard(old)
                    old_node = self._dependency_graph.get(old)
                    if old_node is not None:
                        old_node.dependents.discard(service_type)
                for dep_type in new_deps:
                    self.add_dependency(service_type, dep_type)
            logger.debug(f"Service registered: {_node_name(service_type)}")

    def add_dependency(self, from_service: Type, to_service: Type) -> None:
        """添加服务依赖关系"""
        with self._lock:
            # 确保服务节点存在
            if from_service not in self._dependency_graph:
                self._dependency_graph[from_service] = ServiceNode(
                    service_type=from_service,
                    service_name=_node_name(from_service),
                    dependencies=set(),
                    dependents=set()
                )

            if to_service not in self._dependency_graph:
                self._dependency_graph[to_service] = ServiceNode(
                    service_type=to_service,
                    service_name=_node_name(to_service),
                    dependencies=set(),
                    dependents=set()
                )

            # 添加依赖关系
            self._dependency_graph[from_service].dependencies.add(to_service)
            self._dependency_graph[to_service].dependents.add(from_service)

            logger.debug(f"Dependency added: {_node_name(from_service)} -> {_node_name(to_service)}")

    def detect_circular_dependencies(self) -> List[CircularDependency]:
        """检测循环依赖"""
        with self._lock:
            return self._detect_circular_locked()

    def _detect_circular_locked(self) -> List[CircularDependency]:
        circular_deps = []
        visited = set()
        for root in list(self._dependency_graph.keys()):
            if root in visited:
                continue
            # 迭代 DFS:深链不爆栈;path/stack 同步维护
            path = [root]
            on_path = {root}
            iters = [iter(list(self._dependency_graph[root].dependencies)
                          if root in self._dependency_graph else [])]
            visited.add(root)
            while iters:
                advanced = False
                for dep in iters[-1]:
                    if dep in on_path:
                        cycle_path = path[path.index(dep):] + [dep]
                        circular_deps.append(CircularDependency(
                            cycle_path=cycle_path, severity="ERROR",
                            suggestion="Circular dependency: " + " -> ".join(
                                _node_name(x) for x in cycle_path)))
                        continue
                    if dep in visited:
                        continue
                    visited.add(dep)
                    path.append(dep); on_path.add(dep)
                    node = self._dependency_graph.get(dep)
                    iters.append(iter(list(node.dependencies) if node else []))
                    advanced = True
                    break
                if not advanced:
                    iters.pop()
                    on_path.discard(path.pop())
        return circular_deps

    def detect_cycles(self, dependencies: Dict[Any, Any]) -> List[List[Any]]:
        """检测任意依赖图 {node: deps} 中的环;字符串 deps 是单个节点,迭代不爆栈。"""
        if not isinstance(dependencies, dict):
            raise ValueError("dependencies须为dict")
        cycles: List[List[Any]] = []
        visited = set()
        for root in list(dependencies.keys()):
            if root in visited:
                continue
            path = [root]; on_path = {root}; visited.add(root)
            iters = [iter(_normalize_deps(dependencies.get(root)))]
            while iters:
                advanced = False
                for dep in iters[-1]:
                    if dep in on_path:
                        cycles.append(path[path.index(dep):] + [dep])
                        continue
                    if dep in visited:
                        continue
                    visited.add(dep)
                    path.append(dep); on_path.add(dep)
                    iters.append(iter(_normalize_deps(dependencies.get(dep))))
                    advanced = True
                    break
                if not advanced:
                    iters.pop()
                    on_path.discard(path.pop())
        return cycles

    def get_initialization_order(self) -> List[Type]:
        """获取初始化顺序（拓扑排序）:有环显式报错不静默截断"""
        with self._lock:
            return self._initialization_order_locked()

    def _initialization_order_locked(self) -> List[Type]:
        in_degree = defaultdict(int)

        # 计算入度
        for service_type in self._dependency_graph:
            in_degree[service_type] = len(self._dependency_graph[service_type].dependencies)

            # 初始化队列
        queue = deque([svc for svc in self._dependency_graph if in_degree[svc] == 0])
        order = []

        while queue:
            current = queue.popleft()
            order.append(current)

            if current in self._dependency_graph:
                for dependent in self._dependency_graph[current].dependents:
                    in_degree[dependent] -= 1
                    if in_degree[dependent] == 0:
                        queue.append(dependent)

        if len(order) != len(self._dependency_graph):
            _missing = [_node_name(t) for t in self._dependency_graph if t not in order]
            raise ValueError(f"依赖图有环/不可达,初始化顺序不完整: {_missing}")
        # 设置初始化顺序
        for i, service_type in enumerate(order):
            if service_type in self._dependency_graph:
                self._dependency_graph[service_type].initialization_order = i

        return order

    def has_circular_dependencies(self) -> bool:
        """检查是否存在循环依赖"""
        return len(self.detect_circular_dependencies()) > 0

    def get_service_status(self, service_type: Type) -> Dict[str, Any]:
        """获取服务状态(持锁快照,不返活引用)"""
        with self._lock:
            node = self._dependency_graph.get(service_type)
            if not node:
                return {'error': 'Service not found'}
            return {
                'service_name': node.service_name,
                'state': node.state.value,
                'initialization_order': node.initialization_order,
                'dependencies': sorted(_node_name(svc) for svc in node.dependencies),
                'dependents': sorted(_node_name(svc) for svc in node.dependents)
            }

    def export_dependency_graph(self) -> Dict[str, Any]:
        """导出依赖图"""
        with self._lock:
            return self._export_graph_locked()

    def _export_graph_locked(self) -> Dict[str, Any]:
        export_data = {
            'metadata': {
                'total_services': len(self._dependency_graph),
                'exported_at': datetime.now().isoformat()
            },
            'services': {},
            'circular_dependencies': []
        }

        # 导出服务信息
        for service_type, node in self._dependency_graph.items():
            export_data['services'][f"{service_type.__module__}.{service_type.__qualname__}"] = {
                'service_name': node.service_name,
                'state': node.state.value,
                'initialization_order': node.initialization_order,
                'dependencies': sorted(_node_name(svc) for svc in node.dependencies),
                'dependents': sorted(_node_name(svc) for svc in node.dependents)
            }

        # 导出循环依赖
        circular_deps = self._detect_circular_locked()
        for circular_dep in circular_deps:
            export_data['circular_dependencies'].append({
                'cycle_path': [_node_name(svc) for svc in circular_dep.cycle_path],
                'severity': circular_dep.severity,
                'suggestion': circular_dep.suggestion
            })

        return export_data


# 全局实例
_dependency_resolver: Optional[DependencyResolver] = None
_dependency_resolver_lock = threading.Lock()


def get_dependency_resolver() -> DependencyResolver:
    """获取依赖解析器实例"""
    global _dependency_resolver

    with _dependency_resolver_lock:
        if _dependency_resolver is None:
            _dependency_resolver = DependencyResolver()
        return _dependency_resolver
