"""迭代107回归: 实盘判定未知fail-closed/反序列化拒绝编造/插件参数上限/
依赖环显式/单例失败不标记/指标活引用/行为空分析未评估/解释降级标注/
日志脱敏/节点模型未知不补零/预处理因果钳制。GUI仅py_compile未真跑。"""
import math
from types import SimpleNamespace

import pytest


def _validator(executor=None, container=None):
    from core.trading.order_validator import OrderValidator
    v = OrderValidator.__new__(OrderValidator)
    v._config = {}
    v.service_container = container
    v._executor_ref = executor
    return v


def test_is_live_unknown_mode_fail_closed():
    req = SimpleNamespace(metadata={})
    assert _validator(SimpleNamespace(get_trading_mode=lambda: 'weird'))._is_live(req) is True
    assert _validator(SimpleNamespace(get_trading_mode=lambda: 'paper'))._is_live(req) is False
    def boom():
        raise RuntimeError('x')
    assert _validator(SimpleNamespace(get_trading_mode=boom))._is_live(req) is True
    bad_container = SimpleNamespace(try_resolve=boom)
    assert _validator(None, bad_container)._is_live(req) is True
    assert _validator(None, None)._is_live(req) is False


def test_position_from_dict_rejects_missing_price():
    from core.trading.account_models import Position
    base = dict(position_id='p1', account_id='a1', asset_type='stock_a',
                stock_code='600519', stock_name='x', side='long', quantity=100,
                available_quantity=100, open_price=10.0, current_price=10.0,
                market_value=1000.0, cost_price=10.0, cost_value=1000.0,
                profit_loss=0.0, profit_loss_ratio=0.0,
                open_time='2026-01-01T09:30:00', update_time='2026-01-01T09:30:00')
    assert Position.from_dict(dict(base)).quantity == 100
    bad = dict(base); del bad['cost_price']
    with pytest.raises((ValueError, KeyError)):
        Position.from_dict(bad)
    zero = dict(base, cost_price=0.0)
    with pytest.raises(ValueError):
        Position.from_dict(zero)


def test_account_from_dict_rejects_missing_owner():
    from core.trading.account_models import Account
    base = dict(account_id='a1', account_name='x', account_type='stock',
                status='active', balance=1.0, available_balance=1.0,
                frozen_balance=0.0, market_value=0.0, total_assets=1.0,
                profit_loss=0.0, profit_loss_ratio=0.0, maintenance_margin=0.0,
                create_time='2026-01-01T09:30:00', update_time='2026-01-01T09:30:00',
                user_id='u1', risk_level='normal', trading_interface_type='mock')
    assert Account.from_dict(dict(base)).user_id == 'u1'
    bad = dict(base); del bad['user_id']
    with pytest.raises(ValueError):
        Account.from_dict(bad)


def test_node_health_unknown_not_zero_and_registration_caps():
    from distributed_node.api.models import NodeHealth, NodeRegistration
    h = NodeHealth(node_id='n1', node_name='w')
    assert h.cpu_percent is None and h.active_tasks is None
    with pytest.raises(Exception):
        NodeRegistration(node_id='n', node_name='w', host='h', port=70000)
    with pytest.raises(Exception):
        NodeRegistration(node_id='n', node_name='w', host='h', port=80, max_workers=0)


def test_macd_rsi_param_caps_and_unknown():
    from plugins.indicators.macd_indicator import MACDIndicatorPlugin
    from plugins.indicators.rsi_indicator import RSIIndicatorPlugin
    m = MACDIndicatorPlugin()
    assert m.validate_config({'fast_period': 12, 'slow_period': 26, 'signal_period': 0}) is False
    assert m.validate_config({'fast_period': True, 'slow_period': 26, 'signal_period': 9}) is False
    assert m.validate_config({'fast_period': 12, 'slow_period': 26, 'signal_period': 9, 'x': 1}) is False
    r = RSIIndicatorPlugin()
    assert r.validate_config({'period': 14, 'overbought_level': float('nan'), 'oversold_level': 30}) is False
    assert r.initialize({}) is True
    import pandas as pd
    df = pd.DataFrame({'close': [float(i) for i in range(1, 40)]})
    out = r.calculate(df, overbought_level=60.0)
    assert 'signal' in out
    with pytest.raises(ValueError):
        r.calculate(df, period=1000)


