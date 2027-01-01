"""迭代164行为级回归:资金/信号/身份/分布式/风险评估真实性。"""
import numpy as np
import pandas as pd
import pytest


def test_money_manager_quantity_without_price_not_zero_exposure():
    from core.money_manager import MoneyManager
    mm = MoneyManager()
    st = mm.update_portfolio_state(
        equity=100000, account_id='A', risk_budget_used=0,
        positions=[{'stock_code': '600000.SH', 'quantity': 10000, 'current_price': 0}])
    assert mm._state_unknown is True
    assert mm.calculate_position_size(None, 10, 9.5, 100000) == 0 or mm._state_unknown


def test_money_manager_anon_state_not_inherited_on_first_bind():
    from core.money_manager import MoneyManager
    mm = MoneyManager()
    mm.update_portfolio_state(equity=1000000, positions={'X': {'market_value': 900000}},
                              risk_budget_used=0)
    st = mm.update_portfolio_state(equity=100000, positions={}, risk_budget_used=0,
                                   account_id='B-new')
    assert st['peak_equity'] == 100000
    assert st['current_drawdown'] == 0
    assert st['position_count'] == 0


def test_enhanced_signal_zero_threshold_rejected():
    from core.signal.enhanced import EnhancedSignal
    with pytest.raises(ValueError):
        EnhancedSignal(params={'min_signal_strength': 0})
    with pytest.raises(ValueError):
        EnhancedSignal(params={'min_signal_strength': float('nan')})


def test_enhanced_ml_prob_out_of_range_and_unknown_feature():
    from core.signal.enhanced import EnhancedSignal
    sig = EnhancedSignal(params={'enable_ml': True, 'ml_features': ['close', 'nope_xyz']})
    df = pd.DataFrame({'close': np.linspace(10, 20, 40), 'volume': [1000] * 40})
    with pytest.raises(ValueError):
        sig._prepare_ml_features(df)

    class FakeModel:
        def predict_proba(self, X):
            return np.array([[0.0, 2.0]] * len(X))
    sig2 = EnhancedSignal(params={'enable_ml': True, 'ml_features': ['close']})
    sig2.ml_model = FakeModel()
    assert sig2._calculate_ml_signal(df) == 0.0
    assert sig2.last_ml_degraded is True


def test_risk_alert_medium_cooldown_and_unknown_ranges():
    from core.risk_alert import RiskAlertSystem
    ras = RiskAlertSystem()
    metrics = {
        'market_risk': {'beta': 2.0, 'sharpe_ratio': 0.1},
        'sector_risk': {'herfindahl_index': -0.5},
        'liquidity_risk': {'volume_volatility': -1, 'avg_spread': -0.1},
        'var': -1, 'es': -1,
        'correlation_risk': {'unrelated': 1.0},
        'tail_risk': {'extreme_loss_prob': -1},
        'account_id': 'A1',
    }
    ras.check_risk_alerts(dict(metrics))
    assert ras.last_unknown_count >= 5


def test_account_scoped_halt_not_global():
    from core.trading.order_executor import OrderExecutor
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._halted = False
    ex._halt_until = None
    ex._halted_accounts = {}
    ex.halt_trading(reason='t', duration_minutes=30, account_id='A1')
    assert ex.is_halted('A1') is True
    assert ex.is_halted('A2') is False
    assert ex.is_halted() is False


def test_legacy_signals_reject_out_of_range_and_group():
    from signals.signal_generation import generate_enhanced_trading_signals
    with pytest.raises(ValueError):
        generate_enhanced_trading_signals(pd.DataFrame({'predictions': [2, 2]}))
    with pytest.raises(ValueError):
        generate_enhanced_trading_signals(
            pd.DataFrame({'buy_prob': [2.0], 'sell_prob': [0.0]}))
    df = pd.DataFrame({'symbol': ['A', 'B', 'A', 'B'],
                       'predictions': [1, -1, 1, -1]})
    out = generate_enhanced_trading_signals(df)
    assert set(out['position']) <= {-1, 0, 1}


