# 迭代88回归: 衍生品透传/未来时间戳/插件绩效持仓/活引用/分析故障
from datetime import datetime, timedelta
from types import SimpleNamespace
import pytest


def test_order_request_derivative_validation():
    from core.trading.order_models import OrderRequest, OrderType, OrderCategory
    from core.plugin_types import AssetType
    base = dict(strategy_id='s', asset_type=AssetType.FUTURES, stock_code='IF2406',
                order_type=OrderType.BUY, order_category=OrderCategory.LIMIT,
                order_price=4000.0, order_quantity=1,
                contract_multiplier=300, margin_ratio=0.12)
    assert OrderRequest(**base).validate() is True
    assert OrderRequest(**{**base, 'contract_multiplier': float('nan')}).validate() is False
    assert OrderRequest(**{**base, 'margin_ratio': 1.5}).validate() is False


def test_future_timestamp_cache_expired():
    from core.services.cache_service import CacheEntry
    e = CacheEntry(key='k', value=1, created_at=datetime.now() + timedelta(hours=1),
                   ttl=timedelta(seconds=300))
    assert e.is_expired() is True
    e2 = CacheEntry(key='k', value=1, created_at=datetime.now(), ttl=timedelta(seconds=300))
    assert e2.is_expired() is False


def test_smart_cache_ttl_zero_not_immortal():
    from backtest.async_io_manager import SmartDataCache
    c = SmartDataCache(max_memory_mb=10)
    assert c.put('k', {'a': 1}, ttl=0) is True
    assert c.get('k') is None
    assert c.put('k2', {'a': 1}, ttl=-1) is False


def test_order_monitor_future_timestamp_alerts():
    from core.trading.order_monitor import OrderMonitor
    from core.trading.order_models import OrderStatus, OrderType
    m = OrderMonitor.__new__(OrderMonitor)
    m._config = {'pending_timeout': 300, 'submitted_timeout': 600,
                 'partial_fill_timeout': 900}
    order = SimpleNamespace(order_id='o1', stock_code='600519',
                            order_status=OrderStatus.PENDING,
                            create_time=datetime.now() + timedelta(hours=1),
                            update_time=datetime.now(), order_type=OrderType.BUY,
                            order_quantity=100)
    alerts = m._check_order_timeout(order, datetime.now())
    assert alerts and alerts[0].alert_type == 'FUTURE_TIMESTAMP'


def _ctx():
    return SimpleNamespace(start_date=datetime(2026, 1, 1),
                           end_date=datetime(2026, 2, 1), initial_capital=100000.0)


def _trade(action, qty, price, symbol='600519'):
    from core.strategy_extensions import TradeResult, TradeStatus
    return TradeResult(trade_id='t', symbol=symbol, action=action, quantity=qty,
                       price=price, timestamp=datetime(2026, 1, 2),
                       commission=0.0, status=TradeStatus.SIMULATED)


def test_plugin_performance_unassessed_not_zero():
    from plugins.strategies.adj_momentum_plugin import AdjMomentumPlugin
    p = AdjMomentumPlugin()
    m = p.calculate_performance(_ctx())
    assert m.metadata['assessed'] is False
    assert m.total_return is None and m.win_rate is None and m.total_trades == 0


def test_plugin_performance_fifo_pairing():
    from plugins.strategies.mean_reversion_strategy import MeanReversionStrategyPlugin
    from core.strategy_extensions import TradeAction
    p = MeanReversionStrategyPlugin()
    p._trade_history = [_trade(TradeAction.OPEN_LONG, 100, 10.0),
                        _trade(TradeAction.CLOSE_LONG, 100, 11.0),
                        _trade(TradeAction.OPEN_LONG, 100, 10.0, symbol='000001')]
    m = p.calculate_performance(_ctx())
    assert m.total_trades == 1 and m.winning_trades == 1 and m.losing_trades == 0
    assert m.win_rate == 1.0
    assert abs(m.total_return - 100.0 / 100000.0) < 1e-9
    assert m.max_drawdown is None and m.annual_return is None


def test_plugin_position_close_not_long_and_oversell_rejected():
    from plugins.strategies.moving_average_strategy import MovingAverageStrategyPlugin as MovingAverageStrategyPlugin
    from core.strategy_extensions import TradeAction
    p = MovingAverageStrategyPlugin()
    pos = p.update_position(_trade(TradeAction.OPEN_LONG, 100, 10.0), _ctx())
    assert pos.quantity == 100
    pos = p.update_position(_trade(TradeAction.CLOSE_LONG, 100, 11.0), _ctx())
    assert pos.quantity == 0 and pos.realized_pnl == 100.0
    with pytest.raises(ValueError):
        p.update_position(_trade(TradeAction.CLOSE_LONG, 100, 11.0), _ctx())
    with pytest.raises(ValueError):
        p.update_position(_trade(TradeAction.ADJUST, 100, 11.0), _ctx())


