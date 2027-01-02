"""A-share trading/adjustment rules, pure stdlib (no GUI/heavy deps).

Single source for: price limits, suspension, T+1, adjustment factors,
point-in-time scores, panel grouping, risk-never-blocks-closing,
transaction costs (core.cost_model.CostModel, re-exported here),
order idempotency, SQL identifier validation.
Red-up/green-down is a UI convention and lives in gui/styles/dense_tokens.
"""
from __future__ import annotations

import hashlib
import re
import threading
from dataclasses import dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo

MARKET_TZ = ZoneInfo('Asia/Shanghai')


def market_now() -> datetime:
    """A股市场当前时间 (上海时区, 与本机时区无关)。"""
    return datetime.now(MARKET_TZ)
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from core.cost_model import (  # noqa: F401  (single cost source, re-exported)
    A_SHARE_COST_MODEL, DEFAULT_COST_MODEL, CostModel, FeeBreakdown,
    resolve_cost_model,
)


def infer_market(code: str) -> Optional[str]:
    """Single-source A-share market inference: 'SH'/'SZ'/'BJ' or None.

    R3: plugins each guessed differently (300/920 -> SH, 900 B-shares -> BJ,
    unknown defaulting to SH/SZ). Unknown/invalid returns None (fail-closed),
    callers must not default to a market.
    """
    if isinstance(code, float) and code == code and float(code).is_integer():
        code = int(code)  # 688001.0 from numeric columns, not BSE 6880010
    raw = str(code or "").strip().upper()
    if not raw:
        return None
    for suf, mkt in ((".SH", "SH"), (".SZ", "SZ"), (".BJ", "BJ")):
        if raw.endswith(suf):
            raw = raw[: -len(suf)]
            if len(raw) != 6 or not raw.isdigit():
                return None
            _inferred = infer_market(raw)
            return mkt if _inferred in (None, mkt) else None  # 后缀与代码段冲突拒绝
    for pre, mkt in (("SH", "SH"), ("SZ", "SZ"), ("BJ", "BJ")):
        if raw.startswith(pre):
            rest = raw[2:]
            if len(rest) != 6 or not rest.isdigit():
                return None
            _inferred = infer_market(rest)
            return mkt if _inferred in (None, mkt) else None  # 前缀与代码段冲突拒绝
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) != 6 or digits != raw:
        return None
    c = digits
    if c.startswith(("600", "601", "603", "605", "688", "689", "900")):
        return "SH"
    if c.startswith(("920", "43", "83", "87", "88")) or c[0] in "48":
        return "BJ"
    if c.startswith(("000", "001", "002", "003", "300", "301", "200")):
        return "SZ"
    # R6: exchange-traded funds/LOF/REITs were unknown -> tradeability
    # fail-closed made every ETF backtest silently zero-trade.
    if c.startswith(("50", "51", "52", "56", "58")):
        return "SH"
    if c.startswith(("15", "16", "18")):
        return "SZ"
    return None


def parse_is_st(value) -> bool:
    """Parse ST flags from heterogeneous sources ('*ST', 'ST股', 1, True)."""
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == value and float(value) != 0.0
    text = str(value).strip().lower()
    if text in ("", "0", "0.0", "false", "no", "n", "nan", "none", "否"):
        return False
    if text in ("1", "true", "yes", "y", "是"):
        return True
    # ST 标记须在词首(*ST康美/ST股),子串命中(BEST)不算
    import re as _re
    return bool(_re.match(r"\*?st(?![a-z])", text)) or "st股" in text



def validate_backtest_params(initial_capital, position_size, n_bars=None):
    """Direct-engine entry guard: position_size is a fraction, not leverage.
    类型域:字符串/bool不强转,n_bars须真整数。"""
    import math
    if isinstance(position_size, bool) or not isinstance(position_size, (int, float)) \
            or not math.isfinite(float(position_size)) \
            or not (0.0 < float(position_size) <= 1.0):
        raise ValueError(f"position_size must be in (0, 1]: {position_size!r}")
    if isinstance(initial_capital, bool) or not isinstance(initial_capital, (int, float)) \
            or not math.isfinite(float(initial_capital)) \
            or float(initial_capital) <= 0:
        raise ValueError(f"initial_capital must be finite > 0: {initial_capital!r}")
    if n_bars is not None and (isinstance(n_bars, bool)
            or not isinstance(n_bars, int) or n_bars <= 0):
        raise ValueError(f"n_bars must be positive int: {n_bars!r}")

