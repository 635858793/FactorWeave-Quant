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
                    if _acct_bad or _id_bad:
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
                           'current_price': getattr(pos, 'current_price', None)}
                if isinstance(pos, dict):
                    mv = pos.get('market_value')
                    _qty = pos.get('quantity', pos.get('amount'))
                    _px = pos.get('current_price', pos.get('price'))
                    def _num(v):
                        return float(v) if isinstance(v,(int,float)) and not isinstance(v,bool) and _m.isfinite(v) else None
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
        peak_equity/positions/risk_budget_used, 先更新状态再缩放。"""
        if getattr(self,'_disposed',False):
            self.last_position_size_error='disposed'; return 0
        try:
            if position_info:
                if 'account_id' in position_info and position_info.get('account_id') is not None \
                        and not self._valid_account_id(position_info.get('account_id')):
                    self.last_position_size_error = 'invalid_account_id'
                    return 0  # 空身份不重置回撤预算、不给仓位
                self.update_portfolio_state(
                    equity=(position_info.get('equity') if position_info.get('equity') is not None else position_info.get('total_assets')),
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
            if position_info and (position_info.get('equity') is not None
                                  or position_info.get('total_assets') is not None):
                _eq_raw = position_info.get('equity') if position_info.get('equity') is not None else position_info.get('total_assets')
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
                None if (getattr(self,'_state_fed',False) and _equity is not None)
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
