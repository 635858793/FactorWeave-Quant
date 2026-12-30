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


# R255-P2: 模块级懒单例 (缓存一致性修复)
# 背景: order_service/order_monitor/order_analyzer 各自直接构造 OrderRepository,
# 每实例独立 OrderCache(ttl_seconds=300) 且写穿仅本实例 → 跨实例存在 300s TTL 陈旧读。
# 不注册进服务容器, 保持懒加载语义, 避免启动期重型初始化。
_order_repository_instance = None
_order_repository_lock = threading.Lock()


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

    def _get_database_pool_name(self, asset_type: AssetType) -> str:
        """根据资产类型获取数据库名称"""
        return f"{asset_type.value.lower()}_orders"


    @staticmethod
    def _affected_rows(result) -> Optional[int]:
        """从 execute_query 返回判定影响行数; 无法判定返回 None。
        DuckDB UPDATE 返回 [(count,)]/游标 fetchone, sqlite 游标 rowcount。"""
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
                    json.dumps(order_data['tags'] or []),
                    json.dumps(order_data['metadata'] or {}),
                    order_data['contract_multiplier'],
                    order_data['margin_ratio'],
                    order_data['strike_price'],
                    order_data['expiry_date'],
                    order_data['option_type']
                ]

                pool_name = self._get_database_pool_name(order.asset_type)
                logger.debug(f"准备保存订单到数据池: {pool_name} (尝试 {attempt + 1}/{max_retries})")
                
                db_service.execute_query(sql, params, pool_name=pool_name)

                logger.info(f"订单保存成功: {order.order_id} → {pool_name}")
                self.event_bus.publish('order_saved', order_id=order.order_id)
                return True

            except Exception as e:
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
                    self.event_bus.publish('order_save_failed', 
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
                            json.dumps(order_data['tags'] or []),
                            json.dumps(order_data['metadata'] or {}),
                            order_data['contract_multiplier'],
                            order_data['margin_ratio'],
                            order_data['strike_price'],
                            order_data['expiry_date'],
                            order_data['option_type']
                        ]
                        params_list.append(params)

                    # 批量执行插入
                    for params in params_list:
                        db_service.execute_query(sql, params, pool_name=pool_name)

                    # 更新缓存
                    for order in asset_orders:
                        self.cache.update(order)
                        results[order.order_id] = True
                        success_count += 1

                    logger.info(f"批量保存订单成功: {pool_name} - {len(asset_orders)} 个订单")

                except Exception as e:
                    logger.error(f"批量保存订单失败: {pool_name} - {e}")
                    for order in asset_orders:
                        results[order.order_id] = False
                        failed_count += 1

            logger.info(f"批量保存订单完成: 成功 {success_count}, 失败 {failed_count}")
            return results

        except Exception as e:
            logger.error(f"批量保存订单异常: {e}")
            return {order.order_id: False for order in orders}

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
                json.dumps(order_data['tags'] or []),
                json.dumps(order_data['metadata'] or {}),
                order_data['contract_multiplier'],
                order_data['margin_ratio'],
                order_data['strike_price'],
                order_data['expiry_date'],
                order_data['option_type'],
                order_data['order_id']
            ]

            pool_name = self._get_database_pool_name(order.asset_type)
            _res = db_service.execute_query(sql, params, pool_name=pool_name)
            if self._affected_rows(_res) == 0:
                logger.error(f"订单更新零行(订单不存在): {order.order_id}")
                return False

            # 更新缓存
            self.cache.update(order)

            logger.info(f"订单更新成功: {order.order_id} → {pool_name}")
            self.event_bus.publish('order_updated', order_id=order.order_id)
            return True

        except Exception as e:
            logger.error(f"更新订单失败: {e}")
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
                            json.dumps(order_data['tags'] or []),
                            json.dumps(order_data['metadata'] or {}),
                            order_data['contract_multiplier'],
                            order_data['margin_ratio'],
                            order_data['strike_price'],
                            order_data['expiry_date'],
                            order_data['option_type'],
                            order_data['order_id']
                        ]

                        _res = db_service.execute_query(sql, params, pool_name=pool_name)
                        if self._affected_rows(_res) == 0:
                            logger.error(f"批量更新订单零行(不存在): {order.order_id}")
                            results[order.order_id] = False
                            failed_count += 1
                            continue

                        # 更新缓存
                        self.cache.update(order)

                        results[order.order_id] = True
                        success_count += 1

                    except Exception as e:
                        logger.error(f"批量更新订单失败: {order.order_id} - {e}")
                        results[order.order_id] = False
                        failed_count += 1

            logger.info(f"批量更新订单完成: 成功 {success_count}, 失败 {failed_count}")
            return results

        except Exception as e:
            logger.error(f"批量更新订单异常: {e}")
            return {order.order_id: False for order in orders}

    def get_order(self, order_id: str, asset_type: Optional[AssetType] = None, use_cache: bool = True, raise_on_error: bool = False) -> Optional[Order]:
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
            # 先从缓存获取
            if use_cache:
                cached_order = self.cache.get(order_id)
                if cached_order:
                    logger.debug(f"从缓存获取订单: {order_id}")
                    return cached_order

            # 从数据库获取
            from core.services.database_service import DatabaseService
            db_service = self.service_container.resolve(DatabaseService)

            sql = "SELECT * FROM orders WHERE order_id = ?"
            parameters = [order_id]

            if asset_type:
                pool_name = self._get_database_pool_name(asset_type)
                logger.debug(f"从指定数据池查询订单: {order_id} -> {pool_name}")
                result = db_service.fetch_all(sql, parameters, pool_name=pool_name)
            else:
                logger.debug(f"从所有数据池查询订单: {order_id}")
                for asset_type_enum in AssetType:
                    pool_name = self._get_database_pool_name(asset_type_enum)
                    result = db_service.fetch_all(sql, parameters, pool_name=pool_name)
                    if result and len(result) > 0:
                        logger.debug(f"在数据池 {pool_name} 中找到订单: {order_id}")
                        break
                else:
                    result = []

            if result and len(result) > 0:
                order_data = result[0]
                order = Order.from_dict(order_data)

                # 存入缓存
                if use_cache:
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
            if raise_on_error:
                raise
            return None

    def query_orders(self, query: OrderQuery, raise_on_error: bool = False) -> List[Order]:
        """查询订单（支持跨资产类型）"""
        try:
            from core.services.database_service import DatabaseService
            db_service = self.service_container.resolve(DatabaseService)

            conditions = []
            parameters = []

            if query.strategy_id:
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

            where_clause = " AND ".join(conditions) if conditions else "1=1"

            _sort=query.sort_by if query.sort_by in {'create_time','update_time','price','quantity','symbol','status'} else 'create_time'
            _dir='DESC' if str(query.sort_order).upper()=='DESC' else 'ASC'
            _requested_limit = int(query.limit)
            query.limit=max(1,min(_requested_limit,1000)); query.offset=max(0,int(query.offset))
            self.last_query_truncated = _requested_limit > 1000
            if self.last_query_truncated:
                logger.warning(f"订单查询 limit {_requested_limit} 被钳制为1000,结果可能截断,须分页拉全")
            sql = f"""
            SELECT * FROM orders
            WHERE {where_clause}
            ORDER BY {_sort} {_dir}
            """

            if query.asset_type:
                pool_name = self._get_database_pool_name(query.asset_type)
                sql_with_limit = f"{sql} LIMIT ? OFFSET ?"
                all_params = parameters + [query.limit, query.offset]
                results = db_service.fetch_all(sql_with_limit, all_params, pool_name=pool_name)
                orders = [Order.from_dict(order_data) for order_data in results]
            else:
                all_orders = []
                for asset_type_enum in AssetType:
                    pool_name = self._get_database_pool_name(asset_type_enum)
                    # 跨池合并后统一切片:每池取前 limit+offset 条,
                    # 此前每池先 offset 再合并切片,双重偏移致分页丢单
                    sql_with_limit = f"{sql} LIMIT ? OFFSET ?"
                    all_params = parameters + [query.limit + query.offset, 0]
                    results = db_service.fetch_all(sql_with_limit, all_params, pool_name=pool_name)
                    orders = [Order.from_dict(order_data) for order_data in results]
                    all_orders.extend(orders)

                orders = all_orders
                orders.sort(key=lambda o: getattr(o, _sort, None) or 0, 
                          reverse=(query.sort_order.upper() == 'DESC'))
                orders = orders[query.offset:query.offset + query.limit]

            logger.debug(f"查询订单成功: 返回 {len(orders)} 条记录")
            return orders

        except Exception as e:
            logger.error(f"查询订单失败: {e}")
            self.last_query_error = str(e)
            if raise_on_error:
                raise  # 风控/幂等路径不得把DB故障冒充无订单(fail-open)
            return []

    def get_active_orders(self, account_id: Optional[str] = None) -> List[Order]:
        """获取活跃订单

        R255-P2: 与 Order.is_active (order_models.py:104-108) 三值定义对齐,
        返回 PENDING + SUBMITTED + PARTIALLY_FILLED (此前仅查 PENDING,
        导致 GUI 订单表其余活跃状态永不出现)。
        """
        query = OrderQuery(
            order_statuses=[OrderStatus.PENDING, OrderStatus.SUBMITTED, OrderStatus.PARTIALLY_FILLED],
            account_id=account_id,
            limit=1000
        )
        # 活跃订单供风控在途敞口/撤单/对账: DB故障不得冒充无活跃订单
        return self.query_orders(query, raise_on_error=True)

    def get_orders_by_strategy(self, strategy_id: str, limit: int = 100, raise_on_error: bool = False) -> List[Order]:
        """获取策略订单"""
        query = OrderQuery(
            strategy_id=strategy_id,
            limit=limit
        )
        return self.query_orders(query, raise_on_error=raise_on_error)

    def get_orders_by_stock(self, stock_code: str, limit: int = 100, raise_on_error: bool = False) -> List[Order]:
        """获取股票订单"""
        query = OrderQuery(
            stock_code=stock_code,
            limit=limit
        )
        return self.query_orders(query, raise_on_error=raise_on_error)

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
            db_service.execute_query(sql, params, pool_name=pool_name)

            logger.info(f"订单成交记录保存成功: {fill.fill_id} → {pool_name}")
            self.event_bus.publish('order_fill_saved', fill_id=fill.fill_id)
            return True

        except Exception as e:
            logger.error(f"保存订单成交记录失败: {e}")
            return False

    def get_order_fills(self, order_id: str, asset_type: AssetType, raise_on_error: bool = False) -> List[OrderFill]:
        """获取订单成交记录"""
        try:
            from core.services.database_service import DatabaseService
            db_service = self.service_container.resolve(DatabaseService)

            sql = """
            SELECT * FROM order_fills
            WHERE order_id = ?
            ORDER BY fill_time ASC
            """

            parameters = [order_id]
            pool_name = self._get_database_pool_name(asset_type)

            results = db_service.fetch_all(sql, parameters, pool_name=pool_name)

            fills = [OrderFill.from_dict(fill_data) for fill_data in results]

            logger.debug(f"获取订单成交记录成功: {order_id}, 返回 {len(fills)} 条记录")
            return fills

        except Exception as e:
            logger.error(f"获取订单成交记录失败: {e}")
            self.last_query_error = str(e)
            if raise_on_error:
                raise
            return []

    def delete_order(self, order_id: str, asset_type: AssetType = None) -> bool:
        """删除订单"""
        try:
            from core.services.database_service import DatabaseService
            db_service = self.service_container.resolve(DatabaseService)

            sql = "DELETE FROM orders WHERE order_id = ?"
            parameters = [order_id]

            pools_to_try = []
            if asset_type:
                pools_to_try.append(self._get_database_pool_name(asset_type))
            else:
                for asset_type_enum in AssetType:
                    pools_to_try.append(self._get_database_pool_name(asset_type_enum))

            deleted = False
            for pool_name in pools_to_try:
                try:
                    # 先确认该池真有此单, 影响0行不得报删除成功
                    _exists = db_service.fetch_one(
                        "SELECT order_id FROM orders WHERE order_id = ?",
                        parameters, pool_name=pool_name)
                    if not _exists:
                        continue
                    db_service.execute_query(sql, parameters, pool_name=pool_name)
                    deleted = True
                    logger.info(f"订单删除成功: {order_id} → {pool_name}")
                    break
                except Exception as e:
                    logger.warning(f"订单删除失败 order_id={order_id} pool={pool_name}: {e}")
                    continue

            if deleted:
                self.cache.delete(order_id)
                self.event_bus.publish('order_deleted', order_id=order_id)
                return True
            else:
                logger.warning(f"订单未找到: {order_id}")
                return False

        except Exception as e:
            logger.error(f"删除订单失败: {e}")
            return False

    def get_order_statistics(self, query: OrderQuery, raise_on_error: bool = False) -> Dict[str, Any]:
        """获取订单统计"""
        try:
            from core.services.database_service import DatabaseService
            db_service = self.service_container.resolve(DatabaseService)

            conditions = []
            parameters = []

            if query.strategy_id:
                conditions.append("strategy_id = ?")
                parameters.append(query.strategy_id)

            if query.stock_code:
                conditions.append("stock_code = ?")
                parameters.append(query.stock_code)

            if query.order_type:
                conditions.append("order_type = ?")
                parameters.append(query.order_type.value)

            if query.order_status:
                conditions.append("order_status = ?")
                parameters.append(query.order_status.value)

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

            result = db_service.fetch_all(sql, parameters, pool_name="strategy_sqlite")

            if result and len(result) > 0:
                row = result[0]
                total_orders = row['total_orders'] or 0
                filled_orders = row['filled_orders'] or 0
                cancelled_orders = row['cancelled_orders'] or 0
                rejected_orders = row['rejected_orders'] or 0

                statistics = {
                    'total_orders': total_orders,
                    'filled_orders': filled_orders,
                    'cancelled_orders': cancelled_orders,
                    'rejected_orders': rejected_orders,
                    'fill_rate': filled_orders / total_orders if total_orders > 0 else 0,
                    'total_value': row['total_value'] or 0,
                    'filled_value': row['filled_value'] or 0,
                    'total_commission': row['total_commission'] or 0
                }

                logger.debug(f"获取订单统计成功: {statistics}")
                return statistics
            else:
                return {
                    'total_orders': 0,
                    'filled_orders': 0,
                    'cancelled_orders': 0,
                    'rejected_orders': 0,
                    'fill_rate': 0,
                    'total_value': 0,
                    'filled_value': 0,
                    'total_commission': 0
                }

        except Exception as e:
            logger.error(f"获取订单统计失败: {e}")
            self.last_query_error = str(e)
            if raise_on_error:
                raise
            return {}

    def generate_order_id(self) -> str:
        """生成订单ID"""
        return f"ORD{datetime.now().strftime('%Y%m%d%H%M%S')}{uuid4().hex[:8].upper()}"

    def generate_fill_id(self) -> str:
        """生成成交ID"""
        return f"FIL{datetime.now().strftime('%Y%m%d%H%M%S')}{uuid4().hex[:8].upper()}"
