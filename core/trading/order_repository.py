"""
订单仓储

负责订单数据的持久化
"""

from loguru import logger
from datetime import datetime
from typing import List, Optional, Dict, Any
from uuid import uuid4
import json
import threading

from core.trading.order_models import Order, OrderFill, OrderQuery, OrderType, OrderStatus
from core.containers import ServiceContainer
from core.events import EventBus
from core.plugin_types import AssetType
from core.asset_database_manager import AssetSeparatedDatabaseManager
from core.trading.order_cache import OrderCache
from core.bool_parsing import strict_bool


# R255-P2: 模块级懒单例 (缓存一致性修复)
# 背景: order_service/order_monitor/order_analyzer 各自直接构造 OrderRepository,
# 每实例独立 OrderCache(ttl_seconds=300) 且写穿仅本实例 → 跨实例存在 300s TTL 陈旧读。
# 不注册进服务容器, 保持懒加载语义, 避免启动期重型初始化。
_order_repository_instance = None
_order_repository_lock = threading.Lock()

# iter222: 终态集单源共用(守卫/删除SQL同集);partially_cancelled
# 是终态(部分成交后余量已撤),此前守卫漏列可被改写复活。
TERMINAL_ORDER_STATUSES = frozenset({
    'filled', 'cancelled', 'partially_cancelled', 'rejected',
    'expired', 'failed'})
KNOWN_ORDER_STATUSES = TERMINAL_ORDER_STATUSES | frozenset({
    'pending', 'submitted', 'partially_filled', 'cancel_pending'})


def get_order_repository(service_container: Optional[ServiceContainer] = None,
                         event_bus: Optional[EventBus] = None) -> 'OrderRepository':
    """获取订单仓储单例 (模块级懒加载, 线程安全)

    首次调用时构造并缓存实例, 后续调用 (含无参) 返回同一实例,
    保证缓存 (OrderCache) 一致性。
    """
    global _order_repository_instance
    with _order_repository_lock:
        # R5: 后传入的不同container/event_bus不得静默忽略(写读落不同DB)
        if _order_repository_instance is not None and (
                (service_container is not None and
                 _order_repository_instance.service_container is not service_container) or
                (event_bus is not None and
                 _order_repository_instance.event_bus is not event_bus)):
            _order_repository_instance = OrderRepository(service_container, event_bus)
        elif _order_repository_instance is None:
            _order_repository_instance = OrderRepository(service_container, event_bus)
    return _order_repository_instance


