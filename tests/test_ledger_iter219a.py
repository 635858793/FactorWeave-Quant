"""迭代219 A路回归:CTP配置/生命周期终态/信号校准篡改/监听器/
订单监控超时上界/JIT注册校验。坏输入拒绝+合法输入不误杀。"""
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest


# ---------- P2-1 CTPConfigManager ----------
def test_ctp_register_no_silent_overwrite_and_validation():
    from core.trading.interfaces.ctp_config import CTPConfig, CTPConfigManager
    m = CTPConfigManager()
    assert m.register_config(
        'live', CTPConfig(broker_id='B1', use_simulation=False)) is True
    # 同名静默覆盖(模拟/实盘翻转)拒绝,现值不变
    with pytest.raises(ValueError):
        m.register_config('live', CTPConfig(broker_id='EVIL',
                                            use_simulation=True))
    got = m.get_config('live')
    assert got.broker_id == 'B1' and got.use_simulation is False
    # 显式 replace 才覆盖
    assert m.register_config('live', CTPConfig(broker_id='B2'),
                             replace=True) is True
    assert m.get_config('live').broker_id == 'B2'
    # name strip 同口径:带空格注册/读取同一键,不产生影子配置
    assert m.register_config(' sim ', CTPConfig(broker_id='S1')) is True
    assert m.get_config('sim').broker_id == 'S1'
    assert m.get_config(' sim ').broker_id == 'S1'
    with pytest.raises(ValueError):
        m.register_config(' sim', CTPConfig(broker_id='S2'))
    # 坏 name / 非 CTPConfig 冒充拒绝
    for bad_name in ('', '   ', 123, None):
        with pytest.raises(ValueError):
            m.register_config(bad_name, CTPConfig())
    for bad_cfg in ({'x': 1}, None, 'cfg', SimpleNamespace(broker_id='X')):
        with pytest.raises(ValueError):
            m.register_config('other', bad_cfg)
    with pytest.raises(ValueError):
        m.register_config('other', CTPConfig(), replace='banana')
    assert m.get_config('other') is None
    assert m.get_config(123) is None


def test_ctp_capacity_and_default_deepcopy():
    from core.trading.interfaces import ctp_config as mod
    from core.trading.interfaces.ctp_config import CTPConfig, CTPConfigManager
    m = CTPConfigManager()
    for i in range(512):
        m.register_config(f'c{i}', CTPConfig())
    with pytest.raises(ValueError):
        m.register_config('one_more', CTPConfig())
    # 满容量时 replace 已有仍可
    assert m.register_config('c0', CTPConfig(broker_id='R'),
                             replace=True) is True
    # 默认配置深拷贝:改实例默认不污染模块级默认/其他实例
    m2 = CTPConfigManager()
    m2._default_config.broker_id = 'POLLUTED'
    assert mod.DEFAULT_CTP_CONFIG.broker_id == ''
    assert CTPConfigManager().get_config('default').broker_id == ''
    # set_default 须 CTPConfig 且断活引用
    with pytest.raises(ValueError):
        m2.set_default_config({'x': 1})
    cfg = CTPConfig(broker_id='D1')
    assert m2.set_default_config(cfg) is True
    cfg.broker_id = 'MUTATED'
    assert m2.get_config('default').broker_id == 'D1'
    # 注册后改原对象不影响已存配置
    cfg2 = CTPConfig(broker_id='K1', use_simulation=False)
    m3 = CTPConfigManager()
    m3.register_config('k', cfg2)
    cfg2.broker_id = 'MUTATED'
    cfg2.use_simulation = True
    assert m3.get_config('k').broker_id == 'K1'
    assert m3.get_config('k').use_simulation is False


# ---------- P2-2 lifecycle ----------
def _fake_strategy(name, status_marker='absent'):
    s = SimpleNamespace(name=name, metadata={},
                        get_parameters_dict=lambda: {})
    if status_marker != 'absent':
        s.status = status_marker
    return s


