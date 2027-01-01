"""Unified A-share transaction CostModel: single source for all backtest engines.

Pure stdlib (no GUI/heavy deps) so it imports headless and its scalars can be
passed into numba njit cores (unified / vectorized / jit / ultra), which mirror
the formulas here exactly:

- commission: 0.025% (万2.5, current mainstream retail rate), min 5 CNY/trade
- stamp tax: 0.05% SELL side only (halved from 0.1% in Aug 2023; buys pay 0)
- transfer fee (过户费): 0.001% (万0.1) both sides
- slippage: 0.1% adverse (buy fills higher, sell fills lower) -- a modelling
  assumption, not a statutory fee; kept at the engines' previous default
- A-share cash equity cannot open shorts: allow_short=False by default.
  Margin/futures-style shorting stays available only when explicitly enabled
  (allow_short=True); margin requirements themselves are NOT modelled.

Fee base is the executed (post-slippage) trade value. Explicit per-call
overrides (legacy commission_pct=... kwargs) still win over these defaults;
see resolve_cost_model().
"""
from __future__ import annotations

from core.bool_parsing import strict_bool

from dataclasses import dataclass, replace
from typing import Any, Dict, Optional, Tuple

__all__ = [
    "CostModel", "FeeBreakdown", "DEFAULT_COST_MODEL", "A_SHARE_COST_MODEL",
    "resolve_cost_model", "stamp_tax_rate_for_date", "STAMP_TAX_CUT_DATE",
]

# A-share stamp tax (sell side): 0.1% before 2023-08-28, halved to
# 0.05% from 2023-08-28 (财政部/税务总局公告2023年第39号). Applying
# today's 0.05% to pre-cut history understates sell costs by 5bp.
STAMP_TAX_CUT_DATE = "2023-08-28"
_STAMP_TAX_PRE_CUT = 0.001
_STAMP_TAX_POST_CUT = 0.0005


def stamp_tax_rate_for_date(trade_date) -> float:
    """Statutory sell-side stamp rate on `trade_date` (date/datetime/
    'YYYY-MM-DD'/'YYYYMMDD'). Unparseable -> post-cut default rate is
    NOT assumed silently by callers that know the date; here it raises
    so a bad date cannot quietly pick the cheaper rate."""
    import datetime as _dt
    if isinstance(trade_date, _dt.datetime):
        d = trade_date.date()
    elif isinstance(trade_date, _dt.date):
        d = trade_date
    else:
        if isinstance(trade_date, float) and trade_date.is_integer():
            trade_date = int(trade_date)
        s = str(trade_date).strip()
        if len(s) == 8 and s.isdigit():
            s = f"{s[:4]}-{s[4:6]}-{s[6:]}"
        d = _dt.date.fromisoformat(s[:10])
    return _STAMP_TAX_PRE_CUT if d.isoformat() < STAMP_TAX_CUT_DATE \
        else _STAMP_TAX_POST_CUT


def _is_real(v) -> bool:
    """真数值(int/float/numpy标量),bool与字符串不强转。"""
    import numbers as _num
    return isinstance(v, _num.Real) and not isinstance(v, bool) \
        and type(v).__name__ != 'bool_'


def _sell_flag(v):
    if not isinstance(v,bool):
        raise ValueError(f'is_sell 须为bool,非法方向不默认免印花税: {v!r}')
    return v


@dataclass(frozen=True)
class FeeBreakdown:
    commission: float = 0.0
    stamp_tax: float = 0.0
    transfer_fee: float = 0.0

    @property
    def total(self) -> float:
        return self.commission + self.stamp_tax + self.transfer_fee


