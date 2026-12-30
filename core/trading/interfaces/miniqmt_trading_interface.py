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
        """连接miniQMT交易服务器"""
        try:
            self.logger.info(f"正在连接miniQMT交易服务器: {self.config.ip}:{self.config.port}")
            # 延迟加载 xttrader（首次连接时导入 C 扩展）
            _ensure_xttrader_loaded()
            if not XTTRADER_AVAILABLE:
                self.logger.warning("xttrader (miniQMT) 未安装，无法连接")
                return False
            # 创建交易连接
            self._trader = xttrader.XtTrader(
                session_id=self.config.session_id
            )

            # 连接服务器
            connect_result = self._trader.connect(
                path=self.config.ip,
                port=self.config.port
            )

            if connect_result != 0:
                self.logger.error(f"miniQMT连接失败，错误代码: {connect_result}")
                return False

            self._connected = True
            self.logger.info("miniQMT交易服务器连接成功")
            return True

        except Exception as e:
            self.logger.error(f"连接miniQMT交易服务器失败: {e}")
            return False

    def login(self) -> bool:
        """登录交易账户"""
        try:
            if not self._connected:
                self.logger.error("未连接到交易服务器")
                return False

            self.logger.info(f"正在登录账户: {self.config.account_id}")

            # 登录
            login_result = self._trader.login(
                account_type=self.config.account_type,
                account_id=self.config.account_id,
                password=self.config.password
            )

            if login_result != 0:
                self.logger.error(f"登录失败，错误代码: {login_result}")
                return False

            self._logged_in = True
            self.logger.info("账户登录成功")
            return True

        except Exception as e:
            self.logger.error(f"登录账户失败: {e}")
            return False

    def disconnect(self):
        """断开交易连接"""
        try:
            if self._trader and self._logged_in:
                self._trader.logout()
                self._logged_in = False

            if self._trader and self._connected:
                self._trader.disconnect()
                self._connected = False

            self.logger.info("miniQMT交易连接已断开")

        except Exception as e:
            self.logger.error(f"断开连接失败: {e}")

    def submit_order(self, order: Order) -> ExecutionResult:
        """提交订单"""
        try:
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
                account=self.config.account_id,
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
            self.logger.error(f"提交订单异常: {e}")
            return ExecutionResult(
                order_id=order.order_id,
                status=ExecutionStatus.FAILED,
                message=f"提交订单异常: {str(e)}",
                error_code="EXCEPTION"
            )

    def cancel_order(self, order_id: str, exchange_order_id=None) -> ExecutionResult:
        """取消订单"""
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
                _ex_int = int(_ex)
            except (TypeError, ValueError):
                return ExecutionResult(
                    order_id=order_id, status=ExecutionStatus.FAILED,
                    message="券商委托号非整数,无法撤单",
                    error_code="NO_EXCHANGE_ORDER_ID")
            cancel_result = self._trader.cancel_order_stock(
                account=self.config.account_id,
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

            # 从缓存移除
            self._orders.pop(order_id, None)

            self._stats['total_cancels'] += 1
            self._stats['successful_cancels'] += 1

            self.logger.info(f"订单取消成功: {order_id}")
            return ExecutionResult(
                order_id=order_id,
                status=ExecutionStatus.SUCCESS,
                message="订单取消成功"
            )

        except Exception as e:
            self.logger.error(f"取消订单异常: {e}")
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
                _ex_int = int(_ex)
            except (TypeError, ValueError):
                return ExecutionResult(
                    order_id=order_id, status=ExecutionStatus.FAILED,
                    message="券商委托号非整数,无法查单",
                    error_code="NO_EXCHANGE_ORDER_ID")
            order_query = self._trader.query_stock_order(
                account=self.config.account_id,
                order_id=_ex_int
            )

            if order_query:
                def _g(obj, *names, default=None):
                    for n in names:
                        v = obj.get(n) if isinstance(obj, dict) else getattr(obj, n, None)
                        if v is not None:
                            return v
                    return default
                _raw = _g(order_query, 'order_status', 'status')
                _map = {48:'submitted',49:'submitted',50:'submitted',51:'submitted',
                        52:'partially_filled',55:'partially_filled',
                        53:'cancelled',54:'cancelled',56:'filled',57:'rejected'}
                try:
                    _mapped = _map.get(int(_raw)) if _raw is not None else None
                except (TypeError, ValueError):
                    _mapped = str(_raw) if _raw else None
                if _mapped is None:
                    return ExecutionResult(
                        order_id=order_id, status=ExecutionStatus.FAILED,
                        message=f"未知券商订单状态码: {_raw}",
                        error_code="UNKNOWN_ORDER_STATUS")
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.SUCCESS,
                    message="查询成功",
                    details={
                        'order_status': _mapped,
                        'filled_quantity': _g(order_query,'traded_volume','filled_qty'),
                        'remaining_quantity': _g(order_query,'remain_qty',default=0),
                        'avg_price': _g(order_query,'traded_price','avg_price')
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
        """查询账户资金信息"""
        try:
            if not self._logged_in:
                return {
                    'error': '未登录交易账户'
                }

            # 查询资金
            fund_info = self._trader.query_stock_asset(
                account=account_id
            )

            if fund_info:
                return {
                    'account_id': account_id,
                    'total_asset': fund_info.get('total_asset', 0),
                    'cash': fund_info.get('cash', 0),
                    'market_value': fund_info.get('market_value', 0),
                    'available_cash': fund_info.get('available_cash', 0),
                    'frozen_cash': fund_info.get('frozen_cash', 0),
                    'profit_loss': fund_info.get('profit_loss', 0)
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
        """查询账户持仓信息"""
        try:
            if not self._logged_in:
                return []

            # 查询持仓
            positions = self._trader.query_stock_positions(
                account=account_id
            )

            if positions:
                return [
                    {
                        'symbol': pos.get('stock_code'),
                        'quantity': pos.get('volume', 0),
                        'available_quantity': pos.get('can_use_volume', 0),
                        'avg_price': pos.get('open_price', 0),
                        'current_price': pos.get('last_price', 0),
                        'market_value': pos.get('market_value', 0),
                        'profit_loss': pos.get('profit_loss', 0),
                        'profit_loss_ratio': pos.get('profit_loss_ratio', 0)
                    }
                    for pos in positions
                ]
            else:
                return []

        except Exception as e:
            self.logger.error(f"查询持仓信息异常: {e}")
            return []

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
