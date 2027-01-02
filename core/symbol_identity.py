"""标的身份匹配:双边带市场时市场必须一致,裸代码可补全。

000001.SH 不得冒充 000001.SZ;SH600000 与 600000.SH 等价;
600000 与 600000.SH 可匹配(一边裸代码)。非A股符号按整串代码比。
"""
import re

_MARKET_ALIAS = {'SSE': 'SH', 'SZSE': 'SZ', 'BSE': 'BJ', 'SH': 'SH', 'SZ': 'SZ', 'BJ': 'BJ'}
_PREFIX_RE = re.compile(r'^(SH|SZ|BJ)(?=\d)')


def parse_symbol(value):
    """返回 (market|None, code);空/无效返回 (None, '')。"""
    s = str(value or '').strip().upper()
    if not s or s in ('NAN', 'NONE', '<NA>'):
        return None, ''
    market = None
    if '.' in s:
        code, _, suffix = s.rpartition('.')
        if code and suffix:
            market = _MARKET_ALIAS.get(suffix, suffix)
            s = code
    m = _PREFIX_RE.match(s)
    if m:
        prefix_market = m.group(1)
        if market is not None and market != prefix_market:
            return 'CONFLICT', s  # 前后缀市场冲突,永不匹配
        market = prefix_market
        s = s[m.end():]
    return market, s


def symbols_match(a, b) -> bool:
    ma, ca = parse_symbol(a)
    mb, cb = parse_symbol(b)
    if not ca or not cb or ca != cb:
        return False
    if ma == 'CONFLICT' or mb == 'CONFLICT':
        return False
    return ma is None or mb is None or ma == mb


def a_share_market_code(symbol):
    """A股身份校验:返回 (market, bare_code);前后缀与代码段冲突/
    未知/非6位数字返回 (None,'')。剥后缀前必须先过此门,
    禁止先剥再按代码段猜市场(000001.SH冒充深市个股)。"""
    from core.quant_rules import infer_market
    raw = str(symbol or '').strip().upper()
    mkt = infer_market(raw)
    if mkt is None:
        return None, ''
    market, code = parse_symbol(raw)
    if market == 'CONFLICT' or len(code) != 6 or not code.isdigit():
        return None, ''
    if market is not None and market != mkt:
        return None, ''
    return mkt, code


def all_symbols_match(values, expected) -> bool:
    vals = list(values)
    return bool(vals) and all(symbols_match(v, expected) for v in vals)


IDENTITY_COLUMNS = ('symbol', 'code', 'stock_code', 'ts_code')


_PLACEHOLDER_CODES = frozenset({
    'TRUE', 'FALSE', 'YES', 'NO', 'NULL', 'NONE', 'NAN', '<NA>', 'NA',
    'UNKNOWN', 'UNDEFINED', 'MISSING', 'ERROR', 'FAILED', 'PENDING'})
_IDENTITY_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._/-]*$')


def is_valid_identity_value(value) -> bool:
    """身份列单值严格校验:须字符串、非占位词(true/false/unknown 等
    bool/状态字符串不得冒充标的)、市场后缀须字母且 A 股后缀与代码段
    一致。int/float/bool 身份(600000/600000.0/True)一律拒绝——
    身份列类型即契约,数值强转会丢前导零/市场信息。"""
    if not isinstance(value, str):
        return False
    _s = value.strip()
    if not _s or _s.upper() in _PLACEHOLDER_CODES or not _IDENTITY_RE.match(_s):
        return False
    _market, _code = parse_symbol(_s)
    if not _code or _market == 'CONFLICT' or _code in _PLACEHOLDER_CODES:
        return False
    if _market is not None and not _market.isalpha():
        return False
    if len(_code) == 6 and _code.isdigit() and _market is not None:
        if _market not in ('SH', 'SZ', 'BJ'):
            return False
        if a_share_market_code(_s)[0] != _market:
            return False
    return True


def canonical_key(value):
    """规范聚合键:带市场 CODE.MKT,裸码 CODE;冲突/无效返回 None。"""
    market, code = parse_symbol(value)
    if not code or market == 'CONFLICT':
        return None
    return f"{code}.{market}" if market else code


def identity_conflict(values) -> bool:
    """一组身份值两两互核:任一无效/冲突/不一致返回 True。"""
    vals = [v for v in values if v is not None and str(v).strip() not in ('', 'nan', 'None', 'NaN', '<NA>')]
    if not vals:
        return True
    # bool/float/占位词身份无效(True/'true'/600000.0 不得与真标的互核通过);
    # int 裸码保留旧契约(部分调用方传 int 代码),身份列入口另做类型严检
    if any(isinstance(v, (bool, float)) or type(v).__name__ == 'bool_'
           or (isinstance(v, str) and not is_valid_identity_value(v))
           for v in vals):
        return True
    # iter170: 单值无效/前后缀冲突/代码段与市场冲突也算冲突
    if any(canonical_key(v) is None for v in vals):
        return True
    for v in vals:
        _market, _code = parse_symbol(v)
        if _market in ('SH', 'SZ', 'BJ') and len(_code) == 6 and _code.isdigit():
            if a_share_market_code(v)[0] != _market:
                return True
    return any(not symbols_match(vals[0], v) for v in vals[1:])


def validate_identity_columns(data, expected=None):
    """DataFrame 全身份列互核;返回规范键或 None(无身份列)。
    任一列多值/跨列冲突/与 expected 不一致/垃圾后缀抛 ValueError。"""
    keys = []
    for col in IDENTITY_COLUMNS:
        if col in data.columns:
            # iter170: 身份列含空行=未知标的行混入,整批拒绝
            _raw = list(data[col])
            if any(v is None or str(v).strip() in ('', 'nan', 'None', 'NaN', '<NA>') for v in _raw):
                raise ValueError(f'身份列{col}含空身份行,拒绝串号')
            if any(not is_valid_identity_value(v) for v in _raw):
                raise ValueError(f'身份列{col}含无效身份(bool/数值/占位词拒绝): {_raw[:5]!r}')
            vals = [v for v in data[col].dropna().unique()
                    if str(v).strip() not in ('', 'nan', 'None', 'NaN', '<NA>')]
            if len(vals) != 1:
                raise ValueError(f'身份列{col}须恰一值(多标的/全空拒绝): {vals[:5]!r}')
            k = canonical_key(vals[0])
            if k is None:
                raise ValueError(f'身份列{col}无效/前后缀冲突: {vals[0]!r}')
            # A股6位数字带后缀时后缀须为已知市场,垃圾后缀拒绝
            market, code = parse_symbol(vals[0])
            if market and len(code) == 6 and code.isdigit() and market not in ('SH', 'SZ', 'BJ'):
                raise ValueError(f'身份列{col}市场后缀非法: {vals[0]!r}')
            keys.append(vals[0])
    if keys and identity_conflict(keys):
        raise ValueError(f'身份列互斥,拒绝串号: {keys!r}')
    if expected:
        if identity_conflict([expected] + keys):
            raise ValueError(f'expected与数据身份不一致: {expected!r} vs {keys!r}')
        return canonical_key(expected)
    return canonical_key(keys[0]) if keys else None
