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

_IDENTITY_COLS = ('symbol', 'code', 'stock_code', 'ts_code')
_MISSING_ID = ('', 'nan', 'None', 'NaN', '<NA>', 'nat', 'NaT')


def _identity_row_key(vals):
    """一行全身份列互核 -> 规范分组键;未知/冲突返 None(不参与分组/去重)。"""
    if any(v is None or str(v).strip() in _MISSING_ID for v in vals):
        return None
    try:
        from core.symbol_identity import identity_conflict, parse_symbol, a_share_market_code
        if identity_conflict(vals):
            return None
        _market, _code = None, None
        for v in vals:
            _m, _c = parse_symbol(v)
            if _c:
                _code = _c
            if _m and _m != 'CONFLICT':
                _market = _m
        if not _code:
            return None
        if _market is None and len(_code) == 6 and _code.isdigit():
            _market = a_share_market_code(_code)[0]
        return f"{_code}.{_market}" if _market else _code
    except Exception:
        return None


def _identity_group_keys(df):
    """每行规范身份键列表(无身份列返 None);未知/冲突行键为 None。"""
    _cols = [c for c in _IDENTITY_COLS if c in df.columns]
    if not _cols:
        return None
    return [_identity_row_key([df[c].iloc[i] for c in _cols])
            for i in range(len(df))]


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
        """按全身份列+日期去重:未知身份/NaT 行不参与去重保留并标 degraded;
        同键冲突(其余列不一致)保留首行但计数披露,不静默取首。"""
        original_count = len(df)
        _keys = _identity_group_keys(df)
        _dt = [c for c in ('date', 'datetime', 'trade_date', 'timestamp')
               if c in df.columns]
        _has_id = _keys is not None
        _use_index_dt = not _dt and isinstance(df.index, pd.DatetimeIndex)
        if not _dt and not _use_index_dt:
            # 无日期身份不删:无法区分合法相同行情与真重复
            df = df.copy()
            df.attrs = dict(getattr(df, 'attrs', {}) or {})
            df.attrs['duplicates_removed'] = 0
            return df
        _seen = {}
        _keep = []
        _unknown = 0
        _conflicts = 0
        _other_cols = [c for c in df.columns if c not in _IDENTITY_COLS and c not in _dt]
        for i in range(len(df)):
            _id_key = _keys[i] if _has_id else '__single__'
            if _dt:
                _dvals = tuple(df[c].iloc[i] for c in _dt)
                _date_bad = any(v is None or (isinstance(v, float) and pd.isna(v))
                                or str(v).strip() in _MISSING_ID for v in _dvals)
                _date_key = tuple(str(v) for v in _dvals)
            else:
                _iv = df.index[i]
                _date_bad = pd.isna(_iv)
                _date_key = (str(_iv),)
            if _id_key is None or _date_bad:
                _unknown += 1
                _keep.append(i)  # 未知行不折叠,原样保留
                continue
            _key = (_id_key, _date_key)
            _sig = tuple(repr(df[c].iloc[i]) for c in _other_cols)
            if _key in _seen:
                if _seen[_key] != _sig:
                    _conflicts += 1
                continue
            _seen[_key] = _sig
            _keep.append(i)
        out = df.iloc[_keep].copy()
        removed_count = original_count - len(out)
        out.attrs = dict(getattr(df, 'attrs', {}) or {})
        out.attrs['duplicates_removed'] = int(removed_count)
        out.attrs['duplicate_conflicts'] = int(_conflicts)
        out.attrs['unknown_identity_rows'] = int(_unknown)
        if removed_count > 0 or _conflicts or _unknown:
            out.attrs['degraded'] = True
            logger.info(f"{context}去重 removed={removed_count} "
                        f"conflicts={_conflicts} unknown_rows={_unknown}")
        return out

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

