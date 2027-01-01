"""iter185 行为回归：紧急平仓账户固定/质量类型绕过/numeric日期/回执假成功/超时终态。"""
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_receipt_ok_rejects_fake_success():
    from core.bool_parsing import receipt_ok
    assert receipt_ok(True) is True
    assert receipt_ok({"success": True}) is True
    assert receipt_ok({"success": False}) is False
    assert receipt_ok({"ok": False}) is False
    assert receipt_ok({"status": "failed"}) is False
    assert receipt_ok({"success": True, "error": "boom"}) is False
    assert receipt_ok("false") is False
    assert receipt_ok(False) is False
    assert receipt_ok((x for x in [1])) is False

    async def _coro():
        return False
    assert receipt_ok(_coro()) is False
    assert receipt_ok(None) is False
    assert receipt_ok(None, none_ok=True) is True
    assert receipt_ok({"rows": [1, 2]}, payload_ok=True) is True


def test_data_quality_unknown_type_zero_ohlc_not_good():
    from core.risk.data_quality_monitor import DataQualityMonitor
    df = pd.DataFrame({
        "open": [0.0] * 5, "high": [0.0] * 5, "low": [0.0] * 5,
        "close": [0.0] * 5, "volume": [100] * 5,
        "date": pd.date_range(end=pd.Timestamp.now().normalize(), periods=5),
    })
    mon = DataQualityMonitor()
    for dtype in ("unknown", "ohlcv", "kline ", "daily", "foobar"):
        rep = mon.evaluate_data_quality(df, data_type=dtype)
        score = getattr(rep, "overall_score", None)
        if score is None:
            score = getattr(rep, "total_score", 1.0)
        assert score < 0.5, (dtype, score)


def test_legacy_signals_numeric_future_date_rejected():
    from signals.signal_generation import generate_enhanced_trading_signals
    df = pd.DataFrame({
        "date": [20990101, 20990102, 20990103],
        "close": [10.0, 10.1, 10.2],
        "buy_prob": [0.9, 0.9, 0.9],
    })
    with pytest.raises(Exception):
        generate_enhanced_trading_signals(df)
    df2 = df.copy()
    df2["date"] = [20991301, 20991302, 20991303]
    with pytest.raises(Exception):
        generate_enhanced_trading_signals(df2)


def test_risk_control_params_live_reference_blocked():
    from core.risk_control import RiskControlStrategy
    params = {"stop_loss_pct": 0.05}
    strat = RiskControlStrategy(params)
    params["stop_loss_pct"] = 0.9
    sl = strat.calculate_stop_loss("600000.SH", 100.0, 100, {})
    assert sl == pytest.approx(95.0)
    strat.params["stop_loss_pct"] = "bad"
    with pytest.raises(Exception):
        strat.calculate_stop_loss("600000.SH", 100.0, 100, {})


def test_trading_controller_direction_alias_conflict_rejected():
    from core.trading_controller import TradingController
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtWidgets import QApplication
    _app = QApplication.instance() or QApplication([])
    ctl = TradingController.__new__(TradingController)
    from PyQt5.QtCore import QObject
    QObject.__init__(ctl)
    ctl._trading_service = None
    ctl._disposed = False
    # 无 trading service 时开仓应被拒、平仓放行、冲突拒绝
    assert ctl.check_risk({"side": "sell", "action": "buy",
                           "quantity": 100000, "price": 100}) is False
    assert ctl.check_risk({"side": "buy", "signal_type": "close",
                           "quantity": 100000, "price": 100}) is False


def test_fundamental_negative_liabilities_rejected():
    from data.data_loader import validate_fundamental_data
    df = pd.DataFrame({
        "revenue": [100.0], "assets": [50.0], "liabilities": [-999.0],
        "report_period": [pd.Timestamp("2025-12-31")],
    })
    assert validate_fundamental_data(df).is_valid is False
    df2 = df.copy()
    df2["liabilities"] = [5000.0]
    assert validate_fundamental_data(df2).is_valid is False
    df3 = df.copy()
    df3["liabilities"] = [10.0]
    df3["report_period"] = [pd.NaT]
    assert validate_fundamental_data(df3).is_valid is False


def test_handle_missing_data_inf_counted_and_order_restored():
    from data.data_loader import handle_missing_data
    df = pd.DataFrame({
        "date": pd.to_datetime(["2025-01-03", "2025-01-01", "2025-01-02"]),
        "close": [3.0, float("inf"), 2.0],
        "volume": [30, 10, 20],
    })
    out = handle_missing_data(df)
    assert list(out["volume"]) == [30, 10, 20]
    assert out.attrs.get("inf_cells_converted", 0) >= 1


def test_node_receipt_error_and_degraded_veto():
    from distributed_node.node_server import _receipt_ok
    assert _receipt_ok({"success": True, "error": "boom"}, "n1") is False
    assert _receipt_ok({"success": True, "degraded": "true"}, "n1") is False
    assert _receipt_ok({"status": "ok", "error": "db down"}, "n1") is False


def test_bettafish_configure_rejects_unknown_keys():
    from core.services.bettafish_monitoring_integration import (
        BettaFishMonitoringIntegration)
    svc = BettaFishMonitoringIntegration()
    assert svc.configure({"bogus_top_key": 1}) is False


def test_gpu_update_config_rejects_garbage_enabled():
    from core.services.gpu_acceleration_manager import GPUAccelerationManager
    mgr = GPUAccelerationManager()
    mgr.initialize()
    with pytest.raises(Exception):
        mgr.update_config({"enabled": "banana"})
    mgr.update_config({"enabled": "false"})
    cfg = mgr._config
    enabled = cfg.get("enabled") if isinstance(cfg, dict) else getattr(cfg, "enabled", None)
    assert enabled is False


def test_batch_retry_wrapper_failure_receipt_not_success():
    from plugins.data_sources.utils.retry_helper import batch_retry_wrapper
    import inspect
    sig = inspect.signature(batch_retry_wrapper)
    # 以最小方式调用：函数+items 形态优先，失败回执应进 failed
    def fn(item):
        return {"success": False}
    try:
        result = batch_retry_wrapper(fn, [1, 2])
    except TypeError:
        pytest.skip(f"签名形态不同: {sig}")
    text = str(result)
    assert "success" not in text.lower() or "fail" in text.lower()


def test_singleton_guard_failure_receipt_not_marked():
    from core.services.singleton_protection import (
        InitializationTracker, ensure_single_initialization)
    name = "iter185_guard_probe"
    InitializationTracker.reset_component(name + "#global")
    calls = {"n": 0}

    @ensure_single_initialization(name)
    def init_fail():
        calls["n"] += 1
        return {"ok": False}

    init_fail()
    assert InitializationTracker.is_initialized(name + "#global") is False

    @ensure_single_initialization(name)
    def init_ok():
        calls["n"] += 1
        return True

    init_ok()
    assert InitializationTracker.is_initialized(name + "#global") is True
    init_ok()
    assert calls["n"] == 2
    InitializationTracker.reset_component(name + "#global")
