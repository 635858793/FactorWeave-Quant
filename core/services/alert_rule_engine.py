"""
告警规则引擎

提供灵活的告警规则定义、评估和执行功能。
支持多种告警条件、动作和通知方式。

作者: FactorWeave-Quant团队
版本: 1.0
日期: 2025-09-29
"""

import asyncio
import threading
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any, Callable, Union
from dataclasses import dataclass, field
from enum import Enum
import json
import re
from abc import ABC, abstractmethod

from loguru import logger
from .alert_deduplication_service import AlertDeduplicationService, AlertLevel, AlertMessage


_REGEX_PATTERN_MAX = 512
_REGEX_VALUE_MAX = 8192
# 嵌套量词 (a+)+ / (a*)* 等灾难性回溯形态:拒绝评估(未知),不挂死告警线程
_NESTED_QUANT_RE = re.compile(r"\([^()]*[+*][^()]*\)\s*(?:[+*]|\{\d*,?\d*\})")


def _safe_regex_search(pattern, value, match=False):
    """限长+嵌套量词拒绝+非法正则返回 None(未知),合法正则正常匹配。"""
    if len(pattern) > _REGEX_PATTERN_MAX or len(value) > _REGEX_VALUE_MAX:
        logger.warning("告警正则 pattern/value 超长,拒绝评估")
        return None
    if _NESTED_QUANT_RE.search(pattern):
        logger.warning(f"告警正则含嵌套量词(疑似ReDoS),拒绝评估: {pattern[:80]!r}")
        return None
    try:
        rx = re.compile(pattern)
    except re.error:
        logger.warning(f"告警正则非法,评估未知: {pattern[:80]!r}")
        return None
    return bool(rx.match(value) if match else rx.search(value))


class RuleConditionType(Enum):
    """规则条件类型"""
    THRESHOLD = "threshold"          # 阈值条件
    TREND = "trend"                 # 趋势条件
    PATTERN = "pattern"             # 模式条件
    COMPOSITE = "composite"         # 复合条件
    CUSTOM = "custom"               # 自定义条件


class RuleActionType(Enum):
    """规则动作类型"""
    LOG = "log"                     # 记录日志
    EMAIL = "email"                 # 发送邮件
    SMS = "sms"                     # 发送短信
    WEBHOOK = "webhook"             # 调用Webhook
    CALLBACK = "callback"           # 执行回调函数
    CUSTOM = "custom"               # 自定义动作


