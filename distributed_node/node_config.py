"""
分布式节点配置管理

提供节点的配置加载、验证和管理功能
"""

import os
import json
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
    return not any(s in lowered for s in
                   ("your-", "your_", "change-me", "changeme",
                    "example", "placeholder"))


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
        if not self.node_id:
            import uuid
            self.node_id = str(uuid.uuid4())[:8]

        # 如果未指定能力，自动检测
        if self.capabilities is None:
            self.capabilities = self._detect_capabilities()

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
        """node_id 持久化到 data_dir/node_id (0600): 重启后同一
        节点重注册更新地址, 不每次生成新 id 在主控堆僵尸节点。"""
        id_file = Path(os.getenv(
            'NODE_ID_FILE', str(Path(self.data_dir) / 'node_id')))
        try:
            if id_file.exists():
                saved = id_file.read_text(encoding='utf-8').strip()
                if saved:
                    self.node_id = saved
                    return saved
            id_file.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(id_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(self.node_id)
            os.chmod(id_file, 0o600)
        except Exception as e:
            logger.warning(f"node_id 持久化失败: {e}")
        return self.node_id

    @classmethod
    def load_from_file(cls, config_file: str) -> 'NodeConfig':
        """从文件加载配置"""
        config_path = Path(config_file)
        if config_path.exists():
            try:
                with open(config_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                logger.info(f"从文件加载配置: {config_file}")
                return cls(**data)
            except Exception as e:
                logger.error(f"加载配置文件失败: {e}")
                return cls()
        else:
            logger.warning(f"配置文件不存在: {config_file}，使用默认配置")
            return cls()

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
            fd = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            os.chmod(config_path, 0o600)
            logger.info(f"配置已保存到: {config_file} (api_key 未落盘)")
        except Exception as e:
            logger.error(f"保存配置文件失败: {e}")

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典 (api_key 脱敏, 不外泄)"""
        data = asdict(self)
        data["api_key"] = "***" if self.api_key else None
        return data


# 全局配置实例
_global_config: Optional[NodeConfig] = None


def get_node_config() -> NodeConfig:
    """获取全局节点配置"""
    global _global_config
    if _global_config is None:
        # 优先从文件加载，其次环境变量
        config_file = os.getenv('NODE_CONFIG_FILE', 'distributed_node/node_config.json')
        if Path(config_file).exists():
            _global_config = NodeConfig.load_from_file(config_file)
        else:
            _global_config = NodeConfig.load_from_env()
    return _global_config


def set_node_config(config: NodeConfig):
    """设置全局节点配置"""
    global _global_config
    _global_config = config
