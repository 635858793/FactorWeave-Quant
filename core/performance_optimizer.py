"""
专业性能优化器模块

提供统一的性能优化接口和优化级别配置
"""

from enum import Enum
from typing import Dict, Any, Optional
from loguru import logger
import psutil
import time
from types import SimpleNamespace


class OptimizationLevel(Enum):
    """优化级别枚举"""
    BASIC = "basic"              # 基础优化
    STANDARD = "standard"        # 标准优化
    AGGRESSIVE = "aggressive"    # 激进优化
    PROFESSIONAL = "professional"  # 专业级优化


class ProfessionalPerformanceOptimizer:
    """
    专业性能优化器
    
    提供性能监控、资源管理和优化建议
    """
    
    def __init__(self, optimization_level: OptimizationLevel = OptimizationLevel.PROFESSIONAL):
        """
        初始化性能优化器
        Args:
            optimization_level: 优化级别
        """
        self.logger = logger.bind(module=self.__class__.__name__)
        self.optimization_level = optimization_level
        
        # 性能阈值配置
        self.thresholds = self._get_thresholds()
        # 性能统计
        self.stats = {
            'cpu_usage_samples': [],
            'memory_usage_samples': [],
            'optimization_suggestions': []
        }
    
    def _get_thresholds(self) -> Dict[str, Any]:
        """根据优化级别获取性能阈值"""
        thresholds = {
            OptimizationLevel.BASIC: {
                'max_cpu': 90.0,
                'max_memory': 90.0,
                'min_vectorization': 0.3,
                'min_parallel_efficiency': 0.5
            },
            OptimizationLevel.STANDARD: {
                'max_cpu': 80.0,
                'max_memory': 85.0,
                'min_vectorization': 0.5,
                'min_parallel_efficiency': 0.7
            },
            OptimizationLevel.AGGRESSIVE: {
                'max_cpu': 70.0,
                'max_memory': 80.0,
                'min_vectorization': 0.7,
                'min_parallel_efficiency': 0.8
            },
            OptimizationLevel.PROFESSIONAL: {
                'max_cpu': 60.0,
                'max_memory': 75.0,
                'min_vectorization': 0.8,
                'min_parallel_efficiency': 0.9
            }
        }
        return thresholds.get(self.optimization_level, thresholds[OptimizationLevel.STANDARD])
    
    def monitor_performance(self) -> Dict[str, float]:
        """
        监控当前性能指标
        Returns:
            性能指标字典
        """
        try:
            cpu_percent = psutil.cpu_percent(interval=0.1)
            memory_percent = psutil.virtual_memory().percent
            # 记录样本
            self.stats['cpu_usage_samples'].append(cpu_percent)
            self.stats['memory_usage_samples'].append(memory_percent)
            # 保持最近100个样本
            if len(self.stats['cpu_usage_samples']) > 100:
                self.stats['cpu_usage_samples'].pop(0)
            if len(self.stats['memory_usage_samples']) > 100:
                self.stats['memory_usage_samples'].pop(0)
            return {
                'cpu_percent': cpu_percent,
                'memory_percent': memory_percent,
                'cpu_available': 100 - cpu_percent,
                'memory_available': 100 - memory_percent
            }
        except Exception as e:
            self.logger.error(f"性能监控失败: {e}")
            return {
                'cpu_percent': None, 'memory_percent': None,
                'cpu_available': None, 'memory_available': None,
                'error': str(e), 'assessed': False
            }
    
    def start_monitoring(self) -> None:
        """记录起始时刻与进程RSS,stop_monitoring据此实测。"""
        self._monitor_start = time.perf_counter()
        try:
            self._monitor_rss0 = psutil.Process().memory_info().rss
        except Exception:
            self._monitor_rss0 = None
        try:
            psutil.cpu_percent(interval=None)  # prime
        except Exception:
            pass

    def stop_monitoring(self):
        """返回实测执行时长/内存增量MB/CPU%;未start则时长None不编造。"""
        _t0 = getattr(self, '_monitor_start', None)
        _elapsed = (time.perf_counter() - _t0) if _t0 is not None else None
        self._monitor_start = None
        _mem = None
        try:
            _rss = psutil.Process().memory_info().rss
            if getattr(self, '_monitor_rss0', None) is not None:
                _mem = (_rss - self._monitor_rss0) / (1024 * 1024)
        except Exception:
            _mem = None
        try:
            _cpu = float(psutil.cpu_percent(interval=None))
        except Exception:
            _cpu = None
        return SimpleNamespace(execution_time=_elapsed,
                               memory_usage=_mem, cpu_usage=_cpu)

    def optimize_dataframe(self, data):
        """数值列安全降精度(float64->float32仅当往返误差可忽略)与
        object数值列转数值;不改行序/索引/非数值列,返回新帧。"""
        import numpy as np
        import pandas as pd
        if not isinstance(data, pd.DataFrame):
            raise TypeError('optimize_dataframe须DataFrame')
        out = data.copy()
        for col in out.columns:
            s = out[col]
            if s.dtype == object or str(s.dtype) in ('str', 'string'):
                _num = pd.to_numeric(s, errors='coerce')
                if _num.notna().sum() == s.notna().sum() and s.notna().any():
                    out[col] = _num
                    s = out[col]
            if s.dtype == np.float64:
                _f32 = s.astype(np.float32)
                _finite = np.isfinite(s.values.astype(float))
                if _finite.all() and np.allclose(
                        s.values.astype(float), _f32.values.astype(float),
                        rtol=1e-6, atol=1e-9):
                    out[col] = _f32
            elif s.dtype == np.int64:
                _min, _max = s.min(), s.max()
                if len(s) and _min >= -2**31 and _max < 2**31:
                    out[col] = s.astype(np.int32)
        return out

    def check_resource_availability(self) -> bool:
        """
        检查资源是否充足
        Returns:
            True表示资源充足，False表示资源紧张
        """
        metrics = self.monitor_performance()
        if metrics.get('cpu_percent') is None or metrics.get('memory_percent') is None:
            self.logger.warning("性能监控不可用,资源充足性未评估")
            return False
        cpu_ok = metrics['cpu_percent'] < self.thresholds['max_cpu']
        memory_ok = metrics['memory_percent'] < self.thresholds['max_memory']
        if not cpu_ok:
            self.logger.warning(f"CPU使用率过高: {metrics['cpu_percent']:.1f}% (阈值: {self.thresholds['max_cpu']}%)")
        if not memory_ok:
            self.logger.warning(f"内存使用率过高: {metrics['memory_percent']:.1f}% (阈值: {self.thresholds['max_memory']}%)")
        return cpu_ok and memory_ok
    
    def get_optimization_suggestions(self) -> list:
        """
        获取优化建议
        Returns:
            优化建议列表
        """
        suggestions = []
        if not self.check_resource_availability():
            suggestions.append("资源使用率过高，建议降低并发数或优化算法")
        # 检查CPU使用趋势
        if len(self.stats['cpu_usage_samples']) >= 10:
            recent_cpu = sum(self.stats['cpu_usage_samples'][-10:]) / 10
            if recent_cpu > self.thresholds['max_cpu']:
                suggestions.append(f"CPU使用率持续偏高（{recent_cpu:.1f}%），考虑使用更高效的算法")
        # 检查内存使用趋势
        if len(self.stats['memory_usage_samples']) >= 10:
            recent_memory = sum(self.stats['memory_usage_samples'][-10:]) / 10
            if recent_memory > self.thresholds['max_memory']:
                suggestions.append(f"内存使用率持续偏高（{recent_memory:.1f}%），考虑分批处理或释放缓存")
        return suggestions
    
    def optimize(self, operation: str, **kwargs) -> Dict[str, Any]:
        """
        执行优化操作
        Args:
            operation: 操作类型
            **kwargs: 操作参数
        Returns:
            优化结果
        """
        if operation == "check_resources":
            return {
                'available': self.check_resource_availability(),
                'metrics': self.monitor_performance(),
                'suggestions': self.get_optimization_suggestions()
            }
        elif operation == "get_optimal_workers":
            # 根据当前资源情况推荐最优工作线程数
            metrics = self.monitor_performance()
            cpu_count = psutil.cpu_count()
            if metrics['cpu_percent'] > 80:
                optimal_workers = max(1, cpu_count // 2)
            elif metrics['cpu_percent'] > 60:
                optimal_workers = cpu_count
            else:
                optimal_workers = min(32, cpu_count + 4)
            return {
                'optimal_workers': optimal_workers,
                'reason': f"基于当前CPU使用率{metrics['cpu_percent']:.1f}%"
            }
        else:
            self.logger.warning(f"未知的优化操作: {operation}")
            return {'success': False, 'error': '未知操作'}
    
    def reset_stats(self):
        """重置统计信息"""
        self.stats = {
            'cpu_usage_samples': [],
            'memory_usage_samples': [],
            'optimization_suggestions': []
        }
        self.logger.info("性能统计已重置")
    
    def get_stats(self) -> Dict[str, Any]:
        """获取统计信息"""
        return {
            'optimization_level': self.optimization_level.value,
            'thresholds': self.thresholds,
            'samples_count': len(self.stats['cpu_usage_samples']),
            'avg_cpu': sum(self.stats['cpu_usage_samples']) / len(self.stats['cpu_usage_samples']) if self.stats['cpu_usage_samples'] else 0,
            'avg_memory': sum(self.stats['memory_usage_samples']) / len(self.stats['memory_usage_samples']) if self.stats['memory_usage_samples'] else 0
        }

