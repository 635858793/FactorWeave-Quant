"""迭代221 A路回归:风险事件账户别名/券商时间别名/回测指标冲突与
落盘复验/敞口空白去重/质量报告域/订单分析构造与时序/信号项/
热重载async监听器与无匹配披露。

口径披露:
- 风险事件 account_id/owner_id/user_id/id 全列互核,冲突只熔断。
- 券商时间别名逐列过900s陈旧/未来门,有效时间取最旧;缺时间
  哨兵now-901s+metadata stale_unknown,不盖now冒新鲜。
- 回测同义指标别名冲突=未评估;add_result整体复验,is_professional
  须严格bool。strategy/stock_code strip归一。
- QualityReport metrics[0,1]、timestamp不未来、data_info标记
  严格bool(degraded原因字符串合法)。
- 订单分析None=未评估合法;时序重复去重计bad,负等待标坏degraded。
- 信号数量>0(hold零量合法)/confidence[0,1]/时间不未来/非hold
  价格别名全列>0。async监听器拒绝;pattern无匹配抛错留痕。
"""
import json
import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import pytest


# ---- 1 风险事件账户身份别名互核 ----
def test_risk_event_account_alias_conflicts():
    from core.risk.risk_event_subscribers import RiskEventSubscriber as R
    # alert 内部别名冲突
    assert R._event_account_scope(
        {'alert': {'account_id': 'A1', 'owner_id': 'A2'}}) == (None, True)
    assert R._event_account_scope(
        {'alert': {'account_id': 'A1', 'id': 'A2'}}) == (None, True)
    assert R._event_account_scope(
        {'alert': {'account_id': 'A1', 'user_id': 'U9'}}) == (None, True)
    # event 内部冲突 / event 与 alert 的 id 冲突
    assert R._event_account_scope(
        {'account_id': 'A1', 'id': 'A2', 'alert': {}}) == (None, True)
    assert R._event_account_scope(
        {'account_id': 'A1', 'alert': {'id': 'A2'}}) == (None, True)
    # 空白身份列不可信
    assert R._event_account_scope(
        {'alert': {'account_id': 'A1', 'owner_id': ' '}}) == (None, True)
    # 合法:全列一致 / 仅 id / 仅 owner / 无身份
    assert R._event_account_scope(
        {'account_id': 'A1', 'alert': {'account_id': ' A1 ',
                                       'id': 'A1'}}) == ('A1', False)
    assert R._event_account_scope({'alert': {'id': 'A1'}}) == ('A1', False)
    assert R._event_account_scope(
        NS(account_id=None, alert=NS(owner_id='A1'))) == ('A1', False)
    assert R._event_account_scope({'alert': {}}) == (None, False)


def test_risk_single_account_alias_conflict_not_pinned():
    from core.risk.risk_event_subscribers import RiskEventSubscriber as R

    def _executor(accounts):
        am = NS(get_all_accounts=lambda: accounts)
        return NS(service_container=NS(try_resolve=lambda cls: am))

    assert R._single_account_id(
        _executor([{'account_id': 'A1', 'id': 'A2'}])) is None
    assert R._single_account_id(
        _executor([NS(account_id='A1', owner_id='A2')])) is None
    assert R._single_account_id(
        _executor([{'id': 'A1'}])) == 'A1'
    assert R._single_account_id(
        _executor([{'account_id': ' A1 ', 'id': 'A1'}])) == 'A1'
    assert R._single_account_id(_executor(['A1'])) == 'A1'


