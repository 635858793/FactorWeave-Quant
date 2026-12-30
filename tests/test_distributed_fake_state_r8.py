"""R8 分布式假状态 + 节点资源上限回归。

覆盖: routes 同步入队 PENDING/重复 409/队列满 503/根路径去标识/入参 cap;
executor 排队可查/内层 degraded·failed 传播不计成功; distributed_service
心跳 TTL 降 inactive/健康探测带 API Key 失败降级; bridge saved_to_db=False
不报 completed (split/single/local)。
"""
import asyncio
import sys
import types
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from distributed_node.api.models import TaskType, TaskStatus, TaskResult


# ---------------- routes ----------------

@pytest.fixture()
def node_client():
    from fastapi.testclient import TestClient
    from distributed_node.api import routes
    from distributed_node.node_config import NodeConfig, set_node_config
    from distributed_node.task_executor import TaskExecutor

    cfg = NodeConfig(node_id="node-secret-id", node_name="secret-name",
                     api_key="t" * 32, max_workers=1, capabilities=[])  # 批次4 强 key
    set_node_config(cfg)
    executor = TaskExecutor(cfg)
    async def _slow_custom(task_id, task_data):
        await asyncio.sleep(1)
        return {'status': 'completed'}
    executor._execute_custom = _slow_custom
    routes._task_executor = executor
    with TestClient(routes.app, raise_server_exceptions=False) as client:
        yield client, executor
    executor.stop_scheduler()
    routes._task_executor = None
    set_node_config(NodeConfig(capabilities=[]))


AUTH = {"X-API-Key": "t" * 32}


def _post(client, task_id, **kw):
    body = {"task_id": task_id, "task_type": "custom", "task_data": {}}
    body.update(kw)
    return client.post("/api/v1/task/execute", json=body, headers=AUTH)


def test_root_deidentified(node_client):
    client, _ = node_client
    r = client.get("/")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}
    assert "node-secret-id" not in r.text and "secret-name" not in r.text


def test_execute_pending_then_queued_status_and_duplicate_409(node_client):
    client, _ = node_client
    r1 = _post(client, "t1")
    assert r1.status_code == 200 and r1.json()["status"] == "pending"
    # max_workers=1, custom 睡 1s: t2 排队中状态必须可查为 pending, 不是 404
    r2 = _post(client, "t2")
    assert r2.status_code == 200 and r2.json()["status"] == "pending"
    st = client.get("/api/v1/task/t2/status", headers=AUTH)
    assert st.status_code == 200 and st.json()["status"] == "pending"
    dup = _post(client, "t2")
    assert dup.status_code == 409
    assert client.get("/api/v1/task/nope/status", headers=AUTH).status_code == 404
    assert _post(client, "t3").status_code == 200  # 队列未被重复污染


def test_execute_queue_full_503(node_client):
    from distributed_node import task_executor as te
    client, executor = node_client
    for i in range(te.MAX_QUEUED_TASKS):
        executor.queued_tasks[f"dummy{i}"] = {}
    try:
        r = _post(client, "overflow")
        assert r.status_code == 503
    finally:
        executor.queued_tasks.clear()


def test_execute_requires_auth(node_client):
    client, _ = node_client
    r = client.post("/api/v1/task/execute",
                    json={"task_id": "x", "task_type": "custom"})
    assert r.status_code == 401


def test_resource_caps(node_client):
    client, _ = node_client
    assert _post(client, "c1", timeout=3601).status_code == 422
    assert _post(client, "c2", timeout=0).status_code == 422
    assert _post(client, "c3", task_data={
        "symbols": [f"{i:06d}.SZ" for i in range(10001)]}).status_code == 422
    assert _post(client, "c4", task_data={
        "symbols": "000001.SZ"}).status_code == 422
    assert _post(client, "c5", task_data={
        "blob": "x" * 1_000_001}).status_code == 422
    # 超大 body 在解析前 413
    assert _post(client, "c6", task_data={
        "blob": "x" * 1_200_000}).status_code == 413
    assert _post(client, "x" * 300).status_code == 422


