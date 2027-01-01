import asyncio
import math
import numpy as np
import pandas as pd
from typing import Dict, List, Optional, Tuple, Any, Union, Callable
from datetime import datetime, timedelta
from dataclasses import dataclass, field
from enum import Enum
from loguru import logger
import json
import pickle
from utils.safe_pickle import safe_load
from collections import deque
import statistics
from sklearn.ensemble import RandomForestRegressor
from sklearn.preprocessing import StandardScaler
import warnings
warnings.filterwarnings('ignore')

from .advanced_risk_control_service import MarketRegime


class AdjustmentStrategy(Enum):
    """调整策略"""
    CONSERVATIVE = "conservative"  # 保守调整
    AGGRESSIVE = "aggressive"     # 激进调整
    ADAPTIVE = "adaptive"         # 自适应调整
    RULE_BASED = "rule_based"     # 基于规则
    ML_BASED = "ml_based"         # 基于机器学习


class AdjustmentTrigger(Enum):
    """调整触发条件"""
    TIME_BASED = "time_based"           # 基于时间
    RISK_THRESHOLD = "risk_threshold"   # 基于风险阈值
    MARKET_REGIME_CHANGE = "regime_change"  # 市场状态变化
    PERFORMANCE_DEGRADATION = "perf_degradation"  # 性能下降
    VOLATILITY_SPIKE = "volatility_spike"  # 波动率激增


@dataclass
class AdjustmentRule:
    """调整规则"""
    name: str
    trigger: AdjustmentTrigger
    condition: Callable[[Dict], bool]
    action: Callable[[Dict], Dict[str, float]]
    priority: int = 1
    enabled: bool = True
    cooldown_period: int = 300  # 冷却时间（秒）
    last_triggered: Optional[datetime] = None
    def __post_init__(self):
        from core.bool_parsing import strict_bool as _sb
        self.enabled = _sb(self.enabled)


@dataclass
class AdjustmentHistory:
    """调整历史记录"""
    timestamp: datetime
    strategy: AdjustmentStrategy
    trigger: AdjustmentTrigger
    before_params: Dict[str, float]
    after_params: Dict[str, float]
    market_conditions: Dict[str, Any]
    performance_impact: Optional[float]
    success: bool
    notes: str = ""


@dataclass
class PerformanceMetrics:
    """性能指标"""
    timestamp: datetime
    risk_score: float
    return_rate: float
    volatility: float
    sharpe_ratio: float
    max_drawdown: float
    win_rate: float
    avg_trade_return: float



# 参数值域:乘数下界>0(0 乘数=风险预算清零假调整),与 execute/predict/load 同口径
_PARAM_BOUNDS = {
    'risk_budget_multiplier': (0.1, 2.0),
    'position_limit_multiplier': (0.1, 2.0),
    'stop_loss_adjustment': (-0.5, 0.5),
    'hedge_ratio_adjustment': (-1.0, 1.0),
    'market_regime_adjustment': (0.1, 2.0),
    'volatility_threshold': (0.0, 1.0),
    'correlation_threshold': (0.0, 1.0),
    'liquidity_threshold': (0.0, 1.0),
}
_MAX_RULES = 100


def _finite_num(v):
    return not isinstance(v, bool) and isinstance(v, (int, float)) \
        and math.isfinite(float(v))


def _naive_local(dt):
    return dt.astimezone().replace(tzinfo=None) if dt.tzinfo else dt


def _rule_problem(rule):
    """规则结构校验:返回问题描述或 None。priority/cooldown/trigger/
    callable/enabled 任一非法即不可执行,不静默排序/触发。"""
    from core.bool_parsing import is_valid_bool_value as _ivb
    if not isinstance(getattr(rule, 'name', None), str) or not rule.name.strip():
        return 'rule_name_invalid'
    if not isinstance(getattr(rule, 'trigger', None), AdjustmentTrigger):
        return 'rule_trigger_invalid'
    if not callable(getattr(rule, 'condition', None)):
        return 'rule_condition_not_callable'
    if not callable(getattr(rule, 'action', None)):
        return 'rule_action_not_callable'
    _pr = getattr(rule, 'priority', None)
    if isinstance(_pr, bool) or not isinstance(_pr, int) or not (0 <= _pr <= 1000):
        return 'rule_priority_invalid'
    _cd = getattr(rule, 'cooldown_period', None)
    if not _finite_num(_cd) or not (0 <= float(_cd) <= 86400 * 30):
        return 'rule_cooldown_invalid'
    if not _ivb(getattr(rule, 'enabled', None)):
        return 'rule_enabled_invalid'
    _lt = getattr(rule, 'last_triggered', None)
    if _lt is not None and not isinstance(_lt, datetime):
        return 'rule_last_triggered_invalid'
    return None


def _condition_true(rule, market_conditions):
    """condition 严格 bool:"false" 不触发,歧义值抛错按未评估处理。"""
    from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
    _r = rule.condition(market_conditions)
    if not _ivb(_r):
        raise ValueError(f'condition 返回非 bool: {_r!r}')
    return _sb(_r)


def _cooldown_remaining(rule, now=None):
    """剩余冷却秒数;未来戳(>60s)视为未冷却完返回 inf,不清除毒化戳。"""
    _lt = getattr(rule, 'last_triggered', None)
    if _lt is None:
        return 0.0
    _now = now or datetime.now()
    _age = (_now - _naive_local(_lt)).total_seconds()
    if _age < -60:
        return float('inf')
    return max(0.0, float(rule.cooldown_period) - max(0.0, _age))


