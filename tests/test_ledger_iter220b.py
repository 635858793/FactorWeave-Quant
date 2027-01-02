# -*- coding: utf-8 -*-
"""迭代220 B路回归:钉钉回执重复键/现价新鲜互核/GUI身份别名/
情绪时间别名/功能控制摘要重置容量/负缓存结构化键/DiskCache墓碑/
导入JSON限大小。

口径披露:
- 现价新鲜上限 15 分钟(对齐 AssetService),历史收盘只标最近收盘价。
- 情绪/技术缺源时间仍产信号但标 stale_unknown/degraded,聚合不产 fresh。
- 配置上限:告警/系统/功能文件 1MiB,区间统计 256KiB,
  单功能 config 序列化 64KiB/256 键;DiskCache 索引 64MiB,
  墓碑 16MiB/5万条。
GUI offscreen,未真跑界面交互。
"""
import asyncio
import json
import os
import sys
import types
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import pandas as pd
import pytest


def _app():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


# ---- 1 钉钉回执重复键 ----
def _dingtalk_notification(body):
    from core.services.notification_service import (
        NotificationService, AlertMessage, NotificationChannel)
    svc = NotificationService.__new__(NotificationService)
    msg = AlertMessage.__new__(AlertMessage)
    msg.title, msg.content, msg.metadata = 't', 'c', {}
    ch = NotificationChannel.__new__(NotificationChannel)
    ch.config = {'webhook_url': 'https://example.com/hook'}

    class Resp:
        def getcode(self):
            return 200

        def read(self, n=-1):
            return body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    with patch('core.security.url_validator.safe_urlopen',
               return_value=Resp()):
        return svc._send_dingtalk_notification(msg, ch)


def _dingtalk_external(body):
    from core.services.external_alert_channels_service import (
        DingTalkAlertChannel, AlertMessage)
    chan = DingTalkAlertChannel('https://example.com/hook')
    alert = AlertMessage('a1', 'comp', 'm', 1, 2, 'info', 'hi',
                         datetime.now())
    with patch('core.services.external_alert_channels_service.'
               '_assert_webhook_url_safe', return_value=True), \
            patch('core.security.url_validator.safe_http_request',
                  side_effect=lambda *a, **k: (200, body)):
        return asyncio.run(chan.send_alert(alert))


@pytest.mark.parametrize('send', [_dingtalk_notification, _dingtalk_external])
def test_dingtalk_dup_errcode_not_washed_to_success(send):
    assert send(b'{"errcode": 310000, "errmsg": "bad", "errcode": 0}') \
        is False
    assert send(b'{"errcode": 0, "errmsg": "ok"}') is True
    assert send(b'{"errcode": 310000, "errmsg": "bad"}') is False
    assert send(b'["errcode", 0]') is False  # 非 dict 回执 fail-closed
    assert send(b'{"errcode": "0"}') is False


# ---- 2 现价只认新鲜身份互核实时 quote ----
def _trading_widget():
    _app()
    from PyQt5.QtCore import QObject
    from PyQt5.QtWidgets import QWidget
    if 'gui.widgets.trading_widget' not in sys.modules:
        stub = types.ModuleType('PyQt5.QtWebEngineWidgets')
        stub.QWebEngineView = QWidget
        sys.modules.setdefault('PyQt5.QtWebEngineWidgets', stub)
    from gui.widgets.trading_widget import TradingWidget
    w = TradingWidget.__new__(TradingWidget)
    QObject.__init__(w)
    w.current_stock = '600000'
    w.current_positions = []
    return w


