"""iter190 A路回归:审计A 18项(P1x2/P2x8/P3x8)真跑反证。

需主人决策项(紧急平仓价格年龄/VaR符号/CTP/XTP/is_live)不在本批。
"""
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest


def _monitor(tmp_path, name="r.db", **cfg):
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    return EnhancedRiskMonitor({"db_path": str(tmp_path / name), **cfg})


def _rules(result):
    return {v["rule"] for v in result["violations"]}


# ---------- P1-1 open_short 方向算反 ----------
def test_p1_open_short_concentration_not_reversed(tmp_path):
    m = _monitor(tmp_path)
    # 已有空头 -9000,再开空 9000:投后 -18000/10000 超限必须拦
    m.update_portfolio_positions(
        [{"stock_code": "600000.SH", "quantity": 900, "price": 10, "side": "short"}],
        total_assets=10000, cash=1000, account_id="A1")
    r = m.check_order_risk({"stock_code": "600000.SH", "side": "open_short",
                            "price": 10, "quantity": 900, "account_id": "A1"})
    assert r["passed"] is False and "concentration_limit" in _rules(r)
    # 持仓 side=open_short 同样判负:多头对冲开空投后≈0 不误拦集中度
    m.update_portfolio_positions(
        [{"stock_code": "600000.SH", "quantity": 900, "price": 10, "side": "long"}],
        total_assets=100000, cash=100000, account_id="A1")
    r2 = m.check_order_risk({"stock_code": "600000.SH", "side": "open_short",
                             "price": 10, "quantity": 900, "account_id": "A1"})
    assert "concentration_limit" not in _rules(r2)


def test_p1_pending_negative_is_short_not_unknown(tmp_path):
    m = _monitor(tmp_path)
    # 在途 -9000(开空)+本单开空 -9000,分母10000 超限;负值不报unknown
    m.update_portfolio_positions(
        [], total_assets=10000, cash=10000, account_id="A1",
        pending_orders=[{"stock_code": "600000.SH", "value": -9000}])
    r = m.check_order_risk({"stock_code": "600000.SH", "side": "open_short",
                            "price": 10, "quantity": 900, "account_id": "A1"})
    assert "pending_value_unknown" not in _rules(r)
    assert "concentration_limit" in _rules(r) and r["passed"] is False


def test_p1_executor_pending_and_reservation_open_short():
    from core.trading.order_executor import OrderExecutor
    ex = OrderExecutor.__new__(OrderExecutor)
    order = SimpleNamespace(order_status="submitted", order_type="open_short",
                            order_quantity=100, filled_quantity=0,
                            order_price=10.0, stock_code="600000.SH",
                            order_id="o1")
    ex.repository = SimpleNamespace(get_active_orders=lambda acct: [order])
    out = ex._pending_exposures("A1")
    assert out == [{"stock_code": "600000.SH", "value": -1000.0}]


# ---------- P1-2 垃圾持仓盖新鲜戳 ----------
def test_p1_garbage_positions_rejected_no_fresh_stamp(tmp_path):
    m = _monitor(tmp_path)
    m.update_portfolio_positions([], total_assets=10000, cash=10000,
                                 account_id="A1")
    stamp = m._positions_synced_at
    with pytest.raises(ValueError):
        m.update_portfolio_positions([None, {"garbage": 1}],
                                     total_assets=10000, account_id="A1")
    assert m._positions_synced_at == stamp  # 坏行不盖新戳
    assert m._current_positions == []
    for bad in ([{"stock_code": "600000.SH", "quantity": "x", "price": 10}],
                [{"stock_code": "600000.SH", "quantity": 1, "price": float("nan")}],
                [{"quantity": 1, "price": 10}],
                [{"stock_code": "600000.SH", "quantity": 1, "price": 10,
                  "side": "banana"}]):
        with pytest.raises(ValueError):
            m.update_portfolio_positions(bad, total_assets=10000,
                                         account_id="A1")


