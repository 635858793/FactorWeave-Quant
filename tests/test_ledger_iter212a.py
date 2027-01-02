"""迭代212 A路回归:别名/身份互核、attrs降级、严格JSON、优化入口与导出。

口径披露:
- risk_manager 持仓 amount/market_value 为金额别名、quantity/volume 为
  股数别名;双写须同组一致,跨组须有 price/current_price 验证
  金额≈股数*价(1%容差)或金额==股数,否则敞口未知 fail-closed。
- position_manager position_size ∈(0,1] 为现金比例上限,>1 须整数股数
  上限;volume 为股数上限;信号默认 5 天新鲜窗、strength 须 (0,1]。
- trading_controller 指标值域:max_drawdown∈[0,1]、|sharpe|<=100、
  |var_95|<=1(VaR 符号口径不变,负值小幅合法)。
"""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest


def _ohlcv(n=80, seed=1):
    idx = pd.date_range(end=pd.Timestamp.now().normalize(), periods=n, freq='B')
    close = 10 + np.cumsum(np.random.default_rng(seed).normal(0.05, 0.1, n))
    return pd.DataFrame(
        {'open': close, 'high': close + 0.1, 'low': close - 0.1,
         'close': close, 'volume': [1000] * n, 'symbol': ['600000.SH'] * n},
        index=idx)


# ---- 1 risk_manager ----
def _rm(positions):
    from core.risk_manager import RiskManager
    rm = RiskManager()
    assert rm.initialize()
    rm.current_positions = positions
    return rm


def test_risk_inner_identity_conflict_no_close_exemption():
    rm = _rm({'600000.SH': {'symbol': '000001.SZ', 'amount': 90000}})
    assert rm.check_trade(-1, 10.0, 100000, is_closing=True,
                          stock_code='600000.SH', amount=90000) is False
    # 外部量核验也不豁免冲突持仓
    assert rm.check_trade(-1, 10.0, 100000, is_closing=True,
                          stock_code='600000.SH', amount=90000,
                          external_position_amount=90000) is False
    # key 与内列互换同样冲突
    rm = _rm({'000001.SZ': {'symbol': '600000.SH', 'amount': 90000}})
    assert rm.check_trade(-1, 10.0, 100000, is_closing=True,
                          stock_code='600000.SH', amount=90000) is False
    # 内列之间冲突(裸码桥接双市场)
    rm = _rm({'600000': {'symbol': '600000.SH', 'ts_code': '600000.SZ',
                         'amount': 90000}})
    assert rm.check_trade(-1, 10.0, 100000, is_closing=True,
                          stock_code='600000.SH', amount=90000) is False


def test_risk_alias_conflict_exposure_unknown():
    rm = _rm({'600000.SH': {'amount': 1000, 'quantity': 100000,
                            'market_value': 1000000}})
    assert rm.check_trade(1, 10.0, 100000, stock_code='000001.SZ',
                          amount=1000) is False
    # 金额与股数双写无价可核且不一致
    rm = _rm({'600000.SH': {'amount': 1000, 'quantity': 100000}})
    assert rm.check_trade(1, 10.0, 100000, stock_code='000001.SZ',
                          amount=1000) is False
    # 冲突持仓平仓不豁免
    assert rm.check_trade(-1, 10.0, 100000, is_closing=True,
                          stock_code='600000.SH', amount=1000) is False


def test_risk_legit_positions_not_killed():
    rm = _rm({'600000.SH': {'symbol': '600000.SH', 'amount': 90000}})
    assert rm.check_trade(-1, 10.0, 100000, is_closing=True,
                          stock_code='600000.SH', amount=90000) is True
    # 量价双写合法:9000股*10=90000
    rm = _rm({'600000.SH': {'symbol': '600000', 'amount': 90000,
                            'quantity': 9000, 'volume': 9000,
                            'market_value': 90000, 'current_price': 10.0}})
    assert rm.check_trade(-1, 10.0, 100000, is_closing=True,
                          stock_code='600000.SH', amount=90000) is True
    # 小仓开仓合法
    rm = _rm({'600000.SH': {'amount': 1000, 'quantity': 100,
                            'current_price': 10.0}})
    assert rm.check_trade(1, 10.0, 100000, stock_code='000001.SZ',
                          amount=1000) is True


