"""
订单数据模型

定义订单相关的数据结构
"""

from datetime import datetime
from enum import Enum
from typing import Optional, Dict, Any, List
from dataclasses import dataclass, field
import math

from core.plugin_types import AssetType

# 内部台账/执行/对账键:只能由系统写入,调用方建单/改单/信号转换时一律剥离,
# 防预置 funds_reserved_verified 绕冻结、伪造 simulated/execution_boundary 等
INTERNAL_ORDER_METADATA_KEYS = frozenset({
    'reserved_amount', 'reserved_released', 'reserved_settled',
    'funds_reserved_verified', 'reserve_skipped', 'funds_settlement_pending',
    'simulated', 'execution_boundary', 'execution_label', 'exchange_order_id',
    'broker_cumulative_filled', 'fill_pending_reconcile', 'reconcile_pending',
    'reconciliation_required', '_submit_keys', 'submit_receipt_after_terminal',
    'last_unknown_ctp_status', 'last_unknown_xtp_status', 'cancel_requested',
    'persist_pending', 'trading_mode', 'live_mode', 'is_live', 'account_id',
    'modified_from_order_id',
})


def strip_internal_order_metadata(metadata):
    import copy as _copy
    return {k: _copy.deepcopy(v) for k, v in (metadata or {}).items()
            if k not in INTERNAL_ORDER_METADATA_KEYS}


class OrderType(Enum):
    """订单类型"""
    BUY = "buy"
    SELL = "sell"
    SHORT = "short"
    COVER = "cover"


class OrderStatus(Enum):
    """订单状态"""
    PENDING = "pending"
    SUBMITTED = "submitted"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    EXPIRED = "expired"
    FAILED = "failed"


VALID_TRANSITIONS = {
    OrderStatus.PENDING: {OrderStatus.SUBMITTED, OrderStatus.PARTIALLY_FILLED, OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.EXPIRED, OrderStatus.FAILED},  # 迭代121: 券商可跳过SUBMITTED直接回报成交,与仓储跳变规则对齐
    OrderStatus.SUBMITTED: {OrderStatus.PARTIALLY_FILLED, OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.EXPIRED, OrderStatus.FAILED},
    OrderStatus.PARTIALLY_FILLED: {OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.EXPIRED, OrderStatus.FAILED},
    OrderStatus.FILLED: set(),
    OrderStatus.CANCELLED: set(),
    OrderStatus.REJECTED: set(),
    OrderStatus.EXPIRED: set(),
    OrderStatus.FAILED: set(),
}


class OrderCategory(Enum):
    """订单类别"""
    MARKET = "market"
    LIMIT = "limit"
    STOP = "stop"
    STOP_LIMIT = "stop_limit"


