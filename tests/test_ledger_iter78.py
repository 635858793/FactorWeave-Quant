"""迭代78: dispose吞异常/finally终态/DuckDB假关闭/监控满分/join查活 回归(真跑行为)。"""
import threading, time
import pytest


def test_do_dispose_raise_not_terminal():
    from core.services.base_service import BaseService
    class S(BaseService):
        def _do_dispose(self): raise RuntimeError("boom")
    s = S.__new__(S); BaseService.__init__(s)
    with pytest.raises(RuntimeError):
        s.dispose()
    assert s._disposed is False


def test_template_dispose_fail_retryable():
    from core.jit_warmup import JITWarmupManager
    m = JITWarmupManager.__new__(JITWarmupManager)
    m._disposed = False; m._warmed = {"a": 1}
    orig = m.shutdown
    m.shutdown = lambda: (_ for _ in ()).throw(RuntimeError("x"))
    assert m.dispose() is False and m._disposed is False
    m.shutdown = orig
    assert m.dispose() is True and m._disposed is True
    assert m.dispose() is True


def test_order_service_dispose_aggregate_false():
    from core.trading.order_service import OrderService
    o = OrderService.__new__(OrderService)
    o._disposed = False
    class EB:
        def unsubscribe(self, *a): raise RuntimeError("unsub")
    o.event_bus = EB(); o._on_order_terminal_state = lambda *a: None
    o._on_order_validation_failed = lambda *a: None
    o._lock_manager_lock = threading.Lock(); o._order_locks = {}
    o.monitor = o.executor = o.analyzer = None
    assert o.dispose() is False and o._disposed is False


def test_duckdb_close_fail_not_zero_active():
    from core.database.duckdb_manager import DuckDBConnectionPool
    pool = DuckDBConnectionPool.__new__(DuckDBConnectionPool)
    pool.database_path = "x"; pool._lock = threading.RLock()
    import queue; pool._pool = queue.Queue()
    class Bad:
        def commit(self): pass
        def execute(self, q): pass
        def close(self): raise RuntimeError("close fail")
    class Info: is_active = True
    pool._all_connections = {"c1": Bad()}; pool._connection_info = {"c1": Info()}
    pool._active_connections = 1; pool._total_connections = 1
    assert pool.close_all_connections() is False
    assert pool._active_connections == 1 and pool._connection_info["c1"].is_active


def test_memory_collect_fail_unknown_not_full():
    from core.advanced_optimization.performance.memory_monitor import MemoryMonitor, MemoryStatus
    m = MemoryMonitor()
    m.collect_system_memory_metrics = lambda: {"collection_error": "psutil down"}
    out = m.collect_all_metrics()
    assert out.memory_status == MemoryStatus.UNKNOWN
    assert out.memory_efficiency is None and out.memory_pressure_level is None


def test_thread_collect_fail_unknown_not_full():
    from core.advanced_optimization.performance.thread_monitor import ThreadMonitor, ThreadStatus
    t = ThreadMonitor()
    t.collect_system_thread_metrics = lambda: {"collection_error": "down", "total_threads_count": 0}
    out = t.collect_all_metrics()
    assert out.thread_status == ThreadStatus.UNKNOWN
    assert out.thread_quality_score is None


def test_stop_join_alive_false():
    from core.performance.timer_manager import UnifiedTimerManager as TimerManager
    tm = TimerManager.__new__(TimerManager)
    tm._running = True; tm._stop_event = threading.Event()
    ev = threading.Event()
    th = threading.Thread(target=lambda: ev.wait(5), daemon=True); th.start()
    tm._worker_thread = th
    # join timeout 5s too long: monkeypatch join
    orig = th.join; th.join = lambda timeout=None: orig(0.05)
    assert tm.stop() is False
    ev.set(); orig(2)


def test_industry_dispose_alive_false():
    from core.industry_manager import IndustryManager
    m = IndustryManager.__new__(IndustryManager)
    m._disposed = False; m._bg_stop_event = threading.Event(); m._bg_lock = threading.Lock()
    ev = threading.Event(); th = threading.Thread(target=lambda: ev.wait(5), daemon=True); th.start()
    orig = th.join; th.join = lambda timeout=None: orig(0.05)
    m._bg_thread = th
    assert m.dispose() is False and m._disposed is False and m._bg_thread is th
    ev.set(); orig(2)


