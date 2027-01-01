import math
import numpy as np, pandas as pd, pytest

def test_take_profit_imports_and_prm_reason():
    from core.take_profit import AdaptiveTakeProfit
    tp = AdaptiveTakeProfit()
    idx = pd.date_range('2024-01-01', periods=30)
    df = pd.DataFrame({'open':[10.]*30,'high':[10.2]*30,'low':[9.8]*30,'close':[10.]*30,'volume':[1000]*30}, index=idx)
    val = tp.calculate_profit_price(df, 10.0, {'position': 100})
    assert val is None or (isinstance(val,(int,float)) and val > 10.0)

def test_risk_alert_var_sign():
    from core.risk_alert import RiskAlertSystem
    r = RiskAlertSystem.__new__(RiskAlertSystem)
    assert len(r._check_var_es(0.06, 0.08)) == 2
    assert r._check_var_es(-0.06, -0.08) == []

def test_node_health_none_heartbeat():
    from distributed_node.api.models import NodeHealth
    assert NodeHealth(node_id='n', node_name='x', last_heartbeat=None).last_heartbeat is None

def test_masking_nested():
    from core.services.data_masking_service import DataMaskingService
    m = DataMaskingService(); m.initialize()
    out = m.mask_data({'password': {'value': 'secret123'}, 'phone': ['13812345678'], 'email': 'ab@example.com'},
                      ['password', 'phone', 'email'])
    assert 'secret123' not in str(out) and '13812345678' not in str(out)
    assert out['email'].startswith('a***@')

def test_handle_outliers_identity_and_panel():
    from data.data_loader import handle_outliers
    df = pd.DataFrame({'symbol': [1.0, 2.0]*10+[600000.0], 'revenue': [100.]*20+[10000.]})
    out = handle_outliers(df)
    assert out['symbol'].iloc[-1] == 600000.0

def test_unknown_identity_not_filled_or_labeled():
    from data.data_preprocessing import optimize_data_quality, prepare_features_and_labels
    df = pd.DataFrame({'symbol': [None]*3, 'close': [10., 11, 12], 'feat': [111., np.nan, np.nan]})
    out = optimize_data_quality(df)
    assert out['feat'].iloc[0] == 111.0 and pd.isna(out['feat'].iloc[1])
    df2 = pd.DataFrame({'symbol': [None]*4, 'close': [10., 11, 100, 101], 'feat': [1., 2, 3, 4]})
    out2, _ = prepare_features_and_labels(df2, future_period=1)
    assert out2['future_return'].isna().all()

def test_merge_identity_no_broadcast():
    from data.data_loader import merge_chunk_data
    idx = pd.to_datetime(['2024-01-02', '2024-01-02'])
    chunk = pd.DataFrame({'symbol': ['A', 'B'], 'close': [1., 2]}, index=idx)
    fund = pd.DataFrame({'symbol': ['A'], 'revenue': [111.]}, index=pd.to_datetime(['2024-01-02']))
    out = merge_chunk_data(chunk, fund, 'fund_')
    assert out.loc[out['symbol'] == 'B', 'fund_revenue'].isna().all()

def test_macro_validate_empty_nan():
    from data.data_loader import validate_macroeconomic_data
    assert not validate_macroeconomic_data(pd.DataFrame(columns=['gdp_growth','inflation','unemployment','interest_rate'])).is_valid
    assert not validate_macroeconomic_data(pd.DataFrame({'gdp_growth':[np.nan],'inflation':[np.inf],'unemployment':[1.],'interest_rate':[1.]})).is_valid

def test_asset_identifier_strict():
    from core.asset_type_identifier import AssetTypeIdentifier
    a = AssetTypeIdentifier()
    assert not a.is_valid_symbol('GARBAGE123XYZ') and not a.is_valid_symbol('600000.SZ')
    assert a.is_valid_symbol('600000.SH') and a.is_valid_symbol('920799.BJ')
    with pytest.raises(ValueError):
        a.batch_identify_asset_types('AAPL')
    with pytest.raises(ValueError):
        a.identify_asset_type_by_exchange('AAPL', 'SSE')

def test_period_unknown_rejected():
    from core.plugin_types import Period
    assert Period.to_duckdb_frequency('60m') == '60min'
    with pytest.raises(ValueError):
        Period.to_duckdb_frequency('4h')

def test_trading_engine_odd_close_and_position_price():
    from core.trading_engine import Position, PositionType
    p = Position('600000.SH', PositionType.LONG, 100, 10.0, 10.0)
    with pytest.raises(ValueError):
        p.update_price(float('nan'))

def test_config_nan_rejected():
    from core.config import validate_config
    assert not validate_config({'version': 'garbage', 'trading': {}, 'data': {}})

def test_weak_api_key():
    from distributed_node.node_config import is_strong_api_key
    assert not is_strong_api_key('a'*16)
    assert not is_strong_api_key('1234567890123456')
    assert not is_strong_api_key('passwordpassword')
    assert is_strong_api_key('Xk9$mQ2!vR7#zLp4&nW8')

def test_kline_validation_tz_and_bounds():
    from plugins.data_sources.crypto._kline_validation import validate_kline_df
    idx = pd.to_datetime(['2024-06-01'], utc=True)
    df = pd.DataFrame({'open':[1.],'high':[1.],'low':[1.],'close':[1.]}, index=idx)
    assert not validate_kline_df(df).empty
    assert validate_kline_df(df, '2024-01-01', '2024-01-31').attrs.get('error')
    df2 = pd.DataFrame({'open':[1.],'high':[1.],'low':[1.],'close':[1.]}, index=[0])
    assert validate_kline_df(df2).attrs.get('error')

def test_singleton_conflict():
    from core.services.singleton_protection import SingletonMeta
    class S(metaclass=SingletonMeta):
        def __init__(self, name): self.name = name
    SingletonMeta.clear_instance(S)
    assert S('first').name == 'first'
    with pytest.raises(RuntimeError):
        S('second')
    SingletonMeta.clear_instance(S)
