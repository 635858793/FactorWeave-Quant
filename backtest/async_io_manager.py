"""
异步I/O与智能缓存模块
======================

架构设计
--------
本模块提供两个独立的缓存系统，采用分层架构设计：

Layer 1: AsyncIOManager (文件I/O层)
    职责：加速磁盘文件读取操作
    数据：HDF5数据集、Zarr数组、二进制文件
    统计：命中率、响应时间、I/O操作数

Layer 2: SmartDataCache (业务数据层)
    职责：管理业务计算结果的内存缓存
    数据：回测结果DataFrame、策略信号
    统计：内存占用、缓存项数量

调用链示例
----------
回测场景下的协作流程：

1. 加载数据阶段
   AsyncIOManager.read_hdf5_async()
   → 检查内部缓存
   → 命中则直接返回
   → 未命中则从磁盘读取并缓存

2. 计算阶段
   执行回测计算逻辑

3. 结果缓存阶段  
   SmartDataCache.put(cache_key, result, ttl=3600)
   → 计算内存占用
   → 检查是否需要淘汰旧数据
   → 存入缓存并设置过期时间

4. 后续访问
   SmartDataCache.get(cache_key)
   → 检查是否过期
   → 返回缓存结果或None

监控集成
--------
数据质量监控面板(data_quality_monitor_tab.py)从两个系统收集数据：

- AsyncIOManager.get_cache_stats()
  → 收集：命中率、I/O操作数、响应时间
  → 用途：监控文件I/O性能

- SmartDataCache.get_stats()
  → 收集：内存占用、缓存项数量
  → 用途：监控内存使用状况

注意事项
--------
1. 两个缓存系统独立运作，不共享数据
2. AsyncIOManager基于缓存项数量管理(LRU)
3. SmartDataCache基于实际内存占用管理
4. 清理时需分别调用clear_cache方法
"""

from loguru import logger

import asyncio
try:
    import aiofiles
    AIOFILES_AVAILABLE = True
except ImportError:
    AIOFILES_AVAILABLE = False

import h5py

try:
    import zarr
    ZARR_AVAILABLE = True
except ImportError:
    ZARR_AVAILABLE = False
import numpy as np
import pandas as pd
from pathlib import Path
from typing import Dict, List, Optional, Any, Union, Tuple
from datetime import datetime, timedelta
import hashlib
import pickle
import threading
import queue
from concurrent.futures import ThreadPoolExecutor, as_completed
import weakref
import time

