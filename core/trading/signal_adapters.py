from typing import Dict, Any, Optional
from datetime import datetime
from loguru import logger

from core.strategy.base_strategy import StrategySignal
from core.trading_engine import TradingSignal
from core.plugin_types import AssetType
from analysis.pattern_base import SignalType


def convert_strategy_to_trading_signal(
    strategy_signal: StrategySignal,
    symbol: str = "",
    asset_type: AssetType = AssetType.STOCK_A,
) -> TradingSignal:
    """
    将 StrategySignal 转换为 TradingSignal

    StrategySignal (base_strategy.py) 与 TradingSignal (trading_engine.py)
    是两种独立的 dataclass，字段不完全对应。本函数提供桥接转换。

    字段映射：
      - timestamp, signal_type, price, confidence, reason → 直接映射
      - metadata → 直接映射，并将 strategy_signal 独有字段（strategy_name,
        stop_loss, take_profit, position_size）存入 metadata 中

    缺失字段处理（StrategySignal 中不存在的字段）：
      - symbol: 必须由调用方提供，默认为空字符串
      - volume: 默认为 0
      - asset_type: 默认为 AssetType.STOCK_A
    """
    import copy as _copy, math as _m0
    enriched_metadata: Dict[str, Any] = _copy.deepcopy(strategy_signal.metadata) if strategy_signal.metadata else {}
    from core.trading.order_models import INTERNAL_ORDER_METADATA_KEYS as _IK
    for _k in _IK:
        enriched_metadata.pop(_k, None)
    _conf = strategy_signal.confidence
    if isinstance(_conf,bool) or not isinstance(_conf,(int,float)) or not _m0.isfinite(_conf) or not (0 <= _conf <= 1):
        raise ValueError(f"confidence非法拒绝转换: {_conf!r}")
    for _f in ('stop_loss','take_profit'):
        _v = getattr(strategy_signal,_f)
        if _v is not None and (isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m0.isfinite(_v) or _v <= 0):
            raise ValueError(f"{_f}非法拒绝转换: {_v!r}")
    _price = strategy_signal.price
    if isinstance(_price,bool) or not isinstance(_price,(int,float)) or not _m0.isfinite(_price) or _price <= 0:
        raise ValueError(f"price非法拒绝转换: {_price!r}")
    _ts = strategy_signal.timestamp
    from datetime import datetime as _dt, timedelta as _td
    if not isinstance(_ts,_dt) or _ts > _dt.now(_ts.tzinfo) + _td(seconds=60):
        raise ValueError(f"timestamp非法/未来拒绝转换: {_ts!r}")
    _max_age = (enriched_metadata or {}).get('max_signal_age_days', 4)
    if isinstance(_max_age, bool) or not isinstance(_max_age, (int, float)) or not _m0.isfinite(_max_age) or not (0 <= _max_age <= 30):
        raise ValueError(f"max_signal_age_days非法拒绝转换: {_max_age!r}")
    if (_dt.now(_ts.tzinfo) - _ts).total_seconds() > float(_max_age) * 86400:
        raise ValueError(f"信号陈旧拒绝转换: {_ts!r}")
    if not isinstance(strategy_signal.signal_type, SignalType):
        raise ValueError(f"signal_type非法拒绝转换: {strategy_signal.signal_type!r}")
    _at = enriched_metadata.get('asset_type')
    if _at is not None:
        try:
            _at_parsed = _at if isinstance(_at, AssetType) else AssetType(str(_at).lower())
        except Exception:
            raise ValueError(f"metadata asset_type非法拒绝默认STOCK_A: {_at!r}")
        if _at_parsed != asset_type:
            raise ValueError(f"metadata asset_type与显式参数冲突拒绝覆盖: {_at_parsed!r}!={asset_type!r}")
    enriched_metadata["strategy_name"] = strategy_signal.strategy_name
    enriched_metadata["score"] = float(_conf)
    from core.bool_parsing import strict_bool as _sb
    enriched_metadata["confidence_calibrated"] = _sb(getattr(strategy_signal, "confidence_calibrated", False))

    if strategy_signal.stop_loss is not None:
        enriched_metadata["stop_loss"] = strategy_signal.stop_loss
    if strategy_signal.take_profit is not None:
        enriched_metadata["take_profit"] = strategy_signal.take_profit
    if strategy_signal.position_size is not None:
        enriched_metadata["position_size"] = strategy_signal.position_size

    if not symbol:
        if not hasattr(AssetType, 'get_identifier') or not asset_type:
            raise ValueError(
                f"StrategySignal 转 TradingSignal 失败: symbol 为空且 asset_type 未提供有效备选标识。"
                f"策略 '{strategy_signal.strategy_name}' 无法生成有效的交易信号。"
                "请在调用 convert_strategy_to_trading_signal 时传入 symbol 参数。"
            )
        logger.warning(
            f"StrategySignal 转 TradingSignal: symbol 未提供，"
            f"策略 '{strategy_signal.strategy_name}' 的信号将使用 asset_type={asset_type.value} 作为标识。"
            "请在调用 convert_strategy_to_trading_signal 时传入 symbol 参数。"
        )

    symbol = str(symbol).strip()
    if not symbol:
        raise ValueError("StrategySignal 转 TradingSignal 失败: symbol 为空拒绝转换,不以 asset_type 冒充标的")
    _md_code = enriched_metadata.get('stock_code') or enriched_metadata.get('symbol')
    if _md_code and str(_md_code).strip() != symbol:
        raise ValueError(f"metadata标的与显式symbol冲突拒绝转换: {_md_code!r}!={symbol!r}")
    if strategy_signal.signal_type in (SignalType.BUY, SignalType.STRONG_BUY):
        if strategy_signal.stop_loss is not None and strategy_signal.stop_loss >= _price:
            raise ValueError("BUY止损不低于现价拒绝转换(方向错误)")
        if strategy_signal.take_profit is not None and strategy_signal.take_profit <= _price:
            raise ValueError("BUY止盈不高于现价拒绝转换(方向错误)")
    _ps = strategy_signal.position_size
    import math as _m
    if (isinstance(_ps, bool) or not isinstance(_ps, (int, float))
            or not _m.isfinite(_ps) or _ps < 1 or int(_ps) != _ps):
        raise ValueError(f"StrategySignal 转 TradingSignal 失败: position_size 非整数股数拒绝编造100股: {_ps!r}")
    volume = int(_ps)

    reason_parts = [strategy_signal.reason] if strategy_signal.reason else []
    if strategy_signal.stop_loss is not None:
        reason_parts.append(f"止损:{strategy_signal.stop_loss:.2f}")
    if strategy_signal.take_profit is not None:
        reason_parts.append(f"止盈:{strategy_signal.take_profit:.2f}")
    enriched_reason = "; ".join(reason_parts)

    return TradingSignal(
        symbol=symbol,
        signal_type=strategy_signal.signal_type,
        timestamp=strategy_signal.timestamp,
        price=strategy_signal.price,
        volume=volume,
        confidence=strategy_signal.confidence,
        reason=enriched_reason,
        asset_type=asset_type,
        metadata=enriched_metadata,
    )


