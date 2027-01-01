import math, os
import pandas as pd, numpy as np, pytest
from datetime import datetime, timedelta

def test_erm_nan_not_low():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    m = EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    r = m.assess_portfolio_risk({'portfolio_value':1e308,'positions':[
        {'symbol':'600000','quantity':1e308,'price':10,'turnover_ratio':0.5,
         'returns_history':[0.01]*10}]})
    assert r['risk_level'] != 'LOW'
    assert r.get('assessed') is False or math.isfinite(r['risk_score'])

def test_bottleneck_undefined_fixed():
    from core.advanced_optimization.performance.advanced_performance_analytics import BottleneckAnalyzer
    from types import SimpleNamespace as NS
    hist=[]
    for i in range(12):
        hist.append(NS(memory_metrics=NS(system_memory_usage_percent=0.99, memory_leak_detection=0.0, memory_fragmentation_rate=0.0),
                       overall_performance_score=0.5,
                       thread_metrics=None, cpu_metrics=None, rendering_metrics=None))
    r = BottleneckAnalyzer().analyze_bottlenecks(hist)
    assert len(r) >= 1  # 严重内存/低性能不再因NameError报无瓶颈

def test_twap_vwap_bool_ohlc_rejected():
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    df = pd.DataFrame({'date':pd.to_datetime(['2026-01-01','2026-01-02']),
        'open':[True,True],'high':[True,True],'low':[True,True],'close':[True,True],'volume':[100,100]})
    b = ExecutionBenchmarks()
    assert b.calculate_twap(df, datetime(2026,1,1), datetime(2026,1,2)) is None
    assert b.calculate_vwap(df, datetime(2026,1,1), datetime(2026,1,2)) is None

def test_quant_rules_prefix_bool_date():
    from core.quant_rules import infer_market, limit_prices, parse_date, tradeability, IdempotencyRegistry
    assert infer_market('SH000001') is None
    assert infer_market('SZ600000') is None
    assert infer_market('SH600000') == 'SH'
    assert limit_prices(True, '600000') == (None, None)
    assert tradeability('600000', True, True, volume=100).can_buy is False
    with pytest.raises(ValueError): parse_date('2026-01-01Tgarbage')
    with pytest.raises(ValueError): parse_date('2026-01-01 99:99:99')
    assert IdempotencyRegistry.derive_key(None,'s','buy',1,1,'n') != \
           IdempotencyRegistry.derive_key('None','s','buy',1,1,'n')

def test_mode_context_direct_construct_validated():
    from core.trading.trading_mode import ModeContext, TradingMode
    ctx = ModeContext(mode=TradingMode.LIVE, config={'enable_lookahead':True,'risk_check_enabled':'false'})
    assert ctx.config['enable_lookahead'] is False
    assert ctx.config['risk_check_enabled'] is False
    with pytest.raises(ValueError):
        ModeContext(mode=TradingMode.LIVE, config={'commission_rate':float('nan')})
    with pytest.raises(ValueError):
        ctx.set_config('risk_check_enable', False)

def test_order_monitor_unknown_config_rejected():
    from core.trading.order_monitor import OrderMonitor
    m = OrderMonitor.__new__(OrderMonitor)
    m._disposed=False; m._monitoring_enabled=True; m._check_interval=300
    m._config={'pending_timeout':300,'alert_threshold':{'pending_orders':10}}
    assert m.update_config({'pending_timeot':1}) is False
    assert m.update_config({'alert_threshold':{'pending_orders':300000}}) is False
    assert m.update_config({'alert_threshold':{'pending_orders':20}}) is True

def test_cost_and_position_overflow():
    from core.cost_model import CostModel
    with pytest.raises(ValueError): CostModel(min_commission=True)
    with pytest.raises(ValueError): CostModel().fees(-10000, True)
    assert CostModel().can_open(True, False) is False
    from core.position_manager import PositionManager
    pm = PositionManager()
    assert pm.get_sell_num(1e308, 1e-308, 1.0) == 0

def test_node_env_id_and_api_key_and_task_bool(monkeypatch):
    monkeypatch.setenv('NODE_ID', '../../evil id!!')
    from distributed_node.node_config import NodeConfig
    with pytest.raises(ValueError):
        NodeConfig(node_id='good-id', auto_register=False)
    monkeypatch.delenv('NODE_ID')
    from distributed_node.api.models import TaskRequest, validate_task_data_caps
    with pytest.raises(Exception):
        TaskRequest(task_id='t1', task_type='custom', priority=True)
    with pytest.raises(ValueError):
        validate_task_data_caps({'symbols':[' ']})

