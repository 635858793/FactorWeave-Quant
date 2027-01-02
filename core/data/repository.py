from loguru import logger
"""
数据仓库模块

提供统一的数据访问接口，支持多种数据源。
"""

import pandas as pd
from abc import ABC, abstractmethod
from typing import Dict, Any, List, Optional, Union, Tuple
import asyncio
import copy as _copy
import time as _time
from datetime import datetime
from dataclasses import dataclass

# 导入必要的数据模型
from .models import StockInfo, KlineData, MarketData, QueryParams
from core.cache_freshness import is_fresh_ts


# 废弃的DataManager类已删除，功能已集成到UnifiedDataManager
# 请使用: from core.services.unified_data_manager import UnifiedDataManager



def _valid_market_dict(d):
    """指数行情核心字段缺失/非有限/非正不得编0价盖now。"""
    import math as _m
    if not isinstance(d, dict) or not d.get('date'):
        return False
    for _k in ('open','high','low','close'):
        _v = d.get(_k)
        if not isinstance(_v,(int,float)) or isinstance(_v,bool) or not _m.isfinite(_v) or _v <= 0:
            return False
    for _k in ('volume','amount'):
        _v = d.get(_k)
        if _v is not None and (not isinstance(_v,(int,float)) or isinstance(_v,bool) or not _m.isfinite(_v) or _v < 0):
            return False
    # OHLC关系+change/change_pct与close互核
    _o,_h,_l,_c = (float(d[_k]) for _k in ('open','high','low','close'))
    if _h < max(_o,_c) or _l > min(_o,_c) or _h < _l:
        return False
    _ch, _pct = d.get('change'), d.get('change_pct')
    for _v in (_ch, _pct):
        if _v is not None and (isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v)):
            return False
    if _ch is not None and _c - float(_ch) <= 0:
        return False
    if _pct is not None and float(_pct) <= -100:
        return False
    if _ch is not None and _pct is not None:
        if (float(_ch) > 0) != (float(_pct) > 0) or (float(_ch) < 0) != (float(_pct) < 0):
            return False
        _p = float(_ch) / (_c - float(_ch)) * 100
        if abs(float(_pct) - _p) > max(0.15, abs(_p) * 0.05) \
                and abs(float(_pct) - _p / 100) > max(0.0015, abs(_p) * 0.0005):
            return False
    # prev_close/pre_close双列互核(iter222):任一在场须合法,
    # 双在场须等值不得取首;与change/change_pct互核
    _prevs = []
    for _k in ('prev_close', 'pre_close'):
        if _k not in d or d.get(_k) is None:
            continue
        _v = d.get(_k)
        if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                or not _m.isfinite(_v) or _v <= 0:
            return False
        _prevs.append(float(_v))
    if len(_prevs) == 2 and abs(_prevs[0] - _prevs[1]) > max(
            1e-9, _prevs[0] * 1e-9):
        return False
    if _prevs:
        _prev = _prevs[0]
        if _ch is not None and abs(float(_ch) - (_c - _prev)) > max(0.02, _c * 0.001):
            return False
        if _pct is not None:
            _exp_pct = (_c - _prev) / _prev * 100
            if abs(float(_pct) - _exp_pct) > max(0.15, abs(_exp_pct) * 0.05) \
                    and abs(float(_pct) - _exp_pct / 100) > max(
                        0.0015, abs(_exp_pct) * 0.0005):
                return False
    return True


def _receipt_ok(v) -> bool:
    """落库回执统一 core.receipt_ok 全标记互核,只返真bool:
    失败dict(success=0/ok=False/errors/degraded/error_message)裸真值不冒充成功。"""
    if isinstance(v, dict) and v.get('error_message'):
        return False
    if isinstance(v, str) and v.strip().lower() == 'yes':
        return True
    from core.bool_parsing import receipt_ok
    return receipt_ok(v) is True

def _finite_or_none(v):
    import math as _m
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not _m.isfinite(v):
        return None
    return float(v)

def _norm_identity(v):
    if v is None:
        return ''
    try:
        import math as _m
        if isinstance(v, float) and _m.isnan(v):
            return ''
    except Exception:
        pass
    t = str(v).strip().upper()
    return '' if t in ('', 'NAN', 'NONE', 'NAT', '<NA>') else t

def _identity_matches(got, req):
    """完整身份比对:双方带后缀须全等;数据裸代码须与请求裸码一致且前缀推导交易所不冲突。"""
    g, r = _norm_identity(got), _norm_identity(req)
    if not g or not r:
        return False
    if g == r:
        return True
    gb, _, gs = g.partition('.')
    rb, _, rs = r.partition('.')
    gb = gb.split('_')[0]; rb = rb.split('_')[0]
    if gb != rb:
        return False
    if gs and rs:
        return gs == rs
    # 一方裸代码:用代码前缀推导交易所核对另一方后缀,推不出则不证明身份
    suffix = gs or rs
    if not suffix:
        return True
    try:
        from core.quant_rules import infer_market as _infer
        inferred = (_infer(gb) or '').upper()
    except Exception:
        inferred = ''
    # infer_market 可能返回 SH/SZ/BJ 或全称
    alias = {'SH': 'SH', 'SSE': 'SH', 'SHANGHAI': 'SH', 'SZ': 'SZ', 'SZSE': 'SZ',
             'SHENZHEN': 'SZ', 'BJ': 'BJ', 'BSE': 'BJ', 'BEIJING': 'BJ'}
    return bool(inferred) and alias.get(inferred, inferred) == alias.get(suffix, suffix)

def _alias_identity_value(item, keys):
    """身份别名全互核(iter222B):返回 (规范值|None, 是否冲突)。

    键存在但值空/无效/与他别名冲突即冲突,不再 or-chain 取首遮盖;
    全部缺失返回 (None, False)。
    """
    _present = []
    for _k in keys:
        if isinstance(item, dict):
            if _k in item and item.get(_k) is not None:
                _present.append(item.get(_k))
        elif hasattr(item, _k):
            _v = getattr(item, _k)
            if _v is not None:
                _present.append(_v)
    if not _present:
        return None, False
    if any(not isinstance(v, str) or not _norm_identity(v) for v in _present):
        return None, True
    from core.symbol_identity import identity_conflict as _icf_alias
    if _icf_alias(_present):
        return None, True
    return str(_present[0]).strip(), False


def _norm_period(v):
    """周期lower后normalize(Daily/DAILY/1h等),失败None。"""
    from core.plugin_types import Period as _Period
    s = str(v).strip() if v is not None else ''
    for cand in (s, s.lower(), s.upper()):
        try:
            return _Period.normalize(cand)
        except Exception:
            continue
    return None


def _norm_adj(v):
    """复权归一:空/None/nan=none口径;qfq/hfq同义词归一;未知None。"""
    if v is None:
        return 'none'
    t = str(v).strip().lower()
    if t in ('', 'none', 'nan', 'nat', '<na>', 'no', 'raw', 'unadjusted', '0'):
        return 'none'
    if t in ('qfq', 'front', 'forward', 'pre', '前复权'):
        return 'qfq'
    if t in ('hfq', 'back', 'backward', 'post', '后复权'):
        return 'hfq'
    return None


def _validate_kline_identity(df, stock_code, period, adjustment=None):
    """全身份列全行+attrs互核/周期/复权:任一冲突即拒绝。无身份列须有attrs身份出处。"""
    if df is None or getattr(df, 'empty', True):
        return False
    try:
        from core.symbol_identity import validate_identity_columns, identity_conflict
        attrs = getattr(df, 'attrs', {}) or {}
        attr_ids = [attrs[k] for k in ('symbol', 'code', 'stock_code', 'ts_code')
                    if attrs.get(k) is not None and str(attrs.get(k)).strip()]
        if attr_ids and identity_conflict([stock_code] + attr_ids):
            return False
        if any(c in df.columns for c in ('symbol', 'code', 'stock_code', 'ts_code')):
            validate_identity_columns(df, expected=stock_code)
        elif not attr_ids:
            return False
        # 周期:列+attrs全核,lower后normalize
        want = _norm_period(period)
        if want is None:
            return False
        for per_col in (c for c in ('period', 'frequency', 'freq') if c in df.columns):
            for v in df[per_col]:
                if _norm_period(v) != want:
                    return False
        for _ak in ('period', 'frequency', 'freq'):
            if attrs.get(_ak) is not None and _norm_period(attrs[_ak]) != want:
                return False
        # 复权:列+attrs全核,adj none含空值放行口径
        want_adj = _norm_adj(adjustment)
        if want_adj is None:
            return False
        for adj_col in (c for c in ('adj_type', 'adjustment', 'adj') if c in df.columns):
            for v in df[adj_col]:
                if _norm_adj(v) != want_adj:
                    return False
        for _ak in ('adj_type', 'adjustment', 'adj'):
            if attrs.get(_ak) is not None and _norm_adj(attrs[_ak]) != want_adj:
                return False
        return True
    except Exception:
        return False


def _validate_stock_update(stock_code, data):
    """update_stock白名单+类型/有限/身份校验;返回净化dict或None(整批拒绝)。"""
    import math as _m
    from datetime import date as _date
    if not isinstance(stock_code, str) or not stock_code.strip() \
            or not isinstance(data, dict) or not data:
        return None
    _allowed = {'code', 'symbol', 'ts_code', 'stock_code', 'ticker', 'name', 'market',
                'industry', 'sector', 'list_date', 'market_cap', 'pe_ratio',
                'pb_ratio', 'is_favorite'}
    if set(data) - _allowed:
        return None
    out = {}
    for k, v in data.items():
        if k in ('code', 'symbol', 'ts_code', 'stock_code', 'ticker'):
            if not _identity_matches(v, stock_code):
                return None
            out[k] = v
        elif k in ('name', 'market'):
            if not isinstance(v, str) or not v.strip():
                return None
            out[k] = v.strip()
        elif k in ('industry', 'sector'):
            if v is not None and not isinstance(v, str):
                return None
            out[k] = v
        elif k == 'list_date':
            if v is not None and not isinstance(v, (datetime, _date)):
                return None
            if v is not None and (v.date() if isinstance(v, datetime) else v) > _date.today():
                return None
            out[k] = v
        elif k in ('market_cap', 'pe_ratio', 'pb_ratio'):
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float))
                                  or not _m.isfinite(v) or (k == 'market_cap' and v < 0)):
                return None
            out[k] = float(v) if v is not None else None
        elif k == 'is_favorite':
            from core.bool_parsing import strict_bool, is_valid_bool_value
            if not is_valid_bool_value(v):
                return None
            out[k] = strict_bool(v)
    # market与code互核(借StockInfo校验)
    if 'market' in out:
        try:
            StockInfo(code=stock_code, name=out.get('name', 'x'), market=out['market'])
        except Exception:
            return None
    if not any(k not in ('code', 'symbol', 'ts_code', 'stock_code', 'ticker') for k in out):
        return None  # 只有身份键=无实际更新,不假成功
    return out


def _validate_market_update(index_code, data):
    """update_market_data白名单+类型/有限/身份/OHLC-change互核;净化dict或None。"""
    import math as _m
    from datetime import date as _date
    if not isinstance(index_code, str) or not index_code.strip() \
            or not isinstance(data, dict) or not data:
        return None
    _allowed = {'index_code', 'symbol', 'code', 'ts_code', 'index_name', 'date',
                'open', 'high', 'low', 'close', 'volume', 'amount',
                'change', 'change_pct'}
    if set(data) - _allowed:
        return None
    out = {}
    for k, v in data.items():
        if k in ('index_code', 'symbol', 'code', 'ts_code'):
            if not _identity_matches(v, index_code):
                return None
            out[k] = v
        elif k == 'index_name':
            if not isinstance(v, str) or not v.strip():
                return None
            out[k] = v.strip()
        elif k == 'date':
            if not isinstance(v, (datetime, _date)):
                return None
            if (v.date() if isinstance(v, datetime) else v) > _date.today():
                return None
            out[k] = v
        elif k in ('open', 'high', 'low', 'close'):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not _m.isfinite(v) or v <= 0:
                return None
            out[k] = float(v)
        elif k in ('volume', 'amount'):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not _m.isfinite(v) or v < 0:
                return None
            out[k] = float(v)
        elif k in ('change', 'change_pct'):
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not _m.isfinite(v)):
                return None
            out[k] = float(v) if v is not None else None
    if not any(k not in ('index_code', 'symbol', 'code', 'ts_code') for k in out):
        return None
    # 齐全字段时OHLC/change互核(借_valid_market_dict,补齐缺项占位)
    if all(k in out for k in ('open', 'high', 'low', 'close')):
        _probe = {'date': out.get('date', datetime.now()), **out}
        if not _valid_market_dict(_probe):
            return None
    elif 'close' in out and out.get('change') is not None and out['close'] - out['change'] <= 0:
        return None
    return out


def _parse_date_value(v):
    """date/datetime/ISO字符串 -> date;非法/bool/未来由调用方判。"""
    from datetime import date as _date213
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, _date213):
        return v
    if isinstance(v, str) and v.strip():
        try:
            return datetime.fromisoformat(v.strip()).date()
        except ValueError:
            return None
    return None