_data_cache = None
_data_cache_tried = False
def _get_data_cache():
    """惰性获取数据缓存:导入期零线程,首次使用才建;异常降级无缓存。"""
    global _data_cache, _data_cache_tried
    if _data_cache is not None:
        return _data_cache
    # 失败不永久毒化:瞬时故障后下次调用重试(成功才置tried)
    try:
        from core.services.unified_cache_provider import get_unified_cache_provider
        provider = get_unified_cache_provider()
        _data_cache = provider.get_cache_service()
        _data_cache_tried = _data_cache is not None
    except Exception:
        _data_cache = None
        _data_cache_tried = False
    return _data_cache

def __getattr__(name):
    if name == 'data_cache':
        return _get_data_cache()
    raise AttributeError(name)

def retry_on_failure(max_retries: int = 3, delay_seconds: int = 1):
    """重试装饰器"""
    def decorator(func):
        def wrapper(*args, **kwargs):
            if not isinstance(max_retries, int) or isinstance(max_retries, bool) or max_retries <= 0:
                raise ValueError(f"max_retries须正整数: {max_retries!r}")
            import math as _m
            if isinstance(delay_seconds, bool) or not isinstance(delay_seconds, (int, float)) \
                    or not _m.isfinite(delay_seconds) or not (0 <= delay_seconds <= 60):
                raise ValueError(f"delay_seconds须有限且∈[0,60]: {delay_seconds!r}")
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
        _mkt_raw = getattr(stock, 'market', None) or getattr(stock, 'exchange', None)
        from core.symbol_identity import a_share_market_code as _amc
        _infer_mkt,_bare=_amc(getattr(stock,'code',''))
        if _infer_mkt is None:
            raise DataLoadError(f"基本面身份非法/市场冲突拒绝贴标签: {getattr(stock,'code',None)!r}")
        _alias={'SH':'SH','SSE':'SH','上海':'SH','上交所':'SH','SZ':'SZ','SZSE':'SZ','深圳':'SZ','深交所':'SZ','BJ':'BJ','BSE':'BJ','北京':'BJ','北交所':'BJ'}
        if _mkt_raw:
            _mkt=_alias.get(str(_mkt_raw).strip().upper()) or _alias.get(str(_mkt_raw).strip())
            if _mkt is None or _mkt!=_infer_mkt:
                raise DataLoadError(f"基本面market与代码段不一致拒绝错票: code={stock.code} market={_mkt_raw} infer={_infer_mkt}")
        else:
            _mkt=_infer_mkt
        cache_key = f"fundamental:{len(str(_mkt))}:{_mkt}:{len(str(stock.code))}:{stock.code}" if _mkt else None
        _dc=_get_data_cache()
        if use_cache and _dc and cache_key:
            cached_data = _dc.get(cache_key, namespace="data_loader")
            if cached_data is not None:
                _v=validate_fundamental_data(cached_data.copy() if hasattr(cached_data,'copy') else cached_data)
                _id_ok = False  # 无身份列/attrs不得默认通过
                try:
                    _cols = getattr(cached_data, 'columns', [])
                    from core.symbol_identity import symbols_match as _sm
                    _want = f"{stock.code}.{_mkt}" if _mkt and '.' not in str(stock.code) else stock.code
                    _id_cols=[_c for _c in ('code','symbol','stock_code','ts_code') if _c in _cols]
                    _id_ok = bool(_id_cols) and all(
                        bool({str(x) for x in cached_data[_c].dropna().unique()})
                        and all(_sm(_v,_want) for _v in {str(x) for x in cached_data[_c].dropna().unique()})
                        for _c in _id_cols)
                    _attrs = getattr(cached_data, 'attrs', {}) or {}
                    if _attrs.get('code') is not None:
                        _id_ok = _id_ok and _sm(_attrs['code'], _want)
                except Exception:
                    _id_ok = False
                if _v.is_valid and _id_ok: return cached_data.copy()
                if not _id_ok:
                    logger.warning(f"基本面缓存身份不符丢弃: 请求{stock.code}")
                logger.warning(f"基本面缓存毒化丢弃: {_v.errors}")

        # DEPRECATED: 不再注入模拟基本面数据（模拟数据会干扰真实场景）。
        # 改调真实 akshare 数据源；真实数据不可用时由下方校验显式报错。
        df = fetch_fundamental_data_akshare(_bare, use_cache=False)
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
        df.attrs=dict(getattr(df,'attrs',{}) or {}); df.attrs['code']=_bare; df.attrs['market']=_mkt
        _cacheable = not df.attrs.get('degraded') and df.attrs.get('pit_known') is not False and 'degraded' not in df.columns
        _dc=_get_data_cache()
        if use_cache and _dc and cache_key and _cacheable:
            from datetime import timedelta
            _dc.set(cache_key, df.copy(), namespace="data_loader", ttl=timedelta(minutes=30))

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

    # 检查负值:liabilities 负负债同样非法
    for col in ['revenue', 'assets', 'liabilities']:
        if col in df.columns and (pd.to_numeric(df[col], errors='coerce') < 0).any():
            errors.append(f"列 {col} 包含负值")
    if 'assets' in df.columns and len(df) and not (df['assets'] > 0).all():
        errors.append('assets须>0,全零行非真实基本面')
    if 'assets' in df.columns and 'liabilities' in df.columns:
        _a = pd.to_numeric(df['assets'], errors='coerce')
        _l = pd.to_numeric(df['liabilities'], errors='coerce')
        if (_l > _a).any():
            errors.append('liabilities大于assets资不抵债,拒绝放行')
    if 'report_period' in df.columns:
        _rp = pd.to_datetime(df['report_period'], errors='coerce')
        if _rp.isna().any():
            errors.append('report_period含NaT/不可解析日期')
        if (_rp > pd.Timestamp.now()).any():
            errors.append('report_period含未来日期')

    return DataValidationResult(
        is_valid=len(errors) == 0,
        errors=errors,
        warnings=warnings
    )