class AsyncIOManager:
    """异步I/O管理器"""

    # 条数硬上限与 SmartDataCache 的 10000 对齐:cache_size 无上限
    # 时零/小字节条目可绕字节预算无限堆条目(键/元数据本身占内存)
    _MAX_CACHE_SIZE = 10000
    # 每条最小记账:零字节值也占键+字典+元数据,按 64B 记账防
    # 零字节条目绕字节预算
    _MIN_ENTRY_BYTES = 64

    def __init__(self, max_workers: int = 4, cache_size: int = 1000):
        if isinstance(cache_size,bool) or not isinstance(cache_size,int) or cache_size <= 0 \
                or cache_size > self._MAX_CACHE_SIZE:
            raise ValueError(
                f"cache_size须1-{self._MAX_CACHE_SIZE}整数: {cache_size!r}")
        if isinstance(max_workers,bool) or not isinstance(max_workers,int) or not (1 <= max_workers <= 64):
            raise ValueError(f"max_workers须1-64整数: {max_workers!r}")
        self._disposed = False
        self.max_workers = max_workers
        self.cache_size = cache_size
        self.executor = ThreadPoolExecutor(max_workers=max_workers)

        # 缓存系统
        self.cache = {}
        self.cache_access_times = {}
        self._cache_stored_at = {}
        self._cache_ttl_seconds = 3600
        self.cache_lock = threading.Lock()
        self._cache_bytes = 0
        self._cache_entry_bytes = {}
        self._cache_max_bytes = 256 * 1024 * 1024
        self._hdf5_locks = {}
        self._hdf5_locks_guard = threading.Lock()

        # 异步队列
        self.io_queue = asyncio.Queue()
        self.result_cache = {}

        # 统计信息
        self.stats = {
            'cache_hits': 0,
            'cache_misses': 0,
            'io_operations': 0,
            'async_operations': 0
        }

        # 响应时间跟踪
        self.response_times = []
        self.max_response_times = 100  # 保留最近100次响应时间

    async def read_file_async(self, file_path: Union[str, Path],
                              cache_key: Optional[str] = None) -> bytes:
        """异步读取文件"""
        file_path = Path(file_path)

        if getattr(self,'_disposed',False):
            raise RuntimeError("AsyncIOManager已cleanup拒绝复活")
        # 显式键也绑文件身份,防跨文件串号
        _explicit_key = cache_key
        _st0=file_path.stat()
        if _st0.st_size > self._cache_max_bytes:
            raise ValueError(f"文件过大拒绝整读: {_st0.st_size} > {self._cache_max_bytes}")
        _identity_before = self._file_identity(file_path)
        cache_key = self._generate_cache_key(f"{cache_key or ''}:{_identity_before}")

        # 检查缓存
        cached_data = self._get_from_cache(cache_key)
        if cached_data is not None:
            self.stats['cache_hits'] += 1
            return cached_data

        self.stats['cache_misses'] += 1
        self.stats['async_operations'] += 1

        try:
            _st = file_path.stat()
            if _st.st_size > self._cache_max_bytes:
                raise ValueError(f"文件过大拒绝整读: {_st.st_size} > {self._cache_max_bytes}")
            if AIOFILES_AVAILABLE:
                async with aiofiles.open(file_path, 'rb') as f:
                    data = await f.read(self._cache_max_bytes + 1)
            else:
                with open(file_path, 'rb') as f:
                    data = f.read(self._cache_max_bytes + 1)
            if len(data) > self._cache_max_bytes:
                raise ValueError("文件读取超上限拒绝")
            # 读后复核身份:期间变化则不入旧键缓存(防TOCTOU毒化)
            if self._file_identity(file_path) == _identity_before:
                self._put_to_cache(cache_key, data)
            return data

        except Exception as e:
            logger.error(f"异步读取文件失败 {file_path}: {e}")
            raise

    async def write_file_async(self, file_path: Union[str, Path],
                               data: bytes, cache_key: Optional[str] = None):
        """异步写入文件"""
        if getattr(self,'_disposed',False):
            raise RuntimeError("AsyncIOManager已cleanup拒绝复活")
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("write_file_async data须bytes")
        if len(data) > self._cache_max_bytes:
            raise ValueError(f"写入数据过大拒绝: {len(data)} > {self._cache_max_bytes}")
        file_path = Path(file_path)
        file_path.parent.mkdir(parents=True, exist_ok=True)
        self.stats['async_operations'] += 1
        import uuid as _uuid
        _tmp = file_path.with_name(f"{file_path.name}.{_uuid.uuid4().hex}.tmp")
        try:
            if AIOFILES_AVAILABLE:
                async with aiofiles.open(_tmp, 'wb') as f:
                    await f.write(data)
            else:
                with open(_tmp, 'wb') as f:
                    f.write(data)
            import os as _os
            _lk=str(file_path.resolve())
            with self._hdf5_locks_guard:
                if len(self._hdf5_locks)>=4096 and _lk not in self._hdf5_locks:
                    for _k,_l in list(self._hdf5_locks.items()):
                        if not _l.locked(): del self._hdf5_locks[_k]; break
                    else: raise RuntimeError('文件锁表满且全被持有')
                _flock=self._hdf5_locks.setdefault(_lk,threading.Lock())
            with _flock:
                _os.replace(_tmp, file_path)
                self._put_to_cache(self._generate_cache_key(f"{cache_key or ''}:{self._file_identity(file_path)}"), data)

        except Exception as e:
            try:
                _tmp.unlink(missing_ok=True)
            except Exception:
                pass
            logger.error(f"异步写入文件失败 {file_path}: {e}")
            raise

    def read_hdf5_async(self, file_path: Union[str, Path],
                        dataset_name: str) -> np.ndarray:
        """异步读取HDF5文件"""
        if getattr(self,'_disposed',False): raise RuntimeError('AsyncIOManager已cleanup拒绝终态复活')
        # 先读dataset元数据查预算,超预算在全量哈希前拒绝(哈希不先于大小检查)
        with h5py.File(file_path, 'r') as _f:
            _ds0 = _f[dataset_name]
            _nb0 = int(_ds0.size) * int(_ds0.dtype.itemsize)
            try:
                _vlen0 = h5py.check_vlen_dtype(_ds0.dtype) is not None
            except Exception:
                _vlen0 = _ds0.dtype.kind == 'O'
            if _vlen0 or _ds0.dtype.kind == 'O':
                _nb0 = max(_nb0, Path(file_path).stat().st_size)
            if _nb0 > self._cache_max_bytes:
                raise ValueError(f'HDF5数据集{_nb0}字节超预算{self._cache_max_bytes}拒绝物化')
        _identity_before = self._file_identity(file_path)
        cache_key = self._generate_cache_key(f"{_identity_before}:{dataset_name}")

        # 检查缓存
        cached_data = self._get_from_cache(cache_key)
        if cached_data is not None:
            self.stats['cache_hits'] += 1
            return cached_data

        self.stats['cache_misses'] += 1

        def _read_hdf5():
            try:
                with h5py.File(file_path, 'r') as f:
                    _ds = f[dataset_name]
                    _nbytes = int(_ds.size) * int(_ds.dtype.itemsize)
                    # 变长/object dtype的itemsize是指针大小,内容可大数量级:
                    # 按文件大小保守估算,超预算拒绝物化
                    try:
                        _is_vlen = h5py.check_vlen_dtype(_ds.dtype) is not None
                    except Exception:
                        _is_vlen = _ds.dtype.kind == 'O'
                    if _is_vlen or _ds.dtype.kind == 'O':
                        _nbytes = max(_nbytes, Path(file_path).stat().st_size)
                    if _nbytes > self._cache_max_bytes:
                        raise ValueError(f'HDF5数据集{_nbytes}字节超预算{self._cache_max_bytes}拒绝物化')
                    data = _ds[:]
                return data
            except Exception as e:
                logger.error(f"读取HDF5文件失败 {file_path}:{dataset_name}: {e}")
                raise

        future = self.executor.submit(_read_hdf5)
        data = future.result()
        if self._file_identity(file_path) == _identity_before:
            self._put_to_cache(cache_key, data)
        return data

    def write_hdf5_async(self, file_path: Union[str, Path],
                         dataset_name: str, data: np.ndarray):
        """异步写入HDF5文件"""
        if getattr(self,'_disposed',False): raise RuntimeError('AsyncIOManager已cleanup拒绝终态复活')
        file_path = Path(file_path)
        file_path.parent.mkdir(parents=True, exist_ok=True)

        # 写前预算门:先算字节再deepcopy,大数组不先物化(OOM面)
        if self._entry_bytes(data, limit=self._cache_max_bytes) > self._cache_max_bytes:
            raise ValueError(f'HDF5写入数据超预算{self._cache_max_bytes}拒绝')
        import copy as _copy
        _data_snapshot = _copy.deepcopy(data)  # 调用方后续改data不写新值
        _lk=str(file_path.resolve())
        with self._hdf5_locks_guard:
            if len(self._hdf5_locks)>=4096 and _lk not in self._hdf5_locks:
                for _k,_l in list(self._hdf5_locks.items()):
                    if not _l.locked(): del self._hdf5_locks[_k]; break
                else: raise RuntimeError('文件锁表满且全被持有')
            _flock = self._hdf5_locks.setdefault(_lk, threading.Lock())
        def _write_hdf5():
            try:
                with _flock, h5py.File(file_path, 'a') as f:
                    if dataset_name in f:
                        del f[dataset_name]
                    f.create_dataset(dataset_name, data=_data_snapshot, compression='gzip')
            except Exception as e:
                logger.error(f"写入HDF5文件失败 {file_path}:{dataset_name}: {e}")
                raise

        future = self.executor.submit(_write_hdf5)

        # 写成功后才入缓存,失败不毒化;键含写后文件身份
        def _cache_on_success(fut, _fp=file_path, _ds=dataset_name, _data=_data_snapshot):
            if fut.exception() is None:
                self._put_to_cache(
                    self._generate_cache_key(f"{self._file_identity(_fp)}:{_ds}"), _data)
        future.add_done_callback(_cache_on_success)

        return future

    def read_zarr_async(self, file_path: Union[str, Path]):
        """异步读取Zarr文件"""
        if getattr(self,'_disposed',False): raise RuntimeError('AsyncIOManager已cleanup拒绝终态复活')
        if not ZARR_AVAILABLE:
            raise ImportError("zarr 库未安装，无法使用 Zarr 功能")

        # 先查store总大小预算,超限在全量哈希前拒绝;惰性数组物化面以store大小封顶
        _zp = Path(file_path)
        _ztotal = sum(_f.stat().st_size for _f in _zp.rglob('*') if _f.is_file()) if _zp.is_dir() else _zp.stat().st_size
        if _ztotal > self._cache_max_bytes:
            raise ValueError(f'Zarr store {_ztotal}字节超预算{self._cache_max_bytes}拒绝')
        _identity_before = self._file_identity(file_path)
        cache_key = self._generate_cache_key(f"zarr:{_identity_before}")

        # 检查缓存
        cached_data = self._get_from_cache(cache_key)
        if cached_data is not None:
            self.stats['cache_hits'] += 1
            return cached_data

        self.stats['cache_misses'] += 1

        def _read_zarr():
            try:
                import zarr
                return zarr.open(file_path, mode='r')
            except Exception as e:
                logger.error(f"读取Zarr文件失败 {file_path}: {e}")
                raise

        future = self.executor.submit(_read_zarr)
        data = future.result()

        if self._file_identity(file_path) == _identity_before:
            self._put_to_cache(cache_key, data)
        return data

    def batch_read_files(self, file_paths: List[Union[str, Path]]) -> Dict[str, bytes]:
        """批量读取文件"""
        if getattr(self,'_disposed',False): raise RuntimeError('AsyncIOManager已cleanup拒绝终态复活')
        if isinstance(file_paths, (str, bytes)) or not isinstance(file_paths, (list, tuple)):
            raise TypeError('batch_read_files须路径列表,字符串不逐字拆')
        _paths = list(dict.fromkeys(str(x) for x in file_paths))
        if len(_paths) > 100:
            raise ValueError(f"批量读取文件数超上限100: {len(_paths)}")
        _total = 0
        for _pp in _paths:
            try: _total += Path(_pp).stat().st_size
            except OSError: pass
        if _total > self._cache_max_bytes:
            raise ValueError(f"批量读取总字节超上限: {_total}")
        results = {}
        futures = {}

        for file_path in _paths:
            file_path = Path(file_path)
            _identity = self._file_identity(file_path)
            cache_key = self._generate_cache_key(f":{_identity}")

            # 检查缓存
            cached_data = self._get_from_cache(cache_key)
            if cached_data is not None:
                results[str(file_path)] = cached_data
                self.stats['cache_hits'] += 1
            else:
                # 提交异步任务
                future = self.executor.submit(self._read_file_sync, file_path)
                futures[str(file_path)] = (future, cache_key, _identity)
                self.stats['cache_misses'] += 1

        # 等待所有异步任务完成
        _actual_total = sum(len(v) for v in results.values() if isinstance(v,(bytes,bytearray)))
        for file_path, (future, cache_key, _identity) in futures.items():
            try:
                data = future.result()
                _actual_total += len(data) if isinstance(data,(bytes,bytearray)) else 0
                if _actual_total > self._cache_max_bytes:
                    raise ValueError(f"批量读取实际总字节超上限: {_actual_total}")
                results[file_path] = data
                if self._file_identity(file_path) == _identity:
                    self._put_to_cache(cache_key, data)
            except Exception as e:
                logger.error(f"批量读取文件失败 {file_path}: {e}")
                raise RuntimeError(f"批量读取失败 {file_path}: {e}") from e
        return results

    def _read_file_sync(self, file_path: Path) -> bytes:
        """同步读取文件（用于线程池）"""
        try:
            if Path(file_path).stat().st_size > self._cache_max_bytes:
                raise ValueError("文件过大拒绝整读")
            with open(file_path, 'rb') as f:
                _d = f.read(self._cache_max_bytes + 1)
            if len(_d) > self._cache_max_bytes:
                raise ValueError("文件读取超上限拒绝")
            return _d
        except Exception as e:
            logger.error(f"同步读取文件失败 {file_path}: {e}")
            raise

    @staticmethod
    def _file_identity(file_path) -> str:
        try:
            _p=Path(file_path); st=_p.stat()
            _h=hashlib.sha256()
            if _p.is_dir():
                # Zarr store是目录:清单相对路径+size+mtime+全量内容哈希汇总
                _n=0
                for _f in sorted(_p.rglob('*')):
                    if _f.is_file():
                        _st=_f.stat(); _n+=1
                        _h.update(repr((str(_f.relative_to(_p)),_st.st_size,_st.st_mtime_ns)).encode())
                        with open(_f,'rb') as _fh:  # 全量流式哈希,中段变更键必变
                            for _chunk in iter(lambda: _fh.read(1048576), b''):
                                _h.update(_chunk)
                return f"{file_path}:dir:{_n}:{_h.hexdigest()}"
            with open(_p,'rb') as _f:  # 全量流式哈希,中段变更键必变
                for _chunk in iter(lambda: _f.read(1048576), b''):
                    _h.update(_chunk)
            return f"{file_path}:{st.st_ino}:{st.st_mtime_ns}:{st.st_size}:{_h.hexdigest()}"
        except OSError:
            return f"{file_path}:missing"

    def _generate_cache_key(self, identifier: str) -> str:
        """生成缓存键"""
        return hashlib.md5(identifier.encode(), usedforsecurity=False).hexdigest()

    def _get_from_cache(self, key: str) -> Optional[Any]:
        """从缓存获取数据"""
        start_time = time.time()
        with self.cache_lock:
            if key in self.cache:
                from core.cache_freshness import is_fresh_ts
                if not is_fresh_ts(self._cache_stored_at.get(key, 0), self._cache_ttl_seconds):
                    del self.cache[key]; self.cache_access_times.pop(key, None); self._cache_stored_at.pop(key, None); self._cache_bytes -= self._cache_entry_bytes.pop(key, 0)
                    return None
                self.stats['io_operations'] += 1
                self.cache_access_times[key] = time.time()
                import copy as _copy
                result = _copy.deepcopy(self.cache[key])
            else:
                result = None
        
        # 计算响应时间（仅命中时计算）
        if result is not None:
            response_time = (time.time() - start_time) * 1000  # 转换为毫秒
            self.response_times.append(response_time)
            if len(self.response_times) > self.max_response_times:
                self.response_times.pop(0)
        
        return result

    @staticmethod
    def _entry_bytes(data, limit=None) -> int:
        """缓存记账字节数;pickle 流式计数,超 limit 即停(返回 limit+1)。

        不再全量 pickle.dumps 后才判预算——大对象记账本身先 OOM。
        计数 writer 只累计不保存,内存 O(单次 write 块)。
        不可 pickle 时返回超预算哨兵,不以 getsizeof 低估冒充记账。
        """
        if isinstance(data, (bytes, bytearray)):
            return max(len(data), AsyncIOManager._MIN_ENTRY_BYTES)
        _nb = getattr(data, 'nbytes', None)
        _dt = getattr(data, 'dtype', None)
        if isinstance(_nb, int) and not isinstance(_nb, bool) and _nb >= 0 \
                and getattr(_dt, 'kind', None) != 'O':
            return max(_nb, AsyncIOManager._MIN_ENTRY_BYTES)
        # object dtype nbytes只算指针,走pickle真实记账(流式)
        import pickle as _pk

        class _OverBudget(Exception):
            pass

        class _CountingWriter:
            def __init__(self, cap):
                self.total = 0
                self.cap = cap

            def write(self, chunk):
                self.total += len(chunk)
                if self.cap is not None and self.total > self.cap:
                    raise _OverBudget()
                return len(chunk)

            def writelines(self, lines):
                for _line in lines:
                    self.write(_line)

        _writer = _CountingWriter(limit)
        try:
            _pk.Pickler(_writer, protocol=4).dump(data)
        except _OverBudget:
            return (limit + 1) if isinstance(limit, int) else _writer.total
        except Exception:
            return (limit + 1) if isinstance(limit, int) else 1 << 62
        return max(_writer.total, AsyncIOManager._MIN_ENTRY_BYTES)

    def _put_to_cache(self, key: str, data: Any):
        """存入缓存:条数+字节双上限,单条超预算不入缓存"""
        if getattr(self,'_disposed',False): return
        _size = self._entry_bytes(data, limit=self._cache_max_bytes)
        if _size > self._cache_max_bytes:
            return
        import copy as _copy
        try:
            _copied = _copy.deepcopy(data)  # 深拷贝成功才入缓存,失败不动旧条目
        except Exception:
            return
        with self.cache_lock:
            if key in self.cache:
                self._cache_bytes -= self._cache_entry_bytes.pop(key, 0)
                del self.cache[key]
            while self.cache and (len(self.cache) >= self.cache_size
                                  or self._cache_bytes + _size > self._cache_max_bytes):
                oldest_key = min(self.cache_access_times,
                                 key=self.cache_access_times.get)
                self._cache_bytes -= self._cache_entry_bytes.pop(oldest_key, 0)
                del self.cache[oldest_key]
                del self.cache_access_times[oldest_key]
                self._cache_stored_at.pop(oldest_key, None)
            self.cache[key] = _copied
            self._cache_entry_bytes[key] = _size
            self._cache_bytes += _size
            self.cache_access_times[key] = time.time()
            self._cache_stored_at[key] = time.time()
            self.stats['io_operations'] += 1

    def clear_cache(self):
        """清理缓存"""
        with self.cache_lock:
            self.cache.clear()
            self.cache_access_times.clear()
            self._cache_stored_at.clear()
            self._cache_entry_bytes.clear(); self._cache_bytes = 0
            self.stats['io_operations'] = 0

    def get_cache_stats(self) -> Dict[str, Any]:
        """获取缓存统计信息"""
        with self.cache_lock:
            hit_rate = None
            total_requests = self.stats['cache_hits'] + self.stats['cache_misses']
            if total_requests > 0:
                hit_rate = self.stats['cache_hits'] / total_requests

            # 计算响应时间统计
            avg_response_time = None
            max_response_time = None
            if self.response_times:
                avg_response_time = np.mean(self.response_times)
                max_response_time = max(self.response_times)

            return {
                'cache_size': len(self.cache),
                'max_cache_size': self.cache_size,
                'hit_rate': hit_rate,
                'total_hits': self.stats['cache_hits'],
                'total_misses': self.stats['cache_misses'],
                'io_operations': self.stats['io_operations'],
                'async_operations': self.stats['async_operations'],
                'avg_response_time': avg_response_time,
                'max_response_time': max_response_time,
                'response_time_samples': len(self.response_times)
            }

    def cleanup(self):
        """清理资源,返回是否真清理"""
        self._disposed = True
        try:
            self.executor.shutdown(wait=True)
            self.clear_cache()
            logger.info("异步I/O管理器资源清理完成")
            self.last_cleanup_error=None; return True
        except Exception as e:
            self.last_cleanup_error=str(e)
            try: self.clear_cache()
            except Exception: pass
            logger.error(f"异步I/O管理器清理失败: {e}")
            return False

    def __enter__(self):
        if getattr(self,'_disposed',False): raise RuntimeError('AsyncIOManager已cleanup拒绝复用')
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """上下文管理器出口"""
        self.cleanup()

