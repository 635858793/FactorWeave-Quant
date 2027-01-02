"""iter224a A路12项缺陷行为回归:逐项非法拒绝/降级 + 合法不误杀。"""
import math
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest


# ---------- 1/2 VaR 参数与 NaN ----------
def _risk():
    from core.performance.professional_risk_metrics import (
        ProfessionalRiskMetrics)
    return ProfessionalRiskMetrics()


def _rets(n=100):
    return pd.Series(np.random.RandomState(0).normal(0, 0.01, n))


@pytest.mark.parametrize("conf,horizon", [
    ([0.95], [0]), ([], [1]), ([0.95], []), ([1.5], [1]),
    ([0.95], [-5]), ([True], [1]), ([0.95], [True]),
    ([0.0], [1]), ([1.0], [1]), ([float('nan')], [1]),
    ([0.95], [2521]), ([0.95], [1.5]), ('0.95', [1]),
])
def test_var_param_domain_rejected(conf, horizon):
    with pytest.raises(ValueError):
        _risk().calculate_var_comprehensive(_rets(), conf, horizon)


def test_var_legit_and_dedup():
    out = _risk().calculate_var_comprehensive(
        _rets(), [0.95, 0.95, 0.99], [1, 1, 10])
    assert set(out) == {'VaR_95%_1d', 'VaR_95%_10d',
                        'VaR_99%_1d', 'VaR_99%_10d', 'metadata'}
    assert out['metadata']['sample_size'] == 100
    assert out['metadata']['assessed'] is True
    assert all(math.isfinite(out[k]['absolute_var'])
               for k in out if k != 'metadata')


def test_var_nan_guards():
    m = _risk()
    with pytest.raises(ValueError):
        m.calculate_var_comprehensive(
            pd.Series([np.nan] * 50), [0.95], [1])
    with pytest.raises(ValueError):
        m.calculate_conditional_var(pd.Series([np.nan] * 50))
    with pytest.raises(ValueError):  # MC 数据不足不拼 metadata
        m.calculate_var_comprehensive(
            pd.Series([0.01] + [np.nan] * 49), [0.95], [1],
            method='monte_carlo')
    with pytest.raises(ValueError):  # 非有限占比>50%
        m.calculate_var_comprehensive(
            pd.Series([0.01, -0.02] + [np.nan] * 10), [0.95], [1])
    # 半数 NaN:有效数披露 + degraded,合法计算不误杀
    out = m.calculate_var_comprehensive(
        pd.Series([0.01, -0.02] * 25 + [np.nan] * 50), [0.95], [1])
    assert out['metadata']['sample_size'] == 50
    assert out['metadata']['dropped_nonfinite'] == 50
    assert out['metadata']['degraded'] is True
    cv = m.calculate_conditional_var(
        pd.Series([0.01, -0.02] * 25 + [np.nan] * 50))
    assert cv['sample_size'] == 50 and cv['assessed'] is True
    assert math.isfinite(cv['conditional_var'])
    with pytest.raises(ValueError):
        m.calculate_conditional_var(_rets(), confidence=1.5)


# ---------- 3 最大回撤时序 ----------
def test_drawdown_time_axis():
    m = _risk()
    with pytest.raises(ValueError):  # 乱序
        m.calculate_maximum_drawdown_precise(pd.Series(
            [-0.5, 0.1],
            index=pd.to_datetime(['2024-01-03', '2024-01-01'])))
    with pytest.raises(ValueError):  # 重复日期索引(旧版崩 TypeError)
        m.calculate_maximum_drawdown_precise(pd.Series(
            [-0.5, 0.1],
            index=pd.to_datetime(['2024-01-01', '2024-01-01'])))
    out = m.calculate_maximum_drawdown_precise(
        pd.Series([0.1, np.nan, -0.5]))
    assert out['assessed'] is False and out['max_drawdown'] is None
    assert out['dropped_invalid'] == 1
    # 合法:重复非日期标签按位置计算披露
    out = m.calculate_maximum_drawdown_precise(
        pd.Series([-0.5, 1.0], index=['a', 'a']))
    assert out['assessed'] is True and out['index_mode'] == 'positional'
    assert out['max_drawdown'] == pytest.approx(0.5)
    out = m.calculate_maximum_drawdown_precise(pd.Series(
        [0.1, -0.5, 0.2],
        index=pd.date_range('2024-01-01', periods=3)))
    assert out['assessed'] is True
    assert out['drawdown_duration_days'] >= 0


