"""
路由规则管理器

提供智能数据路由规则的配置、管理和动态更新功能。
支持复杂规则引擎、条件匹配和实时规则更新。

作者: FactorWeave-Quant增强团队
版本: 1.0
日期: 2025-09-21
"""

import asyncio
import threading
import json
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any, Callable, Union
from dataclasses import dataclass, field, asdict
from enum import Enum
import pandas as pd
import re

from loguru import logger
from core.plugin_types import AssetType, DataType
from core.services.intelligent_data_router import RoutingStrategy, RoutingRule
from core.services.config_service import ConfigService
from core.cache_freshness import is_fresh_dt

logger = logger.bind(module=__name__)


class RuleOperator(Enum):
    """规则操作符"""
    EQUALS = "equals"
    NOT_EQUALS = "not_equals"
    GREATER_THAN = "greater_than"
    LESS_THAN = "less_than"
    GREATER_EQUAL = "greater_equal"
    LESS_EQUAL = "less_equal"
    CONTAINS = "contains"
    NOT_CONTAINS = "not_contains"
    REGEX_MATCH = "regex_match"
    IN_LIST = "in_list"
    NOT_IN_LIST = "not_in_list"


class RuleConditionType(Enum):
    """规则条件类型"""
    DATA_TYPE = "data_type"
    ASSET_TYPE = "asset_type"
    DATA_SOURCE = "data_source"
    SYMBOL = "symbol"
    TIME_RANGE = "time_range"
    QUALITY_SCORE = "quality_score"
    RESPONSE_TIME = "response_time"
    SUCCESS_RATE = "success_rate"
    LOAD_LEVEL = "load_level"
    CUSTOM = "custom"


@dataclass
class RuleCondition:
    """规则条件"""
    condition_type: RuleConditionType
    operator: RuleOperator
    value: Any
    field_name: Optional[str] = None  # 用于自定义字段

    def evaluate(self, context: Dict[str, Any]) -> bool:
        """评估条件是否满足"""
        try:
            # 获取实际值
            if self.condition_type == RuleConditionType.CUSTOM and self.field_name:
                actual_value = context.get(self.field_name)
            else:
                actual_value = context.get(self.condition_type.value)

            if actual_value is None:
                return False

            # 执行比较
            return self._compare_values(actual_value, self.operator, self.value)

        except Exception as e:
            logger.error(f"评估规则条件失败: {e}")
            return False

    def _compare_values(self, actual: Any, operator: RuleOperator, expected: Any) -> bool:
        """比较:类型互核fail-closed。bool只与bool等值,不与数值1/0混同;
        数值比较须双方有限非bool数值;CONTAINS期望须非空字符串且实际为字符串。"""
        import math as _m
        def _num(v):
            if isinstance(v, bool):
                return None
            try:
                from decimal import Decimal as _D
                if isinstance(v, (int, float, _D)):
                    f = float(v)
                    return f if _m.isfinite(f) else None
            except (TypeError, ValueError, OverflowError):
                return None
            return None
        def _typed_eq(a, b):
            if isinstance(a, bool) or isinstance(b, bool):
                return isinstance(a, bool) and isinstance(b, bool) and a == b
            _na, _nb = _num(a), _num(b)
            if _na is not None or _nb is not None:
                return _na is not None and _nb is not None and _na == _nb
            return type(a) is type(b) and a == b
        try:
            if operator == RuleOperator.EQUALS:
                return _typed_eq(actual, expected)
            if operator == RuleOperator.NOT_EQUALS:
                # 类型不可比(bool/数值、数值/字符串)不放行冒充"不相等"
                if isinstance(actual, bool) != isinstance(expected, bool):
                    return False
                if (_num(actual) is None) != (_num(expected) is None) and \
                        (isinstance(actual, (int, float)) or isinstance(expected, (int, float))):
                    return False
                return not _typed_eq(actual, expected)
            if operator in (RuleOperator.GREATER_THAN, RuleOperator.LESS_THAN,
                            RuleOperator.GREATER_EQUAL, RuleOperator.LESS_EQUAL):
                _a, _e = _num(actual), _num(expected)
                if _a is None or _e is None:
                    return False
                return {RuleOperator.GREATER_THAN: _a > _e,
                        RuleOperator.LESS_THAN: _a < _e,
                        RuleOperator.GREATER_EQUAL: _a >= _e,
                        RuleOperator.LESS_EQUAL: _a <= _e}[operator]
            if operator in (RuleOperator.CONTAINS, RuleOperator.NOT_CONTAINS):
                if not isinstance(expected, str) or not expected or not isinstance(actual, str):
                    return False
                return (expected in actual) if operator == RuleOperator.CONTAINS \
                    else (expected not in actual)
            if operator == RuleOperator.REGEX_MATCH:
                if not isinstance(expected, str) or not expected or not isinstance(actual, str):
                    return False
                return bool(re.match(expected, actual))
            if operator in (RuleOperator.IN_LIST, RuleOperator.NOT_IN_LIST):
                if not isinstance(expected, (list, tuple)):
                    return False
                _hit = any(_typed_eq(actual, x) for x in expected)
                return _hit if operator == RuleOperator.IN_LIST else not _hit
            return False
        except Exception as e:
            logger.error(f"比较值失败: {e}")
            return False


