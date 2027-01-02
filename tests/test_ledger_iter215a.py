"""迭代215 A路回归:符号/终态/身份/标记/去重等 fail-closed 修复。

口径披露:
- risk_manager 金额别名带符号比,quantity/side/金额符号三互核;
  一致空头(amount/qty 负+side=short)买入平空识别、卖出不豁免。
- enhanced check_order_risk 终态/失败标记/陈旧未来时间戳不
  passed;无 status 旧契约与 pending 照常。
- position_manager 信号身份必填互核、标记门、account 互核,
  quantity/qty/shares 与 volume 上限取 min 披露 caps。
- money_manager position_info 标记/身份/时间戳门返 0;data 真
  校验,定量不用 data 经 data_status/degraded 明示。
- validator trades status 白名单+标记计坏,order_id 同 id 异价
  计坏(同价部分成交合法)。
- position_direction 显式 flat/零量返 0,None/空 dict 默认多头;
  stop_loss side=flat 拒绝。
- optimizer metrics 入库 deepcopy;IdempotencyRegistry 容量与
  claim 键校验;risk_control fallback 用配置比例(默认 95 不变);
  lifecycle success+失败标记不推进、未知 old 拒绝;
  events 别名互核/filled 量>0/create 核 symbol;
  resource 注册去重;risk_alert cooldown 非法回退 300 披露。
"""
import threading
from datetime import datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest


# ---- P1-1 risk_manager ----
def _rm(positions):
    from core.risk_manager import RiskManager
    rm = RiskManager()
    assert rm.initialize()
    rm.current_positions = positions
    return rm


def test_risk_manager_sign_triple_check():
    from core.risk_manager import RiskManager
    pa = RiskManager._position_amount
    assert pa('600000.SH', {'amount': 1000,
                            'market_value': -1000}) is None
    assert pa('600000.SH', {'amount': 1000, 'quantity': -100,
                            'price': 10}) is None
    assert pa('600000.SH', {'amount': 1000, 'side': 'short'}) is None
    assert pa('600000.SH', {'quantity': -100, 'side': 'long',
                            'price': 10}) is None
    # 仅股数分支价格别名冲突
    assert pa('600000.SH', {'quantity': 100, 'price': 10,
                            'current_price': 20}) is None
    # 一致空头/多头合法
    assert pa('600000.SH', {'amount': -1000, 'quantity': -100,
                            'price': 10, 'side': 'short'}) == -1000
    assert pa('600000.SH', {'amount': 1000, 'quantity': 100,
                            'price': 10, 'side': 'long'}) == 1000


def test_risk_manager_short_sell_not_close_exempt_buy_cover_ok():
    short = {'600000.SH': {'amount': -90000, 'quantity': -9000,
                           'price': 10, 'side': 'short'}}
    assert _rm(short).check_trade(
        -1, 10.0, 100000, is_closing=True,
        stock_code='600000.SH', amount=90000) is False
    assert _rm(short).check_trade(
        1, 10.0, 100000, is_closing=True,
        stock_code='600000.SH', amount=90000) is True
    long = {'600000.SH': {'amount': 90000, 'quantity': 9000,
                          'price': 10, 'side': 'long'}}
    assert _rm(long).check_trade(
        -1, 10.0, 100000, is_closing=True,
        stock_code='600000.SH', amount=90000) is True


