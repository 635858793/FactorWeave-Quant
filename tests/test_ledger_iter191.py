"""迭代191行为回归:缓存串号/合规查询/预测冒充/空覆盖/回执假成功/质量满分/健康假报。"""
import math
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest


def test_empty_order_analysis_coverage_zero():
    from core.trading.order_analyzer import OrderAnalyzer
    an = object.__new__(OrderAnalyzer)
    for fn in ("_empty_execution_analysis", "_empty_slippage_analysis",
               "_empty_volume_analysis", "_empty_efficiency_analysis"):
        d = getattr(an, fn)("day").to_dict()
        assert d["coverage"] == 0.0, fn


def test_node_receipt_identity_conflict_rejected():
    from distributed_node.node_server import _receipt_ok, _conflict_matches
    assert _receipt_ok({"node_id": "OTHER",
                        "node": {"node_id": "me", "status": "active"}}, "me") is False
    assert _receipt_ok({"node": {"node_id": "me", "status": "active"}}, "me") is True
    cfg = {"node_id": "me", "host": "127.0.0.1", "port": 9000, "capabilities": []}
    bad = {"node_id": "me", "host": "127.0.0.1", "port": 9000, "capabilities": [],
           "status": "active", "success": False, "error": "boom", "degraded": True}
    assert _conflict_matches(bad, cfg) is False


def test_kline_repository_failure_receipt_not_truthy():
    from core.data.repository import KlineRepository
    repo = object.__new__(KlineRepository)

    class DM:
        def add_kline(self, *a, **k):
            return {"success": "false", "error": "db down"}

        def update_kline(self, *a, **k):
            return {"success": "false"}

        def delete_kline(self, *a, **k):
            return "false"

    repo.data_manager = DM()
    import logging
    repo.logger = logging.getLogger("t191")
    import pandas as pd
    df = pd.DataFrame({"close": [10.0]})
    assert repo.add_kline("600000", "daily", df) is False
    assert repo.update_kline("600000", "daily", df) is False
    assert repo.delete_kline("600000", "daily") is False


def test_standard_plugin_bad_list_not_full_quality():
    from plugins.templates.standard_data_source_plugin import StandardDataSourcePlugin
    from types import SimpleNamespace
    p = SimpleNamespace()
    p._validate_list_quality = lambda data: StandardDataSourcePlugin._validate_list_quality(p, data)
    assert p._validate_list_quality([{"close": float("nan")}]) < 0.8
    assert p._validate_list_quality([{"close": None}]) < 0.8
    assert p._validate_list_quality([{"code": "WRONG", "close": -5}]) < 0.8
    assert p._validate_list_quality([{"garbage": 2}]) < 0.8


def test_compliance_query_bad_json_beyond_limit(tmp_path):
    from core.risk.compliance_audit_logger import ComplianceAuditLogger
    db = str(tmp_path / "audit.db")
    log = ComplianceAuditLogger(db_path=db)
    now = datetime.now(timezone.utc)
    conn = sqlite3.connect(db)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(audit_records)")]
    assert "event_id" in cols and "context" in cols
    base = {c: None for c in cols}
    rows = []
    for eid, ts, ctx in (("new", now, "{}"),
                         ("old", now - timedelta(days=30), "{corrupt")):
        r = dict(base, event_id=eid, event_type="query", timestamp=ts.isoformat(), context=ctx,
                 symbols="[]", request_details="{}")
        rows.append(tuple(r[c] for c in cols))
    conn.executemany(
        f"INSERT INTO audit_records ({','.join(cols)}) VALUES ({','.join('?'*len(cols))})",
        rows)
    conn.commit(); conn.close()
    recs = log.query_records(limit=1)
    assert [r["event_id"] for r in recs] == ["new"]
    assert not getattr(log, "last_query_degraded", False)


def test_risk_prediction_missing_value_not_current():
    from unittest.mock import MagicMock
    from core.risk_monitoring.enhanced_risk_monitor import (
        EnhancedRiskMonitor, RiskMetric, RiskLevel, RiskCategory)
    mon = object.__new__(EnhancedRiskMonitor)
    mon.ai_service = MagicMock()
    mon.ai_service.predict.return_value = {"success": True}
    mon._get_metric_history = lambda name: []
    mon._get_market_conditions = lambda: {}
    mon.last_monitor_error = None
    mon._prediction_cache = {}
    m = RiskMetric(name="volatility", value=0.42, threshold=0.3,
                   level=RiskLevel.HIGH, category=RiskCategory.MARKET_RISK,
                   confidence=0.9, trend="up")
    preds = mon._predict_risk_trends([m])
    assert preds == {}
    assert m.prediction is None
    assert mon.last_monitor_error


def test_strategy_cache_key_includes_class_identity():
    from core.strategy.strategy_engine import StrategyEngine

    class StratA:
        parameters = {}

    class StratB:
        parameters = {}

    eng = object.__new__(StrategyEngine)
    eng._registry_cache_identity = lambda: "reg1"
    ka = eng._generate_cache_key("same_name", StratA(), "hash1")
    kb = eng._generate_cache_key("same_name", StratB(), "hash1")
    assert ka != kb
    assert "StratA" in ka and "StratB" in kb
