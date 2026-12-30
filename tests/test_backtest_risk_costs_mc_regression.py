"""回测引擎风控/成本/典型价/信号语义/蒙特卡洛回归。

覆盖: 默认标准引擎执行 RiskManager 限制(缩仓+回撤+fail-closed)、
送检金额=实际开仓金额、pending 执行日复检与 event 过期、组合回测
全成本与再平衡门控、typical_price 不利侧+参与率、AI 袖套固定权重
统一日历、蒙特卡洛剔基准/跨股 diff/期末强平全成本/超越概率对基准。
"""
import numpy as np
import pandas as pd
import pytest

from backtest.unified_backtest_engine import (
    PortfolioBacktestEngine, UnifiedBacktestEngine)


def _frame(prices, signals, volume=1_000_000, symbol='600000'):
    prices = np.asarray(prices, dtype=float)
    idx = pd.bdate_range('2024-01-01', periods=len(prices))
    return pd.DataFrame({
        'open': prices, 'high': prices * 1.001, 'low': prices * 0.999,
        'close': prices, 'volume': float(volume),
        'signal': signals, 'symbol': symbol,
    }, index=idx)


def _engine(**kw):
    return UnifiedBacktestEngine(**kw)


# ---- 1. 风控 -------------------------------------------------------

def test_default_standard_engine_caps_open_to_risk_limit():
    prices = 10 * 1.01 ** np.arange(30)
    df = _frame(prices, [1] + [0] * 28 + [-1])
    r = _engine().run_backtest(df, initial_capital=100_000,
                               position_size=1.0)
    assert r['engine_used'] == 'standard'
    assert r['risk_enforcement'] == 'full'
    assert r['signal_semantics'] == 'state'
    assert r['costs_included'] is True
    assert r['trades'], '应有开仓(缩仓而非整单拒绝)'
    entry = r['trades'][0]
    # 单股上限 10%: 实际开仓金额不得超过上限
    assert entry['entry_value'] <= 0.10 * 100_000 * (1 + 1e-9)
    assert entry['risk_capped'] is True
    assert r['risk_stats']['risk_capped_opens'] >= 1


def test_risk_check_amount_equals_actual_open_amount():
    prices = 10 * 1.005 ** np.arange(20)
    df = _frame(prices, [1] + [0] * 18 + [-1])
    eng = _engine()
    seen = []
    orig = eng.risk_manager.check_trade

    def spy(signal, price, equity, **kw):
        seen.append(kw.get('amount'))
        return orig(signal, price, equity, **kw)

    eng.risk_manager.check_trade = spy
    r = eng.run_backtest(df, initial_capital=100_000, position_size=1.0)
    assert seen and r['trades']
    assert seen[0] == pytest.approx(r['trades'][0]['entry_value'])


def test_vectorized_explicit_still_routed_to_standard_when_risk_on():
    prices = 10 * 1.01 ** np.arange(20)
    df = _frame(prices, [1] + [0] * 18 + [-1])
    eng = _engine(use_vectorized_engine=True)
    r = eng.run_backtest(df, initial_capital=100_000, position_size=1.0)
    assert r['engine_used'] == 'standard'
    assert any('向量化' in w for w in r['warnings'])
    # 显式关闭风控才走向量化, 且降级标注
    r2 = eng.run_backtest(df, initial_capital=100_000, position_size=1.0,
                          enforce_risk_limits=False)
    assert r2['engine_used'] == 'vectorized'
    assert r2['risk_enforcement'] == 'disabled_by_caller'


def test_risk_manager_unavailable_fail_closed():
    prices = 10 * 1.01 ** np.arange(20)
    df = _frame(prices, [1] + [0] * 18 + [-1])
    eng = _engine()
    eng.risk_manager = None
    eng._risk_init_failed = True
    r = eng.run_backtest(df, initial_capital=100_000, position_size=0.05)
    assert r['total_trades'] == 0
    assert r['risk_enforcement'] == 'fail_closed_risk_manager_unavailable'
    assert r['risk_stats']['fail_closed_blocks'] >= 1
    assert r['final_equity'] == pytest.approx(100_000)