# ---------------- executor ----------------

def _executor(workers=1):
    from distributed_node.task_executor import TaskExecutor
    return TaskExecutor(SimpleNamespace(max_workers=workers))


def test_executor_degraded_propagates_not_success():
    async def run():
        ex = _executor()
        r = await ex.execute_task("a1", TaskType.ANALYSIS, {}, timeout=10)
        assert r.status == TaskStatus.FAILED
        assert r.result["status"] == "degraded"
        assert ex.total_executed == 0 and ex.total_failed == 1
        r2 = await ex.execute_task("a2", TaskType.CUSTOM, {}, timeout=10)
        # custom 未集成 degraded, 不得假完成计成功
        assert r2.status == TaskStatus.FAILED and ex.total_executed == 0
        ex.stop_scheduler()
    asyncio.run(run())


def test_executor_queued_status_queryable():
    async def run():
        ex = _executor(workers=1)
        async def _slow(task_id, task_data):
            await asyncio.sleep(0.5)
            return {'status': 'completed'}
        ex._execute_custom = _slow
        t1 = asyncio.create_task(ex.execute_task("q1", TaskType.CUSTOM, {}, timeout=10))
        t2 = asyncio.create_task(ex.execute_task("q2", TaskType.CUSTOM, {}, timeout=10))
        await asyncio.sleep(0.05)
        assert ex.get_task_status("q1").status == TaskStatus.RUNNING
        assert ex.get_task_status("q2").status == TaskStatus.PENDING
        assert ex.get_statistics()["queued_tasks"] == 1
        assert (await t1).status == TaskStatus.COMPLETED
        assert (await t2).status == TaskStatus.COMPLETED
        ex.stop_scheduler()
    asyncio.run(run())


def test_executor_enqueue_validation_and_caps(monkeypatch):
    from distributed_node import task_executor as te
    async def run():
        ex = _executor()
        ex.enqueue_task("v1", TaskType.CUSTOM, {})
        with pytest.raises(te.DuplicateTaskError):
            ex.enqueue_task("v1", TaskType.CUSTOM, {})
        with pytest.raises(ValueError):
            ex.enqueue_task("v2", TaskType.CUSTOM, {}, timeout=99999)
        with pytest.raises(ValueError):
            ex.enqueue_task("v3", TaskType.CUSTOM, {}, priority=5.5)
        with pytest.raises(ValueError):
            ex.enqueue_task("v4", TaskType.DATA_IMPORT,
                            {"symbols": ["000001.SZ"] * 10001})
        with pytest.raises(ValueError):
            ex.enqueue_task("v5", TaskType.CUSTOM, {"blob": "x" * 1_000_001})
        monkeypatch.setattr(te, "MAX_QUEUED_TASKS", 1)
        with pytest.raises(te.TaskQueueFullError):
            ex.enqueue_task("v6", TaskType.CUSTOM, {})
        ex.stop_scheduler()
    asyncio.run(run())


def test_executor_data_import_partial_degraded(monkeypatch):
    import pandas as pd
    fake_provider = types.ModuleType("core.real_data_provider")

    class FakeProvider:
        def get_real_kdata(self, code, **kw):
            if code == "bad":
                return pd.DataFrame()
            return pd.DataFrame({"close": [1.0], "symbol": [code]})
    fake_provider.RealDataProvider = FakeProvider
    fake_mgr = types.ModuleType("core.asset_database_manager")
    fake_mgr.get_asset_separated_database_manager = lambda: object()
    fake_mgr.AssetType = SimpleNamespace(STOCK_A="stock_a")
    fake_mgr.DataType = SimpleNamespace(HISTORICAL_KLINE="kline")
    monkeypatch.setitem(sys.modules, "core.real_data_provider", fake_provider)
    monkeypatch.setitem(sys.modules, "core.asset_database_manager", fake_mgr)

    async def run():
        ex = _executor()
        r = await ex.execute_task(
            "d1", TaskType.DATA_IMPORT,
            {"symbols": ["000001.SZ", "bad"]}, timeout=10)
        assert r.status == TaskStatus.FAILED  # degraded 向上传播
        assert r.result["status"] == "degraded"
        assert r.result["failed_count"] == 1 and len(r.result["kdata"]) == 1
        assert ex.total_executed == 0 and ex.total_failed == 1
        ex.stop_scheduler()
    asyncio.run(run())


