"""迭代204 B路回归:清单路径多为转述名,按语义映射到真实文件逐条验证。"""
import math

import pytest


def test_strategy_templates_instantiable():
    # P1-1:模板 super().__init__(params)+calculate_signals 使 MA 模板必崩
    import pathlib
    src = pathlib.Path('gui/widgets/strategy_code_editor.py').read_text()
    assert 'super().__init__(params)' not in src
    # 抽均线模板真执行
    start = src.index("class MAStrategy(BaseStrategy):")
    snippet = src[start:src.index("''',", start)]
    ns = {}
    exec("from core.strategy.base_strategy import BaseStrategy\n" + snippet, ns)
    strat = ns['MAStrategy']()  # params=None 不崩
    assert strat.name == '均线策略'
    import pandas as pd
    df = pd.DataFrame({'close': [1.0] * 30})
    assert strat.generate_signals(df) == []


def test_tushare_no_token_honest_not_connected(monkeypatch):
    # P1-2:无 token 不报可用,is_connected 反映真实,异常/未连接返 None 非 []
    monkeypatch.delenv('TUSHARE_TOKEN', raising=False)
    from core.utils.stock_metadata_enhancer import StockMetadataEnhancer
    e = StockMetadataEnhancer()
    assert e.is_connected is False
    assert e.tushare_available is False
    assert e._enhance_with_tushare_batch(['000001']) is None
    assert e.last_error


def test_tushare_token_passed_to_pro_api(monkeypatch):
    import sys, types
    import pandas as pd
    fake = types.ModuleType('tushare')
    seen = {}

    class _Pro:
        def stock_basic(self, fields=None):
            return pd.DataFrame([{'ts_code': '000001.SZ', 'symbol': '000001',
                                  'name': '平安银行', 'industry': '银行',
                                  'area': '深圳', 'list_date': '19910403'}])

    def pro_api(token=None):
        seen['token'] = token
        return _Pro()
    fake.pro_api = pro_api
    monkeypatch.setitem(sys.modules, 'tushare', fake)
    from core.utils.stock_metadata_enhancer import StockMetadataEnhancer
    e = StockMetadataEnhancer(tushare_token='tok-123')
    assert seen['token'] == 'tok-123'
    assert e.is_connected is True
    out = e._enhance_with_tushare_batch(['000001'])
    assert out['000001.SZ']['name'] == '平安银行'


def test_trade_bad_price_not_success():
    # P2-1:NaN/负价/零量成交不得 completed/success
    from distributed_node.api.models import _result_marker_error
    for bad in ({'symbol': '600000', 'price': float('nan'), 'quantity': 100},
                {'symbol': '600000', 'price': -1, 'quantity': 100},
                {'symbol': '600000', 'price': 10, 'quantity': 0},
                {'symbol': '600000', 'price': 10, 'quantity': float('inf')}):
        assert _result_marker_error(
            {'success': True, 'trades': [bad]}, completed=True)
    assert _result_marker_error(
        {'success': True, 'trades': [
            {'symbol': '600000', 'price': 10.5, 'quantity': 100}]},
        completed=True) is None


def test_node_id_path_traversal_rejected():
    # P2-2:node_id='../x' 白名单拒绝
    from core.services.distributed_service import NodeInfo
    with pytest.raises(ValueError):
        NodeInfo(node_id='../x', ip_address='1.2.3.4', port=1)
    assert NodeInfo(node_id='node-1_a', ip_address='1.2.3.4', port=1).node_id == 'node-1_a'


def test_heartbeat_false_and_nan():
    # P2-3:'false' 不启用心跳,NaN 间隔拒绝
    from plugins.data_sources.templates.websocket_plugin_template import WebSocketConnection
    c = WebSocketConnection('ws://x', lambda *a: None, lambda *a: None,
                            lambda *a: None, heartbeat_interval='false',
                            heartbeat_message='ping')
    assert c.heartbeat_interval is None
    with pytest.raises(ValueError):
        WebSocketConnection('ws://x', lambda *a: None, lambda *a: None,
                            lambda *a: None, heartbeat_interval=float('nan'))
    from core.advanced_optimization.timing.websocket_client import ConnectionConfig
    with pytest.raises(ValueError):
        ConnectionConfig(url='ws://x', heartbeat_interval='false')
    with pytest.raises(ValueError):
        ConnectionConfig(url='ws://x', heartbeat_interval=float('nan'))


def test_api_db_path_absolute_and_symbol_422():
    # P2-4/P3-5:tenant db_path 绝对;analyze 非法 symbol 422
    import api_server
    assert str(api_server._tenants._db_path).startswith('/')
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        api_server.run_analysis({'stock_code': '000001.SH'})
    assert ei.value.status_code == 422
    with pytest.raises(HTTPException) as ei2:
        api_server.run_analysis({'stock_code': "600000' OR 1=1"})
    assert ei2.value.status_code == 422


def test_ai_selection_enabled_false():
    # P2-5:use_nlp='false' 不启用
    from core.services.ai_selection_integration_service import (
        StockSelectionCriteria, survivorship_bias_metadata)
    assert StockSelectionCriteria(use_nlp='false').use_nlp is False
    meta = survivorship_bias_metadata(pool_source='x', pit_universe_available='false')
    assert meta['pit_universe_available'] is False