def _fresh_quote(**over):
    q = {'symbol': '600000.SH', 'stock_code': '600000', 'price': 10.5,
         'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
    q.update(over)
    return q


def test_validate_fresh_quote_gates():
    _trading_widget()
    from gui.widgets.trading_widget import _validate_fresh_quote as v
    assert v('600000', _fresh_quote()) == 10.5
    # 陈旧/未来/无时间/错票/身份冲突
    old = (datetime.now() - timedelta(hours=2)).strftime('%Y-%m-%d %H:%M:%S')
    assert v('600000', _fresh_quote(timestamp=old)) is None
    assert v('600000', {k: val for k, val in _fresh_quote().items()
                        if k != 'timestamp'}) is None
    assert v('600000', _fresh_quote(symbol='000001')) is None
    assert v('600000', _fresh_quote(code='000001')) is None
    # 价格别名冲突/时间别名冲突/degraded/只有 close
    assert v('600000', _fresh_quote(current_price=99.0)) is None
    assert v('600000', _fresh_quote(
        datetime=(datetime.now() - timedelta(days=1)).strftime(
            '%Y-%m-%d %H:%M:%S'))) is None
    assert v('600000', _fresh_quote(degraded=True)) is None
    q = _fresh_quote()
    q['close'] = q.pop('price')
    assert v('600000', q) is None


def test_current_price_history_close_not_current(monkeypatch):
    w = _trading_widget()
    asset = MagicMock()
    asset.get_real_time_data.return_value = {'600000': None}
    asset.get_historical_data.return_value = pd.DataFrame({
        'symbol': ['600000'], 'date': ['2026-12-31'], 'close': [11.11]})
    container = MagicMock()
    container.resolve.return_value = asset
    monkeypatch.setattr('core.containers.get_service_container',
                        lambda: container)
    monkeypatch.setattr(
        'core.services.unified_data_manager.get_unified_data_manager',
        lambda: None)
    assert w._get_current_price() is None  # 历史收盘不冒充现价
    ref = w._get_last_close_price()
    assert ref == {'price': 11.11, 'date': '2026-12-31',
                   'label': '最近收盘价'}
    assert '最近收盘价' in w._no_fresh_price_text('买入')
    # 新鲜实时 quote 放行
    asset.get_real_time_data.return_value = {'600000': _fresh_quote()}
    assert w._get_current_price() == 10.5
    # 陈旧实时 quote 不放行也不回落历史
    asset.get_real_time_data.return_value = {'600000': _fresh_quote(
        timestamp=(datetime.now() - timedelta(hours=1)).strftime(
            '%Y-%m-%d %H:%M:%S'))}
    assert w._get_current_price() is None


def test_position_refresh_failure_shows_stale_no_old_value():
    w = _trading_widget()
    w.current_positions = [{'stock_code': '600000', 'stock_name': 'x',
                            'quantity': 100, 'cost': 9.0,
                            'current_price': 10.0}]
    w.isVisible = lambda: True
    w._get_current_price = lambda stock_code=None: None
    cells = {}

    class FakeTable:
        def setRowCount(self, n):
            pass

        def setItem(self, r, c, item):
            cells[(r, c)] = item.text()

        def resizeColumnsToContents(self):
            pass

    w.position_table = FakeTable()
    w._refresh_all_positions_prices()
    assert w.current_positions[0]['current_price'] is None
    assert w.current_positions[0]['price_stale'] is True
    assert cells[(0, 4)] == '陈旧'


# ---- 3 GUI 身份别名冲突 ----
def test_backtest_identity_alias_conflict_rejected():
    _app()
    from gui.widgets.backtest_widget import _resolve_backtest_stock_code
    assert _resolve_backtest_stock_code(
        {'stock_code': '600000', 'symbol': '600000.SH'})[0] == '600000'
    code, err = _resolve_backtest_stock_code(
        {'stock_code': '600000', 'symbol': '000001'})
    assert code is None and '冲突' in err
    assert _resolve_backtest_stock_code({'stock_code': 600000})[0] is None
    assert _resolve_backtest_stock_code({})[0] is None


def test_backtest_start_conflict_no_fetch():
    _app()
    from PyQt5.QtCore import QObject
    from gui.widgets.backtest_widget import ProfessionalBacktestWidget
    w = ProfessionalBacktestWidget.__new__(ProfessionalBacktestWidget)
    QObject.__init__(w)
    w._is_closing = False
    w.progress = []
    w.control_panel = types.SimpleNamespace(
        update_progress=lambda *a: w.progress.append(a))
    w._get_stock_data = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError('冲突身份不得取数'))
    w.start_backtest({'stock_code': '600000', 'symbol': '000001',
                      'period': '日线'})
    assert w.progress[-1][1] == '回测未启动'
    assert '冲突' in w.progress[-1][2]


