# -*- coding: utf-8 -*-
"""
XTP Pro交易接口实现

XTP Pro是中泰证券提供的专业交易接口，支持A股、港股、美股等市场。
基于官方Python SDK：https://github.com/ztsec/xtp_api_python
"""

from typing import Dict, Optional, List
from datetime import datetime
from loguru import logger
import threading

from core.trading.order_models import Order, OrderStatus
from core.trading.trading_types import ExecutionResult, ExecutionStatus, TradingInterface

# XTP SDK (C 扩展) 延迟导入：
# import xtp_api 会加载原生 .pyd，可能触发 0xC0000005 (ACCESS_VIOLATION) 崩溃，
# 且原生崩溃无法被 try/except ImportError 捕获。因此延迟到首次 connect/login 时才导入，
# 避免在模块导入链（如 core.services）中加载 C 扩展导致进程崩溃。
xtp_api = None
XTP_AVAILABLE = False
_xtp_import_attempted = False


def _ensure_xtp_api_loaded():
    """延迟加载 XTP SDK（首次连接时调用），返回 XTP_AVAILABLE 是否可用"""
    global xtp_api, XTP_AVAILABLE, _xtp_import_attempted
    if _xtp_import_attempted:
        return XTP_AVAILABLE
    _xtp_import_attempted = True
    try:
        import xtp_api
        XTP_AVAILABLE = True
        logger.info("XTP SDK加载成功")
    except ImportError:
        xtp_api = None
        XTP_AVAILABLE = False
        logger.warning("XTP SDK未安装，使用模拟模式")
    return XTP_AVAILABLE

try:
    from core.events.event_bus import EventBus
    EVENT_BUS_AVAILABLE = True
except ImportError:
    EVENT_BUS_AVAILABLE = False
    logger.warning("EventBus未可用，XTP回调将不会发布事件")


