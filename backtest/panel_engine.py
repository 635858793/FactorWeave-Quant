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

from core.cost_model import (DEFAULT_COST_MODEL, CostModel, lot_for_code,
                             stamp_tax_rates_for_dates)
from core.quant_rules import infer_market, price_limit_pct


def _tick_half_up(v: np.ndarray) -> np.ndarray:
    """0.01 tick, half-up, vectorized mirror of quant_rules.limit_prices."""
    return np.floor(v * 100.0 + 0.5 + 1e-9) / 100.0


def _canonical_code_key(code):
    """别名规范化键:600519/600519.SH/SH600519 同键;000001.SH 与
    000001.SZ 不同市场不同键;未知代码整串大写。"""
    from core.symbol_identity import parse_symbol
    market, bare = parse_symbol(code)
    if not bare or market == 'CONFLICT':
        return None
    if market is None:
        market = infer_market(bare)
    return f"{bare}.{market}" if market else bare


def _reject_string_matrix(name, arr):
    if arr is None:
        return
    a = np.asarray(arr)
    if a.dtype.kind in 'US' or (a.dtype == object and any(
            isinstance(v, (str, bytes)) for v in a.flat)):
        raise ValueError(f"{name} 字符串矩阵拒绝冒充价格/量")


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
                     prev_is_shifted_close: bool = False,
                     use_volume_gate: bool = True,
                     no_limit: Optional[np.ndarray] = None) -> PanelMasks:
    """Vectorized mirror of quant_rules.tradeability over a panel.

    exec_price is the price the gate judges (the execution/open price).
    prev_close=None means "previous bar's exec_price column is NOT a
    substitute" — callers pass the real previous close matrix; when the
    matrix is absent entirely every bar is fail-closed, exactly like a
    missing prev_close in the scalar path. To use yesterday's close,
    pass it explicitly (shifted close matrix).

    Volume gate PIT note: `volume` is normally the FULL-DAY volume,
    only final at close, while execution is at the open. A zero-volume
    day is a suspension (announced pre-open in A-shares) and filling
    at its stale open would be a fabricated fill, so the gate only
    ever BLOCKS (conservative, never enables a trade). Strict-PIT
    research that must not use any same-day information can pass
    use_volume_gate=False and rely on tradestatus alone.
    """
    from core.bool_parsing import strict_bool as _sb, \
        is_valid_bool_value as _ivb_gate
    if not _ivb_gate(use_volume_gate):
        raise ValueError(f'use_volume_gate须合法bool: {use_volume_gate!r}')
    use_volume_gate = _sb(use_volume_gate)
    prev_is_shifted_close = _sb(prev_is_shifted_close)
    _ep = np.asarray(exec_price)
    if _ep.dtype == bool or (_ep.dtype == object and any(isinstance(v,(bool,np.bool_)) for v in _ep.flat)):
        raise ValueError("exec_price bool矩阵拒绝")
    _reject_string_matrix("exec_price", exec_price)
    for _nm2, _arr2 in (("prev_close",prev_close),("volume",volume),("tradestatus",tradestatus),("no_limit",no_limit)):
        _reject_string_matrix(_nm2, _arr2)
        if _arr2 is not None:
            _a2 = np.asarray(_arr2)
            if _a2.dtype == bool or (_a2.dtype == object and any(isinstance(v,(bool,np.bool_)) for v in _a2.flat)):
                raise ValueError(f"{_nm2} bool矩阵拒绝")
    price = np.asarray(exec_price, dtype=np.float64)
    if price.ndim != 2:
        raise ValueError("exec_price must be a (T, N) panel")
    t_bars, n = price.shape
    if len(codes) != n:
        raise ValueError("codes length must match panel columns")
    _keys = [_canonical_code_key(c) for c in codes]
    if any(k is None for k in _keys) or len(set(_keys)) != len(codes):
        raise ValueError('codes重复/别名同票两列拒绝')
    if t_bars*n>50_000_000: raise ValueError('panel矩阵超预算')
    for _code in codes:
        _s=str(_code)
        if '.' in _s:
            _num,_suf=_s.split('.',1); _exp=infer_market(_num)
            if _exp and _suf.upper() not in (_exp, 'SH' if _exp=='SSE' else _exp, 'SZ' if _exp=='SZSE' else _exp, 'BJ' if _exp=='BSE' else _exp):
                raise ValueError(f'代码后缀与号段矛盾: {_code}')
    for _nm, _arr in (("prev_close",prev_close),("volume",volume),
                      ("tradestatus",tradestatus),("is_st",is_st),("no_limit",no_limit)):
        if _arr is not None and np.shape(_arr) != price.shape:
            raise ValueError(f"{_nm} panel shape must match exec_price")
    if is_st is not None and np.asarray(is_st).dtype != bool:
        _st_raw = np.asarray(is_st)
        if not np.isin(_st_raw, (0,1,True,False)).all():
            raise ValueError("is_st must be boolean/0/1, string 'false' rejected")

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
    has_vol = np.ones(n,dtype=bool) if (volume is not None and use_volume_gate) else np.zeros(n, dtype=bool)  # 全NaN量未知阻断
    ts = (np.zeros((1, 1)) if tradestatus is None
          else np.asarray(tradestatus, dtype=np.float64))
    can_buy = np.zeros((t_bars, n), dtype=bool)
    can_sell = np.zeros((t_bars, n), dtype=bool)
    limit_up = np.full((t_bars, n), np.nan)
    limit_down = np.full((t_bars, n), np.nan)
    if no_limit is not None:
        _nl_arr = np.asarray(no_limit)
        if _nl_arr.dtype != bool:
            # 字符串"false"数组astype bool恒True绕涨跌停门,只认bool/0/1
            if not np.isin(_nl_arr, [0, 1]).all():
                raise ValueError('no_limit须bool或0/1,拒绝字符串等真值转换')
            _nl_arr = _nl_arr.astype(bool)
    else:
        _nl_arr = np.zeros((1, 1), dtype=bool)
    nl = _nl_arr
    _masks_njit(np.ascontiguousarray(price), np.ascontiguousarray(prev),
                np.ascontiguousarray(vol), np.ascontiguousarray(ts),
                np.ascontiguousarray(st), pct, pct_st, known, has_vol,
                tradestatus is not None, is_st is not None,
                prev_is_shifted_close,
                can_buy, can_sell, limit_up, limit_down,
                np.ascontiguousarray(nl), no_limit is not None)
    return PanelMasks(can_buy=can_buy, can_sell=can_sell,
                      limit_up=limit_up, limit_down=limit_down)


