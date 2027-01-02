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
        from core.symbol_identity import identity_conflict, parse_symbol, a_share_market_code, symbols_match
        if identity_conflict(vals) or any(
                not symbols_match(str(a), str(b))
                for i, a in enumerate(vals) for b in vals[i + 1:]):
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

def _is_text_dtype(dtype) -> bool:
    """pandas3 StringDtype(str/string)与旧 object 兼容判断。"""
    try:
        return bool(pd.api.types.is_string_dtype(dtype)) or dtype == object
    except Exception:
        return dtype == object

def _mark_degraded(df, **counts):
    df.attrs = dict(getattr(df, 'attrs', {}) or {})
    for _k, _v in counts.items():
        df.attrs[_k] = int(df.attrs.get(_k, 0) or 0) + int(_v)
    if any(counts.values()):
        df.attrs['degraded'] = True
    return df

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
        # 清理累计 degraded:任一子步清理/丢弃都不得洗成干净
        df.attrs = dict(getattr(df, 'attrs', {}) or {})
        _cleaned_total = sum(int(df.attrs.get(_k, 0) or 0) for _k in (
            'cleaned_repeat_cells', 'forced_numeric_cells', 'format_converted_cells',
            'problematic_string_cells', 'duplicates_removed', 'duplicate_conflicts',
            'unknown_identity_rows', 'bool_price_cells'))
        df.attrs['validator_cleaned_cells'] = _cleaned_total
        if _cleaned_total or df.attrs.get('validator_error'):
            df.attrs['degraded'] = True
        return df
    
    @staticmethod
    def _detect_repeat_strings(df: pd.DataFrame) -> List[str]:
        """检测重复字符串"""
        repeat_strings = []
        for col in df.columns:
            if _is_text_dtype(df[col].dtype):
                for value in df[col].dropna().unique():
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
            if _is_text_dtype(cleaned_df[col].dtype):
                repeat_mask = cleaned_df[col].astype(str).apply(
                    lambda x: DataSourceValidator._is_repeat_pattern(x) if len(str(x)) > 10 else False
                )
                if repeat_mask.any():
                    cleaned_count += int(repeat_mask.sum())
                    cleaned_df.loc[repeat_mask, col] = np.nan
                    logger.warning(f"{context}列{col}清理了{repeat_mask.sum()}个重复字符串")

        logger.info(f"{context}数据源验证完成: 共清理{cleaned_count}个重复字符串")
        cleaned_df.attrs = dict(getattr(df, 'attrs', {}) or {})
        return _mark_degraded(cleaned_df, cleaned_repeat_cells=cleaned_count)
    
    @staticmethod
    def _validate_data_format(df: pd.DataFrame, context: str) -> pd.DataFrame:
        """验证数据格式(不改调用方)"""
        df=df.copy()
        df.attrs = dict(getattr(df, 'attrs', {}) or {})
        numeric_columns = ['open', 'high', 'low', 'close', 'volume']
        _converted = _bool_cells = 0
        for col in numeric_columns:
            if col in df.columns:
                if str(df[col].dtype) in ('bool', 'boolean') or (
                        df[col].dtype == object and any(isinstance(v, bool) for v in df[col])):
                    _bool_cells += int(df[col].notna().sum())
                    df[col] = np.nan  # bool 价格置 NaN,不转 1.0 冒充
                elif _is_text_dtype(df[col].dtype):
                    _before_na = int(df[col].isna().sum())
                    df[col] = pd.to_numeric(df[col], errors='coerce')
                    _converted += max(0, int(df[col].isna().sum()) - _before_na)
                    logger.debug(f"{context}列{col}已转换为数值类型")
        return _mark_degraded(df, format_converted_cells=_converted,
                              bool_price_cells=_bool_cells)
    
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
            
            _cleaned = 0
            # 检查所有字符串列(pandas3 string/str 兼容)
            for col in cleaned_df.columns:
                if _is_text_dtype(cleaned_df[col].dtype):
                    # 检查是否包含已知问题字符串的重复模式
                    for problem_str in problem_strings:
                        # 构建重复模式
                        repeat_patterns = [problem_str * i for i in range(2, 11)]  # 2倍到10倍重复
                        
                        # 检查并修复这些模式
                        for pattern in repeat_patterns:
                            mask = cleaned_df[col].astype(str) == pattern
                            if mask.any():
                                _cleaned += int(mask.sum())
                                cleaned_df.loc[mask, col] = np.nan
                                logger.warning(f"{context}列{col}检测并修复了重复字符串: {problem_str}*{len(pattern)//len(problem_str)}")

            cleaned_df.attrs = dict(getattr(df, 'attrs', {}) or {})
            return _mark_degraded(cleaned_df, problematic_string_cells=_cleaned)

        except Exception as e:
            logger.error(f"{context}检查问题字符串失败: {str(e)}")
            _out = df.copy(); _out.attrs = dict(getattr(df, 'attrs', {}) or {})
            _out.attrs['degraded'] = True; _out.attrs['validator_error'] = str(e)
            return _out
    
    @staticmethod
    def _force_numeric_conversion(df: pd.DataFrame, context: str) -> pd.DataFrame:
        """强制将数据转换为数值类型，处理无法转换的值"""
        try:
            cleaned_df = df.copy()
            numeric_columns = ['open', 'high', 'low', 'close', 'volume', 'amount']
            _converted = _bool_cells = 0
            for col in numeric_columns:
                if col in cleaned_df.columns:
                    if str(cleaned_df[col].dtype) in ('bool', 'boolean') or (
                            cleaned_df[col].dtype == object
                            and any(isinstance(v, bool) for v in cleaned_df[col])):
                        _bool_cells += int(cleaned_df[col].notna().sum())
                        cleaned_df[col] = np.nan
                        continue
                    _before_na = int(cleaned_df[col].isna().sum())
                    cleaned_df[col] = pd.to_numeric(cleaned_df[col], errors='coerce')
                    _converted += max(0, int(cleaned_df[col].isna().sum()) - _before_na)
                    logger.debug(f"{context}列{col}已强制转换为数值类型")

            cleaned_df.attrs = dict(getattr(df, 'attrs', {}) or {})
            return _mark_degraded(cleaned_df, forced_numeric_cells=_converted,
                                  bool_price_cells=_bool_cells)

        except Exception as e:
            logger.error(f"{context}强制数值转换失败: {str(e)}")
            _out = df.copy(); _out.attrs = dict(getattr(df, 'attrs', {}) or {})
            _out.attrs['degraded'] = True; _out.attrs['validator_error'] = str(e)
            return _out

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
                    if _attrs.get('market') is not None and str(_attrs['market']).strip().upper() != _mkt:
                        _id_ok=False
                    from core.bool_parsing import strict_bool as _sbx
                    if _sbx(_attrs.get('degraded')) or _sbx(_attrs.get('stale')) or _attrs.get('error'):
                        _id_ok=False  # degraded缓存不洗成新鲜基本面
                except Exception:
                    _id_ok = False
                if _v.is_valid and _id_ok: return cached_data.copy()
                if not _id_ok:
                    logger.warning(f"基本面缓存身份不符丢弃: 请求{stock.code}")
                logger.warning(f"基本面缓存毒化丢弃: {_v.errors}")

        # DEPRECATED: 不再注入模拟基本面数据（模拟数据会干扰真实场景）。
        # 改调真实 akshare 数据源；真实数据不可用时由下方校验显式报错。
        df = fetch_fundamental_data_akshare(f"{_bare}.{_mkt}", use_cache=False)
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

        _pre_attrs = dict(getattr(df, 'attrs', {}) or {})
        df = handle_outliers(df)
        df.attrs=dict(getattr(df,'attrs',{}) or {})
        df.attrs.update({k: _pre_attrs[k] for k in ('degraded','pit_known','degraded_reason') if k in _pre_attrs})
        df.attrs['code']=_bare; df.attrs['market']=_mkt; df.attrs['symbol']=f"{_bare}.{_mkt}"
        from core.bool_parsing import strict_bool as _sb2
        _deg_col = _sb2(df['degraded'].iloc[0]) if 'degraded' in df.columns and len(df) else False
        _pit_col = df['pit_known'].iloc[0] if 'pit_known' in df.columns and len(df) else None
        if 'degraded' not in df.attrs: df.attrs['degraded'] = bool(_deg_col)
        if 'pit_known' not in df.attrs and _pit_col is not None:
            df.attrs['pit_known'] = bool(_pit_col) if isinstance(_pit_col, bool) else _sb2(_pit_col)
        _cacheable = not _sb2(df.attrs.get('degraded')) and df.attrs.get('pit_known') is True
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
    def _explicit_unknown(_flag_col):
        if _flag_col not in df.columns or not len(df):
            return False
        from core.bool_parsing import strict_bool as _sbu, is_valid_bool_value as _ivb
        return all(_ivb(v) and not _sbu(v) for v in df[_flag_col])
    if 'report_period' in df.columns:
        _raw_rp = df['report_period']
        _missing_rp = _raw_rp.isna() | _raw_rp.map(lambda v: isinstance(v, str) and not v.strip())
        _rp = pd.to_datetime(_raw_rp, errors='coerce')
        if (_rp.isna() & ~_missing_rp).any():
            errors.append('report_period含不可解析日期')
        elif _missing_rp.any():
            if _explicit_unknown('report_period_known'):
                warnings.append('report_period未知(PIT降级)')
            else:
                errors.append('report_period含NaT/缺失且未明示未知')
        if (_rp > pd.Timestamp.now()).any():
            errors.append('report_period含未来日期')
        if _rp.dropna().duplicated().any():
            errors.append('report_period重复期')
    for _dc in ('announce_date','report_date','announcement_date','disclosure_date','date','datetime'):
        if _dc in df.columns:
            _raw = df[_dc]
            _missing = _raw.isna() | _raw.map(lambda v: isinstance(v, str) and not v.strip())
            _d = pd.to_datetime(_raw, errors='coerce')
            if (_d.isna() & ~_missing).any():
                errors.append(f'{_dc}含不可解析日期')
            elif _missing.any():
                # 公告日未知(PIT未知明示)是降级警告,不是坏日期;声称pit_known却缺公告日=矛盾
                if _dc in ('announce_date','announcement_date','disclosure_date') and _explicit_unknown('pit_known'):
                    warnings.append(f'{_dc}未知(PIT降级)')
                else:
                    errors.append(f'{_dc}含NaT/缺失且未明示PIT未知')
            from core.future_gate import axis_has_future as _ahf221
            if _ahf221(_d, date_only=_dc != 'datetime'):
                errors.append(f'{_dc}含未来公告日期')
    # degraded列须真bool口径:字符串降级原因不得冒充结构化契约
    if 'degraded' in df.columns:
        from core.bool_parsing import is_valid_bool_value as _ivb2
        if not all(_ivb2(v) for v in df['degraded']):
            errors.append('degraded须bool口径,字符串原因应放degraded_reason')
    # 身份列全互核单标的 + 全部数值列有限(NaN基本面不入缓存)
    _idcs=[c for c in ('code','symbol','stock_code','ts_code') if c in df.columns]
    if _idcs:
        from core.symbol_identity import identity_conflict as _icf
        for _i in range(len(df)):
            _vals=[df[c].iloc[_i] for c in _idcs]
            if any(v is None or str(v).strip().lower() in ('','nan','none','nat') for v in _vals) or _icf(_vals):
                errors.append('基本面身份冲突/空身份'); break
        _first={str(v).strip().upper() for v in df[_idcs[0]]}
        if len(_first)>1:
            errors.append('基本面含多标的')
    for _c in df.select_dtypes(include=[np.number]).columns:
        if not np.isfinite(pd.to_numeric(df[_c],errors='coerce')).all():
            errors.append(f'数值列 {_c} 含NaN/Inf')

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
                align_and_process_data, fundamental_data, 'D', 'ffill', 45,
                None, 'fundamental')
            macro_future = executor.submit(
                align_and_process_data, macroeconomic_data, 'D', 'ffill', 15,
                None, 'macro')
            sentiment_future = executor.submit(
                align_and_process_data, sentiment_data, 'D', 'ffill', 0,
                None, 'sentiment')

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
    """合并数据块:源带标的身份(含 attrs)时须与K线身份核对,
    单标的源不得广播给 panel 其他标的(只合匹配行,其余 NaN)。"""
    from core.symbol_identity import symbols_match as _sm_attrs
    def _attrs_ids(_df):
        _attrs = getattr(_df, 'attrs', {}) or {}
        return [_attrs[k] for k in ('symbol', 'code', 'stock_code', 'ts_code', 'ticker')
                if k in _attrs]
    def _check_attrs(_df, _name):
        _ids = _attrs_ids(_df)
        if not _ids:
            return []
        if any(v is None or isinstance(v, bool)
               or str(v).strip() in _MISSING_ID for v in _ids):
            raise ValueError(f'{_name} attrs身份空/非法拒绝合并: {_ids!r}')
        if any(not _sm_attrs(str(a), str(b))
               for i, a in enumerate(_ids) for b in _ids[i + 1:]):
            raise ValueError(f'{_name} attrs身份互斥拒绝合并: {_ids!r}')
        # attrs 与身份列每行互核:panel 挂单标的 attrs 亦属冲突
        for _c in ('symbol', 'code', 'stock_code', 'ts_code'):
            if _c in _df.columns:
                for _v in _df[_c].tolist():
                    if _v is None or str(_v).strip() in _MISSING_ID or any(
                            not _sm_attrs(str(_v), str(_a)) for _a in _ids):
                        raise ValueError(f'{_name} attrs身份与身份列{_c}冲突拒绝合并')
        return _ids
    _chunk_attr_ids = _check_attrs(chunk, 'chunk')
    _data_attr_ids = _check_attrs(data, 'source')
    if _data_attr_ids and not any(c in data.columns for c in _IDENTITY_COLS):
        # attrs 单标的身份物化为身份列,走按标的合并而非日期广播
        data = data.copy()
        data['symbol'] = str(_data_attr_ids[0])
    elif _chunk_attr_ids and _data_attr_ids and any(
            not _sm_attrs(str(a), str(b))
            for a in _chunk_attr_ids for b in _data_attr_ids):
        raise ValueError('chunk/source attrs身份不一致拒绝合并')
    _src_sym = next((c for c in ('symbol','code','stock_code','ts_code') if c in data.columns), None)
    _chk_sym = next((c for c in ('symbol','code','stock_code','ts_code') if c in chunk.columns), None)
    # 全身份列互核:任一身份列空/冲突整批拒绝,不静默吞 NaN 身份行
    from core.symbol_identity import identity_conflict as _ic170
    for _df170,_name170 in ((chunk,'chunk'),(data,'source')):
        _cols170=[c for c in ('symbol','code','stock_code','ts_code') if c in _df170.columns]
        if _cols170:
            for _i170 in range(len(_df170)):
                _vals170=[_df170[c].iloc[_i170] for c in _cols170]
                if any(v is None or (isinstance(v, float) and pd.isna(v))
                       or str(v).strip() in _MISSING_ID for v in _vals170) or _ic170(_vals170):
                    raise ValueError(f'{_name170}身份列空/冲突拒绝合并: {_vals170!r}')
    _common170=[c for c in ('symbol','code','stock_code','ts_code') if c in chunk.columns and c in data.columns]
    for _c170 in _common170:
        _sv=set(data[_c170].dropna().astype(str)); _cv=set(chunk[_c170].dropna().astype(str))
        from core.symbol_identity import symbols_match as _sm170
        if not _sv or not all(any(_sm170(_a,_b) for _b in _cv) for _a in _sv):
            raise ValueError(f'源身份列{_c170}与K线不一致拒绝合并')
    if _src_sym:
        if not _chk_sym:
            if _chunk_attr_ids:
                _src_vals0 = set(data[_src_sym].dropna().astype(str))
                if _src_vals0 and all(any(_sm_attrs(_a, str(_b)) for _b in _chunk_attr_ids)
                                      for _a in _src_vals0):
                    if data.index.has_duplicates:
                        raise ValueError('源数据索引重复,拒绝合并行爆炸')
                    _fd = data.drop(columns=[c for c in _IDENTITY_COLS if c in data.columns])
                    return chunk.join(_fd.loc[_fd.index.isin(chunk.index)].add_prefix(prefix), how='left')
            raise ValueError('源数据带标的身份但K线无身份列/attrs身份,拒绝广播合并')
        _src_vals = set(data[_src_sym].dropna().astype(str))
        _chk_vals = set(chunk[_chk_sym].dropna().astype(str))
        from core.symbol_identity import symbols_match as _sm2
        if not _src_vals or not all(any(_sm2(_a, _b) for _b in _chk_vals) for _a in _src_vals):
            raise ValueError(f'源标的{_src_vals}与K线标的{_chk_vals}不一致,拒绝错票合并')
        # 按(日期,标的)合并
        _left = chunk.reset_index().rename(columns={'index':'_date'})
        _date_col = _left.columns[0]
        _right = data.reset_index().rename(columns={'index':'_date'})
        _right = _right.rename(columns={_src_sym:'_sym'})
        # 规范键合并:600000 与 600000.SH 同票可合,错市场键不同不串
        _left['_sym'] = _identity_group_keys(chunk)
        _right['_sym'] = _identity_group_keys(data)
        if any(k is None for k in _left['_sym']) or any(k is None for k in _right['_sym']):
            raise ValueError('合并身份键未知整批拒绝')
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
_EPOCH_UNITS = {'s': 's', 'sec': 's', 'seconds': 's', 'ms': 'ms',
                'millis': 'ms', 'us': 'us', 'ns': 'ns'}


