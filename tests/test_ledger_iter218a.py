"""iter218 A路审计缺陷行为回归测试。

每项:复现输入 -> 修复后预期 + 合法输入不误杀。
1 多模块未来1天容忍统一未来门;2 重复身份列绕互核;
3 _alias_ts 掩盖未来别名;4 流动性/波动域与历史物化上限;
5 export 固定.tmp symlink;6 账户身份 str 化混同;
7 状态别名冲突计数;8 零参数优化误报;9 walk-forward
不可能指标聚合;10 负数量 long 口径不一致。
"""
import os
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest


def _bars(ts_list, code='600000.SH'):
    n = len(ts_list)
    return pd.DataFrame({
        'date': ts_list, 'open': [10.0] * n, 'high': [10.5] * n,
        'low': [9.5] * n, 'close': [10.0] * n, 'volume': [1000] * n,
        'code': [code] * n})


def _hist_fut():
    now = pd.Timestamp.now()
    hist = [now - pd.Timedelta(days=d) for d in (5, 4, 3, 2, 1)]
    return now, hist, hist + [now + pd.Timedelta(hours=23)]


# ---------- 1 统一未来门 ----------
def test_future_gate_stop_take_profit():
    from core.stop_loss import AdaptiveStopLoss
    from core.take_profit import AdaptiveTakeProfit
    now, hist, fut = _hist_fut()
    pos = {'symbol': '600000.SH', 'position': 100}
    sl, tp = AdaptiveStopLoss(), AdaptiveTakeProfit()
    assert sl.calculate_stop_price(_bars(fut), 10.0, pos) is None
    assert 'future' in sl.last_degraded
    assert tp.calculate_profit_price(_bars(fut), 10.0, pos) is None
    assert 'future' in tp.last_degraded
    # 合法:今天日期型日线午夜不误杀
    today = _bars(hist + [now.normalize()])
    assert sl.calculate_stop_price(today, 10.0, pos) is not None
    assert 'future' not in (sl.last_degraded or '')
    tp.calculate_profit_price(today, 10.0, pos)
    assert 'future' not in (tp.last_degraded or '')
    # 明天纯日期(午夜)亦未来
    tomorrow = _bars(hist + [now.normalize() + pd.Timedelta(days=1)])
    assert sl.calculate_stop_price(tomorrow, 10.0, pos) is None
    assert 'future' in sl.last_degraded


def test_future_gate_other_modules():
    now, hist, fut = _hist_fut()
    from backtest.backtest_optimizer import VectorizedBacktestEngine
    with pytest.raises(ValueError):
        VectorizedBacktestEngine._validate_single_symbol(_bars(fut))
    VectorizedBacktestEngine._validate_single_symbol(
        _bars(hist + [now.normalize()]))  # 今天午夜合法

    from backtest.real_time_backtest_monitor import RealTimeBacktestMonitor
    mon = RealTimeBacktestMonitor()
    rdf = pd.DataFrame({'date': fut, 'returns': [0.01] * len(fut)})
    r = mon._calculate_real_time_metrics(rdf, 0)
    assert r.degraded and r.degraded_reason == 'kdata_time_future'
    ok = pd.DataFrame({'date': hist + [now.normalize()],
                       'returns': [0.01] * (len(hist) + 1)})
    r2 = mon._calculate_real_time_metrics(ok, 0)
    assert not r2.degraded

    from signals.market_regime import _check_time_axis as mr_check
    from signals.signal_generation import _check_time_axis as sg_check
    from signals import signal_filters as sf
    for fn in (mr_check, sg_check):
        with pytest.raises(ValueError):
            fn(pd.DatetimeIndex(fut), 'date')
        fn(pd.DatetimeIndex(hist + [now.normalize()]), 'date')
    with pytest.raises(ValueError):
        sf._guard_time_axis(_bars(fut))
    sf._guard_time_axis(_bars(hist + [now.normalize()]))

    from strategies.adj_vwap_strategies import _time_identity_ok
    assert _time_identity_ok(_bars(fut).set_index('date'),
                             '600000.SH') is False
    assert _time_identity_ok(
        _bars(hist + [now.normalize()]).set_index('date'),
        '600000.SH') is True

    from core.signal.base import Signal
    with pytest.raises(ValueError):
        Signal(symbol='600000.SH',
               timestamp=datetime.now() + timedelta(hours=23),
               signal_type='buy', price=10, strength=0.5, confidence=0.5)
    Signal(symbol='600000.SH', timestamp=date.today(), signal_type='buy',
           price=10, strength=0.5, confidence=0.5)  # 今天纯日期合法
    with pytest.raises(ValueError):
        Signal(symbol='600000.SH',
               timestamp=date.today() + timedelta(days=1),
               signal_type='buy', price=10, strength=0.5, confidence=0.5)