class OrderRepository:
    """订单仓储"""

    def __init__(self, service_container: ServiceContainer, event_bus: EventBus):
        self.service_container = service_container
        self.event_bus = event_bus
        
        self.asset_db_manager = AssetSeparatedDatabaseManager.get_instance()

        # 初始化订单缓存
        self.cache = OrderCache(ttl_seconds=300)
        self.last_query_error = None  # 查询失败标记, 空结果不得冒充真无单

        logger.info("订单仓储初始化完成")

    def _publish_safe(self, event_name, **kwargs):
        """业务已提交后的通知发布:异常只记标记,不翻转成败防重试双写/双下单。"""
        try:
            receipt = self.event_bus.publish(event_name, **kwargs)
            from core.bool_parsing import receipt_delivered as _rd
            if not _rd(receipt):
                self.last_publish_error = f"{event_name}: receipt={receipt!r}"
            elif receipt is False:
                self.last_publish_error = f"{event_name}: publish_rejected"
            else:
                self.last_publish_error = None
            return receipt
        except Exception as e:
            self.last_publish_error = f"{event_name}: {e}"
            logger.error(f"事件发布失败(业务已提交不翻转): {event_name}: {e}")
            return None

    def _get_database_pool_name(self, asset_type: AssetType) -> str:
        """根据资产类型获取数据库名称"""
        return f"{asset_type.value.lower()}_orders"

    @staticmethod
    def _order_asset_types():
        """实际建池的订单资产类型(迭代109)。

        AssetType 共17类但 DatabaseService 只为13类建 {asset}_orders 池
        (STOCK_H/SECTOR/INDUSTRY_SECTOR/CONCEPT_SECTOR 无池);跨池遍历
        全部枚举会在缺池处抛 ValueError,无 asset_type 的查单/活跃单/
        幂等扫描恒失败。只遍历建池清单;清单未初始化(mock/未启动)
        时退回全枚举保持旧行为。
        """
        try:
            from core.services.database_service import DatabaseService
            _supported = DatabaseService._ORDER_SUPPORTED_ASSET_TYPES
        except Exception:
            _supported = None
        if _supported:
            return [a for a in AssetType if a in _supported]
        return list(AssetType)


    @staticmethod
    def _affected_rows(result) -> Optional[int]:
        """从 execute_query 返回判定影响行数; 无法判定返回 None。
        DuckDB UPDATE 返回 [(count,)]/游标 fetchone, sqlite 游标 rowcount。"""
        if isinstance(result, bool):
            return None
        if isinstance(result, int):
            return result if result >= 0 else None
        rc = getattr(result, 'rowcount', None)
        if isinstance(rc, int) and rc >= 0:
            return rc
        rows = result
        if hasattr(result, 'fetchall'):
            try:
                rows = result.fetchall()
            except Exception:
                return None
        if isinstance(rows, (list, tuple)) and len(rows) == 1:
            row = rows[0]
            if isinstance(row, (list, tuple)) and len(row) == 1 and isinstance(row[0], int):
                return row[0]
            if isinstance(row, int):
                return row
        return None


    _TERMINAL = TERMINAL_ORDER_STATUSES
    _KNOWN = KNOWN_ORDER_STATUSES
    _RANK = {'pending': 0, 'submitted': 1, 'partially_filled': 2}
    _KEY_FIELDS = ('stock_code', 'order_price', 'order_quantity',
                   'filled_price', 'filled_quantity', 'commission', 'user_id',
                   'account_id', 'strategy_id', 'asset_type', 'order_type',
                   'order_category', 'tags', 'metadata', 'error_message',
                   'error_code', 'stop_price', 'execute_time',
                   'contract_multiplier', 'margin_ratio', 'strike_price',
                   'expiry_date', 'option_type')

    def _guard_order_update(self, db_service, order, pool_name) -> bool:
        ok, _cur = self._guard_order_update_snapshot(db_service, order, pool_name)
        return ok

    def _guard_order_update_snapshot(self, db_service, order, pool_name):
        """守卫+返回预检快照供UPDATE CAS(迭代102: 预检与写之间TOCTOU)。"""
        """终态同状态不得改写关键字段;状态不得倒退;成交量不得超委托量。"""
        try:
            d = order.to_dict()
            fq, oq = d.get('filled_quantity') or 0, d.get('order_quantity') or 0
            import math as _m
            if not (isinstance(fq,(int,float)) and _m.isfinite(float(fq))
                    and isinstance(oq,(int,float)) and _m.isfinite(float(oq))):
                logger.error(f"成交/委托量非有限拒绝更新: {order.order_id} {fq!r}/{oq!r}")
                return False, None
            if fq > oq:
                logger.error(f"成交量超委托量拒绝更新: {order.order_id} {fq}>{oq}")
                return False, None
            rows = db_service.fetch_all(
                "SELECT order_status, stock_code, order_price, order_quantity,"
                " filled_price, filled_quantity, commission, user_id, account_id,"
                " strategy_id, asset_type, order_type, order_category, tags, metadata,"
                " error_message, error_code, stop_price, execute_time,"
                " contract_multiplier, margin_ratio, strike_price, expiry_date, option_type,"
                " update_time"
                " FROM orders WHERE order_id = ?",
                [order.order_id], pool_name=pool_name)
            if not rows:
                return True, None  # 不存在交零行守卫判定
            cur = rows[0]
            cur_status = str(cur.get('order_status') or '').strip().lower()
            new_status = str(d.get('order_status') or '').strip().lower()
            # iter222: 未知状态fail-closed——库中脏状态/新状态拼写
            # 不得按非终态放行改写(此前未知cur走非终态分支可复活)
            if cur_status not in self._KNOWN or new_status not in self._KNOWN:
                logger.error(
                    f"订单状态未知拒绝更新: {order.order_id} "
                    f"{cur_status!r}->{new_status!r}")
                return False, None
            if cur_status in self._TERMINAL:
                if new_status != cur_status:
                    logger.error(f"终态订单状态变更拒绝: {order.order_id} {cur_status}->{new_status}")
                    return False, None
                for f in self._KEY_FIELDS:
                    cv, nv = cur.get(f), d.get(f)
                    if f in ('tags', 'metadata'):
                        def _norm(v):
                            if isinstance(v, str):
                                try:
                                    from core.strict_json import strict_json_loads as _sjl
                                    return _sjl(v)
                                except Exception: return v
                            return v if v is not None else ([] if f == 'tags' else {})
                        cv, nv = _norm(cv), _norm(nv)
                    if isinstance(cv, (int, float)) and isinstance(nv, (int, float)) and not isinstance(cv,bool) and not isinstance(nv,bool):
                        import math as _m2
                        if not (_m2.isfinite(float(cv)) and _m2.isfinite(float(nv))) or abs(float(cv) - float(nv)) > 1e-9:
                            logger.error(f"终态订单关键字段改写拒绝: {order.order_id} {f}")
                            return False, None
                    elif cv != nv or type(cv) is not type(nv) and not (cv is None and nv is None):
                        logger.error(f"终态订单关键字段改写拒绝: {order.order_id} {f}")
                        return False, None
            else:
                # 非终态身份字段不可改写防串号;已报单价量不可改(改单走新单)
                _lock = ['stock_code','user_id','account_id','strategy_id',
                         'asset_type','order_type','order_category']
                if cur_status != 'pending':
                    _lock += ['order_price','order_quantity']
                for f in _lock:
                    cv, nv = cur.get(f), d.get(f)
                    if isinstance(cv,(int,float)) and isinstance(nv,(int,float)) and not isinstance(cv,bool) and not isinstance(nv,bool):
                        if abs(float(cv)-float(nv)) > 1e-9:
                            logger.error(f"非终态订单身份字段改写拒绝: {order.order_id} {f}")
                            return False, None
                    elif cv != nv:
                        logger.error(f"非终态订单身份字段改写拒绝: {order.order_id} {f}")
                        return False, None
                # 陈旧副本不得覆盖较新状态
                _cu, _nu = cur.get('update_time'), d.get('update_time')
                if _cu and _nu:
                    from datetime import datetime as _dt, timezone as _tz
                    def _parse(_v):
                        _x=_dt.fromisoformat(str(_v).replace('Z','+00:00'))
                        return _x if _x.tzinfo else _x.replace(tzinfo=_tz.utc)
                    try:
                        if _parse(_nu) < _parse(_cu):
                            logger.error(f"陈旧订单更新拒绝: {order.order_id}")
                            return False, None
                    except Exception:
                        logger.error(f"订单update_time解析失败拒绝: {order.order_id}")
                        return False, None
            # 迭代129: 通用整行更新不得回滚资金台账单调量(陈旧副本刷update_time绕过)
            try:
                # 严格解析:metadata 重复键藏台账回滚拒绝(迭代212)
                _cm = __import__('core.strict_json', fromlist=['strict_json_loads']).strict_json_loads(cur.get('metadata') or '{}') if isinstance(cur.get('metadata'), str) else (cur.get('metadata') or {})
                _nm = d.get('metadata') or {}
                for _k in ('reserved_released','reserved_settled','sell_settled_qty','reserved_amount','margin_held_amount','restricted_proceeds_amount','close_settled_qty'):
                    _cv, _nv = _cm.get(_k), _nm.get(_k)
                    if isinstance(_cv,(int,float)) and not isinstance(_cv,bool):
                        if not isinstance(_nv,(int,float)) or isinstance(_nv,bool) or float(_nv) < float(_cv) - 1e-9:
                            logger.error(f"订单台账回滚拒绝: {order.order_id} {_k} {_cv}->{_nv}")
                            return False, None
                if fq == float(cur.get('filled_quantity') or 0):
                    _cfp, _nfp = cur.get('filled_price'), d.get('filled_price')
                    if isinstance(_cfp,(int,float)) and _cfp and (not isinstance(_nfp,(int,float)) or abs(float(_nfp)-float(_cfp))>1e-9):
                        logger.error(f"成交量未变改写成交价拒绝: {order.order_id}")
                        return False, None
            except (ValueError, TypeError):
                logger.error(f"订单metadata解析失败拒绝更新: {order.order_id}")
                return False, None
            if cur_status not in self._TERMINAL and (cur.get('filled_quantity') is not None
                    and fq < float(cur.get('filled_quantity') or 0)):
                logger.error(f"成交量倒退拒绝: {order.order_id} {cur.get('filled_quantity')}->{fq}")
                return False, None
            elif cur_status != new_status:
                from core.trading.order_models import VALID_TRANSITIONS, OrderStatus as _OS
                try:
                    _allowed={s.value for s in VALID_TRANSITIONS.get(_OS(cur_status),set())}
                except Exception:
                    _allowed=set()
                # 落盘更新允许跳过中间态的真实回报(如pending直达filled须有满量成交)
                _jump_ok = (new_status=='filled' and fq>=float(cur.get('order_quantity') or 0)>0) or \
                    (new_status=='partially_filled' and 0<fq<float(cur.get('order_quantity') or 0)) or \
                    (new_status=='partially_cancelled'
                     and cur_status in ('submitted', 'partially_filled')
                     and 0<fq<float(cur.get('order_quantity') or 0)) or \
                    (new_status=='cancel_pending'
                     and cur_status in ('submitted', 'partially_filled')) or \
                    (cur_status=='cancel_pending'
                     and new_status in ('cancelled', 'partially_cancelled',
                                        'filled', 'partially_filled'))
                if new_status not in _allowed and not _jump_ok:
                    logger.error(f"订单状态非法迁移拒绝: {order.order_id} {cur_status}->{new_status}")
                    return False, None
            return True, cur
        except Exception as e:
            logger.error(f"订单更新守卫异常,fail-closed拒绝: {e}")
            return False, None


    @staticmethod
    def _cas_clause(cur):
        """预检快照CAS条件(迭代102): 状态/update_time/身份/成交量任一被并发改写则零行。"""
        if not cur:
            return '', []
        parts, params = [], []
        for f in ('order_status','update_time','stock_code','user_id','account_id',
                  'strategy_id','asset_type','order_type','order_category',
                  'metadata','tags','filled_price','commission'):
            parts.append(f"({f} = ? OR ({f} IS NULL AND ? IS NULL))")
            params += [cur.get(f), cur.get(f)]
        if str(cur.get('order_status') or '') != 'pending':
            for f in ('order_price','order_quantity'):
                parts.append(f"({f} = ? OR ({f} IS NULL AND ? IS NULL))")
                params += [cur.get(f), cur.get(f)]
        parts.append("COALESCE(filled_quantity,0) = ?")
        params.append(cur.get('filled_quantity') or 0)
        return ' AND ' + ' AND '.join(parts), params

    def save_order(self, order: Order) -> bool:
        """保存订单（带重试机制）"""
        max_retries = 3
        retry_delay = 0.5  # 秒
        
        for attempt in range(max_retries):
            try:
                from core.services.database_service import DatabaseService
                db_service = self.service_container.resolve(DatabaseService)

                order_data = order.to_dict()

                sql = """
                INSERT INTO orders (
                    order_id, strategy_id, asset_type, stock_code, order_type, order_category,
                    order_price, order_quantity, order_status, create_time, update_time,
                    execute_time, filled_quantity, filled_price, commission, error_message,
                    error_code, stop_price, user_id, account_id, tags, metadata,
                    contract_multiplier, margin_ratio, strike_price, expiry_date, option_type
                ) VALUES (
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?
                )
                """

                params = [
                    order_data['order_id'],
                    order_data['strategy_id'],
                    order_data['asset_type'],
                    order_data['stock_code'],
                    order_data['order_type'],
                    order_data['order_category'],
                    order_data['order_price'],
                    order_data['order_quantity'],
                    order_data['order_status'],
                    order_data['create_time'],
                    order_data['update_time'],
                    order_data['execute_time'],
                    order_data['filled_quantity'],
                    order_data['filled_price'],
                    order_data['commission'],
                    order_data['error_message'],
                    order_data['error_code'],
                    order_data['stop_price'],
                    order_data['user_id'],
                    order_data['account_id'],
                    json.dumps(order_data['tags'] or [], allow_nan=False),
                    json.dumps(order_data['metadata'] or {}, allow_nan=False),
                    order_data['contract_multiplier'],
                    order_data['margin_ratio'],
                    order_data['strike_price'],
                    order_data['expiry_date'],
                    order_data['option_type']
                ]

                pool_name = self._get_database_pool_name(order.asset_type)
                logger.debug(f"准备保存订单到数据池: {pool_name} (尝试 {attempt + 1}/{max_retries})")
                
                _res = db_service.execute_query(sql, params, pool_name=pool_name)
                if self._affected_rows(_res) in (0, None):
                    # 已落盘但行数未知时重试INSERT撞主键后报失败,
                    # 上层换新order_id重建致重复单:先回查确认
                    try:
                        _exist = self.get_order(order.order_id, raise_on_error=True)
                    except Exception:
                        _exist = None
                    if _exist is not None:
                        if not self._same_order_identity(_exist, order):
                            logger.error(f"同order_id内容不一致拒绝假成功: {order.order_id}")
                            return False
                        logger.warning(f"订单已落盘(行数未知回查确认): {order.order_id}")
                        self.cache.update(order)
                        return True
                    raise RuntimeError(f"订单落盘零行/无法判定: {order.order_id}")

                logger.info(f"订单保存成功: {order.order_id} → {pool_name}")
                self._publish_safe('order_saved', order_id=order.order_id)
                return True

            except Exception as e:
                # 迭代101: 已提交但抛异常时先回查, 存在即成功。否则重试撞
                # 主键报失败留孤儿单, 上层换order_id重复建单。
                try:
                    _exist2 = self.get_order(order.order_id, raise_on_error=True)
                except Exception:
                    _exist2 = None
                if _exist2 is not None and self._same_order_identity(_exist2, order):
                    logger.warning(f"订单已落盘(异常回查确认): {order.order_id}")
                    self.cache.update(order)
                    return True
                if _exist2 is not None:
                    logger.error(f"同order_id内容不一致拒绝假成功: {order.order_id}")
                    return False
                pool_name = self._get_database_pool_name(order.asset_type) if hasattr(order, 'asset_type') else 'unknown'
                
                if attempt < max_retries - 1:
                    logger.warning(f"保存订单失败 (尝试 {attempt + 1}/{max_retries}): {order.order_id} - {e}")
                    logger.warning(f"将在 {retry_delay} 秒后重试...")
                    import time
                    time.sleep(retry_delay)
                    retry_delay *= 2  # 指数退避
                else:
                    logger.error(f"保存订单失败 (已重试 {max_retries} 次): {order.order_id} ({order.asset_type.value if hasattr(order, 'asset_type') else 'unknown'}) - {e}")
                    logger.error(f"订单详细信息:")
                    logger.error(f"  order_id: {order.order_id if hasattr(order, 'order_id') else 'unknown'}")
                    logger.error(f"  stock_code: {order.stock_code if hasattr(order, 'stock_code') else 'unknown'}")
                    logger.error(f"  order_type: {order.order_type.value if hasattr(order, 'order_type') else 'unknown'}")
                    logger.error(f"  order_quantity: {order.order_quantity if hasattr(order, 'order_quantity') else 'unknown'}")
                    logger.error(f"  order_price: {order.order_price if hasattr(order, 'order_price') else 'unknown'}")
                    logger.error(f"  account_id: {order.account_id if hasattr(order, 'account_id') else 'unknown'}")
                    logger.error(f"  strategy_id: {order.strategy_id if hasattr(order, 'strategy_id') else 'unknown'}")
                    logger.error(f"  asset_type: {order.asset_type.value if hasattr(order, 'asset_type') else 'unknown'}")
                    logger.error(f"  数据池: {pool_name}")
                    logger.error(f"可能原因：")
                    logger.error(f"  1. 数据库连接失败")
                    logger.error(f"  2. 数据表不存在")
                    logger.error(f"  3. 数据库事务失败")
                    logger.error(f"  4. 数据类型不匹配")
                    logger.error(f"  5. 约束冲突（如订单ID重复）")
                    logger.error(f"  6. 数据池未正确初始化")
                    
                    # 发布订单保存失败事件
                    self._publish_safe('order_save_failed', 
                        order_id=order.order_id,
                        error=str(e),
                        pool_name=pool_name
                    )
                    return False

    def save_orders_batch(self, orders: List[Order]) -> Dict[str, bool]:
        """
        批量保存订单（性能优化）

        Args:
            orders: 订单列表

        Returns:
            Dict[str, bool]: 保存结果字典，key为order_id，value为是否成功
        """
        try:
            from core.services.database_service import DatabaseService
            db_service = self.service_container.resolve(DatabaseService)

            results = {}
            success_count = 0
            failed_count = 0

            # 按资产类型分组
            orders_by_asset_type: Dict[AssetType, List[Order]] = {}
            for order in orders:
                if order.asset_type not in orders_by_asset_type:
                    orders_by_asset_type[order.asset_type] = []
                orders_by_asset_type[order.asset_type].append(order)

            # 按资产类型批量保存
            for asset_type, asset_orders in orders_by_asset_type.items():
                pool_name = self._get_database_pool_name(asset_type)

                try:
                    # 准备批量插入数据
                    sql = """
                    INSERT INTO orders (
                        order_id, strategy_id, asset_type, stock_code, order_type, order_category,
                        order_price, order_quantity, order_status, create_time, update_time,
                        execute_time, filled_quantity, filled_price, commission, error_message,
                        error_code, stop_price, user_id, account_id, tags, metadata,
                        contract_multiplier, margin_ratio, strike_price, expiry_date, option_type
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?
                    )
                    """

                    params_list = []
                    for order in asset_orders:
                        order_data = order.to_dict()
                        params = [
                            order_data['order_id'],
                            order_data['strategy_id'],
                            order_data['asset_type'],
                            order_data['stock_code'],
                            order_data['order_type'],
                            order_data['order_category'],
                            order_data['order_price'],
                            order_data['order_quantity'],
                            order_data['order_status'],
                            order_data['create_time'],
                            order_data['update_time'],
                            order_data['execute_time'],
                            order_data['filled_quantity'],
                            order_data['filled_price'],
                            order_data['commission'],
                            order_data['error_message'],
                            order_data['error_code'],
                            order_data['stop_price'],
                            order_data['user_id'],
                            order_data['account_id'],
                            json.dumps(order_data['tags'] or [], allow_nan=False),
                            json.dumps(order_data['metadata'] or {}, allow_nan=False),
                            order_data['contract_multiplier'],
                            order_data['margin_ratio'],
                            order_data['strike_price'],
                            order_data['expiry_date'],
                            order_data['option_type']
                        ]
                        params_list.append(params)

                    # 逐单执行逐单回执:部分落盘不得全组报失败诱发重试撞主键
                    for order, params in zip(asset_orders, params_list):
                        try:
                            _res = db_service.execute_query(sql, params, pool_name=pool_name)
                            if self._affected_rows(_res) in (0, None):
                                # 迭代101: 行数未知回查确认, 已落盘按成功
                                _ex = None
                                try:
                                    _ex = self.get_order(order.order_id, raise_on_error=True)
                                except Exception:
                                    _ex = None
                                if _ex is None:
                                    raise RuntimeError("插入零行/行数未知")
                                if not self._same_order_identity(_ex, order):
                                    raise RuntimeError("同order_id内容不一致拒绝假成功")
                            self.cache.update(order)
                            results[(str(getattr(order.asset_type,'value',order.asset_type)), order.account_id, order.order_id)] = True
                            success_count += 1
                        except Exception as e:
                            logger.error(f"批量保存单笔失败 {order.order_id}: {e}")
                            results[(str(getattr(order.asset_type,'value',order.asset_type)), order.account_id, order.order_id)] = False
                            failed_count += 1

                except Exception as e:
                    logger.error(f"批量保存订单失败: {pool_name} - {e}")
                    for order in asset_orders:
                        if (str(getattr(order.asset_type,'value',order.asset_type)), order.account_id, order.order_id) not in results:
                            results[(str(getattr(order.asset_type,'value',order.asset_type)), order.account_id, order.order_id)] = False
                            failed_count += 1

            logger.info(f"批量保存订单完成: 成功 {success_count}, 失败 {failed_count}")
            return results

        except Exception as e:
            logger.error(f"批量保存订单异常: {e}")
            return {(str(getattr(o.asset_type,'value',o.asset_type)), o.account_id, o.order_id): False for o in orders}

    def claim_order_submitted(self, order: Order) -> bool:
        """原子 claim(迭代118 P0): 仅 DB 当前 PENDING 可迁 SUBMITTED。

        跨实例/进程重复 submit 时只有一个 UPDATE 命中,零行即已被
        claim/终态,调用方禁止 dispatch。CAS 预检只防覆盖不作 claim。
        """
        try:
            from core.services.database_service import DatabaseService
            db_service = self.service_container.resolve(DatabaseService)
            pool_name = self._get_database_pool_name(order.asset_type)
            _d = order.to_dict()
            _res = db_service.execute_query(
                # claim 只迁状态,绝不整包覆盖 metadata/tags:
                # 陈旧副本会抹掉并发写入的台账键(reserved_released等)
                "UPDATE orders SET order_status='submitted',"
                " update_time=MAX(COALESCE(update_time,''), ?)"
                " WHERE order_id=?"
                " AND order_status='pending'"
                " AND account_id IS ? AND user_id IS ? AND stock_code IS ?"
                " AND strategy_id IS ? AND asset_type IS ? AND order_type IS ?"
                " AND order_category IS ? AND order_quantity IS ?"
                " AND COALESCE(filled_quantity,0) IS ? AND stop_price IS ?"
                " AND ABS(order_price-?)<1e-9",
                [_d['update_time'],
                 order.order_id, _d['account_id'], _d['user_id'],
                 _d['stock_code'], _d['strategy_id'], _d['asset_type'],
                 _d['order_type'], _d['order_category'],
                 _d['order_quantity'], int(_d.get('filled_quantity') or 0),
                 _d.get('stop_price'), float(_d['order_price'])],
                pool_name=pool_name)
            if self._affected_rows(_res) in (0, None):
                logger.error(f"订单claim零行拒绝重复报单: {order.order_id}")
                self.last_query_error = 'claim_conflict'
                return False
            self.cache.update(order)
            return True
        except Exception as e:
            logger.error(f"订单claim异常拒绝报单: {e}")
            self.last_query_error = 'claim_failed'
            return False

    def update_order(self, order: Order) -> bool:
        """更新订单"""
        try:
            from core.services.database_service import DatabaseService
            db_service = self.service_container.resolve(DatabaseService)

            order_data = order.to_dict()

            sql = """
            UPDATE orders SET
                strategy_id = ?,
                asset_type = ?,
                stock_code = ?,
                order_type = ?,
                order_category = ?,
                order_price = ?,
                order_quantity = ?,
                order_status = ?,
                update_time = ?,
                execute_time = ?,
                filled_quantity = ?,
                filled_price = ?,
                commission = ?,
                error_message = ?,
                error_code = ?,
                stop_price = ?,
                user_id = ?,
                account_id = ?,
                tags = ?,
                metadata = ?,
                contract_multiplier = ?,
                margin_ratio = ?,
                strike_price = ?,
                expiry_date = ?,
                option_type = ?
            WHERE order_id = ?
              AND (order_status NOT IN ('filled','cancelled','partially_cancelled','rejected','expired','failed')
                   OR order_status = ?)
              AND COALESCE(filled_quantity,0) <= ?
              AND ? <= order_quantity
              AND (order_status NOT IN ('filled','cancelled','partially_cancelled','rejected','expired','failed')
                   OR (COALESCE(metadata,'{}') = ? AND COALESCE(tags,'[]') = ?))
            """

            params = [
                order_data['strategy_id'],
                order_data['asset_type'],
                order_data['stock_code'],
                order_data['order_type'],
                order_data['order_category'],
                order_data['order_price'],
                order_data['order_quantity'],
                order_data['order_status'],
                order_data['update_time'],
                order_data['execute_time'],
                order_data['filled_quantity'],
                order_data['filled_price'],
                order_data['commission'],
                order_data['error_message'],
                order_data['error_code'],
                order_data['stop_price'],
                order_data['user_id'],
                order_data['account_id'],
                json.dumps(order_data['tags'] or [], allow_nan=False),
                json.dumps(order_data['metadata'] or {}, allow_nan=False),
                order_data['contract_multiplier'],
                order_data['margin_ratio'],
                order_data['strike_price'],
                order_data['expiry_date'],
                order_data['option_type'],
                order_data['order_id'],
                order_data['order_status'],
                order_data['filled_quantity'] or 0,
                order_data['filled_quantity'] or 0,
                json.dumps(order_data['metadata'] or {}, allow_nan=False),
                json.dumps(order_data['tags'] or [], allow_nan=False)
            ]

            pool_name = self._get_database_pool_name(order.asset_type)
            _ok, _cur = self._guard_order_update_snapshot(db_service, order, pool_name)
            if not _ok:
                return False
            _cas, _cas_params = self._cas_clause(_cur)
            _res = db_service.execute_query(sql + _cas, params + _cas_params, pool_name=pool_name)
            if self._affected_rows(_res) in (0, None):
                logger.error(f"订单更新零行/行数未知(不存在/终态守卫拒绝): {order.order_id}")
                return False

            # 更新缓存
            self.cache.update(order)

            logger.info(f"订单更新成功: {order.order_id} → {pool_name}")
            self._publish_safe('order_updated', order_id=order.order_id)
            return True

        except Exception as e:
            logger.error(f"更新订单失败: {e}")
            return False

    _LEDGER_KEYS = ('reserved_amount', 'reserved_released', 'reserved_settled',
                    'sell_settled_qty', 'reserved_margin_amount',
                    'reserved_fee_estimate', 'margin_held_amount',
                    'restricted_proceeds_amount', 'close_entry_value',
                    'close_margin_amount', 'close_restricted_amount',
                    'close_settled_qty', 'reserved_funds_model',
                    'funds_model_degraded',
                    'funds_reserved_verified', 'persist_pending',
                    'reconciliation_required')

    def update_order_ledger_metadata(self, order) -> bool:
        """只更新资金台账 metadata(迭代101/102 CAS合并)。

        只允许台账白名单键变更,其余键以DB现值为准合并而非整包覆盖;
        UPDATE带旧metadata CAS,零行回读重试(并发时reserved_*取max防
        台账倒退致重复解冻/结算;无并发的回滚减小仍放行)。
        不改状态/价量/身份字段,终态不可复活。
        """
        try:
            if not getattr(order, 'account_id', None):
                logger.error('台账账户未知拒绝,防串改同order_id他账户行')
                self.last_query_error = 'ledger_no_account'; return False
            from core.services.database_service import DatabaseService
            db_service = self.service_container.resolve(DatabaseService)
            pool_name = self._get_database_pool_name(order.asset_type)
            _incoming = order.metadata or {}
            import math as _m
            for _k in self._LEDGER_KEYS:
                if _k not in _incoming: continue
                _v=_incoming[_k]
                if _k in ('reserved_amount','reserved_released','reserved_settled','sell_settled_qty','reserved_margin_amount','reserved_fee_estimate','margin_held_amount','restricted_proceeds_amount','close_entry_value','close_margin_amount','close_restricted_amount','close_settled_qty'):
                    if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v) or _v<0:
                        logger.error(f'台账金额坏值拒绝: {_k}={_v!r}'); self.last_query_error='ledger_bad_value'; return False
                elif _k in ('reserved_funds_model','funds_model_degraded'):
                    from core.trading.order_models import FUNDS_MODELS as _FM
                    if not isinstance(_v,str) or (_k=='reserved_funds_model' and _v not in _FM):
                        logger.error(f'台账资金模型坏值拒绝: {_k}={_v!r}'); self.last_query_error='ledger_bad_value'; return False
                elif not isinstance(_v,bool):
                    logger.error(f'台账布尔坏值拒绝: {_k}={_v!r}'); self.last_query_error='ledger_bad_value'; return False
            for _attempt in range(3):
                rows = db_service.fetch_all(
                    "SELECT metadata, account_id FROM orders WHERE order_id = ? AND account_id = ?",
                    [order.order_id, order.account_id], pool_name=pool_name)
                if not rows:
                    logger.error(f"台账metadata订单不存在: {order.order_id}")
                    return False
                if len(rows) > 1:
                    logger.error('台账同账户同order_id多行歧义拒绝待对账')
                    self.last_query_error = 'ledger_ambiguous_rows'; return False
                _raw = rows[0].get('metadata')
                try:
                    # 严格解析:重复键/非有限 metadata 按损坏拒绝覆写
                    _old = __import__('core.strict_json', fromlist=['strict_json_loads']).strict_json_loads(_raw) if isinstance(_raw, str) else (_raw or {})
                except Exception:
                    _old = None
                if not isinstance(_old, dict):
                    # 存量 metadata 损坏/非 dict:静默清零覆写会抹掉
                    # reserved_released/settled 致重复解冻/结算(迭代109 P0),
                    # 拒绝覆写待对账,不报成功
                    logger.error(f"台账metadata损坏拒绝覆写待对账: {order.order_id}")
                    self.last_query_error = 'ledger_metadata_corrupt'
                    return False
                _merged = dict(_old)
                for _k in self._LEDGER_KEYS:
                    if _k in _incoming:
                        _v = _incoming[_k]
                        if _attempt and _k in ('reserved_released', 'reserved_settled', 'sell_settled_qty', 'margin_held_amount', 'restricted_proceeds_amount', 'close_settled_qty'):
                            _ov=_old.get(_k) or 0
                            if isinstance(_ov,bool) or not isinstance(_ov,(int,float)):
                                logger.error('台账存量金额坏值拒绝待对账'); return False
                            _v = max(float(_ov), float(_v or 0))
                        _merged[_k] = _v
                    elif _k == 'persist_pending':
                        _merged.pop(_k, None)
                _res = db_service.execute_query(
                    "UPDATE orders SET metadata = ? WHERE order_id = ? AND account_id = ?"
                    " AND COALESCE(metadata,'{}') = ?",
                    [json.dumps(_merged, allow_nan=False), order.order_id, order.account_id,
                     _raw if isinstance(_raw, str) else json.dumps(_old, allow_nan=False)],
                    pool_name=pool_name)
                if self._affected_rows(_res) == 1:
                    order.metadata = _merged
                    self.cache.update(order)
                    return True
            logger.error(f"台账metadata CAS重试耗尽待对账: {order.order_id}")
            return False
        except Exception as e:
            logger.error(f"台账metadata更新失败: {e}")
            return False

    def update_orders_batch(self, orders: List[Order]) -> Dict[str, bool]:
        """
        批量更新订单

        Args:
            orders: 订单列表

        Returns:
            Dict[str, bool]: 更新结果字典，key为order_id，value为是否成功
        """
        try:
            from core.services.database_service import DatabaseService
            db_service = self.service_container.resolve(DatabaseService)

            results = {}
            success_count = 0
            failed_count = 0

            # 按资产类型分组
            orders_by_asset_type: Dict[AssetType, List[Order]] = {}
            for order in orders:
                if order.asset_type not in orders_by_asset_type:
                    orders_by_asset_type[order.asset_type] = []
                orders_by_asset_type[order.asset_type].append(order)

            # 按资产类型批量更新
            for asset_type, asset_orders in orders_by_asset_type.items():
                pool_name = self._get_database_pool_name(asset_type)

                for order in asset_orders:
                    try:
                        order_data = order.to_dict()

                        sql = """
                        UPDATE orders SET
                            strategy_id = ?,
                            asset_type = ?,
                            stock_code = ?,
                            order_type = ?,
                            order_category = ?,
                            order_price = ?,
                            order_quantity = ?,
                            order_status = ?,
                            update_time = ?,
                            execute_time = ?,
                            filled_quantity = ?,
                            filled_price = ?,
                            commission = ?,
                            error_message = ?,
                            error_code = ?,
                            stop_price = ?,
                            user_id = ?,
                            account_id = ?,
                            tags = ?,
                            metadata = ?,
                            contract_multiplier = ?,
                            margin_ratio = ?,
                            strike_price = ?,
                            expiry_date = ?,
                            option_type = ?
                        WHERE order_id = ?
                          AND (order_status NOT IN ('filled','cancelled','partially_cancelled','rejected','expired','failed')
                               OR order_status = ?)
                          AND COALESCE(filled_quantity,0) <= ?
                          AND ? <= order_quantity
                          AND (order_status NOT IN ('filled','cancelled','partially_cancelled','rejected','expired','failed')
                               OR (COALESCE(metadata,'{}') = ? AND COALESCE(tags,'[]') = ?))
                        """

                        params = [
                            order_data['strategy_id'],
                            order_data['asset_type'],
                            order_data['stock_code'],
                            order_data['order_type'],
                            order_data['order_category'],
                            order_data['order_price'],
                            order_data['order_quantity'],
                            order_data['order_status'],
                            order_data['update_time'],
                            order_data['execute_time'],
                            order_data['filled_quantity'],
                            order_data['filled_price'],
                            order_data['commission'],
                            order_data['error_message'],
                            order_data['error_code'],
                            order_data['stop_price'],
                            order_data['user_id'],
                            order_data['account_id'],
                            json.dumps(order_data['tags'] or [], allow_nan=False),
                            json.dumps(order_data['metadata'] or {}, allow_nan=False),
                            order_data['contract_multiplier'],
                            order_data['margin_ratio'],
                            order_data['strike_price'],
                            order_data['expiry_date'],
                            order_data['option_type'],
                            order_data['order_id'],
                            order_data['order_status'],
                            order_data['filled_quantity'] or 0,
                            order_data['filled_quantity'] or 0,
                            json.dumps(order_data['metadata'] or {}, allow_nan=False),
                            json.dumps(order_data['tags'] or [], allow_nan=False)
                        ]

                        _ok, _cur = self._guard_order_update_snapshot(db_service, order, pool_name)
                        if not _ok:
                            results[(str(getattr(order.asset_type,'value',order.asset_type)), order.account_id, order.order_id)] = False
                            failed_count += 1
                            continue
                        _cas, _cas_params = self._cas_clause(_cur)
                        _res = db_service.execute_query(sql + _cas, params + _cas_params, pool_name=pool_name)
                        if self._affected_rows(_res) in (0, None):
                            logger.error(f"批量更新订单零行(不存在): {order.order_id}")
                            results[(str(getattr(order.asset_type,'value',order.asset_type)), order.account_id, order.order_id)] = False
                            failed_count += 1
                            continue

                        # 更新缓存
                        self.cache.update(order)

                        results[(str(getattr(order.asset_type,'value',order.asset_type)), order.account_id, order.order_id)] = True
                        success_count += 1

                    except Exception as e:
                        logger.error(f"批量更新订单失败: {order.order_id} - {e}")
                        results[(str(getattr(order.asset_type,'value',order.asset_type)), order.account_id, order.order_id)] = False
                        failed_count += 1

            logger.info(f"批量更新订单完成: 成功 {success_count}, 失败 {failed_count}")
            return results

        except Exception as e:
            logger.error(f"批量更新订单异常: {e}")
            return {(str(getattr(o.asset_type,'value',o.asset_type)), o.account_id, o.order_id): False for o in orders}

    def get_order(self, order_id: str, asset_type: Optional[AssetType] = None, use_cache: bool = True, raise_on_error: bool = False, account_id: Optional[str] = None) -> Optional[Order]:
        self.last_query_error = None
        """
        获取订单

        Args:
            order_id: 订单ID
            asset_type: 资产类型（可选）
            use_cache: 是否使用缓存，默认True

        Returns:
            Optional[Order]: 订单对象
        """
        try:
            # 身份入参校验:空/非字符串不得被真值判断丢弃后扩大作用域
            if not isinstance(order_id, str) or not order_id.strip():
                raise ValueError(f'order_id须非空字符串: {order_id!r}')
            if account_id is not None and (
                    not isinstance(account_id, str) or not account_id.strip()):
                raise ValueError(f'account_id须非空字符串或None: {account_id!r}')
            if asset_type is not None and not isinstance(asset_type, AssetType):
                if isinstance(asset_type, str) and asset_type.strip():
                    asset_type = AssetType(asset_type.strip())
                else:
                    raise ValueError(f'asset_type须AssetType枚举或None: {asset_type!r}')
            order_id = order_id.strip()
            if account_id is not None:
                account_id = account_id.strip()

            def _identity_mismatch(_oid, _acct, _atype, _expected_atype):
                # DB/缓存返回行身份与请求全互核:错单不得返回/入缓存毒化
                if not isinstance(_oid, str) or _oid.strip() != order_id:
                    return f'order_id_mismatch: requested={order_id!r} row={_oid!r}'
                if account_id is not None and (
                        not isinstance(_acct, str)
                        or _acct.strip() != account_id):
                    return f'account_id_mismatch: requested={account_id!r} row={_acct!r}'
                if _expected_atype is not None:
                    _row_at = str(getattr(_atype, 'value', _atype) or '').strip()
                    if _row_at != _expected_atype.value:
                        return (f'asset_type_mismatch: '
                                f'requested={_expected_atype.value!r} row={_atype!r}')
                return None

            # 先从缓存获取(身份全互核,毒化缓存不返回、回源查)
            if strict_bool(use_cache):
                cached_order = self.cache.get(order_id, asset_type=asset_type, account_id=account_id)
                if cached_order:
                    _mm = _identity_mismatch(
                        getattr(cached_order, 'order_id', None),
                        getattr(cached_order, 'account_id', None),
                        getattr(cached_order, 'asset_type', None),
                        asset_type)
                    if _mm:
                        logger.error(f"缓存订单身份不一致拒绝串号: {_mm}")
                        cached_order = None
                if cached_order:
                    logger.debug(f"从缓存获取订单: {order_id}")
                    return cached_order

            # 从数据库获取
            from core.services.database_service import DatabaseService
            db_service = self.service_container.resolve(DatabaseService)

            sql = "SELECT * FROM orders WHERE order_id = ?"
            parameters = [order_id]
            if account_id is not None:
                sql += " AND account_id = ?"; parameters.append(account_id)

            _expected_atype = asset_type
            if asset_type:
                pool_name = self._get_database_pool_name(asset_type)
                logger.debug(f"从指定数据池查询订单: {order_id} -> {pool_name}")
                result = db_service.fetch_all(sql, parameters, pool_name=pool_name)
            else:
                logger.debug(f"从所有数据池查询订单: {order_id}")
                _found=[]
                for asset_type_enum in self._order_asset_types():
                    pool_name = self._get_database_pool_name(asset_type_enum)
                    _r = db_service.fetch_all(sql, parameters, pool_name=pool_name)
                    if _r:
                        _found.extend((_row, asset_type_enum) for _row in _r)
                if len(_found) > 1:
                    logger.error(f"跨资产池同order_id歧义拒绝串号: {order_id} x{len(_found)}")
                    self.last_query_error = 'ambiguous_order_id_across_pools'
                    if strict_bool(raise_on_error):
                        raise RuntimeError(self.last_query_error)
                    return None
                result = [_row for _row, _at in _found]
                if _found:
                    _expected_atype = _found[0][1]

            if result and len(result) > 1:
                logger.error(f"同池同order_id歧义拒绝串号: {order_id} x{len(result)}")
                self.last_query_error = 'ambiguous_order_id_same_pool'
                if strict_bool(raise_on_error):
                    raise RuntimeError(self.last_query_error)
                return None
            if result and len(result) > 0:
                order_data = result[0]
                # 原始行先互核再解析:错行不解析、不入缓存
                if isinstance(order_data, dict):
                    _mm = _identity_mismatch(
                        order_data.get('order_id'),
                        order_data.get('account_id'),
                        order_data.get('asset_type'),
                        _expected_atype)
                    if _mm:
                        logger.error(f"DB返回错单拒绝串号: {_mm}")
                        self.last_query_error = _mm
                        if strict_bool(raise_on_error):
                            raise RuntimeError(_mm)
                        return None
                order = Order.from_dict(order_data)
                _mm = _identity_mismatch(
                    order.order_id, order.account_id, order.asset_type,
                    _expected_atype)
                if _mm:
                    logger.error(f"解析订单身份不一致拒绝串号: {_mm}")
                    self.last_query_error = _mm
                    if strict_bool(raise_on_error):
                        raise RuntimeError(_mm)
                    return None

                # 存入缓存(仅身份互核通过的订单)
                if strict_bool(use_cache):
                    self.cache.set(order)

                logger.debug(f"获取订单成功: {order_id}")
                return order
            else:
                logger.warning(f"订单不存在: {order_id}")
                if not asset_type:
                    logger.warning(f"已查询所有资产类型的数据池，未找到订单")
                return None

        except Exception as e:
            logger.error(f"获取订单失败: {order_id} - {e}")
            self.last_query_error = str(e)
            if strict_bool(raise_on_error):
                raise
            return None

    def query_orders(self, query: OrderQuery, raise_on_error: bool = False) -> List[Order]:
        """查询订单（支持跨资产类型）"""
        self.last_query_error = None
        try:
            if not isinstance(query, OrderQuery):
                raise TypeError(f'query须OrderQuery: {type(query).__name__}')
            query.validate()  # 变异后空身份/坏枚举不得扩大作用域
            from core.services.database_service import DatabaseService
            db_service = self.service_container.resolve(DatabaseService)

            conditions = []
            parameters = []

            if query.strategy_id is not None:
                conditions.append("strategy_id = ?")
                parameters.append(query.strategy_id)

            if query.asset_type:
                conditions.append("asset_type = ?")
                parameters.append(query.asset_type.value)

            if query.stock_code:
                conditions.append("stock_code = ?")
                parameters.append(query.stock_code)

            if query.order_type:
                conditions.append("order_type = ?")
                parameters.append(query.order_type.value)

            if query.order_statuses:
                placeholders = ", ".join(["?"] * len(query.order_statuses))
                conditions.append(f"order_status IN ({placeholders})")
                parameters.extend([s.value for s in query.order_statuses])
            elif query.order_status:
                conditions.append("order_status = ?")
                parameters.append(query.order_status.value)

            if query.user_id:
                conditions.append("user_id = ?")
                parameters.append(query.user_id)

            if query.account_id:
                conditions.append("account_id = ?")
                parameters.append(query.account_id)

            if query.start_time:
                conditions.append("create_time >= ?")
                parameters.append(query.start_time.isoformat())

            if query.end_time:
                conditions.append("create_time <= ?")
                parameters.append(query.end_time.isoformat())

            if getattr(query, 'updated_since', None):
                conditions.append("update_time >= ?")
                parameters.append(query.updated_since.isoformat())

            where_clause = " AND ".join(conditions) if conditions else "1=1"

            _sort_map={'create_time':'create_time','update_time':'update_time','price':'order_price','quantity':'order_quantity','symbol':'stock_code','status':'order_status','order_price':'order_price','order_quantity':'order_quantity','stock_code':'stock_code','order_status':'order_status'}
            _sort=_sort_map.get(query.sort_by,'create_time')
            _attr={'order_price':'order_price','order_quantity':'order_quantity','stock_code':'stock_code','order_status':'order_status'}.get(_sort,_sort)
            _dir='DESC' if str(query.sort_order).upper()=='DESC' else 'ASC'
            if isinstance(query.limit,bool) or not isinstance(query.limit,int) or query.limit<=0:
                raise ValueError('limit须正整数')
            if isinstance(query.offset,bool) or not isinstance(query.offset,int) or query.offset<0 or query.offset>200000:
                raise ValueError('offset须0..200000整数,拒绝无界取窗物化')
            _requested_limit = query.limit
            _limit=max(1,min(_requested_limit,1000)); _offset=int(query.offset)
            self.last_query_truncated = _requested_limit > 1000
            if self.last_query_truncated:
                logger.warning(f"订单查询 limit {_requested_limit} 被钳制为1000,结果可能截断,须分页拉全")
            sql = f"""
            SELECT * FROM orders
            WHERE {where_clause}
            ORDER BY {_sort} {_dir}, order_id ASC
            """

            if query.asset_type:
                pool_name = self._get_database_pool_name(query.asset_type)
                sql_with_limit = f"{sql} LIMIT ? OFFSET ?"
                all_params = parameters + [_limit, _offset]
                results = db_service.fetch_all(sql_with_limit, all_params, pool_name=pool_name)
                orders = [Order.from_dict(order_data) for order_data in results]
            else:
                all_orders = []
                for asset_type_enum in self._order_asset_types():
                    pool_name = self._get_database_pool_name(asset_type_enum)
                    # 跨池合并后统一切片:每池取前 limit+offset 条,
                    # 此前每池先 offset 再合并切片,双重偏移致分页丢单
                    sql_with_limit = f"{sql} LIMIT ? OFFSET ?"
                    all_params = parameters + [_limit + _offset, 0]
                    results = db_service.fetch_all(sql_with_limit, all_params, pool_name=pool_name)
                    orders = [Order.from_dict(order_data) for order_data in results]
                    all_orders.extend(orders)

                orders = all_orders
                def _pk(o):
                    # 原生类型排序:此前转 str 致 price/quantity 字典序
                    # (10<100<2<9)跨池错序(迭代109);None 恒排末尾
                    _v = getattr(o, _attr, None)
                    _v = getattr(_v, 'value', _v)
                    if _v is None:
                        return (1, 0.0, '')
                    if isinstance(_v, (int, float)) and not isinstance(_v, bool):
                        return (0, float(_v), '')
                    _ts = getattr(_v, 'timestamp', None)
                    if callable(_ts):
                        try:
                            return (0, float(_ts()), '')
                        except Exception:
                            pass
                    return (0, 0.0, str(_v))
                # 次级键 order_id ASC 与每池 SQL 取窗一致(此前 DESC 时
                # 次级键被 reverse,同时间戳大批订单取窗与合并序不一致
                # 致分页漏/重);先 id 升序再稳定排主键
                orders.sort(key=lambda o: str(o.order_id))
                _desc = str(query.sort_order).upper() == 'DESC'
                # None恒末尾:先分开再排主键(DESC reverse会把None顶到最前)
                _non = [o for o in orders if _pk(o)[0]==0]
                _nul = [o for o in orders if _pk(o)[0]!=0]
                _non.sort(key=_pk, reverse=_desc)
                orders = _non + _nul
                orders = orders[_offset:_offset + _limit]

            logger.debug(f"查询订单成功: 返回 {len(orders)} 条记录")
            return orders

        except Exception as e:
            logger.error(f"查询订单失败: {e}")
            self.last_query_error = str(e)
            if strict_bool(raise_on_error):
                raise  # 风控/幂等路径不得把DB故障冒充无订单(fail-open)
            return []

    def iter_orders(self, query: OrderQuery, max_total: int = 200000) -> List[Order]:
        """跨池 keyset 游标拉全(create_time,order_id 升序)。

        深分页 offset 每页每池取 limit+offset 条合并切片是 O(n^2)
        物化;游标每池只取下一页,k 路归并,总物化 O(n)。
        超 max_total 显式报错不静默截断。故障 raise,不冒充空。
        """
        if isinstance(max_total,bool) or not isinstance(max_total,int) or not (1<=max_total<=200000):
            raise ValueError('max_total须1..200000整数')
        _sb=str(getattr(query,'sort_by',None) or 'create_time')
        if _sb not in ('create_time',) or str(getattr(query,'sort_order','ASC')).upper()!='ASC' or getattr(query,'offset',0):
            raise ValueError('iter_orders仅支持create_time升序无offset,拒绝静默改序')
        self.last_query_truncated=False; self.last_query_error=None
        if not isinstance(query, OrderQuery):
            self.last_query_error='query须OrderQuery'
            raise TypeError(self.last_query_error)
        try:
            query.validate()
        except Exception as _ve:
            self.last_query_error=str(_ve); raise
        from core.services.database_service import DatabaseService
        db_service = self.service_container.resolve(DatabaseService)
        conditions, parameters = [], []
        if query.strategy_id:
            conditions.append("strategy_id = ?"); parameters.append(query.strategy_id)
        if query.asset_type:
            conditions.append("asset_type = ?"); parameters.append(query.asset_type.value)
        if query.stock_code:
            conditions.append("stock_code = ?"); parameters.append(query.stock_code)
        if query.order_type:
            conditions.append("order_type = ?"); parameters.append(query.order_type.value)
        if query.order_statuses:
            conditions.append(f"order_status IN ({', '.join(['?']*len(query.order_statuses))})")
            parameters.extend([x.value for x in query.order_statuses])
        elif query.order_status:
            conditions.append("order_status = ?"); parameters.append(query.order_status.value)
        if query.user_id:
            conditions.append("user_id = ?"); parameters.append(query.user_id)
        if query.account_id:
            conditions.append("account_id = ?"); parameters.append(query.account_id)
        if query.start_time:
            conditions.append("create_time >= ?"); parameters.append(query.start_time.isoformat())
        if query.end_time:
            conditions.append("create_time <= ?"); parameters.append(query.end_time.isoformat())
        if getattr(query, 'updated_since', None):
            conditions.append("update_time >= ?"); parameters.append(query.updated_since.isoformat())
        where = " AND ".join(conditions) if conditions else "1=1"
        pools = ([self._get_database_pool_name(query.asset_type)] if query.asset_type
                 else [self._get_database_pool_name(a) for a in self._order_asset_types()])
        cursors = {pool: None for pool in pools}  # (create_time_str, order_id, account_id)
        # 快照上界:开始时每池最大键,分页期间新插入旧时间戳单不漏/不串入
        bounds={}
        for pool in pools:
            _b=db_service.fetch_all(f"SELECT create_time,order_id,account_id,rowid AS _rid FROM orders WHERE {where} ORDER BY COALESCE(create_time,'') DESC, order_id DESC, COALESCE(account_id,'') DESC, _rid DESC LIMIT 1", parameters, pool_name=pool)
            bounds[pool]=(str(_b[0].get('create_time') or ''),str(_b[0].get('order_id')),str(_b[0].get('account_id') or ''),int(_b[0].get('_rid') or 0)) if _b else None
        done = set(); out = []
        while len(done) < len(pools):
            page = max(1, min(1000, (max_total-len(out))//max(1,len(pools))+1))
            batch = []
            for pool in pools:
                if pool in done:
                    continue
                cur = cursors[pool]; bnd = bounds.get(pool)
                if bnd is None:
                    done.add(pool); continue
                _bcond = (" AND (COALESCE(create_time,'') < ? OR (COALESCE(create_time,'') = ? AND order_id < ?) "
                          "OR (COALESCE(create_time,'') = ? AND order_id = ? AND COALESCE(account_id,'') < ?) "
                          "OR (COALESCE(create_time,'') = ? AND order_id = ? AND COALESCE(account_id,'') = ? AND rowid <= ?))")
                _bparams = [bnd[0], bnd[0], bnd[1], bnd[0], bnd[1], bnd[2], bnd[0], bnd[1], bnd[2], bnd[3]]
                if cur is None:
                    sql = f"SELECT *, rowid AS _rid FROM orders WHERE {where}{_bcond} ORDER BY COALESCE(create_time,'') ASC, order_id ASC, COALESCE(account_id,'') ASC, _rid ASC LIMIT ?"
                    params = parameters + _bparams + [page]
                else:
                    sql = (f"SELECT *, rowid AS _rid FROM orders WHERE {where}{_bcond} AND "
                           "(COALESCE(create_time,'') > ? OR (COALESCE(create_time,'') = ? AND order_id > ?) "
                           "OR (COALESCE(create_time,'') = ? AND order_id = ? AND COALESCE(account_id,'') > ?) "
                           "OR (COALESCE(create_time,'') = ? AND order_id = ? AND COALESCE(account_id,'') = ? AND rowid > ?)) "
                           "ORDER BY COALESCE(create_time,'') ASC, order_id ASC, COALESCE(account_id,'') ASC, _rid ASC LIMIT ?")
                    params = parameters + _bparams + [cur[0], cur[0], cur[1], cur[0], cur[1], cur[2], cur[0], cur[1], cur[2], cur[3], page]
                rows = db_service.fetch_all(sql, params, pool_name=pool)
                if len(rows) < page:
                    done.add(pool)
                if rows:
                    last = rows[-1]
                    cursors[pool] = (str(last.get('create_time') or ''), str(last.get('order_id')), str(last.get('account_id') or ''), int(last.get('_rid') or 0))
                    batch.extend(Order.from_dict(r) for r in rows)
            if not batch:
                break
            batch.sort(key=lambda o: (o.create_time.isoformat() if o.create_time else '', str(o.order_id), str(getattr(o,'account_id','') or '')))
            out.extend(batch)
            if len(out) > max_total:
                self.last_query_truncated = True
                raise RuntimeError(f'订单拉全超{max_total}上限拒绝静默截断')
        out.sort(key=lambda o: (o.create_time.isoformat() if o.create_time else '', str(o.order_id), str(getattr(o,'account_id','') or '')))
        return out

    def get_active_orders(self, account_id: Optional[str] = None) -> List[Order]:
        """获取活跃订单

        R255-P2: 与 Order.is_active (order_models.py:104-108) 三值定义对齐,
        返回 PENDING + SUBMITTED + PARTIALLY_FILLED (此前仅查 PENDING,
        导致 GUI 订单表其余活跃状态永不出现)。
        """
        # keyset游标拉全:活跃>1000时静默截断会低估在途敞口/漏撤
        return self.iter_orders(OrderQuery(
            order_statuses=[OrderStatus.PENDING, OrderStatus.SUBMITTED, OrderStatus.PARTIALLY_FILLED],
            account_id=account_id, sort_order='asc'), max_total=200000)

    def get_orders_by_strategy(self, strategy_id: str, limit: int = 100, raise_on_error: bool = False) -> List[Order]:
        """获取策略订单;空身份拒绝扩大为全表,走query_orders错误契约"""
        try:
            query = OrderQuery(strategy_id=strategy_id, limit=limit)
        except Exception as e:
            self.last_query_error = str(e)
            if strict_bool(raise_on_error):
                raise
            return []
        return self.query_orders(query, raise_on_error=strict_bool(raise_on_error))

    def get_orders_by_stock(self, stock_code: str, limit: int = 100, raise_on_error: bool = False) -> List[Order]:
        """获取股票订单;空身份拒绝扩大为全表,走query_orders错误契约"""
        try:
            query = OrderQuery(stock_code=stock_code, limit=limit)
        except Exception as e:
            self.last_query_error = str(e)
            if strict_bool(raise_on_error):
                raise
            return []
        return self.query_orders(query, raise_on_error=strict_bool(raise_on_error))

    def save_order_fill(self, fill: OrderFill, asset_type: AssetType) -> bool:
        """保存订单成交记录"""
        try:
            from core.services.database_service import DatabaseService
            db_service = self.service_container.resolve(DatabaseService)

            fill_data = fill.to_dict()

            sql = """
            INSERT INTO order_fills (
                fill_id, order_id, stock_code, fill_price, fill_quantity,
                fill_time, commission
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?
            )
            """

            params = [
                fill_data['fill_id'],
                fill_data['order_id'],
                fill_data['stock_code'],
                fill_data['fill_price'],
                fill_data['fill_quantity'],
                fill_data['fill_time'],
                fill_data['commission']
            ]

            pool_name = self._get_database_pool_name(asset_type)
            _res = db_service.execute_query(sql, params, pool_name=pool_name)
            if self._affected_rows(_res) in (0, None):
                logger.error(f"成交记录落盘零行/无法判定: {fill.fill_id}")
                return False

            logger.info(f"订单成交记录保存成功: {fill.fill_id} → {pool_name}")
            self._publish_safe('order_fill_saved', fill_id=fill.fill_id)
            return True

        except Exception as e:
            logger.error(f"保存订单成交记录失败: {e}")
            return False

    def get_order_fills(self, order_id: str, asset_type: AssetType, raise_on_error: bool = False,
                        limit: int = 1000) -> List[OrderFill]:
        """获取订单成交记录;limit默认/上限1000,多取1行探截断,逐行核order_id。

        兼容旧调用:limit 为新增关键字参数,旧三参调用不变。
        截断经 last_query_truncated 披露;错号整批拒绝(last_query_error)。
        """
        self.last_query_error = None
        self.last_query_truncated = False
        self.last_query_partial = False
        try:
            if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
                self.last_query_error = f'limit无效:{limit!r}'
                if strict_bool(raise_on_error):
                    raise ValueError(self.last_query_error)
                return []
            _cap = min(limit, 1000)
            from core.services.database_service import DatabaseService
            db_service = self.service_container.resolve(DatabaseService)

            sql = """
            SELECT * FROM order_fills
            WHERE order_id = ?
            ORDER BY fill_time ASC, fill_id ASC
            LIMIT ?
            """

            parameters = [order_id, _cap + 1]
            pool_name = self._get_database_pool_name(asset_type)

            results = db_service.fetch_all(sql, parameters, pool_name=pool_name) or []
            self.last_query_truncated = limit > 1000 or len(results) > _cap
            results = results[:_cap]

            fills = []
            for _row in results:
                _row_oid = _row.get('order_id') if isinstance(_row, dict) else getattr(_row, 'order_id', None)
                if str(_row_oid) != str(order_id):
                    self.last_query_error = (
                        f'order_id_mismatch: requested={order_id!r} row={_row_oid!r}')
                    self.last_query_partial = True
                    logger.error(f"订单成交记录错号整批拒绝: {self.last_query_error}")
                    if strict_bool(raise_on_error):
                        raise ValueError(self.last_query_error)
                    return []
                _fill = OrderFill.from_dict(_row)
                if str(_fill.order_id) != str(order_id):
                    self.last_query_error = (
                        f'order_id_mismatch: requested={order_id!r} parsed={_fill.order_id!r}')
                    self.last_query_partial = True
                    if strict_bool(raise_on_error):
                        raise ValueError(self.last_query_error)
                    return []
                fills.append(_fill)

            logger.debug(f"获取订单成交记录成功: {order_id}, 返回 {len(fills)} 条记录")
            return fills

        except Exception as e:
            logger.error(f"获取订单成交记录失败: {e}")
            self.last_query_error = str(e)
            if strict_bool(raise_on_error):
                raise
            return []

    @staticmethod
    def _same_order_identity(a, b) -> bool:
        def _v(o,f):
            v=getattr(o,f,None); return getattr(v,'value',v)
        for f in ('account_id','stock_code','order_quantity','user_id','strategy_id',
                  'order_type','asset_type','order_category','contract_code','exchange'):
            if str(_v(a,f)) != str(_v(b,f)): return False
        try:
            if abs(float(_v(a,'order_price') or 0)-float(_v(b,'order_price') or 0)) >= 1e-9:
                return False
            _sa, _sb = _v(a,'stop_price'), _v(b,'stop_price')
            if (_sa is None) != (_sb is None):
                return False
            return _sa is None or abs(float(_sa)-float(_sb)) < 1e-9
        except Exception:
            return False

    def delete_order(self, order_id: str, asset_type: AssetType = None, account_id: str = None) -> bool:
        """删除订单"""
        self.last_delete_error = None
        try:
            from core.services.database_service import DatabaseService
            db_service = self.service_container.resolve(DatabaseService)

            _term_sql = ','.join(
                f"'{_s}'" for _s in sorted(TERMINAL_ORDER_STATUSES))
            sql = ("DELETE FROM orders WHERE order_id = ? AND lower(COALESCE(order_status,'')) "
                   f"IN ({_term_sql})")
            parameters = [order_id]
            if account_id:
                sql += " AND account_id = ?"; parameters.append(account_id)

            pools_to_try = []
            if asset_type:
                pools_to_try.append(self._get_database_pool_name(asset_type))
            else:
                for asset_type_enum in self._order_asset_types():
                    pools_to_try.append(self._get_database_pool_name(asset_type_enum))

            # 先探全部候选池:无 asset_type 时多池同号歧义拒绝,
            # 不得只删第一池报成功;探池失败时命中数未知同样拒绝
            _hits = []
            _probe_errors = []
            for pool_name in pools_to_try:
                try:
                    _rows = db_service.fetch_all(
                        "SELECT order_id FROM orders WHERE order_id = ?" + (" AND account_id = ?" if account_id else ""),
                        parameters, pool_name=pool_name)
                    _n = len(_rows) if _rows else 0
                    if _n:
                        _hits.append((pool_name, _n))
                except Exception as e:
                    _probe_errors.append(pool_name)
                    logger.warning(f"订单删除探池失败 order_id={order_id} pool={pool_name}: {e}")
            _total_hits = sum(_n for _, _n in _hits)
            if _total_hits > 1 or (_hits and _probe_errors):
                self.last_delete_error = (
                    f'ambiguous_order_multi_pool:{_hits}'
                    if _total_hits > 1 else
                    f'order_pool_probe_failed:{_probe_errors}')
                logger.error(f"订单删除歧义拒绝 order_id={order_id} hits={_hits} "
                             f"probe_errors={_probe_errors},请指定 asset_type/account_id")
                return False
            deleted = False
            for pool_name, _n in _hits:
                try:
                    _res = db_service.execute_query(sql, parameters, pool_name=pool_name)
                    if self._affected_rows(_res) in (0, None):
                        logger.warning(f"订单删除零行/无法判定 order_id={order_id} pool={pool_name}")
                        continue
                    deleted = True
                    logger.info(f"订单删除成功: {order_id} → {pool_name}")
                    break
                except Exception as e:
                    logger.warning(f"订单删除失败 order_id={order_id} pool={pool_name}: {e}")
                    continue

            if deleted:
                self.cache.delete(order_id)
                self._publish_safe('order_deleted', order_id=order_id)
                return True
            else:
                logger.warning(f"订单未找到: {order_id}")
                return False

        except Exception as e:
            logger.error(f"删除订单失败: {e}")
            return False

    def get_order_statistics(self, query: OrderQuery, raise_on_error: bool = False) -> Dict[str, Any]:
        """获取订单统计"""
        self.last_query_error = None
        try:
            if not isinstance(query, OrderQuery):
                raise TypeError(f'query须OrderQuery: {type(query).__name__}')
            query.validate()
            from core.services.database_service import DatabaseService
            db_service = self.service_container.resolve(DatabaseService)

            conditions = []
            parameters = []

            if query.strategy_id is not None:
                conditions.append("strategy_id = ?")
                parameters.append(query.strategy_id)

            if query.stock_code:
                conditions.append("stock_code = ?")
                parameters.append(query.stock_code)

            if query.order_type:
                conditions.append("order_type = ?")
                parameters.append(query.order_type.value)

            if query.asset_type:
                conditions.append("asset_type = ?")
                parameters.append(query.asset_type.value)

            if query.order_statuses:
                placeholders = ", ".join(["?"] * len(query.order_statuses))
                conditions.append(f"order_status IN ({placeholders})")
                parameters.extend([st.value for st in query.order_statuses])
            elif query.order_status:
                conditions.append("order_status = ?")
                parameters.append(query.order_status.value)

            if query.start_time:
                conditions.append("create_time >= ?")
                parameters.append(query.start_time.isoformat())

            if query.end_time:
                conditions.append("create_time <= ?")
                parameters.append(query.end_time.isoformat())

            if query.user_id:
                conditions.append("user_id = ?")
                parameters.append(query.user_id)

            if query.account_id:
                conditions.append("account_id = ?")
                parameters.append(query.account_id)

            where_clause = " AND ".join(conditions) if conditions else "1=1"

            sql = f"""
            SELECT
                COUNT(*) as total_orders,
                SUM(CASE WHEN order_status = 'filled' THEN 1 ELSE 0 END) as filled_orders,
                SUM(CASE WHEN order_status = 'cancelled' THEN 1 ELSE 0 END) as cancelled_orders,
                SUM(CASE WHEN order_status = 'rejected' THEN 1 ELSE 0 END) as rejected_orders,
                SUM(order_price * order_quantity) as total_value,
                SUM(filled_price * filled_quantity) as filled_value,
                SUM(commission) as total_commission
            FROM orders
            WHERE {where_clause}
            """

            # 订单按资产分池{asset}_orders;此前硬编码strategy_sqlite恒空/恒0
            _pools = ([self._get_database_pool_name(query.asset_type)]
                      if query.asset_type else
                      [self._get_database_pool_name(a) for a in self._order_asset_types()])
            agg = {k: 0 for k in ('total_orders', 'filled_orders',
                   'cancelled_orders', 'rejected_orders', 'total_value',
                   'filled_value', 'total_commission')}
            _ok_pools = 0
            for _pool in _pools:
                try:
                    result = db_service.fetch_all(sql, parameters, pool_name=_pool)
                except Exception as e:
                    logger.warning(f"订单统计池 {_pool} 查询失败: {e}")
                    continue
                _ok_pools += 1
                if result:
                    row = result[0]
                    for k in agg:
                        agg[k] += row.get(k) or 0
            if _ok_pools == 0:
                raise RuntimeError("订单统计全部订单池查询失败")
            statistics = {
                **agg,
                'fill_rate': (agg['filled_orders'] / agg['total_orders']
                              if agg['total_orders'] > 0 else None),
                'pools_queried': _ok_pools,
                'pools_total': len(_pools),
            }
            if _ok_pools < len(_pools):
                statistics['degraded'] = True
            logger.debug(f"获取订单统计成功: {statistics}")
            return statistics

        except Exception as e:
            logger.error(f"获取订单统计失败: {e}")
            self.last_query_error = str(e)
            if strict_bool(raise_on_error):
                raise
            return {}

    def generate_order_id(self) -> str:
        """生成订单ID"""
        return f"ORD{datetime.now().strftime('%Y%m%d%H%M%S')}{uuid4().hex[:16].upper()}"

    def generate_fill_id(self) -> str:
        """生成成交ID"""
        return f"FIL{datetime.now().strftime('%Y%m%d%H%M%S')}{uuid4().hex[:16].upper()}"