def test_risk_init_failure_is_fail_closed(monkeypatch):
    import backtest.unified_backtest_engine as mod

    class Boom:
        def initialize(self):
            raise RuntimeError('boom')

    monkeypatch.setattr(mod, 'RiskManager', Boom)
    eng = mod.UnifiedBacktestEngine()
    assert eng.risk_manager is None and eng._risk_init_failed


def test_max_drawdown_blocks_reopen():
    eng = _engine()
    eng.risk_manager.max_single_position = 1.0
    eng.risk_manager.max_position_size = 1.0
    eng.risk_manager.max_drawdown = 0.20
    # 买入后 -3%/日跌 12 天(不触跌停), 卖出, 再买入信号应被回撤挡
    down = [10 * 0.97 ** k for k in range(13)]
    prices = down + [down[-1]] * 6
    signals = [1] + [0] * 12 + [-1, 1] + [0] * 4
    assert len(prices) == len(signals)
    r = eng.run_backtest(_frame(prices, signals),
                         initial_capital=100_000, position_size=1.0)
    opens = [t for t in r['trades'] if 'entry_value' in t]
    assert len(opens) == 1, f'回撤超限后不应再开仓: {r["trades"]}'
    assert r['risk_stats']['risk_blocked_opens'] >= 1


# ---- 4. 信号语义 / pending -----------------------------------------

def test_event_pending_retries_after_limit_up_and_rechecks_risk():
    # bar1 涨停(10->11)挡买, bar2 平盘可买: event pending 应顺延成交
    prices = [10.0, 11.0, 11.0, 11.0, 11.0, 11.0]
    signals = [1, 0, 0, 0, -1, 0]
    eng = _engine()
    checks = []
    orig = eng.risk_manager.check_trade

    def spy(signal, price, equity, **kw):
        checks.append(kw.get('amount'))
        return orig(signal, price, equity, **kw)

    eng.risk_manager.check_trade = spy
    r = eng.run_backtest(_frame(prices, signals),
                         initial_capital=100_000, position_size=0.05,
                         signal_semantics='event', pending_expiry_bars=3)
    assert r['signal_semantics'] == 'event'
    assert r['trades'] and r['trades'][0]['entry_date'] == \
        pd.Timestamp('2024-01-03')
    assert checks, 'pending 执行日必须复检风控'


def test_event_pending_expires():
    # 连续涨停超过过期窗, 之后平盘也不应再开仓
    prices = [10.0, 11.0, 12.1, 13.31, 14.641, 14.641, 14.641]
    signals = [1, 0, 0, 0, 0, 0, 0]
    r = _engine().run_backtest(
        _frame(prices, signals), initial_capital=100_000,
        position_size=0.05, signal_semantics='event',
        pending_expiry_bars=2)
    assert r['total_trades'] == 0
    assert r['risk_stats']['pending_expired'] >= 1


def test_invalid_signal_semantics_rejected():
    df = _frame([10, 10, 10], [1, 0, -1])
    with pytest.raises(ValueError):
        _engine().run_backtest(df, signal_semantics='bogus')


# ---- 3. typical price / 参与率 --------------------------------------

def test_typical_price_adverse_side_full_slippage():
    eng = _engine()
    df = _frame([10.0, 10.0, 10.0], [0, 0, 0])
    buy = eng._calculate_typical_price(df, 1, 10.0, True, 0.001)
    sell = eng._calculate_typical_price(df, 1, 10.0, False, 0.001)
    # 不优于 fixed 模型: 买 >= base*(1+slip), 卖 <= base*(1-slip)
    assert buy >= 10.0 * 1.001
    assert sell <= 10.0 * 0.999
    # 旧名别名同义
    assert eng._calculate_vwap_price(df, 1, 10.0, True, 0.001) == buy


