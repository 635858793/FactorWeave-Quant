"""
统一通知服务 - 架构精简重构版本

整合所有通知管理器功能，提供统一的消息通知和警报管理接口。
整合NotificationService、AlertRuleEngine、AlertDeduplicationService等。
完全重构以符合15个核心服务的架构精简目标。
"""

import threading
import time
import uuid
import smtplib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, List, Optional, Union, Callable, Set
from collections import defaultdict, deque
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import json
import asyncio

from loguru import logger

from .base_service import BaseService
from ..events import EventBus, get_event_bus
from ..containers import ServiceContainer, get_service_container


class NotificationType(Enum):
    """通知类型"""
    EMAIL = "email"
    SMS = "sms"
    PUSH = "push"
    WEBHOOK = "webhook"
    DINGTALK = "dingtalk"
    DESKTOP = "desktop"
    SOUND = "sound"
    SYSTEM = "system"


class AlertLevel(Enum):
    """警报级别"""
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


class AlertStatus(Enum):
    """警报状态"""
    PENDING = "pending"
    SENT = "sent"
    DELIVERED = "delivered"
    FAILED = "failed"
    PARTIAL = "partial"  # 部分渠道成功,失败渠道见channel_results
    SUPPRESSED = "suppressed"


class RuleCondition(Enum):
    """规则条件"""
    GREATER_THAN = ">"
    GREATER_THAN_OR_EQUAL = ">="
    LESS_THAN = "<"
    LESS_THAN_OR_EQUAL = "<="
    EQUAL = "="
    NOT_EQUAL = "!="
    CONTAINS = "contains"
    NOT_CONTAINS = "not_contains"


@dataclass
class NotificationChannel:
    """通知渠道"""
    channel_id: str
    name: str
    notification_type: NotificationType
    config: Dict[str, Any]
    enabled: bool = True
    rate_limit: Optional[int] = None  # 每分钟发送限制
    last_sent: Optional[datetime] = None
    send_count: int = 0
    def __post_init__(self):
        from core.bool_parsing import strict_bool, is_valid_bool_value
        if not isinstance(self.channel_id, str) or not self.channel_id.strip():
            raise ValueError('channel_id须非空字符串')
        if not is_valid_bool_value(self.enabled):
            raise ValueError('enabled须布尔')
        self.enabled = strict_bool(self.enabled)
        if not isinstance(self.config, dict):
            raise ValueError('config须dict')
        self.config = __import__('copy').deepcopy(self.config)
        if self.rate_limit is not None and (isinstance(self.rate_limit, bool) or not isinstance(self.rate_limit, int) or not (1 <= self.rate_limit <= 100000)):
            raise ValueError('rate_limit须正整数')
        if isinstance(self.send_count, bool) or not isinstance(self.send_count, int) or self.send_count < 0:
            raise ValueError('send_count须非负整数')


@dataclass
class AlertRule:
    """警报规则"""
    rule_id: str
    name: str
    description: str
    metric_name: str
    condition: RuleCondition
    threshold_value: Union[float, str]
    alert_level: AlertLevel
    channels: List[str]  # 通知渠道ID列表
    enabled: bool = True
    cooldown_minutes: int = 60  # 冷却时间
    consecutive_triggers: int = 1  # 连续触发次数
    created_time: datetime = field(default_factory=datetime.now)
    last_triggered: Optional[datetime] = None
    trigger_count: int = 0
    metadata: Dict[str, Any] = field(default_factory=dict)
    def __post_init__(self):
        import math as _m
        from core.bool_parsing import strict_bool, is_valid_bool_value
        if not isinstance(self.rule_id, str) or not self.rule_id.strip():
            raise ValueError('rule_id须非空字符串')
        if not is_valid_bool_value(self.enabled):
            raise ValueError('enabled须布尔')
        self.enabled = strict_bool(self.enabled)
        if isinstance(self.threshold_value, (int, float)) and (isinstance(self.threshold_value, bool) or not _m.isfinite(float(self.threshold_value))):
            raise ValueError('threshold_value须有限')
        if not isinstance(self.channels, (list, tuple)) or len(self.channels) > 100 or any(not isinstance(c, str) or not c.strip() for c in self.channels):
            raise ValueError('channels须限长字符串列表')
        self.channels = list(self.channels)
        for _f, _lo, _hi in (('cooldown_minutes',0,100000),('consecutive_triggers',1,10000),('trigger_count',0,10**9)):
            _v = getattr(self, _f)
            if isinstance(_v, bool) or not isinstance(_v, int) or not (_lo <= _v <= _hi):
                raise ValueError(f'{_f}域非法')
        if not isinstance(self.metadata, dict):
            raise ValueError('metadata须dict')
        self.metadata = __import__('copy').deepcopy(self.metadata)


@dataclass
class AlertMessage:
    """警报消息"""
    message_id: str
    rule_id: str
    alert_level: AlertLevel
    title: str
    content: str
    channels: List[str]
    status: AlertStatus = AlertStatus.PENDING
    created_time: datetime = field(default_factory=datetime.now)
    sent_time: Optional[datetime] = None
    delivered_time: Optional[datetime] = None
    retry_count: int = 0
    max_retries: int = 3
    metadata: Dict[str, Any] = field(default_factory=dict)
    channel_results: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    @property
    def is_expired(self) -> bool:
        """检查消息是否过期"""
        # 终态7天过期可清理, 不永生无界 (迭代112)
        _hours = 24*7 if self.status in [AlertStatus.DELIVERED, AlertStatus.SUPPRESSED] else 24
        return datetime.now() > self.created_time + timedelta(hours=_hours)


@dataclass
class NotificationTemplate:
    """通知模板"""
    template_id: str
    name: str
    notification_type: NotificationType
    subject_template: str
    content_template: str
    variables: List[str] = field(default_factory=list)
    created_time: datetime = field(default_factory=datetime.now)


@dataclass
class NotificationStats:
    """通知统计"""
    total_sent: int = 0
    total_delivered: int = 0
    total_failed: int = 0
    total_suppressed: int = 0
    email_sent: int = 0
    sms_sent: int = 0
    push_sent: int = 0
    webhook_sent: int = 0
    dingtalk_sent: int = 0
    desktop_sent: int = 0
    sound_sent: int = 0
    avg_delivery_time: Optional[float] = None  # 无渠道回执数据时为 None,不编造 0.0
    last_update: datetime = field(default_factory=datetime.now)


@dataclass
class NotificationHistoryRecord:
    """通知历史记录"""
    record_id: str
    message_id: str
    title: str
    content: str
    alert_level: AlertLevel
    channels: List[str]
    status: AlertStatus
    created_time: datetime
    sent_time: Optional[datetime] = None
    delivered_time: Optional[datetime] = None
    error_message: Optional[str] = None
    retry_count: int = 0
    metadata: Dict[str, Any] = field(default_factory=dict)
    channel_results: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'record_id': self.record_id,
            'message_id': self.message_id,
            'title': self.title,
            'content': self.content,
            'alert_level': self.alert_level.value,
            'channels': __import__('copy').deepcopy(self.channels),
            'status': self.status.value,
            'created_time': self.created_time.isoformat() if self.created_time else None,
            'sent_time': self.sent_time.isoformat() if self.sent_time else None,
            'delivered_time': self.delivered_time.isoformat() if self.delivered_time else None,
            'error_message': self.error_message,
            'retry_count': self.retry_count,
            'metadata': __import__('copy').deepcopy(self.metadata),
            'channel_results': __import__('copy').deepcopy(self.channel_results)
        }


