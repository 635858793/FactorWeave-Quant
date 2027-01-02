"""迭代213 A路回归:身份互核/截断守卫/容量幂等/熔断封顶/别名新鲜度/
陈旧出价/save回滚/metadata身份键/图表上限。

口径披露:
- 注册表DB满5000视为截断,窗外策略禁用未知fail-closed(与
  get_strategy_class既有口径一致),list标last_list_degraded。
- 监控df末根>7天/未来标degraded(kdata_stale/future),止损止盈
  末根>10天标kdata_stale仍出价。
- 工厂save回滚只删新建行,存量行保留并标last_save_partial。
"""
import json
import sys
import threading
import time
import types
from collections import OrderedDict
from types import SimpleNamespace as NS

import numpy as np
import pandas as pd
import pytest


def _fake_strategy_class():
    from core.strategy.base_strategy import BaseStrategy

    class Fake213(BaseStrategy):
        def _init_default_parameters(self):
            pass

        def generate_signals(self, data):
            return []

    mod = types.ModuleType('strategies.fake213a')
    mod.Fake213 = Fake213
    sys.modules['strategies.fake213a'] = mod
    return Fake213


CP213 = 'strategies.fake213a.Fake213'


def _registry(rows, meta=None, strategies=None):
    from core.strategy.strategy_registry import StrategyRegistry
    _fake_strategy_class()
    reg = StrategyRegistry.__new__(StrategyRegistry)
    reg._strategies = strategies or {}
    reg._metadata = meta or {}
    reg._listeners = []
    reg._tombstones = OrderedDict()
    reg._lock = threading.RLock()
    reg.database_service = NS(list_strategies=lambda limit=5000: rows)
    reg._database_service_initialized = True
    reg.last_register_degraded = False
    reg._ensure_database_service = lambda: None
    from loguru import logger
    reg.logger = logger
    return reg


def _row(name='S1', rid=1, active=True, metadata=None):
    return {'name': name, 'id': rid, 'is_active': active,
            'class_path': CP213, 'version': '1', 'author': 'a',
            'description': 'd', 'category': 'c',
            'metadata': {} if metadata is None else metadata}


# ---- 1 registry DB回载严格JSON+身份互核 ----
@pytest.mark.parametrize('metadata', [
    '{"name":"EVIL","name":"S1"}',                    # 重复键洗身份
    '{"x":NaN}',
    '{"x":Infinity}',
    '{"name":"S1","database_id":999,"persisted":true}',
    '{"name":"EVIL","database_id":1,"persisted":true}',
    {'name': 'EVIL', 'database_id': 999, 'persisted': True},
    {'x': float('nan')},
    {'database_id': 'false', 'persisted': True},
])
def test_registry_load_identity_conflict_rejected(metadata):
    reg = _registry([_row(metadata=metadata)])
    assert reg._load_strategy_from_database('S1') is None
    assert 'S1' not in reg._strategies
    assert reg.get_strategy_metadata('S1') is None


def test_registry_load_legit_forces_identity():
    reg = _registry([_row(metadata='{"name":"S1","database_id":1,'
                                   '"persisted":true,"k":2}')])
    cls = reg._load_strategy_from_database('S1')
    assert cls is not None
    assert reg._metadata['S1']['name'] == 'S1'
    assert reg._metadata['S1']['database_id'] == 1
    assert reg._metadata['S1']['persisted'] is True
    # metadata缺身份键:以行强制补齐
    reg = _registry([_row(metadata={'k': 3})])
    assert reg._load_strategy_from_database('S1') is not None
    assert reg._metadata['S1']['database_id'] == 1
    assert reg._metadata['S1']['persisted'] is True
    meta = _registry([_row(metadata={'k': 3})]).get_strategy_metadata('S1')
    assert meta['database_id'] == 1 and meta['persisted'] is True


