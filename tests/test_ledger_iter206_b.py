"""B路静态审计修复回归:分布式指标/回执/取消、东财端点、租户、GUI、
情绪配置、数据质量、选股降级披露。"""
import asyncio
import json
from datetime import datetime

import pytest


def _sched():
    from core.services.distributed_service import DistributedTaskScheduler
    return DistributedTaskScheduler()


def test_unknown_metrics_node_not_active_not_scheduled_no_crash():
    from core.services.distributed_service import DistributedTask
    s = _sched()
    try:
        n = s.register_node({'node_id': 'n1', 'host': '10.0.0.1', 'port': 9001,
                             'status': 'active', 'capabilities': ['analysis']})
        assert n.status == 'unknown'  # 无指标不标 active
        s.submit_task(DistributedTask(task_id='t1', task_type='analysis',
                                      task_data={'stock_code': '600000'}))
        s.schedule_tasks()  # 不抛 TypeError;无可用节点走本地 fallback 入 running
        assert 't1' in s.running_tasks or s.completed_tasks
        # 指标齐全才 active 且可调度排序
        n2 = s.register_node({'node_id': 'n2', 'host': '10.0.0.2', 'port': 9002,
                              'status': 'active', 'capabilities': ['analysis'],
                              'cpu_percent': 10, 'memory_percent': 20,
                              'active_tasks': 1})
        assert n2.status == 'active'
        st = {x['node_id']: x for x in s.get_all_nodes_status()}
        assert st['n1']['metrics_known'] is False and st['n1']['schedulable'] is False
        # 迭代212:metrics_known 含 cpu_count/memory_total 总量,
        # 仅使用率齐全 active 但总量未知 -> metrics_known False 不调度
        assert st['n2']['metrics_known'] is False
        assert st['n2']['schedulable'] is False
    finally:
        s.executor.shutdown(wait=False)


def test_register_alias_conflict_and_copy_and_heartbeat_identity():
    s = _sched()
    try:
        with pytest.raises(ValueError):
            s.register_node({'node_id': 'b', 'host': '10.0.0.1',
                             'ip_address': '10.0.0.9', 'port': 9001})
        r = s.register_node({'node_id': 'b', 'host': '10.0.0.1', 'port': 9001,
                             'status': 'active', 'cpu_percent': 1,
                             'memory_percent': 2, 'active_tasks': 0})
        r.status = 'hacked'
        assert s.nodes['b'].status == 'active'  # 返回副本不毒化权威表
        s.nodes['b'].last_heartbeat = datetime(2020, 1, 1)
        assert s.node_heartbeat({'node_id': 'b', 'host': '10.0.0.1',
                                 'ip_address': '10.0.0.9',
                                 'status': 'active'}) is False
        assert s.nodes['b'].last_heartbeat.year == 2020  # 冲突不刷戳
        assert s.node_heartbeat({'node_id': 'b', 'ip_address': '10.0.0.1',
                                 'port': 9001, 'status': 'degraded'}) is True
        assert s.nodes['b'].status == 'degraded'  # 合法词表不置 inactive
    finally:
        s.executor.shutdown(wait=False)


def test_add_node_endpoint_move_resets_health():
    s = _sched()
    try:
        s.add_node(node_id='a', host='10.0.0.1', port=1)
        node = s.nodes['a']
        node.status = 'active'; node.cpu_usage = 1.0
        node.memory_usage = 2.0; node.task_count = 0
        node.last_heartbeat = datetime.now()
        s.add_node(node_id='a', host='10.0.0.2', port=2)
        assert node.status == 'unknown' and node.last_heartbeat is None
        assert node.cpu_usage is None and node.task_count is None
        # 同端点重加不重置
        node.status = 'active'; node.last_heartbeat = datetime.now()
        s.add_node(node_id='a', host='10.0.0.2', port=2)
        assert node.status == 'active' and node.last_heartbeat is not None
    finally:
        s.executor.shutdown(wait=False)


def test_master_receipts_pass_node_receipt_ok():
    from distributed_node.node_server import _receipt_ok
    assert _receipt_ok({'node_id': 'n1', 'status': 'registered',
                        'registered': True, 'node_status': 'unknown'}, 'n1')
    assert _receipt_ok({'node_id': 'n1', 'status': 'ok', 'ok': True,
                        'node_status': 'degraded'}, 'n1')
    assert not _receipt_ok({'node_id': 'other', 'status': 'ok'}, 'n1')


