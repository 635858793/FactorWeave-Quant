import math
import numpy as np
import pandas as pd
from typing import Dict, List, Optional, Tuple
from datetime import datetime
from loguru import logger

class RiskControlStrategy:
    _PARAM_KEYS = frozenset({'stop_loss_pct', 'take_profit_pct'})

    @classmethod
    def _validate_params(cls, params):
        if params is not None and not isinstance(params, dict):
            raise ValueError('RiskControlStrategy params须dict或None')
        _params = params or {}
        _unknown = set(_params) - cls._PARAM_KEYS
        if _unknown:
            raise ValueError(f'RiskControlStrategy未知参数拒绝假应用: {_unknown}')
        for _k in cls._PARAM_KEYS:
            if _k in _params:
                _v = _params[_k]
                if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                        or not math.isfinite(_v) or not (0 < _v < 1):
                    raise ValueError(f'{_k}须(0,1)有限数值: {_v!r}')
        return _params

    def __init__(self, params: Optional[Dict] = None):
        # 深拷贝:构造后外部改原 dict 不得绕校验改止损比例
        import copy as _copy
        self.params = _copy.deepcopy(self._validate_params(params))
        self.last_degraded = None
        self.degraded = False
        self.risk_budget = {}  # 风险预算分配
        self.position_limits = {}  # 持仓限制
        self.hedge_positions = {}  # 对冲头寸
        self.stop_loss_levels = {}  # 止损水平
        self.take_profit_levels = {}  # 止盈水平 (R270: 对称于止损)
        self.risk_metrics_history = []  # 风险指标历史

    def set_params(self, params):
        """受控 setter:校验+深拷贝,坏值抛错不静默吞。"""
        import copy as _copy
        self.params = _copy.deepcopy(self._validate_params(params))
        self.last_degraded = None
        self.degraded = False
        return True

    def _validated_pct(self, key, default=0.05):
        """使用前校验:params 被直接改坏时披露 degraded 并抛错,
        不得吞成 10% 兜底冒充已按配置止损。"""
        try:
            _params = self._validate_params(self.params)
        except ValueError:
            self.last_degraded = f'invalid_params:{key}'
            self.degraded = True
            raise
        return float(_params.get(key, default))

    @staticmethod
    def _market_risk(risk_metrics):
        if not isinstance(risk_metrics, dict):
            return {}
        _mr = risk_metrics.get('market_risk', {})
        return _mr if isinstance(_mr, dict) else {}

    def _level_key(self, asset, position, account_id=None, entry_price=None):
        _dir = 'long' if position > 0 else 'short' if position < 0 else 'flat'
        # 账户键保留类型与 None 哨兵:None≠''、1≠'1'、True≠1,防跨账户串号;
        # 空字符串账户是无效身份,直接拒绝不得与未指定账户共用止损水平
        if isinstance(account_id, str) and not account_id.strip():
            raise ValueError('account_id为空字符串拒绝(与None未指定账户区分)')
        if isinstance(account_id, bool) or type(account_id).__name__ == 'bool_':
            raise ValueError('account_id为bool拒绝')
        if isinstance(account_id, float) and not math.isfinite(account_id):
            raise ValueError('account_id为NaN/Inf拒绝(键不可靠串号)')
        try:
            hash(account_id)
        except TypeError:
            raise ValueError(f'account_id不可哈希拒绝: {type(account_id).__name__}')
        _acct = (type(account_id).__name__, account_id)
        # 资产 canonical:600000 与 600000.SH/SH600000 同键,错市场
        # (000001.SH vs 000001.SZ)不合并;无效/冲突身份拒绝串号
        from core.symbol_identity import a_share_market_code, canonical_key
        _mkt, _code = a_share_market_code(asset)
        if _mkt:
            _asset_key = f'{_code}.{_mkt}'
        else:
            _asset_key = canonical_key(asset)
            if _asset_key is None:
                raise ValueError(f'asset身份无效/冲突拒绝止损键: {asset!r}')
        return (_acct, _asset_key, _dir,
                round(float(entry_price), 8) if entry_price else None)

    @staticmethod
    def _put_level(table, key, value):
        # 容量满不得FIFO静默驱逐有效水平(驱逐后触发走固定5%可能放宽):
        # 拒新写返回False,由调用方结构化degraded保守处理
        if key not in table and len(table) >= 4096:
            return False
        table[key] = value
        return True

    def _metrics_identity_bad(self, asset, risk_metrics):
        """指标身份/新鲜度互核:带symbol须与asset一致,带时间戳须
        不过期(>7天)/不未来(>5分钟);无身份时间戳为旧契约不误杀。
        返回降级原因或None。"""
        if not isinstance(risk_metrics, dict):
            return 'risk_metrics_not_dict'
        from core.bool_parsing import markers_bad as _mb_rc
        for _src in (risk_metrics, self._market_risk(risk_metrics)):
            # 统一标记口径:degraded=1/assessed='false'/error=dict 等
            # 不得漏检后按正常指标算止损;success=False 同理
            if _mb_rc(_src.get, lambda _k: _k in _src):
                return 'risk_metrics_degraded_marker'
            for _k in ('success', 'ok'):
                if _k in _src:
                    from core.bool_parsing import strict_bool as _sb_rc, \
                        is_valid_bool_value as _ivb_rc
                    if not _ivb_rc(_src.get(_k)) or not _sb_rc(_src.get(_k)):
                        return f'risk_metrics_{_k}'
            _ids = [_src.get(_k) for _k in ('symbol','code','stock_code','ts_code','asset')
                    if _src.get(_k) is not None]
            if _ids:
                from core.symbol_identity import is_valid_identity_value as _iiv_rc
                if any(not _iiv_rc(_v) for _v in _ids):
                    return 'risk_metrics_identity_type'
                from core.symbol_identity import symbols_match as _sm_rc
                if any(not _sm_rc(_v, str(asset)) for _v in _ids):
                    return 'risk_metrics_symbol_mismatch'
            # 时间戳别名全核取最旧:新鲜 timestamp 不得掩盖陈旧
            # as_of(首个命中 break 是假新鲜),任一别名无效/未来/
            # 陈旧即降级
            for _k in ('timestamp','as_of','datetime','date','trade_date','updated_at'):
                if _src.get(_k) is not None:
                    if isinstance(_src.get(_k), bool):
                        return 'risk_metrics_timestamp_invalid'
                    try:
                        _ts = pd.Timestamp(_src.get(_k))
                        if pd.isna(_ts):
                            return 'risk_metrics_timestamp_invalid'
                        _now = pd.Timestamp.now(tz=_ts.tz) if _ts.tz is not None else pd.Timestamp.now()
                        _age = (_now - _ts).total_seconds()
                    except Exception:
                        return 'risk_metrics_timestamp_invalid'
                    if _age < -300:
                        return 'risk_metrics_timestamp_future'
                    if _age > 7 * 86400:
                        return 'risk_metrics_stale'
        return None

    def _write_level_monotonic(self, table, asset, position, account_id,
                               price, level, kind):
        """calculate_* 写水平走单调保护:更松覆盖拒绝并返回既有紧水平
        (静默放宽会让已触发止损变未触发);容量满返回计算值+degraded。"""
        _key = self._level_key(asset, position, account_id, price)
        _existing = table.get(_key)
        _prev_degraded = self.last_degraded
        if self._set_level_monotonic(table, _key, level, position, kind):
            if _prev_degraded and not str(_prev_degraded).startswith(
                    f'{kind}_level_'):
                self.last_degraded = _prev_degraded
                self.degraded = True
            return float(level)
        if isinstance(_existing, (int, float)) \
                and not isinstance(_existing, bool) \
                and math.isfinite(float(_existing)):
            return float(_existing)  # 放宽被拒:交付既有紧水平
        self.last_degraded = f'{kind}_level_capacity_full'
        self.degraded = True
        return float(level)

    def calculate_stop_loss(self, asset: str, price: float,
                            position: float, risk_metrics: Dict, account_id=None) -> float:
        """计算动态止损水平"""
        self._validated_pct('stop_loss_pct', 0.05)  # 坏参数抛错,不进10%兜底
        self.last_degraded = None; self.degraded = False
        try:
            if isinstance(price,bool) or isinstance(position,bool) or not math.isfinite(price) or not math.isfinite(position) or price <= 0:
                raise ValueError(f"止损入参非法 price={price!r} position={position!r}")
            market_risk = self._market_risk(risk_metrics)
            volatility = market_risk.get('volatility')
            beta = market_risk.get('beta')
            _id_bad = self._metrics_identity_bad(asset, risk_metrics)
            if _id_bad or not (isinstance(volatility, (int, float)) and not isinstance(volatility,bool) and math.isfinite(volatility)
                    and volatility > 0 and isinstance(beta, (int, float)) and not isinstance(beta,bool)
                    and math.isfinite(beta) and beta != 0):
                self.last_degraded = _id_bad or 'risk_metrics_missing_or_zero_conservative_pct'
                self.degraded = True
                # 风险指标缺失不假设中性:按5%保守止损(与触发兜底同口径)
                _pct = self._validated_pct('stop_loss_pct', 0.05)
                base_stop = price * (1-_pct) if position > 0 else price * (1+_pct) if position < 0 else price
                if position != 0:
                    base_stop = self._write_level_monotonic(
                        self.stop_loss_levels, asset, position, account_id,
                        price, base_stop, 'stop_loss')
                return base_stop
            if position > 0:
                base_stop = max(price * (1 - volatility * abs(beta)), price * 0.80)
            elif position < 0:
                base_stop = min(price * (1 + volatility * abs(beta)), price * 1.20)
            else:
                base_stop = price

            # 方向由持仓符号定: 调整作用于止损距离, 不得把止损价
            # 推过现价到错误一侧 (旧版统一乘系数, 空头熊市反而放宽)
            direction = 1 if position > 0 else -1 if position < 0 else 0
            if direction:
                distance = abs(price - base_stop)
                _limit = self.position_limits.get(asset, None)
                if _limit is None:
                    from core.symbol_identity import symbols_match as _sm_lim
                    _lim_hits = [_v for _k, _v in self.position_limits.items()
                                 if _sm_lim(str(_k), str(asset))]
                    _limit = _lim_hits[0] if len(_lim_hits) == 1 else 1.0
                position_ratio = (abs(position) / _limit
                                  if isinstance(_limit, (int, float))
                                  and math.isfinite(_limit) and _limit > 0 else 1.0)
                if position_ratio > 0.8:
                    distance *= 0.8  # 重仓收紧止损距离
                market_regime = self._detect_market_regime(risk_metrics)
                # 逆势持仓收紧: 多头遇熊 / 空头遇牛
                if market_regime == 'unknown' or \
                        (direction > 0 and market_regime == 'bear') or \
                        (direction < 0 and market_regime == 'bull'):
                    distance *= 0.8  # 状态未知按逆势收紧,不假设中性
                distance = max(distance, price * 0.01)  # 距离地板1%,防零距离入场即触发
                base_stop = price - direction * distance

            if position != 0:
                base_stop = self._write_level_monotonic(
                    self.stop_loss_levels, asset, position, account_id,
                    price, base_stop, 'stop_loss')

            return base_stop

        except Exception as e:
            self.last_degraded = f'stop_loss_fallback:{type(e).__name__}'
            self.degraded = True
            logger.error(f"计算止损水平时出错: {str(e)}")
            if isinstance(price,bool) or not isinstance(price,(int,float)) or not math.isfinite(price) or price <= 0 \
                    or isinstance(position,bool) or not isinstance(position,(int,float)) or not math.isfinite(position):
                raise
            # fallback 用配置比例(默认5%->95不变),不用硬编码10%
            # 交付比配置更松的止损水平(迭代215);配置坏则抛错
            _pct = self._validated_pct('stop_loss_pct', 0.05)
            if position > 0:
                return price * (1 - _pct)
            if position < 0:
                return price * (1 + _pct)
            return float(price)

    def calculate_take_profit(self, asset: str, price: float,
                              position: float, risk_metrics: Dict, account_id=None) -> float:
        """计算动态止盈水平 (R270: 对称于 calculate_stop_loss)"""
        self._validated_pct('take_profit_pct', 0.05)
        self.last_degraded = None; self.degraded = False
        try:
            if isinstance(price,bool) or isinstance(position,bool) or not math.isfinite(price) or not math.isfinite(position) or price <= 0:
                raise ValueError(f"止盈入参非法 price={price!r} position={position!r}")
            market_risk = self._market_risk(risk_metrics)
            volatility = market_risk.get('volatility')
            beta = market_risk.get('beta')
            _id_bad = self._metrics_identity_bad(asset, risk_metrics)
            if _id_bad or not (isinstance(volatility, (int, float)) and not isinstance(volatility,bool) and math.isfinite(volatility)
                    and volatility > 0 and isinstance(beta, (int, float)) and not isinstance(beta,bool)
                    and math.isfinite(beta) and beta != 0):
                self.last_degraded = _id_bad or 'risk_metrics_missing_or_zero_conservative_pct'
                self.degraded = True
                _pct = self._validated_pct('take_profit_pct', 0.05)
                base_tp = price * (1+_pct) if position > 0 else price * (1-_pct) if position < 0 else price
                if position != 0:
                    base_tp = self._write_level_monotonic(
                        self.take_profit_levels, asset, position, account_id,
                        price, base_tp, 'take_profit')
                return base_tp
            if position > 0:
                base_tp = min(price * (1 + volatility * abs(beta)), price * 1.20)
            elif position < 0:
                base_tp = max(price * (1 - volatility * abs(beta)), price * 0.80)
            else:
                base_tp = price

            direction = 1 if position > 0 else -1 if position < 0 else 0
            if direction:
                distance = abs(base_tp - price)
                market_regime = self._detect_market_regime(risk_metrics)
                if (direction > 0 and market_regime == 'bull') or \
                        (direction < 0 and market_regime == 'bear'):
                    distance *= 1.05  # 顺势放宽止盈距离
                distance = max(distance, price * 0.01)
                base_tp = price + direction * distance

            if position != 0:
                base_tp = self._write_level_monotonic(
                    self.take_profit_levels, asset, position, account_id,
                    price, base_tp, 'take_profit')

            return base_tp

        except Exception as e:
            self.last_degraded = f'take_profit_fallback:{type(e).__name__}'
            self.degraded = True
            logger.error(f"计算止盈水平时出错: {str(e)}")
            if isinstance(price,bool) or not isinstance(price,(int,float)) or not math.isfinite(price) or price <= 0 \
                    or isinstance(position,bool) or not isinstance(position,(int,float)) or not math.isfinite(position):
                raise
            # fallback 用配置比例(默认5%->105不变),不用硬编码10%
            _pct = self._validated_pct('take_profit_pct', 0.05)
            if position > 0:
                return price * (1 + _pct)
            if position < 0:
                return price * (1 - _pct)
            return float(price)

    def check_stop_loss_trigger(self, asset: str, position: float,
                                 entry_price: float, current_price: float,
                                 current_time: Optional[datetime] = None, account_id=None) -> Tuple[bool, str]:
        """
        检查是否触发止损（供回测与实盘共同使用）

        Args:
            asset: 资产标识
            position: 当前持仓（正=多头，负=空头）
            entry_price: 入场价格
            current_price: 当前价格
            current_time: 当前时间（可选）

        Returns:
            Tuple[bool, str]: (是否触发止损, 触发原因)
        """
        try:
            if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) for v in (position, entry_price, current_price)):
                return True, "入参非有限,按触发处理需人工核查"
            if position == 0:
                return False, ""
            if entry_price <= 0 or current_price <= 0:
                return True, "价格非正未知,按触发处理需人工核查"

            stop_price = self.stop_loss_levels.get(self._level_key(asset, position, account_id, entry_price))
            if stop_price is None or not math.isfinite(stop_price) or stop_price <= 0 or (position > 0 and stop_price >= entry_price) or (position < 0 and stop_price <= entry_price):
                # R269-D3: 防御兜底 —— 无填充止损水平时按配置比例降级
                # (默认多头 -5% / 空头 +5%), 消除"空 level 恒放行"空转。
                # 注: 动态止损价由 order_executor._fill_stop_loss_level 正常路径填充。
                self.last_degraded = 'stop_loss_level_missing_config_pct'
                self.degraded = True
                _pct = self._validated_pct('stop_loss_pct', 0.05)
                stop_price = entry_price * (1 - _pct) if position > 0 else entry_price * (1 + _pct)

            if position > 0:
                if current_price <= stop_price:
                    loss_pct = (current_price - entry_price) / entry_price
                    return True, f"多头止损触发: 当前价{current_price:.4f} <= 止损价{stop_price:.4f} ({loss_pct:.2%})"
            elif position < 0:
                if current_price >= stop_price:
                    loss_pct = (entry_price - current_price) / entry_price
                    return True, f"空头止损触发: 当前价{current_price:.4f} >= 止损价{stop_price:.4f} ({loss_pct:.2%})"

            return False, ""

        except Exception as e:
            # fail-closed: 检查异常按已触发处置 (拦开仓; 平仓走豁免通道不经此)
            logger.error(f"检查止损触发时出错: {str(e)}")
            return True, f"止损检查异常(fail-closed): {str(e)}"

    def check_take_profit_trigger(self, asset: str, position: float,
                                  entry_price: float, current_price: float,
                                  current_time: Optional[datetime] = None, account_id=None) -> Tuple[bool, str]:
        """
        检查是否触发止盈 (R270: 对称于 check_stop_loss_trigger)

        语义: 已有持仓时, 现价已达止盈目标价 → 应止盈出场而非继续追价开仓,
        触发则拒绝该订单。无填充止盈水平时按固定比例兜底 (+5%/-5%)。

        Returns:
            Tuple[bool, str]: (是否触发止盈, 触发原因)
        """
        try:
            if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) for v in (position, entry_price, current_price)):
                return True, "入参非有限,按触发处理需人工核查"
            if position == 0:
                return False, ""
            if entry_price <= 0 or current_price <= 0:
                return True, "价格非正未知,按触发处理需人工核查"

            tp_price = self.take_profit_levels.get(self._level_key(asset, position, account_id, entry_price))
            if tp_price is None or not math.isfinite(tp_price) or tp_price <= 0 or (position > 0 and tp_price <= entry_price) or (position < 0 and tp_price >= entry_price):
                # 无填充止盈水平时配置比例兜底 (默认多头 +5% / 空头 -5%)
                self.last_degraded = 'take_profit_level_missing_config_pct'
                self.degraded = True
                _pct = self._validated_pct('take_profit_pct', 0.05)
                tp_price = entry_price * (1 + _pct) if position > 0 else entry_price * (1 - _pct)

            if position > 0:
                if current_price >= tp_price:
                    gain_pct = (current_price - entry_price) / entry_price
                    return True, f"多头止盈触发: 当前价{current_price:.4f} >= 止盈价{tp_price:.4f} ({gain_pct:.2%})"
            elif position < 0:
                if current_price <= tp_price:
                    gain_pct = (entry_price - current_price) / entry_price
                    return True, f"空头止盈触发: 当前价{current_price:.4f} <= 止盈价{tp_price:.4f} ({gain_pct:.2%})"

            return False, ""

        except Exception as e:
            logger.error(f"检查止盈触发时出错: {str(e)}")
            return True, f"止盈检查异常(fail-closed): {str(e)}"

    def _set_level_monotonic(self, table, key, level, position, kind,
                             force=False):
        """水平单调保护:同键更松覆盖默认拒绝(紧止损不得被更松水平
        静默覆盖放宽风险;止盈更远同理),显式 force=True 才放行。
        收紧/等值/新键正常写入;拒绝时 degraded 披露。"""
        from core.bool_parsing import strict_bool as _sb_force
        try:
            _force = _sb_force(force)
        except Exception:
            return False
        _existing = table.get(key)
        if not _force and isinstance(_existing, (int, float)) \
                and not isinstance(_existing, bool) \
                and math.isfinite(float(_existing)):
            _tol = 1e-12 * max(1.0, abs(float(_existing)))
            if kind == 'stop_loss':
                _looser = (float(level) < float(_existing) - _tol
                           if position > 0
                           else float(level) > float(_existing) + _tol)
            else:  # take_profit:目标更远=更松(延迟止盈)
                _looser = (float(level) > float(_existing) + _tol
                           if position > 0
                           else float(level) < float(_existing) - _tol)
            if _looser:
                self.last_degraded = f'{kind}_level_loosen_rejected'
                self.degraded = True
                logger.warning(
                    f"{kind}水平更松覆盖拒绝: {_existing} -> {level}"
                    "(显式force=True才放行)")
                return False
        _ok = self._put_level(table, key, float(level))
        if _ok and str(getattr(self, 'last_degraded', '') or '').startswith(
                f'{kind}_level_'):
            self.last_degraded = None
            self.degraded = False
        return _ok

    def set_stop_loss_level(self, asset, position, entry_price, level,
                            account_id=None, force=False):
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
               for v in (position, entry_price, level)):
            return False
        if position == 0 or entry_price <= 0 or level <= 0:
            return False
        if (position > 0 and level >= entry_price) or (position < 0 and level <= entry_price):
            return False
        try:
            _key = self._level_key(asset, position, account_id, entry_price)
        except ValueError:
            return False
        return self._set_level_monotonic(
            self.stop_loss_levels, _key, level, position, 'stop_loss',
            force=force)

    def set_take_profit_level(self, asset, position, entry_price, level,
                              account_id=None, force=False):
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
               for v in (position, entry_price, level)):
            return False
        if position == 0 or entry_price <= 0 or level <= 0:
            return False
        if (position > 0 and level <= entry_price) or (position < 0 and level >= entry_price):
            return False
        try:
            _key = self._level_key(asset, position, account_id, entry_price)
        except ValueError:
            return False
        return self._set_level_monotonic(
            self.take_profit_levels, _key, level, position, 'take_profit',
            force=force)

    def _detect_market_regime(self, risk_metrics: Dict) -> str:
        """检测市场状态"""
        try:
            market_risk = self._market_risk(risk_metrics)
            beta = market_risk.get('beta')
            volatility = market_risk.get('volatility')
            if not (isinstance(beta, (int, float)) and math.isfinite(beta)
                    and isinstance(volatility, (int, float))
                    and math.isfinite(volatility) and volatility >= 0):
                return 'unknown'  # 缺失/NaN 不假设中性市场

            if beta > 1.2 and volatility > 0.25:
                return 'bear'
            elif beta < 0.8 and volatility < 0.15:
                return 'bull'
            else:
                return 'neutral'

        except Exception as e:
            logger.error(f"检测市场状态时出错: {str(e)}")
            return 'unknown'
