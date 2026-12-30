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
        return datetime.now() - self.created_at > self.ttl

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
            try:
                import copy as _c; return _c.deepcopy(v) if isinstance(v,(list,dict,set)) else (v.copy(deep=True) if hasattr(v,'copy') and type(v).__name__=='DataFrame' else v)
            except Exception: return v

    def set(self, key: str, value: Any, ttl: Optional[timedelta] = None) -> bool:
        """设置缓存值,返回是否真存入"""
        with self._lock:
            try:
                if isinstance(value,(str,bytes,bytearray)):
                    size=len(value)
                else:
                    size=len(pickle.dumps(value,protocol=4))
            except Exception:
                size = len(str(value))

            # 创建缓存条目
            entry = CacheEntry(
                key=key,
                value=value,
                ttl=ttl if ttl is not None else self.config.default_ttl,
                size=size
            )

            if size > self.config.max_memory_mb*1024*1024:
                return False  # single entry exceeds budget: not cached
            self._evict_if_needed(size)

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

    def _evict_if_needed(self, new_entry_size: int) -> None:
        """根据需要驱逐条目"""
        # 检查大小限制
        while (len(self._cache) >= self.config.max_size or
               self._stats.total_size + new_entry_size > self.config.max_memory_mb * 1024 * 1024):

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

            entry = self._cache[key_to_evict]
            del self._cache[key_to_evict]

            self._stats.total_size -= entry.size
            self._stats.evictions += 1

    def cleanup_expired(self) -> int:
        """清理过期条目"""
        with self._lock:
            expired_keys = []

            for key, entry in self._cache.items():
                if entry.is_expired():
                    expired_keys.append(key)

            for key in expired_keys:
                self.delete(key)

            return len(expired_keys)

    def get_stats(self) -> CacheStats:
        """获取统计信息"""
        with self._lock:
            self._stats.entry_count = len(self._cache)
            return self._stats


