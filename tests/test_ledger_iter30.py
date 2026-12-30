"""迭代30回归:TET变换后门/UniPlugin验证口径/load_kline混源/适当性中性簇。"""
import pandas as pd
import pytest


def _bad_kline():
    return pd.DataFrame({
        'open': [0.0] * 5, 'high': [0.0] * 5, 'low': [0.0] * 5,
        'close': [0.0] * 5, 'volume': [100] * 5})


def _good_kline(n=30):
    base = [10.0 + i * 0.01 for i in range(n)]
    return pd.DataFrame({
        'open': base, 'high': [b + 0.1 for b in base],
        'low': [b - 0.1 for b in base], 'close': base,
        'volume': [1000] * n, 'amount': [10000.0] * n})


def test_monitor_historical_kline_alias_not_unknown():
    from core.risk.data_quality_monitor import DataQualityMonitor
    m = DataQualityMonitor()
    bad = m.evaluate_data_quality(_bad_kline(), 'historical_kline')
    assert bad.overall_score < 0.6  # 原 unknown 口径评 0.93 good
    good = m.evaluate_data_quality(_good_kline(), 'historical_kline')
    assert good.overall_score >= 0.6


def test_execute_with_monitoring_data_type_rejects_bad_kline():
    from core.data_quality_risk_manager import DataQualityRiskManager
    mgr = DataQualityRiskManager()
    _, val = mgr.execute_with_monitoring(
        'p1', lambda: _bad_kline(), data_type='historical_kline')
    assert val.is_valid is False
    _, val2 = mgr.execute_with_monitoring(
        'p1', lambda: _good_kline(), data_type='historical_kline')
    assert val2.is_valid is True


def test_quality_statistics_no_fabricated_submetrics():
    from core.data_quality_risk_manager import DataQualityRiskManager
    mgr = DataQualityRiskManager()
    mgr.execute_with_monitoring('p1', lambda: _good_kline(),
                                data_type='historical_kline')
    stats = mgr.get_quality_statistics()
    if 'overall' in stats:
        assert stats['accuracy'] is None
        assert stats['uniqueness'] is None


def test_tet_transform_recomputes_self_reported_score():
    from core.tet_data_pipeline import TETDataPipeline
    from core.plugin_types import DataType
    pipe = TETDataPipeline.__new__(TETDataPipeline)
    pipe.field_mapping_engine = None
    import logging
    pipe.logger = logging.getLogger('t')
    pipe.null_values = []
    df = _bad_kline()
    df['data_quality_score'] = 0.99
    from types import SimpleNamespace
    out = pipe.transform_data(df, SimpleNamespace(data_type=DataType.HISTORICAL_KLINE))
    assert not (out['data_quality_score'] == 0.99).all()


def test_tet_basic_mapping_failure_returns_empty_not_raw():
    from core.tet_data_pipeline import TETDataPipeline
    from core.plugin_types import DataType
    from types import SimpleNamespace
    pipe = TETDataPipeline.__new__(TETDataPipeline)
    import logging
    pipe.logger = logging.getLogger('t')
    pipe.field_mappings = {}
    pipe.null_values = []
    pipe._clean_data = lambda d: (_ for _ in ()).throw(RuntimeError('boom'))
    out = pipe._apply_basic_mapping(
        _good_kline(), SimpleNamespace(data_type=DataType.HISTORICAL_KLINE))
    assert len(out) == 0 and list(out.columns) == []


def test_suitability_unknown_is_zero_not_neutral_or_perfect():
    from core.services.ai_selection_risk_control_service import (
        AISelectionRiskControlService)
    svc = AISelectionRiskControlService.__new__(AISelectionRiskControlService)
    # 无画像/无数据:未评估记0,不冒充适当(高分=适当)
    assert svc._assess_personalization_appropriateness(None, ['600519']) == 0.0
    assert svc._assess_suitability(None, None, None) == 0.0
    from types import SimpleNamespace
    profile = SimpleNamespace()  # 无任何字段
    assert svc._check_investment_goal_match(profile, None) == 0.0
    assert svc._check_risk_tolerance_match(profile, None) == 0.0


def test_load_kline_dedup_mixed_source(tmp_path):
    # 直接验去重逻辑口径:同日多源/多复权只留一行,none优先
    df = pd.DataFrame({
        'timestamp': pd.to_datetime(['2026-01-05'] * 3 + ['2026-01-06']),
        'frequency': ['1d'] * 4,
        'adj_type': ['qfq', 'none', 'none', 'none'],
        'data_source': ['a', 'b', 'c', 'b'],
        'updated_at': pd.to_datetime(
            ['2026-01-07', '2026-01-06', '2026-01-08', '2026-01-06']),
        'close': [9.0, 10.0, 10.5, 10.2]})
    rank = {'none': 0, 'qfq': 1, 'hfq': 2}
    df['_adj_rank'] = df['adj_type'].map(lambda v: rank.get(str(v).lower(), 3))
    out = (df.sort_values(['timestamp', 'frequency', '_adj_rank', 'updated_at'],
                          ascending=[True, True, True, False])
           .drop_duplicates(subset=['timestamp', 'frequency'], keep='first'))
    assert len(out) == 2
    first = out[out['timestamp'] == '2026-01-05'].iloc[0]
    assert first['adj_type'] == 'none' and first['data_source'] == 'c'


def test_risk_agent_empty_metrics_not_very_low():
    from core.agents.risk_agent import RiskAssessmentAgent, RiskLevel
    agent = RiskAssessmentAgent.__new__(RiskAssessmentAgent)
    assert agent._determine_overall_risk([], []) == RiskLevel.VERY_HIGH
    assert agent._calculate_risk_score([]) == 100.0


def test_liquidity_and_timeliness_unknown_zero():
    from core.services.ai_selection_integration_service import (
        AISelectionIntegrationService)
    svc = AISelectionIntegrationService.__new__(AISelectionIntegrationService)
    assert svc._calculate_liquidity_score(pd.DataFrame({'close': [1.0]})) == 0.0
    from core.risk.data_quality_monitor import DataQualityMonitor
    m = DataQualityMonitor()
    assert m._assess_timeliness(pd.DataFrame({'close': [1.0]}), {}) == 0.0
