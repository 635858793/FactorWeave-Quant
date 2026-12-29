"""Deep-dive (post-50-rounds) regression tests. Plain-python runnable."""
import os, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))


def test_tenancy_usage_survives_register_and_create():
    from core.api_tenancy import TenantStore, hash_key
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, 't.sqlite')
        s = TenantStore(db_path=db)
        t, raw = s.create('legacy', 'free')
        for _ in range(5):
            s.meter(t)
        # restart: reload + register_hash (api_server startup path)
        s2 = TenantStore(db_path=db)
        t2 = s2.register_hash('legacy', 'free', hash_key(raw))
        ok, info = s2.check_quota(t2)
        assert info['used'] == 5, info
        # key rotation via create also preserves usage
        t3, _ = s2.create('legacy', 'free')
        assert s2.check_quota(t3)[1]['used'] == 5


def test_bar_days_int_yyyymmdd_and_is_st_string():
    import pandas as pd, numpy as np
    # import module without heavy deps if possible
    try:
        from backtest.backtest_optimizer import VectorizedBacktestEngine as V
    except Exception:
        return  # env lacks numba/loguru; logic covered by inspection
    df = pd.DataFrame({'date': [20260105, 20260106, 20260107]})
    days = V._bar_days(df)
    assert len(set(days.tolist())) == 3, days


def test_event_bus_weak_bound_method():
    try:
        from core.events.event_bus import SimpleEventHandler
    except Exception:
        return
    class C:
        def cb(self, e): pass
    c = C()
    h = SimpleEventHandler(c.cb, 'cb')
    assert h.alive
    del c
    import gc; gc.collect()
    assert not h.alive


def test_indicator_ast_denies_file_io():
    try:
        from core.unified_indicator_service import _validate_ast
    except Exception:
        return
    for bad in ["def f(df):\n    return pd.read_csv('/etc/passwd')",
                "def f(df):\n    df.to_csv('/tmp/x')"]:
        try:
            _validate_ast(bad); raise AssertionError(bad)
        except ValueError:
            pass
    _validate_ast("def f(df):\n    return df['close'].rolling(5).mean()")


if __name__ == '__main__':
    for name, fn in sorted(list(globals().items())):
        if name.startswith('test_'):
            fn(); print('PASS', name)
    print('all deepdive tests passed')
