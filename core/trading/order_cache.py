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

from core.trading.order_models import Order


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
        self._ttl = timedelta(seconds=ttl_seconds)
        self._max_size = max(1, int(max_size))
        self._lock = Lock()

        logger.info(f"订单缓存初始化完成 (TTL: {ttl_seconds}秒)")

    @staticmethod
    def _key(order_id, asset_type=None, account_id=None):
        _at = getattr(asset_type, 'value', asset_type)
        return (str(_at or ''), str(account_id or ''), str(order_id))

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
        if es in _term and ns != es:
            return False
        if es in _term and ns == es:
            for _f in ('filled_quantity','order_quantity','order_price','stock_code','account_id'):
                if getattr(existing,_f,None) != getattr(new,_f,None):
                    return False
            _em = getattr(existing,'metadata',None) or {}
            _nm = getattr(new,'metadata',None) or {}
            for _k in ('reserved_amount','reserved_released','reserved_settled','sell_settled_qty'):
                _ev, _nv = _em.get(_k), _nm.get(_k)
                if isinstance(_ev,(int,float)) and isinstance(_nv,(int,float)) and float(_nv) < float(_ev) - 1e-9:
                    return False  # 台账回退旧快照不覆盖终态缓存
        if es in _rank and ns in _rank and _rank[ns] < _rank[es]:
            return False
        import math as _m
        for _o in (existing, new):
            for _f in ('filled_quantity','order_quantity','order_price','filled_price'):
                _v = getattr(_o, _f, None)
                if _v is not None and (isinstance(_v, bool)
                        or not isinstance(_v, (int, float))
                        or not _m.isfinite(float(_v))):
                    return False  # NaN比较恒False,毒化订单不进缓存掩盖DB真值
        if float(getattr(new,'filled_quantity',0) or 0) < float(getattr(existing,'filled_quantity',0) or 0):
            return False
        _eu, _nu = getattr(existing,'update_time',None), getattr(new,'update_time',None)
        if _eu is not None and _nu is not None:
            try:
                from datetime import datetime as _dt, timedelta as _td
                _cap = _dt.now() + _td(seconds=300)
                if min(_nu, _cap) < min(_eu, _cap):
                    return False  # 陈旧快照不覆盖较新缓存(未来戳钳制)
            except Exception:
                return False  # 时间不可比不放行陈旧覆盖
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
            _keys = [k for k in self._by_order_id.get(str(order_id), ())
                     if k in self._cache
                     and (asset_type is None or k[0] == str(getattr(asset_type,'value',asset_type)))
                     and (account_id is None or k[1] == str(account_id))]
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
            _k = self._order_key(order)
            _ex = self._cache.get(_k)
            if not self._accepts(order, order):
                logger.warning(f"订单缓存毒化拒绝: {order.order_id}"); return False
            if _ex is not None and not self._accepts(_ex, order):
                logger.warning(f"订单缓存终态/倒退覆盖拒绝: {order.order_id}")
                return False
            self._cache[_k] = copy.deepcopy(order)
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
            _ks=[k for k in self._by_order_id.get(str(order_id), ())
                 if k in self._cache
                 and (account_id is None or str(k[1])==str(account_id))
                 and (asset_type is None or str(k[0])==str(getattr(asset_type,'value',asset_type)))]
            if account_id is None and len({k[1] for k in _ks})>1:
                logger.warning(f"订单缓存删除歧义拒绝: {order_id} 跨账户")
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
        获取缓存大小

        Returns:
            int: 缓存中的订单数量
        """
        with self._lock:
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
            return [copy.deepcopy(order) for order in self._cache.values() if order.order_status == status]

    def get_by_asset_type(self, asset_type) -> List[Order]:
        """
        根据资产类型获取订单

        Args:
            asset_type: 资产类型

        Returns:
            List[Order]: 订单列表
        """
        with self._lock:
            self.cleanup_expired()
            return [copy.deepcopy(order) for order in self._cache.values() if order.asset_type == asset_type]

    def get_by_strategy(self, strategy_id: str) -> List[Order]:
        """
        根据策略ID获取订单

        Args:
            strategy_id: 策略ID

        Returns:
            List[Order]: 订单列表
        """
        with self._lock:
            self.cleanup_expired()
            return [copy.deepcopy(order) for order in self._cache.values() if order.strategy_id == strategy_id]

    def get_by_stock_code(self, stock_code: str) -> List[Order]:
        """
        根据股票代码获取订单

        Args:
            stock_code: 股票代码

        Returns:
            List[Order]: 订单列表
        """
        with self._lock:
            self.cleanup_expired()
            return [copy.deepcopy(order) for order in self._cache.values() if order.stock_code == stock_code]

    def update(self, order: Order):
        """
        更新缓存中的订单

        Args:
            order: 订单对象
        """
        with self._lock:
            _k = self._order_key(order)
            if _k in self._cache:
                if not self._accepts(self._cache[_k], order):
                    logger.warning(f"订单缓存更新终态/倒退拒绝: {order.order_id}")
                    return False
                self._cache[_k] = copy.deepcopy(order)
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
            _keys = [k for k in self._by_order_id.get(str(order_id), ()) if k in self._cache]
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
                    status.value: len([o for o in self._cache.values() if o.order_status == status])
                    for status in set(order.order_status for order in self._cache.values())
                },
                'by_asset_type': {
                    asset_type.value: len([o for o in self._cache.values() if o.asset_type == asset_type])
                    for asset_type in set(order.asset_type for order in self._cache.values())
                }
            }
