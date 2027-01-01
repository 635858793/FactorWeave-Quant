# ⚠️ 此文件为 legacy 代码，功能已迁移至 core/signal/
# 新代码请使用 from core.signal import ...
# 保留此文件仅用于向后兼容

import numpy as np
import pandas as pd
try:
    from loguru import logger
except ImportError:
    import logging
    logger = logging.getLogger(__name__)



def _parse_time_value(_v):
    """严格解析单个时间值:numeric/str YYYYMMDD 按 %Y%m%d 校验合法日历
    (与 core.data_schemas/unified_data_manager 同口径),裸 to_datetime
    会把 20240102 当纳秒变 1970 绕未来门,20991301 亦须拒绝。"""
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


def _parse_time_series(_series, _col):
    try:
        return pd.DatetimeIndex([_parse_time_value(_v) for _v in _series])
    except ValueError:
        raise
    except Exception as _e:
        raise ValueError(f'{_col} 含非法日期拒绝: {_e}') from _e


def _check_time_axis(_vals, _col):
    if _vals.duplicated().any():
        raise ValueError(f'{_col} 日期重复拒绝')
    if not _vals.is_monotonic_increasing:
        raise ValueError(f'{_col} 日期非单调递增拒绝')
    _now = pd.Timestamp.now(tz=_vals.tz) if _vals.tz is not None else pd.Timestamp.now()
    if (_vals > _now + pd.Timedelta(days=1)).any():
        raise ValueError(f'{_col} 未来日期拒绝')


def _axes_conflict(_a, _b):
    """多时间轴互核:日期粒度轴与日内轴同日一致即可,双日内轴须同刻。"""
    if len(_a) != len(_b):
        return True
    try:
        return _axes_conflict_inner(_a, _b)
    except Exception:
        return True  # 时区/形态不可比=冲突,fail-closed


def _axes_conflict_inner(_a, _b):
    _a_day = _a.normalize(); _b_day = _b.normalize()
    if (_a_day != _b_day).any():
        return True
    _a_date_only = bool((_a == _a_day).all()); _b_date_only = bool((_b == _b_day).all())
    if _a_date_only or _b_date_only:
        return False
    return bool((np.abs((_a - _b).total_seconds()) > 1).any())


def _guard_time_axis_single(df):
    # 多时间列逐轴严格解析互核:陈旧/未来轴不得被首轴掩盖;
    # numeric YYYYMMDD 严格 %Y%m%d,非法日历/未来拒绝
    _axes = []
    for _c in ('date', 'datetime', 'trade_date', 'timestamp', 'time'):
        if _c in df.columns:
            _vals = _parse_time_series(df[_c], _c)
            _check_time_axis(_vals, _c)
            _axes.append((_c, _vals))
    if isinstance(df.index, pd.DatetimeIndex):
        if df.index.isna().any():
            raise ValueError('时间索引含NaT拒绝')
        _check_time_axis(df.index, 'index')
        _axes.append(('index', df.index))
    elif not _axes:
        # 无时间列时仅当索引名为时间名或全为 YYYYMMDD 才按时间轴校验,
        # 普通 RangeIndex 保持既有无时间轴契约
        _iname = str(df.index.name or '').strip().lower()
        _raw = list(df.index)
        _looks_ymd = bool(_raw) and all(
            (isinstance(_v, (int, float)) and not isinstance(_v, bool)
             and float(_v) == int(float(_v)) and len(str(int(float(_v)))) in (8, 14))
            or (isinstance(_v, str) and _v.strip().isdigit()
                and len(_v.strip()) in (8, 14)) for _v in _raw)
        if _iname in ('date', 'datetime', 'trade_date', 'timestamp', 'time') or _looks_ymd:
            _vals = _parse_time_series(_raw, 'index')
            _check_time_axis(_vals, 'index')
            _axes.append(('index', _vals))
        else:
            return
    for _i in range(len(_axes)):
        for _j in range(_i + 1, len(_axes)):
            if _axes_conflict(_axes[_i][1], _axes[_j][1]):
                raise ValueError(
                    f'时间轴冲突拒绝: {_axes[_i][0]} 与 {_axes[_j][0]} 不一致')