def test_risk_stop_conflict_only_global_halt():
    from core.risk.risk_event_subscribers import RiskEventSubscriber
    sub = RiskEventSubscriber.__new__(RiskEventSubscriber)
    sub._disposed = False
    sub._generation = 0
    sub._init_lock = threading.RLock()
    audits = []
    sub._audit_logger = NS(_on_risk_stop_trading=lambda e, success, detail:
                           audits.append((success, detail)))
    halts = []
    executor = NS(
        halt_trading=lambda reason, duration_minutes, account_id:
            halts.append(account_id) or True,
        is_halted=lambda account_id: True)
    sub._resolve_executor = lambda: executor
    sub._handle_risk_stop_trading(
        {'alert': {'account_id': 'A1', 'id': 'A2'}, 'duration_minutes': 30})
    assert halts == [None]  # 冲突只全账户熔断,不任选其一
    assert audits[0][0] is False
    assert audits[0][1]['account_id_conflict'] is True


# ---- 2 券商资金/持仓时间别名 ----
def _am():
    from core.trading.account_manager import AccountManager
    mgr = AccountManager.__new__(AccountManager)
    mgr.last_sync_error = None
    return mgr


_ACCT = NS(account_id='A1', user_id='U1')
_OLD = datetime.now() - timedelta(days=365)


def _fund_dict(**kw):
    d = {'total_assets': 10000.0, 'total_balance': 8000.0,
         'available_balance': 8000.0, 'market_value': 2000.0}
    d.update(kw)
    return d


def _pos_dict(**kw):
    d = {'stock_code': '600000', 'quantity': 100,
         'available_quantity': 100, 'avg_price': 10.0,
         'current_price': 11.0, 'market_value': 1100.0}
    d.update(kw)
    return d


@pytest.mark.parametrize('key', ['timestamp', 'updated_at', 'update_time'])
def test_broker_fund_dict_stale_time_alias_rejected(key):
    mgr = _am()
    assert mgr._normalize_broker_fund(_ACCT, _fund_dict(**{key: _OLD})) is None
    # 新鲜 update_time 洗不白陈旧 timestamp
    assert mgr._normalize_broker_fund(_ACCT, _fund_dict(
        **{'update_time': datetime.now(), key: _OLD})) is None
    assert mgr._normalize_broker_fund(_ACCT, _fund_dict(
        **{key: datetime.now() + timedelta(days=1)})) is None


@pytest.mark.parametrize('key', ['timestamp', 'updated_at', 'update_time'])
def test_broker_position_dict_stale_time_alias_rejected(key):
    mgr = _am()
    assert mgr._normalize_broker_position(
        _ACCT, _pos_dict(**{key: _OLD})) is None
    assert mgr._normalize_broker_position(_ACCT, _pos_dict(
        **{'update_time': datetime.now(), key: _OLD})) is None


def test_broker_time_missing_stale_unknown_not_now():
    mgr = _am()
    fund = mgr._normalize_broker_fund(_ACCT, _fund_dict())
    assert fund is not None
    assert fund.metadata.get('stale_unknown') is True
    assert (datetime.now() - fund.update_time).total_seconds() > 900
    pos = mgr._normalize_broker_position(_ACCT, _pos_dict())
    assert pos is not None
    assert pos.metadata.get('stale_unknown') is True
    assert (datetime.now() - pos.update_time).total_seconds() > 900


def test_broker_time_fresh_aliases_legit():
    mgr = _am()
    now = datetime.now()
    fund = mgr._normalize_broker_fund(_ACCT, _fund_dict(
        timestamp=now - timedelta(seconds=30),
        updated_at=(now - timedelta(seconds=10)).isoformat()))
    assert fund is not None and 'stale_unknown' not in fund.metadata
    # 有效时间取最旧别名,不冒新鲜
    assert abs((fund.update_time
                - (now - timedelta(seconds=30))).total_seconds()) < 2
    pos = mgr._normalize_broker_position(_ACCT, _pos_dict(
        timestamp=int(now.timestamp())))
    assert pos is not None
    assert (datetime.now() - pos.update_time).total_seconds() < 60


