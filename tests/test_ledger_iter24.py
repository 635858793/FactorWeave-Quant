"""iter24: AgentSignal契约反转/risk覆盖率/假健康假成功/GUI编造回归。"""
import asyncio
from dataclasses import asdict
from datetime import datetime


def test_agent_signal_score_field_confidence_none():
    from core.agents.fusion_engine import AgentSignal
    s = AgentSignal(agent_name="risk", signal_type="risk", signal_value=-0.5,
                    score=None, timestamp=datetime.now())
    assert s.confidence is None and s.score is None
    d = asdict(s)
    assert d["score"] is None and "confidence" not in d


def test_unmeasured_risk_not_zero_weight():
    from core.agents.fusion_engine import AgentSignal, SignalFusionEngine
    eng = SignalFusionEngine.__new__(SignalFusionEngine)
    weights = {"technical": 0.30, "risk": 0.25}
    def sig(name, val, score):
        return AgentSignal(agent_name=name, signal_type=name, signal_value=val,
                           score=score, timestamp=datetime.now())
    # risk未实测(None)话语权须大于score=0实测低分
    none_risk, mean_none = eng._apply_weighted_fusion(
        [sig("technical", 1.0, 0.6), sig("risk", -1.0, None)], weights)
    zero_risk, _ = eng._apply_weighted_fusion(
        [sig("technical", 1.0, 0.6), sig("risk", -1.0, 0.0)], weights)
    assert none_risk < zero_risk
    assert mean_none == 0.6  # 未实测不进均值


def test_score_of_clamp_and_nan_none():
    from core.agents.fusion_engine import SignalFusionEngine
    assert SignalFusionEngine._score_of({"score": 1.7}) == 1.0
    assert SignalFusionEngine._score_of({"score": float("nan")}) is None
    assert SignalFusionEngine._score_of({}) is None
    assert SignalFusionEngine._score_of({"confidence": None}) is None


def test_confidence_based_all_unmeasured_no_crash():
    from core.agents.fusion_engine import AgentSignal, SignalFusionEngine
    eng = SignalFusionEngine()
    sigs = [AgentSignal(agent_name=n, signal_type=n, signal_value=v,
                        score=None, timestamp=datetime.now())
            for n, v in (("technical", 0.8), ("risk", -0.8))]
    r = asyncio.run(eng._confidence_based_fusion("600519", sigs))
    assert r.score is None and r.confidence is None
    assert abs(r.final_signal) < 1e-9  # 等权中性


def test_risk_coverage_score_real():
    from core.agents.risk_agent import RiskAssessmentAgent, RiskMetric, RiskLevel
    agent = RiskAssessmentAgent.__new__(RiskAssessmentAgent)
    def metric(v):
        return RiskMetric(name="m", value=v, risk_level=RiskLevel.LOW,
                          description="", threshold=1.0, current_vs_threshold=0.0)
    assert agent._calculate_confidence([]) is None
    assert agent._calculate_confidence([metric(0.1), metric(float("nan"))]) == 0.5
    assert metric(0.1).confidence is None


def test_ctp_login_waits_init_callback():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    for rel in ("core/trading/interfaces/ctp_trading_interface.py",
                "core/trading/interfaces/ctp_market_interface.py"):
        src = (root / rel).read_text()
        assert "_login_timeout" in src and "初始化回调超时" in src
        # _logged_in=True 只出现在回调确认后
        assert src.index("while not self._init_complete") < src.index("self._logged_in = True")
    # 行为: 初始化回调不来 -> login False且不置已登录
    from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
    import core.trading.interfaces.ctp_trading_interface as ctp_mod
    obj = CTPTradingInterface.__new__(CTPTradingInterface)
    obj._app = object(); obj._init_complete = False; obj._login_timeout = 0.05
    obj._connected = obj._logged_in = obj._authenticated = False
    obj._start_app = lambda: None
    orig = ctp_mod.CTP_AVAILABLE
    ctp_mod.CTP_AVAILABLE = True
    try:
        assert obj.login() is False
    finally:
        ctp_mod.CTP_AVAILABLE = orig
    assert obj._logged_in is False and obj._authenticated is False