def handle_outliers(df: pd.DataFrame, method: str = 'zscore', threshold: float = 3.0) -> pd.DataFrame:
    """
    处理异常值(因果 expanding 统计,shift1 不用未来行)。

    面板按全身份列互核的规范键分组,未知/冲突行不参与不改写;
    回写按原始位置对齐(重复索引/乱序不串位);价格与
    target_*/label_*/future_* 标签列永不改写。
    """
    if method not in ('zscore', 'iqr'):
        raise ValueError(f'未知异常处理方法: {method}')
    import math as _m
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) \
            or not _m.isfinite(threshold) or threshold <= 0:
        raise ValueError('threshold须有限正数')
    if len(df) > 2000000:
        raise ValueError('handle_outliers行数超预算200万')
    df_clean = df.copy()
    _replaced = 0
    _id_keys = _identity_group_keys(df)
    _unknown_rows = sum(1 for k in _id_keys if k is None) if _id_keys else 0
    _pos_col = '__xiami_pos__'
    while _pos_col in df.columns:
        _pos_col += '_'
    _key_col = '__xiami_idkey__'
    while _key_col in df.columns:
        _key_col += '_'
    work = df.assign(**{_pos_col: np.arange(len(df)),
                        _key_col: [k or '' for k in _id_keys] if _id_keys
                        else ['__single__'] * len(df)})
    _dcol = next((c for c in ('date', 'datetime', 'timestamp', 'trade_date')
                  if c in df.columns), None)
    if _dcol:
        _ord = pd.to_datetime(df[_dcol], errors='coerce')
        if _ord.isna().any():
            raise ValueError('handle_outliers日期不可解析拒绝')
        work = work.assign(__xiami_ord__=_ord.values).sort_values(
            [_key_col, '__xiami_ord__'], kind='stable').drop(columns=['__xiami_ord__'])
    elif isinstance(df.index, pd.DatetimeIndex):
        work = work.sort_values([_key_col], kind='stable') if _id_keys else work
        # 组内按日期:先按索引稳定排序再按身份键稳定排序
        work = df.assign(**{_pos_col: np.arange(len(df)),
                            _key_col: [k or '' for k in _id_keys] if _id_keys
                            else ['__single__'] * len(df)}).sort_index(kind='stable')
        if _id_keys:
            work = work.sort_values([_key_col], kind='stable')
    _pos = work[_pos_col].to_numpy()
    _known = (work[_key_col] != '').to_numpy() if _id_keys else np.ones(len(df), bool)
    _never = {'open', 'high', 'low', 'close', 'volume', 'amount', 'symbol',
              'code', 'stock_code', 'ts_code', 'timestamp', 'date', 'datetime',
              'trade_date', 'time', 'label', 'y', 'target', 'future_return',
              'next_return', 'signal', 'is_latest'}
    for col in df.select_dtypes(include=[np.number]).columns:
        _lc = str(col).lower()
        if _lc in _never or _lc.startswith(('future_', 'target_', 'label_')):
            continue
        _g = work.groupby(_key_col, sort=False)[col]
        if method == 'zscore':
            _hist_mean = _g.transform(lambda x: x.expanding(min_periods=5).mean().shift(1))
            _hist_std = _g.transform(lambda x: x.expanding(min_periods=5).std().shift(1))
            mask = ((_hist_std > 0) & ((work[col] - _hist_mean).abs() > threshold * _hist_std)) \
                | ((_hist_std == 0) & (work[col] != _hist_mean))
            _repl = _hist_mean
        else:
            _hist_med = _g.transform(lambda x: x.expanding(min_periods=5).median().shift(1))
            _q1 = _g.transform(lambda x: x.expanding(min_periods=5).quantile(0.25).shift(1))
            _q3 = _g.transform(lambda x: x.expanding(min_periods=5).quantile(0.75).shift(1))
            _iqr = _q3 - _q1
            mask = (_iqr > 0) & ((work[col] < _q1 - threshold * _iqr)
                                 | (work[col] > _q3 + threshold * _iqr))
            _repl = _hist_med
        _mask = mask.fillna(False).to_numpy(dtype=bool) & _known
        if _mask.any():
            _replaced += int(_mask.sum())
            _vals = df_clean[col].to_numpy(dtype=float, copy=True)
            _vals[_pos[_mask]] = _repl.to_numpy(dtype=float)[_mask]  # 位置对齐回写
            df_clean[col] = _vals
    df_clean.attrs = dict(getattr(df, 'attrs', {}) or {})
    df_clean.attrs['outlier_replaced'] = _replaced
    df_clean.attrs['outlier_method'] = method
    df_clean.attrs['unknown_identity_rows'] = int(_unknown_rows)
    if _replaced or _unknown_rows:
        df_clean.attrs['degraded'] = True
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

    except Exception as e:
        logger.error(f"获取宏观经济数据失败: {str(e)}")
        raise DataLoadError(f"获取宏观经济数据失败: {str(e)}")

