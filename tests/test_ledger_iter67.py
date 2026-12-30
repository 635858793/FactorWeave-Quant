"""iter67: 假执行/假口径/编造指标回归。"""
import math
import pytest


def test_risk_mitigation_not_implemented_honest():
    from core.services.ai_selection_risk_control_service import AISelectionRiskControlService
    svc = AISelectionRiskControlService.__new__(AISelectionRiskControlService)
    r = svc.execute_risk_mitigation([{
        'category': 'market_risk', 'priority': 'high', 'title': 't',
        'actions': ['降低股票仓位'], 'expected_risk_reduction': 0.15}],
        current_portfolio={'000001': 0.9})
    assert r['success'] is False
    assert r['total_risk_reduction'] is None
    assert r['execution_errors']
    r2 = svc.execute_risk_mitigation([])
    assert r2['status'] == 'no_op' and r2['total_risk_reduction'] is None


def test_secrets_rotation_reminder_unknown():
    from core.security.secrets_manager import SecretsManager
    sm = SecretsManager.__new__(SecretsManager)
    sm._last_rotation = {}
    r = sm.get_rotation_reminder('jwt_secret')
    assert r['days_remaining'] is None and r['overdue'] is None


def test_import_config_invalid_freq_rejected_alias_ok():
    from core.importdata.import_config_manager import ImportTaskConfig, DataFrequency
    base = {'task_id': 't1', 'name': 'n', 'data_source': 's', 'asset_type': 'stock_a',
            'data_type': 'kline', 'symbols': ['000001'], 'mode': 'manual'}
    with pytest.raises(ValueError):
        ImportTaskConfig.from_dict({**base, 'frequency': 'bogus_freq'})
    cfg = ImportTaskConfig.from_dict({**base, 'frequency': '5m'})
    assert cfg.frequency == DataFrequency.MINUTE_5
    with pytest.raises(ValueError):
        ImportTaskConfig.from_dict({**base, 'frequency': 'daily', 'mode': 'bogus_mode'})


def test_quality_trend_unknown():
    from core.services.quality_report_generator import QualityReportGenerator
    g = QualityReportGenerator.__new__(QualityReportGenerator)
    assert g._calculate_trend([0.9]) == ('unknown', None)
    assert g._calculate_trend([float('nan'), float('nan')]) == ('unknown', None)
    d, s = g._calculate_trend([0.5, 0.6, 0.7, 0.8])
    assert d == 'improving' and s is not None


def test_enhanced_risk_nan_not_very_low():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor, RiskLevel
    m = EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    assert m._calculate_risk_level(float('nan'), 1.0) == RiskLevel.EXTREME
    assert m._calculate_risk_level(1.0, 0) == RiskLevel.EXTREME
    assert m._calculate_risk_level(0.1, 1.0) == RiskLevel.VERY_LOW


def test_asset_service_invalid_type_rejected():
    from core.services.asset_service import AssetService
    svc = AssetService.__new__(AssetService)
    with pytest.raises(ValueError):
        svc.get_asset_list('bogus_type')


def test_trading_stats_none_not_zero():
    # 行为化:未计算指标为 None,策略数不冒充订单数,零订单成功率 None
    import threading
    from types import SimpleNamespace
    from core.services.trading_service import TradingService, TradingMetrics
    svc = TradingService.__new__(TradingService)
    svc._service_lock = threading.RLock()
    svc._active_orders = {}
    svc._positions = {}
    svc._trading_metrics = TradingMetrics()
    svc.get_portfolio = lambda: None
    r = svc.get_performance_stats()
    assert r['win_rate'] is None and r['max_drawdown'] is None and r['sharpe_ratio'] is None
    assert r['active_strategies'] is None and r['total_strategies'] is None
    assert r['success_rate'] is None and r['active_orders_positions'] == 0


def test_health_unverified_not_healthy():
    # 行为化:有配置/有数据不等于健康,无探针一律 unverified/degraded/unknown
    from types import SimpleNamespace
    from core.services.analysis_service import AnalysisService
    from core.services.market_service import MarketService
    from core.services.llm_config_service import LLMConfigService
    from core.services.security_service import SecurityService
    from core.services.plugin_service import PluginService
    a = AnalysisService.__new__(AnalysisService)
    a._unified_cache = None; a._cache_namespace = 'x'; a._indicators = {'i': 1}
    a._analysis_metrics = SimpleNamespace(active_indicators=1)
    a._signals = {}; a._active_signals = {}
    assert a._do_health_check()['status'] == 'unverified'
    a._indicators = {}
    assert a._do_health_check()['status'] == 'degraded'
    m = MarketService.__new__(MarketService)
    m._stocks = {'000001': 1}; m._market_metrics = SimpleNamespace(active_stocks=1)
    m._industries = {}; m._watchlists = {}; m._quote_subscriptions = {}; m._quotes = {}
    assert m._do_health_check()['status'] == 'unverified'
    m._stocks = {}
    assert m._do_health_check()['status'] == 'degraded'
    llm = LLMConfigService.__new__(LLMConfigService)
    llm._configs = {}; llm._current_provider = None
    assert llm.health_check()['status'] == 'degraded'
    import datetime as _dt
    s = SecurityService.__new__(SecurityService)
    s._start_time = _dt.datetime.now(); s._credentials = {}; s._active_sessions = {}
    s._tokens = {}; s._revoked_tokens = {}; s._security_events = {}; s._blocked_ips = set()
    s._config = {'enable_threat_detection': True}
    s._security_metrics = SimpleNamespace(successful_authentications=0, total_authentications=0)
    r = s._do_health_check()
    assert r['status'] == 'degraded' and r['success_rate'] is None
    import threading
    ps = PluginService.__new__(PluginService)
    ps._plugin_lock = threading.RLock(); ps._plugins = {}; ps._plugins_by_state = {}
    ps._last_discovery = None; ps._last_health_check = None
    ps._start_time = _dt.datetime.now()
    r = ps._do_health_check()
    assert r['status'] == 'unknown' and r['health_rate'] is None


