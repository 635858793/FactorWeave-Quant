"""iter23: fusion 权重/代理剔除、worker 终态、对话框编造指标回归。"""
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_weighted_fusion_confidence_monotonic():
    from core.agents.fusion_engine import AgentSignal, SignalFusionEngine
    from datetime import datetime
    eng = SignalFusionEngine.__new__(SignalFusionEngine)
    weights = {"technical": 0.30, "news": 0.20}
    def sig(name, val, conf):
        return AgentSignal(agent_name=name, signal_type=name, signal_value=val,
                           score=conf, timestamp=datetime.now())
    low, _ = eng._apply_weighted_fusion([sig("technical", 1.0, 0.0), sig("news", -1.0, 0.0)], weights)
    high_news, _ = eng._apply_weighted_fusion([sig("technical", 1.0, 0.0), sig("news", -1.0, 1.0)], weights)
    assert high_news < low  # news 评分提高,方向贡献必须提高


def test_news_price_proxy_excluded_from_fusion():
    from core.agents.fusion_engine import SignalFusionEngine
    eng = SignalFusionEngine.__new__(SignalFusionEngine)
    signals = eng._extract_agent_signals({
        "news_analysis": {"status": "success", "has_real_data": False,
                          "analysis_result": {"sentiment_score": 0.9, "confidence": 0.0,
                                              "news_count": 1, "impact_analysis": []}},
    })
    assert [s for s in signals if s.agent_name == "news"] == []


def test_risk_score_not_masked_by_default_zero():
    from core.agents.risk_agent import RiskAssessmentResult, RiskLevel
    from datetime import datetime
    r = RiskAssessmentResult(stock_code="600519", assessment_time=datetime.now(),
                             overall_risk_level=RiskLevel.LOW, risk_score=10.0,
                             risk_metrics=[], risk_alerts=[], risk_decomposition={},
                             var_estimate=None, recommendations=[], confidence=0.7)
    assert r.score is None  # 不再默认 0 遮蔽 confidence


def test_no_hardcoded_chart_or_accuracy():
    # 行为化: 真实例化对话框(offscreen),可见文本不得含编造指标
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtWidgets import QApplication, QLabel
    app = QApplication.instance() or QApplication([])
    from gui.dialogs.version_manager_dialog import VersionManagerDialog
    dlg = VersionManagerDialog()
    texts = [w.text() for w in dlg.findChildren(QLabel)]
    assert not any("整体准确率" in t or "2023-12-01" in t for t in texts)
    dlg.close()
    # 源码守卫保留作不存在性证明
    perf = (ROOT / "gui/dialogs/performance_evaluation_dialog.py").read_text()
    assert "85.2%" not in perf and "678" not in perf


def test_worker_finished_in_finally():
    # 行为化: monitor抛错时finished终态必达、error必达、data不达
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from gui.widgets.performance.workers.async_workers import AsyncDataWorker
    class Boom:
        class system_monitor:
            @staticmethod
            def collect_metrics():
                raise RuntimeError("boom")
    worker = AsyncDataWorker(None, None, Boom(), "system")
    events = []
    worker.signals.finished.connect(lambda: events.append("finished"))
    worker.signals.error_occurred.connect(lambda e: events.append(f"error:{e}"))
    worker.signals.data_ready.connect(lambda d: events.append("data"))
    worker.run()
    assert events == ["error:boom", "finished"]