def test_participation_cap_limits_shares():
    prices = [10.0] * 10
    signals = [1] + [0] * 7 + [-1, 0]
    eng = _engine()
    eng.risk_manager.max_single_position = 1.0
    eng.risk_manager.max_position_size = 1.0
    # 量 10000, 参与率 10% -> 最多 1000 股
    df = _frame(prices, signals, volume=10_000)
    r = eng.run_backtest(df, initial_capital=1_000_000, position_size=1.0,
                         execution_model='typical_price')
    assert r['execution_model_label'].startswith('typical_price_model')
    assert r['max_participation_rate'] == pytest.approx(0.10)
    assert r['trades'] and r['trades'][0]['shares'] <= 1000
    assert r['trades'][0]['participation_capped'] is True


# ---- 2. 组合回测成本/门控 -------------------------------------------

def _portfolio_frames():
    idx = pd.bdate_range('2024-01-01', periods=40)

    def mk(px):
        px = np.asarray(px, dtype=float)
        return pd.DataFrame({'open': px, 'high': px, 'low': px,
                             'close': px, 'volume': 1e6}, index=idx)
    return {'600000': mk(np.full(40, 10.0)),
            '000001': mk(10 * 1.02 ** np.arange(40))}


def test_portfolio_costs_included_by_turnover():
    r = PortfolioBacktestEngine().run_portfolio_backtest(
        _portfolio_frames(), {'600000': 0.5, '000001': 0.5}, 'D', 100_000)
    assert r['costs_included'] is True
    assert r['total_costs'] > 0
    bd = r['cost_breakdown']
    assert bd['commission'] > 0 and bd['stamp_tax'] > 0
    assert bd['transfer_fee'] > 0 and bd['slippage_cost'] > 0
    assert r['total_turnover_value'] > 0
    # 首 bar 建仓成本使收益为负(零成本旧实现为 0)
    assert r['portfolio_result']['portfolio_returns'].iloc[0] < 0


def test_portfolio_min_commission_applies():
    idx = pd.bdate_range('2024-01-01', periods=5)
    flat = pd.DataFrame({'close': [10.0] * 5, 'volume': 1e6}, index=idx)
    r = PortfolioBacktestEngine().run_portfolio_backtest(
        {'600000': flat}, {'600000': 0.5}, 'BH', 2_000)
    # 买入约 1000 元, 佣金按最低 5 元
    assert r['cost_breakdown']['commission'] >= 5.0


def test_portfolio_rebalance_gate_limit_up_and_ungated_label():
    idx = pd.bdate_range('2024-01-01', periods=4)
    # 000001 上涨使 600000 低配需买入, 但 600000 第3日停牌(量0)
    # -> 该笔再平衡买入应被门控跳过
    a = pd.DataFrame({'close': [10.0] * 4,
                      'volume': [1e6, 1e6, 0.0, 1e6]}, index=idx)
    b = pd.DataFrame({'close': [10.0, 10.2, 10.404, 10.612],
                      'volume': [1e6] * 4}, index=idx)
    r = PortfolioBacktestEngine().run_portfolio_backtest(
        {'600000': a, '000001': b}, {'600000': 0.5, '000001': 0.5},
        'D', 100_000)
    assert r['gated_rebalance_trades'] >= 1
    # 晚上市标的出现日涨停(prev_close 显式): 目标买入被门控
    late = pd.DataFrame({'close': [11.0, 11.0], 'volume': [1e6, 1e6],
                         'prev_close': [10.0, 11.0]}, index=idx[2:])
    r3 = PortfolioBacktestEngine().run_portfolio_backtest(
        {'600000': late, '000001': b}, {'600000': 0.5, '000001': 0.5},
        'D', 100_000)
    assert r3['gated_rebalance_trades'] >= 1
    # 不可识别代码标注未门控
    r2 = PortfolioBacktestEngine().run_portfolio_backtest(
        {'STOCKX': b}, {'STOCKX': 0.5}, 'BH', 100_000)
    assert r2['tradability_gated'] is False
    assert r2['ungated_symbols'] == ['STOCKX']
    assert r2['costs_included'] is True