def _time_col_unit(name):
    """时间列判定(精确名/后缀,子串不算:candidate 含 date 不是时间列)。

    返回 epoch 单位('s'/'ms'/'us'/'ns')、'' 表示普通日期列、None 非时间列。
    timestamp_ms 等数值 epoch 须按单位解析,不能当 ns 解析成 1970。
    """
    _n = str(name).strip().lower()
    if _n in _TIME_COL_NAMES:
        return ''
    for _suf, _unit in _EPOCH_UNITS.items():
        if _n.endswith('_' + _suf):
            _base = _n[:-(len(_suf) + 1)]
            if _base in _TIME_COL_NAMES or _base.endswith(
                    ('_date', '_datetime', '_timestamp', '_time')):
                return _unit
    if _n.endswith(('_date', '_datetime', '_timestamp', '_time')):
        return ''
    return None


def _all_time_series(df):
    """全部业务时间列+DatetimeIndex;RangeIndex不解析成1970;重复列按位置取。"""
    out = {}
    _seen = {}
    for _i, _c in enumerate(df.columns):
        _col = df.iloc[:, _i]
        _unit = _time_col_unit(_c)
        if _unit is None and not pd.api.types.is_datetime64_any_dtype(_col):
            continue
        _name = str(_c)
        _seen[_name] = _seen.get(_name, 0) + 1
        _key = _name if _seen[_name] == 1 else f'{_name}#{_seen[_name]}'
        if _unit:
            _num = pd.to_numeric(_col, errors='coerce')
            _parsed = pd.to_datetime(_num, unit=_unit, errors='coerce')
        elif pd.api.types.is_numeric_dtype(_col) and _unit == '':
            # 纯数值日期:YYYYMMDD 或按量级唯一落入 1990-2100 的 epoch 单位;
            # 无法唯一判定标 NaT 未评估,不当 ns 解析成 1970 冒充
            _num = pd.to_numeric(_col, errors='coerce')
            _vals = _num.dropna()
            _parsed = None
            if len(_vals) and bool(((_vals >= 19000101) & (_vals <= 21001231)
                                    & (_vals % 1 == 0)).all()):
                _cand = pd.to_datetime(_vals.astype('int64').astype(str),
                                       format='%Y%m%d', errors='coerce')
                if _cand.notna().all():
                    _parsed = pd.Series(pd.NaT, index=df.index,
                                        dtype='datetime64[ns]')
                    _parsed.loc[_vals.index] = _cand.values
            if _parsed is None and len(_vals):
                for _u, _lo, _hi in (('s', 631152000, 4102444800),
                                     ('ms', 631152000000, 4102444800000),
                                     ('us', 631152000000000, 4102444800000000),
                                     ('ns', 631152000000000000, 4102444800000000000)):
                    if bool(((_vals >= _lo) & (_vals <= _hi)).all()):
                        _parsed = pd.to_datetime(_num, unit=_u, errors='coerce')
                        break
            if _parsed is None:
                _parsed = pd.Series(pd.NaT, index=df.index,
                                    dtype='datetime64[ns]')
            out[_key] = pd.Series(pd.DatetimeIndex(_parsed).values,
                                  index=df.index) \
                if not isinstance(_parsed, pd.Series) else \
                pd.Series(_parsed.values, index=df.index)
            continue
        else:
            _parsed = pd.to_datetime(_col, errors='coerce')
        out[_key] = pd.Series(pd.DatetimeIndex(_parsed).values, index=df.index) \
            if not isinstance(_parsed, pd.Series) else \
            pd.Series(_parsed.values, index=df.index)
    if isinstance(df.index, pd.DatetimeIndex):
        out['__index__'] = pd.Series(df.index, index=df.index)
    return out