class XTPProTradingInterface(TradingInterface):
    """XTP Pro交易接口"""

    def __init__(self, account_id: str = None, password: str = None, 
                 client_id: int = 1, server_address: str = None,
                 trade_server: str = None, quote_server: str = None,
                 event_bus: EventBus = None):
        """
        初始化XTP Pro交易接口

        Args:
            account_id: XTP账户ID
            password: XTP账户密码
            client_id: 客户端ID（默认1）
            server_address: 服务器地址
            trade_server: 交易服务器地址
            quote_server: 行情服务器地址
            event_bus: 事件总线
        """
        self.account_id = account_id
        self.password = password
        self.client_id = client_id
        self.server_address = server_address
        self.trade_server = trade_server
        self.quote_server = quote_server
        self.event_bus = event_bus

        self._connected = False
        self._logged_in = False
        # R7: until a real SDK session exists this interface simulates;
        # the mark is machine-readable so UI/gates never claim real fills.
        self._simulation_mode = True
        self._is_mock_interface = True
        self.is_simulated = True
        # 批次4 身份契约: 仅真实 SDK Connect 成功后才转实盘身份
        self.is_real_broker = False
        self._orders: Dict[str, Order] = {}
        self._order_lock = threading.RLock()
        self._exchange_order_map: Dict[str, str] = {}  # exchange_order_id -> order_id
        self._xtp_api = None
        self._callbacks_ok = False
        self._quote_connected = False
        self.last_connect_error = None

        logger.info(f"初始化XTP Pro交易接口: {account_id}")

    def connect(self) -> bool:
        """
        连接XTP Pro服务器

        Returns:
            bool: 连接是否成功
        """
        try:
            logger.info("正在连接XTP Pro服务器...")

            # 延迟加载 XTP SDK（首次连接时导入 C 扩展）
            _ensure_xtp_api_loaded()

            if not XTP_AVAILABLE:
                logger.warning("XTP SDK未安装，使用模拟模式")
                self._connected = True
                return True

            if not self.trade_server:
                logger.warning("XTP Pro交易服务器地址未配置，使用模拟模式")
                self._connected = True
                return True

            # 迭代123 P0: 表面未核实前connect不得调用臆造XTPApi/Connect
            self.last_connect_error = 'sdk_surface_unverified'
            self._connected = False; self._logged_in = False
            self.is_simulated = True; self.is_real_broker = False
            self._simulation_mode = True; self._is_mock_interface = True
            logger.error("XTP SDK表面未核实,拒绝连接实盘(模拟模式请勿配置trade_server)")
            return False

        except Exception as e:
            logger.error(f"连接XTP Pro服务器失败: {e}")
            self._connected = False; self._logged_in = False
            self.is_simulated=True; self.is_real_broker=False
            self._simulation_mode=True; self._is_mock_interface=True
            return False

    def login(self) -> bool:
        """
        登录XTP Pro账户

        Returns:
            bool: 登录是否成功
        """
        try:
            logger.info("正在登录XTP Pro账户...")
            # 延迟加载 XTP SDK（首次登录时导入 C 扩展）
            _ensure_xtp_api_loaded()
            if not self._connected:
                logger.error("未连接到XTP Pro服务器")
                return False

            if not XTP_AVAILABLE:
                logger.warning("XTP SDK未安装，使用模拟模式")
                self._logged_in = True
                self.is_simulated = True; self.is_real_broker = False
                self._simulation_mode = True; self._is_mock_interface = True
                return True

            if not self.account_id or not self.password:
                logger.warning("XTP Pro账户信息未配置，使用模拟模式")
                self._logged_in = True
                self.is_simulated = True; self.is_real_broker = False
                self._simulation_mode = True; self._is_mock_interface = True
                return True

            logger.info(f"登录XTP Pro账户: {self.account_id}")
            # 迭代122: SDK表面未核实不得置实盘身份。官方TraderApi表面
            # (CreateTraderApi/RegisterSpi/SubscribePublicTopic/SetSoftwareKey)
            # 与本适配层臆造XTPApi/Connect/Login表面不一致;无真SDK契约
            # 测试证据前 fail-closed,禁止live冒充真实券商。
            # 迭代123 P0: 删除外部真值旁路;官方名存在也不证明本适配层
            # 走官方表面。官方TraderApi适配重写+真契约前一律拒绝live。
            _official = False
            if not _official:
                logger.error("XTP SDK表面未核实(非官方TraderApi表面),拒绝置实盘身份")
                self._logged_in=False; self.is_simulated=True; self.is_real_broker=False
                self._simulation_mode=True; self._is_mock_interface=True
                self.last_connect_error='sdk_surface_unverified'
                return False

        except Exception as e:
            logger.error(f"登录XTP Pro账户失败: {e}")
            self._logged_in = False
            self.is_simulated=True; self.is_real_broker=False
            self._simulation_mode=True; self._is_mock_interface=True
            return False

    def disconnect(self) -> bool:
        """断开XTP Pro连接; 三步各自独立执行查回执, 任一失败返False且不置终态。"""
        logger.info("正在断开XTP Pro连接...")
        ok = True
        if self._xtp_api and getattr(self, '_XTPProTradingInterface__sdk_verified', False) is not True:
            logger.warning("XTP SDK表面未核实,断开不调用臆造方法,仅清本地会话态")
            self._xtp_api = None
        if self._xtp_api:
            steps = []
            _sid = getattr(self, '_session_id', None)
            if self._logged_in:
                steps.append(('Logout', (lambda: self._xtp_api.Logout(_sid)) if _sid else self._xtp_api.Logout))
            steps.append(('Disconnect', self._xtp_api.Disconnect))
            steps.append(('DisconnectQuote', self._xtp_api.DisconnectQuote))
            for name, fn in steps:
                try:
                    _r = fn()
                    _minus_one = (isinstance(_r, (int, float))
                                  and not isinstance(_r, bool) and _r == -1)
                    if _minus_one or not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(_r, none_ok=True):
                        logger.error(f"XTP Pro {name}返回失败")
                        ok = False
                except Exception as e:
                    logger.error(f"XTP Pro {name}异常: {e}")
                    ok = False
        if not ok:
            # 迭代125: 半断开降健康,不报已登录真实券商
            self._logged_in = False; self.is_real_broker = False
            self._callbacks_ok = False
            return False
        self._orders.clear(); self._exchange_order_map.clear()
        self.__dict__['_pending_callbacks'] = []
        self.__dict__['_pending_fill_bookings'] = []  # 迭代127: 旧会话成交不跨会话落账
        if hasattr(self,'_seen_trade_ids'): self._seen_trade_ids.clear()
        self._session_id = None; self._xtp_api = None
        self._callbacks_ok = False; self._quote_connected = False
        self.bound_account_id = None
        self._session_generation = getattr(self,'_session_generation',0)+1
        self._logged_in = False
        self._connected = False
        self._simulation_mode = True
        self._is_mock_interface = True
        self.is_simulated = True
        self.is_real_broker = False
        logger.info("XTP Pro连接已断开")
        return True

    def submit_order(self, order: Order) -> ExecutionResult:
        # 迭代123 P0: 检查+占位同临界区,防并发双线程双报
        with self._order_lock:
            _claims = self.__dict__.setdefault('_submit_claims', set())
            if order.order_id in getattr(self, '_orders', {}) or order.order_id in _claims:
                return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED,
                                       message="同order_id已登记拒绝覆写重复报单", error_code="DUPLICATE_ORDER_ID")
            _claims.add(order.order_id)
        try:
            return self._submit_order_claimed(order)
        finally:
            with self._order_lock:
                self.__dict__.get('_submit_claims', set()).discard(order.order_id)

    def _submit_order_claimed(self, order: Order) -> ExecutionResult:
        """
        提交订单到XTP Pro

        Args:
            order: 订单对象

        Returns:
            ExecutionResult: 执行结果
        """
        _dispatched = False
        try:
            logger.info(f"提交订单到XTP Pro: {order.order_id}")
            # 迭代121: 接口层价量边界校验,参数非法不登记不发出
            import math as _m
            _px, _qty = order.order_price, order.order_quantity
            if (isinstance(_qty, bool) or not isinstance(_qty, (int, float))
                    or not _m.isfinite(_qty) or _qty <= 0
                    or float(_qty) != int(_qty)):
                return ExecutionResult(order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message=f"订单数量非法拒绝报单: {_qty!r}",
                    error_code="INVALID_QUANTITY")
            from core.trading.order_models import OrderCategory as _OC0
            if order.order_category == _OC0.LIMIT and (
                    isinstance(_px, bool) or not isinstance(_px, (int, float))
                    or not _m.isfinite(_px) or _px <= 0):
                return ExecutionResult(order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message=f"限价单价格非法拒绝报单: {_px!r}",
                    error_code="INVALID_PRICE")
            _bound = getattr(self, 'bound_account_id', None)
            _real = not __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(getattr(self, 'is_simulated', True), default=True)
            if _real and (not _bound or not getattr(order, 'account_id', None) or order.account_id != _bound):
                return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED,
                                       message="真实接口未绑定账户或订单账户不一致拒绝串号", error_code="ACCOUNT_MISMATCH")
            if _real and getattr(self, '_XTPProTradingInterface__sdk_verified', False) is not True:
                return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED,
                                       message="XTP SDK表面未核实,拒绝实盘报单", error_code="SDK_SURFACE_UNVERIFIED")
            if _bound and getattr(order, 'account_id', None) and order.account_id != _bound:
                return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED,
                                       message="订单账户与接口绑定账户不一致拒绝串号", error_code="ACCOUNT_MISMATCH")
            _st0 = str(getattr(getattr(order,'order_status',None),'value',getattr(order,'order_status',''))).lower()
            if _st0 in ('filled','cancelled','canceled','rejected','expired','failed','partially_cancelled'):
                return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED,
                                       message="终态单不可重提复活", error_code="ORDER_COMPLETED")
            with self._order_lock:
                if order.order_id in getattr(self, '_orders', {}):
                    return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED,
                                           message="同order_id已登记拒绝覆写重复报单", error_code="DUPLICATE_ORDER_ID")

            if not self._logged_in:
                logger.error("未登录XTP Pro账户")
                return ExecutionResult(
                    order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message="未登录XTP Pro账户",
                    error_code="NOT_LOGGED_IN"
                )

            if not self._connected:
                logger.error("未连接到XTP Pro服务器")
                return ExecutionResult(
                    order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message="未连接到XTP Pro服务器",
                    error_code="NOT_CONNECTED"
                )

            if not XTP_AVAILABLE or self.is_simulated:
                # 模拟模式 (SDK 缺失或未建立真实会话)
                exchange_order_id = self._generate_exchange_order_id(order)
                _snap = __import__('copy').deepcopy(order)  # 快照防回调/executor同对象竞态
                _snap.order_status = OrderStatus.SUBMITTED
                _snap.metadata = {**(_snap.metadata or {}), 'simulated': True}
                with self._order_lock:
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
                self._exchange_order_map[exchange_order_id] = order.order_id
                logger.warning(f"XTP Pro模拟报单（未真实下单）: {order.order_id} -> {exchange_order_id}")
                return ExecutionResult(
                    order_id=order.order_id,
                    status=ExecutionStatus.SIMULATED,
                    message="模拟报单（XTP SDK未安装, 未真实下单）",
                    exchange_order_id=exchange_order_id,
                    simulated=True,
                    details={"operation": "submit", "simulated": True},
                )

            # 真实模式：使用XTP API提交订单
            order_req = xtp_api.XTPOrderField()
            order_req.order_xtp_id = 0
            order_req.order_client_id = self.client_id
            order_req.ticker = order.stock_code
            order_req.market = self._get_market_type(order.stock_code)
            # 迭代121: 官方文档 XTPOrderInsertInfo.price 为 double(元),
            # 此前 int(price*10000) 会把 9.01 报成 90100
            order_req.price = float(order.order_price)
            order_req.quantity = order.order_quantity
            order_req.order_type = self._get_order_type(order.order_category)
            order_req.side = self._get_order_side(order.order_type)
            from core.trading.order_models import OrderCategory as _OC
            order_req.price_type = (xtp_api.XTP_PRICE_TYPE_MARKET
                                    if order.order_category == _OC.MARKET
                                    else xtp_api.XTP_PRICE_TYPE_LIMIT)
            
            # 迭代120 P0: 报单前先登记本地单,防同步/快速回调时本单未登记
            # 而唯一待认领候选是他单致串认领
            with self._order_lock:
                self._orders[order.order_id] = __import__('copy').deepcopy(order)
            _dispatched = True
            result = self._xtp_api.InsertOrder(order_req)
            # 迭代121 P0: 官方文档(xtp.zts.com.cn XTP-Pro 5.2.20)
            # InsertOrder 返回 order_xtp_id, 0=报单发送失败, 非0=成功。
            # 此前语义反转: 成功单(非0)报 FAILED 诱发重复报单且丢券商号,
            # 失败单(0)报 UNKNOWN。
            _xtp_id = result if isinstance(result, int) \
                and not isinstance(result, bool) and result > 0 else None
            if _xtp_id is None:
                if order.order_id in set(self._exchange_order_map.values()):
                    logger.warning(f"XTP报单返回{result!r}但回报已认领,结果未知待对账: {order.order_id}")
                    return ExecutionResult(
                        order_id=order.order_id, status=ExecutionStatus.UNKNOWN,
                        message="报单返回失败码但券商回报已到,结果未知待对账",
                        error_code="SUBMIT_UNKNOWN",
                        details={"operation": "submit", "reconciliation_required": True})
                with self._order_lock:
                    self._orders.pop(order.order_id, None)
                logger.error(f"提交订单到XTP Pro失败(InsertOrder返回{result!r})")
                return ExecutionResult(
                    order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message="订单提交失败(InsertOrder返回0)",
                    error_code="INSERT_ORDER_FAILED"
                )

            with self._order_lock:
                self._orders.setdefault(order.order_id, __import__('copy').deepcopy(order))  # 回执不覆写回调已更新量/终态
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
            # 登记券商号并重放早到回调(迭代121: 返回值即 order_xtp_id)
            try:
                self.register_exchange_order_id(str(_xtp_id), order.order_id)
            except Exception as _re:
                logger.error(f"XTP券商号登记/重放失败待对账: {_re}")
                return ExecutionResult(
                    order_id=order.order_id,
                    status=ExecutionStatus.UNKNOWN,
                    message="报单已受理但券商号登记失败,结果未知待对账",
                    exchange_order_id=str(_xtp_id),
                    error_code="SUBMIT_UNKNOWN",
                    details={"operation": "submit",
                             "reconciliation_required": True})
            logger.info(f"XTP Pro报单已受理: {order.order_id} -> {_xtp_id}")
            return ExecutionResult(
                order_id=order.order_id,
                status=ExecutionStatus.SUCCESS,
                message="报单已受理",
                exchange_order_id=str(_xtp_id),
                details={"operation": "submit"},
            )

        except Exception as e:
            if not _dispatched:
                # 发出前异常(参数/映射)是本地拒绝,不得伪装待对账
                logger.error(f"提交订单到XTP Pro发出前失败: {e}")
                with self._order_lock:
                    self._orders.pop(order.order_id, None)
                return ExecutionResult(
                    order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message=f"订单提交失败(未发出): {str(e)}",
                    error_code="SUBMIT_REJECTED")
            logger.error(f"提交订单到XTP Pro异常结果未知待对账: {e}")
            return ExecutionResult(
                order_id=order.order_id,
                status=ExecutionStatus.UNKNOWN,
                message=f"订单提交异常,可能已受理待对账: {str(e)}",
                error_code="SUBMIT_UNKNOWN",
                details={"operation": "submit", "reconciliation_required": True}
            )

    def cancel_order(self, order_id: str) -> ExecutionResult:
        """
        取消XTP Pro订单

        Args:
            order_id: 订单ID

        Returns:
            ExecutionResult: 执行结果
        """
        _dispatched = False
        try:
            logger.info(f"取消XTP Pro订单: {order_id}")

            if not self._logged_in:
                logger.error("未登录XTP Pro账户")
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message="未登录XTP Pro账户",
                    error_code="NOT_LOGGED_IN"
                )

            if order_id in self._orders:
                order = self._orders[order_id]
                
                if not XTP_AVAILABLE or self.is_simulated:
                    if getattr(order, 'is_completed', False):
                        return ExecutionResult(order_id=order_id, status=ExecutionStatus.FAILED,
                            message="订单已终态不可重复撤单", error_code="ORDER_COMPLETED")
                    try:
                        from core.trading.order_models import OrderStatus as _OS
                        order.order_status = _OS.CANCELLED
                    except Exception as _e:
                        # 状态没改成终态不得报模拟撤单成功可重复撤(迭代109)
                        return ExecutionResult(order_id=order_id, status=ExecutionStatus.FAILED,
                            message=f"模拟撤单状态更新失败: {_e}", error_code="CANCEL_STATE_FAILED")
                    logger.warning(f"XTP Pro模拟撤单（未真实撤单）: {order_id}")
                    return ExecutionResult(
                        order_id=order_id,
                        status=ExecutionStatus.SIMULATED,
                        message="模拟撤单（未真实下单/撤单）",
                        simulated=True,
                        details={"operation": "cancel", "simulated": True},
                    )

                if getattr(order, 'is_completed', False):
                    return ExecutionResult(order_id=order_id, status=ExecutionStatus.FAILED,
                        message="订单已终态不可重复撤单", error_code="ORDER_COMPLETED")
                if getattr(self, '_XTPProTradingInterface__sdk_verified', False) is not True or getattr(self, 'is_real_broker', False) is not True:
                    return ExecutionResult(order_id=order_id, status=ExecutionStatus.FAILED,
                        message="XTP SDK表面未核实,拒绝实盘撤单", error_code="SDK_SURFACE_UNVERIFIED")
                # 真实模式：使用XTP API取消订单
                # 迭代101: Order模型无exchange_order_id字段, 此前真实撤单
                # 必AttributeError永远撤不掉。从映射反查/metadata取券商单号。
                _xtp_id = None
                for _eid, _oid in list(self._exchange_order_map.items()):
                    if _oid == order_id:
                        _xtp_id = _eid; break
                if _xtp_id is None:
                    _xtp_id = (getattr(order, 'metadata', None) or {}).get('exchange_order_id')
                if _xtp_id in (None, ''):
                    return ExecutionResult(
                        order_id=order_id, status=ExecutionStatus.FAILED,
                        message="无券商单号, 无法真实撤单, 待对账",
                        error_code="NO_EXCHANGE_ORDER_ID",
                        details={"operation": "cancel", "reconciliation_required": True})
                cancel_req = xtp_api.XTPOrderActionField()
                try:
                    cancel_req.order_xtp_id = int(_xtp_id)
                except (TypeError, ValueError):
                    cancel_req.order_xtp_id = _xtp_id
                cancel_req.order_client_id = self.client_id
                
                _dispatched = True
                result = self._xtp_api.CancelOrder(cancel_req)
                # 迭代121 P0: 官方文档 5.2.22 CancelOrder 返回
                # order_cancel_xtp_id, 0=撤单发送失败, 非0=发送成功。
                # 此前语义反转: 成功撤单报 FAILED, 失败撤单报已受理。
                if not (isinstance(result, int)
                        and not isinstance(result, bool) and result > 0):
                    logger.error(f"取消XTP Pro订单失败(CancelOrder返回{result!r})")
                    return ExecutionResult(
                        order_id=order_id,
                        status=ExecutionStatus.FAILED,
                        message="订单取消失败(CancelOrder返回0)",
                        error_code="CANCEL_ORDER_FAILED"
                    )

                logger.info(f"XTP Pro撤单请求已受理(未确认): {order_id} -> {result}")
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.PENDING,
                    message="撤单请求已受理",
                    details={"operation": "cancel", "cancel_confirmed": False,
                             "order_cancel_xtp_id": str(result)}
                )
            else:
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message="订单不存在",
                    error_code="ORDER_NOT_FOUND"
                )

        except Exception as e:
            logger.error(f"取消XTP Pro订单失败: {e}")
            if _dispatched:
                return ExecutionResult(
                    order_id=order_id, status=ExecutionStatus.UNKNOWN,
                    message=f"撤单调用异常结果未知待对账,禁止重发: {e}",
                    error_code="CANCEL_UNKNOWN",
                    details={'operation': 'cancel', 'cancel_confirmed': False,
                             'reconciliation_required': True})
            return ExecutionResult(
                order_id=order_id,
                status=ExecutionStatus.FAILED,
                message=f"订单取消失败: {str(e)}",
                error_code="CANCEL_FAILED"
            )

    def query_order_status(self, order_id: str, exchange_order_id=None) -> ExecutionResult:
        """
        查询订单状态

        Args:
            order_id: 订单ID

        Returns:
            ExecutionResult: 执行结果
        """
        try:
            logger.debug(f"查询XTP Pro订单状态: {order_id}")

            if not self._logged_in:
                logger.error("未登录XTP Pro账户")
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message="未登录XTP Pro账户",
                    error_code="NOT_LOGGED_IN"
                )

            _sim0 = __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(getattr(self, 'is_simulated', True), default=True)
            _ex = exchange_order_id
            if _ex is None:
                _ex = next((k for k, v in self._exchange_order_map.items()
                            if v == order_id), None)
            if _ex is not None and self._exchange_order_map.get(str(_ex)) not in (None, order_id):
                return ExecutionResult(order_id=order_id, status=ExecutionStatus.UNKNOWN,
                    message="券商单号与本地订单不一致拒绝串单查单", error_code="EXCHANGE_ORDER_MISMATCH",
                    details={'operation':'query','degraded':True,'reconciliation_required':True})
            _qfn = getattr(getattr(self, '_xtp_api', None),
                           'QueryOrderByXTPID', None)
            if not _sim0 and XTP_AVAILABLE and getattr(self,'is_real_broker',False) is True and getattr(self,'_XTPProTradingInterface__sdk_verified',False) is True and callable(_qfn) and _ex is not None:
                try:
                    _info = _qfn(int(_ex))
                except Exception as e:
                    logger.warning(f"XTP券商查单异常降级本地快照: {e}")
                    _info = None
                if _info is not None:
                    _raw = getattr(_info, 'order_status', None)
                    # 迭代121: 官方 XTP_ORDER_STATUS_INIT=0 为未发出/未知,
                    # 不得映射 submitted;异步查单 int 返回亦在此降级
                    _map = {1: 'filled',
                            2: 'partially_filled', 3: 'cancelled',  # 部成部撤终态与回调口径统一
                            4: 'submitted', 5: 'cancelled',
                            6: 'rejected'}
                    _mapped = _map.get(_raw) if isinstance(_raw, int) \
                        and not isinstance(_raw, bool) else None
                    if _mapped is not None:
                        import math as _m
                        _fq = getattr(_info, 'qty_traded', None)
                        _ta = getattr(_info, 'trade_amount', None)
                        _ap = (float(_ta)/int(_fq)) if (isinstance(_fq,int) and not isinstance(_fq,bool) and _fq>0
                               and isinstance(_ta,(int,float)) and not isinstance(_ta,bool)) else getattr(_info, 'avg_price', None)
                        return ExecutionResult(
                            order_id=order_id,
                            status=ExecutionStatus.SUCCESS,
                            message="查询成功(券商回报)",
                            details={'order_status': _mapped,
                                     'filled_quantity': int(_fq) if isinstance(_fq, int) and not isinstance(_fq, bool) else None,
                                     'avg_price': float(_ap) if isinstance(_ap, (int, float)) and not isinstance(_ap, bool) and _m.isfinite(_ap) and _ap > 0 else None,
                                     'operation': 'query',
                                     'source': 'broker_xtp', 'stale': False})
                    logger.warning(f"XTP券商查单未知状态码降级: {_raw!r}")
            if order_id in self._orders:
                order = self._orders[order_id]
                _sim = _sim0
                return ExecutionResult(
                    order_id=order_id,
                    status=(ExecutionStatus.SIMULATED if _sim
                            else ExecutionStatus.UNKNOWN),
                    message=("模拟查询（本地记录, 非券商回报）" if _sim
                             else "本地记录（非券商回报,可能陈旧）"),
                    simulated=_sim,
                    details={
                        "order_status": order.order_status.value,
                        "filled_quantity": order.filled_quantity,
                        "avg_price": getattr(order, 'filled_price', None),
                        "remaining_quantity": order.remaining_quantity,
                        "operation": "query", "simulated": _sim, "source": "local", "stale": True,
                        "degraded": True, "reconciliation_required": True,
                    }
                )
            else:
                # 本地无单(重启/已清理)不等于券商无单: UNKNOWN待对账
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.UNKNOWN,
                    message="本地无订单记录,券商状态未知待对账",
                    error_code="ORDER_UNKNOWN",
                    details={"operation": "query", "degraded": True,
                             "reconciliation_required": True}
                )

        except Exception as e:
            logger.error(f"查询XTP Pro订单状态失败: {e}")
            return ExecutionResult(
                order_id=order_id,
                status=ExecutionStatus.FAILED,
                message=f"订单状态查询失败: {str(e)}",
                error_code="QUERY_FAILED"
            )

    @staticmethod
    def _fund_from_asset(account_id, asset):
        """券商资产->FundInfo(iter222):字段有限非负互核,未评估
        字段(margin/profit_ratio/无balance时profit)以metadata
        assessed=False明示,不以0.0冒充已评估。非法返None。"""
        import math as _mf
        _acct = getattr(asset, 'account_id', None)
        if _acct is not None and (not isinstance(_acct, str)
                                  or _acct.strip() != str(account_id).strip()):
            return None
        _vals = {}
        for _k in ('cash', 'frozen_cash', 'total_asset'):
            _v = getattr(asset, _k, None)
            if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                    or not _mf.isfinite(float(_v)) or float(_v) < 0:
                return None
            _vals[_k] = float(_v)
        _has_bal = hasattr(asset, 'balance') \
            and getattr(asset, 'balance') is not None
        _profit = 0.0
        if _has_bal:
            _b = getattr(asset, 'balance')
            if isinstance(_b, bool) or not isinstance(_b, (int, float)) \
                    or not _mf.isfinite(float(_b)):
                return None
            _profit = _vals['total_asset'] - float(_b)
        from core.trading.account_models import FundInfo
        try:
            return FundInfo(
                account_id=account_id,
                total_balance=_vals['cash'] + _vals['frozen_cash'],
                available_balance=_vals['cash'],
                frozen_balance=_vals['frozen_cash'],
                market_value=_vals['total_asset'] - _vals['cash'],
                total_assets=_vals['total_asset'],
                profit_loss=_profit,
                profit_loss_ratio=0.0, margin_used=0.0,
                margin_available=_vals['cash'], maintenance_margin=0.0,
                update_time=datetime.now(),
                metadata={'source': 'broker_xtp',
                          'margin_assessed': False,
                          'profit_assessed': bool(_has_bal),
                          'profit_ratio_assessed': False})
        except Exception:
            return None

    def query_fund_info(self, account_id: str):
        _bound = getattr(self, 'bound_account_id', None)
        if not _bound:
            return None
        if _bound and account_id != _bound:
            logger.warning("查询账户与绑定账户不一致,拒绝串号")
            return None
        try:
            logger.debug(f"查询XTP Pro账户资金信息: {account_id}")

            if not self._logged_in:
                logger.warning("未登录XTP Pro账户")
                return None

            if XTP_AVAILABLE and getattr(self, '_xtp_api', None) is not None and not getattr(self,'is_simulated',True) and getattr(self,'is_real_broker',False) is True and getattr(self,'_XTPProTradingInterface__sdk_verified',False) is True:
                asset = self._xtp_api.QueryAsset()
                if isinstance(asset, (int, bool)):
                    # 官方异步查询返回 int,数据走回调;不得当资金对象
                    logger.warning("XTP QueryAsset 异步返回,无同步资金数据")
                    return None
                if asset:
                    return self._fund_from_asset(account_id, asset)
                logger.warning("XTP QueryAsset 无结果,不以本地快照冒充实时资金")
                return None
            try:
                from core.trading.account_manager import AccountManager
                from core.containers import get_service_container
                from core.events.event_bus import EventBus, get_event_bus
                service_container = get_service_container()
                event_bus = service_container.try_resolve(EventBus) or get_event_bus()
                account_manager = service_container.try_resolve(AccountManager) or AccountManager(service_container, event_bus)
                fund_info = account_manager.get_fund_info(account_id)
                if fund_info:
                    _md = {**(fund_info.metadata or {}),
                           'source': 'local_snapshot', 'stale': True}
                    _md.setdefault('margin_assessed', False)
                    fund_info.metadata = _md
                    return fund_info

                account = account_manager.get_account(account_id)
                if account:
                    from core.trading.account_models import FundInfo
                    fund_info = FundInfo(
                        account_id=account_id,
                        total_balance=account.balance,  # balance含冻结,不双计
                        available_balance=account.available_balance,
                        frozen_balance=account.frozen_balance,
                        market_value=account.market_value,
                        total_assets=account.total_assets,
                        profit_loss=account.profit_loss,
                        profit_loss_ratio=account.profit_loss_ratio,
                        margin_used=0.0,
                        margin_available=account.available_balance,
                        maintenance_margin=account.maintenance_margin,
                        update_time=getattr(account, 'update_time', None) or datetime.now(),
                        metadata={'source': 'local_snapshot', 'stale': True, 'margin_assessed': False}
                    )
                    logger.debug(f"从Account构建资金信息成功: {account_id}")
                    return fund_info

                logger.warning(f"AccountManager中未找到账户: {account_id}")

            except ImportError as e:
                logger.warning(f"AccountManager不可用: {e}")
            except Exception as e:
                logger.warning(f"通过AccountManager获取资金信息失败: {e}")

            if XTP_AVAILABLE and not getattr(self,'is_simulated',True) and getattr(self,'is_real_broker',False) is True and getattr(self,'_XTPProTradingInterface__sdk_verified',False) is True:
                asset = self._xtp_api.QueryAsset()
                if asset and not isinstance(asset, (int, bool)):
                    fund_info = self._fund_from_asset(account_id, asset)
                    if fund_info is not None:
                        logger.debug(f"通过XTP API获取资金信息成功: {account_id}")
                    return fund_info

            logger.warning(f"无法获取XTP Pro账户资金信息: {account_id}")
            return None

        except Exception as e:
            logger.error(f"查询XTP Pro账户资金信息失败: {e}")
            return None

    def query_positions(self, account_id: str):
        _bound = getattr(self, 'bound_account_id', None)
        if not _bound:
            return None
        if _bound and account_id != _bound:
            logger.warning("查询账户与绑定账户不一致,拒绝串号")
            return None
        try:
            logger.debug(f"查询XTP Pro账户持仓信息: {account_id}")

            if not self._logged_in:
                logger.warning("未登录XTP Pro账户")
                return None  # None=查询失败, []=真空仓

            if XTP_AVAILABLE and getattr(self, '_xtp_api', None) is not None and not getattr(self,'is_simulated',True) and getattr(self,'is_real_broker',False) is True and getattr(self,'_XTPProTradingInterface__sdk_verified',False) is True:
                pass  # 券商优先,下方 QueryPosition;本地持仓不得冒充券商真仓
            else:
                # 无券商API时本地持仓不是券商真仓,返回None保留本地不假同步
                logger.warning("XTP API不可用,持仓查询返回None不冒充真仓")
                return None
            if XTP_AVAILABLE and not getattr(self,'is_simulated',True) and getattr(self,'is_real_broker',False) is True and getattr(self,'_XTPProTradingInterface__sdk_verified',False) is True:
                positions_data = self._xtp_api.QueryPosition()
                if isinstance(positions_data, (int, bool)):
                    logger.warning("XTP QueryPosition 异步返回,无同步持仓数据")
                    return None
                positions = []

                if positions_data is not None:
                    from core.trading.account_models import Position
                    from core.trading.account_models import PositionSide
                    from core.plugin_types import AssetType

                    _seen222 = set()
                    for pos in positions_data:
                        import math as _mp
                        _vals = [getattr(pos,_k,None) for _k in ('quantity','can_use_quantity','open_price','last_price','market_value','unrealized_pnl')]
                        if any(isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _mp.isfinite(_v) for _v in _vals):
                            logger.error("XTP持仓行非有限整批拒绝不假同步"); return None
                        # iter222: 量须整数,100.5不得int()截断成100
                        if float(pos.quantity) != int(float(pos.quantity)) \
                                or float(pos.can_use_quantity) != int(float(pos.can_use_quantity)):
                            logger.error("XTP持仓量非整数整批拒绝"); return None
                        _acct222 = getattr(pos, 'account_id', None)
                        if _acct222 is not None and (
                                not isinstance(_acct222, str)
                                or _acct222.strip() != str(account_id).strip()):
                            logger.error("XTP持仓行异户整批拒绝"); return None
                        from core.symbol_identity import (
                            a_share_market_code as _amc222,
                            canonical_key as _ck222,
                            identity_conflict as _ic222)
                        _ticker = getattr(pos, 'ticker', None)
                        if _ic222([_ticker]):
                            logger.error("XTP持仓标的身份非法整批拒绝"); return None
                        _mkt222, _code222 = _amc222(_ticker)
                        _canon222 = (f'{_code222}.{_mkt222}' if _mkt222
                                     else _ck222(_ticker))
                        _side222 = 'long' if pos.quantity > 0 else 'short'
                        if pos.quantity != 0:
                            if (_canon222, _side222) in _seen222:
                                logger.error("XTP持仓重复行整批拒绝"); return None
                            _seen222.add((_canon222, _side222))
                        if pos.quantity == 0:
                            continue  # 零量不判SHORT假仓
                        if pos.can_use_quantity < 0 or abs(pos.can_use_quantity) > abs(pos.quantity) or pos.open_price <= 0 or pos.last_price <= 0:
                            logger.error("XTP持仓行量价非法整批拒绝"); return None
                        position = Position(
                            position_id=f"{account_id}_{pos.ticker}",
                            account_id=account_id,
                            asset_type=AssetType.STOCK_A,
                            stock_code=pos.ticker,
                            stock_name=pos.ticker,
                            side=PositionSide.LONG if pos.quantity > 0 else PositionSide.SHORT,
                            quantity=int(abs(pos.quantity)),
                            available_quantity=int(abs(pos.can_use_quantity)),
                            open_price=pos.open_price,
                            current_price=pos.last_price,
                            market_value=pos.market_value,
                            cost_price=pos.open_price,
                            cost_value=pos.open_price * abs(pos.quantity),
                            profit_loss=pos.unrealized_pnl,
                            profit_loss_ratio=(pos.unrealized_pnl / (pos.open_price*abs(pos.quantity)) if pos.open_price > 0 and pos.quantity else 0),
                            # iter222: 开仓时间未知不盖now冒新仓,
                            # 哨兵+metadata标记(同步层保留本地open_time)
                            open_time=datetime.now() - __import__(
                                'datetime').timedelta(seconds=901),
                            update_time=datetime.now(),
                            metadata={'open_time_unknown': True}
                        )
                        positions.append(position)

                    logger.debug(f"通过XTP API获取持仓信息成功: {account_id}, 数量: {len(positions)}")
                    return positions

            logger.warning(f"无法获取XTP Pro账户持仓信息: {account_id}")
            return None

        except Exception as e:
            logger.error(f"查询XTP Pro账户持仓信息失败: {e}")
            return None

    def _setup_callbacks(self) -> bool:
        """设置XTP回调函数; 任一注册失败返False, 调用方不得报连接成功"""
        try:
            if not XTP_AVAILABLE or getattr(self, '_XTPProTradingInterface__sdk_verified', False) is not True:
                self._callbacks_ok = False
                self.last_connect_error = 'sdk_surface_unverified'
                return False

            # 订单状态回调
            self._xtp_api.SetOnOrderEvent(self._on_order_event)
            
            # 成交回报回调
            self._xtp_api.SetOnTradeEvent(self._on_trade_event)
            
            # 错误回调
            self._xtp_api.SetOnErrorEvent(self._on_error_event)
            
            logger.info("XTP Pro回调函数设置完成")
            self._callbacks_ok = True
            return True

        except Exception as e:
            logger.error(f"设置XTP Pro回调函数失败: {e}")
            self._callbacks_ok = False
            self.last_connect_error = f'callback_setup_failed:{e}'
            return False

    def _queue_pending_callback(self, kind, fields):
        """未匹配回调入有界待对账队列(迭代118 P0): 此前直接丢弃,
        成交/终态永不入账。map 建立后 register_exchange_order_id 重放。"""
        q = self.__dict__.setdefault('_pending_callbacks', [])
        q.append((kind, dict(fields)))
        while len(q) > 10000:
            _dropped = q.pop(0)
            self._pending_callback_dropped = getattr(self,'_pending_callback_dropped',0)+1
            _dids = self.__dict__.setdefault('_pending_callback_dropped_ids', [])
            _dids.append(str((_dropped[1] or {}).get('order_id')))
            del _dids[:-1000]
            self.last_error = f'待对账回调丢弃待人工对账:{_dids[-1]}'
            logger.error(f"待对账回调队列超限丢弃最旧,累计{self._pending_callback_dropped}")
        self.last_error = f'未匹配回调待对账:{kind}:{fields.get("order_xtp_id")}'

    def register_exchange_order_id(self, exchange_order_id, order_id):
        with self._order_lock:
            _prev = self._exchange_order_map.get(str(exchange_order_id))
            if _prev is not None and _prev != order_id:
                logger.error(f"exchange_id已映射{_prev}拒绝改指{order_id}防回报串单")
                return 0
            self._exchange_order_map[str(exchange_order_id)] = order_id
            q = self.__dict__.setdefault('_pending_callbacks', [])
            replay = [x for x in q if str(x[1].get('order_xtp_id')) == str(exchange_order_id)]
            self._pending_callbacks = [x for x in q if x not in replay]
        from types import SimpleNamespace as _NS
        _done=0
        for kind, fields in replay:
            try:
                if kind == 'order':
                    self._on_order_event(_NS(**fields))
                else:
                    self._on_trade_event(_NS(**fields))
                _done+=1
            except Exception as e:
                logger.error(f"待对账回调重放失败保留: {e}")
                with self._order_lock:
                    self.__dict__.setdefault('_pending_callbacks',[]).append((kind,fields))
        return _done

    def _on_order_event(self, order_info, _generation=None):
        # 迭代129: 旧会话迟到回调不落账;未登录/已断开不处理
        if _generation is not None and _generation != getattr(self,'_session_generation',0):
            logger.warning("XTP旧会话订单回调丢弃"); return
        if getattr(self,'_logged_in',False) is not True and getattr(self,'is_simulated',True) is not True:
            logger.warning("XTP未登录订单回调丢弃"); return
        with self._order_lock:
            return self._on_order_event_locked(order_info)

    def _on_order_event_locked(self, order_info):
        """
        订单状态回调
        
        Args:
            order_info: XTP订单信息
        """
        try:
            logger.debug(f"XTP Pro订单状态回调: order_xtp_id={order_info.order_xtp_id}, "
                        f"order_status={order_info.order_status}")
            
            # 根据exchange_order_id查找本地订单
            exchange_order_id = str(order_info.order_xtp_id)
            order_id = self._exchange_order_map.get(exchange_order_id)
            
            if not order_id or order_id not in self._orders:
                # InsertOrder不回券商号: 仅当恰一笔待认领本地单时认领,多笔歧义不猜
                _mapped=set(self._exchange_order_map.values())
                _cand=[_k for _k,_v in self._orders.items() if _k not in _mapped
                       and str(getattr(getattr(_v,'order_status',None),'value',getattr(_v,'order_status',''))).lower() in ('pending','submitted','partially_filled')]
                # 认领须标的/数量与回报一致(字段存在时),不一致不猜防串单
                _ticker=getattr(order_info,'ticker',None)
                _qty=getattr(order_info,'quantity',None)
                if _ticker:
                    _cand=[_k for _k in _cand if str(getattr(self._orders[_k],'stock_code',''))==str(_ticker)]
                if isinstance(_qty,int) and not isinstance(_qty,bool) and _qty>0:
                    _cand=[_k for _k in _cand if int(getattr(self._orders[_k],'order_quantity',0) or 0)==_qty]
                if len(_cand)==1 and _ticker and isinstance(_qty,int) and not isinstance(_qty,bool) and _qty>0:
                    order_id=_cand[0]
                    logger.warning(f"XTP回报认领唯一待对账本地单: {exchange_order_id}->{order_id}")
                    # 经register重放先到成交队列,防成交入队永不重放
                    self.register_exchange_order_id(exchange_order_id, order_id)
                else:
                    logger.warning(f"未找到对应的本地订单入待对账队列: {exchange_order_id}")
                    self._queue_pending_callback('order', {
                        'order_xtp_id': getattr(order_info, 'order_xtp_id', exchange_order_id),
                        'order_status': getattr(order_info, 'order_status', None),
                        'filled_quantity': getattr(order_info, 'filled_quantity', getattr(order_info,'qty_traded',None)),
                        'qty_traded': getattr(order_info, 'qty_traded', None),
                        'trade_amount': getattr(order_info, 'trade_amount', None),
                        'ticker': getattr(order_info, 'ticker', None),
                        'quantity': getattr(order_info, 'quantity', None),
                        'avg_price': getattr(order_info, 'avg_price', None)})
                    return
            order = self._orders[order_id]
            # 已映射回报同样核标的:交易所号跨日复用/映射残留时错票不记账
            _tk=getattr(order_info,'ticker',None)
            if _tk:
                from core.symbol_identity import symbols_match as _sm
                if not _sm(str(_tk), str(getattr(order,'stock_code',''))):
                    order.metadata['reconciliation_required']=True
                    self.last_error=f"XTP订单回报标的不符拒绝记账:{_tk}!={getattr(order,'stock_code','')}"
                    logger.error(self.last_error); return
            old_status = order.order_status
            
            # 映射XTP订单状态到系统订单状态
            xtp_status = order_info.order_status
            
            # 迭代122: 官方状态0-7(INIT/ALLTRADED/PARTTRADEDQUEUEING/
            # PARTTRADEDNOTQUEUEING/NOTRADEQUEUEING/CANCELED/REJECTED/UNKNOWN)
            # 3=部成不再排队为终态;模拟49-54保留兼容本地模拟
            _official_map={0:None,1:OrderStatus.FILLED,2:OrderStatus.PARTIALLY_FILLED,
                           3:OrderStatus.CANCELLED,4:OrderStatus.SUBMITTED,
                           5:OrderStatus.CANCELLED,6:OrderStatus.REJECTED,7:None,
                           49:OrderStatus.SUBMITTED,50:OrderStatus.CANCELLED,
                           51:OrderStatus.PARTIALLY_FILLED,52:OrderStatus.FILLED,
                           53:OrderStatus.REJECTED,54:None}
            new_status=_official_map.get(xtp_status) if isinstance(xtp_status,int) and not isinstance(xtp_status,bool) else None
            if new_status is None:
                order.metadata['reconciliation_required'] = True
                order.metadata['last_unknown_xtp_status'] = str(xtp_status)
                logger.warning(f"XTP未知状态保留原状态待对账: {order_id} {xtp_status}")
                return
            if old_status in (OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.EXPIRED, OrderStatus.FAILED):
                logger.warning(f"XTP终态订单迟到回调不复活: {order_id} {old_status.value}->{new_status.value}")
                return
            _rank = {OrderStatus.PENDING: 0, OrderStatus.SUBMITTED: 1, OrderStatus.PARTIALLY_FILLED: 2}
            if new_status in _rank and old_status in _rank and _rank[new_status] < _rank[old_status]:
                logger.warning(f"XTP迟到回调降级拒绝: {order_id} {old_status.value}->{new_status.value}")
                return
            if old_status != new_status:
                order.order_status = new_status
                logger.info(f"订单状态更新: {order_id} {old_status.value} -> {new_status.value}")
            _prev_qty = int(order.filled_quantity or 0)
            _qty_increased = False
            # 记账单源:成交回调增量;订单累计量非终态只对账防双计,终态落定
            _broker_cum = _prev_qty
            if not hasattr(order_info, 'filled_quantity') and isinstance(getattr(order_info,'qty_traded',None), int):
                order_info.filled_quantity = order_info.qty_traded
                _ta=getattr(order_info,'trade_amount',None)
                if isinstance(_ta,(int,float)) and not isinstance(_ta,bool) and order_info.qty_traded>0:
                    order_info.avg_price = float(_ta)/order_info.qty_traded
            if hasattr(order_info, 'filled_quantity') and isinstance(order_info.filled_quantity, int) and not isinstance(order_info.filled_quantity, bool):
                _broker_cum = min(order_info.filled_quantity, order.order_quantity)
                if order_info.filled_quantity < _prev_qty:
                    order.metadata['reconciliation_required'] = True
                    logger.warning(f"XTP成交量倒退拒绝: {order_id}")
                elif new_status in (OrderStatus.FILLED, OrderStatus.CANCELLED,
                                    OrderStatus.REJECTED, OrderStatus.EXPIRED):
                    if order_info.filled_quantity > order.order_quantity:
                        order.metadata['reconciliation_required'] = True
                    order.filled_quantity = _broker_cum
                    _qty_increased = order.filled_quantity > _prev_qty
                    order.metadata.pop('fill_pending_reconcile', None)
                elif order_info.filled_quantity != _prev_qty:
                    if order_info.filled_quantity > order.order_quantity:
                        order.metadata['reconciliation_required'] = True
                    order.metadata['broker_cumulative_filled'] = order_info.filled_quantity
                    order.metadata['fill_pending_reconcile'] = True
                else:
                    order.metadata.pop('fill_pending_reconcile', None)
            # 状态与量一致性:不符标对账不静默
            if new_status == OrderStatus.FILLED and max(order.filled_quantity, _broker_cum) < order.order_quantity:
                order.metadata['reconciliation_required'] = True
            if new_status == OrderStatus.PARTIALLY_FILLED and max(order.filled_quantity, _broker_cum) >= order.order_quantity:
                order.metadata['reconciliation_required'] = True
            if new_status == OrderStatus.CANCELLED and _qty_increased:
                order.metadata['reconciliation_required'] = True
            if hasattr(order_info, 'avg_price') and _qty_increased:
                import math as _m
                if isinstance(order_info.avg_price, (int, float)) and not isinstance(order_info.avg_price, bool) and _m.isfinite(order_info.avg_price) and order_info.avg_price > 0:
                    order.filled_price = order_info.avg_price
                else:
                    order.metadata['reconciliation_required'] = True
            # remaining_quantity是计算属性，不需要设置
            
            # 发布订单状态变更事件（在更新所有信息之后）
            if old_status != new_status and self.event_bus and EVENT_BUS_AVAILABLE:
                try:
                    self.event_bus.publish(
                        'order_status_changed',
                        order_id=order_id,
                        old_status=old_status.value,
                        new_status=new_status.value,
                        exchange_order_id=exchange_order_id,
                        filled_quantity=order.filled_quantity,
                        remaining_quantity=order.remaining_quantity
                    )
                except Exception as e:
                    logger.error(f"发布订单状态变更事件失败: {e}")
            _scb = getattr(self, 'status_callback', None)
            if callable(_scb) and old_status != new_status:
                try:
                    _scb(order_id, new_status.value, exchange_order_id,
                         order.filled_quantity)
                except Exception as e:
                    order.metadata['reconciliation_required'] = True
                    logger.error(f"XTP状态落账回调失败待对账: {e}")
        except Exception as e:
            logger.error(f"处理XTP Pro订单状态回调失败: {e}")

    def _on_trade_event(self, trade_info, _generation=None):
        if _generation is not None and _generation != getattr(self,'_session_generation',0):
            logger.warning("XTP旧会话成交回调丢弃"); return
        if getattr(self,'_logged_in',False) is not True and getattr(self,'is_simulated',True) is not True:
            logger.warning("XTP未登录成交回调丢弃"); return
        with self._order_lock:
            return self._on_trade_event_locked(trade_info)

    def _on_trade_event_locked(self, trade_info):
        """
        成交回报回调
        
        Args:
            trade_info: XTP成交信息
        """
        try:
            logger.debug(f"XTP Pro成交回报: order_xtp_id={trade_info.order_xtp_id}, "
                        f"trade_price={trade_info.price}, trade_volume={trade_info.quantity}")
            
            # 根据exchange_order_id查找本地订单
            exchange_order_id = str(trade_info.order_xtp_id)
            order_id = self._exchange_order_map.get(exchange_order_id)
            
            if not order_id or order_id not in self._orders:
                logger.warning(f"未找到对应的本地订单入待对账队列: {exchange_order_id}")
                self._queue_pending_callback('trade', {
                    'order_xtp_id': getattr(trade_info, 'order_xtp_id', exchange_order_id),
                    'price': getattr(trade_info, 'price', None),
                    'quantity': getattr(trade_info, 'quantity', None),
                    'ticker': getattr(trade_info, 'ticker', None),
                    'report_index': getattr(trade_info, 'report_index', None),
                    'market': getattr(trade_info, 'market', None),
                    'trade_id': getattr(trade_info, 'trade_id', None),
                    'exec_id': getattr(trade_info, 'exec_id', None)})
                return
            order = self._orders[order_id]
            _tk=getattr(trade_info,'ticker',None)
            if _tk:
                from core.symbol_identity import symbols_match as _sm
                if not _sm(str(_tk), str(getattr(order,'stock_code',''))):
                    order.metadata['reconciliation_required']=True
                    self.last_error=f"XTP成交回报标的不符拒绝记账:{_tk}!={getattr(order,'stock_code','')}"
                    logger.error(self.last_error); return

            # 终态不复活:已撤/已拒/已成后迟到成交回报只登记对账
            if order.is_completed:
                order.metadata['reconciliation_required'] = True
                logger.warning(f"XTP终态订单迟到成交不复活: {order_id} {order.order_status.value}")
                return
            # 成交去重:重连重报同一trade_id不双计
            _ri = getattr(trade_info, 'report_index', None)
            _stable = getattr(trade_info, 'trade_id', None) or getattr(trade_info, 'exec_id', None)
            if _stable is not None and str(_stable).strip() in ('','0','0.0'): _stable=None
            _tid = (str(_stable) if _stable is not None else
                    (f"ri:{getattr(self,'_session_generation',0)}:{getattr(trade_info,'market','')}:{_ri}"
                     if _ri not in (None,'',0) and str(getattr(trade_info,'market','') or '') else None))
            if _tid is not None:
                _seen = getattr(self, '_seen_trade_ids', None)
                if _seen is None:
                    from collections import OrderedDict as _OD
                    _seen = self._seen_trade_ids = _OD()
                _key = (exchange_order_id, str(_tid))
                if _key in _seen:
                    logger.warning(f"XTP重复成交回报忽略: {order_id} {_tid}")
                    return
                # 校验通过才登记去重:首报非法不毒化,修正重报可再处理
            # 非有限/bool/非正拒绝,不毒化filled_price
            import math as _m
            _raw_price, _raw_qty = trade_info.price, trade_info.quantity
            if (isinstance(_raw_price, bool) or isinstance(_raw_qty, bool)
                    or not isinstance(_raw_price, (int, float))
                    or not isinstance(_raw_qty, (int, float))
                    or not _m.isfinite(_raw_price) or not _m.isfinite(_raw_qty)
                    or _raw_price <= 0 or _raw_qty <= 0):
                order.metadata['reconciliation_required'] = True
                self.last_error = f"XTP成交回报价量非法: price={_raw_price!r} qty={_raw_qty!r}"
                logger.warning(self.last_error)
                return
            if float(_raw_qty) != int(_raw_qty):
                order.metadata['reconciliation_required'] = True
                self.last_error = f"XTP成交数量非整数拒绝截断: {_raw_qty!r}"
                logger.warning(self.last_error)
                return
            if _tid is not None:
                _seen[_key] = True
                while len(_seen) > 200000:
                    _seen.popitem(last=False)  # 有界去重防长驻内存无界
            # 更新成交信息
            # 迭代121: 官方 XTPTradeReport.price 为 double(元),
            # 此前 /10000 把 9.01 成交记成 0.000901
            trade_price = float(_raw_price)
            trade_volume = int(_raw_qty)
            if order.filled_quantity + trade_volume > order.order_quantity:
                order.metadata['reconciliation_required'] = True
                logger.warning(f"XTP成交超量截断待对账: {order_id}")
                trade_volume = order.order_quantity - order.filled_quantity
                if trade_volume <= 0:
                    return
            trade_amount = trade_price * trade_volume
            
            # 更新订单的成交数量
            order.filled_quantity += trade_volume
            _bc = order.metadata.get('broker_cumulative_filled')
            if isinstance(_bc, int) and order.filled_quantity >= _bc:
                order.metadata.pop('fill_pending_reconcile', None)
            # remaining_quantity是计算属性，会自动更新
            
            # 计算加权平均价格
            if order.filled_quantity > 0:
                total_amount = order.filled_price * (order.filled_quantity - trade_volume) + trade_amount
                order.filled_price = total_amount / order.filled_quantity
            else:
                order.filled_price = trade_price
            
            # 检查订单是否完全成交
            if order.filled_quantity >= order.order_quantity:
                order.order_status = OrderStatus.FILLED
                logger.info(f"订单完全成交: {order_id}")
            elif order.filled_quantity > 0:
                order.order_status = OrderStatus.PARTIALLY_FILLED
            
            logger.info(f"成交回报: {order_id} 价格={trade_price:.2f} 数量={trade_volume} "
                       f"累计成交={order.filled_quantity} 剩余={order.remaining_quantity}")
            
            # 发布成交事件
            if self.event_bus and EVENT_BUS_AVAILABLE:
                try:
                    self.event_bus.publish(
                        'order_filled',
                        order_id=order_id,
                        account_id=getattr(order, 'account_id', None) or getattr(self, 'bound_account_id', None) or getattr(self, 'account_id', None),
                        trade_id=str(_tid) if _tid is not None else None,
                        exchange_order_id=exchange_order_id,
                        trade_price=trade_price,
                        trade_volume=trade_volume,
                        trade_amount=trade_amount,
                        filled_quantity=order.filled_quantity,
                        remaining_quantity=order.remaining_quantity,
                        avg_price=order.filled_price,
                        order_status=order.order_status.value
                    )
                except Exception as e:
                    logger.error(f"发布成交事件失败: {e}")
            _fcb = getattr(self, 'fill_callback', None)
            if callable(_fcb):
                try:
                    _ok = _fcb(order_id, trade_price, trade_volume,
                               str(_tid) if _tid is not None else None,
                               exchange_order_id)
                    if _ok is False:
                        # DB未记账但本地已计+去重已登记:保留可重试落账记录,
                        # 同fill_id重试由executor去重防双计(迭代120 P1)
                        order.metadata['reconciliation_required'] = True
                        _pend = self.__dict__.setdefault('_pending_fill_bookings', [])
                        _pend.append((order_id, trade_price, trade_volume,
                                      str(_tid) if _tid is not None else None,
                                      exchange_order_id))
                        while len(_pend) > 10000:
                            _pend.pop(0)
                            logger.error("XTP待重试成交落账队列超限丢弃最旧")
                        logger.warning(f"XTP成交DB未记账待重试: {order_id} {_tid}")
                except Exception as e:
                    order.metadata['reconciliation_required'] = True
                    _pend = self.__dict__.setdefault('_pending_fill_bookings', [])
                    _pend.append((order_id, trade_price, trade_volume,
                                  str(_tid) if _tid is not None else None,
                                  exchange_order_id))
                    while len(_pend) > 10000:
                        _pend.pop(0); logger.error("XTP待重试成交落账队列超限丢弃最旧")
                    logger.error(f"XTP成交落账回调失败待对账: {e}")
        except Exception as e:
            logger.error(f"处理XTP Pro成交回报回调失败: {e}")

    def retry_pending_fill_bookings(self) -> int:
        """重试DB未记账成交落账(同fill_id,executor去重防双计)。"""
        _fcb = getattr(self, 'fill_callback', None)
        _pend = self.__dict__.setdefault('_pending_fill_bookings', [])
        if not callable(_fcb) or not _pend:
            return 0
        _done = 0
        for _item in list(_pend):
            try:
                from core.bool_parsing import strict_bool as _sb181
                if _sb181(_fcb(*_item)):
                    _pend.remove(_item); _done += 1
            except Exception as e:
                logger.warning(f"XTP成交落账重试失败保留: {_item[0]} {e}")
        return _done

    def _on_error_event(self, error_info):
        """
        错误回调
        
        Args:
            error_info: XTP错误信息
        """
        try:
            error_id = error_info.error_id
            error_msg = error_info.error_msg if hasattr(error_info, 'error_msg') else str(error_info)
            
            logger.error(f"XTP Pro错误回调: error_id={error_id}, error_msg={error_msg}")
            
            # 发布错误事件
            if self.event_bus and EVENT_BUS_AVAILABLE:
                try:
                    self.event_bus.publish(
                        'xtp_error',
                        error_id=error_id,
                        error_msg=error_msg,
                        account_id=self.account_id,
                        timestamp=datetime.now().isoformat()
                    )
                except Exception as e:
                    logger.error(f"发布XTP错误事件失败: {e}")
            
            # 根据错误类型进行特殊处理（仅在XTP可用时）
            if XTP_AVAILABLE:
                if error_id == xtp_api.XTP_ERROR_CONNECT_FAILED:
                    logger.error("XTP连接失败，尝试重新连接...")
                    self._handle_connection_error()
                elif error_id == xtp_api.XTP_ERROR_LOGIN_FAILED:
                    logger.error("XTP登录失败，请检查账户信息")
                elif error_id == xtp_api.XTP_ERROR_ORDER_FAILED:
                    logger.error("XTP订单提交失败")
            
        except Exception as e:
            logger.error(f"处理XTP Pro错误回调失败: {e}")
    
    def _handle_connection_error(self):
        """处理连接错误，尝试重新连接"""
        try:
            logger.info("尝试重新连接XTP服务器...")
            
            # 断开现有连接
            self.disconnect()
            
            # 等待一段时间后重新连接
            import time
            time.sleep(5)
            
            # 重新连接
            from core.bool_parsing import receipt_ok as _rok_xtp
            if _rok_xtp(self.connect()):
                logger.info("XTP重新连接成功")
                if _rok_xtp(self.login()):
                    logger.info("XTP重新登录成功")
            else:
                logger.error("XTP重新连接失败")
                
        except Exception as e:
            logger.error(f"处理XTP连接错误失败: {e}")

    def _get_market_type(self, stock_code: str) -> int:
        """获取市场类型"""
        # 北交所(920/4/8开头)XTP市场枚举未核实,禁止默认落上海错市报单
        if stock_code.startswith(('920', '4', '8')):
            raise ValueError(f"XTP不支持/未核实北交所代码市场映射: {stock_code}")
        if not XTP_AVAILABLE:
            # 迭代121: 官方 XTP_MKT_SZ_A=1 / XTP_MKT_SH_A=2(此前反了)
            if stock_code.startswith('6'):
                return 2  # 上海市场
            elif stock_code.startswith('0') or stock_code.startswith('3'):
                return 1  # 深圳市场
            raise ValueError(f"无法识别股票代码市场: {stock_code}")
        if stock_code.startswith('6'):
            return xtp_api.XTP_MARKET_TYPE_SH
        elif stock_code.startswith('0') or stock_code.startswith('3'):
            return xtp_api.XTP_MARKET_TYPE_SZ
        raise ValueError(f"无法识别股票代码市场: {stock_code}")

    def _get_order_type(self, order_category) -> int:
        """获取订单类型"""
        from core.trading.order_models import OrderCategory
        
        if order_category not in (OrderCategory.LIMIT, OrderCategory.MARKET):
            # 迭代121: XTP 无止损/止损限价价格类型,未知类别不得默认限价
            raise ValueError(f"XTP不支持的订单类别: {order_category!r}")
        if not XTP_AVAILABLE:
            return {OrderCategory.LIMIT: 1, OrderCategory.MARKET: 2}[order_category]
        
        if order_category == OrderCategory.MARKET:
            return xtp_api.XTP_ORDER_TYPE_MARKET
        return xtp_api.XTP_ORDER_TYPE_LIMIT

    def _get_order_side(self, order_type) -> int:
        """获取订单方向"""
        from core.trading.order_models import OrderType
        
        # 迭代121: 未知方向不得默认卖出(SHORT/COVER 等压成普通卖出)
        if order_type not in (OrderType.BUY, OrderType.SELL):
            raise ValueError(f"XTP不支持的订单方向: {order_type!r}")
        if not XTP_AVAILABLE:
            return 1 if order_type == OrderType.BUY else 2
        if order_type == OrderType.BUY:
            return xtp_api.XTP_SIDE_BUY
        return xtp_api.XTP_SIDE_SELL

    def _generate_exchange_order_id(self, order: Order) -> str:
        """
        生成XTP Pro交易所订单ID

        Args:
            order: 订单对象

        Returns:
            str: 交易所订单ID
        """
        import time
        timestamp = int(time.time() * 1000)
        prefix = "SIM-XTPPRO" if getattr(self, "is_simulated", True) else "XTPPRO"
        return f"{prefix}{timestamp}{order.order_id[-8:]}"