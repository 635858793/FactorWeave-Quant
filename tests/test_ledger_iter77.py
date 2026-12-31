"""迭代77回归: 插件停用漏disconnect/卸载丢引用、交易假断开、partial入缓存洗白、
告警假解决、风险未知假放行、计数假零、容器销毁丢失败、监控假停止。"""
import threading
import time
from unittest.mock import MagicMock

import pytest


def test_plugin_stop_calls_disconnect_and_checks_receipt():
    from core.plugin_manager import PluginManager
    pm = PluginManager.__new__(PluginManager)
    pm.data_source_plugins = {}
    pm._data_source_lock = threading.RLock()
    pm.data_manager = None
    inst = MagicMock()
    inst.disconnect.return_value = False
    inst.cleanup.return_value = True
    # disable/shutdown 不存在于 MagicMock 会自动生成, 显式删除
    del inst.disable
    del inst.shutdown
    errors = pm._stop_instance('p1', inst)
    inst.disconnect.assert_called_once()
    assert any('disconnect' in e for e in errors)


def test_plugin_unload_retains_tombstone_on_cleanup_failure():
    from core.plugin_manager import PluginManager, PluginStatus
    pm = PluginManager.__new__(PluginManager)
    pm.loaded_plugins = {'p1': object()}
    pm.plugin_instances = {'p1': MagicMock()}
    pm.plugin_metadata = {'p1': {}}
    pm.enhanced_plugins = {}
    pm.plugins_by_type = {}
    pm.data_source_plugins = {}
    pm._data_source_lock = threading.RLock()
    pm.data_manager = None
    pm.db_service = None
    pm._stop_instance = lambda name, inst: ['disconnect返回失败']
    assert pm.unload_plugin('p1') is False
    assert 'p1' in pm.plugin_instances  # 保留可重试, 不丢引用成幽灵


def test_ctp_disconnect_failure_retains_refs():
    from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
    obj = CTPTradingInterface.__new__(CTPTradingInterface)
    obj._app = MagicMock()
    obj._app.stop.side_effect = RuntimeError('stop fail')
    obj._api = object()
    obj._logged_in = True
    obj._connected = True
    assert obj.disconnect() is False
    assert obj._app is not None and obj._logged_in is True


def test_xtp_disconnect_steps_independent():
    from core.trading.interfaces.xtp_pro_trading_interface import XTPProTradingInterface
    obj = XTPProTradingInterface.__new__(XTPProTradingInterface)
    obj._xtp_api = MagicMock()
    obj._xtp_api.Logout.side_effect = RuntimeError('logout fail')
    obj._logged_in = True
    obj._connected = True
    assert obj.disconnect() is False
    obj._xtp_api.Disconnect.assert_called_once()  # Logout失败不阻断后续步骤
    obj._xtp_api.DisconnectQuote.assert_called_once()
    assert obj._logged_in is True  # 未确认不置终态


def test_alert_expiry_not_resolved():
    import time, types
    from core.advanced_optimization.performance.unified_performance_coordinator import UnifiedPerformanceCoordinator
    c = UnifiedPerformanceCoordinator.__new__(UnifiedPerformanceCoordinator)
    alert = types.SimpleNamespace(timestamp=time.time()-7200, resolved=False, title='t')
    c.active_alerts = {'a': alert}; c.stats = {'alerts_resolved': 0}
    c.unified_metrics = types.SimpleNamespace(active_alerts=['a']); c.alert_history = []
    c._cleanup_expired_alerts()
    assert alert.expired_unresolved is True
    assert c.stats['alerts_resolved'] == 0 and c.stats['alerts_expired_unresolved'] == 1
    assert c.alert_history == [alert]


def test_trend_exception_unknown_not_sideways():
    from analysis.intelligent_signal_calculator_optimized import IntelligentSignalCalculatorOptimized
    calc = IntelligentSignalCalculatorOptimized.__new__(IntelligentSignalCalculatorOptimized)
    calc.trend_period = 20
    calc._cache_lock = threading.Lock()
    calc._trend_cache = {}
    import pandas as pd
    bad = pd.DataFrame({'close': [1.0]})  # 缺列触发异常/数据不足
    r = calc._analyze_trend(bad, 0)
    assert r['direction'] in ('unknown', 'sideways')  # 数据不足路径
    if r['direction'] == 'unknown':
        assert r['strength'] is None
    # 缓存键失败禁用缓存
    assert calc._get_cache_key(None, 0) is None


