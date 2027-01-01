"""Unified backtest risk/return metrics: single source, pure numpy.

Conventions (daily bars, ``periods_per_year=252`` unless stated):
- annualized return is GEOMETRIC: ``(prod(1+r))**(252/n) - 1``. The old
  ``(1+mean(r))**252 - 1`` reported 0% for a +/-10% alternating series whose
  true annualised return is about -72%.
- Sharpe: ``mean(r - rf/252) / std(r, ddof=1) * sqrt(252)`` (sample std).
- Sortino: downside deviation over ALL observations,
  ``sqrt(mean(min(0, r - rf/252)**2))`` -- not only down days (that inflates
  the denominator by ``sqrt(n / n_down)``).
- Max drawdown includes the starting equity (peak = 1.0 before bar 1), so a
  -50% first bar is a 50% drawdown, not 0%.
- VaR/CVaR are signed losses: ``-percentile(r, 5)``; an all-gain sample has
  negative VaR (a gain), never a fabricated positive loss via ``abs()``.
- Beta uses matching ddof for covariance and variance.

NaN/inf returns are dropped before computing (callers that must not silently
drop should validate upstream). Empty input yields NaN (unassessed) / empty arrays; summarize maps to None.
"""
from __future__ import annotations

import math
from typing import Dict, Sequence, Tuple

import numpy as np

__all__ = [
    "clean_returns", "total_return", "annualized_return", "volatility",
    "sharpe_ratio", "downside_deviation", "sortino_ratio", "drawdown_series",
    "max_drawdown", "max_drawdown_duration", "calmar_ratio", "var_cvar",
    "omega_ratio", "beta_alpha", "summarize_returns",
]

TRADING_DAYS = 252


def _check_periods(periods_per_year: int) -> int:
    if isinstance(periods_per_year, bool) or not isinstance(periods_per_year, (int, float)) \
            or not math.isfinite(periods_per_year) \
            or float(periods_per_year) != int(periods_per_year) \
            or not (1 <= int(periods_per_year) <= 10_000_000):
        raise ValueError(f"periods_per_year must be positive int: {periods_per_year!r}")
    return int(periods_per_year)


def _check_rf(risk_free_rate: float) -> float:
    if isinstance(risk_free_rate, bool) or not isinstance(risk_free_rate, (int, float)) or not math.isfinite(risk_free_rate):
        raise ValueError(f"risk_free_rate must be finite: {risk_free_rate!r}")
    return float(risk_free_rate)


def clean_returns(returns: Sequence[float]) -> np.ndarray:
    _obj = np.asarray(returns, dtype=object)
    if _obj.ndim > 1:
        raise ValueError('returns须一维,多资产矩阵不得ravel拼成单序列')
    if any(isinstance(v, (bool, np.bool_, str)) for v in _obj.ravel()):
        raise ValueError('returns含bool/字符串,拒绝当数值收益')
    r = np.asarray(returns, dtype=float).ravel()
    r = r[np.isfinite(r)]
    if np.any(r < -1.0):
        raise ValueError('单期收益<-100%非法,拒绝符号翻转掩盖爆仓')
    return r


def total_return(returns: Sequence[float]) -> float:
    r = clean_returns(returns)
    if r.size == 0:
        return float('nan')  # 空输入未评估不报0
    return float(np.prod(1.0 + r) - 1.0)


def annualized_return(returns: Sequence[float],
                      periods_per_year: int = TRADING_DAYS) -> float:
    """Geometric (CAGR-style) annualisation of per-bar returns."""
    _check_periods(periods_per_year)
    r = clean_returns(returns)
    if r.size == 0:
        return float('nan')
    growth = float(np.prod(1.0 + r))
    if growth <= 0.0:
        return -1.0
    return float(growth ** (periods_per_year / r.size) - 1.0)


def volatility(returns: Sequence[float],
               periods_per_year: int = TRADING_DAYS) -> float:
    _check_periods(periods_per_year)
    r = clean_returns(returns)
    if r.size < 2:
        return float('nan')
    return float(np.std(r, ddof=1) * math.sqrt(periods_per_year))


def sharpe_ratio(returns: Sequence[float], risk_free_rate: float = 0.02,
                 periods_per_year: int = TRADING_DAYS) -> float:
    _check_periods(periods_per_year); _check_rf(risk_free_rate)
    r = clean_returns(returns)
    if r.size < 2:
        return float('nan')
    excess = r - risk_free_rate / periods_per_year
    std = float(np.std(r, ddof=1))
    if std < 1e-12:  # constant returns: float residue gave Sharpe 8.6e16
        return 0.0
    return float(np.mean(excess) / std * math.sqrt(periods_per_year))


