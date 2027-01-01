"""批次7 G1: 平仓豁免/紧急平仓/单日PnL/集中度/止损方向/RiskManager。"""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from core.trading.order_models import OrderType


def _executor(positions=None, total_assets=100000.0, cash=0.0, mode='paper'):
    from core.trading.order_executor import OrderExecutor
    with patch.object(OrderExecutor, '__init__', return_value=None):
        ex = OrderExecutor()
    ex._halted = False
    ex._halt_until = None
    ex._risk_control_enabled = True
    ex._trading_mode = mode
    ex.event_bus = MagicMock()
    account = SimpleNamespace(account_id='acc1', available_balance=cash,
                              total_assets=total_assets, position_limit=None)
    mgr = MagicMock()
    mgr.get_account = MagicMock(return_value=account)
    mgr.get_account_positions = MagicMock(return_value=positions or [])
    mgr.get_all_accounts = MagicMock(return_value=[account])
    ex.service_container = MagicMock()
    ex.service_container.try_resolve = MagicMock(return_value=mgr)
    ex.service_container.resolve = MagicMock(return_value=mgr)
    ex._acct_mgr = mgr
    ex._account = account
    ex.repository = MagicMock()
    ex.repository.get_active_orders = MagicMock(return_value=[])
    ex.repository.save_order = MagicMock(return_value=True)
    return ex


def _pos(code='600000', qty=1000, avail=1000, side='long', price=9.0):
    return SimpleNamespace(stock_code=code, quantity=qty, available_quantity=avail,
                           side=SimpleNamespace(value=side), current_price=price,
                           open_price=10.0, cost_price=10.0, market_value=qty * price,
                           asset_type=None)


def _order(otype=OrderType.SELL, qty=1000, price=9.0, code='600000', meta=None):
    return SimpleNamespace(order_id='O1', account_id='acc1', stock_code=code,
                           order_type=otype, order_price=price,
                           order_quantity=qty, metadata=meta or {},
                           create_time=datetime.now())


def test_closing_exempt_under_halt_no_cash():
    """熔断+零现金+止损触发价, 平仓仍放行 (旧四重拦截全拦)。"""
    ex = _executor(positions=[_pos()], cash=0.0)
    ex.halt_trading(reason='test')
    r = ex._pre_trade_risk_check(_order())
    assert r['passed'] is True and r.get('closing_exempt') is True


def test_closing_oversell_and_t_plus_1_rejected():
    ex = _executor(positions=[_pos(qty=1000, avail=400)])  # 600股今日买入
    r = ex._pre_trade_risk_check(_order(qty=1000))
    assert r['passed'] is False
    assert r['error_code'] == 'CLOSING_QTY_EXCEEDS_AVAILABLE'
    assert ex._pre_trade_risk_check(_order(qty=400))['passed'] is True


def test_closing_limit_down_rejected_honestly():
    ex = _executor(positions=[_pos()])
    r = ex._pre_trade_risk_check(_order(price=9.0, meta={'prev_close': 10.0}))
    assert r['passed'] is False and r['error_code'] == 'LIMIT_DOWN'


def test_opening_blocked_under_halt_and_oversell_is_opening():
    ex = _executor(positions=[_pos(avail=100)])
    ex.halt_trading(reason='test')
    assert ex._pre_trade_risk_check(
        _order(OrderType.BUY, qty=100))['error_code'] == 'RISK_HALTED'
    # 超卖不是平仓, 熔断拦截
    assert ex._pre_trade_risk_check(
        _order(OrderType.SELL, qty=1000))['passed'] is False


def test_halt_expiry_and_manual_resume():
    ex = _executor()
    ex.halt_trading(reason='t', duration_minutes=30)
    assert ex.is_halted() is True
    ex._halt_until = datetime.now() - timedelta(minutes=1)
    assert ex.is_halted() is False  # 到期自动恢复
    ex.halt_trading(reason='t2')
    assert ex.is_halted() is True
    ex.resume_trading()
    assert ex.is_halted() is False


def test_emergency_liquidate_generates_closing_orders():
    ex = _executor(positions=[_pos(), _pos('000001', qty=500, avail=0),
                              _pos('000002', qty=300, avail=300, price=0)])
    submitted = []
    ex.submit_order = lambda o: submitted.append(o) or SimpleNamespace(
        status=SimpleNamespace(value='success'))
    ex.halt_trading(reason='emerg')
    result = ex.emergency_liquidate(reason='emerg')
    assert result['submitted'] == 1
    assert len(result['skipped']) == 2  # T+1可用0 + 现价缺失不编造
    assert submitted[0].order_type == OrderType.SELL
    assert submitted[0].order_quantity == 1000


def test_daily_pnl_cost_carryover_not_full_amount():
    """当日买入不记-全额; 卖出只记价差。"""
    from core.trading.order_validator import OrderValidator
    today = datetime.now().replace(hour=10)
    yesterday = today - timedelta(days=1)
    orders = [
        SimpleNamespace(order_type=OrderType.BUY, stock_code='600000',
                        filled_quantity=1000, filled_price=10.0, commission=3.0,
                        create_time=yesterday),
        SimpleNamespace(order_type=OrderType.BUY, stock_code='000001',
                        filled_quantity=1000, filled_price=20.0, commission=6.0,
                        create_time=today),  # 今日买入2万, 旧口径记-20006亏损
        SimpleNamespace(order_type=OrderType.SELL, stock_code='600000',
                        filled_quantity=1000, filled_price=9.0, commission=3.0,
                        create_time=today),
    ]
    pnl, unknown = OrderValidator._realized_pnl_today(
        orders, today.replace(hour=0))
    assert unknown is False
    assert pnl == pytest.approx(-1000 - 3 - 3)  # 价差-1000 -买费结转-卖费
    # 历史缺失卖出标 unknown
    pnl2, unknown2 = OrderValidator._realized_pnl_today(orders[2:], today.replace(hour=0))
    assert unknown2 is True