def pit_fundamental_ok(as_of, announcement_date) -> bool:
    """Historical backtest may only use fundamentals announced BEFORE
    as_of (signal date). A-share announcements dated D are typically
    published after D's close, so using them for a D-close signal is
    lookahead; they become usable from the next trading day.
    Missing announcement_date -> False (fail-closed, no PIT = no use)."""
    if announcement_date is None or str(announcement_date).strip() in ("", "None", "NaT", "nan"):
        return False
    try:
        return parse_date(announcement_date) < parse_date(as_of)
    except Exception:
        return False

def pit_filter_records(records, as_of):
    """R5: keep only fundamentals announced by as_of (fail-closed).

    Production PIT gate: previously pit_fundamental_ok had zero callers,
    so historical merges could use not-yet-announced reports."""
    return [r for r in records
            if pit_fundamental_ok(as_of, r.get('announcement_date')
                                  if isinstance(r, dict) else
                                  getattr(r, 'announcement_date', None))]


# ---------- price limit / suspension / T+1 ----------
def price_limit_pct(code: str, is_st: bool = False) -> Optional[float]:
    """Daily limit fraction by board. ST only narrows the MAIN board to
    5%: ChiNext/STAR ST shares still move 20% and Beijing ST 30% (the old
    code returned 5% for every ST share). New-listing no-limit windows are
    the caller's decision."""
    # R3 fail-closed: invalid/unknown code -> None (was zfill to 000000
    # main-board 10%, silently gating unknown symbols with wrong limit).
    if infer_market(code) is None:
        return None
    if isinstance(code, float) and float(code).is_integer():
        code = int(code)
    c = "".join(ch for ch in str(code) if ch.isdigit())[-6:]
    if c.startswith(("688", "689", "300", "301", "588")):  # STAR / ChiNext / STAR ETF
        return 0.20
    if c.startswith(("4", "8", "920")):  # Beijing
        return 0.30
    from core.bool_parsing import strict_bool as _sbq
    if _sbq(is_st, default=False):
        return 0.05
    return 0.10


def _ipo_no_limit(code: str, listing_age_bars, list_date=None) -> bool:
    """新股无涨跌幅窗口 (台账 B5, 子审计口径修正): 科创板前5日、
    创业板 2020-08-24 注册制起前5日、主板 2023-04 全面注册制起前5日、
    北交所首日无涨跌幅。listing_age_bars=上市后第几个交易日(1=首日),
    None=未知 -> False 保守。list_date 未知时按现行注册制口径,
    历史回测须传 list_date 区分年代 (注册制前首日 44/-36)。"""
    if listing_age_bars is None or isinstance(listing_age_bars, bool):
        return False
    try:
        age = int(listing_age_bars)
        if float(listing_age_bars) != age:
            return False
    except (TypeError, ValueError):
        return False
    if age < 1:
        return False
    c = "".join(ch for ch in str(code) if ch.isdigit())[-6:]
    ld = None
    if list_date is not None:
        try:
            ld = parse_date(list_date)
        except Exception:
            return False  # 坏list_date不得按现行注册制冒充无涨跌幅
        if ld is None:
            return False
    if c.startswith(("688", "689")):
        return age <= 5
    if c.startswith(("300", "301")):
        return age <= 5 and (ld is None or ld >= date(2020, 8, 24))
    if c.startswith(("4", "8", "920")):
        return age == 1
    return age <= 5 and (ld is None or ld >= date(2023, 4, 10))


def _valid_listing_age(listing_age_bars) -> bool:
    """上市年龄须正整数(1=首日);1.5/0/负/bool/字符串非法。
    整数值 float(2.0) 接受,与 _ipo_no_limit 既有口径一致。"""
    if listing_age_bars is None:
        return True
    import numbers as _num
    if isinstance(listing_age_bars, bool) \
            or type(listing_age_bars).__name__ == 'bool_' \
            or not isinstance(listing_age_bars, _num.Real):
        return False
    _f = float(listing_age_bars)
    return _f == _f and abs(_f) != float('inf') and _f >= 1 and _f == int(_f)