def validate_macroeconomic_data(df: pd.DataFrame) -> DataValidationResult:
    """验证宏观经济数据"""
    errors = []
    warnings = []
    if df is None or len(df)==0:
        errors.append("宏观数据为空")
        return DataValidationResult(is_valid=False, errors=errors, warnings=warnings)
    # 检查必需的列
    required_columns = ['gdp_growth', 'inflation',
                        'unemployment', 'interest_rate']
    missing_columns = [
        col for col in required_columns if col not in df.columns]
    if missing_columns:
        errors.append(f"缺少必需的列: {', '.join(missing_columns)}")

    # 检查数据类型与有限性(NaN比较恒False不得漏过)
    for col in df.columns:
        if not np.issubdtype(df[col].dtype, np.number):
            errors.append(f"列 {col} 不是数值类型")
        elif len(df) and not np.isfinite(pd.to_numeric(df[col],errors='coerce')).all():
            errors.append(f"列 {col} 含NaN/Inf")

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
    """合并数据块:源带标的身份时须与K线身份核对,不得广播给其他标的"""
    _src_sym = next((c for c in ('symbol','code','stock_code','ts_code') if c in data.columns), None)
    _chk_sym = next((c for c in ('symbol','code','stock_code','ts_code') if c in chunk.columns), None)
    # 全身份列互核:第二身份列冲突不得合并
    from core.symbol_identity import identity_conflict as _ic170
    for _df170,_name170 in ((chunk,'chunk'),(data,'source')):
        _cols170=[c for c in ('symbol','code','stock_code','ts_code') if c in _df170.columns]
        if len(_cols170)>1:
            for _i170 in range(len(_df170)):
                _vals170=[_df170[c].iloc[_i170] for c in _cols170]
                if _ic170(_vals170):
                    raise ValueError(f'{_name170}身份列冲突拒绝合并: {_vals170!r}')
    _common170=[c for c in ('symbol','code','stock_code','ts_code') if c in chunk.columns and c in data.columns]
    for _c170 in _common170:
        _sv=set(data[_c170].dropna().astype(str)); _cv=set(chunk[_c170].dropna().astype(str))
        from core.symbol_identity import symbols_match as _sm170
        if not _sv or not all(any(_sm170(_a,_b) for _b in _cv) for _a in _sv):
            raise ValueError(f'源身份列{_c170}与K线不一致拒绝合并')
    if _src_sym:
        if not _chk_sym:
            raise ValueError('源数据带标的身份但K线无身份列,拒绝广播合并')
        _src_vals = set(data[_src_sym].dropna().astype(str))
        _chk_vals = set(chunk[_chk_sym].dropna().astype(str))
        if not _src_vals or not _src_vals.issubset(_chk_vals):
            raise ValueError(f'源标的{_src_vals}与K线标的{_chk_vals}不一致,拒绝错票合并')
        # 按(日期,标的)合并
        _left = chunk.reset_index().rename(columns={'index':'_date'})
        _date_col = _left.columns[0]
        _right = data.reset_index().rename(columns={'index':'_date'})
        _right = _right.rename(columns={_src_sym:'_sym'})
        _left['_sym'] = _left[_chk_sym].astype(str); _right['_sym']=_right['_sym'].astype(str)
        if _right.duplicated(subset=['_date','_sym']).any():
            raise ValueError('源数据同日期同标的重复行,拒绝合并行爆炸')
        _right = _right.add_prefix(prefix).rename(columns={prefix+'_date':'_date', prefix+'_sym':'_sym'})
        _merged = _left.merge(_right, on=['_date','_sym'], how='left')
        if len(_merged) != len(_left):
            raise ValueError('合并后行数变化,拒绝行爆炸')
        return _merged.drop(columns=['_sym']).set_index(_date_col)
    if data.index.has_duplicates:
        raise ValueError('源数据索引重复,拒绝合并行爆炸')
    filtered_data = data.loc[data.index.isin(chunk.index)]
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
    _price_cols = {c for c in df.columns if str(c).lower() in ('open','high','low','close','volume','amount','turnover')}
    _never = {c for c in df.columns if str(c).lower() in ('target','label','y','signal','next_return') or str(c).lower().startswith(('future_','label_','target_'))}
    _id_cols={c for c in df.columns if str(c).lower() in ('symbol','code','stock_code','ts_code')}
    _num_fill = [c for c in numeric_cols if c not in _price_cols and c not in _never and c not in _id_cols]
    _cat_all = [c for c in categorical_cols if c not in _never
                and str(c).lower() not in ('symbol','code','stock_code','ts_code')]
    # Inf/-Inf 是缺失不是真值:先转 NaN 再计数填充,filled 计数含 Inf 格;
    # 价格/标签列转 NaN 后不填充(诚实缺失),不留 Inf 冒充数值
    _inf_count = int(sum(
        np.isinf(pd.to_numeric(df[_c], errors='coerce')).sum()
        for _c in numeric_cols)) if len(numeric_cols) else 0
    if _inf_count:
        df[numeric_cols] = df[numeric_cols].replace([np.inf, -np.inf], np.nan)
    _before = int(df[_num_fill].isna().sum().sum()) if _num_fill else 0
    _before_cat = int(df[_cat_all].isna().sum().sum()) if _cat_all else 0
    # 全身份列互核规范键分组:第二身份列冲突/未知行键为 None 不填充,
    # 不只按首身份列分组跨票填充
    _id_keys = _identity_group_keys(df)
    _unknown_rows = sum(1 for k in _id_keys if k is None) if _id_keys else 0
    _key_col = '__xiami_idkey__'
    while _key_col in df.columns:
        _key_col += '_'
    if _id_keys is not None:
        df = df.assign(**{_key_col: _id_keys})
    _pos_col = '__xiami_orig_pos__'
    while _pos_col in df.columns:
        _pos_col += '_'
    df = df.assign(**{_pos_col: range(len(df))})  # 输出恢复输入原序,不留排序重排
    _dcol=next((c for c in ('date','datetime','timestamp','trade_date') if c in df.columns),None)
    if _dcol:
        _ord=pd.to_datetime(df[_dcol],errors='coerce')
        if _ord.notna().all(): df=df.assign(_sort_ts=_ord).sort_values('_sort_ts',kind='stable').drop(columns=['_sort_ts'])
    elif isinstance(df.index,pd.DatetimeIndex):
        df=df.sort_index(kind='stable')
    if _id_keys is not None:
        # 面板按规范身份键分组填充(dropna:未知行不填),防跨股串号
        # 只回填原 NaN 格:groupby dropna 对未知行返 NaN,整列赋值会抹掉其原值
        for _c in _num_fill + _cat_all:
            _filled_s = df.groupby(_key_col, sort=False, dropna=True)[_c].ffill(limit=5)
            df[_c] = df[_c].where(df[_c].notna(), _filled_s)
        df = df.drop(columns=[_key_col])
    else:
        if _num_fill: df[_num_fill] = df[_num_fill].ffill(limit=5)
        if _cat_all: df[_cat_all] = df[_cat_all].ffill(limit=5)
    _filled=_before-(int(df[_num_fill].isna().sum().sum()) if _num_fill else 0)
    _filled_cat=_before_cat-(int(df[_cat_all].isna().sum().sum()) if _cat_all else 0)
    df = df.sort_values(_pos_col, kind='stable').drop(columns=[_pos_col])
    df.attrs = dict(getattr(df, 'attrs', {}) or {})
    df.attrs['filled_cells'] = _filled + _filled_cat  # 分类列填充也计数,不报未填充
    df.attrs['filled_categorical_cells'] = _filled_cat
    df.attrs['unknown_identity_rows'] = int(_unknown_rows)
    df.attrs['inf_cells_converted'] = int(_inf_count)
    if _filled or _filled_cat or _unknown_rows or _inf_count:
        df.attrs['degraded'] = True
    return df