class DiskCache:
    """磁盘缓存实现"""

    def __init__(self, config: CacheConfig, cache_dir: str = "cache"):
        self.config = config
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._stats = CacheStats()
        self._index: Dict[str, Dict[str, Any]] = {}
        self._load_index()

    def _get_cache_path(self, key: str) -> Path:
        """获取缓存文件路径"""
        # 使用hash避免文件名过长
        hash_key = hashlib.md5(key.encode(), usedforsecurity=False).hexdigest()
        return self.cache_dir / f"{hash_key}.cache"

    def _load_index(self) -> None:
        """加载索引"""
        index_path = self.cache_dir / "index.json"
        try:
            if index_path.exists():
                with open(index_path, 'r') as f:
                    self._index = json.load(f)
        except Exception as e:
            logger.warning(f"Failed to load disk cache index: {e}")
            try: index_path.replace(index_path.with_suffix('.json.corrupt'))
            except Exception: pass
            self._index = {}
            self._index_corrupt = True

    def _save_index(self) -> bool:
        """保存索引,返回是否真落盘(失败不得报成功,重启会丢/复活)"""
        index_path = self.cache_dir / "index.json"
        try:
            _tmp=index_path.with_name(f'index.json.{__import__("os").getpid()}.tmp')
            with open(_tmp,'w') as f: json.dump(self._index,f)
            _tmp.replace(index_path)
            return True
        except Exception as e:
            logger.error(f"Failed to save disk cache index: {e}")
            return False

    def get(self, key: str) -> Optional[Any]:
        """获取缓存值"""
        with self._lock:
            if key not in self._index:
                self._stats.misses += 1
                return None

            entry_info = self._index[key]

            # 检查是否过期(ttl=0立即过期;时间戳损坏不交付)
            if entry_info.get('ttl') is not None:
                try:
                    created_at = datetime.fromisoformat(entry_info['created_at'])
                    _ttl_s = float(entry_info['ttl'])
                except Exception:
                    self.delete(key); self._stats.misses += 1; return None
                if _ttl_s != _ttl_s or datetime.now() - created_at > timedelta(seconds=_ttl_s):
                    self.delete(key)
                    self._stats.misses += 1
                    return None

            # 读取文件
            cache_path = self._get_cache_path(key)
            try:
                if not cache_path.exists():
                    del self._index[key]
                    self._save_index()  # 幽灵键清理落盘,重启不复活
                    self._stats.misses += 1
                    return None

                with open(cache_path, 'rb') as f:
                    value = safe_load(f)

                # 更新访问信息
                entry_info['last_accessed'] = datetime.now().isoformat()
                entry_info['access_count'] = entry_info.get('access_count', 0) + 1

                self._stats.hits += 1
                return value

            except Exception as e:
                logger.error(f"Failed to read disk cache {key}: {e}")
                self.delete(key)
                self._stats.misses += 1
                return None

    def set(self, key: str, value: Any, ttl: Optional[timedelta] = None) -> bool:
        """设置缓存值,返回是否真存入"""
        with self._lock:
            cache_path = self._get_cache_path(key)

            try:
                # 写入文件
                _tmp=cache_path.with_suffix('.tmp')
                with open(_tmp,'wb') as f: pickle.dump(value,f)
                _tmp.replace(cache_path)

                # 获取文件大小
                size = cache_path.stat().st_size

                # 更新索引
                self._index[key] = {
                    'created_at': datetime.now().isoformat(),
                    'last_accessed': datetime.now().isoformat(),
                    'access_count': 0,
                    'size': size,
                    'ttl': ttl.total_seconds() if ttl is not None else None
                }

                self._stats.sets += 1
                self._stats.total_size = sum(int(v.get('size',0)) for v in self._index.values())
                self._stats.entry_count = len(self._index)
                # disk budget eviction (LRU by last_accessed)
                _budget=self.config.max_memory_mb*1024*1024
                while self._stats.total_size>_budget and len(self._index)>1:
                    _old=min((k for k in self._index if k!=key),key=lambda k:self._index[k].get('last_accessed',''),default=None)
                    if _old is None: break
                    self.delete(_old)

                if not self._save_index():
                    return False  # 索引未落盘=不耐久,不报成功
                return key in self._index and cache_path.exists()

            except Exception as e:
                logger.error(f"Failed to write disk cache {key}: {e}")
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
                self._stats.total_size -= entry_info.get('size', 0)
                self._stats.deletes += 1

                # 删除索引
                del self._index[key]
                self._stats.entry_count = len(self._index)

                return self._save_index()  # 索引未落盘重启复活,不报删除成功

            except Exception as e:
                logger.error(f"Failed to delete disk cache {key}: {e}")
                return False

    def clear(self) -> bool:
        """清空缓存,返回是否真清空(单文件失败/索引未落盘不报成功)"""
        with self._lock:
            _ok = True
            for cache_file in self.cache_dir.glob("*.cache"):
                try: cache_file.unlink()
                except Exception as e:
                    _ok = False; logger.error(f"Failed to clear disk cache file {cache_file}: {e}")
            self._index.clear()
            self._stats.total_size = 0
            self._stats.entry_count = 0
            self._stats.clears += 1
            return _ok and self._save_index()

    def cleanup_expired(self) -> int:
        """清理过期条目"""
        with self._lock:
            expired_keys = []

            for key, entry_info in self._index.items():
                if entry_info.get('ttl') is not None:
                    try:
                        created_at = datetime.fromisoformat(entry_info['created_at'])
                        _ttl_s = float(entry_info['ttl'])
                        _exp = _ttl_s != _ttl_s or datetime.now() - created_at > timedelta(seconds=_ttl_s)
                    except Exception:
                        _exp = True
                    if _exp:
                        expired_keys.append(key)

            for key in expired_keys:
                self.delete(key)

            return len(expired_keys)

    def get_stats(self) -> CacheStats:
        """获取统计信息"""
        with self._lock:
            self._stats.entry_count = len(self._index)
            return self._stats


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
        self._access_patterns: Dict[str, List[datetime]] = defaultdict(list)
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
            if not hasattr(self, '_data_executor') or self._data_executor is None:
                self._data_executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix='SvcBg')
            if True:
                self._data_executor.submit(self._cleanup_loop)

                # 启动模式分析任务
                if self._config["enable_access_pattern_analysis"]:
                    self._data_executor.submit(self._pattern_analysis_loop)

                # 启动持久化任务
                self._data_executor.submit(self._persistence_loop)

            logger.info("✓ Background tasks started")

        except Exception as e:
            logger.error(f"Failed to start background tasks: {e}")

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
        namespace = namespace or self._default_namespace
        namespaced_key = f"{namespace}:{key}"

        try:
            self._record_access_pattern(namespaced_key)

            if self._l1_cache:
                value = self._l1_cache.get(namespaced_key)
                if value is not None:
                    self._update_metrics(CacheLevel.L1_MEMORY, CacheOperation.GET, True, start_time)
                    return value

            if self._l2_cache:
                value = self._l2_cache.get(namespaced_key)
                if value is not None:
                    if self._l1_cache:
                        # 回填TTL不得超过L2剩余寿命,否则过期后L1续命交付陈旧
                        _rem=None
                        try:
                            _info=self._l2_cache._index.get(namespaced_key,{})
                            if _info.get('ttl') is not None:
                                _age=(datetime.now()-datetime.fromisoformat(_info['created_at'])).total_seconds()
                                _rem=timedelta(seconds=max(0.0,float(_info['ttl'])-_age))
                        except Exception:
                            _rem=timedelta(seconds=0)
                        self._l1_cache.set(namespaced_key, value, _rem)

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
        namespace = namespace or self._default_namespace
        namespaced_key = f"{namespace}:{key}"
        priority = max(0, min(10, priority))
        if isinstance(ttl, (int, float)) and not isinstance(ttl, bool):
            ttl = timedelta(seconds=float(ttl))  # 秒数口径统一,防int TTL恒miss
        elif ttl is not None and not isinstance(ttl, timedelta):
            logger.error(f"非法TTL类型拒绝写入: {type(ttl)}")
            return False
        if ttl is None:
            with self._namespace_lock:
                _ns = self._namespaces.get(namespace)
                if _ns is not None and _ns.default_ttl is not None:
                    ttl = _ns.default_ttl

        try:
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
                        logger.error(f"L2旧值失效失败,L1过期后可能复活: {namespaced_key}")
                self._update_metrics(CacheLevel.L1_MEMORY, CacheOperation.SET, stored and not self.last_set_degraded, start_time)
            elif level == CacheLevel.L2_DISK and self._l2_cache:
                stored = bool(self._l2_cache.set(namespaced_key, value, ttl if ttl is not None else self._l2_config.default_ttl))
                if stored and self._l1_cache:
                    self._l1_cache.delete(namespaced_key)
                self._update_metrics(CacheLevel.L2_DISK, CacheOperation.SET, stored, start_time)
            else:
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

            if stored:
                with self._namespace_lock:
                    if namespace not in self._namespaces:
                        self._namespaces[namespace] = NamespaceMetadata(name=namespace)
                    ns_meta = self._namespaces[namespace]
                    ns_meta.keys.add(namespaced_key)
                    if group:
                        ns_meta.groups[group].add(namespaced_key)
                with self._service_lock:
                    self._priority_queue[priority].add(namespaced_key)
            return stored

        except Exception as e:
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
        namespace = namespace or self._default_namespace
        namespaced_key = f"{namespace}:{key}"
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
        try:
            if level is None or level == CacheLevel.L1_MEMORY:
                if self._l1_cache:
                    self._l1_cache.clear()
                    self._update_metrics(CacheLevel.L1_MEMORY, CacheOperation.CLEAR, True, start_time)
            if level is None or level == CacheLevel.L2_DISK:
                if self._l2_cache:
                    _ok = bool(self._l2_cache.clear()) and _ok
                    self._update_metrics(CacheLevel.L2_DISK, CacheOperation.CLEAR, _ok, start_time)
            if level is None:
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

    def exists(self, key: str) -> bool:
        """
        检查缓存键是否存在

        Args:
            key: 缓存键

        Returns:
            是否存在
        """
        return self.get(key) is not None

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
            return 0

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
            return {}

    def get_hot_keys(self, limit: int = 10) -> List[str]:
        """获取热键列表"""
        with self._pattern_lock:
            # 按访问频率排序
            key_frequencies = {}
            for key, access_times in self._access_patterns.items():
                key_frequencies[key] = len(access_times)

            sorted_keys = sorted(key_frequencies.items(), key=lambda x: x[1], reverse=True)
            return [key for key, freq in sorted_keys[:limit]]

    def get_cold_keys(self, limit: int = 10) -> List[str]:
        """获取冷键列表"""
        with self._pattern_lock:
            # 按访问频率排序（升序）
            key_frequencies = {}
            for key, access_times in self._access_patterns.items():
                key_frequencies[key] = len(access_times)

            sorted_keys = sorted(key_frequencies.items(), key=lambda x: x[1])
            return [key for key, freq in sorted_keys[:limit]]

    def _record_access_pattern(self, key: str) -> None:
        """记录访问模式"""
        if not self._config["enable_access_pattern_analysis"]:
            return

        try:
            with self._pattern_lock:
                current_time = datetime.now()

                # 记录访问时间
                self._access_patterns[key].append(current_time)

                # 只保留最近一小时的访问记录
                one_hour_ago = current_time - timedelta(hours=1)
                self._access_patterns[key] = [
                    t for t in self._access_patterns[key]
                    if t > one_hour_ago
                ]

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

    def _perform_cleanup(self) -> None:
        """执行清理"""
        try:
            cleaned_l1 = 0
            cleaned_l2 = 0

            if self._l1_cache:
                cleaned_l1 = self._l1_cache.cleanup_expired()

            if self._l2_cache:
                cleaned_l2 = self._l2_cache.cleanup_expired()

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
                        self._access_patterns[key] = recent_accesses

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

            # 测试L1缓存
            if self._l1_cache:
                try:
                    test_key = "__health_check_l1__"
                    self._l1_cache.set(test_key, "test")
                    result = self._l1_cache.get(test_key)
                    self._l1_cache.delete(test_key)
                    l1_healthy = (result == "test")
                except Exception:
                    l1_healthy = False

            # 测试L2缓存
            if self._l2_cache:
                try:
                    test_key = "__health_check_l2__"
                    self._l2_cache.set(test_key, "test")
                    result = self._l2_cache.get(test_key)
                    self._l2_cache.delete(test_key)
                    l2_healthy = (result == "test")
                except Exception:
                    l2_healthy = False

            stats = self.get_stats()

            return {
                "status": ("healthy" if (l1_healthy and l2_healthy) else "degraded" if (l1_healthy or l2_healthy) else "unhealthy"),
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
                self._l2_cache._save_index()

            # 清理访问模式
            with self._pattern_lock:
                self._access_patterns.clear()
                self._hot_keys.clear()
                self._cold_keys.clear()

            logger.info("CacheService disposed successfully")

        except Exception as e:
            logger.error(f"Error disposing CacheService: {e}")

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
            with self._namespace_lock:
                if name in self._namespaces:
                    logger.warning(f"Namespace '{name}' already exists")
                    return False

                self._namespaces[name] = NamespaceMetadata(
                    name=name,
                    max_size=max_size,
                    default_ttl=default_ttl,
                    priority=max(0, min(10, priority)),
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
        if config is None:
            config = self._l1_config
        self.create_namespace(
            name,
            max_size=getattr(config, "max_size", None),
            default_ttl=getattr(config, "default_ttl", None),
            priority=5,
            description="R241-P2-A async namespace cache",
        )
        return _AsyncNamespaceCache(name, self)

    def get_namespace_keys(self, name: str) -> List[str]:
        """获取命名空间内所有原始缓存键 (去 namespace 前缀, R241-P2-A)

        Why: Hybrid 引擎 get_keys 消费点 (L1504-1533) 用原始 key 做 pattern 匹配
             与 delete; 内部 _namespaces[name].keys 存的是 "ns:key" 复合键 → 需去前缀
        TDD: tests/test_r241_p0c_dispose_chains_tools_cache.py T16
        """
        try:
            with self._namespace_lock:
                _prefix = f"{name}:"
                _actual = set()
                if self._l1_cache:
                    _actual |= {k for k in getattr(self._l1_cache, '_cache', {}) if k.startswith(_prefix)}
                if self._l2_cache:
                    _actual |= {k for k in getattr(self._l2_cache, '_index', {}) if k.startswith(_prefix)}
                _registered = self._namespaces[name].keys if name in self._namespaces else set()
                result = []
                for ns_key in (_registered | _actual):
                    original = ns_key.split(":", 1)[1] if ":" in ns_key else ns_key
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
                _prefix = f"{name}:"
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
                    "key_count": len(ns_meta.keys),
                    "group_count": len(ns_meta.groups),
                    "groups": {g: len(keys) for g, keys in ns_meta.groups.items()},
                    "priority": ns_meta.priority,
                    "max_size": ns_meta.max_size,
                    "description": ns_meta.description
                }

        except Exception as e:
            logger.error(f"Error getting namespace stats for '{name}': {e}")
            return {}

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
        try:
            with self._namespace_lock:
                # 重启后登记表为空但L2实际键仍在:按前缀扫实际键,不报0假清空
                _prefix = f"{name}:"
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
                        original_key = namespaced_key.split(":", 1)[1] if ":" in namespaced_key else namespaced_key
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
            return 0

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
            return {}

    def get_optimization_recommendations(self) -> List[Dict[str, Any]]:
        """
        获取缓存优化建议

        Returns:
            优化建议列表
        """
        recommendations = []

        try:
            stats = self.get_stats()
            hit_rate = stats.get("hit_rate", 0)

            if hit_rate < 0.6:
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

            for ns_name, ns_meta in self._namespaces.items():
                if ns_meta.max_size and len(ns_meta.keys) >= ns_meta.max_size * 0.9:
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

            hit_rate = (total_hits / total_requests) if total_requests > 0 else 0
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
                'utilization': 0,
                'hit_rate': 0,
                'total_hits': 0,
                'total_misses': 0,
                'entry_count': 0
            }

    def load_config_from_db(self, config_name: str = 'default') -> bool:
        """从数据库加载配置"""
        try:
            from db.models.cache_config_models import CacheConfigManager
            config_manager = CacheConfigManager()
            config = config_manager.get_config(config_name)
            
            if config:
                if self._l1_cache:
                    self._l1_cache._max_size = config.get('max_size', 5000)
                if self._l2_cache:
                    self._l2_cache._max_size = config.get('max_size', 50000)
                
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

    def update_config(self, config: Dict[str, Any]) -> bool:
        """动态更新缓存配置"""
        try:
            if 'max_size' in config and self._l1_cache:
                self._l1_cache._max_size = config['max_size']
                self._l1_config.max_size = config['max_size']
            if 'max_size_l2' in config and self._l2_cache:
                self._l2_config.max_size = config['max_size_l2']
            if 'strategy' in config:
                strategy = CacheStrategy[config['strategy'].upper()]
                self._l1_config.strategy = strategy
                self._l2_config.strategy = strategy
            if 'default_ttl_minutes' in config:
                self._l1_config.default_ttl = timedelta(minutes=config['default_ttl_minutes'])
            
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
            return []