@dataclass
class RuleCondition:
    """规则条件"""
    condition_type: RuleConditionType
    metric_name: str
    operator: str  # >, <, >=, <=, ==, !=, contains, matches
    threshold_value: Any
    time_window_minutes: int = 5
    evaluation_frequency_seconds: int = 60
    metadata: Dict[str, Any] = field(default_factory=dict)

    def evaluate(self, current_value: Any, historical_values: List[Any] = None):  # True/False/None未知
        """
        评估条件是否满足

        Args:
            current_value: 当前值
            historical_values: 历史值列表

        Returns:
            bool: 条件是否满足
        """
        try:
            if self.condition_type == RuleConditionType.THRESHOLD:
                return self._evaluate_threshold(current_value)
            elif self.condition_type == RuleConditionType.TREND:
                return self._evaluate_trend(current_value, historical_values or [])
            elif self.condition_type == RuleConditionType.PATTERN:
                return self._evaluate_pattern(current_value)
            else:
                return None  # 未知条件类型未评估,不冒充未满足
        except Exception as e:
            logger.error(f"条件评估失败: {e}")
            return None

    def _evaluate_threshold(self, current_value: Any):
        """评估阈值条件;NaN/转换失败=None未知,不静默不告警"""
        try:
            import math as _math
            if self.operator in (">", "<", ">=", "<="):
                _cv, _tv = float(current_value), float(self.threshold_value)
                if not (_math.isfinite(_cv) and _math.isfinite(_tv)):
                    return None
            if self.operator == ">":
                return float(current_value) > float(self.threshold_value)
            elif self.operator == "<":
                return float(current_value) < float(self.threshold_value)
            elif self.operator == ">=":
                return float(current_value) >= float(self.threshold_value)
            elif self.operator == "<=":
                return float(current_value) <= float(self.threshold_value)
            elif self.operator in ("==", "!="):
                import math as _m2
                try:
                    _a,_b=float(current_value),float(self.threshold_value)
                    if not (_m2.isfinite(_a) and _m2.isfinite(_b)): return None
                except (TypeError,ValueError): pass
                return (current_value == self.threshold_value) if self.operator=="==" else (current_value != self.threshold_value)
            elif self.operator == "contains":
                if not str(self.threshold_value): return None
                return str(self.threshold_value) in str(current_value)
            elif self.operator == "matches":
                _m = _safe_regex_search(str(self.threshold_value),
                                        str(current_value), match=True)
                return None if _m is None else _m
            else:
                return None
        except (ValueError, TypeError, re.error):
            return None

    def _evaluate_trend(self, current_value: Any, historical_values: List[Any]):
        """评估趋势条件;样本不足/NaN=None未知"""
        if len(historical_values) < 2:
            return None

        try:
            # 引擎历史带时间戳且已含当前值(迭代102: 此前再append当前值
            # 尾部两点相等,increasing/decreasing恒不触发);按窗口截取
            if historical_values and isinstance(historical_values[-1], (tuple, list)) \
                    and len(historical_values[-1]) == 2:
                from datetime import datetime as _dt, timedelta as _td
                _now = historical_values[-1][0]
                _win = _td(minutes=max(0, int(self.time_window_minutes or 0)))
                _vals = [v for ts, v in historical_values
                         if isinstance(ts, _dt) and _now - _win <= ts <= _now]
                if len(_vals) < 2:
                    return None
                values = [float(v) for v in _vals]
            else:
                values = [float(v) for v in historical_values] + [float(current_value)]
            import math as _math
            if not all(_math.isfinite(v) for v in values):
                return None

            if self.operator == "increasing":
                return all(a < b for a, b in zip(values, values[1:]))
            elif self.operator == "decreasing":
                return all(a > b for a, b in zip(values, values[1:]))
            elif self.operator == "stable":
                threshold = float(self.threshold_value)
                if not _math.isfinite(threshold) or threshold < 0: return None
                return (max(values) - min(values)) <= threshold  # 窗口全距,相邻步进会漏累积漂移
            else:
                return None
        except (ValueError, TypeError):
            return None

    def _evaluate_pattern(self, current_value: Any) -> bool:
        """评估模式条件"""
        try:
            pattern = str(self.threshold_value)
            value = str(current_value)

            if self.operator == "regex":
                return _safe_regex_search(pattern, value)
            elif self.operator in ("contains_all","contains_any"):
                keywords = [k.strip() for k in pattern.split(",") if k.strip()]
                if not keywords: return None
                return (all(k in value for k in keywords) if self.operator=="contains_all"
                        else any(k in value for k in keywords))
            else:
                return None
        except Exception:
            return None