# ---- 2 money_manager ----
def test_money_volume_alias_conflict():
    from core.money_manager import EnhancedMoneyManager
    mm = EnhancedMoneyManager()
    st = mm.update_portfolio_state(
        equity=100000,
        positions={'600000.SH': {'quantity': 100, 'volume': 100000,
                                 'current_price': 10.0}})
    assert mm._state_unknown is True
    assert mm.calculate_position_size(None, 10.0, 9.0, 100000.0) == 0
    for alias in ('shares', 'filled_quantity'):
        mm = EnhancedMoneyManager()
        mm.update_portfolio_state(
            equity=100000,
            positions={'600000.SH': {'quantity': 100, alias: 100000,
                                     'current_price': 10.0}})
        assert mm._state_unknown is True, alias
    # 一致别名合法
    mm = EnhancedMoneyManager()
    st = mm.update_portfolio_state(
        equity=100000,
        positions={'600000.SH': {'quantity': 100, 'volume': 100,
                                 'shares': 100, 'filled_quantity': 100,
                                 'current_price': 10.0}})
    assert mm._state_unknown is False
    assert st['current_risk_exposure'] == pytest.approx(0.01)


def test_money_equity_cash_alias_conflict():
    from core.money_manager import EnhancedMoneyManager
    for info in (
            {'equity': 100000, 'net_assets': 1000, 'positions': {}},
            {'equity': 100000, 'total_equity': 1000, 'positions': {}},
            {'equity': 100000, 'available_cash': 0, 'positions': {}},
            {'equity': 100000, 'cash': 1, 'positions': {}},
            {'equity': 100000, 'net_assets': 1000,
             'available_cash': 0, 'positions': {}}):
        mm = EnhancedMoneyManager()
        assert mm.calculate_position_size(
            None, 10.0, 9.0, 100000.0, position_info=info) == 0, info
    # 一致别名合法给仓
    mm = EnhancedMoneyManager()
    assert mm.calculate_position_size(
        None, 10.0, 9.0, 100000.0,
        position_info={'equity': 100000, 'net_assets': 100000,
                       'total_equity': 100000, 'available_cash': 100000,
                       'cash': 100000, 'positions': {}}) > 0
    # 只有 net_assets 也可作权益
    mm = EnhancedMoneyManager()
    assert mm.calculate_position_size(
        None, 10.0, 9.0, 100000.0,
        position_info={'net_assets': 100000, 'positions': {}}) > 0


# ---- 3 position_manager ----
def _pm():
    from core.position_manager import PositionManager
    return PositionManager(account=SimpleNamespace(available_cash=100000.0))


def _sig(**kw):
    # 迭代215:信号身份必填,夹具带真实 Signal 的 symbol 字段
    base = dict(symbol='600000.SH', signal_type='buy', price=10.0,
                timestamp=datetime.now(), strength=0.8)
    base.update(kw)
    return SimpleNamespace(**base)


def test_position_stale_and_zero_strength():
    pm = _pm()
    assert pm._get_buy_num(_sig(timestamp=datetime(2020, 1, 1),
                                strength=0.0, volume=100,
                                position_size=0.01)) == 0
    assert pm._get_buy_num(_sig(timestamp=datetime(2020, 1, 1))) == 0
    assert pm._get_buy_num(_sig(strength=0.0)) == 0
    assert pm._get_buy_num(_sig(strength=-0.5)) == 0
    assert pm._get_buy_num(_sig(timestamp=datetime.now()
                                + timedelta(days=1))) == 0
    # 缺 timestamp/strength 未知 fail-closed
    assert pm._get_buy_num(SimpleNamespace(signal_type='buy',
                                           price=10.0)) == 0


