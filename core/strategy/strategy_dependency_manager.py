"""
策略依赖关系管理器

提供策略之间的依赖关系管理、依赖解析和拓扑排序功能
"""

from typing import Dict, List, Set, Optional, Tuple
from dataclasses import dataclass, field
from enum import Enum
from loguru import logger
import threading


class DependencyType(Enum):
    """依赖类型"""
    REQUIRED = "required"      # 必需依赖
    OPTIONAL = "optional"      # 可选依赖
    CONFLICT = "conflict"      # 冲突依赖


@dataclass
class StrategyDependency:
    """策略依赖定义"""
    strategy_name: str
    dependency_name: str
    dependency_type: DependencyType
    version_requirement: Optional[str] = None
    description: str = ""


def _parse_version(v):
    try:
        if isinstance(v, str) and len(v.strip()) > 256:
            return None
        s=str(v).strip().lstrip('v')
        if not s or any(not p.isdigit() for p in s.split('.')):
            return None
        return tuple(int(p) for p in s.split('.'))
    except Exception:
        return None

def _valid_requirement(requirement) -> bool:
    """版本要求格式:非空、子句 op+数字版本;空要求不通过。"""
    if not isinstance(requirement, str) or not requirement.strip() \
            or len(requirement) > 256:
        return False
    for _clause in requirement.split(','):
        _clause = _clause.strip()
        if not _clause:
            return False
        _rest = _clause
        for _op in ('>=', '<=', '==', '!=', '~=', '>', '<'):
            if _clause.startswith(_op):
                _rest = _clause[len(_op):]
                break
        if _parse_version(_rest) is None:
            return False
    return True


def _version_satisfies(version, requirement):
    """支持 >=,<=,>,<,==,!=,~= 与逗号组合;未知格式fail-closed。"""
    ver=_parse_version(version)
    if ver is None: return False
    if requirement is None or not str(requirement).strip():
        return False
    for clause in str(requirement).split(','):
        clause=clause.strip()
        if not clause: return False
        op='=='; rest=clause
        for cand in ('>=','<=','==','!=','~=','>','<'):
            if clause.startswith(cand): op=cand; rest=clause[len(cand):]; break
        req=_parse_version(rest)
        if req is None: return False
        n=max(len(ver),len(req)); a=ver+(0,)*(n-len(ver)); b=req+(0,)*(n-len(req))
        ok={'>=':a>=b,'<=':a<=b,'>':a>b,'<':a<b,'==':a==b,'!=':a!=b,'~=':a>=b and a[:max(1,len(req)-1)]==b[:max(1,len(req)-1)]}[op]
        if not ok: return False
    return True

