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
    if strength_cols is not None and len(strength_cols)==0:
        result=df.copy(); result['filtered_signal']=0; result.attrs['degraded']='strength_cols_empty'; return result
    if df[signal_col].dtype == bool or df[signal_col].map(lambda v: isinstance(v,bool)).any():
        raise ValueError("signal列bool非法,拒绝冒充买卖信号")
    result = df.copy()
    _sig=pd.to_numeric(result[signal_col],errors='coerce')
    result['filtered_signal'] = _sig.where(_sig.isin([-1,0,1]), 0).astype(int)
    for _pc in ('buy_prob','sell_prob'):
        if _pc in result.columns:
            if result[_pc].dtype==bool or result[_pc].map(lambda v: isinstance(v,bool)).any():
                result.loc[result[_pc].map(lambda v: isinstance(v,bool)),'filtered_signal']=0
            _pv=pd.to_numeric(result[_pc],errors='coerce')
            result.loc[(_pv.isna())|(_pv<0)|(_pv>1),'filtered_signal']=0

    # 如果未指定强度列，使用默认的概率列
    if strength_cols is None:
        if all(col in result.columns for col in ['buy_prob', 'sell_prob']):
            # 基于概率强度过滤信号

            # 买入信号必须有足够强的买入概率
            buy_condition = (_sig == 1) & (
                ~(result['buy_prob'] >= threshold))
            result.loc[buy_condition, 'filtered_signal'] = 0  # 低于阈值，取消买入信号

            # 卖出信号必须有足够强的卖出概率
            sell_condition = (_sig == -1) & (~(result['sell_prob'] >= threshold))
            result.loc[sell_condition, 'filtered_signal'] = 0  # 低于阈值，取消卖出信号
        else:
            logger.warning("未找到概率列,信号fail-closed置0")
            result['filtered_signal']=0; result.attrs['degraded']='strength_cols_missing'
    else:
        # 使用指定的强度列
        if not all(col in result.columns for col in strength_cols):
            result['filtered_signal']=0; result.attrs['degraded']='strength_cols_missing'
        else:
            # 根据指定的强度列过滤信号:强度须有限[0,1]非bool,坏行置0(Inf/True不冒充强信号)
            for col in strength_cols:
                _sv = pd.to_numeric(result[col], errors='coerce')
                _bad = (_sv.isna() | (_sv < 0) | (_sv > 1)
                        | result[col].map(lambda v: isinstance(v, bool)))
                if _bad.any():
                    result.loc[_bad, 'filtered_signal'] = 0
                    result.attrs['degraded'] = 'strength_bad_rows'
                condition = (_sig != 0) & (~(_sv >= threshold))
                result.loc[condition, 'filtered_signal'] = 0  # 低于阈值，取消信号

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
    result = df.copy()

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
    result.loc[~_reg.isin([-1,0,1])|~_sig.isin([-1,0,1]),'filtered_by_regime']=0

    # 在熊市中过滤买入信号(用数值化序列比较)
    bear_market = _reg == -1
    result.loc[bear_market & (_sig == 1),
               'filtered_by_regime'] = 0

    # 在牛市中过滤卖出信号
    bull_market = _reg == 1
    result.loc[bull_market & (_sig == -1),
               'filtered_by_regime'] = 0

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
    result = df.copy()

    # 检查波动率列
    if volatility_col not in result.columns:
        # 如果没有波动率列，尝试计算
        if 'close' in result.columns:
            _sym = next((c for c in ('symbol','stock_code','code','ts_code') if c in result.columns), None)
            if _sym and result[_sym].nunique(dropna=False) > 1:
                # panel逐标的算波动,跨标的价格跳变不串联
                result['volatility'] = result.groupby(_sym, sort=False)['close'].transform(
                    lambda x: x.pct_change().rolling(window=20).std() * np.sqrt(252))
            else:
                result['volatility'] = result['close'].pct_change().rolling(
                    window=20).std() * np.sqrt(252)
            volatility_col = 'volatility'
        else:
            result['filtered_by_volatility']=0; result.attrs['degraded']='volatility_missing'; return result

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
        result.attrs['degraded']='volatility_bad_rows'
    result.loc[_vol_bad,'filtered_by_volatility']=0
    high_volatility = _vol > threshold

    # 在高波动率期间，可以选择性地取消信号或保留更强的信号
    if 'buy_prob' in result.columns and 'sell_prob' in result.columns:
        # 高波动率时，使用更高的阈值
        high_vol_threshold = 0.7  # 更高的阈值

        # 买入信号必须更强才能在高波动率时保留
        _bp=pd.to_numeric(result['buy_prob'],errors='coerce'); _sp=pd.to_numeric(result['sell_prob'],errors='coerce')
        _prob_bool=result['buy_prob'].map(lambda v:isinstance(v,bool))|result['sell_prob'].map(lambda v:isinstance(v,bool))
        if _prob_bool.any():
            result.attrs['degraded']='prob_bool_rows'
        result.loc[_prob_bool|(_bp.isna())|(_bp<0)|(_bp>1)|(_sp.isna())|(_sp<0)|(_sp>1),'filtered_by_volatility']=0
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
    result = df.copy()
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
    if trend_reversal_col not in df.columns:
        raise ValueError(f"DataFrame中缺少趋势反转列: {trend_reversal_col}")

    # 复制DataFrame避免修改原始数据
    result_df = df.copy()
    if result_df[trend_reversal_col].dtype == bool or result_df[signal_col].dtype == bool \
            or result_df[trend_reversal_col].map(lambda v: isinstance(v,bool)).any() \
            or result_df[signal_col].map(lambda v: isinstance(v,bool)).any():
        result_df['reversal_filtered_signal'] = 0
        result_df.attrs['degraded'] = 'bool_reversal_or_signal_rejected'
        return result_df

    if signal_col not in df.columns:
        raise ValueError(f"DataFrame中缺少信号列: {signal_col}")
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

    _sym_col = next((c for c in ('symbol','stock_code','code','ts_code')
                     if c in result_df.columns), None)
    _sym_vals = result_df[_sym_col].values if _sym_col else None
    for point_idx in bull_reversal_points:

        # 确定窗口范围
        start_idx = point_idx  # causal: no pre-reversal lookahead window
        end_idx = min(len(result_df) - 1, point_idx + window_size)

        # 查找窗口范围内的买入信号(窗口不跨标的边界)
        _pos=np.arange(start_idx,end_idx+1)
        _mask=(result_df[signal_col].values[_pos]==1)
        if _sym_vals is not None:
            _mask &= (_sym_vals[_pos] == _sym_vals[point_idx])
        result_df.iloc[_pos[_mask], result_df.columns.get_loc('reversal_filtered_signal')] = 1

    # 为每个看跌反转点保留附近的卖出信号
    for point_idx in bear_reversal_points:

        # 确定窗口范围
        start_idx = point_idx  # causal: no pre-reversal lookahead window
        end_idx = min(len(result_df) - 1, point_idx + window_size)

        # 查找窗口范围内的卖出信号(窗口不跨标的边界)
        _pos=np.arange(start_idx,end_idx+1)
        _mask=(result_df[signal_col].values[_pos]==-1)
        if _sym_vals is not None:
            _mask &= (_sym_vals[_pos] == _sym_vals[point_idx])
        result_df.iloc[_pos[_mask], result_df.columns.get_loc('reversal_filtered_signal')] = -1

    return result_df
