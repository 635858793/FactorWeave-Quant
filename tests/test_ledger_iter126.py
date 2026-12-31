"""迭代126行为回归:XTP表面门/质量量毒化/分布式校验/Network缓存熔断/PIT身份。"""
import math
from types import SimpleNamespace


def test_quality_inf_volume_and_backfill_string():
    import pandas as pd
    from core.risk.data_quality_monitor import DataQualityMonitor
    m = DataQualityMonitor.__new__(DataQualityMonitor)
    m.thresholds = SimpleNamespace(timeliness_critical=3600)
    import logging; m.logger = logging.getLogger(__name__)
    df = pd.DataFrame({'open':[1.],'high':[1.],'low':[1.],'close':[1.],'volume':[math.inf]})
    assert m._assess_validity(df, 'kline') < 1.0
    df2 = pd.DataFrame({'date':['2020-01-01']})
    # backfill="false" 不得进入回填未评估路径
    assert m._assess_timeliness(df2, {'backfill':'false'}) == 0.0


def test_distributed_add_node_validation_and_heartbeat_atomic():
    from core.services.distributed_service import DistributedTaskScheduler, NodeInfo
    s = DistributedTaskScheduler.__new__(DistributedTaskScheduler)
    import threading; s.nodes={}; s._lock=threading.RLock(); s._probe_inflight=set()
    bad = NodeInfo(node_id='n1', ip_address='1.2.3.4', port=8000, task_count=-5)
    assert s.add_node(node=bad) is False and not s.nodes
    good = NodeInfo(node_id='n1', ip_address='1.2.3.4', port=8000)
    assert s.add_node(node=good) is True
    good.ip_address='9.9.9.9'
    assert s.nodes['n1'].ip_address=='1.2.3.4'  # 深拷贝防活引用
    assert s.node_heartbeat({'node_id':'n1','host':'5.5.5.5','port':'bad'}) is False
    assert s.nodes['n1'].ip_address=='1.2.3.4'  # 原子:校验失败不改host


def test_distributed_requirements_validation():
    from core.services.distributed_service import DistributedService, NodeInfo
    s = DistributedService.__new__(DistributedService)
    n = NodeInfo(node_id='n', ip_address='1.1.1.1', port=1)
    assert s._filter_nodes_by_requirements([n], {'cpu_required': float('nan')}) == []
    assert s._filter_nodes_by_requirements([n], {'capabilities':'data_import'}) == []
    # 资源未知(0)不当不足过滤
    assert s._filter_nodes_by_requirements([n], {'cpu_required':2,'memory_required':1}) == [n]
    n.task_count=-1
    assert s._calculate_node_score(n, {}) == float('inf')


def test_circuit_half_open_single_lease():
    from core.services.network_service import CircuitBreaker, CircuitBreakerConfig, CircuitState
    import time
    cb = CircuitBreaker(CircuitBreakerConfig(recovery_timeout=0.01))
    cb.state=CircuitState.OPEN; cb.last_failure_time=time.time()-10
    assert cb.can_execute() is True
    assert cb.can_execute() is False  # 半开单飞
    cb.record_success()
    assert cb.can_execute() is True


def test_fundamental_standardize_identity():
    from core.services.fundamental_data_manager import FundamentalDataManager
    out = FundamentalDataManager._standardize_fundamental(
        {'symbol':'000001','report_date':'20241231','roe':'12.5','x':'nan'}, None, 'p')
    assert out['symbol']=='000001' and out['report_date']=='20241231'
    assert out['roe']==12.5 and out['x']=='nan'


def test_order_cache_first_set_poison():
    from core.trading.order_cache import OrderCache
    c = OrderCache()
    o = SimpleNamespace(order_id='o1', asset_type='stock', account_id='A',
        order_status='pending', filled_quantity=0, order_quantity=100,
        order_price=float('nan'), filled_price=None, stock_code='600519', metadata={})
    assert c.set(o) is False
    assert c.get('o1') is None


def test_bridge_cancel_specified_missing_no_broadcast():
    import asyncio
    from core.services.distributed_http_bridge import DistributedHTTPBridge
    b = DistributedHTTPBridge.__new__(DistributedHTTPBridge)
    b.available_nodes={'other':{'node_id':'other','host':'1.1.1.1','port':80}}
    b.http_client=object()
    r = asyncio.run(b.cancel_task('t1', node_id='missing'))
    assert r['cancelled'] is False


def test_compliance_limit_clamp_and_cleanup_guard():
    from core.risk.compliance_audit_logger import ComplianceAuditLogger
    import pytest
    logger = ComplianceAuditLogger.__new__(ComplianceAuditLogger)
    logger.retention_days=365
    with pytest.raises(ValueError):
        logger.cleanup_old_records(older_than_days=-1)
