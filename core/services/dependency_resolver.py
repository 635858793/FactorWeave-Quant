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


def _require_service_type(node, field='service_type'):
    if not isinstance(node, type):
        raise TypeError(f'{field}须为类型对象,拒绝字符串/实例节点: {node!r}')
    return node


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
        """注册服务及其依赖;重注册以新依赖集为准(旧边同步撤销)。

        iter224B:service_type/dependencies限定类型对象,字符串节点
        在注册期拒绝,不留到导出时崩。
        """
        _require_service_type(service_type)
        if service_name is not None and (not isinstance(service_name, str)
                                         or not service_name.strip()):
            raise TypeError(f'service_name须非空字符串或None: {service_name!r}')
        if dependencies is not None:
            for _dep in _normalize_deps(dependencies):
                _require_service_type(_dep, 'dependency')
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
        """添加服务依赖关系(iter224B:两端限定类型对象)"""
        _require_service_type(from_service, 'from_service')
        _require_service_type(to_service, 'to_service')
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
        # iter224B:同名类(module.qualname相同)导出键加唯一后缀,
        # 碰撞在metadata披露,不静默丢服务;字符串等非法节点
        # (绕过register直注入)导出不崩并披露。
        _keys = {}
        _used = {}
        _collisions = []
        _invalid = []
        for service_type in self._dependency_graph:
            if isinstance(service_type, type):
                _base = f"{service_type.__module__}.{service_type.__qualname__}"
            else:
                _base = str(service_type)
                _invalid.append(_base)
            if _base in _used:
                _n = _used[_base] + 1
                _used[_base] = _n
                _key = f"{_base}#{_n}"
                if _base not in _collisions:
                    _collisions.append(_base)
            else:
                _used[_base] = 1
                _key = _base
            _keys[service_type] = _key
        export_data = {
            'metadata': {
                'total_services': len(self._dependency_graph),
                'exported_at': datetime.now().isoformat(),
                'name_collisions': _collisions,
                'invalid_node_types': _invalid,
            },
            'services': {},
            'circular_dependencies': []
        }
        for service_type, node in self._dependency_graph.items():
            _key = _keys[service_type]
            export_data['services'][_key] = {
                'service_name': node.service_name,
                'state': node.state.value,
                'initialization_order': node.initialization_order,
                'identity_collision': _used.get(
                    _key.rsplit('#', 1)[0] if '#' in _key else _key, 1) > 1,
                'dependencies': sorted(_node_name(svc) for svc in node.dependencies),
                'dependency_keys': sorted(_keys.get(svc, _node_name(svc))
                                          for svc in node.dependencies),
                'dependents': sorted(_node_name(svc) for svc in node.dependents),
                'dependent_keys': sorted(_keys.get(svc, _node_name(svc))
                                         for svc in node.dependents)
            }
        circular_deps = self._detect_circular_locked()
        for circular_dep in circular_deps:
            export_data['circular_dependencies'].append({
                'cycle_path': [_node_name(svc) for svc in circular_dep.cycle_path],
                'cycle_keys': [_keys.get(svc, _node_name(svc))
                               for svc in circular_dep.cycle_path],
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
