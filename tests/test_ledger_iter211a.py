"""iter211a: 券商资金/持仓别名互核+模拟/身份、miniQMT查单冲突、
信号重复列、metadata严格JSON、冷却表硬上限、UI未来戳、缓存上限。"""
import time
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import pytest


# ---------- P2-1 券商资金/持仓归一 ----------
def _mgr():
    from core.trading.account_manager import AccountManager
    m = object.__new__(AccountManager)
    m.last_sync_error = None
    return m


_ACCT = NS(account_id='A1', user_id='u1')
_FUND = dict(account_id='A1', total_assets=10000., available_balance=5000.,
             frozen_balance=1000., market_value=4000., total_balance=6000.)
_POS = dict(account_id='A1', stock_code='600000', quantity=100,
            available_quantity=100, avg_price=10., current_price=11.,
            market_value=1100.)


@pytest.mark.parametrize('mut', [
    {'total_asset': 1.}, {'available_cash': 1.}, {'frozen_cash': 9999.},
    {'total_assets': None, 'total_asset': 1., 'available_cash': 1.},
    {'owner_id': 'EVIL'}, {'user_id': 'EVIL'},
    {'metadata': {'owner_id': 'EVIL'}},
    {'metadata': {'is_simulated': True}}, {'is_simulated': True},
    {'is_simulated': 'yes'}, {'metadata': 'is_simulated'},
])
def test_broker_fund_conflicts_rejected(mut):
    assert _mgr()._normalize_broker_fund(_ACCT, {**_FUND, **mut}) is None


@pytest.mark.parametrize('mut', [
    {},  # 基线合法
    {'total_asset': 10000., 'available_cash': 5000., 'frozen_cash': 1000.},
    {'total_assets': None, 'total_asset': 10000.},  # 首键None回退次键
    {'owner_id': 'A1'}, {'user_id': 'u1'}, {'owner_id': 'u1'},
    {'is_simulated': False, 'metadata': {'is_simulated': 'false'}},
    {'cash': 6000.},  # cash含冻结语义不同,不与available互核
])
def test_broker_fund_legit_not_killed(mut):
    got = _mgr()._normalize_broker_fund(_ACCT, {**_FUND, **mut})
    assert got is not None and got.total_assets == 10000.
    assert got.available_balance == 5000.


@pytest.mark.parametrize('mut', [
    {'volume': 999}, {'can_use_volume': 0}, {'available': 0},
    {'open_price': 1.}, {'last_price': 1.},
    {'side': 'long', 'position_side': 'short'},
    {'side': 'buy', 'position_side': '空头'},
    {'is_simulated': True}, {'metadata': {'is_simulated': True}},
    {'metadata': {'user_id': 'EVIL'}},
])
def test_broker_position_conflicts_rejected(mut):
    assert _mgr()._normalize_broker_position(_ACCT, {**_POS, **mut}) is None


@pytest.mark.parametrize('mut', [
    {},
    {'volume': 100, 'can_use_volume': 100, 'open_price': 10.,
     'last_price': 11., 'side': 'buy', 'position_side': '多头'},
    {'quantity': None, 'volume': 100},
    {'is_simulated': False, 'metadata': {'is_simulated': False}},
    {'side': 'long'},
    {'available': True},  # bool 可交易标志不作可用量误杀
])
def test_broker_position_legit_not_killed(mut):
    got = _mgr()._normalize_broker_position(_ACCT, {**_POS, **mut})
    assert got is not None and got.quantity == 100


def test_broker_position_alias_same_id_no_split():
    m = _mgr()
    ids = {m._normalize_broker_position(
        _ACCT, {**_POS, 'stock_code': c}).position_id
        for c in ('600000', '600000.SH', 'SH600000')}
    assert ids == {'A1:stock_a:long:600000.SH'}
    # 深市裸码补 SZ,不与沪市同码混淆
    sz = m._normalize_broker_position(
        _ACCT, {**_POS, 'stock_code': '000001'})
    assert sz.position_id.endswith(':000001.SZ')


# ---------- P2-2 miniQMT 查单 ----------
def _query(rows, order_id='o1'):
    from core.trading.interfaces.miniqmt_trading_interface import (
        MiniQMTTradingInterface, MiniQMTConfig)
    i = MiniQMTTradingInterface(MiniQMTConfig(account_id='A1'))
    i._logged_in = True
    i._orders = {}
    i._query_orders_cached = lambda: rows
    return i.query_order_status(order_id, exchange_order_id=123)


