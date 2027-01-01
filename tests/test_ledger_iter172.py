"""迭代172回归:终态竞态/熔断窗口/身份塌缩/单例串绑/假启动等行为级测试。"""
import threading
from collections import deque
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest


def test_risk_subscriber_dispose_blocks_inflight_emergency():
    from core.risk.risk_event_subscribers import RiskEventSubscriber
    sub = RiskEventSubscriber.__new__(RiskEventSubscriber)
    sub._subscriptions = []
    sub._initialized = True
    sub._disposed = False
    sub._init_lock = threading.RLock()
    sub._generation = 0
    sub._owns_audit_logger = False
    sub._audit_logger = None
    calls = []
    entered = threading.Event()
    release = threading.Event()

    class FakeExecutor:
        service_container = None
        def halt_trading(self, **kw):
            calls.append('halt'); return True
        def is_halted(self, acct=None):
            return True
        def emergency_liquidate(self, **kw):
            calls.append('liquidate'); return {'submitted': 0}
    def slow_resolve():
        entered.set(); release.wait(5)
        return FakeExecutor()
    sub._resolve_executor = slow_resolve
    sub._resolve_order_service = lambda: None

    class Ev:
        account_id = 'a1'
        alert = {}
        duration_minutes = 30
    t = threading.Thread(target=sub._handle_risk_emergency_liquidation, args=(Ev(),))
    t.start()
    assert entered.wait(5)

    class FakeBus:
        def unsubscribe(self, *a):
            return True
    sub._event_bus = FakeBus()
    assert sub.dispose() is True
    release.set()
    t.join(5)
    assert calls == [], f"dispose后仍执行平仓动作: {calls}"


def test_circuit_breaker_window_eviction_sync():
    from core.risk.enhanced_circuit_breaker import EnhancedCircuitBreaker
    cb = EnhancedCircuitBreaker.__new__(EnhancedCircuitBreaker)
    cb.window_calls = deque(maxlen=10000)
    cb.window_failures = deque(maxlen=10000)
    cb.window_slow_calls = deque(maxlen=10000)
    cb._window_events = deque(maxlen=10000)
    now = datetime.now()
    for _ in range(10000):
        cb._append_window_event(now, False, False)
    assert len(cb.window_failures) == 10000
    for _ in range(10000):
        cb._append_window_event(now, True, False)
    assert len(cb.window_calls) == 10000
    assert len(cb.window_failures) == 0, "旧失败未随窗口淘汰"


def test_sector_standardize_no_code_no_collapse():
    from core.services.sector_data_service import SectorDataService
    svc = SectorDataService.__new__(SectorDataService)
    df = pd.DataFrame({'名称': ['银行', '医药', '地产'],
                       '主力净流入': [1.0, 2.0, 3.0]})
    out = svc._standardize_sector_data(df, 'daily', end_date='2026-12-31')
    assert len(out) == 3
    assert out['sector_code'].nunique() == 3
    bad = pd.DataFrame({'名称': ['银行'], '主力净流入': [float('inf')]})
    assert svc._standardize_sector_data(bad, 'daily', end_date='2026-12-31').empty
    fut = pd.DataFrame({'名称': ['银行'], '主力净流入': [1.0]})
    assert svc._standardize_sector_data(fut, 'daily', end_date='2999-01-01').empty


def test_singleton_factory_param_mismatch_raises():
    import core.services.plugin_database_service as m

    class Sentinel:
        db_path = '/tmp/old.db'
    sentinel = Sentinel()
    old = m._plugin_db_service
    m._plugin_db_service = sentinel
    try:
        with pytest.raises(RuntimeError):
            m.get_plugin_database_service('/tmp/new.db')
        assert m.get_plugin_database_service('/tmp/old.db') is sentinel
        assert m.get_plugin_database_service() is sentinel
    finally:
        m._plugin_db_service = old


def test_enhanced_signal_future_and_empty_symbol():
    from core.signal.enhanced import EnhancedSignal
    sig = EnhancedSignal()
    idx = pd.date_range('2030-01-01', periods=60, freq='D')
    df = pd.DataFrame({'close': np.linspace(10, 20, 60)}, index=idx)
    assert sig.calculate(df, symbol='000001.SZ') == []
    assert sig.degraded and sig.last_error == 'future_timestamp'
    idx2 = pd.date_range('2026-01-01', periods=60, freq='D')
    df2 = pd.DataFrame({'close': np.linspace(10, 20, 60)}, index=idx2)
    assert sig.calculate(df2, symbol='') == []
    assert sig.last_error == 'symbol_missing'


def test_ml_classes_positive_column():
    from core.signal.enhanced import EnhancedSignal
    sig = EnhancedSignal()
    sig._params['enable_ml'] = True

    class Model:
        classes_ = [1, 0]
        def predict_proba(self, X):
            return np.array([[0.9, 0.1]] * len(X))
    sig.ml_model = Model()
    sig._prepare_ml_features = lambda data: np.ones((3, 2))
    assert sig._calculate_ml_signal(pd.DataFrame({'close': [1, 2, 3]})) == pytest.approx(0.9)


