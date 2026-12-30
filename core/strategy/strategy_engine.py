#!/usr/bin/env python3
"""
策略执行引擎

提供高性能的策略执行、缓存管理和结果存储功能
集成数据库存储，使用系统统一组件
"""

import inspect
import json
import os
import time
import hashlib
import threading
from enum import Enum
from typing import Dict, List, Optional, Any, Union, Tuple
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
import pandas as pd
import numpy as np
from loguru import logger

# 使用系统统一组件
from core.system_adapters import get_config, get_performance_monitor
from .base_strategy import BaseStrategy, StrategySignal
from .strategy_registry import get_strategy_registry, StrategyRegistry
from .strategy_factory import get_strategy_factory
from core.performance import measure_performance

class StrategyEngine:
    """策略执行引擎"""

    def __init__(self, registry: StrategyRegistry = None, max_workers: int = None, cache_size: int = 1000, cache_ttl: int = 3600):
        """
        初始化策略执行引擎

        Args:
            registry: 策略注册器（可选，如果不提供则使用全局单例）
            max_workers: 最大工作线程数
            cache_size: 缓存大小（已弃用，使用统一缓存）
            cache_ttl: 缓存过期时间（已弃用，使用统一缓存）
        """
        self.logger = logger.bind(module=__name__)
        self.config = get_config()
        self.performance_monitor = get_performance_monitor()
        
        if registry is None:
            self.registry = get_strategy_registry()
        else:
            self.registry = registry

        self.database_service = None
        self._database_service_initialized = False

        engine_config = self.config.get('strategy_engine', {})
        self.max_workers = max_workers or engine_config.get('max_workers', 4)

        self._unified_cache_adapter = self._get_unified_cache_adapter()
        
        if self._unified_cache_adapter is not None:
            self.cache = self._unified_cache_adapter
            self.logger.info("使用统一缓存服务")
        else:
            from core.adapters.legacy_cache_adapter import StrategyCacheAdapter
            from core.services.cache_service import CacheService
            _fallback_cache = CacheService()
            _fallback_cache.initialize()
            self.cache = StrategyCacheAdapter(_fallback_cache, "strategy_fallback")
            self.logger.warning("统一缓存服务不可用，使用回退缓存")

        self.executor = ThreadPoolExecutor(max_workers=self.max_workers)

        self._execution_stats = {
            'total_executions': 0,
            'successful_executions': 0,
            'failed_executions': 0,
            'total_execution_time': 0.0,
            'cache_hits': 0,
            'cache_misses': 0
        }
        self._stats_lock = threading.Lock()
        self._strategy_update_lock = threading.RLock()

        # 热更新参数覆盖表：factory 每次 execute 都新建默认参数实例，
        # 不在此保存并在执行前重放，热更新会被静默丢弃
        self._strategy_params_override: Dict[str, Dict[str, Any]] = {}
        self._code_fingerprint_cache: Dict[str, Tuple[int, int, str]] = {}
        self._auto_submit_orders = engine_config.get('auto_submit_orders', False)
        self._submitted_signal_keys = set()  # auto_submit 去重指纹
        self._strategy_name = engine_config.get('strategy_name', 'default')

        self.logger.info(f"策略执行引擎初始化完成: max_workers={self.max_workers}")

    def _get_unified_cache_adapter(self):
        """获取统一缓存适配器"""
        try:
            from core.services.unified_cache_provider import get_strategy_cache
            return get_strategy_cache()
        except ImportError:
            self.logger.debug("统一缓存服务不可用，使用本地缓存")
            return None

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

    def execute_strategy(self, strategy_name: str, data: pd.DataFrame,
                         use_cache: bool = True, save_to_db: bool = True,
                         params: Optional[Dict[str, Any]] = None) -> Tuple[List[StrategySignal], Dict[str, Any]]:
        """
        执行单个策略

        Args:
            strategy_name: 策略名称
            data: 市场数据
            use_cache: 是否使用缓存
            save_to_db: 是否保存到数据库

        Returns:
            (信号列表, 执行信息)
        """
        start_time = time.time()
        execution_info = {
            'strategy_name': strategy_name,
            'start_time': datetime.now(),
            'success': False,
            'error_message': None,
            'execution_time': 0.0,
            'cache_hit': False,
            'signals_count': 0
        }

        try:
            # 缓存键 = 策略名 + 参数规范化哈希 + 代码指纹 + 全量数据哈希。
            # 旧键只有 strategy_name:head/tail 数据哈希，改参数/改代码/
            # 改中间行数据都会误命中旧信号。参数与代码指纹需先有实例，
            # 故实例创建（含热更新覆盖重放）提前到查缓存之前。
            data_hash = self._generate_data_hash(data)
            with self._strategy_update_lock:
                factory = get_strategy_factory()
                strategy_instance = factory.create_strategy(strategy_name)
                if strategy_instance is None:
                    raise ValueError(f"策略不存在或创建失败: {strategy_name}")
                overrides = dict(self._strategy_params_override.get(strategy_name) or {})
                if params:
                    overrides.update(params)  # 本次执行参数优先于热更新覆盖
                if overrides:
                    rejected = self._apply_params(strategy_instance, overrides)
                    if rejected:
                        raise ValueError(f"策略参数被拒绝: {rejected}")
                cache_key = self._generate_cache_key(
                    strategy_name, strategy_instance, data_hash, overrides)

            # 尝试从缓存获取结果
            if use_cache:
                cached_result = self.cache.get(cache_key)
                if cached_result is not None:
                    execution_info['cache_hit'] = True
                    execution_info['success'] = True
                    execution_info['signals_count'] = len(cached_result)
                    execution_info['execution_time'] = time.time() - start_time

                    self._update_stats('cache_hit')
                    self.logger.debug(f"缓存命中: {strategy_name}")
                    return cached_result, execution_info

            # 使用RLock保护执行，防止热更新时的并发读写
            with self._strategy_update_lock:
                # 验证数据
                required_columns = strategy_instance.get_required_columns()
                missing_columns = [
                    col for col in required_columns if col not in data.columns]
                if missing_columns:
                    raise ValueError(f"缺少必需的数据列: {missing_columns}")

                # 执行策略
                with self.performance_monitor.measure_time(f"strategy_execution_{strategy_name}"):
                    signals = strategy_instance.generate_signals(data)

            # 验证信号
            if not isinstance(signals, list):
                raise ValueError("策略必须返回信号列表")

            # 缓存结果 - 传递策略名称用于分组管理
            if use_cache:
                # 根据策略重要性设置优先级（可根据实际情况调整）
                priority = 5  # 默认优先级
                if strategy_name in ['default_momentum', 'default_reversion']:
                    priority = 8  # 内置策略优先级更高
                
                self.cache.put(cache_key, signals, strategy_name=strategy_name, priority=priority)

            # 更新执行信息
            execution_info['success'] = True
            execution_info['signals_count'] = len(signals)
            execution_info['execution_time'] = time.time() - start_time

            # 保存到数据库
            if save_to_db:
                execution_info['persisted'] = False
                try:
                    self._ensure_database_service()
                    if self.database_service:
                        # 获取策略ID
                        all_strategies = self.database_service.list_strategies()
                        if all_strategies is None:
                            execution_info['persist_error'] = 'strategy_list_unavailable'
                            all_strategies = []
                        strategy_id = None
                        for s in all_strategies:
                            if s['name'] == strategy_name:
                                strategy_id = s['id']
                                break

                        if strategy_id:
                            execution_data = {
                                'strategy_id': strategy_id,
                                'execution_time': datetime.now(),
                                'data_hash': data_hash,
                                'signals_count': len(signals),
                                'execution_duration': execution_info['execution_time'],
                                'success': True,
                                'performance_metrics': self._calculate_performance_metrics(signals)
                            }
                            _saved = self.database_service.save_execution_result(execution_data)
                            execution_info['persisted'] = bool(_saved)
                            if not _saved:
                                execution_info['persist_error'] = 'save_returned_false'
                        else:
                            execution_info.setdefault('persist_error', 'strategy_not_in_db')
                except Exception as e:
                    execution_info['persist_error'] = str(e)
                    self.logger.warning(f"保存执行结果到数据库失败: {e}")

            # 信号→订单转换 (P0-3修复)
            if signals and self._auto_submit_orders:
                try:
                    from core.trading.order_service import OrderService
                    from core.trading.signal_adapters import SignalToOrderConverter
                    from analysis.pattern_base import SignalType
                    _valid_trade_types = {SignalType.BUY, SignalType.SELL, SignalType.STRONG_BUY, SignalType.STRONG_SELL, SignalType.CLOSE_LONG, SignalType.CLOSE_SHORT}
                    order_service = OrderService.get_instance() if hasattr(OrderService, 'get_instance') else None
                    if order_service is None:
                        self.logger.warning("OrderService 实例不可用，跳过信号→订单转换")
                    else:
                        # P0: 只提交最新一根的信号。旧版把全部历史信号逐个下单,
                        # 一次执行可把数百个历史信号变成真实订单。
                        _latest_ts = data.index[-1] if len(data) else None
                        _prev_type = None
                        for _s in sorted(signals, key=lambda x: x.timestamp):
                            if _s.timestamp != _latest_ts:
                                _prev_type = _s.signal_type
                        for signal in signals:
                            if signal.timestamp != _latest_ts:
                                continue
                            if signal.signal_type == _prev_type:
                                continue  # 与上一信号同向, 非状态跃迁
                            _key = (strategy_name, str(signal.timestamp),
                                    str(signal.signal_type), float(signal.price or 0))
                            if _key in self._submitted_signal_keys:
                                continue  # 重复执行不重复下单
                            if signal.signal_type in _valid_trade_types:
                                order_request = SignalToOrderConverter.convert(signal, strategy_name)
                                if order_request:
                                    order_service.create_order(order_request)
                                    self._submitted_signal_keys.add(_key)
                                    self.logger.debug(f"策略 {strategy_name} 信号已转订单: {signal.signal_type.value} {order_request.stock_code}")
                except Exception as e:
                    self.logger.error(f"信号→订单转换失败: {e}", exc_info=True)

            # 更新统计
            self._update_stats('success', execution_info['execution_time'])

            self.logger.info(
                f"策略执行成功: {strategy_name}, 信号数: {len(signals)}, 耗时: {execution_info['execution_time']:.3f}s")
            return signals, execution_info

        except Exception as e:
            execution_info['success'] = False
            execution_info['error_message'] = str(e)
            execution_info['execution_time'] = time.time() - start_time

            # 保存失败记录到数据库
            if save_to_db:
                try:
                    self._ensure_database_service()
                    if self.database_service:
                        # 获取策略ID
                        all_strategies = self.database_service.list_strategies() or []
                        strategy_id = None
                        for s in all_strategies:
                            if s['name'] == strategy_name:
                                strategy_id = s['id']
                                break

                        if strategy_id:
                            data_hash = self._generate_data_hash(data)
                            execution_data = {
                                'strategy_id': strategy_id,
                                'execution_time': datetime.now(),
                                'data_hash': data_hash,
                                'signals_count': 0,
                                'execution_duration': execution_info['execution_time'],
                                'success': False,
                                'error_message': str(e)
                            }
                            self.database_service.save_execution_result(execution_data)
                except Exception as db_e:
                    self.logger.warning(f"保存失败记录到数据库失败: {db_e}")

            # 更新统计
            self._update_stats('failure', execution_info['execution_time'])

            self.logger.error(f"策略执行失败: {strategy_name}, 错误: {e}")
            return [], execution_info

    def execute_strategies_batch(self, strategy_names: List[str], data: pd.DataFrame,
                                 use_cache: bool = True, save_to_db: bool = True) -> Dict[str, Tuple[List[StrategySignal], Dict[str, Any]]]:
        """
        批量执行策略

        Args:
            strategy_names: 策略名称列表
            data: 市场数据
            use_cache: 是否使用缓存
            save_to_db: 是否保存到数据库

        Returns:
            策略名称到(信号列表, 执行信息)的映射
        """
        self.logger.info(f"开始批量执行策略: {len(strategy_names)}个策略")

        results = {}
        futures = {}

        # 提交执行任务
        for strategy_name in strategy_names:
            future = self.executor.submit(
                self.execute_strategy,
                strategy_name,
                data,
                use_cache,
                save_to_db
            )
            futures[future] = strategy_name

        # 收集结果
        for future in as_completed(futures):
            strategy_name = futures[future]
            try:
                signals, execution_info = future.result()
                results[strategy_name] = (signals, execution_info)
            except Exception as e:
                self.logger.error(f"批量执行策略失败 {strategy_name}: {e}")
                results[strategy_name] = ([], {
                    'strategy_name': strategy_name,
                    'success': False,
                    'error_message': str(e),
                    'execution_time': 0.0
                })

        self.logger.info(f"批量执行策略完成: {len(results)}个结果")
        return results

    @measure_performance("StrategyEngine.execute_strategies_parallel")
    def execute_strategies_parallel(self, strategies_data: List[Tuple[str, pd.DataFrame]],
                                    use_cache: bool = True, save_to_db: bool = True) -> Dict[str, Tuple[List[StrategySignal], Dict[str, Any]]]:
        """
        并行执行不同数据的策略

        Args:
            strategies_data: (策略名称, 数据)元组列表
            use_cache: 是否使用缓存
            save_to_db: 是否保存到数据库

        Returns:
            策略名称到(信号列表, 执行信息)的映射
        """
        self.logger.info(f"开始并行执行策略: {len(strategies_data)}个任务")

        results = {}
        futures = {}

        # 提交执行任务
        for strategy_name, data in strategies_data:
            future = self.executor.submit(
                self.execute_strategy,
                strategy_name,
                data,
                use_cache,
                save_to_db
            )
            futures[future] = strategy_name

        # 收集结果
        for future in as_completed(futures):
            strategy_name = futures[future]
            try:
                signals, execution_info = future.result()
                results[strategy_name] = (signals, execution_info)
            except Exception as e:
                self.logger.error(f"并行执行策略失败 {strategy_name}: {e}")
                results[strategy_name] = ([], {
                    'strategy_name': strategy_name,
                    'success': False,
                    'error_message': str(e),
                    'execution_time': 0.0
                })

        self.logger.info(f"并行执行策略完成: {len(results)}个结果")
        return results

    def get_execution_history(self, strategy_name: str, limit: int = 100) -> List[Dict[str, Any]]:
        """
        获取策略执行历史

        Args:
            strategy_name: 策略名称
            limit: 返回记录数限制

        Returns:
            执行历史列表
        """
        try:
            self._ensure_database_service()
            if not self.database_service:
                return []

            # 先根据策略名称查找策略ID
            all_strategies = self.database_service.list_strategies()
            if all_strategies is None:
                self.last_history_error = getattr(
                    self.database_service, 'last_list_strategies_error', 'db_error')
                return None
            strategy_id = None
            for s in all_strategies:
                if s['name'] == strategy_name:
                    strategy_id = s['id']
                    break

            if not strategy_id:
                self.logger.warning(f"未找到策略: {strategy_name}")
                return []

            return self.database_service.get_execution_history(strategy_id, limit)
        except Exception as e:
            self.logger.error(f"获取执行历史失败 {strategy_name}: {e}")
            return []

    def clear_cache(self, strategy_name: Optional[str] = None):
        """
        清理缓存

        Args:
            strategy_name: 策略名称，None表示清理所有缓存
        """
        if strategy_name is None:
            self.cache.clear()
            self.logger.info("已清理所有策略缓存")
        else:
            if hasattr(self.cache, 'invalidate_by_strategy'):
                self.cache.invalidate_by_strategy(strategy_name)
            else:
                self.cache.clear()
            self.logger.info(f"已清理策略缓存: {strategy_name}")

    def get_engine_stats(self) -> Dict[str, Any]:
        """获取引擎统计信息"""
        with self._stats_lock:
            stats = self._execution_stats.copy()

        # 添加缓存统计
        stats['cache'] = self.cache.get_stats()

        # 计算平均执行时间
        if stats['total_executions'] > 0:
            stats['average_execution_time'] = stats['total_execution_time'] / \
                stats['total_executions']
        else:
            stats['average_execution_time'] = 0.0

        # 计算成功率
        if stats['total_executions'] > 0:
            stats['success_rate'] = stats['successful_executions'] / \
                stats['total_executions']
        else:
            stats['success_rate'] = 0.0

        # 添加线程池信息
        stats['thread_pool'] = {
            'max_workers': self.max_workers,
            'active_threads': self.executor._threads.__len__() if hasattr(self.executor, '_threads') else 0
        }

        return stats

    def get_available_strategies(self) -> List[Dict[str, Any]]:
        """获取可用策略列表（委托给StrategyFactory）

        Returns:
            List[Dict]: 策略列表，每个dict包含name和id
        """
        try:
            factory = get_strategy_factory()
            strategy_names = factory.get_available_strategies()

            # 转换为 {name, id} 格式
            result = []
            for name in strategy_names:
                metadata = factory.get_strategy_metadata(name)
                if metadata:
                    result.append({
                        'name': name,
                        'id': metadata.get('id', name),
                        'category': metadata.get('category', 'custom'),
                        'description': metadata.get('description', '')
                    })
                else:
                    result.append({'name': name, 'id': name})

            self.logger.debug(f"获取可用策略列表: {len(result)} 个")
            return result
        except Exception as e:
            self.logger.error(f"获取可用策略列表失败: {e}")
            return []

    def get_strategy_instance(self, strategy_name: str) -> Optional[BaseStrategy]:
        """获取策略实例（委托给StrategyFactory）

        Args:
            strategy_name: 策略名称

        Returns:
            BaseStrategy: 策略实例
        """
        try:
            factory = get_strategy_factory()
            strategy = factory.create_strategy(strategy_name)
            if strategy is None:
                self.logger.warning(f"策略不存在或创建失败: {strategy_name}")
            return strategy
        except Exception as e:
            self.logger.error(f"获取策略实例失败 {strategy_name}: {e}")
            return None

    def update_strategy_params(self, strategy_name: str, params: Dict[str, Any]) -> bool:
        """
        热更新策略参数（使用RLock保护并发安全）

        Args:
            strategy_name: 策略名称
            params: 参数字典

        Returns:
            bool: 更新是否成功
        """
        with self._strategy_update_lock:
            try:
                factory = get_strategy_factory()
                strategy = factory.create_strategy(strategy_name)
                if strategy is None:
                    self.logger.warning(f"策略不存在，无法热更新参数: {strategy_name}")
                    return False

                rejected = self._apply_params(strategy, params)
                if rejected:
                    self.logger.warning(f"热更新参数被拒绝 {strategy_name}: {rejected}")
                    return False
                # 持久化覆盖（下次 execute 新建实例时重放）+ 清该策略
                # 缓存，杜绝旧参数信号被继续命中
                merged = dict(self._strategy_params_override.get(strategy_name, {}))
                merged.update(params)
                self._strategy_params_override[strategy_name] = merged
                self.clear_cache(strategy_name)

                self.logger.info(f"策略参数热更新成功: {strategy_name}, params={params}")
                return True

            except Exception as e:
                self.logger.error(f"策略参数热更新失败 {strategy_name}: {e}")
                return False

    def shutdown(self, wait: bool = True):
        """
        关闭执行引擎

        Args:
            wait: 是否等待正在执行的任务完成
        """
        self.logger.info("正在关闭策略执行引擎...")

        # 关闭线程池
        self.executor.shutdown(wait=wait)

        # 清理缓存
        self.cache.clear()

        self.logger.info("策略执行引擎已关闭")

    @staticmethod
    def _normalize_for_hash(value: Any) -> Any:
        """参数规范化：dict 键序无关、tuple/list 等价、Enum 取值、
        set 排序；类型仍可区分（1 / "1" / True 哈希不同）。"""
        if isinstance(value, Enum):
            return {'__enum__': f"{type(value).__name__}.{value.name}",
                    'value': StrategyEngine._normalize_for_hash(value.value)}
        if isinstance(value, dict):
            return {str(k): StrategyEngine._normalize_for_hash(value[k])
                    for k in sorted(value, key=str)}
        if isinstance(value, (list, tuple)):
            return [StrategyEngine._normalize_for_hash(v) for v in value]
        if isinstance(value, (set, frozenset)):
            return sorted((StrategyEngine._normalize_for_hash(v) for v in value),
                          key=lambda v: json.dumps(v, sort_keys=True, default=str))
        if isinstance(value, float) and value != value:
            return '__nan__'
        if isinstance(value, (str, int, float, bool)) or value is None:
            return value
        return {'__repr__': repr(value)}

    @classmethod
    def _params_fingerprint(cls, strategy_instance: Any,
                            overrides: Optional[Dict[str, Any]] = None) -> str:
        params: Dict[str, Any] = {}
        if hasattr(strategy_instance, 'get_parameters_dict'):
            try:
                params.update(strategy_instance.get_parameters_dict() or {})
            except Exception:
                pass
        if overrides:
            params.update(overrides)
        normalized = cls._normalize_for_hash(params)
        return hashlib.sha256(
            json.dumps(normalized, sort_keys=True, default=str).encode()
        ).hexdigest()

    def _code_fingerprint(self, strategy_instance: Any) -> str:
        """策略代码指纹：所在模块文件内容哈希（覆盖类外 helper），
        按 (mtime, size) 备忘；取不到文件时退到类源码/qualname。"""
        cls = type(strategy_instance)
        try:
            path = inspect.getfile(cls)
            st = os.stat(path)
            cached = self._code_fingerprint_cache.get(path)
            if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                return cached[2]
            with open(path, 'rb') as fh:
                digest = hashlib.sha256(fh.read()).hexdigest()
            self._code_fingerprint_cache[path] = (st.st_mtime_ns, st.st_size, digest)
            return digest
        except Exception:
            pass
        try:
            return hashlib.sha256(inspect.getsource(cls).encode()).hexdigest()
        except Exception:
            return hashlib.sha256(
                f"{cls.__module__}.{cls.__qualname__}".encode()).hexdigest()

    def _generate_cache_key(self, strategy_name: str, strategy_instance: Any,
                            data_hash: str,
                            overrides: Optional[Dict[str, Any]] = None) -> str:
        return (f"{strategy_name}:"
                f"{self._params_fingerprint(strategy_instance, overrides)}:"
                f"{self._code_fingerprint(strategy_instance)}:"
                f"{data_hash}")

    @staticmethod
    def _apply_params(strategy: Any, params: Dict[str, Any]) -> List[str]:
        """把参数写进实例, 返回被拒绝的参数名列表。
        旧版未知参数/校验失败静默丢弃, 热更新仍报成功 (假成功)。"""
        rejected = []
        remaining = dict(params)
        if hasattr(strategy, 'set_parameter'):
            known = getattr(strategy, 'parameters', {}) or {}
            for key in list(remaining):
                if key in known:
                    if not strategy.set_parameter(key, remaining.pop(key)):
                        rejected.append(key)
        if remaining:
            if hasattr(strategy, 'update_params'):
                try:
                    strategy.update_params(remaining)
                except Exception:
                    rejected.extend(remaining)
            elif hasattr(strategy, 'set_params'):
                try:
                    strategy.set_params(remaining)
                except Exception:
                    rejected.extend(remaining)
            else:
                for key, value in remaining.items():
                    if hasattr(strategy, key) and not key.startswith('_'):
                        setattr(strategy, key, value)
                    else:
                        rejected.append(key)
        return rejected

    def _generate_data_hash(self, data: pd.DataFrame) -> str:
        """全量数据哈希：hash_pandas_object 逐行哈希（含索引）+ 形状/
        列名/dtype。旧实现只看 head/tail，中间行变化不失效。"""
        row_hashes = pd.util.hash_pandas_object(data, index=True)
        h = hashlib.sha256()
        h.update(str(data.shape).encode())
        h.update(json.dumps([str(c) for c in data.columns]).encode())
        h.update(json.dumps([str(d) for d in data.dtypes]).encode())
        h.update(np.ascontiguousarray(row_hashes.to_numpy()).tobytes())
        return h.hexdigest()

    def _calculate_performance_metrics(self, signals: List[StrategySignal]) -> Dict[str, Any]:
        """计算性能指标，字段与PerformanceMetrics数据类对齐"""
        if not signals:
            return {
                'total_trades': 0, 'winning_trades': 0, 'losing_trades': 0,
                'total_return': 0.0, 'annual_return': 0.0,
                'sharpe_ratio': 0.0, 'max_drawdown': 0.0,
                'win_rate': 0.0, 'profit_factor': 0.0,
                'avg_win': 0.0, 'avg_loss': 0.0,
                'signal_count': 0, 'buy_signals': 0, 'sell_signals': 0,
            }

        try:
            buy_signals = [s for s in signals if s.signal_type.value == 'BUY']
            sell_signals = [s for s in signals if s.signal_type.value == 'SELL']
            hold_signals = [s for s in signals if s.signal_type.value not in ('BUY', 'SELL')]

            total_trades = len(buy_signals) + len(sell_signals)
            buy_prices = [s.price for s in buy_signals if s.price > 0]
            sell_prices = [s.price for s in sell_signals if s.price > 0]
            buy_confidences = [s.confidence for s in buy_signals]
            sell_confidences = [s.confidence for s in sell_signals]

            avg_buy_price = np.mean(buy_prices) if buy_prices else 0.0
            avg_sell_price = np.mean(sell_prices) if sell_prices else 0.0
            avg_buy_confidence = np.mean(buy_confidences) if buy_confidences else 0.0
            avg_sell_confidence = np.mean(sell_confidences) if sell_confidences else 0.0

            sorted_signals = sorted(signals, key=lambda s: s.timestamp)
            buy_queue = []
            returns = []
            for s in sorted_signals:
                if s.signal_type.value == 'BUY' and s.price > 0:
                    buy_queue.append(s.price)
                elif s.signal_type.value == 'SELL' and s.price > 0:
                    if buy_queue:
                        buy_price = buy_queue.pop(0)
                        r = (s.price - buy_price) / buy_price
                        returns.append(r)
            paired_trades = len(returns)

            winning_trades = sum(1 for r in returns if r > 0)
            losing_trades = sum(1 for r in returns if r <= 0)

            total_return = sum(returns) if returns else 0.0
            avg_return = total_return / len(returns) if returns else 0.0

            if returns:
                avg_win = sum(r for r in returns if r > 0) / winning_trades if winning_trades > 0 else 0.0
                avg_loss = sum(r for r in returns if r <= 0) / losing_trades if losing_trades > 0 else 0.0
            else:
                avg_win = 0.0
                avg_loss = 0.0

            gross_profit = sum(r for r in returns if r > 0) if returns else 0.0
            gross_loss = abs(sum(r for r in returns if r <= 0)) if returns else 0.0
            profit_factor = gross_profit / gross_loss if gross_loss > 0 else (float('inf') if gross_profit > 0 else 0.0)

            win_rate = winning_trades / len(returns) if returns else 0.0

            peak = 0.0
            cumulative = 0.0
            max_drawdown = 0.0
            for r in returns:
                cumulative += r
                peak = max(peak, cumulative)
                drawdown = peak - cumulative
                max_drawdown = max(max_drawdown, drawdown)

            return_std = float(np.std(returns)) if len(returns) > 1 else 0.0
            sharpe_ratio = (avg_return / return_std) if return_std > 0 else 0.0

            metrics = {
                'total_trades': total_trades,
                'winning_trades': winning_trades,
                'losing_trades': losing_trades,
                'total_return': round(total_return, 6),
                'annual_return': round(total_return * (252 / max(len(returns), 1)), 6),
                'sharpe_ratio': round(sharpe_ratio, 4),
                'max_drawdown': round(max_drawdown, 6),
                'win_rate': round(win_rate, 4),
                'profit_factor': round(profit_factor, 4) if profit_factor != float('inf') else -1.0,
                'avg_win': round(avg_win, 6),
                'avg_loss': round(avg_loss, 6),
                'signal_count': len(signals),
                'buy_signals': len(buy_signals),
                'sell_signals': len(sell_signals),
                'hold_signals': len(hold_signals),
                'avg_buy_price': round(avg_buy_price, 4),
                'avg_sell_price': round(avg_sell_price, 4),
                'avg_buy_confidence': round(avg_buy_confidence, 4),
                'avg_sell_confidence': round(avg_sell_confidence, 4),
            }

            return metrics

        except Exception as e:
            self.logger.warning(f"计算性能指标失败: {e}")
            return {
                'total_trades': len(signals), 'winning_trades': 0, 'losing_trades': 0,
                'total_return': 0.0, 'annual_return': 0.0,
                'sharpe_ratio': 0.0, 'max_drawdown': 0.0,
                'win_rate': 0.0, 'profit_factor': 0.0,
                'avg_win': 0.0, 'avg_loss': 0.0,
                'signal_count': len(signals), 'error': str(e),
            }

    def _update_stats(self, result_type: str, execution_time: float = 0.0):
        """更新统计信息"""
        with self._stats_lock:
            self._execution_stats['total_executions'] += 1
            self._execution_stats['total_execution_time'] += execution_time

            if result_type == 'success':
                self._execution_stats['successful_executions'] += 1
            elif result_type == 'failure':
                self._execution_stats['failed_executions'] += 1
            elif result_type == 'cache_hit':
                self._execution_stats['cache_hits'] += 1
            elif result_type == 'cache_miss':
                self._execution_stats['cache_misses'] += 1

# 全局单例实例
_strategy_engine = None
_engine_lock = threading.Lock()

def get_strategy_engine() -> StrategyEngine:
    """获取策略执行引擎单例"""
    global _strategy_engine

    if _strategy_engine is None:
        with _engine_lock:
            if _strategy_engine is None:
                _strategy_engine = StrategyEngine()

    return _strategy_engine

def initialize_strategy_engine(max_workers: int = None, cache_size: int = 1000,
                               cache_ttl: int = 3600) -> StrategyEngine:
    """初始化策略执行引擎"""
    global _strategy_engine

    with _engine_lock:
        _strategy_engine = StrategyEngine(max_workers, cache_size, cache_ttl)

    return _strategy_engine
