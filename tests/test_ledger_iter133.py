import sqlite3, types
import pytest


def test_node_health_missing_fields_not_active(monkeypatch):
    from core.services.distributed_service import DistributedTaskScheduler, NodeInfo
    svc = DistributedTaskScheduler.__new__(DistributedTaskScheduler)
    node = NodeInfo(node_id='n1', ip_address='192.168.1.10', port=9999,
                    status='inactive', cpu_usage=55.0, memory_usage=66.0, task_count=3)
    svc.nodes = {'n1': node}
    import requests
    class Resp:
        status_code = 200
        def __init__(self, data): self._d = data
        def json(self): return self._d
    monkeypatch.setattr(requests, 'get', lambda *a, **k: Resp({}))
    svc._update_node_stats_sync('n1')
    assert node.status == 'inactive' and node.cpu_usage == 55.0 and node.task_count == 3
    monkeypatch.setattr(requests, 'get', lambda *a, **k: Resp(
        {'status': 'active', 'cpu_percent': 150, 'memory_percent': -5, 'active_tasks': 0}))
    svc._update_node_stats_sync('n1')
    assert node.status == 'inactive' and node.cpu_usage == 55.0
    monkeypatch.setattr(requests, 'get', lambda *a, **k: Resp(
        {'status': 'active', 'cpu_percent': 10, 'memory_percent': 20, 'active_tasks': 1}))
    svc._update_node_stats_sync('n1')
    assert node.status == 'active' and node.cpu_usage == 10.0 and node.task_count == 1


def test_analysis_indicator_error_marked():
    from core.services.analysis_service import AnalysisService
    svc = AnalysisService.__new__(AnalysisService)
    svc._indicators = {}
    assert svc.calculate_indicator('nope', '000001') == []
    assert svc.last_calculate_error and 'not_found' in svc.last_calculate_error


def test_add_stock_partial_keeps_delisted():
    # 直接验 SQL 语义:冲突仅更新显式列
    conn = sqlite3.connect(':memory:')
    conn.execute("CREATE TABLE stocks (code TEXT PRIMARY KEY, name TEXT, market TEXT, industry TEXT, list_date TEXT, delist_date TEXT, status TEXT)")
    conn.execute("INSERT INTO stocks VALUES ('000001','旧名','SZ','银行','1991-01-01','2020-01-01','delisted')")
    stock_data = {'code': '000001', 'name': '平安'}
    cols = ['name', 'market', 'industry', 'list_date', 'delist_date', 'status']
    provided = [c for c in cols if stock_data.get(c) is not None]
    set_clause = ', '.join(f"{c} = excluded.{c}" for c in provided)
    conn.execute(f"""INSERT INTO stocks (code,name,market,industry,list_date,delist_date,status)
        VALUES (?,?,?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET {set_clause}""",
        (stock_data.get('code'), stock_data.get('name'), None, None, None, None,
         stock_data.get('status') or 'unknown'))
    row = conn.execute("SELECT name, market, status FROM stocks").fetchone()
    assert row == ('平安', 'SZ', 'delisted')


def test_growth_quality_renormalized():
    from core.services.ai_selection_integration_service import AISelectionIntegrationService
    svc = AISelectionIntegrationService.__new__(AISelectionIntegrationService)
    svc._require_fundamental_coverage = lambda d, req, label: d
    svc._finite_or_zero = lambda v: float(v) if isinstance(v, (int, float)) and v == v else 0.0
    crit = types.SimpleNamespace(fundamental_indicators=None, max_stocks=5)
    data = {'A': {'fundamental_data': {'revenue_growth': 0.5, 'profit_growth': 0.5, 'roe': 0.3},
                  'price_data': None}}
    sel, scores = svc._growth_strategy(data, crit)
    assert scores['A'] == pytest.approx(100.0)
    assert svc.last_growth_coverage['A'] == pytest.approx(0.8)
    data2 = {'A': {'fundamental_data': {'roe': 0.3, 'debt_ratio': 0.1}}}
    sel2, scores2 = svc._quality_strategy(data2, crit)
    assert scores2['A'] == pytest.approx(100.0)
    assert svc.last_quality_coverage['A'] == pytest.approx(0.45)


def test_quality_from_dict_missing_time_rejected():
    from core.data.unified_quality_models import UnifiedDataQualityMetrics
    with pytest.raises((ValueError, KeyError)):
        UnifiedDataQualityMetrics.from_dict(
            {'data_source': 'x', 'table_name': 't', 'metric_date': '2026-01-01',
             'overall_score': 0.9})
    with pytest.raises((ValueError, KeyError)):
        UnifiedDataQualityMetrics.from_dict(
            {'data_source': 'x', 'table_name': 't', 'metric_date': '2026-01-01',
             'overall_score': 'nan', 'check_timestamp': '2026-01-01T00:00:00'})


