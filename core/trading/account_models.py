#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
账户管理相关数据模型

定义账户、持仓、资金等数据结构
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Any
from enum import Enum
from decimal import Decimal

from core.plugin_types import AssetType
import math as _math
import json as _json


def _finite(v, name, minimum=None):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not _math.isfinite(v):
        raise ValueError(f"{name}非有限数值: {v!r}")
    if minimum is not None and v < minimum:
        raise ValueError(f"{name}低于下限{minimum}: {v!r}")
    return float(v)


def _int_nonneg(v, name):
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise ValueError(f"{name}须非负整数: {v!r}")
    return v


def _parse_metadata(v):
    if v is None or v == "":
        return {}
    if isinstance(v, str):
        # 严格解析:重复键后值覆盖可翻转 is_simulated,NaN/Infinity
        # 不得洗进 metadata;失败抛错由调用方按既有口径处置
        from core.strict_json import strict_json_loads
        v = strict_json_loads(v)
    if not isinstance(v, dict):
        raise ValueError("metadata须为dict")
    from core.strict_json import reject_nonfinite_values
    reject_nonfinite_values(v)
    return __import__('copy').deepcopy(v)

_SENSITIVE_SUBSTR = ('password','passwd','pwd','secret','apikey','passphrase','authcode','softwarekey','token','credential','privatekey','authorization')
def _redact_metadata(v):
    if isinstance(v, dict):
        return {k: ('' if any(x in str(k).lower().replace('_','').replace('-','') for x in _SENSITIVE_SUBSTR) else _redact_metadata(val)) for k,val in v.items()}
    if isinstance(v, list): return [_redact_metadata(x) for x in v]
    return v

def _not_future(dt, name):
    if not isinstance(dt, datetime):
        raise ValueError(f"{name}须datetime")
    try:
        age = (datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()) - dt
    except Exception as e:
        raise ValueError(f"{name}时区不兼容") from e
    if age.total_seconds() < -60:
        raise ValueError(f"{name}在未来: {dt}")
    return dt


class InstitutionType(Enum):
    """机构类型"""
    BROKER = "broker"                    # 证券公司
    FUTURES_COMPANY = "futures_company"  # 期货公司
    BANK = "bank"                        # 银行
    INSURANCE = "insurance"              # 保险公司
    FUND_COMPANY = "fund_company"      # 基金公司
    OTHER = "other"                      # 其他机构


class TradingInterfaceType(Enum):
    """交易接口类型"""
    MOCK = "mock"                        # 模拟交易
    CTP = "ctp"                          # CTP接口
    XTP = "xtp"                          # XTP接口
    XTP_PRO = "xtp_pro"                  # XTP Pro接口
    TORA = "tora"                        # TORA接口
    OMS = "oms"                          # OMS接口
    CUSTOM = "custom"                    # 自定义接口
    MINIQMT = "miniqmt"                  # miniQMT接口
    
    # 加密货币交易所
    BINANCE = "binance"                  # 币安
    BINANCE_FUTURES = "binance_futures"  # 币安合约
    OKX = "okx"                          # OKX（欧易）
    OKX_FUTURES = "okx_futures"          # OKX合约
    HUOBI = "huobi"                      # 火币（HTX）
    HUOBI_FUTURES = "huobi_futures"      # 火币合约
    BITGET = "bitget"                    # Bitget
    BYBIT = "bybit"                      # Bybit


def _decode_simulation(v):
    if v is None: return None
    if isinstance(v,bool): return v
    if isinstance(v,int) and v in (0,1): return bool(v)
    if isinstance(v,str) and v.strip().lower() in ('true','1','yes'): return True
    if isinstance(v,str) and v.strip().lower() in ('false','0','no'): return False
    return None

class AccountStatus(Enum):
    """账户状态"""
    ACTIVE = "active"
    INACTIVE = "inactive"
    FROZEN = "frozen"
    CLOSED = "closed"


class PositionSide(Enum):
    """持仓方向"""
    LONG = "long"
    SHORT = "short"


