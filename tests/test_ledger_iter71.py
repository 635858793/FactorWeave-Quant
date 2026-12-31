"""iter71: except-False非诚实fail-closed + 缓存键错配/假健康回归。"""
import threading
from types import SimpleNamespace

import pandas as pd
import pytest


def test_cross_asset_cache_key_includes_filters_sort_agg():
    from core.cross_asset_query_engine import (
        AggregationType, CrossAssetQueryEngine, CrossAssetQueryRequest,
        DataType, QueryAggregation, QueryFilter, QuerySort, QueryType)
    eng = CrossAssetQueryEngine.__new__(CrossAssetQueryEngine)
    base = dict(query_type=QueryType.SINGLE_ASSET, data_type=DataType.HISTORICAL_KLINE,
                symbols=['600519'])
    k1 = eng._generate_cache_key(CrossAssetQueryRequest(**base))
    k2 = eng._generate_cache_key(CrossAssetQueryRequest(
        **base, filters=[QueryFilter('close', '>', 100)]))
    k3 = eng._generate_cache_key(CrossAssetQueryRequest(
        **base, sort_by=[QuerySort('close')]))
    k4 = eng._generate_cache_key(CrossAssetQueryRequest(
        **base, aggregations=[QueryAggregation('close', AggregationType.AVG)],
        group_by=['symbol'], distinct=True))
    assert len({k1, k2, k3, k4}) == 4  # 不同条件不得命中错配缓存
    assert k1 == eng._generate_cache_key(CrossAssetQueryRequest(**base))


def test_quality_rules_deepcopy_no_permanent_relax():
    from core.services.unified_data_quality_monitor import QualityRuleEngine
    eng = QualityRuleEngine()
    rules = eng.get_rules('kline')
    orig = rules.get('completeness_threshold')
    rules.update({'completeness_threshold': 0.0})
    rules['required_columns'].append('__polluted__')
    fresh = eng.get_rules('kline')
    assert fresh.get('completeness_threshold') == orig
    assert '__polluted__' not in fresh['required_columns']


def test_lifecycle_cancelled_exception_no_retry():
    from core.services.lifecycle_service import (
        ExecutionTask, LifecycleService, TaskStatus)
    mgr = LifecycleService.__new__(LifecycleService)
    mgr._tasks_lock = threading.Lock()
    mgr._execution_lock = threading.Lock()
    mgr._task_queue = []
    mgr._running_tasks = {}
    from core.services.lifecycle_service import TaskPriority
    task = ExecutionTask(task_id='t1', name='t', priority=TaskPriority.NORMAL,
                         task_function=lambda: 1 / 0, max_retries=3)
    task.cancel_requested = True
    mgr._call_with_timeout = lambda t: (_ for _ in ()).throw(RuntimeError('boom'))
    assert mgr._run_task(task) is None
    assert task.status == TaskStatus.CANCELLED  # 取消后异常不重试复活
    assert mgr._task_queue == []


def test_lifecycle_initialize_false_not_running_and_restart_stop_gate():
    from core.services.lifecycle_service import (
        ManagedService, LifecycleService, ServiceLifecycleState)

    class Bad:
        def initialize(self):
            return False

    mgr = LifecycleService.__new__(LifecycleService)
    ms = ManagedService(service_type=Bad, service_name='Bad')
    mgr._managed_services = {'Bad': ms}
    assert mgr._start_service('Bad') is False
    assert ms.state == ServiceLifecycleState.ERROR
    mgr._stop_service = lambda name: False
    assert mgr._restart_service('Bad') is False  # 停止未确认禁止重启


def test_data_router_cache_available_unknown_and_key_dates():
    from datetime import date
    from core.data_router import DataRequest, DataRouter, DataType
    r = DataRouter.__new__(DataRouter)
    req = DataRequest(symbol='600519', data_type=DataType.HISTORICAL_KLINE,
                      end_date=date(2020, 1, 1))
    assert r._check_cache_availability(req) is None  # 未探测不冒充可用
    req2 = DataRequest(symbol='600519', data_type=DataType.HISTORICAL_KLINE,
                       end_date=date(2021, 1, 1))
    assert r._generate_cache_key(req) != r._generate_cache_key(req2)


def test_task_status_persistence_disabled_and_rollback(tmp_path):
    from core.importdata.task_status_manager import TaskStatus, TaskStatusManager
    mgr = TaskStatusManager(db_path=str(tmp_path / 't.db'),
                            enable_persistence=False)
    assert mgr.create_task('a') is True
    for st in (TaskStatus.PENDING, TaskStatus.INITIALIZING, TaskStatus.RUNNING,
               TaskStatus.COMPLETING):
        assert mgr.update_status('a', st) is True  # 禁用持久化不恒失败
    mgr.enable_persistence = True
    mgr._save_task_to_db = lambda info: False
    assert mgr.update_status('a', TaskStatus.COMPLETED) is False
    assert mgr.get_task_status('a').status == TaskStatus.COMPLETING  # 回滚
    assert mgr.create_task('b') is False
    assert mgr.get_task_status('b') is None


