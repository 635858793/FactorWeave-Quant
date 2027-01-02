"""迭代222 A路回归:终态集/日初别名与总资产勾稽/miniQMT持仓/
XTP量与资金标记/订单分析strict_bool与NaN/prev_close互核/
质量子分互核/策略事件未送达/account回滚metadata。

口径:未知/冲突/NaN一律未评估或fail-closed,不取首不截断不盖now;
合法等值别名/整数浮量/核心子分不低于总分照常不误杀。
"""
import threading
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest


# ---- 1 order_repository 终态集 ----
def _repo_guard(cur_status, new_status, fq=50, cur_fq=50, **patch):
    from core.trading.order_repository import OrderRepository
    repo = OrderRepository.__new__(OrderRepository)
    base = dict(order_status=cur_status, stock_code='600000',
                order_price=10.0, order_quantity=100, filled_price=10.0,
                filled_quantity=cur_fq, commission=1.0, user_id='U1',
                account_id='A1', strategy_id='s1', asset_type='stock_a',
                order_type='buy', order_category='limit', tags=[],
                metadata={}, error_message=None, error_code=None,
                stop_price=None, execute_time=None,
                contract_multiplier=1, margin_ratio=None,
                strike_price=None, expiry_date=None, option_type=None,
                update_time='2027-01-02T08:00:00')
    new = dict(base, order_status=new_status, filled_quantity=fq)
    new.update(patch)
    db = NS(fetch_all=lambda *a, **k: [dict(base)])
    order = NS(order_id='o1', to_dict=lambda: dict(new))
    return repo._guard_order_update(db, order, 'pool')


def test_terminal_partially_cancelled_and_unknown_fail_closed():
    from core.trading.order_repository import TERMINAL_ORDER_STATUSES
    assert 'partially_cancelled' in TERMINAL_ORDER_STATUSES
    # 终态同状态同字段幂等合法;改关键字段/复活拒绝
    assert _repo_guard('partially_cancelled', 'partially_cancelled') is True
    assert _repo_guard('partially_cancelled', 'partially_cancelled',
                       fq=60) is False
    assert _repo_guard('partially_cancelled', 'submitted') is False
    assert _repo_guard('filled', 'partially_cancelled', fq=100,
                       cur_fq=100) is False
    # 未知状态(库脏/新拼写)fail-closed,不按非终态放行
    assert _repo_guard('weird_status', 'submitted') is False
    assert _repo_guard('submitted', 'weird_status') is False
    assert _repo_guard('', 'submitted') is False
    # 合法迁移:部分成交后余量撤单/撤单中/直达成交
    assert _repo_guard('partially_filled', 'partially_cancelled') is True
    assert _repo_guard('submitted', 'cancel_pending', fq=0, cur_fq=0) is True
    assert _repo_guard('pending', 'filled', fq=100, cur_fq=0) is True
    assert _repo_guard('submitted', 'submitted', fq=0, cur_fq=0) is True


# ---- 2 order_validator day_start 别名 + total_assets 勾稽 ----
def test_day_start_alias_and_total_assets_reconciliation():
    from core.trading.order_validator import (
        _account_total_assets, _day_start_equity)
    assert _day_start_equity({'day_start_equity': 100.0,
                              'prev_total_assets': 90.0}) == (None, True)
    assert _day_start_equity({'day_start_equity': 0,
                              'prev_total_assets': 90.0}) == (None, True)
    assert _day_start_equity({'day_start_equity': 'false'}) == (None, True)
    assert _day_start_equity({'day_start_equity': float('nan')}) == (None, True)
    assert _day_start_equity({'day_start_equity': 100.0,
                              'prev_total_assets': 100.0}) == (100.0, False)
    assert _day_start_equity({'prev_total_assets': 90.0}) == (90.0, False)
    assert _day_start_equity({}) == (None, False)

    # 虚增总资产与 balance+mv 矛盾拒绝;available 超总资产拒绝
    assert _account_total_assets(NS(
        total_assets=1000000.0, balance=90000.0, market_value=0.0,
        available_balance=90000.0)) is None
    assert _account_total_assets(NS(
        total_assets=90000.0, balance=90000.0, market_value=0.0,
        available_balance=99999.0)) is None
    assert _account_total_assets(NS(
        total_assets=float('nan'), balance=1.0, market_value=0.0)) is None
    assert _account_total_assets(NS(
        total_assets=True, balance=1.0, market_value=0.0)) is None
    # 合法:股票 total=balance+mv / 期货 total=balance / 缺失派生
    assert _account_total_assets(NS(
        total_assets=100000.0, balance=80000.0, market_value=20000.0,
        available_balance=80000.0)) == 100000.0
    assert _account_total_assets(NS(
        total_assets=80000.0, balance=80000.0, market_value=20000.0)) == 80000.0
    assert _account_total_assets(NS(
        total_assets=0, balance=80000.0, market_value=20000.0)) == 100000.0
    assert _account_total_assets(NS(total_assets=100000.0)) == 100000.0