# ---- P1-2 enhanced_risk_monitor ----
def test_check_order_risk_terminal_marker_timestamp_gate():
    from core.risk_monitoring.enhanced_risk_monitor import (
        EnhancedRiskMonitor)
    mon = EnhancedRiskMonitor({})
    base = {'stock_code': '600000.SH', 'price': 10, 'quantity': 100,
            'side': 'sell'}
    assert mon.check_order_risk(dict(base))['passed'] is True
    assert mon.check_order_risk(
        {**base, 'status': 'pending'})['passed'] is True
    assert mon.check_order_risk(
        {**base, 'status': 'pending',
         'timestamp': datetime.now()})['passed'] is True
    for extra in ({'status': 'filled'}, {'status': 'cancelled'},
                  {'order_status': 'failed'},
                  {'status': 'rejected'}, {'status': 'expired'},
                  {'success': False}, {'degraded': True},
                  {'error': 'boom'}, {'error_code': 'X'},
                  {'timestamp': datetime.now() - timedelta(days=30)},
                  {'timestamp': datetime.now() + timedelta(days=1)}):
        r = mon.check_order_risk({**base, **extra})
        assert r['passed'] is False, extra
        assert r['violations'], extra


# ---- P2-3 position_manager ----
def _pm(account=None):
    from core.position_manager import PositionManager
    return PositionManager(
        account=account or SimpleNamespace(available_cash=100000.0))


def _sig215(**kw):
    base = dict(symbol='600000.SH', signal_type='buy', price=10.0,
                timestamp=datetime.now(), strength=0.8)
    base.update(kw)
    return SimpleNamespace(**base)


def test_position_manager_identity_marker_account_caps():
    assert _pm()._get_buy_num(_sig215()) == 9900
    assert _pm()._get_buy_num(SimpleNamespace(
        signal_type='buy', price=10.0, timestamp=datetime.now(),
        strength=0.8)) == 0  # 身份必填
    assert _pm()._get_buy_num(
        _sig215(stock_code='000001.SZ')) == 0
    assert _pm()._get_buy_num(_sig215(status='failed')) == 0
    assert _pm()._get_buy_num(_sig215(success=False)) == 0
    assert _pm()._get_buy_num(_sig215(degraded=True)) == 0
    assert _pm(SimpleNamespace(
        available_cash=100000.0, account_id='a2'))._get_buy_num(
        _sig215(account_id='a1')) == 0
    assert _pm(SimpleNamespace(
        available_cash=100000.0, account_id='a1'))._get_buy_num(
        _sig215(account_id='a1')) == 9900
    pm = _pm()
    assert pm._get_buy_num(_sig215(
        volume=1000, quantity=300, qty=500, shares=200)) == 200
    assert pm.last_buy_num_caps['share_cap'] == 200
    assert pm.last_buy_num_caps['quantity_cap'] == 300
    assert pm.last_buy_num_caps['volume_cap'] == 1000


# ---- P2-4 money_manager ----
def test_money_manager_position_info_and_data_gates():
    from core.money_manager import EnhancedMoneyManager

    def run(data=None, info=None):
        mm = EnhancedMoneyManager()
        return mm, mm.calculate_position_size(
            data, 10.0, 9.0, 100000.0, position_info=info)

    mm, size = run(info={'equity': 100000, 'positions': {}})
    assert size > 0
    assert 'not_used_for_sizing' in mm.last_position_size_degraded
    for info in (
            {'equity': 100000, 'positions': {}, 'success': False},
            {'equity': 100000, 'positions': {}, 'degraded': True},
            {'equity': 100000, 'positions': {}, 'error': 'x'},
            {'equity': 100000, 'positions': {},
             'symbol': '600000.SH', 'stock_code': '000001.SZ'},
            {'equity': 100000, 'positions': {},
             'timestamp': datetime.now() - timedelta(days=30)},
            {'equity': 100000, 'positions': {},
             'timestamp': datetime.now() + timedelta(days=1)}):
        _, size = run(info=info)
        assert size == 0, info
    _, size = run(info={'equity': 100000, 'positions': {},
                        'timestamp': datetime.now()})
    assert size > 0
    assert run(data='junk')[1] == 0
    assert run(data=pd.DataFrame())[1] == 0
    good = pd.DataFrame({'close': [10.0] * 5,
                         'symbol': ['600000.SH'] * 5})
    mm, size = run(data=good, info={'equity': 100000, 'positions': {},
                                    'symbol': '600000.SH'})
    assert size > 0
    assert mm.last_position_size_data_status == \
        'data_validated_not_used_for_sizing'
    bad_id = pd.DataFrame({'close': [10.0] * 5,
                           'symbol': ['000001.SZ'] * 5})
    assert run(data=bad_id, info={'equity': 100000, 'positions': {},
                                  'symbol': '600000.SH'})[1] == 0


