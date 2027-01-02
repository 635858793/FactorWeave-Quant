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
from distributed_node.node_config import get_node_config, set_node_config, NodeConfig, master_base_url

try:
    from plugins.http_response_cap import response_json_capped as _json_capped
    from plugins.http_response_cap import response_text_capped as _text_capped
except Exception:  # 独立部署无 plugins 包时本地等价封顶
    import json as _json
    def _read_capped(response, cap=1024 * 1024):
        chunks, size = [], 0
        for chunk in response.iter_content(chunk_size=65536):
            if chunk:
                size += len(chunk)
                if size > cap:
                    response.close()
                    raise ValueError('响应体超上限')
                chunks.append(chunk)
        response.close()
        return b''.join(chunks)
    def _json_capped(response, cap=1024 * 1024):
        # iter223B: fallback 与 plugins 主路径同 strict 口径,
        # 重复键/NaN 拒绝;core 不可用时本地等价实现
        _raw = _read_capped(response, cap).decode('utf-8', 'replace')
        try:
            from core.strict_json import strict_json_loads as _sj
            return _sj(_raw)
        except ImportError:
            import math as _math
            def _no_dup(pairs):
                _o = {}
                for _k, _v in pairs:
                    if _k in _o:
                        raise ValueError(f'JSON重复键拒绝: {_k!r}')
                    _o[_k] = _v
                return _o
            def _bad_const(c):
                raise ValueError(f'非严格JSON常量拒绝: {c}')
            def _fin(t):
                _v = float(t)
                if not _math.isfinite(_v):
                    raise ValueError(f'非有限浮点拒绝: {t}')
                return _v
            return _json.loads(_raw, object_pairs_hook=_no_dup,
                               parse_constant=_bad_const, parse_float=_fin)
    def _text_capped(response, cap=1024 * 1024):
        return _read_capped(response, cap).decode('utf-8', 'replace')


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


_NODE_OK_STATUSES = ('ok', 'active', 'registered', 'success', 'healthy', 'completed', 'complete', 'done')
_NODE_ID_KEYS = ('node_id', 'id', 'nodeId')


def _node_markers_ok(src) -> bool:
    """单层回执标记互核:success/ok假或歧义、error/errors/error_message、
    degraded/partial真或歧义、status非就绪白名单,任一否决。"""
    from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
    if not isinstance(src, dict):
        return False
    if src.get('error') or src.get('errors') or src.get('error_message'):
        return False
    for _k in ('success', 'ok'):
        if _k in src and (not _ivb(src.get(_k)) or not _sb(src.get(_k))):
            return False
    for _k in ('degraded', 'partial', 'stale'):
        if _k in src and src.get(_k) is not None and \
                (not _ivb(src.get(_k)) or _sb(src.get(_k))):
            return False
    for _k in ('complete', 'registered', 'saved_to_db'):
        if _k in src and src.get(_k) is not None and \
                (not _ivb(src.get(_k)) or not _sb(src.get(_k))):
            return False
    if 'is_mock' in src and src.get('is_mock') is not None and \
            (not _ivb(src.get('is_mock')) or _sb(src.get('is_mock'))):
        return False
    for _k in ('failed_count', 'failed_nodes', 'error_count', 'errors_count',
               'failure_count', 'partial_count', 'cancelled_count'):
        if _k in src and src.get(_k) is not None:
            _v = src.get(_k)
            if isinstance(_v, bool) or not isinstance(_v, int) or _v != 0:
                return False
    if 'status' in src and src.get('status') is not None:
        _v = src.get('status')
        if not isinstance(_v, str) or _v.strip().lower() not in _NODE_OK_STATUSES:
            return False
    return True


def _node_identity_ok(src, node_id) -> bool:
    """身份字段全列互核:node_id/id/nodeId 任一出现须与期望一致。"""
    _seen = False
    for _k in _NODE_ID_KEYS:
        if _k in src and src.get(_k) is not None:
            _seen = True
            if str(src.get(_k)) != str(node_id):
                return False
    return _seen



