"""迭代138 回归测试:A路 P1/P2 修复行为级覆盖。"""
import threading
from types import SimpleNamespace

import pytest


def _controller(exposure_mv, total=100.0):
    from core.trading_controller import TradingController
    c = TradingController.__new__(TradingController)
    c.log_updated = SimpleNamespace(emit=lambda *a: None)
    c.risk_updated = SimpleNamespace(emit=lambda *a: None)
    c._trading_service = SimpleNamespace(
        last_query_error=None,
        get_portfolio=lambda: SimpleNamespace(
            total_assets=total, market_value=exposure_mv))
    return c


def test_controller_never_blocks_closing():
    c = _controller(95.0)  # 95% 敞口
    assert c.check_risk({'side': 'close_long'}) is True
    assert c.check_risk({'side': 'sell'}) is True
    assert c.check_risk({'side': 'buy'}) is False
    # 开仓信号自身金额计入敞口:79% + 大买单拒绝,小买单放行
    c2 = _controller(79.0)
    assert c2.check_risk({'side': 'buy', 'quantity': 100, 'price': 1.0}) is False
    assert c2.check_risk({'side': 'buy', 'quantity': 1, 'price': 0.5}) is True


def test_money_manager_unit_and_negative_equity():
    from core.money_manager import EnhancedMoneyManager
    m = EnhancedMoneyManager(params={'min_trade_unit': -100,
                                     'risk_per_trade': 0.5,
                                     'max_position': 0.8})
    assert m.calculate_position_size(None, 10.3, 9.0, 100000) == 0
    m2 = EnhancedMoneyManager(params={'min_trade_unit': 0.5})
    assert m2.calculate_position_size(None, 10.0, 9.0, 100000) == 0
    m3 = EnhancedMoneyManager()
    m3.update_portfolio_state(equity=-50000, positions={})
    assert m3._calculate_position_scale() == 0.0  # 负权益不给仓位
    # 完整合法全量状态可恢复,不永久假死
    m3.update_portfolio_state(equity=100000, positions={})
    assert m3._calculate_position_scale() > 0


def test_risk_control_zero_volatility_distance_floor():
    from core.risk_control import RiskControlStrategy
    rc = RiskControlStrategy()
    stop = rc.calculate_stop_loss('600000', 10.0, 100,
                                  {'market_risk': {'volatility': 0, 'beta': 1}})
    assert stop <= 9.9  # 至少1%距离,不入场即触发
    trig, _ = rc.check_stop_loss_trigger('600000', 100, 10.0, 10.0)
    assert trig is False
    tp = rc.calculate_take_profit('600000', 10.0, 100,
                                  {'market_risk': {'volatility': 0, 'beta': 1}})
    assert tp >= 10.1


def test_position_exposure_zero_price_unassessed():
    from core.position_manager import PositionManager
    from core.trading_engine import Position, PositionType
    pm = PositionManager.__new__(PositionManager)
    p = Position(symbol='600000', quantity=100, avg_price=9.0, current_price=0.0,
                 position_type=PositionType.LONG)
    out = pm.calculate_exposure([p])
    assert out['assessed'] is False and out['net'] is None
    p2 = Position(symbol='600000', quantity=100, avg_price=9.0, current_price=10.0,
                  position_type=PositionType.LONG)
    out2 = pm.calculate_exposure([p2])
    assert out2['assessed'] is True and out2['net'] == 1000.0


def test_emergency_halt_before_cancel():
    from core.risk.risk_event_subscribers import RiskEventSubscriber
    sub = RiskEventSubscriber.__new__(RiskEventSubscriber)
    order = []
    sub._resolve_executor = lambda: SimpleNamespace(
        halt_trading=lambda **kw: order.append('halt'),
        is_halted=lambda: True,
        emergency_liquidate=lambda **kw: order.append('liquidate') or
        {'submitted': 1, 'positions': 1})
    sub._resolve_order_service = lambda: SimpleNamespace(
        cancel_all_active_orders=lambda: order.append('cancel') or 0,
        last_cancel_all_detail={'total': 0})
    sub._audit_logger = SimpleNamespace(
        _on_risk_emergency_liquidation=lambda *a, **kw: None)
    sub._handle_risk_emergency_liquidation(SimpleNamespace(alert={}))
    assert order == ['halt', 'cancel', 'liquidate']


def test_cost_model_strict_bool_and_quant_rules():
    from core.cost_model import CostModel
    cm = CostModel()
    assert cm.execution_price(10.0, 'false') < 10.0  # 按卖出滑点
    assert cm.execution_price(10.0, 'true') > 10.0
    with pytest.raises(ValueError):
        cm.check_open(float('nan'), 0)
    from core.quant_rules import parse_is_st, infer_market
    assert parse_is_st('BEST') is False
    assert parse_is_st('*ST康美') is True
    assert parse_is_st('ST股') is True
    assert infer_market('ABC600000.SH') is None
    assert infer_market('600000.SH') == 'SH'


