"""迭代47: 假绿灯/空表健康/规则库故障假干净回归。"""
import pathlib
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_system_monitor_no_fake_green():
    import gui.widgets.performance.tabs.system_monitor_tab as mod
    tab = mod.ModernSystemMonitorTab.__new__(mod.ModernSystemMonitorTab)
    cards = {}
    for name in ("风险监控状态", "风险预警数量", "风险等级",
                 "AI预测状态", "异常检测数", "风险分析延迟"):
        cards[name] = MagicMock()
    tab.cards = cards
    with patch.object(mod, "ENHANCED_RISK_AVAILABLE", True):
        tab._update_risk_monitoring_stats(
            {"risk_status": {"monitoring_status": "active",
                             "risk_distribution": {}},
             "risk_alerts": []})
    # 空分布未评估、AI 无来源 --、延迟无数据 --
    assert cards["风险等级"].update_value.call_args[0][0] == "未评估"
    assert cards["AI预测状态"].update_value.call_args[0][0] == "--"
    assert cards["风险分析延迟"].update_value.call_args[0][0] == "--"


def test_risk_status_empty_unassessed(tmp_path):
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    mon = EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    mon.db_path = tmp_path / "risk.db"
    mon.is_monitoring = False
    mon.adaptive_thresholds = {}
    mon.last_monitor_error = "采集失败"
    mon.last_unknown_count = 3
    # 建空表
    from core.database.unified_sqlite_access import UnifiedSQLiteAccess
    db = UnifiedSQLiteAccess.get_instance(str(mon.db_path))
    with db.get_connection() as conn:
        conn.execute("CREATE TABLE risk_metrics (name TEXT, value REAL,"
                     " level TEXT, category TEXT, timestamp TEXT)")
        conn.execute("CREATE TABLE risk_alerts (resolved BOOLEAN, timestamp TEXT)")
        conn.commit()
    st = mon.get_current_risk_status()
    assert st["assessed"] is False
    assert st["last_update"] is None
    assert st["last_monitor_error"] == "采集失败"
    assert st["last_unknown_count"] == 3


def test_analyze_empty_marks_error_and_success_clears():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    mon = EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    mon.last_monitor_error = None
    assert mon._analyze_risk_metrics({}) == []
    assert mon.last_monitor_error  # 空采集未评估
    mon._get_adaptive_threshold = lambda n, v: 1.0
    mon._calculate_risk_level = lambda v, t: MagicMock()
    mon._calculate_trend = lambda n, v: "stable"
    mon._calculate_confidence = lambda n, v: 0.5
    out = mon._analyze_risk_metrics({"system_risk": {"cpu_usage": 0.1}})
    assert len(out) == 1
    assert mon.last_monitor_error is None


def test_risk_rules_db_failure_not_clean(tmp_path):
    from core.risk_rule_manager import RiskRuleManager
    mgr = RiskRuleManager.__new__(RiskRuleManager)
    mgr.db_path = tmp_path / "x.db"
    mgr._last_check_time = {}
    mgr.last_unknown_count = 99
    with patch.object(RiskRuleManager, "get_all_rules",
                      side_effect=RuntimeError("db down")):
        assert mgr.check_rules({"a": 1.0}) == []
    assert mgr.last_check_error and "db down" in mgr.last_check_error
    assert mgr.last_unknown_count == 0  # 每轮清零


def test_minute_coverage_density_gate():
    from core.services.enhanced_duckdb_data_downloader import (
        EnhancedDuckDBDataDownloader as D)
    end = datetime(2026, 12, 30)
    start = end - timedelta(days=30)
    sparse = (end, start, 2)  # 首尾各1行中间全洞
    assert not D._coverage_sufficient(sparse, start, end, "5m")
    dense = (end, start, 30 * 48)  # 足量
    assert D._coverage_sufficient(dense, start, end, "5m")
    assert not D._coverage_sufficient(dense, start, end, "unknown_period")
