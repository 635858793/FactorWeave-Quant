from loguru import logger
"""
回测资源管理器
实现上下文管理器模式，确保资源的正确分配和释放
"""

import gc
import threading
import weakref
from contextlib import contextmanager
from typing import Dict, List, Optional, Any, Callable
from datetime import datetime
import psutil
import os
from pathlib import Path


class BacktestResourceManager:
    """
    回测资源管理器
    使用上下文管理器模式确保资源正确释放
    """

    def __init__(self):
        self._resources = []
        self._temp_files = []
        self._threads = []
        self._processes = []
        self._memory_snapshots = []
        self._cleanup_callbacks = []
        self._lock = threading.Lock()
        self._cleaned = False
        self._cleaning=False
        self.last_cleanup_errors = []

    def __enter__(self):
        """进入上下文，开始资源管理"""
        if getattr(self, '_cleaned', False):
            raise RuntimeError('资源管理器已清理,拒绝复用复活')
        with self._lock:
            # 记录初始内存状态
            initial_memory = psutil.virtual_memory().used
            self._memory_snapshots.append({
                'timestamp': datetime.now(),
                'memory_used': initial_memory,
                'type': 'enter'
            })
            del self._memory_snapshots[:-100]
            logger.info(f"资源管理器启动 - 初始内存: {initial_memory / 1024 / 1024:.2f}MB")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """退出上下文，清理所有资源"""
        try:
            if self.cleanup_all() is False and exc_type is None:
                raise RuntimeError('资源清理失败,不得假装已释放')

            # 记录最终内存状态
            final_memory = psutil.virtual_memory().used
            self._memory_snapshots.append({
                'timestamp': datetime.now(),
                'memory_used': final_memory,
                'type': 'exit'
            })

            # 计算内存使用情况
            if len(self._memory_snapshots) >= 2:
                initial = self._memory_snapshots[0]['memory_used']
                final = self._memory_snapshots[-1]['memory_used']
                memory_diff = final - initial

                if memory_diff > 0:
                    logger.warning(f"可能存在内存泄露: {memory_diff / 1024 / 1024:.2f}MB")
                else:
                    logger.info(f"内存使用正常，释放: {-memory_diff / 1024 / 1024:.2f}MB")

        except Exception as e:
            logger.error(f"资源清理失败: {e}")
            if exc_type is None:  # 如果没有其他异常，抛出清理异常
                raise

    def register_resource(self, resource: Any, cleanup_func: Optional[Callable] = None):
        """注册需要管理的资源"""
        with self._lock:
            if getattr(self,'_cleaned',False) or getattr(self,'_cleaning',False): raise RuntimeError('资源管理器已清理/清理中拒绝注册')
            self._resources.append({
                'resource': resource,
                'cleanup_func': cleanup_func,
                'created_at': datetime.now()
            })

    def register_temp_file(self, file_path: Path):
        """注册临时文件"""
        with self._lock:
            if getattr(self,'_cleaned',False) or getattr(self,'_cleaning',False): raise RuntimeError('资源管理器已清理/清理中拒绝注册')
            self._temp_files.append(file_path)

    def register_thread(self, thread: threading.Thread):
        """注册线程"""
        with self._lock:
            if getattr(self,'_cleaned',False) or getattr(self,'_cleaning',False): raise RuntimeError('资源管理器已清理/清理中拒绝注册')
            self._threads.append(thread)

    def register_cleanup_callback(self, callback: Callable):
        """注册清理回调函数"""
        with self._lock:
            if getattr(self,'_cleaned',False) or getattr(self,'_cleaning',False): raise RuntimeError('资源管理器已清理/清理中拒绝注册')
            self._cleanup_callbacks.append(callback)

    def cleanup_all(self, force_retry=False):
        """清理所有资源;失败记last_cleanup_errors并返回False,不冒充完成;失败可重试"""
        with self._lock:
            if getattr(self,'_cleaned',False) and not force_retry:
                return not self.last_cleanup_errors
            if getattr(self,'_cleaning',False): return False
            self._cleaning=True
        try:
            return self._cleanup_all_inner()
        finally:
            with self._lock: self._cleaning=False
    def _cleanup_all_inner(self):
        self.last_cleanup_errors = []
        logger.info("开始清理所有资源...")

        # 1. 执行清理回调
        self._cleanup_callbacks_safe()

        # 2. 清理线程
        self._cleanup_threads()

        # 3. 清理临时文件
        self._cleanup_temp_files()

        # 4. 清理注册的资源
        self._cleanup_resources()

        # 5. 强制垃圾回收
        self._force_garbage_collection()

        if self.last_cleanup_errors:
            # 部分失败:不置终态,保留失败回调供重试(成功项已在回调执行中移除)
            self._cleaned = False
        else:
            self._cleaned = True
            self._cleanup_callbacks = []; self._threads = []; self._temp_files = []; self._resources = []
        if self.last_cleanup_errors:
            logger.error(f"资源清理未完全成功: {self.last_cleanup_errors}")
            return False
        logger.info("资源清理完成")
        return True

    def _cleanup_callbacks_safe(self):
        """安全执行清理回调"""
        _failed = []
        for callback in list(self._cleanup_callbacks):
            try:
                if callback() is False: raise RuntimeError('callback returned False')
            except Exception as e:
                _failed.append(callback)
                self.last_cleanup_errors.append(f'callback:{e}')
                logger.error(f"清理回调执行失败: {e}")
        self._cleanup_callbacks = _failed  # 仅失败项保留可重试

    def _cleanup_threads(self):
        """清理线程:成功项摘除,重试不重复join已结束线程"""
        _failed = []
        for thread in list(self._threads):
            try:
                if thread.is_alive():
                    logger.info(f"等待线程结束: {thread.name}")
                    thread.join(timeout=5.0)
                    if thread.is_alive():
                        _failed.append(thread)
                        self.last_cleanup_errors.append(f'thread_alive:{thread.name}')
                        logger.warning(f"线程未能正常结束: {thread.name}")
            except Exception as e:
                _failed.append(thread)
                self.last_cleanup_errors.append(f'thread:{e}')
                logger.error(f"清理线程失败: {e}")
        self._threads = _failed

    def _cleanup_temp_files(self):
        """清理临时文件:成功项摘除"""
        _failed = []
        for file_path in list(self._temp_files):
            try:
                if file_path.exists():
                    file_path.unlink()
                    logger.debug(f"删除临时文件: {file_path}")
            except Exception as e:
                _failed.append(file_path)
                self.last_cleanup_errors.append(f'temp_file:{file_path}:{e}')
                logger.error(f"删除临时文件失败 {file_path}: {e}")
        self._temp_files = _failed

    def _cleanup_resources(self):
        """清理注册的资源:成功项摘除,重试不重复close"""
        _failed = []
        for resource_info in list(self._resources):
            try:
                resource = resource_info['resource']
                cleanup_func = resource_info['cleanup_func']

                _r=None
                if cleanup_func: _r=cleanup_func(resource)
                elif hasattr(resource, 'cleanup'): _r=resource.cleanup()
                elif hasattr(resource, 'close'): _r=resource.close()
                if _r is False: raise RuntimeError('cleanup returned False')
                elif hasattr(resource, '__del__'):
                    del resource

            except Exception as e:
                _failed.append(resource_info)
                self.last_cleanup_errors.append(f'resource:{e}')
                logger.error(f"清理资源失败: {e}")
        self._resources = _failed

    def _force_garbage_collection(self):
        """强制垃圾回收"""
        try:
            # 多次垃圾回收确保清理彻底
            for i in range(3):
                collected = gc.collect()
                if collected > 0:
                    logger.debug(f"垃圾回收第{i+1}轮: 清理了{collected}个对象")
                else:
                    break
        except Exception as e:
            logger.error(f"垃圾回收失败: {e}")

    def get_memory_usage(self) -> Dict[str, Any]:
        """获取内存使用情况"""
        memory_info = psutil.virtual_memory()
        return {
            'total': memory_info.total,
            'available': memory_info.available,
            'used': memory_info.used,
            'percentage': memory_info.percent,
            'snapshots': __import__('copy').deepcopy(self._memory_snapshots)
        }


