"""iter210a: CTP凭据原子化/对账resolved/账户资金身份/别名合并/
风控规则CAS/量价别名/选股判重/情景新鲜度 回归。"""
import copy
import os
import threading
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest


# ---------- 1 CTP 凭据半应用 ----------
def _ctp_case(logged=True, fail_field=None, unknown=False, bound=None,
              disconnect_ok=True):
    from core.trading.order_executor import OrderExecutor
    from core.trading.interfaces.ctp_trading_interface import (
        CTPTradingInterface)
    from core.trading.account_models import TradingInterfaceType
    from core.plugin_types import AssetType
    iface = CTPTradingInterface.__new__(CTPTradingInterface)

    class Cfg:
        def __setattr__(self, k, v):
            if k == fail_field:
                raise RuntimeError('boom ' + k)
            object.__setattr__(self, k, v)
    cfg = Cfg()
    for k, v in dict(
            broker_id='9999', investor_id='old', password='oldpw',
            trade_front='tcp://180.168.146.187:10130', quote_front='q',
            app_id='a', auth_code='x', product_info='p',
            use_simulation=True).items():
        object.__setattr__(cfg, k, v)
    iface.config = cfg
    iface._connected = logged
    iface._logged_in = logged
    iface.bound_account_id = bound
    iface.is_real_broker = False
    iface.is_simulated = True
    iface.disconnect_calls = 0

    def disc():
        iface.disconnect_calls += 1
        if not disconnect_ok:
            return False
        iface._connected = False
        iface._logged_in = False
        iface.bound_account_id = None
        return True
    iface.disconnect = disc
    acct = NS(
        account_id='new-acct',
        trading_interface_type=TradingInterfaceType.CTP, metadata={},
        ctp_broker_id='' if unknown else '9999',
        ctp_investor_id='new', ctp_password='newpw',
        ctp_trade_front='' if unknown else 'tcp://180.168.146.187:10130',
        ctp_quote_front='q2', ctp_app_id='a2', ctp_auth_code='y',
        ctp_product_info='p2',
        ctp_use_simulation=None if unknown else True,
        institution_name='x')
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._trading_interfaces = {AssetType.FUTURES: iface}
    ex._interface_health = {AssetType.FUTURES: {
        'connected': True, 'logged_in': True, 'last_error': None}}
    ex.service_container = NS(
        resolve=lambda cls: NS(get_all_accounts=lambda: [acct]))
    ex._load_account_info_to_interfaces()
    return iface, cfg, ex._interface_health[AssetType.FUTURES]


def test_ctp_logged_in_rebind_disconnects_first():
    iface, cfg, health = _ctp_case(logged=True)
    assert iface.disconnect_calls == 1
    assert iface.bound_account_id == 'new-acct'
    assert cfg.investor_id == 'new'
    assert iface._logged_in is False
    assert health['connected'] is False and health['logged_in'] is False


def test_ctp_half_apply_rolls_back_bound_last():
    iface, cfg, health = _ctp_case(logged=False, fail_field='auth_code')
    assert iface.bound_account_id is None  # 未串号
    assert cfg.investor_id == 'old' and cfg.password == 'oldpw'
    assert health['connected'] is False and health['logged_in'] is False
    assert '回滚' in health['last_error']


def test_ctp_unknown_identity_clears_atomically():
    iface, cfg, health = _ctp_case(logged=True, unknown=True)
    assert iface.disconnect_calls == 1
    assert iface.bound_account_id is None
    assert cfg.investor_id is None and cfg.password is None
    assert iface._logged_in is False
    assert health['logged_in'] is False


def test_ctp_disconnect_failure_refuses_rebind():
    iface, cfg, health = _ctp_case(logged=True, disconnect_ok=False)
    assert iface.bound_account_id is None
    assert cfg.investor_id == 'old'
    assert 'disconnect' in health['last_error']


def test_ctp_bound_other_account_refused_no_disconnect():
    iface, cfg, health = _ctp_case(logged=True, bound='other-acct')
    assert iface.disconnect_calls == 0
    assert iface.bound_account_id == 'other-acct'
    assert cfg.investor_id == 'old'


def test_ctp_not_logged_normal_apply():
    iface, cfg, health = _ctp_case(logged=False)
    assert iface.disconnect_calls == 0
    assert iface.bound_account_id == 'new-acct'
    assert cfg.investor_id == 'new'


