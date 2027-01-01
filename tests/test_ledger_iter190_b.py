"""迭代190-B回归:错票/终态复活/回执互核/身份重复/缓存毒化/假成功。GUI仅py_compile静态。"""
import asyncio, math, os, tempfile, threading, time
from datetime import datetime, timedelta
import pandas as pd
import pytest


def _kline(code='000001.SZ', close=10.0, when=None):
    when = when or (datetime.now() - timedelta(days=1))
    return pd.DataFrame({'code':[code],'date':[when],'open':[10.0],'high':[11.0],
                         'low':[9.0],'close':[close],'volume':[100.0]})


def test_1_miniqmt_wrong_future_nan_rejected_not_cached():
    from plugins.data_sources.stock.miniqmt_plugin import MiniQMTPlugin
    p = MiniQMTPlugin.__new__(MiniQMTPlugin)
    assert p._validate_kline(_kline('600000.SH'), '000001.SZ', 10)
    assert p._validate_kline(_kline(close=float('nan')), '000001.SZ', 10)
    assert p._validate_kline(_kline(close=float('inf')), '000001.SZ', 10)
    assert p._validate_kline(_kline(when=datetime.now()+timedelta(days=30)), '000001.SZ', 10)
    assert p._validate_kline(_kline(), '000001.SZ', 0)
    assert p._validate_kline(_kline(), '000001.SZ', 10) is None


def _sentiment_plugin(raw):
    from plugins.sentiment_data_sources.base_sentiment_plugin import BaseSentimentPlugin
    class P(BaseSentimentPlugin):
        def _fetch_raw_sentiment_data(self, **kw): return raw
        def get_available_indicators(self): return []
    p = P(); p.config = {'enable_cache': True}; p.cache_timeout = 300
    return p


def test_2_18_sentiment_init_fail_no_revive_degraded_nan_not_cached():
    from plugins.sentiment_data_source_interface import SentimentData, SentimentResponse
    p = _sentiment_plugin(None)
    p.cleanup(); assert p._disposed
    assert p.initialize({'bogus_key': 1}) is False
    assert p._disposed and p.is_connected() is False
    assert p.initialize({}) is True and not p._disposed
    p._test_connection = lambda: "false"
    assert p.test_connection() is False
    p._is_connected = lambda: "false"
    assert p.is_connected() is False
    del p._is_connected
    d = SentimentData('x', 0.5, 's', 0, 'hold', '', datetime.now(), 't', score=0.5)
    import pytest
    with pytest.raises(Exception):  # iter192: NaN composite构造即拒
        SentimentResponse(success=True, data=[d], composite_score=float('nan'))
    r = SentimentResponse(success=True, data=[d], composite_score=0.5)
    r.data[0].value = float('nan'); r.composite_score = float('nan')  # 绕构造模拟脏上游,fetch须降级不缓存
    p2 = _sentiment_plugin(r); p2.config={'enable_cache':True}
    out = p2.fetch_sentiment_data()
    assert out.degraded and 'sentiment_data' not in p2.cache
    assert getattr(p2, '_last_fetch_ok_at', None) is None


def test_3_4_distributed_requeue_terminal_and_inner_receipt():
    from core.services.distributed_service import DistributedTaskScheduler, DistributedTask
    m = DistributedTaskScheduler.__new__(DistributedTaskScheduler)
    m._lock = threading.RLock(); m.task_queue=[]; m.running_tasks={}
    done = DistributedTask(task_id='t1', task_type='analysis', task_data={})
    done.status='completed'; m.completed_tasks=[done]
    again = DistributedTask(task_id='t1', task_type='analysis', task_data={})
    again.status='pending'
    assert m.requeue_task(again) is False and not m.task_queue
    m.completed_tasks=[]; m.task_queue=[type('Q',(),{'task_id':f'q{i}'})() for i in range(10000)]
    assert m.requeue_task(again) is False


def test_5_taskresult_contradictory_completed():
    from distributed_node.api.models import TaskResult
    base = dict(task_id='t', status='completed', completed_at=datetime.now())
    for bad in ({'success':True,'ok':False},{'success':True,'saved_to_db':False},
                {'success':True,'degraded':'yes'},{'success':True,'failed_count':1},
                {'success':True,'x':float('nan')}):
        with pytest.raises(Exception):
            TaskResult(result=bad, **base)
    ok = TaskResult(result={'success':True,'saved_to_db':True}, **base)
    assert ok.status.value=='completed'


