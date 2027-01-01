"""
风险管理模块
"""
import numpy as np
import pandas as pd
from loguru import logger
from typing import Dict, Optional, Any
from dataclasses import dataclass, field
from core.config import ConfigManager, config_manager

class RiskManager:
    """风险管理类

    设计债务（TECH_DEBT-001）：持仓三分问题
    本模块通过 self.current_positions: dict 维护了独立的持仓数据结构，
    与 core/position_manager.py 和 core/trading_engine.py 中的持仓数据无同步机制。
    三个模块各自独立维护持仓，可能导致数据不一致。
    建议通过事件总线（EventBus）同步：当任一处持仓变更时，发布
    'position_updated' 事件，由其他两模块订阅并更新。
    """

    def __init__(self):
        """初始化风险管理器"""
        # 纯Loguru架构，移除log_manager依赖
        self.initialized = False

        # 风险控制参数: 单源 core.quant_rules.RISK_LIMITS['backtest']
        from core.quant_rules import risk_limits as _rl
        _lim = _rl('backtest')
        self.max_position_size = _lim['max_total_position_ratio']
        self.max_single_position = _lim['max_single_position_ratio']
        self.stop_loss = 0.05  # 止损比例
        self.max_drawdown = 0.2  # 最大回撤限制

        # 当前状态
        self.current_positions = {}  # 当前持仓
        self.current_equity = 0  # 当前权益
        self.peak_equity = 0  # 最高权益

        # 监控桥接
        self._monitor = None

    def initialize(self) -> bool:
        """初始化风险管理器"""
        if getattr(self, '_disposed', False):
            logger.error("风险管理器已dispose终态,拒绝复活初始化")
            return False
        try:
            # 加载风险控制参数
            self._load_risk_params()

            self.initialized = True
            logger.info("风险管理器初始化成功")
            return True

        except Exception as e:
            self.initialized = False  # 重初始化失败不得保留旧initialized混合参数
            logger.info(f"风险管理器初始化失败: {str(e)}")
            return False

    def _load_risk_params(self):
        """加载风险控制参数"""
        try:
            risk_config = config_manager.get('risk', {})
            if risk_config is None:
                risk_config = {}
            if not isinstance(risk_config, dict):
                raise ValueError(f"risk配置须dict,拒绝静默回退默认: {type(risk_config).__name__}")
            _unknown = set(risk_config) - {'max_position_size','max_single_position','stop_loss','max_drawdown'}
            if _unknown:
                raise ValueError(f"risk配置未知键拒绝假应用: {_unknown}")
            import math as _m
            # 原子化:先全量校验到临时dict,全过才应用;失败不半应用混合新旧
            _new_params = {}
            for _k in ('max_position_size','max_single_position','stop_loss','max_drawdown'):
                _v = risk_config.get(_k, getattr(self, _k))
                if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v) or not (0 < _v <= 1):
                    raise ValueError(f"风险参数非法拒绝初始化: {_k}={_v!r}")
                _new_params[_k] = float(_v)
            for _k, _v in _new_params.items():
                setattr(self, _k, _v)

            logger.info(
                f"风险控制参数加载成功: "
                f"最大持仓比例={self.max_position_size}, "
                f"单股最大持仓={self.max_single_position}, "
                f"止损比例={self.stop_loss}, "
                f"最大回撤={self.max_drawdown}"
            )

        except Exception as e:
            # 配置后端异常与值非法同口径:拒绝初始化,不假健康用默认
            logger.error(f"加载风险控制参数失败: {str(e)}")
            raise

    def reset(self) -> None:
        """Q32: clear per-run state (positions/equity/peak) so a reused
        manager does not judge a new backtest against the previous
        run's peak equity. Config parameters are kept."""
        self.current_positions = {}
        self.current_equity = 0
        self.peak_equity = 0

    def check_trade(self, signal: float, price: float, current_equity: float,
                    is_closing: bool = False,
                    stock_code: str = 'backtest', amount: float = None,
                    external_position_amount: float = None) -> bool:
        """回测引擎集成的交易风险检查（简化接口）

        Args:
            signal: 交易信号值 (1=买入, -1=卖出, 0=持仓)
            price: 当前价格
            current_equity: 当前权益

        Returns:
            bool: 是否通过风险检查
        """
        try:
            is_closing = __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(is_closing)  # 字符串'false'不得冒充平仓放行
            # 身份入口门:空/None/bool/数值/NaN字符串不得当合法标的放行
            # (含平仓路径,平仓复用同一身份校验);默认占位'backtest'为
            # 非空规范字符串仍合法,不误杀无代码回测调用方。
            if not isinstance(stock_code, str) or not stock_code.strip() \
                    or stock_code.strip().lower() in ('nan', 'none', '<na>', 'nat', 'true', 'false'):
                return False
            from core.symbol_identity import canonical_key as _ck
            if _ck(stock_code) is None:
                return False
            stock_code = stock_code.strip()
            # 代码身份规范化:裸码与带后缀同标的聚合查持仓/限额,错市场不合并;
            # 重复身份键(600000+600000.SH)聚合后判平仓,不阻断平仓
            from core.symbol_identity import symbols_match as _sm
            _matched=[_k for _k in list(self.current_positions)
                      if isinstance(_k, str) and _sm(_k, stock_code)]
            import math as _mv
            import numbers as _num
            # 信号只接受精确 -1/0/1:分数信号(0.001)不得当买入开仓,
            # bool/字符串强转一律拒绝;numpy 数值标量合法。
            if isinstance(signal, bool) or type(signal).__name__ == 'bool_' \
                    or not isinstance(signal, _num.Real) \
                    or not _mv.isfinite(float(signal)) \
                    or float(signal) not in (-1.0, 0.0, 1.0):
                return False
            signal = int(float(signal))
            for _v in (price, current_equity):
                if isinstance(_v, bool) or type(_v).__name__ == 'bool_' \
                        or not isinstance(_v, _num.Real) or not _mv.isfinite(float(_v)):
                    return False
            if amount is not None and (isinstance(amount, bool) or not isinstance(amount, (int, float))
                                       or not _mv.isfinite(amount) or amount <= 0):
                return False
            if external_position_amount is not None and (
                    isinstance(external_position_amount, bool)
                    or not isinstance(external_position_amount, (int, float))
                    or not _mv.isfinite(external_position_amount)
                    or external_position_amount == 0):
                return False
            if signal != 0 and price <= 0:
                return False  # 负价/零价平仓豁免不放行
            if signal == 0:
                return True
            # 聚合本地持仓(同标的多形式键求和);任一量未知=聚合未知
            _agg_amt = None; _agg_bad = False
            if _matched:
                _agg_amt = 0.0
                for _k in _matched:
                    _p = self.current_positions.get(_k)
                    _pa = _p.get('amount') if isinstance(_p, dict) else _p
                    if isinstance(_pa, bool) or not isinstance(_pa, (int, float)) \
                            or not _mv.isfinite(_pa):
                        _agg_bad = True; break
                    _agg_amt += float(_pa)
                if _agg_bad:
                    _agg_amt = None
            def _close_dir(_pos_amt):
                return _pos_amt is not None and _pos_amt != 0 and \
                    ((signal < 0 and _pos_amt > 0) or (signal > 0 and _pos_amt < 0))
            _local_close = _close_dir(_agg_amt) and \
                (amount is None or amount <= abs(_agg_amt) * 1.000001)
            # 无本地持仓的明示平仓:amount必填+可核验外部持仓量+权益为正,
            # 否则开仓单可借 is_closing 无量放行。本地聚合平仓不误杀。
            _ext_close = False; _ext_excess = None
            if is_closing and not _matched:
                if amount is None or current_equity <= 0 \
                        or not _close_dir(external_position_amount):
                    return False
                if amount <= abs(float(external_position_amount)) * 1.000001:
                    _ext_close = True
                else:
                    _ext_excess = amount - abs(float(external_position_amount))
            _verified_close = _local_close or _ext_close
            if getattr(self, '_disposed', False):
                return bool(_verified_close)  # dispose终态不复活,已核验平仓放行
            if not self.initialized:
                # 未初始化先真初始化(加载校验参数),失败拒绝开仓
                if not self.initialize():
                    return bool(_verified_close)

            import math as _mf
            if isinstance(current_equity,(int,float)) and not isinstance(current_equity,bool) and _mf.isfinite(float(current_equity)):
                self.current_equity = current_equity
                _peak = getattr(self,'peak_equity',0) or 0
                self.peak_equity = max(_peak, current_equity) if _mf.isfinite(float(_peak)) else current_equity

            # Q32: risk rules gate OPENING only. Blocking a close
            # (drawdown/stop-loss checks returning False on a sell)
            # traps the position in exactly the loss it must exit.
            _closing_offset = 0.0  # 平仓抵消的存量敞口,投后限额不双计
            if _matched and signal != 0:
                if _agg_amt is None or _agg_amt == 0:
                    # 持仓量未知/聚合为零:冲突只拦开仓;明示平仓且外部量
                    # 可核验时按外部量判,否则拒绝(不把未知当平仓全放行)
                    if is_closing and amount is not None and current_equity > 0 \
                            and _close_dir(external_position_amount) \
                            and amount <= abs(float(external_position_amount)) * 1.000001:
                        return True
                    return False
                if _close_dir(_agg_amt):
                    _close_amt = abs(float(_agg_amt))
                    if amount is None or amount <= _close_amt * 1.000001:
                        return True
                    _closing_offset = _close_amt
                    amount = amount - _close_amt
            elif is_closing and signal != 0:
                if _ext_close:
                    return True
                # 超外部持仓部分按开仓核 excess(已在上方校验 amount/权益/外部量)
                _closing_offset = abs(float(external_position_amount))
                amount = _ext_excess

            # signal<0 且无多头持仓 = 开空, 按 short 受限额 (旧版当 sell 全放行)
            if amount is None:
                logger.warning("check_trade开仓未传amount,拒绝")
                return False
            import math as _m
            if not all(_m.isfinite(float(x)) for x in (signal, price, current_equity, amount)) \
                    or price <= 0 or current_equity <= 0 or amount <= 0:
                logger.warning("check_trade参数非有限/非正,拒绝开仓")
                return False
            signal_type = 'buy' if signal > 0 else 'short'
            signal_dict = {
                'type': signal_type,
                'stock_code': stock_code,
                'amount': amount,
                'price': price
            }

            if not self._check_position_limit(signal_dict,
                                              closing_offset=_closing_offset):
                return False

            if not self._check_stop_loss(signal_dict):
                return False

            if not self._check_drawdown():
                return False

            return True

        except Exception as e:
            logger.error(f"回测交易风险检查失败: {str(e)}")
            return False

    def _check_position_limit(self, signal: Dict, closing_offset: float = 0.0) -> bool:
        """投后仓位检查 (批次7): 总仓含本单、开空同受限额。

        旧版: 总仓只看存量不含本单 (首笔/临界单全放行), 且只查
        buy, 开空无限额。现 buy/short 均按投后绝对敞口核单股+总仓。
        """
        try:
            if signal['type'] not in ('buy', 'short'):
                return True
            if self.current_equity <= 0:
                logger.warning("当前权益为零或负数, 拒绝开仓")
                return False
            amount = abs(float(signal.get('amount', 0) or 0))
            if amount <= 0:
                return False
            import math as _m
            def _amt(pos):
                _v = abs(float(pos.get('amount', 0) if isinstance(pos, dict) else pos or 0))
                if not _m.isfinite(_v):
                    raise ValueError('持仓金额非有限,敞口未知拒绝开仓')
                return _v
            if not _m.isfinite(float(self.current_equity)) or not _m.isfinite(float(amount)):
                return False
            for _lim in (self.max_position_size, self.max_single_position):
                if isinstance(_lim,bool) or not isinstance(_lim,(int,float)) or not _m.isfinite(float(_lim)) or not (0 < float(_lim) <= 1):
                    return False  # 限额NaN/越域比较恒假不得放行
            if isinstance(closing_offset, bool) or not isinstance(closing_offset, (int, float)) \
                    or not _m.isfinite(float(closing_offset)) or closing_offset < 0:
                return False
            # 投后敞口:平仓抵消存量后加 excess,不得存量+excess 双计
            total_existing = sum(_amt(pos) for pos in self.current_positions.values())
            if (max(total_existing - closing_offset, 0.0) + amount) / self.current_equity > self.max_position_size:
                logger.warning("投后总仓超过最大持仓比例限制")
                return False
            stock_code = signal['stock_code']
            from core.symbol_identity import symbols_match as _sm2
            current_amount = sum(_amt(_p) for _k,_p in self.current_positions.items() if _sm2(str(_k),str(stock_code)))
            if (max(current_amount - closing_offset, 0.0) + amount) / self.current_equity > self.max_single_position:
                logger.warning("投后单股超过最大持仓比例限制")
                return False
            return True
        except Exception as e:
            logger.error(f"检查持仓限制失败: {e}")
            return False

    def _check_stop_loss(self, signal: Dict) -> bool:
        """止损检查: 只拦开仓加仓方向, 平仓永不拦截 (批次7)。

        buy 加仓多头且浮亏已超止损线 -> 拒绝继续加仓;
        short 加仓空头且浮亏超线 -> 拒绝。sell/cover 平仓直接放行
        (旧版 sell 浮亏超线返回 False, 把止损平仓本身拦死)。
        """
        try:
            if signal['type'] in ('sell', 'cover'):
                return True
            import math as _mt
            if isinstance(self.stop_loss, bool) or not isinstance(self.stop_loss, (int, float)) \
                    or not _mt.isfinite(float(self.stop_loss)) \
                    or not (0 < float(self.stop_loss) <= 1):
                logger.warning("stop_loss阈值非有限/越域,拒绝开仓")
                return False
            stock_code = signal['stock_code']
            from core.symbol_identity import symbols_match as _sm3
            _mk=[_k for _k in self.current_positions if _sm3(str(_k),str(stock_code))]
            if not _mk:
                return True
            # 重复身份键聚合:量求和、成本按量加权;任一未知拒绝加仓
            _amt_sum = 0.0; _cost_num = 0.0; _cost_den = 0.0
            for _k in _mk:
                _pd = self.current_positions[_k]
                if isinstance(_pd, dict):
                    _ac, _pa = _pd.get('avg_cost', 0), _pd.get('amount', 0)
                else:
                    _ac = float(_pd) if _pd else 0; _pa = _ac
                if isinstance(_ac,bool) or not isinstance(_ac,(int,float)) or not _mt.isfinite(float(_ac)) \
                        or isinstance(_pa,bool) or not isinstance(_pa,(int,float)) or not _mt.isfinite(float(_pa)):
                    return False
                _amt_sum += float(_pa)
                if float(_pa) != 0 and float(_ac) > 0:
                    _cost_num += float(_ac) * abs(float(_pa)); _cost_den += abs(float(_pa))
            pos_amount = _amt_sum
            avg_cost = (_cost_num / _cost_den) if _cost_den > 0 else 0
            import math as _m
            if isinstance(avg_cost,bool) or not isinstance(avg_cost,(int,float)) or not _m.isfinite(float(avg_cost)) or not isinstance(pos_amount,(int,float)) or isinstance(pos_amount,bool) or not _m.isfinite(float(pos_amount)) or avg_cost <= 0:
                logger.warning(f"持仓成本未知,拒绝加仓: {stock_code}")
                return False
            # 持仓符号与开仓方向不一致 = 反向开仓, 不受原仓止损线拦截
            if signal['type'] == 'buy' and pos_amount < 0:
                return True
            if signal['type'] == 'short' and pos_amount > 0:
                return True
            profit_ratio = (signal['price'] - avg_cost) / avg_cost
            if signal['type'] == 'short':
                if profit_ratio >= self.stop_loss:
                    logger.warning(f"触发做空止损, 拒绝加仓: {stock_code} {profit_ratio:.2%}")
                    return False
                return True
            if profit_ratio <= -self.stop_loss:
                logger.warning(f"触发止损, 拒绝加仓: {stock_code} {profit_ratio:.2%}")
                return False
            return True
        except Exception as e:
            logger.error(f"检查止损失败: {e}")
            return False

    def _check_drawdown(self) -> bool:
        """检查回撤"""
        try:
            import math as _m
            if isinstance(self.max_drawdown, bool) or not isinstance(self.max_drawdown, (int, float)) \
                    or not _m.isfinite(float(self.max_drawdown)) \
                    or not (0 < float(self.max_drawdown) <= 1):
                logger.warning("max_drawdown阈值非有限/越域,拒绝开仓")
                return False
            if isinstance(self.current_equity, bool) or isinstance(self.peak_equity, bool) \
                    or not _m.isfinite(float(self.current_equity)) or not _m.isfinite(float(self.peak_equity)):
                logger.warning("权益/峰值非有限,回撤未知拒绝开仓")
                return False
            if self.current_equity > self.peak_equity:
                self.peak_equity = self.current_equity

            if self.peak_equity > 0:
                drawdown = (self.peak_equity -
                            self.current_equity) / self.peak_equity

                # 检查是否超过最大回撤限制
                if drawdown >= self.max_drawdown:
                    logger.warning("超过最大回撤限制")
                    return False

            return True

        except Exception as e:
            logger.error(f"检查回撤失败: {str(e)}")
            return False

    def dispose(self) -> bool:
        """释放资源 (HVD-241-P0-C-3, R78 4 链标准)

        Why: 纯内存状态类, 双宿主 (backtest 引擎 unified_backtest_engine.py:248 +
             backtest_widget.py:1877) 均无清理调用 → 一致性/防御性治理
             (R241-C 子智能体 100% 确认, 非泄漏源)
        Fix: _disposed 幂等短路 + 清空 current_positions + initialized 置 False
             + 解除 _monitor 引用; 失败仅 warning 不抛 (R8 铁律 #7)
        TDD: tests/test_r241_p0c_dispose_chains_tools_cache.py T05/T06
        """
        if getattr(self, '_disposed', False):
            return True
        try:
            self.current_positions = {}
            self.initialized = False
            self._monitor = None
            self._disposed = True
            logger.info("RiskManager disposed")
        except Exception as e:
            logger.warning(f"RiskManager dispose 失败: {e}")
            return False
        return True


class TradeOrchestrator:
    """
    [R269-D3 REMOVED] 死代码删除 (2026-08-09)

    本类为半成品死代码, 判定依据 (深度调研 + 源码行号交叉验证):
    - 全仓库零调用点: grep `TradeOrchestrator` 仅命中本文件自身定义与日志字符串。
    - 依赖的 `TradingInstruction` 类型全仓库无定义 (无 import/class/dataclass),
      即使被调用, orchestrate 构造 TradingInstruction 时必抛 NameError → 必返回 None。
    - 其价值已由 R269-D3 复活的三组件完整承接: AdaptiveStopLoss (core/stop_loss.py)、
      AdaptiveTakeProfit (core/take_profit.py)、EnhancedMoneyManager (core/money_manager.py)
      现由活服务 PositionRiskMonitor (core/trading/position_risk_monitor.py) 集成,
      并已注册容器 (service_bootstrap) + 接入订单风控链路 (order_executor._fill_stop_loss_level)。
    """
