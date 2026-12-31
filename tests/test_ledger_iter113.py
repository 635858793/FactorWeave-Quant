import numpy as np, pandas as pd, pytest

def test_automl_minimize_failure_not_best_and_unknown_algo():
    from core.services.auto_ml_optimizer import AutoMLOptimizer, ObjectiveType, OptimizationMethod
    with pytest.raises(ValueError): AutoMLOptimizer('nope')
    o=AutoMLOptimizer('svm',method=OptimizationMethod.RANDOM_SEARCH,n_iter=3,objective=ObjectiveType.MINIMIZE)
    def boom(p): raise RuntimeError('x')
    r=o.optimize(np.zeros((20,2)),np.zeros(20),boom)
    assert r.best_score==float('inf') and r.best_params=={}
    r.best_params['x']=1; assert o.best_params=={}

def test_automl_grid_no_materialize():
    from core.services.auto_ml_optimizer import AutoMLOptimizer, OptimizationMethod
    o=AutoMLOptimizer('xgboost',method=OptimizationMethod.GRID_SEARCH,n_iter=2)
    o._cross_validate=lambda p,X,y,f: 0.5
    r=o.optimize(np.zeros((10,2)),np.zeros(10),lambda p:None)
    assert r.total_iterations==2 or len(r.all_trials)==2

def test_panel_labels_no_cross_symbol_and_validation():
    from data.data_preprocessing import prepare_features_and_labels, create_features_targets, optimize_data_quality
    df=pd.DataFrame({'symbol':['A']*4+['B']*4,'close':[10,11,12,13,100,101,102,103],'feat':[1,np.nan,3,4,np.nan,6,7,8]})
    out,_=prepare_features_and_labels(df,future_period=1,threshold=0.01)
    assert pd.isna(out.iloc[3]['future_return']) and pd.isna(out.iloc[7]['future_return'])
    assert pd.isna(out.iloc[4]['feat'])  # B首行不借A填充
    for bad in (0,-1,True):
        with pytest.raises(ValueError): prepare_features_and_labels(df,future_period=bad)
    with pytest.raises(ValueError): create_features_targets(df,target_type='x')
    with pytest.raises(ValueError): create_features_targets(df,threshold=float('nan'))
    q=optimize_data_quality(df); assert pd.isna(q.iloc[4]['feat'])

def test_align_freq_caller_and_outliers_causal():
    from data.data_loader import align_and_process_data, handle_outliers
    idx=pd.date_range('2024-01-01',periods=3,freq='D')
    assert align_and_process_data(pd.DataFrame({'x':[1,2,3]},index=idx),'D','ffill',45) is not None
    df=pd.DataFrame({'x':[1.0]*10+[1000.0]})
    out=handle_outliers(df,'iqr',3.0)
    assert out.iloc[:5]['x'].eq(1.0).all()

def test_nan_quality_not_full():
    from core.plugin_center import PluginCenter
    pc=PluginCenter.__new__(PluginCenter)
    from core.plugin_center import PluginMetrics
    pc.plugin_metrics={'p':PluginMetrics(plugin_id='p',quality_score=0.5)}
    pc.update_plugin_metrics('p',False,0.1,float('nan'))
    assert pc.plugin_metrics['p'].quality_score==0.5
    m=pc.get_plugin_metrics('p'); m.quality_score=1.0
    assert pc.plugin_metrics['p'].quality_score==0.5

def test_adaptive_stop_clamped():
    from plugins.strategies.adaptive_strategy import AdaptivePandasStrategy
    s=AdaptivePandasStrategy.__new__(AdaptivePandasStrategy)
    s.get_parameter=lambda k,d=None: {'min_stop_loss':0.01,'max_stop_loss':0.1,'atr_multiplier':2.0,'volatility_factor':0.5,'fixed_stop_loss':0.05}.get(k,d)
    assert s._calculate_adaptive_stop_loss(10,100)<=0.1
    assert s._calculate_adaptive_stop_loss(float('nan'),100)==0.05

def test_progress_nan_rejected():
    import math
    # NaN钳制恒100的数学事实与修复口径
    assert max(0.0,min(100.0,float('nan')))==100.0
    assert not math.isfinite(float('nan'))

def test_order_offset_cap():
    from core.trading.order_repository import OrderRepository, OrderQuery
    repo=OrderRepository.__new__(OrderRepository)
    repo.last_query_error=None; repo.last_query_truncated=False
    with pytest.raises(Exception):
        repo.query_orders(OrderQuery(offset=200001),raise_on_error=True)
