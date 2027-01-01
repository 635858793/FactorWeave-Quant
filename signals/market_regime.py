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


def _guard_time_axis(df):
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

def _guard_identity_price(df, price_col):
    # 身份列全互核(空身份/跨列冲突拒绝)+价格全行有限正数,坏历史价不进指标
    if any(c in df.columns for c in ('symbol','stock_code','code','ts_code')):
        from core.symbol_identity import validate_identity_columns
        validate_identity_columns(df)
    if price_col not in df.columns:
        raise ValueError(f'缺价格列 {price_col}')
    if df[price_col].dtype == bool or df[price_col].map(
            lambda v: isinstance(v, (bool, np.bool_))).any():
        raise ValueError('bool价格拒绝')
    _px = pd.to_numeric(df[price_col], errors='coerce')
    if _px.isna().any() or not np.isfinite(_px).all() or (_px <= 0).any():
        raise ValueError('价格须全行有限正数,坏历史价拒绝计算市场状态')
    # 字符串数字价格守卫后必须落 numeric 列,否则 rolling/pct_change
    # 在 object 列上崩溃;转换只写调用方传入的副本
    df[price_col] = _px.astype(float)


def _freshness_attrs(df, result_df):
    """陈旧数据披露:attrs写as_of/age,超7天或无时间轴标degraded;
    空帧未评估标记。只披露不改计算口径。"""
    _ts = None
    for _c in ('datetime', 'timestamp', 'time', 'trade_date', 'date'):
        if _c in df.columns and len(df):
            try:
                _ts = _parse_time_value(df[_c].iloc[-1])
                break
            except Exception:
                _ts = None
    if _ts is None and isinstance(df.index, pd.DatetimeIndex) and len(df):
        _ts = df.index[-1]
    if len(df) == 0:
        result_df.attrs['degraded'] = 'empty_input'
        result_df.attrs['assessed'] = False
        result_df.attrs['as_of'] = None
        return result_df
    if _ts is None or pd.isna(_ts):
        result_df.attrs['as_of'] = None
        result_df.attrs['age_seconds'] = None
        _prev = result_df.attrs.get('degraded')
        result_df.attrs['degraded'] = ((_prev + ',') if _prev else '') + 'timestamp_missing'
        return result_df
    _ts = pd.Timestamp(_ts)
    _now = pd.Timestamp.now(tz=_ts.tz) if _ts.tz is not None else pd.Timestamp.now()
    _age = float((_now - _ts).total_seconds())
    result_df.attrs['as_of'] = _ts.isoformat()
    result_df.attrs['age_seconds'] = _age
    result_df.attrs['age_days'] = _age / 86400.0
    if _age > 7 * 86400:
        _prev = result_df.attrs.get('degraded')
        result_df.attrs['degraded'] = ((_prev + ',') if _prev else '') + 'stale_data'
        result_df.attrs['stale'] = True
    return result_df


def _mark_assessed(result_df, evaluable, reason):
    """无可评估行(预热期全NaN)=未评估:attrs assessed=False+degraded
    原因,不得以全0/全-1冒充已评估的横盘/无信号/低波动。
    有可评估行且未被其它标记判未评估时 assessed=True。"""
    if len(result_df) and not evaluable:
        result_df.attrs['assessed'] = False
        _prev = result_df.attrs.get('degraded')
        _parts = [x for x in str(_prev).split(',') if x] if _prev else []
        if reason not in _parts:
            _parts.append(reason)
        result_df.attrs['degraded'] = ','.join(_parts)
    elif len(result_df) and result_df.attrs.get('assessed') is not False:
        result_df.attrs['assessed'] = True
    return result_df


