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


def _advertise_host(config) -> str:
    """广告地址须与实际 bind 一致:绑回环不广告 LAN IP。"""
    host = str(getattr(config, 'host', '127.0.0.1') or '127.0.0.1')
    if host in ('0.0.0.0', '::', ''):
        import socket
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return '127.0.0.1'
    return host

def _node_status(config) -> str:
    """readiness:停机/调度器死=unavailable,端口未监听=starting,监听中=active。"""
    try:
        from distributed_node.api import routes as _routes
        if getattr(_routes, '_node_stopping', False):
            return 'unavailable'
        _ex = getattr(_routes, '_task_executor', None)
        if _ex is not None:
            if getattr(_ex, '_stopping', False):
                return 'unavailable'
            _sched = getattr(_ex, '_scheduler_task', None)
            if _sched is None or _sched.done():
                return 'unavailable'
    except Exception:
        return 'unavailable'
    # 端口有人听不证明是本节点:本进程executor未建=starting,不冒充active路由
    try:
        from distributed_node.api import routes as _r2
        if getattr(_r2, '_task_executor', None) is None:
            return 'starting'
    except Exception:
        return 'unavailable'
    import socket
    host = str(getattr(config, 'host', '127.0.0.1') or '127.0.0.1')
    probe = '127.0.0.1' if host in ('0.0.0.0', '::', '') else host
    try:
        with socket.create_connection((probe, int(config.port)), timeout=1.0):
            return 'active'
    except Exception:
        return 'starting'


def _receipt_ok(body, node_id) -> bool:
    """回执须明确成功标记:success is True或status在白名单;缺失/inactive/pending不报成功"""
    if not isinstance(body, dict) or not body:
        return False
    node = body.get('node', body) if isinstance(body.get('node', body), dict) else {}
    nid = node.get('node_id') or body.get('node_id')
    if nid is None or str(nid) != str(node_id):
        return False
    _bad = ('failed','inactive','disabled','unavailable','error','rejected',
            'starting','pending','stopping','degraded','unknown')
    from core.bool_parsing import strict_bool as _sb
    for _src in (body, node):
        _v = str(_src.get('status') or '').strip().lower()
        if _v in _bad:
            return False  # 内外层任一非就绪状态一票否决,外层ok不遮内层failed
        if _src.get('error') or _src.get('errors'):
            return False  # error 一票否决,status=active 不遮错误
        if 'success' in _src and not _sb(_src.get('success')):
            return False  # success=False/"false" 否决
        if _sb(_src.get('degraded')) or _sb(_src.get('partial')):
            return False  # degraded=True/"true"/1 均否决,不只认字面 True
    st = str(body.get('status') or node.get('status') or '').lower()
    if body.get('success') is True or node.get('success') is True:
        return True
    return st in ('ok', 'active', 'registered', 'success', 'healthy')

def _conflict_matches(node, config) -> bool:
    """409旧注册须host/port/capabilities全一致才认,port严格整数"""
    if not isinstance(node, dict) or node.get('node_id') != config.node_id:
        return False
    port = node.get('port')
    if isinstance(port, bool) or not isinstance(port, int) or port != int(config.port):
        return False
    if str(node.get('host') or '') != str(_advertise_host(config)):
        return False
    caps = node.get('capabilities')
    if not isinstance(caps, (list, tuple)) or set(map(str, caps)) != set(map(str, config.capabilities or [])):
        return False
    st = str(node.get('status') or '').lower()
    return st in ('ok', 'active', 'registered', 'success', 'healthy')  # status缺失不认已注册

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
            "host": _advertise_host(config),
            "port": config.port,
            "max_workers": config.max_workers,
            "capabilities": config.capabilities or [],
            "status": _node_status(config)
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
            if not _receipt_ok(_body, config.node_id):
                logger.warning("注册回执无明确成功标记,拒绝报成功"); return False
            logger.info(f"向主控节点注册成功: {config.node_name} ({config.node_id})")
            return True
        elif response.status_code == 409:
            # 409可能残留旧地址/能力,未核对不得报成功串绑
            try: _body = response.json()
            except Exception: _body = {}
            _node = _body.get('node', _body) if isinstance(_body,dict) else {}
            if _conflict_matches(_node, config):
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
            _status = _node_status(config)
            if _status == 'unavailable':
                if registered:
                    try:
                        requests.post(f"{base}/api/v1/nodes/heartbeat",
                            json={"node_id": config.node_id, "host": _advertise_host(config),
                                  "port": config.port, "status": "unavailable",
                                  "capabilities": config.capabilities or []},
                            headers=headers, timeout=5)
                    except Exception:
                        pass
                logger.warning("节点不可用/停机,停止心跳")
                return
            if not registered and _status != 'active':
                stop_event.wait(1.0)
                continue
            if not registered:
                payload = {
                    "node_id": config.node_id,
                    "node_name": config.node_name,
                    "host": _advertise_host(config),
                    "port": config.port,
                    "max_workers": config.max_workers,
                    "capabilities": config.capabilities or [],
                    "status": _status,
                }
                resp = requests.post(
                    f"{base}/api/v1/nodes/register", json=payload,
                    headers=headers, timeout=10)
                if resp.status_code == 409:
                    try: _b = resp.json()
                    except Exception: _b = {}
                    _n = _b.get('node', _b) if isinstance(_b,dict) else {}
                    registered = _conflict_matches(_n, config)
                elif resp.status_code in (200, 201):
                    try: _b = resp.json()
                    except Exception: _b = {}
                    registered = _receipt_ok(_b, config.node_id)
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
                          "host": _advertise_host(config),
                          "port": config.port, "status": _status,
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
                    if not _receipt_ok(_hb, config.node_id):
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
    if getattr(config,'config_load_error',None):
        raise RuntimeError(f"节点配置加载失败拒绝启动: {config.config_load_error}")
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
    if args.host is not None:
        config.host = args.host
    if args.port is not None:
        config.port = args.port
    if args.node_name is not None:
        config.node_name = args.node_name
    if args.log_level is not None:
        config.log_level = args.log_level
    config.__post_init__()  # CLI覆盖后复跑校验
    
    # 启动服务器
    start_server(config, debug=args.debug)