def test_broker_object_stale_time_alias_rejected():
    from core.trading.account_models import FundInfo, Position, PositionSide
    from core.plugin_types import AssetType
    mgr = _am()
    now = datetime.now()
    fund = FundInfo(account_id='A1', total_balance=8000.0,
                    available_balance=8000.0, frozen_balance=0.0,
                    market_value=2000.0, total_assets=10000.0,
                    profit_loss=0.0, profit_loss_ratio=0.0,
                    margin_used=0.0, margin_available=8000.0,
                    maintenance_margin=0.0, update_time=now)
    fund.timestamp = _OLD  # 动态别名陈旧不得忽略
    assert mgr._normalize_broker_fund(_ACCT, fund) is None
    fund2 = FundInfo(account_id='A1', total_balance=8000.0,
                     available_balance=8000.0, frozen_balance=0.0,
                     market_value=2000.0, total_assets=10000.0,
                     profit_loss=0.0, profit_loss_ratio=0.0,
                     margin_used=0.0, margin_available=8000.0,
                     maintenance_margin=0.0, update_time=now)
    fund2.update_time = None  # 变异缺时间不盖now
    out = mgr._normalize_broker_fund(_ACCT, fund2)
    assert out is not None and out.metadata.get('stale_unknown') is True
    assert (datetime.now() - out.update_time).total_seconds() > 900

    pos = Position(position_id='p1', account_id='A1',
                   asset_type=AssetType.STOCK_A, stock_code='600000',
                   stock_name='', side=PositionSide.LONG, quantity=100,
                   available_quantity=100, open_price=10.0,
                   current_price=11.0, market_value=1100.0,
                   cost_price=10.0, cost_value=1000.0, profit_loss=100.0,
                   profit_loss_ratio=0.1, open_time=now - timedelta(days=1),
                   update_time=now)
    pos.updated_at = _OLD
    assert mgr._normalize_broker_position(_ACCT, pos) is None


# ---- 3/4 回测指标冲突与落盘复验 ----
def _bt(results, code='600000', strategy='s', ts=None):
    from core.services.backtest_result_manager import BacktestResult
    return BacktestResult(
        stock_code=code, stock_name=code, strategy_name=strategy,
        backtest_time=ts or (time.time() - 100),
        backtest_results=results, trades=[], duration=1.0)


def test_backtest_metric_alias_conflict_unassessed():
    from core.services.backtest_result_manager import BacktestResultManager as M
    conflict = _bt({'avg_return': 0.9, 'total_return': -0.5,
                    'success_rate': 0.99, 'win_rate': 0.01})
    assert M._matches(conflict, 0.5, None, None, None) is False
    assert M._matches(conflict, None, None, 0.9, None) is False
    nested = _bt({'total_return': 0.9,
                  'performance': {'total_return': -0.5}})
    assert M._matches(nested, 0.5, None, None, None) is False
    bad_alias = _bt({'avg_return': 'bad', 'total_return': 0.9})
    assert M._matches(bad_alias, 0.5, None, None, None) is False
    # 合法:别名等值/单别名照常匹配
    ok = _bt({'avg_return': 0.9, 'total_return': 0.9,
              'success_rate': 0.99, 'win_rate': 0.99})
    assert M._matches(ok, 0.5, None, 0.9, None) is True
    assert M._matches(_bt({'total_return': 0.9}), 0.5, None, None, None)


def _bt_manager(tmp_path):
    from core.services.backtest_result_manager import BacktestResultManager
    mgr = BacktestResultManager.__new__(BacktestResultManager)
    mgr._results = {}
    mgr._max_stock_keys = 1000
    mgr._lock = threading.RLock()
    mgr._disposed = False
    mgr.last_evicted_stock = None
    mgr.degraded = False
    mgr.last_query_error = None
    mgr._event_bus = NS(publish=lambda e: None)
    mgr._duckdb_available = False
    mgr._persistence_dir = str(tmp_path)
    return mgr


