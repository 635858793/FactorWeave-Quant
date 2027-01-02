"""
订单验证器

负责订单有效性验证
"""

import math
from loguru import logger
from datetime import datetime, time
from typing import Dict, Any, Optional
from dataclasses import dataclass

from core.trading.order_models import Order, OrderRequest, OrderType, OrderCategory, OrderStatus
from core.containers import ServiceContainer
from core.events import EventBus
from core.plugin_types import AssetType

_LONG_SIDE_ALIASES = frozenset({'long', 'buy', 'open_long', '多', '多头'})
_SHORT_SIDE_ALIASES = frozenset({'short', 'sell', 'open_short', '空', '空头'})


def _position_side(pos):
    """持仓方向归一化:只认 long/short 及明确别名(iter209)。

    未知/缺失/None/非字符串返 None=未评估,调用方不得当多头
    豁免/计数/生成平仓单。
    """
    _raw = getattr(pos, 'side', None)
    _raw = getattr(_raw, 'value', _raw)
    if not isinstance(_raw, str):
        return None
    _s = _raw.strip().lower()
    if _s in _LONG_SIDE_ALIASES:
        return 'long'
    if _s in _SHORT_SIDE_ALIASES:
        return 'short'
    return None


def _account_total_assets(account):
    """总资产勾稽(iter222):返 float 或 None(不可核验)。

    total_assets 缺失/None/0 时以 balance+market_value 派生(旧契约);
    在场则须非bool有限正数,且与 balance/market_value/available
    勾稽(镜像 Account.__post_init__ 口径)——变异/脏快照虚增
    total_assets 稀释仓位比率、掩盖日亏损,不得照单全收。
    balance 等字段缺失(None/无属性)不误杀,仅在场时互核。
    """
    def _num(v):
        if isinstance(v, bool) or not isinstance(v, (int, float)) \
                or not math.isfinite(float(v)):
            return None
        return float(v)

    _raw = getattr(account, 'total_assets', None)
    _bal_raw = getattr(account, 'balance', None)
    _mv_raw = getattr(account, 'market_value', None)
    _bal = _num(_bal_raw) if _bal_raw is not None else None
    _mv = _num(_mv_raw) if _mv_raw is not None else None
    if (_bal_raw is not None and (_bal is None or _bal < 0)) or \
            (_mv_raw is not None and (_mv is None or _mv < 0)):
        return None
    if _raw is None or (_num(_raw) == 0.0):
        if _bal is None and _mv is None:
            return None
        _derived = (_bal or 0.0) + (_mv or 0.0)
        return _derived if _derived > 0 else None
    _total = _num(_raw)
    if _total is None or _total <= 0:
        return None
    _tol = max(1.0, abs(_bal or 0.0) * 0.01, abs(_total) * 0.01)
    if _bal is not None and _mv is not None:
        if _total > _bal + _mv + _tol:
            return None
        if _total + _tol < _bal and _mv <= _tol:
            return None
    _avail_raw = getattr(account, 'available_balance', None)
    if _avail_raw is not None:
        _avail = _num(_avail_raw)
        if _avail is None or _avail < 0 or _avail > _total + 1e-6:
            return None
    return _total


def _day_start_equity(meta):
    """日初权益别名互核(iter222):返 (值|None, 冲突bool)。

    day_start_equity/prev_total_assets 任一在场须非bool有限正数;
    双在场须等值,冲突不得取首掩盖亏损。双缺失=(None,False)
    走已实现口径;在场但非法=(None,True)不可核验。
    """
    _vals = []
    for _k in ('day_start_equity', 'prev_total_assets'):
        if _k not in meta or meta.get(_k) is None:
            continue
        _v = meta.get(_k)
        if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                or not math.isfinite(float(_v)) or float(_v) <= 0:
            return None, True
        _vals.append(float(_v))
    if not _vals:
        return None, False
    if len(_vals) == 2 and abs(_vals[0] - _vals[1]) > max(
            1e-6, abs(_vals[0]) * 1e-9):
        return None, True
    return _vals[0], False



@dataclass
class ValidationResult:
    """验证结果"""
    passed: bool
    message: str = ""
    error_code: Optional[str] = None
    details: Dict[str, Any] = None

    def __post_init__(self):
        # iter214:'false' 字符串真值不得放行——合法 bool 集归一
        # (True/1/'true' 与对称 False 集),歧义值拒绝构造。
        from core.bool_parsing import strict_bool as _sb_vr, \
            is_valid_bool_value as _ivb_vr
        if not _ivb_vr(self.passed):
            raise ValueError(f"ValidationResult.passed须合法bool: {self.passed!r}")
        self.passed = _sb_vr(self.passed)
        if self.message is None:
            self.message = ""
        if not isinstance(self.message, str):
            raise ValueError("ValidationResult.message须为字符串")
        if self.error_code is not None:
            if not isinstance(self.error_code, str):
                raise ValueError("ValidationResult.error_code须为字符串或None")
            self.error_code = self.error_code.strip() or None
        if self.details is None:
            self.details = {}
        if not isinstance(self.details, dict):
            raise ValueError("ValidationResult.details须为dict")
        self.details = __import__('copy').deepcopy(self.details)
        # passed=True 与 error_code 并存是冲突假成功,fail-closed 降级
        if self.passed and self.error_code:
            self.passed = False
            self.details.setdefault('passed_conflict', self.error_code)


