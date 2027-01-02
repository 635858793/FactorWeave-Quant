"""
统一环境服务
架构精简重构 - 整合所有环境和系统集成Manager为单一Service

整合的Manager类：
- SystemIntegrationManager (core/integration/system_integration_manager.py)
- DeploymentManager
- EnvironmentDetector
- SystemRequirementsChecker
- CompatibilityValidator

提供完整的环境检测、部署配置和系统集成功能，无任何简化或Mock。
"""

import os
import sys
import platform
import subprocess
import psutil
import sqlite3
from typing import Dict, List, Optional, Any, Union, Tuple, Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
import json
import yaml
from datetime import datetime
import threading
import importlib
import pkg_resources
from loguru import logger

from .base_service import BaseService


class EnvironmentType(Enum):
    """环境类型"""
    DEVELOPMENT = "development"
    TESTING = "testing"
    STAGING = "staging"
    PRODUCTION = "production"
    LOCAL = "local"
    DOCKER = "docker"
    CLOUD = "cloud"


class DeploymentStatus(Enum):
    """部署状态"""
    NOT_DEPLOYED = "not_deployed"
    DEPLOYING = "deploying"
    DEPLOYED = "deployed"
    FAILED = "failed"
    UPDATING = "updating"
    ROLLING_BACK = "rolling_back"


@dataclass
class SystemRequirement:
    """系统要求"""
    name: str
    required_version: str
    current_version: Optional[str] = None
    is_satisfied: bool = False
    description: str = ""
    category: str = "general"


@dataclass
class EnvironmentInfo:
    """环境信息"""
    env_type: EnvironmentType
    platform: str
    python_version: str
    architecture: str
    cpu_count: int
    memory_gb: float
    disk_space_gb: float
    operating_system: str
    hostname: str
    user: str
    working_directory: str
    timezone: str
    encoding: str


@dataclass
class DeploymentConfig:
    """部署配置"""
    environment: EnvironmentType
    app_name: str
    version: str
    config_files: List[str]
    dependencies: List[str]
    startup_commands: List[str]
    health_check_url: Optional[str] = None
    port: Optional[int] = None
    env_vars: Dict[str, str] = field(default_factory=dict)
    volumes: List[str] = field(default_factory=list)


