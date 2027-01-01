from loguru import logger
"""
超高性能回测优化器（R3警告：本核无涨跌停/停牌/T+1市场规则门控，仅作性能基准，正式回测走统一引擎）
使用GPU加速、分布式计算、内存映射等最新优化技术
对标顶级量化平台的性能标准
"""

import numpy as np
import pandas as pd
import multiprocessing as mp
import threading
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor
import mmap
import os
import psutil
import gc
import time
from typing import Dict, List, Optional, Any, Tuple, Union, Callable
from datetime import datetime, timedelta
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
import hashlib  # 哈希计算
from core.cost_model import DEFAULT_COST_MODEL, resolve_cost_model
# 纯Loguru架构，移除旧的日志导入

# 可选依赖 - GPU和分布式计算
try:
    import numba
    from numba import cuda, jit, njit, prange
    NUMBA_AVAILABLE = True
except ImportError:
    logger.warning("Numba未安装，GPU加速功能不可用")
    NUMBA_AVAILABLE = False
    # 创建dummy装饰器

    def jit(*args, **kwargs):
        def decorator(func):
            return func
        return decorator if not args else decorator(args[0])
    njit = jit
    prange = range

try:
    import cupy as cp
    CUPY_AVAILABLE = True
except ImportError:
    logger.debug("CuPy未安装，GPU数组计算不可用")
    CUPY_AVAILABLE = False
    cp = None

try:
    import dask.dataframe as dd
    import dask.array as da
    from dask.distributed import Client, as_completed
    DASK_AVAILABLE = True
except ImportError:
    logger.debug("Dask未安装，分布式计算不可用")
    DASK_AVAILABLE = False
    dd = None
    da = None
    Client = None

try:
    import ray
    RAY_AVAILABLE = True
except ImportError:
    logger.debug("Ray未安装，分布式框架不可用")
    RAY_AVAILABLE = False
    # R3: ray=None 时类体 @ray.remote 在导入期 AttributeError, base 环境整模块崩。
    # 给 dummy remote 装饰器保持可导入; 真正分布式路径仍由 RAY_AVAILABLE 门控。
    class _RayStub:
        @staticmethod
        def remote(fn=None, **_kw):
            return fn if fn is not None else (lambda f: f)
    ray = _RayStub()

try:
    import h5py
    H5PY_AVAILABLE = True
except ImportError:
    logger.debug("h5py未安装，HDF5存储不可用")
    H5PY_AVAILABLE = False
    h5py = None

try:
    import zarr
    ZARR_AVAILABLE = True
except ImportError:
    logger.debug("Zarr未安装，云原生存储不可用")
    ZARR_AVAILABLE = False
    zarr = None


class PerformanceLevel(Enum):
    """性能级别"""
    STANDARD = "standard"        # 标准性能
    HIGH = "high"               # 高性能
    ULTRA = "ultra"             # 超高性能
    EXTREME = "extreme"         # 极致性能


class ComputeBackend(Enum):
    """计算后端"""
    CPU = "cpu"                 # CPU计算
    GPU = "gpu"                 # GPU计算
    DISTRIBUTED = "distributed"  # 分布式计算
    HYBRID = "hybrid"           # 混合计算


@dataclass
class PerformanceMetrics:
    """性能指标"""
    execution_time: float
    throughput: float  # 每秒处理的数据点数
    memory_usage: float
    cpu_utilization: float
    cache_hit_rate: float
    parallel_efficiency: float
    optimization_level: str


