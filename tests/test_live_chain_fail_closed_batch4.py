"""批次4 实盘链 fail-closed 回归 (A1-A7)。

覆盖: XTP 纯模拟标记/基类不假成功/SUCCESS 无单号降 UNKNOWN/
miniQMT 单号 0 拒绝/模式闸门身份契约 (live 拒模拟、paper 拒真实与
未知)/错账户不降级首账户/状态机+client_order_id 幂等/fill 去重/
PENDING·TIMEOUT·UNKNOWN 不标 REJECTED/execution_boundary 回执/
模式同步失败抛错回退/面板源码按结果渲染。
"""
import asyncio
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from core.plugin_types import AssetType
from core.trading.order_models import (
    Order, OrderCategory, OrderStatus, OrderType)
from core.trading.trading_types import (
    ExecutionResult, ExecutionStatus, TradingInterface)


def _order(**kw):
    base = dict(
        order_id="ORD-B4-1", strategy_id="S1", asset_type=AssetType.STOCK_A,
        stock_code="600519", order_type=OrderType.BUY,
        order_category=OrderCategory.LIMIT, order_price=10.0,
        order_quantity=100, order_status=OrderStatus.PENDING,
        create_time=datetime.now(), update_time=datetime.now(),
        account_id="ACC1")
    base.update(kw)
    return Order(**base)


def _executor(mode="paper"):
    from core.trading.order_executor import OrderExecutor
    ex = object.__new__(OrderExecutor)
    ex._trading_mode = mode
    ex._risk_control_enabled = True
    ex._halted = False
    ex._submitted_keys = set()
    ex._seen_fill_ids = set()
    ex._interface_health = {}
    ex._max_retry_count = 3
    ex._account_interface_cache = {}
    ex.repository = MagicMock()
    ex.event_bus = MagicMock()
    ex.service_container = MagicMock()
    return ex


# ---- A2 基类 / XTP 伪造 ----
def test_base_interface_no_fake_success():
    base = TradingInterface()
    with pytest.raises(NotImplementedError):
        base.connect()
    with pytest.raises(NotImplementedError):
        base.login()
    assert base.is_simulated is False and base.is_real_broker is False


def test_xtp_interface_explicitly_simulated():
    from core.trading.interfaces.xtp_trading_interface import XTPTradingInterface
    iface = XTPTradingInterface(account_id="a", password="p",
                                server_address="1.2.3.4")
    assert iface.is_simulated is True and iface.is_real_broker is False
    assert iface.connect() is True and iface.login() is True
    result = iface.submit_order(_order())
    assert result.status == ExecutionStatus.SIMULATED
    assert result.simulated is True
    assert result.exchange_order_id.startswith("SIM-")


def test_success_without_exchange_id_downgraded_unknown():
    r = ExecutionResult(order_id="o1", status=ExecutionStatus.SUCCESS,
                        exchange_order_id="0",
                        details={"operation": "submit"})
    assert r.status == ExecutionStatus.UNKNOWN
    assert r.exchange_order_id is None
    assert r.error_code == "NO_EXCHANGE_ORDER_ID"
    # 撤单 SUCCESS 未确认降级PENDING,禁止按已撤解冻(N43)
    c = ExecutionResult(order_id="o1", status=ExecutionStatus.SUCCESS,
                        details={"operation": "cancel"})
    assert c.status == ExecutionStatus.PENDING
    assert c.details.get("cancel_confirmed") is False


def test_miniqmt_zero_order_id_rejected():
    from core.trading.interfaces.miniqmt_trading_interface import (
        MiniQMTTradingInterface)
    iface = MiniQMTTradingInterface()
    iface._logged_in = True
    iface._trader = MagicMock()
    iface._trader.order_stock.return_value = 0
    result = iface.submit_order(_order())
    assert result.status == ExecutionStatus.FAILED
    iface._trader.order_stock.return_value = 12345
    result = iface.submit_order(_order())
    assert result.status == ExecutionStatus.SUCCESS
    assert result.exchange_order_id == "12345"


def test_mock_interface_simulated_marking():
    from core.trading.order_executor import MockTradingInterface
    result = MockTradingInterface().submit_order(_order())
    assert result.status == ExecutionStatus.SIMULATED
    assert result.simulated is True
    assert result.exchange_order_id.startswith("SIM-")