def _validator(account):
    from core.trading.order_validator import OrderValidator
    v = OrderValidator.__new__(OrderValidator)
    v._config = {'max_daily_loss_ratio': None, 'live_mode': True}
    v.event_bus = MagicMock()
    v._executor_ref = None
    mgr = NS(get_account=lambda aid: account,
             get_account_positions=lambda aid: [])
    v.service_container = NS(try_resolve=lambda cls: mgr,
                             get_service=lambda name: mgr)
    return v


def _req():
    from core.trading.order_models import OrderType
    return NS(order_type=OrderType.BUY, stock_code='600000',
              order_quantity=100, order_price=10.0, account_id='A1',
              metadata={})


def test_daily_loss_alias_conflict_not_masked():
    from core.quant_rules import market_now
    today = market_now().strftime('%Y-%m-%d')
    # 别名冲突取小值会掩盖亏损:须不可核验拒绝(live)
    acct = NS(total_assets=90000.0, balance=90000.0, market_value=0.0,
              available_balance=90000.0,
              metadata={'day_start_equity': 100000.0,
                        'prev_total_assets': 90000.0,
                        'day_start_date': today})
    r = _validator(acct)._validate_daily_loss_limit(_req())
    assert r.passed is False and r.error_code == 'DAY_START_EQUITY_UNKNOWN'
    # 虚增总资产掩盖亏损同样拒绝
    acct2 = NS(total_assets=1000000.0, balance=90000.0, market_value=0.0,
               available_balance=90000.0,
               metadata={'day_start_equity': 100000.0,
                         'day_start_date': today})
    r2 = _validator(acct2)._validate_daily_loss_limit(_req())
    assert r2.passed is False and r2.error_code == 'TOTAL_ASSETS_UNKNOWN'
    # 合法等值别名照常熔断
    acct3 = NS(total_assets=90000.0, balance=90000.0, market_value=0.0,
               available_balance=90000.0,
               metadata={'day_start_equity': 100000.0,
                         'prev_total_assets': 100000.0,
                         'day_start_date': today})
    r3 = _validator(acct3)._validate_daily_loss_limit(_req())
    assert r3.passed is False
    assert r3.error_code == 'DAILY_LOSS_LIMIT_EXCEEDED'


# ---- 3 miniQMT 持仓 canonical 去重 + 行 account_id ----
def _miniqmt(rows):
    from core.trading.interfaces.miniqmt_trading_interface import (
        MiniQMTTradingInterface)
    itf = MiniQMTTradingInterface.__new__(MiniQMTTradingInterface)
    itf.bound_account_id = 'A1'
    itf._logged_in = True
    itf.logger = MagicMock()
    itf._trader = NS(query_stock_positions=lambda account: rows)
    itf._stock_account = lambda: 'A1'
    return itf


def _mq_row(**kw):
    d = dict(stock_code='600000.SH', volume=100, can_use_volume=100,
             open_price=10.0, last_price=11.0, market_value=1100.0,
             profit_loss=100.0, profit_loss_ratio=0.1, account_id='A1')
    d.update(kw)
    return d


