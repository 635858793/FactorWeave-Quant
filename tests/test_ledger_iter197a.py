"""iter197a: 交易/策略/风控回执与域校验行为回归(P2-1..P3-11)。"""
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import pytest


# ---------- P2-1 登录 strict_bool ----------
def _account_manager(iface):
    from core.trading.account_manager import AccountManager
    mgr = AccountManager.__new__(AccountManager)
    mgr._shutdown = False
    mgr.last_sync_error = None
    mgr._account_lock = threading.RLock()
    mgr._position_lock = threading.RLock()
    mgr._fund_info_lock = threading.RLock()
    mgr.get_account = lambda aid: NS(account_id=aid)
    mgr._get_trading_interface_for_account = lambda account: iface
    return mgr


def test_p2_1_logged_in_string_false_rejected():
    calls = []
    iface = NS(is_real_broker=True, _logged_in="false",
               _session_generation=1, bound_account_id="a1",
               query_fund_info=lambda aid: calls.append(aid),
               query_positions=lambda aid: calls.append(aid))
    mgr = _account_manager(iface)
    assert mgr.sync_account_fund("a1") is False
    assert mgr.sync_account_positions("a1") is False
    assert calls == []
    assert mgr.last_sync_error == "trading_interface_not_logged_in"


def test_p2_1_logged_in_lost_during_query_rejected_in_lock():
    iface = NS(is_real_broker=True, _logged_in=True,
               _session_generation=1, bound_account_id="a1")

    def query_positions(aid):
        iface._logged_in = "false"  # 查询期间掉线,锁内复核须拒绝落盘
        return []

    iface.query_positions = query_positions
    mgr = _account_manager(iface)
    assert mgr.sync_account_positions("a1") is False
    assert mgr.last_sync_error == "sync_identity_changed_during_query"


def test_p2_1_still_bound_requires_strict_connected_and_logged_in():
    from core.trading.order_executor import OrderExecutor
    ex = OrderExecutor.__new__(OrderExecutor)
    iface = NS(_session_generation=1, _connected=True, _logged_in=True,
               event_bus=None)
    ex.trading_interface = iface
    ex._account_interface_cache = {}
    ex.event_bus = None
    ex.handle_order_fill = lambda *a, **k: True
    assert ex._wire_interface_callbacks(iface) is iface
    iface._session_generation = 2
    iface._logged_in = "false"
    assert iface.fill_callback("o1", 10.0, 100, "t1", "e1") is False
    iface._session_generation = 3
    iface._connected = "true"
    iface._logged_in = True
    assert iface.fill_callback("o1", 10.0, 100, "t1", "e1") is True


# ---------- P2-2 disconnect 回执 ----------
def _executor():
    from core.trading.order_executor import OrderExecutor
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._account_interface_cache = {}
    ex.trading_interface = None
    return ex


@pytest.mark.parametrize("receipt", ["false", {"success": False}, 0, []])
def test_p2_2_clear_interface_bad_disconnect_receipt_retained(receipt):
    ex = _executor()
    iface = NS(bound_account_id=None, disconnect=lambda: receipt)
    ex.trading_interface = iface
    assert ex.clear_trading_interface() is False
    assert ex.trading_interface is iface


def test_p2_2_clear_interface_none_disconnect_ok():
    ex = _executor()
    iface = NS(bound_account_id=None, disconnect=lambda: None)
    ex.trading_interface = iface
    assert ex.clear_trading_interface() is True
    assert ex.trading_interface is None


def test_p2_2_dispose_bad_disconnect_receipt_retained():
    ex = _executor()
    ex._disposed = False
    ex._disposing = False
    ex._trading_interfaces = {}
    ex._interface_health = {}
    ex._interface_failover_map = {}
    ex.repository = object()
    ex.retry_persist_pending = lambda: {}
    iface = NS(disconnect=lambda: "false")
    ex.trading_interface = iface
    assert ex.dispose() is False
    assert ex.trading_interface is iface
    assert ex._disposed is False


def test_p2_2_ctp_stop_bad_receipt_retained():
    from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
    from core.trading.interfaces.ctp_market_interface import CTPMarketInterface
    for cls in (CTPTradingInterface, CTPMarketInterface):
        obj = cls.__new__(cls)
        obj._app = NS(stop=lambda: "false")
        assert obj.disconnect() is False
        assert obj._app is not None


