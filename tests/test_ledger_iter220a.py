"""迭代220 A路回归:状态别名互核/kdata attrs严格门/注册表空白变体/
回测落盘整体回滚/lifecycle别名/形态回执时间别名/优化spec白名单。

口径披露:
- ExecutionResult 查单成功回报订单终态(cancelled/failed)是信息
  不降级(iter214);报单/已确认撤单与订单终态冲突降 UNKNOWN。
- coverage 双别名须等值且达 0.9;assessed 显式假/歧义降级。
- 策略名 strip 归一为同一身份,DB strip 同名多行冲突拒绝。
"""
import threading
import time
import types
from collections import OrderedDict
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import numpy as np
import pandas as pd
import pytest


# ---- 1 ExecutionResult 状态别名互核 ----
@pytest.mark.parametrize('details', [
    {'operation': 'submit', 'status': 'success', 'state': 'failed'},
    {'operation': 'submit', 'state': 'failed'},
    {'operation': 'submit', 'status': None, 'state': 'failed'},
    {'operation': 'submit', 'status': 'success',
     'order_status': 'failed'},
    {'operation': 'submit', 'order_status': 'cancelled'},
    {'operation': 'submit', 'order_status': 'rejected'},
    {'operation': 'submit', 'status': 'filled',
     'order_status': 'cancelled'},
    {'operation': 'submit', 'status': 'filled', 'state': 'submitted'},
    {'operation': 'query', 'status': 'filled',
     'order_status': 'cancelled'},
    {'operation': 'query', 'status': 'success', 'state': 'unknown'},
    {'operation': 'cancel', 'cancel_confirmed': True,
     'order_status': 'filled'},
    {'operation': 'submit', 'status': 'success',
     'order_status': 'bogus_state'},
    {'operation': 'submit', 'status': ''},
    {'operation': 'submit', 'state': 1},
])
def test_execution_status_alias_conflict_downgraded(details):
    from core.trading.trading_types import ExecutionResult, ExecutionStatus
    r = ExecutionResult('o1', ExecutionStatus.SUCCESS,
                        exchange_order_id='EX1', details=details)
    assert r.status is ExecutionStatus.UNKNOWN, details
    assert r.error_code == 'CONFLICTING_SUCCESS_MARKERS', details


def test_execution_status_alias_legit_preserved():
    from core.trading.trading_types import ExecutionResult, ExecutionStatus
    ok_cases = [
        {'operation': 'submit', 'status': 'success',
         'state': 'succeeded', 'order_status': 'submitted'},
        {'operation': 'submit', 'status': 'completed',
         'order_status': 'filled'},
        {'operation': 'submit', 'status': 'filled',
         'state': 'done', 'order_status': 'filled'},
        # 查单成功回报订单终态是信息,不误杀
        {'operation': 'query', 'order_status': 'cancelled'},
        {'operation': 'query', 'status': 'success',
         'order_status': 'failed'},
        {'operation': 'query', 'partial': True,
         'order_status': 'partially_filled'},
        # 已确认撤单回报 cancelled 一致
        {'operation': 'cancel', 'cancel_confirmed': True,
         'cancelled': True, 'order_status': 'cancelled'},
        # 撤单未确认订单仍活跃:降 PENDING 而非 UNKNOWN
        {'operation': 'cancel', 'order_status': 'submitted'},
    ]
    for details in ok_cases:
        r = ExecutionResult('o1', ExecutionStatus.SUCCESS,
                            exchange_order_id='EX1', details=details)
        assert r.status is not ExecutionStatus.UNKNOWN, details
    r = ExecutionResult('o1', ExecutionStatus.SUCCESS,
                        exchange_order_id='EX1',
                        details={'operation': 'submit',
                                 'status': 'success',
                                 'order_status': 'submitted'})
    assert r.status is ExecutionStatus.SUCCESS


# ---- 2 PositionRiskMonitor._kdata_usable attrs 门 ----
def _kdata(attrs=None):
    dates = pd.date_range(end=pd.Timestamp.now().normalize(),
                          periods=30)
    df = pd.DataFrame({'date': dates, 'code': '600000.SH',
                       'open': 10.0, 'high': 11.0, 'low': 9.0,
                       'close': 10.0, 'volume': 1000})
    if attrs:
        df.attrs.update(attrs)
    return df