def test_miniqmt_position_canonical_dedup_and_account():
    # 裸码/前缀/后缀同股重复整批拒绝
    assert _miniqmt([_mq_row(), _mq_row(stock_code='600000')]) \
        .query_positions('A1') is None
    assert _miniqmt([_mq_row(), _mq_row(stock_code='SH600000')]) \
        .query_positions('A1') is None
    assert _miniqmt([_mq_row(), _mq_row(stock_code=' 600000.SH ')]) \
        .query_positions('A1') is None
    # 异户/空白行 account_id 拒绝;别名冲突拒绝
    assert _miniqmt([_mq_row(account_id='A2')]).query_positions('A1') is None
    assert _miniqmt([_mq_row(account_id=' ')]).query_positions('A1') is None
    assert _miniqmt([_mq_row(symbol='000001.SZ')]) \
        .query_positions('A1') is None
    # 合法:异股/无 account_id 字段/等值别名照常
    rows = _miniqmt([_mq_row(), _mq_row(stock_code='000001.SZ')]) \
        .query_positions('A1')
    assert rows is not None and len(rows) == 2
    no_acct = _mq_row()
    del no_acct['account_id']
    assert _miniqmt([no_acct]).query_positions('A1') is not None
    assert _miniqmt([_mq_row(symbol='SH600000')]) \
        .query_positions('A1') is not None


# ---- 4/5 XTP Pro 量整数/去重/open_time + 资金 assessed ----
def _xtp(positions=None, asset=None):
    import core.trading.interfaces.xtp_pro_trading_interface as mod
    mod.XTP_AVAILABLE = True
    itf = mod.XTPProTradingInterface.__new__(mod.XTPProTradingInterface)
    itf.bound_account_id = 'A1'
    itf._logged_in = True
    itf.is_simulated = False
    itf.is_real_broker = True
    setattr(itf, '_XTPProTradingInterface__sdk_verified', True)
    itf._xtp_api = NS(QueryPosition=lambda: positions,
                      QueryAsset=lambda: asset)
    return itf


def _xtp_row(**kw):
    d = dict(ticker='600000', quantity=100, can_use_quantity=100,
             open_price=10.0, last_price=11.0, market_value=1100.0,
             unrealized_pnl=100.0)
    d.update(kw)
    return NS(**d)


def test_xtp_position_integer_dedup_open_time():
    assert _xtp([_xtp_row(quantity=100.5)]).query_positions('A1') is None
    assert _xtp([_xtp_row(can_use_quantity=99.5)]) \
        .query_positions('A1') is None
    assert _xtp([_xtp_row(), _xtp_row(ticker='600000.SH')]) \
        .query_positions('A1') is None
    assert _xtp([_xtp_row(account_id='A2')]).query_positions('A1') is None
    # 合法整数浮量照常;open_time 不盖 now,哨兵+标记
    out = _xtp([_xtp_row(quantity=100.0, can_use_quantity=100.0)]) \
        .query_positions('A1')
    assert out is not None and len(out) == 1 and out[0].quantity == 100
    assert out[0].metadata.get('open_time_unknown') is True
    assert (datetime.now() - out[0].open_time).total_seconds() > 900
    assert (datetime.now() - out[0].update_time).total_seconds() < 60


def test_xtp_fund_assessed_markers():
    asset = NS(cash=8000.0, frozen_cash=0.0, total_asset=10000.0)
    fund = _xtp(asset=asset).query_fund_info('A1')
    assert fund is not None
    assert fund.metadata['margin_assessed'] is False
    assert fund.metadata['profit_assessed'] is False  # 无 balance 不假0
    assert fund.metadata['profit_ratio_assessed'] is False
    asset2 = NS(cash=8000.0, frozen_cash=0.0, total_asset=10000.0,
                balance=9000.0, account_id='A1')
    fund2 = _xtp(asset=asset2).query_fund_info('A1')
    assert fund2.profit_loss == 1000.0
    assert fund2.metadata['profit_assessed'] is True
    assert fund2.metadata['margin_assessed'] is False
    # 异户/非有限资产拒绝
    assert _xtp(asset=NS(cash=1.0, frozen_cash=0.0, total_asset=1.0,
                         account_id='A2')).query_fund_info('A1') is None
    assert _xtp(asset=NS(cash=float('nan'), frozen_cash=0.0,
                         total_asset=1.0)).query_fund_info('A1') is None