# ---------------- distributed_service ----------------

def _scheduler():
    from core.services.distributed_service import DistributedTaskScheduler
    sch = DistributedTaskScheduler(http_bridge=None)
    sch._schedule_node_stats_update = lambda node_id: None  # 不真发探测
    return sch


def _node(node_id="n1", status="active", age_seconds=0, **kw):
    from core.services.distributed_service import NodeInfo
    return NodeInfo(
        node_id=node_id, ip_address="192.168.1.10", port=8900, status=status,
        last_heartbeat=(datetime.now() - timedelta(seconds=age_seconds)
                        if age_seconds is not None else None), **kw)


def test_heartbeat_ttl_expires_to_inactive():
    sch = _scheduler()
    sch.nodes["stale"] = _node("stale", age_seconds=3600)
    sch.nodes["fresh"] = _node("fresh", age_seconds=1)
    sch.nodes["nohb"] = _node("nohb", age_seconds=None)
    sch.nodes["busy"] = _node("busy", status="busy", age_seconds=3600)
    got = {n["node_id"]: n["status"] for n in sch.get_all_nodes_status()}
    assert got == {"stale": "inactive", "fresh": "active",
                   "nohb": "inactive", "busy": "inactive"}


def test_service_status_excludes_stale_active():
    from core.services.distributed_service import DistributedService
    svc = object.__new__(DistributedService)
    svc.task_scheduler = _scheduler()
    svc.running = True
    svc.discovery_port = 8888
    svc.task_scheduler.nodes["stale"] = _node("stale", age_seconds=3600)
    assert svc.get_service_status()["active_nodes"] == 0
    assert svc.get_load_balanced_node() is None


def test_health_probe_sends_api_key_and_failure_downgrades(monkeypatch):
    import requests
    sch = _scheduler()
    node = _node(api_key="node-key")
    sch.nodes["n1"] = node
    seen = {}

    def fake_get(url, headers=None, timeout=None, **kw):
        assert kw.get('allow_redirects') is False  # 批次4 带key不跟随重定向
        seen.update(headers or {})
        return SimpleNamespace(status_code=401, json=lambda: {})
    monkeypatch.setattr(requests, "get", fake_get)
    sch._update_node_stats_sync("n1")
    assert seen.get("X-API-Key") == "node-key"
    assert node.status == "inactive"

    def ok_get(url, headers=None, timeout=None, **kw):
        return SimpleNamespace(status_code=200, json=lambda: {
            "status": "active", "cpu_percent": 1, "memory_percent": 2,
            "active_tasks": 0, "capabilities": ["analysis"]})
    monkeypatch.setattr(requests, "get", ok_get)
    node.last_heartbeat = datetime.now() - timedelta(hours=1)
    sch._update_node_stats_sync("n1")
    assert node.status == "active"
    assert (datetime.now() - node.last_heartbeat).total_seconds() < 5

    def boom(url, headers=None, timeout=None, **kw):
        raise requests.ConnectionError("down")
    monkeypatch.setattr(requests, "get", boom)
    sch._update_node_stats_sync("n1")
    assert node.status == "inactive"


def test_test_node_connection_headers_and_downgrade(monkeypatch):
    import requests
    sch = _scheduler()
    node = _node(status="inactive", age_seconds=3600, api_key="k2")
    sch.nodes["n1"] = node
    seen = {}
    monkeypatch.setattr(requests, "get", lambda url, headers=None, timeout=None, **kw: (
        seen.update(headers or {}),
        SimpleNamespace(status_code=200,
                        json=lambda: {"status": "active"}))[1])
    r = sch.test_node_connection("n1")
    assert r["success"] and seen.get("X-API-Key") == "k2"
    assert node.status == "active"
    assert (datetime.now() - node.last_heartbeat).total_seconds() < 5

    monkeypatch.setattr(requests, "get", lambda url, headers=None, timeout=None, **kw:
                        SimpleNamespace(status_code=503, json=lambda: {}))
    r = sch.test_node_connection("n1")
    assert not r["success"] and node.status == "inactive"


