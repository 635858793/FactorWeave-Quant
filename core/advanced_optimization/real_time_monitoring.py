#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
深度优化实时监控系统

集成深度优化服务与统一性能监控系统，提供实时数据采集、分析和可视化展示

作者: FactorWeave-Quant团队
版本: 1.0
"""

import asyncio
import time
import threading
from typing import Dict, List, Any, Optional, Callable
from dataclasses import dataclass, field
from enum import Enum
from datetime import datetime, timedelta
from collections import deque, defaultdict
import numpy as np
import json

from loguru import logger

# 导入相关模块
try:
    from ..performance.unified_performance_coordinator import get_performance_coordinator, UnifiedPerformanceCoordinator
    from ..performance.unified_monitor import PerformanceCategory, MetricType
    from ..performance.real_time_metrics_collector import RealTimeMetricsCollector
    from .unified_optimization_service import UnifiedOptimizationService, OptimizationConfig, OptimizationMode
except ImportError as e:
    logger.warning(f"性能监控模块导入失败: {e}")

class MonitoringStatus(Enum):
    """监控状态"""
    STOPPED = "stopped"
    STARTING = "starting" 
    RUNNING = "running"
    PAUSED = "paused"
    ERROR = "error"

@dataclass
class OptimizationMetrics:
    """优化指标数据结构"""
    # 缓存相关指标
    cache_hit_rate: Optional[float] = None  # 未测未知,不以0冒充实测
    cache_avg_access_time: Optional[float] = None  # 未测未知,不以0冒充实测
    cache_memory_usage: Optional[float] = None  # 未测未知,不以0冒充实测
    cache_preload_hits: Optional[int] = None
    
    # 虚拟化相关指标
    virtualization_render_time: Optional[float] = None  # 未测未知,不以0冒充实测
    virtualization_chunks_count: Optional[int] = None
    virtualization_quality_level: Optional[int] = None
    virtualization_memory_usage: Optional[float] = None  # 未测未知,不以0冒充实测
    
    # AI推荐相关指标
    ai_recommendation_count: Optional[int] = None
    ai_confidence_score: Optional[float] = None  # 未测未知,不以0冒充实测
    ai_user_satisfaction: Optional[float] = None  # 未测未知,不以0冒充实测
    
    # 网络相关指标
    network_latency: Optional[float] = None  # 未测未知,不以0冒充实测
    network_throughput: Optional[float] = None  # 未测未知,不以0冒充实测
    network_error_rate: Optional[float] = None  # 未测未知,不以0冒充实测
    
    # 综合指标
    overall_optimization_score: Optional[float] = None  # 未测未知,不以0冒充实测
    performance_improvement: Optional[float] = None  # 未测未知,不以0冒充实测
    resource_efficiency: Optional[float] = None  # 未测未知,不以0冒充实测
    
    # 时间戳
    timestamp: float = field(default_factory=time.time)

class DeepOptimizationMonitor:
    """深度优化实时监控器"""
    
    def __init__(self, optimization_service: UnifiedOptimizationService, 
                 unified_monitor: UnifiedPerformanceCoordinator = None):
        self.optimization_service = optimization_service
        self.unified_monitor = unified_monitor
        
        self._lock = threading.Lock()
        
        # 监控状态
        self.status = MonitoringStatus.STOPPED
        self.monitoring_thread = None
        self.stop_event = threading.Event()
        
        # 指标收集
        self.current_metrics = OptimizationMetrics()
        self.metrics_history = deque(maxlen=1000)  # 保存最近1000条记录
        
        # 回调函数
        self.metrics_callbacks: List[Callable[[OptimizationMetrics], None]] = []
        self.alert_callbacks: List[Callable[[str, Dict[str, Any]], None]] = []
        
        # 统计信息
        self.stats = {
            'start_time': None,
            'total_collections': 0,
            'error_count': 0,
            'last_collection_time': None,
            'avg_collection_interval': None
        }
        
        # 告警阈值
        self.alert_thresholds = {
            'cache_hit_rate_min': 0.7,
            'render_time_max': 50.0,  # ms
            'network_latency_max': 100.0,  # ms
            'ai_confidence_min': 0.6,
            'optimization_score_min': 0.5
        }
        
        logger.info("深度优化实时监控器初始化完成")
    
    def add_metrics_callback(self, callback: Callable[[OptimizationMetrics], None]):
        """添加指标回调函数"""
        with self._lock:
            self.metrics_callbacks.append(callback)
        logger.debug(f"添加指标回调函数: {callback.__name__}")

    def add_alert_callback(self, callback: Callable[[str, Dict[str, Any]], None]):
        """添加告警回调函数"""
        with self._lock:
            self.alert_callbacks.append(callback)
        logger.debug(f"添加告警回调函数: {callback.__name__}")
    
    async def start_monitoring(self, interval_seconds: float = 5.0):
        """开始实时监控"""
        if self.status == MonitoringStatus.RUNNING:
            logger.warning("监控已在运行中")
            return
            
        logger.info(f"启动深度优化实时监控，间隔: {interval_seconds}s")
        
        self.status = MonitoringStatus.STARTING
        self.stats['start_time'] = time.time()
        self.stop_event.clear()
        
        # 启动监控线程
        self.monitoring_thread = threading.Thread(
            target=self._monitoring_loop,
            args=(interval_seconds,),
            name="DeepOptimizationMonitor",
            daemon=True
        )
        self.monitoring_thread.start()
        
        # 等待线程启动(有界,线程死亡不无限等)
        for _ in range(100):
            if self.status != MonitoringStatus.STARTING or not self.monitoring_thread.is_alive():
                break
            await asyncio.sleep(0.1)
        
        if self.status == MonitoringStatus.RUNNING:
            logger.info("深度优化实时监控启动成功")
        else:
            logger.error("❌ 深度优化实时监控启动失败")
    
    def stop_monitoring(self, timeout: float = 5.0) -> bool:
        """停止监控;线程未真结束不报已停止。"""
        self.stop_event.set()
        if self.monitoring_thread and self.monitoring_thread.is_alive():
            self.monitoring_thread.join(timeout=timeout)
            if self.monitoring_thread.is_alive():
                logger.error("深度优化实时监控线程超时未停止")
                return False
        self.status = MonitoringStatus.STOPPED
        logger.info("深度优化实时监控已停止")
        return True
    
    def pause_monitoring(self):
        """暂停监控"""
        if self.status == MonitoringStatus.RUNNING:
            self.status = MonitoringStatus.PAUSED
            logger.info("深度优化实时监控已暂停")
    
    def resume_monitoring(self):
        """恢复监控"""
        if self.status == MonitoringStatus.PAUSED:
            self.status = MonitoringStatus.RUNNING
            logger.info("深度优化实时监控已恢复")
    
    def _monitoring_loop(self, interval_seconds: float):
        """监控主循环"""
        last_collection_time = time.time()
        
        while not self.stop_event.is_set():
            try:
                if self.status == MonitoringStatus.PAUSED:
                    time.sleep(0.5)
                    continue
                
                # 收集指标
                collection_start = time.time()
                self._collect_optimization_metrics()
                
                # 记录统计信息
                collection_time = time.time() - collection_start
                self.stats['last_collection_time'] = collection_time
                self.stats['total_collections'] += 1
                
                # 计算平均收集间隔
                if self.stats['total_collections'] > 1:
                    current_interval = time.time() - last_collection_time
                    _prev = self.stats['avg_collection_interval'] or current_interval
                    self.stats['avg_collection_interval'] = (
                        (_prev * (self.stats['total_collections'] - 1) + current_interval) /
                        self.stats['total_collections']
                    )
                
                last_collection_time = time.time()
                
                # 检查告警
                self._check_alerts()
                
                # 更新状态
                if self.status == MonitoringStatus.STARTING:
                    self.status = MonitoringStatus.RUNNING
                
                self.stop_event.wait(interval_seconds)
                
            except Exception as e:
                self.stats['error_count'] += 1
                self.status = MonitoringStatus.ERROR
                logger.error(f"监控循环错误: {e}")
                time.sleep(1.0)  # 错误后短暂等待
    
    def _collect_optimization_metrics(self):
        """收集优化指标"""
        try:
            current_time = time.time()
            
            # 1. 收集缓存指标
            cache_metrics = self._collect_cache_metrics()
            
            # 2. 收集虚拟化指标
            virtual_metrics = self._collect_virtualization_metrics()
            
            # 3. 收集AI推荐指标
            ai_metrics = self._collect_ai_metrics()
            
            # 4. 收集网络指标
            network_metrics = self._collect_network_metrics()
            
            # 5. 计算综合指标
            overall_metrics = self._calculate_overall_metrics(
                cache_metrics, virtual_metrics, ai_metrics, network_metrics
            )
            
            # 更新当前指标
            _all = {**cache_metrics, **virtual_metrics, **ai_metrics,
                    **network_metrics, **overall_metrics}
            _fields = set(OptimizationMetrics.__dataclass_fields__)
            self.current_metrics = OptimizationMetrics(
                **{k: v for k, v in _all.items() if k in _fields},
                timestamp=current_time
            )
            
            # 保存到历史记录
            self.metrics_history.append(self.current_metrics)
            
            # 调用回调函数
            self._notify_metrics_callbacks(self.current_metrics)
            
            # 记录到统一监控系统
            self._record_to_unified_monitor(self.current_metrics)
            
            logger.debug(f"收集优化指标完成 - 总体分数: {self.current_metrics.overall_optimization_score}")
            
        except Exception as e:
            logger.error(f"收集优化指标失败: {e}")
            self.stats['error_count'] += 1
    
    def _collect_cache_metrics(self) -> Dict[str, Any]:
        """收集缓存指标"""
        metrics = {}
        
        try:
            # 从智能缓存获取统计信息
            if hasattr(self.optimization_service, 'cache_manager'):
                cache = self.optimization_service.cache_manager
                
                if hasattr(cache, 'get_comprehensive_stats'):
                    stats = cache.get_comprehensive_stats()
                    
                    # 提取关键指标
                    if 'overall' in stats:
                        overall = stats['overall']
                        metrics['cache_hit_rate'] = overall.get('total_hit_rate')
                        metrics['cache_avg_access_time'] = overall.get('avg_access_time_ms')
                    
                    if 'preload' in stats:
                        preload = stats['preload']
                        metrics['cache_preload_hits'] = preload.get('hits')
                    
                    # 内存使用情况
                    if 'l1_cache' in stats:
                        l1_stats = stats['l1_cache']
                        metrics['cache_memory_usage'] = l1_stats.get('memory_usage_mb')
                    
                else:
                    # 如果没有comprehensive_stats方法，使用默认值
                    metrics.update({
                        'cache_hit_rate': None,
                        'cache_avg_access_time': None,
                        'cache_memory_usage': None,
                        'cache_preload_hits': None,
                        'cache_metrics_source': 'unavailable'
                    })
            else:
                # 默认缓存指标
                metrics.update({
                    'cache_hit_rate': None,
                    'cache_avg_access_time': None,
                    'cache_memory_usage': None,
                    'cache_preload_hits': None,
                    'cache_metrics_source': 'unavailable'
                })
                
        except Exception as e:
            logger.warning(f"收集缓存指标失败: {e}")
            metrics.update({
                'cache_hit_rate': None,
                'cache_avg_access_time': None,
                'cache_memory_usage': None,
                'cache_preload_hits': None
            })
        
        return metrics
    
    def _collect_virtualization_metrics(self) -> Dict[str, Any]:
        """收集虚拟化指标"""
        metrics = {}
        
        try:
            # 从虚拟化渲染器获取性能统计
            if hasattr(self.optimization_service, 'virtualization_renderer'):
                vrenderer = self.optimization_service.virtualization_renderer
                
                if hasattr(vrenderer, 'get_performance_stats'):
                    perf_stats = vrenderer.get_performance_stats()
                    
                    metrics.update({
                        'virtualization_render_time': perf_stats.get('avg_render_time_ms'),
                        'virtualization_chunks_count': perf_stats.get('rendered_chunks_count'),
                        'virtualization_quality_level': perf_stats.get('current_quality_level')
                    })
                    
                    # 估算内存使用
                    metrics['virtualization_memory_usage'] = perf_stats.get('memory_usage_mb')  # 无实测未知,不按块数编造
                    
                else:
                    # 默认虚拟化指标
                    metrics.update({
                        'virtualization_render_time': None,
                        'virtualization_chunks_count': None,
                        'virtualization_quality_level': None,
                        'virtualization_memory_usage': None
                    })
            else:
                # 默认虚拟化指标
                metrics.update({
                    'virtualization_render_time': None,
                    'virtualization_chunks_count': None,
                    'virtualization_quality_level': None,
                    'virtualization_memory_usage': None
                })
                
        except Exception as e:
            logger.warning(f"收集虚拟化指标失败: {e}")
            metrics.update({
                'virtualization_render_time': None,
                'virtualization_chunks_count': None,
                'virtualization_quality_level': None,
                'virtualization_memory_usage': None
            })
        
        return metrics
    
    def _collect_ai_metrics(self) -> Dict[str, Any]:
        """收集AI推荐指标"""
        metrics = {}
        
        try:
            # 从AI推荐器获取统计信息
            if hasattr(self.optimization_service, 'ai_recommender'):
                recommender = self.optimization_service.ai_recommender
                
                if hasattr(recommender, 'get_recommendation_stats'):
                    ai_stats = recommender.get_recommendation_stats()
                    
                    metrics.update({
                        'ai_recommendation_count': ai_stats.get('total_recommendations'),
                        'ai_confidence_score': ai_stats.get('avg_confidence_score'),
                        'ai_user_satisfaction': ai_stats.get('user_satisfaction_rate')
                    })
                    
                else:
                    # 无AI统计接口:不编造默认指标
                    metrics.update({
                        'ai_recommendation_count': None,
                        'ai_confidence_score': None,
                        'ai_user_satisfaction': None
                    })
            else:
                # 无AI推荐器:不编造默认指标
                metrics.update({
                    'ai_recommendation_count': None,
                    'ai_confidence_score': None,
                    'ai_user_satisfaction': None
                })
                
        except Exception as e:
            logger.warning(f"收集AI指标失败: {e}")
            metrics.update({
                'ai_recommendation_count': None,
                'ai_confidence_score': None,
                'ai_user_satisfaction': None
            })
        
        return metrics
    
    def _collect_network_metrics(self) -> Dict[str, Any]:
        """收集网络指标"""
        metrics = {}
        
        try:
            import psutil
            net_io = psutil.net_io_counters()
            metrics.update({
                'network_latency': None,  # psutil计数测不出延迟,未知不报0完美
                'network_throughput': None,  # 累计字节非吞吐率,无时间差未知
                'network_error_rate': None
            })
        except ImportError:
            logger.warning("psutil不可用，网络指标返回默认零值")
            metrics.update({
                'network_latency': None,  # psutil计数测不出延迟,未知不报0完美
                'network_throughput': None,
                'network_error_rate': None
            })
            
        except Exception as e:
            logger.warning(f"收集网络指标失败: {e}")
            metrics.update({
                'network_latency': None,  # psutil计数测不出延迟,未知不报0完美
                'network_throughput': None,
                'network_error_rate': None
            })
        
        return metrics
    
    def _calculate_overall_metrics(self, cache_metrics: Dict[str, Any],
                                 virtual_metrics: Dict[str, Any],
                                 ai_metrics: Dict[str, Any],
                                 network_metrics: Dict[str, Any]) -> Dict[str, Any]:
        """综合指标:只对实测分量加权并重归一;全未测=None,不编造改进率。"""
        import math as _math
        def _fin(v):
            return v is not None and _math.isfinite(float(v))
        parts = []  # (weight, score)
        if _fin(cache_metrics.get('cache_hit_rate')):
            parts.append((0.3, max(0.0, min(1.0, float(cache_metrics['cache_hit_rate'])))))
        if _fin(virtual_metrics.get('virtualization_render_time')):
            parts.append((0.25, max(0.0, 1.0 - float(virtual_metrics['virtualization_render_time']) / 50)))
        if _fin(ai_metrics.get('ai_confidence_score')):
            parts.append((0.25, max(0.0, min(1.0, float(ai_metrics['ai_confidence_score'])))))
        if _fin(network_metrics.get('network_latency')):
            parts.append((0.2, max(0.0, 1.0 - float(network_metrics['network_latency']) / 100)))
        overall_score = (sum(w * sc for w, sc in parts) / sum(w for w, _ in parts)) if parts else None
        # 资源效率:内存与错误率都实测才算
        mem = [cache_metrics.get('cache_memory_usage'), virtual_metrics.get('virtualization_memory_usage')]
        err = network_metrics.get('network_error_rate')
        if all(_fin(v) for v in mem) and _fin(err):
            memory_efficiency = max(0.0, 1.0 - (float(mem[0]) + float(mem[1])) / 200.0)
            network_efficiency = max(0.0, 1.0 - float(err) / 0.01)
            resource_efficiency = (memory_efficiency + network_efficiency) / 2.0
        else:
            resource_efficiency = None
        return {
            'overall_optimization_score': overall_score,
            'performance_improvement': None,  # 无基线对照未知,不编造基础改进率
            'resource_efficiency': resource_efficiency
        }

    def _record_to_unified_monitor(self, metrics: OptimizationMetrics):
        """记录指标到统一监控系统"""
        try:
            if not self.unified_monitor:
                return
            
            def _rec(name, value, cat, typ, description):
                if value is not None:  # 未测不记录0污染监控
                    self.unified_monitor.record_metric(name, value, cat, typ, description=description)
            # 记录缓存相关指标
            _rec(
                "deep_opt_cache_hit_rate",
                metrics.cache_hit_rate,
                PerformanceCategory.CACHE,
                MetricType.GAUGE,
                description="深度优化缓存命中率"
            )
            
            _rec(
                "deep_opt_cache_access_time",
                metrics.cache_avg_access_time,
                PerformanceCategory.CACHE,
                MetricType.HISTOGRAM,
                description="深度优化缓存平均访问时间"
            )
            
            # 记录虚拟化相关指标
            _rec(
                "deep_opt_virtual_render_time",
                metrics.virtualization_render_time,
                PerformanceCategory.UI,
                MetricType.HISTOGRAM,
                description="深度优化虚拟化渲染时间"
            )
            
            # 记录AI推荐相关指标
            _rec(
                "deep_opt_ai_confidence",
                metrics.ai_confidence_score,
                PerformanceCategory.ALGORITHM,
                MetricType.GAUGE,
                description="深度优化AI推荐置信度"
            )
            
            # 记录网络相关指标
            _rec(
                "deep_opt_network_latency",
                metrics.network_latency,
                PerformanceCategory.NETWORK,
                MetricType.HISTOGRAM,
                description="深度优化网络延迟"
            )
            
            # 记录综合指标
            _rec(
                "deep_opt_overall_score",
                metrics.overall_optimization_score,
                PerformanceCategory.SYSTEM,
                MetricType.GAUGE,
                description="深度优化总体分数"
            )
            
        except Exception as e:
            logger.warning(f"记录指标到统一监控系统失败: {e}")
    
    def _check_alerts(self):
        """检查告警条件"""
        try:
            metrics = self.current_metrics
            
            # 检查缓存告警
            if metrics.cache_hit_rate is not None and metrics.cache_hit_rate < self.alert_thresholds['cache_hit_rate_min']:
                self._trigger_alert(
                    "low_cache_hit_rate",
                    {
                        'current_value': metrics.cache_hit_rate,
                        'threshold': self.alert_thresholds['cache_hit_rate_min'],
                        'severity': 'warning'
                    }
                )
            
            # 检查渲染时间告警
            if metrics.virtualization_render_time is not None and metrics.virtualization_render_time > self.alert_thresholds['render_time_max']:
                self._trigger_alert(
                    "high_render_time",
                    {
                        'current_value': metrics.virtualization_render_time,
                        'threshold': self.alert_thresholds['render_time_max'],
                        'severity': 'warning'
                    }
                )
            
            # 检查网络延迟告警
            if metrics.network_latency is not None and metrics.network_latency > self.alert_thresholds['network_latency_max']:
                self._trigger_alert(
                    "high_network_latency",
                    {
                        'current_value': metrics.network_latency,
                        'threshold': self.alert_thresholds['network_latency_max'],
                        'severity': 'warning'
                    }
                )
            
            # 检查AI置信度告警
            if metrics.ai_confidence_score is not None and metrics.ai_confidence_score < self.alert_thresholds['ai_confidence_min']:
                self._trigger_alert(
                    "low_ai_confidence",
                    {
                        'current_value': metrics.ai_confidence_score,
                        'threshold': self.alert_thresholds['ai_confidence_min'],
                        'severity': 'info'
                    }
                )
            
            # 检查总体优化分数告警
            if metrics.overall_optimization_score is not None and metrics.overall_optimization_score < self.alert_thresholds['optimization_score_min']:
                self._trigger_alert(
                    "low_optimization_score",
                    {
                        'current_value': metrics.overall_optimization_score,
                        'threshold': self.alert_thresholds['optimization_score_min'],
                        'severity': 'warning'
                    }
                )
                
        except Exception as e:
            logger.warning(f"检查告警条件失败: {e}")
    
    def _trigger_alert(self, alert_type: str, alert_data: Dict[str, Any]):
        """触发告警"""
        try:
            alert_message = {
                'type': alert_type,
                'timestamp': time.time(),
                'data': alert_data,
                'message': self._get_alert_message(alert_type, alert_data)
            }
            
            # 调用告警回调函数
            for callback in self.alert_callbacks:
                try:
                    callback(alert_type, alert_data)
                except Exception as e:
                    logger.warning(f"告警回调执行失败: {e}")
            
            logger.info(f"触发告警: {alert_message['message']}")
            
        except Exception as e:
            logger.error(f"触发告警失败: {e}")
    
    def _get_alert_message(self, alert_type: str, alert_data: Dict[str, Any]) -> str:
        """获取告警消息"""
        messages = {
            "low_cache_hit_rate": f"缓存命中率过低: {alert_data['current_value']:.2%} < {alert_data['threshold']:.2%}",
            "high_render_time": f"虚拟化渲染时间过长: {alert_data['current_value']:.1f}ms > {alert_data['threshold']:.1f}ms",
            "high_network_latency": f"网络延迟过高: {alert_data['current_value']:.1f}ms > {alert_data['threshold']:.1f}ms",
            "low_ai_confidence": f"AI推荐置信度过低: {alert_data['current_value']:.2f} < {alert_data['threshold']:.2f}",
            "low_optimization_score": f"优化总体分数过低: {alert_data['current_value']:.2f} < {alert_data['threshold']:.2f}"
        }
        return messages.get(alert_type, f"未知告警类型: {alert_type}")
    
    def _notify_metrics_callbacks(self, metrics: OptimizationMetrics):
        """通知指标回调函数"""
        try:
            with self._lock:
                callbacks = list(self.metrics_callbacks)
            for callback in callbacks:
                try:
                    callback(metrics)
                except Exception as e:
                    logger.warning(f"指标回调执行失败: {e}")
        except Exception as e:
            logger.error(f"通知指标回调失败: {e}")
    
    def get_current_metrics(self) -> OptimizationMetrics:
        """获取当前指标"""
        with self._lock:
            return __import__('copy').deepcopy(self.current_metrics)

    def get_metrics_history(self, count: int = 100) -> List[OptimizationMetrics]:
        """获取历史指标"""
        with self._lock:
            return list(self.metrics_history)[-count:] if isinstance(count,int) and not isinstance(count,bool) and count>0 else []
    
    def get_statistics(self) -> Dict[str, Any]:
        """获取统计信息"""
        with self._lock:
            stats = self.stats.copy()

            stats.update({
                'status': self.status.value,
                'current_metrics': {
                    'overall_score': self.current_metrics.overall_optimization_score,
                    'cache_hit_rate': self.current_metrics.cache_hit_rate,
                    'render_time': self.current_metrics.virtualization_render_time,
                    'network_latency': self.current_metrics.network_latency
                }
            })

        return stats
    
    def export_metrics_data(self, filepath: Optional[str] = None) -> Dict[str, Any]:
        """导出指标数据"""
        if not filepath:
            filepath = f"deep_optimization_metrics_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        
        try:
            export_data = {
                'export_time': datetime.now().isoformat(),
                'monitoring_stats': self.get_statistics(),
                'metrics_history': [
                    {
                        'timestamp': m.timestamp,
                        'cache_hit_rate': m.cache_hit_rate,
                        'render_time': m.virtualization_render_time,
                        'ai_confidence': m.ai_confidence_score,
                        'network_latency': m.network_latency,
                        'overall_score': m.overall_optimization_score
                    }
                    for m in self.get_metrics_history()
                ],
                'alert_thresholds': self.alert_thresholds
            }
            
            with open(filepath, 'w', encoding='utf-8') as f:
                json.dump(export_data, f, indent=2, ensure_ascii=False, default=str)
            
            logger.info(f"指标数据已导出: {filepath}")
            return {'success': True, 'filepath': filepath, 'records_count': len(export_data['metrics_history'])}
            
        except Exception as e:
            logger.error(f"导出指标数据失败: {e}")
            return {'success': False, 'error': str(e)}


# 工厂函数
def create_deep_optimization_monitor(optimization_service: UnifiedOptimizationService,
                                   unified_monitor: UnifiedPerformanceCoordinator = None) -> DeepOptimizationMonitor:
    """创建深度优化监控器实例"""
    return DeepOptimizationMonitor(optimization_service, unified_monitor)


# 全局实例管理
_global_monitors = {}

def get_deep_optimization_monitor(service_id: str = "default") -> Optional[DeepOptimizationMonitor]:
    """获取全局深度优化监控器实例"""
    return _global_monitors.get(service_id)

def register_deep_optimization_monitor(service_id: str, monitor: DeepOptimizationMonitor):
    """注册深度优化监控器实例"""
    _global_monitors[service_id] = monitor
    logger.info(f"注册深度优化监控器: {service_id}")

def unregister_deep_optimization_monitor(service_id: str):
    """注销深度优化监控器实例"""
    if service_id in _global_monitors:
        monitor = _global_monitors[service_id]
        monitor.stop_monitoring()
        del _global_monitors[service_id]
        logger.info(f"注销深度优化监控器: {service_id}")