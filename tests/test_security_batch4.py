"""批次4 安全回归 (B1/B2核心/B3/B4/B7)。"""
import json
import os
import stat

import pytest

from core.security.url_validator import (
    parse_ip_literal, strip_sensitive_headers, validate_redirect,
    validate_url)


# ---- B1 SSRF 非标准编码 / 重定向 ----
@pytest.mark.parametrize("url", [
    "http://2130706433/admin",
    "http://0x7f000001/admin",
    "http://0177.0.0.1/admin",
    "http://127.1/admin",
    "http://127.0.0.1./admin",
    "http://[::ffff:127.0.0.1]/admin",
    "http://localhost./admin",
    "http://0x08080808/",          # 公网 IP 的非标准编码也拒
    "http://3232235521/",          # 192.168.0.1 整数编码
    "http://2852039166/",          # 169.254.169.254 元数据整数编码
])
def test_ssrf_nonstandard_ip_encodings_blocked(url):
    ok, _ = validate_url(url, dns_resolve=False)
    assert ok is False, url
    # lan_ok 模式同样拦回环/元数据编码
    ok2, _ = validate_url(url, dns_resolve=False, mode="lan_ok")
    assert ok2 is False, url


def test_ssrf_canonical_public_ip_allowed():
    assert validate_url("https://8.8.8.8/x", dns_resolve=False)[0] is True
    assert str(parse_ip_literal("127.1")) == "127.0.0.1"
    assert parse_ip_literal("example.com") is None


def test_redirect_revalidation_and_key_strip():
    ok, _, _, headers = validate_redirect(
        "https://a.example.com/x", "http://127.0.0.1/admin",
        {"X-API-Key": "k"}, dns_resolve=False)
    assert ok is False and headers == {}
    ok, _, target, headers = validate_redirect(
        "https://a.example.com/x", "https://b.example.com/y",
        {"X-API-Key": "k", "Authorization": "Bearer k", "Accept": "*/*"},
        dns_resolve=False)
    assert ok is True and target == "https://b.example.com/y"
    assert headers == {"Accept": "*/*"}  # 跨主机剥 key
    ok, _, _, headers = validate_redirect(
        "https://a.example.com/x", "/y", {"X-API-Key": "k"},
        dns_resolve=False)
    assert ok is True and headers == {"X-API-Key": "k"}  # 同主机保留
    assert strip_sensitive_headers({"Cookie": "c", "X-Ok": "1"}) == {"X-Ok": "1"}


# ---- B2 配额计量 ----
def test_optimize_meter_counts_rows():
    from core.api_security import SecurityMiddleware
    small = json.dumps({"param_space": {"fast": [5, 10]},
                        "data": [{"close": 1}] * 10}).encode()
    big = json.dumps({"param_space": {"fast": [5, 10]},
                      "data": [{"close": 1}] * 50000}).encode()
    assert SecurityMiddleware._meter_units("/api/ai/optimize_params", small) == 2
    # 2 组合 × ceil(50000/1000)=50 → 100 单位, 不再与小数据同价
    assert SecurityMiddleware._meter_units("/api/ai/optimize_params", big) == 100
    over = json.dumps({"param_space": {"fast": list(range(20000))},
                       "data": []}).encode()
    assert SecurityMiddleware._meter_units("/api/ai/optimize_params", over) == 1


def test_cols_cap():
    import api_server
    assert api_server._cols_exceeds([{"a": 1}] * 5) is False
    assert api_server._cols_exceeds([{f"c{i}": 1 for i in range(201)}]) is True
    assert api_server._cols_exceeds({f"c{i}": [1] for i in range(201)}) is True


def test_hybrid_codes_cap_and_tenant_encoding():
    import pathlib
    src = pathlib.Path("api_server.py").read_text()
    assert "len(stock_codes) > 500" in src
    assert 'user_id = f"{len(tenant_id)}:{tenant_id}:{client_user_id}"' in src
    # portfolio 建表前标记 compute
    assert src.index("_mark_compute_started(request)\n        # {code:") < \
        src.index("portfolio_data = {}")


# ---- B7 租户 ID ----
def test_tenant_id_colon_and_reserved_rejected():
    from core.api_tenancy import TenantStore, hash_key
    store = TenantStore()
    for bad in ("a:b", "__unauthenticated__", "legacy", "admin",
                "has space", ""):
        with pytest.raises(ValueError):
            store.create(bad, "free")
        with pytest.raises(ValueError):
            store.register_hash(bad, "free", hash_key("x" * 20))
    tenant, _ = store.create("alice-1", "free")
    assert tenant.tenant_id == "alice-1"


# ---- B3/B4 节点 API ----
def test_node_config_defaults_and_key_not_persisted(tmp_path, monkeypatch):
    from distributed_node.node_config import NodeConfig, is_strong_api_key
    monkeypatch.delenv("NODE_HOST", raising=False)
    cfg = NodeConfig.load_from_env()
    assert cfg.host == "127.0.0.1"  # 不再默认 0.0.0.0
    assert is_strong_api_key("test-key") is False
    assert is_strong_api_key("x" * 32) is True
    cfg = NodeConfig(capabilities=[], api_key="s" * 32)
    path = tmp_path / "node.json"
    cfg.save_to_file(str(path))
    saved = json.loads(path.read_text())
    assert saved["api_key"] is None  # 明文不落盘
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert cfg.to_dict()["api_key"] == "***"


@pytest.fixture()
def node_client():
    from fastapi.testclient import TestClient
    from distributed_node.api import routes
    from distributed_node.node_config import NodeConfig, set_node_config
    from distributed_node.task_executor import TaskExecutor
    cfg = NodeConfig(node_id="n1", node_name="node", capabilities=[],
                     api_key="k" * 32, max_workers=1)
    set_node_config(cfg)
    executor = TaskExecutor(cfg)
    routes._task_executor = executor
    routes._rate_store.clear()
    with TestClient(routes.app, raise_server_exceptions=False) as client:
        yield client, routes
    executor.stop_scheduler()
    routes._task_executor = None
    routes._rate_store.clear()
    set_node_config(NodeConfig(capabilities=[]))


AUTH = {"X-API-Key": "k" * 32}


def test_node_weak_key_fail_closed(node_client):
    client, routes = node_client
    from distributed_node.node_config import NodeConfig, set_node_config
    set_node_config(NodeConfig(capabilities=[], api_key="test-key"))
    r = client.get("/api/v1/health", headers={"X-API-Key": "test-key"})
    assert r.status_code == 503


def test_node_chunked_body_cap_and_422_no_echo(node_client):
    client, routes = node_client

    def gen():
        yield b'{"task_id": "big", "task_type": "custom", "task_data": {"blob": "'
        yield b"x" * (routes.MAX_REQUEST_BYTES + 10)
        yield b'"}}'

    r = client.post("/api/v1/task/execute", content=gen(),
                    headers={**AUTH, "Content-Type": "application/json"})
    assert r.status_code == 413  # chunked 流式计数, 不再绕过

    secret = "SECRET-INPUT-VALUE-12345"
    r = client.post("/api/v1/task/execute",
                    json={"task_id": "x", "task_type": "custom",
                          "timeout": secret},
                    headers=AUTH)
    assert r.status_code == 422
    assert secret not in r.text  # 422 不回显输入


def test_node_rate_limit(node_client):
    client, routes = node_client
    routes._rate_store.clear()
    codes = [client.get("/").status_code
             for _ in range(routes.RATE_LIMIT_MAX + 1)]
    assert codes[-1] == 429
    assert all(c == 200 for c in codes[:-1])
