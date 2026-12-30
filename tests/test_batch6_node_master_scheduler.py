"""批次6 G4: 注册/心跳端点、节点能力/ID、task_scheduler 回收。"""
import asyncio
import json
import os
import time
import urllib.request
from datetime import datetime, timedelta

from core.services.distributed_service import DistributedService
from core.services.task_scheduler import (
    TaskScheduler, TaskStatus, TaskExecution)


def _post(port, path, payload, key=None):
    req = urllib.request.Request(
        f'http://127.0.0.1:{port}{path}',
        data=json.dumps(payload).encode(),
        headers={'Content-Type': 'application/json',
                 **({'X-API-Key': key} if key else {})}, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b'{}')


def test_master_register_heartbeat_endpoint():
    svc = DistributedService(discovery_port=0, master_host='127.0.0.1',
                             master_port=0, master_api_key='k' * 20)
    svc._start_registry_server()
    assert svc._registry_server is not None
    port = svc._registry_server.server_address[1]
    try:
        payload = {'node_id': 'n1', 'host': '10.0.0.1', 'port': 8900,
                   'capabilities': ['data_import']}
        assert _post(port, '/api/v1/nodes/register', payload)[0] == 401
        assert _post(port, '/api/v1/nodes/register', payload,
                     'k' * 20)[0] == 200
        node = svc.task_scheduler.nodes['n1']
        assert node.capabilities == ['data_import']
        # 重注册更新地址
        payload.update(host='10.0.0.9', port=9999)
        assert _post(port, '/api/v1/nodes/register', payload,
                     'k' * 20)[0] == 200
        assert svc.task_scheduler.nodes['n1'].ip_address == '10.0.0.9'
        assert _post(port, '/api/v1/nodes/heartbeat',
                     {'node_id': 'n1'}, 'k' * 20)[0] == 200
        assert _post(port, '/api/v1/nodes/heartbeat',
                     {'node_id': 'ghost'}, 'k' * 20)[0] == 404
        assert _post(port, '/api/v1/nodes/register',
                     {'node_id': 'x'}, 'k' * 20)[0] == 400
    finally:
        svc._registry_server.shutdown()
        svc._registry_server.server_close()


def test_master_endpoint_disabled_without_key(monkeypatch):
    monkeypatch.delenv('NODE_API_KEY', raising=False)
    svc = DistributedService(discovery_port=0, master_port=0)
    svc._start_registry_server()
    assert svc._registry_server is None  # 无 key 不开未鉴权口


def test_node_capabilities_truthful_and_id_persisted(tmp_path, monkeypatch):
    from distributed_node.node_config import NodeConfig
    cfg = NodeConfig(data_dir=str(tmp_path))
    assert set(cfg.capabilities) <= {'data_import'}
    first = cfg.persist_node_id()
    cfg2 = NodeConfig(data_dir=str(tmp_path))
    assert cfg2.persist_node_id() == first  # 重启同 id


def test_task_scheduler_recovery_atomic_history(tmp_path):
    storage = str(tmp_path / 'tasks.json')
    sched = TaskScheduler(storage_path=storage)
    assert sched.schedule_recurring_task(
        'task1', 't', 'fn', {}, interval_seconds=60)
    assert os.path.exists(storage)  # 变更即落盘
    task = sched.tasks['task1']
    for i in range(60):
        task.executions.append(TaskExecution(
            execution_id=f'e{i}', scheduled_time='x',
            status=TaskStatus.COMPLETED,
            start_time=(datetime.now()
                        - timedelta(minutes=60 - i)).isoformat()))
    task.executions.append(TaskExecution(
        execution_id='run1', scheduled_time='x',
        status=TaskStatus.RUNNING,
        start_time=datetime.now().isoformat()))
    task.status = TaskStatus.RUNNING
    sched._save_tasks()
    assert not list(tmp_path.glob('.tasks-*.tmp'))  # 原子写无残留
    sched2 = TaskScheduler(storage_path=storage)
    task2 = sched2.tasks['task1']
    run1 = [e for e in task2.executions if e.execution_id == 'run1']
    assert run1 and run1[0].status == TaskStatus.FAILED
    assert 'interrupted' in run1[0].error_message
    assert task2.status == TaskStatus.PENDING
    finished = [e for e in task2.executions
                if e.status == TaskStatus.COMPLETED]
    assert len(finished) <= 50  # 历史限长


def test_node_data_import_not_blocking_event_loop():
    from distributed_node.task_executor import TaskExecutor
    ex = TaskExecutor.__new__(TaskExecutor)
    ex._execute_data_import_sync = lambda tid, data: (
        time.sleep(0.3), {'status': 'completed'})[1]

    async def main():
        ticks = 0
        async def ticker():
            nonlocal ticks
            for _ in range(10):
                await asyncio.sleep(0.05)
                ticks += 1
        await asyncio.gather(
            ex._execute_data_import('t', {}), ticker())
        return ticks
    assert asyncio.run(main()) >= 5  # 同步阻塞旧实现 ticks 远少
