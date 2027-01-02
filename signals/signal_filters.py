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


_IDENTITY_COLS = ('symbol', 'stock_code', 'code', 'ts_code')
_TIME_COLS = ('date', 'datetime', 'trade_date', 'timestamp', 'time')

def _col_map(df):
    """iter224a:列名大小写不敏感归一——'Date'/'Symbol' 曾绕过
    未来/身份门。同语义多列(date+Date)冲突抛错不猜哪列为准。"""
    _out = {}
    for _c in df.columns:
        if not isinstance(_c, str):
            continue
        _k = _c.strip().lower()
        if _k in _IDENTITY_COLS + _TIME_COLS + (
                'buy_prob', 'sell_prob', 'close', 'volatility'):
            if _k in _out and _out[_k] != _c:
                raise ValueError(
                    f'同语义列冲突拒绝: {_out[_k]!r} vs {_c!r}')
            _out[_k] = _c
    return _out

def _identity_cols(df):
    _m = _col_map(df)
    return [_m[c] for c in _IDENTITY_COLS if c in _m]

def _suspicious_cols(df):
    """疑似时间/身份列名(tradeDate/stockCode/ticker 等)未识别:
    返回(时间疑似, 身份疑似)实际列名列表。"""
    _known = set(_IDENTITY_COLS + _TIME_COLS)
    _time_like, _id_like = [], []
    for _c in df.columns:
        if not isinstance(_c, str):
            continue
        _k = _c.strip().lower()
        if _k in _known:
            continue
        _flat = _k.replace('_', '').replace('-', '').replace(' ', '')
        if _flat in ('tradedate', 'datetime', 'timestamp', 'date',
                     'time', 'tradingdate', 'bardate'):
            _time_like.append(_c)
        elif _flat in ('stockcode', 'symbolcode', 'ticker',
                       'securitycode', 'instrument', 'instrumentid'):
            _id_like.append(_c)
    return _time_like, _id_like

def _canonical_row_keys(df):
    """逐行 canonical 标的键:600000 与 600000.SH 同键,错市场
    (000001.SH/SZ)不合并;裸码在多市场并存时歧义抛错 fail-closed。
    无身份列返回 None;身份列冲突行用冲突元组键(不与合法行合并)。"""
    cols = _identity_cols(df)
    if not cols:
        return None
    from core.symbol_identity import canonical_key, parse_symbol
    raw_keys = []
    for _pos in range(len(df)):
        vals = [df.iloc[_pos][c] for c in cols]
        keys = []
        for v in vals:
            if v is None or (isinstance(v, float) and np.isnan(v)) \
                    or str(v).strip() in ('', 'nan', 'None', '<NA>'):
                keys.append(None)
            else:
                keys.append(canonical_key(v))
        codes = {parse_symbol(v)[1] for v in vals
                 if v is not None and str(v).strip() not in ('', 'nan', 'None', '<NA>')}
        specific = [k for k in keys if k and '.' in k]
        if len(codes) == 1 and specific and len(set(specific)) == 1:
            raw_keys.append(specific[0])
        elif len(codes) == 1 and keys and all(keys) and len(set(keys)) == 1:
            raw_keys.append(keys[0])
        else:
            raw_keys.append('__conflict__:' + '|'.join(str(k) for k in keys))
    # 裸码合并到同代码唯一市场键;多市场并存时裸码歧义拒绝
    markets_by_code = {}
    for k in raw_keys:
        if k and '.' in k and not k.startswith('__conflict__'):
            markets_by_code.setdefault(k.split('.')[0], set()).add(k)
    out = []
    for k in raw_keys:
        if k and '.' not in k and not k.startswith('__conflict__'):
            cands = markets_by_code.get(k, set())
            if len(cands) > 1:
                raise ValueError(f'裸代码{k}对应多市场{sorted(cands)},身份歧义拒绝')
            out.append(next(iter(cands)) if cands else k)
        else:
            out.append(k)
    return out

