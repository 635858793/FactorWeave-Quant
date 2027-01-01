"""
JIT配置管理器
用于加载和管理JIT配置文件
"""

import yaml
from pathlib import Path
from typing import Dict, List, Any, Optional
from loguru import logger


def _load_yaml_no_dup(text):
    """YAML 重复键拒绝静默覆盖(后值吞前值假配置)。"""
    class _Loader(yaml.SafeLoader):
        pass
    def _construct_mapping(loader, node, deep=False):
        keys = []
        for _k_node, _v_node in node.value:
            _k = loader.construct_object(_k_node, deep=deep)
            if _k in keys:
                raise ValueError(f'JIT config重复键拒绝: {_k!r}')
            keys.append(_k)
        return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)
    _Loader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)
    return yaml.load(text, Loader=_Loader)


def _validate_jit_nested(loaded):
    """嵌套段 schema:modules/functions.options/字符串字段/区间/
    strict bool 全校验,垃圾值整份拒绝不静默改 False/填默认。"""
    import math as _math
    from core.bool_parsing import is_valid_bool_value as _ivb
    _bool_keys = ('enabled', 'cache_enabled', 'fastmath_enabled',
                  'parallel_enabled', 'detailed_logging', 'auto_cleanup',
                  'compress_cache', 'cache', 'fastmath', 'parallel')
    def _check_bools(d, where):
        for _k in _bool_keys:
            if _k in d and not _ivb(d[_k]):
                raise ValueError(f'JIT {where}.{_k}须合法bool: {d[_k]!r}')
    def _check_str(d, keys, where, nonempty=()):
        for _k in keys:
            if _k in d:
                if not isinstance(d[_k], str) or len(d[_k]) > 4096:
                    raise ValueError(f'JIT {where}.{_k}须字符串: {d[_k]!r}')
                if _k in nonempty and not d[_k].strip():
                    raise ValueError(f'JIT {where}.{_k}须非空字符串')
    for _sec in ('global', 'auto_discovery', 'monitoring',
                 'cache_management'):
        _d = loaded.get(_sec)
        if isinstance(_d, dict):
            _check_bools(_d, _sec)
    _check_str(loaded.get('global') or {}, ('cache_dir',), 'global',
               nonempty=('cache_dir',))
    _check_str(loaded.get('monitoring') or {}, ('log_file',), 'monitoring')
    _check_str(loaded.get('cache_management') or {}, ('cache_dir',),
               'cache_management', nonempty=('cache_dir',))
    # 数值区间上界
    _ranges = {('monitoring', 'stats_interval'): (0, 86400),
               ('monitoring', 'performance_warning_threshold'): (0, 3600),
               ('cache_management', 'cleanup_interval'): (0, 3650),
               ('cache_management', 'max_cache_size'): (0, 10 ** 7),
               ('auto_discovery', 'scan_interval'): (0, 86400 * 30)}
    for (_sec, _k), (_lo, _hi) in _ranges.items():
        _d = loaded.get(_sec)
        if isinstance(_d, dict) and _k in _d:
            _v = _d[_k]
            if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                    or not _math.isfinite(_v) or not (_lo < _v <= _hi):
                raise ValueError(f'JIT {_sec}.{_k}区间非法: {_v!r}')
    # auto_discovery.modules 条目 schema
    _ad = loaded.get('auto_discovery') or {}
    _mods = _ad.get('modules')
    if _mods is not None:
        if len(_mods) > 512:
            raise ValueError('JIT auto_discovery.modules超512上限')
        _seen = set()
        for _m in _mods:
            _unk = set(_m) - {'name', 'pattern', 'enabled', 'description'}
            if _unk:
                raise ValueError(f'JIT module未知键: {sorted(map(str, _unk))}')
            _check_bools(_m, 'module')
            _check_str(_m, ('name', 'pattern', 'description'), 'module',
                       nonempty=('name',))
            if 'name' not in _m:
                raise ValueError('JIT module缺name')
            if _m['name'] in _seen:
                raise ValueError(f"JIT module重名拒绝: {_m['name']}")
            _seen.add(_m['name'])
    # functions 条目:priority 枚举/数值、字符串字段、options 深度
    _fns = loaded.get('functions') or []
    if len(_fns) > 4096:
        raise ValueError('JIT functions超4096上限')
    def _depth(v, _d=0):
        if _d > 16:
            raise ValueError('JIT options嵌套超16层')
        if isinstance(v, dict):
            if len(v) > 256 or any(not isinstance(_k, str) for _k in v):
                raise ValueError('JIT options键须字符串且<=256')
            for _x in v.values():
                _depth(_x, _d + 1)
        elif isinstance(v, list):
            if len(v) > 4096:
                raise ValueError('JIT options列表超4096')
            for _x in v:
                _depth(_x, _d + 1)
        elif isinstance(v, float) and not _math.isfinite(v):
            raise ValueError('JIT options非有限数值')
        elif not isinstance(v, (str, int, float, bool, type(None))):
            raise ValueError(f'JIT options值类型非法: {type(v).__name__}')
    for _fn in _fns:
        _check_bools(_fn, 'function')
        _check_str(_fn, ('module', 'category', 'description', 'signature'),
                   'function', nonempty=('module',))
        if 'priority' in _fn:
            _pv = _fn['priority']
            if isinstance(_pv, str):
                if _pv.strip().lower() not in ('high', 'medium', 'low',
                                                'critical'):
                    raise ValueError(f'JIT function priority非法: {_pv!r}')
                _fn['priority'] = _pv.strip().lower()
            elif isinstance(_pv, bool) or not isinstance(_pv, (int, float)) \
                    or not _math.isfinite(_pv) or not (0 <= _pv <= 1000):
                raise ValueError(f'JIT function priority非法: {_pv!r}')
        if 'options' in _fn:
            if not isinstance(_fn['options'], dict):
                raise ValueError('JIT function options须mapping')
            _depth(_fn['options'])