def _validate_stock_add(data):
    """add_stock 复用 update 校验+字段映射:list_date字符串/status/
    delist_date/revive_delisted 映射校验,未知键/身份冲突整批拒绝。
    返回可下传 dict 或 None。"""
    from datetime import date as _date213
    if not isinstance(data, dict) or not data:
        return None
    _allowed = {'code', 'symbol', 'ts_code', 'stock_code', 'ticker', 'name',
                'market', 'industry', 'sector', 'list_date', 'market_cap',
                'pe_ratio', 'pb_ratio', 'is_favorite', 'status',
                'delist_date', 'revive_delisted'}
    if set(data) - _allowed:
        return None
    _id_keys = [k for k in ('code', 'symbol', 'stock_code', 'ts_code', 'ticker')
                if k in data]
    if not _id_keys:
        return None
    _id_vals = [data[k] for k in _id_keys]
    if any(not isinstance(v, str) or not v.strip() for v in _id_vals):
        return None
    try:
        from core.symbol_identity import identity_conflict as _ic213
        if _ic213(_id_vals):
            return None
    except Exception:
        return None
    _code = data.get('code') or _id_vals[0]
    _core = {k: v for k, v in data.items()
             if k in ('code', 'symbol', 'ts_code', 'stock_code', 'name',
                      'market', 'industry', 'sector', 'list_date',
                      'market_cap', 'pe_ratio', 'pb_ratio', 'is_favorite')}
    _core['code'] = _code
    if 'list_date' in _core and _core['list_date'] is not None:
        _ld = _parse_date_value(_core['list_date'])
        if _ld is None or _ld > _date213.today():
            return None
        _core['list_date'] = _ld
    _status = None
    if 'status' in data and data['status'] is not None:
        if not isinstance(data['status'], str) or not data['status'].strip():
            return None
        _status = data['status'].strip().lower()
        if _status not in ('active', 'listed', 'normal', 'trading', '上市',
                           '正常', 'delisted', 'delist', 'inactive', '退市',
                           '已退市', 'suspended', '停牌', 'unknown'):
            return None
    _delist = None
    if 'delist_date' in data and data['delist_date'] not in (None, ''):
        _delist = _parse_date_value(data['delist_date'])
        if _delist is None:
            return None
    _revive = None
    if 'revive_delisted' in data and data['revive_delisted'] is not None:
        from core.bool_parsing import strict_bool as _sb213, is_valid_bool_value as _ivb213
        if not _ivb213(data['revive_delisted']):
            return None
        _revive = _sb213(data['revive_delisted'])
    _validated = _validate_stock_update(_code, _core)
    if _validated is None:
        # 仅身份+status 的 add:status 是实际字段,不冒充无更新
        if _status is None or set(_core) - {'code', 'symbol', 'ts_code', 'stock_code'}:
            return None
        _validated = {'code': _code}
    _out = dict(_validated)
    _out['code'] = _code
    if isinstance(_out.get('list_date'), _date213):
        _out['list_date'] = _out['list_date'].isoformat()
    if _status is not None:
        _out['status'] = _status
    if 'delist_date' in data:
        _out['delist_date'] = _delist.isoformat() if _delist else None
    if _revive is not None:
        _out['revive_delisted'] = _revive
    return _out


def _validate_market_add(data):
    """add_market_data 复用 update 校验+契约映射:index_code/date 与
    下游 code/trade_date 双映射,全 OHLC+量额必填互核,未知键拒绝。"""
    from datetime import date as _date213
    if not isinstance(data, dict) or not data:
        return None
    _allowed = {'index_code', 'symbol', 'code', 'ts_code', 'index_name',
                'date', 'trade_date', 'open', 'high', 'low', 'close',
                'volume', 'amount', 'change', 'change_pct', 'pct_change',
                'turnover', 'prev_close', 'pre_close'}
    if set(data) - _allowed:
        return None
    _id_keys = [k for k in ('index_code', 'code', 'symbol', 'ts_code')
                if k in data]
    if not _id_keys:
        return None
    _id_vals = [data[k] for k in _id_keys]
    if any(not isinstance(v, str) or not v.strip() for v in _id_vals):
        return None
    try:
        from core.symbol_identity import identity_conflict as _ic213
        if _ic213(_id_vals):
            return None
    except Exception:
        return None
    _code = data.get('index_code') or _id_vals[0]
    _dates = []
    for _k in ('date', 'trade_date'):
        if _k in data and data[_k] is not None:
            _d = _parse_date_value(data[_k])
            if _d is None or _d > _date213.today():
                return None
            _dates.append(_d)
    if not _dates or len(set(_dates)) != 1:
        return None
    _day = _dates[0]
    if any(k not in data or data[k] is None
           for k in ('open', 'high', 'low', 'close', 'volume', 'amount')):
        return None
    _core = {k: data[k] for k in
             ('index_name', 'open', 'high', 'low', 'close', 'volume',
              'amount', 'change') if k in data}
    _core['index_code'] = _code
    _core['date'] = datetime(_day.year, _day.month, _day.day)
    _pct_vals = [data[k] for k in ('change_pct', 'pct_change')
                 if k in data and data[k] is not None]
    if len(_pct_vals) == 2:
        import math as _m213
        if any(isinstance(v, bool) or not isinstance(v, (int, float))
               or not _m213.isfinite(v) for v in _pct_vals) \
                or float(_pct_vals[0]) != float(_pct_vals[1]):
            return None
    if _pct_vals:
        _core['change_pct'] = _pct_vals[0]
    _validated = _validate_market_update(_code, _core)
    if _validated is None:
        return None
    _probe = {'date': _core['date'], **_validated}
    for _k in ('prev_close', 'pre_close'):
        if data.get(_k) is not None:
            _probe[_k] = data[_k]
    if not _valid_market_dict(_probe):
        return None
    _turnover = data.get('turnover')
    if _turnover is not None:
        import math as _m213
        if isinstance(_turnover, bool) or not isinstance(_turnover, (int, float)) \
                or not _m213.isfinite(_turnover) or _turnover < 0:
            return None
    _out = dict(_validated)
    _out['index_code'] = _code
    _out['code'] = _code  # 下游 UDM 契约字段
    _out['trade_date'] = _day.isoformat()  # 下游 UDM 契约字段
    if _turnover is not None:
        _out['turnover'] = float(_turnover)
    for _k in ('prev_close', 'pre_close'):
        if data.get(_k) is not None:
            _out[_k] = float(data[_k])
    return _out


_STOCK_IDENTITY_KEYS = ('code', 'symbol', 'stock_code', 'ts_code', 'ticker')


def _convert_stock_items(items):
    """股票列表三处共用转换:别名身份互核+坏行计数+重复冲突拒绝。

    返回 (StockInfo列表, dropped原因列表)。code/symbol/stock_code/
    ts_code/ticker 任一冲突整行拒绝不取首;坏行/空码/不支持类型
    计入 dropped 供调用方置 partial+error,不静默丢;重复 code
    异名/异 market 拒绝后行并计 dropped,完全相同去重不算丢失,
    unknown 名/市场可被后行已知值补齐。
    """
    from core.symbol_identity import identity_conflict, parse_symbol
    out, dropped, seen = [], [], {}
    _items213, _trunc213 = _bounded_items(items) if items is not None else ([], False)
    if _trunc213:
        dropped.append('truncated')
    for item in _items213:
        try:
            if isinstance(item, StockInfo):
                _alias_val, _alias_bad = _alias_identity_value(
                    item, _STOCK_IDENTITY_KEYS)
                if _alias_bad or identity_conflict([item.code]):
                    dropped.append('identity_conflict')
                    continue
                info = _copy.deepcopy(item)
            elif isinstance(item, str):
                if identity_conflict([item]):
                    dropped.append('identity_conflict')
                    continue
                info = StockInfo(code=item.strip(), name='', market='')
            elif hasattr(item, 'get') or hasattr(item, 'code') \
                    or any(hasattr(item, k) for k in _STOCK_IDENTITY_KEYS):
                def _get(k, _item=item):
                    return _item.get(k) if hasattr(_item, 'get') \
                        else getattr(_item, k, None)
                _code, _alias_bad = _alias_identity_value(
                    item if isinstance(item, dict) else
                    {k: _get(k) for k in _STOCK_IDENTITY_KEYS
                     if _get(k) is not None},
                    _STOCK_IDENTITY_KEYS)
                if _alias_bad:
                    dropped.append('identity_conflict')
                    continue
                if not _code:
                    dropped.append('missing_code')
                    continue
                # name/market 别名互核:stock_name/exchange 等冲突不取首
                def _text_alias(keys):
                    _vals = [str(_get(k)).strip() for k in keys
                             if _get(k) is not None and str(_get(k)).strip()]
                    if len(set(_vals)) > 1:
                        raise ValueError('text alias conflict')
                    return _vals[0] if _vals else ''
                info = StockInfo(
                    code=_code,
                    name=_text_alias(('name', 'stock_name')),
                    market=_text_alias(('market', 'exchange', 'market_code')),
                    industry=_get('industry'), sector=_get('sector'))
            else:
                dropped.append(f'unsupported_type:{type(item).__name__}')
                continue
        except Exception:
            dropped.append('invalid_row')
            continue
        _mkt, _bare = parse_symbol(info.code)
        _key = _bare or info.code.strip().upper()
        _prev = seen.get(_key)
        if _prev is not None:
            _name_conflict = (_prev.name != 'unknown' and info.name != 'unknown'
                              and _prev.name != info.name)
            _mkt_conflict = (_prev.market != 'unknown'
                             and info.market != 'unknown'
                             and _prev.market.upper() != info.market.upper())
            if _name_conflict or _mkt_conflict:
                dropped.append('duplicate_conflict')
                continue
            if _prev.name == 'unknown' and info.name != 'unknown':
                _prev.name = info.name
            if _prev.market == 'unknown' and info.market != 'unknown':
                _prev.market = info.market
            if _prev.industry is None:
                _prev.industry = info.industry
            if _prev.sector is None:
                _prev.sector = info.sector
            continue
        seen[_key] = info
        out.append(info)
    return out, dropped


def _partial_disclosure(prefix, dropped):
    if not dropped:
        return None
    from collections import Counter
    _counts = ','.join(f'{k}={v}' for k, v in sorted(Counter(dropped).items()))
    return f'{prefix}_partial:dropped={len(dropped)}:{_counts}'


_MAX_LIST_ITEMS = 20000


def _canonical_identity_key(code):
    """规范身份键:600000 与 600000.SH 同键;000001.SH 与 .SZ 异键。"""
    if not isinstance(code, str) or not code.strip():
        return None
    try:
        from core.symbol_identity import parse_symbol, identity_conflict
        if identity_conflict([code]):
            return None
        _mkt, _bare = parse_symbol(code)
    except Exception:
        return None
    if not _bare:
        return None
    if _mkt is None and len(_bare) == 6 and _bare.isdigit():
        try:
            from core.quant_rules import infer_market as _infer213
            _mkt = _infer213(_bare)
        except Exception:
            _mkt = None
    return f'{_bare}.{_mkt}' if _mkt else _bare


def _invalidate_equivalent_cache(cache, code, keep_key=None, date_suffix=None):
    """失效等价身份缓存键:删别名后带后缀键不得复活旧值。

    market 缓存键可为 code 或 code_YYYYMMDD/code_YYYY-MM-DD;
    date_suffix 给定时只失效同日键与无日期键,未给定时全失效。
    返回失效数量。"
    """
    if not isinstance(cache, dict):
        return 0
    try:
        from core.symbol_identity import symbols_match as _sm213
    except Exception:
        _sm213 = lambda a, b: str(a).upper() == str(b).upper()
    _removed = 0
    for _key in list(cache.keys()):
        if keep_key is not None and _key == keep_key:
            continue
        if not isinstance(_key, str):
            continue
        _code_part, _suffix = _key, None
        if '_' in _key:
            _head, _, _tail = _key.rpartition('_')
            _tail_digits = _tail.replace('-', '')
            if _head and len(_tail_digits) == 8 and _tail_digits.isdigit():
                _code_part, _suffix = _head, _tail_digits
        if date_suffix is not None and _suffix is not None \
                and _suffix != str(date_suffix).replace('-', ''):
            continue
        if _sm213(_code_part, code):
            cache.pop(_key, None); _removed += 1
    return _removed


def _bounded_items(raw, cap=_MAX_LIST_ITEMS):
    """有界物化:generator/迭代器最多取 cap+1 判截断,不无界 list()。"""
    if raw is None:
        return [], False
    if isinstance(raw, (list, tuple)):
        return list(raw[:cap]), len(raw) > cap
    try:
        import pandas as _pd213
        if isinstance(raw, _pd213.DataFrame):
            return (raw.head(cap).to_dict(orient='records')
                    if not raw.empty else []), len(raw) > cap
    except Exception:
        pass
    if isinstance(raw, (str, bytes, dict)):
        return [raw], False
    try:
        import itertools as _it213
        _items = list(_it213.islice(iter(raw), cap + 1))
    except TypeError:
        return [raw], False
    return _items[:cap], len(_items) > cap


