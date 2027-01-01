import math, os, tempfile
import pandas as pd, numpy as np, pytest
from datetime import datetime, timedelta

def test_strategy_perf_enum_lowercase_and_flat_denominator():
    from core.strategy.strategy_engine import StrategyEngine
    from analysis.pattern_base import SignalType
    from core.strategy.base_strategy import StrategySignal
    eng = StrategyEngine.__new__(StrategyEngine)
    import logging; eng.logger = logging.getLogger('t')
    def sig(t, price, i):
        return StrategySignal(signal_type=t, price=price, confidence=0.8,
            timestamp=datetime(2026,1,1)+timedelta(days=i),
            strategy_name='s', reason='r',
            metadata={'symbol':'600000','account_id':'a1'})
    # BUY@10->SELL@10 flat, BUY@10->SELL@11 win: win_rate=1/(1+0)=1, flat disclosed
    m = eng._calculate_performance_metrics([
        sig(SignalType.BUY,10,0), sig(SignalType.SELL,10,1),
        sig(SignalType.BUY,10,2), sig(SignalType.SELL,11,3)])
    assert m['buy_signals']==2 and m['sell_signals']==2 and m['hold_signals']==0
    assert m['total_trades']==2 and m['flat_trades']==1 and m['win_rate']==1.0
    assert m['assessed'] is True

def test_execution_history_passes_id():
    from core.strategy.strategy_engine import StrategyEngine
    eng = StrategyEngine.__new__(StrategyEngine)
    import logging; eng.logger = logging.getLogger('t'); eng.last_history_error=None
    seen = {}
    class DB:
        def list_strategies(self, name=None, limit=1000):
            return [{'name':'alpha','id':7}] if name in (None,'alpha') else []
        def get_execution_history(self, strategy_id, limit=50):
            seen['arg']=strategy_id
            return [{'id':1}] if strategy_id==7 else []
    eng.database_service = DB(); eng._ensure_database_service = lambda: None
    assert eng.get_execution_history('alpha') == [{'id':1}]
    assert seen['arg']==7  # 服务按ID查,传name恒空/数字名串号

def test_monitor_var_signed_loss_alerts():
    from backtest.real_time_backtest_monitor import RealTimeBacktestMonitor, RealTimeMetrics
    mon = RealTimeBacktestMonitor.__new__(RealTimeBacktestMonitor)
    mon.alert_thresholds = mon._initialize_alert_thresholds()
    assert mon.alert_thresholds['var_95']['warning'] == 0.03
    m = RealTimeMetrics(timestamp=datetime.now(), current_return=0.0,
        cumulative_return=0.0, current_drawdown=0.0, max_drawdown=0.0,
        sharpe_ratio=1.0, volatility=0.1, var_95=0.08, position_bars=3,
        trade_count=None, win_rate=None, profit_factor=None,
        execution_time=0.0, memory_usage=0.0, cpu_usage=0.0)
    alerts = mon._check_alerts(m)
    assert any(a.metric_name=='var_95' for a in alerts)
    assert m.position_count == 3  # alias = bars

def test_async_io_identity_middle_change_and_vlen_budget(tmp_path):
    from backtest.async_io_manager import AsyncIOManager
    p = tmp_path/'f.bin'; data = bytearray(b'A'*210000); p.write_bytes(bytes(data))
    id1 = AsyncIOManager._file_identity(p)
    st = p.stat(); data[100000]=66; p.write_bytes(bytes(data))
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert AsyncIOManager._file_identity(p) != id1
    # object dtype entry bytes real accounting
    arr = np.array([str(i)+'x'*5000 for i in range(100)], dtype=object)
    assert AsyncIOManager._entry_bytes(arr) > 100000

def test_ultra_unknown_kwargs_rejected():
    from backtest.ultra_performance_optimizer import UltraPerformanceOptimizer
    o = UltraPerformanceOptimizer.__new__(UltraPerformanceOptimizer)
    o._disposed = False
    df = pd.DataFrame({'close':[10.,11,12]})
    with pytest.raises(ValueError):
        o.optimize_backtest(df, initial_capital_typo=999999)

def test_mode_context_bool_and_numeric():
    from core.trading.trading_mode import ModeContext
    c = ModeContext.create_live(use_realtime_data='false', performance_critical='false')
    assert c.config['use_realtime_data'] is False
    assert c.config['performance_critical'] is False
    with pytest.raises(ValueError):
        ModeContext.create_live(position_ratio=float('nan'))
    with pytest.raises(ValueError):
        ModeContext.create_live(stop_loss=-5)
    with pytest.raises(ValueError):
        ModeContext.create_live(max_positions=0)
    c.set_config('risk_check_enabled','false')
    assert c.config['risk_check_enabled'] is False
    with pytest.raises(ValueError):
        c.set_config('position_ratio', 2)
    d = c.to_dict(); d['config']['use_realtime_data']='false'
    assert ModeContext.from_dict(d).config['use_realtime_data'] is False

def test_publish_no_handlers_false():
    from core.strategy import events as ev
    # no subscribers in fresh bus state: must not report success
    r = ev.publish_strategy_event(ev.create_strategy_started_event('sid155','sname155'))
    assert r is False and ev.last_publish_error == 'no_handlers'