# ---- 6 order_analyzer strict_bool + NaN 未评估 ----
def test_order_analyzer_strict_bool_nan_unassessed():
    from core.trading.order_analyzer import (
        AnalysisPeriod, OrderAnalyzer, OrderEfficiencyAnalysis,
        SlippageAnalysis)
    with pytest.raises(ValueError):
        SlippageAnalysis('day', None, None, None, 0.0, 0, 0, 0.0, 0.0,
                         sample_count=1, assessed=True)
    with pytest.raises(ValueError):
        OrderEfficiencyAnalysis('day', 0.5, 0.5, None, 0.5, '良好',
                                assessed=True)

    an = OrderAnalyzer.__new__(OrderAnalyzer)
    exec_ok = NS(total_orders=10, fill_rate=0.9, avg_execution_time=30.0,
                 coverage=1.0, eligible_count=10, bad_count=0)
    slip = NS(assessed='false', avg_abs_slippage=0.0, avg_slippage=0.0,
              coverage=1.0, eligible_count=10, bad_count=0)
    an.analyze_order_execution = lambda *a, **k: exec_ok
    an.analyze_slippage = lambda *a, **k: slip
    out = an.analyze_order_efficiency(AnalysisPeriod.DAY, _orders=[])
    assert out.assessed is False and out.efficiency_score is None
    assert 'slippage' in out.missing_components

    # NaN fill_rate 不进加权
    exec_nan = NS(total_orders=10, fill_rate=float('nan'),
                  avg_execution_time=30.0, coverage=1.0,
                  eligible_count=10, bad_count=0)
    slip_ok = NS(assessed=True, avg_abs_slippage=0.001, avg_slippage=0.0,
                 coverage=1.0, eligible_count=10, bad_count=0)
    an.analyze_order_execution = lambda *a, **k: exec_nan
    an.analyze_slippage = lambda *a, **k: slip_ok
    out2 = an.analyze_order_efficiency(AnalysisPeriod.DAY, _orders=[])
    assert out2.assessed is False and 'fill_rate' in out2.missing_components

    # 合法照常 assessed
    an.analyze_order_execution = lambda *a, **k: exec_ok
    out3 = an.analyze_order_efficiency(AnalysisPeriod.DAY, _orders=[])
    assert out3.assessed is True and out3.efficiency_score is not None

    # 建议:NaN 不判良好,assessed='false' 不出滑点建议
    recs = an._generate_recommendations(
        NS(fill_rate=float('nan'), avg_execution_time=float('nan')),
        NS(assessed='false', avg_slippage=0.5),
        NS(efficiency_score=float('nan')))
    assert any('未评估' in r for r in recs)
    assert not any('良好' in r or '滑点较大' in r for r in recs)


# ---- 7 prev_close/pre_close 互核 ----
def test_prev_close_alias_cross_check():
    from core.data.repository import _valid_market_dict
    base = dict(date='2027-01-02', open=10.0, high=11.0, low=9.0,
                close=10.5, volume=1000, amount=10000.0)
    assert _valid_market_dict({**base, 'prev_close': 10.0,
                               'pre_close': 9.0}) is False
    assert _valid_market_dict({**base, 'prev_close': None,
                               'pre_close': -1.0}) is False
    assert _valid_market_dict({**base, 'prev_close': float('nan'),
                               'pre_close': 10.0}) is False
    # change_pct 与 prev 互核(涨5%却报-5%)
    assert _valid_market_dict({**base, 'prev_close': 10.0,
                               'change_pct': -5.0}) is False
    # 合法等值/单列/无列照常
    assert _valid_market_dict({**base, 'prev_close': 10.0,
                               'pre_close': 10.0, 'change': 0.5,
                               'change_pct': 5.0}) is True
    assert _valid_market_dict({**base, 'pre_close': 10.0}) is True
    assert _valid_market_dict(base) is True