@dataclass
class Account:
    """账户信息"""
    account_id: str
    account_name: str
    account_type: str
    status: AccountStatus
    balance: float
    available_balance: float
    frozen_balance: float
    market_value: float
    total_assets: float
    profit_loss: float
    profit_loss_ratio: float
    create_time: datetime
    update_time: datetime
    user_id: str = "system"
    trading_day: str = ""
    risk_level: str = "normal"
    margin_ratio: float = 0.0
    maintenance_margin: float = 0.0
    metadata: Dict[str, Any] = field(default_factory=dict, repr=False)
    
    # 机构信息
    institution_name: str = ""              # 机构名称
    institution_type: InstitutionType = InstitutionType.BROKER  # 机构类型
    
    # 交易接口类型
    trading_interface_type: TradingInterfaceType = TradingInterfaceType.MOCK  # 交易接口类型
    
    # CTP交易接口配置（已废弃，建议使用 metadata）
    ctp_broker_id: str = ""
    ctp_investor_id: str = ""
    ctp_password: str = field(default="", repr=False)
    ctp_trade_front: str = ""
    ctp_quote_front: str = ""
    ctp_app_id: str = ""
    ctp_auth_code: str = field(default="", repr=False)
    ctp_product_info: str = ""
    ctp_use_simulation: object = None  # None=未知,须按broker/front核实,不得默认模拟冒充
    
    # XTP交易接口配置（已废弃，建议使用 metadata）
    xtp_account_id: str = ""
    xtp_password: str = field(default="", repr=False)
    xtp_server_address: str = ""
    xtp_client_id: int = 0
    xtp_software_key: str = field(default="", repr=False)
    xtp_md_ip: str = ""
    xtp_md_port: int = 0
    xtp_protocol: str = "tcp"
    xtp_buffer_size: int = 0
    xtp_td_ip: str = ""
    xtp_td_port: int = 0
    
    # 币安（Binance）配置
    binance_api_key: str = field(default="", repr=False)
    binance_secret_key: str = field(default="", repr=False)
    binance_rest_url: str = "https://api.binance.com"
    binance_ws_url: str = "wss://stream.binance.com:9443"
    
    # 币安合约配置
    binance_futures_api_key: str = field(default="", repr=False)
    binance_futures_secret_key: str = field(default="", repr=False)
    binance_futures_rest_url: str = "https://fapi.binance.com"
    binance_futures_ws_url: str = "wss://fstream.binance.com"
    
    # OKX配置
    okx_api_key: str = field(default="", repr=False)
    okx_secret_key: str = field(default="", repr=False)
    okx_passphrase: str = field(default="", repr=False)
    okx_rest_url: str = "https://www.okx.com"
    okx_ws_url: str = "wss://ws.okx.com:8443"
    
    # OKX合约配置
    okx_futures_api_key: str = field(default="", repr=False)
    okx_futures_secret_key: str = field(default="", repr=False)
    okx_futures_passphrase: str = field(default="", repr=False)
    okx_futures_rest_url: str = "https://www.okx.com"
    okx_futures_ws_url: str = "wss://ws.okx.com:8443"
    
    # 火币（Huobi/HTX）配置
    huobi_api_key: str = field(default="", repr=False)
    huobi_secret_key: str = field(default="", repr=False)
    huobi_rest_url: str = "https://api.huobi.pro"
    huobi_ws_url: str = "wss://api.huobi.pro/ws"
    
    # 火币合约配置
    huobi_futures_api_key: str = field(default="", repr=False)
    huobi_futures_secret_key: str = field(default="", repr=False)
    huobi_futures_rest_url: str = "https://api.hbdm.com"
    huobi_futures_ws_url: str = "wss://api.hbdm.com/ws"
    
    # Bitget配置
    bitget_api_key: str = field(default="", repr=False)
    bitget_secret_key: str = field(default="", repr=False)
    bitget_passphrase: str = field(default="", repr=False)
    bitget_rest_url: str = "https://api.bitget.com"
    bitget_ws_url: str = "wss://ws.bitget.com"
    
    # Bybit配置
    bybit_api_key: str = field(default="", repr=False)
    bybit_secret_key: str = field(default="", repr=False)
    bybit_rest_url: str = "https://api.bybit.com"
    bybit_ws_url: str = "wss://stream.bybit.com"
    
    # miniQMT配置
    miniqmt_account_id: str = ""
    miniqmt_password: str = field(default="", repr=False)
    miniqmt_ip: str = "127.0.0.1"
    miniqmt_port: int = 58610
    miniqmt_userdata_path: str = ""
    miniqmt_session_id: int = 0
    
    # 交易接口（已废弃，使用 trading_interface_type 替代）
    trading_interface: str = ""

    @property
    def total_balance(self) -> float:
        """总资金余额。balance 语义=含冻结的总余额(同步时
        balance=fund_info.total_balance,冻结只挪 available->frozen
        不改 balance),故不得再加 frozen_balance 双计。"""
        return self.balance

    _SECRET_FIELDS = frozenset({
        'ctp_password','ctp_auth_code','xtp_password','xtp_software_key',
        'binance_api_key','binance_secret_key','binance_futures_api_key',
        'binance_futures_secret_key','okx_api_key','okx_secret_key',
        'okx_passphrase','okx_futures_api_key','okx_futures_secret_key',
        'okx_futures_passphrase','huobi_api_key','huobi_secret_key',
        'huobi_futures_api_key','huobi_futures_secret_key','bitget_api_key',
        'bitget_secret_key','bitget_passphrase','bybit_api_key',
        'bybit_secret_key','miniqmt_password'})

    def to_storage_dict(self) -> Dict[str, Any]:
        return self.to_dict(include_secrets=True)

    def __post_init__(self):
        # 直构与 from_dict/Position/FundInfo 同一校验,不得绕过:
        # 身份非空、金额有限非 bool、枚举类型、时间不未来、metadata 深拷贝。
        for _k in ('account_id', 'account_name', 'account_type',
                   'user_id', 'risk_level'):
            _v = getattr(self, _k)
            if not isinstance(_v, str) or not _v.strip():
                raise ValueError(f'{_k}须非空字符串')
            setattr(self, _k, _v.strip())
        if not isinstance(self.status, AccountStatus):
            raise ValueError(f'status须AccountStatus: {self.status!r}')
        if not isinstance(self.institution_type, InstitutionType):
            raise ValueError(
                f'institution_type须InstitutionType: {self.institution_type!r}')
        if not isinstance(self.trading_interface_type, TradingInterfaceType):
            raise ValueError(
                f'trading_interface_type须TradingInterfaceType: '
                f'{self.trading_interface_type!r}')
        for _k in ('balance', 'available_balance', 'frozen_balance',
                   'market_value', 'total_assets', 'maintenance_margin',
                   'margin_ratio'):
            _finite(getattr(self, _k), _k, 0)
        for _k in ('profit_loss', 'profit_loss_ratio'):
            _finite(getattr(self, _k), _k)
        if float(self.available_balance) > float(self.total_assets) + 1e-6:
            raise ValueError('available_balance超过total_assets,账目不一致拒绝')
        # 关系勾稽:balance=含冻结总余额,available+frozen不得超过它;
        # total_assets 不得超过 balance+market_value(期货 total=balance、
        # 股票 total=balance+市值),超出即账目矛盾拒绝,不交付假资产
        _tol = max(1.0, abs(float(self.balance)) * 0.01,
                   abs(float(self.total_assets)) * 0.01)
        if float(self.available_balance) + float(self.frozen_balance) \
                > float(self.balance) + _tol:
            raise ValueError('available+frozen超过balance,账目不一致拒绝')
        if float(self.total_assets) > float(self.balance) \
                + float(self.market_value) + _tol:
            raise ValueError('total_assets超过balance+market_value,账目矛盾拒绝')
        if float(self.total_assets) + _tol < float(self.balance) \
                and float(self.market_value) <= _tol:
            raise ValueError('total_assets小于balance且无市值解释,账目矛盾拒绝')
        if float(self.margin_ratio) > 10:
            raise ValueError('margin_ratio超过10(疑百分数误填),拒绝')
        if float(self.maintenance_margin) > float(self.total_assets) + _tol \
                and float(self.total_assets) > 0:
            raise ValueError('maintenance_margin超过total_assets,账目矛盾拒绝')
        for _pk in ('xtp_md_port', 'xtp_td_port', 'miniqmt_port'):
            _pv = getattr(self, _pk)
            if isinstance(_pv, bool) or not isinstance(_pv, int) \
                    or not (0 <= _pv <= 65535):
                raise ValueError(f'{_pk}须0(未配置)或1..65535整数端口: {_pv!r}')
        for _ik in ('xtp_client_id', 'xtp_buffer_size', 'miniqmt_session_id'):
            _iv = getattr(self, _ik)
            if isinstance(_iv, bool) or not isinstance(_iv, int) or _iv < 0:
                raise ValueError(f'{_ik}须非负整数: {_iv!r}')
        _not_future(self.create_time, 'create_time')
        _not_future(self.update_time, 'update_time')
        self.metadata = _parse_metadata(self.metadata)
        # 模拟身份统一规范化:字符串"false"不得被 bool() 翻成模拟
        self.ctp_use_simulation = _decode_simulation(self.ctp_use_simulation)

    def to_dict(self, include_secrets: bool = False) -> Dict[str, Any]:
        """转换为字典;默认脱敏凭据,持久化须显式 to_storage_dict"""
        _d = {
            'account_id': self.account_id,
            'account_name': self.account_name,
            'account_type': self.account_type,
            'status': self.status.value,
            'balance': self.balance,
            'available_balance': self.available_balance,
            'frozen_balance': self.frozen_balance,
            'market_value': self.market_value,
            'total_assets': self.total_assets,
            'profit_loss': self.profit_loss,
            'profit_loss_ratio': self.profit_loss_ratio,
            'create_time': self.create_time.isoformat(),
            'update_time': self.update_time.isoformat(),
            'user_id': self.user_id,
            'trading_day': self.trading_day,
            'risk_level': self.risk_level,
            'margin_ratio': self.margin_ratio,
            'maintenance_margin': self.maintenance_margin,
            'metadata': __import__('copy').deepcopy(self.metadata or {}),
            'institution_name': self.institution_name,
            'institution_type': self.institution_type.value,
            'trading_interface_type': self.trading_interface_type.value,
            'ctp_broker_id': self.ctp_broker_id,
            'ctp_investor_id': self.ctp_investor_id,
            'ctp_password': self.ctp_password,
            'ctp_trade_front': self.ctp_trade_front,
            'ctp_quote_front': self.ctp_quote_front,
            'ctp_app_id': self.ctp_app_id,
            'ctp_auth_code': self.ctp_auth_code,
            'ctp_product_info': self.ctp_product_info,
            'xtp_account_id': self.xtp_account_id,
            'xtp_password': self.xtp_password,
            'xtp_server_address': self.xtp_server_address,
            'xtp_client_id': self.xtp_client_id,
            'xtp_software_key': self.xtp_software_key,
            'xtp_md_ip': self.xtp_md_ip,
            'xtp_md_port': self.xtp_md_port,
            'xtp_protocol': self.xtp_protocol,
            'xtp_buffer_size': self.xtp_buffer_size,
            'xtp_td_ip': self.xtp_td_ip,
            'xtp_td_port': self.xtp_td_port,
            'binance_api_key': self.binance_api_key,
            'binance_secret_key': self.binance_secret_key,
            'binance_rest_url': self.binance_rest_url,
            'binance_ws_url': self.binance_ws_url,
            'binance_futures_api_key': self.binance_futures_api_key,
            'binance_futures_secret_key': self.binance_futures_secret_key,
            'binance_futures_rest_url': self.binance_futures_rest_url,
            'binance_futures_ws_url': self.binance_futures_ws_url,
            'okx_api_key': self.okx_api_key,
            'okx_secret_key': self.okx_secret_key,
            'okx_passphrase': self.okx_passphrase,
            'okx_rest_url': self.okx_rest_url,
            'okx_ws_url': self.okx_ws_url,
            'okx_futures_api_key': self.okx_futures_api_key,
            'okx_futures_secret_key': self.okx_futures_secret_key,
            'okx_futures_passphrase': self.okx_futures_passphrase,
            'okx_futures_rest_url': self.okx_futures_rest_url,
            'okx_futures_ws_url': self.okx_futures_ws_url,
            'huobi_api_key': self.huobi_api_key,
            'huobi_secret_key': self.huobi_secret_key,
            'huobi_rest_url': self.huobi_rest_url,
            'huobi_ws_url': self.huobi_ws_url,
            'huobi_futures_api_key': self.huobi_futures_api_key,
            'huobi_futures_secret_key': self.huobi_futures_secret_key,
            'huobi_futures_rest_url': self.huobi_futures_rest_url,
            'huobi_futures_ws_url': self.huobi_futures_ws_url,
            'bitget_api_key': self.bitget_api_key,
            'bitget_secret_key': self.bitget_secret_key,
            'bitget_passphrase': self.bitget_passphrase,
            'bitget_rest_url': self.bitget_rest_url,
            'bitget_ws_url': self.bitget_ws_url,
            'bybit_api_key': self.bybit_api_key,
            'bybit_secret_key': self.bybit_secret_key,
            'bybit_rest_url': self.bybit_rest_url,
            'bybit_ws_url': self.bybit_ws_url,
            'miniqmt_account_id': self.miniqmt_account_id,
            'miniqmt_password': self.miniqmt_password,
            'miniqmt_ip': self.miniqmt_ip,
            'miniqmt_port': self.miniqmt_port,
            'miniqmt_userdata_path': self.miniqmt_userdata_path,
            'miniqmt_session_id': self.miniqmt_session_id,
            'trading_interface': self.trading_interface,
            'ctp_use_simulation': _decode_simulation(self.ctp_use_simulation)
        }
        from core.bool_parsing import strict_bool as _sb
        if not _sb(include_secrets):
            for _k in self._SECRET_FIELDS:
                if _k in _d: _d[_k] = ''
            if 'metadata' in _d: _d['metadata'] = _redact_metadata(_d['metadata'])
        return _d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'Account':
        """从字典创建"""
        # metadata is persisted as a JSON string in SQLite; restore
        # the dict type on load (round-trip fidelity).
        _metadata = _parse_metadata(data.get('metadata'))
        for _k in ('balance','available_balance','frozen_balance','market_value','total_assets','maintenance_margin'):
            _finite(data[_k], _k, 0)
        for _k in ('profit_loss','profit_loss_ratio'):
            _finite(data[_k], _k)
        _finite(data.get('margin_ratio', 0.0), 'margin_ratio', 0)
        _not_future(datetime.fromisoformat(data['create_time']), 'create_time')
        _not_future(datetime.fromisoformat(data['update_time']), 'update_time')
        if not str(data.get('account_id') or '').strip():
            raise ValueError('account_id缺失')
        for _k in ('user_id', 'risk_level', 'trading_interface_type'):
            if not str(data.get(_k) or '').strip():
                raise ValueError(f'{_k}缺失,拒绝编造默认归属/风险/接口')
        if float(data['available_balance']) > float(data['total_assets']) + 1e-6:
            raise ValueError('available_balance超过total_assets,账目不一致拒绝')
        return cls(
            account_id=str(data['account_id']).strip(),
            account_name=data['account_name'],
            account_type=data['account_type'],
            status=AccountStatus(data['status']),
            balance=data['balance'],
            available_balance=data['available_balance'],
            frozen_balance=data['frozen_balance'],
            market_value=data['market_value'],
            total_assets=data['total_assets'],
            profit_loss=data['profit_loss'],
            profit_loss_ratio=data['profit_loss_ratio'],
            create_time=datetime.fromisoformat(data['create_time']),
            update_time=datetime.fromisoformat(data['update_time']),
            user_id=str(data['user_id']).strip(),
            trading_day=data.get('trading_day', ''),
            risk_level=data['risk_level'],
            margin_ratio=data.get('margin_ratio', 0.0),
            maintenance_margin=data.get('maintenance_margin', 0.0),
            metadata=_metadata,
            institution_name=data.get('institution_name', ''),
            institution_type=InstitutionType(data.get('institution_type', InstitutionType.BROKER.value)),
            trading_interface_type=TradingInterfaceType(data['trading_interface_type']),
            ctp_broker_id=data.get('ctp_broker_id', ''),
            ctp_investor_id=data.get('ctp_investor_id', ''),
            ctp_password=data.get('ctp_password', ''),
            ctp_trade_front=data.get('ctp_trade_front', ''),
            ctp_quote_front=data.get('ctp_quote_front', ''),
            ctp_app_id=data.get('ctp_app_id', ''),
            ctp_auth_code=data.get('ctp_auth_code', ''),
            ctp_product_info=data.get('ctp_product_info', ''),
            xtp_account_id=data.get('xtp_account_id', ''),
            xtp_password=data.get('xtp_password', ''),
            xtp_server_address=data.get('xtp_server_address', ''),
            xtp_client_id=data.get('xtp_client_id', 0),
            xtp_software_key=data.get('xtp_software_key', ''),
            xtp_md_ip=data.get('xtp_md_ip', ''),
            xtp_md_port=data.get('xtp_md_port', 0),
            xtp_protocol=data.get('xtp_protocol', 'tcp'),
            xtp_buffer_size=data.get('xtp_buffer_size', 0),
            xtp_td_ip=data.get('xtp_td_ip', ''),
            xtp_td_port=data.get('xtp_td_port', 0),
            binance_api_key=data.get('binance_api_key', ''),
            binance_secret_key=data.get('binance_secret_key', ''),
            binance_rest_url=data.get('binance_rest_url', 'https://api.binance.com'),
            binance_ws_url=data.get('binance_ws_url', 'wss://stream.binance.com:9443'),
            binance_futures_api_key=data.get('binance_futures_api_key', ''),
            binance_futures_secret_key=data.get('binance_futures_secret_key', ''),
            binance_futures_rest_url=data.get('binance_futures_rest_url', 'https://fapi.binance.com'),
            binance_futures_ws_url=data.get('binance_futures_ws_url', 'wss://fstream.binance.com'),
            okx_api_key=data.get('okx_api_key', ''),
            okx_secret_key=data.get('okx_secret_key', ''),
            okx_passphrase=data.get('okx_passphrase', ''),
            okx_rest_url=data.get('okx_rest_url', 'https://www.okx.com'),
            okx_ws_url=data.get('okx_ws_url', 'wss://ws.okx.com:8443'),
            okx_futures_api_key=data.get('okx_futures_api_key', ''),
            okx_futures_secret_key=data.get('okx_futures_secret_key', ''),
            okx_futures_passphrase=data.get('okx_futures_passphrase', ''),
            okx_futures_rest_url=data.get('okx_futures_rest_url', 'https://www.okx.com'),
            okx_futures_ws_url=data.get('okx_futures_ws_url', 'wss://ws.okx.com:8443'),
            huobi_api_key=data.get('huobi_api_key', ''),
            huobi_secret_key=data.get('huobi_secret_key', ''),
            huobi_rest_url=data.get('huobi_rest_url', 'https://api.huobi.pro'),
            huobi_ws_url=data.get('huobi_ws_url', 'wss://api.huobi.pro/ws'),
            huobi_futures_api_key=data.get('huobi_futures_api_key', ''),
            huobi_futures_secret_key=data.get('huobi_futures_secret_key', ''),
            huobi_futures_rest_url=data.get('huobi_futures_rest_url', 'https://api.hbdm.com'),
            huobi_futures_ws_url=data.get('huobi_futures_ws_url', 'wss://api.hbdm.com/ws'),
            bitget_api_key=data.get('bitget_api_key', ''),
            bitget_secret_key=data.get('bitget_secret_key', ''),
            bitget_passphrase=data.get('bitget_passphrase', ''),
            bitget_rest_url=data.get('bitget_rest_url', 'https://api.bitget.com'),
            bitget_ws_url=data.get('bitget_ws_url', 'wss://ws.bitget.com'),
            bybit_api_key=data.get('bybit_api_key', ''),
            bybit_secret_key=data.get('bybit_secret_key', ''),
            bybit_rest_url=data.get('bybit_rest_url', 'https://api.bybit.com'),
            bybit_ws_url=data.get('bybit_ws_url', 'wss://stream.bybit.com'),
            miniqmt_account_id=data.get('miniqmt_account_id', ''),
            miniqmt_password=data.get('miniqmt_password', ''),
            miniqmt_ip=data.get('miniqmt_ip', ''),  # 缺地址不编造本机端点,连接层诚实失败
            miniqmt_port=data.get('miniqmt_port', 0),
            miniqmt_userdata_path=data.get('miniqmt_userdata_path', ''),
            miniqmt_session_id=data.get('miniqmt_session_id', 0) or 0,
            ctp_use_simulation=_decode_simulation(data.get('ctp_use_simulation')),
            trading_interface=data.get('trading_interface', '')
        )