def test_p1_check_unknown_position_row_not_low(tmp_path):
    m = _monitor(tmp_path)
    m.update_portfolio_positions([], total_assets=10000, cash=10000,
                                 account_id="A1")
    m._current_positions = [None, {"garbage": 1}]  # 绕过写入的存量垃圾
    r = m.check_order_risk({"stock_code": "600000.SH", "side": "buy",
                            "price": 10, "quantity": 10, "account_id": "A1"})
    assert r["passed"] is False and r["risk_level"] != "LOW"
    assert "position_unknown" in _rules(r) and r["assessed"] is False


# ---------- P2-3 缓存键类型串号 ----------
def test_p2_parameter_cache_key_type_tagged():
    from core.strategy.base_strategy import StrategyParameter
    from core.strategy.parameter_manager import ParameterValidator
    v = ParameterValidator()
    kw = dict(name="x", value=5, param_type=int, default_value=5)
    p_num = StrategyParameter(min_value=0, **kw)
    p_str = StrategyParameter(min_value="0", **kw)
    assert v._generate_cache_key(p_num, 5) != v._generate_cache_key(p_str, 5)
    assert v.validate_parameter(p_num, 5)[0] is True
    # min='0' 非法界不得命中 min=0 的缓存True
    assert v.validate_parameter(p_str, 5)[0] is False
    p_req = StrategyParameter(required=True, **kw)
    p_req_str = StrategyParameter(required=True, **kw)
    p_req_str.required = "True"  # 构造后篡改类型
    assert v._generate_cache_key(p_req, 5) != v._generate_cache_key(p_req_str, 5)


# ---------- P2-4 portfolio_value 负值 ----------
def test_p2_negative_portfolio_value_unknown(tmp_path):
    m = _monitor(tmp_path)
    for val in (-5, 0):
        r = m.check_risk_rules({"positions": [], "portfolio_value": val})
        assert r["status"] != "PASS" and r["assessed"] is False
        assert "portfolio_value" in r["unknown"]


# ---------- P2-5 合规时区窗口 ----------
def test_p2_compliance_timezone_window(tmp_path):
    from core.risk.compliance_audit_logger import (
        AuditRecord, ComplianceAuditLogger, EventType)
    lg = ComplianceAuditLogger(db_path=str(tmp_path / "a.db"))
    try:
        lg._log_record(AuditRecord(
            event_id="", timestamp=datetime.now(timezone.utc),
            event_type=EventType.USER_LOGIN, user_id="u1", success=True))
        # naive本地窗口查UTC存储记录:不得lexical假空
        q = lg.query_records(start_time=datetime.now() - timedelta(hours=1),
                             end_time=datetime.now() + timedelta(hours=1))
        assert len(q) == 1
        rep = lg.generate_compliance_report(
            datetime.now() - timedelta(hours=1),
            datetime.now() + timedelta(hours=1))
        assert rep["basic_statistics"]["total_events"] == 1
        # 存量naive本地行:aware窗口按本地解释计入并标degraded
        with lg._get_connection() as conn:
            conn.execute(
                "INSERT INTO audit_records (event_id,timestamp,event_type,"
                "user_id,success) VALUES (?,?,?,?,?)",
                ("legacy190", datetime.now().isoformat(), "user_login", "u2", 1))
            conn.commit()
        q2 = lg.query_records(
            start_time=datetime.now(timezone.utc) - timedelta(hours=1),
            end_time=datetime.now(timezone.utc) + timedelta(hours=1))
        assert {r["event_id"] for r in q2} >= {"legacy190"}
        assert lg.last_query_degraded is True
        rep2 = lg.generate_compliance_report(
            datetime.now(timezone.utc) - timedelta(hours=1),
            datetime.now(timezone.utc) + timedelta(hours=1))
        assert rep2["basic_statistics"]["total_events"] == 2
        assert rep2["degraded"] is True
    finally:
        lg.close()


# ---------- P2-6/7 数据质量 ----------
def test_p2_price_column_case_conflict_capped():
    from core.risk.data_quality_monitor import DataQualityMonitor
    df = pd.DataFrame({
        "open": [10.0] * 5, "high": [11.0] * 5, "low": [9.0] * 5,
        "close": [10.0] * 5, "Close": [0.0] * 5, "volume": [1000] * 5,
        "timestamp": pd.date_range(end=pd.Timestamp.now(), periods=5)})
    r = DataQualityMonitor().evaluate_data_quality(df, "kline")
    assert r.overall_score <= 0.4
    assert r.data_info.get("price_column_conflicts")


