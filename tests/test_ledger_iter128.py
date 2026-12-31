"""迭代128行为回归:撤单归属/快照毒化/信号年龄/绩效分组/动态风控往返。"""
from datetime import datetime, timedelta
from types import SimpleNamespace


def test_miniqmt_snapshot_none_not_cached():
    from core.trading.interfaces.miniqmt_trading_interface import MiniQMTTradingInterface
    i = MiniQMTTradingInterface.__new__(MiniQMTTradingInterface)
    i.config = SimpleNamespace(account_id='a1')
    i._session_generation = 0
    i._orders_snapshot = None
    i._trader = SimpleNamespace(query_stock_orders=lambda account=None: None)
    i._stock_account = lambda: object()
    try:
        i._query_orders_cached()
        raise AssertionError('None快照应抛错不缓存')
    except RuntimeError:
        pass
    assert i._orders_snapshot is None


def test_miniqmt_cancel_ownership_mismatch():
    from core.trading.interfaces.miniqmt_trading_interface import MiniQMTTradingInterface
    from core.trading.trading_types import ExecutionStatus
    i = MiniQMTTradingInterface.__new__(MiniQMTTradingInterface)
    i._logged_in = True
    i.logger = __import__('loguru').logger
    i._orders = {'o1': {'exchange_order_id': 111}}
    i._stats = {'failed_cancels': 0}
    called = []
    i._trader = SimpleNamespace(cancel_order_stock=lambda **kw: called.append(kw) or 0)
    i._stock_account = lambda: object()
    r = i.cancel_order('o1', exchange_order_id=222)
    assert r.status == ExecutionStatus.FAILED and not called


def test_signal_age_nan_and_huge_rejected():
    from core.trading.signal_adapters import SignalToOrderConverter
    from core.strategy.base_strategy import StrategySignal, SignalType
    for bad in (float('nan'), 1e9):
        sig = StrategySignal(
            timestamp=datetime.now() - timedelta(days=10),
            signal_type=SignalType.BUY, price=10.0, confidence=0.5,
            strategy_name='s', reason='r',
            metadata={'max_signal_age_days': bad, 'stock_code': '600519',
                      'account_id': 'a1'},
            position_size=100)
        assert SignalToOrderConverter.convert(sig) is None


def test_strategy_perf_no_cross_symbol_pairing():
    from core.strategy.strategy_engine import StrategyEngine
    from core.strategy.base_strategy import StrategySignal, SignalType
    e = StrategyEngine.__new__(StrategyEngine)
    e.logger = __import__('loguru').logger
    now = datetime.now()
    sigs = [
        StrategySignal(now, SignalType.BUY, 10.0, 0.5, 's', 'r', {'symbol': 'A'}),
        StrategySignal(now, SignalType.SELL, 20.0, 0.5, 's', 'r', {'symbol': 'B'}),
    ]
    m = e._calculate_performance_metrics(sigs)
    assert m['total_trades'] == 0 and m['assessed'] is False


def test_dynamic_risk_save_load_roundtrip(tmp_path):
    from core.services.dynamic_risk_adjustment_service import (
        DynamicRiskAdjustmentEngine, AdjustmentHistory, AdjustmentStrategy,
        AdjustmentTrigger)
    svc = DynamicRiskAdjustmentEngine.__new__(DynamicRiskAdjustmentEngine)
    from collections import deque
    svc.base_params = {'a': 1.0}; svc.current_params = {'a': 2.0}
    svc.current_strategy = AdjustmentStrategy.ADAPTIVE
    svc.learning_rate = 0.05
    svc.adjustment_history = deque([AdjustmentHistory(
        timestamp=datetime.now(), strategy=AdjustmentStrategy.ADAPTIVE,
        trigger=AdjustmentTrigger.TIME_BASED, before_params={'a': 1.0},
        after_params={'a': 2.0}, market_conditions={'volatility': 0.1},
        performance_impact=0.01, success=True, notes='n')], maxlen=1000)
    svc.performance_history = deque(maxlen=500)
    svc.ml_models = {}; svc.scalers = {}
    fp = str(tmp_path / 'state.pkl')
    svc.save_state(fp)
    svc2 = DynamicRiskAdjustmentEngine.__new__(DynamicRiskAdjustmentEngine)
    svc2.base_params = {}; svc2.current_params = {}
    svc2.current_strategy = AdjustmentStrategy.CONSERVATIVE
    svc2.learning_rate = 0.01
    svc2.adjustment_history = deque(maxlen=1000)
    svc2.performance_history = deque(maxlen=500)
    svc2.load_state(fp)
    assert svc2.current_params == {'a': 2.0}
    assert len(svc2.adjustment_history) == 1
    assert svc2.adjustment_history[0].market_conditions == {'volatility': 0.1}


def test_pending_callback_dropped_ids_recorded():
    from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
    i = CTPTradingInterface.__new__(CTPTradingInterface)
    i.__dict__['_pending_callbacks'] = [('order', {'order_id': f'x{n}'}) for n in range(10000)]
    i._queue_pending_callback('order', {'order_id': 'new1'})
    assert i._pending_callback_dropped == 1
    assert i._pending_callback_dropped_ids == ['x0']


def test_realtime_missing_timestamp_rejected():
    import asyncio
    from core.services.realtime_compute_engine import RealtimeComputeEngine
    from types import SimpleNamespace as NS
    e = RealtimeComputeEngine.__new__(RealtimeComputeEngine)
    e.last_error = None
    called = []
    async def _upd(symbol, dp):
        called.append(dp)
    e._update_indicators_for_symbol = _upd
    asyncio.run(e._handle_tick_data(NS(tick_data={'symbol': 'A', 'price': 10, 'volume': 1})))
    assert not called and e.last_error


def test_bettafish_cache_key_includes_context():
    import asyncio
    from core.services.hybrid_recommendation_engine import HybridRecommendationEngine
    e = HybridRecommendationEngine.__new__(HybridRecommendationEngine)
    keys = []
    class _Cache:
        async def set(self, k, v):
            keys.append(k)
        async def get(self, k):
            return None
    e.bettafish_cache = _Cache()
    async def _metrics(*a, **kw):
        pass
    e._update_cache_metrics = _metrics
    asyncio.run(e._cache_bettafish_signals('u1', ['A'], [{'x': 1}], {'risk': 'low'}))
    asyncio.run(e._cache_bettafish_signals('u1', ['A'], [{'x': 1}], {'risk': 'high'}))
    assert len(keys) == 2 and keys[0] != keys[1]


def test_preprocessing_filled_count_honest():
    import pandas as pd, numpy as np
    from data.data_preprocessing import optimize_data_quality as preprocess_data
    df = pd.DataFrame({'close': [1.0, 2.0, 3.0], 'feat': [np.nan, 1.0, np.nan]})
    out = preprocess_data(df)
    assert out.attrs['filled_cells'] == 1  # 首部NaN无法填充不计数