class BaseRepository(ABC):
    """数据仓库基类"""

    def __init__(self):
        self.logger = logger.bind(module=self.__class__.__name__)

    @abstractmethod
    def connect(self) -> bool:
        """连接数据源"""
        pass

    @abstractmethod
    def disconnect(self) -> None:
        """断开数据源连接"""
        pass

    @abstractmethod
    def is_connected(self) -> bool:
        """检查连接状态"""
        pass


    def _auto_connect(self):
        if getattr(self, '_explicitly_disconnected', False):
            return False
        return self.connect()

class StockRepository(BaseRepository):
    """股票信息仓库"""

    _MAX_CACHE_SIZE = 5000

    def __init__(self, data_manager=None, uni_plugin_manager=None):
        super().__init__()
        self.uni_plugin_manager = uni_plugin_manager
        self.data_manager = data_manager
        self._stock_cache = {}
        self._explicitly_disconnected = False

    def connect(self) -> bool:
        """连接数据源"""
        self._explicitly_disconnected = False
        try:
            if self.data_manager is None:
                from core.services.unified_data_manager import get_unified_data_manager
                self.data_manager = get_unified_data_manager()
            if isinstance(self.data_manager, (FallbackDataManager, MinimalDataManager)):
                self.logger.error("stock fallback空管理器不算真连接")
                self._connect_failed = True
                return False
            if not any(callable(getattr(self.data_manager, m, None))
                       for m in ('get_stock_info','get_stock_list','get_kline_data','get_historical_data')):
                self.logger.error("stock data_manager无必需方法,不报已连接")
                self._connect_failed = True
                return False
            self._connect_failed = False
            return True
        except Exception as e:
            self.logger.error(f"Failed to connect stock repository: {e}")
            self._create_fallback_data_manager()
            self._connect_failed = True
            return False  # fallback returns empty data; not a real connection

    def disconnect(self) -> None:
        """断开连接"""
        self._explicitly_disconnected = True
        self._stock_cache.clear()

    def is_connected(self) -> bool:
        """检查连接状态（fallback 空管理器不算已连接）"""
        if getattr(self, '_explicitly_disconnected', False) or getattr(self, '_connect_failed', False):
            return False
        return self.data_manager is not None and not isinstance(
            self.data_manager, (FallbackDataManager, MinimalDataManager))

    def _create_fallback_data_manager(self) -> None:
        """创建备用数据管理器"""
        try:
            self.data_manager = FallbackDataManager()
            self.logger.info("Created fallback data manager")
        except Exception as e:
            self.logger.error(f"Failed to create fallback data manager: {e}")
            # 最后的备用方案
            self.data_manager = MinimalDataManager()

    def get_stock_info(self, stock_code: str) -> Optional[StockInfo]:
        """获取股票基本信息"""
        try:
            # 先检查缓存
            _hit = self._stock_cache.get(stock_code)
            if _hit is not None:
                _info, _ts = _hit if isinstance(_hit, tuple) else (_hit, 0)
                if is_fresh_ts(_ts, 900):  # 估值/市值15分钟TTL,不陈旧冒充新鲜
                    return _copy.deepcopy(_info)
                del self._stock_cache[stock_code]

            if not self.is_connected():
                self._auto_connect()
                if getattr(self,'_explicitly_disconnected',False): raise RuntimeError('repository_disconnected')

            # 从数据管理器获取股票信息
            if hasattr(self.data_manager, 'get_stock_info'):
                stock_info_dict = self.data_manager.get_stock_info(stock_code)
            else:
                # 从股票列表中查找
                stock_list = self.data_manager.get_stock_list()
                stock_info_dict = None
                for stock in stock_list:
                    if stock.get('code') == stock_code:
                        stock_info_dict = stock
                        break

            if not stock_info_dict:
                return None
            # 全身份列互核:任一列与请求/他列冲突整行拒绝,不只看 code or symbol
            _id_vals = [stock_info_dict.get(c) for c in
                        ('code', 'symbol', 'stock_code', 'ts_code', 'ticker')
                        if _norm_identity(stock_info_dict.get(c))]
            _rc = _id_vals[0] if _id_vals else None
            if not _id_vals or any(not _identity_matches(v, stock_code) for v in _id_vals) \
                    or any(not _identity_matches(_id_vals[0], v) for v in _id_vals[1:]):
                self.logger.error(f"stock_info identity mismatch req={stock_code} got={_id_vals}")
                return None

            # 转换为StockInfo对象
            stock_info = StockInfo(
                code=stock_info_dict.get('code', stock_code),
                name=stock_info_dict.get('name', ''),
                market=stock_info_dict.get('market', ''),
                industry=stock_info_dict.get('industry'),
                sector=stock_info_dict.get('sector'),
                list_date=stock_info_dict.get('list_date'),
                market_cap=_finite_or_none(stock_info_dict.get('market_cap')),
                pe_ratio=_finite_or_none(stock_info_dict.get('pe_ratio')),
                pb_ratio=_finite_or_none(stock_info_dict.get('pb_ratio'))
            )

            # 缓存结果
            while len(self._stock_cache) >= getattr(self,'_MAX_CACHE_SIZE',5000): self._stock_cache.pop(next(iter(self._stock_cache)),None)
            self._stock_cache[stock_code] = (stock_info, _time.time())
            return _copy.deepcopy(stock_info)

        except Exception as e:
            self.logger.error(
                f"Failed to get stock info for {stock_code}: {e}")
            return None

    def get_stock_list(self, market: Optional[str] = None) -> List[StockInfo]:
        """获取股票列表"""
        try:
            if not self.is_connected():
                self._auto_connect()
                if getattr(self,'_explicitly_disconnected',False): raise RuntimeError('repository_disconnected')

            # 安全获取底层方法；若不存在则切换到备用数据管理器
            get_list_fn = getattr(self.data_manager, 'get_stock_list', None)
            if get_list_fn is None:
                self.logger.warning("DataManager缺少get_stock_list方法，切换到备用数据管理器")
                self._create_fallback_data_manager()
                get_list_fn = getattr(self.data_manager, 'get_stock_list', None)
                if get_list_fn is None:
                    self.last_stock_list_error = 'get_stock_list方法缺失'
                    self.logger.error("备用数据管理器仍缺少get_stock_list方法，返回空列表")
                    return []

            try:
                raw_list = get_list_fn(market)
            except TypeError:
                raw_list = get_list_fn()
            if market:
                # 主路径也后过滤:上游接受参数但忽略过滤时不得拿全池冒充子集
                raw_list = self._apply_market_filter(raw_list, market)

            _attrs = getattr(raw_list, 'attrs', {}) or {}
            _filter_trunc = bool(getattr(self, '_market_filter_truncated', False))
            iter_items = self._normalize_to_records(raw_list)
            _trunc213 = _filter_trunc or bool(
                getattr(self, '_normalize_truncated', False))
            stock_list, _dropped = _convert_stock_items(iter_items)
            if _trunc213 and 'truncated' not in _dropped:
                _dropped = list(_dropped) + ['truncated']
            from core.bool_parsing import strict_bool as _sb_sl
            self.last_stock_list_dropped_count = len(_dropped)
            self.last_stock_list_truncated = _trunc213
            self.last_stock_list_partial = bool(
                _sb_sl(_attrs.get('partial')) or _attrs.get('markets_missing')
                or _dropped)
            self.last_stock_list_error = _attrs.get('error') or _partial_disclosure(
                'stock_list', _dropped)
            if _trunc213 and self.last_stock_list_error \
                    and 'truncated' not in str(self.last_stock_list_error):
                self.last_stock_list_error = (
                    f"{self.last_stock_list_error};truncated_at={_MAX_LIST_ITEMS}")
            return stock_list

        except Exception as e:
            self.last_stock_list_error = str(e)
            self.logger.error(f"Failed to get stock list: {e}")
            return []

    def search_stocks(self, keyword: str) -> List[StockInfo]:
        """搜索股票"""
        try:
            if not self.is_connected():
                self._auto_connect()
                if getattr(self,'_explicitly_disconnected',False): raise RuntimeError('repository_disconnected')

            if hasattr(self.data_manager, 'search_stocks'):
                search_results = self.data_manager.search_stocks(keyword)
                # 主路径后过滤:上游忽略 keyword 返全量不得冒充搜索结果
                _kw = str(keyword).strip().lower()
                _search_trunc = False
                if _kw and search_results is not None:
                    _recs = self._normalize_to_records(search_results)
                    _search_trunc = bool(getattr(self, '_normalize_truncated', False))
                    def _hit2(r):
                        if hasattr(r, 'get'):
                            _ids = [r.get(k) for k in _STOCK_IDENTITY_KEYS]; n = r.get('name', '')
                        elif isinstance(r, str):
                            _ids = [r]; n = ''
                        else:
                            _ids = [getattr(r, k, '') for k in _STOCK_IDENTITY_KEYS]
                            n = getattr(r, 'name', '')
                        return any(_kw in str(c).lower() for c in _ids if c) \
                            or _kw in str(n).lower()
                    search_results = [r for r in _recs if _hit2(r)]
            else:
                search_results = self._search_stocks_fallback(keyword)

            stock_list, _dropped = _convert_stock_items(
                self._normalize_to_records(search_results))
            _trunc213 = bool(getattr(self, '_normalize_truncated', False)
                             or locals().get('_search_trunc', False))
            if _trunc213 and 'truncated' not in _dropped:
                _dropped = list(_dropped) + ['truncated']
            self.last_search_truncated = _trunc213
            self.last_search_partial = bool(_dropped)
            self.last_search_dropped_count = len(_dropped)
            self.last_search_error = _partial_disclosure('search', _dropped)
            return stock_list

        except Exception as e:
            self.logger.error(f"Failed to search stocks with keyword '{keyword}': {e}")
            self.last_search_error = str(e)
            return []

    def _search_stocks_fallback(self, keyword: str) -> List[Any]:
        keyword_lower = keyword.lower()

        get_list_fn = getattr(self.data_manager, 'get_stock_list', None)
        if get_list_fn is not None:
            try:
                raw = get_list_fn(keyword=keyword_lower)
                if raw is not None and (not hasattr(raw, 'empty') or not raw.empty):
                    # 上游可能忽略keyword返全量:后过滤,不拿全池冒充搜索结果
                    recs = self._normalize_to_records(raw)
                    def _hit(r):
                        if hasattr(r, 'get'):
                            _ids = [r.get(k) for k in _STOCK_IDENTITY_KEYS]; n = r.get('name', '')
                        elif isinstance(r, str):
                            _ids = [r]; n = ''
                        else:
                            _ids = [getattr(r, k, '') for k in _STOCK_IDENTITY_KEYS]
                            n = getattr(r, 'name', '')
                        return any(keyword_lower in str(c).lower() for c in _ids if c) \
                            or keyword_lower in str(n).lower()
                    return [r for r in recs if _hit(r)]
            except TypeError:
                pass

        all_stocks = self.data_manager.get_stock_list()

        try:
            import pandas as pd
            if isinstance(all_stocks, pd.DataFrame):
                if all_stocks.empty:
                    return []
                _search_cols = [c for c in _STOCK_IDENTITY_KEYS
                                + ('name', 'stock_name')
                                if c in all_stocks.columns]
                if _search_cols:
                    mask = pd.Series(False, index=all_stocks.index)
                    for _sc in _search_cols:
                        mask = mask | all_stocks[_sc].astype(str).str.lower(
                        ).str.contains(keyword_lower, na=False)
                else:
                    mask = pd.Series(False, index=all_stocks.index)

                return all_stocks[mask].to_dict(orient='records')
        except Exception:
            pass

        search_results = []
        for stock in all_stocks:
            code = ''
            name = ''
            if hasattr(stock, 'get'):
                _ids = [stock.get(k) for k in _STOCK_IDENTITY_KEYS if stock.get(k)]
                code = ' '.join(str(c) for c in _ids)
                name = ' '.join(str(stock.get(k)) for k in ('name', 'stock_name')
                                if stock.get(k))
            elif hasattr(stock, 'code'):
                _ids = [getattr(stock, k, '') for k in _STOCK_IDENTITY_KEYS
                        if getattr(stock, k, '')]
                code = ' '.join(str(c) for c in _ids)
                name = getattr(stock, 'name', '')
            elif isinstance(stock, str):
                code = stock

            if keyword_lower in str(code).lower() or keyword_lower in str(name).lower():
                search_results.append(stock)

        return search_results

    def _normalize_to_records(self, raw: Any) -> List[Any]:
        """有界转换:generator/DF/列表最多 _MAX_LIST_ITEMS 条,
        截断置 _normalize_truncated 供调用方 partial 披露。"""
        self._normalize_truncated = False
        try:
            import pandas as pd
            if isinstance(raw, pd.DataFrame):
                if raw.empty:
                    return []
                self._normalize_truncated = len(raw) > _MAX_LIST_ITEMS
                return raw.head(_MAX_LIST_ITEMS).to_dict(orient='records')
            if raw is None:
                return []
            if isinstance(raw, (str, dict, StockInfo)):
                return [raw]
            _items, _trunc = _bounded_items(raw)
            self._normalize_truncated = _trunc
            return _items
        except Exception:
            if isinstance(raw, (list, tuple)):
                self._normalize_truncated = len(raw) > _MAX_LIST_ITEMS
                return list(raw[:_MAX_LIST_ITEMS])
            return []

    def _apply_market_filter(self, raw_all: Any, market: str) -> Any:
        market_lower = str(market).lower()
        self._market_filter_truncated = False

        try:
            import pandas as pd
            if isinstance(raw_all, pd.DataFrame):
                if raw_all.empty:
                    return raw_all
                if len(raw_all) > _MAX_LIST_ITEMS:
                    self._market_filter_truncated = True
                    raw_all = raw_all.head(_MAX_LIST_ITEMS)
                _id_cols = [c for c in _STOCK_IDENTITY_KEYS
                            if c in raw_all.columns]
                def _row_market_ok(row):
                    _code, _bad = _alias_identity_value(
                        {c: row[c] for c in _id_cols if row[c] is not None},
                        _STOCK_IDENTITY_KEYS)
                    if _bad or not _code:
                        return False
                    from core.quant_rules import infer_market as _infer_row
                    return (_infer_row(_code) or '').lower() == market_lower
                if 'market' in raw_all.columns:
                    _m = raw_all['market'].astype(str).str.strip().str.lower()
                    _mask = _m == market_lower
                    if _id_cols:
                        _inferred = raw_all.apply(_row_market_ok, axis=1)
                        _mask = _mask | ((_m.isin(['', 'nan', 'none'])) & _inferred)
                        # market 与身份推导冲突行不交付
                        _mask = _mask & ~((_m != market_lower)
                                          & (~_m.isin(['', 'nan', 'none']))
                                          & _inferred)
                    return raw_all[_mask]
                if not _id_cols:
                    self.last_stock_list_error = 'market_filter_unapplied:no_market_or_code_column'
                    return raw_all.iloc[0:0]
                return raw_all[raw_all.apply(_row_market_ok, axis=1)]
        except Exception:
            pass

        def _mkt_match(s):
            if hasattr(s, 'get'):
                _mkts = {str(s.get(k)).strip().lower()
                         for k in ('market', 'exchange', 'market_code')
                         if s.get(k)}
                if len(_mkts) > 1:
                    return False
                m = next(iter(_mkts), '')
                c, _bad_id = _alias_identity_value(s, _STOCK_IDENTITY_KEYS)
                if _bad_id:
                    return False
                c = c or ''
            elif hasattr(s, 'market'):
                m = str(getattr(s, 'market', '') or '').strip().lower()
                c, _bad_id = _alias_identity_value(s, _STOCK_IDENTITY_KEYS)
                if _bad_id:
                    return False
                c = c or ''
            elif isinstance(s, str):
                m, c = '', s
            else:
                return True  # 不支持类型交转换器计数披露,不在过滤层静默吞
            if m == market_lower:
                return True
            if m in ('', 'nan', 'none'):
                from core.quant_rules import infer_market as _infer3
                return (_infer3(str(c)) or '').lower() == market_lower
            return False
        _items213, _trunc213 = _bounded_items(raw_all)
        self._market_filter_truncated = _trunc213
        return [s for s in _items213 if _mkt_match(s)]

    def update_stock(self, stock_code: str, data: Dict[str, Any]) -> bool:
        """更新股票信息"""
        try:
            if not stock_code:
                self.logger.error("股票代码不能为空")
                return False

            # 只改缓存不落库不得报成功:先拿落库回执
            if not hasattr(self.data_manager, 'update_stock'):
                self.logger.warning("数据管理器不支持update_stock,缓存更新不冒充落库")
                return False
            # 白名单+类型/有限/身份整批校验,坏字段不落库不毒缓存
            data = _validate_stock_update(stock_code, data)
            if data is None:
                self.logger.error("update_stock字段白名单/类型/身份校验失败整批拒绝")
                return False
            if not _receipt_ok(self.data_manager.update_stock(stock_code, data)):
                return False
            if stock_code in self._stock_cache:
                _c = self._stock_cache[stock_code]
                cached = _c[0] if isinstance(_c, tuple) else _c
                _old_ts = _c[1] if isinstance(_c, tuple) and len(_c) > 1 else _time.time()
                for key, value in data.items():
                    if key in ('code','symbol','ts_code','stock_code'):
                        continue
                    if hasattr(cached, key):
                        setattr(cached, key, value)
                # 更新不刷新缓存时间戳,陈旧不得洗新鲜;保持原缓存形状
                self._stock_cache[stock_code] = (cached, _old_ts) if isinstance(_c, tuple) else cached
                # 等价别名键(带后缀/裸码)失效,不得复活更新前旧值
                _invalidate_equivalent_cache(
                    self._stock_cache, stock_code, keep_key=stock_code)
            else:
                _invalidate_equivalent_cache(self._stock_cache, stock_code)
            return True

        except Exception as e:
            self.logger.error(f"更新股票信息失败: {e}")
            return False

    def delete_stock(self, stock_code: str) -> bool:
        """删除股票信息"""
        try:
            if not stock_code:
                self.logger.error("股票代码不能为空")
                return False

            if hasattr(self.data_manager, 'delete_stock'):
                if not _receipt_ok(self.data_manager.delete_stock(stock_code)):
                    return False
                _invalidate_equivalent_cache(self._stock_cache, stock_code)
                return True
            else:
                self.logger.warning("数据管理器不支持delete_stock方法")
                return False

        except Exception as e:
            self.logger.error(f"删除股票信息失败: {e}")
            return False

    def add_stock(self, stock_data: Dict[str, Any]) -> bool:
        """添加股票信息:复用 update 校验+字段映射,不绕校验直写。"""
        try:
            _validated = _validate_stock_add(stock_data)
            if _validated is None:
                self.logger.error("add_stock字段白名单/类型/身份校验失败整批拒绝")
                self.last_add_stock_error = 'invalid_stock_data'
                return False
            if hasattr(self.data_manager, 'add_stock'):
                result = _receipt_ok(self.data_manager.add_stock(_validated))
                if result:
                    self._stock_cache.clear()
                    self.last_add_stock_error = None
                return result
            else:
                self.logger.warning("数据管理器不支持add_stock方法")
                return False
        except Exception as e:
            self.logger.error(f"添加股票信息失败: {e}")
            return False

    def batch_update_stocks(self, updates: List[Dict[str, Any]]) -> Tuple[int, int]:
        """批量更新:整批预校验+规范身份分组,等价身份冲突整批拒绝,
        完全相同重复去重不双计。"""
        if not isinstance(updates, (list, tuple)) or len(updates) > _MAX_LIST_ITEMS:
            return 0, 1 if not isinstance(updates, (list, tuple)) else len(updates)
        _groups = {}
        _unique = []
        for update in updates:
            _upd_code, _upd_bad = (_alias_identity_value(
                update, _STOCK_IDENTITY_KEYS) if isinstance(update, dict)
                else (None, True))
            if not isinstance(update, dict) or _upd_bad or not _upd_code \
                    or _validate_stock_update(_upd_code, update) is None:
                self.logger.error("batch_update_stocks整批预校验失败,整批拒绝")
                return 0, len(updates)
            update = {**update, 'code': _upd_code}
            _key = _canonical_identity_key(_upd_code)
            if _key is None:
                return 0, len(updates)
            _payload = {k: v for k, v in
                        _validate_stock_update(_upd_code, update).items()
                        if k not in ('code', 'symbol', 'ts_code', 'stock_code', 'ticker')}
            if _key in _groups:
                if _groups[_key] != _payload:
                    self.logger.error(
                        f"batch_update_stocks等价身份冲突整批拒绝: {_key}")
                    self.last_batch_error = f'duplicate_identity_conflict:{_key}'
                    return 0, len(updates)
                continue  # 完全相同去重
            _groups[_key] = _payload
            _unique.append(update)
        self.last_batch_dedup_count = len(updates) - len(_unique)
        success = failed = 0
        for update in _unique:
            if self.update_stock(update.get('code'), update):
                success += 1
            else:
                failed += 1
        self.logger.info(f"批量更新完成: 成功={success}, 失败={failed}")
        return success, failed

    def batch_delete_stocks(self, stock_codes: List[str]) -> Tuple[int, int]:
        """批量删除:等价身份去重不双计,非法项计失败。"""
        if not isinstance(stock_codes, (list, tuple)) or len(stock_codes) > _MAX_LIST_ITEMS:
            return 0, 1 if not isinstance(stock_codes, (list, tuple)) else len(stock_codes)
        _seen, _unique, _invalid = set(), [], 0
        for _code in stock_codes:
            _key = _canonical_identity_key(_code)
            if _key is None:
                _invalid += 1; continue
            if _key in _seen:
                continue
            _seen.add(_key); _unique.append(_code)
        self.last_batch_dedup_count = len(stock_codes) - len(_unique) - _invalid
        success, failed = 0, _invalid
        for stock_code in _unique:
            if self.delete_stock(stock_code):
                success += 1
            else:
                failed += 1
        return success, failed

    def get_stocks_by_industry(self, industry: str) -> List[StockInfo]:
        """根据行业获取股票列表"""
        try:
            if not isinstance(industry, str) or not industry.strip():
                self.last_industry_error = 'invalid_industry:empty'
                self.last_industry_partial = True
                return []
            industry = industry.strip()

            get_list_fn = getattr(self.data_manager, 'get_stock_list', None)
            if get_list_fn is not None:
                try:
                    raw = get_list_fn(industry=industry)
                    if raw is not None and (not hasattr(raw, 'empty') or not raw.empty):
                        # R3: data_manager 可能忽略 industry 参数返回全量,
                        # 转换后统一后过滤, 不信任上游过滤。
                        converted = self._convert_raw_to_stock_list(raw)
                        self.last_industry_truncated = bool(
                            getattr(self, 'last_convert_truncated', False))
                        self.last_industry_partial = bool(
                            getattr(self, 'last_convert_partial', False))
                        if getattr(self, 'last_convert_partial', False):
                            self.last_industry_error = self.last_convert_error
                        il = industry.lower()
                        filtered = [x for x in converted
                                    if x.industry and il in x.industry.lower()]
                        if filtered:
                            return filtered
                        # industry全空无法证明上游真过滤,全池不得冒充行业结果;落到全量后过滤
                        if all(not x.industry for x in converted):
                            self.last_industry_error = 'industry_unverifiable'
                        else:
                            return filtered
                except TypeError:
                    pass

            all_stocks = self.get_stock_list()
            industry_lower = industry.lower()
            return [s for s in all_stocks if s.industry and industry_lower in s.industry.lower()]

        except Exception as e:
            self.last_industry_error = str(e)
            self.logger.error(f"按行业获取股票失败: {e}")
            return []

    def _convert_raw_to_stock_list(self, raw: Any) -> List[StockInfo]:
        try:
            import pandas as pd
            if raw is not None and not isinstance(
                    raw, (pd.DataFrame, list, tuple, dict, str, StockInfo)):
                try:
                    iter(raw)
                except TypeError:
                    self.last_convert_partial = True
                    self.last_convert_dropped_count = 1
                    self.last_convert_error = f'未知股票列表类型: {type(raw).__name__}'
                    return []
            stock_list, _dropped = _convert_stock_items(
                self._normalize_to_records(raw))
            _trunc213 = bool(getattr(self, '_normalize_truncated', False))
            if _trunc213 and 'truncated' not in _dropped:
                _dropped = list(_dropped) + ['truncated']
            self.last_convert_truncated = _trunc213
            self.last_convert_partial = bool(_dropped)
            self.last_convert_dropped_count = len(_dropped)
            self.last_convert_error = _partial_disclosure('convert', _dropped)
            return stock_list
        except Exception as e:
            self.last_convert_partial = True
            self.last_convert_error = str(e)
            return []

    def get_stocks_by_market(self, market: str) -> List[StockInfo]:
        """根据市场获取股票列表"""
        return self.get_stock_list(market)

    def clear_cache(self) -> None:
        """清除缓存"""
        self._stock_cache.clear()
        self.logger.debug("股票缓存已清除")



