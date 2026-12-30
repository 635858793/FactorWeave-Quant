# -*- coding: utf-8 -*-
"""台账迭代32: dummy/零分入融合、先验冒充历史、路由先验、幂等占键。"""
import asyncio
import os
from datetime import datetime
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _pred(model, value, score, md=None):
    from core.ai.intelligent_selection.fusion_engine import ModelPrediction
    return ModelPrediction(model_type=model, prediction_value=value, score=score,
                           timestamp=datetime.now(), metadata=md or {'is_real': True})


def test_fusion_all_zero_score_no_equal_weight():
    from core.ai.intelligent_selection.fusion_engine import WeightedAverageFusion, VotingFusion
    from core.ai.intelligent_selection.config.selector_config import FusionConfig
    preds = [_pred('xgboost', 10.0, 0.0), _pred('lstm', 20.0, 0.0)]
    r = WeightedAverageFusion(FusionConfig()).fuse_predictions(preds)
    assert r.contributing_models == [] and r.metadata['no_signal'] is True
    r2 = VotingFusion(FusionConfig()).fuse_predictions(preds)
    assert r2.contributing_models == [] and r2.metadata['no_signal'] is True


def test_fusion_none_and_dummy_excluded_not_equalized():
    from core.ai.intelligent_selection.fusion_engine import WeightedAverageFusion
    from core.ai.intelligent_selection.config.selector_config import FusionConfig
    preds = [_pred('a', 10.0, None), _pred('b', 20.0, 0.9),
             _pred('xgboost', 0.0, 0.9, {'is_real': False, 'using_fallback': True})]
    r = WeightedAverageFusion(FusionConfig()).fuse_predictions(preds)
    assert r.final_prediction == 20.0 and r.contributing_models == ['b']
    assert set(r.metadata['excluded_models']) == {'a', 'xgboost'}


def test_fusion_prior_not_masquerading_history():
    from core.ai.intelligent_selection.fusion_engine import WeightedAverageFusion
    from core.ai.intelligent_selection.config.selector_config import FusionConfig
    f = WeightedAverageFusion(FusionConfig())
    r = f.fuse_predictions([_pred('xgboost', 10.0, 0.5), _pred('linear_regression', 20.0, 0.5)])
    assert r.final_prediction == 15.0  # 同score等权,不吃0.85:0.6先验
    assert 'no_measured_history' in r.metadata['weight_source']
    assert f.weight_calculator.historical_performance == {}


def test_agent_fusion_unmeasured_zero_weight_and_phantom():
    from core.agents.fusion_engine import SignalFusionEngine, FusionStrategy
    eng = SignalFusionEngine()
    out = asyncio.run(eng.fuse_signals('600519', {
        'technical_analysis': {'status': 'success', 'analysis_result':
                               {'signal_value': 1.0, 'score': 1.0}},
        'sentiment_analysis': {'status': 'success', 'analysis_result':
                               {'sentiment_score': 0.0, 'score': None}},
    }, FusionStrategy.WEIGHTED_AVERAGE))
    assert out['fusion_result'].final_signal == 1.0  # 未实测不稀释
    empty = eng._extract_agent_signals({
        'sentiment_analysis': {'status': 'success', 'analysis_result': {}},
        'news_analysis': {'status': 'success', 'analysis_result': {}},
        'technical_analysis': {'status': 'success', 'analysis_result': {}},
        'risk_assessment': {'status': 'success', 'assessment_result': {}},
    })
    assert empty == []


def test_data_router_prior_sorting_and_confidence_none():
    from core.data_router import DataRouter, DataSource
    router = DataRouter.__new__(DataRouter)
    import threading
    router._router_lock = threading.RLock()
    from core.data_router import DataSourceInfo, AssetType, DataType
    router._data_sources = {
        DataSource.BINANCE: DataSourceInfo(
            source=DataSource.BINANCE, asset_types=[AssetType.CRYPTO],
            data_types=[DataType.HISTORICAL_KLINE], success_rate=0.98,
            avg_response_time_ms=300, quality_score=0.95),
        DataSource.YAHOO: DataSourceInfo(
            source=DataSource.YAHOO, asset_types=[AssetType.CRYPTO],
            data_types=[DataType.HISTORICAL_KLINE], success_rate=0.5,
            avg_response_time_ms=2000, quality_score=0.5),
    }
    router.update_source_health(DataSource.YAHOO, True, response_time_ms=1500, success=True)
    # 实测源优先于零样本先验满分源
    assert router._select_most_reliable_sources(
        [DataSource.BINANCE, DataSource.YAHOO])[0] == DataSource.YAHOO
    assert router._select_fastest_sources(
        [DataSource.BINANCE, DataSource.YAHOO])[0] == DataSource.YAHOO
    st = router.get_data_sources_status()
    assert st['yahoo']['prior_success_rate'] == 0.5  # 先验不被EMA回填污染
    assert st['yahoo']['success_rate'] == 1.0
    assert router._route_score_source([DataSource.BINANCE]) == 'prior_unverified'


def test_idempotency_release_on_presubmit_failure_and_atomic_gate():
    from core.trading.order_executor import OrderExecutor
    from core.trading.order_models import OrderStatus
    ex = OrderExecutor.__new__(OrderExecutor)
    order = SimpleNamespace(order_id='o1', account_id='a1', client_order_id='c1',
                            order_status=OrderStatus.PENDING, metadata={})
    assert ex._submit_gate(order) is None
    assert ex._submit_gate(order) is not None  # 重复拒绝
    ex._release_submit_keys(order)  # 报单前失败释放
    assert ex._submit_gate(order) is None  # 合法重试不误杀


def test_hybrid_zero_score_not_in_denominator():
    from core.services.hybrid_recommendation_engine import RecommendationFusionEngine
    eng = RecommendationFusionEngine.__new__(RecommendationFusionEngine)
    eng.weights = {'traditional': 0.4, 'bettafish': 0.6}
    out = eng._fuse_single_recommendation(
        {'score': 0.0, 'agreement_score': 0.0, 'metadata': {}},
        {'score': 0.8, 'agreement_score': 0.8, 'metadata': {}})
    assert out['score'] == 0.8


def test_quality_ok_df_per_group_min_and_hard_gate():
    import pandas as pd
    from core.services.unified_data_manager import UnifiedDataManager
    udm = UnifiedDataManager.__new__(UnifiedDataManager)
    udm._DB_QUALITY_MIN_SCORE = 60.0
    import numpy as np
    rng = np.random.default_rng(1)
    close = 10 * np.exp(np.cumsum(rng.normal(0, 0.01, 60)))
    good = pd.DataFrame({'date': pd.date_range('2026-01-01', periods=60),
                         'open': close * 0.999, 'high': close * 1.005,
                         'low': close * 0.995, 'close': close,
                         'volume': rng.integers(1000, 9999, 60).astype(float),
                         'data_source': ['a'] * 60})
    bad = good.copy(); bad['data_source'] = 'b'; bad.loc[0, 'close'] = 0.0
    mixed = pd.concat([good, bad], ignore_index=True)
    assert udm._quality_ok_df(good, '600519') is True
    assert udm._quality_ok_df(mixed, '600519') is False  # 坏源零价不被好源稀释


def test_tet_non_kline_gate_and_cache_hard_gate():
    import pandas as pd
    from core.tet_data_pipeline import TETDataPipeline
    assert TETDataPipeline._non_kline_ok(pd.DataFrame({'symbol': [None], 'x': [None]})) is False
    assert TETDataPipeline._non_kline_ok(pd.DataFrame({'symbol': ['600519'], 'x': [1.0]})) is True
