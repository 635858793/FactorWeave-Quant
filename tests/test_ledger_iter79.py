"""迭代79: progress语义/TET缓存键/join查活/面板键名/计数假0/监控落表 回归(真跑)。"""
import threading, time
import pytest


def test_tet_cache_key_source_plugin():
    from core.tet_data_pipeline import TETDataPipeline, StandardQuery
    from core.data_source_router import AssetType, DataType
    pipe = TETDataPipeline.__new__(TETDataPipeline)
    q1 = StandardQuery(symbol='600519', asset_type=AssetType.STOCK_A,
                       data_type=DataType.HISTORICAL_KLINE, source_plugin_id='a')
    q2 = StandardQuery(symbol='600519', asset_type=AssetType.STOCK_A,
                       data_type=DataType.HISTORICAL_KLINE, source_plugin_id='b')
    q3 = StandardQuery(symbol='600519', asset_type=AssetType.STOCK_A,
                       data_type=DataType.HISTORICAL_KLINE, source_plugin_id='a',
                       fallback_enabled=False)
    assert pipe._generate_cache_key(q1) != pipe._generate_cache_key(q2)
    assert pipe._generate_cache_key(q1) != pipe._generate_cache_key(q3)


def test_continuous_learning_failed_progress_not_full():
    from core.ai.continuous_learning_manager import ContinuousLearningManager
    import types
    m = ContinuousLearningManager.__new__(ContinuousLearningManager)
    m.version_manager = types.SimpleNamespace(get_best_version=lambda mid: None)
    task = types.SimpleNamespace(model_id='m', trigger=types.SimpleNamespace(value='t'),
                                 learning_mode=types.SimpleNamespace(value='x'), progress=0.3)
    r = m._compute_baseline_training(task)
    assert r['success'] is False and task.progress == 0.3


def test_incremental_fail_progress_not_100():
    from core.services.incremental_update_recorder import IncrementalUpdateRecorder
    import types
    rec = IncrementalUpdateRecorder.__new__(IncrementalUpdateRecorder)
    task = types.SimpleNamespace(status=None, completed_at=None, progress=42.0,
                                 error_messages={}, created_at=None,
                                 task_name='t', update_type=types.SimpleNamespace(value='daily'))
    from datetime import datetime
    task.created_at = datetime.now()
    rec._active_tasks = {'1': task}
    rec._save_to_history = lambda *a: None
    rec._save_active_task = lambda *a: None  # 迭代80终态落active表
    rec.event_bus = types.SimpleNamespace(publish=lambda e: setattr(rec, '_ev', e))
    assert rec.fail_task('1', 'boom') is True
    assert task.progress == 42.0 and rec._ev.progress == 42.0


def test_chart_renderer_stop_unconfirmed():
    from optimization.chart_renderer import ChartRenderer
    r = ChartRenderer.__new__(ChartRenderer)
    import queue
    r.render_queue = queue.Queue(); r.render_queue.put(object())
    r.is_running = True; r.worker_thread = None
    r.tasks_lock = threading.Lock(); r.current_tasks = {}
    assert r.stop() is False and r.is_running is True  # 队列未排空不假停止


def test_update_throttler_stop_ok():
    from optimization.update_throttler import UpdateThrottler
    t = UpdateThrottler()
    assert t.start() is True
    assert t.stop() is True
    assert t.stop() is True


def test_sentiment_failure_counts_none():
    import asyncio
    from core.agents.sentiment_agent import SentimentAnalysisAgent
    a = SentimentAnalysisAgent.__new__(SentimentAnalysisAgent)
    a._metrics = {'data_sources_status': {}}
    a._get_data_provider = lambda: (_ for _ in ()).throw(RuntimeError('x'))
    r = asyncio.run(a._fetch_news_sentiment('600519'))
    assert r['articles_count'] is None and r['assessed'] is False
    assert r['trending_score'] is None
    risks = a._identify_risk_factors({'raw_data': {'news': r}, 'sources': []})
    assert any('计数未知' in x for x in risks)


