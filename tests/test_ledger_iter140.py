"""迭代140 回归:数据门面递归/断开复活/串号/风险并发/止损身份。"""
import threading
from types import SimpleNamespace

import pandas as pd
import pytest


def test_data_access_ensure_connected_no_recursion_and_disconnect_gate():
    from core.data.data_access import DataAccess
    da = DataAccess.__new__(DataAccess)
    da._connected = True
    da._explicitly_disconnected = False
    da.stock_repo = SimpleNamespace(_connected=True)
    da.kline_repo = SimpleNamespace(_connected=True)
    da.market_repo = SimpleNamespace(_connected=True)
    da._ensure_connected()  # 旧版无限递归 RecursionError
    da._explicitly_disconnected = True
    da._connected = False
    with pytest.raises(RuntimeError):
        da._ensure_connected()
    df = da.get_kdata('600519')
    assert df.empty and 'error' in df.attrs  # 断开后 get_kdata 不绕闸


def test_repository_disconnect_tombstone():
    from core.data.repository import StockRepository, MarketRepository
    dm = SimpleNamespace(get_stock_info=lambda c: {'code': c, 'name': 'x'},
                         get_stock_list=lambda: [], get_market_data=lambda *a: {},
                         get_index_data=lambda *a: {})
    r = StockRepository(data_manager=dm)
    assert r.is_connected() is True
    r.disconnect()
    assert r.is_connected() is False
    assert r.get_stock_info('600519') is None  # 不自动复活
    r.connect()
    assert r.is_connected() is True
    m = MarketRepository(data_manager=dm)
    m.disconnect()
    assert m.is_connected() is False
    assert m.get_market_indices() == []


def test_sina_quotes_identity_by_mapping_not_row_order():
    from plugins.data_sources.stock.sina_plugin import SinaPlugin
    plugin = SinaPlugin.__new__(SinaPlugin)
    fields = ['贵州茅台', '1700', '1690', '1710', '1720', '1680', '0', '0',
              '1000.0', '1710000'] + ['0'] * 20 + ['2026-12-31', '15:00:00']
    content = 'var hq_str_sh600519="' + ','.join(fields) + '";'
    quotes = plugin._parse_sina_quotes(content, {'sh600519': '600519.SH'})
    assert len(quotes) == 1
    assert quotes[0]['symbol'] == '600519.SH'
    assert quotes[0]['volume'] == 1000  # 小数串容错
    # 映射外行丢弃,不贴请求身份
    assert plugin._parse_sina_quotes(content, {'sz000001': '000001.SZ'}) == []