@lru_cache(maxsize=8)
def _load_stock_data_cached(file_path: str, _mtime_ns: int, _size: int, _hash: str = '') -> pd.DataFrame:
    """
    加载股票数据（使用缓存）

    参数:
        file_path: 数据文件路径
    """
    try:
        if _size > 50 * 1024 * 1024:
            raise DataLoadError(f"股票数据文件超过50MB拒绝物化: {_size}")
        df = pd.read_csv(file_path, parse_dates=['date'], index_col='date', nrows=500001)
        if len(df) > 500000 or len(df.columns) > 128:
            raise DataLoadError(f"股票数据行列超预算: {df.shape}")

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

_HASH_CACHE={}
def load_stock_data(file_path: str) -> pd.DataFrame:
    import os as _os
    _st = _os.stat(file_path)
    if _st.st_size > 50 * 1024 * 1024:
        raise DataLoadError(f"股票数据文件超过50MB拒绝物化: {_st.st_size}")
    # 每次按内容哈希(文件已限50MB):mtime+size键在rsync -t/打包还原下同键改内容返陈旧
    import hashlib as _hl
    _h = _hl.sha256()
    with open(file_path,'rb') as _fh:
        for _chunk in iter(lambda: _fh.read(1<<20), b''):
            _h.update(_chunk)
    _digest=_h.hexdigest()
    return _load_stock_data_cached(file_path, _st.st_mtime_ns, _st.st_size, _digest).copy()