def _xtp(receipts):
    from core.trading.interfaces.xtp_pro_trading_interface import (
        XTPProTradingInterface)
    obj = XTPProTradingInterface.__new__(XTPProTradingInterface)
    obj._logged_in = True
    obj._connected = True
    obj._session_id = 7
    obj._orders = {}
    obj._exchange_order_map = {}
    obj._callbacks_ok = True
    obj._quote_connected = True
    obj.bound_account_id = "a1"
    obj._session_generation = 1
    setattr(obj, "_XTPProTradingInterface__sdk_verified", True)
    obj._xtp_api = NS(
        Logout=lambda sid: receipts.get("Logout"),
        Disconnect=lambda: receipts.get("Disconnect"),
        DisconnectQuote=lambda: receipts.get("DisconnectQuote"))
    return obj


@pytest.mark.parametrize("bad", [-1, "false", {"error": "boom"}, False])
def test_p2_2_xtp_disconnect_bad_receipt(bad):
    obj = _xtp({"Disconnect": bad})
    assert obj.disconnect() is False
    assert obj._xtp_api is not None


def test_p2_2_xtp_disconnect_none_receipts_ok():
    obj = _xtp({})
    assert obj.disconnect() is True
    assert obj._xtp_api is None


# ---------- P2-3 order_service ----------
def test_p2_3_start_monitoring_receipt_and_bool_passthrough():
    from core.trading.order_service import OrderService
    svc = OrderService.__new__(OrderService)
    svc.monitor = NS(start_monitoring=lambda: "false")
    assert svc.start_monitoring() is False
    assert svc.last_monitor_error
    svc.monitor = NS(start_monitoring=lambda: None)
    assert svc.start_monitoring() is True
    svc.monitor = None
    assert svc.start_monitoring() is False


def _order_service(unsubscribe_receipt=True, child_receipt=True):
    from core.trading.order_service import OrderService
    svc = OrderService.__new__(OrderService)
    svc._disposed = False
    svc._disposing = False
    svc.event_bus = NS(unsubscribe=lambda *a: unsubscribe_receipt)
    child = NS(dispose=lambda: child_receipt)
    svc.monitor = svc.executor = svc.analyzer = child
    svc._lock_manager_lock = threading.RLock()
    svc._order_locks = {"o1": object()}
    return svc


def test_p2_3_dispose_unsubscribe_and_child_receipts():
    assert _order_service(unsubscribe_receipt="false").dispose() is False
    assert _order_service(child_receipt={"success": False}).dispose() is False
    svc = _order_service(unsubscribe_receipt=None, child_receipt=None)
    assert svc.dispose() is True


# ---------- P2-4 同名双行三读路径 ----------
def _registry(rows):
    from core.strategy.strategy_registry import StrategyRegistry
    reg = StrategyRegistry.__new__(StrategyRegistry)
    reg._strategies = {}
    reg._metadata = {}
    reg._tombstones = {}
    reg._lock = threading.RLock()
    reg.logger = NS(warning=lambda *a, **k: None,
                    error=lambda *a, **k: None,
                    info=lambda *a, **k: None)
    reg.database_service = NS(list_strategies=lambda **k: list(rows))
    reg._database_service_initialized = True
    reg._ensure_database_service = lambda: None
    reg.last_db_error = None
    return reg


def _row(name, active, rid):
    return {"name": name, "is_active": active, "version": "1",
            "author": "a", "description": "d", "category": "c",
            "id": rid, "metadata": {}}


@pytest.mark.parametrize("rows", [
    [_row("dup", True, 1), _row("dup", False, 2)],
    [_row("dup", False, 2), _row("dup", True, 1)],
    [_row("dup", True, 1), _row("dup", True, 2)],
])
def test_p2_4_duplicate_rows_fail_closed_all_read_paths(rows):
    reg = _registry(rows)
    reg._strategies["dup"] = object
    reg._metadata["dup"] = {"name": "dup"}
    assert reg.get_strategy_class("dup") is None
    assert "dup" not in reg._strategies

    reg = _registry(rows)
    assert reg.get_strategy_metadata("dup") is None

    reg = _registry(rows)
    assert reg.list_strategies() == []


def test_p2_4_single_active_row_still_readable():
    reg = _registry([_row("solo", True, 1)])
    assert reg.get_strategy_metadata("solo")["name"] == "solo"
    reg = _registry([_row("solo", True, 1)])
    assert reg.list_strategies() == ["solo"]


# ---------- P2-5/P3-9 enhanced risk monitor ----------
def test_p2_5_db_init_failure_not_fake_healthy(tmp_path):
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    mon = EnhancedRiskMonitor(
        config={"db_path": str(blocker / "risk.sqlite")})
    assert mon._db_init_error
    assert mon.last_monitor_error == mon._db_init_error
    assert mon.start_monitoring() is False
    assert mon.is_monitoring is False