class SmartDataCache:
    """智能数据缓存"""

    def __init__(self, max_memory_mb: int = 1000):
        import math
        if isinstance(max_memory_mb,bool) or not isinstance(max_memory_mb,(int,float)) or not math.isfinite(max_memory_mb) or max_memory_mb<=0:
            raise ValueError('max_memory_mb须有限正数')
        if max_memory_mb > 1024*1024:
            raise ValueError('max_memory_mb超1TiB上限拒绝溢出Inf预算')
        self.max_memory_bytes = max_memory_mb * 1024 * 1024
        self.cache = {}
        self.cache_info = {}  # 存储大小、访问时间等信息
        self.current_memory_usage = 0
        self.lock = threading.Lock()

    @staticmethod
    def _key_valid(key) -> bool:
        """键校验(iter216):NaN/非有限 float 键写入后永不可读
        (NaN!=NaN)拒绝;空/纯空白字符串键拒绝;tuple/frozenset
        元素递归同口径。"""
        import math as _m_key, numbers as _num_key
        if isinstance(key, bool) or isinstance(key, int):
            return True
        from decimal import Decimal as _Dec_key
        if isinstance(key, _Dec_key):
            # Decimal 非 Real 子类:NaN/Infinity 键同样永不可读
            return key.is_finite()
        if isinstance(key, _num_key.Real):
            return _m_key.isfinite(float(key))
        if isinstance(key, str):
            return bool(key.strip())
        if isinstance(key, (tuple, frozenset)):
            return all(SmartDataCache._key_valid(_k) for _k in key)
        return True

    def put(self, key: str, data: Any, ttl: Optional[int] = None):
        """存入缓存"""
        if not self._key_valid(key):
            return False  # NaN/非有限/空串键拒绝,不写不可读条目
        try:
            hash(key)
        except Exception:
            return False  # 不可哈希key拒绝,不崩调用方
        key = (type(key).__name__, key)  # 1/True/'1'不碰撞串号
        with self.lock:
            if ttl is not None and (isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or ttl != ttl or ttl in (float('inf'), float('-inf')) or ttl < 0 or ttl > 7*86400):
                return False
            data_size = self._calculate_size(data, limit=int(self.max_memory_bytes))
            if data_size < 0 or data_size > self.max_memory_bytes:
                return False
            import copy as _copy
            try:
                _copied = _copy.deepcopy(data)  # 先拷贝成功才动旧条目,失败不丢旧值
            except Exception:
                return False
            # deepcopy 后重估字节预算(iter223):__deepcopy__/
            # __reduce__ 不对称对象拷贝后膨胀(10MB入1MB缓存
            # 记账≈0)不得绕预算;超限返False不动旧条目,
            # 记账取原/副本较大者
            _copied_size = self._calculate_size(
                _copied, limit=int(self.max_memory_bytes))
            if _copied_size < 0 or _copied_size > self.max_memory_bytes:
                return False
            data_size = max(data_size, _copied_size)
            if key in self.cache_info:  # 校验全过后才扣旧账
                self.current_memory_usage -= self.cache_info[key]['size']
                del self.cache[key]; del self.cache_info[key]
            while (self.current_memory_usage + data_size > self.max_memory_bytes
                   and len(self.cache) > 0):
                self._evict_lru()
            while len(self.cache) >= 10000:  # 条数上限防小条目绕字节预算
                self._evict_lru()
            expire_time = None
            if ttl is not None:
                expire_time = time.time() + ttl  # ttl=0立即过期,不得变永生

            # 复用探活副本单次拷贝:第二次deepcopy失败曾在删旧条目后
            # 抛错毁旧值,此处绝不再拷贝
            self.cache[key] = _copied
            self.cache_info[key] = {
                'size': data_size,
                'access_time': time.time(),
                'expire_time': expire_time,
                'access_count': 1
            }
            self.current_memory_usage += data_size
            return True

    def get(self, key: str) -> Optional[Any]:
        """从缓存获取数据"""
        if not self._key_valid(key):
            return None
        try:
            hash(key)
        except Exception:
            return None  # 不可哈希key未评估,不崩
        key = (type(key).__name__, key)
        with self.lock:
            if key not in self.cache:
                return None

            # 检查是否过期
            info = self.cache_info[key]
            if info['expire_time'] is not None and time.time() >= info['expire_time']:
                self._remove_key(key)
                return None

            # 更新访问信息
            info['access_time'] = time.time()
            info['access_count'] += 1

            import copy as _copy
            return _copy.deepcopy(self.cache[key])

    def _calculate_size(self, data: Any, limit: int = None) -> int:
        """计算数据大小:流式 counting cap,超 limit 提前中止返回
        limit+1,不先全量 pickle 再判预算(大对象记账本身先 OOM)。"""
        try:
            if limit is None:
                limit = int(getattr(self, 'max_memory_bytes', 0) or 0) or None
            if isinstance(data, np.ndarray) and data.dtype != object:
                return max(int(data.nbytes), AsyncIOManager._MIN_ENTRY_BYTES)
            if isinstance(data, pd.DataFrame):
                _sz = int(data.memory_usage(deep=True).sum())
                if limit is not None and _sz > limit:
                    return limit + 1
                if getattr(data, 'attrs', None):
                    _asz = AsyncIOManager._entry_bytes(
                        data.attrs, limit=(limit - _sz) if limit is not None else None)
                    if limit is not None and _asz > limit - _sz:
                        return limit + 1
                    _sz += _asz
                return max(_sz, AsyncIOManager._MIN_ENTRY_BYTES)
            _sz = AsyncIOManager._entry_bytes(data, limit=limit)
            # _entry_bytes 不可 pickle 时返超预算哨兵;无 limit 时哨兵过大按未知处理
            if limit is None and _sz >= (1 << 62):
                return -1
            return int(_sz)
        except Exception:
            return -1  # 大小未知拒绝入缓存,防绕过内存上限

    def _evict_lru(self):
        """淘汰最久未使用的数据"""
        if not self.cache:
            return

        lru_key = min(self.cache_info,
                      key=lambda k: self.cache_info[k]['access_time'])
        self._remove_key(lru_key)

    def _remove_key(self, key: str):
        """移除缓存项"""
        if key in self.cache:
            self.current_memory_usage -= self.cache_info[key]['size']
            del self.cache[key]
            del self.cache_info[key]

    def clear(self):
        """清空缓存（别名：clear_cache）"""
        with self.lock:
            self.cache.clear()
            self.cache_info.clear()
            self.current_memory_usage = 0

    # 统一命名接口（与AsyncIOManager保持一致）
    clear_cache = clear

    def get_stats(self) -> Dict[str, Any]:
        """获取缓存统计"""
        with self.lock:
            # 过期条目不计入统计(iter223):先清理再报数,
            # 不把已过期占用报成现行内存压力
            _now_stats = time.time()
            for _k in [k for k, _info in self.cache_info.items()
                       if _info.get('expire_time') is not None
                       and _now_stats >= _info['expire_time']]:
                self._remove_key(_k)
            return {
                'cache_size': len(self.cache),
                'memory_usage_mb': self.current_memory_usage / 1024 / 1024,
                'max_memory_mb': self.max_memory_bytes / 1024 / 1024,
                'memory_usage_percent': (self.current_memory_usage / self.max_memory_bytes) * 100
            }

