"""策略插件共享守卫:信号方向映射/成交校验/FIFO绩效。

HOLD/NEUTRAL 不得映射为平多或 ADJUST 入账;ERROR 等非成交状态
不得更新持仓或计入绩效;NaN/bool 价格数量不得冒充已评估。
"""
import math
from collections import defaultdict, deque


def map_signal_action(signal_type, SignalType, TradeAction):
    if signal_type in (SignalType.BUY, getattr(SignalType, 'STRONG_BUY', None)):
        return TradeAction.OPEN_LONG
    if signal_type in (SignalType.SELL, getattr(SignalType, 'STRONG_SELL', None),
                       getattr(SignalType, 'CLOSE_LONG', None)):
        return TradeAction.CLOSE_LONG
    if signal_type == getattr(SignalType, 'CLOSE_SHORT', None):
        return TradeAction.CLOSE_SHORT
    raise ValueError(f"信号类型不执行拒绝入账: {signal_type!r}")


def _finite_pos(v):
    return not isinstance(v, bool) and isinstance(v, (int, float)) \
        and math.isfinite(float(v)) and float(v) > 0


def validate_filled(trade_result, TradeStatus):
    if getattr(trade_result, 'status', None) not in (
            TradeStatus.FILLED, TradeStatus.PARTIALLY_FILLED, TradeStatus.SIMULATED):
        raise ValueError(f"非成交状态不得更新持仓: {getattr(trade_result,'status',None)!r}")
    if not str(getattr(trade_result, 'symbol', '') or '').strip():
        raise ValueError("成交标的为空拒绝")
    if not _finite_pos(getattr(trade_result, 'quantity', None)):
        raise ValueError(f"成交数量非法: {getattr(trade_result,'quantity',None)!r}")
    if not _finite_pos(getattr(trade_result, 'price', None)):
        raise ValueError(f"成交价格非法: {getattr(trade_result,'price',None)!r}")
    comm = getattr(trade_result, 'commission', 0) or 0
    if isinstance(comm, bool) or not isinstance(comm, (int, float)) \
            or not math.isfinite(float(comm)) or float(comm) < 0:
        raise ValueError(f"佣金非法: {comm!r}")


def fifo_profits(trades, TradeAction, TradeStatus):
    """返回 (profits, meta)。非成交跳过并计数披露;成交行坏数值抛错;
    佣金按量分摊扣除;未平仓量披露 partial。"""
    queues = defaultdict(deque)
    profits = []
    skipped = 0
    for tr in trades:
        if getattr(tr, 'status', None) not in (
                TradeStatus.FILLED, TradeStatus.PARTIALLY_FILLED, TradeStatus.SIMULATED):
            skipped += 1
            continue
        validate_filled(tr, TradeStatus)
        act, sym = tr.action, tr.symbol
        qty, price = float(tr.quantity), float(tr.price)
        comm = float(getattr(tr, 'commission', 0) or 0)
        if act in (TradeAction.OPEN_LONG, TradeAction.OPEN_SHORT):
            queues[(sym, act)].append([qty, price, comm])
        elif act in (TradeAction.CLOSE_LONG, TradeAction.CLOSE_SHORT):
            open_act = TradeAction.OPEN_LONG if act == TradeAction.CLOSE_LONG else TradeAction.OPEN_SHORT
            q = queues[(sym, open_act)]
            remaining = qty
            while remaining > 0 and q:
                lot = q[0]
                take = min(remaining, lot[0])
                gross = (price - lot[1]) * take if act == TradeAction.CLOSE_LONG else (lot[1] - price) * take
                open_comm = lot[2] * take / lot[0] if lot[0] else 0.0
                close_comm = comm * take / qty if qty else 0.0
                profits.append(gross - open_comm - close_comm)
                lot[2] -= open_comm
                lot[0] -= take
                remaining -= take
                if lot[0] <= 0:
                    q.popleft()
            if remaining > 0:
                raise ValueError(f"平仓无对应开仓配对: {sym} 超{remaining}")
        else:
            raise ValueError(f"未知交易动作: {act!r}")
    open_qty = sum(lot[0] for q in queues.values() for lot in q)
    meta = {'open_quantity': open_qty, 'partial': open_qty > 0,
            'skipped_non_filled': skipped}
    return profits, meta