def _guard_time_axis(df):
    # panel多标的:按标的分组校验,共享日期不误杀,组内重复/降序/未来仍拒
    for _idcol in ('symbol','stock_code','code','ts_code'):
        if _idcol in df.columns and df[_idcol].nunique(dropna=True) > 1:
            for _, _grp in df.groupby(_idcol, sort=False):
                _guard_time_axis_single(_grp)
            return
    _guard_time_axis_single(df)

def _causal_min_hold(signal: pd.Series, min_hold_periods: int) -> pd.Series:
    """Causal version of the min-hold filter.

    The old filter cancelled a signal whose TOTAL run length (including
    future bars) was < min_hold -- lookahead: bar t's signal depended on
    bar t+1. Here a new signal only takes effect after it has persisted
    for ``min_hold_periods`` consecutive bars (confirmation delay), and
    dropping back to 0/flat is immediate. Only past/current bars are used.
    """
    if min_hold_periods <= 1:
        return signal
    out = np.zeros(len(signal), dtype=float)
    current = 0.0
    pending = 0.0
    pending_len = 0
    for i, v in enumerate(signal.values):
        if v == current:
            pending, pending_len = v, 0
        elif v == 0:
            current, pending, pending_len = 0.0, 0.0, 0
        else:
            if v == pending:
                pending_len += 1
            else:
                pending, pending_len = v, 1
            if pending_len >= min_hold_periods:
                current, pending, pending_len = v, v, 0
        out[i] = current
    return pd.Series(out, index=signal.index)

