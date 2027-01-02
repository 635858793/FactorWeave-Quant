"""
高级功能控制服务
管理BettaFish等高级功能的启用/禁用状态
确保即使高级功能不可用，系统核心功能仍然正常
"""

import asyncio
import json
from core.strict_json import strict_json_loads, strict_json_load_file

# iter220B: 功能配置上限:文件 1MiB,单功能 config 序列化 64KiB
MAX_FEATURE_CONFIG_FILE_BYTES = 1024 * 1024
MAX_FEATURE_CONFIG_BYTES = 64 * 1024
MAX_FEATURE_CONFIG_KEYS = 256
import math
import tempfile
import threading
from loguru import logger
import time
from typing import Dict, Any, List, Optional
from dataclasses import dataclass, asdict, replace as _dc_replace
from enum import Enum
import os


class FeatureStatus(Enum):
    """功能状态枚举"""
    ENABLED = "enabled"
    DISABLED = "disabled"
    UNAVAILABLE = "unavailable"  # 不可用（如依赖缺失）
    MAINTENANCE = "maintenance"  # 维护中


class FeatureLevel(Enum):
    """功能级别枚举"""
    CORE = "core"  # 核心功能（不可禁用）
    ADVANCED = "advanced"  # 高级功能（可禁用）
    PREMIUM = "premium"  # 高级功能（需付费）


@dataclass
class FeatureConfig:
    """功能配置"""
    name: str
    description: str
    level: FeatureLevel
    status: FeatureStatus
    dependencies: List[str]
    config: Dict[str, Any]
    last_updated: float
    enabled_by_default: bool
    require_restart: bool = False


