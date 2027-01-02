"""
数据脱敏服务

提供数据脱敏功能，支持多种数据类型脱敏和自定义脱敏规则。
"""

from typing import Dict, List, Optional, Any, Callable
from datetime import datetime
from loguru import logger
import re

from .base_service import ConfigurableService

# 凭据字段别名组:任一别名被要求脱敏,同组全部字段(大小写不敏感)一并脱敏
_ALIAS_GROUPS = [
    {'password', 'passwd', 'pwd', 'smtp_pass', 'smtp_password', 'passphrase'},
    {'token', 'access_token', 'refresh_token', 'api_token', 'auth_token', 'bearer'},
    {'secret', 'api_secret', 'client_secret', 'signing_key', 'private_key'},
    {'api_key', 'apikey', 'x-api-key', 'access_key', 'secret_key'},
    {'authorization', 'auth', 'cookie', 'session', 'credential', 'credentials'},
]
_CREDENTIAL_WORDS = tuple(sorted(set().union(*_ALIAS_GROUPS)))
# 凭据词根:字段名分词后任一 token 命中即脱敏(db_password/userToken/x-api-key)
_CRED_TOKENS = {'password','passwd','pwd','passphrase','token','secret','apikey',
                'authorization','auth','bearer','cookie','session','credential',
                'credentials','private','signing'}
_CRED_PAIRS = {('api','key'),('access','key'),('secret','key'),('private','key'),
               ('signing','key'),('access','token'),('refresh','token')}
def _field_tokens(key):
    s = re.sub(r'(?<=[a-z0-9])(?=[A-Z])', '_', str(key).strip())
    return [x for x in re.split(r'[^A-Za-z0-9]+', s.lower()) if x]
_META_SUFFIXES = {'count', 'length', 'len', 'size', 'num', 'number', 'total'}
def _is_credential_field(key):
    toks = _field_tokens(key)
    if len(toks) > 1 and toks[-1] in _META_SUFFIXES:
        return False  # token_count/password_length 是元数据计数,非凭据本身
    if any(x in _CRED_TOKENS for x in toks):
        return True
    if any((a, b) in _CRED_PAIRS for a, b in zip(toks, toks[1:])):
        return True
    joined = ''.join(toks)
    return joined in {'apikey', 'accesstoken', 'refreshtoken', 'clientsecret'}
_CRED_KEY_ALT = (r'password|passwd|pwd|passphrase|access[_-]?token|refresh[_-]?token|'
                 r'api[_-]?key|apikey|client[_-]?secret|api[_-]?secret|secret|token|'
                 r'authorization|auth|bearer|cookie|session|credential[s]?|'
                 r'signing[_-]?key|private[_-]?key|access[_-]?key|secret[_-]?key|signature|sign')
_URL_CRED_RE = re.compile(
    r'([?&#;](?:' + _CRED_KEY_ALT + r')=)[^&#;\s\"\']+', re.IGNORECASE)
# JSON / 键值对: "password":"x" / 'token': 'x' / password=x(分号参数已含)
_JSON_CRED_RE = re.compile(
    r'((?:["\']?(?:[A-Za-z0-9_-]*?(?:' + _CRED_KEY_ALT + r'))["\']?)\s*[:=]\s*)'
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;}\]]+)", re.IGNORECASE)
_BEARER_RE = re.compile(r'(Bearer\s+)[A-Za-z0-9._~+/=-]+', re.IGNORECASE)
_BASIC_RE = re.compile(r'(Basic\s+)[A-Za-z0-9+/=]+', re.IGNORECASE)
_USERINFO_RE = re.compile(r"(://[^:/@\s\"']+:)[^/@\s\"']+(@)")


def _redact_string(s):
    if not isinstance(s, str):
        return s
    # Basic/Bearer 须先于键值对:否则 Authorization: Basic <tok> 会把 Basic
    # 当值遮掉、真 token 原样留下(迭代200主轮复验抓出)
    s = _BEARER_RE.sub(r'\g<1>***', s)
    s = _BASIC_RE.sub(r'\g<1>***', s)
    s = _JSON_CRED_RE.sub(lambda m: m.group(1) + '***', s)
    s = _URL_CRED_RE.sub(r'\g<1>***', s)
    return _USERINFO_RE.sub(r'\g<1>***\g<2>', s)