def generate_enhanced_trading_signals(df):
    """
    根据模型预测生成交易信号

    参数:
        df: 包含预测结果的DataFrame

    返回:
        DataFrame: 添加了交易信号的DataFrame
    """
    _guard_time_axis(df)
    # 确保DataFrame有预测结果(概率列齐备时可无predictions,iter178契约对齐)
    if 'predictions' not in df.columns and 'predicted_signal' not in df.columns and not all(c in df.columns for c in ('buy_prob','sell_prob')):
        raise ValueError("DataFrame中缺少模型预测结果")

    # 使用哪个列作为原始预测
    pred_col = 'predictions' if 'predictions' in df.columns else ('predicted_signal' if 'predicted_signal' in df.columns else None)

    # 创建结果的副本
    result_df = df.copy()

    # 初始设置信号为0（持有）
    result_df['signal'] = 0

    # 跨身份列互核:symbol与ts_code冲突拒绝(单列多值分组前先查冲突)
    _idvals=[]
    for _c in ('symbol','stock_code','code','ts_code'):
        if _c in df.columns:
            _u=[v for v in df[_c].dropna().unique() if str(v).strip()]
            if len(_u)==1: _idvals.append(_u[0])
    if len(_idvals)>1:
        from core.symbol_identity import identity_conflict as _ic
        if _ic(_idvals): raise ValueError(f'身份列互斥拒绝生成信号:{_idvals!r}')
    # 多标的 panel 必须按标的分组,禁止跨标的串联 min_hold/diff/position
    for _idcol in ('symbol','stock_code','code','ts_code'):
        if _idcol in df.columns and (df[_idcol].isna().any() or (df[_idcol].astype(str).str.strip()=='').any()):
            raise ValueError(f"{_idcol} 身份列含空值拒绝生成信号")
        if _idcol in df.columns and df[_idcol].nunique(dropna=True) > 1:
            _parts=[]
            for _sym,_grp in df.groupby(_idcol, sort=False):
                _parts.append(generate_enhanced_trading_signals(_grp.copy()))
            return pd.concat(_parts).sort_index()
    # 优先使用概率进行信号生成（如果有的话）
    if all(col in df.columns for col in ['buy_prob', 'sell_prob']):
        for _pc in ('buy_prob','sell_prob'):
            if result_df[_pc].dtype==bool or result_df[_pc].map(lambda v:isinstance(v,bool)).any():
                raise ValueError(f"{_pc} bool概率拒绝")
            _pv=pd.to_numeric(result_df[_pc], errors='coerce')
            if _pv.isna().any() or ((_pv<0)|(_pv>1)).any():
                raise ValueError(f"{_pc} 概率越界/非有限拒绝生成信号")
            result_df[_pc]=_pv
        if ((result_df['buy_prob']+result_df['sell_prob'])>1+1e-9).any():
            raise ValueError('buy_prob+sell_prob>1非分布拒绝生成信号')  # iter178
        # 定义买入卖出阈值（可调整）
        buy_threshold = 0.6
        sell_threshold = 0.6

        # 生成信号
        result_df['signal'] = 0  # 默认为持有
        _buy = result_df['buy_prob'] > buy_threshold
        _sell = result_df['sell_prob'] > sell_threshold
        result_df.loc[_buy & ~_sell, 'signal'] = 1
        result_df.loc[_sell & ~_buy, 'signal'] = -1
        _both = _buy & _sell  # conflict: stronger probability wins
        result_df.loc[_both & (result_df['buy_prob'] >= result_df['sell_prob']), 'signal'] = 1
        result_df.loc[_both & (result_df['buy_prob'] < result_df['sell_prob']), 'signal'] = -1
    else:
        # 直接使用分类模型的预测:只接受 {-1,0,1},2倍仓位语义拒绝
        if result_df[pred_col].dtype==bool or result_df[pred_col].map(lambda v:isinstance(v,bool)).any():
            raise ValueError("predictions bool拒绝冒充买入")
        _pv=pd.to_numeric(result_df[pred_col], errors='coerce')
        if _pv.isna().any() or not _pv.isin([-1,0,1]).all():
            raise ValueError("predictions 只接受 -1/0/1,越界拒绝")
        result_df['signal'] = _pv.astype(int)

    # 应用信号平滑 - 避免频繁交易

    # 因果最小持有过滤（确认延迟），不再用未来 run 长度取消信号
    result_df['signal'] = _causal_min_hold(result_df['signal'], 2)

    # 应用市场状态过滤（如果有）
    if 'market_state' in result_df.columns:
        # 未知市场状态(NaN/越界)fail-closed置0,不放行买入
        _ms_raw = result_df['market_state']
        _ms = pd.to_numeric(_ms_raw, errors='coerce')
        # bool 不得冒充牛市(True==1):bool 行按未知状态 fail-closed
        if _ms_raw.dtype == bool:
            _ms = pd.Series([float('nan')] * len(_ms), index=_ms.index)
        else:
            _bool_mask = _ms_raw.map(lambda v: isinstance(v, bool))
            if _bool_mask.any():
                _ms = _ms.mask(_bool_mask)
        result_df.loc[~_ms.isin([-1,0,1]), 'signal'] = 0
        # 在熊市中减少买入信号
        bear_market = _ms == -1  # 数值口径,字符串'-1'不绕熊市过滤
        result_df.loc[bear_market & (result_df['signal'] == 1), 'signal'] = 0

        # 在牛市中减少卖出信号
        bull_market = _ms == 1
        result_df.loc[bull_market & (result_df['signal'] == -1), 'signal'] = 0

    result_df['signal_change'] = result_df['signal'].diff().fillna(0)
    signals = result_df['signal'].values
    changed = np.concatenate([[True], signals[1:] != signals[:-1]])
    result_df['trade_signal'] = np.where(changed, signals, 0)
    # Position IS the signal state (1 long / -1 short-or-exit / 0 flat).
    # The old ffill-of-nonzero meant position never returned to flat.
    result_df['position'] = result_df['signal'].astype(int)

    return result_df

