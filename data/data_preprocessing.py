import numpy as np
import pandas as pd
from collections import Counter
import warnings
from typing import Any, Union

# Heavy/optional deps are lazy: this module must import headless
# (sklearn/scipy/loguru may be absent) for the data chain to be testable.
try:
    from loguru import logger
except ImportError:
    import logging
    logger = logging.getLogger(__name__)

def _is_repeat_string(value: Any) -> bool:
    """检测是否为重复字符串模式"""
    try:
        if not isinstance(value, str):
            return False
            
        # 如果字符串长度小于等于10，不是重复模式
        if len(value) <= 10:
            return False
        
        # 检查是否为基础字符串的重复模式
        for i in range(1, min(len(value), 20)):
            unit = value[:i]
            if len(value) % len(unit) == 0:
                repeated = unit * (len(value) // len(unit))
                if value == repeated:
                    logger.debug(f"检测到重复字符串模式: 单元='{unit}', 长度={i}, 重复次数={len(value) // i}")
                    return True
        
        return False
        
    except Exception as e:
        logger.debug(f"重复字符串检测失败: {e}")
        return False

def _clean_repeat_strings_series(series: pd.Series, context: str = "") -> pd.Series:
    """清理Series中的重复字符串"""
    try:
        cleaned_series = series.copy()
        
        # 检查重复字符串
        repeat_mask = series.astype(str).apply(_is_repeat_string)
        if repeat_mask.any():
            repeat_count = repeat_mask.sum()
            cleaned_series.loc[repeat_mask] = np.nan
            
            # 记录检测到的重复字符串
            repeat_strings = series.loc[repeat_mask].unique()
            logger.warning(f"{context}检测到{repeat_count}个重复字符串: {[s[:20]+'...' if len(str(s))>20 else s for s in repeat_strings[:3]]}")
            
            logger.info(f"{context}Series清理完成: 共清理{repeat_count}个重复字符串")
        else:
            logger.debug(f"{context}Series无需清理: 未检测到重复字符串")
            
        return cleaned_series
        
    except Exception as e:
        logger.error(f"{context}Series字符串清理失败: {e}")
        return series

def _sym_col_of(df):
    # 只要有身份列就按面板处理:单标的/含未知身份行不得当同一序列跨填
    return next((c for c in ('symbol','code','stock_code','ts_code','ticker')
                 if c in df.columns), None)

def _identity_unknown_mask(df, sc):
    """空/空白/NaN身份=未知;多身份列逐行互核,冲突行按未知不填充。"""
    import numpy as _np
    _unknown = df[sc].isna() | (df[sc].astype(str).str.strip() == '') \
        | (df[sc].astype(str).str.strip().str.lower().isin(('nan', 'none', 'null')))
    _id_cols = [c for c in ('symbol','code','stock_code','ts_code','ticker') if c in df.columns]
    if len(_id_cols) > 1:
        from core.symbol_identity import symbols_match
        _conflict = []
        for _i in range(len(df)):
            _vals = [str(df[c].iloc[_i]).strip() for c in _id_cols
                     if not pd.isna(df[c].iloc[_i]) and str(df[c].iloc[_i]).strip()]
            _bad = any(not symbols_match(_vals[0], v) for v in _vals[1:]) if len(_vals) > 1 else False
            _conflict.append(_bad)
        _unknown = _unknown | pd.Series(_conflict, index=df.index)
    return _unknown

def _sort_panel(df):
    _dc=next((c for c in ('date','datetime','trade_date','timestamp') if c in df.columns),None)
    if not _dc:
        if isinstance(df.index,pd.DatetimeIndex):
            if df.index.isna().any(): raise ValueError('DatetimeIndex含NaT,拒绝填充/滤波')
            _sc=_sym_col_of(df)
            _tmp=df.assign(_sd=df.index)
            _keys=([_sc] if _sc else [])+['_sd']
            if _tmp.duplicated(subset=_keys).any(): raise ValueError('symbol-index重复,拒绝填充/滤波')
            return _tmp.sort_values(_keys,kind='mergesort').drop(columns=['_sd'])
        return df
    _d=pd.to_datetime(df[_dc],errors='coerce')
    if _d.isna().any(): raise ValueError('日期列含无效日期,拒绝填充/滤波')
    _sc=_sym_col_of(df)
    _keys=([_sc] if _sc else [])+['_sd']
    _out=df.assign(_sd=_d)
    if _out.duplicated(subset=_keys).any(): raise ValueError('symbol-date重复,拒绝填充/滤波')
    return _out.sort_values(_keys,kind='mergesort').drop(columns=['_sd'])

def _validate_label_params(period, threshold):
    if isinstance(period,bool) or not isinstance(period,int) or not 1<=period<=250:
        raise ValueError('标签周期须1..250正整数,拒绝同bar/过去标签')
    if isinstance(threshold,bool) or not isinstance(threshold,(int,float)) or threshold!=threshold or threshold in (float('inf'),float('-inf')) or threshold<0:
        raise ValueError('threshold须有限非负')

def optimize_data_quality(df):
    """
    优化数据质量，处理缺失值和异常值

    参数:
        df: 输入DataFrame

    返回:
        DataFrame: 处理后的DataFrame
    """
    # 复制DataFrame以避免修改原始数据
    df_clean = _sort_panel(df.copy())

    # Causal fill only: forward-fill. Full-sample mean fill leaks the
    # future into every bar; 0-fill fabricates prices. Leading NaNs stay
    # NaN so downstream warmup handling sees them.
    # 价格列不填:停牌NaN close变陈旧价会冒充真实价格进回测。
    _price_cols = [c for c in ('open', 'high', 'low', 'close', 'volume')
                   if c in df_clean.columns]
    _never_fill = set(_price_cols) | {'target','future_return','label','y','next_return','signal','date','datetime','trade_date','timestamp','symbol','code','stock_code','ts_code','ticker','is_latest'} | {c for c in df_clean.columns if isinstance(c,str) and c.startswith('future_')}
    _fill_cols = [c for c in df_clean.columns if c not in _never_fill]
    _nan_before = int(df_clean[_fill_cols].isna().sum().sum()) if _fill_cols else 0
    _sc = _sym_col_of(df_clean)
    _unknown = _identity_unknown_mask(df_clean, _sc) if _sc else None
    _orig_fill = df_clean[_fill_cols].copy() if _fill_cols else None
    if _fill_cols:
        if _sc:
            _key = df_clean[_sc].where(~_unknown)
            df_clean[_fill_cols] = df_clean.groupby(_key,sort=False,dropna=True)[_fill_cols].ffill(limit=20)
        else:
            df_clean[_fill_cols] = df_clean[_fill_cols].ffill(limit=20)
    if _unknown is not None and _unknown.any() and _fill_cols:
        df_clean.loc[_unknown, _fill_cols] = _orig_fill.loc[_unknown]  # 未知身份不填充也不销毁
    _filled = _nan_before - (int(df_clean[_fill_cols].isna().sum().sum()) if _fill_cols else 0)
    df_clean.attrs = dict(getattr(df_clean, 'attrs', {}) or {})
    df_clean.attrs['filled_cells'] = _filled
    if _filled:
        df_clean.attrs['degraded'] = True

    # 处理异常值:因果滚动钳位(全样本均值±3σ含未来泄漏),计数披露
    _clipped = 0
    _never_clamp = {'open','high','low','close','volume','target','future_return',
                    'label','y','next_return','signal','is_latest','code','stock_code','ts_code','ticker','symbol','timestamp','date','datetime','trade_date','time'}
    for col in df_clean.select_dtypes(include=[np.number]).columns:
        if col not in _never_clamp:
            _before = df_clean[col].copy()
            if _sc:
                _key = df_clean[_sc].where(~_unknown)
                df_clean[col] = df_clean.groupby(_key,sort=False,dropna=True)[col].transform(detect_and_handle_outliers)
            else:
                df_clean[col] = detect_and_handle_outliers(df_clean[col])
            if _unknown is not None and _unknown.any():
                df_clean.loc[_unknown, col] = _before.loc[_unknown]
            _clipped += int(((_before != df_clean[col]) & _before.notna() & df_clean[col].notna()).sum())
    df_clean.attrs['clipped_cells'] = _clipped
    if _clipped:
        df_clean.attrs['degraded'] = True

    return df_clean

def detect_and_handle_outliers(series, n_sigmas=3.0):
    """
    检测并处理异常值

    参数:
        series: 数据Series
        n_sigmas: 标准差倍数阈值

    返回:
        Series: 处理后的Series
    """
    if isinstance(n_sigmas,bool) or not isinstance(n_sigmas,(int,float)) or not np.isfinite(n_sigmas) or n_sigmas<=0:
        raise ValueError('n_sigmas须有限正数')
    # 非有限先置NaN:inf污染expanding统计使前段永不钳制
    series = series.replace([np.inf, -np.inf], np.nan)
    # 因果滚动统计:只用历史窗口,不让未来决定历史钳位值
    _win = min(60, len(series)) or 1
    _mean = series.expanding(min_periods=2).mean().shift(1)
    _std = series.expanding(min_periods=2).std().shift(1)
    lower_bound = _mean - n_sigmas * _std
    upper_bound = _mean + n_sigmas * _std
    series_clean = series.copy()
    series = series.astype(float)
    _lo = lower_bound.notna() & (series < lower_bound)
    _hi = upper_bound.notna() & (series > upper_bound)
    _flat = (_std==0) & _mean.notna() & (series!=_mean)  # 常数历史尖峰钳回均值
    _lo = _lo | (_flat & (series<_mean)); _hi = _hi | (_flat & (series>_mean))
    series_clean.loc[_lo] = lower_bound[_lo]
    series_clean.loc[_hi] = upper_bound[_hi]
    return series_clean

def reduce_noise_with_filtering(df, columns=None, window=5, method='ewm'):
    """
    使用滑动窗口或指数加权移动平均减少噪声

    参数:
        df: 输入DataFrame
        columns: 要处理的列名列表，None表示处理所有数值列
        window: 滑动窗口大小
        method: 滤波方法 ('sma', 'ewm', 'kalman', 'savgol')

    返回:
        DataFrame: 处理后的DataFrame
    """
    # 复制DataFrame以避免修改原始数据
    df_filtered = df.copy()

    # 如果未指定列，则选择所有数值列但排除OHLCV数据
    if columns is None:
        columns = [col for col in df.select_dtypes(include=[np.number]).columns
                   if col not in ['open','high','low','close','volume','target',
                                  'future_return','label','y','next_return','signal',
                                  'is_latest','symbol','code','stock_code','ts_code','ticker','date','datetime','trade_date','timestamp','time']]

    if method not in ('sma', 'ewm', 'kalman', 'savgol'):
        raise ValueError(f"未知滤波方法拒绝静默无操作: {method!r}")
    if isinstance(window, bool) or not isinstance(window, int) or window <= 0:
        raise ValueError(f"window须正整数: {window!r}")
    columns = [c for c in columns if c not in ('target','future_return','label','y',
               'next_return','signal','is_latest','symbol','code','stock_code','ts_code','ticker','open','high','low','close','volume','date','datetime','trade_date','timestamp','time')
               and not _is_future_col(c)]
    # 面板按标的分组滤波,禁止跨股串号;有日期列先排序
    df_filtered = _sort_panel(df_filtered)
    df = df_filtered
    _sc = _sym_col_of(df_filtered)
    _unknown = _identity_unknown_mask(df_filtered, _sc) if _sc else None
    _orig_cols = df_filtered[columns].copy() if columns else None
    for col in columns:
        _src = df.groupby(_sc, sort=False, dropna=True)[col] if _sc else df[col]
        if method == 'sma':
            df_filtered[col] = _src.rolling(window=window, center=False).mean() if not _sc else _src.transform(lambda x: x.rolling(window=window, center=False).mean())
        elif method == 'ewm':
            df_filtered[col] = _src.ewm(span=window, adjust=False).mean() if not _sc else _src.transform(lambda x: x.ewm(span=window, adjust=False).mean())
        elif method == 'kalman':
            # window真生效:映射过程噪声q=1/window(窗口越大越平滑),不再静默忽略
            _q = 1.0 / window
            df_filtered[col] = _src.transform(lambda x: simple_kalman_filter(x, q=_q)) if _sc else simple_kalman_filter(df[col], q=_q)
        elif method == 'savgol':
            raise ValueError('savgol居中窗口含未来bar,回测特征禁用;改用ewm/sma因果滤波')

    if _unknown is not None and _unknown.any() and columns:
        df_filtered.loc[_unknown, columns] = _orig_cols.loc[_unknown]
    # 对滤波后产生的缺失值进行处理
    _price=[c for c in ('open','high','low','close','volume') if c in df_filtered.columns]
    _fill=[c for c in df_filtered.columns if c not in set(_price)|{'target','future_return','label','y','next_return','signal','date','datetime','trade_date','timestamp','symbol','code','stock_code','ts_code','ticker','is_latest'} and not _is_future_col(c)]
    _n = int(df_filtered[_fill].isna().sum().sum()) if _fill else 0
    if _fill:
        _scf=_sym_col_of(df_filtered)
        _orig_fill=df_filtered[_fill].copy()
        df_filtered[_fill]=df_filtered.groupby(_scf,sort=False,dropna=True)[_fill].ffill(limit=20) if _scf else df_filtered[_fill].ffill(limit=20)
        if _scf:
            _u=_identity_unknown_mask(df_filtered,_scf)
            if _u.any(): df_filtered.loc[_u,_fill]=_orig_fill.loc[_u]
    df_filtered.attrs = dict(getattr(df_filtered, 'attrs', {}) or {})
    _n = _n - (int(df_filtered[_fill].isna().sum().sum()) if _fill else 0)
    df_filtered.attrs['filled_cells'] = _n
    if _n:
        df_filtered.attrs['degraded'] = True

    return df_filtered

def simple_kalman_filter(series, q=0.01, r=0.1):
    """
    简单的卡尔曼滤波实现

    参数:
        series: 输入数据Series
        q: 过程噪声协方差
        r: 测量噪声协方差

    返回:
        Series: 滤波后的Series
    """
    if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not np.isfinite(v) or v<0 for v in (q,r)):
        raise ValueError('q/r须有限非负')
    if q==0 and r==0:
        raise ValueError('q=r=0滤波恒冻结首值,拒绝')
    n = len(series)
    if n==0:
        return pd.Series([],index=series.index,dtype=float)
    filtered = np.full(n, np.nan)
    _vals=pd.to_numeric(series,errors='coerce').to_numpy(dtype=float)
    _finite=np.isfinite(_vals)
    if not _finite.any(): return pd.Series(filtered,index=series.index)
    prediction = _vals[np.argmax(_finite)]
    error_estimate = 1.0
    _nan_run=0
    for i in range(n):
        if not np.isfinite(_vals[i]):
            _nan_run+=1
            filtered[i]=prediction if (i>=int(np.argmax(_finite)) and _nan_run<=20) else np.nan; continue
        _nan_run=0
        _den=error_estimate+r
        kalman_gain = error_estimate/_den if _den>0 else 0.0
        prediction = prediction + kalman_gain * (_vals[i] - prediction)
        error_estimate = (1 - kalman_gain) * error_estimate + q
        filtered[i] = prediction

    return pd.Series(filtered, index=series.index)