_ORDER = dict(order_id=123, account_id='A1', order_remark='o1',
              order_status=56, traded_volume=100, traded_price=10.,
              remain_qty=0)


@pytest.mark.parametrize('mut', [
    {'remark': 'OTHER'}, {'status': 53}, {'filled_qty': 0},
    {'avg_price': 1.}, {'remaining_quantity': 5},
    {'remain_qty': -5}, {'traded_volume': -1}, {'filled_qty': 100.5,
                                                  'traded_volume': 100.5},
])
def test_miniqmt_query_alias_conflict_unknown(mut):
    from core.trading.trading_types import ExecutionStatus
    r = _query([{**_ORDER, **mut}])
    assert r.status == ExecutionStatus.UNKNOWN
    assert r.details.get('reconciliation_required') is True


def test_miniqmt_query_duplicate_rows_conflict_unknown():
    from core.trading.trading_types import ExecutionStatus
    # 异账户第二行 / 异状态第二行:不得取首行报已成
    for second in ({**_ORDER, 'account_id': 'EVIL'},
                   {**_ORDER, 'order_status': 53}):
        r = _query([dict(_ORDER), second])
        assert r.status == ExecutionStatus.UNKNOWN
        assert r.error_code == 'DUPLICATE_ORDER_ROWS'


@pytest.mark.parametrize('rows', [
    [dict(_ORDER)],
    [{**_ORDER, 'remark': 'o1', 'status': 56, 'filled_qty': 100,
      'avg_price': 10., 'remaining_quantity': 0}],  # 等值别名不误杀
    [dict(_ORDER), dict(_ORDER)],  # 完全一致重复行不误杀
    [{**_ORDER, 'stock_code': '600000', 'symbol': '600000.SH'}],
])
def test_miniqmt_query_legit_not_killed(rows):
    from core.trading.trading_types import ExecutionStatus
    r = _query(rows)
    assert r.status == ExecutionStatus.SUCCESS
    assert r.details['order_status'] == 'filled'
    assert r.details['remaining_quantity'] == 0


# ---------- P2-3 信号生成重复列 ----------
def test_signal_generator_duplicate_columns_rejected():
    import pandas as pd
    from backtest.strategy.signal_generator import SignalGenerator
    g = SignalGenerator()
    g._registry = object()
    g._engine = NS(execute_strategy=lambda *a, **k: (
        [], {'success': True, 'status': 'completed', 'signals_count': 0}))
    df = pd.DataFrame([['600000', '000001', 10.]],
                      columns=['code', 'code', 'close'])
    with pytest.raises(RuntimeError, match='重复列'):
        g.generate_signals(df, 's')
    # 合法单身份列不误杀
    ok = pd.DataFrame({'code': ['600000'], 'close': [10.]})
    out = g.generate_signals(ok, 's')
    assert list(out['signal']) == [0]


# ---------- P3-4 metadata 严格 JSON ----------
@pytest.mark.parametrize('text', [
    '{"is_simulated":true,"is_simulated":false}',
    '{"a":{"x":1,"x":2}}',  # 嵌套重复键
    '{"x":NaN}', '{"x":Infinity}', '{"x":-Infinity}', '{"x":1e999}',
])
def test_metadata_strict_json_rejected(text):
    from core.trading.order_models import Order
    from core.trading.account_models import _parse_metadata
    from core.strategy.strategy_database import _strict_json_loads
    for fn in (Order._parse_metadata, _parse_metadata, _strict_json_loads):
        with pytest.raises(ValueError):
            fn(text)


def test_metadata_strict_json_legit_not_killed():
    from core.trading.order_models import Order
    from core.trading.account_models import _parse_metadata
    assert Order._parse_metadata('{"is_simulated":false,"x":1.5}') == \
        {'is_simulated': False, 'x': 1.5}
    assert _parse_metadata({'x': [1, 2.5]}) == {'x': [1, 2.5]}
    with pytest.raises(ValueError):
        _parse_metadata({'x': float('nan')})  # 直传dict非有限亦拒


# ---------- P3-5 冷却表硬上限 ----------
def _risk_with_cooldown(entries):
    from core.risk_alert import RiskAlertSystem
    r = RiskAlertSystem()
    r._control_cooldown = dict(entries)
    r.risk_controls['emergency_liquidation'] = \
        lambda a: a.update(action_delivered=True)
    r.risk_controls['stop_trading'] = \
        lambda a: a.update(action_delivered=True)
    return r


