"""迭代165行为级回归:信号过滤/身份/约束/回执真实性。"""
import numpy as np
import pandas as pd
import pytest


def test_signal_filters_empty_and_unknown_regime_fail_closed():
    from signals.signal_filters import (filter_signals_by_strength,
        combine_signal_filters, filter_signals_by_market_regime,
        filter_signals_by_volatility, apply_confirmed_reversal_filter)
    df = pd.DataFrame({'signal':[1,-1,1],'buy_prob':[.9,.1,.9],'sell_prob':[.1,.9,.1]})
    assert (filter_signals_by_strength(df, strength_cols=[])['filtered_signal']==0).all()
    assert (combine_signal_filters(df, filter_cols=[])['combined_signal']==0).all()
    df2 = pd.DataFrame({'signal':[1,-1,2],'market_regime':[np.nan,999,'x']})
    assert (filter_signals_by_market_regime(df2)['filtered_by_regime']==0).all()
    df3 = pd.DataFrame({'signal':[1],'volatility_regime':[9.0],'buy_prob':[np.nan],'sell_prob':[.1]})
    assert filter_signals_by_volatility(df3)['filtered_by_volatility'].iloc[0]==0
    with pytest.raises(ValueError):
        filter_signals_by_volatility(df3, threshold=float('nan'))
    df4 = pd.DataFrame({'signal':[1,1,-1],'trend_reversal':[1,0,-1]}, index=[0,0,1])
    out = apply_confirmed_reversal_filter(df4)
    assert out['reversal_filtered_signal'].tolist()[0]==1


def test_signal_generation_identity_bool_and_optimize():
    from signals.signal_generation import generate_enhanced_trading_signals, optimize_signal_generation
    with pytest.raises(ValueError):
        generate_enhanced_trading_signals(pd.DataFrame(
            {'symbol':['000001.SZ',None],'predictions':[1,1]}))
    with pytest.raises(ValueError):
        generate_enhanced_trading_signals(pd.DataFrame({'predictions':[True,True]}))
    with pytest.raises(ValueError):
        optimize_signal_generation(pd.DataFrame(
            {'buy_prob':[2.0],'sell_prob':[.1],'hold_prob':[np.nan]}))
    src = pd.DataFrame({'close':[1.0]})
    out = optimize_signal_generation(src)
    assert out is not src and out.attrs.get('degraded')=='prob_cols_missing'


def test_mode_context_identity_metadata_dates():
    from core.trading.trading_mode import ModeContext, TradingMode
    with pytest.raises(ValueError):
        ModeContext(mode=TradingMode.LIVE, config={'mode':'backtest'})
    with pytest.raises(ValueError):
        ModeContext(mode='live')
    meta={'x':[1]}
    ctx=ModeContext(mode=TradingMode.PAPER, metadata=meta)
    meta['x'].append(99)
    assert ctx.metadata['x']==[1]
    with pytest.raises(ValueError):
        ModeContext.create_backtest(start_date='2099-01-01', end_date='2000-01-01')


def test_smart_data_slots_budget():
    from backtest.resource_manager import SmartDataManager
    class S:
        __slots__=('data',)
        def __init__(self): self.data=list(range(100000))
    m=SmartDataManager(max_cache_bytes=10000)
    assert m._estimate_bytes(S())>10000
    assert m.cache_data('k', S()) is False


def test_dependency_type_and_optional_version():
    from core.strategy.strategy_dependency_manager import (
        StrategyDependencyManager, DependencyType)
    m=StrategyDependencyManager()
    m.register_strategy(' A ')
    assert m.get_strategy_version('A') is not None
    with pytest.raises(ValueError):
        m.add_dependency('A','B',dependency_type=1)
    m.add_dependency('A','OPT',dependency_type=DependencyType.OPTIONAL,
                     version_requirement='>=1.0')
    ok,errs=m.validate_strategies(['A'])
    assert ok, errs


