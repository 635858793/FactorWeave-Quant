import numpy as np, pandas as pd, pytest
from datetime import date, timedelta

def test_negative_cache_nan_ttl():
    from core.services.negative_cache import NegativeCache
    c=NegativeCache(default_ttl=float('nan'), max_entries=0)
    c.add('a', ttl=float('nan')); assert 'a' not in c
    c.add('b', ttl=60); assert 'b' in c

def test_panel_t1_same_day_no_sell():
    from backtest.panel_engine import run_panel_backtest
    close=np.full((4,1),10.0); sig=np.array([[1.],[-1.],[-1.],[0.]])
    dates=[date(2026,1,5),date(2026,1,6),date(2026,1,6),date(2026,1,7)]
    r=run_panel_backtest(['600519'],close,close,sig,dates=dates)
    # buy executes bar1 (signal bar0), sell signal bar1 executes bar2 same day -> blocked, pending sells bar3
    assert r.positions[2,0]>0 and r.positions[3,0]==0
    with pytest.raises(ValueError):
        run_panel_backtest(['600519'],close,close,sig,dates=list(reversed(dates)))
    with pytest.raises(ValueError):
        run_panel_backtest(['600519'],close,close,sig,cash_div=-np.ones((4,1)))

def test_preprocessing_savgol_and_bad_ohlc():
    from data.data_preprocessing import reduce_noise_with_filtering, preprocess_data
    df=pd.DataFrame({'close':[1.,2,3,4,5],'x':[1.,2,3,4,5]})
    with pytest.raises(ValueError): reduce_noise_with_filtering(df,columns=['x'],method='savgol')
    bad=pd.DataFrame({'open':[10.],'high':[9.],'low':[11.],'close':[10.],'volume':[100.]},index=pd.to_datetime(['2026-01-05']))
    out=preprocess_data(bad)
    assert out['high'].isna().all()

def test_strategy_cleanup_param():
    from core.strategy.strategy_database import StrategyDatabaseManager
    db=StrategyDatabaseManager.__new__(StrategyDatabaseManager)
    with pytest.raises(ValueError): db.cleanup_old_data("1; DROP TABLE x")
    with pytest.raises(ValueError): db.cleanup_old_data(-1)

def test_continuous_queue_same_priority():
    import queue
    from core.ai.continuous_learning_manager import ContinuousLearningManager, LearningTrigger
    m=ContinuousLearningManager.__new__(ContinuousLearningManager)
    m.learning_tasks=queue.PriorityQueue(); m._task_seq=0
    m._generate_task_id=lambda mid: f"{mid}-{m._task_seq}-{id(object())}"
    # use real trigger twice same priority (generate unique ids via counter in lambda above may repeat seq; patch)
    ids=[m.trigger_learning('a',LearningTrigger.MANUAL,priority=3),m.trigger_learning('b',LearningTrigger.MANUAL,priority=3)]
    assert all(ids) and m.learning_tasks.qsize()==2

def test_websocket_no_resurrect():
    from plugins.data_sources.templates.websocket_plugin_template import WebSocketConnection
    w=object.__new__(WebSocketConnection)
    w.should_reconnect=False; w.reconnect_delay=0; w.max_reconnect_delay=1
    w.connect=lambda: (_ for _ in ()).throw(AssertionError('resurrect'))
    w._reconnect(); assert w.should_reconnect is False

def test_ctp_get_all_quotes_datetime():
    from core.trading.interfaces.ctp_market_interface import CTPMarketInterface, CTPMarketData
    from datetime import datetime
    import threading
    i=CTPMarketInterface.__new__(CTPMarketInterface); i._data_lock=threading.Lock()
    q=CTPMarketData(symbol='rb',exchange='SHFE',last_price=10,pre_close=9,open_price=9,high_price=11,low_price=9,volume=1,turnover=1,bid_price1=9,bid_volume1=1,ask_price1=11,ask_volume1=1,update_time='12:00:00',update_millisec=0,trading_day='',datetime=datetime.now())
    i._market_data={'rb':q}
    assert 'rb' in i.get_all_quotes()

def test_trading_engine_sell_short_rejected():
    from core.trading_engine import TradingEngine, Position, PositionType, TradingSignal
    from analysis.pattern_base import SignalType
    from datetime import datetime
    e=TradingEngine.__new__(TradingEngine); e.positions={'x':Position('x',PositionType.SHORT,100,10,9)}; e.current_asset_type=None; e.cash_balance=None
    e.commission_rates={}; e.min_commissions={}; e.stamp_tax_rates={}; e.commission_rate=0.001; e.min_commission=5; e.stamp_tax_rate=0
    sig=TradingSignal('x',SignalType.SELL,datetime.now(),9,100)
    assert e._execute_sell(sig) is False
    assert e.positions['x'].quantity==100
