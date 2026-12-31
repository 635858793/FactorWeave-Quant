"""
分布式节点服务器主程序

启动FastAPI服务器并提供节点功能
"""

import sys
import uvicorn
from pathlib import Path
from loguru import logger

# 添加项目根目录到路径
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from distributed_node.api.routes import app
from distributed_node.node_config import get_node_config, set_node_config, NodeConfig


def register_with_master(config: NodeConfig) -> bool:
    """
    向主控节点注册当前Worker节点

    Args:
        config: 节点配置

    Returns:
        注册是否成功
    """
    if not config.auto_register:
        logger.info("自动注册已禁用，跳过向主控注册")
        return False

    try:
        import requests
        import socket

        master_url = f"http://{config.master_host}:{config.master_port}/api/v1/nodes/register"

        node_info = {
            "node_id": config.node_id,
            "node_name": config.node_name,
            "host": socket.gethostbyname(socket.gethostname()),
            "port": config.port,
            "max_workers": config.max_workers,
            "capabilities": config.capabilities or [],
            "status": "active"
        }

        headers = {}
        if config.api_key:
            headers["X-API-Key"] = config.api_key

        logger.info(f"正在向主控节点注册: {master_url}")
        logger.info(f"节点信息: {node_info}")

        response = requests.post(
            master_url,
            json=node_info,
            headers=headers,
            timeout=10
        )

        if response.status_code in (200, 201):
            try: _body = response.json()
            except Exception: _body = {}
            _node = _body.get('node', _body) if isinstance(_body, dict) else {}
            _nid = _node.get('node_id') or _body.get('node_id') if isinstance(_body, dict) else None
            _ok = _body.get('success', _body.get('status')) if isinstance(_body,dict) else None
            if _nid is None or str(_nid) != str(config.node_id) or _ok is False or str(_ok).lower() in ('false','error','failed','rejected'):
                logger.warning("注册回执无node_id/失败标记,拒绝报成功"); return False
            logger.info(f"向主控节点注册成功: {config.node_name} ({config.node_id})")
            return True
        elif response.status_code == 409:
            # 409可能残留旧地址/能力,未核对不得报成功串绑
            try: _body = response.json()
            except Exception: _body = {}
            _node = _body.get('node', _body) if isinstance(_body,dict) else {}
            if _node.get('node_id')==config.node_id and int(_node.get('port',-1))==int(config.port):
                return True
            logger.warning(f"节点409冲突且身份未核对一致,拒绝报成功: {config.node_name}")
            return False
        else:
            logger.warning(f"向主控节点注册失败: HTTP {response.status_code} - {response.text}")
            return False

    except requests.exceptions.ConnectionError:
        logger.warning(f"无法连接到主控节点 {config.master_host}:{config.master_port}，跳过注册")
        return False
    except requests.exceptions.Timeout:
        logger.warning(f"向主控节点注册超时 {config.master_host}:{config.master_port}")
        return False
    except Exception as e:
        logger.error(f"向主控节点注册异常: {e}")
        return False


def _heartbeat_loop(config: NodeConfig, stop_event):
    """注册重试 + 周期心跳: 旧实现启动时注册一次就完事, 主控
    重启/节点换址后心跳过期被降 inactive 且永不恢复。"""
    import requests
    import socket
    base = f"http://{config.master_host}:{config.master_port}"
    headers = {"X-API-Key": config.api_key} if config.api_key else {}
    registered = False
    backoff = 2.0
    _hb_failures = 0
    while not stop_event.is_set():
        try:
            if not registered:
                payload = {
                    "node_id": config.node_id,
                    "node_name": config.node_name,
                    "host": socket.gethostbyname(socket.gethostname()),
                    "port": config.port,
                    "max_workers": config.max_workers,
                    "capabilities": config.capabilities or [],
                    "status": "active",
                }
                resp = requests.post(
                    f"{base}/api/v1/nodes/register", json=payload,
                    headers=headers, timeout=10)
                if resp.status_code == 409:
                    try: _b = resp.json()
                    except Exception: _b = {}
                    _n = _b.get('node', _b) if isinstance(_b,dict) else {}
                    registered = _n.get('node_id')==config.node_id and int(_n.get('port',-1))==int(config.port)
                elif resp.status_code in (200, 201):
                    try: _b = resp.json()
                    except Exception: _b = {}
                    _n = _b.get('node', _b) if isinstance(_b, dict) else {}
                    _nid = _n.get('node_id') or (_b.get('node_id') if isinstance(_b, dict) else None)
                    registered = _nid is not None and str(_nid) == str(config.node_id) and _b.get('success') is not False and str(_b.get('status','')).lower() not in ('false','error','failed','rejected')
                else:
                    registered = False
                if registered:
                    logger.info("向主控注册成功 (心跳线程)")
                    backoff = 2.0
                else:
                    logger.warning(
                        f"向主控注册失败 HTTP {resp.status_code}, "
                        f"{backoff:.0f}s 后重试")
                    stop_event.wait(backoff)
                    backoff = min(backoff * 2, 60.0)
                    continue
            else:
                resp = requests.post(
                    f"{base}/api/v1/nodes/heartbeat",
                    json={"node_id": config.node_id,
                          "host": socket.gethostbyname(
                              socket.gethostname()),
                          "port": config.port,
                          "capabilities": config.capabilities or []},
                    headers=headers, timeout=10)
                if resp.status_code == 404:
                    registered = False
                    stop_event.wait(backoff); backoff=min(backoff*2,60.0); continue
                if resp.status_code in (401,403):
                    # 凭据问题紧重试不自愈:长退避
                    registered=False; logger.error(f"心跳鉴权失败 HTTP {resp.status_code},长退避")
                    stop_event.wait(300); continue
                if resp.status_code != 200:
                    _hb_failures += 1
                    logger.warning(f"心跳失败 HTTP {resp.status_code} ({_hb_failures}/3)")
                    if _hb_failures >= 3:
                        registered = False; _hb_failures = 0
                else:
                    try: _hb=_b2=resp.json()
                    except Exception: _hb={}
                    if isinstance(_hb,dict) and (_hb.get('success') is False or str(_hb.get('status','')).lower() in ('false','error','failed','rejected')):
                        _hb_failures += 1
                        if _hb_failures >= 3:
                            registered=False; _hb_failures=0
                    else:
                        _hb_failures = 0
        except Exception as e:
            logger.warning(f"注册/心跳异常: {type(e).__name__}")
            registered = False
            stop_event.wait(backoff)
            backoff = min(backoff * 2, 60.0)
            continue
        stop_event.wait(max(1, config.heartbeat_interval))


