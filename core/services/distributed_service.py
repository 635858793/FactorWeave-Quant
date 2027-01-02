from loguru import logger
"""
分布式服务模块

提供分布式计算、节点管理、任务分发和结果收集功能。

支持：
- HTTP远程调用（生产模式）
- 本地fallback（无节点时）
- 节点自动发现和心跳检测
- 负载均衡和容错
"""

import json
import socket
import threading
import time
import os
import uuid
import asyncio
from typing import Dict, List, Optional, Any, Callable
from datetime import datetime, timedelta
from dataclasses import dataclass, asdict
from concurrent.futures import ThreadPoolExecutor, as_completed

# HTTP客户端（用于远程调用节点）
try:
    import httpx
    HTTP_CLIENT_AVAILABLE = True
except ImportError:
    logger.warning("httpx未安装，分布式HTTP调用功能不可用，将使用本地执行模式")
    HTTP_CLIENT_AVAILABLE = False

# R240-P0: CWE-918 SSRF 防御接入 (节点健康检查 sink L397/473)
from core.security.url_validator import SSRFBlockedError, assert_safe_url as _uv_assert
from core.cache_freshness import is_fresh_dt

_BACKTEST_RETURN_CAP = 5000


def _distributed_result_state(result):
    """引擎结果状态:('ok'|'degraded'|'failed', reasons)。iter222B。"""
    if not isinstance(result, dict) or not result:
        return 'failed', ['empty_result']
    from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
    _failed, _degraded = [], []
    for _k in ('error', 'errors', 'error_code', 'error_message'):
        if result.get(_k) not in (None, '', 0, False, [], {}):
            _failed.append(_k)
    for _k in ('success', 'ok', 'passed'):
        if _k in result and (not _ivb(result.get(_k))
                             or not _sb(result.get(_k), default=False)):
            _failed.append(_k)
    _status = result.get('status')
    if _status is not None:
        _s = str(getattr(_status, 'value', _status)).strip().lower() \
            .replace('-', '_').replace(' ', '_')
        if _s in ('degraded', 'partial', 'stale', 'incomplete', 'truncated'):
            _degraded.append(f'status:{_s}')
        elif _s not in ('ok', 'success', 'succeeded', 'done', 'completed',
                        'complete', 'active', 'healthy', 'running',
                        'available', 'valid'):
            _failed.append(f'status:{_s or "empty"}')
    for _k in ('degraded', 'partial', 'stale', 'truncated', 'incomplete'):
        if _k in result and result.get(_k) is not None:
            if not _ivb(result.get(_k)):
                _degraded.append(f'{_k}:invalid')
            elif _sb(result.get(_k)):
                _degraded.append(_k)
    if _failed:
        return 'failed', _failed + _degraded
    return ('degraded', _degraded) if _degraded else ('ok', [])


def _backtest_kdata_gate(kdata, stock_code):
    """分布式回测 K 线门:身份全列/时间未来重复别名/attrs 标记。

    返回 (error|None, degraded_reasons)。iter222B:此前只查 close,
    错票/未来/重复/attrs degraded 数据直送引擎并报 completed。
    """
    import pandas as _pd
    _degraded = []
    _attrs = getattr(kdata, 'attrs', {}) or {}
    if isinstance(_attrs, dict) and _attrs:
        from core.bool_parsing import mapping_markers_bad as _mmb
        if _attrs.get('error') or _attrs.get('errors'):
            return f"kdata_attrs_error:{_attrs.get('error') or _attrs.get('errors')}", _degraded
        if _mmb(_attrs):
            _degraded.append('kdata_attrs_degraded')
    # 身份全列互核
    try:
        from core.symbol_identity import (validate_identity_columns,
                                          identity_conflict,
                                          is_valid_identity_value)
        validate_identity_columns(kdata, expected=stock_code)
        if 'ticker' in kdata.columns:
            _raw = list(kdata['ticker'])
            if any(not is_valid_identity_value(v) for v in _raw):
                return 'kdata_ticker_identity_invalid', _degraded
            if identity_conflict(list(dict.fromkeys(
                    str(v).strip() for v in _raw)) + [stock_code]):
                return 'kdata_ticker_identity_conflict', _degraded
    except ValueError as _e:
        return f'kdata_identity:{_e}', _degraded
    # 时间轴:索引 + 全别名列互核/未来/重复
    _axes = []
    if isinstance(kdata.index, _pd.DatetimeIndex):
        _axes.append(('index', kdata.index))
    for _c in ('date', 'datetime', 'timestamp', 'time', 'trade_date'):
        if _c in kdata.columns:
            _parsed = _pd.to_datetime(kdata[_c], errors='coerce')
            if _parsed.isna().any():
                return f'kdata_time_unparseable:{_c}', _degraded
            try:
                _axes.append((_c, _pd.DatetimeIndex(_parsed)))
            except Exception:
                return f'kdata_time_tz_mixed:{_c}', _degraded
    if not _axes:
        return 'kdata_time_missing', _degraded
    from core.future_gate import axis_has_future as _ahf
    for _name, _times in _axes:
        if _times.isna().any():
            return f'kdata_time_nat:{_name}', _degraded
        if _ahf(_times):
            return f'kdata_time_future:{_name}', _degraded
        if _times.duplicated().any():
            return f'kdata_time_duplicate:{_name}', _degraded
    for _i in range(len(_axes)):
        for _j in range(_i + 1, len(_axes)):
            _a, _b = _axes[_i][1], _axes[_j][1]
            if len(_a) != len(_b) or (_a.tz is None) != (_b.tz is None):
                return 'kdata_time_alias_conflict', _degraded
            _an = _a.tz_convert('UTC').tz_localize(None) if _a.tz is not None else _a
            _bn = _b.tz_convert('UTC').tz_localize(None) if _b.tz is not None else _b
            if (_an.normalize() != _bn.normalize()).any():
                return (f'kdata_time_alias_conflict:'
                        f'{_axes[_i][0]}vs{_axes[_j][0]}'), _degraded
            _a_day = bool((_an == _an.normalize()).all()) if len(_an) else True
            _b_day = bool((_bn == _bn.normalize()).all()) if len(_bn) else True
            if not _a_day and not _b_day and bool(
                    (abs((_an - _bn).total_seconds()) > 1).any()):
                return (f'kdata_time_alias_conflict:'
                        f'{_axes[_i][0]}vs{_axes[_j][0]}'), _degraded
    return None, _degraded


def _assert_node_url_safe(url: str) -> bool:
    """节点健康检查 URL 安全校验 (R240-P0, L397/473 sink 接入)

    分布式集群节点常部署于内网 → mode="lan_ok" 允许 RFC1918 私有段,
    仍拦截回环/链路本地/元数据 (127.0.0.1, 169.254.169.254 等) —
    防攻击者注册伪节点将请求指向本机/云元数据.
    """
    _uv_assert(url, dns_resolve=True, mode="lan_ok")
    return True

# 心跳 TTL (R8): 超过此秒数无心跳/健康探测成功, active/busy 节点降 inactive。
# 节点 heartbeat_interval 默认 10s, 30s = 连丢 3 次。
NODE_HEARTBEAT_TTL_SECONDS = 30.0


def _node_api_headers(node: "NodeInfo") -> Dict[str, str]:
    """健康探测带 X-API-Key: 节点专属 key 优先, 其次环境 NODE_API_KEY。
    无 key 时不带头, 节点端 fail-closed 回 401/503, 探测失败走降级。"""
    key = getattr(node, "api_key", None)  # 只用节点专属凭据,共享凭据不发往节点地址
    return {"X-API-Key": key} if key else {}


def _expire_stale_node(node: "NodeInfo", now: Optional[datetime] = None) -> bool:
    """心跳过期降 inactive (原地改 status), 返回是否刚降级。
    无心跳记录的 active/busy 同样不可信, 一并降级。"""
    if node.status not in ("active", "busy", "overloaded", "degraded", "starting"):
        return False
    now = now or datetime.now()
    hb = node.last_heartbeat
    if hb is not None and is_fresh_dt(hb, NODE_HEARTBEAT_TTL_SECONDS, now=now):
        return False
    logger.warning(
        f"节点 {node.node_id} 心跳过期 (last={hb}), {node.status} -> inactive")
    node.status = "inactive"
    node.expired = True  # 过期降级可同端点心跳/重注册复活,区别于告别墓碑
    return True


# 节点状态词表(与 distributed_node 健康/注册自报对齐):degraded/starting/
# unavailable 是合法自报,不得当非法置 inactive;只有 active 可调度。
NODE_STATUSES = ('active', 'busy', 'overloaded', 'degraded', 'starting',
                 'unavailable', 'inactive', 'disabled', 'unknown')
KNOWN_CAPABILITIES = ('data_import', 'analysis', 'backtest', 'optimization',
                      'data_processing', 'ml_training')


def _usage_known(node) -> bool:
    """cpu/memory 使用率+任务数齐全合理(active 标签口径)。"""
    import math as _m
    cpu, mem, tc = node.cpu_usage, node.memory_usage, node.task_count
    return (isinstance(cpu, (int, float)) and not isinstance(cpu, bool)
            and _m.isfinite(cpu) and 0 <= cpu <= 100
            and isinstance(mem, (int, float)) and not isinstance(mem, bool)
            and _m.isfinite(mem) and 0 <= mem <= 100
            and isinstance(tc, int) and not isinstance(tc, bool) and tc >= 0)


def _metrics_known(node) -> bool:
    """使用率+任务数+资源总量齐全才算指标已知(调度口径)。

    cpu_count 须整数>=1、memory_total 须有限正数:零资源/总量未知
    节点不调度、不满足硬性资源要求;active 标签只看使用率,
    metrics_known/schedulable 字段如实披露总量未知。
    """
    import math as _m
    cc, mt = getattr(node, 'cpu_count', None), getattr(node, 'memory_total', None)
    return (_usage_known(node)
            and isinstance(cc, int) and not isinstance(cc, bool) and cc >= 1
            and isinstance(mt, (int, float)) and not isinstance(mt, bool)
            and _m.isfinite(mt) and mt > 0)


def _node_schedulable(node) -> bool:
    """可调度: active+指标齐全(含资源总量)+未饱和。"""
    return (node.status == 'active' and _metrics_known(node)
            and node.task_count < 5
            and node.cpu_usage < 100 and node.memory_usage < 100)


def _effective_status(status, node) -> str:
    """active 须使用率齐全且未饱和,否则 unknown/overloaded。

    饱和优先于总量未知:cpu/mem 100% 如实 overloaded。
    """
    if status != 'active':
        return status
    import math as _m
    for _v in (node.cpu_usage, node.memory_usage):
        if isinstance(_v, (int, float)) and not isinstance(_v, bool) \
                and _m.isfinite(_v) and _v >= 100:
            return 'overloaded'
    if not _usage_known(node):
        return 'unknown'
    return 'active'


def _memory_total_alias(payload):
    """memory_total(字节)与 memory_total_gb 双别名互核(iter221B)。

    返回 (bytes_float_or_None, ok)。双给且换算不一致(>0.5%且>1MB)
    判冲突 ok=False,不静默取首;任一非法 ok=False。
    """
    import math as _m
    _mt, _gb = payload.get('memory_total'), payload.get('memory_total_gb')
    _vals = []
    for _v, _mult in ((_mt, 1.0), (_gb, float(1024 ** 3))):
        if _v is None:
            continue
        if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                or not _m.isfinite(_v) or _v <= 0:
            return None, False
        _vals.append(float(_v) * _mult)
    if not _vals:
        return None, True
    if len(_vals) == 2 and abs(_vals[0] - _vals[1]) > max(
            1024 * 1024, 0.005 * max(_vals)):
        return None, False
    return _vals[0], True


@dataclass
class NodeInfo:
    """节点信息"""
    node_id: str
    ip_address: str
    port: int
    status: str = "unknown"  # unknown, active, inactive, busy
    node_type: str = "worker"  # master, worker, hybrid
    cpu_count: int = 0
    memory_total: int = 0
    cpu_usage: float = None
    memory_usage: float = None
    task_count: int = None
    last_heartbeat: Optional[datetime] = None
    capabilities: List[str] = None
    created_at: Optional[datetime] = None  # 节点创建时间，用于计算uptime
    expired: bool = False  # 心跳过期/探活失败降级标记(可复活);告别/禁用不置
    capabilities_retained: bool = False  # 空caps重注册保留旧能力披露(iter221B)
    api_key: Optional[str] = None  # 节点 X-API-Key (健康探测/任务下发用, 不序列化外泄)

    def __post_init__(self):
        # node_id 白名单:字母数字-_ (防 ../x 路径穿越/身份注入),非法拒绝
        import re as _re
        if not isinstance(self.node_id, str) or not _re.fullmatch(
                r'[A-Za-z0-9_-]{1,128}', self.node_id or ''):
            raise ValueError(f'node_id非法(须字母数字-_): {self.node_id!r}')
        if self.capabilities is None:
            self.capabilities = []
        if self.created_at is None:
            self.created_at = datetime.now()

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        data = asdict(self)
        data.pop('api_key', None)
        if self.last_heartbeat:
            data['last_heartbeat'] = self.last_heartbeat.isoformat()
        if self.created_at:
            data['created_at'] = self.created_at.isoformat()
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'NodeInfo':
        """从字典创建"""
        if 'last_heartbeat' in data and data['last_heartbeat']:
            data['last_heartbeat'] = datetime.fromisoformat(
                data['last_heartbeat'])
        if 'created_at' in data and data['created_at']:
            data['created_at'] = datetime.fromisoformat(
                data['created_at'])
        return cls(**data)


@dataclass
class DistributedTask:
    """分布式任务"""
    task_id: str
    task_type: str
    task_data: Dict[str, Any]
    priority: int = 5  # 1-10，数字越小优先级越高
    status: str = "pending"  # pending, assigned, running, completed, failed
    assigned_node: Optional[str] = None
    created_time: Optional[datetime] = None
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    result: Optional[Dict[str, Any]] = None
    error_message: Optional[str] = None
    cancel_requested: bool = False
    result_unknown: bool = False

    def __post_init__(self):
        if self.created_time is None:
            self.created_time = datetime.now()

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        data = asdict(self)
        for time_field in ['created_time', 'start_time', 'end_time']:
            if data[time_field]:
                data[time_field] = data[time_field].isoformat()
        return data


