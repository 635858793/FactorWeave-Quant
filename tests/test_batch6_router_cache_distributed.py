"""批次6 G3: 路由持锁/缓存一致/调度器/Bridge幂等。"""
import asyncio
import threading
import time
from unittest.mock import MagicMock

import pandas as pd

from core.data_source_router import DataSourceRouter
from core.performance.cache_manager import MultiLevelCacheManager
from core.services.distributed_http_bridge import (
    DistributedHTTPBridge, RemoteResultUnknownError)
from core.services.distributed_service import (
    DistributedTask, DistributedTaskScheduler, NodeInfo)
from core.services.unified_data_manager import UnifiedDataManager


def test_router_health_probe_not_holding_lock():
    router = DataSourceRouter.__new__(DataSourceRouter)
    router._lock = threading.RLock()
    router.health_check_interval = 0.01
    router._health_check_stop_event = threading.Event()
    probe_started = threading.Event()
    release = threading.Event()

    def slow_health():
        probe_started.set()
        release.wait(5)
        return MagicMock(is_healthy=True, message='ok')
    adapter = MagicMock()
    adapter.health_check = slow_health
    router.data_sources = {'a': adapter}
    router.record_request_result = MagicMock()
    router.on_source_health_changed = None
    t = threading.Thread(target=router._health_check_worker, daemon=True)
    t.start()
    assert probe_started.wait(2)
    # 探测进行中锁应可获取 (旧: 持锁探测, 此处阻塞到超时)
    acquired = router._lock.acquire(timeout=1)
    assert acquired
    router._lock.release()
    release.set()
    router._health_check_stop_event.set()


def test_udm_cache_clear_all_layers_and_put_get():
    udm = UnifiedDataManager.__new__(UnifiedDataManager)
    udm._cache_lock = threading.RLock()
    udm._data_cache = {}
    udm._cache_timestamps = {}
    udm._cache_ttl = 300
    udm.multi_cache = MultiLevelCacheManager()
    udm.cache_manager = MagicMock()
    udm.duckdb_available = True
    udm._put_to_cache('k1', 'v1')
    assert udm._get_from_cache('k1') == 'v1'  # 旧: KeyError/恒过期
    udm._cache_data('kdata_600519', pd.DataFrame({'a': [1]}))
    assert udm._get_cached_data('kdata_600519') is not None
    udm.clear_cache()
    assert udm._get_from_cache('k1') is None
    udm.cache_manager.clear_namespace.assert_called_once_with(
        'unified_data_manager')
    # L2 命中回填 L1
    udm.cache_manager.get = MagicMock(return_value='from-l2')
    assert udm._get_cached_data('k2') == 'from-l2'
    assert udm.multi_cache.get('k2') == 'from-l2'


def test_scheduler_dup_priority_cancel_reregister():
    sched = DistributedTaskScheduler()
    t_low = DistributedTask('t1', 'data_import', {}, priority=9)
    t_high = DistributedTask('t2', 'data_import', {}, priority=1)
    sched.submit_task(t_low)
    sched.submit_task(t_high)
    sched.submit_task(DistributedTask('t1', 'data_import', {}, priority=1))
    assert len(sched.task_queue) == 2  # 重复 id 不重复入队
    node = NodeInfo('n1', '10.0.0.1', 8900, status='active',
                    capabilities=['data_import'])
    assert sched._find_suitable_task_for_node(node).task_id == 't2'
    # 能力不匹配不派 (backtest 不派给 data_import 节点)
    sched.task_queue = [DistributedTask('t3', 'backtest', {}, priority=1)]
    assert sched._find_suitable_task_for_node(node) is None
    # 重注册更新地址
    sched.add_node(node_id='n1', host='10.0.0.2', port=8901)
    # add_node 参数路径先建节点
    sched2 = DistributedTaskScheduler()
    assert sched2.add_node(node_id='n1', host='10.0.0.1', port=8900)
    assert sched2.add_node(node_id='n1', host='10.0.0.9', port=9999)
    assert sched2.nodes['n1'].ip_address == '10.0.0.9'
    assert sched2.nodes['n1'].port == 9999
    sched.executor.shutdown(wait=False)
    sched2.executor.shutdown(wait=False)


def test_bridge_unknown_result_no_local_rerun():
    bridge = DistributedHTTPBridge.__new__(DistributedHTTPBridge)
    bridge.available_nodes = {'n1': {'node_id': 'n1'}}
    bridge._health_inflight = {}
    local_calls = []

    async def boom(*a, **k):
        raise RemoteResultUnknownError('timeout after POST')
    async def local(*a, **k):
        local_calls.append(1)
        return MagicMock()
    bridge._execute_distributed = boom
    bridge._execute_locally = local
    bridge.has_available_nodes = lambda: True
    result = asyncio.run(bridge.execute_task('t1', 'data_import', {}))
    assert local_calls == []  # 不双跑
    assert result.result['result_unknown'] is True


def test_bridge_select_best_node_dict_mutation():
    bridge = DistributedHTTPBridge.__new__(DistributedHTTPBridge)
    bridge.available_nodes = {
        'a': {'node_id': 'a', 'host': '10.0.0.1', 'port': 1},
        'b': {'node_id': 'b', 'host': '10.0.0.2', 'port': 2}}
    bridge.node_health_cache = {}
    bridge._health_inflight = {}
    bridge._api_key = 'k' * 20
    bridge.http_client = MagicMock()

    async def failing_get(*a, **k):
        raise ConnectionError('down')
    bridge.http_client.get = failing_get
    # 旧: 迭代中删字典 RuntimeError
    assert asyncio.run(bridge._select_best_node()) is None
    assert bridge.available_nodes == {}
