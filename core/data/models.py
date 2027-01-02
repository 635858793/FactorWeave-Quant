"""
数据模型定义

定义标准的数据结构，用于在不同层之间传递数据。
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Optional, List, Dict, Any
import pandas as pd

import math as _math
from datetime import date as _date, timedelta as _timedelta

def _finite_nonbool(value, name, *, min_value=None, positive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not _math.isfinite(value):
        # Decimal / numpy 标量
        from decimal import Decimal as _Dec
        if isinstance(value, _Dec) and value.is_finite():
            value = float(value)
        elif type(value).__module__.startswith('numpy') and type(value).__name__ not in ('bool_', 'bool'):
            try:
                value = float(value)
            except (TypeError, ValueError, OverflowError):
                raise ValueError(f"{name}须有限非bool数值: {value!r}")
            if not _math.isfinite(value):
                raise ValueError(f"{name}须有限非bool数值: {value!r}")
        else:
            raise ValueError(f"{name}须有限非bool数值: {value!r}")
    _f = float(value)
    if positive and _f <= 0:
        raise ValueError(f"{name}须为正数: {value!r}")
    if min_value is not None and _f < min_value:
        raise ValueError(f"{name}不得小于{min_value}: {value!r}")
    return _f

def _nonempty_str(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name}须非空字符串: {value!r}")
    return value.strip()

def _check_not_future(value, name):
    """日期不未来(容忍1天时区差);返回原值。"""
    if value is None:
        return value
    if isinstance(value, datetime):
        from core.future_gate import moment_is_future as _mif221
        if _mif221(value):
            raise ValueError(f"{name}不得为未来日期: {value!r}")
    elif isinstance(value, _date):
        from core.future_gate import moment_is_future as _mif221
        if _mif221(value):
            raise ValueError(f"{name}不得为未来日期: {value!r}")
    else:
        raise ValueError(f"{name}须datetime/date: {value!r}")
    return value

def _check_ohlc(o, h, l, c, prefix=""):
    if h < max(o, c) or l > min(o, c) or h < l:
        raise ValueError(f"{prefix}OHLC关系非法: open={o} high={h} low={l} close={c}")


@dataclass
class StockInfo:
    """股票基本信息"""
    code: str                    # 股票代码
    name: str                    # 股票名称
    market: str                  # 市场（sh/sz）
    industry: Optional[str] = None      # 行业
    sector: Optional[str] = None        # 板块
    list_date: Optional[datetime] = None  # 上市日期
    market_cap: Optional[float] = None   # 市值
    pe_ratio: Optional[float] = None     # 市盈率
    pb_ratio: Optional[float] = None     # 市净率
    is_favorite: bool = False           # 是否为自选股

    def __post_init__(self):
        from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
        self.code = _nonempty_str(self.code, 'code')
        # name/market缺失归一unknown披露,不丢弃整行;非字符串仍拒绝
        for _f in ('name', 'market'):
            _v = getattr(self, _f)
            if _v is None or (isinstance(_v, str) and not _v.strip()):
                setattr(self, _f, 'unknown')
            elif not isinstance(_v, str):
                raise ValueError(f"{_f}须字符串: {_v!r}")
            else:
                setattr(self, _f, _v.strip())
        for _f in ('industry', 'sector'):
            _v = getattr(self, _f)
            if _v is not None and not isinstance(_v, str):
                raise ValueError(f"{_f}须字符串或None: {_v!r}")
        # code-market互核:A股6位码后缀/代码段与market冲突拒绝,垃圾后缀拒绝
        _alias = {'SH': 'SH', 'SSE': 'SH', 'SHANGHAI': 'SH', 'SZ': 'SZ', 'SZSE': 'SZ',
                  'SHENZHEN': 'SZ', 'BJ': 'BJ', 'BSE': 'BJ', 'BEIJING': 'BJ'}
        _mkt = _alias.get(self.market.strip().upper()) if self.market != 'unknown' else None
        if self.market != 'unknown' and _mkt is None and len(self.code.split('.')[0]) == 6 \
                and self.code.split('.')[0].isdigit():
            raise ValueError(f"market非法: {self.market!r}")
        try:
            from core.symbol_identity import parse_symbol, a_share_market_code, identity_conflict
            _pm, _pc = parse_symbol(self.code)
            if _pm == 'CONFLICT' or not _pc:
                raise ValueError(f"code身份非法: {self.code!r}")
            if len(_pc) == 6 and _pc.isdigit():
                if _pm is not None and _pm not in ('SH', 'SZ', 'BJ'):
                    raise ValueError(f"code市场后缀非法: {self.code!r}")
                from core.quant_rules import infer_market as _infer
                _am = _infer(_pc)  # 未知代码段(可转债等)不拒,只拒与后缀/market冲突
                if _am is not None and _pm is not None and _pm != _am:
                    raise ValueError(f"code与代码段市场冲突: {self.code!r}")
                _eff = _pm or _am
                if _mkt is not None and _eff is not None and _mkt != _eff:
                    raise ValueError(f"code-market不一致: {self.code!r} vs {self.market!r}")
            elif _mkt is not None and _pm is not None and _pm in ('SH', 'SZ', 'BJ') and _pm != _mkt:
                raise ValueError(f"code-market不一致: {self.code!r} vs {self.market!r}")
        except ImportError:
            pass
        _check_not_future(self.list_date, 'list_date')
        if self.market_cap is not None:
            self.market_cap = _finite_nonbool(self.market_cap, 'market_cap', min_value=0)
        for _f in ('pe_ratio', 'pb_ratio'):
            if getattr(self, _f) is not None:
                setattr(self, _f, _finite_nonbool(getattr(self, _f), _f))
        if not _ivb(self.is_favorite):
            raise ValueError(f"is_favorite须布尔: {self.is_favorite!r}")
        self.is_favorite = _sb(self.is_favorite)

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'code': self.code,
            'name': self.name,
            'market': self.market,
            'industry': self.industry,
            'sector': self.sector,
            'list_date': self.list_date,
            'market_cap': self.market_cap,
            'pe_ratio': self.pe_ratio,
            'pb_ratio': self.pb_ratio,
            'is_favorite': self.is_favorite
        }

@dataclass
class KlineData:
    """K线数据"""
    stock_code: str              # 股票代码
    period: str                  # 周期（1m/5m/15m/30m/1H/D/W/M）
    data: pd.DataFrame           # K线数据（OHLCV）
    start_date: Optional[datetime] = None  # 开始日期
    end_date: Optional[datetime] = None    # 结束日期
    count: Optional[int] = None           # 数据条数

    def __post_init__(self):
        """数据验证:身份/数值/OHLC/量额/日期/count一致/df身份互核/深拷贝"""
        self.stock_code = _nonempty_str(self.stock_code, 'stock_code')
        self.period = _nonempty_str(self.period, 'period')
        # period须可normalize(lower后尝试),未知周期拒绝不贴标签;归一为规范值
        try:
            from core.plugin_types import Period as _Period
            _norm = None
            for _cand in (self.period, self.period.lower(), self.period.upper()):
                try:
                    _norm = _Period.normalize(_cand); break
                except Exception:
                    continue
            if _norm is None:
                raise ValueError(f"period非法: {self.period!r}")
            self.period = _norm
        except ImportError:
            pass
        # stock_code身份:前后缀冲突/垃圾后缀拒绝
        try:
            from core.symbol_identity import parse_symbol as _ps
            _pm, _pc = _ps(self.stock_code)
            if _pm == 'CONFLICT' or not _pc:
                raise ValueError(f"stock_code身份非法: {self.stock_code!r}")
            if _pm is not None and len(_pc) == 6 and _pc.isdigit() and _pm not in ('SH', 'SZ', 'BJ'):
                raise ValueError(f"stock_code市场后缀非法: {self.stock_code!r}")
        except ImportError:
            pass
        if not isinstance(self.data, pd.DataFrame):
            raise ValueError(f"data须DataFrame: {type(self.data).__name__}")
        self.data = self.data.copy(deep=True)
        _n = len(self.data)
        if self.count is not None:
            if isinstance(self.count, bool) or not isinstance(self.count, int) or self.count < 0:
                raise ValueError(f"count须非负整数: {self.count!r}")
            if self.count != _n:
                raise ValueError(f"count与data行数不一致: count={self.count} len={_n}")
        else:
            self.count = _n
        _check_not_future(self.start_date, 'start_date')
        _check_not_future(self.end_date, 'end_date')
        if self.start_date is not None and self.end_date is not None:
            try:
                if self.start_date > self.end_date:
                    raise ValueError("start_date晚于end_date")
            except TypeError:
                raise ValueError("start_date/end_date不可比较")
        # 空表同样核 required columns 与 attrs 身份:空表不得绕过
        # 身份/结构校验冒充该标的的合法空结果
        required_columns = ['open', 'high', 'low', 'close', 'volume']
        missing_columns = [c for c in required_columns if c not in self.data.columns]
        if missing_columns:
            raise ValueError(f"Missing required columns: {missing_columns}")
        # df身份列互核:任一身份列每值须与stock_code一致(裸码/带后缀互认,后缀冲突拒绝)
        def _id_match(_v):
            if _v is None or (isinstance(_v, float) and _math.isnan(_v)):
                return False
            if not str(_v).strip():
                return False
            try:
                from core.symbol_identity import identity_conflict
                return not identity_conflict([_v, self.stock_code])
            except ImportError:
                return str(_v).strip().upper() == self.stock_code.strip().upper()
        for _ic in ('symbol', 'stock_code', 'code', 'ts_code'):
            if _ic in self.data.columns:
                if not all(_id_match(_v) for _v in self.data[_ic]):
                    raise ValueError(f"df身份列{_ic}与stock_code不一致")
        # attrs身份与stock_code互核(空表同样核,不得带错标的attrs交付)
        _attrs = getattr(self.data, 'attrs', {}) or {}
        for _ak in ('symbol', 'stock_code', 'code', 'ts_code'):
            if _attrs.get(_ak) is not None and not _id_match(_attrs[_ak]):
                raise ValueError(f"df attrs.{_ak}与stock_code不一致")
        if _n == 0:
            # 合法空表:结构/身份已核;标degraded披露无数据不冒充完整
            self.data.attrs['degraded'] = True
            self.data.attrs['empty'] = True
            return
        _num = {}
        for _c in ('open', 'high', 'low', 'close', 'volume', 'amount'):
            if _c not in self.data.columns:
                continue
            if any(isinstance(_v, bool) or type(_v).__name__ in ('bool_', 'bool')
                   for _v in self.data[_c]):
                raise ValueError(f"df数值列{_c}含bool非法")
            _vals = pd.to_numeric(self.data[_c], errors='coerce')
            if _vals.isna().any() or not _vals.map(_math.isfinite).all():
                raise ValueError(f"df数值列{_c}含非有限/不可解析值")
            _num[_c] = _vals.astype(float)
        if (_num['open'] <= 0).any() or (_num['high'] <= 0).any() or (_num['low'] <= 0).any() or (_num['close'] <= 0).any():
            raise ValueError("OHLC须为正价")
        if ((_num['high'] < _num['open']) | (_num['high'] < _num['close'])
                | (_num['low'] > _num['open']) | (_num['low'] > _num['close'])
                | (_num['high'] < _num['low'])).any():
            raise ValueError("df OHLC关系非法")
        if (_num['volume'] < 0).any():
            raise ValueError("volume不得为负")
        if 'amount' in _num and (_num['amount'] < 0).any():
            raise ValueError("amount不得为负")
        _datecols = [c for c in ('datetime', 'date', 'timestamp', 'trade_date')
                     if c in self.data.columns]
        _parsed = {}
        for _dc in _datecols:
            if any(isinstance(_v, bool) for _v in self.data[_dc]):
                raise ValueError(f"df日期列{_dc}含bool非法")
            _t = pd.to_datetime(self.data[_dc], errors='coerce')
            if _t.isna().any():
                raise ValueError(f"df日期列{_dc}含不可解析日期")
            from core.future_gate import axis_has_future as _ahf221
            if _ahf221(_t, date_only=_dc in ('date','trade_date','report_date','announce_date')):
                raise ValueError(f"df日期列{_dc}含未来日期")
            _parsed[_dc] = _t
        if _datecols:
            _first = _parsed[_datecols[0]]
            for _dc in _datecols[1:]:
                if not ((_parsed[_dc] == _first)
                        | (_parsed[_dc].dt.normalize() == _first.dt.normalize())).all():
                    raise ValueError("df多日期列冲突")
            if _first.duplicated().any() or not _first.is_monotonic_increasing:
                raise ValueError("df日期重复/非单调递增")
            # start/end与实际数据互核:声明范围不得与内容错配
            _lo, _hi = _first.min(), _first.max()
            def _as_ts(_v):
                _t = pd.Timestamp(_v)
                return _t.tz_localize(None) if _t.tzinfo is not None else _t
            _lo_n = _lo.tz_localize(None) if getattr(_lo, 'tzinfo', None) else _lo
            _hi_n = _hi.tz_localize(None) if getattr(_hi, 'tzinfo', None) else _hi
            if self.start_date is not None and _as_ts(self.start_date) > _lo_n:
                raise ValueError("start_date晚于数据首日,范围与内容错配")
            if self.end_date is not None and _as_ts(self.end_date) < _hi_n.normalize():
                raise ValueError("end_date早于数据末日,范围与内容错配")
            if self.start_date is None:
                self.start_date = _first.min()
            if self.end_date is None:
                self.end_date = _first.max()
        # attrs身份与stock_code互核
        _attrs = getattr(self.data, 'attrs', {}) or {}
        for _ak in ('symbol', 'stock_code', 'code', 'ts_code'):
            if _attrs.get(_ak) is not None and not _id_match(_attrs[_ak]):
                raise ValueError(f"df attrs.{_ak}与stock_code不一致")

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'stock_code': self.stock_code,
            'period': self.period,
            'data': self.data.to_dict('records') if self.data is not None else [],
            'start_date': self.start_date,
            'end_date': self.end_date,
            'count': self.count
        }

@dataclass
class MarketData:
    """市场数据"""
    date: datetime               # 日期
    index_code: str             # 指数代码
    index_name: str             # 指数名称
    open: float                 # 开盘价
    high: float                 # 最高价
    low: float                  # 最低价
    close: float                # 收盘价
    volume: float               # 成交量
    amount: float               # 成交额
    change: Optional[float] = None       # 涨跌额
    change_pct: Optional[float] = None   # 涨跌幅

    def __post_init__(self):
        _check_not_future(self.date, 'date')
        if self.date is None:
            raise ValueError("date不得为空")
        self.index_code = _nonempty_str(self.index_code, 'index_code')
        self.index_name = _nonempty_str(self.index_name, 'index_name')
        self.open = _finite_nonbool(self.open, 'open', positive=True)
        self.high = _finite_nonbool(self.high, 'high', positive=True)
        self.low = _finite_nonbool(self.low, 'low', positive=True)
        self.close = _finite_nonbool(self.close, 'close', positive=True)
        _check_ohlc(self.open, self.high, self.low, self.close)
        self.volume = _finite_nonbool(self.volume, 'volume', min_value=0)
        self.amount = _finite_nonbool(self.amount, 'amount', min_value=0)
        for _f in ('change', 'change_pct'):
            if getattr(self, _f) is not None:
                setattr(self, _f, _finite_nonbool(getattr(self, _f), _f))
        # change/change_pct与close互核:昨收=close-change须为正,涨跌幅须对得上(百分/小数任一口径)
        if self.change is not None and self.close - self.change <= 0:
            raise ValueError("change与close矛盾:昨收非正")
        if self.change_pct is not None and self.change_pct <= -100:
            raise ValueError("change_pct<=-100%不可能")
        if self.change is not None and self.change_pct is not None:
            if (self.change > 0) != (self.change_pct > 0) or (self.change < 0) != (self.change_pct < 0):
                raise ValueError("change与change_pct符号矛盾")
            _prev = self.close - self.change
            _pct = self.change / _prev * 100
            if abs(self.change_pct - _pct) > max(0.15, abs(_pct) * 0.05) \
                    and abs(self.change_pct - _pct / 100) > max(0.0015, abs(_pct) * 0.0005):
                raise ValueError(f"change_pct与change/close不一致: {self.change_pct} vs {_pct:.4f}%")

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'date': self.date,
            'index_code': self.index_code,
            'index_name': self.index_name,
            'open': self.open,
            'high': self.high,
            'low': self.low,
            'close': self.close,
            'volume': self.volume,
            'amount': self.amount,
            'change': self.change,
            'change_pct': self.change_pct
        }

@dataclass
class QueryParams:
    """查询参数（优化：支持多资产类型）"""
    stock_code: str
    period: str = 'D'
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None
    count: Optional[int] = None
    asset_type: Optional['AssetType'] = None
    adjustment: Optional[str] = None  # none/qfq/hfq;此前无此字段,缓存键贴标签但取数不传(错价缓存)
    data_source: Optional[str] = None
    _validation_errors: list = None

    def __post_init__(self):
        self._validation_errors = []
        # period归一在构造期完成;validate()纯校验不mutate入参字段
        if isinstance(self.period, str):
            try:
                self.period = self._normalize_period(self.period)
            except Exception:
                pass  # 非法周期保留原值,由validate()拒绝披露

    def validate(self) -> bool:
        """验证参数并提供详细错误信息"""
        self._validation_errors = []

        if not isinstance(self.stock_code, str) or not self.stock_code.strip():
            self._validation_errors.append(f"股票代码不能为空: {self.stock_code}")
            return False

        stock_code = str(self.stock_code).strip()
        if not stock_code or stock_code != self.stock_code or len(stock_code) > 64:
            self._validation_errors.append(f"股票代码非法: '{self.stock_code}'")
            return False
        # 身份校验:前后缀冲突/垃圾后缀/A股后缀与代码段冲突拒绝
        try:
            from core.symbol_identity import (
                parse_symbol, is_valid_identity_value, a_share_market_code)
            if not is_valid_identity_value(stock_code):
                self._validation_errors.append(f"股票代码身份非法: '{stock_code}'")
                return False
            _pm, _pc = parse_symbol(stock_code)
            if _pm == 'CONFLICT' or not _pc:
                self._validation_errors.append(f"股票代码身份冲突: '{stock_code}'")
                return False
            if _pm is not None and len(_pc) == 6 and _pc.isdigit():
                if _pm not in ('SH', 'SZ', 'BJ') \
                        or a_share_market_code(stock_code)[0] != _pm:
                    self._validation_errors.append(
                        f"股票代码市场后缀非法: '{stock_code}'")
                    return False
        except ImportError:
            pass

        # 不mutate:period归一只做本地校验,不回写self.period
        original_period = self.period
        try:
            normalized_period = self._normalize_period(self.period)
        except Exception:
            self._validation_errors.append(f"无效的周期参数: '{original_period}'")
            return False

        from core.plugin_types import Period
        valid_periods = [p.value for p in Period]
        if normalized_period not in valid_periods:
            self._validation_errors.append(f"无效的周期参数: '{original_period}' -> '{normalized_period}'")
            return False

        if self.count is not None and (isinstance(self.count,bool) or not isinstance(self.count,int) or not (1 <= self.count <= 200000)):
            self._validation_errors.append(f"无效的count: {self.count!r}")
            return False
        # 未来日期门:start/end不得未来(容忍1天时区差),类型非法拒绝
        for _f in ('start_date', 'end_date'):
            _v = getattr(self, _f)
            if _v is not None:
                try:
                    _check_not_future(_v, _f)
                except Exception as _e:
                    self._validation_errors.append(str(_e))
                    return False
        if self.start_date is not None and self.end_date is not None:
            try:
                if self.start_date > self.end_date:
                    self._validation_errors.append("start_date晚于end_date"); return False
            except Exception:
                self._validation_errors.append("日期不可比较"); return False
        if self.adjustment is not None and self.adjustment not in ('none', 'qfq', 'hfq'):
            self._validation_errors.append(f"无效的复权类型: {self.adjustment}")
            return False
        if self.data_source is not None and (not isinstance(self.data_source, str) or not self.data_source.strip()):
            self._validation_errors.append(f"无效的数据源: {self.data_source!r}")
            return False

        if self.asset_type is not None:
            from core.plugin_types import AssetType
            if not isinstance(self.asset_type, AssetType):
                self._validation_errors.append(f"无效的资产类型: {self.asset_type}")
                return False

        return True

    def get_validation_errors(self) -> list:
        """获取验证错误信息"""
        return self._validation_errors.copy() if self._validation_errors else []

    def __str__(self) -> str:
        """友好字符串表示"""
        return (f"QueryParams(stock_code='{self.stock_code}', "
                f"period='{self.period}', "
                f"asset_type={self.asset_type})")

    def _normalize_period(self, period: str) -> str:
        """标准化期间参数 - 使用统一的 Period 枚举类"""
        from core.plugin_types import Period
        return Period.normalize(period)