class NodeDiscovery:
    """节点发现服务"""

    def __init__(self, discovery_port: int = 8888):
        """
        初始化节点发现服务

        Args:
            discovery_port: 发现服务端口
        """
        self.discovery_port = discovery_port
        self.running = False
        self.discovery_thread = None
        self._generation = 0
        self.discovered_nodes: Dict[str, NodeInfo] = {}
        self.callbacks: List[Callable[[NodeInfo], None]] = []

    def add_discovery_callback(self, callback: Callable[[NodeInfo], None]):
        """添加节点发现回调"""
        if callback not in self.callbacks and len(self.callbacks) < 128:
            self.callbacks.append(callback)

    def start_discovery(self):
        """开始节点发现"""
        if self.running:
            return

        self.running = True
        self._generation += 1
        _gen = self._generation
        self.discovery_thread = threading.Thread(
            target=self._discovery_worker, args=(_gen,), daemon=True)
        self.discovery_thread.start()
        logger.info(f"节点发现服务已启动，端口: {self.discovery_port}")

    def stop_discovery(self) -> bool:
        """停止节点发现; 线程仍活返回 False 不假报"""
        self.running = False
        self._generation += 1  # 代次失效, 重启不复活旧线程
        if self.discovery_thread:
            self.discovery_thread.join(timeout=5)
            if self.discovery_thread.is_alive():
                logger.warning("节点发现线程未停")
                return False
        logger.info("节点发现服务已停止")
        return True

    def _discovery_worker(self, generation=None):
        """发现工作线程"""
        while self.running and generation == self._generation:
            try:
                # 广播发现消息
                self._broadcast_discovery()

                # 监听响应
                self._listen_for_responses()

                time.sleep(5)  # 每5秒发现一次

            except Exception as e:
                logger.error(f"节点发现错误: {e}")
                time.sleep(5)

    def _broadcast_discovery(self):
        """广播发现消息"""
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)

            discovery_message = {
                "type": "discovery",
                "timestamp": datetime.now().isoformat(),
                "sender_port": self.discovery_port
            }

            message = json.dumps(discovery_message).encode()
            sock.sendto(message, ('<broadcast>', self.discovery_port))
            sock.close()

        except Exception as e:
            logger.error(f"广播发现消息失败: {e}")

    def _listen_for_responses(self):
        """监听发现响应"""
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            # 设置端口重用选项
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

            # 尝试绑定端口，如果失败则尝试其他端口
            port_to_bind = self.discovery_port
            max_attempts = 10
            for attempt in range(max_attempts):
                try:
                    sock.bind(('', port_to_bind))
                    break
                except OSError as e:
                    if e.errno == 10048:  # 端口已被使用
                        port_to_bind += 1
                        if attempt == max_attempts - 1:
                            logger.warning(f"无法绑定端口 {self.discovery_port}-{port_to_bind}，跳过监听")
                            sock.close()
                            return
                    else:
                        raise

            sock.settimeout(3)  # 3秒超时

            while self.running and getattr(self,'_generation',0)==getattr(self,'_listen_generation',getattr(self,'_generation',0)):
                try:
                    data, addr = sock.recvfrom(1024)
                    from core.strict_json import strict_json_loads as _sj214
                    message = _sj214(data.decode())

                    if message.get('type') == 'node_info':
                        self._process_node_info(message, addr[0])

                except socket.timeout:
                    break
                except Exception as e:
                    logger.error(f"处理发现响应失败: {e}")

            sock.close()

        except Exception as e:
            logger.error(f"监听发现响应失败: {e}")

    def _process_node_info(self, message: Dict[str, Any], ip_address: str):
        """处理节点信息: UDP 未鉴权, 仅登记为 discovered 候选。

        发现报文可伪造, 绝不直接置 active/入调度表, 否则主控会带
        共享 key 向攻击者探活并派发任务。节点须经带 key 的注册
        端点 register_node 完成鉴权后才 active。"""
        try:
            port = message.get('port', 8889)
            if not isinstance(port, int) or isinstance(port, bool) \
                    or not (1 <= port <= 65535):
                logger.warning(f"丢弃非法发现报文 port={port!r}")
                return
            caps = message.get('capabilities', [])
            if not isinstance(caps, list) or len(caps) > 32 or not all(
                    isinstance(c, str) and len(c) <= 64 for c in caps):
                logger.warning("丢弃非法发现报文 capabilities")
                return
            _raw_id = message.get('node_id')
            import re as _re_disc
            if _raw_id is not None and (not isinstance(_raw_id, str)
                    or not _re_disc.fullmatch(r'[A-Za-z0-9_-]{1,128}', _raw_id)):
                logger.warning("丢弃非法发现报文 node_id(超长/非字符串不截断冒充)")
                return
            node_id = _raw_id or str(uuid.uuid4())
            # 数值字段校验:bool/NaN/负数/超界报文丢弃,不进候选表毒化展示与调度
            import math as _m
            def _num(key, lo, hi, integer=False):
                v = message.get(key, 0)
                if isinstance(v, bool) or not isinstance(v, (int, float)) \
                        or not _m.isfinite(float(v)) or not (lo <= float(v) <= hi) \
                        or (integer and float(v) != int(float(v))):
                    return None
                return int(v) if integer else float(v)
            _cpu_count = _num('cpu_count', 0, 4096, integer=True)
            _mem_total = _num('memory_total', 0, 1 << 62)
            _cpu_usage = _num('cpu_usage', 0, 100)
            _mem_usage = _num('memory_usage', 0, 100)
            _task_count = _num('task_count', 0, 10 ** 9, integer=True)
            if None in (_cpu_count, _mem_total, _cpu_usage, _mem_usage, _task_count):
                logger.warning("丢弃非法发现报文 数值字段越界/非有限")
                return
            if node_id not in self.discovered_nodes \
                    and len(self.discovered_nodes) >= 128:
                logger.warning("发现候选已达上限128, 丢弃新报文")
                return
            node_info = NodeInfo(
                node_id=node_id,
                ip_address=ip_address,
                port=port,
                status="discovered",
                node_type=str(message.get('node_type', 'worker'))[:32],
                cpu_count=_cpu_count,
                memory_total=_mem_total,
                cpu_usage=_cpu_usage,
                memory_usage=_mem_usage,
                task_count=_task_count,
                last_heartbeat=datetime.now(),
                capabilities=list(caps)
            )
            self.discovered_nodes[node_info.node_id] = node_info
            # 不触发入调度回调: 未鉴权候选只供 UI 展示/人工确认
        except Exception as e:
            logger.error(f"处理节点信息失败: {e}")