# ---------- 4 盈利因子 ----------
def test_profit_factor_guards():
    m = _risk()
    out = m.calculate_enhanced_profit_factor(
        pd.Series([np.inf, -0.1]), method='all')
    assert out['assessed'] is False and out['profit_factor'] is None
    assert out['dropped_invalid'] == 1
    out = m.calculate_enhanced_profit_factor(
        pd.Series([0.5, -1.5]), method='geometric')
    assert out['assessed'] is False and out['profit_factor'] is None
    out = m.calculate_enhanced_profit_factor(
        pd.Series([0.1, 0.2]), method='geometric')  # 纯赢 inf 不直出
    assert out['profit_factor'] is None and out['assessed'] is False
    assert 'profit_factor' in out
    out = m.calculate_enhanced_profit_factor(
        pd.Series([-0.1, -0.2]), method='all')  # 纯亏 PF=0 合法
    assert out['profit_factor'] == 0.0 and out['assessed'] is True
    out = m.calculate_enhanced_profit_factor(
        pd.Series([0.2, -0.1]), method='all')  # 合法不误杀
    assert out['profit_factor'] == pytest.approx(2.0)
    assert out['assessed'] is True


# ---------- 5/6 交易确认 ----------
def _confirmation_service(account, positions):
    from core.containers import ServiceContainer
    from core.events import EventBus
    from core.services.trading_confirmation_service import (
        TradingConfirmationService)
    svc = TradingConfirmationService(
        service_container=ServiceContainer(), event_bus=EventBus())
    svc._account_manager = SimpleNamespace(
        last_query_error=None,
        get_account=lambda aid: account,
        query_positions=lambda q: positions)
    svc._initialized = True
    return svc


def _account(**kw):
    d = dict(account_id='A1', status='active', available_balance=1e6,
             total_assets=1e6, update_time=datetime.now())
    d.update(kw)
    return SimpleNamespace(**d)


def _order(**kw):
    from core.services.trading_service import (
        OrderSide, OrderType, TradingOrder)
    d = dict(order_id='O1', symbol='600000', symbol_name='x',
             order_type=OrderType.LIMIT, side=OrderSide.BUY,
             quantity=100, price=Decimal('10'), account_id='A1')
    d.update(kw)
    return TradingOrder(**d)


def _pos(pid='P1', avail=100, **kw):
    d = dict(position_id=pid, account_id='A1', stock_code='600000',
             available_quantity=avail, market_value=1000)
    d.update(kw)
    return SimpleNamespace(**d)


def test_confirmation_account_identity_status_freshness():
    from core.services.trading_service import OrderSide
    svc = _confirmation_service(_account(account_id='OTHER'), [])
    assert svc.check_risk(_order())['passed'] is False
    svc = _confirmation_service(_account(status='weird'), [])
    assert svc.check_risk(_order())['passed'] is False
    svc = _confirmation_service(
        _account(update_time=datetime(2020, 1, 1)), [])
    assert svc.check_risk(_order())['passed'] is False
    svc = _confirmation_service(_account(), [_pos()] * 3)
    # 重复持仓行去重:可用 100 不是 300,卖 300 拒绝
    assert svc.check_risk(
        _order(side=OrderSide.SELL, quantity=300))['passed'] is False
    assert svc.check_risk(
        _order(side=OrderSide.SELL, quantity=100))['passed'] is True
    # 持仓行错账户/错标的整批拒绝
    svc = _confirmation_service(_account(), [_pos(account_id='B2')])
    assert svc.check_risk(
        _order(side=OrderSide.SELL))['passed'] is False
    svc = _confirmation_service(_account(), [_pos(stock_code='000001')])
    assert svc.check_risk(
        _order(side=OrderSide.SELL))['passed'] is False
    # 无 position_id 多行无法去重拒绝;单行合法
    svc = _confirmation_service(
        _account(), [_pos(pid=''), _pos(pid='')])
    assert svc.check_risk(
        _order(side=OrderSide.SELL))['passed'] is False
    svc = _confirmation_service(_account(), [_pos(pid='')])
    assert svc.check_risk(
        _order(side=OrderSide.SELL))['passed'] is True


