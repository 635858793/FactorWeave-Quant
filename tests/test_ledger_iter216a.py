"""迭代216 A路回归:策略信号身份门/临时文件/版本校验/热重载/
JIT覆盖/panel量门/SimNow/资源清理/合规strip/保证金/缓存键/
熔断平均/监控报告时间。

口径披露:
- 单标的策略数据须带唯一身份列(code/symbol/stock_code/ts_code),
  信号 metadata 须带身份且与数据一致,否则 degraded 不交付不入缓存。
- Graph 带版本要求须传 versions 真校验,Manager 自动传版本表。
- SimNow 裸模板(无 investor)仍可构造,带 investor 空密码拒绝。
- 熔断 average_response_time 无有效样本为 None,失败有效样本也计入。
"""
import contextlib
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest


def _ohlcv(n=60, symbol='600000.SH'):
    idx = pd.date_range(end=pd.Timestamp.now().normalize(),
                        periods=n, freq='B')
    close = np.linspace(10, 20, n)
    df = pd.DataFrame(
        {'open': close, 'high': close * 1.01, 'low': close * 0.99,
         'close': close, 'volume': [1000] * n}, index=idx)
    if symbol is not None:
        df['symbol'] = symbol
    return df


def _sig(ts, md, stype=None, price=10.0, name='S'):
    from core.strategy.base_strategy import StrategySignal, SignalType
    return StrategySignal(
        timestamp=ts, signal_type=stype or SignalType.BUY, price=price,
        confidence=0.5, strategy_name=name, reason='x', metadata=md)


# ---- 1 策略信号身份门 ----
def test_validate_data_requires_identity():
    from core.strategy.builtin_strategies import MAStrategy
    s = MAStrategy()
    ok, errs = s.validate_data(_ohlcv(symbol=None))
    assert ok is False and any('Identity column missing' in e for e in errs)
    assert s.validate_data(_ohlcv()) == (True, [])
    # 裸码与带后缀双列合法不误杀
    d = _ohlcv(); d['code'] = '600000'
    assert s.validate_data(d) == (True, [])


def test_builtin_signals_carry_identity():
    from core.strategy.builtin_strategies import MAStrategy
    from core.strategy.base_strategy import StrategyStatus
    s = MAStrategy()
    s.set_parameter('min_confidence', 0.0)
    s.status = StrategyStatus.RUNNING
    sigs = s.generate_signals(_ohlcv())
    assert sigs and all(
        sig.metadata.get('symbol') == '600000.SH'
        and sig.metadata.get('stock_code') == '600000.SH' for sig in sigs)
    # 无身份数据:不产信号 + degraded
    sigs2 = s.generate_signals(_ohlcv(symbol=None))
    assert sigs2 == [] and s.last_degraded


def test_signals_valid_identity_conflict_window():
    from core.strategy.strategy_engine import StrategyEngine
    from core.strategy.base_strategy import SignalType
    df = _ohlcv()
    ts = df.index[-1].to_pydatetime()
    good = _sig(ts, {'symbol': '600000.SH'})
    assert StrategyEngine._signals_valid([good], 'S', df) is True
    assert StrategyEngine._signals_valid([good], 'S') is True
    # 无身份
    assert StrategyEngine._signals_valid([_sig(ts, {})], 'S', df) is False
    assert StrategyEngine._signals_valid([_sig(ts, {})], 'S') is False
    # 错标的
    assert StrategyEngine._signals_valid(
        [_sig(ts, {'symbol': '000001.SZ'})], 'S', df) is False
    # 同戳冲突对 BUY@9999 + SELL@0.01
    pair = [_sig(ts, {'symbol': '600000.SH'}, SignalType.BUY, 9999.0),
            _sig(ts, {'symbol': '600000.SH'}, SignalType.SELL, 0.01)]
    assert StrategyEngine._signals_valid(pair, 'S', df) is False
    # exact 重复也拒绝
    assert StrategyEngine._signals_valid([good, _sig(
        ts, {'symbol': '600000.SH'})], 'S', df) is False
    # 3650 天前窗外信号
    old = _sig(datetime.now() - timedelta(days=3650),
               {'symbol': '600000.SH'})
    assert StrategyEngine._signals_valid([old], 'S', df) is False
    # 缓存门同口径
    assert StrategyEngine._cached_signals_valid([good], 'S', df) is True
    assert StrategyEngine._cached_signals_valid(
        [_sig(ts, {})], 'S', df) is False
    assert StrategyEngine._cached_signals_valid(
        [good], 'S', _ohlcv(symbol=None)) is False