# ---- 2 截断守卫 ----
def test_registry_truncation_fail_closed():
    rows = [_row(f'X{i}', i + 1) for i in range(5000)]
    fake = _fake_strategy_class()
    reg = _registry(rows, meta={'S1': {'name': 'S1'}},
                    strategies={'S1': fake})
    assert reg.get_strategy_metadata('S1') is None
    assert reg.last_list_degraded is True
    reg = _registry(rows)
    assert reg.get_strategy_metadata('S1') is None
    assert 'truncated' in reg.last_db_error
    reg = _registry(rows, meta={'S1': {'name': 'S1'}},
                    strategies={'S1': fake})
    t0 = time.time()
    lst = reg.list_strategies()
    assert time.time() - t0 < 5  # 单次扫描,不再O(n^2)逐名全表查
    assert 'S1' not in lst and len(lst) == 5000
    assert reg.last_list_degraded is True


def test_registry_list_legit_not_degraded():
    reg = _registry([_row('A', 1), _row('B', 2, active=False)],
                    meta={'C': {'name': 'C', 'category': 'c'}},
                    strategies={'C': _fake_strategy_class()})
    assert reg.list_strategies() == ['A', 'C']
    assert reg.last_list_degraded is False
    assert reg.list_strategies(category='c') == ['A', 'C']
    assert reg.list_strategies(category='nope') == []


# ---- 3 依赖容量幂等+version限长 ----
def test_dependency_capacity_idempotent_and_version_cap():
    from core.strategy.strategy_dependency_manager import (
        StrategyDependencyManager)
    m = StrategyDependencyManager()
    for i in range(64):
        m.add_dependency('A', f'D{i}')
    m.add_dependency('A', 'D0')  # 满64相同重加幂等不误杀
    with pytest.raises(ValueError):
        m.add_dependency('A', 'D64')  # 新三元组仍受容量约束
    m.add_dependency('A', 'D0', description='new', replace=True)
    with pytest.raises(ValueError):
        m.register_strategy('V', '1.' + '1' * 300)
    m.register_strategy('V', '1.2.3')
    assert m.get_strategy_version('V') == '1.2.3'


# ---- 4 熔断阈值封顶+消息截断 ----
def test_circuit_breaker_caps_and_message_truncation():
    from core.risk.enhanced_circuit_breaker import (
        CircuitBreakerConfig, EnhancedCircuitBreaker, FailureRecord,
        FailureType)
    from datetime import datetime
    for kw in ({'failure_threshold': 10001},
               {'success_threshold': 10001},
               {'half_open_max_calls': 10001},
               {'minimum_calls': 10001},
               {'minimum_calls': 11, 'window_max_calls': 10}):
        with pytest.raises(ValueError):
            CircuitBreakerConfig(**kw)
    CircuitBreakerConfig(failure_threshold=10000, minimum_calls=10,
                         window_max_calls=10)  # 合法不误杀
    cb = EnhancedCircuitBreaker('t213')
    with pytest.raises(RuntimeError):
        cb.call(lambda: (_ for _ in ()).throw(RuntimeError('x' * 5000)))
    assert len(cb.failure_history[-1].error_message) == 500
    assert len(cb.call_history[-1]['error']) == 500
    rec = FailureRecord(timestamp=datetime.now(),
                        failure_type=FailureType.UNKNOWN,
                        error_message='y' * 900)
    assert len(rec.error_message) == 500


# ---- 5 监控别名冲突+新鲜度 ----
def _monitor():
    from backtest.real_time_backtest_monitor import RealTimeBacktestMonitor
    return RealTimeBacktestMonitor()


def _rets_df(end, n=30):
    return pd.DataFrame(
        {'returns': [0.01] * n},
        index=pd.date_range(end=end, periods=n, freq='B'))


def test_monitor_stale_future_df_degraded():
    mon = _monitor()
    old = mon._calculate_real_time_metrics(_rets_df('2015-06-01'), time.time())
    assert old.degraded is True and 'kdata_stale' in old.degraded_reason
    fut = mon._calculate_real_time_metrics(
        _rets_df(pd.Timestamp.now().normalize() + pd.Timedelta(days=60)),
        time.time())
    assert fut.degraded is True and 'kdata_time_future' in fut.degraded_reason
    fresh = mon._calculate_real_time_metrics(
        _rets_df(pd.Timestamp.now().normalize()), time.time())
    assert fresh.degraded is False


