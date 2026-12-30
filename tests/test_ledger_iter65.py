import os, sys
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, '.')
import pandas as pd
import pytest
from types import SimpleNamespace


def test_dividend_interface_failure_not_factor_one():
    from core.services.dividend_data_service import DividendDataService
    svc = DividendDataService.__new__(DividendDataService)
    svc._memory_cache = {}; svc._memory_cache_time = {}
    svc._errors = {}; svc._incomplete = {}; svc.last_error = None
    svc._akshare = SimpleNamespace(
        stock_dividend_cnftp=lambda symbol: (_ for _ in ()).throw(RuntimeError('net down')))
    assert svc.get_dividend_data('600519') == []
    assert svc._symbol_error('600519')
    with pytest.raises(RuntimeError):
        svc.get_adjustment_factor('600519', '2026-01-01', '2026-01-05')
    with pytest.raises(RuntimeError):
        svc.calculate_forward_adjustment(pd.Series([10.0]), '600519')


def test_dividend_partial_rows_incomplete():
    from core.services.dividend_data_service import DividendDataService
    svc = DividendDataService.__new__(DividendDataService)
    svc._memory_cache = {}; svc._memory_cache_time = {}
    svc._errors = {}; svc._incomplete = {}; svc.last_error = None
    df = pd.DataFrame([
        {'公告日期': '2025-01-01', '分红送转日期': '2025-06-01', '每股现金分红': 1.0,
         '每股送股比例': 0, '每股转增比例': 0, '拆股比例': 0, '送转股比例': 0},
        {'公告日期': '2025-01-02', '分红送转日期': '2025-06-02', '每股现金分红': 'bad',
         '每股送股比例': 0, '每股转增比例': 0, '拆股比例': 0, '送转股比例': 0},
    ])
    svc._akshare = SimpleNamespace(stock_dividend_cnftp=lambda symbol: df)
    events = svc.get_dividend_data('600519')
    assert len(events) == 1 and svc._incomplete.get('600519')
    assert '600519' not in svc._memory_cache


def test_alert_rules_db_failure_raises_not_empty(tmp_path):
    from db.models.alert_config_models import AlertConfigDatabase
    db = AlertConfigDatabase.__new__(AlertConfigDatabase)
    db.db_path = str(tmp_path / 'nope' / 'x.db')
    for fn in (db.load_alert_rules, db.load_notification_config,
               db.load_alert_history, db.load_risk_history):
        with pytest.raises(Exception):
            fn()


def test_plugin_db_failure_raises_not_empty(tmp_path):
    from db.models.plugin_models import PluginDatabaseManager
    mgr = PluginDatabaseManager.__new__(PluginDatabaseManager)
    class BadDB:
        def get_connection(self):
            raise RuntimeError('db down')
    mgr.db = BadDB()
    for fn in (lambda: mgr.get_all_plugins(), lambda: mgr.get_plugin_status('x')):
        with pytest.raises(RuntimeError):
            fn()


def test_distributed_missing_stock_code_fails():
    from core.services.distributed_service import DistributedTaskScheduler
    svc = DistributedTaskScheduler.__new__(DistributedTaskScheduler)
    task = SimpleNamespace(task_data={})
    node = SimpleNamespace(node_id='n1')
    r = svc._execute_analysis_task(task, node)
    assert r['status'] == 'failed' and 'stock_code' in r['error']
    r2 = svc._execute_backtest_task(task, node)
    assert r2['status'] == 'failed'


def test_batch_indicator_unknown_raises():
    from core.unified_indicator_service import UnifiedIndicatorService
    svc = UnifiedIndicatorService.__new__(UnifiedIndicatorService)
    svc.get_indicator = lambda name: None
    df = pd.DataFrame({'close': [1.0, 2.0, 3.0]})
    with pytest.raises(RuntimeError, match='NOPE_XYZ'):
        svc.batch_calculate_indicators([('NOPE_XYZ', {})], df)


def test_intelligent_cache_empty_rejected_and_ttl_promotion(tmp_path):
    from core.advanced_optimization.cache.intelligent_cache import L1MemoryCache, L2DiskCache, _is_empty_value
    assert _is_empty_value(None) and _is_empty_value(pd.DataFrame()) and _is_empty_value({})
    l1 = L1MemoryCache()
    assert l1.set('k', None) is False and l1.get('k') is None
    l2 = L2DiskCache(cache_dir=str(tmp_path / 'l2'))
    assert l2.set('e', pd.DataFrame()) is False
    assert l2.set('v', {'a': 1}, ttl_seconds=100) is True
    assert l2.get('v') == {'a': 1}
    assert 0 < l2._last_remaining <= 100


def test_lifecycle_terminal_no_revive_and_duplicate():
    from core.strategy.lifecycle_manager import StrategyLifecycleManager, LifecycleStage
    m = StrategyLifecycleManager()
    strat = SimpleNamespace(name='s1', get_parameters_dict=lambda: {}, metadata={})
    assert m.register_strategy_instance(strat) is True
    assert m.register_strategy_instance(strat) is False
    assert m._lifecycle_stats['total_instances'] == 1
    assert m.update_strategy_stage('s1', LifecycleStage.RUNNING, success=False) is False
    assert m.update_strategy_stage('s1', LifecycleStage.TERMINATED, success=True) is True
    assert m.update_strategy_stage('s1', LifecycleStage.RUNNING, success=True) is False


def test_task_scheduler_invalid_cron_raises():
    from core.services.task_scheduler import TaskScheduler
    ts = TaskScheduler.__new__(TaskScheduler)
    for bad in ('99 99 99 99 99', 'not cron', '* * * *'):
        with pytest.raises(Exception):
            ts._calculate_next_cron_execution(bad)


def test_incremental_invalid_time_rejected():
    from core.services.incremental_update_scheduler import IncrementalUpdateScheduler, ScheduleType
    sch = IncrementalUpdateScheduler.__new__(IncrementalUpdateScheduler)
    sch.tasks = {}
    with pytest.raises(Exception):
        sch.create_scheduled_task(name='t', symbols=['000001'], schedule_time='25:99',
                                  schedule_days=['monday'], schedule_type=ScheduleType.WEEKLY)
    assert sch.tasks == {}


def test_registry_tombstone_no_revive():
    from core.strategy.strategy_registry import StrategyRegistry
    reg = StrategyRegistry.__new__(StrategyRegistry)
    import threading
    from loguru import logger
    reg.logger = logger; reg._lock = threading.RLock()
    reg._strategies = {'s1': object}; reg._metadata = {'s1': {}}
    reg._tombstones = set(); reg.database_service = None
    reg._ensure_database_service = lambda: None
    reg._notify_listeners = lambda *a: None
    assert reg.unregister('s1') is True
    assert 's1' in reg._tombstones
    assert reg.get_strategy_class('s1') is None


def test_indicator_combination_import_empty_rejected(tmp_path):
    from core.indicator_combination_manager import IndicatorCombinationManager
    mgr = IndicatorCombinationManager.__new__(IndicatorCombinationManager)
    mgr.combinations = {}
    f = tmp_path / 'empty.json'; f.write_text('{}')
    assert mgr.import_combinations(str(f)) is False
