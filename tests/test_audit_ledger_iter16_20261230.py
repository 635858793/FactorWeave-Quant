"""台账迭代16回归:通知逐渠道回执/异步假成功/菜单构建失败/trading满格/形态成功率编造。"""
import threading


def _svc(channels, send_fn):
    from core.services.notification_service import NotificationService, NotificationStats
    svc = NotificationService.__new__(NotificationService)
    svc._notification_stats = NotificationStats()
    svc._service_lock = threading.Lock()
    svc._message_lock = threading.Lock()
    svc._pending_messages = []
    svc.get_channel = lambda cid: channels.get(cid)
    svc._is_rate_limited = lambda ch: False
    svc._send_to_channel = send_fn
    svc._history_records = []
    svc._add_to_history = lambda msg, success, error_message=None: svc._history_records.append(
        (msg.status, dict(msg.channel_results)))
    return svc


class _Ch:
    def __init__(self, t):
        self.notification_type = t
        self.enabled = True
        self.send_count = 0
        self.last_sent = None
        self.config = {}


def test_partial_retry_only_failed_channels():
    from core.services.notification_service import AlertMessage, AlertLevel, NotificationType
    channels = {'desktop': _Ch(NotificationType.DESKTOP), 'email': _Ch(NotificationType.EMAIL)}
    svc = _svc(channels, lambda msg, ch: ch.notification_type == NotificationType.DESKTOP)
    msg = AlertMessage(message_id='m1', rule_id='r', title='t', content='c',
                       alert_level=AlertLevel.INFO, channels=['desktop', 'email'])
    assert svc._send_message_internal(msg) is False
    assert svc._pending_messages == [msg]
    assert msg.channels == ['email']  # 只重发失败渠道


def test_all_success_sent_and_same_type_counted_twice():
    from core.services.notification_service import AlertMessage, AlertLevel, NotificationType, AlertStatus
    channels = {'e1': _Ch(NotificationType.EMAIL), 'e2': _Ch(NotificationType.EMAIL)}
    svc = _svc(channels, lambda msg, ch: True)
    msg = AlertMessage(message_id='m2', rule_id='r', title='t', content='c',
                       alert_level=AlertLevel.INFO, channels=['e1', 'e2'])
    assert svc._send_message_internal(msg) is True
    assert msg.status == AlertStatus.SENT
    assert svc._notification_stats.email_sent == 2


def test_missing_channel_recorded_not_silent():
    from core.services.notification_service import AlertMessage, AlertLevel, NotificationType
    svc = _svc({}, lambda msg, ch: True)
    msg = AlertMessage(message_id='m3', rule_id='r', title='t', content='c',
                       alert_level=AlertLevel.INFO, channels=['nope'])
    assert svc._send_message_internal(msg) is False
    assert msg.channel_results['nope']['status'] == 'skipped'


def test_sound_silent_not_played():
    from core.services.notification_service import (
        NotificationService, AlertMessage, AlertLevel, NotificationType)
    svc = NotificationService.__new__(NotificationService)
    ch = _Ch(NotificationType.SOUND)
    ch.config = {'info_sound': '静音'}
    msg = AlertMessage(message_id='m4', rule_id='r', title='t', content='c',
                       alert_level=AlertLevel.INFO, channels=['sound'])
    # Linux aplay 路径不走 beep;静音语义至少在 Windows 分支成立,
    # 本机无声卡时 aplay 非零退出也必须 False,不得假成功
    assert svc._send_sound_notification(msg, ch) is False


def test_batch_empty_and_unknown_backend_raise():
    import pytest
    try:
        from gui.widgets.trading_widget import TradingWidget
    except ImportError as e:
        pytest.skip(f"Qt系统库缺失无法导入trading_widget: {e}")
    w = TradingWidget.__new__(TradingWidget)
    with pytest.raises(ValueError):
        w.run_batch_analysis([], ['s'], [{}])
    with pytest.raises(ValueError):
        w.run_batch_analysis(['600519'], ['s'], [{}], distributed_backend='celery')
    with pytest.raises(ValueError):
        w.run_batch_analysis(['600519'], ['s'], [{}], distributed_backend='spark')


def test_pattern_seed_success_rate_not_fabricated():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    for f in ('core/unified_indicator_service.py', 'db/complete_database_init.py'):
        assert 'success_rate REAL DEFAULT 0.7' not in (root / f).read_text()
