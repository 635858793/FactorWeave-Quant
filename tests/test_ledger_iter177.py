"""迭代177回归:交易引擎回执/选股模板/市场环境/合规订阅/信号身份/未来列泄漏/
分布式回执/实时引擎终态/API状态遮盖/资金砖化/参数评估"""
import math

import numpy as np
import pandas as pd
import pytest


def test_future_suffix_columns_not_features():
    from data.data_preprocessing import _is_future_col, create_features_targets
    for c in ('close_future_5', 'label_next', 'future_return', 'x_target', 'y_true'):
        assert _is_future_col(c), c
    assert not _is_future_col('close')
    assert not _is_future_col('volume_ma5')


def test_preprocess_future_and_bool_rejected():
    from data.data_preprocessing import preprocess_data
    idx = pd.date_range('2099-01-01', periods=3, freq='D')
    df = pd.DataFrame({'open': [1.0, 2, 3], 'high': [1.0, 2, 3],
                       'low': [1.0, 2, 3], 'close': [1.0, 2, 3],
                       'volume': [1.0, 2, 3]}, index=idx)
    with pytest.raises(ValueError):
        preprocess_data(df)
    idx2 = pd.date_range('2024-01-01', periods=3, freq='D')
    df2 = df.copy(); df2.index = idx2; df2['close'] = [True, False, True]
    with pytest.raises(ValueError):
        preprocess_data(df2)


def test_template_path_traversal_rejected(tmp_path, monkeypatch):
    from core.stock_screener import StockScreener
    s = StockScreener.__new__(StockScreener)
    s.template_dir = str(tmp_path)
    assert s.save_strategy('custom', {'a': 1}, template_name='../evil') is False
    assert s.delete_template('../evil') is False
    assert not list(tmp_path.parent.glob('evil*'))
    assert s.save_strategy('custom', {'a': 1}, template_name='ok_name') is True
    assert s.load_strategy('ok_name') == ('custom', {'a': 1})
    assert s.load_strategy('../evil') == (None, None)


def test_limit_prices_unknown_raises():
    from core.quant_rules import limit_prices
    with pytest.raises(ValueError):
        limit_prices('XXXXXX', 10.0)
    with pytest.raises(ValueError):
        limit_prices('600519', float('nan'))


def test_compliance_builtin_override_rejected():
    from core.risk.compliance_audit_logger import ComplianceAuditLogger
    log = ComplianceAuditLogger.__new__(ComplianceAuditLogger)
    log.custom_rules = {}
    with pytest.raises((ValueError, Exception)):
        log.add_custom_rule('data_access_logging', lambda r: [])
    with pytest.raises((ValueError, Exception)):
        log.add_custom_rule('my_rule', 'not-callable')


def test_signal_validation():
    from core.strategy_extensions import Signal, SignalType
    from datetime import datetime
    with pytest.raises((ValueError, Exception)):
        Signal(symbol='', signal_type=SignalType.BUY, strength=0.5,
               price=10.0, timestamp=datetime.now())
    with pytest.raises((ValueError, Exception)):
        Signal(symbol='600519', signal_type=SignalType.BUY, strength=float('inf'),
               price=10.0, timestamp=datetime.now())


def test_distributed_task_result_inner_contradiction():
    from distributed_node.api.models import TaskResult
    with pytest.raises(Exception):
        TaskResult(task_id='t1', status='completed',
                   result={'status': 'pending', 'success': True})
    with pytest.raises(Exception):
        TaskResult(task_id='t1', status='completed',
                   result={'status': 'completed', 'success': 0.0})
    with pytest.raises(Exception):
        TaskResult(task_id='t1', status='completed',
                   result={'status': 'completed', 'success': True, 'degraded': True})
    ok = TaskResult(task_id='t1', status='completed',
                    result={'status': 'completed', 'success': True})
    assert ok.status.value == 'completed'


def test_node_receipt_inner_failed_veto():
    from distributed_node.node_server import _receipt_ok
    assert not _receipt_ok({'status': 'ok', 'success': True,
                            'node': {'node_id': 'n1', 'status': 'failed'}}, 'n1')
    assert not _receipt_ok({'status': 'starting', 'success': True,
                            'node': {'node_id': 'n1', 'status': 'active'}}, 'n1')
    assert _receipt_ok({'status': 'ok', 'success': True,
                        'node': {'node_id': 'n1', 'status': 'active'}}, 'n1')


def test_realtime_engine_disposed_no_resurrect():
    from core.services.realtime_compute_engine import (
        RealtimeComputeEngine, IndicatorConfig, IndicatorType, MAProcessor)
    from core.events.event_bus import EventBus
    eng = RealtimeComputeEngine(EventBus())
    cfg = IndicatorConfig(indicator_type=IndicatorType.MA, symbol='600519',
                          params={'period': 5})
    assert eng.add_indicator('ma1', cfg) is True
    bad = IndicatorConfig(indicator_type=IndicatorType.MA, symbol='600519',
                          params={'period': 5, 'peroid': 9})
    assert eng.add_indicator('ma2', bad) is False
    assert 'ma2' not in eng.indicator_configs
    eng.cleanup()
    assert eng.add_indicator('ma3', cfg) is False
    with pytest.raises(ValueError):
        MAProcessor('600519', period=0)
    with pytest.raises(ValueError):
        MAProcessor('600519', period=True)