@dataclass
class Order:
    """订单模型"""
    order_id: str
    strategy_id: str
    asset_type: AssetType
    stock_code: str
    order_type: OrderType
    order_category: OrderCategory
    order_price: float
    order_quantity: int
    order_status: OrderStatus
    create_time: datetime
    update_time: datetime
    execute_time: Optional[datetime] = None
    filled_quantity: int = 0
    filled_price: float = 0.0
    commission: float = 0.0
    error_message: Optional[str] = None
    error_code: Optional[str] = None  # R271: 风控拒绝错误码 (RISK_HALTED/DAILY_LOSS_LIMIT_EXCEEDED 等), 供 UI 展示拒绝原因
    stop_price: Optional[float] = None
    user_id: str = "system"
    account_id: str = "default"
    tags: List[str] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)
    # 批次4 幂等键: 同账户同 client_order_id 重试返回原订单不重复创建
    client_order_id: Optional[str] = None

    contract_multiplier: int = 1
    margin_ratio: float = 0.0
    strike_price: Optional[float] = None
    expiry_date: Optional[datetime] = None
    option_type: Optional[str] = None

    @property
    def remaining_quantity(self) -> int:
        """剩余数量"""
        return self.order_quantity - self.filled_quantity

    @property
    def fill_ratio(self) -> float:
        """成交比例"""
        if self.order_quantity == 0:
            return 0.0
        return self.filled_quantity / self.order_quantity

    @property
    def is_completed(self) -> bool:
        """是否已完成"""
        return self.order_status in [OrderStatus.FILLED, OrderStatus.CANCELLED, 
                                   OrderStatus.REJECTED, OrderStatus.EXPIRED, OrderStatus.FAILED]

    @property
    def is_active(self) -> bool:
        """是否活跃"""
        return self.order_status in [OrderStatus.PENDING, OrderStatus.SUBMITTED, 
                                   OrderStatus.PARTIALLY_FILLED]

    def can_transition_to(self, target_status: 'OrderStatus') -> bool:
        """检查是否可以从当前状态转换到目标状态"""
        if target_status not in VALID_TRANSITIONS:
            return False
        return target_status in VALID_TRANSITIONS.get(self.order_status, set())

    @property
    def total_value(self) -> float:
        """订单总价值"""
        return self.order_price * self.order_quantity

    @property
    def filled_value(self) -> float:
        """已成交价值"""
        return self.filled_price * self.filled_quantity

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'order_id': self.order_id,
            'strategy_id': self.strategy_id,
            'asset_type': self.asset_type.value,
            'stock_code': self.stock_code,
            'order_type': self.order_type.value,
            'order_category': self.order_category.value,
            'order_price': self.order_price,
            'order_quantity': self.order_quantity,
            'order_status': self.order_status.value,
            'create_time': self.create_time.isoformat(),
            'update_time': self.update_time.isoformat(),
            'execute_time': self.execute_time.isoformat() if self.execute_time else None,
            'filled_quantity': self.filled_quantity,
            'filled_price': self.filled_price,
            'commission': self.commission,
            'error_message': self.error_message,
            'error_code': self.error_code,
            'stop_price': self.stop_price,
            'user_id': self.user_id,
            'account_id': self.account_id,
            'tags': list(self.tags or []),
            'metadata': {**__import__('copy').deepcopy(self.metadata or {}),
                         **({'client_order_id': self.client_order_id}
                            if self.client_order_id else {})},
            'contract_multiplier': self.contract_multiplier,
            'margin_ratio': self.margin_ratio,
            'strike_price': self.strike_price,
            'expiry_date': self.expiry_date.isoformat() if self.expiry_date else None,
            'option_type': self.option_type
        }

    @staticmethod
    def _parse_metadata(metadata: Any) -> Dict[str, Any]:
        """解析metadata字段"""
        if metadata is None or metadata == "":
            return {}
        if isinstance(metadata, dict):
            return __import__('copy').deepcopy(metadata)
        if isinstance(metadata, str):
            import json
            parsed = json.loads(metadata)  # 坏JSON抛错,不静默丢路由信息
            if not isinstance(parsed, dict):
                raise ValueError("metadata须为dict")
            return parsed
        raise ValueError("metadata须为dict")

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'Order':
        """从字典创建:毒化数值/状态拒绝,不进活跃订单与风控"""
        def _fin(v, name, minimum=None):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"{name}非有限: {v!r}")
            if minimum is not None and v < minimum:
                raise ValueError(f"{name}低于下限: {v!r}")
            return v
        def _qty(v, name):
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ValueError(f"{name}须非负整数: {v!r}")
            return v
        _oq = _qty(data['order_quantity'], 'order_quantity')
        if _oq == 0:
            raise ValueError('order_quantity须为正')
        _fq = _qty(data.get('filled_quantity', 0), 'filled_quantity')
        if _fq > _oq:
            raise ValueError('filled_quantity超过order_quantity')
        _fin(data['order_price'], 'order_price', 0)
        _fin(data.get('filled_price', 0.0), 'filled_price', 0)
        _fin(data.get('commission', 0.0), 'commission', 0)
        for _k in ('stop_price','strike_price'):
            if data.get(_k) is not None:
                _fin(data[_k], _k, 0)
        _mr = _fin(data.get('margin_ratio', 0.0), 'margin_ratio', 0)
        if _mr > 1:
            raise ValueError('margin_ratio超过1')
        _st = str(data.get('order_status') or '')
        if _st == 'filled' and _fq != _oq:
            raise ValueError('filled状态成交量须等于委托量')
        if _st == 'partially_filled' and not (0 < _fq < _oq):
            raise ValueError('partially_filled成交量须介于0与委托量之间')
        if _st in ('pending','submitted','rejected') and _fq != 0:
            raise ValueError(f'{_st}状态成交量须为0')
        if _st in ('failed','expired') and _fq >= _oq:
            raise ValueError(f'{_st}满量成交状态不一致')
        if _st == 'cancelled' and _fq >= _oq:
            raise ValueError('cancelled满量成交状态不一致')
        if _fq > 0 and not (data.get('filled_price') or 0) > 0:
            raise ValueError('有成交量时filled_price须为正')
        if _st in ('filled','partially_filled') and not data['order_price'] > 0:
            raise ValueError('已成交订单order_price须为正')
        if data.get('create_time') and data.get('update_time'):
            if datetime.fromisoformat(data['update_time']) < datetime.fromisoformat(data['create_time']):
                raise ValueError('update_time早于create_time')
        if str(data.get('asset_type')) in ('futures','option','warrant','commodity'):
            # 衍生品缺乘数/保证金率静默默认1/0会改小冻结敞口口径,拒绝编造
            if data.get('contract_multiplier') is None or data.get('margin_ratio') is None:
                raise ValueError('衍生品订单缺contract_multiplier/margin_ratio,拒绝默认编造')
        _cm = data.get('contract_multiplier', 1)
        if isinstance(_cm, bool) or not isinstance(_cm, int) or _cm <= 0:
            raise ValueError('contract_multiplier须正整数')
        _tags = data.get('tags') or []
        if isinstance(_tags, str):
            # 落库为JSON字符串,回读须解析(此前直接拒绝致查单/对账全挂)
            import json as _json
            try:
                _tags = _json.loads(_tags)
            except Exception:
                raise ValueError('tags JSON解析失败')
        if not isinstance(_tags, list) or not all(isinstance(t, str) for t in _tags):
            raise ValueError('tags须字符串列表')
        for _k in ('order_id','strategy_id','stock_code'):
            if not isinstance(data.get(_k), str) or not data[_k].strip():
                raise ValueError(f'{_k}须非空字符串')
        if not str(data.get('account_id') or '').strip():
            raise ValueError('account_id缺失,拒绝编造default归属')
        if not str(data.get('asset_type') or '').strip():
            raise ValueError('asset_type缺失,拒绝编造stock_a')
        if not str(data.get('user_id') or '').strip():
            raise ValueError('user_id缺失,拒绝编造system归属')
        for _k in ('create_time','update_time','execute_time'):
            if data.get(_k):
                _dt = datetime.fromisoformat(data[_k])
                _age = ((datetime.now(_dt.tzinfo) if _dt.tzinfo else datetime.now()) - _dt).total_seconds()
                if _age < -60:
                    raise ValueError(f"{_k}在未来")
        return cls(
            order_id=data['order_id'],
            strategy_id=data['strategy_id'],
            asset_type=AssetType(data['asset_type']),
            stock_code=data['stock_code'],
            order_type=OrderType(data['order_type']),
            order_category=OrderCategory(data['order_category']),
            order_price=data['order_price'],
            order_quantity=data['order_quantity'],
            order_status=OrderStatus(data['order_status']),
            create_time=datetime.fromisoformat(data['create_time']),
            update_time=datetime.fromisoformat(data['update_time']),
            execute_time=datetime.fromisoformat(data['execute_time']) if data.get('execute_time') else None,
            filled_quantity=data.get('filled_quantity', 0),
            filled_price=data.get('filled_price', 0.0),
            commission=data.get('commission', 0.0),
            error_message=data.get('error_message'),
            error_code=data.get('error_code'),
            stop_price=data.get('stop_price'),
            user_id=data['user_id'],
            account_id=data['account_id'],
            tags=list(_tags),
            metadata=cls._parse_metadata(data.get('metadata', '{}')),
            client_order_id=(data.get('client_order_id')
                             or cls._parse_metadata(
                                 data.get('metadata', '{}')).get('client_order_id')),
            contract_multiplier=data.get('contract_multiplier', 1),
            margin_ratio=data.get('margin_ratio', 0.0),
            strike_price=data.get('strike_price'),
            expiry_date=datetime.fromisoformat(data['expiry_date']) if data.get('expiry_date') else None,
            option_type=data.get('option_type')
        )


