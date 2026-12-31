# 迭代86回归: 事件发布、报单未知、风控NaN、活引用、禁用复活、质量假满分
import math
from datetime import datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest


def test_publish_safe_actually_delivers():
    from core.events.event_bus import EventBus
    from core.trading.account_manager import AccountManager
    mgr = AccountManager.__new__(AccountManager)
    mgr.event_bus = EventBus()
    seen = []
    mgr.event_bus.subscribe('account_created', lambda e: seen.append(e))
    receipt = mgr._publish_safe('account_created', account_id='a1')
    assert receipt['published'] and receipt['handled'] == 1
    assert len(seen) == 1  # 自递归修复: 事件真送达


def test_validator_config_nan_rejected_atomic():
    from core.trading.order_validator import OrderValidator
    v = OrderValidator.__new__(OrderValidator)
    v._config = v._load_config()
    before = dict(v._config)
    assert v.update_config({'max_position_ratio': float('nan')}) is False
    assert v._config == before
    assert v.update_config({'unknown_key': 1}) is False
    assert v.update_config({'max_order_quantity': 5000}) is True
    assert v._config['max_order_quantity'] == 5000


def test_confirmation_config_nan_rejected():
    from core.services.trading_confirmation_service import TradingConfirmationService
    from decimal import Decimal
    s = TradingConfirmationService.__new__(TradingConfirmationService)
    s._config = {'max_order_amount': Decimal('100000'),
                 'max_single_position_ratio': Decimal('0.2'),
                 'min_cash_ratio': Decimal('0.05'),
                 'enable_risk_check': True, 'enable_position_limit': True}
    assert s.update_config({'max_single_position_ratio': float('nan')}) is False
    assert s._config['max_single_position_ratio'] == Decimal('0.2')
    assert s.update_config({'max_single_position_ratio': 0.3}) is True


def test_udm_enabled_string_false_refused():
    from core.services.unified_data_manager import UnifiedDataManager
    m = UnifiedDataManager.__new__(UnifiedDataManager)
    m._registered_data_sources = {}
    m.tet_pipeline = SimpleNamespace(router=SimpleNamespace(
        register_data_source=lambda *a: True), _adapters={})
    adapter = SimpleNamespace(plugin=SimpleNamespace(enabled='false'))
    assert m.register_data_source_plugin('p1', adapter) is False
    adapter2 = SimpleNamespace(plugin=SimpleNamespace(enabled=None))
    assert m.register_data_source_plugin('p2', adapter2) is False
    adapter3 = SimpleNamespace(plugin=SimpleNamespace(enabled=True))
    assert m.register_data_source_plugin('p3', adapter3) is True


def test_plugin_service_metadata_live_isolated():
    from core.services.plugin_service import PluginService, PluginLifecycle
    s = PluginService.__new__(PluginService)
    meta = SimpleNamespace(state=PluginLifecycle.FAILED, name='x')
    s._plugins = {'p1': meta}
    got = s.get_plugin_metadata('p1')
    got.state = PluginLifecycle.INITIALIZED
    assert s._plugins['p1'].state == PluginLifecycle.FAILED  # 终态不被外部复活
    s._plugin_instances = {'p1': object()}
    snap = s.get_plugins_from_manager()
    snap.clear()
    assert 'p1' in s._plugin_instances


def test_strategy_clone_disabled_and_config_isolated():
    from core.services.strategy_service import StrategyService, StrategyConfig
    import threading
    s = StrategyService.__new__(StrategyService)
    s._strategy_configs = {}
    s._config_lock = threading.RLock()
    cfg = StrategyConfig(strategy_id='s1', plugin_type='ma',
                         parameters={'n': [1]}, metadata={'owner_id': 'u1'},
                         enabled=True)
    s._strategy_configs[('u1', 's1')] = cfg
    got = s.get_strategy_config('s1', owner_id='u1')
    got.enabled = False
    got.parameters['n'].append(99)
    assert cfg.enabled is True and cfg.parameters['n'] == [1]
    # 克隆落内存路径需持久化桩: 直接验克隆构造默认禁用
    s._persist_strategy_configs = lambda *a, **k: True
    ok = s._clone_strategy_config_locked('s1', 's2', 'u1')
    assert ok is True
    assert s._strategy_configs[('u1', 's2')].enabled is False


