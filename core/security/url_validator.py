"""
URL 安全校验器 (R240-P0, 2026-08-02)

CWE-918 SSRF 5 重防御 (R236-C 假修复重建):
1. scheme 白名单: 仅 http/https
2. 禁止 URL 内嵌凭据 (userinfo)
3. host 为 IP 字面量 → 内网/回环/链路本地/保留/组播/全零/CGNAT 黑名单
4. host 为域名 → DNS 解析后解析 IP 二次校验 (fail-closed, 防 DNS 重绑定)
5. 敏感端口拒绝 (数据库/消息队列/管理端口)

接入点 (审计确认的 6+ 出站 sink):
- plugins/plugin_market.py:323 download_url (远端可控 → 真实 SSRF 路径)
- core/services/external_alert_channels_service.py:299/390 webhook_url
- core/services/distributed_service.py:397/473 节点健康检查
- core/services/distributed_http_bridge.py:447 节点健康检查
- core/services/tdx_server_discovery.py:131 行情服务器探测

设计: 返回 (ok, reason) 二元组, 业务层用 assert_safe_url 抛 SSRFBlockedError.
DNS 解析失败默认 fail-closed (返回不安全) — SSRF 防御宁可误杀不可漏网.
"""
import ipaddress
import re
import socket
from typing import Dict, Optional, Tuple
from urllib.parse import urljoin, urlparse

from loguru import logger

# scheme 白名单
_ALLOWED_SCHEMES = ("http", "https")

# 敏感端口 (数据库/消息队列/管理/内部服务)
_BLOCKED_PORTS = frozenset({
    21, 22, 23, 25, 110, 135, 139, 143, 445, 873,
    1433, 1521, 3306, 3389, 5432, 5900, 6379,
    11211, 27017, 5000, 7000, 8000, 8080, 9000,
})

# 私有/保留网段黑名单 (IPv4)
_PRIVATE_NETWORKS_IPV4 = tuple(
    ipaddress.ip_network(net) for net in (
        "0.0.0.0/8",          # 全零
        "10.0.0.0/8",         # 私有 A
        "100.64.0.0/10",      # CGNAT
        "127.0.0.0/8",        # 回环
        "169.254.0.0/16",     # 链路本地 (云元数据)
        "172.16.0.0/12",      # 私有 B
        "192.0.0.0/24",       # IETF 协议分配
        "192.168.0.0/16",     # 私有 C
        "198.18.0.0/15",      # 基准测试
        "224.0.0.0/4",        # 组播
        "240.0.0.0/4",        # 保留
        "255.255.255.255/32", # 广播
    )
)

# 本地保留主机名 (DNS 不可依赖时也要拦截)
_LOCAL_HOSTNAMES = frozenset({
    "localhost", "localhost.localdomain", "localhost6",
    "ip6-localhost", "ip6-loopback", "broadcasthost",
})


class SSRFBlockedError(Exception):
    """URL 被 SSRF 防御拦截"""


def _is_blocked_ip(ip: ipaddress._BaseAddress, mode: str = "strict") -> bool:
    """IP 是否命中黑名单 (内网/回环/链路本地/保留/组播)

    mode:
      - strict: 全部拦截 (含 RFC1918 私有段) — 不可信外部输入默认
      - lan_ok: 允许 RFC1918 私有段 (分布式集群节点常部署于内网),
                仍拦截回环/链路本地/组播/保留/未指定
    """
    if ip.is_loopback or ip.is_link_local or ip.is_multicast:
        return True
    if ip.is_reserved or ip.is_unspecified:
        return True
    # fec0::/10 站点本地 (已废弃): is_private/is_reserved 均为 False 曾放行
    if isinstance(ip, ipaddress.IPv6Address) and ip in ipaddress.ip_network("fec0::/10"):
        return True
    if mode == "lan_ok":
        return False
    if ip.is_private:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in net for net in _PRIVATE_NETWORKS_IPV4)
    return False


_SENSITIVE_HEADERS = frozenset({
    "authorization", "proxy-authorization", "x-api-key", "api-key",
    "cookie", "x-auth-token",
})


