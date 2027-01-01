from loguru import logger
"""
专业级回测性能优化器模块
提供向量化计算、并行处理、内存优化等高性能回测功能
对标行业专业软件标准
"""

import numpy as np
import pandas as pd
import numba
from numba import jit, prange, njit
from typing import Dict, List, Optional, Any, Tuple, Union, Callable
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor, as_completed
import multiprocessing
from functools import wraps
import psutil
import gc
import warnings
from dataclasses import dataclass
from enum import Enum
from core.performance_optimizer import ProfessionalPerformanceOptimizer, OptimizationLevel
from .jit_optimizer import jit_optimizer, optimized_backtest_core
from core.cost_model import (DEFAULT_COST_MODEL, resolve_cost_model,
                             stamp_tax_rates_for_dates)
from core import risk_metrics as _rm

class BacktestOptimizationLevel(Enum):
    """回测优化级别枚举"""
    BASIC = "basic"              # 基础优化
    STANDARD = "standard"        # 标准优化
    AGGRESSIVE = "aggressive"    # 激进优化
    PROFESSIONAL = "professional"  # 专业级优化

@dataclass
class BacktestPerformanceMetrics:
    """回测性能指标数据类"""
    execution_time: float
    memory_usage: float
    cpu_usage: float
    vectorization_ratio: float
    parallel_efficiency: Optional[float]
    optimization_level: BacktestOptimizationLevel
    timestamp: datetime


def _marker_degraded(value) -> bool:
    """degraded/partial 标记 strict_bool 语义:True/1/1.0/'true'/'1'
    为降级,False/0/'false' 为未降级,None=未声明;其余歧义值
    (2/'yes'/NaN/容器) fail-closed 按降级,整数标记不得漏检。"""
    if value is None:
        return False
    from core.bool_parsing import is_valid_bool_value, strict_bool
    if is_valid_bool_value(value):
        return strict_bool(value)
    return True


def _assessed_bad(value) -> bool:
    """assessed 标记:False/0/'false' 或歧义值=未评估;None=未声明。"""
    if value is None:
        return False
    from core.bool_parsing import is_valid_bool_value, strict_bool
    if is_valid_bool_value(value):
        return not strict_bool(value)
    return True


def _run_degraded(result_data) -> bool:
    """单 run 降级判定:顶层与 result.attrs 的 degraded/partial/
    assessed/coverage 全透传互核。"""
    if not isinstance(result_data, dict):
        return False
    for _k in ('degraded', 'partial'):
        if _marker_degraded(result_data.get(_k)):
            return True
    if _assessed_bad(result_data.get('assessed')):
        return True
    _cov = result_data.get('coverage', result_data.get('returns_coverage'))
    if _cov is not None and (isinstance(_cov, bool)
                             or not isinstance(_cov, (int, float))
                             or not np.isfinite(float(_cov))
                             or not (0 <= float(_cov) <= 1)
                             or float(_cov) < 1.0):
        return True
    _attrs = getattr(result_data.get('result'), 'attrs', None)
    if isinstance(_attrs, dict):
        for _k in ('degraded', 'partial'):
            if _marker_degraded(_attrs.get(_k)):
                return True
        if _assessed_bad(_attrs.get('assessed')):
            return True
        _acov = _attrs.get('coverage', _attrs.get('returns_coverage'))
        if _acov is not None and (isinstance(_acov, bool)
                                  or not isinstance(_acov, (int, float))
                                  or not np.isfinite(float(_acov))
                                  or not (0 <= float(_acov) <= 1)
                                  or float(_acov) < 1.0):
            return True
    return False