_FUTURE_PREFIXES = ('future_', 'next_', 'lead_', 'tomorrow_', 'target_', 'fwd_', 'forward_')
_FUTURE_TOKENS = ('future', 'next', 'lead', 'tomorrow', 'target', 'fwd', 'forward',
                  'label', 'y_true', 'lookahead')
def _is_future_col(c):
    # 前缀+后缀+分词子串:close_future_5/label_next 等后缀式未来列同样泄漏
    if not isinstance(c, str):
        return False
    _lc = c.lower()
    if _lc.startswith(_FUTURE_PREFIXES):
        return True
    if _lc in ('y', 'y_true', 'y_pred_true') or _lc.endswith('_y_true'):
        return True
    _parts = [p for p in _lc.replace('-', '_').split('_') if p]
    return any(p in _FUTURE_TOKENS for p in _parts)

def prepare_features_and_labels(df, future_period=5, threshold=0.015):
    """
    准备特征和标签，保留最新数据点

    参数:
        df: 输入DataFrame
        future_period: 未来预测的天数
        threshold: 信号阈值

    返回:
        DataFrame, list: 处理后的DataFrame和特征列表
    """
    _validate_label_params(future_period, threshold)
    df = df.copy()
    _dc=next((c for c in ('date','datetime','trade_date','timestamp') if c in df.columns),None)
    _sc0=_sym_col_of(df)
    if _dc:
        _d=pd.to_datetime(df[_dc],errors='coerce')
        if _d.isna().any(): raise ValueError('日期列含无效日期,拒绝标签生成')
        df['_sort_date']=_d
        _keys=([_sc0] if _sc0 else [])+['_sort_date']
        if df.duplicated(subset=_keys).any(): raise ValueError('symbol-date重复,拒绝标签生成')
        df=df.sort_values(_keys,kind='mergesort').drop(columns=['_sort_date'])
    elif isinstance(df.index, pd.DatetimeIndex):
        if _sc0:
            if df.assign(_sd=df.index).duplicated(subset=[_sc0,'_sd']).any(): raise ValueError('symbol-index重复,拒绝标签生成')
        elif df.index.has_duplicates: raise ValueError('DatetimeIndex重复,拒绝标签生成')
        df=df.sort_index(kind='mergesort')
    else:
        raise ValueError('无日期列/DatetimeIndex拒绝按行序算标签')
    _cl=pd.to_numeric(df['close'],errors='coerce')
    df['close']=_cl.where(np.isfinite(_cl)&(_cl>0))
    _sc = _sym_col_of(df)
    if _sc:
        df['future_return'] = df.groupby(_sc,sort=False,dropna=True)['close'].shift(-future_period) / df['close'] - 1
    else:
        df['future_return'] = df['close'].shift(-future_period) / df['close'] - 1

    # 定义标签生成函数
    def create_target(x):
        if pd.isna(x) or not np.isfinite(x):
            return np.nan  # 保留NaN值
        if x > threshold:
            return 1  # 买入信号
        elif x < -threshold:
            return -1  # 卖出信号
        else:
            return 0  # 持有信号

    # 生成目标标签
    df['target'] = df['future_return'].apply(create_target)

    # 创建一个副本保存未处理过的完整数据
    df_complete = df.copy()

    latest_dates = df.index[-future_period:] if not _sc else df.groupby(_sc,sort=False,dropna=True).tail(future_period).index

    # Latest bars have no observable label yet: target stays NaN (marked
    # is_latest below for prediction). Fabricating 0=hold labels poisoned
    # training with fake samples. Exclude NaN-target rows when training.

    # Causal fill only (full-sample mean fill leaks the future).
    feature_fill = [c for c in df.columns
                    if c not in ('target', 'future_return', 'open', 'high',
                                 'low', 'close', 'volume', 'date', 'datetime',
                                 'trade_date', 'timestamp', 'label', 'y', 'next_return', 'signal',
                                 'symbol', 'code', 'stock_code', 'ts_code','ticker')
                    and not _is_future_col(c)]
    if feature_fill:
        df[feature_fill] = df.groupby(_sc,sort=False,dropna=True)[feature_fill].ffill(limit=20) if _sc else df[feature_fill].ffill(limit=20)

    # 选择特征列，排除标签和原始价格数据
    feature_columns = [col for col in df.columns if col not in [
        'target', 'future_return', 'label', 'y', 'next_return', 'signal', 'is_latest',
        'date', 'datetime', 'trade_date', 'timestamp', 'symbol', 'code', 'stock_code', 'ts_code','ticker', 'name',
        'industry', 'sector', 'adj_close', 'adj_factor', 'volume_price',
        'open', 'high', 'low', 'close', 'volume']
        and not _is_future_col(col)]

    # is_latest按行位置标记(面板同日多股不用日期标签集合误标)
    import numpy as _np
    _mask_arr = _np.zeros(len(df), dtype=bool)
    if _sc:
        _tmp = df.reset_index(drop=True)
        for _, _g in _tmp.groupby(_sc, sort=False, dropna=True):
            _mask_arr[_g.index[-future_period:]] = True
    elif len(df):
        _mask_arr[max(0, len(df) - future_period):] = True
    df['is_latest'] = _mask_arr

    return df, feature_columns

