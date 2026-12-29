"""R7 research/execution boundary: no fake fills, honest labels."""
import pytest

from core.execution_boundary import (ExecutionReceipt, ExecutionStatus,
                                     LocalBookkeepingGateway, OrderIntent,
                                     classify_interface)


def test_local_gateway_never_claims_fill():
    gw = LocalBookkeepingGateway()
    r = gw.submit(OrderIntent("600519", "buy", 100, 1500.0))
    assert r.status is ExecutionStatus.NOT_SUBMITTED
    assert not r.status.is_real_fill
    assert "未真实下单" in r.user_label
    assert r.exchange_order_id is None


def test_submitted_requires_exchange_order_id():
    intent = OrderIntent("600519", "buy", 100)
    with pytest.raises(ValueError):
        ExecutionReceipt(ExecutionStatus.SUBMITTED, intent)
    ok = ExecutionReceipt(ExecutionStatus.SUBMITTED, intent,
                          exchange_order_id="X123")
    assert ok.status.is_real_fill


def test_classify_interface_fail_closed():
    assert classify_interface(None) is ExecutionStatus.NOT_SUBMITTED
    assert classify_interface(object()) is ExecutionStatus.NOT_SUBMITTED

    class Mock:
        _is_mock_interface = True
    assert classify_interface(Mock()) is ExecutionStatus.SIMULATED

    class Sim:
        _simulation_mode = True
    assert classify_interface(Sim()) is ExecutionStatus.SIMULATED


def test_xtp_pro_without_sdk_is_marked_simulated():
    from core.trading.interfaces.xtp_pro_trading_interface import \
        XTPProTradingInterface
    iface = XTPProTradingInterface(account_id="test")
    # SDK absent in this env -> connect simulates; must be marked
    assert iface.connect() is True
    assert classify_interface(iface) is ExecutionStatus.SIMULATED


def test_intent_validation():
    with pytest.raises(ValueError):
        OrderIntent("600519", "hold", 100)
    with pytest.raises(ValueError):
        OrderIntent("600519", "buy", 0)
