"""迭代20: agents置信簇归一/幻影信号/除零/透传回归。"""
import asyncio
from core.agents.fusion_engine import SignalFusionEngine
from core.agents.news_agent import NewsAnalysisAgent, NewsItem, NewsType, NewsImpact
from core.agents.sentiment_agent import SentimentAnalysisAgent
from datetime import datetime

def test_fusion_none_confidence_and_phantom_skip():
    e = SignalFusionEngine()
    sigs = e._extract_agent_signals({
        "news": {"status": "error", "sentiment_score": 0.9, "confidence": 0.9},
        "technical": {"status": "success", "analysis_result": {
            "signal_value": 0.5, "confidence": None, "score": 0.6,
            "confidence_source": "rule_prior_unvalidated"}},
        "risk": {"status": "success", "assessment_result": {
            "risk_level": "LOW", "confidence": None, "score": 0.0}},
    })
    names = [s.agent_name for s in sigs]
    assert "news" not in names  # 幻影中性信号不建
    tech = [s for s in sigs if s.agent_name == "technical"][0]
    assert tech.confidence == 0.6 and tech.score == 0.6
    assert tech.confidence_source == "rule_prior_unvalidated"
    risk = [s for s in sigs if s.agent_name == "risk"][0]
    assert risk.confidence == 0.0 and risk.metadata["risk_score"] is None

def test_news_zero_weight_no_crash():
    a = NewsAnalysisAgent.__new__(NewsAnalysisAgent)
    item = NewsItem(title="t", content="c", source="price_proxy",
                    publish_time=datetime.now(), news_type=NewsType.MARKET_NEWS,
                    impact_level=NewsImpact.NEUTRAL, confidence=0.0)
    out = asyncio.run(a._analyze_news_content([item], "600519"))
    assert out["status"] == "success"
    assert out["analysis_result"].sentiment_score == 0.0
    assert out["raw_news"][0]["source_type"] == "price_proxy"
    out2 = asyncio.run(a._analyze_news_content([], "600519"))
    assert out2["analysis_result"].confidence == 0.0

def test_sentiment_missing_not_half():
    a = SentimentAnalysisAgent.__new__(SentimentAnalysisAgent)
    assert a._calculate_data_consistency({}) == 0.0
    c = a._calculate_confidence({"raw_data": {}}, {})
    assert c < 0.2  # 缺失不补0.5后仅剩固定先验项
    rec = a._generate_sentiment_recommendation(0.9, 0.4)
    assert rec["action"] == "POSITIVE" and rec["strength"] != "STRONG"

def test_zero_sample_not_full_marks():
    from core.services.intelligent_data_router import DataSourceMetrics as M1
    from core.data_source_router import DataSourceMetrics as M2
    m1, m2 = M1(plugin_id="x"), M2()
    assert m1.success_rate == 0.0 and m1.data_quality_score == 0.0 and m1.is_healthy is False
    assert m2.success_rate == 0.0 and m2.health_score == 0.0 and m2.failure_rate == 1.0
    from plugins.plugin_interface import IDataSourcePlugin
    assert IDataSourcePlugin.test_connection(object()) is False