def setup_logging(config: NodeConfig):
    """设置日志"""
    log_file = Path(config.log_file)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    
    # 配置loguru
    logger.remove()  # 移除默认处理器
    
    # 添加控制台输出
    logger.add(
        sys.stdout,
        level=config.log_level,
        format="<green>{time:YYYY-MM-DD HH:mm:ss}</green> | <level>{level: <8}</level> | <cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - <level>{message}</level>"
    )
    
    # 添加文件输出
    logger.add(
        config.log_file,
        level=config.log_level,
        format="{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | {name}:{function}:{line} - {message}",
        rotation="10 MB",
        retention="7 days",
        encoding="utf-8"
    )
    
    logger.info(f"日志系统初始化完成，级别: {config.log_level}")


def create_directories(config: NodeConfig):
    """创建必要的目录"""
    dirs = [
        Path(config.data_dir),
        Path(config.cache_dir),
        Path(config.log_file).parent
    ]
    
    for dir_path in dirs:
        dir_path.mkdir(parents=True, exist_ok=True)
        logger.debug(f"创建目录: {dir_path}")


def start_server(config: NodeConfig = None, debug: bool = False):
    """
    启动节点服务器
    
    Args:
        config: 节点配置，如果为None则自动加载
        debug: 调试模式
    """
    # 加载配置
    if config is None:
        config = get_node_config()
    else:
        set_node_config(config)
    
    # 设置日志
    setup_logging(config)
    
    # 创建目录
    create_directories(config)
    
    # 打印配置信息
    logger.info("="*80)
    logger.info("分布式节点服务器启动")
    logger.info("="*80)
    logger.info(f"节点ID: {config.node_id}")
    logger.info(f"节点名称: {config.node_name}")
    logger.info(f"监听地址: {config.host}:{config.port}")
    logger.info(f"主控节点: {config.master_host}:{config.master_port}")
    logger.info(f"最大工作线程: {config.max_workers}")
    logger.info(f"任务超时: {config.task_timeout}秒")
    logger.info(f"API认证: {'启用' if config.api_key else '禁用'}")
    logger.info("="*80)
    
    config.persist_node_id()
    if config.auto_register and not getattr(config, 'node_id_persisted', False):
        # 未落盘每重启新ID堆僵尸节点:拒绝自动注册,明示ephemeral降级
        logger.error("node_id未落盘,拒绝自动注册(ephemeral),请修复data_dir写权限")
        config.auto_register = False
        config.ephemeral = True
    # 注册+心跳后台线程 (重试/周期), 不再只注册一次
    import threading
    _stop = threading.Event()
    _hb = None
    if config.auto_register:
        _hb = threading.Thread(
            target=_heartbeat_loop, args=(config, _stop),
            name='NodeHeartbeat', daemon=True)
        _hb.start()
    
    # 启动FastAPI服务器
    try:
        uvicorn.run(
            app,
            host=config.host,
            port=config.port,
            log_level=config.log_level.lower(),
            access_log=True,
            reload=debug
        )
    except KeyboardInterrupt:
        logger.info("接收到中断信号，正在关闭服务器...")
    except Exception as e:
        logger.error(f"服务器启动失败: {e}")
        raise
    finally:
        _stop.set()
        logger.info("服务器已关闭")


if __name__ == "__main__":
    import argparse
    
    parser = argparse.ArgumentParser(description="分布式节点服务器")
    parser.add_argument("--config", type=str, help="配置文件路径")
    parser.add_argument("--host", type=str, help="监听地址")
    parser.add_argument("--port", type=int, help="监听端口")
    parser.add_argument("--node-name", type=str, help="节点名称")
    parser.add_argument("--debug", action="store_true", help="调试模式")
    parser.add_argument("--log-level", type=str, choices=["DEBUG", "INFO", "WARNING", "ERROR"],
                       help="日志级别")
    
    args = parser.parse_args()
    
    # 加载配置
    if args.config:
        config = NodeConfig.load_from_file(args.config)
    else:
        config = get_node_config()
    
    # 命令行参数覆盖
    if args.host:
        config.host = args.host
    if args.port:
        config.port = args.port
    if args.node_name:
        config.node_name = args.node_name
    if args.log_level:
        config.log_level = args.log_level
    config.__post_init__()  # CLI覆盖后复跑校验
    
    # 启动服务器
    start_server(config, debug=args.debug)

