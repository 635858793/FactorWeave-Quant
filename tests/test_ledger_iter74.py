"""iter74: 策略信号契约/优化无数据/Timer双执行/缓存串扰/降级假落盘回归。"""
import time
from types import SimpleNamespace


def test_strategy_plugins_signal_error_contract():
    import pandas as pd
    from plugins.strategies.adj_momentum_plugin import AdjMomentumPlugin
    from plugins.strategies.vwap_reversion_plugin import VWAPReversionPlugin
    p = AdjMomentumPlugin.__new__(AdjMomentumPlugin)
    p._parameters = {}
    assert p.generate_signals(pd.DataFrame({'close': [1.0, 2.0]})) == []
    assert p.last_signal_error == 'missing_adj_close'
    v = VWAPReversionPlugin.__new__(VWAPReversionPlugin)
    v._parameters = {}
    v._strategy_info = SimpleNamespace(display_name='vwap')
    ctx = SimpleNamespace(symbol='000001')
    assert v.generate_signals(pd.DataFrame({'close': [1.0]}), ctx) == []
    assert 'missing_columns' in v.last_signal_error


def test_algorithm_optimizer_no_data_not_completed():
    from optimization.algorithm_optimizer import AlgorithmOptimizer
    opt = AlgorithmOptimizer.__new__(AlgorithmOptimizer)
    opt.pattern_manager = SimpleNamespace(
        get_pattern_by_name=lambda n: SimpleNamespace(name=n))
    opt.evaluator = SimpleNamespace(create_test_datasets=lambda *a, **k: [])
    r = opt.optimize_algorithm('x')
    assert r['status'] == 'no_data' and r['best_score'] is None


def test_timer_pause_resume_no_double_heap():
    from core.performance.timer_manager import UnifiedTimerManager, TimerTask
    tm = UnifiedTimerManager.__new__(UnifiedTimerManager)
    import threading, heapq
    tm._tasks = {}
    tm._task_heap = []
    tm._heap_lock = threading.Lock()
    tm._stats = {'active_tasks': 1, 'paused_tasks': 0, 'total_tasks': 1}
    task = TimerTask.__new__(TimerTask)
    task.name = 't'; task.enabled = True
    task.next_run_time = time.time() + 100
    task.update_next_run_time = lambda: setattr(task, 'next_run_time', time.time() + 100)
    tm._tasks['t'] = task
    heapq.heappush(tm._task_heap, task)
    assert tm.pause_timer('t')
    assert tm.resume_timer('t')
    assert tm._task_heap.count(task) == 1


def test_simple_config_degraded_not_cached():
    from utils.manager_factory import ManagerFactory
    f = ManagerFactory.__new__(ManagerFactory)
    import threading
    f._instances = {}; f._lock = threading.Lock()
    simple = f._create_simple_config_manager()
    assert simple.degraded is True and simple.is_available is False
    assert simple.set('a.b', 1) is False
    assert simple.save_plugin_config('p', {}) is False


def test_feature_selection_failure_raises():
    import pandas as pd, pytest
    from features import feature_selection as fs
    with pytest.raises(Exception):
        fs.enhanced_feature_selection(pd.DataFrame({'a': ['x']}), [1])


def test_system_score_missing_not_perfect():
    from core.performance.factorweave_performance_integration import (
        FactorWeavePerformanceIntegrator)
    cls = FactorWeavePerformanceIntegrator
    assert cls._calculate_system_score(SimpleNamespace(), {}) is None
    assert cls._calculate_system_score(SimpleNamespace(), {'cpu_percent': 100}) == 0.0
    assert cls._system_status({'cpu_percent': 99}) == 'critical'
    assert cls._system_status({}) == 'unknown'
    assert cls._system_status({'cpu_percent': 10}) == 'healthy'


def test_async_io_cache_key_file_identity(tmp_path):
    from backtest.async_io_manager import AsyncIOManager
    f = tmp_path / 'a.bin'
    f.write_bytes(b'1234')
    k1 = AsyncIOManager._file_identity(f)
    f.write_bytes(b'12345678')
    k2 = AsyncIOManager._file_identity(f)
    assert k1 != k2


def test_agents_degraded_not_cached_source():
    # 行为:news降级不入缓存(源码契约+真跑collect失败路径)
    import asyncio
    from core.agents.news_agent import NewsAnalysisAgent
    agent = NewsAnalysisAgent.__new__(NewsAnalysisAgent)
    agent._cache_ttl = 1800
    agent._news_cache = {}
    agent._stats = {'cache_hits': 0, 'total_analyses': 0, 'avg_processing_time': 0.0}
    agent._use_real_sources = False
    async def fake_collect(code, ctx):
        from core.agents.news_agent import NewsItem, NewsType, NewsImpact
        from datetime import datetime
        return [NewsItem(title='t', content='c', source='实时行情',
                         publish_time=datetime.now(), news_type=NewsType.MARKET_NEWS,
                         impact_level=NewsImpact.POSITIVE, confidence=0.0,
                         keywords=[], source_type='price_proxy')]
    agent._collect_news_data = fake_collect
    r = asyncio.run(agent.analyze_stock('000001'))
    assert r['degraded'] is True
    assert agent._news_cache == {}