def test_position_volume_and_size_caps():
    pm = _pm()
    assert pm._get_buy_num(_sig(volume=100, position_size=0.01)) == 100
    assert pm._get_buy_num(_sig(volume=250)) == 200  # 向下整手
    assert pm._get_buy_num(_sig(position_size=0.01)) == 100
    assert pm._get_buy_num(_sig(position_size=500)) == 500  # 股数上限
    assert pm._get_buy_num(_sig(volume=0)) == 0
    assert pm._get_buy_num(_sig(position_size=0)) == 0
    # 无上限合法信号仍按现金给仓
    assert pm._get_buy_num(_sig()) == 9900
    # 昨日信号(新鲜窗内)合法
    assert pm._get_buy_num(
        _sig(timestamp=datetime.now() - timedelta(days=1))) == 9900


# ---- 4 enhanced attrs ----
@pytest.mark.parametrize('attrs', [
    {'degraded': True}, {'assessed': False}, {'coverage': 0.1},
    {'partial': True}, {'success': False}, {'status': 'failed'},
    {'degraded': 'upstream_reason'}, {'dropped_rows': 5},
])
def test_enhanced_attrs_degraded(attrs):
    from core.signal.enhanced import EnhancedSignal
    d = _ohlcv()
    d.attrs.update(attrs)
    r = EnhancedSignal().calculate_signal(d, '600000.SH')
    assert r['degraded'] is True, attrs
    es = EnhancedSignal()
    es.calculate_signals_batch(d, '600000.SH')
    assert es.degraded is True, attrs
    es = EnhancedSignal()
    es.calculate(d, '600000.SH')
    assert es.degraded is True, attrs


def test_enhanced_clean_attrs_not_killed():
    from core.signal.enhanced import EnhancedSignal
    for attrs in ({}, {'degraded': False}, {'degraded': 'false'},
                  {'assessed': True}, {'coverage': 1.0},
                  {'partial': False}, {'status': 'ok'}):
        d = _ohlcv()
        d.attrs.update(attrs)
        r = EnhancedSignal().calculate_signal(d, '600000.SH')
        assert r['degraded'] is False, attrs


# ---- 5 base_strategy validate_data ----
def test_validate_data_time_axis_and_attrs():
    from core.strategy.builtin_strategies import MAStrategy
    stg = MAStrategy()
    d = _ohlcv()
    d['time'] = pd.date_range('2020-01-01', periods=len(d), freq='B')
    ok, errs = stg.validate_data(d)
    assert ok is False and any('time' in e for e in errs), errs
    d = _ohlcv()
    d.attrs.update({'degraded': True})
    ok, errs = stg.validate_data(d)
    assert ok is False and any('attrs' in e for e in errs), errs
    d = _ohlcv()
    d.attrs.update({'assessed': False, 'coverage': 0.1})
    ok, errs = stg.validate_data(d)
    assert ok is False, errs
    # 合法:time 与索引一致 / 纯时分秒列 / 干净 attrs
    d = _ohlcv()
    d['time'] = d.index
    assert stg.validate_data(d) == (True, [])
    d = _ohlcv()
    d['time'] = ['15:00:00'] * len(d)
    assert stg.validate_data(d) == (True, [])
    assert stg.validate_data(_ohlcv()) == (True, [])