def _quiet_monitor(tmp_path, interval=30):
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    mon = EnhancedRiskMonitor(config={
        "db_path": str(tmp_path / "risk.sqlite"),
        "monitoring_interval": interval})
    mon.alert_system = None
    mon._collect_risk_metrics = lambda: {}
    mon._analyze_risk_metrics = lambda raw: []
    mon._predict_risk_trends = lambda metrics: {}
    mon._detect_risk_anomalies = lambda metrics: []
    mon._generate_intelligent_alerts = lambda *a: []
    mon._should_update_thresholds = lambda: False
    mon._save_metrics = lambda metrics: None
    mon._save_alerts = lambda alerts: None
    return mon


def test_p2_5_stop_interrupts_sleep_and_restart_ok(tmp_path):
    mon = _quiet_monitor(tmp_path, interval=30)
    assert mon.start_monitoring() is True
    t0 = time.time()
    assert mon.stop_monitoring() is True
    assert time.time() - t0 < 5  # Event.wait 可中断,不等满30秒
    assert mon.start_monitoring() is True
    assert mon.stop_monitoring() is True


def test_p2_5_start_refused_while_old_thread_alive(tmp_path):
    mon = _quiet_monitor(tmp_path)
    old = threading.Thread(target=lambda: time.sleep(1.5), daemon=True)
    old.start()
    mon.monitoring_thread = old
    mon.is_monitoring = False  # stop未确认态
    assert mon.start_monitoring() is False
    assert mon.last_monitor_error == "monitor_thread_not_stopped"
    old.join(timeout=3)


def test_p2_5_stale_generation_loop_does_no_work(tmp_path):
    mon = _quiet_monitor(tmp_path)
    called = []
    mon._collect_risk_metrics = lambda: called.append(1) or {}
    mon.is_monitoring = True
    mon._monitor_generation = 5
    mon._monitoring_loop(4, threading.Event())
    assert called == []


def test_p3_9_risk_dataclass_domain_validation():
    from core.risk_monitoring.enhanced_risk_monitor import (
        AlertPriority, RiskAlert, RiskCategory, RiskLevel, RiskMetric,
        RiskScenario)
    ok = RiskMetric(name="m", value=0.5, threshold=0.3,
                    level=RiskLevel.HIGH, category=RiskCategory.MARKET_RISK,
                    confidence=0.9)
    alert = RiskAlert(id="a1", title="t", message="msg",
                      level=RiskLevel.HIGH, priority=AlertPriority.WARNING,
                      category=RiskCategory.MARKET_RISK, metrics=[ok],
                      impact_score=None)  # None=未评估,合法
    assert alert.impact_score is None
    scen = RiskScenario(name="s", description="d", probability=0.2,
                        impact=0.5, risk_score=0.1, affected_metrics=["m"],
                        mitigation_strategies=["cut"])
    assert scen.probability == 0.2

    base = dict(name="m", value=0.5, threshold=0.3, level=RiskLevel.HIGH,
                category=RiskCategory.MARKET_RISK)
    for bad in ({"name": ""}, {"value": float("inf")},
                {"threshold": float("nan")}, {"confidence": 1.5},
                {"confidence": True}, {"prediction": float("inf")},
                {"timestamp": datetime.now() + timedelta(days=1)},
                {"level": "high"}):
        with pytest.raises(ValueError):
            RiskMetric(**{**base, **bad})
    with pytest.raises(ValueError):
        RiskScenario(name="s", description="d", probability=1.2, impact=0.5,
                     risk_score=0.1, affected_metrics=[],
                     mitigation_strategies=[])
    with pytest.raises(ValueError):
        RiskAlert(id="", title="t", message="m", level=RiskLevel.HIGH,
                  priority=AlertPriority.WARNING,
                  category=RiskCategory.MARKET_RISK, metrics=[],
                  impact_score=float("nan"))


def test_p3_9_assessed_excludes_nonfinite_rows(tmp_path):
    mon = _quiet_monitor(tmp_path)
    now = str(datetime.now())
    conn = sqlite3.connect(str(mon.db_path))
    conn.execute(
        "INSERT INTO risk_metrics(name,value,threshold,level,category,"
        "timestamp) VALUES('bad',9e999,1,'high','market_risk',?)", (now,))
    conn.execute(
        "INSERT INTO risk_metrics(name,value,threshold,level,category,"
        "timestamp) VALUES('good',0.5,1,'low','market_risk',?)", (now,))
    conn.commit()
    status = mon.get_current_risk_status()
    assert status["assessed"] is True
    assert status["total_metrics"] == 1
    assert status["non_finite_metrics"] == 1
    assert mon.get_latest_risk_metrics() == {"good": 0.5}
    conn.execute("DELETE FROM risk_metrics WHERE name='good'")
    conn.commit()
    conn.close()
    assert mon.get_current_risk_status()["assessed"] is False


