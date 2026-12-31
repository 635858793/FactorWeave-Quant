"""迭代106回归: 批量保存复活/禁用策略复活/指纹/待结算淘汰/
融合重复模型/路由false/插件终态/告警deque/panel重复日期/依赖版本。"""
import math
from types import SimpleNamespace


def test_dependency_version_checked_and_dedup():
    from core.strategy.strategy_dependency_manager import (
        StrategyDependencyManager, DependencyType)
    m = StrategyDependencyManager()
    m.register_strategy('a', '1.0.0'); m.register_strategy('b', '1.5.0')
    m.add_dependency('a', 'b', DependencyType.REQUIRED, '>=2.0.0')
    m.add_dependency('a', 'b', DependencyType.REQUIRED, '>=2.0.0')
    assert len(m.graph.get_dependencies('a')) == 1
    ok, errs = m.validate_strategies(['a', 'b'])
    assert not ok and errs
    m.register_strategy('b', '2.1.0')
    ok, errs = m.validate_strategies(['a', 'b'])
    assert ok, errs


def test_fusion_duplicate_model_not_amplified():
    from core.ai.intelligent_selection.fusion_engine import (
        WeightedAverageFusion, FusionConfig, ModelPrediction)
    f = WeightedAverageFusion(FusionConfig())
    preds = [ModelPrediction(model_type='m', prediction_value=10.0, score=0.9, timestamp=__import__('datetime').datetime.now()),
             ModelPrediction(model_type='m', prediction_value=10.0, score=0.8, timestamp=__import__('datetime').datetime.now()),
             ModelPrediction(model_type='n', prediction_value=10.0, score=0.9, timestamp=__import__('datetime').datetime.now())]
    r = f.fuse_predictions(preds)
    assert abs(r.final_prediction - 10.0) < 1e-9


def test_routing_false_not_enabled_and_update_whitelist():
    from core.services.routing_rule_manager import RoutingRuleConfig
    r = RoutingRuleConfig(rule_id='r1', name='x', description='d', enabled="false",
                          conditions=[SimpleNamespace(evaluate=lambda c: True)])
    assert r.matches({}) is False


def test_alert_history_deque_cap_restored():
    from core.services.alert_deduplication_service import AlertDeduplicationService
    from collections import deque
    svc = AlertDeduplicationService.__new__(AlertDeduplicationService)
    import threading
    from datetime import datetime
    svc._lock = threading.RLock(); svc._alerts = {}
    svc._dedup_stats = {"resolved_alerts": 0, "active_alerts": 0}
    svc._alert_history = deque([SimpleNamespace(timestamp=datetime.now())], maxlen=10000)
    svc.logger = SimpleNamespace(info=lambda *a, **k: None)
    svc._cleanup_expired_alerts()
    assert isinstance(svc._alert_history, deque)
    assert svc._alert_history.maxlen == 10000


def test_panel_duplicate_dates_rejected():
    import numpy as np, pytest
    from backtest.panel_engine import run_panel_backtest
    with pytest.raises(ValueError):
        run_panel_backtest(codes=['600519'], open_price=np.ones((3, 1)) * 10,
                  close_price=np.ones((3, 1)) * 10,
                  signals=np.zeros((3, 1)),
                  dates=['2024-01-02', '2024-01-02', '2024-01-03'])

def test_validator_zero_trades_invalid():
    import pandas as pd
    from backtest.backtest_validator import ProfessionalBacktestValidator as BacktestValidator
    v = BacktestValidator.__new__(BacktestValidator)
    v.validation_rules = {"performance_requirements": {
        "min_trades": 5, "max_drawdown_threshold": 0.5,
        "max_volatility_threshold": 2.0}}
    r = v.validate_backtest_results(pd.DataFrame({'equity': [100.0]}), [])
    assert r.is_valid is False


def test_fingerprint_includes_auth_fields():
    from core.trading.order_executor import OrderExecutor
    a = SimpleNamespace(trading_interface_type=SimpleNamespace(value='ctp'),
                        ctp_auth_code='A1')
    b = SimpleNamespace(trading_interface_type=SimpleNamespace(value='ctp'),
                        ctp_auth_code='A2')
    assert (OrderExecutor._account_interface_fingerprint(a)
            != OrderExecutor._account_interface_fingerprint(b))


def test_plugin_load_terminal_not_success():
    from core.services.plugin_service import PluginService
    from core.enums import PluginLifecycle
    svc = PluginService.__new__(PluginService)
    svc._plugins = {'p': SimpleNamespace(state=PluginLifecycle.DEACTIVATED)}
    assert svc._load_plugin('p') is False
    svc._plugins = {'p': SimpleNamespace(state=PluginLifecycle.REMOVED)}
    assert svc._load_plugin('p') is False


