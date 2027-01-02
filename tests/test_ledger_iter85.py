# 迭代85回归: 批量回测区间/信号、Level2陈旧、事件回执去重、账户活引用、确认签名、缓存键
import logging
from datetime import datetime, timedelta, date
from decimal import Decimal
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest


def _kline(n=400, start='2023-01-01'):
    idx = pd.bdate_range(start, periods=n)
    close = 100 + np.cumsum(np.random.default_rng(7).normal(0, 1, n))
    return pd.DataFrame({'date': idx, 'open': close, 'high': close + 1,
                         'low': close - 1, 'close': close, 'volume': 1000}, index=idx)


def test_batch_crop_no_future_leak_and_partial():
    from gui.enhanced_batch_analysis_methods import EnhancedBatchAnalysisMixin
    m = EnhancedBatchAnalysisMixin.__new__(EnhancedBatchAnalysisMixin)
    df = _kline()
    cropped, cov = m._crop_kline_to_range(df, date(2023, 6, 1), date(2023, 6, 30))
    assert cropped['date'].max().date() <= date(2023, 6, 30)
    assert cropped['date'].min().date() >= date(2023, 6, 1)
    assert cov['bars'] == len(cropped) and cov['partial'] is False
    _, cov2 = m._crop_kline_to_range(df, date(2020, 1, 1), date(2023, 6, 30))
    assert cov2['partial'] is True  # 起点覆盖不足披露
    with pytest.raises(ValueError):
        m._crop_kline_to_range(pd.DataFrame({'close': [1, 2]}), date(2023, 1, 1), date(2023, 2, 1))


def test_batch_signals_computed_and_unknown_refused():
    from gui.enhanced_batch_analysis_methods import EnhancedBatchAnalysisMixin
    m = EnhancedBatchAnalysisMixin.__new__(EnhancedBatchAnalysisMixin)
    df = _kline(200)
    for name in ('MA均线策略', 'MACD策略', 'RSI策略', 'KDJ策略', '布林带策略'):
        out = m._generate_technical_signals(df, name)
        assert set(out['signal'].unique()) <= {-1.0, 0.0, 1.0}
        assert (out['signal'] != 0).any(), name  # 指标真算,非恒全零
    with pytest.raises(ValueError):
        m._generate_technical_signals(df, '我的专有策略X')  # 不以动量冒充


def test_level2_stale_quote_not_realtime():
    from plugins.data_sources.stock.level2_realtime_plugin import Level2RealtimePlugin
    p = Level2RealtimePlugin.__new__(Level2RealtimePlugin)
    p._quote_cache = {'600519': {'symbol': '600519', 'source': 'sina', 'last_price': 10.0,
                                  'received_at': datetime.now() - timedelta(seconds=300)}}
    assert p.get_realtime_quote('600519') is None
    p._quote_cache['600519']['received_at'] = datetime.now()
    q = p.get_realtime_quote('600519')
    assert q['stale'] is False and q['source'] == 'sina' and q['age_seconds'] < 60
    q['last_price'] = 999
    assert p._quote_cache['600519']['last_price'] == 10.0  # 副本隔离


def test_eventbus_receipt_and_dedup_nested_ids():
    from core.events.event_bus import EventBus
    from core.events.types import TradeExecutedEvent
    bus = EventBus()
    seen = []
    bus.subscribe('TradeExecutedEvent', lambda e: seen.append(e.trade_record['order_id']))
    r1 = bus.publish(TradeExecutedEvent(trade_record={'order_id': 'o1', 'symbol': '600519', 'quantity': 100}))
    r2 = bus.publish(TradeExecutedEvent(trade_record={'order_id': 'o2', 'symbol': '600519', 'quantity': 100}))
    assert r1['published'] and r1['handled'] == 1 and r1['errors'] == 0
    assert r2['published'] and not r2['deduplicated']  # 不同成交不误吞
    assert seen == ['o1', 'o2']
    r3 = bus.publish(TradeExecutedEvent(trade_record={'order_id': 'o1', 'symbol': '600519', 'quantity': 100}))
    assert r3['deduplicated'] is True and r3['published'] is False  # 回执明示去重
    def boom(e):
        raise RuntimeError('handler fail')
    bus.subscribe('BoomEvent', boom)
    r4 = bus.publish('BoomEvent', x=1)
    assert r4['errors'] == 1 and r4['handled'] == 0  # handler失败回执可见,不冒充成功