class SignalToOrderConverter:
    """StrategySignal → OrderRequest 桥接转换器"""

    _SIGNAL_TYPE_MAP = {
        SignalType.BUY: "buy",
        SignalType.SELL: "sell",
        SignalType.STRONG_BUY: "buy",
        SignalType.STRONG_SELL: "sell",
        SignalType.CLOSE_LONG: "sell",
        SignalType.CLOSE_SHORT: "cover",
    }

    @staticmethod
    def convert(signal: StrategySignal, strategy_name: str = ""):
        from core.trading.order_models import OrderRequest, OrderType, OrderCategory

        order_type_str = SignalToOrderConverter._SIGNAL_TYPE_MAP.get(signal.signal_type)
        if order_type_str is None:
            logger.debug(f"SignalToOrderConverter: 跳过非交易信号类型 {signal.signal_type}")
            return None

        try:
            order_type = OrderType(order_type_str)
        except ValueError:
            logger.warning(f"SignalToOrderConverter: 无效的订单类型 {order_type_str}")
            return None

        # 数量不编造:position_size语义未定版,仅接受>=1的整数股数;
        # 比例(<1)/缺失/bool/非有限拒绝转换,不默认100股
        import math as _m
        _ps = signal.position_size
        if (isinstance(_ps, bool) or not isinstance(_ps, (int, float))
                or not _m.isfinite(_ps) or _ps < 1 or int(_ps) != _ps):
            logger.warning(f"SignalToOrderConverter: position_size非整数股数拒绝转换: {_ps!r}")
            return None
        quantity = int(_ps)
        _price = signal.price
        if (isinstance(_price, bool) or not isinstance(_price, (int, float))
                or not _m.isfinite(_price) or _price <= 0):
            logger.warning(f"SignalToOrderConverter: 价格非法拒绝转换: {_price!r}")
            return None

        stock_code = signal.metadata.get('stock_code', signal.metadata.get('symbol', ''))
        if not stock_code:
            stock_code = getattr(signal, 'stock_code', None)
        stock_code = str(stock_code).strip() if stock_code else ''
        if not stock_code:
            logger.warning("SignalToOrderConverter: 无股票代码拒绝转换,不以策略名冒充")
            return None

        _conf = signal.confidence
        if isinstance(_conf,bool) or not isinstance(_conf,(int,float)) or not _m.isfinite(_conf) or not (0 <= _conf <= 1):
            logger.warning(f"SignalToOrderConverter: confidence非法拒绝: {_conf!r}"); return None
        for _f in ('stop_loss','take_profit'):
            _v = getattr(signal,_f)
            if _v is not None and (isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v) or _v <= 0):
                logger.warning(f"SignalToOrderConverter: {_f}非法拒绝: {_v!r}"); return None
        if signal.signal_type in (SignalType.BUY, SignalType.STRONG_BUY):
            if signal.stop_loss is not None and signal.stop_loss >= _price:
                logger.warning("SignalToOrderConverter: BUY止损不低于现价拒绝"); return None
            if signal.take_profit is not None and signal.take_profit <= _price:
                logger.warning("SignalToOrderConverter: BUY止盈不高于现价拒绝"); return None
        _at_raw = (signal.metadata or {}).get('asset_type')
        _asset = AssetType.STOCK_A
        if _at_raw is not None:
            try:
                _asset = _at_raw if isinstance(_at_raw, AssetType) else AssetType(str(_at_raw).lower())
            except Exception:
                logger.warning(f"SignalToOrderConverter: asset_type非法拒绝: {_at_raw!r}"); return None
        _acct = getattr(signal, 'account_id', None) or (signal.metadata or {}).get('account_id')
        if not str(_acct or '').strip():
            logger.warning("SignalToOrderConverter: 无account_id拒绝转换,不落default账户")
            return None
        strategy_id = strategy_name or signal.strategy_name or "default"
        from core.bool_parsing import strict_bool as _sb2
        # 迭代101: 信号新鲜度闸。此前convert不校验timestamp, 行情断更后
        # 几天前的旧信号被当新信号市价发出。未来戳拒绝; 年龄上限默认4天
        # (覆盖周末), metadata.max_signal_age_days可调, 非法值拒绝。
        import datetime as _dt
        _ts = signal.timestamp
        try:
            _ts_dt = _ts if isinstance(_ts, _dt.datetime) else _dt.datetime.fromisoformat(str(_ts))
        except Exception:
            logger.warning(f"SignalToOrderConverter: 信号时间戳不可解析拒绝: {_ts!r}")
            return None
        if _ts_dt.tzinfo is not None:
            _ts_dt = _ts_dt.astimezone().replace(tzinfo=None)
        _max_age = (signal.metadata or {}).get('max_signal_age_days', 4)
        if isinstance(_max_age, bool) or not isinstance(_max_age, (int, float)) or not _m.isfinite(_max_age) or not (0 <= _max_age <= 30):
            logger.warning(f"SignalToOrderConverter: max_signal_age_days非法拒绝: {_max_age!r}")
            return None
        _age_days = (_dt.datetime.now() - _ts_dt).total_seconds() / 86400.0
        if _age_days < -1.0 / 24 or _age_days > float(_max_age):
            logger.warning(f"SignalToOrderConverter: 信号陈旧/未来拒绝 age_days={_age_days:.2f} ts={_ts!r}")
            return None
        # 迭代101: 确定性幂等键。此前剥掉client_order_id且不生成, 自动
        # 下单去重只靠进程内存集合, 重启/集合清空后重复建单报单。
        import hashlib as _hl
        _idem_src = '|'.join([str(strategy_id), _ts_dt.isoformat(), str(stock_code),
                              str(_acct), order_type_str, str(quantity),
                              str(getattr(signal, 'price', None)),
                              str(getattr(signal, 'stop_loss', None)),
                              str(_asset), str((signal.metadata or {}).get('user_id')), str(getattr(signal,'take_profit',None)), str(getattr(signal,'signal_type',getattr(signal,'strength',None)))])  # reason文案不入幂等键,微变不重复建单
        _client_order_id = 'sig-' + _hl.sha256(_idem_src.encode()).hexdigest()[:32]
        return OrderRequest(
            client_order_id=_client_order_id,
            strategy_id=strategy_id,
            asset_type=_asset,
            stock_code=stock_code,
            order_type=order_type,
            order_category=OrderCategory.MARKET,
            order_price=float(signal.price),
            order_quantity=quantity,
            account_id=str(_acct),
            stop_price=signal.stop_loss,
            metadata={**{k: __import__('copy').deepcopy(v) for k, v in (dict(signal.metadata) if signal.metadata else {}).items()
                      if k not in ('reserved_amount','reserved_released','funds_reserved_verified','reserved_settled',
                                   'exchange_order_id','cancel_requested','persist_pending',
                                   'client_order_id','reconciliation_required','account_id','trading_mode','live_mode','is_live')},
                  'score': float(signal.confidence), 'confidence_calibrated': _sb2(getattr(signal, 'confidence_calibrated', False))},
        )