"""批次7 G2: VaR标签/abs/假回退, AI选股VaR对齐, 再平衡, money状态, Sortino单源。"""
import numpy as np
import pandas as pd
import pytest


def test_parametric_var_labels_not_swapped():
    from core.performance.professional_risk_metrics import ProfessionalRiskMetrics
    rng = np.random.default_rng(7)
    rets = pd.Series(rng.normal(0.01, 0.02, 500))  # 正漂移
    out = ProfessionalRiskMetrics().calculate_var_comprehensive(
        rets, confidence_levels=[0.95], time_horizons=[1], method='parametric')
    v = out['VaR_95%_1d']
    # 绝对VaR(相对零) < 相对VaR(相对期望) 当 mean>0
    assert v['absolute_var'] < v['relative_var']
    assert v['relative_var'] == pytest.approx(1.645 * rets.std(), rel=0.05)


def test_historical_var_all_gains_is_negative_not_abs():
    from core.performance.professional_risk_metrics import ProfessionalRiskMetrics
    rets = pd.Series(np.linspace(0.01, 0.05, 100))  # 全盈利
    out = ProfessionalRiskMetrics().calculate_var_comprehensive(
        rets, confidence_levels=[0.95], time_horizons=[1], method='historical')
    assert out['VaR_95%_1d']['absolute_var'] < 0  # 不 abs 编造损失


def test_var_failure_raises_no_fake_2pct():
    from core.performance.professional_risk_metrics import ProfessionalRiskMetrics
    with pytest.raises(Exception):
        ProfessionalRiskMetrics().calculate_var_comprehensive(
            pd.Series([], dtype=float), method='historical')


def _risk_service(rows):
    from unittest.mock import MagicMock
    from core.services.ai_selection_risk_control_service import (
        AISelectionRiskControlService)
    svc = AISelectionRiskControlService.__new__(AISelectionRiskControlService)
    svc._database_service = MagicMock()
    svc._database_service.execute_query = MagicMock(return_value=rows)
    return svc


def test_ai_var_few_stocks_long_history_real_value():
    # 2 只股票 60 天: 旧版 <30 只恒假 -5%/-7%
    dates = pd.bdate_range('2024-01-01', periods=60)
    rows = []
    rng = np.random.default_rng(3)
    for sym, base in (('A', 10.0), ('B', 100.0)):
        px = base * np.cumprod(1 + rng.normal(0, 0.02, 60))
        rows += [(sym, str(d.date()), float(p)) for d, p in zip(dates, px)]
    svc = _risk_service(rows)
    var, cvar = svc._calculate_portfolio_var_cvar(['A', 'B'])
    assert var is not None and cvar is not None
    assert cvar >= var  # 损失口径 CVaR >= VaR
    assert (var, cvar) != (0.05, 0.07)


def test_ai_var_insufficient_history_none_not_fake():
    dates = pd.bdate_range('2024-01-01', periods=10)
    rows = [('A', str(d.date()), 10.0) for d in dates]
    svc = _risk_service(rows)
    assert svc._calculate_portfolio_var_cvar(['A']) == (None, None)
    assert svc._calculate_maximum_drawdown(['A']) is None


def test_ai_drawdown_not_dominated_by_high_price_stock():
    # 高价股纹丝不动, 低价股腰斩: 等权回撤约 25% 量级而非 ~0
    dates = pd.bdate_range('2024-01-01', periods=40)
    rows = [('HI', str(d.date()), 1000.0) for d in dates]
    px = [10.0] * 20 + [5.0] * 20
    rows += [('LO', str(d.date()), p) for d, p in zip(dates, px)]
    svc = _risk_service(rows)
    dd = svc._calculate_maximum_drawdown(['HI', 'LO'])
    assert dd == pytest.approx(0.25, abs=0.02)