def _kline_coverage(df, params):
    """请求区间覆盖核验:返回 (partial, attrs)。

    1 行冒充长区间/未来 end 标 partial 不入正缓存;正常短区间
    (周末/假期容忍内)不误杀;新股/停牌覆盖不足只披露 partial
    仍交付,不拒绝。actual_start/end/count 恒回。
    """
    import pandas as _pd
    from core.bool_parsing import strict_bool as _sb_cov
    _attrs = {}
    try:
        _col = next((c for c in ('datetime', 'date', 'trade_date', 'time')
                     if c in df.columns), None)
        if _col is not None:
            _dates = _pd.to_datetime(df[_col], errors='coerce')
        elif isinstance(df.index, _pd.DatetimeIndex):
            _dates = _pd.Series(df.index)
        else:
            return True, {'actual_count': int(len(df)), 'coverage_partial': True,
                          'coverage_error': 'no_date_column'}
        _dates = _dates.dropna()
        if _dates.empty:
            return True, {'actual_count': 0, 'coverage_partial': True}
        _actual_start, _actual_end = _dates.min(), _dates.max()
        _attrs.update(actual_start=str(_actual_start.date()),
                      actual_end=str(_actual_end.date()),
                      actual_count=int(len(df)))
        _start = _pd.to_datetime(params.start_date) if getattr(params, 'start_date', None) else None
        _end = _pd.to_datetime(params.end_date) if getattr(params, 'end_date', None) else None
        _today = _pd.Timestamp.now().normalize()
        _attrs['requested_start'] = str(_start.date()) if _start is not None else None
        _attrs['requested_end'] = str(_end.date()) if _end is not None else None
        _partial = False
        if _end is not None and _end.normalize() > _today:
            _partial = True
            _attrs['future_end'] = True
        if _start is None and _end is None:
            _attrs['coverage_partial'] = False
            return False, _attrs
        _eff_end = min(_end.normalize(), _today) if _end is not None else _today
        _eff_start = _start.normalize() if _start is not None else _actual_start.normalize()
        _span = (_eff_end - _eff_start).days
        _period = str(getattr(params, 'period', 'D') or 'D')
        _tol, _min_span = {'D': (15, 31), 'W': (21, 42), 'M': (62, 93)}.get(_period, (2, 7))
        # count 截断是请求本身:已达 count 不因区间长判 partial
        _count = getattr(params, 'count', None)
        _count_satisfied = bool(_count and len(df) >= _count)
        if _span > _min_span and not _count_satisfied:
            _gap_start = (_actual_start.normalize() - _eff_start).days if _start is not None else 0
            _gap_end = (_eff_end - _actual_end.normalize()).days
            _attrs['coverage_gap_start_days'] = int(_gap_start)
            _attrs['coverage_gap_end_days'] = int(_gap_end)
            if _gap_end > _tol:
                _partial = True
            # 期望根数核验(假期/停牌容忍到 50%)
            if _period == 'D':
                import numpy as _np
                _expected = int(_np.busday_count(_eff_start.date(), (_eff_end + _pd.Timedelta(days=1)).date()))
            elif _period == 'W':
                _expected = max(1, _span // 7)
            elif _period == 'M':
                _expected = max(1, _span // 30)
            else:
                _expected = 0
            if _expected:
                _attrs['expected_count_approx'] = _expected
                if len(df) < _expected * 0.5:
                    _partial = True
                # 根数接近期望时起始差数周多为假期/计数口径,不误杀;
                # 根数明显不足时起始大缺口才判 partial(新股披露)
                if _gap_start > _tol and len(df) < _expected * 0.85:
                    _partial = True
            elif _gap_start > _tol:
                _partial = True
        _attrs['coverage_partial'] = bool(_partial)
        return bool(_partial), _attrs
    except Exception as _e:
        return True, {'actual_count': int(len(df)) if df is not None else 0,
                      'coverage_partial': True, 'coverage_error': type(_e).__name__}

class KlineRepository(BaseRepository):
    """K线数据仓库（现代化TET模式）"""

    def __init__(self, asset_service=None, uni_plugin_manager=None):
        super().__init__()
        self.asset_service = asset_service
        self.uni_plugin_manager = uni_plugin_manager
        self.data_manager = None  # 备用兼容
        self._cache = {}  # 本地回退缓存
        self._cache_key_index = {}  # key -> (stock_code, period) 索引,哈希键可失效
        self._unified_cache = None
        self._cache_namespace = 'kline_repository'
        self._connected_state = False
        self._explicitly_disconnected = False
        self._init_unified_cache()

    def _init_unified_cache(self) -> None:
        """初始化统一缓存服务（强制）"""
        from core.services.cache_service import CacheService
        from core.containers import get_service_container
        
        container = get_service_container()
        if container and container.is_registered(CacheService):
            self._unified_cache = container.resolve(CacheService)
            self.logger.debug(f"KlineRepository 已连接到统一缓存服务，命名空间: {self._cache_namespace}")
        else:
            self._unified_cache = None
            logger.debug(f"{self.__class__.__name__} 统一缓存服务未注册，缓存功能降级为空操作")

    def connect(self) -> bool:
        """连接数据源（TET模式优先）"""
        self._explicitly_disconnected = False
        try:
            if self.asset_service is None:
                # 首先尝试获取AssetService（TET模式）
                try:
                    from ..containers import get_service_container
                    from ..services import AssetService
                    container = get_service_container()
                    self.asset_service = container.resolve(AssetService)
                    self.logger.info("KlineRepository使用TET模式（AssetService）")

                    # 即使TET模式成功，也要准备传统模式的备用
                    if self.data_manager is None:
                        try:
                            from core.services.unified_data_manager import get_unified_data_manager
                            self.data_manager = get_unified_data_manager()
                            self.logger.debug("KlineRepository同时准备统一数据管理器作为备用")
                        except Exception as dm_e:
                            self.logger.warning(f" 无法创建备用统一数据管理器: {dm_e}")

                    self._connected_state = True
                    return True
                except Exception as e:
                    self.logger.warning(f" 无法获取AssetService，降级到传统模式: {e}")

            # 如果AssetService可用，优先使用(须真TET接口,通用data_manager不冒充)
            if self.asset_service is not None and callable(
                    getattr(self.asset_service, 'get_historical_data', None)):
                self._connected_state = True
                return True
            if self.asset_service is not None:
                self.logger.warning("asset_service无get_historical_data,非TET接口不算连接")
                self.asset_service = None

            # 降级到统一数据管理器
            if self.data_manager is None:
                try:
                    from core.services.unified_data_manager import get_unified_data_manager
                    self.data_manager = get_unified_data_manager()
                    self.logger.info("KlineRepository使用统一数据管理器")
                except ImportError:
                    self.logger.error("无法导入DataManager类")
                    return False
                except Exception as dm_e:
                    self.logger.error(f" 创建DataManager失败: {dm_e}")
                    # fallback 空管理器不算真连接(与 MarketRepository 一致, 批次10)
                    self._create_fallback_data_manager()
                    self._connected_state = False
                    return False

            self._connected_state = not isinstance(
                self.data_manager, (FallbackDataManager, MinimalDataManager))
            return self._connected_state
        except Exception as e:
            self.logger.error(f"Failed to connect kline repository: {e}")
            self._create_fallback_data_manager()
            self._connected_state = False
            return False

    def disconnect(self) -> int:
        """断开连接:清缓存+清连接态,返清除数,失败-1"""
        self._explicitly_disconnected = True
        _r = self.clear_cache()
        if not (isinstance(_r, (int, float)) and _r < 0):
            self._connected_state = False
        return _r

    def is_connected(self) -> bool:
        """显式连接态:fallback/minimal降级管理器不算连接"""
        if getattr(self, '_explicitly_disconnected', False):
            return False
        if not getattr(self, '_connected_state', False):
            return False
        if self.asset_service is not None and callable(
                getattr(self.asset_service, 'get_historical_data', None)):
            return True
        return self.data_manager is not None and not isinstance(
            self.data_manager, (FallbackDataManager, MinimalDataManager))

    def _create_fallback_data_manager(self) -> None:
        """创建备用数据管理器"""
        try:
            self.data_manager = FallbackDataManager()
            self.logger.info(
                "Created fallback data manager for kline repository")
        except Exception as e:
            self.logger.error(f"Failed to create fallback data manager: {e}")
            self.data_manager = MinimalDataManager()

    def _kline_df_quality_ok(self, df) -> bool:
        try:
            # 显式坏行门:bool/Inf/NaN/负价/负量/OHLC不一致整批拒,不靠综合分稀释
            import math as _mm
            _cols = {str(c).lower(): c for c in df.columns}
            for _k in ('open','high','low','close'):
                if _k not in _cols:
                    return False
                _ser = df[_cols[_k]]
                if str(_ser.dtype) == 'bool':
                    return False
                for _v in _ser.tolist():
                    if isinstance(_v, bool) or _v is None:
                        return False
                    try: _fv = float(_v)
                    except (TypeError, ValueError): return False
                    if not _mm.isfinite(_fv) or _fv <= 0:
                        return False
            for _k in ('volume','amount'):
                if _k in _cols:
                    _ser = df[_cols[_k]]
                    if str(_ser.dtype) == 'bool':
                        return False
                    for _v in _ser.tolist():
                        if isinstance(_v, bool) or _v is None:
                            return False
                        try: _fv = float(_v)
                        except (TypeError, ValueError): return False
                        if not _mm.isfinite(_fv) or _fv < 0:
                            return False
            _o = df[_cols['open']].astype(float); _h = df[_cols['high']].astype(float)
            _l = df[_cols['low']].astype(float); _c = df[_cols['close']].astype(float)
            if bool(((_h < _l) | (_c > _h) | (_c < _l) | (_o > _h) | (_o < _l)).any()):
                return False
            from core.data_quality_risk_manager import DataQualityRiskManager
            mgr = getattr(self, '_quality_manager', None)
            if mgr is None:
                mgr = DataQualityRiskManager(); self._quality_manager = mgr
            score = mgr.assess_quality(df, 'kline', {'backfill': True}).get('quality_score')
            import math as _m; return score is not None and not isinstance(score,(bool,str)) and _m.isfinite(float(score)) and 60.0 <= float(score) <= 100.0
        except Exception:
            return False

    def get_kline_data(self, params: QueryParams) -> Optional[KlineData]:
        """获取K线数据（优化：支持多资产类型）"""
        try:
            # 验证参数
            if not params.validate():
                errors = params.get_validation_errors()
                error_detail = '; '.join(errors) if errors else '未知错误'
                self.logger.error(f"Invalid query params: {params} | 错误详情: {error_detail}")
                return None

            # 确定资产类型（默认为股票）
            from ..plugin_types import AssetType
            asset_type = params.asset_type if params.asset_type is not None else AssetType.STOCK_A

            # 生成缓存键（包含资产类型）
            import hashlib as _hl, json as _js
            _digest = _hl.sha256(_js.dumps(
                [asset_type.value, str(params.stock_code), str(params.period),
                 str(params.start_date), str(params.end_date),
                 params.count if isinstance(params.count, int) and not isinstance(params.count, bool) else str(params.count),
                 str(getattr(params,'adjustment',None)), str(getattr(params,'data_source',None))],
                ensure_ascii=False).encode()).hexdigest()
            # 可解析段键:refresh/update/delete/get_cached_symbols可按代码/周期真失效
            from urllib.parse import quote as _q
            cache_key = f"kline:{_q(str(asset_type.value), safe='')}:{_q(str(params.stock_code), safe='')}:{_q(str(params.period), safe='')}:{_digest}"
            self.__dict__.setdefault('_cache_key_index', {})[cache_key] = (str(params.stock_code), str(params.period))
            if getattr(self, '_explicitly_disconnected', False):
                self.logger.error("KlineRepository已显式断开,拒绝缓存复活交付")
                return None

            # 检查缓存
            if getattr(self, '_unified_cache', None) is not None:
                cached_data = self._unified_cache.get(cache_key, namespace=getattr(self, '_cache_namespace', 'kline_repository'))
            else:
                cached_data = None
            if cached_data is not None:
                _cdf = getattr(cached_data, 'data', None)
                _ca = getattr(_cdf,'attrs',{}) or {} if _cdf is not None else {}
                _cov_partial, _cov_attrs = _kline_coverage(_cdf, params) if _cdf is not None and not getattr(_cdf, 'empty', True) else (True, {})
                from core.bool_parsing import strict_bool as _sb_repo, is_valid_bool_value as _ivb_repo
                _ca_deg = any(_k in _ca and _ca[_k] is not None and (not _ivb_repo(_ca[_k]) or _sb_repo(_ca[_k]))
                              for _k in ('partial', 'degraded', 'is_degraded', 'stale')) \
                    or bool(_ca.get('error')) \
                    or ('complete' in _ca and _ca['complete'] is not None
                        and (not _ivb_repo(_ca['complete']) or not _sb_repo(_ca['complete'])))
                if _cdf is not None and not getattr(_cdf, 'empty', True) \
                        and not _ca_deg and not _cov_partial \
                        and _validate_kline_identity(_cdf, params.stock_code, params.period, getattr(params,'adjustment',None)) \
                        and self._kline_df_quality_ok(_cdf):
                    self.logger.debug(f"缓存命中: {params.stock_code} ({asset_type.value})")
                    import copy as _cp; return _cp.deepcopy(cached_data)
                self.logger.warning(f"缓存K线质量门未过,删坏条目回源重拉: {params.stock_code}")
                self._delete_cache_key(cache_key)

            if not self.is_connected():
                self._auto_connect()
                if getattr(self,'_explicitly_disconnected',False): raise RuntimeError('repository_disconnected')

            # 优先使用TET模式（AssetService）
            kline_df = None
            if self.asset_service is not None:
                try:
                    self.logger.info(f"KlineRepository使用TET模式获取数据: {params.stock_code} ({asset_type.value})")

                    # 使用动态资产类型
                    kline_df = self.asset_service.get_historical_data(
                        symbol=params.stock_code,
                        asset_type=asset_type,  # 不再硬编码
                        start_date=params.start_date,
                        end_date=params.end_date,
                        count=params.count,
                        period=params.period,
                        provider=getattr(params, 'data_source', None),
                        adjustment=getattr(params, 'adjustment', None),
                    )

                    if kline_df is not None and not kline_df.empty:
                        self.logger.info(f"TET模式获取成功: {params.stock_code} ({asset_type.value}) | 数据源: AssetService | 记录数: {len(kline_df)}")
                    else:
                        self.logger.warning(f"⚠️  TET模式返回空数据: {params.stock_code} ({asset_type.value})")

                except Exception as e:
                    self.logger.warning(f"⚠️  TET模式获取失败: {params.stock_code} ({asset_type.value}) - {e}")
                    kline_df = None

            # 如果TET模式失败，降级到传统DataManager
            if (kline_df is None or (hasattr(kline_df, 'empty') and kline_df.empty)) \
                    and getattr(params, 'data_source', None):
                # 指定数据源未取到不得静默换源交付并按指定源缓存
                self.logger.error(f"指定数据源取数失败拒绝换源: {params.stock_code} source={params.data_source}")
                return None
            if kline_df is None or (hasattr(kline_df, 'empty') and kline_df.empty):
                self.logger.info(f"降级到传统模式: {params.stock_code} ({asset_type.value})")

                # 🔧 修复：懒初始化data_manager
                if self.data_manager is None:
                    try:
                        from core.services.unified_data_manager import get_unified_data_manager
                        self.data_manager = get_unified_data_manager()
                        self.logger.info(f"懒初始化UnifiedDataManager成功")
                    except Exception as init_error:
                        self.logger.error(f"✗ 无法初始化UnifiedDataManager: {init_error}")
                        return None

                # 兼容不同DataManager实现的命名：get_kdata 与 get_k_data
                dm_get_kdata = getattr(self.data_manager, 'get_kdata', None)
                if dm_get_kdata is None:
                    dm_get_kdata = getattr(self.data_manager, 'get_k_data', None)

                if dm_get_kdata is None:
                    available_methods = [method for method in dir(self.data_manager) if not method.startswith('_')]
                    self.logger.error(f"✗ DataManager缺少get_kdata/get_k_data方法，无法获取K线数据。"
                                      f"DataManager类型: {type(self.data_manager)}, "
                                      f"可用方法: {available_methods[:10] if available_methods else '无公开方法'}...")
                    return None

                # 从数据管理器获取K线数据（传递asset_type）
                try:
                    # 优先使用count，若DataManager实现支持start/end也能兼容
                    # 尝试传递asset_type参数（新版DataManager支持）
                    kline_df = dm_get_kdata(
                        params.stock_code,
                        params.period,
                        params.count or 365,
                        asset_type=asset_type,  # 传递资产类型
                        adjustment=getattr(params, 'adjustment', None),
                    )
                    if kline_df is not None:
                        self.logger.info(f"传统模式获取成功: {params.stock_code} ({asset_type.value}) | 数据源: DataManager | 记录数: {len(kline_df)}")
                except TypeError:
                    if getattr(params, 'adjustment', None) not in (None, 'none'):
                        # 指定复权而实现不支持:拒绝拿未复权价冒充并缓存
                        self.logger.error(f"取数实现不支持复权参数拒绝交付: {params.stock_code} adjustment={params.adjustment}")
                        return None
                    # 某些旧实现可能不支持asset_type参数，降级到仅传递基本参数
                    try:
                        kline_df = dm_get_kdata(
                            stock_code=params.stock_code,
                            period=params.period,
                            count=params.count or 365
                        )
                        if kline_df is not None:
                            self.logger.info(f"传统模式获取成功（不支持asset_type）: {params.stock_code} | 数据源: DataManager | 记录数: {len(kline_df)}")
                    except Exception as fallback_e:
                        self.logger.error(f"✗ 传统模式降级也失败: {params.stock_code} - {fallback_e}")
                        kline_df = None

            if kline_df is None or getattr(kline_df, 'empty', True):
                return None

            # 交付/缓存前全行校验标的/周期/复权与请求一致,错票错周期错复权不贴请求标签
            if not _validate_kline_identity(kline_df, params.stock_code, params.period,
                                            getattr(params, 'adjustment', None)):
                self.logger.error(f"K线身份/周期/复权不一致拒绝交付: 请求{params.stock_code}/{params.period}")
                return None
            # 日期校验+排序后再截取:倒序上游不得取到最旧段,重复/未来/坏日期拒绝
            _dcol = next((c for c in ('datetime','date','trade_date','time')
                          if c in kline_df.columns), None)
            if _dcol is not None:
                import pandas as _pd0
                _dts = _pd0.to_datetime(kline_df[_dcol], errors='coerce')
                from core.future_gate import axis_has_future as _ahf221
                if _dts.isna().any() or _dts.duplicated().any() \
                        or _ahf221(_dts, date_only=_dcol in ('date','trade_date')):
                    self.logger.error(f"K线日期坏/重复/未来拒绝交付: {params.stock_code}")
                    return None
                kline_df = kline_df.assign(**{_dcol: _dts}).sort_values(_dcol).reset_index(drop=True)
            # 回退路径不传日期范围(迭代72): 交付/缓存前按请求范围过滤校验,
            # 范围外数据不得按范围键缓存冒充请求区间
            if params.start_date or params.end_date:
                _col = next((c for c in ('datetime','date','trade_date','time')
                             if c in kline_df.columns), None)
                if _col is None:
                    self.logger.error(f"K线无日期列无法校验范围,拒绝交付: {params.stock_code}")
                    return None
                import pandas as _pd
                _dates = _pd.to_datetime(kline_df[_col], errors='coerce')
                _mask = _dates.notna()
                if params.start_date:
                    _mask &= _dates >= _pd.to_datetime(params.start_date)
                if params.end_date:
                    _mask &= _dates <= _pd.to_datetime(params.end_date) + _pd.Timedelta(days=1) - _pd.Timedelta(seconds=1)
                kline_df = kline_df[_mask].copy()
                if kline_df.empty:
                    self.logger.warning(f"K线过滤后不在请求范围: {params.stock_code}")
                    return None
            if params.count and len(kline_df) > params.count:
                kline_df = kline_df.tail(params.count).copy()

            # 新鲜数据与缓存命中同等质量门:坏OHLC/bool/负价负量不交付不入缓存
            if not self._kline_df_quality_ok(kline_df):
                self.logger.error(f"K线新鲜数据质量门未过拒绝交付: {params.stock_code}")
                return None
            # 转换为KlineData对象
            # 未来 end:钳到今天交付+coverage partial 披露,不整批拒绝
            # (KlineData 模型拒绝未来 end_date);requested_end 在 attrs 保留原值
            import pandas as _pd_clamp
            _end_clamped = params.end_date
            if _end_clamped is not None and _pd_clamp.to_datetime(_end_clamped) > _pd_clamp.Timestamp.now():
                _end_clamped = _pd_clamp.Timestamp.now().normalize()
            kline_data = KlineData(
                stock_code=params.stock_code,
                period=params.period,
                data=kline_df,
                start_date=params.start_date,
                end_date=_end_clamped,
                count=params.count
            )

            # 区间覆盖核验:不足标 partial/degraded 交付但不入正缓存
            _cov_partial, _cov_attrs = _kline_coverage(kline_df, params)
            kline_df.attrs.update(_cov_attrs)
            _short = bool(params.count and len(kline_df) < params.count and not (params.start_date or params.end_date))
            if _short or _cov_partial:
                kline_df.attrs['partial'] = True
                kline_df.attrs['degraded'] = True
            # KlineData 已深拷贝 df,attrs 须在构造后同步到交付对象
            kline_data.data.attrs.update(kline_df.attrs)
            # 缓存结果:partial/degraded/stale/error/数量不足/覆盖不足不入正缓存
            _ka = getattr(kline_df,'attrs',{}) or {}
            from core.bool_parsing import strict_bool as _sb_repo2, is_valid_bool_value as _ivb_repo2
            _ka_deg = any(_k in _ka and _ka[_k] is not None and (not _ivb_repo2(_ka[_k]) or _sb_repo2(_ka[_k]))
                          for _k in ('partial', 'degraded', 'is_degraded', 'stale')) \
                or bool(_ka.get('error')) \
                or ('complete' in _ka and _ka['complete'] is not None
                    and (not _ivb_repo2(_ka['complete']) or not _sb_repo2(_ka['complete'])))
            if getattr(self, '_unified_cache', None) is not None and not (_ka_deg or _short or _cov_partial):
                from datetime import timedelta
                import copy as _cp2; self._unified_cache.set(cache_key, _cp2.deepcopy(kline_data), ttl=timedelta(minutes=5), namespace=getattr(self, '_cache_namespace', 'kline_repository'))
            return kline_data

        except Exception as e:
            self.logger.error(f"Failed to get kline data: {e}")
            import traceback
            self.logger.error(traceback.format_exc())
            return None

    def get_latest_price(self, stock_code: str) -> Optional[float]:
        """获取最新价格"""
        try:
            if not self.is_connected():
                self._auto_connect()
                if getattr(self,'_explicitly_disconnected',False): raise RuntimeError('repository_disconnected')

            # 获取最新一条K线数据
            params = QueryParams(stock_code=stock_code, period='D', count=1)
            kline_data = self.get_kline_data(params)

            if kline_data and not kline_data.data.empty:
                _df = kline_data.data
                if _df.attrs.get('stale') or _df.attrs.get('error'):
                    self.last_latest_price_error = _df.attrs.get('error') or 'stale'
                    return None
                _price = float(_df.iloc[-1]['close'])
                import math as _math
                if not (_math.isfinite(_price) and _price > 0):
                    self.last_latest_price_error = 'non_finite_price'
                    return None
                # 无戳时按日期列做4天年龄门,旧收盘不冒充最新价
                _col = 'datetime' if 'datetime' in _df.columns else ('date' if 'date' in _df.columns else None)
                if _col is None:
                    self.last_latest_price_error = 'no_date_column'  # 无日期无法验新鲜度,陈旧收盘不冒充最新价
                    return None
                if _col:
                    import pandas as _pd
                    _maxd = _pd.to_datetime(_df[_col], errors='coerce').max()
                    if _pd.isna(_maxd):
                        self.last_latest_price_error = 'invalid_date'
                        return None
                    _age = (_pd.Timestamp.now() - _maxd).total_seconds()/86400
                    if not __import__('math').isfinite(_age) or _age > 4 or _age < -1:
                        self.last_latest_price_error = 'stale'
                        return None
                return _price

            return None

        except Exception as e:
            self.logger.error(
                f"Failed to get latest price for {stock_code}: {e}")
            return None

    def update_kline(self, stock_code: str, period: str, data: pd.DataFrame) -> bool:
        """更新K线数据"""
        try:
            if not stock_code or not period:
                self.logger.error("股票代码和周期不能为空")
                return False

            # 落盘前先质检(迭代72: 此前先落盘后质检,坏数据已持久化;
            # 且同一份数据灌所有范围缓存,范围元数据与内容错配)
            if data is None or getattr(data, 'empty', True) \
                    or not _validate_kline_identity(data, stock_code, period) \
                    or not self._kline_df_quality_ok(data):
                self.logger.warning(f"K线更新质量门未过,拒绝落盘: {stock_code}")
                return False
            if not hasattr(self.data_manager, 'update_kline') \
                    or not _receipt_ok(self.data_manager.update_kline(stock_code, period, data)):
                self.logger.warning(f"K线落库无回执,拒绝报更新成功: {stock_code}")
                return False
            # 匹配缓存直接失效,下次按各自范围重拉,不整表替换
            _n = self._invalidate_kline_cache(stock_code=stock_code, period=period)
            if _n < 0:
                self.logger.error("K线缓存失效失败")
                return False
            self.logger.debug(f"K线数据已更新（失效缓存{_n}键）: {stock_code} {period}")
            return True

        except Exception as e:
            self.logger.error(f"更新K线数据失败: {e}")
            return False

    def delete_kline(self, stock_code: str, period: str = None, start_date: str = None, end_date: str = None) -> bool:
        """删除K线数据"""
        try:
            if not stock_code:
                self.logger.error("股票代码不能为空")
                return False

            if self._invalidate_kline_cache(stock_code=stock_code, period=period) < 0:
                self.logger.error("K线缓存删除失败")
                return False
            self.logger.debug(f"K线数据已从缓存删除: {stock_code} {period}")

            if hasattr(self.data_manager, 'delete_kline'):
                return _receipt_ok(self.data_manager.delete_kline(stock_code, period, start_date, end_date))
            else:
                self.logger.warning("数据管理器不支持delete_kline方法")
                return False

        except Exception as e:
            self.logger.error(f"删除K线数据失败: {e}")
            return False

    def add_kline(self, stock_code: str, period: str, data: pd.DataFrame) -> bool:
        """添加K线数据"""
        try:
            if not stock_code or not period or data is None or getattr(data, 'empty', True) \
                    or not _validate_kline_identity(data, stock_code, period) \
                    or not self._kline_df_quality_ok(data):
                self.logger.error("参数无效或K线身份/质量门未过,拒绝落库")
                return False

            if hasattr(self.data_manager, 'add_kline'):
                result = _receipt_ok(self.data_manager.add_kline(stock_code, period, data))
                if result:
                    # 失效统一缓存实际键,旧条目不得遮蔽新数据
                    if self.refresh_data(stock_code=stock_code, period=period) < 0:
                        self.logger.error("add_kline后缓存失效失败")
                        return False
                return result
            else:
                self.logger.warning("数据管理器不支持add_kline方法")
                return False

        except Exception as e:
            self.logger.error(f"添加K线数据失败: {e}")
            return False

    def batch_update_klines(self, updates: List[Dict[str, Any]]) -> Tuple[int, int]:
        """批量更新K线数据"""
        success = 0
        failed = 0
        for update in updates:
            stock_code = update.get('stock_code')
            period = update.get('period')
            data = update.get('data')
            if stock_code and period and data is not None:
                if self.update_kline(stock_code, period, data):
                    success += 1
                else:
                    failed += 1
            else:
                failed += 1
        self.logger.info(f"批量更新K线完成: 成功={success}, 失败={failed}")
        return success, failed

    def _actual_cache_keys(self) -> List[str]:
        """实际键:统一缓存命名空间扫实际键 + 本地回退 dict,不靠登记猜测"""
        keys = set(self._cache.keys())
        uc = getattr(self, '_unified_cache', None)
        if uc is not None and hasattr(uc, 'get_namespace_keys'):
            keys |= set(uc.get_namespace_keys(getattr(self, '_cache_namespace', 'kline_repository')))
        return list(keys)

    def _cache_key_meta(self, key):
        """键->(stock_code, period):可解析段/索引/回读缓存值;未知返None。
        旧哈希键靠回读KlineData.stock_code/period真识别,不猜。"""
        from urllib.parse import unquote as _uq
        parts = str(key).split(':')
        if len(parts) == 5 and parts[0] == 'kline':
            return _uq(parts[2]), _uq(parts[3])
        idx = getattr(self, '_cache_key_index', {}) or {}
        if key in idx:
            return idx[key]
        # 旧下划线键 {asset}_{code}_{period}_...(值为空也须可解析)
        uparts = str(key).split('_')
        _periods = {'D', 'W', 'M', '1m', '5m', '15m', '30m', '60m', '1H', 'daily', 'weekly', 'monthly'}
        for i in range(1, len(uparts)):
            if uparts[i] in _periods and uparts[i - 1]:
                return uparts[i - 1], uparts[i]
        val = self._cache.get(key)
        if val is None:
            uc = getattr(self, '_unified_cache', None)
            if uc is not None:
                try:
                    val = uc.get(key, namespace=getattr(self, '_cache_namespace', 'kline_repository'))
                except Exception:
                    return None
        if val is None:
            return None
        code, _code_bad = _alias_identity_value(
            val, ('stock_code', 'symbol', 'code', 'ts_code', 'ticker'))
        if _code_bad:
            return None
        per = getattr(val, 'period', None)
        if isinstance(val, dict):
            per = per or val.get('period')
        if code:
            meta = (str(code), str(per) if per is not None else None)
            self.__dict__.setdefault('_cache_key_index', {})[key] = meta
            return meta
        return None

    def _invalidate_kline_cache(self, stock_code=None, period=None) -> int:
        """按代码/周期真失效:未知不透明键保守一并删(防陈旧冒充),删不掉返-1。"""
        count = 0
        for key in self._actual_cache_keys():
            meta = self._cache_key_meta(key)
            if meta is None:
                match = True  # 无法证明不属于目标,保守删除
            else:
                code, per = meta
                match = True
                if stock_code and not _identity_matches(code, stock_code):
                    match = False
                if period and per is not None and _norm_period(per) != _norm_period(period):
                    match = False
                if period and per is None:
                    match = True
            if not match:
                continue
            if not self._delete_cache_key(key):
                self.logger.error(f"K线缓存删除失败: {key}")
                return -1
            count += 1
        return count

    def _delete_cache_key(self, key: str) -> bool:
        ok = True
        try:
            if key in self._cache:
                del self._cache[key]
            uc = getattr(self, '_unified_cache', None)
            if uc is not None:
                # delete 返 False 可能键本不存在;以回读仍存在才算失败
                uc.delete(key, namespace=getattr(self, '_cache_namespace', 'kline_repository'))
                if uc.get(key, namespace=getattr(self, '_cache_namespace', 'kline_repository')) is not None:
                    ok = False
        except Exception as e:
            self.logger.error(f"K线缓存键删除异常: {key}: {e}")
            ok = False
        if ok:
            (getattr(self, '_cache_key_index', {}) or {}).pop(key, None)
        return ok

    def clear_cache(self) -> int:
        """清除缓存(统一命名空间实际键+本地),返实际清除数,失败 -1 不假清空"""
        try:
            local = len(self._cache); self._cache.clear()
            uc = getattr(self, '_unified_cache', None)
            if uc is None:
                self.__dict__.setdefault('_cache_key_index', {}).clear()
                return local
            cleared = uc.clear_namespace(getattr(self, '_cache_namespace', 'kline_repository'))
            if cleared is None or cleared < 0:
                self.logger.error("K线统一缓存清空失败")
                return -1
            # 回读确认真清空
            if self._actual_cache_keys():
                self.logger.error("K线统一缓存清空后仍有残留键")
                return -1
            self.__dict__.setdefault('_cache_key_index', {}).clear()
            return local + int(cleared)
        except Exception as e:
            self.logger.error(f"K线缓存清空失败: {e}")
            return -1

    def get_cached_symbols(self) -> List[str]:
        """获取已缓存的股票代码真清单(解析段键/索引/回读值)"""
        symbols = set()
        for key in self._actual_cache_keys():
            meta = self._cache_key_meta(key)
            if meta and meta[0]:
                symbols.add(meta[0])
        return sorted(symbols)

    def refresh_data(self, stock_code: str = None, period: str = None) -> int:
        """刷新数据:按代码/周期真失效实际键,返实际清除数,任一失败 -1"""
        try:
            if not stock_code and not period:
                return self.clear_cache()
            count = self._invalidate_kline_cache(stock_code=stock_code, period=period)
            if count >= 0:
                self.logger.info(f"缓存已刷新: 清除{count}条记录")
            return count
        except Exception as e:
            self.logger.error(f"K线缓存刷新失败: {e}")
            return -1


class MarketRepository(BaseRepository):
    """市场数据仓库"""

    def __init__(self, data_manager=None, uni_plugin_manager=None):
        super().__init__()
        self.data_manager = data_manager
        self.uni_plugin_manager = uni_plugin_manager
        self._market_cache = {}
        self._explicitly_disconnected = False

    def connect(self) -> bool:
        """连接数据源"""
        self._explicitly_disconnected = False
        try:
            if self.data_manager is None:
                from core.services.unified_data_manager import get_unified_data_manager
                self.data_manager = get_unified_data_manager()
            if isinstance(self.data_manager, (FallbackDataManager, MinimalDataManager)):
                self.logger.error("market fallback空管理器不算真连接")
                self._connect_failed = True
                return False
            if not any(callable(getattr(self.data_manager, m, None))
                       for m in ('get_market_data','get_market_data_range','get_index_data')):
                self.logger.error("market data_manager无必需方法,不报已连接")
                self._connect_failed = True
                return False
            self._connect_failed = False
            return True
        except Exception as e:
            self.logger.error(f"Failed to connect market repository: {e}")
            self._create_fallback_data_manager()
            self._connect_failed = True
            return False  # fallback returns empty data; not a real connection

    def disconnect(self) -> None:
        """断开连接"""
        self._explicitly_disconnected = True
        self._market_cache.clear()

    def is_connected(self) -> bool:
        """检查连接状态（fallback 空管理器不算已连接）"""
        if getattr(self, '_explicitly_disconnected', False) or getattr(self, '_connect_failed', False):
            return False
        return self.data_manager is not None and not isinstance(
            self.data_manager, (FallbackDataManager, MinimalDataManager))

    def _create_fallback_data_manager(self) -> None:
        """创建备用数据管理器"""
        try:
            self.data_manager = FallbackDataManager()
            self.logger.info(
                "Created fallback data manager for market repository")
        except Exception as e:
            self.logger.error(f"Failed to create fallback data manager: {e}")
            self.data_manager = MinimalDataManager()

    def get_market_data(self, index_code: str, date: Optional[datetime] = None) -> Optional[MarketData]:
        """获取市场数据"""
        try:
            if not self.is_connected():
                self._auto_connect()
                if getattr(self,'_explicitly_disconnected',False): raise RuntimeError('repository_disconnected')

            # 从数据管理器获取市场数据
            market_dict = self.data_manager.get_market_data(index_code, date)
            if not market_dict:
                self.last_market_data_error = 'empty'
                return None
            if not _valid_market_dict(market_dict) or market_dict.get('volume') is None or market_dict.get('amount') is None:
                self.last_market_data_error = 'invalid_fields'
                self.logger.error(f"指数行情字段缺失/非法,拒绝编0价: {index_code}")
                return None
            if not isinstance(market_dict, dict):
                self.last_market_data_error = 'invalid_market_row'; return None
            _id_vals = [market_dict.get(c) for c in ('index_code', 'symbol', 'code', 'ts_code')
                        if _norm_identity(market_dict.get(c))]
            if not _id_vals:
                self.last_market_data_error = 'index_identity_missing'; return None
            try:
                from core.symbol_identity import identity_conflict as _ic213
                _alias_conflict = _ic213(_id_vals)
            except Exception:
                _alias_conflict = True
            if _alias_conflict or any(
                    not _identity_matches(v, index_code) for v in _id_vals):
                self.last_market_data_error='index_code_mismatch'; return None
            if market_dict.get('index_name') is not None and (
                    not isinstance(market_dict.get('index_name'), str)
                    or not market_dict.get('index_name').strip()):
                self.last_market_data_error = 'invalid_index_name'; return None
            try:
                _d=market_dict['date']; _d=_d if isinstance(_d,datetime) else datetime.fromisoformat(str(_d))
                if (_d.replace(tzinfo=None)-datetime.now()).total_seconds() > 86400:
                    self.last_market_data_error='future_date'; return None
            except Exception:
                self.last_market_data_error='invalid_date'; return None
            # 请求日期须等于实际日期:旧数据不得冒充所求日交付
            if date is not None:
                _req = date if isinstance(date, datetime) else datetime.fromisoformat(str(date))
                if _d.date() != _req.date():
                    self.last_market_data_error = f'date_mismatch:requested={_req.date()} actual={_d.date()}'
                    self.logger.error(f"指数行情日期不一致拒绝: {index_code} {self.last_market_data_error}")
                    return None
            self.last_market_data_error = None

            # 转换为MarketData对象(date字符串映射为datetime,不盖now)
            market_data = MarketData(
                date=_d,
                index_code=market_dict.get('index_code') or _id_vals[0],
                index_name=market_dict.get('index_name') or index_code,
                open=market_dict.get('open', 0.0),
                high=market_dict.get('high', 0.0),
                low=market_dict.get('low', 0.0),
                close=market_dict.get('close', 0.0),
                volume=market_dict.get('volume', 0.0),
                amount=market_dict.get('amount', 0.0),
                change=market_dict.get('change'),
                change_pct=market_dict.get('change_pct')
            )

            return market_data

        except Exception as e:
            self.last_market_data_error = str(e)
            self.logger.error(
                f"Failed to get market data for {index_code}: {e}")
            return None

    def get_market_indices(self) -> List[str]:
        """获取市场指数列表"""
        try:
            if not self.is_connected():
                self._auto_connect()
                if getattr(self,'_explicitly_disconnected',False): raise RuntimeError('repository_disconnected')

            _idx = self.data_manager.get_market_indices()
            # list[str]校验去重:字符串"false"/非list/坏项整批拒绝不拆字符冒充清单
            if isinstance(_idx, tuple):
                _idx = list(_idx)
            # dict项提取code/index_code/symbol成str;其余坏项整批拒绝
            _codes = []
            if isinstance(_idx, list):
                for x in _idx:
                    if isinstance(x, dict):
                        x, _x_bad = _alias_identity_value(
                            x, ('code', 'index_code', 'symbol', 'ts_code'))
                        if _x_bad:
                            x = None
                    _codes.append(x)
            if not isinstance(_idx, list) or any(
                    not isinstance(x, str) or not x.strip() or x != x.strip()
                    or x.strip().lower() in ('false', 'true', 'none', 'nan', 'null')
                    for x in _codes):
                self.last_market_indices_error = f'invalid_indices:{type(_idx).__name__}'
                self.logger.error(f"市场指数清单格式非法拒绝: {_idx!r:.200}")
                return []
            self.last_market_indices_error = None
            return list(dict.fromkeys(_codes))

        except Exception as e:
            self.last_market_indices_error = str(e)
            self.logger.error(f"Failed to get market indices: {e}")
            return []

    def update_market_data(self, index_code: str, data: Dict[str, Any]) -> bool:
        """更新市场数据"""
        try:
            if not index_code:
                self.logger.error("指数代码不能为空")
                return False

            cache_key = index_code
            if not hasattr(self.data_manager, 'update_market_data'):
                self.logger.warning("数据管理器不支持update_market_data,缓存更新不冒充落库")
                return False
            data = _validate_market_update(index_code, data)
            if data is None:
                self.logger.error("update_market_data字段白名单/类型/身份校验失败整批拒绝")
                return False
            if not _receipt_ok(self.data_manager.update_market_data(index_code, data)):
                return False
            _date_suffix = None
            if data.get('date') is not None:
                _dd = _parse_date_value(data.get('date'))
                _date_suffix = _dd.strftime('%Y%m%d') if _dd else None
            if cache_key in self._market_cache:
                cached = self._market_cache[cache_key]
                for key, value in data.items():
                    if key in ('index_code', 'symbol', 'code', 'ts_code'):
                        continue
                    if hasattr(cached, key):
                        setattr(cached, key, value)
                _invalidate_equivalent_cache(
                    self._market_cache, index_code, keep_key=cache_key,
                    date_suffix=_date_suffix)
            else:
                _invalidate_equivalent_cache(
                    self._market_cache, index_code, date_suffix=_date_suffix)
            return True

        except Exception as e:
            self.logger.error(f"更新市场数据失败: {e}")
            return False

    def delete_market_data(self, index_code: str, date: datetime = None) -> bool:
        """删除市场数据"""
        try:
            if not index_code:
                self.logger.error("指数代码不能为空")
                return False

            if date:
                cache_key = f"{index_code}_{date.strftime('%Y%m%d')}"
            else:
                cache_key = index_code

            if hasattr(self.data_manager, 'delete_market_data'):
                if not _receipt_ok(self.data_manager.delete_market_data(index_code, date)):
                    return False
                _ds213 = None
                if date is not None:
                    _dd213 = _parse_date_value(date)
                    _ds213 = _dd213.strftime('%Y%m%d') if _dd213 else None
                _invalidate_equivalent_cache(
                    self._market_cache, index_code, date_suffix=_ds213)
                return True
            else:
                self.logger.warning("数据管理器不支持delete_market_data方法")
                return False

        except Exception as e:
            self.logger.error(f"删除市场数据失败: {e}")
            return False

    def add_market_data(self, market_data: Dict[str, Any]) -> bool:
        """添加市场数据:复用 update 校验+index_code/date 到
        code/trade_date 契约映射,不绕校验直写。"""
        try:
            _validated = _validate_market_add(market_data)
            if _validated is None:
                self.logger.error("add_market_data字段白名单/类型/身份/OHLC校验失败整批拒绝")
                self.last_add_market_error = 'invalid_market_data'
                return False
            if hasattr(self.data_manager, 'add_market_data'):
                result = _receipt_ok(self.data_manager.add_market_data(_validated))
                if result:
                    self._market_cache.clear()
                    self.last_add_market_error = None
                return result
            else:
                self.logger.warning("数据管理器不支持add_market_data方法")
                return False
        except Exception as e:
            self.logger.error(f"添加市场数据失败: {e}")
            return False

    def batch_update_market_data(self, updates: List[Dict[str, Any]]) -> Tuple[int, int]:
        """批量更新市场数据:整批预校验+规范身份/日期分组,
        等价身份同日冲突整批拒绝,完全相同去重不双计。"""
        if not isinstance(updates, (list, tuple)) or len(updates) > _MAX_LIST_ITEMS:
            return 0, 1 if not isinstance(updates, (list, tuple)) else len(updates)
        _groups, _unique = {}, []
        for update in updates:
            _upd_idx, _upd_bad = (_alias_identity_value(
                update, ('index_code', 'code', 'symbol', 'ts_code'))
                if isinstance(update, dict) else (None, True))
            if not isinstance(update, dict) or _upd_bad or not _upd_idx \
                    or _validate_market_update(_upd_idx, update) is None:
                self.logger.error("batch_update_market_data整批预校验失败,整批拒绝")
                return 0, len(updates)
            update = {**update, 'index_code': _upd_idx}
            _key_id = _canonical_identity_key(_upd_idx)
            if _key_id is None:
                return 0, len(updates)
            _validated = _validate_market_update(_upd_idx, update)
            _day = _parse_date_value(_validated.get('date')) \
                if _validated.get('date') is not None else None
            _key = (_key_id, _day.isoformat() if _day else None)
            _payload = {k: (v.isoformat() if hasattr(v, 'isoformat') else v)
                        for k, v in _validated.items()
                        if k not in ('index_code', 'symbol', 'code', 'ts_code')}
            if _key in _groups:
                if _groups[_key] != _payload:
                    self.logger.error(
                        f"batch_update_market_data等价身份冲突整批拒绝: {_key}")
                    self.last_batch_error = f'duplicate_identity_conflict:{_key}'
                    return 0, len(updates)
                continue
            _groups[_key] = _payload
            _unique.append(update)
        self.last_batch_dedup_count = len(updates) - len(_unique)
        success = failed = 0
        for update in _unique:
            if self.update_market_data(update.get('index_code'), update):
                success += 1
            else:
                failed += 1
        self.logger.info(f"批量更新市场数据完成: 成功={success}, 失败={failed}")
        return success, failed

    def get_market_data_range(self, index_code: str, start_date: datetime, end_date: datetime) -> List[MarketData]:
        """时间段市场数据:身份全互核/重复日期冲突剔除/升序交付/
        倒置区间明确错误/有界物化截断披露。"""
        _start_day = _parse_date_value(start_date)
        _end_day = _parse_date_value(end_date)
        if _start_day is None or _end_day is None:
            self.last_market_range_error = 'invalid_range_date'
            self.last_market_range_dropped = 0
            self.last_market_range_partial = True
            return []
        if _start_day > _end_day:
            self.last_market_range_error = (
                f'invalid_range_inverted:start={_start_day} end={_end_day}')
            self.last_market_range_dropped = 0
            self.last_market_range_partial = True
            self.logger.error(f"市场数据区间倒置拒绝: {self.last_market_range_error}")
            return []
        try:
            if not hasattr(self.data_manager, 'get_market_data_range'):
                self.logger.warning("数据管理器不支持get_market_data_range方法")
                self.last_market_range_error = 'get_market_data_range_unsupported'
                return []
            raw_data = self.data_manager.get_market_data_range(
                index_code, start_date, end_date)
            if isinstance(raw_data, (str, bytes)):
                self.last_market_range_error = 'invalid_range_payload'
                self.last_market_range_partial = True
                return []
            _items, _truncated = _bounded_items(
                [raw_data] if isinstance(raw_data, (dict, MarketData)) else raw_data)
            result, _dropped, _by_day, _dedup = [], 0, {}, 0
            for item in _items:
                try:
                    if isinstance(item, MarketData):
                        _id_vals = [item.index_code]
                        _d = {'date': item.date, 'index_code': item.index_code,
                              'open': item.open, 'high': item.high,
                              'low': item.low, 'close': item.close,
                              'volume': item.volume, 'amount': item.amount,
                              'change': item.change,
                              'change_pct': item.change_pct}
                        if not _valid_market_dict(_d):
                            _dropped += 1; continue
                        _day = _parse_date_value(item.date)
                        _row = _copy.deepcopy(item)
                    elif isinstance(item, dict):
                        _id_vals = [item.get(c) for c in
                                    ('index_code', 'symbol', 'code', 'ts_code')
                                    if _norm_identity(item.get(c))]
                        if not _valid_market_dict(item) \
                                or item.get('volume') is None \
                                or item.get('amount') is None:
                            _dropped += 1; continue
                        _day = _parse_date_value(item.get('date'))
                        if _day is None:
                            _dropped += 1; continue
                        if item.get('index_name') is not None and (
                                not isinstance(item.get('index_name'), str)
                                or not item.get('index_name').strip()):
                            _dropped += 1; continue
                        _row = MarketData(
                            date=datetime(_day.year, _day.month, _day.day),
                            index_code=item.get('index_code') or (_id_vals[0] if _id_vals else index_code),
                            index_name=item.get('index_name') or index_code,
                            open=item.get('open'), high=item.get('high'),
                            low=item.get('low'), close=item.get('close'),
                            volume=item.get('volume'), amount=item.get('amount'),
                            change=item.get('change'),
                            change_pct=item.get('change_pct'))
                    else:
                        _dropped += 1; continue
                except Exception:
                    _dropped += 1; continue
                # 身份缺失/别名冲突/与请求不一致整行剔除披露
                if not _id_vals:
                    _dropped += 1; continue
                try:
                    from core.symbol_identity import identity_conflict as _ic213
                    _alias_conflict = _ic213(_id_vals)
                except Exception:
                    _alias_conflict = True
                if _alias_conflict or any(
                        not _identity_matches(v, index_code) for v in _id_vals):
                    _dropped += 1; continue
                if _day is None or not (_start_day <= _day <= _end_day):
                    _dropped += 1; continue
                _payload = (_row.open, _row.high, _row.low, _row.close,
                            _row.volume, _row.amount, _row.change,
                            _row.change_pct)
                if _day in _by_day:
                    if _by_day[_day] == _payload:
                        _dedup += 1  # 完全相同重复日期去重不双计
                    else:
                        _dropped += 1  # 同日冲突剔后行披露
                    continue
                _by_day[_day] = _payload
                result.append(_row)
            result.sort(key=lambda x: _parse_date_value(x.date))
            self.last_market_range_truncated = _truncated
            self.last_market_range_dedup_count = _dedup
            self.last_market_range_partial = bool(_dropped or _truncated)
            _err_parts = []
            if _dropped:
                _err_parts.append(f'dropped_invalid:{_dropped}')
            if _truncated:
                _err_parts.append(f'truncated_at={_MAX_LIST_ITEMS}')
            self.last_market_range_error = ';'.join(_err_parts) or None
            self.last_market_range_dropped = _dropped
            return result
        except Exception as e:
            self.last_market_range_error = str(e)
            self.last_market_range_partial = True
            self.logger.error(f"获取时间段市场数据失败: {e}")
            return []

    def clear_cache(self) -> None:
        """清除缓存"""
        self._market_cache.clear()
        self.logger.debug("市场数据缓存已清除")

    def refresh_market_indices(self) -> List[str]:
        """刷新市场指数列表"""
        try:
            indices = self.get_market_indices()
            self.logger.info(f"市场指数列表已刷新: {len(indices)}个指数")
            return indices
        except Exception as e:
            self.logger.error(f"刷新市场指数列表失败: {e}")
            return []


class FallbackDataManager:
    """备用数据管理器 - 提供基本的数据获取功能"""

    def __init__(self):
        self.logger = logger.bind(module=self.__class__.__name__)
        self.logger.info("FallbackDataManager初始化")

    def get_kdata(self, stock_code: str, period: str = 'D', count: int = 365) -> pd.DataFrame:
        """获取K线数据"""
        self.logger.warning(f"FallbackDataManager: 无法获取K线数据 {stock_code}")
        return pd.DataFrame()

    def get_k_data(self, stock_code: str, period: str = 'D', count: int = 365) -> pd.DataFrame:
        """获取K线数据（兼容接口）"""
        return self.get_kdata(stock_code, period, count)

    def get_stock_info(self, stock_code: str) -> Dict[str, Any]:
        """获取股票信息"""
        self.logger.warning(f"FallbackDataManager: 无法获取股票信息 {stock_code}")
        return {}

    def get_stock_list(self, market: str = 'all') -> List[Dict[str, Any]]:
        """获取股票列表"""
        self.logger.warning("FallbackDataManager: 无法获取股票列表")
        return []


class MinimalDataManager:
    """最小数据管理器 - 最后的备用方案"""

    def __init__(self):
        self.logger = logger.bind(module=self.__class__.__name__)
        self.logger.info("MinimalDataManager初始化")

    def get_kdata(self, stock_code: str, period: str = 'D', count: int = 365) -> pd.DataFrame:
        """获取K线数据"""
        self.logger.error(f"MinimalDataManager: 系统无法获取数据 {stock_code}")
        return pd.DataFrame()

    def get_k_data(self, stock_code: str, period: str = 'D', count: int = 365) -> pd.DataFrame:
        """获取K线数据（兼容接口）"""
        return self.get_kdata(stock_code, period, count)

    def get_stock_info(self, stock_code: str) -> Dict[str, Any]:
        """获取股票信息"""
        self.logger.error(f"MinimalDataManager: 系统无法获取股票信息 {stock_code}")
        return {}

    def get_stock_list(self, market: str = 'all') -> List[Dict[str, Any]]:
        """获取股票列表"""
        self.logger.error("MinimalDataManager: 系统无法获取股票列表")
        return []