def test_api_stock_list_attrs_error_503(monkeypatch):
    # 行为化:attrs error 必须 503 不伪装空表;正常带截断头
    import pandas as pd
    import api_server
    from fastapi import HTTPException, Response
    bad = pd.DataFrame(); bad.attrs['error'] = 'db down'
    monkeypatch.setattr(api_server.data_manager, 'get_stock_list', lambda: bad)
    with pytest.raises(HTTPException) as ei:
        api_server.get_stock_list(limit=10, offset=0, response=Response())
    assert ei.value.status_code == 503
    good = pd.DataFrame([{'code': '000001'}, {'code': '600519'}, {'code': '300750'}])
    monkeypatch.setattr(api_server.data_manager, 'get_stock_list', lambda: good)
    resp = Response()
    out = api_server.get_stock_list(limit=2, offset=0, response=resp)
    assert len(out) == 2
    assert resp.headers['X-Total-Count'] == '3' and resp.headers['X-Truncated'] == 'true'


def test_gui_stale_not_refreshed(monkeypatch):
    # 行为化:定时器只报数据年龄,旧行情标断流不刷成现在;假调优诚实禁用
    import datetime as _dt
    from types import SimpleNamespace
    from gui.widgets.enhanced_ui.level2_data_panel import Level2DataPanel
    panel = Level2DataPanel.__new__(Level2DataPanel)
    panel.current_symbol = '000001'
    panel._last_data_at = _dt.datetime.now() - _dt.timedelta(seconds=60)
    texts = []
    panel.update_time_label = SimpleNamespace(
        setText=lambda s: texts.append(s), setStyleSheet=lambda s: None)
    panel._update_display()
    assert texts and '已断流' in texts[-1] and '60秒前' in texts[-1]
    panel._last_data_at = None
    panel._update_display()
    assert '未收到行情' in texts[-1]
    import components.sentiment_stock_selector as sss
    warned = []
    monkeypatch.setattr(sss.QMessageBox, 'warning',
                        staticmethod(lambda *a, **k: warned.append(a)))
    dlg = sss.SentimentStockSelectorDialog.__new__(sss.SentimentStockSelectorDialog)
    assert dlg.autotune() is None
    assert warned and '未接入真实信号回测' in str(warned[0])


def test_distributed_queued_cancel_tombstone():
    import asyncio
    from distributed_node.task_executor import TaskExecutor, TaskType, TaskStatus
    async def run():
        ex = TaskExecutor()
        # 不启动调度器先入队再取消,模拟 item 残留队列
        ex.enqueue_task('t1', TaskType.CUSTOM, {}, timeout=60)
        # 停掉调度器避免竞态:取消应在排队态确认
        r = ex.cancel_task('t1')
        assert r['cancelled'] is True
        assert ex.completed_tasks['t1'].status == TaskStatus.CANCELLED
        assert 't1' in ex._cancel_requested
        await asyncio.sleep(0.3)
        # 调度器弹出残留 item 后不得执行覆盖终态
        assert ex.completed_tasks['t1'].status == TaskStatus.CANCELLED
        ex.stop_scheduler()
    asyncio.run(run())


def test_weights_non_positive_no_fabrication():
    from core.services.ai_selection_integration_service import AISelectionIntegrationService
    svc = AISelectionIntegrationService.__new__(AISelectionIntegrationService)
    class C: risk_level = None
    assert svc._calculate_weights(['a', 'b'], {'a': 0, 'b': 0}, C()) == {}
    assert svc._calculate_weights(['a', 'b'], {'a': -1, 'b': -2}, C()) == {}
    w = svc._calculate_weights(['a', 'b'], {'a': 2, 'b': -1}, C())
    assert w['a'] == 1.0 and w['b'] == 0.0


def test_feature_default_disabled_and_market_unknown():
    from core.services.feature_control_service import FeatureControlService, FeatureStatus
    import tempfile, os
    svc = FeatureControlService.__new__(FeatureControlService)
    svc.config_path = os.path.join(tempfile.mkdtemp(), 'f.json')
    svc.features = {}
    svc.available_dependencies = set()
    from loguru import logger
    svc.logger = logger
    svc._load_feature_configs()
    assert svc.features['advanced_charts'].status == FeatureStatus.DISABLED
    assert svc.features['portfolio_optimization'].status == FeatureStatus.DISABLED
    from core.market_environment import MarketEnvironment
    assert MarketEnvironment().market_state['trend'] == 'unknown'