@dataclass
class RoutingRuleConfig:
    """路由规则配置"""
    rule_id: str
    name: str
    description: str
    priority: int = 100  # 优先级，数值越小优先级越高

    # 条件配置
    conditions: List[RuleCondition] = field(default_factory=list)
    condition_logic: str = "AND"  # AND, OR

    # 路由配置
    preferred_sources: List[str] = field(default_factory=list)
    fallback_sources: List[str] = field(default_factory=list)
    strategy: RoutingStrategy = RoutingStrategy.BALANCED

    # 性能要求
    min_quality_score: float = 0.8
    max_response_time: float = 5.0
    min_success_rate: float = 0.95

    # 权重配置
    quality_weight: float = 0.4
    speed_weight: float = 0.3
    availability_weight: float = 0.3

    # 状态配置
    enabled: bool = True
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)

    # 统计信息
    match_count: int = 0
    success_count: int = 0

    def matches(self, context: Dict[str, Any]) -> bool:
        """检查规则是否匹配给定上下文"""
        try:
            from core.bool_parsing import strict_bool as _sb
            try: _en=_sb(self.enabled)
            except Exception: _en=False
            if not _en or not self.conditions:
                return False

            results = []
            for condition in self.conditions:
                result = condition.evaluate(context)
                results.append(result)

            # 根据逻辑组合结果:未知逻辑 fail-closed,不默认 AND 放行
            _logic = str(self.condition_logic or '').strip().upper()
            if _logic == "AND":
                return all(results)
            elif _logic == "OR":
                return any(results)
            else:
                return False

        except Exception as e:
            logger.error(f"检查规则匹配失败: {e}")
            return False

    def to_routing_rule(self, data_type: DataType, asset_type: AssetType) -> RoutingRule:
        """转换为路由规则对象"""
        return RoutingRule(
            data_type=data_type,
            asset_type=asset_type,
            preferred_sources=self.preferred_sources,
            fallback_sources=self.fallback_sources,
            strategy=self.strategy,
            min_quality_score=self.min_quality_score,
            max_response_time=self.max_response_time,
            min_success_rate=self.min_success_rate,
            quality_weight=self.quality_weight,
            speed_weight=self.speed_weight,
            availability_weight=self.availability_weight
        )


@dataclass
class RuleTemplate:
    """规则模板"""
    template_id: str
    name: str
    description: str
    category: str  # "performance", "quality", "availability", "custom"

    # 模板配置
    conditions_template: List[Dict[str, Any]]
    default_strategy: RoutingStrategy
    default_weights: Dict[str, float]

    # 元数据
    created_by: str = "system"
    created_at: datetime = field(default_factory=datetime.now)
    usage_count: int = 0


