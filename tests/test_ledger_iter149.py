import json, math
import numpy as np, pandas as pd, pytest

def test_tenant_admin_false_text_not_admin(tmp_path):
    from core.api_tenancy import TenantStore, hash_key
    db = str(tmp_path/'t.db'); st = TenantStore(db)
    st.register_hash('adm','pro',hash_key('k1'),allow_reserved=True,is_admin=True)
    import sqlite3
    c=sqlite3.connect(db); c.execute("UPDATE tenants SET is_admin='false'"); c.commit(); c.close()
    assert st.authenticate('k1').is_admin is False
    assert st.list_tenants()[0]['is_admin'] is False
    with pytest.raises(ValueError):
        st.register_hash('x','pro',hash_key('k2'),allow_reserved=True,is_admin='false')

def test_emergency_unknown_scope_no_liquidate():
    from core.risk.risk_event_subscribers import RiskEventSubscriber
    calls=[]
    class Ex:
        service_container=None
        def halt_trading(self,**k): calls.append('halt'); return True
        def is_halted(self): return True
        def emergency_liquidate(self,**k): calls.append('liq'); return {'success':True,'submitted':1}
    class OS:
        def cancel_all_active_orders(self,**k): calls.append('cancel'); return 0
    sub=RiskEventSubscriber.__new__(RiskEventSubscriber)
    sub._disposed=False; sub._resolve_executor=lambda: Ex(); sub._resolve_order_service=lambda: OS()
    audits=[]
    class AL:
        def _on_risk_emergency_liquidation(self,e,success,detail): audits.append((success,detail))
    sub._audit_logger=AL()
    class Ev: account_id=None; duration_minutes=30; alert={}
    sub._handle_risk_emergency_liquidation(Ev())
    assert calls==['halt'] and audits and audits[0][0] is False

def test_risk_alert_account_and_cooldown():
    from core.risk_alert import RiskAlertSystem
    ras=RiskAlertSystem(); seen=[]
    ras._publish_risk=lambda alert,event,**kw: seen.append((event,kw.get('account_id')))
    import datetime as _dt
    m={'account_id':'ACC1','timestamp':_dt.datetime.now().isoformat(),'var':-0.2,'es':-0.2,'market_risk':{'beta':-3,'sharpe_ratio':1},
       'sector_risk':{'herfindahl_index':0.1,'sector_exposure':{'x':-0.9}}}
    a1=ras.check_risk_alerts(m); a2=ras.check_risk_alerts(m)
    assert a1 and all(a['account_id']=='ACC1' for a in a1)
    assert any(a['metric']=='beta' for a in a1)
    assert any(a['metric']=='sector_exposure' for a in a1)
    n1=len(seen); assert n1>0
    # second round high/critical suppressed
    assert len(seen)==n1 or all(a.get('action_suppressed_cooldown') for a in a2 if a['level'] in ('high','critical'))

def test_preprocessing_label_panel_future():
    from data.data_preprocessing import optimize_data_quality, reduce_noise_with_filtering, create_features_targets, preprocess_data
    df=pd.DataFrame({'close':[1,2,3,4],'label':[1,np.nan,np.nan,-1],'y':[0,np.nan,1,1],'feat':[1.,np.nan,3,4]})
    out=optimize_data_quality(df); assert out['label'].isna().sum()==2 and out['y'].isna().sum()==1
    panel=pd.DataFrame({'symbol':['A']*3+['B']*3,'date':pd.date_range('2026-01-01',periods=3).tolist()*2,
                        'close':[10]*6,'feat':[100.,100,100,0,0,0]})
    f=reduce_noise_with_filtering(panel,columns=['feat'],window=3,method='sma')
    b=f[f.symbol=='B']['feat'].tolist(); assert math.isnan(b[0]) or b[0]==0
    assert b[-1]==0
    d=pd.DataFrame({'date':pd.to_datetime(['2026-01-03','2026-01-01','2026-01-02','2026-01-04']),
                    'close':[30.,10,20,40],'feat':[1.,2,3,4],'future_close':[9,9,9,9],'trade_date':[1,2,3,4]})
    X,y=create_features_targets(d,lookahead_periods=1)
    assert 'future_close' not in X.columns and 'trade_date' not in X.columns
    bad=preprocess_data(pd.DataFrame({'open':[1,1,1],'high':[1,1,1],'low':[1,1,1],
        'close':[0.,-5,10],'volume':[1,1,1],'adj_close':[10.,10,10]},
        index=pd.date_range('2026-01-01',periods=3)))
    assert not np.isinf(bad['adj_factor'].dropna()).any()

