import os, sys
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
sys.path.insert(0,'.')
import pandas as pd
from datetime import datetime, timedelta

def test_miniqmt_cache_key_ttl_poison():
    from plugins.data_sources.stock.miniqmt_plugin import MiniQMTPlugin
    p=MiniQMTPlugin(); calls=[]
    class XT:
        def get_market_data(self, stock_list, period, start_time=None, end_time=None, count=None):
            calls.append((period,start_time,end_time,count))
            return pd.DataFrame({'close':[float(count or 1)]})
    p._xtdata=XT()
    a=p.get_kline_data('600519','1d',count=10); b=p.get_kline_data('600519','1d',count=999)
    assert len(calls)==2 and a['close'].iloc[0]==10 and b['close'].iloc[0]==999
    a.loc[0,'close']=777
    c=p.get_kline_data('600519','1d',count=10)
    assert c['close'].iloc[0]==10  # copy not poisoned
    p._quote_cache['X']=(datetime.now()-timedelta(days=30),{'symbol':'X','last_price':1})
    class XT2:
        def get_market_data(self,**k): return pd.DataFrame({'lastPrice':[2.0]})
    p._xtdata=XT2()
    assert p.get_realtime_quote('X')['last_price']==2.0  # expired refetch
    p._on_quote_update({'Y':pd.DataFrame()})
    assert 'Y' not in p._quote_cache
    p.config.enable_cache=False; p._xtdata=XT()
    p.get_kline_data('600519','1d',count=10); p.get_kline_data('600519','1d',count=10)
    assert len(calls)==4

def test_yahoo_interval_and_kdata(monkeypatch):
    import types
    from plugins.data_sources.stock_international.yahoo_finance_plugin import YahooFinanceDataSourcePlugin
    seen={}
    class Ticker:
        def __init__(self,s): pass
        def history(self,**kw):
            seen.update(kw)
            idx=pd.date_range('2020-01-01',periods=3)
            return pd.DataFrame({'Open':[1,2,3],'High':[1,2,3],'Low':[1,2,3],'Close':[1,2,3],'Volume':[9,9,9],'Dividends':[0,0,0]},index=idx)
    monkeypatch.setitem(sys.modules,'yfinance',types.SimpleNamespace(Ticker=Ticker))
    y=YahooFinanceDataSourcePlugin()
    df=y.fetch_data('AAPL','stock_daily',start_date='2020-01-01',end_date='2020-12-31')
    assert seen.get('start')=='2020-01-01' and 'period' not in seen and len(df)==3
    seen.clear()
    df=y.get_kdata('AAPL',freq='D',count=2)
    assert seen['interval']=='1d' and 'count' not in seen and len(df)==2 and list(df.columns)==['date','open','high','low','close','volume']
    assert y.is_connected() is False
    class Empty:
        def __init__(self,s): pass
        def history(self,**kw): return pd.DataFrame()
    monkeypatch.setitem(sys.modules,'yfinance',types.SimpleNamespace(Ticker=Empty))
    y._cache.clear()
    assert y.test_connection()['success'] is False

def test_import_terminal_models():
    from core.importdata.models import TaskExecutionResult, TaskExecutionStatus
    r=TaskExecutionResult(task_id='t',status=TaskExecutionStatus.COMPLETED,total_records=0,processed_records=0)
    assert r.success is False

def test_portfolio_dropped_stale_unfilled():
    from backtest.unified_backtest_engine import create_portfolio_backtest_engine
    idx=pd.date_range('2024-01-01',periods=5,freq='B')
    good=pd.DataFrame({'close':[10,11,12,13,14],'volume':[100000]*5},index=idx)
    bad=pd.DataFrame({'close':[float('nan')]*5,'volume':[0]*5},index=idx)
    eng=create_portfolio_backtest_engine()
    out=eng.run_portfolio_backtest({'600000':good,'000001':bad},{'600000':0.5,'000001':0.5},'BH',100000)
    assert out['dropped_symbols']==['000001'] and out['degraded'] and out['warnings']
    # returns-only synthesized, not flat
    ret=pd.DataFrame({'returns':[0.01]*5},index=idx)
    out2=eng.run_portfolio_backtest({'600000':ret},{'600000':1.0},'BH',100000)
    assert out2['final_equity']!=100000 and any('returns-only' in w for w in out2['warnings'])

