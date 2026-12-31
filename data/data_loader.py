"""
Data Loader Module

This module provides functionality for loading and managing data.
"""

import numpy as np
import pandas as pd
from typing import Optional, Dict, Any, List
from functools import lru_cache
import time
from concurrent.futures import ThreadPoolExecutor
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta

try:
    from loguru import logger
except ImportError:  # headless import must not require loguru
    import logging
    logger = logging.getLogger(__name__)

@dataclass
class DataValidationResult:
    """数据验证结果"""
    is_valid: bool
    errors: List[str]
    warnings: List[str]

class DataLoadError(Exception):
    """数据加载错误"""
    pass

class DataSourceValidator:
    """数据源验证器 - 预防重复字符串生成"""
    
    @staticmethod
    def validate_and_clean_data(df: pd.DataFrame, context: str = "") -> pd.DataFrame:
        """验证和清理数据源数据"""
        logger.info(f"{context}开始数据源验证...")
        
        # 增强的重复字符串检测 - 更严格的检查
        repeat_strings = DataSourceValidator._detect_repeat_strings(df)
        if repeat_strings:
            logger.warning(f"{context}检测到重复字符串: {repeat_strings}")
            df = DataSourceValidator._clean_repeat_strings(df, context)
            
            # 再次验证确保清理成功
            remaining_strings = DataSourceValidator._detect_repeat_strings(df)
            if remaining_strings:
                logger.error(f"{context}重复字符串清理失败，仍存在: {remaining_strings}")
                # 强制转换为数值类型
                df = DataSourceValidator._force_numeric_conversion(df, context)
        
        # 验证数据格式
        df = DataSourceValidator._validate_data_format(df, context)
        
        # 数据去重
        df = DataSourceValidator._remove_duplicates(df, context)
        
        # 额外的字符串安全检查 - 特别针对'000158'等问题
        df = DataSourceValidator._check_specific_problematic_strings(df, context)
        
        return df
    
    @staticmethod
    def _detect_repeat_strings(df: pd.DataFrame) -> List[str]:
        """检测重复字符串"""
        repeat_strings = []
        for col in df.columns:
            if df[col].dtype == 'object':
                for value in df[col].unique():
                    str_val = str(value)
                    if len(str_val) > 10 and DataSourceValidator._is_repeat_pattern(str_val):
                        repeat_strings.append(str_val)
        return repeat_strings
    
    @staticmethod
    def _is_repeat_pattern(value: str) -> bool:
        """检查是否为重复模式"""
        for i in range(1, min(len(value), 20)):
            unit = value[:i]
            if len(value) % len(unit) == 0:
                repeated = unit * (len(value) // len(unit))
                if value == repeated:
                    return True
        return False
    
    @staticmethod
    def _clean_repeat_strings(df: pd.DataFrame, context: str) -> pd.DataFrame:
        """清理重复字符串"""
        cleaned_df = df.copy()
        cleaned_count = 0
        
        for col in cleaned_df.columns:
            if cleaned_df[col].dtype == 'object':
                repeat_mask = cleaned_df[col].astype(str).apply(
                    lambda x: DataSourceValidator._is_repeat_pattern(x) if len(str(x)) > 10 else False
                )
                if repeat_mask.any():
                    cleaned_count += repeat_mask.sum()
                    cleaned_df.loc[repeat_mask, col] = np.nan
                    logger.warning(f"{context}列{col}清理了{repeat_mask.sum()}个重复字符串")
        
        logger.info(f"{context}数据源验证完成: 共清理{cleaned_count}个重复字符串")
        return cleaned_df
    
    @staticmethod
    def _validate_data_format(df: pd.DataFrame, context: str) -> pd.DataFrame:
        """验证数据格式(不改调用方)"""
        df=df.copy()
        numeric_columns = ['open', 'high', 'low', 'close', 'volume']
        for col in numeric_columns:
            if col in df.columns:
                if df[col].dtype == 'object':
                    # 尝试转换为数值
                    df[col] = pd.to_numeric(df[col], errors='coerce')
                    logger.debug(f"{context}列{col}已转换为数值类型")
        
        return df
    
    @staticmethod
    def _remove_duplicates(df: pd.DataFrame, context: str) -> pd.DataFrame:
        """去除重复数据"""
        original_count = len(df)
        df = df.drop_duplicates()
        removed_count = original_count - len(df)
        
        if removed_count > 0:
            logger.info(f"{context}去除了{removed_count}个重复行")
        
        return df
    
    @staticmethod
    def _check_specific_problematic_strings(df: pd.DataFrame, context: str) -> pd.DataFrame:
        """检查并修复已知的特定问题字符串（如'000158'等）"""
        try:
            cleaned_df = df.copy()
            problem_strings = ['000158', '000001', '000002', '600000', '600036', '000858', '000725']
            
            # 检查所有字符串列
            for col in cleaned_df.columns:
                if cleaned_df[col].dtype == 'object':
                    # 检查是否包含已知问题字符串的重复模式
                    for problem_str in problem_strings:
                        # 构建重复模式
                        repeat_patterns = [problem_str * i for i in range(2, 11)]  # 2倍到10倍重复
                        
                        # 检查并修复这些模式
                        for pattern in repeat_patterns:
                            mask = cleaned_df[col].astype(str) == pattern
                            if mask.any():
                                cleaned_df.loc[mask, col] = np.nan
                                logger.warning(f"{context}列{col}检测并修复了重复字符串: {problem_str}*{len(pattern)//len(problem_str)}")
            
            return cleaned_df
            
        except Exception as e:
            logger.error(f"{context}检查问题字符串失败: {str(e)}")
            return df
    
    @staticmethod
    def _force_numeric_conversion(df: pd.DataFrame, context: str) -> pd.DataFrame:
        """强制将数据转换为数值类型，处理无法转换的值"""
        try:
            cleaned_df = df.copy()
            numeric_columns = ['open', 'high', 'low', 'close', 'volume', 'amount']
            
            for col in numeric_columns:
                if col in cleaned_df.columns:
                    # 尝试直接转换为数值
                    cleaned_df[col] = pd.to_numeric(cleaned_df[col], errors='coerce')
                    logger.debug(f"{context}列{col}已强制转换为数值类型")
            
            return cleaned_df
            
        except Exception as e:
            logger.error(f"{context}强制数值转换失败: {str(e)}")
            return df

def _get_data_cache():
    """获取数据缓存实例（延迟加载）"""
    try:
        from core.services.unified_cache_provider import get_unified_cache_provider
        provider = get_unified_cache_provider()
        return provider.get_cache_service()
    except ImportError:
        return None

data_cache = _get_data_cache()

def retry_on_failure(max_retries: int = 3, delay_seconds: int = 1):
    """重试装饰器"""
    def decorator(func):
        def wrapper(*args, **kwargs):
            if not isinstance(max_retries, int) or isinstance(max_retries, bool) or max_retries <= 0:
                raise ValueError(f"max_retries须正整数: {max_retries!r}")
            for attempt in range(max_retries):
                try:
                    return func(*args, **kwargs)
                except Exception as e:
                    if isinstance(e, (ValueError, TypeError, KeyError)) or attempt == max_retries - 1:
                        logger.error(f"函数 {func.__name__} 执行失败: {str(e)}")
                        raise
                    logger.warning(
                        f"函数 {func.__name__} 第 {attempt + 1} 次尝试失败，将重试")
                    time.sleep(delay_seconds * (attempt + 1))
            return None
        return wrapper
    return decorator

@retry_on_failure(max_retries=3)
def fetch_fundamental_data(stock, use_cache: bool = True) -> pd.DataFrame:
    """
    获取基本面数据

    参数:
        stock: 股票对象
        use_cache: 是否使用缓存

    返回:
        DataFrame: 包含基本面数据的DataFrame
    """
    try:
        from core.bool_parsing import strict_bool as _sb; use_cache=_sb(use_cache)
        _mkt = getattr(stock, 'market', None) or getattr(stock, 'exchange', None)
        cache_key = f"fundamental_{_mkt}_{stock.code}" if _mkt else None  # 市场未知不共享缓存防串号
        if use_cache and data_cache and cache_key:
            cached_data = data_cache.get(cache_key, namespace="data_loader")
            if cached_data is not None:
                _v=validate_fundamental_data(cached_data.copy() if hasattr(cached_data,'copy') else cached_data)
                if _v.is_valid: return cached_data.copy()
                logger.warning(f"基本面缓存毒化丢弃: {_v.errors}")

        # DEPRECATED: 不再注入模拟基本面数据（模拟数据会干扰真实场景）。
        # 改调真实 akshare 数据源；真实数据不可用时由下方校验显式报错。
        df = fetch_fundamental_data_akshare(stock.code, use_cache=False)
        if df.empty:
            raise DataLoadError(f"真实基本面数据源不可用（akshare 无返回），请检查数据源配置: {stock.code}")

        # 列名兼容：akshare 返回 net_profit，验证器需要 net_income
        if 'net_profit' in df.columns and 'net_income' not in df.columns:
            df['net_income'] = df['net_profit']
        
        # 使用数据源验证器预防重复字符串
        df = DataSourceValidator.validate_and_clean_data(df, "基本面数据")

        # 验证数据
        validation = validate_fundamental_data(df)
        if not validation.is_valid:
            raise DataLoadError(f"基本面数据验证失败: {validation.errors}")

        df = handle_outliers(df)

        if use_cache and data_cache and cache_key:
            from datetime import timedelta
            data_cache.set(cache_key, df.copy(), namespace="data_loader", ttl=timedelta(minutes=30))

        return df.copy()  # 调用方改df不污染缓存

    except Exception as e:
        logger.error(f"获取基本面数据失败: {str(e)}")
        raise DataLoadError(f"获取基本面数据失败: {str(e)}")

def validate_fundamental_data(df: pd.DataFrame) -> DataValidationResult:
    """验证基本面数据"""
    errors = []; warnings = []
    if df is None or len(df) == 0:
        return DataValidationResult(is_valid=False, errors=['基本面数据为空'], warnings=[])

    # 检查必需的列
    required_columns = ['revenue', 'net_income', 'assets', 'liabilities']
    missing_columns = [
        col for col in required_columns if col not in df.columns]
    if missing_columns:
        errors.append(f"缺少必需的列: {', '.join(missing_columns)}")

    # 检查数据类型:只查核心列,report_period/pit_known等元数据列白名单放行
    for col in required_columns:
        if col in df.columns and not np.issubdtype(df[col].dtype, np.number):
            errors.append(f"列 {col} 不是数值类型")

    null_cols = df.columns[df.isnull().any()].tolist()
    if null_cols:
        warnings.append(f"以下列包含空值: {', '.join(null_cols)}")
    for col in required_columns:
        if col in df.columns:
            _v=pd.to_numeric(df[col],errors='coerce')
            if not np.isfinite(_v).all(): errors.append(f"核心列 {col} 含NaN/Inf")

    # 检查负值
    for col in ['revenue', 'assets']:
        if col in df.columns and (df[col] < 0).any():
            errors.append(f"列 {col} 包含负值")
    if 'assets' in df.columns and len(df) and not (df['assets'] > 0).all():
        errors.append('assets须>0,全零行非真实基本面')
    if 'report_period' in df.columns:
        _rp = pd.to_datetime(df['report_period'], errors='coerce')
        if (_rp > pd.Timestamp.now()).any():
            errors.append('report_period含未来日期')

    return DataValidationResult(
        is_valid=len(errors) == 0,
        errors=errors,
        warnings=warnings
    )

def handle_outliers(df: pd.DataFrame, method: str = 'zscore', threshold: float = 3.0) -> pd.DataFrame:
    """
    处理异常值

    参数:
        df: 输入数据
        method: 异常值检测方法 ('zscore' 或 'iqr')
        threshold: 异常值阈值
    """
    if method not in ('zscore','iqr'): raise ValueError(f'未知异常处理方法: {method}')
    import math as _m
    if isinstance(threshold,bool) or not isinstance(threshold,(int,float)) or not _m.isfinite(threshold) or threshold<=0: raise ValueError('threshold须有限正数')
    df_clean = df.copy(); _replaced=0
    for col in df.select_dtypes(include=[np.number]).columns:
        if col in ('open', 'high', 'low', 'close', 'volume'):
            # Full-sample median replacement rewrites real prices (and
            # leaks the future). Price outliers are a validation issue,
            # not something to silently overwrite.
            continue
        # 因果expanding统计(shift1):全样本统计让未来决定历史特征
        _hist = df[col].expanding(min_periods=5)
        if method == 'zscore':
            _m, _sd = _hist.mean().shift(1), _hist.std().shift(1)
            mask = (_sd>0) & ((df[col]-_m).abs() > threshold*_sd)
            _repl = _m
        else:
            Q1, Q3 = _hist.quantile(0.25).shift(1), _hist.quantile(0.75).shift(1)
            IQR = Q3-Q1
            mask = (IQR>0) & ((df[col] < Q1-threshold*IQR) | (df[col] > Q3+threshold*IQR))
            _repl = _hist.median().shift(1)
        mask = mask.fillna(False)
        if mask.any():
            logger.warning(f"列 {col} 发现 {mask.sum()} 个异常值")
            _replaced+=int(mask.sum())
            df_clean.loc[mask, col] = _repl[mask]
    df_clean.attrs=dict(getattr(df,'attrs',{}) or {})
    df_clean.attrs['outlier_replaced']=_replaced; df_clean.attrs['outlier_method']=method
    if _replaced: df_clean.attrs['degraded']=True
    return df_clean

@retry_on_failure(max_retries=3)
def fetch_macroeconomic_data(use_cache: bool = True) -> pd.DataFrame:
    """获取宏观经济数据"""
    try:
        # 已下线模拟宏观:旧缓存不得绕过下线复活,先抛错不查缓存
        # DEPRECATED: 已移除模拟宏观经济数据注入（模拟数据会干扰真实场景）。
        # 请接入真实宏观经济数据源（如 akshare 宏观接口）后恢复本函数。
        raise NotImplementedError(
            "已移除模拟宏观经济数据，请接入真实宏观经济数据源（如 akshare 宏观接口）"
        )
        
        df = DataSourceValidator.validate_and_clean_data(df, "宏观经济数据")

        validation = validate_macroeconomic_data(df)
        if not validation.is_valid:
            raise DataLoadError(f"宏观经济数据验证失败: {validation.errors}")

        df = handle_outliers(df)

        if use_cache and data_cache:
            from datetime import timedelta
            data_cache.set(cache_key, df, namespace="data_loader", ttl=timedelta(minutes=30))

        return df

    except Exception as e:
        logger.error(f"获取宏观经济数据失败: {str(e)}")
        raise DataLoadError(f"获取宏观经济数据失败: {str(e)}")

def validate_macroeconomic_data(df: pd.DataFrame) -> DataValidationResult:
    """验证宏观经济数据"""
    errors = []
    warnings = []

    # 检查必需的列
    required_columns = ['gdp_growth', 'inflation',
                        'unemployment', 'interest_rate']
    missing_columns = [
        col for col in required_columns if col not in df.columns]
    if missing_columns:
        errors.append(f"缺少必需的列: {', '.join(missing_columns)}")

    # 检查数据类型
    for col in df.columns:
        if not np.issubdtype(df[col].dtype, np.number):
            errors.append(f"列 {col} 不是数值类型")

    # 检查数据范围
    if 'inflation' in df.columns and ((df['inflation'] < -10) | (df['inflation'] > 30)).any():
        warnings.append("通货膨胀率超出正常范围")

    if 'unemployment' in df.columns and ((df['unemployment'] < 0) | (df['unemployment'] > 50)).any():
        warnings.append("失业率超出正常范围")

    return DataValidationResult(
        is_valid=len(errors) == 0,
        errors=errors,
        warnings=warnings
    )

def integrate_multiple_data_sources(df_kdata: pd.DataFrame,
                                    fundamental_data: pd.DataFrame,
                                    macroeconomic_data: pd.DataFrame,
                                    sentiment_data: Optional[pd.DataFrame] = None,
                                    chunk_size: int = 1000) -> pd.DataFrame:
    """
    整合多源数据

    参数:
        df_kdata: K线数据
        fundamental_data: 基本面数据
        macroeconomic_data: 宏观经济数据
        sentiment_data: 市场情绪数据
        chunk_size: 数据分块大小
    """
    if isinstance(chunk_size, bool) or not isinstance(chunk_size, int) or chunk_size <= 0:
        raise ValueError(f"chunk_size须正整数: {chunk_size!r}")
    try:
        # 验证输入数据
        if df_kdata.empty:
            raise ValueError("K线数据为空")

        # 确保索引为日期类型
        if not isinstance(df_kdata.index, pd.DatetimeIndex):
            if 'date' in df_kdata.columns:
                df_kdata = df_kdata.set_index('date')
            else:
                raise ValueError("K线数据缺少日期索引")
        
        # 使用数据源验证器对K线数据进行验证和清理
        df_kdata = DataSourceValidator.validate_and_clean_data(df_kdata, "K线数据整合")

        # 使用线程池处理数据对齐
        with ThreadPoolExecutor() as executor:
            # 提交数据对齐任务
            # PIT lags: quarterly reports disclose up to ~1 month after
            # period end (annual ~4 months); monthly macro ~2 weeks.
            fundamental_future = executor.submit(
                align_and_process_data, fundamental_data, 'D', 'ffill', 45)
            macro_future = executor.submit(
                align_and_process_data, macroeconomic_data, 'D', 'ffill', 15)
            sentiment_future = executor.submit(
                align_and_process_data, sentiment_data, 'D', 'ffill')

            # 获取结果
            aligned_fundamental = fundamental_future.result()
            aligned_macro = macro_future.result()
            aligned_sentiment = sentiment_future.result()

        # 分块处理数据合并
        result_chunks = []
        for i in range(0, len(df_kdata), chunk_size):
            chunk = df_kdata.iloc[i:i+chunk_size].copy()

            # 合并基本面数据
            if aligned_fundamental is not None:
                # 使用数据源验证器验证和清理基本面数据
                aligned_fundamental = DataSourceValidator.validate_and_clean_data(aligned_fundamental, "基本面数据整合")
                chunk = merge_chunk_data(chunk, aligned_fundamental, 'fund_')

            # 合并宏观数据
            if aligned_macro is not None:
                # 使用数据源验证器验证和清理宏观数据
                aligned_macro = DataSourceValidator.validate_and_clean_data(aligned_macro, "宏观数据整合")
                chunk = merge_chunk_data(chunk, aligned_macro, 'macro_')

            # 合并情绪数据
            if aligned_sentiment is not None:
                # 使用数据源验证器验证和清理情绪数据
                aligned_sentiment = DataSourceValidator.validate_and_clean_data(aligned_sentiment, "情绪数据整合")
                chunk = merge_chunk_data(chunk, aligned_sentiment, 'sent_')

            result_chunks.append(chunk)

        # 合并所有分块
        result_df = pd.concat(result_chunks)

        # 处理缺失值
        result_df = handle_missing_data(result_df)
        _missing = [name for name, _d in (('fundamental', fundamental_data),
                    ('macroeconomic', macroeconomic_data), ('sentiment', sentiment_data))
                    if _d is None or (hasattr(_d, 'empty') and _d.empty)]
        result_df.attrs = dict(getattr(result_df, 'attrs', {}) or {})
        if _missing:
            result_df.attrs['missing_sources'] = _missing
            result_df.attrs['degraded'] = True

        return result_df

    except Exception as e:
        logger.error(f"整合数据失败: {str(e)}")
        raise DataLoadError(f"整合数据失败: {str(e)}")

def merge_chunk_data(chunk: pd.DataFrame, data: pd.DataFrame, prefix: str) -> pd.DataFrame:
    """合并数据块"""
    # 只保留chunk日期范围内的数据
    filtered_data = data.loc[data.index.isin(chunk.index)]

    # 添加前缀并合并
    filtered_data = filtered_data.add_prefix(prefix)
    return chunk.join(filtered_data, how='left')

def handle_missing_data(df: pd.DataFrame) -> pd.DataFrame:
    """处理缺失值"""
    # 记录缺失值情况
    missing_stats = df.isnull().sum()
    if missing_stats.any():
        logger.warning("发现缺失值:\n" + str(missing_stats[missing_stats > 0]))

    # 对不同类型的列使用不同的填充方法
    numeric_cols = df.select_dtypes(include=[np.number]).columns
    categorical_cols = df.select_dtypes(include=['object', 'category']).columns

    # Causal fill only. Linear interpolation uses the NEXT bar (lookahead
    # in any backtest) and 0-fill fabricates prices; both removed.
    # Leading NaNs stay NaN. 价格列不填,防陈旧价冒充真实close。
    df = df.copy()
    _price_cols = {'open', 'high', 'low', 'close', 'volume'}
    _num_fill = [c for c in numeric_cols if c not in _price_cols]
    _filled = int(df[_num_fill].isna().sum().sum()) if _num_fill else 0
    if _num_fill:
        df[_num_fill] = df[_num_fill].ffill(limit=5)  # 陈旧值不无限冒充当前
    df[categorical_cols] = df[categorical_cols].ffill(limit=5)
    df.attrs = dict(getattr(df, 'attrs', {}) or {})
    df.attrs['filled_cells'] = _filled
    if _filled:
        df.attrs['degraded'] = True
    return df

@lru_cache(maxsize=100)
def _load_stock_data_cached(file_path: str, _mtime_ns: int, _size: int) -> pd.DataFrame:
    """
    加载股票数据（使用缓存）

    参数:
        file_path: 数据文件路径
    """
    try:
        df = pd.read_csv(file_path, parse_dates=['date'], index_col='date')

        # 验证数据
        validation = validate_stock_data(df)
        if not validation.is_valid:
            raise DataLoadError(f"股票数据验证失败: {validation.errors}")

        # 处理异常值
        df = handle_outliers(df)

        return df

    except Exception as e:
        logger.error(f"加载股票数据失败: {str(e)}")
        raise DataLoadError(f"加载股票数据失败: {str(e)}")

def load_stock_data(file_path: str) -> pd.DataFrame:
    import os as _os
    _st = _os.stat(file_path)
    return _load_stock_data_cached(file_path, _st.st_mtime_ns, _st.st_size).copy()

def validate_stock_data(df: pd.DataFrame) -> DataValidationResult:
    """验证股票数据"""
    errors = []; warnings = []
    if df is None or len(df) == 0:
        return DataValidationResult(is_valid=False, errors=['股票数据为空'], warnings=[])

    # 检查必需的列
    required_columns = ['open', 'high', 'low', 'close', 'volume']
    missing_columns = [
        col for col in required_columns if col not in df.columns]
    if missing_columns:
        errors.append(f"缺少必需的列: {', '.join(missing_columns)}")

    # 检查数据类型
    for col in required_columns:
        if col in df.columns and not np.issubdtype(df[col].dtype, np.number):
            errors.append(f"列 {col} 不是数值类型")

    for col in required_columns:
        if col in df.columns:
            _v=pd.to_numeric(df[col],errors='coerce')
            if not np.isfinite(_v).all(): errors.append(f"{col}含NaN/Inf")
            elif col!='volume' and (_v<=0).any(): errors.append(f"{col}含非正价")
    if df.index.has_duplicates: errors.append('索引重复')
    if not df.index.is_monotonic_increasing: errors.append('索引乱序')
    try:
        _idx=pd.to_datetime(df.index,errors='coerce')
        if _idx.notna().any():
            _tz = getattr(_idx, 'tz', None)
            _now = pd.Timestamp.now(tz=_tz) if _tz is not None else pd.Timestamp.now()
            if (_idx>_now+pd.Timedelta(days=1)).any(): errors.append('索引含未来日期')
    except Exception as _e:
        errors.append(f'未来日期检查失败未评估:{_e}')
    if 'close' in df.columns:
        if (df['close'] <= 0).any():
            errors.append("收盘价包含无效值")

    if 'volume' in df.columns:
        if (df['volume'] < 0).any():
            errors.append("成交量包含负值")

    # 检查OHLC关系
    if all(col in df.columns for col in ['open', 'high', 'low', 'close']):
        if (pd.to_numeric(df['high'],errors='coerce') < pd.to_numeric(df['low'],errors='coerce')).any():
            errors.append("最高价小于最低价")
        if ((pd.to_numeric(df['high'],errors='coerce') < pd.to_numeric(df['open'],errors='coerce')) | (pd.to_numeric(df['high'],errors='coerce') < pd.to_numeric(df['close'],errors='coerce'))).any():
            errors.append("最高价小于开盘价或收盘价")
        if ((pd.to_numeric(df['low'],errors='coerce') > pd.to_numeric(df['open'],errors='coerce')) | (pd.to_numeric(df['low'],errors='coerce') > pd.to_numeric(df['close'],errors='coerce'))).any():
            errors.append("最低价大于开盘价或收盘价")

    return DataValidationResult(
        is_valid=len(errors) == 0,
        errors=errors,
        warnings=warnings
    )

def align_and_process_data(kdata, freq='D', method='ffill',
                           availability_lag_days: int = 0):
    """Align lower-frequency data onto a daily grid, point-in-time.

    ``availability_lag_days`` shifts each observation's effective date:
    a Q1 report (period end Mar 31) is only public weeks later, so using
    it from Apr 1 leaks. Callers aligning fundamentals should pass a lag
    covering the disclosure window (e.g. 45d quarterly, 15d monthly
    macro); default 0 preserves the old behaviour for already-PIT data.
    """
    if kdata is None or kdata.empty:
        return None
    # 迭代112: 负lag制造未来泄漏/未知method静默/无界日网格全拒绝
    if isinstance(availability_lag_days,bool) or not isinstance(availability_lag_days,int) or not 0<=availability_lag_days<=3650:
        raise ValueError('availability_lag_days须0..3650整数')
    if method not in ('ffill','none'):
        raise ValueError(f'未知对齐method拒绝静默不填充: {method}')
    if freq != 'D':
        raise ValueError(f'仅支持日网格freq=D,拒绝忽略参数: {freq}')
    data = kdata.sort_index()
    if availability_lag_days:
        data = data.copy()
        data.index = data.index + pd.Timedelta(days=availability_lag_days)
    if (data.index.max()-data.index.min()).days > 36500:
        raise ValueError('对齐跨度超100年拒绝物化无界日网格')
    daily = pd.date_range(start=data.index.min(), end=data.index.max(),
                          freq='D')
    # ffill only: value known on day t comes from observations effective
    # on/before t. (reindex(method=...) + resample had the same effect
    # but hid the PIT question entirely.)
    return data.reindex(daily, method='ffill') if method == 'ffill' \
        else data.reindex(daily)

@retry_on_failure(max_retries=3)
def fetch_fundamental_data_akshare(stock_code: str, use_cache: bool = True) -> pd.DataFrame:
    """
    获取真实财务数据，自动适配akshare接口，并标准化字段。
    返回DataFrame，字段名为：revenue、net_profit、roe、assets、liabilities、profit_margin、debt_to_equity、operating_cash_flow、equity、revenue_yoy。
    """
    try:
        import akshare as ak
        # 优先用stock_financial_abstract
        _got=False
        if hasattr(ak, 'stock_financial_abstract'):
            df = ak.stock_financial_abstract(symbol=stock_code)
            if df is not None and not df.empty:
                _got=True
                # 字段映射
                mapping = {
                    '营业总收入': 'revenue',
                    '净利润': 'net_profit',
                    '净资产收益率ROE': 'roe',
                    '资产总计': 'assets',
                    '负债合计': 'liabilities',
                    '销售净利率': 'profit_margin',
                    '资产负债率': 'debt_to_equity',
                    '经营活动产生的现金流量净额': 'operating_cash_flow',
                    '归属于母公司股东权益合计': 'equity',
                    '营业总收入同比增长': 'revenue_yoy',
                }
                # 按报告期排序取最新,无日期列才退回首行并标PIT未知
                _dc0 = next((c for c in ('日期','报告期','REPORT_DATE','date') if c in df.columns), None)
                if _dc0:
                    _dates = pd.to_datetime(df[_dc0], errors='coerce')
                    if _dates.notna().any():
                        # 迭代125: 滤NaT/未来报告期再取最新,防无日期行截胡
                        _df2 = df.assign(_rd=_dates)
                        _df2 = _df2[_df2['_rd'].notna() & (_df2['_rd'] <= pd.Timestamp.now())]
                        if _df2.empty:
                            raise ValueError('基本面报告期全为未来/NaT,无有效历史报告')
                        df = _df2.sort_values('_rd')
                row = df.iloc[-1]
                result = {v: row.get(k) for k, v in mapping.items()}
                # PIT标记(迭代102): 报告期取日期列,无则明示未知不冒充
                _period = None
                for _dc in ('日期', '报告期', 'REPORT_DATE', 'date'):
                    if _dc in df.columns:
                        _pv = row.get(_dc)
                        _pd = pd.to_datetime(_pv, errors='coerce')
                        _period = None if pd.isna(_pd) else str(_pd.date())
                        break
                result['report_period'] = _period
                result['report_period_known'] = _period is not None
                result['announcement_date'] = None
                result['pit_known'] = False  # 无公告日口径,报告期末!=可知日
                _core = ('revenue', 'net_profit', 'assets', 'liabilities', 'equity')
                import math as _m
                for c in _core:
                    try: result[c]=float(result[c])
                    except Exception: raise ValueError('fundamental core fields missing, refuse zero-fill')
                    if not _m.isfinite(result[c]): raise ValueError('fundamental core nonfinite')
                if not (float(result['assets']) > 0):
                    raise ValueError('fundamental assets<=0, refuse fabricated row')
                return pd.DataFrame([result])
        if not _got and hasattr(ak, 'stock_financial_analysis_indicator'):
            df = ak.stock_financial_analysis_indicator(symbol=stock_code)
            if df is not None and not df.empty:
                _dc1 = next((c for c in ('日期','报告期','REPORT_DATE','date') if c in df.columns), None)
                if _dc1:
                    _d1 = pd.to_datetime(df[_dc1], errors='coerce')
                    _df3 = df.assign(_rd=_d1)
                    _df3 = _df3[_df3['_rd'].notna() & (_df3['_rd'] <= pd.Timestamp.now())]
                    if _df3.empty:
                        raise ValueError('基本面报告期全为未来/NaT,无有效历史报告')
                    df = _df3.sort_values('_rd')
                    row = df.iloc[-1]
                else:
                    row = df.iloc[0]
                result = {k: row.get(k) for k in df.columns if k != '_rd'}
                result['report_period'] = str(row.get('_rd').date()) if _dc1 and pd.notna(row.get('_rd')) else None
                result['announcement_date'] = None
                result['pit_known'] = False
                result['degraded'] = 'fundamental_fallback_no_pit'
                return pd.DataFrame([result])
        if not _got:
            raise ImportError("当前akshare版本不支持主流A股财报接口或返空，请升级akshare >= 1.11.0")
    except Exception as e:
        logger.info(f"akshare获取财务数据失败: {str(e)}")
        _empty_df = pd.DataFrame(); _empty_df.attrs['error'] = str(e); return _empty_df

def generate_quality_report(df: pd.DataFrame, context: str = "数据质量") -> Dict[str, Any]:
    """
    生成数据质量报告，统计缺失、异常、分布、评分等，便于导出和UI展示。
    参数：
        df: 输入DataFrame
        context: 场景说明
    返回：
        dict: 结构化报告
    """
    report = {
        'context': context,
        'shape': df.shape,
        'columns': list(df.columns),
        'missing_fields': {},
        'empty_ratio': {},
        'anomaly_stats': {},
        'type_errors': {},
        'price_relation_errors': [],
        'logic_errors': [],
        'preprocess_fixes': [],
        'field_distributions': {},
        'quality_score': 100,
        'warnings': [],
        'errors': []
    }
    # 缺失字段统计
    required_cols = ['open', 'high', 'low', 'close', 'volume']
    for col in required_cols:
        if col not in df.columns:
            report['missing_fields'][col] = '缺失'
            report['quality_score'] -= 10
    # 空值分布
    for col in df.columns:
        null_count = df[col].isnull().sum()
        ratio = null_count / len(df) if len(df) > 0 else 0
        if null_count > 0:
            report['empty_ratio'][col] = {
                'count': int(null_count), 'ratio': float(ratio)}
            report['quality_score'] -= min(5, int(ratio*100))
    # 异常值统计
    for col in df.select_dtypes(include=[np.number]).columns:
        negatives = (df[col] < 0).sum()
        extreme = ((df[col] > df[col].mean() + 5*df[col].std())
                   | (df[col] < df[col].mean() - 5*df[col].std())).sum()
        if negatives > 0 or extreme > 0:
            report['anomaly_stats'][col] = {
                'negatives': int(negatives), 'extreme': int(extreme)}
            report['quality_score'] -= min(5, negatives+extreme)
    # 类型检查
    for col in df.columns:
        if col in required_cols and col in df.columns:
            if col in ['open', 'high', 'low', 'close', 'volume']:
                if not np.issubdtype(df[col].dtype, np.number):
                    report['type_errors'][col] = str(df[col].dtype)
                    report['quality_score'] -= 5
            if col == 'datetime':
                try:
                    pd.to_datetime(df['datetime'])
                except Exception:
                    report['type_errors'][col] = '非日期格式'
                    report['quality_score'] -= 5
    # 价格关系异常
    if all(c in df.columns for c in ['high', 'low']):
        if (pd.to_numeric(df['high'],errors='coerce') < pd.to_numeric(df['low'],errors='coerce')).any():
            report['price_relation_errors'].append('high < low')
            report['quality_score'] -= 5
    if all(c in df.columns for c in ['high', 'open', 'close']):
        if ((pd.to_numeric(df['high'],errors='coerce') < pd.to_numeric(df['open'],errors='coerce')) | (pd.to_numeric(df['high'],errors='coerce') < pd.to_numeric(df['close'],errors='coerce'))).any():
            report['price_relation_errors'].append('high < open/close')
            report['quality_score'] -= 5
    if all(c in df.columns for c in ['low', 'open', 'close']):
        if ((pd.to_numeric(df['low'],errors='coerce') > pd.to_numeric(df['open'],errors='coerce')) | (pd.to_numeric(df['low'],errors='coerce') > pd.to_numeric(df['close'],errors='coerce'))).any():
            report['price_relation_errors'].append('low > open/close')
            report['quality_score'] -= 5
    # 负PE/ROE是真实亏损信息非数据错误,只记录不扣分
    for col in ['pe', 'pb', 'roe']:
        if col in df.columns and (pd.to_numeric(df[col], errors='coerce') < 0).any():
            report['logic_errors'].append(f'{col} 存在负值(信息项)')
    # 字段分布统计
    for col in ['close', 'volume', 'pe', 'pb']:
        if col in df.columns:
            desc = pd.to_numeric(df[col], errors='coerce').describe().to_dict()
            report['field_distributions'][col] = {k: (float(v) if v is not None and np.isfinite(v) else None) for k, v in desc.items()}
    for _c in ('open','high','low','close'):
        if _c in df.columns and len(df) and not np.isfinite(pd.to_numeric(df[_c],errors='coerce')).any():
            report['quality_score']=min(report['quality_score'],10); report['errors'].append(f'{_c}_all_nonfinite')
    if report['missing_fields']:
        report['quality_score'] = min(report['quality_score'], 10)
        report['errors'].append('missing_required_columns')
    for _c in ('open','high','low','close','volume'):
        if _c in df.columns and len(df):
            _v = pd.to_numeric(df[_c], errors='coerce')
            _bad = float((~np.isfinite(_v) | (_v <= 0)).mean())
            if _bad > 0.3:
                report['quality_score'] = min(report['quality_score'], 10)
                report['errors'].append(f'{_c}_bad_ratio_{_bad:.2f}')
            elif _bad > 0.1:
                report['quality_score'] = min(report['quality_score'], 59)
                report['errors'].append(f'{_c}_bad_ratio_{_bad:.2f}')
            elif _bad > 0:
                report['quality_score'] = min(report['quality_score'], 59)
                report['errors'].append(f'{_c}_bad_ratio_{_bad:.4f}')
    # 价格关系错误按行比例封顶进errors
    if len(df) and all(c in df.columns for c in ('open','high','low','close')):
        _o,_h,_l,_cl = (pd.to_numeric(df[c], errors='coerce') for c in ('open','high','low','close'))
        _rel_bad = float(((_h < _l) | (_h < _o) | (_h < _cl) | (_l > _o) | (_l > _cl)).mean())
        if _rel_bad > 0.1:
            report['quality_score'] = min(report['quality_score'], 10)
            report['errors'].append(f'price_relation_bad_ratio_{_rel_bad:.2f}')
        elif _rel_bad > 0:
            report['quality_score'] = min(report['quality_score'], 59)
            report['errors'].append(f'price_relation_bad_ratio_{_rel_bad:.2f}')
    # 重复/乱序日期
    for _dc in ('date','datetime','timestamp'):
        if _dc in df.columns and len(df):
            _t = pd.to_datetime(df[_dc], errors='coerce')
            if _t.isna().any():
                report['errors'].append(f'{_dc}_unparseable')
                report['quality_score'] = min(report['quality_score'], 59)
            if (_t > pd.Timestamp.now() + pd.Timedelta(days=1)).any():
                report['errors'].append(f'{_dc}_future')
                report['quality_score'] = min(report['quality_score'], 59)
            _sym = next((c for c in ('symbol','code','stock_code') if c in df.columns), None)
            _dup = df.assign(_t=_t).duplicated(subset=[_sym,'_t']).any() if _sym else _t.duplicated().any()
            if _dup:
                report['errors'].append(f'{_dc}_duplicated')
                report['quality_score'] = min(report['quality_score'], 59)
            break
    report['is_valid'] = not report['errors'] and report['quality_score'] >= 60
    if len(df) == 0:
        report['quality_score'] = 0
        report['errors'].append('empty_dataframe')
        report['is_valid'] = False
    report['quality_score'] = max(0, min(100, report['quality_score']))
    # 预处理修正记录（留空，后续补充）
    return report