# 全局实例 - 使用统一缓存服务的适配器
# 为了向后兼容，保留原有类定义，但全局实例使用统一缓存服务

def _get_unified_cache_adapter():
    """获取统一缓存适配器（延迟加载）"""
    try:
        from core.services.unified_cache_provider import get_smart_cache
        return get_smart_cache()
    except ImportError:
        return None

def _get_unified_async_io_adapter():
    """获取统一异步I/O缓存适配器（延迟加载）"""
    try:
        from core.services.unified_cache_provider import get_async_io_cache
        return get_async_io_cache()
    except ImportError:
        return None

# 原始类实例（用于向后兼容和独立使用）
_async_io_manager_instance = None
_smart_cache_instance = None
import threading as _threading
_singleton_lock = _threading.Lock()

def get_async_io_manager() -> 'AsyncIOManager':
    """
    获取AsyncIOManager实例（单例）
    
    优先使用统一缓存服务，如果不可用则使用本地实例
    """
    global _async_io_manager_instance
    with _singleton_lock:
        if _async_io_manager_instance is None or getattr(_async_io_manager_instance,'_disposed',False):
            _async_io_manager_instance = AsyncIOManager()
        return _async_io_manager_instance

def get_smart_data_cache() -> 'SmartDataCache':
    """
    获取SmartDataCache实例（单例）
    
    优先使用统一缓存服务，如果不可用则使用本地实例
    """
    global _smart_cache_instance
    with _singleton_lock:
        if _smart_cache_instance is None or getattr(_smart_cache_instance,'_disposed',False):
            _smart_cache_instance = SmartDataCache()
        return _smart_cache_instance

