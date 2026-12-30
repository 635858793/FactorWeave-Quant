"""iter18: bettafish 链断裂/假默认、缺失默认置信清零回归。"""
import asyncio
from types import SimpleNamespace

from core.agents.bettafish_agent import BettaFishAgent, BettaFishSignal


def _agent():
    return BettaFishAgent.__new__(BettaFishAgent)


def test_fusion_dict_mapping_buy():
    result = SimpleNamespace(
        final_signal=0.6, score=0.7, recommendations=["r"],
        risk_warning=None, confidence_source="src",
        agent_signals=[SimpleNamespace(agent_name="technical", score=0.8)],
    )
    sig = BettaFishAgent._fusion_to_signal_dict(
        "600519", {"status": "success", "fusion_result": result})
    assert sig["signal_type"] == "BUY"
    assert sig["strength"] == 0.6
    assert sig["confidence"] is None
    assert sig["confidence_calibrated"] is False
    assert sig["agents_consensus"] == {"technical": 0.8}


def test_fusion_failure_no_fabricated_signal():
    assert BettaFishAgent._fusion_to_signal_dict(
        "600519", {"status": "error", "message": "x"}) is None
    assert BettaFishAgent._fusion_to_signal_dict("600519", None) is None
    assert BettaFishAgent._fusion_to_signal_dict(
        "600519", {"status": "no_signals"}) is None


def test_default_risk_no_even_split():
    agent = _agent()
    d = agent._default_risk_assessment()
    assert d["market_risk_pct"] == 0.0
    assert d["breakdown_available"] is False
    assert d["data_available"] is False


def test_sentiment_no_data_none_not_half():
    agent = _agent()
    d = agent.get_sentiment_analysis()
    assert d["overall_sentiment"] is None
    assert d["data_available"] is False


def test_agent_performance_success_rate_not_always_one():
    agent = _agent()
    report = agent._generate_comprehensive_report(
        [{"stock_code": "A", "analysis_results": {"sentiment": {}}, "signal": None}],
        [{"stock_code": "B", "analysis_results": {}, "signal": None}],
        {},
    )
    perf = report["agent_performance"]["sentiment"]
    assert perf["analyzed"] == 2
    assert perf["success"] == 1
    assert perf["success_rate"] == 0.5


def test_bettafish_signal_confidence_none():
    sig = BettaFishSignal(stock_code="A", signal_type="HOLD", strength=0.1,
                          agents_consensus={}, reasoning={}, risk_level="LOW")
    assert sig.confidence is None
    assert sig.confidence_calibrated is False


def test_technical_confidence_empty_zero():
    from core.agents.technical_agent import TechnicalAnalysisAgent
    agent = TechnicalAnalysisAgent.__new__(TechnicalAnalysisAgent)
    assert agent._calculate_confidence([], []) == 0.0


def test_base_strategy_default_confidence_zero():
    from core.strategy.base_strategy import BaseStrategy
    assert BaseStrategy.calculate_confidence(object(), None, 0) == 0.0


def test_auto_repair_whitelist_blocks_irreversible():
    from core.ai.data_anomaly_detector import (
        DataAnomalyDetector, RepairAction, RepairSuggestion)
    detector = DataAnomalyDetector.__new__(DataAnomalyDetector)
    anomaly = SimpleNamespace(repair_suggestions=[
        RepairSuggestion("r1", RepairAction.REMOVE, 0.99, "删", risk_level="low"),
        RepairSuggestion("r2", RepairAction.REPLACE, 0.99, "替", risk_level="low"),
        RepairSuggestion("r3", RepairAction.INTERPOLATE, 0.85, "插", risk_level="low"),
    ])
    best = detector._select_best_repair_suggestion(anomaly)
    assert best.action == RepairAction.INTERPOLATE
    assert best.confidence_calibrated is False
    only_irreversible = SimpleNamespace(repair_suggestions=[
        RepairSuggestion("r1", RepairAction.REMOVE, 0.99, "删", risk_level="low")])
    assert detector._select_best_repair_suggestion(only_irreversible) is None


def test_datasource_base_config_not_fake_success():
    from core.data_source_extensions import IDataSourcePlugin
    assert IDataSourcePlugin.update_config(object(), {"a": 1}) is False
    ok, msg = IDataSourcePlugin.validate_config(
        SimpleNamespace(get_config_schema=lambda: {}), {"a": 1})
    assert ok is False and msg
    ok, _ = IDataSourcePlugin.validate_config(
        SimpleNamespace(get_config_schema=lambda: {"a": {}}), {"a": 1})
    assert ok is True
    ok, _ = IDataSourcePlugin.validate_config(
        SimpleNamespace(get_config_schema=lambda: {"a": {}}), {"b": 1})
    assert ok is False