def _identity_conflict_mask(df):
    """全身份列逐行互核(按位置 iloc,重复 DatetimeIndex 合法 panel
    不得因 df.at 重复索引异常全零)。无身份列返全 False。"""
    cols = _identity_cols(df)
    mask = np.zeros(len(df), dtype=bool)
    if len(cols) < 1:
        return pd.Series(mask, index=df.index)
    try:
        from core.symbol_identity import identity_conflict as _ic
    except Exception:
        def _ic(vals):
            vals = [str(v).strip().upper() for v in vals]
            return len(set(vals)) > 1 or any(not v for v in vals)
    _col_vals = [list(df[c]) for c in cols]
    for _pos in range(len(df)):
        vals = [_col_vals[_i][_pos] for _i in range(len(cols))]
        if any(v is None or (isinstance(v, float) and np.isnan(v))
               or str(v).strip() in ('', 'nan', 'None', '<NA>') for v in vals):
            mask[_pos] = True
        elif _ic(vals):
            mask[_pos] = True
    return pd.Series(mask, index=df.index)

def _mark_degraded(result, reason):
    """attrs degraded 追加披露(iter214),不覆盖既有降级原因。"""
    _prev = result.attrs.get('degraded')
    if _prev and reason not in str(_prev).split(';'):
        result.attrs['degraded'] = f'{_prev};{reason}'
    elif not _prev:
        result.attrs['degraded'] = reason


def _apply_identity_gate(result, out_col):
    """冲突行信号置0并披露 degraded(不串号保留信号)。按位置赋值,
    重复索引不崩不全零。"""
    _t_like, _id_like = _suspicious_cols(result)
    if _id_like and not _identity_cols(result):
        # 疑似身份列未识别:身份不可核,信号全置0披露
        result[out_col] = 0
        _mark_degraded(result, 'identity_column_unrecognized')
        result.attrs['identity_column_unrecognized'] = list(_id_like)
        return result
    try:
        mask = _identity_conflict_mask(result)
    except Exception:
        result[out_col] = 0
        result.attrs['degraded'] = 'identity_unverifiable'
        return result
    _m = np.asarray(mask, dtype=bool)
    if _m.any():
        _arr = np.asarray(result[out_col]).copy()
        _arr[_m] = 0
        result[out_col] = _arr
        _prev = result.attrs.get('degraded')
        result.attrs['degraded'] = (f'{_prev};identity_conflict_rows'
                                    if _prev else 'identity_conflict_rows')
        result.attrs['identity_conflict_rows'] = int(_m.sum())
    return result

