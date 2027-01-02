#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
策略适配器 - 完整实现

将20字段标准策略完整适配到IStrategyPlugin接口

作者：FactorWeave-Quant Team
版本：V2.0.4
日期：2025-10-12
"""

# 首先设置路径，确保正确的模块解析
import sys
from pathlib import Path

# 添加项目根目录到Python路径
project_root = Path(__file__).parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

# 不把 core/ examples/ 塞进 sys.path:core/gui 会遮蔽顶层 gui 包,
# 致后续 gui.* 导入全灭;本模块导入均为全限定名,只需项目根。

# 现在导入其他模块
from loguru import logger
from typing import Dict, Any, List, Tuple
from datetime import datetime
import pandas as pd
import uuid

from examples.strategies.vwap_mean_reversion_strategy import VWAPMeanReversionStrategy as OriginalVWAPStrategy
from examples.strategies.adj_price_momentum_strategy import AdjPriceMomentumStrategy as OriginalAdjMomentum
from core.strategy_extensions import (
    IStrategyPlugin, StrategyInfo, ParameterDef,
    StrategyContext, StandardMarketData,
    Signal, TradeResult, Position, TradingPerformanceMetrics,
    StrategyType, AssetType, TimeFrame, RiskLevel,
    SignalType, TradeAction, TradeStatus
)

# 导入现有策略框架

# 导入新的20字段标准策略


# 绩效口径: 胜率按已实现盈亏, 完整回测走统一引擎。
import math as _math
import copy as _copy

def _signal_action(signal):
    if signal.signal_type in (SignalType.BUY, getattr(SignalType, 'STRONG_BUY', None)):
        return TradeAction.OPEN_LONG
    if signal.signal_type in (SignalType.SELL, getattr(SignalType, 'STRONG_SELL', None), getattr(SignalType, 'CLOSE_LONG', None)):
        return TradeAction.CLOSE_LONG
    return None


def _time_identity_ok(df, symbol):
    """时序/身份门: index单调、无NaT、末根不未来(统一未来门>now+5min);
    身份列存在须与 symbol 经 symbols_match 互核(裸码/带后缀可等价,
    市场冲突拒绝);时间列存在须与 index 逐行互核,冲突拒绝——
    不得被后续 df['datetime']=df.index 覆盖掩盖。
    历史回测不设年龄上限,陈旧由信号新鲜门在下单侧把关。"""
    try:
        import pandas as _pd
        from core.symbol_identity import symbols_match as _sm
        # 重复列名:身份/时间/价/量列重复无法分辨哪列为准,整批拒绝
        _cols = df.columns
        if _cols.has_duplicates:
            _dup = {c for c in _cols[_cols.duplicated()]}
            if _dup & {'symbol', 'code', 'stock_code', 'ts_code',
                       'datetime', 'timestamp', 'time', 'trade_date', 'date',
                       'open', 'high', 'low', 'close', 'volume', 'amount'}:
                return False
        idx=_pd.to_datetime(df.index, errors='coerce')
        if len(idx)==0 or idx.isna().any() or not idx.is_monotonic_increasing or idx.duplicated().any():
            return False
        from core.future_gate import axis_has_future as _ahf_vw
        if _ahf_vw(idx):
            return False
        # 时间列逐行互核
        def _naive(_x):
            return _x.tz_convert('UTC').tz_localize(None) if getattr(_x, 'tz', None) is not None else _x
        _idx_n = _naive(idx)
        for c in ('datetime', 'timestamp', 'time', 'trade_date', 'date'):
            if c not in df.columns:
                continue
            _raw = list(df[c])
            if any(v is None or (isinstance(v, float) and v != v)
                   or (isinstance(v, str) and not v.strip()) for v in _raw):
                return False
            _parsed = _pd.to_datetime(df[c], errors='coerce')
            if len(_parsed) != len(idx) or _parsed.isna().any():
                return False
            _parsed_n = _naive(_parsed)
            if c in ('trade_date', 'date'):
                if not (_parsed_n.normalize() == _idx_n.normalize()).all():
                    return False
            elif c == 'time' and all(
                    isinstance(v, str) and len(v.strip()) <= 8 and ':' in v
                    for v in _raw):
                # 纯时分秒列只核时分秒
                if [t.time() for t in _parsed_n] != [t.time() for t in _idx_n]:
                    return False
            elif not (_parsed_n == _idx_n).all():
                return False
        for c in ('symbol','code','stock_code','ts_code'):
            if c in df.columns:
                _raw=list(df[c])
                if any(v is None or (isinstance(v,float) and v!=v) or not str(v).strip() or str(v).strip().lower() in ('nan','none','<na>') for v in _raw):
                    return False
                if not _raw or not all(_sm(v, symbol) for v in _raw):
                    return False  # 身份列全空/错票/市场冲突不放行
                # 身份列内部亦须两两一致(裸码与带后缀同票可,双市场不可)
                if not all(_sm(_raw[0], v) for v in _raw[1:]):
                    return False
        return True
    except Exception:
        return False

def _context_symbol_ok(plugin, market_data, context, df):
    """三方 symbol 互核:context.symbol / market_data.symbol / 表内身份列
    (及已初始化的 plugin.context、df.attrs symbol、market_data.datetime
    时间列与 index)。context 为 None 时兼容旧直调(无上下文可核),
    但只要任一上下文存在就必须与 market_data 同票。"""
    try:
        from core.symbol_identity import symbols_match as _sm
        _md_sym = getattr(market_data, 'symbol', None)
        if not isinstance(_md_sym, str) or not _md_sym.strip():
            return False
        for _ctx in (context, getattr(plugin, 'context', None)):
            if _ctx is None:
                continue
            _cs = getattr(_ctx, 'symbol', None)
            if _cs is not None and not _sm(_cs, _md_sym):
                return False
            if _cs is None and _ctx is context and context is not None:
                return False
        _attrs_sym = (getattr(df, 'attrs', {}) or {}).get('symbol')
        if _attrs_sym is not None and not _sm(_attrs_sym, _md_sym):
            return False
        # market_data.datetime 时间列与 df index 逐行互核
        _dt = getattr(market_data, 'datetime', None)
        if _dt is not None:
            import pandas as _pd
            _vals = list(_dt) if not isinstance(_dt, (str, bytes)) else [_dt]
            if len(_vals) != len(df):
                return False
            _parsed = _pd.to_datetime(_vals, errors='coerce')
            _idx = _pd.to_datetime(df.index, errors='coerce')
            if _parsed.isna().any() or _idx.isna().any():
                return False
            def _naive(_x):
                return _x.tz_convert('UTC').tz_localize(None) if getattr(_x, 'tz', None) is not None else _x
            if not (_naive(_parsed) == _naive(_idx)).all():
                return False
        return _time_identity_ok(df, _md_sym)
    except Exception:
        return False

def _valid_trade_inputs(signal, context):
    # volume 须非 bool 正整数(篡改 0.5 股拒绝模拟成交)
    if isinstance(signal.volume, bool) or not isinstance(signal.volume, int) \
            or signal.volume <= 0:
        return False
    for v in (signal.price, context.commission_rate, context.slippage):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not _math.isfinite(v):
            return False
    return signal.price > 0 and 0 <= context.commission_rate <= 0.1 and 0 <= context.slippage <= 0.1


def _execute_guard(plugin, signal, context):
    """execute_trade 复验:须已 initialize、context 合法且与
    初始化 context 及 signal 三方同票;未初始化/错票拒绝成交。"""
    _init_ctx = getattr(plugin, 'context', None)
    if _init_ctx is None or not _valid_context(_init_ctx):
        return "策略未初始化拒绝模拟成交"
    if context is None or not _valid_context(context):
        return "执行上下文非法拒绝模拟成交"
    from core.symbol_identity import symbols_match as _sm
    if not _sm(signal.symbol, context.symbol) \
            or not _sm(signal.symbol, _init_ctx.symbol) \
            or not _sm(context.symbol, _init_ctx.symbol):
        return "信号/上下文/初始化标的不一致拒绝模拟成交"
    return None


def _require_perf_context(context):
    if context is None:
        raise ValueError("calculate_performance context 不得为 None(未评估)")
    _sd, _ed = getattr(context, 'start_date', None), getattr(context, 'end_date', None)
    if not isinstance(_sd, datetime) or not isinstance(_ed, datetime) or _sd > _ed:
        raise ValueError("calculate_performance context 日期非法(未评估)")

def _signal_fresh_ok(signal):
    """下单侧信号新鲜门(与 signal_adapters 同口径):symbol 非空字符串、
    timestamp 为 datetime、不未来(>60s)、年龄上限默认 4 天
    (metadata.max_signal_age_days 可调 0..30,非法值拒绝)。
    篡改/陈旧/未来/空标的信号不得 SIMULATED 成交。"""
    try:
        _sym = getattr(signal, 'symbol', None)
        if not isinstance(_sym, str) or not _sym.strip() or _sym.strip().lower() in ('nan','none','<na>'):
            return False
        from datetime import datetime as _dt, timedelta as _td
        _ts = getattr(signal, 'timestamp', None)
        if not isinstance(_ts, _dt):
            return False
        _md = getattr(signal, 'metadata', None) or {}
        if not isinstance(_md, dict):
            return False
        _max_age = _md.get('max_signal_age_days', 4)
        if isinstance(_max_age, bool) or not isinstance(_max_age, (int, float)) \
                or not _math.isfinite(_max_age) or not (0 <= _max_age <= 30):
            return False
        _now = _dt.now(_ts.tzinfo) if _ts.tzinfo is not None else _dt.now()
        if _ts > _now + _td(seconds=60):
            return False
        return (_now - _ts).total_seconds() <= float(_max_age) * 86400
    except Exception:
        return False

def _valid_context(context):
    """initialize 上下文门:None/空字段/非法值不得返 True 假成功。"""
    try:
        if context is None:
            return False
        _sym = getattr(context, 'symbol', None)
        if not isinstance(_sym, str) or not _sym.strip():
            return False
        _tf = getattr(context, 'timeframe', None)
        if not (isinstance(_tf, TimeFrame) or (isinstance(_tf, str) and _tf.strip())):
            return False
        _sd, _ed = getattr(context, 'start_date', None), getattr(context, 'end_date', None)
        if not isinstance(_sd, datetime) or not isinstance(_ed, datetime) or _sd > _ed:
            return False
        _cap = getattr(context, 'initial_capital', None)
        if isinstance(_cap, bool) or not isinstance(_cap, (int, float)) or not _math.isfinite(_cap) or _cap <= 0:
            return False
        for _f in ('commission_rate', 'slippage'):
            _v = getattr(context, _f, None)
            if isinstance(_v, bool) or not isinstance(_v, (int, float)) or not _math.isfinite(_v) or not (0 <= _v <= 0.1):
                return False
        _md = getattr(context, 'metadata', None)
        if _md is not None and not isinstance(_md, dict):
            return False
        return True
    except Exception:
        return False

def _rejected(signal, action, msg):
    return TradeResult(trade_id=str(uuid.uuid4()), symbol=signal.symbol,
                       action=action or TradeAction.ADJUST, quantity=0,
                       price=signal.price if isinstance(signal.price,(int,float)) and _math.isfinite(signal.price) else 0,
                       timestamp=signal.timestamp, commission=0,
                       status=TradeStatus.REJECTED, error_message=msg)


def _pos_key(symbol):
    """持仓 canonical 键(iter224a):600000/600000.SH/SH600000
    同键(A股裸码补市场),别名不再分裂成两仓。无效返回 None。"""
    try:
        from core.symbol_identity import canonical_key as _ck, \
            a_share_market_code as _amc
        _k = _ck(symbol)
        if _k is None:
            return None
        if '.' not in _k:
            _mkt, _code = _amc(symbol)
            if _mkt:
                return f'{_code}.{_mkt}'
        return _k
    except Exception:
        return None


def _get_position(plugin, symbol):
    """按 canonical 键查持仓,兼容旧 raw 键存量;返回(key, pos)。"""
    _positions = getattr(plugin, 'positions', None) or {}
    _key = _pos_key(symbol)
    if _key is not None and _key in _positions:
        return _key, _positions[_key]
    if symbol in _positions:
        return symbol, _positions[symbol]
    from core.symbol_identity import symbols_match as _sm
    for _k, _v in _positions.items():
        if _sm(_k, symbol):
            return _k, _v
    return _key, None


def _pending_amount(plugin, symbol):
    _ps = getattr(plugin, '_pending_sell', None) or {}
    _key = _pos_key(symbol)
    if _key is not None and _key in _ps:
        return _ps[_key]
    return _ps.get(symbol, 0)


def _apply_position(plugin, trade_result):
    if trade_result.status not in (TradeStatus.FILLED, TradeStatus.PARTIALLY_FILLED, TradeStatus.SIMULATED):
        raise ValueError(f"非成交状态不得更新持仓: {trade_result.status}")
    # iter224a:quantity 正整数(小数股 0.5 曾直调落账)、timestamp
    # 未来/陈旧门(未来成交曾落账;陈旧上限2年防历史重放误杀,
    # 另有同标的时间单调门在下方)。
    _qty = trade_result.quantity
    if isinstance(_qty, bool) or not isinstance(_qty, (int, float)) \
            or not _math.isfinite(_qty) or _qty <= 0 \
            or float(_qty) != int(float(_qty)):
        raise ValueError(f"成交数量须正整数: {_qty!r}")
    if isinstance(trade_result.price, bool) \
            or not isinstance(trade_result.price, (int, float)) \
            or not _math.isfinite(trade_result.price) \
            or trade_result.price <= 0:
        raise ValueError("成交价格非法")
    from datetime import datetime as _dt, timedelta as _td
    _ts = getattr(trade_result, 'timestamp', None)
    if not isinstance(_ts, _dt):
        raise ValueError(f"成交timestamp须datetime: {_ts!r}")
    _now = _dt.now(_ts.tzinfo) if _ts.tzinfo is not None else _dt.now()
    if _ts > _now + _td(minutes=5):
        raise ValueError("成交timestamp未来拒绝落账")
    if _now - _ts > _td(days=730):
        raise ValueError("成交timestamp陈旧(>2年)拒绝落账")
    _applied = getattr(plugin, '_applied_trade_ids', None)
    if not isinstance(_applied, dict):
        from collections import OrderedDict as _OD
        _applied = plugin._applied_trade_ids = _OD(
            (t, True) for t in (_applied or []))
    _comm0 = getattr(trade_result, 'commission', 0)
    if _comm0 is None: _comm0 = 0
    if isinstance(_comm0, bool) or not isinstance(_comm0, (int, float)) or not _math.isfinite(_comm0) or _comm0 < 0:
        raise ValueError("commission须有限非负,拒绝负佣金造假盈亏")
    if trade_result.trade_id in _applied:
        raise ValueError("trade_id重复,拒绝重复更新持仓")
    symbol = trade_result.symbol
    from core.symbol_identity import is_valid_identity_value as _iviv
    if not _iviv(symbol):
        raise ValueError(f"成交标的非法,拒绝建仓: {symbol!r}")
    # 先校验再建仓:失败平仓先建零持仓会毒化后续卖出信号(volume=0)
    if trade_result.action not in (TradeAction.OPEN_LONG, TradeAction.CLOSE_LONG):
        raise ValueError(f"不支持的持仓动作: {trade_result.action}")
    _pos_key_val, position = _get_position(plugin, symbol)
    if _pos_key_val is None:
        raise ValueError(f"成交标的身份无效: {symbol!r}")
    if position is not None:
        _last_ts = getattr(position, 'timestamp', None)
        if isinstance(_last_ts, _dt):
            _cmp_ts = _ts
            if (_last_ts.tzinfo is None) != (_cmp_ts.tzinfo is None):
                _cmp_ts = _cmp_ts.replace(tzinfo=None)
                _last_cmp = _last_ts.replace(tzinfo=None)
            else:
                _last_cmp = _last_ts
            if _cmp_ts < _last_cmp:
                raise ValueError("成交timestamp早于持仓末笔,乱序拒绝落账")
    if trade_result.action == TradeAction.CLOSE_LONG and (
            position is None or trade_result.quantity > position.quantity):
        raise ValueError("卖出数量超过持仓,拒绝超卖")
    if position is None:
        position = Position(symbol=symbol, quantity=0, avg_price=0,
                            current_price=trade_result.price, market_value=0,
                            unrealized_pnl=0, realized_pnl=0,
                            timestamp=trade_result.timestamp)
        plugin.positions[_pos_key_val] = position
    if trade_result.action == TradeAction.OPEN_LONG:
        total_cost = position.avg_price * position.quantity + trade_result.price * trade_result.quantity
        total_quantity = position.quantity + trade_result.quantity
        position.avg_price = total_cost / total_quantity if total_quantity > 0 else 0
        position.quantity = total_quantity
    elif trade_result.action == TradeAction.CLOSE_LONG:
        if trade_result.quantity > position.quantity:
            raise ValueError("卖出数量超过持仓,拒绝超卖")
        position.realized_pnl += (trade_result.price - position.avg_price) * trade_result.quantity
        position.quantity -= trade_result.quantity
        if position.quantity == 0:
            position.avg_price = 0
    else:
        raise ValueError(f"不支持的持仓动作: {trade_result.action}")
    if position.quantity == 0:
        _hs=getattr(plugin,'_hold_state',None)
        if isinstance(_hs,dict):
            _hs.pop(_pos_key_val,None); _hs.pop(symbol,None)
    position.current_price = trade_result.price
    position.market_value = position.quantity * position.current_price
    position.unrealized_pnl = (position.current_price - position.avg_price) * position.quantity
    position.timestamp = trade_result.timestamp
    _applied[trade_result.trade_id] = True
    if trade_result.action == TradeAction.CLOSE_LONG:
        _ps=getattr(plugin,'_pending_sell',None)
        if isinstance(_ps,dict):
            for _pk in (_pos_key_val, symbol):
                if _pk in _ps:
                    _ps[_pk]=max(0,_ps[_pk]-trade_result.quantity)
                    if _ps[_pk]==0: _ps.pop(_pk,None)
    while len(_applied) > 100000:
        _applied.popitem(last=False)
    plugin._applied_commission_total = getattr(plugin, '_applied_commission_total', 0.0) + float(_comm0)
    return _copy.deepcopy(position)

class AdjMomentumPlugin(IStrategyPlugin):
    """复权价格动量策略插件 - ✅ 完整实现（推荐使用）"""

    def __init__(self):
        """初始化策略插件"""
        self.original_strategy = OriginalAdjMomentum()
        self.context = None
        self.positions = {}  # symbol -> Position
        self.trades = []  # 交易记录
        self.last_signal_error = None
        logger.info("初始化复权价格动量策略插件")

    @property
    def plugin_info(self) -> Dict[str, Any]:
        """获取插件基本信息"""
        return {
            'plugin_id': 'adj_momentum_v2',
            'plugin_name': '复权价格动量策略',
            'plugin_version': '2.0.4',
            'plugin_author': 'FactorWeave-Quant Team',
            'plugin_type': 'strategy',
            'framework': '20-field-standard',
            'capabilities': ['backtest', 'simulated_trading'],
            'dependencies': []
        }

    def get_strategy_info(self) -> StrategyInfo:
        """获取策略信息"""
        return StrategyInfo(
            name="adj_momentum_v2",
            display_name="复权价格动量策略",
            description="使用复权价格计算真实动量，选择动量最强的股票。基于20字段标准K线数据。",
            version="2.0.4",
            author="FactorWeave-Quant Team",
            strategy_type=StrategyType.TREND_FOLLOWING,
            parameters=[
                ParameterDef(
                    name="lookback_period",
                    type=int,
                    default_value=20,
                    description="动量回溯周期（天）",
                    min_value=5,
                    max_value=100,
                    required=True
                )
            ],
            supported_assets=[AssetType.STOCK_A],
            time_frames=[TimeFrame.DAILY],
            risk_level=RiskLevel.MEDIUM,
            tags=['momentum', 'trend', 'adjusted_price', '20-field']
        )

    def initialize_strategy(self, context: StrategyContext, parameters: Dict[str, Any]) -> bool:
        """初始化策略"""
        if getattr(self, '_disposed', False):
            logger.error("插件已cleanup拒绝复活初始化")
            return False
        if getattr(self, 'positions', None) or getattr(self, 'trades', None) or getattr(self, '_applied_trade_ids', None):
            logger.error("活跃期re-init拒绝清仓清账(trade_id墓碑保留)")
            return False
        if not _valid_context(context):
            logger.error("策略上下文为空/字段非法拒绝初始化假成功")
            return False
        try:
            if not isinstance(parameters, dict) or set(parameters)-{'lookback_period'}:
                logger.error(f"未知参数拒绝假应用(top_n单标的无截面语义已下线): {parameters!r}"); return False
            lookback_period = parameters.get('lookback_period', 20)
            top_n = 10
            if (isinstance(lookback_period,bool) or not isinstance(lookback_period,int) or not (1<=lookback_period<=250)
                    or isinstance(top_n,bool) or not isinstance(top_n,int) or not (1<=top_n<=50)):
                logger.error(f"参数非法拒绝初始化: lookback={lookback_period!r} top_n={top_n!r}")
                return False
            self.original_strategy.set_parameters(
                lookback_period=lookback_period, top_n=top_n)
            self.context = context
            self.positions = {}; self.trades = []
            from collections import OrderedDict as _OD; self._applied_trade_ids = _OD(); self._applied_commission_total = 0.0; self._disposed = False

            logger.info(f"策略初始化成功: lookback_period={lookback_period}, top_n={top_n}")
            return True

        except Exception as e:
            logger.error(f"策略初始化失败: {e}")
            return False

    def generate_signals(self, market_data: StandardMarketData, context: StrategyContext) -> List[Signal]:
        """生成交易信号"""
        if getattr(self, '_disposed', False):
            self.last_signal_error = 'disposed'
            return []
        self.last_signal_error = None
        try:
            # 转换为DataFrame
            df = market_data.to_dataframe()
            if not _context_symbol_ok(self, market_data, context, df):
                self.last_signal_error='symbol_context_mismatch_or_time_identity_invalid'; return []

            # 无复权价不假设adj=close(除权跳空污染动量),fail-closed
            if 'adj_close' not in df.columns or df['adj_close'].isnull().all():
                self.last_signal_error = 'missing_adj_close'
                logger.warning(f"缺adj_close,不发信号: {market_data.symbol}")
                return []

            # 添加必需字段
            df['symbol'] = market_data.symbol
            df['datetime'] = df.index

            # 验证数据
            if not self.original_strategy.validate_data(df):
                self.last_signal_error = 'validate_data_failed'
                logger.warning(f"数据验证失败: {market_data.symbol}")
                return []

            # 计算动量
            momentum = self.original_strategy.calculate_momentum(df)

            if momentum.empty or len(momentum) == 0:
                self.last_signal_error = 'momentum_empty'
                logger.warning(f"动量计算失败: {market_data.symbol}")
                return []

            # 同bar防护:上一根已收盘动量生成信号,最新根价格执行(同VWAP)
            if len(momentum) < 2:
                self.last_signal_error = 'insufficient_bars'; return []
            latest_momentum = momentum.iloc[-2]
            latest_price = df['close'].iloc[-1]
            latest_time = df.index[-1]
            import math as _math
            if not (_math.isfinite(float(latest_momentum)) and _math.isfinite(float(latest_price)) and float(latest_price) > 0):
                self.last_signal_error = 'non_finite_momentum_or_price'
                logger.warning(f"动量/价格非有限,不发信号: {market_data.symbol}")
                return []

            signals = []

            # 生成买入信号（正动量）
            if latest_momentum > 0.05:  # 动量>5%
                signal = Signal(
                    symbol=market_data.symbol,
                    signal_type=SignalType.BUY,
                    strength=min(latest_momentum, 1.0),
                    timestamp=latest_time,
                    price=latest_price,
                    volume=100,
                    reason=f"正动量: {latest_momentum:.2%}",
                    score=min(abs(latest_momentum), 1.0)
                )
                signals.append(signal)
                logger.info(f"生成买入信号: {market_data.symbol}, 动量={latest_momentum:.2%}")

            # 生成卖出信号（负动量）
            elif latest_momentum < -0.05:  # 动量<-5%
                # 检查是否有持仓
                _sell_pos = _get_position(self, market_data.symbol)[1]
                if _sell_pos is not None and getattr(_sell_pos,'quantity',0) > 0:
                    signal = Signal(
                        symbol=market_data.symbol,
                        signal_type=SignalType.SELL,
                        strength=min(abs(latest_momentum), 1.0),
                        timestamp=latest_time,
                        price=latest_price,
                        volume=_sell_pos.quantity,
                        reason=f"负动量: {latest_momentum:.2%}",
                        score=min(abs(latest_momentum), 1.0)
                    )
                    signals.append(signal)
                    logger.info(f"生成卖出信号: {market_data.symbol}, 动量={latest_momentum:.2%}")

            return signals

        except Exception as e:
            self.last_signal_error = str(e)
            logger.error(f"生成信号失败: {e}")
            import traceback
            logger.error(traceback.format_exc())
            return []

    def execute_trade(self, signal: Signal, context: StrategyContext) -> TradeResult:
        """执行交易"""
        _action = _signal_action(signal)
        try:
            if _action is None:
                return _rejected(signal, None, f"信号类型不执行: {signal.signal_type}")
            if getattr(self, '_disposed', False):
                return _rejected(signal, _action, "插件已cleanup拒绝复活")
            _guard_err = _execute_guard(self, signal, context)
            if _guard_err:
                return _rejected(signal, _action, _guard_err)
            if not _signal_fresh_ok(signal):
                return _rejected(signal, _action, "信号标的为空/时间戳未来或陈旧,拒绝模拟成交")
            if not _valid_trade_inputs(signal, context):
                return _rejected(signal, _action, "价格/数量/费率/滑点非法")
            if _action == TradeAction.CLOSE_LONG:
                _pos = _get_position(self, signal.symbol)[1]
                _pend = _pending_amount(self, signal.symbol)
                if _pos is None or signal.volume > _pos.quantity - _pend:
                    return _rejected(signal, _action, "卖出超过持仓(含已执行未落账预留)拒绝模拟成交")
            if _action == TradeAction.OPEN_LONG:
                _cap = getattr(context, 'initial_capital', None)
                if _cap is not None and (isinstance(_cap,bool) or not isinstance(_cap,(int,float)) or not _math.isfinite(_cap) or _cap <= 0):
                    return _rejected(signal, _action, "初始资金非法(NaN/非正)拒绝模拟成交")
                if _cap is not None:
                    _committed = 0.0
                    for _t in getattr(self, 'trades', []):
                        if getattr(_t, 'status', None) == TradeStatus.SIMULATED:
                            _amt = _t.price * _t.quantity + (_t.commission or 0)
                            _committed += _amt if _t.action == TradeAction.OPEN_LONG else -_amt
                    _new_cost = signal.price * (1 + context.slippage) * signal.volume * (1 + context.commission_rate)
                    if _committed + _new_cost > _cap:
                        return _rejected(signal, _action, "累计占用超过初始资金拒绝模拟成交")
            trade_id = str(uuid.uuid4())
            commission = signal.price * signal.volume * context.commission_rate
            slippage = signal.price * context.slippage
            actual_price = signal.price + slippage if _action == TradeAction.OPEN_LONG else signal.price - slippage
            if actual_price <= 0:
                return _rejected(signal, _action, "滑点后价格非正")

            trade_result = TradeResult(
                trade_id=trade_id,
                symbol=signal.symbol,
                action=_action,
                quantity=signal.volume,
                price=actual_price,
                timestamp=signal.timestamp,
                commission=commission,
                status=TradeStatus.SIMULATED
            )

            import copy as _copy
            self.trades.append(_copy.deepcopy(trade_result))
            if _action == TradeAction.CLOSE_LONG:
                _ps=getattr(self,'_pending_sell',None)
                if not isinstance(_ps,dict): _ps=self._pending_sell={}
                _pk=_pos_key(signal.symbol) or signal.symbol
                _ps[_pk]=_ps.get(_pk,0)+signal.volume
            logger.info(f"交易执行: {trade_result}")

            return trade_result

        except Exception as e:
            logger.error(f"交易执行失败: {e}")
            return _rejected(signal, _action, str(e))

    def update_position(self, trade_result: TradeResult, context: StrategyContext) -> Position:
        """更新持仓:失败抛错,不返旧持仓冒充成功"""
        if getattr(self, '_disposed', False):
            raise RuntimeError('策略已cleanup,拒绝重建持仓复活')
        return _apply_position(self, trade_result)

    def calculate_performance(self, context: StrategyContext) -> TradingPerformanceMetrics:
        """计算策略性能"""
        _require_perf_context(context)
        try:
            if getattr(self,'_disposed',False):
                return TradingPerformanceMetrics(total_return=None,annual_return=None,sharpe_ratio=None,max_drawdown=None,win_rate=None,profit_factor=None,total_trades=getattr(self,'_disposed_trade_count',0),winning_trades=0,losing_trades=0,avg_win=None,avg_loss=None,start_date=context.start_date,end_date=context.end_date)
            if not self.trades and not self.positions and not getattr(self,'_applied_commission_total',0):
                return TradingPerformanceMetrics(
                    total_return=0.0,
                    annual_return=0.0,
                    sharpe_ratio=None,
                    max_drawdown=None,
                    win_rate=None,
                    profit_factor=None,
                    total_trades=0,
                    winning_trades=0,
                    losing_trades=0,
                    avg_win=None,
                    avg_loss=None,
                    start_date=context.start_date,
                    end_date=context.end_date
                )

            # 计算总收益
            total_pnl = sum(pos.realized_pnl + pos.unrealized_pnl for pos in self.positions.values()) - getattr(self, '_applied_commission_total', 0.0)
            _cap = context.initial_capital
            if isinstance(_cap,bool) or not isinstance(_cap,(int,float)) or not _math.isfinite(_cap) or _cap <= 0:
                raise ValueError(f"initial_capital非法: {_cap!r}")
            total_return = total_pnl / _cap

            # 计算年化收益
            days = (context.end_date - context.start_date).days
            annual_return = ((1 + total_return) ** (365 / days) - 1) if days > 0 and total_return == total_return and total_return > -1 else None  # 爆仓/NaN年化未评估不掩盖

            # 胜率按已实现盈亏持仓计 (买入即胜是假胜率, 已删)
            _realized = [pos.realized_pnl for pos in self.positions.values()
                         if pos.realized_pnl != 0]
            winning_pnls = [x for x in _realized if x > 0]
            losing_pnls = [x for x in _realized if x < 0]
            winning_trades = len(winning_pnls)
            losing_trades = len(losing_pnls)
            _closed = winning_trades + losing_trades
            win_rate = winning_trades / _closed if _closed else None

            avg_win = sum(winning_pnls) / len(winning_pnls) if winning_pnls else None
            avg_loss = sum(losing_pnls) / len(losing_pnls) if losing_pnls else None

            # 盈亏比
            profit_factor = (sum(winning_pnls) / abs(sum(losing_pnls))) if winning_pnls and losing_pnls else None

            metrics = TradingPerformanceMetrics(
                total_return=total_return,
                annual_return=annual_return,
                sharpe_ratio=self._calculate_sharpe_ratio(),
                max_drawdown=self._calculate_max_drawdown(),
                win_rate=win_rate,
                profit_factor=profit_factor,
                total_trades=len(self.trades),
                winning_trades=winning_trades,
                losing_trades=losing_trades,
                avg_win=avg_win,
                avg_loss=avg_loss,
                start_date=context.start_date,
                end_date=context.end_date
            )

            logger.info(f"性能计算完成: 总收益={total_return:.2%}, 胜率={win_rate}")

            return metrics

        except Exception as e:
            logger.error(f"性能计算失败: {e}")
            return TradingPerformanceMetrics(
                total_return=None,  # 异常未评估不冒充零收益
                annual_return=None,
                sharpe_ratio=None,
                max_drawdown=None,
                win_rate=None,
                profit_factor=None,
                total_trades=len(getattr(self,'trades',[])),
                winning_trades=0,
                losing_trades=0,
                avg_win=None,
                avg_loss=None,
                start_date=context.start_date,
                end_date=context.end_date
            )

    def cleanup(self) -> None:
        """清理资源"""
        if getattr(self, '_disposed', False):
            return  # 幂等:二次 cleanup 不覆盖首次计数
        logger.info("清理策略资源")
        self._disposed_trade_count=len(getattr(self,'trades',[])); self._pending_sell={}
        self.positions.clear(); self.trades.clear()
        from collections import OrderedDict as _OD; self._applied_trade_ids = _OD(); self._applied_commission_total = 0.0; self._disposed = True

    def _is_winning_trade(self, trade: TradeResult) -> bool:
        """单笔成交无已平仓盈亏字段, 不可判胜负 (假胜率已删)"""
        return False

    def _get_trade_pnl(self, trade: TradeResult) -> float:
        """获取交易盈亏"""
        # 简化实现
        return 0.0

    def _calculate_sharpe_ratio(self):
        """未实现:返回None,不编造0夏普。完整回测走统一引擎。"""
        return None

    def _calculate_max_drawdown(self):
        """未实现:返回None,不编造0回撤。"""
        return None


class VWAPReversionPlugin(IStrategyPlugin):
    """VWAP均值回归策略插件"""

    def __init__(self):
        """初始化策略插件"""
        self.original_strategy = OriginalVWAPStrategy()
        self.context = None
        self.positions = {}
        self.trades = []
        self.position_day_count = 0
        self._hold_state = {}  # symbol -> [count, last_date] 按标的隔离
        self.last_signal_error = None
        logger.info("初始化VWAP均值回归策略插件")

    @property
    def plugin_info(self) -> Dict[str, Any]:
        """获取插件基本信息"""
        return {
            'plugin_id': 'vwap_reversion_v2',
            'plugin_name': 'VWAP均值回归策略',
            'plugin_version': '2.0.4',
            'plugin_author': 'FactorWeave-Quant Team',
            'plugin_type': 'strategy',
            'framework': '20-field-standard',
            'capabilities': ['backtest', 'simulated_trading'],
            'dependencies': []
        }

    def get_strategy_info(self) -> StrategyInfo:
        """获取策略信息"""
        return StrategyInfo(
            name="vwap_reversion_v2",
            display_name="VWAP均值回归策略",
            description="当价格偏离VWAP超过阈值时进行反向交易。基于20字段标准K线数据。",
            version="2.0.4",
            author="FactorWeave-Quant Team",
            strategy_type=StrategyType.MEAN_REVERSION,
            parameters=[
                ParameterDef(
                    name="deviation_threshold",
                    type=float,
                    default_value=0.02,
                    description="VWAP偏离阈值（2%=0.02）",
                    min_value=0.005,
                    max_value=0.10,
                    required=True
                ),
                ParameterDef(
                    name="hold_period",
                    type=int,
                    default_value=3,
                    description="最大持有天数",
                    min_value=1,
                    max_value=20,
                    required=True
                ),
                ParameterDef(
                    name="min_turnover_rate",
                    type=float,
                    default_value=0.5,
                    description="最小换手率（%）",
                    min_value=0.1,
                    max_value=10.0,
                    required=True
                )
            ],
            supported_assets=[AssetType.STOCK_A],
            time_frames=[TimeFrame.DAILY, TimeFrame.INTRADAY],
            risk_level=RiskLevel.MEDIUM,
            tags=['mean_reversion', 'vwap', '20-field']
        )

    def initialize_strategy(self, context: StrategyContext, parameters: Dict[str, Any]) -> bool:
        """初始化策略"""
        if getattr(self, '_disposed', False):
            logger.error("插件已cleanup拒绝复活初始化")
            return False
        if getattr(self, 'positions', None) or getattr(self, 'trades', None) or getattr(self, '_applied_trade_ids', None):
            logger.error("活跃期re-init拒绝清仓清账(trade_id墓碑保留)")
            return False
        if not _valid_context(context):
            logger.error("策略上下文为空/字段非法拒绝初始化假成功")
            return False
        try:
            if not isinstance(parameters, dict) or set(parameters)-{'deviation_threshold','hold_period','min_turnover_rate'}:
                logger.error(f"未知参数拒绝假应用: {parameters!r}"); return False
            deviation_threshold = parameters.get('deviation_threshold', 0.02)
            hold_period = parameters.get('hold_period', 3)
            min_turnover_rate = parameters.get('min_turnover_rate', 0.5)
            import math as _m
            if (isinstance(deviation_threshold,bool) or not isinstance(deviation_threshold,(int,float))
                    or not _m.isfinite(deviation_threshold) or not (0<deviation_threshold<=1)
                    or isinstance(hold_period,bool) or not isinstance(hold_period,int) or not (1<=hold_period<=20)
                    or isinstance(min_turnover_rate,bool) or not isinstance(min_turnover_rate,(int,float))
                    or not _m.isfinite(min_turnover_rate) or not (0.1<=min_turnover_rate<=10)):
                logger.error("参数非法拒绝初始化")
                return False
            self.original_strategy.set_parameters(
                deviation_threshold=deviation_threshold, hold_period=hold_period,
                use_turnover_filter=True, min_turnover_rate=min_turnover_rate)
            self.context = context
            self.positions = {}; self.trades = []; self.position_day_count = 0; self._hold_state = {}; self._hold_period = hold_period; self._last_signal_date = None
            from collections import OrderedDict as _OD; self._applied_trade_ids = _OD(); self._applied_commission_total = 0.0; self._disposed = False

            logger.info(f"策略初始化成功: deviation={deviation_threshold:.1%}, " +
                        f"hold_period={hold_period}, min_turnover={min_turnover_rate}%")
            return True

        except Exception as e:
            logger.error(f"策略初始化失败: {e}")
            return False

    def generate_signals(self, market_data: StandardMarketData, context: StrategyContext) -> List[Signal]:
        """生成交易信号"""
        if getattr(self, '_disposed', False):
            self.last_signal_error = 'disposed'
            return []
        self.last_signal_error = None
        try:
            # 转换为DataFrame
            df = market_data.to_dataframe()
            if not _context_symbol_ok(self, market_data, context, df):
                self.last_signal_error='symbol_context_mismatch_or_time_identity_invalid'; return []

            # 无vwap可由amount/volume真算;无amount不假设vwap=close
            if 'vwap' not in df.columns:
                if 'amount' in df.columns and 'volume' in df.columns:
                    df['vwap'] = df['amount'] / df['volume'].replace(0, pd.NA)
                else:
                    self.last_signal_error = 'missing_vwap'
                    logger.warning(f"缺vwap且无amount/volume,不发信号: {market_data.symbol}")
                    return []
            # 无换手率不假设流动性充足,fail-closed
            if 'turnover_rate' not in df.columns:
                self.last_signal_error = 'missing_turnover_rate'
                logger.warning(f"缺turnover_rate,不发信号: {market_data.symbol}")
                return []
            if 'high' not in df.columns or 'low' not in df.columns:
                self.last_signal_error = 'missing_high_low'
                logger.warning(f"缺high/low,不编造OHLC: {market_data.symbol}")
                return []

            # 添加必需字段
            df['symbol'] = market_data.symbol
            df['datetime'] = df.index

            # 验证数据
            if not self.original_strategy.validate_vwap_data(df):
                self.last_signal_error = 'validate_vwap_data_failed'
                logger.warning(f"VWAP数据验证失败: {market_data.symbol}")
                return []

            # 计算偏离度
            deviation = self.original_strategy.calculate_vwap_deviation(df)

            if deviation.empty:
                self.last_signal_error = 'deviation_empty'
                logger.warning(f"偏离度计算失败: {market_data.symbol}")
                return []

            # 同bar防护: 用上一根已收盘偏离生成信号, 最新根价格执行
            if len(deviation) < 2:
                self.last_signal_error = 'insufficient_bars'
                return []
            latest_deviation = deviation.iloc[-2]
            latest_price = df['close'].iloc[-1]
            latest_time = df.index[-1]
            latest_turnover_rate = df['turnover_rate'].iloc[-2]
            import math as _math
            if not (_math.isfinite(float(latest_deviation)) and _math.isfinite(float(latest_price)) and float(latest_price) > 0 and _math.isfinite(float(latest_turnover_rate))):
                self.last_signal_error = 'non_finite_deviation_or_price'
                logger.warning(f"偏离/价格/换手非有限,不发信号: {market_data.symbol}")
                return []

            # 流动性检查
            if latest_turnover_rate < self.original_strategy.min_turnover_rate:
                logger.debug(f"流动性不足: {market_data.symbol}")
                return []

            signals = []
            threshold = self.original_strategy.deviation_threshold
            # hold_period真接线:持仓按信号日期计数,到期全卖
            _pos = _get_position(self, market_data.symbol)[1]
            _hs = getattr(self, '_hold_state', None)
            if _hs is None:
                _hs = self._hold_state = {}
            if _pos is not None and getattr(_pos,'quantity',0) > 0:
                _d = str(latest_time)[:10]
                _st = _hs.setdefault(_pos_key(market_data.symbol) or market_data.symbol, [0, None])
                if _st[1] != _d:
                    _st[1] = _d; _st[0] += 1
                self.position_day_count = _st[0]
                self._last_signal_date = _d
                if _st[0] >= getattr(self,'_hold_period',3):
                    return [Signal(symbol=market_data.symbol, signal_type=SignalType.SELL,
                        strength=1.0, timestamp=latest_time, price=latest_price,
                        volume=_pos.quantity, reason=f"持有到期{_st[0]}天全卖", score=1.0)]
            else:
                _hs.pop(_pos_key(market_data.symbol) or market_data.symbol, None)
                _hs.pop(market_data.symbol, None)
                self.position_day_count = 0; self._last_signal_date = None

            # 买入信号：价格低于VWAP
            if latest_deviation < -threshold:
                signal = Signal(
                    symbol=market_data.symbol,
                    signal_type=SignalType.BUY,
                    strength=min(abs(latest_deviation) / threshold, 1.0),
                    timestamp=latest_time,
                    price=latest_price,
                    volume=100,
                    reason=f"价格低于VWAP: {latest_deviation:.2%}",
                    score=min(abs(latest_deviation) / threshold, 1.0)
                )
                signals.append(signal)
                logger.info(f"生成买入信号: {market_data.symbol}, 偏离度={latest_deviation:.2%}")

            # 卖出信号：价格高于VWAP
            elif latest_deviation > threshold:
                _sell_pos = _get_position(self, market_data.symbol)[1]
                if _sell_pos is not None and _sell_pos.quantity > 0:
                    signal = Signal(
                        symbol=market_data.symbol,
                        signal_type=SignalType.SELL,
                        strength=min(latest_deviation / threshold, 1.0),
                        timestamp=latest_time,
                        price=latest_price,
                        volume=_sell_pos.quantity,
                        reason=f"价格高于VWAP: {latest_deviation:.2%}",
                        score=min(abs(latest_deviation) / threshold, 1.0)
                    )
                    signals.append(signal)
                    logger.info(f"生成卖出信号: {market_data.symbol}, 偏离度={latest_deviation:.2%}")

            return signals

        except Exception as e:
            self.last_signal_error = str(e)
            logger.error(f"生成信号失败: {e}")
            import traceback
            logger.error(traceback.format_exc())
            return []

    def execute_trade(self, signal: Signal, context: StrategyContext) -> TradeResult:
        """执行交易（复用AdjMomentumPlugin的实现）"""
        _action = _signal_action(signal)
        try:
            if _action is None:
                return _rejected(signal, None, f"信号类型不执行: {signal.signal_type}")
            if getattr(self, '_disposed', False):
                return _rejected(signal, _action, "插件已cleanup拒绝复活")
            _guard_err = _execute_guard(self, signal, context)
            if _guard_err:
                return _rejected(signal, _action, _guard_err)
            if not _signal_fresh_ok(signal):
                return _rejected(signal, _action, "信号标的为空/时间戳未来或陈旧,拒绝模拟成交")
            if not _valid_trade_inputs(signal, context):
                return _rejected(signal, _action, "价格/数量/费率/滑点非法")
            if _action == TradeAction.CLOSE_LONG:
                _pos = _get_position(self, signal.symbol)[1]
                _pend = _pending_amount(self, signal.symbol)
                if _pos is None or signal.volume > _pos.quantity - _pend:
                    return _rejected(signal, _action, "卖出超过持仓(含已执行未落账预留)拒绝模拟成交")
            if _action == TradeAction.OPEN_LONG:
                _cap = getattr(context, 'initial_capital', None)
                if _cap is not None and (isinstance(_cap,bool) or not isinstance(_cap,(int,float)) or not _math.isfinite(_cap) or _cap <= 0):
                    return _rejected(signal, _action, "初始资金非法(NaN/非正)拒绝模拟成交")
                if _cap is not None:
                    _committed = 0.0
                    for _t in getattr(self, 'trades', []):
                        if getattr(_t, 'status', None) == TradeStatus.SIMULATED:
                            _amt = _t.price * _t.quantity + (_t.commission or 0)
                            _committed += _amt if _t.action == TradeAction.OPEN_LONG else -_amt
                    _new_cost = signal.price * (1 + context.slippage) * signal.volume * (1 + context.commission_rate)
                    if _committed + _new_cost > _cap:
                        return _rejected(signal, _action, "累计占用超过初始资金拒绝模拟成交")
            trade_id = str(uuid.uuid4())
            commission = signal.price * signal.volume * context.commission_rate
            slippage = signal.price * context.slippage
            actual_price = signal.price + slippage if _action == TradeAction.OPEN_LONG else signal.price - slippage
            if actual_price <= 0:
                return _rejected(signal, _action, "滑点后价格非正")

            trade_result = TradeResult(
                trade_id=trade_id,
                symbol=signal.symbol,
                action=_action,
                quantity=signal.volume,
                price=actual_price,
                timestamp=signal.timestamp,
                commission=commission,
                status=TradeStatus.SIMULATED
            )

            import copy as _copy
            self.trades.append(_copy.deepcopy(trade_result))
            if _action == TradeAction.CLOSE_LONG:
                _ps=getattr(self,'_pending_sell',None)
                if not isinstance(_ps,dict): _ps=self._pending_sell={}
                _pk=_pos_key(signal.symbol) or signal.symbol
                _ps[_pk]=_ps.get(_pk,0)+signal.volume
            logger.info(f"交易执行: {trade_result}")
            return trade_result

        except Exception as e:
            logger.error(f"交易执行失败: {e}")
            return _rejected(signal, _action, str(e))

    def update_position(self, trade_result: TradeResult, context: StrategyContext) -> Position:
        """更新持仓:失败抛错,不返旧持仓冒充成功"""
        if getattr(self, '_disposed', False):
            raise RuntimeError('策略已cleanup,拒绝重建持仓复活')
        return _apply_position(self, trade_result)

    def calculate_performance(self, context: StrategyContext) -> TradingPerformanceMetrics:
        """计算策略性能（复用AdjMomentumPlugin的实现）"""
        _require_perf_context(context)
        # 与AdjMomentumPlugin相同的逻辑
        try:
            if getattr(self,'_disposed',False):
                return TradingPerformanceMetrics(total_return=None,annual_return=None,sharpe_ratio=None,max_drawdown=None,win_rate=None,profit_factor=None,total_trades=getattr(self,'_disposed_trade_count',0),winning_trades=0,losing_trades=0,avg_win=None,avg_loss=None,start_date=context.start_date,end_date=context.end_date)
            if not self.trades and not self.positions and not getattr(self,'_applied_commission_total',0):
                return TradingPerformanceMetrics(
                    total_return=0.0,
                    annual_return=0.0,
                    sharpe_ratio=None,
                    max_drawdown=None,
                    win_rate=None,
                    profit_factor=None,
                    total_trades=0,
                    winning_trades=0,
                    losing_trades=0,
                    avg_win=None,
                    avg_loss=None,
                    start_date=context.start_date,
                    end_date=context.end_date
                )

            total_pnl = sum(pos.realized_pnl + pos.unrealized_pnl for pos in self.positions.values()) - getattr(self, '_applied_commission_total', 0.0)
            _cap = context.initial_capital
            if isinstance(_cap,bool) or not isinstance(_cap,(int,float)) or not _math.isfinite(_cap) or _cap <= 0:
                raise ValueError(f"initial_capital非法: {_cap!r}")
            total_return = total_pnl / _cap

            days = (context.end_date - context.start_date).days
            annual_return = ((1 + total_return) ** (365 / days) - 1) if days > 0 and total_return == total_return and total_return > -1 else None  # 爆仓/NaN年化未评估不掩盖

            _realized = [pos.realized_pnl for pos in self.positions.values()
                         if pos.realized_pnl != 0]
            winning_trades = sum(1 for x in _realized if x > 0)
            losing_trades = sum(1 for x in _realized if x < 0)
            _closed = winning_trades + losing_trades
            win_rate = winning_trades / _closed if _closed else None

            metrics = TradingPerformanceMetrics(
                total_return=total_return,
                annual_return=annual_return,
                sharpe_ratio=None,
                max_drawdown=None,
                win_rate=win_rate,
                profit_factor=None,
                total_trades=len(self.trades),
                winning_trades=winning_trades,
                losing_trades=losing_trades,
                avg_win=None,
                avg_loss=None,
                start_date=context.start_date,
                end_date=context.end_date
            )

            logger.info(f"性能计算完成: 总收益={total_return:.2%}, 胜率={win_rate}")
            return metrics

        except Exception as e:
            logger.error(f"性能计算失败: {e}")
            return TradingPerformanceMetrics(
                total_return=None,  # 异常未评估不冒充零收益
                annual_return=None,
                sharpe_ratio=None,
                max_drawdown=None,
                win_rate=None,
                profit_factor=None,
                total_trades=len(getattr(self,'trades',[])),
                winning_trades=0,
                losing_trades=0,
                avg_win=None,
                avg_loss=None,
                start_date=context.start_date,
                end_date=context.end_date
            )

    def cleanup(self) -> None:
        """清理资源"""
        if getattr(self, '_disposed', False):
            return  # 幂等:二次 cleanup 不覆盖首次计数
        logger.info("清理策略资源")
        self._disposed_trade_count=len(getattr(self,'trades',[])); self._pending_sell={}
        self.positions.clear(); self.trades.clear()
        from collections import OrderedDict as _OD; self._applied_trade_ids = _OD(); self._applied_commission_total = 0.0; self._disposed = True


# 使用示例
if __name__ == "__main__":
    print("策略适配器模块 - 完整实现")
    print("=" * 60)

    # 显示策略信息
    print("\n1. 复权价格动量策略:")
    adj_plugin = AdjMomentumPlugin()
    adj_info = adj_plugin.get_strategy_info()
    print(f"   名称: {adj_info.display_name}")
    print(f"   描述: {adj_info.description}")
    print(f"   类型: {adj_info.strategy_type}")
    print(f"   参数数量: {len(adj_info.parameters)}")
    print(f"   插件信息: {adj_plugin.plugin_info}")

    print("\n2. VWAP均值回归策略:")
    vwap_plugin = VWAPReversionPlugin()
    vwap_info = vwap_plugin.get_strategy_info()
    print(f"   名称: {vwap_info.display_name}")
    print(f"   描述: {vwap_info.description}")
    print(f"   类型: {vwap_info.strategy_type}")
    print(f"   参数数量: {len(vwap_info.parameters)}")
    print(f"   插件信息: {vwap_plugin.plugin_info}")

    print("\n" + "=" * 60)
    print(">> 策略适配器加载成功（完整实现）")