def downside_deviation(returns: Sequence[float], target: float = 0.0,
                       periods_per_year: int = TRADING_DAYS) -> float:
    """Annualised downside deviation, denominator = all observations."""
    _check_periods(periods_per_year)
    if isinstance(target, bool) or not isinstance(target, (int, float)) or not math.isfinite(target):
        raise ValueError(f'target must be finite: {target!r}')
    r = clean_returns(returns)
    if r.size == 0:
        return float('nan')
    downside = np.minimum(r - target, 0.0)
    return float(math.sqrt(float(np.mean(downside ** 2)))
                 * math.sqrt(periods_per_year))


def sortino_ratio(returns: Sequence[float], risk_free_rate: float = 0.02,
                  periods_per_year: int = TRADING_DAYS) -> float:
    _check_periods(periods_per_year); _check_rf(risk_free_rate)
    r = clean_returns(returns)
    if r.size == 0:
        return float('nan')
    target = risk_free_rate / periods_per_year
    dd = downside_deviation(r, target=target,
                            periods_per_year=periods_per_year)
    if dd < 1e-12:
        return float("inf") if float(np.mean(r)) > target else 0.0
    excess_annual = float(np.mean(r) - target) * periods_per_year
    return float(excess_annual / dd)


def drawdown_series(returns: Sequence[float]) -> np.ndarray:
    """Drawdown per bar (<=0), peak seeded with starting equity 1.0."""
    _obj = np.asarray(returns, dtype=object)
    if _obj.ndim > 1 or any(isinstance(v,(bool,np.bool_,str)) for v in _obj.ravel()):
        raise ValueError('returns须一维数值,矩阵/bool/字符串拒绝ravel拼序列')
    r = clean_returns(returns)  # <-100% 拒绝,NaN/inf 剔除口径统一
    if r.size == 0:
        return np.empty(0, dtype=float)
    equity = np.cumprod(1.0 + r)
    peak = np.maximum.accumulate(np.concatenate(([1.0], equity)))[:-1]
    peak = np.maximum(peak, equity)  # current bar can be the new peak
    with np.errstate(divide="ignore", invalid="ignore"):
        dd = np.where(peak > 0, equity / peak - 1.0, 0.0)
    return dd


def max_drawdown(returns: Sequence[float]) -> float:
    """Positive fraction, e.g. 0.5 for a 50% peak-to-trough loss."""
    dd = drawdown_series(returns)
    if dd.size == 0:
        return float('nan')
    return float(-np.min(dd))


def max_drawdown_duration(returns: Sequence[float]) -> int:
    """Longest consecutive underwater spell, in bars."""
    dd = drawdown_series(returns)
    longest = current = 0
    for v in dd:
        current = current + 1 if v < 0 else 0
        longest = max(longest, current)
    return int(longest)


def calmar_ratio(returns: Sequence[float],
                 periods_per_year: int = TRADING_DAYS) -> float:
    _check_periods(periods_per_year)
    mdd = max_drawdown(returns)
    if mdd != mdd:
        return float('nan')
    if mdd < 1e-12:
        ann = annualized_return(returns, periods_per_year)
        return float("inf") if ann > 0 else 0.0
    return float(annualized_return(returns, periods_per_year) / mdd)


def var_cvar(returns: Sequence[float], confidence: float = 0.95
             ) -> Tuple[float, float]:
    """Historical VaR/CVaR as signed loss fractions (negative = gain)."""
    if not (0.0 < float(confidence) < 1.0):
        raise ValueError(f"confidence must be in (0,1): {confidence!r}")
    r = clean_returns(returns)
    if r.size == 0:
        return float('nan'), float('nan')
    pct = (1.0 - confidence) * 100.0
    threshold = float(np.percentile(r, pct))
    # Q20: mass-weighted expected shortfall. Taking every return
    # <= threshold lets ties at the threshold (e.g. many 0% bars)
    # inflate the tail mass beyond alpha and dilute CVaR toward the
    # threshold. Weight the boundary value fractionally so the tail
    # mass is exactly alpha = 1-confidence.
    alpha = 1.0 - float(confidence)
    ordered = np.sort(r)
    tail_mass = alpha * ordered.size
    full = int(np.floor(tail_mass))
    frac = tail_mass - full
    tail_sum = float(np.sum(ordered[:full]))
    if frac > 0 and full < ordered.size:
        tail_sum += frac * float(ordered[full])
    cvar = -(tail_sum / tail_mass) if tail_mass > 0 else -threshold
    return -threshold, float(cvar)


def omega_ratio(returns: Sequence[float], threshold: float = 0.0) -> float:
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not math.isfinite(threshold):
        raise ValueError(f'threshold must be finite: {threshold!r}')
    r = clean_returns(returns)
    if r.size == 0:
        return float('nan')
    excess = r - threshold
    gains = float(np.sum(excess[excess > 0]))
    losses = float(-np.sum(excess[excess < 0]))
    if losses == 0.0:
        return float("inf") if gains > 0 else 0.0
    return gains / losses