def test_hybrid_invalidate_error_minus1():
    import asyncio
    from core.services.hybrid_recommendation_engine import HybridRecommendationEngine
    e = HybridRecommendationEngine.__new__(HybridRecommendationEngine)
    class Bad:
        async def get_keys(self): raise RuntimeError('x')
    e.main_cache = Bad(); e.traditional_cache = e.bettafish_cache = e.fusion_cache = None
    assert asyncio.run(e._invalidate_cache_by_pattern('k')) == -1


def test_pattern_effectiveness_unevaluable():
    pytest.importorskip('PyQt5')
    import pandas as pd
    from gui.widgets.analysis_tabs.pattern_tab import PatternAnalysisTab
    tab = PatternAnalysisTab.__new__(PatternAnalysisTab)
    data = pd.DataFrame({'close': [10.0] * 10})
    tab.current_kdata = data
    patterns = [
        {'pattern_type': 'a', 'signal_type': 'buy', 'index': 0, 'confidence': 0.9},
        {'pattern_type': 'b', 'signal_type': 'buy', 'index': 9, 'confidence': 0.9},
        {'pattern_type': 'c', 'signal_type': 'weird', 'index': 0, 'confidence': 0.9},
    ]
    # first pattern price flat -> not successful but evaluable
    data2 = pd.DataFrame({'close': [10, 10, 10, 10, 10, 11, 11, 11, 11, 11]})
    tab.current_kdata = data2
    r = tab._calculate_pattern_effectiveness(patterns, data2)
    assert r['total_valid_patterns'] == 1 and r['unevaluable_count'] == 2
    assert r['success_rate'] == 1.0 and r['assessed'] is True
    r2 = tab._calculate_pattern_effectiveness([], data2)
    assert r2['success_rate'] is None and r2['assessed'] is False


def test_bettafish_health_recorded():
    from core.services.bettafish_monitoring_service import BettaFishMonitoringService
    s = BettaFishMonitoringService.__new__(BettaFishMonitoringService)
    import logging
    s.logger = logging.getLogger('t'); s.component_health = {}; s.active_alerts = {}
    s.monitoring_config = {}
    s._store_metric = lambda m: None
    s._check_all_components_sync()
    assert len(s.component_health) == 6
    m = s._collect_application_metrics()
    assert m['total_components'] == 6
    assert m['average_response_time'] is None
    assert m['total_error_rate'] is None


def test_gpu_dispose_fail_false():
    from core.services.gpu_acceleration_manager import GPUAccelerationManager
    import threading as th
    g = GPUAccelerationManager.__new__(GPUAccelerationManager)
    g._lock = th.Lock(); g._disposed = False
    class Bad(dict):
        def clear(self): raise RuntimeError('x')
    g._webgpu_context = None; g._gpu_info = Bad(); g._active_gpu = None; g._gpu_detector = None
    assert g.dispose() is False and g._disposed is False


def test_ai_prediction_cache_key_config():
    import pandas as pd
    from core.services.ai_prediction_service import AIPredictionService
    s = AIPredictionService.__new__(AIPredictionService)
    s.model_config = {'model_type': 'a'}
    df = pd.DataFrame({'close': [1.0, 2.0]})
    k1 = s._generate_cache_key(df, 'predict_patterns')
    s.model_config = {'model_type': 'b'}
    k2 = s._generate_cache_key(df, 'predict_patterns')
    assert k1 != k2


def test_maintenance_progress_partial():
    from core.database_maintenance_engine import DatabaseMaintenanceEngine, MaintenanceStatus
    import types
    e = DatabaseMaintenanceEngine.__new__(DatabaseMaintenanceEngine)
    e._engine_lock = threading.Lock(); e._maintenance_history = []; e._max_history_size = 10
    task = types.SimpleNamespace(task_id='1', task_type=types.SimpleNamespace(value='x'),
                                 asset_type=None, parameters={}, progress=0.0,
                                 status=None, error_message=None, result=None, completed_at=None)
    # monkeypatch dispatch by type value mismatch -> use health check path via enum
    from core.database_maintenance_engine import MaintenanceTaskType
    task.task_type = MaintenanceTaskType.HEALTH_CHECK
    e._execute_health_check = lambda t: {'a': {'status': 'failed'}, 'b': {'status': 'success'}}
    task.started_at = None
    e._execute_task_internal(task)
    assert task.status == MaintenanceStatus.PARTIAL
    assert task.progress == 50.0