class VectorizedBacktestEngine:
    """
    向量化回测引擎
    使用NumPy向量化操作和Numba JIT编译提升性能
    """

    def __init__(self, optimization_level: BacktestOptimizationLevel = BacktestOptimizationLevel.PROFESSIONAL):
        self.optimization_level = optimization_level
        self.logger = logger

    @staticmethod
    @njit(cache=True)  # no fastmath: NaN limit checks
    def _core_state(prices, signals, can_buy, can_sell, bar_day,
                    init_cash, init_position, init_buy_day,
                    position_size,
                    commission_pct=DEFAULT_COST_MODEL.commission_pct,
                    slippage_pct=DEFAULT_COST_MODEL.slippage_pct,
                    prev_signal=0.0,
                    min_commission=DEFAULT_COST_MODEL.min_commission,
                    stamp_tax_pct=DEFAULT_COST_MODEL.stamp_tax_pct,
                    transfer_fee_pct=DEFAULT_COST_MODEL.transfer_fee_pct,
                    allow_short=DEFAULT_COST_MODEL.allow_short,
                    lot_size=float(DEFAULT_COST_MODEL.lot_size),
                    lot_step=float(DEFAULT_COST_MODEL.lot_size),
                    prev_equity=0.0, init_pending=0.0, limit_up=None, limit_down=None,
                    stamp_rates=None, init_pending_age=0):
        """Stateful causal core: limit/suspension/T+1 gated, chunk-carryable.
        Costs mirror core.cost_model.CostModel (min commission, sell-only
        stamp, transfer fee, adverse slippage); A-share short opening is
        rejected unless allow_short. Returns positions, equity, returns,
        end_cash, end_position, end_buy_day."""
        n = len(prices)
        positions = np.zeros(n); capital = np.zeros(n); returns = np.zeros(n)
        cash = init_cash; pos = init_position; buy_day = init_buy_day
        pending = init_pending  # R3/R5: blocked carried, incl. across chunks
        pending_age = init_pending_age  # 跨块携带(迭代109:此前每块重置,小chunk永不过期)
        for i in range(n):
            price = prices[i]
            signal = prev_signal if i == 0 else signals[i-1]  # causal
            if signal == 0.0 and pending != 0.0:
                pending_age += 1
                if pending_age > 20:
                    pending = 0.0; pending_age = 0  # 陈旧被挡信号过期
                else:
                    signal = pending
            elif signal != 0.0:
                pending = 0.0; pending_age = 0
            unaffordable = False
            _pos_before = pos
            # Slippage crossing limit price = no fill (pending retry),
            # not a clamped fill at limit (erased slippage, fake fill).
            _stamp = stamp_rates[i] if stamp_rates is not None else stamp_tax_pct
            _limit_blocked = False
            if signal == 1 and pos == 0 and can_buy[i]:
                exec_price = price * (1.0 + slippage_pct)
                if limit_up is not None and limit_up[i] == limit_up[i] and exec_price > limit_up[i]:
                    _limit_blocked = True
                budget = cash * position_size
                shares = budget / (exec_price * (1.0 + commission_pct + transfer_fee_pct))
                if shares * exec_price * commission_pct < min_commission:
                    shares = (budget - min_commission) / (exec_price * (1.0 + transfer_fee_pct)) if budget > min_commission else 0.0
                shares = (lot_size + np.floor((shares - lot_size) / lot_step) * lot_step) if (lot_size > 1 and shares >= lot_size) else (0.0 if lot_size > 1 else shares)
                if _limit_blocked:
                    shares = 0.0
                if shares <= 0 and not _limit_blocked:
                    unaffordable = True
                value = shares * exec_price
                fee = (max(value * commission_pct, min_commission) + value * transfer_fee_pct) if shares > 0 else 0.0
                if shares > 0:
                    pos = shares; cash -= value + fee; buy_day = bar_day[i]
            elif signal == -1 and pos > 0 and can_sell[i] and bar_day[i] > buy_day:
                exec_price = price * (1.0 - slippage_pct)
                if limit_down is not None and limit_down[i] == limit_down[i] and exec_price < limit_down[i]:
                    _limit_blocked = True
                if not _limit_blocked:
                    value = pos * exec_price
                    fee = max(value * commission_pct, min_commission) + value * (_stamp + transfer_fee_pct)
                    cash += value - fee; pos = 0.0
            elif signal == -1 and pos == 0 and can_sell[i] and allow_short:
                exec_price = price * (1.0 - slippage_pct)
                if limit_down is not None and limit_down[i] == limit_down[i] and exec_price < limit_down[i]:
                    _limit_blocked = True
                budget = cash * position_size
                shares = budget / (exec_price * (1.0 + commission_pct + _stamp + transfer_fee_pct))
                if shares * exec_price * commission_pct < min_commission:
                    shares = (budget - min_commission) / (exec_price * (1.0 + _stamp + transfer_fee_pct)) if budget > min_commission else 0.0
                shares = (lot_size + np.floor((shares - lot_size) / lot_step) * lot_step) if (lot_size > 1 and shares >= lot_size) else (0.0 if lot_size > 1 else shares)
                if _limit_blocked:
                    shares = 0.0
                if shares <= 0 and not _limit_blocked:
                    unaffordable = True
                value = shares * exec_price
                fee = (max(value * commission_pct, min_commission) + value * (_stamp + transfer_fee_pct)) if shares > 0 else 0.0
                if shares > 0:
                    pos = -shares; cash += value - fee; buy_day = bar_day[i]
            elif signal == 1 and pos < 0 and can_buy[i] and bar_day[i] > buy_day:  # R3 cover T+1
                exec_price = price * (1.0 + slippage_pct)
                if limit_up is not None and limit_up[i] == limit_up[i] and exec_price > limit_up[i]:
                    _limit_blocked = True
                if not _limit_blocked:
                    value = abs(pos) * exec_price
                    fee = max(value * commission_pct, min_commission) + value * transfer_fee_pct
                    cash -= value + fee; pos = 0.0
            _closed_this_bar = (_pos_before != 0.0 and pos == 0.0)
            if signal != 0.0 and not _closed_this_bar and ((pos > 0 and signal == -1) or (pos < 0 and signal == 1) or (pos == 0 and signal != 0.0)):
                # desired transition did not happen (limit/suspension/T+1);
                # successful close/cover must not auto-reverse next bar
                # (aligns with risk kernel: no same-bar reversal)
                # R6: capital/lot insufficiency is not a market block;
                # do not ambush-buy later when price falls.
                if not unaffordable and not (pos == 0 and signal == -1 and not allow_short):
                    pending = signal
            positions[i] = pos
            capital[i] = cash + pos * price
            if i > 0 and capital[i-1] != 0:
                returns[i] = (capital[i] - capital[i-1]) / capital[i-1]
            elif i == 0 and prev_equity > 0:
                # Q27: first bar of a chunk earns vs the previous
                # chunk's closing equity, not a fabricated 0.
                returns[i] = (capital[i] - prev_equity) / prev_equity
        return positions, capital, returns, cash, pos, buy_day, pending, pending_age

    @staticmethod
    def _tradeability_arrays(data, prices, code=None, prev_price=None):
        from core.quant_rules import limit_prices, parse_is_st, tradeability
        n = len(prices)
        can_buy = np.ones(n, dtype=np.bool_); can_sell = np.ones(n, dtype=np.bool_)
        limit_up = np.full(n, np.nan); limit_down = np.full(n, np.nan)
        vols = data['volume'].values if 'volume' in data.columns else [None]*n
        if 'volume' in data.columns and not data['volume'].notna().any():
            vols = [None] * n  # Q2: missing volume column = unknown
        stats = data['tradestatus'].values if 'tradestatus' in data.columns else [None]*n
        _code_col = next((c for c in ('symbol','code','stock_code','ts_code') if c in data.columns), None)
        if not _code_col and not code:
            warnings.warn("回测数据无股票代码: 按主板10%涨跌停假设, "
                          "创业板/科创板/北交所/ST标的结论不可用",
                          UserWarning, stacklevel=2)
        if 'is_st' not in data.columns:
            warnings.warn("回测数据无is_st列: 按非ST涨跌停假设, "
                          "ST标的涨跌停判定不可用",
                          UserWarning, stacklevel=2)
        codes = data[_code_col].values if _code_col else [code]*n
        sts = data['is_st'].values if 'is_st' in data.columns else [False]*n
        prevs = (data['prev_close'].values if 'prev_close' in data.columns
                 else data['pre_close'].values if 'pre_close' in data.columns else None)
        for i in range(n):
            # R3: explicit prev_close column present but invalid that bar
            # (ex-div/missing) -> no limit judgment, do NOT fall back to raw
            # yesterday close (misjudges limit-down on ex-div day).
            if prevs is not None:
                prev = float(prevs[i])
                if prev != prev or prev in (float('inf'), float('-inf')) or prev <= 0:
                    prev = None
            else:
                # R6: chunk boundary carries previous chunk's last price,
                # otherwise chunk-head prev=None blocks one extra bar.
                prev = prices[i-1] if i > 0 else prev_price
            _code = codes[i]
            if isinstance(_code, float) and _code == _code:
                _code = str(int(_code)).zfill(6)
            if _code is None or str(_code).strip() in ('', 'nan', 'None'):
                _code = code
            if not _code:
                can_buy[i] = False; can_sell[i] = False
                continue  # 身份缺失bar fail-closed不交易,不编造600000
            _is_st = parse_is_st(sts[i])
            _code6 = str(_code).split('.')[0]
            t = tradeability(_code6, float(prices[i]), prev,
                             None if vols[i] is None else float(vols[i]), stats[i], _is_st)
            can_buy[i], can_sell[i] = t.can_buy, t.can_sell
            try:
                _up, _down = limit_prices(prev, _code6, _is_st) if prev is not None else (None, None)
            except ValueError:
                _up, _down = None, None  # 未知代码/坏prev:涨跌停未知,不冒充无限制成交
            if _up is not None:
                limit_up[i] = _up
            if _down is not None:
                limit_down[i] = _down
        return can_buy, can_sell, limit_up, limit_down

    @staticmethod
    def _has_bool_values(col) -> bool:
        if col.dtype == bool:
            return True
        if col.dtype == object:
            return bool(col.map(
                lambda v: isinstance(v, bool)
                or type(v).__name__ == 'bool_').any())
        return False

    @classmethod
    def _extract_prices_signals(cls, data, price_col, signal_col,
                                initial_capital, position_size):
        """风控/非风控共用入口校验:object bool价格/信号、有限正价、
        信号域、position_size/initial_capital类型域(bool/字符串不强转)。
        返回 (prices, signals);空数据返回 (empty, empty) 由调用方处理。"""
        if cls._has_bool_values(data[price_col]) \
                or cls._has_bool_values(data[signal_col]):
            raise ValueError('bool价格/信号拒绝')
        prices = data[price_col].astype(float).values
        signals = data[signal_col].astype(float).values
        if len(prices) == 0:
            return prices, signals
        if np.any(np.isnan(prices)) or np.any(np.isinf(prices)):
            raise ValueError("价格数据包含NaN或无穷大值")
        if np.any(np.isnan(signals)) or np.any(np.isinf(signals)):
            raise ValueError("信号数据包含NaN或无穷大值")
        if np.any(prices <= 0):
            raise ValueError("价格必须为正")
        import math as _math
        import numbers as _num
        if isinstance(position_size, bool) \
                or type(position_size).__name__ == 'bool_' \
                or not isinstance(position_size, _num.Real) \
                or not _math.isfinite(float(position_size)) \
                or not (0 < float(position_size) <= 1):
            raise ValueError(
                f"position_size 必须为(0,1]有限数值: {position_size!r}")
        if isinstance(initial_capital, bool) \
                or type(initial_capital).__name__ == 'bool_' \
                or not isinstance(initial_capital, _num.Real) \
                or not _math.isfinite(float(initial_capital)) \
                or float(initial_capital) <= 0:
            raise ValueError(
                f"initial_capital 必须为有限正数: {initial_capital!r}")
        if not set(np.unique(signals)).issubset({-1.0, 0.0, 1.0}):
            raise ValueError("信号只能为 -1/0/1")
        return prices, signals

    @staticmethod
    def _parse_time_axis(values, col_name):
        """解析一条时间轴。返回 ('full', DatetimeIndex) 或
        ('timeofday', 秒数组);不可解析抛ValueError不静默忽略该轴。"""
        import re as _re
        if isinstance(values, pd.DatetimeIndex):
            if values.isna().any():
                raise ValueError(f'日期索引含NaT')
            return 'full', values
        _s = values
        if pd.api.types.is_bool_dtype(_s):
            raise ValueError(f'日期列{col_name}bool口径非法')
        if pd.api.types.is_numeric_dtype(_s):
            _vals = pd.to_numeric(_s, errors='coerce')
            if _vals.isna().any() or not np.isfinite(_vals.astype(float)).all():
                raise ValueError(f'日期列{col_name}含不可解析值')
            if len(_vals) and _vals.between(19000101, 21001231).all() \
                    and (_vals == _vals.astype('int64')).all():
                _dates = pd.to_datetime(_vals.astype('int64').astype(str),
                                        format='%Y%m%d', errors='coerce')
                if _dates.isna().any():
                    raise ValueError(f'日期列{col_name}含不可解析值')
                return 'full', pd.DatetimeIndex(_dates)
            if col_name in ('timestamp', 'time') and len(_vals) \
                    and (_vals.abs() >= 1e9).all():
                _mx = float(_vals.abs().max())
                _unit = ('s' if _mx < 1e11 else 'ms' if _mx < 1e14
                         else 'us' if _mx < 1e17 else 'ns')
                return 'full', pd.DatetimeIndex(
                    pd.to_datetime(_vals, unit=_unit, errors='coerce'))
            raise ValueError(f'日期列{col_name}数值口径非法')
        _raw = list(_s)
        if _raw and all(isinstance(v, str) and _re.fullmatch(
                r'\d{1,2}:\d{2}(:\d{2}(\.\d+)?)?', v.strip())
                for v in _raw):
            _secs = []
            for v in _raw:
                _parts = v.strip().split(':')
                _secs.append(int(_parts[0]) * 3600 + int(_parts[1]) * 60
                             + (float(_parts[2]) if len(_parts) > 2 else 0))
            if any(not (0 <= x < 86400) for x in _secs):
                raise ValueError(f'时间列{col_name}含非法时刻')
            return 'timeofday', np.array(_secs, dtype=float)
        _dates = pd.to_datetime(_s, errors='coerce')
        if len(_dates) and _dates.isna().any():
            raise ValueError(f'日期列{col_name}含不可解析值')
        return 'full', pd.DatetimeIndex(_dates)

    @classmethod
    def _validate_single_symbol(cls, data, code=None):
        """单标的状态机入口门:全身份列互核(保留市场后缀)/全时间轴
        (date/trade_date/datetime/timestamp/time/DatetimeIndex)
        逐轴单调无重复、跨轴逐行互核、未来日期拒绝,防串号拼序列
        与陈旧/未来轴被首列掩盖。"""
        from core.symbol_identity import validate_identity_columns
        validate_identity_columns(data, expected=code)
        if len(data) == 0:
            return
        _axes = {}
        for _c in ('date', 'trade_date', 'datetime', 'timestamp', 'time'):
            if _c in data.columns:
                _axes[_c] = cls._parse_time_axis(data[_c], _c)
        if isinstance(data.index, pd.DatetimeIndex):
            _axes['index'] = cls._parse_time_axis(data.index, 'index')
        _full = {k: v[1] for k, v in _axes.items() if v[0] == 'full'}
        for _name, _idx in _full.items():
            if not _idx.is_monotonic_increasing or _idx.duplicated().any():
                raise ValueError(
                    f'日期轴{_name}倒序/重复,拒绝回测(防跨段拼接)')
            _mx = _idx.max()
            _now = (pd.Timestamp.now(tz=_mx.tzinfo)
                    if _mx.tzinfo is not None else pd.Timestamp.now())
            if _mx > _now + pd.Timedelta(days=1):
                raise ValueError(f'日期轴{_name}含未来日期: {_mx}')
        _names = list(_full)
        for _i in range(len(_names)):
            for _j in range(_i + 1, len(_names)):
                _a, _b = _full[_names[_i]], _full[_names[_j]]
                _an = _a.tz_convert('UTC').tz_localize(None) \
                    if _a.tz is not None else _a
                _bn = _b.tz_convert('UTC').tz_localize(None) \
                    if _b.tz is not None else _b
                if (_a.tz is None) != (_b.tz is None):
                    raise ValueError(
                        f'时间轴{_names[_i]}与{_names[_j]}时区口径冲突')
                if not (_an.normalize().values
                        == _bn.normalize().values).all():
                    raise ValueError(
                        f'时间轴{_names[_i]}与{_names[_j]}逐行日期冲突,'
                        '拒绝回测')
                _a_intra = not (_an == _an.normalize()).all()
                _b_intra = not (_bn == _bn.normalize()).all()
                if _a_intra and _b_intra and not (
                        np.abs((_an - _bn).total_seconds()) <= 1).all():
                    raise ValueError(
                        f'时间轴{_names[_i]}与{_names[_j]}逐行时刻冲突,'
                        '拒绝回测')
        for _name, (_kind, _secs) in _axes.items():
            if _kind != 'timeofday':
                continue
            for _fname, _idx in _full.items():
                _fn = _idx.tz_convert('UTC').tz_localize(None) \
                    if _idx.tz is not None else _idx
                if (_fn == _fn.normalize()).all():
                    continue  # 日期轴无时刻可核
                _fsecs = (_fn.hour * 3600 + _fn.minute * 60
                          + _fn.second + _fn.microsecond / 1e6)
                if not (np.abs(np.asarray(_fsecs, dtype=float)
                               - _secs) <= 1).all():
                    raise ValueError(
                        f'时间轴{_name}与{_fname}逐行时刻冲突,拒绝回测')

    @staticmethod
    def _bar_dates(data):
        """Per-bar dates for stamp-tax segmentation, or None."""
        for col in ('date', 'trade_date', 'datetime'):
            if col in data.columns:
                s = data[col]
                if pd.api.types.is_numeric_dtype(s):
                    if len(s.dropna()) and s.dropna().between(19000101, 21001231).all():
                        return [str(int(x)) for x in s]
                    return None
                return list(s)
        if isinstance(data.index, pd.DatetimeIndex):
            return list(data.index)
        return None

    @staticmethod
    def _bar_days_approx(data) -> bool:
        """无可解析日期时每bar独立日(T+1近似),须披露不得静默"""
        for col in ('date', 'trade_date', 'datetime'):
            if col in data.columns:
                s = data[col]
                if pd.api.types.is_numeric_dtype(s):
                    return not (len(s.dropna())
                                and s.dropna().between(19000101, 21001231).all())
                try:
                    pd.to_datetime(s)
                    return False
                except Exception:
                    return True
        if isinstance(data.index, pd.DatetimeIndex):
            return False
        try:
            _iv = [int(x) for x in data.index]
            if _iv and all(19000101 <= x <= 21001231 for x in _iv):
                return False
        except Exception:
            pass
        if pd.api.types.is_numeric_dtype(data.index):
            return True
        try:
            pd.to_datetime(data.index)
            return False
        except Exception:
            return True

    @staticmethod
    def _bar_days(data):
        for col in ('date', 'trade_date', 'datetime'):
            if col in data.columns:
                s = data[col]
                # int YYYYMMDD: pd.to_datetime(int) parses as ns epoch,
                # collapsing all bars to one day and locking T+1 forever.
                if pd.api.types.is_numeric_dtype(s):
                    if len(s.dropna()) and s.dropna().between(19000101,21001231).all():
                        s = s.astype('Int64').astype(str)
                        return pd.to_datetime(s, format='%Y%m%d').dt.date.map(
                            lambda d: d.toordinal()).values.astype(np.int64)
                    # R6: plain numeric bar ids are not epoch ns; each bar
                    # is its own day for T+1 purposes.
                    return np.arange(len(data), dtype=np.int64)
                return pd.to_datetime(s).dt.date.map(lambda d: d.toordinal()).values.astype(np.int64)
        if isinstance(data.index, pd.DatetimeIndex):
            return data.index.date.map(lambda d: d.toordinal()).values.astype(np.int64) \
                if hasattr(data.index.date, 'map') else np.array(
                    [d.toordinal() for d in data.index.date], dtype=np.int64)
        # int YYYYMMDD index: to_datetime would parse as ns epoch
        try:
            _iv = [int(x) for x in data.index]
            if _iv and all(19000101 <= x <= 21001231 for x in _iv):
                return pd.to_datetime([str(x) for x in _iv], format='%Y%m%d').date.map(
                    lambda d: d.toordinal()).values.astype(np.int64) if hasattr(pd.to_datetime([str(_iv[0])], format='%Y%m%d'), 'date') else np.array(
                    [d.toordinal() for d in pd.to_datetime([str(x) for x in _iv], format='%Y%m%d').date], dtype=np.int64)
        except Exception:
            pass
        # R6: RangeIndex/plain numeric index must not parse as epoch ns
        # (all bars same day -> T+1 locks forever). No date information
        # exists, so each bar is treated as a distinct day.
        if pd.api.types.is_numeric_dtype(data.index):
            return np.arange(len(data), dtype=np.int64)
        try:
            idx = pd.to_datetime(data.index)
            return np.array([d.toordinal() for d in idx.date], dtype=np.int64)
        except Exception:
            return np.arange(len(data), dtype=np.int64)

    @staticmethod
    @njit(cache=True)  # no fastmath: NaN limit checks
    def _vectorized_backtest_with_risk(
        prices: np.ndarray, signals: np.ndarray,
        initial_capital: float, position_size: float,
        commission_pct: float, slippage_pct: float,
        stop_loss_pct: float, take_profit_pct: float,
        max_holding_periods: int,
        min_commission: float = DEFAULT_COST_MODEL.min_commission,
        stamp_tax_pct: float = DEFAULT_COST_MODEL.stamp_tax_pct,
        transfer_fee_pct: float = DEFAULT_COST_MODEL.transfer_fee_pct,
        allow_short: bool = DEFAULT_COST_MODEL.allow_short,
        lot_size: float = float(DEFAULT_COST_MODEL.lot_size),
        lot_step: float = float(DEFAULT_COST_MODEL.lot_size),
        can_buy: np.ndarray = None, can_sell: np.ndarray = None,
        bar_day: np.ndarray = None, limit_up: np.ndarray = None,
        limit_down: np.ndarray = None, stamp_rates: np.ndarray = None
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Risk-exit njit core. Costs mirror core.cost_model.CostModel;
        A-share short opening rejected unless allow_short.
        stop/take/holding < 0 disables that exit."""
        n = len(prices)
        positions = np.zeros(n)
        capital = np.zeros(n)
        returns = np.zeros(n)
        exit_reasons = np.zeros(n)
        holding_periods = np.zeros(n, dtype=np.int64)
        capital[0] = initial_capital
        current_position = 0.0
        current_capital = initial_capital
        entry_price = 0.0
        holding_days = 0
        buy_day = -1
        pending = 0.0  # R5: blocked signal carried (mirror _core_state)
        pending_age = 0
        pending_risk_exit = False  # R5: blocked stop/take/holding exit intent
        pending_risk_reason = 0  # 台账 B7: 止损/止盈收盘触发, 次 bar 成交
        use_stop_loss = stop_loss_pct >= 0
        use_take_profit = take_profit_pct >= 0
        use_max_holding = max_holding_periods >= 0
        for i in range(1, n):
            price = prices[i]
            signal = signals[i-1]  # causal: signal from prior bar, execute this bar
            if signal == 0.0 and pending != 0.0:
                pending_age += 1
                if pending_age > 20:
                    pending = 0.0; pending_age = 0  # 陈旧被挡信号过期
                else:
                    signal = pending
            elif signal != 0.0:
                pending = 0.0; pending_age = 0
            exit_reason = 0
            unaffordable = False
            if current_position != 0:
                holding_days += 1
                holding_periods[i] = holding_days
            else:
                holding_days = 0
                holding_periods[i] = 0
            # risk exits (sell long = stamp side; cover short = buy side)
            _trig_long = current_position > 0 and ((use_stop_loss and price <= entry_price * (1 - stop_loss_pct)) or \
                   (use_take_profit and price >= entry_price * (1 + take_profit_pct)))
            _just_triggered = False
            _trig_short = current_position < 0 and ((use_stop_loss and price >= entry_price * (1 + stop_loss_pct)) or \
                   (use_take_profit and price <= entry_price * (1 - take_profit_pct)))
            if _trig_short and not pending_risk_exit:
                pending_risk_exit = True
                pending_risk_reason = 1 if (use_stop_loss and price >= entry_price * (1 + stop_loss_pct)) else 2
                _just_triggered = True
            if _trig_long and not pending_risk_exit:
                # 收盘价触发只能次 bar 成交, 同 bar 收盘成交是假成交
                pending_risk_exit = True
                pending_risk_reason = 1 if (use_stop_loss and price <= entry_price * (1 - stop_loss_pct)) else 2
                _just_triggered = True
            _risk_long = current_position > 0 and ((use_max_holding and holding_days >= max_holding_periods) or pending_risk_exit) and not _just_triggered
            if _risk_long and (pending_risk_reason != 0 or (use_max_holding and holding_days >= max_holding_periods)):
                if (can_sell is None or can_sell[i]) and (bar_day is None or bar_day[i] > buy_day):
                    exit_reason = pending_risk_reason if pending_risk_reason != 0 else 3
                    exec_price = price * (1.0 - slippage_pct)
                    if limit_down is not None and limit_down[i] == limit_down[i] and exec_price < limit_down[i]:
                        # slippage crosses limit-down: no fill, exit
                        # intent stays pending (not clamped fake fill)
                        pending_risk_exit = True
                        exit_reason = 0
                    else:
                        _st = stamp_rates[i] if stamp_rates is not None else stamp_tax_pct
                        value = current_position * exec_price
                        fee = max(value * commission_pct, min_commission) + value * (_st + transfer_fee_pct)
                        current_capital += value - fee
                        current_position = 0.0
                        pending_risk_exit = False
                        pending_risk_reason = 0
                else:
                    pending_risk_exit = True  # R5: 跌停挡住止损,意图不消失
            elif current_position < 0 and ((use_max_holding and holding_days >= max_holding_periods) or pending_risk_exit) and not _just_triggered:
                if (can_buy is None or can_buy[i]) and (bar_day is None or bar_day[i] > buy_day):
                    exit_reason = pending_risk_reason if pending_risk_reason != 0 else 3
                    exec_price = price * (1.0 + slippage_pct)
                    if limit_up is not None and limit_up[i] == limit_up[i] and exec_price > limit_up[i]:
                        pending_risk_exit = True
                        exit_reason = 0
                    else:
                        value = abs(current_position) * exec_price
                        fee = max(value * commission_pct, min_commission) + value * transfer_fee_pct
                        current_capital -= value + fee
                        current_position = 0.0
                        pending_risk_exit = False
                        pending_risk_reason = 0
                else:
                    pending_risk_exit = True
            # signal exits (previously a -1 signal never closed a long here;
            # only risk exits did). No same-bar reversal after a signal exit.
            if current_position > 0 and signal == -1 and (can_sell is None or can_sell[i]) and (bar_day is None or bar_day[i] > buy_day):
                exec_price = price * (1.0 - slippage_pct)
                if limit_down is not None and limit_down[i] == limit_down[i] and exec_price < limit_down[i]:
                    pass  # limit-blocked: pending logic below retries
                else:
                    _st = stamp_rates[i] if stamp_rates is not None else stamp_tax_pct
                    value = current_position * exec_price
                    fee = max(value * commission_pct, min_commission) + value * (_st + transfer_fee_pct)
                    current_capital += value - fee
                    current_position = 0.0
                    pending_risk_exit = False
                    pending_risk_reason = 0
                    exit_reason = 4
            elif current_position < 0 and signal == 1 and (can_buy is None or can_buy[i]) and (bar_day is None or bar_day[i] > buy_day):
                exec_price = price * (1.0 + slippage_pct)
                if limit_up is not None and limit_up[i] == limit_up[i] and exec_price > limit_up[i]:
                    pass
                else:
                    value = abs(current_position) * exec_price
                    fee = max(value * commission_pct, min_commission) + value * transfer_fee_pct
                    current_capital -= value + fee
                    current_position = 0.0
                    pending_risk_exit = False
                    pending_risk_reason = 0
                    exit_reason = 4
            elif current_position == 0 and exit_reason == 0:  # one txn/bar: no same-bar re-entry after any exit
                if signal == 1 and (can_buy is None or can_buy[i]):
                    exec_price = price * (1.0 + slippage_pct)
                    _lb = limit_up is not None and limit_up[i] == limit_up[i] and exec_price > limit_up[i]
                    budget = current_capital * position_size
                    shares = budget / (exec_price * (1.0 + commission_pct + transfer_fee_pct))
                    if shares * exec_price * commission_pct < min_commission:
                        shares = (budget - min_commission) / (exec_price * (1.0 + transfer_fee_pct)) if budget > min_commission else 0.0
                    shares = (lot_size + np.floor((shares - lot_size) / lot_step) * lot_step) if (lot_size > 1 and shares >= lot_size) else (0.0 if lot_size > 1 else shares)
                    if _lb:
                        shares = 0.0
                    if shares <= 0 and not _lb:
                        unaffordable = True
                    value = shares * exec_price
                    fee = (max(value * commission_pct, min_commission) + value * transfer_fee_pct) if shares > 0 else 0.0
                    current_position = shares
                    current_capital -= value + fee
                    if shares > 0:
                        entry_price = exec_price
                        buy_day = bar_day[i] if bar_day is not None else i
                    holding_days = 0
                elif signal == -1 and allow_short and (can_sell is None or can_sell[i]):
                    exec_price = price * (1.0 - slippage_pct)
                    _lb = limit_down is not None and limit_down[i] == limit_down[i] and exec_price < limit_down[i]
                    _st = stamp_rates[i] if stamp_rates is not None else stamp_tax_pct
                    budget = current_capital * position_size
                    shares = budget / (exec_price * (1.0 + commission_pct + _st + transfer_fee_pct))
                    if shares * exec_price * commission_pct < min_commission:
                        shares = (budget - min_commission) / (exec_price * (1.0 + _st + transfer_fee_pct)) if budget > min_commission else 0.0
                    shares = (lot_size + np.floor((shares - lot_size) / lot_step) * lot_step) if (lot_size > 1 and shares >= lot_size) else (0.0 if lot_size > 1 else shares)
                    if _lb:
                        shares = 0.0
                    if shares <= 0 and not _lb:
                        unaffordable = True
                    value = shares * exec_price
                    fee = (max(value * commission_pct, min_commission) + value * (_st + transfer_fee_pct)) if shares > 0 else 0.0
                    current_position = -shares
                    current_capital += value - fee
                    if shares > 0:
                        entry_price = exec_price
                        buy_day = bar_day[i] if bar_day is not None else i
                    holding_days = 0
            if signal != 0.0 and exit_reason == 0 and ((current_position > 0 and signal == -1) or (current_position < 0 and signal == 1) or (current_position == 0 and signal != 0.0)):
                if not unaffordable and not (current_position == 0 and signal == -1 and not allow_short):
                    pending = signal  # R5/R6: market-blocked only
            positions[i] = current_position
            capital[i] = current_capital + current_position * price
            exit_reasons[i] = exit_reason
            if i > 0 and capital[i-1] != 0:
                returns[i] = (capital[i] - capital[i-1]) / capital[i-1]
        return positions, capital, returns, exit_reasons, holding_periods

    def run_vectorized_backtest_with_risk(
        self, data: pd.DataFrame, signal_col: str = 'signal',
        price_col: str = 'close', initial_capital: float = 100000,
        position_size: float = 1.0, commission_pct: float = None,
        slippage_pct: float = None, stop_loss_pct: Optional[float] = None,
        take_profit_pct: Optional[float] = None,
        max_holding_periods: Optional[int] = None,
        min_commission: float = None, stamp_tax_pct: float = None,
        transfer_fee_pct: float = None, allow_short: bool = None,
        lot_size: int = None, cost_model=None, code=None
    ) -> pd.DataFrame:
        """
        运行支持止损/止盈/持有期的向量化回测

        Args:
            data: 回测数据
            signal_col: 信号列名
            price_col: 价格列名
            initial_capital: 初始资金
            position_size: 仓位大小
            commission_pct: 手续费比例
            slippage_pct: 滑点比例
            stop_loss_pct: 止损比例
            take_profit_pct: 止盈比例
            max_holding_periods: 最大持有期

        Returns:
            pd.DataFrame: 回测结果
        """
        try:
            self._validate_single_symbol(data, code)
            prices, signals = self._extract_prices_signals(
                data, price_col, signal_col, initial_capital, position_size)
            if len(prices) == 0:
                result = data.copy()
                for _c in ('position','capital','returns','cumulative_returns','exit_reason','holding_periods'):
                    result[_c] = np.zeros(0)
                result.attrs['position_semantics'] = 'all_in_all_out'; result.attrs['pending_expiry_bars'] = 20
                result.attrs['empty_data'] = True
                return result

            import math as _math2
            for _nm,_v in (('stop_loss_pct',stop_loss_pct),('take_profit_pct',take_profit_pct)):
                if _v is not None and (isinstance(_v,bool) or not _math2.isfinite(float(_v)) or not (0 < float(_v) < 1)):
                    raise ValueError(f"{_nm} 必须为(0,1)有限比例")
            sl_pct = -1.0 if stop_loss_pct is None else float(stop_loss_pct)
            tp_pct = -1.0 if take_profit_pct is None else float(take_profit_pct)
            if max_holding_periods is not None and (
                    isinstance(max_holding_periods, bool)
                    or not isinstance(max_holding_periods, int)
                    or max_holding_periods <= 0):
                raise ValueError("max_holding_periods 必须为正整数或None")
            max_hp = -1 if max_holding_periods is None else int(max_holding_periods)

            cm = resolve_cost_model(cost_model, commission_pct=commission_pct,
                slippage_pct=slippage_pct, min_commission=min_commission,
                stamp_tax_pct=stamp_tax_pct, transfer_fee_pct=transfer_fee_pct,
                allow_short=allow_short, lot_size=lot_size)
            _cb, _cs, _lu, _ld = self._tradeability_arrays(data, prices, code)
            positions, capital, returns, exit_reasons, holding_periods = self._vectorized_backtest_with_risk(
                prices, signals, initial_capital, position_size,
                cm.commission_pct, cm.slippage_pct, sl_pct, tp_pct, max_hp,
                cm.min_commission, cm.stamp_tax_pct, cm.transfer_fee_pct,
                cm.allow_short, float(cm.lot_size), cm.effective_lot_step, _cb, _cs,
                self._bar_days(data), _lu, _ld,
                stamp_tax_rates_for_dates(self._bar_dates(data),
                                          cm.stamp_tax_pct)
            )

            result = data.copy()
            result['position'] = positions
            result['capital'] = capital
            result['returns'] = returns
            result['exit_reason'] = exit_reasons
            result['holding_periods'] = holding_periods
            result['cumulative_returns'] = np.cumprod(1.0 + returns) - 1.0
            # Stop/take semantics (台账 B7): close-triggered, filled
            # NEXT bar at its price_col. Intraday gaps through the
            # stop are NOT modelled. Labelled, not hidden.
            result.attrs['position_semantics'] = 'all_in_all_out'; result.attrs['pending_expiry_bars'] = 20  # 无部分平仓/加仓披露
            result.attrs['t_plus_1_day_semantics'] = (
                'approx_each_bar_distinct_day_no_dates'
                if self._bar_days_approx(data) else 'calendar_dates')
            result.attrs['stop_semantics'] = (
                'close-triggered next-bar-fill; intraday gap-through-stop '
                'not modelled')
            result.attrs['exit_reason_legend'] = {
                0: 'none', 1: 'stop_loss(next-bar)', 2: 'take_profit(next-bar)',
                3: 'max_holding', 4: 'signal'}
            if not code and not any(c in data.columns for c in
                                    ('symbol','code','stock_code','ts_code')):
                result.attrs['degraded'] = True
                result.attrs['degraded_reason'] = 'missing_symbol_identity'

            return result

        except Exception as e:
            self.logger.error(f"带风控的向量化回测失败: {e}")
            raise

    def run_vectorized_backtest(self, data: pd.DataFrame, signal_col: str = 'signal',
                                price_col: str = 'close', initial_capital: float = 100000,
                                position_size: float = 1.0, commission_pct: float = None,
                                slippage_pct: float = None, code: str = None,
                                init_cash: float = None, init_position: float = 0.0,
                                init_buy_day: int = -1, prev_signal: float = 0.0,
                                return_state: bool = False,
                                min_commission: float = None, stamp_tax_pct: float = None,
                                transfer_fee_pct: float = None, allow_short: bool = None,
                                lot_size: int = None, lot_step: int = None,
                                prev_equity: float = None, cost_model=None,
                                init_pending: float = 0.0, prev_price: float = None,
                                bar_day_offset: int = 0, init_pending_age: int = 0):
        """
        运行向量化回测

        Args:
            data: 回测数据
            signal_col: 信号列名
            price_col: 价格列名
            initial_capital: 初始资金
            position_size: 仓位大小
            commission_pct: 手续费比例
            slippage_pct: 滑点比例

        Returns:
            pd.DataFrame: 回测结果
        """
        try:
            # 提取数据为NumPy数组，确保数据类型正确
            self._validate_single_symbol(data, code if 'code' in locals() else None)
            prices, signals = self._extract_prices_signals(
                data, price_col, signal_col, initial_capital, position_size)
            if len(prices) == 0:
                result = data.copy()
                for _c in ('position','capital','returns','cumulative_returns','exit_reason','holding_periods'):
                    result[_c] = np.zeros(0)
                result.attrs['position_semantics'] = 'all_in_all_out'; result.attrs['pending_expiry_bars'] = 20
                result.attrs['empty_data'] = True
                return (result, (float(initial_capital if init_cash is None else init_cash), float(init_position), int(init_buy_day), float(init_pending), int(init_pending_age))) if return_state else result

            import math as _math

            for _nm,_v in (('init_cash',init_cash),('init_position',init_position),('prev_signal',prev_signal),('prev_equity',prev_equity),('init_pending',init_pending),('prev_price',prev_price)):
                if _v is not None and (isinstance(_v,bool) or not _math.isfinite(float(_v))): raise ValueError(f'{_nm}须有限')
            if prev_signal not in (-1.0,0.0,1.0) or init_pending not in (-1.0,0.0,1.0): raise ValueError('prev_signal/init_pending须-1/0/1')
            if isinstance(init_buy_day,bool) or not isinstance(init_buy_day,int) or init_buy_day < -1: raise ValueError('init_buy_day非法')
            if prev_equity is not None and float(prev_equity) < 0: raise ValueError('prev_equity不得为负')
            if init_cash is not None and float(init_cash) < 0: raise ValueError('init_cash不得为负(负现金造空头)')
            can_buy, can_sell, limit_up, limit_down = self._tradeability_arrays(data, prices, code, prev_price=prev_price)
            cm = resolve_cost_model(cost_model, commission_pct=commission_pct,
                slippage_pct=slippage_pct, min_commission=min_commission,
                stamp_tax_pct=stamp_tax_pct, transfer_fee_pct=transfer_fee_pct,
                allow_short=allow_short, lot_size=lot_size, lot_step=lot_step)
            _bar_days = self._bar_days(data)
            if bar_day_offset and self._bar_days_approx(data):
                # 无日期 arange 每块从0重置:carry_buy_day 是上一块序号,
                # 下一块 bar_day>buy_day 永假致持仓永不卖出(迭代109)
                _bar_days = _bar_days + int(bar_day_offset)
            positions, capital, returns, end_cash, end_pos, end_buy_day, end_pending, end_pending_age = self._core_state(
                prices, signals, can_buy, can_sell, _bar_days,
                float(initial_capital if init_cash is None else init_cash),
                float(init_position), int(init_buy_day),
                position_size, cm.commission_pct, cm.slippage_pct,
                float(prev_signal), cm.min_commission, cm.stamp_tax_pct,
                cm.transfer_fee_pct, cm.allow_short, float(cm.lot_size),
                cm.effective_lot_step, float(prev_equity or 0.0), float(init_pending), limit_up, limit_down,
                stamp_tax_rates_for_dates(self._bar_dates(data),
                                          cm.stamp_tax_pct),
                init_pending_age=int(init_pending_age))
            self._last_state = (end_cash, end_pos, end_buy_day, end_pending, int(end_pending_age))
            # 构建结果DataFrame
            result = data.copy()
            result['position'] = positions
            result['capital'] = capital
            result['returns'] = returns
            result['cumulative_returns'] = np.cumprod(1.0 + returns) - 1.0
            result.attrs['position_semantics'] = 'all_in_all_out'; result.attrs['pending_expiry_bars'] = 20  # 无部分平仓/加仓披露
            result.attrs['t_plus_1_day_semantics'] = (
                'approx_each_bar_distinct_day_no_dates'
                if self._bar_days_approx(data) else 'calendar_dates')
            if not code and not any(c in data.columns for c in
                                    ('symbol','code','stock_code','ts_code')):
                result.attrs['degraded'] = True
                result.attrs['degraded_reason'] = 'missing_symbol_identity'
            if return_state:
                return result, self._last_state
            return result

        except Exception as e:
            self.logger.error(f"向量化回测失败: {e}")
            raise

def _validate_strategy_output(orig, out, stock_code=None):
    """策略输出不得改写价格/身份列或贴错标的标签"""
    if out is None or len(out) != len(orig):
        raise ValueError('strategy output row count changed')
    if not orig.index.equals(out.index):
        raise ValueError('strategy output index changed (时间错位拒绝)')
    for _c in ('open','high','low','close','volume','date','datetime','symbol','code','stock_code','ts_code'):
        if _c in orig.columns:
            if _c not in out.columns:
                raise ValueError(f'strategy dropped column {_c}')
            _a = orig[_c].reset_index(drop=True); _b = out[_c].reset_index(drop=True)
            if _c in ('open','high','low','close','volume'):
                import numpy as _np
                _an = pd.to_numeric(_a, errors='coerce'); _bn = pd.to_numeric(_b, errors='coerce')
                if not ((_an.isna() & _bn.isna()) | (_an == _bn)).all():
                    raise ValueError(f'strategy rewrote price column {_c}')
            elif not (_a.astype(str).values == _b.astype(str).values).all():
                raise ValueError(f'strategy rewrote identity column {_c}')
    if stock_code:
        for _c in ('symbol','code','stock_code','ts_code'):
            if _c in orig.columns:
                _vals = {str(v).strip().upper() for v in orig[_c].dropna().unique() if str(v).strip()}
                _key = str(stock_code).strip().upper()
                if _vals and _key.split('.')[0] not in {v.split('.')[0] for v in _vals}:
                    raise ValueError(f'data identity {_vals} != task key {stock_code}')
                if _vals and '.' in _key and {v.split('.',1)[1] for v in _vals if '.' in v} and _key.split('.',1)[1] not in {v.split('.',1)[1] for v in _vals if '.' in v}:
                    raise ValueError(f'data exchange identity {_vals} != task key {stock_code}')
                break
    return out

class ParallelBacktestEngine:
    """
    并行回测引擎
    支持多策略、多参数、多股票的并行回测
    """

    def __init__(self, max_workers: Optional[int] = None,
                 optimization_level: BacktestOptimizationLevel = BacktestOptimizationLevel.PROFESSIONAL):
        self.max_workers = max_workers or min(
            32, (multiprocessing.cpu_count() or 1) + 4)
        self.optimization_level = optimization_level
        self.logger = logger
        self.vectorized_engine = VectorizedBacktestEngine(optimization_level)

    def run_parallel_backtest(self, data_dict: Dict[str, pd.DataFrame],
                              strategy_func: Callable, param_combinations: List[Dict],
                              use_processes: bool = False,
                              max_workers: Optional[int] = None) -> Dict[str, Any]:
        """
        运行并行回测

        Args:
            data_dict: {股票代码: 数据} 字典
            strategy_func: 策略函数
            param_combinations: 参数组合列表
            use_processes: 是否使用多进程

        Returns:
            Dict: 回测结果字典
        """
        try:
            self.logger.info(
                f"开始并行回测 - 股票数: {len(data_dict)}, 参数组合数: {len(param_combinations)}")

            if not isinstance(use_processes, bool):
                raise ValueError('use_processes须bool,字符串false不得误启进程池')
            if not data_dict or not param_combinations:
                raise ValueError('并行回测空任务拒绝假成功(no_data)')
            _ntasks = len(data_dict) * len(param_combinations)
            if _ntasks > 10000:
                raise ValueError(f'并行任务数{_ntasks}超上限10000,结果全量驻留拒绝')
            _est = sum(len(d) for d in data_dict.values()) * max(1, len(param_combinations)) * 20 * 8
            if _est > 2 * 1024**3:
                raise ValueError('并行结果预估超2GiB预算拒绝')
            _workers = self.max_workers if max_workers is None else max_workers
            if isinstance(_workers, bool) or not isinstance(_workers, int) or not (1 <= _workers <= 64):
                raise ValueError('max_workers须1-64整数')
            # 有界提交窗口:任务惰性生成,参数深拷贝快照防跨任务串扰
            import copy as _copy
            def _task_iter():
                _idx = 0
                for stock_code, data in data_dict.items():
                    for params in param_combinations:
                        yield (_idx, stock_code, data, strategy_func,
                               _copy.deepcopy(params))
                        _idx += 1
            executor_class = ProcessPoolExecutor if use_processes else ThreadPoolExecutor
            results = {}
            with executor_class(max_workers=_workers) as executor:
                _it = _task_iter()
                future_to_task = {}
                for _ in range(_workers * 4):
                    try:
                        _t = next(_it)
                    except StopIteration:
                        break
                    future_to_task[executor.submit(self._run_single_backtest, _t)] = _t
                while future_to_task:
                    _done = next(as_completed(list(future_to_task)))
                    for future in [_done]:
                        task = future_to_task[future]
                        task_idx, stock_code, _, _, params = task

                        try:
                            result = future.result()
                            import json as _json, hashlib as _hl; key = f"{stock_code}_{task_idx}_{_hl.sha256(_json.dumps(params,sort_keys=True,default=str).encode()).hexdigest()[:16]}"
                            results[key] = {
                                'stock_code': stock_code,
                                'params': params,
                                'result': result,
                                'status': 'completed',
                            }
                        except Exception as e:
                            # 失败不得消失: 落入结果带 error/status,
                            # 调用方据此区分 partial 与全成功
                            self.logger.error(f"回测任务失败 {stock_code}: {e}")
                            import json as _json, hashlib as _hl; key = f"{stock_code}_{task_idx}_{_hl.sha256(_json.dumps(params,sort_keys=True,default=str).encode()).hexdigest()[:16]}"
                            results[key] = {
                                'stock_code': stock_code,
                                'params': params,
                                'result': None,
                                'status': 'failed',
                                'error': str(e),
                            }

                        future_to_task.pop(future, None)
                        try:
                            _t = next(_it)
                            future_to_task[executor.submit(self._run_single_backtest, _t)] = _t
                        except StopIteration:
                            pass

            _failed = sum(1 for v in results.values() if v.get('status') == 'failed')
            self.logger.info(
                f"并行回测完成 - 成功任务数: {len(results) - _failed}, 失败任务数: {_failed}")
            return results

        except Exception as e:
            self.logger.error(f"并行回测失败: {e}")
            raise

    def _run_single_backtest(self, task: Tuple) -> pd.DataFrame:
        """运行单个回测任务"""
        _idx, stock_code, data, strategy_func, params = task

        try:
            # 应用策略生成信号
            data_with_signals = _validate_strategy_output(
                data, strategy_func(data.copy(), **params), stock_code)

            # 运行向量化回测
            result = self.vectorized_engine.run_vectorized_backtest(
                data_with_signals, **params.get('backtest_params', {})
            )

            return result

        except Exception as e:
            self.logger.error(f"单个回测任务失败 {stock_code}: {e}")
            raise

    def optimize_strategy_parameters(self, data: pd.DataFrame, strategy_func: Callable,
                                     param_grid: Dict[str, List], optimization_metric: str = 'sharpe_ratio',
                                     cv_folds: int = 5, purge_bars: int = 5) -> Dict[str, Any]:
        """Walk-forward parameter selection.

        Fixes vs the old implementation:
        - win_rate was accepted as a metric but always scored 0.0
          (fake optimisation: every combo tied, first combo "won").
        - OOS folds were re-run from zero on the test slice alone:
          strategy warmup (indicators) restarted at the fold boundary
          and position/cash discontinuity fabricated fold returns.
          Now each fold runs causally from the start through the test
          end and only the test-segment returns are scored, so warmup
          and holdings carry across the boundary.
        - No purge: the last `purge_bars` train bars (whose labels /
          holding overlap the test window) are excluded from the
          train score segment.
        - Expanding train folds overlap, so averaging fold scores
          double-counts early bars. Train score is computed on the
          union segment [0, last_train_end-purge) once per combo
          (each bar counted once), not as a mean of overlapping folds.
        Selection basis stays TRAIN only; OOS is reported, never used
        to pick params (that would be test-selection leakage).
        """
        if optimization_metric not in ('sharpe_ratio','total_return','max_drawdown','calmar_ratio','win_rate'):
            raise ValueError(f"unknown optimization_metric: {optimization_metric!r}")
        if isinstance(purge_bars,bool) or not isinstance(purge_bars,int) or purge_bars < 0:
            raise ValueError("purge_bars must be int >= 0")
        if isinstance(cv_folds,bool) or not isinstance(cv_folds,int) or cv_folds < 1:
            raise ValueError("cv_folds must be int >= 1")
        if not isinstance(param_grid, dict) or not param_grid:
            raise ValueError("param_grid须非空dict,空网格拒绝[{}]假优化(iter190)")
        for _k,_v in param_grid.items():
            # 只接受list/tuple/range(iter190):生成器无len绕组合上限
            # 全物化OOM,set无序不可复现,一律拒绝不流式消费
            if not isinstance(_v, (list, tuple, range)):
                raise ValueError(
                    f"param_grid[{_k}]须list/tuple/range,拒绝"
                    f"{type(_v).__name__}(生成器/集合/标量/字符串)")
            if len(_v) == 0:
                raise ValueError(f"param_grid[{_k}]候选为空,拒绝空网格")
        if data is not None and len(data)>1:
            _idx=data.index
            if _idx.has_duplicates or not _idx.is_monotonic_increasing:
                raise ValueError("walk-forward index must be strictly increasing, no duplicates")
        try:
            from itertools import product
            param_names = list(param_grid.keys())
            param_values = list(param_grid.values())
            _total=1
            for _v in param_values:
                _total*=len(_v)
                if _total>100000: raise ValueError('参数组合超100000拒绝全物化')
            param_combinations = [
                dict(zip(param_names, combo))
                for combo in product(*param_values)
            ]
            self.logger.info(f"开始参数优化 - 参数组合数: {len(param_combinations)}")
            fold_size = len(data) // (cv_folds + 1)
            if purge_bars >= fold_size and fold_size >= 2:
                # purge 吃光 holdout 时 OOS 静默为空,不得照常返回 best
                raise ValueError(
                    f"purge_bars={purge_bars} >= fold_size={fold_size}: "
                    "holdout 无可评分 bar")
            if fold_size < 2:
                self.logger.error(f"数据量不足，无法进行{cv_folds}折交叉验证")
                return {'best_params': None, 'best_score': None,
                        'all_results': [],
                        'optimization_metric': optimization_metric}
            optimization_results = []
            failed_combinations = 0
            for params in param_combinations:
                test_scores = []
                train_score = None
                # One causal run per combo over the full sample: fold
                # segments are sliced from it (warmup/position carry).
                try:
                    # 统一校验(iter190):策略改价/改身份/错位造假收益
                    # 不得进入选优,与并行/分块路径同门
                    full = self.vectorized_engine.run_vectorized_backtest(
                        _validate_strategy_output(
                            data, strategy_func(data.copy(), **params)))
                except Exception as e:
                    self.logger.warning(f"参数组合 {params} 失败: {e}")
                    failed_combinations += 1
                    continue
                if len(full) != len(data):
                    self.logger.warning(
                        f"参数组合 {params}: strategy_func 改变行数 "
                        f"{len(data)}->{len(full)}, 跳过(无法对齐折段)")
                    failed_combinations += 1
                    continue
                last_train_end = cv_folds * fold_size
                train_seg = full.iloc[:max(0, last_train_end - purge_bars)]
                _train_cov = _test_cov = None
                _metric_degraded = False
                if len(train_seg) >= 2:
                    train_score = self._calculate_optimization_metric(
                        train_seg, optimization_metric)
                    _train_cov = getattr(self, 'last_metric_coverage', None)
                    _metric_degraded = bool(
                        getattr(self, 'last_metric_degraded', True))
                # 只评最后一折 holdout: 前折落在选参段内冒充OOS
                for fold in range(cv_folds, cv_folds + 1):
                    test_start = fold * fold_size
                    # 余数 bar 并入 holdout:此前 test_end 截在 fold 边界,
                    # 最新余数 bar 既不在 train 也不在 holdout 被永丢
                    test_end = len(data)
                    if test_end <= test_start:
                        break
                    # purge gap between train end (=test_start) label
                    # horizon and scored OOS bars
                    seg_start = min(test_start + purge_bars, test_end)
                    if test_end - seg_start < 1:
                        continue
                    test_seg = full.iloc[seg_start:test_end]
                    _ts = self._calculate_optimization_metric(
                        test_seg, optimization_metric)
                    _test_cov = getattr(self, 'last_metric_coverage', None)
                    _metric_degraded = _metric_degraded or bool(
                        getattr(self, 'last_metric_degraded', True))
                    import math as _m
                    if _ts is not None and _m.isfinite(_ts):
                        test_scores.append(_ts)
                import math as _m
                if train_score is None or not _m.isfinite(train_score):
                    failed_combinations += 1  # 未评估计入失败,总数对账
                    continue
                if train_score is not None:
                    optimization_results.append({
                        'params': params,
                        'score': float(train_score),
                        # 单折无折间离散度:0.0 冒充稳定,改 None 未评估
                        'score_std': float(np.std(test_scores))
                        if len(test_scores) > 1 else None,
                        'fold_scores': test_scores,
                        'test_score': float(np.mean(test_scores))
                        if test_scores else None,
                        'test_fold_scores': test_scores,
                        'oos_available': bool(test_scores),
                        'purge_bars': purge_bars,
                        'selection_basis': 'train_union_segment',
                        'test_basis': 'last_fold_holdout',
                        # strategy_func 全样本一次运行再切段:含全样本
                        # 归一化/未来函数的策略会泄漏,披露不冒充隔离
                        'strategy_saw_full_sample': True,
                        # NaN子集指标覆盖披露,不冒充全样本完整
                        'returns_coverage': _train_cov,
                        'test_returns_coverage': _test_cov,
                        'degraded': _metric_degraded,
                    })
            optimization_results.sort(key=lambda x: x['score'], reverse=True)
            best_result = optimization_results[0] if optimization_results else None
            return {
                'best_params': best_result['params'] if best_result else None,
                'best_score': best_result['score'] if best_result else None,
                'best_test_score': best_result.get('test_score') if best_result else None,
                'all_results': optimization_results,
                'optimization_metric': optimization_metric,
                'purge_bars': purge_bars,
                'failed_combinations': failed_combinations,
                'total_combinations': len(param_combinations),
                'strategy_saw_full_sample': True,
                'warnings': ['strategy_func在全样本上生成信号后切段,'
                             '含全样本归一化/未来函数的策略会泄漏,'
                             'holdout非严格隔离OOS'],
                'degraded': True,
            }
        except Exception as e:
            self.logger.error(f"参数优化失败: {e}")
            raise

    @staticmethod
    def _closed_trade_win_rate(result: pd.DataFrame):
        """Win rate over CLOSED trades (position -> flat transitions),
        PnL = equity change from the bar before entry to exit bar.
        No closed trades -> 0.0 with no fake wins. Open positions at
        segment end are not counted as wins/losses."""
        if 'position' not in result.columns or 'capital' not in result.columns:
            return None  # 无样本未评估,0分可被选best冒充
        for _bc in ('position', 'capital'):
            _col = result[_bc]
            if _col.dtype == bool or (_col.dtype == object and _col.map(
                    lambda v: isinstance(v, (bool, np.bool_))).any()):
                return None  # bool持仓/权益当1.0算胜率是假样本
        pos = result['position'].astype(float).values
        eq = result['capital'].astype(float).values
        if not (np.isfinite(pos).all() and np.isfinite(eq).all()):
            return None  # 非有限持仓/权益:平仓样本不可信未评估
        wins = losses = 0
        entry_eq = None
        _unknown_entry = False
        for i in range(len(pos)):
            prev = pos[i - 1] if i > 0 else 0.0
            if prev == 0 and pos[i] != 0:
                if i == 0:
                    _unknown_entry = True  # 首bar入场无入场前权益,不计数
                    entry_eq = None
                else:
                    entry_eq = eq[i - 1]
            elif prev != 0 and pos[i] == 0:
                if entry_eq is not None and not _unknown_entry:
                    if eq[i] > entry_eq:
                        wins += 1
                    elif eq[i] < entry_eq:
                        losses += 1
                entry_eq = None; _unknown_entry = False
            elif prev != 0 and pos[i] != 0 and (prev > 0) != (pos[i] > 0):
                # 多空直接反手=平旧开新,分开计数不并成一笔
                if entry_eq is not None and not _unknown_entry:
                    if eq[i] > entry_eq:
                        wins += 1
                    elif eq[i] < entry_eq:
                        losses += 1
                entry_eq = eq[i]; _unknown_entry = False
        total = wins + losses
        return wins / total if total else None

    def _calculate_optimization_metric(self, result: pd.DataFrame, metric: str) -> float:
        """计算优化指标。NaN行剔除后子集指标必须披露覆盖:
        last_metric_coverage/degraded 随每次调用更新,调用方入结果;
        bool/Inf/<-100%收益整组未评估 None,不子集冒充完整。"""
        self.last_metric_coverage = None
        self.last_metric_degraded = True
        self.last_metric_valid_rows = 0
        self.last_metric_total_rows = 0
        try:
            if 'returns' not in result.columns:
                return None  # 无收益列未评估, 0分会被选为best冒充

            _col = result['returns']
            _total = len(_col)
            self.last_metric_total_rows = int(_total)
            if _col.dtype == bool or (_col.dtype == object and _col.map(
                    lambda v: isinstance(v, (bool, np.bool_))).any()):
                self.last_metric_coverage = 0.0 if _total else None
                return None
            _num = pd.to_numeric(_col, errors='coerce')
            _vals_all = _num.values.astype(float)
            _nan_mask = np.isnan(_vals_all)
            _bad = (~_nan_mask) & (~np.isfinite(_vals_all) | (_vals_all < -1.0))
            if _bad.any():
                self.last_metric_coverage = (
                    float((~_nan_mask & ~_bad).sum()) / _total if _total else None)
                return None
            returns = _num[~_nan_mask]
            self.last_metric_valid_rows = int(len(returns))
            self.last_metric_coverage = (
                float(len(returns)) / _total if _total else None)
            self.last_metric_degraded = bool(_nan_mask.any() or _total == 0)

            if len(returns) == 0:
                return None

            # Single metric source: core.risk_metrics (geometric
            # annualisation, first-bar drawdown counts, sample std).
            if metric == 'sharpe_ratio':
                return _rm.sharpe_ratio(returns.values)
            elif metric == 'total_return':
                return _rm.total_return(returns.values)
            elif metric == 'max_drawdown':
                return -_rm.max_drawdown(returns.values)  # 负值供最大化
            elif metric == 'calmar_ratio':
                return _rm.calmar_ratio(returns.values)
            elif metric == 'win_rate':
                return self._closed_trade_win_rate(result)
            else:
                raise ValueError(f"unknown optimization metric: {metric!r}")

        except ValueError:
            raise  # unknown metric must not silently score 0 (fake tie)
        except Exception as e:
            self.logger.error(f"计算优化指标失败: {e}")
            return None  # 失败组合不得以0分胜过全负组合

class MemoryOptimizedBacktestEngine:
    """
    内存优化回测引擎
    针对大数据集和长时间序列的内存优化
    """

    def __init__(self, chunk_size: int = 10000,
                 optimization_level: BacktestOptimizationLevel = BacktestOptimizationLevel.PROFESSIONAL):
        self.chunk_size = chunk_size
        self.optimization_level = optimization_level
        self.logger = logger

    def run_chunked_backtest(self, data: pd.DataFrame, strategy_func: Callable,
                             **kwargs) -> pd.DataFrame:
        """
        分块运行回测，适用于大数据集

        Args:
            data: 回测数据
            strategy_func: 策略函数
            **kwargs: 其他参数

        Returns:
            pd.DataFrame: 回测结果
        """
        # 导入资源管理器
        from .resource_manager import managed_backtest_resources, global_data_manager

        with managed_backtest_resources() as resource_manager:
            try:
                self.logger.info(
                    f"开始分块回测 - 数据长度: {len(data)}, 块大小: {self.chunk_size}")

                if isinstance(self.chunk_size, bool) or not isinstance(self.chunk_size, int) or self.chunk_size <= 0:
                    raise ValueError(f"chunk_size须正整数: {self.chunk_size!r}")
                if data is None or len(data) == 0:
                    raise ValueError('分块回测数据为空,拒绝空结果冒充完成')
                _warm = kwargs.get('warmup', 250)
                if isinstance(_warm, bool) or not isinstance(_warm, int) or _warm < 0:
                    raise ValueError(f"warmup须非负整数: {_warm!r}")
                _cap = kwargs.get('initial_capital', 100000)
                if isinstance(_cap, bool) or not isinstance(_cap, (int, float)) or not np.isfinite(float(_cap)) or float(_cap) <= 0:
                    raise ValueError(f"initial_capital须有限正数: {_cap!r}")
                _allowed_kw = {'signal_col','price_col','position_size','commission_pct',
                    'slippage_pct','code','min_commission','stamp_tax_pct','transfer_fee_pct',
                    'allow_short','cost_model','lot_size','lot_step','initial_capital','warmup'}
                _unknown_kw = set(kwargs) - _allowed_kw
                if _unknown_kw:
                    raise ValueError(f'分块回测不支持参数拒绝静默忽略: {sorted(_unknown_kw)}')
                if len(data) * 20 * 8 > 2 * 1024**3:
                    raise ValueError('分块结果预估超2GiB预算拒绝')
                result_chunks = []
                carry_cash = float(kwargs.pop('initial_capital', 100000))
                carry_pos, carry_buy_day, prev_signal = 0.0, -1, 0.0
                carry_pending = 0.0  # R5: chunk-tail blocked signal
                carry_pending_age = 0
                prev_equity = None  # Q27 chunk-boundary equity
                carry_prev_price = None  # R6 chunk-head prev_close
                warmup = int(kwargs.pop('warmup', 250))

                # 分块处理
                for i in range(0, len(data), self.chunk_size):
                    chunk_end = min(i + self.chunk_size, len(data))

                    # 使用智能数据复制策略
                    warm_start = max(0, i - warmup)
                    warm_data = global_data_manager.get_data_copy(
                        data.iloc[warm_start:chunk_end], copy_strategy='smart')
                    warm_signals = _validate_strategy_output(
                        warm_data, strategy_func(warm_data.copy(), **kwargs))
                    # align by index, not position: strategy may drop warmup rows
                    if warm_signals.index.has_duplicates or data.index.has_duplicates:
                        # 重复索引 loc[intersection] 扩张行数静默重复计入(迭代109)
                        raise ValueError('duplicate index rows; cannot align chunked backtest')
                    chunk_with_signals = warm_signals.reindex(data.iloc[i:chunk_end].index).copy()  # 按原序对齐,策略乱序不串位
                    if len(chunk_with_signals) != chunk_end-i:
                        raise ValueError('strategy_func dropped chunk rows; cannot align chunked backtest')

                    # 运行回测
                    vectorized_engine = VectorizedBacktestEngine(
                        self.optimization_level)

                    # 注册引擎到资源管理器
                    resource_manager.register_resource(
                        vectorized_engine,
                        cleanup_func=lambda x: setattr(x, '_cleanup_flag', True)
                    )

                    chunk_result, (carry_cash, carry_pos, carry_buy_day, carry_pending, carry_pending_age) = \
                        vectorized_engine.run_vectorized_backtest(
                            chunk_with_signals, init_cash=carry_cash,
                            init_position=carry_pos, init_buy_day=int(carry_buy_day),
                            prev_signal=prev_signal, prev_equity=prev_equity,
                            init_pending=carry_pending, prev_price=carry_prev_price,
                            bar_day_offset=i, init_pending_age=carry_pending_age,
                            return_state=True, **{
                                k: v for k, v in kwargs.items()
                                if k in ('signal_col','price_col','position_size',
                                         'commission_pct','slippage_pct','code','min_commission',
                                         'stamp_tax_pct','transfer_fee_pct',
                                         'allow_short','cost_model','lot_size','lot_step')})
                    if len(chunk_result) and 'capital' in chunk_result.columns:
                        prev_equity = float(chunk_result['capital'].iloc[-1])
                    _pc = kwargs.get('price_col', 'close')
                    if _pc in chunk_with_signals.columns and len(chunk_with_signals):
                        carry_prev_price = float(chunk_with_signals[_pc].iloc[-1])
                    _sc = kwargs.get('signal_col', 'signal')
                    if _sc in chunk_with_signals.columns and len(chunk_with_signals):
                        prev_signal = float(chunk_with_signals[_sc].iloc[-1])

                    result_chunks.append(chunk_result)

                    # 显式清理变量（资源管理器会确保彻底清理）
                    del chunk_with_signals, vectorized_engine

                    # 每处理10个块进行一次内存检查
                    if (i // self.chunk_size) % 10 == 0:
                        memory_info = resource_manager.get_memory_usage()
                        if memory_info['percentage'] > 85:  # 内存使用超过85%
                            self.logger.warning(f"内存使用率过高: {memory_info['percentage']:.1f}%")
                            # 强制垃圾回收
                            import gc
                            gc.collect()

                # 合并结果
                final_result = pd.concat(result_chunks)  # keep date index

                # 重新计算累积指标
                final_result = self._recalculate_cumulative_metrics(final_result)

                self.logger.info("分块回测完成")
                return final_result

            except Exception as e:
                self.logger.error(f"分块回测失败: {e}")
                raise

    def _recalculate_cumulative_metrics(self, result: pd.DataFrame) -> pd.DataFrame:
        """重新计算累积指标（向量化版本）"""
        try:
            if 'capital' in result.columns:
                # Causal fill only: forward-fill past capital; never
                # backfill a future (last good) value into earlier bars.
                result['capital'] = result['capital'].ffill()  # 0 equity is real ruin, never refill
                # Q27: recompute returns from the equity curve itself;
                # per-chunk returns each restart at 0 on their first
                # bar, so cumprod(1+chunk_returns) dropped every
                # chunk-boundary move.
                result['returns'] = result['capital'].pct_change()  # NaN段保留NaN不填0冒充零收益
                result['returns'] = result['returns'].where(result['capital'].notna())
            if 'returns' in result.columns:
                result['cumulative_returns'] = (1 + result['returns']).cumprod() - 1

            return result

        except Exception as e:
            self.logger.error(f"重新计算累积指标失败: {e}")
            result.attrs['degraded'] = True
            result.attrs['cumulative_recalc_error'] = str(e)  # 陈旧口径披露不冒充全程
            return result

class ProfessionalBacktestOptimizer:
    """
    专业级回测优化器
    整合向量化、并行处理、内存优化等功能
    """

    def __init__(self, optimization_level: BacktestOptimizationLevel = BacktestOptimizationLevel.PROFESSIONAL):
        self.optimization_level = optimization_level
        # 纯Loguru架构，移除log_manager依赖

        # 初始化各个引擎
        self.vectorized_engine = VectorizedBacktestEngine(optimization_level)
        self.parallel_engine = ParallelBacktestEngine(
            optimization_level=optimization_level)
        self.memory_engine = MemoryOptimizedBacktestEngine(
            optimization_level=optimization_level)

        # 性能监控
        self.performance_optimizer = ProfessionalPerformanceOptimizer(
            OptimizationLevel.PROFESSIONAL
        )

    def optimize_backtest_execution(self, data: pd.DataFrame, strategy_func: Callable,
                                    auto_select_engine: bool = True, **kwargs) -> Tuple[pd.DataFrame, BacktestPerformanceMetrics]:
        """
        优化回测执行

        Args:
            data: 回测数据
            strategy_func: 策略函数
            auto_select_engine: 是否自动选择引擎
            **kwargs: 其他参数

        Returns:
            Tuple: (回测结果, 性能指标)
        """
        try:
            self.performance_optimizer.start_monitoring()

            # 自动选择最优引擎
            if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(auto_select_engine):
                engine = self._select_optimal_engine(data)
            else:
                engine = self.vectorized_engine

            logger.info(
                f"使用引擎: {type(engine).__name__}")

            # 执行回测
            if isinstance(engine, VectorizedBacktestEngine):
                _bt={k:v for k,v in kwargs.items() if k in ('signal_col','price_col','initial_capital','position_size','commission_pct','slippage_pct','code','min_commission','stamp_tax_pct','transfer_fee_pct','allow_short','cost_model','lot_size','lot_step')}
                _strat={k:v for k,v in kwargs.items() if k not in _bt}
                # 向量化路径统一校验+拷贝(iter190):策略原地改价
                # 不得污染调用方data并造假收益
                data_with_signals = _validate_strategy_output(
                    data, strategy_func(data.copy(), **_strat))
                result = engine.run_vectorized_backtest(data_with_signals, **_bt)
            elif isinstance(engine, MemoryOptimizedBacktestEngine):
                result = engine.run_chunked_backtest(
                    data, strategy_func, **kwargs)
            else:
                raise ValueError(f"不支持的引擎类型: {type(engine)}")

            # 停止性能监控
            perf_metrics = self.performance_optimizer.stop_monitoring()

            # 构建回测性能指标
            backtest_metrics = BacktestPerformanceMetrics(
                execution_time=perf_metrics.execution_time,
                memory_usage=perf_metrics.memory_usage,
                cpu_usage=perf_metrics.cpu_usage,
                vectorization_ratio=self._calculate_vectorization_ratio(
                    result),
                parallel_efficiency=None,  # 未测并行效率不编造1.0
                optimization_level=self.optimization_level,
                timestamp=datetime.now()
            )

            return result, backtest_metrics

        except Exception as e:
            try: self.performance_optimizer.stop_monitoring()
            except Exception: pass
            logger.error(f"优化回测执行失败: {e}")
            raise

    def _select_optimal_engine(self, data: pd.DataFrame) -> Any:
        """自动选择最优引擎"""
        data_size = len(data)
        memory_usage = psutil.virtual_memory().percent

        # 基于数据大小和内存使用情况选择引擎
        if data_size > 100000 or memory_usage > 80:
            logger.info("选择内存优化引擎")
            return self.memory_engine
        else:
            logger.info("选择向量化引擎")
            return self.vectorized_engine

    def _calculate_vectorization_ratio(self, result: pd.DataFrame) -> float:
        """计算向量化比率"""
        try:
            # 简化计算：基于结果数据的完整性
            if len(result) == 0:
                return 0.0

            # 关键列非NaN占比(大面积NaN不冒充完整)
            key_columns = ['position', 'capital', 'returns']
            complete_ratio = sum(
                float(result[col].notna().mean()) if col in result.columns else 0.0
                for col in key_columns
            ) / len(key_columns)

            return complete_ratio

        except Exception:
            return None  # 异常未评估,不与真零混同

    def run_batch_optimization(self, data_dict: Dict[str, pd.DataFrame],
                               strategy_func: Callable, param_combinations: List[Dict],
                               max_workers: Optional[int] = None) -> Dict[str, Any]:
        """
        批量优化回测

        Args:
            data_dict: {股票代码: 数据} 字典
            strategy_func: 策略函数
            param_combinations: 参数组合列表
            max_workers: 最大工作线程数

        Returns:
            Dict: 批量优化结果
        """
        try:
            logger.info(
                f"开始批量优化 - 股票数: {len(data_dict)}, 参数组合数: {len(param_combinations)}")

            if max_workers is not None and (
                    isinstance(max_workers,bool) or not isinstance(max_workers,int)
                    or not (1<=max_workers<=64)):
                raise ValueError('max_workers须1-64整数')
            # worker数按次传入,不改共享引擎防并发批量互相覆盖
            results = self.parallel_engine.run_parallel_backtest(
                data_dict, strategy_func, param_combinations,
                use_processes=True, max_workers=max_workers)

            # 分析结果
            analysis = self._analyze_batch_results(results)

            # 顶层状态与逐run分类互斥对账:全降级零成功不得报
            # completed;整数/字符串降级标记与 attrs 透传同口径
            from core.bool_parsing import (
                _negative_marker_bad as _nmb_top,
                is_valid_bool_value as _ivb_top, strict_bool as _sb_top)
            _cls = {'successful': 0, 'degraded': 0, 'failed': 0, 'unknown': 0}
            for _v in results.values():
                if not isinstance(_v, dict):
                    _cls['unknown'] += 1
                    continue
                _st = str(getattr(_v.get('status'), 'value',
                                  _v.get('status')) or '').strip().lower()
                if _st in ('completed', 'success', 'succeeded'):
                    _hard = any(
                        (_k in _v and (not _ivb_top(_v.get(_k))
                                       or not _sb_top(_v.get(_k))))
                        for _k in ('success', 'ok')) or any(
                        (_k in _v and _nmb_top(_v.get(_k)))
                        for _k in ('error', 'errors', 'error_code',
                                   'error_message', 'failed', 'stale'))
                    if _hard:
                        _cls['failed'] += 1
                    elif _run_degraded(_v):
                        _cls['degraded'] += 1
                    else:
                        _cls['successful'] += 1
                elif _st in ('failed', 'error', 'failure', 'cancelled',
                             'canceled', 'timeout', 'rejected'):
                    _cls['failed'] += 1
                else:
                    _cls['unknown'] += 1
            if not results:
                _top_status = 'no_data'
            elif _cls['successful'] == len(results):
                _top_status = 'completed'
            elif _cls['successful'] > 0:
                _top_status = 'partial'
            elif _cls['degraded'] > 0:
                _top_status = 'degraded'
            elif _cls['unknown'] > 0 and _cls['failed'] == 0:
                _top_status = 'unknown'
            else:
                _top_status = 'failed'
            return {
                'results': results,
                'analysis': analysis,
                'total_combinations': len(param_combinations) * len(data_dict),
                'successful_runs': _cls['successful'],
                'degraded_runs': _cls['degraded'],
                # failed 含 unknown(旧口径:非成功非降级全计失败,
                # unknown 为其中终态不明子集,两数重叠不相加对账)
                'failed_runs': _cls['failed'] + _cls['unknown'],
                'unknown_runs': sum(
                    1 for _v in results.values()
                    if not isinstance(_v, dict) or str(getattr(
                        _v.get('status'), 'value', _v.get('status'))
                        or '').strip().lower() not in (
                        'completed', 'success', 'succeeded', 'failed')),
                'degraded': _top_status in ('degraded', 'partial', 'unknown'),
                'partial': _top_status == 'partial',
                'status': _top_status,
            }

        except Exception as e:
            logger.error(f"批量优化失败: {e}")
            raise

    def _analyze_batch_results(self, results: Dict[str, Any]) -> Dict[str, Any]:
        """分析批量结果"""
        try:
            if not results:
                return {}

            # 提取性能指标
            performance_metrics = []
            _skipped_empty = _skipped_nonfinite = _skipped_failed = 0
            _skipped_bool = 0
            _skipped_degraded = 0
            _coverages = []
            for key, result_data in results.items():
                _st = result_data.get('status') if isinstance(result_data, dict) else None
                # status不在成功集(含None/缺失/非dict)一律skipped_failed,
                # 未知终态不得放行选best冒充成功
                if str(_st).lower() not in ('completed','success','succeeded'):
                    _skipped_failed += 1
                    continue
                # 回执互核:completed但success=False/error矛盾计失败;
                # degraded/partial/coverage透传,降级默认不参与best
                from core.bool_parsing import _negative_marker_bad as _nmb_bo, strict_bool as _sb_bo, is_valid_bool_value as _ivb_bo
                _hard = False
                for _k in ('success','ok'):
                    if _k in result_data and (not _ivb_bo(result_data.get(_k)) or not _sb_bo(result_data.get(_k))):
                        _hard = True
                for _k in ('error','errors','error_code','error_message','failed','stale'):
                    if _k in result_data and _nmb_bo(result_data.get(_k)):
                        _hard = True
                if _hard:
                    _skipped_failed += 1
                    continue
                _deg_reason = None
                for _k in ('degraded','partial'):
                    _v = result_data.get(_k)
                    if _marker_degraded(_v):
                        _deg_reason = f'{_k}:{_v}'
                if _assessed_bad(result_data.get('assessed')):
                    _deg_reason = _deg_reason or 'assessed_false'
                _cov = result_data.get('coverage', result_data.get('returns_coverage'))
                if _cov is not None:
                    if isinstance(_cov, bool) or not isinstance(_cov, (int, float)) \
                            or not np.isfinite(float(_cov)) or not (0 <= float(_cov) <= 1):
                        _deg_reason = _deg_reason or 'coverage_invalid'
                    else:
                        _coverages.append(float(_cov))
                        if float(_cov) < 1.0:
                            _deg_reason = _deg_reason or f'coverage:{float(_cov)}'
                result = result_data.get('result')
                _attrs = getattr(result, 'attrs', None) or {}
                if isinstance(_attrs, dict):
                    for _k in ('degraded','partial'):
                        _v = _attrs.get(_k)
                        if _marker_degraded(_v):
                            _deg_reason = _deg_reason or f'attrs_{_k}:{_v}'
                    if _assessed_bad(_attrs.get('assessed')):
                        _deg_reason = _deg_reason or 'attrs_assessed_false'
                    _acov = _attrs.get('coverage', _attrs.get('returns_coverage'))
                    if _acov is not None:
                        if isinstance(_acov, bool) \
                                or not isinstance(_acov, (int, float)) \
                                or not np.isfinite(float(_acov)) \
                                or not (0 <= float(_acov) <= 1):
                            _deg_reason = _deg_reason or 'attrs_coverage_invalid'
                        elif float(_acov) < 1.0:
                            _deg_reason = _deg_reason or f'attrs_coverage:{float(_acov)}'
                            _coverages.append(float(_acov))
                if _deg_reason:
                    _skipped_degraded += 1
                    continue
                if result is None or 'returns' not in getattr(result, 'columns', []):
                    _skipped_empty += 1
                    continue
                _ret_col = result['returns']
                if _ret_col.dtype == bool or (
                        _ret_col.dtype == object and _ret_col.map(
                            lambda v: isinstance(v, (bool, np.bool_))).any()):
                    _skipped_bool += 1  # bool收益当+100%选best是假成功
                    continue
                _raw = pd.to_numeric(_ret_col, errors='coerce')
                if len(_raw) == 0:
                    _skipped_empty += 1
                    continue
                if not np.isfinite(_raw.values.astype(float)).all() \
                        or (_raw.values.astype(float) < -1.0).any():
                    _skipped_nonfinite += 1
                    continue
                _vals = _raw.values.astype(float)
                sharpe = _rm.sharpe_ratio(_vals)
                total_return = _rm.total_return(_vals)
                if sharpe is None or not np.isfinite(sharpe) or not np.isfinite(total_return):
                    _skipped_nonfinite += 1
                    continue
                performance_metrics.append({
                    'key': key,
                    'stock_code': result_data.get('stock_code'),
                    'params': result_data.get('params'),
                    'sharpe_ratio': sharpe,
                    'total_return': total_return
                })

            # 排序并分析
            performance_metrics.sort(
                key=lambda x: x['sharpe_ratio'], reverse=True)

            return {
                # 任一跳过即partial/degraded,幸存者偏差不冒充完整
                'degraded': (not performance_metrics or _skipped_empty > 0
                             or _skipped_nonfinite > 0 or _skipped_failed > 0
                             or _skipped_bool > 0 or _skipped_degraded > 0),
                'partial': (_skipped_empty > 0 or _skipped_nonfinite > 0
                            or _skipped_failed > 0 or _skipped_bool > 0
                            or _skipped_degraded > 0),
                'skipped_degraded': _skipped_degraded,
                'coverage': (min(_coverages) if _coverages else None),
                'skipped_failed': _skipped_failed,
                'skipped_bool_returns': _skipped_bool,
                'best_performance': performance_metrics[0] if performance_metrics else None,
                'worst_performance': performance_metrics[-1] if performance_metrics else None,
                'avg_sharpe': float(np.mean([m['sharpe_ratio'] for m in performance_metrics])) if performance_metrics else None,
                'avg_return': float(np.mean([m['total_return'] for m in performance_metrics])) if performance_metrics else None,
                'total_analyzed': len(performance_metrics),
                'total_results': len(results),
                'skipped_empty': _skipped_empty,
                'skipped_nonfinite': _skipped_nonfinite,
            }

        except Exception as e:
            logger.error(f"分析批量结果失败: {e}")
            return {'degraded': True, 'error': str(e), 'best_performance': None,
                    'total_analyzed': 0}

# 装饰器函数

def optimize_backtest_performance(optimization_level: BacktestOptimizationLevel = BacktestOptimizationLevel.PROFESSIONAL):
    """回测性能优化装饰器"""
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            optimizer = ProfessionalBacktestOptimizer(optimization_level)

            # 如果第一个参数是DataFrame，则进行优化
            if args and isinstance(args[0], pd.DataFrame):
                data = args[0]

                # 内存优化
                optimized_data = optimizer.performance_optimizer.optimize_dataframe(
                    data)
                args = (optimized_data,) + args[1:]

            return func(*args, **kwargs)
        return wrapper
    return decorator

# 便捷函数

def create_backtest_optimizer(optimization_level: BacktestOptimizationLevel = BacktestOptimizationLevel.PROFESSIONAL) -> ProfessionalBacktestOptimizer:
    """创建回测优化器实例"""
    return ProfessionalBacktestOptimizer(optimization_level=optimization_level)

def run_optimized_backtest(data: pd.DataFrame, strategy_func: Callable,
                           optimization_level: BacktestOptimizationLevel = BacktestOptimizationLevel.PROFESSIONAL,
                           **kwargs) -> Tuple[pd.DataFrame, BacktestPerformanceMetrics]:
    """运行优化回测"""
    optimizer = create_backtest_optimizer(optimization_level)
    return optimizer.optimize_backtest_execution(data, strategy_func, **kwargs)