def limit_prices(prev_close: float, code: str, is_st: bool = False,
                 listing_age_bars=None, list_date=None) -> Tuple[Optional[float], Optional[float]]:
    if not _valid_listing_age(listing_age_bars):
        raise ValueError(f'listing_age_bars须正整数: {listing_age_bars!r}')
    if infer_market(code) is None:
        raise ValueError(f'未知代码涨跌停未知,拒绝与IPO无限制混同: {code!r}')
    if _ipo_no_limit(code, listing_age_bars, list_date):
        return None, None  # 无涨跌幅: 无涨停/跌停价
    pct = price_limit_pct(code, is_st)
    # 注册制前主板/创业板首日 44/-36 (list_date 明确在注册制前才适用)
    _main_ipo_first = False
    if listing_age_bars is not None and list_date is not None:
        try:
            _ld = parse_date(list_date)
            _main_ipo_first = int(listing_age_bars) == 1 and pct in (0.10, 0.20) \
                and not _ipo_no_limit(code, listing_age_bars, list_date)
        except Exception:
            _main_ipo_first = False
    import math
    if pct is None:
        raise ValueError(f'涨跌幅比例未知: {code!r}')
    if prev_close is None or isinstance(prev_close,bool) \
            or not isinstance(prev_close,(int,float)) or not math.isfinite(float(prev_close)) or prev_close <= 0:
        raise ValueError(f'prev_close无效,涨跌停价未知拒绝冒充无限制: {prev_close!r}')
    # A-share tick rounding to 0.01, half-up (exchange rule); Python
    # round() is banker's rounding and misprices exact .005 cases.
    from decimal import Decimal, ROUND_HALF_UP
    # 全程十进制: float 先乘丢精度约0.9%组合错一分 (1.15*1.3=1.49)
    base = Decimal(str(prev_close))
    rate = Decimal(str(pct))
    def _tick(v) -> float:
        return float(v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    if _main_ipo_first:
        return _tick(base * Decimal("1.44")), _tick(base * Decimal("0.64"))
    return _tick(base * (1 + rate)), _tick(base * (1 - rate))


def is_suspended(volume: Optional[float] = None, tradestatus: Any = None) -> bool:
    """tradestatus 口径 1=交易/0=停牌;未知值(NaN/2/垃圾字符串/bool)
    一律 fail-closed 按停牌,不当正常交易放行。volume 同理。"""
    import math
    import numbers as _num
    if tradestatus is not None:
        if isinstance(tradestatus, bool) or type(tradestatus).__name__ == 'bool_':
            return True  # bool状态未知按停牌fail-closed,不当1=正常交易
        if isinstance(tradestatus, _num.Real):
            _ts = float(tradestatus)
            if not math.isfinite(_ts) or _ts not in (0.0, 1.0):
                return True  # NaN/inf/2等未知状态fail-closed
            if _ts == 0.0:
                return True
        elif isinstance(tradestatus, str):
            _t = tradestatus.strip().lower()
            if _t in ("0", "0.0", "false", "停牌", "suspended"):
                return True
            if _t not in ("1", "1.0", "true", "交易", "正常", "trading"):
                return True  # 未知状态字符串fail-closed
        else:
            return True  # 未知类型状态fail-closed
    if volume is None:
        return False
    if isinstance(volume, bool) or type(volume).__name__ == 'bool_' \
            or not isinstance(volume, _num.Real):
        return True  # bool/字符串volume未知按停牌,不强转放行
    v = float(volume)
    return not math.isfinite(v) or v <= 0  # NaN/inf volume = no trustworthy trade data


@dataclass(frozen=True)
class Tradeability:
    can_buy: bool
    can_sell: bool
    reason: str = ""


def tradeability(code: str, price: float, prev_close: Optional[float] = None,
                 volume: Optional[float] = None, tradestatus: Any = None,
                 is_st: bool = False, sellable_qty: Optional[float] = None,
                 listing_age_bars=None, list_date=None) -> Tradeability:
    """Limit-up blocks buys (queue), limit-down blocks sells, suspension blocks both,
    T+1: sellable_qty is quantity bought before today."""
    import math
    if price is None or isinstance(price,bool) or not isinstance(price,(int,float)) or not math.isfinite(float(price)) or float(price) <= 0:
        # NaN price used to pass every comparison -> tradeable both ways.
        return Tradeability(False, False, "invalid_price")
    if not _valid_listing_age(listing_age_bars):
        return Tradeability(False, False, "invalid_listing_age")
    if is_suspended(volume, tradestatus):
        return Tradeability(False, False, "suspended")
    if infer_market(code) is None:
        return Tradeability(False, False, "unknown_code")
    if prev_close is None:
        return Tradeability(False, False, "missing_prev_close")
    can_buy = can_sell = True
    reason = ""
    if prev_close is not None:
        if isinstance(prev_close,bool) or not isinstance(prev_close,(int,float)) or not math.isfinite(float(prev_close)) or float(prev_close) <= 0:
            return Tradeability(False, False, "invalid_prev_close")
        up, down = limit_prices(prev_close, code, is_st, listing_age_bars, list_date)
        if up is not None and price >= up - 1e-9:
            can_buy, reason = False, "limit_up"
        if down is not None and price <= down + 1e-9:
            can_sell, reason = False, "limit_down"
    if sellable_qty is not None:
        import math as _m
        import numbers as _num
        if isinstance(sellable_qty, bool) \
                or type(sellable_qty).__name__ == 'bool_' \
                or not isinstance(sellable_qty, _num.Real) \
                or not _m.isfinite(float(sellable_qty)):
            # 字符串可卖量干净拒绝,不强转也不抛TypeError崩调用方
            can_sell = False
            reason = reason or "invalid_sellable_qty"
        elif float(sellable_qty) <= 0:
            can_sell = False
            reason = reason or "t_plus_1"
    return Tradeability(can_buy, can_sell, reason)


def sellable_quantity(lots: Iterable[Tuple[date, float]], today: date) -> float:
    """T+1: only lots bought strictly before today are sellable (A-share cash equity)."""
    total = 0.0
    for d, q in lots:
        import math
        if isinstance(q, bool) or not isinstance(q, (int, float)) \
                or not math.isfinite(float(q)) or float(q) < 0:
            raise ValueError(f"invalid lot quantity: {q!r}")
        if parse_date(d) < parse_date(today):
            total += float(q)
    return total


# ---------- adjustment (复权) ----------
@dataclass
class CorpAction:
    ex_date: date                      # 除权除息日 (not announcement date)
    cash_per_share: float = 0.0        # 每股现金分红
    bonus_ratio: float = 0.0           # 每股送转股 (0.5 = 10送5)
    rights_ratio: float = 0.0          # 每股配股
    rights_price: float = 0.0          # 配股价
    ref_close: Optional[float] = None  # 除权前一交易日收盘; needed for cash/rights factor

    def __post_init__(self):
        # iter224a:构造期拒 bool/NaN/inf/负数/字符串强转——此前
        # CorpAction(cash=NaN) 直构穿透,action_multiplier 才抛错,
        # 只构造不算因子的路径把毒值带进台账。
        import math as _m
        import numbers as _num
        self.ex_date = parse_date(self.ex_date)
        for _f in ('cash_per_share', 'bonus_ratio', 'rights_ratio',
                   'rights_price'):
            _v = getattr(self, _f)
            if isinstance(_v, bool) or type(_v).__name__ == 'bool_' \
                    or not isinstance(_v, _num.Real) \
                    or not _m.isfinite(float(_v)) or float(_v) < 0:
                raise ValueError(f'CorpAction.{_f}须有限非负数值: {_v!r}')
            setattr(self, _f, float(_v))
        if self.ref_close is not None:
            _v = self.ref_close
            if isinstance(_v, bool) or type(_v).__name__ == 'bool_' \
                    or not isinstance(_v, _num.Real) \
                    or not _m.isfinite(float(_v)) or float(_v) <= 0:
                raise ValueError(f'CorpAction.ref_close须有限正数: {_v!r}')
            self.ref_close = float(_v)


def action_multiplier(a: CorpAction) -> float:
    """HFQ factor multiplier stepping up on ex_date.

    Theoretical ex price = (ref - cash + rights_ratio*rights_price)/(1+bonus+rights).
    Multiplier = ref / ex_price. Without ref_close, cash/rights cannot be
    factored exactly -> only share-count part is applied (caller must flag).
    """
    import math
    for _v in (a.cash_per_share, a.bonus_ratio, a.rights_ratio, a.rights_price):
        if not math.isfinite(float(_v)):
            raise ValueError(f"non-finite corporate-action term: {a!r}")
    if a.cash_per_share < 0 or a.bonus_ratio < 0 or a.rights_ratio < 0 \
            or a.rights_price < 0:
        raise ValueError(f"negative corporate-action term: {a!r}")
    if a.ref_close is not None:
        import numbers as _num
        if isinstance(a.ref_close, bool) \
                or type(a.ref_close).__name__ == 'bool_' \
                or not isinstance(a.ref_close, _num.Real) \
                or not math.isfinite(float(a.ref_close)) \
                or float(a.ref_close) <= 0:
            raise ValueError(f"ref_close须有限正数: {a.ref_close!r}")
    share = 1.0 + a.bonus_ratio + a.rights_ratio
    if a.ref_close and a.ref_close > 0 and (a.cash_per_share or a.rights_ratio):
        ex = (a.ref_close - a.cash_per_share + a.rights_ratio * a.rights_price) / share
        if ex <= 0:
            raise ValueError(
                f"cash dividend >= ref close (unit error, per-10?): {a!r}")
        return a.ref_close / ex
    return share


def adjustment_factors(dates: Sequence[date], actions: Sequence[CorpAction],
                       adj_type: str = "hfq") -> List[float]:
    """Each action applied exactly once, from its ex_date onward (HFQ).
    QFQ = HFQ / latest HFQ so the most recent price is unchanged."""
    if not isinstance(adj_type, str):
        raise ValueError(f"unknown adj_type: {adj_type!r} (want qfq/hfq/none)")
    adj_type = adj_type.strip().lower()
    if adj_type not in ("hfq", "qfq", "none"):
        raise ValueError(f"unknown adj_type: {adj_type!r} (want qfq/hfq/none)")
    dates = list(dates)
    if any(dates[i] > dates[i + 1] for i in range(len(dates) - 1)):
        # Cumulative scan assumes ascending dates; unsorted input silently
        # produced wrong factors. Sort upstream, don't guess here.
        raise ValueError("adjustment_factors: dates must be ascending")
    acts = sorted(actions, key=lambda a: a.ex_date)
    out, cum, i = [], 1.0, 0
    for d in dates:
        while i < len(acts) and acts[i].ex_date <= d:
            cum *= action_multiplier(acts[i])
            i += 1
        out.append(cum)
    if adj_type == "qfq" and out:
        latest = out[-1]
        out = [f / latest for f in out]
    elif adj_type == "none":
        out = [1.0] * len(out)
    return out


# ---------- point-in-time / panel ----------
def point_in_time_score(score: Optional[float], score_as_of: Optional[date],
                        bar_date: date) -> Optional[float]:
    """A score known at score_as_of may only affect bars on/after that date.
    Unknown as-of (live 'current' score) must never backfill history."""
    import math
    if score is None or score_as_of is None or bar_date < score_as_of:
        return None
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        return None
    if not math.isfinite(float(score)):
        return None
    return float(score)


def assert_panel_grouped(rows: Sequence[Dict[str, Any]], code_key: str = "symbol",
                         date_key: str = "date") -> None:
    """Guard 面板串股: within a code dates strictly increase; no interleaving back."""
    seen, last_code, last_date = set(), None, None
    for r in rows:
        code, d = r[code_key], r[date_key]
        if code != last_code:
            if code in seen:
                raise ValueError(f"panel interleaved: {code} reappears (串股风险)")
            seen.add(code)
            last_code, last_date = code, None
        if last_date is not None and d <= last_date:
            raise ValueError(f"panel dates not increasing for {code}: {d} <= {last_date}")
        last_date = d


# ---------- risk limits: single source (批次7) ----------
# 旧四套: enhanced 0.5/0.3warn、validator 总仓0.3(分母可用资金)、
# confirmation 单股0.3、RiskManager 单股0.1/总仓0.3。现统一在此定义,
# live/backtest 两档显式区分 (回测档保留原值不静默改回测结果),
# 消费方只读本表, 不得再硬编码各自限额。
RISK_LIMITS = {
    "live": {
        "max_single_position_ratio": 0.30,
        "concentration_warn_ratio": 0.20,
        "max_total_position_ratio": 0.90,
        "max_daily_loss_ratio": 0.05,
        "max_single_order_value": 10_000_000.0,
        "order_value_warn": 5_000_000.0,
        "min_cash_ratio": 0.10,
    },
    "backtest": {
        "max_single_position_ratio": 0.10,
        "concentration_warn_ratio": 0.08,
        "max_total_position_ratio": 0.30,
        "max_daily_loss_ratio": 0.05,
        "max_single_order_value": 10_000_000.0,
        "order_value_warn": 5_000_000.0,
        "min_cash_ratio": 0.0,
    },
}


def risk_limits(profile: str = "live") -> Dict[str, float]:
    if profile not in RISK_LIMITS:
        raise ValueError(f"unknown risk profile: {profile!r}")
    return dict(RISK_LIMITS[profile])


def position_direction(position_info: Any = None, default: int = 1) -> int:
    """止损/止盈方向由持仓符号定, 不由趋势定 (批次7)。

    position_info 可为数值持仓, 或含 position/quantity/qty/shares/side
    的 dict。多列互核:数量列符号冲突、side列冲突、数量与side冲突
    返回 0 未评估(调用方不得按默认方向下止损),不取首列串向。
    显式 flat/零量返回 0(空仓无方向,迭代215);仅 None/空 dict
    等无持仓信息时默认多头方向 (default)。
    """
    import math as _m
    if isinstance(default, bool) or default not in (1, -1):
        raise ValueError(f"default须1/-1: {default!r}")
    if isinstance(position_info, bool):
        return 0
    if isinstance(position_info, (int, float)):
        if not _m.isfinite(float(position_info)):
            return 0
        qty = float(position_info)
        return 0 if qty == 0 else (1 if qty > 0 else -1)
    if not isinstance(position_info, dict):
        return default if position_info is None else 0
    _signs = set()
    _has_qty = False
    for k in ("position", "quantity", "qty", "shares", "volume"):
        if position_info.get(k) is not None:
            _v = position_info[k]
            if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                    or not _m.isfinite(float(_v)):
                return 0
            _has_qty = True
            if float(_v) != 0:
                _signs.add(1 if float(_v) > 0 else -1)
    if len(_signs) > 1:
        return 0  # 数量多列符号冲突未评估
    _side_signs = set()
    _flat = False
    for k in ("side", "position_side", "direction"):
        _raw = position_info.get(k)
        if _raw is None or str(_raw).strip() == "":
            continue
        _side = str(getattr(_raw, "value", _raw)).strip().lower()
        if _side in ("short", "sell_short", "-1", "空", "空头"):
            _side_signs.add(-1)
        elif _side in ("long", "buy", "1", "多", "多头"):
            _side_signs.add(1)
        elif _side in ("flat", "empty", "0", "none"):
            _flat = True
        else:
            return 0  # 未知side未评估,不默认多头
    if len(_side_signs) > 1:
        return 0
    if _flat and (_signs or _side_signs):
        return 0  # side=flat与非零量/方向冲突未评估,不按量定方向
    if _signs and _side_signs and _signs != _side_signs:
        return 0  # 数量与side冲突未评估
    if _signs:
        return next(iter(_signs))
    if _has_qty:
        return 0  # 显式零量与 side 方向并存亦无持仓方向
    if _side_signs:
        return next(iter(_side_signs))
    if _flat or _has_qty:
        return 0  # 显式 flat/零量:空仓无方向,不默认多头
    return default


# ---------- risk: never block closing ----------
CLOSING_SIDES = {"sell", "cover", "close", "close_long", "close_short", "reduce",
                 "sell_to_close", "buy_to_cover", "buy_to_close"}  # sell_to_open是开仓,不在此列


def is_closing_order(side: Any) -> bool:
    s = getattr(side, "value", side)
    return str(s).strip().lower() in CLOSING_SIDES


def risk_gate(side: Any, circuit_breaker_tripped: bool) -> Tuple[bool, str]:
    """Circuit breakers stop opening risk; they must never trap a position."""
    from core.bool_parsing import strict_bool as _sb
    circuit_breaker_tripped = _sb(circuit_breaker_tripped)
    if circuit_breaker_tripped and not is_closing_order(side):
        return False, "circuit_breaker_opening_blocked"
    return True, "closing_always_allowed" if circuit_breaker_tripped else "ok"


# ---------- order idempotency ----------
class IdempotencyRegistry:
    """client_order_id -> order_id; retry with same key returns original, never duplicates."""

    def __init__(self, max_entries: int = 100_000):
        # 正 int 校验:bool/float/NaN/Inf/字符串不得冒充容量
        # (True==1、1.5 截断、NaN 比较恒假都会让容量门失效)
        if isinstance(max_entries, bool) \
                or type(max_entries).__name__ == 'bool_' \
                or not isinstance(max_entries, int) \
                or max_entries < 1:
            raise ValueError(
                f"max_entries must be positive int: {max_entries!r}")
        self._map: Dict[str, str] = {}
        self._lock = threading.Lock()
        self._max = max_entries

    @staticmethod
    def derive_key(account: str, symbol: str, side: str, qty: float,
                   price: Optional[float], client_nonce: str) -> str:
        # 结构化编码:每字段带类型标签,None哨兵与字面字符串
        # (含'\x00None'/'None')永不碰撞;数值用repr全精度,
        # 极小价1e-11与0不再被.10f截断成同键
        def _num(v):
            if v is None: return 'none:'
            if isinstance(v, bool) or type(v).__name__ == 'bool_':
                raise ValueError('qty/price不得bool')
            import math as _m
            import numbers as _n
            if not isinstance(v, _n.Real):
                raise ValueError(f'qty/price须数值: {v!r}')
            f = float(v)
            if not _m.isfinite(f): raise ValueError('qty/price须有限')
            if f == 0:
                f = 0.0  # -0.0与0.0同键
            return 'num:' + repr(f)
        def _str(v, lower=False, upper=False):
            if v is None: return 'none:'
            if not isinstance(v, str):
                return f'{type(v).__name__}:{v!r}'
            _t = v.strip()
            if lower: _t = _t.lower()
            if upper: _t = _t.upper()
            return 'str:' + _t
        try:
            from core.symbol_identity import canonical_key as _ck
            _sym = _ck(symbol) if symbol is not None else None
        except Exception:
            _sym = None
        _parts = [_str(account),
                  ('str:' + _sym) if _sym else _str(symbol, upper=True),
                  _str(getattr(side, 'value', side), lower=True),
                  _num(qty), _num(price), _str(client_nonce)]
        raw = '|'.join(f"{len(x)}:{x}" for x in _parts)  # 长度前缀防分隔符碰撞
        return hashlib.sha256(raw.encode()).hexdigest()[:32]

    def claim(self, key: str, order_id: str) -> Tuple[str, bool]:
        """Returns (order_id, is_new).key/order_id 须非空字符串,
        空键会让无关订单共用墓碑串号、空 order_id 冒充已建单。"""
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"key must be non-empty str: {key!r}")
        if not isinstance(order_id, str) or not order_id.strip():
            raise ValueError(
                f"order_id must be non-empty str: {order_id!r}")
        with self._lock:
            if key in self._map:
                return self._map[key], False
            if len(self._map) >= self._max:
                raise RuntimeError('IdempotencyRegistry容量满,拒绝静默遗忘墓碑')
            self._map[key] = order_id
            return order_id, True


