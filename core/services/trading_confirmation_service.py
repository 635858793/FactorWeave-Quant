"""
交易确认与风控服务

验证交易订单，检查交易风险，确认交易执行。
"""

from typing import Dict, List, Optional, Tuple, Any
from datetime import datetime
from decimal import Decimal
from loguru import logger
import threading

from .base_service import BaseService
from ..events import EventBus
from ..containers import ServiceContainer
from ..trading.account_manager import AccountManager
from ..trading.account_models import Account, Position, PositionQuery
from .trading_service import TradingOrder, OrderSide, OrderType, OrderStatus


class TradingConfirmationService(BaseService):
    """交易确认与风控服务"""

    def __init__(self, service_container: ServiceContainer, event_bus: Optional[EventBus] = None):
        """
        初始化交易确认与风控服务

        Args:
            service_container: 服务容器
            event_bus: 事件总线
        """
        super().__init__(event_bus)
        self.service_container = service_container
        
        self._lock = threading.RLock()
        
        self._account_manager: Optional[AccountManager] = None
        
        from core.quant_rules import risk_limits as _rl
        _lim = _rl('live')
        self._config = {
            'max_order_amount': Decimal(str(_lim['max_single_order_value'])),
            'max_single_position_ratio': Decimal(str(_lim['max_single_position_ratio'])),
            'min_cash_ratio': Decimal(str(_lim['min_cash_ratio'])),
            'enable_risk_check': True,
            'enable_position_limit': True,
        }
        
        self.add_dependency('AccountManager')
        self.add_dependency('TradingService')

    def _do_initialize(self) -> None:
        """初始化服务"""
        try:
            self._account_manager = self.service_container.resolve(AccountManager)
            logger.info("交易确认与风控服务初始化完成")
        except Exception as e:
            logger.error(f"交易确认与风控服务初始化失败: {e}")
            raise

    def _publish_safe(self, event_name, **kwargs):
        """确认结论已定后的通知发布:异常只记标记,不翻转确认成败。"""
        try:
            receipt = self.event_bus.publish(event_name, **kwargs)
            if isinstance(receipt, dict) and receipt.get('errors'):
                self._metrics['last_publish_error'] = f"{event_name}: {receipt['errors']} handler(s) failed"
            return receipt
        except Exception as e:
            self._metrics['last_publish_error'] = f"{event_name}: {e}"
            logger.error(f"事件发布失败(确认结论不翻转): {event_name}: {e}")
            return None

    def _lookup_position(self, account_id, symbol):
        """按账户+代码查持仓聚合(AccountManager.get_position只收position_id,
        此前传(account_id,symbol)恒TypeError,卖出风控/持仓限制恒抛错)。
        返回(可用量,总市值,持仓数);查询故障抛错 fail-closed。"""
        positions = self._account_manager.query_positions(
            PositionQuery(account_id=account_id, stock_code=symbol, limit=10000))
        if getattr(self._account_manager, 'last_query_error', None):
            raise RuntimeError(f"持仓查询失败: {self._account_manager.last_query_error}")
        avail = 0; value = Decimal('0')
        for pos in positions:
            _a = getattr(pos, 'available_quantity', None)
            if isinstance(_a, bool) or not isinstance(_a, int) or _a < 0:
                raise RuntimeError(f"持仓可用量非法: {_a!r}")
            _v = Decimal(str(getattr(pos, 'market_value', None)))
            if not _v.is_finite() or _v < 0:
                raise RuntimeError(f"持仓市值非有限: {_v}")
            avail += _a; value += _v
        return avail, value, len(positions)

    def confirm_order(self, order: TradingOrder) -> Tuple[bool, str]:
        """
        确认订单

        Args:
            order: 交易订单

        Returns:
            (是否成功, 消息)
        """
        try:
            self._ensure_initialized()
            self.increment_operation_count()

            with self._lock:
                is_valid, message = self.validate_order(order)
                if not is_valid:
                    logger.warning(f"订单验证失败: {order.order_id}, 原因: {message}")
                    self._publish_safe('order.validation_failed', order_id=order.order_id, reason=message)
                    return False, f"订单验证失败: {message}"

                if self._config['enable_risk_check']:
                    risk_check = self.check_risk(order)
                    if not risk_check['passed']:
                        logger.warning(f"风险检查未通过: {order.order_id}, 原因: {risk_check['reason']}")
                        self._publish_safe('order.risk_check_failed', order_id=order.order_id, reason=risk_check['reason'])
                        return False, f"风险检查未通过: {risk_check['reason']}"

                if self._config['enable_position_limit']:
                    position_check = self.check_position_limit(order)
                    if not position_check['passed']:
                        logger.warning(f"持仓限制检查未通过: {order.order_id}, 原因: {position_check['reason']}")
                        self._publish_safe('order.position_limit_failed', order_id=order.order_id, reason=position_check['reason'])
                        return False, f"持仓限制检查未通过: {position_check['reason']}"

                logger.info(f"订单确认成功: {order.order_id}")
                self._publish_safe('order.confirmed', order_id=order.order_id)
                return True, "订单确认成功"

        except Exception as e:
            logger.error(f"确认订单失败: {e}")
            self._metrics['error_count'] += 1
            self._metrics['last_error'] = str(e)
            return False, f"确认订单失败: {e}"

    def validate_order(self, order: TradingOrder) -> Tuple[bool, str]:
        """
        验证订单

        Args:
            order: 交易订单

        Returns:
            (是否有效, 消息)
        """
        try:
            if not order.order_id:
                return False, "订单ID不能为空"

            if not order.symbol:
                return False, "股票代码不能为空"

            _status = getattr(order, 'status', None)
            _status_val = str(getattr(_status, 'value', _status) or '').strip().lower()
            if _status_val != OrderStatus.PENDING.value:
                return False, f"订单状态{_status_val or 'unknown'}不可确认(仅pending可确认,终态拒绝)"
            _acct = getattr(order, 'account_id', None)
            if not isinstance(_acct, str) or not _acct.strip() or _acct.strip().lower() == 'default':
                return False, "订单缺真实account_id,拒绝空值/default占位串号"

            if isinstance(order.quantity, bool) or not isinstance(order.quantity, int) or order.quantity <= 0:
                return False, "数量必须为正整数"

            if order.order_type == OrderType.LIMIT and order.price is None:
                return False, "限价单必须指定价格"

            if order.price is not None:
                _price = order.price if isinstance(order.price, Decimal) else Decimal(str(order.price))
                if not _price.is_finite() or _price <= 0:
                    return False, "价格必须为有限正数"

            if order.side not in [OrderSide.BUY, OrderSide.SELL]:
                return False, "无效的订单方向"

            return True, "订单验证通过"

        except Exception as e:
            logger.error(f"验证订单失败: {e}")
            return False, f"验证订单失败: {e}"

    def check_risk(self, order: TradingOrder) -> Dict:
        """
        检查风险

        Args:
            order: 交易订单

        Returns:
            风险检查结果
        """
        try:
            if not self._account_manager:
                return {'passed': False, 'reason': '账户管理器未初始化'}

            _acct_id = getattr(order, 'account_id', None)
            if not isinstance(_acct_id, str) or not _acct_id.strip() or _acct_id.strip().lower() == 'default':
                return {'passed': False, 'reason': '订单缺真实account_id,拒绝空值/default占位串号'}
            account = self._account_manager.get_account(_acct_id)
            if not account:
                return {'passed': False, 'reason': '账户不存在'}
            _st = str(getattr(getattr(account, 'status', ''), 'value', getattr(account, 'status', ''))).lower()
            if _st in ('closed', 'frozen', 'inactive', 'disabled', 'suspended'):
                return {'passed': False, 'reason': f'账户状态{_st}拒绝确认'}

            if order.side == OrderSide.BUY:
                if order.price is None:
                    return {'passed': False, 'reason': '市价买单无参考价,金额未知拒绝确认(不按0放行)'}
                _p = order.price if isinstance(order.price, Decimal) else Decimal(str(order.price))
                if not _p.is_finite() or _p <= 0:
                    return {'passed': False, 'reason': '订单价格非有限,拒绝确认'}
                required_amount = Decimal(str(order.quantity)) * _p
                _avail_bal = Decimal(str(account.available_balance))
                if not _avail_bal.is_finite():
                    return {'passed': False, 'reason': '账户可用资金非有限,拒绝放行'}
                if required_amount > _avail_bal:
                    return {
                        'passed': False,
                        'reason': f'资金不足: 需要 {required_amount}, 可用 {_avail_bal}'
                    }

            if order.side == OrderSide.SELL:
                _avail, _value, _count = self._lookup_position(
                    _acct_id, order.symbol)
                if _count == 0 or _avail < order.quantity:
                    return {
                        'passed': False,
                        'reason': f'持仓不足: 需要 {order.quantity}, 可用 {_avail}'
                    }

            return {'passed': True, 'reason': ''}

        except Exception as e:
            logger.error(f"检查风险失败: {e}")
            return {'passed': False, 'reason': f'检查风险失败: {e}'}

    def check_position_limit(self, order: TradingOrder) -> Dict:
        """
        检查持仓限制

        Args:
            order: 交易订单

        Returns:
            持仓限制检查结果
        """
        try:
            if not self._account_manager:
                return {'passed': False, 'reason': '账户管理器未初始化'}

            _acct_id = getattr(order, 'account_id', None)
            if not isinstance(_acct_id, str) or not _acct_id.strip() or _acct_id.strip().lower() == 'default':
                return {'passed': False, 'reason': '订单缺真实account_id,拒绝空值/default占位串号'}
            account = self._account_manager.get_account(_acct_id)
            if not account:
                return {'passed': False, 'reason': '账户不存在'}
            _st = str(getattr(getattr(account, 'status', ''), 'value', getattr(account, 'status', ''))).lower()
            if _st in ('closed', 'frozen', 'inactive', 'disabled', 'suspended'):
                return {'passed': False, 'reason': f'账户状态{_st}拒绝确认'}

            if order.price is None:
                return {'passed': False, 'reason': '市价单无参考价,金额未知拒绝确认(不按0放行)'}
            _p = order.price if isinstance(order.price, Decimal) else Decimal(str(order.price))
            if not _p.is_finite() or _p <= 0:
                return {'passed': False, 'reason': '订单价格非有限,拒绝确认'}
            order_amount = Decimal(str(order.quantity)) * _p

            _max_amt = self._config['max_order_amount']
            _max_amt = _max_amt if isinstance(_max_amt, Decimal) else Decimal(str(_max_amt))
            if not _max_amt.is_finite() or _max_amt <= 0:
                return {'passed': False, 'reason': '单笔限额配置非有限,拒绝放行'}
            if order_amount > _max_amt:
                return {
                    'passed': False,
                    'reason': f'单笔订单金额超过限制: {order_amount} > {self._config["max_order_amount"]}'
                }

            if order.side == OrderSide.BUY:
                _avail, current_value, _count = self._lookup_position(
                    _acct_id, order.symbol)
                new_value = current_value + order_amount
                total_value = Decimal(str(account.total_assets))
                if not total_value.is_finite() or total_value <= 0:
                    return {'passed': False, 'reason': '账户总资产非有限或非正,拒绝放行'}
                
                if total_value > 0:
                    position_ratio = new_value / total_value
                    if position_ratio > self._config['max_single_position_ratio']:
                        return {
                            'passed': False,
                            'reason': f'单只股票持仓比例超过限制: {position_ratio:.2%} > {self._config["max_single_position_ratio"]:.2%}'
                        }

            if order.side == OrderSide.BUY:
                new_cash = Decimal(str(account.available_balance)) - order_amount
                if total_value > 0:
                    cash_ratio = new_cash / total_value
                    if cash_ratio < self._config['min_cash_ratio']:
                        return {
                            'passed': False,
                            'reason': f'现金比例低于最小限制: {cash_ratio:.2%} < {self._config["min_cash_ratio"]:.2%}'
                        }

            return {'passed': True, 'reason': ''}

        except Exception as e:
            logger.error(f"检查持仓限制失败: {e}")
            return {'passed': False, 'reason': f'检查持仓限制失败: {e}'}

    def batch_confirm_orders(self, orders: List[TradingOrder]) -> Dict[str, Tuple[bool, str]]:
        """
        批量确认订单

        Args:
            orders: 交易订单列表

        Returns:
            订单ID到确认结果的映射
        """
        try:
            self._ensure_initialized()
            self.increment_operation_count()

            results = {}
            for order in orders:
                if order.order_id in results:
                    results[order.order_id] = (False, '批量内重复order_id拒绝覆盖')
                    continue
                try:
                    results[order.order_id] = self.confirm_order(order)
                except Exception as e:
                    results[order.order_id] = (False, f"确认订单失败: {e}")

            self._publish_safe(
                'orders.batch_confirmed',
                total=len(orders),
                success=sum(1 for result in results.values() if result[0]),
                failed=sum(1 for result in results.values() if not result[0]),
                timestamp=datetime.now().isoformat()
            )

            return results

        except Exception as e:
            logger.error(f"批量确认订单失败: {e}")
            self._metrics['error_count'] += 1
            self._metrics['last_error'] = str(e)
            # 空dict冒充真空: 逐单未知失败,已得结果保留
            _done = results if 'results' in locals() else {}
            return {o.order_id: _done.get(o.order_id, (False, f"批量确认异常结果未知: {e}"))
                    for o in orders}

    def update_config(self, config: Dict) -> bool:
        """更新配置: 白名单+Decimal有限/范围校验,非法整批拒绝(NaN不得关停风控)"""
        if not isinstance(config, dict):
            logger.error("确认服务配置须为dict,拒绝更新"); return False
        _ranges = {'max_order_amount': (Decimal('0'), None),
                   'max_single_position_ratio': (Decimal('0'), Decimal('1')),
                   'min_cash_ratio': (Decimal('0'), Decimal('1'))}
        _new = {}
        for k, v in config.items():
            if k in _ranges:
                try:
                    _d = v if isinstance(v, Decimal) else Decimal(str(v))
                except Exception:
                    logger.error(f"确认配置{k}不可解析,拒绝整批更新"); return False
                lo, hi = _ranges[k]
                if isinstance(v, bool) or not _d.is_finite() or _d < lo or (hi is not None and _d > hi) or (k == 'max_order_amount' and _d == 0):
                    logger.error(f"确认配置{k}非有限/超范围,拒绝整批更新: {v!r}"); return False
                _new[k] = _d
            elif k in ('enable_risk_check', 'enable_position_limit'):
                if not isinstance(v, bool):
                    logger.error(f"确认配置{k}须为bool,拒绝更新"); return False
                _new[k] = v
            else:
                logger.error(f"确认服务未知配置键{k},拒绝整批更新"); return False
        self._config = {**self._config, **_new}
        logger.info(f"交易确认与风控服务配置已更新: {list(_new)}")
        return True

    def _do_health_check(self) -> Optional[Dict[str, Any]]:
        """自定义健康检查"""
        return {
            'account_manager_initialized': self._account_manager is not None,
            'config': dict(self._config)
        }
