import numpy as np, pandas as pd, pytest


def test_order_tags_json_roundtrip_and_metadata_strip():
    from core.trading.order_models import Order, strip_internal_order_metadata
    d = dict(order_id='o1', strategy_id='s', asset_type='stock_a',
             stock_code='600519', order_type='buy', order_category='limit',
             order_price=10.0, order_quantity=100, order_status='pending',
             create_time='2026-01-01T09:30:00', update_time='2026-01-01T09:30:00',
             user_id='u', account_id='a', tags='["x","y"]', metadata='{}')
    o = Order.from_dict(d)
    assert o.tags == ['x', 'y']
    d['tags'] = '[]'; assert Order.from_dict(d).tags == []
    d['tags'] = '[1]'
    with pytest.raises(ValueError): Order.from_dict(d)
    m = strip_internal_order_metadata(
        {'funds_reserved_verified': True, 'reserved_amount': 999,
         'simulated': True, 'note': 'keep'})
    assert m == {'note': 'keep'}


def test_receipt_order_id_mismatch_unknown():
    from types import SimpleNamespace
    from core.trading.order_executor import OrderExecutor
    from core.trading.trading_types import ExecutionStatus
    order = SimpleNamespace(order_id='mine')
    result = SimpleNamespace(order_id='other', status=ExecutionStatus.SUCCESS,
                             message='', exchange_order_id='EX1',
                             details={}, simulated=False, error_code=None)
    out = OrderExecutor._normalize_submit_result(order, result, 'real')
    assert out.status == ExecutionStatus.UNKNOWN
    assert out.details['receipt_order_id_mismatch'] == 'other'


def test_order_cache_nan_rejected():
    from types import SimpleNamespace
    from core.trading.order_cache import OrderCache
    c = OrderCache()
    good = SimpleNamespace(order_id='o1', asset_type='stock_a', account_id='a',
                           order_status='submitted', filled_quantity=0,
                           order_quantity=100, order_price=10.0, filled_price=0.0,
                           stock_code='600519')
    assert c.set(good)
    bad = SimpleNamespace(**{**vars(good), 'filled_quantity': float('nan')})
    assert c.set(bad) is False
    assert c.get('o1').filled_quantity == 0


def test_vwap_nan_and_session_reset():
    from core.utils.data_calculations import calculate_vwap
    idx = pd.to_datetime(['2024-01-02 09:30', '2024-01-02 09:31',
                          '2024-01-03 09:30'])
    s = lambda v: pd.Series(v, index=idx, dtype=float)
    out = calculate_vwap(s([10, 11, 20]), s([10, 11, 20]), s([10, 11, 20]),
                         s([100, 100, 50]))
    assert out.iloc[2] == 20.0  # 次日重置不混累计
    bad = calculate_vwap(s([10, np.nan, 20]), s([10, 11, 20]),
                         s([10, 11, 20]), s([100, 100, 50]))
    assert pd.isna(bad.iloc[1])


def test_performance_optimizer_monitoring_and_dataframe():
    from core.performance_optimizer import ProfessionalPerformanceOptimizer
    o = ProfessionalPerformanceOptimizer()
    o.start_monitoring(); m = o.stop_monitoring()
    assert m.execution_time is not None and m.execution_time >= 0
    df = pd.DataFrame({'a': [1.0, 2.0], 'b': ['3', '4'], 'c': ['x', 'y']})
    out = o.optimize_dataframe(df)
    assert str(out['a'].dtype) == 'float32'
    assert out['b'].tolist() == [3.0, 4.0] and out['c'].tolist() == ['x', 'y']


def test_batch_analysis_skipped_partial():
    from backtest.backtest_optimizer import ProfessionalBacktestOptimizer
    opt = ProfessionalBacktestOptimizer.__new__(ProfessionalBacktestOptimizer)
    results = {
        'k1': {'result': pd.DataFrame({'returns': [0.01, -0.005, 0.02]}),
               'stock_code': 'A', 'params': {}, 'status': 'completed'},
        'k2': {'result': pd.DataFrame({'returns': []}),
               'stock_code': 'B', 'params': {}, 'status': 'completed'},
        'k3': {'result': pd.DataFrame({'returns': [np.nan, 0.01]}),
               'stock_code': 'C', 'params': {}, 'status': 'completed'},
    }
    a = opt._analyze_batch_results(results)
    assert a['degraded'] and a['partial'] and a['total_results'] == 3
    assert a['skipped_empty'] == 1 and a['skipped_nonfinite'] == 1
    assert a['total_analyzed'] == 1


def test_closed_win_rate_flip_and_nan():
    from backtest.backtest_optimizer import ParallelBacktestEngine
    df = pd.DataFrame({'position': [1, 1, -1, -1, 0],
                       'capital': [100, 110, 110, 105, 105]})
    # 首bar入场不计数;反手开空后权益110->105为亏
    assert ParallelBacktestEngine._closed_trade_win_rate(df) == 0.0
    df2 = pd.DataFrame({'position': [0, 1, 0], 'capital': [100, 100, np.nan]})
    assert ParallelBacktestEngine._closed_trade_win_rate(df2) is None


def test_unknown_metric_best_version_none():
    from core.ai.continuous_learning_manager import ModelVersionManager
    mgr = ModelVersionManager.__new__(ModelVersionManager)
    from types import SimpleNamespace
    v = SimpleNamespace(metrics=SimpleNamespace(assessed=True, accuracy=0.9))
    mgr.versions = {'m': [v]}
    assert mgr.get_best_version('m', 'accurcy') is None


def test_predictor_horizon_and_constant():
    from core.advanced_optimization.performance.advanced_performance_analytics import (
        TrendPredictor)
    p = TrendPredictor()
    ts = [i * 60 for i in range(10)]
    f = p.predict_trend('m', [1.0] * 10, ts, 300)
    assert len(f.predicted_values) == 5
    assert np.isfinite(f.change_probability)
    f2 = p.predict_trend('m', [float(i) for i in range(10)], ts, 3600)
    assert len(f2.predicted_values) == 60
    assert p.predict_trend('m', [1.0] * 10, ts, -5) is None