def _parse_inet_aton_part(part: str) -> Optional[int]:
    """inet_aton 单段解析: 0x=十六进制, 前导 0=八进制, 其余十进制。"""
    if not part:
        return None
    try:
        if part.lower().startswith("0x"):
            if not re.fullmatch(r"0[xX][0-9a-fA-F]+", part):
                return None
            return int(part, 16)
        if len(part) > 1 and part.startswith("0"):
            if not re.fullmatch(r"0[0-7]+", part):
                return None
            return int(part, 8)
        if not part.isdigit():
            return None
        return int(part, 10)
    except ValueError:
        return None


def parse_ip_literal(host: str):
    """解析 IP 字面量, 含 inet_aton 非标准编码 (批次4 SSRF 绕过修复)。

    2130706433 / 0x7f000001 / 0177.0.0.1 / 127.1 等此前被当域名,
    dns_resolve=False 时直接放行且带 key 出站。返回 IPv4/IPv6Address
    或 None (非 IP 字面量)。IPv4-mapped IPv6 归一为 IPv4 再判黑名单。
    """
    if not host:
        return None
    host = host.strip().rstrip(".")
    if "%" in host:  # zone id 不接受
        return None
    try:
        ip = ipaddress.ip_address(host)
        mapped = getattr(ip, "ipv4_mapped", None)
        return mapped if mapped is not None else ip
    except ValueError:
        pass
    if ":" in host:
        return None
    parts = host.split(".")
    if not (1 <= len(parts) <= 4):
        return None
    values = []
    for part in parts:
        value = _parse_inet_aton_part(part)
        if value is None:
            return None
        values.append(value)
    # inet_aton 语义: 前 n-1 段各占 1 字节, 末段占剩余字节
    for value in values[:-1]:
        if value > 255:
            return None
    last_bits = 8 * (5 - len(values))
    if values[-1] >= (1 << last_bits):
        return None
    addr = values[-1]
    for i, value in enumerate(values[:-1]):
        addr |= value << (8 * (3 - i))
    return ipaddress.IPv4Address(addr)


def strip_sensitive_headers(headers: Optional[Dict[str, str]]) -> Dict[str, str]:
    """跨主机重定向时剥离凭据头 (Authorization/X-API-Key/Cookie 等)。"""
    return {k: v for k, v in (headers or {}).items()
            if k.lower() not in _SENSITIVE_HEADERS}


def validate_redirect(from_url: str, location: str,
                      headers: Optional[Dict[str, str]] = None, *,
                      dns_resolve: bool = True,
                      mode: str = "strict") -> Tuple[bool, str, str, Dict[str, str]]:
    """重定向目标复检 (批次4): 每跳重新 validate_url, 跨主机剥 key。

    返回 (ok, reason, absolute_url, filtered_headers)。
    """
    target = urljoin(from_url, location or "")
    ok, reason = validate_url(target, dns_resolve=dns_resolve, mode=mode)
    if not ok:
        return False, reason, target, {}
    from_host = (urlparse(from_url).hostname or "").lower().rstrip(".")
    to_host = (urlparse(target).hostname or "").lower().rstrip(".")
    filtered = (dict(headers or {}) if from_host == to_host
                else strip_sensitive_headers(headers))
    return True, "", target, filtered


