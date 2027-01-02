#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SimNow配置模块

提供SimNow模拟交易环境的配置和管理功能
"""

from enum import Enum
from dataclasses import dataclass, field
from typing import Optional
from datetime import datetime
from loguru import logger


class SimNowEnvironment(Enum):
    """SimNow环境类型"""
    GROUP_1 = "group_1"
    GROUP_2 = "group_2"
    GROUP_3 = "group_3"
    ENV_7X24 = "env_7x24"


def _validate_front(value, field_name):
    """front 须 tcp://host:port(iter216):host 非空无空白/斜杠,
    port 1..65535;任意字符串不得当 CTP 前置。返回 strip 值。"""
    import re as _re_front
    if not isinstance(value, str):
        raise ValueError(f'{field_name}须tcp://host:port字符串: {value!r}')
    _v = value.strip()
    _m = _re_front.fullmatch(r'tcp://([^\s/:]+):(\d{1,5})', _v)
    if not _m or not (1 <= int(_m.group(2)) <= 65535):
        raise ValueError(f'{field_name}须tcp://host:port且端口1..65535: {value!r}')
    return _v


@dataclass
class SimNowConfig:
    """SimNow配置"""
    environment: SimNowEnvironment = SimNowEnvironment.GROUP_1
    broker_id: str = "9999"
    app_id: str = "simnow_client_test"
    auth_code: str = field(default="0000000000000000", repr=False)
    investor_id: str = ""
    password: str = field(default="", repr=False)
    product_info: str = "simnow_client_test"
    
    trade_front: str = ""
    quote_front: str = ""
    
    def __post_init__(self):
        """根据环境自动填充前置地址;身份 strip 同源(iter216):
        investor_id 规范值与 account_id/ctp_investor_id 一致;
        带 investor 时空密码拒绝(裸模板无 investor 仍可构造);
        自定义 front 须 tcp://host:port。"""
        if isinstance(self.environment, str):
            self.environment = SimNowEnvironment(
                self.environment.strip().lower())
        if not isinstance(self.environment, SimNowEnvironment):
            raise ValueError(f'environment须SimNowEnvironment或合法枚举字符串,拒绝{type(self.environment).__name__}')
        for _f in ('broker_id', 'app_id', 'product_info'):
            _v = getattr(self, _f)
            if not isinstance(_v, str) or not _v.strip():
                raise ValueError(f'{_f}须非空字符串')
            setattr(self, _f, _v.strip())
        if not isinstance(self.investor_id, str):
            raise ValueError('investor_id须字符串')
        self.investor_id = self.investor_id.strip()
        if not isinstance(self.password, str):
            raise ValueError('password须字符串')
        if self.investor_id and not self.password.strip():
            raise ValueError('investor_id非空时password不得为空')
        if not isinstance(self.auth_code, str):
            raise ValueError('auth_code须字符串')
        _tf, _qf = self.trade_front, self.quote_front
        self._update_front_addresses()
        if _tf:
            self.trade_front = _validate_front(_tf, 'trade_front')
        if _qf:
            self.quote_front = _validate_front(_qf, 'quote_front')
        self.fronts_custom_kept = bool(_tf or _qf)

    def _update_front_addresses(self):
        """更新前置地址"""
        if self.environment == SimNowEnvironment.GROUP_1:
            self.trade_front = "tcp://180.168.146.187:10130"
            self.quote_front = "tcp://180.168.146.187:10131"
        elif self.environment == SimNowEnvironment.GROUP_2:
            self.trade_front = "tcp://180.168.146.187:10132"
            self.quote_front = "tcp://180.168.146.187:10133"
        elif self.environment == SimNowEnvironment.GROUP_3:
            self.trade_front = "tcp://180.168.146.187:10134"
            self.quote_front = "tcp://180.168.146.187:10135"
        elif self.environment == SimNowEnvironment.ENV_7X24:
            self.trade_front = "tcp://180.168.146.187:10201"
            self.quote_front = "tcp://180.168.146.187:10211"
    
    def set_environment(self, environment: SimNowEnvironment,
                        overwrite_custom_fronts: bool = False):
        """设置环境;自定义 front 默认保留并披露
        (fronts_custom_kept=True),显式 overwrite_custom_fronts=True
        才覆盖为新环境默认前置(iter216 不静默覆盖)。"""
        if isinstance(environment, str):
            environment = SimNowEnvironment(environment.strip().lower())
        if not isinstance(environment, SimNowEnvironment):
            raise ValueError('environment无效,拒绝留旧前置不一致')
        from core.bool_parsing import strict_bool as _sb_env, \
            is_valid_bool_value as _ivb_env
        if not _ivb_env(overwrite_custom_fronts):
            raise ValueError(
                f'overwrite_custom_fronts须合法bool: {overwrite_custom_fronts!r}')
        overwrite_custom_fronts = _sb_env(overwrite_custom_fronts)
        _old_tf, _old_qf = self.trade_front, self.quote_front
        # 当前 front 是否自定义:与旧环境默认值比
        _probe = SimNowConfig.__new__(SimNowConfig)
        _probe.environment = self.environment
        _probe._update_front_addresses()
        _custom_tf = _old_tf != _probe.trade_front
        _custom_qf = _old_qf != _probe.quote_front
        self.environment = environment
        self._update_front_addresses()
        if not overwrite_custom_fronts:
            # 逐个保留自定义 front,非自定义随新环境更新
            if _custom_tf:
                self.trade_front = _old_tf
            if _custom_qf:
                self.quote_front = _old_qf
            self.fronts_custom_kept = bool(_custom_tf or _custom_qf)
        else:
            self.fronts_custom_kept = False

    def to_dict(self) -> dict:
        """转换为字典"""
        return {
            'environment': self.environment.value,
            'broker_id': self.broker_id,
            'app_id': self.app_id,
            'auth_code': '***' if self.auth_code else '',  # 导出脱敏同password
            'investor_id': self.investor_id,
            'password': '***' if self.password else '',  # 导出脱敏 (迭代112)
            'product_info': self.product_info,
            'trade_front': self.trade_front,
            'quote_front': self.quote_front
        }


