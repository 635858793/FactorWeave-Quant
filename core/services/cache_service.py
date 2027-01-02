"""
统一缓存服务 - 架构精简重构版本

整合所有缓存管理器功能，提供统一的多级缓存接口。
整合MultiLevelCacheManager、IntelligentCacheCoordinator、AdaptiveCacheStrategy等。
完全重构以符合15个核心服务的架构精简目标。
"""

from .metrics_base import add_dict_interface
import asyncio
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import hashlib
import pickle
import json
import math
import os
from contextlib import contextmanager
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Union, Callable, Set, Tuple, Generic, TypeVar
from collections import defaultdict, deque, OrderedDict
import gc

from loguru import logger

from utils.safe_pickle import safe_load
from .base_service import BaseService
from ..events import EventBus, get_event_bus
from ..containers import ServiceContainer, get_service_container

T = TypeVar('T')


class CacheLevel(Enum):
    """缓存级别"""
    L1_MEMORY = "l1_memory"         # L1内存缓存（最快）
    L2_DISK = "l2_disk"             # L2磁盘缓存
    L3_DISTRIBUTED = "l3_distributed"  # L3分布式缓存（预留）
    L4_PERSISTENT = "l4_persistent"    # L4持久化缓存


class CacheStrategy(Enum):
    """缓存策略"""
    LRU = "lru"                     # 最近最少使用
    LFU = "lfu"                     # 最少使用频率
    FIFO = "fifo"                   # 先进先出
    TTL = "ttl"                     # 基于时间的过期
    ADAPTIVE = "adaptive"           # 自适应策略


class CacheOperation(Enum):
    """缓存操作"""
    GET = "get"
    SET = "set"
    DELETE = "delete"
    CLEAR = "clear"
    INVALIDATE = "invalidate"


class CacheType(Enum):
    """缓存类型"""
    DATA = "data"                  # 数据缓存
    COMPUTATION = "computation"    # 计算结果缓存
    UI = "ui"                     # UI组件缓存
    PERFORMANCE = "performance"    # 性能监控缓存
    TEMPORARY = "temporary"        # 临时缓存


class CachePriority(Enum):
    """缓存优先级"""
    CRITICAL = 1    # 关键缓存（不可清理）
    HIGH = 2        # 高优先级
    MEDIUM = 3      # 中等优先级
    LOW = 4         # 低优先级
    DISPOSABLE = 5  # 可丢弃缓存


@dataclass
class NamespaceMetadata:
    """命名空间元数据"""
    name: str
    created_at: datetime = field(default_factory=datetime.now)
    keys: Set[str] = field(default_factory=set)
    groups: Dict[str, Set[str]] = field(default_factory=lambda: defaultdict(set))
    priority: int = 5
    max_size: Optional[int] = None
    default_ttl: Optional[timedelta] = None
    description: str = ""


@dataclass
class CacheEntry(Generic[T]):
    """缓存条目"""
    key: str
    value: T
    created_at: datetime = field(default_factory=datetime.now)
    last_accessed: datetime = field(default_factory=datetime.now)
    access_count: int = 0
    ttl: Optional[timedelta] = None
    size: int = 0
    metadata: Dict[str, Any] = field(default_factory=dict)
    priority: int = 5
    group: Optional[str] = None
    namespace: str = "default"

    def is_expired(self) -> bool:
        """检查是否过期"""
        if self.ttl is None:
            return False
        _age = datetime.now() - self.created_at
        return _age > self.ttl or _age < -timedelta(seconds=60)

    def get_created_timestamp(self) -> float:
        """获取创建时间戳，用于FIFO排序"""
        return self.created_at.timestamp()

    def update_access(self) -> None:
        """更新访问信息"""
        self.last_accessed = datetime.now()
        self.access_count += 1


@dataclass
class CacheStats:
    """缓存统计"""
    hits: int = 0
    misses: int = 0
    sets: int = 0
    deletes: int = 0
    clears: int = 0
    evictions: int = 0
    total_size: int = 0
    entry_count: int = 0

    @property
    def hit_rate(self) -> float:
        """命中率"""
        total = self.hits + self.misses
        return self.hits / total if total > 0 else 0.0


@dataclass
class CacheConfig:
    """缓存配置"""
    max_size: int = 1000
    max_memory_mb: int = 100
    default_ttl: Optional[timedelta] = None
    strategy: CacheStrategy = CacheStrategy.LRU
    enable_compression: bool = False
    enable_persistence: bool = True
    persistence_interval: int = 300  # 5分钟
    cleanup_interval: int = 60       # 1分钟


@add_dict_interface
@dataclass
class CacheMetrics:
    """缓存指标"""
    # 必需字段（无默认值）
    level: CacheLevel

    # 基础指标字段（与BaseService一致）
    initialization_count: int = 0
    error_count: int = 0
    last_error: Optional[str] = None
    operation_count: int = 0

    # 缓存特定字段
    stats: CacheStats = field(default_factory=CacheStats)
    avg_access_time: float = 0.0
    peak_memory_usage: int = 0
    last_cleanup: datetime = field(default_factory=datetime.now)
    last_update: datetime = field(default_factory=datetime.now)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class CacheConfiguration:
    """缓存配置"""
    name: str
    cache_type: CacheType = CacheType.DATA
    strategy: CacheStrategy = CacheStrategy.LRU
    priority: CachePriority = CachePriority.MEDIUM
    max_size: int = 1000
    max_memory_mb: int = 100
    max_disk_mb: int = 1000
    default_ttl_minutes: int = 30
    cleanup_interval_minutes: int = 10
    enable_compression: bool = False
    enable_encryption: bool = False
    enable_statistics: bool = True
    enable_prediction: bool = False
    enable_preloading: bool = False
    enable_adaptive_sizing: bool = True


@dataclass
class CacheRecommendation:
    """缓存优化建议"""
    cache_name: str
    recommendation_type: str
    description: str
    impact_score: float
    implementation_cost: str
    expected_improvement: str
    timestamp: datetime = field(default_factory=datetime.now)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _cache_budget_bytes(config) -> float:
    import math as _m
    _mb=getattr(config,'max_memory_mb',None)
    if isinstance(_mb,bool) or not isinstance(_mb,(int,float)) or not _m.isfinite(_mb) or _mb<=0:
        return -1.0  # 非法预算 fail-closed,NaN 不得绕过字节预算
    return float(_mb)*1024*1024

def _estimate_size_capped(value, budget):
    """预算内估算大小:遍历中途超预算即停,不先pickle物化整值。

    ndarray按nbytes、pandas按deep memory_usage、普通对象递归
    __dict__/__slots__(seen防循环/共享重复计);无法度量的未知类型
    fail-closed返超预算,禁止256字节假估算让大对象进小预算。
    """
    import datetime as _dt
    import decimal as _dec
    import enum as _enum
    import fractions as _frac
    import numbers as _num
    import pathlib as _pl
    import uuid as _uuid
    total = 0; stack = [value]; seen = set(); nodes = 0
    while stack:
        v = stack.pop(); nodes += 1
        if nodes > 2000000:
            return budget + 1
        if v is None or isinstance(v, (bool, int, float, complex)):
            total += sys.getsizeof(v)
        elif isinstance(v, (str, bytes, bytearray)):
            total += sys.getsizeof(v)
        elif isinstance(v, memoryview):
            total += v.nbytes + 64
        elif isinstance(v, (_dt.datetime, _dt.date, _dt.timedelta, _dec.Decimal,
                            _frac.Fraction, _uuid.UUID, _pl.PurePath, _enum.Enum)):
            total += sys.getsizeof(v) + 64
        elif isinstance(v, _num.Number):
            total += sys.getsizeof(v) + 64  # numpy标量等
        else:
            _id = id(v)
            if _id in seen:
                continue
            seen.add(_id)
            _mod = type(v).__module__ or ''
            _name = type(v).__name__
            if _name in ('DataFrame', 'Series') and _mod.startswith('pandas'):
                try:
                    _mu = v.memory_usage(index=True, deep=True)
                    total += int(_mu.sum() if hasattr(_mu, 'sum') else _mu) + 1024
                except Exception:
                    return budget + 1  # 度量失败fail-closed,不按1024假估
            elif _name == 'ndarray' and _mod.startswith('numpy'):
                try:
                    total += int(v.nbytes) + 256
                    if getattr(v.dtype, 'kind', None) == 'O':
                        # object数组:nbytes只是指针,元素本体另计
                        stack.extend(v.flat)
                except Exception:
                    return budget + 1
            elif isinstance(v, dict):
                total += sys.getsizeof(v)
                for k, x in v.items():
                    stack.append(k); stack.append(x)
            elif isinstance(v, (list, tuple, set, frozenset, deque)):
                total += sys.getsizeof(v)
                stack.extend(v)
            elif _name == 'array' and _mod == 'array':
                total += len(v) * v.itemsize + 64
            else:
                _parts = []
                _d = getattr(v, '__dict__', None)
                if isinstance(_d, dict):
                    _parts.append(_d)
                _slots = []
                for _cls in type(v).__mro__:
                    _sl = _cls.__dict__.get('__slots__')
                    if isinstance(_sl, str):
                        _slots.append(_sl)
                    elif _sl:
                        _slots.extend(_sl)
                for _sl in _slots:
                    if _sl in ('__dict__', '__weakref__'):
                        continue
                    try:
                        _parts.append(getattr(v, _sl))
                    except AttributeError:
                        pass
                if not _parts and not _slots:
                    return budget + 1  # 未知不可度量类型fail-closed
                total += sys.getsizeof(v) + 64
                stack.extend(_parts)
        if total > budget:
            return total
    return total

def _valid_cache_key(key, namespace):
    return (isinstance(key,str) and bool(key) and len(key)<=4096
            and isinstance(namespace,str) and bool(namespace.strip()) and len(namespace)<=128)

