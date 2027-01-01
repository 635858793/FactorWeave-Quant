import math
import numpy as np, pandas as pd, pytest

def test_money_manager_crash_no_peak_reset():
    from core.money_manager import EnhancedMoneyManager
    m = EnhancedMoneyManager()
    s1 = m.update_portfolio_state(equity=100000, positions={}, risk_budget_used=0)
    assert s1['peak_equity'] == 100000
    s2 = m.update_portfolio_state(equity=40000, positions={}, risk_budget_used=0)
    assert s2['peak_equity'] == 100000 and abs(s2['current_drawdown'] - 0.6) < 1e-9
    assert s2['peak_identity_unverified'] is True
    assert m._calculate_position_scale() <= 0.5

def test_risk_monitor_suffix_concentration():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    from datetime import datetime
    mon = EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    mon._disposed = False; mon.config = {}
    mon._current_positions = [{'stock_code': '600000.SH', 'quantity': 9000, 'price': 10.0}]
    mon._pending_orders = []; mon._total_assets = 100000.0; mon._cash = 10000.0
    mon._synced_account_id = 'a1'; mon._positions_synced_at = datetime.now()
    r = mon.check_order_risk({'stock_code': '600000', 'price': 10.0, 'quantity': 100,
                              'side': 'buy', 'account_id': 'a1'})
    assert r['passed'] is False
    assert any(v['rule'] == 'concentration_limit' for v in r['violations'])

def test_sentiment_initialize_and_bad_config():
    from plugins.sentiment_data_sources.news_sentiment_plugin import NewsSentimentPlugin
    p = NewsSentimentPlugin()
    assert p.initialize({}) is True
    assert p.cache_timeout > 0
    p2 = NewsSentimentPlugin()
    bad = dict(p2.get_default_config())
    # 找一个阈值类键置非法; 无则用cache_timeout非法
    bad['cache_timeout'] = float('inf')
    assert p2.initialize(bad) is False

def test_incremental_empty_task_rejected(tmp_path):
    from core.services.incremental_update_recorder import IncrementalUpdateRecorder, UpdateType
    from datetime import datetime
    rec = IncrementalUpdateRecorder.__new__(IncrementalUpdateRecorder); rec._task_counter=0; rec._active_tasks={}
    with pytest.raises(ValueError):
        rec.create_update_task('t', [], (datetime.now(), datetime.now()), UpdateType.INCREMENTAL, 's')
    with pytest.raises(ValueError):
        rec.create_update_task('t', None, (datetime.now(), datetime.now()), UpdateType.INCREMENTAL, 's')

def test_node_receipt_whitelist():
    from distributed_node.node_server import _receipt_ok, _conflict_matches
    assert _receipt_ok({'node_id': 'n1'}, 'n1') is False
    assert _receipt_ok({'node_id': 'n1', 'status': 'inactive'}, 'n1') is False
    assert _receipt_ok({'node_id': 'n1', 'success': 0}, 'n1') is False
    assert _receipt_ok({'node_id': 'n1', 'success': True}, 'n1') is True
    assert _receipt_ok({'node_id': 'n1', 'status': 'active'}, 'n1') is True
    assert _receipt_ok({'node_id': 'n2', 'success': True}, 'n1') is False

def test_order_cache_overfill_and_nan_ledger():
    from core.trading.order_cache import OrderCache
    from core.trading.order_models import Order, OrderStatus, OrderType, AssetType, OrderCategory
    from datetime import datetime
    def mk(oid, **kw):
        d=dict(order_id=oid, strategy_id='s1', stock_code='600000.SH', order_type=OrderType.BUY,
               asset_type=AssetType.STOCK_A, order_category=OrderCategory.LIMIT,
               order_price=10.0, order_quantity=100, order_status=OrderStatus.PENDING,
               create_time=datetime.now(), update_time=datetime.now(), account_id='a1')
        d.update(kw); return Order(**d)
    c = OrderCache()
    assert c.set(mk('o1', filled_quantity=999)) is False
    assert c.set(mk('o2', metadata={'reserved_amount': float('nan')})) is False
    assert c.set(mk('o3')) is True
    assert c.update(mk('o3', filled_quantity=50, update_time=None)) is False

