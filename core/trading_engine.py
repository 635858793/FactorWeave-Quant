from loguru import logger
"""
交易引擎核心模块

提供统一的交易执行、信号处理和仓位管理功能
"""

from typing import Dict, List, Optional, Any, Union
from datetime import datetime
import pandas as pd
from dataclasses import dataclass, asdict
from enum import Enum

from .events import EventBus, TradeExecutedEvent, PositionUpdatedEvent
from .containers import ServiceContainer
from .plugin_types import AssetType
from analysis.pattern_base import SignalType

class PositionType(Enum):
    """仓位类型"""
    LONG = "long"
    SHORT = "short"
    EMPTY = "empty"

@dataclass
class TradingSignal:
    """交易信号"""
    symbol: str
    signal_type: SignalType
    timestamp: datetime
    price: float
    volume: int = 0
    confidence: float = 0.0  # 未校准评分,缺失不默认满格
    reason: str = ""
    asset_type: AssetType = AssetType.STOCK_A
    metadata: Dict[str, Any] = None

    def __post_init__(self):
        # iter178: 本体零校验可构造垃圾信号,字符串asset_type绕最小单位
        import math as _m
        if not isinstance(self.symbol,str) or not self.symbol.strip():
            raise ValueError('symbol须非空字符串')
        if not isinstance(self.signal_type, SignalType):
            raise ValueError('signal_type须SignalType枚举')
        if not isinstance(self.timestamp, datetime):
            raise ValueError('timestamp须datetime')
        from datetime import timedelta as _td_te
        _now_te = datetime.now(self.timestamp.tzinfo) if self.timestamp.tzinfo else datetime.now()
        if self.timestamp > _now_te + _td_te(minutes=5):
            raise ValueError('timestamp未来拒绝')
        if isinstance(self.price,bool) or not isinstance(self.price,(int,float)) or not _m.isfinite(self.price) or self.price<0:
            raise ValueError('price须有限非负')
        if self.signal_type not in (SignalType.HOLD, SignalType.NEUTRAL) and self.price<=0:
            raise ValueError('交易信号price须正数')
        if isinstance(self.volume,bool) or not isinstance(self.volume,int) or self.volume<0:
            raise ValueError('volume须非负整数')
        if isinstance(self.confidence,bool) or not isinstance(self.confidence,(int,float)) or not _m.isfinite(self.confidence) or not (0<=self.confidence<=1):
            raise ValueError('confidence须[0,1]有限')
        if not isinstance(self.asset_type, AssetType):
            raise ValueError('asset_type须AssetType枚举,字符串拒绝回退默认规则')
        if self.metadata is None:
            self.metadata = {}
        elif not isinstance(self.metadata, dict):
            raise ValueError('metadata须dict')
        else:
            import copy as _cp_te
            self.metadata = _cp_te.deepcopy(self.metadata)

@dataclass
class Position:
    """持仓信息"""
    symbol: str
    position_type: PositionType
    quantity: int
    avg_price: float
    current_price: float = 0.0
    unrealized_pnl: float = 0.0
    realized_pnl: float = 0.0
    timestamp: datetime = None

    def __post_init__(self):
        import math as _m
        if not isinstance(self.symbol,str) or not self.symbol.strip():
            raise ValueError('symbol须非空字符串')
        if not isinstance(self.position_type, PositionType):
            raise ValueError('position_type须PositionType枚举')
        if isinstance(self.quantity,bool) or not isinstance(self.quantity,int) or self.quantity<0:
            raise ValueError('quantity须非负整数')
        for _f in ('avg_price','current_price','unrealized_pnl','realized_pnl'):
            _v=getattr(self,_f)
            if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v):
                raise ValueError(f'{_f}须有限数值')
        if self.avg_price<0 or self.current_price<0:
            raise ValueError('价格须非负')
        if self.quantity>0 and self.avg_price<=0:
            # 有仓成本价0:市值会被算成全额浮盈,拒绝构造(iter209)
            raise ValueError('有仓avg_price须>0,成本未知不得以0冒充')
        if (self.position_type == PositionType.EMPTY) != (self.quantity == 0):
            raise ValueError('EMPTY与quantity不一致:空仓量须0,非空量须>0')
        if self.timestamp is None:
            self.timestamp = datetime.now()
        elif not isinstance(self.timestamp, datetime):
            raise ValueError('timestamp须datetime')
        else:
            from datetime import timedelta as _td_te2
            _now_te2 = datetime.now(self.timestamp.tzinfo) if self.timestamp.tzinfo else datetime.now()
            if self.timestamp > _now_te2 + _td_te2(minutes=5):
                raise ValueError('timestamp未来拒绝')

    @property
    def market_value(self):
        """市值;有仓无价返None未评估,不冒充零市值(iter178)"""
        if self.quantity>0 and not self.current_price:
            return None
        return -self.quantity * self.current_price if self.position_type==PositionType.SHORT else self.quantity * self.current_price

    def update_price(self, new_price: float):
        """更新当前价格"""
        import math as _m
        if isinstance(new_price,bool) or not isinstance(new_price,(int,float)) or not _m.isfinite(new_price) or new_price<=0:
            raise ValueError(f'无效价格: {new_price!r}')
        if self.quantity>0 and (isinstance(self.avg_price,bool)
                or not isinstance(self.avg_price,(int,float))
                or not _m.isfinite(self.avg_price) or self.avg_price<=0):
            raise ValueError('有仓avg_price未知/非法,浮盈未评估拒绝按0成本计算')
        self.current_price = new_price
        if self.position_type == PositionType.LONG:
            self.unrealized_pnl = (new_price - self.avg_price) * self.quantity
        elif self.position_type == PositionType.SHORT:
            self.unrealized_pnl = (self.avg_price - new_price) * self.quantity