@dataclass
class RuleAction:
    """规则动作"""
    action_type: RuleActionType
    target: str  # 目标地址、函数名等
    template: str = ""  # 消息模板
    parameters: Dict[str, Any] = field(default_factory=dict)
    retry_count: int = 3
    retry_delay_seconds: int = 60

    async def execute(self, alert_context: Dict[str, Any]) -> bool:
        """
        执行动作

        Args:
            alert_context: 告警上下文

        Returns:
            bool: 执行是否成功
        """
        try:
            if self.action_type == RuleActionType.LOG:
                return self._execute_log(alert_context)
            elif self.action_type == RuleActionType.EMAIL:
                return await self._execute_email(alert_context)
            elif self.action_type == RuleActionType.WEBHOOK:
                return await self._execute_webhook(alert_context)
            elif self.action_type == RuleActionType.CALLBACK:
                return self._execute_callback(alert_context)
            else:
                logger.warning(f"不支持的动作类型: {self.action_type}")
                return False
        except Exception as e:
            logger.error(f"动作执行失败: {e}")
            return False

    def _execute_log(self, alert_context: Dict[str, Any]) -> bool:
        """执行日志动作"""
        message = self._format_message(alert_context)
        level = alert_context.get("level", AlertLevel.INFO)

        if level == AlertLevel.CRITICAL:
            logger.critical(message)
        elif level == AlertLevel.ERROR:
            logger.error(message)
        elif level == AlertLevel.WARNING:
            logger.warning(message)
        else:
            logger.info(message)

        return True

    async def _execute_email(self, alert_context: Dict[str, Any]) -> bool:
        """邮件动作：真实 SMTP 发送（R7 接线）。

        Config from action parameters or env FACTOR_SMTP_HOST/PORT/
        USER/PASSWORD/FROM. Missing config = honest failure, never
        fake success. parameters['smtp_factory'] is a test seam."""
        import asyncio as _asyncio
        import os as _os
        params = self.parameters or {}
        host = params.get("smtp_host") or _os.environ.get("FACTOR_SMTP_HOST", "")
        port = int(params.get("smtp_port") or _os.environ.get("FACTOR_SMTP_PORT", "587"))
        user = params.get("smtp_user") or _os.environ.get("FACTOR_SMTP_USER", "")
        password = params.get("smtp_password") or _os.environ.get("FACTOR_SMTP_PASSWORD", "")
        sender = params.get("smtp_from") or _os.environ.get("FACTOR_SMTP_FROM", "") or user
        recipients = [r.strip() for r in str(self.target).split(",") if r.strip()]
        if not host or not sender or not recipients or recipients == ["default"]:
            logger.warning(f"邮件告警 SMTP 未配置（host/from/收件人缺失），"
                           f"未发送到 {self.target}")
            return False
        from email.mime.text import MIMEText
        msg = MIMEText(self._format_message(alert_context), "plain", "utf-8")
        msg["From"] = sender
        msg["To"] = ", ".join(recipients)
        msg["Subject"] = f"[Factor告警] {alert_context.get('rule_name', self.target)}"
        factory = params.get("smtp_factory")

        def _send() -> bool:
            import smtplib
            from core.bool_parsing import strict_bool as _sb
            from .smtp_tls import (starttls_verified, plaintext_login_allowed,
                                   bounded_timeout)
            _use_tls = _sb(params.get("smtp_use_tls", True), default=True)
            _allow_plain = _sb(params.get("allow_plaintext_smtp", False), default=False)
            if not plaintext_login_allowed(_use_tls, _allow_plain, user, password):
                return False
            _timeout = bounded_timeout(params.get("smtp_timeout", 10))
            make = factory or (lambda: smtplib.SMTP(host, port, timeout=_timeout))
            with make() as server:
                if _use_tls:
                    # STARTTLS 证书+主机名校验,失败即中止,不明文发密码
                    starttls_verified(server)
                if user:
                    server.login(user, password)
                server.send_message(msg)
            return True

        try:
            return await _asyncio.to_thread(_send)
        except Exception as e:
            logger.error(f"邮件告警发送失败 {self.target}: {e}")
            return False

    async def _execute_webhook(self, alert_context: Dict[str, Any]) -> bool:
        """Webhook 动作：真实 HTTP POST（仅 http/https，5s 超时）"""
        import asyncio as _asyncio
        import json as _json
        import urllib.request
        from urllib.parse import urlparse
        if urlparse(self.target).scheme not in ("http", "https"):
            logger.warning("Webhook URL 非 http/https，拒绝发送")
            return False
        payload = _json.dumps(
            {"message": self._format_message(alert_context),
             "rule_id": alert_context.get("rule_id"),
             "rule_name": alert_context.get("rule_name"),
             "category": alert_context.get("category")},
            ensure_ascii=False).encode("utf-8")

        def _post() -> bool:
            req = urllib.request.Request(
                self.target, data=payload,
                headers={"Content-Type": "application/json"}, method="POST")
            from core.security.url_validator import safe_urlopen
            with safe_urlopen(req, timeout=5) as resp:
                return resp.status < 400

        try:
            ok = await _asyncio.to_thread(_post)
            if not ok:
                logger.warning("Webhook 告警返回非成功状态")
            return ok
        except Exception as e:
            logger.error(f"Webhook 告警发送失败: {type(e).__name__}")
            return False

    def _execute_callback(self, alert_context: Dict[str, Any]) -> bool:
        """回调动作：无回调注册表，诚实返回失败（此前假成功）"""
        logger.warning(f"回调告警渠道未接入（无注册表），未执行 {self.target}")
        return False

    def _format_message(self, alert_context: Dict[str, Any]) -> str:
        """格式化消息"""
        if not self.template:
            return json.dumps(alert_context, ensure_ascii=False, indent=2,
                              default=str)
        try:
            _ns = dict(alert_context)
            if isinstance(_ns.get('metrics'), dict):
                for _k, _v in _ns['metrics'].items():
                    _ns.setdefault(_k, _v)
            return self.template.format(**_ns)
        except KeyError as e:
            logger.warning(f"模板格式化失败，缺少参数: {e}")
            return str(alert_context)