def test_plugin_identity_conflict_rejected():
    from core.symbol_identity import a_share_market_code
    assert a_share_market_code('000001.SH') == (None, '')
    assert a_share_market_code('sh000001') == (None, '')
    assert a_share_market_code('600519.SZ') == (None, '')
    assert a_share_market_code('600519.SH') == ('SH', '600519')
    assert a_share_market_code('000001.SZ') == ('SZ', '000001')
    assert a_share_market_code('abc600519xyz') == (None, '')
    from plugins.data_sources.stock.tencent_plugin import TencentIntradayProvider
    assert TencentIntradayProvider._normalize_symbol('000001.SH') == (None, '')
    from plugins.data_sources.stock.baostock_plugin import BaostockPlugin
    bp = BaostockPlugin.__new__(BaostockPlugin)
    assert bp._convert_symbol('600519.SZ') is None
    assert bp._convert_symbol('600519.SH') == 'sh.600519'


def test_distributed_save_kdata_rejects_bad_rows():
    from core.services.distributed_http_bridge import DistributedHTTPBridge
    bridge = DistributedHTTPBridge.__new__(DistributedHTTPBridge)
    bad = [{'symbol': '600000.SH', 'open': 10, 'high': 5, 'low': 20,
            'close': 10, 'volume': 100, 'amount': float('nan'),
            'date': '2026-01-05'}]
    assert bridge._save_kdata_to_db(bad, ['600000.SH']) is False
    nodate = [{'symbol': '600000.SH', 'open': 10, 'high': 11, 'low': 9,
               'close': 10, 'volume': 100}]
    assert bridge._save_kdata_to_db(nodate, ['600000.SH']) is False


def test_risk_evaluation_concentration_and_overall():
    from evaluation.risk_evaluation import RiskEvaluator, RiskLevel, RiskMetric, RiskType
    ev = RiskEvaluator.__new__(RiskEvaluator)
    ev.risk_thresholds = ev._load_risk_thresholds()
    assert ev.evaluate_concentration_risk({'A': 0.0}) == {}
    assert ev.evaluate_concentration_risk({'A': True}) == {}
    m = ev.evaluate_concentration_risk({'A': 0.01})
    assert m['effective_assets'].value == pytest.approx(1.0)
    metrics = {f'm{i}': RiskMetric(f'm{i}', 0, RiskLevel.LOW, RiskType.MARKET, '')
               for i in range(7)}
    metrics['x'] = RiskMetric('x', 0, RiskLevel.EXTREME, RiskType.MARKET, '')
    assert ev._calculate_overall_risk_level(metrics) in ('high', 'extreme')
    with pytest.raises(ValueError):
        ev.evaluate_market_risk(pd.Series([0.01] * 30), confidence_levels=[0.90])
    assert ev.evaluate_market_risk(pd.Series([np.nan] * 30)) == {}


def test_selection_criteria_and_top_assets():
    from core.selection_strategies.selection_strategy_base import SelectionStrategyBase
    assert SelectionStrategyBase._validate_custom_criteria(
        {'max_pe_ratio_typo': 30}, {'max_pe_ratio'}) is False
    assert SelectionStrategyBase._validate_custom_criteria(
        {'max_pe_ratio': float('nan')}, {'max_pe_ratio'}) is False
    assert SelectionStrategyBase._validate_custom_criteria(
        {'min_pe_ratio': 50, 'max_pe_ratio': 30},
        {'min_pe_ratio', 'max_pe_ratio'}) is False


def test_execution_benchmark_identity_and_side():
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    eb = ExecutionBenchmarks()
    df = pd.DataFrame({'code': ['600000.SH', None, None],
                       'close': [10, 10, 10]})
    assert eb._identity_bad(df) is True
    assert eb._identity_bad(pd.DataFrame({'code': ['000001.SH']}),
                            symbol='000001') is True
    sell = eb.calculate_implementation_shortfall(10, 9, 100, side='sell')
    assert sell['implementation_shortfall'] > 0
    assert eb.calculate_implementation_shortfall(10, 9, 100, side='x')[
        'implementation_shortfall'] is None


def test_cost_model_direction_and_risk_metrics():
    from core.cost_model import CostModel
    cm = CostModel()
    with pytest.raises(ValueError):
        cm.execution_price(10, 'yes')
    with pytest.raises(ValueError):
        cm.fees(10000, is_sell=None)
    from core.risk_metrics import total_return
    with pytest.raises(ValueError):
        total_return([-2, -2])
    assert np.isnan(total_return([]))
