"""迭代41:止损止盈组件失败None化/动态风控缺字段assessed/screener无日期新鲜度。"""
import numpy as np
import pandas as pd


def _kdata(n=60, price=10.0):
    rng = np.random.default_rng(7)
    close = price + np.cumsum(rng.normal(0, 0.05, n))
    return pd.DataFrame({
        'date': pd.bdate_range('2026-01-01', periods=n),
        'open': close, 'high': close + 0.1, 'low': close - 0.1,
        'close': close, 'volume': [1000] * n})


def test_stop_loss_component_failure_not_widest_stop():
    from core.stop_loss import AdaptiveStopLoss
    sl = AdaptiveStopLoss()
    # 样本不足: ATR/MA/波动率全 None, 仅 trailing 有效 -> 不得钳成 0.9*price 最宽
    short = _kdata(5)
    stop = sl.calculate_stop_price(short, 10.0, {'position': 100, 'entry_price': 10.0,
                                                  'highest_price': 10.0})
    assert stop is not None and stop > 9.0
    # 空数据/坏价 -> None 不冒充 0
    assert sl.calculate_stop_price(pd.DataFrame(), 10.0, {}) is None
    assert sl.calculate_stop_price(_kdata(), 0.0, {}) is None
    assert sl.calculate_stop_price(_kdata(), float('nan'), {}) is None
    # 全组件失败 -> None
    assert sl._select_stop_price(10.0, {'atr': None, 'ma': 0.0,
                                        'trailing': float('nan'), 'volatility': None},
                                 {}, 1) is None
    # 正常数据仍出有效止损
    ok = sl.calculate_stop_price(_kdata(), 10.0, {'position': 100, 'entry_price': 10.0})
    assert ok is not None and 0 < ok < 10.0


def test_take_profit_short_failure_not_widest():
    from core.take_profit import AdaptiveTakeProfit
    tp = AdaptiveTakeProfit()
    assert tp._select_profit_price(10.0, {'atr': None, 'ma': 0.0,
                                          'trailing': None, 'volatility': float('nan')},
                                   {}, -1) is None
    assert tp.calculate_profit_price(pd.DataFrame(), 10.0, {}) is None
    ok = tp.calculate_profit_price(_kdata(), 10.0, {'position': 100, 'entry_price': 10.0})
    assert ok is not None and ok > 10.0


def test_dynamic_risk_missing_fields_not_assessed():
    from core.services.dynamic_risk_adjustment_service import DynamicRiskAdjustmentEngine
    eng = DynamicRiskAdjustmentEngine()
    need, rules = eng.evaluate_adjustment_need({})
    assert need is False and rules == []
    assert eng.last_evaluation['assessed'] is False
    assert 'risk_score' in eng.last_evaluation['missing_fields']
    # 齐全且高风险 -> assessed 且触发
    need, rules = eng.evaluate_adjustment_need(
        {'risk_score': 0.9, 'volatility': 0.3, 'historical_volatility': 0.2})
    assert eng.last_evaluation['assessed'] is True
    assert need is True and any(r.name == 'high_risk_reduction' for r in rules)
    # ML 特征缺字段不编造
    assert eng._prepare_ml_features({'risk_score': 0.5}) == []


def test_dynamic_risk_execute_absolute_assignment():
    from core.services.dynamic_risk_adjustment_service import DynamicRiskAdjustmentEngine
    eng = DynamicRiskAdjustmentEngine()
    need, rules = eng.evaluate_adjustment_need(
        {'risk_score': 0.9, 'volatility': 0.1, 'historical_volatility': 0.2})
    assert eng.execute_adjustment(rules, {'risk_score': 0.9}) is True
    # stop_loss_adjustment 初值 0, 原 *= 恒不生效; 现应为 +0.02
    assert abs(eng.current_params['stop_loss_adjustment'] - 0.02) < 1e-9
    assert abs(eng.current_params['risk_budget_multiplier'] - 0.8) < 1e-9


def test_screener_no_date_freshness_fail_closed():
    from core.stock_screener import StockScreener
    scr = StockScreener.__new__(StockScreener)

    class DM:
        def __init__(self, df):
            self.df = df

        def get_kdata(self, code):
            return self.df

        def get_stock_info(self, code):
            return {'name': 'x', 'industry': 'y', 'pe': 1, 'pb': 1, 'roe': 1}

    nodate = _kdata(60).drop(columns=['date'])
    scr.data_manager = DM(nodate)
    out = scr.screen_by_technical(['600519'], {})
    assert len(out) == 0  # 无日期无法验新鲜度, 不入选
    nat = _kdata(60)
    nat.loc[nat.index[-1], 'date'] = pd.NaT
    scr.data_manager = DM(nat)
    assert len(scr.screen_by_technical(['600519'], {})) == 0


def test_field_mapping_cache_no_cross_mapping():
    from core.data.field_mapping_engine import FieldMappingEngine
    eng = FieldMappingEngine.__new__(FieldMappingEngine)
    from core.data.field_mapping_engine import FieldTypeDetector, FuzzyMatcher
    eng._mapping_cache = {}
    eng.type_detector = FieldTypeDetector()
    eng.fuzzy_matcher = FuzzyMatcher()
    eng._IDENTITY_FIELDS = FieldMappingEngine._IDENTITY_FIELDS
    col = pd.Series([1.0, 2.0, 3.0])
    r1 = eng._map_single_field('amt', col, {'amt': 'amount'}, [], data_type='kline')
    r2 = eng._map_single_field('amt', col, {'amt': 'turnover'}, [], data_type='kline')
    assert r1.target_field == 'amount' and r2.target_field == 'turnover'


