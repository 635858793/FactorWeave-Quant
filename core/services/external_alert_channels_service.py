#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
外部告警渠道服务

提供多种外部告警渠道，包括邮件、短信、Webhook等。
"""

import asyncio
import json
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.utils import formataddr
from typing import List, Dict, Optional, Any
from dataclasses import dataclass
from datetime import datetime
from abc import ABC, abstractmethod
from loguru import logger
import aiohttp
import hashlib

# R240-P0: CWE-918 SSRF 防御接入 (webhook_url sink L299/L390)
from core.security.url_validator import SSRFBlockedError, assert_safe_url as _uv_assert


def _assert_webhook_url_safe(url: str) -> bool:
    """Webhook URL 安全校验 (R240-P0, L299/L390 sink 接入)

    webhook_url 来自用户配置 (半可信), strict + DNS 解析校验 (台账 S5:
    域名解析到内网此前完全不查); 解析失败 fail-closed 拦截告警发送.
    """
    _uv_assert(url, dns_resolve=True, mode="strict")
    return True


@dataclass
class AlertMessage:
    """告警消息"""
    alert_id: str
    component: str
    metric_name: str
    current_value: float
    threshold_value: float
    severity: str
    message: str
    timestamp: datetime
    metadata: Dict[str, Any] = None

    def __post_init__(self):
        if self.metadata is None:
            self.metadata = {}


class AlertSeverity:
    """告警级别"""
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


def _usable_str(v) -> bool:
    return isinstance(v, str) and v.strip().lower() not in ('', 'false', '0', 'none', 'null', 'no')


def _usable_url(v) -> bool:
    if not _usable_str(v):
        return False
    from urllib.parse import urlparse
    _p = urlparse(v.strip())
    return _p.scheme in ('http', 'https') and bool(_p.netloc)


class ExternalAlertChannel(ABC):
    """外部告警渠道基类"""

    @abstractmethod
    async def send_alert(self, alert: AlertMessage) -> bool:
        """
        发送告警

        Args:
            alert: 告警消息

        Returns:
            bool: 是否发送成功
        """
        pass

    @abstractmethod
    def get_channel_name(self) -> str:
        """获取渠道名称"""
        pass

    @abstractmethod
    def is_available(self) -> bool:
        """检查渠道是否可用"""
        pass


class EmailAlertChannel(ExternalAlertChannel):
    """邮件告警渠道"""

    def __init__(
        self,
        smtp_server: str,
        smtp_port: int,
        username: str,
        password: str,
        from_email: str,
        from_name: str = "BettaFish监控系统",
        to_emails: List[str] = None,
        use_tls: bool = True,
        allow_plaintext_smtp: bool = False,
        smtp_timeout: float = 10.0
    ):
        self.smtp_server = smtp_server
        self.smtp_port = smtp_port
        self.username = username
        self.password = password
        self.from_email = from_email
        self.from_name = from_name
        self.to_emails = [to_emails] if isinstance(to_emails,str) and to_emails else list(to_emails or [])
        from core.bool_parsing import strict_bool as _sb
        # "false"字符串不得真值启用TLS;歧义值按安全默认True
        self.use_tls = _sb(use_tls, default=True)
        self.allow_plaintext_smtp = _sb(allow_plaintext_smtp, default=False)
        import math as _m
        self.smtp_timeout = float(smtp_timeout) if isinstance(smtp_timeout, (int, float)) \
            and not isinstance(smtp_timeout, bool) and _m.isfinite(float(smtp_timeout)) \
            and 0 < float(smtp_timeout) <= 120 else 10.0
        self.last_refused: Dict[str, Any] = {}
        self.last_partial: bool = False
        self.last_send_error: Optional[str] = None

    def get_channel_name(self) -> str:
        return "邮件"

    def is_available(self) -> bool:
        return bool(_usable_str(self.smtp_server) and _usable_str(self.username)
                    and _usable_str(self.password) and self.to_emails
                    and all(_usable_str(x) and '@' in x for x in self.to_emails)
                    and isinstance(self.smtp_port, int) and not isinstance(self.smtp_port, bool)
                    and 1 <= self.smtp_port <= 65535)

    async def send_alert(self, alert: AlertMessage) -> bool:
        """通过邮件发送告警"""
        try:
            if not self.is_available():
                logger.warning("邮件告警渠道配置不完整，无法发送")
                return False

            # 创建邮件内容
            subject = f"[{alert.severity.upper()}] {alert.component} - {alert.metric_name}"
            body = self._format_email_body(alert)

            # 创建邮件对象
            msg = MIMEMultipart('alternative')
            msg['From'] = formataddr((self.from_name, self.from_email))
            msg['To'] = ', '.join(self.to_emails)
            msg['Subject'] = subject

            # 添加文本内容
            text_part = MIMEText(body, 'plain', 'utf-8')
            msg.attach(text_part)

            # 发送邮件:部分拒收不得报成功,记拒收名单标partial
            refused = await asyncio.get_event_loop().run_in_executor(
                None,
                self._send_smtp,
                msg
            )
            self.last_refused = dict(refused or {})
            self.last_partial = bool(self.last_refused)
            if self.last_refused:
                self.last_send_error = f"partial_refused:{sorted(self.last_refused)}"
                logger.error(
                    f"邮件告警部分/全部拒收: {alert.alert_id} refused={sorted(self.last_refused)}")
                return False
            self.last_send_error = None
            logger.info(f"邮件告警发送成功: {alert.alert_id}")
            return True

        except smtplib.SMTPRecipientsRefused as e:
            self.last_refused = dict(getattr(e, 'recipients', {}) or {})
            self.last_partial = True
            self.last_send_error = f"all_refused:{sorted(self.last_refused)}"
            logger.error(f"邮件告警全部拒收: {sorted(self.last_refused)}")
            return False
        except Exception as e:
            self.last_send_error = str(e)
            logger.error(f"邮件告警发送失败: {e}")
            return False

    def _send_smtp(self, msg: MIMEMultipart):
        """发送SMTP邮件;有限timeout防挂死,返回拒收dict(空=全送达)。"""
        from .smtp_tls import starttls_verified, plaintext_login_allowed
        if not plaintext_login_allowed(self.use_tls, self.allow_plaintext_smtp,
                                       self.username, self.password):
            raise PermissionError('SMTP明文登录未显式放行,拒绝发送凭据')
        with smtplib.SMTP(self.smtp_server, self.smtp_port,
                          timeout=self.smtp_timeout) as server:
            if self.use_tls:
                starttls_verified(server)
            server.login(self.username, self.password)
            return server.send_message(msg) or {}

    def _format_email_body(self, alert: AlertMessage) -> str:
        """格式化邮件正文"""
        body = f"""
