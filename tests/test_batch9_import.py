import json,os,stat
from types import SimpleNamespace
import pandas as pd,pytest
def test_realtime_and_fundamental_persist():
    from core.importdata.import_execution_engine import DataImportExecutionEngine
    from core.importdata.models import TaskExecutionResult,TaskExecutionStatus
    eng=DataImportExecutionEngine.__new__(DataImportExecutionEngine);tasks=[]
    eng.real_data_provider=SimpleNamespace(get_real_quote=lambda s:{'symbol':s,'price':10})
    eng.db_writer_thread=SimpleNamespace(put_write_task=lambda t,timeout=0:tasks.append(t) or True)
    cfg=SimpleNamespace(symbols=['600000'],asset_type='stock_a',task_id='t1',data_source='x')
    res=TaskExecutionResult(task_id='t1',status=TaskExecutionStatus.RUNNING);eng._import_realtime_data(cfg,res)
    assert res.processed_records==1 and len(tasks)==1 and tasks[0].data_type.value=='real_time_quote'
    eng.data_manager=SimpleNamespace(get_fundamental_data=lambda s,asset_type=None,data_source=None:{'pe':12})
    eng._standardize_fundamental_data_fields=lambda df,s,data_source=None:df
    res2=TaskExecutionResult(task_id='t1',status=TaskExecutionStatus.RUNNING);eng._import_fundamental_data(cfg,res2)
    assert res2.processed_records==1 and tasks[-1].data_type.value=='fundamental'
    eng.db_writer_thread=SimpleNamespace(put_write_task=lambda t,timeout=0:False)
    res3=TaskExecutionResult(task_id='t1',status=TaskExecutionStatus.RUNNING);eng._import_fundamental_data(cfg,res3)
    assert res3.processed_records==0 and res3.failed_records==1
def test_strategy_import_params_allowlist(tmp_path):
    from core.strategy.strategy_database import StrategyDatabaseManager,is_allowed_class_path
    assert not is_allowed_class_path('os.system');assert is_allowed_class_path('strategies.x.Y')
    import sqlite3
    db=StrategyDatabaseManager.__new__(StrategyDatabaseManager)
    from loguru import logger as _lg; db.logger=_lg
    db.validator=SimpleNamespace(validate_strategy_data=lambda d:bool(d.get('name')))
    _conn=sqlite3.connect(str(tmp_path/'s.db'));_conn.row_factory=sqlite3.Row
    db._get_connection=lambda:_conn
    db._init_database()
    data=[{'name':'S1','strategy_type':'CUSTOM','class_path':'strategies.x.Y',
           'parameters':{'period':{'value':20,'type':'int','min_value':1,'max_value':100},'name':'a'}},
          {'name':'Evil','strategy_type':'CUSTOM','class_path':'os.system'}]
    assert db.import_strategies(data)==(1,1)
    out=db.export_strategies(['S1']);assert out[0]['parameters']['period']['value']==20
    data[0]['parameters']['period']['value']=30
    assert db.import_strategies(data[:1])==(1,0)
    assert db.export_strategies(['S1'])[0]['parameters']['period']['value']==30
def test_config_export_redacts(tmp_path):
    from core.importdata.import_config_manager import ImportConfigManager,DataSourceConfig
    m=ImportConfigManager.__new__(ImportConfigManager)
    m._data_sources={'x':DataSourceConfig(name='x',plugin_name='p',api_key='SECRET123',api_secret='S2')}
    m._tasks={};out=tmp_path/'c.json';assert m.export_config(str(out))
    txt=out.read_text();assert 'SECRET123' not in txt and 'REDACTED' in txt
    assert stat.S_IMODE(os.stat(out).st_mode)==0o600