def _guard_time_axis(df):
    """全滤波入口时间轴守卫(同 market_regime 口径):未来/乱序/重复/
    多轴冲突拒绝,未来 bar 信号不得保留。panel 按身份组内查单调/
    重复(同日多标的合法),多轴逐行互核。无时间轴保持既有契约。"""
    if df is None or len(df) == 0:
        return
    if df.columns.has_duplicates:
        raise ValueError('重复列名拒绝过滤信号')
    try:
        from signals.market_regime import _parse_time_series
    except Exception:
        def _parse_time_series(_series, _col):
            _dc = _series
            if pd.api.types.is_numeric_dtype(_dc) and not pd.api.types.is_bool_dtype(_dc):
                _txt = _dc.map(lambda _v: str(int(_v)) if pd.notna(_v)
                               and float(_v) == int(float(_v)) else str(_v))
                return pd.DatetimeIndex(pd.to_datetime(
                    _txt, format='%Y%m%d', errors='raise'))
            return pd.DatetimeIndex(pd.to_datetime(_dc, errors='raise'))
    _cmap = _col_map(df)
    _t_like, _id_like = _suspicious_cols(df)
    if _t_like and not any(_c in _cmap for _c in _TIME_COLS) \
            and not isinstance(df.index, pd.DatetimeIndex):
        # 疑似时间列未识别且无其他时间轴:未来门不可核,拒绝
        raise ValueError(f'疑似时间列未识别拒绝过滤: {_t_like}')
    _axes = []
    for _c in _TIME_COLS:
        if _c in _cmap:
            _axes.append((_c, _parse_time_series(df[_cmap[_c]], _c)))
    if isinstance(df.index, pd.DatetimeIndex):
        if df.index.isna().any():
            raise ValueError('时间索引含NaT拒绝')
        _axes.append(('index', df.index))
    if not _axes:
        return
    _id_cols = _identity_cols(df)
    for _name, _vals in _axes:
        if _vals.isna().any():
            raise ValueError(f'{_name} 含NaT拒绝')
        from core.future_gate import axis_has_future as _ahf_sf
        if _ahf_sf(_vals):
            raise ValueError(f'{_name} 未来日期拒绝,未来bar信号不保留')
        if _id_cols:
            _tmp = pd.DataFrame({'_k': _canonical_row_keys(df)})
            _tmp['_t'] = _vals
            for _, _g in _tmp.groupby('_k', sort=False)['_t']:
                _gv = pd.DatetimeIndex(_g)
                if _gv.duplicated().any() or not _gv.is_monotonic_increasing:
                    raise ValueError(f'{_name} 组内重复/乱序拒绝')
        elif _vals.duplicated().any() or not _vals.is_monotonic_increasing:
            raise ValueError(f'{_name} 日期重复/乱序拒绝')
    for _i in range(len(_axes)):
        for _j in range(_i + 1, len(_axes)):
            _a, _b = _axes[_i][1], _axes[_j][1]
            if (_a.tz is None) != (_b.tz is None):
                raise ValueError(
                    f'时间轴冲突拒绝: {_axes[_i][0]} 与 {_axes[_j][0]} 时区不一致')
            _an = _a.tz_convert('UTC').tz_localize(None) if _a.tz is not None else _a
            _bn = _b.tz_convert('UTC').tz_localize(None) if _b.tz is not None else _b
            if (_an.normalize() != _bn.normalize()).any():
                raise ValueError(
                    f'时间轴冲突拒绝: {_axes[_i][0]} 与 {_axes[_j][0]} 不一致')
            _a_day = bool((_an == _an.normalize()).all())
            _b_day = bool((_bn == _bn.normalize()).all())
            if not _a_day and not _b_day and bool(
                    (np.abs((_an - _bn).total_seconds()) > 1).any()):
                raise ValueError(
                    f'时间轴冲突拒绝: {_axes[_i][0]} 与 {_axes[_j][0]} 不一致')