@njit(cache=True, parallel=True)  # no fastmath: NaN checks are load-bearing
def _masks_njit(price, prev, vol, ts, st, pct, pct_st, known, has_vol, has_ts, has_st, prev_shifted,
                can_buy, can_sell, limit_up, limit_down, no_limit, has_nl):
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
            if has_nl and no_limit[i, j]:
                # 新股无涨跌幅窗口 (台账 B5): 无涨停/跌停价, 不门控
                up = np.inf
                down = -np.inf
            else:
                limit_up[i, j] = up
                limit_down[i, j] = down
            if not (p == p and p > 0.0 and p != np.inf):
                continue
            tsv = ts[i, j] if has_ts else np.nan
            if has_ts and not (tsv == 1.0):
                continue  # NaN/负/非1状态未知或停牌,fail-closed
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
                equity, positions, trade_count, fees_paid, div_received,
                stamp_rates, date_ord, div_tax_override, cash_end, last_mark_out,
                div_gross_out, div_tax_out):
    t_bars = exec_price.shape[0]
    n = exec_price.shape[1]
    for j in prange(n):
        cash = initial_capital
        pos = 0.0
        buy_bar = -1
        pending = 0.0
        pending_age = 0
        trades = 0
        fees = 0.0
        divs = 0.0
        div_gross = 0.0
        div_tax = 0.0
        ls = lot_size[j]
        lstep = lot_step[j]
        last_mark = 0.0
        for i in range(t_bars):
            # Corporate actions: overnight holders only. Credited before
            # today's execution, so buying on the ex-date earns nothing.
            if pos != 0.0:
                cd = cash_div[i, j]
                if cd != 0.0:
                    # Dividend tax by holding period (div_tax_rates is
                    # per-bar, resolved by caller from buy/ex dates;
                    # pre-tax booking overstates cash). Short holders
                    # owe the dividend gross (no tax credit).
                    gross = pos * cd
                    if pos > 0.0:
                        if div_tax_override >= 0.0:
                            _rate = div_tax_override
                        elif date_ord[i] > 0 and buy_bar >= 0 and date_ord[buy_bar] > 0:
                            _held = date_ord[i] - date_ord[buy_bar]
                            _rate = 0.20 if _held <= 30 else (0.10 if _held <= 365 else 0.0)
                        else:
                            _rate = 0.20  # unknown holding: conservative
                        tax = gross * _rate
                    else:
                        tax = 0.0
                    cash += gross - tax
                    divs += gross - tax
                    div_gross += gross
                    div_tax += tax
                br = bonus_ratio[i, j]
                if br != 0.0:
                    pos = pos * (1.0 + br)
            signal = signals[i - 1, j] if i > 0 else 0.0
            _from_pending = False
            if signal == 0.0 and pending != 0.0:
                pending_age += 1
                if pending_age > 20:
                    pending = 0.0; pending_age = 0  # 陈旧信号过期不执行
                else:
                    signal = pending; _from_pending = True
            elif signal != 0.0:
                pending = 0.0; pending_age = 0
            price = exec_price[i, j]
            unaffordable = False
            _pos_before = pos
            # Slippage crossing the limit price = no fill (queue at
            # limit), NOT a clamped fill at the limit price: clamping
            # erased slippage and fabricated limit-price fills.
            _buy_blocked = False
            _sell_blocked = False
            if signal == 1.0 and pos == 0.0 and can_buy[i, j]:
                ep = price * (1.0 + slippage_pct)
                lu = limit_up[i, j]
                if lu == lu and ep > lu:
                    _buy_blocked = True
                if _buy_blocked:
                    pass
                else:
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
            elif signal == -1.0 and pos > 0.0 and can_sell[i, j] and ((date_ord[i] > date_ord[buy_bar]) if (buy_bar>=0 and date_ord[i]>0 and date_ord[buy_bar]>0) else i > buy_bar):
                ep = price * (1.0 - slippage_pct)
                ld = limit_down[i, j]
                if ld == ld and ep < ld:
                    _sell_blocked = True
                    ep = price  # no fill; pending retry next bar
                value = pos * ep
                fee = max(value * commission_pct, min_commission) \
                    + value * (stamp_rates[i] + transfer_fee_pct)
                if not _sell_blocked:
                    cash += value - fee
                    fees += fee
                    pos = 0.0
                    trades += 1
            elif signal == -1.0 and pos == 0.0 and can_sell[i, j] and allow_short:
                ep = price * (1.0 - slippage_pct)
                ld = limit_down[i, j]
                if ld == ld and ep < ld:
                    _sell_blocked = True
                budget = cash * position_size
                shares = budget / (ep * (1.0 + commission_pct + stamp_rates[i]
                                         + transfer_fee_pct))
                if shares * ep * commission_pct < min_commission:
                    shares = (budget - min_commission) / (
                        ep * (1.0 + stamp_rates[i] + transfer_fee_pct)) \
                        if budget > min_commission else 0.0
                if _sell_blocked:
                    shares = 0.0
                if ls > 1.0:
                    shares = (ls + np.floor((shares - ls) / lstep) * lstep) \
                        if shares >= ls else 0.0
                if shares <= 0.0:
                    unaffordable = True
                else:
                    value = shares * ep
                    fee = max(value * commission_pct, min_commission) \
                        + value * (stamp_rates[i] + transfer_fee_pct)
                    pos = -shares
                    cash += value - fee
                    fees += fee
                    buy_bar = i
                    trades += 1
            elif signal == 1.0 and pos < 0.0 and can_buy[i, j] and ((date_ord[i] > date_ord[buy_bar]) if (buy_bar>=0 and date_ord[i]>0 and date_ord[buy_bar]>0) else i > buy_bar):
                ep = price * (1.0 + slippage_pct)
                lu = limit_up[i, j]
                if lu == lu and ep > lu:
                    _buy_blocked = True
                if not _buy_blocked:
                    value = -pos * ep
                    fee = max(value * commission_pct, min_commission) \
                        + value * transfer_fee_pct
                    cash -= value + fee
                    fees += fee
                    pos = 0.0
                    trades += 1
            _closed_this_bar = (_pos_before != 0.0 and pos == 0.0)
            if signal != 0.0 and not _closed_this_bar and ((pos > 0.0 and signal == -1.0)
                                  or (pos < 0.0 and signal == 1.0)
                                  or (pos == 0.0 and signal != 0.0)):
                if not unaffordable and not (pos == 0.0 and signal == -1.0
                                             and not allow_short):
                    # 重试被挡不续期,否则20bar过期永不触发
                    pending = signal
                    if not _from_pending:
                        pending_age = 0
            positions[i, j] = pos
            mp = mark_price[i, j]
            if mp == mp and mp > 0.0 and mp != np.inf:
                last_mark = mp
            # R8: 停牌/缺失 bar 估值沿用上一有效价,不把持仓估成 0;
            # 从未有有效 mark 且有持仓:估值未评估 NaN,不按 0 估值
            # 交付有限假权益(与 stale 沿用上一有效价严格区分)
            if pos != 0.0 and last_mark == 0.0:
                equity[i, j] = np.nan
            else:
                equity[i, j] = cash + pos * last_mark
        trade_count[j] = trades
        fees_paid[j] = fees
        div_received[j] = divs
        cash_end[j] = cash
        last_mark_out[j] = last_mark
        div_gross_out[j] = div_gross
        div_tax_out[j] = div_tax