# ---- 6 trading_controller ----
def test_controller_metric_ranges():
    from core.trading_controller import TradingController
    c = TradingController.__new__(TradingController)
    bad = c.calculate_risk_metrics({'performance': {
        'max_drawdown': 5, 'sharpe_ratio': 999, 'var_95': -3}})
    assert bad['assessed'] is False
    for perf in ({'max_drawdown': -0.1, 'sharpe_ratio': 1.5, 'var_95': 0.04},
                 {'max_drawdown': 0.1, 'sharpe_ratio': -999, 'var_95': 0.04},
                 {'max_drawdown': 0.1, 'sharpe_ratio': 1.5, 'var_95': 3}):
        assert c.calculate_risk_metrics(
            {'performance': perf})['assessed'] is False, perf
    # 合法含负 VaR(符号口径不变)
    for perf in ({'max_drawdown': 0.1, 'sharpe_ratio': 1.5, 'var_95': 0.04},
                 {'max_drawdown': 0.0, 'sharpe_ratio': -2.0, 'var_95': -0.02},
                 {'max_drawdown': 1.0, 'sharpe_ratio': 10.0, 'var_95': 0.5}):
        assert c.calculate_risk_metrics(
            {'performance': perf})['assessed'] is True, perf


def _controller_with_results(results):
    from core.trading_controller import TradingController
    c = TradingController.__new__(TradingController)
    c._trading_service = SimpleNamespace(
        run_backtest=lambda params: results)
    c._backtest_result_manager = SimpleNamespace(
        add_result=lambda r: True, captured=None)
    orig = c._backtest_result_manager.add_result
    def _add(r, _orig=orig):
        c._backtest_result_manager.captured = r
        return _orig(r)
    c._backtest_result_manager.add_result = _add
    for name in ('log_updated', 'backtest_updated', 'signal_updated'):
        setattr(c, name, SimpleNamespace(emit=lambda *a, **k: None))
    return c


@pytest.mark.parametrize('marker', [
    {'success': False}, {'assessed': False}, {'partial': True},
    {'status': 'failed'}, {'degraded': True}, {'error': 'boom'},
])
def test_controller_bad_markers_not_professional(marker):
    results = {'trades': [], 'duration': 1.0,
               'performance': {'max_drawdown': 0.1, 'sharpe_ratio': 1.5,
                               'var_95': 0.04}}
    results.update(marker)
    c = _controller_with_results(results)
    out = c.run_backtest({'stock': '600000.SH'})
    assert out is not None
    assert c._backtest_result_manager.captured.is_professional is False, marker
    assert out.get('degraded') is True, marker


def test_controller_clean_result_professional():
    results = {'trades': [], 'duration': 1.0, 'success': True,
               'performance': {'max_drawdown': 0.1, 'sharpe_ratio': 1.5,
                               'var_95': 0.04}}
    c = _controller_with_results(results)
    out = c.run_backtest({'stock': '600000.SH'})
    assert c._backtest_result_manager.captured.is_professional is True
    assert not out.get('degraded')


# ---- 7 backtest_validator aliases ----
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


def _trades(**over):
    base = pd.Timestamp.now().normalize() - pd.Timedelta(days=40)
    out = []
    for i in range(12):
        t = {'symbol': '600000.SH', 'side': 'buy', 'direction': 1,
             'order_side': 'buy', 'price': 10.0 + i,
             'fill_price': 10.0 + i, 'filled_price': 10.0 + i,
             'quantity': 100, 'filled_quantity': 100, 'shares': 100,
             'timestamp': str(base + pd.Timedelta(days=i)),
             'trade_time': str(base + pd.Timedelta(days=i)),
             'executed_at': str(base + pd.Timedelta(days=i))}
        t.update(over)
        out.append(t)
    return out


@pytest.mark.parametrize('over', [
    {'direction': 'sell'}, {'order_side': -1}, {'direction': -1},
    {'fill_price': 99.0}, {'filled_price': 98.0},
    {'filled_quantity': 100000}, {'shares': 5000},
    {'trade_time': '2020-01-01'}, {'executed_at': '2019-01-01'},
])
def test_validator_alias_conflicts_bad(over):
    r = _validator_fixture(_trades(**over))
    assert r.is_valid is False, over
    assert any('trades' in e for e in r.errors), (over, r.errors)


