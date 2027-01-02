"""
miniQMT交易接口

提供miniQMT交易执行功能，支持A股、港股、美股等市场。
基于FactorWeave-Quant交易接口标准实现，集成xttrader接口。

功能特性：
- 股票下单
- 订单撤单
- 订单查询
- 资金查询
- 持仓查询
- 多账户支持

作者: FactorWeave-Quant团队
版本: 1.0.0
日期: 2025-01-16
"""

import time
from datetime import datetime
from typing import Dict, List, Any, Optional
from dataclasses import dataclass, field

from loguru import logger

from core.trading.trading_types import ExecutionResult, ExecutionStatus, TradingInterface
from core.trading.order_models import Order, OrderType, OrderCategory

# xtquant (miniQMT) 延迟导入：
# import xtquant.xttrader 会加载原生 .pyd，可能触发 0xC0000005 (ACCESS_VIOLATION) 崩溃，
# 且原生崩溃无法被 try/except ImportError 捕获。因此延迟到首次 connect 时才导入，
# 避免在模块导入链（如 core.services）中加载 C 扩展导致进程崩溃。
xttrader = None
XTTRADER_AVAILABLE = False
_xttrader_import_attempted = False


def _ensure_xttrader_loaded():
    """延迟加载 xttrader（首次连接时调用），返回 XTTRADER_AVAILABLE 是否可用"""
    global xttrader, XTTRADER_AVAILABLE, _xttrader_import_attempted
    if _xttrader_import_attempted:
        return XTTRADER_AVAILABLE
    _xttrader_import_attempted = True
    try:
        import xtquant.xttrader as xttrader
        XTTRADER_AVAILABLE = True
        logger.info("xttrader (miniQMT) 加载成功")
    except ImportError:
        xttrader = None
        XTTRADER_AVAILABLE = False
        logger.warning("xttrader (miniQMT) 未安装，miniQMT交易功能不可用")
    return XTTRADER_AVAILABLE


@dataclass
class MiniQMTConfig:
    """miniQMT交易配置"""
    session_id: int = 0
    # 官方 xtquant 形态: XtQuantTrader(userdata_mini路径, session_id),
    # 无 ip/port/login。ip/port 为历史臆造字段, 保留兼容但不再使用。
    userdata_path: str = ""
    ip: str = "127.0.0.1"
    port: int = 58610
    account_type: str = "STOCK"  # STOCK, FUTURE, CREDIT
    account_id: str = ""
    password: str = field(default="", repr=False)


