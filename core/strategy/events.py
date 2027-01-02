"""
策略事件模块

定义策略相关的事件类型和便捷函数。

功能：
- 策略生命周期事件
- 信号生成事件
- 事件指标统计
- 便捷发布函数

此模块与 core.events 集成，策略相关事件应使用此模块。
"""

from loguru import logger
from typing import Dict, List, Any, Optional
from datetime import datetime
import copy
import threading

from core.events import (
    EventPriority,
    EventType,
    EventFilter,
    BaseEvent,
    StrategyStartedEvent,
    StrategyStoppedEvent,
    StrategyPausedEvent,
    StrategyResumedEvent,
    SignalGeneratedEvent,
    PerformanceUpdatedEvent,
    StrategyErrorEvent,
    get_event_bus,
)

_event_metrics: Dict[str, int] = {
    'strategy_starts': 0,
    'strategy_stops': 0,
    'signals_generated': 0,
    'trades_executed': 0,
    'errors_occurred': 0
}
_metrics_lock: Optional[threading.Lock] = None

def _get_lock() -> threading.Lock:
    global _metrics_lock
    if _metrics_lock is None:
        _metrics_lock = threading.Lock()
    return _metrics_lock

last_publish_error = None
def publish_strategy_event(event: BaseEvent) -> bool:
    """发布策略事件的便捷函数;失败返False+last_publish_error"""
    global last_publish_error
    try:
        bus = get_event_bus()
        if not bus:
            last_publish_error = 'event_bus_unavailable'; return False
        _r = bus.publish(event)
        from core.bool_parsing import receipt_delivered
        if not receipt_delivered(_r):
            last_publish_error = f'publish_not_delivered: {_r!r}'
            return False
        try: _update_metrics(event)
        except Exception as _me: logger.warning(f"事件指标更新失败不翻转发布结果: {_me}")
        last_publish_error = None
        return True
    except Exception as e:
        last_publish_error = str(e)
        logger.warning(f"发布策略事件失败: {e}")
        return False


_SIGNAL_DIRECTIONS = frozenset({
    'buy', 'sell', 'hold', 'neutral', 'strong_buy', 'strong_sell',
    'close_long', 'close_short', 'open_long', 'open_short', 'long',
    'short', 'cover', 'close'})
_TRADE_EXECUTED_STATUSES = frozenset({
    'filled', 'partially_filled', 'simulated', 'success', 'succeeded',
    'completed', 'executed', 'done', 'ok'})


def _item_field(item, names):
    for _n in names:
        if isinstance(item, dict):
            if _n in item and item[_n] is not None:
                return item[_n], True
        elif hasattr(item, _n):
            _v = getattr(item, _n)
            if _v is not None:
                return _v, True
    return None, False


def _markers_ok(item) -> bool:
    """success/ok/error/degraded/status 标记互核:任一失败/歧义即不合格。"""
    from core.bool_parsing import (
        _negative_marker_bad as _nmb, is_valid_bool_value as _ivb,
        strict_bool as _sb)
    for _k in ('success', 'ok'):
        _v, _present = _item_field(item, (_k,))
        if _present and (not _ivb(_v) or not _sb(_v)):
            return False
    for _k in ('error', 'errors', 'error_code', 'error_message', 'failed',
               'failure', 'stale'):
        _v, _present = _item_field(item, (_k,))
        if _present and _nmb(_v):
            return False
    for _k in ('degraded', 'partial'):
        _v, _present = _item_field(item, (_k,))
        if _present and (not _ivb(_v) or _sb(_v)):
            return False
    return True


def _alias_values(item, names):
    _out = []
    for _n in names:
        if isinstance(item, dict):
            if _n in item and item[_n] is not None:
                _out.append(item[_n])
        elif hasattr(item, _n):
            _v = getattr(item, _n)
            if _v is not None:
                _out.append(_v)
    return _out


def _identity_alias_ok(item) -> bool:
    """身份别名全列互核:任一列无效或列间冲突不合格(迭代215)。"""
    _vals = _alias_values(item, ('symbol', 'stock_code', 'code',
                                 'ts_code'))
    if not _vals:
        return True  # 是否必填由调用方口径决定
    from core.symbol_identity import (
        identity_conflict, is_valid_identity_value)
    return all(is_valid_identity_value(_v) for _v in _vals) \
        and not identity_conflict(_vals)


_DIR_CANON = {
    'buy': 'buy', 'strong_buy': 'buy', 'long': 'buy',
    'open_long': 'buy', 'b': 'buy', '买入': 'buy',
    'sell': 'sell', 'strong_sell': 'sell', 'short': 'sell',
    'open_short': 'sell', 'close_long': 'sell', 's': 'sell',
    '卖出': 'sell',
    'cover': 'cover', 'close_short': 'cover',
    'hold': 'hold', 'neutral': 'hold',
    'close': 'close',
}


