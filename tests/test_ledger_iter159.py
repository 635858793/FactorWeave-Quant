import math, os, tempfile
import numpy as np, pandas as pd, pytest

def _df(n=60, sym='600000.SH'):
    idx=pd.date_range('2024-01-01',periods=n,freq='B')
    close=np.linspace(10,12,n)
    return pd.DataFrame({'open':close,'high':close*1.01,'low':close*0.99,'close':close,'volume':[1000]*n,'symbol':[sym]*n},index=idx)

def test_builtin_registry_and_paused():
    import core.strategy.builtin_strategies  # noqa
    from core.strategy.strategy_registry import get_strategy_registry
    reg=get_strategy_registry()
    assert reg.get_strategy_class('MA策略') is not None
    from core.strategy.builtin_strategies import MAStrategy
    from core.strategy.base_strategy import StrategyStatus
    s=MAStrategy(); s.set_parameter('min_confidence',0.0); s.status=StrategyStatus.PAUSED
    assert s.generate_signals(_df())==[] and s.last_degraded=='strategy_stopped'
    s.status=StrategyStatus.RUNNING
    assert isinstance(s.generate_signals(_df()),list)

def test_validate_identity_nan_rows():
    from core.strategy.builtin_strategies import MAStrategy
    df=_df(); df.loc[df.index[:5],'symbol']=None
    ok,errs=MAStrategy().validate_data(df)
    assert not ok and errs

def test_compliance_idempotent_retry(tmp_path):
    from core.risk.compliance_audit_logger import ComplianceAuditLogger, AuditRecord, EventType
    from datetime import datetime
    log=ComplianceAuditLogger(db_path=str(tmp_path/'a.db'))
    rec=AuditRecord(event_id='evt1',timestamp=datetime.now(),event_type=EventType.DATA_ACCESS,success=True)
    assert log._log_record(rec)=='evt1'
    rec2=AuditRecord(event_id='evt1',timestamp=rec.timestamp,event_type=EventType.DATA_ACCESS,success=True)
    assert log._log_record(rec2)=='evt1'
    assert log.query_records() and not log.last_query_incomplete
    with pytest.raises(ValueError):
        AuditRecord(event_id='x',timestamp=None,event_type='data_access')
    with pytest.raises(ValueError):
        ComplianceAuditLogger(db_path=str(tmp_path/'b.db'),audit_level='comprehensiv')

def test_portfolio_future_and_dup():
    from backtest.unified_backtest_engine import PortfolioBacktestEngine
    eng=PortfolioBacktestEngine.__new__(PortfolioBacktestEngine)
    import logging; eng.logger=logging.getLogger('t')
    future=_df(5); future.index=pd.date_range(pd.Timestamp.now()+pd.Timedelta(days=1),periods=5)
    with pytest.raises(ValueError):
        eng.run_portfolio_backtest({'600000.SH':future},{'600000.SH':1.0})
    with pytest.raises(ValueError):
        eng.run_portfolio_backtest({'600000.SH':_df(10),'600000':_df(10)},{'600000.SH':0.5,'600000':0.5})
    bad=_df(10,sym='000001.SZ')
    with pytest.raises(ValueError):
        eng.run_portfolio_backtest({'600000.SH':bad},{'600000.SH':1.0})
    with pytest.raises(ValueError):
        eng.run_portfolio_backtest({'600000.SH':_df(10)},{'600000.SH':True})

def test_panel_future_and_dup():
    from backtest.panel_engine import run_panel_backtest
    o=np.full((5,2),10.); c=np.full((5,2),10.1); s=np.ones((5,2))
    with pytest.raises(ValueError):
        run_panel_backtest(['SH600000','600000.SH'],o,c,s)
    dates=pd.date_range(pd.Timestamp.now()+pd.Timedelta(days=1),periods=5)
    with pytest.raises(ValueError):
        run_panel_backtest(['600000.SH','000001.SZ'],o,c,s,dates=dates)

def test_kline_hard_gate():
    from core.services.unified_data_manager import UnifiedDataManager
    df=_df(5); df.loc[df.index[0],'open']=np.inf
    assert not UnifiedDataManager._kline_hard_gate_ok(df,'600000')
    df=_df(5,sym='600519')
    assert not UnifiedDataManager._kline_hard_gate_ok(df,'000001')
    assert UnifiedDataManager._kline_hard_gate_ok(_df(5),'600000')
    assert not UnifiedDataManager._kline_hard_gate_ok(_df(5)[['close']],'600000')

