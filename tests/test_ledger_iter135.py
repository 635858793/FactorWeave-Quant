import types
from datetime import datetime, timedelta

import pandas as pd


def test_timeliness_grouped_by_frequency():
    from core.risk.data_quality_monitor import DataQualityMonitor
    m = DataQualityMonitor.__new__(DataQualityMonitor)
    import logging
    m.logger = logging.getLogger('t')
    m.thresholds = types.SimpleNamespace(timeliness_critical=86400)
    now = datetime.now()
    df = pd.DataFrame({
        'symbol': ['A', 'A'], 'frequency': ['D', '1m'],
        'datetime': [now - timedelta(days=30), now], 'close': [1, 1]})
    assert m._assess_timeliness(df, {}) < 0.1


def test_twap_sparse_expected_bars_degraded():
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    b = ExecutionBenchmarks()
    start = datetime(2026, 1, 5, 9, 30); end = datetime(2026, 1, 5, 15, 0)
    df = pd.DataFrame({'datetime': [start, end], 'high': [10, 20],
                       'low': [10, 20], 'close': [10, 20], 'volume': [1, 1]})
    assert b.calculate_twap(df, start, end, expected_bars=240) is None
    assert b.last_twap_coverage < 0.5
    assert b.calculate_vwap(df, start, end, expected_bars=240) is None


def test_circuit_record_success_single_deduct():
    from core.risk.enhanced_circuit_breaker import EnhancedCircuitBreaker, CircuitBreakerConfig, CircuitState
    cb = EnhancedCircuitBreaker('t135', CircuitBreakerConfig(success_threshold=99))
    cb.state = CircuitState.HALF_OPEN; cb._half_open_reserved = 2; cb.half_open_calls = 2; cb._anon_tokens=[cb._generation,cb._generation]
    cb.record_success(0.01)
    assert cb._half_open_reserved == 1


def test_lifecycle_capacity_failure_no_mutation():
    from core.strategy.lifecycle_manager import StrategyLifecycleManager, LifecycleStage
    import threading
    m = StrategyLifecycleManager.__new__(StrategyLifecycleManager)
    m._lock = threading.RLock(); m._shutdown = False
    m._terminal_tombstones = {str(i): True for i in range(4096)}
    m._lifecycle_stats = {'active_instances': 1}
    from loguru import logger; m.logger = logger
    calls = []
    inst = types.SimpleNamespace(current_stage=LifecycleStage.RUNNING,
                                 add_event=lambda *a, **k: calls.append(a))
    m._strategy_instances = {'s': inst}
    assert m.remove_strategy_instance('s') is False
    assert calls == [] and 's' in m._strategy_instances


def test_panel_performance_degraded_warnings():
    import numpy as np
    from backtest.panel_engine import PanelResult
    r = PanelResult(equity=np.array([[100.0], [101.0]]), positions=np.zeros((2, 1)),
                    trade_count=np.array([0]), fees_paid=np.zeros(1),
                    div_received=np.zeros(1), codes=['600000'],
                    cash_end=np.array([101.0]), last_mark=np.array([10.0]),
                    warnings=('future_dates_in_panel',))
    perf = r.performance(100.0)
    assert perf['degraded'] is True and perf['warnings']


def test_risk_metric_extreme_not_masked_by_confidence():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor, RiskLevel
    m = EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    metric = types.SimpleNamespace(level=RiskLevel.EXTREME, confidence=0.0)
    assert m._metric_to_score(metric) >= 0.5


def test_position_kdata_bad_ohlc_rejected():
    from core.trading.position_risk_monitor import PositionRiskMonitor
    m = PositionRiskMonitor.__new__(PositionRiskMonitor)
    dates = pd.date_range(end=datetime.now().date(), periods=25)
    df = pd.DataFrame({'date': dates, 'open': [10]*25, 'high': [float('nan')]*25,
                       'low': [9]*25, 'close': [10]*25})
    assert m._kdata_usable(df) is False
    df['high'] = 11
    assert m._kdata_usable(df) is True
    df['date'] = [pd.Timestamp.now() + pd.Timedelta(days=365)] + list(df['date'].iloc[1:])
    assert m._kdata_usable(df) is False


def test_dividend_nan_bad_row():
    from core.services.dividend_data_service import DividendDataService
    import pandas as pd
    s = DividendDataService.__new__(DividendDataService)
    s._akshare = types.SimpleNamespace(stock_dividend_cnftp=lambda symbol: pd.DataFrame([
        {'公告日期': '2026-01-01', '分红送转日期': '2026-01-02', '每股现金分红': float('nan')},
        {'公告日期': '2026-01-01', '分红送转日期': '2026-01-02', '每股现金分红': float('nan')}]))
    events, incomplete = s._fetch_from_akshare('600000')
    assert events == [] and incomplete


def test_cache_ttl_and_zero_capacity():
    from core.services.cache_service import MemoryCache, CacheConfig
    assert MemoryCache(CacheConfig(max_size=0)).set('k', 1) is False


def test_routing_cache_key_type_tags():
    from core.services.routing_rule_manager import RoutingRuleManager
    m = RoutingRuleManager.__new__(RoutingRuleManager)
    assert m._generate_cache_key({1: 'a'}) != m._generate_cache_key({'1': 'a'})
    assert m._generate_cache_key({'x': (1, 2)}) != m._generate_cache_key({'x': [1, 2]})