告警详情
========

告警ID: {alert.alert_id}
组件: {alert.component}
指标: {alert.metric_name}
当前值: {alert.current_value}
阈值: {alert.threshold_value}
级别: {alert.severity}
时间: {alert.timestamp.strftime('%Y-%m-%d %H:%M:%S')}

消息:
{alert.message}
"""
        if alert.metadata:
            body += f"\n附加信息:\n{json.dumps(alert.metadata, indent=2, ensure_ascii=False)}"

        return body


class SMSAlertChannel(ExternalAlertChannel):
    """短信告警渠道"""

    def __init__(
        self,
        provider: str = "mock",
        api_key: str = None,
        api_secret: str = None,
        from_number: str = None,
        to_numbers: List[str] = None,
        sign_name: str = "BettaFish"
    ):
        self.provider = provider.lower()
        self.api_key = api_key
        self.api_secret = api_secret
        self.from_number = from_number
        self.to_numbers = to_numbers or []
        self.sign_name = sign_name

    def get_channel_name(self) -> str:
        return "短信"

    def is_available(self) -> bool:
        # No SMS provider is actually implemented in this channel yet;
        # reporting available would silently swallow alerts as "sent".
        return False

    async def send_alert(self, alert: AlertMessage) -> bool:
        """通过短信发送告警（provider 未实现时明确失败，不假成功）"""
        try:
            if not self.is_available():
                logger.warning("短信告警渠道配置不完整，无法发送")
                return False

            message = self._format_message(alert)

            if self.provider == "tencent":
                return await self._send_tencent_sms(message)
            elif self.provider == "aliyun":
                return await self._send_aliyun_sms(message)
            elif self.provider == "huawei":
                return await self._send_huawei_sms(message)
            else:
                return await self._send_mock_sms(message)

        except Exception as e:
            logger.error(f"短信告警发送失败: {e}")
            return False

    def _format_message(self, alert: AlertMessage) -> str:
        """格式化短信消息"""
        return (
            f"[{alert.severity.upper()}] {alert.component}\n"
            f"{alert.metric_name}: {alert.current_value} (阈值: {alert.threshold_value})\n"
            f"{alert.message}"
        )

    async def _send_tencent_sms(self, message: str) -> bool:
        """发送腾讯云短信"""
        logger.error("腾讯云短信 provider 未实现，告警未发送")
        return False

    async def _send_aliyun_sms(self, message: str) -> bool:
        """发送阿里云短信"""
        logger.error("阿里云短信 provider 未实现，告警未发送")
        return False

    async def _send_huawei_sms(self, message: str) -> bool:
        """发送华为云短信"""
        logger.error("华为云短信 provider 未实现，告警未发送")
        return False

    async def _send_mock_sms(self, message: str) -> bool:
        """未实现 provider：明确失败，不假成功。"""
        logger.error("短信 provider 未实现，告警未发送")
        return False


class WebhookAlertChannel(ExternalAlertChannel):
    """Webhook告警渠道"""

    def __init__(
        self,
        webhook_url: str,
        method: str = "POST",
        headers: Dict[str, str] = None,
        timeout: int = 10,
        retry_count: int = 3
    ):
        self.webhook_url = webhook_url
        self.method = method.upper()
        self.headers = headers or {}
        self.timeout = timeout
        self.retry_count = max(1, int(retry_count)) if isinstance(retry_count,(int,float)) and retry_count==retry_count else 1

    def get_channel_name(self) -> str:
        return "Webhook"

    def is_available(self) -> bool:
        return _usable_url(self.webhook_url)

    async def send_alert(self, alert: AlertMessage) -> bool:
        """通过Webhook发送告警"""
        try:
            if not self.is_available():
                logger.warning("Webhook告警渠道配置不完整，无法发送")
                return False

            # 准备请求数据
            payload = {
                "alert_id": alert.alert_id,
                "component": alert.component,
                "metric_name": alert.metric_name,
                "current_value": alert.current_value,
                "threshold_value": alert.threshold_value,
                "severity": alert.severity,
                "message": alert.message,
                "timestamp": alert.timestamp.isoformat(),
                "metadata": alert.metadata
            }

            # 发送请求
            # R240-P0: SSRF 校验 webhook_url
            _assert_webhook_url_safe(self.webhook_url)
            from core.security.url_validator import safe_http_request as _shr
            for attempt in range(self.retry_count):
                try:
                    # 钉IP发送(strict):aiohttp二次解析=DNS重绑定面
                    _status, _body = await asyncio.to_thread(
                        _shr, self.webhook_url, self.method, self.headers,
                        payload, self.timeout, 'strict', 1024*1024)
                    if 200 <= _status < 300:
                        logger.info(f"Webhook告警发送成功: {alert.alert_id}")
                        return True
                    logger.warning(f"Webhook返回错误状态: {_status}")
                    if _status < 500 or attempt >= self.retry_count - 1:
                        return False
                    await asyncio.sleep(1)
                except Exception as e:
                    if attempt < self.retry_count - 1:
                        logger.warning(f"Webhook发送失败，重试 {attempt + 1}/{self.retry_count}: {e}")
                        await asyncio.sleep(1)
                    else:
                        logger.error(f"Webhook告警发送失败: {e}")
                        return False

            return False

        except Exception as e:
            logger.error(f"Webhook告警发送失败: {e}")
            return False


class DingTalkAlertChannel(ExternalAlertChannel):
    """钉钉告警渠道"""

    def __init__(
        self,
        webhook_url: str,
        secret: str = None,
        at_mobiles: List[str] = None,
        is_at_all: bool = False
    ):
        self.webhook_url = webhook_url
        self.secret = secret
        self.at_mobiles = [at_mobiles] if isinstance(at_mobiles, str) and at_mobiles else list(at_mobiles or [])
        from core.bool_parsing import strict_bool as _sb
        self.is_at_all = _sb(is_at_all, default=False)  # "false"不得@所有人

    def get_channel_name(self) -> str:
        return "钉钉"

    def is_available(self) -> bool:
        return _usable_url(self.webhook_url)

    async def send_alert(self, alert: AlertMessage) -> bool:
        """通过钉钉发送告警"""
        try:
            if not self.is_available():
                logger.warning("钉钉告警渠道配置不完整，无法发送")
                return False

            # 准备钉钉消息格式
            message = {
                "msgtype": "markdown",
                "markdown": {
                    "title": f"[{alert.severity.upper()}] {alert.component}",
                    "text": self._format_dingtalk_message(alert)
                }
            }

            # 添加@信息
            if self.at_mobiles or self.is_at_all:
                message["at"] = {
                    "atMobiles": self.at_mobiles,
                    "isAtAll": self.is_at_all
                }

            # 如果配置了secret，计算签名
            if self.secret:
                import time
                import hmac
                import base64
                import urllib.parse

                timestamp = str(round(time.time() * 1000))
                secret_enc = self.secret.encode('utf-8')
                string_to_sign = f'{timestamp}\n{self.secret}'
                string_to_sign_enc = string_to_sign.encode('utf-8')
                hmac_code = hmac.new(secret_enc, string_to_sign_enc, digestmod=hashlib.sha256).digest()
                sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))

                message["timestamp"] = timestamp
                message["sign"] = sign

            # 发送请求
            # R240-P0: SSRF 校验 webhook_url
            _assert_webhook_url_safe(self.webhook_url)
            from core.security.url_validator import safe_http_request as _shr
            _status, _body = await asyncio.to_thread(
                _shr, self.webhook_url, 'POST', None, message,
                10, 'strict', 1024*1024)
            if _status == 200:
                # iter220B: 回执严格解析,重复键 errcode 后值不得把失败洗成成功
                from core.strict_json import strict_json_loads as _sj220
                result = _sj220(_body.decode('utf-8'))
                _ec = result.get('errcode') if isinstance(result, dict) else None
                if type(_ec) is int and _ec == 0:
                    logger.info(f"钉钉告警发送成功: {alert.alert_id}")
                    return True
                else:
                    _em = result.get('errmsg') if isinstance(result, dict) \
                        else 'non-dict receipt'
                    logger.error(f"钉钉返回错误: {_em}")
                    return False
            else:
                logger.error(f"钉钉请求失败: {_status}")
                return False

        except Exception as e:
            logger.error(f"钉钉告警发送失败: {e}")
            return False

    def _format_dingtalk_message(self, alert: AlertMessage) -> str:
        """格式化钉钉消息"""
        severity_color = {
            "info": "info",
            "warning": "warning",
            "error": "comment",
            "critical": "warning"
        }.get(alert.severity, "info")

        message = f"""