def test_validator_alias_consistent_valid():
    r = _validator_fixture(_trades())
    assert r.is_valid is True and r.quality_score == 100.0, r.errors
    # 只有 direction 数值方向也合法
    trades = _trades()
    for t in trades:
        del t['side'], t['order_side']
    r = _validator_fixture(trades)
    assert r.is_valid is True, r.errors


# ---- 8 strict json ----
def test_load_config_duplicate_keys_rejected(tmp_path):
    from core.strategy.builtin_strategies import MAStrategy
    stg = MAStrategy()
    params = {k: {'value': p.value} for k, p in stg.parameters.items()}
    p = tmp_path / 'cfg.json'
    p.write_text('{"name": "WRONG", "name": %s, "parameters": %s}'
                 % (json.dumps(stg.name), json.dumps(params)),
                 encoding='utf-8')
    assert MAStrategy().load_config(str(p)) is False
    p.write_text(json.dumps({'name': stg.name, 'parameters': params}),
                 encoding='utf-8')
    assert MAStrategy().load_config(str(p)) is True


def test_order_repository_duplicate_metadata_rejected():
    from core.trading.order_repository import OrderRepository
    repo = OrderRepository.__new__(OrderRepository)
    repo.last_query_error = None
    # 终态 metadata 重复键:后值与新单一致也不得洗白
    cur = {'order_status': 'filled', 'stock_code': '600000.SH',
           'order_price': 10.0, 'order_quantity': 100,
           'filled_price': 10.0, 'filled_quantity': 100,
           'commission': 1.0, 'user_id': 'u1', 'account_id': 'a1',
           'strategy_id': 's1', 'asset_type': 'stock',
           'order_type': 'limit', 'order_category': 'normal',
           'tags': '[]',
           'metadata': '{"reserved_released": 5000, "reserved_released": 0}',
           'error_message': None, 'error_code': None, 'stop_price': None,
           'execute_time': None, 'contract_multiplier': 1.0,
           'margin_ratio': None, 'strike_price': None,
           'expiry_date': None, 'option_type': None,
           'update_time': '2026-01-01T00:00:00'}
    new = dict(cur)
    new['metadata'] = {'reserved_released': 0}
    new['tags'] = []
    order = SimpleNamespace(order_id='o1', to_dict=lambda: dict(new))
    db = SimpleNamespace(fetch_all=lambda *a, **k: [dict(cur)])
    ok, _ = repo._guard_order_update_snapshot(db, order, 'stock_orders')
    assert ok is False
    # 台账单调量重复键藏回滚
    cur2 = dict(cur)
    cur2['order_status'] = 'submitted'
    cur2['metadata'] = '{"reserved_released": 5000, "reserved_released": 0}'
    new2 = dict(new)
    new2['order_status'] = 'submitted'
    order2 = SimpleNamespace(order_id='o1', to_dict=lambda: dict(new2))
    db2 = SimpleNamespace(fetch_all=lambda *a, **k: [dict(cur2)])
    ok, _ = repo._guard_order_update_snapshot(db2, order2, 'stock_orders')
    assert ok is False


# ---- 9 signal_generation degraded merge ----
def test_optimize_signal_preserves_upstream_degraded():
    from signals.signal_generation import optimize_signal_generation
    m = 80
    d = pd.DataFrame(
        {'buy_prob': [0.9] * m, 'sell_prob': [0.05] * m,
         'hold_prob': [0.05] * m, 'close': np.linspace(10, 12, m),
         'volatility_20d': [np.nan] * m},
        index=pd.date_range(end=pd.Timestamp.now().normalize(),
                            periods=m, freq='B'))
    d.attrs['degraded'] = 'upstream_partial_data'
    d.attrs['partial'] = True
    out = optimize_signal_generation(d)
    assert 'upstream_partial_data' in str(out.attrs.get('degraded'))
    assert 'volatility' in str(out.attrs.get('degraded'))
    assert out.attrs.get('partial') is True
    # 无上游降级时不编造
    d2 = d.copy()
    d2.attrs.clear()
    out2 = optimize_signal_generation(d2)
    assert 'upstream' not in str(out2.attrs.get('degraded'))