def test_rediscovery_refreshes_heartbeat():
    sch = _scheduler()
    assert sch.add_node(node=_node(age_seconds=3600))
    assert sch.add_node(node=_node(age_seconds=0))  # 重复发现=心跳刷新
    assert (datetime.now() - sch.nodes["n1"].last_heartbeat).total_seconds() < 5
    assert sch.nodes["n1"].status == "active"
    assert "api_key" not in _node(api_key="secret").to_dict()


def test_scheduler_inner_degraded_not_completed():
    from core.services.distributed_service import DistributedTask
    sch = _scheduler()
    sch._execute_analysis_task = lambda task, node: {
        "status": "degraded", "is_mock": False}
    task = DistributedTask(task_id="s1", task_type="analysis", task_data={})
    sch.running_tasks["s1"] = task
    sch._execute_task_on_node(task, _node("local", status="active"))
    assert task.status == "failed" and task.result["status"] == "degraded"


def test_scheduler_local_data_import_not_fabricated():
    from core.services.distributed_service import DistributedTask
    sch = _scheduler()
    task = DistributedTask(task_id="s2", task_type="data_import",
                           task_data={"symbols": ["000001.SZ"]})
    sch.running_tasks["s2"] = task
    local = _node("local")
    local.node_type = "local"
    sch._execute_task_on_node(task, local)
    assert task.status == "failed"
    assert task.result["records_imported"] == 0


def test_scheduler_bridge_failure_not_completed_and_node_registered():
    from core.services.distributed_service import (
        DistributedTask, DistributedTaskScheduler)
    registered = {}

    class FakeBridge:
        def add_node(self, node_id, host, port, **kw):
            registered.update(node_id=node_id, host=host, port=port, **kw)

        async def _execute_distributed(self, **kw):
            return TaskResult(task_id=kw["task_id"], status=TaskStatus.FAILED,
                              result={"saved_to_db": False, "status": "failed"},
                              error="saved_to_db=False")
    sch = DistributedTaskScheduler(http_bridge=FakeBridge())
    task = DistributedTask(task_id="s3", task_type="data_import",
                           task_data={"symbols": ["000001.SZ"]})
    sch.running_tasks["s3"] = task
    sch._execute_task_on_node(task, _node(api_key="nk"))
    assert task.status == "failed"
    assert registered["api_key"] == "nk" and registered["host"] == "192.168.1.10"


# ---------------- bridge saved_to_db ----------------

def _bridge():
    from core.services.distributed_http_bridge import DistributedHTTPBridge
    b = object.__new__(DistributedHTTPBridge)
    b._api_key = "k"
    b.available_nodes = {}
    b.node_health_cache = {}
    b.http_client = None
    return b


def test_bridge_split_not_saved_not_completed():
    async def run():
        b = _bridge()
        b.add_node("n1", "192.168.1.10", 8900)
        b.add_node("n2", "192.168.1.11", 8900)

        async def fake_specific(node, task_id, task_type, task_data,
                                priority, timeout):
            return TaskResult(task_id=task_id, status=TaskStatus.COMPLETED,
                              result={"imported_count": 1, "total_records": 3,
                                      "kdata": [{"close": 1}], "status": "completed"})
        b._execute_on_specific_node = fake_specific
        saved = {}
        b._save_kdata_to_db = lambda kdata, symbols: saved.update(n=len(kdata)) or False
        r = await b._execute_split_task(
            "sp1", "data_import", {"symbols": ["000001.SZ", "000002.SZ"]}, 5, 60)
        assert r.status == TaskStatus.FAILED
        assert r.result["saved_to_db"] is False and r.result["status"] == "failed"
        assert saved["n"] == 2
        b._save_kdata_to_db = lambda kdata, symbols: True
        r = await b._execute_split_task(
            "sp2", "data_import", {"symbols": ["000001.SZ", "000002.SZ"]}, 5, 60)
        assert r.status == TaskStatus.COMPLETED and r.result["saved_to_db"] is True
    asyncio.run(run())


