"""迭代6回归: B7滑点不钳/B10日内组合拒绝/B12袖套成本/P9租户CLI语义。"""
import pandas as pd
import pytest


def test_b7_fixed_slippage_not_clamped():
    from backtest.unified_backtest_engine import UnifiedBacktestEngine, PortfolioBacktestEngine
    eng = UnifiedBacktestEngine.__new__(UnifiedBacktestEngine)
    eng._execution_model_cached = 'fixed'
    df = pd.DataFrame({'low': [9.0], 'high': [10.0], 'close': [10.0]})
    assert eng._calculate_execution_price(df, 0, 10.0, True, 0.01) == pytest.approx(10.10)
    df2 = pd.DataFrame({'low': [10.0], 'high': [11.0], 'close': [10.0]})
    assert eng._calculate_execution_price(df2, 0, 10.0, False, 0.01) == pytest.approx(9.90)


def test_b10_intraday_portfolio_rejected():
    from backtest.unified_backtest_engine import UnifiedBacktestEngine, PortfolioBacktestEngine
    eng = PortfolioBacktestEngine.__new__(PortfolioBacktestEngine)
    idx = pd.to_datetime(['2024-01-02 09:31', '2024-01-02 10:00'])
    df = pd.DataFrame({'close': [10.0, 10.1]}, index=idx)
    with pytest.raises(ValueError, match='日内'):
        eng.run_portfolio_backtest({'600000': df}, {'600000': 1.0})


def test_b12_last_bar_cost_in_curve_and_config_rates():
    from core.services.ai_selection_backtest_service import (
        AISelectionBacktestService as S)
    idx = pd.bdate_range('2024-01-02', periods=3)
    eq = [pd.Series([100000, 120000, 120000], index=idx, name='a'),
          pd.Series([100000, 80000, 80000], index=idx, name='b')]
    c, _, w = S._simulate_sleeves(eq, 100000, 'daily')
    assert c.iloc[-1] < 100000
    c2, _, _ = S._simulate_sleeves(eq, 100000, 'daily',
                                  commission_pct=0.01, slippage_pct=0.01)
    assert c2.iloc[-1] < c.iloc[-1]


def test_p9_tenant_admin_semantics(tmp_path):
    from core.api_tenancy import TenantStore
    store = TenantStore(db_path=str(tmp_path / 't.db'))
    t, raw = store.create_if_absent('acme', 'starter')
    assert store.authenticate(raw).tenant_id == 'acme'
    with pytest.raises(ValueError):
        store.create_if_absent('acme')
    assert store.authenticate(raw) is not None
    t2, raw2 = store.rotate('acme')
    assert t2.plan == 'starter'
    assert store.authenticate(raw) is None
    assert store.authenticate(raw2) is not None
    rows = store.list_tenants()
    assert rows and 'key_hash' not in rows[0]
    with pytest.raises(ValueError):
        store.rotate('nope')
    assert store.revoke('acme')
    assert store.authenticate(raw2) is None