# ---- P2-5 backtest_validator ----
def _validator_fixture(trades):
    from backtest.backtest_validator import ProfessionalBacktestValidator
    rng = np.random.default_rng(3)
    eq = 100000 * np.cumprod(1 + rng.normal(0.001, 0.01, 60))
    res = pd.DataFrame(
        {'equity': eq, 'symbol': ['600000.SH'] * 60},
        index=pd.date_range(end=pd.Timestamp.now().normalize(),
                            periods=60, freq='B'))
    return ProfessionalBacktestValidator().validate_backtest_results(
        res, trades)


def _trades215(**over):
    base = pd.Timestamp.now().normalize() - pd.Timedelta(days=40)
    out = []
    for i in range(12):
        t = {'symbol': '600000.SH', 'side': 'buy', 'price': 10.0 + i,
             'quantity': 100,
             'timestamp': str(base + pd.Timedelta(days=i)),
             'order_id': f'o{i}'}
        t.update(over)
        out.append(t)
    return out


def test_validator_trade_status_marker_order_id():
    assert _validator_fixture(_trades215()).is_valid is True
    assert _validator_fixture(
        _trades215(status='filled')).is_valid is True
    for over in ({'status': 'cancelled'}, {'status': 'pending'},
                 {'status': 'failed'}, {'success': False},
                 {'degraded': True}, {'error': 'x'}):
        assert _validator_fixture(
            _trades215(**over)).is_valid is False, over
    trades = _trades215()
    trades[1]['order_id'] = 'o0'
    trades[1]['price'] = 99.0
    assert _validator_fixture(trades).is_valid is False
    # 同 id 同价部分成交合法
    trades = _trades215()
    trades[1]['order_id'] = 'o0'
    trades[1]['price'] = 10.0
    trades[1]['quantity'] = 50
    assert _validator_fixture(trades).is_valid is True


# ---- P2-6 position_direction / stop_loss ----
def test_position_direction_flat_zero_and_stop_loss_flat():
    from core.quant_rules import position_direction
    assert position_direction(None) == 1
    assert position_direction({}) == 1
    assert position_direction(0) == 0
    assert position_direction({'quantity': 0}) == 0
    assert position_direction({'side': 'flat'}) == 0
    assert position_direction({'side': 'long'}) == 1
    assert position_direction(-100) == -1
    from core.stop_loss import AdaptiveStopLoss
    df = pd.DataFrame(
        {'code': '600000.SH', 'open': 10., 'high': 11., 'low': 9.,
         'close': 10.},
        index=pd.date_range(end=pd.Timestamp.now().normalize(),
                            periods=30))
    sl = AdaptiveStopLoss()
    assert sl.calculate_stop_price(df, 10., {'side': 'flat'}) is None
    assert sl.last_degraded == 'invalid_position_direction'
    sl = AdaptiveStopLoss()
    assert sl.calculate_stop_price(
        df, 10., {'position': 100, 'side': 'long'}) is not None


# ---- P2-7 strategy_optimizer deepcopy ----
def test_optimizer_metrics_deepcopy_on_store():
    from backtest.strategy_optimizer import (
        OptimizationConfig, OptimizationMethod,
        StrategyParameterOptimizer)
    shared = SimpleNamespace(sharpe_ratio=0.0, total_return=0.0,
                             max_drawdown=0.0, win_rate=0.0,
                             daily_returns=[])

    def obj(params):
        shared.sharpe_ratio = float(params['x'])
        shared.daily_returns.append(params['x'])
        return shared, float(params['x'])

    run = StrategyParameterOptimizer().optimize(
        obj, {'x': [1, 2, 3]},
        config=OptimizationConfig(
            method=OptimizationMethod.GRID_SEARCH, verbose=False))
    assert [r.metrics.sharpe_ratio for r in run.results] == [1.0, 2.0, 3.0]
    shared.sharpe_ratio = 999.0
    assert run.best_result.metrics.sharpe_ratio == 3.0