def test_health_degraded_and_saturated_and_unknown_caps(monkeypatch):
    import core.security.url_validator as uv
    s = _sched()
    try:
        s.add_node(node_id='c', host='10.0.0.1', port=9)
        payload = {'node_id': 'c', 'status': 'degraded', 'cpu_percent': 10,
                   'memory_percent': 10, 'active_tasks': 0,
                   'capabilities': ['analysis', 'evil_cap']}
        monkeypatch.setattr(uv, 'safe_http_request',
                            lambda *a, **k: (200, json.dumps(payload).encode()))
        s._update_node_stats_sync('c')
        assert s.nodes['c'].status == 'degraded'
        assert s.nodes['c'].capabilities == ['analysis']
        assert s.nodes['c'].dropped_capabilities == ['evil_cap']
        payload.update(status='active', cpu_percent=100, memory_percent=100)
        s._update_node_stats_sync('c')
        assert s.nodes['c'].status == 'overloaded'  # 饱和不标 active
    finally:
        s.executor.shutdown(wait=False)


def test_cancel_receipt_task_id_and_bridge_confirmed():
    from distributed_node.task_executor import TaskExecutor
    ex = TaskExecutor()
    try:
        r = ex.cancel_task('nope')
        assert r['task_id'] == 'nope' and r['confirmed'] is False
    finally:
        pass
    from core.services.distributed_http_bridge import DistributedHTTPBridge
    b = DistributedHTTPBridge.__new__(DistributedHTTPBridge)
    b.available_nodes = {'n1': {'node_id': 'n1', 'host': '10.0.0.1', 'port': 9}}
    b._closed = False
    b._headers = lambda node: {}

    async def fake_pinned(url, method, headers, timeout=None, max_bytes=None):
        body = {'success': False, 'data': {'task_id': 't9', 'cancelled': True,
                                           'status': 'cancelling',
                                           'confirmed': False}}
        return 200, json.dumps(body).encode()
    b._pinned = fake_pinned
    out = asyncio.run(b.cancel_task('t9', 'n1'))
    assert out['cancelled'] is False and out['status'] == 'cancelling'

    async def fake_pinned2(url, method, headers, timeout=None, max_bytes=None):
        body = {'success': True, 'data': {'task_id': 't9', 'cancelled': True,
                                          'status': 'cancelled',
                                          'confirmed': True}}
        return 200, json.dumps(body).encode()
    b._pinned = fake_pinned2
    out = asyncio.run(b.cancel_task('t9', 'n1'))
    assert out['cancelled'] is True and out['status'] == 'cancelled'


def test_bridge_local_fallback_degraded_status(monkeypatch):
    from core.services.distributed_http_bridge import DistributedHTTPBridge
    from distributed_node import task_executor as te
    from distributed_node.api.models import TaskResult, TaskStatus

    class FakeExecutor:
        async def execute_task(self, task_id, task_type, task_data, timeout):
            return TaskResult(task_id=task_id, status=TaskStatus.COMPLETED,
                              result={'status': 'completed', 'value': 1},
                              started_at=datetime.now(),
                              completed_at=datetime.now())
        def stop_scheduler(self):
            return None
    monkeypatch.setattr(te, 'TaskExecutor', FakeExecutor)
    b = DistributedHTTPBridge.__new__(DistributedHTTPBridge)
    b._closed = False
    r = asyncio.run(b._execute_locally('lc9', 'analysis', {}, 10))
    assert r.status == TaskStatus.DEGRADED
    assert r.result['status'] == 'degraded' and r.result['degraded'] is True
    assert r.result['distributed'] is False


def test_master_registry_http_receipts_e2e():
    import urllib.request
    from core.services.distributed_service import DistributedService
    from distributed_node.node_server import _receipt_ok
    svc = DistributedService.__new__(DistributedService)
    svc.task_scheduler = _sched()
    svc.master_host = '127.0.0.1'
    svc.master_port = 0
    svc._master_api_key = 'test-key'
    svc._registry_server = None
    svc._start_registry_server()
    try:
        port = svc._registry_server.server_address[1]
        def post(path, payload):
            req = urllib.request.Request(
                f'http://127.0.0.1:{port}{path}',
                data=json.dumps(payload).encode(),
                headers={'Content-Type': 'application/json',
                         'X-API-Key': 'test-key'}, method='POST')
            with urllib.request.urlopen(req, timeout=5) as resp:
                return json.loads(resp.read())
        body = post('/api/v1/nodes/register',
                    {'node_id': 'e2e1', 'host': '10.0.0.5', 'port': 9100,
                     'status': 'starting', 'capabilities': ['analysis']})
        assert _receipt_ok(body, 'e2e1') and body['node_status'] == 'starting'
        body = post('/api/v1/nodes/heartbeat',
                    {'node_id': 'e2e1', 'host': '10.0.0.5', 'port': 9100,
                     'status': 'active', 'capabilities': ['analysis']})
        assert _receipt_ok(body, 'e2e1') and body['node_status'] == 'unknown'
    finally:
        if svc._registry_server is not None:
            svc._registry_server.shutdown()
            svc._registry_server.server_close()
        svc.task_scheduler.executor.shutdown(wait=False)


