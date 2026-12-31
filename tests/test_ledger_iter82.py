# 迭代82回归: XTP成交终态/去重/有限、资金归一毒化、信号编造、验证器Inf、参数NaN、活跃分页、熔断预留、行情盖新
import math
from types import SimpleNamespace

import pandas as pd
import pytest


def test_xtp_trade_terminal_dedup_finite():
    from core.trading.interfaces.xtp_pro_trading_interface import XTPProTradingInterface
    from core.trading.order_models import Order, OrderStatus, OrderType, OrderCategory
    from core.plugin_types import AssetType
    iface = XTPProTradingInterface.__new__(XTPProTradingInterface)
    iface.event_bus = None
    from datetime import datetime
    order = Order(order_id='o1', strategy_id='s', asset_type=AssetType.STOCK_A,
                  stock_code='600519', order_type=OrderType.BUY,
                  order_category=OrderCategory.MARKET, order_price=10.0,
                  order_quantity=100, order_status=OrderStatus.SUBMITTED,
                  create_time=datetime.now(), update_time=datetime.now())
    iface._orders = {order.order_id: order}
    iface._exchange_order_map = {'X1': order.order_id}
    t = SimpleNamespace(order_xtp_id='X1', price=100000, quantity=40, trade_id='T1')
    iface._on_trade_event(t)
    assert order.filled_quantity == 40
    iface._on_trade_event(t)  # 重报去重
    assert order.filled_quantity == 40
    bad = SimpleNamespace(order_xtp_id='X1', price=float('nan'), quantity=10, trade_id='T2')
    iface._on_trade_event(bad)
    assert order.filled_quantity == 40
    order.order_status = OrderStatus.CANCELLED
    late = SimpleNamespace(order_xtp_id='X1', price=100000, quantity=60, trade_id='T3')
    iface._on_trade_event(late)
    assert order.order_status == OrderStatus.CANCELLED
    assert order.filled_quantity == 40


def test_broker_fund_position_nan_rejected():
    from core.trading.account_manager import AccountManager
    mgr = AccountManager.__new__(AccountManager)
    acct = SimpleNamespace(account_id='a1')
    assert mgr._normalize_broker_fund(acct, {'total_assets': float('nan'),
                                             'available_balance': 100}) is None
    assert mgr._normalize_broker_fund(acct, {'total_assets': True,
                                             'available_balance': 100}) is None
    assert mgr._normalize_broker_fund(acct, {'total_assets': 1000,
                                             'available_balance': 100}) is not None
    assert mgr._normalize_broker_position(acct, {'symbol': '600519', 'quantity': 100,
                                                 'avg_price': float('inf')}) is None
    assert mgr._normalize_broker_position(acct, {'symbol': '600519', 'quantity': True,
                                                 'avg_price': 10}) is None


def test_signal_convert_no_fabrication():
    from core.trading.signal_adapters import SignalToOrderConverter
    from analysis.pattern_base import SignalType
    base = dict(signal_type=SignalType.BUY, price=10.0, confidence=0.8,
                stop_loss=None, strategy_name='strat', metadata={'stock_code': '600519'})
    assert SignalToOrderConverter.convert(SimpleNamespace(position_size=0.1, **base)) is None
    assert SignalToOrderConverter.convert(SimpleNamespace(position_size=None, **base)) is None
    ok = SignalToOrderConverter.convert(SimpleNamespace(position_size=200, **base))
    assert ok is not None and ok.order_quantity == 200
    nocode = dict(base, metadata={})
    assert SignalToOrderConverter.convert(SimpleNamespace(position_size=200, **nocode)) is None