@dataclass(frozen=True)
class CostModel:
    commission_pct: float = 0.00025    # 万2.5
    min_commission: float = 5.0        # CNY per trade
    stamp_tax_pct: float = 0.0005      # 0.05%, sell side only
    slippage_pct: float = 0.001        # 0.1% adverse
    transfer_fee_pct: float = 0.00001  # 万0.1, both sides
    allow_short: bool = False          # A-share cash equity: no short opening
    lot_size: int = 100                # min opening qty (主板100/科创200/北交100; 0/1=off)
    lot_step: int = None               # increment above min (主板100/科创1/北交1); None=lot_size

    def __post_init__(self) -> None:
        object.__setattr__(self, 'allow_short', strict_bool(self.allow_short))
        for name in ("commission_pct", "stamp_tax_pct", "slippage_pct",
                     "transfer_fee_pct"):
            v = getattr(self, name)
            if isinstance(v, bool) or not (0.0 <= float(v) < 1.0):
                raise ValueError(f"{name} must be in [0, 1): {v!r}")
            object.__setattr__(self, name, float(v))
        # NaN comparisons are False, so check finiteness explicitly:
        # CostModel(min_commission=nan) used to be accepted.
        import math
        if isinstance(self.min_commission, bool) or not math.isfinite(float(self.min_commission)) \
                or float(self.min_commission) < 0:
            raise ValueError(f"min_commission must be finite >= 0: {self.min_commission!r}")
        object.__setattr__(self, 'min_commission', float(self.min_commission))
        if isinstance(self.lot_size, bool) or int(self.lot_size) != self.lot_size or int(self.lot_size) < 0:
            raise ValueError(f"lot_size must be a non-negative int: {self.lot_size!r}")
        if self.lot_step is not None and (isinstance(self.lot_step, bool) or int(self.lot_step) != self.lot_step
                                          or int(self.lot_step) < 1):
            raise ValueError(f"lot_step must be a positive int: {self.lot_step!r}")

    # ---- prices / fees -------------------------------------------------
    def execution_price(self, price: float, is_buy: bool) -> float:
        """Slippage is always adverse: buys fill up, sells fill down."""
        import math
        if isinstance(price,bool) or not isinstance(price,(int,float)) or not math.isfinite(float(price)) or float(price) <= 0:
            raise ValueError(f"price must be finite > 0: {price!r}")
        if not isinstance(is_buy,bool):
            raise ValueError(f"is_buy 须为bool,非法方向不默认卖出: {is_buy!r}")
        return price * (1.0 + self.slippage_pct) if is_buy \
            else price * (1.0 - self.slippage_pct)

    def stamp_tax_pct_for(self, trade_date=None) -> float:
        """Stamp rate for a trade date. Historical segmentation applies
        only to the statutory default (0.05%): an explicitly configured
        custom rate is the caller's modelling choice for all dates."""
        if trade_date is None:
            return self.stamp_tax_pct
        try:
            _rate = stamp_tax_rate_for_date(trade_date)
        except Exception:
            # 形似日期但非法(2023-13-01/20231301等)不得静默低税率:
            # 抛错fail-closed;真非日期索引(bar序号等)才用默认率。
            import re as _re
            _s = str(trade_date).strip()
            _date_like = bool(
                _re.match(r'^\d{4}[-/]\d{1,2}[-/]\d{1,2}', _s)
                or _re.match(r'^\d{8}(\.0+)?$', _s)
                or _re.match(r'^\d{4}-\d{2}-\d{2}[T ]', _s))
            if _date_like:
                raise ValueError(f"trade_date形似日期但非法,拒绝静默低税率: {trade_date!r}")
            return self.stamp_tax_pct  # non-date index (bar number etc.)
        if self.stamp_tax_pct != _STAMP_TAX_POST_CUT:
            return self.stamp_tax_pct
        return _rate

    def fees(self, trade_value: float, is_sell: bool,
             trade_date=None) -> FeeBreakdown:
        """Fees on an executed trade value. Stamp tax is sell-only; a
        zero-value (non-)trade pays nothing, not even min commission."""
        import math
        if isinstance(trade_value,bool) or not isinstance(trade_value,(int,float)) or not math.isfinite(float(trade_value)) or float(trade_value) < 0:
            raise ValueError(f"trade_value must be finite >= 0: {trade_value!r}")
        value = float(trade_value)
        if value <= 0:
            return FeeBreakdown()
        return FeeBreakdown(
            commission=max(value * self.commission_pct, self.min_commission),
            stamp_tax=value * self.stamp_tax_pct_for(trade_date) if _sell_flag(is_sell) else 0.0,
            transfer_fee=value * self.transfer_fee_pct,
        )

    def fees_for(self, shares: float, price: float, is_buy: bool,
                 trade_date=None) -> FeeBreakdown:
        """Fees for `shares` at reference `price` (slippage applied first)."""
        if isinstance(shares,bool) or not isinstance(shares,(int,float)) or float(shares) < 0:
            raise ValueError(f"shares must be finite >= 0: {shares!r}")
        value = float(shares) * self.execution_price(price, is_buy)
        return self.fees(value, is_sell=not is_buy, trade_date=trade_date)

    def buy_cost(self, shares: float, price: float) -> float:
        """Total cash out to buy `shares` at reference `price`."""
        if isinstance(shares,bool) or not isinstance(shares,(int,float)) or float(shares) < 0:
            raise ValueError(f"shares must be finite >= 0: {shares!r}")
        value = float(shares) * self.execution_price(price, True)
        return value + self.fees(value, is_sell=False).total

    def sell_proceeds(self, shares: float, price: float) -> float:
        """Net cash in from selling `shares` at reference `price`."""
        if isinstance(shares,bool) or not isinstance(shares,(int,float)) or float(shares) < 0:
            raise ValueError(f"shares must be finite >= 0: {shares!r}")
        value = float(shares) * self.execution_price(price, False)
        return value - self.fees(value, is_sell=True).total

    def cash_delta(self, shares: float, price: float, is_buy: bool) -> float:
        """Signed cash change of a transaction (buy < 0, sell > 0).
        方向非法("false"/垃圾)拒绝,不默认卖出。"""
        if not isinstance(is_buy, bool):
            raise ValueError(f"is_buy 须为bool,非法方向不默认卖出: {is_buy!r}")
        return -self.buy_cost(shares, price) if is_buy \
            else self.sell_proceeds(shares, price)

    def affordable_shares(self, budget: float, price: float) -> float:
        """Fractional shares buyable with `budget` incl. slippage/fees.

        Exact under the min-commission kink: buy_cost(result) == budget
        (when budget exceeds the minimum commission)."""
        import math
        if not _is_real(budget) or not _is_real(price) \
                or not (math.isfinite(float(budget)) and math.isfinite(float(price))):
            return 0.0  # 字符串预算/价格干净拒绝,不强转不崩
        budget, price = float(budget), float(price)
        if budget <= 0 or price <= 0:
            return 0.0
        exec_price = self.execution_price(price, True)
        shares = budget / (exec_price * (1.0 + self.commission_pct
                                         + self.transfer_fee_pct))
        if shares * exec_price * self.commission_pct >= self.min_commission:
            return shares
        if budget <= self.min_commission:
            return 0.0
        return (budget - self.min_commission) / (
            exec_price * (1.0 + self.transfer_fee_pct))

    def round_down_lot(self, shares: float) -> float:
        """Floor an opening quantity to whole lots (odd-lot sells stay legal:
        closing is never rounded). lot_size<=1 disables rounding."""
        import math
        if not _is_real(shares) or not math.isfinite(float(shares)) or float(shares) <= 0:
            return 0.0
        shares = float(shares)
        if self.lot_size <= 1:
            return float(shares)
        if shares < self.lot_size:
            return 0.0
        step = self.lot_step if self.lot_step is not None else self.lot_size
        return float(self.lot_size
                     + math.floor((shares - self.lot_size) / step) * step)

    def affordable_lot_shares(self, budget: float, price: float) -> float:
        return self.round_down_lot(self.affordable_shares(budget, price))

    # ---- short-opening gate --------------------------------------------
    def can_open(self, signal: float, position: float) -> bool:
        """Whether `signal` may open a position from flat. Closing an
        existing position is never gated here."""
        import math
        if not _is_real(signal) or not _is_real(position) \
                or not (math.isfinite(float(signal)) and math.isfinite(float(position))):
            return False  # 字符串信号干净拒绝,不强转不崩
        if float(position) != 0 or float(signal) == 0:
            return False
        return float(signal) > 0 or self.allow_short

    def check_open(self, signal: float, position: float) -> None:
        import math
        if not _is_real(signal) or not _is_real(position) \
                or not math.isfinite(float(signal)) or not math.isfinite(float(position)):
            raise ValueError(f"signal/position must be finite numbers: {signal!r}/{position!r}")
        if float(position) == 0 and float(signal) < 0 and not self.allow_short:
            raise ValueError(
                "A-share cash equity cannot open a short position; "
                "pass allow_short=True only for margin/futures modelling")

    # ---- plumbing --------------------------------------------------------
    def with_overrides(self, **overrides: Any) -> "CostModel":
        clean = {k: v for k, v in overrides.items() if v is not None}
        return replace(self, **clean) if clean else self

    @property
    def effective_lot_step(self) -> float:
        """Increment above the minimum lot (lot_step or lot_size)."""
        return float(self.lot_step if self.lot_step is not None
                     else self.lot_size)

    def as_njit_args(self) -> Tuple[float, float, float, float, float, bool, float, float]:
        """Scalar tuple for njit cores, in signature order:
        (commission_pct, slippage_pct, min_commission, stamp_tax_pct,
         transfer_fee_pct, allow_short, lot_size, lot_step).
        Q29: lot_step was missing, so njit cores rounded STAR
        (200 min / 1-share step) orders down to 200-share multiples."""
        return (self.commission_pct, self.slippage_pct, self.min_commission,
                self.stamp_tax_pct, self.transfer_fee_pct, self.allow_short,
                float(self.lot_size), self.effective_lot_step)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "commission_pct": self.commission_pct,
            "min_commission": self.min_commission,
            "stamp_tax_pct": self.stamp_tax_pct,
            "slippage_pct": self.slippage_pct,
            "transfer_fee_pct": self.transfer_fee_pct,
            "allow_short": self.allow_short,
            "lot_size": self.lot_size,
            "lot_step": self.lot_step,
        }


