"""外部告警渠道测试: 直调生产实现, 传输边界 mock。

此前整文件自带复刻类恒成功, 生产改了不红 (迭代25 去复刻)。
"""
import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.services.external_alert_channels_service import (
    AlertMessage, AlertSeverity, EmailAlertChannel, SMSAlertChannel,
    WebhookAlertChannel,
)


@pytest.fixture
def alert_fixture():
    return AlertMessage(
        alert_id="alert-001", component="backtest", metric_name="drawdown",
        current_value=0.25, threshold_value=0.20,
        severity=AlertSeverity.CRITICAL, message="回撤超限",
        timestamp=datetime(2026, 12, 30, 10, 0, 0),
        metadata={"symbol": "600000"})


def _email_channel(**kw):
    args = dict(smtp_server="smtp.example.com", smtp_port=587,
                username="u@example.com", password="x",
                from_email="u@example.com", to_emails=["ops@example.com"])
    args.update(kw)
    return EmailAlertChannel(**args)


class TestExternalAlertChannels:
    def test_email_alert_channel(self, alert_fixture):
        ch = _email_channel()
        assert ch.is_available() is True
        sent = {}
        with patch.object(ch, "_send_smtp",
                          side_effect=lambda msg: sent.update(msg=msg)):
            assert asyncio.run(ch.send_alert(alert_fixture)) is True
        msg = sent["msg"]
        assert msg["To"] == "ops@example.com"
        assert msg["Subject"] == "[CRITICAL] backtest - drawdown"
        body = msg.get_payload()[0].get_payload(decode=True).decode("utf-8")
        assert "alert-001" in body and "回撤超限" in body
        assert "600000" in body

    def test_email_incomplete_config_fails(self, alert_fixture):
        ch = _email_channel(to_emails=[])
        assert ch.is_available() is False
        assert asyncio.run(ch.send_alert(alert_fixture)) is False

    def test_email_smtp_error_fails(self, alert_fixture):
        ch = _email_channel()
        with patch.object(ch, "_send_smtp", side_effect=OSError("down")):
            assert asyncio.run(ch.send_alert(alert_fixture)) is False

    def test_sms_alert_channel_tencent(self, alert_fixture):
        # provider 未实现: 明确失败不假成功
        ch = SMSAlertChannel(provider="tencent", to_numbers=["13800000000"])
        assert ch.is_available() is False
        assert asyncio.run(ch.send_alert(alert_fixture)) is False

    def test_sms_alert_channel_mock(self, alert_fixture):
        ch = SMSAlertChannel(provider="mock", to_numbers=["13800000000"])
        assert ch.is_available() is False
        assert asyncio.run(ch.send_alert(alert_fixture)) is False
        assert ch._format_message(alert_fixture) == (
            "[CRITICAL] backtest\ndrawdown: 0.25 (阈值: 0.2)\n回撤超限")

    def test_webhook_alert_channel(self, alert_fixture):
        ch = WebhookAlertChannel("https://hooks.example.com/alert",
                                 retry_count=1)
        captured = {}

        class FakeResp:
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class FakeSession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def request(self, **kw):
                captured.update(kw)
                return FakeResp()

        with patch("core.services.external_alert_channels_service."
                   "_assert_webhook_url_safe", return_value=True), \
                patch("core.services.external_alert_channels_service."
                      "aiohttp.ClientSession", FakeSession):
            assert asyncio.run(ch.send_alert(alert_fixture)) is True
        assert captured["method"] == "POST"
        assert captured["allow_redirects"] is False
        payload = captured["json"]
        assert payload["alert_id"] == "alert-001"
        assert payload["severity"] == "critical"
        assert payload["current_value"] == 0.25
        assert payload["metadata"] == {"symbol": "600000"}

    def test_webhook_ssrf_blocked(self, alert_fixture):
        ch = WebhookAlertChannel("http://127.0.0.1:8000/hook", retry_count=1)
        assert asyncio.run(ch.send_alert(alert_fixture)) is False

    def test_multiple_channels(self, alert_fixture):
        email = _email_channel()
        sms = SMSAlertChannel(provider="mock", to_numbers=["13800000000"])
        with patch.object(email, "_send_smtp", return_value=None):
            results = [asyncio.run(c.send_alert(alert_fixture))
                       for c in (email, sms)]
        assert results == [True, False]

    def test_alert_formatting(self, alert_fixture):
        body = _email_channel()._format_email_body(alert_fixture)
        assert "告警ID: alert-001" in body
        assert "当前值: 0.25" in body
        assert "阈值: 0.2" in body
        assert "2026-12-30 10:00:00" in body