# ---------- P2-6 仓位建议上限 ----------
def test_p2_6_position_size_capped_by_available_cash():
    from core.trading.position_risk_monitor import PositionRiskMonitor
    mon = PositionRiskMonitor.__new__(PositionRiskMonitor)
    mon._disposed = False
    mon._money_manager = NS(calculate_position_size=lambda *a: 10 ** 9)
    assert mon.calculate_position_size(10.0, 9.0, 1000.0) == 0
    assert "sizing_exceeds_available_cash" in mon.last_sizing_error
    mon._money_manager = NS(calculate_position_size=lambda *a: 100)
    assert mon.calculate_position_size(10.0, 9.0, 1000.0) == 100
    assert mon.last_sizing_error is None


# ---------- P3-7 r237 回执 ----------
def test_p3_7_r237_subscribe_unsubscribe_receipts():
    from core.trading.r237_p2_event_handlers import R237P2EventHandlers
    handler = R237P2EventHandlers()
    bad_bus = NS(subscribe=lambda *a: "false",
                 unsubscribe=lambda *a: "false")
    assert handler.subscribe_all(bad_bus) == 0
    assert handler._subscribed == []

    handler2 = R237P2EventHandlers()
    ok_bus = NS(subscribe=lambda *a: None,
                unsubscribe=lambda *a: {"success": False})
    count = handler2.subscribe_all(ok_bus)
    assert count > 0
    assert handler2.dispose() is False
    assert len(handler2._subscribed) == count


# ---------- P3-8 order_monitor 订阅 ----------
class _FakeBus:
    def __init__(self):
        self._handlers = {}
        self.unsubscribe_receipt = True

    def subscribe(self, name, handler):
        self._handlers.setdefault(name, []).append(NS(handler=handler))
        return None

    def unsubscribe(self, name, handler):
        if self.unsubscribe_receipt is not True:
            return self.unsubscribe_receipt
        lst = self._handlers.get(name, [])
        for i, h in enumerate(lst):
            if h.handler == handler:
                del lst[i]
                return True
        return False


def _order_monitor(monkeypatch):
    import core.trading.order_monitor as om
    monkeypatch.setattr(
        om, "get_order_repository",
        lambda *a, **k: NS(get_active_orders=lambda: []))
    mon = om.OrderMonitor.__new__(om.OrderMonitor)
    mon._disposed = False
    mon.service_container = None
    mon.event_bus = _FakeBus()
    mon.repository = None
    mon._monitoring_enabled = True
    mon.last_check_error = None
    mon._order_create_times = {}
    mon._initialize()
    return mon


def test_p3_8_partial_external_unsubscribe_resubscribes_only_missing(
        monkeypatch):
    mon = _order_monitor(monkeypatch)
    # 外部退订一项后重启:其余项不得重复订阅
    mon.event_bus.unsubscribe(
        "order_created", mon._handler_for("order_created"))
    assert mon.start_monitoring() is True
    counts = mon._subscription_counts()
    assert all(v == 1 for v in counts.values()), counts


def test_p3_8_stop_drains_duplicate_subscriptions(monkeypatch):
    mon = _order_monitor(monkeypatch)
    mon.event_bus.subscribe("order_created", mon._handler_for("order_created"))
    assert mon._subscription_counts()["order_created"] == 2
    assert mon.stop_monitoring() is True
    assert all(v == 0 for v in mon._subscription_counts().values())


def test_p3_8_stop_bad_receipt_rolls_back(monkeypatch):
    mon = _order_monitor(monkeypatch)
    mon.event_bus.unsubscribe_receipt = "false"
    assert mon.stop_monitoring() is False
    assert mon._monitoring_enabled is True
    assert mon.last_check_error.startswith("stop_monitoring_partial")


