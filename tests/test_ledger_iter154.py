import math, pandas as pd, numpy as np, pytest
def test_ai_status_not_success():
    from core.services.ai_selection_integration_service import SelectionStatus
    # success logic mirrored: only completed
    for s in [None,SelectionStatus.PENDING,SelectionStatus.PARTIAL,SelectionStatus.EXPIRED]:
        st=s.value if s else "unknown"; assert (st=="completed") is False
def test_node_defaults_and_revive():
    from core.services.distributed_service import NodeInfo, DistributedTaskScheduler
    n=NodeInfo(node_id='n1',ip_address='10.0.0.1',port=9000)
    assert n.capabilities==[] and n.cpu_usage is None
    s=DistributedTaskScheduler.__new__(DistributedTaskScheduler)
    import threading; s.nodes={'n1':NodeInfo(node_id='n1',ip_address='10.0.0.1',port=9000,status='inactive')}; s._lock=threading.RLock(); s.http_bridge=None
    assert s.add_node(node=NodeInfo(node_id='n1',ip_address='10.0.0.2',port=9000,status='active')) is False
    assert s.nodes['n1'].status=='inactive'
    assert s.add_node(node=NodeInfo(node_id='n2',ip_address='10.0.0.3',port=9000,capabilities='backtest')) is False
def test_fund_holdings_wrong_id():
    from core.services.fund_service import FundService
    f=FundService.__new__(FundService); f._unified_data_manager=type('U',(),{'get_fund_holdings':lambda s,c,d:[{'fund_code':'OTHER','degraded':True}]})()
    f.get_from_cache=lambda k:None; f.set_to_cache=lambda k,v:(_ for _ in ()).throw(AssertionError('cached')); f._ensure_initialized=lambda:None
    assert f.get_fund_holdings('123456')==[]
def test_index_ambiguous():
    from core.services.index_service import IndexService
    s=IndexService.__new__(IndexService); s._ensure_initialized=lambda:None; s.get_from_cache=lambda k:None
    s.get_index_list=lambda:[{'code':'000001','market':'SZ','degraded':True},{'code':'000001','market':'SH'}]
    assert s.get_index_info('000001') is None
def test_optimizer_metrics_none():
    from backtest.strategy_optimizer import StrategyParameterOptimizer, OptimizationConfig
    o=StrategyParameterOptimizer()
    run=o.optimize(lambda p:(None,1.5),{'x':[1,2]})
    assert run.status=='failed' and o.get_best_parameters()==[]
    assert o.get_optimization_report() is not None
def test_vector_identity():
    from backtest.backtest_optimizer import VectorizedBacktestEngine
    df=pd.DataFrame({'date':pd.date_range('2026-01-01',periods=3),'close':[10.,10,10],'signal':[1,0,0],'symbol':['300001']*3,'code':['600000']*3,'volume':[1000]*3})
    with pytest.raises(ValueError): VectorizedBacktestEngine().run_vectorized_backtest(df,code='000001')
    df2=pd.DataFrame({'date':pd.date_range('2026-01-01',periods=3),'close':[True,True,True],'signal':[True,False,False],'volume':[1000]*3})
    with pytest.raises(ValueError): VectorizedBacktestEngine().run_vectorized_backtest(df2)
def test_panel_volume_suffix():
    from backtest.panel_engine import build_gate_masks
    with pytest.raises(ValueError): build_gate_masks(['300001.SH'],np.array([[10.]]),prev_close=np.array([[10.]]))
    m=build_gate_masks(['600000'],np.array([[10.],[10.]]),prev_close=np.array([[10.],[10.]]),volume=np.array([[np.nan],[np.nan]]))
    assert not m.can_buy.any()
def test_rsi_macd_bad():
    from core.indicators.indicators_algorithm import calc_rsi, calc_macd
    assert calc_rsi(pd.Series([100.]*30),14).isna().all()
    # iter207契约:负价域外抛ValueError,不再静默全NaN
    with pytest.raises(ValueError): calc_rsi(pd.Series([-1.]*30),14)
    with pytest.raises(Exception): calc_macd(pd.Series([10.]*40),fast=26,slow=12)
def test_signal_filters_fail_closed():
    from signals.signal_filters import filter_signals_by_strength, combine_signal_filters
    df=pd.DataFrame({'signal':[1,-1,2]})
    out=filter_signals_by_strength(df); assert (out['filtered_signal']==0).all()
    df2=pd.DataFrame({'signal':[1],'filtered_a':[-1]})
    assert combine_signal_filters(df2)['combined_signal'].iloc[0]==0
def test_routing_update_real_field(tmp_path):
    from core.services.routing_rule_manager import RoutingRuleManager, RoutingRuleConfig
    m=RoutingRuleManager.__new__(RoutingRuleManager); import threading; m._lock=threading.RLock(); m.rules={'r1':RoutingRuleConfig(rule_id='r1',name='x',description='',preferred_sources=['a'])}
    m._save_rule_to_config=lambda r:True; m._clear_cache=lambda:None
    assert m.update_rule('r1',{'target_sources':['b']}) is False
    assert m.update_rule('r1',{'preferred_sources':['b']}) is True and m.rules['r1'].preferred_sources==['b']
    assert m.update_rule('r1',{'condition_logic':'XOR'}) is False
def test_breakpoint_load_reject(tmp_path):
    from core.services.breakpoint_resume_manager import BreakpointResumeManager
    import json, os
    m=BreakpointResumeManager.__new__(BreakpointResumeManager); m.storage_path=str(tmp_path)
    (tmp_path/'t1.json').write_text(json.dumps({'task_id':'t1','task_name':'x','data_type':'k','frequency':'d','symbols':[],'status':'completed','progress':0,'created_at':'2026-01-01T00:00:00','last_updated':'2026-01-01T00:00:00'}))
    assert m._load_breakpoint('t1') is None
def test_prediction_record_validate():
    from core.services.prediction_tracking_service import PredictionTrackingService
    s=PredictionTrackingService.__new__(PredictionTrackingService)
    with pytest.raises(ValueError): s.record_prediction('m','price',{},'bad')
def test_grid_tuple_nan():
    from backtest.strategy_optimizer import ParameterGrid
    assert ParameterGrid({'x':(1,2)}).total_count()==2
    with pytest.raises(ValueError): ParameterGrid({'x':[float('nan')]}).generate()