class FeatureControlService:
    """高级功能控制服务"""
    
    def __init__(self, config_path: str = "config/feature_config.json"):
        self.config_path = config_path
        self.logger = logger
        
        # 功能配置
        self.features = {}
        self.user_overrides = {}  # 用户自定义配置
        
        # 功能状态变更监听器
        self.status_change_listeners = []
        self._listener_tasks = set()  # 异步监听器 task 强引用,防 GC 丢弃
        self.last_listener_error = None
        self.config_load_error = None
        self.config_degraded = False
        self._save_lock = threading.RLock()
        self.last_notify_receipt = None
        
        # 配置文件目录
        _dir = os.path.dirname(config_path)
        if _dir:
            os.makedirs(_dir, exist_ok=True)
        
        # 加载配置
        self._load_feature_configs()
    
    def _load_feature_configs(self):
        """加载功能配置"""
        # 默认功能配置
        default_features = {
            "bettafish": FeatureConfig(
                name="bettafish",
                description="BettaFish多智能体舆情分析系统",
                level=FeatureLevel.ADVANCED,
                status=FeatureStatus.ENABLED,
                dependencies=["event_bus", "data_provider"],
                config={
                    "max_concurrent_analyses": 10,
                    "analysis_timeout": 30,
                    "enable_cache": True,
                    "cache_ttl": 300,
                    "fusion_strategy": "adaptive",
                    "performance_monitoring": True
                },
                last_updated=time.time(),
                enabled_by_default=True,
                require_restart=False
            ),
            "smart_recommendation": FeatureConfig(
                name="smart_recommendation",
                description="智能推荐系统",
                level=FeatureLevel.ADVANCED,
                status=FeatureStatus.ENABLED,
                dependencies=["user_behavior_db", "stock_data"],
                config={
                    "collaborative_filtering": True,
                    "content_based": True,
                    "popular_recommendations": True,
                    "personalization_level": "medium"
                },
                last_updated=time.time(),
                enabled_by_default=True,
                require_restart=False
            ),
            "advanced_charts": FeatureConfig(
                name="advanced_charts",
                description="高级图表分析功能",
                level=FeatureLevel.ADVANCED,
                status=FeatureStatus.DISABLED,
                dependencies=["chart_engine"],
                config={
                    "enable_3d_charts": True,
                    "enable_technical_indicators": True,
                    "enable_drawing_tools": True
                },
                last_updated=time.time(),
                enabled_by_default=False,
                require_restart=True
            ),
            "real_time_analysis": FeatureConfig(
                name="real_time_analysis",
                description="实时市场分析",
                level=FeatureLevel.ADVANCED,
                status=FeatureStatus.ENABLED,
                dependencies=["market_data_stream"],
                config={
                    "update_frequency": 1000,  # 毫秒
                    "max_concurrent_streams": 5,
                    "enable_alerts": True
                },
                last_updated=time.time(),
                enabled_by_default=True,
                require_restart=False
            ),
            "risk_management": FeatureConfig(
                name="risk_management",
                description="风险管理功能",
                level=FeatureLevel.CORE,
                status=FeatureStatus.ENABLED,
                dependencies=["portfolio_data"],
                config={
                    "max_position_size": 0.1,  # 10%
                    "stop_loss_threshold": 0.05,  # 5%
                    "enable_position_sizing": True
                },
                last_updated=time.time(),
                enabled_by_default=True,
                require_restart=False
            ),
            "portfolio_optimization": FeatureConfig(
                name="portfolio_optimization",
                description="投资组合优化",
                level=FeatureLevel.ADVANCED,
                status=FeatureStatus.DISABLED,
                dependencies=["optimization_engine"],
                config={
                    "optimization_algorithm": "markowitz",
                    "rebalance_frequency": "daily",
                    "enable_constraints": True
                },
                last_updated=time.time(),
                enabled_by_default=False,
                require_restart=False
            )
        }
        
        # iter220B: 默认配置深拷贝留底,reset 须恢复 config 而非只改 status
        self._default_features = __import__('copy').deepcopy(default_features)
        # 加载保存的配置
        if os.path.exists(self.config_path):
            try:
                saved_configs = strict_json_load_file(
                    self.config_path, MAX_FEATURE_CONFIG_FILE_BYTES)
                
                # 合并默认配置和保存的配置
                for feature_name, default_config in default_features.items():
                    if feature_name in saved_configs:
                        saved_config_data = saved_configs[feature_name]
                        # 保持默认值，但覆盖保存的设置
                        _cfg = saved_config_data.get("config", {})
                        if not isinstance(_cfg, dict):
                            _cfg = {}
                        _lu = saved_config_data.get("last_updated", time.time())
                        if isinstance(_lu, bool) or not isinstance(_lu, (int, float)) \
                                or not math.isfinite(float(_lu)) or float(_lu) < 0 \
                                or float(_lu) > time.time() + 300:
                            # NaN/Inf/未来时间戳不入内存,防写回非法JSON/冒充新鲜
                            _lu = time.time()
                            self.config_degraded = True
                        self.features[feature_name] = _dc_replace(
                            default_config,
                            status=FeatureStatus(saved_config_data.get("status", default_config.status.value)),
                            config={**default_config.config, **_cfg},
                            last_updated=float(_lu)
                        )
                    else:
                        self.features[feature_name] = default_config
                        
            except Exception as e:
                # 配置损坏 fail-closed:非核心功能禁用,不让禁用状态复活
                self.logger.error(f"Failed to load feature config: {e}")
                self.config_load_error = str(e)
                self.config_degraded = True
                self.features = default_features
                # fail-closed:含CORE全禁用,不让已保存的禁用/维护状态被默认启用复活;
                # 披露经 config_load_error/config_degraded,人工 enable 可恢复
                for _f in self.features.values():
                    _f.status = FeatureStatus.DISABLED
        else:
            self.features = default_features
        
        # 检查依赖和可用性
        self._check_feature_availability()
    
    def _get_save_lock(self):
        return self.__dict__.setdefault('_save_lock', threading.RLock())

    def _save_feature_configs(self):
        """保存功能配置:保存锁串行+唯一临时名+allow_nan=False原子写"""
        with self._get_save_lock():
            return self._save_feature_configs_locked()

    def _save_feature_configs_locked(self):
        _tmp = None
        try:
            _now = time.time()
            for _name, _f in self.features.items():
                _lu = _f.last_updated
                if isinstance(_lu, bool) or not isinstance(_lu, (int, float)) \
                        or not math.isfinite(float(_lu)) or float(_lu) < 0 \
                        or float(_lu) > _now + 300:
                    self.logger.error(
                        f"Feature {_name} last_updated非法拒绝落盘: {_lu!r}")
                    return False
            config_data = {}
            for name, feature in self.features.items():
                _d = asdict(feature)
                _d['level'] = feature.level.value
                _d['status'] = feature.status.value
                config_data[name] = _d
            _dir = os.path.dirname(os.path.abspath(self.config_path))
            os.makedirs(_dir, exist_ok=True)
            _fd, _tmp = tempfile.mkstemp(dir=_dir, prefix='.feature-', suffix='.tmp')
            try:
                with os.fdopen(_fd, 'w', encoding='utf-8') as f:
                    json.dump(config_data, f, indent=2, ensure_ascii=False,
                              allow_nan=False)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(_tmp, self.config_path)
                _tmp = None
            finally:
                if _tmp is not None:
                    try:
                        os.unlink(_tmp)
                    except OSError:
                        pass
            return True

        except Exception as e:
            self.logger.error(f"Failed to save feature config: {e}")
            return False
    
    def _check_feature_availability(self):
        """检查功能可用性"""
        for name, feature in self.features.items():
            if feature.status in (FeatureStatus.DISABLED,
                                  FeatureStatus.MAINTENANCE):
                continue  # 禁用/维护意图不被可用性覆盖(iter220B)
            if not self._check_dependencies(feature.dependencies):
                feature.status = FeatureStatus.UNAVAILABLE
                self.logger.info(f"Feature {name} marked as unavailable due to missing dependencies")
    
    def _check_dependencies(self, dependencies: List[str]) -> bool:
        """检查依赖是否满足（R7：此前恒 True，可用性判定失效）。

        Dependency names are logical services; they count as satisfied
        only if registered in self.available_dependencies (set by the
        bootstrap when a service really exists). No registry = nothing
        is proven available = fail-closed."""
        available = getattr(self, 'available_dependencies', None)
        if available is None:
            return not dependencies
        return all(d in available for d in dependencies)
    
    def is_feature_enabled(self, feature_name: str) -> bool:
        """检查功能是否启用"""
        if feature_name not in self.features:
            return False
        
        feature = self.features[feature_name]
        
        # CORE 同样须 status==ENABLED:DISABLED/MAINTENANCE/UNAVAILABLE 一律不启用
        # 检查状态
        if feature.status != FeatureStatus.ENABLED:
            return False
        
        # 检查依赖
        if not self._check_dependencies(feature.dependencies):
            return False
        
        return True
    
    def enable_feature(self, feature_name: str, user_id: str = None) -> bool:
        with self._get_save_lock():
            return self._enable_feature_impl(feature_name, user_id)

    def _enable_feature_impl(self, feature_name: str, user_id: str = None) -> bool:
        """启用功能"""
        if feature_name not in self.features:
            self.logger.warning(f"Unknown feature: {feature_name}")
            return False
        
        feature = self.features[feature_name]
        
        # 核心功能不能禁用，但可以重新启用
        if feature.level == FeatureLevel.CORE:
            self.logger.info(f"Core feature {feature_name} is always enabled")
        
        # 检查依赖
        if not self._check_dependencies(feature.dependencies):
            feature.status = FeatureStatus.UNAVAILABLE
            self.logger.warning(f"Cannot enable {feature_name}: dependencies not met")
            return False
        
        old_status = feature.status
        _old_ts = feature.last_updated
        feature.status = FeatureStatus.ENABLED
        feature.last_updated = time.time()
        if not self._save_feature_configs():
            feature.status = old_status
            feature.last_updated = _old_ts
            return False
        self._notify_status_change(feature_name, old_status, feature.status, user_id)
        
        self.logger.info(f"Feature {feature_name} enabled by {user_id or 'system'}")
        return True
    
    def disable_feature(self, feature_name: str, user_id: str = None) -> bool:
        with self._get_save_lock():
            return self._disable_feature_impl(feature_name, user_id)

    def _disable_feature_impl(self, feature_name: str, user_id: str = None) -> bool:
        """禁用功能"""
        if feature_name not in self.features:
            self.logger.warning(f"Unknown feature: {feature_name}")
            return False
        
        feature = self.features[feature_name]
        
        # 核心功能不能禁用
        if feature.level == FeatureLevel.CORE:
            self.logger.warning(f"Cannot disable core feature: {feature_name}")
            return False
        
        old_status = feature.status
        _old_ts = feature.last_updated
        feature.status = FeatureStatus.DISABLED
        feature.last_updated = time.time()
        if not self._save_feature_configs():
            feature.status = old_status
            feature.last_updated = _old_ts
            return False
        self._notify_status_change(feature_name, old_status, feature.status, user_id)
        
        self.logger.info(f"Feature {feature_name} disabled by {user_id or 'system'}")
        return True
    
    def get_feature_config(self, feature_name: str) -> Optional[FeatureConfig]:
        """获取功能配置"""
        return __import__('copy').deepcopy(self.features.get(feature_name))
    
    def get_all_features(self) -> Dict[str, FeatureConfig]:
        """获取所有功能配置"""
        return __import__('copy').deepcopy(self.features)
    
    def get_enabled_features(self) -> List[str]:
        """获取已启用的功能列表"""
        return [name for name, feature in self.features.items() 
                if self.is_feature_enabled(name)]
    
    def get_feature_status_summary(self) -> Dict[str, Any]:
        """获取功能状态摘要"""
        # iter220B: enabled 只计真启用(status+依赖),status 计数单列;
        # MAINTENANCE 漏计修复;配置降级披露,不假健康
        summary = {
            "total_features": len(self.features),
            "enabled_features": 0,
            "status_enabled_features": 0,
            "disabled_features": 0,
            "unavailable_features": 0,
            "maintenance_features": 0,
            "core_features": 0,
            "advanced_features": 0,
            "premium_features": 0,
            "config_degraded": bool(getattr(self, 'config_degraded', False)),
            "config_load_error": getattr(self, 'config_load_error', None),
            "degraded": bool(getattr(self, 'config_degraded', False)),
            "features": {}
        }

        for name, feature in self.features.items():
            # 统计数量
            if self.is_feature_enabled(name):
                summary["enabled_features"] += 1
            if feature.status == FeatureStatus.ENABLED:
                summary["status_enabled_features"] += 1
            elif feature.status == FeatureStatus.DISABLED:
                summary["disabled_features"] += 1
            elif feature.status == FeatureStatus.UNAVAILABLE:
                summary["unavailable_features"] += 1
            elif feature.status == FeatureStatus.MAINTENANCE:
                summary["maintenance_features"] += 1
            
            if feature.level == FeatureLevel.CORE:
                summary["core_features"] += 1
            elif feature.level == FeatureLevel.ADVANCED:
                summary["advanced_features"] += 1
            elif feature.level == FeatureLevel.PREMIUM:
                summary["premium_features"] += 1
            
            # 详细信息
            summary["features"][name] = {
                "status": feature.status.value,
                "level": feature.level.value,
                "enabled": self.is_feature_enabled(name),
                "description": feature.description,
                "require_restart": feature.require_restart,
                "dependencies": __import__('copy').deepcopy(feature.dependencies)
            }
        
        return summary
    
    def update_feature_config(self, feature_name: str, config_updates: Dict[str, Any],
                            user_id: str = None) -> bool:
        with self._get_save_lock():
            return self._update_feature_config_impl(feature_name, config_updates, user_id)

    def _update_feature_config_impl(self, feature_name: str, config_updates: Dict[str, Any],
                            user_id: str = None) -> bool:
        """更新功能配置(iter220B:容量/类型校验,超限整包拒绝不半应用)"""
        if feature_name not in self.features:
            return False
        if not isinstance(config_updates, dict) or not config_updates \
                or len(config_updates) > MAX_FEATURE_CONFIG_KEYS:
            self.logger.error(
                f"Feature {feature_name} config 更新非法: 须非空 dict "
                f"且 <={MAX_FEATURE_CONFIG_KEYS} 键")
            return False
        if any(not isinstance(k, str) or not k.strip() or len(k) > 128
               for k in config_updates):
            self.logger.error(f"Feature {feature_name} config 键非法拒绝")
            return False

        feature = self.features[feature_name]
        _merged = {**feature.config,
                   **__import__('copy').deepcopy(config_updates)}
        if len(_merged) > MAX_FEATURE_CONFIG_KEYS:
            self.logger.error(
                f"Feature {feature_name} config 合并后键数超上限拒绝")
            return False
        try:
            _blob = json.dumps(_merged, ensure_ascii=False,
                               allow_nan=False).encode('utf-8')
        except (TypeError, ValueError) as _e:
            self.logger.error(
                f"Feature {feature_name} config 不可严格序列化拒绝: {_e}")
            return False
        if len(_blob) > MAX_FEATURE_CONFIG_BYTES:
            self.logger.error(
                f"Feature {feature_name} config 超容量拒绝: "
                f"{len(_blob)} > {MAX_FEATURE_CONFIG_BYTES} 字节")
            return False
        old_config = __import__('copy').deepcopy(feature.config)
        old_updated = feature.last_updated
        feature.config = _merged
        feature.last_updated = time.time()
        if not self._save_feature_configs():
            # 迭代71: 保存失败回滚内存,不假生效重启回退
            feature.config = old_config
            feature.last_updated = old_updated
            self.logger.error(f"Feature {feature_name} config save failed, rolled back")
            return False
        if feature.require_restart:
            self.logger.info(f"Feature {feature_name} config updated, restart required")
        self.logger.info(f"Feature {feature_name} config updated by {user_id or 'system'}")
        return True
    
    def register_status_change_listener(self, listener_func):
        """注册状态变更监听器(同步/异步均可,通知时真调用)"""
        if not callable(listener_func):
            self.last_listener_error = 'listener not callable'
            return False
        if listener_func not in self.status_change_listeners and len(self.status_change_listeners) < 128:
            self.status_change_listeners.append(listener_func)
            return True
        return listener_func in self.status_change_listeners
    
    def _notify_status_change(self, feature_name: str, old_status: FeatureStatus, 
                            new_status: FeatureStatus, user_id: str = None):
        """通知功能状态变更"""
        change_event = {
            "feature_name": feature_name,
            "old_status": old_status.value,
            "new_status": new_status.value,
            "user_id": user_id,
            "timestamp": time.time()
        }
        
        # 调用所有监听器:异步无 loop 同步跑完,有 loop 存引用+done 回调收异常
        import inspect as _inspect
        if not hasattr(self, '_listener_tasks'):
            self._listener_tasks = set()
        receipt = {'delivered': 0, 'failed': 0, 'async_pending': 0, 'errors': []}
        from core.bool_parsing import receipt_ok as _receipt_ok
        for listener in list(self.status_change_listeners):
            try:
                # 每监听器独立事件副本:一监听器篡改不毒化后续/内部事件
                _result = listener(__import__('copy').deepcopy(change_event))
                if _inspect.iscoroutine(_result):
                    try:
                        _loop = asyncio.get_running_loop()
                    except RuntimeError:
                        _loop = None
                    if _loop is None:
                        _async_result = asyncio.run(_result)  # 同步上下文真跑完
                        if _receipt_ok(_async_result, none_ok=True, payload_ok=True):
                            receipt['delivered'] += 1
                        else:
                            receipt['failed'] += 1
                            receipt['errors'].append(f'listener receipt not ok: {_async_result!r}')
                            self.last_listener_error = receipt['errors'][-1]
                    else:
                        _task = _loop.create_task(_result)
                        self._listener_tasks.add(_task)
                        receipt['async_pending'] += 1

                        def _done(_t, _receipt=receipt, _self=self):
                            _self._listener_tasks.discard(_t)
                            if _t.cancelled():
                                _err = 'listener task cancelled'
                            elif _t.exception() is not None:
                                _err = str(_t.exception())
                            elif not __import__('core.bool_parsing', fromlist=['receipt_ok']).receipt_ok(
                                    _t.result(), none_ok=True, payload_ok=True):
                                _err = f'listener receipt not ok: {_t.result()!r}'
                            else:
                                _receipt['delivered'] += 1
                                _receipt['async_pending'] -= 1
                                return
                            _receipt['failed'] += 1
                            _receipt['async_pending'] -= 1
                            _receipt['errors'].append(_err)
                            _self.last_listener_error = _err
                            _self.logger.error(f"Status change listener failed: {_err}")
                        _task.add_done_callback(_done)
                elif _inspect.isgenerator(_result) or _inspect.isasyncgen(_result):
                    try:
                        _result.close()
                    except Exception:
                        pass
                    raise TypeError('listener returned generator, not consumed')
                elif _receipt_ok(_result, none_ok=True, payload_ok=True):
                    receipt['delivered'] += 1
                else:
                    receipt['failed'] += 1
                    receipt['errors'].append(f'listener receipt not ok: {_result!r}')
                    self.last_listener_error = receipt['errors'][-1]
            except Exception as e:
                receipt['failed'] += 1
                receipt['errors'].append(str(e))
                self.last_listener_error = str(e)
                self.logger.error(f"Status change listener failed: {e}")
        if receipt['failed'] == 0 and receipt['async_pending'] == 0:
            self.last_listener_error = None
        self.last_notify_receipt = __import__('copy').deepcopy(receipt)
        return __import__('copy').deepcopy(receipt)
    
    def reset_to_defaults(self, feature_name: str = None, user_id: str = None):
        with self._get_save_lock():
            return self._reset_to_defaults_impl(feature_name, user_id)

    def _reset_to_defaults_impl(self, feature_name: str = None, user_id: str = None):
        """重置为默认配置(iter220B:恢复默认 config+核依赖,不假启用)"""
        if feature_name and feature_name not in self.features:
            return False  # 未知功能不报重置成功
        _defaults = getattr(self, '_default_features', {}) or {}
        _targets = [feature_name] if feature_name else list(self.features)
        # 无默认留底的功能不得报重置成功(旧实例/手工构造)
        if any(n not in _defaults for n in _targets):
            self.logger.error("Feature reset 无默认配置留底拒绝假重置")
            return False
        _snapshot = {n: (f.status, f.last_updated,
                         __import__('copy').deepcopy(f.config))
                     for n, f in self.features.items()}
        _changed = []
        for name in _targets:
            feature = self.features[name]
            _old_status = feature.status
            feature.config = __import__('copy').deepcopy(
                _defaults[name].config)
            if feature.enabled_by_default:
                # 依赖未满足标 UNAVAILABLE,不盖 ENABLED 冒充可用
                feature.status = FeatureStatus.ENABLED \
                    if self._check_dependencies(feature.dependencies) \
                    else FeatureStatus.UNAVAILABLE
            else:
                feature.status = FeatureStatus.DISABLED
            feature.last_updated = time.time()
            if feature.status != _old_status:
                _changed.append((name, _old_status, feature.status))
            self.logger.info(
                f"Feature {name} reset to defaults by {user_id or 'system'}")
        if not self._save_feature_configs():
            # 保存失败回滚内存(status+config),禁用不在内存复活
            for n, (st, lu, cfg) in _snapshot.items():
                if n in self.features:
                    self.features[n].status = st
                    self.features[n].last_updated = lu
                    self.features[n].config = cfg
            self.logger.error("Feature reset保存失败已回滚")
            return False
        for _name, _old, _new in _changed:
            self._notify_status_change(_name, _old, _new, user_id)
        return True
    
    def get_user_preferences(self, user_id: str) -> Dict[str, Any]:
        """获取用户偏好设置"""
        return __import__('copy').deepcopy(self.user_overrides.get(user_id, {}))
    
    def set_user_preferences(self, user_id: str, preferences: Dict[str, Any]):
        """设置用户偏好(易失内存语义,深拷贝+容量上限)"""
        if not isinstance(user_id,str) or not user_id.strip() or len(user_id)>256: raise ValueError('user_id非法')
        if not isinstance(preferences,dict) or len(preferences)>256: raise ValueError('preferences须dict且<=256项')
        if user_id not in self.user_overrides and len(self.user_overrides)>=10000: raise ValueError('用户偏好注册表已达上限')
        self.user_overrides[user_id] = __import__('copy').deepcopy(preferences)
        self.logger.info(f"User preferences updated for {user_id}")
    
    def create_feature_toggle_ui_config(self) -> Dict[str, Any]:
        """创建功能切换UI配置"""
        ui_config = {
            "sections": [
                {
                    "title": "核心功能",
                    "description": "系统核心功能，无法禁用",
                    "features": []
                },
                {
                    "title": "高级功能",
                    "description": "可选的高级功能，可以根据需要启用或禁用",
                    "features": []
                },
                {
                    "title": "Premium功能",
                    "description": "需要付费订阅的高级功能",
                    "features": []
                }
            ]
        }
        
        for name, feature in self.features.items():
            feature_info = {
                "name": name,
                "title": name.replace("_", " ").title(),
                "description": feature.description,
                "status": feature.status.value,
                "enabled": self.is_feature_enabled(name),
                "level": feature.level.value,
                "require_restart": feature.require_restart,
                "dependencies": __import__('copy').deepcopy(feature.dependencies),
                "config": __import__('copy').deepcopy(feature.config)
            }
            
            # 根据级别添加到不同section
            if feature.level == FeatureLevel.CORE:
                ui_config["sections"][0]["features"].append(feature_info)
            elif feature.level == FeatureLevel.ADVANCED:
                ui_config["sections"][1]["features"].append(feature_info)
            elif feature.level == FeatureLevel.PREMIUM:
                ui_config["sections"][2]["features"].append(feature_info)
        
        return ui_config


# 全局实例
_feature_control_service = None

def get_feature_control_service() -> FeatureControlService:
    """获取全局功能控制服务实例"""
    global _feature_control_service
    if _feature_control_service is None:
        _feature_control_service = FeatureControlService()
    return _feature_control_service