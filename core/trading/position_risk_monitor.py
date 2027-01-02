"""
持仓风控执行器 (R269-D3 复活融入)

整合三个此前无活调用点的量化组件, 由订单执行器下单风控链路消费:
- AdaptiveStopLoss (core/stop_loss.py)          → 动态止损价 (ATR/均线/跟踪/波动率/固定 五路融合)
- AdaptiveTakeProfit (core/take_profit.py)      → 动态止盈价 (与止损镜像, 方向相反)
- EnhancedMoneyManager (core/money_manager.py)  → 基于账户资金与止损距离的动态下单量
- PositionManager (core/position_manager.py)    → 多空敞口计算 (calculate_exposure)

背景 (R269 深度调研, 全部含行号):
- 三个组件此前仅被死代码 TradeOrchestrator (core/risk_manager.py:506-723) 引用,
  TradeOrchestrator 依赖的 TradingInstruction 全仓库无定义 → 运行时必抛 NameError
  → 三个组件在生产链路从未生效 (100% 死代码)。
- 订单执行器止损检查依赖 stop_loss_levels (core/risk_control.py:13), 唯一写入点
  calculate_stop_loss (:135) 全库零调用 → 止损检查空转 (实盘止损恒不拦截)。
- 本模块作为新的活融入点: 提供动态止损/止盈/仓位建议/敞口, 供订单链路正确消费,
  并修复上述空转 (order_executor._fill_stop_loss_level 消费本模块动态止损价)。

设计: 无状态计算器 + 可选行情获取; 所有方法防御式降级 (行情数据不可用 → 固定比例),
保证任何异常都不阻断主交易链路 (风控降级放行原则, 与 R252-F1 一致)。
"""

import math
import threading
import pandas as pd
from loguru import logger
from typing import Dict, List, Optional, Any