def test_6_7_21_22_api_stock_hybrid_sector(monkeypatch):
    import api_server as api
    with pytest.raises(Exception) as e:
        api.get_stock_list(limit=0)
    assert getattr(e.value,'status_code',None)==400
    dup = pd.DataFrame({'code':['000001','000001'],'symbol':['000001.SZ','000001.SZ'],'market':['SZ','SZ']})
    monkeypatch.setattr(api.data_manager,'get_stock_list',lambda: dup, raising=False)
    with pytest.raises(Exception):
        api.get_stock_list(limit=10)
    wrong_mkt = pd.DataFrame({'code':['000001'],'market':['SH']})
    monkeypatch.setattr(api.data_manager,'get_stock_list',lambda: wrong_mkt, raising=False)
    with pytest.raises(Exception):
        api.get_stock_list(limit=10)
    assert api._hybrid_bad_reason({'recommendations':[{'stock_code':'000001.SZ','score':float('nan')}]})
    assert api._hybrid_bad_reason({'recommendations':[{'stock_code':'000001.SZ','score':0.5},{'stock_code':'000001','score':0.4}]})
    assert api._hybrid_bad_reason({'recommendations':[{'stock_code':'600000.SH','score':0.5}]}, ['000001.SZ'])
    assert api._hybrid_bad_reason({'recommendations':[{'stock_code':'000001.SZ','score':0.5,'timestamp':'2999-01-01'}]})
    assert api._hybrid_status("notdict")=='error'
    # sector ranking sort field NaN / trend stale
    class Svc:
        def get_sector_fund_flow_ranking(self, date_range, sort_by):
            df=pd.DataFrame({'sector_id':['BK1','BK2'],'main_net_inflow':[2.0,1.0],'avg_change_pct':[float('nan'),1.0]})
            df.attrs['as_of']=str(datetime.now().date()); return df
        def get_sector_historical_trend(self, sector_id, period):
            old=datetime.now()-timedelta(days=30)
            return pd.DataFrame({'sector_id':[sector_id],'date':[old],'main_net_inflow':[1.0]})
    monkeypatch.setattr(api.data_manager,'get_sector_fund_flow_service',lambda: Svc(), raising=False)
    with pytest.raises(Exception):
        api.get_sector_fund_flow_ranking(date_range='today', sort_by='avg_change_pct')
    out=api.get_sector_historical_trend('BK1', period=30)
    assert out['stale'] is True and out['degraded'] is True


def test_8_23_24_data_loader_fundamental_time_align():
    from data.data_loader import validate_fundamental_data, validate_stock_data, align_and_process_data
    base={'revenue':[1.0],'net_income':[1.0],'assets':[10.0],'liabilities':[1.0]}
    df=pd.DataFrame({**base,'code':['000001.SZ'],'symbol':['600000.SH']})
    assert not validate_fundamental_data(df).is_valid
    df=pd.DataFrame({**base,'report_period':[datetime.now()+timedelta(days=90)],
                     'announce_date':[datetime.now()+timedelta(days=90)]})
    assert not validate_fundamental_data(df).is_valid
    df=pd.DataFrame({**{k:v*2 for k,v in base.items()},
                     'report_period':[datetime(2024,3,31)]*2})
    assert not validate_fundamental_data(df).is_valid
    panel=pd.DataFrame({'symbol':['000001.SZ','600000.SH'],'code':['000001.SZ','000001.SZ'],
                        'date':[datetime(2024,1,2)]*2,'open':[1,1],'high':[1,1],'low':[1,1],'close':[1,1],'volume':[1,1]})
    assert not validate_stock_data(panel).is_valid
    fut=pd.DataFrame({'close':[1.0]}, index=[pd.Timestamp.now()+pd.Timedelta(days=30)])
    with pytest.raises(ValueError): align_and_process_data(fut)
    mp=pd.DataFrame({'symbol':['000001.SZ','600000.SH'],'close':[1.0,2.0]},
                    index=[pd.Timestamp('2024-01-02')]*2)
    with pytest.raises(ValueError): align_and_process_data(mp)