def test_benchmark_mixed_and_inf():
    from core.services.ai_selection_backtest_service import AISelectionBacktestService
    class C: benchmark_symbol='000001'
    frame=pd.DataFrame({'symbol':['000001']*4,'market':['index','stock','index','stock'],
                        'date':pd.to_datetime(['2024-01-01','2024-01-01','2024-01-02','2024-01-02']),
                        'close':[3000.,10,3100,11]})
    assert AISelectionBacktestService._benchmark_return(None,frame,C()) is None
    frame2=pd.DataFrame({'symbol':['000001']*2,'date':pd.to_datetime(['2024-01-01','2024-01-02']),'close':[100.,np.inf]})
    assert AISelectionBacktestService._benchmark_return(None,frame2,C()) is None

def test_config_spelling_fail_closed(tmp_path):
    from distributed_node.node_config import NodeConfig
    p=tmp_path/'n.json'; p.write_text('{"auto_registe": false}')
    cfg=NodeConfig.load_from_file(str(p))
    assert cfg.auto_register is False and getattr(cfg,'config_load_error',None)
    from distributed_node.api.models import TaskRequest
    with pytest.raises(Exception):
        TaskRequest(task_id='t',task_type='data_import',timout=1)

def test_anomaly_config_nan_and_risk_regime():
    from core.ai.data_anomaly_detector import AnomalyDetectionConfig
    with pytest.raises(ValueError):
        AnomalyDetectionConfig(repair_confidence_threshold=float('nan'))
    from core.services.advanced_risk_control_service import AdvancedRiskControlService, MarketRegime
    svc=AdvancedRiskControlService.__new__(AdvancedRiskControlService)
    class M: volatility_forecast=float('nan'); drawdown_risk=float('nan'); correlation_breakdown=float('nan')
    assert svc._detect_market_regime({},M())==MarketRegime.VOLATILE

def test_data_loader_label_not_filled():
    from data.data_loader import handle_missing_data
    df=pd.DataFrame({'date':pd.date_range('2024-01-01',periods=3),'close':[10.,11,12],
                     'target':[1.,np.nan,np.nan],'feat':[np.nan,2.,np.nan]})
    out=handle_missing_data(df)
    assert out['target'].isna().sum()==2
    assert out.attrs['filled_cells']==1

def test_validator_object_bool():
    from backtest.backtest_validator import ProfessionalBacktestValidator as BacktestValidator
    df=_df(30); df['signal']=[True,False,True]*10
    df['signal']=df['signal'].astype(object)
    v=BacktestValidator()
    res=v.validate_backtest_data(df) if hasattr(v,'validate_backtest_data') else None
    if res is None:
        errors=[]; warnings=[]
        score=v._validate_signals(df,'signal',errors,warnings)
        assert score==0.0 and errors
    else:
        assert not getattr(res,'is_valid',True)

def test_factory_level_and_crypto_limit():
    from backtest.unified_backtest_engine import create_unified_backtest_engine
    with pytest.raises(ValueError):
        create_unified_backtest_engine(level='institutionl')
    from plugins.data_sources.crypto._kline_validation import validate_kline_df
    idx=pd.date_range('2024-01-01',periods=100,freq='h')
    df=pd.DataFrame({'open':[10.]*100,'high':[10.1]*100,'low':[9.9]*100,'close':[10.]*100,'volume':[1.]*100},index=idx)
    assert len(validate_kline_df(df,limit=5))==5

def test_fusion_tz_aware():
    from core.ai.intelligent_selection.fusion_engine import _valid_predictions
    from datetime import datetime, timezone
    class P:
        metadata={}; score=0.9; prediction_value=1.0; model_type='m'
        timestamp=datetime.now(timezone.utc)
    valid,excluded=_valid_predictions([P()])
    assert len(valid)==1 and not excluded

def test_exposure_sign_and_grid_partial():
    from core.trading.position_risk_monitor import PositionRiskMonitor
    mon=PositionRiskMonitor.__new__(PositionRiskMonitor)
    class PM:
        def calculate_exposure(self,positions): return {'long':1000.,'short':500.,'net':500.}
    mon._position_manager=PM()
    out=mon.calculate_exposure([object()])
    assert out['assessed'] and out['short']==500.