def preprocess_data(df):
    """
    预处理数据

    参数:
        df: 输入DataFrame

    返回:
        DataFrame: 处理后的DataFrame
    """
    if df.empty:
        return df

    # 创建副本
    result = df.copy()

    # 确保列名小写
    result.columns = [str(col).lower() for col in result.columns]
    if result.columns.duplicated().any():
        raise ValueError(f"列名小写化后重复拒绝: {sorted(set(result.columns[result.columns.duplicated()]))}")

    # 基本检查
    required_cols = ['open', 'high', 'low', 'close', 'volume']
    missing_cols = [col for col in required_cols if col not in result.columns]
    if missing_cols:
        warnings.warn(f"数据缺少以下列: {missing_cols}")

    # 确保索引是日期类型
    if not isinstance(result.index, pd.DatetimeIndex):
        if 'datetime' in result.columns:
            result['datetime'] = pd.to_datetime(result['datetime'])
            result = result.set_index('datetime')
        elif 'date' in result.columns:
            result['date'] = pd.to_datetime(result['date'])
            result = result.set_index('date')
        else:
            try:
                # 尝试将当前索引转换为日期类型
                _parsed = pd.to_datetime(result.index, errors='coerce')
                if _parsed.isna().any():
                    raise ValueError('索引不可解析为日期,拒绝按字典序编造收益率')
                result.index = _parsed
            except ValueError:
                raise
            except Exception as _e:
                raise ValueError(f'索引不可解析为日期: {_e}') from _e

    # Q1: panel dedup key is (symbol, date); date-only dedup deleted
    # every other stock on the same date. Single-name keeps date-only
    # (双数据源重复落盘曾造成 52 行=26 根).
    _dup_n = int(result.index.duplicated(keep=False).sum()) if isinstance(result.index, pd.DatetimeIndex) else 0
    if _dup_n:
        result.attrs['duplicate_rows'] = _dup_n
        result.attrs['degraded'] = True  # 同日冲突行keep=last静默丢弃须披露
    _sym_col = next((c for c in ('symbol', 'code', 'stock_code', 'ts_code','ticker')
                     if c in result.columns
                     and (result[c].nunique(dropna=True) > 1 or result[c].isna().any())), None)
    if _sym_col is not None and not isinstance(result.index, pd.DatetimeIndex):
        result = result.reset_index().rename(columns={'index':'_orig_index'})
        if '_orig_index' not in result.columns:
            result = result.rename(columns={result.columns[0]:'_orig_index'})
        result = result.drop_duplicates(subset=[_sym_col,'_orig_index'], keep='last').set_index('_orig_index')
    elif _sym_col is not None and isinstance(result.index, pd.DatetimeIndex):
        result = result.reset_index().rename(
            columns={'index': 'datetime'})
        if 'datetime' not in result.columns:  # named index case
            result = result.rename(columns={result.columns[0]: 'datetime'})
        result = result.sort_values(
            [_sym_col, 'datetime'], kind='mergesort')
        result = result.drop_duplicates(
            subset=[_sym_col, 'datetime'], keep='last')
        result = result.set_index('datetime')
    else:
        result = result.sort_index()
        if result.index.has_duplicates:
            result = result[~result.index.duplicated(keep='last')]

    if isinstance(result.index, pd.DatetimeIndex) and len(result):
        _now = pd.Timestamp.now(tz=result.index.tz) if result.index.tz is not None else pd.Timestamp.now()
        if result.index.max() > _now + pd.Timedelta(days=1):
            raise ValueError('preprocess_data未来日期拒绝(容差1天)')
    # bool价格列先拒:to_numeric(True)=1.0冒充价格且坏价loc赋值崩溃
    for _bc in ('open','high','low','close','volume','adj_close'):
        if _bc in result.columns and result[_bc].dtype == bool:
            raise ValueError(f'preprocess_data {_bc} bool列拒绝冒充数值')
    # 确保数据类型 - 先清理重复字符串
    for col in ['open', 'high', 'low', 'close']:
        if col in result.columns:
            # 先清理重复字符串
            result[col] = _clean_repeat_strings_series(result[col], f"data_preprocessing-{col}")
            # 再转换为数值类型
            result[col] = pd.to_numeric(result[col], errors='coerce')

    if 'volume' in result.columns:
        # 先清理重复字符串
        result['volume'] = _clean_repeat_strings_series(result['volume'], "data_preprocessing-volume")
        # 再转换为数值类型
        result['volume'] = pd.to_numeric(result['volume'], errors='coerce')
        # Negative volume is corrupt data, not a sign to flip: mark NaN.
        result.loc[(result['volume'] < 0) | ~np.isfinite(result['volume']), 'volume'] = np.nan

    # 零/负/非有限价格置NaN计数披露,adj_factor不产inf
    _bad_price = 0
    for _pc in ('open','high','low','close','adj_close'):
        if _pc in result.columns:
            result[_pc] = pd.to_numeric(result[_pc], errors='coerce')
            _m = result[_pc].notna() & (~np.isfinite(result[_pc]) | (result[_pc] <= 0))
            _bad_price += int(_m.sum()); result.loc[_m, _pc] = np.nan
    if _bad_price:
        result.attrs['bad_price_cells'] = _bad_price
        result.attrs['degraded'] = True
    # 检查数据一致性 - 向量化
    if all(col in result.columns for col in ['open', 'high', 'low', 'close']):
        ohlc_cols = ['open', 'high', 'low', 'close']
        ohlc_mask = result[ohlc_cols].notna().all(axis=1)

        _bad = ohlc_mask & ((result['high'] < result['low']) | (result['high'] < result[['open','close']].max(axis=1)) | (result['low'] > result[['open','close']].min(axis=1)))
        if _bad.any():
            warnings.warn(f'坏OHLC {int(_bad.sum())}行置NaN不静默修复')
            result.loc[_bad, ohlc_cols] = np.nan
            result.attrs['bad_ohlc_rows']=int(_bad.sum())

    # 添加基本计算列
    if 'high' in result.columns and 'low' in result.columns:
        # 计算价格范围
        result['range'] = result['high'] - result['low']

    if 'close' in result.columns:
        if _sym_col is not None:
            _g = result.groupby(_sym_col, sort=False)['close']
            result['returns'] = _g.pct_change()
            result['log_returns'] = np.log(result['close'] / _g.shift(1))
        else:
            # 计算每日收益率
            result['returns'] = result['close'].pct_change()
            # 计算对数收益率
            result['log_returns'] = np.log(
                result['close'] / result['close'].shift(1))

    if 'volume' in result.columns and 'close' in result.columns:
        # 计算成交额
        result['volume_price'] = result['volume'] * result['close']

    # 异常值检测: flag only. The old code replaced outliers with the
    # average of the previous AND NEXT bar (lookahead) and used a
    # full-sample z-score, erasing genuine limit moves. Outlier returns
    # become NaN; prices themselves are never rewritten here.
    for col in ['returns', 'log_returns']:
        if col in result.columns:
            # 因果expanding median/MAD(全样本含未来泄漏),面板按symbol分组
            _sc2 = _sym_col_of(result)
            def _causal_outliers(series):
                med = series.expanding(min_periods=20).median()
                mad = (series - med).abs().expanding(min_periods=20).median()
                z = 0.6745 * (series - med) / mad.replace(0, np.nan)
                return z.abs() > 10
            if _sc2:
                outliers = result.groupby(_sc2, sort=False)[col].transform(
                    lambda x: _causal_outliers(x)).fillna(False).astype(bool)
            else:
                outliers = _causal_outliers(result[col]).fillna(False)
            if outliers.any():
                warnings.warn(f"检测到 {col} 列中有 {int(outliers.sum())} 个异常值，置NaN")
                result.loc[outliers, col] = np.nan

    # 如果有调整收盘价，计算调整后的开高低价
    if 'adj_close' in result.columns and 'close' in result.columns:
        # 计算调整因子
        result['adj_factor'] = result['adj_close'] / result['close']

        # 调整其他价格
        for col in ['open', 'high', 'low']:
            if col in result.columns:
                result[f'adj_{col}'] = result[col] * result['adj_factor']

    return result