def test_stop_take_param_validation():
    from core.stop_loss import AdaptiveStopLoss
    with pytest.raises(ValueError):
        AdaptiveStopLoss(params={'trailing_stop': -0.5})
    with pytest.raises(ValueError):
        AdaptiveStopLoss(params={'atr_multiplier': -2})
    with pytest.raises(ValueError):
        AdaptiveStopLoss(params={'min_stop_loss': 0.09, 'max_stop_loss': 0.02})
    from core.take_profit import AdaptiveTakeProfit
    with pytest.raises(ValueError):
        AdaptiveTakeProfit(params={'min_take_profit': 0.3, 'max_take_profit': 0.1})


def test_signal_adapter_direction_and_idem_key():
    from datetime import datetime
    from core.strategy.base_strategy import StrategySignal
    from core.trading.signal_adapters import (
        convert_strategy_to_trading_signal, SignalToOrderConverter)
    from analysis.pattern_base import SignalType

    def sig(**kw):
        base = dict(strategy_name='s', signal_type=SignalType.BUY,
                    timestamp=datetime.now(), price=10.0, confidence=0.8,
                    reason='r1', position_size=100,
                    metadata={'stock_code': '600000', 'account_id': 'a1'})
        base.update(kw)
        return StrategySignal(**base)
    with pytest.raises(ValueError):
        convert_strategy_to_trading_signal(sig(stop_loss=11.0), symbol='600000')
    with pytest.raises(ValueError):
        convert_strategy_to_trading_signal(sig(), symbol=' ')
    with pytest.raises(ValueError):
        convert_strategy_to_trading_signal(sig(), symbol='000001')
    assert SignalToOrderConverter.convert(sig(stop_loss=11.0)) is None
    _ts = datetime.now()
    o1 = SignalToOrderConverter.convert(sig(reason='理由A', timestamp=_ts))
    o2 = SignalToOrderConverter.convert(sig(reason='理由B改文案', timestamp=_ts))
    assert o1 is not None and o1.client_order_id == o2.client_order_id


def test_parameter_grid_deterministic_and_dict_range():
    from core.strategy.parameter_manager import ParameterRange
    pr = ParameterRange(min_value=1, max_value=5)
    vals = pr.generate_values(5, deterministic=True)
    assert vals == [1, 2, 3, 4, 5]
    with pytest.raises(ValueError):
        ParameterRange(min_value=1, max_value=5,
                       distribution='bogus').generate_values(3)
    from backtest.strategy_optimizer import ParameterGrid
    g = ParameterGrid({'a': {'start': 1, 'end': 5}})
    assert g.total_count() == 4
    assert g.generate() == [{'a': 1}, {'a': 2}, {'a': 3}, {'a': 4}]


def test_legacy_adapter_marks_unsupported_and_partial():
    from core.services.legacy_datasource_adapter import LegacyDataSourceAdapter
    bare = LegacyDataSourceAdapter(object(), 'bare138')
    df = bare.get_kdata('600000')
    assert df.empty and df.attrs.get('error') == 'unsupported_kdata'
    df2 = bare.get_real_time_quotes(['600000'])
    assert df2.empty and df2.attrs.get('error') == 'unsupported_real_time'
    caps = bare.plugin_info.capabilities
    assert caps['real_time_support'] is False and caps['historical_data'] is False

    class Half:
        def get_quote(self, symbol):
            if symbol == 'bad':
                raise RuntimeError('x')
            return {'symbol': symbol, 'price': 10.0}
    half = LegacyDataSourceAdapter(Half(), 'half138')
    out = half.get_real_time_quotes(['600000', 'bad'])
    assert len(out) == 1 and out.attrs.get('partial') is True
    assert out.attrs.get('failed_symbols') == ['bad']


def test_count_validation_rejects_negative():
    from core.services.unified_data_manager import UnifiedDataManager
    mgr = UnifiedDataManager.__new__(UnifiedDataManager)
    out = mgr._get_macro_from_akshare('CPI', -5)
    assert out.empty and out.attrs.get('error')
    out2 = mgr._get_macro_from_akshare('CPI', True)
    assert out2.empty and out2.attrs.get('error')

    from plugins.data_sources.stock.sina_plugin import SinaPlugin
    import logging
    plugin = SinaPlugin.__new__(SinaPlugin)
    plugin._session = object()
    plugin.logger = logging.getLogger('t138')
    out3 = plugin._fetch_sina_kline('600000', 'D', count=-5)
    assert out3.empty


def test_notification_sound_config_honored():
    from core.services.notification_service import NotificationService
    svc = NotificationService.__new__(NotificationService)
    channel = SimpleNamespace(config={'use_system_sound': 'false'})
    assert svc._send_sound_notification(SimpleNamespace(
        alert_level=None, title='t'), channel) is False