# ---------- 2 重复身份列 ----------
def test_duplicate_identity_columns_rejected():
    from core.stop_loss import AdaptiveStopLoss
    from core.take_profit import AdaptiveTakeProfit
    now, hist, _ = _hist_fut()
    base = _bars(hist + [now.normalize()])
    dup = pd.concat(
        [base, pd.DataFrame({'code': ['000001.SZ'] * len(base)})], axis=1)
    sl, tp = AdaptiveStopLoss(), AdaptiveTakeProfit()
    assert sl.calculate_stop_price(dup, 10.0, {'position': 100}) is None
    assert sl.last_degraded == 'kdata_duplicate_columns'
    assert tp.calculate_profit_price(dup, 10.0, {'position': 100}) is None
    assert tp.last_degraded == 'kdata_duplicate_columns'
    # 合法单列不误杀
    assert sl.calculate_stop_price(
        base, 10.0, {'symbol': '600000.SH', 'position': 100}) is not None


# ---------- 3 _alias_ts 未来别名 ----------
def test_alias_ts_future_not_masked():
    from core.risk_monitoring.enhanced_risk_monitor import _alias_ts
    now = datetime.now()
    ts, conflict = _alias_ts(
        {'timestamp': now + timedelta(hours=23), 'as_of': now})
    assert ts is None and conflict is True
    ts, conflict = _alias_ts({'timestamp': now + timedelta(hours=23)})
    assert ts is None and conflict is True
    # 合法:日期型 as_of 今天午夜 + 盘中 timestamp 不误杀
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    ts, conflict = _alias_ts({'as_of': midnight, 'timestamp': now})
    assert conflict is False and ts == midnight
    ts, conflict = _alias_ts({'as_of': date.today(), 'timestamp': now})
    assert conflict is False


# ---------- 4 流动性/波动域 + 物化上限 ----------
def _bare_monitor():
    from core.risk_monitoring.enhanced_risk_monitor import (
        EnhancedRiskMonitor)
    return EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)


def test_liquidity_turnover_domain():
    mon = _bare_monitor()
    assert mon._calculate_liquidity_risk(
        [{'turnover_ratio': 999}]) == 1.0  # 不可能值未评估,不钳0
    assert mon._calculate_liquidity_risk(
        [{'turnover_ratio': -1}]) == 1.0
    # 合法:换手率可>1
    assert mon._calculate_liquidity_risk(
        [{'turnover_ratio': 1.5}]) == 0.0
    assert mon._calculate_liquidity_risk(
        [{'turnover_ratio': 0.5}]) == 0.5


def test_volatility_return_domain_and_cap():
    mon = _bare_monitor()
    pos = lambda h: [{'quantity': 100, 'price': 10,
                      'returns_history': h}]
    assert mon._calculate_volatility_risk(pos([10] * 5)) == 1.0
    assert mon._calculate_volatility_risk(
        pos([-1.5, 0.01, 0.02, -0.01, 0.03])) == 1.0  # 跌超100%不可能
    normal = [0.01, -0.02, 0.015, -0.005, 0.02, 0.01]
    assert mon._calculate_volatility_risk(pos(normal)) < 1.0
    # 物化上限:超长历史未评估,不无界 list()
    assert mon._calculate_volatility_risk(
        pos([0.01, -0.01] * 6000)) == 1.0
    # 无限流不挂死
    import itertools
    assert mon._calculate_volatility_risk(
        pos(itertools.repeat(0.01))) == 1.0


# ---------- 5 export symlink ----------
def test_export_parameters_symlink_not_followed(tmp_path):
    from core.strategy.parameter_manager import StrategyParameterManager
    pm = StrategyParameterManager()
    victim = tmp_path / 'victim.txt'
    victim.write_text('VICTIM')
    target = tmp_path / 'params.json'
    os.symlink(victim, str(target) + '.tmp')
    assert pm.export_parameters(str(target), {'a': 1}) is True
    assert victim.read_text() == 'VICTIM'  # victim 未被覆盖
    assert target.read_text().strip().startswith('{')
    assert pm.import_parameters(str(target)) == {'a': 1}
    # 无残留临时文件(预置 symlink 除外)
    leftovers = [p.name for p in tmp_path.iterdir()
                 if p.name.startswith('.params-')]
    assert leftovers == []


# ---------- 6 账户身份逐字段保类型 ----------
def test_account_identity_typed_per_field():
    from core.position_manager import PositionManager

    def run(acct, **sig_kw):
        sig = {'signal_type': 'buy', 'symbol': '600000.SH', 'price': 10.0,
               'timestamp': datetime.now(), 'strength': 0.8}
        sig.update(sig_kw)
        acct = dict(acct, available_balance=100000)
        return PositionManager(account=acct)._get_buy_num(sig)

    assert run({'account_id': '1'}, account_id='1') > 0
    assert run({'account_id': 1}, account_id=1) > 0
    assert run({'account_id': '1'}, account_id=1) == 0   # 类型混同拒绝
    assert run({'account_id': 'X'}, owner_id='X') == 0   # 跨字段混同拒绝
    assert run({'owner_id': 'X', 'account_id': 'Y'},
               owner_id='X') > 0  # 同字段一致,异命名空间值不同合法
    assert run({'account_id': '2'}, account_id='1') == 0