class RoutingRuleManager:
    """
    路由规则管理器

    提供路由规则的全生命周期管理：
    - 规则创建、编辑、删除
    - 规则模板管理
    - 条件匹配引擎
    - 动态规则更新
    - 规则性能监控
    - 规则导入导出
    """

    def __init__(self, config_service: ConfigService):
        self.config_service = config_service

        # 规则存储
        self.rules: Dict[str, RoutingRuleConfig] = {}
        self.templates: Dict[str, RuleTemplate] = {}
        self.last_error: Optional[str] = None
        self.last_load_errors: List[str] = []

        # 规则缓存
        from collections import OrderedDict as _OD
        self._rule_cache = _OD()  # key->(ts, rules) 有界
        self._cache_ttl = timedelta(minutes=5)
        self._last_cache_update = datetime.now()

        # 监控配置
        self._monitoring_active = False
        self._monitor_thread = None
        self._lock = threading.RLock()

        # 统计信息
        self.rule_stats = {
            'total_evaluations': 0,
            'successful_matches': 0,
            'failed_evaluations': 0,
            'avg_evaluation_time': 0.0
        }

        # 初始化默认规则和模板
        self._initialize_default_templates()
        self._load_rules_from_config()

        logger.info("路由规则管理器初始化完成")

    def _initialize_default_templates(self):
        """初始化默认规则模板"""
        try:
            # 高质量优先模板
            quality_first_template = RuleTemplate(
                template_id="quality_first",
                name="质量优先",
                description="优先选择数据质量最高的数据源",
                category="quality",
                conditions_template=[
                    {
                        "condition_type": "quality_score",
                        "operator": "greater_equal",
                        "value": 0.9
                    }
                ],
                default_strategy=RoutingStrategy.QUALITY_FIRST,
                default_weights={"quality_weight": 0.7, "speed_weight": 0.2, "availability_weight": 0.1}
            )

            # 高性能优先模板
            performance_first_template = RuleTemplate(
                template_id="performance_first",
                name="性能优先",
                description="优先选择响应速度最快的数据源",
                category="performance",
                conditions_template=[
                    {
                        "condition_type": "response_time",
                        "operator": "less_than",
                        "value": 2.0
                    }
                ],
                default_strategy=RoutingStrategy.SPEED_FIRST,
                default_weights={"quality_weight": 0.2, "speed_weight": 0.6, "availability_weight": 0.2}
            )

            # 高可用性模板
            availability_first_template = RuleTemplate(
                template_id="availability_first",
                name="可用性优先",
                description="优先选择可用性最高的数据源",
                category="availability",
                conditions_template=[
                    {
                        "condition_type": "success_rate",
                        "operator": "greater_equal",
                        "value": 0.99
                    }
                ],
                default_strategy=RoutingStrategy.FAILOVER,
                default_weights={"quality_weight": 0.2, "speed_weight": 0.2, "availability_weight": 0.6}
            )

            # 实时数据模板
            realtime_template = RuleTemplate(
                template_id="realtime_data",
                name="实时数据路由",
                description="针对实时数据的专用路由规则",
                category="custom",
                conditions_template=[
                    {
                        "condition_type": "data_type",
                        "operator": "in_list",
                        "value": ["realtime_quote", "tick_data", "level2_data"]
                    }
                ],
                default_strategy=RoutingStrategy.SPEED_FIRST,
                default_weights={"quality_weight": 0.3, "speed_weight": 0.5, "availability_weight": 0.2}
            )

            self.templates = {
                template.template_id: template
                for template in [quality_first_template, performance_first_template,
                                 availability_first_template, realtime_template]
            }

            logger.info(f"已加载 {len(self.templates)} 个默认规则模板")

        except Exception as e:
            logger.error(f"初始化默认模板失败: {e}")

    def _load_rules_from_config(self):
        """从配置服务加载规则:逐条 validate_rule,不过拒绝加载并披露。

        NaN min_quality_score 会让下游质量门 score<NaN 恒 False 放行劣质源,
        负权重/字符串源/字符串 priority 同理不得靠加载路径绕过校验。
        """
        self.last_load_errors = []
        self.last_error = None
        try:
            config_data = __import__("copy").deepcopy(self.config_service.get("routing_rules", {}))
            if not isinstance(config_data, dict):
                self.last_error = "routing_rules配置非dict,拒绝加载"
                self.last_load_errors = [self.last_error]
                logger.error(self.last_error)
                return

            for rule_id, rule_data in config_data.items():
                try:
                    if not isinstance(rule_data, dict):
                        raise ValueError(f"规则配置须dict: {type(rule_data).__name__}")
                    _conds_raw = rule_data.get('conditions', [])
                    if not isinstance(_conds_raw, list) or not all(
                            isinstance(c, dict) for c in _conds_raw):
                        raise ValueError("conditions须dict列表")
                    if 'enabled' in rule_data:
                        from core.bool_parsing import is_valid_bool_value as _ivb
                        if not _ivb(rule_data.get('enabled')):
                            raise ValueError(f"enabled须布尔值: {rule_data.get('enabled')!r}")
                    # 转换条件
                    conditions = []
                    for cond_data in _conds_raw:
                        condition = RuleCondition(
                            condition_type=RuleConditionType(cond_data['condition_type']),
                            operator=RuleOperator(cond_data['operator']),
                            value=cond_data['value'],
                            field_name=cond_data.get('field_name')
                        )
                        conditions.append(condition)

                    # 创建规则配置
                    rule_config = RoutingRuleConfig(
                        rule_id=rule_id,
                        name=rule_data['name'],
                        description=rule_data['description'],
                        priority=rule_data.get('priority', 100),
                        conditions=conditions,
                        condition_logic=rule_data.get('condition_logic', 'AND'),
                        preferred_sources=rule_data.get('preferred_sources', []),
                        fallback_sources=rule_data.get('fallback_sources', []),
                        strategy=RoutingStrategy(rule_data.get('strategy', 'balanced')),
                        min_quality_score=rule_data.get('min_quality_score', 0.8),
                        max_response_time=rule_data.get('max_response_time', 5.0),
                        min_success_rate=rule_data.get('min_success_rate', 0.95),
                        quality_weight=rule_data.get('quality_weight', 0.4),
                        speed_weight=rule_data.get('speed_weight', 0.3),
                        availability_weight=rule_data.get('availability_weight', 0.3),
                        enabled=(rule_data.get('enabled') is True or rule_data.get('enabled') == 1 or str(rule_data.get('enabled')).lower() in ('true','1'))
                    )

                    _validation = self.validate_rule(rule_config)
                    if not _validation.get('is_valid'):
                        raise ValueError(
                            f"规则校验未过拒绝加载: {_validation.get('errors')}")
                    self.rules[rule_id] = rule_config

                except Exception as e:
                    _msg = f"加载规则失败 {rule_id}: {e}"
                    self.last_load_errors.append(_msg)
                    logger.error(_msg)

            if self.last_load_errors:
                self.last_error = '; '.join(self.last_load_errors)
            logger.info(f"从配置加载了 {len(self.rules)} 个路由规则")

        except Exception as e:
            self.last_error = f"从配置加载规则失败: {e}"
            self.last_load_errors.append(self.last_error)
            logger.error(self.last_error)

    def create_rule(self, rule_config: RoutingRuleConfig) -> bool:
        """创建新的路由规则"""
        try:
            with self._lock:
                if rule_config.rule_id in self.rules:
                    logger.warning(f"规则已存在: {rule_config.rule_id}")
                    return False

                import copy as _cp; rule_config=_cp.deepcopy(rule_config)
                from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
                if not _ivb(rule_config.enabled): return False
                rule_config.enabled=_sb(rule_config.enabled)
                import math as _m
                for _f in ('priority','min_success_rate','quality_weight','speed_weight','availability_weight'):
                    _v=getattr(rule_config,_f,None)
                    if _v is not None and (isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v)): return False
                _validation = self.validate_rule(rule_config)
                if not _validation.get('is_valid'):
                    logger.warning(f"规则校验未过拒绝创建: {_validation.get('errors')}")
                    return False
                rule_config.created_at = datetime.now()
                rule_config.updated_at = datetime.now()

                self.rules[rule_config.rule_id] = rule_config
                if not self._save_rule_to_config(rule_config):
                    del self.rules[rule_config.rule_id]
                    return False

                # 清除缓存
                self._clear_cache()

                logger.info(f"路由规则已创建: {rule_config.rule_id}")
                return True

        except Exception as e:
            logger.error(f"创建路由规则失败: {e}")
            return False

    def update_rule(self, rule_id: str, updates: Dict[str, Any]) -> bool:
        """更新路由规则:候选副本先validate_rule,不过返False且原规则不动。"""
        try:
            with self._lock:
                if rule_id not in self.rules:
                    logger.warning(f"规则不存在: {rule_id}")
                    return False
                if not isinstance(updates, dict):
                    return False
                import copy as _copy
                _snapshot = self.rules[rule_id]
                rule_config = _copy.deepcopy(_snapshot)
                _allowed={'name','description','enabled','priority','conditions','condition_logic','preferred_sources','fallback_sources','strategy','min_quality_score','max_response_time','min_success_rate','quality_weight','speed_weight','availability_weight'}
                for field, value in updates.items():
                    if field not in _allowed:
                        return False
                    if field=='enabled':
                        from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
                        if not _ivb(value):
                            return False
                        value=_sb(value)
                    if isinstance(value,float) and not __import__('math').isfinite(value):
                        return False
                    if field=='condition_logic':
                        if not isinstance(value,str) or value.strip().upper() not in ('AND','OR'):
                            return False
                        value=value.strip().upper()
                    if field in ('priority','min_success_rate','quality_weight','speed_weight','availability_weight','min_quality_score','max_response_time') and (isinstance(value,bool) or not isinstance(value,(int,float))):
                        return False
                    if field in ('preferred_sources','fallback_sources') and (not isinstance(value,list) or not all(isinstance(x,str) and x for x in value)):
                        return False
                    if field=='strategy':
                        try: value=RoutingStrategy(value)
                        except Exception: return False
                    setattr(rule_config, field, _copy.deepcopy(value))
                _validation = self.validate_rule(rule_config)
                if not _validation.get('is_valid'):
                    logger.warning(f"规则校验未过拒绝更新: {_validation.get('errors')}")
                    return False
                rule_config.updated_at = datetime.now()
                self.rules[rule_id] = rule_config
                if not self._save_rule_to_config(rule_config):
                    self.rules[rule_id] = _snapshot
                    return False
                self._clear_cache()
                logger.info(f"路由规则已更新: {rule_id}")
                return True
        except Exception as e:
            logger.error(f"更新路由规则失败: {e}")
            return False

    def delete_rule(self, rule_id: str) -> bool:
        """删除路由规则"""
        try:
            with self._lock:
                if rule_id not in self.rules:
                    logger.warning(f"规则不存在: {rule_id}")
                    return False

                if not self._remove_rule_from_config(rule_id):
                    return False
                del self.rules[rule_id]

                # 清除缓存
                self._clear_cache()

                logger.info(f"路由规则已删除: {rule_id}")
                return True

        except Exception as e:
            logger.error(f"删除路由规则失败: {e}")
            return False

    def get_rule(self, rule_id: str) -> Optional[RoutingRuleConfig]:
        """获取指定规则"""
        try:
            import copy as _c
            _r = self.rules.get(rule_id)
            return _c.deepcopy(_r) if _r is not None else None
        except Exception as e:
            logger.error(f"获取规则失败: {e}")
            return None

    def list_rules(self, enabled_only: bool = False) -> List[RoutingRuleConfig]:
        """列出所有规则"""
        from core.bool_parsing import strict_bool as _sb
        enabled_only=_sb(enabled_only)
        try:
            rules = list(self.rules.values())

            if enabled_only:
                rules = [rule for rule in rules if rule.enabled]

            # 按优先级排序
            rules.sort(key=lambda x: x.priority)
            import copy as _c
            return _c.deepcopy(rules)  # 活规则不外泄,外部改不经落盘生效

        except Exception as e:
            logger.error(f"列出规则失败: {e}")
            raise  # 故障不冒充无规则

    def find_matching_rules(self, context: Dict[str, Any]) -> List[RoutingRuleConfig]:
        """查找匹配的规则"""
        try:
            import time
            start_time = time.time()

            # 检查缓存
            cache_key = self._generate_cache_key(context)
            _ent = self._rule_cache.get(cache_key)
            if _ent is not None:
                if is_fresh_dt(_ent[0], self._cache_ttl):
                    self._rule_cache.move_to_end(cache_key)
                    import copy as _c
                    return _c.deepcopy(_ent[1])
                del self._rule_cache[cache_key]  # 过期即删不只存不命中

            matching_rules = []
            _match_error = False
            with self._lock:
                for rule in self.rules.values():
                    try:
                        if rule.matches(context):
                            matching_rules.append(rule)
                            rule.match_count += 1
                    except Exception as e:
                        _match_error = True
                        logger.error(f"规则匹配检查失败 {rule.rule_id}: {e}")

            # 按优先级排序
            matching_rules.sort(key=lambda x: x.priority)

            if not _match_error:
                import copy as _c2
                self._rule_cache[cache_key] = (datetime.now(), _c2.deepcopy(matching_rules))
                while len(self._rule_cache) > 256: self._rule_cache.popitem(last=False)

            # 更新统计
            evaluation_time = time.time() - start_time
            self._update_evaluation_stats(True, evaluation_time)

            logger.debug(f"找到 {len(matching_rules)} 个匹配规则")
            import copy as _c
            return _c.deepcopy(matching_rules)

        except Exception as e:
            logger.error(f"查找匹配规则失败: {e}")
            self._update_evaluation_stats(False, 0)
            return []

    def create_rule_from_template(self, template_id: str, rule_id: str, name: str,
                                  custom_config: Dict[str, Any] = None) -> Optional[RoutingRuleConfig]:
        """从模板创建规则"""
        try:
            if template_id not in self.templates:
                logger.error(f"模板不存在: {template_id}")
                return None

            template = self.templates[template_id]

            # 创建条件
            conditions = []
            for cond_template in template.conditions_template:
                condition = RuleCondition(
                    condition_type=RuleConditionType(cond_template['condition_type']),
                    operator=RuleOperator(cond_template['operator']),
                    value=cond_template['value'],
                    field_name=cond_template.get('field_name')
                )
                conditions.append(condition)

            # 创建规则配置
            rule_config = RoutingRuleConfig(
                rule_id=rule_id,
                name=name,
                description=f"基于模板 '{template.name}' 创建",
                conditions=conditions,
                strategy=template.default_strategy,
                quality_weight=template.default_weights.get('quality_weight', 0.4),
                speed_weight=template.default_weights.get('speed_weight', 0.3),
                availability_weight=template.default_weights.get('availability_weight', 0.3)
            )

            # 应用自定义配置
            if custom_config:
                _allowed={'description','enabled','priority','condition_logic','preferred_sources','fallback_sources','strategy','min_quality_score','max_response_time','min_success_rate','quality_weight','speed_weight','availability_weight'}
                for field, value in custom_config.items():
                    if field not in _allowed:
                        logger.error(f"模板custom_config未知/身份字段拒绝: {field}"); return None
                    if field=='enabled':
                        from core.bool_parsing import strict_bool as _sb
                        try: value=_sb(value)
                        except Exception: return None
                    if field=='strategy':
                        try: value=RoutingStrategy(value)
                        except Exception: return None
                    setattr(rule_config, field, __import__('copy').deepcopy(value))

            # 创建规则
            if self.create_rule(rule_config):
                template.usage_count += 1
                return self.get_rule(rule_id)

            return None

        except Exception as e:
            logger.error(f"从模板创建规则失败: {e}")
            return None

    def validate_rule(self, rule_config: RoutingRuleConfig) -> Dict[str, Any]:
        """验证规则配置:有限数值/类型/枚举白名单,NaN 与字符串源不放行。"""
        import math as _m
        errors, warnings = [], []

        def _finite(v):
            return not isinstance(v, bool) and isinstance(v, (int, float)) \
                and _m.isfinite(float(v))

        try:
            if not isinstance(rule_config.rule_id, str) or not rule_config.rule_id.strip():
                errors.append("规则ID须非空字符串")
            if not isinstance(rule_config.name, str) or not rule_config.name.strip():
                errors.append("规则名称须非空字符串")
            if not isinstance(rule_config.description, str):
                errors.append("description须字符串")
            if isinstance(rule_config.priority, bool) \
                    or not isinstance(rule_config.priority, int):
                errors.append("priority须整数拒绝bool")
            _logic = rule_config.condition_logic
            if not isinstance(_logic, str) or _logic.strip().upper() not in ('AND', 'OR'):
                errors.append(f"condition_logic只认AND/OR: {_logic!r}")
            for _f in ('preferred_sources', 'fallback_sources'):
                _v = getattr(rule_config, _f)
                if not isinstance(_v, list) or not all(
                        isinstance(x, str) and x.strip() for x in _v):
                    errors.append(f"{_f}须非空字符串列表")
            if isinstance(rule_config.preferred_sources, list) \
                    and isinstance(rule_config.fallback_sources, list) \
                    and not rule_config.preferred_sources \
                    and not rule_config.fallback_sources:
                errors.append("必须至少指定一个首选或备用数据源")
            if not isinstance(rule_config.strategy, RoutingStrategy):
                errors.append(f"strategy须RoutingStrategy枚举: {rule_config.strategy!r}")
            from core.bool_parsing import is_valid_bool_value as _ivb
            if not _ivb(rule_config.enabled):
                errors.append("enabled须布尔值")
            if not isinstance(rule_config.conditions, list):
                errors.append("conditions须列表")
            else:
                if not rule_config.conditions:
                    warnings.append("规则没有设置条件，将匹配所有请求")
                for _c in rule_config.conditions:
                    if not isinstance(_c, RuleCondition) \
                            or not isinstance(_c.condition_type, RuleConditionType) \
                            or not isinstance(_c.operator, RuleOperator):
                        errors.append(f"条件类型/操作符须枚举: {_c!r}")
                        continue
                    _val = _c.value
                    if isinstance(_val, float) and not _m.isfinite(_val):
                        errors.append("条件值须有限")
                    if isinstance(_val, (list, tuple)) and any(
                            isinstance(x, float) and not _m.isfinite(x) for x in _val):
                        errors.append("条件列表值须有限")
                    if _c.field_name is not None and not isinstance(_c.field_name, str):
                        errors.append("field_name须字符串或None")
                    if _c.operator in (RuleOperator.CONTAINS, RuleOperator.NOT_CONTAINS,
                                       RuleOperator.REGEX_MATCH):
                        if not isinstance(_val, str) or not _val:
                            errors.append("contains/regex条件期望须非空字符串")
                    if _c.operator in (RuleOperator.GREATER_THAN, RuleOperator.LESS_THAN,
                                       RuleOperator.GREATER_EQUAL, RuleOperator.LESS_EQUAL):
                        if not _finite(_val):
                            errors.append("数值比较条件期望须有限非bool数值")
                    if _c.operator in (RuleOperator.IN_LIST, RuleOperator.NOT_IN_LIST):
                        if not isinstance(_val, (list, tuple)):
                            errors.append("in_list条件期望须列表")
            for _f, _lo, _hi in (('min_quality_score', 0, 1),
                                 ('min_success_rate', 0, 1),
                                 ('quality_weight', 0, 1),
                                 ('speed_weight', 0, 1),
                                 ('availability_weight', 0, 1)):
                _v = getattr(rule_config, _f)
                if not _finite(_v) or not (_lo <= float(_v) <= _hi):
                    errors.append(f"{_f}须[{_lo},{_hi}]有限数: {_v!r}")
            if not _finite(rule_config.max_response_time) \
                    or float(rule_config.max_response_time) <= 0:
                errors.append(f"max_response_time须有限正数: {rule_config.max_response_time!r}")
            if all(_finite(getattr(rule_config, _f)) for _f in
                   ('quality_weight', 'speed_weight', 'availability_weight')):
                total_weight = (rule_config.quality_weight + rule_config.speed_weight
                                + rule_config.availability_weight)
                if abs(total_weight - 1.0) > 0.01:
                    warnings.append(f"权重总和应为1.0，当前为{total_weight:.3f}")
            for _f in ('match_count', 'success_count'):
                _v = getattr(rule_config, _f)
                if isinstance(_v, bool) or not isinstance(_v, int) or _v < 0:
                    errors.append(f"{_f}须非负整数")
            return {'is_valid': not errors, 'errors': errors, 'warnings': warnings}
        except Exception as e:
            logger.error(f"验证规则失败: {e}")
            return {'is_valid': False, 'errors': [f'验证过程异常: {e}'], 'warnings': []}

    def export_rules(self, rule_ids: List[str] = None) -> Dict[str, Any]:
        """导出规则配置"""
        try:
            if rule_ids is None:
                rules_to_export = self.rules
            else:
                rules_to_export = {rid: self.rules[rid] for rid in rule_ids if rid in self.rules}

            export_data = {
                'version': '1.0',
                'exported_at': datetime.now().isoformat(),
                'rules': {}
            }

            for rule_id, rule_config in rules_to_export.items():
                # 转换为可序列化格式
                rule_dict = asdict(rule_config)

                # 转换枚举值
                for condition in rule_dict['conditions']:
                    condition['condition_type'] = condition['condition_type'].value
                    condition['operator'] = condition['operator'].value

                rule_dict['strategy'] = rule_dict['strategy'].value
                rule_dict['created_at'] = rule_config.created_at.isoformat()
                rule_dict['updated_at'] = rule_config.updated_at.isoformat()

                export_data['rules'][rule_id] = rule_dict

            return export_data

        except Exception as e:
            logger.error(f"导出规则失败: {e}")
            return {}

    def import_rules(self, import_data: Dict[str, Any], overwrite: bool = False) -> Dict[str, Any]:
        """导入规则配置"""
        from core.bool_parsing import strict_bool as _sb
        try: overwrite=_sb(overwrite)
        except Exception: return {'success_count':0,'error_count':1,'errors':['overwrite须布尔']}
        try:
            import_result = {
                'success_count': 0,
                'error_count': 0,
                'errors': []
            }

            rules_data = import_data.get('rules', {})
            if not rules_data:
                # 空导入不报0/0冒充完成
                return {'success_count': 0, 'error_count': 1,
                        'errors': ['导入数据无rules,空导入拒绝']}

            for rule_id, rule_dict in rules_data.items():
                try:
                    # 检查是否已存在
                    if rule_id in self.rules and not overwrite:
                        import_result['errors'].append(f"规则 {rule_id} 已存在，跳过")
                        import_result['error_count'] += 1
                        continue

                    # 转换条件
                    conditions = []
                    for cond_dict in rule_dict.get('conditions', []):
                        condition = RuleCondition(
                            condition_type=RuleConditionType(cond_dict['condition_type']),
                            operator=RuleOperator(cond_dict['operator']),
                            value=cond_dict['value'],
                            field_name=cond_dict.get('field_name')
                        )
                        conditions.append(condition)

                    # 创建规则配置
                    rule_config = RoutingRuleConfig(
                        rule_id=rule_id,
                        name=rule_dict['name'],
                        description=rule_dict['description'],
                        priority=rule_dict.get('priority', 100),
                        conditions=conditions,
                        condition_logic=rule_dict.get('condition_logic', 'AND'),
                        preferred_sources=rule_dict.get('preferred_sources', []),
                        fallback_sources=rule_dict.get('fallback_sources', []),
                        strategy=RoutingStrategy(rule_dict.get('strategy', 'balanced')),
                        min_quality_score=rule_dict.get('min_quality_score', 0.8),
                        max_response_time=rule_dict.get('max_response_time', 5.0),
                        min_success_rate=rule_dict.get('min_success_rate', 0.95),
                        quality_weight=rule_dict.get('quality_weight', 0.4),
                        speed_weight=rule_dict.get('speed_weight', 0.3),
                        availability_weight=rule_dict.get('availability_weight', 0.3),
                        enabled=(rule_dict.get('enabled') is True or rule_dict.get('enabled') == 1 or str(rule_dict.get('enabled')).lower() in ('true','1'))
                    )

                    # 验证规则
                    validation = self.validate_rule(rule_config)
                    if not validation['is_valid']:
                        import_result['errors'].append(f"规则 {rule_id} 验证失败: {validation['errors']}")
                        import_result['error_count'] += 1
                        continue

                    # 创建或更新规则
                    if overwrite and rule_id in self.rules:
                        _old_rule = self.rules[rule_id]
                        self.rules[rule_id] = rule_config
                        if self._save_rule_to_config(rule_config):
                            self._clear_cache()  # 覆盖后陈旧匹配缓存不得继续服役
                            import_result['success_count'] += 1
                        else:
                            self.rules[rule_id] = _old_rule  # 落盘失败回滚防分叉
                            import_result['error_count'] += 1
                            import_result['errors'].append(
                                f"覆盖规则 {rule_id} 落盘失败,已回滚")
                    else:
                        if self.create_rule(rule_config):
                            import_result['success_count'] += 1
                        else:
                            import_result['error_count'] += 1
                            import_result['errors'].append(f"创建规则 {rule_id} 失败")

                except Exception as e:
                    import_result['errors'].append(f"导入规则 {rule_id} 失败: {e}")
                    import_result['error_count'] += 1

            return import_result

        except Exception as e:
            logger.error(f"导入规则失败: {e}")
            return {
                'success_count': 0,
                'error_count': 1,
                'errors': [f'导入过程异常: {e}']
            }

    def _save_rule_to_config(self, rule_config: RoutingRuleConfig) -> bool:
        """保存规则到配置服务"""
        try:
            # 获取现有配置(深拷贝副本上改,保存失败不污染源配置)
            config_data = __import__("copy").deepcopy(self.config_service.get("routing_rules", {}))
            if not isinstance(config_data, dict):
                return False

            # 转换为可序列化格式
            rule_dict = asdict(rule_config)

            # 转换枚举和日期
            for condition in rule_dict['conditions']:
                condition['condition_type'] = condition['condition_type'].value
                condition['operator'] = condition['operator'].value

            rule_dict['strategy'] = rule_dict['strategy'].value
            rule_dict['created_at'] = rule_config.created_at.isoformat()
            rule_dict['updated_at'] = rule_config.updated_at.isoformat()

            # 更新配置
            config_data[rule_config.rule_id] = rule_dict

            return __import__("core.bool_parsing",fromlist=["receipt_ok"]).receipt_ok(self.config_service.set("routing_rules", __import__("copy").deepcopy(config_data)))
        except Exception as e:
            logger.error(f"保存规则到配置失败: {e}")
            return False

    def _remove_rule_from_config(self, rule_id: str) -> bool:
        """从配置服务中删除规则"""
        try:
            config_data = __import__("copy").deepcopy(self.config_service.get("routing_rules", {}))
            if not isinstance(config_data, dict):
                return False

            if rule_id in config_data:
                del config_data[rule_id]
                return __import__("core.bool_parsing",fromlist=["receipt_ok"]).receipt_ok(self.config_service.set("routing_rules", __import__("copy").deepcopy(config_data)))
            return True
        except Exception as e:
            logger.error(f"从配置删除规则失败: {e}")
            return False

    def _generate_cache_key(self, context: Dict[str, Any]) -> str:
        """生成缓存键"""
        try:
            # 使用主要字段生成缓存键
            import json as _json
            def _norm(v):
                if isinstance(v,dict): return {'__dict__':[[type(k).__name__,str(k),_norm(x)] for k,x in sorted(v.items(),key=lambda kv:(type(kv[0]).__name__,str(kv[0])))]}
                if isinstance(v,(list,tuple)): return {f'__{type(v).__name__}__':[_norm(x) for x in v]}
                if isinstance(v,(str,int,float,bool)) or v is None: return [type(v).__name__,v]
                return ['__uncacheable__',__import__('uuid').uuid4().hex]
            return _json.dumps(_norm(context), sort_keys=True)

        except Exception as e:
            logger.error(f"生成缓存键失败: {e}")
            import uuid as _uuid
            return f"uncacheable:{_uuid.uuid4().hex}"  # 异常不共键default串规则

    def _is_cache_valid(self) -> bool:
        """检查缓存是否有效"""
        return is_fresh_dt(self._last_cache_update, self._cache_ttl)

    def _clear_cache(self):
        """清除缓存"""
        try:
            self._rule_cache.clear()
            self._last_cache_update = datetime.now()
        except Exception as e:
            logger.error(f"清除缓存失败: {e}")

    def _update_evaluation_stats(self, success: bool, evaluation_time: float):
        """更新评估统计"""
        try:
            self.rule_stats['total_evaluations'] += 1

            if success:
                self.rule_stats['successful_matches'] += 1
            else:
                self.rule_stats['failed_evaluations'] += 1

            # 更新平均评估时间
            total_evals = self.rule_stats['total_evaluations']
            current_avg = self.rule_stats['avg_evaluation_time']
            self.rule_stats['avg_evaluation_time'] = (current_avg * (total_evals - 1) + evaluation_time) / total_evals

        except Exception as e:
            logger.error(f"更新评估统计失败: {e}")

    def get_rule_statistics(self) -> Dict[str, Any]:
        """获取规则统计信息"""
        try:
            stats = {
                'total_rules': len(self.rules),
                'enabled_rules': len([r for r in self.rules.values() if r.enabled]),
                'disabled_rules': len([r for r in self.rules.values() if not r.enabled]),
                'evaluation_stats': self.rule_stats.copy(),
                'rule_usage': {}
            }

            # 规则使用统计
            for rule_id, rule in self.rules.items():
                stats['rule_usage'][rule_id] = {
                    'match_count': rule.match_count,
                    'success_count': rule.success_count,
                    'success_rate': rule.success_count / rule.match_count if rule.match_count > 0 else None  # 无样本未评估,不报0%
                }

            return stats

        except Exception as e:
            logger.error(f"获取规则统计失败: {e}")
            return {}

    def start_monitoring(self):
        """启动规则监控"""
        try:
            if self._monitoring_active:
                return

            self._monitoring_active = True
            self._monitor_thread = threading.Thread(target=self._monitoring_loop, daemon=True)
            self._monitor_thread.start()

            logger.info("路由规则监控已启动")

        except Exception as e:
            logger.error(f"启动规则监控失败: {e}")

    def stop_monitoring(self) -> bool:
        """停止规则监控;未真停返False。"""
        try:
            self._monitoring_active = False
            if self._monitor_thread:
                self._monitor_thread.join(timeout=5)
            if self._monitor_thread and self._monitor_thread.is_alive():
                logger.error("路由规则监控线程未真停"); return False
            logger.info("路由规则监控已停止"); return True
        except Exception as e:
            logger.error(f"停止规则监控失败: {e}"); return False

    def _monitoring_loop(self):
        """监控循环"""
        while self._monitoring_active:
            try:
                # 清理过期缓存
                if not self._is_cache_valid():
                    self._clear_cache()

                # 检查规则性能
                self._check_rule_performance()

                # 等待下一轮检查
                threading.Event().wait(300)  # 每5分钟检查一次

            except Exception as e:
                logger.error(f"规则监控循环异常: {e}")
                threading.Event().wait(30)

    def _check_rule_performance(self):
        """检查规则性能"""
        try:
            # 检查低效规则
            for rule_id, rule in self.rules.items():
                if rule.match_count > 100:  # 足够的样本
                    success_rate = rule.success_count / rule.match_count
                    if success_rate < 0.8:  # 成功率低于80%
                        logger.warning(f"规则 {rule_id} 成功率较低: {success_rate:.2%}")

        except Exception as e:
            logger.error(f"检查规则性能失败: {e}")

    def cleanup(self):
        """清理资源"""
        try:
            self.stop_monitoring()
            self._clear_cache()
            logger.info("路由规则管理器资源清理完成")
        except Exception as e:
            logger.error(f"资源清理失败: {e}")
