"""iter183 行为回归：开仓风控恒拒/持仓串号/质量监控恒死假满分/回执假成功长尾。"""
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_stamp_tax_bad_date_not_silent_low_rate():
    from core.cost_model import CostModel
    cm = CostModel()
    assert cm.stamp_tax_pct_for('2020-01-01') == 0.001
    with pytest.raises(ValueError):
        cm.stamp_tax_pct_for('2020-13-99')


def test_dependency_ghost_strategy_rejected():
    from core.strategy.strategy_dependency_manager import StrategyDependencyManager
    m = StrategyDependencyManager()
    ok, errs = m.validate_strategies(['ghost'])
    assert ok is False and errs
    ok2, order = m.get_execution_order(['ghost'])
    assert 'ghost' not in order


def test_position_exposure_generator_not_zero():
    from core.position_manager import PositionManager, PositionType
    pm = PositionManager.__new__(PositionManager)
    pos = [SimpleNamespace(position_type=PositionType.LONG, quantity=100, current_price=10.0)]
    r = pm.calculate_exposure(iter(pos))
    assert r['assessed'] is True and r['long'] == 1000.0


def test_lifecycle_inner_receipt_strict():
    from core.services.lifecycle_service import _inner_result_status
    for bad in [{'success': 'false'}, {'ok': False}, {'error': 'boom'},
                {'degraded': True}, {}, [], (x for x in [1])]:
        assert _inner_result_status(bad) is not None, bad
    assert _inner_result_status({'success': True}) is None


def test_data_loader_future_timestamp_not_masked():
    from data.data_loader import generate_quality_report, validate_stock_data
    n = 30
    df = pd.DataFrame({
        'date': pd.date_range(end=pd.Timestamp.now().normalize(), periods=n),
        'timestamp': ['2999-01-01'] * n,
        'open': [10.0] * n, 'high': [11.0] * n, 'low': [9.0] * n,
        'close': [10.5] * n, 'volume': [1000] * n})
    assert validate_stock_data(df).is_valid is False
    rep = generate_quality_report(df)
    assert rep['is_valid'] is False or rep['quality_score'] < 100


def test_quality_monitor_good_data_not_zero_and_nan_not_full(tmp_path):
    from core.services.unified_data_quality_monitor import UnifiedDataQualityMonitor
    mon = UnifiedDataQualityMonitor(db_path=str(tmp_path / 'q.db'),
                                    enable_persistence=True,
                                    enable_real_time_monitoring=False)
    n = 30
    good = pd.DataFrame({
        'symbol': ['600000'] * n,
        'date': pd.date_range(end=pd.Timestamp.now().normalize(), periods=n),
        'open': [10.0] * n, 'high': [11.0] * n, 'low': [9.0] * n,
        'close': [10.5] * n, 'volume': [1000] * n})
    rep = mon.check_data_quality(good, 'test', 'kline')
    assert rep.overall_score > 0.5
    bad = good.copy()
    bad[['open', 'high', 'low', 'close']] = np.nan
    rep2 = mon.check_data_quality(bad, 'test', 'kline')
    assert rep2.overall_score < rep.overall_score
    mon.shutdown()
    rep3 = mon.check_data_quality(good, 'test', 'kline')
    assert rep3.overall_score is None  # dispose 后拒绝复活,未评估=None不冒充0分(iter210口径)


def test_money_manager_param_error_not_whitewashed():
    from core.money_manager import EnhancedMoneyManager
    mm = EnhancedMoneyManager(params={'unknown_param': 1})
    assert mm.last_param_error
    mm.set_param('max_position', 0.5)
    assert 'unknown_param' in str(mm.last_param_error)


def test_risk_alert_stale_metrics_no_disposal():
    from core.risk_alert import RiskAlertSystem
    ras = RiskAlertSystem()
    seen = []
    ras._publish_risk = lambda alert, event, **kw: seen.append(event)
    ras.check_risk_alerts({'account_id': 'A', 'timestamp': '2020-01-01',
                           'var': 0.5, 'es': 0.5})
    assert seen == []
    ras.check_risk_alerts({'timestamp': datetime.now().isoformat(),
                           'var': 0.5, 'es': 0.5})
    assert seen == []  # 无账户不发布处置


def test_fallback_unhealthy_not_available():
    from core.data_quality_risk_manager import DataQualityRiskManager
    m = DataQualityRiskManager.__new__(DataQualityRiskManager)
    m.data_source_fallback = SimpleNamespace(is_healthy=False)
    assert m._has_fallback_available('x') is False
    m.data_source_fallback = lambda: True
    assert m._has_fallback_available('x') is True


def test_resource_cleanup_duck_receipt_failed():
    from backtest.resource_manager import BacktestResourceManager
    rm = BacktestResourceManager()
    rm._cleanup_callbacks = [lambda: SimpleNamespace(success=False)]
    assert rm.cleanup_all() is False
    assert rm.last_cleanup_errors


def test_strategy_signal_domain_validation():
    from core.strategy_extensions import Signal, SignalType
    with pytest.raises(Exception):
        Signal(symbol='600000', signal_type=list(SignalType)[0], strength=999,
               timestamp=datetime.now(), price=10.0, volume=-500, confidence=999)
    s = Signal(symbol='600000', signal_type=list(SignalType)[0], strength=0.5,
               timestamp=datetime.now(), price=10.0, volume=100, confidence=0.5)
    assert s.strength == 0.5


def test_plugin_sdk_list_projects_bad_json_isolated(tmp_path):
    from plugins.development.plugin_sdk import PluginSDK
    good = tmp_path / 'good'; good.mkdir()
    (good / 'plugin.json').write_text('{"name": "good", "main_module": "main"}')
    bad = tmp_path / 'bad'; bad.mkdir()
    (bad / 'plugin.json').write_text('[1,2,3]')
    sdk = PluginSDK.__new__(PluginSDK)
    sdk.projects_dir = tmp_path
    projects = sdk.list_projects()
    names = [p.get('name') if isinstance(p, dict) else getattr(p, 'name', None)
             for p in projects]
    assert 'good' in names


def test_performance_hours_domain_and_history_copy():
    from core.services.performance_service import PerformanceService
    svc = PerformanceService.__new__(PerformanceService)
    with pytest.raises((ValueError, TypeError)):
        svc.get_metrics_history(hours=-1)
    with pytest.raises((ValueError, TypeError)):
        svc.get_metrics_history(hours=float('nan'))


def test_walk_forward_numeric_future_date_rejected():
    from backtest.strategy_optimizer import StrategyParameterOptimizer
    opt = StrategyParameterOptimizer.__new__(StrategyParameterOptimizer)
    n = 400
    dates = [20300101 + i for i in range(n)]
    df = pd.DataFrame({'trade_date': dates, 'close': np.linspace(10, 20, n)})
    with pytest.raises(Exception):
        opt.walk_forward_optimization(df, {'x': [1]}, lambda d, warmup_bars=0: {'sharpe': 1.0})