# ---- P2-8 IdempotencyRegistry ----
def test_idempotency_registry_validation():
    from core.quant_rules import IdempotencyRegistry
    for bad in (True, 1.5, float('nan'), float('inf'), 0, -1, '10'):
        with pytest.raises(ValueError):
            IdempotencyRegistry(max_entries=bad)
    reg = IdempotencyRegistry(max_entries=2)
    assert reg.claim('k1', 'o1') == ('o1', True)
    assert reg.claim('k1', 'o2') == ('o1', False)
    for key, oid in (('', 'o'), ('  ', 'o'), (None, 'o'),
                     ('k', ''), ('k', None), ('k', 123)):
        with pytest.raises(ValueError):
            reg.claim(key, oid)


# ---- P3-9 risk_control fallback ----
def test_risk_control_fallback_uses_config_pct():
    from core.risk_control import RiskControlStrategy
    # 默认比例合法 95/105 不变
    rc = RiskControlStrategy()
    assert rc.calculate_stop_loss('600000.SH', 100.0, 100, {}) == 95.0
    assert rc.calculate_take_profit(
        '600000.SH', 100.0, 100, {}) == 105.0
    # 配置 2%/3%:fallback/触发兜底按配置,不交付更松的 10%/5%
    rc = RiskControlStrategy(
        {'stop_loss_pct': 0.02, 'take_profit_pct': 0.03})
    assert rc.calculate_stop_loss('600000.SH', 100.0, 100, {}) == 98.0
    assert rc.calculate_take_profit(
        '600000.SH', 100.0, 100, {}) == 103.0
    triggered, _ = rc.check_stop_loss_trigger(
        '600000.SH', 100, 100.0, 97.0)
    assert triggered is True
    # 异常 fallback 路径同样用配置比例
    rc = RiskControlStrategy({'stop_loss_pct': 0.02})
    rc._write_level_monotonic = lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError('boom'))
    assert rc.calculate_stop_loss('600000.SH', 100.0, 100, {}) == 98.0
    assert rc.degraded is True


# ---- P3-10 lifecycle ----
def test_lifecycle_success_failure_marker_and_unknown_old():
    from core.strategy.lifecycle_manager import (
        LifecycleStage, StrategyInstance, StrategyLifecycleManager)

    def inst():
        return StrategyInstance(
            name='s', strategy_class_name='X',
            current_stage=LifecycleStage.CREATED,
            created_at=datetime.now(), last_updated=datetime.now())

    i = inst()
    assert i.add_event(LifecycleStage.CONFIGURED, 'cfg', {},
                       success=True) is True
    assert i.current_stage == LifecycleStage.CONFIGURED
    for kwargs in ({'error_message': 'boom'},
                   {'details': {'success': False}},
                   {'details': {'degraded': True}},
                   {'details': {'error': 'x'}}):
        i = inst()
        assert i.add_event(LifecycleStage.CONFIGURED, 'cfg',
                           success=True, **kwargs) is False
        assert i.current_stage == LifecycleStage.CREATED
    i = inst()
    i.current_stage = 'bogus'
    assert i.add_event(LifecycleStage.CONFIGURED, 'cfg', {},
                       success=True) is False
    mgr = StrategyLifecycleManager()
    mgr._strategy_instances['s'] = inst()
    assert mgr.update_strategy_stage(
        's', LifecycleStage.CONFIGURED,
        details={'error': 'x'}, success=True) is False
    assert mgr._strategy_instances['s'].current_stage == \
        LifecycleStage.CREATED
    assert mgr.update_strategy_stage(
        's', LifecycleStage.CONFIGURED, success=True) is True


