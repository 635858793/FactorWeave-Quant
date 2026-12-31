# 迭代84回归: 历史毒化/选源假健康/NaN穿透/禁用复活/无样本满分/终态
import asyncio
import logging
import math
from datetime import datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest


def test_sector_historical_snapshot_refused():
    from core.services.sector_data_service import SectorDataService
    svc = SectorDataService.__new__(SectorDataService)
    r = svc._import_via_direct_source('akshare', '2020-01-01', '2020-01-02')
    assert r['success'] is False and r.get('status') == 'degraded'


def test_crypto_selection_no_default_revival():
    from plugins.data_sources.crypto.crypto_universal_plugin import CryptoUniversalPlugin
    p = CryptoUniversalPlugin.__new__(CryptoUniversalPlugin)
    p.logger = logging.getLogger('t')
    p.config = {'routing_strategy': 'priority', 'exchanges': {
        'binance': {'enabled': False, 'priority': 1},
        'okx': {'enabled': True, 'priority': 2}}}
    p._exchange_health = {}
    p._current_exchange_index = 0
    assert p._select_exchange(preferred_exchange='binance') is None
    assert p._select_exchange(preferred_exchange='unknown') is None
    assert p._select_exchange() == 'okx'  # 未探活启用源 bootstrap
    p._exchange_health = {'okx': {'available': False, 'health_score': 0,
                                  'last_check': datetime.now()}}
    assert p._select_exchange() is None  # 不默认 binance


def test_advanced_risk_cross_section_unassessed():
    from core.services.advanced_risk_control_service import AdvancedRiskControlService
    svc = AdvancedRiskControlService.__new__(AdvancedRiskControlService)
    m = asyncio.run(svc._calculate_advanced_risk_metrics(
        {'prices': [10.0, 20.0], 'prices_basis': 'cross_section'}, {}))
    assert m.assessed is False


def test_data_calculations_unknown_not_zero():
    from core.utils.data_calculations import (
        calculate_change_pct, calculate_amplitude, calculate_turnover_rate)
    assert calculate_change_pct(10.0, 0.0) is None
    assert calculate_change_pct(float('nan'), 10.0) is None
    assert calculate_amplitude(11.0, 9.0, 0.0) is None
    assert calculate_turnover_rate(100, 0) is None
    s = calculate_change_pct(pd.Series([10.0, float('nan')]),
                             pd.Series([10.0, 10.0]))
    assert s.iloc[0] == 0.0 and math.isnan(s.iloc[1])


def test_money_manager_nan_fail_closed():
    from core.money_manager import EnhancedMoneyManager
    m = EnhancedMoneyManager({'max_position': float('nan')})
    assert m.calculate_position_size(None, 10.0, 9.0, 100000.0) == 0
    m2 = EnhancedMoneyManager()
    m2.update_portfolio_state(equity=float('inf'),
                              positions={'a': {'market_value': float('nan')}},
                              risk_budget_used=float('nan'))
    assert m2._calculate_position_scale() == 0.0


def test_quant_rules_nan_direction_and_sellable():
    from core.quant_rules import position_direction, tradeability
    assert position_direction(float('nan')) == 1  # 未知默认多头不判空
    assert position_direction(-100) == -1
    t = tradeability(10.0, 9.5, '600519', sellable_qty=float('nan'))
    assert t.can_sell is False


def test_account_partial_fund_dict_refused():
    from core.trading.account_manager import AccountManager
    mgr = AccountManager.__new__(AccountManager)
    mgr.last_sync_error = None
    acct = SimpleNamespace(account_id='a1')
    assert mgr._normalize_broker_fund(acct, {'cash': 100.0}) is None
    ok = mgr._normalize_broker_fund(
        acct, {'available_balance': 100.0, 'total_assets': 150.0,
               'market_value': 50.0})
    assert ok is not None and ok.available_balance == 100.0
    assert mgr._normalize_broker_fund(
        acct, {'available_balance': -1.0, 'total_assets': 10.0}) is None
    assert mgr._normalize_broker_fund(
        acct, {'account_id': 'other', 'available_balance': 1.0,
               'total_assets': 2.0}) is None
    # 持仓成本缺失拒绝编造 0 / 可用量越界拒绝
    assert mgr._normalize_broker_position(
        acct, {'symbol': '600519', 'quantity': 100,
               'available_quantity': 100}) is None
    assert mgr._normalize_broker_position(
        acct, {'symbol': '600519', 'quantity': 100,
               'available_quantity': 200, 'avg_price': 10.0}) is None


def test_risk_manager_nan_config_and_dispose_terminal(monkeypatch):
    from core import risk_manager as rm
    mgr = rm.RiskManager()
    monkeypatch.setattr(rm.config_manager, 'get',
                        lambda k, d=None: {'max_position_size': float('nan')})
    assert mgr.initialize() is False
    mgr2 = rm.RiskManager()
    monkeypatch.setattr(rm.config_manager, 'get', lambda k, d=None: {})
    assert mgr2.initialize() is True
    assert mgr2.dispose() is True
    assert mgr2.initialize() is False  # 终态不复活
    assert mgr2.check_trade(1, 10.0, 100000.0, amount=1000.0) is False
    assert mgr2.check_trade(-1, 10.0, 100000.0, is_closing=True) is True