# ---------- 2 对账 resolved ----------
def _reconcile(status, oid='o1', details=None, simulated=False):
    from core.trading.order_service import OrderService
    svc = OrderService.__new__(OrderService)
    svc._get_active_orders_checked = lambda account_id=None: (
        [NS(order_id='o1', metadata={})], None)
    svc.repository = NS(iter_orders=lambda q, max_total=0: [])
    svc.query_order_status = lambda _oid: NS(
        status=status, order_id=oid, details=details or {},
        simulated=simulated, error_code=None)
    return svc, svc.reconcile_active_orders()


@pytest.mark.parametrize('status_name', [
    'PENDING', 'TIMEOUT', 'REJECTED', 'SIMULATED', 'FAILED', 'UNKNOWN'])
def test_reconcile_non_terminal_not_resolved(status_name):
    from core.trading.trading_types import ExecutionStatus
    svc, resolved = _reconcile(getattr(ExecutionStatus, status_name))
    assert resolved == 0
    assert svc.last_reconcile_error
    assert svc.last_reconcile_detail['failed'] + \
        svc.last_reconcile_detail['degraded'] == 1


def test_reconcile_wrong_order_id_not_resolved():
    from core.trading.trading_types import ExecutionStatus
    svc, resolved = _reconcile(
        ExecutionStatus.SUCCESS, oid='WRONG',
        details={'order_status': 'filled'})
    assert resolved == 0 and svc.last_reconcile_error


@pytest.mark.parametrize('details,resolved', [
    ({'order_status': 'filled'}, 1),
    ({'order_status': 'cancelled'}, 1),
    ({'order_status': 'expired'}, 1),
    ({'order_status': 'filled', 'degraded': 'false'}, 1),
    ({'order_status': 'filled', 'degraded': 'true'}, 0),
    ({'order_status': 'filled', 'stale': True}, 0),
    ({'order_status': 'filled', 'success': 'false'}, 0),
    ({'order_status': 'submitted'}, 0),
    ({'order_status': 'rejected'}, 0),
    ({}, 0),
])
def test_reconcile_success_needs_terminal_and_clean_markers(details, resolved):
    from core.trading.trading_types import ExecutionStatus
    svc, got = _reconcile(ExecutionStatus.SUCCESS, details=details)
    assert got == resolved
    assert bool(svc.last_reconcile_error) is (resolved == 0)


def test_reconcile_simulated_flag_not_resolved():
    from core.trading.trading_types import ExecutionStatus
    svc, resolved = _reconcile(
        ExecutionStatus.SUCCESS, details={'order_status': 'filled'},
        simulated=True)
    assert resolved == 0 and svc.last_reconcile_error


# ---------- 3/4/8 account_manager ----------
def _mgr():
    from core.trading.account_manager import AccountManager
    m = AccountManager.__new__(AccountManager)
    m._account_lock = threading.RLock()
    m._position_lock = threading.RLock()
    m._fund_info_lock = threading.RLock()
    m._publish_safe = lambda *a, **k: None
    m.repository = NS(save_position=lambda p: True,
                      save_fund_info=lambda f: True)
    m._save_account_safe = lambda a: True
    return m


def _account():
    return NS(account_id='a', account_name='old', status='active',
              balance=1000., available_balance=500., frozen_balance=500.,
              market_value=0., total_assets=1000., profit_loss=0.,
              profit_loss_ratio=0., metadata={}, user_id='u',
              create_time=datetime(2026, 1, 1), trading_day='',
              margin_ratio=0., maintenance_margin=0.)


@pytest.mark.parametrize('field', [
    'balance', 'available_balance', 'frozen_balance', 'market_value',
    'total_assets', 'profit_loss', 'profit_loss_ratio'])
def test_update_account_money_diff_rejected(field):
    m = _mgr()
    cur = _account()
    m._accounts = {'a': copy.deepcopy(cur)}
    inc = copy.deepcopy(cur)
    setattr(inc, field, getattr(inc, field) + 100.)
    inc.account_name = 'new'
    assert m.update_account(inc) is False
    assert m._accounts['a'].account_name == 'old'


def test_update_account_same_money_rename_ok():
    m = _mgr()
    cur = _account()
    m._accounts = {'a': copy.deepcopy(cur)}
    inc = copy.deepcopy(cur)
    inc.account_name = 'new'
    assert m.update_account(inc) is True
    assert m._accounts['a'].account_name == 'new'
    assert m._accounts['a'].frozen_balance == 500.


def _position():
    return NS(position_id='p1', account_id='a', stock_code='600000',
              side='long', asset_type='stock_a',
              update_time=datetime(2026, 1, 2), quantity=100)


