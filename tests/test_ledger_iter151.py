import asyncio, math
import numpy as np, pandas as pd, pytest
from datetime import datetime

def test_account_position_fund_roundtrip_and_redact():
    from core.trading.account_models import Account, Position, FundInfo, AccountStatus, PositionSide
    from core.plugin_types import AssetType
    now=datetime.now()
    a=Account(account_id='a1',account_name='n',account_type='stock',status=AccountStatus.ACTIVE,
              balance=1,available_balance=1,frozen_balance=0,market_value=0,total_assets=1,
              profit_loss=0,profit_loss_ratio=0,create_time=now,update_time=now,
              ctp_password='SECRETX',metadata={'api_key':'K','x':1})
    assert a.to_dict(include_secrets="false")['ctp_password']==''
    assert a.to_dict()['metadata']=={'api_key':'','x':1}
    assert 'SECRETX' not in repr(a)
    p=Position(position_id='p',account_id='a1',asset_type=AssetType.STOCK_A,stock_code='000001',
               stock_name='',side=PositionSide.LONG,quantity=100,available_quantity=100,
               open_price=1,current_price=1,market_value=100,cost_price=1,cost_value=100,
               profit_loss=0,profit_loss_ratio=0,open_time=now,update_time=now)
    assert Position.from_dict(p.to_dict()).stock_code=='000001'
    f=FundInfo(account_id='a1',total_balance=1,available_balance=1,frozen_balance=0,market_value=0,
               total_assets=1,profit_loss=0,profit_loss_ratio=0,margin_used=0,margin_available=1,
               maintenance_margin=0,update_time=now)
    assert FundInfo.from_dict(f.to_dict()).account_id=='a1'

def test_execution_result_gates():
    from core.trading.trading_types import ExecutionResult, ExecutionStatus
    assert ExecutionResult('o1','success',details={'operation':'submit'}).status==ExecutionStatus.UNKNOWN
    assert ExecutionResult('o1',ExecutionStatus.SUCCESS,exchange_order_id='SIM-1',
                           details={'operation':'submit'}).status==ExecutionStatus.UNKNOWN
    with pytest.raises(ValueError): ExecutionResult('o1','success',details='x')
    with pytest.raises(ValueError): ExecutionResult('','success')

def test_service_dispose_sets_shutdown():
    from core.services.base_service import BaseService
    class S(BaseService):
        def _do_initialize(self): pass
        def _do_dispose(self): pass
    s=S.__new__(S); BaseService.__init__(s)
    s.initialize(); assert not s._shutdown_event.is_set()
    s.dispose(); assert s._shutdown_event.is_set()
    s.initialize(); assert not s._shutdown_event.is_set(); s.dispose()

def test_bridge_identity_and_symbols():
    from core.services.distributed_http_bridge import DistributedHTTPBridge, _valid_symbols, _count
    assert _valid_symbols("000001") is None
    assert _valid_symbols(['000001','000001','600000'])==['000001','600000']
    assert _count(True) is None and _count(float('nan')) is None and _count(-1) is None
    b=DistributedHTTPBridge.__new__(DistributedHTTPBridge)
    assert b._save_kdata_to_db([{'symbol':'600000','open':1,'high':1,'low':1,'close':1}],['000001']) is False
    assert b.add_node('n','host name',8900) is False if hasattr(b,'_closed') else True

def test_preprocessing_future_leak_and_sort():
    from data.data_preprocessing import prepare_features_and_labels, optimize_data_quality, simple_kalman_filter
    df=pd.DataFrame({'date':pd.date_range('2026-01-01',periods=10),'close':range(10,20),
                     'future_close':range(100,110),'feature':[1.0]*10,'trade_date':pd.date_range('2026-01-01',periods=10)})
    _,cols=prepare_features_and_labels(df,future_period=2)
    assert 'future_close' not in cols and 'trade_date' not in cols
    df2=pd.DataFrame({'symbol':['A',None,'A',None],'date':['2026-01-03','2026-01-02','2026-01-01','2026-01-01'],
                      'feat':[3.0,9.0,np.nan,np.nan]})
    out=optimize_data_quality(df2)
    a=out[out.symbol=='A'].sort_values('date')
    assert a.iloc[0]['feat']!=a.iloc[0]['feat']  # 未来值不填过去
    with pytest.raises(ValueError): simple_kalman_filter(pd.Series([1.0,2.0]),q=0,r=0)
    assert simple_kalman_filter(pd.Series([10.0]+[np.nan]*30)).iloc[-1]!=simple_kalman_filter(pd.Series([10.0]+[np.nan]*30)).iloc[-1]

def test_dedup_keeps_same_ohlc_different_days():
    from data.data_loader import DataSourceValidator
    df=pd.DataFrame({'open':[1,1,1],'high':[1,1,1],'low':[1,1,1],'close':[1,1,1],'volume':[0,0,0]},
                    index=pd.date_range('2026-01-01',periods=3))
    assert len(DataSourceValidator._remove_duplicates(df,'t'))==3

def test_circuit_breaker_async_decorator():
    from core.risk.enhanced_circuit_breaker import circuit_breaker, get_circuit_breaker_manager
    @circuit_breaker('iter151_async')
    async def boom(): raise RuntimeError('x')
    with pytest.raises(RuntimeError): asyncio.run(boom())
    br=get_circuit_breaker_manager().get_or_create_circuit_breaker('iter151_async')
    assert br.metrics.failed_calls>=1 and br.metrics.successful_calls==0

def test_continuous_learning_unassessed():
    from core.ai.continuous_learning_manager import DataDriftDetector
    r=DataDriftDetector().detect_drift()
    assert r['drift_detected'] is None and r['assessed'] is False

def test_dependency_tree_long_chain_and_register():
    from core.strategy.strategy_dependency_manager import StrategyDependencyManager, StrategyDependency, DependencyType
    m=StrategyDependencyManager()
    for i in range(2000):
        m.graph.add_dependency(StrategyDependency(strategy_name=f's{i}',dependency_name=f's{i+1}',dependency_type=DependencyType.REQUIRED))
    assert len(m.graph.get_dependency_tree('s0'))>=2000
    with pytest.raises(ValueError): m.register_strategy(123)

def test_task_data_caps():
    from distributed_node.api.models import validate_task_data_caps
    with pytest.raises(ValueError): validate_task_data_caps({'x':float('nan')})
    with pytest.raises(ValueError): validate_task_data_caps({'symbols':['000001','000001']})
    with pytest.raises(ValueError): validate_task_data_caps({'x':[0]*500000})

def test_strategy_scoring_domain():
    from core.services.strategy_service import StrategyService
    s=StrategyService.__new__(StrategyService)
    assert s._calculate_system_score({'system_metrics':{'cpu_usage':-100,'memory_usage':10,'available_memory_gb':float('nan')}}) is None
    assert s._calculate_task_score({'task_metrics':{'backtest':{'success_rate':2},'optimization':{'success_rate':1}}}) is None
    assert s._get_performance_grade(float('nan'))=='unknown'
