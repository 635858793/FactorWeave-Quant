"""迭代189行为回归：回执冲突互核/熔断恢复环/身份错票/账户串号/limit全表/缓存身份/质量假满分/插件回执/综合分覆盖。"""
import asyncio
import time

import pytest


def test_receipt_ok_conflicting_markers_rejected():
    from core.bool_parsing import receipt_ok
    assert receipt_ok({'success': True, 'status': 'failed'}) is False
    assert receipt_ok({'success': True, 'ok': False}) is False
    assert receipt_ok({'success': True, 'status': 'ok'}) is True
    assert receipt_ok(map(str, [1]), payload_ok=True) is False
    assert receipt_ok(float('inf'), payload_ok=True) is False
    loop = asyncio.new_event_loop()
    try:
        fut = loop.create_future()
        assert receipt_ok(fut, payload_ok=True) is False
    finally:
        loop.close()


def test_circuit_breaker_recovery_not_reopened_by_old_window():
    from core.risk.enhanced_circuit_breaker import (
        EnhancedCircuitBreaker, CircuitBreakerConfig, CircuitState)
    cfg = CircuitBreakerConfig(failure_threshold=2, timeout_seconds=0.01,
                               success_threshold=1, window_max_calls=10,
                               minimum_calls=2, failure_rate_threshold=0.5,
                               enable_slow_call_trip=False)
    cb = EnhancedCircuitBreaker('iter189', cfg)
    def boom():
        raise RuntimeError('x')
    for _ in range(2):
        with pytest.raises(RuntimeError):
            cb.call(boom)
    assert cb.state == CircuitState.OPEN
    time.sleep(0.02)
    assert cb.call(lambda: 'ok') == 'ok'
    assert cb.state == CircuitState.CLOSED
    assert cb.call(lambda: 'ok2') == 'ok2'
    assert cb.state == CircuitState.CLOSED


def test_position_risk_bare_code_wrong_market_rejected():
    import pandas as pd
    from core.trading.position_risk_monitor import PositionRiskMonitor
    mon = PositionRiskMonitor.__new__(PositionRiskMonitor)
    def frame(code):
        return pd.DataFrame({
            'code': [code] * 25,
            'date': pd.date_range('2026-12-01', periods=25, freq='D'),
            'open': [10.0] * 25, 'high': [10.5] * 25,
            'low': [9.5] * 25, 'close': [10.0] * 25})
    assert mon._kdata_usable(frame('000001.SH'), '000001') is False
    assert mon._kdata_usable(frame('000001.SZ'), '000001') is True


def test_risk_control_account_key_no_collision():
    from core.risk_control import RiskControlStrategy
    rc = RiskControlStrategy.__new__(RiskControlStrategy)
    rc.stop_loss_levels = {}
    assert rc.set_stop_loss_level('600000', 100, 10.0, 9.0, account_id=1) is True
    assert rc.set_stop_loss_level('600000', 100, 10.0, 8.0, account_id='1') is True
    assert rc.stop_loss_levels[rc._level_key('600000', 100, 1, 10.0)] == 9.0
    assert rc.stop_loss_levels[rc._level_key('600000', 100, '1', 10.0)] == 8.0
    assert rc.set_stop_loss_level('600000', 100, 10.0, 9.0, account_id='') is False


def test_limit_validation_rejects_full_table():
    from core.utils.database_utils import build_select_query
    with pytest.raises(ValueError):
        build_select_query('orders', limit=-1)
    q, params = build_select_query('orders', limit=0)
    assert 'LIMIT' in q and params == [0]


def test_attrs_cacheable_garbage_complete_and_error_code():
    from core.cache_freshness import attrs_cacheable
    assert attrs_cacheable({'complete': 'garbage'}) is False
    assert attrs_cacheable({'error_code': 500, 'status': 'ok'}) is False
    assert attrs_cacheable({'complete': True}) is True


def test_quality_overall_single_metric_not_full():
    from core.risk.data_quality_monitor import DataQualityMonitor
    mon = DataQualityMonitor.__new__(DataQualityMonitor)
    assert mon._calculate_overall_score({'completeness': 1.0}) <= 0.25 + 1e-9


def test_data_service_quality_garbage_not_medium():
    import pandas as pd
    from core.services.data_service import DataService
    svc = DataService.__new__(DataService)
    df = pd.DataFrame({'close': [float('nan')] * 10, 'x': ['a'] * 10})
    level = svc._assess_data_quality(df, None)
    assert str(getattr(level, 'value', level)).upper() in ('LOW', 'UNKNOWN')


def test_standard_plugin_connect_receipt_normalized():
    from plugins.templates.standard_data_source_plugin import (
        StandardDataSourcePlugin, PluginConfig)
    class P(StandardDataSourcePlugin):
        def get_version(self): return '1'
        def get_description(self): return 't'
        def get_author(self): return 't'
        def get_supported_asset_types(self): return []
        def get_supported_data_types(self): return []
        def get_capabilities(self): return {}
        def _internal_get_asset_list(self, asset_type, market=None): return []
        def _internal_get_kdata(self, symbol, freq='D', **kw): return None
        def _internal_get_real_time_quotes(self, symbols): return []
        def _internal_connect(self):
            return {'success': False, 'error': 'boom'}
        def _internal_disconnect(self):
            return 'false'
    p = P('iter189', 'iter189')
    assert p.connect() is False
    assert p._is_connected is False
    with pytest.raises((ValueError, TypeError)):
        PluginConfig(min_data_quality_score=float('nan'))


def test_performance_composite_coverage_capped():
    from core.ai.intelligent_selection.performance_evaluator import ModelPerformanceEvaluator
    ev = ModelPerformanceEvaluator.__new__(ModelPerformanceEvaluator)
    ev.config = None
    assert ev._calculate_composite_score({'mape': 0.0}) < 0.5


def test_distributed_models_partial_and_stale_heartbeat():
    from datetime import datetime, timedelta
    from distributed_node.api.models import TaskResult, NodeHealth
    with pytest.raises(Exception):
        TaskResult(task_id='t', status='completed',
                   result={'partial': True, 'success': True})
    with pytest.raises(Exception):
        NodeHealth(node_id='n', status='healthy',
                   last_heartbeat=datetime.now() - timedelta(days=3650))