def test_benchmark_identity_span_twap():
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    from datetime import datetime, timedelta
    eb=ExecutionBenchmarks()
    df=pd.DataFrame({'code':['000001.SH']*3,'symbol':['000001.SZ']*3,
        'datetime':pd.date_range('2026-01-01 09:30',periods=3,freq='min'),
        'high':[10]*3,'low':[10]*3,'close':[10]*3,'volume':[100]*3})
    assert eb.calculate_vwap(df,datetime(2026,1,1,9,30),datetime(2026,1,1,9,32)) is None
    sparse=pd.DataFrame({'datetime':[datetime(2025,1,1),datetime(2026,1,1)],
        'high':[10.,20],'low':[10.,20],'close':[10.,20],'volume':[100,100]})
    assert eb.calculate_vwap(sparse,datetime(2025,1,1),datetime(2026,1,1)) is None
    bad=pd.DataFrame({'datetime':pd.date_range('2026-01-01 09:30',periods=3,freq='min'),
        'high':[5]*3,'low':[20]*3,'close':[100]*3,'volume':[100]*3})
    assert eb.calculate_vwap(bad,datetime(2026,1,1,9,30),datetime(2026,1,1,9,32)) is None

def test_professional_metrics_honest():
    from core.performance.professional_risk_metrics import ProfessionalRiskMetrics
    m=ProfessionalRiskMetrics()
    r=m.calculate_enhanced_profit_factor(pd.Series([0.0]*10),method='all')
    assert r['profit_factor_arithmetic'] is None and r['assessed'] is False
    with pytest.raises(ValueError):
        m.calculate_enhanced_profit_factor(pd.Series([0.01,-0.01]),method='bogus')
    s=m.calculate_sharpe_ratio_enhanced(pd.Series([0.01]*30))
    assert s['sharpe_ratio'] is None and s['performance_rating']=='Unknown'
    dd=m.calculate_maximum_drawdown_precise(pd.Series([-0.5,0.5],
        index=pd.date_range('2026-01-01',periods=2)))
    assert dd['recovery_date'] is None and dd['num_drawdown_periods']==1
    cv=m.calculate_conditional_var(pd.Series([0.0]*90+[0.01]*10),0.95)
    assert cv['tail_percentage']==pytest.approx(5.0)

def test_risk_metrics_beta_summarize():
    from core.risk_metrics import beta_alpha, summarize_returns
    with pytest.raises(ValueError):
        beta_alpha([0.01,0.02,0.03],[0.01,0.01,0.01])
    out=summarize_returns([1e308,1e308])
    assert out['assessed'] is False

def test_parameter_grid_unique_deterministic():
    from core.strategy.parameter_manager import ParameterRange, StrategyParameterManager
    assert ParameterRange(0,1,distribution='normal').generate_values(5,deterministic=True)== \
           ParameterRange(0,1,distribution='normal').generate_values(5,deterministic=True)
    with pytest.raises(ValueError):
        ParameterRange(0,1,values=[True,'x',999]).generate_values(3)
    opt=StrategyParameterManager.__new__(StrategyParameterManager)
    combos=opt._generate_parameter_combinations(
        {'a':ParameterRange(0,99,values=list(range(100))),'b':ParameterRange(0,1,values=[0,1])},100)
    assert len(combos)==100 and len({(c['a'],c['b']) for c in combos})==100

