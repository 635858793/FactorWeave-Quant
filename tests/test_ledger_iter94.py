# 迭代94回归: 查单自证/回调假连接/合规假合规/压力空壳/自动反手/假健康/活引用/切片
import threading
from datetime import datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest


def test_ctp_local_query_marked_stale():
    from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
    from core.trading.order_models import Order, OrderStatus, OrderType, OrderCategory
    from core.plugin_types import AssetType
    iface = CTPTradingInterface.__new__(CTPTradingInterface)
    iface._logged_in = True
    iface._order_lock = threading.RLock()
    iface._orders = {'o1': Order(
        order_id='o1', strategy_id='s', asset_type=AssetType.STOCK_A,
        stock_code='600519', order_type=OrderType.BUY,
        order_category=OrderCategory.LIMIT, order_price=10.0,
        order_quantity=100, order_status=OrderStatus.SUBMITTED,
        create_time=datetime.now(), update_time=datetime.now(),
        account_id='acc1', metadata={})}
    r = iface.query_order_status('o1')
    assert r.details['source'] == 'local'
    assert r.details['stale'] is True
    assert r.details['reconciliation_required'] is True


def test_xtp_callback_setup_failure_not_connected():
    from core.trading.interfaces.xtp_pro_trading_interface import XTPProTradingInterface
    iface = XTPProTradingInterface.__new__(XTPProTradingInterface)
    iface._xtp_api = SimpleNamespace(
        SetOnOrderEvent=lambda cb: (_ for _ in ()).throw(RuntimeError('boom')))
    iface._callbacks_ok = False
    iface.last_connect_error = None
    import core.trading.interfaces.xtp_pro_trading_interface as m
    old = m.XTP_AVAILABLE
    m.XTP_AVAILABLE = True
    try:
        assert iface._setup_callbacks() is False
    finally:
        m.XTP_AVAILABLE = old
    assert iface._callbacks_ok is False
    assert 'callback_setup_failed' in iface.last_connect_error


def test_compliance_rule_crash_flagged():
    from core.risk.compliance_audit_logger import ComplianceRuleEngine, ComplianceLevel
    log = ComplianceRuleEngine.__new__(ComplianceRuleEngine)
    log.rules = {'boom': lambda rec: (_ for _ in ()).throw(RuntimeError('x')),
                 'ok': lambda rec: []}
    flags = log.check_compliance(SimpleNamespace())
    assert len(flags) == 1
    assert flags[0].compliance_level == ComplianceLevel.CRITICAL
    assert 'rule_check_failed:boom' in flags[0].requirement


def test_stress_test_unavailable_disclosed():
    from core.services.ai_selection_backtest_service import AISelectionBacktestService
    svc = AISelectionBacktestService.__new__(AISelectionBacktestService)
    r = svc._run_stress_test(pd.DataFrame(), pd.DataFrame())
    assert r['available'] is False and r['degraded'] is True
    assert len(r['unavailable_scenarios']) == 4
    assert r['market_crash_scenario']['available'] is False


def test_no_auto_reversal_after_close():
    from backtest.backtest_optimizer import VectorizedBacktestEngine
    n = 6
    prices = np.full(n, 10.0)
    # bar0 prev_signal=1开多; signals[1]=-1 -> bar2平仓; 其后0不得自动开空
    signals = np.array([0.0, -1.0, 0.0, 0.0, 0.0, 0.0])
    can = np.ones(n, dtype=np.bool_)
    days = np.arange(n, dtype=np.float64)
    pos, cap, ret, cash, end_pos, buy_day, pending, pending_age = VectorizedBacktestEngine._core_state(
        prices, signals, can, can, days, 100000.0, 0.0, -1.0, 1.0,
        prev_signal=1.0, allow_short=True, lot_size=1.0, lot_step=1.0)
    assert pos[0] > 0
    assert pos[2] == 0.0
    assert all(p == 0.0 for p in pos[2:])
    assert pending == 0.0