def _monitor():
    from core.trading.position_risk_monitor import PositionRiskMonitor
    m = PositionRiskMonitor.__new__(PositionRiskMonitor)
    m._tls = threading.local()
    m.last_degraded = None
    return m


@pytest.mark.parametrize('attrs', [
    {'assessed': 'false'}, {'assessed': 0}, {'assessed': False},
    {'assessed': 'yes'}, {'assessed': None}, {'assessed': 2},
    {'coverage': float('nan')}, {'coverage': '0.95'},
    {'coverage': float('inf')}, {'coverage': 1.5},
    {'coverage': -0.1}, {'coverage': True}, {'coverage': None},
    {'coverage': 0.89}, {'returns_coverage': 0.5},
    {'coverage': 0.99, 'returns_coverage': 0.5},
    {'coverage': 0.95, 'returns_coverage': 0.96},
    {'coverage': 0.95, 'returns_coverage': '0.95'},
])
def test_kdata_attrs_bad_rejected(attrs):
    m = _monitor()
    assert m._kdata_usable(_kdata(attrs), '600000.SH', 10.0) is False
    assert m.last_degraded


@pytest.mark.parametrize('attrs', [
    {}, {'assessed': True}, {'assessed': 'true'}, {'assessed': 1},
    {'coverage': 0.9}, {'coverage': 1.0},
    {'coverage': 0.95, 'returns_coverage': 0.95},
    {'assessed': True, 'coverage': 1, 'returns_coverage': 1.0},
])
def test_kdata_attrs_legit_preserved(attrs):
    m = _monitor()
    assert m._kdata_usable(_kdata(attrs), '600000.SH', 10.0) is True


# ---- 3 StrategyRegistry 空白变体 ----
def _fake_class(name='Fake220'):
    from core.strategy.base_strategy import BaseStrategy

    class Fake220(BaseStrategy):
        def _init_default_parameters(self):
            pass

        def generate_signals(self, data):
            return []

    Fake220.__name__ = name
    return Fake220


class _FakeDB:
    def __init__(self, rows=None):
        self.rows = rows or []
        self._next_id = 100

    def list_strategies(self, limit=5000):
        import copy
        return copy.deepcopy(self.rows[:limit])

    def register_strategy(self, strategy_class, metadata):
        self._next_id += 1
        for row in self.rows:
            if str(row.get('name', '')).strip() == metadata['name']:
                row['is_active'] = True
                return row['id']
        self.rows.append({'id': self._next_id,
                          'name': metadata['name'],
                          'is_active': True,
                          'metadata': dict(metadata)})
        return self._next_id

    def delete_strategy(self, strategy_id):
        for row in self.rows:
            if row.get('id') == strategy_id:
                row['is_active'] = False
        return True


def _registry(db=None):
    from core.strategy.strategy_registry import StrategyRegistry
    from loguru import logger
    reg = StrategyRegistry.__new__(StrategyRegistry)
    reg.logger = logger
    reg.config = {}
    reg.database_service = db if db is not None else _FakeDB()
    reg._database_service_initialized = True
    reg._strategies = {}
    reg._metadata = {}
    reg._listeners = []
    reg._tombstones = OrderedDict()
    reg.last_register_degraded = False
    reg._lock = threading.RLock()
    reg._ensure_database_service = lambda: None
    return reg


def test_registry_whitespace_variant_same_identity():
    reg = _registry()
    cls = _fake_class()
    assert reg.register(' Foo ', cls, {'category': 'x'}) is True
    assert list(reg._strategies) == ['Foo']
    assert reg.get_strategy_class('Foo') is cls
    assert reg.get_strategy_class('  Foo ') is cls
    assert reg.get_strategy_metadata(' Foo ')['name'] == 'Foo'
    assert reg.list_strategies() == ['Foo']
    # 同名不同类空白变体不得覆盖
    assert reg.register(' Foo', _fake_class('Other220'),
                        {'category': 'x'}) is False
    assert reg.get_strategy_class('Foo') is cls