@dataclass
class OrderRequest:
    """订单请求"""
    strategy_id: str
    asset_type: AssetType
    stock_code: str
    order_type: OrderType
    order_category: OrderCategory
    order_price: float
    order_quantity: int
    stop_price: Optional[float] = None
    user_id: str = "system"
    account_id: str = "default"
    tags: List[str] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)
    client_order_id: Optional[str] = None

    contract_multiplier: int = 1
    margin_ratio: float = 0.0
    strike_price: Optional[float] = None
    expiry_date: Optional[datetime] = None
    option_type: Optional[str] = None

    def validate(self) -> bool:
        """验证订单请求:NaN/Inf/bool不得穿透比较闸门"""
        if not isinstance(self.stock_code, str) or not self.stock_code.strip():
            return False
        if not isinstance(self.asset_type, AssetType) or not isinstance(self.order_type, OrderType) or not isinstance(self.order_category, OrderCategory):
            return False
        if isinstance(self.order_quantity, bool) or not isinstance(self.order_quantity, int) or self.order_quantity <= 0:
            return False
        if isinstance(self.order_price, bool) or not isinstance(self.order_price, (int, float)) or not math.isfinite(self.order_price) or self.order_price <= 0:
            return False
        if self.stop_price is not None and (isinstance(self.stop_price, bool) or not isinstance(self.stop_price, (int, float)) or not math.isfinite(self.stop_price) or self.stop_price <= 0):
            return False
        if self.order_category in (OrderCategory.STOP, OrderCategory.STOP_LIMIT) and self.stop_price is None:
            return False
        # 衍生品字段有限门:NaN乘数/保证金不得穿透冻结与敞口计算
        if isinstance(self.contract_multiplier, bool) or not isinstance(self.contract_multiplier, int) or self.contract_multiplier <= 0:  # 与Order.from_dict统一正整数
            return False
        if isinstance(self.margin_ratio, bool) or not isinstance(self.margin_ratio, (int, float)) or not math.isfinite(self.margin_ratio) or not (0 <= self.margin_ratio <= 1):
            return False
        if self.strike_price is not None and (isinstance(self.strike_price, bool) or not isinstance(self.strike_price, (int, float)) or not math.isfinite(self.strike_price) or self.strike_price <= 0):
            return False
        return True