### <font color={severity_color}>[{alert.severity.upper()}] {alert.component}</font>

**告警ID**: {alert.alert_id}
**指标**: {alert.metric_name}
**当前值**: {alert.current_value}
**阈值**: {alert.threshold_value}
**时间**: {alert.timestamp.strftime('%Y-%m-%d %H:%M:%S')}

**消息**:
{alert.message}
"""
        if alert.metadata:
            message += f"\n**附加信息**:\n```json\n{json.dumps(alert.metadata, indent=2, ensure_ascii=False)}\n```"

        return message


class ExternalAlertManager:
    """外部告警管理器"""

    def __init__(self):
        self._channels: List[ExternalAlertChannel] = []
        self._channel_configs: Dict[str, Dict[str, Any]] = {}
        self._config_persistence = None

    def set_config_persistence(self, persistence):
        """
        设置配置持久化

        Args:
            persistence: 配置持久化实例
        """
        self._config_persistence = persistence
        logger.info("设置外部告警渠道配置持久化")

    def register_channel(self, channel: ExternalAlertChannel, config: Dict[str, Any] = None):
        """
        注册告警渠道

        Args:
            channel: 告警渠道
            config: 渠道配置
        """
        # 迭代71: 配置保存失败不注册,防重启消失/不一致
        if config and not self._save_channel_config(channel.get_channel_name(), config):
            logger.error(f"注册告警渠道失败(配置未落盘): {channel.get_channel_name()}")
            self.last_register_error = channel.get_channel_name()
            return False
        # 同名替换防重复发送(热重载对账)
        self._channels = [c for c in self._channels if c.get_channel_name() != channel.get_channel_name()]
        self._channels.append(channel)
        if config:
            self._channel_configs[channel.get_channel_name()] = config
        from core.bool_parsing import strict_bool as _sbr
        _avail = _sbr(channel.is_available()) if hasattr(channel, 'is_available') else False
        self.last_register_degraded = not _avail
        logger.info(f"注册告警渠道: {channel.get_channel_name()} available={_avail}")
        return True

    def unregister_channel(self, channel_name: str):
        """
        注销告警渠道

        Args:
            channel_name: 渠道名称
        """
        # 迭代71: 持久化删除成功才删内存,防重启复活
        if channel_name in self._channel_configs:
            if not self._delete_channel_config(channel_name):
                logger.error(f"注销告警渠道失败(配置未删): {channel_name}")
                return False
            del self._channel_configs[channel_name]
        self._channels = [c for c in self._channels if c.get_channel_name() != channel_name]
        logger.info(f"注销告警渠道: {channel_name}")
        return True

    def is_channel_enabled(self, channel_type: str) -> bool:
        """
        检查渠道是否启用

        Args:
            channel_type: 渠道类型 (email, sms, webhook, dingtalk)

        Returns:
            是否启用
        """
        channel_name = self._get_channel_name_by_type(channel_type)
        if not channel_name:
            return False

        return any(
            c.get_channel_name() == channel_name and __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(c.is_available())
            for c in self._channels
        )

    def _get_channel_name_by_type(self, channel_type: str) -> Optional[str]:
        """
        根据渠道类型获取渠道名称

        Args:
            channel_type: 渠道类型

        Returns:
            渠道名称
        """
        type_to_name = {
            'email': '邮件',
            'sms': '短信',
            'webhook': 'Webhook',
            'dingtalk': '钉钉'
        }
        return type_to_name.get(channel_type)

    def _save_channel_config(self, channel_name: str, config: Dict[str, Any]):
        """
        保存渠道配置

        Args:
            channel_name: 渠道名称
            config: 配置
        """
        if self._config_persistence:
            try:
                channel_type = self._get_channel_type_by_name(channel_name)
                if channel_type:
                    return __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(self._config_persistence.save_channel_config(channel_type, config))
                return False
            except Exception as e:
                logger.error(f"保存渠道配置失败: {e}")
                return False
        # 无持久化:仅内存,重启即丢,返False不假装落盘(调用方据此不注册)
        self.last_persistence_warning = f"not_persisted:{channel_name}"
        self.last_persistence_result = {'persisted': False, 'channel': channel_name}
        logger.warning(f"外部告警渠道配置仅内存未落盘: {channel_name}")
        return False

    def _delete_channel_config(self, channel_name: str):
        """
        删除渠道配置

        Args:
            channel_name: 渠道名称
        """
        if self._config_persistence:
            try:
                channel_type = self._get_channel_type_by_name(channel_name)
                if channel_type:
                    return __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(self._config_persistence.delete_channel_config(channel_type))
                return False
            except Exception as e:
                logger.error(f"删除渠道配置失败: {e}")
                return False
        self.last_persistence_warning = f"delete_not_persisted:{channel_name}"
        self.last_persistence_result = {'persisted': False, 'channel': channel_name, 'deleted': False}
        logger.warning(f"外部告警渠道配置删除仅内存: {channel_name}")
        return False

    def _get_channel_type_by_name(self, channel_name: str) -> Optional[str]:
        """
        根据渠道名称获取渠道类型

        Args:
            channel_name: 渠道名称

        Returns:
            渠道类型
        """
        name_to_type = {
            '邮件': 'email', 'email': 'email',
            '短信': 'sms', 'sms': 'sms',
            'Webhook': 'webhook', 'webhook': 'webhook',
            '钉钉': 'dingtalk', 'dingtalk': 'dingtalk'
        }
        return name_to_type.get(channel_name)

    def load_all_configs(self) -> bool:
        """
        加载所有渠道配置

        Returns:
            是否加载成功
        """
        if not getattr(self, '_config_persistence', None):
            self.last_load_result = {'registered': 0, 'failed': ['no_persistence']}
            return False

        try:
            configs = self._config_persistence.load_all_configs()
            if getattr(self._config_persistence, 'last_load_error', None):
                logger.error(f"加载渠道配置失败: {self._config_persistence.last_load_error}")
                self.last_load_result = {'registered': 0, 'failed': ['load_error']}
                return False
            if not isinstance(configs, dict) or not configs:
                self.last_load_result = {'registered': 0, 'failed': ['no_configs'],
                                         'degraded': True}
                return False

            # 对账重载:配置中已删除的渠道同步注销内存,防删后继续发送
            _want_names = {self._get_channel_name_by_type(t) for t in configs}
            self._channels = [c for c in getattr(self, '_channels', []) if c.get_channel_name() in _want_names]
            self._channel_configs = {k: v for k, v in getattr(self, '_channel_configs', {}).items()
                                     if k in _want_names}
            _ok = 0; _fail = []
            for channel_type, config in configs.items():
                if self._create_channel_from_config(channel_type, config):
                    _ok += 1
                else:
                    _fail.append(channel_type)
            self.last_load_result = {'registered': _ok, 'failed': _fail}
            if _fail:
                logger.error(f"外部告警渠道部分加载失败: ok={_ok} failed={_fail}")
                return False
            logger.info(f"加载外部告警渠道配置成功: {list(configs.keys())} 注册{_ok}")
            return True

        except Exception as e:
            logger.error(f"加载所有渠道配置失败: {e}")
            self.last_load_result = {'registered': 0, 'failed': [str(e)]}
            return False

    def _create_channel_from_config(self, channel_type: str, config: Dict[str, Any]):
        """
        根据配置创建渠道

        Args:
            channel_type: 渠道类型
            config: 配置
        """
        try:
            if not isinstance(config, dict) or not config:
                logger.error(f"告警渠道配置为空拒绝注册: {channel_type}")
                return False
            from core.bool_parsing import strict_bool as _sbc, is_valid_bool_value as _ivbc
            if 'enabled' in config and (not _ivbc(config.get('enabled')) or not _sbc(config.get('enabled'))):
                logger.info(f"告警渠道已禁用不注册: {channel_type}")
                return False
            if channel_type == 'email':
                channel = EmailAlertChannel(
                    smtp_server=config.get('smtp_server', ''),
                    smtp_port=config.get('smtp_port', 587),
                    username=config.get('username', ''),
                    password=config.get('password', ''),
                    from_email=config.get('from_email', ''),
                    from_name=config.get('from_name', 'BettaFish监控系统'),
                    to_emails=config.get('to_emails', []),
                    use_tls=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(config.get('use_tls', True), default=True),
                    allow_plaintext_smtp=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(config.get('allow_plaintext_smtp', False), default=False),
                    smtp_timeout=config.get('smtp_timeout', 10.0)
                )
                return self.register_channel(channel, config)

            elif channel_type == 'sms':
                channel = SMSAlertChannel(
                    provider=config.get('provider', 'mock'),
                    api_key=config.get('api_key', ''),
                    api_secret=config.get('api_secret', ''),
                    from_number=config.get('from_number', ''),
                    to_numbers=config.get('to_numbers', []),
                    sign_name=config.get('sign_name', 'BettaFish')
                )
                return self.register_channel(channel, config)

            elif channel_type == 'webhook':
                channel = WebhookAlertChannel(
                    webhook_url=config.get('webhook_url', ''),
                    method=config.get('method', 'POST'),
                    timeout=config.get('timeout', 10),
                    retry_count=config.get('retry_count', 3),
                    headers=config.get('headers', {})
                )
                return self.register_channel(channel, config)

            elif channel_type == 'dingtalk':
                channel = DingTalkAlertChannel(
                    webhook_url=config.get('webhook_url', ''),
                    secret=config.get('secret', ''),
                    at_mobiles=config.get('at_mobiles', []),
                    is_at_all=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(config.get('is_at_all', False))
                )
                return self.register_channel(channel, config)

            logger.error(f"未知告警渠道类型: {channel_type}")
            return False
        except Exception as e:
            logger.error(f"根据配置创建渠道失败 [{channel_type}]: {e}")
            return False

    async def send_alert(self, alert: AlertMessage) -> Dict[str, bool]:
        """
        发送告警到所有渠道

        Args:
            alert: 告警消息

        Returns:
            Dict[str, bool]: 各渠道发送结果
        """
        results = {}

        for channel in self._channels:
            if not __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(channel.is_available()):
                logger.warning(f"告警渠道不可用: {channel.get_channel_name()}")
                results[channel.get_channel_name()] = False
                continue

            try:
                from core.bool_parsing import receipt_ok as _rok
                success = await channel.send_alert(alert)
                results[channel.get_channel_name()] = bool(_rok(success))
            except Exception as e:
                logger.error(f"发送告警到渠道失败: {channel.get_channel_name()}, 错误: {e}")
                results[channel.get_channel_name()] = False

        return results

    async def send_alert_to_channel(
        self,
        alert: AlertMessage,
        channel_name: str
    ) -> bool:
        """
        发送告警到指定渠道

        Args:
            alert: 告警消息
            channel_name: 渠道名称

        Returns:
            bool: 是否发送成功
        """
        for channel in self._channels:
            if channel.get_channel_name() == channel_name:
                if not __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(channel.is_available()):
                    logger.warning(f"告警渠道不可用: {channel_name}")
                    return False

                try:
                    from core.bool_parsing import receipt_ok as _rok2
                    return bool(_rok2(await channel.send_alert(alert)))
                except Exception as e:
                    logger.error(f"发送告警到渠道失败: {channel_name}, 错误: {e}")
                    return False

        logger.warning(f"未找到告警渠道: {channel_name}")
        return False

    def get_available_channels(self) -> List[str]:
        """获取可用的告警渠道"""
        return [
            channel.get_channel_name()
            for channel in self._channels
            if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(channel.is_available())
        ]

    def get_channel_configs(self) -> Dict[str, Dict[str, Any]]:
        """获取渠道配置"""
        return __import__('copy').deepcopy(self._channel_configs)


# 全局实例
_alert_manager: Optional[ExternalAlertManager] = None


def get_alert_manager() -> ExternalAlertManager:
    """获取外部告警管理器单例"""
    global _alert_manager
    if _alert_manager is None:
        _alert_manager = ExternalAlertManager()

        # 设置配置持久化
        try:
            from .external_alert_config_persistence import get_alert_config_persistence
            persistence = get_alert_config_persistence()
            _alert_manager.set_config_persistence(persistence)

            # 加载所有配置
            _alert_manager.load_all_configs()

        except Exception as e:
            logger.warning(f"设置外部告警渠道配置持久化失败: {e}")

    return _alert_manager