def test_order_cache_expired_terminal_not_poison():
    from core.trading.order_cache import OrderCache
    from core.trading.order_models import Order, OrderType, OrderCategory, OrderStatus
    from core.plugin_types import AssetType
    cache = OrderCache(ttl_seconds=1)
    def _mk():
        return Order(order_id='o1', strategy_id='s', asset_type=AssetType.STOCK_A,
                     stock_code='000001.SZ', order_type=OrderType.BUY,
                     order_category=OrderCategory.MARKET, order_price=10.0,
                     order_quantity=100, order_status=OrderStatus.FILLED,
                     create_time=datetime.now(), update_time=datetime.now(),
                     account_id='a1')
    o = _mk()
    assert cache.set(o)
    key = next(iter(cache._timestamps))
    cache._timestamps[key] = datetime.now() - timedelta(seconds=100)
    o2 = _mk()
    assert cache.set(o2), "过期条目毒化修正快照"
    cache._timestamps[key] = datetime.now() - timedelta(seconds=100)
    assert cache.update(o2) is False, "过期条目被update复活"


def test_realtime_monitor_fake_start_rejected():
    from backtest.real_time_backtest_monitor import RealTimeBacktestMonitor
    mon = RealTimeBacktestMonitor.__new__(RealTimeBacktestMonitor)
    mon.is_monitoring = False
    mon.monitor_thread = None
    mon._generation = 0
    mon.last_start_error = None
    assert mon.start_monitoring(None, None, bogus_kwarg=1) is False
    assert mon.last_start_error


def test_drift_missing_feature_and_nan_threshold():
    from core.ai.continuous_learning_manager import DataDriftDetector
    with pytest.raises(ValueError):
        DataDriftDetector(window_size=1000, threshold=float('nan'))
    with pytest.raises(ValueError):
        DataDriftDetector(window_size=10)
    d = DataDriftDetector(window_size=200, threshold=0.1)
    for _ in range(150):
        d.add_reference_sample({'a': 0.0, 'b': 1.0})
        d.add_current_sample({'a': 0.0})
    r = d.detect_drift()
    assert r['assessed'] is True
    assert r['drift_detected'] is True
    assert 'b' in r['missing_features']


def test_feature_select_index_mismatch():
    from core.services.feature_engineering import FeatureEngineer
    svc = FeatureEngineer.__new__(FeatureEngineer)
    svc.selected_features = []
    X = pd.DataFrame({'f1': range(10), 'f2': range(10)})
    y = pd.Series([0, 1] * 5, index=list(reversed(range(10))))
    with pytest.raises(ValueError):
        svc.select_features(X, y, method='importance', n_features=1)


def test_indicator_multi_symbol_rejected():
    from plugins.indicators.rsi_indicator import RSIIndicatorPlugin
    p = RSIIndicatorPlugin()
    assert p.initialize({})
    df = pd.DataFrame({
        'symbol': ['000001.SZ'] * 20 + ['600000.SH'] * 20,
        'close': np.linspace(10, 20, 40)})
    with pytest.raises(ValueError):
        p.calculate(df)


def test_signal_dataclass_validation():
    from core.signal.base import Signal
    with pytest.raises(ValueError):
        Signal(symbol='', timestamp=datetime.now(), signal_type='buy',
               price=10, strength=0.5, confidence=0.5)
    with pytest.raises(ValueError):
        Signal(symbol='000001.SZ', timestamp='not-a-time', signal_type='buy',
               price=10, strength=0.5, confidence=0.5)
    s = Signal(symbol='000001.SZ', timestamp=datetime.now(), signal_type='BUY',
               price=10, strength=0.5, confidence=0.5,
               confidence_calibrated='false')
    assert s.signal_type == 'buy' and s.confidence_calibrated is False


def test_data_quality_ts_code_panel():
    from core.risk.data_quality_monitor import DataQualityMonitor
    mon = DataQualityMonitor.__new__(DataQualityMonitor)
    import logging
    mon.logger = logging.getLogger('t')
    dates = pd.date_range(end=pd.Timestamp.now().normalize(), periods=5, freq='D')
    df = pd.DataFrame({
        'ts_code': ['000001.SZ'] * 5 + ['600000.SH'] * 5,
        'date': list(dates) * 2,
        'close': [10.0] * 10})
    assert mon._assess_uniqueness(df) == 1.0
    stale = pd.DataFrame({
        'ts_code': ['000001.SZ'] * 5 + ['600000.SH'] * 5,
        'date': list(dates) + list(dates - pd.Timedelta(days=60)),
        'close': [10.0] * 10})
    score = mon._assess_timeliness(stale, {})
    assert score is not None and score < 0.5
