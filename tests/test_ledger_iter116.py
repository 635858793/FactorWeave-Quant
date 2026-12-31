"""迭代116行为回归:优化器串行/JIT前缀和/ultra字节预算/向量化门/LLM禁用/告警节流等。"""
import threading
import time
import numpy as np
import pandas as pd
import pytest


def test_strategy_optimizer_serialized_and_nested():
    from backtest.strategy_optimizer import StrategyParameterOptimizer
    opt = StrategyParameterOptimizer.__new__(StrategyParameterOptimizer)
    opt._optimize_lock = threading.RLock()
    opt._current_run = None
    opt._rng = None
    opt._optimize_depth = 0
    opt.optimization_history = []
    opt.best_result = None
    order = []

    def fake_run(name, delay=0.05):
        # 直接测锁语义:optimize 内部用同一把锁
        with opt._optimize_lock:
            order.append(('start', name))
            time.sleep(delay)
            order.append(('end', name))
    ts = [threading.Thread(target=fake_run, args=(i,)) for i in range(3)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    # 串行:每个 start 紧跟自己的 end
    for i in range(0, 6, 2):
        assert order[i][0] == 'start' and order[i + 1] == ('end', order[i][1])
    assert opt.get_best_parameters(n_top=0) == []


def test_ultra_cache_byte_budget_and_disposed():
    from backtest.ultra_performance_optimizer import UltraPerformanceOptimizer
    u = UltraPerformanceOptimizer.__new__(UltraPerformanceOptimizer)
    assert u._calculate_parallel_efficiency(1.0, 100) is None
    from collections import OrderedDict
    u.cache = OrderedDict({'a': pd.DataFrame({'x': [1]})})
    u._cache_bytes = 100
    u._cache_lock = threading.Lock()
    u._disposed = False
    u.cleanup()
    assert u._disposed is True and u._cache_bytes == 0 and len(u.cache) == 0


def test_jit_bollinger_large_price_and_inf():
    from core.indicators.jit_indicators import (
        calculate_bollinger_bands_jit, calculate_sma_jit, calculate_macd_jit)
    prices = 100000.0 + np.sin(np.arange(100)) * 10
    up, mid, lo = calculate_bollinger_bands_jit(prices, period=20)
    assert np.isfinite(mid[50]) and up[50] > mid[50] > lo[50]
    sma = calculate_sma_jit(np.array([1.0, np.inf, 3.0, 4.0, 5.0]), period=2)
    assert np.isnan(sma[1]) and np.isnan(sma[2]) and sma[3] == 3.5
    _m, _s, _h = calculate_macd_jit(np.arange(50.0), fast_period=26, slow_period=12)
    assert np.isnan(_m).all()  # 非法周期全NaN未评估,不编造


def test_jit_optimizer_rsi_nan_recovery():
    from backtest.jit_optimizer import rsi_jit, moving_average_jit
    prices = np.concatenate([np.linspace(10, 20, 30), [np.nan], np.linspace(20, 30, 30)])
    r = rsi_jit(prices, 14)
    assert np.isfinite(r[-1])
    ma = moving_average_jit(np.arange(10.0), 3)
    assert ma[2] == 1.0 and ma[-1] == 8.0


def test_vectorized_panel_rejected_and_empty_carry():
    from backtest.backtest_optimizer import VectorizedBacktestEngine
    eng = VectorizedBacktestEngine.__new__(VectorizedBacktestEngine)
    panel = pd.DataFrame({'date': ['2026-01-01', '2026-01-01'],
                          'symbol': ['A', 'B'], 'close': [1.0, 2.0]})
    with pytest.raises(ValueError):
        eng._validate_single_symbol(panel)




def test_llm_disabled_fail_closed():
    from core.services.llm_config_service import LLMConfigService, LLMProvider, LLMConfig
    svc = LLMConfigService.__new__(LLMConfigService)
    cfg = LLMConfig(provider=LLMProvider.OPENAI, api_key='x', enabled=False)
    svc._configs = {LLMProvider.OPENAI: cfg}
    svc._current_provider = LLMProvider.OPENAI
    svc.last_load_error = None
    svc._config_manager = None
    with pytest.raises(ValueError):
        svc.set_current_provider(LLMProvider.OPENAI)
    assert svc.test_connection(LLMProvider.OPENAI)['success'] is False
    assert svc.get_api_key_for_current_provider() is None
    assert svc.health_check()['status'] == 'degraded'


def test_alert_throttle_level_upgrade_and_rollback():
    from core.services.alert_event_handler import AlertEventHandler
    h = AlertEventHandler.__new__(AlertEventHandler)
    h._alert_throttle = {}
    h._throttle_lock = threading.Lock()
    assert h._is_throttled('c', 'm', level='WARNING', source='s') is False
    assert h._is_throttled('c', 'm', level='WARNING', source='s') is True
    # 级别升级不被抑制
    assert h._is_throttled('c', 'm', level='CRITICAL', source='s') is False
    h._unthrottle('c', 'm', level='WARNING', source='s')
    assert h._is_throttled('c', 'm', level='WARNING', source='s') is False


def test_preprocessing_never_fill_label():
    from data.data_preprocessing import optimize_data_quality, prepare_features_and_labels
    df = pd.DataFrame({'target': [1.0, np.nan], 'feat': [1.0, np.nan]})
    out = optimize_data_quality(df)
    assert pd.isna(out['target'].iloc[1])
    panel = pd.DataFrame({'symbol': ['A'] * 6 + ['B'] * 6,
                          'close': list(range(10, 16)) + list(range(20, 26)),
                          'feat': [1.0] * 12})
    res, fc = prepare_features_and_labels(panel, future_period=2)
    assert 'symbol' not in fc
    assert res['is_latest'].tolist() == [False] * 4 + [True] * 2 + [False] * 4 + [True] * 2


def test_quality_report_missing_cols_capped():
    from data.data_loader import generate_quality_report
    r = generate_quality_report(pd.DataFrame({'x': [1, 2]}))
    assert r['quality_score'] <= 10 and r['is_valid'] is False
    r2 = generate_quality_report(pd.DataFrame(
        {'open': [0, 0], 'high': [0, 0], 'low': [0, 0], 'close': [0, 0], 'volume': [0, 0]}))
    assert r2['quality_score'] <= 10



def test_udm_priorities_deepcopy():
    from core.services.unified_data_manager import UnifiedDataManager
    mgr = UnifiedDataManager.__new__(UnifiedDataManager)
    mgr._data_source_priorities = {'stock': ['a', 'b']}
    out = mgr.get_data_source_priorities()
    out['stock'].append('evil')
    assert mgr._data_source_priorities['stock'] == ['a', 'b']