class SimNowAccountCreator:
    """SimNow账户创建工具"""
    
    @staticmethod
    def create_simnow_account(
        investor_id: str,
        password: str,
        environment: SimNowEnvironment = SimNowEnvironment.GROUP_1,
        account_name: str = "SimNow期货账户"
    ):
        """
        创建SimNow账户
        
        Args:
            investor_id: SimNow账号
            password: SimNow密码
            environment: SimNow环境类型
            account_name: 账户名称
            
        Returns:
            Account: 账户对象
        """
        from core.trading.account_models import Account, AccountStatus, TradingInterfaceType
        if not isinstance(investor_id,str) or not investor_id.strip():
            raise ValueError('investor_id不能为空')
        investor_id = investor_id.strip()
        if not isinstance(password,str) or not password.strip():
            raise ValueError('password不能为空')
        if not isinstance(account_name,str) or not account_name.strip():
            raise ValueError('account_name须非空字符串')
        account_name = account_name.strip()
        if isinstance(environment, str):
            environment = SimNowEnvironment(environment.strip().lower())
        if not isinstance(environment, SimNowEnvironment):
            raise ValueError('environment无效')

        config = SimNowConfig(
            environment=environment,
            investor_id=investor_id,
            password=password
        )
        
        account = Account(
            account_id=f"simnow_{environment.value}_{investor_id.strip()}",
            account_name=account_name,
            account_type="期货账户",  # 迭代127: 与account_manager枚举对齐
            status=AccountStatus.INACTIVE,  # 未登录未同步不冒充激活 (迭代112)
            balance=0.0,  # 未同步不编造资金
            available_balance=0.0,
            frozen_balance=0.0,
            market_value=0.0,
            total_assets=0.0,
            profit_loss=0.0,
            profit_loss_ratio=0.0,
            create_time=datetime.now(),
            update_time=datetime.now(),
            trading_interface_type=TradingInterfaceType.CTP,
            ctp_broker_id=config.broker_id,
            ctp_investor_id=config.investor_id,
            ctp_password=config.password,
            ctp_trade_front=config.trade_front,
            ctp_quote_front=config.quote_front,
            ctp_app_id=config.app_id,
            ctp_auth_code=config.auth_code,
            ctp_product_info=config.product_info
        )
        
        logger.info(f"创建SimNow账户: {account.account_id}, 环境: {environment.value}")
        
        return account
    
    @staticmethod
    def create_simnow_accounts_for_all_environments(
        investor_id: str,
        password: str
    ) -> list:
        """
        为所有环境创建SimNow账户
        
        Args:
            investor_id: SimNow账号
            password: SimNow密码
            
        Returns:
            list: 账户对象列表
        """
        accounts = []
        
        for env in SimNowEnvironment:
            account_name = f"SimNow-{env.value}"
            account = SimNowAccountCreator.create_simnow_account(
                investor_id=investor_id,
                password=password,
                environment=env,
                account_name=account_name
            )
            accounts.append(account)
        
        logger.info(f"创建所有环境的SimNow账户: {len(accounts)} 个")
        
        return accounts


