"""
策略热重载管理器

提供策略的动态加载、卸载和重载功能，支持不重启系统的情况下更新策略
"""

from typing import Dict, List, Optional, Callable, Any
from dataclasses import dataclass, field
from enum import Enum
from loguru import logger
import importlib
import sys
import threading
from pathlib import Path
from datetime import datetime

class ReloadStatus(Enum):
    """重载状态"""
    IDLE = "idle"
    LOADING = "loading"
    RELOADING = "reloading"
    UNLOADING = "unloading"
    SUCCESS = "success"
    FAILED = "failed"


@dataclass
class ReloadResult:
    """重载结果(iter221构造校验:未来timestamp/空名/未知状态
    直构拒绝,不得伪造重载成功记录)"""
    strategy_name: str
    status: ReloadStatus
    message: str = ""
    timestamp: datetime = field(default_factory=datetime.now)
    error: Optional[Exception] = None

    def __post_init__(self):
        if not isinstance(self.strategy_name, str) \
                or not self.strategy_name.strip():
            raise ValueError(
                f'strategy_name须非空字符串: {self.strategy_name!r}')
        self.strategy_name = self.strategy_name.strip()
        if isinstance(self.status, str):
            try:
                self.status = ReloadStatus(self.status.strip().lower())
            except ValueError:
                raise ValueError(
                    f'status未知: {self.status!r}') from None
        if not isinstance(self.status, ReloadStatus):
            raise ValueError(f'status须ReloadStatus: {self.status!r}')
        if not isinstance(self.message, str):
            raise ValueError('message须字符串')
        if isinstance(self.timestamp, str):
            try:
                self.timestamp = datetime.fromisoformat(
                    self.timestamp.strip().replace('Z', '+00:00'))
            except ValueError:
                raise ValueError(
                    f'timestamp不可解析: {self.timestamp!r}') from None
        if not isinstance(self.timestamp, datetime):
            raise ValueError('timestamp须datetime')
        _now = datetime.now(self.timestamp.tzinfo) \
            if self.timestamp.tzinfo else datetime.now()
        if (self.timestamp - _now).total_seconds() > 300:
            raise ValueError(f'timestamp未来拒绝: {self.timestamp!r}')
        if self.error is not None \
                and not isinstance(self.error, BaseException):
            raise ValueError('error须Exception或None')
        if self.status == ReloadStatus.SUCCESS and self.error is not None:
            raise ValueError('SUCCESS结果不得带error')


@dataclass
class StrategyReloadInfo:
    """策略重载信息"""
    strategy_name: str
    module_path: str
    class_name: str
    version: str = "1.0.0"
    loaded_at: Optional[datetime] = None
    reloaded_count: int = 0
    is_active: bool = False
    loaded_class: Any = None  # 重载后真正加载的类 (旧版只 import 不留引用, 假成功)
    last_error: Optional[str] = None