def detect_market_regime(df, price_col='close', window=200, threshold=0.1, regime_window=20):
    """
    检测市场状态（牛市、熊市或震荡市）

    参数:
        df: DataFrame，含有价格数据
        price_col: str，价格列名
        window: int，用于计算长期趋势的窗口大小
        threshold: float，判断牛熊市的阈值
        regime_window: int，用于平滑市场状态的窗口大小

    返回:
        DataFrame: 包含市场状态的DataFrame
    """
    for _w in (window, regime_window):
        if isinstance(_w,bool) or not isinstance(_w,int) or _w<=0:
            raise ValueError("window/regime_window 须正整数")
    if isinstance(threshold,bool) or not isinstance(threshold,(int,float)) or not np.isfinite(threshold) or threshold<0:
        raise ValueError("threshold 须有限非负,NaN不落横盘")
    _guard_time_axis(df)
    result_df = df.copy()
    _guard_identity_price(result_df, price_col)
    if result_df[price_col].dtype == bool or result_df[price_col].map(lambda v: isinstance(v,bool)).any():
        raise ValueError('bool价格拒绝')
    result_df['ma_long'] = result_df[price_col].rolling(window=window).mean()

    # 计算价格相对于长期均线的偏离程度
    result_df['price_dev'] = (result_df[price_col] / result_df['ma_long'] - 1)

    # 计算趋势强度（斜率）
    def _rolling_slope(series, window):
        x = np.arange(window)
        x = x - x.mean()
        denom = (x * x).sum()
        def _slope(y):
            return ((y - y.mean()) * x).sum() / denom
        return series.rolling(window).apply(_slope, raw=True)

    result_df['slope_raw'] = _rolling_slope(result_df['ma_long'], 20)
    result_df['slope'] = (result_df['slope_raw'] / result_df['ma_long'])  # warmup保持NaN未知,不填0冒充无趋势

    # 确定原始市场状态
    # 1: 牛市, -1: 熊市, 0: 震荡市, NaN: warmup/数据不足未知(不判横盘)
    _px=pd.to_numeric(result_df[price_col],errors='coerce')
    _known = (result_df['ma_long'].notna() & result_df['price_dev'].notna()
              & result_df['slope'].notna()
              & np.isfinite(_px) & (_px>0) & (result_df['ma_long']>0))
    result_df['raw_market_state'] = np.where(_known, 0.0, np.nan)

    # 牛市条件：价格高于长期均线且斜率为正
    bull_condition = _known & (result_df['price_dev'] > threshold) & (
        result_df['slope'] > 0)
    result_df.loc[bull_condition, 'raw_market_state'] = 1

    # 熊市条件：价格低于长期均线且斜率为负
    bear_condition = _known & (result_df['price_dev'] < -
                      threshold) & (result_df['slope'] < 0)
    result_df.loc[bear_condition, 'raw_market_state'] = -1

    # 震荡市
    # 默认已经设置为0

    # 平滑市场状态，避免频繁切换
    # fillna BEFORE astype(int): warmup NaNs made this raise
    # IntCastingNaNError on every call.
    # 平滑窗口未满/含未知保持NaN未知,不fillna(0)冒充震荡市
    result_df['market_state'] = result_df['raw_market_state'].rolling(
        window=regime_window
    ).mean().round(0)
    _mark_assessed(result_df, bool(result_df['market_state'].notna().any()),
                   'warmup_unassessed')
    return _freshness_attrs(df, result_df)

def detect_market_volatility(df, price_col='close', window=20, high_vol_percentile=0.8):
    """
    检测市场波动率状态

    参数:
        df: DataFrame，含有价格数据
        price_col: str，价格列名
        window: int，计算波动率的窗口
        high_vol_percentile: float，高波动率的百分位数阈值

    返回:
        DataFrame: 包含波动率状态的DataFrame
    """
    if isinstance(window,bool) or not isinstance(window,int) or window<=0:
        raise ValueError("window 须正整数")
    if isinstance(high_vol_percentile,bool) or not isinstance(high_vol_percentile,(int,float)) or not np.isfinite(high_vol_percentile) or not (0<high_vol_percentile<1):
        raise ValueError("high_vol_percentile 须∈(0,1),NaN不判正常")
    _guard_time_axis(df)
    result_df = df.copy()
    _guard_identity_price(result_df, price_col)
    if result_df[price_col].dtype == bool or result_df[price_col].map(lambda v: isinstance(v,bool)).any():
        raise ValueError('bool价格拒绝')
    # 计算日收益率
    result_df['returns'] = result_df[price_col].pct_change()

    # 计算滚动波动率（标准差）
    result_df['volatility'] = result_df['returns'].rolling(window=window).std()

    # 保存波动率列名以便于其他函数引用
    vol_col = f'volatility_{window}d'
    result_df[vol_col] = result_df['volatility']

    # 计算波动率的历史分位数（使用较长的回溯期）
    # Expanding percentile (min 20 obs): rolling(window=len) on short
    # samples left every bar but the last NaN->0.5, hiding high vol.
    result_df['vol_percentile'] = result_df['volatility'].expanding(
        min_periods=20).apply(
        lambda x: pd.Series(x).rank(pct=True).iloc[-1]
    )  # warmup保持NaN未知,不填0.5冒充中性

    # 确定波动率状态
    # 1: 高波动率, 0: 正常波动率, -1: warmup未知(样本不足不判低风险)
    result_df['high_volatility'] = -1
    known = result_df['vol_percentile'].notna()
    result_df.loc[known, 'high_volatility'] = 0
    result_df.loc[result_df['vol_percentile'] >
                  high_vol_percentile, 'high_volatility'] = 1

    _mark_assessed(result_df, bool(result_df['vol_percentile'].notna().any()),
                   'warmup_unassessed')
    return _freshness_attrs(df, result_df)