def _deep_receipt_veto(body, node_id) -> bool:
    """深递归互核:任意嵌套 dict/list 中的失败标记/身份冲突一票否决。
    超深/超量/环引用 fail-closed。"""
    _stack = [(body, 0, False)]
    _path = set()
    _nodes = 0
    while _stack:
        _obj, _depth, _exit = _stack.pop()
        if _exit:
            _path.discard(id(_obj))
            continue
        _nodes += 1
        if _nodes > 200000 or _depth > 32:
            return True
        if isinstance(_obj, (dict, list, tuple)):
            if id(_obj) in _path:
                return True
            _path.add(id(_obj))
            _stack.append((_obj, _depth, True))
            if isinstance(_obj, dict):
                if not _node_markers_ok(_obj):
                    return True
                for _k in _NODE_ID_KEYS:
                    if _k in _obj and _obj.get(_k) is not None and \
                            str(_obj.get(_k)) != str(node_id):
                        return True
                _stack.extend((v, _depth + 1, False) for v in _obj.values())
            else:
                _stack.extend((v, _depth + 1, False) for v in _obj)
        elif isinstance(_obj, float):
            import math as _m
            if not _m.isfinite(_obj):
                return True
    return False

def _receipt_ok(body, node_id) -> bool:
    """回执须明确成功标记且内外身份全一致:外层ok不遮内层冲突/失败,
    内层ok不遮外层冲突身份;缺失/inactive/pending不报成功。"""
    if not isinstance(body, dict) or not body:
        return False
    node = body.get('node') if isinstance(body.get('node'), dict) else None
    _srcs = [body] + ([node] if node is not None else [])
    # 身份:至少一层带身份,且所有出现身份字段(内外/别名)全与期望一致
    if not any(_node_identity_ok(_src, node_id) for _src in _srcs):
        return False
    for _src in _srcs:
        for _k in _NODE_ID_KEYS:
            if _k in _src and _src.get(_k) is not None and \
                    str(_src.get(_k)) != str(node_id):
                return False
        if not _node_markers_ok(_src):
            return False
    if _deep_receipt_veto(body, node_id):
        return False
    from core.bool_parsing import strict_bool as _sb
    _pos_srcs = list(_srcs)
    if isinstance(body.get('data'), dict):
        _pos_srcs.append(body['data'])
    for _src in _pos_srcs:
        if _sb(_src.get('success')) or _sb(_src.get('ok')) or _sb(_src.get('registered')):
            return True
        _st = _src.get('status')
        if isinstance(_st, str) and _st.strip().lower() in _NODE_OK_STATUSES:
            return True
    return False