def _time_series_problems(df):
    """逐列未来/NaT/重复/乱序 + 全列互核,返回问题标签列表。"""
    problems = []
    tmap = _all_time_series(df)
    if not tmap:
        return ['no_time_column'], tmap
    _sym = next((c for c in ('symbol', 'code', 'stock_code', 'ts_code') if c in df.columns), None)
    _id_keys = _identity_group_keys(df)
    if _id_keys is not None and any(k is None for k in _id_keys):
        problems.append('identity_conflict_or_unknown')
    for _name, _t in tmap.items():
        if _t.isna().any():
            problems.append(f'{_name}_unparseable')
        if _t.notna().any():
            from core.future_gate import axis_has_future as _ahf221
            if _ahf221(_t, date_only=str(_name).lower().split('#')[0] in ('date','trade_date','report_date','announce_date','announcement_date','disclosure_date','release_date')):
                problems.append(f'{_name}_future')
        _dup = (pd.DataFrame({'_k':_id_keys,'_t':_t.values}).duplicated().any() if _id_keys is not None
                else df.assign(_t=_t.values).duplicated(subset=[_sym, '_t']).any() if _sym else _t.duplicated().any())
        if _dup:
            problems.append(f'{_name}_duplicated')
        # 乱序:有symbol按组内,无则整体降序步
        if _id_keys is not None:
            _tmp = pd.DataFrame({'_k':_id_keys,'_t':_t.values})
            _desc = _tmp.groupby('_k', sort=False)['_t'].apply(
                lambda x: bool((x.diff() < pd.Timedelta(0)).any()))
            if bool(_desc.any()):
                problems.append(f'{_name}_descending')
        elif _sym:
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
    _dup_cols = sorted({str(c) for c in df.columns[df.columns.duplicated()]})
    if _dup_cols:
        return DataValidationResult(
            is_valid=False,
            errors=[f'重复列未评估:{",".join(_dup_cols)}'], warnings=[])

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