def identify_trend_reversal(df, price_col='close', short_window=20, long_window=50, signal_threshold=0.02):
    """
    识别市场趋势反转点

    参数:
        df: DataFrame，含有价格数据
        price_col: str，价格列名
        short_window: int，短期移动平均线窗口
        long_window: int，长期移动平均线窗口
        signal_threshold: float，确认反转信号的阈值

    返回:
        DataFrame: 包含趋势反转信号的DataFrame
    """
    for _w in (short_window,long_window):
        if isinstance(_w,bool) or not isinstance(_w,int) or _w<=0:
            raise ValueError("short/long_window 须正整数")
    if not (0<short_window<long_window):
        raise ValueError("须 0<short_window<long_window")
    if isinstance(signal_threshold,bool) or not isinstance(signal_threshold,(int,float)) or not np.isfinite(signal_threshold) or signal_threshold<0:
        raise ValueError("signal_threshold 须有限非负")
    _guard_time_axis(df)
    result_df = df.copy()
    _guard_identity_price(result_df, price_col)
    if result_df[price_col].dtype == bool or result_df[price_col].map(lambda v: isinstance(v,bool)).any():
        raise ValueError('bool价格拒绝')
    _px=pd.to_numeric(result_df[price_col],errors='coerce')
    result_df[price_col]=_px.where((_px>0)&np.isfinite(_px))

    # 计算短期和长期移动平均线
    result_df['short_ma'] = result_df[price_col].rolling(
        window=short_window).mean()
    result_df['long_ma'] = result_df[price_col].rolling(
        window=long_window).mean()

    # 计算相对强度指标 (RSI)
    delta = result_df[price_col].diff()
    gain = delta.where(delta > 0, 0)
    loss = -delta.where(delta < 0, 0)
    avg_gain = gain.ewm(alpha=1.0/14, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0/14, adjust=False).mean()

    # 避免除零错误
    rs = avg_gain / avg_loss.replace(0, np.nan)
    result_df['rsi'] = 100 - (100 / (1 + rs))
    result_df.loc[(avg_gain == 0) & (avg_loss == 0), 'rsi'] = 50.0  # flat
    result_df.loc[(avg_gain > 0) & (avg_loss == 0), 'rsi'] = 100.0

    # 初始化趋势反转信号
    result_df['trend_reversal'] = 0  # 0: 无信号, 1: 看涨反转, -1: 看跌反转

    # 找出潜在的趋势反转点 (向量化)
    price_series = result_df[price_col]

    ma_cross_bull = (result_df['short_ma'].shift(1) <= result_df['long_ma'].shift(1)) & \
                    (result_df['short_ma'] > result_df['long_ma'])
    ma_cross_bear = (result_df['short_ma'].shift(1) >= result_df['long_ma'].shift(1)) & \
                    (result_df['short_ma'] < result_df['long_ma'])

    rsi_bull = (result_df['rsi'].shift(1) < 30) & (result_df['rsi'] > 30)
    rsi_bear = (result_df['rsi'].shift(1) > 70) & (result_df['rsi'] < 70)

    price_higher_low = (price_series > price_series.shift(1)) & \
                       (price_series.shift(1) > price_series.shift(2)) & \
                       (price_series.shift(2) > price_series.shift(3))
    price_lower_high = (price_series < price_series.shift(1)) & \
                       (price_series.shift(1) < price_series.shift(2)) & \
                       (price_series.shift(2) < price_series.shift(3))

    _sep=(result_df['short_ma']-result_df['long_ma']).abs()/result_df['long_ma'].abs()
    _confirm=_sep>=signal_threshold
    result_df.loc[(ma_cross_bull | rsi_bull) & price_higher_low & _confirm, 'trend_reversal'] = 1
    result_df.loc[(ma_cross_bear | rsi_bear) & price_lower_high & _confirm, 'trend_reversal'] = -1

    # Causal only: do NOT cancel signals using future returns (lookahead).
    # Confirmation, if needed, must use trailing data available at signal time.

    _mark_assessed(
        result_df,
        bool((result_df['long_ma'].notna()
              & result_df['rsi'].notna()).any()),
        'warmup_unassessed')
    return _freshness_attrs(df, result_df)

