import json,threading,time
from pathlib import Path
import pytest

def _mgr(tmp_path,monkeypatch):
    from core.services import backtest_result_manager as m
    monkeypatch.setattr(m.BacktestResultManager,'_init_duckdb',lambda self:setattr(self,'_duckdb_available',False))
    mgr=m.BacktestResultManager.__new__(m.BacktestResultManager)
    mgr._event_bus=type('B',(),{'publish':lambda self,e:None})();mgr._cache_service=None
    mgr._results={};mgr._lock=m.RLock();mgr._duckdb_available=False;mgr._persistence_dir=str(tmp_path)
    return m,mgr

def test_backtest_deadlock_export_filter(tmp_path,monkeypatch):
    m,mgr=_mgr(tmp_path,monkeypatch)
    mgr.add_result(m.BacktestResult('600000','x','S',999,{'total_return':0.2,'win_rate':0.6},[],0))
    mgr._results['600000']=[m.BacktestResult('600000','x','S',1000+i,{'total_return':0.2,'win_rate':0.6},[],0) for i in range(1005)]
    mgr._results['600001']=[m.BacktestResult('600001','x','S',2000,{'total_return':-0.5},[],0)]
    assert mgr.delete_result('600000',0) is True  # 持锁写JSON旧版死锁
    out=tmp_path/'o.json';assert mgr.export_results(str(out),min_return=0)
    assert len(json.loads(out.read_text()))==1004  # 不截断1000且过滤生效
    res,total=mgr.get_filtered_results(min_success_rate=0.5,page_size=5)
    assert total==1004 and len(res)==5

def test_plugin_virtual_and_disable_unload(tmp_path):
    from core.plugin_manager import PluginManager,PluginInfo,PluginStatus
    pm=PluginManager.__new__(PluginManager)
    pm.loaded_plugins={};pm.plugin_instances={};pm.plugin_metadata={};pm.enhanced_plugins={}
    pm.data_source_plugins={};pm._data_source_lock=threading.RLock();pm.plugins_by_type={};pm.db_service=None
    pm.plugin_dir=tmp_path
    info=PluginInfo(name='x',version='1',description='',author='',path='',status=PluginStatus.ENABLED,config={},dependencies=[])
    assert pm._load_plugin_instance('indicators.nonexistent_xyz',info) is False
    assert 'indicators.nonexistent_xyz' not in pm.plugin_instances
    calls=[]
    class P:
        enabled=True;_initialized=True
        def shutdown(self):calls.append('shutdown');self._initialized=False
        def cleanup(self):calls.append('cleanup')
        def initialize(self,config=None):calls.append('init');self._initialized=True;return True
    inst=P();pm.plugin_instances['p']=inst;pm.loaded_plugins['p']=object();pm.enhanced_plugins['p']=info
    pm.data_source_plugins['p']=info
    assert pm.disable_plugin('p') is True and calls==['shutdown'] and pm.get_plugin('p') is None
    assert 'p' not in pm.data_source_plugins
    assert pm.enable_plugin('p') is True and 'init' in calls and pm.get_plugin('p') is inst
    assert pm.unload_plugin('p') is True and 'cleanup' in calls
    assert 'p' not in pm.enhanced_plugins and pm.unload_plugin('p') is False