class DistributedTaskScheduler:
    """分布式任务调度器"""

    def __init__(self, http_bridge=None):
        """
        初始化分布式任务调度器

        Args:
            http_bridge: HTTP Bridge实例，用于分布式任务执行
        """
        self.task_queue: List[DistributedTask] = []
        self.running_tasks: Dict[str, DistributedTask] = {}
        self.completed_tasks: List[DistributedTask] = []
        self.nodes: Dict[str, NodeInfo] = {}
        self.executor = ThreadPoolExecutor(os.cpu_count() * 2)
        self.http_bridge = http_bridge  # 添加http_bridge属性
        # 队列/节点/运行表多线程访问 (调度线程+UI+执行线程) 统一锁
        self._lock = threading.RLock()
        self._probe_inflight = set()

    def _expire_stale_nodes(self):
        for node in self.nodes.values():
            _expire_stale_node(node)

    def add_node(self, node_id: str = None, host: str = None, port: int = None,
                 node_type: str = "worker", node: NodeInfo = None,
                 api_key: str = None) -> bool:
        """
        添加节点（支持两种方式）
        1. 直接传入NodeInfo对象
        2. 传入node_id, host, port等参数

        Returns:
            bool: True表示添加成功，False表示失败（如节点已存在）
        """
        try:
            import copy as _cp, math as _m
            with self._lock:
                if node is not None and node.node_id not in self.nodes and len(self.nodes)>=1000:
                    return False
                if node is not None:
                    import re as _re_nid2
                    if (not isinstance(node.node_id, str) or not _re_nid2.fullmatch(r'[A-Za-z0-9_-]{1,128}', node.node_id or '')
                        or not node.ip_address or isinstance(node.port,bool)
                        or not isinstance(node.port,int) or not 1<=node.port<=65535
                        or node.status not in NODE_STATUSES + (None, '')
                        or (node.task_count is not None and (isinstance(node.task_count,bool) or not isinstance(node.task_count,int) or node.task_count<0))
                        or (node.cpu_usage is not None and (isinstance(node.cpu_usage,bool) or not _m.isfinite(node.cpu_usage)))
                        or (node.memory_usage is not None and (isinstance(node.memory_usage,bool) or not _m.isfinite(node.memory_usage)))
                        or (node.cpu_usage is not None and not (0<=node.cpu_usage<=100))
                        or (node.memory_usage is not None and not (0<=node.memory_usage<=100))
                        or not isinstance(node.capabilities,list) or len(node.capabilities)>32 or not all(isinstance(c,str) and c in ('data_import','analysis','backtest','optimization','data_processing','ml_training') for c in node.capabilities)):
                        return False
                    node=_cp.deepcopy(node)
                if node_id and host and port:
                    import re as _re_nid
                    if not isinstance(node_id, str) or not _re_nid.fullmatch(r'[A-Za-z0-9_-]{1,128}', node_id):
                        return False
                    if isinstance(port,bool) or not isinstance(port,int) or not 1<=port<=65535 or any(ch in str(host) for ch in '/@:?#[] \\'):
                        return False
                    if node_id not in self.nodes and len(self.nodes)>=1000:
                        return False
            with self._lock:
                if node is not None:
                    # 方式1: 直接使用NodeInfo对象
                    # 检查节点是否已存在
                    if node.node_id in self.nodes:
                        # 重注册更新地址/能力 (节点换 IP/端口后旧址失效)
                        existing = self.nodes[node.node_id]
                        # 先校验状态转移再改任何字段:被拒重注册不得移动端点/改能力
                        _revive = existing.status == 'inactive' and getattr(existing, 'expired', False)
                        if existing.status in ('inactive','disabled') and not _revive and node.status not in (None,'','unknown',existing.status):
                            return False
                        _moved = (existing.ip_address, existing.port) != (node.ip_address, node.port)
                        existing.ip_address = node.ip_address
                        existing.port = node.port
                        if node.capabilities:
                            existing.capabilities = list(node.capabilities)
                        if _moved:
                            # 换端点:旧 active/心跳/指标是旧端点的,不得继承冒充新端点健康
                            existing.cpu_usage = existing.memory_usage = existing.task_count = None
                            existing.last_heartbeat = None
                            if existing.status not in ('disabled',) and not (
                                    existing.status == 'inactive' and not _revive):
                                existing.status = 'unknown'
                                existing.expired = False
                        else:
                            if node.cpu_usage is not None:
                                existing.cpu_usage = node.cpu_usage
                            if node.memory_usage is not None:
                                existing.memory_usage = node.memory_usage
                            if node.task_count is not None:
                                existing.task_count = node.task_count
                            if node.status not in (None, '', 'unknown'):
                                existing.status = _effective_status(node.status, existing)
                                if existing.status != 'inactive':
                                    existing.expired = False
                        if api_key:
                            existing.api_key = api_key
                        return True

                    if api_key and not node.api_key:
                        node.api_key = api_key
                    if node.status:
                        node.status = _effective_status(node.status, node)
                    self.nodes[node.node_id] = node
                    logger.info(f"添加节点: {node.node_id} ({node.ip_address}:{node.port})")
                elif node_id and host and port:
                    if node_id in self.nodes:
                        existing = self.nodes[node_id]
                        _moved = (existing.ip_address, existing.port) != (host, port)
                        existing.ip_address = host
                        existing.port = port
                        if _moved:
                            # 换端点重置待探活:旧 active/新鲜心跳/指标不继承;
                            # disabled/告别墓碑不因换址复活
                            existing.cpu_usage = existing.memory_usage = existing.task_count = None
                            existing.last_heartbeat = None
                            _tomb = existing.status == 'disabled' or (
                                existing.status == 'inactive'
                                and not getattr(existing, 'expired', False))
                            if not _tomb:
                                existing.status = 'unknown'
                                existing.expired = False
                        if api_key:
                            existing.api_key = api_key
                        logger.info(f"节点重注册更新地址: {node_id} ({host}:{port})")
                        return True

                    # 方式2: 从参数构建NodeInfo
                    new_node = NodeInfo(
                        node_id=node_id,
                        ip_address=host,
                        port=port,
                        status="unknown",
                        node_type=node_type,
                        cpu_usage=None,
                        memory_usage=None,
                        task_count=None,
                        last_heartbeat=None,  # 未探活不编造心跳
                        capabilities=[],  # 待节点申报, 不编造
                        api_key=api_key
                    )
                    self.nodes[node_id] = new_node
                    logger.info(f"添加节点: {node_id} ({host}:{port})")
                else:
                    logger.error("添加节点失败: 参数不足")
                    return False
                return True
        except Exception as e:
            logger.error(f"添加节点失败: {e}")
            return False

    def register_node(self, payload: Dict[str, Any],
                      api_key: str = None) -> NodeInfo:
        """节点注册/重注册 (主控端点调用): 更新地址/能力/心跳。"""
        if not isinstance(payload, dict):
            raise ValueError('payload must be object')
        # 身份别名全列互核:host/ip_address/ip、node_id/id/nodeId 任一冲突拒绝,
        # 不静默取舍串绑到另一端点/节点
        _ids = {str(payload[k]).strip() for k in ('node_id', 'id', 'nodeId')
                if payload.get(k) not in (None, '')}
        if len(_ids) > 1:
            raise ValueError('node identity alias conflict')
        node_id = _ids.pop() if _ids else ''
        _hosts = {str(payload[k]).strip() for k in ('host', 'ip_address', 'ip')
                  if payload.get(k) not in (None, '')}
        if len(_hosts) > 1:
            raise ValueError('node host alias conflict')
        host = _hosts.pop() if _hosts else ''
        port = payload.get('port')
        _status = str(payload.get('status') or 'unknown').strip().lower()
        if _status not in NODE_STATUSES:
            raise ValueError(f'unknown node status: {_status}')
        # 可选自报指标:给了须合法(与健康探活同口径),非法整包拒绝不毒化调度
        import math as _m_reg
        _metrics = {}
        for _dst, _keys, _int in (('cpu_usage', ('cpu_usage', 'cpu_percent'), False),
                                  ('memory_usage', ('memory_usage', 'memory_percent'), False),
                                  ('task_count', ('task_count', 'active_tasks'), True)):
            _vals = [payload[k] for k in _keys if payload.get(k) is not None]
            if not _vals:
                continue
            if len(_vals) > 1 and _vals[0] != _vals[1]:
                raise ValueError(f'node metric alias conflict: {_dst}')
            _v = _vals[0]
            if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                    or not _m_reg.isfinite(_v) or _v < 0 \
                    or (_int and int(_v) != _v) or (not _int and _v > 100):
                raise ValueError(f'node metric invalid: {_dst}')
            _metrics[_dst] = int(_v) if _int else float(_v)
        import re as _re_reg
        if not _re_reg.fullmatch(r'[A-Za-z0-9_-]{1,128}', node_id) \
                or not host or not isinstance(port, int) \
                or isinstance(port, bool) or not (1 <= port <= 65535):
            raise ValueError('node_id/host/port invalid')
        if any(ch in host for ch in '/@:?#[] \\') or len(host) > 253:
            raise ValueError('host invalid')
        # 资源总量自报:给了须合法,cpu_count>=1/memory_total>0(或GB换算)
        if payload.get('cpu_count') is not None:
            _cc = payload['cpu_count']
            if isinstance(_cc, bool) or not isinstance(_cc, int) or not 1 <= _cc <= 4096:
                raise ValueError('node metric invalid: cpu_count')
            _metrics['cpu_count'] = _cc
        _mt, _mt_ok = _memory_total_alias(payload)
        if not _mt_ok:
            raise ValueError('node metric invalid/conflict: memory_total(_gb)')
        if _mt is not None:
            _metrics['memory_total'] = _mt
        caps = payload.get('capabilities') or []
        if not isinstance(caps, list) or len(caps) > 32 or not all(
                isinstance(c, str) and len(c) <= 64 for c in caps):
            raise ValueError('capabilities must be list[str]')
        with self._lock:
            node = self.nodes.get(node_id)
            if node is None:
                if len(self.nodes) >= 1000:
                    for _nid,_n in list(self.nodes.items()):
                        if getattr(_n,'status',None) == 'inactive':
                            self.nodes.pop(_nid,None); break
                    else:
                        raise ValueError('node registry full')
                node = NodeInfo(node_id=node_id, ip_address=host, port=port)
                self.nodes[node_id] = node
            if (node.ip_address and node.ip_address != host) or (node.port and node.port != port):
                raise ValueError('node endpoint identity mismatch, admin remove required to move')
            if node.status == 'disabled' or (node.status == 'inactive' and not getattr(node, 'expired', False)):
                raise ValueError('node inactive/disabled, heartbeat/register cannot revive')
            node.ip_address = host
            node.port = port
            for _k, _v in _metrics.items():
                setattr(node, _k, _v)
            if caps:
                node.capabilities = [c for c in caps if c in KNOWN_CAPABILITIES]
                node.dropped_capabilities = [c for c in caps if c not in KNOWN_CAPABILITIES]
                node.capabilities_retained = False
            elif node.capabilities:
                # 空caps重注册不抹旧能力,保留并披露
                node.dropped_capabilities = []
                node.capabilities_retained = True
                logger.warning(f"节点 {node_id} 空capabilities重注册,保留旧能力{node.capabilities}")
            else:
                node.capabilities = []
                node.dropped_capabilities = []
                node.capabilities_retained = False
            if node.dropped_capabilities:
                logger.warning(f"节点 {node_id} 未知capabilities已过滤披露: {node.dropped_capabilities}")
            # 自报unavailable/inactive/disabled不得标active复活;缺省unknown不冒充active;
            # active 须指标齐全未饱和,否则标 unknown/overloaded 待探活补指标
            node.status = _effective_status(_status, node)
            node.expired = False if _status in ('active','busy','overloaded','degraded','starting') else getattr(node, 'expired', False)
            node.last_heartbeat = datetime.now()
            # master/shared key 不落节点记录,防任务下发时扩散到节点地址
            # 返回副本:调用方改 status/api_key 不毒化权威节点表
            import copy as _cp_reg
            return _cp_reg.deepcopy(node)

    def node_heartbeat(self, payload: Dict[str, Any]) -> bool:
        """心跳: 未知节点返回 False (节点应重新注册)。"""
        if not isinstance(payload, dict):
            return False
        _ids = {str(payload[k]).strip() for k in ('node_id', 'id', 'nodeId')
                if payload.get(k) not in (None, '')}
        if len(_ids) != 1:
            return False
        node_id = _ids.pop()
        with self._lock:
            node = self.nodes.get(node_id)
            if node is None:
                return False
            _hosts = {str(payload[k]).strip() for k in ('host', 'ip_address', 'ip')
                      if payload.get(k) not in (None, '')}
            if len(_hosts) > 1:
                return False  # 别名冲突拒绝,不裸刷心跳戳
            host = _hosts.pop() if _hosts else ''
            if any(k in payload for k in ('host', 'ip_address', 'ip')) and (
                    not host or any(ch in host for ch in '/@:?#[] \\') or len(host) > 253):
                return False
            port = payload.get('port')
            if 'port' in payload and not (isinstance(port,int) and not isinstance(port,bool) and 1<=port<=65535): return False
            caps = payload.get('capabilities')
            if 'capabilities' in payload and not (isinstance(caps,list) and len(caps)<=32 and all(isinstance(c,str) and len(c)<=64 for c in caps)): return False
            if node.status == 'disabled' or (node.status == 'inactive' and not getattr(node, 'expired', False)):
                return False
            if host and node.ip_address and host != node.ip_address: return False
            if isinstance(port,int) and node.port and port != node.port: return False
            _status = payload.get('status')
            if _status is not None:
                _status = str(_status).strip().lower()
                if _status not in NODE_STATUSES:
                    return False
            # 过期 inactive 复活须显式 active + 端点身份齐全,裸心跳不刷戳复活
            if node.status == 'inactive' and getattr(node, 'expired', False):
                if not (_status == 'active' and host == node.ip_address
                        and isinstance(port, int) and port == node.port):
                    return False
            import math as _m_hb
            _metrics = {}
            for _dst, _keys, _int in (('cpu_usage', ('cpu_usage', 'cpu_percent'), False),
                                      ('memory_usage', ('memory_usage', 'memory_percent'), False),
                                      ('task_count', ('task_count', 'active_tasks'), True)):
                _vals = [payload[k] for k in _keys if payload.get(k) is not None]
                if not _vals:
                    continue
                if len(_vals) > 1 and _vals[0] != _vals[1]:
                    return False
                _v = _vals[0]
                if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                        or not _m_hb.isfinite(_v) or _v < 0 \
                        or (_int and int(_v) != _v) or (not _int and _v > 100):
                    return False
                _metrics[_dst] = int(_v) if _int else float(_v)
            if payload.get('cpu_count') is not None:
                _cc = payload['cpu_count']
                if isinstance(_cc, bool) or not isinstance(_cc, int) or not 1 <= _cc <= 4096:
                    return False
                _metrics['cpu_count'] = _cc
            _mt, _mt_ok = _memory_total_alias(payload)
            if not _mt_ok:
                return False
            if _mt is not None:
                _metrics['memory_total'] = _mt
            for _k, _v in _metrics.items():
                setattr(node, _k, _v)
            if isinstance(caps,list) and caps:
                node.capabilities = [c for c in caps if c in KNOWN_CAPABILITIES]
                node.dropped_capabilities = [c for c in caps if c not in KNOWN_CAPABILITIES]
                node.capabilities_retained = False
                if node.dropped_capabilities:
                    logger.warning(f"节点 {node_id} 心跳未知capabilities已过滤披露: {node.dropped_capabilities}")
            elif isinstance(caps,list) and node.capabilities:
                node.capabilities_retained = True
                logger.warning(f"节点 {node_id} 心跳空capabilities,保留旧能力{node.capabilities}")
            if _status in ('unavailable','inactive','disabled','degraded','starting','busy','overloaded'):
                node.status = _status  # 合法自报如实落表,不当非法置 inactive
                node.expired = False
            elif _status == 'active':
                node.status = _effective_status('active', node); node.expired = False
            elif node.status == 'active' and not _usage_known(node):
                node.status = 'unknown'  # 裸心跳不维持无指标 active
            # 裸心跳只刷戳,不复活 unavailable/unknown/degraded/starting
            node.last_heartbeat = datetime.now()
            return True

    def probe_known_nodes(self):
        """周期探测已知节点健康 (单飞): 心跳断了也能靠探测
        发现恢复/失联, 不只靠过期降级。"""
        with self._lock:
            ids = [nid for nid in self.nodes
                   if nid not in self._probe_inflight]
            self._probe_inflight.update(ids)
        for nid in ids:
            def _probe(nid=nid):
                try:
                    self._update_node_stats_sync(nid)
                finally:
                    with self._lock:
                        self._probe_inflight.discard(nid)
            self.executor.submit(_probe)

    def remove_node(self, node_id: str) -> bool:
        """移除节点:同步注销 bridge 注册表与健康缓存,防移除后仍被路由"""
        removed = False
        with self._lock:
            if node_id in self.nodes:
                del self.nodes[node_id]
                removed = True
        bridge = getattr(self, 'http_bridge', None)
        if bridge is not None and hasattr(bridge, 'remove_node'):
            if node_id in getattr(bridge, 'available_nodes', {}):
                bridge.remove_node(node_id)
                removed = True
        # 健康缓存在 bridge 上,清 service 自身属性是清了个寂寞
        if bridge is not None and hasattr(bridge, '_invalidate_health'):
            bridge._invalidate_health(node_id)
        if removed:
            logger.info(f"移除节点: {node_id}")
        return removed

    def get_all_nodes_status(self) -> List[Dict[str, Any]]:
        """
        获取所有节点状态（非阻塞版本）
        返回节点状态列表，与UI监控对话框兼容

        注意：返回当前缓存的值，后台异步更新
        """
        self._expire_stale_nodes()
        nodes_status = []
        for node_id, node in self.nodes.items():
            # 计算运行时间（从节点创建时间到现在）
            uptime_seconds = 0
            if hasattr(node, 'created_at') and node.created_at:
                uptime_seconds = (datetime.now() - node.created_at).total_seconds()
            elif node.last_heartbeat:
                # Fallback: 使用心跳时间
                uptime_seconds = (datetime.now() - node.last_heartbeat).total_seconds()

            _clock_skew = uptime_seconds < 0
            if _clock_skew or not (hasattr(node,'created_at') and node.created_at) and not node.last_heartbeat:
                uptime_seconds = None

            # 在后台线程中异步更新节点状态（不阻塞）
            self._schedule_node_stats_update(node_id)

            nodes_status.append({
                'node_id': node.node_id,
                'host': node.ip_address,
                'port': node.port,
                'status': node.status,
                'node_type': node.node_type if hasattr(node, 'node_type') else 'worker',
                'cpu_usage_percent': node.cpu_usage,
                'memory_usage_percent': node.memory_usage,
                'current_tasks': node.task_count,
                'uptime_seconds': int(uptime_seconds) if uptime_seconds is not None else None,
                'metrics_known': _metrics_known(node),
                'schedulable': _node_schedulable(node),
                'clock_skew': _clock_skew,
                'last_heartbeat': node.last_heartbeat,
                'capabilities': __import__('copy').deepcopy(node.capabilities),
                'dropped_capabilities': list(getattr(node, 'dropped_capabilities', []) or [])
            })
        return nodes_status

    def _schedule_node_stats_update(self, node_id: str):
        """
        调度后台更新节点统计（不阻塞）
        """
        with self._lock:
            if node_id in self._probe_inflight: return
            self._probe_inflight.add(node_id)
        def update_worker():
            try:
                self._update_node_stats_sync(node_id)
            except Exception as e:
                logger.debug(f"后台更新节点 {node_id} 统计失败: {e}")
            finally:
                with self._lock: self._probe_inflight.discard(node_id)

        # 使用线程池执行器异步更新
        if hasattr(self, 'executor'):
            self.executor.submit(update_worker)
        else:
            # 如果没有executor，创建单独线程
            thread = threading.Thread(target=update_worker, daemon=True)
            thread.start()

    def _update_node_stats_sync(self, node_id: str):
        """
        同步更新节点统计信息（在后台线程中调用，不阻塞UI）
        健康探测带 X-API-Key; 非 200/异常一律降 inactive, 不保留假 active。
        """
        if node_id not in self.nodes:
            return
        node = self.nodes[node_id]
        if node.status == "discovered":
            return  # 未鉴权候选: 不探活, 更不带 key
        _ep=(node.ip_address,node.port)
        try:
            import requests
            url = f"http://{_ep[0]}:{_ep[1]}/api/v1/health"
            from core.security.url_validator import safe_http_request as _shr
            _status, _body = _shr(url, headers=_node_api_headers(node),
                                  timeout=1, mode='lan_ok', max_bytes=1024*1024)
            class _R:  # 兼容下方 status_code/json 用法
                status_code = _status
                def json(self):
                    from core.strict_json import strict_json_loads as _sj214; return _sj214(_body.decode('utf-8'))
            response = _R()
            if self.nodes.get(node_id) is not node or (node.ip_address,node.port)!=_ep:
                logger.warning(f"节点 {node_id} 探活期间端点变更,旧响应不刷新端点"); return
            if response.status_code == 200:
                data = response.json()
                # 迭代125: 节点自报字段校验,非法整包拒绝且不刷新心跳防毒化调度
                import math as _m
                if not isinstance(data, dict) or data.get('node_id') != node_id or not all(
                        k in data for k in ('status','cpu_percent','memory_percent','active_tasks')):
                    logger.warning(f"节点 {node_id} 健康字段缺失,拒绝更新不刷新心跳")
                    node.status = 'inactive'; node.expired = True
                    return
                _st = data.get('status')
                _cpu = data.get('cpu_percent'); _mem = data.get('memory_percent')
                _tc = data.get('active_tasks')
                _caps = data.get('capabilities')
                if (_st not in NODE_STATUSES
                        or isinstance(_cpu,bool) or isinstance(_mem,bool) or isinstance(_tc,bool)
                        or not isinstance(_cpu,(int,float)) or not _m.isfinite(_cpu)
                        or not isinstance(_mem,(int,float)) or not _m.isfinite(_mem)
                        or not isinstance(_tc,int) or _tc < 0
                        or not (0 <= _cpu <= 100) or not (0 <= _mem <= 100)
                        or (_caps is not None and (not isinstance(_caps,list) or len(_caps)>32
                            or not all(isinstance(c,str) for c in _caps)))):
                    logger.warning(f"节点 {node_id} 健康字段非法,拒绝更新不刷新心跳")
                    node.status = 'inactive'; node.expired = True
                    return
                _cc = data.get('cpu_count')
                _mt, _mt_ok = _memory_total_alias(data)
                if (_cc is not None and (isinstance(_cc, bool)
                        or not isinstance(_cc, int) or not 1 <= _cc <= 4096)) \
                        or not _mt_ok:
                    logger.warning(f"节点 {node_id} 健康资源总量非法,拒绝更新")
                    node.status = 'inactive'; node.expired = True
                    return
                node.cpu_usage = float(_cpu)
                node.memory_usage = float(_mem)
                node.task_count = _tc
                if _cc is not None:
                    node.cpu_count = _cc
                if _mt is not None:
                    node.memory_total = float(_mt)
                # degraded/unavailable 如实落表(不置 inactive);cpu/mem 100%
                # 自报 active 降 overloaded 不派活
                node.status = _effective_status(_st, node)
                node.expired = False
                node.last_heartbeat = datetime.now()
                if _caps:
                    node.capabilities_retained = False
                    node.capabilities = [c for c in _caps if c in KNOWN_CAPABILITIES]
                    node.dropped_capabilities = [c for c in _caps if c not in KNOWN_CAPABILITIES]
                    if node.dropped_capabilities:
                        logger.warning(f"节点 {node_id} 健康未知capabilities已过滤披露: {node.dropped_capabilities}")
                return
            logger.warning(
                f"节点 {node_id} 健康探测 HTTP {response.status_code}, 降 inactive")
            node.status = 'inactive'; node.expired = True
        except Exception as e:
            logger.warning(f"节点 {node_id} 健康探测失败 ({type(e).__name__}), 降 inactive")
            node.status = 'inactive'; node.expired = True

    def test_node_connection(self, node_id: str) -> Optional[Dict[str, Any]]:
        """
        测试节点连接
        返回测试结果，包含响应时间等信息
        """
        if node_id not in self.nodes:
            logger.warning(f"节点 {node_id} 不存在")
            return {
                'success': False,
                'error': '节点不存在'
            }

        node = self.nodes[node_id]
        start_time = datetime.now()

        try:
            # 使用distributed_http_bridge测试连接
            if self.http_bridge and hasattr(self.http_bridge, 'get_node_status'):
                import asyncio
                # 创建异步任务

                async def test():
                    node_info = {
                        'node_id': node.node_id,
                        'host': node.ip_address,
                        'port': node.port
                    }
                    status = await self.http_bridge.get_node_status(
                        f"http://{node.ip_address}:{node.port}"
                    )
                    return status

                # 运行异步测试
                loop = asyncio.get_event_loop()
                result = loop.run_until_complete(test())

                _st = result.get('status') if isinstance(result, dict) else None
                if isinstance(result, dict) and result.get('node_id') != node_id:
                    node.status = 'inactive'; node.expired = True
                    return {'success': False, 'error': 'node_id_mismatch', 'node_status': 'inactive'}
                if result and _st in ('healthy', 'active', 'busy', 'idle', 'online'):
                    response_time = (datetime.now() - start_time).total_seconds() * 1000
                    logger.info(f"节点 {node_id} 连接成功，响应时间: {response_time:.2f}ms")
                    return {
                        'success': True,
                        'response_time': round(response_time, 2),
                        'node_status': result
                    }
                if result:
                    return {'success': False, 'node_status': _st or 'unknown',
                            'error': f'节点状态非健康: {_st or "unknown"}'}

            # Fallback: 真实HTTP测试
            import time
            import requests

            start_time = time.time()
            try:
                # 真实HTTP请求测试节点健康
                url = f"http://{node.ip_address}:{node.port}/api/v1/health"
                # R240-P0: SSRF 校验节点 URL (lan_ok: 允许内网, 拦回环/元数据)
                from core.security.url_validator import safe_http_request as _shr
                _status, _body = _shr(url, headers=_node_api_headers(node),
                                      timeout=5, mode='lan_ok', max_bytes=1024*1024)
                class _R:
                    status_code = _status
                    def json(self):
                        from core.strict_json import strict_json_loads as _sj214; return _sj214(_body.decode('utf-8'))
                response = _R()
                response_time = (time.time() - start_time) * 1000

                if response.status_code == 200:
                    health_data = response.json()
                    if not isinstance(health_data, dict) or health_data.get('node_id') != node_id:
                        node.status = 'inactive'; node.expired = True
                        return {'success': False, 'error': 'node_id_mismatch', 'node_status': 'inactive'}
                    node_status = health_data.get('status')
                    if node_status not in ('healthy', 'active', 'busy', 'idle', 'online'):
                        node.status = node_status or 'unknown'
                        return {'success': False,
                                'response_time': round(response_time, 2),
                                'node_status': node_status or 'unknown',
                                'error': f'节点状态非健康: {node_status or "unknown"}'}
                    logger.info(f"节点 {node_id} 连接成功，响应时间: {response_time:.2f}ms")

                    node.status = node_status
                    node.last_heartbeat = datetime.now()

                    # 获取节点能力（第一次测试时）
                    _caps = health_data.get('capabilities')
                    if isinstance(_caps, list) and len(_caps) <= 32 and all(isinstance(c, str) for c in _caps):
                        if not node.capabilities or node.capabilities == [""]:
                            node.capabilities = list(_caps)
                            logger.info(f"节点 {node_id} 能力已获取: {node.capabilities}")

                    return {
                        'success': True,
                        'response_time': round(response_time, 2),
                        'node_status': node_status,
                        'capabilities': __import__('copy').deepcopy(node.capabilities)
                    }
                else:
                    node.status = 'inactive'; node.expired = True
                    return {
                        'success': False,
                        'error': f"HTTP {response.status_code}"
                    }
            except Exception as e:
                logger.warning(f"节点 {node_id} HTTP测试失败: {e}，节点可能离线")
                node.status = 'inactive'; node.expired = True
                return {
                    'success': False,
                    'error': str(e),
                    'node_status': 'inactive'
                }
            except Exception as e:
                logger.error(f"节点 {node_id} 测试异常: {e}")
                node.status = 'inactive'; node.expired = True
                return {
                    'success': False,
                    'error': str(e),
                    'node_status': 'inactive'
                }

        except Exception as e:
            logger.error(f"测试节点 {node_id} 连接失败: {e}")
            return {
                'success': False,
                'error': str(e)
            }

    def submit_task(self, task: DistributedTask) -> str:
        """提交任务; 重复 task_id 幂等返回已有 id, 不重复入队执行。

        入队前整单校验:终态/已取消/结果未知不得复活入队,priority
        须有限整数1..10(NaN会毒化队列排序),id/type非空,task_data
        深拷贝防调用方事后篡改已入队 payload。"""
        import copy as _copy214, math as _math214
        if not isinstance(getattr(task, 'task_id', None), str) \
                or not task.task_id.strip():
            raise ValueError(f'任务 task_id 须非空字符串: {getattr(task, "task_id", None)!r}')
        if not isinstance(getattr(task, 'task_type', None), str) \
                or not task.task_type.strip():
            raise ValueError(f'任务 task_type 须非空字符串: {getattr(task, "task_type", None)!r}')
        if getattr(task, 'status', None) != 'pending':
            raise ValueError(f'任务 status 须 pending 才可入队: {getattr(task, "status", None)!r}')
        for _flag in ('cancel_requested', 'result_unknown'):
            _v = getattr(task, _flag, None)
            if _v is not False:
                raise ValueError(f'任务 {_flag} 须真 bool False 才可入队: {_v!r}')
        _p = getattr(task, 'priority', None)
        if isinstance(_p, bool) or not isinstance(_p, (int, float)) \
                or not _math214.isfinite(float(_p)) or int(_p) != _p \
                or not (1 <= int(_p) <= 10):
            raise ValueError(f'任务 priority 须有限整数1..10: {_p!r}')
        task.priority = int(_p)
        if not isinstance(getattr(task, 'task_data', None), dict):
            raise ValueError(f'任务 task_data 须 dict: {type(getattr(task, "task_data", None)).__name__}')
        if not isinstance(getattr(task, 'created_time', None), datetime):
            raise ValueError(f'任务 created_time 须 datetime: {getattr(task, "created_time", None)!r}')
        task.task_data = _copy214.deepcopy(task.task_data)
        with self._lock:
            known = ({t.task_id for t in self.task_queue}
                     | set(self.running_tasks)
                     | {t.task_id for t in self.completed_tasks})
            if task.task_id in known:
                _exist=next((t for t in list(self.task_queue)+list(self.running_tasks.values())+list(self.completed_tasks) if t.task_id==task.task_id),None)
                if _exist is not None and (_exist.task_type!=task.task_type or _exist.task_data!=task.task_data):
                    raise ValueError(f'重复task_id payload不一致拒绝: {task.task_id}')
                logger.warning(f"重复 task_id 忽略: {task.task_id}")
                return task.task_id
            if len(self.task_queue) >= 10000:
                raise RuntimeError('distributed_pending_queue_full:10000')
            self.task_queue.append(task)
            # priority 数字越小越高
            self.task_queue.sort(key=lambda t: (t.priority, t.created_time))
        logger.info(f"提交任务: {task.task_id} (类型: {task.task_type})")
        return task.task_id

    def schedule_tasks(self):
        with self._lock:
            self._schedule_tasks_locked()

    def _schedule_tasks_locked(self):
        """
        调度任务（基于节点能力和负载均衡）

        调度策略：
        1. 匹配节点能力：任务类型必须在节点capabilities中
        2. 负载均衡：优先选择负载较低的节点
        3. 优先级调度：高优先级任务优先分配
        4. Fallback机制：找不到合适节点时，fallback到本地执行
        """
        self._expire_stale_nodes()
        # 未知指标/饱和节点不调度(None 不与 int 比较、不冒充 0 负载)
        available_nodes = [node for node in self.nodes.values()
                           if _node_schedulable(node)]

        # 按负载排序（负载低的优先）
        available_nodes.sort(key=lambda n: (n.task_count, n.cpu_usage))

        # 尝试将任务分配给远程节点
        for node in available_nodes:
            if not self.task_queue:
                break

            # 找到适合的任务（基于能力匹配）
            suitable_task = self._find_suitable_task_for_node(node)

            if suitable_task:
                self._assign_task_to_node(suitable_task, node)

        # capability mismatch: wait max 60s then local fallback (not forever pending)
        if self.task_queue and available_nodes:
            _now=datetime.now()
            _stale=[t for t in list(self.task_queue) if (_now-t.created_time).total_seconds()>60]
            for task in _stale:
                logger.warning(f"能力不匹配超60s本地执行: {task.task_id}")
                self._execute_task_locally(task)
        if self.task_queue and not available_nodes:
            logger.warning(f"没有可用远程节点，将{len(self.task_queue)}个任务fallback到本地执行")
            for task in list(self.task_queue):  # 使用list()复制避免迭代中修改
                self._execute_task_locally(task)

    def requeue_task(self, task: DistributedTask, reason: str = "") -> bool:
        """未被节点接单的任务重排队首 (已接单/结果未知不得调用,
        防远程+本地双跑)。"""
        with self._lock:
            if task.task_id in self.running_tasks:
                return False
            if any(t.task_id == task.task_id for t in self.task_queue):
                return False
            if any(t.task_id == task.task_id for t in self.completed_tasks):
                return False  # 终态ID(异对象)不得复活
            if len(self.task_queue) >= 10000:
                return False  # requeue不得绕队列上限
            if str(getattr(task, 'status', '')).lower() in (
                    'completed', 'failed', 'cancelled', 'cancelling',
                    'running', 'running_locally') or getattr(task, 'result_unknown', False) or getattr(task, 'cancel_requested', False):
                return False
            task.status = "pending"
            task.assigned_node = None
            task.error_message = reason or task.error_message
            self.task_queue.append(task)
            self.task_queue.sort(key=lambda t: (t.priority, t.created_time))
            return True

    def _execute_task_locally(self, task: DistributedTask):
        """无可用远程节点时本地执行 (与 DistributedService 同名方法同义)。"""
        if task in self.task_queue:
            self.task_queue.remove(task)
        task.status = "running_locally"
        task.assigned_node = "local"
        task.start_time = datetime.now()
        self.running_tasks[task.task_id] = task
        local_node = NodeInfo(
            node_id="local", ip_address="localhost", port=0,
            status="active", node_type="local",
            last_heartbeat=datetime.now())
        self.executor.submit(self._execute_task_on_node, task, local_node)

    def _find_suitable_task_for_node(self, node: NodeInfo) -> Optional[DistributedTask]:
        """
        为节点找到合适的任务（基于能力匹配）

        匹配规则：
        1. 精确匹配：任务类型直接在capabilities中
        2. 类别匹配：支持任务类别映射（如backtest -> analysis）
        3. 优先级优先：在符合能力的任务中选择优先级最高的
        """
        # 任务类型映射表（某些任务类型的可替代能力）
        # 只认节点真宣称的能力: 旧映射把 backtest 派给只有
        # analysis/data_process 的节点, 节点端未实现只会 degraded
        task_capability_mapping = {
            'backtest': ['backtest'],
            'optimization': ['optimization'],
            'analysis': ['analysis'],
            'data_import': ['data_import'],
        }

        node_capabilities = node.capabilities or []

        # 按优先级从高到低遍历任务队列
        # priority 数字越小越高 (旧 reverse=True 优先级反转)
        for task in sorted(self.task_queue, key=lambda t: (t.priority, t.created_time)):
            task_type = task.task_type

            # 精确匹配
            if task_type in node_capabilities:
                return task

            # 类别匹配（检查映射表）
            if task_type in task_capability_mapping:
                required_capabilities = task_capability_mapping[task_type]
                # 如果节点支持任何一个可替代能力
                if any(cap in node_capabilities for cap in required_capabilities):
                    return task

        return None

    def _assign_task_to_node(self, task: DistributedTask, node: NodeInfo):
        """将任务分配给节点"""
        try:
            task.status = "assigned"
            task.assigned_node = node.node_id
            task.start_time = datetime.now()

            self.task_queue.remove(task)
            self.running_tasks[task.task_id] = task
            node.task_count=(node.task_count or 0)+1
            try:
                future = self.executor.submit(self._execute_task_on_node, task, node)
            except Exception:
                node.task_count=max(0,node.task_count-1); raise

            logger.info(f"任务 {task.task_id} 已分配给节点 {node.node_id}")

        except Exception as e:
            logger.error(f"分配任务失败: {e}")
            task.status = "failed"; task.error_message = str(e)
            self.running_tasks.pop(task.task_id,None)
            if task not in self.completed_tasks:
                self.completed_tasks.append(task); del self.completed_tasks[:-500]

    def _execute_task_on_node(self, task: DistributedTask, node: NodeInfo):
        """在节点上执行任务 - 使用HTTP Bridge真正分布式执行"""
        try:
            _reg=self.nodes.get(node.node_id)
            if node.node_id!="local" and (_reg is None or (_reg.ip_address,_reg.port)!=(node.ip_address,node.port)):
                raise RuntimeError('节点端点已变更/已移除,拒绝派发防串址')
            is_local = node.node_type == "local" or node.node_id == "local"
            # 使用HTTP Bridge进行真正的分布式执行
            if not is_local and self.http_bridge and hasattr(self.http_bridge, '_execute_distributed'):
                import asyncio

                # 目标节点注册进 bridge (旧实现只建 node_dict 不注册,
                # bridge 无可用节点恒抛错); 带节点 api_key 供下发鉴权。
                if hasattr(self.http_bridge, 'add_node'):
                    self.http_bridge.add_node(
                        node.node_id, node.ip_address, node.port,
                        api_key=getattr(node, 'api_key', None))

                # 异步执行任务
                async def execute():
                    # 迭代125: 调度已选定节点,指定节点执行不串到别节点/不拆分
                    _node = self.http_bridge.available_nodes.get(node.node_id)
                    if _node is not None and hasattr(self.http_bridge, '_execute_on_specific_node'):
                        return await self.http_bridge._execute_on_specific_node(
                            _node, task.task_id, task.task_type, task.task_data, task.priority, 300)
                    return await self.http_bridge._execute_distributed(
                        task_id=task.task_id,
                        task_type=task.task_type,
                        task_data=task.task_data,
                        priority=task.priority,
                        timeout=300
                    )

                # 运行异步任务（在线程池中需要创建新的事件循环）
                try:
                    # 尝试获取当前事件循环
                    loop = asyncio.get_event_loop()
                    if loop.is_running():
                        # 如果事件循环已运行，使用run_coroutine_threadsafe
                        future = asyncio.run_coroutine_threadsafe(execute(), loop)
                        try:
                            task_result = future.result(timeout=320)
                        except Exception:
                            future.cancel()
                            raise
                    else:
                        # 否则直接运行
                        task_result = loop.run_until_complete(execute())
                except RuntimeError as _re:
                    # bridge 的未接单/结果未知也是 RuntimeError 子类,
                    # 不得误判为无事件循环而重跑一遍 (双跑)
                    if type(_re).__name__ in (
                            'RemoteNotAcceptedError',
                            'RemoteResultUnknownError'):
                        raise
                    logger.debug(f"线程池中创建新的事件循环执行任务 {task.task_id}")
                    loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(loop)
                    try:
                        task_result = loop.run_until_complete(execute())
                    finally:
                        loop.close()

                result = task_result.result if task_result else {}
                bridge_status = str(getattr(task_result, 'status', '') or '')
                bridge_status = bridge_status.split('.')[-1].lower()
                if bridge_status != 'completed':
                    task.result = result if isinstance(result, dict) else None
                    raise RuntimeError(
                        f"bridge task not completed: {bridge_status or 'no result'}"
                        f" {getattr(task_result, 'error', '') or ''}".strip())
                logger.info(f"HTTP Bridge执行完成: {task.task_id}")

            else:
                # Fallback: 本地执行（无HTTP Bridge或无节点时）
                logger.warning(f"HTTP Bridge不可用，fallback到本地执行: {task.task_id}")

                # 根据任务类型执行不同逻辑
                if task.task_type == "analysis":
                    result = self._execute_analysis_task(task, node)
                elif task.task_type == "backtest":
                    result = self._execute_backtest_task(task, node)
                elif task.task_type == "optimization":
                    result = self._execute_optimization_task(task, node)
                elif task.task_type == "data_import":
                    result = self._execute_data_import_task(task, node)
                else:
                    raise ValueError(f"不支持的任务类型: {task.task_type}")

            # 内层状态向上传播: degraded/failed/service_unavailable/error/
            # saved_to_db=False 不得报 completed (旧实现一律 completed)。
            if not isinstance(result, dict) or not result:
                task.result = result if isinstance(result, dict) else None
                raise RuntimeError(f"task result empty/non-dict: {type(result).__name__}")
            if True:
                inner_status = result.get('status')
                from core.bool_parsing import receipt_ok as _rok, strict_bool as _sb
                _markers = any(k in result for k in ('success','ok','status','error','errors','degraded','partial'))
                # 成功回执带标记但 result 载荷为 None/空:判失败不报完成
                _empty_payload = ('result' in result and not result.get('result')
                                  and (_sb(result.get('success')) or _sb(result.get('ok'))
                                       or str(inner_status or '').strip().lower()
                                       in ('completed', 'success', 'ok', 'done', 'complete')))
                try:
                    from distributed_node.api.models import _result_marker_error as _rme
                    _marker_err = _rme(result, completed=True)
                except Exception:
                    _marker_err = None
                _bad_inner = _empty_payload or bool(_marker_err) or (_markers and not _rok(result)) or result.get('error') or result.get('errors') \
                    or ('saved_to_db' in result and not _sb(result.get('saved_to_db'))) \
                    or _sb(result.get('degraded')) or _sb(result.get('partial')) \
                    or (isinstance(result.get('failed_count'),(int,float)) and not isinstance(result.get('failed_count'),bool) and result.get('failed_count')>0) \
                    or (isinstance(result.get('failed_nodes'),(int,float)) and not isinstance(result.get('failed_nodes'),bool) and result.get('failed_nodes')>0)
                if _bad_inner:
                    task.result = result
                    raise RuntimeError(
                        str(result.get('error') or _marker_err or
                            ('success receipt with empty result payload' if _empty_payload
                             else f"inner status: {inner_status}")))
            with self._lock:
                if task.cancel_requested:
                    task.status = "cancelled"
                    task.result = None
                else:
                    task.status = "completed"
                    task.result = result
                task.end_time = datetime.now()
                if self.running_tasks.pop(task.task_id, None) is not None and node.node_id in self.nodes: node.task_count=max(0,(node.task_count or 0)-1)
                if task not in self.completed_tasks:
                    self.completed_tasks.append(task)
                del self.completed_tasks[:-500]  # 历史限长

            logger.info(f"任务 {task.task_id} 在节点 {node.node_id} 上执行完成")

        except Exception as e:
            if type(e).__name__ == 'RemoteResultUnknownError':
                task.result_unknown=True
            if type(e).__name__ == 'RemoteNotAcceptedError' and not task.cancel_requested:
                # 未接单: 安全转本地执行 (失败重排/降级), 不报 failed
                logger.warning(f"远程未接单, 转本地执行 {task.task_id}: {e}")
                with self._lock:
                    self.running_tasks.pop(task.task_id, None)
                self._execute_task_locally(task)
                return
            logger.error(f"任务执行失败: {e}")
            import traceback
            logger.error(traceback.format_exc())
            with self._lock:
                task.status = "cancelled" if task.cancel_requested else ("timeout_unknown" if task.result_unknown else "failed")
                task.error_message = str(e)
                task.end_time = datetime.now()
                if self.running_tasks.pop(task.task_id, None) is not None and node.node_id in self.nodes: node.task_count=max(0,(node.task_count or 0)-1)
                if task not in self.completed_tasks:
                    self.completed_tasks.append(task)
                del self.completed_tasks[:-500]

    def _execute_analysis_task(self, task: DistributedTask, node: NodeInfo) -> Dict[str, Any]:
        """执行真实分析任务"""
        stock_code = task.task_data.get("stock_code")
        if not stock_code:
            return {"task_type": "analysis", "status": "failed",
                    "error": "missing stock_code", "processed_by": node.node_id, "is_mock": False}
        analysis_type = task.task_data.get("analysis_type", "technical")

        try:
            # 调用真实分析服务
            from core.services.analysis_service import AnalysisService, TimeFrame
            from core.containers import get_service_container

            container = get_service_container()

            if container.is_registered(AnalysisService):
                analysis_service = container.resolve(AnalysisService)
                logger.info(f"执行真实{analysis_type}分析: {stock_code}")

                # 调用真实分析方法
                _err = None
                if analysis_type == "technical":
                    signals = analysis_service.generate_signals(stock_code, TimeFrame.DAILY)
                    _err = getattr(analysis_service, 'last_signal_error', None)
                    result = {
                        "signals": [{"type": s.signal_type, "strength": s.strength,
                                     "indicator": s.indicator_id} for s in signals],
                        "signal_count": len(signals)
                    }
                elif analysis_type == "indicator":
                    indicator_id = task.task_data.get("indicator_id", "ma_20")
                    values = analysis_service.calculate_indicator(indicator_id, stock_code, TimeFrame.DAILY)
                    _err = getattr(analysis_service, 'last_calculate_error', None)
                    if not values and not _err:
                        _err = 'no_indicator_values'
                    result = {
                        "indicator_id": indicator_id,
                        "values": [{"time": str(v.timestamp), "value": float(v.value)}
                                   for v in values[-50:]],
                        "count": len(values)
                    }
                elif analysis_type in ("comprehensive", "combined"):
                    signals = analysis_service.generate_signals(stock_code, TimeFrame.DAILY)
                    _err = getattr(analysis_service, 'last_signal_error', None)
                    result = {
                        "signals": [{"type": s.signal_type, "strength": s.strength} for s in signals],
                        "metrics": analysis_service.get_analysis_metrics().__dict__
                    }
                else:
                    return {"task_type": "analysis", "stock_code": stock_code,
                            "analysis_type": analysis_type, "status": "failed",
                            "error": f"unknown analysis_type: {analysis_type}",
                            "processed_by": node.node_id, "is_mock": False}
                if _err:
                    return {"task_type": "analysis", "stock_code": stock_code,
                            "analysis_type": analysis_type, "status": "degraded",
                            "error": str(_err), "result": result,
                            "processed_by": node.node_id, "is_mock": False}
                return {
                    "task_type": "analysis", "status": "completed",
                    "stock_code": stock_code,
                    "analysis_type": analysis_type,
                    "result": result,
                    "processed_by": node.node_id,
                    "is_mock": False
                }
            else:
                logger.warning("AnalysisService未注册，返回待集成状态")
                return {
                    "task_type": "analysis",
                    "stock_code": stock_code,
                    "status": "service_unavailable",
                    "message": "AnalysisService未注册到服务容器",
                    "processed_by": node.node_id,
                    "is_mock": False
                }
        except Exception as e:
            logger.error(f"分析任务失败: {e}")
            return {
                "task_type": "analysis",
                "stock_code": stock_code,
                "error": str(e),
                "processed_by": node.node_id,
                "is_mock": False
            }

    def _execute_backtest_task(self, task: DistributedTask, node: NodeInfo) -> Dict[str, Any]:
        """执行真实回测任务"""
        stock_code = task.task_data.get("stock_code")
        strategy = task.task_data.get("strategy")
        if not stock_code or not strategy:
            return {"task_type": "backtest", "status": "failed",
                    "error": "missing stock_code/strategy", "processed_by": node.node_id, "is_mock": False}
        # 身份别名互核:stock_code/symbol/code/ts_code/ticker 冲突拒绝
        _id_vals = [task.task_data.get(_k) for _k in
                    ('stock_code', 'symbol', 'code', 'ts_code', 'ticker')
                    if task.task_data.get(_k) is not None]
        from core.symbol_identity import identity_conflict as _icf_dist
        if any(not isinstance(v, str) or not v.strip() for v in _id_vals) \
                or _icf_dist(_id_vals):
            return {"task_type": "backtest", "status": "failed",
                    "error": "stock identity alias conflict",
                    "processed_by": node.node_id, "is_mock": False}
        period = task.task_data.get("period", "1y")
        initial_capital = task.task_data.get("initial_capital", 100000)

        try:
            logger.info(f"执行真实回测: {stock_code}, 策略: {strategy}, 周期: {period}")

            try:
                from backtest.unified_backtest_engine import UnifiedBacktestEngine
                from backtest.strategy.signal_generator import SignalGenerator
                import pandas as pd

                stock_service = None
                try:
                    from core.services.stock_service import StockService
                    from core.containers import get_service_container
                    container = get_service_container()
                    stock_service = container.resolve(StockService)
                    if not stock_service._initialized:
                        stock_service._do_initialize()
                except Exception as service_error:
                    logger.warning(f"StockService初始化失败: {service_error}")

                if stock_service is None or not stock_service._initialized:
                    return {
                        "task_type": "backtest",
                        "stock_code": stock_code,
                        "strategy": strategy,
                        "status": "service_unavailable",
                        "message": "股票服务不可用",
                        "processed_by": node.node_id,
                        "is_mock": False
                    }

                period_map = {
                    "1w": 7, "2w": 14, "1m": 30, "3m": 90,
                    "6m": 180, "1y": 365, "2y": 730, "5y": 1825
                }
                if period not in period_map:
                    return {"task_type": "backtest", "stock_code": stock_code,
                            "strategy": strategy, "status": "failed",
                            "error": f"invalid_period: {period}",
                            "processed_by": node.node_id, "is_mock": False}
                days = period_map[period]
                kdata = stock_service.get_kdata(stock_code, period='D', count=days)

                if kdata is None or kdata.empty:
                    return {
                        "task_type": "backtest",
                        "stock_code": stock_code,
                        "strategy": strategy,
                        "status": "no_data",
                        "message": "无法获取股票数据",
                        "processed_by": node.node_id,
                        "is_mock": False
                    }
                if len(kdata) > 200000:
                    return {"task_type": "backtest", "stock_code": stock_code,
                            "strategy": strategy, "status": "invalid_data",
                            "error": "kdata rows > 200000",
                            "processed_by": node.node_id, "is_mock": False}
                _gate_err, _gate_degraded = _backtest_kdata_gate(
                    kdata, stock_code)
                if _gate_err:
                    return {"task_type": "backtest", "stock_code": stock_code,
                            "strategy": strategy, "status": "invalid_data",
                            "error": _gate_err,
                            "processed_by": node.node_id, "is_mock": False}

                close_col = 'close' if 'close' in kdata.columns else ('收盘' if '收盘' in kdata.columns else None)
                if close_col is None:
                    return {
                        "task_type": "backtest",
                        "stock_code": stock_code,
                        "strategy": strategy,
                        "status": "invalid_data",
                        "message": "数据中缺少价格列",
                        "processed_by": node.node_id,
                        "is_mock": False
                    }

                # NaN/Inf/非正close不得ffill陈旧价:剔除并披露degraded
                import math as _math_dist
                _close_num = pd.to_numeric(kdata[close_col], errors='coerce')
                _close_ok = _close_num.apply(
                    lambda v: _math_dist.isfinite(v) and v > 0)
                _bad = int((~_close_ok).sum())
                kdata = kdata.copy()
                if _bad:
                    kdata = kdata[_close_ok].copy()
                    if kdata.empty:
                        return {
                            "task_type": "backtest", "stock_code": stock_code,
                            "strategy": strategy, "status": "invalid_data",
                            "message": "K线close全为缺失/非正",
                            "processed_by": node.node_id, "is_mock": False,
                        }
                kdata['close'] = pd.to_numeric(kdata[close_col], errors='coerce')
                kdata['signal'] = 0

                strategy_params = task.task_data.get("strategy_params", {})
                signal_generator = SignalGenerator()
                kdata = signal_generator.generate_signals(kdata, strategy, strategy_params)
                if kdata is None or not isinstance(kdata, pd.DataFrame) \
                        or kdata.empty or 'signal' not in kdata.columns \
                        or 'close' not in kdata.columns:
                    return {"task_type": "backtest", "stock_code": stock_code,
                            "strategy": strategy, "status": "invalid_data",
                            "error": "signal generation returned empty/no signal",
                            "processed_by": node.node_id, "is_mock": False}
                _gate_err2, _gate_deg2 = _backtest_kdata_gate(
                    kdata, stock_code)
                if _gate_err2:
                    return {"task_type": "backtest", "stock_code": stock_code,
                            "strategy": strategy, "status": "invalid_data",
                            "error": _gate_err2,
                            "processed_by": node.node_id, "is_mock": False}
                _gate_degraded = list(dict.fromkeys(
                    _gate_degraded + _gate_deg2))
                _sig = pd.to_numeric(kdata['signal'], errors='coerce')
                if _sig.isna().all() or not (_sig.fillna(0) != 0).any():
                    _gate_degraded.append('empty_signal_no_coverage')
                elif _sig.isna().any():
                    _gate_degraded.append('signal_nan_rows')

                stop_loss_pct = task.task_data.get('stop_loss_pct')
                take_profit_pct = task.task_data.get('take_profit_pct')
                max_holding_periods = task.task_data.get('max_holding_periods')

                engine = UnifiedBacktestEngine()
                backtest_result = engine.run_backtest(
                    data=kdata,
                    signal_col='signal',
                    price_col='close',
                    initial_capital=initial_capital,
                    stop_loss_pct=stop_loss_pct,
                    take_profit_pct=take_profit_pct,
                    max_holding_periods=max_holding_periods
                )

                # 引擎失败透传(iter222B):此前 dict 结果被丢弃,error/degraded
                # 一律外层 completed。
                _engine_degraded = []
                if isinstance(backtest_result, dict):
                    _estate, _ereasons = _distributed_result_state(
                        backtest_result)
                    if _estate == 'failed':
                        return {"task_type": "backtest",
                                "stock_code": stock_code,
                                "strategy": strategy, "status": "failed",
                                "error": f"engine_failed:{_ereasons}",
                                "engine_result": {
                                    k: backtest_result.get(k) for k in
                                    ('status', 'error', 'errors', 'degraded')
                                    if k in backtest_result},
                                "processed_by": node.node_id,
                                "is_mock": False}
                    _engine_degraded.extend(_ereasons)
                elif not isinstance(backtest_result, pd.DataFrame):
                    return {"task_type": "backtest", "stock_code": stock_code,
                            "strategy": strategy, "status": "failed",
                            "error": "engine_result_invalid_type",
                            "processed_by": node.node_id, "is_mock": False}
                metrics_summary = engine.get_metrics_summary() if hasattr(engine, 'get_metrics_summary') else {}
                if isinstance(metrics_summary, dict) and metrics_summary:
                    _mstate, _mreasons = _distributed_result_state(
                        metrics_summary)
                    if _mstate == 'failed':
                        return {"task_type": "backtest",
                                "stock_code": stock_code,
                                "strategy": strategy, "status": "failed",
                                "error": f"engine_metrics_failed:{_mreasons}",
                                "processed_by": node.node_id,
                                "is_mock": False}
                    _engine_degraded.extend(_mreasons)
                # 回传上限:超限截断并披露,不无界回传全量 records
                _truncated = {}
                _backtest_records = kdata.head(
                    _BACKTEST_RETURN_CAP).to_dict('records')
                if len(kdata) > _BACKTEST_RETURN_CAP:
                    _truncated['backtest_data'] = {
                        'returned': _BACKTEST_RETURN_CAP,
                        'total': int(len(kdata))}
                _degraded_reasons = list(dict.fromkeys(
                    _gate_degraded + _engine_degraded
                    + (['bad_close_bars_dropped'] if _bad else [])
                    + (['return_truncated'] if _truncated else [])))
                result = {
                    "task_type": "backtest",
                    "stock_code": stock_code,
                    "strategy": strategy,
                    "period": period,
                    "status": "degraded" if _degraded_reasons else "completed",
                    "degraded": bool(_degraded_reasons),
                    "degraded_reasons": _degraded_reasons,
                    "dropped_bad_close_bars": _bad,
                    "truncated": _truncated,
                    "processed_by": node.node_id,
                    "is_mock": False,
                    "result": {
                        "backtest_data": _backtest_records,
                        "risk_metrics": metrics_summary,
                        "performance_summary": metrics_summary
                    }
                }

                if isinstance(backtest_result, pd.DataFrame):
                    result["result"]["trades"] = backtest_result.head(
                        _BACKTEST_RETURN_CAP).to_dict('records')
                    if len(backtest_result) > _BACKTEST_RETURN_CAP:
                        _truncated['trades'] = {
                            'returned': _BACKTEST_RETURN_CAP,
                            'total': int(len(backtest_result))}
                        result['status'] = 'degraded'
                        result['degraded'] = True
                        if 'return_truncated' not in _degraded_reasons:
                            _degraded_reasons.append('return_truncated')

                logger.info(f"回测完成: {stock_code}, 策略: {strategy}")
                return result

            except ImportError as import_err:
                logger.error(f"导入回测引擎失败: {import_err}")
                return {
                    "task_type": "backtest",
                    "stock_code": stock_code,
                    "strategy": strategy,
                    "status": "import_error",
                    "message": f"导入失败: {str(import_err)}",
                    "processed_by": node.node_id,
                    "is_mock": False
                }

        except Exception as e:
            import traceback
            logger.error(f"回测任务失败: {e}\n{traceback.format_exc()}")
            return {
                "task_type": "backtest",
                "stock_code": stock_code,
                "strategy": strategy,
                "error": str(e),
                "processed_by": node.node_id,
                "is_mock": False
            }

    def _execute_optimization_task(self, task: DistributedTask, node: NodeInfo) -> Dict[str, Any]:
        """执行真实优化任务:签名对齐 optimize_parameters(data: dict),
        结果 None/空/失败标记判失败,成功回执带 status/success 标记。"""
        pattern = task.task_data.get("pattern", "head_shoulders")
        method = task.task_data.get("method", "genetic")
        try:
            logger.info(f"执行真实优化: {pattern}, 方法: {method}")
            from core.containers import get_service_container
            container = get_service_container()
            from core.services.ai_prediction_service import AIPredictionService
            if not container.is_registered(AIPredictionService):
                logger.warning("AIPredictionService未注册")
                return {"task_type": "optimization", "pattern": pattern,
                        "status": "service_unavailable", "success": False,
                        "error": "AIPredictionService未注册",
                        "processed_by": node.node_id, "is_mock": False}
            ai_service = container.resolve(AIPredictionService)
            _current = task.task_data.get("current_config")
            if not isinstance(_current, dict):
                _current = {"pattern": pattern, "method": method}
            _hist = task.task_data.get("historical_data")
            if not isinstance(_hist, (list, tuple)):
                _hist = []
            optimization_result = ai_service.optimize_parameters({
                "current_config": _current,
                "historical_data": list(_hist),
                "pattern": pattern, "method": method,
            })
            if not optimization_result:
                return {"task_type": "optimization", "pattern": pattern,
                        "method": method, "status": "failed", "success": False,
                        "error": "optimization_result_empty",
                        "result": None,
                        "processed_by": node.node_id, "is_mock": False}
            if isinstance(optimization_result, dict):
                from core.bool_parsing import receipt_ok as _rok
                _markers = any(k in optimization_result for k in
                               ('success', 'ok', 'status', 'error', 'errors', 'degraded', 'partial'))
                if (_markers and not _rok(optimization_result)) or optimization_result.get('error'):
                    return {"task_type": "optimization", "pattern": pattern,
                            "method": method, "status": "failed", "success": False,
                            "error": str(optimization_result.get('error')
                                         or optimization_result.get('status')
                                         or 'optimization_failed'),
                            "result": optimization_result,
                            "processed_by": node.node_id, "is_mock": False}
            return {"task_type": "optimization", "pattern": pattern,
                    "method": method, "status": "completed", "success": True,
                    "result": optimization_result,
                    "processed_by": node.node_id, "is_mock": False}
        except Exception as e:
            logger.error(f"优化任务失败: {e}")
            return {"task_type": "optimization", "pattern": pattern,
                    "status": "failed", "success": False,
                    "error": str(e), "processed_by": node.node_id,
                    "is_mock": False}

    def _execute_data_import_task(self, task: DistributedTask, node: NodeInfo) -> Dict[str, Any]:
        """执行数据导入任务（分布式）"""
        # 真实实现：调用数据导入逻辑
        try:
            symbols = task.task_data.get("symbols", [])
            data_source = task.task_data.get("data_source", "tongdaxin")

            logger.info(f"节点 {node.node_id} 开始处理数据导入: {len(symbols)} 只股票")

            # 本地 fallback 无真实导入实现: 不假造 records_imported 报完成。
            return {
                "task_type": "data_import",
                "symbols_count": len(symbols),
                "data_source": data_source,
                "records_imported": 0,
                "processed_by": node.node_id,
                "status": "failed",
                "error": "data_import not implemented in local fallback",
                "is_mock": False
            }
        except Exception as e:
            logger.error(f"分布式数据导入失败: {e}")
            return {
                "task_type": "data_import",
                "status": "failed",
                "error": str(e),
                "processed_by": node.node_id
            }