def plot_market_regimes(df, price_col='close', figsize=(15, 10)):
    """
    绘制市场状态和价格走势

    参数:
        df: DataFrame，包含价格和市场状态数据
        price_col: str，价格列名
        figsize: tuple，图形大小
    """
    if 'market_state' not in df.columns:
        logger.info("DataFrame中缺少'market_state'列，请先运行detect_market_regime函数")
        return
    import matplotlib.pyplot as plt
    plt.figure(figsize=figsize)

    # 创建三个子图
    fig, (ax1, ax2, ax3) = plt.subplots(3, 1, figsize=figsize, sharex=True,
                                        gridspec_kw={'height_ratios': [3, 1, 1]})

    # 绘制价格和移动平均线
    ax1.plot(df.index, df[price_col], label=price_col, color='blue')

    if 'ma_long' in df.columns:
        ax1.plot(df.index, df['ma_long'],
                 label='Long MA', color='orange', alpha=0.7)

    if 'short_ma' in df.columns and 'long_ma' in df.columns:
        ax1.plot(df.index, df['short_ma'],
                 label='Short MA', color='green', alpha=0.7)
        ax1.plot(df.index, df['long_ma'],
                 label='Long MA', color='red', alpha=0.7)

    # 标记牛市区域
    bull_periods = df[df['market_state'] == 1]
    for i in range(len(bull_periods)):
        if i == 0 or bull_periods.index[i] > bull_periods.index[i-1] + pd.Timedelta(days=1):
            start_idx = bull_periods.index[i]

            # 寻找这段牛市的结束
            j = i
            while j < len(bull_periods) - 1 and bull_periods.index[j+1] == bull_periods.index[j] + pd.Timedelta(days=1):
                j += 1

            end_idx = bull_periods.index[j]

            # 绘制牛市区域
            ax1.axvspan(start_idx, end_idx, alpha=0.2, color='green')

    # 标记熊市区域
    bear_periods = df[df['market_state'] == -1]
    for i in range(len(bear_periods)):
        if i == 0 or bear_periods.index[i] > bear_periods.index[i-1] + pd.Timedelta(days=1):
            start_idx = bear_periods.index[i]

            # 寻找这段熊市的结束
            j = i
            while j < len(bear_periods) - 1 and bear_periods.index[j+1] == bear_periods.index[j] + pd.Timedelta(days=1):
                j += 1

            end_idx = bear_periods.index[j]

            # 绘制熊市区域
            ax1.axvspan(start_idx, end_idx, alpha=0.2, color='red')

    # 标记趋势反转点
    if 'trend_reversal' in df.columns:
        bullish_reversals = df[df['trend_reversal'] == 1]
        bearish_reversals = df[df['trend_reversal'] == -1]

        ax1.scatter(bullish_reversals.index, bullish_reversals[price_col],
                    marker='^', color='lime', s=100, label='Bullish Reversal')
        ax1.scatter(bearish_reversals.index, bearish_reversals[price_col],
                    marker='v', color='darkred', s=100, label='Bearish Reversal')

    ax1.set_ylabel('Price')
    ax1.legend(loc='upper left')
    ax1.grid(True)

    # 绘制市场状态
    ax2.plot(df.index, df['market_state'],
             color='purple', label='Market State')
    ax2.axhline(y=0, color='gray', linestyle='--')
    ax2.set_ylabel('Market State\n(1=Bull, -1=Bear, 0=Sideways)')
    ax2.legend(loc='upper left')
    ax2.grid(True)

    # 绘制波动率
    if 'volatility' in df.columns and 'high_volatility' in df.columns:
        ax3.plot(df.index, df['volatility'],
                 color='orange', label='Volatility')

        high_vol_periods = df[df['high_volatility'] == 1]
        for i in range(len(high_vol_periods)):
            if i == 0 or high_vol_periods.index[i] > high_vol_periods.index[i-1] + pd.Timedelta(days=1):
                start_idx = high_vol_periods.index[i]

                # 寻找这段高波动率的结束
                j = i
                while j < len(high_vol_periods) - 1 and high_vol_periods.index[j+1] == high_vol_periods.index[j] + pd.Timedelta(days=1):
                    j += 1

                end_idx = high_vol_periods.index[j]

                # 绘制高波动率区域
                ax3.axvspan(start_idx, end_idx, alpha=0.2, color='orange')

        ax3.set_ylabel('Volatility')
        ax3.legend(loc='upper left')
        ax3.grid(True)

    plt.tight_layout()
    plt.xlabel('Date')
    plt.suptitle('Market Regimes, States and Volatility Analysis', fontsize=16)
    plt.subplots_adjust(top=0.95)

    plt.show()

    return plt.gcf()  # 返回图形对象以便保存