def test_uni_plugin_health_dict_not_assumed():
    from core.services.uni_plugin_data_manager import UniPluginDataManager
    mgr = UniPluginDataManager.__new__(UniPluginDataManager)
    class P:
        def __init__(self, r): self._r = r
        def health_check(self): return self._r
    assert mgr._check_plugin_connection(P({"is_healthy": False}), "x") is False
    assert mgr._check_plugin_connection(P({"status": "unhealthy"}), "x") is False
    assert mgr._check_plugin_connection(P({"is_healthy": True}), "x") is True
    assert mgr._check_plugin_connection(P({}), "x") is False


def test_import_callback_reads_terminal_status():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    src = (root / "gui/widgets/enhanced_data_import_widget.py").read_text()
    seg = src[src.index("def on_task_completed"):src.index("def on_task_failed")]
    assert "failed_records" in seg and "任务部分完成" in seg and "任务失败" in seg
    # 行为: FAILED终态回调不报完成
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from gui.widgets.enhanced_data_import_widget import EnhancedDataImportWidget
    from PyQt5.QtWidgets import QWidget
    w = EnhancedDataImportWidget.__new__(EnhancedDataImportWidget)
    QWidget.__init__(w)
    w._import_running_task_id = "t1"
    w._set_start_buttons_enabled = lambda v: None
    w.refresh_single_task = lambda tid: None
    msgs = []
    w.log_message = msgs.append
    class R: success = False; status = "failed"; failed_records = 3; processed_records = 0
    w.on_task_completed("t1", R())
    assert msgs and "任务失败" in msgs[0] and "任务完成" not in msgs[0]


def test_gui_fabrication_removed():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    smart = (root / "gui/widgets/enhanced_ui/smart_recommendation_panel.py").read_text()
    assert "accuracy_rate = satisfaction_rate" not in smart
    sector = (root / "gui/widgets/analysis_tabs/sector_flow_tab_pro.py").read_text()
    assert "money_type = '机构资金'" not in sector and "0.7 + abs(main_ratio)" not in sector
    pe = (root / "gui/widgets/parameter_editor.py").read_text()
    assert "else 0.5" not in pe and "else 1.5" not in pe
    oa = (root / "core/trading/order_analyzer.py").read_text()
    assert "start_time=start_time" not in oa
    ic = (root / "core/importdata/intelligent_config_manager.py").read_text()
    assert "confidence_score=0." not in ic
    # 行为: 成交概率无样本如实None,仓储抛错不伪装LOW
    from core.trading.order_analyzer import OrderAnalyzer
    an = OrderAnalyzer.__new__(OrderAnalyzer)
    class Repo:
        def query_orders(self, q): return []
    an.repository = Repo()
    r = an.predict_order_fill_probability({"stock_code": "600000"})
    assert r["probability"] is None and r["sample_size"] == 0
    class BadRepo:
        def query_orders(self, q): raise RuntimeError("db down")
    an.repository = BadRepo()
    r2 = an.predict_order_fill_probability({"stock_code": "600000"})
    assert r2["confidence"] is None and "db down" in r2["error"]


def test_pattern_score_none_safe():
    import importlib.util, pathlib
    # 直接验helper语义(避免Qt导入): 从源码抽取执行
    root = pathlib.Path(__file__).resolve().parents[1]
    src = (root / "gui/widgets/analysis_tabs/pattern_tab_pro.py").read_text()
    seg = src[src.index("def _pattern_score"):src.index("class AnalysisThread")]
    ns = {}
    exec(seg, ns)
    f = ns["_pattern_score"]
    assert f({"confidence": None, "score": 0.8}) == 0.8
    assert f({"confidence": None}) == 0.0
    assert f({}) == 0.0