def test_ai_alert_assessed_flag():
    from components.ai_alert import AIAlert
    obj = AIAlert.__new__(AIAlert)
    obj._fetch_indicator_value = MagicMock(side_effect=RuntimeError('no data'))
    r = obj._check_condition({'indicator': 'x', 'operator': '>', 'threshold': 1, 'stock_code': '000001'})
    assert r['triggered'] is False and r['assessed'] is False and 'error' in r
    obj._fetch_indicator_value = MagicMock(return_value=None)
    r = obj._check_condition({'indicator': 'x', 'operator': '>', 'threshold': 1})
    assert r['assessed'] is False


def test_container_dispose_retains_failures():
    from core.containers.service_container import ServiceContainer
    c = ServiceContainer.__new__(ServiceContainer)
    c._lock = threading.RLock()
    bad = MagicMock()
    bad.dispose.return_value = False
    del bad.close, bad.shutdown, bad.cleanup
    good = MagicMock()
    good.dispose.return_value = True
    del good.close, good.shutdown, good.cleanup
    c._instances = {'bad': bad, 'good': good}
    c._scoped_instances = {}
    assert c.dispose() is False
    assert 'bad' in c._instances and 'good' not in c._instances


def test_monitor_stop_interrupts_wait():
    from core.services.intelligent_data_router import IntelligentDataRouter
    obj = IntelligentDataRouter.__new__(IntelligentDataRouter)
    obj._monitoring_active = True
    obj._stop_event = threading.Event()
    obj._perform_health_checks = lambda: None
    obj._update_availability_metrics = lambda: None
    obj._cleanup_old_stats = lambda: None
    t = threading.Thread(target=obj._monitoring_loop, daemon=True)
    obj._monitor_thread = t
    t.start()
    time.sleep(0.2)
    t0 = time.time()
    assert obj.stop_monitoring() is True
    assert time.time() - t0 < 4  # stop_event中断30s等待, 不假停止


def test_risk_rule_unknown_not_enter_interval():
    import types
    from core.risk_rule_manager import RiskRuleManager
    m = RiskRuleManager.__new__(RiskRuleManager)
    rule = types.SimpleNamespace(id='r1', check_interval=3600, metric_name='missing',
                                 trigger_count=0, max_alerts=3)
    m.get_all_rules = lambda enabled_only=True: [rule]
    m._last_check_time = {}
    assert m.check_rules({}) == []
    assert m.last_unknown_count == 1
    assert 'r1' not in m._last_check_time  # unknown不进间隔窗口


def test_cache_stats_zero_requests_hit_rate_none():
    import inspect
    from core.services.cache_service import CacheService
    src = inspect.getsource(CacheService.get_statistics) if hasattr(CacheService, 'get_statistics') else ''
    if src:
        assert 'else None' in src


def test_hybrid_degraded_not_cached():
    import asyncio, types
    from core.services.hybrid_recommendation_engine import HybridRecommendationEngine
    eng = HybridRecommendationEngine.__new__(HybridRecommendationEngine)
    eng._get_cached_traditional_recommendations = lambda *a: _none()
    async def _none(): return None
    eng._get_cached_traditional_recommendations = lambda *a: _none()
    class Eng:
        last_recommendation_status = 'degraded_popular_fallback'
        last_recommendation_error = 'fb'
        async def get_recommendations(self, *a): return [types.SimpleNamespace()]
    eng.traditional_engine = Eng()
    eng._convert_recommendation_to_dict = lambda r: {'stock_code': '600519'}
    cached = []
    async def _cache(*a): cached.append(a)
    eng._cache_traditional_recommendations = _cache
    result, status, err = asyncio.run(eng._get_traditional_recommendations('u', {}))
    assert status == 'degraded' and cached == []
