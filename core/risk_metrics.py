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


def _finite_or_nan(v):
    try:
        v=float(v)
    except (TypeError,ValueError,OverflowError):
        return float('nan')
    return v if math.isfinite(v) else float('nan')


def _scale(r):
    m=float(np.max(np.abs(r))) if r.size else 0.0
    return m if m>0 and math.isfinite(m) else 1.0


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
    if np.any(r == -1.0):
        return -1.0
    with np.errstate(over='ignore', invalid='ignore'):
        _log_growth = float(np.sum(np.log1p(r)))
        _out = math.expm1(_log_growth) if _log_growth < 709 else float('inf')
    return _finite_or_nan(_out)  # 溢出未评估NaN,不报inf冒充收益


def annualized_return(returns: Sequence[float],
                      periods_per_year: int = TRADING_DAYS) -> float:
    """Geometric (CAGR-style) annualisation of per-bar returns."""
    _check_periods(periods_per_year)
    r = clean_returns(returns)
    if r.size == 0:
        return float('nan')
    if np.any(r == -1.0):
        return -1.0
    _log_growth = float(np.sum(np.log1p(r))) * (periods_per_year / r.size)
    if _log_growth >= 709:
        return float('nan')  # 年化溢出未评估,不报inf
    return _finite_or_nan(math.expm1(_log_growth))


def volatility(returns: Sequence[float],
               periods_per_year: int = TRADING_DAYS) -> float:
    _check_periods(periods_per_year)
    r = clean_returns(returns)
    if r.size < 2:
        return float('nan')
    _sc = _scale(r)
    return _finite_or_nan(float(np.std(r / _sc, ddof=1)) * _sc
                          * math.sqrt(periods_per_year))


def sharpe_ratio(returns: Sequence[float], risk_free_rate: float = 0.02,
                 periods_per_year: int = TRADING_DAYS) -> float:
    _check_periods(periods_per_year); _check_rf(risk_free_rate)
    r = clean_returns(returns)
    if r.size < 2:
        return float('nan')
    _sc = _scale(r)
    _rs = r / _sc
    std = float(np.std(_rs, ddof=1))
    if std < 1e-12:  # 零/近零方差Sharpe未定义:NaN未评估,不报假零
        return float('nan')
    _excess_scaled = float(np.mean(_rs)) - (risk_free_rate / periods_per_year) / _sc
    return _finite_or_nan(_excess_scaled / std * math.sqrt(periods_per_year))