def filter_signals_by_strength(df, signal_col='signal', threshold=0.6, strength_cols=None):
    """
    根据信号强度过滤交易信号

    参数:
        df: 输入DataFrame
        signal_col: 原始信号列名
        threshold: 强度阈值
        strength_cols: 信号强度列名, 如果为None, 默认使用'buy_prob'和'sell_prob'

    返回:
        DataFrame: 过滤后的DataFrame
    """
    if isinstance(threshold,bool) or not isinstance(threshold,(int,float)) or not np.isfinite(threshold) or not (0<=threshold<=1):
        raise ValueError("threshold 须有限且∈[0,1]")
    _guard_time_axis(df)
    if signal_col not in df.columns:
        result=df.copy(); result['filtered_signal']=0
        result.attrs['degraded']='signal_col_missing'; return result
    if strength_cols is not None and len(strength_cols)==0:
        result=df.copy(); result['filtered_signal']=0; result.attrs['degraded']='strength_cols_empty'; return result
    if df[signal_col].dtype == bool or df[signal_col].map(lambda v: isinstance(v,bool)).any():
        raise ValueError("signal列bool非法,拒绝冒充买卖信号")
    result = df.copy()
    _sig=pd.to_numeric(result[signal_col],errors='coerce')
    # 非法信号[2,NaN,-2]置0须计数披露(iter223),不静默
    # 冒充无信号;与 prob_bad_rows 同口径 degraded+计数
    _sig_bad = ~_sig.isin([-1, 0, 1])
    if _sig_bad.any():
        _mark_degraded(result, 'signal_bad_rows')
        result.attrs['signal_bad_rows'] = int(_sig_bad.sum())
        result.attrs['partial'] = True
    result['filtered_signal'] = _sig.where(_sig.isin([-1,0,1]), 0).astype(int)
    _prob_num = {}
    _cmap = _col_map(result)
    # iter214:概率坏值只杀对应方向——buy_prob=NaN 不得误杀强卖出
    # (反之亦然),坏行标 degraded 披露而非静默全杀。
    # iter224a:列名大小写不敏感;buy+sell 概率和>1+eps 标
    # prob_bad_rows 并杀该行信号(0.99+0.99 曾放行)。
    _bad_union = pd.Series(False, index=result.index)
    for _pc, _dir in (('buy_prob', 1), ('sell_prob', -1)):
        if _pc in _cmap:
            _actual = _cmap[_pc]
            _pv=pd.to_numeric(result[_actual],errors='coerce')
            _prob_num[_pc] = _pv
            _bad = ((_pv.isna())|(_pv<0)|(_pv>1)
                    | result[_actual].map(lambda v: isinstance(v, bool)))
            _bad_union = _bad_union | _bad
            if _bad.any():
                result.loc[_bad & (_sig == _dir), 'filtered_signal'] = 0
    if 'buy_prob' in _prob_num and 'sell_prob' in _prob_num:
        _sum_bad = ((_prob_num['buy_prob'] + _prob_num['sell_prob'])
                    > 1.0 + 1e-9)
        if _sum_bad.any():
            result.loc[_sum_bad, 'filtered_signal'] = 0
            _bad_union = _bad_union | _sum_bad
    if _bad_union.any():
        _mark_degraded(result, 'prob_bad_rows')
        result.attrs['prob_bad_rows'] = int(_bad_union.sum())
        result.attrs['partial'] = True

    # 如果未指定强度列，使用默认的概率列
    if strength_cols is None:
        if all(col in _prob_num for col in ['buy_prob', 'sell_prob']):
            # 基于概率强度过滤信号

            # 买入信号必须有足够强的买入概率
            buy_condition = (_sig == 1) & (
                ~(_prob_num['buy_prob'] >= threshold))
            result.loc[buy_condition, 'filtered_signal'] = 0  # 低于阈值，取消买入信号

            # 卖出信号必须有足够强的卖出概率
            sell_condition = (_sig == -1) & (~(_prob_num['sell_prob'] >= threshold))
            result.loc[sell_condition, 'filtered_signal'] = 0  # 低于阈值，取消卖出信号
        else:
            logger.warning("未找到概率列,信号fail-closed置0")
            result['filtered_signal']=0; _mark_degraded(result, 'strength_cols_missing')
    else:
        # 使用指定的强度列
        if not all(col in result.columns for col in strength_cols):
            result['filtered_signal']=0; _mark_degraded(result, 'strength_cols_missing')
        else:
            # 根据指定的强度列过滤信号:强度须有限[0,1]非bool,坏行置0(Inf/True不冒充强信号)
            for col in strength_cols:
                _sv = pd.to_numeric(result[col], errors='coerce')
                _bad = (_sv.isna() | (_sv < 0) | (_sv > 1)
                        | result[col].map(lambda v: isinstance(v, bool)))
                if _bad.any():
                    result.loc[_bad, 'filtered_signal'] = 0
                    _mark_degraded(result, 'strength_bad_rows')
                    _prev_cnt = result.attrs.get('strength_bad_rows', 0)
                    result.attrs['strength_bad_rows'] = (
                        _prev_cnt if isinstance(_prev_cnt, int)
                        and not isinstance(_prev_cnt, bool) else 0) \
                        + int(_bad.sum())
                    result.attrs['partial'] = True
                condition = (_sig != 0) & (~(_sv >= threshold))
                result.loc[condition, 'filtered_signal'] = 0  # 低于阈值，取消信号

    _apply_identity_gate(result, 'filtered_signal')
    # 计算过滤掉的信号数量
    filtered_out = int((_sig != 0).sum()) - int((result['filtered_signal'] != 0).sum())
    print(f"按强度过滤后，移除了 {filtered_out} 个弱信号")

    return result

