#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
XTP交易接口实现 —— 批次4 诚实标注: 本模块无真实 XTP SDK 接入,
connect/login/submit 均为本地模拟, 绝不冒充实盘。身份契约
is_simulated=True, 模式闸门在 live 模式一律拒绝本接口; 模拟单号
统一 SIM- 前缀, 结果 status=SIMULATED。真实 XTP 接入走
xtp_pro_trading_interface 的 SDK 路径 (且须真实会话建立后才转实盘身份)。
"""

from typing import Dict, Optional
from datetime import datetime
from loguru import logger

from core.trading.order_models import Order
from core.trading.trading_types import ExecutionResult, ExecutionStatus, TradingInterface


class XTPTradingInterface(TradingInterface):
    """XTP交易接口 (无 SDK, 纯模拟, 见模块 docstring)"""

    is_simulated = True
    is_real_broker = False
    _is_mock_interface = True
    _simulation_mode = True

    def __init__(self, account_id: str = None, password: str = None, server_address: str = None):
        """
        初始化XTP交易接口

        Args:
            account_id: XTP账户ID
            password: XTP账户密码
            server_address: XTP服务器地址
        """
        self.account_id = account_id
        self.password = password
        self.server_address = server_address

        self._connected = False
        self._logged_in = False
        self._orders: Dict[str, Order] = {}

        logger.info(f"初始化XTP交易接口: {account_id}")

    def connect(self) -> bool:
        """
        连接XTP服务器

        Returns:
            bool: 连接是否成功
        """
        try:
            logger.info("正在连接XTP服务器...")

            if not self.server_address:
                logger.warning("XTP无真实SDK接入, 本地模拟连接（未真实连接券商）")
                self._connected = True
                return True

            logger.warning(f"XTP无真实SDK接入, 忽略服务器地址 {self.server_address}, 本地模拟连接")

            self._connected = True
            logger.warning("XTP模拟连接建立（未真实连接券商）")
            return True

        except Exception as e:
            logger.error(f"连接XTP服务器失败: {e}")
            self._connected = False
            return False

    def login(self) -> bool:
        """
        登录XTP账户

        Returns:
            bool: 登录是否成功
        """
        try:
            logger.info("正在登录XTP账户...")

            if not self._connected:
                logger.error("未连接到XTP服务器")
                return False

            if not self.account_id or not self.password:
                logger.warning("XTP无真实SDK接入, 本地模拟登录（未真实登录券商）")
                self._logged_in = True
                return True

            logger.warning(f"XTP模拟登录: {self.account_id}（未真实登录券商）")

            self._logged_in = True
            logger.warning("XTP模拟登录完成（未真实登录券商）")
            return True

        except Exception as e:
            logger.error(f"登录XTP账户失败: {e}")
            self._logged_in = False
            return False

    def disconnect(self) -> bool:
        """断开XTP连接"""
        try:
            logger.info("正在断开XTP连接...")
            self._logged_in = False
            self._connected = False
            if hasattr(self,'_orders'): self._orders.clear()
            self.bound_account_id = None
            self.is_real_broker = False; self.is_simulated = True
            logger.info("XTP连接已断开")
            return True
        except Exception as e:
            logger.error(f"断开XTP连接失败: {e}")
            return False

    def submit_order(self, order: Order) -> ExecutionResult:
        """
        提交订单到XTP

        Args:
            order: 订单对象

        Returns:
            ExecutionResult: 执行结果
        """
        try:
            logger.info(f"提交订单到XTP: {order.order_id}")
            _bound = getattr(self, 'bound_account_id', None)
            if not _bound or not getattr(order, 'account_id', None) or order.account_id != _bound:
                return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED,
                                       message="真实接口未绑定账户或订单账户不一致拒绝串号", error_code="ACCOUNT_MISMATCH")
            _st0 = str(getattr(getattr(order,'order_status',None),'value',getattr(order,'order_status',''))).lower()
            if _st0 in ('filled','cancelled','canceled','rejected','expired','failed','partially_cancelled'):
                return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED,
                                       message="终态单不可重提复活", error_code="ORDER_COMPLETED")
            import math as _mx
            if (isinstance(order.order_quantity,bool) or not isinstance(order.order_quantity,(int,float))
                    or not _mx.isfinite(order.order_quantity) or order.order_quantity<=0
                    or float(order.order_quantity)!=int(order.order_quantity)
                    or isinstance(order.order_price,bool) or not isinstance(order.order_price,(int,float))
                    or not _mx.isfinite(order.order_price) or order.order_price<0):
                return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED,
                                       message="价量非法拒绝模拟报单", error_code="INVALID_PRICE_QUANTITY")
            if order.order_id in getattr(self, '_orders', {}):
                return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED,
                                       message="同order_id已登记拒绝覆写重复报单", error_code="DUPLICATE_ORDER_ID")

            if not self._logged_in:
                logger.error("未登录XTP账户")
                return ExecutionResult(
                    order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message="未登录XTP账户",
                    error_code="NOT_LOGGED_IN"
                )

            if not self._connected:
                logger.error("未连接到XTP服务器")
                return ExecutionResult(
                    order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message="未连接到XTP服务器",
                    error_code="NOT_CONNECTED"
                )

            # 生成XTP订单ID
            exchange_order_id = self._generate_exchange_order_id(order)

            # 保存订单
            _snap = __import__('copy').deepcopy(order)  # 快照防外部改写
            from core.trading.order_models import OrderStatus as _OSx
            _snap.order_status = _OSx.SUBMITTED
            _snap.metadata = {**(_snap.metadata or {}), 'simulated': True}
            self._orders[order.order_id] = _snap
            if len(self._orders) > 10000:
                # 扫描淘汰全部终态/模拟单(迭代109:只看队头非终态即break,
                # 模拟单恒SUBMITTED时超限后无界增长)
                for _k in list(self._orders):
                    if len(self._orders) <= 10000: break
                    _v=self._orders[_k]
                    _st=str(getattr(getattr(_v,'order_status',None),'value',getattr(_v,'order_status',''))).lower()
                    _sim=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool((getattr(_v,'metadata',None) or {}).get('simulated')) if not isinstance(_v,dict) else __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(_v.get('simulated'))
                    if _st in ('filled','cancelled','canceled','rejected','expired','failed') or _sim:
                        self._orders.pop(_k,None)
                        for _eid,_oid in list(getattr(self,'_exchange_order_map',{}).items()):
                            if _oid==_k: self._exchange_order_map.pop(_eid,None)

            logger.warning(f"XTP模拟报单（未真实下单）: {order.order_id} -> {exchange_order_id}")

            return ExecutionResult(
                order_id=order.order_id,
                status=ExecutionStatus.SIMULATED,
                message="模拟报单（XTP无真实SDK接入, 未真实下单）",
                exchange_order_id=exchange_order_id,
                simulated=True,
                details={"operation": "submit", "simulated": True},
            )

        except Exception as e:
            logger.error(f"提交订单到XTP失败: {e}")
            return ExecutionResult(
                order_id=order.order_id,
                status=ExecutionStatus.FAILED,
                message=f"订单提交失败: {str(e)}",
                error_code="SUBMIT_FAILED"
            )

    def cancel_order(self, order_id: str) -> ExecutionResult:
        """
        取消XTP订单

        Args:
            order_id: 订单ID

        Returns:
            ExecutionResult: 执行结果
        """
        try:
            logger.info(f"取消XTP订单: {order_id}")

            if not self._logged_in:
                logger.error("未登录XTP账户")
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message="未登录XTP账户",
                    error_code="NOT_LOGGED_IN"
                )

            if order_id in self._orders:
                _o = self._orders[order_id]
                if getattr(_o, 'is_completed', False):
                    return ExecutionResult(order_id=order_id, status=ExecutionStatus.FAILED,
                        message="订单已终态不可重复撤单", error_code="ORDER_COMPLETED")
                try:
                    from core.trading.order_models import OrderStatus as _OS
                    _o.order_status = _OS.CANCELLED
                except Exception as _e:
                    return ExecutionResult(order_id=order_id, status=ExecutionStatus.FAILED,
                        message=f"模拟撤单状态更新失败: {_e}", error_code="CANCEL_STATE_FAILED")
                logger.warning(f"XTP模拟撤单（未真实撤单）: {order_id}")
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.SIMULATED,
                    message="模拟撤单（未真实下单/撤单）",
                    simulated=True,
                    details={"operation": "cancel", "simulated": True},
                )
            else:
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message="订单不存在",
                    error_code="ORDER_NOT_FOUND"
                )

        except Exception as e:
            logger.error(f"取消XTP订单失败: {e}")
            return ExecutionResult(
                order_id=order_id,
                status=ExecutionStatus.FAILED,
                message=f"订单取消失败: {str(e)}",
                error_code="CANCEL_FAILED"
            )

    def query_order_status(self, order_id: str) -> ExecutionResult:
        """
        查询XTP订单状态

        Args:
            order_id: 订单ID

        Returns:
            ExecutionResult: 执行结果
        """
        try:
            logger.debug(f"查询XTP订单状态: {order_id}")

            if not self._logged_in:
                logger.error("未登录XTP账户")
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message="未登录XTP账户",
                    error_code="NOT_LOGGED_IN"
                )

            if order_id in self._orders:
                order = self._orders[order_id]
                logger.debug(f"XTP订单状态: {order_id} -> {order.order_status.value}")
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.SIMULATED,
                    message="模拟查询（本地记录, 非券商回报）",
                    simulated=True,
                    details={'order_status': order.order_status.value,
                             'operation': 'query', 'simulated': True}
                )
            else:
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message="订单不存在",
                    error_code="ORDER_NOT_FOUND"
                )

        except Exception as e:
            logger.error(f"查询XTP订单状态失败: {e}")
            return ExecutionResult(
                order_id=order_id,
                status=ExecutionStatus.FAILED,
                message=f"查询失败: {str(e)}",
                error_code="QUERY_FAILED"
            )

    def _generate_exchange_order_id(self, order: Order) -> str:
        """
        生成XTP交易所订单ID

        Args:
            order: 订单对象

        Returns:
            str: 交易所订单ID
        """
        import time
        timestamp = int(time.time() * 1000)
        return f"SIM-XTP{timestamp}{order.order_id[-8:]}"

    def query_fund_info(self, account_id: str):
        try:
            logger.debug(f"查询账户资金信息: {account_id}")

            if not self._logged_in:
                logger.warning("未登录XTP账户")
                return None

            from core.trading.account_models import FundInfo

            try:
                from core.trading.account_manager import AccountManager
                # 真实容器在 core.containers（原 core.services.service_container
                # 不存在，此路径此前永远 ImportError）；用全局容器而非新建空
                # 容器——新建的 resolve(EventBus) 必抛未注册。
                from core.containers import get_service_container
                from core.events.event_bus import EventBus, get_event_bus

                service_container = get_service_container()
                event_bus = service_container.try_resolve(EventBus) or get_event_bus()
                account_manager = service_container.try_resolve(AccountManager) or AccountManager(service_container, event_bus)

                if not getattr(self,'bound_account_id',None) or self.bound_account_id!=account_id:
                    logger.warning("XTP未绑定/绑定不一致拒绝本地资金冒充查询"); return None
                fund_info = account_manager.get_fund_info(account_id)
                if fund_info:
                    import copy as _c
                    fund_info = _c.deepcopy(fund_info)
                    fund_info.metadata = {**(fund_info.metadata or {}),
                        'source':'local_snapshot','stale':True,'margin_assessed':False}
                    self.last_query_source='local_snapshot'; self.last_query_stale=True
                    return fund_info

                account = account_manager.get_account(account_id)
                if account:
                    fund_info = FundInfo(
                        account_id=account_id,
                        total_balance=account.balance + account.frozen_balance,
                        available_balance=account.available_balance,
                        frozen_balance=account.frozen_balance,
                        market_value=account.market_value,
                        total_assets=account.total_assets,
                        profit_loss=account.profit_loss,
                        profit_loss_ratio=account.profit_loss_ratio,
                        margin_used=0.0,
                        margin_available=account.available_balance,
                        maintenance_margin=account.maintenance_margin,
                        update_time=account.update_time,
                        metadata={'source':'local_snapshot','stale':True,'margin_assessed':False}
                    )
                    self.last_query_source='local_snapshot'; self.last_query_stale=True
                    return fund_info

                logger.warning(f"AccountManager中未找到账户: {account_id}")
                return None

            except ImportError as e:
                logger.warning(f"AccountManager不可用: {e}")
                return None
            except Exception as e:
                logger.warning(f"通过AccountManager获取资金信息失败: {e}")
                return None

        except Exception as e:
            logger.error(f"查询账户资金信息失败: {e}")
            return None

    def query_positions(self, account_id: str):
        try:
            logger.debug(f"查询账户持仓信息: {account_id}")

            if not self._logged_in:
                logger.warning("未登录XTP账户")
                return None  # None=查询失败, []=真空仓

            try:
                from core.trading.account_manager import AccountManager
                # 真实容器在 core.containers（原 core.services.service_container
                # 不存在，此路径此前永远 ImportError）；用全局容器而非新建空
                # 容器——新建的 resolve(EventBus) 必抛未注册。
                from core.containers import get_service_container
                from core.events.event_bus import EventBus, get_event_bus

                service_container = get_service_container()
                event_bus = service_container.try_resolve(EventBus) or get_event_bus()
                account_manager = service_container.try_resolve(AccountManager) or AccountManager(service_container, event_bus)

                if not getattr(self,'bound_account_id',None) or self.bound_account_id!=account_id:
                    logger.warning("XTP未绑定/绑定不一致拒绝本地持仓冒充查询"); return None
                positions = account_manager.get_account_positions(account_id)
                for _p in positions or []:
                    try:
                        _p.metadata={**(_p.metadata or {}),'source':'local_snapshot','stale':True}
                    except Exception:
                        # stale标记失败不得返回无标记本地快照冒充实时(迭代109)
                        logger.error("XTP本地持仓stale标记失败,拒绝返回")
                        return None
                self.last_query_source='local_snapshot'; self.last_query_stale=True
                logger.debug(f"通过AccountManager获取本地持仓快照(stale): {account_id}, 数量: {len(positions)}")
                return positions

            except ImportError as e:
                logger.warning(f"AccountManager不可用: {e}")
                return None
            except Exception as e:
                logger.warning(f"通过AccountManager获取持仓信息失败: {e}")
                return None

        except Exception as e:
            logger.error(f"查询账户持仓信息失败: {e}")
            return None