def test_import_normalize_identity_conflict_quarantined():
    _app()
    from gui.widgets.enhanced_data_import_widget import (
        _normalize_stock_rows)
    out, dropped = _normalize_stock_rows([
        {'code': '600000', 'symbol': '600000.SH', 'name': '浦发'},
        {'code': '600000', 'symbol': '000001', 'name': '串号'},
        {'code': 1, 'name': '前导零丢失'},
        {'code': '000001', 'symbol': float('nan'), 'name': '平安'},
        '000002',
        {'name': '无身份'},
    ])
    assert [r['code'] for r in out] == ['600000', '000001', '000002']
    assert dropped == 3


# ---- 4 情绪时间别名 ----
def test_sentiment_missing_time_stale_unknown_not_fresh():
    _app()
    from gui.widgets.signal_aggregator import SentimentSignalDetector
    det = SentimentSignalDetector()
    sigs = det.detect_signals({'fear_greed_index': 90})
    assert sigs and sigs[0].stale is True and sigs[0].degraded is True
    assert sigs[0].data_timestamp_status == 'stale_unknown'
    assert sigs[0].details['data_timestamp'] is None
    # 新鲜源时间放行 fresh
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    sigs = det.detect_signals({'fear_greed_index': 90, 'timestamp': now,
                               'date': now[:10]})
    assert sigs and sigs[0].data_timestamp_status == 'fresh'
    assert sigs[0].stale is False
    # 陈旧源时间标 stale
    old = (datetime.now() - timedelta(days=2)).strftime('%Y-%m-%d %H:%M:%S')
    sigs = det.detect_signals({'fear_greed_index': 90, 'timestamp': old})
    assert sigs and sigs[0].data_timestamp_status == 'stale'


def test_sentiment_time_alias_conflict_rejected():
    _app()
    from gui.widgets.signal_aggregator import SentimentSignalDetector
    det = SentimentSignalDetector()
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    assert det.detect_signals(
        {'fear_greed_index': 90, 'timestamp': '2020-01-01 00:00:00',
         'datetime': now}) == []
    assert det.detect_signals(
        {'fear_greed_index': 90, 'timestamp': '垃圾',
         'datetime': now}) == []
    # 等价别名不误杀
    assert det.detect_signals(
        {'fear_greed_index': 90, 'timestamp': now, 'datetime': now})


def test_aggregator_missing_source_time_alert_stale():
    _app()
    from gui.widgets.signal_aggregator import SignalAggregator
    agg = SignalAggregator()
    alerts = agg.process_data(
        pd.DataFrame({'close': [1.0, 2.0, 3.0]}), {'rsi': 90},
        {'fear_greed_index': 90})
    assert alerts
    assert all(a.stale and a.degraded for a in alerts)
    assert any('stale_unknown' in (a.stale_reason or '') for a in alerts)
    stats = agg.get_signal_statistics()
    assert stats['fresh_signals'] == 0
    assert stats['degraded_signals'] == stats['recent_signals']


# ---- 5 功能控制 ----
def test_feature_summary_maintenance_and_fake_enabled(tmp_path):
    from core.services.feature_control_service import (
        FeatureControlService, FeatureStatus)
    svc = FeatureControlService(str(tmp_path / 'f.json'))
    svc.features['bettafish'].status = FeatureStatus.MAINTENANCE
    svc.features['smart_recommendation'].status = FeatureStatus.ENABLED
    # 依赖未满足:status enabled 不等于真启用
    assert svc.is_feature_enabled('smart_recommendation') is False
    summ = svc.get_feature_status_summary()
    assert summ['maintenance_features'] == 1
    assert summ['status_enabled_features'] >= 1
    assert summ['enabled_features'] == len(svc.get_enabled_features())
    total = (summ['status_enabled_features'] + summ['disabled_features']
             + summ['unavailable_features'] + summ['maintenance_features'])
    assert total == summ['total_features']
    assert summ['config_degraded'] is False


