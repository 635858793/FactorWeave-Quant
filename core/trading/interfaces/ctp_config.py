#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CTP交易接口配置

管理CTP交易接口的配置信息
"""

from typing import Optional, Dict
from dataclasses import dataclass, field


@dataclass
class CTPConfig:
    """CTP配置"""
    
    # 交易前置地址
    trade_front: str = ""
    
    # 行情前置地址
    quote_front: str = ""
    
    # 期货公司代码
    broker_id: str = ""
    
    # 投资者代码
    investor_id: str = ""
    
    # 密码
    password: str = field(default="", repr=False)
    
    # 应用ID（用于认证）
    app_id: str = ""
    
    # 认证码
    auth_code: str = field(default="", repr=False)
    
    # 产品信息
    product_info: str = ""
    
    # 是否使用模拟模式
    use_simulation: bool = True

    def __post_init__(self):
        # 迭代123 P0: 歧义值(None/'yes'/2)不得落到实盘侧,模拟为安全侧
        from core.bool_parsing import strict_bool as _sb
        self.use_simulation = _sb(self.use_simulation, default=True)


# 默认配置（模拟模式）
DEFAULT_CTP_CONFIG = CTPConfig(
    trade_front="",
    quote_front="",
    broker_id="",
    investor_id="",
    password="",
    app_id="",
    auth_code="",
    product_info="",
    use_simulation=True
)


# 配置管理器
class CTPConfigManager:
    """CTP配置管理器"""
    
    _MAX_CONFIGS = 512

    def __init__(self):
        self._configs: Dict[str, CTPConfig] = {}
        # 默认配置深拷贝:改实例默认不得污染模块级 DEFAULT_CTP_CONFIG
        self._default_config = __import__('copy').deepcopy(DEFAULT_CTP_CONFIG)

    @staticmethod
    def _validated_copy(config) -> CTPConfig:
        if not isinstance(config, CTPConfig):
            raise ValueError(
                f'CTP配置须CTPConfig实例,拒绝冒充: {type(config).__name__}')
        _copy = __import__('copy').deepcopy(config)
        _copy.__post_init__()  # 构造后篡改的 use_simulation 复验归一
        return _copy

    def register_config(self, name: str, config: CTPConfig,
                        replace: bool = False) -> bool:
        """注册配置(iter219):name 非空 strip、config 须 CTPConfig、
        同名默认拒绝静默覆盖(防模拟/实盘翻转),显式 replace=True
        才覆盖;容量封顶 512。非法输入 raise ValueError。"""
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f'CTP配置名须非空字符串: {name!r}')
        name = name.strip()
        from core.bool_parsing import strict_bool as _sb, \
            is_valid_bool_value as _ivb
        if not _ivb(replace):
            raise ValueError(f'replace须合法bool: {replace!r}')
        replace = _sb(replace)
        _copy = self._validated_copy(config)
        if name in self._configs and not replace:
            raise ValueError(
                f'CTP配置同名拒绝静默覆盖: {name}'
                '(显式replace=True才覆盖)')
        if name not in self._configs \
                and len(self._configs) >= self._MAX_CONFIGS:
            raise ValueError('CTP配置注册表超512上限拒绝注册')
        self._configs[name] = _copy
        return True
    
    def get_config(self, name: str = "default") -> CTPConfig:
        """
        获取配置
        
        Args:
            name: 配置名称
            
        Returns:
            CTPConfig: 配置对象
        """
        if not isinstance(name, str) or not name.strip():
            return None
        name = name.strip()  # 与 register 同口径
        if name in self._configs:
            return __import__('copy').deepcopy(self._configs[name])
        if name == "default":
            return __import__('copy').deepcopy(self._default_config)
        return None  # 未知账户配置不得以默认配置冒充
    
    def set_default_config(self, config: CTPConfig) -> bool:
        """设置默认配置:须 CTPConfig 实例,深拷贝断活引用。"""
        self._default_config = self._validated_copy(config)
        return True
    
    def load_from_dict(self, config_dict: Dict[str, any]) -> CTPConfig:
        """
        从字典加载配置
        
        Args:
            config_dict: 配置字典
            
        Returns:
            CTPConfig: 配置对象
        """
        if not isinstance(config_dict, dict):
            raise ValueError('config_dict须dict')
        _known={'trade_front','quote_front','broker_id','investor_id','password','app_id','auth_code','product_info','use_simulation'}
        _unknown=set(config_dict)-_known
        if _unknown:
            raise ValueError(f'CTP配置未知键拒绝假应用(拼写?): {sorted(_unknown)}')
        for _k in _known-{'use_simulation'}:
            if _k in config_dict and not isinstance(config_dict[_k], str):
                raise ValueError(f'CTP配置{_k}须字符串')
        return CTPConfig(
            trade_front=config_dict.get('trade_front', ''),
            quote_front=config_dict.get('quote_front', ''),
            broker_id=config_dict.get('broker_id', ''),
            investor_id=config_dict.get('investor_id', ''),
            password=config_dict.get('password', ''),
            app_id=config_dict.get('app_id', ''),
            auth_code=config_dict.get('auth_code', ''),
            product_info=config_dict.get('product_info', ''),
            use_simulation=__import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(config_dict.get('use_simulation', True), default=True)
        )


# 全局配置管理器实例
ctp_config_manager = CTPConfigManager()


def get_ctp_config(name: str = "default") -> CTPConfig:
    """
    获取CTP配置
    
    Args:
        name: 配置名称
        
    Returns:
        CTPConfig: 配置对象
    """
    return ctp_config_manager.get_config(name)


def register_ctp_config(name: str, config: CTPConfig,
                        replace: bool = False):
    """
    注册CTP配置
    
    Args:
        name: 配置名称
        config: 配置对象
    """
    return ctp_config_manager.register_config(name, config, replace=replace)