def test_eastmoney_endpoint_ssrf_and_probe_invalidation():
    from plugins.data_sources.stock.eastmoney_plugin import (
        EastMoneyStockPlugin, _validate_eastmoney_url)
    from core.network.universal_network_config import (
        PluginNetworkConfig, NetworkEndpoint)
    # 合法东财域名不误杀
    assert _validate_eastmoney_url('https://push2his.eastmoney.com', base=True)
    for bad in ('http://169.254.169.254/latest', 'https://127.0.0.1:2379',
                'http://push2.eastmoney.com', 'https://eastmoney.com.evil.com',
                'https://user@push2.eastmoney.com', 'file:///etc/passwd',
                'https://push2.eastmoney.com:8443'):
        with pytest.raises(ValueError):
            _validate_eastmoney_url(bad, base=True)
    p = EastMoneyStockPlugin()
    assert p.initialize({'base_url': 'http://127.0.0.1:2379'}) is False
    assert p.initialize({}) is True
    p._probe_ok_at = datetime.now()
    assert p.is_connected() is True
    cfg = PluginNetworkConfig(plugin_id='x', endpoints=[
        NetworkEndpoint(name='m', url='http://169.254.169.254', priority=10)])
    assert p.apply_network_config(cfg) is False
    assert p.config['base_url'] == 'https://push2.eastmoney.com'  # 不半应用
    assert p.is_connected() is True  # 失败不清旧探活
    cfg2 = PluginNetworkConfig(plugin_id='x', endpoints=[
        NetworkEndpoint(name='b', url='https://push2his.eastmoney.com',
                        priority=10, timeout=7)],
        default_headers='notdict')
    assert p.apply_network_config(cfg2) is False
    assert p.config['timeout'] == 30 and p.is_connected() is True
    assert p.apply_network_config(
        PluginNetworkConfig(plugin_id='x', endpoints=[])) is False
    cfg3 = PluginNetworkConfig(plugin_id='x', endpoints=[
        NetworkEndpoint(name='b', url='https://push2his.eastmoney.com',
                        priority=10, timeout=7)])
    assert p.apply_network_config(cfg3) is True
    assert p.config['base_url'] == 'https://push2his.eastmoney.com'
    assert p.is_connected() is False  # 换端点旧探活不冒充新端点健康
    # 请求级门:直改 config 后 session.get 发出前拦截
    p.config['base_url'] = 'http://169.254.169.254'
    with pytest.raises(ValueError):
        p.session.get('http://169.254.169.254/latest', timeout=1)


def test_tenancy_rotate_preserves_admin_plan_usage_reserved_revocable(tmp_path):
    from core.api_tenancy import TenantStore, hash_key
    for db in (None, str(tmp_path / 't.db')):
        ts = TenantStore(db)
        ts.register_hash('admin', 'pro', hash_key('k1'),
                         allow_reserved=True, is_admin=True)
        t, raw = ts.rotate('admin')  # 保留名可轮换且不丢管理员/套餐
        assert t.is_admin is True and t.plan == 'pro'
        assert ts.authenticate(raw).is_admin is True
        # register_hash 显式语义:不带 is_admin 即非 admin(旧契约)
        t2 = ts.register_hash('admin', 'pro', hash_key(raw),
                              allow_reserved=True, is_admin=True)
        assert t2.is_admin is True
        assert ts.revoke('admin') is True  # 保留名可撤销
        assert ts.authenticate(raw) is None
        assert ts.revoke('system') is False  # 不存在哨兵名无副作用
        with pytest.raises(ValueError):
            ts.rotate('system')
        with pytest.raises(ValueError):
            ts.create('admin', 'free')  # 创建仍禁保留名
    ts = TenantStore()
    t, _ = ts.create('u1', 'pro')
    ts._by_hash[t.key_hash].is_admin = True
    ts._by_hash[t.key_hash].usage = {'2027-01': 5}
    t2, _ = ts.rotate('u1')
    assert (t2.is_admin, t2.plan, t2.usage) == (True, 'pro', {'2027-01': 5})
    t3, _ = ts.create('u1')  # 重建默认 free 不静默降级
    assert t3.plan == 'pro' and t3.is_admin is True