def test_progress_terminal_persist_fail_rollback():
    from core.services.progress_persistence_manager import (
        ProgressPersistenceManager, ProgressStatus, TaskProgress)
    mgr = ProgressPersistenceManager.__new__(ProgressPersistenceManager)
    prog = TaskProgress(task_id='p1', task_name='p', task_type='t',
                        created_at='', updated_at='',
                        status=ProgressStatus.RUNNING, total_items=10,
                        processed_items=10, failed_items=0, skipped_items=0,
                        progress_percentage=50.0, current_phase='x',
                        current_item='')
    mgr.active_progress = {'p1': prog}
    mgr.save_progress = lambda tid: False
    assert mgr.cancel_task('p1') is False
    assert mgr.active_progress['p1'].status == ProgressStatus.RUNNING
    assert mgr.complete_task('p1', success=True) is False
    assert mgr.active_progress['p1'].status == ProgressStatus.RUNNING


def test_feature_config_save_fail_rollback():
    from core.services.feature_control_service import FeatureControlService
    svc = FeatureControlService.__new__(FeatureControlService)
    feat = SimpleNamespace(config={'a': 1}, last_updated=123.0,
                           require_restart=False)
    svc.features = {'f': feat}
    svc._save_feature_configs = lambda: False
    import logging
    svc.logger = logging.getLogger('t')
    assert svc.update_feature_config('f', {'a': 2}) is False
    assert feat.config == {'a': 1} and feat.last_updated == 123.0


def test_external_alert_unregister_persist_first():
    from core.services.external_alert_channels_service import ExternalAlertManager
    mgr = ExternalAlertManager()
    ch = SimpleNamespace(get_channel_name=lambda: 'email',
                         is_available=lambda: True)
    mgr._channels = [ch]
    mgr._channel_configs = {'email': {'x': 1}}
    mgr._config_persistence = SimpleNamespace(
        delete_channel_config=lambda t: False,
        save_channel_config=lambda t, c: False)
    assert mgr.unregister_channel('email') is False
    assert mgr._channels == [ch] and 'email' in mgr._channel_configs  # 不复活不一致
    assert mgr.register_channel(ch, {'x': 1}) is False
    assert len(mgr._channels) == 1


def test_analysis_indicator_disabled_refused():
    from core.services.analysis_service import (
        AnalysisService, IndicatorConfig, IndicatorType)
    svc = AnalysisService.__new__(AnalysisService)
    svc._indicators = {'i1': IndicatorConfig(
        indicator_id='i1', name='x', indicator_type=IndicatorType.TREND,
        enabled=False)}
    svc._get_market_data = lambda *a: pytest.fail('禁用指标不得取数计算')
    assert svc.calculate_indicator('i1', '600519') == []
    assert 'disabled' in svc.last_calculate_error


def test_news_no_data_sentiment_none_no_neutral_advice():
    import asyncio
    from core.agents.news_agent import NewsAnalysisAgent
    agent = NewsAnalysisAgent.__new__(NewsAnalysisAgent)
    out = asyncio.run(agent._analyze_news_content([], '600519'))
    assert out['status'] == 'degraded'
    assert out['analysis_result'].sentiment_score is None
    assert '未评估' in out['analysis_result'].recommendations[0]


def test_memory_efficiency_exception_none_not_full():
    from core.advanced_optimization.performance.memory_monitor import MemoryMonitor
    mon = MemoryMonitor.__new__(MemoryMonitor)
    mon.stats = {'error_count': 0}
    mon.metrics_history = []
    mon.memory_metrics = SimpleNamespace(
        system_memory_usage_percent='bad', process_memory_percent=0.1)
    out = mon.collect_memory_efficiency_metrics()
    assert out['memory_efficiency'] is None
    assert out['memory_pressure_level'] is None


def test_order_persist_pending_registry():
    from core.trading.order_executor import OrderExecutor
    from core.trading.order_models import OrderStatus
    ex = OrderExecutor.__new__(OrderExecutor)
    order = SimpleNamespace(order_id='o1', order_status=OrderStatus.SUBMITTED,
                            metadata={})
    ex.repository = SimpleNamespace(update_order=lambda o: False)
    assert ex._persist_order(order) is False
    assert 'o1' in ex._persist_pending_orders
    assert order.metadata['persist_pending'] is True
    ex.repository = SimpleNamespace(update_order=lambda o: True)
    assert ex.retry_persist_pending() == {'o1': True}
    assert ex._persist_pending_orders == {}
    assert 'persist_pending' not in order.metadata


def test_modify_order_partial_structured():
    from core.trading.order_service import OrderService
    from core.trading.order_executor import ExecutionResult, ExecutionStatus
    svc = OrderService.__new__(OrderService)
    svc._get_order_lock = lambda oid: threading.RLock()
    svc._cleanup_order_lock = lambda oid: None
    order = SimpleNamespace(order_id='old', is_completed=False,
                            order_status=SimpleNamespace(value='submitted'),
                            order_price=10.0, order_quantity=100,
                            strategy_id='s', asset_type='stock_a',
                            stock_code='600519', order_type='buy',
                            order_category='limit', stop_price=None,
                            user_id='u', account_id='a', tags=[],
                            metadata={})
    # PARTIALLY_FILLED 比较需要枚举, 用真实枚举替换
    from core.trading.order_models import OrderStatus
    order.order_status = OrderStatus.SUBMITTED
    svc.repository = SimpleNamespace(get_order=lambda oid: order)
    svc.cancel_order = lambda oid: ExecutionResult(
        order_id=oid, status=ExecutionStatus.SUCCESS, message='ok')
    svc.create_order = lambda req: None  # 旧单已撤后建新单失败
    out = svc.modify_order_detailed('old', new_price=11.0)
    assert out['success'] is False and out['partial'] is True
    assert out['old_cancelled'] is True and '勿重试' in out['error']