class StrategyHotReloader:
    """策略热重载器"""
    
    def __init__(self):
        self._strategies: Dict[str, StrategyReloadInfo] = {}
        from collections import deque as _dq
        self._reload_history = _dq(maxlen=1000)
        self._reload_listeners: List[Callable[[ReloadResult], None]] = []
        self._lock = threading.RLock()
        self._strategy_locks: Dict[str, threading.RLock] = {}
        self._status = ReloadStatus.IDLE; self._active_reloads=0

    def _strategy_lock(self, name):
        with self._lock:
            if name not in self._strategy_locks and len(self._strategy_locks)>=4096:
                raise RuntimeError('策略锁表容量耗尽')
            return self._strategy_locks.setdefault(name, threading.RLock())
        
        logger.info("策略热重载器初始化完成")
    
    def register_strategy(self, strategy_name: str, module_path: str, 
                      class_name: str, version: str = "1.0.0"):
        """注册策略
        
        Args:
            strategy_name: 策略名称
            module_path: 模块路径
            class_name: 类名
            version: 策略版本
        """
        if not isinstance(strategy_name, str) or not strategy_name.strip() \
                or len(strategy_name.strip()) > 256:
            raise ValueError('strategy_name须非空字符串且≤256')
        strategy_name = strategy_name.strip()
        # iter216:module/class/version 注册期真校验,垃圾登记不得
        # 到 reload 才爆/假活跃;三者统一 strip 存规范值
        if not isinstance(module_path, str) or not module_path.strip() \
                or len(module_path.strip()) > 512 \
                or any(_ch.isspace() for _ch in module_path.strip()):
            raise ValueError(f'module_path须非空无空白字符串: {module_path!r}')
        module_path = module_path.strip()
        if not isinstance(class_name, str) or not class_name.strip() \
                or not class_name.strip().isidentifier():
            raise ValueError(f'class_name须合法标识符: {class_name!r}')
        class_name = class_name.strip()
        import re as _re_hr
        if not isinstance(version, str) \
                or not _re_hr.fullmatch(r'v?\d+(\.\d+)*', version.strip()) \
                or len(version.strip()) > 64:
            raise ValueError(f'version须数字版本格式(如1.2.3): {version!r}')
        version = version.strip()
        with self._lock:
            if strategy_name in self._strategies:
                raise ValueError(f"策略已注册拒绝覆盖: {strategy_name}")
            if len(self._strategies) >= 4096:
                raise ValueError('策略登记超4096上限拒绝')
            info = StrategyReloadInfo(
                strategy_name=strategy_name,
                module_path=module_path,
                class_name=class_name,
                version=version,
                loaded_at=None,
                reloaded_count=0,
                is_active=False
            )
            self._strategies[strategy_name] = info
            logger.info(f"注册策略: {strategy_name} v{version}")
    
    @staticmethod
    def _norm_name(strategy_name):
        """所有入口统一 strip(iter216):注册存规范名,注销/重载/
        查询带空白须命中同一登记,不再无法注销。非字符串返原值
        交各入口按未注册处理。"""
        return strategy_name.strip() if isinstance(strategy_name, str) \
            else strategy_name

    def unregister_strategy(self, strategy_name: str):
        """取消注册策略
        
        Args:
            strategy_name: 策略名称
        """
        strategy_name = self._norm_name(strategy_name)
        with self._lock:
            if strategy_name not in self._strategies:
                return False  # 未知名字不建锁防锁表毒化
        with self._strategy_lock(strategy_name):  # 迭代129: 与reload互斥防孤儿复活
         with self._lock:
            if strategy_name in self._strategies:
                _r = self._unload_strategy(strategy_name, final=True)
                if _r.status != ReloadStatus.SUCCESS:
                    raise RuntimeError(f"卸载失败拒绝取消注册: {_r.message}")
                del self._strategies[strategy_name]
                self._strategy_locks.pop(strategy_name, None)
                logger.info(f"取消注册策略: {strategy_name}")
                return True
            return False
    
    def reload_strategy(self, strategy_name: str) -> ReloadResult:
        strategy_name = self._norm_name(strategy_name)
        with self._lock:
            if strategy_name not in self._strategies:
                _disp = strategy_name if isinstance(strategy_name, str) \
                    and strategy_name.strip() else repr(strategy_name)
                return ReloadResult(strategy_name=_disp, status=ReloadStatus.FAILED,
                                    message=f"策略 {strategy_name} 未注册")
        with self._strategy_lock(strategy_name):  # 迭代129: 全过程互斥
            return self._reload_strategy_locked(strategy_name)

    def _reload_strategy_locked(self, strategy_name: str) -> ReloadResult:
        """重载单个策略
        
        Args:
            strategy_name: 策略名称
            
        Returns:
            ReloadResult: 重载结果
        """
        with self._lock:
            if strategy_name not in self._strategies:
                return ReloadResult(
                    strategy_name=strategy_name,
                    status=ReloadStatus.FAILED,
                    message=f"策略 {strategy_name} 未注册"
                )
            
            info = self._strategies[strategy_name]
            self._active_reloads=getattr(self,'_active_reloads',0)+1; self._status = ReloadStatus.RELOADING
        
        try:
            logger.info(f"开始重载策略: {strategy_name}")
            
            step1_result = self._unload_strategy(strategy_name)
            if step1_result.status != ReloadStatus.SUCCESS:
                self._notify_listeners(step1_result); self._reload_history.append(step1_result)
                return step1_result
            step2_result = self._load_strategy(strategy_name)
            if step2_result.status != ReloadStatus.SUCCESS:
                self._notify_listeners(step2_result); self._reload_history.append(step2_result)
                return step2_result
            
            with self._lock:
                info = self._strategies[strategy_name]
                info.reloaded_count += 1
                info.loaded_at = datetime.now()
            
            result = ReloadResult(
                strategy_name=strategy_name,
                status=ReloadStatus.SUCCESS,
                message=f"策略 {strategy_name} 重载成功",
                timestamp=datetime.now()
            )
            
            logger.info(f"策略重载成功: {strategy_name}")
            self._notify_listeners(result)
            self._reload_history.append(result)
            return result
            
        except Exception as e:
            logger.error(f"策略重载失败: {strategy_name}, 错误: {str(e)}")
            result = ReloadResult(
                strategy_name=strategy_name,
                status=ReloadStatus.FAILED,
                message=f"策略 {strategy_name} 重载失败: {str(e)}",
                error=e,
                timestamp=datetime.now()
            )
            self._notify_listeners(result)
            self._reload_history.append(result)
            return result
        finally:
            with self._lock:
                self._active_reloads=max(0,getattr(self,'_active_reloads',1)-1)
                self._status = ReloadStatus.RELOADING if self._active_reloads else ReloadStatus.IDLE
    
    def _unload_strategy(self, strategy_name: str, final: bool = False) -> ReloadResult:
        """卸载策略
        
        Args:
            strategy_name: 策略名称
            
        Returns:
            ReloadResult: 卸载结果
        """
        from core.bool_parsing import strict_bool as _sb_final
        final = _sb_final(final)  # "false" 不得触发终局墓碑
        try:
            info = self._strategies[strategy_name]
            module_name = info.module_path.replace('/', '.').replace('\\', '.').strip('.')
            if module_name.endswith('.py'):
                module_name = module_name[:-3]
            _shared = any(n != strategy_name and i.module_path.replace('/', '.').replace('\\', '.').strip('.').removesuffix('.py') == module_name
                          for n, i in self._strategies.items())
            if module_name in sys.modules and not _shared:
                del sys.modules[module_name]
                logger.debug(f"卸载模块: {module_name}")
            info.is_active = False
            info.loaded_class = None
            # 同步注销注册表,旧类不得仍被引擎实例化(终态复活)
            from core.strategy.strategy_registry import get_strategy_registry
            _reg = get_strategy_registry()
            if final:
                # 终局注销:墓碑+软删DB,防get_strategy_class回载复活
                if not _reg.unregister(strategy_name, for_reload=False):
                    # 注册表无此类时仍须墓碑:直接登记终态
                    with _reg._lock:
                        if len(_reg._tombstones) >= 8192 and strategy_name not in _reg._tombstones:
                            raise RuntimeError('墓碑容量耗尽拒绝终局注销')
                        _reg._tombstones[strategy_name] = True
            elif _reg.get_strategy_class(strategy_name) is not None and not _reg.unregister(strategy_name, for_reload=True):
                raise RuntimeError('注册表注销旧类失败')
            return ReloadResult(
                strategy_name=strategy_name,
                status=ReloadStatus.SUCCESS,
                message=f"策略 {strategy_name} 卸载成功"
            )
        except Exception as e:
            logger.error(f"策略卸载失败: {strategy_name}, 错误: {str(e)}")
            return ReloadResult(
                strategy_name=strategy_name,
                status=ReloadStatus.FAILED,
                message=f"策略 {strategy_name} 卸载失败: {str(e)}",
                error=e
            )
    
    def _load_strategy(self, strategy_name: str) -> ReloadResult:
        """加载策略
        
        Args:
            strategy_name: 策略名称
            
        Returns:
            ReloadResult: 加载结果
        """
        try:
            info = self._strategies[strategy_name]
            module_path = info.module_path
            
            module_name = module_path.replace('/', '.').replace('\\', '.').strip('.')
            if module_name.endswith('.py'):
                module_name = module_name[:-3]
            _was_loaded = module_name in sys.modules
            module = importlib.import_module(module_name)
            if _was_loaded:
                # 共享模块reload原地执行:先快照字典,中途抛错整体回滚防半更新毒化同模块策略
                _old_cls = getattr(module, info.class_name, None)
                _snap = dict(module.__dict__)
                try:
                    module = importlib.reload(module)
                except Exception:
                    module.__dict__.clear(); module.__dict__.update(_snap)
                    raise
                # 幽灵类清理:旧文件定义的类/函数新文件已删除则移除
                try:
                    import ast as _ast
                    _src = Path(module.__file__).read_text(encoding='utf-8')
                    _defined = {n.name for n in _ast.parse(_src).body
                                if isinstance(n, (_ast.ClassDef, _ast.FunctionDef, _ast.AsyncFunctionDef))}
                    for _k, _v in list(module.__dict__.items()):
                        if _k not in _defined and getattr(_v, '__module__', None) == module_name \
                                and isinstance(_v, type):
                            del module.__dict__[_k]
                except Exception as _ge:
                    raise RuntimeError(f'幽灵类清理失败拒绝报成功: {_ge}')
                if getattr(module, info.class_name, None) is _old_cls and _old_cls is not None:
                    logger.warning(f"共享模块reload后类对象未更新(文件可能未变): {module_name}")
            strategy_class = getattr(module, info.class_name)
            if not isinstance(strategy_class, type):
                raise TypeError(f"{info.class_name} 不是类")
            try:
                from core.strategy.base_strategy import BaseStrategy as _BS
                if not issubclass(strategy_class, _BS):
                    raise TypeError(f"{info.class_name} 非BaseStrategy子类")
            except ImportError:
                raise
            # 真实例化验证: 仅当签名确需必填参才跳过,构造内部TypeError不得吞成成功
            import inspect as _ins
            _req=[q for q in _ins.signature(strategy_class).parameters.values()
                  if q.default is _ins.Parameter.empty and q.kind in (q.POSITIONAL_ONLY,q.POSITIONAL_OR_KEYWORD,q.KEYWORD_ONLY)]
            if not _req:
                strategy_class()
            info.loaded_class = strategy_class
            info.is_active = True
            # 同模块其他策略刷新到新类,不留旧类冒充活跃
            for _n,_i in self._strategies.items():
                _norm=lambda _p: _p.replace('/', '.').replace('\\', '.').strip('.').removesuffix('.py')
                if _n!=strategy_name and _norm(_i.module_path)==_norm(info.module_path) and _i.is_active:
                    _c=getattr(module,_i.class_name,None)
                    if not isinstance(_c,type):
                        _i.is_active=False; _i.loaded_class=None
                        _i.last_error=f'same_module_class_missing:{_i.class_name}'
                        self.last_reload_error=_i.last_error
                        logger.error(f"同模块策略类缺失置inactive: {_n} {_i.last_error}")
                    else:
                        _i.loaded_class=_c
                        try:
                            from core.strategy.strategy_registry import get_strategy_registry as _gr
                            _rok=__import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok
                            _r=_gr()
                            if _r.get_strategy_class(_n) is not _c:
                                if not _rok(_r.unregister(_n, for_reload=True)):
                                    raise RuntimeError('same_module_unregister_failed')
                                if not _rok(_r.register(_n,_c)):
                                    raise RuntimeError('same_module_register_failed')
                            _i.last_error=None
                        except Exception as _se:
                            _i.is_active=False; _i.loaded_class=None
                            _i.last_error=f'same_module_registry_sync_failed:{_se}'
                            self.last_reload_error=_i.last_error
                            logger.error(f"同模块策略注册表同步失败置inactive: {_n} {_se}")
            # 同步注册表,引擎不跑旧类;同步失败整体失败
            try:
                from core.strategy.strategy_registry import get_strategy_registry
                _reg = get_strategy_registry()
                if _reg.get_strategy_class(strategy_name) is not None:
                    # 同名不同类注册表拒绝覆盖时先注销再注册
                    if _reg.get_strategy_class(strategy_name) is not strategy_class:
                        if not _reg.unregister(strategy_name, for_reload=True):
                            raise RuntimeError('注册表注销旧类失败')
                        if not _reg.register(strategy_name, strategy_class):
                            raise RuntimeError('注册表注册新类失败')
                elif not _reg.register(strategy_name, strategy_class):
                    raise RuntimeError('注册表注册新类失败')
            except Exception:
                info.is_active = False; info.loaded_class = None
                raise
            logger.debug(f"加载策略类: {info.class_name}")
            
            return ReloadResult(
                strategy_name=strategy_name,
                status=ReloadStatus.SUCCESS,
                message=f"策略 {strategy_name} 加载成功"
            )
        except Exception as e:
            try:
                _info=self._strategies.get(strategy_name)
                if _info is not None:
                    _info.is_active=False
                    _info.loaded_class=None  # 旧类不得冒充可用
                from core.strategy.strategy_registry import get_strategy_registry
                _reg = get_strategy_registry()
                if _reg.get_strategy_class(strategy_name) is not None and not _reg.unregister(strategy_name, for_reload=True):
                    logger.error(f'加载失败清理注销未完成,旧类仍可路由: {strategy_name}')
                    self.last_cleanup_error=f'unregister_failed:{strategy_name}'
            except Exception as _ce:
                logger.error(f'加载失败清理异常: {_ce}'); self.last_cleanup_error=str(_ce)
            logger.error(f"策略加载失败: {strategy_name}, 错误: {str(e)}")
            return ReloadResult(
                strategy_name=strategy_name,
                status=ReloadStatus.FAILED,
                message=f"策略 {strategy_name} 加载失败: {str(e)}",
                error=e
            )
    
    def reload_all_strategies(self) -> List[ReloadResult]:
        """重载所有策略
        
        Returns:
            List[ReloadResult]: 重载结果列表
        """
        results = []
        strategy_names = list(self._strategies.keys())
        
        logger.info(f"开始重载所有策略: {len(strategy_names)} 个")
        
        for strategy_name in strategy_names:
            result = self.reload_strategy(strategy_name)
            results.append(result)
        
        success_count = sum(1 for r in results if r.status == ReloadStatus.SUCCESS)
        logger.info(f"重载完成: 成功 {success_count}/{len(results)}")
        
        return results
    
    def reload_strategies_by_pattern(self, pattern: str) -> List[ReloadResult]:
        """按模式重载策略
        
        Args:
            pattern: 策略名称模式（支持通配符 *）
            
        Returns:
            List[ReloadResult]: 重载结果列表
        """
        import fnmatch
        if not isinstance(pattern, str) or not pattern.strip():
            self.last_pattern_reload = {
                'pattern': pattern, 'matched_count': 0,
                'error': 'invalid_pattern'}
            raise ValueError(f'pattern须非空字符串: {pattern!r}')
        pattern = pattern.strip()
        matched_strategies = [
            name for name in self._strategies.keys()
            if fnmatch.fnmatch(name, pattern)
        ]
        self.last_pattern_reload = {
            'pattern': pattern,
            'matched_count': len(matched_strategies),
            'matched': list(matched_strategies)}
        if not matched_strategies:
            # iter221:无匹配显式披露——返[]与全部成功不可区分,
            # 拼写错误不得冒充已重载;留痕+抛错
            self.last_pattern_reload['error'] = 'no_match'
            logger.warning(f"按模式重载无匹配策略: {pattern}")
            raise ValueError(f'pattern无匹配策略拒绝假成功: {pattern!r}')

        logger.info(f"按模式重载策略: {pattern}, 匹配 {len(matched_strategies)} 个")
        
        results = []
        for strategy_name in matched_strategies:
            result = self.reload_strategy(strategy_name)
            results.append(result)
        
        return results
    
    def add_reload_listener(self, listener: Callable[[ReloadResult], None]):
        """添加重载监听器
        
        Args:
            listener: 重载监听器函数
        """
        if not callable(listener):
            raise TypeError('重载监听器须callable')
        # iter221:async监听器假订阅拒绝——同步通知路径调用只会
        # 产生coroutine never awaited永不执行;含partial包装与
        # async __call__ 对象。须改同步监听器(内部自行调度)。
        import inspect as _ins_hr
        _target = listener
        while hasattr(_target, 'func'):
            _target = _target.func
        if _ins_hr.iscoroutinefunction(_target) \
                or _ins_hr.iscoroutinefunction(
                    getattr(type(listener), '__call__', None)):
            raise TypeError(
                '重载监听器不得为async函数(同步通知永不await): '
                f'{getattr(listener, "__name__", listener)!r}')
        _name = getattr(listener, '__name__', repr(listener))
        with self._lock:
            if len(self._reload_listeners)>=128: raise ValueError('重载监听器超128上限')
            if listener not in self._reload_listeners: self._reload_listeners.append(listener)
            logger.debug(f"添加重载监听器: {_name}")
    
    def remove_reload_listener(self, listener: Callable[[ReloadResult], None]):
        """移除重载监听器
        
        Args:
            listener: 重载监听器函数
        """
        _name = getattr(listener, '__name__', repr(listener))
        with self._lock:
            if listener in self._reload_listeners:
                self._reload_listeners.remove(listener)
                logger.debug(f"移除重载监听器: {_name}")
    
    def _notify_listeners(self, result: ReloadResult):
        """通知所有监听器
        
        Args:
            result: 重载结果
        """
        for listener in list(self._reload_listeners):
            try:
                _r = listener(__import__('copy').deepcopy(result))
                if __import__('inspect').isawaitable(_r):
                    # 同步函数返回coroutine同样永不执行:关闭防
                    # warning并留痕,不冒充已通知
                    if hasattr(_r, 'close'):
                        _r.close()
                    self.last_listener_error = (
                        'async_listener_result_not_awaited: '
                        f'{getattr(listener, "__name__", listener)!r}')
                    logger.error(f"重载监听器返回awaitable未执行: {listener!r}")
            except Exception as e:
                self.last_listener_error = str(e)
                logger.error(f"重载监听器执行失败: {str(e)}")
    
    def get_strategy_info(self, strategy_name: str) -> Optional[StrategyReloadInfo]:
        """获取策略重载信息
        
        Args:
            strategy_name: 策略名称
            
        Returns:
            Optional[StrategyReloadInfo]: 策略重载信息，如果不存在则返回None
        """
        _i=self._strategies.get(self._norm_name(strategy_name))
        return __import__('copy').deepcopy(_i) if _i is not None else None
    
    def get_all_strategies(self) -> List[str]:
        """获取所有注册的策略名称"""
        return list(self._strategies.keys())
    
    def get_reload_history(self, limit: int = 100) -> List[ReloadResult]:
        """获取重载历史
        
        Args:
            limit: 返回的最大历史记录数
            
        Returns:
            List[ReloadResult]: 重载历史记录
        """
        if not isinstance(limit,int) or isinstance(limit,bool) or limit<=0:
            return []
        return (__import__('copy').deepcopy(list(self._reload_history)[-limit:] if isinstance(limit,int) and not isinstance(limit,bool) and limit>0 else [])
                if isinstance(limit, int) and not isinstance(limit, bool)
                and limit > 0 else [])
    
    def get_status(self) -> ReloadStatus:
        """获取当前状态"""
        return __import__('copy').deepcopy(self._status)
    
    def clear_history(self):
        """清空重载历史"""
        with self._lock:
            self._reload_history.clear()
            logger.info("重载历史已清空")
    
    def get_statistics(self) -> Dict[str, Any]:
        """获取统计信息
        
        Returns:
            Dict[str, Any]: 统计信息字典
        """
        with self._lock:
            total_reloads = sum(info.reloaded_count for info in self._strategies.values())
            success_reloads = sum(
                1 for result in self._reload_history
                if result.status == ReloadStatus.SUCCESS
            )
            failed_reloads = sum(
                1 for result in self._reload_history
                if result.status == ReloadStatus.FAILED
            )
            
            return {
                "total_strategies": len(self._strategies),
                "total_reloads": total_reloads,
                "success_reloads": success_reloads,
                "failed_reloads": failed_reloads,
                "current_status": self._status.value,
                "reload_history_size": len(self._reload_history)
            }


_hot_reloader_lock=threading.Lock()
def get_strategy_hot_reloader() -> StrategyHotReloader:
    with _hot_reloader_lock:
        if not hasattr(get_strategy_hot_reloader, '_instance'):
            get_strategy_hot_reloader._instance = StrategyHotReloader()
        return get_strategy_hot_reloader._instance