# 向后兼容的全局实例访问
class _AsyncIOManagerProxy:
    """AsyncIOManager代理类，支持延迟加载和统一缓存集成"""
    
    def __init__(self):
        self._instance = None
    
    def _get_instance(self):
        return get_async_io_manager()  # 与单例同一缓存,不双份
    
    def __getattr__(self, name):
        return getattr(self._get_instance(), name)


class _SmartCacheProxy:
    """SmartDataCache代理类，支持延迟加载和统一缓存集成"""
    
    def __init__(self):
        self._instance = None
    
    def _get_instance(self):
        return get_smart_data_cache()  # 与单例同一缓存,不双份
    
    def __getattr__(self, name):
        return getattr(self._get_instance(), name)


# 全局实例（使用代理实现延迟加载）
async_io_manager = _AsyncIOManagerProxy()
smart_cache = _SmartCacheProxy()

# 缓存系统状态追踪
_CACHE_SYSTEMS = {
    'async_io_manager': {
        'getter': get_async_io_manager,
        'name': 'AsyncIOManager',
        'type': 'file_io',
        'stats_method': 'get_cache_stats'
    },
    'smart_cache': {
        'getter': get_smart_data_cache,
        'name': 'SmartDataCache',
        'type': 'business_data',
        'stats_method': 'get_stats'
    }
}