def _validate_performance_metric(metrics):
    """性能指标域校验(入队前):返回问题或 None。"""
    if metrics is None or isinstance(metrics, dict):
        return 'metric_not_object'
    _ts = getattr(metrics, 'timestamp', None)
    if not isinstance(_ts, datetime):
        return 'metric_timestamp_invalid'
    if (_naive_local(_ts) - datetime.now()).total_seconds() > 60:
        return 'metric_timestamp_future'
    _domains = {'risk_score': (0.0, 1.0), 'return_rate': (-1.0, 10.0),
                'volatility': (0.0, 10.0), 'sharpe_ratio': (-100.0, 100.0),
                'max_drawdown': (-1.0, 1.0), 'win_rate': (0.0, 1.0),
                'avg_trade_return': (-1.0, 10.0)}
    for _f, (_lo, _hi) in _domains.items():
        _v = getattr(metrics, _f, None)
        if not _finite_num(_v) or not (_lo <= float(_v) <= _hi):
            return f'metric_{_f}_invalid'
    return None


class DynamicRiskAdjustmentEngine:
    """动态风险参数调整引擎"""
    
    def __init__(self, initial_params: Dict[str, float] = None):
        import copy as _copy, math as _m
        if initial_params is not None:
            if not isinstance(initial_params, dict) or any(
                    isinstance(v,bool) or not isinstance(v,(int,float)) or not _m.isfinite(v)
                    for v in initial_params.values()):
                raise ValueError(f"initial_params非法: {initial_params!r}")
            initial_params = _copy.deepcopy(initial_params)
        self.base_params = initial_params or {
            'risk_budget_multiplier': 1.0,
            'position_limit_multiplier': 1.0,
            'stop_loss_adjustment': 0.0,
            'hedge_ratio_adjustment': 0.0,
            'market_regime_adjustment': 1.0,
            'volatility_threshold': 0.2,
            'correlation_threshold': 0.7,
            'liquidity_threshold': 0.1
        }
        
        # 当前参数
        self.current_params = self.base_params.copy()
        
        # 调整历史
        self.adjustment_history = deque(maxlen=1000)
        
        # 性能指标历史
        self.performance_history = deque(maxlen=500)
        
        # 调整规则
        self.adjustment_rules = []
        
        # 调整策略
        self.current_strategy = AdjustmentStrategy.ADAPTIVE
        
        # 机器学习模型
        self.ml_models = {}
        self.scalers = {}
        
        # 反馈学习
        self.learning_rate = 0.01
        self.adaptation_window = 100  # 适应窗口大小
        
        # 冷却管理
        self.cooldown_tracker = {}
        # 最近一次评估出处: 缺字段/异常时 assessed=False, 不与已评估低风险混同
        self.last_evaluation = {'assessed': False, 'missing_fields': [], 'error': None}
        
        # 初始化默认规则
        self._initialize_default_rules()
        
        # 初始化机器学习模型
        self._initialize_ml_models()
    
    def _initialize_default_rules(self):
        """初始化默认调整规则"""
        
        # 规则1: 高风险时降低风险预算
        def high_risk_rule(market_conditions):
            # 缺失/非有限不默认 0 低风险: 未评估不触发也不冒充安全
            risk_score = market_conditions.get('risk_score')
            return (isinstance(risk_score, (int, float)) and math.isfinite(risk_score)
                    and risk_score > 0.8)
        
        def high_risk_action(market_conditions):
            return {
                'risk_budget_multiplier': max(0.5, self.current_params['risk_budget_multiplier'] * 0.8),
                'position_limit_multiplier': max(0.6, self.current_params['position_limit_multiplier'] * 0.85),
                'stop_loss_adjustment': self.current_params['stop_loss_adjustment'] + 0.02
            }
        
        self.adjustment_rules.append(AdjustmentRule(
            name="high_risk_reduction",
            trigger=AdjustmentTrigger.RISK_THRESHOLD,
            condition=high_risk_rule,
            action=high_risk_action,
            priority=1,
            cooldown_period=600
        ))
        
        # 规则2: 波动率激增时调整
        def volatility_spike_rule(market_conditions):
            current_vol = market_conditions.get('volatility')
            historical_vol = market_conditions.get('historical_volatility')
            if not all(isinstance(v, (int, float)) and math.isfinite(v)
                       for v in (current_vol, historical_vol)):
                return False  # 缺字段未评估, 不以 0/0.2 先验判定无激增
            return historical_vol > 0 and current_vol > historical_vol * 1.5
        
        def volatility_spike_action(market_conditions):
            return {
                'volatility_threshold': min(0.4, self.current_params['volatility_threshold'] * 1.2),
                'stop_loss_adjustment': self.current_params['stop_loss_adjustment'] + 0.015
            }
        
        self.adjustment_rules.append(AdjustmentRule(
            name="volatility_spike_adjustment",
            trigger=AdjustmentTrigger.VOLATILITY_SPIKE,
            condition=volatility_spike_rule,
            action=volatility_spike_action,
            priority=2,
            cooldown_period=300
        ))
        
        # 规则3: 市场状态变化时调整
        def regime_change_rule(market_conditions):
            current_regime = market_conditions.get('market_regime')
            previous_regime = market_conditions.get('previous_market_regime')
            return (current_regime is not None and previous_regime is not None
                    and current_regime != previous_regime)
        
        def regime_change_action(market_conditions):
            regime = market_conditions.get('market_regime')
            adjustments = {}
            
            if regime == MarketRegime.VOLATILE.value:
                adjustments = {
                    'risk_budget_multiplier': 0.7,
                    'position_limit_multiplier': 0.8,
                    'hedge_ratio_adjustment': 0.15
                }
            elif regime == MarketRegime.BEAR.value:
                adjustments = {
                    'risk_budget_multiplier': 0.8,
                    'position_limit_multiplier': 0.9,
                    'hedge_ratio_adjustment': 0.1
                }
            elif regime == MarketRegime.BULL.value:
                adjustments = {
                    'risk_budget_multiplier': 1.1,
                    'position_limit_multiplier': 1.05,
                    'hedge_ratio_adjustment': -0.05
                }
            
            return adjustments
        
        self.adjustment_rules.append(AdjustmentRule(
            name="regime_change_adjustment",
            trigger=AdjustmentTrigger.MARKET_REGIME_CHANGE,
            condition=regime_change_rule,
            action=regime_change_action,
            priority=3,
            cooldown_period=1800
        ))
        
        # 规则4: 性能下降时调整
        def performance_degradation_rule(market_conditions):
            if len(self.performance_history) < 10:
                return False
            
            recent_returns = [p.return_rate for p in list(self.performance_history)[-5:]]
            historical_returns = [p.return_rate for p in list(self.performance_history)[-20:-5]]
            
            if not historical_returns:
                return False
            
            avg_recent = statistics.mean(recent_returns)
            avg_historical = statistics.mean(historical_returns)
            
            return avg_recent < avg_historical * 0.8  # 最近表现比历史差20%
        
        def performance_degradation_action(market_conditions):
            return {
                'risk_budget_multiplier': max(0.6, self.current_params['risk_budget_multiplier'] * 0.9),
                'position_limit_multiplier': max(0.7, self.current_params['position_limit_multiplier'] * 0.95)
            }
        
        self.adjustment_rules.append(AdjustmentRule(
            name="performance_degradation_adjustment",
            trigger=AdjustmentTrigger.PERFORMANCE_DEGRADATION,
            condition=performance_degradation_rule,
            action=performance_degradation_action,
            priority=4,
            cooldown_period=900
        ))
        
        logger.info(f"初始化了 {len(self.adjustment_rules)} 个调整规则")
    
    def _initialize_ml_models(self):
        """初始化机器学习模型"""
        try:
            # 参数调整预测模型
            self.ml_models['param_adjustment'] = RandomForestRegressor(
                n_estimators=100,
                random_state=42,
                max_depth=8
            )
            
            # 性能预测模型
            self.ml_models['performance_prediction'] = RandomForestRegressor(
                n_estimators=50,
                random_state=42,
                max_depth=6
            )
            
            # 参数标准化器
            self.scalers['market_features'] = StandardScaler()
            self.scalers['param_features'] = StandardScaler()
            
            logger.info("机器学习模型初始化完成")
            
        except Exception as e:
            logger.error(f"初始化机器学习模型失败: {e}")
    
    def evaluate_adjustment_need(self, market_conditions: Dict[str, Any],
                               performance_metrics: Optional[PerformanceMetrics] = None) -> Tuple[bool, List[AdjustmentRule]]:
        """评估是否需要调整参数; 缺关键字段/异常时 last_evaluation.assessed=False,
        返回 (False, []) 只表示未触发, 不得解读为已评估低风险"""
        _required = ('risk_score', 'volatility', 'historical_volatility')
        _missing = [k for k in _required
                    if isinstance(market_conditions.get(k), bool)
                    or not (isinstance(market_conditions.get(k), (int, float))
                            and math.isfinite(market_conditions.get(k)))]
        self.last_evaluation = {'assessed': not _missing, 'missing_fields': _missing, 'error': None}
        try:
            triggered_rules = []
            current_time = datetime.now()
            
            _invalid_rules = []
            for rule in self.adjustment_rules:
                _prob = _rule_problem(rule)
                if _prob:
                    _invalid_rules.append(f"{getattr(rule, 'name', '?')}:{_prob}")
                    continue
                if not __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(rule.enabled):
                    continue
                if _cooldown_remaining(rule, current_time) > 0:
                    continue
                try:
                    if _condition_true(rule, market_conditions):
                        triggered_rules.append(rule)
                except Exception as _ce:
                    _invalid_rules.append(f"{rule.name}:condition_error:{_ce}")
            if _invalid_rules:
                self.last_evaluation = {
                    'assessed': False, 'missing_fields': _missing,
                    'error': 'invalid_rules:' + ';'.join(_invalid_rules)}
            
            # 按优先级排序
            triggered_rules.sort(key=lambda r: r.priority)
            
            # 检查基于时间的调整
            if self._should_time_based_adjust(market_conditions):
                time_rule = AdjustmentRule(
                    name="time_based_adjustment",
                    trigger=AdjustmentTrigger.TIME_BASED,
                    condition=lambda x: True,
                    action=lambda x: self._get_time_based_adjustment(),
                    priority=99
                )
                triggered_rules.append(time_rule)
            
            return len(triggered_rules) > 0, triggered_rules

        except Exception as e:
            logger.error(f"评估调整需求失败: {e}")
            self.last_evaluation = {'assessed': False, 'missing_fields': _missing, 'error': str(e)}
            return False, []
    
    def _should_time_based_adjust(self, market_conditions: Dict[str, Any]) -> bool:
        """判断是否应该进行基于时间的调整"""
        if not self.adjustment_history:
            return False
        
        _stamps = [_naive_local(x.timestamp) for x in self.adjustment_history
                   if isinstance(getattr(x, 'timestamp', None), datetime)]
        if not _stamps:
            return False
        time_since_last = (datetime.now() - max(_stamps)).total_seconds()
        if time_since_last < 0:
            return False  # 未来戳不触发时间调整
        
        # 每4小时至少评估一次
        return time_since_last > 4 * 3600
    
    def _get_time_based_adjustment(self) -> Dict[str, float]:
        """获取基于时间的调整"""
        adjustments = {}
        
        # 基于当前策略进行调整
        if self.current_strategy == AdjustmentStrategy.CONSERVATIVE:
            adjustments = {
                'risk_budget_multiplier': 0.95,
                'position_limit_multiplier': 0.98
            }
        elif self.current_strategy == AdjustmentStrategy.AGGRESSIVE:
            adjustments = {
                'risk_budget_multiplier': 1.05,
                'position_limit_multiplier': 1.02
            }
        elif self.current_strategy == AdjustmentStrategy.ADAPTIVE:
            # 基于历史性能调整
            if len(self.performance_history) >= 20:
                recent_performance = list(self.performance_history)[-10:]
                avg_return = statistics.mean([p.return_rate for p in recent_performance])
                
                if avg_return > 0.02:  # 最近表现良好
                    adjustments = {
                        'risk_budget_multiplier': 1.02,
                        'position_limit_multiplier': 1.01
                    }
                elif avg_return < -0.01:  # 最近表现较差
                    adjustments = {
                        'risk_budget_multiplier': 0.98,
                        'position_limit_multiplier': 0.99
                    }
        
        return adjustments
    
    def execute_adjustment(self, triggered_rules: List[AdjustmentRule], 
                          market_conditions: Dict[str, Any],
                          performance_metrics: Optional[PerformanceMetrics] = None) -> bool:
        """执行参数调整"""
        try:
            # 入口物化:generator/迭代器限长去重后再执行,防已改参数后
            # triggered_rules[0] 失败报假失败;超限整批拒绝不半执行
            if isinstance(triggered_rules, (str, bytes, dict)) or triggered_rules is None:
                return False
            _rules = []
            _seen_ids = set()
            for _r in triggered_rules:
                if len(_rules) >= 100:
                    logger.error("调整规则超100上限,整批拒绝")
                    self.last_adjustment_error = 'too_many_rules'
                    return False
                if id(_r) in _seen_ids:
                    continue
                _seen_ids.add(id(_r)); _rules.append(_r)
            triggered_rules = _rules
            if not triggered_rules:
                return False
            if not isinstance(market_conditions, dict):
                return False
            
            # 保存调整前参数
            before_params = self.current_params.copy()
            
            # 执行调整
            total_adjustments = {}
            successful_adjustments = 0
            
            _last_triggered_snap = {id(_r): getattr(_r, 'last_triggered', None)
                                    for _r in triggered_rules}
            _failures = []
            for rule in triggered_rules:
                _snapshot = self.current_params.copy()
                try:
                    # 执行前复核:结构/enabled/cooldown/condition 当前态,
                    # 评估后条件已变/冷却未到不得凭旧触发执行
                    _prob = _rule_problem(rule)
                    if _prob:
                        raise ValueError(_prob)
                    if not __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(rule.enabled):
                        raise ValueError('rule_disabled')
                    if _cooldown_remaining(rule) > 0:
                        raise ValueError('rule_cooldown_not_elapsed')
                    if not _condition_true(rule, market_conditions):
                        raise ValueError('rule_condition_no_longer_true')
                    rule_adjustments = rule.action(market_conditions)
                    if not isinstance(rule_adjustments, dict) or not rule_adjustments:
                        raise ValueError('rule_action_empty_or_not_dict')
                    _unknown = [k for k in rule_adjustments
                                if k not in self.current_params]
                    if _unknown:
                        raise ValueError(f'未知参数拒绝整条: {_unknown}')
                    for param, value in rule_adjustments.items():
                        if not _finite_num(value):
                            raise ValueError(f"调整值非有限: {param}={value!r}")
                        _lo, _hi = _PARAM_BOUNDS.get(param, (-1.0, 2.0))
                        if not (_lo <= float(value) <= _hi):
                            raise ValueError(
                                f"调整值越界: {param}={value!r} not in [{_lo},{_hi}]")
                    for param, value in rule_adjustments.items():
                        self.current_params[param] = float(value)
                    total_adjustments.update(rule_adjustments)
                    rule.last_triggered = datetime.now()
                    successful_adjustments += 1
                    logger.info(f"执行调整规则: {rule.name}, 调整: {rule_adjustments}")
                except Exception as e:
                    self.current_params = _snapshot  # 原子回滚,不半应用
                    _failures.append({'rule': getattr(rule, 'name', '?'),
                                      'error': str(e)})
                    logger.error(f"执行调整规则 {getattr(rule,'name','?')} 失败已回滚: {e}")
            
            # 记录调整历史
            performance_impact = self._calculate_performance_impact(performance_metrics)
            _partial = 0 < successful_adjustments < len(triggered_rules)
            success = successful_adjustments == len(triggered_rules) and successful_adjustments > 0
            self.last_adjustment_status = {
                'status': 'partial' if _partial else ('success' if success else 'failed'),
                'succeeded': successful_adjustments,
                'total': len(triggered_rules), 'failures': list(_failures)}
            self.last_adjustment_error = (
                ';'.join(f"{f['rule']}:{f['error']}" for f in _failures) or None)
            
            history_record = AdjustmentHistory(
                timestamp=datetime.now(),
                strategy=self.current_strategy,
                trigger=triggered_rules[0].trigger,
                before_params=before_params,
                after_params=self.current_params.copy(),
                market_conditions=market_conditions.copy(),
                performance_impact=performance_impact,
                success=success,
                notes=(f"成功执行 {successful_adjustments}/{len(triggered_rules)} 个规则" + ("(partial)" if _partial else ""))
            )
            
            try:
                self.adjustment_history.append(history_record)
            except Exception as _he:
                # history 落账失败回滚参数与规则触发戳,不报假失败留已改参数
                self.current_params = before_params
                for _r in triggered_rules:
                    try:
                        _r.last_triggered = _last_triggered_snap.get(id(_r))
                    except Exception:
                        pass
                self.last_adjustment_error = f'history_append_failed:{_he}'
                logger.error(f"调整历史记录失败已回滚参数: {_he}")
                return False

            # 反馈学习:partial 不按完整成功学习
            if success:
                self._feedback_learning(history_record)
            
            logger.info(f"参数调整完成: 成功 {successful_adjustments}/{len(triggered_rules)} 个规则")
            return success
            
        except Exception as e:
            try:
                if 'before_params' in locals():
                    self.current_params = before_params
            except Exception:
                pass
            self.last_adjustment_error = str(e)
            logger.error(f"执行参数调整失败: {e}")
            return False
    
    def _calculate_performance_impact(self, performance_metrics: Optional[PerformanceMetrics]) -> Optional[float]:
        """计算调整的性能影响"""
        try:
            if not performance_metrics or len(self.performance_history) < 2:
                return None  # 未评估不编造零影响
            
            # 计算最近的性能变化
            recent_metrics = list(self.performance_history)[-5:]
            if len(recent_metrics) < 2:
                return None  # 未评估不编造零影响
            
            # 简单的影响评估：基于夏普比率变化
            current_sharpe = performance_metrics.sharpe_ratio
            previous_sharpe = recent_metrics[-2].sharpe_ratio
            import math as _m
            if current_sharpe is None or previous_sharpe is None or not _m.isfinite(float(current_sharpe)) or not _m.isfinite(float(previous_sharpe)):
                return None
            
            impact = (current_sharpe - previous_sharpe) / abs(previous_sharpe) if previous_sharpe != 0 else 0
            
            return impact
            
        except Exception as e:
            logger.error(f"计算性能影响失败: {e}")
            return None  # 未评估不编造零影响
    
    def _feedback_learning(self, adjustment_record: AdjustmentHistory):
        """反馈学习机制"""
        try:
            # 基于调整结果调整学习参数
            if adjustment_record.performance_impact is None:
                return  # 未评估不学习
            if adjustment_record.performance_impact > 0.1:  # 调整效果良好
                self.learning_rate = min(0.05, self.learning_rate * 1.1)
            elif adjustment_record.performance_impact < -0.1:  # 调整效果较差
                self.learning_rate = max(0.005, self.learning_rate * 0.9)
            
            # 更新规则优先级（简化版）
            for rule in self.adjustment_rules:
                if rule.name in adjustment_record.notes:
                    # 根据成功与否调整冷却时间
                    if adjustment_record.success:
                        rule.cooldown_period = max(60, int(rule.cooldown_period * 0.95))
                    else:
                        rule.cooldown_period = min(3600, int(rule.cooldown_period * 1.05))
            
        except Exception as e:
            logger.error(f"反馈学习失败: {e}")
    
    def predict_optimal_adjustment(self, market_conditions: Dict[str, Any]) -> Optional[Dict[str, float]]:
        """使用机器学习预测最优调整"""
        try:
            if 'param_adjustment' not in self.ml_models or len(self.adjustment_history) < 20:
                return None
            
            # 准备特征数据
            features = self._prepare_ml_features(market_conditions)
            if not features:
                return None
            
            # 标准化特征
            features_scaled = self.scalers['param_features'].transform([features])
            
            # 进行预测
            predictions = self.ml_models['param_adjustment'].predict(features_scaled)[0]
            
            # 将预测结果转换为参数调整
            optimal_adjustments = {}
            param_names = list(self.current_params.keys())
            
            try:
                _pred_list = list(predictions)
            except TypeError:
                return None
            if len(_pred_list) != len(param_names):
                logger.error(f"ML预测维度{len(_pred_list)}与参数数{len(param_names)}不一致,拒绝部分最优")
                return None
            for i, param_name in enumerate(param_names):
                adjustment = _pred_list[i]
                if not _finite_num(adjustment):
                    logger.error(f"动态风险模型预测非有限拒绝整组调整: {param_name}={adjustment!r}")
                    return None
                # 乘数/阈值类预测为相对幅度(1+adj),调整量类为增量(current+adj)
                _cand = (float(self.current_params.get(param_name, 0.0)) + float(adjustment)
                         if param_name in ('stop_loss_adjustment', 'hedge_ratio_adjustment')
                         else 1.0 + float(adjustment))
                _lo, _hi = _PARAM_BOUNDS.get(param_name, (-1.0, 2.0))
                if not (_lo <= _cand <= _hi):
                    logger.error(f"ML预测越界拒绝整组: {param_name}={_cand} not in [{_lo},{_hi}]")
                    return None
                optimal_adjustments[param_name] = _cand
            
            return optimal_adjustments
            
        except Exception as e:
            logger.error(f"预测最优调整失败: {e}")
            return None
    
    def _prepare_ml_features(self, market_conditions: Dict[str, Any]) -> List[float]:
        """准备机器学习特征"""
        try:
            _keys = ('risk_score', 'volatility', 'drawdown',
                     'correlation_breakdown', 'liquidity_risk')
            if any(isinstance(market_conditions.get(k), bool)
                   or not (isinstance(market_conditions.get(k), (int, float))
                        and math.isfinite(market_conditions.get(k))) for k in _keys):
                return []  # 缺字段不以 0/0.2 先验喂模型冒充实测特征
            features = [
                market_conditions['risk_score'],
                market_conditions['volatility'],
                market_conditions['drawdown'],
                market_conditions['correlation_breakdown'],
                market_conditions['liquidity_risk'],
                len(self.performance_history),
                statistics.mean([p.return_rate for p in list(self.performance_history)[-10:]]) if self.performance_history else 0,
                statistics.stdev([p.return_rate for p in list(self.performance_history)[-10:]]) if len(self.performance_history) >= 2 else 0,
            ]
            
            return features
            
        except Exception as e:
            logger.error(f"准备机器学习特征失败: {e}")
            return []
    
    def add_performance_metric(self, metrics: PerformanceMetrics) -> bool:
        """添加性能指标:先清洗校验后入队,坏指标不毒化历史。"""
        _prob = _validate_performance_metric(metrics)
        if _prob:
            self.last_performance_error = _prob
            logger.error(f"性能指标拒绝入队: {_prob}")
            return False
        try:
            cutoff_time = datetime.now() - timedelta(days=7)
            _kept = [m for m in self.performance_history
                     if _validate_performance_metric(m) is None
                     and _naive_local(m.timestamp) > cutoff_time]
            if _naive_local(metrics.timestamp) <= cutoff_time:
                self.last_performance_error = 'metric_expired'
                return False
            _kept.append(metrics)
            self.performance_history = deque(_kept, maxlen=500)
            self.last_performance_error = None
            return True
        except Exception as e:
            self.last_performance_error = str(e)
            logger.error(f"添加性能指标失败: {e}")
            return False
    
    def get_adjustment_statistics(self, hours: int = 24) -> Dict[str, Any]:
        """获取调整统计信息"""
        try:
            hours = self._validate_hours(hours)
            _now = datetime.now()
            cutoff_time = _now - timedelta(hours=hours)
            from core.bool_parsing import is_valid_bool_value as _ivb_st, strict_bool as _sb_st
            recent_adjustments = []
            _invalid = 0
            for adj in self.adjustment_history:
                _ts = getattr(adj, 'timestamp', None)
                if not isinstance(_ts, datetime) or not _ivb_st(getattr(adj, 'success', None)):
                    _invalid += 1; continue
                _ts = _naive_local(_ts)
                if cutoff_time < _ts <= _now + timedelta(seconds=60):
                    recent_adjustments.append(adj)
                elif _ts > _now + timedelta(seconds=60):
                    _invalid += 1  # 未来记录不计入统计
            
            if not recent_adjustments:
                return {'status': 'no_data', 'invalid_records_excluded': _invalid}
            
            # 统计信息
            total_adjustments = len(recent_adjustments)
            successful_adjustments = len([adj for adj in recent_adjustments if _sb_st(adj.success)])
            _impacts = [float(adj.performance_impact) for adj in recent_adjustments if _finite_num(adj.performance_impact)]
            avg_impact = statistics.mean(_impacts) if _impacts else None
            
            # 触发原因统计
            trigger_counts = {}
            for adj in recent_adjustments:
                trigger = str(getattr(adj.trigger, 'value', adj.trigger))
                trigger_counts[trigger] = trigger_counts.get(trigger, 0) + 1
            
            # 策略统计
            strategy_counts = {}
            for adj in recent_adjustments:
                strategy = str(getattr(adj.strategy, 'value', adj.strategy))
                strategy_counts[strategy] = strategy_counts.get(strategy, 0) + 1
            
            # 参数变化统计
            param_changes = {}
            for param in self.base_params.keys():
                _cur, _base = self.current_params.get(param), self.base_params.get(param)
                param_changes[param] = {
                    'current': float(_cur) if _finite_num(_cur) else None,
                    'base': float(_base) if _finite_num(_base) else None,
                    # base=0(止损/对冲调整初值)变化率未定义记 None,不除零不编造
                    'change_ratio': (float(_cur) / float(_base) - 1)
                    if _finite_num(_cur) and _finite_num(_base) and float(_base) != 0
                    else None
                }
            
            return {
                'total_adjustments': total_adjustments,
                'successful_adjustments': successful_adjustments,
                'success_rate': successful_adjustments / total_adjustments if total_adjustments > 0 else 0,
                'avg_performance_impact': avg_impact,
                'trigger_distribution': trigger_counts,
                'strategy_distribution': strategy_counts,
                'param_changes': param_changes,
                'current_strategy': str(getattr(self.current_strategy, 'value', self.current_strategy)),
                'learning_rate': self.learning_rate,
                'invalid_records_excluded': _invalid,
                'status': 'partial' if _invalid else 'ok'
            }
            
        except Exception as e:
            logger.error(f"获取调整统计信息失败: {e}")
            return {'status': 'error', 'message': str(e)}
    
    def set_adjustment_strategy(self, strategy: AdjustmentStrategy) -> bool:
        """设置调整策略:非法值拒绝不毒化 current_strategy。"""
        if isinstance(strategy, str):
            try:
                strategy = AdjustmentStrategy(strategy.strip().lower())
            except ValueError:
                raise ValueError(f"未知调整策略拒绝: {strategy!r}")
        if not isinstance(strategy, AdjustmentStrategy):
            raise ValueError(f"调整策略须 AdjustmentStrategy: {strategy!r}")
        self.current_strategy = strategy
        logger.info(f"调整策略已设置为: {strategy.value}")
        return True
    
    @staticmethod
    def _validate_hours(hours):
        if isinstance(hours, bool) or not isinstance(hours, (int, float)) \
                or not math.isfinite(float(hours)) or not (0 < float(hours) <= 24 * 366):
            raise ValueError(f"hours须有限正数且<=8784: {hours!r}")
        return float(hours)

    def add_custom_rule(self, rule: AdjustmentRule) -> bool:
        """添加自定义规则:名唯一,重名拒绝不静默并存。"""
        _prob = _rule_problem(rule)
        if _prob:
            logger.warning(f"自定义规则非法拒绝: {_prob}")
            self.last_rule_error = _prob
            return False
        _name = rule.name
        if len(self.adjustment_rules) >= _MAX_RULES:
            logger.warning(f"规则数超{_MAX_RULES}上限拒绝添加")
            self.last_rule_error = 'rule_capacity_exceeded'
            return False
        if any(r.name == _name for r in self.adjustment_rules):
            logger.warning(f"规则重名拒绝添加: {_name}")
            return False
        self.adjustment_rules.append(rule)
        logger.info(f"添加自定义规则: {rule.name}")
        return True

    def enable_rule(self, rule_name: str, enabled: bool = True) -> bool:
        """启用/禁用规则:未知返False,同名多条全改,非法enabled不改。"""
        from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
        if not _ivb(enabled):
            return False
        enabled = _sb(enabled)
        _matched = [r for r in self.adjustment_rules if r.name == rule_name]
        if not _matched:
            logger.warning(f"规则不存在: {rule_name}")
            return False
        for rule in _matched:
            rule.enabled = enabled
        logger.info(f"规则 {rule_name} 已{'启用' if enabled else '禁用'} ({len(_matched)}条)")
        return True
    
    def reset_to_base_params(self):
        """重置为基准参数"""
        self.current_params = self.base_params.copy()
        logger.info("参数已重置为基准值")
    
    def export_adjustment_history(self, hours: int = 24) -> List[Dict[str, Any]]:
        """导出调整历史:hours域外抛错,不静默返[]冒充无历史。"""
        hours = self._validate_hours(hours)
        try:
            cutoff_time = datetime.now() - timedelta(hours=hours)
            
            exported_history = []
            _now_exp = datetime.now()
            from core.bool_parsing import is_valid_bool_value as _ivb_exp, strict_bool as _sb_exp
            for adj in self.adjustment_history:
                _ts = getattr(adj, 'timestamp', None)
                if not isinstance(_ts, datetime) or not _ivb_exp(getattr(adj, 'success', None)):
                    continue
                _ts = _naive_local(_ts)
                if cutoff_time < _ts <= _now_exp + timedelta(seconds=60):
                    exported_history.append({
                        'timestamp': _ts.isoformat(),
                        'strategy': str(getattr(adj.strategy, 'value', adj.strategy)),
                        'trigger': str(getattr(adj.trigger, 'value', adj.trigger)),
                        'before_params': __import__('copy').deepcopy(adj.before_params),
                        'after_params': __import__('copy').deepcopy(adj.after_params),
                        'performance_impact': float(adj.performance_impact) if _finite_num(adj.performance_impact) else None,
                        'success': _sb_exp(adj.success),
                        'notes': adj.notes
                    })
            
            return exported_history
            
        except Exception as e:
            logger.error(f"导出调整历史失败: {e}")
            return []
    
    def save_state(self, filepath: str) -> bool:
        """保存状态:原子写(temp+replace),失败返 False 且不覆盖旧文件。"""
        import copy as _copy, os as _os, tempfile as _tf
        try:
            if not isinstance(filepath, str) or not filepath.strip():
                return False
            state_data = {
                'base_params': _copy.deepcopy(self.base_params),
                'current_params': _copy.deepcopy(self.current_params),
                'current_strategy': self.current_strategy.value,
                'learning_rate': self.learning_rate,
                'adjustment_history': [
                    {'timestamp': a.timestamp.isoformat(), 'strategy': a.strategy.value,
                     'trigger': a.trigger.value,
                     'before_params': _copy.deepcopy(a.before_params),
                     'after_params': _copy.deepcopy(a.after_params),
                     'market_conditions': _copy.deepcopy(a.market_conditions),
                     'performance_impact': a.performance_impact,
                     'success': a.success, 'notes': a.notes}
                    for a in self.adjustment_history],
                'performance_history': [
                    {'timestamp': m.timestamp.isoformat(),
                     'risk_score': m.risk_score, 'return_rate': m.return_rate,
                     'volatility': m.volatility, 'sharpe_ratio': m.sharpe_ratio,
                     'max_drawdown': m.max_drawdown, 'win_rate': m.win_rate,
                     'avg_trade_return': m.avg_trade_return}
                    for m in self.performance_history],
                'ml_models': self.ml_models,
                'scalers': self.scalers
            }
            _dir = _os.path.dirname(_os.path.abspath(filepath))
            _fd, _tmp = _tf.mkstemp(dir=_dir, suffix='.tmp')
            try:
                with _os.fdopen(_fd, 'wb') as f:
                    pickle.dump(state_data, f)
                    f.flush(); _os.fsync(f.fileno())
                _os.replace(_tmp, filepath)
            except Exception:
                try: _os.unlink(_tmp)
                except OSError: pass
                raise
            logger.info(f"动态风险调整状态已保存到: {filepath}")
            return True
        except Exception as e:
            logger.error(f"保存状态失败: {e}")
            self.last_state_error = str(e)
            return False

    def load_state(self, filepath: str) -> bool:
        """加载状态:全量校验后原子赋值,任一非法整批拒绝完整回滚
        (含 ml_models/scalers)。"""
        import copy as _copy
        from core.bool_parsing import is_valid_bool_value as _ivb, strict_bool as _sb
        _snap = (_copy.deepcopy(getattr(self, 'base_params', {})),
                 _copy.deepcopy(getattr(self, 'current_params', {})),
                 getattr(self, 'current_strategy', None),
                 getattr(self, 'learning_rate', 0.01),
                 _copy.deepcopy(getattr(self, 'adjustment_history', deque(maxlen=1000))),
                 _copy.deepcopy(getattr(self, 'performance_history', deque(maxlen=500))),
                 getattr(self, 'ml_models', {}), getattr(self, 'scalers', {}))
        try:
            with open(filepath, 'rb') as f:
                state_data = safe_load(f)
            if not isinstance(state_data, dict):
                raise ValueError('state 非 dict')
            _required = ('base_params', 'current_params', 'current_strategy',
                         'learning_rate', 'adjustment_history',
                         'performance_history', 'ml_models', 'scalers')
            _missing = [k for k in _required if k not in state_data]
            if _missing:
                raise ValueError(f'state 缺字段: {_missing}')
            def _params(name):
                _pv = state_data[name]
                if not isinstance(_pv, dict) or not _pv:
                    raise ValueError(f'{name} 须非空 dict')
                out = {}
                for k, v in _pv.items():
                    if not isinstance(k, str) or not k.strip() or not _finite_num(v):
                        raise ValueError(f'{name} 非法项: {k!r}={v!r}')
                    if k in _PARAM_BOUNDS:
                        _lo, _hi = _PARAM_BOUNDS[k]
                        if not (_lo <= float(v) <= _hi):
                            raise ValueError(f'{name}.{k} 越界: {v!r}')
                    out[k] = float(v)
                return out
            _base, _cur = _params('base_params'), _params('current_params')
            if set(_base) != set(_cur):
                raise ValueError('base/current 参数键集不一致')
            _strategy = AdjustmentStrategy(state_data['current_strategy'])
            _lr = state_data['learning_rate']
            if not _finite_num(_lr) or not (0 < float(_lr) <= 1):
                raise ValueError('learning_rate 非法')
            if not isinstance(state_data['ml_models'], dict) \
                    or not isinstance(state_data['scalers'], dict):
                raise ValueError('ml_models/scalers 须 dict')
            if not isinstance(state_data['adjustment_history'], (list, tuple)) \
                    or len(state_data['adjustment_history']) > 1000:
                raise ValueError('adjustment_history 非法/超限')
            if not isinstance(state_data['performance_history'], (list, tuple)) \
                    or len(state_data['performance_history']) > 500:
                raise ValueError('performance_history 非法/超限')
            def _ts(v):
                _dt = datetime.fromisoformat(v) if isinstance(v, str) else v
                if not isinstance(_dt, datetime):
                    raise ValueError(f'timestamp 非法: {v!r}')
                _dt = _naive_local(_dt)
                if (_dt - datetime.now()).total_seconds() > 60:
                    raise ValueError('历史未来时间戳拒绝加载')
                return _dt
            def _param_dict(v, name):
                if not isinstance(v, dict) or any(
                        not isinstance(k, str) or not _finite_num(x)
                        for k, x in v.items()):
                    raise ValueError(f'{name} 非法')
                return {k: float(x) for k, x in v.items()}
            _adj_hist = deque(maxlen=1000)
            for d in state_data['adjustment_history']:
                if not isinstance(d, dict):
                    raise ValueError('adjustment_history 项非 dict')
                if not _ivb(d.get('success')):
                    raise ValueError('history success 非 bool')
                _impact = d.get('performance_impact')
                if _impact is not None and not _finite_num(_impact):
                    raise ValueError('history performance_impact 非有限')
                if not isinstance(d.get('market_conditions'), dict) \
                        or not isinstance(d.get('notes', ''), str):
                    raise ValueError('history market_conditions/notes 非法')
                _adj_hist.append(AdjustmentHistory(
                    timestamp=_ts(d['timestamp']),
                    strategy=AdjustmentStrategy(d['strategy']),
                    trigger=AdjustmentTrigger(d['trigger']),
                    before_params=_param_dict(d['before_params'], 'before_params'),
                    after_params=_param_dict(d['after_params'], 'after_params'),
                    market_conditions=_copy.deepcopy(d['market_conditions']),
                    performance_impact=None if _impact is None else float(_impact),
                    success=_sb(d['success']), notes=d.get('notes', '')))
            _perf_hist = deque(maxlen=500)
            for d in state_data['performance_history']:
                if not isinstance(d, dict):
                    raise ValueError('performance_history 项非 dict')
                _perf = PerformanceMetrics(
                    timestamp=_ts(d['timestamp']),
                    risk_score=d['risk_score'], return_rate=d['return_rate'],
                    volatility=d['volatility'], sharpe_ratio=d['sharpe_ratio'],
                    max_drawdown=d['max_drawdown'], win_rate=d['win_rate'],
                    avg_trade_return=d['avg_trade_return'])
                _prob = _validate_performance_metric(_perf)
                if _prob:
                    raise ValueError(f'performance_history 非法: {_prob}')
                _perf_hist.append(_perf)
            # 全校验通过才赋值
            self.base_params, self.current_params = _base, _cur
            self.current_strategy, self.learning_rate = _strategy, float(_lr)
            self.adjustment_history, self.performance_history = _adj_hist, _perf_hist
            self.ml_models = state_data['ml_models']
            self.scalers = state_data['scalers']
            logger.info(f"动态风险调整状态已从 {filepath} 加载")
            return True
        except Exception as e:
            (self.base_params, self.current_params, self.current_strategy,
             self.learning_rate, self.adjustment_history,
             self.performance_history, self.ml_models,
             self.scalers) = _snap
            self.last_state_error = str(e)
            logger.error(f"加载状态失败已回滚: {e}")
            return False