# 非凭据PII别名组(iter224B):任一别名被要求脱敏,同组字段一并脱敏;
# token化匹配覆盖 user_phone/mobile/user_email/id_card_number 等复合名
_PII_ALIAS_GROUPS = {
    'phone': {'phone', 'mobile', 'telephone', 'tel', 'cellphone',
              'mobile_phone', 'phone_number', 'contact_phone', 'user_phone'},
    'email': {'email', 'mail', 'e_mail', 'user_email', 'email_address',
              'mail_address', 'contact_email'},
    'id_card': {'id_card', 'idcard', 'identity_card', 'id_card_number',
                'id_number', 'identity_number', 'national_id', 'citizen_id'},
    'bank_account': {'bank_account', 'bank_card', 'bank_card_no',
                     'bank_account_number', 'account_number', 'bank_no'},
    'credit_card': {'credit_card', 'credit_card_number', 'card_number',
                    'bank_card', 'bank_card_no'},
    'name': {'name', 'full_name', 'real_name', 'customer_name', 'user_name'},
    'address': {'address', 'home_address', 'user_address', 'addr',
                'mailing_address', 'contact_address'},
}
_PII_META_SUFFIXES = {'count', 'total', 'length', 'len', 'size',
                      'verified', 'verification', 'status'}
def _pii_category(key):
    """字段名->PII类别或None(token/别名组匹配,元数据后缀不误杀)。"""
    if not isinstance(key, str):
        return None
    norm = key.strip().lower()
    toks = _field_tokens(key)
    if len(toks) > 1 and toks[-1] in _PII_META_SUFFIXES:
        return None  # phone_count/email_verified 是元数据,非PII本身
    # 精确别名优先(bank_card_no 同属 bank/credit,归 bank_account)
    for _cat in ('phone', 'email', 'id_card', 'bank_account',
                 'credit_card', 'name', 'address'):
        if norm in _PII_ALIAS_GROUPS[_cat]:
            return _cat
    pairs = set(zip(toks, toks[1:]))
    joined = ''.join(toks)
    if any(t in ('phone', 'mobile', 'telephone', 'cellphone', 'tel')
           for t in toks) or joined.endswith('phone'):
        return 'phone'
    if 'email' in toks or joined.endswith('email') or pairs & {('e', 'mail'), ('mail', 'address')} \
            or (toks and toks[-1] == 'mail'):
        return 'email'
    if pairs & {('id', 'card'), ('identity', 'card'), ('id', 'number'),
                ('identity', 'number'), ('national', 'id'), ('citizen', 'id')} \
            or 'idcard' in toks or joined.endswith('idcard'):
        return 'id_card'
    if pairs & {('bank', 'account'), ('bank', 'card'), ('account', 'number')} \
            or 'bankaccount' in joined:
        return 'bank_account'
    if pairs & {('credit', 'card'), ('card', 'number')} or 'creditcard' in joined:
        return 'credit_card'
    if toks and toks[-1] == 'address' or norm == 'addr':
        return 'address'
    if toks and toks[-1] == 'name':
        return 'name'
    return None

def _field_predicate(fields):
    _req = {str(f).strip().lower() for f in
            ({fields} if isinstance(fields, str) else (fields or []))}
    _expanded = set(_req)
    for _g in _ALIAS_GROUPS:
        if _req & _g:
            _expanded |= _g
    _want_cred = bool(_expanded & set(_CREDENTIAL_WORDS)) or any(
        _is_credential_field(f) for f in _req)
    _want_pii = {_pii_category(f) for f in _req} - {None}
    for _cat in _want_pii:
        _expanded |= _PII_ALIAS_GROUPS[_cat]
    def _match(key):
        if not isinstance(key, str):
            return False
        if key.strip().lower() in _expanded:
            return True
        # 要求脱敏任一凭据字段时,复合凭据字段名(db_password)一并命中;
        # 未要求凭据脱敏时不擅自扩大范围(普通字段 token_count 等不误杀:
        # 仅当调用方点了凭据字段才启用 token 化匹配)
        if _want_pii and _pii_category(key) in _want_pii:
            return True
        return _want_cred and _is_credential_field(key)
    return _match
from ..events import EventBus


