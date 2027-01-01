"""插件/服务审计修复回归:盘口戳/身份互核/资金流/FMP/Webhook/禁用复活/
退市复活/告警历史原子写/限流单调时钟/舆情面板假中性。"""
import asyncio
import contextlib
import json
import os
import sqlite3
import threading
import time
import types
from collections import deque
from datetime import date, datetime, timedelta

import pandas as pd
import pytest
from loguru import logger


def test_crypto_depth_timestamp_flags():
    from plugins.data_sources.crypto._kline_validation import depth_timestamp_flags
    now = time.time()
    assert depth_timestamp_flags(int(now * 1000), now=now)['timestamp_status'] == 'fresh'
    stale = depth_timestamp_flags(int((now - 61) * 1000), now=now)
    assert stale['stale'] and stale['degraded']
    future = depth_timestamp_flags(int((now + 6) * 1000), now=now)
    assert future['stale'] and future['timestamp_status'] == 'future'
    for raw in (None, 0, '', True, 'bad'):
        flags = depth_timestamp_flags(raw, now=now)
        assert flags['stale_unknown'] and flags['degraded']
    from plugins.data_sources.crypto.okx_plugin import OKXPlugin
    p = OKXPlugin.__new__(OKXPlugin)
    p.config = {'api_endpoints': {'books': '/b'}}; p.logger = logger; p.last_error = None
    p._request = lambda *a, **k: {'code': '0', 'data': [
        {'bids': [['100', '1']], 'asks': [['101', '1']]}]}
    out = p.get_market_depth('BTC-USDT')
    assert out['timestamp'] is None and out['stale_unknown'] and out['degraded']


def test_signal_aggregator_identity_and_date_aliases():
    from core.services.integrated_signal_aggregator_service import TETDataProvider as T
    today = date.today().isoformat()
    old = (date.today() - timedelta(days=60)).isoformat()
    ok = pd.DataFrame({'date': [today], 'code': ['600000.SH'], 'symbol': ['600000']})
    assert T._source_problem('kline_data', ok, '600000') is None
    assert T._source_problem('kline_data', pd.DataFrame({'date': [today]}),
                             '600000') == 'identity_unverifiable'
    alias = pd.DataFrame({'date': [today], 'trade_date': [old], 'code': ['600000']})
    assert T._source_problem('kline_data', alias, '600000') is not None
    empty_row = pd.DataFrame({'date': [today, today], 'code': ['600000', None]})
    assert T._source_problem('kline_data', empty_row, '600000') == 'identity_unverifiable'
    assert T._source_problem('realtime_data', {'as_of': today},
                             '600000') == 'identity_unverifiable'


def _em_plugin(session):
    from plugins.data_sources.stock.eastmoney_plugin import EastMoneyStockPlugin
    em = EastMoneyStockPlugin.__new__(EastMoneyStockPlugin)
    em.config = {'base_url': 'https://x', 'timeout': 5}
    em.logger = logger; em.timeout = 5; em.session = session
    return em


def _resp(payload):
    class R:
        status_code = 200
        def raise_for_status(self): pass
        def iter_content(self, chunk_size=8192):
            yield json.dumps(payload).encode()
    return R()


def test_eastmoney_sector_pagination_and_unknown_market(monkeypatch):
    monkeypatch.setattr(time, 'sleep', lambda s: None)
    calls = []
    class Sess:
        def get(self, url, params=None, timeout=None, stream=None):
            calls.append(params['pn'])
            if params['pn'] == 1:
                diff = [{'f12': f'BK{i}', 'f14': f's{i}', 'f62': 1,
                         'f124': int(time.time())} for i in range(100)]
            else:
                diff = [{'f12': f'BK{i}', 'f14': f's{i}', 'f62': 1,
                         'f124': int(time.time())} for i in range(100, 150)]
            return _resp({'data': {'total': 150, 'diff': diff}})
    em = _em_plugin(Sess())
    df = em.get_sector_fund_flow_data()
    assert len(df) == 150 and calls == [1, 2]
    assert df.attrs['partial'] is False and df.attrs['as_of']
    calls.clear()
    out = em.get_individual_fund_flow_data('999999')
    assert out.empty and out.attrs['degraded'] and calls == []  # 未知市场不发请求


