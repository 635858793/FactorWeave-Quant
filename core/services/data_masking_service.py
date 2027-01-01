"""
数据脱敏服务

提供数据脱敏功能，支持多种数据类型脱敏和自定义脱敏规则。
"""

from typing import Dict, List, Optional, Any, Callable
from datetime import datetime
from loguru import logger
import re

from .base_service import ConfigurableService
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
            
            _fields = {fields} if isinstance(fields, str) else set(fields or [])
            def _mask_node(node, depth=0):
                if depth > 32:
                    return '***'  # 超深 fail-closed,不原样泄漏
                if isinstance(node, dict):
                    return {k: (self._mask_sensitive_value(k, v) if k in _fields and v is not None
                                else _mask_node(v, depth+1)) for k, v in node.items()}
                if isinstance(node, list):
                    return [_mask_node(v, depth+1) for v in node]
                if isinstance(node, tuple):
                    if len(node) == 2 and node[0] in _fields and node[1] is not None:
                        return (node[0], self._mask_sensitive_value(node[0], node[1]))
                    return tuple(_mask_node(v, depth+1) for v in node)
                if isinstance(node, (set, frozenset)):
                    return type(node)(_mask_node(v, depth+1) for v in node)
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
            _dfields = {fields} if isinstance(fields, str) else set(fields or [])
            def _deep_mask(node, depth=0):
                if depth > 32:
                    return '***'
                if isinstance(node, dict):
                    return {k: ('***' if k in _dfields and v is not None else _deep_mask(v, depth+1)) for k, v in node.items()}
                if isinstance(node, list):
                    return [_deep_mask(v, depth+1) for v in node]
                if isinstance(node, tuple):
                    if len(node) == 2 and node[0] in _dfields and node[1] is not None:
                        return (node[0], '***')
                    return tuple(_deep_mask(v, depth+1) for v in node)
                if isinstance(node, (set, frozenset)):
                    return type(node)(_deep_mask(v, depth+1) for v in node)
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

            if rule_name in self._custom_rules:
                return self._custom_rules[rule_name](value)
            
            if rule_name in self._masking_rules:
                return self._masking_rules[rule_name](value)
            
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
        field_lower = field_name.lower()
        
        for rule_name, rule_func in self._custom_rules.items():
            if rule_name in field_lower:
                return rule_func(value)
        
        for rule_name, rule_func in self._masking_rules.items():
            if rule_name in field_lower:
                return rule_func(value)

        logger.warning(f"字段无匹配脱敏规则(fail-closed全遮): {field_name}")
        return '***' if value is not None else value

    def _mask_phone(self, phone: str) -> str:
        """脱敏手机号"""
        if not phone:
            return phone
        if len(phone) < 7:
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
        if len(id_card) < 10:
            return '***'
        return id_card[:6] + '********' + id_card[-4:]

    def _mask_bank_account(self, account: str) -> str:
        """脱敏银行账号"""
        if not account:
            return account
        if len(account) < 8:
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
        if len(address) < 10:
            return '***'
        return address[:6] + '***' + address[-4:]

    def _mask_credit_card(self, card: str) -> str:
        """脱敏信用卡号"""
        if not card:
            return card
        if len(card) < 12:
            return '***'
        return card[:4] + '********' + card[-4:]

    def _mask_password(self, password: str) -> str:
        """脱敏密码"""
        if not password:
            return password
        return '*' * len(password)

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