def downside_deviation(returns: Sequence[float], target: float = 0.0,
                       periods_per_year: int = TRADING_DAYS) -> float:
    """Annualised downside deviation, denominator = all observations."""
    _check_periods(periods_per_year)
    if isinstance(target, bool) or not isinstance(target, (int, float)) or not math.isfinite(target):
        raise ValueError(f'target must be finite: {target!r}')
    r = clean_returns(returns)
    if r.size == 0:
        return float('nan')
    _sc = max(_scale(r), abs(float(target)), 1e-300)
    downside = np.minimum(r / _sc - target / _sc, 0.0)
    return _finite_or_nan(math.sqrt(float(np.mean(downside ** 2))) * _sc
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
    if dd == 0.0 or not math.isfinite(dd):
        # 下行偏差为零且均值>目标:数学上inf(summarize转None+degraded);
        # dd非有限(溢出)未评估NaN
        if not math.isfinite(dd):
            return float('nan')
        return float("inf") if float(np.mean(r / _scale(r))) > target / _scale(r) else 0.0
    _sc = _scale(r)
    excess_annual = (float(np.mean(r / _sc)) - target / _sc) * periods_per_year
    return _finite_or_nan(excess_annual / (dd / _sc))


def drawdown_series(returns: Sequence[float]) -> np.ndarray:
    """Drawdown per bar (<=0), peak seeded with starting equity 1.0."""
    _obj = np.asarray(returns, dtype=object)
    if _obj.ndim > 1 or any(isinstance(v,(bool,np.bool_,str)) for v in _obj.ravel()):
        raise ValueError('returns须一维数值,矩阵/bool/字符串拒绝ravel拼序列')
    r = clean_returns(returns)  # <-100% 拒绝,NaN/inf 剔除口径统一
    if r.size == 0:
        return np.empty(0, dtype=float)
    # 对数权益防cumprod溢出inf/inf=NaN假回撤;单期-100%后权益恒0
    with np.errstate(divide='ignore', invalid='ignore'):
        _log_eq = np.cumsum(np.log1p(r))
        _log_peak = np.maximum.accumulate(
            np.concatenate(([0.0], _log_eq)))
        _log_peak = np.maximum(_log_peak[:-1], _log_eq)
        _diff = _log_eq - _log_peak
        dd = np.where(np.isfinite(_diff), np.expm1(np.minimum(_diff, 0.0)), -1.0)
    return np.clip(dd, -1.0, 0.0)


def max_drawdown(returns: Sequence[float]) -> float:
    """Positive fraction, e.g. 0.5 for a 50% peak-to-trough loss."""
    dd = drawdown_series(returns)
    if dd.size == 0:
        return float('nan')
    return float(-np.min(dd)) + 0.0


def max_drawdown_duration(returns: Sequence[float]):
    """Longest consecutive underwater spell, in bars;空样本None未评估。"""
    dd = drawdown_series(returns)
    if dd.size == 0:
        return None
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
        if not math.isfinite(ann):
            return float('nan')
        return float("inf") if ann > 0 else 0.0
    return _finite_or_nan(annualized_return(returns, periods_per_year) / mdd)


def var_cvar(returns: Sequence[float], confidence: float = 0.95
             ) -> Tuple[float, float]:
    """Historical VaR/CVaR as signed loss fractions (negative = gain)."""
    import numbers as _num
    if isinstance(confidence, bool) or type(confidence).__name__ == 'bool_' \
            or not isinstance(confidence, _num.Real) \
            or not math.isfinite(float(confidence)) \
            or not (0.0 < float(confidence) < 1.0):
        raise ValueError(f"confidence must be numeric in (0,1): {confidence!r}")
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
    _sc = _scale(ordered)
    tail_sum = float(np.sum(ordered[:full] / _sc))
    if frac > 0 and full < ordered.size:
        tail_sum += frac * float(ordered[full] / _sc)
    cvar = -(tail_sum / tail_mass) * _sc if tail_mass > 0 else -threshold
    return _finite_or_nan(-threshold), _finite_or_nan(cvar)


def omega_ratio(returns: Sequence[float], threshold: float = 0.0) -> float:
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not math.isfinite(threshold):
        raise ValueError(f'threshold must be finite: {threshold!r}')
    r = clean_returns(returns)
    if r.size == 0:
        return float('nan')
    _sc = max(_scale(r), abs(float(threshold)), 1e-300)
    excess = r / _sc - threshold / _sc
    gains = float(np.sum(excess[excess > 0]))
    losses = float(-np.sum(excess[excess < 0]))
    if losses == 0.0:
        return float("inf") if gains > 0 else 0.0
    return _finite_or_nan(gains / losses)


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
    # 原始不等长拒绝:各自 clean_returns 独立丢 NaN 后等长是错位
    # 配对(异期收益拼 beta),不得交付
    if _ra.size != _ba.size:
        raise ValueError(
            f'beta_alpha原始序列不等长拒绝错位配对: {_ra.size} vs {_ba.size}')
    if not (np.isfinite(_ra)==np.isfinite(_ba)).all():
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
    _sr, _sb = _scale(r), _scale(b)
    er = r / _sr - daily_rf / _sr
    eb = b / _sb - daily_rf / _sb
    var_b = float(np.var(eb, ddof=1))
    if var_b == 0.0 or not math.isfinite(var_b):
        raise ValueError('基准方差为零beta未评估不报假零')
    cov = float(np.cov(er, eb, ddof=1)[0, 1])
    beta = (cov / var_b) * (_sr / _sb)
    alpha_daily = float(np.mean(er) - (cov / var_b) * np.mean(eb)) * _sr
    _beta, _alpha = _finite_or_nan(beta), _finite_or_nan(alpha_daily * periods_per_year)
    if not (math.isfinite(_beta) and math.isfinite(_alpha)):
        raise ValueError('beta/alpha溢出未评估不报inf/假零')
    return _beta, _alpha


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
        "max_drawdown_duration": (float(max_drawdown_duration(r))
                                  if max_drawdown_duration(r) is not None else None),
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
    _extra_none = sum(1 for k in ('sortino_ratio','calmar_ratio','omega_ratio',
                                  'downside_deviation','var_95','cvar_95',
                                  'var_99','cvar_99','max_drawdown_duration')
                      if _out.get(k) is None)
    _below = bool(r.size and np.any(r < -1.0))
    # assessed/degraded 口径统一:assessed=True 仅当完整评估
    # (核心+扩展指标齐全、零丢弃、覆盖满);任一降级因素存在时
    # assessed=False,degraded=True,核心是否可读由 core_assessed/
    # partially_assessed 披露,丢弃数 dropped_nonfinite 不丢。
    _degraded = bool(_core_none or _extra_none or _below or _dropped > 0)
    _core_assessed = bool(r.size >= 2 and _core_none == 0 and not _below)
    _out["degraded"] = _degraded
    _out["coverage"] = float(r.size/_raw.size) if _raw.size else 0.0
    _out["core_assessed"] = _core_assessed
    _out["partially_assessed"] = bool(_core_assessed and _degraded)
    _out["assessed"] = bool(_core_assessed and not _degraded)
    _out["sample_size"] = int(r.size)
    return _out
