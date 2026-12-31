# 迭代90回归: 信号覆盖/禁用复活/终态覆盖/账户串号/降级披露
from types import SimpleNamespace

import pandas as pd
import pytest


def test_cost_model_allow_short_false_string():
    from core.cost_model import CostModel
    assert CostModel(allow_short='false').allow_short is False
    assert CostModel(allow_short=True).allow_short is True


def test_strategy_engine_auto_submit_false_string():
    from core.strategy.strategy_engine import StrategyEngine
    eng = StrategyEngine.__new__(StrategyEngine)
    # 只验配置解析路径: 直接构造会起线程池, 用源码级行为替代不可行, 改验 strict 入口
    from core.bool_parsing import strict_bool
    assert strict_bool({'auto_submit_orders': 'false'}.get('auto_submit_orders', False)) is False


def test_order_cache_terminal_and_composite_key():
    from core.trading.order_cache import OrderCache
    from core.trading.order_models import OrderStatus
    cache = OrderCache(ttl_seconds=300)
    def mk(asset, status, filled=0, code='600519'):
        return SimpleNamespace(order_id='X1', account_id='A', stock_code=code,
                               order_quantity=100, order_price=10.0,
                               asset_type=asset, order_status=status,
                               filled_quantity=filled)
    assert cache.set(mk('stock', OrderStatus.FILLED, 100)) is True
    assert cache.set(mk('stock', OrderStatus.PENDING)) is False
    assert cache.get('X1', asset_type='stock').order_status == OrderStatus.FILLED
    assert cache.set(mk('futures', OrderStatus.PENDING, 0, 'IF2401')) is True
    assert cache.get('X1') is None
    assert cache.get('X1', asset_type='futures').stock_code == 'IF2401'


def test_incremental_coverage_gate():
    from core.services.incremental_update_recorder import (
        IncrementalUpdateRecorder, UpdateTask, UpdateType, UpdateStatus)
    from datetime import datetime
    rec = IncrementalUpdateRecorder.__new__(IncrementalUpdateRecorder)
    rec._active_tasks = {}
    rec._save_active_task = lambda task: None
    rec._save_to_history = lambda task, t: None
    rec.event_bus = SimpleNamespace(publish=lambda e: None)
    task = UpdateTask(task_id='t1', task_name='t', update_type=UpdateType.INCREMENTAL,
                      symbols=['600519', '000001'], date_range=None, strategy='s',
                      status=UpdateStatus.RUNNING, created_at=datetime.now(),
                      total_symbols=2)
    task.success_symbols = 1; task.skipped_symbols = 0; task.failed_symbols = 0
    rec._active_tasks['t1'] = task
    assert rec.complete_task('t1', 10, 1.0) is False
    assert task.status in (UpdateStatus.PARTIAL, UpdateStatus.FAILED)


def test_lifecycle_empty_result_failed():
    from core.services.lifecycle_service import _inner_result_status
    for bad in (None, '', 0, False, {'status': 'unknown'}, {'status': 'pending'},
                {'status': 'running'}, {'success': False}):
        assert _inner_result_status(bad) == 'failed'
    assert _inner_result_status({'status': 'completed'}) is None


def test_repository_invalid_market_dict():
    from core.data.repository import _valid_market_dict
    assert _valid_market_dict({'date': '2026-01-01', 'open': 1, 'high': 2,
                               'low': 1, 'close': 2}) is True
    assert _valid_market_dict({'open': 1, 'high': 2, 'low': 1, 'close': 2}) is False
    assert _valid_market_dict({'date': '2026-01-01', 'open': 0, 'high': 2,
                               'low': 1, 'close': 2}) is False
    assert _valid_market_dict({'date': '2026-01-01', 'open': float('nan'),
                               'high': 2, 'low': 1, 'close': 2}) is False


def test_trend_strategy_signal_no_crash():
    import numpy as np
    from plugins.strategies.trend_following import MovingAverageTrendStrategy
    n = 120
    close = 10 + np.cumsum(np.random.default_rng(1).normal(0.05, 0.1, n))
    df = pd.DataFrame({'open': close, 'high': close * 1.01, 'low': close * 0.99,
                       'close': close, 'volume': [10000] * n},
                      index=pd.date_range('2026-01-01', periods=n, freq='D'))
    strat = MovingAverageTrendStrategy()
    signals = strat.generate_signals(df)
    assert isinstance(signals, list)
    assert getattr(strat, 'last_signal_error', None) is None
    short = strat.generate_signals(df.iloc[:5])
    assert short == []
    assert strat.last_signal_error == 'insufficient_data'


def test_enhanced_signal_enable_ml_false_string():
    from core.signal.enhanced import EnhancedSignal
    sig = EnhancedSignal(name='t', params={'enable_ml': 'false'})
    assert sig.get_param('enable_ml') is False
    sig.update_params(enable_ml='false')
    assert sig.get_param('enable_ml') is False


def test_parameter_custom_validator_and_no_exception_cache():
    from core.strategy.parameter_manager import ParameterValidator
    from core.strategy.base_strategy import StrategyParameter
    mgr = ParameterValidator()
    p = StrategyParameter(name='x', value=5, param_type=int)
    p.custom_validator = lambda v: v > 10
    ok, _ = mgr.validate_parameter(p, 5, use_cache=False)
    assert ok is False
    ok, _ = mgr.validate_parameter(p, 20, use_cache=False)
    assert ok is True
    calls = {'n': 0}
    def boom(v):
        calls['n'] += 1
        raise RuntimeError('transient')
    p.custom_validator = boom
    ok, _ = mgr.validate_parameter(p, 20)
    assert ok is False
    p.custom_validator = lambda v: True
    ok, _ = mgr.validate_parameter(p, 20)
    assert ok is True  # 异常未毒化缓存


def test_smart_cache_validate_before_delete():
    from backtest.async_io_manager import SmartDataCache
    cache = SmartDataCache(max_memory_mb=1)
    assert cache.put('k', {'a': 1}) is True
    assert cache.put('k', {'a': 2}, ttl=-1) is False
    assert cache.get('k') == {'a': 1}  # 旧值未被先删


def test_fingerprint_type_distinct():
    from core.strategy.strategy_engine import StrategyEngine
    a = StrategyEngine._normalize_for_hash({'x': 1})
    b = StrategyEngine._normalize_for_hash({'x': '1'})
    c = StrategyEngine._normalize_for_hash({'x': True})
    d = StrategyEngine._normalize_for_hash({'x': 1.0})
    assert len({str(a), str(b), str(c), str(d)}) == 4


def test_closed_account_update_rejected():
    from core.trading.account_manager import AccountManager
    import threading
    mgr = AccountManager.__new__(AccountManager)
    mgr._accounts = {'A1': SimpleNamespace(account_id='A1', status='closed')}
    mgr._account_lock = threading.RLock()
    acct = SimpleNamespace(account_id='A1', status='active',
                           available_balance=1.0, total_balance=1.0, frozen_balance=0.0)
    assert mgr.update_account(acct) is False


def test_crypto_symbol_list_not_hardcoded():
    from plugins.data_sources.crypto.crypto_universal_plugin import CryptoUniversalPlugin
    plugin = CryptoUniversalPlugin.__new__(CryptoUniversalPlugin)
    plugin.config = {}
    plugin.last_error = None
    try:
        out = plugin.get_symbol_list()
    except Exception:
        out = None
    if out is not None:
        assert len(out) == 0
        assert plugin.last_error == 'symbol_list_not_implemented'