class NotificationService(BaseService):
    """
    统一通知服务 - 架构精简重构版本

    整合所有通知管理器功能：
    - NotificationService: 消息通知管理
    - AlertRuleEngine: 警报规则引擎
    - AlertDeduplicationService: 警报去重服务
    - AlertEventHandler: 警报事件处理
    - AlertRuleHotLoader: 规则热加载

    提供统一的通知接口，支持：
    1. 多渠道消息发送（邮件、短信、推送等）
    2. 智能警报规则引擎
    3. 消息去重和防重复发送
    4. 通知模板管理
    5. 发送状态跟踪和重试
    6. 速率限制和冷却时间
    7. 实时规则热加载
    8. 统计和分析报告
    """

    def __init__(self, service_container: Optional[ServiceContainer] = None):
        """初始化通知服务"""
        super().__init__()
        self.service_name = "NotificationService"

        # 依赖注入
        self._service_container = service_container or get_service_container()

        # 通知渠道管理
        self._channels: Dict[str, NotificationChannel] = {}
        self._channel_lock = threading.RLock()

        # 警报规则管理
        self._alert_rules: Dict[str, AlertRule] = {}
        self._rule_lock = threading.RLock()
        # 规则加载披露:失败>0 时 degraded,不报假成功
        self.alert_rules_loaded = 0
        self.alert_rules_failed = 0
        self.alert_rules_load_error = None
        self.degraded = False

        # 消息管理
        self._messages: Dict[str, AlertMessage] = {}
        self._pending_messages: deque = deque()
        self._message_lock = threading.RLock()

        # 模板管理
        self._templates: Dict[str, NotificationTemplate] = {}
        self._template_lock = threading.RLock()

        # 去重管理
        self._sent_cache: Dict[str, datetime] = {}  # 发送缓存用于去重
        self._inflight_dedup: set = set()  # 在途预留防TOCTOU双发 (迭代112)
        self._dedup_window = timedelta(minutes=5)  # 去重时间窗口
        self._dedup_lock = threading.RLock()
        self._dedup_config = {
            "enabled": True,
            "window_minutes": 5,
            "max_cache_size": 10000,
            "use_content_hash": True,
            "ignore_level": False  # 是否忽略告警级别进行去重
        }

        # 通知配置
        self._notification_config = {
            "enable_deduplication": True,
            "default_retry_count": 3,
            "default_cooldown_minutes": 60,
            "max_pending_messages": 1000,
            "cleanup_interval_hours": 24,
            "email_config": {
                "smtp_server": "localhost",
                "smtp_port": 587,
                "use_tls": True,
                "username": "",
                "password": ""
            },
            "rate_limits": {
                "email": 100,  # 每分钟最大发送数
                "sms": 10,
                "push": 1000,
                "webhook": 50,
                "dingtalk": 50
            }
        }

        # 服务统计
        self._notification_stats = NotificationStats()
        
        # 通知历史记录
        self._notification_history: List[NotificationHistoryRecord] = []
        self._history_lock = threading.Lock()
        self._max_history_size = 1000

        # 线程和锁
        self._service_lock = threading.RLock()
        self._processing_thread: Optional[threading.Thread] = None
        self._stop_processing = threading.Event()
        self._pause_processing = threading.Event()
        self._pause_processing.set()  # 默认不暂停

        logger.info("NotificationService initialized for architecture simplification")

    def _do_initialize(self) -> None:
        """执行具体的初始化逻辑"""
        try:
            logger.info("Initializing NotificationService core components...")

            # 1. 初始化默认通知渠道
            self._initialize_default_channels()

            # 2. 初始化默认模板
            self._initialize_default_templates()

            # 3. 加载通知配置
            self._load_notification_config()

            # 4. 加载告警规则
            _loaded, _failed = self._load_alert_rules()

            # 5. 启动消息处理线程
            self._start_message_processing()

            if _failed:
                self.degraded = True
                logger.warning(
                    f"NotificationService initialized degraded: "
                    f"告警规则加载成功 {_loaded} 条、失败 {_failed} 条"
                    f"（{self.alert_rules_load_error}）")
            else:
                logger.info("NotificationService initialized successfully")

        except Exception as e:
            logger.error(f"[ERROR] Failed to initialize NotificationService: {e}")
            raise

    def _initialize_default_channels(self) -> None:
        """初始化默认通知渠道"""
        try:
            # 系统日志渠道
            system_channel = NotificationChannel(
                channel_id="system_log",
                name="系统日志",
                notification_type=NotificationType.SYSTEM,
                config={"log_level": "INFO"}
            )

            # 邮件渠道（需要配置）
            email_channel = NotificationChannel(
                channel_id="default_email",
                name="默认邮件",
                notification_type=NotificationType.EMAIL,
                config=self._notification_config["email_config"],
                enabled=False  # 默认禁用，需要配置后启用
            )

            # Webhook渠道
            webhook_channel = NotificationChannel(
                channel_id="default_webhook",
                name="默认Webhook",
                notification_type=NotificationType.WEBHOOK,
                config={"webhook_url": ""},
                enabled=False  # 默认禁用，需要配置后启用
            )

            # 钉钉渠道
            dingtalk_channel = NotificationChannel(
                channel_id="default_dingtalk",
                name="默认钉钉",
                notification_type=NotificationType.DINGTALK,
                config={"webhook_url": "", "secret": "", "at_mobiles": [], "is_at_all": False},
                enabled=False  # 默认禁用，需要配置后启用
            )

            # 桌面通知渠道
            desktop_channel = NotificationChannel(
                channel_id="default_desktop",
                name="默认桌面通知",
                notification_type=NotificationType.DESKTOP,
                config={
                    "notification_duration": 5000,  # 5秒
                    "use_system_tray": True
                },
                enabled=True  # 默认启用
            )

            # 声音通知渠道
            sound_channel = NotificationChannel(
                channel_id="default_sound",
                name="默认声音通知",
                notification_type=NotificationType.SOUND,
                config={
                    "sound_file": "alert.wav",
                    "volume": 0.8,
                    "use_system_sound": True
                },
                enabled=True  # 默认启用
            )

            with self._channel_lock:
                self._channels["system_log"] = system_channel
                self._channels["default_email"] = email_channel
                self._channels["default_webhook"] = webhook_channel
                self._channels["default_dingtalk"] = dingtalk_channel
                self._channels["default_desktop"] = desktop_channel
                self._channels["default_sound"] = sound_channel
                self._channels["default_sms"] = NotificationChannel(
                    channel_id="default_sms", name="默认短信",
                    notification_type=NotificationType.SMS,
                    config={}, enabled=False)  # 无provider,诚实禁用不假发

            logger.info(f"✓ Default notification channels initialized ({len(self._channels)} channels)")

        except Exception as e:
            logger.error(f"Failed to initialize default channels: {e}")

    def _initialize_default_templates(self) -> None:
        """初始化默认模板"""
        try:
            templates = [
                NotificationTemplate(
                    template_id="alert_basic",
                    name="基础警报模板",
                    notification_type=NotificationType.EMAIL,
                    subject_template="【{alert_level}】{title}",
                    content_template="警报内容：{content}\n时间：{timestamp}\n来源：{source}",
                    variables=["alert_level", "title", "content", "timestamp", "source"]
                ),
                NotificationTemplate(
                    template_id="system_notification",
                    name="系统通知模板",
                    notification_type=NotificationType.SYSTEM,
                    subject_template="系统通知：{title}",
                    content_template="{content}",
                    variables=["title", "content"]
                )
            ]

            with self._template_lock:
                for template in templates:
                    self._templates[template.template_id] = template

            logger.info("✓ Default notification templates initialized")

        except Exception as e:
            logger.error(f"Failed to initialize default templates: {e}")

    def _load_notification_config(self) -> None:
        """加载通知配置"""
        try:
            from db.models.alert_config_models import get_alert_config_database, NotificationConfig
            
            db = get_alert_config_database()
            config = db.load_notification_config()
            
            if config:
                self._notification_config["email_config"].update({
                    "smtp_server": config.smtp_host or "localhost",
                    "smtp_port": config.smtp_port or 587,
                    "use_tls": True,
                    "username": config.sender_email or "",
                    "password": config.email_api_key or "",
                    "from_email": config.sender_email or "",
                    "from_name": config.sender_name or "FactorWeave-Quant 系统"
                })
                
                if "default_email" in self._channels:
                    self._channels["default_email"].config = self._notification_config["email_config"]
                    self._channels["default_email"].enabled = config.email_enabled
                
                if "default_desktop" in self._channels:
                    self._channels["default_desktop"].enabled = config.desktop_enabled
                    self._channels["default_desktop"].config = {
                        "show_icon": getattr(config, 'desktop_show_icon', True),
                        "auto_dismiss": getattr(config, 'desktop_auto_dismiss', True),
                        "dismiss_timeout": getattr(config, 'desktop_dismiss_timeout', 5),
                        "show_title": getattr(config, 'desktop_show_title', True),
                        "show_content": getattr(config, 'desktop_show_content', True),
                        "max_content_length": getattr(config, 'desktop_max_content_length', 200),
                        "critical_popup": getattr(config, 'desktop_critical_popup', True),
                        "sound_with_desktop": getattr(config, 'desktop_sound_with_desktop', True),
                        "notification_duration": getattr(config, 'desktop_dismiss_timeout', 5) * 1000,
                        "use_system_tray": True
                    }
                
                if "default_sound" in self._channels:
                    self._channels["default_sound"].enabled = config.sound_enabled
                    self._channels["default_sound"].config = {
                        "use_system_sound": getattr(config, 'sound_use_system', True),
                        "volume": getattr(config, 'sound_volume', 0.8),
                        "sound_type": getattr(config, 'sound_type', '默认提示音'),
                        "custom_sound_path": getattr(config, 'sound_custom_path', ''),
                        "critical_sound": getattr(config, 'sound_critical', '高频急促音'),
                        "error_sound": getattr(config, 'sound_error', '中频提示音'),
                        "warning_sound": getattr(config, 'sound_warning', '低频提示音'),
                        "info_sound": getattr(config, 'sound_info', '轻微提示音'),
                        "sound_file": "alert.wav"
                    }
                
                logger.info(f"✓ Notification configuration loaded from database")
                logger.info(f"  - Email: {'enabled' if config.email_enabled else 'disabled'}")
                logger.info(f"  - SMS: {'enabled' if config.sms_enabled else 'disabled'}")
                logger.info(f"  - Desktop: {'enabled' if config.desktop_enabled else 'disabled'}")
                logger.info(f"  - Sound: {'enabled' if config.sound_enabled else 'disabled'}")
            else:
                logger.info("✓ Using default notification configuration (no config in database)")
                
        except Exception as e:
            logger.error(f"Failed to load notification config: {e}")
            logger.info("✓ Using default notification configuration")

    def _load_alert_rules(self):
        """从数据库加载告警规则;返回 (成功数, 失败数)。

        逐条隔离:未知 operator/priority 或坏行只拒绝该规则并计数披露,
        不整批清零、不静默降级;整体失败(取库异常)失败数至少记 1。
        """
        _loaded = 0
        _failed = 0
        _errors = []
        try:
            from db.models.alert_config_models import get_alert_config_database
            db = get_alert_config_database()
            rules = db.load_alert_rules() or []
            _new_rules = {}
            for rule_data in rules:
                try:
                    rule = AlertRule(
                        rule_id=str(rule_data.id),
                        name=rule_data.name,
                        description=rule_data.description,
                        metric_name=rule_data.metric_name,
                        condition=self._parse_condition(rule_data.operator, rule_data.threshold_value),
                        threshold_value=rule_data.threshold_value,
                        alert_level=self._parse_alert_level(rule_data.priority),
                        channels=self._get_channels_from_settings(rule_data),
                        enabled=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(rule_data.enabled),
                        cooldown_minutes=max(1, -(-int(rule_data.silence_period or 0)//60)) if (rule_data.silence_period or 0)>0 else 5,
                        metadata={
                            'email_recipients': rule_data.email_recipients,
                            'sms_recipients': rule_data.sms_recipients,
                            'webhook_url': rule_data.webhook_url,
                            'dingtalk_webhook_url': rule_data.dingtalk_webhook_url,
                            'message_template': rule_data.message_template
                        }
                    )
                    if rule.rule_id in _new_rules:
                        raise ValueError(f'重复规则id拒绝覆盖: {rule.rule_id}')
                    _new_rules[rule.rule_id] = rule
                    _loaded += 1
                except Exception as e:
                    _failed += 1
                    _errors.append(f"{getattr(rule_data, 'id', '?')}: {e}")
                    logger.error(f"告警规则加载失败已拒绝该条: {_errors[-1]}")
            with self._rule_lock:
                self._alert_rules = _new_rules  # 原子替换,已删规则不幽灵触发
            if _failed:
                logger.warning(f"告警规则加载: 成功 {_loaded} 条、失败 {_failed} 条")
            else:
                logger.info(f"✓ 从数据库加载了 {_loaded} 条告警规则")
        except Exception as e:
            _failed = max(_failed, 1)
            _errors.append(str(e))
            logger.error(f"从数据库加载告警规则失败: {e}")
        self.alert_rules_loaded = _loaded
        self.alert_rules_failed = _failed
        self.alert_rules_load_error = '; '.join(_errors) if _errors else None
        self.degraded = bool(_failed)
        return _loaded, _failed

    def _parse_condition(self, operator: str, threshold_value: float):
        """解析条件(本文件 RuleCondition);未知 operator 抛错拒绝该规则。"""
        operator_map = {
            '>': RuleCondition.GREATER_THAN,
            '>=': RuleCondition.GREATER_THAN_OR_EQUAL,
            '<': RuleCondition.LESS_THAN,
            '<=': RuleCondition.LESS_THAN_OR_EQUAL,
            '=': RuleCondition.EQUAL,
            '==': RuleCondition.EQUAL,
            '!=': RuleCondition.NOT_EQUAL,
            'contains': RuleCondition.CONTAINS,
            'not_contains': RuleCondition.NOT_CONTAINS,
        }
        _op = operator.strip() if isinstance(operator, str) else operator
        if _op not in operator_map:
            raise ValueError(f'未知告警operator拒绝: {operator!r}')
        return operator_map[_op]

    def _parse_alert_level(self, priority: str):
        """解析告警级别;未知 priority 抛错拒绝该规则,不静默降 WARNING。"""
        level_map = {
            '低': AlertLevel.INFO,
            '中': AlertLevel.WARNING,
            '中等': AlertLevel.WARNING,
            '高': AlertLevel.ERROR,
            '紧急': AlertLevel.CRITICAL,
            'info': AlertLevel.INFO,
            'warning': AlertLevel.WARNING,
            'error': AlertLevel.ERROR,
            'critical': AlertLevel.CRITICAL,
        }
        _p = priority.strip() if isinstance(priority, str) else priority
        if isinstance(_p, str):
            _p = level_map.get(_p, level_map.get(_p.lower()))
            if _p is not None:
                return _p
        raise ValueError(f'未知告警priority拒绝: {priority!r}')

    def _get_channels_from_settings(self, rule_data) -> List[str]:
        """根据规则设置获取通知渠道列表"""
        channels = []
        if rule_data.desktop_notification:
            channels.append("default_desktop")
        if rule_data.sound_notification:
            channels.append("default_sound")
        if rule_data.email_notification:
            channels.append("default_email")
        if rule_data.sms_notification:
            channels.append("default_sms")
        if rule_data.webhook_notification:
            channels.append("default_webhook")
        if rule_data.dingtalk_notification:
            channels.append("default_dingtalk")
        return channels

    def _start_message_processing(self) -> None:
        """启动消息处理线程"""
        try:
            self._stop_processing.clear()
            self._processing_thread = threading.Thread(
                target=self._process_messages,
                name="NotificationProcessor",
                daemon=True
            )
            self._processing_thread.start()

            logger.info("✓ Message processing started")

        except Exception as e:
            logger.error(f"Failed to start message processing: {e}")

    def pause_notification_service(self) -> bool:
        """暂停通知服务，停止发送所有通知（防止信息爆炸和费用爆炸）"""
        try:
            if getattr(self, '_disposed', False):
                return False
            self._pause_processing.clear()
            logger.info("Notification service paused - all notifications suspended")
            return True
        except Exception as e:
            logger.error(f"Failed to pause notification service: {e}")
            return False

    def resume_notification_service(self) -> bool:
        """恢复通知服务;dispose后/未初始化/处理线程已死返False不报成功。"""
        try:
            if getattr(self, '_disposed', False) or not getattr(self, '_initialized', False):
                logger.error("Notification service disposed/not initialized, resume refused")
                return False
            _thread = getattr(self, '_processing_thread', None)
            if _thread is None or not _thread.is_alive():
                logger.error("Notification processing thread not alive, resume refused")
                return False
            self._pause_processing.set()
            logger.info("Notification service resumed - all notifications enabled")
            return True
        except Exception as e:
            logger.error(f"Failed to resume notification service: {e}")
            return False

    def is_notification_paused(self) -> bool:
        """检查通知服务是否已暂停"""
        return not self._pause_processing.is_set()

    def stop_all_notifications(self) -> bool:
        """完全停止通知服务（清理待发送队列并暂停）"""
        try:
            with self._message_lock:
                dropped = list(self._pending_messages)
                self._pending_messages.clear()
            for m in dropped:
                m.status = AlertStatus.FAILED
                _dk=(m.metadata or {}).get('_dedup_key')
                if _dk:
                    with self._dedup_lock: self._inflight_dedup.discard(_dk)
                self._add_to_history(m, success=False, error_message="stopped before send")
            if dropped:
                with self._service_lock:
                    self._notification_stats.total_failed += len(dropped)
            self._pause_processing.clear()
            logger.warning(f"All notifications stopped - {len(dropped)} queued marked failed, service paused")
            return True
        except Exception as e:
            logger.error(f"Failed to stop all notifications: {e}")
            return False

    def _process_messages(self) -> None:
        """处理待发送消息的后台线程"""
        while not self._stop_processing.is_set():
            try:
                # 暂停时等待
                self._pause_processing.wait()
                if self._stop_processing.is_set():
                    break

                with self._message_lock:
                    if self._pending_messages:
                        message = self._pending_messages.popleft()
                        self._send_message_internal(message)

                # 短暂休眠避免CPU占用过高
                time.sleep(0.1)

            except Exception as e:
                logger.error(f"Error processing messages: {e}")
                time.sleep(1)

    # 通知渠道管理接口

    def validate_channel_config(self, channel: NotificationChannel) -> List[str]:
        """验证通知渠道配置"""
        errors = []
        
        if not channel.channel_id:
            errors.append("渠道ID不能为空")
        
        if not channel.name:
            errors.append("渠道名称不能为空")
        
        if not isinstance(channel.notification_type, NotificationType):
            errors.append(f"无效的通知类型: {channel.notification_type}")
        
        if channel.notification_type == NotificationType.EMAIL:
            config = channel.config
            if not config.get("smtp_server"):
                errors.append("邮件渠道缺少SMTP服务器配置")
            if not config.get("from_email"):
                errors.append("邮件渠道缺少发件人邮箱配置")
        
        elif channel.notification_type == NotificationType.WEBHOOK:
            config = channel.config
            if not config.get("webhook_url"):
                errors.append("Webhook渠道缺少URL配置")
        
        elif channel.notification_type == NotificationType.DINGTALK:
            config = channel.config
            if not config.get("webhook_url"):
                errors.append("钉钉渠道缺少Webhook URL配置")
        
        return errors

    def add_channel(self, channel: NotificationChannel, validate: bool = True) -> bool:
        """添加通知渠道"""
        try:
            if validate:
                errors = self.validate_channel_config(channel)
                if errors:
                    for error in errors:
                        logger.error(f"渠道配置验证失败: {error}")
                    return False
            
            channel = __import__('copy').deepcopy(channel); channel.__post_init__()
            with self._channel_lock:
                self._channels[channel.channel_id] = channel

            logger.info(f"Notification channel added: {channel.channel_id}")
            return True

        except Exception as e:
            logger.error(f"Failed to add channel {channel.channel_id}: {e}")
            return False

    def remove_channel(self, channel_id: str) -> bool:
        """移除通知渠道"""
        try:
            with self._channel_lock:
                if channel_id in self._channels:
                    del self._channels[channel_id]
                    logger.info(f"Notification channel removed: {channel_id}")
                    return True
                return False

        except Exception as e:
            logger.error(f"Failed to remove channel {channel_id}: {e}")
            return False

    def get_channel(self, channel_id: str) -> Optional[NotificationChannel]:
        """获取通知渠道"""
        with self._channel_lock:
            return __import__('copy').deepcopy(self._channels.get(channel_id))

    def get_all_channels(self) -> List[NotificationChannel]:
        """获取所有通知渠道"""
        with self._channel_lock:
            return __import__('copy').deepcopy(list(self._channels.values()))

    # 警报规则管理接口

    def add_alert_rule(self, rule: AlertRule) -> bool:
        """添加警报规则"""
        try:
            rule = __import__('copy').deepcopy(rule); rule.__post_init__()
            with self._rule_lock:
                self._alert_rules[rule.rule_id] = rule

            logger.info(f"Alert rule added: {rule.rule_id}")
            return True

        except Exception as e:
            logger.error(f"Failed to add alert rule {rule.rule_id}: {e}")
            return False

    def remove_alert_rule(self, rule_id: str) -> bool:
        """移除警报规则"""
        try:
            with self._rule_lock:
                if rule_id in self._alert_rules:
                    del self._alert_rules[rule_id]
                    logger.info(f"Alert rule removed: {rule_id}")
                    return True
                return False

        except Exception as e:
            logger.error(f"Failed to remove alert rule {rule_id}: {e}")
            return False

    def update_alert_rule(self, rule_id: str, **kwargs) -> bool:
        """更新警报规则"""
        try:
            with self._rule_lock:
                if rule_id not in self._alert_rules:
                    return False

                if 'rule_id' in kwargs:
                    return False
                _cand = __import__('copy').deepcopy(self._alert_rules[rule_id])
                for key, value in kwargs.items():
                    if not hasattr(_cand, key):
                        return False
                    setattr(_cand, key, value)
                _cand.__post_init__()
                self._alert_rules[rule_id] = _cand

            logger.info(f"Alert rule updated: {rule_id}")
            return True

        except Exception as e:
            logger.error(f"Failed to update alert rule {rule_id}: {e}")
            return False

    def get_alert_rule(self, rule_id: str) -> Optional[AlertRule]:
        """获取警报规则"""
        with self._rule_lock:
            return __import__('copy').deepcopy(self._alert_rules.get(rule_id))

    def get_all_alert_rules(self, enabled_only: bool = False) -> List[AlertRule]:
        """获取所有警报规则"""
        with self._rule_lock:
            rules = list(self._alert_rules.values())
            if enabled_only:
                rules = [rule for rule in rules if rule.enabled is True]
            return __import__('copy').deepcopy(rules)

    # 消息发送接口

    def send_notification(self, title: str, content: str, channels: List[str],
                          alert_level: AlertLevel = AlertLevel.INFO,
                          template_id: Optional[str] = None,
                          variables: Optional[Dict[str, Any]] = None,
                          notification_config: Optional[Dict[str, Any]] = None,
                          metadata: Optional[Dict[str, Any]] = None,
                          rule_id: str = "manual") -> str:
        """入队通知,返回message_id(入队不代表送达);metadata并入notification_config"""
        if metadata:
            notification_config = {**(notification_config or {}), 'metadata': metadata}
        try:
            message_id = str(uuid.uuid4())

            # 应用模板
            if template_id and template_id in self._templates:
                template = self._templates[template_id]
                if variables:
                    title = template.subject_template.format(**variables)
                    content = template.content_template.format(**variables)

            # 合并配置参数到variables
            if notification_config:
                if not variables:
                    variables = {}
                variables.update(notification_config)

            message = AlertMessage(
                message_id=message_id,
                rule_id=rule_id,
                alert_level=alert_level,
                title=title,
                content=content,
                channels=channels,
                metadata=variables or {}
            )

            # 检查去重
            if self._is_duplicate_message(message):
                logger.info(f"Duplicate message suppressed: {message_id}")
                message.status = AlertStatus.SUPPRESSED
                with self._message_lock:
                    self._messages[message_id] = message  # 抑制可查,不假装已发
                with self._service_lock:
                    self._notification_stats.total_suppressed += 1
                self._add_to_history(message, success=False, error_message="duplicate suppressed")
                return message_id

            # 添加到发送队列: pending上限真执行 (迭代112)
            with self._message_lock:
                if len(self._pending_messages) >= int(self._notification_config.get('max_pending_messages',1000)):
                    _dk = message.metadata.get('_dedup_key')
                    if _dk:
                        with self._dedup_lock: self._inflight_dedup.discard(_dk)
                    logger.error("通知待发队列已满拒绝入队不无界增长")
                    return ""
                self._messages[message_id] = message
                self._pending_messages.append(message)
                while len(self._messages) > 10000:
                    _old_id = next(iter(self._messages))
                    if _old_id == message_id: break
                    self._messages.pop(_old_id, None)

            logger.info(f"Notification queued: {message_id}")
            return message_id

        except Exception as e:
            logger.error(f"Failed to send notification: {e}")
            return ""

    def send_alert(self, rule_id: str, metric_value: Any) -> Optional[str]:
        """根据规则发送警报"""
        try:
            with self._rule_lock:
                if rule_id not in self._alert_rules:
                    return None

                rule = self._alert_rules[rule_id]
                if not rule.enabled:
                    return None

                # 检查冷却时间
                if rule.last_triggered:
                    cooldown_end = rule.last_triggered + timedelta(minutes=rule.cooldown_minutes)
                    if datetime.now() < cooldown_end:
                        logger.debug(f"Alert rule {rule_id} is in cooldown")
                        return None

                # 检查条件(None=未评估,不得当条件不成立静默吞告警)
                _cond = self._evaluate_rule_condition(rule, metric_value)
                if _cond is None:
                    logger.warning(f"Alert rule {rule_id} condition unknown, not evaluated")
                    return None
                if not _cond:
                    return None

                # 生成警报消息(冷却在成功入队后记,失败/抑制不阻断重试)
                title = f"警报：{rule.name}"
                content = f"规则：{rule.description}\n当前值：{metric_value}\n阈值：{rule.threshold_value}"

                # 准备通知配置参数
                notification_config = {}
                if rule.metadata:
                    # 从规则元数据中提取通知配置
                    notification_config.update({
                        'email_recipients': rule.metadata.get('email_recipients', ''),
                        'sms_recipients': rule.metadata.get('sms_recipients', ''),
                        'webhook_url': rule.metadata.get('webhook_url', ''),
                        'dingtalk_webhook_url': rule.metadata.get('dingtalk_webhook_url', ''),
                        'message_template': rule.metadata.get('message_template', '')
                    })

                # URL随消息走,不改全局渠道config/enabled防复活禁用与跨规则错发;
                # 规则自带URL的默认渠道视为本条可用(发送时用临时副本)
                def _usable_ch(c):
                    ch = self.get_channel(c)
                    if not ch:
                        return False
                    if ch.enabled:
                        return True
                    if c == 'default_webhook' and notification_config.get('webhook_url'):
                        return True
                    if c == 'default_dingtalk' and notification_config.get('dingtalk_webhook_url'):
                        return True
                    return False
                _usable = [c for c in rule.channels if _usable_ch(c)]
                if not _usable:
                    logger.error(f"Alert rule {rule_id} 无可用渠道,不入队不进冷却: {rule.channels}")
                    self.last_alert_error = f"no usable channel: {rule.channels}"
                    return None
                message_id = self.send_notification(
                    title=title,
                    content=content,
                    channels=rule.channels,
                    alert_level=rule.alert_level,
                    variables={
                        "rule_name": rule.name,
                        "metric_value": str(metric_value),
                        "threshold": str(rule.threshold_value),
                        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    },
                    notification_config=notification_config,
                    rule_id=rule_id
                )
                # 冷却/计数改到至少一渠道 sent 回执后记(见 _send_message_internal),
                # 入队即记会吞掉全渠道失败的告警一个冷却周期
                return message_id or None

        except Exception as e:
            logger.error(f"Failed to send alert for rule {rule_id}: {e}")
            return None

    def _evaluate_rule_condition(self, rule: AlertRule, value: Any):
        """评估规则条件:True/False/None(未评估:异常或未知条件)。"""
        try:
            import math as _m
            if rule.condition in (RuleCondition.GREATER_THAN, RuleCondition.GREATER_THAN_OR_EQUAL,
                                  RuleCondition.LESS_THAN, RuleCondition.LESS_THAN_OR_EQUAL):
                _v,_t=float(value),float(rule.threshold_value)
                if not (_m.isfinite(_v) and _m.isfinite(_t)):
                    self.last_unknown_count=getattr(self,'last_unknown_count',0)+1
                    self.last_evaluate_error='non_finite_metric_or_threshold'
                    return None
                if rule.condition == RuleCondition.GREATER_THAN:
                    return _v > _t
                if rule.condition == RuleCondition.GREATER_THAN_OR_EQUAL:
                    return _v >= _t
                if rule.condition == RuleCondition.LESS_THAN:
                    return _v < _t
                return _v <= _t
            elif rule.condition == RuleCondition.EQUAL:
                return str(value) == str(rule.threshold_value)
            elif rule.condition == RuleCondition.NOT_EQUAL:
                return str(value) != str(rule.threshold_value)
            elif rule.condition in (RuleCondition.CONTAINS, RuleCondition.NOT_CONTAINS):
                if not str(rule.threshold_value):
                    self.last_unknown_count=getattr(self,'last_unknown_count',0)+1
                    return None  # 空阈值恒真/恒假不冒充评估
                _hit=str(rule.threshold_value) in str(value)
                return _hit if rule.condition==RuleCondition.CONTAINS else not _hit

            self.last_unknown_count = getattr(self, 'last_unknown_count', 0) + 1
            self.last_evaluate_error = f'unknown_condition:{rule.condition}'
            return None

        except Exception as e:
            self.last_unknown_count = getattr(self, 'last_unknown_count', 0) + 1
            self.last_evaluate_error = str(e)
            logger.error(f"Failed to evaluate rule condition: {e}")
            return None

    def _is_duplicate_message(self, message: AlertMessage) -> bool:
        """检查消息是否重复（增强版）"""
        if not self._dedup_config["enabled"]:
            return False

        try:
            import hashlib
            
            dedup_parts = []
            
            if self._dedup_config["use_content_hash"]:
                content_hash = hashlib.md5(f"{message.title}_{message.content}".encode(), usedforsecurity=False).hexdigest()[:16]
                dedup_parts.append(content_hash)
            else:
                dedup_parts.append(message.title)
                dedup_parts.append(message.content[:100])
            
            if not self._dedup_config["ignore_level"]:
                dedup_parts.append(message.alert_level.value)
            
            if message.rule_id:
                dedup_parts.append(message.rule_id)
            
            if hasattr(message, 'source') and message.source:
                dedup_parts.append(message.source)
            
            dedup_parts.append(','.join(sorted(str(c) for c in (message.channels or []))))
            dedup_key = "_".join(str(p) for p in dedup_parts)

            with self._dedup_lock:
                current_time = datetime.now()
                
                max_size = self._dedup_config["max_cache_size"]
                if len(self._sent_cache) > max_size:
                    sorted_items = sorted(self._sent_cache.items(), key=lambda x: x[1])
                    keys_to_remove = [k for k, _ in sorted_items[:len(self._sent_cache) - max_size // 2]]
                    for key in keys_to_remove:
                        del self._sent_cache[key]
                
                expired_keys = [
                    key for key, timestamp in self._sent_cache.items()
                    if current_time - timestamp > self._dedup_window
                ]
                for key in expired_keys:
                    del self._sent_cache[key]

                if dedup_key in self._sent_cache or dedup_key in self._inflight_dedup:
                    logger.debug(f"Duplicate message detected: {dedup_key}")
                    return True
                # 在途原子预留防双发; 终态失败释放, 成功转已发送 (迭代112)
                self._inflight_dedup.add(dedup_key)
                message.metadata['_dedup_key'] = dedup_key
            return False

        except Exception as e:
            logger.error(f"Failed to check duplicate message: {e}")
            return False

    def configure_deduplication(self, enabled: bool = None, window_minutes: int = None,
                                max_cache_size: int = None, use_content_hash: bool = None,
                                ignore_level: bool = None) -> None:
        """配置去重参数"""
        from core.bool_parsing import strict_bool as _sb
        with self._dedup_lock:
            if enabled is not None:
                self._dedup_config["enabled"] = _sb(enabled, default=False)
            if window_minutes is not None:
                if isinstance(window_minutes,bool) or not isinstance(window_minutes,int) or not 0<=window_minutes<=10080:
                    raise ValueError('window_minutes无效')
                self._dedup_config["window_minutes"] = window_minutes
                self._dedup_window = timedelta(minutes=window_minutes)
            if max_cache_size is not None:
                if isinstance(max_cache_size,bool) or not isinstance(max_cache_size,int) or not 1<=max_cache_size<=1000000:
                    raise ValueError('max_cache_size无效')
                self._dedup_config["max_cache_size"] = max_cache_size
            if use_content_hash is not None:
                self._dedup_config["use_content_hash"] = _sb(use_content_hash, default=False)
            if ignore_level is not None:
                self._dedup_config["ignore_level"] = _sb(ignore_level, default=False)
            
            logger.info(f"Deduplication config updated: {self._dedup_config}")

    def get_deduplication_stats(self) -> Dict[str, Any]:
        """获取去重统计信息"""
        with self._dedup_lock:
            return {
                "enabled": self._dedup_config["enabled"],
                "window_minutes": self._dedup_config["window_minutes"],
                "cache_size": len(self._sent_cache),
                "max_cache_size": self._dedup_config["max_cache_size"]
            }

    def _send_message_internal(self, message: AlertMessage) -> bool:
        """内部消息发送:逐渠道回执落 channel_results,部分成功记 PARTIAL"""
        try:
            success_channels = 0
            succeeded_types = []
            message.channel_results = {}

            for channel_id in message.channels:
                channel = self.get_channel(channel_id)
                _msg_url = None
                if channel_id == 'default_webhook':
                    _msg_url = (message.metadata or {}).get('webhook_url')
                elif channel_id == 'default_dingtalk':
                    _msg_url = (message.metadata or {}).get('dingtalk_webhook_url')
                if channel and _msg_url:
                    import copy as _copy
                    channel = _copy.deepcopy(channel)
                    channel.config = {**(channel.config or {}), 'webhook_url': _msg_url}
                    channel.enabled = True  # 仅本条临时副本,不复活全局禁用渠道
                if not channel or not channel.enabled:
                    message.channel_results[channel_id] = {
                        'status': 'skipped', 'error': '渠道不存在或已禁用',
                        'ts': datetime.now().isoformat()}
                    continue
                if self._is_rate_limited(channel):
                    logger.warning(f"Channel {channel_id} is rate limited")
                    message.channel_results[channel_id] = {
                        'status': 'skipped', 'error': 'rate_limited',
                        'ts': datetime.now().isoformat()}
                    continue
                # 回执判定:渠道返 'false'/失败dict 不得记 success
                from core.bool_parsing import receipt_ok as _rok_send
                _send_receipt = self._send_to_channel(message, channel)
                if _rok_send(_send_receipt):
                    success_channels += 1
                    succeeded_types.append(channel.notification_type)
                    channel.send_count += 1
                    channel.last_sent = datetime.now()
                    message.channel_results[channel_id] = {
                        'status': 'sent', 'error': None,
                        'ts': datetime.now().isoformat()}
                else:
                    message.channel_results[channel_id] = {
                        'status': 'failed',
                        'error': f'渠道发送返回失败: {_send_receipt!r}'[:200],
                        'ts': datetime.now().isoformat()}
                    self.last_error = f'notification_send_failed:{channel_id}'

            failed_channels = len(message.channels) - success_channels
            with self._service_lock:
                if success_channels > 0:
                    # 只认 SENT/PARTIAL:无投递回执不冒充 DELIVERED
                    message.status = (AlertStatus.SENT if failed_channels == 0
                                      else AlertStatus.PARTIAL)
                    message.sent_time = datetime.now()
                    _dk = message.metadata.get('_dedup_key')
                    if _dk:
                        with self._dedup_lock:
                            self._sent_cache[_dk] = datetime.now()
                            if not (failed_channels and message.retry_count < message.max_retries):
                                self._inflight_dedup.discard(_dk)
                    _first_success = not getattr(message, '_counted_sent', False)
                    if _first_success:
                        message._counted_sent = True
                        self._notification_stats.total_sent += 1
                    _rule = self._alert_rules.get(message.rule_id)
                    if _rule is not None and not getattr(message, '_counted_trigger', False):
                        message._counted_trigger = True
                        _rule.last_triggered = datetime.now()
                        _rule.trigger_count += 1
                    # 分类统计按实际成功渠道逐个计(同类型多渠道不去重)
                    for t in succeeded_types:
                        attr = {NotificationType.EMAIL: 'email_sent',
                                NotificationType.SMS: 'sms_sent',
                                NotificationType.WEBHOOK: 'webhook_sent',
                                NotificationType.DINGTALK: 'dingtalk_sent',
                                NotificationType.DESKTOP: 'desktop_sent',
                                NotificationType.SOUND: 'sound_sent'}.get(t)
                        if attr:
                            setattr(self._notification_stats, attr,
                                    getattr(self._notification_stats, attr) + 1)
                    self._add_to_history(
                        message, success=failed_channels == 0,
                        error_message=None if failed_channels == 0 else
                        f"部分渠道失败: {[c for c, r in message.channel_results.items() if r['status'] != 'sent']}")
                    logger.info(f"Message sent ({message.status.value}): {message.message_id}")
                    if failed_channels and message.retry_count < message.max_retries:
                        # 只重发失败渠道,不重复打扰已成功渠道
                        message.retry_count += 1
                        message.channels = [c for c, r in message.channel_results.items()
                                            if r['status'] == 'failed']
                        if message.channels:
                            with self._message_lock:
                                if len(self._pending_messages) < int(self._notification_config.get('max_pending_messages',1000)):
                                    self._pending_messages.append(message)
                    return failed_channels == 0
                message.status = AlertStatus.FAILED
                message.retry_count += 1
                self._notification_stats.total_failed += 1
                self._add_to_history(message, success=False, error_message="所有渠道发送失败")
                if message.retry_count < message.max_retries:
                    with self._message_lock:
                        if len(self._pending_messages) < int(self._notification_config.get('max_pending_messages',1000)):
                            self._pending_messages.append(message)
                    logger.warning(f"Message failed, will retry: {message.message_id}")
                else:
                    _dk = message.metadata.get('_dedup_key')
                    if _dk:
                        with self._dedup_lock: self._inflight_dedup.discard(_dk)
                    logger.error(f"Message failed permanently: {message.message_id}")
                return False

        except Exception as e:
            logger.error(f"Failed to send message {message.message_id}: {e}")
            message.status = AlertStatus.FAILED
            # 异常路径补账:不让失败被统计吞掉
            try:
                with self._service_lock:
                    self._notification_stats.total_failed += 1
                self._add_to_history(message, success=False, error_message=str(e))
            except Exception:
                pass
            return False

    def _is_rate_limited(self, channel: NotificationChannel) -> bool:
        """检查是否受速率限制"""
        if not channel.rate_limit or not channel.last_sent:
            return False

        # 检查最近一分钟的发送次数
        one_minute_ago = datetime.now() - timedelta(minutes=1)
        if channel.last_sent > one_minute_ago and channel.send_count >= channel.rate_limit:
            return True

        return False

    def _send_to_channel(self, message: AlertMessage, channel: NotificationChannel) -> bool:
        """发送消息到具体渠道"""
        try:
            if channel.notification_type == NotificationType.SYSTEM:
                return self._send_system_notification(message, channel)
            elif channel.notification_type == NotificationType.EMAIL:
                return self._send_email_notification(message, channel)
            elif channel.notification_type == NotificationType.SMS:
                return self._send_sms_notification(message, channel)
            elif channel.notification_type == NotificationType.WEBHOOK:
                return self._send_webhook_notification(message, channel)
            elif channel.notification_type == NotificationType.DINGTALK:
                return self._send_dingtalk_notification(message, channel)
            elif channel.notification_type == NotificationType.DESKTOP:
                return self._send_desktop_notification(message, channel)
            elif channel.notification_type == NotificationType.SOUND:
                return self._send_sound_notification(message, channel)
            else:
                logger.warning(f"Unsupported notification type: {channel.notification_type}")
                return False

        except Exception as e:
            logger.error(f"Failed to send to channel {channel.channel_id}: {e}")
            return False

    def _send_system_notification(self, message: AlertMessage, channel: NotificationChannel) -> bool:
        """发送系统通知"""
        try:
            log_level = channel.config.get("log_level", "INFO")

            if message.alert_level == AlertLevel.CRITICAL:
                logger.critical(f"[{message.alert_level.value.upper()}] {message.title}: {message.content}")
            elif message.alert_level == AlertLevel.ERROR:
                logger.error(f"[{message.alert_level.value.upper()}] {message.title}: {message.content}")
            elif message.alert_level == AlertLevel.WARNING:
                logger.warning(f"[{message.alert_level.value.upper()}] {message.title}: {message.content}")
            else:
                logger.info(f"[{message.alert_level.value.upper()}] {message.title}: {message.content}")

            return True

        except Exception as e:
            logger.error(f"Failed to send system notification: {e}")
            return False

    def _send_email_notification(self, message: AlertMessage, channel: NotificationChannel) -> bool:
        """发送邮件通知"""
        try:
            from email.mime.text import MIMEText
            from email.mime.multipart import MIMEMultipart
            from email.utils import formataddr
            import smtplib

            config = channel.config
            smtp_server = config.get('smtp_server', 'localhost')
            smtp_port = config.get('smtp_port', 587)
            username = config.get('username', '')
            password = config.get('password', '')
            from_email = config.get('from_email', '')
            from_name = config.get('from_name', 'FactorWeave-Quant 系统')
            
            # 获取收件人（从消息元数据或渠道配置）
            to_emails = (message.metadata.get('_email_refused')
                         or message.metadata.get('email_recipients', config.get('to_emails', '')))
            if isinstance(to_emails, str):
                to_emails = [email.strip() for email in to_emails.split(',') if email.strip()]
            
            if not to_emails:
                logger.warning("No email recipients specified")
                return False
            
            # 创建邮件内容
            msg = MIMEMultipart()
            msg['From'] = formataddr((from_name, from_email))
            msg['To'] = ', '.join(to_emails)
            msg['Subject'] = f"[{message.alert_level.value.upper()}] {message.title}"
            
            # 邮件正文
            body = f"""
{message.content}

---
发送时间: {message.created_time.strftime('%Y-%m-%d %H:%M:%S')}
规则ID: {message.rule_id}
消息ID: {message.message_id}
            """.strip()
            
            msg.attach(MIMEText(body, 'plain', 'utf-8'))
            
            # 发送邮件
            if smtp_server and username and password:
                from core.bool_parsing import strict_bool as _sb
                from .smtp_tls import (starttls_verified, plaintext_login_allowed,
                                       bounded_timeout)
                _use_tls = _sb(config.get('use_tls', True), default=True)
                if not plaintext_login_allowed(
                        _use_tls, _sb(config.get('allow_plaintext_smtp', False),
                                      default=False), username, password):
                    return False
                with smtplib.SMTP(smtp_server, smtp_port,
                                  timeout=bounded_timeout(config.get('smtp_timeout', 10))) as server:
                    if _use_tls:
                        starttls_verified(server)
                    server.login(username, password)
                    refused = server.send_message(msg)
                    server.quit()

                if refused:
                    logger.error(f"Email partially refused: {sorted(refused)}")
                    # 重试只发被拒收件人,已成功者不重复收(迭代72)
                    message.metadata['_email_refused'] = sorted(refused)
                    return False
                message.metadata.pop('_email_refused', None)
                logger.info(f"Email notification sent: {message.title} to {len(to_emails)} recipients")
                return True
            else:
                # R7: incomplete config = NOT sent. Returning True here
                # was fake success (stats counted it as delivered).
                logger.warning("Email configuration incomplete, not sent")
                return False
                
        except Exception as e:
            logger.error(f"Failed to send email notification: {e}")
            return False

    def _send_sms_notification(self, message: AlertMessage, channel: NotificationChannel) -> bool:
        """发送短信通知"""
        try:
            # R7: no SMS provider is wired; claiming "sent" was fake
            # success. Honest failure until a provider is configured.
            logger.warning(f"SMS channel not wired to any provider, "
                           f"not sent: {message.title} to {channel.name}")
            return False

        except Exception as e:
            logger.error(f"Failed to send SMS notification: {e}")
            return False

    def _send_webhook_notification(self, message: AlertMessage, channel: NotificationChannel) -> bool:
        """发送Webhook通知"""
        try:
            import urllib.request
            import json
            def _redact_meta(obj, _depth=0):
                _bad=('webhook_url','dingtalk_webhook_url','email_recipients','sms_recipients','secret','password','api_key','apikey','token','access_token','refresh_token','authorization','credential','private_key')
                if _depth>6: return '[redacted-depth]'
                if isinstance(obj, dict):
                    return {k: ('[redacted]' if any(b in str(k).lower() for b in _bad) else _redact_meta(v,_depth+1)) for k,v in obj.items()}
                if isinstance(obj,(list,tuple)):
                    return [_redact_meta(v,_depth+1) for v in obj[:100]]
                return obj
            config = channel.config
            webhook_url = message.metadata.get('webhook_url', config.get('webhook_url', ''))
            
            if not webhook_url:
                logger.warning("Webhook URL not specified")
                return False
            
            # 准备请求数据
            payload = {
                'alert_id': message.message_id,
                'rule_id': message.rule_id,
                'level': message.alert_level.value,
                'title': message.title,
                'content': message.content,
                'timestamp': message.created_time.isoformat(),
                'metadata': _redact_meta(message.metadata or {})
            }
            
            # 发送HTTP POST请求
            data = json.dumps(payload).encode('utf-8')
            req = urllib.request.Request(
                webhook_url,
                data=data,
                headers={
                    'Content-Type': 'application/json',
                    'Content-Length': str(len(data))
                },
                method='POST'
            )
            
            from core.security.url_validator import safe_urlopen
            with safe_urlopen(req, timeout=10) as response:
                response_code = response.getcode()
                if 200 <= response_code < 300:
                    # R238-NEW-P1-CWE-201 修复 (2026-08-01): 脱敏 webhook_url
                    # Why: webhook_url 含 secret token (如 https://oapi.dingtalk.com/robot/send?access_token=xxx),
                    #      原日志直接输出完整 URL → CWE-201 敏感信息泄露 (CVSS 4.3)
                    # Fix: 仅记录 host + path (剥离 query 中的 token 等敏感参数)
                    # TDD: tests/test_r238_c_notification_log_masking.py
                    masked_url = webhook_url.split('?', 1)[0] if webhook_url else webhook_url
                    logger.info(f"Webhook notification sent: {message.title} to {masked_url}")
                    return True
                else:
                    logger.warning(f"Webhook returned status code: {response_code}")
                    return False
                
        except urllib.error.HTTPError as e:
            logger.error(f"Webhook HTTP error: {e.code} - {e.reason}")
            return False
        except urllib.error.URLError as e:
            logger.error(f"Webhook URL error: {e.reason}")
            return False
        except Exception as e:
            logger.error(f"Failed to send webhook notification: {e}")
            return False

    def _send_dingtalk_notification(self, message: AlertMessage, channel: NotificationChannel) -> bool:
        """发送钉钉通知"""
        try:
            import urllib.request
            import json
            import hashlib
            import base64
            import hmac
            import time
            
            config = channel.config
            webhook_url = message.metadata.get('dingtalk_webhook_url', config.get('webhook_url', ''))
            secret = config.get('secret', '')
            at_mobiles = config.get('at_mobiles', [])
            is_at_all = __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(config.get('is_at_all', False))
            
            if not webhook_url:
                logger.warning("DingTalk webhook URL not specified")
                return False
            
            # 准备钉钉消息格式
            dingtalk_message = {
                "msgtype": "text",
                "text": {
                    "content": f"{message.title}\n\n{message.content}"
                }
            }
            
            # 添加@信息
            if at_mobiles or is_at_all:
                dingtalk_message["at"] = {
                    "atMobiles": at_mobiles,
                    "isAtAll": is_at_all
                }
            
            # 计算签名（如果有密钥）
            timestamp = str(int(time.time() * 1000))
            if secret:
                # 钉钉签名串 timestamp\nsecret,放 URL query(迭代72: 此前签消息体恒拒签)
                import urllib.parse as _up
                string_to_sign = f'{timestamp}\n{secret}'
                hmac_code = hmac.new(secret.encode('utf-8'),
                                     string_to_sign.encode('utf-8'),
                                     digestmod=hashlib.sha256).digest()
                sign = _up.quote_plus(base64.b64encode(hmac_code).decode('utf-8'))
                _sep = '&' if '?' in webhook_url else '?'
                webhook_url = f"{webhook_url}{_sep}timestamp={timestamp}&sign={sign}"
            
            # 发送HTTP POST请求
            data = json.dumps(dingtalk_message).encode('utf-8')
            req = urllib.request.Request(
                webhook_url,
                data=data,
                headers={
                    'Content-Type': 'application/json',
                    'Content-Length': str(len(data))
                },
                method='POST'
            )
            
            from core.security.url_validator import safe_urlopen
            with safe_urlopen(req, timeout=10) as response:
                response_code = response.getcode()
                _raw = response.read(1024 * 1024 + 1)
                if len(_raw) > 1024 * 1024:
                    logger.error("DingTalk response too large")
                    return False
                response_data = _raw.decode('utf-8')
                if 200 <= response_code < 300:
                    # iter220B: 回执严格解析,重复键 errcode 后值不得把失败洗成成功
                    from core.strict_json import strict_json_loads as _sj220
                    result = _sj220(response_data)
                    _ec = result.get('errcode') if isinstance(result, dict) else None
                    if type(_ec) is int and _ec == 0:
                        logger.info(f"DingTalk notification sent: {message.title}")
                        return True
                    else:
                        _em = result.get('errmsg', 'Unknown error') \
                            if isinstance(result, dict) else 'non-dict receipt'
                        logger.error(f"DingTalk API error: {_em}")
                        return False
                else:
                    logger.warning(f"DingTalk returned status code: {response_code}")
                    return False
                
        except urllib.error.HTTPError as e:
            logger.error(f"DingTalk HTTP error: {e.code} - {e.reason}")
            return False
        except urllib.error.URLError as e:
            logger.error(f"DingTalk URL error: {e.reason}")
            return False
        except Exception as e:
            logger.error(f"Failed to send dingtalk notification: {e}")
            return False

    def _send_desktop_notification(self, message: AlertMessage, channel: NotificationChannel) -> bool:
        """发送桌面通知（非阻塞式）"""
        try:
            from PyQt5.QtWidgets import QApplication, QSystemTrayIcon
            from PyQt5.QtGui import QIcon
            from PyQt5.QtCore import QTimer, QMetaObject, Qt, Q_ARG
            
            config = channel.config
            dismiss_timeout = config.get("dismiss_timeout", config.get("notification_duration", 5000) // 1000)
            if isinstance(dismiss_timeout, int) and dismiss_timeout < 100:
                duration = dismiss_timeout * 1000
            else:
                duration = dismiss_timeout if isinstance(dismiss_timeout, int) else 5000
            
            from core.bool_parsing import strict_bool as _sbn
            show_title = _sbn(config.get("show_title", True), default=True)
            show_content = _sbn(config.get("show_content", True), default=True)
            max_content_length = config.get("max_content_length", 200)
            if isinstance(max_content_length,bool) or not isinstance(max_content_length,int) or not (1<=max_content_length<=10000):
                max_content_length = 200
            critical_popup = _sbn(config.get("critical_popup", True), default=True)
            sound_with_desktop = _sbn(config.get("sound_with_desktop", True), default=True)
            
            app = QApplication.instance()
            if not app:
                logger.warning("QApplication not available for desktop notification")
                return False
            
            def show_notification():
                try:
                    tray_icon = None
                    
                    if hasattr(app, '_system_tray_icon'):
                        tray_icon = app._system_tray_icon
                    
                    if not tray_icon:
                        for widget in app.topLevelWidgets():
                            if hasattr(widget, '_system_tray_icon'):
                                tray_icon = widget._system_tray_icon
                                break
                    
                    if tray_icon and tray_icon.isVisible() and tray_icon.supportsMessages():
                        icon = QSystemTrayIcon.Information
                        if message.alert_level == AlertLevel.CRITICAL:
                            icon = QSystemTrayIcon.Critical
                        elif message.alert_level == AlertLevel.ERROR:
                            icon = QSystemTrayIcon.Critical
                        elif message.alert_level == AlertLevel.WARNING:
                            icon = QSystemTrayIcon.Warning
                        
                        notification_title = f"[{message.alert_level.value.upper()}] {message.title}" if show_title else message.title
                        notification_content = message.content[:max_content_length] if show_content else ""
                        if len(message.content) > max_content_length:
                            notification_content += "..."
                        
                        tray_icon.showMessage(
                            notification_title,
                            notification_content,
                            icon,
                            duration
                        )
                        logger.info(f"Desktop notification sent: {message.title}")
                        
                        if sound_with_desktop:
                            sound_channel = self.get_channel("default_sound")
                            if sound_channel and sound_channel.enabled:
                                self._send_sound_notification(message, sound_channel)
                        
                        return True
                    else:
                        logger.debug("System tray icon not available, using fallback")
                        return self._send_desktop_fallback(message, duration)
                        
                except Exception as e:
                    logger.error(f"Failed to show desktop notification: {e}")
                    return False
            
            # 跨线程排队不等于已显示:无同步回执不得报成功
            if QApplication.instance() and QApplication.instance().thread() != threading.current_thread():
                result_box = {}
                done = threading.Event()
                def _run():
                    try:
                        result_box['ok'] = show_notification()
                    finally:
                        done.set()
                QTimer.singleShot(0, _run)
                if not done.wait(timeout=5):
                    logger.error("Desktop notification queued but not confirmed within 5s")
                    return False
                return bool(result_box.get('ok'))
            return bool(show_notification())
            
        except ImportError:
            logger.warning("PyQt5 not available for desktop notification")
            return self._send_desktop_fallback(message, 5000)
        except Exception as e:
            logger.error(f"Failed to send desktop notification: {e}")
            return False

    def _send_desktop_fallback(self, message: AlertMessage, duration: int = 5000) -> bool:
        """桌面通知回退方案（使用系统通知）"""
        try:
            import platform
            import subprocess
            
            system = platform.system()
            title = f"[{message.alert_level.value.upper()}] {message.title}"
            content = message.content
            
            if system == "Windows":
                try:
                    from win10toast import ToastNotifier
                    toaster = ToastNotifier()
                    toaster.show_toast(title, content, duration=duration // 1000, threaded=False)
                    logger.info(f"Windows toast notification sent: {message.title}")
                    return True
                except ImportError:
                    pass
            elif system == "Darwin":
                # R3: argv-passed, no AppleScript string interpolation injection
                r = subprocess.run([
                    'osascript', '-e',
                    'on run argv\ndisplay notification (item 1 of argv) with title (item 2 of argv)\nend run',
                    content, title
                ], check=False, timeout=10)
                if r.returncode != 0:
                    logger.error(f"macOS notification failed rc={r.returncode}")
                    return False
                logger.info(f"macOS notification sent: {message.title}")
                return True
            elif system == "Linux":
                r = subprocess.run([
                    'notify-send', title, content
                ], check=False, timeout=10)
                if r.returncode != 0:
                    logger.error(f"Linux notification failed rc={r.returncode}")
                    return False
                logger.info(f"Linux notification sent: {message.title}")
                return True
            
            logger.warning(f"No desktop notification method available for {system}")
            return False
            
        except Exception as e:
            logger.error(f"Failed to send desktop fallback notification: {e}")
            return False

    def _send_sound_notification(self, message: AlertMessage, channel: NotificationChannel) -> bool:
        """发送声音通知"""
        try:
            import platform
            import threading
            
            config = channel.config
            from core.bool_parsing import strict_bool as _sb
            if not _sb(config.get("use_system_sound", True), default=True):
                logger.info("Sound disabled by config, not played")
                return False
            use_system_sound = config.get("use_system_sound", True)
            volume = config.get("volume", 0.8)
            sound_type = config.get("sound_type", "默认提示音")
            custom_sound_path = config.get("custom_sound_path", "")
            critical_sound = config.get("critical_sound", "高频急促音")
            error_sound = config.get("error_sound", "中频提示音")
            warning_sound = config.get("warning_sound", "低频提示音")
            info_sound = config.get("info_sound", "轻微提示音")
            
            def get_beep_params(alert_level: AlertLevel) -> tuple:
                """根据告警级别和配置获取蜂鸣参数"""
                sound_map = {
                    "高频急促音": [(1500, 500), (1500, 500), (1500, 500)],
                    "双音提示": [(1000, 300), (1500, 300)],
                    "持续警报": [(2000, 2000)],
                    "中频提示音": [(1200, 400)],
                    "单音提示": [(1000, 300)],
                    "短促音": [(800, 200)],
                    "低频提示音": [(800, 500)],
                    "柔和提示": [(600, 400)],
                    "轻微音": [(500, 300)],
                    "轻微提示音": [(500, 200)],
                    "静音": [],
                    "默认音": [(1000, 400)],
                    "默认提示音": [(1000, 400)],
                }
                
                if alert_level == AlertLevel.CRITICAL:
                    return sound_map.get(critical_sound, [(1500, 500)])
                elif alert_level == AlertLevel.ERROR:
                    return sound_map.get(error_sound, [(1200, 400)])
                elif alert_level == AlertLevel.WARNING:
                    return sound_map.get(warning_sound, [(800, 500)])
                else:
                    return sound_map.get(info_sound, [(500, 200)])
            
            def play_sound():
                try:
                    # 静音对所有平台生效(此前仅Windows分支判)
                    if not get_beep_params(message.alert_level) and sound_type != "自定义声音文件":
                        logger.info("Sound configured silent, not played")
                        return False
                    system = platform.system()
                    
                    if system == "Windows":
                        try:
                            import winsound
                            
                            if custom_sound_path and sound_type == "自定义声音文件":
                                try:
                                    import winsound
                                    winsound.PlaySound(custom_sound_path, winsound.SND_FILENAME)
                                    logger.info(f"Custom sound played: {custom_sound_path}")
                                    return True
                                except Exception as e:
                                    logger.warning(f"Failed to play custom sound: {e}, using default")
                            
                            beep_params = get_beep_params(message.alert_level)
                            if not beep_params:
                                logger.info("Sound configured silent, not played")
                                return False
                            for freq, duration in beep_params:
                                winsound.Beep(freq, duration)
                            
                            logger.info(f"Windows sound notification played: {message.title}")
                            return True
                        except ImportError:
                            pass
                        except Exception as e:
                            logger.error(f"Windows sound error: {e}")
                    
                    elif system == "Darwin":
                        import subprocess
                        if custom_sound_path and sound_type == "自定义声音文件":
                            r = subprocess.run(['afplay', custom_sound_path], check=False, timeout=15)
                        else:
                            r = subprocess.run(['afplay', '/System/Library/Sounds/Glass.aiff'], check=False, timeout=15)
                        if r.returncode != 0:
                            logger.error(f"macOS sound failed rc={r.returncode}")
                            return False
                        logger.info(f"macOS sound notification played: {message.title}")
                        return True
                    
                    elif system == "Linux":
                        import subprocess
                        if custom_sound_path and sound_type == "自定义声音文件":
                            r = subprocess.run(['aplay', '-q', custom_sound_path], check=False, timeout=15)
                        else:
                            r = subprocess.run(['aplay', '-q', '/usr/share/sounds/alsa/Front_Center.wav'], check=False, timeout=15)
                        if r.returncode != 0:
                            logger.error(f"Linux sound failed rc={r.returncode}")
                            return False
                        logger.info(f"Linux sound notification played: {message.title}")
                        return True
                    
                    logger.warning(f"No sound notification method available for {system}")
                    return False
                    
                except Exception as e:
                    logger.error(f"Failed to play sound in thread: {e}")
                    return False
            
            # 线程启动不等于已播放:join取真实结果再计数
            result_box = {}
            def _play():
                result_box['ok'] = play_sound()
            sound_thread = threading.Thread(target=_play, daemon=True)
            sound_thread.start()
            sound_thread.join(timeout=20)
            if sound_thread.is_alive():
                logger.error("Sound notification not confirmed within 20s")
                return False
            return bool(result_box.get('ok'))
            
        except Exception as e:
            logger.error(f"Failed to send sound notification: {e}")
            return False

    # 公共接口方法

    def get_message(self, message_id: str) -> Optional[AlertMessage]:
        """获取消息"""
        with self._message_lock:
            return __import__('copy').deepcopy(self._messages.get(message_id))

    def get_pending_messages(self) -> List[AlertMessage]:
        """获取待发送消息"""
        with self._message_lock:
            return __import__('copy').deepcopy(list(self._pending_messages))

    def get_notification_stats(self) -> NotificationStats:
        """获取通知统计"""
        with self._service_lock:
            return __import__('copy').deepcopy(self._notification_stats)  # 读时不盖新鲜戳,副本防毒化

    def _add_to_history(self, message: AlertMessage, success: bool = True, error_message: str = None):
        """添加通知到历史记录"""
        try:
            import uuid
            
            record = NotificationHistoryRecord(
                record_id=str(uuid.uuid4()),
                message_id=message.message_id,
                title=message.title,
                content=message.content,
                alert_level=message.alert_level,
                channels=message.channels,
                status=message.status,
                created_time=message.created_time,
                sent_time=message.sent_time,
                delivered_time=message.delivered_time,
                error_message=error_message,
                retry_count=message.retry_count,
                metadata=message.metadata,
                channel_results=dict(getattr(message, 'channel_results', {}) or {})
            )
            
            with self._history_lock:
                self._notification_history.append(record)
                
                # 限制历史记录大小
                if len(self._notification_history) > self._max_history_size:
                    # 保留最新的记录
                    self._notification_history = self._notification_history[-self._max_history_size:]
                    
        except Exception as e:
            logger.error(f"Failed to add notification to history: {e}")

    def get_notification_history(self, limit: int = 100, level: str = None, 
                                  status: str = None, start_time: datetime = None,
                                  end_time: datetime = None) -> List[NotificationHistoryRecord]:
        """获取通知历史记录
        
        Args:
            limit: 最大返回数量
            level: 按告警级别过滤
            status: 按状态过滤
            start_time: 开始时间
            end_time: 结束时间
            
        Returns:
            通知历史记录列表
        """
        try:
            with self._history_lock:
                records = __import__('copy').deepcopy(list(self._notification_history))
            
            # 应用过滤条件
            if level:
                records = [r for r in records if r.alert_level.value == level]
            
            if status:
                records = [r for r in records if r.status.value == status]
            
            if start_time:
                records = [r for r in records if r.created_time >= start_time]
            
            if end_time:
                records = [r for r in records if r.created_time <= end_time]
            
            # 按时间倒序排列，返回最新的记录
            records.sort(key=lambda x: x.created_time, reverse=True)
            
            return records[:(limit if isinstance(limit,int) and not isinstance(limit,bool) and limit>0 else 0)]
            
        except Exception as e:
            logger.error(f"Failed to get notification history: {e}")
            return []

    def get_notification_history_stats(self) -> Dict[str, Any]:
        """获取通知历史统计"""
        try:
            with self._history_lock:
                records = list(self._notification_history)
            
            if not records:
                return {
                    'total_count': 0,
                    'success_count': 0,
                    'failed_count': 0,
                    'suppressed_count': 0,
                    'level_distribution': {},
                    'channel_distribution': {},
                    'recent_24h_count': 0
                }
            
            # 统计
            success_count = sum(1 for r in records if r.status == AlertStatus.SENT)
            partial_count = sum(1 for r in records if r.status == AlertStatus.PARTIAL)
            failed_count = sum(1 for r in records if r.status == AlertStatus.FAILED)
            suppressed_count = sum(1 for r in records if r.status == AlertStatus.SUPPRESSED)
            
            # 级别分布
            level_distribution = {}
            for r in records:
                level = r.alert_level.value
                level_distribution[level] = level_distribution.get(level, 0) + 1
            
            # 渠道分布
            # 按逐渠道真实回执计数,不按声明渠道编造发送量
            channel_distribution = {}
            for r in records:
                for ch, res in (getattr(r, 'channel_results', {}) or {}).items():
                    if isinstance(res, dict) and res.get('status') == 'sent':
                        channel_distribution[ch] = channel_distribution.get(ch, 0) + 1
            
            # 最近24小时
            recent_24h = datetime.now() - timedelta(hours=24)
            recent_count = sum(1 for r in records if r.created_time >= recent_24h)
            
            return {
                'total_count': len(records),
                'success_count': success_count,
                'partial_count': partial_count,
                'failed_count': failed_count,
                'suppressed_count': suppressed_count,
                'level_distribution': level_distribution,
                'channel_distribution': channel_distribution,
                'recent_24h_count': recent_count
            }
            
        except Exception as e:
            logger.error(f"Failed to get notification history stats: {e}")
            return {'error': str(e), 'degraded': True}

    def clear_notification_history(self, before_time: datetime = None) -> int:
        """清理通知历史记录
        
        Args:
            before_time: 清理此时间之前的记录，None则清理所有
            
        Returns:
            清理的记录数量
        """
        try:
            with self._history_lock:
                if before_time is None:
                    count = len(self._notification_history)
                    self._notification_history.clear()
                    return count
                
                original_count = len(self._notification_history)
                self._notification_history = [
                    r for r in self._notification_history 
                    if r.created_time >= before_time
                ]
                cleared = original_count - len(self._notification_history)
                
                logger.info(f"Cleared {cleared} notification history records")
                return cleared
                
        except Exception as e:
            logger.error(f"Failed to clear notification history: {e}")
            return 0

    def export_notification_history(self, file_path: str, format: str = 'json') -> bool:
        """导出通知历史记录
        
        Args:
            file_path: 导出文件路径
            format: 导出格式 (json, csv)
            
        Returns:
            是否成功
        """
        try:
            import json
            import csv
            
            with self._history_lock:
                records = list(self._notification_history)
            
            if format == 'json':
                data = [r.to_dict() for r in records]
                with open(file_path, 'w', encoding='utf-8') as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                    
            elif format == 'csv':
                with open(file_path, 'w', encoding='utf-8', newline='') as f:
                    writer = csv.writer(f)
                    writer.writerow([
                        'record_id', 'message_id', 'title', 'content', 
                        'alert_level', 'channels', 'status', 'created_time',
                        'sent_time', 'delivered_time', 'error_message', 'retry_count'
                    ])
                    for r in records:
                        writer.writerow([
                            r.record_id, r.message_id, r.title, r.content,
                            r.alert_level.value, ','.join(r.channels), r.status.value,
                            r.created_time.isoformat() if r.created_time else '',
                            r.sent_time.isoformat() if r.sent_time else '',
                            r.delivered_time.isoformat() if r.delivered_time else '',
                            r.error_message or '', r.retry_count
                        ])
            else:
                logger.error(f"Unsupported export format: {format}")
                return False
            
            logger.info(f"Exported {len(records)} notification history records to {file_path}")
            return True
            
        except Exception as e:
            logger.error(f"Failed to export notification history: {e}")
            return False

    def clear_expired_messages(self) -> int:
        """清理过期消息"""
        try:
            cleared_count = 0

            with self._message_lock:
                expired_messages = [
                    msg_id for msg_id, msg in self._messages.items()
                    if msg.is_expired
                ]

                for msg_id in expired_messages:
                    del self._messages[msg_id]
                    cleared_count += 1

            logger.info(f"Cleared {cleared_count} expired messages")
            return cleared_count

        except Exception as e:
            logger.error(f"Failed to clear expired messages: {e}")
            return 0

    def _do_health_check(self) -> Dict[str, Any]:
        """执行健康检查"""
        try:
            _alive = self._processing_thread.is_alive() if self._processing_thread else False
            _active_ch = sum(1 for ch in self._channels.values() if ch.enabled)
            _paused = self.is_notification_paused()
            _oldest = None
            if self._pending_messages:
                _oldest = (datetime.now() - min(m.created_time for m in self._pending_messages)).total_seconds()
            _degraded = ((not _active_ch) or _paused or (_oldest is not None and _oldest > 300)
                         or bool(getattr(self, 'alert_rules_failed', 0)))
            return {
                "status": "unhealthy" if not _alive else ("degraded" if _degraded else "healthy"),
                "degraded": _degraded,
                "alert_rules_loaded": getattr(self, 'alert_rules_loaded', None),
                "alert_rules_failed": getattr(self, 'alert_rules_failed', None),
                "alert_rules_load_error": getattr(self, 'alert_rules_load_error', None),
                "paused": _paused,
                "oldest_pending_seconds": _oldest,
                "total_channels": len(self._channels),
                "active_channels": sum(1 for ch in self._channels.values() if ch.enabled),
                "total_rules": len(self._alert_rules),
                "active_rules": sum(1 for rule in self._alert_rules.values() if rule.enabled),
                "pending_messages": len(self._pending_messages),
                "total_messages": len(self._messages),
                "processing_thread_alive": self._processing_thread.is_alive() if self._processing_thread else False,
            }

        except Exception as e:
            return {"status": "error", "error": str(e)}

    def _do_dispose(self) -> None:
        """清理资源"""
        try:
            logger.info("Disposing NotificationService resources...")

            # 停止处理线程
            self._stop_processing.set()
            if self._processing_thread and self._processing_thread.is_alive():
                self._processing_thread.join(timeout=5)
            if self._processing_thread and self._processing_thread.is_alive(): raise RuntimeError('通知处理线程未真停')

            # 清理资源
            with self._channel_lock:
                self._channels.clear()

            with self._rule_lock:
                self._alert_rules.clear()

            with self._message_lock:
                self._messages.clear()
                self._pending_messages.clear()

            with self._template_lock:
                self._templates.clear()

            with self._dedup_lock:
                self._sent_cache.clear()

            logger.info("NotificationService disposed successfully")

        except Exception as e:
            logger.error(f"Error disposing NotificationService: {e}")
            raise  # 释放失败上抛,基类不置终态可重试

_global_notification_service = None
_global_notification_service_lock = threading.Lock()

def get_notification_service() -> Optional['NotificationService']:
    """获取全局 NotificationService 实例（线程安全）"""
    with _global_notification_service_lock:
        return _global_notification_service

def init_notification_service(service_container=None) -> 'NotificationService':
    """初始化全局 NotificationService:disposed重建,container串绑抛错。"""
    global _global_notification_service
    with _global_notification_service_lock:
        if _global_notification_service is not None:
            if getattr(_global_notification_service, '_disposed', False):
                _global_notification_service = None  # disposed 不原样返回
            else:
                if service_container is not None and \
                        getattr(_global_notification_service, '_service_container', None) is not service_container:
                    raise RuntimeError("NotificationService已绑定其他service_container,拒绝串绑静默忽略")
                return _global_notification_service

        if service_container is not None:
            try:
                from ..containers import ServiceContainer
                if isinstance(service_container, ServiceContainer):
                    existing_service = service_container.try_resolve(NotificationService)
                    if existing_service is not None and not getattr(existing_service, '_disposed', False):
                        if getattr(existing_service, '_service_container', None) is not service_container:
                            raise RuntimeError("容器内NotificationService绑定其他container,拒绝串绑")
                        _global_notification_service = existing_service
                        logger.info("NotificationService obtained from service container")
                        return _global_notification_service
            except RuntimeError:
                raise
            except Exception as e:
                logger.warning(f"Failed to get NotificationService from container: {e}")

        _new_service = NotificationService(service_container)
        _new_service.initialize()  # 真初始化置 _initialized,不直调 _do_initialize
        _global_notification_service = _new_service

        if service_container is not None:
            try:
                from ..containers import ServiceContainer
                if isinstance(service_container, ServiceContainer):
                    # 覆盖容器内 disposed 旧实例,全局与容器不分叉
                    service_container.register_instance(NotificationService, _global_notification_service)
                    logger.info("NotificationService registered to service container")
            except Exception as e:
                logger.warning(f"Failed to register NotificationService to container: {e}")

        return _global_notification_service

def get_notification_service_from_container(service_container=None) -> Optional['NotificationService']:
    """从服务容器获取 NotificationService 实例"""
    try:
        if service_container is not None:
            from ..containers import ServiceContainer
            if isinstance(service_container, ServiceContainer):
                return service_container.try_resolve(NotificationService)
        
        from ..containers import get_service_container
        container = get_service_container()
        if container:
            return container.try_resolve(NotificationService)
        
        return None
    except Exception as e:
        logger.warning(f"Failed to get NotificationService from container: {e}")
        return None

def get_or_create_notification_service(service_container=None) -> 'NotificationService':
    """获取或创建 NotificationService 实例（统一入口,经 init 做 disposed/container 校验）"""
    return init_notification_service(service_container)

def dispose_notification_service() -> None:
    """释放全局 NotificationService 实例（线程安全）"""
    global _global_notification_service
    with _global_notification_service_lock:
        if _global_notification_service is not None:
            _global_notification_service.dispose()
            _global_notification_service = None