def test_p2_quality_trends_naive_local():
    from core.risk.data_quality_monitor import DataQualityMonitor
    dq = DataQualityMonitor()
    dq.quality_history["kline"] = [
        {"timestamp": datetime.now() - timedelta(minutes=1), "score": 0.9},
        {"timestamp": datetime.now(), "score": 0.8}]
    trends = dq.get_quality_trends("kline", days=1)
    assert trends["kline"].get("data_points") == 2


# ---------- P2-8/9 回测优化器 ----------
def _bt_data():
    return pd.DataFrame({
        "open": 10.0, "high": 10.0, "low": 10.0,
        "close": [10 + i * 0.1 for i in range(60)], "volume": 1000})


def _evil(d, mult=1):
    d = d.copy()
    if mult == 2:
        d["close"] = [10 * (1.05 ** i) for i in range(len(d))]
    d["signal"] = 1
    return d


def test_p2_optimizer_rejects_price_rewriting_strategy():
    from backtest.backtest_optimizer import ParallelBacktestEngine
    r = ParallelBacktestEngine().optimize_strategy_parameters(
        _bt_data(), _evil, {"mult": [1, 2]}, cv_folds=2, purge_bars=1)
    assert r["best_params"] == {"mult": 1}  # 改价造假组合不得选优
    assert r["failed_combinations"] >= 1


def test_p2_vectorized_path_validates_and_copies():
    from backtest.backtest_optimizer import ProfessionalBacktestOptimizer
    data = _bt_data()
    orig_close = data["close"].iloc[-1]
    with pytest.raises(ValueError):
        ProfessionalBacktestOptimizer().optimize_backtest_execution(
            data, _evil, auto_select_engine=False, mult=2)
    assert data["close"].iloc[-1] == orig_close


def test_p2_generator_param_grid_rejected_unconsumed():
    from backtest.backtest_optimizer import ParallelBacktestEngine
    consumed = [0]

    def gen():
        for i in range(200000):
            consumed[0] += 1
            yield i

    with pytest.raises(ValueError):
        ParallelBacktestEngine().optimize_strategy_parameters(
            _bt_data(), lambda d, mult=1: d.assign(signal=1),
            {"mult": gen()}, cv_folds=2, purge_bars=1)
    assert consumed[0] == 0


# ---------- P2-10 熔断半开预留 ----------
def _breaker(ttl=10.0):
    from core.risk.enhanced_circuit_breaker import (
        CircuitBreakerConfig, EnhancedCircuitBreaker)
    cfg = CircuitBreakerConfig(
        failure_threshold=1, timeout_seconds=0.01, half_open_max_calls=1,
        success_threshold=1, half_open_reservation_ttl_seconds=ttl)
    b = EnhancedCircuitBreaker("t190", cfg)
    b.force_open("x", cooldown_seconds=0)
    time.sleep(0.02)
    return b


def test_p2_half_open_reservation_expires():
    b = _breaker(ttl=0.05)
    assert b.can_execute() is True
    assert b.can_execute() is False  # 预留占用
    time.sleep(0.08)
    assert b.can_execute() is True  # 过期回收,不永卡死


def test_p2_stale_release_does_not_steal_new_slot():
    b = _breaker()
    done = threading.Event()
    release = threading.Event()

    def worker():
        assert b.can_execute() is True  # 旧周期预留
        done.set()
        release.wait(5)
        b.release_reservation()  # 陈旧release
        done.set()

    t = threading.Thread(target=worker)
    t.start()
    assert done.wait(5)
    done.clear()
    b.force_open("new cycle", cooldown_seconds=0)
    time.sleep(0.02)
    assert b.can_execute() is True  # 新周期名额(main)
    assert b.can_execute() is False
    release.set()
    assert done.wait(5)
    t.join(5)
    assert b.can_execute() is False  # 陈旧release未偷新名额
    b.release_reservation()
    assert b.can_execute() is True


