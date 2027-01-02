#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
交易执行基准计算模块
实现TWAP、VWAP等基准价格计算逻辑
"""

import pandas as pd
import numpy as np
from typing import Dict, List, Optional, Tuple
from datetime import datetime, timedelta
from loguru import logger

class ExecutionBenchmarks:
    """交易执行基准计算器"""

    def __init__(self):
        self.logger = logger.bind(module=self.__class__.__name__)
    _DUP_GUARD_COLS = frozenset((
        'code', 'symbol', 'stock_code', 'ts_code',
        'datetime', 'timestamp', 'time', 'trade_date', 'date',
        'open', 'high', 'low', 'close', 'volume', 'amount'))

    @staticmethod
    def _identity_bad(kdata, symbol=None):
        from core.symbol_identity import (
            symbols_match, a_share_market_code,
            is_valid_identity_value, identity_conflict)
        # 重复列名:df['close'] 变 DataFrame,身份/时间/价/量列重复
        # 无法分辨哪列为准,入口整批拒绝不取首列。
        try:
            _cols = kdata.columns
            if _cols.has_duplicates:
                _dup = {c for c in _cols[_cols.duplicated()]}
                if _dup & ExecutionBenchmarks._DUP_GUARD_COLS:
                    return True
        except Exception:
            return True
        _seen=set(); _has=False
        for c in ('code','symbol','stock_code','ts_code'):
            if c in kdata.columns:
                _has=True
                _raw=list(kdata[c])
                # 身份逐值严格校验(iter223):错市场段(000001.SH/
                # 600000.SZ)/垃圾后缀(600000.XX)/占位词(UNKNOWN/
                # PENDING)与bool/数值/空同等整批拒绝,不得只靠
                # symbols_match 自比自放行报满覆盖
                if any(not is_valid_identity_value(v) for v in _raw):
                    return True
                vals=[v.strip().upper() for v in _raw]
                if len(vals)!=len(_raw): return True  # NaN身份行不得参与计算报满覆盖
                if len(set(vals))>1: return True
                if vals: _seen.add(vals[0])
        if not _has: return True  # 无身份列不可核,拒绝
        _vals=list(_seen)
        if identity_conflict(_vals):
            return True  # 跨身份列互核(裸码桥接错市场亦冲突)
        for _a in _vals:
            for _b in _vals:
                if not symbols_match(_a,_b): return True
        if symbol is not None:
            if not is_valid_identity_value(symbol):
                return True
            # 裸码须推断市场后全等:000001(深)不得匹配000001.SH
            _m,_code=a_share_market_code(symbol)
            _expect=f"{_code}.{_m}" if _m else str(symbol).strip().upper()
            if not all(symbols_match(_expect,v) and (('.' in v) or _m is None or True) for v in _vals):
                return True
            for v in _vals:
                if '.' in v and _m and v.split('.',1)[1]!=_m: return True
                if '.' not in v and _code and v!=_code: return True
        return False
    @staticmethod
    def _ohlc_bad_mask(df):
        if not all(c in df.columns for c in ('high','low','close')):
            if 'close' in df.columns:
                return df['close'].map(lambda x: isinstance(x,bool))
            return pd.Series(False,index=df.index)
        h=pd.to_numeric(df['high'],errors='coerce'); l=pd.to_numeric(df['low'],errors='coerce'); c=pd.to_numeric(df['close'],errors='coerce')
        _bool = pd.Series(False,index=df.index)
        for _col in ('open','high','low','close'):
            if _col in df.columns:
                _bool = _bool | df[_col].map(lambda x: isinstance(x,bool))
        return _bool | ~(np.isfinite(h)&np.isfinite(l)&np.isfinite(c)&(h>0)&(l>0)&(c>0)&(l<=c)&(c<=h)&(l<=h))


    @staticmethod
    def _attrs_degraded(kdata):
        _attrs = getattr(kdata, 'attrs', None)
        if not isinstance(_attrs, dict) or not _attrs:
            return None
        try:
            from core.cache_freshness import attrs_cacheable as _ac
            if not _ac(_attrs):
                return 'attrs_degraded'
        except Exception:
            return 'attrs_unverifiable'
        for _k in ('dropped_rows', 'dropped_bad_rows'):
            _v = _attrs.get(_k)
            if isinstance(_v, (int, float)) and not isinstance(_v, bool) and _v > 0:
                return f'attrs_{_k}={_v}'
        return None

    @classmethod
    def _dedup_times(cls, filtered):
        """重复时间戳:同组价量身份全一致才去重;冲突组整组剔除并计数
        (调用方扣 coverage 并标 degraded),不 keep='last' 静默选边。
        返回 (deduped, conflict_bars)。"""
        if '_t' not in filtered.columns or not filtered.duplicated(subset=['_t']).any():
            return filtered, 0
        _cols = [c for c in ('code', 'symbol', 'stock_code', 'ts_code',
                             'open', 'high', 'low', 'close', 'volume', 'amount')
                 if c in filtered.columns]
        def _norm(_v):
            if isinstance(_v, bool):
                return ('bool', _v)
            try:
                _f = float(_v)
                return ('num', _f) if _f == _f else ('nan',)
            except (TypeError, ValueError):
                return ('str', str(_v).strip().upper())
        # 按位置去重:重复index标签下 .loc[label] 会把同标签行全带回,
        # 去重形同未去且下游长度错位异常
        _pos_of = {}
        for _p, _t in enumerate(filtered['_t']):
            _pos_of.setdefault(_t, []).append(_p)
        _keep_pos, _conflict = [], 0
        for _t, _positions in _pos_of.items():
            if len(_positions) == 1:
                _keep_pos.append(_positions[0]); continue
            _sigs = {tuple(_norm(filtered.iloc[_p][c]) for c in _cols)
                     for _p in _positions}
            if len(_sigs) == 1:
                _keep_pos.append(_positions[0])
            else:
                _conflict += len(_positions)
        return filtered.iloc[sorted(_keep_pos)], _conflict

    @staticmethod
    def _parse_time_value(_v):
        """严格解析:numeric/str YYYYMMDD 按 %Y%m%d,裸 to_datetime 变1970拒绝。"""
        import datetime as _dt
        if isinstance(_v, bool) or _v is None:
            raise ValueError(f'非法日期: {_v!r}')
        if isinstance(_v, pd.Timestamp):
            if pd.isna(_v):
                raise ValueError('NaT日期拒绝')
            return _v
        if isinstance(_v, _dt.datetime):
            return pd.Timestamp(_v)
        if isinstance(_v, _dt.date):
            return pd.Timestamp(_v)
        if isinstance(_v, (int, float)) or type(_v).__module__.startswith('numpy'):
            _f = float(_v)
            if not np.isfinite(_f) or _f != int(_f):
                raise ValueError(f'非法numeric日期: {_v!r}')
            _s = str(int(_f))
            if len(_s) == 8:
                return pd.Timestamp(_dt.datetime.strptime(_s, '%Y%m%d'))
            if len(_s) == 14:
                return pd.Timestamp(_dt.datetime.strptime(_s, '%Y%m%d%H%M%S'))
            raise ValueError(f'numeric日期须YYYYMMDD: {_v!r}')
        _s = str(_v).strip()
        if not _s or _s.lower() in ('nan', 'none', 'nat', '<na>'):
            raise ValueError(f'非法日期: {_v!r}')
        if _s.isdigit() and len(_s) == 8:
            return pd.Timestamp(_dt.datetime.strptime(_s, '%Y%m%d'))
        if _s.isdigit() and len(_s) == 14:
            return pd.Timestamp(_dt.datetime.strptime(_s, '%Y%m%d%H%M%S'))
        _ts = pd.to_datetime(_s, errors='coerce')
        if pd.isna(_ts):
            raise ValueError(f'不可解析日期: {_v!r}')
        return pd.Timestamp(_ts)

    @classmethod
    def _time_axes(cls, kdata):
        """多时间列逐轴严格解析互核,返回 (primary_series, error)。
        冲突陈旧 date 轴不得被新鲜 datetime 掩盖报满覆盖。"""
        _axes = []
        for _c in ('datetime', 'timestamp', 'time', 'trade_date', 'date'):
            if _c in kdata.columns:
                try:
                    _vals = pd.DatetimeIndex(
                        [cls._parse_time_value(_v) for _v in kdata[_c]])
                except Exception:
                    return None, f'invalid_time_axis:{_c}'
                _axes.append((_c, pd.Series(_vals, index=kdata.index)))
        if isinstance(kdata.index, pd.DatetimeIndex):
            if kdata.index.isna().any():
                return None, 'invalid_time_axis:index'
            _axes.append(('index', pd.Series(kdata.index, index=kdata.index)))
        if not _axes:
            return None, 'missing_time'
        for _i in range(len(_axes)):
            for _j in range(_i + 1, len(_axes)):
                _a = pd.DatetimeIndex(_axes[_i][1]); _b = pd.DatetimeIndex(_axes[_j][1])
                try:
                    _a_day, _b_day = _a.normalize(), _b.normalize()
                    _conflict = bool((_a_day != _b_day).any())
                    if not _conflict and not ((_a == _a_day).all() or (_b == _b_day).all()):
                        _conflict = bool((np.abs((_a - _b).total_seconds()) > 1).any())
                except Exception:
                    _conflict = True
                if _conflict:
                    return None, f'time_axis_conflict:{_axes[_i][0]}!={_axes[_j][0]}'
        return _axes[0][1], None

    # iter217 统一未来门:bar 时间戳超过当前+5分钟时钟偏差即未来;
    # 日线日期语义下日期(午夜戳)>今日亦未来。未来 bar 剔除计算
    # 并计入覆盖率分母降覆盖+degraded 披露,不再容忍未来1小时
    # 报覆盖率1.0;历史窗口时间戳都在过去,不误杀。
    _FUTURE_TOLERANCE = pd.Timedelta(minutes=5)

    @classmethod
    def _future_gate(cls, times, start_time, end_time):
        """返回 (future_mask ndarray, end_in_future bool,
        observable_fraction float)。窗口终点在未来时可观测比例
        封顶覆盖率;终点只是窗口界,按超当前+5分钟判定。"""
        _idx = pd.DatetimeIndex(times)
        _now = pd.Timestamp.now(tz=_idx.tz) if _idx.tz is not None \
            else pd.Timestamp.now()
        _future = np.asarray(
            (_idx > _now + cls._FUTURE_TOLERANCE)
            | ((_idx == _idx.normalize())
               & (_idx.normalize() > _now.normalize())))
        _s, _e = pd.Timestamp(start_time), pd.Timestamp(end_time)
        if _e.tzinfo is None and _now.tzinfo is not None:
            _now_cmp = _now.tz_localize(None)
        elif _e.tzinfo is not None and _now.tzinfo is None:
            _now_cmp = _now.tz_localize(_e.tzinfo)
        else:
            _now_cmp = _now
        _end_future = bool(_e > _now_cmp + cls._FUTURE_TOLERANCE)
        if not _end_future:
            return _future, False, 1.0
        _win = (_e - _s).total_seconds()
        if _win <= 0:
            return _future, True, 0.0
        _obs = ((_now_cmp + cls._FUTURE_TOLERANCE - _s).total_seconds()
                / _win)
        return _future, True, min(1.0, max(0.0, _obs))

    @staticmethod
    def _append_degraded(current, reason):
        if not reason:
            return current
        if not current:
            return reason
        return current if reason in current.split(';') \
            else current + ';' + reason

    @staticmethod
    def _expected_bars_for_window(start_time, end_time, expected_bars=None):
        """expected_bars 缺省按窗口工作日历推导(日线口径下限),
        分母不 cap 20:长窗口稀疏 bar 不冒充高覆盖。"""
        if expected_bars is not None:
            import math as _meb
            if isinstance(expected_bars, bool) \
                    or not isinstance(expected_bars, (int, float)) \
                    and type(expected_bars).__module__ != 'numpy' \
                    or not _meb.isfinite(float(expected_bars)) \
                    or float(expected_bars) <= 0 \
                    or float(expected_bars) != int(float(expected_bars)):
                raise ValueError(f'expected_bars须正整数: {expected_bars!r}')
            return float(expected_bars)
        _s, _e = pd.Timestamp(start_time), pd.Timestamp(end_time)
        if _e < _s:
            return 1.0
        _days = pd.bdate_range(_s.normalize(), _e.normalize())
        return float(max(1, len(_days)))

    @staticmethod
    def _sparse_intraday_cap(times, start_time, end_time, expected_bars,
                             n_good):
        """无 expected_bars 的稀疏日内数据不得报满覆盖:按 A股交易时段
        240分钟/日、30分钟粒度推导期望 bar 数(240/30=8根/日),
        实际不足则 coverage 上限=实际/推导期望并标 degraded;
        调用方传 expected_bars 时以其为准不推导。日线(每日1根、
        时间为午夜或单日窗口<3h)不触发。返回 (cap, reason|None)。"""
        if expected_bars is not None or n_good <= 0 or len(times) == 0:
            return 1.0, None
        _s, _e = pd.Timestamp(start_time), pd.Timestamp(end_time)
        _tt = pd.DatetimeIndex(times)
        _tt = _tt[~_tt.isna()]
        if len(_tt) == 0 or (_tt == _tt.normalize()).all():
            return 1.0, None  # 日线口径
        _same_day = _s.normalize() == _e.normalize()
        if _same_day and (_e - _s).total_seconds() < 3 * 3600:
            return 1.0, None  # 短窗口无法推导密度,不误杀
        _per_day = pd.Series(_tt.normalize()).value_counts()
        if not _same_day and (_per_day <= 1).all():
            return 1.0, None  # 每日1根=日线,即使戳带收盘时刻
        if _same_day:
            # 窗口与交易时段重叠分钟数;全在时段外按窗口时长
            _trade_min = 0.0
            for _a, _b in (((9, 30), (11, 30)), ((13, 0), (15, 0))):
                _sa = _s.normalize() + pd.Timedelta(hours=_a[0], minutes=_a[1])
                _sb = _s.normalize() + pd.Timedelta(hours=_b[0], minutes=_b[1])
                _lo, _hi = max(_s, _sa), min(_e, _sb)
                if _hi > _lo:
                    _trade_min += (_hi - _lo).total_seconds() / 60.0
            if _trade_min <= 0:
                _trade_min = (_e - _s).total_seconds() / 60.0
            _derived = max(2, int(round(_trade_min / 30.0)))
        else:
            _days = len(pd.bdate_range(_s.normalize(), _e.normalize()))
            _derived = max(2, _days * 8)
        if n_good >= _derived:
            return 1.0, None
        return (n_good / _derived,
                f'sparse_intraday_derived_expected_{_derived}')

    def calculate_twap(self, kdata: pd.DataFrame, start_time: datetime,
                       end_time: datetime, expected_bars=None) -> Optional[float]:
        self.last_twap_degraded = None; self.last_twap_coverage = None
        """
        计算时间加权平均价格 (TWAP)

        Args:
            kdata: K线数据，包含时间、开高低收等字段
            start_time: 开始时间
            end_time: 结束时间

        Returns:
            float: TWAP价格
        """
        try:
            if expected_bars is not None:
                import math as _mb
                if isinstance(expected_bars,bool) or type(expected_bars).__name__=='bool_' or (not isinstance(expected_bars,(int,float)) and type(expected_bars).__module__!='numpy') or not _mb.isfinite(float(expected_bars)) or float(expected_bars)<=0 or float(expected_bars)!=int(float(expected_bars)):
                    self.last_twap_degraded='invalid_expected_bars'; self.last_twap_coverage=0.0; return None
            if kdata is None or kdata.empty:
                self.last_twap_degraded='empty_data'; self.last_twap_coverage=0.0; return None
            _ad = self._attrs_degraded(kdata)
            if _ad:
                self.last_twap_degraded=_ad; self.last_twap_coverage=0.0; return None
            if self._identity_bad(kdata):
                self.last_twap_degraded='multi_symbol_identity'; self.last_twap_coverage=0.0; return None
            _times, _terr = self._time_axes(kdata)
            if _terr:
                self.logger.warning(f"K线时间轴不可信: {_terr}")
                self.last_twap_degraded=_terr; self.last_twap_coverage=0.0; return None
            _ord = np.argsort(_times.to_numpy(), kind='stable')
            kdata = kdata.iloc[_ord]; _times = _times.iloc[_ord]
            # iter217:未来 bar 剔除+计入覆盖分母+披露,窗口终点
            # 在未来以可观测比例封顶覆盖,不再容忍未来1小时满覆盖
            _future_mask, _end_future, _obs_frac = self._future_gate(
                _times, start_time, end_time)
            mask = (_times >= pd.Timestamp(start_time)) & (_times <= pd.Timestamp(end_time))
            _future_in_window = int(
                (_future_mask & mask.to_numpy()).sum())
            if _future_in_window:
                self.last_twap_degraded = self._append_degraded(
                    self.last_twap_degraded,
                    f'future_bars_excluded:{_future_in_window}')
            if _end_future:
                self.last_twap_degraded = self._append_degraded(
                    self.last_twap_degraded, 'future_window')
            mask = mask & pd.Series(~_future_mask, index=_times.index)
            filtered_data = kdata[mask].copy(); filtered_data['_t']=_times[mask]
            filtered_data, _conflict = self._dedup_times(filtered_data)
            filtered_data = filtered_data.reset_index(drop=True)  # 重复index标签下游按标签对齐会膨胀错位
            if _conflict:
                self.last_twap_degraded = self._append_degraded(
                    self.last_twap_degraded,
                    'duplicate_timestamp_conflict')
            if filtered_data.empty:
                if not _conflict:
                    self.last_twap_degraded = self._append_degraded(
                        self.last_twap_degraded, 'empty_window')
                self.last_twap_coverage=0.0; return None
            # 计算每个时间段的典型价格 (High + Low + Close) / 3
            if all(col in filtered_data.columns for col in ['high', 'low', 'close']):
                typical_prices = (filtered_data['high'] + filtered_data['low'] + filtered_data['close']) / 3
            elif 'close' in filtered_data.columns:
                typical_prices = filtered_data['close']
            else:
                self.logger.warning("K线数据缺少价格字段")
                self.last_twap_degraded=self._append_degraded(
                    self.last_twap_degraded, 'missing_price')
                self.last_twap_coverage=0.0; return None

            _total_bars = (len(filtered_data)+_conflict
                           +int(_times.isna().sum())+_future_in_window)
            typical_prices = pd.to_numeric(typical_prices,errors='coerce')
            _good = np.isfinite(typical_prices) & (typical_prices > 0) & ~self._ohlc_bad_mask(filtered_data)
            typical_prices = typical_prices[_good]
            _span=(filtered_data['_t'].max()-filtered_data['_t'].min()).total_seconds()
            _win=max((pd.Timestamp(end_time)-pd.Timestamp(start_time)).total_seconds(),1)
            _span_cov=min(1.0,_span/_win) if len(filtered_data)>1 else 0.0
            _exp = self._expected_bars_for_window(start_time, end_time, expected_bars)
            _density = min(1.0, len(typical_prices)/max(1.0, _exp)) if _win>86400 else 1.0
            _sparse_cap, _sparse_reason = self._sparse_intraday_cap(
                filtered_data['_t'], start_time, end_time, expected_bars,
                len(typical_prices))
            self.last_twap_coverage = min(len(typical_prices)/max(_total_bars,int(expected_bars) if expected_bars else 0) if _total_bars else 0.0,_span_cov if _win>86400*0.2 else 1.0,_density,_sparse_cap,_obs_frac)
            if _sparse_reason:
                self.last_twap_degraded = self._append_degraded(
                    self.last_twap_degraded, _sparse_reason)
            if len(typical_prices)==1 and not expected_bars:
                self.last_twap_coverage=min(self.last_twap_coverage,0.5)
                self.last_twap_degraded=self._append_degraded(
                    self.last_twap_degraded, 'single_bar_partial')
            if typical_prices.empty or self.last_twap_coverage <= 0.5:
                _reasons = [r for r in (self.last_twap_degraded,
                                        'insufficient_coverage') if r]
                self.last_twap_degraded = ';'.join(dict.fromkeys(
                    ';'.join(_reasons).split(';')))
                return None
            # 真时间加权:权重=到下一根bar的工作日时长(周末不计,
            # 周五bar不因跨周末权重放大3倍),并封顶中位间隔
            # (隔夜/假期跳空不放大单根权重),末根用中位间隔
            _tt = filtered_data.loc[typical_prices.index,'_t']
            if len(typical_prices)>1:
                def _business_seconds(_a, _b):
                    _a, _b = pd.Timestamp(_a), pd.Timestamp(_b)
                    if _b <= _a:
                        return 0.0
                    if (_b - _a).days > 366:
                        return (_b - _a).total_seconds() * 5.0 / 7.0
                    _total, _cur = 0.0, _a
                    while _cur < _b:
                        _next = min(_b, _cur.normalize() + pd.Timedelta(days=1))
                        if _cur.weekday() < 5:
                            _total += (_next - _cur).total_seconds()
                        _cur = _next
                    return _total
                _times_list = list(_tt)
                _diffs = pd.Series(
                    [_business_seconds(_times_list[_i], _times_list[_i + 1])
                     for _i in range(len(_times_list) - 1)] + [np.nan],
                    index=typical_prices.index, dtype=float)
                _pos_diffs = _diffs.iloc[:-1]
                _pos_diffs = _pos_diffs[np.isfinite(_pos_diffs) & (_pos_diffs > 0)]
                _med = _pos_diffs.median() if len(_pos_diffs) else 1.0
                if not (_med and np.isfinite(_med) and _med > 0):
                    _med = 1.0
                _w = _diffs.fillna(_med).clip(upper=_med)
                _w = _w.where(np.isfinite(_w) & (_w > 0), 0.0)
                twap = float((typical_prices*_w).sum()/_w.sum()) if _w.sum()>0 else float(typical_prices.mean())
            else:
                twap = float(typical_prices.mean())

            self.logger.debug(f"TWAP计算完成: {twap:.4f}, 数据点数: {len(filtered_data)}")
            return float(twap)

        except Exception as e:
            self.logger.error(f"TWAP计算失败: {e}")
            self.last_twap_degraded = f'exception:{type(e).__name__}'
            self.last_twap_coverage = 0.0
            return None

    def calculate_vwap(self, kdata: pd.DataFrame, start_time: datetime,
                       end_time: datetime, expected_bars=None) -> Optional[float]:
        self.last_vwap_degraded = None; self.last_vwap_coverage = None; self.last_vwap_bar_coverage = None
        """
        计算成交量加权平均价格 (VWAP)

        Args:
            kdata: K线数据，包含时间、价格、成交量等字段
            start_time: 开始时间
            end_time: 结束时间

        Returns:
            float: VWAP价格
        """
        try:
            if expected_bars is not None:
                import math as _mb
                if isinstance(expected_bars,bool) or type(expected_bars).__name__=='bool_' or (not isinstance(expected_bars,(int,float)) and type(expected_bars).__module__!='numpy') or not _mb.isfinite(float(expected_bars)) or float(expected_bars)<=0 or float(expected_bars)!=int(float(expected_bars)):
                    self.last_vwap_degraded='invalid_expected_bars'; self.last_vwap_coverage=0.0; self.last_vwap_bar_coverage=0.0; return None
            if kdata is None or kdata.empty:
                self.last_vwap_degraded='empty_data'; self.last_vwap_coverage=0.0; self.last_vwap_bar_coverage=0.0; return None
            _ad = self._attrs_degraded(kdata)
            if _ad:
                self.last_vwap_degraded=_ad; self.last_vwap_coverage=0.0
                self.last_vwap_bar_coverage=0.0; return None
            if self._identity_bad(kdata):
                self.last_vwap_degraded='multi_symbol_identity'; self.last_vwap_coverage=0.0; self.last_vwap_bar_coverage=0.0; return None
            _times, _terr = self._time_axes(kdata)
            if _terr:
                self.logger.warning(f"K线时间轴不可信: {_terr}")
                self.last_vwap_degraded=_terr; self.last_vwap_coverage=0.0
                self.last_vwap_bar_coverage=0.0; return None
            _ord = np.argsort(_times.to_numpy(), kind='stable')
            kdata = kdata.iloc[_ord]; _times = _times.iloc[_ord]
            # iter217:同 TWAP,未来 bar 剔除+计入 bar 覆盖分母+
            # 披露,窗口终点在未来以可观测比例封顶 bar 覆盖
            _future_mask, _end_future, _obs_frac = self._future_gate(
                _times, start_time, end_time)
            mask = (_times >= pd.Timestamp(start_time)) & (_times <= pd.Timestamp(end_time))
            _future_in_window = int(
                (_future_mask & mask.to_numpy()).sum())
            # 未来 bar 的正成交量计入量覆盖分母,剔除后不报满覆盖
            _future_pos_vol = 0.0
            if _future_in_window and 'volume' in kdata.columns:
                _fmask = mask & pd.Series(_future_mask, index=_times.index)
                _fv = pd.to_numeric(
                    kdata.loc[_fmask, 'volume'], errors='coerce').mask(
                    kdata.loc[_fmask, 'volume'].map(
                        lambda x: isinstance(x, bool)))
                _fv = _fv[(_fv > 0) & np.isfinite(_fv)]
                _future_pos_vol = float(_fv.sum()) if len(_fv) else 0.0
            if _future_in_window:
                self.last_vwap_degraded = self._append_degraded(
                    self.last_vwap_degraded,
                    f'future_bars_excluded:{_future_in_window}')
            if _end_future:
                self.last_vwap_degraded = self._append_degraded(
                    self.last_vwap_degraded, 'future_window')
            mask = mask & pd.Series(~_future_mask, index=_times.index)
            filtered_data = kdata[mask].copy(); filtered_data['_t']=_times[mask]
            _nat=int(_times.isna().sum())
            filtered_data, _conflict = self._dedup_times(filtered_data)
            filtered_data = filtered_data.reset_index(drop=True)  # 重复index标签下游按标签对齐会膨胀错位
            if _conflict:
                self.last_vwap_degraded = self._append_degraded(
                    self.last_vwap_degraded,
                    'duplicate_timestamp_conflict')
            if filtered_data.empty:
                if not _conflict:
                    self.last_vwap_degraded = self._append_degraded(
                        self.last_vwap_degraded, 'empty_window')
                self.last_vwap_coverage=0.0; self.last_vwap_bar_coverage=0.0; return None
            # 检查必要字段
            if 'volume' not in filtered_data.columns:
                self.logger.warning("K线数据缺少成交量字段,VWAP未评估不以TWAP冒充")
                self.last_vwap_degraded = self._append_degraded(
                    self.last_vwap_degraded, 'missing_volume')
                self.last_vwap_coverage=0.0; self.last_vwap_bar_coverage=0.0
                return None

            # 计算典型价格
            if all(col in filtered_data.columns for col in ['high', 'low', 'close']):
                typical_prices = (pd.to_numeric(filtered_data['high'],errors='coerce') + pd.to_numeric(filtered_data['low'],errors='coerce') + pd.to_numeric(filtered_data['close'],errors='coerce')) / 3
            elif 'close' in filtered_data.columns:
                typical_prices = pd.to_numeric(filtered_data['close'],errors='coerce')
            else:
                self.logger.warning("K线数据缺少价格字段"); self.last_vwap_degraded=self._append_degraded(self.last_vwap_degraded,'missing_price'); self.last_vwap_coverage=0.0; self.last_vwap_bar_coverage=0.0; return None

            # 计算VWAP = Σ(典型价格 × 成交量) / Σ(成交量)
            volumes = pd.to_numeric(filtered_data['volume'],errors='coerce').mask(filtered_data['volume'].map(lambda x: isinstance(x,bool)))

            # 过滤零成交量的数据
            valid_mask = (volumes > 0) & np.isfinite(volumes) & np.isfinite(typical_prices) & (typical_prices > 0) & ~self._ohlc_bad_mask(filtered_data)
            if not valid_mask.any():
                self.logger.warning("所有数据成交量为零,VWAP未评估不以TWAP冒充")
                self.last_vwap_degraded = self._append_degraded(
                    self.last_vwap_degraded, 'zero_volume')
                self.last_vwap_coverage=0.0; self.last_vwap_bar_coverage=0.0
                return None

            _pos_vol=volumes[(volumes>0)&np.isfinite(volumes)]
            self.last_vwap_coverage = float(volumes[valid_mask].sum()/(_pos_vol.sum()+_future_pos_vol)) if len(_pos_vol) and (_pos_vol.sum()+_future_pos_vol)>0 else 0.0
            self.last_vwap_bar_coverage = float(valid_mask.sum())/max(len(filtered_data)+_conflict+_nat+_future_in_window,int(expected_bars) if expected_bars else 0) if len(filtered_data) else 0.0
            _span=(filtered_data['_t'].max()-filtered_data['_t'].min()).total_seconds()
            _win=max((pd.Timestamp(end_time)-pd.Timestamp(start_time)).total_seconds(),1)
            if _win>86400*0.2:
                _span_cov=min(1.0,_span/_win) if len(filtered_data)>1 else 0.0
                _exp = self._expected_bars_for_window(start_time, end_time, expected_bars)
                _density=min(1.0, float(valid_mask.sum())/max(1.0, _exp)) if _win>86400 else 1.0
                self.last_vwap_bar_coverage=min(self.last_vwap_bar_coverage,_span_cov,_density)
            _sparse_cap, _sparse_reason = self._sparse_intraday_cap(
                filtered_data['_t'], start_time, end_time, expected_bars,
                int(valid_mask.sum()))
            self.last_vwap_bar_coverage = min(self.last_vwap_bar_coverage,
                                              _sparse_cap, _obs_frac)
            if _sparse_reason:
                self.last_vwap_degraded = self._append_degraded(
                    self.last_vwap_degraded, _sparse_reason)
            if int(valid_mask.sum())==1 and not expected_bars:
                self.last_vwap_bar_coverage=min(self.last_vwap_bar_coverage,0.5)
                self.last_vwap_degraded=self._append_degraded(
                    self.last_vwap_degraded, 'single_bar_partial')
            if self.last_vwap_coverage <= 0.5 or self.last_vwap_bar_coverage <= 0.5:
                _reasons = [r for r in (self.last_vwap_degraded,
                                        'insufficient_coverage') if r]
                self.last_vwap_degraded = ';'.join(dict.fromkeys(
                    ';'.join(_reasons).split(';')))
                return None
            valid_prices = typical_prices[valid_mask]
            valid_volumes = volumes[valid_mask]
            total_volume = valid_volumes.sum()
            if not total_volume or not np.isfinite(total_volume):
                return None
            # amount 优先:真成交额/量比典型价加权准。单位推断:
            # implied=amount/volume 与典型价比,候选缩放(股/手/万元)
            # 中选使 implied 落入价区间的;单位不明降级典型价近似并标注
            self.last_vwap_method = 'typical_price_approx'
            vwap = None
            if 'amount' in filtered_data.columns:
                _amounts = pd.to_numeric(filtered_data['amount'], errors='coerce') \
                    .mask(filtered_data['amount'].map(lambda x: isinstance(x, bool)))
                _amt_mask = valid_mask & np.isfinite(_amounts) & (_amounts > 0)
                _amt_vol = volumes[_amt_mask].sum()
                if _amt_vol > 0 and _amt_vol / total_volume > 0.5:
                    _implied = _amounts[_amt_mask] / volumes[_amt_mask]
                    _ref = typical_prices[_amt_mask]
                    _best = None
                    for _scale in (1.0, 100.0, 0.01, 10000.0, 0.0001):
                        _adj = _implied / _scale
                        _ratio = (_adj / _ref).replace([np.inf, -np.inf], np.nan)
                        _in = ((_ratio >= 0.5) & (_ratio <= 2.0)).mean()
                        _err = float(np.nanmedian(np.abs(np.log(_ratio)))) \
                            if _ratio.notna().any() else float('inf')
                        if _in >= 0.8 and (_best is None or _err < _best[0]):
                            _best = (_err, _scale)
                    if _best is not None:
                        vwap = float(_amounts[_amt_mask].sum()
                                     / (_amt_vol * _best[1]))
                        self.last_vwap_method = 'amount_over_volume'
                        if _amt_vol < total_volume:
                            self.last_vwap_degraded = \
                                (self.last_vwap_degraded + ';' if self.last_vwap_degraded else '') \
                                + 'amount_partial_coverage'
                    else:
                        self.last_vwap_degraded = \
                            (self.last_vwap_degraded + ';' if self.last_vwap_degraded else '') \
                            + 'amount_unit_unknown_approx_typical_price'
            if vwap is None:
                vwap = float((valid_prices * valid_volumes).sum() / total_volume)
            if not np.isfinite(vwap):
                self.last_vwap_degraded = 'overflow_not_finite'
                self.last_vwap_coverage=0.0; self.last_vwap_bar_coverage=0.0
                return None
            self.logger.debug(f"VWAP计算完成: {vwap:.4f}, 总成交量: {total_volume}")
            return float(vwap)

        except Exception as e:
            self.logger.error(f"VWAP计算失败: {e}")
            self.last_vwap_degraded = f'exception:{type(e).__name__}'
            self.last_vwap_coverage = 0.0; self.last_vwap_bar_coverage = 0.0
            return None

    def calculate_execution_deviation(self, execution_price: float,
                                      benchmark_price: float) -> Optional[float]:
        """
        计算执行偏差

        Args:
            execution_price: 实际执行价格
            benchmark_price: 基准价格

        Returns:
            float: 执行偏差（百分比）
        """
        try:
            if isinstance(benchmark_price,bool) or isinstance(execution_price,bool) or not benchmark_price or not np.isfinite(benchmark_price) or benchmark_price <= 0 \
                    or not np.isfinite(execution_price) or execution_price <= 0:
                return None  # 无基准未知,不报0偏差完美执行

            deviation = ((execution_price - benchmark_price) / benchmark_price) * 100
            return float(deviation) if np.isfinite(deviation) else None

        except Exception as e:
            self.logger.error(f"执行偏差计算失败: {e}")
            return None

    def calculate_implementation_shortfall(self, decision_price: float,
                                           execution_price: float,
                                           shares: int, side: str = 'buy') -> Dict[str, float]:
        """
        计算实施缺口 (Implementation Shortfall)

        Args:
            decision_price: 决策价格
            execution_price: 执行价格
            shares: 股数

        Returns:
            Dict[str, float]: 实施缺口分析结果
        """
        try:
            if isinstance(decision_price,bool) or isinstance(execution_price,bool) or not decision_price or not np.isfinite(decision_price) or decision_price <= 0 or not shares \
                    or isinstance(shares, bool) or not np.isfinite(shares) or shares <= 0 or float(shares)!=int(float(shares)) \
                    or not np.isfinite(execution_price) or execution_price <= 0:
                return {
                    'implementation_shortfall': None,
                    'shortfall_bps': None,
                    'shortfall_amount': None
                }

            if str(side).lower() not in ('buy','sell'):
                return {'implementation_shortfall':None,'shortfall_bps':None,'shortfall_amount':None,'degraded':'unknown_side'}
            # 成本口径:买入高于决策价为成本,卖出低于决策价为成本
            shortfall_per_share = (execution_price - decision_price) if str(side).lower()=='buy' else (decision_price - execution_price)
            total_shortfall = shortfall_per_share * shares

            # 转换为基点 (basis points)
            shortfall_bps = (shortfall_per_share / decision_price) * 10000

            # 计算百分比
            shortfall_pct = (shortfall_per_share / decision_price) * 100

            if not all(np.isfinite(x) for x in (shortfall_pct, shortfall_bps, total_shortfall)):
                return {'implementation_shortfall': None, 'shortfall_bps': None,
                        'shortfall_amount': None, 'degraded': 'overflow_not_finite'}
            result = {
                'implementation_shortfall': float(shortfall_pct),
                'shortfall_bps': float(shortfall_bps),
                'shortfall_amount': float(total_shortfall)
            }

            self.logger.debug(f"实施缺口计算完成: {shortfall_pct:.4f}%")
            return result

        except Exception as e:
            self.logger.error(f"实施缺口计算失败: {e}")
            return {
                'implementation_shortfall': None,
                'shortfall_bps': None,
                'shortfall_amount': None
            }

    def calculate_market_impact(self, pre_trade_price: float,
                                post_trade_price: float,
                                trade_volume: int,
                                avg_daily_volume: int, side: str = 'buy') -> Dict[str, float]:
        """
        计算市场冲击

        Args:
            pre_trade_price: 交易前价格
            post_trade_price: 交易后价格
            trade_volume: 交易量
            avg_daily_volume: 平均日成交量

        Returns:
            Dict[str, float]: 市场冲击分析结果
        """
        try:
            if isinstance(pre_trade_price,bool) or isinstance(post_trade_price,bool) or not pre_trade_price or not np.isfinite(pre_trade_price) or pre_trade_price <= 0 or not avg_daily_volume \
                    or isinstance(trade_volume, bool) or not np.isfinite(trade_volume) or trade_volume < 0 or float(trade_volume)!=int(float(trade_volume)) \
                    or isinstance(avg_daily_volume, bool) or not np.isfinite(avg_daily_volume) or avg_daily_volume <= 0 \
                    or not np.isfinite(post_trade_price) or post_trade_price <= 0:
                return {
                    'market_impact': None,
                    'impact_bps': None,
                    'participation_rate': None
                }

            if str(side).lower() not in ('buy','sell'):
                return {'market_impact':None,'impact_bps':None,'participation_rate':None,'degraded':'unknown_side'}
            _sign = 1 if str(side).lower()=='buy' else -1
            price_impact = _sign * ((post_trade_price - pre_trade_price) / pre_trade_price) * 100

            # 转换为基点
            impact_bps = price_impact * 100

            # 计算参与率
            participation_rate = (trade_volume / avg_daily_volume) * 100 if avg_daily_volume > 0 else 0

            if not all(np.isfinite(x) for x in (price_impact,impact_bps,participation_rate)):
                return {'market_impact':None,'impact_bps':None,'participation_rate':None}
            result = {
                'market_impact': float(price_impact),
                'impact_bps': float(impact_bps),
                'participation_rate': float(participation_rate)
            }

            self.logger.debug(f"市场冲击计算完成: {price_impact:.4f}%")
            return result

        except Exception as e:
            self.logger.error(f"市场冲击计算失败: {e}")
            return {
                'market_impact': None,
                'impact_bps': None,
                'participation_rate': None
            }

    def get_benchmark_prices(self, symbol: str, start_time: datetime,
                             end_time: datetime) -> Dict[str, float]:
        """
        获取指定时间段的基准价格

        Args:
            symbol: 股票代码
            start_time: 开始时间
            end_time: 结束时间

        Returns:
            Dict[str, float]: 基准价格字典
        """
        try:
            from datetime import datetime as _dt, timedelta as _td
            if end_time > _dt.now() + _td(minutes=5) or start_time > end_time:
                self.last_twap_degraded='future_window'; self.last_vwap_degraded='future_window'
                return {'twap':None,'vwap':None,'open':None,'close':None,'high':None,'low':None,'degraded':'future_window'}
            # 尝试从数据管理器获取K线数据
            from core.services.unified_data_manager import UnifiedDataManager, get_unified_data_manager

            data_manager = get_unified_data_manager()
            _mins = max(1, int((end_time-start_time).total_seconds()//60)+1)
            kdata = data_manager.get_kdata(symbol, period='1', count=min(_mins,200000))

            if kdata is not None and not kdata.empty and self._identity_bad(kdata, symbol):
                self.last_twap_degraded='identity_mismatch'; self.last_vwap_degraded='identity_mismatch'; return {'twap':None,'vwap':None,'open':None,'close':None,'high':None,'low':None,'degraded':'identity_mismatch'}
            if kdata is None or kdata.empty:
                self.logger.warning(f"无法获取{symbol}的K线数据")
                return {
                    'twap': None, 'vwap': None, 'open': None,
                    'close': None, 'high': None, 'low': None,
                    'degraded': 'no_kdata',
                }

            # 计算各种基准价格
            _exp=min(int((pd.Timestamp(end_time)-pd.Timestamp(start_time)).total_seconds()//60)+1,240) if pd.Timestamp(start_time).date()==pd.Timestamp(end_time).date() else None
            twap = self.calculate_twap(kdata, start_time, end_time, expected_bars=_exp)
            vwap = self.calculate_vwap(kdata, start_time, end_time, expected_bars=_exp)

            # 获取开高低收价格:与TWAP/VWAP同一时间窗,窗口外价格不污染基准
            _times, _terr = self._time_axes(kdata)
            if _terr:
                _win = kdata.iloc[0:0]  # 时间轴冲突/缺失不得拿首轴冒充窗口基准
                if not getattr(self, 'last_twap_degraded', None):
                    self.last_twap_degraded = _terr
                if not getattr(self, 'last_vwap_degraded', None):
                    self.last_vwap_degraded = _terr
            else:
                _mask = (_times >= pd.Timestamp(start_time)) & (_times <= pd.Timestamp(end_time))
                # iter217:窗口 OHLC 同样剔除未来 bar,不拿未来价冒充基准
                _fmask, _ef, _of = self._future_gate(
                    _times, start_time, end_time)
                _mask = _mask & pd.Series(~_fmask, index=_times.index)
                _win = kdata[_mask].copy()
                _win = _win.assign(_t=_times[_mask]).sort_values('_t')
                _win, _win_conflict = self._dedup_times(_win)
                _win = _win.reset_index(drop=True)
                if _win_conflict and not getattr(self, 'last_twap_degraded', None):
                    self.last_twap_degraded = 'duplicate_timestamp_conflict'
            first_row = _win.iloc[0] if len(_win) > 0 else None
            last_row = _win.iloc[-1] if len(_win) > 0 else None

            def _pos(v):
                try:
                    v = float(v)
                except (TypeError, ValueError):
                    return None
                return v if np.isfinite(v) and v > 0 else None
            _good=_win[~self._ohlc_bad_mask(_win)] if len(_win) else _win
            _gf=_good.iloc[0] if len(_good) else None
            _gl=_good.iloc[-1] if len(_good) else None
            open_price = _pos(_gf['open']) if _gf is not None and 'open' in _gf and not isinstance(_gf['open'],bool) else None
            close_price = _pos(_gl['close']) if _gl is not None and 'close' in _gl and not isinstance(_gl['close'],bool) else None
            _dropped=int(len(_win)-len(_good))
            high_price = _pos(_good['high'].max()) if 'high' in _good.columns and len(_good) else None
            low_price = _pos(_good['low'].min()) if 'low' in _good.columns and len(_good) else None

            result = {
                'twap': twap, 'twap_coverage': getattr(self,'last_twap_coverage',None), 'twap_degraded': getattr(self,'last_twap_degraded',None),
                'vwap': vwap, 'vwap_coverage': getattr(self,'last_vwap_coverage',None), 'vwap_bar_coverage': getattr(self,'last_vwap_bar_coverage',None), 'vwap_degraded': getattr(self,'last_vwap_degraded',None), 'vwap_method': getattr(self,'last_vwap_method',None),
                'dropped_bad_rows': _dropped,
                'degraded': getattr(self,'last_twap_degraded',None) or getattr(self,'last_vwap_degraded',None),
                'open': open_price,
                'close': close_price,
                'high': high_price,
                'low': low_price
            }

            self.logger.info(f"基准价格计算完成: {symbol}, TWAP={twap}, VWAP={vwap}")
            return result

        except Exception as e:
            self.logger.error(f"基准价格获取失败: {e}")
            return {
                'twap': None,
                'vwap': None,
                'open': None,
                'close': None,
                'high': None,
                'low': None,
                'degraded': f'exception:{type(e).__name__}',
                'error': str(e),
            }

# 全局实例
_execution_benchmarks = None

def get_execution_benchmarks() -> ExecutionBenchmarks:
    """获取执行基准计算器实例"""
    global _execution_benchmarks
    if _execution_benchmarks is None:
        _execution_benchmarks = ExecutionBenchmarks()
    return _execution_benchmarks