def _direction_alias_ok(item, names=('signal_type', 'type', 'action',
                                     'side', 'direction')) -> bool:
    """方向别名全列互核:归一后冲突或未知方向不合格。"""
    _vals = _alias_values(item, names)
    if not _vals:
        return True
    _canons = set()
    for _v in _vals:
        if isinstance(_v, bool):
            return False
        if isinstance(_v, (int, float)):
            if _v == 1:
                _canons.add('buy')
                continue
            if _v == -1:
                _canons.add('sell')
                continue
            return False
        _s = str(getattr(_v, 'value', _v)).strip().lower()
        if _s not in _DIR_CANON:
            return False
        _canons.add(_DIR_CANON[_s])
    return len(_canons) <= 1


def _price_alias_ok(item) -> bool:
    """价格别名全列互核:冲突/坏价不合格。"""
    import math as _m
    _vals = _alias_values(item, ('price', 'buy_price',
                                 'exec_price', 'fill_price',
                                 'filled_price'))
    if not _vals:
        return True
    if any(isinstance(_v, bool) or not isinstance(_v, (int, float))
           or not _m.isfinite(_v) or _v < 0 for _v in _vals):
        return False
    return all(abs(float(_v) - float(_vals[0]))
               <= 1e-9 * max(1.0, abs(float(_vals[0])))
               for _v in _vals[1:])


_STATUS_CANON = {
    'ok': 'ok', 'success': 'ok', 'succeeded': 'ok',
    'generated': 'created', 'created': 'created',
    'completed': 'completed', 'done': 'completed',
    'active': 'active', 'pending': 'pending',
    'filled': 'filled', 'partially_filled': 'partially_filled',
    'executed': 'executed', 'simulated': 'simulated',
    'cancelled': 'cancelled', 'canceled': 'cancelled',
    'rejected': 'rejected', 'failed': 'failed', 'error': 'failed',
    'expired': 'expired',
}


def _status_aliases(item):
    """status/state/order_status 全别名归一(iter218):任一别名
    冲突/未知不得被首列掩盖;返回 (canon集合, 原始值列表)。"""
    _vals = _alias_values(item, ('status', 'state', 'order_status'))
    _canons = set()
    for _v in _vals:
        _s = str(getattr(_v, 'value', _v) or '').strip().lower()
        _canons.add(_STATUS_CANON.get(_s, _s))
    return _canons, _vals


def _valid_signal_item(item) -> bool:
    """信号逐项校验:身份+方向齐全合法、标记不失败才计入指标;
    None/空/裸数值/无身份/未知方向/失败标记一律不计假信号。"""
    if item is None or isinstance(item, (str, bytes, bool, int, float,
                                         list, tuple, set)):
        return False
    if isinstance(item, dict) and not item:
        return False
    if not _markers_ok(item):
        return False
    if not _identity_alias_ok(item) or not _direction_alias_ok(item) \
            or not _price_alias_ok(item):
        return False
    _sym, _has_sym = _item_field(
        item, ('symbol', 'stock_code', 'code', 'ts_code'))
    if not _has_sym or not isinstance(_sym, str) or not _sym.strip():
        return False
    _dir, _has_dir = _item_field(
        item, ('signal_type', 'type', 'action', 'side', 'direction'))
    _dir_s = str(getattr(_dir, 'value', _dir) or '').strip().lower()
    if not _has_dir or _dir_s not in _SIGNAL_DIRECTIONS:
        return False
    _canons, _svals = _status_aliases(item)
    if _svals:
        # 全别名互核一致且在有效集才计(iter218):status=ok 但
        # state=cancelled 不得计有效信号
        if len(_canons) != 1 or not _canons <= {
                'ok', 'created', 'completed', 'active'}:
            return False
    import math as _m
    _is_hold = _dir_s in ('hold', 'neutral')
    # 价格别名全列(iter221):exec_price/fill_price=0 的非hold
    # 信号不得绕过 price 检查计入;_price_alias_ok 已核冲突/负价
    _price_vals = _alias_values(
        item, ('price', 'buy_price', 'exec_price', 'fill_price',
               'filled_price'))
    if _price_vals and not _is_hold \
            and any(float(_v) <= 0 for _v in _price_vals):
        return False
    # 数量别名全列互核:负量/零量(非hold)/冲突不计假信号
    _qty_vals = _alias_values(
        item, ('quantity', 'qty', 'volume', 'shares'))
    if _qty_vals:
        if any(isinstance(_v, bool)
               or not isinstance(_v, (int, float))
               or not _m.isfinite(_v) or _v < 0
               or (_v == 0 and not _is_hold) for _v in _qty_vals):
            return False
        if any(float(_v) != float(_qty_vals[0]) for _v in _qty_vals[1:]):
            return False
    # confidence/strength 须[0,1]且别名互核:999 不计
    _conf_vals = _alias_values(item, ('confidence', 'strength'))
    if _conf_vals:
        if any(isinstance(_v, bool)
               or not isinstance(_v, (int, float))
               or not _m.isfinite(_v)
               or not (0 <= float(_v) <= 1) for _v in _conf_vals):
            return False
        if any(abs(float(_v) - float(_conf_vals[0])) > 1e-9
               for _v in _conf_vals[1:]):
            return False
    # 时间别名全列:未来(>300s偏差)/不可解析不计;缺失旧契约照常
    _ts_vals = _alias_values(
        item, ('timestamp', 'signal_time', 'created_at'))
    for _tv in _ts_vals:
        try:
            if isinstance(_tv, datetime):
                _moment = _tv
            elif isinstance(_tv, (int, float)) \
                    and not isinstance(_tv, bool) and _m.isfinite(_tv):
                _moment = datetime.fromtimestamp(float(_tv))
            elif isinstance(_tv, str) and _tv.strip():
                _moment = datetime.fromisoformat(
                    _tv.strip().replace('Z', '+00:00'))
            else:
                return False
            _now = datetime.now(_moment.tzinfo) \
                if _moment.tzinfo else datetime.now()
            if (_moment - _now).total_seconds() > 300:
                return False
        except Exception:
            return False
    return True