def stamp_tax_rates_for_dates(dates, base_pct: float):
    """Per-bar stamp rates (numpy float64) for njit cores. `dates` is a
    sequence of date-like values or None (all bars at base_pct). Custom
    base rates ( != statutory 0.05%) are respected for every bar."""
    import math as _math
    import numpy as np
    if not _is_real(base_pct) or not _math.isfinite(float(base_pct)) \
            or not (0.0 <= float(base_pct) < 1.0):
        raise ValueError(f"base_pct须有限且在[0,1): {base_pct!r}")
    base_pct = float(base_pct)
    if dates is None:
        return None
    if isinstance(dates, (str, bytes)):
        # 单个日期字符串逐字符迭代会生成8个假税率,拒绝
        raise ValueError(f"dates须日期序列而非单个字符串: {dates!r}")
    dates = list(dates)
    if base_pct != _STAMP_TAX_POST_CUT:
        return np.full(len(dates), float(base_pct))
    out = np.empty(len(dates), dtype=np.float64)
    for i, d in enumerate(dates):
        # 坏日期抛错,不用base率静默低税;与stamp_tax_pct_for同口径:
        # 形似日期但非法必抛,真非日期索引(bar序号)才用base
        try:
            out[i] = stamp_tax_rate_for_date(d)
        except Exception:
            import re as _re
            _s = str(d).strip()
            _date_like = bool(
                _re.match(r'^\d{4}[-/]\d{1,2}[-/]\d{1,2}', _s)
                or _re.match(r'^\d{8}(\.0+)?$', _s)
                or _re.match(r'^\d{4}-\d{2}-\d{2}[T ]', _s)
                or _re.match(r'^\d{4}-\d{1,2}$', _s))
            if _date_like or d is None:
                raise ValueError(f"trade_date形似日期但非法,拒绝静默base税率: {d!r}")
            out[i] = float(base_pct)  # non-date index (bar number etc.)
    return out