def test_pattern_score_finite():
    import importlib.util, pathlib
    src = pathlib.Path('gui/widgets/analysis_tabs/pattern_tab_pro.py').read_text(encoding='utf-8')
    ns = {}
    start = src.index('def _pattern_score')
    end = src.index('\n\n', start)
    exec(src[start:end], ns)
    f = ns['_pattern_score']
    assert f({'score': float('inf')}) == 0.0
    assert f({'score': True}) == 0.0
    assert f({'score': 2.5}) == 0.0
    assert f({'score': 0.8}) == 0.8
    assert f({'score': float('nan')}) == 0.0

def test_realtime_monitor_interval():
    from backtest.real_time_backtest_monitor import RealTimeBacktestMonitor
    with pytest.raises(ValueError):
        RealTimeBacktestMonitor(update_interval=float('inf'))
    with pytest.raises(ValueError):
        RealTimeBacktestMonitor(update_interval=float('nan'))

def test_adj_identity_all_nan_and_dup():
    from strategies.adj_vwap_strategies import _time_identity_ok
    idx = pd.date_range('2024-01-01', periods=5, freq='B')
    df = pd.DataFrame({'close': [1]*5, 'code': [None]*5, 'ts_code': ['000001.SZ']*5}, index=idx)
    assert _time_identity_ok(df, '600000.SH') is False
    df2 = pd.DataFrame({'close': [1]*5, 'symbol': ['600000.SH']*5},
                       index=[idx[0], idx[0], idx[1], idx[2], idx[3]])
    assert _time_identity_ok(df2, '600000.SH') is False
    df3 = pd.DataFrame({'close': [1]*5, 'symbol': ['600000.SH']*5}, index=idx)
    assert _time_identity_ok(df3, '600000.SH') is True

def test_boll_wrong_side_stop():
    from core.strategy.builtin_strategies import BollingerBandsStrategy
    n = 60
    close = np.concatenate([np.linspace(100, 80, 40), np.linspace(80, 130, 20)])
    idx = pd.date_range('2024-01-01', periods=n, freq='B')
    df = pd.DataFrame({'open': close, 'high': close*1.01, 'low': close*0.99,
                       'close': close, 'volume': [1000]*n, 'symbol': ['600000.SH']*n}, index=idx)
    from core.strategy.base_strategy import StrategyStatus
    s = BollingerBandsStrategy(); s.set_parameter('min_confidence', 0.0); s.status = StrategyStatus.RUNNING
    for sig in s.generate_signals(df):
        if sig.stop_loss is not None:
            assert sig.stop_loss < sig.price
        if sig.take_profit is not None:
            assert sig.take_profit > sig.price

def test_ma_first_entry():
    from core.strategy.builtin_strategies import MAStrategy
    n = 60
    close = np.linspace(10, 20, n)
    idx = pd.date_range('2024-01-01', periods=n, freq='B')
    df = pd.DataFrame({'open': close, 'high': close*1.01, 'low': close*0.99,
                       'close': close, 'volume': [1000]*n, 'symbol': ['600000.SH']*n}, index=idx)
    from core.strategy.base_strategy import StrategyStatus
    s = MAStrategy(); s.set_parameter('min_confidence', 0.0); s.status = StrategyStatus.RUNNING
    sigs = s.generate_signals(df)
    assert len(sigs) >= 1

def test_async_cache_ttl_cap():
    from backtest.async_io_manager import SmartDataCache
    c = SmartDataCache(max_memory_mb=10)
    assert c.put('k', b'x', ttl=1e308) is False
    assert c.put('k', b'x', ttl=60) is True

def test_resource_copy_deep_and_typo():
    from backtest.resource_manager import SmartDataManager
    m = SmartDataManager.__new__(SmartDataManager)
    src = {'a': [1, 2]}
    cp = m.get_data_copy(src, 'smart')
    cp['a'].append(99)
    assert src == {'a': [1, 2]}
    with pytest.raises(ValueError):
        m.get_data_copy(src, 'smrat')

def test_base_service_lifecycle_serial():
    import threading, time
    from core.services.base_service import BaseService
    calls = []
    class S(BaseService):
        def _do_initialize(self):
            time.sleep(0.05); calls.append('init')
        def _do_dispose(self):
            calls.append('dispose')
    s = S()
    ts = [threading.Thread(target=s.initialize) for _ in range(4)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert calls.count('init') == 1 and s.initialized and not s.disposed
    s.dispose()
    assert s.disposed and not s.initialized