@dataclass
class StrategyDependencyGraph:
    """策略依赖图"""
    
    def __init__(self):
        self._dependencies: Dict[str, List[StrategyDependency]] = {}
        self._reverse_dependencies: Dict[str, List[StrategyDependency]] = {}
        self._lock = threading.RLock()
    
    def add_dependency(self, dependency: StrategyDependency,
                       replace: bool = False):
        """添加依赖关系;同三元组异要求默认拒绝,显式 replace 才替换"""
        dependency=__import__('copy').deepcopy(dependency)
        if isinstance(dependency.dependency_type,str):
            try: dependency.dependency_type=DependencyType(dependency.dependency_type.strip().lower())
            except Exception: raise ValueError(f'未知dependency_type: {dependency.dependency_type}')
        if not isinstance(dependency.dependency_type,DependencyType):
            raise ValueError(f'dependency_type须枚举/合法字符串: {dependency.dependency_type!r}')
        if not isinstance(dependency.strategy_name,str) or not dependency.strategy_name.strip() or not isinstance(dependency.dependency_name,str) or not dependency.dependency_name.strip():
            raise ValueError('依赖名须非空字符串')
        dependency.strategy_name=dependency.strategy_name.strip(); dependency.dependency_name=dependency.dependency_name.strip()
        if len(dependency.strategy_name) > 256 or len(dependency.dependency_name) > 256:
            raise ValueError('依赖名超256上限')
        if dependency.version_requirement is not None \
                and not _valid_requirement(dependency.version_requirement):
            raise ValueError(
                f'version_requirement格式非法/为空: {dependency.version_requirement!r}')
        if dependency.strategy_name == dependency.dependency_name:
            raise ValueError('策略不得依赖自身')
        if not isinstance(dependency.description or '', str) or len(dependency.description or '') > 1024:
            raise ValueError('description须限长字符串')
        with self._lock:
            # iter213:幂等/替换判定在容量检查前,满64相同重加不误杀;
            # 容量只约束新三元组
            _existing = [d for d in self._dependencies.get(
                             dependency.strategy_name, [])
                         if d.dependency_name == dependency.dependency_name
                         and d.dependency_type == dependency.dependency_type]
            if _existing:
                _old = _existing[0]
                if (_old.version_requirement == dependency.version_requirement
                        and (_old.description or '') == (dependency.description or '')):
                    return  # 完全相同幂等
                from core.bool_parsing import strict_bool as _sb_dep
                if not _sb_dep(replace):
                    raise ValueError(
                        '同依赖已存在且要求不同,拒绝静默替换(显式replace=True)')
            else:
                if len(self._dependencies)>=4096 and dependency.strategy_name not in self._dependencies:
                    raise ValueError('依赖图超4096上限')
                if len(self._dependencies.get(dependency.strategy_name,[]))>=64:
                    raise ValueError('单策略依赖超64上限')
                if len(self._reverse_dependencies)>=16384 and dependency.dependency_name not in self._reverse_dependencies:
                    raise ValueError('反向依赖图超16384上限')
            if dependency.strategy_name not in self._dependencies:
                self._dependencies[dependency.strategy_name] = []
            self._dependencies[dependency.strategy_name]=[d for d in self._dependencies[dependency.strategy_name] if not (d.dependency_name==dependency.dependency_name and d.dependency_type==dependency.dependency_type)]
            self._dependencies[dependency.strategy_name].append(dependency)
            
            if dependency.dependency_name not in self._reverse_dependencies:
                self._reverse_dependencies[dependency.dependency_name] = []
            self._reverse_dependencies[dependency.dependency_name]=[d for d in self._reverse_dependencies[dependency.dependency_name] if not (d.strategy_name==dependency.strategy_name and d.dependency_type==dependency.dependency_type)]
            self._reverse_dependencies[dependency.dependency_name].append(dependency)
            
            logger.debug(f"添加依赖: {dependency.strategy_name} -> {dependency.dependency_name}")
    
    def remove_dependency(self, strategy_name: str, dependency_name: str) -> bool:
        """移除依赖关系;返回是否真存在并移除(不存在返 False 回执)"""
        strategy_name=strategy_name.strip() if isinstance(strategy_name,str) else strategy_name
        dependency_name=dependency_name.strip() if isinstance(dependency_name,str) else dependency_name
        with self._lock:
            _existed = any(
                d.dependency_name == dependency_name
                for d in self._dependencies.get(strategy_name, []))
            if strategy_name in self._dependencies:
                self._dependencies[strategy_name] = [
                    dep for dep in self._dependencies[strategy_name]
                    if dep.dependency_name != dependency_name
                ]
            
            if dependency_name in self._reverse_dependencies:
                self._reverse_dependencies[dependency_name] = [
                    dep for dep in self._reverse_dependencies[dependency_name]
                    if dep.strategy_name != strategy_name
                ]
            # 空键删除,墓碑不占容量
            if strategy_name in self._dependencies and not self._dependencies[strategy_name]:
                del self._dependencies[strategy_name]
            if dependency_name in self._reverse_dependencies and not self._reverse_dependencies[dependency_name]:
                del self._reverse_dependencies[dependency_name]
            
            logger.debug(f"移除依赖: {strategy_name} -> {dependency_name}")
            return bool(_existed)
    
    def get_dependencies(self, strategy_name: str) -> List[StrategyDependency]:
        """获取策略的所有依赖"""
        with self._lock:
            _n=strategy_name.strip() if isinstance(strategy_name,str) else strategy_name
            return __import__('copy').deepcopy(self._dependencies.get(_n, []))
    
    def get_dependents(self, strategy_name: str) -> List[StrategyDependency]:
        """获取依赖该策略的所有策略"""
        with self._lock:
            _n=strategy_name.strip() if isinstance(strategy_name,str) else strategy_name
            return __import__('copy').deepcopy(self._reverse_dependencies.get(_n, []))
    
    def has_circular_dependency(self) -> Optional[List[str]]:
        """迭代DFS检测循环依赖(长链不递归崩溃)"""
        with self._lock:
            _deps_snapshot = {k: list(v) for k, v in self._dependencies.items()}
        visited=set()
        for root in list(_deps_snapshot.keys()):
            if root in visited: continue
            stack=[(root,iter(_deps_snapshot.get(root,[])))]
            path=[root]; onpath={root}
            while stack:
                node,it=stack[-1]
                advanced=False
                for dep in it:
                    if dep.dependency_type==DependencyType.CONFLICT: continue
                    nxt=dep.dependency_name
                    if nxt in onpath:
                        return path[path.index(nxt):]
                    if nxt not in visited and nxt not in onpath:
                        stack.append((nxt,iter(_deps_snapshot.get(nxt,[]))))
                        path.append(nxt); onpath.add(nxt); advanced=True; break
                if not advanced:
                    visited.add(node); onpath.discard(node); path.pop(); stack.pop()
        return None

    def topological_sort(self) -> Tuple[bool, List[str]]:
        """拓扑排序
        
        Returns:
            Tuple[bool, List[str]]: (是否成功, 排序后的策略名称列表)
        """
        # 边 strategy->dependency:依赖先执行,入度=未满足依赖数;CONFLICT非执行边
        with self._lock:
            _deps_snapshot = {k: list(v) for k, v in self._dependencies.items()}
        nodes = set(_deps_snapshot.keys())
        for deps in _deps_snapshot.values():
            for dep in deps:
                if dep.dependency_type != DependencyType.CONFLICT:
                    nodes.add(dep.dependency_name)
        in_degree = {n: 0 for n in nodes}
        dependents = {n: [] for n in nodes}
        for strategy, deps in _deps_snapshot.items():
            for dep in deps:
                if dep.dependency_type == DependencyType.CONFLICT:
                    continue
                if dep.dependency_name in in_degree and strategy in in_degree:
                    in_degree[strategy] += 1
                    dependents[dep.dependency_name].append(strategy)
        from collections import deque as _dq
        queue = _dq(sorted([n for n, d in in_degree.items() if d == 0]))
        result = []
        while queue:
            current = queue.popleft()
            result.append(current)
            for nxt in dependents.get(current, []):
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    queue.append(nxt)
        
        if len(result) != len(in_degree):
            logger.error("拓扑排序失败：存在循环依赖")
            return False, []
        
        return True, result
    
    def _version_errors(self, strategy_names, versions):
        """版本真校验(iter216):相关依赖带 version_requirement 时
        必须有版本表且版本满足;无版本表/缺版本/格式非法一律报错,
        不得以 validate 名义假通过。CONFLICT/缺席依赖不核版本
        (缺席已由必需/冲突规则处理)。versions: {name: version}。"""
        _errs = []
        _set = set(strategy_names)
        with self._lock:
            _deps = {k: list(v) for k, v in self._dependencies.items()}
        for _s in strategy_names:
            for _dep in _deps.get(_s, []):
                if not _dep.version_requirement:
                    continue
                if _dep.dependency_type == DependencyType.CONFLICT:
                    continue
                if _dep.dependency_name not in _set:
                    continue
                if not _valid_requirement(_dep.version_requirement):
                    _errs.append(
                        f"策略 {_s} 依赖版本要求格式非法: "
                        f"{_dep.version_requirement!r}")
                    continue
                if not isinstance(versions, dict):
                    _errs.append(
                        f"策略 {_s} 依赖 {_dep.dependency_name} 带版本要求 "
                        f"{_dep.version_requirement},未提供版本表无法校验"
                        "(请传 versions 或走 Manager.validate_strategies)")
                    continue
                _ver = versions.get(_dep.dependency_name)
                if _ver is None or not _version_satisfies(
                        _ver, _dep.version_requirement):
                    _errs.append(
                        f"策略 {_s} 依赖版本不满足: "
                        f"{_dep.dependency_name} {_ver} !~ "
                        f"{_dep.version_requirement}")
        return _errs

    def get_execution_order(self, strategy_names: List[str],
                            versions: Optional[Dict[str, str]] = None) -> Tuple[bool, List[str]]:
        """获取策略执行顺序;带版本要求的依赖须传 versions 真校验,
        无版本表时拒绝出序(不假通过)。Manager 入口自动传版本表。"""
        if isinstance(strategy_names,(str,bytes)) or not isinstance(strategy_names,(list,tuple)) or any(not isinstance(x,str) or not x for x in strategy_names):
            return False, []
        # 空集执行请求=未评估/失败,不得报成功空序;重复拒绝静默统一
        # 成单份执行;规模封顶防物化
        if not strategy_names or len(strategy_names) > 10000:
            return False, []
        strategy_names=[x.strip() for x in strategy_names]
        if any(not x or len(x) > 256 for x in strategy_names): return False, []
        if len(set(strategy_names)) != len(strategy_names):
            return False, []
        if self._version_errors(strategy_names, versions):
            return False, []
        with self._lock:
            _deps={k:list(v) for k,v in self._dependencies.items()}
        for strategy in strategy_names:
            for dep in _deps.get(strategy, []):
                if dep.dependency_type==DependencyType.REQUIRED and dep.dependency_name.strip() not in strategy_names:
                    return False, []
                if dep.dependency_type==DependencyType.CONFLICT and dep.dependency_name in strategy_names:
                    return False, []
        relevant_graph = StrategyDependencyGraph()
        for strategy in strategy_names:
            relevant_graph._dependencies.setdefault(strategy, [])
            for dep in _deps.get(strategy, []):
                if dep.dependency_name.strip() in strategy_names:
                    relevant_graph.add_dependency(dep)
        ok, order = relevant_graph.topological_sort()
        # 孤立策略也须在执行序中
        if ok:
            for n in strategy_names:
                if n not in order:
                    order.append(n)
        return ok, order
    
    def validate_dependencies(self, strategy_names: List[str],
                              versions: Optional[Dict[str, str]] = None) -> Tuple[bool, List[str]]:
        """验证依赖关系(含版本:带 version_requirement 须传 versions
        真校验,无版本表报错不假通过;Manager 自动传版本表)。

        Returns: (是否有效, 错误消息列表)"""
        if isinstance(strategy_names,(str,bytes)) or not isinstance(strategy_names,(list,tuple)) or any(not isinstance(x,str) or not x.strip() for x in strategy_names):
            return False, ['strategy_names须list[str]']
        if not strategy_names:
            return False, ['空集执行请求未评估,拒绝报验证成功']
        if len(strategy_names) > 10000:
            return False, ['strategy_names超10000上限拒绝物化']
        strategy_names=[x.strip() for x in strategy_names]
        if any(len(x) > 256 for x in strategy_names):
            return False, ['策略名超256上限']
        if len(set(strategy_names)) != len(strategy_names):
            return False, ['策略名重复拒绝静默去重']
        errors = []
        strategy_set = set(strategy_names)
        
        with self._lock:
            _deps_snapshot = {k: list(v) for k, v in self._dependencies.items()}
        for strategy in strategy_names:
            for dep in _deps_snapshot.get(strategy, []):
                if dep.dependency_name not in strategy_set:
                    if dep.dependency_type == DependencyType.REQUIRED:
                        errors.append(f"策略 {strategy} 缺少必需依赖: {dep.dependency_name}")
                    else:
                        logger.warning(f"策略 {strategy} 缺少可选依赖: {dep.dependency_name}")
                
                if dep.dependency_type == DependencyType.CONFLICT:
                    if dep.dependency_name in strategy_set:
                        errors.append(f"策略 {strategy} 与 {dep.dependency_name} 存在冲突")
        
        errors.extend(self._version_errors(strategy_names, versions))
        _ok,_order = self.get_execution_order(strategy_names, versions=versions)
        # get_execution_order同时核必需/冲突,此处只取环信号:相关子图拓扑失败且无其它错误时报环
        if not _ok and not errors:
            # 区分缺依赖与环:缺依赖已在errors,故此处为环/冲突
            errors.append('相关子图存在循环依赖或冲突')
        
        return len(errors) == 0, errors
    
    def get_dependency_tree(self, strategy_name: str, level: int = 0) -> List[Tuple[int, str]]:
        """获取依赖树
        
        Args:
            strategy_name: 策略名称
            level: 当前层级
            
        Returns:
            List[Tuple[int, str]]: (层级, 策略名称) 列表
        """
        if not isinstance(strategy_name, str) or not strategy_name.strip() \
                or len(strategy_name.strip()) > 256:
            raise ValueError(f'strategy_name须非空字符串: {strategy_name!r}')
        if isinstance(level, bool) or not isinstance(level, int) \
                or not (0 <= level <= 1000):
            raise ValueError(f'level须0..1000整数: {level!r}')
        strategy_name = strategy_name.strip()
        # 迭代展开防长链爆栈;全局已展开集合防菱形指数物化;
        # 结果/栈双封顶,超限显式截断标记不无界物化
        _seen = set()
        result=[]; _stack=[(level,strategy_name,False)]
        while _stack:
            if len(result) >= 20000:
                result.append((level, f"{strategy_name} (超限截断)"))
                break
            _lv,_name,_is_conflict=_stack.pop()
            if _is_conflict:
                # 冲突边不进执行依赖树展开:仅标注 conflict 叶节点,
                # 不展开其子树、不占用已展开集合(真依赖仍可展开)
                result.append((_lv,f"{_name} (conflict)")); continue
            if _name in _seen:
                result.append((_lv,f"{_name} (已展开/循环)")); continue
            _seen.add(_name)
            if len(_seen)>10000:
                result.append((_lv,f"{_name} (超限截断)")); continue
            result.append((_lv,_name))
            for dep in reversed(self._dependencies.get(_name, [])):
                if len(_stack) >= 20000:
                    break
                _dtype = getattr(dep.dependency_type, 'value',
                                 dep.dependency_type)
                _stack.append((_lv+1,dep.dependency_name,
                               str(_dtype).strip().lower() == 'conflict'))
        return result
    
    def clear(self):
        """清空依赖图"""
        with self._lock:
            self._dependencies.clear()
            self._reverse_dependencies.clear()
            logger.debug("依赖图已清空")