class TradingEngine:
    """
    交易引擎

    负责：
    1. 交易信号处理
    2. 仓位管理
    3. 订单执行
    4. 风险控制

    设计债务（TECH_DEBT-001）：持仓三分问题
    本模块通过 self.positions: Dict[str, Position] 维护了独立的持仓数据结构，
    与 core/position_manager.py 和 core/risk_manager.py 中的持仓数据无同步机制。
    三个模块各自独立维护持仓，可能导致数据不一致。
    建议通过事件总线（EventBus）同步：当任一处持仓变更时，发布
    'position_updated' 事件，由其他两模块订阅并更新。
    """

    _BUY_SIGNAL_TYPES = {SignalType.BUY, SignalType.STRONG_BUY, SignalType.CLOSE_SHORT}
    _SELL_SIGNAL_TYPES = {SignalType.SELL, SignalType.STRONG_SELL, SignalType.CLOSE_LONG}

    def __init__(self, service_container: ServiceContainer, event_bus: EventBus):
        """
        初始化交易引擎

        Args:
            service_container: 服务容器
            event_bus: 事件总线
        """
        self.service_container = service_container
        self.event_bus = event_bus
        import threading as _th; self._execute_lock=_th.RLock()

        # 当前状态
        self.current_symbol: Optional[str] = None
        self.current_kdata: Optional[pd.DataFrame] = None
        self.positions: Dict[str, Position] = {}
        self.cash_balance = None  # None=未设现金账本,不冒充无限已核验
        self.signals: List[TradingSignal] = []

        # 当前资产类型
        self.current_asset_type: AssetType = AssetType.STOCK_A

        # 配置参数（按资产类型）
        self.commission_rates = {
            AssetType.STOCK_A: 0.00025,     # A股佣金 万2.5 (core.cost_model)
            AssetType.STOCK_B: 0.0003,      # B股佣金费率
            AssetType.STOCK_H: 0.0003,      # H股佣金费率
            AssetType.STOCK_US: 0.001,       # 美股佣金费率
            AssetType.STOCK_HK: 0.001,       # 港股佣金费率
            AssetType.FUTURES: 0.0001,      # 期货佣金费率
            AssetType.CRYPTO: 0.001,        # 加密货币佣金费率
            AssetType.FOREX: 0.0001,       # 外汇佣金费率
            AssetType.BOND: 0.0002,        # 债券佣金费率
            AssetType.COMMODITY: 0.0001,   # 商品佣金费率
            AssetType.INDEX: 0.0003,       # 指数佣金费率
            AssetType.FUND: 0.0001,        # 基金佣金费率
            AssetType.OPTION: 0.001,        # 期权佣金费率
            AssetType.WARRANT: 0.001,       # 权证佣金费率
            AssetType.SECTOR: 0.0003,       # 板块佣金费率
            AssetType.INDUSTRY_SECTOR: 0.0003,  # 行业板块佣金费率
            AssetType.CONCEPT_SECTOR: 0.0003,  # 概念板块佣金费率
            AssetType.STYLE_SECTOR: 0.0003,    # 风格板块佣金费率
            AssetType.THEME_SECTOR: 0.0003,    # 主题板块佣金费率
            AssetType.MACRO: 0.0003,           # 宏观经济佣金费率
        }

        self.min_commissions = {
            AssetType.STOCK_A: 5.0,         # A股最小佣金
            AssetType.STOCK_B: 5.0,         # B股最小佣金
            AssetType.STOCK_H: 5.0,         # H股最小佣金
            AssetType.STOCK_US: 1.0,         # 美股最小佣金
            AssetType.STOCK_HK: 1.0,         # 港股最小佣金
            AssetType.FUTURES: 2.0,         # 期货最小佣金
            AssetType.CRYPTO: 1.0,          # 加密货币最小佣金
            AssetType.FOREX: 1.0,           # 外汇最小佣金
            AssetType.BOND: 2.0,             # 债券最小佣金
            AssetType.COMMODITY: 2.0,        # 商品最小佣金
            AssetType.INDEX: 5.0,           # 指数最小佣金
            AssetType.FUND: 1.0,            # 基金最小佣金
            AssetType.OPTION: 1.0,           # 期权最小佣金
            AssetType.WARRANT: 1.0,          # 权证最小佣金
            AssetType.SECTOR: 5.0,           # 板块最小佣金
            AssetType.INDUSTRY_SECTOR: 5.0,  # 行业板块最小佣金
            AssetType.CONCEPT_SECTOR: 5.0,  # 概念板块最小佣金
            AssetType.STYLE_SECTOR: 5.0,    # 风格板块最小佣金
            AssetType.THEME_SECTOR: 5.0,    # 主题板块最小佣金
            AssetType.MACRO: 5.0,           # 宏观经济最小佣金
        }

        self.stamp_tax_rates = {
            AssetType.STOCK_A: 0.0005,      # A股印花税 0.05%卖出 (2023-08减半)
            AssetType.STOCK_B: 0.001,       # B股印花税率
            AssetType.STOCK_H: 0.001,       # H股印花税率
            AssetType.STOCK_US: 0.0,         # 美股印花税率
            AssetType.STOCK_HK: 0.001,       # 港股印花税率
            AssetType.FUTURES: 0.0,         # 期货印花税率
            AssetType.CRYPTO: 0.0,          # 加密货币印花税率
            AssetType.FOREX: 0.0,           # 外汇印花税率
            AssetType.BOND: 0.0,             # 债券印花税率
            AssetType.COMMODITY: 0.0,        # 商品印花税率
            AssetType.INDEX: 0.0,           # 指数印花税率
            AssetType.FUND: 0.0,             # 基金印花税率
            AssetType.OPTION: 0.0,           # 期权印花税率
            AssetType.WARRANT: 0.0,          # 权证印花税率
            AssetType.SECTOR: 0.0,          # 板块印花税率
            AssetType.INDUSTRY_SECTOR: 0.0,  # 行业板块印花税率
            AssetType.CONCEPT_SECTOR: 0.0,  # 概念板块印花税率
            AssetType.STYLE_SECTOR: 0.0,    # 风格板块印花税率
            AssetType.THEME_SECTOR: 0.0,    # 主题板块印花税率
            AssetType.MACRO: 0.0,           # 宏观经济印花税率
        }

        # 风险控制参数（按资产类型）
        self.max_single_positions = {
            AssetType.STOCK_A: 100000,     # A股单个股票最大仓位
            AssetType.STOCK_B: 100000,     # B股单个股票最大仓位
            AssetType.STOCK_H: 100000,     # H股单个股票最大仓位
            AssetType.STOCK_US: 50000,      # 美股单个股票最大仓位
            AssetType.STOCK_HK: 50000,      # 港股单个股票最大仓位
            AssetType.FUTURES: 500000,    # 期货单个合约最大仓位
            AssetType.CRYPTO: 10000,      # 加密货币单个币种最大仓位
            AssetType.FOREX: 100000,      # 外汇单个币种最大仓位
            AssetType.BOND: 500000,       # 债券单个债券最大仓位
            AssetType.COMMODITY: 500000,  # 商品单个合约最大仓位
            AssetType.INDEX: 100000,      # 指数单个指数最大仓位
            AssetType.FUND: 100000,       # 基金单个基金最大仓位
            AssetType.OPTION: 50000,      # 期权单个合约最大仓位
            AssetType.WARRANT: 50000,      # 权证单个权证最大仓位
            AssetType.SECTOR: 200000,     # 板块单个板块最大仓位
            AssetType.INDUSTRY_SECTOR: 200000,  # 行业板块单个板块最大仓位
            AssetType.CONCEPT_SECTOR: 200000,  # 概念板块单个板块最大仓位
            AssetType.STYLE_SECTOR: 200000,    # 风格板块单个板块最大仓位
            AssetType.THEME_SECTOR: 200000,    # 主题板块单个板块最大仓位
            AssetType.MACRO: 500000,           # 宏观经济单个指标最大仓位
        }

        # 最小交易单位（按资产类型）
        self.min_trade_units = {
            AssetType.STOCK_A: 100,         # A股最小交易单位（1手=100股）
            AssetType.STOCK_B: 100,         # B股最小交易单位
            AssetType.STOCK_H: 100,         # H股最小交易单位
            AssetType.STOCK_US: 1,          # 美股最小交易单位
            AssetType.STOCK_HK: 100,        # 港股最小交易单位
            AssetType.FUTURES: 1,          # 期货最小交易单位（1手）
            AssetType.CRYPTO: 0.001,       # 加密货币最小交易单位
            AssetType.FOREX: 1000,         # 外汇最小交易单位
            AssetType.BOND: 1000,          # 债券最小交易单位
            AssetType.COMMODITY: 1,        # 商品最小交易单位
            AssetType.INDEX: 1,            # 指数最小交易单位
            AssetType.FUND: 100,           # 基金最小交易单位
            AssetType.OPTION: 1,           # 期权最小交易单位
            AssetType.WARRANT: 100,        # 权证最小交易单位
            AssetType.SECTOR: 100,         # 板块最小交易单位
            AssetType.INDUSTRY_SECTOR: 100,  # 行业板块最小交易单位
            AssetType.CONCEPT_SECTOR: 100,  # 概念板块最小交易单位
            AssetType.STYLE_SECTOR: 100,    # 风格板块最小交易单位
            AssetType.THEME_SECTOR: 100,    # 主题板块最小交易单位
            AssetType.MACRO: 1,            # 宏观经济最小交易单位
        }

        # 默认配置（向后兼容）
        self.commission_rate = 0.00025  # 佣金费率 万2.5
        self.min_commission = 5.0       # 最小佣金
        self.stamp_tax_rate = 0.0005    # 印花税率 0.05% (卖出)

        # 风险控制参数
        self.max_position_size = 1000000  # 最大仓位
        self.max_single_position = 100000  # 单个股票最大仓位

        logger.info("交易引擎初始化完成")

    def set_symbol(self, symbol: str):
        """
        设置当前交易标的

        Args:
            symbol: 标的代码
        """
        try:
            self.current_symbol = symbol
            self.current_kdata = None
            logger.info(f"设置当前交易标的: {symbol}")

        except Exception as e:
            logger.error(f"设置交易标的失败: {e}")
            raise

    def set_asset_type(self, asset_type: AssetType):
        """
        设置当前资产类型

        Args:
            asset_type: 资产类型
        """
        try:
            if not isinstance(asset_type, AssetType):
                raise ValueError(f"asset_type须AssetType枚举拒绝字符串毒化状态: {asset_type!r}")
            self.current_asset_type = asset_type
            logger.info(f"设置当前资产类型: {asset_type.value}")

        except Exception as e:
            logger.error(f"设置资产类型失败: {e}")
            raise

    def load_kdata(self, symbol: str = None, period: str = 'D', count: int = 365) -> pd.DataFrame:
        """
        加载K线数据

        Args:
            symbol: 标的代码，如果为None则使用当前标的
            period: 周期
            count: 数据条数

        Returns:
            K线数据DataFrame
        """
        try:
            if getattr(self, '_disposed', False):
                self.last_kdata_error='disposed'; return pd.DataFrame()
            if symbol is None:
                symbol = self.current_symbol

            if not symbol:
                raise ValueError("未设置交易标的")

            # 从统一数据管理器获取数据
            from .services.unified_data_manager import get_unified_data_manager
            data_manager = get_unified_data_manager()

            if data_manager:
                kdata = data_manager.get_kdata(symbol, period, count)
                self.last_kdata_error = None if kdata is not None and len(kdata) else 'empty_kdata'
                if symbol == self.current_symbol:
                    self.current_kdata = kdata
                return kdata
            else:
                logger.error("无法获取统一数据管理器")
                self.last_kdata_error = 'data_manager_unavailable'
                return pd.DataFrame()

        except Exception as e:
            logger.error(f"加载K线数据失败: {e}")
            self.last_kdata_error = str(e)
            return pd.DataFrame()

    def add_signal(self, signal: TradingSignal):
        """
        添加交易信号

        Args:
            signal: 交易信号
        """
        try:
            if getattr(self, '_disposed', False):
                logger.warning("交易引擎已cleanup拒绝add_signal复活"); return False
            # 验证信号
            if not self._validate_signal(signal):
                logger.warning(f"信号验证失败: {signal}")
                return False

            if not isinstance(getattr(signal,'signal_type',None), SignalType):
                logger.warning(f"信号类型无效拒绝入列: {getattr(signal,'signal_type',None)!r}")
                return False
            _label = f"添加交易信号: {signal.symbol} {signal.signal_type.value}"
            from .events import SignalGeneratedEvent
            _md = signal.metadata if isinstance(signal.metadata, dict) else {}
            _receipt = self.event_bus.publish(SignalGeneratedEvent(
                strategy_id=str(_md.get('strategy_id') or ''),
                strategy_name=str(_md.get('strategy_name') or ''),
                signals=[{'symbol': signal.symbol,
                          'signal_type': signal.signal_type.value,
                          'price': signal.price, 'volume': signal.volume,
                          'confidence': signal.confidence,
                          'timestamp': signal.timestamp.isoformat() if signal.timestamp else None}],
                symbol=signal.symbol))
            from .bool_parsing import receipt_delivered
            if not receipt_delivered(_receipt):
                self.last_signal_error = 'signal_event_not_delivered'
                logger.warning(f"信号事件无人接收拒绝假成功: {signal.symbol} receipt={_receipt!r}")
                return False
            self.signals.append(__import__('copy').deepcopy(signal))
            if len(self.signals) > 10000:
                del self.signals[:-10000]
            logger.info(_label)
            return True

        except Exception as e:
            logger.error(f"添加交易信号失败: {e}")
            return False

    @staticmethod
    def _symbol_key(symbol):
        """持仓统一键:canonical_key + A股裸码补市场。

        600000/600000.SH/SH600000 同键合并;000001.SH(错市场)
        与 000001(SZ) 不同键不合并;非A股按 canonical_key。
        无效身份返回 None。
        """
        from core.symbol_identity import canonical_key as _ck, \
            a_share_market_code as _amc
        _k = _ck(symbol)
        if _k is None:
            return None
        if '.' not in _k:
            _mkt, _code = _amc(symbol)
            if _mkt:
                return f'{_code}.{_mkt}'
        return _k

    def _resolve_position(self, symbol, prefer=None):
        """按统一键找持仓,合并存量别名拆仓(同方向/空仓)。

        返回 (key, position) 或 (None, None)。多空并存的拆仓
        不强行净额合并,返回多头键(卖出/平多口径),风控聚合
        另行全量求和。
        """
        _target = self._symbol_key(symbol)
        if _target is None:
            return None, None
        _matches = [k for k in list(self.positions)
                    if self._symbol_key(k) == _target]
        if not _matches:
            return None, None
        if len(_matches) == 1:
            _k = _matches[0]
            if _k != _target:
                self.positions[_target] = self.positions.pop(_k)
                self.positions[_target].symbol = _target
                _k = _target
            return _k, self.positions[_k]
        _types = {self.positions[k].position_type for k in _matches
                  if self.positions[k].quantity}
        if len(_types) > 1:
            for _want in (prefer, PositionType.LONG):
                if _want is None:
                    continue
                for k in _matches:
                    if self.positions[k].position_type == _want:
                        return k, self.positions[k]
            return _matches[0], self.positions[_matches[0]]
        _base_key = _target if _target in _matches else _matches[0]
        _base = self.positions[_base_key]
        for k in _matches:
            if k == _base_key:
                continue
            _p = self.positions.pop(k)
            _total = _base.quantity + _p.quantity
            if _total:
                _base.avg_price = (
                    _base.avg_price * _base.quantity
                    + _p.avg_price * _p.quantity) / _total
            _base.quantity = _total
            _base.realized_pnl += _p.realized_pnl
            if _p.quantity and _p.current_price:
                _base.current_price = _p.current_price
            if _base.quantity and _base.position_type == PositionType.EMPTY:
                _base.position_type = _p.position_type
        if _base_key != _target:
            self.positions[_target] = self.positions.pop(_base_key)
            _base = self.positions[_target]
        _base.symbol = _target
        if _base.current_price:
            _base.update_price(_base.current_price)
        return _target, _base

    def execute_signal(self, signal: TradingSignal) -> bool:
        # 幂等/账户绑定 check-then-act 须串行,防并发双执行跨账户串账
        _lock=getattr(self,'_execute_lock',None)
        if _lock is None:
            import threading as _th; _lock=_th.RLock(); self._execute_lock=_lock
        with _lock:
            return self._execute_signal_locked(signal)

    def _execute_signal_locked(self, signal: TradingSignal) -> bool:
        if getattr(signal, 'signal_type', None) in (SignalType.HOLD, SignalType.NEUTRAL):
            return not getattr(self, '_disposed', False)  # 无操作不绑账户不消费幂等键
        _md = getattr(signal,'metadata',None)
        if _md is None:
            _md = {}
        if not isinstance(_md, dict):
            self.last_signal_error='invalid_metadata'; return False
        # account_id/owner_id/user_id 全互核:任一出现须非空且
        # 全部一致,冲突/空拒绝,不得取首个别名串账户
        _acct_vals = []
        for _k in ('account_id', 'owner_id', 'user_id'):
            if _k in _md:
                _acct_vals.append(_md.get(_k))
            if hasattr(signal, _k):
                _acct_vals.append(getattr(signal, _k))
        _acct = None
        if _acct_vals:
            _norm = []
            for _v in _acct_vals:
                if isinstance(_v, bool) or _v is None \
                        or not isinstance(_v, (str, int)) \
                        or not str(_v).strip():
                    self.last_signal_error='account_alias_empty'
                    return False
                _norm.append(str(_v).strip())
            if len(set(_norm)) != 1:
                self.last_signal_error='account_alias_conflict'
                return False
            _acct = _norm[0]
        _asset = getattr(signal,'asset_type',None) or getattr(self,'current_asset_type',None)
        _bound_acct = getattr(self,'_bound_account_id',None)
        _bound_asset = getattr(self,'_bound_asset_type',None)
        if _acct is not None and _bound_acct is not None and str(_acct)!=str(_bound_acct):
            self.last_signal_error='account_mismatch'; return False
        if _asset is not None and _bound_asset is not None and _asset!=_bound_asset:
            self.last_signal_error='asset_type_mismatch'; return False
        _cid = _md.get('client_order_id') if isinstance(_md,dict) else None
        _seen = getattr(self,'_executed_client_order_ids',None)
        if _seen is None:
            from collections import OrderedDict as _OD; _seen=_OD(); self._executed_client_order_ids=_seen
        if _cid is not None and str(_cid) in _seen:
            self.last_signal_error='duplicate_client_order_id'; return False
        _ok = self._execute_signal_inner(signal)
        if _ok:
            if _acct is not None: self._bound_account_id=_acct
            if _asset is not None: self._bound_asset_type=_asset
            if _cid is not None:
                _seen[str(_cid)]=True
                while len(_seen)>10000: _seen.popitem(last=False)
        return _ok

    def _execute_signal_inner(self, signal: TradingSignal) -> bool:
        """
        执行交易信号

        Args:
            signal: 交易信号

        Returns:
            是否执行成功
        """
        try:
            if getattr(self, '_disposed', False):
                return False
            if signal.signal_type in (SignalType.HOLD,SignalType.NEUTRAL):
                return True  # 无操作信号 volume=0 合法, 不走交易校验/风控
            if not self._validate_signal(signal):
                logger.warning(f"信号校验未通过: {signal}")
                return False
            # 风险检查 (closing signals are never risk-blocked)
            _closing = signal.signal_type in (SignalType.CLOSE_LONG,
                                              SignalType.CLOSE_SHORT)
            if not _closing and not self._risk_check(signal):
                logger.warning(f"风险检查未通过: {signal}")
                return False

            # 执行交易
            if signal.signal_type == SignalType.BUY:
                return self._execute_buy(signal)
            elif signal.signal_type == SignalType.SELL:
                return self._execute_sell(signal)
            elif signal.signal_type == SignalType.STRONG_BUY:
                return self._execute_buy(signal)
            elif signal.signal_type == SignalType.STRONG_SELL:
                return self._execute_sell(signal)
            elif signal.signal_type == SignalType.CLOSE_LONG:
                _ck, _cpos = self._resolve_position(signal.symbol)
                if _cpos is None:
                    logger.warning(f"无持仓，无法平多: {signal.symbol}")
                    return False
                if _cpos.position_type != PositionType.LONG:
                    logger.warning(
                        f"持仓方向不匹配，无法平多: {signal.symbol} "
                        f"当前{_cpos.position_type.value}"
                    )
                    return False
                return self._execute_sell(signal)
            elif signal.signal_type == SignalType.CLOSE_SHORT:
                _ck, _cpos = self._resolve_position(signal.symbol)
                if _cpos is None:
                    logger.warning(f"无持仓，无法平空: {signal.symbol}")
                    return False
                if _cpos.position_type != PositionType.SHORT:
                    # 多空拆仓并存时 _resolve 返回多头,须再找空头键
                    _short = next(
                        (p for k, p in self.positions.items()
                         if self._symbol_key(k) == self._symbol_key(signal.symbol)
                         and p.position_type == PositionType.SHORT), None)
                    if _short is None:
                        logger.warning(
                            f"持仓方向不匹配，无法平空: {signal.symbol} "
                            f"当前{_cpos.position_type.value}"
                        )
                        return False
                return self._execute_buy(signal)
            else:
                logger.warning(f"未知信号类型拒绝假成功: {signal.signal_type}")
                self.last_signal_error = f'unknown_signal_type:{signal.signal_type}'
                return False

        except Exception as e:
            logger.error(f"执行交易信号失败: {e}")
            return False

    def _execute_buy(self, signal: TradingSignal) -> bool:
        """执行买入信号"""
        try:
            symbol = signal.symbol
            price = signal.price
            volume = signal.volume
            asset_type = signal.asset_type if signal.asset_type else self.current_asset_type

            # 计算交易成本
            cost = self._calculate_cost(price, volume, is_buy=True, asset_type=asset_type)
            total_cost = price * volume + cost
            _key, _existing = self._resolve_position(
                symbol,
                prefer=PositionType.SHORT
                if signal.signal_type == SignalType.CLOSE_SHORT else None)
            if _key is None:
                _key = self._symbol_key(symbol)
                if _key is None:
                    logger.warning(f"标的身份无效拒绝买入: {symbol!r}")
                    return False
            _cover_qty = min(volume, _existing.quantity) if _existing is not None and _existing.position_type==PositionType.SHORT else 0
            if self.cash_balance is not None and total_cost > self.cash_balance: return False

            # 更新仓位(统一键,裸码/后缀不拆仓)
            if _existing is not None:
                position = _existing
                if position.position_type == PositionType.LONG:
                    # 加仓
                    new_quantity = position.quantity + volume
                    new_avg_price = ((position.avg_price * position.quantity) +
                                     (price * volume)) / new_quantity
                    position.quantity = new_quantity
                    position.avg_price = new_avg_price
                elif position.position_type == PositionType.SHORT:
                    # Cover first (realize short PnL), residual opens long;
                    # old code flipped the whole position regardless of qty.
                    cover = min(volume, position.quantity)
                    position.realized_pnl += (
                        (position.avg_price - price) * cover - cost)
                    residual = volume - cover
                    if residual > 0:
                        position.position_type = PositionType.LONG
                        position.quantity = residual
                        position.avg_price = price
                    elif cover >= position.quantity:
                        position.position_type = PositionType.EMPTY
                        position.quantity = 0
                    else:
                        position.quantity -= cover
                else:  # EMPTY
                    position.position_type = PositionType.LONG
                    position.quantity = volume
                    position.avg_price = price
            else:
                # 新开仓
                self.positions[_key] = Position(
                    symbol=_key,
                    position_type=PositionType.LONG,
                    quantity=volume,
                    avg_price=price,
                    current_price=price
                )
                position = self.positions[_key]

            if self.cash_balance is not None: self.cash_balance -= total_cost
            position.update_price(price)
            self._publish_trade_executed_event(signal, "buy", volume, price)

            logger.info(f"执行买入: {symbol} {volume}@{price}")
            return True

        except Exception as e:
            logger.error(f"执行买入失败: {e}")
            return False

    def _execute_sell(self, signal: TradingSignal) -> bool:
        """执行卖出信号"""
        try:
            symbol = signal.symbol
            price = signal.price
            volume = signal.volume
            asset_type = signal.asset_type if signal.asset_type else self.current_asset_type

            _key, position = self._resolve_position(symbol)
            if position is None:
                logger.warning(f"无持仓，无法卖出: {symbol}")
                return False
            if position.position_type == PositionType.SHORT:
                logger.warning('普通SELL不得当cover,须CLOSE_SHORT'); return False
            if position.quantity < volume:
                logger.warning(f"持仓不足，无法卖出: {symbol} 持仓{position.quantity} 卖出{volume}")
                return False

            # 计算交易成本
            cost = self._calculate_cost(price, volume, is_buy=False, asset_type=asset_type)

            # 计算已实现盈亏
            if position.position_type == PositionType.SHORT:
                realized_pnl = (position.avg_price - price) * volume - cost
            else:
                realized_pnl = (price - position.avg_price) * volume - cost
            position.realized_pnl += realized_pnl

            # 更新仓位
            position.quantity -= volume
            if position.quantity == 0:
                position.position_type = PositionType.EMPTY
            position.update_price(price)
            if self.cash_balance is not None: self.cash_balance += price*volume-cost

            # 发布交易执行事件
            self._publish_trade_executed_event(signal, "sell", volume, price, realized_pnl)

            logger.info(f"执行卖出: {symbol} {volume}@{price} 盈亏:{realized_pnl:.2f}")
            return True

        except Exception as e:
            logger.error(f"执行卖出失败: {e}")
            return False

    def _calculate_cost(self, price: float, volume: int, is_buy: bool, asset_type: AssetType = None) -> float:
        """计算交易成本（支持资产类型）"""
        # 使用当前资产类型或指定的资产类型
        if asset_type is None:
            asset_type = self.current_asset_type
        else:
            asset_type = asset_type

        # 获取资产类型的配置
        commission_rate = self.commission_rates.get(asset_type, self.commission_rate)
        min_commission = self.min_commissions.get(asset_type, self.min_commission)
        stamp_tax_rate = self.stamp_tax_rates.get(asset_type, self.stamp_tax_rate)

        value = price * volume
        if value <= 0:
            return 0.0  # non-trade pays nothing, not even min commission
        commission = max(value * commission_rate, min_commission)
        stamp_tax = 0.0
        if not is_buy:
            stamp_tax = value * stamp_tax_rate
        # A-share transfer fee 过户费万0.1, both sides (was omitted)
        transfer_fee = value * 0.00001 if asset_type == AssetType.STOCK_A else 0.0
        return commission + stamp_tax + transfer_fee

    def _validate_signal(self, signal: TradingSignal) -> bool:
        """验证交易信号（支持资产类型）"""
        import math
        if not signal.symbol:
            return False
        if isinstance(signal.price, bool) or not isinstance(signal.price,(int,float)) or not math.isfinite(signal.price) or signal.price <= 0:
            return False
        if isinstance(signal.volume, bool) or not isinstance(signal.volume,(int,float)) or not math.isfinite(signal.volume) or signal.volume <= 0:
            return False
        _conf = getattr(signal, 'confidence', None)
        if _conf is not None and (isinstance(_conf,bool) or not isinstance(_conf,(int,float)) or not math.isfinite(_conf) or not (0 <= _conf <= 1)):
            return False
        _ts = getattr(signal, 'timestamp', None)
        if _ts is not None:
            try:
                from datetime import datetime as _dt
                _now = _dt.now(_ts.tzinfo) if getattr(_ts,'tzinfo',None) else _dt.now()
                _age = (_now - _ts).total_seconds()
                if _age < -60 or _age > 4 * 86400:
                    return False  # 未来/陈旧>4天信号拒绝
            except Exception:
                return False

        # 验证最小交易单位;构造后篡改字符串asset_type不得回退默认(iter178)
        if not isinstance(getattr(signal,'asset_type',None), AssetType):
            return False
        asset_type = signal.asset_type
        min_trade_unit = self.min_trade_units.get(asset_type, 1)
        
        _pos = self._resolve_position(
            signal.symbol,
            prefer=PositionType.SHORT
            if signal.signal_type == SignalType.CLOSE_SHORT else None)[1]
        _closing_odd = (_pos is not None and signal.volume <= _pos.quantity and (
            (_pos.position_type==PositionType.LONG and signal.signal_type in (SignalType.SELL,SignalType.STRONG_SELL,SignalType.CLOSE_LONG)) or
            (_pos.position_type==PositionType.SHORT and signal.signal_type in (SignalType.BUY,SignalType.STRONG_BUY,SignalType.CLOSE_SHORT))))
        if not _closing_odd and signal.volume % min_trade_unit != 0:
            logger.warning(f"交易数量不符合最小交易单位: {signal.volume}，最小单位: {min_trade_unit} ({asset_type.value})")
            return False

        return True

    def _risk_check(self, signal: TradingSignal) -> bool:
        """风险检查（支持资产类型）"""
        asset_type = signal.asset_type if signal.asset_type else self.current_asset_type

        # 获取资产类型的最大仓位限制
        max_single_position = self.max_single_positions.get(asset_type, self.max_single_position)

        # 检查单个股票仓位限制(新标的首次买入同样受限,不只查存量;
        # 别名拆仓按统一键聚合,裸码/后缀不得绕单股限额)
        if signal.signal_type in self._BUY_SIGNAL_TYPES:
            _target = self._symbol_key(signal.symbol)
            _existing_qty = sum(
                pos.quantity for k, pos in self.positions.items()
                if _target is not None
                and self._symbol_key(k) == _target)
            new_value = (_existing_qty + signal.volume) * signal.price
            if new_value > max_single_position:
                logger.warning(f"超过单个{asset_type.value}最大仓位限制: {new_value}")
                return False

        import math as _m
        if any(isinstance(pos.market_value,bool) or not isinstance(pos.market_value,(int,float)) or not _m.isfinite(pos.market_value) for pos in self.positions.values()):
            logger.warning("持仓市值非有限,敞口未知拒绝开仓")
            return False
        # 总敞口(gross):空头不得抵消多头敞口上限
        total_value = sum(abs(pos.market_value) for pos in self.positions.values())
        if signal.signal_type in self._BUY_SIGNAL_TYPES:
            new_total = total_value + signal.volume * signal.price
            if new_total > self.max_position_size:
                logger.warning(f"超过总仓位限制: {new_total}")
                return False

        return True

    def _publish_trade_executed_event(self, signal: TradingSignal, action: str,
                                       volume: int, price: float, realized_pnl: float = 0.0) -> bool:
        """发布交易执行事件;回执未送达标 degraded 待对账,不假报成功。"""
        try:
            asset_type = signal.asset_type if signal.asset_type else self.current_asset_type
            event = TradeExecutedEvent(trade_record={
                'symbol': signal.symbol, 'action': action, 'quantity': volume,
                'price': price,
                'commission': self._calculate_cost(price, volume, is_buy=(action == "buy"), asset_type=asset_type),
                'realized_pnl': realized_pnl,
                'timestamp': datetime.now().isoformat(),
                'signal_id': str(signal.timestamp.timestamp()) if signal.timestamp else None})
            _receipt = self.event_bus.publish(event)
            from .bool_parsing import receipt_delivered
            _ok = receipt_delivered(_receipt)
            self.last_trade_event_delivered = _ok
            if not _ok:
                self.last_trade_event_error = f'trade_event_not_delivered:{_receipt!r}'
                logger.warning(f"交易执行事件无人接收(已本地记账,待对账): {signal.symbol} {action}")
            return _ok
        except Exception as e:
            self.last_trade_event_delivered = False
            self.last_trade_event_error = str(e)
            logger.warning(f"发布交易执行事件失败(已本地记账,待对账): {e}")
            return False

    def _publish_position_updated_event(self, symbol: str, position: Position):
        """发布仓位更新事件"""
        try:
            event = PositionUpdatedEvent(
                portfolio={'symbol': symbol,
                           'position_type': position.position_type.name,
                           'quantity': position.quantity,
                           'avg_price': position.avg_price,
                           'current_price': position.current_price,
                           'unrealized_pnl': position.unrealized_pnl,
                           'realized_pnl': position.realized_pnl},
                updated_positions=[symbol])
            _receipt = self.event_bus.publish(event)
            from .bool_parsing import receipt_delivered
            if not receipt_delivered(_receipt):
                self.last_position_event_error = f'position_event_not_delivered:{_receipt!r}'
                logger.warning(f"仓位更新事件无人接收: {symbol}")
            logger.debug(f"发布仓位更新事件: {symbol} {position.position_type.name} {position.quantity}")
        except Exception as e:
            logger.warning(f"发布仓位更新事件失败: {e}")

    def update_positions(self, prices: Dict[str, float]):
        """
        更新持仓价格

        Args:
            prices: 股票代码到价格的映射
        """
        import math as _m
        if not isinstance(prices, dict):
            # 非dict(None/list/str)不得抛TypeError或按字符串包含误判
            self.last_update_prices_error = \
                f'invalid_prices_type:{type(prices).__name__}'
            self.last_update_prices_failed = [
                sym for sym, pos in self.positions.items() if pos.quantity]
            self.last_update_prices_missing = list(
                self.last_update_prices_failed)
            logger.warning(
                f"update_positions prices须dict: {type(prices).__name__}")
            return False
        self.last_update_prices_error = None
        _failed = []
        # 价格表按统一键归一:裸码/后缀同价合并,同股别名价格
        # 冲突标记失败不取一侧冒充最新价
        _price_by_key = {}
        _conflict_keys = set()
        for _sym, _p in prices.items():
            _k = self._symbol_key(_sym)
            if _k is None:
                continue
            if _k in _price_by_key and _price_by_key[_k] != _p:
                _conflict_keys.add(_k)
            else:
                _price_by_key[_k] = _p
        _missing = []
        for symbol, position in list(self.positions.items()):
            _k = self._symbol_key(symbol)
            if _k is None or _k not in _price_by_key:
                if position.quantity:
                    _missing.append(symbol)
                continue
            if _k in _conflict_keys:
                _failed.append(symbol)
                continue
            _p = _price_by_key[_k]
            if isinstance(_p,bool) or not isinstance(_p,(int,float)) or not _m.isfinite(_p) or _p <= 0:
                _failed.append(symbol); continue
            try:
                position.update_price(_p)
            except Exception as e:
                _failed.append(symbol); logger.error(f"更新持仓价格失败 {symbol}: {e}")
        self.last_update_prices_failed = _failed
        self.last_update_prices_missing = _missing
        if _missing:
            logger.warning(f"持仓缺失最新价(陈旧价未更新): {_missing}")
        return not _failed and not _missing

    def get_position(self, symbol: str) -> Optional[Position]:
        """
        获取持仓信息

        Args:
            symbol: 股票代码

        Returns:
            持仓信息，如果没有持仓则返回None
        """
        _p = self._resolve_position(symbol)[1]
        return __import__('copy').deepcopy(_p) if _p is not None else None

    def get_all_positions(self) -> Dict[str, Position]:
        """获取所有持仓(深副本)"""
        return __import__('copy').deepcopy(self.positions)

    def get_portfolio_value(self):
        """组合总市值;任一有仓无价返None未评估(iter178)"""
        _vals=[pos.market_value for pos in self.positions.values()]
        if any(v is None for v in _vals):
            return None
        return sum(_vals)

    def get_total_pnl(self):
        """获取总盈亏;任一有仓无价/成本未知返None未评估(iter209)。

        与 get_portfolio_value 口径一致:无价持仓不得按0浮盈汇总
        冒充已评估总盈亏。
        """
        import math as _m
        for pos in self.positions.values():
            if pos.quantity:
                if (isinstance(pos.current_price, bool)
                        or not isinstance(pos.current_price, (int, float))
                        or not _m.isfinite(pos.current_price)
                        or pos.current_price <= 0
                        or isinstance(pos.avg_price, bool)
                        or not isinstance(pos.avg_price, (int, float))
                        or not _m.isfinite(pos.avg_price)
                        or pos.avg_price <= 0):
                    return None
            for _v in (pos.unrealized_pnl, pos.realized_pnl):
                if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                        or not _m.isfinite(_v):
                    return None
        return sum(pos.unrealized_pnl + pos.realized_pnl
                   for pos in self.positions.values())

    def clear_positions(self):
        """清空所有持仓;幂等键与账户绑定保留墓碑,防清仓后同ID换账户重放。"""
        self.positions.clear()
        logger.info("清空所有持仓(幂等/绑定墓碑保留)")

    def get_signals(self, symbol: str = None, limit: int = 100) -> List[TradingSignal]:
        """
        获取交易信号

        Args:
            symbol: 股票代码，如果为None则返回所有信号
            limit: 返回信号数量限制

        Returns:
            交易信号列表
        """
        # None=全部;空/空白/非字符串 symbol 拒绝,不得扩大为全部信号
        if symbol is not None and (not isinstance(symbol, str)
                                   or not symbol.strip()):
            logger.warning(f"get_signals symbol无效拒绝扩大作用域: {symbol!r}")
            return []
        signals = self.signals

        if symbol is not None:
            signals = [s for s in signals if s.symbol == symbol.strip()]

        # 按时间倒序排列
        signals = sorted(signals, key=lambda x: x.timestamp, reverse=True)

        return __import__('copy').deepcopy(signals[:limit]) if isinstance(limit,int) and not isinstance(limit,bool) and limit > 0 else []

    def cleanup(self):
        """清理资源;终态后拒绝复活。"""
        try:
            self._disposed = True
            self.positions.clear()
            self.signals.clear()
            logger.info("交易引擎资源清理完成")

        except Exception as e:
            logger.error(f"交易引擎清理失败: {e}")

# 全局交易引擎实例
_global_engine = None

def get_trading_engine() -> Optional[TradingEngine]:
    """获取全局交易引擎实例"""
    global _global_engine
    return _global_engine

def initialize_trading_engine(service_container: ServiceContainer, event_bus: EventBus) -> TradingEngine:
    """初始化全局交易引擎"""
    global _global_engine
    if _global_engine is not None and getattr(_global_engine, '_disposed', False):
        _global_engine = None  # 已关停单例不得当新实例报初始化成功
    if _global_engine is None:
        _global_engine = TradingEngine(service_container, event_bus)
    elif _global_engine.service_container is not service_container or _global_engine.event_bus is not event_bus:
        raise RuntimeError('全局交易引擎已以不同container/bus初始化,拒绝静默复用旧引擎')
    return _global_engine

def cleanup_trading_engine():
    """清理全局交易引擎"""
    global _global_engine
    if _global_engine:
        _global_engine.cleanup()
        _global_engine = None