class DataMaskingService(ConfigurableService):
    """数据脱敏服务"""

    def __init__(self, config: Optional[Dict[str, Any]] = None, event_bus: Optional[EventBus] = None):
        """
        初始化数据脱敏服务

        Args:
            config: 服务配置
            event_bus: 事件总线
        """
        super().__init__(config, event_bus)
        
        self._masking_rules = {
            'phone': self._mask_phone,
            'email': self._mask_email,
            'id_card': self._mask_id_card,
            'bank_account': self._mask_bank_account,
            'name': self._mask_name,
            'address': self._mask_address,
            'credit_card': self._mask_credit_card,
            'password': self._mask_password
        }
        
        self._custom_rules: Dict[str, Callable] = {}

    def _do_initialize(self) -> None:
        """初始化服务"""
        custom_rules = self.get_config_value('custom_rules', {})
        for rule_name, rule_func in custom_rules.items():
            if callable(rule_func):
                self._custom_rules[rule_name] = rule_func
        
        logger.info(f"数据脱敏服务初始化完成，默认规则: {len(self._masking_rules)}，自定义规则: {len(self._custom_rules)}")

    def mask_data(self, data: Dict[str, Any], fields: List[str]) -> Dict[str, Any]:
        """
        脱敏数据

        Args:
            data: 原始数据
            fields: 需要脱敏的字段列表

        Returns:
            脱敏后的数据
        """
        try:
            self._ensure_initialized()
            self.increment_operation_count()

            import copy as _copy; masked_data = _copy.deepcopy(data)
            
            _match = _field_predicate(fields)
            def _mask_node(node, depth=0):
                if depth > 32:
                    return '***'
                if isinstance(node, dict):
                    return {k: (self._mask_sensitive_value(k, v) if _match(k) and v is not None
                                else _mask_node(v, depth+1)) for k, v in node.items()}
                if isinstance(node, list):
                    return [_mask_node(v, depth+1) for v in node]
                if isinstance(node, tuple):
                    if len(node) == 2 and _match(node[0]) and node[1] is not None:
                        return (node[0], self._mask_sensitive_value(node[0], node[1]))
                    return tuple(_mask_node(v, depth+1) for v in node)
                if isinstance(node, (set, frozenset)):
                    return type(node)(_mask_node(v, depth+1) for v in node)
                if isinstance(node, str):
                    return _redact_string(node)
                if isinstance(node, (bytes, bytearray)):
                    return b'***'  # bytes 可能含凭据原文,全遮不回显
                if node is None or isinstance(node, (bool, int, float)):
                    return node
                # 对象属性:__dict__/__slots__递归按字段名脱敏,不原样泄漏
                _attrs = getattr(node, '__dict__', None)
                if isinstance(_attrs, dict) and _attrs:
                    return {k: (self._mask_sensitive_value(k, v) if _match(k) and v is not None
                                else _mask_node(v, depth+1)) for k, v in _attrs.items()}
                _slots = getattr(type(node), '__slots__', None)
                if _slots:
                    return {k: (self._mask_sensitive_value(k, getattr(node, k, None))
                                if _match(k) else _mask_node(getattr(node, k, None), depth+1))
                            for k in _slots}
                return node
            masked_data = _mask_node(masked_data)
            
            self._event_bus.publish(
                'data.masked',
                fields=fields,
                timestamp=datetime.now().isoformat()
            )
            
            logger.debug(f"数据脱敏完成: {fields}")
            return masked_data

        except Exception as e:
            logger.error(f"数据脱敏失败(fail-closed全遮): {e}")
            self._metrics['error_count'] += 1
            self._metrics['last_error'] = str(e)
            import copy as _copy; masked_data = _copy.deepcopy(data)
            _dmatch = _field_predicate(fields)
            def _deep_mask(node, depth=0):
                if depth > 32:
                    return '***'
                if isinstance(node, dict):
                    return {k: ('***' if _dmatch(k) and v is not None else _deep_mask(v, depth+1)) for k, v in node.items()}
                if isinstance(node, list):
                    return [_deep_mask(v, depth+1) for v in node]
                if isinstance(node, tuple):
                    if len(node) == 2 and _dmatch(node[0]) and node[1] is not None:
                        return (node[0], '***')
                    return tuple(_deep_mask(v, depth+1) for v in node)
                if isinstance(node, (set, frozenset)):
                    return type(node)(_deep_mask(v, depth+1) for v in node)
                if isinstance(node, str):
                    return _redact_string(node)
                if isinstance(node, (bytes, bytearray)):
                    return b'***'
                _attrs = getattr(node, '__dict__', None)
                if isinstance(_attrs, dict) and _attrs:
                    return {k: ('***' if _dmatch(k) and v is not None else _deep_mask(v, depth+1))
                            for k, v in _attrs.items()}
                return node
            masked_data = _deep_mask(masked_data)
            masked_data['_masking_degraded'] = True
            return masked_data

    def mask_value(self, value: Any, rule_name: str) -> Any:
        """
        脱敏单个值

        Args:
            value: 原始值
            rule_name: 脱敏规则名称

        Returns:
            脱敏后的值
        """
        try:
            self._ensure_initialized()
            self.increment_operation_count()

            _rn = str(rule_name).strip().lower()
            for _k, _fn in self._custom_rules.items():
                if str(_k).strip().lower() == _rn:
                    return _fn(value)
            if _rn in _CREDENTIAL_WORDS:
                return '***' if value is not None else value
            if _rn in self._masking_rules:
                return self._masking_rules[_rn](value)
            _cat = _pii_category(_rn)
            if _cat in self._masking_rules:
                return self._masking_rules[_cat](
                    value if isinstance(value, str) else str(value))
            
            logger.warning(f"未找到脱敏规则(fail-closed全遮): {rule_name}")
            return '***' if value is not None else value

        except Exception as e:
            logger.error(f"脱敏值失败(fail-closed全遮): {e}")
            self._metrics['error_count'] += 1
            self._metrics['last_error'] = str(e)
            return '***' if value is not None else value

    def _mask_sensitive_value(self, field_name: str, value: Any) -> Any:
        # 敏感字段容器整体脱敏:内层键不在字段集时标量秘密不得明文保留
        if isinstance(value, dict):
            return {k: self._mask_sensitive_value(field_name, v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._mask_sensitive_value(field_name, v) for v in value]
        if isinstance(value, tuple):
            return tuple(self._mask_sensitive_value(field_name, v) for v in value)
        if isinstance(value, (set, frozenset)):
            return type(value)(self._mask_sensitive_value(field_name, v) for v in value)
        if isinstance(value, (bytes, bytearray)):
            return b'***'
        if value is not None and not isinstance(value, (str, bool, int, float)):
            return '***'  # 敏感字段对象值整体遮蔽,不泄漏属性
        return self._apply_masking_rule(field_name, value) if value is not None else value

    def _apply_masking_rule(self, field_name: str, value: Any) -> Any:
        """
        应用脱敏规则

        Args:
            field_name: 字段名称
            value: 原始值

        Returns:
            脱敏后的值
        """
        field_lower = str(field_name).strip().lower()
        if any(w in field_lower for w in _CREDENTIAL_WORDS):
            return '***' if value is not None else value

        for rule_name, rule_func in self._custom_rules.items():
            if rule_name in field_lower:
                return rule_func(value)
        
        _cat = _pii_category(field_name)
        if _cat in self._masking_rules:
            return self._masking_rules[_cat](
                value if isinstance(value, str) else str(value))
        for rule_name, rule_func in self._masking_rules.items():
            if rule_name in field_lower:
                return rule_func(value if isinstance(value, str) else str(value))

        logger.warning(f"字段无匹配脱敏规则(fail-closed全遮): {field_name}")
        return '***' if value is not None else value

    def _mask_phone(self, phone: str) -> str:
        """脱敏手机号"""
        if not phone:
            return phone
        if len(phone) <= 7:
            return '***'
        return phone[:3] + '****' + phone[-4:]

    def _mask_email(self, email: str) -> str:
        """脱敏邮箱"""
        if not email:
            return email
        if '@' not in email:
            return '***'
        local, domain = email.split('@', 1)
        local = (local[:1] + '***') if local else '***'
        return f"{local}@{domain}"

    def _mask_id_card(self, id_card: str) -> str:
        """脱敏身份证号"""
        if not id_card:
            return id_card
        if len(id_card) <= 10:
            return '***'
        return id_card[:6] + '********' + id_card[-4:]

    def _mask_bank_account(self, account: str) -> str:
        """脱敏银行账号"""
        if not account:
            return account
        if len(account) <= 8:
            return '***'
        return account[:4] + '****' + account[-4:]

    def _mask_name(self, name: str) -> str:
        """脱敏姓名"""
        if not name:
            return name
        if len(name) < 2:
            return '*'
        if len(name) == 2:
            return name[0] + '*'
        return name[0] + '*' * (len(name) - 2) + name[-1]

    def _mask_address(self, address: str) -> str:
        """脱敏地址"""
        if not address:
            return address
        if len(address) <= 10:
            return '***'
        return address[:6] + '***' + address[-4:]

    def _mask_credit_card(self, card: str) -> str:
        """脱敏信用卡号"""
        if not card:
            return card
        if len(card) <= 8:
            return '***'
        return card[:4] + '********' + card[-4:]

    def _mask_password(self, password: str) -> str:
        """脱敏密码"""
        if not password:
            return password
        return '***'  # 固定长度,不泄漏密码长度

    def add_custom_rule(self, rule_name: str, rule_func: Callable) -> None:
        """
        添加自定义脱敏规则

        Args:
            rule_name: 规则名称
            rule_func: 规则函数
        """
        self._custom_rules[rule_name] = rule_func
        logger.info(f"添加自定义脱敏规则: {rule_name}")

    def remove_custom_rule(self, rule_name: str) -> bool:
        """
        移除自定义脱敏规则

        Args:
            rule_name: 规则名称

        Returns:
            是否移除成功
        """
        if rule_name in self._custom_rules:
            del self._custom_rules[rule_name]
            logger.info(f"移除自定义脱敏规则: {rule_name}")
            return True
        return False

    def get_available_rules(self) -> Dict[str, List[str]]:
        """
        获取可用的脱敏规则

        Returns:
            规则列表
        """
        return {
            'default': list(self._masking_rules.keys()),
            'custom': list(self._custom_rules.keys())
        }

    def _do_health_check(self) -> Optional[Dict[str, Any]]:
        """自定义健康检查"""
        return {
            'default_rules': len(self._masking_rules),
            'custom_rules': len(self._custom_rules),
            'cache_size': len(self._custom_rules)
        }