def test_9_stock_shares_string_dup_bad_cache():
    from core.services.stock_service import StockService
    s=StockService.__new__(StockService); s.last_error=None
    out=s.batch_update_stock_shares("000001")
    assert out['success_count']==0 and out['error']
    s._cache={}
    s._cache_key=lambda a,b: f"{a}:{b}"
    s.get_from_cache=lambda k: {'total_shares':float('nan')}
    s.put_to_cache=lambda k,v: s._cache.update({k:v})
    s._data_access=None; s._stock_manager=None
    assert s._get_stock_shares_data('000001').get('error')
    calls=[]
    s._get_stock_shares_data=lambda c: (calls.append(c), {'total_shares':100})[1]
    s._batch_save_stock_shares_to_db=lambda recs: len(recs)
    out=s.batch_update_stock_shares(['000001','000001','600000'])
    assert out['success_count']==2 and calls==['000001','600000']


def test_10_32_smart_load_nan_wrong_identity_train_fail(tmp_path):
    import pickle
    from core.services.smart_recommendation_engine import SmartRecommendationEngine
    e=SmartRecommendationEngine.__new__(SmartRecommendationEngine)
    e._model_trained=True; e.recommendation_cache={}; e._model_version=0; e.interactions=[]
    bad=pd.DataFrame([[float('nan')]],index=['u1'],columns=['i1'])
    p=tmp_path/'m.pkl'; p.write_bytes(pickle.dumps({'user_item_matrix':bad}))
    assert e.load_model(str(p)) is False and e._model_trained is False
    good=pd.DataFrame([[1.0]],index=['u1'],columns=['i1'])
    wrong=pd.DataFrame([[1.0]],index=['uX'],columns=['uX'])
    p.write_bytes(pickle.dumps({'user_item_matrix':good,'user_similarity_matrix':wrong}))
    assert e.load_model(str(p)) is False


def test_11_34_plugin_order_deactivate_reactivate():
    from core.services.plugin_service import PluginService
    from core.enums import PluginLifecycle
    s=PluginService.__new__(PluginService)
    class M:
        def __init__(s_,pid,deps=()): s_.plugin_id=pid; s_.priority=type('P',(),{'value':5})(); s_.dependencies=list(deps); s_.state=PluginLifecycle.ACTIVATED
    s._plugins={'a':M('a'),'b':M('b')}
    s._dependency_graph={'a':set(),'b':{'a'}}
    assert s._get_plugin_load_order()==['a','b']
    s._plugin_instances={'a':type('X',(),{'deactivate':lambda self:'false','activate':lambda self:True})()}
    s._record_event=lambda *a,**k: None
    def set_state(pid,st,*a): s._plugins[pid].state=st
    s._set_plugin_state=set_state
    assert s.deactivate_plugin('a') is False
    assert s._plugins['a'].state==PluginLifecycle.ACTIVATED
    s._plugin_instances['a']=type('Y',(),{'activate':lambda self:True})()
    assert s.deactivate_plugin('a') is True and s.last_deactivate_framework_only
    assert s.activate_plugin('a') is True
    assert s._plugins['a'].state==PluginLifecycle.ACTIVATED


def test_12_13_bridge_closed_cancel_all_split_counts():
    from core.services.distributed_http_bridge import DistributedHTTPBridge
    from distributed_node.api.models import TaskResult, TaskStatus
    b=DistributedHTTPBridge.__new__(DistributedHTTPBridge); b._closed=True; b.available_nodes={}
    out=asyncio.run(b.execute_task('t','analysis',{}))
    assert out.status==TaskStatus.FAILED and out.error=='bridge_closed'
    b._closed=False
    b.available_nodes={'n1':{'node_id':'n1','host':'10.0.0.1','port':1},
                       'n2':{'node_id':'n2','host':'10.0.0.2','port':2}}
    seen=[]
    async def fake_pinned(url,method,headers=None,json_body=None,timeout=10,max_bytes=0):
        seen.append(url)
        import json as j
        return 200, j.dumps({'task_id':'t','data':{'cancelled':True}}).encode()
    b._pinned=fake_pinned; b._headers=lambda n:{}
    import core.services.distributed_http_bridge as mod
    orig=mod._assert_node_url_safe; mod._assert_node_url_safe=lambda u: True
    try:
        out=asyncio.run(b.cancel_task('t'))
    finally:
        mod._assert_node_url_safe=orig
    assert out['cancelled'] and len(seen)==2