def test_realtime_formula_string_repeat_rejected():
    from core.services.realtime_compute_engine import RealtimeComputeEngine
    from core.events.event_bus import EventBus
    eng = RealtimeComputeEngine(EventBus())
    assert eng.create_custom_formula("'x' * 1000000") is None
    eng.cleanup()


def test_hybrid_status_inner_degraded():
    import api_server
    assert api_server._hybrid_status(
        {'status': 'ok', 'degraded': True, 'recommendations': [1]}) == 'degraded'
    assert api_server._hybrid_status(
        {'status': 'ok', 'errors': ['x'], 'recommendations': [1]}) == 'degraded'
    assert api_server._hybrid_status(
        {'status': 'ok', 'recommendations': []}) == 'empty'
    assert api_server._hybrid_status(
        {'status': 'ok', 'recommendations': [1]}) == 'ok'


def test_money_manager_param_error_clears_and_shutdown_terminal():
    from core.money_manager import EnhancedMoneyManager
    mm = EnhancedMoneyManager(params={'bogus_param': 1})
    assert mm.last_param_error
    mm.set_param('max_position', 0.5)
    assert mm.last_param_error  # 未知参数错误不被无关合法设置洗白(iter183)
    mm.shutdown()
    assert mm.calculate_position_size(pd.DataFrame(), 10.0, 9.0, 100000.0) == 0


def test_backtest_validator_missing_params_invalid():
    from backtest.backtest_validator import ProfessionalBacktestValidator
    v = ProfessionalBacktestValidator()
    r = v.validate_backtest_parameters({'initial_capital': 100000})
    assert r.is_valid is False
    assert r.quality_score < 70


def test_negative_cache_ttl_and_discard():
    from core.services.negative_cache import NegativeCache
    c = NegativeCache(default_ttl=10 ** 9)
    assert c.default_ttl == 86400.0
    c.add('1|evil')
    c.discard(1)
    assert '1|evil' in c
    c.discard('1')
    assert '1|evil' not in c


def test_singleton_ensure_zero_not_initialized():
    from core.services.singleton_protection import (
        ensure_single_initialization, InitializationTracker)
    calls = []

    class Svc:
        @ensure_single_initialization('iter177_svc')
        def init(self):
            calls.append(1)
            return 0
    s = Svc()
    assert s.init() == 0
    assert s.init() == 0
    assert len(calls) == 2  # 0不标记已初始化,可重试


def test_user_behavior_out_of_domain_unevaluated():
    from core.ai.user_behavior_learner import UserBehaviorLearner, UserProfile
    learner = UserBehaviorLearner.__new__(UserBehaviorLearner)
    profile = UserProfile.__new__(UserProfile)
    profile.total_actions = 500
    assert learner._calculate_skill_level(
        profile, {'success_rate': 100.0}) is None
    assert learner._calculate_skill_level(
        profile, {'success_rate': 0.9,
                  'error_patterns': {'error_rate': -10.0}}) is None


def test_parameter_grid_validation():
    from backtest.strategy_optimizer import ParameterGrid, OptimizationConfig
    with pytest.raises(ValueError):
        ParameterGrid({'a': {'start': 1, 'end': 5, 'values': [1, 2]}})
    with pytest.raises(ValueError):
        ParameterGrid({'a': {'start': 1.5, 'end': 5}})
    with pytest.raises(ValueError):
        ParameterGrid({'a': {'bogus': 1}})
    with pytest.raises(ValueError):
        ParameterGrid([('a', [1])])
    with pytest.raises(ValueError):
        OptimizationConfig(random_seed=True)
    with pytest.raises(ValueError):
        ParameterGrid({'a': [1, 1.0]}).generate()


def test_resource_cache_key_type_and_deepcopy_failure():
    from backtest.resource_manager import SmartDataManager
    m = SmartDataManager()
    assert m.cache_data('k', {'a': [1]}) is True
    assert m.cache_data(1, {'b': 2}) is False
    assert m.cache_data(True, {'b': 2}) is False
    assert m.get_cached_data('k') == {'a': [1]}

    class Uncopyable:
        def __deepcopy__(self, memo):
            raise RuntimeError('no copy')
    assert m.cache_data('k', Uncopyable()) is False
    assert m.get_cached_data('k') == {'a': [1]}  # 旧缓存不被失败淘汰


def test_data_quality_monitor_nan_score_and_alias():
    from core.risk.data_quality_monitor import DataQualityMonitor
    mon = DataQualityMonitor.__new__(DataQualityMonitor)
    assert mon._calculate_overall_score(
        {'completeness': float('nan'), 'accuracy': 1.0}) == 0.0
    mon.quality_history = {'kline': []}
    trends = mon.get_quality_trends(data_type='historical_kline')
    assert 'kline' in trends
