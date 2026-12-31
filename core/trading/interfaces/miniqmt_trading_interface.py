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
from dataclasses import dataclass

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
    password: str = ""


class MiniQMTTradingInterface(TradingInterface):
    """miniQMT交易接口"""

    is_simulated = False
    is_real_broker = True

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

        self.config = config or MiniQMTConfig()

        # xttrader连接
        self._trader = None
        self._account = None  # StockAccount 对象, 官方各接口 account 参数
        self._connected = False
        self._logged_in = False

        # 订单缓存
        self._orders: Dict[str, Dict] = {}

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
            self._trader.start()
            connect_result = self._trader.connect()
            if connect_result != 0:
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
                if callable(stop) and stop() is False:
                    self.logger.error("miniQMT trader stop返回失败,保留引用待重试")
                    return False
        except Exception as e:
            self.logger.error(f"miniQMT trader stop异常,保留引用待重试: {e}")
            return False
        self._trader = None
        self._connected = False
        self._logged_in = False
        self._account = None
        self._account_key = None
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
            if result != 0:
                self._logged_in = False
                self.logger.error(f"miniQMT订阅账户失败，错误代码: {result}")
                return False
            self._logged_in = True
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
                    if result not in (0, None, True):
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
        try:
            _bound = getattr(self, 'bound_account_id', None)
            if _bound and getattr(order, 'account_id', None) and order.account_id != _bound:
                return ExecutionResult(order_id=order.order_id, status=ExecutionStatus.FAILED,
                                       message="订单账户与接口绑定账户不一致拒绝串号", error_code="ACCOUNT_MISMATCH")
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

            # 提交订单
            order_result = self._trader.order_stock(
                account=self._stock_account(),
                stock_code=order.stock_code,
                order_type=xt_order_type,
                order_volume=order.order_quantity,
                price_type=xt_price_type,
                price=order.order_price if order.order_price else 0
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
            self.logger.error(f"提交订单异常结果未知待对账: {e}")
            return ExecutionResult(
                order_id=order.order_id,
                status=ExecutionStatus.UNKNOWN,
                message=f"提交订单异常,可能已受理待对账: {str(e)}",
                error_code="SUBMIT_UNKNOWN",
                details={"operation": "submit", "reconciliation_required": True}
            )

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
                return ExecutionResult(
                    order_id=order_id, status=ExecutionStatus.FAILED,
                    message="无券商委托号,无法撤单",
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
            _dispatched = True
            cancel_result = self._trader.cancel_order_stock(
                account=self._stock_account(),
                order_id=_ex_int
            )

            # 检查结果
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
                return ExecutionResult(
                    order_id=order_id, status=ExecutionStatus.FAILED,
                    message="无券商委托号,无法查单",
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
            _orders = self._trader.query_stock_orders(
                account=self._stock_account())
            order_query = None
            for _o in (_orders or []):
                _oid = _o.get('order_id') if isinstance(_o, dict) \
                    else getattr(_o, 'order_id', None)
                try:
                    if int(_oid) == _ex_int:
                        order_query = _o
                        break
                except (TypeError, ValueError):
                    continue

            if order_query:
                def _g(obj, *names, default=None):
                    for n in names:
                        v = obj.get(n) if isinstance(obj, dict) else getattr(obj, n, None)
                        if v is not None:
                            return v
                    return default
                _raw = _g(order_query, 'order_status', 'status')
                _map = {48:'pending',49:'pending',50:'submitted',51:'submitted',
                        52:'partially_filled',55:'partially_filled',
                        53:'cancelled',54:'cancelled',56:'filled',57:'rejected'}
                try:
                    if isinstance(_raw, bool) or (isinstance(_raw, float) and _raw != int(_raw)):
                        raise ValueError('状态码非整数拒绝截断')
                    _mapped = _map.get(int(_raw)) if _raw is not None else None
                except (TypeError, ValueError, OverflowError):
                    _mapped = None  # 非数字状态不原样透传冒充成功
                if _mapped is None:
                    return ExecutionResult(
                        order_id=order_id, status=ExecutionStatus.FAILED,
                        message=f"未知券商订单状态码: {_raw}",
                        error_code="UNKNOWN_ORDER_STATUS")
                import math as _m
                _fq = _g(order_query,'traded_volume','filled_qty')
                _rq = _g(order_query,'remain_qty')
                _ap = _g(order_query,'traded_price','avg_price')
                def _num(v):
                    return v if isinstance(v,(int,float)) and not isinstance(v,bool) and _m.isfinite(float(v)) else None
                _fq, _rq, _ap = _num(_fq), _num(_rq), _num(_ap)
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.SUCCESS,
                    message="查询成功",
                    details={
                        'order_status': _mapped,
                        'filled_quantity': int(_fq) if _fq is not None and float(_fq)==int(_fq) else _fq,
                        'remaining_quantity': int(_rq) if _rq is not None and float(_rq)==int(_rq) else _rq,  # 缺失None不默认0冒充无剩余
                        'avg_price': _ap,
                        'cancel_pending': str(_raw) in ('51','52')
                    }
                )
            else:
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message="订单不存在或查询失败",
                    error_code="QUERY_FAILED"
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

            if positions is None:
                return None  # SDK失败形态 != 真空仓,防同步清仓
            if positions:
                def _p(obj, name, default=None):
                    v = obj.get(name) if isinstance(obj, dict) \
                        else getattr(obj, name, None)
                    return default if v is None else v
                return [
                    {
                        'symbol': _p(pos, 'stock_code'),
                        'quantity': _p(pos, 'volume'),
                        'available_quantity': _p(pos, 'can_use_volume'),
                        'avg_price': _p(pos, 'open_price'),
                        'current_price': _p(pos, 'last_price'),
                        'market_value': _p(pos, 'market_value'),
                        'profit_loss': _p(pos, 'profit_loss'),
                        'profit_loss_ratio': _p(pos, 'profit_loss_ratio')
                    }
                    for pos in positions
                ]
            else:
                return []

        except Exception as e:
            self.logger.error(f"查询持仓信息异常: {e}")
            return None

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
