from core.performance import measure_performance as monitor_performance
from core.trading_engine import PositionType
from typing import TYPE_CHECKING, Dict, List
from loguru import logger

if TYPE_CHECKING:
    from core.strategy_extensions import Signal


class PositionManager:
    """仓位管理器（纯计算模块）

    设计特性：
    本模块是纯函数计算模块，不维护持久化持仓状态。所有仓位相关计算
    （如 calculate_exposure）依赖外部传入的持仓数据，自身无状态。

    数据流向：
    ┌──────────────────┐     ┌──────────────────┐     ┌──────────────────┐
    │  trading_engine   │────▶│   EventBus        │────▶│  account_manager │
    │  positions: Dict  │     │ 'position_updated'│     │  _positions: Dict│
    └──────────────────┘     └──────────────────┘     └──────────────────┘
                                      │
                                      │ (PositionManager 不订阅事件，
                                      │  由调用方负责传入最新持仓数据)
                                      ▼
    ┌──────────────────────────────────────────────────────────────────┐
    │  PositionManager (本模块)                                         │
    │  - calculate_exposure(positions: List) → 纯函数，数据由外部注入   │
    │  - _get_buy_num(signal) → 依赖外部设置的 self.account             │
    │  - 无 EventBus 订阅，无内部持仓状态                                │
    └──────────────────────────────────────────────────────────────────┘

    TECH_DEBT-001 同步机制说明：
    trading_engine._publish_position_updated_event() 发布 PositionUpdatedEvent；
    account_manager._setup_position_sync_handlers() 订阅 'position_updated' 事件。
    PositionManager 作为纯计算模块，不直接订阅事件——调用方（如 TradeOrchestrator、
    risk_manager 等）负责在调用前确保传入的持仓数据已是最新状态。

    如需 PositionManager 感知持仓变更，应在调用方层面处理：
    ```python
    # 推荐：调用方订阅事件并在调用时传入最新数据
    event_bus.subscribe(PositionUpdatedEvent, lambda e: update_local_cache(e))
    # 然后在计算时使用缓存数据
    exposure = position_manager.calculate_exposure(latest_positions)
    ```
    """

    def __init__(self, account=None):
        self.account = account
        self.lot_size = 100
        self.commission_rate = 0.001
        self.position_limit = 0
        logger.info("仓位管理器初始化完成")

    def set_account(self, account):
        self.account = account

    @monitor_performance("get_buy_num")
    def _get_buy_num(self, signal: 'Signal') -> int:
        """
        根据信号计算买入数量

        Args:
            signal (Signal): 交易信号

        Returns:
            int: 买入数量
        """
        import math as _m
        # 对齐真实 Signal 模型(price/signal_type)与账户模型
        # (available_balance);旧别名 buy_price/available_cash 仅作
        # 兼容,双写冲突拒绝取一。方向非买入/未知一律 0,不误买。
        def _field(_obj, _name):
            if isinstance(_obj, dict):
                return _obj.get(_name) if _name in _obj else None, _name in _obj
            return getattr(_obj, _name, None), hasattr(_obj, _name)
        _dirs = []
        for _dn in ('signal_type', 'side', 'direction', 'action'):
            _dv, _present = _field(signal, _dn)
            if _present and _dv is not None:
                _dirs.append(str(getattr(_dv, 'value', _dv)).strip().lower())
        _BUY = {'buy', 'strong_buy', 'close_short', 'open_long', 'cover'}
        if not _dirs or any(_d not in _BUY for _d in _dirs):
            return 0
        _prices = []
        for _pn in ('price', 'buy_price'):
            _pv, _present = _field(signal, _pn)
            if _present and _pv is not None:
                _prices.append(_pv)
        if not _prices or any(
                isinstance(_p, bool) or not isinstance(_p, (int, float))
                or not _m.isfinite(_p) or _p <= 0 for _p in _prices):
            return 0
        if any(abs(float(_p) - float(_prices[0]))
               > 1e-9 * max(1.0, abs(float(_prices[0]))) for _p in _prices[1:]):
            return 0
        _price = float(_prices[0])

        if not self.account:
            return 0
        _cash_vals = []
        for _cn in ('available_balance', 'available_cash'):
            _cv, _present = _field(self.account, _cn)
            if _present and _cv is not None:
                _cash_vals.append(_cv)
        if not _cash_vals or any(
                isinstance(_c, bool) or not isinstance(_c, (int, float))
                or not _m.isfinite(_c) or _c <= 0 for _c in _cash_vals):
            return 0
        if any(abs(float(_c) - float(_cash_vals[0]))
               > 1e-6 * max(1.0, abs(float(_cash_vals[0])))
               for _c in _cash_vals[1:]):
            return 0
        available_cash = float(_cash_vals[0])

        if isinstance(self.lot_size,bool) or not isinstance(self.lot_size,int) or self.lot_size<=0:
            return 0
        if isinstance(self.commission_rate,bool) or not isinstance(self.commission_rate,(int,float)) or not _m.isfinite(self.commission_rate) or not (0 <= self.commission_rate < 1):
            return 0
        if isinstance(self.position_limit,bool) or not isinstance(self.position_limit,int) or self.position_limit<0:
            return 0
        # 计算每手交易成本
        cost_per_lot = _price * \
            self.lot_size * (1 + self.commission_rate)

        if not _m.isfinite(cost_per_lot) or cost_per_lot <= 0:
            return 0
        _ratio = available_cash / cost_per_lot
        if not _m.isfinite(_ratio):
            return 0
        max_lots = int(_ratio)

        # 如果资金不足买一手，返回0
        if max_lots == 0:
            return 0

        # 如果有仓位限制，取较小值
        if self.position_limit > 0:
            max_lots = min(max_lots, self.position_limit)

        return max(0, max_lots * self.lot_size)

    def get_sell_num(self, cash: float, price: float, risk_per_trade: float = 0.02) -> int:
        import math as _m
        if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not _m.isfinite(v) for v in (cash,price,risk_per_trade)):
            return 0
        if cash <= 0 or price <= 0 or not (0 < risk_per_trade <= 1):
            return 0
        _r = cash * risk_per_trade / price
        return max(0, int(_r)) if _m.isfinite(_r) else 0

    def calculate_exposure(self, positions: List) -> Dict[str, float]:
        import math as _m
        # 入口物化:生成器多次迭代会耗尽返零敞口假assessed;带上限防无限流
        _unassessed = {'long': None, 'short': None, 'net': None, 'assessed': False}
        if positions is None or isinstance(positions, (str, bytes, dict)):
            return dict(_unassessed)
        try:
            from itertools import islice as _islice
            positions = list(_islice(iter(positions), 100001))
        except Exception:
            return dict(_unassessed)
        if len(positions) > 100000:
            return dict(_unassessed)
        try:
            _unknown = [p for p in positions if p.position_type not in (PositionType.LONG, PositionType.SHORT, getattr(PositionType,'EMPTY',None))]
        except Exception:
            return dict(_unassessed)
        try:
            _bad_num = any(isinstance(p.quantity,bool) or isinstance(p.current_price,bool) or not isinstance(p.quantity,(int,float)) or not isinstance(p.current_price,(int,float)) or not _m.isfinite(p.quantity) or not _m.isfinite(p.current_price) or p.quantity < 0 or p.current_price < 0 for p in positions)
        except Exception:
            return dict(_unassessed)
        if _unknown or _bad_num:
            return {'long': None, 'short': None, 'net': None, 'assessed': False}
        # 同一持仓重复传入双计敞口:同对象/同唯一键(账户+标的+方向)/
        # 无标的同指纹重复一律未评估拒绝,不双计
        _seen_ids = set(); _seen_keys = set()
        for _p in positions:
            if id(_p) in _seen_ids:
                return dict(_unassessed)
            _seen_ids.add(id(_p))
            # 身份别名全列互核:任一别名出现即须有效且与其它别名
            # 一致,首个别名空串不得被 or 跳过后用次别名冒充,
            # ts_code 与 symbol 冲突不得忽略(串号敞口)
            _aliases = [getattr(_p, _an) for _an in
                        ('symbol', 'stock_code', 'code', 'ts_code')
                        if hasattr(_p, _an) and getattr(_p, _an) is not None]
            _acct = getattr(_p, 'account_id', None)
            if _acct is not None and (not isinstance(_acct, str)
                                      or not _acct.strip()):
                return dict(_unassessed)
            if _aliases:
                if any(not isinstance(_a, str) or not _a.strip()
                       for _a in _aliases):
                    return dict(_unassessed)
                from core.symbol_identity import (
                    canonical_key as _ck_pm, identity_conflict as _ic_pm)
                if _ic_pm(_aliases):
                    return dict(_unassessed)
                _canon = _ck_pm(max(_aliases, key=lambda v: len(v.strip())))
                if _canon is None:
                    return dict(_unassessed)
                _key = ('sym', str(_acct) if _acct is not None else None,
                        _canon, str(getattr(_p.position_type, 'value', _p.position_type)))
            else:
                _key = ('anon', str(_acct) if _acct is not None else None,
                        str(getattr(_p.position_type, 'value', _p.position_type)),
                        float(_p.quantity), float(_p.current_price),
                        getattr(_p, 'avg_price', None))
            if _key in _seen_keys:
                return dict(_unassessed)
            _seen_keys.add(_key)
        # 有量无价(停牌/坏价=0)或EMPTY带量:市值未知,不得冒充零敞口assessed
        if any(p.quantity > 0 and (p.current_price <= 0 or p.position_type == getattr(PositionType,'EMPTY',None)) for p in positions):
            return {'long': None, 'short': None, 'net': None, 'assessed': False}
        long_value = sum(p.quantity * p.current_price for p in positions if p.position_type == PositionType.LONG)
        short_value = sum(p.quantity * p.current_price for p in positions if p.position_type == PositionType.SHORT)
        if not (_m.isfinite(long_value) and _m.isfinite(short_value) and _m.isfinite(long_value - short_value)):
            return {'long': None, 'short': None, 'net': None, 'assessed': False}
        return {'long': long_value, 'short': short_value, 'net': long_value - short_value, 'assessed': True}