def test_confirmation_validate_and_truncated():
    svc = _confirmation_service(_account(), [])
    assert svc.validate_order(_order(order_id='   '))[0] is False
    assert svc.validate_order(_order(symbol='unknown'))[0] is False
    assert svc.validate_order(_order(
        created_time=datetime.now() - timedelta(days=3650)))[0] is False
    assert svc.validate_order(_order(
        created_time=datetime.now() + timedelta(days=1)))[0] is False
    assert svc.validate_order(_order())[0] is True  # 合法不误杀
    many = [_pos(pid=f'P{i}', avail=0, market_value=0)
            for i in range(10000)]
    svc = _confirmation_service(_account(), many)
    out = svc.check_position_limit(_order())
    assert out['passed'] is False and 'truncated' in out['reason']


def test_confirmation_no_repeat_and_batch_prededup():
    svc = _confirmation_service(_account(), [])
    ok, _ = svc.confirm_order(_order())
    assert ok is True
    ok, msg = svc.confirm_order(_order())  # 同 id 二次确认拒绝
    assert ok is False and '重复' in msg
    # 批量重复 id:先整批查重,两单都不确认(墓碑无此 id)
    svc2 = _confirmation_service(_account(), [])
    res = svc2.batch_confirm_orders(
        [_order(order_id='O2'), _order(order_id='O2'),
         _order(order_id='O3')])
    assert res['O2'][0] is False and res['O3'][0] is True
    ok, _ = svc2.confirm_order(_order(order_id='O2'))
    assert ok is True  # 批量查重拒绝未落墓碑,可单独确认


# ---------- 7 选股 ----------
def test_selection_gates():
    from core.plugin_types import AssetType
    from core.selection_strategies.selection_strategy_base import (
        SelectionCriteria, SelectionResult, StrategyType)
    from core.selection_strategies.stock_value_strategy import (
        StockValueStrategy)
    s = StockValueStrategy()
    crit = SelectionCriteria(
        asset_type=AssetType.STOCK_A, strategy_type=StrategyType.VALUE,
        selection_date=datetime.now() + timedelta(days=1),
        max_assets=10 ** 9)
    assert s.validate_criteria(crit) is False
    crit2 = SelectionCriteria(
        asset_type=AssetType.STOCK_A, strategy_type=StrategyType.VALUE,
        selection_date=datetime.now(), max_assets=10)
    assert s.validate_criteria(crit2) is True
    out = s.select_assets([], crit2)
    assert out.metadata['degraded'] is True
    assert out.metadata['degraded_reason'] == 'empty_pool'
    with pytest.raises(ValueError):  # 直构未来
        SelectionResult(AssetType.STOCK_A, StrategyType.VALUE,
                        datetime.now() + timedelta(days=30),
                        ['600000'], {'600000': 50})
    with pytest.raises(ValueError):  # 别名重复
        SelectionResult(AssetType.STOCK_A, StrategyType.VALUE,
                        datetime.now(), ['600000', '600000.SH'],
                        {'600000': 50, '600000.SH': 50})
    with pytest.raises(ValueError):  # selected 不在 scores
        SelectionResult(AssetType.STOCK_A, StrategyType.VALUE,
                        datetime.now(), ['600000'], {'000001': 50})
    # 合法直构(别名互认)不误杀
    r = SelectionResult(AssetType.STOCK_A, StrategyType.VALUE,
                        datetime.now(), ['600000'], {'600000.SH': 50})
    assert r.selected_assets == ['600000']
    # select_top/filter 别名:同分去重只占一额,异分冲突拒绝
    assert s.select_top_assets(
        {'600000': 90, '600000.SH': 90, '000001': 70}, 2) == \
        ['600000', '000001']
    with pytest.raises(ValueError):
        s.select_top_assets({'600000': 90, '600000.SH': 80}, 2)
    with pytest.raises(ValueError):
        s.filter_by_score({'600000': 90, '600000.SH': 80}, 0)
    assert s.filter_by_score(
        {'600000': 90, '600000.SH': 90}, 0) == {'600000': 90}