@dataclass
class AlertRule:
    """告警规则"""
    rule_id: str
    name: str
    description: str
    conditions: List[RuleCondition]
    actions: List[RuleAction]
    level: AlertLevel = AlertLevel.WARNING
    category: str = "system"
    enabled: bool = True
    cooldown_minutes: int = 5  # 冷却时间，避免频繁告警
    max_executions_per_hour: int = 10  # 每小时最大执行次数
    tags: List[str] = field(default_factory=list)
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)

    # 运行时状态
    last_execution: Optional[datetime] = None
    execution_count: int = 0
    last_reset_hour: int = field(default_factory=lambda: datetime.now().hour)
    last_reset_date: object = field(default_factory=lambda: datetime.now().date())
    unknown_evaluations: int = 0  # 条件未评估计数,不静默吞告警

    def should_execute(self) -> bool:
        """判断是否应该执行规则"""
        from core.bool_parsing import strict_bool as _sb
        try:
            if not _sb(self.enabled): return False
        except Exception:
            return False
        import math as _m
        if (isinstance(self.cooldown_minutes,bool) or not isinstance(self.cooldown_minutes,(int,float))
                or not _m.isfinite(self.cooldown_minutes) or self.cooldown_minutes < 0
                or isinstance(self.max_executions_per_hour,bool)
                or not isinstance(self.max_executions_per_hour,(int,float))
                or not _m.isfinite(self.max_executions_per_hour)
                or self.max_executions_per_hour <= 0):
            return False  # NaN/非法冷却上限不等于无冷却无上限

        now = datetime.now()

        # 检查冷却时间
        if self.last_execution:
            _age=(now-self.last_execution).total_seconds()
            if _age < -60:
                self.last_execution=None  # 未来时间按过期,不抑制告警
            elif _age < self.cooldown_minutes*60:
                return False

        # 检查每小时执行次数限制
        current_hour = now.hour
        if current_hour != self.last_reset_hour or getattr(self,'last_reset_date',None) != now.date():
            self.execution_count = 0
            self.last_reset_hour = current_hour
            self.last_reset_date = now.date()

        if self.execution_count >= self.max_executions_per_hour:
            return False

        return True

    def mark_executed(self) -> None:
        """标记规则已执行"""
        self.last_execution = datetime.now()
        self.execution_count += 1

    async def evaluate_and_execute(self, metrics: Dict[str, Any],
                                   historical_data: Dict[str, List[Any]] = None) -> bool:
        """
        评估条件并执行动作

        Args:
            metrics: 当前指标值
            historical_data: 历史数据

        Returns:
            bool: 是否触发了告警
        """
        if not self.should_execute():
            return False

        # 评估所有条件
        conditions_met = True
        for condition in self.conditions:
            metric_value = metrics.get(condition.metric_name)
            if metric_value is None:
                self.unknown_evaluations += 1
                conditions_met = False
                break

            historical_values = historical_data.get(condition.metric_name, []) if historical_data else []
            _res = condition.evaluate(metric_value, historical_values)
            if _res is None:
                self.unknown_evaluations += 1
                logger.warning(f"规则 {self.name} 条件 {condition.metric_name} 未评估(NaN/转换失败/样本不足),不冒充未满足")
                conditions_met = False
                break
            if not _res:
                conditions_met = False
                break

        if not conditions_met:
            return False

        # 执行所有动作
        _first = self.conditions[0] if self.conditions else None
        alert_context = {
            "rule_id": self.rule_id,
            "rule_name": self.name,
            "level": self.level,
            "category": self.category,
            "description": self.description,
            "metrics": metrics,
            "metric_name": _first.metric_name if _first else "",
            "metric_type": _first.metric_name if _first else "",
            "operator": _first.operator if _first else "",
            "threshold_value": _first.threshold_value if _first else "",
            "current_value": metrics.get(_first.metric_name, "") if _first else "",
            "timestamp": datetime.now().isoformat(),
            "tags": self.tags
        }

        success_count = 0
        for action in self.actions:
            try:
                if await action.execute(alert_context):
                    success_count += 1
            except Exception as e:
                logger.error(f"动作执行失败: {e}")

        if success_count == 0:
            # 全失败不标记已执行(不进冷却抑制重试),不报已触发
            self.last_action_error = (
                f'all_{len(self.actions)}_actions_failed')
            logger.error(f"规则 {self.name} 告警动作全失败,不进冷却可重试")
            return False
        self.last_action_error = None
        self.last_execution_degraded = success_count < len(self.actions)
        self.mark_executed()
        logger.info(f"规则 {self.name} 触发告警，执行了 {success_count}/{len(self.actions)} 个动作")
        return True


