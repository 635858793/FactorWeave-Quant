"""iter148: 并发双执行/止损参数/环境泄露/缓存串号/未定义名回归。"""
import math
import threading

import numpy as np
import pandas as pd
import pytest


def test_stop_loss_bool_param_rejected():
    from core.stop_loss import AdaptiveStopLoss
    with pytest.raises(ValueError):
        AdaptiveStopLoss({'min_stop_loss': True, 'max_stop_loss': True})
    with pytest.raises(ValueError):
        AdaptiveStopLoss(params="not-a-dict")
    s = AdaptiveStopLoss()
    with pytest.raises(ValueError):
        s.set_param('trailing_stop', 'false')


def test_take_profit_bool_param_rejected():
    from core.take_profit import AdaptiveTakeProfit
    with pytest.raises(ValueError):
        AdaptiveTakeProfit({'min_take_profit': True})


def test_environment_sensitive_not_leaked():
    from core.services.environment_service import EnvironmentService
    svc = EnvironmentService.__new__(EnvironmentService)
    svc._env_lock = threading.Lock()
    svc._env_vars = {'MY_PASSWORD': 'x', 'DATABASE_URL': 'postgres://u:p@h/db', 'PLAIN': '1'}
    svc._sensitive_vars = {'MY_PASSWORD'}
    out = svc.get_all_environment_variables(include_sensitive='false')
    assert 'MY_PASSWORD' not in out and 'DATABASE_URL' not in out and out['PLAIN'] == '1'
    svc.set_environment_variable('NEW_API_TOKEN', 'tok')
    assert 'NEW_API_TOKEN' not in svc.get_all_environment_variables()


def test_prediction_accuracy_and_stat_key():
    from core.services.prediction_tracking_service import PredictionTrackingService
    svc = PredictionTrackingService.__new__(PredictionTrackingService)
    assert svc._make_stat_key('a_b', 'c', '2026-01-01') != svc._make_stat_key('a', 'b_c', '2026-01-01')
    # 价格型: 负价/bool/NaN 未评估
    fn = svc._calculate_accuracy
    from core.services.prediction_tracking_service import PredictionType
    assert fn({'price': 100}, {'price': -100}, PredictionType.PRICE.value) is None
    assert fn({'price': True}, {'price': True}, PredictionType.PRICE.value) is None
    assert fn({'price': float('nan')}, {'price': 100}, PredictionType.PRICE.value) is None
    assert fn({'price': 100}, {'price': 100}, PredictionType.PRICE.value) == 1.0


def test_intelligent_selector_cache_key_ndarray():
    from core.ai.intelligent_selection.intelligent_selector import IntelligentModelSelector
    sel = IntelligentModelSelector.__new__(IntelligentModelSelector)
    a = np.zeros(2000); b = np.zeros(2000); b[1000] = 999
    assert sel._generate_cache_key({'x': a}, 'p') != sel._generate_cache_key({'x': b}, 'p')
    assert sel._generate_cache_key({'x': {1: 'a'}}, 'p') != sel._generate_cache_key({'x': {'1': 'a'}}, 'p')
    assert sel._generate_cache_key({'x': [1, 2]}, 'p') != sel._generate_cache_key({'x': (1, 2)}, 'p')


def test_performance_evaluator_missing_not_zero():
    from core.ai.intelligent_selection.performance_evaluator import (
        AccuracyCalculator, MAPECalculator, SharpeRatioCalculator)
    assert AccuracyCalculator().calculate([{}, {}], [{}, {}]) is None
    assert AccuracyCalculator().calculate([{}, {'value': 1}], [{}, {'value': 2}]) == 0.0
    assert MAPECalculator().calculate([{'value': float('nan')}], [{'value': 1}]) is None
    assert SharpeRatioCalculator().calculate(
        [{'value': 1}, {'value': float('nan')}, {'value': 2}],
        [{'value': 1}, {'value': 1}, {'value': 2}]) is None