def test_eastmoney_individual_identity_and_bad_rows():
    class Sess:
        def get(self, url, params=None, timeout=None, stream=None):
            assert params['secid'] == '1.600000'
            return _resp({'data': {'code': '600000', 'market': 1, 'klines': [
                '2026-12-31,1,2,3,4,5,0.1,0.2,0.3,0.4,0.5,10,1.0',
                '2026-12-30,1,2,3,4,5,0.1,0.2,0.3,0.4,0.5,10,1.0',
                '2026-12-30,9,9,9,9,9,9,9,9,9,9,9,9',
                '2999-01-01,1,2,3,4,5,0.1,0.2,0.3,0.4,0.5,10,1.0', 'bad']}})
    df = _em_plugin(Sess()).get_individual_fund_flow_data('600000.SH')
    assert list(df['date']) == ['2026-12-30', '2026-12-31']
    assert df.attrs['degraded'] and df.attrs['duplicate_count'] == 1
    assert df.attrs['future_row_count'] == 1 and df.attrs['bad_row_count'] == 1
    assert df.attrs['out_of_order'] is True


def test_fmp_skips_bad_rows_strict_identity(monkeypatch):
    from plugins.sentiment_data_sources import fmp_sentiment_plugin as m
    fp = m.FMPSentimentPlugin.__new__(m.FMPSentimentPlugin)
    fp.get_config = lambda k, d=None: {'request_timeout': 5, 'retry_times': 0}.get(k, d)
    fp._safe_log = lambda *a, **k: None
    today = date.today().isoformat()
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    rows = [
        {'date': today, 'stocktwitsBullishPercent': 60, 'change': 1.5},
        {'symbol': 'AAPL', 'date': today, 'stocktwitsBullishPercent': None, 'change': 1},
        {'symbol': 'AAPL', 'date': today, 'stocktwitsBullishPercent': 70},
        {'symbol': 'AAPL', 'date': yesterday, 'stocktwitsBullishPercent': 55,
         'change': -0.5, 'stocktwitsBearishPercent': 45},
    ]
    monkeypatch.setattr(m.requests, 'get', lambda *a, **k: _resp(rows))
    out = fp._fetch_real_fmp_data('k', ['AAPL'])
    assert len(out) == 1 and out[0].value == 55.0 and out[0].score == 0.0
    assert out[0].metadata['skipped_row_count'] == 3
    assert fp.last_skipped_row_counts == {'AAPL': 3}


def test_bettafish_webhook_ssrf_and_2xx(monkeypatch):
    from core.services.bettafish_advanced_monitoring_service import WebhookAlertChannel
    import core.security.url_validator as uv
    alert = types.SimpleNamespace(
        alert_id='a1', severity=types.SimpleNamespace(value='warning'),
        component='c', metric_name='m', current_value=1.0, threshold_value=2.0,
        message='x', timestamp=datetime.now())
    ch = WebhookAlertChannel('http://127.0.0.1:9/hook',
                             headers={'Authorization': 'Bearer s'})
    assert asyncio.run(ch.send_alert(alert)) is False  # strict 拦截回环
    seen = {}
    def fake(url, method, headers, body, timeout, mode, max_bytes):
        seen.update(timeout=timeout, mode=mode, max_bytes=max_bytes)
        return 201, b'ok'
    monkeypatch.setattr(uv, 'safe_http_request', fake)
    ch2 = WebhookAlertChannel('https://example.com/hook', timeout=5)
    assert asyncio.run(ch2.send_alert(alert)) is True  # 201 判送达
    assert seen == {'timeout': 5.0, 'mode': 'strict', 'max_bytes': 1024 * 1024}


def test_disabled_plugins_not_revived_by_noarg_reinit():
    from plugins.data_sources.stock.baostock_plugin import BaostockPlugin
    bp = BaostockPlugin.__new__(BaostockPlugin)
    bp.logger = logger; bp._login_error = None; bp._is_connected_flag = False
    assert bp.initialize({'enabled': False}) is False
    assert bp.initialize() is False and bp._enabled is False
    assert bp.connect() is False
    assert bp.get_kdata('600000').attrs['error'] == 'plugin_disabled'
    from plugins.data_sources.stock.akshare_plugin import AKSharePlugin
    ak = AKSharePlugin.__new__(AKSharePlugin)
    ak.logger = logger; ak.config = {}; ak.initialized = False; ak.cache_duration = 300
    assert ak.initialize({'bogus': 1}) is False
    assert ak.initialize({'enabled': 'false'}) is False
    assert ak.initialize() is False and ak._enabled is False
    from plugins.data_sources.stock.eastmoney_plugin import EastMoneyStockPlugin
    em = EastMoneyStockPlugin()
    assert em.initialize({'bogus': 1}) is False
    assert em.initialize({'enabled': False}) is False
    assert em.initialize() is False and em._enabled is False
    assert em.connect() is False