def test_lifecycle_terminal_strategy_not_revived():
    from core.strategy.base_strategy import StrategyStatus
    from core.strategy.lifecycle_manager import StrategyLifecycleManager
    for st in (StrategyStatus.STOPPED, StrategyStatus.COMPLETED,
               StrategyStatus.ERROR, 'stopped', 'terminated', 'failed',
               'done', ' COMPLETED ', 'banana'):
        lm = StrategyLifecycleManager()
        assert lm.register_strategy_instance(
            _fake_strategy('s', st)) is False, st
        assert lm.get_strategy_lifecycle('s') is None
    # 合法:非终态/无 status 属性不误杀
    for st in (StrategyStatus.INACTIVE, StrategyStatus.ACTIVE,
               StrategyStatus.PAUSED, 'running', 'absent', None):
        lm = StrategyLifecycleManager()
        assert lm.register_strategy_instance(
            _fake_strategy('s', st)) is True, st


def test_lifecycle_name_strip_consistent():
    from core.strategy.lifecycle_manager import (
        LifecycleStage, StrategyLifecycleManager)
    lm = StrategyLifecycleManager()
    assert lm.register_strategy_instance(
        _fake_strategy('  spaced  ')) is True
    assert lm.get_strategy_lifecycle('spaced') is not None
    assert lm.get_strategy_lifecycle('  spaced  ') is not None
    assert lm.update_strategy_stage(
        ' spaced ', LifecycleStage.CONFIGURED, success=True) is True
    assert lm.get_strategy_lifecycle('spaced').current_stage \
        is LifecycleStage.CONFIGURED
    assert lm.remove_strategy_instance('  spaced ') is True
    assert lm.get_strategy_lifecycle('spaced') is None
    # 非字符串/空名不崩
    assert lm.get_strategy_lifecycle(123) is None
    assert lm.get_strategy_lifecycle('  ') is None
    assert lm.update_strategy_stage(
        None, LifecycleStage.CONFIGURED, success=True) is False
    assert lm.remove_strategy_instance(123) is False


# ---------- P2-3 signal adapters ----------
def _signal(**meta):
    from analysis.pattern_base import SignalType
    from core.strategy.base_strategy import StrategySignal
    md = {'symbol': '600000.SH', 'account_id': 'A1', 'user_id': 'U1'}
    md.update(meta)
    return StrategySignal(
        timestamp=datetime.now(), signal_type=SignalType.BUY, price=10.0,
        confidence=0.8, strategy_name='S', reason='r', position_size=100,
        metadata=md)


def test_signal_calibrated_tamper_rejected_both_converters():
    from core.trading.signal_adapters import (
        SignalToOrderConverter, convert_strategy_to_trading_signal)
    # 合法信号不误杀,calibrated 恒 False
    ok = convert_strategy_to_trading_signal(_signal(), symbol='600000.SH')
    assert ok.metadata['confidence_calibrated'] is False
    req = SignalToOrderConverter.convert(_signal())
    assert req is not None
    assert req.metadata['confidence_calibrated'] is False
    # 构造后篡改属性
    sig = _signal()
    sig.confidence_calibrated = True
    with pytest.raises(ValueError):
        convert_strategy_to_trading_signal(sig, symbol='600000.SH')
    assert SignalToOrderConverter.convert(sig) is None
    # metadata 夹带
    sig2 = _signal(confidence_calibrated=True)
    with pytest.raises(ValueError):
        convert_strategy_to_trading_signal(sig2, symbol='600000.SH')
    assert SignalToOrderConverter.convert(sig2) is None
    # 字符串真值夹带同样拒绝
    sig3 = _signal(confidence_calibrated='true')
    with pytest.raises(ValueError):
        convert_strategy_to_trading_signal(sig3, symbol='600000.SH')
    assert SignalToOrderConverter.convert(sig3) is None


def test_signal_order_converter_quantity_cap():
    from core.trading.signal_adapters import SignalToOrderConverter
    sig = _signal()
    sig.position_size = 10 ** 18
    assert SignalToOrderConverter.convert(sig) is None
    sig.position_size = 10 ** 9 + 1
    assert SignalToOrderConverter.convert(sig) is None
    # 上限内合法数量不误杀
    sig.position_size = 10 ** 9
    req = SignalToOrderConverter.convert(sig)
    assert req is not None and req.order_quantity == 10 ** 9


# ---------- P3-1 add_listener ----------
def _registry():
    from loguru import logger
    from core.strategy.strategy_registry import StrategyRegistry
    r = StrategyRegistry.__new__(StrategyRegistry)
    r._lock = threading.RLock()
    r._listeners = []
    r.logger = logger
    return r