def test_order_cache_nan_ledger_and_unknown_status():
    from core.trading.order_cache import OrderCache
    from types import SimpleNamespace as NS
    c = OrderCache()
    base = dict(order_id='o1', asset_type='stock', account_id='a1', stock_code='600000',
                order_quantity=100, order_price=10.0, filled_quantity=100,
                filled_price=10.0, order_status='filled', update_time=None,
                metadata={'reserved_amount': 1000.0})
    assert c.set(NS(**base)) is not False
    bad = dict(base); bad['metadata'] = {'reserved_amount': float('nan')}
    assert c.set(NS(**bad)) is False
    sub = dict(base); sub['order_id'] = 'o2'; sub['order_status'] = 'submitted'; sub['filled_quantity'] = 0
    c.set(NS(**sub))
    gar = dict(sub); gar['order_status'] = 'garbage_status'
    assert c.set(NS(**gar)) is False
    neg = dict(sub); neg['order_id'] = 'o3'; neg['order_price'] = -1.0
    assert c.set(NS(**neg)) is False


def test_quant_rules_gates():
    from core.quant_rules import limit_prices, parse_date, price_limit_pct, IdempotencyRegistry
    with pytest.raises(ValueError):
        limit_prices(10.0, 'garbage', listing_age_bars=1)
    assert limit_prices(10.0, 'bad') == (None, None)
    with pytest.raises(ValueError):
        parse_date('2026-01-01garbage')
    assert price_limit_pct('600000', is_st='false') == 0.10
    assert IdempotencyRegistry.derive_key('a|b', 'c', 'buy', 1, 1, 'n') != \
        IdempotencyRegistry.derive_key('a', 'b|c', 'buy', 1, 1, 'n')
    reg = IdempotencyRegistry(max_entries=2)
    reg.claim('k1', 'o1'); reg.claim('k2', 'o2')
    with pytest.raises(RuntimeError):
        reg.claim('k3', 'o3')


def test_risk_metrics_cleaning():
    from core.risk_metrics import max_drawdown, beta_alpha, summarize_returns
    with pytest.raises(ValueError):
        max_drawdown([[-0.5, 0.1], [0.1, 0.1]])
    with pytest.raises(ValueError):
        beta_alpha([True, False, True], [True, False, True])
    out = summarize_returns([0.01, -0.01] + [float('nan')] * 100)
    assert out['assessed'] is False and out['dropped_nonfinite'] == 100


def test_risk_alert_sector_isolation():
    from core.risk_alert import RiskAlertSystem
    sys_ = RiskAlertSystem()
    alerts = sys_.check_risk_alerts({
        'sector_risk': {'herfindahl_index': 0.9, 'sector_exposure': ['bad']},
        'market_risk': {'foo': 1.0}})
    assert any(a.get('metric') == 'herfindahl_index' for a in alerts)
    assert sys_.last_unknown_count >= 1


def test_undefined_names_fixed():
    import core.plugin_center as pc
    assert hasattr(pc, 'is_fresh_age')
    import core.ui_integration.data_missing_manager as dm
    assert hasattr(dm, 'is_fresh_dt')
    import core.stock_screener as ss
    assert hasattr(ss, 'os')
    from core.advanced_optimization.performance.enhanced_realtime_monitor import (
        get_enhanced_realtime_monitor)
    assert get_enhanced_realtime_monitor() is not None


def test_gui_dialogs_importable():
    pytest.importorskip('PyQt5')
    import gui.dialogs.distributed_node_monitor_dialog as a
    import gui.dialogs.distributed_service_monitor_dialog as b
    import gui.dialogs.account_management_dialog as c
    assert a.DistributedNodeMonitorDialog and b.AddNodeDialog and c


def test_trading_engine_concurrent_duplicate():
    from core.trading_engine import TradingEngine
    eng = TradingEngine.__new__(TradingEngine)
    eng._disposed = False
    calls = []
    def inner(signal):
        import time; time.sleep(0.05); calls.append(signal); return True
    eng._execute_signal_inner = inner
    from types import SimpleNamespace as NS
    from core.trading_engine import SignalType
    sig = lambda acct: NS(signal_type=SignalType.BUY, metadata={'account_id': acct, 'client_order_id': 'dup-1'},
                          asset_type=None)
    results = []
    ts = [threading.Thread(target=lambda a=a: results.append(eng.execute_signal(sig(a))))
          for a in ('acctA', 'acctB')]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert sorted(results) == [False, True] and len(calls) == 1