def test_resource_cache_live_reference_isolated():
    from backtest.resource_manager import SmartDataManager
    m = SmartDataManager()
    data = {'a': [1]}
    m.cache_data('k', data)
    data['a'].append(2)
    got = m.get_cached_data('k')
    assert got == {'a': [1]}
    got['a'].append(3)
    assert m.get_cached_data('k') == {'a': [1]}


def test_order_to_dict_live_reference_isolated():
    from core.trading.order_models import Order, OrderType, OrderCategory, OrderStatus
    from core.plugin_types import AssetType
    o = Order(order_id='o1', strategy_id='s', asset_type=AssetType.STOCK_A,
              stock_code='600519', order_type=OrderType.BUY,
              order_category=OrderCategory.LIMIT, order_price=10.0,
              order_quantity=100, order_status=OrderStatus.PENDING,
              create_time=datetime.now(), update_time=datetime.now(),
              tags=['a'], metadata={'nested': {'x': 1}})
    d = o.to_dict()
    d['tags'].append('b'); d['metadata']['nested']['x'] = 99
    assert o.tags == ['a'] and o.metadata['nested']['x'] == 1


def test_analyze_fault_not_empty_dict():
    from core.trading.order_service import OrderService
    s = OrderService.__new__(OrderService)
    s.analyzer = None
    r = s.analyze_orders()
    assert r['assessed'] is False and 'error' in r


def test_empty_slippage_none_not_perfect():
    from core.trading.order_analyzer import OrderAnalyzer
    a = OrderAnalyzer.__new__(OrderAnalyzer)
    m = a._empty_slippage_analysis('day')
    assert m.avg_slippage is None and m.assessed is False


def test_strategy_engine_signal_not_trade_count():
    from core.strategy.strategy_engine import StrategyEngine
    e = StrategyEngine.__new__(StrategyEngine)
    sig = SimpleNamespace(signal_type=SimpleNamespace(value='BUY'), price=10.0,
                          confidence=0.5, timestamp=datetime(2026, 1, 1))
    m = e._calculate_performance_metrics([sig])
    assert m['total_trades'] == 0 and m['signal_count'] == 1
    assert m['assessed'] is False and m['total_return'] is None


def test_alert_adapter_strict_bool_and_nan():
    from core.services.alert_rule_adapter import dict_to_db_rule
    r = dict_to_db_rule({"name": "x", "enabled": "false", "email_notification": "false",
                         "threshold_value": "1.5"})
    assert r.enabled is False and r.email_notification is False
    with pytest.raises(ValueError):
        dict_to_db_rule({"name": "x", "threshold_value": "nan"})


def test_sentiment_config_rollback_and_enabled():
    from plugins.sentiment_data_sources.config_base import ConfigurablePlugin as SentimentConfigBase

    class C(SentimentConfigBase):
        def get_config_schema(self):
            return []

        def get_default_config(self):
            return {"enabled": False, "api_key": ""}

        def validate_config(self, cfg):
            return (cfg.get("api_key") != "bad", "bad key")

    c = C.__new__(C)
    c._config = {"enabled": "false", "api_key": "ok"}
    assert c.is_enabled() is False
    assert c.set_config("api_key", "bad") is False
    assert c._config["api_key"] == "ok"  # 校验失败不半应用
    c._config = {}
    assert c.is_enabled() is False  # 缺键不复活


def test_plugin_sizing_no_fabricated_100():
    from datetime import datetime
    from core.strategy_extensions import Signal, SignalType, StrategyContext, TimeFrame
    from plugins.strategies.moving_average_strategy import MovingAverageStrategyPlugin as MovingAverageStrategy
    ma = MovingAverageStrategy.__new__(MovingAverageStrategy)
    sig = Signal(symbol="600519", signal_type=SignalType.BUY, strength=1.0,
                 price=10000.0, timestamp=datetime.now(), reason="t")
    ctx = StrategyContext(symbol="600519", timeframe=TimeFrame.DAY_1,
                          start_date=datetime.now(), end_date=datetime.now(),
                          initial_capital=1000.0)
    with pytest.raises(ValueError):
        ma.execute_trade(sig, ctx)


def test_diskcache_future_created_at_expires(tmp_path):
    from datetime import datetime, timedelta
    from core.services.cache_service import CacheConfig, DiskCache
    dc = DiskCache(CacheConfig(), cache_dir=str(tmp_path))
    assert dc.set("k", {"v": 1}, ttl=timedelta(seconds=3600))
    dc._index["k"]["created_at"] = (datetime.now() + timedelta(days=365)).isoformat()
    assert dc.get("k") is None
    assert dc.cleanup_expired() == 0  # 已被get删