def test_risk_subscriber_concurrent_initialize_single_subscription():
    from core.risk.risk_event_subscribers import RiskEventSubscriber
    import core.risk.risk_event_subscribers as mod

    class SlowBus:
        def __init__(self):
            self.subs = []
            self.lock = threading.Lock()
        def subscribe(self, name, handler):
            import time; time.sleep(0.01)
            with self.lock:
                self.subs.append((name, handler))
        def unsubscribe(self, name, handler):
            return False

    bus = SlowBus()
    orig = mod.get_event_bus
    mod.get_event_bus = lambda: bus
    try:
        sub = RiskEventSubscriber(audit_logger=SimpleNamespace(close=lambda: True))
    finally:
        mod.get_event_bus = orig
    threads = [threading.Thread(target=sub.initialize) for _ in range(4)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert len(bus.subs) == 15
    assert len({n for n, _ in bus.subs}) == 15
    # unsubscribe 返回 False 保留登记,不假成功
    assert sub.unsubscribe_all() == 15
    assert sub.get_subscription_count() == 15


def test_enhanced_risk_unknown_account_and_stale_snapshot_rejected():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    from datetime import datetime, timedelta
    mon = EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    mon.config = {}
    mon._current_positions = []
    mon._pending_orders = []
    mon.update_portfolio_positions(
        [{'stock_code': '600000', 'quantity': 100, 'price': 10.0}],
        total_assets=100000.0, cash=90000.0, account_id=None)
    r = mon.check_order_risk({'stock_code': '600000', 'price': 10.0,
                              'quantity': 100, 'side': 'buy', 'account_id': 'other'})
    assert r['passed'] is False
    mon.update_portfolio_positions(
        [{'stock_code': '600000', 'quantity': 100, 'price': 10.0}],
        total_assets=100000.0, cash=90000.0, account_id='A1')
    mon._positions_synced_at = datetime.now() - timedelta(hours=2)
    r2 = mon.check_order_risk({'stock_code': '600000', 'price': 10.0,
                               'quantity': 100, 'side': 'buy', 'account_id': 'A1'})
    assert r2['passed'] is False


def test_stop_levels_keyed_by_account_direction_entry():
    from core.risk_control import RiskControlStrategy
    rc = RiskControlStrategy()
    assert rc.set_stop_loss_level('600000', 100, 10.0, 9.5, account_id='A1')
    # 另一账户同股不继承 A1 的止损,走 5% 兜底(9.5 恰同值时用更严区分)
    rc.set_stop_loss_level('600000', 100, 10.0, 9.9, account_id='A1')
    trig_a, _ = rc.check_stop_loss_trigger('600000', 100, 10.0, 9.85, account_id='A1')
    trig_b, _ = rc.check_stop_loss_trigger('600000', 100, 10.0, 9.85, account_id='B2')
    assert trig_a is True and trig_b is False
    # 错误一侧 level 拒绝设置
    assert rc.set_stop_loss_level('600000', 100, 10.0, 10.5, account_id='A1') is False
    # flat 不存 level
    rc.calculate_stop_loss('000001', 10.0, 0, {}, account_id='A1')
    assert all(v is not None for v in rc.stop_loss_levels.values())


def test_config_encoder_unseen_category_no_refit():
    from core.ai.config_recommendation_engine import ConfigRecommendationEngine
    eng = ConfigRecommendationEngine.__new__(ConfigRecommendationEngine)
    eng.label_encoders = {}
    eng._feature_medians = {}
    train = pd.DataFrame({'max_workers': [4, 8], 'batch_size': [32, 64],
                          'symbols_count': [100, 200],
                          'data_source': ['a', 'b'], 'asset_type': ['stock', 'stock'],
                          'frequency': ['D', 'D']})
    X1, _ = eng._prepare_features(train, fit=True)
    classes_before = list(eng.label_encoders['data_source'].classes_)
    pred = train.copy(); pred['data_source'] = ['zzz_unseen', 'a']
    X2, _ = eng._prepare_features(pred, fit=False)
    assert list(eng.label_encoders['data_source'].classes_) == classes_before
    # 'a' 编码不变(未被新类别平移)
    assert X2[1, 3] == X1[0, 3]


def test_position_exposure_none_unassessed():
    from core.trading.position_risk_monitor import PositionRiskMonitor
    mon = PositionRiskMonitor.__new__(PositionRiskMonitor)
    mon._position_manager = SimpleNamespace(
        calculate_exposure=lambda p: {'long': 1, 'short': 0, 'net': 1})
    assert mon.calculate_exposure(None)['assessed'] is False
    assert mon.calculate_exposure([])['assessed'] is True


def test_realtime_monitor_max_drawdown_full_series():
    from backtest.real_time_backtest_monitor import RealTimeBacktestMonitor
    mon = RealTimeBacktestMonitor.__new__(RealTimeBacktestMonitor)
    df = pd.DataFrame({'returns': [0.10, -0.50, 0.90]})  # 深跌后恢复
    metrics = mon._calculate_real_time_metrics(df, 0.0)
    assert metrics.max_drawdown is not None and metrics.max_drawdown > 0.49
    assert abs(metrics.current_drawdown) < 0.10