@dataclass
class Position:
    """持仓信息"""
    position_id: str
    account_id: str
    asset_type: AssetType
    stock_code: str
    stock_name: str
    side: PositionSide
    quantity: int
    available_quantity: int
    open_price: float
    current_price: float
    market_value: float
    cost_price: float
    cost_value: float
    profit_loss: float
    profit_loss_ratio: float
    open_time: datetime
    update_time: datetime
    commission: float = 0.0
    metadata: Dict[str, Any] = field(default_factory=dict, repr=False)

    def __post_init__(self):
        # 直构与 from_dict 同一校验,不得绕过
        for _k in ('position_id', 'account_id', 'stock_code'):
            _v = getattr(self, _k)
            if not isinstance(_v, str) or not _v.strip():
                raise ValueError(f'{_k}须非空字符串')
            setattr(self, _k, _v.strip())
        if not isinstance(self.asset_type, AssetType):
            raise ValueError(f'asset_type须AssetType: {self.asset_type!r}')
        if not isinstance(self.side, PositionSide):
            raise ValueError(f'side须PositionSide: {self.side!r}')
        _q = _int_nonneg(self.quantity, 'quantity')
        _aq = _int_nonneg(self.available_quantity, 'available_quantity')
        if _aq > _q:
            raise ValueError('available_quantity超过quantity')
        for _k in ('open_price', 'current_price', 'market_value', 'cost_price', 'cost_value', 'commission'):
            _finite(getattr(self, _k), _k, 0)
        for _k in ('profit_loss', 'profit_loss_ratio'):
            _finite(getattr(self, _k), _k)
        if _q > 0 and float(self.cost_price) <= 0:
            raise ValueError('有持仓但cost_price为0,盈亏不可信拒绝')
        if _q > 0 and float(self.current_price) <= 0:
            raise ValueError('有持仓但current_price为0,市值不可信拒绝')
        self.metadata = _parse_metadata(self.metadata)
        _mult = self.metadata.get('contract_multiplier', 1)
        if isinstance(_mult, bool) or not isinstance(_mult, (int, float)) or not _math.isfinite(_mult) or _mult <= 0:
            raise ValueError(f'contract_multiplier非法: {_mult!r}')
        for _mv, _exp, _nm in ((float(self.market_value), _q * float(_mult) * float(self.current_price), 'market_value'),
                               (float(self.cost_value), _q * float(_mult) * float(self.cost_price), 'cost_value')):
            if abs(_mv - _exp) > max(1.0, abs(_exp) * 0.02):
                raise ValueError(f'{_nm}与量价不一致,账目不可信拒绝')
        _not_future(self.open_time, 'open_time')
        _not_future(self.update_time, 'update_time')

    @property
    def is_long(self) -> bool:
        """是否为多头持仓"""
        return self.side == PositionSide.LONG

    @property
    def is_short(self) -> bool:
        """是否为空头持仓"""
        return self.side == PositionSide.SHORT

    @property
    def contract_multiplier(self) -> float:
        _mult = (self.metadata or {}).get('contract_multiplier', 1)
        if isinstance(_mult, bool) or not isinstance(_mult, (int, float)) \
                or not _math.isfinite(_mult) or _mult <= 0:
            raise ValueError(f'contract_multiplier非法: {_mult!r}')
        return float(_mult)

    @property
    def unrealized_pnl(self) -> float:
        """浮动盈亏 = (当前价 - 成本价) * 数量 * 合约乘数
        (与 market_value/cost_value 同口径;漏乘数期货盈亏缩小乘数倍)"""
        _mult = self.contract_multiplier
        if self.side == PositionSide.LONG:
            return (self.current_price - self.cost_price) * self.quantity * _mult
        return (self.cost_price - self.current_price) * self.quantity * _mult

    @property
    def realized_pnl(self) -> float:
        """已实现盈亏（当前记录值与浮动盈亏的差值）"""
        return self.profit_loss - self.unrealized_pnl

    _SECRET_FIELDS = frozenset({
        'ctp_password','ctp_auth_code','xtp_password','xtp_software_key',
        'binance_api_key','binance_secret_key','binance_futures_api_key',
        'binance_futures_secret_key','okx_api_key','okx_secret_key',
        'okx_passphrase','okx_futures_api_key','okx_futures_secret_key',
        'okx_futures_passphrase','huobi_api_key','huobi_secret_key',
        'huobi_futures_api_key','huobi_futures_secret_key','bitget_api_key',
        'bitget_secret_key','bitget_passphrase','bybit_api_key',
        'bybit_secret_key','miniqmt_password'})

    def to_storage_dict(self) -> Dict[str, Any]:
        return self.to_dict(include_secrets=True)

    def to_dict(self, include_secrets: bool = False) -> Dict[str, Any]:
        """转换为字典;默认脱敏凭据,持久化须显式 to_storage_dict"""
        _d = {
            'position_id': self.position_id,
            'account_id': self.account_id,
            'asset_type': self.asset_type.value,
            'stock_code': self.stock_code,
            'stock_name': self.stock_name,
            'side': self.side.value,
            'quantity': self.quantity,
            'available_quantity': self.available_quantity,
            'open_price': self.open_price,
            'current_price': self.current_price,
            'market_value': self.market_value,
            'cost_price': self.cost_price,
            'cost_value': self.cost_value,
            'profit_loss': self.profit_loss,
            'profit_loss_ratio': self.profit_loss_ratio,
            'open_time': self.open_time.isoformat(),
            'update_time': self.update_time.isoformat(),
            'commission': self.commission,
            'metadata': __import__('copy').deepcopy(self.metadata or {})
        }
        from core.bool_parsing import strict_bool as _sb
        if not _sb(include_secrets):
            _d['metadata'] = _redact_metadata(_d['metadata'])
        return _d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'Position':
        """从字典创建"""
        _q = _int_nonneg(data['quantity'], 'quantity')
        _aq = _int_nonneg(data['available_quantity'], 'available_quantity')
        if _aq > _q:
            raise ValueError('available_quantity超过quantity')
        for _k in ('open_price','current_price','market_value','cost_price','cost_value'):
            if _k not in data or data[_k] is None:
                raise ValueError(f'{_k}缺失,拒绝编造0成本/市值')
            _finite(data[_k], _k, 0)
        _finite(data.get('commission', 0.0), 'commission', 0)
        if _q > 0 and float(data['cost_price']) <= 0:
            raise ValueError('有持仓但cost_price为0,盈亏不可信拒绝加载')
        for _k in ('profit_loss','profit_loss_ratio'):
            _finite(data[_k], _k)
        _not_future(datetime.fromisoformat(data['open_time']), 'open_time')
        _not_future(datetime.fromisoformat(data['update_time']), 'update_time')
        if not str(data.get('account_id') or '').strip():
            raise ValueError('account_id缺失')
        for _k in ('position_id','stock_code'):
            if not isinstance(data.get(_k), str) or not data[_k].strip():
                raise ValueError(f'{_k}须非空字符串')
        if _q > 0 and float(data['current_price']) <= 0:
            raise ValueError('有持仓但current_price为0,市值不可信拒绝加载')
        _md = _parse_metadata(data.get('metadata'))
        _mult = _md.get('contract_multiplier', 1)
        if isinstance(_mult, bool) or not isinstance(_mult, (int, float)) or not _math.isfinite(_mult) or _mult <= 0:
            raise ValueError(f'contract_multiplier非法: {_mult!r}')
        for _mv,_exp,_nm in ((float(data['market_value']),_q*float(_mult)*float(data['current_price']),'market_value'),
                             (float(data['cost_value']),_q*float(_mult)*float(data['cost_price']),'cost_value')):
            if abs(_mv-_exp) > max(1.0, abs(_exp)*0.02):
                raise ValueError(f'{_nm}与量价不一致,账目不可信拒绝加载')
        return cls(
            position_id=data['position_id'],
            account_id=data['account_id'],
            asset_type=AssetType(data['asset_type']),
            stock_code=data['stock_code'],
            stock_name=data['stock_name'],
            side=PositionSide(data['side']),
            quantity=data['quantity'],
            available_quantity=data['available_quantity'],
            open_price=data['open_price'],
            current_price=data['current_price'],
            market_value=data['market_value'],
            cost_price=data['cost_price'],
            cost_value=data['cost_value'],
            profit_loss=data['profit_loss'],
            profit_loss_ratio=data['profit_loss_ratio'],
            open_time=datetime.fromisoformat(data['open_time']),
            update_time=datetime.fromisoformat(data['update_time']),
            commission=data.get('commission', 0.0),
            metadata=_md
        )


