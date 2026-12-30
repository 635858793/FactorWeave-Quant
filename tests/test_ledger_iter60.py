import os, sys
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
sys.path.insert(0,'.')
def test_parse_hybrid_nested():
    from gui.widgets.enhanced_ui.hybrid_recommendation_workers import parse_hybrid_response
    recs,err=parse_hybrid_response({'status':'ok','data':{'recommendations':[
        {'stock_code':'600519','score':0.8,'reason':'r','metadata':{'source':'smart'}}]}})
    assert err is None and recs[0]['title']=='600519' and recs[0]['source']=='smart' and recs[0]['id']=='600519'
    recs,err=parse_hybrid_response({'status':'degraded','data':{'recommendations':[]}})
    assert recs==[] and err  # degraded empty not true empty
    recs,err=parse_hybrid_response({'status':'empty','data':{'recommendations':[]}})
    assert recs==[] and err is None

def test_config_feature_schema_fixed():
    import pandas as pd
    from core.ai.config_recommendation_engine import ConfigRecommendationEngine
    eng=object.__new__(ConfigRecommendationEngine)
    eng.label_encoders={}
    hist=pd.DataFrame([{'max_workers':4,'batch_size':1000,'symbols_count':10,'data_source':'a','asset_type':'stock','frequency':'daily','created_at':'2026-12-30 10:00'}])
    cand=pd.DataFrame([{'max_workers':8,'batch_size':500,'symbols_count':10,'data_source':'a','asset_type':'stock','frequency':'daily'}])
    X1,_=eng._prepare_features(hist); X2,_=eng._prepare_features(cand)
    assert X1.shape[1]==X2.shape[1]==10

def test_predict_untrained_missing_not_default():
    from core.ai.config_recommendation_engine import ConfigRecommendationEngine
    eng=object.__new__(ConfigRecommendationEngine)
    eng.label_encoders={}; eng.trained_targets=set()
    eng.models={'success_rate':object(),'cpu_utilization':object()}; eng.scalers={}
    out=eng._predict_performance({'max_workers':4,'batch_size':1000,'symbols_count':1})
    assert out['success_rate'] is None and out['cpu_utilization'] is None
    assert out['is_default'] is True and 'success_rate' in out['missing']

def test_recommend_strategy_validation_and_codes(monkeypatch):
    import api_server
    from fastapi import HTTPException
    class Req: headers={}
    try:
        api_server.ai_recommend_strategy({'candidate_strategies':'MACD'}, Req()); assert False
    except HTTPException as e: assert e.status_code==422
    monkeypatch.setattr(api_server,'get_strategy_service',lambda: None)
    try:
        api_server.ai_recommend_strategy({}, Req()); assert False
    except HTTPException as e: assert e.status_code==503

def test_recommend_missing_metrics_not_ranked(monkeypatch):
    import api_server
    class Svc:
        _strategy_configs={}
        def evaluate_strategy_performance(self,sid,owner_id=None):
            return {'performance_stats':{'avg_total_return':0.1,'avg_sharpe_ratio':None,
                    'avg_max_drawdown':0.1},'consistency_score':0.5,'risk_adjusted_return':0.1,
                    'total_backtests':3,'valid_counts':{},'missing_counts':{'sharpe':3}}
    monkeypatch.setattr(api_server,'get_strategy_service',lambda: Svc())
    monkeypatch.setattr(api_server,'_owner_id',lambda r:'o1')
    class Req: headers={}
    out=api_server.ai_recommend_strategy({'candidate_strategies':['A']}, Req())
    assert out['recommended'] is None and out['status']=='degraded'
    assert out['strategy_scores']['A']['data_quality']=='insufficient_data'

def test_center_capability_config_and_unknown():
    from core.plugin_center import PluginCenter
    c=object.__new__(PluginCenter); c.plugin_configs={}
    cap=c._analyze_plugin_capability('mystery',object(),{'supported_data_types':['kline']})
    assert cap.supported_data_types and cap.supported_asset_types==[]  # no fabricated STOCK_A

def test_center_sync_deletes_gone():
    from core.plugin_center import PluginCenter
    c=object.__new__(PluginCenter)
    c.data_source_plugins={'gone':object()}; c.plugin_metrics={'gone':1}; c.plugin_status={'gone':1}
    c.plugin_configs={'gone':{}}; c.plugin_capabilities={'gone':1}; c.plugin_health={'gone':1}
    c.get_all_plugin_instances=lambda:{}
    c._build_capability_indexes=lambda:None
    assert c.sync_from_plugin_manager()>=1 and 'gone' not in c.data_source_plugins

def test_risk_nan_rejected():
    from core.risk_manager import RiskManager
    rm=RiskManager.__new__(RiskManager); rm.initialized=True; rm.current_positions={}; rm.peak_equity=0
    assert rm.check_trade(1,float('nan'),100000,amount=1000) is False
    assert rm.check_trade(1,10,float('inf'),amount=1000) is False

def test_order_cache_no_deadlock():
    import threading
    from core.trading.order_cache import OrderCache
    c=OrderCache(); out={}
    t=threading.Thread(target=lambda: out.update(n=len(c.get_all()))); t.start(); t.join(3)
    assert not t.is_alive() and out['n']==0

def test_invalid_code_unknown():
    from core.real_data_provider import RealDataProvider
    p=object.__new__(RealDataProvider)
    class DM:
        def get_kdata(self,**k): return []
    p.data_manager=DM(); p.logger=__import__('loguru').logger
    assert p._is_invalid_stock_code('600519') is None
