"""迭代81回归: NaN穿透/终态复活/缓存串扰/假停/陈旧盖新(真跑,行为断言)。"""
import math
import threading
import types

import pandas as pd
import pytest


def _order(**kw):
    from core.trading.order_models import AssetType, OrderCategory, OrderRequest, OrderType
    base = dict(strategy_id="s", asset_type=AssetType.STOCK_A, stock_code="600519",
                order_type=OrderType.BUY, order_category=OrderCategory.LIMIT,
                order_price=10.0, order_quantity=100)
    base.update(kw)
    return OrderRequest(**base)


@pytest.mark.parametrize("kw", [
    {"order_price": float("nan")}, {"order_price": float("inf")},
    {"order_price": True}, {"order_quantity": True},
    {"order_quantity": 0}, {"stop_price": float("nan")},
])
def test_order_request_rejects_nonfinite(kw):
    assert _order(**kw).validate() is False


def test_order_request_valid_and_stop_requires_price():
    from core.trading.order_models import OrderCategory
    assert _order().validate() is True
    assert _order(order_category=OrderCategory.STOP).validate() is False
    assert _order(order_category=OrderCategory.STOP, stop_price=9.0).validate() is True


def test_account_freeze_rejects_nan_and_bool():
    from core.trading.account_manager import AccountManager
    m = AccountManager.__new__(AccountManager)
    m._account_lock = threading.RLock()
    acct = types.SimpleNamespace(available_balance=1000.0, frozen_balance=0.0,
                                 balance=1000.0, total_assets=1000.0)
    m._accounts = {"a": acct}
    m.repository = types.SimpleNamespace(save_account=lambda a: True)
    m.event_bus = types.SimpleNamespace(publish=lambda *a, **k: None)
    for bad in (float("nan"), float("inf"), True, -1, 0):
        assert m.freeze_cash("a", bad) is False
    assert acct.available_balance == 1000.0 and acct.frozen_balance == 0.0
    assert m.freeze_cash("a", 100.0) is True
    assert acct.available_balance == 900.0 and acct.frozen_balance == 100.0


def test_account_monitoring_unknown_account_false():
    from core.trading.account_manager import AccountManager
    m = AccountManager.__new__(AccountManager)
    m._accounts = {}
    assert m.start_account_monitoring("missing", 60) is False
    m._accounts = {"a": object()}
    assert m.start_account_monitoring("a", float("nan")) is False
    assert m.start_account_monitoring("a", True) is False


def test_alert_engine_monitor_not_shadowed():
    from core.services.alert_rule_engine import AlertRuleEngine
    e = AlertRuleEngine()
    assert callable(e._monitor_loop)  # method not shadowed by field
    e.start(monitor_interval=60)
    try:
        assert e._monitoring is True
        assert e._monitor_thread is not None and e._monitor_thread.is_alive()
    finally:
        assert e.stop() is True
    assert e._monitoring is False


def test_sector_standardize_rejects_empty_shell():
    from core.services.sector_data_service import SectorDataService
    s = SectorDataService.__new__(SectorDataService)
    assert s._standardize_sector_data(pd.DataFrame({"x": [1]}), "今日").empty
    assert s._standardize_sector_data(
        pd.DataFrame({"名称": [""], "主力净流入": [1.0]}), "今日").empty
    assert s._standardize_sector_data(
        pd.DataFrame({"名称": ["银行"], "主力净流入": [float("nan")]}), "今日").empty
    out = s._standardize_sector_data(
        pd.DataFrame({"sector_name": ["银行"], "main_net_inflow": [3.0]}), "今日")
    assert len(out) == 1 and out.iloc[0]["main_net_inflow"] == 3.0


def test_ai_volatility_nan_scores_zero():
    from core.services.ai_selection_integration_service import AISelectionIntegrationService
    svc = AISelectionIntegrationService.__new__(AISelectionIntegrationService)
    df = pd.DataFrame({"close": [float("nan")] * 30, "volume": [100] * 30})
    assert svc._calculate_volatility_score(df) == 0.0
    df2 = pd.DataFrame({"close": [10.0] * 30, "volume": [float("nan")] * 30})
    assert svc._calculate_liquidity_score(df2) == 0.0


def test_performance_report_empty_history_none_not_zero():
    from core.services.performance_service import PerformanceService
    svc = PerformanceService.__new__(PerformanceService)
    svc._initialized = True
    svc._optimizations = []
    svc._metrics_lock = threading.RLock()
    svc.get_current_metrics = lambda: {}
    svc.get_metrics_history = lambda name, hours: []
    svc.get_active_alerts = lambda: []
    rep = svc.generate_performance_report(24)
    assert rep["statistics"]["cpu"]["avg"] is None
    assert rep["statistics"]["cpu"]["samples"] == 0
    assert rep["health_status"] == "unverified"


def test_order_monitor_cleanup_includes_failed():
    from core.trading.order_models import OrderStatus
    from core.trading.order_monitor import OrderMonitor
    mon = OrderMonitor.__new__(OrderMonitor)
    mon._order_create_times = {"o1": 0, "o2": 0}
    orders = {"o1": types.SimpleNamespace(order_status=OrderStatus.FAILED),
              "o2": types.SimpleNamespace(order_status=OrderStatus.SUBMITTED)}
    mon.repository = types.SimpleNamespace(get_order=lambda oid: orders.get(oid))
    mon._cleanup_completed_orders()
    assert "o1" not in mon._order_create_times
    assert "o2" in mon._order_create_times


def test_strategy_signal_nan_rejected():
    from core.services.strategy_service import StrategyService
    svc = StrategyService.__new__(StrategyService)
    n = 60
    df = pd.DataFrame({"code": ["600519"] * n,
                       "date": pd.date_range("2026-01-01", periods=n),
                       "open": [10.0] * n, "high": [10.0] * n, "low": [10.0] * n,
                       "close": [10.0] * n, "volume": [1000] * n})
    md = types.SimpleNamespace(to_dataframe=lambda: df.copy(), symbol="600519")
    ctx = types.SimpleNamespace(initial_capital=100000.0)
    sig = pd.Series([float("nan")] * n, index=df.index)
    with pytest.raises(Exception):
        svc._performance_from_signals(md, ctx, sig)