@dataclass
class FundInfo:
    """资金信息"""
    account_id: str
    total_balance: float
    available_balance: float
    frozen_balance: float
    market_value: float
    total_assets: float
    profit_loss: float
    profit_loss_ratio: float
    margin_used: float
    margin_available: float
    maintenance_margin: float
    update_time: datetime
    metadata: Dict[str, Any] = field(default_factory=dict, repr=False)

    def __post_init__(self):
        # 直构与 from_dict 同一校验,不得绕过
        if not isinstance(self.account_id, str) or not self.account_id.strip():
            raise ValueError('account_id须非空字符串')
        self.account_id = self.account_id.strip()
        for _k in ('total_balance', 'available_balance', 'frozen_balance', 'market_value',
                   'total_assets', 'margin_used', 'margin_available', 'maintenance_margin'):
            _finite(getattr(self, _k), _k, 0)
        for _k in ('profit_loss', 'profit_loss_ratio'):
            _finite(getattr(self, _k), _k)
        if float(self.available_balance) + float(self.frozen_balance) > float(self.total_balance) + 1e-6:
            raise ValueError('available+frozen超过total_balance,账目不一致拒绝')
        if float(self.available_balance) > float(self.total_assets) + 1e-6:
            raise ValueError('available_balance超过total_assets,账目不一致拒绝')
        if float(self.margin_used) > float(self.total_assets) + float(self.margin_available) + 1e-6:
            raise ValueError('margin_used与资产/可用保证金不一致拒绝')
        _tol = max(1.0, abs(float(self.total_balance)) * 0.01,
                   abs(float(self.total_assets)) * 0.01)
        if float(self.total_assets) > float(self.total_balance) \
                + float(self.market_value) + _tol:
            raise ValueError('total_assets超过total_balance+market_value,账目矛盾拒绝')
        if float(self.margin_available) > float(self.available_balance) \
                + float(self.margin_used) + _tol:
            raise ValueError('margin_available超过available+margin_used,账目矛盾拒绝')
        if float(self.maintenance_margin) > float(self.margin_used) + _tol \
                and float(self.margin_used) > 0:
            raise ValueError('maintenance_margin超过margin_used,账目矛盾拒绝')
        _not_future(self.update_time, 'update_time')
        self.metadata = _parse_metadata(self.metadata)

    @property
    def margin_ratio(self):
        """保证金比例;资产非正且有保证金占用=未评估None不假零"""
        import math as _m
        if not (_m.isfinite(self.total_assets) and _m.isfinite(self.margin_used)):
            return None
        if self.total_assets > 0:
            return self.margin_used / self.total_assets
        return None if self.margin_used>0 else 0.0

    _SECRET_FIELDS = frozenset({
        'ctp_password','ctp_auth_code','xtp_password','xtp_software_key',
        'binance_api_key','binance_secret_key','binance_futures_api_key',
        'binance_futures_secret_key','okx_api_key','okx_secret_key',
        'okx_passphrase','okx_futures_api_key','okx_futures_secret_key',
        'okx_futures_passphrase','huobi_api_key','huobi_secret_key',
        'huobi_futures_api_key','huobi_futures_secret_key','bitget_api_key',
        'bitget_secret_key','bitget_passphrase','bybit_api_key',
        'bybit_secret_key','miniqmt_password'})

    def to_storage_dict(self) -> Dict[str, Any]:
        return self.to_dict(include_secrets=True)

    def to_dict(self, include_secrets: bool = False) -> Dict[str, Any]:
        """转换为字典;默认脱敏凭据,持久化须显式 to_storage_dict"""
        _d = {
            'account_id': self.account_id,
            'total_balance': self.total_balance,
            'available_balance': self.available_balance,
            'frozen_balance': self.frozen_balance,
            'market_value': self.market_value,
            'total_assets': self.total_assets,
            'profit_loss': self.profit_loss,
            'profit_loss_ratio': self.profit_loss_ratio,
            'margin_used': self.margin_used,
            'margin_available': self.margin_available,
            'maintenance_margin': self.maintenance_margin,
            'update_time': self.update_time.isoformat(),
            'metadata': __import__('copy').deepcopy(self.metadata or {})
        }
        from core.bool_parsing import strict_bool as _sb
        if not _sb(include_secrets):
            _d['metadata'] = _redact_metadata(_d['metadata'])
        return _d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'FundInfo':
        """从字典创建"""
        for _k in ('total_balance','available_balance','frozen_balance','market_value','total_assets','margin_used','margin_available','maintenance_margin'):
            _finite(data[_k], _k, 0)
        for _k in ('profit_loss','profit_loss_ratio'):
            _finite(data[_k], _k)
        _not_future(datetime.fromisoformat(data['update_time']), 'update_time')
        if not str(data.get('account_id') or '').strip():
            raise ValueError('account_id缺失')
        if float(data['available_balance']) + float(data['frozen_balance']) > float(data['total_balance']) + 1e-6:
            raise ValueError('available+frozen超过total_balance,账目不一致拒绝')
        if float(data['available_balance']) > float(data['total_assets']) + 1e-6:
            raise ValueError('available_balance超过total_assets,账目不一致拒绝')
        if float(data['margin_used']) > float(data['total_assets']) + float(data['margin_available']) + 1e-6:
            raise ValueError('margin_used与资产/可用保证金不一致拒绝')
        return cls(
            account_id=data['account_id'],
            total_balance=data['total_balance'],
            available_balance=data['available_balance'],
            frozen_balance=data['frozen_balance'],
            market_value=data['market_value'],
            total_assets=data['total_assets'],
            profit_loss=data['profit_loss'],
            profit_loss_ratio=data['profit_loss_ratio'],
            margin_used=data['margin_used'],
            margin_available=data['margin_available'],
            maintenance_margin=data['maintenance_margin'],
            update_time=datetime.fromisoformat(data['update_time']),
            metadata=_parse_metadata(data.get('metadata'))
        )