def filter_signals_by_market_regime(df, signal_col='signal', regime_col='market_regime'):
    """
    根据市场状态过滤交易信号

    参数:
        df: 输入DataFrame
        signal_col: 原始信号列名
        regime_col: 市场状态列名

    返回:
        DataFrame: 过滤后的DataFrame
    """
    _guard_time_axis(df)
    result = df.copy()

    if signal_col not in result.columns:
        result['filtered_by_regime']=0; result.attrs['degraded']='signal_col_missing'; return result
    # 检查是否存在市场状态列
    if regime_col not in result.columns:
        result['filtered_by_regime']=0; result.attrs['degraded']='regime_col_missing'; return result

    result['filtered_by_regime'] = result[signal_col]
    if result[regime_col].dtype == bool or result[signal_col].dtype == bool or result[regime_col].map(lambda v: isinstance(v,bool)).any() or result[signal_col].map(lambda v: isinstance(v,bool)).any():
        result['filtered_by_regime']=0; result.attrs['degraded']='bool_regime_or_signal_rejected'; return result
    # 字符串regime/signal拒绝:数值化放行但原列比较恒False会使过滤失效
    if result[regime_col].dtype == object or result[signal_col].dtype == object:
        result['filtered_by_regime']=0; result.attrs['degraded']='string_regime_or_signal_rejected'; return result
    _reg=pd.to_numeric(result[regime_col],errors='coerce')
    _sig=pd.to_numeric(result[signal_col],errors='coerce')
    # 非法信号/市场状态(market_state=99)置0须计数披露
    # (iter223),不静默冒充正常过滤
    _sig_bad = ~_sig.isin([-1, 0, 1])
    _reg_bad = ~_reg.isin([-1, 0, 1])
    if _sig_bad.any():
        _mark_degraded(result, 'signal_bad_rows')
        result.attrs['signal_bad_rows'] = int(_sig_bad.sum())
        result.attrs['partial'] = True
    if _reg_bad.any():
        _mark_degraded(result, 'market_state_bad_rows')
        result.attrs['market_state_bad_rows'] = int(_reg_bad.sum())
        result.attrs['partial'] = True
    result.loc[_reg_bad|_sig_bad,'filtered_by_regime']=0

    # 在熊市中过滤买入信号(用数值化序列比较)
    bear_market = _reg == -1
    result.loc[bear_market & (_sig == 1),
               'filtered_by_regime'] = 0

    # 在牛市中过滤卖出信号
    bull_market = _reg == 1
    result.loc[bull_market & (_sig == -1),
               'filtered_by_regime'] = 0

    _apply_identity_gate(result, 'filtered_by_regime')
    # 计算过滤掉的信号数量
    filtered_out = sum(result[signal_col] != 0) - \
        sum(result['filtered_by_regime'] != 0)
    print(f"按市场状态过滤后，移除了 {filtered_out} 个不符合市场状态的信号")

    return result