def test_continuous_identity_and_versions(tmp_path):
    from core.ai.continuous_learning_manager import PerformanceMonitor, ModelMetrics, ModelVersionManager
    from datetime import datetime
    pm=PerformanceMonitor()
    bad=ModelMetrics(model_id='OTHER',version='v1',accuracy=float('nan'),precision=0.5,recall=0.5,f1_score=0.5,timestamp=datetime.now())
    with pytest.raises(ValueError): pm.record_metrics('modelA',bad)
    good=ModelMetrics(model_id='modelA',version='v1',accuracy=0.9,precision=0.5,recall=0.5,f1_score=0.5,timestamp=datetime.now())
    for _ in range(10): pm.record_metrics('modelA',good)
    assert pm.check_performance_degradation('modelA',threshold=float('inf'))['assessed'] is False
    # version load identity
    data={'modelA':[{'model_id':'modelB','version':'v1','file_path':'x','config':{},'metadata':{},
        'created_at':datetime.now().isoformat(),'is_active':True,'is_baseline':False,
        'metrics':{'model_id':'modelB','version':'v1','accuracy':0.9,'precision':0.9,'recall':0.9,
                   'f1_score':0.9,'timestamp':datetime.now().isoformat(),'assessed':True}}]*2}
    (tmp_path/'versions.json').write_text(json.dumps(data))
    vm=ModelVersionManager(str(tmp_path))
    assert vm.versions.get('modelA')==[] and vm._load_degraded

def test_plugin_sdk_validate_and_template(tmp_path):
    from plugins.development.plugin_sdk import PluginSDK
    sdk=PluginSDK.__new__(PluginSDK)
    d=tmp_path/'p'; d.mkdir(); (d/'plugin.json').write_text(json.dumps(
        {'name':'','version':'','main_module':'','main_class':''}))
    assert sdk.validate_plugin_project(str(d))['valid'] is False
    (d/'plugin.json').write_text('["x"]')
    assert sdk.validate_plugin_project(str(d))['valid'] is False

def test_sentiment_strict_and_weights():
    from plugins.sentiment_data_sources.multi_source_sentiment_plugin import MultiSourceSentimentPlugin
    p=MultiSourceSentimentPlugin.__new__(MultiSourceSentimentPlugin)
    class D: pass
    from datetime import datetime as _dt221
    a=D(); a.source='x'; a.score=-0.1; a.value=90; a.timestamp=_dt221.now()
    b=D(); b.source='y'; b.score=1.0; b.value=10; b.timestamp=_dt221.now()  # iter221B:无时间戳=新鲜度未知剔除
    assert p._calculate_composite_score([a,b])==10.0

def test_backtest_strategy_rewrite_rejected():
    from backtest.backtest_optimizer import ParallelBacktestEngine
    eng=ParallelBacktestEngine(max_workers=1)
    data=pd.DataFrame({'code':['600000']*5,'close':[10.]*5,'signal':[0]*5})
    res0=eng.run_parallel_backtest({'000001.SZ':data},lambda d,**k:d,[{}])
    assert list(res0.values())[0]['status']=='failed'
    data2=pd.DataFrame({'close':[10.]*5,'signal':[0]*5})
    def evil(d,**k):
        d=d.copy(); d['close']=20; return d
    res=eng.run_parallel_backtest({'600000':data2},evil,[{}])
    assert list(res.values())[0]['status']=='failed'

def test_enhanced_monitor_unknown_and_cleanup():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    mon=EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    mon.config={}; mon._current_positions=[]; mon._pending_orders=[]
    mon._total_assets=None; mon._cash=None; mon._synced_account_id=None; mon._positions_synced_at=None
    r=mon.check_order_risk({'stock_code':'600000','order_price':10,'order_quantity':100,'order_type':'buy'})
    assert r['passed'] is False and r['assessed'] is False
    mon._disposed=True
    assert mon.start_monitoring() is False

def test_order_analyzer_export_escape(tmp_path):
    from core.trading.order_analyzer import OrderAnalyzer
    an=OrderAnalyzer.__new__(OrderAnalyzer)
    p=tmp_path/'r.json'
    assert an.export_report_to_json({'x':float('nan')},str(p)) is False
    c=tmp_path/'r.csv'
    assert an.export_report_to_csv({'overall_analysis':{'execution_analysis':{'a':'=cmd'}},
                                    'recommendations':['@SUM(1)']},str(c))
    txt=c.read_text(); assert "'=cmd" in txt and "'@SUM" in txt
