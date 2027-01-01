"""iter182 行为回归：鸭子事件熔断/节点心跳/回执假成功/身份抹除长尾。"""
import sys
import threading
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_emergency_handler_duck_alert_still_halts():
    from core.risk.risk_event_subscribers import RiskEventSubscriber

    calls = []

    class Exec:
        service_container = None

        def halt_trading(self, reason=None, duration_minutes=None, account_id=None):
            calls.append(("halt", account_id))
            return True

        def is_halted(self, account_id=None):
            return True

        def emergency_liquidate(self, reason=None, account_id=None):
            calls.append(("liq", account_id))
            return {"success": True, "submitted": 0}

    class Audit:
        def _on_risk_emergency_liquidation(self, event, success=None, detail=None):
            calls.append(("audit", success))

    sub = RiskEventSubscriber.__new__(RiskEventSubscriber)
    sub._disposed = False
    sub._generation = 0
    sub._init_lock = threading.RLock()
    sub._audit_logger = Audit()
    sub._resolve_executor = lambda: Exec()
    event = type("E", (), {"alert": "boom-string", "account_id": None})()
    sub._handle_risk_emergency_liquidation(event)
    assert ("halt", None) in calls
    assert not any(c[0] == "liq" for c in calls)
    assert ("audit", False) in calls


def test_node_health_active_needs_heartbeat_model():
    from distributed_node.api.models import NodeHealth
    import pytest

    with pytest.raises(Exception):
        NodeHealth(node_id="n1", node_name="n", status="active", last_heartbeat=None)
    with pytest.raises(Exception):  # iter192: active须指标齐全,仅心跳不够
        NodeHealth(node_id="n1", node_name="n", status="active",
                   last_heartbeat=datetime.now())
    ok = NodeHealth(node_id="n1", node_name="n", status="active",
                    cpu_percent=1.0, memory_percent=2.0, active_tasks=0,
                    completed_tasks=0, failed_tasks=0, uptime_seconds=1.0,
                    last_heartbeat=datetime.now())
    assert ok.status == "active"


def test_alert_receipt_zero_delivery_is_false():
    from core.services.alert_event_handler import AlertEventHandler

    h = AlertEventHandler.__new__(AlertEventHandler)

    async def fake(alert):
        return {"email": False, "webhook": False}

    h._send_external_alert = fake
    assert h._send_external_alert_async(object()) is False

    async def fake2(alert):
        return {"email": True, "webhook": False}

    h._send_external_alert = fake2
    assert h._send_external_alert_async(object()) is True
    assert h._coerce_timestamp("not-a-date") is None
    assert h._coerce_timestamp(True) is None
    assert h._coerce_timestamp(float("inf")) is None


def test_task_scheduler_receipts_not_fake_complete():
    from core.services.task_scheduler import ScheduledTask, TaskScheduler, TaskType

    s = TaskScheduler.__new__(TaskScheduler)
    s.task_executors = {}
    for bad in [(x for x in [1]), {"ok": False}, "0"]:
        s.task_executors["f"] = (lambda b=bad: b)
        task = ScheduledTask(task_id="t", name="t", task_type=TaskType.CUSTOM
                             if hasattr(TaskType, "CUSTOM") else list(TaskType)[0],
                             task_function="f", task_data={})
        ok, _, _ = s._run_task_function(task)
        assert ok is False


def test_metrics_base_unknown_key_rejected():
    from dataclasses import dataclass
    from core.services.metrics_base import MetricsBase
    import pytest

    @dataclass
    class M(MetricsBase):
        counter: int = 0

    m = M()
    with pytest.raises(KeyError):
        m.update(counetr=5)
    assert m.counter == 0
    assert m.get("to_dict") is None


def test_order_cache_delete_ambiguity_and_identity_wipe():
    from core.trading.order_cache import OrderCache
    from core.trading.order_models import Order

    def mk(asset):
        o = Order(order_id="O1", stock_code="600000.SH", account_id="a1",
                  order_status="filled", filled_quantity=100,
                  strategy_id="s1", user_id="u1", asset_type=asset,
                  order_type="buy", order_category="limit",
                  order_price=10.0, order_quantity=100,
                  create_time=datetime.now(), update_time=datetime.now(),
                  metadata={"exchange_order_id": "EX1"})
        o.exchange_order_id = "EX1"
        return o

    cache = OrderCache()
    assert cache.set(mk("stock_a")) is True
    assert cache.set(mk("futures")) is True
    assert cache.delete("O1") is False
    assert cache.get("O1", asset_type="stock_a") is not None
    wipe = mk("stock_a")
    wipe.exchange_order_id = None
    wipe.strategy_id = None
    wipe.user_id = None
    assert cache.set(wipe) is False


def test_position_risk_empty_code_degrades():
    import pandas as pd
    from core.trading.position_risk_monitor import PositionRiskMonitor

    mon = PositionRiskMonitor()
    data = pd.DataFrame({
        "symbol": ["000001.SZ"] * 30,
        "open": [10.0] * 30, "high": [10.5] * 30,
        "low": [9.5] * 30, "close": [10.0] * 30,
    })
    price = mon.get_dynamic_stop_price("", 10.0, position=100, data=data)
    assert price is not None and price < 10.0
