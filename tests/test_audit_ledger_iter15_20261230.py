"""台账迭代15回归:批量假完成/收藏假持久化/通知回执编造/confidence先验标注。"""
import json
import os


def test_batch_safe_returns_error_dict_not_none():
    from gui.enhanced_batch_analysis_methods import EnhancedBatchAnalysisMixin
    m = EnhancedBatchAnalysisMixin.__new__(EnhancedBatchAnalysisMixin)
    def boom(stock, strategy):
        raise RuntimeError('数据源挂了')
    m._run_real_backtest_analysis = boom
    r = m._run_real_backtest_analysis_safe({'code': '600519', 'name': '茅台'}, 'ma')
    assert r is not None and '数据源挂了' in r['error']
    assert r['return_rate'] is None


def test_favorites_persist_to_disk_and_reload(tmp_path, monkeypatch):
    f = tmp_path / 'favorites.json'
    monkeypatch.setenv('FACTOR_FAVORITES_FILE', str(f))
    from core.services.stock_service import StockService
    svc = StockService.__new__(StockService)
    svc._config = {}
    svc._favorites = {'600519', '000001'}
    svc._stock_manager = None
    assert svc._save_favorites() is True
    assert json.loads(f.read_text())['favorites'] == ['000001', '600519']
    svc2 = StockService.__new__(StockService)
    svc2._config = {}
    svc2._favorites = set()
    svc2._stock_manager = None
    svc2._load_favorites()
    assert svc2._favorites == {'600519', '000001'}


def test_favorites_save_failure_returns_false(tmp_path, monkeypatch):
    # 父路径是文件, mkdir 必失败 -> 不报成功
    blocker = tmp_path / 'blocker'
    blocker.write_text('x')
    monkeypatch.setenv('FACTOR_FAVORITES_FILE', str(blocker / 'favorites.json'))
    from core.services.stock_service import StockService
    svc = StockService.__new__(StockService)
    svc._config = {}
    svc._favorites = {'600519'}
    svc._stock_manager = None
    assert svc._save_favorites() is False


def test_notification_sent_not_delivered_and_category_actual():
    from core.services.notification_service import (
        NotificationService, AlertMessage, AlertLevel, NotificationType)
    svc = NotificationService.__new__(NotificationService)
    import threading
    from core.services.notification_service import NotificationStats
    svc._notification_stats = NotificationStats()
    svc._service_lock = threading.Lock()
    svc._message_lock = threading.Lock()
    svc._pending_messages = []
    svc._history = []
    # 桌面成功、邮件失败:email_sent 不得 +1,delivered 不得编造
    class Ch:
        def __init__(self, t):
            self.notification_type = t
            self.enabled = True
            self.send_count = 0
            self.last_sent = None
    channels = {'desktop': Ch(NotificationType.DESKTOP),
                'email': Ch(NotificationType.EMAIL)}
    svc.get_channel = lambda cid: channels.get(cid)
    svc._is_rate_limited = lambda ch: False
    svc._send_to_channel = lambda msg, ch: ch.notification_type == NotificationType.DESKTOP
    svc._add_to_history = lambda msg, success, error_message=None: None
    msg = AlertMessage(message_id='m1', rule_id='r1', title='t', content='c',
                       alert_level=AlertLevel.INFO, channels=['desktop', 'email'])
    # 迭代16:部分成功记PARTIAL且返回False(失败渠道入队只重发失败的)
    assert svc._send_message_internal(msg) is False
    from core.services.notification_service import AlertStatus
    assert msg.status == AlertStatus.PARTIAL
    assert msg.channel_results['desktop']['status'] == 'sent'
    assert msg.channel_results['email']['status'] == 'failed'
    st = svc._notification_stats
    assert st.total_sent == 1 and st.total_delivered == 0
    assert st.desktop_sent == 1 and st.email_sent == 0
    assert msg.delivered_time is None and msg.sent_time is not None
    assert st.avg_delivery_time is None

