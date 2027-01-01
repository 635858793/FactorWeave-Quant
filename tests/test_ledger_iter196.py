# iter196 行为回归:空账户洗风控/重复身份键平仓/无持仓平仓/合并NaN身份/ffill陈旧上限/质量Inf
import pandas as pd
import pytest


def test_money_empty_account_id_no_wash():
    from core.money_manager import EnhancedMoneyManager
    mm = EnhancedMoneyManager()
    mm.update_portfolio_state(equity=100.0, account_id='A')
    mm.update_portfolio_state(equity=50.0, account_id='A')
    assert mm.current_drawdown == pytest.approx(0.5)
    snap = mm.update_portfolio_state(equity=50.0, account_id='')
    assert snap.get('error') == 'invalid_account_id'
    assert mm.peak_equity == 100.0
    assert mm.current_drawdown == pytest.approx(0.5)
    snap = mm.update_portfolio_state(equity=50.0, account_id=False)
    assert snap.get('error') == 'invalid_account_id'
    assert mm.current_drawdown == pytest.approx(0.5)


def test_risk_duplicate_identity_keys_closing():
    from core.risk_manager import RiskManager
    rm = RiskManager()
    rm.current_positions = {'600000': 100, '600000.SH': 100}
    assert rm.check_trade(-1, 10.0, 100000.0, is_closing=True,
                          stock_code='600000', amount=2000.0) is True


def test_risk_closing_without_position_rejected():
    from core.risk_manager import RiskManager
    rm = RiskManager()
    rm.current_positions = {}
    assert rm.check_trade(-1, 10.0, 100000.0, is_closing=True,
                          stock_code='600000', amount=10000000.0) is False
    assert rm.check_trade(-1, 10.0, 100000.0, is_closing=True,
                          stock_code='600000', amount=5000.0,
                          external_position_amount=5000.0) is True


def test_merge_nan_identity_rejected():
    from data.data_loader import merge_chunk_data
    kline = pd.DataFrame({'date': pd.to_datetime(['2026-01-01', '2026-01-02']),
                          'symbol': ['600000', '600000'], 'close': [10.0, 10.5]})
    src = pd.DataFrame({'date': pd.to_datetime(['2026-01-01', '2026-01-02']),
                        'symbol': ['600000', None], 'factor': [1.0, 2.0]})
    with pytest.raises((ValueError, Exception)):
        merge_chunk_data(kline, src, 'factor')


def test_ffill_stale_cap():
    from data.data_loader import align_and_process_data
    df = pd.DataFrame({'value': [1.0, 2.0]},
                      index=pd.to_datetime(['2020-01-01', '2025-01-01']))
    out = align_and_process_data(df, method='ffill')
    assert pd.isna(out.loc['2024-12-31', 'value'])
    assert out.attrs.get('degraded') or out.attrs.get('stale_ffill_rows')


def test_quality_inf_not_full_completeness():
    from core.services.enhanced_data_quality_monitor import EnhancedDataQualityMonitor
    mon = EnhancedDataQualityMonitor.__new__(EnhancedDataQualityMonitor)
    df = pd.DataFrame({'close': [10.0, float('inf')], 'volume': [100, 100]})
    score = mon._calculate_completeness(df)
    assert score is None or score < 1.0
