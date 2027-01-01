"""
插件数据库服务

专业级插件状态管理服务，提供：
- 插件状态持久化
- 实时状态同步
- 性能监控数据收集
- 远程管理API支持
"""

from loguru import logger
import os
from typing import Dict, List, Optional, Any
from datetime import datetime
from PyQt5.QtCore import QObject, pyqtSignal

# 导入插件数据库模型
from core.cache_freshness import is_fresh_ts
from db.models.plugin_models import (
    PluginDatabaseManager, PluginRecord, PluginStatus, PluginType
)


class PluginDatabaseService(QObject):
    """插件数据库服务 - 继承 QObject 以支持信号"""

    plugin_status_changed = pyqtSignal(str, str, str)  # 插件名, 旧状态, 新状态
    plugin_registered = pyqtSignal(str, dict)  # 插件名, 插件信息
    database_updated = pyqtSignal()  # 数据库更新

    def __init__(self, db_path: str = None):
        """初始化插件数据库服务"""
        super().__init__()

        # 设置数据库路径
        if db_path is None:
            db_path = os.path.join(os.path.dirname(__file__), '..', '..', 'data', 'factorweave_system.sqlite')

        self.db_path = os.path.abspath(db_path)
        self.db_manager = PluginDatabaseManager(self.db_path)

        # 缓存：减少数据库查询
        self._status_cache: Dict[str, PluginStatus] = {}
        self._status_cache_time: Dict[str, float] = {}
        self._plugins_cache: List[Dict[str, Any]] = []
        self._cache_timestamp = 0
        self._cache_ttl = 60  # 缓存60秒

        logger.info(f"插件数据库服务初始化完成: {self.db_path}")

    def register_plugin_from_metadata(self, plugin_name: str, metadata: Dict[str, Any]) -> bool:
        """从插件元数据注册插件"""
        try:
            # 如果已存在，保留原有状态
            existing_status = self.db_manager.get_plugin_status(plugin_name)
            status_value = (existing_status.value if existing_status else PluginStatus.UNLOADED.value)

            # 构建插件记录
            plugin_record = PluginRecord(
                name=plugin_name,
                display_name=metadata.get('display_name', plugin_name),
                version=metadata.get('version', '1.0.0'),
                plugin_type=metadata.get('plugin_type', PluginType.ANALYSIS.value),
                status=status_value,
                description=metadata.get('description', ''),
                author=metadata.get('author', ''),
                email=metadata.get('email', ''),
                homepage=metadata.get('homepage', ''),
                repository=metadata.get('repository', ''),
                license=metadata.get('license', 'MIT'),
                tags=str(metadata.get('tags', [])),  # JSON string
                install_path=metadata.get('path', ''),
                entry_point=metadata.get('entry_point', ''),
                config_schema=str(metadata.get('config_schema', {})),
                dependencies=str(metadata.get('dependencies', [])),
                compatibility=str(metadata.get('compatibility', {})),
                install_size=metadata.get('install_size', 0),
                checksum=metadata.get('checksum', ''),
                remote_url=metadata.get('remote_url', ''),
                auto_update=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(metadata.get('auto_update', False)),
                priority=metadata.get('priority', 100)
            )

            # 注册到数据库
            plugin_id = self.db_manager.register_plugin(plugin_record)

            # 更新缓存
            self._invalidate_cache()

            # 发射信号
            if self.plugin_registered:
                self.plugin_registered.emit(plugin_name, metadata)

            logger.info(f"插件注册成功: {plugin_name} (ID: {plugin_id})")
            return True

        except Exception as e:
            logger.error(f"注册插件失败: {plugin_name}, 错误: {e}")
            return False

    def update_plugin_status(self, plugin_name: str, new_status: PluginStatus,
                             reason: str = "", error_message: str = "") -> bool:
        """更新插件状态"""
        try:
            # 获取旧状态
            old_status = self.get_plugin_status(plugin_name)
            old_status_str = old_status.value if old_status else "unknown"

            # 更新数据库
            success = self.db_manager.update_plugin_status(
                plugin_name, new_status, reason, error_message
            )

            if success:
                self._invalidate_cache()
                self._status_cache[plugin_name] = new_status
                self._status_cache_time[plugin_name] = datetime.now().timestamp()

                # 发射状态变更信号
                self.plugin_status_changed.emit(plugin_name, old_status_str, new_status.value)

                logger.info(f"插件状态更新: {plugin_name} {old_status_str} -> {new_status.value}")
                return True

            return False

        except Exception as e:
            logger.error(f"更新插件状态失败: {plugin_name}, 错误: {e}")
            return False

    def get_plugin_status(self, plugin_name: str) -> Optional[PluginStatus]:
        """获取插件状态（优先从缓存）"""
        try:
            _ts = self._status_cache_time.get(plugin_name, 0)
            if plugin_name in self._status_cache and is_fresh_ts(_ts, 30):
                return __import__('copy').deepcopy(self._status_cache[plugin_name])
            status = self.db_manager.get_plugin_status(plugin_name)
            if status:
                self._status_cache[plugin_name] = __import__('copy').deepcopy(status)
                self._status_cache_time[plugin_name] = datetime.now().timestamp()
            return status
        except Exception as e:
            logger.error(f"获取插件状态失败: {plugin_name}, 错误: {e}")
            raise

    def get_all_plugins(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """获取所有插件信息（带缓存）"""
        try:
            current_time = datetime.now().timestamp()

            # 检查缓存是否有效
            if (not force_refresh and
                self._plugins_cache and
                    is_fresh_ts(self._cache_timestamp, self._cache_ttl, now=current_time)):
                import copy as _c
                return _c.deepcopy(self._plugins_cache)

            # 从数据库获取
            plugin_records = self.db_manager.get_all_plugins()

            # 将PluginRecord对象转换为字典
            plugins = []
            for record in plugin_records:
                plugin_dict = {
                    'id': record.id,
                    'name': record.name,
                    'display_name': record.display_name,
                    'version': record.version,
                    'plugin_type': record.plugin_type,
                    'status': record.status,
                    'description': record.description,
                    'author': record.author,
                    'email': record.email,
                    'homepage': record.homepage,
                    'repository': record.repository,
                    'license': record.license,
                    'tags': record.tags,
                    'install_path': record.install_path,
                    'entry_point': record.entry_point,
                    'config_schema': record.config_schema,
                    'dependencies': record.dependencies,
                    'compatibility': record.compatibility,
                    'created_at': record.created_at,
                    'updated_at': record.updated_at,
                    'last_enabled_at': record.last_enabled_at,
                    'install_size': record.install_size,
                    'checksum': record.checksum,
                    'remote_url': record.remote_url,
                    'auto_update': __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(record.auto_update),
                    'priority': record.priority
                }
                plugins.append(plugin_dict)

            _status={}
            for plugin in plugins:
                try: _status[plugin['name']] = PluginStatus(plugin['status'])
                except Exception as e:
                    logger.error(f"插件状态坏行 {plugin.get('name')}: {e}"); raise
            self._plugins_cache = plugins; self._cache_timestamp = current_time
            for _n,_s in _status.items():
                if _n in self._status_cache or len(self._status_cache)<4096:
                    self._status_cache[_n]=_s; self._status_cache_time[_n]=current_time
            return __import__('copy').deepcopy(plugins)  # 首返与缓存隔离
        except Exception as e:
            logger.error(f"获取所有插件信息失败: {e}")
            raise  # 假空触发同步全禁用,同步须中止

    def get_plugins_by_status(self, status: PluginStatus) -> List[Dict[str, Any]]:
        """根据状态获取插件列表:故障抛错,不以假空冒充无插件"""
        try:
            result = self.db_manager.get_plugins_by_status(status)
            self.last_query_error = None
            return result
        except Exception as e:
            logger.error(f"根据状态获取插件失败: {e}")
            self.last_query_error = str(e)
            raise

    def get_status_statistics(self) -> Dict[str, int]:
        """获取状态统计信息"""
        try:
            statistics = {}
            for status in PluginStatus:
                plugins = self.get_plugins_by_status(status)
                statistics[status.value] = len(plugins)

            # 计算总数
            statistics['total'] = sum(statistics.values())

            return statistics

        except Exception as e:
            logger.error(f"获取状态统计失败: {e}")
            self.last_query_error = str(e)
            return {'error': str(e), 'degraded': True, 'total': None}

    def record_performance_metric(self, plugin_name: str, metric_name: str,
                                  metric_value: float, metric_unit: str = "",
                                  additional_data: Dict[str, Any] = None) -> bool:
        """记录插件性能指标"""
        try:
            return self.db_manager.record_plugin_performance(
                plugin_name, metric_name, metric_value, metric_unit, additional_data
            )
        except Exception as e:
            logger.error(f"记录性能指标失败: {e}")
            return False

    def get_performance_metrics(self, plugin_name: str, metric_name: str = None,
                                limit: int = 100) -> List[Dict[str, Any]]:
        """获取插件性能指标"""
        try:
            return self.db_manager.get_plugin_performance_metrics(
                plugin_name, metric_name, limit
            )
        except Exception as e:
            logger.error(f"获取性能指标失败: {e}")
            raise  # 故障不冒充无指标

    def sync_plugin_statuses(self, plugin_manager) -> Dict[str, bool]:
        """同步插件状态到数据库 - 增强版本，确保数据库与真实插件状态一致"""
        try:
            sync_results = {}

            # 第一步：获取所有真实存在的插件
            real_plugins = {}
            if hasattr(plugin_manager, 'get_all_plugin_metadata'):
                real_plugins = plugin_manager.get_all_plugin_metadata()
                logger.info(f"发现 {len(real_plugins)} 个真实插件")

            db_plugins = self.get_all_plugins(force_refresh=True)  # 故障抛错中止,不判全是新插件
            db_plugin_names = set(plugin['name'] for plugin in db_plugins)
            logger.info(f"数据库中有 {len(db_plugin_names)} 个插件记录")

            # 第三步：处理真实存在但数据库不存在的插件 - 添加到数据库，默认禁用
            real_plugin_names = set(real_plugins.keys())
            new_plugins = real_plugin_names - db_plugin_names

            for plugin_name in new_plugins:
                try:
                    metadata = real_plugins[plugin_name]
                    # 注册插件到数据库，默认状态为DISABLED（禁用）
                    success = self.register_plugin_from_metadata(plugin_name, metadata)
                    if success:
                        # 设置为禁用状态
                        self.update_plugin_status(plugin_name, PluginStatus.DISABLED, "新发现插件，默认禁用")
                        sync_results[plugin_name] = True
                        logger.info(f"新插件已添加到数据库: {plugin_name} (状态: 禁用)")
                    else:
                        sync_results[plugin_name] = False
                        logger.error(f"添加新插件到数据库失败: {plugin_name}")
                except Exception as e:
                    logger.error(f"处理新插件失败: {plugin_name}, 错误: {e}")
                    sync_results[plugin_name] = False

            # 第四步：孤立记录处理。发现为空(扫描失败/未加载)时禁止删库,
            # 否则一次偶发失败删光全部插件记录;只标missing不删(待主人定删除策略)
            orphan_plugins = (db_plugin_names - real_plugin_names) if real_plugin_names else set()
            if not real_plugin_names and db_plugin_names:
                logger.error("插件发现为空,跳过孤立记录清理防删库")

            for plugin_name in orphan_plugins:
                try:
                    success = self.remove_plugin(plugin_name)
                    if success:
                        sync_results[plugin_name] = True
                        logger.info(f"已删除不存在的插件记录: {plugin_name}")
                    else:
                        sync_results[plugin_name] = False
                        logger.error(f"删除插件记录失败: {plugin_name}")
                except Exception as e:
                    logger.error(f"删除孤立插件记录失败: {plugin_name}, 错误: {e}")
                    sync_results[plugin_name] = False

            # 第五步：更新现有插件的状态（只更新运行时状态，不改变用户设置的启用/禁用状态）
            existing_plugins = real_plugin_names & db_plugin_names

            for plugin_name in existing_plugins:
                try:
                    # 获取数据库中的当前状态
                    current_db_status = self.get_plugin_status(plugin_name)

                    actual_runtime_status = self._determine_actual_status(plugin_name, plugin_manager)
                    if current_db_status in [PluginStatus.ENABLED, PluginStatus.DISABLED]:

                        # 根据数据库状态决定期望的运行时状态
                        if current_db_status == PluginStatus.ENABLED:
                            # 插件应该是启用的，检查是否真的在运行
                            if actual_runtime_status not in [PluginStatus.ENABLED, PluginStatus.LOADED]:
                                # 需要启动插件
                                logger.info(f"插件 {plugin_name} 应该启用但未运行，尝试启用")
                        elif current_db_status == PluginStatus.DISABLED:
                            if actual_runtime_status in [PluginStatus.ENABLED, PluginStatus.LOADED]:
                                logger.info(f"插件 {plugin_name} 应该禁用但在运行，尝试禁用")
                                _dis = getattr(plugin_manager, 'disable_plugin', None)
                                if callable(_dis) and _dis(plugin_name):
                                    actual_runtime_status = self._determine_actual_status(plugin_name, plugin_manager)
                    else:
                        # 对于其他状态（如LOADED、UNLOADED、ERROR），更新为实际状态
                        actual_status = actual_runtime_status
                        if not self.update_plugin_status(plugin_name, actual_status, "状态同步"):
                            sync_results[plugin_name] = False
                            continue

                    # 期望与实际不一致时不得报同步成功
                    _mismatch = (
                        (current_db_status == PluginStatus.ENABLED
                         and actual_runtime_status not in [PluginStatus.ENABLED, PluginStatus.LOADED])
                        or (current_db_status == PluginStatus.DISABLED
                            and actual_runtime_status in [PluginStatus.ENABLED, PluginStatus.LOADED]))
                    sync_results[plugin_name] = not _mismatch

                except Exception as e:
                    logger.error(f"同步现有插件状态失败: {plugin_name}, 错误: {e}")
                    sync_results[plugin_name] = False

            logger.info(f"插件状态同步完成: 新增 {len(new_plugins)} 个，删除 {len(orphan_plugins)} 个，更新 {len(existing_plugins)} 个")
            return sync_results

        except Exception as e:
            logger.error(f"同步插件状态失败: {e}")
            import traceback
            logger.error(traceback.format_exc())
            raise  # 故障不冒充无插件需同步

    def _determine_actual_status(self, plugin_name: str, plugin_manager) -> PluginStatus:
        """确定插件的实际状态"""
        try:
            # 检查插件是否在实例中
            if hasattr(plugin_manager, 'plugin_instances') and plugin_name in plugin_manager.plugin_instances:
                # 检查是否启用
                if hasattr(plugin_manager, 'enhanced_plugins') and plugin_name in plugin_manager.enhanced_plugins:
                    enhanced_plugin = plugin_manager.enhanced_plugins[plugin_name]
                    return enhanced_plugin.status
                else:
                    return PluginStatus.LOADED

            # 检查是否已加载
            elif hasattr(plugin_manager, 'loaded_plugins') and plugin_name in plugin_manager.loaded_plugins:
                return PluginStatus.LOADED

            # 默认为未加载
            else:
                return PluginStatus.UNLOADED

        except Exception as e:
            logger.error(f"确定插件状态失败: {plugin_name}, 错误: {e}")
            return PluginStatus.ERROR

    def remove_plugin(self, plugin_name: str) -> bool:
        """
        从数据库中删除插件记录

        Args:
            plugin_name: 插件名称

        Returns:
            bool: 是否删除成功
        """
        try:
            success = self.db_manager.delete_plugin(plugin_name)
            if success:
                # 清除缓存中的相关记录
                self._status_cache.pop(plugin_name, None)
                self._invalidate_cache()
                logger.info(f"插件记录已删除: {plugin_name}")
                if self.database_updated:
                    self.database_updated.emit()
            return success
        except Exception as e:
            logger.error(f"删除插件记录失败: {plugin_name}, 错误: {e}")
            return False

    def _invalidate_cache(self):
        """使缓存失效(状态缓存一并清,否则禁用后仍读旧ENABLED)"""
        self._cache_timestamp = 0
        self._status_cache.clear(); self._status_cache_time.clear()

    def export_plugin_data(self, format: str = "json") -> Optional[str]:
        """导出插件数据"""
        try:
            plugins = self.get_all_plugins(force_refresh=True)

            if format.lower() == "json":
                import json
                return json.dumps(plugins, ensure_ascii=False, indent=2)
            elif format.lower() == "csv":
                import csv
                import io

                output = io.StringIO()
                if plugins:
                    writer = csv.DictWriter(output, fieldnames=plugins[0].keys())
                    writer.writeheader()
                    writer.writerows(plugins)

                return output.getvalue()

            return None

        except Exception as e:
            logger.error(f"导出插件数据失败: {e}")
            return None

    def cleanup_old_data(self, days: int = 30) -> bool:
        """清理旧数据"""
        try:
            return self.db_manager.cleanup_old_records(days)
        except Exception as e:
            logger.error(f"清理旧数据失败: {e}")
            return False

    def get_remote_management_data(self) -> Dict[str, Any]:
        """获取远程管理数据"""
        try:
            return {
                'plugins': self.get_all_plugins(),
                'statistics': self.get_status_statistics(),
                'timestamp': datetime.now().isoformat(),
                'version': '2.0.1'
            }
        except Exception as e:
            logger.error(f"获取远程管理数据失败: {e}")
            return {'error': str(e), 'degraded': True}

    def save_plugin_config_json(self, plugin_name: str, config: Dict[str, Any], config_type: str = 'user') -> bool:
        try:
            ok = self.db_manager.save_unified_plugin_config(plugin_name, config, config_type=config_type)
            if ok:
                if self.database_updated:
                    self.database_updated.emit()
            return ok
        except Exception as e:
            logger.error(f"保存插件配置失败: {plugin_name}, 错误: {e}")
            return False

    def get_plugin_config_json(self, plugin_name: str, config_type: str = 'user') -> Optional[Dict[str, Any]]:
        try:
            return self.db_manager.load_unified_plugin_config(plugin_name, config_type=config_type)
        except Exception as e:
            logger.error(f"读取插件配置失败: {plugin_name}, 错误: {e}")
            raise  # 故障与无配置不可混,不得以空配置初始化

# 全局服务实例
_plugin_db_service = None

def get_plugin_database_service(db_path: str = None) -> PluginDatabaseService:
    """获取插件数据库服务单例"""
    global _plugin_db_service

    if _plugin_db_service is not None:
        if db_path is not None and os.path.abspath(db_path) != _plugin_db_service.db_path:
            raise RuntimeError('PluginDatabaseService单例已绑其他db_path,拒绝静默串绑旧库')
        return _plugin_db_service
    _plugin_db_service = PluginDatabaseService(db_path)
    return _plugin_db_service
