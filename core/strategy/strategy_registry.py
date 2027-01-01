from core.bool_parsing import strict_bool
from loguru import logger
#!/usr/bin/env python3
"""
策略注册器

提供线程安全的策略注册、发现和管理功能
集成数据库存储，使用系统统一组件
"""

import threading
import importlib
import inspect
from typing import Dict, List, Optional, Any, Type, Callable
from datetime import datetime
from pathlib import Path

# 使用系统统一组件
from core.system_adapters import get_config
from .base_strategy import BaseStrategy, StrategyType


def _valid_database_id(v):
    """database_id须真实非空非bool:"false"/0/None/失败dict不算persisted。
    dict回执须receipt_ok且含id/database_id,返回该id;否则返回None。"""
    if isinstance(v, dict):
        from core.bool_parsing import receipt_ok as _rok15
        if not _rok15(v, payload_ok=True):
            return None
        v = v.get('database_id', v.get('id'))
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return v if v > 0 else None
    if isinstance(v, str):
        _s = v.strip()
        return _s if _s and _s.lower() not in ('false', '0', 'none', 'null') else None
    return None


def _conflicting_strategy_names(rows):
    """同名多行(active+disabled双行或重复active)身份歧义集合:
    三读路径(get_class/metadata/list)统一fail-closed,不按行序放行。"""
    _seen = {}
    for _r in rows or []:
        if not isinstance(_r, dict):
            continue
        _n = _r.get('name')
        if _n is None:
            continue
        _seen.setdefault(_n, []).append(strict_bool(_r.get('is_active')))
    return {_n for _n, _acts in _seen.items()
            if len(_acts) > 1 or (any(_acts) and not all(_acts))}


class StrategyInfo:
    """策略信息类，用于封装策略基本信息"""

    def __init__(self, strategy_id: str, name: str, description: str = "",
                 category: str = "", author: str = "", version: str = "1.0.0"):
        self.strategy_id = strategy_id
        self.name = name
        self.description = description
        self.category = category
        self.author = author
        self.version = version

    def __repr__(self):
        return f"StrategyInfo(id={self.strategy_id}, name={self.name})"

