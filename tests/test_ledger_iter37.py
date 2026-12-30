"""迭代37: FMP缺字段/综合分空集/恒定特征/风险fallback/画像来源/warmup未知。"""
import numpy as np
import pandas as pd


def test_fmp_composite_empty_none():
    from plugins.sentiment_data_sources.fmp_sentiment_plugin import FMPSentimentPlugin
    p = FMPSentimentPlugin.__new__(FMPSentimentPlugin)
    assert p._calculate_fmp_composite_score([]) is None
    assert FMPSentimentPlugin._parse_data_date('bad').year == 1970
    assert FMPSentimentPlugin._parse_data_date('2026-12-01').year == 2026


def test_interface_composite_empty_none():
    from plugins.sentiment_data_source_interface import ISentimentDataSource

    assert ISentimentDataSource.calculate_composite_sentiment(object(), []) is None


def _svc():
    from core.services.ai_prediction_service import AIPredictionService
    return AIPredictionService.__new__(AIPredictionService)


def test_pattern_features_not_constant():
    svc = _svc()
    up = pd.DataFrame({'close': np.linspace(10, 20, 30), 'volume': np.ones(30) * 100})
    down = pd.DataFrame({'close': np.linspace(20, 10, 30), 'volume': np.ones(30) * 100})
    fu, fd = svc._pattern_feature_dict(up), svc._pattern_feature_dict(down)
    assert fu['pattern_strength'] > 0.5 > fd['pattern_strength']
    assert fu['support_resistance'] == 1.0 and fd['support_resistance'] == 0.0


def test_incremental_feature_gates():
    svc = _svc()
    short = pd.DataFrame({'open': [1] * 10, 'high': [1] * 10, 'low': [1] * 10,
                          'close': [1] * 10, 'volume': [1] * 10})
    assert svc._build_incremental_feature_vector(short, 'trend', {}) is None
    novol = pd.DataFrame({'open': np.ones(30), 'high': np.ones(30),
                          'low': np.ones(30), 'close': np.linspace(10, 12, 30)})
    assert svc._build_incremental_feature_vector(novol, 'trend', {}) is None
    ok = novol.assign(volume=np.ones(30) * 100)
    vec = svc._build_incremental_feature_vector(ok, 'trend', {'horizon': 5})
    assert vec is not None and len(vec) == 14
    # 推理不截尾:改最后一根close特征须变化(截尾则不变)
    ok2 = ok.copy(); ok2.loc[ok2.index[-1], 'close'] = 20.0
    vec2 = svc._build_incremental_feature_vector(ok2, 'trend', {'horizon': 5})
    assert not np.allclose(vec, vec2)


def test_fallback_risk_unknown():
    r = _svc()._get_fallback_risk_assessment()
    assert r['overall_risk'] is None and r['risk_level'] == 'unknown' and r['degraded']


def test_profile_source_field():
    from core.ai.personalized_stock_selection_engine import (
        InvestmentProfile, InvestmentExperience)
    p = InvestmentProfile('u', InvestmentExperience.BEGINNER, 0.0, 180, [], [],
                          '综合', 20, 0.1, 'monthly', {}, [], {},
                          profile_source='default_prior')
    assert p.profile_source == 'default_prior'


def test_warmup_high_volatility_unknown():
    from signals.market_regime import detect_market_volatility
    df = pd.DataFrame({'close': np.linspace(10, 11, 30)})
    out = detect_market_volatility(df)
    assert (out['high_volatility'].iloc[:20] == -1).all()
    assert out['vol_percentile'].iloc[:20].isna().all()


def test_risk_agent_missing_fundamental_very_high():
    from core.agents.risk_agent import RiskAssessmentAgent, RiskLevel
    a = RiskAssessmentAgent.__new__(RiskAssessmentAgent)
    a.config = {'risk_thresholds': {'beta': 1.2}}
    assert a._calculate_credit_risk({}).risk_level == RiskLevel.VERY_HIGH
    assert a._calculate_concentration_risk({}).risk_level == RiskLevel.VERY_HIGH
    assert a._calculate_market_risk(None, {}).risk_level == RiskLevel.VERY_HIGH
    assert a._create_beta_metric(None).risk_level == RiskLevel.VERY_HIGH
    assert a._determine_overall_risk([], []) == RiskLevel.VERY_HIGH


def test_advanced_risk_unassessed_default():
    from core.services.advanced_risk_control_service import AdvancedRiskMetrics
    assert AdvancedRiskMetrics().assessed is False


def test_deploy_gate_missing_baseline():
    from types import SimpleNamespace
    from core.services.auto_training_pipeline import AutoTrainingPipeline
    p = AutoTrainingPipeline.__new__(AutoTrainingPipeline)
    cfg = SimpleNamespace(min_accuracy=0.5, min_f1_score=0.5, deploy_threshold=0.5,
                          allow_cross_sectional_deploy=False)
    ev = {'test_accuracy': 0.9, 'test_f1': 0.9, 'test_basis': 'temporal_oos'}
    assert p._should_deploy_model(ev, cfg) is False
    ev.update(majority_baseline_accuracy=0.5, test_balanced_accuracy=0.9)
    assert p._should_deploy_model(ev, cfg) is True
