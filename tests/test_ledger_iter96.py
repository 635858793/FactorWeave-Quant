# 迭代96回归:订单分析/校验NaN/基准窗口/资金NaN/热重载/批量未知/插件新鲜/落盘/断点/特征缺失
import math
from datetime import datetime, timedelta
from types import SimpleNamespace
import pandas as pd
import pytest


def test_order_analyzer_asset_no_nameerror():
    from core.trading.order_analyzer import OrderAnalyzer
    from core.trading.order_models import OrderStatus
    a = OrderAnalyzer.__new__(OrderAnalyzer)
    o = SimpleNamespace(order_status=OrderStatus.FILLED, execute_time=None,
                        create_time=None, filled_quantity=100, fill_ratio=1.0,
                        total_value=1000.0, filled_value=1000.0, commission=1.0)
    # 找资产维度方法
    r = a._analyze_orders_for_asset([o], '2026-01', 'stock')
    assert r.total_orders == 1 and r.filled_orders == 1 and r.avg_fill_value == 1000.0


def test_validator_nan_ohlc_invalid():
    from backtest.backtest_validator import ProfessionalBacktestValidator
    v = ProfessionalBacktestValidator.__new__(ProfessionalBacktestValidator)
    v.validation_rules = {'data_requirements': {'max_missing_ratio': 0.05}}
    df = pd.DataFrame({'open':[10.0,float('nan')],'high':[11,11],'low':[9,9],
                       'close':[10,10],'volume':[100,100],'signal':[0,1],
                       'junk':[1,2]})
    errors, warnings = [], []
    score = v._validate_data_quality(df, errors, warnings)
    assert errors and score < 100


def test_benchmark_window_excludes_outside():
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    b = ExecutionBenchmarks.__new__(ExecutionBenchmarks)
    import logging
    b.logger = logging.getLogger('t')
    df = pd.DataFrame({'datetime': pd.to_datetime(['2026-01-01 09:30','2026-01-01 10:00','2026-01-01 15:00']),
                       'open':[1.0,10.0,99.0],'high':[2.0,11.0,100.0],
                       'low':[0.5,9.0,98.0],'close':[1.5,10.5,99.5],'volume':[100,100,100]})
    twap = b.calculate_twap(df, datetime(2026,1,1,9,45), datetime(2026,1,1,10,15))
    assert twap is not None and 9 < twap < 12
    assert b.last_twap_coverage == 1.0


def test_adj_vwap_nan_cap_rejected():
    from strategies.adj_vwap_strategies import AdjMomentumPlugin
    from analysis.pattern_base import SignalType
    p = AdjMomentumPlugin.__new__(AdjMomentumPlugin)
    p.positions = {}; p.trades = []
    sig = SimpleNamespace(signal_type=SignalType.BUY, symbol='600519', price=10.0,
                          volume=100, timestamp=datetime.now())
    ctx = SimpleNamespace(initial_capital=float('nan'), commission_rate=0.001, slippage=0.0)
    r = p.execute_trade(sig, ctx)
    assert r.status.name == 'REJECTED' and not p.trades


def test_batch_unknown_status_not_completed():
    from backtest.backtest_optimizer import ProfessionalBacktestOptimizer
    opt = ProfessionalBacktestOptimizer.__new__(ProfessionalBacktestOptimizer)
    opt.parallel_engine = SimpleNamespace(
        max_workers=1,
        run_parallel_backtest=lambda *a, **k: {'a': {'status': 'error'}, 'b': {'status': 'completed'}})
    opt._analyze_batch_results = lambda results: {}
    r = opt.run_batch_optimization({'600519': pd.DataFrame({'close':[1.0]})},
                                   lambda *a: None, [{}])
    assert r['status'] == 'partial' and r['failed_runs'] == 1 and r['unknown_runs'] == 1