def test_cloud_missing_data():
    from core.services.cloud_api_service import CloudAPIClient, CloudConfig, CloudSyncManager
    c=object.__new__(CloudAPIClient)
    c._make_request=lambda *a,**k: {'success':True}  # missing data
    assert c.download_strategies() is None and c.download_config() is None
    assert c.sync_data('x') is None and c.get_server_status() is None
    c._make_request=lambda *a,**k: {'success':'false','data':[]}
    assert c.upload_config({}) is False and c.download_strategies() is None
    m=object.__new__(CloudSyncManager)
    class Client:
        def download_strategies(self): return []
    m.client=Client(); got=[]
    m.sync_callbacks=[lambda e,d: got.append((e,d)) or True]
    assert m.sync_strategies() is True and got==[('strategies_updated',[])]

def test_stock_service_refresh_and_shares():
    from core.services.stock_service import StockService
    s=object.__new__(StockService)
    s._stock_list=[]; s.use_mock_data=True; s.last_error=None; s.last_stock_list_error=None
    s.clear_cache=lambda *a,**k: None; s._load_favorites=lambda: None
    s._data_access=object()
    assert s.refresh_data() is False and s.last_error
    try:
        s._batch_save_stock_shares_to_db([('600519',{'total_shares':1})]); assert False
    except RuntimeError: pass
    assert s.batch_update_stock_shares([]).get('error')

def test_completeness_unknown_report():
    import asyncio
    from core.services.data_completeness_checker import DataCompletenessChecker
    chk=object.__new__(DataCompletenessChecker)
    from core.services.data_completeness_checker import CompletenessCheckResult
    async def fake(symbols,a,b,skip_holidays=True):
        return {'X':CompletenessCheckResult(symbol='X',start_date=a,end_date=b,missing_dates=set(),
                completeness_percentage=100.0,status='unknown',expected_count=5,unknown_dates=set())}
    chk.check_multiple_stocks_completeness=fake
    rep=asyncio.run(chk.get_missing_data_report(['X'],datetime(2024,1,1),datetime(2024,1,10)))
    assert 'X' in rep and rep['X']['status']=='unknown'

def test_plugin_center_health_ttl():
    from core.plugin_center import PluginCenter, HealthCheckResult, PluginStatus
    c=object.__new__(PluginCenter)
    c.plugin_manager=None; c.data_source_plugins={}; c.plugin_status={}; c.plugin_health={}
    c.health_check_interval=300; c.last_health_check=None
    class P:
        def test_connection(self): return {'connected':False}
    c.data_source_plugins['p']=P(); c.plugin_status['p']=PluginStatus.ACTIVE
    c.plugin_health['p']=HealthCheckResult(is_healthy=True,message='',response_time=None,
                                           timestamp=datetime.now()-timedelta(days=365))
    assert c._is_plugin_available('p') is False  # stale healthy rechecked, truthy dict not ok
    assert c.perform_health_check('nope')=={} and c.last_health_check is None

def test_optimization_unknown():
    from optimization.auto_tuner import AlgorithmAutoTuner
    a=object.__new__(AlgorithmAutoTuner); a.debug_mode=False
    a._get_all_pattern_names=lambda: []
    assert a.smart_optimize()['status']=='unknown'
    assert a.schedule_optimization('x',datetime.now()+timedelta(days=1)) is False

def test_plugin_manager_get_all_filter():
    from core.plugin_manager import PluginManager, PluginInfo, PluginStatus
    pm=object.__new__(PluginManager)
    pm.plugin_instances={'a':object(),'b':object()}
    pm.enhanced_plugins={
      'a':PluginInfo(name='a',version='1',description='',author='',path='',status=PluginStatus.DISABLED,config={},dependencies=[]),
      'b':PluginInfo(name='b',version='1',description='',author='',path='',status=PluginStatus.LOADED,config={},dependencies=[])}
    assert list(pm.get_all_plugins())==['b']
    assert set(pm.get_all_plugins(include_disabled=True))=={'a','b'}
