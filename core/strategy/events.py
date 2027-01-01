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
    _sym, _has_sym = _item_field(
        item, ('symbol', 'stock_code', 'code', 'ts_code'))
    if not _has_sym or not isinstance(_sym, str) or not _sym.strip():
        return False
    _dir, _has_dir = _item_field(
        item, ('signal_type', 'type', 'action', 'side', 'direction'))
    _dir_s = str(getattr(_dir, 'value', _dir) or '').strip().lower()
    if not _has_dir or _dir_s not in _SIGNAL_DIRECTIONS:
        return False
    _status, _has_status = _item_field(item, ('status',))
    if _has_status:
        _st = str(getattr(_status, 'value', _status) or '').strip().lower()
        if _st not in ('ok', 'success', 'succeeded', 'generated',
                       'created', 'completed', 'done', 'active'):
            return False
    _price, _has_price = _item_field(item, ('price', 'buy_price'))
    if _has_price:
        import math as _m
        if isinstance(_price, bool) or not isinstance(_price, (int, float)) \
                or not _m.isfinite(_price) or _price < 0 \
                or (_price == 0 and _dir_s not in ('hold', 'neutral')):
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
    _status, _has_status = _item_field(item, ('status', 'state'))
    if _has_status:
        _st = str(getattr(_status, 'value', _status) or '').strip().lower()
        return _st in _TRADE_EXECUTED_STATUSES
    _succ, _has_succ = _item_field(item, ('success', 'ok'))
    if _has_succ:
        return True  # _markers_ok 已核 strict 真
    _fq, _has_fq = _item_field(item, ('filled_quantity', 'filled_qty'))
    if _has_fq:
        import math as _m
        return (not isinstance(_fq, bool)
                and isinstance(_fq, (int, float))
                and _m.isfinite(_fq) and _fq > 0)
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