def create_features_targets(df, target_type='regression', lookahead_periods=5, threshold=0.01):
    """
    创建特征和目标变量

    参数:
        df: 输入DataFrame
        target_type: 目标类型，'regression'或'classification'
        lookahead_periods: 未来预测的周期数
        threshold: 分类目标的阈值

    返回:
        (DataFrame, Series): 特征DataFrame和目标Series
    """
    _validate_label_params(lookahead_periods, threshold)
    df=df.copy()
    if 'close' in df.columns:
        _cl=pd.to_numeric(df['close'],errors='coerce')
        df['close']=_cl.where(np.isfinite(_cl)&(_cl>0))
    if target_type not in ('regression','classification'):
        raise ValueError(f'未知target_type拒绝静默分类: {target_type}')
    if df.empty:
        return pd.DataFrame(), pd.Series()
    _dc = next((c for c in ('date','datetime','trade_date','timestamp') if c in df.columns), None)
    _sc0 = _sym_col_of(df)
    if _dc:
        df[_dc] = pd.to_datetime(df[_dc], errors='coerce')
        if df[_dc].isna().any():
            raise ValueError('日期列含不可解析值拒绝算标签')
        _keys = ([_sc0] if _sc0 else []) + [_dc]
        if df.duplicated(subset=_keys).any():
            raise ValueError('同标的同日期重复行拒绝算标签')
        df = df.sort_values(_keys, kind='mergesort')
    elif isinstance(df.index, pd.DatetimeIndex):
        if _sc0:
            if df.assign(_sd=df.index).duplicated(subset=[_sc0,'_sd']).any(): raise ValueError('symbol-index重复,拒绝算标签')
        elif df.index.has_duplicates: raise ValueError('DatetimeIndex重复,拒绝算标签')
        df = df.sort_index(kind='mergesort')
    else:
        raise ValueError('无日期列/DatetimeIndex拒绝按行序算标签')
    features = df.copy()

    # 从features中排除不应该用作特征的列
    # Raw OHLCV/date/id columns are not features (price level leaks the
    # label scale and does not generalise across symbols).
    cols_to_exclude = ['returns', 'log_returns', 'target', 'signal', 'label', 'y',
                       'next_return', 'position', 'open', 'high', 'low', 'close', 'volume',
                       'date', 'datetime', 'symbol', 'code', 'stock_code', 'ts_code','ticker',
                       'future_return', 'is_latest', 'adj_close', 'adj_factor',
                       'adj_open', 'adj_high', 'adj_low', 'range', 'volume_price',
                       'name', 'industry', 'sector']
    cols_to_exclude += ['trade_date','timestamp']
    feature_cols = [
        col for col in features.columns if col not in cols_to_exclude
        and not _is_future_col(col)]
    features = features[feature_cols]

    # 创建目标变量
    if 'close' in df.columns:
        # 未来收益率
        _sc = _sym_col_of(df)
        if _sc:
            _g = df.groupby(_sc,sort=False,dropna=True)['close']
            future_returns = _g.pct_change(lookahead_periods).groupby(df[_sc],sort=False).shift(-lookahead_periods)
        else:
            future_returns = df['close'].pct_change(lookahead_periods).shift(-lookahead_periods)

        if target_type == 'regression':
            # 回归目标 - 直接使用未来收益率
            target = future_returns
        else:
            # 分类目标；末尾 lookahead 根未来收益未知 -> NaN 并在下方剔除
            # (旧版默认 0=持有，把未知标签当真实样本训练)。
            target = pd.Series(np.nan, index=df.index, dtype='float64')
            known = future_returns.notna()
            target[known] = 0
            target[future_returns > threshold] = 1
            target[future_returns < -threshold] = -1
    else:
        raise ValueError("DataFrame必须包含'close'列")

    # 删除包含NaN的行
    _num=features.select_dtypes(include=[np.number])
    _finite=np.isfinite(_num).all(axis=1) if len(_num.columns) else pd.Series(True,index=features.index)
    valid_indices = ~(features.isnull().any(axis=1) | target.isnull() | ~_finite | ~np.isfinite(pd.to_numeric(target,errors='coerce')))
    features = features[valid_indices]
    target = target[valid_indices]

    return features, target