def lot_for_code(code) -> tuple:
    """(lot_size, lot_step) by board: STAR 200/1, Beijing 100/1, else 100/100.
    严格解析:垃圾字符串抽数字冒充科创/北交拒绝;合法形态=6位数字,
    可带SH/SZ/BJ前缀或.后缀(前后缀须一致)。"""
    import re as _re
    if isinstance(code, bool):
        raise ValueError(f"code非法: {code!r}")
    if isinstance(code, float) and code.is_integer():
        code = int(code)
    if isinstance(code, int):
        if not (0 <= code <= 999999):
            raise ValueError(f"code非法: {code!r}")
        digits = f"{code:06d}"
    else:
        _s = str(code or "").strip().upper()
        _m = _re.fullmatch(r'(?:(SH|SZ|BJ))?(\d{6})(?:\.(SH|SZ|BJ))?', _s)
        if not _m or (_m.group(1) and _m.group(3) and _m.group(1) != _m.group(3)):
            raise ValueError(f"code非法拒绝抽数字猜板块: {code!r}")
        digits = _m.group(2)
        _explicit = _m.group(1) or _m.group(3)
        if _explicit:
            # 号段推断市场与显式前缀/后缀冲突拒绝(000001.SH/688001.SZ
            # 不得按号段静默取整手规则);未知号段以显式市场为准
            _inferred = None
            if digits.startswith(("600", "601", "603", "605", "688", "689",
                                  "900", "50", "51", "52", "56", "58")):
                _inferred = "SH"
            elif digits.startswith(("920", "43", "83", "87", "88")) \
                    or digits[0] in "48":
                _inferred = "BJ"
            elif digits.startswith(("000", "001", "002", "003", "300",
                                    "301", "200", "15", "16", "18")):
                _inferred = "SZ"
            if _inferred is not None and _inferred != _explicit:
                raise ValueError(
                    f"code市场{_explicit}与号段{digits}推断{_inferred}冲突: {code!r}")
    if digits.startswith(("688", "689")):
        return 200, 1
    if digits.startswith("920") or digits[0] in "48":
        return 100, 1
    return 100, 100


DEFAULT_COST_MODEL = CostModel()
A_SHARE_COST_MODEL = DEFAULT_COST_MODEL


def resolve_cost_model(cost_model: Optional[CostModel] = None,
                       **overrides: Any) -> CostModel:
    """Engine entry-point helper: explicit model and/or legacy fee kwargs
    (None = not supplied) resolve to one CostModel; defaults otherwise."""
    base = cost_model if cost_model is not None else DEFAULT_COST_MODEL
    return base.with_overrides(**overrides)