def _valid_trade_result(item) -> bool:
    """交易结果计数前互核:失败/拒绝/待确认/未知状态与失败标记
    不计 trades_executed;须有成交证据(已执行状态/success真/
    filled_quantity>0),裸 dict/身份字段不冒充已执行。"""
    if item is None or isinstance(item, (str, bytes, bool, int, float,
                                         list, tuple, set)):
        return False
    if isinstance(item, dict) and not item:
        return False
    if not _markers_ok(item):
        return False
    if not _identity_alias_ok(item) \
            or not _direction_alias_ok(
                item, ('side', 'action', 'direction', 'order_side',
                       'signal_type')) \
            or not _price_alias_ok(item):
        return False
    import math as _m

    def _qty_group_ok(_names):
        _vals = _alias_values(item, _names)
        if not _vals:
            return None
        if any(isinstance(_v, bool)
               or not isinstance(_v, (int, float))
               or not _m.isfinite(_v) for _v in _vals):
            return False
        if any(float(_v) != float(_vals[0]) for _v in _vals[1:]):
            return False
        return float(_vals[0])

    _filled_qty = _qty_group_ok(('filled_quantity', 'filled_qty'))
    if _filled_qty is False:
        return False
    _order_qty = _qty_group_ok(('quantity', 'qty', 'volume', 'shares'))
    if _order_qty is False:
        return False
    _canons, _svals = _status_aliases(item)
    if _svals:
        # 全别名互核一致才计已成交(iter218):status=filled 但
        # state=cancelled 冲突不计
        if len(_canons) != 1:
            return False
        _st = next(iter(_canons))
        _executed_canon = {_STATUS_CANON.get(_x, _x)
                           for _x in _TRADE_EXECUTED_STATUSES}
        if _st not in _executed_canon:
            return False
        if _st in ('filled', 'partially_filled'):
            # filled 须量>0:零成交/无量不得计已执行(迭代215)
            _q = _filled_qty if _filled_qty is not None else _order_qty
            return _q is not None and _q > 0
        return True
    _succ, _has_succ = _item_field(item, ('success', 'ok'))
    if _has_succ:
        return True  # _markers_ok 已核 strict 真
    if _filled_qty is not None:
        return _filled_qty > 0
    return False


def _update_metrics(event: BaseEvent) -> None:
    """更新事件指标"""
    lock = _get_lock()
    with lock:
        _sid = getattr(event, 'strategy_id', None)
        if isinstance(_sid, str) and _sid.strip():
            if isinstance(event, StrategyStartedEvent):
                _event_metrics['strategy_starts'] += 1
            if isinstance(event, StrategyStoppedEvent):
                _event_metrics['strategy_stops'] += 1
            if isinstance(event, SignalGeneratedEvent):
                _sigs = getattr(event, 'signals', None)
                if isinstance(_sigs, (list, tuple)):
                    # 逐项校验身份/方向/标记,无效信号不计假计数
                    _event_metrics['signals_generated'] += sum(
                        1 for _x in _sigs if _valid_signal_item(_x))
            _tr = getattr(event, 'trade_result', None)
            if _valid_trade_result(_tr):
                _event_metrics['trades_executed'] += 1
            _em = getattr(event, 'error_message', None)
            if isinstance(_em, str) and _em.strip():
                _event_metrics['errors_occurred'] += 1