@dataclass
class OrderFill:
    """订单成交记录"""
    fill_id: str
    order_id: str
    stock_code: str
    fill_price: float
    fill_quantity: int
    fill_time: datetime
    commission: float = 0.0

    @property
    def fill_value(self) -> float:
        """成交价值"""
        return self.fill_price * self.fill_quantity

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'fill_id': self.fill_id,
            'order_id': self.order_id,
            'stock_code': self.stock_code,
            'fill_price': self.fill_price,
            'fill_quantity': self.fill_quantity,
            'fill_time': self.fill_time.isoformat(),
            'commission': self.commission
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'OrderFill':
        import math
        fp=data['fill_price']; fq=data['fill_quantity']; comm=data.get('commission',0.0)
        if isinstance(fp,bool) or not isinstance(fp,(int,float)) or not math.isfinite(fp) or fp<=0: raise ValueError('fill_price非法')
        if isinstance(fq,bool) or not isinstance(fq,int) or fq<=0: raise ValueError('fill_quantity须正整数')
        if isinstance(comm,bool) or not isinstance(comm,(int,float)) or not math.isfinite(comm) or comm<0: raise ValueError('commission非法')
        ft=data['fill_time']; ft=datetime.fromisoformat(ft) if isinstance(ft,str) else ft
        if not isinstance(ft,datetime): raise ValueError('fill_time非法')
        try:
            if (datetime.now(ft.tzinfo)-ft).total_seconds() < -60: raise ValueError('fill_time未来')
        except TypeError:
            if (datetime.now()-ft.replace(tzinfo=None)).total_seconds() < -60: raise ValueError('fill_time未来')
        return cls(fill_id=data['fill_id'],order_id=data['order_id'],stock_code=data['stock_code'],
                   fill_price=float(fp),fill_quantity=fq,fill_time=ft,commission=float(comm))


@dataclass
class OrderQuery:
    """订单查询条件"""
    strategy_id: Optional[str] = None
    asset_type: Optional[AssetType] = None
    stock_code: Optional[str] = None
    order_type: Optional[OrderType] = None
    order_status: Optional[OrderStatus] = None
    # R255-P2: 多状态查询 (与 Order.is_active 三值定义对齐, order_status 单值仍兼容)
    order_statuses: Optional[List[OrderStatus]] = None
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    user_id: Optional[str] = None
    account_id: Optional[str] = None
    limit: int = 100
    offset: int = 0
    sort_by: str = "create_time"
    sort_order: str = "desc"
    updated_since: Optional[datetime] = None  # update_time>=,今日成交两阶段取数