def _alert(level='critical', metric='new'):
    return dict(level=level, type='t', metric=metric,
                account_id='A', message='x')


def test_cooldown_table_hard_cap_all_critical():
    now = time.time()
    r = _risk_with_cooldown(
        {('t', f'm{i}', 'critical', 'A'): now for i in range(1000)})
    a = _alert()
    r._execute_risk_controls([a])
    assert len(r._control_cooldown) == 1000  # 不再无界涨
    assert a['action_delivered'] is True  # 本次处置照常送达
    assert a['cooldown_not_recorded'] is True  # 未记录须披露
    assert r.last_cooldown_overflow


def test_cooldown_evicts_oldest_noncritical_first():
    now = time.time()
    entries = {('t', f'm{i}', 'critical', 'A'): now for i in range(999)}
    entries[('t', 'old-medium', 'medium', 'A')] = now - 10
    r = _risk_with_cooldown(entries)
    a = _alert()
    r._execute_risk_controls([a])
    assert len(r._control_cooldown) == 1000
    assert ('t', 'new', 'critical', 'A') in r._control_cooldown
    assert ('t', 'old-medium', 'medium', 'A') not in r._control_cooldown
    assert a.get('cooldown_evicted_noncritical') is True


def test_cooldown_expired_purged_and_legit_recorded():
    now = time.time()
    r = _risk_with_cooldown(
        {('t', f'm{i}', 'critical', 'A'): now - 10000 for i in range(1000)})
    a = _alert()
    r._execute_risk_controls([a])
    assert list(r._control_cooldown) == [('t', 'new', 'critical', 'A')]


# ---------- P3-6 UI 最新结果未来戳/别名冲突 ----------
def test_ui_future_timestamp_not_latest():
    from backtest.professional_ui_system import _latest_backtest_result
    recent = {'timestamp': time.time() - 60, 'id': 'recent'}
    future = {'timestamp': time.time() + 86400 * 365, 'id': 'future'}
    assert _latest_backtest_result([recent, future])['id'] == 'recent'
    assert _latest_backtest_result([future, recent])['id'] == 'recent'
    # 无戳结果亦压过未来戳未评估行
    plain = {'id': 'plain'}
    assert _latest_backtest_result([future, plain])['id'] == 'plain'


def test_ui_time_alias_conflict_unevaluated():
    from backtest.professional_ui_system import _latest_backtest_result
    recent = {'timestamp': time.time() - 60, 'id': 'recent'}
    conflict = {'timestamp': time.time() - 30,
                'created_at': datetime.fromtimestamp(
                    time.time() - 86400).isoformat(),
                'id': 'conflict'}
    assert _latest_backtest_result([conflict, recent])['id'] == 'recent'
    # 等值别名(容差内)不误杀,仍按时间选最新
    same = {'timestamp': time.time() - 30,
            'created_at': datetime.fromtimestamp(
                time.time() - 30).isoformat(),
            'id': 'same'}
    assert _latest_backtest_result([recent, same])['id'] == 'same'
    # created 与 completed 是不同事件,跨组不同不算冲突未评估
    lifecycle = {'created_at': datetime.fromtimestamp(
                     time.time() - 86400).isoformat(),
                 'completed_at': datetime.fromtimestamp(
                     time.time() - 30).isoformat(),
                 'id': 'lifecycle'}
    assert _latest_backtest_result(
        [lifecycle, {'id': 'plain'}])['id'] == 'lifecycle'


# ---------- P3-7 缓存条数上限/零字节记账 ----------
def test_async_cache_size_hard_cap():
    from backtest.async_io_manager import AsyncIOManager
    with pytest.raises(ValueError):
        AsyncIOManager(cache_size=10001)
    a = AsyncIOManager(cache_size=10000)
    a.cleanup()


def test_zero_byte_entry_min_accounting():
    import numpy as np
    from backtest.async_io_manager import AsyncIOManager, SmartDataCache
    assert AsyncIOManager._entry_bytes(b'') >= 64
    assert AsyncIOManager._entry_bytes(np.array([])) >= 64
    c = SmartDataCache(max_memory_mb=1)
    assert c._calculate_size(b'') >= 64
    assert c.put('k', b'') is True
    assert c.current_memory_usage >= 64
    assert c.get('k') == b''
