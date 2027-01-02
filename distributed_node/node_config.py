"""
分布式节点配置管理

提供节点的配置加载、验证和管理功能
"""

import os
import json
import threading
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional, Dict, Any
from loguru import logger

_WEAK_KEYS = frozenset({
    "password", "123456", "admin", "test", "letmein", "qwerty",
    "test-key", "changeme", "change-me", "example", "placeholder",
    "your-key", "your_key", "secret", "node-key",
})


def is_strong_api_key(key) -> bool:
    """批次4: 节点 API key 强度门槛 (此前任意非空弱 key 放行)。"""
    if not isinstance(key, str) or len(key) < 16:
        return False
    lowered = key.lower()
    if lowered in _WEAK_KEYS:
        return False
    if any(s in lowered for s in ("your-", "your_", "change-me", "changeme",
                    "example", "placeholder", "password", "123456", "qwerty", "letmein")):
        return False
    if len(set(key)) < 8:
        return False  # 重复字符/低熵
    if key.isdigit() or key.isalpha() and len(set(lowered)) < 10:
        return False
    _seq='0123456789abcdefghijklmnopqrstuvwxyz'
    if lowered in _seq or lowered in _seq[::-1]:
        return False
    return True



def _is_loopback_host(host) -> bool:
    h = str(host or '').strip().lower().strip('[]')
    if h == 'localhost' or h.endswith('.localhost'):
        return True
    try:
        import ipaddress
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def validate_master_host(host) -> str:
    """master_host 白名单:仅主机名/IPv4/IPv6,拒 userinfo(@)/片段(#)/
    查询(?)/路径/空白/协议头/反斜杠,防 URL 注入改道。返回规范值。"""
    if not isinstance(host, str):
        raise ValueError('master_host须字符串')
    h = host.strip()
    if h != host or not h or len(h) > 255:
        raise ValueError('master_host须非空<=255且无首尾空白')
    if any(c.isspace() or ord(c) < 32 for c in h) or any(c in h for c in '@#?/\\[]%_'):
        raise ValueError(f'master_host含非法字符拒绝: {host!r}')
    if '://' in h:
        raise ValueError('master_host不得带协议头')
    import ipaddress, re as _re
    try:
        return str(ipaddress.ip_address(h))  # IPv4/IPv6 规范化
    except ValueError:
        pass
    if ':' in h:
        raise ValueError(f'master_host非法IPv6/带端口拒绝: {host!r}')
    if all(c.isdigit() or c == '.' for c in h):
        raise ValueError(f'master_host非法IPv4拒绝: {host!r}')
    labels = h.rstrip('.').split('.')
    if h.endswith('.') or any(
            not _re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', lb)
            for lb in labels):
        raise ValueError(f'master_host主机名非法拒绝: {host!r}')
    return h.lower()


def validate_master_endpoint(host, port, scheme='http'):
    """返回 (host, scheme);非 loopback 明文 http 拒绝(安全默认,须 https)。"""
    h = validate_master_host(host)
    sch = str(scheme or '').strip().lower()
    if sch not in ('http', 'https'):
        raise ValueError(f'master_scheme须http/https: {scheme!r}')
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError(f'master_port须整数[1,65535]: {port!r}')
    if sch == 'http' and not _is_loopback_host(h):
        raise ValueError('非loopback主控明文http拒绝,请配置master_scheme=https')
    return h, sch


def master_base_url(config) -> str:
    """构造主控 base URL(复核防配置被事后改写);IPv6 加方括号。"""
    h, sch = validate_master_endpoint(
        getattr(config, 'master_host', None),
        getattr(config, 'master_port', None),
        getattr(config, 'master_scheme', 'http'))
    host_part = f'[{h}]' if ':' in h else h
    return f'{sch}://{host_part}:{config.master_port}'