def _fake_engine(strategy):
    from core.strategy.strategy_engine import StrategyEngine
    eng = object.__new__(StrategyEngine)
    eng.logger = SimpleNamespace(
        info=lambda *a, **k: None, debug=lambda *a, **k: None,
        warning=lambda *a, **k: None, error=lambda *a, **k: None)
    eng.cache = SimpleNamespace(
        store={}, get=lambda k: eng.cache.store.get(k),
        put=lambda k, v, **kw: eng.cache.store.__setitem__(k, v),
        delete=lambda k: eng.cache.store.pop(k, None))
    eng._strategy_update_lock = threading.RLock()
    eng._stats_lock = threading.Lock()
    eng._execution_stats = {
        'total_executions': 0, 'successful_executions': 0,
        'failed_executions': 0, 'total_execution_time': 0.0,
        'cache_hits': 0, 'cache_misses': 0}
    eng._strategy_params_override = {}
    eng._code_fingerprint_cache = {}
    eng._auto_submit_orders = False
    eng.performance_monitor = SimpleNamespace(
        measure_time=lambda name: contextlib.nullcontext())
    eng.database_service = None
    eng._database_service_initialized = True
    eng._shutdown = False
    eng.registry = SimpleNamespace()
    eng._factory = lambda: SimpleNamespace(
        create_strategy=lambda name, register=False: strategy)
    return eng


class _FakeStrategy:
    name = 'S'
    status = 'running'
    parameters = {}
    last_degraded = None

    def __init__(self, signals):
        self._signals = signals
        self.calls = 0

    def get_required_columns(self):
        return ['close']

    def get_parameters_dict(self):
        return {}

    def generate_signals(self, data):
        self.calls += 1
        return list(self._signals)


def test_engine_identity_gate_end_to_end():
    df = _ohlcv()
    ts = df.index[-1].to_pydatetime()
    # 合法带身份:success + 入缓存 + 二次 cache_hit
    strat = _FakeStrategy([_sig(ts, {'symbol': '600000.SH'})])
    eng = _fake_engine(strat)
    sigs, info = eng.execute_strategy('S', df, save_to_db=False)
    assert info['success'] is True and len(sigs) == 1
    sigs2, info2 = eng.execute_strategy('S', df, save_to_db=False)
    assert info2['cache_hit'] is True and strat.calls == 1
    # 无身份数据:degraded、success False、不交付、不入缓存
    strat2 = _FakeStrategy([_sig(ts, {'symbol': '600000.SH'})])
    eng2 = _fake_engine(strat2)
    sigs3, info3 = eng2.execute_strategy(
        'S', _ohlcv(symbol=None), save_to_db=False)
    assert sigs3 == [] and info3['success'] is False
    assert 'identity' in str(info3.get('degraded'))
    assert eng2.cache.store == {}
    # 信号无身份:degraded 不交付不入缓存
    strat3 = _FakeStrategy([_sig(ts, {})])
    eng3 = _fake_engine(strat3)
    sigs4, info4 = eng3.execute_strategy('S', df, save_to_db=False)
    assert sigs4 == [] and info4['success'] is False
    assert info4.get('degraded') and eng3.cache.store == {}


# ---- 2 save_config symlink ----
def test_save_config_tmp_symlink_not_followed(tmp_path):
    from core.strategy.builtin_strategies import MAStrategy
    victim = tmp_path / 'victim.txt'
    victim.write_text('keep')
    dest = tmp_path / 'cfg.json'
    (tmp_path / 'cfg.json.tmp').symlink_to(victim)
    s = MAStrategy()
    assert s.save_config(dest) is True
    assert victim.read_text() == 'keep'
    assert dest.exists() and 'MA' in dest.read_text()
    # 目标本身是 symlink:替换链接本身,不写穿
    dest2 = tmp_path / 'link.json'
    dest2.symlink_to(victim)
    assert s.save_config(dest2) is True
    assert victim.read_text() == 'keep'
    assert not dest2.is_symlink()