class MemoryCache:
    """内存缓存实现"""

    def __init__(self, config: CacheConfig):
        self.config = config
        self._cache: OrderedDict[str, CacheEntry] = OrderedDict()
        self._lock = threading.RLock()
        self._stats = CacheStats()

    def get(self, key: str) -> Optional[Any]:
        """获取缓存值"""
        with self._lock:
            if key not in self._cache:
                self._stats.misses += 1
                return None

            entry = self._cache[key]

            # 检查是否过期
            if entry.is_expired():
                del self._cache[key]; self._stats.total_size-=entry.size
                self._stats.misses += 1
                self._stats.evictions += 1
                return None

            # 更新访问信息
            entry.update_access()

            # LRU策略：移动到末尾
            if self.config.strategy == CacheStrategy.LRU:
                self._cache.move_to_end(key)

            self._stats.hits += 1
            v=entry.value
            if v is None or isinstance(v,(str,bytes,int,float,bool)):
                return v
            try:
                import copy as _c
                return v.copy(deep=True) if type(v).__name__ in ('DataFrame','Series') else _c.deepcopy(v)
            except Exception:
                return None  # 拷贝失败不返活引用毒化缓存

    def set(self, key: str, value: Any, ttl: Optional[timedelta] = None) -> bool:
        """设置缓存值,返回是否真存入"""
        if isinstance(self.config.max_size,bool) or not isinstance(self.config.max_size,int) or self.config.max_size<=0:
            return False
        with self._lock:
            _budget=_cache_budget_bytes(self.config)
            if _budget<=0:
                return False
            size=_estimate_size_capped(value,_budget)
            if size > _budget:
                return False  # 超预算在pickle/深拷贝物化前拒绝
            # 创建缓存条目
            # 存副本:生产者事后原地修改不毒化缓存
            try:
                import copy as _c
                _stored = value if value is None or isinstance(value,(str,bytes,int,float,bool)) else (
                    value.copy(deep=True) if type(value).__name__ in ('DataFrame','Series') else _c.deepcopy(value))
            except Exception:
                return False
            _ttl = ttl if ttl is not None else self.config.default_ttl
            if isinstance(_ttl, bool):
                return False
            if isinstance(_ttl, (int, float)):
                if not (_ttl == _ttl and abs(_ttl) != float('inf') and _ttl > 0):
                    return False
                _ttl = timedelta(seconds=float(_ttl))  # int秒数归一,get不抛TypeError
            elif isinstance(_ttl, timedelta):
                if not (timedelta(0) < _ttl <= timedelta(days=3650)):
                    return False
            elif _ttl is not None:
                return False
            entry = CacheEntry(
                key=key,
                value=_stored,
                ttl=_ttl,
                size=size
            )

            self._evict_if_needed(size, replacing_key=key)

            # 添加到缓存
            if key in self._cache:
                old_entry = self._cache[key]
                self._stats.total_size -= old_entry.size

            self._cache[key] = entry
            self._stats.total_size += size
            self._stats.sets += 1
            self._stats.entry_count = len(self._cache)

            # LRU策略：移动到末尾
            if self.config.strategy == CacheStrategy.LRU:
                self._cache.move_to_end(key)
            return True

    def delete(self, key: str) -> bool:
        """删除缓存值"""
        with self._lock:
            if key not in self._cache:
                return False

            entry = self._cache[key]
            del self._cache[key]

            self._stats.total_size -= entry.size
            self._stats.deletes += 1
            self._stats.entry_count = len(self._cache)

            return True

    def clear(self) -> None:
        """清空缓存"""
        with self._lock:
            self._cache.clear()
            self._stats.total_size = 0
            self._stats.entry_count = 0
            self._stats.clears += 1

    def _evict_if_needed(self, new_entry_size: int, replacing_key=None) -> None:
        """根据需要驱逐条目;同键更新扣旧条目,不幽灵驱逐无辜键"""
        _old = self._cache.get(replacing_key) if replacing_key is not None else None
        _eff_len = len(self._cache) - (1 if _old is not None else 0)
        _eff_size = self._stats.total_size - (_old.size if _old is not None else 0)
        while (_eff_len >= self.config.max_size or
               _eff_size + new_entry_size > _cache_budget_bytes(self.config)):

            if not self._cache:
                break

            # 根据策略选择驱逐的条目
            if self.config.strategy == CacheStrategy.LRU:
                # 驱逐最近最少使用的
                key_to_evict = next(iter(self._cache))
            elif self.config.strategy == CacheStrategy.LFU:
                # 驱逐使用频率最低的
                key_to_evict = min(self._cache.keys(),
                                   key=lambda k: self._cache[k].access_count)
            elif self.config.strategy == CacheStrategy.FIFO:
                # 驱逐最早创建的
                key_to_evict = min(self._cache.keys(),
                                   key=lambda k: self._cache[k].get_created_timestamp())
            else:
                # 默认LRU
                key_to_evict = next(iter(self._cache))

            if key_to_evict == replacing_key:
                # 候选只剩被更新键本身:其旧值将被替换,无需驱逐
                _rest = [k for k in self._cache if k != replacing_key]
                if not _rest:
                    break
                key_to_evict = _rest[0]
            entry = self._cache[key_to_evict]
            del self._cache[key_to_evict]

            self._stats.total_size -= entry.size
            self._stats.evictions += 1
            _eff_len -= 1; _eff_size -= entry.size

    def cleanup_expired(self) -> int:
        """清理过期条目"""
        with self._lock:
            expired_keys = []

            for key, entry in self._cache.items():
                if entry.is_expired():
                    expired_keys.append(key)

            return sum(1 for key in expired_keys if self.delete(key))

    def get_stats(self) -> CacheStats:
        """获取统计信息"""
        with self._lock:
            self._stats.entry_count = len(self._cache)
            return __import__('copy').deepcopy(self._stats)