def test_feature_reset_restores_config_and_checks_deps(tmp_path):
    from core.services.feature_control_service import (
        FeatureControlService, FeatureStatus)
    svc = FeatureControlService(str(tmp_path / 'f.json'))
    svc.features['bettafish'].config['max_concurrent_analyses'] = 999
    svc.features['bettafish'].status = FeatureStatus.MAINTENANCE
    assert svc.reset_to_defaults('bettafish') is True
    assert svc.features['bettafish'].config[
        'max_concurrent_analyses'] == 10
    # 依赖未满足不盖 ENABLED
    assert svc.features['bettafish'].status == FeatureStatus.UNAVAILABLE
    assert svc.is_feature_enabled('bettafish') is False
    # 依赖满足时真启用
    svc.available_dependencies = {'event_bus', 'data_provider'}
    assert svc.reset_to_defaults('bettafish') is True
    assert svc.features['bettafish'].status == FeatureStatus.ENABLED
    assert svc.is_feature_enabled('bettafish') is True
    assert svc.reset_to_defaults('nope') is False


def test_feature_update_config_capacity(tmp_path):
    from core.services.feature_control_service import FeatureControlService
    svc = FeatureControlService(str(tmp_path / 'f.json'))
    assert svc.update_feature_config(
        'bettafish', {'blob': 'x' * 100000}) is False
    assert 'blob' not in svc.features['bettafish'].config
    assert svc.update_feature_config('bettafish', '垃圾') is False
    assert svc.update_feature_config('bettafish', {}) is False
    assert svc.update_feature_config(
        'bettafish', {'x': float('nan')}) is False
    assert svc.update_feature_config(
        'bettafish', {f'k{i}': i for i in range(300)}) is False
    assert svc.update_feature_config(
        'bettafish', {'max_concurrent_analyses': 5}) is True
    assert svc.features['bettafish'].config[
        'max_concurrent_analyses'] == 5


# ---- 6 负缓存结构化键 ----
@pytest.mark.parametrize('mod,cls', [
    ('index_service', 'IndexService'),
    ('fund_service', 'FundService'),
    ('bond_service', 'BondService'),
])
def test_negative_cache_no_concat_collision(mod, cls):
    m = __import__(f'core.services.{mod}', fromlist=[cls])
    svc = getattr(m, cls)()
    svc._initialized = True
    calls = []

    class FakeUDM:
        def get_kline_data(self, **kw):
            calls.append(kw)
            return pd.DataFrame()

    svc._unified_data_manager = FakeUDM()
    # 裸拼接下 ('X|D','1') 与 ('X','D|1') 同键,结构化键须区分
    svc.get_kline_data('X|D', period='1', count=365)
    df = svc.get_kline_data('X', period='D|1', count=365)
    assert df.attrs.get('error') != 'negative_cached'
    assert len(calls) == 2
    # 同元组二次命中负缓存不重查
    df = svc.get_kline_data('X|D', period='1', count=365)
    assert df.attrs.get('error') == 'negative_cached'
    assert len(calls) == 2
    # clear_cache 精确清该标的负缓存,不误清碰撞元组
    svc.clear_cache('X|D')
    svc.get_kline_data('X|D', period='1', count=365)
    assert len(calls) == 3
    df = svc.get_kline_data('X', period='D|1', count=365)
    assert df.attrs.get('error') == 'negative_cached'


# ---- 7 DiskCache 墓碑 ----
def test_diskcache_cross_instance_ghost_not_revived(tmp_path):
    from core.services.cache_service import DiskCache, CacheConfig
    cfg = CacheConfig()
    a = DiskCache(cfg, cache_dir=str(tmp_path))
    assert a.set('k1', 'v1') is True
    stale = DiskCache(cfg, cache_dir=str(tmp_path))
    assert stale.get('k1') == 'v1'
    assert a.delete('k1') is True
    # 陈旧实例保存其他键不得复活 k1
    assert stale.set('k2', 'v2') is True
    assert 'k1' not in stale._index
    assert stale.get('k1') is None
    fresh = DiskCache(cfg, cache_dir=str(tmp_path))
    assert set(fresh._index) == {'k2'}
    assert fresh.get('k2') == 'v2'
    # 删除后合法重写放行
    assert stale.set('k1', 'v1-new') is True
    assert DiskCache(cfg, cache_dir=str(tmp_path)).get('k1') == 'v1-new'