def test_add_listener_validation_and_receipt():
    r = _registry()
    assert r.add_listener(123) is False
    assert r.add_listener(None) is False
    assert r.add_listener('x') is False

    async def al(*a):
        pass
    assert r.add_listener(al) is False
    assert r._listeners == []
    calls = []
    fn = lambda *a: calls.append(a)  # noqa: E731
    assert r.add_listener(fn) is True
    assert r.add_listener(fn) is True  # 幂等
    assert r._listeners == [fn]
    r._notify_listeners('register', 's', {})
    assert len(calls) == 1


def test_add_listener_capacity_receipt():
    r = _registry()
    r._listeners = [(lambda *a: None) for _ in range(256)]
    new = lambda *a: None  # noqa: E731
    assert r.add_listener(new) is False
    assert new not in r._listeners and len(r._listeners) == 256


# ---------- P3-2 order monitor timeout bound ----------
def _monitor():
    from core.trading.order_monitor import OrderMonitor
    om = OrderMonitor.__new__(OrderMonitor)
    om._config = {'alert_threshold': {}, 'pending_timeout': 300,
                  'check_interval': 60}
    om._check_interval = 60
    om._monitoring_enabled = False
    om._disposed = False
    return om


def test_order_monitor_timeout_upper_bound():
    om = _monitor()
    for key in ('pending_timeout', 'submitted_timeout',
                'partial_fill_timeout', 'check_interval'):
        assert om.update_config({key: 1e308}) is False, key
        assert om.update_config({key: 86400 * 30 + 1}) is False, key
    # 拒绝不改现值
    assert om._config['pending_timeout'] == 300
    assert om._check_interval == 60
    # 上界内合法不误杀(含恰等于上界)
    assert om.update_config({'pending_timeout': 86400 * 30}) is True
    assert om._config['pending_timeout'] == 86400 * 30
    assert om.update_config({'check_interval': 30}) is True
    assert om._check_interval == 30


# ---------- P3-3 JIT optimizer register ----------
def _jit():
    from backtest.jit_optimizer import JITOptimizer
    j = JITOptimizer.__new__(JITOptimizer)
    j._lock = threading.RLock()
    j._compiled_functions = {}
    j._jit_functions = {}
    j._jit_usage_stats = {}
    j._compile_count = 0
    return j


def test_jit_register_validation():
    j = _jit()

    def f():
        return 1

    async def af():
        return 1

    def gen():
        yield 1

    with pytest.raises((TypeError, ValueError)):
        j.register_auto_jit_function('bad', 123)
    with pytest.raises((TypeError, ValueError)):
        j.register_auto_jit_function('bad', af)
    with pytest.raises((TypeError, ValueError)):
        j.register_auto_jit_function('bad', gen)
    for bad_name in (123, '', '   ', None):
        with pytest.raises(ValueError):
            j.register_auto_jit_function(bad_name, f)
    with pytest.raises(ValueError):
        j.register_auto_jit_function('g', f, description=123)
    for bad_cat in (123, '', '  ', None):
        with pytest.raises(ValueError):
            j.register_auto_jit_function('g', f, category=bad_cat)
    assert j._compiled_functions == {}
    # 合法注册+同名同函数同描述幂等不误杀
    assert j.register_auto_jit_function(
        ' g ', f, description='desc', category='cat') == 'g'
    assert j.register_auto_jit_function(
        'g', f, description='desc', category='cat') == 'g'
    assert j._jit_usage_stats['g']['function_name'] == 'desc'


def test_jit_register_desc_conflict_and_capacity_disambiguation():
    j = _jit()

    def f():
        return 1

    def f2():
        return 2

    j.register_auto_jit_function('g', f, description='old')
    # 同名同函数异描述拒绝,描述与统计不陈旧分叉
    with pytest.raises(ValueError):
        j.register_auto_jit_function('g', f, description='NEW')
    assert j._jit_functions['g'] == 'old'
    assert j._jit_usage_stats['g']['function_name'] == 'old'
    # 容量满时消歧新名不得绕过 512
    j._compiled_functions = {f'k{i}': f for i in range(512)}
    j._jit_functions = {}
    j._jit_usage_stats = {}
    with pytest.raises(ValueError):
        j.register_auto_jit_function('k0', f2)
    assert len(j._compiled_functions) == 512
    # 容量未满时同名异函数消歧仍可用
    j2 = _jit()
    j2.register_auto_jit_function('h', f, description='a')
    name = j2.register_auto_jit_function('h', f2, description='b')
    assert name != 'h' and j2._compiled_functions[name] is f2
    assert j2._compiled_functions['h'] is f