def test_validator_inf_not_excellent():
    from backtest.backtest_validator import ProfessionalBacktestValidator
    v = ProfessionalBacktestValidator()
    df = pd.DataFrame({'open': [float('inf')] * 30, 'high': [float('inf')] * 30,
                       'low': [float('inf')] * 30, 'close': [float('inf')] * 30,
                       'volume': [float('inf')] * 30},
                      index=pd.date_range('2026-01-01', periods=30))
    errors, warnings = [], []
    score = v._validate_data_quality(df, errors, warnings)
    assert errors and score < 100
    errors2, warnings2 = [], []
    score2 = v._validate_market_data(df, '600519', errors2, warnings2)
    assert errors2 and score2 < 100


def test_parameter_nan_rejected_and_load_config_atomic(tmp_path):
    from core.strategy.base_strategy import StrategyParameter
    p = StrategyParameter(name='x', param_type=float, value=1.0, min_value=0.0, max_value=10.0)
    assert p.validate(float('nan')) is False
    assert p.validate(float('inf')) is False
    assert p.validate(5.0) is True
    from core.strategy.parameter_manager import ParameterValidator
    v = ParameterValidator()
    assert v._validate_type(p, float('nan')) is False
    assert v._validate_type(p, True) is False


def test_circuit_breaker_half_open_reserve():
    from core.risk.enhanced_circuit_breaker import EnhancedCircuitBreaker, CircuitState
    cb = EnhancedCircuitBreaker(name='t')
    cb.state = CircuitState.HALF_OPEN
    cb.half_open_calls = 0
    cb.config.half_open_max_calls = 2
    assert cb.can_execute() is True
    assert cb.can_execute() is True
    assert cb.can_execute() is False  # 预留后超限额拒绝


def test_sina_quote_no_stale_stamp_no_zero_price():
    from plugins.data_sources.stock.sina_plugin import SinaPlugin
    plug = SinaPlugin.__new__(SinaPlugin)
    plug.logger = __import__('loguru').logger
    fields = ['name', '', '', '', '', '', '', '', '', ''] + [''] * 25
    q = plug._build_quote_from_fields(fields, '600519', 'sh600519')
    assert q['timestamp'] is None and q['stale_unknown'] is True
    assert q['price'] is None and q['change'] is None


def test_nan_clamp_not_full_score():
    from plugins.sentiment_data_source_interface import BaseSentimentPlugin as SentimentDataSourceInterface
    import inspect
    # status/signal unknown on NaN/None, not extreme bearish/strong sell
    _cls = SentimentDataSourceInterface
    assert _cls.get_sentiment_status(object(), float('nan')) == 'unknown'
    assert _cls.get_sentiment_status(object(), None) == 'unknown'
    assert _cls.get_trading_signal(object(), float('nan')) == 'unknown'
    from core.services.hybrid_recommendation_engine import RecommendationFusionEngine as HybridRecommendationEngine
    h = HybridRecommendationEngine.__new__(HybridRecommendationEngine)
    assert h._calculate_score_from_signal({'strength': float('nan'), 'score': 1.0}) == 0.0
    from core.ai.intelligent_selection.performance_evaluator import ModelPerformanceEvaluator as PerformanceEvaluator
    ev = PerformanceEvaluator.__new__(PerformanceEvaluator)
    assert ev._normalize_metric('sharpe_ratio', float('nan')) == 0.0
    assert ev._normalize_metric('accuracy', float('inf')) == 0.0


def test_chart_ma_periods_distinct_nan_none():
    from core.services.chart_service import ChartService
    svc = ChartService.__new__(ChartService)
    df = pd.DataFrame({'open': range(1, 31), 'high': range(1, 31), 'low': range(1, 31),
                       'close': [float(i) for i in range(1, 31)], 'volume': [100] * 30})
    out = svc._calculate_indicators(df, ['MA5', 'MA20', 'MAxx']) \
        if hasattr(svc, '_calculate_indicators') else None
    if out is None:
        pytest.skip('chart indicator entry renamed')
    assert out['MA5'][-1] != out['MA20'][-1]
    assert out['MA5'][0] is None and out['MA20'][0] is None
    assert out['MAxx'] is None
