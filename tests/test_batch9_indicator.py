import numpy as np,pandas as pd,pytest
def _df(n=80):
    c=np.linspace(10,20,n);return pd.DataFrame({'open':c,'high':c+0.5,'low':c-0.5,'close':c,'volume':np.full(n,1000.0)},index=pd.date_range('2024-01-01',periods=n))
def test_parameter_def_and_plugins_instantiable(tmp_path):
    from core.indicator_extensions import ParameterDef,ParameterType
    d=ParameterDef('period',ParameterType.INTEGER,20,'周期',1,200)
    assert (d.description,d.min_value,d.max_value)==('周期',1,200)
    with pytest.raises(ValueError): ParameterDef('p',ParameterType.INTEGER,20,'x','bad',200)
    from plugins.indicators.custom_indicators_plugin import CustomIndicatorsPlugin
    from plugins.indicators.talib_indicators_plugin import TALibIndicatorsPlugin
    assert CustomIndicatorsPlugin(str(tmp_path)).get_supported_indicators()
    assert TALibIndicatorsPlugin().validate_parameters('SMA',{'bogus':1})[0] is False
def test_macd_rsi_delegate():
    from plugins.indicators.macd_indicator import MACDIndicatorPlugin
    from plugins.indicators.rsi_indicator import RSIIndicatorPlugin
    m=MACDIndicatorPlugin();assert m.initialize({});r=m.calculate(_df())
    assert np.isfinite(r['signal'].iloc[-1]) and abs(r['histogram'].iloc[-1]-2*(r['macd'].iloc[-1]-r['signal'].iloc[-1]))<1e-9
    q=RSIIndicatorPlugin();assert q.initialize({});assert q.calculate(_df())['rsi'].iloc[-1]==100.0
    with pytest.raises(ValueError): q.calculate(_df(),bogus=1)
def test_unified_failure_and_sandbox(tmp_path):
    from core.unified_indicator_service import UnifiedIndicatorService,_validate_ast
    svc=UnifiedIndicatorService.__new__(UnifiedIndicatorService)
    svc._indicator_plugins={};svc._cache_enabled=False
    svc.get_indicator=lambda n:None;svc.get_pattern=lambda n:None
    with pytest.raises((ValueError,RuntimeError)): svc.calculate_indicator('NOPE_XYZ',_df(),{})
    with pytest.raises(ValueError): svc._prepare_talib_inputs(_df(),'SMA',{'bogus':1})
    target=tmp_path/'evil.bin'
    for code in [f"def f(close):\n    close.values.tofile('{target}')\n    return close",
                 f"def f(df):\n    w=pd.ExcelWriter('{target}')\n    return df['close']",
                 f"def f(close):\n    x=np.memmap('{target}',mode='w+',shape=3)\n    return close"]:
        with pytest.raises(ValueError): _validate_ast(code)
    assert not target.exists()
def test_feature_pivot_and_hist():
    from features.advanced_indicators import add_advanced_indicators
    df=_df(60);out=add_advanced_indicators(df.copy())
    assert np.isnan(out['pivot_point'].iloc[0])
    assert abs(out['pivot_point'].iloc[1]-(df['high'].iloc[0]+df['low'].iloc[0]+df['close'].iloc[0])/3)<1e-9
    assert abs(out['macd_hist'].iloc[-1]-2*(out['macd'].iloc[-1]-out['signal'].iloc[-1]))<1e-9
    from core.services.feature_engineering import FeatureEngineer
    fe=FeatureEngineer();res=fe.generate_features(_df(60))
    assert res['ma250'].isna().all()  # 预热不伪造0