def optimize_signal_generation(df):
    """
    优化交易信号生成，增加信号质量

    参数:
        df: 输入DataFrame

    返回:
        DataFrame: 优化后的DataFrame
    """
    if df is None or len(df) == 0:
        _r = df.copy() if df is not None else df
        if _r is not None:
            _r.attrs['degraded'] = 'empty_input'
        return _r
    _guard_time_axis(df)  # 与enhanced同门:未来/降序/组内重复拒绝
    _idvals=[]
    for _c in ('symbol','stock_code','code','ts_code'):
        if _c in df.columns:
            _u=[v for v in df[_c].dropna().unique() if str(v).strip()]
            if len(_u)==1: _idvals.append(_u[0])
    if len(_idvals)>1:
        from core.symbol_identity import identity_conflict as _ic
        if _ic(_idvals): raise ValueError(f'身份列互斥拒绝优化信号:{_idvals!r}')
    # panel 多标的逐组处理,rolling/间隔/止损不跨标的串联
    for _id_col in ('symbol', 'code', 'stock_code', 'ts_code'):
        if _id_col in df.columns and df[_id_col].nunique(dropna=False) > 1:
            _parts = []
            if df[_id_col].isna().any() or (df[_id_col].astype(str).str.strip()=='').any():
                raise ValueError('panel身份列含空身份行拒绝优化信号')
            for _, _g in df.groupby(_id_col, sort=False):
                _parts.append(optimize_signal_generation(_g))
            _out = pd.concat(_parts).reindex(df.index)
            _out.attrs.update(df.attrs)
            return _out
    # 确保DataFrame包含预测概率
    required_cols = ['buy_prob', 'sell_prob', 'hold_prob']
    if not all(col in df.columns for col in required_cols):
        logger.info("缺少概率列，无法优化信号")
        _r=df.copy(); _r.attrs['degraded']='prob_cols_missing'; return _r

    result_df = df.copy()
    for _pc in required_cols:
        if result_df[_pc].dtype==bool or result_df[_pc].map(lambda v:isinstance(v,bool)).any():
            raise ValueError(f"{_pc} bool概率拒绝")
        _pv=pd.to_numeric(result_df[_pc], errors='coerce')
        if _pv.isna().any() or ((_pv<0)|(_pv>1)).any():
            raise ValueError(f"{_pc} 概率越界/非有限拒绝优化信号")
        result_df[_pc]=_pv
    _psum = result_df[required_cols].sum(axis=1)
    if ((_psum < 0.95) | (_psum > 1.000001)).any():
        raise ValueError("buy/sell/hold 概率和须≈1,拒绝未归一概率出信号")

    _degraded = []
    # 设置动态阈值
    # 1. 基于波动率调整阈值
    if 'volatility_20d' in result_df.columns:
        _vol_raw = result_df['volatility_20d']
        if _vol_raw.dtype == bool or _vol_raw.map(lambda v: isinstance(v, bool)).any():
            raise ValueError('volatility_20d bool拒绝优化信号')
        _vol = pd.to_numeric(_vol_raw, errors='coerce')
        _vol_bad = ~np.isfinite(_vol.values) | (_vol.values < 0)
        if _vol_bad.any():
            _degraded.append('volatility_bad_rows')
        _vol_clean = _vol.where(~_vol_bad)
        vol_percentile = _vol_clean.rolling(window=60).apply(
            lambda x: pd.Series(x).rank(pct=True).iloc[-1]
        )  # warmup阈值NaN,下方信号比较恒False不产生信号
        if vol_percentile.isna().any():
            _degraded.append('volatility_warmup_unassessed')  # 预热全零不冒充已评估无信号
        base_buy_threshold = 0.55
        base_sell_threshold = 0.55
        result_df['buy_threshold'] = base_buy_threshold + vol_percentile * 0.2
        result_df['sell_threshold'] = base_sell_threshold + \
            vol_percentile * 0.2
        # 坏vol行阈值封死不出信号,不假中性
        result_df.loc[_vol_bad, ['buy_threshold', 'sell_threshold']] = np.inf
    else:
        # 固定阈值
        result_df['buy_threshold'] = 0.6
        result_df['sell_threshold'] = 0.6

    # 2. 基于市场状态调整阈值
    if 'market_state' in result_df.columns:
        _ms_raw = result_df['market_state']
        _ms = pd.to_numeric(_ms_raw, errors='coerce')
        if _ms_raw.dtype == bool or _ms_raw.map(lambda v: isinstance(v, bool)).any() or not _ms.isin([-1, 0, 1]).all():
            _degraded.append('market_state_invalid')  # 非法状态不调整且披露,不静默忽略
        # 数值口径比较,字符串'-1'/'1'不绕市场状态调整
        result_df.loc[_ms == 1, 'buy_threshold'] -= 0.05
        result_df.loc[_ms == 1, 'sell_threshold'] += 0.05
        result_df.loc[_ms == -1, 'buy_threshold'] += 0.05
        result_df.loc[_ms == -1, 'sell_threshold'] -= 0.05

    # 3. 基于信号强度生成最终信号
    result_df['optimized_signal'] = 0  # 默认为持有

    # 应用优化阈值
    result_df.loc[result_df['buy_prob'] >
                  result_df['buy_threshold'], 'optimized_signal'] = 1
    result_df.loc[result_df['sell_prob'] >
                  result_df['sell_threshold'], 'optimized_signal'] = -1

    # 4. 信号冲突处理（买入和卖出信号同时满足条件）
    conflicts = (result_df['buy_prob'] > result_df['buy_threshold']) & (
        result_df['sell_prob'] > result_df['sell_threshold'])
    if conflicts.any():
        # 选择概率更高的信号
        stronger_buy = result_df.loc[conflicts,
                                     'buy_prob'] > result_df.loc[conflicts, 'sell_prob']
        result_df.loc[conflicts & stronger_buy, 'optimized_signal'] = 1
        result_df.loc[conflicts & ~stronger_buy, 'optimized_signal'] = -1

    # 5. 应用交易最小间隔
    min_trade_interval = 5  # 最小交易间隔天数

    # 跟踪上次交易日期
    last_trade_idx = -min_trade_interval - 1

    opt_sig_col = result_df.columns.get_loc('optimized_signal')

    # Min interval constrains signal CHANGES only; zeroing a persistent
    # state manufactured periodic fake exits/re-entries downstream.
    _sig = result_df.iloc[:, opt_sig_col].values.copy()
    _chg = np.where(np.concatenate([[True], _sig[1:] != _sig[:-1]]))[0]
    last_trade_idx = -min_trade_interval - 1
    for idx in _chg:
        if _sig[idx] == 0:
            continue
        if idx - last_trade_idx < min_trade_interval:
            # 整段持有先前状态至间隔届满,只改1根是假间隔
            _prior = _sig[idx-1] if idx > 0 else 0
            _until = min(len(_sig), last_trade_idx + min_trade_interval)
            _sig[idx:_until] = _prior
            if _until < len(_sig) and _sig[_until] != 0:
                last_trade_idx = _until
        else:
            last_trade_idx = idx
    result_df.iloc[:, opt_sig_col] = _sig

    # 6. 应用止损策略
    if 'position' in result_df.columns and 'close' in result_df.columns:
        # 设置止损百分比
        stop_loss_pct = 0.05

        _close_raw = result_df['close']
        _close_bool = _close_raw.dtype == bool or _close_raw.map(lambda v: isinstance(v, bool)).any()
        _close_num = pd.to_numeric(_close_raw, errors='coerce')
        # 遍历数据
        for i in range(1, len(result_df)):
            if result_df['position'].iloc[i-1] == 1:  # 之前是多头
                _c0, _c1 = _close_num.iloc[i-1], _close_num.iloc[i]
                if _close_bool or not np.isfinite(_c0) or not np.isfinite(_c1) or _c0 <= 0 or _c1 <= 0:
                    # 坏价止损不可评估:fail-closed卖出+降级,不保留买入冒充安全
                    result_df.iloc[i, opt_sig_col] = -1
                    last_trade_idx = i
                    if 'close_bad_stop_loss' not in _degraded:
                        _degraded.append('close_bad_stop_loss')
                    continue
                price_change = (_c1 / _c0) - 1
                if price_change < -stop_loss_pct:
                    result_df.iloc[i, opt_sig_col] = -1
                    last_trade_idx = i

    # 计算最终的交易信号和持仓
    result_df['final_signal'] = result_df['optimized_signal']

    # 计算实际的交易信号（只在信号改变时发出交易指令）
    signals = result_df['final_signal'].values
    changed = np.concatenate([[True], signals[1:] != signals[:-1]])
    result_df['trade_signal'] = np.where(changed, signals, 0)
    result_df['position'] = result_df['final_signal'].astype(int)
    if _degraded:
        result_df.attrs['degraded'] = ','.join(_degraded)
        result_df.attrs['partial'] = True
    return result_df
