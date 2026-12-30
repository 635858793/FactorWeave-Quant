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
    # 复制数据，避免修改原始数据
    result_df = df.copy()

    # 计算移动平均线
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
    _known = (result_df['ma_long'].notna() & result_df['price_dev'].notna()
              & result_df['slope'].notna()
              & np.isfinite(result_df[price_col].astype(float)))
    result_df['raw_market_state'] = np.where(_known, 0.0, np.nan)

    # 牛市条件：价格高于长期均线且斜率为正
    bull_condition = (result_df['price_dev'] > threshold) & (
        result_df['slope'] > 0)
    result_df.loc[bull_condition, 'raw_market_state'] = 1

    # 熊市条件：价格低于长期均线且斜率为负
    bear_condition = (result_df['price_dev'] < -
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

    return result_df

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
    # 复制数据
    result_df = df.copy()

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

    return result_df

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
    # 复制数据
    result_df = df.copy()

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

    result_df.loc[(ma_cross_bull | rsi_bull) & price_higher_low, 'trend_reversal'] = 1
    result_df.loc[(ma_cross_bear | rsi_bear) & price_lower_high, 'trend_reversal'] = -1

    # Causal only: do NOT cancel signals using future returns (lookahead).
    # Confirmation, if needed, must use trailing data available at signal time.

    return result_df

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
