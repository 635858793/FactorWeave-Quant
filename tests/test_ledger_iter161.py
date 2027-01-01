"""迭代161行为回归:claim台账/回执身份/bool归一/坏样本披露/分页SQL/count校验。"""
import math
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest


def test_notification_and_profile_false_string_not_revived():
    from db.models.alert_config_models import NotificationConfig, AlertRule
    from db.models.duckdb_config_models import DuckDBConfigProfile
    c = NotificationConfig(email_enabled='false', desktop_enabled='false', sound_enabled=0)
    assert c.email_enabled is False and c.desktop_enabled is False and c.sound_enabled is False
    assert AlertRule(enabled='false', email_notification='false').enabled is False
    p = DuckDBConfigProfile(is_default='false', is_active='false')
    assert p.is_default is False and p.is_active is False


def test_bridge_rejects_wrong_suffix_and_inf():
    from core.services.distributed_http_bridge import DistributedHTTPBridge
    b = object.__new__(DistributedHTTPBridge)
    bad = [{'symbol': '000001.SH', 'code': '600000.SH', 'open': 1, 'high': 1,
            'low': 1, 'close': float('inf'), 'volume': -5, 'date': '2026-01-02'}]
    assert b._save_kdata_to_db(bad, ['000001.SZ']) is False
    no_ohlc = [{'symbol': '000001.SZ', 'date': '2026-01-02'}]
    assert b._save_kdata_to_db(no_ohlc, ['000001.SZ']) is False


def test_saved_to_db_false_string_downgrades():
    from core.services.distributed_http_bridge import _downgrade_if_not_saved
    from distributed_node.api.models import TaskResult, TaskStatus
    r = TaskResult(task_id='t1', status=TaskStatus.COMPLETED,
                   result={'saved_to_db': 'false'})
    out = _downgrade_if_not_saved(r)
    assert out.status == TaskStatus.FAILED


def _order(**kw):
    from core.trading.order_models import OrderStatus, OrderType
    now = datetime(2026, 1, 2, 10, 0)
    base = dict(create_time=now, execute_time=now + timedelta(seconds=5),
                order_status=OrderStatus.FILLED, order_type=OrderType.BUY,
                fill_ratio=1.0, total_value=1000.0, filled_value=1010.0,
                commission=1.0, filled_quantity=100, order_quantity=100,
                order_price=10.0, filled_price=10.1)
    base.update(kw)
    return SimpleNamespace(**base)


def test_order_analyzer_bad_sample_disclosure():
    from core.trading.order_analyzer import OrderAnalyzer, AnalysisPeriod
    a = object.__new__(OrderAnalyzer)
    orders = [_order()] + [_order(filled_price=float('nan'), commission=-5,
                                   filled_quantity=200) for _ in range(9)]
    ex = a.analyze_order_execution(AnalysisPeriod.DAY,
                                   datetime(2026, 1, 2), datetime(2026, 1, 3),
                                   _orders=orders)
    assert ex.bad_count == 9 and ex.coverage == pytest.approx(0.1)
    sl = a.analyze_slippage(AnalysisPeriod.DAY, datetime(2026, 1, 2),
                            datetime(2026, 1, 3), _orders=orders)
    assert sl.sample_count == 1 and sl.bad_count == 9
    vo = a.analyze_volume(AnalysisPeriod.DAY, datetime(2026, 1, 2),
                          datetime(2026, 1, 3), _orders=orders)
    assert vo.bad_count == 9 and vo.total_volume == 100


def test_compliance_invalid_limit_raises(tmp_path):
    from core.risk.compliance_audit_logger import ComplianceAuditLogger
    lg = object.__new__(ComplianceAuditLogger)
    with pytest.raises(ValueError):
        lg.query_records(limit=0)
    with pytest.raises(ValueError):
        lg.query_records(limit='10')


def test_backtest_db_sql_pagination_without_metric_filter():
    from core.services.backtest_result_manager import BacktestResultManager
    m = object.__new__(BacktestResultManager)
    m._TABLE_NAME = 'backtest_results'
    calls = []

    def fake_sql(sql, params=None):
        calls.append(sql)
        if 'COUNT' in sql:
            return ['count'], [(2000,)]
        return (['stock_code', 'stock_name', 'strategy_name', 'backtest_time',
                 'backtest_results', 'trades', 'duration', 'is_professional'],
                [('600000', '', 's', 1700000000.0, '{}', '[]', 1.0, False)])
    m._execute_sql = fake_sql
    results, total = m._get_filtered_from_db(None, None, None, None,
                                             None, None, None, None, 1, 10)
    assert total == 2000 and len(results) == 1
    assert any('LIMIT ? OFFSET ?' in c for c in calls)


def test_crypto_invalid_limit_no_health_poison():
    from plugins.data_sources.crypto.crypto_universal_plugin import CryptoUniversalPlugin
    p = object.__new__(CryptoUniversalPlugin)
    p.last_error = None
    df = p.get_kdata('BTCUSDT', limit=0)
    assert df.empty and df.attrs.get('error') == 'invalid_limit'
    df = p.get_kdata('BTCUSDT', interval='bogus')
    assert df.empty and df.attrs.get('error') == 'invalid_interval'