def filter_signals_by_volatility(df, signal_col='signal', volatility_col='volatility_regime', threshold=1.5):
    """
    根据波动率过滤交易信号

    参数:
        df: 输入DataFrame
        signal_col: 原始信号列名
        volatility_col: 波动率列名
        threshold: 波动率阈值

    返回:
        DataFrame: 过滤后的DataFrame
    """
    if isinstance(threshold,bool) or not isinstance(threshold,(int,float)) or not np.isfinite(threshold) or threshold<0:
        raise ValueError("threshold 须有限非负")
    _guard_time_axis(df)
    result = df.copy()

    # 检查波动率列
    if volatility_col not in result.columns:
        # 如果没有波动率列，尝试计算
        _cmap_v = _col_map(result)
        if 'close' in _cmap_v:
            if _cmap_v['close'] != 'close':
                result['close'] = result[_cmap_v['close']]
            # close 有限正数非bool守卫(同market_regime口径):负价/垃圾价
            # pct_change算出的波动是假波动,不得据此放行信号
            if result['close'].dtype == bool or result['close'].map(
                    lambda v: isinstance(v, (bool, np.bool_))).any():
                raise ValueError('close bool拒绝计算波动率')
            _close_num = pd.to_numeric(result['close'], errors='coerce')
            if _close_num.isna().any() or not np.isfinite(_close_num).all() \
                    or (_close_num <= 0).any():
                raise ValueError('close须全行有限正数,坏价拒绝计算波动率')
            result['close'] = _close_num
            _sym_cols = _identity_cols(result)
            _canon_keys = _canonical_row_keys(result) if _sym_cols else None
            if _canon_keys and len(set(_canon_keys)) > 1:
                # panel逐标的算波动(canonical分组,600000/.SH不拆组)
                result['volatility'] = result.groupby(
                    pd.Series(_canon_keys, index=result.index), sort=False)['close'].transform(
                    lambda x: x.pct_change().rolling(window=20).std() * np.sqrt(252))
            else:
                result['volatility'] = result['close'].pct_change().rolling(
                    window=20).std() * np.sqrt(252)
            volatility_col = 'volatility'
        else:
            result['filtered_by_volatility']=0; result.attrs['degraded']='volatility_missing'; return result

    if signal_col not in result.columns:
        result['filtered_by_volatility']=0; result.attrs['degraded']='signal_col_missing'; return result
    # object bool信号拒绝,不原样保留
    if result[signal_col].dtype == bool or result[signal_col].map(lambda v: isinstance(v,bool)).any():
        raise ValueError('bool信号拒绝波动率过滤')
    _signum = pd.to_numeric(result[signal_col], errors='coerce')
    if _signum.isna().any() or (~_signum.isin([-1,0,1])).any():
        raise ValueError('信号值须∈{-1,0,1}')
    result[signal_col] = _signum
    # 创建过滤后的信号列
    result['filtered_by_volatility'] = result[signal_col]

    # 在高波动率环境下，减少交易频率或提高交易门槛
    _vol=pd.to_numeric(result[volatility_col],errors='coerce')
    _vol_bad=_vol.isna()|(_vol<0)|~np.isfinite(_vol.values)|result[volatility_col].map(lambda v:isinstance(v,bool))
    if _vol_bad.any():
        _mark_degraded(result, 'volatility_bad_rows')
        result.attrs['volatility_bad_rows'] = int(_vol_bad.sum())
        result.attrs['partial'] = True
    result.loc[_vol_bad,'filtered_by_volatility']=0
    high_volatility = _vol > threshold

    # 在高波动率期间，可以选择性地取消信号或保留更强的信号
    _cmap_p = _col_map(result)
    if 'buy_prob' in _cmap_p and 'sell_prob' in _cmap_p:
        # 高波动率时，使用更高的阈值
        high_vol_threshold = 0.7  # 更高的阈值

        # 买入信号必须更强才能在高波动率时保留
        _bp=pd.to_numeric(result[_cmap_p['buy_prob']],errors='coerce'); _sp=pd.to_numeric(result[_cmap_p['sell_prob']],errors='coerce')
        # iter214:概率坏值只杀对应方向+标degraded——对侧NaN不得
        # 误杀强信号(强度过滤同口径)。
        # iter224a:概率和>1+eps 同标 prob_bad_rows 杀行。
        _buy_bad=(_bp.isna())|(_bp<0)|(_bp>1)|result[_cmap_p['buy_prob']].map(lambda v:isinstance(v,(bool,np.bool_)))
        _sell_bad=(_sp.isna())|(_sp<0)|(_sp>1)|result[_cmap_p['sell_prob']].map(lambda v:isinstance(v,(bool,np.bool_)))
        _sum_bad=(_bp + _sp) > 1.0 + 1e-9
        if _buy_bad.any() or _sell_bad.any() or _sum_bad.any():
            _mark_degraded(result, 'prob_bad_rows')
            result.attrs['prob_bad_rows'] = int(
                (_buy_bad | _sell_bad | _sum_bad).sum())
            result.attrs['partial'] = True
        result.loc[_buy_bad & (result[signal_col] == 1),'filtered_by_volatility']=0
        result.loc[_sell_bad & (result[signal_col] == -1),'filtered_by_volatility']=0
        result.loc[_sum_bad,'filtered_by_volatility']=0
        buy_condition = high_volatility & (result[signal_col] == 1) & (
            ~(_bp >= high_vol_threshold))
        result.loc[buy_condition, 'filtered_by_volatility'] = 0

        # 卖出信号必须更强才能在高波动率时保留
        sell_condition = high_volatility & (
            result[signal_col] == -1) & (~(_sp >= high_vol_threshold))
        result.loc[sell_condition, 'filtered_by_volatility'] = 0
    else:
        # 如果没有概率列，直接过滤高波动率期间的信号
        result.loc[high_volatility & (
            result[signal_col] != 0), 'filtered_by_volatility'] = 0

    _apply_identity_gate(result, 'filtered_by_volatility')
    # 计算过滤掉的信号数量
    filtered_out = sum(result[signal_col] != 0) - \
        sum(result['filtered_by_volatility'] != 0)
    print(f"按波动率过滤后，移除了 {filtered_out} 个高波动率期间的信号")

    return result