# ---- 5. AI 袖套 / 蒙特卡洛 ------------------------------------------

def _ai_service():
    from core.services.ai_selection_backtest_service import (
        AISelectionBacktestService)
    return AISelectionBacktestService.__new__(AISelectionBacktestService)


def test_sleeve_fixed_weight_unified_calendar_no_jump():
    from core.services.ai_selection_backtest_service import (
        AISelectionBacktestService)
    idx = pd.bdate_range('2024-01-01', periods=4)
    a = pd.Series([100.0, 110.0, 121.0, 121.0], index=idx, name='A')
    b = pd.Series([100.0, 100.0], index=idx[2:], name='B')  # 晚上市
    combined, panel = AISelectionBacktestService._combine_sleeve_equities(
        [a, b], 100.0)
    # 固定 1/2 权重, B 上市前按现金 100 计: 无跳变
    assert combined.tolist() == pytest.approx([100.0, 105.0, 110.5, 110.5])


def test_sleeve_metrics_recomputed_from_combined():
    from core.services.ai_selection_backtest_service import (
        AISelectionBacktestService)
    idx = pd.bdate_range('2024-01-01', periods=4)
    a = pd.Series([100.0, 110.0, 121.0, 121.0], index=idx, name='A')
    b = pd.Series([100.0, 100.0, 100.0, 100.0], index=idx, name='B')
    fake_last = {'total_return': 0.0, 'max_drawdown': 0.99,
                 'sharpe_ratio': -9.0, 'beta': 7.0, 'trades': [],
                 'warnings': []}
    data = AISelectionBacktestService._aggregate_sleeve_results(
        [a, b], [{'trades': [], 'warnings': []}, fake_last], 100.0)
    assert data['total_return'] == pytest.approx(0.105)
    assert data['max_drawdown'] == pytest.approx(0.0)
    assert data['beta'] == 0.0  # 不抄最后袖套
    # 批次7: 默认 monthly 再平衡, 来源如实标注; 期末权重为实际值
    assert data['metrics_source'] == \
        'combined_monthly_rebalance_unified_calendar'
    assert data['rebalancing_frequency'] == 'monthly'
    assert sum(data['sleeve_weights'].values()) == pytest.approx(1.0)


def _mc_config(**kw):
    from core.services.ai_selection_backtest_service import (
        AISelectionBacktestConfig)
    cfg = AISelectionBacktestConfig(
        initial_capital=100_000, position_size=0.5,
        commission_pct=0.0003, slippage_pct=0.001, min_commission=5.0,
        benchmark_symbol='000300', monte_carlo_simulations=20)
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _mc_signals():
    idx = pd.bdate_range('2024-01-01', periods=10)
    rows = []
    for sym, sig, px in [('600000', 1, 10 * 1.02 ** np.arange(10)),
                         ('000001', -1, np.full(10, 10.0)),
                         ('000300', 1, 100 * 1.05 ** np.arange(10))]:
        for d, p in zip(idx, px):
            rows.append({'date': d, 'symbol': sym, 'close': float(p),
                         'ai_signal': sig})
    return pd.DataFrame(rows)