# ---- A4 模式闸门身份契约 ----
class _RenamedRealBroker:
    """类名不含 CTP/XTP/MiniQMT 的真实接口 (旧类名闸门 fail-open)。"""
    is_real_broker = True
    is_simulated = False


def test_mode_gate_identity_not_class_name():
    ex = _executor("paper")
    assert ex._mode_gate_error(_RenamedRealBroker()) is not None
    assert ex._is_real_trading_interface(_RenamedRealBroker()) is True
    ex_live = _executor("live")
    assert ex_live._mode_gate_error(_RenamedRealBroker()) is None
    # live 拒模拟与未知; paper 拒未知 (MagicMock 属性不算声明)
    from core.trading.order_executor import MockTradingInterface
    assert ex_live._mode_gate_error(MockTradingInterface()) is not None
    assert ex._mode_gate_error(MockTradingInterface()) is None
    assert ex._mode_gate_error(MagicMock()) is not None
    assert ex_live._mode_gate_error(MagicMock()) is not None
    assert ex._mode_gate_error(None) is not None


# ---- A5 错账户 ----
def test_resolve_account_no_first_account_fallback():
    ex = _executor()
    account_manager = MagicMock()
    account_manager.get_account.return_value = None
    account_manager.get_all_accounts.return_value = [
        SimpleNamespace(account_id="FIRST")]
    strategy_manager = MagicMock()
    strategy_manager.get_strategy.return_value = None
    ex.service_container.resolve.side_effect = (
        lambda cls: account_manager if cls.__name__ == "AccountManager"
        else strategy_manager)
    assert ex._resolve_account_for_order(
        _order(account_id="default", strategy_id="default")) is None
    assert ex._resolve_account_for_order(
        _order(account_id="NOPE")) is None


def test_risk_check_rejects_default_and_missing_account():
    ex = _executor()
    account_manager = MagicMock()
    account_manager.get_account.return_value = None
    ex.service_container.try_resolve.return_value = None
    ex.service_container.resolve.return_value = account_manager
    for account_id in ("default", "NOPE", ""):
        result = ex._pre_trade_risk_check(_order(account_id=account_id))
        assert result["passed"] is False, account_id


def test_live_risk_unavailable_rejected():
    ex = _executor("live")
    ex.service_container.try_resolve.return_value = None
    result = ex._pre_trade_risk_check(_order())
    assert result["passed"] is False
    assert result["error_code"] == "RISK_MONITOR_UNAVAILABLE"
    ex2 = _executor("live")
    ex2._risk_control_enabled = False
    assert ex2._pre_trade_risk_check(_order())["passed"] is False


# ---- A6/A7 幂等与状态映射 ----
def test_submit_gate_state_machine_and_client_id():
    ex = _executor()
    assert ex._submit_gate(_order(order_status=OrderStatus.SUBMITTED)) is not None
    order = _order(client_order_id="C-1")
    assert ex._submit_gate(order) is None
    dup = _order(order_id="ORD-B4-2", client_order_id="C-1")
    gate = ex._submit_gate(dup)
    assert gate is not None and gate.error_code == "DUPLICATE_SUBMIT"


@pytest.mark.parametrize("status,expected", [
    (ExecutionStatus.PENDING, OrderStatus.SUBMITTED),
    (ExecutionStatus.TIMEOUT, OrderStatus.SUBMITTED),
    (ExecutionStatus.UNKNOWN, OrderStatus.SUBMITTED),
    (ExecutionStatus.REJECTED, OrderStatus.REJECTED),
    (ExecutionStatus.FAILED, OrderStatus.FAILED),
    (ExecutionStatus.SIMULATED, OrderStatus.SUBMITTED),
])
def test_apply_submit_result_mapping(status, expected):
    ex = _executor()
    order = _order()
    result = ExecutionResult(
        order_id=order.order_id, status=status, message="m",
        exchange_order_id="SIM-1" if status == ExecutionStatus.SIMULATED else None,
        simulated=status == ExecutionStatus.SIMULATED)
    ex._apply_submit_result(order, SimpleNamespace(account_id="ACC1"), result)
    assert order.order_status == expected
    assert order.metadata["execution_boundary"] in (
        "simulated", "not_submitted", "rejected", "submitted")


