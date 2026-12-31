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
    return next((c for c in ('symbol','code','stock_code','ts_code')
                 if c in df.columns and df[c].nunique(dropna=True)>1), None)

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
    df_clean = df.copy()

    # Causal fill only: forward-fill. Full-sample mean fill leaks the
    # future into every bar; 0-fill fabricates prices. Leading NaNs stay
    # NaN so downstream warmup handling sees them.
    # 价格列不填:停牌NaN close变陈旧价会冒充真实价格进回测。
    _price_cols = [c for c in ('open', 'high', 'low', 'close', 'volume')
                   if c in df_clean.columns]
    _never_fill = set(_price_cols) | {'target','future_return','date','datetime','symbol','code','stock_code','ts_code','is_latest'}
    _fill_cols = [c for c in df_clean.columns if c not in _never_fill]
    _nan_before = int(df_clean[_fill_cols].isna().sum().sum()) if _fill_cols else 0
    _sc = _sym_col_of(df_clean)
    if _fill_cols:
        if _sc:
            df_clean[_fill_cols] = df_clean.groupby(_sc,sort=False)[_fill_cols].ffill(limit=20)
        else:
            df_clean[_fill_cols] = df_clean[_fill_cols].ffill(limit=20)
    _filled = _nan_before - (int(df_clean[_fill_cols].isna().sum().sum()) if _fill_cols else 0)
    df_clean.attrs = dict(getattr(df_clean, 'attrs', {}) or {})
    df_clean.attrs['filled_cells'] = _filled
    if _filled:
        df_clean.attrs['degraded'] = True

    # 处理异常值:因果滚动钳位(全样本均值±3σ含未来泄漏),计数披露
    _clipped = 0
    _never_clamp = {'open','high','low','close','volume','target','future_return',
                    'label','y','next_return','signal','is_latest','code','stock_code','ts_code'}
    for col in df_clean.select_dtypes(include=[np.number]).columns:
        if col not in _never_clamp:
            _before = df_clean[col].copy()
            if _sc:
                df_clean[col] = df_clean.groupby(_sc,sort=False)[col].transform(detect_and_handle_outliers)
            else:
                df_clean[col] = detect_and_handle_outliers(df_clean[col])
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
    # 因果滚动统计:只用历史窗口,不让未来决定历史钳位值
    _win = min(60, len(series)) or 1
    _mean = series.expanding(min_periods=2).mean().shift(1)
    _std = series.expanding(min_periods=2).std().shift(1)
    lower_bound = _mean - n_sigmas * _std
    upper_bound = _mean + n_sigmas * _std
    series_clean = series.copy()
    _lo = lower_bound.notna() & (series < lower_bound)
    _hi = upper_bound.notna() & (series > upper_bound)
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
                                  'is_latest','code','stock_code','ts_code']]

    if method not in ('sma', 'ewm', 'kalman', 'savgol'):
        raise ValueError(f"未知滤波方法拒绝静默无操作: {method!r}")
    if isinstance(window, bool) or not isinstance(window, int) or window <= 0:
        raise ValueError(f"window须正整数: {window!r}")
    columns = [c for c in columns if c not in ('target','future_return','label','y',
               'next_return','signal','is_latest','code','stock_code','ts_code')]
    # 应用相应的滤波方法
    for col in columns:
        if method == 'sma':  # 简单移动平均
            df_filtered[col] = df[col].rolling(
                window=window, center=False).mean()
        elif method == 'ewm':  # 指数加权移动平均
            df_filtered[col] = df[col].ewm(span=window, adjust=False).mean()
        elif method == 'kalman':  # 简化的卡尔曼滤波
            df_filtered[col] = simple_kalman_filter(df[col])
        elif method == 'savgol':
            raise ValueError('savgol居中窗口含未来bar,回测特征禁用;改用ewm/sma因果滤波')

    # 对滤波后产生的缺失值进行处理
    _price=[c for c in ('open','high','low','close','volume') if c in df_filtered.columns]
    _fill=[c for c in df_filtered.columns if c not in set(_price)|{'target','future_return','date','datetime','symbol','code','stock_code','ts_code','is_latest'}]
    _n = int(df_filtered[_fill].isna().sum().sum()) if _fill else 0
    if _fill: df_filtered[_fill]=df_filtered[_fill].ffill()
    df_filtered.attrs = dict(getattr(df_filtered, 'attrs', {}) or {})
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
    n = len(series)
    if n==0:
        return pd.Series([],index=series.index,dtype=float)
    filtered = np.zeros(n)
    prediction = series.iloc[0]  # 初始预测值
    error_estimate = 1.0  # 初始误差估计

    # 卡尔曼滤波
    for i in range(n):
        # 预测更新
        kalman_gain = error_estimate / (error_estimate + r)
        # 状态更新
        prediction = prediction + kalman_gain * (series.iloc[i] - prediction)
        # 误差更新
        error_estimate = (1 - kalman_gain) * error_estimate + q
        # 保存结果
        filtered[i] = prediction

    return pd.Series(filtered, index=series.index)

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
    _cl=pd.to_numeric(df['close'],errors='coerce')
    df['close']=_cl.where(np.isfinite(_cl)&(_cl>0))
    _sc = _sym_col_of(df)
    if _sc:
        df['future_return'] = df.groupby(_sc,sort=False)['close'].shift(-future_period) / df['close'] - 1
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

    latest_dates = df.index[-future_period:] if not _sc else df.groupby(_sc,sort=False).tail(future_period).index

    # Latest bars have no observable label yet: target stays NaN (marked
    # is_latest below for prediction). Fabricating 0=hold labels poisoned
    # training with fake samples. Exclude NaN-target rows when training.

    # Causal fill only (full-sample mean fill leaks the future).
    feature_fill = [c for c in df.columns
                    if c not in ('target', 'future_return', 'open', 'high',
                                 'low', 'close', 'volume', 'date', 'datetime',
                                 'symbol', 'code', 'stock_code', 'ts_code')]
    if feature_fill:
        df[feature_fill] = df.groupby(_sc,sort=False)[feature_fill].ffill() if _sc else df[feature_fill].ffill()

    # 选择特征列，排除标签和原始价格数据
    feature_columns = [col for col in df.columns if col not in [
        'target', 'future_return', 'label', 'y', 'next_return', 'signal', 'is_latest',
        'date', 'datetime', 'symbol', 'code', 'stock_code', 'ts_code', 'name',
        'industry', 'sector', 'adj_close', 'adj_factor', 'volume_price',
        'open', 'high', 'low', 'close', 'volume']]

    # is_latest按行位置标记(面板同日多股不用日期标签集合误标)
    import numpy as _np
    _mask_arr = _np.zeros(len(df), dtype=bool)
    if _sc:
        _tmp = df.reset_index(drop=True)
        for _, _g in _tmp.groupby(_sc, sort=False):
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
    result.columns = [col.lower() for col in result.columns]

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
                result.index = pd.to_datetime(result.index)
            except Exception:
                warnings.warn("无法将索引转换为日期类型")

    # Q1: panel dedup key is (symbol, date); date-only dedup deleted
    # every other stock on the same date. Single-name keeps date-only
    # (双数据源重复落盘曾造成 52 行=26 根).
    _sym_col = next((c for c in ('symbol', 'code', 'stock_code', 'ts_code')
                     if c in result.columns
                     and result[c].nunique(dropna=True) > 1), None)
    if _sym_col is not None and isinstance(result.index, pd.DatetimeIndex):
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
        result.loc[result['volume'] < 0, 'volume'] = np.nan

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
    features = df.copy()

    # 从features中排除不应该用作特征的列
    # Raw OHLCV/date/id columns are not features (price level leaks the
    # label scale and does not generalise across symbols).
    cols_to_exclude = ['returns', 'log_returns', 'target', 'signal', 'label', 'y',
                       'next_return', 'position', 'open', 'high', 'low', 'close', 'volume',
                       'date', 'datetime', 'symbol', 'code', 'stock_code', 'ts_code',
                       'future_return', 'is_latest', 'adj_close', 'adj_factor',
                       'adj_open', 'adj_high', 'adj_low', 'range', 'volume_price',
                       'name', 'industry', 'sector']
    feature_cols = [
        col for col in features.columns if col not in cols_to_exclude]
    features = features[feature_cols]

    # 创建目标变量
    if 'close' in df.columns:
        # 未来收益率
        _sc = _sym_col_of(df)
        if _sc:
            _g = df.groupby(_sc,sort=False)['close']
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

        # 使用时间序列友好的采样方法
        # 将数据分成多个窗口进行采样，保持时间序列特性
        window_size = min(100, min_samples)  # 窗口大小
        n_windows = max(5, X_array.shape[0] // window_size)  # 窗口数量

        # 用于存储重采样结果
        X_resampled_parts = []
        y_resampled_parts = []

        # 在每个窗口内进行采样
        for i in range(n_windows):
            start_idx = i * window_size
            end_idx = min((i + 1) * window_size, X_array.shape[0])

            # 当前窗口的数据
            X_window = X_array[start_idx:end_idx]
            y_window = y_array[start_idx:end_idx]

            # 统计当前窗口内的类别分布
            window_counts = Counter(y_window)

            # 为每个类别收集样本
            X_samples = []
            y_samples = []

            # 对窗口内的每个类别进行均衡
            window_min = min(window_counts.values()) if window_counts else 0
            for label in class_counts.keys():
                if label in window_counts and window_counts[label] > 0:
                    # 获取当前窗口内该类别的索引
                    indices = np.where(y_window == label)[0]

                    # 如果样本数量少于需要的数量，则重复采样
                    if len(indices) < window_min:
                        indices = np.random.choice(
                            indices, window_min, replace=True)
                    # 如果样本数量多于需要的数量，则随机选择
                    elif len(indices) > window_min:
                        indices = np.random.choice(
                            indices, window_min, replace=False)

                    # 收集样本
                    X_samples.append(X_window[indices])
                    y_samples.append(np.full(len(indices), label))

            # 合并当前窗口的均衡样本
            if X_samples and y_samples:
                X_clean = np.vstack(X_samples)
                y_clean = np.concatenate(y_samples)
            else:
                # 如果窗口内没有样本，跳过
                continue

            X_resampled_parts.append(X_clean)
            y_resampled_parts.append(y_clean)

        # 合并所有窗口的结果
        X_resampled = np.vstack(X_resampled_parts)
        y_resampled = np.concatenate(y_resampled_parts)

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
        logger.info(f"分布改善: {((resampled_entropy - original_entropy) / original_entropy) * 100:.3f}%")

        return X_resampled, y_resampled

    except Exception as e:
        logger.info(f"重采样过程出错: {e}")
        raise RuntimeError(f"样本平衡失败,不以原数据冒充已平衡: {e}") from e