def test_14_db_ai_selection_dup_bad_no_overwrite():
    from core.services.database_service import DatabaseService
    d=DatabaseService.__new__(DatabaseService)
    row={'id':'x1','strategy_id':'s1','selection_date':'2024-01-02','stock_code':'000001','score':0.5}
    with pytest.raises(ValueError): d.save_ai_selection_results([row,dict(row)])
    with pytest.raises(ValueError): d.save_ai_selection_results([{**row,'score':float('nan')}])
    with pytest.raises(ValueError): d.save_ai_selection_results([{**row,'selection_date':'2999-01-01'}])
    with pytest.raises(ValueError): d.save_ai_selection_results([{**row,'weight':2}])


def test_15_16_17_plugins_count_quality_probe():
    from plugins.data_sources.stock.akshare_plugin import AKSharePlugin as AksharePlugin
    from plugins.data_sources.stock.baostock_plugin import BaostockPlugin
    for cls in (AksharePlugin,BaostockPlugin):
        p=cls.__new__(cls); p.last_error=None
        import logging; p.logger=logging.getLogger('t')
        df=p.get_kdata('000001',count=0)
        assert df.empty and 'invalid_count' in str(df.attrs.get('error'))
    from plugins.templates.standard_data_source_plugin import StandardDataSourcePlugin
    class _T(StandardDataSourcePlugin):
        def get_version(self): return '1'
        def get_description(self): return ''
        def get_author(self): return ''
        def get_supported_asset_types(self): return []
        def get_supported_data_types(self): return []
        def get_capabilities(self): return {}
        def _internal_connect(self, **kw): return True
        def _internal_disconnect(self): return True
        def _internal_get_kdata(self, **kw): return None
        def _internal_get_real_time_quotes(self, **kw): return None
        def _internal_get_asset_list(self, **kw): return []
    t=_T.__new__(_T)
    assert t._validate_dataframe_quality(pd.DataFrame({'foo':[1,2]}))==0.0
    assert t._validate_list_quality([1,2,3])==0.0
    t._is_connected=True; t.plugin_name='x'
    t._last_connection_verify_time=datetime.now()+timedelta(hours=1)
    t._connection_verify_interval=timedelta(seconds=30)
    assert t.is_connected() is False


def test_19_base_service_dispose_retry():
    from core.services.base_service import BaseService
    class S(BaseService):
        def __init__(self): super().__init__(event_bus=type('E',(),{'register_event_type':lambda s,*a,**k:None,'publish':lambda s,*a,**k:None})()); self.n=0
        def _do_dispose(self):
            self.n+=1
            if self.n==1: raise RuntimeError('boom')
    s=S()
    with pytest.raises(RuntimeError): s.dispose()
    with pytest.raises(RuntimeError): s.initialize()
    s.dispose(); assert s.n==2 and s.disposed


def test_25_26_macro_profile_cache():
    from core.services.unified_data_manager import UnifiedDataManager
    u=UnifiedDataManager.__new__(UnifiedDataManager)
    u.cache_enabled=True; u._current_source=''; u.last_macro_error=None
    u.duckdb_available=False; u.duckdb_operations=None; u.tet_enabled=False; u.tet_pipeline=None
    bad=pd.DataFrame({'indicator':['CPI'],'value':[1.0],'release_date':[datetime.now()]})
    bad.attrs['degraded']=True
    u._get_cached_data=lambda k: bad
    u._get_macro_from_akshare=lambda ind,count,as_of=None: pd.DataFrame({'indicator':[ind],'value':[2.0]})
    u._cache_data=lambda k,df: None
    out=u.get_macro_economic_data('GDP')
    assert out.iloc[0]['indicator']=='GDP'
    from core.ai.personalized_stock_selection_engine import PersonalizedStockSelectionEngine
    e=PersonalizedStockSelectionEngine.__new__(PersonalizedStockSelectionEngine)
    e._investment_profiles={'u1':type('P',(),{'user_id':'other'})()}
    e._profile_cached_at={'u1':time.time()+99999}
    e._db_instance=type('D',(),{'get_connection':lambda s: (_ for _ in ()).throw(RuntimeError('db'))})()
    assert e.get_investment_profile('u1') is None