_TIME_COL_NAMES = ('date', 'datetime', 'timestamp', 'trade_date', 'report_date', 'announce_date', 'time')

def _all_time_series(df):
    """全部业务时间列+DatetimeIndex;RangeIndex不解析成1970。"""
    out = {}
    for _c in df.columns:
        if str(_c).lower() in _TIME_COL_NAMES or 'date' in str(_c).lower() or 'timestamp' in str(_c).lower() \
                or pd.api.types.is_datetime64_any_dtype(df[_c]):
            out[str(_c)] = pd.Series(pd.to_datetime(df[_c], errors='coerce').values, index=df.index)
    if isinstance(df.index, pd.DatetimeIndex):
        out['__index__'] = pd.Series(df.index, index=df.index)
    return out

def _time_series_problems(df):
    """逐列未来/NaT/重复/乱序 + 全列互核,返回问题标签列表。"""
    problems = []
    tmap = _all_time_series(df)
    if not tmap:
        return ['no_time_column'], tmap
    _sym = next((c for c in ('symbol', 'code', 'stock_code') if c in df.columns), None)
    for _name, _t in tmap.items():
        if _t.isna().any():
            problems.append(f'{_name}_unparseable')
        if _t.notna().any():
            _tz = getattr(_t.dtype, 'tz', None)
            _now = pd.Timestamp.now(tz=_tz) if _tz is not None else pd.Timestamp.now()
            if (_t > _now + pd.Timedelta(days=1)).any():
                problems.append(f'{_name}_future')
        _dup = df.assign(_t=_t.values).duplicated(subset=[_sym, '_t']).any() if _sym else _t.duplicated().any()
        if _dup:
            problems.append(f'{_name}_duplicated')
        # 乱序:有symbol按组内,无则整体降序步
        if _sym:
            _tmp = df.assign(_t=_t.values)
            _desc = _tmp.groupby(_sym, sort=False)['_t'].apply(
                lambda x: bool((x.diff() < pd.Timedelta(0)).any()))
            if bool(_desc.any()):
                problems.append(f'{_name}_descending')
        elif len(_t) > 1 and bool((_t.diff().iloc[1:] < pd.Timedelta(0)).any()):
            problems.append(f'{_name}_descending')
    _names = list(tmap)
    for _i in range(len(_names)):
        for _j in range(_i + 1, len(_names)):
            _a, _b = tmap[_names[_i]], tmap[_names[_j]]
            _both = _a.notna() & _b.notna()
            if bool((_both & (_a.dt.normalize() != _b.dt.normalize())).any()):
                problems.append(f'time_columns_mismatch:{_names[_i]}!={_names[_j]}')
    return problems, tmap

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
    # 全部业务时间列逐列查+互核;非DatetimeIndex不得1970冒充,无时间列身份未证明
    try:
        _tprobs, _ = _time_series_problems(df)
        for _prob in _tprobs:
            errors.append(f'时间列问题:{_prob}')
    except Exception as _e:
        errors.append(f'时间列检查失败未评估:{_e}')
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
    # 全部时间列逐列未来/重复/乱序/NaT+互核(不break只查首列);
    # 非DatetimeIndex不解析1970,无时间列明示未评估
    if len(df):
        try:
            _tprobs, _tmap = _time_series_problems(df)
        except Exception as _e:
            _tprobs, _tmap = [f'time_check_failed:{_e}'], {}
        report['time_columns_checked'] = list(_tmap.keys())
        for _prob in _tprobs:
            report['errors'].append(_prob)
            report['quality_score'] = min(report['quality_score'], 59)
    report['is_valid'] = not report['errors'] and report['quality_score'] >= 60
    if len(df) == 0:
        report['quality_score'] = 0
        report['errors'].append('empty_dataframe')
        report['is_valid'] = False
    report['quality_score'] = max(0, min(100, report['quality_score']))
    # 预处理修正记录（留空，后续补充）
    return report