# ---------- SQL identifiers (values must stay bound parameters) ----------
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def validate_sql_identifier(name: str, allowlist: Optional[Iterable[str]] = None) -> str:
    # iter224a:fullmatch——旧 ^...$ 的 $ 容忍尾随换行,'abc\n' 蒙混
    # 标识符门;非 str 也不强转(True/123 不得冒充标识符)。
    if not isinstance(name, str) or not _IDENT.fullmatch(name):
        raise ValueError(f"unsafe SQL identifier: {name!r}")
    if allowlist is not None and name not in set(allowlist):
        raise ValueError(f"SQL identifier not in allowlist: {name!r}")
    return name


def quote_sql_identifier(name: str, allowlist: Optional[Iterable[str]] = None) -> str:
    return '"' + validate_sql_identifier(name, allowlist) + '"'


def parse_date(v: Any) -> date:
    # iter224a:aware 时间先转 Asia/Shanghai 再取日期——旧版直接
    # .date() 取来源时区日期,'2024-01-01T20:00-05:00'(上海
    # 01-02 09:00)被记成 01-01,PIT 门把未来公告放行。
    if isinstance(v, datetime):
        if v.tzinfo is not None:
            return v.astimezone(MARKET_TZ).date()
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, bool) or v is None:
        raise ValueError(f'非法日期: {v!r}')
    _s = str(v).strip()
    # 全串校验:日期后跟垃圾后缀不得截断蒙混PIT门;ISO时间部分须真合法
    if len(_s) > 10:
        if _s[10] not in ('T', ' '):
            raise ValueError(f'非法日期: {v!r}')
        _dt = datetime.fromisoformat(_s.replace('Z', '+00:00'))
        if _dt.tzinfo is not None:
            return _dt.astimezone(MARKET_TZ).date()
        return _dt.date()
    return datetime.fromisoformat(_s[:10]).date()