@pytest.mark.parametrize('mut,ok', [
    (dict(stock_code='000001'), False),
    (dict(stock_code='600000.SH'), True),
    (dict(stock_code='SH600000'), True),
    (dict(stock_code='600000.SZ'), False),
    (dict(side='short'), False),
    (dict(asset_type='futures'), False),
    (dict(update_time=datetime(2026, 1, 1)), False),
    (dict(update_time='2026-01-03'), False),
    (dict(quantity=90), True),
])
def test_update_position_identity_and_stale(mut, ok):
    m = _mgr()
    m._accounts = {'a': NS(account_id='a', status='active')}
    pos = _position()
    m._positions = {'p1': copy.deepcopy(pos)}
    inc = copy.deepcopy(pos)
    for k, v in mut.items():
        setattr(inc, k, v)
    assert m.update_position(inc) is ok
    if not ok:
        assert m._positions['p1'].stock_code == '600000'
        assert m._positions['p1'].quantity == 100


def _fund():
    return NS(account_id='a', total_balance=1000.,
              available_balance=1000., frozen_balance=0.,
              market_value=0., total_assets=1000., profit_loss=0.,
              profit_loss_ratio=0., margin_used=0., margin_available=0.,
              maintenance_margin=0., update_time=datetime(2026, 1, 2),
              metadata={})


@pytest.mark.parametrize('mut,ok', [
    (dict(total_balance=2000.), False),          # 等时异内容
    (dict(), True),                               # 等时同内容幂等
    (dict(update_time='2026-01-03', total_balance=3000.), False),
    (dict(update_time=None, total_balance=4000.), False),
    (dict(update_time=datetime(2026, 1, 1), total_balance=500.), False),
    (dict(update_time=datetime(2026, 1, 3), total_balance=5000.), True),
])
def test_update_fund_info_equal_time_and_timestamp(mut, ok):
    m = _mgr()
    m._accounts = {'a': NS(account_id='a', status='active')}
    fund = _fund()
    m._fund_infos = {'a': copy.deepcopy(fund)}
    inc = copy.deepcopy(fund)
    for k, v in mut.items():
        setattr(inc, k, v)
    assert m.update_fund_info(inc) is ok
    if not ok:
        assert m._fund_infos['a'].total_balance == 1000.


def test_update_fund_info_force_restore_still_works():
    m = _mgr()
    m._accounts = {'a': NS(account_id='a', status='active')}
    fund = _fund()
    m._fund_infos = {'a': copy.deepcopy(fund)}
    inc = copy.deepcopy(fund)
    inc.total_balance = 2000.
    assert m.update_fund_info(inc, _force_restore=True) is True
    assert m._fund_infos['a'].total_balance == 2000.
    assert m.last_fund_restore_audit


# ---------- 5/6 trading_engine ----------
def _engine():
    from core.trading_engine import TradingEngine
    e = TradingEngine(MagicMock(), MagicMock())
    e.cash_balance = 1000000.
    return e


def _sig(sym, typ=None, vol=100, price=10., md=None):
    from core.trading_engine import TradingSignal
    from analysis.pattern_base import SignalType
    return TradingSignal(
        symbol=sym, signal_type=typ or SignalType.BUY,
        timestamp=datetime.now(), price=price, volume=vol,
        confidence=0.5, metadata=md or {})


@pytest.mark.parametrize('md,ok', [
    ({'account_id': 'A', 'owner_id': 'B'}, False),
    ({'account_id': 'A', 'user_id': 'B'}, False),
    ({'account_id': ''}, False),
    ({'account_id': 'A', 'user_id': '  '}, False),
    ({'account_id': None}, False),
    ({'account_id': 'A', 'owner_id': 'A', 'user_id': 'A'}, True),
    ({'owner_id': 'A'}, True),
    ({}, True),
])
def test_engine_account_aliases_cross_checked(md, ok):
    e = _engine()
    assert e.execute_signal(_sig('600000', md=md)) is ok
    assert bool(e.positions) is ok


def test_engine_alias_positions_merge_sell_close_update():
    from analysis.pattern_base import SignalType
    e = _engine()
    assert e.execute_signal(_sig('600000'))
    assert e.execute_signal(_sig('600000.SH'))
    assert len(e.positions) == 1
    assert list(e.positions.values())[0].quantity == 200
    assert e.get_position('SH600000').quantity == 200
    assert e.update_positions({'600000': 11.}) is True
    assert list(e.positions.values())[0].current_price == 11.
    assert e.execute_signal(_sig('SH600000', SignalType.SELL))
    assert list(e.positions.values())[0].quantity == 100
    assert e.execute_signal(
        _sig('600000.SH', SignalType.CLOSE_LONG, vol=100))
    assert list(e.positions.values())[0].quantity == 0