def test_registry_disabled_whitespace_variant_no_revival():
    db = _FakeDB([{'id': 1, 'name': ' Foo ', 'is_active': False,
                   'metadata': {}}])
    reg = _registry(db)
    assert reg.register('Foo', _fake_class(), {}) is False
    assert reg.register('  Foo  ', _fake_class(), {}) is False
    assert reg.get_strategy_class('Foo') is None
    assert reg.get_strategy_class(' Foo ') is None
    assert reg.get_strategy_metadata('Foo') is None
    assert reg.list_strategies() == []


def test_registry_db_strip_duplicate_rows_conflict():
    db = _FakeDB([
        {'id': 1, 'name': 'Foo', 'is_active': True, 'metadata': {}},
        {'id': 2, 'name': ' Foo ', 'is_active': False, 'metadata': {}},
    ])
    reg = _registry(db)
    assert reg.get_strategy_class('Foo') is None
    assert reg.get_strategy_metadata(' Foo ') is None
    assert reg.list_strategies() == []
    assert reg.register('Foo', _fake_class(), {}) is False


def test_registry_db_single_whitespace_row_normalized():
    db = _FakeDB([{'id': 7, 'name': ' Foo ', 'is_active': True,
                   'metadata': {'name': ' Foo '},
                   'category': 'cat', 'version': '1',
                   'author': '', 'description': ''}])
    reg = _registry(db)
    meta = reg.get_strategy_metadata('Foo')
    assert meta is not None and meta['name'] == 'Foo'
    assert reg.list_strategies() == ['Foo']


def test_registry_unregister_variant_tombstone():
    reg = _registry()
    cls = _fake_class()
    assert reg.register('Foo', cls, {}) is True
    assert reg.unregister('  Foo ') is True
    assert 'Foo' in reg._tombstones
    assert reg.get_strategy_class('Foo') is None
    assert reg.get_strategy_class(' Foo ') is None
    assert reg.list_strategies() == []
    # 禁用行仍在,空白变体重注册不复活
    assert reg.register(' Foo ', cls, {}) is False


def test_registry_reload_variant_and_disabled(monkeypatch):
    import core.strategy.strategy_registry as sr
    reg = _registry()
    cls = _fake_class()
    assert reg.register('Foo', cls, {}) is True
    monkeypatch.setattr(
        sr.importlib, 'reload',
        lambda mod: NS(Fake220=cls))
    assert reg.reload_strategy('  Foo ') is True
    assert reg.get_strategy_class('Foo') is cls
    # DB 行变禁用(空白行名)后 reload 不复活且保留旧类
    reg.database_service.rows[0]['name'] = ' Foo '
    reg.database_service.rows[0]['is_active'] = False
    assert reg.reload_strategy('Foo') is False
    assert reg._strategies['Foo'] is cls


def test_registry_legacy_variant_keys_canonicalized():
    reg = _registry()
    cls = _fake_class()
    reg._strategies[' Foo '] = cls
    reg._metadata[' Foo '] = {'name': ' Foo ', 'category': 'x'}
    assert reg.get_strategy_class('Foo') is cls
    assert reg.list_strategies() == ['Foo']
    # 正名与变体不同类碰撞:身份歧义驱逐+墓碑,不按序放行
    reg2 = _registry()
    reg2._strategies['Foo'] = cls
    reg2._strategies[' Foo '] = _fake_class('Other220')
    reg2._metadata['Foo'] = {'name': 'Foo'}
    assert reg2.get_strategy_class('Foo') is None
    assert reg2.list_strategies() == []


# ---- 4 BacktestResultManager 落盘失败整体回滚 ----
def _bt_result(code, ts):
    from core.services.backtest_result_manager import BacktestResult
    return BacktestResult(stock_code=code, stock_name=code,
                          strategy_name='s', backtest_time=ts,
                          backtest_results={'x': 1}, trades=[],
                          duration=1.0)