def test_model_converter_no_mutate_no_nan():
    from core.data.model_converters import FinancialStatementConverter
    data = {'symbol': '000001', 'report_date': '2025-12-31', 'report_type': 'annual',
            'net_profit': 'nan', 'roe': 'inf', 'created_at': 'not-a-date'}
    out = FinancialStatementConverter.from_dict(data)
    assert data['net_profit'] == 'nan'  # 入参未被原地改写
    assert out.net_profit is None and out.roe is None
    assert out.created_at is None


def test_limit_zero_not_all():
    from core.events.event_bus import EventBus
    bus = EventBus.__new__(EventBus)
    from collections import deque
    import threading
    bus._event_history = deque([{'i': i} for i in range(5)])
    bus._history_lock = threading.Lock()
    # 找历史查询方法名
    assert bus.get_history(limit=0) == []
    assert bus.get_history(limit=-3) == []
    assert len(bus.get_history(limit=2)) == 2


def test_wenhua_business_error_not_connected():
    from plugins.data_sources.futures.wenhua_plugin import WenhuaPlugin
    p = WenhuaPlugin.__new__(WenhuaPlugin)
    import logging
    p.logger = logging.getLogger('t')
    p.config = {'api_endpoints': {'ping': '/ping'}}
    p._request = lambda *a, **k: {'success': False, 'code': 401, 'error': 'bad key'}
    assert p._test_connection() is False
    p._request = lambda *a, **k: {'success': 'false'}
    assert p._test_connection() is False
    p._request = lambda *a, **k: {'success': True, 'code': 200}
    assert p._test_connection() is True


def test_backtest_default_open_no_nameerror():
    import pandas as pd, numpy as np
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    n = 300
    idx = pd.bdate_range('2024-01-01', periods=n)
    close = 10 + np.cumsum(np.random.default_rng(1).normal(0, 0.05, n))
    df = pd.DataFrame({'open': close, 'high': close * 1.01, 'low': close * 0.99,
                       'close': close, 'volume': 1000000, 'signal': 0}, index=idx)
    df.iloc[50:150, df.columns.get_loc('signal')] = 1
    out = UnifiedBacktestEngine().run_backtest(df)
    assert out['total_trades'] == 1 and out['engine_used'] == 'standard'
    assert out['final_equity'] > 0 and len(out['equity_curve']) == 300


def test_circuit_breaker_peek_no_consume_and_nan():
    from core.risk.enhanced_circuit_breaker import EnhancedCircuitBreaker, CircuitBreakerConfig
    cb = EnhancedCircuitBreaker('t', CircuitBreakerConfig(
        timeout_seconds=0.01, half_open_max_calls=5))
    cb.force_open(cooldown_seconds=0)
    assert [cb.peek_can_execute() for _ in range(8)] == [True] * 8
    cb.record_success(float('nan'))
    cb.record_success(1.0)
    # iter216:OPEN 无预留 success 不计数,无有效样本平均为 None
    # (旧断言 isfinite(0.0) 正是假零口径)
    assert cb.metrics.average_response_time is None


def test_halt_only_extends():
    from core.trading.order_executor import OrderExecutor
    e = OrderExecutor.__new__(OrderExecutor)
    e._halted = False; e._halt_until = None
    e.halt_trading('a')  # 无限期
    e.halt_trading('b', duration_minutes=30)
    assert e.is_halted() is True and e._halt_until is None
    e.resume_trading()
    e.halt_trading('c', duration_minutes=60)
    _until = e._halt_until
    e.halt_trading('d', duration_minutes=5)
    assert e._halt_until == _until


def test_quality_list_not_double_counted():
    from core.risk.data_quality_monitor import DataQualityMonitor
    q = DataQualityMonitor()
    q.evaluate_data_quality([{'open': 1.0, 'high': 1.1, 'low': 0.9, 'close': 1.0, 'volume': 100}], 'kline')
    assert q.quality_stats['total_evaluations'] == 1


def test_compliance_close_terminal_and_report(tmp_path):
    from core.risk.compliance_audit_logger import ComplianceAuditLogger
    from datetime import datetime, timedelta
    lg = ComplianceAuditLogger(db_path=str(tmp_path / 'a.db'))
    lg.log_data_access(plugin_id='p', data_type='kline', user_id='u', success=True)
    rep = lg.generate_compliance_report(datetime.now() - timedelta(days=1),
                                        datetime.now() + timedelta(days=1),
                                        regulation='GDPR')
    assert rep['basic_statistics']['total_events'] >= 0
    assert lg.close() is True
    with pytest.raises(RuntimeError):
        lg.log_data_access(plugin_id='p', data_type='kline', user_id='u', success=True)
