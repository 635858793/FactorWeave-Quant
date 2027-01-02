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

    # 信号新鲜窗(秒):日线信号隔夜/周末合法,超窗陈旧信号不买。
    # 可由调用方按周期调 signal_max_age_seconds;非法值 fail-closed。
    signal_max_age_seconds = 5 * 86400

    def __init__(self, account=None):
        self.account = account
        self.lot_size = 100
        self.commission_rate = 0.001
        self.position_limit = 0
        self.last_buy_num_caps = None
        logger.info("仓位管理器初始化完成")

    def set_account(self, account):
        self.account = account

    @monitor_performance("get_buy_num")
    def _get_buy_num(self, signal: 'Signal') -> int:
        """
        根据信号计算买入数量

        迭代212口径:timestamp 必填且须在新鲜窗内(默认 5 天,
        signal_max_age_seconds 可调;未来 >5 分钟拒绝),strength
        必填且须 ∈(0,1](零强度不买);缺失/非法一律 0 fail-closed。
        迭代215:信号身份列(symbol/stock_code/code/ts_code)必填且
        全列互核,status/success/degraded/error 失败标记不买,信号
        带账户身份时须与 self.account 账户身份互核一致。
        volume/quantity/qty/shares 均为股数上限(多写取 min 并逐项
        披露 caps)、position_size ∈(0,1] 为可用现金比例
        上限、>1 须整数股数上限——上限执行(向下整手)不静默忽略,
        实际生效上限披露于 self.last_buy_num_caps。

        Args:
            signal (Signal): 交易信号

        Returns:
            int: 买入数量
        """
        import math as _m
        self.last_buy_num_caps = None  # 拒绝时不留上一信号的 caps 披露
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
        # 身份必填全列互核:无身份信号不得按现金买入未知标的,
        # 身份列冲突不得取首列串号买入
        _id_vals = []
        for _in in ('symbol', 'stock_code', 'code', 'ts_code'):
            _iv, _ip = _field(signal, _in)
            if _ip and _iv is not None:
                _id_vals.append(_iv)
        if not _id_vals:
            return 0
        from core.symbol_identity import (
            identity_conflict as _ic_pm_sig,
            is_valid_identity_value as _iiv_pm_sig)
        if any(not _iiv_pm_sig(_v) for _v in _id_vals) \
                or _ic_pm_sig(_id_vals):
            return 0
        # status/success/degraded/error 标记门:失败/终态/未知状态
        # 信号不买;无 status 旧契约照常
        from core.bool_parsing import (
            markers_bad as _mb_pm, is_valid_bool_value as _ivb_pm,
            strict_bool as _sb_pm)
        if _mb_pm(lambda _k: _field(signal, _k)[0],
                  lambda _k: _field(signal, _k)[1]
                  and _field(signal, _k)[0] is not None):
            return 0
        for _k in ('success', 'ok'):
            _v, _p = _field(signal, _k)
            if _p and _v is not None and (
                    not _ivb_pm(_v) or not _sb_pm(_v)):
                return 0
        _status, _status_present = _field(signal, 'status')
        if _status_present and _status is not None \
                and str(getattr(_status, 'value', _status)).strip() != '':
            _st = str(getattr(_status, 'value', _status)).strip().lower()
            if _st not in ('ok', 'success', 'succeeded', 'generated',
                           'created', 'completed', 'done', 'active',
                           'pending'):
                return 0
        # account 互核:信号带账户身份时,self.account 须带一致身份,
        # 不得用他户现金给本信号定量;信号无账户旧契约照常
        def _acct_vals(_obj):
            # 逐字段保类型(iter218):account_id/owner_id/user_id
            # 是不同命名空间不得跨字段混同,str化会把 int 1 与
            # str '1' 混同串号;同字段同类型同值才一致
            _out = {}
            for _an in ('account_id', 'owner_id', 'user_id'):
                _av, _ap = _field(_obj, _an)
                if _ap and _av is not None and str(_av).strip() != '':
                    if isinstance(_av, bool) \
                            or not isinstance(_av, (str, int, float)):
                        return None
                    _v = _av.strip() if isinstance(_av, str) else _av
                    _out[_an] = (type(_av).__name__, _v)
            return _out
        _sig_accts = _acct_vals(signal)
        if _sig_accts is None:
            return 0
        if _sig_accts:
            if not self.account:
                return 0
            _acct_accts = _acct_vals(self.account)
            if not _acct_accts or any(
                    _acct_accts.get(_k) != _v
                    for _k, _v in _sig_accts.items()):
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

        # 时效/强度门:陈旧或零强度信号不得按满仓现金买入
        _ts, _ts_present = _field(signal, 'timestamp')
        if not _ts_present or _ts is None:
            return 0
        try:
            from datetime import datetime as _dt, date as _date
            if isinstance(_ts, _dt):
                _moment = _ts
            elif isinstance(_ts, _date):
                _moment = _dt(_ts.year, _ts.month, _ts.day)
            elif isinstance(_ts, (int, float)) \
                    and not isinstance(_ts, bool) and _m.isfinite(_ts):
                _moment = _dt.fromtimestamp(float(_ts))
            elif isinstance(_ts, str) and _ts.strip():
                _moment = _dt.fromisoformat(
                    _ts.strip().replace('Z', '+00:00'))
            else:
                return 0
            _now = _dt.now(_moment.tzinfo) if _moment.tzinfo else _dt.now()
            _age = (_now - _moment).total_seconds()
        except Exception:
            return 0
        _max_age = getattr(self, 'signal_max_age_seconds', 5 * 86400)
        if isinstance(_max_age, bool) \
                or not isinstance(_max_age, (int, float)) \
                or not _m.isfinite(_max_age) or _max_age <= 0:
            return 0
        if _age < -300 or _age > float(_max_age):
            return 0
        _strength, _st_present = _field(signal, 'strength')
        if not _st_present or isinstance(_strength, bool) \
                or not isinstance(_strength, (int, float)) \
                or not _m.isfinite(_strength) \
                or not (0.0 < float(_strength) <= 1.0):
            return 0
        # 量上限解析:volume/quantity/qty/shares 股数上限多写取 min
        # 并逐项披露;position_size 比例/股数上限
        _cap_shares = None
        _share_caps = {}
        for _cn in ('volume', 'quantity', 'qty', 'shares'):
            _cv, _cp = _field(signal, _cn)
            if _cp and _cv is not None:
                if isinstance(_cv, bool) \
                        or not isinstance(_cv, (int, float)) \
                        or not _m.isfinite(_cv) or _cv <= 0 \
                        or int(_cv) != _cv:
                    return 0
                _share_caps[_cn] = int(_cv)
        if _share_caps:
            _cap_shares = min(_share_caps.values())
        _ps, _ps_present = _field(signal, 'position_size')
        _ps_ratio = None
        if _ps_present and _ps is not None:
            if isinstance(_ps, bool) \
                    or not isinstance(_ps, (int, float)) \
                    or not _m.isfinite(_ps) or _ps <= 0:
                return 0
            if float(_ps) <= 1.0:
                _ps_ratio = float(_ps)
            else:
                if int(_ps) != _ps:
                    return 0
                _cap_shares = int(_ps) if _cap_shares is None \
                    else min(_cap_shares, int(_ps))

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

        # 信号量上限执行:volume/position_size 不得静默忽略
        _caps = {}
        if _cap_shares is not None:
            for _cn, _cv in _share_caps.items():
                _caps[_cn + '_cap'] = _cv
            _caps['share_cap'] = _cap_shares
            max_lots = min(max_lots, _cap_shares // self.lot_size)
        if _ps_ratio is not None:
            # 比例上限按持仓市值口径(不含佣金):市值<=现金*比例
            _ratio_shares = int(available_cash * _ps_ratio / _price)
            _caps['position_size_ratio'] = _ps_ratio
            _caps['ratio_share_cap'] = _ratio_shares
            max_lots = min(max_lots, _ratio_shares // self.lot_size)
        self.last_buy_num_caps = _caps or None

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
            # 账户身份 strip 归一后判重(iter221):' A' 与 'A' 同户,
            # 空白变体不得绕去重双计敞口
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
                _key = ('sym', _acct.strip() if _acct is not None else None,
                        _canon, str(getattr(_p.position_type, 'value', _p.position_type)))
            else:
                _key = ('anon', _acct.strip() if _acct is not None else None,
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