def test_bridge_split_partial_failure_salvages_kdata_but_failed():
    async def run():
        b = _bridge()
        b.add_node("n1", "192.168.1.10", 8900)
        b.add_node("n2", "192.168.1.11", 8900)
        calls = {"i": 0}

        async def fake_specific(node, task_id, task_type, task_data,
                                priority, timeout):
            calls["i"] += 1
            if calls["i"] == 1:
                return TaskResult(task_id=task_id, status=TaskStatus.FAILED,
                                  result={"imported_count": 1, "total_records": 2,
                                          "kdata": [{"close": 1}],
                                          "status": "degraded"},
                                  error="inner status: degraded")
            return TaskResult(task_id=task_id, status=TaskStatus.COMPLETED,
                              result={"imported_count": 1, "total_records": 2,
                                      "kdata": [{"close": 2}], "status": "completed"})
        b._execute_on_specific_node = fake_specific
        saved = {}
        b._save_kdata_to_db = lambda kdata, symbols: saved.update(n=len(kdata)) or True
        r = await b._execute_split_task(
            "sp3", "data_import", {"symbols": ["000001.SZ", "000002.SZ"]}, 5, 60)
        assert r.status == TaskStatus.FAILED and r.result["failed_nodes"] == 1
        assert saved["n"] == 2  # 部分数据已保存, 总状态仍 failed
    asyncio.run(run())


def test_bridge_single_node_not_saved_not_completed():
    async def run():
        b = _bridge()
        node = {"node_id": "n1", "host": "192.168.1.10", "port": 8900}

        async def fake_select():
            return node

        async def fake_wait(node_, task_id, timeout):
            return TaskResult(task_id=task_id, status=TaskStatus.COMPLETED,
                              result={"kdata": [{"close": 1}],
                                      "status": "completed"})
        b._select_best_node = fake_select
        b._wait_for_task_completion = fake_wait
        b.http_client = SimpleNamespace(
            post=lambda *a, **kw: _async_resp())
        b._save_kdata_to_db = lambda kdata, symbols: False
        r = await b._execute_on_single_node(
            "sg1", "data_import", {"symbols": ["000001.SZ"]}, 5, 60)
        assert r.status == TaskStatus.FAILED and r.result["saved_to_db"] is False
        b._save_kdata_to_db = lambda kdata, symbols: True
        r = await b._execute_on_single_node(
            "sg2", "data_import", {"symbols": ["000001.SZ"]}, 5, 60)
        assert r.status == TaskStatus.COMPLETED and r.result["saved_to_db"] is True
    asyncio.run(run())


async def _async_resp():
    return SimpleNamespace(raise_for_status=lambda: None)


def test_bridge_local_not_saved_and_degraded_not_completed(monkeypatch):
    async def run():
        b = _bridge()
        # 本地 analysis 内层 degraded -> failed
        r = await b._execute_locally("lc1", "analysis", {}, 10)
        assert r.status == TaskStatus.FAILED
        # 本地 data_import 保存失败 -> failed
        from distributed_node import task_executor as te

        class FakeExecutor:
            async def execute_task(self, task_id, task_type, task_data, timeout):
                return TaskResult(task_id=task_id, status=TaskStatus.COMPLETED,
                                  result={"kdata": [{"close": 1}],
                                          "status": "completed"})
        monkeypatch.setattr(te, "TaskExecutor", FakeExecutor)
        b._save_kdata_to_db = lambda kdata, symbols: False
        r = await b._execute_locally(
            "lc2", "data_import", {"symbols": ["000001.SZ"]}, 10)
        assert r.status == TaskStatus.FAILED and r.result["saved_to_db"] is False
    asyncio.run(run())