def _as_naive_dt(value):
    """datetime/date/ISO字符串 -> naive datetime;坏值/NaT返 None。"""
    from datetime import datetime, date, time as _time
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        if value != value:  # NaT
            return None
        return value.astimezone().replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, date):
        return datetime.combine(value, _time.min)
    if isinstance(value, str) and value.strip():
        try:
            _v = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
        except ValueError:
            return None
        return _v.astimezone().replace(tzinfo=None) if _v.tzinfo else _v
    return None


def validate_trade_inputs(signal, context):
    """execute_trade 统一守卫:身份互核+时间窗/未来复检+资金佣金。

    signal.symbol 须与 context.symbol symbols_match(UNKNOWN 拒绝);
    signal.timestamp 须在 [start_date, end_date] 窗内且不未来(篡改
    未来戳绕窗拒绝);initial_capital 有限正数、commission_rate
    有限非 bool 且 [0,1)(负佣金倒贴拒绝)。返 (capital, rate)。"""
    from datetime import datetime, timedelta
    _sig_sym = str(getattr(signal, 'symbol', '') or '').strip()
    _ctx_sym = str(getattr(context, 'symbol', '') or '').strip()
    if not _sig_sym or not _ctx_sym or _sig_sym.upper() == 'UNKNOWN' \
            or _ctx_sym.upper() == 'UNKNOWN':
        raise ValueError(f"信号/上下文标的未知拒绝: {_sig_sym!r} vs {_ctx_sym!r}")
    from core.symbol_identity import symbols_match
    if not symbols_match(_sig_sym, _ctx_sym):
        raise ValueError(f"信号标的与上下文不一致拒绝串号: {_sig_sym!r} vs {_ctx_sym!r}")
    _ts = _as_naive_dt(getattr(signal, 'timestamp', None))
    if _ts is None:
        raise ValueError(f"信号时间戳非法拒绝: {getattr(signal, 'timestamp', None)!r}")
    if _ts > datetime.now() + timedelta(seconds=300):
        raise ValueError(f"信号时间戳未来拒绝: {_ts}")
    _start = _as_naive_dt(getattr(context, 'start_date', None))
    _end = _as_naive_dt(getattr(context, 'end_date', None))
    if getattr(context, 'start_date', None) is not None and _start is None:
        raise ValueError("context.start_date 非法拒绝")
    if getattr(context, 'end_date', None) is not None and _end is None:
        raise ValueError("context.end_date 非法拒绝")
    if _start is not None and _ts < _start:
        raise ValueError(f"信号时间 {_ts} 早于窗口 {_start} 拒绝")
    if _end is not None:
        _end_excl = _end + timedelta(days=1) if (_end.hour, _end.minute,
                    _end.second, _end.microsecond) == (0, 0, 0, 0) else _end
        if _ts > _end_excl or (_end_excl != _end and _ts >= _end_excl):
            raise ValueError(f"信号时间 {_ts} 晚于窗口 {_end} 拒绝")
    if not _finite_pos(getattr(signal, 'price', None)):
        raise ValueError(f"信号价格非法: {getattr(signal, 'price', None)!r}")
    _cap = getattr(context, 'initial_capital', None)
    _rate = getattr(context, 'commission_rate', None)
    if not _finite_pos(_cap):
        raise ValueError(f"initial_capital 须有限正数: {_cap!r}")
    if isinstance(_rate, bool) or not isinstance(_rate, (int, float)) \
            or not math.isfinite(float(_rate)) or not (0 <= float(_rate) < 1):
        raise ValueError(f"commission_rate 须[0,1)有限非bool: {_rate!r}")
    return float(_cap), float(_rate)


def validate_quantity_total(quantity, price, capital):
    """显式数量总额(price*qty)不得超资金。"""
    if isinstance(quantity, bool) or not isinstance(quantity, (int, float)) \
            or not math.isfinite(float(quantity)) or float(quantity) <= 0:
        raise ValueError(f"数量非法: {quantity!r}")
    if float(quantity) * float(price) > float(capital) * (1 + 1e-9):
        raise ValueError(
            f"数量总额超资金: {quantity}x{price} > {capital}")