def _conflict_matches(node, config) -> bool:
    """409旧注册须先过回执标记否决(success=False/error/degraded等),
    再核host/port/capabilities全一致,port严格整数。
    接受整包回执({node:{...},success:False})或裸node dict。"""
    if not isinstance(node, dict) or not node:
        return False
    _outer = node
    _inner = node.get('node') if isinstance(node.get('node'), dict) else None
    _srcs = [_outer] + ([_inner] if _inner is not None else [])
    if _deep_receipt_veto(node, config.node_id):
        return False
    # 先标记否决:任一层失败/降级/错误不认已注册
    for _src in _srcs:
        if not _node_markers_ok(_src):
            return False
        for _k in _NODE_ID_KEYS:
            if _k in _src and _src.get(_k) is not None and \
                    str(_src.get(_k)) != str(config.node_id):
                return False
    node = _inner if _inner is not None else _outer
    if not _node_identity_ok(node, config.node_id):
        return False
    if node.get('node_name') is not None and \
            str(node.get('node_name')) != str(getattr(config, 'node_name', '')):
        return False
    port = node.get('port')
    if isinstance(port, bool) or not isinstance(port, int) or port != int(config.port):
        return False
    if str(node.get('host') or '') != str(_advertise_host(config)):
        return False
    if node.get('ip') is not None and str(node.get('ip')) != str(node.get('host')):
        return False
    caps = node.get('capabilities')
    if not isinstance(caps, (list, tuple)) or set(map(str, caps)) != set(map(str, config.capabilities or [])):
        return False
    st = node.get('status')
    return isinstance(st, str) and st.strip().lower() in _NODE_OK_STATUSES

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

        master_url = f"{master_base_url(config)}/api/v1/nodes/register"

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

        # 禁重定向:X-API-Key不得随3xx跨host泄漏,3xx判失败
        response = requests.post(
            master_url,
            json=node_info,
            headers=headers,
            timeout=10,
            allow_redirects=False, stream=True
        )
        if 300 <= response.status_code < 400:
            logger.warning(f"向主控节点注册被重定向拒绝: HTTP {response.status_code}")
            return False

        if response.status_code in (200, 201):
            try: _body = _json_capped(response, cap=1024*1024)
            except Exception: _body = {}
            if not _receipt_ok(_body, config.node_id):
                logger.warning("注册回执无明确成功标记,拒绝报成功"); return False
            logger.info(f"向主控节点注册成功: {config.node_name} ({config.node_id})")
            return True
        elif response.status_code == 409:
            # 409可能残留旧地址/能力,未核对不得报成功串绑
            try: _body = _json_capped(response, cap=1024*1024)
            except Exception: _body = {}
            if _conflict_matches(_body, config):
                return True
            logger.warning(f"节点409冲突且身份未核对一致,拒绝报成功: {config.node_name}")
            return False
        else:
            logger.warning(f"向主控节点注册失败: HTTP {response.status_code} - {_text_capped(response, cap=65536)[:200]}")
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
    try:
        base = master_base_url(config)
    except Exception as e:
        logger.error(f"主控地址非法,心跳拒绝启动: {e}")
        return
    headers = {"X-API-Key": config.api_key} if config.api_key else {}
    registered = False
    backoff = 2.0
    _hb_failures = 0
    while not stop_event.is_set():
        try:
            _status = _node_status(config)
            if _status == 'unavailable':
                # 暂时 unavailable(调度器未起/刚死)退避重试不永久退出;
                # 只有显式 shutdown(routes._node_stopping/stop_event)才终止。
                try:
                    from distributed_node.api import routes as _routes_hb
                    _explicit = bool(getattr(_routes_hb, '_node_stopping', False))
                except Exception:
                    _explicit = False
                if registered:
                    try:
                        _hb_resp = requests.post(f"{base}/api/v1/nodes/heartbeat",
                            json={"node_id": config.node_id, "host": _advertise_host(config),
                                  "port": config.port, "status": "unavailable",
                                  "capabilities": config.capabilities or []},
                            headers=headers, timeout=5, allow_redirects=False, stream=True)
                        if 300 <= _hb_resp.status_code < 400:
                            logger.warning(f"unavailable心跳被重定向拒绝: HTTP {_hb_resp.status_code}")
                    except Exception:
                        pass
                if _explicit or stop_event.is_set():
                    logger.warning("节点显式停机,停止心跳")
                    return
                logger.warning(f"节点暂时不可用,{backoff:.0f}s 后重试心跳")
                registered = False
                stop_event.wait(backoff)
                backoff = min(backoff * 2, 60.0)
                continue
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
                    headers=headers, timeout=10, allow_redirects=False, stream=True)
                if 300 <= resp.status_code < 400:
                    logger.warning(f"向主控注册被重定向拒绝: HTTP {resp.status_code}")
                if resp.status_code == 409:
                    try: _b = _json_capped(resp, cap=1024*1024)
                    except Exception: _b = {}
                    registered = _conflict_matches(_b, config)
                elif resp.status_code in (200, 201):
                    try: _b = _json_capped(resp, cap=1024*1024)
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
                    headers=headers, timeout=10, allow_redirects=False, stream=True)
                if 300 <= resp.status_code < 400:
                    logger.warning(f"心跳被重定向拒绝: HTTP {resp.status_code}")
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
                    try: _hb=_b2=_json_capped(resp, cap=1024*1024)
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