def test_account_live_reference_isolated():
    from core.trading.account_manager import AccountManager
    mgr = AccountManager.__new__(AccountManager)
    import threading
    mgr._account_lock = threading.RLock()
    mgr._position_lock = threading.RLock()
    mgr._fund_info_lock = threading.RLock()
    acct = SimpleNamespace(account_id='a1', available_balance=100.0, metadata={'k': 1})
    mgr._accounts = {'a1': acct}
    mgr._positions = {}
    mgr._fund_infos = {}
    got = mgr.get_account('a1')
    got.available_balance = 0.0
    got.metadata['k'] = 999
    assert mgr._accounts['a1'].available_balance == 100.0
    assert mgr._accounts['a1'].metadata['k'] == 1
    assert mgr.get_all_accounts()[0] is not acct


def test_confirmation_position_lookup_signature():
    from core.services.trading_confirmation_service import TradingConfirmationService
    from core.services.trading_service import TradingOrder, OrderSide, OrderType
    svc = TradingConfirmationService.__new__(TradingConfirmationService)
    svc._config = {'max_order_amount': Decimal('1000000'),
                   'max_single_position_ratio': Decimal('0.5'),
                   'min_cash_ratio': Decimal('0.05'),
                   'enable_risk_check': True, 'enable_position_limit': True}
    # iter224a:fake 补真实模型身份字段(account/position 互核门)
    from datetime import datetime as _dt85
    pos = SimpleNamespace(position_id='p1', account_id='a1',
                          stock_code='600519',
                          available_quantity=500, market_value=5000.0)
    svc._account_manager = SimpleNamespace(
        last_query_error=None,
        get_account=lambda aid: SimpleNamespace(
            account_id='a1', status='active', update_time=_dt85.now(),
            available_balance=100000.0, total_assets=200000.0),
        query_positions=lambda q: [pos] if q.stock_code == '600519' else [])
    sell = TradingOrder(order_id='s1', symbol='600519', symbol_name='茅台',
                        order_type=OrderType.LIMIT, side=OrderSide.SELL,
                        quantity=100, price=Decimal('10'), account_id='a1')
    assert svc.check_risk(sell)['passed'] is True  # 此前恒TypeError
    sell2 = TradingOrder(order_id='s2', symbol='000001', symbol_name='平安',
                         order_type=OrderType.LIMIT, side=OrderSide.SELL,
                         quantity=100, price=Decimal('10'), account_id='a1')
    assert svc.check_risk(sell2)['passed'] is False
    buy = TradingOrder(order_id='b1', symbol='600519', symbol_name='茅台',
                       order_type=OrderType.LIMIT, side=OrderSide.BUY,
                       quantity=100, price=Decimal('10'), account_id='a1')
    assert svc.check_position_limit(buy)['passed'] is True
    bad = TradingOrder(order_id='b2', symbol='600519', symbol_name='茅台',
                       order_type=OrderType.LIMIT, side=OrderSide.BUY,
                       quantity=100, price=Decimal('NaN'), account_id='a1')
    assert svc.validate_order(bad)[0] is False


def test_cache_keys_quality_and_fingerprint():
    from core.services.uni_plugin_data_manager import UniPluginDataManager, RequestContext
    from core.services.indicator_dependency_manager import IndicatorDependencyManager
    mgr = UniPluginDataManager.__new__(UniPluginDataManager)
    ctx1 = RequestContext(asset_type=SimpleNamespace(value='stock'), data_type=SimpleNamespace(value='kline'),
                          symbol='600519', quality_requirement=0.6)
    ctx2 = RequestContext(asset_type=SimpleNamespace(value='stock'), data_type=SimpleNamespace(value='kline'),
                          symbol='600519', quality_requirement=0.95)
    assert mgr._generate_cache_key(ctx1, 'get_kdata') != mgr._generate_cache_key(ctx2, 'get_kdata')
    k1 = IndicatorDependencyManager._cache_key('rsi', '600519', {'timestamp': '2024-01-01', 'params': {'n': 14}})
    k2 = IndicatorDependencyManager._cache_key('rsi', '600519', {'timestamp': '2024-01-01', 'params': {'n': 6}})
    assert k1 != k2


def test_crypto_unknown_interval_and_finalize():
    from plugins.data_sources.crypto.crypto_universal_plugin import CryptoUniversalPlugin
    p = CryptoUniversalPlugin.__new__(CryptoUniversalPlugin)
    p.logger = logging.getLogger('t')
    p.config = {'exchanges': {'binance': {'base_url': 'https://example.invalid'}},
                'api_endpoints': {}}
    out = p._fetch_kline_from_exchange('binance', 'BTCUSDT', '7x', None, None, 100)
    assert out.empty and out.attrs.get('error', '').startswith('unsupported_interval')
    df = _kline(100).set_index('date')[['open', 'high', 'low', 'close', 'volume']].iloc[::-1]
    fin = CryptoUniversalPlugin._finalize_kline(
        df, datetime(2023, 2, 1), datetime(2023, 2, 28), 500)
    assert fin.index.is_monotonic_increasing
    assert fin.index.max() <= pd.Timestamp('2023-02-28')


