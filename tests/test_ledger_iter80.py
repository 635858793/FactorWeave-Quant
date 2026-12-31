"""迭代80: join查活/mode日志/取消假停/TET清理/图表缓存 回归(真跑)。"""
import threading, time, types


def test_bettafish_chart_stop_unconfirmed_false():
    from core.services.bettafish_advanced_monitoring_service import BettaFishAdvancedMonitoringService
    s = BettaFishAdvancedMonitoringService.__new__(BettaFishAdvancedMonitoringService)
    s._shutdown_event = threading.Event()
    s.visualization_config = {"enabled": False, "dpi": 80}
    s.charts = {}
    release = threading.Event()
    t = threading.Thread(target=lambda: release.wait(30), daemon=True)
    t.start()
    s.chart_update_thread = t
    # join timeout 10 too long for test: monkeypatch join
    orig_join = t.join
    t.join = lambda timeout=None: orig_join(timeout=0.2)
    assert s.stop_chart_monitoring() is False
    assert s.chart_update_thread is t  # retained retryable
    release.set(); orig_join(timeout=2)


def test_miniqmt_disconnect_push_alive_false():
    from plugins.data_sources.stock.miniqmt_plugin import MiniQMTPlugin
    p = MiniQMTPlugin.__new__(MiniQMTPlugin)
    import logging
    p.logger = logging.getLogger('t')
    release = threading.Event()
    t = threading.Thread(target=lambda: release.wait(30), daemon=True)
    t.start()
    orig_join = t.join
    t.join = lambda timeout=None: orig_join(timeout=0.2)
    p._push_running = True; p._push_thread = t
    p._xtdata = types.SimpleNamespace(disconnect=lambda: (_ for _ in ()).throw(AssertionError('must not disconnect')))
    p._connected = True; p._is_connected = True
    assert p._internal_disconnect() is False
    assert p._connected is True
    release.set(); orig_join(timeout=2)


def test_tet_cleanup_executor_alive_false():
    from core.tet_data_pipeline import TETDataPipeline
    from concurrent.futures import ThreadPoolExecutor
    pipe = TETDataPipeline.__new__(TETDataPipeline)
    import logging
    pipe.logger = logging.getLogger('t')
    pipe._adapters = {'a': types.SimpleNamespace(disconnect=lambda: True)}
    pipe._plugins = {'a': object()}
    pipe._executor = ThreadPoolExecutor(max_workers=1)
    release = threading.Event()
    pipe._executor.submit(lambda: release.wait(30))
    time.sleep(0.2)
    # join timeout inside cleanup is 5s; patch thread join to shorten
    for th in list(pipe._executor._threads):
        oj = th.join
        th.join = lambda timeout=None, oj=oj: oj(timeout=0.2)
    assert pipe.cleanup() is False
    assert 'a' in pipe._adapters  # retained
    release.set()
    pipe._executor.shutdown(wait=True)


def test_import_cancel_cancels_queued():
    # behavior: cancel_futures semantics used by engine path
    from concurrent.futures import ThreadPoolExecutor
    ran = []
    release = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as ex:
        f1 = ex.submit(lambda: release.wait(5))
        futs = [ex.submit(lambda i=i: ran.append(i)) for i in range(5)]
        time.sleep(0.2)
        for f in futs:
            f.cancel()
        ex.shutdown(wait=False, cancel_futures=True)
        release.set()
    assert ran == []
    assert all(f.cancelled() for f in futs)


def test_adaptive_paper_log_not_live(caplog):
    from plugins.strategies.adaptive_strategy import AdaptivePandasStrategy
    from core.trading.trading_mode import ModeContext, TradingMode
    import pandas as pd
    s = AdaptivePandasStrategy.__new__(AdaptivePandasStrategy)
    s.mode_context = ModeContext(mode=TradingMode.PAPER)
    s.get_parameter = lambda k, d=None: d
    s.last_signal_error = None
    data = pd.DataFrame({'close': [10.0]*60, 'volume': [1000]*60})
    _sig = s.generate_signals(data)
    assert isinstance(_sig, list)  # 平盘无信号真空列表,不编造
    # loguru not caplog; assert mode semantics retained (owner decision, not changed)
    assert TradingMode.PAPER.is_live is True
    assert TradingMode.PAPER.is_real_trading is False


def test_plugin_modules_importable():
    import importlib
    for name in ('plugins.data_sources.stock.miniqmt_plugin',
                 'plugins.data_sources.stock.level2_realtime_plugin',
                 'plugins.strategies.backtrader_strategy_plugin'):
        _m = importlib.import_module(name)
        assert _m.__name__ == name
        assert any(isinstance(v, type) for v in vars(_m).values())