class UltraPerformanceOptimizer:
    """
    超高性能回测优化器
    集成多种最新优化技术
    """

    def __init__(self,
                 performance_level: PerformanceLevel = PerformanceLevel.ULTRA,
                 compute_backend: ComputeBackend = ComputeBackend.HYBRID):
        """
        初始化超高性能优化器

        Args:
            performance_level: 性能级别
            compute_backend: 计算后端
            # log_manager: 已迁移到Loguru日志系统
        """
        if isinstance(performance_level,str):
            try: performance_level=PerformanceLevel(performance_level.lower())
            except Exception: raise ValueError(f'未知performance_level: {performance_level!r}')
        if isinstance(compute_backend,str):
            try: compute_backend=ComputeBackend(compute_backend.lower())
            except Exception: raise ValueError(f'未知compute_backend: {compute_backend!r}')
        if not isinstance(performance_level,PerformanceLevel): raise ValueError('performance_level须枚举')
        if not isinstance(compute_backend,ComputeBackend): raise ValueError('compute_backend须枚举')
        self.performance_level = performance_level
        self.compute_backend = compute_backend
        # 纯Loguru架构，移除log_manager依赖

        # 系统信息
        self.cpu_count = mp.cpu_count()
        self.memory_total = psutil.virtual_memory().total
        self.gpu_available = self._check_gpu_availability()

        # 性能配置
        self.config = self._initialize_performance_config()

        # 缓存系统
        from collections import OrderedDict as _OD
        self.cache = _OD()
        self._cache_bytes = 0
        self.cache_stats = {"hits": 0, "misses": 0}
        self._cache_lock = threading.Lock()
        self._backend_lock = threading.RLock()  # benchmark改后端与并发optimize串行化

        # 分布式客户端
        self.dask_client = None
        self.ray_initialized = False
        self._compute_env_initialized = False
        self._disposed = False

        # 延迟初始化计算环境（避免Windows多进程问题）
        # self._initialize_compute_environment()  # 改为按需初始化

    def _check_gpu_availability(self) -> bool:
        """检查GPU可用性"""
        if not CUPY_AVAILABLE:
            logger.debug("CuPy未安装，GPU加速不可用")
            return False

        try:
            # 检查GPU设备
            cp.cuda.Device(0).compute_capability
            logger.info("CuPy GPU可用")
            return True
        except Exception as e:
            logger.debug(f"GPU检测失败: {e}")
            return False

    def _initialize_performance_config(self) -> Dict[str, Any]:
        """初始化性能配置"""
        base_config = {
            "chunk_size": 10000,
            "max_workers": self.cpu_count,
            "memory_limit": self.memory_total * 0.8,
            "cache_size": 1000,
            "cache_max_bytes": int(min(self.memory_total * 0.2, 512 * 1024 * 1024)),
            "gpu_memory_fraction": 0.8,
            "prefetch_factor": 2
        }

        if self.performance_level == PerformanceLevel.STANDARD:
            return base_config
        elif self.performance_level == PerformanceLevel.HIGH:
            base_config.update({
                "chunk_size": 50000,
                "max_workers": self.cpu_count * 2,
                "cache_size": 5000,
                "prefetch_factor": 4
            })
        elif self.performance_level == PerformanceLevel.ULTRA:
            base_config.update({
                "chunk_size": 100000,
                "max_workers": self.cpu_count * 4,
                "cache_size": 10000,
                "prefetch_factor": 8,
                "use_memory_mapping": True,
                "use_vectorization": True
            })
        else:  # EXTREME
            base_config.update({
                "chunk_size": 500000,
                "max_workers": self.cpu_count * 8,
                "cache_size": 50000,
                "prefetch_factor": 16,
                "use_memory_mapping": True,
                "use_vectorization": True,
                "use_gpu_acceleration": self.gpu_available,
                "use_distributed_computing": True
            })

        return base_config

    def _ensure_compute_environment(self):
        """确保计算环境已初始化（延迟加载）"""
        if self._compute_env_initialized:
            return

        try:
            self._initialize_compute_environment()
            self._compute_env_initialized = True
        except Exception as e:
            logger.warning(f"计算环境初始化失败: {e}，将使用基础模式")

    def _initialize_compute_environment(self):
        """初始化计算环境（内部方法，由_ensure_compute_environment调用）"""
        try:
            # 初始化Dask分布式客户端
            if self.compute_backend in [ComputeBackend.DISTRIBUTED, ComputeBackend.HYBRID]:
                try:
                    self.dask_client = Client(
                        n_workers=self.config["max_workers"],
                        threads_per_worker=2,
                        memory_limit=f"{self.config['memory_limit'] // self.config['max_workers']}B"
                    )
                    logger.info(
                        f"Dask客户端已初始化: {self.dask_client.dashboard_link}")
                except Exception as e:
                    logger.warning(f"Dask初始化失败: {e}")

            # 初始化Ray
            if self.performance_level == PerformanceLevel.EXTREME:
                try:
                    if not ray.is_initialized():
                        ray.init(
                            num_cpus=self.cpu_count,
                            object_store_memory=int(
                                self.config['memory_limit'] * 0.3)
                        )
                        self.ray_initialized = True
                        logger.info("Ray已初始化")
                except Exception as e:
                    logger.warning(f"Ray初始化失败: {e}")

        except Exception as e:
            logger.error(f"计算环境初始化失败: {e}")

    @staticmethod
    def _resolve_cost(kwargs):
        """kwargs cost_model / legacy fee kwargs -> one CostModel (defaults
        from core.cost_model, shared with every other engine)."""
        return resolve_cost_model(
            kwargs.get('cost_model'),
            commission_pct=kwargs.get('commission_pct'),
            slippage_pct=kwargs.get('slippage_pct'),
            min_commission=kwargs.get('min_commission'),
            stamp_tax_pct=kwargs.get('stamp_tax_pct'),
            transfer_fee_pct=kwargs.get('transfer_fee_pct'),
            allow_short=kwargs.get('allow_short'), lot_size=kwargs.get('lot_size'),
            lot_step=kwargs.get('lot_step'))

    @staticmethod
    @njit(cache=True, fastmath=True)
    def _ultra_fast_backtest_core(prices: np.ndarray,
                                  signals: np.ndarray,
                                  initial_capital: float,
                                  position_size: float,
                                  commission_pct: float = DEFAULT_COST_MODEL.commission_pct,
                                  slippage_pct: float = DEFAULT_COST_MODEL.slippage_pct,
                                  min_commission: float = DEFAULT_COST_MODEL.min_commission,
                                  stamp_tax_pct: float = DEFAULT_COST_MODEL.stamp_tax_pct,
                                  transfer_fee_pct: float = DEFAULT_COST_MODEL.transfer_fee_pct,
                                  allow_short: bool = DEFAULT_COST_MODEL.allow_short,
                                  lot_size: float = float(DEFAULT_COST_MODEL.lot_size),
                                  lot_step: float = float(DEFAULT_COST_MODEL.lot_size)) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Ultra njit core. Costs mirror core.cost_model.CostModel exactly
        (previously commission-only, and full-size buys never filled because
        shares were sized before adding commission). A-share short opening
        rejected unless allow_short; one transaction per bar.
        WARNING benchmark-only: NO market-rule gates."""
        n = len(prices)
        if n == 0 or len(signals) != n:
            return (np.zeros(0, dtype=np.float64),
                    np.zeros(0, dtype=np.float64),
                    np.zeros(0, dtype=np.float64))
        positions = np.zeros(n, dtype=np.float64)
        capital = np.zeros(n, dtype=np.float64)
        returns = np.zeros(n, dtype=np.float64)
        capital[0] = initial_capital
        current_position = 0.0
        current_cash = initial_capital
        for i in range(1, n):
            signal = signals[i-1]  # causal: signal from prior bar, execute this bar
            price = prices[i]
            if signal == 1 and current_position == 0:  # buy open (no stamp)
                exec_price = price * (1.0 + slippage_pct)
                budget = current_cash * position_size
                shares = budget / (exec_price * (1.0 + commission_pct + transfer_fee_pct))
                if shares * exec_price * commission_pct < min_commission:
                    shares = (budget - min_commission) / (exec_price * (1.0 + transfer_fee_pct)) if budget > min_commission else 0.0
                shares = (lot_size + np.floor((shares - lot_size) / lot_step) * lot_step) if (lot_size > 1 and shares >= lot_size) else (0.0 if lot_size > 1 else shares)
                value = shares * exec_price
                fee = (max(value * commission_pct, min_commission) + value * transfer_fee_pct) if shares > 0 else 0.0
                current_position = shares
                current_cash -= value + fee
            elif signal == -1 and current_position > 0:  # sell close (stamp)
                exec_price = price * (1.0 - slippage_pct)
                value = current_position * exec_price
                fee = max(value * commission_pct, min_commission) + value * (stamp_tax_pct + transfer_fee_pct)
                current_cash += value - fee
                current_position = 0.0
            elif signal == -1 and current_position == 0 and allow_short:  # short open (stamp)
                exec_price = price * (1.0 - slippage_pct)
                budget = current_cash * position_size
                shares = budget / (exec_price * (1.0 + commission_pct + stamp_tax_pct + transfer_fee_pct))
                if shares * exec_price * commission_pct < min_commission:
                    shares = (budget - min_commission) / (exec_price * (1.0 + stamp_tax_pct + transfer_fee_pct)) if budget > min_commission else 0.0
                shares = (lot_size + np.floor((shares - lot_size) / lot_step) * lot_step) if (lot_size > 1 and shares >= lot_size) else (0.0 if lot_size > 1 else shares)
                value = shares * exec_price
                fee = (max(value * commission_pct, min_commission) + value * (stamp_tax_pct + transfer_fee_pct)) if shares > 0 else 0.0
                current_position = -shares
                current_cash += value - fee
            elif signal == 1 and current_position < 0:  # cover (no stamp)
                exec_price = price * (1.0 + slippage_pct)
                value = abs(current_position) * exec_price
                fee = max(value * commission_pct, min_commission) + value * transfer_fee_pct
                current_cash -= value + fee
                current_position = 0.0
            positions[i] = current_position
            capital[i] = current_cash + current_position * price
            if capital[i-1] != 0:
                returns[i] = (capital[i] - capital[i-1]) / capital[i-1]
        return positions, capital, returns

    def _gpu_accelerated_backtest(self, data: pd.DataFrame, **kwargs) -> pd.DataFrame:
        """GPU加速回测"""
        try:
            if not self.gpu_available:
                raise RuntimeError("GPU不可用")

            # 将数据转移到GPU
            prices_gpu = cp.asarray(data['close'].values, dtype=cp.float64)
            signals_gpu = cp.asarray(data['signal'].values, dtype=cp.float64)

            # GPU核函数 (mirrors _ultra_fast_backtest_core / CostModel math)
            cm = self._resolve_cost(kwargs)

            @cp.fuse()
            def gpu_backtest_kernel(prices, signals, initial_capital, position_size,
                                    commission_pct, slippage_pct, min_commission,
                                    stamp_tax_pct, transfer_fee_pct, allow_short, lot_size, lot_step):
                n = len(prices)
                positions = cp.zeros(n, dtype=cp.float64)
                capital = cp.zeros(n, dtype=cp.float64)
                returns = cp.zeros(n, dtype=cp.float64)
                capital[0] = initial_capital
                current_position = 0.0
                current_cash = initial_capital
                for i in range(1, n):
                    signal = signals[i-1]  # causal: signal from prior bar, execute this bar
                    price = prices[i]
                    if signal == 1 and current_position == 0:
                        exec_price = price * (1.0 + slippage_pct)
                        budget = current_cash * position_size
                        shares = budget / (exec_price * (1.0 + commission_pct + transfer_fee_pct))
                        if shares * exec_price * commission_pct < min_commission:
                            shares = (budget - min_commission) / (exec_price * (1.0 + transfer_fee_pct)) if budget > min_commission else 0.0
                        shares = (lot_size + cp.floor((shares - lot_size) / lot_step) * lot_step) if (lot_size > 1 and shares >= lot_size) else (0.0 if lot_size > 1 else shares)
                        value = shares * exec_price
                        fee = (max(value * commission_pct, min_commission) + value * transfer_fee_pct) if shares > 0 else 0.0
                        current_position = shares
                        current_cash -= value + fee
                    elif signal == -1 and current_position > 0:
                        exec_price = price * (1.0 - slippage_pct)
                        value = current_position * exec_price
                        fee = max(value * commission_pct, min_commission) + value * (stamp_tax_pct + transfer_fee_pct)
                        current_cash += value - fee
                        current_position = 0.0
                    elif signal == -1 and current_position == 0 and allow_short:
                        exec_price = price * (1.0 - slippage_pct)
                        budget = current_cash * position_size
                        shares = budget / (exec_price * (1.0 + commission_pct + stamp_tax_pct + transfer_fee_pct))
                        if shares * exec_price * commission_pct < min_commission:
                            shares = (budget - min_commission) / (exec_price * (1.0 + stamp_tax_pct + transfer_fee_pct)) if budget > min_commission else 0.0
                        shares = (lot_size + cp.floor((shares - lot_size) / lot_step) * lot_step) if (lot_size > 1 and shares >= lot_size) else (0.0 if lot_size > 1 else shares)
                        value = shares * exec_price
                        fee = (max(value * commission_pct, min_commission) + value * (stamp_tax_pct + transfer_fee_pct)) if shares > 0 else 0.0
                        current_position = -shares
                        current_cash += value - fee
                    elif signal == 1 and current_position < 0:
                        exec_price = price * (1.0 + slippage_pct)
                        value = abs(current_position) * exec_price
                        fee = max(value * commission_pct, min_commission) + value * transfer_fee_pct
                        current_cash -= value + fee
                        current_position = 0.0
                    positions[i] = current_position
                    capital[i] = current_cash + current_position * price
                    if capital[i-1] != 0:
                        returns[i] = (capital[i] - capital[i-1]) / capital[i-1]
                return positions, capital, returns

            # 执行GPU计算
            positions_gpu, capital_gpu, returns_gpu = gpu_backtest_kernel(
                prices_gpu, signals_gpu,
                kwargs.get('initial_capital', 100000),
                kwargs.get('position_size', 1.0),
                *cm.as_njit_args()
            )

            # 将结果转回CPU
            result = data.copy()
            result['position'] = cp.asnumpy(positions_gpu)
            result['capital'] = cp.asnumpy(capital_gpu)
            result['returns'] = cp.asnumpy(returns_gpu)
            result['cumulative_returns'] = (
                1 + result['returns']).cumprod() - 1
            result.attrs['actual_backend'] = 'gpu'
            self._last_actual_backend = 'gpu'
            return result

        except Exception as e:
            logger.error(f"GPU加速回测失败: {e}")
            # 回退到CPU计算
            return self._cpu_optimized_backtest(data, **kwargs)

    def _cpu_optimized_backtest(self, data: pd.DataFrame, **kwargs) -> pd.DataFrame:
        """CPU优化回测"""
        try:
            # 提取数组数据
            prices = data['close'].values.astype(np.float64)
            signals = data['signal'].values.astype(np.float64)

            # 调用优化的核心函数
            cm = self._resolve_cost(kwargs)
            positions, capital, returns = self._ultra_fast_backtest_core(
                prices, signals,
                kwargs.get('initial_capital', 100000),
                kwargs.get('position_size', 1.0),
                *cm.as_njit_args()
            )

            # 构建结果
            result = data.copy()
            result['position'] = positions
            result['capital'] = capital
            result['returns'] = returns
            result['cumulative_returns'] = np.cumprod(1.0 + returns) - 1.0
            result.attrs['actual_backend'] = 'cpu'
            self._last_actual_backend = 'cpu'
            return result

        except Exception as e:
            logger.error(f"CPU优化回测失败: {e}")
            raise

    def _distributed_backtest(self, data: pd.DataFrame, **kwargs) -> pd.DataFrame:
        """分布式回测: time-series partitions would each reset cash/position
        (no state carry), so run serially; parallelism belongs to
        parameter sweeps, not bar slicing."""
        logger.warning("分布式分片回测会重置资金/持仓，已改串行CPU回测")
        _r = self._cpu_optimized_backtest(data, **kwargs)
        _r.attrs['actual_backend'] = 'cpu'
        _r.attrs['degraded'] = 'distributed_serial_cpu_fallback'
        self._last_actual_backend = 'cpu'
        return _r
        try:
            if self.dask_client is None:
                raise RuntimeError("Dask客户端未初始化")

            # 将数据转换为Dask DataFrame
            dask_data = dd.from_pandas(
                data, npartitions=self.config["max_workers"])

            # 定义分布式计算函数
            def distributed_backtest_partition(partition):
                return self._cpu_optimized_backtest(partition, **kwargs)

            # 执行分布式计算
            result_dask = dask_data.map_partitions(
                distributed_backtest_partition,
                meta=data
            )

            # 收集结果
            result = result_dask.compute()

            return result

        except Exception as e:
            logger.error(f"分布式回测失败: {e}")
            # 回退到CPU计算
            return self._cpu_optimized_backtest(data, **kwargs)

    @ray.remote
    def _ray_backtest_worker(self, data_chunk: pd.DataFrame, **kwargs) -> pd.DataFrame:
        """Ray分布式工作器"""
        return self._cpu_optimized_backtest(data_chunk, **kwargs)

    def _ray_distributed_backtest(self, data: pd.DataFrame, **kwargs) -> pd.DataFrame:
        """Ray分布式回测: same state-reset issue as dask partitions."""
        logger.warning("Ray分片回测会重置资金/持仓，已改串行CPU回测")
        _r = self._cpu_optimized_backtest(data, **kwargs)
        _r.attrs['actual_backend'] = 'cpu'
        _r.attrs['degraded'] = 'distributed_serial_cpu_fallback'
        self._last_actual_backend = 'cpu'
        return _r
        try:
            if not self.ray_initialized:
                raise RuntimeError("Ray未初始化")

            # 分割数据
            chunk_size = max(1, len(data) // max(1,self.config["max_workers"]))
            chunks = [data.iloc[i:i+chunk_size]
                      for i in range(0, len(data), chunk_size)]

            # 提交任务
            futures = [self._ray_backtest_worker.remote(
                self, chunk, **kwargs) for chunk in chunks]

            # 收集结果
            results = ray.get(futures)

            # 合并结果
            final_result = pd.concat([r for r in results if r is not None and len(r)], ignore_index=True) if any(r is not None and len(r) for r in results) else pd.DataFrame()

            return final_result

        except Exception as e:
            logger.error(f"Ray分布式回测失败: {e}")
            return self._cpu_optimized_backtest(data, **kwargs)

    def _memory_mapped_backtest(self, data: pd.DataFrame, **kwargs) -> pd.DataFrame:
        """内存映射回测（处理大数据集）"""
        from .resource_manager import managed_backtest_resources
        from core.services.unified_cache_provider import get_smart_cache, get_async_io_cache

        smart_cache = get_smart_cache()
        async_io_cache = get_async_io_cache()

        with managed_backtest_resources() as resource_manager:
            try:
                data_hash = self._data_cache_key(data)
                _kw = repr(sorted((k, repr(v)) for k, v in kwargs.items()))
                cache_key = f"backtest_data_{data_hash}_{hashlib.md5(_kw.encode(), usedforsecurity=False).hexdigest()}"

                cached_result = smart_cache.get(cache_key)
                if cached_result is not None:
                    # smart_cache adapter 契约不保证拷贝(底层现虽 deepcopy),
                    # 命中必须 deepcopy,调用方原地修改不得毒化缓存活引用
                    try:
                        _hit_copy = __import__('copy').deepcopy(cached_result)
                    except Exception:
                        logger.warning("缓存命中 deepcopy 失败,按未命中重算")
                        _hit_copy = None
                    if _hit_copy is not None:
                        logger.info("使用缓存的回测数据")
                        return _hit_copy

                import uuid as _uuid
                temp_file = Path(f"temp/backtest_data_{_uuid.uuid4().hex}.h5")
                temp_file.parent.mkdir(exist_ok=True)

                resource_manager.register_temp_file(temp_file)

                prices_data = data['close'].values.astype(np.float64)
                signals_data = data['signal'].values.astype(np.float64)

                future_write = async_io_cache.write_hdf5_async(temp_file, 'prices', prices_data)
                future_write.result()

                future_write = async_io_cache.write_hdf5_async(temp_file, 'signals', signals_data)
                future_write.result()

                prices = async_io_cache.read_hdf5_async(temp_file, 'prices')
                signals = async_io_cache.read_hdf5_async(temp_file, 'signals')

                # 执行回测
                cm = self._resolve_cost(kwargs)
                positions, capital, returns = self._ultra_fast_backtest_core(
                    prices, signals,
                    kwargs.get('initial_capital', 100000),
                    kwargs.get('position_size', 1.0),
                    *cm.as_njit_args()
                )

                # 构建结果（使用智能复制策略）
                from .resource_manager import global_data_manager
                result = global_data_manager.get_data_copy(data, copy_strategy='smart')
                result['position'] = positions
                result['capital'] = capital
                result['returns'] = returns
                result['cumulative_returns'] = np.cumprod(1.0 + returns) - 1.0

                # 缓存结果:存入 deepcopy,生产者事后原地修改不毒化缓存
                try:
                    smart_cache.put(cache_key,
                                    __import__('copy').deepcopy(result),
                                    ttl=3600)  # 缓存1小时
                except Exception:
                    logger.warning("缓存存入 deepcopy 失败,跳过缓存")

                return result

            except Exception as e:
                logger.error(f"内存映射回测失败: {e}")
                return self._cpu_optimized_backtest(data, **kwargs)

    def optimize_backtest(self, data: pd.DataFrame, **kwargs) -> Tuple[pd.DataFrame, PerformanceMetrics]:
        """
        优化回测执行

        Args:
            data: 回测数据
            **kwargs: 回测参数

        Returns:
            Tuple: (回测结果, 性能指标)
        """
        if getattr(self, '_disposed', False):
            raise RuntimeError('ultra optimizer已cleanup终态,拒绝复用复活')
        _known = {'initial_capital','position_size','cost_model','commission_pct',
                  'slippage_pct','min_commission','stamp_tax_pct','transfer_fee_pct',
                  'allow_short','lot_size','lot_step'}
        _unknown = sorted(set(kwargs) - _known)
        if _unknown:
            raise ValueError(f'ultra回测未知参数拒绝假应用: {_unknown}')
        from core.quant_rules import validate_backtest_params
        validate_backtest_params(kwargs.get('initial_capital', 100000.0),
                                 kwargs.get('position_size', 1.0), len(data))
        # 确保计算环境已初始化（延迟加载）
        self._ensure_compute_environment()

        start_time = time.time()
        start_memory = psutil.virtual_memory().used

        try:
            logger.info(
                f"开始超高性能回测 - 级别: {self.performance_level.value}, 后端: {self.compute_backend.value}")

            # 数据预处理
            processed_data = self._preprocess_data(data)

            # 选择最优计算方法(锁内快照后端,benchmark并发改后端不串扰)
            with self._backend_lock:
                _backend = self.compute_backend
                _actual = 'cpu'
                if _backend == ComputeBackend.GPU and self.gpu_available:
                    _actual = 'gpu'
                elif _backend == ComputeBackend.DISTRIBUTED and self.dask_client:
                    _actual = 'distributed'
                elif _backend == ComputeBackend.HYBRID:
                    if len(data) > 1000000 and self.gpu_available:
                        _actual = 'gpu'
                    elif len(data) > 500000 and self.dask_client:
                        _actual = 'distributed'
                    elif len(data) > 100000:
                        _actual = 'memory_mapped'
            self._last_actual_backend = _actual
            self._last_requested_backend = _backend.value
            if _backend == ComputeBackend.GPU and self.gpu_available:
                result = self._gpu_accelerated_backtest(
                    processed_data, **kwargs)
            elif _backend == ComputeBackend.DISTRIBUTED and self.dask_client:
                result = self._distributed_backtest(processed_data, **kwargs)
            elif _backend == ComputeBackend.HYBRID:
                # 根据数据大小选择最优方法
                if len(data) > 1000000 and self.gpu_available:
                    result = self._gpu_accelerated_backtest(
                        processed_data, **kwargs)
                elif len(data) > 500000 and self.dask_client:
                    result = self._distributed_backtest(
                        processed_data, **kwargs)
                elif len(data) > 100000:
                    result = self._memory_mapped_backtest(
                        processed_data, **kwargs)
                else:
                    result = self._cpu_optimized_backtest(
                        processed_data, **kwargs)
            else:
                result = self._cpu_optimized_backtest(processed_data, **kwargs)

            # 计算性能指标
            execution_time = time.time() - start_time
            end_memory = psutil.virtual_memory().used
            memory_usage = (end_memory - start_memory) / 1024 / 1024  # MB

            throughput = len(data) / \
                execution_time if execution_time > 0 else 0
            cache_hit_rate = self.cache_stats["hits"] / (self.cache_stats["hits"] + self.cache_stats["misses"]
                                                         ) if (self.cache_stats["hits"] + self.cache_stats["misses"]) > 0 else 0

            performance_metrics = PerformanceMetrics(
                execution_time=execution_time,
                throughput=throughput,
                memory_usage=memory_usage,
                cpu_utilization=psutil.cpu_percent(),
                cache_hit_rate=cache_hit_rate,
                parallel_efficiency=self._calculate_parallel_efficiency(
                    execution_time, len(data)),
                optimization_level=self.performance_level.value
            )

            logger.info(
                f"超高性能回测完成 - 耗时: {execution_time:.3f}秒, 吞吐量: {throughput:.0f}点/秒")
            # 无交易门披露必须随结果传播,消费方不得与统一引擎口径混比
            try:
                result.attrs['engine'] = 'ultra_benchmark_only'
                result.attrs['gates_applied'] = False
                result.attrs['comparable_to_gated'] = False
                result.attrs['disclosure'] = 'NO market-rule gates (price limits/suspension/volume/T+1); benchmark only'
                result.attrs['requested_backend'] = getattr(self, '_last_requested_backend', None)
                _actual_done = result.attrs.get('actual_backend') or getattr(self, '_last_actual_backend', 'cpu')
                result.attrs['actual_backend'] = _actual_done
                result.attrs['intended_backend'] = _actual
                # 输入降级披露随结果传播,不被后端披露覆盖
                for _k in ('degraded', 'partial', 'stale', 'dropped_rows',
                           'dropped_bad_rows', 'error', 'error_code'):
                    _v = (getattr(processed_data, 'attrs', {}) or {}).get(_k)
                    if _v:
                        result.attrs.setdefault(_k, _v)
                if result.attrs['actual_backend'] != _actual or \
                        result.attrs['requested_backend'] not in (None, result.attrs['actual_backend'], 'hybrid'):
                    _prev = result.attrs.get('degraded')
                    _reason = f"backend_fallback:{_actual}->{result.attrs['actual_backend']}"
                    result.attrs['degraded'] = (
                        f"{_prev};{_reason}" if _prev and _reason not in str(_prev)
                        else (_prev or _reason))
            except Exception:
                pass
            return result, performance_metrics

        except Exception as e:
            logger.error(f"超高性能回测失败: {e}")
            raise

    @staticmethod
    def _data_cache_key(data: pd.DataFrame) -> str:
        """Q28: cache identity = columns + dtypes + index + values.
        hash(values.tobytes()) alone collided across different
        columns/indexes (and hash() is process-randomised)."""
        h = hashlib.sha256()
        h.update(repr(list(data.columns)).encode())
        h.update(repr([str(d) for d in data.dtypes]).encode())
        h.update(pd.util.hash_pandas_object(
            data.index, index=False).values.tobytes())
        h.update(pd.util.hash_pandas_object(
            data, index=False).values.tobytes())
        # attrs 入键:同数据不同降级/来源披露不得命中干净缓存洗白
        import json as _json
        try:
            h.update(_json.dumps(getattr(data, 'attrs', {}) or {},
                                 sort_keys=True, default=str).encode())
        except Exception:
            h.update(repr(getattr(data, 'attrs', None)).encode())
        return h.hexdigest()

    @staticmethod
    def _parse_time_axis(values, name):
        """统一严格解析时间轴:numeric/str YYYYMMDD 按 %Y%m%d
        (裸 to_datetime 把 20240102 当纳秒变 1970),14 位
        YYYYMMDDHHMMSS;其余 to_datetime 严格 coerce 后查 NaT。"""
        import datetime as _dt
        _out = []
        for _v in values:
            if isinstance(_v, bool) or _v is None:
                raise ValueError(f'ultra backtest: {name} 非法日期 {_v!r}')
            if isinstance(_v, pd.Timestamp):
                if pd.isna(_v):
                    raise ValueError(f'ultra backtest: {name} NaT拒绝')
                _out.append(_v); continue
            if isinstance(_v, _dt.datetime):
                _out.append(pd.Timestamp(_v)); continue
            if isinstance(_v, _dt.date):
                _out.append(pd.Timestamp(_v)); continue
            if isinstance(_v, (int, float)) or type(_v).__module__.startswith('numpy'):
                _f = float(_v)
                if not np.isfinite(_f) or _f != int(_f):
                    raise ValueError(f'ultra backtest: {name} 非法numeric日期 {_v!r}')
                _s = str(int(_f))
                try:
                    if len(_s) == 8:
                        _out.append(pd.Timestamp(_dt.datetime.strptime(_s, '%Y%m%d')))
                    elif len(_s) == 14:
                        _out.append(pd.Timestamp(_dt.datetime.strptime(_s, '%Y%m%d%H%M%S')))
                    else:
                        raise ValueError(f'ultra backtest: {name} numeric日期须YYYYMMDD: {_v!r}')
                except ValueError:
                    raise ValueError(f'ultra backtest: {name} 非法日历日期 {_v!r}')
                continue
            _s = str(_v).strip()
            if not _s or _s.lower() in ('nan', 'none', 'nat', '<na>'):
                raise ValueError(f'ultra backtest: {name} 非法日期 {_v!r}')
            if _s.isdigit() and len(_s) in (8, 14):
                _out.append(UltraPerformanceOptimizer._parse_time_axis(
                    [int(_s)], name)[0]); continue
            _ts = pd.to_datetime(_s, errors='coerce')
            if pd.isna(_ts):
                raise ValueError(f'ultra backtest: {name} 不可解析日期 {_v!r}')
            _out.append(pd.Timestamp(_ts))
        try:
            return pd.DatetimeIndex(_out)
        except Exception as _e:
            raise ValueError(f'ultra backtest: {name} 时区混杂拒绝: {_e}') from _e

    @classmethod
    def _validate_time_axes(cls, df):
        """全部时间列与 DatetimeIndex 逐行互核:未来/冲突/重复/
        乱序拒绝,任一轴不得被另一轴掩盖。无时间轴保持既有契约。"""
        _axes = []
        for _tc in ('datetime', 'date', 'timestamp', 'time', 'trade_date'):
            if _tc in df.columns:
                _axes.append((_tc, cls._parse_time_axis(list(df[_tc]), _tc)))
        if isinstance(df.index, pd.DatetimeIndex):
            if df.index.isna().any():
                raise ValueError('ultra backtest: 时间索引含NaT拒绝')
            _axes.append(('index', df.index))
        elif not _axes:
            _iname = str(df.index.name or '').strip().lower()
            _raw = list(df.index)
            _looks = bool(_raw) and all(
                (isinstance(_v, (int, float)) and not isinstance(_v, bool)
                 and float(_v) == int(float(_v))
                 and len(str(int(float(_v)))) in (8, 14))
                or (isinstance(_v, str) and _v.strip().isdigit()
                    and len(_v.strip()) in (8, 14)) for _v in _raw)
            if _iname in ('datetime', 'date', 'timestamp', 'time', 'trade_date') or _looks:
                _axes.append(('index', cls._parse_time_axis(_raw, 'index')))
        for _name, _times in _axes:
            if _times.isna().any() or _times.duplicated().any() \
                    or not _times.is_monotonic_increasing:
                raise ValueError(f'ultra backtest: {_name} 时间须可解析/唯一/单调递增')
            if len(_times):
                _mx = _times.max()
                _now = pd.Timestamp.now(tz=_mx.tzinfo) if getattr(_mx, 'tzinfo', None) \
                    else pd.Timestamp.now()
                if (_times > _now + pd.Timedelta(hours=1)).any():
                    raise ValueError(f'ultra backtest: {_name} 未来bar拒绝')
        for _i in range(len(_axes)):
            for _j in range(_i + 1, len(_axes)):
                _a, _b = _axes[_i][1], _axes[_j][1]
                if (_a.tz is None) != (_b.tz is None):
                    raise ValueError(
                        f'ultra backtest: 时间轴冲突 {_axes[_i][0]} 与 {_axes[_j][0]} 时区不一致')
                _an = _a.tz_convert('UTC').tz_localize(None) if _a.tz is not None else _a
                _bn = _b.tz_convert('UTC').tz_localize(None) if _b.tz is not None else _b
                if (_an.normalize() != _bn.normalize()).any():
                    raise ValueError(
                        f'ultra backtest: 时间轴冲突 {_axes[_i][0]} 与 {_axes[_j][0]} 不一致')
                _a_day = bool((_an == _an.normalize()).all()) if len(_an) else True
                _b_day = bool((_bn == _bn.normalize()).all()) if len(_bn) else True
                if not _a_day and not _b_day and bool(
                        (np.abs((_an - _bn).total_seconds()) > 1).any()):
                    raise ValueError(
                        f'ultra backtest: 时间轴冲突 {_axes[_i][0]} 与 {_axes[_j][0]} 不一致')

    def _preprocess_data(self, data: pd.DataFrame) -> pd.DataFrame:
        """数据预处理"""
        try:
            # 检查缓存
            data_hash = self._data_cache_key(data)
            with self._cache_lock:
                if data_hash in self.cache:
                    self.cache_stats["hits"] += 1
                    self.cache.move_to_end(data_hash)
                    _hit = __import__('copy').deepcopy(self.cache[data_hash])
                    # 命中合并披露:当前输入 attrs 覆盖/补齐缓存 attrs,
                    # 降级披露不因命中丢失
                    try:
                        _merged = dict(getattr(_hit, 'attrs', {}) or {})
                        _merged.update(getattr(data, 'attrs', {}) or {})
                        _hit.attrs = _merged
                    except Exception:
                        pass
                    return _hit
                self.cache_stats["misses"] += 1

            # 数据清理和优化
            processed = data.copy()

            # 确保数据类型优化
            for col in ['close', 'signal']:
                if col in processed.columns:
                    if processed[col].dtype == bool or (processed[col].dtype == object
                            and processed[col].map(lambda v: isinstance(v,bool)).any()):
                        raise ValueError(f'ultra backtest: bool {col}拒绝')
                    processed[col] = pd.to_numeric(
                        processed[col], errors='coerce')  # 禁float32降精度

            # Q28: drop only bars missing the columns the engine
            # actually reads; dropna() over all columns deleted bars
            # for an unrelated NaN indicator column.
            # Ultra core has NO limit/suspension/T+1 gating: results are
            # NOT comparable with unified engine. Reject panels/NaN instead
            # of dropna time-compression.
            _id_bases=set(); _id_suffixes=set()
            for _c in ('symbol','code','stock_code','ts_code'):
                if _c in processed.columns and processed[_c].nunique(dropna=True)>1:
                    raise ValueError('ultra backtest: multi-symbol panel not supported')
                if _c in processed.columns:
                    for _v in processed[_c].dropna().unique():
                        _sv=str(_v).strip().upper()
                        if _sv:
                            _id_bases.add(_sv.split('.')[0])
                            if '.' in _sv: _id_suffixes.add(_sv.split('.',1)[1])
            if len(_id_bases)>1 or len(_id_suffixes)>1:
                raise ValueError('ultra backtest: identity columns conflict')
            if 'signal' in processed.columns:
                if processed['signal'].isna().any():
                    raise ValueError('ultra backtest: NaN signal (fault/warmup) must not fill 0 as hold')
                _sig=set(processed['signal'].unique())
                if not _sig.issubset({-1,0,1,-1.0,0.0,1.0}):
                    raise ValueError(f'ultra backtest: signal outside {{-1,0,1}}: {_sig}')
            if 'close' in processed.columns:
                import numpy as _np
                _cl = processed['close'].astype(float)
                if _cl.isna().any() or not _np.isfinite(_cl).all() or (_cl <= 0).any():
                    raise ValueError('ultra backtest: close须有限正数(NaN/Inf/零/负拒绝进无门控内核)')
            self._validate_time_axes(processed)
            for _c in ('symbol','code','stock_code','ts_code'):
                if _c in processed.columns and (processed[_c].isna().any() or (processed[_c].astype(str).str.strip()=='').any()):
                    raise ValueError('ultra backtest: 身份列含空行拒绝进无门控内核')

            # 缓存结果:条数上限之外加字节预算(单帧可达GB级,条数上限
            # 挡不住OOM),超限LRU驱逐,单条超预算不缓存
            with self._cache_lock:
                try:
                    _nbytes = int(processed.memory_usage(deep=True).sum())
                except Exception:
                    _nbytes = 0
                _budget = int(self.config.get("cache_max_bytes", 512 * 1024 * 1024))
                if 0 < _nbytes <= _budget:
                    if data_hash in self.cache:
                        self._cache_bytes -= int(self.cache[data_hash].memory_usage(deep=True).sum())
                    self.cache[data_hash] = __import__('copy').deepcopy(processed)
                    self.cache.move_to_end(data_hash)
                    self._cache_bytes += _nbytes
                    while self.cache and (len(self.cache) > self.config["cache_size"]
                                           or self._cache_bytes > _budget):
                        _k, _v = self.cache.popitem(last=False)
                        try:
                            self._cache_bytes -= int(_v.memory_usage(deep=True).sum())
                        except Exception:
                            pass
                    if self._cache_bytes < 0:
                        self._cache_bytes = 0

            return processed

        except ValueError:
            # R3: 校验类错误 (多票panel/NaN close/非法信号) 必须向上抛,
            # 吞回原数据等于 R2 门控修复无效、坏数据直达无门控核。
            raise
        except Exception as e:
            logger.error(f"数据预处理失败: {e}")
            raise



    def _calculate_parallel_efficiency(self, execution_time: float, data_size: int):
        """无实测单线程基线:未评估返None,不以假设10000点/秒编造效率。"""
        return None

    def benchmark_performance(self, data_sizes: List[int] = None) -> Dict[str, Any]:
        """性能基准测试"""
        try:
            if getattr(self,'_disposed',False):
                return {'error':'optimizer_disposed','assessed':False}
            if data_sizes is None:
                data_sizes = [1000, 10000, 100000, 1000000]
            try: data_sizes=list(data_sizes)
            except Exception: return {'error':'invalid_data_sizes','assessed':False}
            if not data_sizes or len(data_sizes)>16:
                return {'error':'empty_or_too_many_data_sizes','assessed':False}
            if any(isinstance(s,bool) or not isinstance(s,int) or s<=0 or s>2000000 for s in data_sizes):
                return {'error':'invalid_data_sizes_cap_2000000','assessed':False}

            benchmark_results = {}

            for size in data_sizes:
                # 生成测试数据
                test_data = pd.DataFrame({
                    'close': np.exp(np.random.randn(size).cumsum() * 0.01) * 100,  # 正价,随机游走可变负触发校验
                    'signal': np.random.choice([-1, 0, 1], size)
                })

                # 测试不同后端
                for backend in ComputeBackend:
                    if backend == ComputeBackend.GPU and not self.gpu_available:
                        continue
                    if backend == ComputeBackend.DISTRIBUTED and not self.dask_client:
                        continue

                    # 锁内改后端+预热+计时:并发optimize不跑错后端,首跑预热不冒充后端差距
                    with self._backend_lock:
                        original_backend = self.compute_backend
                        self.compute_backend = backend
                        try:
                            self.optimize_backtest(test_data.iloc[:min(size, 200)].copy())
                            start_time = time.time()
                            result, metrics = self.optimize_backtest(test_data)
                            benchmark_results[f"{backend.value}_{size}"] = {
                                "execution_time": metrics.execution_time,
                                "throughput": metrics.throughput,
                                "memory_usage": metrics.memory_usage,
                                "parallel_efficiency": metrics.parallel_efficiency,
                                "actual_backend": result.attrs.get('actual_backend'),
                                "degraded": result.attrs.get('degraded'),
                            }
                        except Exception as e:
                            benchmark_results[f"{backend.value}_{size}"] = {
                                "error": str(e)}
                        finally:
                            self.compute_backend = original_backend

            logger.info("性能基准测试完成")
            return benchmark_results

        except Exception as e:
            logger.error(f"性能基准测试失败: {e}")
            return {'error': str(e), 'assessed': False}

    def cleanup(self):
        """清理资源(终态:cleanup后拒绝复用);逐项隔离,失败项可重试,返回bool回执"""
        if getattr(self, '_disposed', False) and not getattr(self, '_cleanup_pending', None):
            return True
        self._disposed = True
        _pending = set(getattr(self, '_cleanup_pending', None) or
                       {'dask', 'ray', 'cache'})
        _failed = set()
        if 'dask' in _pending:
            try:
                dask_client = getattr(self, 'dask_client', None)
                if dask_client:
                    dask_client.close()
                self.dask_client = None
            except Exception as e:
                logger.error(f"Dask清理失败可重试: {e}"); _failed.add('dask')
        if 'ray' in _pending:
            try:
                if getattr(self, 'ray_initialized', False):
                    ray.shutdown()
                    self.ray_initialized = False
            except Exception as e:
                logger.error(f"Ray清理失败可重试: {e}"); _failed.add('ray')
        if 'cache' in _pending:
            try:
                cache_lock = getattr(self, '_cache_lock', None)
                cache = getattr(self, 'cache', None)
                if cache_lock is not None and cache is not None:
                    with cache_lock:
                        cache.clear()
                        self._cache_bytes = 0
            except Exception as e:
                logger.error(f"缓存清理失败可重试: {e}"); _failed.add('cache')
        self._cleanup_pending = _failed
        gc.collect()
        if _failed:
            logger.error(f"资源清理部分失败待重试: {sorted(_failed)}")
            return False
        logger.info("资源清理完成")
        return True

    def __del__(self):
        """析构函数"""
        try:
            self.cleanup()
        except Exception as e:
            logger.error(f"析构函数清理失败: {e}")

    def __enter__(self):
        if getattr(self,'_disposed',False):
            raise RuntimeError('optimizer已cleanup拒绝复活')
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """上下文管理器出口"""
        self.cleanup()

# 便捷函数


def create_ultra_optimizer(
        performance_level: PerformanceLevel = PerformanceLevel.ULTRA,
        compute_backend: ComputeBackend = ComputeBackend.HYBRID) -> UltraPerformanceOptimizer:
    """创建超高性能优化器"""
    return UltraPerformanceOptimizer(performance_level, compute_backend)


def run_ultra_fast_backtest(
    data: pd.DataFrame,
    performance_level: PerformanceLevel = PerformanceLevel.ULTRA,
    **kwargs
) -> Tuple[pd.DataFrame, PerformanceMetrics]:
    """运行超高速回测（无涨跌停/停牌/T+1门控，与统一引擎不可比；回测不可直接用于资金决策）"""
    optimizer = create_ultra_optimizer(performance_level)
    try:
        return optimizer.optimize_backtest(data, **kwargs)
    finally:
        optimizer.cleanup()


def benchmark_all_backends(
        data: pd.DataFrame) -> Dict[str, Any]:
    """基准测试所有后端"""
    optimizer = create_ultra_optimizer(
        PerformanceLevel.EXTREME, ComputeBackend.HYBRID)
    try:
        return optimizer.benchmark_performance([len(data)])
    finally:
        optimizer.cleanup()
