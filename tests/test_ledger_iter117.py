"""迭代117行为回归:质量封顶/标签不钳制/缓存禁用/资金台账/风控聚合等。"""
import numpy as np
import pandas as pd
import pytest


def test_quality_bad_ratio_capped():
    from data.data_loader import generate_quality_report
    df = pd.DataFrame({'open': [10.] * 100, 'high': [11.] * 100, 'low': [9.] * 100,
                       'close': [10.] * 51 + [np.nan] * 49, 'volume': [100.] * 100})
    r = generate_quality_report(df)
    assert r['quality_score'] <= 10 and r['is_valid'] is False
    df2 = pd.DataFrame({'open': [10.] * 100, 'high': [9.] * 100, 'low': [11.] * 100,
                        'close': [10.] * 100, 'volume': [100.] * 100})
    r2 = generate_quality_report(df2)
    assert r2['quality_score'] <= 10 and r2['is_valid'] is False


def test_label_not_clamped_and_feature_exclusion():
    from data.data_preprocessing import optimize_data_quality, create_features_targets
    out = optimize_data_quality(pd.DataFrame(
        {'target': [0.] * 9 + [1.], 'future_return': [0.01] * 9 + [0.5], 'feat': [1.] * 10}))
    assert out['target'].iloc[-1] == 1.0
    assert out['future_return'].iloc[-1] == 0.5
    f, _t = create_features_targets(pd.DataFrame(
        {'stock_code': [1] * 10, 'is_latest': [0] * 10, 'adj_close': [10.] * 10,
         'name': ['a'] * 10, 'close': [10.] * 10, 'feat': [1.] * 10}))
    assert list(f.columns) == ['feat']


def test_release_settled_not_double_unfreeze():
    from core.trading.order_executor import OrderExecutor
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._mark_funds_pending = lambda order, reason: None
    ex._persist_ledger = lambda order: True
    unfreezes = []

    class Mgr:
        def unfreeze_cash(self, acct, amount):
            unfreezes.append(amount)
            return True
    ex.service_container = type('C', (), {'try_resolve': lambda self, cls: Mgr()})()

    class Order:
        order_id = 'o1'
        account_id = 'a1'
        asset_type = None
        metadata = {'reserved_amount': 1000.0, 'reserved_released': 0.0,
                    'reserved_settled': 600.0}
    o = Order()
    assert ex._release_reserved_funds(o, fraction=1.0) is True
    assert unfreezes == [400.0]


def test_risk_negative_and_split_concentration():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    m = EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    r = m.assess_portfolio_risk({'portfolio_value': -100, 'positions': []})
    assert r['assessed'] is False
    r = m.assess_portfolio_risk({'portfolio_value': 1000, 'positions': [
        {'symbol': 'A', 'quantity': -5, 'price': 10}]})
    assert r['assessed'] is False
    # 同股拆行聚合:两行各40% => 集中度按80%
    conc = m._calculate_concentration_risk(
        [{'symbol': 'A', 'quantity': 40, 'price': 10},
         {'symbol': 'A', 'quantity': 40, 'price': 10}], total_assets=1000)
    assert conc == 1.0


def test_panel_no_limit_string_rejected():
    from backtest.panel_engine import build_gate_masks
    import inspect
    sig = inspect.signature(build_gate_masks)
    assert 'no_limit' in sig.parameters
    with pytest.raises((ValueError, TypeError)):
        build_gate_masks(
            codes=['A', 'B'], exec_price=np.ones((3, 2)) * 10,
            prev_close=np.ones((3, 2)) * 10,
            no_limit=np.array([['false', 'false']] * 3))


def test_parallel_strict_bool_and_budget():
    from backtest.backtest_optimizer import ParallelBacktestEngine
    opt = ParallelBacktestEngine.__new__(ParallelBacktestEngine)
    import logging
    opt.logger = logging.getLogger('t')
    opt.max_workers = 2
    with pytest.raises(ValueError):
        opt.run_parallel_backtest({'A': pd.DataFrame({'close': [1.]})},
                                  lambda d, **k: d, [{}], use_processes='false')


def test_negative_cache_invalid_ttl_no_evict():
    from core.services.negative_cache import NegativeCache
    c = NegativeCache(max_entries=2)
    c.add('a'); c.add('b')
    c.add('c', ttl=float('nan'))
    assert 'a' in c and 'b' in c and 'c' not in c


def test_sentiment_threshold_nan_rejected():
    from plugins.sentiment_data_sources.fmp_sentiment_plugin import FMPSentimentPlugin
    p = FMPSentimentPlugin.__new__(FMPSentimentPlugin)
    ok, _msg = p.validate_config({'bullish_threshold': float('nan'),
                                  'bearish_threshold': 30.0})
    assert ok is False
