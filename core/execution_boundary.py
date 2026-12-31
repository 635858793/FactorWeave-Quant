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
        import math as _m
        if isinstance(self.quantity,bool) or not isinstance(self.quantity,(int,float)) or not _m.isfinite(self.quantity) or not (self.quantity > 0):
            raise ValueError(f"quantity must be finite > 0: {self.quantity!r}")
        if self.price is not None and (isinstance(self.price,bool) or not isinstance(self.price,(int,float)) or not _m.isfinite(self.price) or self.price <= 0):
            raise ValueError(f"price must be finite > 0: {self.price!r}")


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
    # 批次4: 显式真实券商身份也只说明通道存在, 无单号回执前不称 SUBMITTED
    return ExecutionStatus.NOT_SUBMITTED


def _raise_qty(order):
    raise ValueError(f"order_quantity缺失/非法拒绝编造1: {getattr(order,'order_quantity',None)!r}")


def receipt_for_result(order, result) -> ExecutionReceipt:
    """批次4 生产接线: legacy ExecutionResult → ExecutionReceipt。

    判据 fail-closed: simulated 标记/SIM- 单号 → SIMULATED; SUCCESS 且
    有真实单号 → SUBMITTED; REJECTED/FAILED → REJECTED; 其余
    (PENDING/TIMEOUT/UNKNOWN/无单号 SUCCESS) → NOT_SUBMITTED,
    UI 不得渲染为已成交/已提交券商。
    """
    intent = OrderIntent(
        symbol=str(getattr(order, "stock_code", "") or "unknown"),
        side=("sell" if str(getattr(getattr(order, "order_type", None),
                                     "value", "")).lower() in ("sell", "short")
              else "buy"),
        quantity=float(getattr(order, "order_quantity", 0) or 0) or _raise_qty(order),
        price=(float(order.order_price)
               if getattr(order, "order_price", None) else None),
        source=str(getattr(order, "strategy_id", "order_service")),
        client_order_id=(getattr(order, "client_order_id", None)
                         or (getattr(order, "metadata", None) or {}).get(
                             "client_order_id")),
    )
    status_value = str(getattr(getattr(result, "status", None), "value", "") or "")
    exchange_id = getattr(result, "exchange_order_id", None)
    simulated = (getattr(result, "simulated", False) is True
                 or status_value == "simulated"
                 or (isinstance(exchange_id, str)
                     and exchange_id.startswith("SIM-")))
    if simulated:
        status = ExecutionStatus.SIMULATED
    elif status_value == "success" and exchange_id and str(exchange_id) != "0":
        status = ExecutionStatus.SUBMITTED
    elif status_value in ("rejected", "failed"):
        status = ExecutionStatus.REJECTED
    else:
        status = ExecutionStatus.NOT_SUBMITTED
    return ExecutionReceipt(
        status=status, intent=intent,
        message=str(getattr(result, "message", "") or ""),
        exchange_order_id=(str(exchange_id)
                           if status is ExecutionStatus.SUBMITTED else None),
        gateway="order_executor")