def test_normalize_simulated_and_no_id():
    ex = _executor()
    order = _order()
    r = ex._normalize_submit_result(order, ExecutionResult(
        order_id=order.order_id, status=ExecutionStatus.SUCCESS,
        exchange_order_id="EXC1",
        details={"operation": "submit"}), "simulated")  # iter214:裸SUCCESS降UNKNOWN
    assert r.status == ExecutionStatus.SIMULATED and r.simulated is True
    assert r.exchange_order_id == "SIM-EXC1"
    r2 = ex._normalize_submit_result(order, ExecutionResult(
        order_id=order.order_id, status=ExecutionStatus.SUCCESS,
        exchange_order_id=None,
        details={"operation": "submit"}), "real")
    assert r2.status == ExecutionStatus.UNKNOWN


def test_handle_fill_dedup_and_overfill():
    ex = _executor()
    order = _order(order_status=OrderStatus.SUBMITTED)
    ex.repository.get_order.return_value = order
    ex.repository.get_order_fills.return_value = []
    ex.repository.save_order_fill.return_value = True
    ex.repository.generate_fill_id.return_value = "F-GEN"
    assert ex.handle_order_fill(order.order_id, 10.0, 40, fill_id="F1") is True
    assert order.filled_quantity == 40
    assert ex.handle_order_fill(order.order_id, 10.0, 40, fill_id="F1") is False
    assert order.filled_quantity == 40  # 去重不双记
    assert ex.handle_order_fill(order.order_id, 10.0, 61, fill_id="F2") is False
    assert ex.handle_order_fill(order.order_id, 10.0, 60, fill_id="F2") is True
    assert order.order_status == OrderStatus.FILLED
    assert ex.handle_order_fill(order.order_id, 10.0, 1, fill_id="F3") is False


def test_execution_boundary_receipt():
    from core.execution_boundary import ExecutionStatus as BoundaryStatus
    from core.execution_boundary import receipt_for_result
    order = _order()
    sim = receipt_for_result(order, ExecutionResult(
        order_id=order.order_id, status=ExecutionStatus.SIMULATED,
        exchange_order_id="SIM-1", simulated=True))
    assert sim.status == BoundaryStatus.SIMULATED
    assert sim.user_label == "模拟成交（未真实下单）"
    unknown = receipt_for_result(order, ExecutionResult(
        order_id=order.order_id, status=ExecutionStatus.UNKNOWN))
    assert unknown.status == BoundaryStatus.NOT_SUBMITTED
    real = receipt_for_result(order, ExecutionResult(
        order_id=order.order_id, status=ExecutionStatus.SUCCESS,
        exchange_order_id="EX-9",
        details={"operation": "submit"}))  # iter214:裸SUCCESS降UNKNOWN
    assert real.status == BoundaryStatus.SUBMITTED


# ---- A1 面板 / 模拟盘标记 / 模式同步 ----
def test_trading_service_paper_record_simulated():
    from core.services.trading_service import TradingService
    ts = object.__new__(TradingService)
    # 最小装配走真实 execute 链太重, 只验 TradeRecord 契约与源码标记
    from core.services.trading_service import TradeRecord
    record = TradeRecord(symbol="600519", status="simulated")
    assert record.simulated is True
    import pathlib
    src = pathlib.Path("core/services/trading_service.py").read_text()
    assert 'status="executed"' not in src
    panel = pathlib.Path("gui/widgets/trading_panel.py").read_text()
    assert "status='executed',\n                                order_id=order.order_id" not in panel
    assert "模拟成交（未真实下单）" in panel
    assert "下单未成功" in panel


def test_mode_sync_failure_raises_and_reverts():
    from core.services.trading_service import TradingService
    from core.trading.trading_mode import TradingMode
    ts = object.__new__(TradingService)
    container = MagicMock()
    container.try_resolve.return_value = None
    ts._service_container = container
    ts._trading_config = {}
    ts._current_mode_context = None
    ts._mode_config = {}
    with pytest.raises(RuntimeError):
        ts.set_mode(TradingMode.LIVE)
    assert ts._current_mode_context is None  # 回退, 不假装实盘
    assert ts.is_live_mode() is False
