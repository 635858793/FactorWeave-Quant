"""Research / execution hard boundary (R7).

Research side (features, signals, backtests) produces OrderIntent.
Execution side is the ONLY place an intent can become a real order,
through an ExecutionGateway. Every gateway must classify itself:

- NOT_SUBMITTED: local bookkeeping only, nothing reached a broker.
- SIMULATED: mock/paper interface, fills are fabricated by design.
- SUBMITTED: a real broker accepted the order (exchange order id).
- REJECTED: a real broker / risk gate refused it.

UI and API layers must render the receipt status verbatim; showing
"买入成功" for NOT_SUBMITTED/SIMULATED is a fake-success bug. Factor
currently has no verified live broker channel: the default gateway is
local bookkeeping and says so.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional, Protocol


class ExecutionStatus(Enum):
    NOT_SUBMITTED = "not_submitted"   # 本地记账，未真实下单
    SIMULATED = "simulated"           # 模拟接口，未真实下单
    SUBMITTED = "submitted"           # 券商已受理
    REJECTED = "rejected"

    @property
    def is_real_fill(self) -> bool:
        return self is ExecutionStatus.SUBMITTED

    @property
    def user_label(self) -> str:
        return {
            ExecutionStatus.NOT_SUBMITTED: "本地记账（未真实下单）",
            ExecutionStatus.SIMULATED: "模拟成交（未真实下单）",
            ExecutionStatus.SUBMITTED: "已提交券商",
            ExecutionStatus.REJECTED: "已拒绝",
        }[self]


@dataclass(frozen=True)
class OrderIntent:
    """Research-side output. Carries no broker/session state."""
    symbol: str
    side: str                 # 'buy' / 'sell'
    quantity: float
    price: Optional[float] = None
    source: str = "research"  # strategy/signal origin, for audit
    client_order_id: Optional[str] = None

    def __post_init__(self):
        if self.side not in ("buy", "sell"):
            raise ValueError(f"side must be buy/sell: {self.side!r}")
        if not (self.quantity > 0):
            raise ValueError(f"quantity must be > 0: {self.quantity!r}")


@dataclass(frozen=True)
class ExecutionReceipt:
    status: ExecutionStatus
    intent: OrderIntent
    message: str = ""
    exchange_order_id: Optional[str] = None
    gateway: str = ""

    def __post_init__(self):
        if self.status is ExecutionStatus.SUBMITTED and not self.exchange_order_id:
            raise ValueError(
                "SUBMITTED receipt requires an exchange_order_id; "
                "without broker evidence the status is NOT_SUBMITTED/SIMULATED")

    @property
    def user_label(self) -> str:
        return self.status.user_label


class ExecutionGateway(Protocol):
    """Execution-side contract. Implementations live behind this seam;
    research code must not import broker interfaces directly."""

    name: str
    is_simulated: bool

    def submit(self, intent: OrderIntent) -> ExecutionReceipt:
        ...


@dataclass
class LocalBookkeepingGateway:
    """Default gateway: records intent locally, submits nothing."""
    name: str = "local_bookkeeping"
    is_simulated: bool = False
    _recorded: list = field(default_factory=list)

    def submit(self, intent: OrderIntent) -> ExecutionReceipt:
        self._recorded.append(intent)
        return ExecutionReceipt(
            status=ExecutionStatus.NOT_SUBMITTED, intent=intent,
            message="未接入真实券商通道，仅本地记账，未真实下单",
            gateway=self.name)


def classify_interface(interface) -> ExecutionStatus:
    """Classify a legacy trading interface object honestly.

    Mock-marked interfaces and interfaces whose SDK is missing (they
    silently simulate connect/login/submit) are SIMULATED, never
    SUBMITTED. Unknown objects default to NOT_SUBMITTED (fail-closed:
    no evidence of a real channel = do not claim one)."""
    if interface is None:
        return ExecutionStatus.NOT_SUBMITTED
    if getattr(interface, "_is_mock_interface", False):
        return ExecutionStatus.SIMULATED
    if getattr(interface, "is_simulated", False):
        return ExecutionStatus.SIMULATED
    if getattr(interface, "_simulation_mode", False):
        return ExecutionStatus.SIMULATED
    return ExecutionStatus.NOT_SUBMITTED