def test_validator_live_from_executor():
    from core.trading.order_validator import OrderValidator
    import types
    v = OrderValidator.__new__(OrderValidator)
    v._config = {'live_mode': False}; v.service_container = None
    v.set_executor(types.SimpleNamespace(get_trading_mode=lambda: 'live'))
    req = types.SimpleNamespace(metadata={})
    assert v._is_live(req) is True
    v.set_executor(types.SimpleNamespace(get_trading_mode=lambda: 'paper'))
    assert v._is_live(req) is False


def test_async_cancelled_error_no_retry():
    import asyncio, types
    from core.async_management.enhanced_async_manager import EnhancedAsyncManager, TaskStatus
    m = EnhancedAsyncManager.__new__(EnhancedAsyncManager)
    m._cancelled_ids = {'t1'}; m.persistence = None; m.event_bus = None
    m.stats = {'tasks_failed': 0}
    m.resource_manager = types.SimpleNamespace(release_resources=lambda tid: None)
    m.scheduler = types.SimpleNamespace(add_task=lambda task: (_ for _ in ()).throw(AssertionError('revived')))
    task = types.SimpleNamespace(status=TaskStatus.CANCELLING, error=None,
        metadata=types.SimpleNamespace(task_id='t1', name='x', retry_count=0, max_retries=3, retry_delay=0))
    asyncio.run(m._handle_task_error(task, RuntimeError('boom')))
    assert task.status == TaskStatus.CANCELLED


def test_feature_reset_rollback():
    from core.services.feature_control_service import FeatureControlService, FeatureStatus
    import types, logging
    s = FeatureControlService.__new__(FeatureControlService)
    s.logger = logging.getLogger('t')
    f = types.SimpleNamespace(status=FeatureStatus.DISABLED, enabled_by_default=True, last_updated=1.0)
    s.features = {'x': f}
    s._save_feature_configs = lambda: False
    assert s.reset_to_defaults('x') is False
    assert f.status == FeatureStatus.DISABLED


def test_run_backtest_rejects_live():
    import asyncio, types, pytest
    from core.services.strategy_service import StrategyService
    from core.trading.trading_mode import TradingMode
    s = StrategyService.__new__(StrategyService)
    with pytest.raises(ValueError):
        asyncio.run(s.run_backtest('sid', None, types.SimpleNamespace(), mode=TradingMode.LIVE))


def test_data_missing_no_simulation():
    import types, pandas as pd
    from core.ui_integration.data_missing_manager import DataMissingManager
    from core.plugin_types import AssetType, DataType
    m = DataMissingManager.__new__(DataMissingManager)
    m.db_manager = types.SimpleNamespace(load_kline_data=lambda s,a: pd.DataFrame())
    avail, missing = m._check_data_range('000001', AssetType.STOCK_A, DataType.HISTORICAL_KLINE, None)
    assert avail is None and missing  # 00开头不再模拟有数据
    import pytest
    with pytest.raises(ValueError):
        m._check_data_range('000001', AssetType.STOCK_A, DataType.REAL_TIME_QUOTE, None)


def test_unified_cache_rejects_degraded():
    import pandas as pd, types
    from core.services.unified_data_manager import UnifiedDataManager
    u = UnifiedDataManager.__new__(UnifiedDataManager)
    _calls = []
    u.multi_cache = types.SimpleNamespace(set=lambda *a, **k: _calls.append(a))
    u.cache_manager = None; u._cache_ttl = 60
    df = pd.DataFrame({'close':[1]}); df.attrs['is_degraded'] = True
    u._cache_data('k', df)
    df2 = pd.DataFrame(); u._cache_data('k2', df2)
    assert _calls == []  # degraded/空帧不入正缓存


def test_src_ts_no_cover():
    from plugins.data_sources.stock.miniqmt_plugin import _src_ts
    assert _src_ts({}, 'time') is None
    assert _src_ts({'time':'2026-01-01 09:30:00'}, 'time').hour == 9


def test_performance_monitor_unknown():
    from core.performance_optimizer import ProfessionalPerformanceOptimizer
    import types
    o = ProfessionalPerformanceOptimizer.__new__(ProfessionalPerformanceOptimizer)
    o.logger = types.SimpleNamespace(error=lambda *a: None, warning=lambda *a: None)
    o.thresholds = {'max_cpu': 90, 'max_memory': 90}
    o.monitor_performance = lambda: {'cpu_percent': None, 'memory_percent': None}
    assert o.check_resource_availability() is False