def test_benchmark_future_window():
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    df=pd.DataFrame({'symbol':['600000.SH']*3,
        'date':pd.to_datetime(['2099-01-01','2099-01-02','2099-01-03']),
        'open':[10,10,10],'high':[11,11,11],'low':[9,9,9],'close':[10,10,10],
        'volume':[100,100,100]})
    b=ExecutionBenchmarks()
    from datetime import datetime
    assert b.calculate_twap(df,datetime(2099,1,1),datetime(2099,1,3)) is None
    assert b.last_twap_degraded=='future_window'


def test_selection_constraints_nan_and_ensemble():
    from core.ai.intelligent_selection.selection_strategy import (
        ConstraintHandler, SelectionCriteria, EnsembleBuilder, RankedOption)
    crit=SelectionCriteria('x',{},0.9,100,0.9,['a'],ensemble_size=-1)
    h=ConstraintHandler({'constraints':{'min_accuracy':0.9,'max_latency':100}})
    bad={'accuracy_score':float('nan'),'latency':float('nan')}
    assert h.apply_constraints([bad],crit)==[]
    h2=ConstraintHandler({'constraints':{'typo_constraint':1}})
    good={'accuracy_score':0.95,'latency':10}
    assert h2.apply_constraints([good],crit)==[]
    opts=[RankedOption(str(i),1.0,0.5,i+1,{}) for i in range(3)]
    assert EnsembleBuilder({}).build_ensemble(opts,crit)==[]


def test_market_detector_window():
    from core.ai.intelligent_selection.market_detector import (
        TrendStrengthAnalyzer, LiquidityStateAssessor)
    close=[10.0]*50+[10.0+i*0.2 for i in range(50)]
    df=pd.DataFrame({'close':close})
    a=TrendStrengthAnalyzer({'lookback_period':50,'strong_threshold':0.8,'weak_threshold':0.2})
    r=a.analyze(df,{})
    assert r.strength is not None and r.strength>0.01
    liq=LiquidityStateAssessor({}).assess({'volume':[True,True,True]})
    assert liq.score is None


def test_level2_future_quote_and_eastmoney_identity():
    from plugins.data_sources.stock.level2_realtime_plugin import Level2RealtimePlugin
    p=Level2RealtimePlugin.__new__(Level2RealtimePlugin)
    p._callbacks={'000001':[]}; p._subscriptions={}; p._quote_cache={}
    from datetime import datetime,timedelta
    q={'last_price':10.0,'timestamp':datetime.now()+timedelta(days=365)}
    assert p._cache_quote('000001',q) is False
    assert p._cache_quote('000001',{'last_price':10.0,'timestamp':datetime.now()}) is True
    p._quote_cache.clear()
    p._handle_eastmoney_message({'data':{'diff':[
        {'f12':'000001','f13':1,'f2':11,'f5':100,'f6':1000},
        {'f12':'000001','f13':0,'f2':12,'f5':None,'f6':1000},
        {'f12':'000001','f13':0,'f2':13,'f5':100,'f6':1000}]}})
    assert p._quote_cache['000001']['last_price']==13


def test_fundamental_market_conflict(monkeypatch):
    import data.data_loader as dl
    class Stock: code='000001'; market='SH'
    with pytest.raises(Exception):
        dl.fetch_fundamental_data(Stock(), use_cache=False)


def test_distributed_models_strict():
    from distributed_node.api.models import NodeRegistration, NodeHealth
    with pytest.raises(Exception):
        NodeRegistration(node_id='n',node_name='n',host='h',port=True)
    with pytest.raises(Exception):
        NodeHealth(node_id='n',node_name='n',uptime_seconds=float('inf'))
    with pytest.raises(Exception):
        NodeRegistration(node_id='n',node_name='n',host='h',port=1,
                         capabilities=['x'*10000])


def test_plugin_metadata_live_ref():
    from plugins.plugin_market import _metadata_from_dict
    src={'name':'p','dependencies':['a'],'tags':['t']}
    m=_metadata_from_dict(src)
    m.dependencies.append('POISON')
    assert src['dependencies']==['a']
    with pytest.raises(ValueError):
        _metadata_from_dict({'name':123})