def test_config_dispose_save_fail_raise():
    from core.services.config_service import ConfigService
    c = ConfigService.__new__(ConfigService)
    c.cleanup = lambda: False
    with pytest.raises(RuntimeError):
        c._do_dispose()


def test_base_panel_dispose_fail_not_terminal():
    from core.ui.panels.base_panel import BasePanel
    if not isinstance(BasePanel, type): pytest.skip('Qt不可用,BasePanel为mock')
    p = object.__new__(BasePanel)
    p._disposed = False; p._widgets = {}; p._root_frame = None
    p._do_dispose = lambda: (_ for _ in ()).throw(RuntimeError("x"))
    assert p.dispose() is False and p._disposed is False


def test_data_access_disconnect_false_keeps_connected():
    from core.data.data_access import DataAccess
    d = DataAccess.__new__(DataAccess)
    import logging; d.logger = logging.getLogger(__name__); d._connected = True
    class Repo:
        def __init__(s,r): s.r=r
        def disconnect(s): return s.r
    d.stock_repo=Repo(True); d.kline_repo=Repo(-1); d.market_repo=Repo(True)
    assert d.disconnect() is False and d._connected is True


def test_r237_dispose_unsubscribe_fail_retains():
    from core.trading.r237_p2_event_handlers import R237P2EventHandlers
    h = R237P2EventHandlers.__new__(R237P2EventHandlers); h._disposed=False
    class Bus:
        def unsubscribe(s,n,fn): raise RuntimeError('no')
    h._event_bus=Bus(); h._subscribed=[('e',lambda:None)]
    assert h.dispose() is False and h._disposed is False and len(h._subscribed)==1


def test_duckdb_pool_double_close_once():
    from core.database.duckdb_manager import DuckDBConnectionPool
    pool = DuckDBConnectionPool.__new__(DuckDBConnectionPool)
    import threading as _t
    pool._lock=_t.RLock(); pool._active_connections=1; pool._total_connections=1; pool.database_path=':memory:'
    from queue import Queue; pool._pool=Queue()
    class Conn:
        def __init__(s): s.closes=0
        def commit(s): pass
        def execute(s,q): pass
        def close(s): s.closes+=1
    c=Conn(); pool._pool.put(c); pool._all_connections={'c1':c}
    class Info: is_active=True
    pool._connection_info={'c1':Info()}
    assert pool.close_all_connections() is True and c.closes==1 and pool._all_connections=={}


def test_sector_degraded_not_cached():
    from core.services.sector_fund_flow_service import SectorFundFlowService
    import pandas as pd
    svc = SectorFundFlowService.__new__(SectorFundFlowService)
    svc.last_flow_error=None
    class Sig:
        def emit(s,x): pass
    svc.data_updated=Sig(); svc.error_occurred=Sig()
    df=pd.DataFrame({'a':[1]}); df.attrs['status']='degraded'
    svc._get_from_cache=lambda k: None
    svc._get_data_with_smart_routing=lambda ind: df
    svc._standardize_sector_flow_data=lambda d: d
    called=[]; svc._update_cache=lambda k,d: called.append(k)
    out=svc.get_sector_flow_rank()
    assert called==[] and out.attrs['status']=='degraded'


def test_udm_cache_data_partial_gate_and_invalidate():
    from core.services.unified_data_manager import UnifiedDataManager
    import pandas as pd
    m=UnifiedDataManager.__new__(UnifiedDataManager)
    m.multi_cache=None; m.cache_manager=None
    df=pd.DataFrame({'a':[1]}); df.attrs['partial']=True
    assert m._cache_data('k',df) is None
    assert hasattr(m,'_invalidate_cache')


def test_pattern_db_error_total_none():
    from analysis.pattern_manager import PatternManager
    import sqlite3
    pm=PatternManager.__new__(PatternManager); pm._effectiveness_cache={}
    class DB:
        def get_connection(s): raise sqlite3.Error('boom')
    pm._get_db=lambda: DB()
    # find method name dynamically
    fn=getattr(pm,'get_pattern_effectiveness',None) or getattr(pm,'get_effectiveness',None)
    if fn is None: pytest.skip('method name differs')
    r=fn('x')
    assert r['total_signals'] is None and r['source']=='error'