def _rates_valid(cm, stamp) -> bool:
    """iter224a:清算费率域——stamp∈[0,0.01],其余费率有限非负
    且<1,min_commission 有限非负。直构 PanelResult 负印花税率
    曾灌大清算权益且 assessed=True。"""
    import math as _m
    def _ok(v, hi):
        return not isinstance(v, bool) \
            and isinstance(v, (int, float)) \
            and _m.isfinite(float(v)) and 0.0 <= float(v) <= hi
    if not _ok(stamp, 0.01):
        return False
    for _f in ('commission_pct', 'slippage_pct', 'transfer_fee_pct'):
        if not _ok(getattr(cm, _f, None), 1.0):
            return False
    _mc = getattr(cm, 'min_commission', None)
    return not isinstance(_mc, bool) \
        and isinstance(_mc, (int, float)) \
        and _m.isfinite(float(_mc)) and float(_mc) >= 0

@dataclass
class PanelResult:
    equity: np.ndarray        # (T, N) mark-to-market
    positions: np.ndarray     # (T, N)
    trade_count: np.ndarray   # (N,)
    fees_paid: np.ndarray     # (N,)
    div_received: np.ndarray  # (N,) NET of dividend tax
    codes: list
    cash_end: np.ndarray = None       # (N,) residual cash
    last_mark: np.ndarray = None      # (N,) last valid mark price
    div_gross: np.ndarray = None      # (N,) pre-tax dividends
    div_tax_paid: np.ndarray = None   # (N,)
    cost_model: object = None
    stamp_rate_last: float = None     # stamp rate on final bar
    warnings: tuple = ()
    notes: tuple = ()  # 说明性提示,不算降级
    last_mark_age_bars: np.ndarray = None  # 末bar距最后有效mark的bar数,陈旧估值披露

    @property
    def final_equity(self) -> np.ndarray:
        """Mark-to-market final equity (open positions at last close,
        BEFORE terminal liquidation costs). Use performance() for the
        liquidation-adjusted figure."""
        # 空 equity 未评估 NaN,不假零权益;副本防视图毒化
        if not len(self.equity):
            return np.full(len(self.codes), np.nan)
        _out = self.equity[-1].astype(float).copy()
        # 手工构造结果同样守门:有持仓但从未有效 mark(last_mark<=0/
        # 非有限)末权益未评估 NaN,不交付按 0 估值的有限假值
        try:
            if self.last_mark is not None and len(self.positions):
                _pos = np.asarray(self.positions[-1], dtype=float)
                _lm = np.asarray(self.last_mark, dtype=float)
                if len(_pos) == len(_out) and len(_lm) == len(_out):
                    _bad = (_pos != 0) & ~(np.isfinite(_lm) & (_lm > 0))
                    _out[_bad] = np.nan
        except Exception:
            _out[:] = np.nan
        return _out

    def liquidation_equity(self) -> np.ndarray:
        """Final equity after force-liquidating open positions at the
        last mark with adverse slippage + full sell/cover fees
        (min commission, stamp tax, transfer fee). Mark-only final
        equity systematically overstates end-of-period wealth."""
        if self.cash_end is None or self.last_mark is None \
                or len(self.positions) == 0 or len(self.equity) == 0 \
                or len(np.atleast_1d(self.cash_end)) != len(self.codes) \
                or len(np.atleast_1d(self.last_mark)) != len(self.codes):
            # cash_end/last_mark 缺失:清算权益未评估 NaN,
            # 不以 mark 权益冒充清算后权益(performance assessed=False)
            return np.full(len(self.codes), np.nan)
        cm = self.cost_model or DEFAULT_COST_MODEL
        pos = self.positions[-1].astype(float)
        out = np.array(self.cash_end, dtype=float)
        stamp = (getattr(cm, 'stamp_tax_pct', None)
                 if self.stamp_rate_last is None
                 else self.stamp_rate_last)
        if not _rates_valid(cm, stamp):
            # 费率非法:清算权益未评估 NaN,不灌大/灌小交付
            return np.full(len(self.codes), np.nan)
        for j in range(len(pos)):
            if pos[j] == 0 or not (self.last_mark[j] > 0):
                out[j] = float('nan') if pos[j] != 0 else out[j]  # 无mark未评估不冒充现金权益
                continue
            if pos[j] > 0:  # sell: slippage down + stamp
                ep = self.last_mark[j] * (1.0 - cm.slippage_pct)
                value = pos[j] * ep
                fee = max(value * cm.commission_pct, cm.min_commission) \
                    + value * (stamp + cm.transfer_fee_pct)
                out[j] += value - fee
            else:  # cover: slippage up, no stamp
                ep = self.last_mark[j] * (1.0 + cm.slippage_pct)
                value = -pos[j] * ep
                fee = max(value * cm.commission_pct, cm.min_commission) \
                    + value * cm.transfer_fee_pct
                out[j] -= value + fee
        return out

    def performance(self, initial_capital: float) -> dict:
        """End-of-period performance. total_return is liquidation-
        adjusted; mark_total_return keeps the old mark-only figure.
        Drawdown peak is seeded with initial_capital (seeding with
        eq[0] hid any first-bar loss below initial capital)."""
        # iter224a:类型域统一 ValueError(str 曾抛 TypeError)
        if isinstance(initial_capital, bool) \
                or not isinstance(initial_capital, (int, float)) \
                or not np.isfinite(float(initial_capital)) \
                or float(initial_capital) <= 0:
            raise ValueError(f"initial_capital须有限为正: {initial_capital!r}")
        initial_capital = float(initial_capital)
        eq = self.equity
        if eq.size == 0:
            _nan = np.full(len(self.codes), np.nan)
            return {"final_equity": _nan.copy(),
                    "liquidation_equity": _nan.copy(),
                    "total_return": _nan.copy(),
                    "mark_total_return": _nan.copy(),
                    "max_drawdown": _nan.copy(),
                    "assessed": False, "warnings": list(self.warnings), "notes": list(getattr(self,"notes",())), "degraded": bool(self.warnings),
                    "trade_count": self.trade_count}
        max_dd = np.zeros(eq.shape[1])
        _max_drawdown_njit(np.ascontiguousarray(eq), max_dd,
                           float(initial_capital))
        max_dd = np.where(np.isfinite(eq).all(axis=0), max_dd, np.nan)  # NaN权益回撤未评估不假0
        liq = self.liquidation_equity()
        _final = self.final_equity  # 含从未有效mark有持仓→NaN守门
        _warnings = list(self.warnings)
        _cm = self.cost_model or DEFAULT_COST_MODEL
        _stamp = (getattr(_cm, 'stamp_tax_pct', None)
                  if self.stamp_rate_last is None else self.stamp_rate_last)
        if not _rates_valid(_cm, _stamp) and not any(
                'invalid_fee_rates' in str(_w) for _w in _warnings):
            _warnings.append(
                f"invalid_fee_rates: stamp_rate_last={_stamp!r} "
                "或cost_model费率非法,清算未评估")
        _no_mark = ~np.isfinite(_final) & np.isfinite(eq[-1])
        if _no_mark.any() and not any(
                'no_valid_mark_open_position' in str(_w) for _w in _warnings):
            _warnings.append(
                "no_valid_mark_open_position: "
                f"{[str(self.codes[_j]) for _j in np.flatnonzero(_no_mark)[:20]]}")
        return {
            "final_equity": _final,
            "liquidation_equity": liq,
            "liquidation_cost": _final - liq,
            "total_return": liq / initial_capital - 1.0,
            "mark_total_return": _final / initial_capital - 1.0,
            "max_drawdown": max_dd,
            "trade_count": self.trade_count.copy(),
            "fees_paid": self.fees_paid.copy(),
            "div_received": self.div_received.copy(),
            "div_gross": (None if self.div_gross is None
                          else self.div_gross.copy()),
            "div_tax_paid": (None if self.div_tax_paid is None
                             else self.div_tax_paid.copy()),
            "last_mark_age_bars": (None if self.last_mark_age_bars is None else self.last_mark_age_bars.copy()),
            "position_semantics": "all_in_all_out",  # 无部分平仓/加仓,分批策略勿用此引擎冒充
            "warnings": _warnings, "notes": list(getattr(self,"notes",())), "degraded": bool(_warnings) or not np.isfinite(eq).all() or not np.isfinite(_final).all(),
            "assessed": bool(np.isfinite(eq).all() and np.isfinite(liq).all() and np.isfinite(_final).all()),
            "assessed_columns": np.isfinite(eq).all(axis=0) & np.isfinite(liq) & np.isfinite(_final),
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
                       cost_model: Optional[CostModel] = None,
                       dates=None,
                       dividend_tax_pct: Optional[float] = None,
                       use_volume_gate: bool = True) -> PanelResult:
    """Batch backtest: signal at close t -> execute open t+1 -> mark close.

    prev_close defaults to yesterday's close matrix (first row NaN =
    fail-closed, no trade on bar 0 — there is no prior signal anyway).

    dates: optional per-bar dates (len T). Enables historical stamp
    tax segmentation (0.1% before 2023-08-28) and holding-period
    dividend tax. Without dates, stamp uses the cost-model rate and
    dividend tax defaults to the conservative 20% (<=1 month holding)
    unless dividend_tax_pct overrides it; pass dividend_tax_pct=0
    only for pre-tax reconciliation (e.g. adjusted-price cross-check).
    """
    # iter216:量门单一口径——入口 strict_bool 归一,"false" 真关门
    # 且下方警告同口径,不再警告称生效实际已关(非法值抛错)
    from core.bool_parsing import strict_bool as _sb_panel, \
        is_valid_bool_value as _ivb_panel
    if not _ivb_panel(use_volume_gate):
        raise ValueError(f'use_volume_gate须合法bool: {use_volume_gate!r}')
    use_volume_gate = _sb_panel(use_volume_gate)
    # 字节预算在拷贝前:多张float64矩阵+masks同时驻留,按格数放行2亿格可达十余GB
    _shape = np.shape(open_price)
    for _arr in (close_price,signals,prev_close,volume,tradestatus,is_st,cash_div,bonus_ratio):
        if _arr is not None and np.shape(_arr)!=_shape:
            raise ValueError("panel matrices must share shape (pre-copy check)")
    if len(_shape) == 2:
        _cells = int(_shape[0]) * int(_shape[1])
        _est_bytes = _cells * 8 * 14  # 输入3+可选矩阵+masks+equity/positions/zeros等
        if _est_bytes > 2 * 1024 ** 3:
            raise ValueError(f"panel T*N={_cells}预估{_est_bytes//1024**2}MiB超2GiB字节预算,分块codes再跑")
    def _reject_bool(_nm, _arr):
        if _arr is None: return
        _a = np.asarray(_arr)
        if _a.dtype == bool or (_a.dtype == object and any(isinstance(v, (bool, np.bool_)) for v in _a.flat)):
            raise ValueError(f"{_nm} bool矩阵拒绝冒充价格/信号/量")
    for _nm, _arr in (("open_price",open_price),("close_price",close_price),("signals",signals),
                      ("prev_close",prev_close),("volume",volume),("tradestatus",tradestatus),
                      ("cash_div",cash_div),("bonus_ratio",bonus_ratio)):
        _reject_bool(_nm, _arr)
        _reject_string_matrix(_nm, _arr)
    open_price = np.ascontiguousarray(open_price, dtype=np.float64)
    close_price = np.ascontiguousarray(close_price, dtype=np.float64)
    signals = np.ascontiguousarray(signals, dtype=np.float64)
    if open_price.shape != close_price.shape or open_price.shape != signals.shape:
        raise ValueError("open/close/signals panels must share shape")
    if open_price.ndim != 2 or len(codes) != open_price.shape[1]:
        raise ValueError("codes length must match panel columns")
    _norm=[_canonical_code_key(c) for c in codes]
    if len(set(_norm)) != len(codes) or any(not c for c in _norm):
        raise ValueError("codes重复/别名同票列拒绝重复计资本")
    if open_price.shape[0] == 0 or open_price.shape[1] == 0:
        raise ValueError("empty panel (T=0 or N=0) not evaluable")
    import math as _m
    # iter224a:类型域统一 ValueError(str/None 曾抛 TypeError)
    if isinstance(initial_capital,bool) or not isinstance(initial_capital,(int,float)) or not _m.isfinite(float(initial_capital)) or not (initial_capital > 0):
        raise ValueError("initial_capital must be finite positive")
    if isinstance(position_size,bool) or not isinstance(position_size,(int,float)) or not _m.isfinite(float(position_size)) or not (0 < position_size <= 1.0):
        raise ValueError("position_size must be in (0, 1]; leverage unsupported")
    for _name, _arr in (("prev_close", prev_close), ("volume", volume),
                        ("tradestatus", tradestatus), ("is_st", is_st),
                        ("cash_div", cash_div), ("bonus_ratio", bonus_ratio)):
        if _arr is not None and np.shape(_arr) != open_price.shape:
            raise ValueError(f"{_name} panel shape must match open/close")
    # 入口硬校验（fail-closed，非法输入抛错而非静默当 0/忽略）：
    # signals 只能是 {-1, 0, 1}（0.5/2/NaN/inf 旧实现被核心循环静默
    # 当作无信号或 pending 残留）；公司行为矩阵必须有限（NaN/inf 会
    # 直接毒化 cash/pos 且 equity 全程 NaN 还不报错）。
    if signals.size and not np.isin(signals, (-1.0, 0.0, 1.0)).all():
        _bad = np.unique(signals[~np.isin(signals, (-1.0, 0.0, 1.0))])
        raise ValueError(
            f"signals must be in {{-1, 0, 1}}; got illegal values {_bad[:5]}")
    for _name, _arr in (("cash_div", cash_div), ("bonus_ratio", bonus_ratio)):
        if _arr is not None:
            _a = np.asarray(_arr, dtype=np.float64)
            if not np.isfinite(_a).all():
                raise ValueError(f"{_name} must be finite (no NaN/inf)")
            if _name == "bonus_ratio" and ((_a <= -1.0) | (_a > 10.0)).any():
                raise ValueError("bonus_ratio must be in (-1,10]")
            if _name == "cash_div" and (_a < 0).any():
                raise ValueError("cash_div must be >= 0")
    t_bars, n = open_price.shape
    shifted = prev_close is None
    masks = build_gate_masks(codes, open_price,
                             prev_close=close_price if shifted else prev_close,
                             volume=volume, tradestatus=tradestatus,
                             is_st=is_st, prev_is_shifted_close=shifted,
                             use_volume_gate=use_volume_gate)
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
    cash_end = np.zeros(n); last_mark = np.zeros(n)
    div_gross = np.zeros(n); div_tax_paid = np.zeros(n)
    if dates is not None:
        dates = list(dates)
        if len(dates) != t_bars:
            raise ValueError("dates length must match panel rows")
    _stamp_rates = stamp_tax_rates_for_dates(dates, cm.stamp_tax_pct)
    if _stamp_rates is None:
        _stamp_rates = np.full(t_bars, cm.stamp_tax_pct)
    # Dividend tax: explicit override wins; otherwise the njit core
    # applies the statutory holding-period schedule from buy bar to
    # ex-date (<=30d 20%, <=365d 10%, >365d 0%; unknown = 20%).
    if dividend_tax_pct is not None and (
            isinstance(dividend_tax_pct, bool)
            or not isinstance(dividend_tax_pct, (int, float))):
        raise ValueError("dividend_tax_pct must be in [0, 1]")
    _div_tax_override = -1.0 if dividend_tax_pct is None \
        else float(dividend_tax_pct)
    if dividend_tax_pct is not None and not (0.0 <= _div_tax_override <= 1.0):
        raise ValueError("dividend_tax_pct must be in [0, 1]")
    _date_ord = np.zeros(t_bars, dtype=np.int64)
    if dates is not None:
        import datetime as _dt
        for _i, _d in enumerate(dates):
            try:
                if isinstance(_d, _dt.datetime):
                    from core.quant_rules import parse_date as _pd9b
                    _date_ord[_i] = _pd9b(_d).toordinal()
                elif isinstance(_d, _dt.date):
                    _date_ord[_i] = _d.toordinal()
                else:
                    # iter224a:全串 parse_date——'2024-01-02GARBAGE'
                    # 曾截断 [:10] 放行;aware 时间转上海取日期。
                    from core.quant_rules import parse_date as _pd9
                    _ss = str(_d).strip()
                    if len(_ss) == 8 and _ss.isdigit():
                        _ss = f"{_ss[:4]}-{_ss[4:6]}-{_ss[6:]}"
                        _date_ord[_i] = _dt.date.fromisoformat(_ss).toordinal()
                    else:
                        _date_ord[_i] = _pd9(_ss).toordinal()
            except Exception as _e:
                raise ValueError(f"panel dates[{_i}] unparseable: {_d!r}") from _e
    if dates is not None and len(_date_ord)>1 and (np.diff(_date_ord) <= 0).any():
        raise ValueError('panel dates must be strictly increasing (duplicate dates double-count)')
    _warnings = []
    if dates is not None and len(_date_ord) and int(_date_ord.max())>__import__('datetime').date.today().toordinal(): raise ValueError('future_dates_in_panel: 未来bar拒绝回测')
    _unknown = [c for c in codes if infer_market(c) is None]
    if _unknown:
        _warnings.append(f"unknown_market_codes_no_trade: {_unknown[:20]}")
    if volume is not None and use_volume_gate:
        _warnings.append(
            "volume gate uses full-day volume (EOD-known); it only "
            "blocks fills, pass use_volume_gate=False for strict PIT")
    _notes = ["pending_semantics: gate-blocked signal carried up to 20 bars "
        "then expires (vectorized/standard engines do not expire)"]
    if dates is None:
        _warnings.append(
            "no dates: stamp tax not historically segmented, "
            "dividend tax at conservative 20% (holding unknown)")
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
        equity, positions, trade_count, fees_paid, div_received,
        np.ascontiguousarray(_stamp_rates),
        np.ascontiguousarray(_date_ord), float(_div_tax_override),
        cash_end, last_mark, div_gross, div_tax_paid)
    _valid_mark = np.isfinite(close_price) & (close_price > 0)
    _age = np.full(n, t_bars, dtype=np.int64)
    for _j in range(n):
        _idx = np.flatnonzero(_valid_mark[:, _j])
        if len(_idx):
            _age[_j] = (t_bars - 1) - int(_idx[-1])
    _stale = [str(codes[_j]) for _j in range(n) if _age[_j] > 20 and positions[-1, _j] != 0]
    if _stale:
        _warnings.append(f"stale_mark_over_20_bars_open_positions: {_stale[:20]}")
    # 从未有效 mark 且末端有持仓:与 stale(有过有效价沿用)区分,
    # equity 已置 NaN,此处显式披露 degraded 原因
    _no_mark = [str(codes[_j]) for _j in range(n)
                if last_mark[_j] == 0 and positions[-1, _j] != 0]
    if _no_mark:
        _warnings.append(f"no_valid_mark_open_position: {_no_mark[:20]}")
    return PanelResult(equity=equity, positions=positions, last_mark_age_bars=_age,
                       trade_count=trade_count, fees_paid=fees_paid,
                       div_received=div_received, codes=list(codes),
                       cash_end=cash_end, last_mark=last_mark,
                       div_gross=div_gross, div_tax_paid=div_tax_paid,
                       cost_model=cm,
                       stamp_rate_last=float(_stamp_rates[-1])
                       if t_bars else cm.stamp_tax_pct,
                       warnings=tuple(_warnings), notes=tuple(_notes))