def test_diskcache_dup_key_index_fail_closed(tmp_path):
    from core.services.cache_service import DiskCache, CacheConfig
    (tmp_path / 'index.json').write_text(
        '{"k": {"created_at": "2020-01-01T00:00:00", "ttl": 999999,'
        ' "size": 1}, "k": {"created_at": "2999-01-01T00:00:00",'
        ' "ttl": 999999, "size": 2}}')
    dc = DiskCache(CacheConfig(), cache_dir=str(tmp_path))
    assert dc._index == {}
    assert getattr(dc, '_index_corrupt', False) is True
    assert dc.set('k', 'v') is True
    assert dc.get('k') == 'v'


def test_diskcache_oversize_index_and_corrupt_tombstone(tmp_path,
                                                         monkeypatch):
    from core.services.cache_service import DiskCache, CacheConfig
    monkeypatch.setattr(DiskCache, '_INDEX_MAX_BYTES', 64)
    (tmp_path / 'index.json').write_text(json.dumps(
        {'k': {'created_at': '2026-01-01T00:00:00', 'size': 1,
               'pad': 'x' * 200}}))
    dc = DiskCache(CacheConfig(), cache_dir=str(tmp_path))
    assert dc._index == {}
    monkeypatch.undo()
    dc = DiskCache(CacheConfig(), cache_dir=str(tmp_path))
    assert dc.set('a', 1) is True
    (tmp_path / 'index_tombstones.json').write_text(
        '{"a": 1, "a": 2}')  # 重复键墓碑损坏
    assert dc._save_index() is False  # fail-closed 不保存防复活


# ---- 8 导入 JSON 限大小 ----
def test_strict_json_load_file_capped(tmp_path):
    from core.strict_json import strict_json_load_file
    p = tmp_path / 'c.json'
    p.write_text(json.dumps({'a': 'x' * 1000}))
    assert strict_json_load_file(p, 4096)['a'] == 'x' * 1000
    with pytest.raises(ValueError, match='过大'):
        strict_json_load_file(p, 100)
    p.write_text('{"a": 1, "a": 2}')
    with pytest.raises(ValueError, match='重复键'):
        strict_json_load_file(p, 4096)


def test_external_alert_import_oversize_rejected(tmp_path):
    from core.services.external_alert_config_persistence import (
        ExternalAlertConfigPersistence, MAX_CONFIG_BYTES)
    p = ExternalAlertConfigPersistence(config_dir=str(tmp_path / 'cfg'))
    big = tmp_path / 'big.json'
    big.write_text(json.dumps({'email': {'blob': 'x' * (MAX_CONFIG_BYTES)}}))
    assert p.import_config(str(big)) is False
    assert p.last_load_degraded is True
    ok = tmp_path / 'ok.json'
    ok.write_text(json.dumps({'email': {'host': 'smtp.example.com'}}))
    assert p.import_config(str(ok)) is True
    assert p.load_all_configs()['email']['host'] == 'smtp.example.com'


def test_interval_settings_oversize_fallback_default(tmp_path, monkeypatch):
    _app()
    import gui.dialogs.interval_stat_settings_dialog as dlg
    big = tmp_path / 'settings.json'
    big.write_text(json.dumps({'pad': 'x' * (dlg.MAX_SETTINGS_BYTES + 1)}))
    monkeypatch.setattr(dlg, 'SETTINGS_FILE', str(big))
    assert dlg.load_settings() == dlg.DEFAULT_SETTINGS


def test_enhanced_config_load_oversize_rejected(tmp_path, monkeypatch):
    _app()
    from PyQt5.QtCore import QObject
    import gui.dialogs.enhanced_config_management_dialog as dlg
    monkeypatch.setattr(dlg, 'show_user_error', lambda *a, **k: None)
    d = dlg.EnhancedConfigManagementDialog.__new__(
        dlg.EnhancedConfigManagementDialog)
    QObject.__init__(d)
    big = tmp_path / 'system_config.json'
    big.write_text(json.dumps({'pad': 'x' * (dlg.MAX_CONFIG_BYTES + 1)}))
    d.config_file = str(big)
    assert d._load_all_configs() is False