def _bt_manager(save_ok, max_keys=2):
    from core.services.backtest_result_manager import (
        BacktestResultManager)
    mgr = BacktestResultManager.__new__(BacktestResultManager)
    mgr._results = {}
    mgr._max_stock_keys = max_keys
    mgr._lock = threading.RLock()
    mgr._disposed = False
    mgr.last_evicted_stock = None
    mgr.degraded = False
    mgr.last_query_error = None
    mgr.published = []
    mgr._event_bus = NS(publish=lambda e: mgr.published.append(e))
    if isinstance(save_ok, Exception):
        def _save(result):
            raise save_ok
    else:
        def _save(result):
            return save_ok
    mgr._save_to_db = _save
    return mgr


def test_backtest_add_failure_restores_evicted_stock():
    now = time.time()
    mgr = _bt_manager(False, max_keys=2)
    mgr._results = {'600000': [_bt_result('600000', now - 100)],
                    '000001': [_bt_result('000001', now - 50)]}
    assert mgr.add_result(_bt_result('300750', now - 10)) is False
    assert set(mgr._results) == {'600000', '000001'}
    assert len(mgr._results['600000']) == 1
    assert mgr.last_evicted_stock is None
    assert mgr.published == []


def test_backtest_add_failure_restores_truncated_and_no_empty_key():
    now = time.time()
    mgr = _bt_manager(RuntimeError('disk full'), max_keys=10)
    old = [_bt_result('600000', now - 1000 + i * 10)
           for i in range(10)]
    mgr._results = {'600000': list(old)}
    assert mgr.add_result(_bt_result('600000', now - 10)) is False
    assert mgr._results['600000'] == old
    # 新 stock 落盘失败不留空表残留
    assert mgr.add_result(_bt_result('000001', now - 10)) is False
    assert '000001' not in mgr._results
    assert mgr.published == []


def test_backtest_add_success_eviction_stands():
    now = time.time()
    mgr = _bt_manager(True, max_keys=2)
    mgr._results = {'600000': [_bt_result('600000', now - 100)],
                    '000001': [_bt_result('000001', now - 50)]}
    assert mgr.add_result(_bt_result('300750', now - 10)) is True
    assert set(mgr._results) == {'000001', '300750'}
    assert mgr.last_evicted_stock == '600000'
    assert len(mgr.published) == 1


# ---- 5 lifecycle add_event 别名互核 ----
def _lifecycle_inst():
    from core.strategy.lifecycle_manager import (
        LifecycleStage, StrategyInstance)
    return StrategyInstance(
        name='s', strategy_class_name='X',
        current_stage=LifecycleStage.CREATED,
        created_at=datetime.now(), last_updated=datetime.now())


@pytest.mark.parametrize('details', [
    {'state': 'failed'}, {'order_status': 'failed'},
    {'status': 'success', 'state': 'failed'},
    {'status': 'success', 'order_status': 'cancelled'},
    {'status': 'completed', 'state': 'running'},
    {'state': 'bogus_state'}, {'state': 1}, {'order_status': ''},
    {'status': 'running', 'state': 'paused'},
])
def test_lifecycle_alias_failure_not_washed(details):
    from core.strategy.lifecycle_manager import LifecycleStage
    inst = _lifecycle_inst()
    assert inst.add_event(LifecycleStage.CONFIGURED, 'cfg', details,
                          success=True) is False
    assert inst.current_stage == LifecycleStage.CREATED


@pytest.mark.parametrize('details', [
    {}, {'status': 'success'}, {'status': 'success', 'state': 'ok'},
    {'status': 'completed', 'order_status': 'filled'},
    {'state': 'running', 'status': 'active'},
    {'status': 'success', 'order_status': 'filled'},
])
def test_lifecycle_alias_legit_preserved(details):
    from core.strategy.lifecycle_manager import LifecycleStage
    inst = _lifecycle_inst()
    assert inst.add_event(LifecycleStage.CONFIGURED, 'cfg', details,
                          success=True) is True
    assert inst.current_stage == LifecycleStage.CONFIGURED


# ---- 6 形态回执时间别名互核 ----
def _pattern_data():
    dates = pd.date_range('2026-01-01', periods=3, freq='B')
    return pd.DataFrame(
        {'code': '600000.SH', 'open': 10.0, 'high': 11.0,
         'low': 9.0, 'close': 10.0}, index=dates)