@njit(cache=True, parallel=True)  # no fastmath: NaN checks are load-bearing
def _ema_cross_signals(close, fast, slow, signals):
    t_bars = close.shape[0]
    n = close.shape[1]
    af = 2.0 / (fast + 1.0)
    asl = 2.0 / (slow + 1.0)
    for j in prange(n):
        ef = 0.0
        es = 0.0
        seeded = False
        prev_diff = 0.0
        valid_count = 0
        for i in range(t_bars):
            c = close[i, j]
            if c == c and c > 0.0 and c < 1.7976931348623157e308:
                if not seeded:
                    # R8: 首行 NaN(上市前填充)不能毒化 EMA 状态
                    ef = c
                    es = c
                    seeded = True
                elif i > 0:
                    ef = af * c + (1.0 - af) * ef
                    es = asl * c + (1.0 - asl) * es
                diff = ef - es
                valid_count += 1
                if valid_count > slow:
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
    if isinstance(fast, bool) or isinstance(slow, bool) \
            or not isinstance(fast, (int, np.integer)) \
            or not isinstance(slow, (int, np.integer)) \
            or fast <= 0 or slow <= 0 or fast >= slow:
        raise ValueError("EMA fast/slow must be positive ints with fast<slow")
    _raw = np.asarray(close)
    if _raw.ndim != 2:
        raise ValueError(f"ema_cross_signals close须2D panel,收到{_raw.ndim}D")
    if _raw.dtype == bool or (_raw.dtype == object and any(
            isinstance(v, (bool, np.bool_)) for v in _raw.flat)):
        raise ValueError("ema_cross_signals close bool矩阵拒绝冒充价格")
    _reject_string_matrix("ema_cross_signals close", close)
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
    # Adjusted-price equity is pre-dividend-tax, so the raw leg must
    # also book pre-tax here or the reconciliation diff would just be
    # the tax. Production runs keep the taxed default.
    raw = run_panel_backtest(codes, open_price, close_price, signals,
                             cash_div=cash_div, bonus_ratio=bonus_ratio,
                             initial_capital=initial_capital,
                             cost_model=cost_model, dividend_tax_pct=0.0)
    f = np.asarray(adj_factor, dtype=np.float64)
    if f.shape != np.asarray(open_price).shape or not np.all(np.isfinite(f)) or np.any(f <= 0):
        raise ValueError("adj_factor须与价格同形且有限为正")
    adj = run_panel_backtest(codes, open_price * f, close_price * f, signals,
                             initial_capital=initial_capital,
                             cost_model=cost_model)
    with np.errstate(invalid="ignore", divide="ignore"):
        rel = np.where(raw.final_equity != 0,
                       (adj.final_equity - raw.final_equity)
                       / np.abs(raw.final_equity), np.nan)
    # iter224a:warnings 透传——双腿降级原因不得在对账结果里消失
    _warnings = list(raw.warnings) + [
        _w for _w in adj.warnings if _w not in raw.warnings]
    return {
        "raw_final_equity": raw.final_equity.copy(),
        "adj_final_equity": adj.final_equity.copy(),
        "rel_diff": rel,
        "raw_trade_count": raw.trade_count.copy(),
        "adj_trade_count": adj.trade_count.copy(),
        "div_received": raw.div_received.copy(),
        "warnings": _warnings,
        "raw_warnings": list(raw.warnings),
        "adj_warnings": list(adj.warnings),
        "degraded": bool(_warnings),
        "note": "adjusted run lot/min-commission are approximate; "
                "diff is a reconciliation tolerance, not proof of error",
    }


@njit(cache=True, parallel=True)
def _max_drawdown_njit(eq, out, initial_capital):
    for j in prange(eq.shape[1]):
        # Seed with initial capital, not eq[0]: a first-bar drop below
        # initial capital is a real drawdown.
        peak = initial_capital if initial_capital > eq[0, j] else eq[0, j]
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