def get_event_metrics() -> Dict[str, Any]:
    """获取事件指标的便捷函数"""
    lock = _get_lock()
    with lock:
        return {
            'strategy_starts': _event_metrics['strategy_starts'],
            'strategy_stops': _event_metrics['strategy_stops'],
            'signals_generated': _event_metrics['signals_generated'],
            'trades_executed': _event_metrics['trades_executed'],
            'errors_occurred': _event_metrics['errors_occurred']
        }

def reset_event_metrics() -> None:
    """重置事件指标"""
    global _event_metrics
    lock = _get_lock()
    with lock:
        _event_metrics = {
            'strategy_starts': 0,
            'strategy_stops': 0,
            'signals_generated': 0,
            'trades_executed': 0,
            'errors_occurred': 0
        }

def create_strategy_started_event(
    strategy_id: str,
    strategy_name: str,
    parameters: Dict[str, Any] = None
) -> StrategyStartedEvent:
    """创建策略启动事件"""
    if not isinstance(strategy_id, str) or not strategy_id.strip():
        raise ValueError('strategy_id须非空字符串')
    if parameters is not None and not isinstance(parameters, dict):
        raise ValueError('parameters须dict或None')
    return StrategyStartedEvent(
        strategy_id=strategy_id.strip(),
        strategy_name=strategy_name,
        parameters=copy.deepcopy(parameters) if parameters else {}
    )

def create_strategy_stopped_event(
    strategy_id: str,
    reason: str = "",
    performance: Dict[str, Any] = None
) -> StrategyStoppedEvent:
    """创建策略停止事件"""
    if not isinstance(strategy_id, str) or not strategy_id.strip():
        raise ValueError('strategy_id须非空字符串')
    return StrategyStoppedEvent(
        strategy_id=strategy_id.strip(),
        reason=reason,
        performance=copy.deepcopy(performance)
    )

def create_signal_generated_event(
    strategy_id: str,
    strategy_name: str,
    signals: List[Dict[str, Any]],
    symbol: str = ""
) -> SignalGeneratedEvent:
    """创建信号生成事件"""
    if not isinstance(strategy_id, str) or not strategy_id.strip():
        raise ValueError('strategy_id须非空字符串')
    if not isinstance(signals, (list, tuple)):
        raise ValueError('signals须list/tuple')
    if any(not _valid_signal_item(x) for x in signals):
        raise ValueError('signals含无效/失败标记项拒绝假计数')
    if symbol is not None and str(symbol).strip() != '':
        # 事件标的与每条 signal 身份互核:错票信号不得挂本事件计数
        if not isinstance(symbol, str):
            raise ValueError('symbol须字符串')
        from core.symbol_identity import (
            identity_conflict as _ic_ev,
            is_valid_identity_value as _iiv_ev)
        if not _iiv_ev(symbol):
            raise ValueError(f'symbol身份无效: {symbol!r}')
        for _x in signals:
            _ids = _alias_values(
                _x, ('symbol', 'stock_code', 'code', 'ts_code'))
            if _ic_ev(_ids + [symbol]):
                raise ValueError(
                    'signals标的与事件symbol不一致拒绝串号计数')
    return SignalGeneratedEvent(
        strategy_id=strategy_id.strip(),
        strategy_name=strategy_name,
        signals=copy.deepcopy(list(signals)),
        symbol=symbol
    )

def create_strategy_error_event(
    strategy_id: str,
    error_message: str,
    error: Exception = None,
    stack_trace: str = None
) -> StrategyErrorEvent:
    """创建策略错误事件"""
    if not isinstance(strategy_id, str) or not strategy_id.strip():
        raise ValueError('strategy_id须非空字符串')
    if not isinstance(error_message, str) or not error_message.strip():
        raise ValueError('error_message须非空字符串')
    return StrategyErrorEvent(
        strategy_id=strategy_id.strip(),
        error_message=error_message.strip(),
        error=error,
        stack_trace=stack_trace
    )

def get_strategy_event_types() -> List[EventType]:
    """获取所有策略相关的事件类型"""
    return [
        EventType.STRATEGY_STARTED,
        EventType.STRATEGY_STOPPED,
        EventType.STRATEGY_PAUSED,
        EventType.STRATEGY_RESUMED,
        EventType.STRATEGY_ERROR,
        EventType.SIGNAL_GENERATED,
        EventType.PERFORMANCE_UPDATED,
    ]