class DistributedService:
    """分布式服务主类"""

    def __init__(self, discovery_port: int = 8888,
                 master_host: str = None, master_port: int = None,
                 master_api_key: str = None):
        """初始化分布式服务。主控注册/心跳 HTTP 端点默认绑回环,
        需 NODE_API_KEY (或 master_api_key) 才启用, 无 key 不开
        未鉴权注册口 (防伪节点注入)。"""
        self.discovery_port = discovery_port
        self.master_host = master_host or os.environ.get(
            'MASTER_BIND_HOST', '127.0.0.1')
        self.master_port = master_port or int(os.environ.get(
            'MASTER_PORT', discovery_port))
        self._master_api_key = master_api_key or os.environ.get(
            'NODE_API_KEY')
        self._registry_server = None
        self._last_probe_at = 0.0
        self.node_discovery = NodeDiscovery(discovery_port)

        # 初始化HTTP Bridge用于真正的分布式通信
        try:
            from .distributed_http_bridge import DistributedHTTPBridge
            self.http_bridge = DistributedHTTPBridge()
            logger.info("HTTP Bridge initialized for distributed communication")
        except Exception as e:
            logger.warning(f"HTTP Bridge initialization failed: {e}, using local execution")
            self.http_bridge = None

        # 初始化DistributedTaskScheduler，传入http_bridge
        self.task_scheduler = DistributedTaskScheduler(http_bridge=self.http_bridge)
        self.running = False

        # 连接节点发现和任务调度
        self.node_discovery.add_discovery_callback(
            lambda node: self.task_scheduler.add_node(node=node))

    def start_service(self):
        """启动分布式服务"""
        if self.running:
            return

        self.running = True
        self.node_discovery.start_discovery()
        self._start_registry_server()

        # 启动任务调度循环
        self.schedule_thread = threading.Thread(
            target=self._schedule_loop, daemon=True)
        self.schedule_thread.start()

        logger.info("分布式服务已启动")

    def stop_service(self) -> bool:
        """停止分布式服务; 返回是否真停(线程仍活不假报已停止)"""
        self.running = False
        self.node_discovery.stop_discovery()
        if self._registry_server is not None:
            self._registry_server.shutdown()
            self._registry_server.server_close()
            self._registry_server = None
        _exec_alive=False
        try:
            self.task_scheduler.executor.shutdown(wait=False, cancel_futures=True)
            _ethreads=list(getattr(self.task_scheduler.executor,'_threads',[]) or [])
            for _th in _ethreads: _th.join(timeout=2)
            _exec_alive=any(_th.is_alive() for _th in _ethreads)
        except Exception:
            _exec_alive=True
        _alive=False
        if hasattr(self, 'schedule_thread') and self.schedule_thread is not None:
            self.schedule_thread.join(timeout=5)
            _alive=self.schedule_thread.is_alive()
        _disc=getattr(self.node_discovery,'discovery_thread',None)
        if _disc is not None and _disc.is_alive():
            _alive=True
        if _alive or _exec_alive:
            logger.warning("分布式服务停止未完成: 线程/在跑任务仍存活")
            return False
        logger.info("分布式服务已停止")
        return True

    def _start_registry_server(self):
        if not self._master_api_key:
            logger.warning(
                "NODE_API_KEY 未配置, 主控注册/心跳端点不启用 "
                "(节点自动注册将失败, 可手动 add_node)")
            return
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        service = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, code, payload):
                body = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                import hmac as _hmac
                presented = self.headers.get('X-API-Key', '')
                if not _hmac.compare_digest(
                        presented, service._master_api_key):
                    return self._reply(401, {'error': 'unauthorized'})
                try:
                    length = int(self.headers.get('Content-Length', 0))
                    if length < 0 or length > 65536:
                        return self._reply(413, {'error': 'body too large'})
                    from core.strict_json import strict_json_loads as _sj214
                    payload = _sj214(
                        (self.rfile.read(length) or b'{}').decode('utf-8'))
                except Exception:
                    return self._reply(400, {'error': 'bad json'})
                if not isinstance(payload, dict):
                    return self._reply(400, {'error': 'payload must be object'})
                if self.path == '/api/v1/nodes/register':
                    try:
                        node = service.task_scheduler.register_node(
                            payload, api_key=presented)
                    except ValueError as e:
                        return self._reply(400, {'error': str(e)})
                    # 回执与节点端 _receipt_ok 对齐:身份+明确成功标记;
                    # 节点真实状态放 node_status(unknown/degraded 不冒充 active,
                    # 也不因不在成功词表被节点误判注册失败无限重试)
                    return self._reply(200, {
                        'node_id': node.node_id, 'status': 'registered',
                        'registered': True, 'node_status': node.status,
                        'metrics_known': _metrics_known(node)})
                if self.path == '/api/v1/nodes/heartbeat':
                    if service.task_scheduler.node_heartbeat(payload):
                        _nid = str(payload.get('node_id') or payload.get('id')
                                   or payload.get('nodeId') or '').strip()
                        _node = service.task_scheduler.nodes.get(_nid)
                        return self._reply(200, {
                            'node_id': _nid, 'status': 'ok', 'ok': True,
                            'node_status': getattr(_node, 'status', 'unknown')})
                    return self._reply(404, {'error': 'unknown node'})
                return self._reply(404, {'error': 'not found'})

        try:
            self._registry_server = ThreadingHTTPServer(
                (self.master_host, self.master_port), Handler)
        except OSError as e:
            logger.error(f"主控注册端点启动失败: {e}")
            self._registry_server = None
            return
        threading.Thread(
            target=self._registry_server.serve_forever,
            name='MasterRegistry', daemon=True).start()
        logger.info(
            f"主控注册/心跳端点已启动 {self.master_host}:{self.master_port}")

    def _schedule_loop(self):
        """任务调度循环"""
        while self.running:
            try:
                self.task_scheduler.schedule_tasks()
                if time.time() - self._last_probe_at >= 10:
                    self._last_probe_at = time.time()
                    self.task_scheduler.probe_known_nodes()
                time.sleep(1)  # 每秒调度一次
            except Exception as e:
                logger.error(f"任务调度错误: {e}")
                time.sleep(5)

    def submit_analysis_task(self, stock_code: str, analysis_type: str = "technical") -> str:
        if not stock_code: raise ValueError("stock_code required")
        task = DistributedTask(
            task_id=str(uuid.uuid4()),
            task_type="analysis",
            task_data={
                "stock_code": stock_code,
                "analysis_type": analysis_type
            },
            priority=5
        )
        return self.task_scheduler.submit_task(task)

    def submit_backtest_task(self, stock_code: str, strategy: str, period: str = "1y") -> str:
        if not stock_code or not strategy: raise ValueError("stock_code/strategy required")
        task = DistributedTask(
            task_id=str(uuid.uuid4()),
            task_type="backtest",
            task_data={
                "stock_code": stock_code,
                "strategy": strategy,
                "period": period
            },
            priority=3
        )
        return self.task_scheduler.submit_task(task)

    def submit_optimization_task(self, pattern: str, method: str = "genetic") -> str:
        """提交优化任务"""
        task = DistributedTask(
            task_id=str(uuid.uuid4()),
            task_type="optimization",
            task_data={
                "pattern": pattern,
                "method": method
            },
            priority=1  # 高优先级
        )
        return self.task_scheduler.submit_task(task)

    def add_node(self, node_id: str = None, host: str = None, port: int = None,
                 node_type: str = "worker", node: NodeInfo = None,
                 api_key: str = None) -> bool:
        """
        添加节点（委托给DistributedTaskScheduler）
        """
        return self.task_scheduler.add_node(
            node_id, host, port, node_type, node, api_key=api_key)

    def remove_node(self, node_id: str) -> bool:
        """移除节点（委托给DistributedTaskScheduler）"""
        return self.task_scheduler.remove_node(node_id)

    def get_all_nodes_status(self) -> List[Dict[str, Any]]:
        """获取所有节点状态（委托给DistributedTaskScheduler）"""
        return self.task_scheduler.get_all_nodes_status()

    def test_node_connection(self, node_id: str) -> Optional[Dict[str, Any]]:
        """测试节点连接（委托给DistributedTaskScheduler）"""
        return self.task_scheduler.test_node_connection(node_id)

    def get_task_status(self, task_id: str) -> Optional[DistributedTask]:
        """获取任务状态"""
        # 检查运行中的任务
        if task_id in self.task_scheduler.running_tasks:
            return __import__("copy").deepcopy(self.task_scheduler.running_tasks[task_id])

        # 检查已完成的任务
        for task in self.task_scheduler.completed_tasks:
            if task.task_id == task_id:
                return __import__("copy").deepcopy(task)

        # 检查待处理的任务
        for task in self.task_scheduler.task_queue:
            if task.task_id == task_id:
                return __import__("copy").deepcopy(task)

        return None

    def get_task_stats(self) -> Dict[str, Any]:
        """获取任务统计信息（与UI监控对话框兼容）"""
        running_tasks = []
        for task_id, task in self.task_scheduler.running_tasks.items():
            task_dict = task.to_dict()
            task_dict['task_id'] = task_id
            running_tasks.append(task_dict)

        completed_tasks = []
        for task in self.task_scheduler.completed_tasks:
            task_dict = task.to_dict()
            task_dict['task_id'] = task.task_id
            completed_tasks.append(task_dict)

        return {
            'running_tasks': running_tasks,
            'completed_tasks': completed_tasks,
            'total_running': len(running_tasks),
            'total_completed': len(completed_tasks),
            'pending_count': len(self.task_scheduler.task_queue)
        }

    def get_queue_status(self) -> Dict[str, Any]:
        """获取任务队列状态（与UI监控对话框兼容）"""
        queue_tasks = []
        for task in self.task_scheduler.task_queue:
            task_dict = {
                'task_id': task.task_id,
                'task_name': getattr(task, 'task_name', task.task_type),
                'task_type': task.task_type,
                'priority': task.priority,
                'status': task.status,
                'created_time': task.created_time.isoformat() if task.created_time else None,
                'wait_time': (datetime.now() - task.created_time).total_seconds() if task.created_time else 0
            }
            queue_tasks.append(task_dict)

        return {
            'queue_tasks': queue_tasks,
            'queue_count': len(queue_tasks),
            'waiting_count': len(queue_tasks),
            'queued_tasks': queue_tasks
        }

    def clear_task_queue(self) -> bool:
        """清空任务队列（与UI监控对话框兼容）"""
        try:
            with self.task_scheduler._lock:
                count = len(self.task_scheduler.task_queue)
                for t in self.task_scheduler.task_queue:
                    t.status = 'cancelled'
                self.task_scheduler.task_queue.clear()
            logger.info(f"任务队列已清空，移除了 {count} 个任务")
            return True
        except Exception as e:
            logger.error(f"清空任务队列失败: {e}")
            return False

    def find_task_by_partial_id(self, partial_id: str) -> Optional[DistributedTask]:
        """部分ID查找: 空/歧义拒绝选错任务, 返快照非活对象 (迭代112)"""
        if not isinstance(partial_id,str) or not partial_id.strip() or partial_id.endswith('...'):
            return None
        _matches=[]
        for task_id, task in self.task_scheduler.running_tasks.items():
            if task_id.startswith(partial_id): _matches.append(task)
        for task in self.task_scheduler.completed_tasks:
            if task.task_id.startswith(partial_id): _matches.append(task)
        for task in self.task_scheduler.task_queue:
            if task.task_id.startswith(partial_id): _matches.append(task)
        _uniq={t.task_id:t for t in _matches}
        if len(_uniq)!=1:
            return None
        import copy as _c; return _c.deepcopy(next(iter(_uniq.values())))

    def cancel_task(self, task_id: str) -> bool:
        """取消任务（支持部分ID匹配）"""
        try:
            # 如果任务ID不完整，尝试查找完整ID
            full_task_id = task_id
            if len(task_id) < 36:
                found_task = self.find_task_by_partial_id(task_id)
                if found_task:
                    full_task_id = found_task.task_id
                else:
                    logger.warning(f"未找到任务 {task_id}")
                    return False

            with self.task_scheduler._lock:
                if full_task_id in self.task_scheduler.running_tasks:
                    # 运行中不能假装已停: 标记取消请求, 执行线程
                    # 完成时丢弃结果落 cancelled (远程任务可能已
                    # 在节点执行, 本地不重跑)
                    task = self.task_scheduler.running_tasks[full_task_id]
                    task.cancel_requested = True
                    task.status = 'cancelling'
                    _bridge = getattr(self.task_scheduler, 'http_bridge', None)
                    if _bridge is not None and hasattr(_bridge, 'cancel_task'):
                        def _remote_cancel(_tid=full_task_id, _node=task.assigned_node):
                            try:
                                import asyncio as _aio
                                _receipt = _aio.run(_bridge.cancel_task(_tid, _node))
                                logger.info(f"远程取消回执 {_tid}: {_receipt}")
                                if not _receipt.get('cancelled'):
                                    task.error_message = f"remote cancel unconfirmed: {_receipt}"
                            except Exception as _e:
                                task.error_message = f"remote cancel unconfirmed: {type(_e).__name__}"
                        threading.Thread(target=_remote_cancel, daemon=True).start()
                    logger.info(f"任务 {full_task_id} 已请求取消 (运行中,远程回执待确认)")
                    return True
                for i, task in enumerate(self.task_scheduler.task_queue):
                    if task.task_id == full_task_id:
                        task = self.task_scheduler.task_queue.pop(i)
                        task.status = 'cancelled'
                        task.end_time = datetime.now()
                        self.task_scheduler.completed_tasks.append(task); del self.task_scheduler.completed_tasks[:-500]
                        logger.info(f"任务 {full_task_id} 已从队列取消")
                        return True

            logger.warning(f"任务 {full_task_id} 未找到")
            return False

        except Exception as e:
            logger.error(f"取消任务失败: {e}")
            return False

    def retry_task(self, task_id: str) -> str:
        """重试任务（支持部分ID匹配）"""
        try:
            # 如果任务ID不完整，尝试查找完整ID
            full_task_id = task_id
            if len(task_id) < 36:
                found_task = self.find_task_by_partial_id(task_id)
                if found_task:
                    original_task = found_task
                else:
                    logger.warning(f"未找到任务 {task_id}")
                    return ""
            else:
                # 找到原始任务
                original_task = None
                for task in self.task_scheduler.completed_tasks:
                    if task.task_id == task_id:
                        original_task = task
                        break

                if original_task is None:
                    logger.warning(f"未找到任务 {task_id}")
                    return ""

            if original_task.status not in ('completed','failed','cancelled'):
                logger.warning(f"任务 {task_id} 非终态({original_task.status}), 禁止重试防双跑")
                return ""
            if getattr(original_task,'result_unknown',False):
                logger.warning(f"任务 {task_id} 结果未知, 禁止自动重试")
                return ""
            # 创建新任务（复制原始任务数据）
            new_task = DistributedTask(
                task_id=str(uuid.uuid4()),
                task_type=original_task.task_type,
                task_data=__import__("copy").deepcopy(original_task.task_data),
                priority=original_task.priority
            )
            new_task.task_name = getattr(original_task, 'task_name', original_task.task_type) + " (重试)"

            # 提交新任务
            new_task_id = self.task_scheduler.submit_task(new_task)
            logger.info(f"任务 {task_id} 已重新提交，新任务ID: {new_task_id}")
            return new_task_id

        except Exception as e:
            logger.error(f"重试任务失败: {e}")
            return ""

    def submit_task(self, task: DistributedTask) -> str:
        """提交任务（通用方法，与UI监控对话框兼容）; 未运行拒绝不假接收"""
        if not self.running:
            raise RuntimeError("分布式服务未运行, 拒绝提交")
        return self.task_scheduler.submit_task(task)

    def get_nodes_info(self) -> List[NodeInfo]:
        """获取所有节点信息"""
        self.task_scheduler._expire_stale_nodes()
        import copy as _c
        return _c.deepcopy(list(self.task_scheduler.nodes.values()))

    def get_service_status(self) -> Dict[str, Any]:
        """获取服务状态"""
        self.task_scheduler._expire_stale_nodes()
        return {
            "running": self.running,
            "discovery_port": self.discovery_port,
            "total_nodes": len(self.task_scheduler.nodes),
            "active_nodes": len([n for n in self.task_scheduler.nodes.values() if n.status == "active"]),
            "pending_tasks": len(self.task_scheduler.task_queue),
            "running_tasks": len(self.task_scheduler.running_tasks),
            "completed_tasks": len(self.task_scheduler.completed_tasks)
        }

    def get_load_balanced_node(self, task_requirements: Optional[Dict[str, Any]] = None) -> Optional[NodeInfo]:
        """
        获取负载均衡的节点

        Args:
            task_requirements: 任务需求，包含：
                - cpu_required: 所需CPU核心数
                - memory_required: 所需内存（GB）
                - gpu_required: 是否需要GPU
                - capabilities: 所需能力列表

        Returns:
            最适合的节点信息，如果没有可用节点则返回None
        """
        try:
            self.task_scheduler._expire_stale_nodes()
            # 未知指标/饱和节点不参与负载均衡(None 排序崩溃/冒充空闲)
            active_nodes = [n for n in self.task_scheduler.nodes.values()
                            if _node_schedulable(n)]

            if not active_nodes:
                logger.warning("没有可用的活跃节点")
                return None

            import copy as _cp_lb
            # 如果没有特殊要求，使用简单的负载均衡
            if not task_requirements:
                return _cp_lb.deepcopy(self._simple_load_balance(active_nodes))

            # 根据任务需求过滤节点
            suitable_nodes = self._filter_nodes_by_requirements(active_nodes, task_requirements)

            if not suitable_nodes:
                logger.warning("没有满足要求的节点")
                return None

            # 在合适的节点中进行负载均衡(返回副本不给活对象)
            return _cp_lb.deepcopy(
                self._advanced_load_balance(suitable_nodes, task_requirements))

        except Exception as e:
            logger.error(f"负载均衡选择节点失败: {e}")
            return None

    def _simple_load_balance(self, nodes: List[NodeInfo]) -> NodeInfo:
        """简单的负载均衡（基于任务数量）"""
        return min(nodes, key=lambda n: n.task_count)

    def _filter_nodes_by_requirements(self, nodes: List[NodeInfo], requirements: Dict[str, Any]) -> List[NodeInfo]:
        """根据任务需求过滤节点"""
        suitable_nodes = []

        logger.debug(f"过滤节点，要求: {requirements}")

        import math as _m
        from core.bool_parsing import strict_bool as _sb
        _caps_req=requirements.get('capabilities',[])
        if _caps_req is not None and not isinstance(_caps_req,(list,tuple,set)):
            return []
        # 要求本身先整批校验:垃圾要求不逐节点误判
        cpu_required = requirements.get('cpu_required', 1)
        memory_required = requirements.get('memory_required', 1.0)
        for _req in (cpu_required, memory_required):
            if isinstance(_req, bool) or not isinstance(_req, (int, float)) \
                    or not _m.isfinite(_req) or _req < 0:
                return []
        from core.bool_parsing import is_valid_bool_value as _ivb_gpu
        if 'gpu_required' in requirements \
                and not _ivb_gpu(requirements.get('gpu_required')):
            return []
        gpu_required = _sb(requirements.get('gpu_required', False), default=False)
        for node in nodes:
            # 硬性要求>0时资源未知(0/None/垃圾)fail-closed,不选中零资源节点
            _cc = getattr(node, 'cpu_count', None)
            if cpu_required > 0 and (isinstance(_cc, bool)
                                     or not isinstance(_cc, int)
                                     or _cc < cpu_required):
                logger.debug(f"节点 {node.node_id} CPU未知/不足: {_cc!r} < {cpu_required}")
                continue
            _mt, _mu = getattr(node, 'memory_total', None), getattr(node, 'memory_usage', None)
            _mem_known = (isinstance(_mt, (int, float)) and not isinstance(_mt, bool)
                          and _m.isfinite(_mt) and _mt > 0
                          and isinstance(_mu, (int, float))
                          and not isinstance(_mu, bool) and _m.isfinite(_mu)
                          and 0 <= _mu <= 100)
            available_memory = (_mt * (1 - _mu / 100) / (1024 ** 3)
                                if _mem_known else None)
            if memory_required > 0 and (available_memory is None
                                        or available_memory < memory_required):
                logger.debug(f"节点 {node.node_id} 内存未知/不足: {available_memory!r} < {memory_required}GB")
                continue
            if gpu_required:
                _gpu = getattr(node, 'gpu_count', None)
                if isinstance(_gpu, bool) or not isinstance(_gpu, int) or _gpu < 1:
                    logger.debug(f"节点 {node.node_id} GPU未知/不足: {_gpu!r}")
                    continue

            # 检查能力需求 (使用灵活匹配)
            required_capabilities = requirements.get('capabilities', [])
            if required_capabilities:
                node_capabilities = node.capabilities or []
                # 必需能力须全部具备,任一匹配会把导入任务派给无导入能力节点
                has_capability = all(cap in node_capabilities for cap in required_capabilities)
                if not has_capability:
                    logger.debug(f"节点 {node.node_id} 缺少能力: 需要{required_capabilities}, 有{node_capabilities}")
                    continue

            suitable_nodes.append(node)
            logger.debug(f"节点 {node.node_id} 符合要求")

        return suitable_nodes

    def _advanced_load_balance(self, nodes: List[NodeInfo], requirements: Dict[str, Any]) -> NodeInfo:
        """高级负载均衡（综合评分）"""
        best_node = None
        best_score = float('inf')

        for node in nodes:
            score = self._calculate_node_score(node, requirements)
            if score < best_score:
                best_score = score
                best_node = node

        return best_node

    def _calculate_node_score(self, node: NodeInfo, requirements: Dict[str, Any]) -> float:
        """计算节点评分（分数越低越好）"""
        import math as _m
        if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not _m.isfinite(v) or v<0 for v in (node.task_count,node.cpu_usage,node.memory_usage)):
            return float('inf')
        if isinstance(node.cpu_count, bool) or not isinstance(node.cpu_count, int) or node.cpu_count < 1:
            return float('inf')  # CPU总量未知不以 max(...,1) 冒充1核
        score = 0.0

        # 任务负载评分（30%权重）
        task_load_score = node.task_count / max(node.cpu_count, 1)
        score += task_load_score * 0.3

        # CPU使用率评分（25%权重）
        cpu_score = node.cpu_usage / 100.0
        score += cpu_score * 0.25

        # 内存使用率评分（25%权重）
        memory_score = node.memory_usage / 100.0
        score += memory_score * 0.25

        # 网络延迟评分（20%权重）
        # 这里简化处理，实际应该测量网络延迟
        network_score = 0.1  # 假设网络延迟较低
        score += network_score * 0.2

        return score

    def submit_data_import_task(self, import_config: Dict[str, Any]) -> str:
        """
        提交数据导入任务（支持负载均衡）

        Args:
            import_config: 导入配置，包含：
                - data_sources: 数据源列表
                - batch_size: 批次大小
                - parallel_workers: 并行工作数
                - use_gpu: 是否使用GPU

        Returns:
            任务ID
        """
        # 根据导入配置确定任务需求
        task_requirements = {
            'cpu_required': import_config.get('parallel_workers', 2),
            'memory_required': import_config.get('batch_size', 1000) / 1000.0,  # 估算内存需求
            'gpu_required': import_config.get('use_gpu', False),
            'capabilities': ['data_import', 'analysis']
        }

        # 选择最佳节点
        target_node = self.get_load_balanced_node(task_requirements)

        task = DistributedTask(
            task_id=str(uuid.uuid4()),
            task_type="data_import",
            task_data=import_config,
            priority=3  # 中等优先级
        )

        # 如果有指定节点，设置任务分配
        if target_node:
            task.assigned_node = target_node.node_id
            logger.info(f"数据导入任务 {task.task_id} 分配到节点 {target_node.node_id}")

        return self.task_scheduler.submit_task(task)

    def get_cluster_performance_metrics(self) -> Dict[str, Any]:
        """获取集群性能指标"""
        try:
            self.task_scheduler._expire_stale_nodes()
            active_nodes = [n for n in self.task_scheduler.nodes.values() if n.status == "active"]

            if not active_nodes:
                return {
                    'total_nodes': 0,
                    'active_nodes': 0,
                    'cluster_cpu_usage': 0.0,
                    'cluster_memory_usage': 0.0,
                    'total_tasks': 0,
                    'load_distribution': {}
                }

            # 计算集群指标:未知指标不进均值(None 崩溃/冒充 0),计数披露
            _known = [n for n in active_nodes if _metrics_known(n)]
            total_cpu_usage = (sum(n.cpu_usage for n in _known) / len(_known)
                               if _known else None)
            total_memory_usage = (sum(n.memory_usage for n in _known) / len(_known)
                                  if _known else None)
            total_tasks = sum(n.task_count for n in _known) if _known else None

            # 负载分布
            load_distribution = {}
            for node in active_nodes:
                load_distribution[node.node_id] = {
                    'cpu_usage': node.cpu_usage,
                    'memory_usage': node.memory_usage,
                    'task_count': node.task_count,
                    'load_score': self._calculate_node_score(node, {})
                }

            return {
                'total_nodes': len(self.task_scheduler.nodes),
                'active_nodes': len(active_nodes),
                'cluster_cpu_usage': total_cpu_usage,
                'cluster_memory_usage': total_memory_usage,
                'total_tasks': total_tasks,
                'metrics_known_nodes': len(_known),
                'metrics_unknown_nodes': len(active_nodes) - len(_known),
                'degraded': len(_known) < len(active_nodes),
                'load_distribution': load_distribution,
                'timestamp': datetime.now().isoformat()
            }

        except Exception as e:
            logger.error(f"获取集群性能指标失败: {e}")
            return {'error': str(e), 'degraded': True}

    def get_capabilities_summary(self) -> Dict[str, Any]:
        """
        获取所有节点能力的汇总信息

        Returns:
            能力汇总字典，包含：
            - total_nodes: 总节点数
            - capabilities_distribution: 每种能力被多少节点支持
            - nodes_by_capability: 按能力分组的节点列表
        """
        try:
            self.task_scheduler._expire_stale_nodes()
            nodes = list(self.task_scheduler.nodes.values())

            if not nodes:
                return {
                    'total_nodes': 0,
                    'capabilities_distribution': {},
                    'nodes_by_capability': {}
                }

            # 统计每种能力的节点分布
            capabilities_distribution = {}
            nodes_by_capability = {}

            for node in nodes:
                node_capabilities = node.capabilities or []
                for cap in node_capabilities:
                    # 统计每种能力的节点数
                    capabilities_distribution[cap] = capabilities_distribution.get(cap, 0) + 1

                    # 按能力分组节点
                    if cap not in nodes_by_capability:
                        nodes_by_capability[cap] = []
                    nodes_by_capability[cap].append({
                        'node_id': node.node_id,
                        'host': node.ip_address,
                        'port': node.port,
                        'status': node.status,
                        'load': node.task_count
                    })

            return {
                'total_nodes': len(nodes),
                'capabilities_distribution': capabilities_distribution,
                'nodes_by_capability': nodes_by_capability,
                'timestamp': datetime.now().isoformat()
            }

        except Exception as e:
            logger.error(f"获取能力汇总失败: {e}")
            return {'error': str(e), 'degraded': True}

    def recommend_node_for_task(self, task_type: str, task_data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        为指定任务类型推荐最合适的节点

        Args:
            task_type: 任务类型 (如 'backtest', 'analysis', 'optimization'等)
            task_data: 可选的任务数据，用于更精确的推荐

        Returns:
            推荐结果字典，包含：
            - recommended_node: 推荐的节点信息（如果有）
            - suitable_nodes: 所有合适的节点列表
            - reason: 推荐理由
        """
        try:
            # 任务类型到能力的映射（复用调度器中的映射）
            task_capability_mapping = {
                'backtest': ['backtest', 'analysis', 'data_process'],
                'optimization': ['optimization', 'genetic_algorithm', 'analysis'],
                'analysis': ['analysis', 'indicator_calc', 'data_process'],
                'data_import': ['data_import', 'data_fetch', 'stock_data'],
                'indicator_calc': ['indicator_calc', 'analysis', 'data_process'],
                'machine_learning': ['machine_learning', 'model_training', 'deep_learning'],
                'deep_learning': ['deep_learning', 'neural_network', 'machine_learning'],
            }

            # 获取活跃节点
            self.task_scheduler._expire_stale_nodes()
            active_nodes = [n for n in self.task_scheduler.nodes.values()
                            if _node_schedulable(n)]

            if not active_nodes:
                return {
                    'recommended_node': None,
                    'suitable_nodes': [],
                    'reason': '没有活跃的节点可用'
                }

            # 找到支持该任务类型的节点
            suitable_nodes = []
            required_capabilities = task_capability_mapping.get(task_type, [task_type])

            for node in active_nodes:
                node_capabilities = node.capabilities or []
                # 检查是否支持任一所需能力
                if any(cap in node_capabilities for cap in required_capabilities):
                    # 计算节点综合评分
                    score = self._calculate_node_score(node, {})
                    suitable_nodes.append({
                        'node_id': node.node_id,
                        'host': node.ip_address,
                        'port': node.port,
                        'status': node.status,
                        'cpu_usage': node.cpu_usage,
                        'memory_usage': node.memory_usage,
                        'task_count': node.task_count,
                        'capabilities': node_capabilities,
                        'score': score
                    })

            if not suitable_nodes:
                return {
                    'recommended_node': None,
                    'suitable_nodes': [],
                    'reason': f'没有支持 {task_type} 类型任务的节点'
                }

            # 按评分排序（分数低的更优）
            suitable_nodes.sort(key=lambda n: n['score'])
            recommended = suitable_nodes[0]

            # 生成推荐理由
            reason_parts = [
                f"节点 {recommended['node_id']} 最适合执行此任务",
                f"CPU使用率: {recommended['cpu_usage']:.1f}%",
                f"内存使用率: {recommended['memory_usage']:.1f}%",
                f"当前任务数: {recommended['task_count']}"
            ]

            # 检查精确匹配
            if task_type in recommended['capabilities']:
                reason_parts.append(f"直接支持 {task_type} 能力")
            else:
                matched_caps = [cap for cap in required_capabilities
                                if cap in recommended['capabilities']]
                reason_parts.append(f"支持相关能力: {', '.join(matched_caps)}")

            return {
                'recommended_node': recommended,
                'suitable_nodes': suitable_nodes,
                'reason': ' | '.join(reason_parts),
                'timestamp': datetime.now().isoformat()
            }

        except Exception as e:
            logger.error(f"推荐节点失败: {e}")
            return {
                'recommended_node': None,
                'suitable_nodes': [],
                'reason': f'推荐失败: {str(e)}'
            }

    def _execute_task_locally(self, task: DistributedTask):
        """
        本地执行任务（Fallback机制）

        当没有可用远程节点时，在本地执行任务
        """
        try:
            logger.info(f"⚠️  Fallback: 本地执行任务 {task.task_id} (类型: {task.task_type})")

            # 从队列中移除
            if task in self.task_scheduler.task_queue:
                self.task_scheduler.task_queue.remove(task)

            # 标记为本地执行
            task.status = "running_locally"
            task.assigned_node = "local"
            task.start_time = datetime.now()
            self.task_scheduler.running_tasks[task.task_id] = task

            # 创建虚拟本地节点
            local_node = NodeInfo(
                node_id="local",
                ip_address="localhost",
                port=0,
                status="active",
                node_type="local",
                last_heartbeat=datetime.now()
            )

            # 提交到线程池执行（使用相同的执行逻辑）
            future = self.task_scheduler.executor.submit(
                self.task_scheduler._execute_task_on_node, task, local_node)

            logger.info(f"任务 {task.task_id} 已提交本地执行")

        except Exception as e:
            logger.error(f"本地执行任务失败: {e}")
            task.status = "failed"
            task.error_message = f"本地执行失败: {str(e)}"
            task.end_time = datetime.now()

            if task.task_id in self.task_scheduler.running_tasks:
                del self.task_scheduler.running_tasks[task.task_id]
            self.task_scheduler.completed_tasks.append(task); del self.task_scheduler.completed_tasks[:-500]