def test_dependency_cycle_explicit():
    import threading
    from core.services.dependency_resolver import DependencyResolver, ServiceNode
    r = DependencyResolver.__new__(DependencyResolver)
    r._lock = threading.RLock()
    class A: pass
    class B: pass
    r._dependency_graph = {
        A: ServiceNode(A, 'A', {B}, {B}),
        B: ServiceNode(B, 'B', {A}, {A}),
    }
    with pytest.raises(ValueError):
        r.get_initialization_order()


def test_singleton_failure_not_marked():
    from core.services.singleton_protection import (
        InitializationTracker, ensure_single_initialization)
    InitializationTracker.reset_component('iter107_comp')
    calls = []
    @ensure_single_initialization('iter107_comp')
    def init():
        calls.append(1)
        return False
    assert init() is False
    assert InitializationTracker.is_initialized('iter107_comp') is False
    assert init() is False and len(calls) == 2
    InitializationTracker.reset_component('iter107_comp')


def test_metrics_deepcopy():
    from core.services.metrics_base import MetricsBase
    from dataclasses import dataclass, field
    @dataclass
    class M(MetricsBase):
        nested: dict = field(default_factory=lambda: {'a': [1]})
    m = M()
    d = m.to_dict(); d['nested']['a'].append(2)
    assert m.nested == {'a': [1]}
    vals = m.values(); vals[0]['a'].append(3)
    assert m.nested == {'a': [1]}


def test_behavior_empty_analysis_unassessed():
    from core.ai.user_behavior_learner import BehaviorAnalyzer
    assert BehaviorAnalyzer().analyze_user_behavior([])['assessed'] is False


def test_explanation_degradation_labeled_and_bad_confidence():
    from core.services.recommendation_explanation_generator import (
        RecommendationExplanationGenerator)
    g = RecommendationExplanationGenerator.__new__(RecommendationExplanationGenerator)
    g.ai_explainability_service = SimpleNamespace()
    rec = SimpleNamespace(asset_type='stock_a', item_id='600519', score=1.0,
                          confidence=float('nan'), reason='hybrid',
                          description='', stock_data=None)
    text = g.generate_explanation(rec)
    assert '模板解释' in text and '置信度未知' in text


def test_plugin_logger_secret_masked_and_level_strict():
    from loguru import logger
    from plugins.loguru_plugin_logger import PluginLoggerAdapter, SafePluginLogger
    captured = []
    sink = logger.add(lambda msg: captured.append(str(msg)), level='DEBUG')
    try:
        PluginLoggerAdapter('p').config_change('api_key', 'oldsecret', 'newsecret')
    finally:
        logger.remove(sink)
    joined = ''.join(captured)
    assert 'newsecret' not in joined and 'oldsecret' not in joined
    # 未知级别不降级info冒充:内部捕获并以ERROR记录
    captured.clear()
    sink = logger.add(lambda msg: captured.append(str(msg)), level='DEBUG')
    try:
        SafePluginLogger('p').safe_log('bogus_level', 'x')
    finally:
        logger.remove(sink)
    assert any('未知日志级别' in c for c in captured)


def test_preprocessing_unknown_filter_and_causal_clamp():
    import pandas as pd
    from data.data_preprocessing import detect_and_handle_outliers, reduce_noise_with_filtering
    df = pd.DataFrame({'close': [10.0] * 30 + [1000.0]})
    out = detect_and_handle_outliers(df['close'])
    # 因果钳制:末尾极端值被钳,不用全样本统计放行
    assert out.iloc[-1] < 1000.0
    with pytest.raises((ValueError, Exception)):
        reduce_noise_with_filtering(df, method='no_such_method')