# ---------- P3-10 hot reloader 同模块回执 ----------
def test_p3_10_same_module_register_failure_marks_inactive(
        tmp_path, monkeypatch):
    mod = tmp_path / "iter197a_strats.py"
    mod.write_text(
        "from core.strategy.base_strategy import BaseStrategy\n"
        "class MainStrat(BaseStrategy):\n"
        "    def _init_default_parameters(self): pass\n"
        "    def generate_signals(self, data): return []\n"
        "class SiblingStrat(BaseStrategy):\n"
        "    def _init_default_parameters(self): pass\n"
        "    def generate_signals(self, data): return []\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop("iter197a_strats", None)

    import core.strategy.strategy_registry as registry_mod
    fake_registry = NS(
        get_strategy_class=lambda name: object,  # 旧类,须注销重注册
        unregister=lambda name, for_reload=False: True,
        register=lambda name, cls: name == "main")  # sibling 注册失败
    monkeypatch.setattr(registry_mod, "get_strategy_registry",
                        lambda: fake_registry)

    from core.strategy.strategy_hot_reloader import StrategyHotReloader
    reloader = StrategyHotReloader()
    reloader.register_strategy("main", "iter197a_strats", "MainStrat")
    reloader.register_strategy("sibling", "iter197a_strats", "SiblingStrat")
    sibling = reloader._strategies["sibling"]
    sibling.is_active = True
    sibling.loaded_class = object

    result = reloader._load_strategy("main")
    assert result.status.value == "success"
    assert sibling.is_active is False
    assert sibling.loaded_class is None
    assert sibling.last_error
    sys.modules.pop("iter197a_strats", None)


# ---------- P3-11 parameter 上限/名称/stats + export 总量 ----------
def _param_manager():
    from core.strategy.parameter_manager import StrategyParameterManager
    pm = StrategyParameterManager.__new__(StrategyParameterManager)
    pm._parameter_templates = {}
    pm._parameter_presets = {}
    pm._lock = threading.RLock()
    pm._stats = {"templates_created": 0, "presets_saved": 0}
    return pm


def test_p3_11_template_preset_name_cap_and_stats():
    pm = _param_manager()
    pm.register_parameter_template("t", {})
    pm.register_parameter_template("t", {"a": 1})  # 覆盖不计新增
    pm.save_parameter_preset("p", {})
    pm.save_parameter_preset("p", {"a": 1})
    assert pm._stats == {"templates_created": 1, "presets_saved": 1}
    for bad_name in ("", "  ", None, 123):
        with pytest.raises(ValueError):
            pm.register_parameter_template(bad_name, {})
        with pytest.raises(ValueError):
            pm.save_parameter_preset(bad_name, {})
    pm._parameter_templates = {f"t{i}": {} for i in range(1024)}
    with pytest.raises(ValueError):
        pm.register_parameter_template("new", {})
    pm.register_parameter_template("t0", {})  # 上限内覆盖仍可
    pm._parameter_presets = {f"p{i}": {} for i in range(1024)}
    with pytest.raises(ValueError):
        pm.save_parameter_preset("new", {})


def test_p3_11_export_total_parameter_row_budget(tmp_path):
    from core.strategy.strategy_database import StrategyDatabaseManager
    db_path = tmp_path / "strat.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE strategies(id INTEGER PRIMARY KEY, name TEXT, "
        "strategy_type TEXT, version TEXT, author TEXT, description TEXT, "
        "category TEXT, created_at TEXT, updated_at TEXT, is_active INTEGER, "
        "metadata TEXT, class_path TEXT)")
    conn.execute(
        "CREATE TABLE strategy_parameters(id INTEGER PRIMARY KEY, "
        "strategy_id INTEGER, param_name TEXT, param_value TEXT, "
        "param_type TEXT, description TEXT, min_value TEXT, max_value TEXT)")
    for sid in (1, 2):
        conn.execute(
            "INSERT INTO strategies VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (sid, f"s{sid}", "CUSTOM", "1", "", "", "", "", "", 1, "{}",
             "core.strategy.x.Y"))
        for i in range(3):
            conn.execute(
                "INSERT INTO strategy_parameters(strategy_id,param_name,"
                "param_value,param_type) VALUES(?,?,?,?)",
                (sid, f"p{i}", "1", "int"))
    conn.commit()
    conn.close()

    mgr = StrategyDatabaseManager.__new__(StrategyDatabaseManager)
    mgr.logger = NS(info=lambda *a, **k: None, warning=lambda *a, **k: None,
                    error=lambda *a, **k: None)

    @contextmanager
    def get_connection():
        c = sqlite3.connect(str(db_path))
        c.row_factory = sqlite3.Row
        try:
            yield c
        finally:
            c.close()

    mgr._get_connection = get_connection
    mgr._EXPORT_MAX_PARAMETER_ROWS = 5  # 总6行超预算整体拒绝
    assert mgr.export_strategies() is None
    assert "export_parameter_rows_exceeded" in mgr.last_export_error
    mgr._EXPORT_MAX_PARAMETER_ROWS = 6
    exported = mgr.export_strategies()
    assert len(exported) == 2
    assert all(len(s["parameters"]) == 3 for s in exported)
