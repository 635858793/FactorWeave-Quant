#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
GPU加速管理器

提供GPU硬件加速功能的管理和协调，包括：
1. GPU检测和初始化
2. GPU资源管理
3. GPU加速任务调度
4. 性能监控和优化
5. 自动降级处理

作者: FactorWeave-Quant团队
版本: 2.0
"""

import os
import json
from core.strict_json import strict_json_loads
import threading
import time
from typing import Dict, Any, List, Optional, Union, Tuple
from pathlib import Path
from dataclasses import dataclass, asdict
from enum import Enum
from loguru import logger

# 导入基础服务
from .base_service import BaseService

# 导入GPU相关模块
WEBGPU_AVAILABLE = False
GPU_DETECTOR_CLASS = None
WEBGPU_CONTEXT_CLASS = None
GPU_BACKEND_ENUM = None

try:
    from ..webgpu.enhanced_gpu_detection import GPUDetector, GPUAdapter, PowerPreference, GPUType
    from ..webgpu.webgpu_renderer import GPUBackend
    WEBGPU_AVAILABLE = True
    GPU_DETECTOR_CLASS = GPUDetector
    WEBGPU_CONTEXT_CLASS = None  # WebGPU 假上下文已按架构决策移除
    GPU_BACKEND_ENUM = GPUBackend
except ImportError as e:
    logger.warning(f"WebGPU模块导入失败: {e}")
    WEBGPU_AVAILABLE = False

# 导入配置
try:
    from .config_service import ConfigService
    CONFIG_SERVICE_AVAILABLE = True
except ImportError:
    CONFIG_SERVICE_AVAILABLE = False
    logger.warning("配置服务不可用，将使用默认配置")


class GPUAccelerationStatus(Enum):
    """GPU加速状态"""
    DISABLED = "disabled"          # 禁用
    INITIALIZING = "initializing"  # 初始化中
    READY = "ready"               # 就绪
    ERROR = "error"               # 错误
    FALLBACK = "fallback"         # 降级模式


@dataclass
class GPUAccelerationConfig:
    """GPU加速配置"""
    enabled: bool = True
    auto_detect: bool = True
    preferred_backend: str = "auto"
    memory_limit_mb: int = 512
    enable_profiling: bool = False
    auto_fallback_on_error: bool = True
    cpu_threads: int = 4
    
    @classmethod
    def from_dict(cls, config_dict: Dict[str, Any]) -> 'GPUAccelerationConfig':
        """从字典创建配置"""
        from core.bool_parsing import strict_bool as _sb
        _bool_fields = ('enabled','auto_detect','enable_profiling','auto_fallback_on_error')
        _kw = {}
        import math as _math
        if config_dict is not None and not isinstance(config_dict,dict):
            raise ValueError('GPU配置须dict')
        for k, v in (config_dict or {}).items():
            if k not in ('enabled','auto_detect','preferred_backend','memory_limit_mb','enable_profiling','auto_fallback_on_error','cpu_threads'):
                raise ValueError(f'未知GPU配置键拒绝假应用: {k}')
            if k in _bool_fields:
                from core.bool_parsing import is_valid_bool_value as _ivb
                if not _ivb(v):
                    raise ValueError(f'{k} 须合法 bool 值,拒绝歧义值: {v!r}')
                _kw[k] = _sb(v)  # "false" strict 解析为 False,不真值复活
            elif k in ('memory_limit_mb', 'cpu_threads'):
                if isinstance(v, bool) or not isinstance(v, int) or v <= 0 or v>1048576:
                    raise ValueError(f'{k}须正整数,拒绝截断/静默默认')
                _kw[k] = v
            elif k=='preferred_backend':
                if v not in ('auto','cuda','rocm','mps','cpu'):
                    raise ValueError(f'preferred_backend非法: {v!r}')
                _kw[k] = v
        return cls(**_kw)
    
    @classmethod
    def from_file(cls, config_path: Union[str, Path]) -> 'GPUAccelerationConfig':
        """从文件加载配置"""
        try:
            from core.strict_json import strict_json_load_file as _sjf221
            config_dict = _sjf221(config_path, 1024 * 1024)
            
            # 提取gpu_acceleration部分
            if 'gpu_acceleration' in config_dict:
                config_dict = config_dict['gpu_acceleration']
            
            _cfg = cls.from_dict(config_dict)
            _cfg.load_error = None
            _cfg.load_degraded = False
            return _cfg
        except Exception as e:
            # 重复键/坏配置 fail-closed:保持禁用并披露,不取后值复活 enabled
            logger.warning(f"加载GPU配置失败，保持禁用: {e}")
            _c = cls(); _c.enabled = False
            _c.load_error = str(e); _c.load_degraded = True
            return _c
    
    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return asdict(self)


@dataclass
class GPUInfo:
    """GPU信息"""
    name: str
    vendor: str
    memory_mb: int
    compute_units: int
    is_discrete: bool
    supports_webgpu: bool
    supports_webgl: bool
    driver_version: str = ""
    gpu_type: str = "unknown"
    
    @classmethod
    def from_adapter(cls, adapter) -> 'GPUInfo':
        """从GPUAdapter创建GPUInfo"""
        return cls(
            name=adapter.name,
            vendor=adapter.vendor,
            memory_mb=adapter.memory_mb,
            compute_units=adapter.compute_units,
            is_discrete=adapter.is_discrete,
            supports_webgpu=adapter.supports_webgpu,
            supports_webgl=adapter.supports_webgl,
            driver_version=adapter.driver_version,
            gpu_type=adapter.gpu_type.value if adapter.gpu_type else "unknown"
        )


class GPUAccelerationManager(BaseService):
    """
    GPU加速管理器
    
    负责GPU硬件加速功能的管理和协调，包括：
    - GPU检测和初始化
    - GPU资源管理
    - GPU加速任务调度
    - 性能监控和优化
    - 自动降级处理
    """
    
    def __init__(self, event_bus=None):
        """初始化GPU加速管理器"""
        super().__init__(event_bus)
        
        # 配置和状态
        self._config: Optional[GPUAccelerationConfig] = None
        self._status = GPUAccelerationStatus.DISABLED
        self._gpu_info: List[GPUInfo] = []
        self._active_gpu: Optional[GPUInfo] = None
        self._webgpu_context: Optional[Any] = None
        self._gpu_detector: Optional[GPUDetector] = None
        
        # 性能统计
        self._performance_stats = {
            "tasks_processed": 0,
            "gpu_time_used": 0.0,
            "cpu_time_used": 0.0,
            "memory_used_mb": 0,
            "errors": 0
        }
        
        # 线程安全
        self._lock = threading.RLock()
        
        # 配置路径
        self._config_path = Path(__file__).parent.parent.parent / "config" / "gpu_acceleration.json"
        
        logger.info("GPU加速管理器初始化完成")
    
    def initialize(self) -> None:
        """初始化GPU加速管理器"""
        with self._lock:
            if self._initialized:
                logger.warning("GPU加速管理器已初始化")
                return
            
            try:
                self._disposed=False
                self._status = GPUAccelerationStatus.INITIALIZING
                start_time = time.time()
                
                # 加载配置(显式update_config后不重载覆盖)
                if not getattr(self, '_config_explicit', False):
                    self._load_config()
                
                # 检查是否启用GPU加速
                if not self._config.enabled:
                    logger.info("GPU加速已禁用")
                    self._status = GPUAccelerationStatus.DISABLED
                    self._initialized = True
                    self._initialization_time = time.time() - start_time
                    return
                
                # 检测GPU
                if self._config.auto_detect:
                    self._detect_gpu()
                
                # 初始化WebGPU上下文
                if WEBGPU_AVAILABLE and self._gpu_info:
                    self._initialize_webgpu_context()
                
                # 设置活动GPU
                self._select_active_gpu()
                
                # 更新状态: 仅检测到GPU硬件 != GPU加速就绪。
                # WebGPU上下文不存在时渲染/计算实际走CPU,必须报FALLBACK,
                # 不得报READY让上层以为GPU加速可用(CPU冒充GPU统计)。
                if self._active_gpu and self._webgpu_context is not None:
                    self._status = GPUAccelerationStatus.READY
                    logger.info(f"GPU加速初始化成功，使用GPU: {self._active_gpu.name}")
                else:
                    self._status = GPUAccelerationStatus.FALLBACK
                    logger.warning("GPU加速上下文不可用，使用CPU降级模式"
                                   f"(检测到GPU={len(self._gpu_info)}个,上下文={self._webgpu_context is not None})")
                
                self._initialized = True
                self._initialization_time = time.time() - start_time
                
                # 发布初始化完成事件
                self._publish_event("gpu_acceleration_initialized", {
                    "status": self._status.value,
                    "gpu_count": len(self._gpu_info),
                    "active_gpu": self._active_gpu.name if self._active_gpu else None,
                    "initialization_time": self._initialization_time
                })
                
            except Exception as e:
                logger.error(f"GPU加速管理器初始化失败: {e}")
                self._status = GPUAccelerationStatus.ERROR
                if self._config and self._config.auto_fallback_on_error:
                    self._status = GPUAccelerationStatus.FALLBACK
                    logger.info("启用自动降级模式")
                self._initialized = False  # 失败不置已初始化, 允许重试
                self._metrics["error_count"] += 1
                self._metrics["last_error"] = str(e)
    
    def dispose(self) -> bool:
        """释放GPU加速管理器资源"""
        with self._lock:
            if self._disposed:
                return True
            
            try:
                # 释放WebGPU上下文
                if self._webgpu_context:
                    # WebGPU上下文释放逻辑（如果有的话）
                    self._webgpu_context = None
                
                # 清理资源
                self._gpu_info.clear()
                self._active_gpu = None
                self._gpu_detector = None
                
                self._disposed = True; self._initialized=False
                self._status = GPUAccelerationStatus.DISABLED
                
                logger.info("GPU加速管理器资源已释放")
                
            except Exception as e:
                logger.error(f"释放GPU加速管理器资源失败: {e}")
                return False
        return True
    
    def _load_config(self) -> None:
        """加载GPU加速配置"""
        try:
            # 尝试从配置服务加载
            if CONFIG_SERVICE_AVAILABLE:
                config_service = self._event_bus.get_service("ConfigService")
                if config_service:
                    config_dict = config_service.get("gpu_acceleration", {})
                    self._config = GPUAccelerationConfig.from_dict(config_dict)
                    logger.info("从配置服务加载GPU加速配置")
                    return
            
            # 尝试从文件加载
            if self._config_path.exists():
                self._config = GPUAccelerationConfig.from_file(self._config_path)
                self.last_load_error = getattr(self._config, 'load_error', None)
                self.load_degraded = bool(getattr(self._config, 'load_degraded', False))
                if self.load_degraded:
                    logger.warning(f"GPU配置加载降级(保持禁用): {self.last_load_error}")
                else:
                    logger.info(f"从文件加载GPU加速配置: {self._config_path}")
            else:
                # 使用默认配置
                self._config = GPUAccelerationConfig()
                logger.info("使用默认GPU加速配置")
                
        except Exception as e:
            logger.warning(f"加载GPU加速配置失败，保持禁用: {e}")
            self._config = GPUAccelerationConfig(); self._config.enabled = False
            self.last_load_error = str(e)
    
    def _detect_gpu(self) -> None:
        """检测GPU"""
        if not WEBGPU_AVAILABLE or GPU_DETECTOR_CLASS is None:
            logger.warning("WebGPU模块不可用，跳过GPU检测")
            return
        
        try:
            self._gpu_detector = GPU_DETECTOR_CLASS()
            
            # 获取GPU适配器
            adapters = self._gpu_detector.get_adapters()
            
            # 转换为GPUInfo
            self._gpu_info = [GPUInfo.from_adapter(adapter) for adapter in adapters]
            
            logger.info(f"检测到 {len(self._gpu_info)} 个GPU:")
            for gpu in self._gpu_info:
                logger.info(f"  - {gpu.name} ({gpu.vendor}, {gpu.memory_mb}MB, 离散显卡: {gpu.is_discrete})")
                
        except Exception as e:
            logger.error(f"GPU检测失败: {e}")
            self._gpu_info = []
    
    def _initialize_webgpu_context(self) -> None:
        """初始化WebGPU上下文

        WebGPU 假上下文已按架构决策移除，不再创建任何 GPU 上下文；
        保留真实 GPU 检测信息（_gpu_info）用于状态展示与配置，渲染统一走 CPU 路径。
        """
        if not WEBGPU_AVAILABLE or not self._gpu_info:
            return
        logger.info("WebGPU 假上下文已移除，GPU 检测信息保留用于展示，渲染统一走 CPU 路径")
        self._webgpu_context = None
    
    def _select_active_gpu(self) -> None:
        """选择活动GPU"""
        if not self._gpu_info:
            return
        
        # 优先选择离散显卡
        discrete_gpus = [gpu for gpu in self._gpu_info if gpu.is_discrete]
        
        if discrete_gpus:
            # 选择显存最大的离散显卡
            self._active_gpu = max(discrete_gpus, key=lambda gpu: gpu.memory_mb)
        else:
            # 选择显存最大的集成显卡
            self._active_gpu = max(self._gpu_info, key=lambda gpu: gpu.memory_mb)
        
        logger.info(f"选择GPU: {self._active_gpu.name}")
    
    def _publish_event(self, event_name: str, data: Dict[str, Any]) -> None:
        """发布事件"""
        try:
            if self._event_bus:
                self._event_bus.publish(event_name, **data)
        except Exception as e:
            logger.warning(f"发布事件失败: {e}")
    
    # 公共接口
    
    def get_status(self) -> GPUAccelerationStatus:
        """获取GPU加速状态"""
        return __import__('copy').deepcopy(self._status)
    
    def get_gpu_info(self) -> List[GPUInfo]:
        """获取GPU信息列表"""
        return __import__('copy').deepcopy(self._gpu_info)
    
    def get_active_gpu(self) -> Optional[GPUInfo]:
        """获取活动GPU信息"""
        return __import__('copy').deepcopy(self._active_gpu)
    
    def is_gpu_available(self) -> bool:
        """检查GPU是否可用"""
        return (self._status == GPUAccelerationStatus.READY
                and self._active_gpu is not None
                and self._webgpu_context is not None)
    
    def get_performance_stats(self) -> Dict[str, Any]:
        """获取性能统计"""
        with self._lock:
            return self._performance_stats.copy()
    
    def execute_gpu_task(self, task_func, *args, **kwargs) -> Any:
        """执行GPU加速任务"""
        if not self.is_gpu_available():
            logger.warning("GPU不可用，使用CPU执行任务")
            _t0 = time.time()
            try:
                return task_func(*args, **kwargs)
            finally:
                with self._lock:
                    self._performance_stats["cpu_tasks_processed"] = \
                        self._performance_stats.get("cpu_tasks_processed", 0) + 1
                    self._performance_stats["cpu_time_used"] += time.time() - _t0
        
        try:
            start_time = time.time()
            
            # 执行任务
            result = task_func(*args, **kwargs)
            
            # task_func是普通Python函数,实际在CPU执行;无真GPU分发不得记gpu_time
            execution_time = time.time() - start_time
            with self._lock:
                self._performance_stats["tasks_processed"] += 1
                self._performance_stats["cpu_tasks_processed"] = \
                    self._performance_stats.get("cpu_tasks_processed", 0) + 1
                self._performance_stats["cpu_time_used"] += execution_time
            
            return result
            
        except Exception as e:
            logger.error(f"GPU任务执行失败: {e}")
            with self._lock:
                self._performance_stats["errors"] += 1
            
            # 如果启用自动降级，使用CPU重试
            if False:  # 已执行函数抛错不整函数重试防副作用翻倍
                logger.info("使用CPU降级执行任务")
                _t0 = time.time()
                try:
                    return task_func(*args, **kwargs)
                finally:
                    with self._lock:
                        self._performance_stats["cpu_tasks_processed"] = \
                            self._performance_stats.get("cpu_tasks_processed", 0) + 1
                        self._performance_stats["cpu_time_used"] += time.time() - _t0
            else:
                raise
    
    def update_config(self, config: Union[Dict[str, Any], GPUAccelerationConfig]) -> None:
        """更新配置:dict/配置对象/鸭子对象统一走 from_dict strict 校验,
        enabled="false" 不得直赋真值;_config=None 时诚实报错不裸 TypeError。"""
        with self._lock:
            from dataclasses import asdict as _asdict
            _fields = ('enabled', 'auto_detect', 'preferred_backend', 'memory_limit_mb',
                       'enable_profiling', 'auto_fallback_on_error', 'cpu_threads')
            if isinstance(config, dict):
                if self._config is None:
                    raise RuntimeError('GPU配置未初始化(_config=None),无法合并更新,请先 initialize/load')
                # 合并现有配置, 且重初始化不得从文件重载覆盖刚更新值
                _merged = {**_asdict(self._config), **config}
                self._config = GPUAccelerationConfig.from_dict(_merged)
            elif isinstance(config, GPUAccelerationConfig):
                # 配置对象字段同样 strict 复核(enabled 可能被直赋 "false")
                self._config = GPUAccelerationConfig.from_dict(_asdict(config))
            elif config is not None and any(hasattr(config, _f) for _f in _fields):
                _duck = {_f: getattr(config, _f) for _f in _fields if hasattr(config, _f)}
                if self._config is not None:
                    _duck = {**_asdict(self._config), **_duck}
                self._config = GPUAccelerationConfig.from_dict(_duck)
            else:
                raise ValueError(f'GPU配置须 dict/GPUAccelerationConfig/带配置字段对象: {type(config).__name__}')
            self._config_explicit = True
            if self._initialized:
                self.dispose()
                self.initialize()
    
    def health_check(self) -> Dict[str, Any]:
        """健康检查"""
        with self._lock:
            return {
                "status": self._status.value,
                "initialized": self._initialized,
                "gpu_count": len(self._gpu_info),
                "active_gpu": self._active_gpu.name if self._active_gpu else None,
                "webgpu_context_available": self._webgpu_context is not None,
                "gpu_available": self.is_gpu_available(),
                "degraded": not self.is_gpu_available(),
                "execution_mode": "gpu" if self.is_gpu_available() else "cpu_fallback",
                "performance_stats": __import__('copy').deepcopy(self._performance_stats),
                "config": self._config.to_dict() if self._config else None
            }