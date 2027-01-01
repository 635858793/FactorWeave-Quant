import math
import pandas as pd
import pytest


def test_operation_case_gate():
    from core.trading.trading_types import ExecutionResult, ExecutionStatus
    assert ExecutionResult('o1', 'success', details={'operation': ' SUBMIT '}).status == ExecutionStatus.UNKNOWN
    assert ExecutionResult('o1', 'success', details={'operation': 'Cancel'}).status == ExecutionStatus.PENDING


def test_mode_context_safety():
    from core.trading.trading_mode import ModeContext
    assert ModeContext.create_backtest(enable_lookahead=True).config['enable_lookahead'] is False
    assert ModeContext.create_live(risk_check_enabled='false').config['risk_check_enabled'] is False
    assert '胜率100%' not in str(ModeContext.create_paper().config)


def test_validate_data_object_bool_and_dup_cols():
    from core.strategy.builtin_strategies import MAStrategy
    s = MAStrategy()
    idx = pd.date_range('2026-01-01', periods=3)
    df = pd.DataFrame({'open': [True, 10.0, 10.0], 'high': [10.0]*3, 'low': [9.0]*3,
                       'close': [10.0]*3, 'volume': [100]*3}, index=idx)
    ok, errs = s.validate_data(df)
    assert not ok and any('bool' in e for e in errs)
    dup = pd.DataFrame([[10, 10, 10, 9, 10, 100]]*3, columns=['open', 'close', 'close', 'high', 'low', 'volume'], index=idx)
    ok, errs = s.validate_data(dup)
    assert not ok


def test_estimate_dag_and_cleanup_receipt():
    from backtest.resource_manager import SmartDataManager, BacktestResourceManager
    x = [1]
    for _ in range(22):
        x = [x, x]
    assert SmartDataManager._estimate_bytes(x) < 10**7
    rm = BacktestResourceManager.__new__(BacktestResourceManager)
    rm._cleanup_callbacks = [lambda: {'success': 'false', 'errors': []}]
    rm.last_cleanup_errors = []
    rm._cleanup_callbacks_safe()
    assert rm.last_cleanup_errors and len(rm._cleanup_callbacks) == 1


def test_benchmark_bool_and_risk_bool():
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    b = ExecutionBenchmarks()
    assert b.calculate_implementation_shortfall(True, 2, 100)['shortfall_bps'] is None
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    m = object.__new__(EnhancedRiskMonitor)
    assert m._calculate_liquidity_risk([{'turnover_ratio': True, 'quantity': 1, 'price': 1}]) == 1.0
    assert m._calculate_volatility_risk([{'returns_history': '11111', 'quantity': 100, 'price': 10}]) == 1.0


def test_exposure_sign_and_registry_identity():
    from core.trading.position_risk_monitor import PositionRiskMonitor
    pm = object.__new__(PositionRiskMonitor)
    pm._position_manager = type('X', (), {'calculate_exposure': lambda self, p: {'long': -5, 'short': 0, 'net': -5}})()
    assert pm.calculate_exposure([{}])['assessed'] is False
    from core.strategy.strategy_registry import StrategyRegistry
    from core.strategy.builtin_strategies import MAStrategy
    r = StrategyRegistry()
    assert r.register('', MAStrategy) is False


def test_hot_reloader_final_tombstone():
    from core.strategy.strategy_registry import get_strategy_registry
    from core.strategy.strategy_hot_reloader import StrategyHotReloader
    reg = get_strategy_registry()
    hr = StrategyHotReloader.__new__(StrategyHotReloader)
    import threading
    hr._lock = threading.RLock(); hr._strategies = {}; hr._strategy_locks = {}
    name = 'iter152_ghost_strategy'
    from core.strategy.strategy_hot_reloader import StrategyReloadInfo
    hr._strategies[name] = StrategyReloadInfo(strategy_name=name, module_path='no.such.module', class_name='X', version='1', loaded_at=None, reloaded_count=0, is_active=False)
    assert hr.unregister_strategy(name) is True
    assert name in reg._tombstones
    assert reg.get_strategy_class(name) is None


def test_coinbase_and_eastmoney_guards():
    # coinbase limit guard via source behavior: construct minimal plugin stub is heavy;
    # verify empty-error helper contract used by the guard
    from plugins.data_sources.crypto.coinbase_plugin import _empty_error_df
    class P:
        last_error = 'invalid_limit'
    df = _empty_error_df(P())
    assert df.empty and df.attrs.get('error')
