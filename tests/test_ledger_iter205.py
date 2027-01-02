"""迭代205行为回归：别名互核/陈旧门/身份列大小写/终态大小写。"""
import math
import pandas as pd
import pytest


def test_beta_alpha_unequal_length_rejected():
    from core.risk_metrics import beta_alpha
    with pytest.raises(ValueError):
        beta_alpha([0.01, float('nan'), 0.03, 0.02], [0.01, 0.03, 0.02])


def test_signal_factory_unknown_info_not_empty():
    from core.signal.factory import SignalFactory
    info = SignalFactory.get_signal_info('nope')
    assert info.get('available') is False
    with pytest.raises(ValueError):
        SignalFactory.create_signal('ma_cross', params=[1, 2])


def test_stop_loss_loose_overwrite_rejected():
    from core.risk_control import RiskControlStrategy
    rc = RiskControlStrategy()
    assert rc.set_stop_loss_level('600000.SH', 100, 10.0, 9.5) is True
    assert rc.set_stop_loss_level('600000.SH', 100, 10.0, 5.0) is False
    assert rc.set_stop_loss_level('600000.SH', 100, 10.0, 5.0, force=True) is True


def test_take_profit_zero_position_no_price():
    from core.take_profit import AdaptiveTakeProfit
    df = pd.DataFrame({'close': [10.0] * 30, 'high': [10.5] * 30,
                       'low': [9.5] * 30, 'open': [10.0] * 30})
    tp = AdaptiveTakeProfit()
    result = tp.calculate_profit_price(df, {'position': 0, 'entry_price': 10.0})
    assert result is None or (isinstance(result, tuple) and result[0] is None)


def test_preprocessing_uppercase_no_cross_symbol_fill():
    from data.data_preprocessing import optimize_data_quality
    df = pd.DataFrame({
        'Symbol': ['600000.SH', '600000.SH', '000001.SZ', '000001.SZ'],
        'Date': pd.to_datetime(['2026-01-01', '2026-01-02'] * 2),
        'Close': [10.0, float('nan'), 20.0, float('nan')],
        'feat': [1.0, float('nan'), 100.0, float('nan')],
    })
    out = optimize_data_quality(df)
    close_col = 'close' if 'close' in out.columns else 'Close'
    sym_col = 'symbol' if 'symbol' in out.columns else 'Symbol'
    rows = out[out[sym_col] == '600000.SH']
    assert not (rows[close_col] == 20.0).any()


def test_money_manager_equity_alias_conflict():
    from core.money_manager import EnhancedMoneyManager
    mm = EnhancedMoneyManager()
    size = mm.calculate_position_size(
        pd.DataFrame({'close': [10.0] * 30}), 10.0, 9.0, 100000,
        position_info={'equity': 1e8, 'total_assets': 1000})
    assert size == 0


def test_risk_rules_stale_not_pass():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    mon = EnhancedRiskMonitor({})
    result = mon.check_risk_rules({
        'positions': [{'symbol': '600000.SH', 'market_value': 30000}],
        'portfolio_value': 100000, 'timestamp': '2020-01-01'})
    assert result.get('status') != 'PASS' or not result.get('assessed', True)