def validate_url(url: str, *, dns_resolve: bool = True, mode: str = "strict") -> Tuple[bool, str]:
    """
    校验 URL 是否安全 (SSRF 5 重防御)

    Args:
        url: 待校验 URL
        dns_resolve: 域名是否执行 DNS 解析校验 (默认 True, fail-closed)
        mode: "strict" (默认, 全黑名单) 或 "lan_ok" (允许内网, 用于分布式集群)

    Returns:
        (True, "") 或 (False, reason)
    """
    if not url or not isinstance(url, str):
        return False, "URL 为空或类型非法"

    try:
        parsed = urlparse(url.strip())
    except Exception as e:
        return False, f"URL 解析失败: {e}"

    # 1. scheme 白名单
    if parsed.scheme.lower() not in _ALLOWED_SCHEMES:
        return False, f"scheme 非法: {parsed.scheme!r} (仅允许 http/https)"

    # 2. 禁止内嵌凭据
    if parsed.username or parsed.password:
        return False, "URL 禁止内嵌凭据 (userinfo)"

    host = parsed.hostname
    if not host:
        return False, "URL 缺少 host"
    host = host.rstrip(".")  # localhost. / 127.0.0.1. 尾点绕过
    if not host or "%" in host:
        return False, "URL host 非法 (zone id 不接受)"

    # 本地保留主机名黑名单 (不依赖 DNS)
    if host.lower() in _LOCAL_HOSTNAMES or host.lower().endswith(".local"):
        return False, f"主机名 {host} 为本地保留主机名"

    # 5. 敏感端口拒绝 (仅在显式端口时); 非法端口 parsed.port 抛ValueError
    try:
        _port = parsed.port
    except ValueError:
        return False, "URL 端口非法"
    if _port is not None and _port in _BLOCKED_PORTS:
        return False, f"端口 {_port} 为敏感端口, 已拒绝"

    # 3/4. host 解析校验 (批次4: inet_aton 非标准编码一律识别;
    # 非规范写法直接拒绝, 不给解析器差异留绕过面)
    ip = parse_ip_literal(host)
    if ip is not None:
        if ":" not in host and host != str(ip):
            return False, f"非标准 IP 编码已拒绝: {host} (={ip})"
        if _is_blocked_ip(ip, mode=mode):
            return False, f"目标 IP {host} 为内网/保留地址"
        return True, ""
    # 看起来像 IP 尝试 (纯数字/十六进制段) 但解析失败 → 拒绝而非当域名
    if re.fullmatch(r"[0-9a-fA-FxX.]+", host) and any(c.isdigit() for c in host):
        return False, f"疑似 IP 编码但非法: {host}"
    if not dns_resolve:
        return True, ""
    return _check_dns(host, mode=mode)


def _check_dns(host: str, mode: str = "strict") -> Tuple[bool, str]:
    """域名 DNS 解析后二次校验 (fail-closed)"""
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        # 解析失败 → fail-closed (SSRF 防御宁可误杀)
        return False, f"域名 {host} DNS 解析失败 (fail-closed)"

    if not infos:
        return False, f"域名 {host} 无解析结果 (fail-closed)"

    for info in infos:
        addr = info[4][0]
        ip = parse_ip_literal(str(addr))
        if ip is None:
            continue
        if _is_blocked_ip(ip, mode=mode):
            return False, f"域名 {host} 解析到内网/保留地址 {addr} (可能 DNS 重绑定)"

    return True, ""


def assert_safe_url(url: str, *, dns_resolve: bool = True, mode: str = "strict") -> str:
    """
    校验 URL, 不安全抛 SSRFBlockedError, 安全返回原 URL (供 sink 接入)
    """
    ok, reason = validate_url(url, dns_resolve=dns_resolve, mode=mode)
    if not ok:
        logger.warning(f"[SSRF] 拦截不安全 URL: {reason}")  # 不记完整URL防凭据进日志
        raise SSRFBlockedError(reason)
    return url