def test_backtest_add_revalidates_mutation_no_poison(tmp_path):
    mgr = _bt_manager(tmp_path)
    good = _bt({'total_return': 0.1}, strategy=' strat ')
    assert good.strategy_name == 'strat'  # strip与stock_code同口径
    assert mgr.add_result(good) is True
    saved = (tmp_path / '600000.json').read_text(encoding='utf-8')
    assert mgr.get_results(' 600000 ')  # 空白变体不假空
    assert mgr.get_latest_result(' 600000 ') is not None

    future = _bt({'total_return': 0.2}, ts=time.time() - 50)
    future.backtest_time = time.time() + 86400  # 构造后变异
    assert mgr.add_result(future) is False
    bad_bool = _bt({'total_return': 0.2}, ts=time.time() - 40)
    bad_bool.is_professional = 'false'
    assert mgr.add_result(bad_bool) is False
    nan_res = _bt({'total_return': 0.2}, ts=time.time() - 30)
    nan_res.backtest_results = {'x': float('nan')}
    assert mgr.add_result(nan_res) is False
    # 既有持久化与内存未被污染
    assert (tmp_path / '600000.json').read_text(encoding='utf-8') == saved
    assert len(mgr.get_results('600000')) == 1
    # 内存条目被毒化后写JSON同样拒绝,不覆盖旧文件
    mgr._results['600000'][0].is_professional = 'false'
    assert mgr._save_to_json('600000') is False
    assert (tmp_path / '600000.json').read_text(encoding='utf-8') == saved
    # 合法条目照常落盘重载
    mgr._results['600000'][0].is_professional = False
    assert mgr.add_result(_bt({'total_return': 0.3},
                              ts=time.time() - 10)) is True
    rows = json.loads((tmp_path / '600000.json').read_text(encoding='utf-8'))
    assert len(rows) == 2


# ---- 5 敞口账户空白变体去重 ----
def test_exposure_account_whitespace_variant_dedup():
    from core.position_manager import PositionManager
    from core.trading_engine import PositionType
    pm = PositionManager()

    def _p(acct):
        return NS(position_type=PositionType.LONG, quantity=100,
                  current_price=10.0, symbol='600000', account_id=acct)

    dup = pm.calculate_exposure([_p('A1'), _p(' A1 ')])
    assert dup['assessed'] is False and dup['long'] is None
    ok = pm.calculate_exposure([_p('A1'), _p('A2')])
    assert ok['assessed'] is True and ok['long'] == 2000.0
    anon1 = NS(position_type=PositionType.LONG, quantity=100,
               current_price=10.0, account_id='A1', avg_price=9.0)
    anon2 = NS(position_type=PositionType.LONG, quantity=100,
               current_price=10.0, account_id=' A1', avg_price=9.0)
    assert pm.calculate_exposure([anon1, anon2])['assessed'] is False


# ---- 6 QualityReport 构造校验 ----
def _quality(**kw):
    from core.risk.data_quality_monitor import QualityLevel, QualityReport
    base = dict(overall_score=0.9, quality_level=QualityLevel.GOOD,
                metrics={'completeness': 0.9}, issues=[],
                recommendations=[], data_info={})
    base.update(kw)
    return QualityReport(**base)


@pytest.mark.parametrize('kw', [
    {'metrics': {'completeness': 999}},
    {'metrics': {'completeness': -5}},
    {'timestamp': datetime.now() + timedelta(days=1)},
    {'data_info': {'assessed': 'false'}},
    {'data_info': {'assessed': 1}},
    {'data_info': {'degraded': 'false'}},
    {'data_info': {'stale': 'true'}},
])
def test_quality_report_invalid_rejected(kw):
    with pytest.raises(ValueError):
        _quality(**kw)


def test_quality_report_legit_preserved():
    rep = _quality(metrics={'completeness': 1.0, 'timeliness': None},
                   data_info={'assessed': True,
                              'degraded': 'unknown_data_type_unassessed'})
    assert rep.metrics['timeliness'] is None
    assert _quality(data_info={'assessed': False}).overall_score == 0.9