def test_add_stock_identity_market_and_delisted_revive():
    from core.services.unified_data_manager import UnifiedDataManager
    udm = UnifiedDataManager.__new__(UnifiedDataManager)
    udm.duckdb_available = False; udm.duckdb_operations = None
    udm._cache_data = lambda k, v: None
    udm.invalidate_stock_info_cache = lambda: None
    udm._get_cached_data = lambda k: None
    conn = sqlite3.connect(':memory:', check_same_thread=False)
    conn.executescript(
        "CREATE TABLE stocks(code TEXT PRIMARY KEY,name TEXT,market TEXT,"
        "industry TEXT,list_date TEXT,delist_date TEXT,status TEXT);"
        "INSERT INTO stocks VALUES('600000','x','SH',NULL,NULL,'2020-01-01','delisted');")
    class FA:
        def get_connection(self): return contextlib.nullcontext(conn)
    udm.db_access = FA(); udm._db_lock = threading.RLock()
    assert udm.add_stock({'code': '600001', 'symbol': '000001',
                          'market': 'SZ', 'status': 'active'}) is False
    assert udm.add_stock({'code': '600001', 'market': 'SZ',
                          'status': 'active'}) is False
    assert udm.add_stock({'code': '600000', 'status': 'active'}) is False
    assert conn.execute("SELECT status FROM stocks WHERE code='600000'"
                        ).fetchone()[0] == 'delisted'
    assert udm.add_stock({'code': '600000', 'status': 'active',
                          'revive_delisted': True}) is True
    assert udm.add_stock({'code': '000001', 'ts_code': '000001.SZ',
                          'market': 'SZ', 'status': 'active'}) is True


def test_alert_history_concurrent_atomic_and_corrupt_quarantine(tmp_path):
    from core.services.alert_event_handler import AlertEventHandler
    from core.services.alert_deduplication_service import AlertLevel
    path = str(tmp_path / 'alert_history.json')
    handlers = []
    for _ in range(2):
        h = AlertEventHandler.__new__(AlertEventHandler)
        h.alert_history_file = path
        handlers.append(h)
    def mk(i):
        return types.SimpleNamespace(timestamp=datetime.now(), level=AlertLevel.WARNING,
                                     category='c', message=f'm{i}', is_resolved=False)
    threads = [threading.Thread(
        target=lambda n=n: [handlers[n % 2]._save_alert_to_file(mk(n * 50 + i))
                            for i in range(50)]) for n in range(8)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert len(json.load(open(path))['history']) == 400
    with open(path, 'w') as f:
        f.write('{bad json')
    handlers[0]._save_alert_to_file(mk(999))
    assert json.load(open(path))['history'][0]['message'] == 'm999'
    assert any('.corrupt-' in name for name in os.listdir(tmp_path))


def test_rate_limiters_monotonic_window():
    from core.services.network_service import RateLimiter, RateLimitConfig
    rl = RateLimiter(RateLimitConfig(requests_per_second=100,
                                     requests_per_minute=2, burst_size=100))
    rl.requests = deque([time.time() + 3600] * 2)  # 未来墙钟戳不锁死
    assert rl.can_proceed() is True and len(rl.requests) == 0
    from distributed_node.api import routes
    routes._rate_store['9.9.9.9'] = [time.time() + 3600] * 100
    assert routes._rate_limit_ok('9.9.9.9') is True
    routes._rate_store.pop('9.9.9.9', None)
    from plugins.data_sources.utils.retry_helper import GlobalRateLimiter
    g = GlobalRateLimiter(0.05)
    t0 = time.monotonic(); g.wait(); g.wait()
    assert time.monotonic() - t0 >= 0.05


def test_sentiment_panel_no_fake_neutral_offscreen():
    # offscreen 真构造:无数据四仪表标签未评估,不冒充中性零
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    pytest.importorskip('PyQt5')
    from PyQt5.QtWidgets import QApplication, QLabel
    app = QApplication.instance() or QApplication([])
    from gui.widgets.bettafish_dashboard.sentiment_monitor_panel import (
        SentimentMonitorPanel)
    panel = SentimentMonitorPanel()
    try:
        texts = [lb.text() for lb in panel.findChildren(QLabel)]
        assert texts.count('未评估') >= 4
        assert not any(t.strip() in ('0', '0.0', '50', '50.0') for t in texts)
    finally:
        panel.deleteLater()