@contextmanager
def managed_backtest_resources():
    """便捷的上下文管理器函数"""
    manager = BacktestResourceManager()
    try:
        yield manager
    finally:
        if manager.cleanup_all() is False: raise RuntimeError('资源清理失败')


class SmartDataManager:
    """
    智能数据管理器
    减少不必要的数据复制，优化内存使用
    """

    def __init__(self, max_cache_size: int = 100, max_cache_bytes: int = 256 * 1024 * 1024):
        if isinstance(max_cache_size, bool) or not isinstance(max_cache_size, int) or max_cache_size <= 0:
            raise ValueError(f"max_cache_size须正整数: {max_cache_size!r}")
        if isinstance(max_cache_bytes, bool) or not isinstance(max_cache_bytes, int) or max_cache_bytes <= 0:
            raise ValueError(f"max_cache_bytes须正整数: {max_cache_bytes!r}")
        self._cache = {}
        self._max_cache_size = max_cache_size
        self._max_cache_bytes = max_cache_bytes
        self._cache_bytes = 0
        self._entry_bytes = {}
        self._access_count = {}
        self._lock = threading.Lock()

    @staticmethod
    def _estimate_bytes(data) -> int:
        if hasattr(data, 'memory_usage'):
            try:
                return int(data.memory_usage(deep=True).sum())
            except Exception:
                pass
        _nb = getattr(data, 'nbytes', None)
        if isinstance(_nb, int):
            return _nb
        if isinstance(data, (bytes, bytearray, str)):
            return len(data)
        import sys as _sys
        return _sys.getsizeof(data)

    def get_data_copy(self, data, copy_strategy: str = 'smart'):
        """
        智能数据复制策略

        Args:
            data: 原始数据
            copy_strategy: 复制策略 ('smart', 'shallow', 'deep', 'view')
        """
        if copy_strategy == 'smart':
            # 根据数据大小和类型智能选择策略
            if hasattr(data, 'memory_usage'):
                memory_usage = data.memory_usage(deep=True).sum()
                if memory_usage > 100 * 1024 * 1024:  # 100MB
                    return data.copy(deep=True)  # get_data_copy语义深复制,大表也不浅拷贝毒化源
                else:
                    return data.copy()  # 深复制
            else:
                return data.copy()

        elif copy_strategy == 'shallow':
            return data.copy(deep=False)
        elif copy_strategy == 'deep':
            return data.copy(deep=True)
        elif copy_strategy == 'view':
            # 尽可能返回视图而不是复制
            if hasattr(data, 'view'):
                return data.view()
            else:
                return data
        else:
            return data.copy()

    def cache_data(self, key: str, data: Any):
        """缓存数据:条数+字节双上限"""
        _size = self._estimate_bytes(data)
        if _size > self._max_cache_bytes:
            return  # 单条超预算不入缓存
        with self._lock:
            if key in self._cache:
                self._cache_bytes -= self._entry_bytes.pop(key, 0)
                del self._cache[key]; self._access_count.pop(key, None)
            while self._cache and (len(self._cache) >= self._max_cache_size
                                   or self._cache_bytes + _size > self._max_cache_bytes):
                least_used_key = min(self._access_count, key=self._access_count.get)
                self._cache_bytes -= self._entry_bytes.pop(least_used_key, 0)
                del self._cache[least_used_key]
                del self._access_count[least_used_key]
            import copy as _copy
            self._cache[key] = _copy.deepcopy(data)
            self._entry_bytes[key] = _size
            self._cache_bytes += _size
            self._access_count[key] = 0

    def get_cached_data(self, key: str):
        """获取缓存数据"""
        with self._lock:
            if key in self._cache:
                self._access_count[key] = self._access_count.get(key, 0) + 1
                import copy as _copy
                return _copy.deepcopy(self._cache[key])
        return None

    def clear_cache(self):
        """清理缓存"""
        with self._lock:
            self._cache.clear()
            self._access_count.clear()
            self._entry_bytes.clear(); self._cache_bytes = 0
        gc.collect()


# 全局数据管理器实例
global_data_manager = SmartDataManager()