class JITConfigManager:
    """JIT配置管理器
    
    负责加载和管理JIT配置文件
    支持热更新配置
    """
    
    def __init__(self, config_path: Optional[str] = None):
        """初始化配置管理器
        
        Args:
            config_path: 配置文件路径，默认为config/jit_config.yaml
        """
        if config_path is None:
            config_path = str(Path(__file__).resolve().parents[1] / "config" / "jit_config.yaml")  # 锚定仓库根,不随CWD漂移
        
        self.config_path = Path(config_path)
        self._config: Dict[str, Any] = {}
        self._last_modified = None
        self._last_fingerprint = None
        
        # 加载配置
        self.load_config()
    
    def load_config(self) -> bool:
        """加载配置文件
        
        Returns:
            bool: 是否成功加载
        """
        try:
            # 单次打开:同一 fd 读字节算指纹再解析同一份字节,消除
            # 指纹与读入两次打开之间的 TOCTOU(换文件指纹与内容不一致)
            try:
                _fh = open(self.config_path, 'rb')
            except FileNotFoundError:
                logger.warning(f"配置文件不存在: {self.config_path}")
                # 文件已删/失效:旧配置不得继续冒充当前配置
                self._config = self._get_default_config()
                for _k in ('enabled','cache_enabled','fastmath_enabled','parallel_enabled'):
                    self._config['global'][_k] = False
                self._config.setdefault('auto_discovery',{})['enabled']=False
                self._config.setdefault('monitoring',{})['enabled']=False
                self._config.setdefault('cache_management',{})['auto_cleanup']=False
                self._last_fingerprint=None
                self._last_modified = None
                self.last_config_error = 'config_missing'
                return False
            with _fh as f:
                _st = __import__('os').fstat(f.fileno())
                import hashlib as _h
                if _st.st_size > 10 * 1024 * 1024:
                    raise ValueError('JIT config too large')
                _hh = _h.sha256()
                _raw = bytearray()
                while True:
                    _chunk = f.read(65536)
                    if not _chunk:
                        break
                    _raw.extend(_chunk)
                    if len(_raw) > 10 * 1024 * 1024:
                        raise ValueError('JIT config too large')
                    _hh.update(_chunk)
                if len(_raw) != _st.st_size:
                    raise ValueError('JIT config changed during read')
                _fp = (_st.st_mtime_ns, _st.st_size, _hh.hexdigest())
                current_modified = _st.st_mtime
                if _fp == getattr(self, '_last_fingerprint', None):
                    return True
                _loaded = _load_yaml_no_dup(bytes(_raw).decode('utf-8'))
                if not isinstance(_loaded, dict):
                    raise ValueError('JIT config empty/not a mapping')
                _unknown=set(_loaded)-{'global','auto_discovery','monitoring','cache_management','functions'}
                if _unknown:
                    raise ValueError(f'JIT config未知顶层键(拼写?): {sorted(_unknown)}')
                for _sec in ('global','auto_discovery','monitoring','cache_management'):
                    if _sec in _loaded and not isinstance(_loaded[_sec],dict):
                        raise ValueError(f'JIT config section {_sec} must be mapping')
                _mods=(_loaded.get('auto_discovery') or {}).get('modules')
                if _mods is not None and (not isinstance(_mods,list) or any(not isinstance(x,dict) for x in _mods)):
                    raise ValueError('JIT auto_discovery.modules must be list of mappings')
                _fns=_loaded.get('functions')
                if _fns is not None and (not isinstance(_fns,list) or any(not isinstance(x,dict) for x in _fns)):
                    raise ValueError('JIT config functions must be list of mappings')
                _inner={'global':{'enabled','cache_enabled','fastmath_enabled','parallel_enabled','cache_dir'},
                        'auto_discovery':{'enabled','modules','scan_interval','exclude_patterns','include_patterns'},
                        'monitoring':{'enabled','stats_interval','performance_warning_threshold','detailed_logging','log_file'},
                        'cache_management':{'auto_cleanup','cleanup_interval','max_cache_size','compress_cache','cache_dir'}}
                for _sec,_allowed in _inner.items():
                    _d=_loaded.get(_sec)
                    if isinstance(_d,dict):
                        _unk=set(_d)-_allowed
                        if _unk: raise ValueError(f'JIT config {_sec}未知键(拼写?): {sorted(_unk)}')
                _fn_allowed={'name','module','enabled','category','description','priority','cache','fastmath','parallel','signature','options'}
                _seen=set()
                for _fn in _fns or []:
                    _unk=set(_fn)-_fn_allowed
                    if _unk: raise ValueError(f'JIT function未知键(拼写?): {sorted(_unk)}')
                    _nm=_fn.get('name')
                    if not isinstance(_nm,str) or not _nm.strip(): raise ValueError('JIT function name须非空字符串')
                    if _nm in _seen: raise ValueError(f'JIT function重名拒绝静默吞: {_nm}')
                    _seen.add(_nm)
                _validate_jit_nested(_loaded)
                from core.bool_parsing import strict_bool as _sb
                for _sec in ('global','auto_discovery','monitoring','cache_management'):
                    _d = _loaded.get(_sec)
                    if isinstance(_d, dict):
                        for _k in list(_d):
                            if _k in ('enabled','cache_enabled','fastmath_enabled','parallel_enabled','detailed_logging','auto_cleanup','compress_cache'):
                                _d[_k] = _sb(_d[_k])  # iter178 垃圾bool静默改False报成功,改整份拒绝
                for _fn in _loaded.get('functions') or []:
                    if isinstance(_fn, dict):
                        for _bk in ('enabled','cache','fastmath','parallel'):
                            if _bk in _fn: _fn[_bk] = _sb(_fn[_bk])
                for _m in ((_loaded.get('auto_discovery') or {}).get('modules') or []):
                    if isinstance(_m, dict) and 'enabled' in _m:
                        _m['enabled'] = _sb(_m['enabled'])
                import math as _math
                _num_rules={('monitoring','stats_interval'):(0,None,True),('monitoring','performance_warning_threshold'):(0,None,False),('cache_management','cleanup_interval'):(0,None,True),('cache_management','max_cache_size'):(0,None,True),('auto_discovery','scan_interval'):(0,None,False)}
                _ad=_loaded.get('auto_discovery')
                if isinstance(_ad,dict):
                    for _pk in ('exclude_patterns','include_patterns'):
                        if _pk in _ad and (not isinstance(_ad[_pk],list) or len(_ad[_pk])>256 or any(not isinstance(x,str) for x in _ad[_pk])):
                            raise ValueError(f'JIT auto_discovery.{_pk}须字符串列表')
                # priority/options 已由 _validate_jit_nested 校验
                # (priority 支持 high/medium/low 枚举与数值)
                for (_sec,_k),(_lo,_hi,_int) in _num_rules.items():
                    _d=_loaded.get(_sec)
                    if isinstance(_d,dict) and _k in _d:
                        _v=_d[_k]
                        if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _math.isfinite(_v) or _v<=_lo or (_int and int(_v)!=_v):
                            raise ValueError(f'JIT config {_sec}.{_k}数值非法: {_v!r}')
                        if _int: _d[_k]=int(_v)
                self._config = _loaded
            
            self._last_modified = current_modified; self._last_fingerprint=_fp; self.last_config_error=None
            logger.info(f"已加载JIT配置文件: {self.config_path}")
            
            return True
            
        except Exception as e:
            logger.error(f"加载配置文件失败: {e}")
            self._config = self._get_default_config()
            for _k in ('enabled','cache_enabled','fastmath_enabled','parallel_enabled'):
                self._config['global'][_k] = False
            self._config.setdefault('auto_discovery',{})['enabled']=False
            self._config.setdefault('monitoring',{})['enabled']=False
            self._config.setdefault('cache_management',{})['auto_cleanup']=False
            self._last_fingerprint=None
            self.last_config_error = str(e)
            return False
    
    def reload_config(self) -> bool:
        """重新加载配置文件
        
        Returns:
            bool: 是否成功重新加载
        """
        logger.info("重新加载JIT配置...")
        return self.load_config()
    
    def get_config(self) -> Dict[str, Any]:
        """获取完整配置
        
        Returns:
            Dict[str, Any]: 完整的配置字典
        """
        return __import__('copy').deepcopy(self._config)
    
    def get_global_config(self) -> Dict[str, Any]:
        """获取全局配置
        
        Returns:
            Dict[str, Any]: 全局配置字典
        """
        return __import__('copy').deepcopy(self._config.get('global', {}))
    
    def get_functions_config(self) -> List[Dict[str, Any]]:
        """获取函数配置列表
        
        Returns:
            List[Dict[str, Any]]: 函数配置列表
        """
        return __import__('copy').deepcopy(self._config.get('functions', []))
    
    def get_function_config(self, name: str) -> Optional[Dict[str, Any]]:
        """获取指定函数的配置
        
        Args:
            name: 函数名称
        
        Returns:
            Optional[Dict[str, Any]]: 函数配置，如果不存在则返回None
        """
        functions = self.get_functions_config()
        for func_config in functions:
            if func_config.get('name') == name:
                return func_config
        return None
    
    def get_enabled_functions(self) -> List[Dict[str, Any]]:
        """获取启用的函数配置列表
        
        Returns:
            List[Dict[str, Any]]: 启用的函数配置列表
        """
        functions = self.get_functions_config()
        return [func for func in functions if func.get('enabled') is True]
    
    def get_auto_discovery_config(self) -> Dict[str, Any]:
        """获取自动发现配置
        
        Returns:
            Dict[str, Any]: 自动发现配置字典
        """
        return __import__('copy').deepcopy(self._config.get('auto_discovery', {}))
    
    def get_monitoring_config(self) -> Dict[str, Any]:
        """获取性能监控配置
        
        Returns:
            Dict[str, Any]: 性能监控配置字典
        """
        return __import__('copy').deepcopy(self._config.get('monitoring', {}))
    
    def get_cache_management_config(self) -> Dict[str, Any]:
        """获取缓存管理配置
        
        Returns:
            Dict[str, Any]: 缓存管理配置字典
        """
        return __import__('copy').deepcopy(self._config.get('cache_management', {}))
    
    def is_jit_enabled(self) -> bool:
        """检查JIT是否启用
        
        Returns:
            bool: JIT是否启用
        """
        global_config = self.get_global_config()
        return global_config.get('enabled') is True
    
    def is_cache_enabled(self) -> bool:
        """检查缓存是否启用
        
        Returns:
            bool: 缓存是否启用
        """
        global_config = self.get_global_config()
        return global_config.get('cache_enabled') is True
    
    def is_fastmath_enabled(self) -> bool:
        """检查快速数学运算是否启用
        
        Returns:
            bool: 快速数学运算是否启用
        """
        global_config = self.get_global_config()
        return global_config.get('fastmath_enabled') is True
    
    def is_parallel_enabled(self) -> bool:
        """检查并行计算是否启用
        
        Returns:
            bool: 并行计算是否启用
        """
        global_config = self.get_global_config()
        return global_config.get('parallel_enabled') is True
    
    def get_cache_dir(self) -> str:
        """获取缓存目录
        
        Returns:
            str: 缓存目录路径
        """
        global_config = self.get_global_config()
        return global_config.get('cache_dir', 'cache/numba')
    
    def is_auto_discovery_enabled(self) -> bool:
        """检查自动发现是否启用
        
        Returns:
            bool: 自动发现是否启用
        """
        auto_discovery_config = self.get_auto_discovery_config()
        return auto_discovery_config.get('enabled') is True
    
    def get_auto_discovery_modules(self) -> List[Dict[str, Any]]:
        """获取自动发现模块列表
        
        Returns:
            List[Dict[str, Any]]: 自动发现模块列表
        """
        auto_discovery_config = self.get_auto_discovery_config()
        return auto_discovery_config.get('modules', [])
    
    def is_monitoring_enabled(self) -> bool:
        """检查性能监控是否启用
        
        Returns:
            bool: 性能监控是否启用
        """
        monitoring_config = self.get_monitoring_config()
        return monitoring_config.get('enabled') is True
    
    def get_stats_interval(self) -> int:
        """获取性能统计间隔
        
        Returns:
            int: 统计间隔（秒）
        """
        monitoring_config = self.get_monitoring_config()
        return monitoring_config.get('stats_interval', 60)
    
    def is_detailed_logging_enabled(self) -> bool:
        """检查详细日志是否启用
        
        Returns:
            bool: 详细日志是否启用
        """
        monitoring_config = self.get_monitoring_config()
        return monitoring_config.get('detailed_logging') is True
    
    def get_performance_warning_threshold(self) -> float:
        """获取性能警告阈值
        
        Returns:
            float: 性能警告阈值（秒）
        """
        monitoring_config = self.get_monitoring_config()
        return monitoring_config.get('performance_warning_threshold', 1.0)
    
    def is_auto_cleanup_enabled(self) -> bool:
        """检查自动清理缓存是否启用
        
        Returns:
            bool: 自动清理缓存是否启用
        """
        cache_config = self.get_cache_management_config()
        return cache_config.get('auto_cleanup') is True
    
    def get_cleanup_interval(self) -> int:
        """获取缓存清理间隔
        
        Returns:
            int: 清理间隔（天）
        """
        cache_config = self.get_cache_management_config()
        return cache_config.get('cleanup_interval', 7)
    
    def get_max_cache_size(self) -> int:
        """获取最大缓存大小
        
        Returns:
            int: 最大缓存大小（MB）
        """
        cache_config = self.get_cache_management_config()
        return cache_config.get('max_cache_size', 1024)
    
    def is_compress_cache_enabled(self) -> bool:
        """检查缓存压缩是否启用
        
        Returns:
            bool: 缓存压缩是否启用
        """
        cache_config = self.get_cache_management_config()
        return cache_config.get('compress_cache') is True
    
    def update_function_config(self, name: str, updates: Dict[str, Any]) -> bool:
        """更新函数配置
        
        Args:
            name: 函数名称
            updates: 要更新的配置项
        
        Returns:
            bool: 是否成功更新
        """
        try:
            if not isinstance(updates,dict) or 'name' in updates:
                logger.warning("update_function_config禁止改名/非dict updates"); return False
            updates=__import__('copy').deepcopy(updates)  # options不留活引用
            _allowed={'module','enabled','category','description','priority','cache','fastmath','parallel','signature','options'}
            _unk=set(updates)-_allowed
            if _unk:
                logger.warning(f"update_function_config未知键拒绝(防写坏整份配置): {sorted(_unk)}")
                return False
            from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb_u
            for _bk in ('enabled','cache','fastmath','parallel'):
                if _bk in updates:
                    if not _ivb_u(updates[_bk]): return False
                    updates[_bk]=_sb(updates[_bk])
            for _sk in ('module','category','description','signature'):
                if _sk in updates and not isinstance(updates[_sk], str):
                    return False
            import math as _math
            if 'priority' in updates:
                _pv = updates['priority']
                if isinstance(_pv, str):
                    if _pv.strip().lower() not in ('high','medium','low','critical'):
                        return False
                    updates['priority'] = _pv.strip().lower()
                elif isinstance(_pv,bool) or not isinstance(_pv,(int,float)) \
                        or not _math.isfinite(_pv) or not (0 <= _pv <= 1000):
                    return False
            if 'options' in updates:
                if not isinstance(updates['options'], dict):
                    return False
                try:
                    _validate_jit_nested({'functions': [
                        {'name': '_probe', 'options': updates['options']}]})
                except Exception:
                    return False
            functions = self.get_functions_config()
            
            # 查找并更新函数配置
            for func_config in functions:
                if func_config.get('name') == name:
                    import copy as _copy
                    _snap = _copy.deepcopy(self._config)
                    func_config.update(updates)
                    self._config['functions'] = functions
                    if not self._save_config():
                        self._config = _snap
                        return False
                    return True
            
            logger.warning(f"未找到函数配置: {name}")
            return False
            
        except Exception as e:
            logger.error(f"更新函数配置失败: {e}")
            return False
    
    def _save_config(self) -> bool:
        """保存配置到文件
        
        Returns:
            bool: 是否成功保存
        """
        try:
            import os as _os, tempfile as _tf
            _fd, _tmp = _tf.mkstemp(dir=str(self.config_path.parent), suffix='.tmp')
            try:
                with _os.fdopen(_fd, 'w', encoding='utf-8') as f:
                    yaml.dump(self._config, f, allow_unicode=True, default_flow_style=False)
                _os.replace(_tmp, self.config_path)
            except Exception:
                try: _os.unlink(_tmp)
                except OSError: pass
                raise
            
            self._last_modified = self.config_path.stat().st_mtime
            logger.info(f"已保存JIT配置文件: {self.config_path}")
            
            return True
            
        except Exception as e:
            logger.error(f"保存配置文件失败: {e}")
            return False
    
    def _get_default_config(self) -> Dict[str, Any]:
        """获取默认配置
        
        Returns:
            Dict[str, Any]: 默认配置字典
        """
        return {
            'global': {
                'enabled': True,
                'cache_enabled': True,
                'fastmath_enabled': True,
                'parallel_enabled': False,
                'cache_dir': 'cache/numba'
            },
            'functions': [],
            'auto_discovery': {
                'enabled': True,
                'modules': []
            },
            'monitoring': {
                'enabled': True,
                'stats_interval': 60,
                'detailed_logging': False,
                'performance_warning_threshold': 1.0
            },
            'cache_management': {
                'auto_cleanup': False,
                'cleanup_interval': 7,
                'max_cache_size': 1024,
                'compress_cache': False
            }
        }


# 全局配置管理器:惰性单例,导入期不读文件
_jit_config_manager = None
def get_jit_config_manager():
    global _jit_config_manager
    if _jit_config_manager is None:
        _jit_config_manager = JITConfigManager()
    return _jit_config_manager
def __getattr__(name):
    if name == 'jit_config_manager':
        return get_jit_config_manager()
    raise AttributeError(name)