_FFILL_DEFAULT_DAYS = {'fundamental': 120, 'macro': 45, 'sentiment': 7}

def align_and_process_data(kdata, freq='D', method='ffill',
                           availability_lag_days: int = 0,
                           max_ffill_days=None, data_kind=None):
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
    if max_ffill_days is None:
        # 保守默认:基本面120d(约一季+披露)/宏观45d/情绪7d/未知类型30d
        max_ffill_days = _FFILL_DEFAULT_DAYS.get(data_kind, 30)
    if isinstance(max_ffill_days, bool) or not isinstance(max_ffill_days, int) \
            or not 0 <= max_ffill_days <= 3650:
        raise ValueError('max_ffill_days须0..3650整数')
    if freq != 'D':
        raise ValueError(f'仅支持日网格freq=D,拒绝忽略参数: {freq}')
    if not isinstance(kdata.index, pd.DatetimeIndex):
        raise ValueError('align须DatetimeIndex,拒绝按行序对齐')
    if kdata.index.isna().any():
        raise ValueError('align索引含NaT拒绝')
    _tz=kdata.index.tz
    _now=pd.Timestamp.now(tz=_tz) if _tz is not None else pd.Timestamp.now()
    from core.future_gate import axis_has_future as _ahf221, future_mask as _fm221
    if _ahf221(kdata.index):
        raise ValueError('align未来索引拒绝(未来数据不进日网格)')
    _idk=_identity_group_keys(kdata)
    if _idk is not None:
        if any(k is None for k in _idk):
            raise ValueError('align身份冲突/未知行拒绝')
        if len(set(_idk))>1:
            raise ValueError('align多标的panel拒绝跨标的ffill,须逐标的对齐')
        if pd.DataFrame({'k':_idk,'t':kdata.index}).duplicated().any():
            raise ValueError('align同标的日期重复拒绝')
    elif kdata.index.has_duplicates:
        raise ValueError('align日期重复拒绝')
    data = kdata.sort_index()
    if availability_lag_days:
        data = data.copy()
        data.index = data.index + pd.Timedelta(days=availability_lag_days)
    # lag 后再查未来:生效日被推到未来的观测尚未可用,不得进网格冒充
    # 当前值;日网格口径日期>今天即未来行,剔除计数标degraded
    _future_mask = _fm221(data.index, date_only=True)
    _future_dropped = int(_future_mask.sum())
    if _future_dropped:
        data = data[~_future_mask]
        if data.empty:
            _empty = data.copy()
            _empty.attrs = dict(getattr(kdata, 'attrs', {}) or {})
            _empty.attrs.update(degraded=True,
                                future_lag_rows_dropped=_future_dropped)
            return _empty
    if (data.index.max()-data.index.min()).days > 36500:
        raise ValueError('对齐跨度超100年拒绝物化无界日网格')
    _grid_end = min(data.index.max(), _now.normalize())  # 网格截到今日,不推未来
    daily = pd.date_range(start=data.index.min(), end=_grid_end,
                          freq='D')
    # ffill only: value known on day t comes from observations effective
    # on/before t. 超 max_ffill_days 的陈旧填充置 NaN 并计数 degraded,
    # 多年旧低频值不得冒充当前有效。
    if method != 'ffill':
        _none_out = data.reindex(daily)
        _none_out.attrs = dict(getattr(data, 'attrs', {}) or {})
        _none_out.attrs['future_lag_rows_dropped'] = _future_dropped
        if _future_dropped:
            _none_out.attrs['degraded'] = True
        return _none_out
    _out = data.reindex(daily, method='ffill')
    _obs_date = pd.Series(data.index, index=data.index).reindex(daily, method='ffill')
    _age_days = (pd.Series(daily, index=daily) - _obs_date).dt.days
    _stale = _age_days > max_ffill_days
    _value_cols = [c for c in _out.columns
                   if c not in _IDENTITY_COLS
                   and c not in ('date', 'datetime', 'trade_date', 'timestamp', 'time')]
    _stale_cells = 0
    if _stale.any() and _value_cols:
        _stale_cells = int(_out.loc[_stale, _value_cols].notna().sum().sum())
        _out.loc[_stale, _value_cols] = np.nan
    _out.attrs = dict(getattr(data, 'attrs', {}) or {})
    _out.attrs['future_lag_rows_dropped'] = _future_dropped
    if _future_dropped:
        _out.attrs['degraded'] = True
    _out.attrs['max_ffill_days'] = int(max_ffill_days)
    _out.attrs['stale_ffill_rows'] = int(_stale.sum())
    _out.attrs['stale_ffill_cells'] = _stale_cells
    _out.attrs['ffill_max_age_days'] = int(_age_days.max()) if len(_age_days) else 0
    if _stale_cells:
        _out.attrs['degraded'] = True
    return _out