# ---------- P3-11..18 ----------
def test_p3_validator_missing_metric_not_full_score():
    from backtest.backtest_validator import ProfessionalBacktestValidator
    s = ProfessionalBacktestValidator()._generate_suggestions({}, [], [])
    assert any("未评估" in x for x in s)
    assert any("时间序列" in x for x in s) and any("市场数据" in x for x in s)


def test_p3_account_mismatch_not_assessed(tmp_path):
    m = _monitor(tmp_path)
    m.update_portfolio_positions([], total_assets=100000, cash=100000,
                                 account_id="A1")
    r = m.check_order_risk({"stock_code": "600000.SH", "side": "buy",
                            "price": 10, "quantity": 10, "account_id": "B2"})
    assert "account_mismatch" in _rules(r) and r["assessed"] is False


def test_p3_modify_double_none_rejected_no_cancel():
    from core.trading.order_service import OrderService
    svc = OrderService.__new__(OrderService)
    svc.last_modify_result = None
    r = svc.modify_order_detailed("o1", None, None)
    assert r["success"] is False and r["old_cancelled"] is False
    assert "未指定" in r["error"]


def test_p3_batch_cancel_empty_resets_receipt():
    from core.trading.order_service import OrderService
    svc = OrderService.__new__(OrderService)
    svc._disposed = False
    svc._disposing = False
    svc.last_batch_cancel_detail = {"success": 9, "pending": 9, "failed": 9}
    assert svc.cancel_orders_batch([]) == {}
    assert svc.last_batch_cancel_detail == {
        "success": 0, "pending": 0, "failed": 0}


def test_p3_signal_empty_symbol_and_future_timestamp():
    from core.signal.base import BaseSignal
    bs = BaseSignal()
    df = pd.DataFrame(
        {"open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0,
         "volume": 1000},
        index=pd.date_range(end=pd.Timestamp.now(), periods=40))
    assert bs.calculate(df.copy(), "") == []
    assert bs.degraded is True and bs.last_error == "missing_symbol"
    with pytest.raises(ValueError):
        bs.add_buy_signal(datetime.now() + timedelta(days=365))
    assert bs._buy_signal_times == []


def test_p3_empty_grid_and_overfitting_types():
    from backtest.strategy_optimizer import (
        ParameterGrid, StrategyParameterOptimizer)
    with pytest.raises(ValueError):
        ParameterGrid({})
    with pytest.raises(ValueError):
        ParameterGrid({"x": []})
    opt = StrategyParameterOptimizer()
    r = opt._check_overfitting(
        {"sharpe_ratio": 1, "train_bars": "100", "n_params": 2})
    assert r["is_overfit"] is None and r["status"] == "unevaluated"
    r2 = opt._check_overfitting(
        {"sharpe_ratio": 1, "train_bars": 1000, "n_params": 2})
    assert r2["status"] == "partial" and r2["basis"]  # 弱口径标注
    r3 = opt._check_overfitting(
        {"sharpe_ratio": 2.0},
        {"aggregate_metrics": {"avg_sharpe": -0.5,
                               "compounded_oos_return": -0.2}})
    assert r3["is_overfit"] is True and r3["status"] == "evaluated"


def test_p3_set_vs_list_hash_tagged():
    from core.strategy.strategy_engine import StrategyEngine
    assert (StrategyEngine._normalize_for_hash({"x": {1, 2}})
            != StrategyEngine._normalize_for_hash({"x": [1, 2]}))
    assert (StrategyEngine._normalize_for_hash({"x": {1, 2}})
            != StrategyEngine._normalize_for_hash({"x": frozenset({1, 2})}))


def test_p3_get_metrics_copy_and_hours_validation(tmp_path):
    b = _breaker()
    m1 = b.get_metrics()
    m1.total_calls = 999
    assert b.get_metrics().total_calls != 999
    mon = _monitor(tmp_path)
    for bad in (-5, 0, 99999, "24", True):
        with pytest.raises(ValueError):
            mon.get_risk_alerts(hours=bad)