# ---------- 8 adj_vwap 持仓 ----------
def test_adj_position_alias_and_gates():
    from core.strategy_extensions import (
        TradeAction, TradeResult, TradeStatus)
    from strategies.adj_vwap_strategies import _apply_position

    def tr(sym, act, qty, tid, ts=None):
        return TradeResult(
            trade_id=tid, symbol=sym, action=act, quantity=qty,
            price=10.0, timestamp=ts or datetime.now(), commission=0,
            status=TradeStatus.FILLED)

    plug = SimpleNamespace(positions={})
    pos = _apply_position(plug, tr('600000', TradeAction.OPEN_LONG, 100, 't1'))
    assert pos.quantity == 100
    pos = _apply_position(
        plug, tr('600000.SH', TradeAction.CLOSE_LONG, 100, 't2'))
    assert pos.quantity == 0  # 别名平仓不拒超卖
    with pytest.raises(ValueError):  # 未来成交
        _apply_position(plug, tr(
            '600000', TradeAction.OPEN_LONG, 100, 't3',
            ts=datetime.now() + timedelta(days=30)))
    with pytest.raises(ValueError):  # 小数股
        _apply_position(plug, tr('600000', TradeAction.OPEN_LONG, 0.5, 't4'))
    with pytest.raises(ValueError):  # 陈旧成交
        _apply_position(plug, tr(
            '600000', TradeAction.OPEN_LONG, 100, 't5',
            ts=datetime.now() - timedelta(days=3650)))
    # 整数值 float 合法不误杀
    pos = _apply_position(
        plug, tr('600000', TradeAction.OPEN_LONG, 100.0, 't6'))
    assert pos.quantity == 100


# ---------- 9 panel ----------
def test_panel_gates():
    from backtest.panel_engine import (
        PanelResult, dividend_cross_check, run_panel_backtest)
    px = np.full((3, 1), 10.0)
    sig = np.zeros((3, 1))
    with pytest.raises(ValueError):  # 日期垃圾后缀不截断
        run_panel_backtest(['600000'], px, px, sig, dates=[
            '2024-01-02GARBAGE', '2024-01-03', '2024-01-04'])
    with pytest.raises(ValueError):  # 类型域统一 ValueError
        run_panel_backtest(['600000'], px, px, sig,
                           initial_capital='100000')
    pr = PanelResult(
        equity=np.array([[100000.], [100000.]]),
        positions=np.array([[100.], [100.]]),
        trade_count=np.array([1]), fees_paid=np.array([0.]),
        div_received=np.array([0.]), codes=['600000'],
        cash_end=np.array([99000.]), last_mark=np.array([10.]),
        stamp_rate_last=-0.5)
    assert np.isnan(pr.liquidation_equity()).all()
    perf = pr.performance(100000)
    assert perf['assessed'] is False
    assert any('invalid_fee_rates' in w for w in perf['warnings'])
    with pytest.raises(ValueError):
        pr.performance('100000')
    # 合法费率不误杀
    pr2 = PanelResult(
        equity=np.array([[100000.], [100000.]]),
        positions=np.array([[100.], [100.]]),
        trade_count=np.array([1]), fees_paid=np.array([0.]),
        div_received=np.array([0.]), codes=['600000'],
        cash_end=np.array([99000.]), last_mark=np.array([10.]),
        stamp_rate_last=0.0005)
    assert pr2.performance(100000)['assessed'] is True
    # dividend_cross_check warnings 透传
    out = dividend_cross_check(
        ['600000'], px, px, sig, np.zeros((3, 1)), np.zeros((3, 1)),
        np.ones((3, 1)))
    assert 'warnings' in out and out['degraded'] is True
    assert any('no dates' in w for w in out['warnings'])