# ---- 3 依赖版本校验 ----
def test_dependency_graph_version_checked():
    from core.strategy.strategy_dependency_manager import (
        StrategyDependencyGraph, StrategyDependency, DependencyType,
        StrategyDependencyManager)
    g = StrategyDependencyGraph()
    g.add_dependency(StrategyDependency(
        'a', 'b', DependencyType.REQUIRED, '>=2.0.0'))
    ok, errs = g.validate_dependencies(['a', 'b'])
    assert ok is False and any('版本' in e for e in errs)
    ok, _ = g.get_execution_order(['a', 'b'])
    assert ok is False
    ok, errs = g.validate_dependencies(['a', 'b'], versions={'b': '1.5.0'})
    assert ok is False and errs
    ok, errs = g.validate_dependencies(['a', 'b'], versions={'b': '2.1.0'})
    assert ok is True, errs
    ok, order = g.get_execution_order(['a', 'b'], versions={'b': '2.1.0'})
    assert ok is True and order.index('b') < order.index('a')
    # 无版本要求不误杀
    g2 = StrategyDependencyGraph()
    g2.add_dependency(StrategyDependency('a', 'b', DependencyType.REQUIRED))
    assert g2.validate_dependencies(['a', 'b'])[0] is True
    assert g2.get_execution_order(['a', 'b'])[0] is True
    # Manager 自动传版本表
    m = StrategyDependencyManager()
    m.register_strategy('a', '1.0.0'); m.register_strategy('b', '1.5.0')
    m.add_dependency('a', 'b', DependencyType.REQUIRED, '>=2.0.0')
    assert m.validate_strategies(['a', 'b'])[0] is False
    assert m.get_execution_order(['a', 'b'])[0] is False


# ---- 4 热重载注册校验/strip ----
def test_hot_reloader_register_validation_and_strip():
    from core.strategy.strategy_hot_reloader import StrategyHotReloader
    hr = StrategyHotReloader()
    for args in [('x', '', 'Cls'), ('x', 'mod', ''), ('x', 'mod', 'not ident'),
                 ('x', 'mo d', 'Cls'), ('x', None, 'Cls'),
                 ('x', 'mod', None)]:
        with pytest.raises(ValueError):
            hr.register_strategy(*args)
    with pytest.raises(ValueError):
        hr.register_strategy('x', 'mod', 'Cls', version='banana')
    with pytest.raises(ValueError):
        hr.register_strategy('x', 'mod', 'Cls', version='')
    hr.register_strategy('  strat_a  ', ' some.module ', ' MyCls ',
                         version=' 1.2.3 ')
    info = hr.get_strategy_info('strat_a')
    assert info is not None and info.module_path == 'some.module'
    assert info.class_name == 'MyCls' and info.version == '1.2.3'
    assert hr.get_strategy_info('  strat_a ') is not None
    # 带空白注销命中
    assert hr.unregister_strategy('  strat_a  ') is True
    assert hr.get_strategy_info('strat_a') is None


# ---- 5 AutoJIT ----
def test_auto_jit_same_name_diff_impl_rejected():
    from backtest.auto_jit_decorator import AutoJIT
    aj = AutoJIT.__new__(AutoJIT)
    aj._initialized = False
    aj.__init__()

    def f(x):
        return x + 1

    def j1(x):
        return x + 1

    def j2(x):
        return x + 2

    aj.register_function('fn216', f, j1, description='d', category='math')
    aj.record_call('fn216', True, 0.5)
    # 完全相同幂等保计数
    aj.register_function('fn216', f, j1, description='d', category='math')
    assert aj.get_performance_stats()['fn216']['calls'] == 1
    assert aj.get_all_functions()['fn216']['call_count'] == 1
    # 同名同原函数异 JIT 默认拒绝
    with pytest.raises(ValueError):
        aj.register_function('fn216', f, j2, description='d', category='math')
    with pytest.raises(ValueError):
        aj.register_function('fn216', f, j1, description='other',
                             category='math')
    # 显式 replace 换实现且双表计数同步清零
    aj.register_function('fn216', f, j2, description='d', category='math',
                         replace=True)
    assert aj.get_function('fn216') is j2
    assert aj.get_performance_stats()['fn216']['calls'] == 0
    assert aj.get_all_functions()['fn216']['call_count'] == 0
    aj.record_call(' fn216 ', False, 0.25)
    assert aj.get_all_functions()['fn216']['call_count'] == 1
    assert aj.get_all_functions()['fn216']['total_time'] == \
        aj.get_performance_stats()['fn216']['total_time'] == 0.25
    # description/category 类型校验
    with pytest.raises(ValueError):
        aj.register_function('g216', f, j1, description=123)
    with pytest.raises(ValueError):
        aj.register_function('g216', f, j1, category='')
    with pytest.raises(ValueError):
        aj.register_function('g216', f, j1, category=None)