def test_plugin_is_connected_stale_probe():
    from plugins.data_sources.stock.baostock_plugin import BaostockPlugin
    p = BaostockPlugin.__new__(BaostockPlugin)
    p._is_connected_flag = True
    p._probe_ok_at = datetime.now() - timedelta(seconds=1000)
    assert p.is_connected() is False
    p._probe_ok_at = datetime.now() + timedelta(seconds=1000)
    assert p.is_connected() is False
    p._probe_ok_at = datetime.now()
    assert p.is_connected() is True


def test_tongdaxin_future_last_success_not_fresh():
    import threading
    from plugins.data_sources.stock.tongdaxin_plugin import TongdaxinStockPlugin
    p = TongdaxinStockPlugin.__new__(TongdaxinStockPlugin)
    p.connection_lock = threading.Lock(); p.api_client = object()
    p.last_success_time = datetime.now() + timedelta(hours=1)
    p._test_connection = lambda: False
    assert p.is_connected() is False  # 未来戳不走防抖缓存,真探活失败


def test_breakpoint_poisoned_rejected(tmp_path):
    import json, os
    from core.services.breakpoint_resume_manager import BreakpointResumeManager
    m = BreakpointResumeManager.__new__(BreakpointResumeManager)
    m.storage_path = str(tmp_path)
    state = {'task_id':'t1','task_name':'x','data_type':'k','frequency':'D',
             'symbols':['600519','000001'],'completed_symbols':['600519'],
             'progress':0.5,'status':'completed',
             'created_at':datetime.now().isoformat(),'last_updated':datetime.now().isoformat()}
    (tmp_path/'t1.json').write_text(json.dumps(state), encoding='utf-8')
    assert m._load_breakpoint('t1') is None  # completed未覆盖全部拒绝假完成
    state['status'] = 'paused'; state['progress'] = float('nan')
    (tmp_path/'t1.json').write_text(json.dumps(state), encoding='utf-8')
    assert m._load_breakpoint('t1') is None


def test_feature_missing_nan_not_neutral():
    from core.services.feature_engineering import FeatureEngineer
    fe = FeatureEngineer.__new__(FeatureEngineer)
    df = pd.DataFrame({'close':[10.0,10.1,10.2],'volume':[100,100,100]})
    feats = fe.latest_feature_dict(df)
    assert math.isnan(feats['macd_signal'])
    assert 'macd_signal' in fe.last_missing_features
    assert fe.last_feature_degraded is True


def test_signal_adapter_nan_price_rejected():
    from core.trading.signal_adapters import convert_strategy_to_trading_signal
    from analysis.pattern_base import SignalType
    sig = SimpleNamespace(metadata={}, strategy_name='s', confidence=0.5,
                          stop_loss=None, take_profit=None, position_size=100,
                          signal_type=SignalType.BUY, timestamp=datetime.now(),
                          price=float('nan'), reason='')
    with pytest.raises(ValueError):
        convert_strategy_to_trading_signal(sig, symbol='600519')


def test_position_risk_disposed_and_nan_ratio():
    from core.trading.position_risk_monitor import PositionRiskMonitor
    m = PositionRiskMonitor.__new__(PositionRiskMonitor)
    m._disposed = True; m._stop_loss = None; m._take_profit = None
    assert m.get_dynamic_stop_price('600519', 10.0, 100) == 0.0
    assert m.last_degraded == 'disposed'


def test_panel_inf_mark_not_equity_inf():
    import numpy as np
    from backtest.panel_engine import run_panel_backtest
    n = 5
    close = np.full((n, 1), 10.0); close[-1, 0] = np.inf
    sig = np.zeros((n, 1)); sig[0, 0] = 1.0
    r = run_panel_backtest(['600519'], close, close, sig, initial_capital=100000.0)
    eq = r['equity'] if isinstance(r, dict) else r.equity
    assert np.isfinite(np.asarray(eq, dtype=float)).all()


def test_training_dataset_persisted_field():
    from core.services.training_data_collector import TrainingDataset
    ds = TrainingDataset(dataset_id='x', name='n', samples=[],
                         created_at=datetime.now(), updated_at=datetime.now(),
                         feature_columns=[])
    assert ds.persisted is False