def test_engine_wrong_market_not_merged():
    from analysis.pattern_base import SignalType
    e = _engine()
    assert e.execute_signal(_sig('000001'))
    assert e.execute_signal(_sig('000001.SH', SignalType.SELL)) is False
    assert list(e.positions.values())[0].quantity == 100


def test_engine_single_position_limit_aggregates_aliases():
    e = _engine()
    e.max_single_positions = {k: 1500. for k in e.max_single_positions}
    e.max_single_position = 1500.
    assert e.execute_signal(_sig('600000'))
    assert e.execute_signal(_sig('600000.SH')) is False
    assert list(e.positions.values())[0].quantity == 100


def test_engine_update_positions_alias_price_conflict():
    e = _engine()
    assert e.execute_signal(_sig('600000'))
    assert e.update_positions({'600000': 11., '600000.SH': 12.}) is False
    assert list(e.positions.values())[0].current_price == 10.


# ---------- 7 risk rule CAS ----------
def test_risk_rule_stale_copy_cannot_resurrect(tmp_path):
    from core.risk_rule_manager import RiskRuleManager, RiskRule
    rm = RiskRuleManager(str(tmp_path / 'r.sqlite'))
    rule = RiskRule(name='r1', enabled=True)
    assert rm.add_rule(rule) is True
    assert rule.version == 1
    stale = rm.get_rule(rule.id)
    cur = rm.get_rule(rule.id)
    cur.enabled = False
    assert rm.update_rule(cur) is True
    assert rm.get_rule(rule.id).enabled is False
    stale.threshold_value = 90.
    assert rm.update_rule(stale) is False
    after = rm.get_rule(rule.id)
    assert after.enabled is False and after.threshold_value == 80.
    # 新鲜副本可连续更新
    fresh = rm.get_rule(rule.id)
    fresh.threshold_value = 70.
    assert rm.update_rule(fresh) is True
    fresh.threshold_value = 60.
    assert rm.update_rule(fresh) is True
    assert rm.get_rule(rule.id).threshold_value == 60.


def test_risk_rule_legacy_copy_enabled_change_rejected(tmp_path):
    from core.risk_rule_manager import RiskRuleManager, RiskRule
    rm = RiskRuleManager(str(tmp_path / 'r.sqlite'))
    rule = RiskRule(name='r1', enabled=True)
    assert rm.add_rule(rule)
    # GUI 对话框重构式旧构造:无 version/updated_at
    legacy = RiskRule(id=rule.id, name='r1', enabled=False)
    assert rm.update_rule(legacy) is False
    assert rm.get_rule(rule.id).enabled is True
    # enabled 不变的其他字段更新放行
    legacy2 = RiskRule(id=rule.id, name='r1', enabled=True,
                       threshold_value=70.)
    assert rm.update_rule(legacy2) is True
    # 专用启停 + CAS
    ver = rm.get_rule(rule.id).version
    assert rm.set_rule_enabled(rule.id, False,
                               expected_version=ver + 9) is False
    assert rm.set_rule_enabled(rule.id, False,
                               expected_version=ver) is True
    assert rm.get_rule(rule.id).enabled is False
    assert rm.set_rule_enabled(rule.id, 'garbage') is False


def test_risk_rule_old_db_without_version_column(tmp_path):
    import sqlite3
    from core.risk_rule_manager import RiskRuleManager
    db_path = str(tmp_path / 'old.sqlite')
    conn = sqlite3.connect(db_path)
    conn.execute(
        'CREATE TABLE risk_rules (id INTEGER PRIMARY KEY, '
        'name TEXT UNIQUE, rule_type TEXT, priority TEXT, '
        'enabled BOOLEAN, description TEXT, metric_name TEXT, '
        'operator TEXT, threshold_value REAL, threshold_unit TEXT, '
        'duration INTEGER, check_interval INTEGER, '
        'silence_period INTEGER, max_alerts INTEGER, '
        'email_notification BOOLEAN, sms_notification BOOLEAN, '
        'desktop_notification BOOLEAN, sound_notification BOOLEAN, '
        'webhook_notification BOOLEAN, dingtalk_notification BOOLEAN, '
        'message_template TEXT, email_recipients TEXT, '
        'sms_recipients TEXT, webhook_url TEXT, '
        'dingtalk_webhook_url TEXT, created_at TEXT, updated_at TEXT, '
        'last_triggered TEXT, trigger_count INTEGER)')
    conn.execute(
        "INSERT INTO risk_rules (id, name, rule_type, priority, enabled, "
        "description, metric_name, operator, threshold_value, "
        "threshold_unit, duration, check_interval, silence_period, "
        "max_alerts, email_notification, sms_notification, "
        "desktop_notification, sound_notification, "
        "webhook_notification, dingtalk_notification, "
        "message_template, email_recipients, sms_recipients, "
        "webhook_url, dingtalk_webhook_url, created_at, updated_at, "
        "last_triggered, trigger_count) VALUES (1, 'old', 'VaR风险', "
        "'中', 1, '', 'VaR(95%)', '>', 80, '%', 60, 60, 300, 10, "
        "0, 0, 1, 1, 0, 0, '', '', '', '', '', '', '', '', 0)")
    conn.commit()
    conn.close()
    rm = RiskRuleManager(db_path)
    got = rm.get_rule(1)
    assert got is not None and got.name == 'old' and got.version >= 1
    got.threshold_value = 70.
    assert rm.update_rule(got) is True
    assert rm.get_rule(1).threshold_value == 70.