def corp_action_from_dividend_event(event: Any,
                                    ref_close: Optional[float] = None
                                    ) -> CorpAction:
    """Map a DividendEvent (AKShare stock_dividend_cnftp fields) to a
    CorpAction without double counting.

    Field semantics: stock_dividend = 每股送股比例， stock_split is filled
    from 每股转增比例 (capitalisation issue, despite the name), and
    bonus_shares = 送转股比例 = 送股 + 转增. The old mapping summed
    bonus_shares + stock_dividend AND put stock_split in rights_ratio,
    counting 转增 twice and inventing a rights issue. Rights issues are
    not in this feed, so rights_ratio stays 0.
    """
    ex_raw = getattr(event, "dividend_date", None)
    if not ex_raw:
        # Never substitute announcement date for ex-date: factor would
        # jump weeks early. Caller must skip/flag this event.
        raise ValueError("dividend event missing ex-date (dividend_date)")

    def _field(_name):
        # iter224a:bool/NaN/inf/负数/字符串拒绝——旧 float(x or 0)
        # 把 True 当送股1.0、NaN 现金直穿构造。
        import math as _m
        import numbers as _num
        _v = getattr(event, _name, None)
        if _v is None:
            return 0.0
        if isinstance(_v, bool) or type(_v).__name__ == 'bool_' \
                or not isinstance(_v, _num.Real) \
                or not _m.isfinite(float(_v)) or float(_v) < 0:
            raise ValueError(f'分红事件字段{_name}须有限非负数值: {_v!r}')
        return float(_v)

    _send = _field("stock_dividend")
    _transfer = _field("stock_split")
    _bonus_total = _field("bonus_shares")
    _sum = _send + _transfer
    # iter224a:bonus_shares(送转合计)与送+转互核——两者都非零且
    # 不一致说明字段口径冲突/别名串值,整批拒绝不取一边冒充。
    if _bonus_total > 0 and _sum > 0 \
            and abs(_bonus_total - _sum) > 1e-9:
        raise ValueError(
            f'分红送转冲突: bonus_shares={_bonus_total} != '
            f'stock_dividend+stock_split={_sum}')
    bonus = _sum if _sum > 0 else _bonus_total
    return CorpAction(
        ex_date=parse_date(ex_raw),
        cash_per_share=_field("cash_dividend"),
        bonus_ratio=bonus,
        rights_ratio=0.0,
        rights_price=0.0,
        ref_close=ref_close,
    )