def test_unified_limit_negative_rejected():
    # P2-7:limit/count=-1 全表拒绝
    from core.services.unified_data_manager import UnifiedDataManager
    mgr = UnifiedDataManager.__new__(UnifiedDataManager)
    with pytest.raises(ValueError):
        mgr.get_macro_economic_data('GDP', count=-1)
    with pytest.raises(ValueError):
        mgr._get_macro_from_duckdb('GDP', 'M', -1)


def test_plugin_enabled_false_not_loaded():
    # P2-8:插件 enabled='false' 不启用
    from core.plugin_manager import PluginInfo, PluginStatus
    p = PluginInfo(name='a', version='1', description='', author='', path='',
                   status=PluginStatus.DISABLED, config={}, dependencies=[])
    p.enabled = 'false'
    assert p.enabled is False
    p.enabled = 'true'
    assert p.enabled is True


def test_eastmoney_total_unknown_partial(monkeypatch):
    # P3-1:分页 total 未知标 partial/degraded
    import pandas as pd
    from plugins.data_sources.stock import eastmoney_plugin as em
    plugin = em.EastMoneyStockPlugin.__new__(em.EastMoneyStockPlugin)
    plugin.request_count = 0
    plugin.config = {}
    plugin.timeout = 5
    plugin.last_error = None

    class _Resp:
        status_code = 200

        def iter_content(self, chunk_size=8192):
            import json
            payload = {'data': {'diff': [
                {'f12': '600000', 'f13': 1, 'f14': '浦发银行', 'f2': 10.0,
                 'f5': 100, 'f6': 1000.0}]}}  # 无 total
            yield json.dumps(payload).encode()

    class _Session:
        def get(self, *a, **k):
            return _Resp()
    plugin.session = _Session()
    df = plugin.get_stock_list()
    assert df.attrs.get('partial') is True
    assert df.attrs.get('degraded') is True


def test_cache_ttl_zero_rejected(tmp_path):
    # P3-2:ttl=0/负拒绝,不永不过期也不换默认续命
    from core.advanced_optimization.cache.intelligent_cache import (
        L1MemoryCache, L2DiskCache)
    l1 = L1MemoryCache()
    assert l1.set('k', 'v', ttl_seconds=0) is False
    assert l1.get('k') is None
    assert l1.set('k', 'v', ttl_seconds=-5) is False
    assert l1.set('k', 'v', ttl_seconds=60) is True
    assert l1.get('k') == 'v'
    l2 = L2DiskCache(cache_dir=str(tmp_path))
    assert l2.set('k', 'v', ttl_seconds=0) is False
    assert l2.get('k') is None


def test_notification_failed_receipt_not_success(monkeypatch):
    # P3-4:渠道返 'false' 记 failed+last_error,不记 success
    from core.services.notification_service import (
        NotificationService, AlertMessage, AlertLevel, NotificationChannel,
        NotificationType, AlertStatus)
    svc = NotificationService.__new__(NotificationService)
    import threading
    svc._service_lock = threading.RLock()
    svc._dedup_lock = threading.RLock()
    svc._message_lock = threading.RLock()
    svc._sent_cache = {}
    svc._inflight_dedup = set()
    svc._pending_messages = []
    svc._alert_rules = {}
    svc._notification_config = {}
    svc.last_error = None
    from core.services.notification_service import NotificationStats
    svc._notification_stats = NotificationStats()
    chan = NotificationChannel(channel_id='c1', name='c',
                               notification_type=NotificationType.WEBHOOK,
                               config={}, enabled=True)
    svc.get_channel = lambda cid: chan
    svc._is_rate_limited = lambda ch: False
    svc._send_to_channel = lambda m, ch: 'false'
    svc._add_to_history = lambda m, success=True, error_message=None: None
    msg = AlertMessage(message_id='m1', rule_id='r1',
                       alert_level=AlertLevel.INFO, title='t', content='c',
                       channels=['c1'], max_retries=0)
    assert svc._send_message_internal(msg) is False
    assert msg.status == AlertStatus.FAILED
    assert msg.channel_results['c1']['status'] == 'failed'
    assert svc.last_error


def test_gui_strict_and_nan_display():
    # P2-6/P2-9/P3-3:GUI offscreen 构造 + NaN 风险显未评估
    import os
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from gui.widgets.performance.tabs.risk_control_center_tab import ModernRiskControlCenterTab
    tab = ModernRiskControlCenterTab.__new__(ModernRiskControlCenterTab)
    assert tab._get_risk_level_text(float('nan')) == '未评估'
    assert tab._get_risk_level_text(0.0) == '低风险'
    # settings 保存回执:'false' 不算成功(源码口径)
    import pathlib
    src = pathlib.Path('gui/dialogs/settings_dialog.py').read_text()
    assert 'receipt_ok as _rok_save' in src
    src2 = pathlib.Path('gui/widgets/ai_features_control_panel.py').read_text()
    assert 'strict_bool' in src2 and 'QLabel("--")' in src2