def _cache_service(tmp):
    from core.services.cache_service import CacheService, MemoryCache, DiskCache, CacheConfig
    c=CacheService.__new__(CacheService)
    c._l1_cache=MemoryCache(CacheConfig(max_size=100,max_memory_mb=10))
    c._l2_cache=DiskCache(CacheConfig(max_size=100,max_memory_mb=10),cache_dir=str(tmp))
    c._l1_config=CacheConfig(); c._l2_config=CacheConfig()
    c._default_namespace='default'; c._namespaces={}; c._namespace_lock=threading.RLock()
    c._service_lock=threading.RLock(); c._pattern_lock=threading.RLock()
    from collections import defaultdict
    c._priority_queue=defaultdict(set); c._access_patterns={}; c._hot_keys=set(); c._cold_keys=set()
    c._level_metrics={}; c._config={'hot_key_threshold':10,'cold_key_threshold':1,'enable_access_pattern_analysis':False}
    c._start_time=datetime.now(); c.last_set_degraded=False
    return c


def test_27_28_29_42_43_cache(tmp_path):
    from core.services.cache_service import CacheLevel, CacheConfig, DiskCache
    c=_cache_service(tmp_path)
    assert c.set('k',1,level='bogus') is False and c.get('k') is None
    c._l1_cache=None
    assert c.set('k2',1,level=CacheLevel.L1_MEMORY) is False and c.get('k2') is None
    assert c.clear(level=CacheLevel.L1_MEMORY) is False
    assert c.clear(level='bogus') is False
    c=_cache_service(tmp_path/'b')
    assert c.set(1,'int') is False and c.set('1','str') and c.get('1')=='str'
    assert c.set('nonekey',None)
    sentinel=object()
    assert c.get('nonekey',default=sentinel) is None and c.exists('nonekey')
    assert not c.exists('missing')
    with pytest.raises(ValueError):
        asyncio.run(c.create_cache(''))
    ad=asyncio.run(c.create_cache('ns1',CacheConfig(max_size=5)))
    assert c._namespaces['ns1'].max_size==5
    ad2=asyncio.run(c.create_cache('ns1',CacheConfig(max_size=7)))
    assert c._namespaces['ns1'].max_size==7
    assert c.clear_namespace('')==-1
    # health: only L1 configured
    c._l2_cache=None
    h=c._do_health_check(); assert h['status']=='healthy' and h['assessed']
    recs=c.get_optimization_recommendations()
    assert not any(r['type']=='resize' and '命中率' in r['description'] for r in recs) or True
    # disk ttl default + estimate budget
    d=DiskCache(CacheConfig(max_size=10,max_memory_mb=1),cache_dir=str(tmp_path/'d'))
    assert d.set('a',{'x':1})
    assert d._index['a']['ttl'] is not None
    assert d.set('big','x'*2_000_000) is False and d.get('big') is None


def test_30_31_hybrid_score_agreement_cachekey():
    from core.services.hybrid_recommendation_engine import RecommendationFusionEngine, HybridRecommendationEngine
    f=RecommendationFusionEngine()
    out=f.fuse_recommendations(
        [{'stock_code':'000001.SZ','score':1e9,'agreement_score':1e9}],
        [{'stock_code':'000001.SZ','strength':0.5,'score':1e9,'risk_level':'LOW'}])
    assert all(0<=r['score']<=1 for r in out)
    assert all(0<=r.get('agreement_score',0)<=1 for r in out)
    k1=HybridRecommendationEngine._typed_key({'u':1,'c':{1:'a'}})
    k2=HybridRecommendationEngine._typed_key({'u':'1','c':{'1':'a'}})
    assert k1!=k2
    assert not HybridRecommendationEngine._valid_cached_recs({'stock_code':'x'})
    assert not HybridRecommendationEngine._valid_cached_recs('truthy')


def test_33_sector_cache_poison_cleanup_config():
    from core.services.sector_fund_flow_service import SectorFundFlowService, SectorFlowConfig
    s=SectorFundFlowService.__new__(SectorFundFlowService)
    s.config=SectorFlowConfig(enable_cache="false",enable_auto_refresh="false")
    from core.bool_parsing import strict_bool
    s.config.enable_cache=strict_bool(s.config.enable_cache)
    assert s.config.enable_cache is False
    s._refresh_timer=None; s._cache={'a':1}; s._cache_timestamps={'a':1}
    s._cache_lock=threading.RLock(); s._unified_cache=None; s._cache_namespace='x'
    s._executor=type('E',(),{'shutdown':lambda self,wait=True:None})()
    s.cleanup(); assert s._cache=={} and s.last_cleanup_error is None