def test_risk_control_nan_trigger_and_entry():
    from core.risk_control import RiskControlStrategy
    rc = RiskControlStrategy()
    trig, _ = rc.check_stop_loss_trigger('600519', float('nan'), 10.0, 9.0)
    assert trig is True
    with pytest.raises(ValueError):
        rc.calculate_stop_loss('600519', float('nan'), 100, {})
    # bool 波动率不穿透为数值
    lvl = rc.calculate_stop_loss('600519', 10.0, 100,
                                 {'market_risk': {'volatility': True, 'beta': 1.0}})
    assert lvl == pytest.approx(9.5)


def test_order_efficiency_no_sample_unassessed():
    from core.trading.order_analyzer import OrderAnalyzer
    a = OrderAnalyzer.__new__(OrderAnalyzer)
    eff = a._empty_efficiency_analysis('day')
    assert eff.assessed is False and eff.efficiency_score is None
    slip = a._empty_slippage_analysis('day')
    assert slip.assessed is False and slip.sample_count == 0


def test_execution_boundary_intent_validation():
    from core.execution_boundary import OrderIntent, receipt_for_result
    with pytest.raises(ValueError):
        OrderIntent(symbol='600519', side='buy', quantity=float('inf'))
    with pytest.raises(ValueError):
        OrderIntent(symbol='600519', side='buy', quantity=True)
    with pytest.raises(ValueError):
        OrderIntent(symbol='600519', side='buy', quantity=100, price=float('nan'))
    order = SimpleNamespace(stock_code='600519', order_type=SimpleNamespace(value='buy'),
                            order_quantity=0, order_price=10.0, strategy_id='s',
                            client_order_id=None, metadata={})
    with pytest.raises(ValueError):
        receipt_for_result(order, SimpleNamespace(status=SimpleNamespace(value='success'),
                                                  exchange_order_id='X1', message=''))


def test_base_strategy_int_param_and_terminal_start():
    from core.strategy.base_strategy import BaseStrategy, StrategyStatus
    class S(BaseStrategy):
        def _init_default_parameters(self):
            self.add_parameter('n', 5, int)
        def generate_signals(self, data):
            return []
    s = S('t')
    assert s.set_parameter('n', 1.9) is False
    assert s.get_parameter('n') == 5
    assert s.set_parameter('n', 7) is True
    s.status = StrategyStatus.STOPPED
    assert s._start_with_event() is False
    assert s.status == StrategyStatus.STOPPED


def test_strategy_engine_empty_metrics_unassessed_and_shutdown():
    from core.strategy.strategy_engine import StrategyEngine
    eng = StrategyEngine.__new__(StrategyEngine)
    import logging as _l
    eng.logger = _l.getLogger('t')
    m = eng._calculate_performance_metrics([])
    assert m['assessed'] is False and m['win_rate'] is None
    assert m['annual_return'] is None
    eng._shutdown = True
    signals, info = eng.execute_strategy('x', pd.DataFrame({'close': [1.0]}))
    assert signals == [] and info['success'] is False


def test_market_service_stale_quote_and_old_overwrite():
    import threading
    from decimal import Decimal
    from core.services.market_service import MarketService, MarketQuote, MarketMetrics
    svc = MarketService.__new__(MarketService)
    svc._quotes = {}
    svc._quote_lock = threading.RLock()
    svc._market_metrics = MarketMetrics()
    svc.last_quote_stale = None
    now = datetime.now()
    def _q(price, ts):
        d = Decimal(str(price))
        return MarketQuote(symbol='600519', name='x', current_price=d,
                           open_price=d, high_price=d, low_price=d,
                           prev_close=d, volume=1, amount=d, change=Decimal(0),
                           change_percent=0.0, timestamp=ts)
    assert svc.update_quote(_q(10.0, now)) is True
    q = svc.get_quote('600519')
    assert q is not None and float(q.current_price) == 10.0
    q.current_price = Decimal('999')
    assert float(svc.get_quote('600519').current_price) == 10.0
    assert svc.update_quote(_q(5.0, now - timedelta(seconds=30))) is False
    assert float(svc.get_quote('600519').current_price) == 10.0
    svc._quotes['600519'] = _q(10.0, now - timedelta(seconds=3600))
    assert svc.get_quote('600519') is None


def test_repository_market_filter_derives_from_code():
    from core.data.repository import StockRepository
    repo = StockRepository.__new__(StockRepository)
    repo.last_stock_list_error = None
    df = pd.DataFrame({'code': ['600519', '000001', '920799']})
    out = repo._apply_market_filter(df, 'SH')
    assert list(out['code']) == ['600519']
    out2 = repo._apply_market_filter(pd.DataFrame({'name': ['a']}), 'SH')
    assert len(out2) == 0
    assert repo.last_stock_list_error.startswith('market_filter_unapplied')
