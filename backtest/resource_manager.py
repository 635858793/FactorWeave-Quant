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
        """注册需要管理的资源:注册期校验,垃圾资源不入表毒化清理。"""
        if resource is None or isinstance(resource, (bool, int, float, str, bytes)):
            raise TypeError(f'资源须为可清理对象: {type(resource).__name__}')
        if cleanup_func is not None and not callable(cleanup_func):
            raise TypeError('cleanup_func 须 callable 或 None')
        if cleanup_func is None and not callable(getattr(resource, 'cleanup', None)) \
                and not callable(getattr(resource, 'close', None)):
            raise TypeError('资源无 cleanup/close 且未给 cleanup_func,拒绝注册')
        with self._lock:
            if getattr(self,'_cleaned',False) or getattr(self,'_cleaning',False): raise RuntimeError('资源管理器已清理/清理中拒绝注册')
            # 注册去重(迭代215):同资源+同清理函数重复注册只入表
            # 一次,清理不得重复 close
            if any(_r['resource'] is resource
                   and _r['cleanup_func'] is cleanup_func
                   for _r in self._resources):
                return
            if len(self._resources)>=4096: raise RuntimeError('资源注册表容量上限4096')
            self._resources.append({
                'resource': resource,
                'cleanup_func': cleanup_func,
                'created_at': datetime.now()
            })

    @staticmethod
    def _temp_roots():
        """允许的临时根:系统临时目录(含 TMPDIR)+ cwd/temp|cwd/tmp
        (存量 ultra 的相对 temp/backtest_data_*.h5)。"""
        import tempfile as _tf
        _roots = []
        for _r in (_tf.gettempdir(), os.environ.get('TMPDIR')):
            if _r:
                try:
                    _roots.append(Path(_r).resolve())
                except Exception:
                    pass
        for _name in ('temp', 'tmp'):
            try:
                _roots.append((Path.cwd() / _name).resolve())
            except Exception:
                pass
        return _roots

    def create_temp_file(self, suffix: str = '.tmp', prefix: str = 'backtest_'):
        """管理器自建临时文件并登记清理(iter216):系统临时目录
        mkstemp 随机名,返回 Path。"""
        import tempfile as _tf
        if not isinstance(suffix, str) or not isinstance(prefix, str) \
                or '/' in suffix or '/' in prefix or '\\' in suffix \
                or '\\' in prefix:
            raise ValueError('suffix/prefix须无路径分隔符字符串')
        _fd, _path = _tf.mkstemp(suffix=suffix, prefix=prefix)
        os.close(_fd)
        _p = Path(_path)
        try:
            self.register_temp_file(_p)
        except Exception:
            try:
                _p.unlink()
            except OSError:
                pass
            raise
        return _p

    def register_temp_file(self, file_path: Path, allow_external: bool = False):
        """注册临时文件(iter216):限临时目录/管理器自建,目录外
        拒绝清理删除任意路径,须显式 allow_external=True;
        symlink 解析后越界同样拒绝;目录本身拒绝。"""
        if isinstance(file_path, str) and file_path.strip():
            file_path = Path(file_path.strip())
        if not isinstance(file_path, Path) or not str(file_path).strip():
            raise TypeError(f'file_path 须 Path: {file_path!r}')
        from core.bool_parsing import strict_bool as _sb_tf, \
            is_valid_bool_value as _ivb_tf
        if not _ivb_tf(allow_external):
            raise ValueError(f'allow_external须合法bool: {allow_external!r}')
        allow_external = _sb_tf(allow_external)
        try:
            _resolved = file_path.resolve()
        except Exception as _e:
            raise ValueError(f'临时文件路径无法解析拒绝登记: {file_path!r}') from _e
        if _resolved.is_dir():
            raise ValueError(f'临时文件不得为目录: {file_path!r}')
        if not allow_external:
            _roots = self._temp_roots()
            if not any(_r in _resolved.parents
                       for _r in _roots):
                raise ValueError(
                    f'临时文件不在临时目录内拒绝登记清理: {file_path!r}'
                    '(确需清理外部文件显式 allow_external=True)')
        with self._lock:
            if getattr(self,'_cleaned',False) or getattr(self,'_cleaning',False): raise RuntimeError('资源管理器已清理/清理中拒绝注册')
            if any(str(_p) == str(file_path) for _p in self._temp_files):
                return  # 同临时文件去重,不重复 unlink
            if len(self._temp_files)>=4096: raise RuntimeError('资源注册表容量上限4096')
            self._temp_files.append(file_path)

    def register_thread(self, thread: threading.Thread):
        """注册线程:须 threading.Thread。"""
        if not isinstance(thread, threading.Thread):
            raise TypeError(f'thread 须 threading.Thread: {type(thread).__name__}')
        with self._lock:
            if getattr(self,'_cleaned',False) or getattr(self,'_cleaning',False): raise RuntimeError('资源管理器已清理/清理中拒绝注册')
            if any(_t is thread for _t in self._threads):
                return  # 同线程去重,不重复 join
            if len(self._threads)>=4096: raise RuntimeError('资源注册表容量上限4096')
            self._threads.append(thread)

    def register_cleanup_callback(self, callback: Callable):
        """注册清理回调函数:须 callable。"""
        if not callable(callback):
            raise TypeError(f'callback 须 callable: {type(callback).__name__}')
        with self._lock:
            if getattr(self,'_cleaned',False) or getattr(self,'_cleaning',False): raise RuntimeError('资源管理器已清理/清理中拒绝注册')
            if any(_c is callback or _c == callback
                   for _c in self._cleanup_callbacks):
                return  # 同回调去重,不重复执行清理
            if len(self._cleanup_callbacks)>=4096: raise RuntimeError('资源注册表容量上限4096')
            self._cleanup_callbacks.append(callback)

    def cleanup_all(self, force_retry=False):
        from core.bool_parsing import strict_bool as _sb
        force_retry=_sb(force_retry)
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

    @staticmethod
    def _cleanup_receipt_ok(_r):
        """cleanup回执统一 core.bool_parsing.receipt_ok 全标记互核:
        None(void)/True/1/'true'/成功dict 成功;False/0/'failed'/pending/
        空list/NaN/冲突标记(success真但ok假/degraded/stale/error_code)失败保留重试。"""
        from core.bool_parsing import receipt_ok as _rok
        return _rok(_r, none_ok=True) is True

    def _cleanup_callbacks_safe(self):
        """安全执行清理回调"""
        _failed = []
        for callback in list(self._cleanup_callbacks):
            try:
                _r=callback()
                import inspect as _insp
                if _insp.iscoroutine(_r) or _insp.isgenerator(_r) or _insp.isasyncgen(_r):
                    _r.close()
                    raise RuntimeError('async清理回调未await,拒绝假成功(保留待重试)')
                if not self._cleanup_receipt_ok(_r):
                    raise RuntimeError(f'callback failed: {_r!r}')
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
                import inspect as _insp2
                if _insp2.iscoroutine(_r) or _insp2.isgenerator(_r) or _insp2.isasyncgen(_r):
                    _r.close(); raise RuntimeError('async资源cleanup未await,拒绝假成功')
                if not self._cleanup_receipt_ok(_r): raise RuntimeError(f'cleanup returned failure: {_r!r}')
                elif cleanup_func is None and not hasattr(resource, 'cleanup') and not hasattr(resource, 'close'):
                    raise RuntimeError('资源无cleanup/close,无法证实清理(__del__恒存在不算成功)')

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
    def _attrs_bytes(data, _seen, _depth) -> int:
        """子类附加属性(__dict__/__slots__)递归计费,防bytes/list子类
        挂payload绕缓存字节预算。无法估算保守10**18。"""
        _tot = 0
        _d = getattr(data, '__dict__', None)
        if isinstance(_d, dict) and _d:
            _tot += SmartDataManager._estimate_bytes(_d, _seen, _depth + 1)
        for _cls in type(data).__mro__:
            _sl = _cls.__dict__.get('__slots__')
            if not _sl:
                continue
            for _sn in ([_sl] if isinstance(_sl, str) else list(_sl)):
                if _sn in ('__dict__', '__weakref__'):
                    continue
                try:
                    _tot += SmartDataManager._estimate_bytes(
                        getattr(data, _sn), _seen, _depth + 1)
                except AttributeError:
                    pass
                except Exception:
                    return 10**18
        return _tot

    @staticmethod
    def _estimate_bytes(data, _seen=None, _depth=0) -> int:
        if _depth>50:
            return 10**18
        if hasattr(data, 'memory_usage'):
            try:
                _v=int(data.memory_usage(deep=True).sum())
                if _v < 0:
                    return 10**18
                _attrs = getattr(data, 'attrs', None)
                if _attrs:
                    _v += SmartDataManager._estimate_bytes(_attrs, _seen, _depth+1)
                return _v
            except Exception:
                pass
        _dt = getattr(data, 'dtype', None)
        if _dt is not None and str(_dt) == 'object' and hasattr(data, 'flat'):
            # object数组nbytes只是指针表,元素本体须递归估算防预算绕过
            _seen=set() if _seen is None else _seen
            if id(data) in _seen:
                return 0
            _seen.add(id(data))
            _tot = int(getattr(data, 'nbytes', 0) or 0)
            for _x in data.flat:
                _tot += SmartDataManager._estimate_bytes(_x, _seen, _depth+1)
                if _tot > 10**17:
                    return 10**18
            return _tot
        _nb = getattr(data, 'nbytes', None)
        if isinstance(_nb, bool):
            return 10**18
        if isinstance(_nb, int):
            if _nb < 0:
                return 10**18
            _seen = set() if _seen is None else _seen
            if id(data) in _seen:
                return 0
            _seen.add(id(data))
            return _nb + SmartDataManager._attrs_bytes(data, _seen, _depth)
        if isinstance(data, str):
            _seen = set() if _seen is None else _seen
            _base = len(data.encode('utf-8', errors='replace'))
            if id(data) in _seen:
                return _base  # 本体按出现次数计,附加属性只计一次
            _seen.add(id(data))
            return _base + SmartDataManager._attrs_bytes(data, _seen, _depth)
        if isinstance(data, (bytes, bytearray)):
            _seen = set() if _seen is None else _seen
            if id(data) in _seen:
                return len(data)  # 本体按出现次数计,附加属性只计一次
            _seen.add(id(data))
            return len(data) + SmartDataManager._attrs_bytes(data, _seen, _depth)
        import sys as _sys
        if isinstance(data,(list,tuple,set,frozenset,dict)):
            _seen=set() if _seen is None else _seen
            if id(data) in _seen:
                return 0  # 共享子结构只计一次,防DAG指数爆炸
            if len(_seen) > 200000:
                return 10**18
            _seen.add(id(data))
            _extra = SmartDataManager._attrs_bytes(data, _seen, _depth)
            if isinstance(data,dict):
                return _sys.getsizeof(data)+_extra+sum(SmartDataManager._estimate_bytes(k,_seen,_depth+1)+SmartDataManager._estimate_bytes(v,_seen,_depth+1) for k,v in data.items())
            return _sys.getsizeof(data)+_extra+sum(SmartDataManager._estimate_bytes(x,_seen,_depth+1) for x in data)
        _base=max(0,_sys.getsizeof(data))
        _closure = getattr(data, '__closure__', None)
        if _closure:
            _seen=set() if _seen is None else _seen
            if id(data) in _seen: return 0
            _seen.add(id(data))
            _tot=_base
            for _cell in _closure:
                try: _tot+=SmartDataManager._estimate_bytes(_cell.cell_contents,_seen,_depth+1)
                except Exception: return 10**18
            return _tot
        _slots=[]
        for _cls in type(data).__mro__:
            _s=_cls.__dict__.get('__slots__')
            if _s: _slots.extend([_s] if isinstance(_s,str) else list(_s))
        if _slots:
            _seen=set() if _seen is None else _seen
            if id(data) in _seen: return 0
            _seen.add(id(data))
            _tot=_base
            for _sn in _slots:
                if _sn in ('__dict__','__weakref__'): continue
                try: _tot+=SmartDataManager._estimate_bytes(getattr(data,_sn),_seen,_depth+1)
                except AttributeError: pass
                except Exception: return 10**18
            _d=getattr(data,'__dict__',None)
            if isinstance(_d,dict): _tot+=SmartDataManager._estimate_bytes(_d,_seen,_depth+1)
            return _tot
        _d=getattr(data,'__dict__',None)
        if isinstance(_d,dict) and _depth<50:
            _seen=set() if _seen is None else _seen
            if id(data) in _seen: return 0
            _seen.add(id(data))
            return _base+SmartDataManager._estimate_bytes(_d,_seen,_depth+1)
        return _base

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
                return __import__('copy').deepcopy(data)

        elif copy_strategy == 'shallow':
            return data.copy(deep=False) if hasattr(data,'copy') else __import__('copy').copy(data)
        elif copy_strategy == 'deep':
            return data.copy(deep=True) if hasattr(data,'copy') and hasattr(data,'memory_usage') else __import__('copy').deepcopy(data)
        elif copy_strategy == 'view':
            # 无 view 语义的对象不得返回活引用冒充视图(外部改动
            # 毒化源数据);显式报错,调用方改用 deep/shallow
            _view = getattr(data, 'view', None)
            if not callable(_view):
                raise ValueError(
                    f'view策略不支持无view对象: {type(data).__name__},'
                    '拒绝返回活引用')
            _out = _view()
            if _out is data:
                raise ValueError('view()返回自身活引用,拒绝冒充视图')
            return _out
        else:
            raise ValueError(f"未知copy_strategy拒绝静默回落: {copy_strategy!r}")

    def cache_data(self, key: str, data: Any):
        """缓存数据:条数+字节双上限"""
        if not isinstance(key, str) or not key:
            return False  # key类型门:1与True不得同槽串号
        _size = self._estimate_bytes(data)
        if _size > self._max_cache_bytes:
            return False  # 单条超预算不入缓存,回执披露
        import copy as _copy
        try:
            _snapshot = _copy.deepcopy(data)  # 先复制成功再淘汰:失败不毁旧缓存
        except Exception:
            return False
        # deepcopy 后重估字节:自定义 __deepcopy__/共享结构展开
        # 可使快照远超入参估算,超预算拒绝入缓存(不淘汰旧缓存),
        # 记账以快照实测为准
        _size = self._estimate_bytes(_snapshot)
        if _size > self._max_cache_bytes:
            return False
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
            self._cache[key] = _snapshot
            self._entry_bytes[key] = _size
            self._cache_bytes += _size
            self._access_count[key] = 0
            return True

    def get_cached_data(self, key: str):
        """获取缓存数据"""
        if not isinstance(key, str) or not key:
            return None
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
