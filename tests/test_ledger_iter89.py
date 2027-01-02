# 迭代89回归: 缓存年龄/enabled严格/模板年龄/反序列化/选股/复权持仓链
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest


def test_cache_freshness_future_nan_ttl0():
    from core.cache_freshness import is_fresh_age, is_fresh_dt, is_fresh_ts
    now = time.time()
    assert is_fresh_ts(now - 10, 300, now=now) is True
    assert is_fresh_ts(now + 3600, 300, now=now) is False
    assert is_fresh_ts(now - 10, 0, now=now) is False
    assert is_fresh_ts(float('nan'), 300, now=now) is False
    assert is_fresh_ts(now - 10, float('inf'), now=now) is False
    assert is_fresh_age(-3600, None) is False
    assert is_fresh_age(10, None) is True
    assert is_fresh_dt(datetime.now() + timedelta(hours=1), 300) is False


def test_strict_bool_false_string_not_revived():
    from core.bool_parsing import strict_bool, is_valid_bool_value
    assert strict_bool('false') is False
    assert strict_bool('0') is False
    assert strict_bool(None) is False
    assert strict_bool('yes') is False
    assert strict_bool('true') is True
    assert strict_bool(1) is True
    assert is_valid_bool_value('false') is True
    assert is_valid_bool_value('yes') is False
    assert is_valid_bool_value(None) is False


def _template_service(template):
    from core.services.strategy_service import StrategyService
    svc = StrategyService.__new__(StrategyService)
    svc._plugin_factories = {template.plugin_type: object()}
    svc.get_template = lambda template_id, owner_id=None: template
    return svc


def test_template_apply_disabled_and_future_rejected():
    from core.services.strategy_service import StrategyTemplate
    tpl = StrategyTemplate(template_id='t1', name='n', description='d',
                           plugin_type='p', default_parameters={'x': 1})
    cfg = _template_service(tpl).apply_template('t1')
    assert cfg is not None and cfg.enabled is False
    assert cfg.metadata['template_id'] == 't1'
    future = StrategyTemplate(template_id='t2', name='n', description='d',
                              plugin_type='p', default_parameters={'x': 1},
                              created_at=datetime.now() + timedelta(days=1),
                              updated_at=datetime.now() + timedelta(days=1))
    assert _template_service(future).apply_template('t2') is None
    bad = StrategyTemplate(template_id='t3', name='n', description='d',
                           plugin_type='p', default_parameters={'x': float('inf')})
    assert _template_service(bad).apply_template('t3') is None


def _order_dict(**over):
    d = dict(order_id='o1', strategy_id='s1', asset_type='stock_a',
             stock_code='600519', order_type='buy', order_category='limit',
             order_price=10.0, order_quantity=100, order_status='pending',
             create_time=datetime.now().isoformat(),
             update_time=datetime.now().isoformat(),
             filled_quantity=0, account_id='a1', tags=[], metadata='{}')
    d.update(over)
    return d


def test_order_from_dict_poisoning_rejected():
    from core.trading.order_models import Order
    assert Order.from_dict(_order_dict()).order_id == 'o1'
    with pytest.raises((ValueError, KeyError)):
        Order.from_dict(_order_dict(order_price=float('nan')))
    with pytest.raises(ValueError):
        Order.from_dict(_order_dict(filled_quantity=101))
    with pytest.raises(ValueError):
        Order.from_dict(_order_dict(tags='not-a-list'))
    with pytest.raises(ValueError):
        Order.from_dict(_order_dict(account_id=''))
    with pytest.raises(ValueError):
        Order.from_dict(_order_dict(
            create_time=(datetime.now() + timedelta(days=1)).isoformat()))


def test_fund_from_dict_poisoning_rejected():
    from core.trading.account_models import FundInfo
    base = dict(account_id='a1', total_balance=100.0, available_balance=90.0,
                frozen_balance=10.0, market_value=0.0, total_assets=100.0,
                profit_loss=0.0, profit_loss_ratio=0.0, margin_used=0.0,
                margin_available=0.0, maintenance_margin=0.0,
                update_time=datetime.now().isoformat(), metadata={})
    assert FundInfo.from_dict(base).account_id == 'a1'
    with pytest.raises(ValueError):
        FundInfo.from_dict({**base, 'total_balance': float('nan')})
    with pytest.raises(ValueError):
        FundInfo.from_dict({**base, 'metadata': 'not-json{'})
    with pytest.raises(ValueError):
        FundInfo.from_dict({**base, 'account_id': ''})


def test_selection_weights_nan_rejected_preserving_old():
    from core.selection_strategies.stock_value_strategy import StockValueStrategy
    s = StockValueStrategy()
    before = dict(s.weights) if hasattr(s, 'weights') else None
    with pytest.raises((ValueError, TypeError)):
        s.set_weights({'pe': float('nan')})
    if before is not None:
        assert dict(s.weights) == before


def _signal(sig_type, price=10.0, volume=100):
    from core.strategy_extensions import Signal
    return Signal(symbol='600519', signal_type=sig_type, strength=0.8,
                  price=price, volume=volume, timestamp=datetime.now())


def _context():
    # iter207: execute_trade 须已初始化且三方同票,上下文须完整合法
    from core.strategy_extensions import StrategyContext, TimeFrame
    return StrategyContext(symbol='600519', timeframe=TimeFrame.DAILY,
                           start_date=datetime(2026, 1, 1),
                           end_date=datetime(2027, 2, 1),
                           initial_capital=100000.0,
                           commission_rate=0.0003, slippage=0.0)


def test_adj_vwap_buy_hold_oversell_duplicate():
    from strategies.adj_vwap_strategies import AdjMomentumPlugin
    from core.strategy_extensions import SignalType, TradeAction, TradeStatus
    plugin = AdjMomentumPlugin()
    ctx = _context()
    assert plugin.initialize_strategy(ctx, {})
    buy = plugin.execute_trade(_signal(SignalType.BUY), ctx)
    assert buy.action == TradeAction.OPEN_LONG
    assert buy.status == TradeStatus.SIMULATED
    pos = plugin.update_position(buy, ctx)
    assert pos.quantity == 100
    with pytest.raises(ValueError):
        plugin.update_position(buy, ctx)  # duplicate trade_id
    hold = plugin.execute_trade(_signal(SignalType.HOLD), ctx)
    assert hold.status == TradeStatus.REJECTED
    sell = plugin.execute_trade(_signal(SignalType.SELL, price=12.0, volume=40), ctx)
    assert sell.action == TradeAction.CLOSE_LONG
    pos = plugin.update_position(sell, ctx)
    assert pos.quantity == 60
    assert pos.realized_pnl == pytest.approx(80.0, rel=0.01)
    over = plugin.execute_trade(_signal(SignalType.SELL, price=12.0, volume=1000), ctx)
    with pytest.raises(ValueError):
        plugin.update_position(over, ctx)
