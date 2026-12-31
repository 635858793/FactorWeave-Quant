# 迭代95回归: 历史冒充/账户串号/快照陈旧/参数毒化/插件假健康/活引用
from datetime import datetime, timedelta
from types import SimpleNamespace
import pandas as pd
import pytest


def test_tencent_historical_date_not_relabelled(monkeypatch):
    import plugins.data_sources.stock.tencent_plugin as m
    monkeypatch.setattr(m.TencentIntradayProvider, '_parse_payload',
                        classmethod(lambda cls, p, c: ([('0930', '10', '1', '1000')], '20260102')))
    class R:
        def raise_for_status(self): pass
        def json(self): return {}
    monkeypatch.setattr(m.requests, 'get', lambda *a, **k: R())
    df = m.TencentIntradayProvider.fetch_intraday('600000', '20250102')
    assert df.empty and df.attrs.get('error') == 'historical_date_unsupported'


def test_ema_read_does_not_drift():
    from core.services.realtime_compute_engine import EMAProcessor
    p = EMAProcessor('600519', period=3)
    for v in [10, 11, 12, 13]:
        p.add_data({'price': v, 'timestamp': datetime.now()})
    a = p.calculate(); b = p.calculate(); c = p.calculate()
    assert a == b == c


def test_unbound_real_broker_query_rejected():
    from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
    from core.trading.interfaces.miniqmt_trading_interface import MiniQMTTradingInterface
    c = CTPTradingInterface.__new__(CTPTradingInterface)
    assert c.query_fund_info('acc1') is None
    assert c.query_positions('acc1') is None
    q = MiniQMTTradingInterface.__new__(MiniQMTTradingInterface)
    assert q.query_fund_info('acc1').get('error') == 'unbound_account'
    assert q.query_positions('acc1') is None


def test_order_fill_poison_rejected():
    from core.trading.order_models import OrderFill
    base = dict(fill_id='f1', order_id='o1', stock_code='600519', fill_price=10.0,
                fill_quantity=100, fill_time=datetime.now().isoformat(), commission=1.0)
    assert OrderFill.from_dict(base).fill_quantity == 100
    for bad in [{'fill_price': float('nan')}, {'fill_quantity': -1},
                {'fill_quantity': True}, {'commission': -1},
                {'fill_time': (datetime.now() + timedelta(days=1)).isoformat()}]:
        with pytest.raises(ValueError):
            OrderFill.from_dict({**base, **bad})


def test_vectorized_nan_capital_and_stop_rejected():
    from backtest.backtest_optimizer import VectorizedBacktestEngine
    opt = VectorizedBacktestEngine.__new__(VectorizedBacktestEngine)
    from loguru import logger as _lg; opt.logger=_lg
    data = pd.DataFrame({'close': [10.0, 11.0], 'signal': [1.0, 0.0]})
    with pytest.raises(ValueError):
        opt.run_vectorized_backtest(data, initial_capital=float('nan'))
    with pytest.raises(ValueError):
        opt.run_vectorized_backtest_with_risk(data, stop_loss_pct=float('nan'))


def test_smart_cache_nan_capacity_rejected():
    from backtest.async_io_manager import SmartDataCache
    with pytest.raises(ValueError):
        SmartDataCache(max_memory_mb=float('nan'))


def test_crypto_health_stale_not_healthy():
    from plugins.data_sources.crypto.crypto_universal_plugin import CryptoUniversalPlugin
    p = CryptoUniversalPlugin.__new__(CryptoUniversalPlugin)
    p._exchange_health = {'binance': {'available': True, 'health_score': 0.9,
                                      'last_check': datetime.now() - timedelta(days=2)}}
    assert p._is_exchange_healthy('binance') is False
    p._exchange_health['binance']['last_check'] = datetime.now()
    assert p._is_exchange_healthy('binance') is True


def test_alert_cooldown_future_not_suppress():
    from core.services.alert_rule_engine import AlertRule
    r = AlertRule.__new__(AlertRule)
    r.enabled = True; r.cooldown_minutes = 60
    r.last_execution = datetime.now() + timedelta(days=1)
    r.current_hour = None; r.last_reset_hour = datetime.now().hour
    r.execution_count = 0; r.max_executions_per_hour = 100
    assert r.should_execute() is True
    assert r.last_execution is None


def test_live_reference_copies():
    from gui.widgets.strategy_debugger import BreakpointManager
    bm = BreakpointManager.__new__(BreakpointManager)
    bm.breakpoints = {'a.py': {1, 2}}
    s = bm.get_breakpoints('a.py'); s.add(99)
    assert bm.breakpoints['a.py'] == {1, 2}