class OrderValidator:
    """订单验证器"""

    def __init__(self, service_container: ServiceContainer, event_bus: EventBus):
        self.service_container = service_container
        self.event_bus = event_bus

        self._config = self._load_config()
        logger.info("订单验证器初始化完成")

    def _load_config(self) -> Dict[str, Any]:
        """加载配置"""
        return {
            'min_order_quantity': 100,
            'max_order_quantity': 1000000,
            'min_order_price': 0.01,
            'max_order_price': 1000000.0,
            'trading_hours': {
                'start': time(9, 30),
                'end': time(15, 0)
            },
            # 限额单源 core.quant_rules.RISK_LIMITS['live'] (批次7)
            'max_position_ratio': None,
            'max_daily_loss_ratio': None,
            'max_order_value_ratio': None,
            'live_mode': False,
            'validate_order_value': True,  # L8 仓位限额默认开启
            'validate_daily_loss': True
        }

    def validate_order_request(self, request: OrderRequest) -> ValidationResult:
        """验证订单请求"""
        try:
            # 1. 基础参数验证
            result = self._validate_basic_params(request)
            if not result.passed:
                return result

            # 2. 交易时间验证（可选，可配置）
            if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self._config.get('validate_trading_time', False), default=False):
                result = self._validate_trading_time()
                if not result.passed:
                    return result

            # 3. 订单价值限制验证（可选，可配置）
            if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self._config.get('validate_order_value', True), default=True):
                result = self._validate_order_value_limit(request)
                if not result.passed:
                    return result

            # 4. 单日最大亏损熔断 (R269-D1, 默认开启)
            if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self._config.get('validate_daily_loss', True), default=True):
                result = self._validate_daily_loss_limit(request)
                if not result.passed:
                    return result

            logger.info(f"订单请求验证通过: {request.stock_code} {request.order_type.value}")
            return ValidationResult(passed=True)

        except Exception as e:
            logger.error(f"订单请求验证失败: {e}")
            return ValidationResult(
                passed=False,
                message=f"验证过程发生错误: {str(e)}",
                error_code="VALIDATION_ERROR"
            )

    def validate_order(self, order: Order) -> ValidationResult:
        """验证订单"""
        try:
            # 1. 基础参数验证
            result = self._validate_order_basic_params(order)
            if not result.passed:
                return result

            # 2. 订单状态验证
            result = self._validate_order_status(order)
            if not result.passed:
                return result

            # 3. 根据资产类型进行特定验证
            if order.asset_type == AssetType.FUTURES:
                result = self._validate_futures_order(order)
            elif order.asset_type == AssetType.OPTION:
                result = self._validate_option_order(order)
            elif order.asset_type in [AssetType.STOCK_A, AssetType.STOCK_B, AssetType.STOCK_H, 
                                    AssetType.STOCK_US, AssetType.STOCK_HK]:
                result = self._validate_stock_order(order)
            else:
                # 其他资产类型暂时通过基础验证
                logger.debug(f"资产类型 {order.asset_type.value} 暂时只进行基础验证")
                result = ValidationResult(passed=True)

            if not result.passed:
                return result

            # L8 提交时复检仓位+日亏损 (创建后亏损扩大/绕过create直调
            # submit 均须熔断; 平仓豁免在各检查内处理)
            try:
                from core.trading.order_models import OrderRequest
                _req = OrderRequest(
                    strategy_id=getattr(order, 'strategy_id', '') or '',
                    asset_type=order.asset_type, stock_code=order.stock_code,
                    order_type=order.order_type, order_category=order.order_category,
                    order_price=order.order_price, order_quantity=order.order_quantity,
                    account_id=getattr(order, 'account_id', 'default'),
                    contract_multiplier=getattr(order, 'contract_multiplier', 1),
                    margin_ratio=getattr(order, 'margin_ratio', 0.0),
                    metadata={**dict(getattr(order, 'metadata', None) or {}),
                              '_self_order_id': getattr(order, 'order_id', None)})
                if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self._config.get('validate_order_value', True), default=True):
                    result = self._validate_order_value_limit(_req)
                    if not result.passed:
                        return result
                if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self._config.get('validate_daily_loss', True), default=True):
                    result = self._validate_daily_loss_limit(_req)
                    if not result.passed:
                        return result
            except Exception as e:
                if self._is_live(order):
                    return ValidationResult(passed=False,
                        message=f"实盘提交复检异常, 拒绝: {e}",
                        error_code="SUBMIT_RECHECK_FAILED")
                logger.warning(f"paper提交复检异常, 降级放行: {e}")

            logger.info(f"订单验证通过: {order.order_id} ({order.asset_type.value})")
            return ValidationResult(passed=True)

        except Exception as e:
            logger.error(f"订单验证失败: {e}")
            return ValidationResult(
                passed=False,
                message=f"验证过程发生错误: {str(e)}",
                error_code="VALIDATION_ERROR"
            )

    def _validate_basic_params(self, request: OrderRequest) -> ValidationResult:
        """验证基础参数"""
        if isinstance(request.order_quantity, bool) or not isinstance(request.order_quantity, int):
            return ValidationResult(passed=False, message="订单数量须为真整数", error_code="INVALID_QUANTITY")
        if isinstance(request.order_price, bool) or not isinstance(request.order_price, (int, float)) or not math.isfinite(request.order_price):
            return ValidationResult(passed=False, message="订单价格须为有限数", error_code="INVALID_PRICE")
        if request.stop_price is not None and (isinstance(request.stop_price, bool) or not isinstance(request.stop_price, (int, float)) or not math.isfinite(request.stop_price)):
            return ValidationResult(passed=False, message="止损价格须为有限数", error_code="INVALID_STOP_PRICE")
        # 验证订单数量: 100股整手仅A/B股开仓;美股/加密/期权/平仓碎股最小1
        _at = str(getattr(request.asset_type, 'value', request.asset_type)).lower()
        _side = str(getattr(request.order_type, 'value', request.order_type)).lower()
        _min_q = self._config['min_order_quantity'] if (
            _at in ('stock_a', 'stock_b', 'a_share', 'b_share')
            and _side in ('buy', 'short', 'open_long', 'open_short')) else 1
        if request.order_quantity < _min_q:
            return ValidationResult(
                passed=False,
                message=f"订单数量 {request.order_quantity} 小于最小值 {_min_q}",
                error_code="INVALID_QUANTITY",
                details={'min_quantity': _min_q}
            )

        if request.order_quantity > self._config['max_order_quantity']:
            return ValidationResult(
                passed=False,
                message=f"订单数量 {request.order_quantity} 超过最大值 {self._config['max_order_quantity']}",
                error_code="INVALID_QUANTITY",
                details={'max_quantity': self._config['max_order_quantity']}
            )

        # 验证订单价格
        if request.order_price < self._config['min_order_price']:
            return ValidationResult(
                passed=False,
                message=f"订单价格 {request.order_price} 小于最小值 {self._config['min_order_price']}",
                error_code="INVALID_PRICE",
                details={'min_price': self._config['min_order_price']}
            )

        if request.order_price > self._config['max_order_price']:
            return ValidationResult(
                passed=False,
                message=f"订单价格 {request.order_price} 超过最大值 {self._config['max_order_price']}",
                error_code="INVALID_PRICE",
                details={'max_price': self._config['max_order_price']}
            )

        # 验证止损价格
        if request.order_category in [OrderCategory.STOP, OrderCategory.STOP_LIMIT]:
            if request.stop_price is None:
                return ValidationResult(
                    passed=False,
                    message="止损订单必须指定止损价格",
                    error_code="MISSING_STOP_PRICE"
                )

            if request.stop_price <= 0:
                return ValidationResult(
                    passed=False,
                    message=f"止损价格 {request.stop_price} 必须大于0",
                    error_code="INVALID_STOP_PRICE"
                )

        return ValidationResult(passed=True)

    def _validate_order_basic_params(self, order: Order) -> ValidationResult:
        """验证订单基础参数"""
        if isinstance(order.order_quantity, bool) or not isinstance(order.order_quantity, int):
            return ValidationResult(passed=False, message="订单数量须为真整数", error_code="INVALID_QUANTITY")
        if isinstance(order.filled_quantity, bool) or not isinstance(order.filled_quantity, int):
            return ValidationResult(passed=False, message="已成交数量须为真整数", error_code="INVALID_FILLED_QUANTITY")
        for _v, _n in ((order.order_price, '订单价格'), (order.filled_price, '成交价'), (order.commission, '佣金')):
            if isinstance(_v, bool) or not isinstance(_v, (int, float)) or not math.isfinite(_v) or _v < 0:
                return ValidationResult(passed=False, message=f"{_n}须为有限非负数", error_code="INVALID_PRICE")
        if order.stop_price is not None and (isinstance(order.stop_price, bool) or not isinstance(order.stop_price, (int, float)) or not math.isfinite(order.stop_price) or order.stop_price <= 0):
            return ValidationResult(passed=False, message="止损价格须为有限正数", error_code="INVALID_STOP_PRICE")
        # 验证订单数量
        if order.order_quantity <= 0:
            return ValidationResult(
                passed=False,
                message=f"订单数量必须大于0",
                error_code="INVALID_QUANTITY"
            )

        # 验证订单价格
        if order.order_price <= 0:
            return ValidationResult(
                passed=False,
                message=f"订单价格必须大于0",
                error_code="INVALID_PRICE"
            )

        # 验证已成交数量
        if order.filled_quantity < 0:
            return ValidationResult(
                passed=False,
                message=f"已成交数量不能为负数",
                error_code="INVALID_FILLED_QUANTITY"
            )

        if order.filled_quantity > order.order_quantity:
            return ValidationResult(
                passed=False,
                message=f"已成交数量 {order.filled_quantity} 超过订单数量 {order.order_quantity}",
                error_code="INVALID_FILLED_QUANTITY"
            )

        return ValidationResult(passed=True)

    def _validate_trading_time(self) -> ValidationResult:
        """验证交易时间"""
        from core.quant_rules import market_now
        now = market_now().time()  # 上海时区, 本机在海外不错位
        start_time = self._config['trading_hours']['start']
        end_time = self._config['trading_hours']['end']

        if not (start_time <= now <= end_time):
            return ValidationResult(
                passed=False,
                message=f"当前时间 {now} 不在交易时间内 ({start_time} - {end_time})",
                error_code="INVALID_TRADING_TIME",
                details={'trading_hours': f"{start_time} - {end_time}"}
            )

        return ValidationResult(passed=True)

    def set_executor(self, executor) -> None:
        """注入OrderExecutor单源模式(TradingService.set_mode同步executor)"""
        self._executor_ref = executor

    def _is_live(self, request) -> bool:
        meta = getattr(request, 'metadata', None) or {}
        _sb = __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool
        if _sb(self._config.get('live_mode')) or meta.get('trading_mode') == 'live' or _sb(meta.get('live_mode')):
            return True
        # 单源:executor当前模式(此前无人置live_mode/metadata,实盘恒被当paper降级)
        _ex = getattr(self, '_executor_ref', None)
        if _ex is None and self.service_container is not None:
            try:
                from core.trading.order_executor import OrderExecutor
                _ex = self.service_container.try_resolve(OrderExecutor)
            except Exception:
                # 模式未知不得当paper降级放行熔断/平仓豁免,fail-closed按live
                return True
        if _ex is None:
            # 缺席未知同样fail-closed,仅明确paper配置才降级
            _cfg_mode = str(self._config.get('trading_mode') or '').lower()
            return _cfg_mode not in ('paper', 'simulated', 'simulation', 'mock', 'backtest')
        try:
            _mode = str(_ex.get_trading_mode()).lower()
        except Exception:
            return True
        # 未知模式字符串同样fail-closed,只有明确paper/simulated才降级
        return _mode not in ('paper', 'simulated', 'simulation', 'mock', 'backtest')

    def _account_manager(self):
        if not self.service_container:
            return None
        try:
            from core.trading.account_manager import AccountManager
            mgr = self.service_container.try_resolve(AccountManager)
            if mgr is not None:
                return mgr
        except Exception:
            pass
        try:
            return self.service_container.get_service('account_manager')
        except Exception:
            return None

    def _effective_closing(self, request, account_manager=None) -> bool:
        """sell/cover 且量<=可用持仓-在途平仓余量才算平仓。

        超卖是开空不豁免;两笔各卖满仓不得双双豁免。在途查询
        失败不豁免(fail-closed),排除自身。内存预留桥接验证到
        落库窗口,与仓库在途按 order_id 去重。
        """
        from core.quant_rules import is_closing_order
        if not is_closing_order(getattr(request, 'order_type', None)):
            return False
        mgr = account_manager or self._account_manager()
        if mgr is None or not getattr(request, 'account_id', None) \
                or request.account_id == 'default':
            # 无法核验持仓: paper 按平仓豁免(执行器通道再核验),
            # live 不豁免 (fail-closed)
            return not self._is_live(request)
        try:
            positions = mgr.get_account_positions(request.account_id)
            if positions is None:
                return False
        except Exception:
            return not self._is_live(request)
        side = str(getattr(request.order_type, 'value', request.order_type)).lower()
        want_short = side in ('cover', 'close_short')
        from core.symbol_identity import symbols_match as _sm
        _total = 0
        for pos in positions or []:
            if not _sm(getattr(pos, 'stock_code', None),
                       getattr(request, 'stock_code', None)):
                continue
            _pat = str(getattr(getattr(pos, 'asset_type', None), 'value',
                               getattr(pos, 'asset_type', None)) or '').lower()
            _rat = str(getattr(getattr(request, 'asset_type', None), 'value',
                               getattr(request, 'asset_type', None)) or '').lower()
            if _pat and _rat and _pat != _rat:
                continue
            pos_side = _position_side(pos)
            if pos_side is None:
                continue  # 方向未知/缺失:未评估,不计平仓可用量不豁免
            if want_short != (pos_side == 'short'):
                continue
            avail = getattr(pos, 'available_quantity', None)
            if avail is None:
                avail = 0 if self._is_live(request) else getattr(pos, 'quantity', 0)
            if isinstance(avail, bool) or not isinstance(avail, (int, float)) \
                    or not math.isfinite(float(avail)) or float(avail) < 0:
                return False  # 可用量非法不豁免
            _total += int(avail)
        if _total <= 0:
            return False
        # 扣活跃在途平仓余量(同账户/同标的/同资产/同方向,排除自身)
        _self_id = str((getattr(request, 'metadata', None) or {}).get(
            '_self_order_id') or getattr(request, 'order_id', '') or '')
        _pending = 0
        _repo_ids = set()
        _repo = None
        try:
            if self.service_container is not None:
                from core.trading.order_repository import OrderRepository
                _repo = self.service_container.try_resolve(OrderRepository)
                if _repo is None:
                    from core.trading.order_repository import get_order_repository
                    _repo = get_order_repository(self.service_container,
                                                 self.event_bus)
        except Exception:
            return False  # 在途查询不可用不豁免
        if _repo is not None:
            try:
                for _o in _repo.get_active_orders(request.account_id) or []:
                    _oid = str(getattr(_o, 'order_id', '') or '')
                    if _oid:
                        _repo_ids.add(_oid)
                    if _self_id and _oid == _self_id:
                        continue
                    _st = str(getattr(getattr(_o, 'order_status', None),
                                      'value', getattr(_o, 'order_status', ''))).lower()
                    if _st not in ('pending', 'submitted', 'partially_filled'):
                        continue
                    _sd = str(getattr(getattr(_o, 'order_type', None), 'value',
                                      getattr(_o, 'order_type', ''))).lower()
                    if want_short != (_sd in ('cover', 'close_short')):
                        continue
                    if _sd not in ('sell', 'close_long', 'close', 'reduce',
                                   'cover', 'close_short'):
                        continue
                    if not _sm(getattr(_o, 'stock_code', None),
                               getattr(request, 'stock_code', None)):
                        continue
                    _oat = str(getattr(getattr(_o, 'asset_type', None), 'value',
                                       getattr(_o, 'asset_type', None)) or '').lower()
                    _rat2 = str(getattr(getattr(request, 'asset_type', None),
                                        'value', getattr(request, 'asset_type', None)) or '').lower()
                    if _oat and _rat2 and _oat != _rat2:
                        continue
                    _acct = getattr(_o, 'account_id', None)
                    if _acct and str(_acct) != str(request.account_id):
                        continue
                    _oq, _fq = getattr(_o, 'order_quantity', None), \
                        getattr(_o, 'filled_quantity', 0)
                    if any(isinstance(_v, bool)
                           or not isinstance(_v, (int, float))
                           or not math.isfinite(float(_v)) or float(_v) < 0
                           for _v in (_oq, _fq)):
                        return False
                    _pending += max(0, int(_oq) - int(_fq))
            except Exception:
                return False  # 查询失败 fail-closed 不豁免
        # 内存预留(仅带 order_id 的单登记,防创建/提交双计)
        import time as _time_v
        _reg = self.__dict__.setdefault('_closing_reservations', {})
        _now = _time_v.time()
        for _key, _r in list(_reg.items()):
            if _now - _r['ts'] > 60:
                _reg.pop(_key, None)
                continue
            if _r['order_id'] in _repo_ids or _r['order_id'] == _self_id:
                continue
            if str(_r['account_id']) != str(request.account_id):
                continue
            if want_short != _r['want_short']:
                continue
            if not _sm(_r['stock_code'], getattr(request, 'stock_code', None)):
                continue
            _rat3 = str(getattr(getattr(request, 'asset_type', None), 'value',
                                getattr(request, 'asset_type', None)) or '').lower()
            if _r['asset_type'] and _rat3 and _r['asset_type'] != _rat3:
                continue
            _pending += int(_r['quantity'])
        _ok = request.order_quantity <= _total - _pending
        if _ok and _self_id:
            if len(_reg) >= 10000:
                _reg.pop(min(_reg, key=lambda k: _reg[k]['ts']), None)
            _reg[(str(request.account_id), _self_id)] = {
                'order_id': _self_id, 'account_id': request.account_id,
                'stock_code': getattr(request, 'stock_code', None),
                'asset_type': str(getattr(getattr(request, 'asset_type', None),
                                          'value', getattr(request, 'asset_type', None)) or '').lower(),
                'want_short': want_short,
                'quantity': int(request.order_quantity), 'ts': _now}
        return _ok

    def _validate_order_value_limit(self, request: OrderRequest) -> ValidationResult:
        """投后权重检查: 分母总资产(含现金), 单股+总仓单源限额 (批次7)。

        旧版: 分母可用资金、available_fund 字段不存在恒 inf、账户
        不可用/异常一律放行 (fail-open)。现: 平仓豁免; 开仓核验
        不可用即拒绝 (本检查被显式开启时)。
        """
        from core.quant_rules import risk_limits
        lim = risk_limits('live')
        if self._effective_closing(request):
            return ValidationResult(passed=True)
        def _unavail(msg, code):
            if self._is_live(request):
                return ValidationResult(passed=False, message=msg, error_code=code)
            return ValidationResult(passed=True,
                details={'warning': f'{msg} (paper降级放行, 未核验仓位限额)'})
        try:
            account_manager = self._account_manager()
            if account_manager is None:
                return _unavail("账户管理器不可用, 无法核验仓位限额",
                    "ACCOUNT_MANAGER_UNAVAILABLE")
            account_id = getattr(request, 'account_id', None)
            if not account_id or account_id == 'default':
                return _unavail("订单账户未指定, 禁止猜账户核验仓位",
                    "ACCOUNT_NOT_SPECIFIED")
            account = account_manager.get_account(account_id)
            if account is None:
                return _unavail(f"账户不存在: {account_id}", "ACCOUNT_NOT_FOUND")
            total_assets = _account_total_assets(account)
            if total_assets is None:
                return _unavail("账户总资产非有限/未知/勾稽矛盾, 无法核验仓位限额",
                    "TOTAL_ASSETS_UNKNOWN")
            _mult = getattr(request, 'contract_multiplier', 1)
            if isinstance(_mult,bool) or not isinstance(_mult,(int,float)) or not math.isfinite(_mult) or _mult<=0:
                return _unavail("合约乘数非法,无法核验名义敞口","CONTRACT_MULTIPLIER_INVALID")
            order_value = request.order_price * request.order_quantity * _mult
            side = str(getattr(request.order_type, 'value', request.order_type)).lower()
            delta = -order_value if side == 'short' else order_value
            positions = account_manager.get_account_positions(account_id) or []

            def _signed(pos):
                v = float(getattr(pos, 'market_value', 0) or 0)
                if not math.isfinite(v):
                    return float('nan')  # 非有限市值不得隐形,下行比率有限门拦截
                if not v:
                    _pmult = getattr(pos, 'contract_multiplier', None)
                    if _pmult is None:
                        _pmd = getattr(pos, 'metadata', None) or {}
                        _pmult = _pmd.get('contract_multiplier', 1) \
                            if isinstance(_pmd, dict) else 1
                    if isinstance(_pmult, bool) or not isinstance(_pmult, (int, float)) \
                            or not math.isfinite(float(_pmult)) or float(_pmult) <= 0:
                        return float('nan')
                    v = float(getattr(pos, 'quantity', 0) or 0) * float(_pmult) * float(
                        getattr(pos, 'current_price', 0) or getattr(pos, 'open_price', 0) or 0)
                pos_side = _position_side(pos)
                if pos_side is None:
                    return float('nan')  # 方向未知不计多头,敞口未评估
                return -abs(v) if pos_side == 'short' else abs(v)

            # L10 同股持仓量非零但市值/价全0: 未知不得隐形放行
            from core.symbol_identity import symbols_match as _sm_u
            if any(_sm_u(getattr(pos, 'stock_code', None), request.stock_code)
                   and float(getattr(pos, 'quantity', 0) or 0) != 0
                   and _signed(pos) == 0 for pos in positions):
                return _unavail("同股持仓价格未知(价0), 无法核验仓位限额",
                                "POSITION_PRICE_UNKNOWN")
            # L10 在途委托未成交余量计入(卖单不抵扣)
            _pend_single = _pend_total = 0.0
            try:
                from core.trading.order_repository import OrderRepository, get_order_repository
                _repo = (self.service_container.try_resolve(OrderRepository)
                         if self.service_container else None)
                if _repo is None:
                    _repo = get_order_repository(self.service_container, self.event_bus)  # 与执行器同一单例,不静默跳过在途敞口
                if _repo is not None:
                    _self_id = (getattr(request, 'metadata', None) or {}).get('_self_order_id')
                    for _o in _repo.get_active_orders(account_id) or []:
                        if _self_id and getattr(_o, 'order_id', None) == _self_id:
                            continue  # submit复检本单已落库PENDING,不得与order_value双计
                        _st = str(getattr(_o.order_status, 'value',
                                          _o.order_status)).lower()
                        if _st not in ('pending', 'submitted', 'partially_filled'):  # pending在途同样计敞口
                            continue
                        _sd = str(getattr(_o.order_type, 'value',
                                          _o.order_type)).lower()
                        if _sd in ('sell', 'cover', 'close', 'close_long',
                                   'close_short', 'reduce'):
                            continue
                        _rem = (int(_o.order_quantity or 0)
                                - int(_o.filled_quantity or 0))
                        if _rem <= 0:
                            continue
                        if not _o.order_price:
                            return _unavail("在途委托价格未知, 无法核验仓位限额",
                                            "PENDING_ORDERS_UNKNOWN")
                        if not math.isfinite(float(_o.order_price)):
                            return _unavail("在途委托价格非有限, 无法核验仓位限额",
                                            "PENDING_ORDERS_UNKNOWN")
                        _omult = getattr(_o, 'contract_multiplier', 1)
                        if isinstance(_omult, bool) or not isinstance(_omult, (int, float)) \
                                or not math.isfinite(float(_omult)) or float(_omult) <= 0:
                            return _unavail("在途委托合约乘数非法, 无法核验仓位限额",
                                            "PENDING_ORDERS_UNKNOWN")
                        _v = _rem * float(_o.order_price) * float(_omult)
                        if _sd == 'short':
                            _v = -_v
                        _pend_total += abs(_v)
                        _oat_p = str(getattr(getattr(_o, 'asset_type', None), 'value',
                                             getattr(_o, 'asset_type', None)) or '').lower()
                        _rat_p = str(getattr(getattr(request, 'asset_type', None), 'value',
                                             getattr(request, 'asset_type', None)) or '').lower()
                        from core.symbol_identity import symbols_match as _sm_p
                        if _sm_p(_o.stock_code, request.stock_code) \
                                and not (_oat_p and _rat_p and _oat_p != _rat_p):
                            _pend_single += _v
            except Exception as _e:
                logger.warning(f"在途敞口核验失败: {_e}")
                return _unavail("在途委托核验失败, 无法核验仓位限额",
                                "PENDING_ORDERS_UNKNOWN")
            from core.symbol_identity import symbols_match as _sm_s
            def _same_single(pos):
                if not _sm_s(getattr(pos, 'stock_code', None), request.stock_code):
                    return False
                _pat_s = str(getattr(getattr(pos, 'asset_type', None), 'value',
                                     getattr(pos, 'asset_type', None)) or '').lower()
                _rat_s = str(getattr(getattr(request, 'asset_type', None), 'value',
                                     getattr(request, 'asset_type', None)) or '').lower()
                return not (_pat_s and _rat_s and _pat_s != _rat_s)
            existing_single = sum(_signed(pos) for pos in positions
                                  if _same_single(pos)) + _pend_single
            post_single_ratio = abs(existing_single + delta) / total_assets
            max_single = self._config.get('max_position_ratio')
            if max_single is None:
                max_single = lim['max_single_position_ratio']
            if (not math.isfinite(post_single_ratio) or not math.isfinite(max_single)
                    or not math.isfinite(existing_single)):
                return _unavail("仓位比率非有限, 无法核验仓位限额", "POSITION_RATIO_UNKNOWN")
            if post_single_ratio > max_single:
                return ValidationResult(
                    passed=False,
                    message=(f"投后单股仓位 {post_single_ratio:.2%} 超过限额 "
                             f"{max_single:.0%} (分母总资产)"),
                    error_code="POSITION_VALUE_EXCEEDS_LIMIT",
                    details={'post_single_ratio': post_single_ratio,
                             'max_single_position_ratio': max_single,
                             'total_assets': total_assets})
            # max_order_value_ratio真消费:单笔名义/总资产限额
            _movr = self._config.get('max_order_value_ratio')
            if _movr is not None:
                if isinstance(_movr, bool) or not isinstance(_movr, (int, float)) \
                        or not math.isfinite(_movr) or not (0 < _movr <= 1):
                    return _unavail("max_order_value_ratio配置非法,无法核验",
                                    "ORDER_VALUE_RATIO_CONFIG_INVALID")
                if order_value / total_assets > _movr:
                    return ValidationResult(
                        passed=False,
                        message=(f"单笔订单价值占比 {order_value / total_assets:.2%} "
                                 f"超过限额 {_movr:.0%}"),
                        error_code="ORDER_VALUE_RATIO_EXCEEDS_LIMIT",
                        details={'order_value_ratio': order_value / total_assets,
                                 'max_order_value_ratio': _movr,
                                 'total_assets': total_assets})
            post_total_ratio = (sum(abs(_signed(pos)) for pos in positions)
                                + _pend_total + order_value) / total_assets
            if not math.isfinite(post_total_ratio):
                return _unavail("总仓位比率非有限, 无法核验仓位限额", "POSITION_RATIO_UNKNOWN")
            if post_total_ratio > lim['max_total_position_ratio']:
                return ValidationResult(
                    passed=False,
                    message=(f"投后总仓位 {post_total_ratio:.2%} 超过限额 "
                             f"{lim['max_total_position_ratio']:.0%}"),
                    error_code="TOTAL_POSITION_EXCEEDS_LIMIT",
                    details={'post_total_ratio': post_total_ratio,
                             'total_assets': total_assets})
            return ValidationResult(passed=True)
        except Exception as e:
            logger.error(f"订单价值验证失败: {e}")
            return ValidationResult(
                passed=False, message=f"仓位限额核验异常, 拒绝开仓: {e}",
                error_code="ORDER_VALUE_CHECK_FAILED")

    @staticmethod
    def _realized_pnl_today(orders, start_of_day):
        """已实现盈亏(成本结转): 全历史成交建平均成本账, 只计今日平仓。

        买入只结转成本不计盈亏,卖出 realized=收入-结转成本-费;
        开空同理。名义额含合约乘数(期货盈亏不得按1缩小),成本账
        按(资产,标的,乘数)分开。卖量超过账面持仓/乘数非法标
        unknown。返回 (realized_today, unknown_cost: bool)。
        """
        long_book = {}   # (asset,code,mult) -> [qty, avg_cost_per_unit]
        short_book = {}
        realized = 0.0
        unknown = False
        def _when(o):
            return (getattr(o, 'fill_time', None) or getattr(o, 'filled_time', None)
                    or getattr(o, 'update_time', None) or getattr(o, 'create_time', None)
                    or start_of_day)
        for order in sorted(orders, key=_when):
            side = getattr(order, 'order_type', None)
            side = str(getattr(side, 'value', side)).lower()
            _at = getattr(order, 'asset_type', None)
            _mult = getattr(order, 'contract_multiplier', 1)
            _qty_raw = getattr(order, 'filled_quantity', 0)
            _price_raw = getattr(order, 'filled_price', 0)
            _comm_raw = getattr(order, 'commission', 0)
            if any(isinstance(_v, bool) or not isinstance(_v, (int, float))
                   or not math.isfinite(float(_v))
                   for _v in (_qty_raw, _price_raw, _comm_raw)):
                if float(_qty_raw or 0) > 0 if isinstance(_qty_raw, (int, float)) else True:
                    unknown = True
                continue
            qty, price, commission = float(_qty_raw), float(_price_raw), float(_comm_raw)
            if qty <= 0 or price <= 0:
                continue
            if isinstance(_mult, bool) or not isinstance(_mult, (int, float)) \
                    or not math.isfinite(float(_mult)) or float(_mult) <= 0:
                unknown = True  # 乘数非法盈亏不可核,不按1算
                continue
            _mult = float(_mult)
            code = (str(getattr(_at, 'value', _at)),
                    getattr(order, 'stock_code', ''), _mult)
            when = (getattr(order, 'fill_time', None) or getattr(order, 'filled_time', None)
                    or getattr(order, 'update_time', None) or getattr(order, 'create_time', None))
            is_today = when is not None and when >= start_of_day
            _units = qty * _mult
            if side in ('buy', 'open_long', 'long'):
                book = long_book.setdefault(code, [0.0, 0.0])
                total_cost = book[0] * _mult * book[1] + _units * price + commission
                book[0] += qty
                book[1] = total_cost / (book[0] * _mult) if book[0] else 0.0
            elif side in ('short', 'open_short'):
                book = short_book.setdefault(code, [0.0, 0.0])
                total_entry = book[0] * _mult * book[1] + _units * price - commission
                book[0] += qty
                book[1] = total_entry / (book[0] * _mult) if book[0] else 0.0
            elif side in ('sell', 'close_long', 'close', 'reduce'):
                book = long_book.get(code, [0.0, 0.0])
                if qty > book[0] + 1e-9:
                    unknown = True
                    matched = book[0]
                else:
                    matched = qty
                if is_today and matched > 0:
                    realized += matched * _mult * price \
                        - matched * _mult * book[1] - commission
                book[0] = max(0.0, book[0] - qty)
                if book[0] == 0:
                    book[1] = 0.0
                long_book[code] = book
            elif side in ('cover', 'close_short'):
                book = short_book.get(code, [0.0, 0.0])
                if qty > book[0] + 1e-9:
                    unknown = True
                    matched = book[0]
                else:
                    matched = qty
                if is_today and matched > 0:
                    realized += matched * _mult * book[1] \
                        - matched * _mult * price - commission
                book[0] = max(0.0, book[0] - qty)
                if book[0] == 0:
                    book[1] = 0.0
                short_book[code] = book
            elif qty > 0:
                unknown = True
        return realized, unknown

    def _validate_daily_loss_limit(self, request: OrderRequest) -> ValidationResult:
        """单日亏损熔断 (批次7 重写口径)。

        PnL 两口径: 账户有日初权益 (metadata.day_start_equity) 时用
        权益变化 (含浮盈); 否则用已实现成本结转。平仓永不拦截。
        live 核验不可用 (账户缺失/总资产未知/成本历史缺失/异常)
        一律 fail-closed 拒绝开仓; paper 降级放行但 details 明示。
        """
        from core.quant_rules import risk_limits
        live = self._is_live(request)
        try:
            if self._effective_closing(request):
                return ValidationResult(passed=True)
            threshold = self._config.get('max_daily_loss_ratio')
            if threshold is None:
                threshold = risk_limits('live')['max_daily_loss_ratio']
            if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not math.isfinite(threshold) or threshold <= 0:
                if live:
                    return ValidationResult(passed=False, message="日亏损阈值非有限,拒绝开仓",
                                            error_code="DAILY_LOSS_THRESHOLD_INVALID")
                return ValidationResult(passed=True, details={'warning': '日亏损阈值非有限(paper降级未核验)'})

            def _unavailable(msg, code):
                if live:
                    return ValidationResult(passed=False, message=msg, error_code=code)
                return ValidationResult(
                    passed=True, details={'warning': f'{msg} (paper降级放行, 未核验单日亏损)'})

            if request.account_id in (None, '', 'default'):
                return _unavailable("订单账户未指定, 无法核验单日亏损", "ACCOUNT_NOT_SPECIFIED")
            account_manager = self._account_manager()
            account = account_manager.get_account(request.account_id) if account_manager else None
            if not account:
                return _unavailable(f"账户不存在/管理器不可用: {request.account_id}",
                                    "ACCOUNT_NOT_FOUND")
            total_assets = _account_total_assets(account)
            if total_assets is None:
                return _unavailable("账户总资产非有限/未知/勾稽矛盾, 无法核验单日亏损",
                                    "TOTAL_ASSETS_UNKNOWN")

            meta = getattr(account, 'metadata', None) or {}
            if not isinstance(meta, dict):
                return _unavailable("账户metadata形态非法, 无法核验单日亏损",
                                    "DAY_START_EQUITY_UNKNOWN")
            # iter222: 别名互核,冲突/非法不取首(取小值可掩盖亏损)
            day_start, _ds_bad = _day_start_equity(meta)
            if _ds_bad:
                return _unavailable("日初权益别名冲突/非法, 无法核验单日亏损",
                                    "DAY_START_EQUITY_UNKNOWN")
            _ds_date = str(meta.get('day_start_date') or '')
            if day_start:
                from core.quant_rules import market_now as _mn
                if _ds_date != _mn().strftime('%Y-%m-%d'):
                    # 无日期/非当日的日初权益永不过期会恒熔断或恒掩盖亏损,弃用
                    day_start = None  # 陈旧日初权益弃用,改已实现口径
            if day_start:
                daily_pnl = total_assets - float(day_start)
                pnl_source = 'equity_change'
                unknown_cost = False
                filled_count = 0
            else:
                from core.trading.order_repository import OrderRepository
                from core.trading.order_models import OrderQuery
                repo = self.service_container.try_resolve(OrderRepository) \
                    if self.service_container else None
                if not repo:
                    repo = OrderRepository(self.service_container, self.event_bus)
                from core.quant_rules import market_now
                now = market_now().replace(tzinfo=None)
                start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
                # 两阶段增量取数:先今日更新的成交找平仓标的,无平仓则
                # 已实现=0不扫全历史;有则只按标的拉历史建成本账。
                # 此前每次开仓全历史深分页重建,O(n^2)物化。
                _statuses = [OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED,
                             OrderStatus.CANCELLED, OrderStatus.EXPIRED]
                _today = repo.iter_orders(OrderQuery(
                    account_id=request.account_id, order_statuses=_statuses,
                    end_time=now, updated_since=start_of_day, sort_order='asc'))
                _close_codes = []
                for _o in _today:
                    _side = str(getattr(getattr(_o, 'order_type', None), 'value',
                                        getattr(_o, 'order_type', ''))).lower()
                    _when = (getattr(_o, 'fill_time', None) or getattr(_o, 'filled_time', None)
                             or getattr(_o, 'update_time', None) or getattr(_o, 'create_time', None))
                    if (_side in ('sell','cover','close_long','close_short','close','reduce') and float(getattr(_o, 'filled_quantity', 0) or 0) > 0
                            and _when is not None and _when >= start_of_day
                            and _o.stock_code not in _close_codes):
                        _close_codes.append(_o.stock_code)
                orders = []
                for _code in _close_codes:
                    orders.extend(repo.iter_orders(OrderQuery(
                        account_id=request.account_id, order_statuses=_statuses,
                        stock_code=_code, end_time=now, sort_order='asc')))
                daily_pnl, unknown_cost = self._realized_pnl_today(orders, start_of_day)
                pnl_source = 'realized_cost_carryover'
                filled_count = len(orders)
                if unknown_cost:
                    return _unavailable("平仓成本历史缺失, 单日已实现盈亏不可核验",
                                        "PNL_COST_UNKNOWN")

            if daily_pnl >= 0:
                return ValidationResult(passed=True, details={
                    'daily_pnl': daily_pnl, 'pnl_source': pnl_source})
            _denom = float(day_start) if day_start else total_assets
            loss_ratio = abs(daily_pnl) / _denom if _denom > 0 else 1.0
            if not math.isfinite(daily_pnl) or not math.isfinite(loss_ratio):
                return _unavailable("单日盈亏非有限, 无法核验熔断", "DAILY_PNL_UNKNOWN")
            if loss_ratio > threshold:
                logger.warning(
                    f"单日亏损熔断: 账户{request.account_id} 当日盈亏 {daily_pnl:.2f} "
                    f"({pnl_source}) 占总资产 {loss_ratio:.2%} > 阈值 {threshold:.2%}, 拒绝开仓")
                return ValidationResult(
                    passed=False,
                    message=f"单日亏损超过熔断阈值({threshold:.0%}), 已停止开仓(平仓豁免)",
                    error_code="DAILY_LOSS_LIMIT_EXCEEDED",
                    details={'daily_pnl': daily_pnl, 'realized_pnl': daily_pnl, 'loss_ratio': loss_ratio,
                             'threshold': threshold, 'pnl_source': pnl_source,
                             'filled_orders': filled_count},
                )
            return ValidationResult(passed=True, details={
                'daily_pnl': daily_pnl, 'pnl_source': pnl_source})
        except Exception as e:
            if live:
                logger.critical(f"单日亏损熔断检查异常, live拒绝开仓: {e}")
                return ValidationResult(
                    passed=False, message=f"单日亏损核验异常, 拒绝开仓: {e}",
                    error_code="DAILY_LOSS_CHECK_FAILED")
            logger.warning(f"单日亏损熔断检查异常, paper降级放行(未核验): {e}")
            return ValidationResult(passed=True, details={
                'warning': f'单日亏损未核验(paper降级): {e}'})

    def _validate_order_status(self, order: Order) -> ValidationResult:
        """验证订单状态"""
        # 验证已完成订单不能修改
        if order.is_completed:
            return ValidationResult(
                passed=False,
                message=f"订单 {order.order_id} 已完成，不能修改",
                error_code="ORDER_COMPLETED"
            )

        return ValidationResult(passed=True)

    def update_config(self, config: Dict[str, Any]) -> bool:
        """更新配置: 白名单+有限/范围校验,非法整批拒绝不半应用(NaN不得关停限额熔断)"""
        import copy as _copy
        if not isinstance(config, dict):
            logger.error("验证器配置须为dict,拒绝更新"); return False
        _num = {'min_order_quantity': (0, None), 'max_order_quantity': (0, None),
                'min_order_price': (0, None), 'max_order_price': (0, None),
                'max_position_ratio': (0, 1), 'max_daily_loss_ratio': (0, 1),
                'max_order_value_ratio': (0, 1)}
        _bool = {'live_mode', 'validate_order_value', 'validate_daily_loss',
                 'validate_trading_time'}
        _new = {}
        for k, v in config.items():
            if k in _num:
                if v is None and k.startswith('max_') and 'ratio' in k:
                    _new[k] = None; continue
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                    logger.error(f"验证器配置{k}非有限,拒绝整批更新: {v!r}"); return False
                lo, hi = _num[k]
                if v < lo or (hi is not None and v > hi) or (k.startswith('max_') and v == 0 and 'ratio' not in k):
                    logger.error(f"验证器配置{k}超范围,拒绝整批更新: {v!r}"); return False
                _new[k] = v
            elif k in _bool:
                if not isinstance(v, bool):
                    logger.error(f"验证器配置{k}须为bool,拒绝更新"); return False
                _new[k] = v
            elif k == 'trading_hours':
                if not isinstance(v, dict) or set(v) != {'start', 'end'} \
                        or not all(isinstance(v.get(x), time) for x in ('start', 'end')) \
                        or not v['start'] < v['end']:
                    logger.error("trading_hours须恰含time型start<end,拒绝更新"); return False
                _new[k] = _copy.deepcopy(v)
            else:
                logger.error(f"验证器未知配置键{k},拒绝整批更新"); return False
        _merged = {**self._config, **_new}
        if _merged['min_order_quantity'] > _merged['max_order_quantity'] or _merged['min_order_price'] > _merged['max_order_price']:
            logger.error("验证器配置min>max,拒绝整批更新"); return False
        self._config = _merged
        logger.info(f"订单验证器配置已更新: {list(_new)}")
        return True

    def _validate_futures_order(self, order: Order) -> ValidationResult:
        """验证期货订单"""
        try:
            # 验证保证金比例
            if isinstance(order.margin_ratio, bool) or not isinstance(order.margin_ratio, (int, float)) or not math.isfinite(order.margin_ratio) or order.margin_ratio <= 0 or order.margin_ratio > 1:
                return ValidationResult(
                    passed=False,
                    message=f"保证金比例 {order.margin_ratio} 必须在(0,1]之间(0保证金拒绝)",
                    error_code="INVALID_MARGIN_RATIO",
                    details={'margin_ratio': order.margin_ratio}
                )

            # 验证合约乘数
            if isinstance(order.contract_multiplier, bool) or not isinstance(order.contract_multiplier, (int, float)) or not math.isfinite(order.contract_multiplier) or order.contract_multiplier <= 0:
                return ValidationResult(
                    passed=False,
                    message=f"合约乘数 {order.contract_multiplier} 必须大于0",
                    error_code="INVALID_CONTRACT_MULTIPLIER",
                    details={'contract_multiplier': order.contract_multiplier}
                )

            logger.debug(f"期货订单验证通过: {order.order_id}")
            return ValidationResult(passed=True)

        except Exception as e:
            logger.error(f"期货订单验证失败: {e}")
            return ValidationResult(
                passed=False,
                message=f"期货订单验证失败: {str(e)}",
                error_code="FUTURES_VALIDATION_ERROR"
            )

    def _validate_option_order(self, order: Order) -> ValidationResult:
        """验证期权订单"""
        try:
            # 验证行权价
            if not order.strike_price or isinstance(order.strike_price, bool) or not isinstance(order.strike_price, (int, float)) or not math.isfinite(order.strike_price) or order.strike_price <= 0:
                return ValidationResult(
                    passed=False,
                    message=f"期权必须有行权价，当前行权价: {order.strike_price}",
                    error_code="MISSING_STRIKE_PRICE",
                    details={'strike_price': order.strike_price}
                )

            # 验证到期日
            if not order.expiry_date:
                return ValidationResult(
                    passed=False,
                    message="期权必须有到期日",
                    error_code="MISSING_EXPIRY_DATE"
                )

            # 验证到期日是否在未来
            if order.expiry_date <= datetime.now():
                return ValidationResult(
                    passed=False,
                    message=f"期权到期日 {order.expiry_date} 必须在未来",
                    error_code="INVALID_EXPIRY_DATE",
                    details={'expiry_date': order.expiry_date}
                )

            # 验证期权类型
            if order.option_type not in ["CALL", "PUT"]:
                return ValidationResult(
                    passed=False,
                    message=f"期权类型必须是CALL或PUT，当前类型: {order.option_type}",
                    error_code="INVALID_OPTION_TYPE",
                    details={'option_type': order.option_type}
                )

            logger.debug(f"期权订单验证通过: {order.order_id}")
            return ValidationResult(passed=True)

        except Exception as e:
            logger.error(f"期权订单验证失败: {e}")
            return ValidationResult(
                passed=False,
                message=f"期权订单验证失败: {str(e)}",
                error_code="OPTION_VALIDATION_ERROR"
            )

    def _validate_stock_order(self, order: Order) -> ValidationResult:
        """验证股票订单:手数按板块,代码先经 symbol identity 归一化
        (SH688001/688001.SH 科创板,BJ920001/920001.BJ 北交所,
        前后缀与代码段市场冲突拒绝)。"""
        try:
            from core.quant_rules import is_closing_order as _is_closing
            if (order.asset_type == AssetType.STOCK_A
                    and not _is_closing(getattr(order, 'order_type', None))):
                from core.symbol_identity import parse_symbol, a_share_market_code
                from core.cost_model import lot_for_code
                _market, _code = parse_symbol(
                    getattr(order, 'stock_code', '') or '')
                if _market == 'CONFLICT' or len(_code) != 6 or not _code.isdigit():
                    return ValidationResult(
                        passed=False,
                        message=f"A股代码非法/身份冲突: {order.stock_code!r}",
                        error_code="INVALID_STOCK_CODE",
                        details={'stock_code': str(order.stock_code)})
                if _market in ('SH', 'SZ', 'BJ'):
                    _am, _ac = a_share_market_code(f"{_code}.{_market}")
                    if _am != _market or _ac != _code:
                        return ValidationResult(
                            passed=False,
                            message=f"A股代码市场与代码段冲突: {order.stock_code!r}",
                            error_code="INVALID_STOCK_CODE",
                            details={'stock_code': str(order.stock_code)})
                _lot_size, _lot_step = lot_for_code(_code)
                _qty = order.order_quantity
                if _qty < _lot_size or (_qty - _lot_size) % _lot_step != 0:
                    if _lot_size == 200:
                        _msg = f"科创板订单数量 {_qty} 不得低于200股"
                    elif _lot_step == 1:
                        _msg = f"北交所订单数量 {_qty} 不得低于100股"
                    else:
                        _msg = f"A股订单数量 {_qty} 必须是100的整数倍"
                    return ValidationResult(
                        passed=False, message=_msg,
                        error_code="INVALID_QUANTITY",
                        details={'order_quantity': _qty,
                                 'lot_size': _lot_size, 'lot_step': _lot_step})
            logger.debug(f"股票订单验证通过: {order.order_id}")
            return ValidationResult(passed=True)
        except Exception as e:
            logger.error(f"股票订单验证失败: {e}")
            return ValidationResult(
                passed=False,
                message=f"股票订单验证失败: {str(e)}",
                error_code="STOCK_VALIDATION_ERROR"
            )