def test_factory_duplicate_instance_rejected():
    from core.strategy.strategy_factory import StrategyFactory
    f = StrategyFactory.__new__(StrategyFactory)
    import logging, threading
    f.logger = logging.getLogger('t'); f._lock = threading.RLock(); f._instances={}
    calls=[]
    def fake_create(strategy_name, instance_name=None, **kw):
        calls.append(instance_name); return object()
    f.create_strategy = fake_create
    res = f.create_multiple_strategies([
        {'name':'s','instance_name':'x'},{'name':'s','instance_name':'x'}])
    assert len(res)==1 and calls==['x']

def test_money_manager_param_validation():
    from core.money_manager import EnhancedMoneyManager
    m = EnhancedMoneyManager(params={'max_position_typo':0.01})
    assert m.last_param_error and 'max_position_typo' in m.last_param_error
    assert m.calculate_position_size(None, 10.0, 9.0, 100000.0) == 0
    m2 = EnhancedMoneyManager(params={'risk_per_trade':'false'})
    assert m2.calculate_position_size(None, 10.0, 9.0, 100000.0) == 0
    m3 = EnhancedMoneyManager()
    with pytest.raises(ValueError): m3.set_param('nope', 1)
    with pytest.raises(ValueError): m3.set_param('risk_per_trade', 'false')
    m3.set_param('risk_per_trade', 0.01)
    assert m3.get_param('risk_per_trade') == 0.01
    assert 'position_size' in EnhancedMoneyManager.UNUSED_PARAMS

def test_controller_var95_key():
    from core.trading_controller import TradingController
    c = TradingController.__new__(TradingController)
    r = c.calculate_risk_metrics({'performance':{'max_drawdown':0.1,'sharpe_ratio':1.5,'var_95':0.04}})
    assert r['var_95']==0.04 and r['assessed'] is True

def test_market_regime_plot_imports():
    # plt未定义死路径:缺market_state提前返回;有列时import不NameError(用Agg)
    import matplotlib; matplotlib.use('Agg')
    from signals.market_regime import plot_market_regimes
    df = pd.DataFrame({'close':[1.,2,3],'market_state':[0,1,0]})
    plot_market_regimes(df)  # 不抛NameError
    import matplotlib.pyplot as plt
    assert plt.get_fignums(), '应真绘图'
    plt.close('all')

def test_node_unavailable_not_revived():
    from core.services.distributed_service import DistributedTaskScheduler
    import threading
    s = DistributedTaskScheduler.__new__(DistributedTaskScheduler)
    s.nodes={}; s._lock=threading.RLock()
    n = s.register_node({'node_id':'n1','host':'10.0.0.1','port':8900,
                         'status':'unavailable','capabilities':['analysis','evil']})
    assert n.status=='unavailable' and n.capabilities==['analysis']
    assert s.node_heartbeat({'node_id':'n1','status':'unavailable',
                             'capabilities':['evil_cap']}) is True
    assert s.nodes['n1'].status=='unavailable'
    assert s.nodes['n1'].capabilities==[]
    with pytest.raises(ValueError):
        s.register_node({'node_id':'n2','host':'10.0.0.2','port':True})
    with pytest.raises(ValueError):
        s.register_node(['x'])
    assert s.node_heartbeat('x') is False
    with pytest.raises(ValueError):
        s.register_node({'node_id':'n3','host':'10.0.0.3','port':8900,'status':'weird'})

def test_cache_provider_adapters_cleared_on_service_change():
    from core.services.unified_cache_provider import UnifiedCacheProvider
    p = UnifiedCacheProvider.__new__(UnifiedCacheProvider)
    p._cache_service = object(); p._adapters = {'k':'OLD'}
    new = object()
    p.initialize(cache_service=new)
    assert p._cache_service is new and p._adapters == {}

def test_router_metrics_quality_first_and_strict_success():
    from core.services.intelligent_data_router import DataSourceMetrics
    m = DataSourceMetrics(plugin_id='p1')
    m.update_metrics(0.1, False)
    m.update_metrics(0.1, True, quality_score=1.0)
    assert m.data_quality_score == 1.0
    m2 = DataSourceMetrics(plugin_id='p2')
    m2.update_metrics(0.1, 'false')
    assert m2.successful_requests == 0 and m2.failed_requests == 1

def test_balance_samples_global():
    # data包__init__导入即启CacheService后台线程挂退出(既有副作用),文件直载
    import importlib.util, pathlib
    _spec = importlib.util.spec_from_file_location(
        'data_preprocessing155', pathlib.Path('data/data_preprocessing.py'))
    _mod = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(_mod)
    balance_samples = _mod.balance_samples
    from collections import Counter
    X = np.arange(200).reshape(200,1); y = np.array([0]*180+[1]*20)
    Xr, yr = balance_samples(X, y)
    assert Counter(yr.tolist()) == {0:20, 1:20}
    assert list(Xr.ravel()) == sorted(Xr.ravel().tolist())  # 时间序
    Xr2, yr2 = balance_samples(np.arange(10).reshape(10,1), np.zeros(10,dtype=int))
    assert len(yr2)==10