def combine_signal_filters(df, original_signal_col='signal', filter_cols=None):
    """
    组合多个信号过滤器

    参数:
        df: 输入DataFrame
        original_signal_col: 原始信号列名
        filter_cols: 过滤信号列名列表，如果为None，则自动检测

    返回:
        DataFrame: 包含最终合并信号的DataFrame
    """
    _guard_time_axis(df)
    result = df.copy()
    if original_signal_col not in result.columns:
        result['combined_signal']=0; result.attrs['degraded']='signal_col_missing'; return result
    if filter_cols is not None and not isinstance(filter_cols, (list, tuple)):
        result['combined_signal']=0; result.attrs['degraded']='filter_cols_type_invalid'; return result
    if filter_cols is not None and len(filter_cols)==0:
        result['combined_signal']=0; result.attrs['degraded']='filter_cols_empty'; return result

    # 如果未指定过滤列，查找所有以'filtered_'开头的列
    if filter_cols is None:
        filter_cols = [
            col for col in result.columns if col.startswith('filtered_')]

        if not filter_cols:
            result['combined_signal']=0; result.attrs['degraded']='filter_cols_missing'; return result

    # 检查每个过滤列是否存在
    missing_cols = [col for col in filter_cols if col not in result.columns]
    if missing_cols:
        print(f"警告: 以下过滤列不存在: {missing_cols}")
        result.attrs['degraded']='filter_cols_partial_missing'; result.attrs['partial']=True
        filter_cols = [col for col in filter_cols if col in result.columns]

        if not filter_cols:
            result['combined_signal']=0; result.attrs['degraded']='filter_cols_missing'; return result

    # 信号值域 {-1,0,1}:bool/越界/非有限拒绝,不保留非法信号
    for _col in [original_signal_col] + list(filter_cols):
        _vals = result[_col]
        if _vals.dtype == bool or _vals.map(lambda v: isinstance(v, bool)).any():
            raise ValueError(f"{_col} bool信号拒绝")
        _num = pd.to_numeric(_vals, errors='coerce')
        if _num.isna().any() or (~_num.isin([-1, 0, 1])).any():
            raise ValueError(f"{_col} 信号值须∈{{-1,0,1}}")
        result[_col] = _num
    # 创建一个新列来存储合并后的信号
    result['combined_signal'] = result[original_signal_col]

    # 如果任何一个过滤器过滤掉了信号，最终信号也被过滤掉 - 向量化版本
    combined = result[original_signal_col].values.astype(np.float64)

    for filter_col in filter_cols:
        filter_vals = result[filter_col].values.astype(np.float64)
        combined[(filter_vals == 0) | ~np.isfinite(filter_vals) | (filter_vals != combined)] = 0

    result['combined_signal'] = combined
    _apply_identity_gate(result, 'combined_signal')

    # 计算过滤掉的信号数量
    filtered_out = sum(result[original_signal_col] !=
                       0) - sum(result['combined_signal'] != 0)
    total_signals = sum(result[original_signal_col] != 0)

    if total_signals > 0:
        filter_rate = filtered_out / total_signals * 100
        print(
            f"合并所有过滤器后，保留了 {total_signals - filtered_out} 个信号，过滤掉了 {filtered_out} 个信号 ({filter_rate:.1f}%)")

    return result