# ---- 7 订单分析构造校验与时序 ----
def test_order_analysis_dataclass_validation():
    from core.trading.order_analyzer import (
        OrderEfficiencyAnalysis, OrderExecutionAnalysis, SlippageAnalysis,
        VolumeAnalysis)
    with pytest.raises(ValueError):
        OrderExecutionAnalysis('day', -5, 0, 0, 0, 0.0, 1.0, 0.5,
                               0, 0, 0, 0, 0)
    with pytest.raises(ValueError):
        OrderExecutionAnalysis('day', 10, 5, 0, 0, 999, 1.0, 0.5,
                               0, 0, 0, 0, 0, coverage=999)
    with pytest.raises(ValueError):
        SlippageAnalysis('day', 0, 0, 0, 0, 0, 0, 0, 0, assessed='false')
    with pytest.raises(ValueError):
        VolumeAnalysis('day', -1, 0, 0, 0, 0, 0, 0, None)
    with pytest.raises(ValueError):
        OrderEfficiencyAnalysis('day', 999, 0.5, 0.5, 0.5, '优秀',
                                assessed=True)
    with pytest.raises(ValueError):
        OrderEfficiencyAnalysis('day', 0.5, 0.5, 0.5, 0.5, '良好',
                                assessed='false')
    # 合法:None未评估/空分析照常
    empty = OrderExecutionAnalysis('day', 0, 0, 0, 0, None, None, None,
                                   0, 0, 0, None, None)
    assert empty.fill_rate is None
    slip = SlippageAnalysis('day', -0.01, 0.02, -0.03, 0.01, 1, 1,
                            0.02, -0.03, avg_abs_slippage=0.02,
                            sample_count=2, assessed=True,
                            eligible_count=2, bad_count=0, coverage=1.0)
    assert slip.assessed is True
    eff = OrderEfficiencyAnalysis('day', None, 0.5, None, None, '未评估',
                                  assessed=False, degraded=True)
    assert eff.efficiency_score is None


def test_order_timing_dedup_and_negative_waiting():
    from core.trading.order_analyzer import AnalysisPeriod, OrderAnalyzer
    an = OrderAnalyzer.__new__(OrderAnalyzer)
    now = datetime.now().replace(microsecond=0)
    start, end = now - timedelta(days=1), now + timedelta(hours=1)

    def _order(oid, create, execute):
        return NS(account_id='A1', asset_type='stock_a', order_id=oid,
                  create_time=create, execute_time=execute)

    o1 = _order('o1', now - timedelta(hours=2),
                now - timedelta(hours=2) + timedelta(seconds=60))
    dup = _order('o1', now - timedelta(hours=2),
                 now - timedelta(hours=2) + timedelta(seconds=60))
    neg = _order('o2', now - timedelta(hours=1),
                 now - timedelta(hours=2))  # 等待-3600
    out = an.analyze_order_timing(AnalysisPeriod.CUSTOM, start, end,
                                  _orders=[o1, dup, neg])
    assert out['total_orders'] == 2  # 重复不双计
    assert out['duplicate_count'] == 1
    assert out['waiting_times'] == [60.0]  # 负等待不进统计
    assert out['avg_waiting_time'] == 60.0
    assert out['bad_count'] == 2 and out['degraded'] is True
    assert out['eligible_count'] == 3
    assert out['coverage'] == pytest.approx(1 / 3)
    # 合法单照常
    clean = an.analyze_order_timing(AnalysisPeriod.CUSTOM, start, end,
                                    _orders=[o1])
    assert clean['degraded'] is False and clean['coverage'] == 1.0
    assert clean['assessed'] is True