class DiskCache:
    """磁盘缓存实现"""

    def __init__(self, config: CacheConfig, cache_dir: str = "cache"):
        self.config = config
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._stats = CacheStats()
        self._index: Dict[str, Dict[str, Any]] = {}
        self._index_deleted: Dict[str, float] = {}
        self._load_index()

    def _get_cache_path(self, key: str) -> Path:
        """获取缓存文件路径"""
        # 使用hash避免文件名过长
        hash_key = hashlib.md5(key.encode(), usedforsecurity=False).hexdigest()
        return self.cache_dir / f"{hash_key}.cache"

    # iter220B: 索引/墓碑上限披露:索引 64MiB/20万条,墓碑 16MiB/5万条
    _INDEX_MAX_BYTES = 64 * 1024 * 1024
    _INDEX_MAX_ENTRIES = 200000
    _TOMBSTONE_MAX_BYTES = 16 * 1024 * 1024
    _TOMBSTONE_MAX_ENTRIES = 50000

    def _tombstone_path(self) -> Path:
        return self.cache_dir / "index_tombstones.json"

    def _mark_deleted(self, key) -> None:
        """内存墓碑 dict key->删除时刻,落盘后跨实例对账防幽灵复活。"""
        _d = self.__dict__.setdefault('_index_deleted', {})
        if isinstance(_d, set):  # 旧实例兼容
            _d = {k: time.time() for k in _d}
            self._index_deleted = _d
        _d[key] = time.time()

    def _unmark_deleted(self, key) -> None:
        _d = self.__dict__.setdefault('_index_deleted', {})
        if isinstance(_d, dict):
            _d.pop(key, None)
        elif isinstance(_d, set):
            _d.discard(key)

    def _load_tombstones(self):
        """读持久墓碑:缺失={},损坏/超限/重复键=None(fail-closed)。"""
        _path = self._tombstone_path()
        if not _path.exists():
            return {}
        try:
            from core.strict_json import strict_json_load_file
            _loaded = strict_json_load_file(_path, self._TOMBSTONE_MAX_BYTES)
            if not isinstance(_loaded, dict) \
                    or len(_loaded) > self._TOMBSTONE_MAX_ENTRIES:
                return None
            _out = {}
            for _k, _v in _loaded.items():
                if not isinstance(_k, str) or isinstance(_v, bool) \
                        or not isinstance(_v, (int, float)) \
                        or not math.isfinite(float(_v)) or float(_v) <= 0:
                    return None
                _out[_k] = float(_v)
            return _out
        except Exception as e:
            logger.warning(f"DiskCache墓碑读取失败: {e}")
            return None

    @staticmethod
    def _entry_created_ts(info) -> float:
        try:
            return datetime.fromisoformat(info['created_at']).timestamp()
        except Exception:
            return 0.0

    def _apply_tombstones(self, index, tombstones):
        """删除时刻不早于条目创建时刻的键为幽灵,剔除;更新的条目为合法重写,
        对应墓碑作废。原地修改 index/tombstones,返回剔除数。"""
        _dropped = 0
        for _k in list(tombstones):
            _info = index.get(_k)
            if _info is None:
                continue
            if tombstones[_k] >= self._entry_created_ts(_info):
                del index[_k]
                _dropped += 1
            else:
                del tombstones[_k]
        return _dropped

    def _reconcile_tombstones_if_changed(self) -> None:
        """墓碑文件被其他实例更新时对账内存索引(iter220B)。"""
        try:
            _path = self._tombstone_path()
            _mtime = _path.stat().st_mtime if _path.exists() else None
            if _mtime == getattr(self, '_tombstone_mtime', None):
                return
            _tombstones = self._load_tombstones()
            if _tombstones is None:
                return
            self._tombstone_mtime = _mtime
            _mem = getattr(self, '_index_deleted', {})
            if isinstance(_mem, dict):
                for _k, _v in _mem.items():
                    _tombstones[_k] = max(float(_v),
                                          _tombstones.get(_k, 0.0))
            self._index_deleted = _tombstones
            if self._apply_tombstones(self._index, self._index_deleted):
                self._stats.entry_count = len(self._index)
        except Exception:
            pass

    def _load_index(self) -> None:
        """加载索引(iter220B:strict json+capped read+墓碑对账)"""
        index_path = self.cache_dir / "index.json"
        try:
            _tombstones = self._load_tombstones()
            if _tombstones is None:
                raise ValueError('disk cache tombstones corrupt')
            self._index_deleted = dict(_tombstones)
            if index_path.exists():
                from core.strict_json import strict_json_load_file
                _loaded = strict_json_load_file(
                    index_path, self._INDEX_MAX_BYTES)
                if isinstance(_loaded, dict) \
                        and len(_loaded) > self._INDEX_MAX_ENTRIES:
                    raise ValueError('disk cache index too many entries')
                # 毒化索引自愈(迭代102): 非dict条目隔离丢弃,不整盘失效
                if isinstance(_loaded, dict):
                    self._index = {k: v for k, v in _loaded.items()
                                   if isinstance(k, str) and isinstance(v, dict)}
                    _dropped = self._apply_tombstones(
                        self._index, self._index_deleted)
                    if len(self._index) != len(_loaded) or _dropped:
                        logger.warning(
                            f"DiskCache索引坏条目/幽灵丢弃 "
                            f"{len(_loaded)-len(self._index)} 条")
                        self._save_index()
                else:
                    self._index = {}
        except Exception as e:
            logger.warning(f"Failed to load disk cache index: {e}")
            try: index_path.replace(index_path.with_suffix('.json.corrupt'))
            except Exception: pass
            self._index = {}
            self._index_corrupt = True

    def _save_index(self) -> bool:
        """保存索引+墓碑,返回是否真落盘(失败不得报成功,重启会丢/复活)。

        iter220B: 磁盘索引 strict+capped 读合并;持久墓碑跨实例对账,
        陈旧实例内存中的已删键不得在保存时复活;本实例索引同步剔除幽灵。
        """
        index_path = self.cache_dir / "index.json"
        try:
            _tombstones = self._load_tombstones()
            if _tombstones is None:
                logger.error("DiskCache墓碑损坏,拒绝保存索引防幽灵复活")
                return False
            _mem = getattr(self, '_index_deleted', {})
            if isinstance(_mem, set):
                _mem = {k: time.time() for k in _mem}
            for _k, _v in (_mem or {}).items():
                _tombstones[_k] = max(float(_v), _tombstones.get(_k, 0.0))
            _merged = {}
            if index_path.exists():
                try:
                    from core.strict_json import strict_json_load_file
                    _disk = strict_json_load_file(
                        index_path, self._INDEX_MAX_BYTES)
                    if isinstance(_disk, dict) \
                            and len(_disk) <= self._INDEX_MAX_ENTRIES:
                        _merged = {k: v for k, v in _disk.items()
                                   if isinstance(k, str)
                                   and isinstance(v, dict)}
                    else:
                        raise ValueError('disk cache index invalid')
                except Exception as _e:
                    # 损坏索引留副本后以墓碑对账过的内存索引恢复,
                    # 不裸 json 合并毒化/重复键索引
                    logger.warning(f"DiskCache磁盘索引损坏待恢复: {_e}")
                    try:
                        index_path.replace(
                            index_path.with_suffix('.json.corrupt'))
                    except Exception:
                        pass
                    _merged = {}
            _merged.update(self._index)
            self._apply_tombstones(_merged, _tombstones)
            # 本实例内存同步对账:已删幽灵不再留在内存冒充命中
            _ghost = [k for k in self._index if k not in _merged
                      and k in _tombstones]
            for _k in _ghost:
                del self._index[_k]
            if _ghost:
                self._stats.entry_count = len(self._index)
            # 墓碑容量封顶:超限淘汰最旧(披露上限,防无界增长)
            if len(_tombstones) > self._TOMBSTONE_MAX_ENTRIES:
                for _k in sorted(_tombstones, key=_tombstones.get)[
                        :len(_tombstones) - self._TOMBSTONE_MAX_ENTRIES]:
                    del _tombstones[_k]
            import uuid as _uuid
            _suffix = f'.{os.getpid()}.{_uuid.uuid4().hex}.tmp'
            # 先落墓碑再落索引:任一失败都不报成功
            _tpath = self._tombstone_path()
            _ttmp = _tpath.with_name(_tpath.name + _suffix)
            try:
                with open(_ttmp, 'w', encoding='utf-8') as f:
                    json.dump(_tombstones, f, allow_nan=False)
                    f.flush(); os.fsync(f.fileno())
                _ttmp.replace(_tpath)
            finally:
                try: _ttmp.unlink(missing_ok=True)
                except Exception: pass
            _tmp = index_path.with_name(index_path.name + _suffix)
            try:
                with open(_tmp, 'w', encoding='utf-8') as f:
                    json.dump(_merged, f, allow_nan=False)
                    f.flush(); os.fsync(f.fileno())
                _tmp.replace(index_path)
            finally:
                try: _tmp.unlink(missing_ok=True)
                except Exception: pass
            self._index_deleted = dict(_tombstones)
            try:
                self._tombstone_mtime = self._tombstone_path().stat().st_mtime
            except Exception:
                self._tombstone_mtime = None
            return True
        except Exception as e:
            logger.error(f"Failed to save disk cache index: {e}")
            return False

    def get(self, key: str) -> Optional[Any]:
        """获取缓存值"""
        with self._lock:
            self._reconcile_tombstones_if_changed()
            if key not in self._index:
                self._stats.misses += 1
                return None

            entry_info = self._index[key]
            if not isinstance(entry_info, dict):
                self.delete(key); self._stats.misses += 1; return None

            if entry_info.get('ttl') is None:
                try:
                    _ca=datetime.fromisoformat(entry_info['created_at'])
                    if not (-timedelta(seconds=60) <= datetime.now()-_ca <= timedelta(days=30)):
                        self.delete(key); self._stats.misses+=1; return None
                except Exception:
                    self.delete(key); self._stats.misses+=1; return None
            # 检查是否过期(ttl=0立即过期;时间戳损坏不交付)
            if entry_info.get('ttl') is not None:
                try:
                    created_at = datetime.fromisoformat(entry_info['created_at'])
                    _ttl_s = float(entry_info['ttl'])
                except Exception:
                    self.delete(key); self._stats.misses += 1; return None
                import math as _m
                if not _m.isfinite(_ttl_s) or _ttl_s<=0 or not (-timedelta(seconds=60) <= datetime.now() - created_at <= timedelta(seconds=_ttl_s)):
                    self.delete(key)
                    self._stats.misses += 1
                    return None

            # 读取文件
            cache_path = self._get_cache_path(key)
            try:
                if not cache_path.exists():
                    del self._index[key]
                    self._mark_deleted(key)  # iter220B 墓碑跨实例防复活
                    self._save_index()  # 幽灵键清理落盘,重启不复活
                    self._stats.misses += 1
                    return None

                _exp_size = entry_info.get('size')
                if isinstance(_exp_size, int) and cache_path.stat().st_size != _exp_size:
                    # 索引与文件不一致(回滚失败残留)不交付毒化值
                    self.delete(key); self._stats.misses += 1; return None
                with open(cache_path, 'rb') as f:
                    value = safe_load(f)

                # 更新访问信息
                entry_info['last_accessed'] = datetime.now().isoformat()
                _ac=entry_info.get('access_count',0)
                entry_info['access_count'] = (_ac+1) if isinstance(_ac,int) and not isinstance(_ac,bool) and _ac>=0 else 1  # 坏字段隔离不删有效值

                self._stats.hits += 1
                return value

            except Exception as e:
                logger.error(f"Failed to read disk cache {key}: {e}")
                self.delete(key)
                self._stats.misses += 1
                return None

    def _rollback_disk_entry(self, key, cache_path, old_info, old_bytes) -> bool:
        """回滚失败则失效条目: 旧索引配新内容毒化比丢缓存更危险。"""
        try:
            if old_info is not None and old_bytes is not None:
                cache_path.write_bytes(old_bytes)
                self._index[key] = old_info
                return True
            # 无旧值或旧字节不可恢复: 删除索引+文件,不交付新值
            self._index.pop(key, None)
            self._mark_deleted(key)
            try: cache_path.unlink()
            except Exception: pass
            return old_info is None
        except Exception as e:
            logger.error(f"磁盘缓存回滚失败失效条目 {key}: {e}")
            self._index.pop(key, None)
            self._mark_deleted(key)
            try: cache_path.unlink()
            except Exception: pass
            return False


    def set(self, key: str, value: Any, ttl: Optional[timedelta] = None) -> bool:
        """设置缓存值,返回是否真存入"""
        import math as _m
        if ttl is None:
            ttl=getattr(self.config,'default_ttl',None) or timedelta(days=30)  # DiskCache不永不过期
        if isinstance(ttl,bool):
            return False
        if isinstance(ttl,(int,float)):
            if not _m.isfinite(ttl) or ttl<=0: return False
            ttl=timedelta(seconds=float(ttl))
        elif ttl is not None and (not isinstance(ttl,timedelta) or not (timedelta(0)<ttl<=timedelta(days=3650))):
            return False
        with self._lock:
            cache_path = self._get_cache_path(key)

            _old_info = self._index.get(key)
            _old_bytes = None
            if _old_info is not None and cache_path.exists():
                try: _old_bytes = cache_path.read_bytes()
                except Exception: _old_bytes = None
            try:
                # 迭代121: set 前试序列化+safe_load 回读校验,
                # 自定义类写入成功读出必丢不得报成功
                if _estimate_size_capped(value,_cache_budget_bytes(self.config)) > _cache_budget_bytes(self.config):
                    self.last_set_degraded = True
                    logger.error(f"单条缓存超预算拒绝写入(估算,落盘前): {key}")
                    return False
                _blob = pickle.dumps(value)
                if len(_blob) > _cache_budget_bytes(self.config):
                    self.last_set_degraded = True
                    logger.error(f"单条缓存超预算拒绝写入(落盘前): {key}")
                    return False  # 不替换正式文件,旧有效值保留
                from utils.safe_pickle import safe_loads as _safe_loads
                _safe_loads(_blob)
                # 写入文件
                _tmp=cache_path.with_name(cache_path.name+f'.{__import__("os").getpid()}.tmp')
                with open(_tmp,'wb') as f: f.write(_blob)
                _tmp.replace(cache_path)

                # 获取文件大小
                size = cache_path.stat().st_size

                self._unmark_deleted(key)
                self._index[key] = {
                    'created_at': datetime.now().isoformat(),
                    'last_accessed': datetime.now().isoformat(),
                    'access_count': 0,
                    'size': size,
                    'ttl': ttl.total_seconds() if ttl is not None else None
                }

                self._stats.sets += 1
                self._stats.total_size = sum(v.get('size',0) for v in self._index.values() if isinstance(v, dict) and isinstance(v.get('size',0),int) and not isinstance(v.get('size',0),bool) and v.get('size',0)>=0)
                self._stats.entry_count = len(self._index)
                # disk budget eviction (LRU by last_accessed)
                _budget=_cache_budget_bytes(self.config)
                if size > _budget:
                    # 超预算拒绝不得销毁旧有效值
                    if not self._rollback_disk_entry(key, cache_path, _old_info, _old_bytes):
                        self.last_set_degraded = True
                    self.last_set_degraded = True
                    logger.error(f"单条缓存超预算拒绝写入: {key}")
                    return False
                _max_n = self.config.max_size
                while isinstance(_max_n,int) and not isinstance(_max_n,bool) and _max_n>0 and len(self._index)>_max_n:
                    _old=min((k for k in self._index if k!=key),key=lambda k:self._index[k].get('last_accessed',''),default=None)
                    if _old is None: break
                    if not self.delete(_old):
                        self.last_set_degraded = True
                        break
                while self._stats.total_size>_budget and len(self._index)>1:
                    _old=min((k for k in self._index if k!=key),key=lambda k:self._index[k].get('last_accessed',''),default=None)
                    if _old is None: break
                    if not self.delete(_old):
                        self.last_set_degraded = True
                        break

                if not self._save_index():
                    # 索引未落盘回滚:恢复旧值,不销毁旧有效缓存
                    if not self._rollback_disk_entry(key, cache_path, _old_info, _old_bytes):
                        self.last_set_degraded = True
                    self._stats.entry_count = len(self._index)
                    return False
                return key in self._index and cache_path.exists()

            except Exception as e:
                logger.error(f"Failed to write disk cache {key}: {e}")
                # 已替换文件后异常同样回滚,被拒绝新值不得可读
                try:
                    if not self._rollback_disk_entry(key, cache_path, _old_info, _old_bytes):
                        self.last_set_degraded = True
                except Exception:
                    self._index.pop(key, None)
                    self._mark_deleted(key)
                return False

    def delete(self, key: str) -> bool:
        """删除缓存值"""
        with self._lock:
            if key not in self._index:
                return False

            cache_path = self._get_cache_path(key)
            entry_info = self._index[key]

            try:
                # 删除文件
                if cache_path.exists():
                    cache_path.unlink()

                # 更新统计
                _sz=entry_info.get('size',0)
                self._stats.total_size -= _sz if isinstance(_sz,int) and not isinstance(_sz,bool) and _sz>=0 else 0
                self._stats.deletes += 1

                del self._index[key]
                self._mark_deleted(key)
                self._stats.entry_count = len(self._index)

                if not self._save_index():
                    # 文件已删但索引未落盘: 保留内存索引标待对账,重启幽灵索引
                    # get 时文件缺失会清理;不报删除成功
                    self._index[key] = entry_info
                    self._stats.entry_count = len(self._index)
                    return False
                return True

            except Exception as e:
                logger.error(f"Failed to delete disk cache {key}: {e}")
                return False

    def clear(self) -> bool:
        """清空缓存,返回是否真清空(单文件失败/索引未落盘不报成功)"""
        with self._lock:
            _ok = True
            _old_index = dict(self._index)
            # 只删本实例索引内的文件,共享目录时不误删其他实例缓存留幽灵索引
            for _key in list(_old_index):
                _f = self._get_cache_path(_key)
                try:
                    if _f.exists(): _f.unlink()
                except Exception as e:
                    _ok = False; logger.error(f"Failed to clear disk cache file {_f}: {e}")
            if not _ok:
                # 有文件没删掉:保留索引与文件一致,不清内存冒充已清空
                return False
            for _dk in _old_index: self._mark_deleted(_dk)
            self._index.clear()
            if not self._save_index():
                # 索引未落盘:恢复内存索引待对账(get 时文件缺失自清理),不报成功
                self._index = _old_index
                self._stats.entry_count = len(self._index)
                return False
            self._stats.total_size = 0
            self._stats.entry_count = 0
            self._stats.clears += 1
            return True

    def cleanup_expired(self) -> int:
        """清理过期条目"""
        with self._lock:
            expired_keys = []

            for key, entry_info in self._index.items():
                if entry_info.get('ttl') is not None:
                    try:
                        created_at = datetime.fromisoformat(entry_info['created_at'])
                        _ttl_s = float(entry_info['ttl'])
                        _exp = _ttl_s != _ttl_s or not (-timedelta(seconds=60) <= datetime.now() - created_at <= timedelta(seconds=_ttl_s))
                    except Exception:
                        _exp = True
                    if _exp:
                        expired_keys.append(key)

            return sum(1 for key in expired_keys if self.delete(key))

    def get_stats(self) -> CacheStats:
        """获取统计信息"""
        with self._lock:
            self._stats.entry_count = len(self._index)
            return __import__('copy').deepcopy(self._stats)



def _ns_key(namespace, key):
    """命名空间键编码:长度前缀防 a 与 a:b 前缀串号/碰撞"""
    ns = str(namespace)
    return f"{len(ns)}:{ns}:{key}"

def _ns_prefix(namespace):
    ns = str(namespace)
    return f"{len(ns)}:{ns}:"

