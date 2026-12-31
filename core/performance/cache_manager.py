"""
多级缓存管理器
"""

import copy
import time
import threading
from typing import Any, Optional, Dict
from collections import OrderedDict
from loguru import logger
from ..interfaces.cache import CacheLevel



def _isolated(v):
    """存取隔离副本:调用方原地改不毒化缓存,生产者事后改不污染已存值。"""
    if v is None or isinstance(v, (str, bytes, int, float, bool)):
        return v
    try:
        if type(v).__name__ in ('DataFrame', 'Series'):
            return v.copy(deep=True)
        return copy.deepcopy(v)
    except Exception:
        return v

class MultiLevelCacheManager:
    """多级缓存管理器"""

    def __init__(self, max_size: int = 1000, ttl: int = 3600):
        self.max_size = max_size
        self.ttl = ttl
        self._cache = OrderedDict()
        self._timestamps = {}
        self._lock = threading.RLock()

    def get(self, key: str) -> Optional[Any]:
        """获取缓存值"""
        with self._lock:
            if key not in self._cache:
                return None

            # 检查是否过期
            if self._is_expired(key):
                self._remove(key)
                return None

            # 移动到末尾（LRU）
            value = self._cache.pop(key)
            self._cache[key] = _isolated(value)
            return _isolated(value)

    def set(self, key: str, value: Any, ttl: Optional[int] = None) -> bool:
        """设置缓存值，返回是否成功"""
        with self._lock:
            if key in self._cache:
                self._remove(key)

            if len(self._cache) >= self.max_size:
                oldest_key = next(iter(self._cache))
                self._remove(oldest_key)

            self._cache[key] = _isolated(value)

            ttl_value = ttl if ttl is not None else self.ttl
            # NaN/inf/bool TTL 会永不过期冒充新鲜:拒绝存入
            if isinstance(ttl_value, bool) or not isinstance(ttl_value, (int, float)) or ttl_value != ttl_value or ttl_value in (float('inf'), float('-inf')) or ttl_value <= 0:
                logger.warning(f"Invalid TTL: {ttl_value!r}, not cached")
                self._remove(key)
                return False

            self._timestamps[key] = time.time() + ttl_value
            return True

    def delete(self, key: str) -> bool:
        """删除缓存项"""
        with self._lock:
            if key in self._cache:
                self._remove(key)
                return True
            return False

    def clear(self) -> None:
        """清空缓存"""
        with self._lock:
            self._cache.clear()
            self._timestamps.clear()

    def _is_expired(self, key: str) -> bool:
        """检查是否过期"""
        if key not in self._timestamps:
            return True
        try:
            expiry_time = self._timestamps[key]
            # 确保expiry_time是数值类型
            if not isinstance(expiry_time, (int, float)):
                return True
            return time.time() >= expiry_time or expiry_time - time.time() > 30 * 86400
        except (TypeError, ValueError):
            return True

    def _remove(self, key: str) -> None:
        """移除缓存项"""
        self._cache.pop(key, None)
        self._timestamps.pop(key, None)

    def size(self) -> int:
        """获取缓存大小"""
        return len(self._cache)

    def cleanup_expired(self) -> int:
        """清理过期项"""
        with self._lock:
            expired_keys = [
                key for key in self._cache.keys()
                if self._is_expired(key)
            ]

            for key in expired_keys:
                self._remove(key)

            return len(expired_keys)

    def get_statistics(self) -> Dict[str, Any]:
        """获取缓存统计信息"""
        with self._lock:
            total_items = len(self._cache)
            current_time = time.time()

            # 统计过期项
            expired_count = sum(1 for key in self._cache.keys() if self._is_expired(key))

            return {
                'total_items': total_items,
                'active_items': total_items - expired_count,
                'expired_items': expired_count,
                'max_size': self.max_size,
                'ttl': self.ttl,
                'utilization': total_items / self.max_size if self.max_size > 0 else 0.0
            }


# 全局实例
cache_manager = MultiLevelCacheManager()