class StrategyDependencyManager:
    """策略依赖管理器"""
    
    def __init__(self):
        self.graph = StrategyDependencyGraph()
        self._strategy_versions: Dict[str, str] = {}
        self._lock = threading.RLock()
    
    def register_strategy(self, strategy_name: str, version: str = "1.0.0",
                          replace: bool = False):
        """注册策略
        
        Args:
            strategy_name: 策略名称
            version: 策略版本
        """
        if isinstance(strategy_name,str): strategy_name=strategy_name.strip()
        if not isinstance(strategy_name,str) or not strategy_name or len(strategy_name)>256:
            raise ValueError('strategy_name须非空字符串')
        if not isinstance(version,str) or len(version.strip()) > 256 \
                or _parse_version(version) is None:
            raise ValueError(f'version须数字版本格式(如1.2.3)且≤256: {version!r:.80}')
        version = version.strip()
        with self._lock:
            if strategy_name not in self._strategy_versions and len(self._strategy_versions)>=10000:
                raise ValueError('策略注册表已达上限10000')
            _old_ver = self._strategy_versions.get(strategy_name)
            if _old_ver is not None and _old_ver != version:
                from core.bool_parsing import strict_bool as _sb_reg
                if not _sb_reg(replace):
                    raise ValueError(
                        f'策略已注册 {_old_ver},拒绝静默改版/降级为 {version}'
                        '(显式replace=True)')
            self._strategy_versions[strategy_name] = version
            logger.debug(f"注册策略: {strategy_name} v{version}")
    
    def add_dependency(self, strategy_name: str, dependency_name: str,
                   dependency_type: DependencyType = DependencyType.REQUIRED,
                   version_requirement: Optional[str] = None,
                   description: str = "", replace: bool = False):
        """添加策略依赖
        
        Args:
            strategy_name: 策略名称
            dependency_name: 依赖的策略名称
            dependency_type: 依赖类型
            version_requirement: 版本要求
            description: 依赖描述
        """
        dependency = StrategyDependency(
            strategy_name=strategy_name,
            dependency_name=dependency_name,
            dependency_type=dependency_type,
            version_requirement=version_requirement,
            description=description
        )
        self.graph.add_dependency(dependency, replace=replace)

    def remove_strategy(self, strategy_name: str) -> bool:
        """移除策略及其依赖关系
        
        Args:
            strategy_name: 策略名称
        """
        strategy_name=strategy_name.strip() if isinstance(strategy_name,str) else strategy_name
        with self._lock:
            deps = self.graph.get_dependencies(strategy_name)
            _dependents_pre = self.graph.get_dependents(strategy_name)
            # graph-only(未注册版本但有依赖边)同样算存在:边被清掉
            # 却返False会让调用方误判没删掉
            _existed = (strategy_name in self._strategy_versions
                        or bool(deps) or bool(_dependents_pre))
            for dep in deps:
                self.graph.remove_dependency(strategy_name, dep.dependency_name)
            
            dependents = self.graph.get_dependents(strategy_name)
            for dep in dependents:
                self.graph.remove_dependency(dep.strategy_name, strategy_name)
            
            if strategy_name in self._strategy_versions:
                del self._strategy_versions[strategy_name]
            
            logger.info(f"移除策略: {strategy_name}")
            return bool(_existed)

    def get_execution_order(self, strategy_names: List[str]) -> Tuple[bool, List[str]]:
        """获取策略执行顺序
        
        Args:
            strategy_names: 需要执行的策略名称列表
            
        Returns:
            Tuple[bool, List[str]]: (是否成功, 执行顺序列表)
        """
        valid, errors = self.validate_strategies(strategy_names)
        if not valid:
            logger.error(f"依赖验证失败: {errors}")
            return False, []
        return self.graph.get_execution_order(
            strategy_names, versions=dict(self._strategy_versions))
    
    def validate_strategies(self, strategy_names: List[str]) -> Tuple[bool, List[str]]:
        """验证策略依赖关系
        
        Args:
            strategy_names: 策略名称列表
            
        Returns:
            Tuple[bool, List[str]]: (是否有效, 错误消息列表)
        """
        # 类型门前置:不可哈希/非str元素不得进 set/dict 查找崩溃;
        # 重复策略名报错披露,不静默去重冒充完整验证
        if isinstance(strategy_names, (str, bytes)) \
                or not isinstance(strategy_names, (list, tuple)) \
                or any(not isinstance(s, str) or not s.strip()
                       for s in strategy_names):
            return False, ['strategy_names须list[str]非空字符串']
        if not strategy_names:
            return False, ['空集执行请求未评估,拒绝报验证成功']
        if len(strategy_names) > 10000:
            return False, ['strategy_names超10000上限拒绝物化']
        strategy_names = [s.strip() for s in strategy_names]
        if any(len(s) > 256 for s in strategy_names):
            return False, ['策略名超256上限']
        _seen, _dups = set(), []
        for _s in strategy_names:
            if _s in _seen and _s not in _dups:
                _dups.append(_s)
            _seen.add(_s)
        if _dups:
            return False, [f'策略名重复拒绝静默去重: {_dups}']
        valid, errors = self.graph.validate_dependencies(
            strategy_names, versions=dict(self._strategy_versions))
        # 策略本身须已注册:幽灵策略不得进执行序
        if isinstance(strategy_names,(list,tuple)):
            for _s in strategy_names:
                if _s not in self._strategy_versions:
                    errors.append(f"策略未注册: {_s}")
        if not valid and errors and 'list[str]' in errors[0]:
            return valid, errors
        # 版本要求真校验:未知版本fail-closed不默认通过
        for _s in strategy_names:
            for _dep in self.graph.get_dependencies(_s):
                if _dep.version_requirement is not None \
                        and not _valid_requirement(_dep.version_requirement):
                    errors.append(f"策略 {_s} 依赖版本要求格式非法: {_dep.version_requirement!r}")
                elif _dep.version_requirement:
                    # 版本只核参与本次执行的依赖:REQUIRED 缺席已由图校验
                    # 报缺失、OPTIONAL 缺席合法、CONFLICT 缺席合法/在集
                    # 已报冲突,三者都不再因版本重复判失败
                    if _dep.dependency_type == DependencyType.CONFLICT:
                        continue
                    if _dep.dependency_name not in strategy_names:
                        continue
                    _ver=self._strategy_versions.get(_dep.dependency_name)
                    if _ver is None or not _version_satisfies(_ver, _dep.version_requirement):
                        errors.append(f"策略 {_s} 依赖版本不满足: {_dep.dependency_name} {_ver} !~ {_dep.version_requirement}")
        errors = list(dict.fromkeys(errors))
        return len(errors)==0, errors
    
    def get_dependency_tree(self, strategy_name: str) -> List[Tuple[int, str]]:
        """获取策略依赖树
        
        Args:
            strategy_name: 策略名称
            
        Returns:
            List[Tuple[int, str]]: (层级, 策略名称) 列表
        """
        return self.graph.get_dependency_tree(strategy_name)
    
    def has_circular_dependency(self) -> Optional[List[str]]:
        """检测循环依赖
        
        Returns:
            Optional[List[str]]: 如果存在循环依赖，返回循环中的策略名称列表；否则返回None
        """
        return self.graph.has_circular_dependency()
    
    def get_all_strategies(self) -> List[str]:
        """获取所有注册的策略"""
        return list(self._strategy_versions.keys())
    
    def get_strategy_version(self, strategy_name: str) -> Optional[str]:
        """获取策略版本
        
        Args:
            strategy_name: 策略名称
            
        Returns:
            Optional[str]: 策略版本，如果策略不存在则返回None
        """
        return self._strategy_versions.get(strategy_name.strip() if isinstance(strategy_name,str) else strategy_name)
    
    def clear(self):
        """清空所有策略和依赖关系"""
        self.graph.clear()
        with self._lock:
            self._strategy_versions.clear()
            logger.info("策略依赖管理器已清空")


def get_strategy_dependency_manager() -> StrategyDependencyManager:
    """获取策略依赖管理器单例"""
    if not hasattr(get_strategy_dependency_manager, '_instance'):
        get_strategy_dependency_manager._instance = StrategyDependencyManager()
    return get_strategy_dependency_manager._instance