def beta_alpha(returns: Sequence[float], benchmark_returns: Sequence[float],
               risk_free_rate: float = 0.02,
               periods_per_year: int = TRADING_DAYS) -> Tuple[float, float]:
    """(beta, annualised alpha) with matching-ddof cov/var."""
    _check_periods(periods_per_year); _check_rf(risk_free_rate)
    for _seq in (returns, benchmark_returns):
        _o = np.asarray(_seq, dtype=object)
        if _o.ndim > 1 or any(isinstance(v,(bool,np.bool_,str)) for v in _o.ravel()):
            raise ValueError('beta_alpha须一维数值序列')
    # Series 带索引须同索引对齐,异期位置配对拒绝
    _ri = getattr(returns, 'index', None); _bi = getattr(benchmark_returns, 'index', None)
    if callable(_ri): _ri = None
    if callable(_bi): _bi = None
    if _ri is not None or _bi is not None:
        if _ri is None or _bi is None or list(_ri) != list(_bi):
            raise ValueError('beta_alpha带索引序列须同索引对齐,拒绝异期位置配对')
    _ra=np.asarray(returns,dtype=float).ravel(); _ba=np.asarray(benchmark_returns,dtype=float).ravel()
    if _ra.size==_ba.size and not (np.isfinite(_ra)==np.isfinite(_ba)).all():
        raise ValueError('beta_alpha NaN位置不一致拒绝错位配对')
    r = clean_returns(returns); b = clean_returns(benchmark_returns)
    if r.size != b.size:
        raise ValueError(
            f"beta_alpha needs aligned equal-length series: {r.size} vs {b.size}")
    mask = np.isfinite(r) & np.isfinite(b)
    r, b = r[mask], b[mask]
    if r.size < 2:
        raise ValueError('beta_alpha样本不足未评估')
    daily_rf = risk_free_rate / periods_per_year
    er, eb = r - daily_rf, b - daily_rf
    var_b = float(np.var(eb, ddof=1))
    if var_b == 0.0 or not math.isfinite(var_b):
        raise ValueError('基准方差为零beta未评估不报假零')
    cov = float(np.cov(er, eb, ddof=1)[0, 1])
    beta = cov / var_b
    alpha_daily = float(np.mean(er) - beta * np.mean(eb))
    return float(beta), float(alpha_daily * periods_per_year)


def summarize_returns(returns: Sequence[float], risk_free_rate: float = 0.02,
                      periods_per_year: int = TRADING_DAYS) -> Dict[str, float]:
    _check_periods(periods_per_year); _check_rf(risk_free_rate)
    r = clean_returns(returns)
    var95, cvar95 = var_cvar(r, 0.95)
    var99, cvar99 = var_cvar(r, 0.99)
    _out = {
        "total_return": total_return(r),
        "annualized_return": annualized_return(r, periods_per_year),
        "volatility": volatility(r, periods_per_year),
        "sharpe_ratio": sharpe_ratio(r, risk_free_rate, periods_per_year),
        "sortino_ratio": sortino_ratio(r, risk_free_rate, periods_per_year),
        "calmar_ratio": calmar_ratio(r, periods_per_year),
        "max_drawdown": max_drawdown(r),
        "max_drawdown_duration": float(max_drawdown_duration(r)),
        "downside_deviation": downside_deviation(
            r, target=risk_free_rate / periods_per_year,
            periods_per_year=periods_per_year),
        "var_95": var95, "cvar_95": cvar95,
        "var_99": var99, "cvar_99": cvar99,
        "omega_ratio": omega_ratio(r),
    }
    # 非有限(全盈利Sortino/Calmar/Omega=inf)与样本不足不冒充已评估指标
    _out = {k: (float(v) if isinstance(v,(int,float)) and math.isfinite(float(v)) else None)
            for k, v in _out.items()}
    _raw = np.asarray(returns, dtype=object).ravel()
    _dropped = int(_raw.size - r.size)
    _out["dropped_nonfinite"] = _dropped
    _core_none = sum(1 for k in ('total_return','annualized_return','volatility','sharpe_ratio','max_drawdown') if _out.get(k) is None)
    _below = bool(r.size and np.any(r < -1.0))
    _out["degraded"] = bool(_core_none or _below or (_raw.size and _dropped/_raw.size > 0.05))
    _out["coverage"] = float(r.size/_raw.size) if _raw.size else 0.0
    _out["assessed"] = bool(r.size >= 2 and (not _raw.size or r.size/_raw.size >= 0.9) and _core_none == 0 and not _below)
    _out["sample_size"] = int(r.size)
    return _out