def balance_samples(X, y):
    """
    平衡样本集，处理类别不平衡问题

    参数:
        X: 特征数据
        y: 标签数据

    返回:
        X_resampled, y_resampled: 重采样后的数据
    """
    try:
        # 检查数据
        if len(X) != len(y):
            raise ValueError("特征和标签长度不匹配")
        if hasattr(X,'index') and hasattr(y,'index'):
            if not X.index.equals(y.index):
                raise ValueError("X/y索引不一致,拒绝位置配对错标")

        _yarr = np.asarray(y, dtype=object)
        if any(v is None or (isinstance(v,float) and not np.isfinite(v)) or v is pd.NA for v in _yarr):
            raise ValueError('标签含NaN/非有限,拒绝静默整类丢弃冒充已平衡')
        # 查看标签分布
        class_counts = Counter(y)
        logger.info("原始类别分布:")
        for label, count in class_counts.items():
            logger.info(f"类别 {label}: {count} 样本")

        # 获取最小类别的样本数
        min_samples = min(class_counts.values())

        # 转换为numpy数组便于处理
        X_array = np.array(X)
        y_array = np.array(y)

        # 保存原始索引（如果有）
        original_index = None
        if hasattr(X, 'index'):
            original_index = X.index

        # 分割不同类别的样本
        X_by_class = {}
        y_by_class = {}
        for label in class_counts.keys():
            mask = (y_array == label)
            X_by_class[label] = X_array[mask]
            y_by_class[label] = y_array[mask]

        # 全局欠采样到最小类别数(窗口法对时间有序数据实际不平衡,已弃):
        # 每类随机选min_samples个,合并后按原始位置排序保时间序
        _rng = np.random.default_rng(0)
        _sel = []
        for label in class_counts.keys():
            _idx = np.where(y_array == label)[0]
            if len(_idx) > min_samples:
                _idx = _rng.choice(_idx, min_samples, replace=False)
            _sel.append(_idx)
        _sel = np.sort(np.concatenate(_sel)) if _sel else np.array([], dtype=int)
        X_resampled = X_array[_sel]
        y_resampled = y_array[_sel]

        # 不编造时间索引:重采样行无真实日期,保留整数索引明示

        # 评估采样结果
        resampled_counts = Counter(y_resampled)
        logger.info("\n重采样后的分布:")
        for label, count in resampled_counts.items():
            logger.info(f"类别 {label}: {count} 样本")

        # 计算采样质量指标
        original_dist = np.array([count for count in class_counts.values()])
        resampled_dist = np.array(
            [count for count in resampled_counts.values()])

        # 分布均衡度
        original_entropy = - \
            np.sum((original_dist/sum(original_dist)) *
                   np.log2(original_dist/sum(original_dist)))
        resampled_entropy = -np.sum((resampled_dist/sum(resampled_dist))
                                    * np.log2(resampled_dist/sum(resampled_dist)))

        logger.info("\n采样质量评估:")
        logger.info(f"原始分布熵: {original_entropy:.4f}")
        logger.info(f"重采样分布熵: {resampled_entropy:.4f}")
        if original_entropy > 0:
            logger.info(f"分布改善: {((resampled_entropy - original_entropy) / original_entropy) * 100:.3f}%")
        else:
            logger.info("分布改善: 未评估(单类别熵为0)")

        return X_resampled, y_resampled

    except Exception as e:
        logger.info(f"重采样过程出错: {e}")
        raise RuntimeError(f"样本平衡失败,不以原数据冒充已平衡: {e}") from e
