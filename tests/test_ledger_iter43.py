"""迭代43: cancel假停/远程取消/假健康/无数据中性/质量吞错/hybrid竞态。"""
import asyncio, time
import pandas as pd
import pytest


def test_node_executor_cancel_queued_and_terminal():
    from distributed_node.task_executor import TaskExecutor
    from distributed_node.api.models import TaskType
    async def run():
        ex = TaskExecutor()
        ex.enqueue_task('q1', TaskType.CUSTOM, {'x': 1})
        r = ex.cancel_task('q1')
        assert r['cancelled'] and r['status'] == 'cancelled' and r['confirmed']
        assert ex.get_task_status('q1').status.value == 'cancelled'
        r2 = ex.cancel_task('q1')
        assert not r2['cancelled']  # 终态不报成功
        assert ex.cancel_task('nope')['status'] == 'not_found'
        ex.stop_scheduler()
    asyncio.run(run())


def test_node_executor_cancel_running_cancelling():
    from distributed_node.task_executor import TaskExecutor
    from distributed_node.api.models import TaskType
    async def run():
        ex = TaskExecutor()
        async def slow(task_id, task_data):
            await asyncio.sleep(30)
            return {'status': 'completed'}
        ex._execute_custom = slow
        fut = asyncio.get_running_loop().create_future()
        ex.enqueue_task('r1', TaskType.CUSTOM, {}, future=fut)
        await asyncio.sleep(0.2)
        r = ex.cancel_task('r1')
        assert r['status'] == 'cancelling' and not r['confirmed']
        result = await asyncio.wait_for(fut, timeout=5)
        assert result.status.value == 'cancelled'
        ex.stop_scheduler()
    asyncio.run(run())


def test_training_cancel_not_overwritten_by_progress():
    from core.services.model_training_service import ModelTrainingService, TrainingTaskStatus
    svc = ModelTrainingService.__new__(ModelTrainingService)
    import threading
    svc._task_lock = threading.RLock()
    svc._training_tasks = {'t1': {'status': 'training', 'progress': 10,
                                  'started_at': 'x', 'cancel_requested': True}}
    svc._save_task_to_database = lambda task: None
    class _Bus:
        def publish(self, *a, **k): pass
    svc._event_bus = _Bus()
    svc.update_task_status('t1', TrainingTaskStatus.TRAINING, progress=50)
    assert svc._training_tasks['t1']['status'] == 'cancelled'
    svc.update_task_status('t1', TrainingTaskStatus.COMPLETED, progress=100)
    assert svc._training_tasks['t1']['status'] == 'cancelled'  # 终态不可覆盖


def test_scheduler_running_cancel_no_reschedule():
    from core.services.task_scheduler import TaskScheduler, ScheduledTask, TaskType, TaskStatus
    svc = TaskScheduler.__new__(TaskScheduler)
    svc.tasks = {}; svc.task_timers = {}
    svc._save_tasks = lambda: None
    class _Sig:
        def emit(self, *a): pass
    svc.task_cancelled = _Sig()
    task = ScheduledTask(task_id='s1', name='n', task_type=TaskType.INTERVAL,
                         task_function='f', task_data={}, interval_seconds=60,
                         status=TaskStatus.RUNNING)
    svc.tasks['s1'] = task
    assert svc.cancel_task('s1') is True
    assert task.status == TaskStatus.RUNNING and task.cancel_requested
    svc._calculate_next_execution(task)
    assert task.status == TaskStatus.CANCELLED and task.next_execution_at is None
    assert svc.cancel_task('s1') is False  # 终态


def test_crypto_all_fail_no_zero_price_no_healthy():
    from plugins.data_sources.crypto.crypto_universal_plugin import CryptoUniversalPlugin
    p = CryptoUniversalPlugin.__new__(CryptoUniversalPlugin)
    import logging
    p.logger = logging.getLogger('t'); p.major_symbols = ['BTC/USDT']
    p._select_exchange = lambda a, b: 'binance'
    def boom(ex, sym): raise RuntimeError('down')
    p._fetch_price_from_exchange = boom
    health = {}
    p._update_exchange_health = lambda ex, success: health.update(success=success)
    df = p.get_real_time_price(['BTC/USDT'])
    assert df.iloc[0]['price'] is None or pd.isna(df.iloc[0]['price'])
    assert health['success'] is False


def test_sentiment_no_data_unknown_not_neutral():
    from core.agents.sentiment_agent import SentimentAnalysisAgent
    a = SentimentAnalysisAgent.__new__(SentimentAnalysisAgent)
    raw = {k: {'sentiment_distribution': {'positive': 0.0, 'negative': 0.0, 'neutral': 0.0}}
           for k in ('news', 'social', 'forum', 'analyst')}
    score = a._calculate_sentiment_score({'raw_data': raw}, {})
    assert score is None
    assert a._classify_sentiment_type(score) == 'UNKNOWN'
    assert a._calculate_confidence({'raw_data': raw}, {}) == 0.0
    assert a._generate_sentiment_recommendation(score, 0.0)['action'] == 'UNKNOWN'


def test_quality_garbage_date_not_full_score():
    from core.services.unified_data_quality_monitor import UnifiedDataQualityMonitor
    m = UnifiedDataQualityMonitor.__new__(UnifiedDataQualityMonitor)
    df = pd.DataFrame({'date': ['garbage', 'also-bad', 'nope'], 'close': [1, 2, 3]})
    r = m._check_consistency(df, {}, 'kline')
    assert r.score == 0.0 and not r.passed


def test_data_validator_unparseable_date_invalid():
    from core.data_validator import DataValidator
    v = DataValidator.__new__(DataValidator)
    errors, warnings = [], []
    score = v._validate_timeseries(pd.DataFrame({'date': ['x', 'y']}), errors, warnings)
    assert score == 0.0 and errors


def test_hybrid_unknown_fast_and_stored_race():
    from core.services.hybrid_recommendation_engine import HybridRecommendationEngine
    eng = HybridRecommendationEngine.__new__(HybridRecommendationEngine)
    eng._results = {}; eng.pending_requests = {}
    t0 = time.time()
    out = asyncio.run(eng.get_recommendation_by_request_id('unknown-id', timeout=30))
    assert out is None and time.time() - t0 < 2  # 不干等30s
    # 完成结果已存但 pending 已清: 复查路径取到
    eng.pending_requests = {'r1': {'owner_id': None, 'created': time.time()}}
    eng._results = {'r1': {'owner_id': None, 'expires': time.time() + 600,
                           'result': {'user_id': 'u', 'recommendations': [{'a': 1}],
                                      'processing_time': 0.1, 'timestamp': None}}}
    class _Bus:
        def subscribe(self, *a): pass
        def unsubscribe(self, *a): pass
    eng._event_bus = _Bus()
    out = asyncio.run(eng.get_recommendation_by_request_id('r1', timeout=5))
    assert out['recommendations'] == [{'a': 1}]