def test_advanced_search_zero_bound_and_disclosure_binding(qtbot=None):
    import os
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from gui.dialogs.advanced_search_dialog import (
        AdvancedSearchDialog, SearchWorker)
    w = SearchWorker({'price_max': 0})
    stock = {'code': '1', 'name': 'x', 'market': 'm', 'industry': 'i',
             'price': 10, 'market_cap': 1, 'volume': 1, 'turnover_rate': 1}
    assert w._matches_criteria(stock) is False  # 显式 0 上限生效
    assert w._matches_criteria({**stock, 'price': 0}) is True

    class Svc:
        last_advanced_search_error = None
        def perform_advanced_search(self, c):
            self.c = c
            return []
    d = AdvancedSearchDialog(stock_service=Svc())
    d.search_worker = SearchWorker({})
    d.search_worker.partial_disclosure = 'OLD'
    d._search_generation = 1
    d._perform_real_search({'price_max': 0, 'turnover_max': 0})
    assert d.stock_service.c['max_price'] == 0
    assert d.stock_service.c['max_turnover'] == 0
    assert 'OLD' not in d.result_label.text()
    # 旧代次结果不覆盖
    d._on_search_completed([stock], generation=0,
                           partial_disclosure='OLD')
    assert d.result_table.rowCount() == 0
    d.close()


def test_sentiment_config_strict_types():
    from plugins.sentiment_data_sources.config_base import (
        validate_number_range, validate_str_list)
    assert validate_number_range("70", 0, 100)[0] is False
    assert validate_number_range(True, 0, 100)[0] is False
    assert validate_number_range(70, 0, 100)[0] is True
    assert validate_str_list("stock")[0] is False
    from plugins.sentiment_data_sources.exorde_sentiment_plugin import (
        ExordeSentimentPlugin)
    p = ExordeSentimentPlugin()
    assert p.validate_config({'topics': 'stock',
                              'primary_emotions': ['joy']})[0] is False
    assert p.validate_config({'topics': ['stock market'],
                              'primary_emotions': 'joy'})[0] is False
    assert p.validate_config({'emotion_threshold': '0.3',
                              'primary_emotions': ['joy']})[0] is False
    assert p.validate_config(p.get_default_config())[0] is True


def test_data_quality_freshness_candidate_timestamp_ms_dup():
    import pandas as pd
    from data.data_loader import generate_quality_report, validate_stock_data
    base = {'open': [10, 10], 'high': [11, 11], 'low': [9, 9],
            'close': [10, 10], 'volume': [100, 100]}
    stale = pd.DataFrame({**base, 'date': ['2020-01-02', '2020-01-03']})
    r = generate_quality_report(stale)
    assert r['freshness']['stale'] is True and r['quality_score'] <= 59
    assert r['is_valid'] is False
    now = pd.Timestamp.now().normalize()
    fresh = pd.DataFrame({**base, 'candidate': ['x', 'y'],
                          'date': [now - pd.Timedelta(days=1), now]})
    r2 = generate_quality_report(fresh)
    assert 'candidate' not in r2['time_columns_checked']
    assert r2['freshness']['stale'] is False and r2['quality_score'] == 100
    ms = pd.DataFrame({**base, 'timestamp_ms': [
        int((now - pd.Timedelta(days=1)).timestamp() * 1000),
        int(now.timestamp() * 1000)]})
    r3 = generate_quality_report(ms)
    assert r3['freshness']['age_days'] < 2  # 按 ms 解析,不是 1970
    assert not any('1970' in str(e) for e in r3['errors'])
    dup = pd.DataFrame(
        [[10, 11, 9, 10, 100, str(now.date()), 10],
         [10, 11, 9, 10, 100, str(now.date()), 10]],
        columns=['open', 'high', 'low', 'close', 'volume', 'date', 'close'])
    r4 = generate_quality_report(dup)  # 不崩
    assert r4['duplicate_columns'] == ['close'] and r4['is_valid'] is False
    assert validate_stock_data(dup).is_valid is False


def test_selector_predict_degraded_on_return_value():
    import numpy as np
    from core.ai.intelligent_selection.intelligent_selector import (
        IntelligentModelSelector, PredictionArray)
    sel = IntelligentModelSelector.__new__(IntelligentModelSelector)

    class M:
        def predict(self, X):
            return np.ones(len(X))
    sel.initialized_models = {'m': M()}
    out = sel.predict(np.array([[np.nan, 1.0]]))
    assert isinstance(out, PredictionArray) and isinstance(out, np.ndarray)
    assert out.degraded is True
    assert 'nonfinite_input_zero_filled' in out.degraded_reasons
    out2 = sel.predict(np.array([[1.0, 2.0]]))
    assert out2.degraded is False and out2.degraded_reasons == ()


def test_base_sentiment_plugin_variants_distinguished():
    import warnings
    from plugins.sentiment_data_sources.base_sentiment_plugin import (
        BaseSentimentPlugin as Canonical)
    from plugins.sentiment_data_source_interface import (
        BaseSentimentPlugin as Legacy,
        InterfaceBaseSentimentPlugin)
    assert Canonical is not Legacy
    assert Legacy is InterfaceBaseSentimentPlugin
    assert Canonical._sentiment_base_variant == 'configurable_canonical'
    assert Legacy._sentiment_base_variant == 'interface_legacy'
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        class _Stub(Legacy):
            pass
    assert any(issubclass(w.category, DeprecationWarning) for w in caught)