# ---------- 10 signal_filters ----------
def test_signal_filters_case_and_prob_sum():
    from signals.signal_filters import filter_signals_by_strength
    df = pd.DataFrame({
        'Date': [pd.Timestamp.now() + pd.Timedelta(days=30)],
        'Symbol': ['600000'], 'signal': [1],
        'buy_prob': [0.9], 'sell_prob': [0.05]})
    with pytest.raises(ValueError):  # 大写 Date 未来门
        filter_signals_by_strength(df)
    df2 = pd.DataFrame({
        'date': [pd.Timestamp.now().normalize()],
        'Symbol': ['600000'], 'signal': [1],
        'buy_prob': [0.99], 'sell_prob': [0.99]})
    out = filter_signals_by_strength(df2)  # 概率和 1.98 标坏杀行
    assert out['filtered_signal'].tolist() == [0]
    assert out.attrs.get('prob_bad_rows') == 1
    df3 = pd.DataFrame({
        'date': [pd.Timestamp.now().normalize()],
        'symbol': ['600000'], 'signal': [1],
        'buy_prob': [0.9], 'sell_prob': [0.1]})  # 合法不误杀
    out = filter_signals_by_strength(df3)
    assert out['filtered_signal'].tolist() == [1]
    # 疑似身份列未识别 fail-closed
    df4 = pd.DataFrame({
        'date': [pd.Timestamp.now().normalize()],
        'stockCode': ['600000'], 'signal': [1],
        'buy_prob': [0.9], 'sell_prob': [0.1]})
    out = filter_signals_by_strength(df4)
    assert out['filtered_signal'].tolist() == [0]
    assert 'identity_column_unrecognized' in str(
        out.attrs.get('degraded'))


# ---------- 11/12 quant_rules ----------
def test_quant_rules_dividend_and_tz_and_sql():
    from core.quant_rules import (
        CorpAction, corp_action_from_dividend_event, parse_date,
        pit_fundamental_ok, validate_sql_identifier)
    ev = SimpleNamespace(dividend_date='2024-06-01',
                         stock_dividend=0.5, stock_split=0.5,
                         bonus_shares=0.1, cash_dividend=0.2)
    with pytest.raises(ValueError):  # 送转别名冲突
        corp_action_from_dividend_event(ev)
    ev_ok = SimpleNamespace(dividend_date='2024-06-01',
                            stock_dividend=0.5, stock_split=0.5,
                            bonus_shares=1.0, cash_dividend=0.2)
    assert corp_action_from_dividend_event(ev_ok).bonus_ratio == 1.0
    ev_only = SimpleNamespace(dividend_date='2024-06-01',
                              stock_dividend=0, stock_split=0,
                              bonus_shares=0.3, cash_dividend=0)
    assert corp_action_from_dividend_event(ev_only).bonus_ratio == 0.3
    for bad in (True, float('nan'), float('inf'), -0.1, '0.5'):
        ev_bad = SimpleNamespace(
            dividend_date='2024-06-01', stock_dividend=bad,
            stock_split=0, bonus_shares=0, cash_dividend=0)
        with pytest.raises(ValueError):
            corp_action_from_dividend_event(ev_bad)
    with pytest.raises(ValueError):  # 直构 NaN/bool/负数
        CorpAction(ex_date=date(2024, 6, 1), cash_per_share=float('nan'))
    with pytest.raises(ValueError):
        CorpAction(ex_date=date(2024, 6, 1), bonus_ratio=True)
    with pytest.raises(ValueError):
        CorpAction(ex_date=date(2024, 6, 1), cash_per_share=-1)
    assert CorpAction(ex_date=date(2024, 6, 1),
                      cash_per_share=0.2).cash_per_share == 0.2
    # aware 时间转上海取日期 + PIT
    assert parse_date('2024-01-02T00:30:00+09:00') == date(2024, 1, 1)
    assert parse_date('2024-01-01T20:00:00-05:00') == date(2024, 1, 2)
    assert pit_fundamental_ok(
        '2024-01-02', '2024-01-01T20:00:00-05:00') is False
    assert parse_date('2024-01-02') == date(2024, 1, 2)
    # SQL 标识符尾随换行/$ 拒绝,合法不误杀
    for bad in ('abc\n', 'abc$', 'abc ', '1abc', '', None, True):
        with pytest.raises(ValueError):
            validate_sql_identifier(bad)
    assert validate_sql_identifier('abc_1') == 'abc_1'
