"""
基础插件模板

提供生产级插件的标准实现框架，包括：
- 异步初始化
- 状态管理
- 配置管理
- 错误处理
- 健康检查

使用方法：
1. 继承 BasePluginTemplate
2. 实现必要的抽象方法
3. 根据需要覆盖其他方法
"""

from typing import Dict, List, Optional, Any
from abc import ABC, abstractmethod
import time
from datetime import datetime
from loguru import logger
from concurrent.futures import ThreadPoolExecutor, Future

from core.data_source_extensions import IDataSourcePlugin, PluginInfo, HealthCheckResult
from core.plugin_types import PluginType, AssetType, DataType
from core.cache_freshness import is_fresh_ts
from plugins.plugin_interface import PluginLifecycle


class BasePluginTemplate(IDataSourcePlugin, ABC):
    """
    基础插件模板

    提供生产级插件的标准实现，子类只需实现核心业务逻辑即可
    """

    def __init__(self):
        """初始化插件"""
        # 显式调用IDataSourcePlugin.__init__以确保plugin_state等属性被设置
        IDataSourcePlugin.__init__(self)

        # 确保plugin_state和initialized属性已设置（防御性检查）
        if not hasattr(self, 'plugin_state'):
            from plugins.plugin_interface import PluginLifecycle
            self.plugin_state = PluginLifecycle.CREATED
        if not hasattr(self, 'initialized'):
            self.initialized = False
        if not hasattr(self, 'last_error'):
            self.last_error = None

        self.logger = logger.bind(module=self.__class__.__name__)

        # 配置
        self.config = {}
        self.DEFAULT_CONFIG = self._get_default_config()

        # 插件基本信息（子类应覆盖）- 使用防御性设置，不覆盖子类已设置的值
        if not hasattr(self, 'plugin_id'):
            self.plugin_id = f"data_sources.{self.__class__.__name__}"
        if not hasattr(self, 'name'):
            self.name = "未命名插件"
        if not hasattr(self, 'version'):
            self.version = "1.0.0"
        if not hasattr(self, 'description'):
            self.description = "插件描述"
        if not hasattr(self, 'author'):
            self.author = "FactorWeave-Quant 开发团队"

        # 插件类型标识（子类应覆盖）
        if not hasattr(self, 'plugin_type'):
            self.plugin_type = PluginType.DATA_SOURCE_STOCK

        # 线程池（用于异步连接）
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"{self.name}_conn")

        # 健康检查
        self._last_health_check = 0
        self._health_check_interval = 300  # 5分钟
        self._health_score = None  # 未实测不假设满分
        self._last_health_result = None

        # 统计信息
        self._stats = {
            'total_requests': 0,
            'failed_requests': 0,
            'last_request_time': None,
            'average_response_time': 0.0
        }

    @abstractmethod
    def _get_default_config(self) -> Dict[str, Any]:
        """
        获取默认配置

        子类必须实现，返回插件特定的默认配置

        Returns:
            Dict[str, Any]: 默认配置字典
        """
        return {
            'timeout': 30,
            'max_retries': 3,
            'cache_duration': 300,
        }

    # 数值键域:键 -> (下限, 上限, 下限是否开区间, 是否须整数)
    _NUMERIC_RANGES = {
        'timeout': (0, 300, True, False),
        'max_retries': (0, 10, False, True),
        'max_failover_attempts': (0, 10, False, True),
        'cache_duration': (0, 86400, False, False),
        'cache_ttl': (0, 86400, False, False),
        'pool_connections': (1, 1000, False, True),
        'pool_maxsize': (1, 1000, False, True),
        'max_connections': (1, 1000, False, True),
        'rate_limit_per_minute': (1, 10000000, False, True),
        'rate_limit_per_second': (1, 1000000, False, True),
        'retry_backoff_factor': (0, 60, False, False),
        'heartbeat_interval': (0, 86400, True, False),
        'reconnect_delay': (0, 86400, False, False),
        'max_reconnect_delay': (0, 86400, True, False),
        'failover_cooldown': (0, 86400, False, False),
        'validation_threshold': (0, 1, False, False),
    }

    def _validate_config_values(self, values: Dict[str, Any]):
        """逐项校验传入键(白名单=DEFAULT_CONFIG键+enabled)。

        返回 (error|None, 归一化后的值 dict);任一垃圾整批拒绝,
        调用方不得半应用。类型以默认值类型为契约:字符串键不收
        数字 api_key、bool 键走 strict_bool、数值键有限且在域内。
        """
        import math as _math
        from core.bool_parsing import strict_bool, is_valid_bool_value
        if not isinstance(values, dict):
            return f"config_type_invalid:{type(values).__name__}", None
        _allowed = set(self.DEFAULT_CONFIG) | {'enabled'}
        _unknown = sorted(str(k) for k in values if k not in _allowed)
        if _unknown:
            return f"config_unknown_keys:{_unknown}", None
        out = {}
        for key, val in values.items():
            if key == 'enabled':
                if not is_valid_bool_value(val):
                    return "config_enabled_invalid", None
                out[key] = strict_bool(val, default=False)
                continue
            default = self.DEFAULT_CONFIG.get(key)
            if isinstance(default, bool):
                if not is_valid_bool_value(val):
                    return f"config_{key}_invalid", None
                out[key] = strict_bool(val, default=False)
            elif isinstance(default, str):
                if not isinstance(val, str):
                    return f"config_{key}_invalid", None
                if key in ('base_url', 'ws_url') and val.strip() \
                        and '://' not in val:
                    return f"config_{key}_invalid", None
                out[key] = val
            elif isinstance(default, dict):
                if not isinstance(val, dict) or not self._valid_config_dict(val):
                    return f"config_{key}_invalid", None
                out[key] = val
            elif isinstance(default, (list, tuple)):
                if not isinstance(val, (list, tuple)):
                    return f"config_{key}_invalid", None
                out[key] = val
            elif isinstance(default, (int, float)):
                _lo, _hi, _open, _int_only = self._NUMERIC_RANGES.get(
                    key, (0 if default >= 0 else None, None, False,
                          isinstance(default, int)))
                if isinstance(val, bool) or not isinstance(val, (int, float)) \
                        or not _math.isfinite(val):
                    return f"config_{key}_invalid", None
                if _int_only and not isinstance(val, int):
                    return f"config_{key}_invalid", None
                if _lo is not None and (val <= _lo if _open else val < _lo):
                    return f"config_{key}_invalid", None
                if _hi is not None and val > _hi:
                    return f"config_{key}_invalid", None
                out[key] = val
            elif default is None:
                out[key] = val
            else:
                if not isinstance(val, type(default)):
                    return f"config_{key}_invalid", None
                out[key] = val
        return None, out

    @classmethod
    def _valid_config_dict(cls, val, _depth=0) -> bool:
        if _depth > 3:
            return False
        for k, v in val.items():
            if not isinstance(k, str):
                return False
            if isinstance(v, dict):
                if not cls._valid_config_dict(v, _depth + 1):
                    return False
            elif isinstance(v, (list, tuple)):
                if not all(isinstance(x, str) for x in v):
                    return False
            elif not isinstance(v, (str, int, float, bool)) or v is None:
                return False
            elif isinstance(v, float):
                import math as _m
                if not _m.isfinite(v):
                    return False
        return True

    def initialize(self, config: Dict[str, Any] = None) -> bool:
        """
        同步初始化插件（快速，不做网络连接）

        白名单(DEFAULT_CONFIG键+enabled)+逐项校验,整批通过才
        原子赋值;enabled=False 置 DEACTIVATED 返 False,无参/无
        enabled 键重初始化不复活显式禁用。
        """
        import copy as _c
        _old_config = getattr(self, 'config', {})
        _old_rate_limit = getattr(self, '_rate_limit', None)
        try:
            if config is None:
                config = {}
            if not isinstance(config, dict):
                raise ValueError(f"config_type_invalid:{type(config).__name__}")
            _err, _vals = self._validate_config_values(config)
            if 'enabled' in config:
                from core.bool_parsing import is_valid_bool_value, strict_bool
                if not is_valid_bool_value(config['enabled']):
                    raise ValueError("config_enabled_invalid")
                if not strict_bool(config['enabled'], default=False):
                    # 显式禁用 fail-closed:其余键即使垃圾也不应用,
                    # 但禁用意图生效,不假启用
                    self._explicitly_disabled = True
                    self.enabled = False
                    self.initialized = False
                    self.plugin_state = PluginLifecycle.DEACTIVATED
                    self.last_error = _err or "config_disabled"
                    self.logger.warning(f"{self.name} 配置enabled=false,不初始化")
                    return False
            elif getattr(self, '_explicitly_disabled', False):
                self.initialized = False
                self.plugin_state = PluginLifecycle.DEACTIVATED
                self.last_error = "config_disabled"
                self.logger.warning(f"{self.name} 已显式禁用,无参重初始化不复活")
                return False
            if _err:
                raise ValueError(_err)

            self.plugin_state = PluginLifecycle.INITIALIZING
            merged = _c.deepcopy(self.DEFAULT_CONFIG)
            merged.update(_c.deepcopy(
                {k: v for k, v in _vals.items() if k != 'enabled'}))
            merged['enabled'] = True
            self.config = merged

            from core.bool_parsing import receipt_ok as _rok_i
            if not _rok_i(self._check_dependencies()):
                raise ImportError("依赖检查失败")
            if not _rok_i(self._validate_config()):
                raise ValueError("配置验证失败")

            self._explicitly_disabled = False
            self.enabled = True
            self.initialized = True
            self.last_error = None
            self.plugin_state = PluginLifecycle.INITIALIZED
            self.logger.info(f"{self.name} 初始化成功")
            return True

        except Exception as e:
            # 原子回滚:失败不半应用新配置
            self.config = _old_config
            if _old_rate_limit is not None:
                self._rate_limit = _old_rate_limit
            self.initialized = False
            self.last_error = str(e)
            self.plugin_state = PluginLifecycle.FAILED
            self.logger.error(f"{self.name} 初始化失败: {e}")
            return False

    @abstractmethod
    def _check_dependencies(self) -> bool:
        """
        检查依赖是否满足

        子类应实现此方法，检查必要的第三方库、API密钥等

        Returns:
            bool: 依赖是否满足
        """
        return True

    def _validate_config(self) -> bool:
        """
        验证配置是否有效

        子类可以覆盖此方法实现特定的配置验证逻辑

        Returns:
            bool: 配置是否有效
        """
        # 全键逐项校验(未知键/垃圾值/NaN/bool冒充数值一律拒绝)
        _err, _ = self._validate_config_values(
            {k: v for k, v in (self.config or {}).items()})
        if _err:
            self.logger.error(f"配置校验失败: {_err}")
            return False
        return True

    def _do_connect(self) -> bool:
        """
        异步连接实现（后台线程执行）

        子类应实现此方法，执行实际的连接和测试逻辑

        Returns:
            bool: 连接是否成功
        """
        try:
            self.plugin_state = PluginLifecycle.CONNECTING
            self.logger.info(f"{self.name} 开始连接...")

            from core.bool_parsing import receipt_ok
            if receipt_ok(self._establish_connection()):
                self.plugin_state = PluginLifecycle.CONNECTED
                self._probe_ok_at = datetime.now()
                self.logger.info(f"{self.name} 连接成功")
                return True
            else:
                self.plugin_state = PluginLifecycle.FAILED
                self.logger.error(f"{self.name} 连接失败")
                return False

        except Exception as e:
            self.plugin_state = PluginLifecycle.FAILED
            self.last_error = str(e)
            self.logger.error(f"{self.name} 连接异常: {e}")
            return False

    @abstractmethod
    def _establish_connection(self) -> bool:
        """
        建立连接

        子类必须实现，执行实际的连接逻辑（如测试API、建立WebSocket等）

        Returns:
            bool: 连接是否成功(基类未实现,默认未验证=False)
        """
        return False

    def is_connected(self) -> bool:
        """
        检查是否已连接

        Returns:
            bool: 是否已连接
        """
        from core.bool_parsing import strict_bool as _sb_c
        if not (_sb_c(getattr(self,'initialized',False)) and self.plugin_state == PluginLifecycle.CONNECTED):
            return False
        from core.cache_freshness import is_fresh_dt as _ifd
        return _ifd(getattr(self, '_probe_ok_at', None), 300)  # 探活过期不冒充已连接

    def health_check(self) -> HealthCheckResult:
        """
        健康检查

        Returns:
            HealthCheckResult: 健康检查结果
        """
        try:
            # 避免频繁检查
            current_time = time.time()
            if (self._last_health_result is not None
                    and is_fresh_ts(self._last_health_check, self._health_check_interval, now=current_time)):
                cached = self._last_health_result
                return HealthCheckResult(
                    is_healthy=cached.is_healthy,
                    message=cached.message + " (缓存)",
                    extra_info={**(cached.extra_info or {}), 'cached': True}
                )

            # 执行健康检查;时间戳只在探活落结论后更新,
            # 否则探活抛异常后旧健康+新时间戳下次命中缓存假健康
            from core.bool_parsing import receipt_ok as _rok_h
            is_healthy = _rok_h(self._perform_health_check())
            self._last_health_check = current_time
            if is_healthy:
                self._probe_ok_at = datetime.now()
            elif self.plugin_state == PluginLifecycle.CONNECTED:
                self.plugin_state = PluginLifecycle.FAILED

            # 计算健康度
            # 首测以实测结果为基,不编造0.6/0.4先验分
            if self._health_score is None:
                self._health_score = 1.0 if is_healthy else 0.0
            else:
                self._health_score = min(1.0, self._health_score + 0.1) if is_healthy else max(0.0, self._health_score - 0.2)

            # 计算错误率
            error_rate = 0.0
            if self._stats['total_requests'] > 0:
                error_rate = self._stats['failed_requests'] / self._stats['total_requests']

            _degraded = error_rate >= 1.0 and self._stats['total_requests'] > 0
            result = HealthCheckResult(
                is_healthy=is_healthy and self._health_score > 0.5 and not _degraded,
                message=f"健康度: {self._health_score:.2f}, 错误率: {error_rate:.2%}",
                extra_info={
                    'health_score': self._health_score,
                    'error_rate': error_rate,
                    'total_requests': self._stats['total_requests'],
                    'failed_requests': self._stats['failed_requests'],
                    'degraded': _degraded,
                    'status': 'degraded' if _degraded else ('healthy' if is_healthy else 'unhealthy')
                }
            )
            self._last_health_result = result
            return result

        except Exception as e:
            self._last_health_result = None
            self._last_health_check = 0
            self.logger.error(f"健康检查异常: {e}")
            return HealthCheckResult(
                is_healthy=False,
                message=f"健康检查失败: {e}",
                extra_info={'health_score': 0.0, 'error': str(e)}
            )

    @abstractmethod
    def _perform_health_check(self) -> bool:
        """
        执行健康检查

        子类应实现此方法，执行实际的健康检查逻辑

        Returns:
            bool: 是否健康
        """
        return self.is_connected()

    def disconnect(self) -> bool:
        """断开连接;cleanup失败回执置ERROR/degraded清探活,不报已断开。"""
        try:
            from core.bool_parsing import receipt_ok
            _r = self._cleanup()
            if not receipt_ok(_r, none_ok=True):
                raise RuntimeError(f"cleanup回执非成功: {_r!r}")
            self._last_health_result = None
            self._last_health_check = 0
            self._probe_ok_at = None
            self.initialized = False
            self.plugin_state = PluginLifecycle.CREATED
            self.logger.info(f"{self.name} 已断开连接")
            return True
        except Exception as e:
            self._last_health_result = None
            self._last_health_check = 0
            self._probe_ok_at = None
            self.initialized = False
            self.plugin_state = PluginLifecycle.ERROR
            self.last_error = f"disconnect_failed:{e}"
            self.logger.error(f"断开连接失败: {e}")
            return False

    @abstractmethod
    def _cleanup(self):
        """
        清理资源

        子类应实现此方法，执行资源清理逻辑（如关闭连接、释放资源等）
        """
        pass

    def _record_request(self, success: bool, response_time: float = 0.0):
        """
        记录请求统计

        Args:
            success: 请求是否成功
            response_time: 响应时间（秒）
        """
        self._stats['total_requests'] += 1
        if not success:
            self._stats['failed_requests'] += 1

        self._stats['last_request_time'] = datetime.now()

        # 计算平均响应时间（指数移动平均）
        if response_time > 0:
            alpha = 0.3
            self._stats['average_response_time'] = (
                alpha * response_time +
                (1 - alpha) * self._stats['average_response_time']
            )

    def get_plugin_info(self) -> PluginInfo:
        """
        获取插件信息

        Returns:
            PluginInfo: 插件信息对象
        """
        return PluginInfo(
            id=getattr(self, 'plugin_id', self.__class__.__name__),
            name=self.name,
            version=self.version,
            author=self.author,
            description=self.description,
            supported_asset_types=self.get_supported_asset_types(),
            supported_data_types=self.get_supported_data_types(),
            capabilities={}
        )

    @abstractmethod
    def get_supported_asset_types(self) -> List[AssetType]:
        """
        获取支持的资产类型

        子类必须实现

        Returns:
            List[AssetType]: 支持的资产类型列表
        """
        return [AssetType.STOCK_A]

    @abstractmethod
    def get_supported_data_types(self) -> List[DataType]:
        """
        获取支持的数据类型

        子类必须实现

        Returns:
            List[DataType]: 支持的数据类型列表
        """
        return [DataType.HISTORICAL_KLINE, DataType.REAL_TIME_QUOTE]

    # ===================================================================
    # 系统期望的数据源接口方法（鸭子类型）
    # ===================================================================

    def connect(self, **kwargs) -> bool:
        """
        连接数据源

        这是系统期望的连接方法，调用内部的_do_connect逻辑

        Args:
            **kwargs: 连接参数

        Returns:
            bool: 连接是否成功
        """
        try:
            if getattr(self, '_explicitly_disabled', False):
                self.last_error = "config_disabled"
                self.plugin_state = PluginLifecycle.DEACTIVATED
                return False
            if self.plugin_state == PluginLifecycle.CONNECTED:
                if self.is_connected():
                    return True
                self.plugin_state = PluginLifecycle.CREATED  # 探活过期触发重连

            # 触发异步连接（如果尚未连接）
            if self.plugin_state in (PluginLifecycle.CREATED, PluginLifecycle.INITIALIZED, PluginLifecycle.FAILED):
                self.plugin_state = PluginLifecycle.INITIALIZING
                # 调用_do_connect建立连接
                result = self._do_connect()
                return result

            # 如果正在连接中，等待连接完成
            if self.plugin_state == PluginLifecycle.CONNECTING:
                return self.wait_until_ready(timeout=30.0)

            return self.is_ready()
        except Exception as e:
            logger.error(f"[{self.__class__.__name__}] 连接失败: {e}")
            self.last_error = str(e)
            return False

    def get_connection_info(self):
        """
        获取连接信息

        Returns:
            ConnectionInfo: 连接信息对象
        """
        from core.data_source_extensions import ConnectionInfo
        return ConnectionInfo(
            source_name=self.name,
            is_connected=self.is_connected(),
            last_connected_time=getattr(self, '_probe_ok_at', None),
            connection_state=self.plugin_state.value if hasattr(self.plugin_state, 'value') else str(self.plugin_state),
            error_message=self.last_error
        )

    def get_asset_list(self, asset_type, market: str = None):
        """
        获取资产列表

        Args:
            asset_type: 资产类型
            market: 市场代码（可选）

        Returns:
            List: 资产列表（通常为DataFrame或list）
        """
        logger.warning(f"[{self.__class__.__name__}] get_asset_list 未实现，返回空列表")
        self.last_error = 'not_implemented:get_asset_list'
        return []

    def get_real_time_quotes(self, symbols: list):
        """
        获取实时行情数据

        Args:
            symbols: 股票代码列表

        Returns:
            pd.DataFrame: 实时行情数据
        """
        logger.warning(f"[{self.__class__.__name__}] get_real_time_quotes 未实现，返回空DataFrame")
        self.last_error = 'not_implemented:get_real_time_quotes'
        import pandas as pd
        _df = pd.DataFrame(); _df.attrs['error'] = self.last_error; return _df

    @property
    def plugin_info(self):
        """
        plugin_info 属性（向后兼容）

        Returns:
            PluginInfo: 插件信息
        """
        return self.get_plugin_info()

    def __del__(self):
        """析构函数，强制释放线程池资源"""
        try:
            if hasattr(self, '_executor') and self._executor:
                self._executor.shutdown(wait=True)
                self._executor = None
        except Exception:
            pass

    def cleanup(self) -> None:
        """清理资源（线程池等）"""
        try:
            if hasattr(self, '_executor') and self._executor:
                self._executor.shutdown(wait=True)
                self._executor = None
        except Exception as e:
            self.logger.warning(f"cleanup failed: {e}")


# 使用示例
if __name__ == "__main__":
    # 这是一个抽象类，不能直接实例化
    # 子类应该继承并实现所有抽象方法
    pass