def test_monitor_alias_conflict_degraded():
    from backtest.unified_backtest_engine import UnifiedRiskMetrics
    mon = _monitor()
    df = _rets_df(pd.Timestamp.now().normalize())
    cum = float((1.01 ** 30) - 1)
    legit = {'risk_metrics': UnifiedRiskMetrics(
                 total_return=cum, max_drawdown=0.1, sharpe_ratio=1.0,
                 volatility=0.2, var_95=0.02, win_rate=0.5,
                 profit_factor=1.5),
             'total_return': cum, 'max_drawdown': 0.1, 'total_trades': 3,
             'trade_statistics': {'total_trades': 3},
             'backtest_result': df}
    m = mon._calculate_real_time_metrics(legit, time.time())
    assert m.degraded is False and m.trade_count == 3
    bad = dict(legit, total_return=-0.9, max_drawdown=0.9, total_trades=999)
    m = mon._calculate_real_time_metrics(bad, time.time())
    assert m.degraded is True
    assert 'alias_conflict:total_return' in m.degraded_reason
    assert 'alias_conflict:total_trades' in m.degraded_reason
    assert m.max_drawdown == 0.1 and m.trade_count == 3  # 主源保留
    # cumulative_return别名冲突 + dict型risk_metrics
    m = mon._calculate_real_time_metrics(
        {'risk_metrics': {'total_return': 0.5, 'max_drawdown': 0.1},
         'cumulative_return': -0.5}, time.time())
    assert m.degraded is True and m.cumulative_return == 0.5


# ---- 6 止损止盈陈旧出价 ----
def _ohlcv(end, n=80):
    idx = pd.date_range(end=end, periods=n, freq='B')
    close = np.linspace(10, 11, n)
    return pd.DataFrame(
        {'open': close, 'high': close + 0.1, 'low': close - 0.1,
         'close': close, 'symbol': ['600000.SH'] * n}, index=idx)


def test_stop_take_stale_still_prices_but_degraded():
    from core.stop_loss import AdaptiveStopLoss
    from core.take_profit import AdaptiveTakeProfit
    pos = {'symbol': '600000.SH', 'position': 100}
    sl = AdaptiveStopLoss()
    price = sl.calculate_stop_price(_ohlcv('2015-06-01'), 11.0, dict(pos))
    assert price is not None and 'kdata_stale' in sl.last_degraded
    tp = AdaptiveTakeProfit()
    price = tp.calculate_profit_price(_ohlcv('2015-06-01'), 11.0, dict(pos))
    assert price is not None and 'kdata_stale' in tp.last_degraded
    sl = AdaptiveStopLoss()
    price = sl.calculate_stop_price(
        _ohlcv(pd.Timestamp.now().normalize()), 11.0, dict(pos))
    assert price is not None and not (
        sl.last_degraded and 'kdata_stale' in sl.last_degraded)


# ---- 7 工厂save回滚 ----
def _factory(rows, save_ok, delete_ok=True):
    from core.strategy.strategy_factory import StrategyFactory
    fake = _fake_strategy_class()
    fac = StrategyFactory.__new__(StrategyFactory)
    from loguru import logger
    fac.logger = logger
    fac._instances = {'inst': fake('S1')}
    fac._lock = threading.RLock()
    fac._ensure_database_service = lambda: None
    fac.deleted = []
    fac.database_service = NS(
        list_strategies=lambda limit=5000: rows,
        register_strategy=lambda cls, meta: 42,
        save_strategy_parameters=lambda i, p: save_ok,
        delete_strategy=lambda i: fac.deleted.append(i) or delete_ok)
    return fac


