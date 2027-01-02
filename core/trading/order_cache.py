#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
订单缓存管理器

提供订单缓存功能，减少数据库查询次数，提高性能
"""

from typing import Dict, Optional, List
from datetime import datetime, timedelta
from loguru import logger
from threading import RLock as Lock

import copy

from core.trading.order_models import Order, OrderStatus
from core.plugin_types import AssetType


class OrderCache:
    """订单缓存"""

    def __init__(self, ttl_seconds: int = 300, max_size: int = 10000):
        """
        初始化订单缓存

        Args:
            ttl_seconds: 缓存过期时间（秒），默认5分钟
        """
        self._cache: Dict[str, Order] = {}
        self._timestamps: Dict[str, datetime] = {}
        self._by_order_id: Dict[str, set] = {}
        import math as _m
        if isinstance(ttl_seconds,bool) or not isinstance(ttl_seconds,(int,float)) or not _m.isfinite(ttl_seconds) or not (0 < ttl_seconds <= 86400):
            raise ValueError('ttl_seconds须为有限正数(<=86400)')
        if isinstance(max_size,bool) or not isinstance(max_size,int) or not (1 <= max_size <= 1000000):
            raise ValueError('max_size须为1..1000000整数')
        self._ttl = timedelta(seconds=ttl_seconds)
        self._max_size = max_size
        self._lock = Lock()

        logger.info(f"订单缓存初始化完成 (TTL: {ttl_seconds}秒)")

    @staticmethod
    def _key(order_id, asset_type=None, account_id=None):
        _at = getattr(asset_type, 'value', asset_type)
        def _tag(v): return (type(v).__name__, '' if v is None else str(v))
        return (_tag(_at), _tag(account_id), _tag(order_id))

    @classmethod
    def _order_key(cls, order):
        return cls._key(order.order_id, getattr(order, 'asset_type', None),
                        getattr(order, 'account_id', None))

    @staticmethod
    def _accepts(existing, new) -> bool:
        _term = {'filled','cancelled','partially_cancelled','rejected','expired','failed'}
        _rank = {'pending':0,'submitted':1,'partially_filled':2,'cancel_pending':2}
        def _st(o): return str(getattr(getattr(o,'order_status',None),'value',getattr(o,'order_status',''))).lower()
        es, ns = _st(existing), _st(new)
        # 身份/合约字段全清单(终态与非终态同理):后到快照不得改写,
        # 非None→None抹除拒绝;None→有值视为回填放行(如exchange_order_id)
        _identity = ('order_id','stock_code','account_id','order_quantity',
                     'order_price','order_type','order_category','strategy_id',
                     'user_id','exchange_order_id','client_order_id',
                     'contract_multiplier','margin_ratio','strike_price',
                     'expiry_date','option_type','stop_price','create_time',
                     'asset_type')
        for _f in _identity:
            _ev,_nv=getattr(existing,_f,None),getattr(new,_f,None)
            _ev=getattr(_ev,'value',_ev); _nv=getattr(_nv,'value',_nv)
            if _ev is not None and _nv is None:
                return False  # 身份字段非None→None抹除拒绝(终态后到快照同理)
            if es in _term and ns == es and _f != 'exchange_order_id' \
                    and _ev is None and _nv is not None:
                return False  # 终态身份不得后补改写(交易所单号回填除外)
            if _ev is not None and _nv is not None and str(_ev)!=str(_nv):
                if _f == 'create_time':
                    # 重构/DB秒级截断的微小差异不误杀,大改创建时间仍拒绝
                    try:
                        if abs((_nv - _ev).total_seconds()) <= 1.0:
                            continue
                    except Exception:
                        pass
                # pending合法改价:仅当新快照时间严格更新才放行,否则旧价/毒化拒绝
                if _f == 'order_price' and es == 'pending' and ns == 'pending':
                    _eu0, _nu0 = getattr(existing,'update_time',None), getattr(new,'update_time',None)
                    if _eu0 is not None and _nu0 is not None and _nu0 > _eu0:
                        continue
                return False  # 非终态身份/合约字段同样不可被后到快照改写
        if es in _term and ns != es:
            return False
        if es in _term and ns == es:
            for _f in ('filled_quantity','order_quantity','order_price','stock_code','account_id','filled_price','commission','exchange_order_id'):
                _ev,_nv=getattr(existing,_f,None),getattr(new,_f,None)
                if _ev is not None and _nv is not None and _ev != _nv:
                    return False  # iter169: 终态成交事实(价/佣金/交易所单号)不可被后到快照改写
                if _ev is not None and _nv is None:
                    return False  # 终态成交事实字段一律不得被后到快照抹除为None
            _em = getattr(existing,'metadata',None) or {}
            _nm = getattr(new,'metadata',None) or {}
            if not isinstance(_em, dict) or not isinstance(_nm, dict):
                return False
            if _em.get('exchange_order_id') is not None and _nm.get('exchange_order_id') is None:
                return False  # metadata交易所单号抹除拒绝
            if _em.get('exchange_order_id') is not None and _nm.get('exchange_order_id') is not None and str(_em['exchange_order_id']) != str(_nm['exchange_order_id']):
                return False
            for _k in ('reserved_amount','reserved_released','reserved_settled','sell_settled_qty','reserved_margin_amount','reserved_fee_estimate','margin_held_amount','restricted_proceeds_amount','close_entry_value','close_margin_amount','close_restricted_amount','close_settled_qty'):
                _ev, _nv = _em.get(_k), _nm.get(_k)
                import math as _mm
                if _nv is not None and (isinstance(_nv,bool) or not isinstance(_nv,(int,float)) or not _mm.isfinite(float(_nv)) or float(_nv) < 0):
                    return False  # 台账NaN/负值毒化不覆盖终态缓存
                if _k == 'reserved_amount' and (
                        (_ev is None) != (_nv is None)
                        or (isinstance(_ev, (int, float))
                            and isinstance(_nv, (int, float))
                            and abs(float(_nv) - float(_ev)) > 1e-9)):
                    return False  # 终态冻结总额后到改账(增/减/抹除/后补)拒绝(iter223)
                if isinstance(_ev,(int,float)) and isinstance(_nv,(int,float)) and float(_nv) < float(_ev) - 1e-9:
                    return False  # 台账回退旧快照不覆盖终态缓存
        if ns not in _term and ns not in _rank:
            return False  # 未知状态不覆盖已提交单
        if es in _rank and ns in _rank and _rank[ns] < _rank[es]:
            return False
        import math as _m
        for _o in (existing, new):
            for _f in ('filled_quantity','order_quantity','order_price','filled_price','commission'):
                _v = getattr(_o, _f, None)
                if _v is not None and (isinstance(_v, bool)
                        or not isinstance(_v, (int, float))
                        or not _m.isfinite(float(_v)) or float(_v) < 0):
                    return False  # NaN/负价负量毒化订单不进缓存掩盖DB真值
            # 自检:零量单/限价零价单是毒化账本不入缓存;市价/止损单价可为0不误杀
            _oq = getattr(_o, 'order_quantity', None)
            if isinstance(_oq, bool) or not isinstance(_oq, (int, float)) \
                    or not _m.isfinite(float(_oq)) or float(_oq) <= 0:
                return False
            # 小数数量毒化(iter223):委托/成交量须整数值,
            # 100.5 股不得入缓存掩盖账本(100.0 整数值放行)
            for _qf in ('order_quantity', 'filled_quantity'):
                _qv = getattr(_o, _qf, None)
                if _qv is not None and (
                        isinstance(_qv, bool)
                        or not isinstance(_qv, (int, float))
                        or not _m.isfinite(float(_qv))
                        or float(_qv) != int(float(_qv))):
                    return False
            _cat = str(getattr(getattr(_o, 'order_category', None), 'value',
                               getattr(_o, 'order_category', '')) or '').strip().lower()
            _op = getattr(_o, 'order_price', None)
            if _cat in ('limit', 'stop_limit'):
                if isinstance(_op, bool) or not isinstance(_op, (int, float)) \
                        or not _m.isfinite(float(_op)) or float(_op) <= 0:
                    return False
            elif _cat not in ('market', 'stop'):
                # 类别未知且无正价:无法证明是市价单,fail-closed
                if not (isinstance(_op, (int, float)) and not isinstance(_op, bool)
                        and _m.isfinite(float(_op)) and float(_op) > 0):
                    return False
        if float(getattr(new,'filled_quantity',0) or 0) < float(getattr(existing,'filled_quantity',0) or 0):
            return False
        for _o in (existing, new):
            _fq=float(getattr(_o,'filled_quantity',0) or 0); _oq=getattr(_o,'order_quantity',None)
            if _oq is not None and _fq > float(_oq):
                return False  # 成交量超订单量毒化账本
            _md=getattr(_o,'metadata',None) or {}
            if not isinstance(_md,dict):
                return False
            for _k in ('reserved_amount','reserved_released','reserved_settled','sell_settled_qty','reserved_margin_amount','reserved_fee_estimate','margin_held_amount','restricted_proceeds_amount','close_entry_value','close_margin_amount','close_restricted_amount','close_settled_qty'):
                _v=_md.get(_k)
                if _v is not None and (isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(float(_v)) or float(_v)<0):
                    return False  # 账本字段无条件有限非负,不只终态
        _eu, _nu = getattr(existing,'update_time',None), getattr(new,'update_time',None)
        if _eu is not None and _nu is None:
            return False  # 无时间戳旧快照不得覆盖有时间戳新快照
        if _nu is not None:
            try:
                from datetime import datetime as _dt, timedelta as _td
                _cap = _dt.now() + _td(seconds=300)
                if _nu > _cap:
                    return False  # 未来戳快照不入缓存毒化真实更新(旧戳为空也查)
                if _eu is not None and min(_nu, _cap) < min(_eu, _cap):
                    return False
            except Exception:
                return False
        return True

    @staticmethod
    def _merge_monotonic(existing, stored):
        """保护键/累计佣金单调合并:后到快照不得抹除对账/落盘待办标记,
        累计佣金不得随快照回退(同成交量佣金变小是旧快照/毒化,
        取大保留;终态佣金改写仍由 _accepts 整单拒绝)。"""
        _em = getattr(existing, 'metadata', None)
        _sm = getattr(stored, 'metadata', None)
        if isinstance(_em, dict) and isinstance(_sm, dict):
            # 保护键扩至全部对账/待办标记(iter223):
            # fill_pending_reconcile/reconcile_pending 等后到
            # 快照抹除不得丢待办;显式清单+reconcil/*_pending/
            # *_required 模式兜底新标记,真值口径防'false'误保
            _protect = {
                'reconciliation_required', 'persist_pending',
                'fill_pending_reconcile', 'reconcile_pending',
                'pending_reconcile', 'create_unknown_pending_reconcile',
                'funds_settlement_pending', 'persist_failed',
                'persistence_failed', 'reconcile_failed',
                'fill_persist_unconfirmed', 'cancel_requested',
                'submit_receipt_after_terminal'}
            for _k, _v in _em.items():
                if not isinstance(_k, str):
                    continue
                if _k not in _protect and 'reconcil' not in _k \
                        and not _k.endswith(('_pending', '_required')):
                    continue
                if _v is None or _v is False \
                        or (isinstance(_v, (int, float)) and _v == 0) \
                        or (isinstance(_v, str)
                            and _v.strip().lower()
                            in ('', 'false', '0', 'none', 'null', 'no')):
                    continue
                _sm[_k] = copy.deepcopy(_v) \
                    if not isinstance(_v, bool) else True
        _ef = getattr(existing, 'filled_quantity', None)
        _sf = getattr(stored, 'filled_quantity', None)
        _ec = getattr(existing, 'commission', None)
        _sc = getattr(stored, 'commission', None)
        if all(isinstance(_v, (int, float)) and not isinstance(_v, bool)
               for _v in (_ef, _sf, _ec, _sc)) \
                and float(_sf) >= float(_ef) and float(_sc) < float(_ec):
            stored.commission = _ec
        # 成交价单调保护(非终态同等):已有成交时后到快照不得把
        # filled_price 改写/抹零;成交量未增时均价不得变更,成交量
        # 增加时新均价合法放行(须为正数,否则保留旧均价)
        _ep = getattr(existing, 'filled_price', None)
        _sp = getattr(stored, 'filled_price', None)
        if isinstance(_ep, (int, float)) and not isinstance(_ep, bool) \
                and float(_ep) > 0 \
                and isinstance(_ef, (int, float)) \
                and not isinstance(_ef, bool) and float(_ef) > 0:
            _qty_grew = isinstance(_sf, (int, float)) \
                and not isinstance(_sf, bool) and float(_sf) > float(_ef)
            _new_ok = isinstance(_sp, (int, float)) \
                and not isinstance(_sp, bool) and float(_sp) > 0
            if not _new_ok or not _qty_grew:
                stored.filled_price = _ep
        # 预留台账字段单调保护:reserved_amount/reserved_released 等
        # 累计台账不得随后到(旧)快照回滚/抹除,取大保留(与终态
        # _accepts 回退拒绝同口径,非终态合并保护不堵状态推进)
        if isinstance(_em, dict) and isinstance(_sm, dict):
            for _k in ('reserved_amount', 'reserved_released',
                       'reserved_settled', 'sell_settled_qty',
                       'reserved_margin_amount', 'reserved_fee_estimate',
                       'margin_held_amount', 'restricted_proceeds_amount',
                       'close_entry_value', 'close_margin_amount',
                       'close_restricted_amount', 'close_settled_qty'):
                _ev, _nv = _em.get(_k), _sm.get(_k)
                if isinstance(_ev, (int, float)) \
                        and not isinstance(_ev, bool):
                    if not (isinstance(_nv, (int, float))
                            and not isinstance(_nv, bool)) \
                            or float(_nv) < float(_ev):
                        _sm[_k] = _ev
        return stored

    @staticmethod
    def _st_of(order):
        return str(getattr(getattr(order,'order_status',None),'value',getattr(order,'order_status',''))).lower()

    @classmethod
    def _normalize(cls, order):
        """入缓存归一:字符串 status/asset_type 转枚举(已知非枚举终态
        partially_cancelled/cancel_pending 保留字符串,读侧按 _st 口径);
        未知/非法类型拒绝入缓存,不让 get_by_status 空查/get_stats 崩。"""
        _known_str_status = {'partially_cancelled', 'cancel_pending'}
        _status = getattr(order, 'order_status', None)
        if isinstance(_status, str):
            _v = _status.strip().lower()
            try:
                order.order_status = OrderStatus(_v)
            except ValueError:
                if _v not in _known_str_status:
                    return False
                order.order_status = _v
        elif not isinstance(_status, OrderStatus):
            return False
        _at = getattr(order, 'asset_type', None)
        if isinstance(_at, str):
            try:
                order.asset_type = AssetType(_at.strip().lower())
            except ValueError:
                return False
        elif not isinstance(_at, AssetType):
            return False
        return True

    def _evict(self, key):
        self._cache.pop(key, None); self._timestamps.pop(key, None)
        _s = self._by_order_id.get(key[2])
        if _s is not None:
            _s.discard(key)
            if not _s:
                self._by_order_id.pop(key[2], None)

    def get(self, order_id: str, asset_type=None, account_id=None) -> Optional[Order]:
        """
        从缓存获取订单

        Args:
            order_id: 订单ID

        Returns:
            Optional[Order]: 订单对象，如果不存在或已过期则返回None
        """
        with self._lock:
            _tag=lambda v:(type(v).__name__,'' if v is None else str(v))
            _keys = [k for k in self._by_order_id.get(_tag(order_id), ())
                     if k in self._cache
                     and (asset_type is None or k[0] == _tag(getattr(asset_type,'value',asset_type)))
                     and (account_id is None or k[1] == _tag(account_id))]
            if len(_keys) != 1:
                return None  # 不存在或跨池同ID歧义,不串号
            _k = _keys[0]
            if not (-__import__('datetime').timedelta(seconds=60) <= datetime.now() - self._timestamps[_k] <= self._ttl):
                self._evict(_k)
                return None
            return copy.deepcopy(self._cache[_k])

    def set(self, order: Order):
        """
        将订单存入缓存

        Args:
            order: 订单对象
        """
        with self._lock:
            _stored = copy.deepcopy(order)
            if not self._normalize(_stored):
                logger.warning(f"订单缓存status/asset_type非枚举拒绝: {order.order_id}"); return False
            _k = self._order_key(_stored)  # 归一后算键,字符串资产类型与枚举同键
            _ex = self._cache.get(_k)
            if _ex is not None and _k in self._timestamps and not (
                    -timedelta(seconds=60) <= datetime.now() - self._timestamps[_k] <= self._ttl):
                self._evict(_k); _ex = None  # 过期毒条目先淘汰,修正快照可入
            if not self._accepts(_stored, _stored):
                logger.warning(f"订单缓存毒化拒绝: {order.order_id}"); return False
            if _ex is not None and not self._accepts(_ex, _stored):
                logger.warning(f"订单缓存终态/倒退覆盖拒绝: {order.order_id}")
                return False
            if _ex is not None:
                self._merge_monotonic(_ex, _stored)
            self._cache[_k] = _stored
            self._timestamps.pop(_k, None)  # 移到插入序尾部
            self._timestamps[_k] = datetime.now()
            self._by_order_id.setdefault(_k[2], set()).add(_k)
            # 容量上限+过期清理(迭代102: 只写不读时TTL形同虚设)
            _now = self._timestamps[_k]
            # 过期清理只扫最旧端:timestamps按插入序,遇未过期即停
            for _ek in list(self._timestamps.keys()):
                _t = self._timestamps.get(_ek)
                if _t is None:
                    continue
                if -timedelta(seconds=60) <= _now - _t <= self._ttl:
                    break
                self._evict(_ek)
            while len(self._cache) > self._max_size:
                self._evict(next(iter(self._timestamps)))
            return True

    def delete(self, order_id: str, account_id=None, asset_type=None):
        """从缓存删除订单;跨账户同ID歧义拒绝全删"""
        with self._lock:
            _tag=lambda v:(type(v).__name__,'' if v is None else str(v))
            _ks=[k for k in self._by_order_id.get(_tag(order_id), ())
                 if k in self._cache
                 and (account_id is None or k[1]==_tag(account_id))
                 and (asset_type is None or k[0]==_tag(getattr(asset_type,'value',asset_type)))]
            if len(_ks) > 1:
                # 与 get 对齐:过滤后仍跨账户/跨资产歧义一律拒绝,不全删串号
                logger.warning(f"订单缓存删除歧义拒绝: {order_id} 命中{len(_ks)}条")
                return False
            for _k in _ks:
                self._evict(_k)
            return bool(_ks)

    def clear(self):
        """清空缓存"""
        with self._lock:
            self._cache.clear()
            self._timestamps.clear()
            self._by_order_id.clear()
            logger.info("订单缓存已清空")

    def size(self) -> int:
        """
        获取缓存大小(只计未过期条目,过期/无时间戳条目先淘汰)

        Returns:
            int: 缓存中的有效订单数量
        """
        with self._lock:
            self.cleanup_expired()
            for _k in [k for k in self._cache
                       if k not in self._timestamps]:
                self._evict(_k)
            return len(self._cache)

    def cleanup_expired(self):
        """清理过期的缓存"""
        with self._lock:
            now = datetime.now()
            expired_ids = [
                order_id for order_id, timestamp in self._timestamps.items()
                if not (-__import__('datetime').timedelta(seconds=60) <= now - timestamp <= self._ttl)
            ]

            for order_id in expired_ids:
                self._evict(order_id)

            if expired_ids:
                logger.info(f"清理过期缓存: {len(expired_ids)} 个订单")

    def get_all(self) -> List[Order]:
        """
        获取所有缓存的订单

        Returns:
            List[Order]: 订单列表
        """
        with self._lock:
            # 清理过期缓存
            self.cleanup_expired()
            return [copy.deepcopy(o) for o in self._cache.values()]

    def get_by_status(self, status) -> List[Order]:
        """
        根据状态获取订单

        Args:
            status: 订单状态

        Returns:
            List[Order]: 订单列表
        """
        with self._lock:
            self.cleanup_expired()
            _want = str(getattr(status, 'value', status)).strip().lower()
            return [copy.deepcopy(order) for order in self._cache.values() if self._st_of(order) == _want]

    def get_by_asset_type(self, asset_type, account_id=None) -> List[Order]:
        """
        根据资产类型获取订单

        Args:
            asset_type: 资产类型

        Returns:
            List[Order]: 订单列表
        """
        with self._lock:
            self.cleanup_expired()
            _want = str(getattr(asset_type, 'value', asset_type)).strip().lower()
            return [copy.deepcopy(order) for order in self._cache.values()
                    if str(getattr(getattr(order,'asset_type',None),'value',getattr(order,'asset_type',''))).lower() == _want
                    and (account_id is None or order.account_id == account_id)]

    def get_by_strategy(self, strategy_id: str, account_id: str = None) -> List[Order]:
        """
        根据策略ID获取订单

        Args:
            strategy_id: 策略ID

        Returns:
            List[Order]: 订单列表
        """
        with self._lock:
            self.cleanup_expired()
            return [copy.deepcopy(order) for order in self._cache.values() if order.strategy_id == strategy_id and (account_id is None or order.account_id == account_id)]

    def get_by_stock_code(self, stock_code: str, account_id: str = None) -> List[Order]:
        """
        根据股票代码获取订单

        Args:
            stock_code: 股票代码

        Returns:
            List[Order]: 订单列表
        """
        with self._lock:
            self.cleanup_expired()
            return [copy.deepcopy(order) for order in self._cache.values() if order.stock_code == stock_code and (account_id is None or order.account_id == account_id)]

    def update(self, order: Order):
        """
        更新缓存中的订单

        Args:
            order: 订单对象
        """
        with self._lock:
            _stored = copy.deepcopy(order)
            if not self._normalize(_stored):
                logger.warning(f"订单缓存更新status/asset_type非枚举拒绝: {order.order_id}")
                return False
            _k = self._order_key(_stored)
            if _k in self._cache and _k in self._timestamps and not (
                    -timedelta(seconds=60) <= datetime.now() - self._timestamps[_k] <= self._ttl):
                self._evict(_k)  # 过期条目不被update复活
                return False
            if _k in self._cache:
                if not self._accepts(self._cache[_k], _stored):
                    logger.warning(f"订单缓存更新终态/倒退拒绝: {order.order_id}")
                    return False
                self._merge_monotonic(self._cache[_k], _stored)
                self._cache[_k] = _stored
                self._timestamps.pop(_k, None)
                self._timestamps[_k] = datetime.now()
                return True
            return False

    def exists(self, order_id: str) -> bool:
        """
        检查订单是否在缓存中

        Args:
            order_id: 订单ID

        Returns:
            bool: 是否存在
        """
        with self._lock:
            _keys = [k for k in self._by_order_id.get((type(order_id).__name__,'' if order_id is None else str(order_id)), ()) if k in self._cache]
            if len(_keys) != 1:
                return False
            _k = _keys[0]
            if not (-__import__('datetime').timedelta(seconds=60) <= datetime.now() - self._timestamps[_k] <= self._ttl):
                self._evict(_k)
                return False
            return True

    def get_stats(self) -> Dict[str, any]:
        """
        获取缓存统计信息

        Returns:
            Dict[str, any]: 统计信息
        """
        with self._lock:
            self.cleanup_expired()
            return {
                'size': len(self._cache),
                'ttl_seconds': self._ttl.total_seconds(),
                'by_status': {
                    _s: len([o for o in self._cache.values() if self._st_of(o) == _s])
                    for _s in {self._st_of(order) for order in self._cache.values()}
                },
                'by_asset_type': {
                    _a: len([o for o in self._cache.values()
                             if str(getattr(getattr(o,'asset_type',None),'value',getattr(o,'asset_type',''))).lower() == _a])
                    for _a in {str(getattr(getattr(order,'asset_type',None),'value',getattr(order,'asset_type',''))).lower()
                               for order in self._cache.values()}
                }
            }