def test_fusion_conflict_error_not_no_conflict():
    from core.agents.fusion_engine import SignalFusionEngine
    eng = SignalFusionEngine.__new__(SignalFusionEngine)
    eng.config = None  # 触发异常路径
    r = eng._resolve_conflicts([SimpleNamespace(signal_value=0.5, agent_name='a')])
    assert r['has_conflicts'] is None
    assert r['assessed'] is False
    assert r['signal_range'] is None


def test_history_limit_zero_returns_empty():
    from core.events.event_bus import EventBus
    bus = EventBus.__new__(EventBus)
    bus._history_lock = threading.Lock()
    bus._event_history = [{'event_type': 'x', 'v': 1}]
    assert bus.get_history(limit=0) == []
    assert bus.get_history(limit=-1) == []
    h = bus.get_history(limit=1)
    h[0]['v'] = 99
    assert bus._event_history[0]['v'] == 1


def test_plugin_metadata_deepcopy():
    from core.plugin_manager import PluginManager
    pm = PluginManager.__new__(PluginManager)
    pm.plugin_metadata = {'p': {'enabled': False, 'config': {'a': 1}}}
    m = pm.get_plugin_metadata('p')
    m['enabled'] = True
    m['config']['a'] = 99
    assert pm.plugin_metadata['p']['enabled'] is False
    assert pm.plugin_metadata['p']['config']['a'] == 1
    allm = pm.get_all_plugin_metadata()
    allm['p']['config']['a'] = 7
    assert pm.plugin_metadata['p']['config']['a'] == 1


def test_eastmoney_initialized_not_connected():
    from plugins.data_sources.stock.eastmoney_plugin import EastMoneyStockPlugin
    p = EastMoneyStockPlugin.__new__(EastMoneyStockPlugin)
    p.initialized = True
    p.session = object()
    p._probe_ok_at = None
    assert p.is_connected() is False
    p._probe_ok_at = datetime.now() - timedelta(seconds=301)
    assert p.is_connected() is False
    p._probe_ok_at = datetime.now()
    assert p.is_connected() is True


def test_tencent_health_expires():
    from plugins.data_sources.stock.tencent_plugin import TencentStockPlugin
    p = TencentStockPlugin.__new__(TencentStockPlugin)
    p._last_health_ok = True
    p._last_health_time = datetime.now() - timedelta(days=2)
    assert p.is_connected() is False
    p._last_health_time = datetime.now()
    assert p.is_connected() is True


def test_sentiment_key_not_connected_and_quality_label_kept():
    from plugins.sentiment_data_sources.base_sentiment_plugin import BaseSentimentPlugin
    from plugins.sentiment_data_source_interface import SentimentResponse, SentimentData
    class _Stub(BaseSentimentPlugin):
        def _fetch_raw_sentiment_data(self, **kw):
            raise NotImplementedError
        def get_available_indicators(self):
            return []
    plug = _Stub.__new__(_Stub)
    plug.config = {'api_key': 'false'}
    plug.context = None
    plug.cache = {}
    plug._last_fetch_ok_at = None
    assert plug.is_connected() is False
    data = [SentimentData(indicator_name='x', value=1.0, status='ok',
                          change=0.0, signal='hold', suggestion='',
                          timestamp=datetime.now(), source='fmp')]
    plug._fetch_raw_sentiment_data = lambda **kw: SentimentResponse(
        success=True, data=data, data_quality='real')
    plug._is_cache_valid = lambda: False
    r = plug.fetch_sentiment_data(use_cache=False)
    assert r.data_quality == 'real'
    assert r.has_real_data is True
    assert isinstance(r.quality_score, float)
    assert plug.is_connected() is True


def test_tongdaxin_old_filter_fail_closed():
    from plugins.data_sources.stock.tongdaxin_plugin import TongdaxinStockPlugin
    p = TongdaxinStockPlugin.__new__(TongdaxinStockPlugin)
    p.last_error = None
    df = pd.DataFrame({'datetime': pd.to_datetime(['2026-01-01', '2026-01-02']),
                       'close': [1.0, 2.0]})
    out = p._filter_by_date_range(df.copy(), start_date='bogus!!', end_date=None)
    assert len(out) == 0
    assert '日期过滤失败' in p.last_error