def get_all_cache_stats() -> Dict[str, Dict]:
    """
    获取所有缓存系统的统计信息

    Returns:
        Dict: 包含两个缓存系统的统计信息
    """
    result = {}
    _existing = {'async_io_manager': _async_io_manager_instance,
                 'smart_cache': _smart_cache_instance}
    for key, system in _CACHE_SYSTEMS.items():
        instance = _existing.get(key)  # 统计入口不无中生有创建实例
        if instance is None or getattr(instance, '_disposed', False):
            result[key] = {'name': system['name'], 'type': system['type'],
                           'stats': None, 'unavailable': True}
            continue
        stats_method = getattr(instance, system['stats_method'])
        result[key] = {
            'name': system['name'],
            'type': system['type'],
            'stats': stats_method()
        }
    return result

def clear_all_caches():
    """清空所有缓存"""
    _existing = {'async_io_manager': _async_io_manager_instance,
                 'smart_cache': _smart_cache_instance}
    for key, system in _CACHE_SYSTEMS.items():
        instance = _existing.get(key)  # 清理入口不创建实例
        if instance is None or getattr(instance, '_disposed', False):
            continue
        if hasattr(instance, 'clear_cache'):
            instance.clear_cache()
        elif hasattr(instance, 'clear'):
            instance.clear()


# 统一缓存服务集成
def get_unified_cache_service():
    """
    获取统一缓存服务实例
    
    Returns:
        CacheService实例，如果不可用则返回None
    """
    try:
        from core.services.unified_cache_provider import get_unified_cache_provider
        provider = get_unified_cache_provider()
        return provider.get_cache_service()
    except ImportError:
        return None


def migrate_to_unified_cache():
    """
    迁移到统一缓存服务
    
    将现有的缓存数据迁移到统一缓存服务中
    """
    from loguru import logger
    
    try:
        from core.services.unified_cache_provider import get_unified_cache_provider
        
        provider = get_unified_cache_provider()
        cache_service = provider.get_cache_service()
        
        # 创建命名空间
        cache_service.create_namespace("backtest", description="回测模块缓存")
        cache_service.create_namespace("async_io", description="异步I/O缓存")
        
        logger.warning("仅创建命名空间,未迁移缓存数据,不报迁移成功")
        return False
        
    except Exception as e:
        logger.warning(f"迁移到统一缓存服务失败: {e}")
        return False