def apply_confirmed_reversal_filter(df, signal_col='signal', trend_reversal_col='trend_reversal'):
    """
    应用趋势反转确认过滤器（只在趋势反转点附近保留相应的交易信号）

    参数:
        df: DataFrame，包含交易信号和趋势反转信号
        signal_col: str，信号列名
        trend_reversal_col: str，趋势反转列名

    返回:
        DataFrame: 包含过滤后信号的DataFrame
    """
    _guard_time_axis(df)
    if trend_reversal_col not in df.columns:
        raise ValueError(f"DataFrame中缺少趋势反转列: {trend_reversal_col}")
    if signal_col not in df.columns:
        raise ValueError(f"DataFrame中缺少信号列: {signal_col}")

    # 复制DataFrame避免修改原始数据
    result_df = df.copy()
    if result_df[trend_reversal_col].dtype == bool or result_df[signal_col].dtype == bool \
            or result_df[trend_reversal_col].map(lambda v: isinstance(v,bool)).any() \
            or result_df[signal_col].map(lambda v: isinstance(v,bool)).any():
        result_df['reversal_filtered_signal'] = 0
        result_df.attrs['degraded'] = 'bool_reversal_or_signal_rejected'
        return result_df

    # 反转/信号列数值域 {-1,0,1}:字符串等非数值域不得全零假无信号,
    # 标 degraded 披露(数值字符串按数值口径转换)
    _rev_num = pd.to_numeric(result_df[trend_reversal_col], errors='coerce')
    _sig_num = pd.to_numeric(result_df[signal_col], errors='coerce')
    if _rev_num.isna().any() or (~_rev_num.isin([-1, 0, 1])).any() \
            or _sig_num.isna().any() or (~_sig_num.isin([-1, 0, 1])).any():
        result_df['reversal_filtered_signal'] = 0
        result_df.attrs['degraded'] = 'reversal_or_signal_non_numeric_domain'
        return result_df
    result_df[trend_reversal_col] = _rev_num
    result_df[signal_col] = _sig_num

    # 创建趋势反转过滤后的信号列
    result_df['reversal_filtered_signal'] = 0

    # 确定反转点附近的窗口大小
    window_size = 3  # 反转点前后几个交易日

    # 找出所有反转点
    bull_reversal_points = np.where((result_df[trend_reversal_col] == 1).values)[0]
    bear_reversal_points = np.where((result_df[trend_reversal_col] == -1).values)[0]

    # 窗口按每标的 bar 数计:panel 交错时按行数窗口会丢合法信号;
    # canonical 分组(600000/.SH 同组),组内序号窗口映射回全局位置
    _canon_keys = _canonical_row_keys(result_df)
    if _canon_keys is None:
        _canon_keys = ['__single__'] * len(result_df)
    _group_positions = {}
    for _pos, _k in enumerate(_canon_keys):
        _group_positions.setdefault(_k, []).append(_pos)
    _ordinal = {}
    for _positions in _group_positions.values():
        for _ord, _pos in enumerate(_positions):
            _ordinal[_pos] = _ord
    _sig_vals = result_df[signal_col].values
    _out_col = result_df.columns.get_loc('reversal_filtered_signal')
    for _points, _want in ((bull_reversal_points, 1), (bear_reversal_points, -1)):
        for point_idx in _points:
            _positions = _group_positions[_canon_keys[point_idx]]
            _ord = _ordinal[point_idx]
            _window = _positions[_ord:_ord + window_size + 1]
            for _pos in _window:
                if _sig_vals[_pos] == _want:
                    result_df.iloc[_pos, _out_col] = _want

    _apply_identity_gate(result_df, 'reversal_filtered_signal')
    return result_df
