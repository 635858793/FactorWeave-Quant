"""iter178 behavior regressions."""
import asyncio
from datetime import datetime, timedelta

import pandas as pd
import pytest


def test_ctp_config_deepcopy_and_setter_guard():
    from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
    from core.trading.interfaces.ctp_config import CTPConfig
    cfg = CTPConfig(broker_id='b1', investor_id='i1', use_simulation=True)
    itf = CTPTradingInterface(config=cfg)
    cfg.use_simulation = False
    cfg.broker_id = 'evil'
    assert itf.use_simulation is True
    assert itf.broker_id == 'b1'
    itf._logged_in = True
    with pytest.raises(ValueError):
        itf.broker_id = 'b2'
    with pytest.raises(ValueError):
        itf.trade_front = 'tcp://evil'


def test_signals_time_axis_and_prob_sum():
    from signals.signal_generation import generate_enhanced_trading_signals
    df = pd.DataFrame({
        'date': pd.to_datetime(['2099-01-03', '2099-01-02', '2099-01-01']),
        'predictions': [1, 1, 1], 'buy_prob': [0.9] * 3, 'sell_prob': [0.9] * 3})
    with pytest.raises(ValueError):
        generate_enhanced_trading_signals(df)
    df2 = pd.DataFrame({
        'date': pd.to_datetime(['2026-01-01', '2026-01-02']),
        'buy_prob': [0.9, 0.9], 'sell_prob': [0.9, 0.9]})
    with pytest.raises(ValueError):
        generate_enhanced_trading_signals(df2)
    df3 = pd.DataFrame({
        'date': pd.to_datetime(['2026-01-01', '2026-01-02', '2026-01-03']),
        'buy_prob': [0.9, 0.9, 0.9], 'sell_prob': [0.05, 0.05, 0.05]})
    out = generate_enhanced_trading_signals(df3)
    assert 'signal' in out.columns


def test_trading_signal_position_validation():
    from core.trading_engine import TradingSignal, Position, PositionType
    from analysis.pattern_base import SignalType
    with pytest.raises(ValueError):
        TradingSignal(symbol='600000.SH', signal_type=SignalType.BUY,
                      timestamp=datetime.now(), price=10.0, volume=1,
                      asset_type='stock_a')
    with pytest.raises(ValueError):
        TradingSignal(symbol='', signal_type=SignalType.BUY,
                      timestamp=datetime.now(), price=float('nan'), volume=-1,
                      confidence=9)
    with pytest.raises(ValueError):
        Position(symbol='600000.SH', position_type=PositionType.LONG,
                 quantity=-5, avg_price=float('nan'))
    pos = Position(symbol='600000.SH', position_type=PositionType.LONG,
                   quantity=100, avg_price=10.0)
    assert pos.market_value is None


def test_kline_validation_object_bool():
    from plugins.data_sources.crypto._kline_validation import validate_kline_df
    idx = pd.to_datetime(['2026-01-01', '2026-01-02'])
    df = pd.DataFrame({'open': [100.0, True], 'high': [101.0, 101.0],
                       'low': [99.0, 99.0], 'close': [100.0, 100.0],
                       'volume': [10.0, True]}, index=idx)
    out = validate_kline_df(df)
    assert out.empty and out.attrs.get('error')


def test_announcement_loss_sign_and_batch_identity():
    from core.services.announcement_parser import AnnouncementParser
    p = AnnouncementParser()
    r = p.parse_announcement('业绩公告', '公司净利润亏损5亿元，同比下降10%，盈利承压')
    assert r.key_metrics.get('净利润') == -5e8
    assert r.key_metrics.get('同比增长率') == -10.0
    assert r.confidence_score < 1.0
    assert r.confidence_calibrated is False
    batch = p.batch_parse_announcements([
        {'id': 'a1', 'symbol': '600000.SH', 'title': '业绩公告', 'content': '净利润10亿元'},
        {'id': 'a2', 'symbol': '000001.SZ', 'title': None, 'content': 'x'},
    ])
    assert len(batch) == 2
    assert batch[0].source_id == 'a1' and batch[0].source_symbol == '600000.SH'
    assert batch[1].source_id == 'a2' and batch[1].parse_error


def test_continuous_learning_assessed_strict():
    from core.ai.continuous_learning_manager import ModelMetrics, ModelVersionManager
    m = ModelMetrics(model_id='m', version='1', accuracy=0.99, precision=0.9,
                     recall=0.9, f1_score=0.9, auc_score=True, mse=float('nan'),
                     assessed='false')
    from core.ai.continuous_learning_manager import ModelVersion
    v = ModelVersion(model_id='m', version='1', file_path='x', metrics=m)
    assert ModelVersionManager._metrics_valid(v) is False