class PositionRiskMonitor:
    """持仓风控执行器 —— 动态止损/止盈/资金管理/敞口的统一出口"""

    _disposed = False

    def __init__(self, service_container=None,
                 stop_loss_params: Optional[Dict[str, Any]] = None,
                 take_profit_params: Optional[Dict[str, Any]] = None,
                 money_manager_params: Optional[Dict[str, Any]] = None):
        # R238-D-001 模式: _disposed 幂等标志 (R78 铁律 #6)
        self._disposed = False
        self._service_container = service_container
        self._params = {
            'stop_loss': stop_loss_params or {},
            'take_profit': take_profit_params or {},
            'money_manager': money_manager_params or {},
        }
        self._stop_loss = None
        self._take_profit = None
        self._money_manager = None
        self._position_manager = None
        self._tls = threading.local()
        self._calc_lock = threading.RLock()
        self.last_degraded = None
        self.last_components = []

        self._init_components()
        _ok=[n for n,c in (('动态止损',self._stop_loss),('动态止盈',self._take_profit),('资金管理',self._money_manager)) if c is not None]
        _bad=[n for n,c in (('动态止损',self._stop_loss),('动态止盈',self._take_profit),('资金管理',self._money_manager)) if c is None]
        if _bad:
            logger.warning(f"持仓风控执行器部分初始化: 可用{_ok} 不可用{_bad}(降级固定比例)")
        else:
            logger.info("持仓风控执行器初始化完成 (动态止损/止盈/资金管理)")

    # 降级披露按线程隔离:多标的并发不串号(共享字段曾把B的invalid_price
    # 贴到A的有效止损上);组件自身last_*共享,计算段另用_calc_lock串行
    def _tls_obj(self):
        _tls = self.__dict__.get('_tls')
        if _tls is None:
            _tls = threading.local()
            self.__dict__['_tls'] = _tls
        return _tls

    @property
    def last_degraded(self):
        return getattr(self._tls_obj(), 'last_degraded', None)

    @last_degraded.setter
    def last_degraded(self, value):
        self._tls_obj().last_degraded = value

    @property
    def last_components(self):
        return getattr(self._tls_obj(), 'last_components', [])

    @last_components.setter
    def last_components(self, value):
        self._tls_obj().last_components = value

    def _init_components(self):
        """懒初始化量化组件 (延迟 import 防循环依赖; 单个失败不影响整体)"""
        try:
            from core.stop_loss import AdaptiveStopLoss
            self._stop_loss = AdaptiveStopLoss(params=self._params['stop_loss'])
        except Exception as e:
            logger.warning(f"AdaptiveStopLoss 初始化失败(动态止损降级固定比例): {e}")

        try:
            from core.take_profit import AdaptiveTakeProfit
            self._take_profit = AdaptiveTakeProfit(params=self._params['take_profit'])
        except Exception as e:
            logger.warning(f"AdaptiveTakeProfit 初始化失败(动态止盈降级固定比例): {e}")

        try:
            from core.money_manager import EnhancedMoneyManager
            self._money_manager = EnhancedMoneyManager(params=self._params['money_manager'])
        except Exception as e:
            logger.warning(f"EnhancedMoneyManager 初始化失败(仓位建议不可用): {e}")

        try:
            from core.position_manager import PositionManager
            self._position_manager = PositionManager()
        except Exception as e:
            logger.warning(f"PositionManager 初始化失败(敞口计算不可用): {e}")

    # ---------------- 动态止损 ----------------

    def get_dynamic_stop_price(self, stock_code: str, current_price: float,
                               position: float = 0.0,
                               position_info: Optional[Dict[str, Any]] = None,
                               data: Optional[pd.DataFrame] = None) -> float:
        """计算动态止损价: 有 K 线时用 AdaptiveStopLoss 五路融合, 否则固定比例降级。

        Args:
            stock_code: 证券代码
            current_price: 当前价 (下单路径以订单申报价近似)
            position: 持仓方向 (正=多, 负=空)
            position_info: 持仓信息 (entry_price/highest_price/lowest_price 等)
            data: 可选 K 线 DataFrame; 不传则尝试自动获取

        Returns:
            float 止损价 (>0); 数据完全不可用/异常时返回 0 (调用方自行兜底)
        """
        self.last_degraded = None
        self.last_components = []
        if getattr(self,'_disposed',False):
            self.last_degraded = 'disposed'
            return 0.0
        if isinstance(current_price,bool) or not isinstance(current_price,(int,float)) or not math.isfinite(current_price) or current_price <= 0:
            self.last_degraded = 'invalid_price'
            return 0.0
        if isinstance(position,bool) or not isinstance(position,(int,float)) or not math.isfinite(position) or position==0:
            self.last_degraded = 'invalid_position'
            return 0.0
        pos_info = dict(position_info or {})
        if 'entry_price' not in pos_info:
            pos_info['entry_price'] = current_price
        if 'position' in pos_info and pos_info['position'] != position:
            self.last_degraded='position_conflict'
        pos_info['position'] = position

        if self._stop_loss is not None:
            kdata = data
            if kdata is None:
                kdata = self._get_kline_data(stock_code)
            if self._kdata_usable(kdata, stock_code, current_price):
                try:
                    with self._calc_lock:
                        stop = self._stop_loss.calculate_stop_price(kdata, current_price, pos_info)
                        _comp = list(getattr(self._stop_loss,'last_components',[]) or [])
                        _deg = getattr(self._stop_loss,'last_degraded',None)
                    self.last_components = _comp
                    self.last_degraded = _deg or self.last_degraded  # 冲突披露不被覆盖
                    if stop and not isinstance(stop,bool) and math.isfinite(stop) and stop > 0 and ((position>0 and stop<current_price) or (position<0 and stop>current_price)):
                        return float(stop)
                    if stop:
                        self.last_degraded = 'wrong_side_stop'
                except Exception as e:
                    self.last_degraded = self.last_degraded or 'internal_error'
                    logger.debug(f"自适应止损计算异常, 降级固定比例: {e}")

        self.last_degraded = self.last_degraded or ('component_unavailable' if self._stop_loss is None else 'stale_or_insufficient_kline')
        # 降级: 固定比例 (min_stop_loss 默认 2%)
        ratio = self._stop_loss.get_param('min_stop_loss', 0.02) if self._stop_loss else 0.02
        if isinstance(ratio,bool) or not isinstance(ratio,(int,float)) or not math.isfinite(ratio) or not (0 < ratio < 1):
            self.last_degraded = 'invalid_ratio'
            return 0.0
        return current_price * (1 - ratio) if position >= 0 else current_price * (1 + ratio)

    # ---------------- 动态止盈 ----------------

    def get_dynamic_take_profit(self, stock_code: str, current_price: float,
                                position: float = 0,
                                position_info: Optional[Dict[str, Any]] = None,
                                data: Optional[pd.DataFrame] = None) -> float:
        """计算动态止盈价: 有 K 线时用 AdaptiveTakeProfit, 否则固定比例降级。

        position: 持仓方向 (正=多头, 负=空头); 固定比例降级时多头 (1+ratio)、空头 (1-ratio)。
        """
        self.last_degraded = None
        self.last_components = []
        if getattr(self,'_disposed',False):
            self.last_degraded = 'disposed'
            return 0.0
        if isinstance(current_price,bool) or not isinstance(current_price,(int,float)) or not math.isfinite(current_price) or current_price <= 0:
            self.last_degraded = 'invalid_price'
            return 0.0
        if isinstance(position,bool) or not isinstance(position,(int,float)) or not math.isfinite(position) or position==0:
            self.last_degraded = 'invalid_position'
            return 0.0

        if self._take_profit is not None:
            kdata = data
            if kdata is None:
                kdata = self._get_kline_data(stock_code)
            if self._kdata_usable(kdata, stock_code, current_price):
                try:
                    _tp_info = dict(position_info or {})
                    if 'position' in _tp_info and _tp_info['position'] != position:
                        self.last_degraded='position_conflict'
                    _tp_info['position'] = position
                    with self._calc_lock:
                        tp = self._take_profit.calculate_profit_price(kdata, current_price, _tp_info)
                        _comp = list(getattr(self._take_profit,'last_components',[]) or [])
                        _deg = getattr(self._take_profit,'last_degraded',None)
                    self.last_components = _comp
                    self.last_degraded = _deg or self.last_degraded
                    if tp and not isinstance(tp,bool) and math.isfinite(tp) and tp > 0 and ((position>0 and tp>current_price) or (position<0 and tp<current_price)):
                        return float(tp)
                    if tp:
                        self.last_degraded = 'wrong_side_take_profit'
                except Exception as e:
                    self.last_degraded = self.last_degraded or 'internal_error'
                    logger.debug(f"自适应止盈计算异常, 降级固定比例: {e}")

        self.last_degraded = self.last_degraded or ('component_unavailable' if self._take_profit is None else 'stale_or_insufficient_kline')
        ratio = self._take_profit.get_param('min_take_profit', 0.02) if self._take_profit else 0.02
        if isinstance(ratio,bool) or not isinstance(ratio,(int,float)) or not math.isfinite(ratio) or not (0 < ratio < 1):
            self.last_degraded = 'invalid_ratio'
            return 0.0
        return current_price * (1 + ratio) if position >= 0 else current_price * (1 - ratio)

    # ---------------- 资金管理 ----------------

    def calculate_position_size(self, current_price: float, stop_loss_price: float,
                                available_cash: float,
                                position_info: Optional[Dict[str, Any]] = None,
                                data: Optional[pd.DataFrame] = None) -> int:
        """基于每笔风险金额与止损距离计算建议下单量 (EnhancedMoneyManager)。"""
        if getattr(self, '_disposed', False):
            self.last_sizing_error = 'disposed'; return 0
        if self._money_manager is None or any(
                isinstance(v, bool) or not isinstance(v, (int, float))
                or not math.isfinite(v) or v <= 0
                for v in (current_price, stop_loss_price, available_cash)):
            self.last_sizing_error = 'invalid_input'; return 0
        try:
            _n = self._money_manager.calculate_position_size(
                data, current_price, stop_loss_price, available_cash,
                position_info or {})
            if isinstance(_n, bool) or not isinstance(_n, (int, float)) or not math.isfinite(_n) or _n < 0:
                self.last_sizing_error = 'invalid_result'; return 0
            _qty = int(_n)
            _max_qty = available_cash / current_price
            if _qty > _max_qty:
                # 超可用现金上限不静默钳制:返0+披露,调用方不得按建议下单
                self.last_sizing_error = (
                    f'sizing_exceeds_available_cash:{_qty}>{_max_qty}')
                logger.warning(self.last_sizing_error)
                return 0
            self.last_sizing_error = None
            return _qty
        except Exception as e:
            logger.warning(f"资金管理计算异常, 返回 0: {e}")
            self.last_sizing_error = str(e)
            return 0

    # ---------------- 多空敞口 ----------------

    def calculate_exposure(self, positions: List) -> Dict:
        """计算多空敞口市值。未知(monitor缺失/异常)net=None+assessed=False,
        不得以0冒充无敞口使预警永不触发;真无持仓才 assessed 0。"""
        if self._position_manager is None:
            return {'long': None, 'short': None, 'net': None,
                    'assessed': False, 'error': 'position_manager_unavailable'}
        if positions is None or not isinstance(positions, list):
            return {'long': None, 'short': None, 'net': None,
                    'assessed': False, 'error': 'positions_unknown'}
        if len(positions) == 0:
            return {'long': 0.0, 'short': 0.0, 'net': 0.0, 'assessed': True}
        try:
            result = self._position_manager.calculate_exposure(positions)
            import math as _m
            _vals = {}
            for _k in ('long', 'short', 'net'):
                _v = result.get(_k) if isinstance(result, dict) else None
                if isinstance(_v, bool) or not isinstance(_v, (int, float)) or not _m.isfinite(float(_v)):
                    return {'long': None, 'short': None, 'net': None,
                            'assessed': False, 'error': f'exposure_{_k}_missing_or_nonfinite'}
                _vals[_k] = float(_v)
            if _vals['short'] < 0 and abs(_vals['net']-(_vals['long']+_vals['short'])) <= max(1.0, abs(_vals['net'])*0.01):
                _vals['short']=-_vals['short']  # 旧负数口径归一为正数short
            if _vals['long'] < 0 or _vals['short'] < 0 or abs(_vals['net']-(_vals['long']-_vals['short'])) > max(1.0, abs(_vals['net'])*0.01):
                return {'long': None, 'short': None, 'net': None,
                        'assessed': False, 'error': 'exposure_sign_or_net_inconsistent'}
            return {**_vals, 'assessed': True}
        except Exception as e:
            logger.warning(f"敞口计算异常, 未评估: {e}")
            return {'long': None, 'short': None, 'net': None,
                    'assessed': False, 'error': str(e)}

    def _kdata_usable(self, kdata, stock_code=None, current_price=None) -> bool:
        """自适应组件可用门: 根数>=21 且末根10日内, 陈旧/不足降级固定比例。
        无日期列无法验新鲜度同样降级, 不以陈旧K线冒充自适应。"""
        try:
            if not isinstance(stock_code, str) or not stock_code.strip():
                # 空/非字符串标的不得跳过身份匹配借他票K线算止损/止盈
                try:
                    self.last_degraded = 'stock_code_missing'
                except Exception:
                    pass
                return False
            if kdata is None or len(kdata) < 21:
                return False
            _attrs = getattr(kdata, 'attrs', None)
            if _attrs is None:
                _attrs = {}
            if not isinstance(_attrs, dict):
                try: self.last_degraded = 'kdata_attrs_invalid'
                except Exception: pass
                return False
            if isinstance(_attrs, dict):
                for _k in ('degraded', 'partial', 'error', 'failed'):
                    _v = _attrs.get(_k)
                    if _v is True or (isinstance(_v, str) and _v.strip()
                                      and _v.strip().lower() not in ('false','0','none','null','no')):
                        try: self.last_degraded = f'kdata_attrs_{_k}:{_v}'
                        except Exception: pass
                        return False
                # iter220:assessed 显式假/歧义("false"/0/None/"yes")
                # 一律降级,旧版只认 is False 放行字符串假值
                if 'assessed' in _attrs:
                    from core.bool_parsing import (
                        is_valid_bool_value as _ivb_k,
                        strict_bool as _sb_k)
                    if not _ivb_k(_attrs.get('assessed')) \
                            or not _sb_k(_attrs.get('assessed')):
                        try: self.last_degraded = (
                            'kdata_attrs_assessed_false:'
                            f"{_attrs.get('assessed')!r}")
                        except Exception: pass
                        return False
                # coverage/returns_coverage 全别名互核:任一存在须
                # 有限数值(非 bool/字符串/NaN/inf)∈[0,1] 且达
                # 0.9 阈值,双别名不一致即冲突降级;旧版只取首值
                # 且 NaN 比较恒假、字符串/超界值被放行
                _cov_vals = []
                for _ck in ('coverage', 'returns_coverage'):
                    if _ck not in _attrs:
                        continue
                    _cv = _attrs.get(_ck)
                    import numbers as _nums_k
                    from decimal import Decimal as _Dec_k
                    _is_num = (
                        not isinstance(_cv, bool)
                        and (isinstance(_cv, _nums_k.Real)
                             or isinstance(_cv, _Dec_k)
                             or (type(_cv).__module__.startswith('numpy')
                                 and type(_cv).__name__ in (
                                     'float16', 'float32', 'float64',
                                     'int8', 'int16', 'int32', 'int64',
                                     'uint8', 'uint16', 'uint32',
                                     'uint64'))))
                    if not _is_num:
                        try: self.last_degraded = (
                            f'kdata_attrs_{_ck}_invalid:{_cv!r}')
                        except Exception: pass
                        return False
                    _cf = float(_cv)
                    if not math.isfinite(_cf) or not (0.0 <= _cf <= 1.0) \
                            or _cf < 0.9:
                        try: self.last_degraded = (
                            f'kdata_attrs_{_ck}:{_cv!r}')
                        except Exception: pass
                        return False
                    _cov_vals.append(_cf)
                if len(_cov_vals) > 1 and abs(
                        _cov_vals[0] - _cov_vals[1]) > 1e-9:
                    try: self.last_degraded = (
                        f'kdata_attrs_coverage_conflict:{_cov_vals}')
                    except Exception: pass
                    return False
            # 多时间轴逐行互核:只看首轴会让陈旧/冲突的其它轴被掩盖,
            # 任一轴坏/冲突即降级(不可用),不借错位K线算止损
            _axes = {}
            for _tc in ('date', 'datetime', 'trade_date', 'timestamp', 'time'):
                if _tc in kdata.columns:
                    _col = kdata[_tc]
                    if pd.api.types.is_numeric_dtype(_col) \
                            and not pd.api.types.is_bool_dtype(_col):
                        _txt = _col.map(
                            lambda _v: str(int(_v)) if pd.notna(_v)
                            and float(_v) == int(float(_v)) else str(_v))
                        _axes[_tc] = pd.Series(pd.to_datetime(
                            _txt, format='%Y%m%d', errors='coerce'))
                    else:
                        _axes[_tc] = pd.Series(
                            pd.to_datetime(_col, errors='coerce').values)
            if isinstance(kdata.index, pd.DatetimeIndex):
                _axes['index'] = pd.Series(kdata.index)
            if not _axes:
                return False
            _ref = None
            for _an, _ax in _axes.items():
                if _ax.isna().any() or _ax.duplicated().any() \
                        or not _ax.is_monotonic_increasing:
                    try: self.last_degraded = f'kdata_time_axis_invalid:{_an}'
                    except Exception: pass
                    return False
                _raw_ax = pd.DatetimeIndex(_ax)
                _norm = (_raw_ax.tz_convert('UTC').tz_localize(None)
                         if _raw_ax.tz is not None else _raw_ax)
                if _ref is None:
                    _ref = _norm
                    _ref_raw = _raw_ax
                elif (_ref_raw.normalize().tz_localize(None).values
                        if _ref_raw.tz is not None else _ref_raw.normalize().values).__ne__(
                        _raw_ax.normalize().tz_localize(None).values
                        if _raw_ax.tz is not None else _raw_ax.normalize().values).any() \
                        or (not bool((_ref_raw == _ref_raw.normalize()).all())
                            and not bool((_raw_ax == _raw_ax.normalize()).all())
                            and bool((abs(((_ref - _norm).total_seconds()
                                            if (_ref_raw.tz is None) == (_raw_ax.tz is None)
                                            else (_ref_raw.tz_convert('UTC').tz_localize(None)
                                                  - _raw_ax.tz_convert('UTC').tz_localize(None)).total_seconds()
                                            if _ref_raw.tz is not None and _raw_ax.tz is not None
                                            else (_ref_raw.tz_localize(_raw_ax.tz).tz_convert('UTC').tz_localize(None) - _norm).total_seconds()
                                            if _ref_raw.tz is None
                                            else (_ref - _raw_ax.tz_localize(_ref_raw.tz).tz_convert('UTC').tz_localize(None)).total_seconds())) > 1).any())):
                    try: self.last_degraded = f'kdata_time_axis_conflict:{_an}'
                    except Exception: pass
                    return False
            dates = next(iter(_axes.values()))
            _id_seen=set()
            for _idc in ('code','symbol','stock_code','ts_code'):
                if _idc in kdata.columns:
                    _raw_id=list(kdata[_idc])
                    if any(not isinstance(v, str) or not v.strip()
                           or v.strip().lower() in ('nan','none','<na>','true','false')
                           for v in _raw_id):
                        try: self.last_degraded = 'kdata_identity_type_invalid'
                        except Exception: pass
                        return False
                    _vals=[v.strip().upper() for v in _raw_id]
                    if len(_vals)!=len(kdata) or len(set(_vals))!=1:
                        return False
                    _id_seen |= set(_vals)
            if not _id_seen:
                return False
            # 身份互核:6位A股裸码按代码段推断市场(000001=深市),
            # 数据/请求任一侧后缀与推断市场不一致即借错市场K线,拒绝。
            from core.symbol_identity import a_share_market_code as _amc, parse_symbol as _ps
            def _effective(_raw):
                _mkt, _code = _ps(_raw)
                if not _code or _mkt == 'CONFLICT':
                    return None
                if len(_code) == 6 and _code.isdigit():
                    _inferred = _amc(_code)[0]
                    if _inferred is not None:
                        if _mkt is not None and _mkt != _inferred:
                            return None  # 后缀与代码段市场冲突(如000001.SH冒充深市)
                        _mkt = _inferred
                return (_mkt, _code)
            _req = _effective(str(stock_code).strip().upper())
            if _req is None:
                return False
            for _v in _id_seen:
                _got = _effective(_v)
                if _got is None or _got[1] != _req[1]:
                    return False
                if _got[0] is not None and _req[0] is not None and _got[0] != _req[0]:
                    return False
            _ohlc=[c for c in ('open','high','low','close') if c in kdata.columns]
            if len(_ohlc)<4:
                return False
            import numpy as _np
            _num={}
            for _c in _ohlc:
                if kdata[_c].dtype==bool or (kdata[_c].dtype==object and kdata[_c].map(lambda v: isinstance(v,bool)).any()):
                    return False
                _v=pd.to_numeric(kdata[_c],errors='coerce')
                if not bool((_v.notna() & _np.isfinite(_v) & (_v>0)).all()):
                    return False
                _num[_c]=_v
            if bool(((_num['high']<_num['low'])|(_num['close']>_num['high'])|(_num['close']<_num['low'])
                     |(_num['open']>_num['high'])|(_num['open']<_num['low'])).any()):
                return False
            if dates.isna().any() or dates.duplicated().any() or dates.nunique()<21:
                return False
            if not dates.dropna().is_monotonic_increasing:
                return False
            # 成交量检查:缺失披露降级仍可用ATR;坏量/末根零量/过半零量
            # (停牌陈旧价)不可用降级固定比例
            if 'volume' in kdata.columns:
                _vol_raw = kdata['volume']
                if _vol_raw.dtype == bool or (_vol_raw.dtype == object and _vol_raw.map(lambda v: isinstance(v, bool)).any()):
                    try: self.last_degraded = 'kdata_volume_bool'
                    except Exception: pass
                    return False
                _vol = pd.to_numeric(_vol_raw, errors='coerce')
                if not bool((_vol.notna() & _np.isfinite(_vol) & (_vol >= 0)).all()):
                    try: self.last_degraded = 'kdata_volume_invalid'
                    except Exception: pass
                    return False
                if float(_vol.iloc[-1]) <= 0 or float((_vol <= 0).mean()) > 0.5:
                    try: self.last_degraded = 'kdata_volume_zero_suspended'
                    except Exception: pass
                    return False
            else:
                try:
                    if not getattr(self, 'last_degraded', None):
                        self.last_degraded = 'kdata_volume_missing'
                except Exception:
                    pass
            # 现价与K线末收脱节披露降级:偏离>25%不用陈旧/错票K线算自适应
            if current_price is not None:
                if isinstance(current_price, bool) or not isinstance(current_price, (int, float)) \
                        or not math.isfinite(float(current_price)) or float(current_price) <= 0:
                    try: self.last_degraded = 'current_price_invalid'
                    except Exception: pass
                    return False
                _last_close = float(_num['close'].iloc[-1])
                if abs(float(current_price) / _last_close - 1.0) > 0.25:
                    try: self.last_degraded = 'kdata_price_dislocated'
                    except Exception: pass
                    return False
            last = pd.Timestamp(dates.iloc[-1])
            if pd.isna(last):
                return False
            _now = pd.Timestamp.now(tz=last.tz) if last.tz is not None else pd.Timestamp.now()
            from core.future_gate import moment_is_future
            if moment_is_future(last):
                try: self.last_degraded = 'kdata_future'
                except Exception: pass
                return False
            stale = (_now.normalize() - last.normalize()).days
            if not (0 <= stale <= 10):
                try: self.last_degraded = 'kdata_stale'
                except Exception: pass
                return False
            return True
        except Exception:
            return False

    # ---------------- 数据源 ----------------

    def _get_kline_data(self, stock_code: str) -> Optional[pd.DataFrame]:
        """尝试获取日 K 线 (UnifiedDataManager → StockService, 失败返回 None)。

        失败仅触发固定比例降级, 不抛异常 (风控降级放行原则)。
        """
        try:
            from core.services.unified_data_manager import get_unified_data_manager
            dm = get_unified_data_manager()
            if dm is not None:
                df = dm.get_kdata(stock_code, period='D', count=120)
                if df is not None and not df.empty:
                    return self._normalize_kdata(df)
        except Exception as e:
            # 风控取数失败会降级固定比例止损，必须留痕，不能静默
            logger.warning(f"风控K线获取失败(UnifiedDataManager) {stock_code}: {e}")

        try:
            from core.services.stock_service import StockService
            from core.containers.service_container import get_service_container
            container = get_service_container()
            if container is not None:
                stock_service = container.resolve(StockService)
                df = stock_service.get_kdata(stock_code, period='D', count=120)
                if df is not None and not df.empty:
                    return self._normalize_kdata(df)
        except Exception as e:
            logger.warning(f"风控K线获取失败(StockService) {stock_code}: {e}")

        return None

    @staticmethod
    def _normalize_kdata(df: pd.DataFrame) -> pd.DataFrame:
        """规范化 K 线列名 (open/high/low/close/volume 小写)。"""
        expected = {'open', 'high', 'low', 'close', 'volume'}
        cols = {str(c).lower() for c in df.columns}
        if expected.issubset(cols):
            return df.rename(columns={c: str(c).lower() for c in df.columns})
        return df

    # ---------------- 生命周期 (R238-D-001 幂等) ----------------

    def dispose(self):
        """释放资源 (幂等)。"""
        if self._disposed:
            return
        self._disposed = True
        self._stop_loss = None
        self._take_profit = None
        self._money_manager = None
        self._position_manager = None
        self.last_degraded = None
        self.last_components = []
        self._service_container = None
        logger.info("持仓风控执行器已释放")