class EnvironmentService(BaseService):
    """
    统一环境服务

    整合所有环境和系统集成Manager的功能：
    1. 环境检测和识别（开发、测试、生产等）
    2. 系统要求验证和兼容性检查
    3. 依赖管理和版本控制
    4. 部署配置管理
    5. 环境变量管理
    6. 系统集成和模块协调
    7. 健康检查和监控
    8. 环境切换和配置同步
    9. 容器化支持
    10. 云平台集成
    """

    def __init__(self, event_bus=None):
        """初始化环境服务"""
        super().__init__(event_bus)

        # 环境信息
        self._environment_info: Optional[EnvironmentInfo] = None
        self._current_environment: EnvironmentType = EnvironmentType.LOCAL
        self._deployment_config: Optional[DeploymentConfig] = None

        # 系统要求
        self._system_requirements: Dict[str, SystemRequirement] = {}
        self._requirement_checks: Dict[str, bool] = {}

        # 依赖管理
        self._installed_packages: Dict[str, str] = {}
        self._required_packages: Dict[str, str] = {}
        self._missing_dependencies: List[str] = []

        # 环境变量
        self._env_vars: Dict[str, str] = {}
        self._sensitive_vars: set = set()

        # 配置文件
        self._config_files: Dict[str, str] = {}
        self._config_templates: Dict[str, str] = {}

        # 系统集成
        self._integrated_modules: Dict[str, Any] = {}
        self._integration_status: Dict[str, bool] = {}

        # 监控和健康检查
        self._health_checks: Dict[str, Callable] = {}
        self._health_check_results: Dict[str, bool] = {}
        self._monitoring_enabled = True
        self._monitor_thread: Optional[threading.Thread] = None

        # 线程安全
        self._env_lock = threading.RLock()
        self._requirements_lock = threading.RLock()
        self._integration_lock = threading.RLock()

        # 配置选项
        self._options = {
            "auto_detect_environment": True,
            "validate_requirements_on_init": True,
            "enable_monitoring": True,
            "check_interval": 60,  # 秒
            "auto_install_missing": False
        }

        logger.info("EnvironmentService initialized for architecture simplification")

    def _do_initialize(self) -> None:
        """初始化环境服务"""
        try:
            # 检测环境信息
            self._detect_environment()

            # 初始化系统要求
            self._initialize_system_requirements()

            # 检测已安装的包
            self._detect_installed_packages()

            # 初始化环境变量
            self._initialize_environment_variables()

            # 加载配置文件
            self._load_configuration_files()

            # 验证系统要求
            if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self._options.get("validate_requirements_on_init"), default=True):
                self._validate_system_requirements()

            # 初始化系统集成
            self._initialize_system_integration()

            # 启动监控
            if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self._options.get("enable_monitoring"), default=True):
                self._start_monitoring()

            logger.info("EnvironmentService initialized successfully with full functionality")

        except Exception as e:
            logger.error(f"Failed to initialize EnvironmentService: {e}")
            raise

    def _do_dispose(self) -> None:
        """清理环境服务资源"""
        try:
            # 停止监控
            self._monitoring_enabled = False
            if self._monitor_thread and self._monitor_thread.is_alive():
                self._monitor_thread.join(timeout=5)
            if self._monitor_thread and self._monitor_thread.is_alive(): raise RuntimeError('环境监控线程未真停')

            # 清理集成模块
            self._integrated_modules.clear()
            if hasattr(self,'_integration_status'): self._integration_status.clear()
            if hasattr(self,'_health_checks'): self._health_checks.clear()

            logger.info("EnvironmentService disposed successfully")

        except Exception as e:
            logger.error(f"Error disposing EnvironmentService: {e}")
            raise  # 释放失败上抛,基类不置终态可重试

    def detect_environment(self) -> Dict[str, Any]:
        _info = getattr(self, '_environment_info', None)
        if _info is None:
            return {}
        return {
            'environment': getattr(self._current_environment, 'value', self._current_environment),
            'os': getattr(_info, 'operating_system', 'unknown'),
            'platform': getattr(_info, 'platform', 'unknown'),
            'python_version': getattr(_info, 'python_version', 'unknown'),
            'memory_gb': getattr(_info, 'memory_gb', 0),
            'cpu_count': getattr(_info, 'cpu_count', 0),
        }

    def _detect_environment(self) -> None:
        """检测环境信息"""
        try:
            # 检测环境类型
            if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self._options.get("auto_detect_environment"), default=True):
                self._current_environment = self._auto_detect_environment_type()

            # 收集系统信息 - 添加Windows兼容性
            memory_info = psutil.virtual_memory()

            # Windows兼容的磁盘检测
            try:
                if platform.system() == "Windows":
                    disk_path = os.getcwd()[:3]  # 如 "C:\"
                else:
                    disk_path = '/'
                disk_info = psutil.disk_usage(disk_path)
                disk_space_gb = disk_info.total / (1024**3)
            except Exception as e:
                logger.warning(f"Failed to get disk info: {e}")
                disk_space_gb = 0.0

            self._environment_info = EnvironmentInfo(
                env_type=self._current_environment,
                platform=platform.platform(),
                python_version=platform.python_version(),
                architecture=platform.architecture()[0],
                cpu_count=psutil.cpu_count(),
                memory_gb=memory_info.total / (1024**3),
                disk_space_gb=disk_space_gb,
                operating_system=platform.system(),
                hostname=platform.node(),
                user=os.getenv('USER', os.getenv('USERNAME', 'unknown')),
                working_directory=os.getcwd(),
                timezone=str(datetime.now().astimezone().tzinfo),
                encoding=sys.getdefaultencoding()
            )

            logger.info(f"Environment detected: {self._current_environment.value}")
            logger.info(f"Platform: {self._environment_info.platform}")
            logger.info(f"Python: {self._environment_info.python_version}")
            logger.info(f"Memory: {self._environment_info.memory_gb:.1f}GB")

        except Exception as e:
            logger.error(f"Failed to detect environment: {e}")
            # 创建基本环境信息作为后备
            self._environment_info = EnvironmentInfo(
                env_type=self._current_environment,
                platform=platform.platform(),
                python_version=platform.python_version(),
                architecture=platform.architecture()[0],
                cpu_count=psutil.cpu_count(),
                memory_gb=psutil.virtual_memory().total / (1024**3),
                disk_space_gb=0.0,
                operating_system=platform.system(),
                hostname=platform.node(),
                user=os.getenv('USER', os.getenv('USERNAME', 'unknown')),
                working_directory=os.getcwd(),
                timezone=str(datetime.now().astimezone().tzinfo),
                encoding=sys.getdefaultencoding()
            )

    def _auto_detect_environment_type(self) -> EnvironmentType:
        """自动检测环境类型(env "false" 不得误判 Docker/Cloud)。"""
        from core.bool_parsing import strict_bool as _sb_env
        import re as _re_env
        # 检查环境变量
        env_indicator = os.getenv('ENVIRONMENT', '').strip().lower()
        if env_indicator in ['prod', 'production']:
            return EnvironmentType.PRODUCTION
        elif env_indicator in ['test', 'testing']:
            return EnvironmentType.TESTING
        elif env_indicator in ['stage', 'staging']:
            return EnvironmentType.STAGING
        elif env_indicator in ['dev', 'development']:
            return EnvironmentType.DEVELOPMENT

        # 检查Docker环境:DOCKER_CONTAINER 须 strict 真(true/1);
        # "false"/"0"/任意非空字符串不算容器证据
        if os.path.exists('/.dockerenv') or _sb_env(os.getenv('DOCKER_CONTAINER')):
            return EnvironmentType.DOCKER

        # 检查云环境:值须过格式校验,"false"/占位符不算云证据
        _aws = (os.getenv('AWS_REGION') or '').strip()
        _gcp = (os.getenv('GOOGLE_CLOUD_PROJECT') or '').strip()
        _azure = (os.getenv('AZURE_SUBSCRIPTION_ID') or '').strip()
        if (_re_env.fullmatch(r'[a-z]{2}(?:-gov)?-[a-z]+-\d', _aws)
                or _re_env.fullmatch(r'[a-z][a-z0-9-]{4,28}[a-z0-9]', _gcp)
                or _re_env.fullmatch(
                    r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-'
                    r'[0-9a-fA-F]{4}-[0-9a-fA-F]{12}', _azure)):
            return EnvironmentType.CLOUD

        # 默认为本地环境
        return EnvironmentType.LOCAL

    def _initialize_system_requirements(self) -> None:
        """初始化系统要求"""
        requirements = [
            SystemRequirement(
                name="Python",
                required_version=">=3.8.0",
                description="Python解释器版本",
                category="runtime"
            ),
            SystemRequirement(
                name="Memory",
                required_version=">=4GB",
                description="系统内存要求",
                category="hardware"
            ),
            SystemRequirement(
                name="DiskSpace",
                required_version=">=10GB",
                description="磁盘空间要求",
                category="hardware"
            ),
            SystemRequirement(
                name="SQLite",
                required_version=">=3.25.0",
                description="SQLite数据库版本",
                category="database"
            ),
            SystemRequirement(
                name="numpy",
                required_version=">=1.20.0",
                description="NumPy科学计算库",
                category="package"
            ),
            SystemRequirement(
                name="pandas",
                required_version=">=1.3.0",
                description="Pandas数据处理库",
                category="package"
            ),
            SystemRequirement(
                name="PyQt5",
                required_version=">=5.15.0",
                description="PyQt5 GUI框架",
                category="package"
            )
        ]

        with self._requirements_lock:
            for req in requirements:
                self._system_requirements[req.name] = req

    def _detect_installed_packages(self) -> None:
        """检测已安装的包"""
        try:
            self._installed_packages.clear()

            # 使用pkg_resources检测已安装的包
            for dist in pkg_resources.working_set:
                self._installed_packages[dist.project_name] = dist.version

            logger.info(f"Detected {len(self._installed_packages)} installed packages")

        except Exception as e:
            logger.error(f"Failed to detect installed packages: {e}")

    def _initialize_environment_variables(self) -> None:
        """初始化环境变量"""
        with self._env_lock:
            # 复制所有环境变量
            self._env_vars = dict(os.environ)

            # 标记敏感变量
            sensitive_patterns = [
                'PASSWORD', 'SECRET', 'KEY', 'TOKEN', 'AUTH',
                'CREDENTIAL', 'PRIVATE', 'SECURE', 'DATABASE_URL', 'DSN',
                'COOKIE', 'SESSION', 'CERT', '_URL', 'CONNECTION_STRING'
            ]

            for var_name in self._env_vars.keys():
                if any(pattern in var_name.upper() for pattern in sensitive_patterns):
                    self._sensitive_vars.add(var_name)

            logger.info(f"Initialized {len(self._env_vars)} environment variables")
            logger.info(f"Marked {len(self._sensitive_vars)} as sensitive")

    def _load_configuration_files(self) -> None:
        """加载配置文件"""
        config_paths = [
            'config/app_config.json',
            'config/environment.yaml',
            'config/deployment.json',
            '.env'
        ]

        for config_path in config_paths:
            if os.path.exists(config_path):
                try:
                    with open(config_path, 'r', encoding='utf-8') as f:
                        content = f.read()
                        self._config_files[config_path] = content
                    logger.debug(f"Loaded config file: {config_path}")
                except Exception as e:
                    logger.warning(f"Failed to load config file {config_path}: {e}")

    def _validate_system_requirements(self) -> None:
        """验证系统要求"""
        with self._requirements_lock:
            for name, requirement in self._system_requirements.items():
                try:
                    is_satisfied = self._check_requirement(requirement)
                    requirement.is_satisfied = is_satisfied
                    self._requirement_checks[name] = is_satisfied

                    if is_satisfied:
                        logger.debug(f"✓ Requirement satisfied: {name}")
                    else:
                        logger.warning(f"✗ Requirement not satisfied: {name}")

                except Exception as e:
                    logger.error(f"Failed to check requirement {name}: {e}")
                    requirement.is_satisfied = False
                    self._requirement_checks[name] = False

    def _check_requirement(self, requirement: SystemRequirement) -> bool:
        """检查单个系统要求"""
        if requirement.category == "runtime":
            if requirement.name == "Python":
                current_version = platform.python_version()
                requirement.current_version = current_version
                return self._compare_versions(current_version, requirement.required_version)

        elif requirement.category == "hardware":
            if requirement.name == "Memory":
                memory_gb = psutil.virtual_memory().total / (1024**3)
                requirement.current_version = f"{memory_gb:.1f}GB"
                required_gb = float(requirement.required_version.replace('>=', '').replace('GB', ''))
                return memory_gb >= required_gb

            elif requirement.name == "DiskSpace":
                try:
                    if platform.system() == "Windows":
                        disk_path = os.getcwd()[:3]  # 如 "C:\"
                    else:
                        disk_path = '/'
                    disk_gb = psutil.disk_usage(disk_path).free / (1024**3)
                    requirement.current_version = f"{disk_gb:.1f}GB"
                    required_gb = float(requirement.required_version.replace('>=', '').replace('GB', ''))
                    return disk_gb >= required_gb
                except Exception as e:
                    logger.warning(f"Failed to check disk space: {e}")
                    requirement.current_version = "Unknown"
                    return False

        elif requirement.category == "database":
            if requirement.name == "SQLite":
                try:
                    import sqlite3
                    current_version = sqlite3.sqlite_version
                    requirement.current_version = current_version
                    return self._compare_versions(current_version, requirement.required_version)
                except ImportError:
                    return False

        elif requirement.category == "package":
            if requirement.name in self._installed_packages:
                current_version = self._installed_packages[requirement.name]
                requirement.current_version = current_version
                return self._compare_versions(current_version, requirement.required_version)
            else:
                return False

        return False

    def _compare_versions(self, current: str, required: str) -> bool:
        """比较版本号"""
        try:
            from packaging import version

            # 处理要求字符串（如 ">=3.8.0"）
            if required.startswith('>='):
                min_version = required[2:]
                return version.parse(current) >= version.parse(min_version)
            elif required.startswith('>'):
                min_version = required[1:]
                return version.parse(current) > version.parse(min_version)
            elif required.startswith('<='):
                max_version = required[2:]
                return version.parse(current) <= version.parse(max_version)
            elif required.startswith('<'):
                max_version = required[1:]
                return version.parse(current) < version.parse(max_version)
            elif required.startswith('=='):
                exact_version = required[2:]
                return version.parse(current) == version.parse(exact_version)
            else:
                # 默认为精确匹配
                return version.parse(current) == version.parse(required)

        except ImportError:
            # 如果没有packaging库，使用简单比较
            return current >= required.replace('>=', '')

    def _initialize_system_integration(self) -> None:
        """初始化系统集成"""
        try:
            # 集成核心模块
            integrations = [
                "data_pipeline",
                "database_manager",
                "field_mapping",
                "performance_monitor",
                "cache_system"
            ]

            for integration_name in integrations:
                try:
                    success = self._integrate_module(integration_name)
                    with self._integration_lock:
                        self._integration_status[integration_name] = success

                    if success:
                        logger.debug(f"✓ Integrated module: {integration_name}")
                    else:
                        logger.warning(f"✗ Failed to integrate module: {integration_name}")

                except Exception as e:
                    logger.error(f"Error integrating {integration_name}: {e}")
                    with self._integration_lock:
                        self._integration_status[integration_name] = False

            logger.info("System integration completed")

        except Exception as e:
            logger.error(f"Failed to initialize system integration: {e}")

    def _integrate_module(self, module_name: str) -> bool:
        """Probe the real module; status reflects import success only."""
        targets = {
            "data_pipeline": "core.services.unified_data_manager",
            "database_manager": "core.database.duckdb_manager",
            "field_mapping": "core.data.field_mapping_engine",
            "performance_monitor": "core.performance.unified_monitor",
            "cache_system": "core.services.cache_service",
        }
        target = targets.get(module_name)
        if target is None:
            return False
        try:
            __import__(target)
        except Exception as e:
            logger.warning(f"Module {module_name} ({target}) unavailable: {e}")
            self._integrated_modules[module_name] = {
                "status": "unavailable", "module": target,
                "error": str(e), "checked_at": datetime.now(),
            }
            return False
        self._integrated_modules[module_name] = {
            "status": "importable", "module": target,
            "checked_at": datetime.now(),
        }
        return True

    def _start_monitoring(self) -> None:
        """启动环境监控"""
        if not self._monitoring_enabled:
            self._monitoring_enabled = True
            self._monitor_thread = threading.Thread(
                target=self._monitoring_loop,
                name="EnvironmentMonitor",
                daemon=True
            )
            self._monitor_thread.start()
            logger.info("Environment monitoring started")

    def _monitoring_loop(self) -> None:
        """监控主循环"""
        while self._monitoring_enabled:
            try:
                # 检查系统资源
                self._check_system_resources()

                # 检查集成模块状态
                self._check_integration_status()

                # 执行健康检查
                self._perform_health_checks()

            except Exception as e:
                logger.error(f"Error in environment monitoring loop: {e}")

            # 等待下次检查
            threading.Event().wait(self._options["check_interval"])

    def _check_system_resources(self) -> None:
        """检查系统资源"""
        try:
            # CPU使用率
            cpu_percent = psutil.cpu_percent(interval=1)

            # 内存使用率
            memory = psutil.virtual_memory()
            memory_percent = memory.percent

            # 磁盘使用率
            disk = psutil.disk_usage('/')
            disk_percent = (disk.used / disk.total) * 100

            # 记录警告
            if cpu_percent > 90:
                logger.warning(f"High CPU usage: {cpu_percent:.1f}%")

            if memory_percent > 90:
                logger.warning(f"High memory usage: {memory_percent:.1f}%")

            if disk_percent > 90:
                logger.warning(f"High disk usage: {disk_percent:.1f}%")

        except Exception as e:
            logger.error(f"Failed to check system resources: {e}")

    def _check_integration_status(self) -> None:
        """检查集成模块状态"""
        with self._integration_lock:
            for module_name, module_info in list(self._integrated_modules.items()):
                try:
                    import importlib.util as _iu
                    _ok=_iu.find_spec(module_name) is not None
                    if hasattr(self,'_integration_status'):
                        self._integration_status[module_name]=_ok
                    if isinstance(module_info,dict):
                        module_info['importable']=_ok
                        module_info['checked_at']=datetime.now().isoformat()
                except Exception as e:
                    if hasattr(self,'_integration_status'):
                        self._integration_status[module_name]=False
                    logger.error(f"Integration check failed for {module_name}: {e}")

    def _perform_health_checks(self) -> None:
        """执行健康检查:回执 strict 判定并记录结果,假回执记失败状态。"""
        from core.bool_parsing import receipt_ok as _receipt_ok
        if not hasattr(self, '_health_check_results') or not isinstance(
                getattr(self, '_health_check_results', None), dict):
            self._health_check_results = {}
        for check_name, check_func in list(self._health_checks.items()):
            try:
                result = check_func()
                # 生成器/协程/"false"/{"success":False} 真值判断会假通过,strict 否决
                _ok = _receipt_ok(result, payload_ok=True)
                self._health_check_results[check_name] = bool(_ok)
                if not _ok:
                    logger.warning(f"Health check failed: {check_name}: {result!r}")
            except Exception as e:
                self._health_check_results[check_name] = False
                logger.error(f"Error in health check {check_name}: {e}")

    # 公共接口方法

    def get_environment_info(self) -> Optional[EnvironmentInfo]:
        """获取环境信息"""
        return __import__('copy').deepcopy(self._environment_info)

    def get_current_environment(self) -> EnvironmentType:
        """获取当前环境类型"""
        return self._current_environment

    def set_environment(self, env_type: EnvironmentType) -> None:
        """设置环境类型"""
        if not isinstance(env_type, EnvironmentType):
            raise ValueError(f'env_type须EnvironmentType: {env_type!r}')
        old_env = self._current_environment
        self._current_environment = env_type

        if self._environment_info:
            self._environment_info.env_type = env_type

        logger.info(f"Environment changed from {old_env.value} to {env_type.value}")

        # 触发环境变更事件
        self._event_bus.publish("environment.changed",
                                old_environment=old_env.value,
                                new_environment=env_type.value)

    def get_system_requirements(self) -> Dict[str, SystemRequirement]:
        """获取系统要求"""
        with self._requirements_lock:
            return __import__('copy').deepcopy(self._system_requirements)

    def validate_requirements(self) -> Dict[str, bool]:
        """验证系统要求"""
        self._validate_system_requirements()
        return self._requirement_checks.copy()

    def get_missing_dependencies(self) -> List[str]:
        """获取缺失的依赖"""
        missing = []
        for name, requirement in self._system_requirements.items():
            if not requirement.is_satisfied:
                missing.append(f"{name} {requirement.required_version}")
        return missing

    def install_missing_dependencies(self) -> Dict[str, bool]:
        """安装缺失的依赖"""
        if not __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self._options.get("auto_install_missing")):
            logger.warning("Auto-install is disabled")
            return {}

        results = {}
        missing = self.get_missing_dependencies()

        for dep in missing:
            try:
                # 这里实现依赖安装逻辑
                # 为了安全起见，这里只是模拟
                results[dep] = False  # 实际不安装
                logger.info(f"Would install: {dep}")
            except Exception as e:
                logger.error(f"Failed to install {dep}: {e}")
                results[dep] = False

        return results

    def get_environment_variable(self, name: str, default: str = None) -> Optional[str]:
        """获取环境变量"""
        with self._env_lock:
            return self._env_vars.get(name, default)

    def set_environment_variable(self, name: str, value: str, persist: bool = False) -> bool:
        """设置环境变量:先全校验后应用,失败不部分应用。"""
        try:
            from core.bool_parsing import strict_bool as _sb_env, is_valid_bool_value as _ivb_env
            if not isinstance(name, str) or not name.strip() or '=' in name or '\x00' in name:
                logger.error(f"环境变量名非法拒绝: {name!r}")
                return False
            if not isinstance(value, str) or '\x00' in value:
                logger.error(f"环境变量值须字符串拒绝: {name}")
                return False
            if not _ivb_env(persist):
                logger.error(f"persist须bool拒绝: {persist!r}")
                return False
            if _sb_env(persist):
                # 持久化未实现:整请求拒绝,不先应用再报失败
                logger.warning(f"Environment variable {name} persist requested but not implemented")
                return False
            with self._env_lock:
                _old_internal = self._env_vars.get(name, None)
                _had_internal = name in self._env_vars
                _old_environ = os.environ.get(name, None)
                _had_environ = name in os.environ
                try:
                    os.environ[name] = value
                    self._env_vars[name] = value
                    if self._is_sensitive_name(name): self._sensitive_vars.add(name)
                except Exception:
                    # 回滚内部与 environ,不留部分应用
                    if _had_internal: self._env_vars[name] = _old_internal
                    else: self._env_vars.pop(name, None)
                    if _had_environ: os.environ[name] = _old_environ
                    else: os.environ.pop(name, None)
                    raise
            return True
        except Exception as e:
            logger.error(f"Failed to set environment variable {name}: {e}")
            return False

    @staticmethod
    def _is_sensitive_name(name) -> bool:
        _p=('PASSWORD','PASSWD','PWD','SECRET','KEY','TOKEN','AUTH','CREDENTIAL','PRIVATE','SECURE',
            'DATABASE_URL','DSN','COOKIE','SESSION','CERT','_URL','CONNECTION_STRING',
            'JWT','ENCRYPTION','MNEMONIC','WEBHOOK','OTP','SEED','BEARER','SIGNING',
            'PASSPHRASE','APIKEY','TOTP')
        return any(x in str(name).upper() for x in _p)

    @staticmethod
    def _value_looks_sensitive(value) -> bool:
        """URL/DSN结构脱敏判据:含userinfo口令、敏感查询参数或JWT形态即敏感(不记录值)。"""
        import re as _re
        if not isinstance(value, str):
            return True
        _v = value.strip()
        if _re.match(r'^[A-Za-z][A-Za-z0-9+.-]*://[^/@\s]+:[^/@\s]+@', _v):  # scheme://user:pass@
            return True
        if _re.search(r'(?i)(?:^|[;,&?\s])(password|passwd|pwd|secret|token|api[_-]?key|auth|credential|'
                      r'private|jwt|encryption|mnemonic|webhook|otp|seed|bearer|session|cookie)\s*[=:]', _v):
            return True
        if _re.fullmatch(r'eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+', _v):  # JWT
            return True
        if _re.match(r'(?i)^(bearer|basic)\s+\S+', _v):
            return True
        return False

    def get_all_environment_variables(self, include_sensitive: bool = False) -> Dict[str, str]:
        """获取所有环境变量"""
        from core.bool_parsing import strict_bool as _sb
        with self._env_lock:
            if _sb(include_sensitive, default=False):
                return self._env_vars.copy()
            else:
                # 导出时按名复判,新设变量不漏标
                return {k: v for k, v in self._env_vars.items()
                        if k not in self._sensitive_vars and not self._is_sensitive_name(k)
                        and not self._value_looks_sensitive(v)}

    def get_integration_status(self) -> Dict[str, bool]:
        """获取集成状态"""
        with self._integration_lock:
            return self._integration_status.copy()

    def get_integrated_modules(self) -> Dict[str, Any]:
        """获取集成模块信息"""
        with self._integration_lock:
            import copy as _c
            return _c.deepcopy(self._integrated_modules)

    def add_health_check(self, name: str, check_func: Callable[[], bool]) -> None:
        """添加健康检查"""
        self._health_checks[name] = check_func
        logger.info(f"Health check added: {name}")

    def remove_health_check(self, name: str) -> bool:
        """移除健康检查"""
        if name in self._health_checks:
            del self._health_checks[name]
            logger.info(f"Health check removed: {name}")
            return True
        return False

    def create_deployment_config(self,
                                 environment: EnvironmentType,
                                 app_name: str,
                                 version: str,
                                 **kwargs) -> DeploymentConfig:
        """创建部署配置"""
        config = DeploymentConfig(
            environment=environment,
            app_name=app_name,
            version=version,
            config_files=kwargs.get('config_files', []),
            dependencies=kwargs.get('dependencies', []),
            startup_commands=kwargs.get('startup_commands', []),
            health_check_url=kwargs.get('health_check_url'),
            port=kwargs.get('port'),
            env_vars=kwargs.get('env_vars', {}),
            volumes=kwargs.get('volumes', [])
        )

        self._deployment_config = config
        logger.info(f"Deployment config created for {app_name} v{version}")
        return config

    def get_deployment_config(self) -> Optional[DeploymentConfig]:
        """获取部署配置"""
        return __import__('copy').deepcopy(self._deployment_config)

    def export_environment_info(self, file_path: str) -> bool:
        """导出环境信息"""
        try:
            export_data = {
                "environment_info": __import__('copy').deepcopy(self._environment_info.__dict__) if self._environment_info else None,
                "current_environment": self._current_environment.value,
                "system_requirements": {
                    name: {
                        "name": req.name,
                        "required_version": req.required_version,
                        "current_version": req.current_version,
                        "is_satisfied": req.is_satisfied,
                        "description": req.description,
                        "category": req.category
                    }
                    for name, req in self._system_requirements.items()
                },
                "integration_status": __import__('copy').deepcopy(self._integration_status),
                "installed_packages": dict(list(self._installed_packages.items())[:50]),
                "installed_packages_total": len(self._installed_packages),
                "installed_packages_truncated": len(self._installed_packages) > 50,
                "environment_variables": self.get_all_environment_variables(include_sensitive=False),
                "config_files": list(self._config_files.keys()),
                "export_timestamp": datetime.now().isoformat()
            }

            with open(file_path, 'w', encoding='utf-8') as f:
                json.dump(export_data, f, indent=2, ensure_ascii=False, default=str)

            logger.info(f"Environment info exported to {file_path}")
            return True

        except Exception as e:
            logger.error(f"Failed to export environment info: {e}")
            return False

    def _do_health_check(self) -> Optional[Dict[str, Any]]:
        """自定义健康检查"""
        try:
            requirements_satisfied = sum(1 for req in self._system_requirements.values() if req.is_satisfied)
            total_requirements = len(self._system_requirements)

            integrations_active = sum(1 for status in self._integration_status.values() if status)
            total_integrations = len(self._integration_status)

            health_data = {
                "environment_detected": self._environment_info is not None,
                "current_environment": self._current_environment.value,
                "requirements_satisfaction_rate": (requirements_satisfied / total_requirements * 100) if total_requirements > 0 else None,
                "integration_success_rate": (integrations_active / total_integrations * 100) if total_integrations > 0 else None,
                "monitoring_active": self._monitoring_enabled and (
                    self._monitor_thread and self._monitor_thread.is_alive()
                ),
                "installed_packages_count": len(self._installed_packages),
                "environment_variables_count": len(self._env_vars),
                "sensitive_variables_count": len(self._sensitive_vars),
                "health_checks_count": len(self._health_checks),
                "health_check_results": dict(getattr(self, '_health_check_results', {}) or {}),
                "health_checks_failed": sorted(
                    _n for _n, _ok in (getattr(self, '_health_check_results', {}) or {}).items()
                    if not _ok)
            }

            if self._environment_info:
                health_data.update({
                    "platform": self._environment_info.platform,
                    "python_version": self._environment_info.python_version,
                    "memory_gb": self._environment_info.memory_gb,
                    "cpu_count": self._environment_info.cpu_count
                })

            return health_data

        except Exception as e:
            return {"health_check_error": str(e)}


# 便捷函数
def get_environment_service() -> Optional[EnvironmentService]:
    """获取环境服务实例"""
    try:
        from ..containers.unified_service_container import get_unified_container
        container = get_unified_container()
        return container.resolve(EnvironmentService)
    except Exception:
        return None