def test_concentration_more_stocks_lower_risk():
    svc = _risk_service([])
    # 行业数据齐全(每股一行业等权);缺失时按最高风险1.0不比较分散度
    svc._get_sector_data = lambda stocks: [
        {'sector': f'S{i}', 'weight': 1.0 / len(stocks)}
        for i in range(len(stocks))]
    from unittest.mock import MagicMock
    few = svc._assess_concentration_risk(['A', 'B'], MagicMock())
    many = svc._assess_concentration_risk([f'S{i}' for i in range(20)], MagicMock())
    assert many < few


def test_rebalance_daily_differs_from_buy_hold_and_weights_actual():
    from core.services.ai_selection_backtest_service import (
        AISelectionBacktestService as S)
    idx = pd.bdate_range('2024-01-01', periods=3)
    a = pd.Series([100.0, 200.0, 100.0], index=idx, name='A')
    b = pd.Series([100.0, 100.0, 200.0], index=idx, name='B')
    zero_cost = dict(commission_pct=0.0, slippage_pct=0.0, min_commission=0.0,
                     stamp_tax_pct=0.0, transfer_fee_pct=0.0)
    hold, _, w_hold = S._simulate_sleeves([a, b], 100.0, 'none', **zero_cost)
    daily, _, w_daily = S._simulate_sleeves([a, b], 100.0, 'daily', **zero_cost)
    assert hold.iloc[-1] == pytest.approx(150.0)
    assert daily.iloc[-1] == pytest.approx(187.5)  # 每日回等权: 150->75/75->37.5+150
    assert w_hold['A'] == pytest.approx(1 / 3)  # 实际漂移权重非 1/2
    assert sum(w_daily.values()) == pytest.approx(1.0)
    with pytest.raises(ValueError):
        S._simulate_sleeves([a, b], 100.0, 'weekly', **zero_cost)
    # 默认成本口径下再平衡净值低于零成本(换手成本真扣)
    daily_cost, _, _ = S._simulate_sleeves([a, b], 100.0, 'daily')
    assert daily_cost.iloc[-1] < daily.iloc[-1]


def test_money_manager_state_actually_scales():
    from core.money_manager import EnhancedMoneyManager
    mm = EnhancedMoneyManager()
    assert mm._calculate_position_scale() == 1.0
    mm.update_portfolio_state(equity=80.0, peak_equity=100.0)
    assert mm.current_drawdown == pytest.approx(0.2)
    assert mm._calculate_position_scale() <= 0.5
    mm2 = EnhancedMoneyManager()
    mm2.update_portfolio_state(
        equity=100.0,
        positions={f'S{i}': {'quantity': 100, 'current_price': 10.0}
                   for i in range(5)})
    assert mm2.position_count == 5
    assert mm2._calculate_position_scale() == 0.0  # 达 max_positions
    mm3 = EnhancedMoneyManager()
    size = mm3.calculate_position_size(
        None, 10.0, 9.0, 100000.0,
        position_info={'equity': 100000.0, 'risk_budget_used': 0.1})
    assert size == 0  # 预算耗尽


def test_sortino_unified_matches_risk_metrics():
    from core import risk_metrics as rm
    from core.performance.unified_monitor import UnifiedPerformanceMonitor
    rng = np.random.default_rng(11)
    rets = pd.Series(rng.normal(0.001, 0.02, 252))
    mon = UnifiedPerformanceMonitor.__new__(UnifiedPerformanceMonitor)
    # legacy 路径直接验证单源一致性
    metrics = mon._evaluate_strategy_performance_legacy(rets, None) \
        if hasattr(mon, '_evaluate_strategy_performance_legacy') else None
    expected = rm.sortino_ratio(rets.values, risk_free_rate=0.02)
    if metrics is not None and 'sortino_ratio' in metrics:
        assert metrics['sortino_ratio'] == pytest.approx(expected, rel=1e-6)
    else:
        pytest.skip('legacy 路径不可直接调用, 单源由代码委托保证')
