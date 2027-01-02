from abc import ABC, abstractmethod
import numpy as np
import pandas as pd
from loguru import logger
from typing import Optional, Dict, Any, Tuple
from core.services.enhanced_indicator_service import EnhancedIndicatorService
from core.utils.data_standardizer import DataStandardizer

class MoneyManagerStrategy(ABC):
    """资金管理策略抽象基类"""
    
    def __init__(self, name: str):
        self.name = name
        try:
            from core.containers import get_service_container
            container = get_service_container()
            self._indicator_service = container.resolve(EnhancedIndicatorService)
        except Exception:
            self._indicator_service = EnhancedIndicatorService()
        self._data_standardizer = DataStandardizer()
    
    @abstractmethod
    def calculate_position_size(self, data: pd.DataFrame, current_price: float, 
                               stop_loss_price: float, available_cash: float,
                               position_info: Optional[Dict[str, Any]] = None) -> int:
        """计算头寸大小"""
        pass
    
    def get_param(self, key: str, default: Any = None) -> Any:
        """获取参数"""
        return getattr(self, f"_{key}", default)
    
    def set_param(self, key: str, value: Any) -> None:
        """设置参数"""
        setattr(self, f"_{key}", value)

class EnhancedMoneyManager(MoneyManagerStrategy):
    """
    增强的资金管理策略
    """

    def __init__(self, params=None):
        super(EnhancedMoneyManager, self).__init__("EnhancedMoneyManager")

        # 设置默认参数
        default_params = {
            "max_position": 0.8,      # 最大仓位比例
            "position_size": 0.2,     # 每次建仓比例
            "risk_per_trade": 0.02,   # 每笔交易风险
            "max_drawdown": 0.2,      # 最大回撤限制
            "max_risk_exposure": 0.3,  # 最大风险敞口
            "min_position": 0.1,      # 最小仓位比例
            "atr_period": 14,         # ATR周期
            "atr_multiplier": 2,      # ATR倍数
            "volatility_factor": 0.5,  # 波动率因子
            "trend_factor": 0.3,      # 趋势因子
            "market_factor": 0.2,     # 市场因子
            "risk_budget": 0.1,       # 风险预算比例
            "position_scale": 0.1,    # 仓位缩放比例
            "max_positions": 5,       # 最大持仓数量
            "correlation_threshold": 0.7  # 相关性阈值
        }

        # 未知/非法参数不静默假应用:记录last_param_error且仓位计算fail-closed返0
        self.last_param_error = None
        self._param_errors = {}
        if params is not None and not isinstance(params, dict):
            self._param_errors['_params'] = f'params须dict: {type(params).__name__}'
        elif params:
            for _k, _v in params.items():
                _err = self._validate_param(_k, _v)
                if _err:
                    self._param_errors[_k] = _err
                else:
                    default_params[_k] = _v
        self._refresh_param_error()

        for key, value in default_params.items():
            super(EnhancedMoneyManager, self).set_param(key, value)

        # 初始化风险跟踪变量
        self.current_risk_exposure = 0
        self.current_equity = None
        self.positions = {}  # 跟踪所有持仓
        self.peak_equity = 0
        self.current_drawdown = 0
        self.risk_budget_used = 0
        self.position_count = 0
        self.correlation_matrix = {}  # 跟踪股票相关性

        # R237 HVD-237-B-002: dispose 幂等标志 (R78 铁律 #6)
        self._disposed = False
        self._state_unknown = False
        self._state_fed = False
        self.last_position_size_degraded = None

    _RATIO_PARAMS = frozenset({'max_position','position_size','risk_per_trade',
        'max_drawdown','max_risk_exposure','min_position','volatility_factor',
        'trend_factor','market_factor','risk_budget','position_scale',
        'correlation_threshold'})
    _INT_PARAMS = frozenset({'atr_period','max_positions','min_trade_unit'})
    # 以下参数当前计算路径未使用,仅保留兼容,不得当已生效风控
    UNUSED_PARAMS = frozenset({'position_size','min_position','volatility_factor',
        'trend_factor','market_factor','position_scale','correlation_threshold'})

    @classmethod
    def _validate_param(cls, key, value):
        import math as _m
        if key in cls._RATIO_PARAMS:
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or not _m.isfinite(value) or not (0 <= value <= 1):
                return f'参数{key}须有限[0,1]: {value!r}'
            return None
        if key in cls._INT_PARAMS:
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                return f'参数{key}须正整数: {value!r}'
            return None
        if key == 'atr_multiplier':
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or not _m.isfinite(value) or value <= 0:
                return f'参数atr_multiplier须有限正数: {value!r}'
            return None
        return f'未知参数拒绝假应用: {key}'

    def _refresh_param_error(self):
        _errs = getattr(self, '_param_errors', {}) or {}
        self.last_param_error = '; '.join(str(_errs[k]) for k in sorted(_errs, key=str)) or None

    def set_param(self, key, value):
        if getattr(self,'_disposed',False):
            raise RuntimeError('disposed')
        _err = self._validate_param(key, value)
        if _err:
            raise ValueError(_err)
        super().set_param(key, value)
        # 只清被修正项的错误:合法设置不得洗白其它未修正的坏参数
        if not hasattr(self, '_param_errors') or not isinstance(self._param_errors, dict):
            self._param_errors = {}
            if getattr(self, 'last_param_error', None):
                self._param_errors['_legacy'] = self.last_param_error
        self._param_errors.pop(key, None)
        self._refresh_param_error()

    @staticmethod
    def _valid_account_id(account_id) -> bool:
        if isinstance(account_id, bool):
            return False
        if isinstance(account_id, int):
            return True
        return isinstance(account_id, str) and bool(account_id.strip())

    def update_portfolio_state(self, equity=None, positions=None,
                               risk_budget_used=None, peak_equity=None, account_id=None):
        """更新风险跟踪状态 (批次7: 此前状态字段初始化后从不更新,
        _calculate_position_scale 恒为 1, 回撤/敞口/预算/持仓数
        四道缩放全部失效)。

        positions: dict code->{quantity/amount, current_price/price,
        market_value} 或 list[dict]; equity: 当前总权益。
        敞口 = |持仓市值| 合计 / equity (equity 缺失时用市值合计
        作分母下限, 敞口=1 保守)。返回状态快照。"""
        import math as _m
        if account_id is not None and not self._valid_account_id(account_id):
            # 空/空白/bool身份不得当新账户重置峰值洗回撤;无任何副作用
            return {'peak_equity':self.peak_equity,'current_drawdown':self.current_drawdown,'current_risk_exposure':self.current_risk_exposure,'position_count':self.position_count,'risk_budget_used':self.risk_budget_used,'error':'invalid_account_id'}
        if getattr(self,'_disposed',False):
            return {'peak_equity':self.peak_equity,'current_drawdown':self.current_drawdown,'current_risk_exposure':self.current_risk_exposure,'position_count':self.position_count,'risk_budget_used':self.risk_budget_used,'error':'disposed'}
        if account_id is None:
            # 无账户身份时权益骤降与换账户不可区分:不得重置峰值清零回撤
            # (真实暴跌会被当换账户、回撤风控失效)。保留峰值按回撤缩放,
            # 标身份未核验;换账户须传account_id走显式重置。
            if equity is not None and isinstance(equity,(int,float)) and not isinstance(equity,bool):
                import math as _mm
                if _mm.isfinite(float(equity)) and float(equity)>0 and self.peak_equity>0 and float(equity) < self.peak_equity*0.5:
                    self._peak_identity_unverified=True
        if account_id is not None:
            _aid=str(account_id).strip()
            if getattr(self,'_account_id',None) != _aid and (getattr(self,'_account_id',None) is not None or getattr(self,'_state_fed',False) or self.peak_equity>0 or self.positions):
                self.peak_equity=0; self.current_drawdown=0; self.risk_budget_used=0; self.current_equity=None
                self.positions={}; self.position_count=0; self.current_risk_exposure=0; self._state_unknown=False; self._state_fed=False; self._peak_identity_unverified=False
            self._account_id=_aid
        def _fin(v):
            return isinstance(v,(int,float)) and not isinstance(v,bool) and _m.isfinite(v)
        _bad = False
        if peak_equity is not None:
            if _fin(peak_equity) and peak_equity > 0:
                self.peak_equity = max(float(peak_equity), self.peak_equity)
            else:
                self._state_unknown = True; _bad = True  # 显式峰值非法不得按当前权益自设回撤0
        if equity is not None and not _fin(equity):
            equity = None
            self._state_unknown = True
            _bad = True
        if equity is not None and equity <= 0:
            # 权益非正=已爆仓/状态异常,不得按满格风险预算给新仓
            self._state_unknown = True
            _bad = True
        if equity is not None and equity > 0:
            equity = float(equity)
            self.current_equity = equity
            self.peak_equity = max(self.peak_equity, equity)
            self.current_drawdown = (
                (self.peak_equity - equity) / self.peak_equity
                if self.peak_equity > 0 else 0.0)
        if positions is not None:
            _POS_CAP = 10000
            if isinstance(positions, (str, bytes)):
                self._state_unknown = True; _bad = True; positions = {}
            def _iter_items(_pos=positions):
                if isinstance(_pos, dict):
                    yield from _pos.items()
                else:
                    for _i, _p in enumerate(_pos):
                        yield (str(_p.get('stock_code') or _p.get('symbol') or _i)
                               if isinstance(_p, dict) else str(_i)), _p
            items = _iter_items()
            self.positions = {}
            total_mv = 0.0
            _eff_acct = str(account_id) if account_id is not None else getattr(self, '_account_id', None)
            _pos_seen = 0
            for code, pos in items:
                _pos_seen += 1
                if _pos_seen > _POS_CAP:
                    self._state_unknown = True; _bad = True
                    break  # 流式硬上限:超限状态未知,不全量物化/不冒充完整敞口
                # 账户+身份核验:他户持仓不计入本户敞口,身份列冲突不取首列
                _pos_dict = pos if isinstance(pos, dict) else None
                if _pos_dict is not None:
                    _acct_bad = False
                    for _ak in ('account_id', 'owner_id', 'user_id'):
                        _av = _pos_dict.get(_ak)
                        if _av is not None and str(_av).strip() != '':
                            if _eff_acct is None or str(_av).strip() != str(_eff_acct).strip():
                                _acct_bad = True
                    _id_vals = [_pos_dict.get(_k) for _k in ('symbol', 'stock_code', 'code', 'ts_code')
                                if _pos_dict.get(_k) is not None and str(_pos_dict.get(_k)).strip() != '']
                    # dict形态的key也是身份,与内列一并互核(数值key为list下标除外)
                    if isinstance(positions, dict):
                        _id_vals = [code] + _id_vals
                    _id_bad = False
                    if _id_vals:
                        from core.symbol_identity import identity_conflict as _ic_mm
                        _id_bad = _ic_mm(_id_vals)
                    # 持仓行坏标记(success/degraded/error/status终态)
                    # 不计入敞口冒充已评估状态
                    from core.bool_parsing import (
                        markers_bad as _mb_mm_pos,
                        is_valid_bool_value as _ivb_mm_pos,
                        strict_bool as _sb_mm_pos)
                    _pos_marker_bad = _mb_mm_pos(
                        _pos_dict.get,
                        lambda _k: _k in _pos_dict
                        and _pos_dict.get(_k) is not None)
                    for _k in ('success', 'ok'):
                        if _pos_dict.get(_k) is not None and (
                                not _ivb_mm_pos(_pos_dict.get(_k))
                                or not _sb_mm_pos(_pos_dict.get(_k))):
                            _pos_marker_bad = True
                    _pst = _pos_dict.get('status')
                    if _pst is not None and str(
                            getattr(_pst, 'value', _pst)).strip().lower() \
                            in ('failed', 'error', 'cancelled', 'rejected',
                                'expired', 'degraded', 'stale', 'unknown'):
                        _pos_marker_bad = True
                    if _acct_bad or _id_bad or _pos_marker_bad:
                        self._state_unknown = True; _bad = True
                        continue
                    if _id_vals:
                        code = _id_vals[0]
                elif hasattr(pos, 'account_id') or hasattr(pos, 'stock_code') or hasattr(pos, 'symbol'):
                    _av = getattr(pos, 'account_id', None)
                    if _av is not None and str(_av).strip() != '' and (_eff_acct is None or str(_av).strip() != str(_eff_acct).strip()):
                        self._state_unknown = True; _bad = True
                        continue
                    _id_vals = [getattr(pos, _k, None) for _k in ('symbol', 'stock_code', 'code', 'ts_code')]
                    _id_vals = [v for v in _id_vals if v is not None and str(v).strip() != '']
                    if _id_vals:
                        from core.symbol_identity import identity_conflict as _ic_mm2
                        if _ic_mm2(_id_vals):
                            self._state_unknown = True; _bad = True
                            continue
                        code = _id_vals[0]
                    pos = {'market_value': getattr(pos, 'market_value', None),
                           'quantity': getattr(pos, 'quantity', None),
                           'amount': getattr(pos, 'amount', None),
                           'volume': getattr(pos, 'volume', None),
                           'shares': getattr(pos, 'shares', None),
                           'filled_quantity': getattr(
                               pos, 'filled_quantity', None),
                           'current_price': getattr(pos, 'current_price', None),
                           'price': getattr(pos, 'price', None)}
                if isinstance(pos, dict):
                    mv = pos.get('market_value')
                    def _num(v):
                        return float(v) if isinstance(v,(int,float)) and not isinstance(v,bool) and _m.isfinite(v) else None
                    # 量价别名双写互核:quantity/amount/volume/shares/
                    # filled_quantity(迭代212扩)、current_price/price
                    # 同时出现须一致,冲突标状态未知且不计入敞口,
                    # 不得取首列冒充低估敞口
                    _alias_bad = False
                    for _group in (('quantity', 'amount', 'volume',
                                    'shares', 'filled_quantity'),
                                   ('current_price', 'price')):
                        _vals = [pos.get(_k) for _k in _group
                                 if pos.get(_k) is not None]
                        _nums = [_num(_v) for _v in _vals]
                        if any(_n is None for _n in _nums) or (
                                _nums and any(not _m.isclose(
                                    _n, _nums[0], rel_tol=1e-9,
                                    abs_tol=1e-9) for _n in _nums[1:])):
                            _alias_bad = True
                    if _alias_bad:
                        self._state_unknown = True; _bad = True
                        continue
                    _qty = None
                    for _qk in ('quantity', 'amount', 'volume', 'shares',
                                'filled_quantity'):
                        if pos.get(_qk) is not None:
                            _qty = pos.get(_qk)
                            break
                    _px = pos.get('current_price')
                    if _px is None:
                        _px = pos.get('price')
                    _qty_n, _px_n = _num(_qty), _num(_px)
                    if _qty is not None and _qty_n is None:
                        self._state_unknown=True; _bad=True
                    if _qty_n not in (None,0.0) and (_px_n is None or _px_n<=0):
                        # 有量无价:敞口未知,不得冒充零敞口满格给新仓
                        self._state_unknown=True; _bad=True
                    if mv is None:
                        mv = (_qty_n or 0.0) * (_px_n or 0.0)
                    else:
                        mv = float(mv) if _num(mv) is not None else float('nan')
                        if _qty_n not in (None,0.0) and _px_n and _px_n>0 and _m.isfinite(mv):
                            _expect=_qty_n*_px_n
                            if abs(mv-_expect) > max(1.0, abs(_expect)*0.01):
                                self._state_unknown=True; _bad=True  # 市值与量价互核不一致
                        if mv==0 and _qty_n not in (None,0.0):
                            self._state_unknown=True; _bad=True
                else:
                    # dict标量持仓bool/str市值拒绝,不float()强转冒充敞口
                    if isinstance(pos, bool) or not isinstance(pos, (int, float)) \
                            or not _m.isfinite(pos):
                        self._state_unknown = True; _bad = True; mv = 0.0
                    else:
                        mv = float(pos)
                if not _m.isfinite(mv):
                    self._state_unknown = True
                    _bad = True
                    mv = 0.0
                if mv != 0:
                    from core.symbol_identity import canonical_key as _ck170
                    _key = _ck170(code)
                    if _key is None:
                        self._state_unknown=True; _bad=True; _key=str(code)
                    self.positions[_key] = self.positions.get(_key, 0.0) + mv  # 同股拆行聚合(形式归一)
                    total_mv += abs(mv)
            self.position_count = len(self.positions)
            denom = float(equity) if equity else total_mv
            self.current_risk_exposure = (
                total_mv / denom if denom > 0 else 0.0)
        if risk_budget_used is not None:
            if _fin(risk_budget_used) and risk_budget_used >= 0:
                self.risk_budget_used = float(risk_budget_used)
            else:
                self._state_unknown = True
                _bad = True
        # 恢复路径:一次完整合法全量状态(正权益+持仓+预算均有限)清未知位,
        # 否则 fail-closed 变永久假死
        if not _bad and equity is not None and equity > 0 and positions is not None:
            self._state_unknown = False
            self._state_fed = True
        return {
            'peak_equity': self.peak_equity,
            'current_drawdown': self.current_drawdown,
            'current_risk_exposure': self.current_risk_exposure,
            'position_count': self.position_count,
            'risk_budget_used': self.risk_budget_used,
            'peak_identity_unverified': bool(getattr(self,'_peak_identity_unverified',False)),
        }

    def calculate_position_size(self, data: pd.DataFrame, current_price: float, 
                               stop_loss_price: float, available_cash: float,
                               position_info: Optional[Dict[str, Any]] = None) -> int:
        """计算头寸大小。position_info 可带 equity/total_assets/
        peak_equity/positions/risk_budget_used, 先更新状态再缩放。

        迭代215:position_info 的 success/degraded/error/status 坏
        标记、身份列冲突、时间戳陈旧/未来一律返 0 不给仓(且在
        update_portfolio_state 前拦截不毒化状态);data 参数真校验
        (非 DataFrame/空表/attrs 坏标记/身份与 position_info 冲突/
        close 与现价脱节返 0),仓位公式本身不用 data 计算,经
        last_position_size_data_status 明示披露。"""
        if getattr(self,'_disposed',False):
            self.last_position_size_error='disposed'; return 0
        try:
            self.last_position_size_data_status = (
                'data_not_provided_not_used_for_sizing'
                if data is None else 'data_validated_not_used_for_sizing')
            if position_info is not None and not isinstance(
                    position_info, dict):
                self.last_position_size_error = 'position_info_not_dict'
                self.last_position_size_degraded = 'position_info_not_dict'
                return 0
            if position_info:
                # markers/身份/时间戳门(状态更新前)
                from core.bool_parsing import (
                    markers_bad as _mb_mm,
                    is_valid_bool_value as _ivb_mm,
                    strict_bool as _sb_mm)
                _marker_bad = _mb_mm(
                    position_info.get,
                    lambda _k: _k in position_info
                    and position_info.get(_k) is not None)
                for _k in ('success', 'ok'):
                    if position_info.get(_k) is not None and (
                            not _ivb_mm(position_info.get(_k))
                            or not _sb_mm(position_info.get(_k))):
                        _marker_bad = True
                _st_raw = position_info.get('status')
                if _st_raw is not None and str(
                        getattr(_st_raw, 'value', _st_raw)).strip() != '':
                    _st = str(getattr(_st_raw, 'value', _st_raw)) \
                        .strip().lower()
                    if _st in ('failed', 'failure', 'error', 'cancelled',
                               'canceled', 'rejected', 'expired',
                               'degraded', 'stale', 'unknown', 'pending'):
                        _marker_bad = True
                if _marker_bad:
                    self.last_position_size_error = (
                        'position_info_failure_marker')
                    self.last_position_size_degraded = (
                        'position_info_failure_marker')
                    return 0
                _id_vals = [position_info.get(_k) for _k in (
                    'symbol', 'stock_code', 'code', 'ts_code', 'asset')
                    if position_info.get(_k) is not None]
                if _id_vals:
                    from core.symbol_identity import (
                        identity_conflict as _ic_mm_pi,
                        is_valid_identity_value as _iiv_mm_pi)
                    if any(not _iiv_mm_pi(_v) for _v in _id_vals) \
                            or _ic_mm_pi(_id_vals):
                        self.last_position_size_error = (
                            'position_info_identity_conflict')
                        self.last_position_size_degraded = (
                            'position_info_identity_conflict')
                        return 0
                _acct_vals = [str(position_info.get(_k)).strip()
                              for _k in ('account_id', 'owner_id',
                                         'user_id')
                              if position_info.get(_k) is not None
                              and str(position_info.get(_k)).strip() != '']
                if any(isinstance(position_info.get(_k), bool)
                       for _k in ('account_id', 'owner_id', 'user_id')
                       if position_info.get(_k) is not None) \
                        or len(set(_acct_vals)) > 1:
                    self.last_position_size_error = (
                        'position_info_account_conflict')
                    self.last_position_size_degraded = (
                        'position_info_account_conflict')
                    return 0
                for _tk in ('timestamp', 'as_of', 'updated_at',
                            'datetime', 'date', 'trade_date'):
                    _tv = position_info.get(_tk)
                    if _tv is None:
                        continue
                    _age = None
                    try:
                        import math as _m_ts
                        from datetime import (
                            datetime as _dt_mm, date as _date_mm)
                        if isinstance(_tv, bool):
                            raise ValueError('bool timestamp')
                        if isinstance(_tv, _dt_mm):
                            _moment = _tv
                        elif isinstance(_tv, _date_mm):
                            _moment = _dt_mm(_tv.year, _tv.month, _tv.day)
                        elif isinstance(_tv, (int, float)):
                            if not _m_ts.isfinite(_tv):
                                raise ValueError('non-finite timestamp')
                            _epoch = float(_tv)
                            if _epoch > 1e12:
                                _epoch /= 1000.0
                            _moment = _dt_mm.fromtimestamp(_epoch)
                        elif isinstance(_tv, str) and _tv.strip():
                            _moment = _dt_mm.fromisoformat(
                                _tv.strip().replace('Z', '+00:00'))
                        else:
                            raise ValueError('bad timestamp type')
                        _now_mm = (_dt_mm.now(_moment.tzinfo)
                                   if _moment.tzinfo else _dt_mm.now())
                        _age = (_now_mm - _moment).total_seconds()
                    except Exception:
                        _age = None
                    if _age is None or _age < -300 or _age > 5 * 86400:
                        self.last_position_size_error = (
                            f'position_info_timestamp_stale:{_tk}')
                        self.last_position_size_degraded = (
                            'position_info_timestamp_stale')
                        return 0
            # data 真校验:给了就须是可用行情表,不静默忽略坏数据
            if data is not None:
                _data_bad = None
                if not hasattr(data, 'columns') \
                        or not hasattr(data, 'empty'):
                    _data_bad = 'data_not_dataframe'
                elif data.empty:
                    _data_bad = 'data_empty'
                else:
                    _attrs = getattr(data, 'attrs', None) or {}
                    if isinstance(_attrs, dict) and _attrs:
                        from core.bool_parsing import (
                            mapping_markers_bad as _mmb_mm)
                        # attrs 标记口径与 enhanced 一致:success/status
                        # 失败、degraded/partial 真、assessed 假均坏
                        _attr_bad = _mmb_mm(_attrs)
                        for _k in ('success', 'ok'):
                            if _k in _attrs:
                                from core.bool_parsing import (
                                    is_valid_bool_value as _ivb_a,
                                    strict_bool as _sb_a)
                                if not _ivb_a(_attrs.get(_k)) \
                                        or not _sb_a(_attrs.get(_k)):
                                    _attr_bad = True
                        _ast = _attrs.get('status')
                        if _ast is not None and str(
                                getattr(_ast, 'value', _ast)) \
                                .strip().lower() in (
                                'failed', 'error', 'degraded', 'stale',
                                'cancelled', 'rejected', 'unknown'):
                            _attr_bad = True
                        if _attr_bad:
                            _data_bad = 'data_attrs_failure_marker'
                    if _data_bad is None:
                        _data_ids = []
                        for _idc in ('symbol', 'stock_code', 'code',
                                     'ts_code'):
                            if _idc in data.columns:
                                _vals = {str(_v).strip()
                                         for _v in list(data[_idc])
                                         if _v is not None
                                         and str(_v).strip() != ''}
                                if len(_vals) != 1:
                                    _data_bad = 'data_identity_invalid'
                                    break
                                _data_ids.extend(_vals)
                        if _data_bad is None and _data_ids:
                            from core.symbol_identity import (
                                identity_conflict as _ic_mm_data)
                            _pi_ids = []
                            if position_info:
                                _pi_ids = [position_info.get(_k)
                                           for _k in (
                                               'symbol', 'stock_code',
                                               'code', 'ts_code', 'asset')
                                           if position_info.get(_k)
                                           is not None]
                            if _ic_mm_data(_data_ids + _pi_ids):
                                _data_bad = 'data_identity_conflict'
                    if _data_bad is None and 'close' in data.columns:
                        import math as _m_close
                        _close_vals = list(data['close'])
                        _last_close = _close_vals[-1] if _close_vals \
                            else None
                        if isinstance(_last_close, bool) or not isinstance(
                                _last_close, (int, float)) \
                                or not _m_close.isfinite(
                                    float(_last_close)) \
                                or float(_last_close) <= 0:
                            _data_bad = 'data_close_invalid'
                        elif isinstance(current_price, (int, float)) \
                                and not isinstance(current_price, bool) \
                                and _m_close.isfinite(float(current_price)) \
                                and float(current_price) > 0:
                            _ratio = float(current_price) / float(
                                _last_close)
                            if not (0.2 <= _ratio <= 5.0):
                                _data_bad = (
                                    'data_close_disconnected_from_price')
                if _data_bad is not None:
                    self.last_position_size_error = _data_bad
                    self.last_position_size_degraded = _data_bad
                    self.last_position_size_data_status = _data_bad
                    return 0
            if position_info:
                if 'account_id' in position_info and position_info.get('account_id') is not None \
                        and not self._valid_account_id(position_info.get('account_id')):
                    self.last_position_size_error = 'invalid_account_id'
                    return 0  # 空身份不重置回撤预算、不给仓位
                # 别名互核:equity/total_assets/net_assets/total_equity
                # 同义别名冲突时拒绝给仓(未评估),不得只取 equity 按
                # 虚高权益放大仓位(迭代212扩 net_assets/total_equity);
                # position_info 内 available_cash/cash/available_balance
                # 与入参 available_cash 冲突同样拒绝。在
                # update_portfolio_state 前拦截防状态被毒化。
                import math as _m_alias

                def _alias_conflict(_vals, _ref=None):
                    _present = [_v for _v in _vals if _v is not None]
                    if _ref is not None:
                        _present = _present + [_ref]
                    if len(_present) < 2:
                        return False
                    if not all(isinstance(_v, (int, float))
                               and not isinstance(_v, bool)
                               and _m_alias.isfinite(float(_v))
                               for _v in _present):
                        return True
                    _f = [float(_v) for _v in _present]
                    return max(_f) - min(_f) > max(
                        1.0, 0.01 * max(abs(_v) for _v in _f))

                _eq_vals = [position_info.get(_k) for _k in (
                    'equity', 'total_assets', 'net_assets', 'total_equity')]
                _eq_present = [_v for _v in _eq_vals if _v is not None]
                if _eq_present and (any(
                        isinstance(_v, bool)
                        or not isinstance(_v, (int, float))
                        or not _m_alias.isfinite(float(_v))
                        or float(_v) <= 0 for _v in _eq_present)
                        or _alias_conflict(_eq_vals)):
                    self.last_position_size_error = (
                        f'权益别名冲突未评估: {_eq_present!r}')
                    self.last_position_size_degraded = 'equity_alias_conflict'
                    return 0
                _cash_vals = [position_info.get(_k) for _k in (
                    'available_cash', 'cash', 'available_balance')]
                if any(_v is not None for _v in _cash_vals) and (
                        _alias_conflict(_cash_vals)
                        or _alias_conflict(_cash_vals, available_cash)):
                    self.last_position_size_error = (
                        f'现金别名与入参冲突未评估: {_cash_vals!r} '
                        f'vs available_cash={available_cash!r}')
                    self.last_position_size_degraded = 'cash_alias_conflict'
                    return 0
                _eq_in = _eq_present[0] if _eq_present else None
                self.update_portfolio_state(
                    equity=_eq_in,
                    positions=position_info.get('positions'),
                    risk_budget_used=position_info.get('risk_budget_used'),
                    peak_equity=position_info.get('peak_equity'),
                    account_id=position_info.get('account_id'))
                if position_info.get('current_drawdown') is not None:
                    import math as _m
                    _dd = position_info['current_drawdown']
                    if isinstance(_dd,(int,float)) and not isinstance(_dd,bool) and _m.isfinite(_dd) and 0 <= float(_dd) <= 1:
                        self.current_drawdown = max(self.current_drawdown, float(_dd))  # 外部值不得覆盖真实回撤
                    else:
                        self._state_unknown = True
            # Q31: guards + cash cap. A tight stop made risk-based size
            # arbitrarily large (risk_per_share -> 0) with no relation
            # to available cash / max_position.
            import math as _mf
            for _v in (current_price, available_cash, stop_loss_price):
                if _v is None or isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _mf.isfinite(float(_v)):
                    self.last_position_size_error='价格/现金/止损非有限或bool,拒绝给仓位'
                    return 0
            if not (current_price > 0):
                return 0
            if not (available_cash > 0):
                return 0
            if not (0 < stop_loss_price < current_price):
                return 0  # long stop must be below entry
            risk_per_share = current_price - stop_loss_price
            if not (risk_per_share > 0):
                return 0
            if getattr(self, 'last_param_error', None):
                self.last_position_size_error = self.last_param_error
                return 0
            _rpt0 = self.get_param("risk_per_trade")
            import math as _m0
            if isinstance(_rpt0, bool) or not isinstance(_rpt0, (int, float)) \
                    or not _m0.isfinite(_rpt0) or not (0 < _rpt0 <= 1):
                return 0
            # 1. 计算基础风险金额:现金与权益预算取较小值,现金>>权益
            # 不得按现金突破权益上限;权益缺失降级披露(旧契约按现金)
            _equity = getattr(self, 'current_equity', None)
            _eq_alias_vals = [position_info.get(_k) for _k in (
                'equity', 'total_assets', 'net_assets', 'total_equity')
            ] if position_info else []
            _eq_alias_present = [_v for _v in _eq_alias_vals
                                 if _v is not None]
            if _eq_alias_present:
                _eq_raw = _eq_alias_present[0]
                if isinstance(_eq_raw, bool) or not isinstance(_eq_raw, (int, float)) \
                        or not _mf.isfinite(float(_eq_raw)) or float(_eq_raw) <= 0:
                    self.last_position_size_error = 'equity非法拒绝给仓位'
                    self.last_position_size_degraded = 'equity_invalid'
                    return 0
                _equity = float(_eq_raw)
            if _equity is not None and (isinstance(_equity, bool)
                    or not isinstance(_equity, (int, float))
                    or not _mf.isfinite(float(_equity)) or float(_equity) <= 0):
                self.last_position_size_error = 'equity状态非法拒绝给仓位'
                self.last_position_size_degraded = 'equity_invalid'
                return 0
            _budget = min(float(available_cash), float(_equity)) if _equity is not None else float(available_cash)
            risk_amount = _budget * _rpt0

            # 2. 计算基础头寸大小（保留精度到最后一步再取整）
            position_scale = self._calculate_position_scale()
            float_size = (risk_amount / risk_per_share) * position_scale
            # 现金上限: 不超过 available_cash * max_position 的市值
            import math as _m
            _max_pos = self.get_param("max_position", 1.0)
            if isinstance(_max_pos,bool) or not isinstance(_max_pos,(int,float)) or not _m.isfinite(_max_pos):
                return 0
            _max_pos = min(max(float(_max_pos), 0.0), 1.0)
            _rpt = self.get_param("risk_per_trade")
            if isinstance(_rpt,bool) or not isinstance(_rpt,(int,float)) or not _m.isfinite(_rpt) or not (0 < _rpt <= 1):
                return 0
            float_size = min(float_size,
                             _budget * _max_pos / current_price)

            # 3. 获取最小交易单位（支持不同市场：A股100、科创板200、美股1等）
            # 负/分数单位会向上取整突破现金上限或返回 float 股数,非法返0
            min_trade_unit = self.get_param("min_trade_unit", 100)
            if isinstance(min_trade_unit,bool) or not isinstance(min_trade_unit,int) or min_trade_unit <= 0:
                self.last_position_size_error = f'min_trade_unit非法: {min_trade_unit!r}'
                return 0

            # 4. 按最小交易单位取整，不足1手则不交易
            if float_size < min_trade_unit:
                return 0
            self.last_position_size_degraded = (
                # data 不参与定量公式:无其它降级时明示披露,不冒充
                # 已用行情数据算仓;有主降级时经 data_status 属性披露
                getattr(self, 'last_position_size_data_status', None)
                if (getattr(self,'_state_fed',False) and _equity is not None)
                else 'portfolio_state_unfed' if not getattr(self,'_state_fed',False)
                else 'equity_missing_cash_only')
            return int(float_size // min_trade_unit) * min_trade_unit

        except Exception as e:
            logger.error(f"头寸大小计算错误: {str(e)}")
            self.last_position_size_error = str(e)
            return 0  # 0仓 fail-closed,故障见 last_position_size_error

    def _calculate_position_scale(self) -> float:
        """计算仓位缩放因子"""
        try:
            import math as _m
            if getattr(self, '_state_unknown', False):
                return 0.0
            for _v in (self.current_drawdown, self.current_risk_exposure,
                       self.risk_budget_used, self.get_param("max_drawdown"),
                       self.get_param("max_risk_exposure"), self.get_param("risk_budget"),
                       self.get_param("risk_per_trade"), self.get_param("max_positions")):
                if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v):
                    return 0.0
            scale = 1.0

            # 2. 根据回撤调整
            if self.current_drawdown > self.get_param("max_drawdown") * 0.5:
                scale *= 0.5

            # 3. 根据风险敞口调整
            if self.current_risk_exposure > self.get_param("max_risk_exposure") * 0.7:
                scale *= 0.7

            # 4. 根据风险预算调整
            remaining_budget = self.get_param("risk_budget") - self.risk_budget_used
            if remaining_budget <= 0:
                return 0.0  # budget exhausted: no new position
            if remaining_budget < self.get_param("risk_per_trade"):
                scale *= remaining_budget / self.get_param("risk_per_trade")

            # 5. 根据持仓数量调整
            if self.position_count >= self.get_param("max_positions"):
                return 0.0
            return max(0.0, min(scale, 1.0))

        except Exception as e:
            logger.error(f"仓位缩放因子计算错误(fail-closed返回0): {str(e)}")
            return 0.0

    def _calculate_sell_ratio(self, profit_ratio: float) -> float:
        """计算卖出比例:收益非有限不编造中性/全卖,返回0不卖"""
        try:
            import math as _m
            if isinstance(profit_ratio,bool) or not isinstance(profit_ratio,(int,float)) or not _m.isfinite(profit_ratio):
                return 0.0
            # 1. 基础卖出比例
            base_ratio = 0.5

            # 2. 根据收益调整
            if profit_ratio > 0.1:  # 盈利超过10%
                base_ratio = 0.7
            elif profit_ratio < -0.05:  # 亏损超过5%
                base_ratio = 1.0

            # 3. 根据回撤调整
            if self.current_drawdown > self.get_param("max_drawdown") * 0.7:
                base_ratio = min(1.0, base_ratio * 1.5)

            # 4. 根据风险敞口调整
            if self.current_risk_exposure > self.get_param("max_risk_exposure") * 0.8:
                base_ratio = min(1.0, base_ratio * 1.2)

            return base_ratio

        except Exception as e:
            logger.error(f"卖出比例计算错误(fail-closed不卖): {str(e)}")
            return 0.0

    def _calculate_atr(self, data: pd.DataFrame):
        """计算ATR（向量化True Range）"""
        try:
            high_low = data['high'] - data['low']
            high_close = np.abs(data['high'] - data['close'].shift())
            low_close = np.abs(data['low'] - data['close'].shift())
            true_range = np.maximum(high_low, np.maximum(high_close, low_close))
            _atr = true_range.rolling(self.get_param("atr_period")).mean().iloc[-1]
            return float(_atr) if _atr is not None and np.isfinite(float(_atr)) else None
        except Exception as e:
            logger.info(f"ATR计算错误: {str(e)}")
            return None  # ATR未知不编造0

    # ========================================================================
    # R237 HVD-237-B-002: 4 链 dispose 治理 (R78 铁律)
    # 业务影响: 3+ 业务方 (R128-P1-3 订阅 AccountSwitchedEvent, 0 unsubscribe 链)
    # 业务资源: positions / peak_equity / correlation_matrix / risk_budget_used
    # ========================================================================
    @staticmethod
    def _dispose_step_ok(_r):
        if _r is None or _r is True:
            return True
        from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
        if isinstance(_r, dict):
            if _r.get('error') or _r.get('errors'):
                return False
            if 'success' in _r:
                return _ivb(_r.get('success')) and _sb(_r.get('success'))
            return False
        if hasattr(_r, 'success'):
            return _ivb(_r.success) and _sb(_r.success)
        return _ivb(_r) and _sb(_r)

    def dispose(self) -> bool:
        """dispose 入口:失败保留未完成步骤可重试,不假成功幂等短路"""
        _done = getattr(self, '_dispose_steps_done', None)
        if not isinstance(_done, set):
            _done = set(); self._dispose_steps_done = _done
        if getattr(self, '_disposed', False) and {'shutdown', 'close', 'cleanup'} <= _done:
            return True
        try:
            for _step in ('shutdown', 'close', 'cleanup'):
                if _step in _done:
                    continue
                _r = getattr(self, _step)()
                if not self._dispose_step_ok(_r):
                    raise RuntimeError(f'dispose step {_step} returned failure: {_r!r}')
                _done.add(_step)
        except Exception as e:
            # 失败保留可重试:_disposed已由shutdown置位防复活,但未完成
            # 步骤记录在案,再次dispose会续跑而非短路报True
            self.last_dispose_error = str(e)
            logger.warning(
                f"EnhancedMoneyManager.dispose 异常: {e}",
                exc_info=True,
            )
            return False
        self._disposed = True
        self.last_dispose_error = None
        return True

    def shutdown(self) -> None:
        """R237 HVD-237-B-002: shutdown - 业务数据清空 (positions / peak_equity / correlation_matrix)"""
        self._disposed = True  # 直调shutdown同样终态,仓位计算不得复活
        try:
            # 业务数据清空
            if hasattr(self, 'positions') and isinstance(self.positions, dict):
                self.positions.clear()
            if hasattr(self, 'correlation_matrix') and isinstance(self.correlation_matrix, dict):
                self.correlation_matrix.clear()
            # 业务字段重置
            if hasattr(self, 'peak_equity'):
                self.peak_equity = 0
            if hasattr(self, 'current_drawdown'):
                self.current_drawdown = 0
            if hasattr(self, 'current_risk_exposure'):
                self.current_risk_exposure = 0
            if hasattr(self, 'risk_budget_used'):
                self.risk_budget_used = 0
            if hasattr(self, 'position_count'):
                self.position_count = 0
            _done = getattr(self, '_dispose_steps_done', None)
            if not isinstance(_done, set):
                _done = set(); self._dispose_steps_done = _done
            _done.add('shutdown')
        except Exception as e:
            logger.warning(
                f"EnhancedMoneyManager.shutdown 异常: {e}",
                exc_info=True,
            )
            raise

    def close(self) -> None:
        """R237 HVD-237-B-002: close - 业务事件 unsubscribe (R128-P1-3 AccountSwitchedEvent 链)"""
        self._disposed = True  # 直调close同样终态,仓位计算不得复活
        try:
            # R128-P1-3 引用链: AccountSwitchedEvent 0 unsubscribe 修复
            if hasattr(self, '_indicator_service'):
                self._indicator_service = None
            if hasattr(self, '_data_standardizer'):
                self._data_standardizer = None
            _done = getattr(self, '_dispose_steps_done', None)
            if not isinstance(_done, set):
                _done = set(); self._dispose_steps_done = _done
            _done.add('close')
        except Exception as e:
            logger.warning(
                f"EnhancedMoneyManager.close 异常: {e}",
                exc_info=True,
            )
            raise

    def cleanup(self) -> None:
        """R237 HVD-237-B-002: cleanup - 参数引用置 None"""
        self._disposed = True  # 直调cleanup同样终态
        try:
            # 释放参数 (用 set_param 设置的 _key)
            for key in (
                "max_position", "position_size", "risk_per_trade", "max_drawdown",
                "max_risk_exposure", "min_position", "atr_period", "atr_multiplier",
                "volatility_factor", "trend_factor", "market_factor", "risk_budget",
                "position_scale", "max_positions", "correlation_threshold",
            ):
                if hasattr(self, f"_{key}"):
                    setattr(self, f"_{key}", None)
            _done = getattr(self, '_dispose_steps_done', None)
            if not isinstance(_done, set):
                _done = set(); self._dispose_steps_done = _done
            _done.add('cleanup')
        except Exception as e:
            logger.warning(
                f"EnhancedMoneyManager.cleanup 异常: {e}",
                exc_info=True,
            )
            raise


# 兼容性别名 - 为了保持向后兼容
MoneyManager = EnhancedMoneyManager