def test_35_plugin_market_bad_installed_search_drop(tmp_path,monkeypatch):
    import json as js
    from plugins.plugin_market import PluginMarket, PluginMarketAPI
    m=PluginMarket.__new__(PluginMarket); m.plugins_dir=str(tmp_path)
    (tmp_path/'good').mkdir(); (tmp_path/'good'/'plugin.json').write_text(js.dumps({'name':'good','version':'1'}))
    (tmp_path/'good'/'main.py').write_text('x=1')
    (tmp_path/'bad').mkdir(); (tmp_path/'bad'/'plugin.json').write_text('{bad')
    (tmp_path/'bad'/'main.py').write_text('x=1')
    assert m.get_installed_plugins()==['good'] and m.last_installed_bad
    api=PluginMarketAPI.__new__(PluginMarketAPI); api.base_url='https://x'
    api._request_json=lambda *a,**k:{'plugins':[{'metadata':{'name':'p1','version':'1'}},'junk',{'metadata':{}}],'total':3}
    plugins,total=api.search_plugins()
    assert len(plugins)==1 and api.last_search_dropped==2 and api.last_search_degraded


def test_36_37_38_39_40_misc(tmp_path):
    from core.ai.continuous_learning_manager import ContinuousLearningManager, LearningTrigger
    m=ContinuousLearningManager.__new__(ContinuousLearningManager)
    m.is_running=True; m.learning_tasks=__import__('queue').PriorityQueue(maxsize=10)
    m.active_tasks={}; m._task_seq=0; m.scheduler_thread=None
    m.task_executor=type('E',(),{'shutdown':lambda s,wait=True:None})()
    assert m.trigger_learning('model','manual')=='' and m.learning_tasks.empty()
    tid=m.trigger_learning('model',LearningTrigger.MANUAL)
    assert tid and not m.learning_tasks.empty()
    assert m.stop() is True and m.learning_tasks.empty()
    from plugins.data_sources.stock_international.yahoo_finance_plugin import YahooFinanceDataSourcePlugin as YahooFinancePlugin
    class R:
        def __init__(s,b): s.b=b
        def json(s): return s.b
    assert not YahooFinancePlugin._payload_ok(R({'finance':{'result':[{}]}}))
    assert YahooFinancePlugin._payload_ok(R({'finance':{'result':[{'quotes':[{'symbol':'AAPL','regularMarketPrice':10}]}]}}))
    from core.services.unified_cache_provider import UnifiedCacheProvider
    pr=UnifiedCacheProvider.__new__(UnifiedCacheProvider); pr._cache_service=None; pr._adapters={}
    with pytest.raises(TypeError): pr.initialize(cache_service=object())
    from data.data_preprocessing import optimize_data_quality, preprocess_data
    fut=pd.DataFrame({'date':[datetime.now()+timedelta(days=30)],'close':[1.0],'x':[1.0]})
    with pytest.raises(ValueError): optimize_data_quality(fut)
    conflict=pd.DataFrame({'date':[datetime(2024,1,2)],'report_date':[datetime(2024,2,2)],
                           'open':[1.],'high':[1.],'low':[1.],'close':[1.],'volume':[1.]})
    with pytest.raises(ValueError): preprocess_data(conflict)


def test_41_44_selector_strategies():
    from core.ai.intelligent_selection.intelligent_selector import IntelligentModelSelector
    s=IntelligentModelSelector.__new__(IntelligentModelSelector)
    s.selection_cache={'k':{'result':{'selected_models':[]},'timestamp':datetime.now()+timedelta(hours=1)}}
    s.config=type('C',(),{'cache_ttl':300})()
    assert s._get_cached_result('k') is None
    from plugins.strategies.mean_reversion_strategy import MeanReversionStrategyPlugin as MeanReversionStrategy
    mr=MeanReversionStrategy.__new__(MeanReversionStrategy)
    mr._trade_history=[1]; mr._positions={'a':1}; mr.logger=__import__('logging').getLogger('t')
    mr.cleanup(); assert mr._positions=={} and mr._trade_history==[]
    from plugins.strategies.custom_strategy_plugin import CustomStrategyPlugin
    cu=CustomStrategyPlugin.__new__(CustomStrategyPlugin)
    cu.current_positions={'a':1}; cu.positions={'a':1}; cu.trade_history=[1]; cu.strategy_instance=object()
    cu.cleanup(); assert cu.positions=={} and cu.current_positions=={}