class AlertRuleEngine:
    """
    告警规则引擎

    管理告警规则的注册、评估和执行。
    支持实时监控和批量处理。
    """

    def __init__(self, dedup_service: AlertDeduplicationService = None):
        """
        初始化告警规则引擎

        Args:
            dedup_service: 告警去重服务
        """
        self.dedup_service = dedup_service
        self.logger = logger.bind(module="AlertRuleEngine")

        # 规则存储
        self._rules: Dict[str, AlertRule] = {}
        self._rule_lock = threading.RLock()

        # 监控状态
        self._monitoring = False
        self._monitor_task = None
        self._monitor_thread = None
        self._monitor_event_loop = None
        self._monitor_interval = 60  # 秒

        # 指标数据缓存
        self._metrics_cache: Dict[str, Any] = {}
        self._metrics_ts: Dict[str, Any] = {}
        self.metrics_max_age_seconds = 300
        self._historical_cache: Dict[str, List[Any]] = {}
        self._cache_lock = threading.RLock()

        # 统计信息
        self._stats = {
            "total_rules": 0,
            "active_rules": 0,
            "total_evaluations": 0,
            "triggered_alerts": 0,
            "failed_evaluations": 0
        }

        self.logger.info("告警规则引擎初始化完成")

    def add_rule(self, rule: AlertRule) -> bool:
        """
        添加告警规则

        Args:
            rule: 告警规则

        Returns:
            bool: 添加是否成功
        """
        if not getattr(rule, 'conditions', None) or not getattr(rule, 'actions', None):
            self.logger.error(f"空条件/空动作规则拒绝添加: {getattr(rule,'rule_id',None)}")
            return False
        rule = __import__('copy').deepcopy(rule)
        from core.bool_parsing import strict_bool as _sb3
        import math as _m3
        try: rule.enabled = _sb3(rule.enabled)
        except Exception: return False
        if (not isinstance(rule.cooldown_minutes,(int,float)) or isinstance(rule.cooldown_minutes,bool)
                or not _m3.isfinite(rule.cooldown_minutes) or rule.cooldown_minutes < 0
                or not isinstance(rule.max_executions_per_hour,(int,float))
                or isinstance(rule.max_executions_per_hour,bool)
                or not _m3.isfinite(rule.max_executions_per_hour)
                or rule.max_executions_per_hour <= 0):
            self.logger.error(f"规则冷却/上限非法拒绝添加: {rule.rule_id}")
            return False
        with self._rule_lock:
            if rule.rule_id in self._rules:
                self.logger.warning(f"规则 {rule.rule_id} 已存在，将被覆盖")

            self._rules[rule.rule_id] = rule
            self._update_stats()

            self.logger.info(f"添加告警规则: {rule.name} ({rule.rule_id})")
            return True

    def remove_rule(self, rule_id: str) -> bool:
        """
        移除告警规则

        Args:
            rule_id: 规则ID

        Returns:
            bool: 移除是否成功
        """
        with self._rule_lock:
            if rule_id in self._rules:
                rule = self._rules.pop(rule_id)
                self._update_stats()
                self.logger.info(f"移除告警规则: {rule.name} ({rule_id})")
                return True

            return False

    def get_rule(self, rule_id: str) -> Optional[AlertRule]:
        """
        获取告警规则

        Args:
            rule_id: 规则ID

        Returns:
            Optional[AlertRule]: 规则对象
        """
        with self._rule_lock:
            _r=self._rules.get(rule_id)
            return __import__('copy').deepcopy(_r) if _r is not None else None

    def list_rules(self, enabled_only: bool = False) -> List[AlertRule]:
        """
        列出所有规则

        Args:
            enabled_only: 是否只返回启用的规则

        Returns:
            List[AlertRule]: 规则列表
        """
        from core.bool_parsing import strict_bool as _sb_list
        with self._rule_lock:
            rules = list(self._rules.values())

            if _sb_list(enabled_only):
                rules = [rule for rule in rules if _sb_list(rule.enabled)]

            return __import__('copy').deepcopy(sorted(rules, key=lambda x: x.created_at, reverse=True))

    def update_metrics(self, metrics: Dict[str, Any]) -> None:
        """
        更新指标数据

        Args:
            metrics: 指标数据
        """
        with self._cache_lock:
            _now = datetime.now()
            # 指标键数上限防任意键无界增长
            for _k in list(metrics):
                if _k not in self._metrics_cache and len(self._metrics_cache) >= 512:
                    _old = min(self._metrics_ts, key=lambda k: self._metrics_ts[k]) if self._metrics_ts else None
                    if _old is not None:
                        self._metrics_cache.pop(_old,None); self._metrics_ts.pop(_old,None); self._historical_cache.pop(_old,None)
            _items=list(metrics.items())[:512]
            self._metrics_cache.update(__import__('copy').deepcopy(dict(_items)))
            for _k,_v in _items: self._metrics_ts[_k] = _now
            while len(self._metrics_cache)>512:
                _old=min(self._metrics_ts, key=lambda k: self._metrics_ts[k])
                self._metrics_cache.pop(_old,None); self._metrics_ts.pop(_old,None); self._historical_cache.pop(_old,None)

            # 更新历史数据
            for metric_name, value in _items:
                if metric_name not in self._historical_cache:
                    self._historical_cache[metric_name] = []

                self._historical_cache[metric_name].append(
                    (datetime.now(), __import__('copy').deepcopy(value)))

                # 限制历史数据长度
                if len(self._historical_cache[metric_name]) > 100:
                    self._historical_cache[metric_name] = self._historical_cache[metric_name][-50:]

    async def evaluate_rules(self, metrics: Dict[str, Any] = None) -> List[str]:
        """
        评估所有规则

        Args:
            metrics: 指标数据（可选，如果不提供则使用缓存的数据）

        Returns:
            List[str]: 触发的规则ID列表
        """
        if metrics:
            self.update_metrics(metrics)

        triggered_rules = []
        # 锁内快照、锁外执行(迭代102: 持threading锁跨await网络IO阻塞
        # add/remove/list;指标活引用传给动作可被篡改)
        with self._rule_lock:
            _rules = list(self._rules.values())
        with self._cache_lock:
            _now = datetime.now()
            _max_age = getattr(self,'metrics_max_age_seconds',300)
            _stale = [k for k,ts in self._metrics_ts.items()
                      if not (0 <= (_now-ts).total_seconds() <= _max_age)]
            for _k in _stale:
                self._metrics_cache.pop(_k,None); self._metrics_ts.pop(_k,None)
            _metrics = __import__('copy').deepcopy(self._metrics_cache)
            _historical = __import__('copy').deepcopy(self._historical_cache)
        for rule in _rules:
            _claimed = False
            try:
                with self._rule_lock:
                    if self._rules.get(rule.rule_id) is not rule:
                        continue  # 快照后已删除/替换,禁用后不发
                    from core.bool_parsing import strict_bool as _sb2
                    try:
                        if not _sb2(rule.enabled): continue
                    except Exception: continue
                    if getattr(rule,'_eval_inflight',False):
                        continue  # 并发评估防双发绕冷却/上限
                    rule._eval_inflight = True; _claimed = True
                    self._stats["total_evaluations"] += 1
                if await rule.evaluate_and_execute(_metrics, _historical):
                    triggered_rules.append(rule.rule_id)
                    with self._rule_lock:
                        self._stats["triggered_alerts"] += 1
                    if self.dedup_service:
                        self.dedup_service.process_alert(
                            level=rule.level, category=rule.category,
                            message=f"规则 {rule.name} 触发告警",
                            source="AlertRuleEngine",
                            metadata={"rule_id": rule.rule_id,
                                      "rule_name": rule.name,
                                      "metrics": __import__('copy').deepcopy(_metrics)})
            except Exception as e:
                with self._rule_lock:
                    self._stats["failed_evaluations"] += 1
                self.logger.error(f"规则 {rule.rule_id} 评估失败: {e}")
            finally:
                if _claimed:
                    with self._rule_lock: rule._eval_inflight = False
        return triggered_rules

    def start(self, monitor_interval: int = 60) -> None:
        """
        启动监控

        Args:
            monitor_interval: 监控间隔（秒）
        """
        if self._monitoring:
            self.logger.warning("告警规则引擎已在运行")
            return
        import math as _m
        if isinstance(monitor_interval,bool) or not isinstance(monitor_interval,(int,float)) or not _m.isfinite(monitor_interval) or monitor_interval<=0:
            raise ValueError('monitor_interval须有限正数')
        self._monitor_interval = monitor_interval
        self._monitoring = True

        # 启动监控任务 - 修复事件循环问题
        try:
            # 检查是否有运行的事件循环
            loop = asyncio.get_running_loop()
            self._monitor_task = loop.create_task(self._monitor_loop())
        except RuntimeError:
            # 没有运行的事件循环，创建新的事件循环在后台线程中运行
            import threading

            def run_monitor():
                try:
                    loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(loop)
                    self._monitor_event_loop = loop
                    self._monitor_task = loop.create_task(self._monitor_loop())
                    loop.run_forever()
                except Exception as e:
                    self.logger.error(f"监控线程启动失败: {e}")
                finally:
                    try:
                        loop.close()
                    except Exception:
                        pass

            self._monitor_thread = threading.Thread(target=run_monitor, daemon=True)
            self._monitor_thread.start()
            self._monitor_thread.join(timeout=0.2)
            if not self._monitor_thread.is_alive():
                self._monitoring = False
                self._monitor_thread = None
                raise RuntimeError('告警监控线程启动即退出')

        self.logger.info(f"告警规则引擎已启动，监控间隔: {monitor_interval}秒")

    def stop(self) -> bool:
        """停止监控; 跨线程用call_soon_threadsafe停loop并join查活,仍活返False。"""
        if not self._monitoring and self._monitor_thread is None:
            return True
        self._monitoring = False
        _loop = getattr(self, '_monitor_event_loop', None)
        if _loop is not None and _loop.is_running():
            def _shutdown():
                if self._monitor_task:
                    self._monitor_task.cancel()
                _loop.stop()
            _loop.call_soon_threadsafe(_shutdown)
        elif self._monitor_task:
            try:
                self._monitor_task.cancel()
            except Exception:
                pass
        if self._monitor_thread is not None:
            self._monitor_thread.join(timeout=5)
            if self._monitor_thread.is_alive():
                self.logger.error("告警规则引擎监控线程超时未停止,保留引用")
                return False
            self._monitor_thread = None
        self._monitor_task = None
        self._monitor_event_loop = None
        self.logger.info("告警规则引擎已停止")
        return True

    async def _monitor_loop(self) -> None:
        """监控循环"""
        while self._monitoring:
            try:
                # 评估所有规则
                await self.evaluate_rules()

                # 等待下次评估
                await asyncio.sleep(self._monitor_interval)

            except asyncio.CancelledError:
                break
            except Exception as e:
                self.logger.error(f"监控循环出错: {e}")
                await asyncio.sleep(self._monitor_interval)

    def _update_stats(self) -> None:
        """更新统计信息"""
        with self._rule_lock:
            self._stats["total_rules"] = len(self._rules)
            from core.bool_parsing import strict_bool as _sb_stats
            self._stats["active_rules"] = sum(
                1 for rule in self._rules.values() if _sb_stats(rule.enabled))

    def get_statistics(self) -> Dict[str, Any]:
        """
        获取统计信息

        Returns:
            Dict[str, Any]: 统计信息
        """
        with self._rule_lock:
            stats = self._stats.copy()

            # 添加规则分布信息
            level_distribution = {}
            category_distribution = {}

            for rule in self._rules.values():
                level = rule.level.value
                category = rule.category

                level_distribution[level] = level_distribution.get(level, 0) + 1
                category_distribution[category] = category_distribution.get(category, 0) + 1

            stats["level_distribution"] = level_distribution
            stats["category_distribution"] = category_distribution

            return stats

    def reload_rules_sync(self, rules: List) -> Dict[str, Any]:
        """热加载同步,返回逐条成败回执(转换失败保留旧规则并在回执披露,
        不再无回执假装全部生效)。"""
        _new = {}
        _applied, _failed, _retained = [], [], []
        try:
            for rule_data in rules:
                _rid = str(getattr(rule_data, 'id', '') or '')
                try:
                    if _rid and _rid in _applied:
                        raise ValueError(f'重复规则id拒绝覆盖: {_rid}')
                    business_rule = self._convert_db_rule_to_business_rule(rule_data)
                    if not business_rule:
                        raise ValueError('convert returned None')
                    _new[business_rule.rule_id] = business_rule
                    _applied.append(business_rule.rule_id)
                except Exception as e:
                    self.logger.error(f"转换规则失败 {getattr(rule_data, 'name', 'unknown')}: {e}")
                    _failed.append({'id': _rid or None, 'error': str(e)})
                    with self._rule_lock:
                        if _rid in self._rules:
                            _new[_rid] = self._rules[_rid]
                            _retained.append(_rid)
            with self._rule_lock:
                for _rid2, _r in _new.items():
                    _old = self._rules.get(_rid2)
                    if _old is not None and _old is not _r:
                        _r.last_execution = _old.last_execution
                        _r.execution_count = _old.execution_count
                        _r.last_reset_hour = _old.last_reset_hour
                        _r.unknown_evaluations = getattr(_old, 'unknown_evaluations', 0)
                self._rules = _new
                self._update_stats()
            self.logger.info(f"热加载同步完成: 成功 {len(_applied)}/{len(rules)} 失败 {len(_failed)}")
            return {'success': not _failed, 'partial': bool(_failed and _applied),
                    'degraded': bool(_failed), 'total': len(rules),
                    'converted': len(_applied), 'applied_ids': _applied,
                    'failed': _failed, 'retained_old_ids': _retained}
        except Exception as e:
            self.logger.error(f"热加载同步失败: {e}")
            return {'success': False, 'partial': False, 'degraded': True,
                    'total': len(rules) if rules else 0, 'converted': len(_applied),
                    'applied_ids': _applied,
                    'failed': _failed + [{'id': None, 'error': str(e)}],
                    'retained_old_ids': _retained}

    def _convert_db_rule_to_business_rule(self, rule_data) -> Optional[AlertRule]:
        """
        将数据库模型转换为业务模型

        Args:
            rule_data: 数据库模型 AlertRule

        Returns:
            Optional[AlertRule]: 业务模型 AlertRule，转换失败返回 None
        """
        try:
            rule_id = str(rule_data.id)
            name = rule_data.name or f"unnamed_rule_{rule_id}"
            description = rule_data.description or ""

            rule_type_map = {
                "系统资源": "system",
                "交易": "trading",
                "数据质量": "data_quality",
                "性能": "performance"
            }
            category = rule_type_map.get(rule_data.rule_type, "system")

            priority_to_level = {
                "低": AlertLevel.INFO,
                "中": AlertLevel.WARNING,
                "高": AlertLevel.ERROR,
                "紧急": AlertLevel.CRITICAL
            }
            level = priority_to_level.get(rule_data.priority, AlertLevel.WARNING)

            operator_map = {
                ">": ">",
                ">=": ">=",
                "<": "<",
                "<=": "<=",
                "==": "==",
                "!=": "!="
            }
            if rule_data.operator not in operator_map:
                raise ValueError(f"未知告警operator拒绝改语义: {rule_data.operator!r}")
            operator = operator_map[rule_data.operator]

            condition = RuleCondition(
                condition_type=RuleConditionType.THRESHOLD,
                metric_name=rule_data.metric_name,
                operator=operator,
                threshold_value=float(rule_data.threshold_value),
                time_window_minutes=5,
                evaluation_frequency_seconds=rule_data.check_interval
            )

            from core.bool_parsing import strict_bool as _sb4
            if _sb4(getattr(rule_data, 'sms_notification', False)):
                raise ValueError('短信告警渠道未接入,拒绝以LOG冒充短信通知')
            actions = []
            if _sb4(rule_data.desktop_notification) or _sb4(rule_data.sound_notification):
                actions.append(RuleAction(
                    action_type=RuleActionType.LOG,
                    target="internal",
                    template=rule_data.message_template or "{rule_name} 触发告警: {metric_name} {operator} {threshold_value}"
                ))

            if _sb4(rule_data.email_notification):
                actions.append(RuleAction(
                    action_type=RuleActionType.EMAIL,
                    target=rule_data.email_recipients or "default",
                    template=rule_data.message_template
                ))

            if _sb4(rule_data.webhook_notification):
                actions.append(RuleAction(
                    action_type=RuleActionType.WEBHOOK,
                    target=rule_data.webhook_url or "default",
                    template=rule_data.message_template
                ))

            if _sb4(rule_data.dingtalk_notification):
                actions.append(RuleAction(
                    action_type=RuleActionType.WEBHOOK,
                    target=rule_data.dingtalk_webhook_url or "default_dingtalk",
                    template=rule_data.message_template
                ))

            if not actions:
                actions.append(RuleAction(
                    action_type=RuleActionType.LOG,
                    target="internal",
                    template="{rule_name} 触发告警"
                ))

            business_rule = AlertRule(
                rule_id=rule_id,
                name=name,
                description=description,
                conditions=[condition],
                actions=actions,
                level=level,
                category=category,
                enabled=_sb4(rule_data.enabled),
                cooldown_minutes=(max(1,-(-int(rule_data.silence_period)//60))
                                  if rule_data.silence_period and rule_data.silence_period > 0 else 5),
                max_executions_per_hour=(rule_data.max_alerts if isinstance(rule_data.max_alerts,(int,float))
                                         and not isinstance(rule_data.max_alerts,bool)
                                         and rule_data.max_alerts > 0 else (_ for _ in ()).throw(ValueError('max_alerts须正数'))),
                created_at=datetime.fromisoformat(rule_data.created_at) if rule_data.created_at else datetime.now(),
                updated_at=datetime.fromisoformat(rule_data.updated_at) if rule_data.updated_at else datetime.now()
            )

            return business_rule

        except Exception as e:
            self.logger.error(f"转换规则详细失败: {e}")
            return None

    def dispose(self) -> None:
        """清理资源"""
        self.stop()
        self.logger.info("告警规则引擎已清理")


# 全局服务实例
_alert_rule_engine: Optional[AlertRuleEngine] = None


def get_alert_rule_engine(dedup_service: AlertDeduplicationService = None) -> AlertRuleEngine:
    """
    获取告警规则引擎的全局实例

    Args:
        dedup_service: 告警去重服务

    Returns:
        AlertRuleEngine: 引擎实例
    """
    global _alert_rule_engine

    if _alert_rule_engine is not None:
        if dedup_service is not None and _alert_rule_engine.dedup_service is not dedup_service:
            raise RuntimeError('AlertRuleEngine单例已绑其他dedup_service,拒绝静默串绑')
        return _alert_rule_engine
    _alert_rule_engine = AlertRuleEngine(dedup_service)
    return _alert_rule_engine


def initialize_alert_rule_engine(event_bus=None, dedup_service=None) -> AlertRuleEngine:
    """
    初始化告警规则引擎

    Args:
        event_bus: 事件总线（暂未使用）
        dedup_service: 告警去重服务

    Returns:
        AlertRuleEngine: 引擎实例
    """
    global _alert_rule_engine

    if _alert_rule_engine is not None:
        _alert_rule_engine.dispose()

    _alert_rule_engine = AlertRuleEngine(dedup_service)
    return _alert_rule_engine