class _PinnedResponse:
    """http.client 响应兼容层 (status/getcode/read/headers/上下文)。"""

    def __init__(self, resp, conn):
        self._resp, self._conn = resp, conn
        self.status = resp.status
        self.headers = resp.headers

    def getcode(self):
        return self.status

    def read(self, *a, **k):
        return self._resp.read(*a, **k)

    def close(self):
        try:
            self._resp.close()
        finally:
            self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def safe_urlopen(req, timeout=10, mode="lan_ok", _resolver=None, _connector=None):
    """校验并钉 IP 打开 URL (台账 S5: 防 DNS TOCTOU 重绑定)。

    一次解析、全量校验、只连已校验 IP; TLS SNI/证书与 Host 头仍用
    原主机名; 重定向不跟随 (3xx 抛 HTTPError, 与旧 _NoRedirect 语义
    一致)。明确不走环境代理 (http_proxy 等): 钉 IP 直连与代理语义
    冲突, 静默 honor 环境变量会绕过校验; 需代理时另行显式设计。
    webhook 用户配置允许 RFC1918 内网 (lan_ok), 拦回环/链路本地
    (含云元数据)/组播/保留。校验失败抛 SSRFBlockedError。
    _resolver/_connector 仅供测试注入, 非环境后门。
    """
    import http.client
    import ssl
    import time
    import urllib.error

    url = req.full_url if hasattr(req, "full_url") else str(req)
    ok, reason = validate_url(url, dns_resolve=False, mode=mode)
    if not ok:
        raise SSRFBlockedError(reason)
    parsed = urlparse(url.strip())
    host = parsed.hostname.rstrip(".")
    scheme = parsed.scheme.lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    deadline = time.monotonic() + timeout

    def _remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("safe_urlopen 总超时")
        return left

    ip_literal = parse_ip_literal(host)
    if ip_literal is not None:
        family = socket.AF_INET6 if isinstance(ip_literal, ipaddress.IPv6Address) \
            else socket.AF_INET
        sockaddr = (str(ip_literal), port, 0, 0) if family == socket.AF_INET6 \
            else (str(ip_literal), port)
        infos = [(family, socket.SOCK_STREAM, 6, "", sockaddr)]
    else:
        resolver = _resolver or socket.getaddrinfo
        try:
            infos = resolver(host, port, proto=socket.IPPROTO_TCP)
        except socket.gaierror:
            raise SSRFBlockedError(f"域名 {host} DNS 解析失败 (fail-closed)")
        if not infos:
            raise SSRFBlockedError(f"域名 {host} 无解析结果 (fail-closed)")
        for info in infos:  # 全量校验, 任一命中即拒
            ip = parse_ip_literal(str(info[4][0]))
            if ip is None or _is_blocked_ip(ip, mode=mode):
                raise SSRFBlockedError(
                    f"域名 {host} 解析到内网/保留地址 {info[4][0]} (可能 DNS 重绑定)")

    connector = _connector or socket.create_connection
    last_err = None
    sock = None
    for family, _type, _proto, _canon, sockaddr in infos:
        try:
            sock = connector(sockaddr, timeout=_remaining())
            break
        except OSError as e:  # 只换下一个已校验 IP, 绝不重解析
            last_err = e
    if sock is None:
        raise last_err or OSError("连接失败")
    try:
        sock.settimeout(_remaining())
        if scheme == "https":
            ctx = ssl.create_default_context()
            server_hostname = host.encode("idna").decode("ascii") \
                if ip_literal is None else host
            sock = ctx.wrap_socket(sock, server_hostname=server_hostname)
            sock.settimeout(_remaining())
        conn_cls = http.client.HTTPSConnection if scheme == "https" \
            else http.client.HTTPConnection
        conn = conn_cls(host=host, port=port, timeout=_remaining())
        conn.sock = sock  # 预置已连接 socket: http.client 不再解析
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        headers = {}
        raw_headers = req.headers if hasattr(req, "headers") else {}
        for k, v in dict(raw_headers).items():
            if k.lower() in ("host", "proxy-authorization"):
                continue  # Host 由 http.client 按原主机生成, 防 vhost 混淆
            headers[k] = v
        data = req.data if hasattr(req, "data") else None
        if data is not None and not isinstance(data, (bytes, bytearray)):
            raise SSRFBlockedError("safe_urlopen 仅支持 bytes 请求体")
        method = req.get_method() if hasattr(req, "get_method") else "GET"
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
    except Exception:
        try:
            sock.close()
        except Exception:
            pass
        raise
    wrapped = _PinnedResponse(resp, conn)
    if resp.status in (301, 302, 303, 307, 308):
        body = wrapped.read()
        wrapped.close()
        import io
        raise urllib.error.HTTPError(
            url, resp.status, resp.reason, resp.headers, io.BytesIO(body))
    return wrapped




def safe_http_request(url, method="GET", headers=None, json_body=None,
                      timeout=10, mode="lan_ok", max_bytes=8 * 1024 * 1024):
    """钉 IP 发请求并限读响应体,返回 (status, body_bytes)。

    校验与连接同一次解析(safe_urlopen),杜绝 assert 后 requests/httpx/
    aiohttp 二次解析的 DNS 重绑定 TOCTOU。3xx 不跟随,抛 HTTPError。
    响应超 max_bytes 抛 ValueError。
    """
    import json as _json
    import urllib.request as _ur
    data = None
    hdrs = dict(headers or {})
    if json_body is not None:
        data = _json.dumps(json_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = _ur.Request(url, data=data, headers=hdrs, method=method)
    resp = safe_urlopen(req, timeout=timeout, mode=mode)
    try:
        body = resp.read(max_bytes + 1)
        if len(body) > max_bytes:
            raise ValueError(f"响应超上限 {max_bytes} 字节拒绝")
        return resp.status, body
    finally:
        resp.close()

__all__ = ["SSRFBlockedError", "validate_url", "assert_safe_url", "safe_urlopen", "safe_http_request",
           "parse_ip_literal", "validate_redirect", "strip_sensitive_headers"]
