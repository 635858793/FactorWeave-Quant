from loguru import logger
"""
数据预处理工具模块
统一处理K线数据的预处理逻辑，避免重复代码
"""

import pandas as pd
import numpy as np
from datetime import datetime
from functools import lru_cache
from typing import Optional, Union, Any

# 日志系统已迁移到Loguru
# 直接使用 logger.info(), logger.error() 等方法

def kdata_preprocess(df: Union[pd.DataFrame, Any], context: str = "分析") -> Optional[pd.DataFrame]:
    """
    K线数据预处理：检查并修正所有关键字段，统一处理datetime字段

    Args:
        df: 输入数据，可以是DataFrame或其他格式
        context: 处理上下文，用于日志记录

    Returns:
        pd.DataFrame: 预处理后的标准化DataFrame，如果处理失败返回None
    """
    # 使用全局logger

    # 如果不是DataFrame，尝试转换或直接返回
    if not isinstance(df, pd.DataFrame):
        if df is None:
            logger.warning(f"[{context}] 输入数据为None")
            return None

        # 尝试转换为DataFrame
        try:
            if hasattr(df, '__iter__') and not isinstance(df, str):
                df = pd.DataFrame(df)
            else:
                logger.warning(f"[{context}] 无法将输入数据转换为DataFrame")
                return None
        except Exception as e:
            logger.error(f"[{context}] 数据转换失败: {str(e)}")
            return None

    if df.empty:
        logger.warning(f"[{context}] 输入DataFrame为空")
        return df

    # 创建副本避免修改原数据
    df = df.copy()

    # 处理datetime字段
    has_datetime = False
    datetime_in_index = False

    # 检查datetime是否在索引中
    if isinstance(df.index, pd.DatetimeIndex):
        has_datetime = True
        datetime_in_index = True
    elif hasattr(df.index, 'name') and df.index.name in ['datetime', 'date', 'time']:
        try:
            df.index = pd.to_datetime(df.index)
            has_datetime = True
            datetime_in_index = True
        except Exception:
            pass

    # 检查datetime是否在列中
    datetime_cols = ['datetime', 'date', 'time', 'timestamp']
    datetime_col_name = None
    for col in datetime_cols:
        if col in df.columns:
            datetime_col_name = col
            has_datetime = True
            break

    # 如果datetime不存在，尝试推断或创建
    if not has_datetime:
        if len(df.index) > 0 and not isinstance(df.index, pd.RangeIndex):
            try:
                # 尝试将索引转换为datetime
                df.index = pd.to_datetime(df.index)
                has_datetime = True
                datetime_in_index = True
                logger.info(f"[{context}] 从索引推断datetime字段")
            except Exception:
                pass

        if not has_datetime:
            # Q24: never fabricate a 2023-01-01 calendar -- fake dates
            # silently corrupt every downstream return/alignment. The
            # caller must supply real dates.
            raise ValueError(
                f"[{context}] 缺少datetime/date列且索引非日期, "
                "拒绝编造默认日期序列")

    # 标准化datetime处理
    if datetime_col_name and not datetime_in_index:
        # datetime在列中，转换为datetime类型并设置为索引
        try:
            df[datetime_col_name] = pd.to_datetime(df[datetime_col_name])
            df = df.set_index(datetime_col_name)
            datetime_in_index = True
        except Exception as e:
            logger.warning(f"[{context}] datetime列转换失败: {str(e)}")
    elif datetime_in_index and 'datetime' not in df.columns:
        # datetime在索引中，复制到列中以保持兼容性
        df['datetime'] = df.index

    # 确保索引名称为datetime
    if datetime_in_index and df.index.name != 'datetime':
        df.index.name = 'datetime'

    # 检查和补全必要字段
    required_cols = ['open', 'high', 'low', 'close', 'volume']
    missing_cols = [col for col in required_cols if col not in df.columns]

    if missing_cols:
        logger.warning(f"[{context}] 缺少字段: {missing_cols}，自动补全")

        for col in missing_cols:
            if col == 'volume':
                # Q2: missing volume is UNKNOWN (NaN), not 0. Filling 0
                # fabricated a suspension / zero-trade bar. Downstream
                # must not judge suspension from a missing column.
                logger.warning(
                    f"[{context}] 缺少volume列, 置NaN(未知)而非0(假停牌)")
                df[col] = np.nan
            elif col in ['open', 'high', 'low']:
                # Only close-only bars can be represented honestly as
                # open=high=low=close; never fabricate a 1.0 price.
                if 'close' in df.columns:
                    df[col] = df['close']
                else:
                    raise ValueError(f"[{context}] 缺少全部价格字段，无法预处理")
            elif col == 'close':
                for price_col in ['open', 'high', 'low']:
                    if price_col in df.columns:
                        df[col] = df[price_col]
                        break
                else:
                    raise ValueError(f"[{context}] 缺少全部价格字段，无法预处理")

    # 数据类型转换和清洗
    numeric_cols = ['open', 'high', 'low', 'close', 'volume']
    for col in numeric_cols:
        if col in df.columns:
            # 转换为数值类型
            df[col] = pd.to_numeric(df[col], errors='coerce')

            # 检查异常值
            before_count = len(df)

            # 移除负值和NaN. Volume NaN = unknown (missing column /
            # missing print): keep the row, only negative volume is
            # corrupt. Price NaN/<=0 rows are dropped, but loudly (Q24).
            if col == 'volume':
                df = df[~(df[col] < 0)]
            else:  # 价格字段
                df = df[df[col].notna() & (df[col] > 0) & np.isfinite(df[col])]

            after_count = len(df)
            if after_count < before_count:
                logger.warning(
                    f"[{context}] 已删除{before_count-after_count}行"
                    f"{col}异常/缺失数据(非静默删行, 请核对数据源)")

    # 检查价格逻辑关系
    if all(col in df.columns for col in ['open', 'high', 'low', 'close']):
        # 修正价格逻辑错误：high应该是最高价，low应该是最低价
        df['high'] = df[['open', 'high', 'low', 'close']].max(axis=1)
        df['low'] = df[['open', 'high', 'low', 'close']].min(axis=1)

    # 最终检查
    if df.empty:
        logger.warning(f"[{context}] 数据预处理后为空")
        return df

    # R6: do not add code='' -- an empty code defeats the engines'
    # main-board default and silently zero-trades. Copy a real symbol
    # column when present; otherwise leave code absent (assumption is
    # labelled in the backtest result).
    if 'code' not in df.columns:
        for _alias in ('symbol', 'stock_code', 'ts_code'):
            if _alias in df.columns:
                df['code'] = df[_alias]
                break

    # 添加amount字段（如果不存在）
    if 'amount' not in df.columns and 'close' in df.columns and 'volume' in df.columns:
        df['amount'] = np.nan  # R4: 不编造 amount (volume 单位未知, 手/股差100倍)

    # Q1: panel data must dedup/sort by (symbol, date). Deduping on
    # date alone deleted every other stock sharing that date.
    _sym_col = next((c for c in ('symbol', 'code', 'stock_code', 'ts_code')
                     if c in df.columns and df[c].astype(str).str.strip()
                     .replace({'': None, 'nan': None, 'None': None})
                     .notna().any()), None)
    _is_panel = (_sym_col is not None
                 and df[_sym_col].nunique(dropna=True) > 1)
    if _is_panel and datetime_in_index:
        df = df.reset_index().sort_values(
            [_sym_col, 'datetime'], kind='mergesort').set_index('datetime')
    elif _is_panel and 'datetime' in df.columns:
        df = df.sort_values([_sym_col, 'datetime'], kind='mergesort')
    elif datetime_in_index:
        df = df.sort_index()
    elif 'datetime' in df.columns:
        df = df.sort_values('datetime')

    # 移除重复行: (symbol, date) for panels, date only for single name
    initial_len = len(df)
    if _is_panel and datetime_in_index:
        _dup = df.assign(_dt=df.index).duplicated(
            subset=[_sym_col, '_dt'], keep='last')
        df = df[~_dup.values]
    elif _is_panel and 'datetime' in df.columns:
        df = df.drop_duplicates(subset=[_sym_col, 'datetime'], keep='last')
    elif datetime_in_index:
        df = df[~df.index.duplicated(keep='last')]
    elif 'datetime' in df.columns:
        df = df.drop_duplicates(subset=['datetime'], keep='last')

    if len(df) < initial_len:
        logger.info(f"[{context}] 移除了{initial_len - len(df)}行重复数据")

    logger.debug(f"[{context}] 数据预处理完成，共{len(df)}行数据")
    return df