def test_quality_cache_asset_key_isolation():
    from core.services.unified_data_manager import UnifiedDataManager
    import threading
    udm = UnifiedDataManager.__new__(UnifiedDataManager)
    udm._quality_score_cache = {}
    udm._quality_cache_lock = threading.RLock()
    udm._quality_cache_ttl = 300
    udm._set_quality_score_to_cache('000001', '1d', '', '2026-12-30', 95.0,
                                    asset_type='stock_a')
    assert udm._get_quality_score_from_cache('000001', '1d', asset_type='stock_a') == 95.0
    assert udm._get_quality_score_from_cache('000001', '1d', asset_type='index') is None


def test_risk_control_nan_metrics_conservative():
    from core.risk_control import RiskControlStrategy
    rc = RiskControlStrategy()
    stop = rc.calculate_stop_loss('600519', 10.0, 100,
                                  {'market_risk': {'volatility': float('nan'), 'beta': 1.0}})
    assert stop == 9.5  # NaN 不得生成永不触发的 NaN 止损价
    tp = rc.calculate_take_profit('600519', 10.0, -100,
                                  {'market_risk': {'volatility': -0.2, 'beta': 1.0}})
    assert tp == 9.5
    rc.stop_loss_levels['600519'] = float('nan')
    triggered, _ = rc.check_stop_loss_trigger('600519', 100, 10.0, 9.4)
    assert triggered is True  # NaN 存量水平走固定兜底仍能触发


def test_indicator_dependency_no_cross_symbol():
    import asyncio
    from core.services.indicator_dependency_manager import IndicatorDependencyManager
    mgr = IndicatorDependencyManager.__new__(IndicatorDependencyManager)
    mgr.compute_cache = {}
    mgr.compute_nodes = {}
    mgr.cache_ttl = __import__('datetime').timedelta(minutes=5)

    class R:
        calculation_time = __import__('datetime').datetime.now()
    mgr._cache_result('ema_12', '600519', R(), {'date': '2026-12-30'})
    assert mgr._get_cached_result('ema_12', '000001', {'date': '2026-12-30'}) is None
    assert mgr._get_cached_result('ema_12', '600519', {'date': '2026-12-29'}) is None
    assert mgr._get_cached_result('ema_12', '600519', {'date': '2026-12-30'}) is not None
    order = mgr._determine_compute_order([
        {'indicator_id': 'ema_12', 'symbol': '600519', 'data_point': {}},
        {'indicator_id': 'ema_12', 'symbol': '000001', 'data_point': {}}])
    assert len(order) == 2  # 同指标多股不静默丢失


def test_custom_task_not_fake_completed():
    import asyncio
    from distributed_node.task_executor import TaskExecutor
    ex = TaskExecutor.__new__(TaskExecutor)
    out = asyncio.run(ex._execute_custom('t1', {'x': 1}))
    assert out['status'] == 'degraded'


def test_bettafish_latest_risk_age_and_stock():
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    from core.agents.bettafish_agent import BettaFishAgent
    agent = BettaFishAgent.__new__(BettaFishAgent)
    old = SimpleNamespace(stock_code='600519',
                          assessment_time=datetime.now() - timedelta(hours=2))
    fresh_other = SimpleNamespace(stock_code='000001', assessment_time=datetime.now())
    agent.risk_agent = SimpleNamespace(_cache_ttl=1800, _risk_cache={
        'a': {'status': 'success', 'assessment_result': old},
        'b': {'status': 'success', 'assessment_result': fresh_other}})
    assert agent._latest_risk_assessment() is fresh_other
    assert agent._latest_risk_assessment(stock_code='600519') is None  # 陈旧不冒充
    assert agent._latest_risk_assessment(stock_code='000001') is fresh_other


def test_screener_fundamental_stale_rejected():
    from core.stock_screener import StockScreener
    scr = StockScreener.__new__(StockScreener)
    old = _kdata(60)
    old['date'] = pd.bdate_range('2020-01-01', periods=60)

    class DM:
        def get_stock_list(self):
            return pd.DataFrame([{'code': '600519', 'name': 'x', 'industry': 'y',
                                  'pe': 10, 'pb': 1, 'roe': 20}])

        def get_kdata(self, code):
            return old
    scr.data_manager = DM()
    out = scr.screen_by_fundamental(['600519'],
                                    {'pe_min': 0, 'pe_max': 100, 'pb_min': 0,
                                     'pb_max': 10, 'roe_min': 0})
    assert len(out) == 0
    try:
        scr.apply_template(pd.DataFrame({'change': [1]}), '不存在模板')
        raise AssertionError('unknown template silently passed')
    except ValueError:
        pass


def test_advanced_risk_nan_not_low():
    from core.services.advanced_risk_control_service import (
        AdvancedRiskControlService, AdvancedRiskMetrics)
    svc = AdvancedRiskControlService.__new__(AdvancedRiskControlService)
    m = AdvancedRiskMetrics()
    m.herding_risk = float('nan')
    m.assessed = True
    assert svc._calculate_overall_risk_score(m) == 1.0
    assert svc._get_risk_level(float('nan')) == 'critical'


def test_regime_none_not_trigger_and_empty_not_success():
    from core.services.dynamic_risk_adjustment_service import DynamicRiskAdjustmentEngine
    eng = DynamicRiskAdjustmentEngine()
    need, rules = eng.evaluate_adjustment_need(
        {'risk_score': 0.1, 'volatility': 0.1, 'historical_volatility': 0.2,
         'market_regime': None, 'previous_market_regime': 'bull'})
    assert not any(r.name == 'regime_change_adjustment' for r in rules)