# ---- 10 optimize entry + backtest exports ----
def test_backtest_exports_real_classes():
    import backtest
    from backtest.backtest_optimizer import ProfessionalBacktestOptimizer
    from backtest.backtest_validator import ProfessionalBacktestValidator
    from backtest.resource_manager import BacktestResourceManager
    assert backtest.BacktestOptimizer is ProfessionalBacktestOptimizer
    assert backtest.BacktestValidator is ProfessionalBacktestValidator
    assert backtest.ResourceManager is BacktestResourceManager


def test_optimize_strategy_parameters_contract():
    from core.strategy import optimize_strategy_parameters
    d = _ohlcv()
    # 缺 objective_function 明确报错契约,不恒失败假装优化过
    r = optimize_strategy_parameters('MA策略', d,
                                     {'short_period': (5, 20)})
    assert r['success'] is False
    assert 'objective_function' in str(r.get('error_message'))
    # 带 objective 真优化(factory 建实例)
    r = optimize_strategy_parameters(
        'MA策略', d,
        {'short_period': {'values': [3, 5, 8]},
         'long_period': {'values': [15, 20]}},
        objective_function=lambda signals, data: float(len(signals)),
        max_evaluations=10, parallel=False)
    assert r['success'] is True, r
    assert set(r['best_parameters']) == {'short_period', 'long_period'}
    assert r['total_evaluations'] == 6
    # 未知策略明确失败
    r = optimize_strategy_parameters(
        '不存在的策略xyz', d, {'short_period': (5, 20)},
        objective_function=lambda signals, data: 1.0)
    assert r['success'] is False


def test_compliance_duplicate_json_degraded(tmp_path):
    import sqlite3
    from core.risk.compliance_audit_logger import ComplianceAuditLogger
    db = str(tmp_path / 'audit.db')
    lg = ComplianceAuditLogger(db_path=db)
    now = datetime.now().isoformat()
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO audit_records (event_id, timestamp, event_type,"
        " user_id, symbols, context, request_details)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        ('e-bad', now, 'data_access', 'u1', '["600000.SH"]',
         '{"approved": false, "approved": true}', '{}'))
    conn.execute(
        "INSERT INTO audit_records (event_id, timestamp, event_type,"
        " user_id, symbols, context, request_details)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        ('e-ok', now, 'data_access', 'u1', '["600000.SH"]',
         '{"approved": true}', '{}'))
    conn.commit()
    conn.close()
    records = lg.query_records(limit=10)
    ids = [r['event_id'] for r in records]
    assert 'e-ok' in ids and 'e-bad' not in ids
    assert lg.last_query_degraded is True
    assert 'invalid_json' in lg.last_query_degraded_reasons


def test_order_ledger_metadata_duplicate_rejected():
    from core.trading.order_repository import OrderRepository
    repo = OrderRepository.__new__(OrderRepository)
    repo.last_query_error = None
    repo.cache = SimpleNamespace(update=lambda o: None)
    # update_order_ledger_metadata 经 service_container 取 DB:
    # 存量 metadata 重复键须按损坏拒绝覆写待对账
    from core.plugin_types import AssetType
    fake_db = SimpleNamespace(
        fetch_all=lambda *a, **k: [{
            'metadata': '{"reserved_released": 5000,'
                        ' "reserved_released": 0}',
            'account_id': 'a1'}],
        execute_query=lambda *a, **k: 1)
    repo.service_container = SimpleNamespace(
        resolve=lambda cls: fake_db)
    order = SimpleNamespace(
        order_id='o1', account_id='a1', asset_type=AssetType.STOCK_A,
        metadata={'reserved_released': 0})
    assert repo.update_order_ledger_metadata(order) is False
    assert repo.last_query_error == 'ledger_metadata_corrupt'