def test_sector_thread_guard_and_error_first():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    src = (root / "gui/widgets/analysis_tabs/sector_flow_tab_pro.py").read_text()
    assert src.count("请勿重复启动") == 5
    for fn, label in (("_on_rotation_analysis_completed", "板块轮动分析完成"),
                      ("_on_smart_money_analysis_completed", "聪明资金分析完成"),
                      ("_on_comprehensive_analysis_completed", "综合分析完成"),
                      ("_on_prediction_analysis_completed", "流向预测完成")):
        seg = src[src.index(f"def {fn}"):]
        seg = seg[:seg.index("\n    def ", 10)]
        assert seg.index("results.get('error')") < seg.index(f'setText("{label}")'), fn
    # 行为: error结果回调状态栏报失败不报完成
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    import gui.widgets.analysis_tabs.sector_flow_tab_pro as sector_mod
    from PyQt5.QtWidgets import QWidget as _QW
    tab = sector_mod.SectorFlowTabPro.__new__(sector_mod.SectorFlowTabPro)
    _QW.__init__(tab)
    class FakeLabel:
        def __init__(self): self.text = ""
        def setText(self, t): self.text = t
        def setVisible(self, v): pass
    tab.status_label = FakeLabel(); tab.progress_bar = FakeLabel()
    orig = sector_mod.QMessageBox
    sector_mod.QMessageBox = type("MB", (), {"warning": staticmethod(lambda *a, **k: None),
                                              "information": staticmethod(lambda *a, **k: None)})
    try:
        tab._on_rotation_analysis_completed({"error": "boom"})
    finally:
        sector_mod.QMessageBox = orig
    assert tab.status_label.text == "分析失败"


def test_realtime_standardize_validate_real_chain():
    from core.data_standardization_engine import DataStandardizationEngine
    from core.data_validator import ProfessionalDataValidator
    eng = DataStandardizationEngine.__new__(DataStandardizationEngine)
    out = eng.standardize_realtime_data(
        {"code": "600000.SH", "last_price": "10.5", "volume": "1000"},
        data_type="tick", plugin_id="p1")
    assert out["symbol"] == "600000.SH" and out["price"] == 10.5  # canonical全键不剥市场
    assert out["source_plugin"] == "p1"
    v = ProfessionalDataValidator.__new__(ProfessionalDataValidator)
    assert v.validate_realtime_data(out) is True
    assert v.validate_realtime_data({"price": 1.0}) is False  # 无symbol
    assert v.validate_realtime_data({"symbol": "600000", "price": -1}) is False
    assert v.validate_realtime_data({"symbol": "600000", "price": float("nan")}) is False
    assert eng.standardize_realtime_data(None) == {}


def test_intraday_empty_shape_contract():
    import pandas as pd
    from plugins.data_sources.stock.tencent_plugin import TencentIntradayProvider
    df = TencentIntradayProvider.fetch_intraday("XXXXXX")  # 未知市场不联网
    assert list(df.columns) == ['price', 'vol', 'amount']
    assert isinstance(df.index, pd.DatetimeIndex) and len(df) == 0


def test_completeness_missing_column_not_full():
    import pandas as pd
    from core.gui.rendering.data_adapter import DataAdapter, DataSchema, DataFormat
    adapter = DataAdapter.__new__(DataAdapter)
    schema = DataSchema(name='t', format=DataFormat.OHLCV, required_columns=['open', 'close', 'volume'])
    df = pd.DataFrame({'open': [1.0, 2.0], 'close': [1.0, 2.0]})
    assert abs(adapter._calculate_completeness(df, schema) - 2 / 3) < 1e-9
    full = pd.DataFrame({'open': [1.0], 'close': [1.0], 'volume': [10.0]})
    assert adapter._calculate_completeness(full, schema) == 1.0
