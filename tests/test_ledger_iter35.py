# -*- coding: utf-8 -*-
"""台账迭代35: backfill时效未评估不编分/订单幂等分页扫描。"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _df():
    import pandas as pd
    return pd.DataFrame({
        'date': pd.to_datetime(['2020-01-02', '2020-01-03']),
        'open': [10.0, 10.5], 'high': [11.0, 11.0],
        'low': [9.5, 10.0], 'close': [10.5, 10.8],
        'volume': [1000, 1200]})


def test_backfill_timeliness_unassessed_without_expected_end():
    from core.risk.data_quality_monitor import DataQualityMonitor
    m = DataQualityMonitor()
    report = m.evaluate_data_quality(_df(), 'kline', {'backfill': True})
    assert 'timeliness' not in report.metrics
    assert report.data_info.get('timeliness') == \
        'unassessed_backfill_no_expected_end'


def test_backfill_timeliness_scored_against_expected_end():
    from core.risk.data_quality_monitor import DataQualityMonitor
    m = DataQualityMonitor()
    exact = m.evaluate_data_quality(_df(), 'kline',
                             {'backfill': True, 'expected_end': '2020-01-03'})
    assert exact.metrics['timeliness'] == 1.0
    stale = m.evaluate_data_quality(_df(), 'kline',
                             {'backfill': True, 'expected_end': '2020-02-02'})
    assert stale.metrics['timeliness'] == 0.0


def test_order_idempotency_scan_paginates_beyond_1000():
    """落盘幂等扫描须分页:目标单在第1001条也要命中,不重复下单。"""
    from tests.test_order_fix import _service, _request, _MemRepo

    class _PagedRepo(_MemRepo):
        def query_orders(self, query, raise_on_error=False):
            rows = [o for o in self.orders.values()
                    if not query.account_id
                    or o.account_id == query.account_id]
            return rows[query.offset:query.offset + query.limit]

    svc = _service()
    svc.repository = _PagedRepo()
    target = svc.create_order(_request(client_order_id='K-OLD'))
    assert target is not None
    # 目标单挪到最后:前面塞1000条填充单,单页limit=1000扫不到
    orders = {'filler-%d' % i: type('O', (), {
        'order_id': 'filler-%d' % i, 'account_id': 'test_account',
        'client_order_id': 'F%d' % i, 'metadata': {}})()
        for i in range(1000)}
    orders[target.order_id] = target
    svc.repository.orders = orders
    svc2 = _service()
    svc2.repository = svc.repository
    assert svc2.create_order(_request(client_order_id='K-OLD')) is target
    assert len(svc.repository.orders) == 1001  # 未重复下单


def test_screener_as_of_pit_guard():
    import pandas as pd
    import pytest
    from core.stock_screener import StockScreener
    scr = StockScreener.__new__(StockScreener)
    scr.data_manager = None
    with pytest.raises(ValueError):
        scr.screen_by_fundamental(['600519'], {}, as_of='2020-01-01')
    with pytest.raises(ValueError):
        scr.screen_by_capital(['600519'], {}, as_of='2020-01-01')


def test_wf_kwargs_factory_not_trusted():
    import pandas as pd
    import pytest
    from backtest.strategy_optimizer import StrategyParameterOptimizer
    from tests.test_wf_warmup_udm_pit_survivorship import _wf_data, _metrics

    def factory(data, **kw):  # 忽略warmup全段评分,不得被信任
        return lambda params: (_metrics(0.19), 0.19)

    opt = StrategyParameterOptimizer()
    with pytest.raises(ValueError, match='warmup_bars'):
        opt.walk_forward_optimization(
            _wf_data(), {'x': [1]}, factory, train_size=40, test_size=10,
            step_size=10, purge_bars=0, warmup_bars=15)


def test_wf_panel_input_rejected_and_empty_windows_warned():
    import pandas as pd
    import pytest
    from backtest.strategy_optimizer import StrategyParameterOptimizer
    from tests.test_wf_warmup_udm_pit_survivorship import _wf_data, _metrics

    def factory(data, warmup_bars=0):
        return lambda params: (_metrics(0.01), 0.01)

    opt = StrategyParameterOptimizer()
    panel = pd.concat([_wf_data(50).assign(code='A'),
                       _wf_data(50).assign(code='B')])
    with pytest.raises(ValueError, match='单标的|严格递增'):
        opt.walk_forward_optimization(
            panel, {'x': [1]}, factory, train_size=40, test_size=10,
            step_size=10, purge_bars=0, warmup_bars=0)
    res = opt.walk_forward_optimization(
        _wf_data(30), {'x': [1]}, factory, train_size=40, test_size=10,
        step_size=10, purge_bars=0, warmup_bars=0)
    assert res['windows'] == [] and res['aggregate_metrics'] == {}
    assert any('no walk-forward windows' in w for w in res['warnings'])


def test_jit_ultra_empty_and_undefined_metrics():
    import numpy as np
    from backtest.jit_optimizer import (optimized_backtest_core,
                                       calculate_sharpe_ratio_jit,
                                       calculate_max_drawdown_jit,
                                       batch_calculate_metrics)
    pos, cap, ret = optimized_backtest_core(
        np.zeros(0), np.zeros(0), 100000.0, 1.0)
    assert len(pos) == len(cap) == len(ret) == 0
    assert np.isnan(calculate_sharpe_ratio_jit(np.zeros(0)))
    assert np.isnan(calculate_sharpe_ratio_jit(np.array([0.01])))
    assert np.isnan(calculate_max_drawdown_jit(np.zeros(0)))
    assert np.isnan(batch_calculate_metrics(np.zeros((2, 0)))).all()
    from backtest.ultra_performance_optimizer import UltraPerformanceOptimizer
    pos, cap, ret = UltraPerformanceOptimizer._ultra_fast_backtest_core(
        np.zeros(0), np.zeros(0), 100000.0, 1.0)
    assert len(cap) == 0


def test_screener_capital_unknown_not_zero():
    from core.stock_screener import StockScreener
    scr = StockScreener.__new__(StockScreener)
    scr.data_manager = object()  # 无 get_capital_flow 方法
    assert scr.get_main_force('600519') is None
    assert scr.get_north_money('600519') is None
    assert scr.screen_by_capital(
        ['600519'], {'main_force_days': 5, 'north_days': 5,
                     'main_force_amount': -1e18,
                     'north_amount': -1e18}).empty


def test_ai_selection_completeness_no_data_zero_not_full():
    from core.services.ai_selection_risk_control_service import (
        AISelectionRiskControlService)
    svc = AISelectionRiskControlService.__new__(
        AISelectionRiskControlService)
    svc._database_service = None
    assert svc._check_price_data_completeness(['600519']) == 0.0
    assert svc._check_fundamental_data_completeness(['600519']) == 0.0
    assert svc._check_technical_data_completeness(['600519']) == 0.0
    assert svc._check_data_timeliness(['600519']) == 0.0


def test_announcement_unknown_confidence_zero():
    from core.services.announcement_parser import AnnouncementParser
    parser = AnnouncementParser.__new__(AnnouncementParser)
    # 无规则时走异常/无命中路径,置信不得编0.5
    parser.category_rules = {}
    _cat, _sub, conf = parser._classify_announcement('标题', '内容')
    assert conf == 0.0
