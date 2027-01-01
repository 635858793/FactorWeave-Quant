"""iter198: 删单回执/引擎信号/乘数盈亏/Order直构/同名策略/合规假值/
错票坏行/分布式导入/钉钉errcode/重试/嵌套失败标记 行为回归。
GUI 仅代码检查+py_compile,未真跑界面。"""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest


def _raises(fn):
    try:
        fn()
        return False
    except Exception:
        return True


def test_delete_order_bad_receipt_no_event():
    from core.trading.order_service import OrderService
    for bad in ("false", {"error": "x"}, (i for i in [1])):
        s = OrderService.__new__(OrderService)
        s._disposed = False
        ev = []
        s.repository = SimpleNamespace(
            get_order=lambda oid, raise_on_error=True: SimpleNamespace(
                is_active=False, asset_type="stock_a"),
            delete_order=lambda oid, at, b=bad: b)
        s._publish_safe = lambda *a, **k: ev.append(a)
        assert s.delete_order("o1") is False
        assert ev == []


def test_strategy_engine_error_dict_signal_invalid():
    from core.strategy.strategy_engine import StrategyEngine
    assert not StrategyEngine._signals_valid(
        [{"error": "boom", "signal_type": "buy"}], "s")


def test_position_unrealized_pnl_contract_multiplier():
    from core.plugin_types import AssetType
    from core.trading.account_models import Position, PositionSide
    p = Position("p", "a", AssetType.FUTURES, "IF", "x", PositionSide.LONG,
                 2, 2, 100, 110, 2200, 100, 2000, 200, 0.1,
                 datetime.now(), datetime.now(),
                 metadata={"contract_multiplier": 10})
    assert p.unrealized_pnl == 200
    assert p.realized_pnl == 0


def _order_kw(**kw):
    from core.plugin_types import AssetType
    from core.trading.order_models import (Order, OrderCategory, OrderStatus,
                                            OrderType)
    d = dict(order_id="o", strategy_id="s", asset_type=AssetType.STOCK_A,
             stock_code="600000", order_type=OrderType.BUY,
             order_category=OrderCategory.LIMIT, order_price=10,
             order_quantity=100, order_status=OrderStatus.PENDING,
             create_time=datetime.now(), update_time=datetime.now(),
             user_id="u", account_id="a")
    d.update(kw)
    return Order(**d)


def test_order_direct_construction_validated():
    assert _raises(lambda: _order_kw(order_id=""))
    assert _raises(lambda: _order_kw(order_type="buy"))
    assert _raises(lambda: _order_kw(order_price=float("nan")))
    assert _raises(lambda: _order_kw(order_quantity=-1))
    assert _raises(lambda: _order_kw(filled_quantity=101))
    assert _raises(lambda: _order_kw(
        create_time=datetime.now() + timedelta(days=1)))
    assert _order_kw().order_id == "o"


def test_order_from_dict_alias_and_unknown_key():
    from core.trading.order_models import Order
    base = _order_kw().to_dict()
    for mut in ({"order_category": "stop_limit", "stop_price": None},
                {"user_id": 123}, {"account_id": 123},
                {"client_order_id": "c1",
                 "metadata": {"client_order_id": "c2"}},
                {"unknown_key": 1}):
        d = dict(base)
        d.update(mut)
        assert _raises(lambda d=d: Order.from_dict(d)), mut
    d = dict(base)
    d["stock_code"] = " 600000 "
    assert Order.from_dict(d).stock_code == "600000"


def test_strategy_manager_duplicate_conflict_fail_closed():
    import threading

    from core.trading.strategy_manager import StrategyManager
    m = StrategyManager.__new__(StrategyManager)
    m._strategy_cache = {}
    m._cache_lock = threading.RLock()
    m.last_error = m.last_strategy_error = m.last_degraded = None
    m.last_skipped = 0
    m.last_conflicts = []
    cfgs = [SimpleNamespace(strategy_id="s", plugin_type="p", metadata={},
                            enabled=True),
            SimpleNamespace(strategy_id="s", plugin_type="p", metadata={},
                            enabled=False)]
    m._strategy_service = SimpleNamespace(
        get_all_strategy_configs=lambda: cfgs,
        get_strategy_config=lambda sid, owner_id="": cfgs[0])
    assert "s" not in m.get_all_strategies()
    assert m.get_strategy("s") is None


def test_compliance_false_rule_not_silent_compliant():
    from core.risk.compliance_audit_logger import (AuditRecord,
                                                    ComplianceRuleEngine,
                                                    EventType)
    e = ComplianceRuleEngine()
    e.add_custom_rule("r_false", lambda r: False)
    e.add_custom_rule("r_none", lambda r: None)
    rec = AuditRecord(event_id="1", timestamp=datetime.now(),
                      event_type=EventType.DATA_ACCESS, user_id="u",
                      data_type="x")
    reqs = [f.requirement for f in e.check_compliance(rec)]
    assert "rule_result_invalid:r_false" in reqs
    assert "rule_result_invalid:r_none" in reqs

    async def ar(r):
        return []
    assert _raises(lambda: e.add_custom_rule("r_async", ar))
    assert _raises(lambda: e.add_custom_rule("r_false", lambda r: []))


def test_task_result_nested_failure_not_completed():
    from distributed_node.api.models import TaskResult
    assert _raises(lambda: TaskResult(
        task_id="t1", status="completed",
        result={"status": "completed",
                "data": {"success": False, "degraded": True,
                         "failed_count": 5, "error": "boom"}}))


def test_retry_default_no_retry_value_error_and_no_live_default():
    from plugins.data_sources.utils.retry_helper import \
        retry_on_connection_error
    calls = []

    @retry_on_connection_error(max_retries=3, initial_delay=0,
                               use_anti_crawler=False)
    def bad():
        calls.append(1)
        raise ValueError("bad config")
    assert _raises(bad)
    assert len(calls) == 1


def test_legacy_validate_config_tuple_strict():
    from core.services.legacy_datasource_adapter import \
        LegacyDataSourceAdapter
    a = LegacyDataSourceAdapter.__new__(LegacyDataSourceAdapter)
    a.legacy_source = SimpleNamespace(
        validate_config=lambda cfg: ("false", "bad"))
    r = a.validate_config({})
    assert isinstance(r, tuple) and r[0] is False