@retry_on_failure(max_retries=3)
def fetch_fundamental_data_akshare(stock_code: str, use_cache: bool = True) -> pd.DataFrame:
    """
    获取真实财务数据，自动适配akshare接口，并标准化字段。
    返回DataFrame，字段名为：revenue、net_profit、roe、assets、liabilities、profit_margin、debt_to_equity、operating_cash_flow、equity、revenue_yoy。
    """
    try:
        import akshare as ak
        from core.symbol_identity import a_share_market_code as _amc2, symbols_match as _sm2
        _mkt2, _bare2 = _amc2(stock_code)
        if _mkt2 is None:
            raise ValueError(f'基本面身份非法拒绝: {stock_code!r}')
        _expected2 = f'{_bare2}.{_mkt2}'
        def _check_identity(_df):
            for _ic in ('代码','股票代码','code','symbol','stock_code','ts_code','SECUCODE','SECURITY_CODE'):
                if _ic in _df.columns:
                    if any(v is None or str(v).strip() in ('','nan','None') or not _sm2(str(v).strip(), _expected2)
                           for v in _df[_ic]):
                        raise ValueError(f'基本面身份列{_ic}错票/空身份拒绝')
        def _announcement(_df, _row):
            for _ac in ('公告日期','公告日','NOTICE_DATE','announcement_date','announce_date','disclosure_date'):
                if _ac in _df.columns:
                    _v = _row.get(_ac)
                    if _v is None or (isinstance(_v, str) and not _v.strip()):
                        return None
                    _ts = pd.to_datetime(_v, errors='coerce')
                    from core.future_gate import moment_is_future as _mif221
                    if pd.isna(_ts) or _mif221(_ts, date_only=True):
                        raise ValueError('基本面公告日坏日期/未来拒绝')
                    return str(_ts.date())
            return None
        # 优先用stock_financial_abstract
        _got=False
        if hasattr(ak, 'stock_financial_abstract'):
            df = ak.stock_financial_abstract(symbol=_bare2)
            if df is not None and not df.empty:
                _check_identity(df)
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
                result['symbol'] = _expected2
                result['code'] = _bare2
                result['report_period'] = _period
                result['report_period_known'] = _period is not None
                result['announcement_date'] = _announcement(df, row)
                result['pit_known'] = result['announcement_date'] is not None
                result['degraded'] = not result['pit_known'] or _period is None
                result['degraded_reason'] = ('pit_unknown_no_announcement_date'
                    if not result['pit_known'] else None)
                _core = ('revenue', 'net_profit', 'assets', 'liabilities', 'equity')
                import math as _m
                for c in _core:
                    try: result[c]=float(result[c])
                    except Exception: raise ValueError('fundamental core fields missing, refuse zero-fill')
                    if not _m.isfinite(result[c]): raise ValueError('fundamental core nonfinite')
                if not (float(result['assets']) > 0):
                    raise ValueError('fundamental assets<=0, refuse fabricated row')
                _out = pd.DataFrame([result])
                _out.attrs.update({'symbol': _expected2, 'code': _bare2, 'market': _mkt2,
                                   'degraded': bool(result['degraded']),
                                   'pit_known': bool(result['pit_known']),
                                   'degraded_reason': result['degraded_reason']})
                return _out
        if not _got and hasattr(ak, 'stock_financial_analysis_indicator'):
            df = ak.stock_financial_analysis_indicator(symbol=_bare2)
            if df is not None and not df.empty:
                _check_identity(df)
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
                result['symbol'] = _expected2
                result['code'] = _bare2
                result['report_period'] = str(row.get('_rd').date()) if _dc1 and pd.notna(row.get('_rd')) else None
                result['report_period_known'] = result['report_period'] is not None
                result['announcement_date'] = _announcement(df, row)
                result['pit_known'] = result['announcement_date'] is not None
                result['degraded'] = True
                result['degraded_reason'] = 'fundamental_fallback_no_pit' if not result['pit_known'] else 'fundamental_fallback'
                _out = pd.DataFrame([result])
                _out.attrs.update({'symbol': _expected2, 'code': _bare2, 'market': _mkt2,
                                   'degraded': True, 'pit_known': bool(result['pit_known']),
                                   'degraded_reason': result['degraded_reason']})
                return _out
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
        'errors': [],
        'freshness': None,
        'duplicate_columns': [],
    }
    # 重复列:披露并封顶,内部按位置改名评估不崩(df[col] 返 DataFrame 会炸)
    _dup = sorted({str(c) for c in df.columns[df.columns.duplicated()]})
    if _dup:
        report['duplicate_columns'] = _dup
        report['errors'].append(f"duplicate_columns:{','.join(_dup)}")
        report['quality_score'] = min(report['quality_score'], 59)
        _seen = {}
        _cols = []
        for _c in df.columns:
            _seen[_c] = _seen.get(_c, 0) + 1
            _cols.append(_c if _seen[_c] == 1 else f'{_c}__dup{_seen[_c]}')
        df = df.copy()
        df.columns = _cols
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
            _bool_mask = df[_c].map(lambda _x: isinstance(_x, (bool, np.bool_)))
            _bool_ratio = float(_bool_mask.mean()) if len(df) else 0.0
            if _bool_ratio > 0:
                report['type_errors'][_c] = 'bool'
                report['errors'].append(f'{_c}_bool_values_ratio_{_bool_ratio:.4f}')
                report['quality_score'] = min(
                    report['quality_score'], 10 if _bool_ratio > 0.3 else 59)
            _v = pd.to_numeric(df[_c], errors='coerce')
            _bad = float(((~np.isfinite(_v) | (_v <= 0)) | _bool_mask).mean())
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
        # 新鲜度:最新时间距今分档扣分+披露,陈旧数据不冒充满分当前数据
        _latest_by_col = {}
        for _name, _t in _tmap.items():
            _valid = _t.dropna()
            if len(_valid):
                _latest_by_col[_name] = _valid.max()
        if _latest_by_col:
            _latest = max(_latest_by_col.values())
            _tz = getattr(_latest, 'tzinfo', None)
            _now = pd.Timestamp.now(tz=_tz) if _tz is not None else pd.Timestamp.now()
            _age_days = float((_now - _latest).total_seconds() / 86400.0)
            _stale = _age_days > 7
            report['freshness'] = {
                'latest': str(_latest),
                'age_days': round(_age_days, 3),
                'stale': bool(_stale),
                'threshold_days': 7,
                'latest_by_column': {k: str(v) for k, v in _latest_by_col.items()},
            }
            if _age_days > 365:
                report['errors'].append(f'data_stale_over_365d:{_age_days:.0f}d')
                report['quality_score'] = min(report['quality_score'], 59)
            elif _age_days > 180:
                report['warnings'].append(f'data_stale:{_age_days:.0f}d')
                report['quality_score'] -= 20
            elif _age_days > 30:
                report['warnings'].append(f'data_stale:{_age_days:.0f}d')
                report['quality_score'] -= 10
            elif _age_days > 7:
                report['warnings'].append(f'data_stale:{_age_days:.0f}d')
                report['quality_score'] -= 5
        else:
            report['freshness'] = {'latest': None, 'age_days': None,
                                   'stale': None, 'threshold_days': 7,
                                   'latest_by_column': {}}
    report['is_valid'] = not report['errors'] and report['quality_score'] >= 60
    if len(df) == 0:
        report['quality_score'] = 0
        report['errors'].append('empty_dataframe')
        report['is_valid'] = False
    report['quality_score'] = max(0, min(100, report['quality_score']))
    # 预处理修正记录（留空，后续补充）
    return report