# ---------- 7 状态别名冲突 ----------
def test_status_alias_conflict_not_counted():
    from core.strategy.events import _valid_signal_item, _valid_trade_result
    sig = {'symbol': '600000.SH', 'signal_type': 'buy', 'price': 10}
    assert _valid_signal_item(
        dict(sig, status='ok', state='cancelled')) is False
    assert _valid_signal_item(dict(sig, status='ok')) is True
    assert _valid_signal_item(
        dict(sig, status='success', state='ok')) is True  # 同义一致
    trade = {'symbol': '600000.SH', 'side': 'buy', 'price': 10,
             'filled_quantity': 100}
    assert _valid_trade_result(
        dict(trade, status='filled', state='cancelled')) is False
    assert _valid_trade_result(
        dict(trade, status='filled', state='filled')) is True
    assert _valid_trade_result(
        dict(trade, status='completed', order_status='done')) is True


# ---------- 8 零参数优化入口拒绝 ----------
def test_zero_parameter_optimization_baseline_all_methods():
    from core.strategy.parameter_manager import (
        ParameterOptimizationMethod, StrategyParameterManager)
    pm = StrategyParameterManager()

    class FakeStrat:
        def set_parameter(self, k, v):
            return True

        def generate_signals(self, data):
            return []

    for meth in ParameterOptimizationMethod:
        r = pm.optimize_parameters(
            FakeStrat(), pd.DataFrame({'close': [1, 2]}), {},
            lambda s, d: 1.5, method=meth, max_evaluations=5,
            parallel=False)
        # 空参数基线成功不误报失败,五法一致
        assert r.best_parameters == {} and r.best_score == 1.5
        assert r.error is None and r.total_evaluations >= 1


# ---------- 9 walk-forward 不可能指标 ----------
def test_walk_forward_aggregate_domain():
    from backtest.strategy_optimizer import StrategyParameterOptimizer
    so = StrategyParameterOptimizer.__new__(StrategyParameterOptimizer)
    bad = SimpleNamespace(
        test_metrics={'sharpe': 1.0, 'total_return': -2,
                      'max_drawdown': 5, 'win_rate': 2},
        daily_returns=None)
    good = SimpleNamespace(
        test_metrics={'sharpe': 1.0, 'total_return': 0.1,
                      'max_drawdown': 0.1, 'win_rate': 0.6},
        daily_returns=None)
    agg = so._calculate_aggregate_metrics({'windows': [bad, good]})
    assert agg['unevaluated_windows'] == 1 and agg['degraded'] is True
    assert agg['avg_win_rate'] == 0.6
    assert agg['avg_total_return'] == 0.1
    assert agg['avg_max_drawdown'] == 0.1
    assert agg['compounded_oos_return'] is None  # 域外窗不复利冒充
    # 合法全窗聚合不变(负号回撤约定归一)
    good2 = SimpleNamespace(
        test_metrics={'sharpe': 2.0, 'total_return': 0.2,
                      'max_drawdown': -0.2, 'win_rate': 0.5},
        daily_returns=None)
    agg2 = so._calculate_aggregate_metrics({'windows': [good, good2]})
    assert agg2['unevaluated_windows'] == 0
    assert agg2['avg_win_rate'] == pytest.approx(0.55)
    assert agg2['compounded_oos_return'] == pytest.approx(1.1 * 1.2 - 1)


# ---------- 10 负数量 long 统一契约 ----------
def test_negative_long_quantity_rejected(tmp_path):
    from core.risk_monitoring.enhanced_risk_monitor import (
        EnhancedRiskMonitor)
    mon = EnhancedRiskMonitor({'db_path': str(tmp_path / 'risk.sqlite')})
    with pytest.raises(ValueError):
        mon.update_portfolio_positions(
            [{'symbol': '600000.SH', 'quantity': -1000, 'price': 10,
              'side': 'long'}],
            total_assets=100000, account_id='A1')
    # 合法 long/short 幅度入库不误杀
    mon.update_portfolio_positions(
        [{'symbol': '600000.SH', 'quantity': 100, 'price': 10,
          'side': 'long'}],
        total_assets=100000, account_id='A1')
    bare = _bare_monitor()
    assert bare._calculate_concentration_risk(
        [{'symbol': '600000.SH', 'quantity': -100, 'price': 10,
          'side': 'long'}], total_assets=100000) == 1.0
    assert bare._calculate_concentration_risk(
        [{'symbol': '600000.SH', 'quantity': 100, 'price': 10,
          'side': 'long'}], total_assets=100000) < 1.0
    r = mon.assess_portfolio_risk({
        'portfolio_value': 100000, 'timestamp': datetime.now(),
        'positions': [{'symbol': '600000.SH', 'quantity': -100,
                       'price': 10, 'side': 'long'}]})
    assert r['assessed'] is False and r['risk_level'] == 'UNKNOWN'
