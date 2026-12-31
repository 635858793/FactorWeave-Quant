"""迭代127行为回归:CTP身份旁路/XTP守门/矩阵预算/订阅串号/tick去重/源时间。"""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace


def test_ctp_identity_not_by_account_prefix():
    from core.trading.order_executor import _ctp_simulation_identity
    real = SimpleNamespace(account_id='simnow_fake', ctp_broker_id='1234',
                           ctp_trade_front='tcp://1.2.3.4:1', ctp_use_simulation=None)
    assert _ctp_simulation_identity(real) is False
    sim = SimpleNamespace(account_id='myacct', ctp_broker_id='9999',
                          ctp_trade_front='tcp://180.168.146.187:10130',
                          ctp_use_simulation=None)
    assert _ctp_simulation_identity(sim) is True
    conflict = SimpleNamespace(account_id='x', ctp_broker_id='1234',
                               ctp_trade_front='tcp://1.2.3.4:1',
                               ctp_use_simulation=True)
    assert _ctp_simulation_identity(conflict) is None


def test_xtp_query_gate_requires_sdk_verified():
    from core.trading.interfaces.xtp_pro_trading_interface import XTPProTradingInterface
    from core.trading.trading_types import ExecutionStatus
    i = XTPProTradingInterface.__new__(XTPProTradingInterface)
    i._logged_in = True; i.is_simulated = False; i.is_real_broker = True
    i._orders = {}; i._exchange_order_map = {'123': 'o1'}
    i._xtp_api = SimpleNamespace(QueryOrderByXTPID=lambda x: SimpleNamespace(
        order_status=1, qty_traded=100, trade_amount=1000.0))
    r = i.query_order_status('o1', exchange_order_id='123')
    assert r.status != ExecutionStatus.SUCCESS  # 未核实表面不返券商成功


def test_recommendation_matrix_budget():
    from core.services.smart_recommendation_engine import SmartRecommendationEngine
    e = SmartRecommendationEngine.__new__(SmartRecommendationEngine)
    e.interactions = [SimpleNamespace(user_id=f'u{i}', item_id=f'i{i}',
                                      interaction_type='view', duration=None)
                      for i in range(5000)]  # 5000x5000=25M格>20M
    asyncio.run(e._build_user_item_matrix())
    assert '格数预算' in (e.last_train_error or '')


def test_subscription_key_per_symbol_unsubscribe():
    from core.services.enhanced_realtime_data_manager import EnhancedRealtimeDataManager
    from core.plugin_types import DataType
    m = EnhancedRealtimeDataManager.__new__(EnhancedRealtimeDataManager)
    m.realtime_plugins = {'p': SimpleNamespace(
        unsubscribe_realtime_data=lambda syms: True)}
    m.subscription_status = {'p': {'p_tick_data_A': True, 'p_tick_data_B': True}}
    asyncio.run(m.unsubscribe_realtime_data(['B'], [DataType.TICK_DATA], 'p'))
    assert m.subscription_status['p']['p_tick_data_A'] is True
    assert m.subscription_status['p']['p_tick_data_B'] is False


def test_tick_dedup_and_source_gate():
    from core.services.enhanced_realtime_data_manager import EnhancedRealtimeDataManager
    from collections import defaultdict, deque
    m = EnhancedRealtimeDataManager.__new__(EnhancedRealtimeDataManager)
    m.data_standardizer = None; m.data_validator = None
    m.data_buffers = defaultdict(lambda: deque(maxlen=1000))
    published = []
    m.event_bus = SimpleNamespace(publish=lambda e: published.append(e))
    m._flush_buffered_data = lambda s: None
    tick = {'symbol': '600519', 'price': 10.0, 'volume': 100,
            'timestamp': datetime.now()}
    asyncio.run(m._process_tick_data('p', '600519', [tick, dict(tick)]))
    assert len(published) == 1  # 重复tick只发一次
    stale = {'symbol': '600519', 'price': 10.0,
             'timestamp': datetime.now() - timedelta(seconds=600)}
    asyncio.run(m._process_tick_data('p', '600519', [stale]))
    assert len(published) == 1  # 源陈旧不发布
    nots = {'symbol': '600519', 'price': 10.0}
    asyncio.run(m._process_tick_data('p', '600519', [nots]))
    assert len(published) == 1  # 无源时间不发布


def test_level2_quote_source_freshness():
    from plugins.data_sources.stock.level2_realtime_plugin import Level2RealtimePlugin
    p = Level2RealtimePlugin.__new__(Level2RealtimePlugin)
    p._quote_cache = {'600519': {
        'symbol': '600519', 'price': 10.0,
        'timestamp': datetime.now() - timedelta(seconds=600),
        'received_at': datetime.now(), 'stale_unknown': False}}
    assert p.get_realtime_quote('600519') is None


def test_analysis_indicator_exact_match():
    from core.services.analysis_service import AnalysisService, TimeFrame
    s = AnalysisService.__new__(AnalysisService)
    import threading; s._indicator_lock = threading.RLock()
    v = SimpleNamespace(timestamp=datetime.now(), value=1.0)
    s._indicator_values = {'rsi': {'600000_1d_2026-01-01': v}}
    assert s.get_indicator_values('rsi', '60000', TimeFrame.DAILY) == []
    assert len(s.get_indicator_values('rsi', '600000', TimeFrame.DAILY)) == 1


def test_market_service_local_only_not_success():
    from core.services.market_service import MarketService
    import threading
    s = MarketService.__new__(MarketService)
    s._quote_lock = threading.RLock(); s._quote_subscriptions = set(); s._quotes = {}
    assert s.subscribe_quote('600519') is False
    assert s.unsubscribe_quote('000001') is False
    assert s.unsubscribe_quote('600519') is True


def test_miniqmt_subscribe_receipt_strict():
    from plugins.data_sources.stock.miniqmt_plugin import MiniQMTPlugin
    p = MiniQMTPlugin.__new__(MiniQMTPlugin)
    import logging; p.logger = logging.getLogger(__name__)
    p._callbacks = {}; p._subscriptions = {}; p._push_running = True
    p._xtdata = SimpleNamespace(subscribe_quote=lambda **kw: 'false')
    assert p.subscribe_realtime_data(['600519.SH'], lambda *a: None) is False
    assert p.last_subscribe_failed == ['600519.SH']