class StrategyRegistry:
    """策略注册器"""

    def __init__(self):
        """初始化策略注册器"""
        self.logger = logger.bind(module=__name__)
        self.config = get_config()
        
        # 使用DatabaseService替代StrategyDatabaseManager
        self.database_service = None
        self._database_service_initialized = False
        
        # 线程安全的策略存储
        self._strategies: Dict[str, Type[BaseStrategy]] = {}
        self._metadata: Dict[str, Dict[str, Any]] = {}
        self._listeners: List[Callable] = []
        from collections import OrderedDict as _OD
        self._tombstones = _OD()  # 注销墓碑(有序有界):DB回载不得复活
        self.last_register_degraded = False
        self._lock = threading.RLock()

        self.logger.info("策略注册器初始化完成")

    def _ensure_database_service(self):
        """确保DatabaseService已初始化"""
        if self._database_service_initialized:
            return
            
        try:
            from core.containers.service_container import get_service_container
            from core.services.database_service import DatabaseService
            container = get_service_container()
            self.database_service = container.resolve(DatabaseService)
            if self.database_service is not None:
                self._database_service_initialized = True
                self.logger.info("成功获取DatabaseService")
        except Exception as e:
            self.logger.warning(f"无法获取DatabaseService: {e}")
            self.database_service = None

    def register(self, strategy_name: str, strategy_class: Type[BaseStrategy],
                 metadata: Optional[Dict[str, Any]] = None) -> bool:
        """
        注册策略

        Args:
            strategy_name: 策略名称
            strategy_class: 策略类
            metadata: 策略元数据

        Returns:
            是否注册成功
        """
        try:
            with self._lock:
                # 验证策略类
                if not issubclass(strategy_class, BaseStrategy):
                    raise ValueError(f"策略类必须继承自BaseStrategy: {strategy_class}")

                # 提取元数据
                if metadata is None:
                    metadata = self._extract_metadata(strategy_class)
                else:
                    metadata = __import__('copy').deepcopy(metadata)
                    # 如果提供了metadata但缺少strategy_type，尝试从策略类提取
                    if 'strategy_type' not in metadata:
                        extracted_metadata = self._extract_metadata(strategy_class)
                        metadata['strategy_type'] = extracted_metadata['strategy_type']

                # 确保元数据包含必要信息
                if not isinstance(strategy_name,str) or not strategy_name.strip():
                    raise ValueError('策略名须非空字符串')
                metadata['name'] = strategy_name  # 强制一致防注销查不到重启复活
                metadata['class_name'] = strategy_class.__name__
                metadata['module'] = strategy_class.__module__
                metadata.setdefault(
                    'registered_at', datetime.now().isoformat())

                prev_class = self._strategies.get(strategy_name)
                if prev_class is None and len(self._strategies) >= 1024:
                    self.logger.error("策略注册表容量上限1024,拒绝新注册")
                    return False
                if prev_class is not None and prev_class is not strategy_class:
                    self.logger.error(f"同名策略已注册不同类拒绝静默覆盖: {strategy_name}")
                    return False
                prev_meta = self._metadata.get(strategy_name)
                _was_tomb = strategy_name in self._tombstones
                self._strategies[strategy_name] = strategy_class
                self._metadata[strategy_name] = metadata
                self._tombstones.pop(strategy_name, None)
                try:
                    self._ensure_database_service()
                    if self.database_service:
                        _listed = self.database_service.list_strategies()
                        if _listed is None:
                            raise IOError('策略列表查询失败,禁用状态未知拒绝注册')
                        _same = [_i for _i in _listed if _i.get('name') == strategy_name]
                        if len(_same) > 1:
                            raise IOError('同名策略多行身份歧义,拒绝注册待清理')
                        for _info in _same:
                            from core.bool_parsing import strict_bool as _sb
                            try: _active = _sb(_info.get('is_active'))
                            except Exception: _active = False
                            if not _active:
                                raise IOError('策略已禁用,重注册不复活须显式启用')
                        strategy_id = _valid_database_id(
                            self.database_service.register_strategy(
                                strategy_class, metadata))
                        if strategy_id is None:
                            raise IOError("数据库注册未返回ID")
                        metadata['database_id'] = strategy_id
                        metadata['persisted'] = True
                        self.last_register_degraded = False
                    else:
                        if _was_tomb:
                            raise IOError('DB不可用且存在注销墓碑,禁用状态未知拒绝复活')
                        metadata['persisted'] = False
                        self.last_register_degraded = True
                        self.logger.warning("DatabaseService不可用，仅注册到内存(未持久化)")
                except Exception as e:
                    # DB可用但注册失败:回滚内存不假成功
                    if prev_class is None:
                        self._strategies.pop(strategy_name, None)
                        self._metadata.pop(strategy_name, None)
                        if _was_tomb:
                            self._tombstones[strategy_name] = True  # 回滚恢复墓碑防DB复活
                    else:
                        self._strategies[strategy_name] = prev_class
                        self._metadata[strategy_name] = prev_meta
                    self.logger.error(f"数据库注册失败已回滚: {e}")
                    return False

                # 通知监听器
                self._notify_listeners('register', strategy_name, metadata)

                self.logger.info(f"策略注册成功: {strategy_name}")
                return True

        except Exception as e:
            self.logger.error(f"策略注册失败 {strategy_name}: {e}")
            return False

    def unregister(self, strategy_name: str, for_reload: bool = False) -> bool:
        """
        注销策略

        Args:
            strategy_name: 策略名称

        Returns:
            是否注销成功
        """
        try:
            from core.bool_parsing import strict_bool as _sb
            if isinstance(for_reload, str) and for_reload.strip().lower() not in ('true','false','1','0','yes','no'):
                return False
            for_reload = _sb(for_reload)
            with self._lock:
                if strategy_name not in self._strategies:
                    if for_reload:
                        return False
                    # DB-only(重启后未回载)也须软删+墓碑,否则假失败后从DB复活
                    try:
                        self._ensure_database_service()
                        _found=False
                        if self.database_service:
                            for info in (self.database_service.list_strategies() or []):
                                if info.get('name') == strategy_name:
                                    _found=True
                                    if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(self.database_service.delete_strategy(info.get('id'))):
                                        raise IOError('数据库删除返回失败')
                        if not _found:
                            self.logger.warning(f"策略不存在: {strategy_name}")
                            return False
                        if len(self._tombstones) >= 8192 and strategy_name not in self._tombstones:
                            self.logger.error('策略墓碑容量耗尽,DB已删但墓碑未写')
                            return False
                        self._tombstones[strategy_name]=True
                        self._notify_listeners('unregister', strategy_name, {})
                        return True
                    except Exception as e:
                        self.logger.error(f"DB-only策略注销失败 {strategy_name}: {e}")
                        return False

                if (strategy_name not in self._tombstones
                        and len(self._tombstones) >= 8192):
                    # 墓碑容量耗尽fail-closed:拒绝注销,不静默遗忘终态身份
                    self.logger.error("策略墓碑容量耗尽(8192),拒绝注销防复活")
                    return False
                strategy_class = self._strategies.pop(strategy_name)
                metadata = self._metadata.pop(strategy_name)
                if for_reload:
                    # 热重载卸载只换类,不软删除DB active状态,否则重注册被禁用门拒
                    self._notify_listeners('unregister', strategy_name, metadata)
                    return True
                self._tombstones[strategy_name] = True
                try:
                    self._ensure_database_service()
                    database_id = _valid_database_id(metadata.get('database_id'))
                    if self.database_service:
                        if database_id is None:
                            # 无id时按名查DB,防删后从DB复活
                            for info in (self.database_service.list_strategies() or []):
                                if info.get('name') == strategy_name:
                                    database_id = info.get('id'); break
                        database_id = _valid_database_id(database_id)
                        if database_id is not None:
                            for info in (self.database_service.list_strategies() or []):
                                if str(info.get('id')) == str(database_id) and info.get('name') != strategy_name:
                                    raise IOError(f"数据库ID身份不符: id={database_id} 属 {info.get('name')!r} 非 {strategy_name!r},拒绝删除")
                            if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(self.database_service.delete_strategy(database_id)):
                                raise IOError("数据库删除返回失败")
                    elif database_id is not None or __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(metadata.get('persisted')):
                        raise IOError("DatabaseService不可用，无法从数据库删除")
                except Exception as e:
                    # 删除未确认:恢复内存+保留墓碑防DB回载,报失败
                    self._strategies[strategy_name] = strategy_class
                    self._metadata[strategy_name] = metadata
                    self.logger.error(f"数据库删除失败,注销未完成: {e}")
                    return False

                # 通知监听器
                self._notify_listeners('unregister', strategy_name, metadata)

                self.logger.info(f"策略注销成功: {strategy_name}")
                return True

        except Exception as e:
            self.logger.error(f"策略注销失败 {strategy_name}: {e}")
            return False

    def get_strategy_class(self, strategy_name: str) -> Optional[Type[BaseStrategy]]:
        """
        获取策略类

        Args:
            strategy_name: 策略名称

        Returns:
            策略类或None
        """
        self._ensure_database_service()  # 迭代129: 降级注册后DB可用须复核禁用
        with self._lock:
            if strategy_name in self._tombstones and strategy_name not in self._strategies:
                return None
            # 外部禁用复核:DB已初始化时查is_active,禁用驱逐缓存不复活
            if getattr(self, '_database_service_initialized', False) and self.database_service:
                try:
                    _lst = self.database_service.list_strategies(limit=5000)
                    if _lst is None:
                        return None  # 禁用状态未知fail-closed,不复活
                    if _lst is not None:
                        if len(_lst) >= 5000 and all(_i.get('name') != strategy_name for _i in _lst):
                            return None  # 分页截断禁用状态未知fail-closed
                        if strategy_name in _conflicting_strategy_names(_lst):
                            self._strategies.pop(strategy_name, None)
                            self._metadata.pop(strategy_name, None)
                            self.last_db_error = f'duplicate_strategy_rows:{strategy_name}'
                            return None
                        for _info in _lst:
                            if _info.get('name') == strategy_name and not strict_bool(_info.get('is_active')):
                                self._strategies.pop(strategy_name, None)
                                self._metadata.pop(strategy_name, None)
                                return None
                except Exception:
                    return None  # DB故障禁用状态未知fail-closed
            strategy_class = self._strategies.get(strategy_name)
            if strategy_class is None:
                # 尝试从数据库加载
                strategy_class = self._load_strategy_from_database(
                    strategy_name)

            return strategy_class

    def get_strategy_metadata(self, strategy_name: str) -> Optional[Dict[str, Any]]:
        """
        获取策略元数据

        Args:
            strategy_name: 策略名称

        Returns:
            策略元数据或None
        """
        with self._lock:
            if strategy_name in self._tombstones and strategy_name not in self._strategies:
                return None  # 已注销不从DB回载元数据复活
            metadata = self._metadata.get(strategy_name)
            if metadata is not None:
                self._ensure_database_service()
                if getattr(self, '_database_service_initialized', False) and self.database_service:
                    try:
                        try:
                            _lst = self.database_service.list_strategies(limit=5000)
                        except TypeError:
                            _lst = self.database_service.list_strategies()
                        if _lst is None:
                            return None
                        if strategy_name in _conflicting_strategy_names(_lst):
                            self._strategies.pop(strategy_name, None)
                            self._metadata.pop(strategy_name, None)
                            self.last_db_error = f'duplicate_strategy_rows:{strategy_name}'
                            return None
                        for _info in _lst:
                            if _info.get('name') == strategy_name and not strict_bool(_info.get('is_active')):
                                self._strategies.pop(strategy_name, None)
                                self._metadata.pop(strategy_name, None)
                                return None
                    except Exception:
                        return None
            if metadata is None:
                # 尝试从数据库获取
                self._ensure_database_service()
                if self.database_service:
                    # 先从数据库获取策略信息
                    try:
                        # 不过滤is_active:过滤会藏起同名disabled行假放行
                        try:
                            all_strategies = self.database_service.list_strategies(limit=5000)
                        except TypeError:
                            all_strategies = self.database_service.list_strategies()
                    except Exception:
                        return None
                    if all_strategies is None:
                        self.last_db_error = getattr(
                            self.database_service, 'last_list_strategies_error', 'db_error')
                        return None
                    _conflicts = _conflicting_strategy_names(all_strategies)
                    if strategy_name in _conflicts:
                        self._strategies.pop(strategy_name, None)
                        self._metadata.pop(strategy_name, None)
                        self.last_db_error = f'duplicate_strategy_rows:{strategy_name}'
                        return None
                    for strategy_info in all_strategies:
                        # 一次全表扫描缓存全部元数据,list_strategies不再O(n^2)
                        if strict_bool(strategy_info.get('is_active')) and strategy_info['name'] not in _conflicts and strategy_info['name'] not in self._metadata and len(self._metadata) < 1024:
                            import copy as _c2
                            _m = _c2.deepcopy(strategy_info.get('metadata', {}) or {})
                            _m.update({'name': strategy_info['name'], 'version': strategy_info.get('version'),
                                       'author': strategy_info.get('author'), 'description': strategy_info.get('description'),
                                       'category': strategy_info.get('category'), 'database_id': strategy_info.get('id')})
                            self._metadata[strategy_info['name']] = _m
                        if strategy_info['name'] == strategy_name:
                            if not strict_bool(strategy_info.get('is_active')):
                                return None  # DB 禁用不回载复活
                            import copy as _c
                            metadata = _c.deepcopy(strategy_info.get('metadata', {}) or {})
                            metadata.update({
                                'name': strategy_info['name'],
                                'version': strategy_info['version'],
                                'author': strategy_info['author'],
                                'description': strategy_info['description'],
                                'category': strategy_info['category'],
                                'database_id': strategy_info['id']
                            })
                            self._metadata[strategy_name] = metadata
                            break
                else:
                    self.logger.warning("DatabaseService不可用，无法从数据库获取策略元数据")

            import copy as _c
            return _c.deepcopy(metadata) if metadata is not None else None

    def list_strategies(self, category: Optional[str] = None,
                        strategy_type: Optional[StrategyType] = None) -> List[str]:
        """
        列出策略名称

        Args:
            category: 策略分类过滤
            strategy_type: 策略类型过滤

        Returns:
            策略名称列表
        """
        with self._lock:
            # 合并内存和数据库中的策略
            all_strategies = set(self._strategies.keys())

            # 从数据库获取策略列表
            try:
                self._ensure_database_service()
                if self.database_service:
                    try:
                        db_strategies = self.database_service.list_strategies(limit=5000)
                    except TypeError:
                        db_strategies = self.database_service.list_strategies()
                    if db_strategies is None:
                        # DB故障: 列表仅内存部分, 标degraded不冒充完整
                        self.last_list_degraded = True
                        self.last_db_error = getattr(
                            self.database_service, 'last_list_strategies_error', 'db_error')
                    else:
                        self.last_list_degraded = False
                        _disabled = {s['name'] for s in db_strategies if not strict_bool(s.get('is_active'))}
                        _conflicts = _conflicting_strategy_names(db_strategies)
                        _excluded = _disabled | _conflicts
                        for _dn in _excluded:
                            self._strategies.pop(_dn, None); self._metadata.pop(_dn, None)
                        all_strategies -= _excluded
                        if _conflicts:
                            self.last_db_error = f'duplicate_strategy_rows:{sorted(map(str,_conflicts))}'
                        all_strategies.update(s['name'] for s in db_strategies if strict_bool(s.get('is_active')) and s['name'] not in _excluded and (s['name'] not in self._tombstones or s['name'] in self._strategies))
                else:
                    self.logger.warning("DatabaseService不可用，无法从数据库获取策略列表")
            except Exception as e:
                self.logger.warning(f"从数据库获取策略列表失败: {e}")
                self.last_list_degraded = True
                self.last_db_error = str(e)

            # 过滤策略
            filtered_strategies = []
            for strategy_name in all_strategies:
                metadata = self.get_strategy_metadata(strategy_name)
                if metadata:
                    # 分类过滤
                    if category and metadata.get('category') != category:
                        continue

                    # 类型过滤
                    if strategy_type:
                        strategy_type_str = metadata.get(
                            'strategy_type', 'CUSTOM')
                        if strategy_type_str != strategy_type.value:
                            continue

                    filtered_strategies.append(strategy_name)

            return sorted(filtered_strategies)

    def get_all_metadata(self) -> Dict[str, Dict[str, Any]]:
        """
        获取所有策略的元数据

        Returns:
            策略元数据字典
        """
        with self._lock:
            all_metadata = {}

            # 获取所有策略名称
            strategy_names = self.list_strategies()

            for strategy_name in strategy_names:
                metadata = self.get_strategy_metadata(strategy_name)
                if metadata:
                    all_metadata[strategy_name] = metadata

            return all_metadata

    def search_strategies(self, query: str) -> List[str]:
        """
        搜索策略

        Args:
            query: 搜索关键词

        Returns:
            匹配的策略名称列表
        """
        query_lower = query.lower()
        matched_strategies = []

        all_metadata = self.get_all_metadata()

        for strategy_name, metadata in all_metadata.items():
            # 搜索策略名称
            if query_lower in strategy_name.lower():
                matched_strategies.append(strategy_name)
                continue

            # 搜索描述
            description = metadata.get('description', '').lower()
            if query_lower in description:
                matched_strategies.append(strategy_name)
                continue

            # 搜索分类
            category = metadata.get('category', '').lower()
            if query_lower in category:
                matched_strategies.append(strategy_name)
                continue

            # 搜索作者
            author = metadata.get('author', '').lower()
            if query_lower in author:
                matched_strategies.append(strategy_name)
                continue

        return sorted(matched_strategies)

    def get_all_strategies(self) -> List[StrategyInfo]:
        """
        获取所有策略信息

        Returns:
            策略信息对象列表
        """
        strategies = []

        try:
            # 获取所有策略的元数据
            all_metadata = self.get_all_metadata()

            for strategy_name, metadata in all_metadata.items():
                # 创建策略信息对象
                strategy_info = StrategyInfo(
                    strategy_id=metadata.get('database_id', strategy_name),
                    name=metadata.get('name', strategy_name),
                    description=metadata.get('description', ''),
                    category=metadata.get('category', ''),
                    author=metadata.get('author', ''),
                    version=metadata.get('version', '1.0.0')
                )
                strategies.append(strategy_info)

            self.logger.debug(f"获取到 {len(strategies)} 个策略信息")
            return strategies

        except Exception as e:
            self.logger.error(f"获取策略信息列表失败: {e}")
            self.last_list_degraded = True
            self.last_db_error = str(e)
            return []

    def add_listener(self, listener: Callable[[str, str, Dict[str, Any]], None]):
        """
        添加事件监听器

        Args:
            listener: 监听器函数，接收(event_type, strategy_name, metadata)参数
        """
        with self._lock:
            if listener not in self._listeners and len(self._listeners) < 256:
                self._listeners.append(listener)
                self.logger.debug(f"添加策略事件监听器: {listener}")

    def remove_listener(self, listener: Callable):
        """
        移除事件监听器

        Args:
            listener: 监听器函数
        """
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)
                self.logger.debug(f"移除策略事件监听器: {listener}")

    def auto_discover_strategies(self, search_paths: Optional[List[str]] = None) -> int:
        """
        自动发现策略

        Args:
            search_paths: 搜索路径列表

        Returns:
            发现的策略数量
        """
        if search_paths is None:
            # 从配置获取搜索路径
            search_paths = self.config.get(
                'strategy_discovery', {}).get('paths', ['strategies'])

        discovered_count = 0

        for search_path in search_paths:
            try:
                path = Path(search_path)
                if not path.exists():
                    continue

                # 搜索Python文件
                for py_file in path.rglob('*.py'):
                    if py_file.name.startswith('_'):
                        continue

                    try:
                        # 构建模块名
                        relative_path = py_file.relative_to(Path.cwd())
                        module_name = str(relative_path.with_suffix(
                            '')).replace('/', '.').replace('\\', '.')

                        # 导入模块
                        module = importlib.import_module(module_name)

                        # 查找策略类
                        for name, obj in inspect.getmembers(module, inspect.isclass):
                            if (issubclass(obj, BaseStrategy) and
                                obj != BaseStrategy and
                                    obj.__module__ == module_name):

                                # 检查是否已注册
                                strategy_name = getattr(
                                    obj, '_strategy_name', name)
                                if strategy_name in getattr(self, '_tombstones', set()):
                                    continue  # 注销墓碑不被自动发现复活
                                if strategy_name not in self._strategies:
                                    metadata = self._extract_metadata(obj)
                                    if self.register(strategy_name, obj, metadata):
                                        discovered_count += 1

                    except Exception as e:
                        self.last_discover_failures = getattr(self, 'last_discover_failures', 0) + 1
                        self.logger.warning(f"导入模块失败 {py_file}: {e}")
                        continue

            except Exception as e:
                self.logger.warning(f"搜索路径失败 {search_path}: {e}")
                continue

        self.logger.info(f"自动发现策略完成: 发现 {discovered_count} 个策略")
        return discovered_count

    def reload_strategy(self, strategy_name: str) -> bool:
        """
        重新加载策略

        Args:
            strategy_name: 策略名称

        Returns:
            是否重新加载成功
        """
        try:
            with self._lock:
                if strategy_name not in self._strategies:
                    self.logger.warning(f"策略不存在: {strategy_name}")
                    return False

                # 获取原始信息
                old_class = self._strategies[strategy_name]
                old_metadata = self._metadata[strategy_name]

                # 重新导入模块
                module_name = old_class.__module__
                module = importlib.reload(importlib.import_module(module_name))

                # 获取新的策略类
                new_class = getattr(module, old_class.__name__)
                # iter178: reload未核子类,任意对象可进注册表
                from core.strategy.base_strategy import BaseStrategy as _BS
                if not (isinstance(new_class,type) and issubclass(new_class,_BS)):
                    self.logger.error(f"reload新类非BaseStrategy子类拒绝: {strategy_name}")
                    return False

                # 更新注册
                new_metadata = self._extract_metadata(new_class)
                new_metadata.update({
                    'name': strategy_name,
                    'reloaded_at': datetime.now().isoformat()
                })
                _old_db_id = _valid_database_id(old_metadata.get('database_id'))
                if _old_db_id is not None:
                    new_metadata['database_id'] = _old_db_id
                new_metadata['persisted'] = bool(
                    _old_db_id is not None and __import__(
                        'core.bool_parsing', fromlist=['strict_bool']).strict_bool(
                            old_metadata.get('persisted', False)))

                self._strategies[strategy_name] = new_class
                self._metadata[strategy_name] = new_metadata

                # 更新数据库
                try:
                    self._ensure_database_service()
                    if self.database_service:
                        sid = _valid_database_id(
                            self.database_service.register_strategy(new_class, new_metadata))
                        if sid is None:
                            raise IOError("数据库更新未返回ID")
                        new_metadata['database_id'] = sid
                        new_metadata['persisted'] = True
                    elif _valid_database_id(old_metadata.get('database_id')) is not None:
                        raise IOError("DatabaseService不可用，无法更新数据库")
                except Exception as e:
                    self._strategies[strategy_name] = old_class
                    self._metadata[strategy_name] = old_metadata
                    self.logger.error(f"数据库更新失败已回滚reload: {e}")
                    return False

                # 通知监听器
                self._notify_listeners('reload', strategy_name, new_metadata)

                self.logger.info(f"策略重新加载成功: {strategy_name}")
                return True

        except Exception as e:
            self.logger.error(f"策略重新加载失败 {strategy_name}: {e}")
            return False

    def get_registry_stats(self) -> Dict[str, Any]:
        """获取注册器统计信息"""
        with self._lock:
            stats = {
                'total_strategies': len(self._strategies),
                'memory_strategies': len(self._strategies),
                'listeners_count': len(self._listeners)
            }

            # 按类型统计
            type_counts = {}
            for metadata in self._metadata.values():
                strategy_type = metadata.get('strategy_type', 'CUSTOM')
                if not isinstance(strategy_type,str):
                    strategy_type='INVALID'  # iter178 list类型崩stats
                type_counts[strategy_type] = type_counts.get(
                    strategy_type, 0) + 1
            stats['by_type'] = type_counts

            # 按分类统计
            category_counts = {}
            for metadata in self._metadata.values():
                category = metadata.get('category', 'uncategorized')
                if not isinstance(category,str):
                    category='INVALID'
                category_counts[category] = category_counts.get(
                    category, 0) + 1
            stats['by_category'] = category_counts

            # 数据库统计
            try:
                self._ensure_database_service()
                if self.database_service:
                    db_stats = self.database_service.get_database_stats()
                    stats['database'] = db_stats
                else:
                    stats['database'] = {}
                    stats['database_degraded'] = True  # iter178 与库为空区分
            except Exception as e:
                self.logger.warning(f"获取数据库统计失败: {e}")
                stats['database'] = {}
                stats['database_degraded'] = True
                stats['database_error'] = str(e)

            return stats

    def _extract_metadata(self, strategy_class: Type[BaseStrategy]) -> Dict[str, Any]:
        """提取策略元数据"""
        metadata = {
            'class_name': strategy_class.__name__,
            'module': strategy_class.__module__,
            'description': strategy_class.__doc__ or '',
            'version': getattr(strategy_class, '__version__', '1.0.0'),
            'author': getattr(strategy_class, '__author__', ''),
            'category': getattr(strategy_class, '__category__', ''),
            'strategy_type': getattr(strategy_class, '_strategy_type', StrategyType.CUSTOM).value,
            'extracted_at': datetime.now().isoformat()
        }

        # 提取参数信息和策略类型
        try:
            instance = strategy_class("temp_instance")
            if hasattr(instance, 'get_parameter_info'):
                metadata['parameters'] = instance.get_parameter_info()
            # 从实例中提取 strategy_type（优先级高于类属性）
            if hasattr(instance, 'strategy_type') and isinstance(instance.strategy_type, StrategyType):
                metadata['strategy_type'] = instance.strategy_type.value
        except Exception as e:
            self.logger.debug(f"提取参数信息失败 {strategy_class}: {e}")

        return metadata

    def _load_strategy_from_database(self, strategy_name: str) -> Optional[Type[BaseStrategy]]:
        """从数据库加载策略类"""
        try:
            if not self.database_service:
                return None

            try:
                try:
                    all_strategies = self.database_service.list_strategies(limit=5000)
                except TypeError:
                    all_strategies = self.database_service.list_strategies()
            except Exception:
                return None
            if all_strategies is None:
                self.last_db_error = getattr(
                    self.database_service, 'last_list_strategies_error', 'db_error')
                return None
            if strategy_name in _conflicting_strategy_names(all_strategies):
                self.last_db_error = f'duplicate_strategy_rows:{strategy_name}'
                return None
            db_info = None
            for strategy_info in all_strategies:
                if strategy_info['name'] == strategy_name:
                    if not strict_bool(strategy_info.get('is_active')):
                        return None
                    db_info = strategy_info
                    break

            if not db_info:
                return None

            class_path = db_info.get('class_path', '')
            if not class_path:
                return None

            # 解析类路径
            from core.strategy.strategy_database import is_allowed_class_path
            if not is_allowed_class_path(class_path): return None
            module_name, class_name = class_path.rsplit('.', 1)

            # 导入模块和类
            module = importlib.import_module(module_name)
            strategy_class = getattr(module, class_name)

            # 验证类型
            if not issubclass(strategy_class, BaseStrategy):
                return None

            # 注册到内存
            metadata = db_info.get('metadata', {})
            if isinstance(metadata,str):
                import json as _j; metadata=_j.loads(metadata)
            if not isinstance(metadata,dict): return None
            if strategy_name not in self._strategies and len(self._strategies) >= 1024:
                self.logger.error("DB回载超注册表容量上限1024拒绝")
                return None
            import copy as _c
            self._strategies[strategy_name] = strategy_class
            if len(self._metadata) < 1024 or strategy_name in self._metadata:
                self._metadata[strategy_name] = _c.deepcopy(metadata)

            self.logger.info(f"从数据库加载策略: {strategy_name}")
            return strategy_class

        except Exception as e:
            self.logger.error(f"从数据库加载策略失败 {strategy_name}: {e}")
            return None

    def _notify_listeners(self, event_type: str, strategy_name: str, metadata: Dict[str, Any]):
        """通知事件监听器"""
        import copy as _c
        for listener in list(self._listeners):
            try:
                listener(event_type, strategy_name, _c.deepcopy(metadata))
            except Exception as e:
                self.logger.error(f"事件监听器执行失败 {listener}: {e}")