def _pattern_result(**kw):
    base = dict(index=2, start_index=0, end_index=2, price=10.0,
                pattern_name='p', signal_type='buy')
    base.update(kw)
    return NS(**base)


def test_pattern_receipt_datetime_alias_conflict_rejected():
    from core.strategy.builtin_strategies import PatternAnalysisStrategy
    data = _pattern_data()
    bar_day = str(data.index[2].date())
    bad = [
        _pattern_result(datetime_val=bar_day,
                        extra_data={'datetime': '2020-01-01'}),
        _pattern_result(datetime_val=bar_day, date='2020-01-01'),
        _pattern_result(datetime_val='2020-01-01',
                        extra_data={'datetime_val': bar_day}),
        _pattern_result(datetime_val=bar_day + ' 10:00:00',
                        extra_data={'timestamp': bar_day + ' 11:00:00'}),
        _pattern_result(datetime_val=bar_day,
                        extra_data={'trade_date': 'not-a-date'}),
        _pattern_result(datetime_val='', extra_data={'datetime': bar_day,
                                                     'date': '2020-01-01'}),
    ]
    for result in bad:
        assert PatternAnalysisStrategy._pattern_receipt_matches(
            result, data, 2) is False, result


def test_pattern_receipt_datetime_alias_legit_preserved():
    from core.strategy.builtin_strategies import PatternAnalysisStrategy
    data = _pattern_data()
    bar_day = str(data.index[2].date())
    good = [
        _pattern_result(datetime_val=bar_day),
        _pattern_result(datetime_val=bar_day,
                        extra_data={'datetime': bar_day,
                                    'date': bar_day}),
        _pattern_result(extra_data={'datetime': bar_day}),
        _pattern_result(datetime_val=data.index[2],
                        extra_data={'timestamp': bar_day}),
        _pattern_result(),
    ]
    for result in good:
        assert PatternAnalysisStrategy._pattern_receipt_matches(
            result, data, 2) is True, result


# ---- 7 optimize_strategy_parameters spec 白名单/别名冲突 ----
def _ohlcv(n=60):
    dates = pd.date_range(end=pd.Timestamp.now().normalize(),
                          periods=n, freq='B')
    close = 10 + np.cumsum(np.random.default_rng(7).normal(0, 0.1, n))
    return pd.DataFrame({'code': '600000.SH', 'open': close,
                         'high': close + 0.1, 'low': close - 0.1,
                         'close': close, 'volume': 1000}, index=dates)


@pytest.mark.parametrize('spec', [
    {'min': 3, 'min_value': 5, 'max': 20},
    {'min': 3, 'max': 20, 'max_value': 30},
    {'min': 3, 'max': 20, 'bogus': 1},
    {'minimum': 3, 'maximum': 20},
    {'min': 3, 'max': 20, 'distribution': 'normal'},
    {'values': [3, 5], 'min': 10, 'max': 20},
    {'min': '3', 'max': 20},
    {'min': 20, 'max': 3},
    {'min': 3, 'max': 20, 'step': 0},
    {'values': []},
    {'values': [3, 3]},
])
def test_optimize_spec_alias_conflict_and_unknown_keys(spec):
    from core.strategy import optimize_strategy_parameters
    r = optimize_strategy_parameters(
        'MA策略', _ohlcv(), {'short_period': spec},
        objective_function=lambda signals, data: 1.0)
    assert r['success'] is False, r
    assert r.get('error') == 'invalid_parameter_range', r


def test_optimize_spec_legit_preserved():
    from core.strategy import optimize_strategy_parameters
    # 等值别名兼容
    r = optimize_strategy_parameters(
        'MA策略', _ohlcv(),
        {'short_period': {'min': 3, 'min_value': 3,
                          'max': 8, 'max_value': 8, 'step': 5},
         'long_period': {'values': [15, 20]}},
        objective_function=lambda signals, data: float(len(signals)),
        max_evaluations=10, parallel=False)
    assert r['success'] is True, r
    assert set(r['best_parameters']) == {'short_period', 'long_period'}