def validate_kdata(df: pd.DataFrame, context: str = "验证") -> bool:
    """
    验证K线数据的有效性

    Args:
        df: 待验证的DataFrame
        context: 验证上下文

    Returns:
        bool: 数据是否有效
    """
    # 使用全局logger

    if df is None or df.empty:
        logger.warning(f"[{context}] 数据为空")
        return False

    # 检查必要列
    required_columns = ['open', 'high', 'low', 'close']
    missing_columns = [
        col for col in required_columns if col not in df.columns]
    if missing_columns:
        logger.warning(f"[{context}] 缺少必要列: {missing_columns}")
        return False

    # 检查数据量
    if len(df) < 2:
        logger.warning(f"[{context}] 数据量不足，至少需要2行数据")
        return False

    # 检查价格数据有效性
    for col in required_columns:
        if df[col].isna().all():
            logger.warning(f"[{context}] {col}列全部为空")
            return False

        if (df[col] <= 0).any():
            logger.warning(f"[{context}] {col}列存在非正数值")
            return False

    logger.debug(f"[{context}] 数据验证通过")
    return True

@lru_cache(maxsize=256)
def standardize_stock_code(code: str) -> str:
    """
    标准化股票代码格式

    Args:
        code: 原始股票代码

    Returns:
        str: 标准化后的股票代码
    """
    if not code or not isinstance(code, str):
        return ''

    code = code.strip().upper()

    # 如果已经有市场前缀，直接返回
    if code.startswith(('SH', 'SZ', 'BJ', 'HK', 'US')):
        return code.lower()

    # 根据代码规则添加市场前缀
    if code.startswith('6'):
        return f'sh{code}'
    elif code.startswith(('0', '3')):
        return f'sz{code}'
    elif code.startswith('8') or code.startswith('43') or code.startswith('9'):
        return f'bj{code}'
    else:
        # 默认深圳市场
        return f'sz{code}'