# ---- 6 panel 量门 ----
def test_panel_volume_gate_false_string():
    from backtest.panel_engine import run_panel_backtest
    n = 5
    price = np.full((n, 1), 10.0)
    sig = np.zeros((n, 1)); sig[1, 0] = 1
    kw = dict(volume=np.zeros((n, 1)))
    r_off = run_panel_backtest(['600519'], price, price.copy(), sig,
                               use_volume_gate='false', **kw)
    assert not any('volume gate' in w for w in r_off.warnings)
    r_on = run_panel_backtest(['600519'], price, price.copy(), sig,
                              use_volume_gate='true', **kw)
    assert any('volume gate' in w for w in r_on.warnings)
    with pytest.raises(ValueError):
        run_panel_backtest(['600519'], price, price.copy(), sig,
                           use_volume_gate='banana', **kw)


# ---- 7 SimNow ----
def test_simnow_identity_password_front_env():
    from core.trading.simnow_config import (
        SimNowConfig, SimNowEnvironment, SimNowAccountCreator,
        SimNowEnvironmentInfo)
    cfg = SimNowConfig(investor_id=' 12345 ', password='pw')
    assert cfg.investor_id == '12345'
    acct = SimNowAccountCreator.create_simnow_account(' 12345 ', 'pw')
    assert acct.account_id.endswith('_12345')
    assert acct.ctp_investor_id == '12345'
    with pytest.raises(ValueError):
        SimNowConfig(investor_id='12345', password='')
    with pytest.raises(ValueError):
        SimNowAccountCreator.create_simnow_account('12345', '  ')
    with pytest.raises(ValueError):
        SimNowConfig(trade_front='http://evil')
    with pytest.raises(ValueError):
        SimNowConfig(trade_front='tcp://host:99999')
    with pytest.raises(ValueError):
        SimNowConfig(quote_front='tcp://:10131')
    # 裸模板仍可构造
    assert SimNowConfig().trade_front.startswith('tcp://')
    # 未知环境抛错不返裸 {}
    with pytest.raises(ValueError):
        SimNowEnvironmentInfo.get_environment_info('nope')
    with pytest.raises(ValueError):
        SimNowEnvironmentInfo.get_environment_info(123)
    assert SimNowEnvironmentInfo.get_environment_info('group_1')['name']
    # 自定义 front 不静默覆盖
    c = SimNowConfig(trade_front='tcp://custom.example:1234')
    c.set_environment(SimNowEnvironment.GROUP_2)
    assert c.trade_front == 'tcp://custom.example:1234'
    assert c.fronts_custom_kept is True
    assert c.quote_front.endswith(':10133')  # 非自定义随环境更新
    c.set_environment(SimNowEnvironment.GROUP_3,
                      overwrite_custom_fronts=True)
    assert c.trade_front.endswith(':10134')
    assert c.fronts_custom_kept is False
    # 默认 front 随环境更新
    c2 = SimNowConfig()
    c2.set_environment(SimNowEnvironment.ENV_7X24)
    assert c2.trade_front.endswith(':10201')


# ---- 8 资源临时文件 ----
def test_resource_temp_file_scope(tmp_path):
    from backtest.resource_manager import BacktestResourceManager
    mgr = BacktestResourceManager()
    inside = tmp_path / 'x.tmp'
    inside.write_text('x')
    mgr.register_temp_file(inside)
    assert mgr.cleanup_all() is True and not inside.exists()
    # 目录外拒绝
    mgr2 = BacktestResourceManager()
    outside = tmp_path.parent / 'outside216.txt'
    # tmp_path 本身在系统临时目录下,构造真正外部路径用 cwd
    import pathlib
    ext = pathlib.Path.cwd() / 'outside216_do_not_delete.txt'
    ext.write_text('keep')
    try:
        with pytest.raises(ValueError):
            mgr2.register_temp_file(ext)
        assert ext.exists()
        # symlink 指向外部同样拒绝
        link = tmp_path / 'link.tmp'
        link.symlink_to(ext)
        with pytest.raises(ValueError):
            mgr2.register_temp_file(link)
        # 显式 allow_external 才登记
        mgr2.register_temp_file(ext, allow_external=True)
        assert mgr2.cleanup_all() is True and not ext.exists()
    finally:
        if ext.exists():
            ext.unlink()
    # 管理器自建
    mgr3 = BacktestResourceManager()
    p = mgr3.create_temp_file()
    assert p.exists()
    assert mgr3.cleanup_all() is True and not p.exists()


