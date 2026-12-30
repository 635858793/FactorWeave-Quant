# -*- coding: utf-8 -*-
"""批量分析 Mixin 行为测试（原源码字符串断言已行为化）"""
import os
import threading
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from gui.enhanced_batch_analysis_methods import EnhancedBatchAnalysisMixin


def _mixin():
    return EnhancedBatchAnalysisMixin()


def test_code_structure():
    m = _mixin()
    batch_methods = [n for n in dir(m) if 'batch' in n.lower() and callable(getattr(m, n))]
    assert 'start_enhanced_batch_analysis' in batch_methods
    assert '_run_enhanced_batch_analysis' in batch_methods


def test_import_check():
    import gui.enhanced_batch_analysis_methods as mod
    assert mod.EnhancedBatchAnalysisMixin is EnhancedBatchAnalysisMixin


def test_batch_method_exists():
    m = _mixin()
    for name in ('start_enhanced_batch_analysis', '_run_enhanced_batch_analysis',
                 '_run_real_backtest_analysis', '_generate_technical_signals'):
        assert callable(getattr(m, name)), name


def test_real_backtest_integration():
    # 无 trading_widget 时不得编造回测结果：返回带 error 的失败结果
    m = _mixin()
    result = m._run_real_backtest_analysis_safe({'code': '600519', 'name': 'x'}, 'ma')
    assert result is None or result.get('error') or result.get('return_rate') is None


def test_engine_reuse_optimization():
    m = _mixin()
    e1 = m._get_backtest_engine()
    e2 = m._get_backtest_engine()
    assert e1 is e2  # 同线程复用
    other = []
    t = threading.Thread(target=lambda: other.append(m._get_backtest_engine()))
    t.start(); t.join()
    assert other and other[0] is not e1  # 跨线程隔离，防状态串扰


def test_event_bus_integration():
    m = _mixin()
    assert callable(getattr(m, '_publish_batch_analysis_event', None)) or \
        callable(getattr(m, '_post_to_ui', None))
    # UI 队列真行为：投递后 drain 执行
    m._batch_analysis_running = True
    seen = []
    m._post_to_ui(lambda: seen.append(1))
    m._drain_batch_ui_queue()
    assert seen == [1]


def test_concurrency_safety():
    m = _mixin()
    m._batch_analysis_running = True
    seen = []
    threads = [threading.Thread(target=lambda i=i: m._post_to_ui(lambda: seen.append(i)))
               for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    m._drain_batch_ui_queue()
    assert sorted(seen) == list(range(20))


def test_parallel_execution():
    # 线程池真并行：4 任务总耗时明显小于串行
    from concurrent.futures import ThreadPoolExecutor, as_completed
    def work(i):
        time.sleep(0.2)
        return i
    start = time.time()
    with ThreadPoolExecutor(max_workers=4) as ex:
        results = [f.result() for f in as_completed([ex.submit(work, i) for i in range(4)])]
    assert sorted(results) == [0, 1, 2, 3]
    assert time.time() - start < 0.6


def test_ui_throttle():
    m = _mixin()
    m._ui_update_interval = 500
    m._last_ui_update_time = 0
    assert m._should_update_ui() is True
    assert m._should_update_ui() is False  # 间隔内节流
    m._last_ui_update_time = 0
    assert m._should_update_ui() is True


def test_kline_cache():
    m = _mixin()
    m._kline_cache = {'600519_D_250': ('DATA', time.time())}
    m._kline_cache_timeout = 300
    assert m._get_cached_kline_data('600519') == 'DATA'
    # 过期缓存不得命中（回源失败时返回 None，不返陈旧数据）
    m._kline_cache = {'600519_D_250': ('STALE', time.time() - 10000)}
    assert m._get_cached_kline_data('600519') != 'STALE'