class CacheService(BaseService):
    """
    统一缓存服务 - 架构精简重构版本

    整合所有缓存管理器功能：
    - MultiLevelCacheManager: 多级缓存管理
    - IntelligentCacheCoordinator: 智能缓存协调
    - AdaptiveCacheStrategy: 自适应缓存策略
    - EnhancedCacheSystem: 增强缓存系统
    - LRUCache, DiskCache: 各种缓存实现

    提供统一的多级缓存接口，支持：
    1. L1内存缓存（高速访问）
    2. L2磁盘缓存（大容量存储）
    3. 智能缓存策略和自适应优化
    4. 多种驱逐策略（LRU、LFU、FIFO、TTL）
    5. 压缩和持久化支持
    6. 性能监控和统计
    7. 自动过期清理
    8. 线程安全操作
    """

    def __init__(self, service_container: Optional[ServiceContainer] = None):
        """
        初始化缓存服务

        Args:
            service_container: 服务容器
        """
        super().__init__()
        self.service_name = "CacheService"

        # 依赖注入
        self._service_container = service_container or get_service_container()

        # 多级缓存
        self._l1_cache: Optional[MemoryCache] = None  # 内存缓存
        self._l2_cache: Optional[DiskCache] = None    # 磁盘缓存

        # 缓存配置（v2.5性能优化：增加缓存容量和延长TTL）
        self._l1_config = CacheConfig(
            max_size=5000,        # 从2000增加到5000，提升缓存命中率
            max_memory_mb=200,    # 保持200MB
            default_ttl=timedelta(hours=2),  # 从30分钟延长到2小时，减少重复查询
            strategy=CacheStrategy.LRU
        )

        self._l2_config = CacheConfig(
            max_size=50000,       # 从20000增加到50000，提升缓存命中率
            max_memory_mb=2000,   # 保持2000MB
            default_ttl=timedelta(hours=24),  # 从6小时延长到24小时，历史数据变化不频繁
            strategy=CacheStrategy.LRU,
            enable_persistence=True
        )

        # 指标和统计（按缓存级别）
        self._level_metrics: Dict[CacheLevel, CacheMetrics] = {}
        self._operation_history: deque = deque(maxlen=10000)

        # 访问模式分析
        from collections import deque as _deque
        self._access_patterns = defaultdict(lambda: _deque(maxlen=1000))
        self._hot_keys: Set[str] = set()
        self._cold_keys: Set[str] = set()

        # 命名空间管理
        self._namespaces: Dict[str, NamespaceMetadata] = {}
        self._default_namespace = "default"
        self._namespace_lock = threading.RLock()

        # 优先级队列（用于优先级驱逐）
        self._priority_queue: Dict[int, Set[str]] = defaultdict(set)

        # 线程和锁
        self._service_lock = threading.RLock()
        self._pattern_lock = threading.RLock()

        # 配置参数
        self._config = {
            "enable_l1_cache": True,
            "enable_l2_cache": True,
            "enable_access_pattern_analysis": True,
            "hot_key_threshold": 10,      # 10次访问认为是热键
            "cold_key_threshold": 1,      # 1次访问认为是冷键
            "cleanup_interval": 60,       # 1分钟清理间隔
            "pattern_analysis_interval": 300,  # 5分钟模式分析间隔
            "persistence_interval": 300,  # 5分钟持久化间隔
            "cache_directory": "data/cache"
        }

        # 监控统计
        self._start_time = datetime.now()
        self._last_cleanup = datetime.now()
        self._last_pattern_analysis = datetime.now()

        logger.info("CacheService initialized for architecture simplification")

    def _do_initialize(self) -> None:
        """执行具体的初始化逻辑"""
        try:
            logger.info("Initializing CacheService core components...")

            # 1. 初始化L1内存缓存
            self._initialize_l1_cache()

            # 2. 初始化L2磁盘缓存
            self._initialize_l2_cache()

            # 3. 初始化指标收集
            self._initialize_metrics()

            # 4. 启动后台任务
            self._start_background_tasks()

            # 5. 验证缓存功能
            self._validate_cache_functionality()

            logger.info("CacheService initialized successfully with multi-level caching capabilities")

        except Exception as e:
            logger.error(f"❌ Failed to initialize CacheService: {e}")
            raise

    def _initialize_l1_cache(self) -> None:
        """初始化L1内存缓存"""
        try:
            if self._config["enable_l1_cache"]:
                self._l1_cache = MemoryCache(self._l1_config)
                logger.info("✓ L1 Memory Cache initialized")
            else:
                logger.info("✓ L1 Memory Cache disabled")

        except Exception as e:
            logger.error(f"Failed to initialize L1 cache: {e}")
            raise

    def _initialize_l2_cache(self) -> None:
        """初始化L2磁盘缓存"""
        try:
            if self._config["enable_l2_cache"]:
                cache_dir = self._config["cache_directory"]
                self._l2_cache = DiskCache(self._l2_config, cache_dir)
                logger.info("✓ L2 Disk Cache initialized")
            else:
                logger.info("✓ L2 Disk Cache disabled")

        except Exception as e:
            logger.error(f"Failed to initialize L2 cache: {e}")
            raise

    def _initialize_metrics(self) -> None:
        """初始化指标收集"""
        try:
            # 初始化各级缓存指标
            for level in CacheLevel:
                self._level_metrics[level] = CacheMetrics(level=level)

            logger.info("✓ Cache metrics initialized")

        except Exception as e:
            logger.error(f"Failed to initialize metrics: {e}")
            raise

    def _start_background_tasks(self) -> None:
        """启动后台任务"""
        try:
            # 启动清理任务
            if getattr(self,'_bg_started',False):
                return
            if not hasattr(self, '_data_executor') or self._data_executor is None or getattr(self._data_executor,'_shutdown',False):
                self._data_executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix='SvcBg')
            self._bg_started=True
            if True:
                self._data_executor.submit(self._cleanup_loop)

                # 启动模式分析任务
                if self._config["enable_access_pattern_analysis"]:
                    self._data_executor.submit(self._pattern_analysis_loop)

                # 启动持久化任务
                self._data_executor.submit(self._persistence_loop)

            logger.info("✓ Background tasks started")

        except Exception as e:
            self._bg_started=False; logger.error(f"Failed to start background tasks: {e}"); raise

    def _validate_cache_functionality(self) -> None:
        """验证缓存功能"""
        try:
            # 测试L1缓存
            if self._l1_cache:
                test_key = "__test_l1__"
                test_value = {"test": "value", "timestamp": datetime.now().isoformat()}

                self._l1_cache.set(test_key, test_value)
                retrieved_value = self._l1_cache.get(test_key)

                if retrieved_value != test_value:
                    raise Exception("L1 cache functionality test failed")

                self._l1_cache.delete(test_key)
                logger.info("✓ L1 cache functionality validated")

            # 测试L2缓存
            if self._l2_cache:
                test_key = "__test_l2__"
                test_value = {"test": "value", "timestamp": datetime.now().isoformat()}

                self._l2_cache.set(test_key, test_value)
                retrieved_value = self._l2_cache.get(test_key)

                if retrieved_value != test_value:
                    raise Exception("L2 cache functionality test failed")

                self._l2_cache.delete(test_key)
                logger.info("✓ L2 cache functionality validated")

        except Exception as e:
            logger.error(f"Cache functionality validation failed: {e}")
            raise

    def get(self, key: str, default: Any = None, namespace: str = None) -> Any:
        """
        获取缓存值

        Args:
            key: 缓存键
            default: 默认值
            namespace: 命名空间（默认使用default命名空间）

        Returns:
            缓存值或默认值
        """
        start_time = time.time()
        namespace = self._default_namespace if namespace is None else namespace
        if not _valid_cache_key(key, namespace):
            return default  # 键类型碰撞(1/'1'/True)拒绝
        namespaced_key = _ns_key(namespace, key)

        # get纯读不驱逐(驱逐只在set)
        try:
            self._record_access_pattern(namespaced_key)

            if self._l1_cache:
                value = self._l1_cache.get(namespaced_key)
                _entry=getattr(self._l1_cache,'_cache',{}).get(namespaced_key)
                if value is not None or (_entry is not None and not _entry.is_expired()):
                    self._update_metrics(CacheLevel.L1_MEMORY, CacheOperation.GET, True, start_time)
                    return value  # 存入的None与未命中区分

            if self._l2_cache:
                value = self._l2_cache.get(namespaced_key)
                if value is None and namespaced_key in getattr(self._l2_cache,'_index',{}):
                    return None  # L2存入的None命中
                if value is not None:
                    if self._l1_cache:
                        # 回填TTL不得超过L2剩余寿命,否则过期后L1续命交付陈旧
                        _rem=None
                        try:
                            _info=self._l2_cache._index.get(namespaced_key,{})
                            if _info.get('ttl') is not None:
                                _age=(datetime.now()-datetime.fromisoformat(_info['created_at'])).total_seconds()
                                _rem=timedelta(seconds=min(float(_info['ttl']),max(0.0,float(_info['ttl'])-_age))) if _age >= -60 else timedelta(seconds=0)
                        except Exception:
                            _rem=timedelta(seconds=0)
                        import copy as _c
                        try:
                            _promoted = value.copy(deep=True) if type(value).__name__ in ('DataFrame','Series') else _c.deepcopy(value)
                        except Exception:
                            _promoted = None
                        if _promoted is not None:
                            self._l1_cache.set(namespaced_key, _promoted, _rem)

                    self._update_metrics(CacheLevel.L2_DISK, CacheOperation.GET, True, start_time)
                    return value

            self._update_metrics(CacheLevel.L1_MEMORY, CacheOperation.GET, False, start_time)
            return default

        except Exception as e:
            logger.error(f"Error getting cache key {namespaced_key}: {e}")
            self._update_metrics(CacheLevel.L1_MEMORY, CacheOperation.GET, False, start_time)
            return default

    def set(self, key: str, value: Any, ttl: Optional[timedelta] = None,
            level: CacheLevel = CacheLevel.L1_MEMORY, namespace: str = None,
            group: str = None, priority: int = 5) -> bool:
        """
        设置缓存值

        Args:
            key: 缓存键
            value: 缓存值
            ttl: 生存时间
            level: 缓存级别
            namespace: 命名空间（默认使用default命名空间）
            group: 分组名称（可选）
            priority: 优先级（0-10，值越大优先级越高，默认5）
        """
        start_time = time.time()
        namespace = self._default_namespace if namespace is None else namespace
        if not _valid_cache_key(key, namespace):
            return False
        if group is not None and (not isinstance(group,str) or not group.strip()):
            return False
        if not isinstance(level, CacheLevel):
            self.last_set_degraded=True
            return False  # 无效level不写其他层冒充成功
        if level==CacheLevel.L1_MEMORY and not self._l1_cache:
            self.last_set_degraded=True; return False
        if level==CacheLevel.L2_DISK and not self._l2_cache:
            self.last_set_degraded=True; return False
        if not self._l1_cache and not self._l2_cache:
            self.last_set_degraded=True; return False
        namespaced_key = _ns_key(namespace, key)
        import math as _m
        priority = (max(0, min(10, priority)) if isinstance(priority, (int, float))
                    and not isinstance(priority, bool) and _m.isfinite(priority) else 5)
        if isinstance(ttl, (int, float)) and not isinstance(ttl, bool):
            if not _m.isfinite(ttl) or ttl<=0: return False
            ttl = timedelta(seconds=float(ttl))  # 秒数口径统一,防int TTL恒miss
        elif isinstance(ttl,timedelta) and ttl.total_seconds()<=0:
            return False
        elif ttl is not None and not isinstance(ttl, timedelta):
            logger.error(f"非法TTL类型拒绝写入: {type(ttl)}")
            return False
        if ttl is None:
            with self._namespace_lock:
                _ns = self._namespaces.get(namespace)
                if _ns is not None and _ns.default_ttl is not None:
                    ttl = _ns.default_ttl

        with self._namespace_lock:
            if namespace not in self._namespaces and len(self._namespaces)>=1024:
                return False  # 命名空间满在写入前拒绝,不留无登记幽灵值
        try:
            with self._namespace_lock:
                _ns_meta = self._namespaces.get(namespace)
                _max = _ns_meta.max_size if _ns_meta else None
            if _max and _max > 0:
                _prefix = _ns_prefix(namespace)
                _actual_ns = [k for k in self._actual_keys() if k.startswith(_prefix)]
                while namespaced_key not in _actual_ns and len(_actual_ns) >= _max:
                    _victim = sorted(_actual_ns)[0]
                    if not self.delete(_victim[len(_prefix):], namespace=namespace):
                        break
                    _actual_ns.remove(_victim)
            self._record_access_pattern(namespaced_key)
            stored = False
            self.last_set_degraded = False
            if level in (CacheLevel.L3_DISTRIBUTED, CacheLevel.L4_PERSISTENT):
                self.last_set_degraded = True  # 未实现层级降为L1+L2明示,不冒充原层级成功
                logger.warning(f"缓存层级{level}未实现,降级L1+L2: {namespaced_key}")
            if level == CacheLevel.L1_MEMORY and self._l1_cache:
                stored = bool(self._l1_cache.set(namespaced_key, value, ttl))
                if stored and self._l2_cache and namespaced_key in getattr(self._l2_cache,'_index',{}):
                    if not self._l2_cache.delete(namespaced_key):
                        self.last_set_degraded = True
                        stored = False  # 旧L2可复活,不得报全量成功
                        logger.error(f"L2旧值失效失败,L1过期后可能复活: {namespaced_key}")
                self._update_metrics(CacheLevel.L1_MEMORY, CacheOperation.SET, stored and not self.last_set_degraded, start_time)
            elif level == CacheLevel.L2_DISK and self._l2_cache:
                stored = bool(self._l2_cache.set(namespaced_key, value, ttl if ttl is not None else self._l2_config.default_ttl))
                if stored and self._l1_cache:
                    self._l1_cache.delete(namespaced_key)
                self._update_metrics(CacheLevel.L2_DISK, CacheOperation.SET, stored, start_time)
            else:
                ok1 = False
                if self._l1_cache:
                    ok1 = bool(self._l1_cache.set(namespaced_key, value, ttl))
                    stored = stored or ok1
                    self._update_metrics(CacheLevel.L1_MEMORY, CacheOperation.SET, ok1, start_time)
                if self._l2_cache:
                    l2_ttl = ttl if ttl is not None else self._l2_config.default_ttl
                    ok2 = bool(self._l2_cache.set(namespaced_key, value, l2_ttl))
                    if ok1 != ok2:
                        self.last_set_degraded = True  # 双层不一致明示,不冒充完全成功
                    stored = stored or ok2
                    self._update_metrics(CacheLevel.L2_DISK, CacheOperation.SET, ok2, start_time)

            if level in (CacheLevel.L1_MEMORY, CacheLevel.L2_DISK) and stored \
                    and ((level == CacheLevel.L1_MEMORY and not self._l1_cache)
                         or (level == CacheLevel.L2_DISK and not self._l2_cache)):
                self.last_set_degraded = True
                stored = False  # 请求层不可用只写其他层,不报请求层成功
            if stored:
                with self._namespace_lock:
                    if namespace not in self._namespaces and len(self._namespaces)>=1024:
                        self.delete(key, namespace=namespace)  # 回滚已存值
                        return False
                    if namespace not in self._namespaces:
                        self._namespaces[namespace] = NamespaceMetadata(name=namespace)
                    ns_meta = self._namespaces[namespace]
                    ns_meta.keys.add(namespaced_key)
                    if group and (group in ns_meta.groups or len(ns_meta.groups)<1024):
                        ns_meta.groups[group].add(namespaced_key)
                with self._service_lock:
                    self._priority_queue[priority].add(namespaced_key)
            if not stored:
                # 失败set回滚新值,不留可读残留(旧L2值保留)
                try:
                    if self._l1_cache: self._l1_cache.delete(namespaced_key)
                except Exception: pass
            return stored

        except Exception as e:
            try:
                if self._l1_cache: self._l1_cache.delete(namespaced_key)
            except Exception: pass
            logger.error(f"Error setting cache key {namespaced_key}: {e}")
            self._update_metrics(level, CacheOperation.SET, False, start_time)
            return False

    def delete(self, key: str, namespace: str = None) -> bool:
        """
        删除缓存值

        Args:
            key: 缓存键
            namespace: 命名空间（默认使用default命名空间）

        Returns:
            是否删除成功
        """
        start_time = time.time()
        namespace = self._default_namespace if namespace is None else namespace
        if not _valid_cache_key(key, namespace):
            return False
        namespaced_key = _ns_key(namespace, key)
        success = False

        try:
            # 任一层残留都会复活:存在过的层必须删成功才算成功
            _failed = False
            if self._l1_cache:
                _present = namespaced_key in getattr(self._l1_cache, '_cache', {})
                l1_success = self._l1_cache.delete(namespaced_key)
                success = success or l1_success
                if _present and not l1_success:
                    _failed = True
                self._update_metrics(CacheLevel.L1_MEMORY, CacheOperation.DELETE, l1_success, start_time)

            if self._l2_cache:
                _present = namespaced_key in getattr(self._l2_cache, '_index', {})
                l2_success = self._l2_cache.delete(namespaced_key)
                success = success or l2_success
                if _present and not l2_success:
                    _failed = True
                self._update_metrics(CacheLevel.L2_DISK, CacheOperation.DELETE, l2_success, start_time)

            if _failed:
                logger.error(f"缓存删除部分失败,保留登记防复活: {namespaced_key}")
                return False
            with self._namespace_lock:
                if namespace in self._namespaces:
                    ns_meta = self._namespaces[namespace]
                    ns_meta.keys.discard(namespaced_key)
                    for group_keys in ns_meta.groups.values():
                        group_keys.discard(namespaced_key)
            with self._service_lock:
                for _pq in self._priority_queue.values():
                    _pq.discard(namespaced_key)

            return success

        except Exception as e:
            logger.error(f"Error deleting cache key {namespaced_key}: {e}")
            return False

    def clear(self, level: Optional[CacheLevel] = None) -> bool:
        """
        清空缓存

        Args:
            level: 缓存级别，None表示清空所有级别
        """
        start_time = time.time()
        _ok = True
        if level is not None and not isinstance(level, CacheLevel):
            return False
        if level==CacheLevel.L1_MEMORY and not self._l1_cache:
            return False
        if level==CacheLevel.L2_DISK and not self._l2_cache:
            return False
        if level is None and not self._l1_cache and not self._l2_cache:
            return False
        try:
            if level is None or level == CacheLevel.L1_MEMORY:
                if self._l1_cache:
                    self._l1_cache.clear()
                    self._update_metrics(CacheLevel.L1_MEMORY, CacheOperation.CLEAR, True, start_time)
            if level is None or level == CacheLevel.L2_DISK:
                if self._l2_cache:
                    _ok = bool(self._l2_cache.clear()) and _ok
                    self._update_metrics(CacheLevel.L2_DISK, CacheOperation.CLEAR, _ok, start_time)
            if level is None and _ok:
                with self._pattern_lock:
                    self._access_patterns.clear(); self._hot_keys.clear(); self._cold_keys.clear()
                # 命名空间/优先级登记与实际键对账:全清后不得留幻影登记
                with self._namespace_lock:
                    self._namespaces.clear()
                with self._service_lock:
                    for _pq in self._priority_queue.values(): _pq.clear()
            return _ok
        except Exception as e:
            logger.error(f"Error clearing cache: {e}")
            return False

    def exists(self, key: str, namespace: str = None) -> bool:
        """
        检查缓存键是否存在

        Args:
            key: 缓存键

        Returns:
            是否存在
        """
        namespace = self._default_namespace if namespace is None else namespace
        if not _valid_cache_key(key, namespace):
            return False
        _sentinel=object()
        return self.get(key, default=_sentinel, namespace=namespace) is not _sentinel

    def get_size(self, level: Optional[CacheLevel] = None) -> int:
        """
        获取缓存大小

        Args:
            level: 缓存级别

        Returns:
            缓存条目数量
        """
        try:
            if level == CacheLevel.L1_MEMORY and self._l1_cache:
                return self._l1_cache.get_stats().entry_count
            elif level == CacheLevel.L2_DISK and self._l2_cache:
                return self._l2_cache.get_stats().entry_count
            else:
                # 返回总数
                total = 0
                if self._l1_cache:
                    total += self._l1_cache.get_stats().entry_count
                if self._l2_cache:
                    total += self._l2_cache.get_stats().entry_count
                return total

        except Exception as e:
            logger.error(f"Error getting cache size: {e}")
            return None  # 未知不冒充空缓存

    def get_stats(self, level: Optional[CacheLevel] = None) -> Dict[str, Any]:
        """
        获取缓存统计信息

        Args:
            level: 缓存级别

        Returns:
            统计信息
        """
        try:
            stats = {}

            if level is None or level == CacheLevel.L1_MEMORY:
                if self._l1_cache:
                    l1_stats = self._l1_cache.get_stats()
                    stats["l1_memory"] = {
                        "hits": l1_stats.hits,
                        "misses": l1_stats.misses,
                        "hit_rate": l1_stats.hit_rate,
                        "sets": l1_stats.sets,
                        "deletes": l1_stats.deletes,
                        "evictions": l1_stats.evictions,
                        "entry_count": l1_stats.entry_count,
                        "total_size": l1_stats.total_size
                    }

            if level is None or level == CacheLevel.L2_DISK:
                if self._l2_cache:
                    l2_stats = self._l2_cache.get_stats()
                    stats["l2_disk"] = {
                        "hits": l2_stats.hits,
                        "misses": l2_stats.misses,
                        "hit_rate": l2_stats.hit_rate,
                        "sets": l2_stats.sets,
                        "deletes": l2_stats.deletes,
                        "evictions": l2_stats.evictions,
                        "entry_count": l2_stats.entry_count,
                        "total_size": l2_stats.total_size
                    }

            stats["max_cache_size"] = (self._l1_config.max_size + self._l2_config.max_size
                                       if level is None else
                                       (self._l1_config.max_size if level == CacheLevel.L1_MEMORY
                                        else self._l2_config.max_size))
            # 添加访问模式统计
            if level is None:
                with self._pattern_lock:
                    stats["access_patterns"] = {
                        "hot_keys_count": len(self._hot_keys),
                        "cold_keys_count": len(self._cold_keys),
                        "tracked_keys": len(self._access_patterns)
                    }

            return stats

        except Exception as e:
            logger.error(f"Error getting cache stats: {e}")
            return {'error': str(e), 'degraded': True}

    def get_hot_keys(self, limit: int = 10) -> List[str]:
        """获取热键列表"""
        with self._pattern_lock:
            # 按访问频率排序
            key_frequencies = {}
            for key, access_times in self._access_patterns.items():
                key_frequencies[key] = len(access_times)

            sorted_keys = sorted(key_frequencies.items(), key=lambda x: x[1], reverse=True)
            return [key for key, freq in sorted_keys[:(limit if isinstance(limit,int) and not isinstance(limit,bool) and limit>0 else 0)]]

    def get_cold_keys(self, limit: int = 10) -> List[str]:
        """获取冷键列表"""
        with self._pattern_lock:
            # 按访问频率排序（升序）
            key_frequencies = {}
            for key, access_times in self._access_patterns.items():
                key_frequencies[key] = len(access_times)

            sorted_keys = sorted(key_frequencies.items(), key=lambda x: x[1])
            return [key for key, freq in sorted_keys[:(limit if isinstance(limit,int) and not isinstance(limit,bool) and limit>0 else 0)]]

    def _record_access_pattern(self, key: str) -> None:
        """记录访问模式"""
        if not self._config["enable_access_pattern_analysis"]:
            return

        try:
            with self._pattern_lock:
                current_time = datetime.now()
                if key not in self._access_patterns and len(self._access_patterns) >= 10000:
                    _oldest = next(iter(self._access_patterns))
                    del self._access_patterns[_oldest]
                    self._hot_keys.discard(_oldest); self._cold_keys.discard(_oldest)
                # 单键 deque 上限1000 + 队首过期清理,不全表过滤(O(n^2)热点)
                _dq = self._access_patterns[key]
                if getattr(_dq, 'maxlen', None) != 1000:
                    from collections import deque as _dq_cls
                    _dq = self._access_patterns[key] = _dq_cls(_dq, maxlen=1000)
                _dq.append(current_time)
                one_hour_ago = current_time - timedelta(hours=1)
                while _dq and _dq[0] <= one_hour_ago:
                    _dq.popleft()

                # 更新热键和冷键集合
                access_count = len(self._access_patterns[key])

                if access_count >= self._config["hot_key_threshold"]:
                    self._hot_keys.add(key)
                    self._cold_keys.discard(key)
                elif access_count <= self._config["cold_key_threshold"]:
                    self._cold_keys.add(key)
                    self._hot_keys.discard(key)

        except Exception as e:
            logger.error(f"Error recording access pattern for {key}: {e}")

    def _update_metrics(self, level: CacheLevel, operation: CacheOperation,
                        success: bool, start_time: float) -> None:
        """更新指标"""
        try:
            with self._service_lock:
                metrics = self._level_metrics[level]
                execution_time = time.time() - start_time

                # 更新平均访问时间
                if metrics.avg_access_time == 0:
                    metrics.avg_access_time = execution_time
                else:
                    metrics.avg_access_time = (metrics.avg_access_time + execution_time) / 2

                metrics.last_update = datetime.now()
                metrics.operation_count += 1
                if operation == CacheOperation.GET:
                    if success: metrics.stats.hits += 1
                    else: metrics.stats.misses += 1
                elif operation == CacheOperation.SET and success:
                    metrics.stats.sets += 1
                elif operation == CacheOperation.DELETE and success:
                    metrics.stats.deletes += 1
                elif operation == CacheOperation.CLEAR and success:
                    metrics.stats.clears += 1
                if not success:
                    metrics.error_count += 1

                # 记录操作历史
                self._operation_history.append({
                    "level": level.value,
                    "operation": operation.value,
                    "success": success,
                    "execution_time": execution_time,
                    "timestamp": datetime.now().isoformat()
                })

        except Exception as e:
            logger.error(f"Error updating metrics: {e}")

    def _cleanup_loop(self) -> None:
        """清理循环"""
        while not self._shutdown_event.is_set():
            try:
                self._perform_cleanup()
                self._shutdown_event.wait(self._config["cleanup_interval"])
            except Exception as e:
                logger.error(f"Error in cleanup loop: {e}")
                self._shutdown_event.wait(60)

    def _pattern_analysis_loop(self) -> None:
        """模式分析循环"""
        while not self._shutdown_event.is_set():
            try:
                self._analyze_access_patterns()
                self._shutdown_event.wait(self._config["pattern_analysis_interval"])
            except Exception as e:
                logger.error(f"Error in pattern analysis loop: {e}")
                self._shutdown_event.wait(60)

    def _persistence_loop(self) -> None:
        """持久化循环"""
        while not self._shutdown_event.is_set():
            try:
                self._perform_persistence()
                self._shutdown_event.wait(self._config["persistence_interval"])
            except Exception as e:
                logger.error(f"Error in persistence loop: {e}")
                self._shutdown_event.wait(60)


    def _actual_keys(self):
        _actual = set()
        if self._l1_cache:
            _actual |= set(getattr(self._l1_cache, '_cache', {}) or {})
        if self._l2_cache:
            _actual |= set(getattr(self._l2_cache, '_index', {}) or {})
        return _actual

    def _reconcile_registry(self):
        """登记表对账(迭代102): 自然过期/驱逐后幽灵键摘除,统计不虚高。"""
        if not self._l1_cache and not self._l2_cache:
            return
        _actual = self._actual_keys()
        with self._namespace_lock:
            for _ns in self._namespaces.values():
                _ns.keys &= _actual
                for _g in list(_ns.groups):
                    _ns.groups[_g] &= _actual
                    if not _ns.groups[_g]:
                        del _ns.groups[_g]
        with self._service_lock:
            for _pr in list(self._priority_queue):
                self._priority_queue[_pr] &= _actual

    def _perform_cleanup(self) -> None:
        """执行清理"""
        try:
            cleaned_l1 = 0
            cleaned_l2 = 0

            if self._l1_cache:
                cleaned_l1 = self._l1_cache.cleanup_expired()

            if self._l2_cache:
                cleaned_l2 = self._l2_cache.cleanup_expired()

            self._reconcile_registry()
            if cleaned_l1 > 0 or cleaned_l2 > 0:
                logger.debug(f"Cleaned up {cleaned_l1} L1 entries and {cleaned_l2} L2 entries")

            self._last_cleanup = datetime.now()

            # 清理旧的访问模式
            with self._pattern_lock:
                one_hour_ago = datetime.now() - timedelta(hours=1)
                keys_to_remove = []

                for key, access_times in self._access_patterns.items():
                    # 过滤掉旧的访问记录
                    recent_accesses = [t for t in access_times if t > one_hour_ago]

                    if not recent_accesses:
                        keys_to_remove.append(key)
                    else:
                        from collections import deque as _dq
                        self._access_patterns[key] = _dq(recent_accesses, maxlen=1000)

                for key in keys_to_remove:
                    del self._access_patterns[key]
                    self._hot_keys.discard(key)
                    self._cold_keys.discard(key)

        except Exception as e:
            logger.error(f"Cleanup operation failed: {e}")

    def _analyze_access_patterns(self) -> None:
        """分析访问模式"""
        try:
            with self._pattern_lock:
                # 分析热键和冷键
                hot_keys = set()
                cold_keys = set()

                for key, access_times in self._access_patterns.items():
                    access_count = len(access_times)

                    if access_count >= self._config["hot_key_threshold"]:
                        hot_keys.add(key)
                    elif access_count <= self._config["cold_key_threshold"]:
                        cold_keys.add(key)

                self._hot_keys = hot_keys
                self._cold_keys = cold_keys

                self._last_pattern_analysis = datetime.now()

                logger.debug(f"Pattern analysis: {len(hot_keys)} hot keys, {len(cold_keys)} cold keys")

        except Exception as e:
            logger.error(f"Pattern analysis failed: {e}")

    def _perform_persistence(self) -> None:
        """执行持久化"""
        try:
            # L2缓存的索引会自动持久化，这里主要是触发清理和压缩
            if self._l2_cache:
                # 触发磁盘缓存的内部维护
                pass

        except Exception as e:
            logger.error(f"Persistence operation failed: {e}")

    def _do_health_check(self) -> Dict[str, Any]:
        """执行健康检查"""
        try:
            l1_healthy = False
            l2_healthy = False

            import uuid as _uuid
            _probe=_uuid.uuid4().hex
            # 测试L1缓存(唯一键不覆盖用户数据)
            if self._l1_cache:
                try:
                    test_key = f"__health_check_l1_{_probe}__"
                    self._l1_cache.set(test_key, "test")
                    result = self._l1_cache.get(test_key)
                    self._l1_cache.delete(test_key)
                    l1_healthy = (result == "test")
                except Exception:
                    l1_healthy = False

            # 测试L2缓存
            if self._l2_cache:
                try:
                    test_key = f"__health_check_l2_{_probe}__"
                    self._l2_cache.set(test_key, "test")
                    result = self._l2_cache.get(test_key)
                    self._l2_cache.delete(test_key)
                    l2_healthy = (result == "test")
                except Exception:
                    l2_healthy = False

            stats = self.get_stats()

            _configured=[h for h,c in ((l1_healthy,self._l1_cache),(l2_healthy,self._l2_cache)) if c]
            return {
                "status": ("healthy" if _configured and all(_configured) else "degraded" if any(_configured) else "unhealthy"),
                "assessed": bool(_configured),
                "l1_cache_healthy": l1_healthy,
                "l2_cache_healthy": l2_healthy,
                "l1_cache_size": stats.get("l1_memory", {}).get("entry_count", 0),
                "l2_cache_size": stats.get("l2_disk", {}).get("entry_count", 0),
                "hot_keys_count": len(self._hot_keys),
                "cold_keys_count": len(self._cold_keys),
                "uptime_seconds": (datetime.now() - self._start_time).total_seconds()
            }

        except Exception as e:
            return {"status": "error", "error": str(e)}

    def _do_dispose(self) -> None:
        """清理资源"""
        try:
            logger.info("Disposing CacheService resources...")

            # 执行最后一次持久化
            self._perform_persistence()

            # 清理缓存
            if self._l1_cache:
                self._l1_cache.clear()

            # L2持久缓存停机保留,不主动清空(清缓存走显式运维动作)
            if self._l2_cache:
                if self._l2_cache._save_index() is False: raise RuntimeError('L2缓存索引落盘失败')

            # 清理访问模式
            with self._pattern_lock:
                self._access_patterns.clear()
                self._hot_keys.clear()
                self._cold_keys.clear()

            _ex=getattr(self,'_data_executor',None)
            if _ex is not None: _ex.shutdown(wait=True)
            self._bg_started=False
            logger.info("CacheService disposed successfully")

        except Exception as e:
            logger.error(f"Error disposing CacheService: {e}")
            raise  # 释放失败上抛,基类不置终态可重试

    @property
    def metrics(self) -> Dict[str, Any]:
        """返回缓存服务指标的字典表示"""
        combined_metrics = {
            'total_hits': 0,
            'total_misses': 0,
            'total_sets': 0,
            'total_deletes': 0,
            'total_size': 0,
            'level_metrics': {}
        }

        for level, cache_metrics in self._level_metrics.items():
            level_name = level.value
            combined_metrics['level_metrics'][level_name] = {
                'hits': cache_metrics.stats.hits,
                'misses': cache_metrics.stats.misses,
                'sets': cache_metrics.stats.sets,
                'deletes': cache_metrics.stats.deletes,
                'size': cache_metrics.stats.total_size,
                'evictions': cache_metrics.stats.evictions,
                'avg_access_time': cache_metrics.avg_access_time,
                'peak_memory_usage': cache_metrics.peak_memory_usage
            }
            combined_metrics['total_hits'] += cache_metrics.stats.hits
            combined_metrics['total_misses'] += cache_metrics.stats.misses
            combined_metrics['total_sets'] += cache_metrics.stats.sets
            combined_metrics['total_deletes'] += cache_metrics.stats.deletes
            combined_metrics['total_size'] += cache_metrics.stats.total_size

        return combined_metrics

    def create_namespace(self, name: str, max_size: Optional[int] = None,
                         default_ttl: Optional[timedelta] = None,
                         priority: int = 5, description: str = "") -> bool:
        """
        创建命名空间

        Args:
            name: 命名空间名称
            max_size: 最大缓存条目数（可选）
            default_ttl: 默认TTL（可选）
            priority: 命名空间优先级（0-10）
            description: 命名空间描述

        Returns:
            是否创建成功
        """
        try:
            import math as _m
            if not isinstance(name, str) or not name.strip() or len(name) > 128:
                return False
            if max_size is not None and (isinstance(max_size, bool) or not isinstance(max_size, int) or max_size <= 0):
                return False
            if default_ttl is not None and (not isinstance(default_ttl, timedelta) or default_ttl.total_seconds() <= 0):
                return False
            with self._namespace_lock:
                if name in self._namespaces:
                    logger.warning(f"Namespace '{name}' already exists")
                    return False
                if len(self._namespaces) >= 1024:
                    logger.warning("命名空间已达1024上限,拒绝创建")
                    return False

                self._namespaces[name] = NamespaceMetadata(
                    name=name,
                    max_size=max_size,
                    default_ttl=default_ttl,
                    priority=(max(0, min(10, priority))
                              if isinstance(priority, (int, float))
                              and not isinstance(priority, bool)
                              and __import__('math').isfinite(priority) else 5),
                    description=description
                )

                logger.info(f"Created namespace '{name}' with priority {priority}")
                return True

        except Exception as e:
            logger.error(f"Error creating namespace '{name}': {e}")
            return False

    async def create_cache(self, name: str,
                           config: Optional[CacheConfig] = None) -> "_AsyncNamespaceCache":
        """创建命名空间缓存适配对象 (R241-P2-A, Hybrid 缓存恢复)

        Why: Hybrid 引擎 _initialize_caches (hybrid_recommendation_engine.py L590-626)
             期望 async 缓存对象 (get/set/delete/clear/get_keys); 此前 CacheService 仅有
             同步 create_namespace API → HVD-240-P1-001 降级为无缓存模式
        Fix: 复用 create_namespace 注册命名空间 + 返回 _AsyncNamespaceCache 适配对象;
             同名重复调用幂等 (namespace 已存在仅 warning, 仍返回适配对象)
        TDD: tests/test_r241_p0c_dispose_chains_tools_cache.py T15
        """
        if not isinstance(name,str) or not name.strip() or len(name)>128:
            raise ValueError(f'命名空间名非法: {name!r}')
        if config is not None and not isinstance(config, CacheConfig):
            raise TypeError('config须CacheConfig')
        if config is None:
            config = self._l1_config
        _created=self.create_namespace(
            name,
            max_size=getattr(config, "max_size", None),
            default_ttl=getattr(config, "default_ttl", None),
            priority=5,
            description="R241-P2-A async namespace cache",
        )
        with self._namespace_lock:
            if name not in self._namespaces:
                raise ValueError(f'命名空间创建失败: {name}')
            if not _created:
                # 已存在:应用新config,不静默忽略
                _meta=self._namespaces[name]
                if getattr(config,'max_size',None) is not None:
                    _meta.max_size=config.max_size
                if getattr(config,'default_ttl',None) is not None:
                    _meta.default_ttl=config.default_ttl
        return _AsyncNamespaceCache(name, self)

    def get_namespace_keys(self, name: str) -> List[str]:
        """获取命名空间内所有原始缓存键 (去 namespace 前缀, R241-P2-A)

        Why: Hybrid 引擎 get_keys 消费点 (L1504-1533) 用原始 key 做 pattern 匹配
             与 delete; 内部 _namespaces[name].keys 存的是 "ns:key" 复合键 → 需去前缀
        TDD: tests/test_r241_p0c_dispose_chains_tools_cache.py T16
        """
        try:
            with self._namespace_lock:
                _prefix = _ns_prefix(name)
                _actual = set()
                if self._l1_cache:
                    _actual |= {k for k in getattr(self._l1_cache, '_cache', {}) if k.startswith(_prefix)}
                if self._l2_cache:
                    _actual |= {k for k in getattr(self._l2_cache, '_index', {}) if k.startswith(_prefix)}
                if name in self._namespaces:
                    self._namespaces[name].keys &= _actual  # 幽灵键摘除
                result = []
                for ns_key in _actual:
                    original = ns_key[len(_prefix):] if ns_key.startswith(_prefix) else ns_key
                    result.append(original)
                return result
        except Exception as e:
            logger.error(f"Error getting namespace keys for '{name}': {e}")
            return []

    def delete_namespace(self, name: str) -> bool:
        """
        删除命名空间及其所有缓存条目

        Args:
            name: 命名空间名称

        Returns:
            是否删除成功
        """
        try:
            if name == self._default_namespace:
                logger.warning("Cannot delete default namespace")
                return False

            with self._namespace_lock:
                _prefix = _ns_prefix(name)
                _actual = set()
                if self._l1_cache:
                    _actual |= {k for k in getattr(self._l1_cache, '_cache', {}) if k.startswith(_prefix)}
                if self._l2_cache:
                    _actual |= {k for k in getattr(self._l2_cache, '_index', {}) if k.startswith(_prefix)}
                if name not in self._namespaces and not _actual:
                    return False
                if name not in self._namespaces:
                    self._namespaces[name] = NamespaceMetadata(name=name)
                ns_meta = self._namespaces[name]
                ns_meta.keys |= _actual

                _failed = []
                for key in list(ns_meta.keys):
                    _present = (self._l1_cache and key in getattr(self._l1_cache, '_cache', {})) or \
                               (self._l2_cache and key in getattr(self._l2_cache, '_index', {}))
                    _ok = True
                    if self._l1_cache and key in getattr(self._l1_cache, '_cache', {}):
                        _ok = bool(self._l1_cache.delete(key)) and _ok
                    if self._l2_cache and key in getattr(self._l2_cache, '_index', {}):
                        _ok = bool(self._l2_cache.delete(key)) and _ok
                    if _present and not _ok:
                        _failed.append(key)
                if _failed:
                    logger.error(f"命名空间{name}部分删除失败保留登记防复活:{_failed}")
                    return False
                del self._namespaces[name]

                logger.info(f"Deleted namespace '{name}' with {len(ns_meta.keys)} keys")
                return True

        except Exception as e:
            logger.error(f"Error deleting namespace '{name}': {e}")
            return False

    def get_namespace_stats(self, name: str) -> Dict[str, Any]:
        """
        获取命名空间统计信息

        Args:
            name: 命名空间名称

        Returns:
            统计信息
        """
        try:
            with self._namespace_lock:
                if name not in self._namespaces:
                    return {}

                ns_meta = self._namespaces[name]

                return {
                    "name": ns_meta.name,
                    "created_at": ns_meta.created_at.isoformat(),
                    "key_count": len([k for k in self._actual_keys() if k.startswith(_ns_prefix(name))]),
                    "group_count": len(ns_meta.groups),
                    "groups": {g: len(keys) for g, keys in ns_meta.groups.items()},
                    "priority": ns_meta.priority,
                    "max_size": ns_meta.max_size,
                    "description": ns_meta.description
                }

        except Exception as e:
            logger.error(f"Error getting namespace stats for '{name}': {e}")
            return {'error': str(e), 'degraded': True}

    def list_namespaces(self) -> List[str]:
        """
        列出所有命名空间

        Returns:
            命名空间名称列表
        """
        with self._namespace_lock:
            return list(self._namespaces.keys())

    def clear_namespace(self, name: str) -> int:
        """
        清空命名空间中的所有缓存

        Args:
            name: 命名空间名称

        Returns:
            清除的条目数
        """
        if not isinstance(name,str) or not name.strip():
            return -1
        try:
            with self._namespace_lock:
                # 重启后登记表为空但L2实际键仍在:按前缀扫实际键,不报0假清空
                _prefix = _ns_prefix(name)
                _actual = set()
                if self._l1_cache:
                    _actual |= {k for k in getattr(self._l1_cache, '_cache', {}) if k.startswith(_prefix)}
                if self._l2_cache:
                    _actual |= {k for k in getattr(self._l2_cache, '_index', {}) if k.startswith(_prefix)}
                if name not in self._namespaces:
                    if not _actual:
                        return 0
                    self._namespaces[name] = NamespaceMetadata(name=name)
                ns_meta = self._namespaces[name]
                ns_meta.keys |= _actual
                cleared_count = 0

                _failed = []
                for key in list(ns_meta.keys):
                    _present = (self._l1_cache and key in getattr(self._l1_cache, '_cache', {})) or \
                               (self._l2_cache and key in getattr(self._l2_cache, '_index', {}))
                    _ok = True
                    if self._l1_cache and key in getattr(self._l1_cache, '_cache', {}):
                        _ok = bool(self._l1_cache.delete(key)) and _ok
                    if self._l2_cache and key in getattr(self._l2_cache, '_index', {}):
                        _ok = bool(self._l2_cache.delete(key)) and _ok
                    if _present and not _ok:
                        _failed.append(key)
                    elif _present:
                        cleared_count += 1
                if _failed:
                    ns_meta.keys.intersection_update(_failed)
                    for group_keys in ns_meta.groups.values():
                        group_keys.intersection_update(_failed)
                    logger.error(f"命名空间{name}部分清空失败保留登记:{_failed}")
                    return -1
                ns_meta.keys.clear()
                for group_keys in ns_meta.groups.values():
                    group_keys.clear()

                logger.info(f"Cleared {cleared_count} entries from namespace '{name}'")
                return cleared_count

        except Exception as e:
            logger.error(f"Error clearing namespace '{name}': {e}")
            return -1  # 失败与空命名空间(0)区分,调用方不得报成功

    def get_by_group(self, namespace: str, group: str) -> Dict[str, Any]:
        """
        获取分组中的所有缓存条目

        Args:
            namespace: 命名空间
            group: 分组名称

        Returns:
            键值对字典
        """
        try:
            with self._namespace_lock:
                if namespace not in self._namespaces:
                    return {}

                ns_meta = self._namespaces[namespace]
                if group not in ns_meta.groups:
                    return {}

                result = {}
                for namespaced_key in ns_meta.groups[group]:
                    value = None
                    if self._l1_cache:
                        value = self._l1_cache.get(namespaced_key)
                    if value is None and self._l2_cache:
                        value = self._l2_cache.get(namespaced_key)

                    if value is not None:
                        original_key = namespaced_key[len(_ns_prefix(namespace)):] if namespaced_key.startswith(_ns_prefix(namespace)) else namespaced_key
                        result[original_key] = value

                return result

        except Exception as e:
            logger.error(f"Error getting group '{group}' from namespace '{namespace}': {e}")
            return {}

    def clear_group(self, namespace: str, group: str) -> int:
        """
        清空分组中的所有缓存

        Args:
            namespace: 命名空间
            group: 分组名称

        Returns:
            清除的条目数
        """
        try:
            with self._namespace_lock:
                if namespace not in self._namespaces:
                    return 0

                ns_meta = self._namespaces[namespace]
                if group not in ns_meta.groups:
                    return 0

                cleared_count = 0
                _failed = []
                for namespaced_key in list(ns_meta.groups[group]):
                    _present = (self._l1_cache and namespaced_key in getattr(self._l1_cache, '_cache', {})) or \
                               (self._l2_cache and namespaced_key in getattr(self._l2_cache, '_index', {}))
                    _ok = True
                    if self._l1_cache and namespaced_key in getattr(self._l1_cache, '_cache', {}):
                        _ok = bool(self._l1_cache.delete(namespaced_key)) and _ok
                    if self._l2_cache and namespaced_key in getattr(self._l2_cache, '_index', {}):
                        _ok = bool(self._l2_cache.delete(namespaced_key)) and _ok
                    if _present and not _ok:
                        _failed.append(namespaced_key)
                    else:
                        ns_meta.keys.discard(namespaced_key)
                        if _present:
                            cleared_count += 1
                if _failed:
                    ns_meta.groups[group].intersection_update(_failed)
                    logger.error(f"分组{group}部分清空失败保留登记:{_failed}")
                    return -1
                ns_meta.groups[group].clear()

                logger.info(f"Cleared {cleared_count} entries from group '{group}' in namespace '{namespace}'")
                return cleared_count

        except Exception as e:
            logger.error(f"Error clearing group '{group}' from namespace '{namespace}': {e}")
            return -1

    def evict_by_priority(self, min_priority: int = 0, max_priority: int = 5) -> int:
        """
        按优先级驱逐缓存条目

        Args:
            min_priority: 最小优先级（包含）
            max_priority: 最大优先级（包含）

        Returns:
            驱逐的条目数
        """
        try:
            evicted_count = 0

            with self._service_lock:
                for priority in range(min_priority, max_priority + 1):
                    if priority not in self._priority_queue:
                        continue

                    _failed = []
                    for namespaced_key in list(self._priority_queue[priority]):
                        _present = (self._l1_cache and namespaced_key in getattr(self._l1_cache, '_cache', {})) or \
                                   (self._l2_cache and namespaced_key in getattr(self._l2_cache, '_index', {}))
                        _ok = True
                        if self._l1_cache and namespaced_key in getattr(self._l1_cache, '_cache', {}):
                            _ok = bool(self._l1_cache.delete(namespaced_key)) and _ok
                        if self._l2_cache and namespaced_key in getattr(self._l2_cache, '_index', {}):
                            _ok = bool(self._l2_cache.delete(namespaced_key)) and _ok
                        if _present and not _ok:
                            _failed.append(namespaced_key)
                        elif _present:
                            evicted_count += 1
                    self._priority_queue[priority] = set(_failed)

            logger.info(f"Evicted {evicted_count} entries with priority {min_priority}-{max_priority}")
            return evicted_count

        except Exception as e:
            logger.error(f"Error evicting by priority: {e}")
            return -1

    def get_unified_stats(self) -> Dict[str, Any]:
        """
        获取统一缓存统计信息（包含命名空间信息）

        Returns:
            统一统计信息
        """
        try:
            base_stats = self.get_stats()

            with self._namespace_lock:
                namespace_stats = {}
                for name, ns_meta in self._namespaces.items():
                    namespace_stats[name] = {
                        "key_count": len(ns_meta.keys),
                        "group_count": len(ns_meta.groups),
                        "priority": ns_meta.priority,
                        "created_at": ns_meta.created_at.isoformat()
                    }

            base_stats["namespaces"] = namespace_stats
            base_stats["namespace_count"] = len(self._namespaces)

            priority_distribution = {}
            with self._service_lock:
                for priority, keys in self._priority_queue.items():
                    if keys:
                        priority_distribution[priority] = len(keys)
            base_stats["priority_distribution"] = priority_distribution

            return base_stats

        except Exception as e:
            logger.error(f"Error getting unified stats: {e}")
            return {'error': str(e), 'degraded': True}

    def get_optimization_recommendations(self) -> List[Dict[str, Any]]:
        """
        获取缓存优化建议

        Returns:
            优化建议列表
        """
        recommendations = []

        try:
            stats = self.get_stats()
            _hits=sum(stats.get(k,{}).get('hits',0) for k in ('l1_memory','l2_disk'))
            _miss=sum(stats.get(k,{}).get('misses',0) for k in ('l1_memory','l2_disk'))
            hit_rate = (_hits/(_hits+_miss)) if (_hits+_miss)>0 else None

            if hit_rate is not None and hit_rate < 0.6:
                recommendations.append({
                    "type": "resize",
                    "description": "命中率较低，建议增加缓存容量",
                    "impact_score": 1.0 - hit_rate,
                    "implementation_cost": "low"
                })

            if len(self._hot_keys) > 0 and len(self._cold_keys) > 0:
                recommendations.append({
                    "type": "cleanup",
                    "description": f"发现 {len(self._cold_keys)} 个冷键，建议清理释放空间",
                    "impact_score": 0.5,
                    "implementation_cost": "low"
                })

            _actual=self._actual_keys()
            for ns_name, ns_meta in self._namespaces.items():
                _cnt=len([k for k in _actual if k.startswith(_ns_prefix(ns_name))])
                if ns_meta.max_size and _cnt >= ns_meta.max_size * 0.9:
                    recommendations.append({
                        "type": "resize",
                        "description": f"命名空间 '{ns_name}' 容量接近上限",
                        "impact_score": 0.7,
                        "implementation_cost": "medium"
                    })

        except Exception as e:
            logger.error(f"Error generating recommendations: {e}")

        return recommendations

    def get_statistics(self) -> Dict[str, Any]:
        """
        获取缓存统计信息（向后兼容接口）

        Returns:
            包含 utilization 等字段的统计信息字典
        """
        try:
            stats = self.get_stats()
            l1_stats = stats.get('l1_memory', {})
            l2_stats = stats.get('l2_disk', {})

            total_hits = l1_stats.get('hits', 0) + l2_stats.get('hits', 0)
            total_misses = l1_stats.get('misses', 0) + l2_stats.get('misses', 0)
            total_requests = total_hits + total_misses

            hit_rate = (total_hits / total_requests) if total_requests > 0 else None  # 零请求命中率未知
            entry_count = l1_stats.get('entry_count', 0) + l2_stats.get('entry_count', 0)
            max_size = self._l1_config.max_size + self._l2_config.max_size

            return {
                'utilization': (entry_count / max_size) if max_size > 0 else 0,
                'hit_rate': hit_rate,
                'total_hits': total_hits,
                'total_misses': total_misses,
                'entry_count': entry_count,
                'l1_entry_count': l1_stats.get('entry_count', 0),
                'l2_entry_count': l2_stats.get('entry_count', 0),
                'l1_hit_rate': l1_stats.get('hit_rate', 0),
                'l2_hit_rate': l2_stats.get('hit_rate', 0),
                'namespace_count': len(self._namespaces)
            }

        except Exception as e:
            logger.error(f"Error getting statistics: {e}")
            return {
                'utilization': None, 'hit_rate': None, 'total_hits': None,
                'total_misses': None, 'entry_count': None,
                'assessed': False, 'error': str(e),
            }

    def load_config_from_db(self, config_name: str = 'default') -> bool:
        """从数据库加载配置"""
        try:
            from db.models.cache_config_models import CacheConfigManager
            config_manager = CacheConfigManager()
            config = config_manager.get_config(config_name)
            
            if config:
                _ms = config.get('max_size', 5000)
                if isinstance(_ms,bool) or not isinstance(_ms,int) or _ms<=0:
                    logger.error(f"DB缓存配置max_size非法拒绝应用: {_ms!r}")
                    return False
                self._l1_config.max_size = _ms
                if self._l2_config is not None:
                    self._l2_config.max_size = _ms
                if not self._shrink_caches():
                    return False
                
                logger.info(f"已从数据库加载缓存配置: {config_name}")
                return True
            return False
        except Exception as e:
            logger.error(f"从数据库加载配置失败: {e}")
            return False

    def save_config_to_db(self, config_name: str = 'default', changed_by: str = "user") -> bool:
        """保存配置到数据库"""
        try:
            from db.models.cache_config_models import CacheConfigManager
            config_manager = CacheConfigManager()
            
            config = {
                'strategy': self._l1_config.strategy.name if hasattr(self._l1_config.strategy, 'name') else 'LRU',
                'max_size': self._l1_config.max_size,
                'max_memory_mb': self._l1_config.max_memory_mb,
                'max_disk_mb': self._l2_config.max_size,
                'default_ttl_minutes': int(self._l1_config.default_ttl.total_seconds() / 60) if self._l1_config.default_ttl else 30,
                'cleanup_interval_minutes': 10,
                'enable_compression': False,
                'enable_statistics': True,
                'enable_adaptive': True,
                'hit_rate_threshold': 0.7,
                'adjustment_interval': 300
            }
            
            result = config_manager.save_config(config, config_name, changed_by)
            if result:
                logger.info(f"缓存配置已保存到数据库: {config_name}")
            return result
        except Exception as e:
            logger.error(f"保存配置到数据库失败: {e}")
            return False

    def _shrink_caches(self) -> bool:
        """缩容真删除:L1扣字节统计,L2删索引+文件;失败不报成功。"""
        _ok=True
        for _cache,_cfg in ((self._l1_cache,self._l1_config),(self._l2_cache,self._l2_config)):
            if _cache is None or _cfg is None: continue
            _store=getattr(_cache,'_cache',None)
            if not isinstance(_store,dict):
                _store=getattr(_cache,'_index',None)
            if isinstance(_store,dict):
                from core.bool_parsing import receipt_ok as _rok
                while len(_store)>_cfg.max_size:
                    _victim=next(iter(_store)); _before=len(_store)
                    if not _rok(_cache.delete(_victim)):
                        _ok=False; break
                    if len(_store)>=_before:
                        _ok=False; break  # 回执称成功但无进展,防死循环
        return _ok

    def update_config(self, config: Dict[str, Any]) -> bool:
        """动态更新缓存配置(整批校验后原子应用, 非法不半应用)"""
        try:
            if not isinstance(config, dict):
                raise ValueError(f'config须为dict: {type(config).__name__}')
            import math as _m
            _unknown=set(config)-{'strategy','max_size','max_size_l2','default_ttl_minutes'}
            if _unknown:
                raise ValueError(f'未知缓存配置键: {sorted(_unknown)}')
            _strategy = None
            if 'strategy' in config:
                _strategy = CacheStrategy[str(config['strategy']).upper()]
            # 容量上限:L1/L2 默认 5000/50000,动态配置不得无界放大 OOM/永生缓存
            _CAPS = {'max_size': 200_000, 'max_size_l2': 500_000}
            for _k in ('max_size', 'max_size_l2'):
                if _k in config:
                    _v = config[_k]
                    if isinstance(_v, bool) or not isinstance(_v, int) or not (0 < _v <= _CAPS[_k]):
                        raise ValueError(f"{_k}非法(1..{_CAPS[_k]}): {_v!r}")
            if 'default_ttl_minutes' in config:
                _t = config['default_ttl_minutes']
                if isinstance(_t, bool) or not isinstance(_t, (int, float)) or not _m.isfinite(_t) or not (0 < _t <= 10_080):
                    raise ValueError(f"default_ttl_minutes非法(0,10080]: {_t!r}")
            _snap=(self._l1_config.max_size,self._l2_config.max_size if self._l2_config else None,
                   self._l1_config.strategy,self._l2_config.strategy if self._l2_config else None,
                   self._l1_config.default_ttl,self._l2_config.default_ttl if self._l2_config else None)
            def _rollback():
                self._l1_config.max_size,self._l1_config.strategy,self._l1_config.default_ttl=_snap[0],_snap[2],_snap[4]
                if self._l2_config: self._l2_config.max_size,self._l2_config.strategy,self._l2_config.default_ttl=_snap[1],_snap[3],_snap[5]
                if self._l1_cache: self._l1_cache._max_size=_snap[0]
                if self._l2_cache and _snap[1] is not None: self._l2_cache._max_size=_snap[1]
            try:
                if 'max_size' in config:
                    self._l1_config.max_size = config['max_size']
                    if self._l1_cache: self._l1_cache._max_size = config['max_size']
                if 'max_size_l2' in config:
                    if self._l2_config: self._l2_config.max_size = config['max_size_l2']
                    if self._l2_cache: self._l2_cache._max_size = config['max_size_l2']
                if _strategy is not None:
                    self._l1_config.strategy = _strategy
                    if self._l2_config: self._l2_config.strategy = _strategy
                if 'default_ttl_minutes' in config:
                    self._l1_config.default_ttl = timedelta(minutes=config['default_ttl_minutes'])
                    if self._l2_config: self._l2_config.default_ttl = timedelta(minutes=config['default_ttl_minutes'])
                if not self._shrink_caches():
                    _rollback()
                    return False
            except Exception:
                _rollback()
                raise
            
            logger.info(f"缓存配置已动态更新: {config}")
            return True
        except Exception as e:
            logger.error(f"更新缓存配置失败: {e}")
            return False

    def get_current_config(self) -> Dict[str, Any]:
        """获取当前缓存配置"""
        return {
            'strategy': self._l1_config.strategy.name if hasattr(self._l1_config.strategy, 'name') else 'LRU',
            'max_size_l1': self._l1_config.max_size,
            'max_size_l2': self._l2_config.max_size if self._l2_config else 0,
            'max_memory_mb': self._l1_config.max_memory_mb,
            'default_ttl_minutes': int(self._l1_config.default_ttl.total_seconds() / 60) if self._l1_config.default_ttl else 30,
            'strategy_l1': self._l1_config.strategy.name if hasattr(self._l1_config.strategy, 'name') else 'LRU',
            'strategy_l2': self._l2_config.strategy.name if hasattr(self._l2_config.strategy, 'name') else 'LRU'
        }