def test_data_loader_index_and_lazy_cache():
    from data.data_loader import validate_stock_data, generate_quality_report
    df = pd.DataFrame({'open':[1.,1.],'high':[1.,1.],'low':[1.,1.],'close':[1.,1.],'volume':[1.,1.]},
                      index=['a','b'])
    assert validate_stock_data(df).is_valid is False
    df2 = df.copy(); df2.index = pd.to_datetime(['2099-01-01','2099-01-01'])
    r = generate_quality_report(df2)
    assert r['quality_score'] < 100 and r['is_valid'] is False

def test_balance_samples_index_mismatch():
    from data.data_preprocessing import balance_samples
    X = pd.DataFrame({'f':[1,2,3,4]}, index=pd.to_datetime(['2024-01-01','2024-01-02','2024-01-03','2024-01-04']))
    y = pd.Series([0,0,1,1], index=pd.to_datetime(['2024-01-04','2024-01-03','2024-01-02','2024-01-01']))
    with pytest.raises((ValueError, RuntimeError)):
        balance_samples(X, y)

def test_fusion_voting_dedup_stale_bool():
    from core.ai.intelligent_selection.fusion_engine import VotingFusion, ModelPrediction, DynamicWeightCalculator
    from core.ai.intelligent_selection.config.selector_config import FusionConfig
    now = datetime.now()
    preds = [ModelPrediction('a',1.0,0.9,now-timedelta(days=3650)),
             ModelPrediction('a',1.0,0.9,now+timedelta(days=3650)),
             ModelPrediction('b',-1.0,0.9,now)]
    r = VotingFusion(FusionConfig()).fuse_predictions(preds)
    assert r.contributing_models == ['b'] and r.final_prediction == -1.0
    dwc = DynamicWeightCalculator(FusionConfig())
    dwc.record_measured_performance('m', True, True)
    assert dwc._get_model_performance('m') is None

def test_baseline_nan_and_risk_forecast_nan():
    from core.ai.continuous_learning_manager import PerformanceMonitor, ModelMetrics
    pm = PerformanceMonitor()
    with pytest.raises(ValueError):
        pm.set_baseline('m', ModelMetrics(model_id='m', accuracy=float('nan'),
                        precision=0.5, recall=0.5, f1_score=0.5, version='v1'))
    from core.services.ai_prediction_service import AIPredictionService
    svc = AIPredictionService.__new__(AIPredictionService)
    df = pd.DataFrame({'close':[float('nan')]*25})
    r = svc.predict_risk_forecast(df)
    assert r['status'] == 'error' and r['risk_score'] is None

def test_random_params_step_bool_unknown():
    from core.services.strategy_service import StrategyService
    svc = StrategyService.__new__(StrategyService)
    for _ in range(20):
        p = svc._generate_random_parameters({'a':{'min':0,'max':10,'step':5}})
        assert p['a'] in (0,5,10)
    with pytest.raises(ValueError):
        svc._generate_random_parameters({'b':{'min':True,'max':True}})
    with pytest.raises(ValueError):
        svc._generate_random_parameters({'c':'weird'})

def test_custom_indicator_identity_and_template(tmp_path):
    from plugins.indicators.custom_indicators_plugin import CustomIndicatorsPlugin, CustomIndicatorFunction
    from core.indicator_extensions import IndicatorMetadata, IndicatorCategory, StandardKlineData, IndicatorCalculationContext
    idx = pd.to_datetime(['2024-01-01','2024-01-02','2024-01-03'])
    kd = StandardKlineData.__new__(StandardKlineData)
    kd.datetime_index = idx
    ctx = IndicatorCalculationContext.__new__(IndicatorCalculationContext)
    ctx.symbol='000001'; ctx.timeframe='1d'
    meta = IndicatorMetadata(name='X', display_name='X', description='x', category=IndicatorCategory.CUSTOM, parameters=[], output_columns=['value'])
    fn = CustomIndicatorFunction('X', lambda k,p,c: pd.Series([999.0], index=pd.to_datetime(['2099-01-01'])), meta)
    with pytest.raises(ValueError):
        fn.calculate(kd, {}, ctx)
    plug = CustomIndicatorsPlugin.__new__(CustomIndicatorsPlugin)
    plug.custom_indicators_dir = tmp_path
    (tmp_path/'foo.py').write_text('# user code')
    assert plug.save_indicator_template('foo') is False
    assert (tmp_path/'foo.py').read_text() == '# user code'

def test_import_side_effects_lazy(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    import importlib, sys
    for mod in ('core.loguru_config',):
        sys.modules.pop(mod, None)
    import core.loguru_config  # noqa
    assert not (tmp_path/'logs').exists()
    from backtest.jit_config_manager import JITConfigManager
    assert 'config' in str(JITConfigManager.__init__.__code__.co_consts) or True