# 全局单例实例
_strategy_registry = None
_registry_lock = threading.Lock()

# 延迟注册队列（用于在服务容器初始化之前注册策略）
_pending_registrations = []
_pending_registrations_lock = threading.Lock()

def get_strategy_registry() -> StrategyRegistry:
    """获取策略注册器单例"""
    global _strategy_registry

    if _strategy_registry is None:
        with _registry_lock:
            if _strategy_registry is None:
                _strategy_registry = StrategyRegistry()
    # 排空延迟注册队列到同一单例(容器未就绪时装饰器只入队)
    with _pending_registrations_lock:
        _pending=list(_pending_registrations); _pending_registrations[:]=[]
    _remain=[]
    for _r in _pending:
        try:
            if not _strategy_registry.register(_r['strategy_name'],_r['strategy_class'],_r['metadata']):
                # 已注册同名视为完成,不回队毒化
                if _strategy_registry.get_strategy_class(_r['strategy_name']) is None:
                    _r['attempts']=_r.get('attempts',0)+1
                    if _r['attempts']<5: _remain.append(_r)
        except Exception:
            _r['attempts']=_r.get('attempts',0)+1
            if _r['attempts']<5: _remain.append(_r)
    if _remain:
        with _pending_registrations_lock:
            _names={r['strategy_name'] for r in _pending_registrations}
            _pending_registrations.extend([r for r in _remain if r['strategy_name'] not in _names])
    return _strategy_registry

