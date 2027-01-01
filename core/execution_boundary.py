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
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError(f"symbol must be non-empty: {self.symbol!r}")
        object.__setattr__(self, 'symbol', self.symbol.strip())
        if self.side not in ("buy", "sell"):
            raise ValueError(f"side must be buy/sell: {self.side!r}")
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError(f"source must be non-empty str: {self.source!r}")
        import math as _m
        if isinstance(self.quantity,bool) or not isinstance(self.quantity,(int,float)) or not _m.isfinite(self.quantity) or not (self.quantity > 0):
            raise ValueError(f"quantity must be finite > 0: {self.quantity!r}")
        if float(self.quantity) != int(self.quantity):
            raise ValueError(f"quantity must be integral shares: {self.quantity!r}")
        if self.price is not None and (isinstance(self.price,bool) or not isinstance(self.price,(int,float)) or not _m.isfinite(self.price) or self.price <= 0):
            raise ValueError(f"price must be finite > 0: {self.price!r}")
        if self.client_order_id is not None and (
                not isinstance(self.client_order_id, str)
                or not self.client_order_id.strip()):
            raise ValueError(
                f"client_order_id must be non-empty str or None: {self.client_order_id!r}")
        if isinstance(self.client_order_id, str):
            object.__setattr__(self, 'client_order_id', self.client_order_id.strip())


@dataclass(frozen=True)
class ExecutionReceipt:
    status: ExecutionStatus
    intent: OrderIntent
    message: str = ""
    exchange_order_id: Optional[str] = None
    gateway: str = ""

    def __post_init__(self):
        if not isinstance(self.status, ExecutionStatus):
            raise ValueError(f"status must be ExecutionStatus enum: {self.status!r}")
        if not isinstance(self.intent, OrderIntent):
            raise ValueError(f"intent must be OrderIntent: {self.intent!r}")
        if self.status is ExecutionStatus.SUBMITTED and (
                not isinstance(self.exchange_order_id, str)
                or not self.exchange_order_id.strip()):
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
        if not isinstance(intent, OrderIntent):
            raise ValueError(f"intent must be OrderIntent: {intent!r}")
        self._recorded.append(intent)
        if len(self._recorded) > 10000:
            del self._recorded[:-10000]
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
    from core.bool_parsing import strict_bool as _sb_eb
    if _sb_eb(getattr(interface, "_is_mock_interface", False)):
        return ExecutionStatus.SIMULATED
    if _sb_eb(getattr(interface, "is_simulated", False)):
        return ExecutionStatus.SIMULATED
    if _sb_eb(getattr(interface, "_simulation_mode", False)):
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
    _id_vals = [getattr(order, _k, None)
                for _k in ("stock_code", "symbol", "code", "ts_code")]
    _id_vals = [v for v in _id_vals if v is not None and str(v).strip() != ""]
    if not _id_vals or not all(isinstance(v, str) for v in _id_vals):
        raise ValueError(f"order身份缺失/类型非法拒绝编造unknown: {_id_vals!r}")
    from core.symbol_identity import identity_conflict as _ic_eb
    if _ic_eb(_id_vals):
        raise ValueError(f"order身份列冲突拒绝串号: {_id_vals!r}")
    _sym = _id_vals[0]
    _ot = getattr(order, "order_type", None)
    _otv = str(getattr(_ot, "value", _ot) or "").strip().lower()
    if _otv in ("sell", "short", "close_long"):
        _side = "sell"
    elif _otv in ("buy", "long", "close_short"):
        _side = "buy"
    else:
        raise ValueError(f"order_type未知拒绝默认buy错向: {_ot!r}")
    _qty = getattr(order, "order_quantity", None)
    if isinstance(_qty, bool) or not isinstance(_qty, (int, float)):
        _raise_qty(order)
    _px = getattr(order, "order_price", None)
    if _px is not None and (isinstance(_px, bool) or not isinstance(_px, (int, float))):
        raise ValueError(f"order_price类型非法拒绝强转: {_px!r}")
    _strategy_id = getattr(order, "strategy_id", None)
    _source = (str(_strategy_id).strip()
               if _strategy_id is not None and str(_strategy_id).strip()
               else "order_service")
    _coid = getattr(order, "client_order_id", None)
    if _coid is None:
        _md_eb = getattr(order, "metadata", None)
        _coid = _md_eb.get("client_order_id") if isinstance(_md_eb, dict) else None
    if _coid is not None and (not isinstance(_coid, str) or not _coid.strip()):
        raise ValueError(f"client_order_id类型非法: {_coid!r}")
    intent = OrderIntent(
        symbol=_sym.strip(),
        side=_side,
        quantity=float(_qty) or _raise_qty(order),
        price=(float(_px) if _px else None),
        source=_source,
        client_order_id=_coid.strip() if isinstance(_coid, str) else None,
    )
    status_value = str(getattr(getattr(result, "status", None), "value", "") or "").strip().lower()
    exchange_id = getattr(result, "exchange_order_id", None)
    from core.bool_parsing import strict_bool as _sb170
    _details = getattr(result, "details", None) or {}
    simulated = (_sb170(getattr(result, "simulated", False))
                 or (isinstance(_details, dict) and _sb170(_details.get("simulated")))
                 or status_value == "simulated"
                 or (isinstance(exchange_id, str)
                     and exchange_id.strip().upper().startswith(("SIM-", "MOCK-", "PAPER-", "SIM_", "MOCK_", "PAPER_"))))
    from core.trading.trading_types import is_valid_exchange_order_id as _valid_id
    if simulated:
        status = ExecutionStatus.SIMULATED
    elif status_value == "success" and _valid_id(exchange_id):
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