class SimNowEnvironmentInfo:
    """SimNow环境信息"""
    
    ENVIRONMENT_INFO = {
        SimNowEnvironment.GROUP_1: {
            "name": "第一组（推荐）",
            "description": "正式测试环境，与实盘交易时间一致",
            "trade_front": "tcp://180.168.146.187:10130",
            "quote_front": "tcp://180.168.146.187:10131",
            "trading_hours": "与实盘一致",
            "initial_funds": 20000000.0,
            "features": ["支持所有期货品种", "支持期权交易", "实时行情"]
        },
        SimNowEnvironment.GROUP_2: {
            "name": "第二组",
            "description": "备用测试环境",
            "trade_front": "tcp://180.168.146.187:10132",
            "quote_front": "tcp://180.168.146.187:10133",
            "trading_hours": "与实盘一致",
            "initial_funds": 20000000.0,
            "features": ["支持所有期货品种", "支持期权交易", "实时行情"]
        },
        SimNowEnvironment.GROUP_3: {
            "name": "第三组",
            "description": "备用测试环境",
            "trade_front": "tcp://180.168.146.187:10134",
            "quote_front": "tcp://180.168.146.187:10135",
            "trading_hours": "与实盘一致",
            "initial_funds": 20000000.0,
            "features": ["支持所有期货品种", "支持期权交易", "实时行情"]
        },
        SimNowEnvironment.ENV_7X24: {
            "name": "7x24环境",
            "description": "全天候测试环境，非交易时段可用",
            "trade_front": "tcp://180.168.146.187:10201",
            "quote_front": "tcp://180.168.146.187:10211",
            "trading_hours": "交易日16:00-次日09:00，非交易日16:00-次日12:00",
            "initial_funds": 20000000.0,
            "features": ["支持所有期货品种", "支持期权交易", "7x24可用"],
            "notes": [
                "新注册用户需要等待第三个交易日才能使用",
                "账户、资金、持仓与第一套环境上一交易日保持一致",
                "仅供CTP API测试，不提供结算服务"
            ]
        }
    }
    
    @classmethod
    def get_environment_info(cls, environment: SimNowEnvironment) -> dict:
        """
        获取环境信息
        
        Args:
            environment: 环境类型
            
        Returns:
            dict: 环境信息
        """
        if isinstance(environment, str):
            environment = SimNowEnvironment(environment.strip().lower())
        if not isinstance(environment, SimNowEnvironment) \
                or environment not in cls.ENVIRONMENT_INFO:
            raise ValueError(f'未知SimNow环境拒绝返裸空dict: {environment!r}')
        import copy as _c; return _c.deepcopy(cls.ENVIRONMENT_INFO[environment])
    
    @classmethod
    def get_all_environments_info(cls) -> dict:
        """
        获取所有环境信息
        
        Returns:
            dict: 所有环境信息
        """
        import copy as _c; return _c.deepcopy(cls.ENVIRONMENT_INFO)


def get_simnow_config(investor_id: str, password: str, environment: SimNowEnvironment = SimNowEnvironment.GROUP_1) -> SimNowConfig:
    """
    获取SimNow配置
    
    Args:
        investor_id: SimNow账号
        password: SimNow密码
        environment: 环境类型
        
    Returns:
        SimNowConfig: SimNow配置对象
    """
    if not isinstance(investor_id, str) or not investor_id.strip():
        raise ValueError('investor_id不能为空')
    if not isinstance(password, str) or not password.strip():
        raise ValueError('password不能为空')
    return SimNowConfig(
        environment=environment,
        investor_id=investor_id.strip(),
        password=password
    )


def create_simnow_account_quick(investor_id: str, password: str, environment: SimNowEnvironment = SimNowEnvironment.GROUP_1):
    """
    快速创建SimNow账户
    
    Args:
        investor_id: SimNow账号
        password: SimNow密码
        environment: 环境类型
        
    Returns:
        Account: 账户对象
    """
    return SimNowAccountCreator.create_simnow_account(
        investor_id=investor_id,
        password=password,
        environment=environment
    )