# 便利函数
@contextmanager
def cached_operation(cache_service: CacheService, key: str,
                     ttl: Optional[timedelta] = None,
                     compute_func: Optional[Callable] = None):
    """
    缓存操作上下文管理器

    Args:
        cache_service: 缓存服务实例
        key: 缓存键
        ttl: 生存时间
        compute_func: 计算函数（缓存未命中时调用）
    """
    # 尝试从缓存获取
    value = cache_service.get(key)

    if value is not None:
        yield value
    else:
        # 计算新值
        if compute_func:
            computed_value = compute_func()
            cache_service.set(key, computed_value, ttl)
            yield computed_value
        else:
            yield None


class _AsyncNamespaceCache:
    """异步命名空间缓存适配对象 (R241-P2-A, Hybrid 缓存恢复)

    Why: Hybrid 引擎 (hybrid_recommendation_engine.py L602-626) 期望 create_cache
         返回 async get/set/delete/clear/get_keys 对象; CacheService 仅有同步命名空间
         接口 → 此适配对象把同步 CacheService 封装为 async 语义, 恢复被降级的缓存能力
    Fix: 5 个 async 方法全部委托 CacheService 命名空间接口 (get/set/delete 自动带
         namespace 前缀); clear 委托 clear_namespace; get_keys 委托 get_namespace_keys;
         失败仅 warning (R8 铁律 #7)
    TDD: tests/test_r241_p0c_dispose_chains_tools_cache.py T17
    """

    def __init__(self, namespace: str, cache_service: CacheService):
        if not isinstance(namespace,str) or not namespace.strip():
            raise ValueError(f'命名空间名非法: {namespace!r}')
        self._namespace = namespace
        self._cache_service = cache_service

    async def get(self, key: str, default: Any = None):
        """异步获取缓存值"""
        try:
            return self._cache_service.get(key, default=default, namespace=self._namespace)
        except Exception as e:
            logger.warning(f"_AsyncNamespaceCache[{self._namespace}] get {key} 失败: {e}")
            return default

    async def set(self, key: str, value: Any, ttl: Optional[timedelta] = None) -> bool:
        try:
            return bool(self._cache_service.set(key, value, ttl=ttl, namespace=self._namespace))
        except Exception as e:
            logger.warning(f"_AsyncNamespaceCache[{self._namespace}] set {key} 失败: {e}")
            return False

    async def delete(self, key: str) -> bool:
        """异步删除缓存值"""
        try:
            return self._cache_service.delete(key, namespace=self._namespace)
        except Exception as e:
            logger.warning(f"_AsyncNamespaceCache[{self._namespace}] delete {key} 失败: {e}")
            return False

    async def clear(self) -> bool:
        try:
            if self._namespace not in self._cache_service.list_namespaces():
                return False  # 未登记命名空间clear不假成功
            return self._cache_service.clear_namespace(self._namespace) >= 0
        except Exception as e:
            logger.warning(f"_AsyncNamespaceCache[{self._namespace}] clear 失败: {e}")
            return False

    async def get_keys(self) -> List[str]:
        """异步获取命名空间内所有原始缓存键"""
        try:
            return self._cache_service.get_namespace_keys(self._namespace)
        except Exception as e:
            logger.warning(f"_AsyncNamespaceCache[{self._namespace}] get_keys 失败: {e}")
            raise  # 查键失败不得当无键可删假成功