class MiniQMTTradingInterface(TradingInterface):
    """miniQMT交易接口"""

    is_simulated = True
    is_real_broker = False

    def __init__(self, config: MiniQMTConfig = None):
        """
        初始化miniQMT交易接口

        Args:
            config: miniQMT配置
        """
        # 注意：xttrader 为延迟加载（首次 connect 时导入），构造阶段无法判断其可用性，
        # 因此不再在此处 raise ImportError，改为 connect 时检测并降级。
        if not XTTRADER_AVAILABLE:
            logger.warning("xttrader (miniQMT) 尚未加载，将在首次连接时加载")

        import copy as _copy
        self.config = _copy.deepcopy(config) if config else MiniQMTConfig()  # iter178

        # xttrader连接
        self._trader = None
        self._account = None  # StockAccount 对象, 官方各接口 account 参数
        self._connected = False
        self._logged_in = False
        self.is_simulated = True; self.is_real_broker = False
        self._is_mock_interface = True; self._simulation_mode = True

        # 订单缓存
        self._orders: Dict[str, Dict] = {}
        import threading as _th; self._submit_lock=_th.Lock()

        # 性能统计
        self._stats = {
            'total_orders': 0,
            'successful_orders': 0,
            'failed_orders': 0,
            'total_cancels': 0,
            'failed_cancels': 0,
            'successful_cancels': 0
        }

        self.logger = logger.bind(interface="miniqmt_trading")
        self.logger.info("miniQMT交易接口初始化完成")

    def connect(self) -> bool:
        """连接miniQMT: 官方形态 XtQuantTrader(userdata_path, session_id)
        -> start() -> connect()==0。无 userdata_path 直接失败不假连。"""
        # 重连先断旧会话清登录态/账户缓存,防旧_logged_in冒充新连接已登录
        if self._trader is not None and not self.disconnect():
            self.logger.error("miniQMT旧会话断开未确认,拒绝重连防双会话")
            return False
        self._connected = False
        self._logged_in = False
        self._account = None
        try:
            _ensure_xttrader_loaded()
            if not XTTRADER_AVAILABLE:
                self.logger.warning("xttrader (miniQMT) 未安装，无法连接")
                return False
            path = getattr(self.config, 'userdata_path', '') or ''
            if not str(path).strip():
                self.logger.error(
                    "miniQMT userdata_path 未配置(需指向客户端 userdata_mini 目录),"
                    "无法连接; ip/port 不是官方连接参数")
                return False
            session_id = int(getattr(self.config, 'session_id', 0) or 0) \
                or int(time.time())
            self._trader = xttrader.XtQuantTrader(str(path), session_id)
            # 迭代120: 注册成交/委托回调(此前零接线,确认全靠5分钟轮询)。
            # 回调对象须持有引用防GC;注册失败不假连。
            _cb_cls = getattr(xttrader, 'XtQuantTraderCallback', object)
            _iface = self
            _gen = getattr(self, '_session_generation', 0)
            class _Cb(_cb_cls):
                def _stale(self):
                    if getattr(_iface, '_session_generation', 0) != _gen:
                        _iface.last_error = 'stale_session_callback'
                        return True
                    return False
                def on_stock_order(self, order):
                    if not self._stale(): _iface._on_stock_order(order)
                def on_stock_trade(self, trade):
                    if not self._stale(): _iface._on_stock_trade(trade)
                def on_order_error(self, err):
                    if not self._stale(): _iface._on_order_error(err)
                def on_cancel_error(self, err):
                    if not self._stale(): _iface._on_cancel_error(err)
                def on_disconnected(self):
                    if not self._stale(): _iface._on_disconnected()
            self._callback = _Cb()
            _reg = getattr(self._trader, 'register_callback', None)
            if callable(_reg):
                _reg(self._callback)
            else:
                self.logger.warning("xttrader无register_callback,仅轮询对账(degraded)")
                self.last_error = 'callback_register_unavailable'
            self._trader.start()
            connect_result = self._trader.connect()
            # False==0 不得判连接成功;官方返回码须真整数0
            if isinstance(connect_result, bool) or not isinstance(connect_result, int) or connect_result != 0:
                self.logger.error(f"miniQMT连接失败，错误代码: {connect_result}")
                self._stop_trader()
                return False
            self._connected = True
            self.logger.info("miniQMT交易连接成功")
            return True
        except Exception as e:
            self.logger.error(f"连接miniQMT失败: {e}")
            self._stop_trader()
            return False

    def _stop_trader(self) -> bool:
        """stop失败保留trader引用返False,不置终态丢引用。"""
        try:
            if self._trader is not None:
                stop = getattr(self._trader, 'stop', None)
                # stop返"false"/失败dict不得清会话;None(void)合法
                if callable(stop) and not __import__('core.bool_parsing', fromlist=['receipt_ok']).receipt_ok(stop(), none_ok=True):
                    self.logger.error("miniQMT trader stop返回失败,保留引用待重试")
                    return False
        except Exception as e:
            self.logger.error(f"miniQMT trader stop异常,保留引用待重试: {e}")
            return False
        self._trader = None
        self._connected = False
        self._logged_in = False
        self.is_simulated = True; self.is_real_broker = False
        self._is_mock_interface = True; self._simulation_mode = True
        self._account = None
        self._account_key = None
        # 迭代125: 清会话态与委托快照防跨账户串号
        if hasattr(self,'_orders'): self._orders.clear()
        self._orders_snapshot = None
        self._callback = None
        self.bound_account_id = None
        self._session_generation = getattr(self,'_session_generation',0)+1
        return True

    def _stock_account(self):
        """官方 StockAccount 对象(缓存); xttype 不可用时退回账号字符串
        仅供离线 mock, 真机 subscribe 会以返回值校验。"""
        _key = (str(getattr(self.config, 'account_id', '') or ''),
                str(getattr(self.config, 'account_type', 'STOCK') or 'STOCK'))
        if self._account is not None and getattr(self, '_account_key', None) == _key:
            return self._account
        self._account_key = _key
        try:
            from xtquant.xttype import StockAccount
            self._account = StockAccount(
                self.config.account_id,
                getattr(self.config, 'account_type', 'STOCK') or 'STOCK')
        except Exception:
            self._account = self.config.account_id
        return self._account

    def login(self) -> bool:
        """官方无 login: StockAccount + subscribe(account)==0 即订阅成功。
        客户端本身须已登录; subscribe 失败不冒充已登录。"""
        try:
            if not self._connected or self._trader is None:
                self.logger.error("未连接到miniQMT")
                return False
            if not str(getattr(self.config, 'account_id', '') or '').strip():
                self.logger.error("miniQMT account_id 未配置")
                return False
            result = self._trader.subscribe(self._stock_account())
            if isinstance(result, bool) or not isinstance(result, int) or result != 0:
                self._logged_in = False
                self.logger.error(f"miniQMT订阅账户失败，错误代码: {result}")
                return False
            self._logged_in = True
            self.is_simulated = False; self.is_real_broker = True
            self._is_mock_interface = False; self._simulation_mode = False
            self.logger.info("miniQMT账户订阅成功")
            return True
        except Exception as e:
            self._logged_in = False
            self.logger.error(f"miniQMT订阅账户失败: {e}")
            return False

    def disconnect(self) -> bool:
        """官方无 logout/disconnect: unsubscribe(查返回码) + stop(), 任一失败返False。"""
        ok = True
        try:
            if self._trader is not None and self._logged_in:
                unsub = getattr(self._trader, 'unsubscribe', None)
                if callable(unsub):
                    result = unsub(self._stock_account())
                    if isinstance(result, bool) or result not in (0, None):
                        self.logger.error(f"miniQMT取消订阅失败,错误代码: {result}")
                        ok = False
        except Exception as e:
            self.logger.error(f"miniQMT取消订阅异常: {e}")
            ok = False
        if not self._stop_trader():
            ok = False
        if ok:
            self.logger.info("miniQMT交易连接已断开")
        return ok

    def submit_order(self, order: Order) -> ExecutionResult:
        """提交订单"""
        if True:
            _bound = getattr(self, 'bound_account_id', None)
            if not _bound or not getattr(order, 'account_id', None) or order.account_id != _bound:
                return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED,
                                       message="真实接口未绑定账户或订单账户不一致拒绝串号", error_code="ACCOUNT_MISMATCH")
            _lk=getattr(self,'_submit_lock',None)
            if _lk is None:
                import threading as _th; _lk=self._submit_lock=_th.Lock()
            if not _lk.acquire(timeout=30):
                return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED,
                                       message="并发提交串行化拒绝重复报单", error_code="CONCURRENT_SUBMIT")
            try:
                return self._submit_order_locked(order)
            finally:
                _lk.release()
    def _submit_order_locked(self, order: Order) -> ExecutionResult:
        try:
            if order.order_id in getattr(self, '_orders', {}):
                return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED,
                                       message="同order_id已登记拒绝覆写重复报单", error_code="DUPLICATE_ORDER_ID")
            if not self._logged_in:
                return ExecutionResult(
                    order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message="未登录交易账户",
                    error_code="NOT_LOGGED_IN"
                )

            self.logger.info(f"提交订单: {order.order_id}, {order.stock_code}, {order.order_type.value}, {order.order_category.value}, {order.order_quantity}")

            # xtquant: order_type=买卖方向(23买/24卖),
            # price_type=报价类型(11限价/5最新价)。批次4 修正此前
            # 两者接反 + OrderType.MARKET 不存在的枚举误用。
            xt_order_type = self._convert_order_side(order.order_type)
            xt_price_type = self._convert_order_type(order.order_category)

            # 迭代121: 接口层校验+代码后缀归一(xtquant 要求 600000.SH 形式,
            # 裸代码恒被拒;限价 0/NaN 不得改 0 发出)
            import math as _m
            _px, _qty = order.order_price, order.order_quantity
            if (isinstance(_qty, bool) or not isinstance(_qty, (int, float))
                    or not _m.isfinite(_qty) or _qty <= 0
                    or float(_qty) != int(_qty)):
                return ExecutionResult(order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message=f"订单数量非法拒绝报单: {_qty!r}",
                    error_code="INVALID_QUANTITY")
            from core.trading.order_models import OrderCategory as _OC
            if order.order_category == _OC.LIMIT and (
                    isinstance(_px, bool) or not isinstance(_px, (int, float))
                    or not _m.isfinite(_px) or _px <= 0):
                return ExecutionResult(order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message=f"限价单价格非法拒绝报单: {_px!r}",
                    error_code="INVALID_PRICE")
            _code = str(order.stock_code or '').strip().upper()
            if '.' not in _code:
                from core.quant_rules import infer_market
                _mkt = infer_market(_code)
                if _mkt is None:
                    return ExecutionResult(order_id=order.order_id,
                        status=ExecutionStatus.FAILED,
                        message=f"股票代码市场未知拒绝报单: {_code!r}",
                        error_code="INVALID_STOCK_CODE")
                _code = f"{_code}.{_mkt}"

            self._dispatched_order_id = order.order_id
            order_result = self._trader.order_stock(
                account=self._stock_account(),
                stock_code=_code,
                order_type=xt_order_type,
                order_volume=int(_qty),
                price_type=xt_price_type,
                price=float(_px) if isinstance(_px, (int, float))
                and not isinstance(_px, bool) and _m.isfinite(_px) else 0,
                order_remark=str(order.order_id)[:64]
            )

            # 检查结果: xtquant order_stock 返回委托号 (>0 成功,
            # <=0/None 失败)。批次4: 此前把 0 当成功且单号为 "0" 假成功。
            if not isinstance(order_result, int) or isinstance(order_result, bool) \
                    or order_result <= 0:
                self._stats['failed_orders'] += 1
                error_msg = self._get_error_message(
                    order_result if isinstance(order_result, int) else -1)
                self.logger.error(f"订单提交失败: {error_msg} (raw={order_result!r})")
                return ExecutionResult(
                    order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message=f"订单提交失败: {error_msg}",
                    error_code=str(order_result),
                    details={"operation": "submit"},
                )

            # 缓存订单
            self._orders[order.order_id] = {
                'stock_code': order.stock_code,
                'order_type': order.order_type.value,
                'order_category': order.order_category.value,
                'order_quantity': order.order_quantity,
                'order_price': order.order_price,
                'submit_time': datetime.now(),
                'exchange_order_id': order_result,
            }

            while len(self._orders) > 10000:  # 容量上限淘汰最旧(迭代109)
                self._orders.pop(next(iter(self._orders)), None)
            self._stats['total_orders'] += 1
            self._stats['successful_orders'] += 1
            self._invalidate_orders_snapshot()

            self.logger.info(f"订单提交成功: {order.order_id}")
            return ExecutionResult(
                order_id=order.order_id,
                status=ExecutionStatus.SUCCESS,
                message="订单提交成功",
                exchange_order_id=str(order_result),
                details={"operation": "submit"},
            )

        except Exception as e:
            self._stats['failed_orders'] += 1
            if getattr(self,'_dispatched_order_id',None) != order.order_id:
                return ExecutionResult(order_id=order.order_id,status=ExecutionStatus.FAILED,message=f"发出前异常拒绝报单: {e}",error_code="PRE_DISPATCH_FAILED")
            self.logger.error(f"提交订单异常结果未知待对账: {e}")
            return ExecutionResult(
                order_id=order.order_id,
                status=ExecutionStatus.UNKNOWN,
                message=f"提交订单异常,可能已受理待对账: {str(e)}",
                error_code="SUBMIT_UNKNOWN",
                details={"operation": "submit", "reconciliation_required": True}
            )

    def _query_orders_cached(self, max_age=2.0):
        """委托全表短TTL缓存:对账逐单查/认领共用一轮快照防O(n*m);
        submit/cancel/回调失效缓存。快照仅供查单对账,不作下单依据。"""
        _now = time.time()
        _key = (str(getattr(self.config,'account_id','') or ''),
                getattr(self,'_session_generation',0))
        _c = getattr(self, '_orders_snapshot', None)
        # 迭代125: 快照键含账户+会话世代,年龄下界防时钟回拨永新鲜
        if _c is not None and len(_c) >= 3 and _c[2] == _key and -60 <= _now - _c[0] <= max_age:
            return __import__('copy').deepcopy(list(_c[1]))  # 深拷贝行防毒化缓存
        _orders = self._trader.query_stock_orders(account=self._stock_account())
        if _orders is None:  # 迭代128: SDK失败None不冒充真空表入缓存
            self.last_error='委托快照查询失败(None)不缓存'
            raise RuntimeError('query_stock_orders returned None')
        self._orders_snapshot = (_now, __import__('copy').deepcopy(list(_orders)), _key)
        return __import__('copy').deepcopy(list(self._orders_snapshot[1]))

    def _invalidate_orders_snapshot(self):
        self._orders_snapshot = None

    def _claim_by_remark(self, order_id):
        """UNKNOWN无券商号时按order_remark=本地order_id扫描认领;歧义不猜。"""
        try:
            _orders=self._query_orders_cached()
        except Exception as e:
            self.last_error=f'remark认领查询失败:{e}'; return None
        _hits=[]
        for _o in _orders:
            _r=_o.get('order_remark') if isinstance(_o,dict) else getattr(_o,'order_remark',None)
            if _r is None: _r=_o.get('remark') if isinstance(_o,dict) else getattr(_o,'remark',None)
            if str(_r)==str(order_id)[:64]:
                _oid=_o.get('order_id') if isinstance(_o,dict) else getattr(_o,'order_id',None)
                if _oid is not None: _hits.append(_oid)
        # 同委托号重复行只算一笔认领;行间冲突由查单互核判 UNKNOWN,
        # 不同委托号同 remark 才是认领歧义
        _uniq=list(dict.fromkeys(str(_h) for _h in _hits))
        if len(_uniq)==1:
            self._orders.setdefault(order_id,{})['exchange_order_id']=_hits[0]
            return _hits[0]
        if len(_uniq)>1: self.last_error=f'remark认领歧义{len(_uniq)}笔拒绝猜测:{order_id}'
        return None

    def cancel_order(self, order_id: str, exchange_order_id=None) -> ExecutionResult:
        """取消订单"""
        _dispatched = False
        try:
            if not self._logged_in:
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message="未登录交易账户",
                    error_code="NOT_LOGGED_IN"
                )

            self.logger.info(f"取消订单: {order_id}")

            # broker委托号: 入参(metadata落盘,跨重启)优先,其次提交缓存;
            # 本地ID(ORD+hex)绝不能拿去试,无号直接失败不发请求
            _ex = exchange_order_id
            if _ex is None:
                _ex = (self._orders.get(order_id) or {}).get('exchange_order_id')
            if _ex is None or str(_ex).strip() == '':
                _ex=self._claim_by_remark(order_id)
            if _ex is None or str(_ex).strip() == '':
                return ExecutionResult(
                    order_id=order_id, status=ExecutionStatus.FAILED,
                    message="无券商委托号且remark认领失败,无法撤单待对账",
                    error_code="NO_EXCHANGE_ORDER_ID")
            try:
                if isinstance(_ex, bool) or (isinstance(_ex, float) and _ex != int(_ex)):
                    raise ValueError('bool/float委托号拒绝截断')
                _ex_int = int(_ex)
                if isinstance(_ex, str) and str(_ex_int) != _ex.strip().lstrip('+'):
                    raise ValueError('委托号格式异常')
            except (TypeError, ValueError, OverflowError):
                return ExecutionResult(
                    order_id=order_id, status=ExecutionStatus.FAILED,
                    message="券商委托号非整数,无法撤单",
                    error_code="NO_EXCHANGE_ORDER_ID")
            # 迭代128: 撤单号归属核对,本地映射不一致拒绝;无映射时查快照核remark
            _local_ex = (self._orders.get(order_id) or {}).get('exchange_order_id')
            if _local_ex is not None and str(_local_ex) != str(_ex_int):
                return ExecutionResult(order_id=order_id,status=ExecutionStatus.FAILED,
                    message="撤单委托号与本地登记不一致拒绝",error_code="ORDER_OWNERSHIP_MISMATCH")
            if _local_ex is None:
                # 无本地映射:归属核对失败/快照不可用/remark缺失一律拒绝
                try:
                    _snap = self._query_orders_cached()
                except Exception:
                    _snap = None
                _hit = [o for o in (_snap or []) if str(o.get('order_id') if isinstance(o,dict) else getattr(o,'order_id',None)) == str(_ex_int)]
                _r = None; _acct = None
                if _hit:
                    _r = _hit[0].get('order_remark') if isinstance(_hit[0],dict) else getattr(_hit[0],'order_remark',None)
                    if _r is None:
                        _r = _hit[0].get('remark') if isinstance(_hit[0],dict) else getattr(_hit[0],'remark',None)
                    _acct = _hit[0].get('account_id') if isinstance(_hit[0],dict) else getattr(_hit[0],'account_id',None)
                _cfg_acct = str(getattr(self.config,'account_id','') or '')
                if not _hit or _r is None or str(_r) != str(order_id)[:64] or (_acct not in (None,'') and _cfg_acct and str(_acct) != _cfg_acct):
                    return ExecutionResult(order_id=order_id,status=ExecutionStatus.FAILED,
                        message="撤单委托号归属无法核实拒绝待对账",error_code="ORDER_OWNERSHIP_MISMATCH")
            _dispatched = True
            cancel_result = self._trader.cancel_order_stock(
                account=self._stock_account(),
                order_id=_ex_int
            )

            # 检查结果:严格 int 0 才受理(False==0/0.0/"0"/generator 不冒充)
            if isinstance(cancel_result, bool) or not isinstance(cancel_result, int):
                self._stats['failed_cancels'] += 1
                return ExecutionResult(
                    order_id=order_id, status=ExecutionStatus.UNKNOWN,
                    message=f"撤单回执形态未知待对账: {type(cancel_result).__name__}",
                    error_code="CANCEL_RECEIPT_UNKNOWN",
                    details={'operation': 'cancel', 'cancel_confirmed': False,
                             'reconciliation_required': True})
            if cancel_result != 0:
                self._stats['failed_cancels'] += 1
                error_msg = self._get_error_message(cancel_result)
                self.logger.error(f"订单取消失败: {error_msg}")
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message=f"订单取消失败: {error_msg}",
                    error_code=str(cancel_result)
                )

            # 未确认前不删本地缓存: 拒撤/成交回报仍需对账依据
            self._stats['total_cancels'] += 1
            self._invalidate_orders_snapshot()

            self.logger.info(f"撤单请求已受理(未确认): {order_id}")
            return ExecutionResult(
                order_id=order_id,
                status=ExecutionStatus.PENDING,
                message="撤单请求已受理",
                details={"operation": "cancel", "cancel_confirmed": False}
            )

        except Exception as e:
            self.logger.error(f"取消订单异常: {e}")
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
                message=f"取消订单异常: {str(e)}",
                error_code="EXCEPTION"
            )

    def query_order_status(self, order_id: str, exchange_order_id=None) -> ExecutionResult:
        """查询订单状态"""
        try:
            if not self._logged_in:
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message="未登录交易账户",
                    error_code="NOT_LOGGED_IN"
                )

            _ex = exchange_order_id
            if _ex is None:
                _ex = (self._orders.get(order_id) or {}).get('exchange_order_id')
            if _ex is None or str(_ex).strip() == '':
                _ex=self._claim_by_remark(order_id)
            if _ex is None or str(_ex).strip() == '':
                return ExecutionResult(
                    order_id=order_id, status=ExecutionStatus.FAILED,
                    message="无券商委托号且remark认领失败,无法查单待对账",
                    error_code="NO_EXCHANGE_ORDER_ID")
            try:
                if isinstance(_ex, bool) or (isinstance(_ex, float) and _ex != int(_ex)):
                    raise ValueError('bool/float委托号拒绝截断')
                _ex_int = int(_ex)
                if isinstance(_ex, str) and str(_ex_int) != _ex.strip().lstrip('+'):
                    raise ValueError('委托号格式异常')
            except (TypeError, ValueError, OverflowError):
                return ExecutionResult(
                    order_id=order_id, status=ExecutionStatus.FAILED,
                    message="券商委托号非整数,无法查单",
                    error_code="NO_EXCHANGE_ORDER_ID")
            # 官方无 query_stock_order 单查: query_stock_orders(account)
            # 返回委托列表, 按 order_id 过滤; 查不到不编造。
            _orders = self._query_orders_cached()
            # 同委托号多行全收互核:取首行会把异账户/异状态的第二行
            # 静默吞掉,冲突行必须 UNKNOWN 待对账不报已成;完全一致
            # 的重复行(快照重复)不误杀。委托号 bool/float截断不匹配。
            _matches = []
            for _o in (_orders or []):
                _oid = _o.get('order_id') if isinstance(_o, dict) \
                    else getattr(_o, 'order_id', None)
                if isinstance(_oid, bool) or _oid is None:
                    continue
                if isinstance(_oid, float) and _oid != int(_oid):
                    continue
                try:
                    if isinstance(_oid, str) and \
                            str(int(_oid.strip())) != _oid.strip().lstrip('+'):
                        continue
                    if int(_oid) == _ex_int:
                        _matches.append(_o)
                except (TypeError, ValueError, OverflowError):
                    continue
            order_query = _matches[0] if _matches else None

            if order_query:
                import math as _m

                def _present(obj, names):
                    _out = []
                    for n in names:
                        v = obj.get(n) if isinstance(obj, dict) \
                            else getattr(obj, n, None)
                        if v is not None and v != '':
                            _out.append(v)
                    return _out

                def _norm_num(v):
                    if isinstance(v, bool):
                        return ('bad', repr(v))
                    if isinstance(v, (int, float)):
                        return float(v) if _m.isfinite(float(v)) \
                            else ('bad', repr(v))
                    if isinstance(v, str):
                        try:
                            _f = float(v.strip())
                        except ValueError:
                            return ('bad', v)
                        return _f if _m.isfinite(_f) else ('bad', v)
                    return ('bad', repr(v))

                def _alias_num(obj, names):
                    """数值别名互核:等值放行,冲突返回 (None, True)。"""
                    _vals = _present(obj, names)
                    if not _vals:
                        return None, False
                    _norms = [_norm_num(v) for v in _vals]
                    if any(isinstance(x, tuple) for x in _norms) or \
                            max(_norms) - min(_norms) > 1e-9:
                        return None, True
                    return _norms[0], False

                def _alias_str(obj, names):
                    _vals = [str(v) for v in _present(obj, names)]
                    if not _vals:
                        return None, False
                    return _vals[0], len(set(_vals)) > 1

                def _row_signature(obj):
                    _sig = []
                    _conflict = False
                    _a, _c = _alias_str(obj, ('account_id',))
                    _sig.append(_a); _conflict |= _c
                    for _names in (('order_remark', 'remark'),):
                        _a, _c = _alias_str(obj, _names)
                        _sig.append(_a); _conflict |= _c
                    for _names in (('order_status', 'status'),
                                   ('traded_volume', 'filled_qty'),
                                   ('traded_price', 'avg_price'),
                                   ('remain_qty', 'remaining_quantity')):
                        _a, _c = _alias_num(obj, _names)
                        _sig.append(_a); _conflict |= _c
                    # 身份别名按规范键互核:600000 与 600000.SH 同股
                    # 不误杀,错市场/异股才冲突
                    _ids = _present(
                        obj, ('stock_code', 'symbol', 'code', 'ts_code'))
                    _canon = set()
                    for _v in _ids:
                        from core.symbol_identity import canonical_key as _ck, \
                            a_share_market_code as _amc
                        _k = _ck(_v)
                        if _k is not None and '.' not in _k:
                            _mkt, _code = _amc(_v)
                            if _mkt:
                                _k = f'{_code}.{_mkt}'
                        _canon.add(_k if _k is not None else repr(_v))
                    _sig.append(next(iter(_canon)) if len(_canon) == 1
                                else None)
                    _conflict |= len(_canon) > 1
                    return tuple(_sig), _conflict

                def _unknown(_msg, _code):
                    return ExecutionResult(
                        order_id=order_id, status=ExecutionStatus.UNKNOWN,
                        message=_msg, error_code=_code,
                        details={'degraded': True,
                                 'reconciliation_required': True})

                _sigs = [_row_signature(_o) for _o in _matches]
                if any(_c for _, _c in _sigs):
                    return _unknown(
                        "券商回报别名字段冲突,拒绝记账待对账",
                        "ALIAS_CONFLICT")
                if len({s for s, _ in _sigs}) > 1:
                    return _unknown(
                        f"同委托号{len(_matches)}行回报冲突,拒绝记账待对账",
                        "DUPLICATE_ORDER_ROWS")
                _acct, _ = _alias_str(order_query, ('account_id',))
                _cfg_acct = str(getattr(self.config, 'account_id', '') or '')
                if _acct is not None and _cfg_acct and str(_acct) != _cfg_acct:
                    return ExecutionResult(
                        order_id=order_id, status=ExecutionStatus.UNKNOWN,
                        message="券商回报账户与配置不一致,拒绝记账待对账",
                        error_code="ACCOUNT_MISMATCH",
                        details={'degraded': True,
                                 'reconciliation_required': True})
                _remark, _ = _alias_str(
                    order_query, ('order_remark', 'remark'))
                if _remark is not None and _remark != str(order_id)[:64]:
                    return _unknown(
                        "券商回报remark与本地单不一致,拒绝记账待对账",
                        "REMARK_MISMATCH")
                _raw, _ = _alias_num(order_query, ('order_status', 'status'))
                _map = {48:'pending',49:'pending',50:'submitted',51:'submitted',
                        52:'partially_filled',55:'partially_filled',
                        53:'cancelled',54:'cancelled',56:'filled',57:'rejected'}
                _mapped = _map.get(int(_raw)) if _raw is not None \
                    and float(_raw) == int(_raw) else None
                if _mapped is None:
                    return ExecutionResult(
                        order_id=order_id, status=ExecutionStatus.FAILED,
                        message=f"未知券商订单状态码: {_raw}",
                        error_code="UNKNOWN_ORDER_STATUS")
                _fq, _ = _alias_num(
                    order_query, ('traded_volume', 'filled_qty'))
                _rq, _ = _alias_num(
                    order_query, ('remain_qty', 'remaining_quantity'))
                _ap, _ = _alias_num(
                    order_query, ('traded_price', 'avg_price'))
                # 负剩余/负成交/非整数数量:账目矛盾,UNKNOWN 待对账
                # 不报已成(旧逻辑负剩余原样 SUCCESS 透传)
                if (_rq is not None and _rq < 0) or \
                        (_fq is not None and _fq < 0) or \
                        (_ap is not None and _ap < 0):
                    return _unknown(
                        "券商回报数量/价格为负,拒绝记账待对账",
                        "NEGATIVE_ORDER_FIELD")
                if any(_v is not None and float(_v) != int(_v)
                       for _v in (_fq, _rq)):
                    return _unknown(
                        "券商回报数量非整数,拒绝记账待对账",
                        "NONINTEGER_ORDER_QTY")
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.SUCCESS,
                    message="查询成功",
                    details={
                        'operation': 'query',  # iter214:裸SUCCESS降UNKNOWN,查单须显式声明
                        'order_status': _mapped,
                        'filled_quantity': int(_fq) if _fq is not None and float(_fq)==int(_fq) else _fq,
                        'remaining_quantity': int(_rq) if _rq is not None and float(_rq)==int(_rq) else _rq,  # 缺失None不默认0冒充无剩余
                        'avg_price': _ap,
                        'cancel_pending': int(_raw) in (51, 52)
                    }
                )
            else:
                # 委托列表查不到可能是未可见/跨日,不等于不存在
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.UNKNOWN,
                    message="券商委托列表未查到,状态未知待对账",
                    error_code="ORDER_UNKNOWN",
                    details={'degraded': True,
                             'reconciliation_required': True}
                )

        except Exception as e:
            self.logger.error(f"查询订单状态异常: {e}")
            return ExecutionResult(
                order_id=order_id,
                status=ExecutionStatus.FAILED,
                message=f"查询异常: {str(e)}",
                error_code="EXCEPTION"
            )

    def query_fund_info(self, account_id: str) -> Dict[str, Any]:
        _bound = getattr(self, 'bound_account_id', None)
        if not _bound:
            return {'error': 'unbound_account'}
        if _bound and account_id != _bound:
            return {'error': 'account_mismatch'}
        """查询账户资金信息"""
        try:
            if not self._logged_in:
                return {
                    'error': '未登录交易账户'
                }

            # 查询资金
            fund_info = self._trader.query_stock_asset(
                account=self._stock_account()
            )

            if fund_info:
                # 官方 XtAsset 为属性对象, 非 dict; 双形态兼容
                def _f(name, default=None):
                    v = fund_info.get(name) if isinstance(fund_info, dict) \
                        else getattr(fund_info, name, None)
                    return default if v is None else v
                if _f('total_asset') is None and _f('cash') is None:
                    return {'error': '资金字段缺失,不编造零资金'}
                _acct = _f('account_id')
                _cfg = str(getattr(self.config, 'account_id', '') or '')
                if _cfg and (_acct is None or str(_acct) != _cfg):
                    return {'error': '资金账户不一致拒绝同步'}
                import math as _m
                for _k in ('total_asset','cash','market_value','frozen_cash'):
                    _v = _f(_k)
                    if _v is not None and (isinstance(_v, bool)
                            or not isinstance(_v, (int, float))
                            or not _m.isfinite(float(_v)) or float(_v) < 0):
                        return {'error': f'资金字段非法:{_k}={_v!r}'}
                return {
                    'account_id': account_id,
                    'total_asset': _f('total_asset'),
                    'cash': _f('cash'),
                    'market_value': _f('market_value'),
                    'available_cash': _f('cash'),
                    'frozen_cash': _f('frozen_cash'),
                    'profit_loss': _f('profit_loss')
                }
            else:
                return {
                    'error': '查询资金信息失败'
                }

        except Exception as e:
            self.logger.error(f"查询资金信息异常: {e}")
            return {
                'error': f'查询异常: {str(e)}'
            }

    def query_positions(self, account_id: str) -> List[Dict[str, Any]]:
        _bound = getattr(self, 'bound_account_id', None)
        if not _bound:
            return None
        if _bound and account_id != _bound:
            return None
        """查询账户持仓信息"""
        try:
            if not self._logged_in:
                return None  # None=查询失败, []=真空仓, 同步层据此区分

            # 查询持仓
            positions = self._trader.query_stock_positions(
                account=self._stock_account()
            )

            if not isinstance(positions, (list, tuple)):
                return None  # SDK失败形态(False/0/'') != 真空仓,防同步清仓
            if positions:
                def _p(obj, name, default=None):
                    v = obj.get(name) if isinstance(obj, dict) \
                        else getattr(obj, name, None)
                    return default if v is None else v
                _rows = []
                for pos in positions:
                    # iter222: 行account_id与绑定账户互核,异户/空白
                    # 整批拒绝;标的别名全列互核不取首
                    _acct = _p(pos, 'account_id')
                    if _acct is not None and (
                            not isinstance(_acct, str)
                            or _acct.strip() != str(_bound).strip()):
                        return None
                    _aliases = [_p(pos, _k) for _k in
                                ('stock_code', 'symbol', 'code', 'ts_code')]
                    _aliases = [_a for _a in _aliases if _a is not None]
                    from core.symbol_identity import \
                        identity_conflict as _ic222
                    if not _aliases or _ic222(_aliases):
                        return None
                    _rows.append({
                        'symbol': str(_aliases[0]).strip(),
                        'quantity': _p(pos, 'volume'),
                        'available_quantity': _p(pos, 'can_use_volume'),
                        'avg_price': _p(pos, 'open_price'),
                        'current_price': _p(pos, 'last_price'),
                        'market_value': _p(pos, 'market_value'),
                        'profit_loss': _p(pos, 'profit_loss'),
                        'profit_loss_ratio': _p(pos, 'profit_loss_ratio')
                    })
                import math as _m
                from core.symbol_identity import (
                    a_share_market_code as _amc222,
                    canonical_key as _ck222)
                def _canon222(_sym):
                    _mkt, _code = _amc222(_sym)
                    if _mkt:
                        return f'{_code}.{_mkt}'
                    return _ck222(_sym)
                _seen=set()
                for _r in _rows:
                    _canon = _canon222(_r.get('symbol'))
                    _q, _ap = _r.get('quantity'), _r.get('avg_price')
                    def _bad(v, lo=None):
                        return v is not None and (isinstance(v, bool)
                            or not isinstance(v, (int, float))
                            or not _m.isfinite(float(v))
                            or (lo is not None and float(v) < lo))
                    _av=_r.get('available_quantity')
                    if not _canon or _canon in _seen \
                            or isinstance(_q, bool) or not isinstance(_q, (int, float)) \
                            or not _m.isfinite(float(_q)) or float(_q) < 0 \
                            or float(_q) != int(float(_q)) \
                            or _bad(_ap, 0) or _bad(_av, 0) \
                            or (_av is not None and (float(_av) != int(float(_av)) or float(_av) > float(_q))) \
                            or _bad(_r.get('current_price'), 0) \
                            or _bad(_r.get('market_value'), 0) \
                            or _bad(_r.get('profit_loss')) \
                            or _bad(_r.get('profit_loss_ratio')) \
                            or (float(_q) > 0 and _ap is not None and float(_ap) == 0):
                        return None  # 行字段非法/重复标的整批拒绝,不假清仓/半同步
                    _seen.add(_canon)
                return _rows
            else:
                return []

        except Exception as e:
            self.logger.error(f"查询持仓信息异常: {e}")
            return None

    # ---- xtquant 回调(迭代120): 累计量单源记账与轮询共用去重键 ----
    _XT_STATUS = {48: 'pending', 49: 'pending', 50: 'submitted',
                  51: 'submitted', 52: 'partially_filled',
                  55: 'partially_filled', 53: 'cancelled',
                  54: 'cancelled', 56: 'filled', 57: 'rejected'}

    def _local_id_for(self, obj):
        _remark = obj.get('order_remark') if isinstance(obj, dict) \
            else getattr(obj, 'order_remark', None)
        _oid = obj.get('order_id') if isinstance(obj, dict) \
            else getattr(obj, 'order_id', None)
        _by_remark = str(_remark) if _remark and str(_remark) in getattr(self, '_orders', {}) else None
        _by_ex = None
        if _oid is not None and str(_oid).strip() not in ('', '0', 'None', 'null'):
            for _lid, _rec in list(getattr(self, '_orders', {}).items()):
                _ex = (_rec or {}).get('exchange_order_id')
                if _ex is not None and str(_ex) == str(_oid):
                    _by_ex = _lid; break
        if _by_remark and _by_ex and _by_remark != _by_ex:
            self.last_error = '回调remark与交易所单号指向不同本地单拒绝认领待对账'
            return None
        return _by_remark or _by_ex

    def _on_stock_order(self, order):
        try:
            self._invalidate_orders_snapshot()
            _acct = order.get('account_id') if isinstance(order, dict) \
                else getattr(order, 'account_id', None)
            _cfg = str(getattr(self.config, 'account_id', '') or '')
            if _cfg and (_acct is None or str(_acct) != _cfg):
                self.last_error = f'回调账户不一致拒绝记账:{_acct}'
                logger.warning(self.last_error)
                return
            _local = self._local_id_for(order)
            if not _local:
                self.last_error = '委托回调无法认领本地单待对账'
                logger.warning(self.last_error)
                return
            _ex = order.get('order_id') if isinstance(order, dict) \
                else getattr(order, 'order_id', None)
            _raw = order.get('order_status') if isinstance(order, dict) \
                else getattr(order, 'order_status', None)
            _mapped = self._XT_STATUS.get(_raw) if isinstance(_raw, int) \
                and not isinstance(_raw, bool) else None
            if _mapped is None:
                self.last_error = f'委托回调未知状态码待对账:{_raw!r}'
                return
            if _ex is not None and str(_ex).strip() not in ('', '0', 'None', 'null'):
                _prev = (self._orders.get(_local) or {}).get('exchange_order_id')
                if _prev is not None and str(_prev) != str(_ex):
                    self.last_error = '委托回调交易所单号与本地记录冲突拒绝覆写待对账'
                    return
                self._orders.setdefault(_local, {})['exchange_order_id'] = _ex
            _cum = order.get('traded_volume') if isinstance(order, dict) \
                else getattr(order, 'traded_volume', None)
            _avg = order.get('traded_price') if isinstance(order, dict) \
                else getattr(order, 'traded_price', None)
            _ccb = getattr(self, 'cumulative_callback', None)
            _booked = True
            _cum_norm = None
            if isinstance(_cum, bool):
                _cum_norm = None
            elif isinstance(_cum, int):
                _cum_norm = _cum
            elif isinstance(_cum, float) and _cum.is_integer():
                _cum_norm = int(_cum)
            elif isinstance(_cum, str) and _cum.strip().lstrip('-').isdigit():
                _cum_norm = int(_cum.strip())
            elif _cum is not None:
                try:
                    _f = float(_cum)
                    _cum_norm = int(_f) if _f.is_integer() else None
                except (TypeError, ValueError):
                    _cum_norm = None
            if _cum is not None and (_cum_norm is None or _cum_norm < 0):
                _booked = False
                self.last_error = f'累计成交量类型非法待对账:{_local} {_cum!r}'
            elif callable(_ccb) and _cum_norm is not None:
                from core.bool_parsing import strict_bool as _sb181
                _booked = _sb181(_ccb(_local, _cum_norm, _avg,
                               str(_ex) if _ex is not None else None))
                if _booked:
                    _rec = self._orders.get(_local)
                    if isinstance(_rec, dict): _rec.pop('fill_pending_reconcile', None)
            _cum = _cum_norm
            _scb = getattr(self, 'status_callback', None)
            if callable(_scb):
                if not _booked and _mapped in ('filled', 'cancelled',
                                               'rejected'):
                    # 累计未对平不迁终态,轮询对账补记后再迁
                    self.last_error = f'累计成交未对平暂缓终态:{_local}'
                    return
                _scb(_local, _mapped,
                     str(_ex) if _ex is not None else None, _cum)
        except Exception as e:
            self.last_error = f'委托回调处理失败待对账:{e}'
            logger.error(self.last_error)

    def _on_stock_trade(self, trade):
        # 成交增量不直接记账(与累计单源双计风险):仅失效快照+登记,
        # 记账由on_stock_order累计量/轮询查单统一对平
        try:
            self._invalidate_orders_snapshot()
            _acct = trade.get('account_id') if isinstance(trade, dict) else getattr(trade, 'account_id', None)
            _cfg = str(getattr(self.config, 'account_id', '') or '')
            if _cfg and (_acct is None or str(_acct) != _cfg):
                self.last_error = f'成交回调账户不一致拒绝:{_acct}'; logger.warning(self.last_error); return
            _local = self._local_id_for(trade)
            if not _local:
                self.last_error = '成交回调无法认领本地单待对账'
                logger.warning(self.last_error)
            else:
                _tid = trade.get('trade_id') if isinstance(trade, dict) else getattr(trade, 'trade_id', None)
                _rec = self._orders.setdefault(_local, {})
                if isinstance(_rec, dict):
                    _rec['fill_pending_reconcile'] = True
                    _rec['pending_trade_id'] = str(_tid) if _tid is not None else None
                self.last_error = f'成交回调待累计对平:{_local}'
        except Exception as e:
            self.last_error = f'成交回调处理失败待对账:{e}'

    def _on_order_error(self, err):
        if getattr(self,'_trader',None) is None:
            self.last_error='stale_session_callback'; return
        try:
            self._invalidate_orders_snapshot()
            _local = self._local_id_for(err)
            self.last_error = f'委托错误回调:{err}'
            _scb = getattr(self, 'status_callback', None)
            if _local and callable(_scb):
                _ex = err.get('order_id') if isinstance(err, dict) \
                    else getattr(err, 'order_id', None)
                _scb(_local, 'rejected',
                     str(_ex) if _ex is not None else None, None)
        except Exception as e:
            self.last_error = f'委托错误回调处理失败:{e}'

    def _on_cancel_error(self, err):
        self._invalidate_orders_snapshot()
        self.last_error = f'撤单错误回调待对账:{err}'
        logger.warning(self.last_error)

    def _on_disconnected(self):
        # 断线清健康态,不冒充已连接/已登录
        self._connected = False
        self._logged_in = False
        self.is_simulated = True; self.is_real_broker = False
        self._is_mock_interface = True; self._simulation_mode = True
        self.last_error = 'miniQMT连接断开'
        logger.error(self.last_error)

    def _convert_order_type(self, order_category: OrderCategory) -> int:
        """订单类别 → xtquant price_type (11=限价 FIX_PRICE, 5=最新价)。"""
        type_mapping = {
            OrderCategory.LIMIT: 11,
            OrderCategory.MARKET: 5,
        }
        if order_category not in type_mapping:
            raise ValueError(f"miniQMT 不支持的订单类别: {order_category!r}")
        return type_mapping[order_category]

    def _convert_order_side(self, order_side: OrderType) -> int:
        """买卖方向 → xtquant order_type (23=买入, 24=卖出)。"""
        side_mapping = {
            OrderType.BUY: 23,
            OrderType.SELL: 24,
        }
        if order_side not in side_mapping:
            raise ValueError(f"miniQMT 不支持的订单方向: {order_side!r}")
        return side_mapping[order_side]

    def _get_error_message(self, error_code: int) -> str:
        """获取错误消息"""
        error_messages = {
            -1: "未知错误",
            -2: "网络连接失败",
            -3: "未登录",
            -4: "账户不存在",
            -5: "密码错误",
            -6: "权限不足",
            -7: "资金不足",
            -8: "持仓不足",
            -9: "订单不存在",
            -10: "订单已成交",
            -11: "订单已撤销",
            -12: "订单状态错误",
            -13: "股票代码错误",
            -14: "价格错误",
            -15: "数量错误",
            -16: "交易时间错误",
            -17: "交易规则限制",
            -18: "系统繁忙"
        }
        return error_messages.get(error_code, f"未知错误代码: {error_code}")

    def get_stats(self) -> Dict[str, Any]:
        """获取统计信息"""
        return {
            'connected': self._connected,
            'logged_in': self._logged_in,
            'stats': self._stats.copy(),
            'cached_orders': len(self._orders)
        }

    def is_connected(self) -> bool:
        """检查连接状态"""
        return self._connected

    def is_logged_in(self) -> bool:
        """检查登录状态"""
        return self._logged_in