# ---- 9 合规 strip + 保证金 ----
def test_compliance_id_strip_query(tmp_path):
    from core.risk.compliance_audit_logger import (
        ComplianceAuditLogger, AuditRecord, EventType)
    log = ComplianceAuditLogger(db_path=str(tmp_path / 'a.db'))
    rec = AuditRecord(event_id='evt216', timestamp=datetime.now(),
                      event_type=EventType.DATA_ACCESS, success=True,
                      user_id='  alice  ', plugin_id=' plug1 ')
    assert rec.user_id == 'alice' and rec.plugin_id == 'plug1'
    log._log_record(rec)
    assert log.query_records(user_id='alice')
    assert log.query_records(user_id='  alice  ')
    assert log.query_records(plugin_id=' plug1')
    assert not log.query_records(user_id='bob')


def test_futures_margin_ratio_positive():
    from core.trading.order_validator import OrderValidator
    v = OrderValidator.__new__(OrderValidator)
    for mr, passed in [(0, False), (0.0, False), (-0.1, False),
                       (1.5, False), (0.1, True), (1, True)]:
        order = SimpleNamespace(margin_ratio=mr, contract_multiplier=10,
                                order_id='o1')
        r = v._validate_futures_order(order)
        assert r.passed is passed, mr


# ---- 10 SmartDataCache 键 ----
def test_smart_cache_nan_and_empty_keys():
    from backtest.async_io_manager import SmartDataCache
    c = SmartDataCache(max_memory_mb=10)
    assert c.put(float('nan'), b'x') is False
    assert c.put(float('inf'), b'x') is False
    assert c.put('', b'x') is False
    assert c.put('   ', b'x') is False
    assert c.put(('k', float('nan')), b'x') is False
    assert c.get(float('nan')) is None
    assert c.put('k', b'x') is True and c.get('k') == b'x'
    assert c.put(1.5, b'y') is True and c.get(1.5) == b'y'
    assert c.put(0, b'z') is True and c.get(0) == b'z'


# ---- 11 熔断平均 ----
def test_circuit_breaker_average_none_without_valid():
    from core.risk.enhanced_circuit_breaker import EnhancedCircuitBreaker
    cb = EnhancedCircuitBreaker('t216')
    assert cb.metrics.average_response_time is None
    cb.record_success(float('nan'))
    cb.record_success(-1)
    assert cb.metrics.average_response_time is None
    rep = cb.get_health_report()
    assert rep['metrics']['average_response_time'] is None
    assert rep['degraded']
    # 首个有效样本不被假零稀释
    cb.record_success(2.0)
    assert cb.metrics.average_response_time == 2.0
    assert cb.get_health_report()['metrics']['average_response_time'] == 2.0
    # 失败有效样本计入
    cb2 = EnhancedCircuitBreaker('t216b')
    cb2.record_failure(RuntimeError('x'), response_time=1.0)
    assert cb2.metrics.average_response_time == 1.0


# ---- 12 监控报告时间 ----
def test_order_monitor_report_future_and_aware():
    from core.trading.order_monitor import (
        OrderMonitor, OrderAlert, AlertLevel)
    from core.trading.order_models import OrderStatus
    from collections import deque
    mon = OrderMonitor.__new__(OrderMonitor)
    mon._alerts = deque(maxlen=1000)
    mon._monitoring_enabled = True
    mon._last_check_time = datetime.now(timezone.utc)
    mon.last_check_error = None
    mon._config = {'check_interval': 300}
    now = datetime.now(timezone.utc)
    def alert(aid, t):
        return OrderAlert(alert_id=aid, order_id='o1',
                          alert_level=AlertLevel.WARNING,
                          alert_type='T', alert_message='m',
                          alert_time=t, order_info={})
    mon._alerts.append(alert('recent-aware', now - timedelta(minutes=5)))
    mon._alerts.append(alert('recent-naive',
                             datetime.now() - timedelta(minutes=5)))
    mon._alerts.append(alert('future', now + timedelta(hours=2)))
    mon._alerts.append(alert('old', now - timedelta(hours=2)))
    orders = [
        SimpleNamespace(create_time=now - timedelta(minutes=10),
                        order_status=OrderStatus.FILLED),
        SimpleNamespace(create_time=now + timedelta(hours=1),
                        order_status=OrderStatus.FILLED),
    ]
    mon.repository = SimpleNamespace(
        get_active_orders=lambda: [],
        iter_orders=lambda q: iter(orders))
    rep = mon.generate_monitoring_report()
    assert 'error' not in rep, rep
    assert rep['alerts']['total'] == 2
    assert rep['alerts']['future_excluded'] == 1
    assert rep['recent_orders']['total'] == 1
    assert rep['daily_orders']['total'] == 1
    assert rep['degraded'] and 'future' in rep['degraded']