# ---- 8 data_quality 子分互核 ----
def test_quality_subscore_cross_check():
    from core.risk.data_quality_monitor import QualityLevel, QualityReport

    def _rep(score, metrics):
        lvl = (QualityLevel.EXCELLENT if score >= 0.95 else
               QualityLevel.GOOD if score >= 0.85 else
               QualityLevel.FAIR if score >= 0.70 else
               QualityLevel.POOR if score >= 0.50 else
               QualityLevel.CRITICAL)
        return QualityReport(overall_score=score, quality_level=lvl,
                             metrics=metrics, issues=[],
                             recommendations=[], data_info={})

    with pytest.raises(ValueError):
        _rep(0.99, {'completeness': 0.0, 'accuracy': 1.0})
    with pytest.raises(ValueError):
        _rep(0.9, {'completeness': 0.9, 'accuracy': 0.5})
    with pytest.raises(ValueError):
        _rep(0.99, {'anomaly_score': 1.0})
    # 合法:总分不超子分/未知指标不封顶/None未评估
    assert _rep(0.9, {'completeness': 0.9}).overall_score == 0.9
    assert _rep(0.85, {'completeness': 0.9, 'accuracy': 0.95,
                       'timeliness': None}).overall_score == 0.85
    assert _rep(0.9, {'custom': 0.5}).overall_score == 0.9
    assert _rep(0.0, {'completeness': 0.0}).overall_score == 0.0


# ---- 9 base_strategy 事件未送达 degraded ----
def test_base_strategy_event_undelivered_degraded():
    from core.strategy.base_strategy import BaseStrategy

    class _S(BaseStrategy):
        def _init_default_parameters(self):
            pass

        def generate_signals(self, data):
            return []

    s = _S('s1')
    s._event_bus = NS(publish=lambda *a, **k: {'delivered': 0,
                                               'errors': 1})
    assert s.publish_event('started', {}) is False
    assert s.event_degraded is True
    assert s.last_degraded and 'event_undelivered' in s.last_degraded
    assert s._trigger_strategy_started_event() is False
    # 送达后清除 event degraded
    s._event_bus = NS(publish=lambda *a, **k: True)
    assert s.publish_event('started', {}) is True
    assert s.event_degraded is False and s.last_degraded is None
    # 无总线同样 degraded 不假成功
    s._event_bus = None
    s._get_event_bus = lambda: None
    assert s._trigger_signal_generated_event([]) is False
    assert s.event_degraded is True


# ---- 10 account_manager 回滚含 metadata ----
def test_account_rollback_restores_metadata():
    from core.trading.account_manager import AccountManager
    mgr = AccountManager.__new__(AccountManager)
    mgr._account_lock = threading.RLock()
    mgr._fund_info_lock = threading.RLock()
    mgr.last_sync_error = None
    internal = NS(available_balance=8000.0, frozen_balance=0.0,
                  balance=8000.0, market_value=2000.0,
                  total_assets=10000.0,
                  update_time=datetime.now() - timedelta(hours=1),
                  metadata={'keep': 1})
    mgr._accounts = {'A1': internal}
    mgr._fund_infos = {}
    mgr.get_fund_info = lambda aid: NS(update_time=internal.update_time)
    mgr.update_fund_info = lambda fund, _force_restore=False: True
    mgr.repository = NS(save_account=lambda acct: False)
    fund = NS(available_balance=7000.0, frozen_balance=0.0,
              total_balance=7000.0, market_value=2000.0,
              total_assets=9000.0, update_time=datetime.now())
    assert mgr._apply_synced_fund('A1', fund, {}) is False
    # 余额与 metadata(day_start 写入)一并回滚
    assert internal.balance == 8000.0 and internal.total_assets == 10000.0
    assert internal.metadata == {'keep': 1}