def test_user_behavior_strict_and_mixed():
    from core.ai.user_behavior_learner import UserAction, ActionType, BehaviorAnalyzer
    with pytest.raises(ValueError):
        UserAction(user_id='u1', session_id='s', action_type=ActionType.LOGIN,
                   timestamp=datetime.now() + timedelta(days=365), success='false')
    a1 = UserAction(user_id='u1', session_id='s', action_type=ActionType.LOGIN,
                    timestamp=datetime.now(), success=True)
    a2 = UserAction(user_id='u2', session_id='s', action_type=ActionType.LOGIN,
                    timestamp=datetime.now(), success=True)
    out = BehaviorAnalyzer().analyze_user_behavior([a1, a2])
    assert out['assessed'] is False and out['error'] == 'mixed_user_ids'


def test_distributed_bridge_caps_and_health_key():
    from core.services.distributed_http_bridge import DistributedHTTPBridge
    b = DistributedHTTPBridge.__new__(DistributedHTTPBridge)
    b._closed = False
    b.available_nodes = {}
    b.node_health_cache = {}
    b._health_fetched_at = {}
    assert b.add_node('a@b', '10.0.0.2', 8000) is True
    b.node_health_cache['3:a@b@10.0.0.2:8000'] = object()
    b._health_fetched_at['3:a@b@10.0.0.2:8000'] = 0.0
    b._invalidate_health('a')
    assert '3:a@b@10.0.0.2:8000' in b.node_health_cache
    b.remove_node('a@b')
    assert b.node_health_cache == {}


def test_strategy_factory_dispose_failure_keeps():
    from core.strategy.strategy_factory import StrategyFactory

    class Bad:
        def dispose(self):
            raise RuntimeError('boom')

    class BadFalse:
        def dispose(self):
            return False

        def cleanup(self):
            return True

    assert StrategyFactory._dispose_instance(Bad()) is False
    assert StrategyFactory._dispose_instance(BadFalse()) is True
    assert StrategyFactory._dispose_instance(object()) is True


def test_circuit_breaker_handler_validation():
    from core.risk.enhanced_circuit_breaker import EnhancedCircuitBreaker, DegradationLevel
    cb = EnhancedCircuitBreaker.__new__(EnhancedCircuitBreaker)
    cb.degradation_handlers = {}
    cb.state_change_callbacks = []
    cb.failure_callbacks = []
    import logging
    cb.logger = logging.getLogger('t')
    with pytest.raises(TypeError):
        cb.register_degradation_handler('severe', lambda: 1)
    assert cb.degradation_handlers == {}
    with pytest.raises(TypeError):
        cb.register_degradation_handler(DegradationLevel.SEVERE, 'not-callable')
    assert cb.add_failure_callback('x') is False


def test_data_quality_trends_domain():
    from core.risk.data_quality_monitor import DataQualityMonitor
    mon = DataQualityMonitor.__new__(DataQualityMonitor)
    mon.quality_history = {'kline': []}
    assert mon.get_quality_trends('kline_typo', days=7).get('degraded') is True
    assert mon.get_quality_trends('kline', days=10 ** 12).get('degraded') is True


def test_base_service_config_and_ttl():
    from core.services.base_service import ConfigurableService, CacheableService
    svc = ConfigurableService(config={'enabled': True})
    with pytest.raises(ValueError):
        svc.update_config({'enabeld': False})
    svc.update_config({'enabled': False})
    assert svc.config['enabled'] is False
    cs = CacheableService.__new__(CacheableService)
    cs._disposed = False
    cs._unified_cache = None
    cs._namespace = 't'
    with pytest.raises(ValueError):
        cs.put_to_cache('k', 1, ttl='garbage')
    with pytest.raises(ValueError):
        cs.put_to_cache('k', 1, ttl=False)


def test_distributed_default_symbol_rejected():
    from distributed_node.task_executor import TaskExecutor
    ex = TaskExecutor.__new__(TaskExecutor)
    out = asyncio.run(ex._execute_analysis('t1', {}))
    assert out['status'] == 'failed'
    out2 = asyncio.run(ex._execute_backtest('t2', {'stock_code': '600000', 'symbol': '000001'}))
    assert out2['status'] == 'failed'


def test_gui_dead_methods_exist():
    import ast
    for path, cls, methods in [
        ('gui/widgets/log_widget.py', 'LogWidget',
         {'refresh_popup', '_get_popup_filtered_logs_html', '_move_cursor_to_end'}),
        ('gui/widgets/analysis_widget.py', None, {'_update_pattern_filter_options'}),
        ('gui/widgets/chart_widget.py', None, {'update_canvas'}),
        ('gui/widgets/analysis_tabs/sector_flow_tab_pro.py', None,
         {'_process_stock_data_to_sector_monitor'}),
    ]:
        tree = ast.parse(open(path, encoding='utf-8').read())
        defined = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        assert methods <= defined, (path, methods - defined)
    # log methods must be inside class, not module level
    tree = ast.parse(open('gui/widgets/log_widget.py', encoding='utf-8').read())
    module_defs = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    assert 'refresh_popup' not in module_defs
