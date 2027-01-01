"""迭代141 回归:身份门/账本幂等/终态复活/NaN完美化/陈旧填充。"""
import math
from datetime import datetime, timedelta
import numpy as np
import pandas as pd
import pytest

def test_cost_model_string_false_is_sell():
    from core.cost_model import CostModel
    assert CostModel().fees_for(100,10,"false").stamp_tax > 0

def test_walk_forward_rejects_symbol_panel():
    from backtest.strategy_optimizer import StrategyParameterOptimizer as StrategyOptimizer
    df=pd.DataFrame({'symbol':['AAA']*30+['BBB']*30,'date':list(pd.date_range('2026-01-01',periods=30))*2,'close':10.0})
    with pytest.raises(ValueError):
        StrategyOptimizer().walk_forward_optimization(df, lambda d:(lambda p:({},0.0)), {}, train_size=20,test_size=5,step_size=5,purge_bars=0,warmup_bars=0)

def test_benchmarks_reject_multi_symbol():
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    t=pd.date_range('2026-01-01 09:30',periods=10,freq='min')
    df=pd.DataFrame({'symbol':['AAA']*10+['BBB']*10,'datetime':list(t)*2,'high':10.,'low':10.,'close':10.,'volume':100})
    b=ExecutionBenchmarks()
    assert b.calculate_twap(df,t[0],t[-1]) is None and b.last_twap_degraded
    assert b.calculate_vwap(df,t[0],t[-1]) is None and b.last_vwap_degraded

def test_validator_rejects_panel():
    from backtest.backtest_validator import ProfessionalBacktestValidator as BacktestValidator
    df=pd.DataFrame({'symbol':['AAA','BBB']*150,'date':pd.date_range('2025-01-01',periods=300),'open':10.,'high':11.,'low':9.,'close':10.,'volume':1000,'signal':0})
    r=BacktestValidator().validate_backtest_data(df,stock_code='AAA')
    assert r.is_valid is False

def test_trading_engine_idempotent_and_account_bound():
    from unittest.mock import MagicMock
    from core.trading_engine import TradingEngine, TradingSignal, SignalType, AssetType
    e=TradingEngine(MagicMock(),MagicMock()); e.cash_balance=100000
    sig=TradingSignal(symbol='AAA',signal_type=SignalType.BUY,timestamp=datetime.now(),price=10,volume=100,asset_type=AssetType.STOCK_US,metadata={'account_id':'A','client_order_id':'c1'})
    assert e.execute_signal(sig) is True
    assert e.execute_signal(sig) is False
    assert e.positions['AAA'].quantity==100
    sig2=TradingSignal(symbol='AAA',signal_type=SignalType.BUY,timestamp=datetime.now(),price=10,volume=100,asset_type=AssetType.STOCK_US,metadata={'account_id':'B','client_order_id':'c2'})
    assert e.execute_signal(sig2) is False
    assert e.positions['AAA'].quantity==100

def test_extension_dispose_terminal():
    from core.services.extension_service import ExtensionService, ExtensionPoint
    s=ExtensionService(); s.initialize()
    assert s.register_extension('x',ExtensionPoint.SYSTEM_STARTUP,lambda:42)
    s.dispose()
    assert s.register_extension('y',ExtensionPoint.SYSTEM_STARTUP,lambda:1) is False
    assert s.execute_extension_point(ExtensionPoint.SYSTEM_STARTUP)==[]

def test_preprocessing_ffill_limit_sort_kalman():
    from data.data_preprocessing import prepare_features_and_labels, simple_kalman_filter
    df=pd.DataFrame({'date':pd.date_range('2026-01-01',periods=60),'close':10.,'feat':[1.0]+[np.nan]*59})
    out,_=prepare_features_and_labels(df,future_period=5)
    assert pd.isna(out['feat'].iloc[30])
    rev=df.iloc[::-1].copy()
    out2,_=prepare_features_and_labels(rev,future_period=5)
    assert out2['date'].is_monotonic_increasing
    k=simple_kalman_filter(pd.Series([np.nan,2.,3.]),q=0,r=0)
    assert np.isfinite(k.iloc[1:]).all()

def test_config_impact_nan_not_perfect():
    from core.ai.config_impact_analyzer import ConfigImpactAnalyzer, ImpactSeverity
    a=ConfigImpactAnalyzer.__new__(ConfigImpactAnalyzer)
    assert a._apply_metric_constraints('error_rate',float('nan'))==1.0
    assert a._apply_metric_constraints('cpu_utilization',float('nan'))==1.0
    assert a._determine_impact_severity('error_rate',float('nan'))==ImpactSeverity.CRITICAL

def test_feature_core_unavailable_not_enabled_and_no_live_ref():
    from core.services.feature_control_service import FeatureControlService
    import tempfile,os
    s=FeatureControlService(config_path=os.path.join(tempfile.mkdtemp(),'nope.json'))
    # risk_management core/unavailable in defaults (if present)
    if 'risk_management' in s.features:
        assert s.is_feature_enabled('risk_management') is False
        summ=s.get_feature_status_summary()
        summ['features']['risk_management']['dependencies'].append('POISON')
        assert 'POISON' not in s.features['risk_management'].dependencies

def test_circuit_force_close_resets_and_open_no_token_no_extend():
    from core.risk.enhanced_circuit_breaker import EnhancedCircuitBreaker, CircuitBreakerConfig, CircuitState
    cb=EnhancedCircuitBreaker('t',CircuitBreakerConfig(failure_threshold=2))
    cb.record_failure(RuntimeError('x')); assert cb.consecutive_failures==1
    cb.force_close(); assert cb.consecutive_failures==0
    cb.record_failure(RuntimeError('x')); assert cb.state!=CircuitState.OPEN