def _validate_query_identity(obj, fields, enum_fields):
    """查询身份/枚举过滤校验:None=不过滤;空/空白/非字符串身份与
    未知枚举拒绝,不得被真值判断丢弃后扩大为全表。合法枚举值
    字符串归一为枚举。构造后变异由仓储/管理器执行前复核。"""
    for _k in fields:
        _v = getattr(obj, _k)
        if _v is not None and (not isinstance(_v, str) or not _v.strip()):
            raise ValueError(
                f'{type(obj).__name__}.{_k}须非空字符串或None: {_v!r}')
    for _k, _enum in enum_fields:
        _v = getattr(obj, _k)
        if _v is None or isinstance(_v, _enum):
            continue
        if isinstance(_v, str) and _v.strip():
            try:
                setattr(obj, _k, _enum(_v.strip()))
                continue
            except ValueError:
                pass
        raise ValueError(
            f'{type(obj).__name__}.{_k}须{_enum.__name__}枚举或None: {_v!r}')
    return obj


@dataclass
class AccountQuery:
    """账户查询条件"""
    account_id: Optional[str] = None
    user_id: Optional[str] = None
    account_type: Optional[str] = None
    status: Optional[AccountStatus] = None
    limit: int = 100
    offset: int = 0
    sort_by: str = "update_time"
    sort_order: str = "desc"

    def __post_init__(self):
        self.validate()

    def validate(self):
        # account_type 为自由字符串类目,按身份口径校验;枚举入参归一为值
        _at = self.account_type
        if _at is not None and not isinstance(_at, str):
            _val = getattr(_at, 'value', None)
            if isinstance(_val, str) and _val.strip():
                self.account_type = _val
            else:
                raise ValueError(
                    f'AccountQuery.account_type须非空字符串或None: {_at!r}')
        return _validate_query_identity(
            self, ('account_id', 'user_id', 'account_type'),
            (('status', AccountStatus),))


@dataclass
class PositionQuery:
    """持仓查询条件"""
    account_id: Optional[str] = None
    asset_type: Optional[AssetType] = None
    stock_code: Optional[str] = None
    side: Optional[PositionSide] = None
    limit: int = 100
    offset: int = 0
    sort_by: str = "update_time"
    sort_order: str = "desc"

    def __post_init__(self):
        self.validate()

    def validate(self):
        return _validate_query_identity(
            self, ('account_id', 'stock_code'),
            (('asset_type', AssetType), ('side', PositionSide)))