def _validator(account=None, orders=None, live=False):
    from core.trading.order_validator import OrderValidator
    v = OrderValidator.__new__(OrderValidator)
    v._config = {'max_daily_loss_ratio': None, 'max_position_ratio': None,
                 'live_mode': live,
                 'trading_mode': 'live' if live else 'paper'}
    v.event_bus = MagicMock()
    mgr = MagicMock()
    mgr.get_account = MagicMock(return_value=account)
    mgr.get_account_positions = MagicMock(return_value=[])
    repo = MagicMock()
    repo.query_orders = MagicMock(return_value=orders or [])
    v.service_container = MagicMock()
    v.service_container.try_resolve = MagicMock(
        side_effect=lambda cls: repo if 'OrderRepository' in str(cls)
        else None if 'OrderExecutor' in str(cls) else mgr)
    v.service_container.get_service = MagicMock(return_value=mgr)
    return v


def _request(otype=OrderType.BUY, qty=100, price=10.0, account_id='acc1'):
    return SimpleNamespace(order_type=otype, stock_code='600000',
                           order_quantity=qty, order_price=price,
                           account_id=account_id, metadata={})


def test_daily_loss_live_fail_closed_paper_warns():
    v_live = _validator(account=None, live=True)
    r = v_live._validate_daily_loss_limit(_request())
    assert r.passed is False and r.error_code == 'ACCOUNT_NOT_FOUND'
    v_paper = _validator(account=None, live=False)
    r2 = v_paper._validate_daily_loss_limit(_request())
    assert r2.passed is True and 'warning' in r2.details  # 明示未核验


def test_daily_loss_equity_change_and_closing_exempt():
    from core.quant_rules import market_now
    account = SimpleNamespace(
        total_assets=90000.0, balance=90000.0, market_value=0.0,
        metadata={'day_start_equity': 100000.0,
                  'day_start_date': market_now().strftime('%Y-%m-%d')})
    v = _validator(account=account, live=True)
    r = v._validate_daily_loss_limit(_request())
    assert r.passed is False and r.error_code == 'DAILY_LOSS_LIMIT_EXCEEDED'
    assert r.details['pnl_source'] == 'equity_change'
    # 平仓豁免: 有可用持仓的卖出不拦
    v._account_manager().get_account_positions = MagicMock(
        return_value=[_pos(avail=1000)])
    assert v._validate_daily_loss_limit(
        _request(OrderType.SELL, qty=1000)).passed is True


def test_concentration_first_trade_total_assets_denominator():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    mon = EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    mon.config = {}
    mon.update_portfolio_positions([], total_assets=100000.0, cash=100000.0,
                                   account_id='acc1')  # 全现金首笔,带身份/新鲜戳
    big = {'stock_code': '600000', 'order_price': 10.0, 'order_quantity': 5000,
           'order_type': 'buy', 'account_id': 'acc1'}  # 5万/10万=50% > 30%
    assert mon.check_order_risk(big)['passed'] is False
    ok = dict(big, order_quantity=2000)  # 20% 放行
    assert mon.check_order_risk(ok)['passed'] is True
    # 卖出豁免集中度
    sell = dict(big, order_type='sell')
    assert mon.check_order_risk(sell)['passed'] is True
    # 开空同受限
    short = dict(big, order_type='short')
    assert mon.check_order_risk(short)['passed'] is False


def test_stop_direction_by_position_not_trend():
    from core.stop_loss import AdaptiveStopLoss
    closes = [20 - i * 0.1 for i in range(60)]  # 下跌趋势
    df = pd.DataFrame({'open': closes, 'high': [c + 0.2 for c in closes],
                       'low': [c - 0.2 for c in closes], 'close': closes,
                       'volume': [1000] * 60})
    sl = AdaptiveStopLoss()
    price = closes[-1]
    long_stop = sl.calculate_stop_price(df, price, {'position': 1000,
                                                    'entry_price': price})
    short_stop = sl.calculate_stop_price(df, price, {'position': -1000,
                                                     'entry_price': price})
    assert 0 < long_stop < price   # 多头止损在下方, 不被下跌趋势翻转
    assert short_stop > price      # 空头止损在上方


def test_risk_manager_total_includes_order_and_short_limited():
    from core.risk_manager import RiskManager
    rm = RiskManager()
    rm.initialized = True
    rm.current_equity = 100000.0
    rm.current_positions = {'000001': {'amount': 25000.0, 'avg_cost': 10.0}}
    # 存量25% + 本单1万 = 35% > 总仓30% (旧版只看存量放行)
    assert rm.check_trade(1, 10.0, 100000.0, stock_code='600000',
                          amount=10000.0) is False
    # 开空超单股10%限额拒绝 (旧版无限额)
    rm.current_positions = {}
    assert rm.check_trade(-1, 10.0, 100000.0, stock_code='600000',
                          amount=50000.0) is False
    assert rm.check_trade(-1, 10.0, 100000.0, stock_code='600000',
                          amount=5000.0) is True
    # 平仓永不拦
    rm.current_positions = {'600000': {'amount': 90000.0, 'avg_cost': 20.0}}
    assert rm.check_trade(-1, 5.0, 50000.0, stock_code='600000',
                          is_closing=True) is True