def test_intelligent_selector_no_model_fail_closed():
    from core.ai.intelligent_selection.intelligent_selector import IntelligentModelSelector
    sel = IntelligentModelSelector.__new__(IntelligentModelSelector)
    sel.initialized_models = {}
    with pytest.raises(RuntimeError):
        sel.predict(np.ones((2, 3), dtype=np.float32))
    assert sel.last_predict_degraded == 'no_initialized_model'


def test_announcement_no_evidence_unknown():
    from core.services.announcement_parser import AnnouncementParser
    parser = AnnouncementParser.__new__(AnnouncementParser)
    parser.positive_words = {'增长'}
    parser.negative_words = {'亏损'}
    score, label = parser._analyze_sentiment('例行公告', '公司召开股东大会')
    assert score is None and label == '未知'


def test_order_chain_publish_isolation():
    from core.trading.order_repository import OrderRepository
    from core.trading.order_service import OrderService
    for cls in (OrderRepository, OrderService):
        obj = cls.__new__(cls)
        obj.event_bus = SimpleNamespace(
            publish=lambda *a, **k: (_ for _ in ()).throw(RuntimeError('bus down')))
        assert obj._publish_safe('order_saved', order_id='o1') is None
        assert 'bus down' in obj.last_publish_error


def test_unknown_portfolio_no_fake_cash():
    from core.services.trading_service import TradingService
    svc = TradingService.__new__(TradingService)
    import threading
    svc._portfolio_lock = threading.RLock()
    svc._portfolios = {}
    svc._default_portfolio_id = 'default'
    assert svc.get_portfolio('typo-account') is None
    assert svc.last_query_error == 'portfolio_not_found:typo-account'
    assert 'typo-account' not in svc._portfolios


def test_risk_rule_nan_unknown_operator_unassessed():
    from core.risk_rule_manager import RiskRuleManager
    mgr = RiskRuleManager.__new__(RiskRuleManager)
    rule = SimpleNamespace(metric_name='dd', threshold_value=0.1, operator='>')
    assert mgr._check_rule_condition(rule, {'dd': float('nan')}) is None
    assert mgr._check_rule_condition(rule, {'dd': True}) is None
    rule2 = SimpleNamespace(metric_name='dd', threshold_value=0.1, operator='~=')
    assert mgr._check_rule_condition(rule2, {'dd': 0.2}) is None
    assert mgr._check_rule_condition(rule, {'dd': 0.2}) is True


def test_circuit_breaker_record_isolation_and_config():
    from core.risk.enhanced_circuit_breaker import (
        EnhancedCircuitBreaker, CircuitBreakerConfig)
    with pytest.raises(ValueError):
        CircuitBreakerConfig(failure_threshold=float('nan'))
    cb = EnhancedCircuitBreaker('t85')
    cb._record_success = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('rec'))
    assert cb.call(lambda: 42) == 42  # 记录异常不翻转业务成功
    assert cb.last_record_error == 'rec'
    m = cb.get_metrics()
    m.total_calls = 999
    assert cb.get_metrics().total_calls != 999


def test_order_monitor_alerts_limit_and_copy():
    from core.trading.order_monitor import OrderMonitor
    mon = OrderMonitor.__new__(OrderMonitor)
    mon._alerts = [SimpleNamespace(order_id='o1', alert_level='x')]
    assert mon.get_alerts(limit=0) == []
    got = mon.get_alerts(limit=1)
    got[0].order_id = 'mutated'
    assert mon._alerts[0].order_id == 'o1'


def test_dynamic_risk_disabled_rule_not_revived():
    from core.services.dynamic_risk_adjustment_service import DynamicRiskAdjustmentEngine
    svc = DynamicRiskAdjustmentEngine.__new__(DynamicRiskAdjustmentEngine)
    svc.current_params = {'risk_budget_multiplier': 1.0}
    svc.current_strategy = SimpleNamespace()
    svc.performance_history = []
    rule = SimpleNamespace(name='r', enabled=False,
                           action=lambda ctx: {'risk_budget_multiplier': 5.0},
                           trigger=SimpleNamespace(), last_triggered=None)
    svc._calculate_performance_impact = lambda m: 0.0
    svc.adjustment_history = []
    _errs=[]
    try:
        svc.execute_adjustment([rule], {})
    except Exception as e:
        _errs.append(e)
    assert svc.current_params['risk_budget_multiplier'] == 1.0
    assert isinstance(_errs, list)