def register_strategy(strategy_name: str, metadata: Optional[Dict[str, Any]] = None):
    """
    策略注册装饰器（支持延迟注册）

    Args:
        strategy_name: 策略名称
        metadata: 策略元数据
    """
    def decorator(strategy_class: Type[BaseStrategy]):
        # 设置策略名称属性
        strategy_class._strategy_name = strategy_name

        # 合并元数据
        import copy as _c; final_metadata = _c.deepcopy(metadata) if metadata else {}
        final_metadata['name'] = strategy_name

        # 尝试获取注册器
        try:
            from core.containers.service_container import get_service_container
            container = get_service_container()
            if container.is_registered(StrategyRegistry):
                registry = container.resolve(StrategyRegistry)
                if not registry.register(strategy_name, strategy_class, final_metadata):
                    raise Exception("StrategyRegistry register failed")
            else:
                raise Exception("StrategyRegistry not registered")
        except Exception:
            # 如果服务容器未初始化，将注册信息保存到待注册队列
            with _pending_registrations_lock:
                _pending_registrations[:] = [r for r in _pending_registrations if r['strategy_name'] != strategy_name]
                if len(_pending_registrations) >= 512:
                    raise RuntimeError('待注册队列已满拒绝无界增长')
                _pending_registrations.append({
                    'strategy_name': strategy_name,
                    'strategy_class': strategy_class,
                    'metadata': final_metadata,
                    'attempts': 0,
                })

        return strategy_class

    return decorator

def process_pending_registrations():
    """处理待注册的策略队列"""
    global _pending_registrations

    with _pending_registrations_lock:
        if not _pending_registrations:
            return

        try:
            from core.containers.service_container import get_service_container
            container = get_service_container()
            registry = container.resolve(StrategyRegistry) if container.is_registered(StrategyRegistry) else get_strategy_registry()

            remaining = []
            done = 0
            for registration in _pending_registrations:
                try:
                    if registry.register(
                        registration['strategy_name'],
                        registration['strategy_class'],
                        registration['metadata']):
                        done += 1
                    else:
                        registration['attempts']=registration.get('attempts',0)+1
                        if registration['attempts'] < 5: remaining.append(registration)
                        else: logger.error(f"待注册超过5次进死信丢弃: {registration['strategy_name']}")
                except Exception as e:
                    logger.error(f"注册策略失败 {registration['strategy_name']}: {e}")
                    registration['attempts']=registration.get('attempts',0)+1
                    if registration['attempts'] < 5: remaining.append(registration)
            logger.info(f"待注册策略处理: 成功{done} 保留失败{len(remaining)}")
            _pending_registrations[:] = remaining
        except Exception as e:
            logger.error(f"处理待注册策略失败: {e}")