# ---- 8 信号项与热重载 ----
@pytest.mark.parametrize('patch', [
    {'quantity': -100},
    {'quantity': 0},
    {'quantity': 100, 'qty': 200},
    {'confidence': 999},
    {'confidence': -0.1},
    {'strength': 2.0},
    {'timestamp': datetime.now() + timedelta(days=1)},
    {'timestamp': 'not-a-time'},
    {'exec_price': 0, 'price': None},
    {'fill_price': 0, 'price': None},
])
def test_signal_item_invalid_not_counted(patch):
    from core.strategy.events import _valid_signal_item
    sig = {'symbol': '600000', 'signal_type': 'buy', 'price': 10.0,
           'quantity': 100, 'confidence': 0.8,
           'timestamp': datetime.now()}
    sig.update(patch)
    if patch.get('price') is None and 'price' in patch:
        sig.pop('price', None)
    assert _valid_signal_item(sig) is False, patch


def test_signal_item_legit_preserved():
    from core.strategy.events import _valid_signal_item
    assert _valid_signal_item(
        {'symbol': '600000', 'signal_type': 'buy', 'price': 10.0,
         'quantity': 100, 'confidence': 0.8,
         'timestamp': datetime.now()}) is True
    # hold 零量零价合法;无数量/置信/时间旧契约照常
    assert _valid_signal_item(
        {'symbol': '600000', 'signal_type': 'hold', 'price': 0,
         'quantity': 0}) is True
    assert _valid_signal_item(
        {'symbol': '600000', 'signal_type': 'sell', 'price': 10.0}) is True


def test_hot_reloader_async_listener_rejected():
    from functools import partial
    from core.strategy.strategy_hot_reloader import StrategyHotReloader
    hr = StrategyHotReloader()

    async def _alistener(result):
        pass

    with pytest.raises(TypeError):
        hr.add_reload_listener(_alistener)
    with pytest.raises(TypeError):
        hr.add_reload_listener(partial(_alistener))

    class _AsyncCall:
        async def __call__(self, result):
            pass

    with pytest.raises(TypeError):
        hr.add_reload_listener(_AsyncCall())
    seen = []
    hr.add_reload_listener(lambda r: seen.append(r))
    assert len(hr._reload_listeners) == 1
    # 同步函数返回coroutine:通知时关闭留痕,不冒充已执行
    hr.add_reload_listener(lambda r: _alistener(r))
    from core.strategy.strategy_hot_reloader import ReloadResult, ReloadStatus
    hr._notify_listeners(ReloadResult('s', ReloadStatus.SUCCESS))
    assert len(seen) == 1
    assert 'not_awaited' in hr.last_listener_error


def test_hot_reloader_pattern_no_match_disclosed():
    from core.strategy.strategy_hot_reloader import StrategyHotReloader
    hr = StrategyHotReloader()
    hr.register_strategy('alpha', 'core.strategy.events', 'BaseEvent')
    with pytest.raises(ValueError):
        hr.reload_strategies_by_pattern('nope_*')
    assert hr.last_pattern_reload['matched_count'] == 0
    assert hr.last_pattern_reload['error'] == 'no_match'
    with pytest.raises(ValueError):
        hr.reload_strategies_by_pattern('')
    # 匹配但未注册类重载失败仍返结果列表(不抛无匹配)
    results = hr.reload_strategies_by_pattern('alp*')
    assert len(results) == 1
    assert hr.last_pattern_reload['matched_count'] == 1


def test_reload_result_construction_validation():
    from core.strategy.strategy_hot_reloader import ReloadResult, ReloadStatus
    with pytest.raises(ValueError):
        ReloadResult('s', ReloadStatus.SUCCESS,
                     timestamp=datetime.now() + timedelta(days=1))
    with pytest.raises(ValueError):
        ReloadResult('', ReloadStatus.SUCCESS)
    with pytest.raises(ValueError):
        ReloadResult('s', 'bogus')
    with pytest.raises(ValueError):
        ReloadResult('s', ReloadStatus.SUCCESS, error=RuntimeError('x'))
    ok = ReloadResult(' s ', 'success')
    assert ok.strategy_name == 's' and ok.status is ReloadStatus.SUCCESS
    assert ReloadResult('s', ReloadStatus.FAILED,
                        error=RuntimeError('x')).error is not None
