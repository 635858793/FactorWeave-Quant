import os, sys, threading
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, '.')
import pandas as pd
from datetime import datetime, timedelta


def test_stamp_partial_not_washed_and_hourly_stale():
    from core.services.unified_data_manager import UnifiedDataManager as U
    df = pd.DataFrame({'datetime': [datetime.now() - timedelta(days=3)], 'close': [1.0]})
    df.attrs['partial'] = True
    U._stamp_kdata_attrs(df, 1, '60min')
    assert df.attrs['partial'] is True
    assert df.attrs['stale'] is True  # 小时线3天前陈旧
    df2 = pd.DataFrame({'close': [1.0]}, index=pd.DatetimeIndex([datetime.now()]))
    U._stamp_kdata_attrs(df2, 1, 'D')
    assert df2.attrs['stale'] is False and df2.attrs['as_of']


def test_repository_update_no_fake_persist():
    from core.data.repository import StockRepository
    import logging
    r = StockRepository.__new__(StockRepository)
    r.logger = logging.getLogger('t'); r._stock_cache = {'600519': object()}
    r.data_manager = object()  # 无update_stock
    assert r.update_stock('600519', {'name': 'x'}) is False
    class DM:
        def update_stock(self, c, d): return False
    r.data_manager = DM()
    assert r.update_stock('600519', {'name': 'x'}) is False
    class DM2:
        def update_stock(self, c, d): return True
    r.data_manager = DM2()
    assert r.update_stock('600519', {}) is True


def test_stock_list_attrs_propagated():
    from core.data.repository import StockRepository
    import logging
    r = StockRepository.__new__(StockRepository)
    r.logger = logging.getLogger('t'); r.last_stock_list_error = None
    r.is_connected = lambda: True
    empty = pd.DataFrame(columns=['code']); empty.attrs['error'] = 'source_failed'
    class DM:
        def get_stock_list(self, market=None): return empty
    r.data_manager = DM()
    assert r.get_stock_list() == [] and r.last_stock_list_error == 'source_failed'


def test_maintenance_cancel_not_revive():
    from core.database_maintenance_engine import (DatabaseMaintenanceEngine,
        MaintenanceStatus, MaintenanceTaskType)
    e = DatabaseMaintenanceEngine.__new__(DatabaseMaintenanceEngine)
    e._engine_lock = threading.RLock(); e._tasks = {}
    from concurrent.futures import ThreadPoolExecutor
    e.executor = ThreadPoolExecutor(max_workers=1)
    ran = []
    e._execute_task_internal = lambda task: ran.append(task.task_id)
    # 用真create? 直接构造task
    from core.database_maintenance_engine import MaintenanceTask
    t = MaintenanceTask(task_id='t1', task_type=MaintenanceTaskType.DATA_CLEANUP)
    e._tasks['t1'] = t
    assert e.execute_task('t1') is True
    assert t.status == MaintenanceStatus.RUNNING  # 提交即RUNNING,不可再提交
    assert e.execute_task('t1') is False
    t._future.result(timeout=5)
    # 已取消任务内部入口不执行
    t2 = MaintenanceTask(task_id='t2', task_type=MaintenanceTaskType.DATA_CLEANUP,
                         status=MaintenanceStatus.CANCELLED)
    # 真内部方法检查
    DatabaseMaintenanceEngine._execute_task_internal(e, t2)
    assert t2.status == MaintenanceStatus.CANCELLED
    e.executor.shutdown()


def test_quality_unknown_none():
    from core.data_quality_risk_manager import DataQualityRiskManager
    m = DataQualityRiskManager.__new__(DataQualityRiskManager)
    m.risk_stats = {"total_assessments": 0}; m.risk_history = {}
    stats = m.get_quality_statistics()
    assert all(v is None for v in stats.values())


def test_router_priority_written_and_no_connected():
    from core.data_source_router import DataSourceRouter, RoutingStrategy
    r = DataSourceRouter.__new__(DataSourceRouter)
    r.data_sources = {}; r.metrics = {}; r.circuit_breakers = {}
    r.routing_strategies = {}; r.asset_priorities = {}; r._lock = threading.RLock()
    r._health_check_thread = None
    r._start_health_check = lambda: None
    from core.data_source_router import CircuitBreakerConfig
    r.circuit_breaker_config = CircuitBreakerConfig()
    class Ad:
        plugin = object()
    assert r.register_data_source('s1', Ad(), priority=3, weight=2.0) is True
    assert r.routing_strategies[RoutingStrategy.PRIORITY].priorities['s1'] == 3
    assert r.routing_strategies[RoutingStrategy.WEIGHTED_ROUND_ROBIN].weights['s1'] == 2.0


def test_analysis_overview_not_fabricated():
    from core.business.analysis_manager import AnalysisManager
    import logging
    a = AnalysisManager.__new__(AnalysisManager)
    a.logger = logging.getLogger('t')
    r = a.get_market_overview()
    assert r['available'] is False and r['market_trend'] is None
    assert a._generate_recommendation([]) == ('unknown', 0.0)


def test_selection_partial_status_exists():
    from core.services.ai_selection_integration_service import SelectionStatus
    assert SelectionStatus.PARTIAL.value == 'partial'


def test_webgpu_heuristic_not_measured():
    from core.webgpu.enhanced_gpu_detection import GPULoadBalancer
    d = GPULoadBalancer.__new__(GPULoadBalancer)
    class Ad: name = 'x'; memory_mb = 8192; vendor = 'nvidia'
    d._check_webgpu_capability = lambda a: True
    r = d._run_gpu_benchmark(Ad())
    assert r['performance_score'] is None and r['measured'] is False
    assert r['heuristic_score'] > 0


def test_statistics_quality_none_zero_sample():
    from core.services.unified_data_manager import UnifiedDataManager as U
    u = U.__new__(U)
    u._stats = {'requests_total': 0, 'requests_completed': 0, 'requests_failed': 0,
                'cache_hits': 0, 'cache_misses': 0}
    u._registered_data_sources = {}; u._is_initialized = True
    u.tet_enabled = False; u._plugins_discovered = False
    u._active_requests = {}; u._pending_requests = {}; u._completed_requests = {}
    stats = u.get_statistics()
    assert stats['data_quality']['inconsistent_records'] is None
    assert stats['data_quality']['quality_score'] is None
    assert stats['data_sources']['available_sources'] is None
    assert stats['requests']['success_rate'] is None