# ---- P3-11 strategy events ----
def test_strategy_events_alias_filled_and_create_symbol():
    from core.strategy import events as ev
    sig = {'symbol': '600000.SH', 'signal_type': 'buy', 'price': 10.0}
    assert ev._valid_signal_item(sig) is True
    assert ev._valid_signal_item(
        {**sig, 'stock_code': '000001.SZ'}) is False
    assert ev._valid_signal_item({**sig, 'side': 'sell'}) is False
    assert ev._valid_signal_item({**sig, 'buy_price': 99.0}) is False
    assert ev._valid_trade_result(
        {'status': 'filled', 'filled_quantity': 0}) is False
    assert ev._valid_trade_result({'status': 'filled'}) is False
    assert ev._valid_trade_result(
        {'status': 'filled', 'filled_quantity': 100,
         'symbol': '600000.SH', 'side': 'buy', 'price': 10}) is True
    with pytest.raises(ValueError):
        ev.create_signal_generated_event(
            's', 'n', [sig], symbol='000001.SZ')
    assert ev.create_signal_generated_event(
        's', 'n', [sig], symbol='600000.SH').symbol == '600000.SH'
    assert ev.create_signal_generated_event('s', 'n', [sig]) is not None


# ---- P3-12 resource dedup / risk_alert cooldown ----
def test_resource_registration_dedup(tmp_path):
    from backtest.resource_manager import BacktestResourceManager
    calls = {'res': 0, 'cb': 0}

    class _Res:
        def close(self):
            calls['res'] += 1

    mgr = BacktestResourceManager()
    res = _Res()
    mgr.register_resource(res)
    mgr.register_resource(res)

    def cb():
        calls['cb'] += 1

    mgr.register_cleanup_callback(cb)
    mgr.register_cleanup_callback(cb)
    path = tmp_path / 'x.tmp'
    path.write_text('x')
    mgr.register_temp_file(path)
    mgr.register_temp_file(str(path))
    thread = threading.Thread(target=lambda: None)
    mgr.register_thread(thread)
    mgr.register_thread(thread)
    assert len(mgr._resources) == 1
    assert len(mgr._cleanup_callbacks) == 1
    assert len(mgr._temp_files) == 1
    assert len(mgr._threads) == 1
    assert mgr.cleanup_all() is True
    assert calls == {'res': 1, 'cb': 1}
    assert not path.exists()


def test_risk_alert_cooldown_invalid_falls_back_300():
    import time

    from core.risk_alert import RiskAlertSystem
    for bad in (-5, float('nan'), float('inf'), True, '300'):
        ra = RiskAlertSystem()
        ra.control_cooldown_seconds = bad
        alert = {'level': 'high', 'type': 'market_risk',
                 'metric': 'beta', 'account_id': 'a1', 'message': 'x'}
        ra._control_cooldown = {
            ('market_risk', 'beta', 'high', 'a1'): time.time()}
        ra._execute_risk_controls([alert])
        assert alert.get('action_suppressed_cooldown') is True, bad
        assert alert.get('cooldown_config_invalid') is True, bad
        assert ra.last_cooldown_config_error
    # 合法 0 冷却不抑制
    ra = RiskAlertSystem()
    ra.control_cooldown_seconds = 0
    alert = {'level': 'high', 'type': 'market_risk', 'metric': 'beta',
             'account_id': 'a1', 'message': 'x'}
    ra._control_cooldown = {
        ('market_risk', 'beta', 'high', 'a1'): time.time()}
    ra._execute_risk_controls([alert])
    assert not alert.get('action_suppressed_cooldown')
    assert ra.last_cooldown_config_error is None