# ---------- 9 money manager ----------
@pytest.mark.parametrize('pos,unknown', [
    ({'quantity': 100, 'amount': 999, 'current_price': 10.,
      'price': 10.}, True),
    ({'quantity': 100, 'amount': 100, 'current_price': 10.,
      'price': 99.}, True),
    ({'quantity': 100, 'amount': 100, 'current_price': 10.,
      'price': 10.}, False),
    ({'amount': 100, 'price': 10.}, False),
    ({'quantity': None, 'amount': 100, 'current_price': None,
      'price': 10.}, False),
])
def test_money_manager_alias_conflict(pos, unknown):
    from core.money_manager import EnhancedMoneyManager
    mm = EnhancedMoneyManager()
    mm.update_portfolio_state(
        equity=100000., positions={'600000': pos}, account_id='a')
    assert mm._state_unknown is unknown
    if unknown:
        assert mm.positions == {}
    else:
        assert mm.positions == {'600000': 1000.}


# ---------- 10 selection + scenarios ----------
def test_selection_alias_dedup():
    from core.selection_strategies.selection_strategy_base import (
        SelectionStrategyBase)

    class S(SelectionStrategyBase):
        def calculate_score(self, fd):
            return 80.

        def select_assets(self, lst, criteria):
            raise NotImplementedError

        def get_description(self):
            return 't'

        def validate_criteria(self, criteria):
            return True
    strat = object.__new__(S)
    scores = strat.calculate_scores([
        NS(symbol='600000'), NS(symbol='600000.SH'),
        NS(symbol='000001'), NS(symbol='000001.SH'),
        NS(symbol='AAPL'), NS(symbol='aapl')])
    assert scores == {'600000': 80., '000001': 80.,
                      '000001.SH': 80., 'AAPL': 80.}
    assert strat.last_failed_scores == ['600000.SH', 'aapl']


def test_risk_scenarios_stale_marked(tmp_path):
    from core.risk_monitoring.enhanced_risk_monitor import (
        EnhancedRiskMonitor)
    from core.database.unified_sqlite_access import UnifiedSQLiteAccess
    mon = EnhancedRiskMonitor(
        {'db_path': str(tmp_path / 'y.sqlite')})
    db = UnifiedSQLiteAccess.get_instance(str(mon.db_path))
    with db.get_connection() as conn:
        for name, ts, score in [
                ('old', (datetime.now() - timedelta(days=30)).isoformat(), 9),
                ('new', datetime.now().isoformat(), 8),
                ('badts', 'garbage', 7),
                ('future', (datetime.now() + timedelta(days=1)).isoformat(), 6)]:
            conn.execute(
                'INSERT INTO risk_scenarios (name, description, '
                'probability, impact, risk_score, affected_metrics, '
                'mitigation_strategies, timestamp) '
                "VALUES (?, 'd', 0.1, 1, ?, 'm', 'x', ?)",
                (name, score, ts))
        conn.commit()
    by_name = {s['name']: s for s in mon.get_risk_scenarios()}
    assert by_name['old']['stale'] is True
    assert by_name['old']['fresh'] is False
    assert by_name['old']['age_seconds'] > 5 * 86400
    assert by_name['new']['stale'] is False
    assert by_name['new']['fresh'] is True
    assert by_name['badts']['stale'] is True
    assert by_name['badts']['age_seconds'] is None
    assert by_name['future']['stale'] is True
    assert os.path.exists(str(tmp_path / 'y.sqlite'))
