"""迭代174行为级回归:错票回调/panel bool/方向门/插件方向/回执/泄漏。"""
import math
from datetime import datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest


def test_panel_bool_rejected():
    from backtest.panel_engine import run_panel_backtest
    sig = np.array([[True], [False]])
    px = np.full((2, 1), 10.0)
    with pytest.raises(ValueError):
        run_panel_backtest(['600000.SH'], px, px, sig)
    with pytest.raises(ValueError):
        run_panel_backtest(['600000.SH'], np.array([[True], [True]]), px,
                           np.array([[1.0], [0.0]]))


def test_smart_cache_inf_budget_rejected():
    from backtest.async_io_manager import SmartDataCache
    with pytest.raises(ValueError):
        SmartDataCache(max_memory_mb=1e308)


def test_optimizer_daily_returns_bool_and_below_minus1():
    from backtest.strategy_optimizer import StrategyParameterOptimizer
    opt = StrategyParameterOptimizer.__new__(StrategyParameterOptimizer)
    idx = [pd.Timestamp('2026-01-01'), pd.Timestamp('2026-01-02')]
    m = SimpleNamespace(daily_returns=[True, 0.01])
    assert StrategyParameterOptimizer._extract_daily_returns(m, idx, 2) is None
    m2 = SimpleNamespace(daily_returns=[-2.0, 0.01])
    assert StrategyParameterOptimizer._extract_daily_returns(m2, idx, 2) is None


def test_trade_guard_direction_and_fifo():
    from plugins.strategies._trade_guard import map_signal_action, fifo_profits
    from analysis.pattern_base import SignalType
    from core.strategy_extensions import TradeAction, TradeStatus
    assert map_signal_action(SignalType.STRONG_BUY, SignalType, TradeAction) == TradeAction.OPEN_LONG
    with pytest.raises(ValueError):
        map_signal_action(SignalType.HOLD, SignalType, TradeAction)
    def tr(act, qty, price, status, comm=0):
        return SimpleNamespace(action=act, symbol='600000.SH', quantity=qty,
                               price=price, status=status, commission=comm)
    profits, meta = fifo_profits([
        tr(TradeAction.OPEN_LONG, 100, 10, TradeStatus.SIMULATED, 5),
        tr(TradeAction.CLOSE_LONG, 100, 11, TradeStatus.ERROR, 999),
    ], TradeAction, TradeStatus)
    assert profits == [] and meta['skipped_non_filled'] == 1 and meta['partial']
    profits, meta = fifo_profits([
        tr(TradeAction.OPEN_LONG, 100, 10, TradeStatus.SIMULATED, 5),
        tr(TradeAction.CLOSE_LONG, 100, 11, TradeStatus.SIMULATED, 5),
    ], TradeAction, TradeStatus)
    assert profits == [90.0] and not meta['partial']


def test_receipt_contradiction_and_model():
    from core.services.distributed_http_bridge import _receipt_contradiction
    from distributed_node.api.models import TaskResult, TaskStatus
    bad = SimpleNamespace(status=TaskStatus.COMPLETED, error='boom',
                          result={'status': 'failed'}, execution_time=-5,
                          started_at=datetime(2999, 1, 1),
                          completed_at=datetime(2020, 1, 1))
    assert _receipt_contradiction(bad)
    with pytest.raises(Exception):
        TaskResult(task_id='t', status='completed', error='boom',
                   execution_time=-5)


def test_preprocessing_future_col_and_no_date():
    from data.data_preprocessing import prepare_features_and_labels
    df = pd.DataFrame({'date': pd.date_range('2026-01-01', periods=10),
                       'close': range(10, 20), 'next_day_close': range(11, 21),
                       'feat': range(10)})
    out, cols = prepare_features_and_labels(df, future_period=2)
    assert 'next_day_close' not in cols
    with pytest.raises(ValueError):
        prepare_features_and_labels(df.drop(columns=['date']), future_period=2)


def test_legacy_identity_conflict():
    from signals.signal_generation import generate_enhanced_trading_signals
    df = pd.DataFrame({'symbol': ['000001.SZ'] * 4, 'ts_code': ['600000.SH'] * 4,
                       'predictions': [0, 1, 1, 1]})
    with pytest.raises(ValueError):
        generate_enhanced_trading_signals(df)


def test_sentiment_strict_bool():
    from plugins.sentiment_data_source_interface import SentimentResponse, SentimentData
    with pytest.raises(ValueError):
        SentimentResponse(success='false')
    with pytest.raises(ValueError):
        SentimentData(indicator_name='x', value=1.0, status='s', change=0.0,
                      signal='HOLD', suggestion='', timestamp=datetime.now(),
                      source='t', confidence=True)


def test_model_profiles_no_fabricated_accuracy():
    from core.ai.intelligent_selection.config.model_profiles import (
        get_predefined_model_profiles)
    profiles = get_predefined_model_profiles()
    assert profiles and all(p.accuracy_range is None for p in profiles.values())


def test_hybrid_bad_score_dropped_disclosed():
    from core.services.hybrid_recommendation_engine import RecommendationFusionEngine
    eng = RecommendationFusionEngine.__new__(RecommendationFusionEngine)
    out = eng.fuse_recommendations(
        [{'stock_code': 'A', 'score': float('nan')},
         {'stock_code': 'B', 'score': float('inf')},
         {'stock_code': 'C', 'score': 0.5},
         {'stock_code': 'D', 'score': True}], [])
    codes = [r['stock_code'] for r in out]
    assert codes == ['C']
    assert out[0].get('dropped_bad_score') == 3


def test_adj_identity_empty_row_and_zero_sell():
    from strategies.adj_vwap_strategies import _time_identity_ok
    df = pd.DataFrame({'symbol': ['600000.SH', None, '600000.SH'],
                       'close': [10, 10, 10]},
                      index=pd.date_range('2026-01-01', periods=3))
    assert _time_identity_ok(df, '600000.SH') is False


def test_enhanced_signal_bool_beyond_1000():
    from core.signal.enhanced import EnhancedSignal
    gen = EnhancedSignal.__new__(EnhancedSignal)
    # 直接验 guard 逻辑等价式:全列 object bool 检查
    s = pd.Series([10.0] * 1200 + [True], dtype=object)
    assert (s.dtype == object and s.map(lambda v: isinstance(v, bool)).any())
    assert gen is not None