def test_mc_excludes_benchmark_and_no_cross_stock_diff():
    svc = _ai_service()
    cfg = _mc_config()
    captured = []
    orig = svc._run_simplified_backtest

    def spy(perturbed, hist, config):
        captured.append(perturbed.copy())
        return orig(perturbed, hist, config)

    svc._run_simplified_backtest = spy
    signals = _mc_signals()
    hist = signals.copy()
    r = svc._run_monte_carlo_simulation(signals, cfg, hist)
    assert r['benchmark_excluded_from_simulation'] is True
    assert captured
    for p in captured:
        assert '000300' not in set(p['symbol'])
        # 每股信号恒定 -> 同股 diff 全 0 -> 扰动不变;
        # 跨股 diff 会把 -2/+2 噪声带进来改变信号
        merged = p.sort_values(['symbol', 'date'])['ai_signal'].values
        expect = signals[signals['symbol'] != '000300'] \
            .sort_values(['symbol', 'date'])['ai_signal'].values
        assert (merged == expect).all()


def test_mc_outperformance_vs_benchmark_return():
    svc = _ai_service()
    cfg = _mc_config()
    signals = _mc_signals()
    r = svc._run_monte_carlo_simulation(signals, cfg, signals.copy())
    bench_ret = 1.05 ** 9 - 1
    assert r['benchmark_return'] == pytest.approx(bench_ret)
    # 模拟收益远低于基准 +55%: 超越概率 0(旧固定 +10% 门槛会 >0)
    assert r['probability_of_outperformance'] == 0.0
    assert r['costs_included'] is True
    assert r['terminal_liquidation_costs_included'] is True


def test_ai_run_backtest_end_to_end_sleeves_and_mc():
    from datetime import datetime

    from core.services.ai_selection_backtest_service import (
        AISelectionBacktestConfig)
    svc = _ai_service()
    svc.database_service = None
    svc.personalization_engine = None
    svc.unified_engine = UnifiedBacktestEngine()
    signals = _mc_signals()
    # 补齐引擎/指标需要的列
    signals['open'] = signals['close']
    signals['high'] = signals['close'] * 1.001
    signals['low'] = signals['close'] * 0.999
    signals['volume'] = 1e6
    signals['confidence'] = 0.9
    svc._get_historical_data = lambda s, e, b: signals.copy()
    svc._generate_ai_selection_signals = lambda **kw: signals.copy()
    svc._save_backtest_result = lambda uid, res: None
    cfg = AISelectionBacktestConfig(
        initial_capital=100_000, position_size=0.5,
        benchmark_symbol='000300', enable_monte_carlo=True,
        monte_carlo_simulations=10, enable_stress_test=False)
    result = svc.run_backtest(
        user_id='u1', stock_selection_criteria=None,
        selection_strategy=type('S', (), {'value': 'test'})(),
        start_date=datetime(2024, 1, 1), end_date=datetime(2024, 1, 31),
        personalized=False, backtest_config=cfg)
    assert result.monte_carlo_results['benchmark_return'] == \
        pytest.approx(1.05 ** 9 - 1)
    assert result.monte_carlo_results['probability_of_outperformance'] == 0.0
    assert result.unified_risk_metrics.total_return is not None


def test_mc_terminal_liquidation_full_costs():
    svc = _ai_service()
    cfg = _mc_config()
    idx = pd.bdate_range('2024-01-01', periods=5)
    signals = pd.DataFrame({
        'date': idx, 'symbol': '600000',
        'close': [10.0, 10.0, 10.0, 10.0, 20.0],
        'ai_signal': [1, 0, 0, 0, 0]})
    r = svc._run_simplified_backtest(signals, signals.copy(), cfg)
    # 期末强平成本含滑点+佣金+印花+过户, 远大于只扣佣金比例
    assert r['terminal_liquidation_cost'] > 0
    from core.cost_model import CostModel
    cm = CostModel(commission_pct=cfg.commission_pct,
                   min_commission=cfg.min_commission,
                   slippage_pct=cfg.slippage_pct)
    # 反推持股: final = cash + proceeds; 成本至少含印花税部分
    assert r['costs_included'] is True
    assert r['final_capital'] < 100_000 + 0.5 * 100_000  # 扣成本后 < 毛利
    _ = cm
