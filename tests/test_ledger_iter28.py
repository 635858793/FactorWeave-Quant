"""迭代28: 8组编造常数 + 质量门直读统一。"""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pandas as pd
import pytest


def test_market_detector_no_data_unknown():
    from core.ai.intelligent_selection.market_detector import (
        VolatilityAnalyzer, TrendStrengthAnalyzer, LiquidityStateAssessor,
        MarketRegimeClassifier)
    empty = pd.DataFrame({"close": [1.0, 2.0]})
    v = VolatilityAnalyzer({}).analyze(empty)
    assert v.level.value == "unknown" and v.historical_volatility is None
    assert v.status == "unverified"
    t = TrendStrengthAnalyzer({}).analyze(empty, {})
    assert t.level.value == "unknown" and t.strength is None and t.confidence is None
    liq = LiquidityStateAssessor({}).assess({})
    assert liq.level.value == "unknown" and liq.score is None
    r = MarketRegimeClassifier({}).classify(empty, v, t)
    assert r.regime.value == "unknown" and r.confidence is None and r.duration is None


def test_signal_confidence_none_and_simulated_status():
    from datetime import datetime
    from core.strategy_extensions import Signal, SignalType, TradeStatus
    s = Signal(symbol="600519", signal_type=SignalType.BUY, strength=0.5,
               timestamp=datetime.now(), price=10.0, score=0.5)
    assert s.confidence is None and s.confidence_calibrated is False
    assert TradeStatus.SIMULATED.value == "simulated"
    for f in ("strategies/adj_vwap_strategies.py",
              "plugins/strategies/adj_momentum_plugin.py"):
        src = open(f, encoding="utf-8").read()
        assert "TradeStatus.FILLED" not in src, f
        assert "confidence=0.8" not in src and "confidence=0.75" not in src, f
    src = open("strategies/adj_vwap_strategies.py", encoding="utf-8").read()
    assert "live_trading" not in src
    assert "df['turnover_rate'] = 1.0" not in src


def test_field_mapping_inferred_not_renamed():
    from core.data.field_mapping_engine import FieldMappingEngine
    from core.plugin_types import DataType
    eng = FieldMappingEngine()
    df = pd.DataFrame({"trade_volume_ratio": [0.1, 0.2], "close": [10.0, 11.0]})
    out = eng.map_fields(df, DataType.HISTORICAL_KLINE)
    assert "trade_volume_ratio" in out.columns  # 推断不改名成volume
    stats = eng.get_mapping_stats()
    assert "success_rate" not in stats and "mapping_coverage" in stats


def test_intelligent_config_no_baseline_no_auto():
    from core.importdata.intelligent_config_manager import IntelligentConfigManager
    mgr = IntelligentConfigManager.__new__(IntelligentConfigManager)
    mgr._performance_history = []
    mgr._performance_baselines = {}
    mgr._baseline_source = "insufficient_history"
    mgr._establish_performance_baselines()
    assert mgr._performance_baselines["success_rate"] is None
    from datetime import datetime, timedelta
    mgr._last_auto_optimization = datetime.now() - timedelta(hours=2)
    mgr._auto_optimization_interval = 3600
    assert mgr._should_auto_optimize(None, {"success_rate": 0.1}) is False
    assert mgr._calculate_config_failure_rate(
        type("C", (), {"data_source": "x", "asset_type": "y"})()) is None


def test_enhanced_realtime_health_unverified():
    from core.advanced_optimization.performance.enhanced_realtime_monitor import (
        AnomalyDetectionResult)
    r = AnomalyDetectionResult(is_anomaly=False)
    assert r.confidence is None and r.score == 0.0
    src = open("core/advanced_optimization/performance/enhanced_realtime_monitor.py",
               encoding="utf-8").read()
    assert "confidence = 0.9" not in src
    assert "'_last_overall_score', 1.0" not in src


def test_user_behavior_recommendation_no_confidence():
    from core.ai.user_behavior_learner import (
        UserBehaviorLearner, Recommendation, RecommendationType, UserProfile,
        UserSegment)
    rec = Recommendation(recommendation_id="1", user_id="u",
                         recommendation_type=RecommendationType.FEATURE,
                         title="t", description="d", priority=3)
    assert rec.confidence is None and rec.score is None
    learner = UserBehaviorLearner.__new__(UserBehaviorLearner)
    profile = UserProfile(user_id="u", segment=UserSegment.BEGINNER,
                          skill_level=0.0, activity_score=0.0, total_actions=0)
    # 缺success_rate/efficiency不假设满分:全缺时技能分为0
    assert learner._calculate_skill_level(profile, {}) == 0.0


def test_complete_db_no_test_cache():
    from db.complete_database_init import CompleteDatabaseInitializer
    assert not hasattr(CompleteDatabaseInitializer, "_insert_duckdb_initial_data")


def test_quality_gate_batch_filter(monkeypatch):
    from core.services.unified_data_manager import UnifiedDataManager
    udm = UnifiedDataManager.__new__(UnifiedDataManager)
    monkeypatch.setattr(udm, "_get_db_quality_score",
                        lambda sym, *a, **k: 90.0 if sym == "good" else 10.0)
    out = udm._filter_quality_dict(
        {"good": pd.DataFrame({"close": [1.0]}),
         "bad": pd.DataFrame({"close": [1.0]}),
         "empty": pd.DataFrame()}, "1d", None)
    assert not out["good"].empty
    assert out["bad"].empty and out["empty"].empty
    monkeypatch.setattr(udm, "_assess_kline_quality", lambda df: 10.0)
    assert udm._quality_ok_df(pd.DataFrame({"close": [1.0]}), "x") is False