def test_quality_nan_not_full_marks():
    from core.services.enhanced_data_quality_monitor import EnhancedDataQualityMonitor
    m = EnhancedDataQualityMonitor.__new__(EnhancedDataQualityMonitor)
    df = pd.DataFrame({'price': [float('nan')] * 20, 'volume': [100] * 20,
                       'trade_date': [datetime.now()] * 20})
    acc = m._calculate_accuracy(df, 'test', 'realtime_quote')
    assert acc is not None and acc < 1.0
    val = m._calculate_validity(df, 'realtime_quote')
    assert val is not None and val < 1.0
    future = pd.DataFrame({'trade_date': [datetime.now() + timedelta(days=30)]})
    assert m._calculate_timeliness(future, 'realtime_quote') is None


def test_sentiment_nan_confidence_not_full():
    from plugins.sentiment_data_sources.base_sentiment_plugin import BaseSentimentPlugin
    from plugins.sentiment_data_sources.config_base import validate_number_range
    ok, _ = validate_number_range(float('nan'), 0, 1)
    assert ok is False
    ok, _ = validate_number_range(True, 0, 1)
    assert ok is False


def test_ai_selection_criteria_nan_rejected():
    from core.services.ai_selection_integration_service import (
        AISelectionIntegrationService, StockSelectionCriteria)
    s = AISelectionIntegrationService.__new__(AISelectionIntegrationService)
    with pytest.raises(ValueError):
        s._validate_selection_criteria(StockSelectionCriteria(max_stocks=float('nan')))
    with pytest.raises(ValueError):
        s._validate_selection_criteria(
            StockSelectionCriteria(technical_indicators={'技术指标': float('inf')}))
    # Inf 基本面不给满分
    assert AISelectionIntegrationService._finite_or_zero(float('inf')) == 0.0
    assert AISelectionIntegrationService._finite_or_zero(True) == 0.0
    w = s._calculate_weights(['A', 'B'], {'A': float('inf'), 'B': 10.0},
                             StockSelectionCriteria())
    assert w['A'] == 0.0 and w['B'] == 1.0


def test_macro_confidence_missing_none():
    from core.services.macro_economic_data_manager import (
        MacroEconomicDataManager, EconomicIndicatorType)
    m = MacroEconomicDataManager.__new__(MacroEconomicDataManager)
    inds = m._convert_to_indicators(
        [{'value': 2.5, 'period': '2026-01'}],
        list(EconomicIndicatorType)[0], 'CN')
    assert len(inds) == 1 and inds[0].confidence_level is None
    bad = m._convert_to_indicators(
        [{'value': float('inf'), 'period': '2026-01'}],
        list(EconomicIndicatorType)[0], 'CN')
    assert bad == []


def test_ai_stock_selector_degraded_and_unknown_criteria():
    from core.services.ai_stock_selector_service import AIStockSelector
    sel = AIStockSelector(model_type='unknown_type')
    assert sel.degraded is True
    df = pd.DataFrame({'code': ['600519'], 'pe': [10.0]})
    with pytest.raises(ValueError):
        sel.select_stocks(df, {'bogus_criteria': 1})
    assert '无模型解释' in sel.explain_selection('600519') or \
        '降级' in sel.explain_selection('600519') or \
        'degraded' in sel.explain_selection('600519')


def test_parameter_range_nan_rejected_and_objective_inf():
    from core.strategy.parameter_manager import ParameterRange
    with pytest.raises(ValueError):
        ParameterRange(min_value=float('nan'), max_value=1.0).generate_values(5)
    from core.strategy.base_strategy import StrategyParameter
    p = StrategyParameter(name='n', value=1.0, param_type=float,
                          min_value=float('nan'))
    assert p.validate(1.0) is False
