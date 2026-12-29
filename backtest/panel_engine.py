"""Panel (matrix) batch backtest engine — R7.

Why: the unified/vectorized engines are single-symbol loops; the
tradeability mask was built with a per-bar Python loop. This module adds
the missing batch path WITHOUT relaxing any gate:

- Gate masks (limit-up/down, suspension, missing prev_close, unknown
  code fail-closed) are computed vectorized over the whole (T, N) panel,
  mirroring core.quant_rules.tradeability semantics bar-for-bar
  (verified against the scalar implementation in tests).
- Execution price and mark price are separate columns: signal formed at
  close t executes at open t+1, equity marks at close t+1. The legacy
  engines only had one price column (t+1 close execution).
- T+1, lot rounding, full CostModel fees (min commission, sell-only
  stamp tax, transfer fee, adverse slippage capped at limit prices),
  pending-signal carry when a gate blocks the desired transition.
- Corporate actions can be booked natively on raw prices: cash dividend
  and bonus/capitalisation shares credited to overnight holders on the
  ex-date (before that day's execution), for cross-checking adjusted
  price equity curves.

Backtest output is research only; not usable for capital decisions.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Sequence

import numpy as np
from numba import njit, prange

from core.cost_model import DEFAULT_COST_MODEL, CostModel, lot_for_code
from core.quant_rules import infer_market, price_limit_pct


def _tick_half_up(v: np.ndarray) -> np.ndarray:
    """0.01 tick, half-up, vectorized mirror of quant_rules.limit_prices."""
    return np.floor(v * 100.0 + 0.5 + 1e-9) / 100.0


@dataclass
class PanelMasks:
    can_buy: np.ndarray    # (T, N) bool
    can_sell: np.ndarray   # (T, N) bool
    limit_up: np.ndarray   # (T, N) float, NaN where unknown
    limit_down: np.ndarray


def build_gate_masks(codes: Sequence[str], exec_price: np.ndarray,
                     prev_close: Optional[np.ndarray] = None,
                     volume: Optional[np.ndarray] = None,
                     tradestatus: Optional[np.ndarray] = None,
                     is_st: Optional[np.ndarray] = None,
                     prev_is_shifted_close: bool = False) -> PanelMasks:
    """Vectorized mirror of quant_rules.tradeability over a panel.

    exec_price is the price the gate judges (the execution/open price).
    prev_close=None means "previous bar's exec_price column is NOT a
    substitute" — callers pass the real previous close matrix; when the
    matrix is absent entirely every bar is fail-closed, exactly like a
    missing prev_close in the scalar path. To use yesterday's close,
    pass it explicitly (shifted close matrix).
    """
    price = np.asarray(exec_price, dtype=np.float64)
    if price.ndim != 2:
        raise ValueError("exec_price must be a (T, N) panel")
    t_bars, n = price.shape
    if len(codes) != n:
        raise ValueError("codes length must match panel columns")

    pct = np.full(n, np.nan)
    known = np.zeros(n, dtype=bool)
    for j, code in enumerate(codes):
        if infer_market(code) is None:
            continue
        known[j] = True
        # ST narrows only the main board; per-bar ST handled below via
        # two pct vectors (st / non-st) chosen per bar.
        p = price_limit_pct(code, False)
        pct[j] = np.nan if p is None else p
    pct_st = np.full(n, np.nan)
    for j, code in enumerate(codes):
        if known[j]:
            p = price_limit_pct(code, True)
            pct_st[j] = np.nan if p is None else p

    st = (np.zeros((1, 1), dtype=bool) if is_st is None
          else np.asarray(is_st, dtype=bool))
    prev = (np.full((t_bars, n), np.nan) if prev_close is None
            else np.asarray(prev_close, dtype=np.float64))
    vol = (np.zeros((1, 1)) if volume is None
           else np.asarray(volume, dtype=np.float64))
    # NaN volume suspends only when the column has any finite values
    # (all-NaN column = unknown upstream, scalar path passes None).
    has_vol = np.isfinite(vol).any(axis=0) if volume is not None \
        else np.zeros(n, dtype=bool)
    ts = (np.zeros((1, 1)) if tradestatus is None
          else np.asarray(tradestatus, dtype=np.float64))
    can_buy = np.zeros((t_bars, n), dtype=bool)
    can_sell = np.zeros((t_bars, n), dtype=bool)
    limit_up = np.full((t_bars, n), np.nan)
    limit_down = np.full((t_bars, n), np.nan)
    _masks_njit(np.ascontiguousarray(price), np.ascontiguousarray(prev),
                np.ascontiguousarray(vol), np.ascontiguousarray(ts),
                np.ascontiguousarray(st), pct, pct_st, known, has_vol,
                tradestatus is not None, is_st is not None,
                prev_is_shifted_close,
                can_buy, can_sell, limit_up, limit_down)
    return PanelMasks(can_buy=can_buy, can_sell=can_sell,
                      limit_up=limit_up, limit_down=limit_down)


@njit(cache=True, parallel=True)  # no fastmath: NaN checks are load-bearing
def _masks_njit(price, prev, vol, ts, st, pct, pct_st, known, has_vol, has_ts, has_st, prev_shifted,
                can_buy, can_sell, limit_up, limit_down):
    """Single-pass parallel gate masks; semantics identical to the
    scalar quant_rules.tradeability (test-mirrored). The pure-numpy
    version allocated ~15 full-panel temporaries and dominated the
    5325-symbol benchmark."""
    t_bars = price.shape[0]
    n = price.shape[1]
    for j in prange(n):
        if not known[j]:
            continue
        for i in range(t_bars):
            p = price[i, j]
            pv = prev[i - 1, j] if (prev_shifted and i > 0) else \
                (np.nan if prev_shifted else prev[i, j])
            if not (pv == pv and pv > 0.0 and pv != np.inf):
                continue
            pc = pct_st[j] if (has_st and st[i, j]) else pct[j]
            up = np.floor(pv * (1.0 + pc) * 100.0 + 0.5 + 1e-9) / 100.0
            down = np.floor(pv * (1.0 - pc) * 100.0 + 0.5 + 1e-9) / 100.0
            limit_up[i, j] = up
            limit_down[i, j] = down
            if not (p == p and p > 0.0 and p != np.inf):
                continue
            tsv = ts[i, j] if has_ts else np.nan
            if tsv == tsv and tsv == 0.0:
                continue
            if has_vol[j]:
                vv = vol[i, j]
                if not (vv == vv and vv > 0.0 and vv != np.inf):
                    continue
            can_buy[i, j] = not (p >= up - 1e-9)
            can_sell[i, j] = not (p <= down + 1e-9)


@njit(cache=True, parallel=True)  # no fastmath: NaN checks are load-bearing
def _panel_core(exec_price, mark_price, signals, can_buy, can_sell,
                limit_up, limit_down, cash_div, bonus_ratio,
                lot_size, lot_step, initial_capital, position_size,
                commission_pct, slippage_pct, min_commission,
                stamp_tax_pct, transfer_fee_pct, allow_short,
                equity, positions, trade_count, fees_paid, div_received):
    t_bars = exec_price.shape[0]
    n = exec_price.shape[1]
    for j in prange(n):
        cash = initial_capital
        pos = 0.0
        buy_bar = -1
        pending = 0.0
        trades = 0
        fees = 0.0
        divs = 0.0
        ls = lot_size[j]
        lstep = lot_step[j]
        for i in range(t_bars):
            # Corporate actions: overnight holders only. Credited before
            # today's execution, so buying on the ex-date earns nothing.
            if pos != 0.0:
                cd = cash_div[i, j]
                if cd != 0.0:
                    amt = pos * cd
                    cash += amt
                    divs += amt
                br = bonus_ratio[i, j]
                if br != 0.0:
                    pos = pos * (1.0 + br)
            signal = signals[i - 1, j] if i > 0 else 0.0
            if signal == 0.0 and pending != 0.0:
                signal = pending
            elif signal != 0.0:
                pending = 0.0
            price = exec_price[i, j]
            unaffordable = False
            if signal == 1.0 and pos == 0.0 and can_buy[i, j]:
                ep = price * (1.0 + slippage_pct)
                lu = limit_up[i, j]
                if lu == lu and ep > lu:
                    ep = lu
                budget = cash * position_size
                shares = budget / (ep * (1.0 + commission_pct + transfer_fee_pct))
                if shares * ep * commission_pct < min_commission:
                    shares = (budget - min_commission) / (ep * (1.0 + transfer_fee_pct)) \
                        if budget > min_commission else 0.0
                if ls > 1.0:
                    shares = (ls + np.floor((shares - ls) / lstep) * lstep) \
                        if shares >= ls else 0.0
                if shares <= 0.0:
                    unaffordable = True
                else:
                    value = shares * ep
                    fee = max(value * commission_pct, min_commission) \
                        + value * transfer_fee_pct
                    pos = shares
                    cash -= value + fee
                    fees += fee
                    buy_bar = i
                    trades += 1
            elif signal == -1.0 and pos > 0.0 and can_sell[i, j] and i > buy_bar:
                ep = price * (1.0 - slippage_pct)
                ld = limit_down[i, j]
                if ld == ld and ep < ld:
                    ep = ld
                value = pos * ep
                fee = max(value * commission_pct, min_commission) \
                    + value * (stamp_tax_pct + transfer_fee_pct)
                cash += value - fee
                fees += fee
                pos = 0.0
                trades += 1
            elif signal == -1.0 and pos == 0.0 and can_sell[i, j] and allow_short:
                ep = price * (1.0 - slippage_pct)
                ld = limit_down[i, j]
                if ld == ld and ep < ld:
                    ep = ld
                budget = cash * position_size
                shares = budget / (ep * (1.0 + commission_pct + stamp_tax_pct
                                         + transfer_fee_pct))
                if shares * ep * commission_pct < min_commission:
                    shares = (budget - min_commission) / (
                        ep * (1.0 + stamp_tax_pct + transfer_fee_pct)) \
                        if budget > min_commission else 0.0
                if ls > 1.0:
                    shares = (ls + np.floor((shares - ls) / lstep) * lstep) \
                        if shares >= ls else 0.0
                if shares <= 0.0:
                    unaffordable = True
                else:
                    value = shares * ep
                    fee = max(value * commission_pct, min_commission) \
                        + value * (stamp_tax_pct + transfer_fee_pct)
                    pos = -shares
                    cash += value - fee
                    fees += fee
                    buy_bar = i
                    trades += 1
            elif signal == 1.0 and pos < 0.0 and can_buy[i, j] and i > buy_bar:
                ep = price * (1.0 + slippage_pct)
                lu = limit_up[i, j]
                if lu == lu and ep > lu:
                    ep = lu
                value = -pos * ep
                fee = max(value * commission_pct, min_commission) \
                    + value * transfer_fee_pct
                cash -= value + fee
                fees += fee
                pos = 0.0
                trades += 1
            if signal != 0.0 and ((pos > 0.0 and signal == -1.0)
                                  or (pos < 0.0 and signal == 1.0)
                                  or (pos == 0.0 and signal != 0.0)):
                if not unaffordable and not (pos == 0.0 and signal == -1.0
                                             and not allow_short):
                    pending = signal
            positions[i, j] = pos
            mp = mark_price[i, j]
            equity[i, j] = cash + (pos * mp if mp == mp else 0.0)
        trade_count[j] = trades
        fees_paid[j] = fees
        div_received[j] = divs


@dataclass
class PanelResult:
    equity: np.ndarray        # (T, N)
    positions: np.ndarray     # (T, N)
    trade_count: np.ndarray   # (N,)
    fees_paid: np.ndarray     # (N,)
    div_received: np.ndarray  # (N,)
    codes: list

    @property
    def final_equity(self) -> np.ndarray:
        return self.equity[-1] if len(self.equity) else np.zeros(len(self.codes))

    def performance(self, initial_capital: float) -> dict:
        """Vectorized end-of-period performance over the panel."""
        eq = self.equity
        if eq.size == 0:
            return {"final_equity": np.zeros(len(self.codes)),
                    "total_return": np.zeros(len(self.codes)),
                    "max_drawdown": np.zeros(len(self.codes)),
                    "trade_count": self.trade_count}
        max_dd = np.zeros(eq.shape[1])
        _max_drawdown_njit(np.ascontiguousarray(eq), max_dd)
        return {
            "final_equity": eq[-1].copy(),
            "total_return": eq[-1] / initial_capital - 1.0,
            "max_drawdown": max_dd,
            "trade_count": self.trade_count.copy(),
            "fees_paid": self.fees_paid.copy(),
            "div_received": self.div_received.copy(),
        }


def run_panel_backtest(codes: Sequence[str], open_price: np.ndarray,
                       close_price: np.ndarray, signals: np.ndarray,
                       prev_close: Optional[np.ndarray] = None,
                       volume: Optional[np.ndarray] = None,
                       tradestatus: Optional[np.ndarray] = None,
                       is_st: Optional[np.ndarray] = None,
                       cash_div: Optional[np.ndarray] = None,
                       bonus_ratio: Optional[np.ndarray] = None,
                       initial_capital: float = 100_000.0,
                       position_size: float = 1.0,
                       cost_model: Optional[CostModel] = None) -> PanelResult:
    """Batch backtest: signal at close t -> execute open t+1 -> mark close.

    prev_close defaults to yesterday's close matrix (first row NaN =
    fail-closed, no trade on bar 0 — there is no prior signal anyway).
    """
    open_price = np.ascontiguousarray(open_price, dtype=np.float64)
    close_price = np.ascontiguousarray(close_price, dtype=np.float64)
    signals = np.ascontiguousarray(signals, dtype=np.float64)
    if open_price.shape != close_price.shape or open_price.shape != signals.shape:
        raise ValueError("open/close/signals panels must share shape")
    t_bars, n = open_price.shape
    shifted = prev_close is None
    masks = build_gate_masks(codes, open_price,
                             prev_close=close_price if shifted else prev_close,
                             volume=volume, tradestatus=tradestatus,
                             is_st=is_st, prev_is_shifted_close=shifted)
    cm = cost_model or DEFAULT_COST_MODEL
    lot = np.array([lot_for_code(c) for c in codes], dtype=np.float64)
    if cm.lot_size <= 1:  # explicit cost model disables lot rounding
        lot[:, 0] = float(cm.lot_size)
        lot[:, 1] = cm.effective_lot_step
    zeros = np.zeros((t_bars, n))
    equity = np.empty((t_bars, n))
    positions = np.empty((t_bars, n))
    trade_count = np.zeros(n, dtype=np.int64)
    fees_paid = np.zeros(n)
    div_received = np.zeros(n)
    _panel_core(
        open_price, close_price, signals,
        np.ascontiguousarray(masks.can_buy), np.ascontiguousarray(masks.can_sell),
        np.ascontiguousarray(masks.limit_up), np.ascontiguousarray(masks.limit_down),
        np.ascontiguousarray(cash_div if cash_div is not None else zeros, dtype=np.float64),
        np.ascontiguousarray(bonus_ratio if bonus_ratio is not None else zeros, dtype=np.float64),
        np.ascontiguousarray(lot[:, 0]), np.ascontiguousarray(lot[:, 1]),
        float(initial_capital), float(position_size),
        cm.commission_pct, cm.slippage_pct, cm.min_commission,
        cm.stamp_tax_pct, cm.transfer_fee_pct, cm.allow_short,
        equity, positions, trade_count, fees_paid, div_received)
    return PanelResult(equity=equity, positions=positions,
                       trade_count=trade_count, fees_paid=fees_paid,
                       div_received=div_received, codes=list(codes))


@njit(cache=True, parallel=True)  # no fastmath: NaN checks are load-bearing
def _ema_cross_signals(close, fast, slow, signals):
    t_bars = close.shape[0]
    n = close.shape[1]
    af = 2.0 / (fast + 1.0)
    asl = 2.0 / (slow + 1.0)
    for j in prange(n):
        ef = close[0, j]
        es = close[0, j]
        prev_diff = 0.0
        for i in range(t_bars):
            c = close[i, j]
            if c == c and c > 0.0:
                if i > 0:
                    ef = af * c + (1.0 - af) * ef
                    es = asl * c + (1.0 - asl) * es
                diff = ef - es
                if i >= slow:
                    if prev_diff <= 0.0 and diff > 0.0:
                        signals[i, j] = 1.0
                    elif prev_diff >= 0.0 and diff < 0.0:
                        signals[i, j] = -1.0
                prev_diff = diff


def ema_cross_signals(close: np.ndarray, fast: int = 12,
                      slow: int = 26) -> np.ndarray:
    """Strict EMA crossover signals at close, panel-vectorized.

    Warmup: no signals before bar `slow`. NaN closes carry the EMA
    state forward without emitting a signal that bar.
    """
    close = np.ascontiguousarray(close, dtype=np.float64)
    signals = np.zeros_like(close)
    if close.size:
        _ema_cross_signals(close, int(fast), int(slow), signals)
    return signals


def dividend_cross_check(codes, open_price, close_price, signals,
                         cash_div, bonus_ratio, adj_factor,
                         initial_capital: float = 100_000.0,
                         cost_model: Optional[CostModel] = None) -> dict:
    """Raw-price + native dividend booking vs adjusted-price equity.

    adj_factor is the HFQ factor matrix (raw * factor = adjusted).
    The adjusted run scales open/close/prev_close by the factor; lot
    rounding and min commission then apply to adjusted prices, which is
    an approximation — the reported difference therefore bundles the
    corporate-action accounting gap with that approximation, and the
    caller must read it as a reconciliation tolerance, not an error.
    """
    raw = run_panel_backtest(codes, open_price, close_price, signals,
                             cash_div=cash_div, bonus_ratio=bonus_ratio,
                             initial_capital=initial_capital,
                             cost_model=cost_model)
    f = np.asarray(adj_factor, dtype=np.float64)
    adj = run_panel_backtest(codes, open_price * f, close_price * f, signals,
                             initial_capital=initial_capital,
                             cost_model=cost_model)
    with np.errstate(invalid="ignore", divide="ignore"):
        rel = np.where(raw.final_equity != 0,
                       (adj.final_equity - raw.final_equity)
                       / np.abs(raw.final_equity), np.nan)
    return {
        "raw_final_equity": raw.final_equity,
        "adj_final_equity": adj.final_equity,
        "rel_diff": rel,
        "raw_trade_count": raw.trade_count,
        "adj_trade_count": adj.trade_count,
        "div_received": raw.div_received,
        "note": "adjusted run lot/min-commission are approximate; "
                "diff is a reconciliation tolerance, not proof of error",
    }


@njit(cache=True, parallel=True)
def _max_drawdown_njit(eq, out):
    for j in prange(eq.shape[1]):
        peak = eq[0, j]
        worst = 0.0
        for i in range(eq.shape[0]):
            v = eq[i, j]
            if v > peak:
                peak = v
            if peak > 0.0:
                dd = (peak - v) / peak
                if dd > worst:
                    worst = dd
        out[j] = worst