@dataclass
class NodeConfig:
    """节点配置"""
    # 节点标识
    node_id: str = ""  # 自动生成UUID
    node_name: str = "Distributed Node"

    # 网络配置
    host: str = "127.0.0.1"  # fail-closed: explicit opt-in to expose
    port: int = 8900
    api_key: Optional[str] = None  # API认证密钥

    # 主控节点配置
    master_host: str = "localhost"
    master_port: int = 8888
    master_scheme: str = "http"  # 非loopback须https,明文http拒绝
    auto_register: bool = True  # 启动时自动注册到主控

    # 性能配置
    max_workers: int = 4  # 最大并发任务数
    task_timeout: int = 300  # 任务超时时间（秒）
    heartbeat_interval: int = 10  # 心跳间隔（秒）

    # 资源限制
    max_memory_mb: int = 4096  # 最大内存使用（MB）
    max_cpu_percent: float = 80.0  # 最大CPU使用率（%）

    # 日志配置
    log_level: str = "INFO"
    log_file: str = "logs/node.log"

    # 数据目录
    data_dir: str = "data/node_data"
    cache_dir: str = "cache/node_cache"

    # 节点能力配置（支持的任务类型）
    capabilities: list = None  # 支持的功能列表，None表示自动检测

    def __post_init__(self):
        """初始化后处理"""
        # 字符串"false"/非法值不得启用自动注册(fail-closed)
        try:
            from core.bool_parsing import strict_bool as _sb
            self.auto_register = _sb(self.auto_register, default=False) \
                if not isinstance(self.auto_register, bool) else self.auto_register
        except Exception:
            self.auto_register = self.auto_register is True
        # 数值范围校验(迭代109:max_workers=0任务永不执行,负数Semaphore抛错)
        import math as _m
        for _k,_lo,_hi in (('port',1,65535),('master_port',1,65535),
                           ('max_workers',1,64),('task_timeout',1,86400),
                           ('heartbeat_interval',1,3600),
                           ('max_memory_mb',64,1048576)):
            _v=getattr(self,_k)
            if isinstance(_v,bool) or not isinstance(_v,int) or not (_lo<=_v<=_hi):
                raise ValueError(f'{_k}须整数[{_lo},{_hi}]: {_v!r}')
        if isinstance(self.max_cpu_percent,bool) or \
                not isinstance(self.max_cpu_percent,(int,float)) or \
                not _m.isfinite(float(self.max_cpu_percent)) or \
                not (0<float(self.max_cpu_percent)<=100):
            raise ValueError(f'max_cpu_percent须(0,100]: {self.max_cpu_percent!r}')
        import re as _re
        for _f,_max in (('node_name',128),('host',255),('master_host',255),('data_dir',1024),('cache_dir',1024),('log_file',1024)):
            _v=getattr(self,_f)
            if not isinstance(_v,str) or not _v.strip() or len(_v)>_max:
                raise ValueError(f'{_f}须非空字符串<={_max}')
        self.master_host, self.master_scheme = validate_master_endpoint(
            self.master_host, self.master_port, self.master_scheme)
        if self.node_id and (not isinstance(self.node_id,str) or not _re.fullmatch(r'[A-Za-z0-9_.-]{1,128}',self.node_id) or '..' in self.node_id):
            raise ValueError('node_id身份非法')
        if not hasattr(self,'_explicit_node_id'):
            self._explicit_node_id = bool(self.node_id) or bool(os.getenv('NODE_ID'))
        # 复跑__post_init__不得把自动生成ID升级为显式覆盖已持久化身份
        if not isinstance(self.log_level,str) or self.log_level.strip().upper() not in ('DEBUG','INFO','WARNING','ERROR','CRITICAL'):
            raise ValueError(f'log_level非法: {self.log_level!r}')
        self.log_level=self.log_level.strip().upper()
        if not self.api_key:
            self.api_key=os.getenv('NODE_API_KEY') or None
        if os.getenv('NODE_ID'):
            _env_id = os.getenv('NODE_ID')
            if not _re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', _env_id) or '..' in _env_id:
                raise ValueError('NODE_ID环境变量身份非法,拒绝覆盖')
            self.node_id = _env_id
        self.node_id_persisted = False
        if not self.node_id:
            import uuid
            self.node_id = uuid.uuid4().hex[:16]

        # 能力只广告真实现:配置声明与实测求交,analysis/backtest等未实现不广告误派任务
        _detected = self._detect_capabilities()
        if self.capabilities is None:
            self.capabilities = _detected
        else:
            if isinstance(self.capabilities, (str, bytes)) or not isinstance(self.capabilities, (list, tuple)):
                raise ValueError(f"capabilities须为列表: {self.capabilities!r}")
            if len(self.capabilities)>64 or any(not isinstance(c,str) or len(c)>64 for c in self.capabilities):
                raise ValueError('capabilities数量/单项长度超限')
            _claimed = list(dict.fromkeys(str(c) for c in self.capabilities))
            _dropped = [c for c in _claimed if c not in _detected]
            if _dropped:
                logger.warning(f"配置声明未实现能力已剔除不广告: {_dropped[:20]} 共{len(_dropped)}项")
            self.capabilities = [c for c in _claimed if c in _detected]

    def _detect_capabilities(self) -> list:
        """只宣称真实现的能力: 节点执行器仅 data_import 真跑,
        analysis/backtest/optimization 是 NotImplemented 降级。
        旧实现按 import 到 pandas/scipy/sklearn 就宣称一堆能力,
        主控据此派任务全 degraded。"""
        capabilities = []
        try:
            from core.real_data_provider import RealDataProvider  # noqa
            capabilities.append("data_import")
        except Exception:
            pass
        logger.info(f"节点能力 (真实现): {capabilities}")
        return capabilities

    def persist_node_id(self) -> str:
        """node_id 持久化:显式ID优先于文件;原子写;失败标persisted=False。"""
        id_file = Path(os.getenv(
            'NODE_ID_FILE', str(Path(self.data_dir) / 'node_id')))
        try:
            if not getattr(self, '_explicit_node_id', False) and id_file.exists():
                saved = id_file.read_text(encoding='utf-8').strip()
                import re as _re2
                if saved and _re2.fullmatch(r'[A-Za-z0-9_.-]{1,128}',saved) and '..' not in saved:
                    self.node_id = saved
                    self.node_id_persisted = True
                    return saved
            id_file.parent.mkdir(parents=True, exist_ok=True)
            _tmp = id_file.with_name(f'node_id.{os.getpid()}.tmp')
            fd = os.open(_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(self.node_id)
            os.replace(_tmp, id_file)
            os.chmod(id_file, 0o600)
        except Exception as e:
            logger.warning(f"node_id 持久化失败: {e}")
            self.node_id_persisted = False
            self.node_id_persist_error = str(e)
            return self.node_id
        self.node_id_persisted = True
        return self.node_id

    @classmethod
    def load_from_file(cls, config_file: str) -> 'NodeConfig':
        """从文件加载配置"""
        config_path = Path(config_file)
        if config_path.exists():
            try:
                if config_path.stat().st_size > 1_000_000:
                    raise ValueError('配置文件超1MB拒绝物化')
                # 严格JSON:重复键(auto_register/host后值翻转)/NaN/Infinity拒绝,
                # 走下方 fail-closed 分支不复活自动注册/不暴露 host。
                from core.strict_json import strict_json_loads as _sj213
                data = _sj213(config_path.read_text(encoding='utf-8'))
                if not isinstance(data, dict):
                    raise ValueError("配置须为JSON对象")
                import dataclasses as _dc
                _known = {f.name for f in _dc.fields(cls)}
                _unknown = sorted(set(data) - _known)
                if _unknown:
                    raise ValueError(f"配置含未知字段拒绝假应用: {_unknown}")
                logger.info(f"从文件加载配置: {config_file}")
                _cfg = cls(**{k: v for k, v in data.items() if k in _known})
                if _unknown:
                    _cfg.config_unknown_fields = _unknown
                return _cfg
            except Exception as e:
                logger.error(f"加载配置文件失败: {e}")
                _cfg = cls(auto_register=False)  # 损坏fail-closed不复活注册
                _cfg.config_load_error = str(e)
                return _cfg
        else:
            logger.warning(f"配置文件不存在: {config_file}，fail-closed不自动注册")
            _cfg=cls(auto_register=False); _cfg.config_load_error='config_missing'; return _cfg

    @classmethod
    def load_from_env(cls) -> 'NodeConfig':
        """从环境变量加载配置"""
        return cls(
            node_id=os.getenv('NODE_ID', ''),
            node_name=os.getenv('NODE_NAME', 'Distributed Node'),
            host=os.getenv('NODE_HOST', '127.0.0.1'),  # 批次4 默认回环
            port=int(os.getenv('NODE_PORT', '8900')),
            api_key=os.getenv('NODE_API_KEY'),
            master_host=os.getenv('MASTER_HOST', 'localhost'),
            master_port=int(os.getenv('MASTER_PORT', '8888')),
            master_scheme=os.getenv('MASTER_SCHEME', 'http'),
            auto_register=os.getenv('AUTO_REGISTER', 'true').lower() == 'true',
            max_workers=int(os.getenv('MAX_WORKERS', '4')),
            task_timeout=int(os.getenv('TASK_TIMEOUT', '300')),
            heartbeat_interval=int(os.getenv('HEARTBEAT_INTERVAL', '10')),
            max_memory_mb=int(os.getenv('MAX_MEMORY_MB', '4096')),
            max_cpu_percent=float(os.getenv('MAX_CPU_PERCENT', '80.0')),
            log_level=os.getenv('LOG_LEVEL', 'INFO'),
            log_file=os.getenv('LOG_FILE', 'logs/node.log'),
            data_dir=os.getenv('DATA_DIR', 'data/node_data'),
            cache_dir=os.getenv('CACHE_DIR', 'cache/node_cache'),
        )

    def save_to_file(self, config_file: str):
        """保存配置到文件 (批次4: api_key 明文不落盘, 文件 0600)。

        密钥只经环境变量 NODE_API_KEY 注入; 配置文件里写 null 占位,
        避免密钥随配置备份/共享外泄。
        """
        config_path = Path(config_file)
        config_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            data = asdict(self)
            data["api_key"] = None
            _tmp = config_path.with_name(f"{config_path.name}.{os.getpid()}.tmp")
            fd = os.open(_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            os.replace(_tmp, config_path)  # 原子替换,崩溃不留半份配置
            os.chmod(config_path, 0o600)
            logger.info(f"配置已保存到: {config_file} (api_key 未落盘)"); return True
        except Exception as e:
            logger.error(f"保存配置文件失败: {e}"); return False

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典 (api_key 脱敏, 不外泄)"""
        data = asdict(self)
        data["api_key"] = "***" if self.api_key else None
        return data


# 全局配置实例(单例加锁:并发首访不得各建一份身份分叉)
_global_config: Optional[NodeConfig] = None
_global_config_lock = threading.RLock()


def get_node_config() -> NodeConfig:
    """获取全局节点配置"""
    global _global_config
    if _global_config is not None:
        return _global_config
    with _global_config_lock:
        if _global_config is None:
            # 优先从文件加载，其次环境变量
            config_file = os.getenv('NODE_CONFIG_FILE', 'distributed_node/node_config.json')
            if Path(config_file).exists():
                _cfg = NodeConfig.load_from_file(config_file)
                if getattr(_cfg, 'config_load_error', None):
                    _global_config = None
                    raise RuntimeError(f"节点配置加载失败拒绝默认身份运行: {_cfg.config_load_error}")
                _global_config = _cfg
            else:
                _global_config = NodeConfig.load_from_env()
        return _global_config


def set_node_config(config: NodeConfig):
    """设置全局节点配置"""
    global _global_config
    with _global_config_lock:
        _global_config = config