def calculate_basic_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """
    计算基础技术指标

    Args:
        df: K线数据DataFrame

    Returns:
        pd.DataFrame: 包含基础指标的DataFrame
    """
    if df is None or df.empty:
        return df

    df = df.copy()

    try:
        # 移动平均线
        for period in [5, 10, 20, 60]:
            df[f'ma{period}'] = df['close'].rolling(window=period).mean()

        # RSI: single-source Wilder implementation (flat -> 50, warmup NaN)
        from core.indicators.indicators_algorithm import calc_rsi
        df['rsi'] = calc_rsi(df['close'], 14)

        # MACD: adjust=False single-source convention + warmup mask
        ema12 = df['close'].ewm(span=12, adjust=False).mean()
        ema26 = df['close'].ewm(span=26, adjust=False).mean()
        df['macd'] = ema12 - ema26
        df['macd_signal'] = df['macd'].ewm(span=9, adjust=False).mean()
        df['macd_hist'] = df['macd'] - df['macd_signal']
        if len(df) > 33:
            df.iloc[:33, df.columns.get_indexer(
                ['macd', 'macd_signal', 'macd_hist'])] = np.nan
        else:
            df[['macd', 'macd_signal', 'macd_hist']] = np.nan

        # 布林带
        ma20 = df['close'].rolling(window=20).mean()
        std20 = df['close'].rolling(window=20).std()
        df['boll_upper'] = ma20 + 2 * std20
        df['boll_lower'] = ma20 - 2 * std20
        df['boll_mid'] = ma20

    except Exception as e:
        # 使用全局logger
        logger.error(f"计算基础指标失败: {str(e)}")

    return df

# 向后兼容的函数别名
def _kdata_preprocess(df, context="分析"):
    """向后兼容的函数别名"""
    return kdata_preprocess(df, context)