def test_factory_save_param_failure_rolls_back_new_row():
    fac = _factory([], save_ok=False)
    assert fac.save_strategy_to_database('inst') is False
    assert fac.deleted == [42]
    assert fac.last_save_partial is None
    # 回滚也失败:标partial披露
    fac = _factory([], save_ok=False, delete_ok=False)
    assert fac.save_strategy_to_database('inst') is False
    assert 'rollback_failed' in fac.last_save_partial
    # 存量行不删,标partial
    fac = _factory([{'name': 'S1', 'id': 42}], save_ok=False)
    assert fac.save_strategy_to_database('inst') is False
    assert fac.deleted == []
    assert 'existing_row_retained' in fac.last_save_partial
    # 合法保存不误杀
    fac = _factory([], save_ok=True)
    assert fac.save_strategy_to_database('inst') is True
    assert fac.deleted == [] and fac.last_save_partial is None


# ---- 8 base_strategy metadata身份键 ----
def test_base_strategy_metadata_identity_keys(tmp_path):
    fake = _fake_strategy_class()
    s = fake('S1')
    s.metadata = {'version': '1'}
    cfg = {'name': 'S1', 'type': s.strategy_type.value, 'parameters': {},
           'metadata': {'name': 'EVIL', 'database_id': 999,
                        'persisted': True, 'note': 'x'}}
    p = tmp_path / 'c.json'
    p.write_text(json.dumps(cfg), encoding='utf-8')
    assert s.load_config(p) is False
    assert s.metadata == {'version': '1'}
    # 无name冲突:身份键剔除不采信,其余合并
    cfg['metadata'] = {'database_id': 999, 'persisted': True, 'note': 'x'}
    p.write_text(json.dumps(cfg), encoding='utf-8')
    assert s.load_config(p) is True
    assert s.metadata.get('note') == 'x'
    assert 'database_id' not in s.metadata
    assert 'persisted' not in s.metadata
    # save侧剔除身份键,自产自load不拒
    s2 = fake('S1')
    s2.metadata = {'name': 'EVIL', 'database_id': 999, 'persisted': True,
                   'note': 'y'}
    p2 = tmp_path / 'c2.json'
    assert s2.save_config(p2) is True
    saved = json.loads(p2.read_text(encoding='utf-8'))
    assert saved['metadata'] == {'note': 'y'}
    s3 = fake('S1')
    assert s3.load_config(p2) is True
    assert s3.metadata.get('note') == 'y'


# ---- 9 risk_exporter图表 ----
def test_risk_exporter_charts_capped_and_validated():
    from core.risk_exporter import RiskExporter
    ex = RiskExporter.__new__(RiskExporter)
    html = ex._create_sector_risk_chart(
        {'sector_risk': {'A': -5, 'B': float('nan'), 'C': 10, 'D': True}})
    # plotly注解中文被unicode转义,披露以last_chart_degraded为准
    assert any('剔除3个非法值' in n for n in ex.last_chart_degraded)
    big = {f'S{i}': 1 for i in range(20000)}
    html = ex._create_sector_risk_chart({'sector_risk': big})
    assert any('已截断' in n for n in ex.last_chart_degraded)
    assert 'S19999' not in html and 'S999' in html
    html = ex._create_market_risk_chart(
        {'market_risk_history': {'dates': list(range(20000)),
                                 'values': [float('nan')] * 20000}})
    assert any('market_risk' in n and '已截断' in n
               for n in ex.last_chart_degraded)
    html = ex._create_alert_analysis_chart(
        {'alerts': [{'alert_level': 'info'}] * 20000
         + [{'alert_level': ['bad']}, 'notdict']})
    assert any('alerts' in n and '已截断' in n
               for n in ex.last_chart_degraded)
    # 合法不误杀:无降级注解
    ex2 = RiskExporter.__new__(RiskExporter)
    html = ex2._create_sector_risk_chart({'sector_risk': {'A': 3, 'B': 7}})
    assert not getattr(ex2, 'last_chart_degraded', [])
    html = ex2._create_portfolio_risk_chart(
        {'portfolio_risk': {'A': -1.5, 'B': 2}})  # 柱图负值合法
    assert not getattr(ex2, 'last_chart_degraded', [])
