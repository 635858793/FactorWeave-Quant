import os, sys
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, '.')
import pandas as pd
from datetime import datetime, timedelta


def test_exposure_unknown_not_zero():
    from core.trading.position_risk_monitor import PositionRiskMonitor
    m = PositionRiskMonitor.__new__(PositionRiskMonitor)
    m._position_manager = None
    r = m.calculate_exposure([object()])
    assert r['net'] is None and r['assessed'] is False
    class PM:
        def calculate_exposure(self, pos): raise RuntimeError('boom')
    m._position_manager = PM()
    r = m.calculate_exposure([object()])
    assert r['net'] is None and r['assessed'] is False and 'boom' in r['error']
    r = m.calculate_exposure([])
    assert r['net'] == 0.0 and r['assessed'] is True  # 真无持仓才0


def test_account_query_error_marker():
    from core.trading.account_manager import AccountManager
    am = AccountManager.__new__(AccountManager)
    import threading
    am._account_lock = threading.RLock(); am._position_lock = threading.RLock()
    am._accounts = {}; am._positions = {}; am.last_query_error = None
    class Q: account_id = user_id = account_type = status = None; sort_by = None; sort_order = 'asc'; limit = None; offset = 0
    assert am.query_accounts(Q()) == [] and am.last_query_error is None
    am._accounts = None  # 故障
    assert am.query_accounts(Q()) == [] and am.last_query_error


def test_notification_unknown_tri_state():
    from core.services.notification_service import NotificationService
    svc = NotificationService.__new__(NotificationService)
    class Rule: condition = 'bogus'; threshold_value = 1
    # 未知条件走枚举比较分支外 -> None
    from core.services.notification_service import RuleCondition
    class R2: condition = RuleCondition.GREATER_THAN; threshold_value = 'not-a-number'
    assert svc._evaluate_rule_condition(R2(), 'also-not') is None
    assert svc.last_unknown_count == 1 and svc.last_evaluate_error


def test_completeness_event_and_status_none():
    from core.events.types import DataIntegrityEvent
    e = DataIntegrityEvent(symbol='X', completeness=None, status='unknown')
    assert e.completeness is None and e.data['status'] == 'unknown'
    from core.services.data_completeness_checker import StockStatus
    s = StockStatus(symbol='X', name='', latest_date=None, completeness=None,
                    status='error', missing_dates_count=0, total_trading_days=0)
    assert s.completeness is None


def test_udm_future_dated_stale_and_period_limit():
    from core.services.unified_data_manager import UnifiedDataManager
    future = pd.DataFrame({'date': [pd.Timestamp.now() + pd.Timedelta(days=10)], 'close': [1.0]})
    UnifiedDataManager._stamp_kdata_attrs(future, 1, 'D')
    assert future.attrs['stale'] is True and future.attrs['error'] == 'future_dated_bars'
    old_min = pd.DataFrame({'datetime': [pd.Timestamp.now() - pd.Timedelta(days=3)], 'close': [1.0]})
    UnifiedDataManager._stamp_kdata_attrs(old_min, 1, '5')
    assert old_min.attrs['stale'] is True  # 分钟线3天前已陈旧
    month = pd.DataFrame({'date': [pd.Timestamp.now() - pd.Timedelta(days=20)], 'close': [1.0]})
    UnifiedDataManager._stamp_kdata_attrs(month, 1, 'M')
    assert month.attrs['stale'] is False


def test_adapter_empty_after_nonempty_stale():
    from core.ui_integration.ui_business_logic_adapter import UIBusinessLogicAdapter
    a = UIBusinessLogicAdapter.__new__(UIBusinessLogicAdapter)
    a._cache = {'task_status': [{'id': '1'}]}; a._cache_expiry = {}
    a._cache_stale = {}; a.last_fetch_error = None
    a._cache_duration = timedelta(seconds=60)
    out = a._get_cached_or_fetch('task_status', lambda: [])
    assert out == [{'id': '1'}] and a._cache_stale['task_status'] is True
    assert a.last_fetch_error == 'empty_result_after_nonempty'


def test_risk_audit_success_from_receipt():
    from core.risk.compliance_audit_logger import ComplianceAuditLogger
    records = []
    logger_obj = ComplianceAuditLogger.__new__(ComplianceAuditLogger)
    logger_obj._log_record = records.append
    class E: alert = {}; reduce_ratio = 0.5; timestamp = ''
    logger_obj._on_risk_reduce_position(E())  # 无回执默认未执行
    assert records[-1].success is False
    logger_obj._on_risk_reduce_position(E(), success=True, detail={'executed': True})
    assert records[-1].success is True


def test_pattern_cache_invalidate_all():
    from analysis.pattern_manager import PatternManager
    pm = PatternManager.__new__(PatternManager)
    import threading
    pm._cache_lock = threading.RLock()
    pm._patterns_cache = [1]; pm._pattern_by_name_cache = {'a': 1}; pm._pattern_by_type_cache = {'x': None}
    pm.invalidate_cache()
    assert pm._patterns_cache is None and pm._pattern_by_name_cache == {} and pm._pattern_by_type_cache == {}


def test_ml_negative_cache_returns_none():
    from core.services.ai_prediction_service import AIPredictionService
    svc = AIPredictionService.__new__(AIPredictionService)
    import time
    svc._ml_libs_cache = {'available': False, 'failed_at': time.time()}
    assert svc._import_ml_libraries() is None


def test_validate_kdata_min_rows_and_nan():
    from core.services.ai_prediction_service import AIPredictionService
    svc = AIPredictionService.__new__(AIPredictionService)
    one = pd.DataFrame({'open': [1.0], 'high': [1.0], 'low': [1.0], 'close': [float('nan')]})
    assert svc._validate_kdata(one) is False
    ok = pd.DataFrame({'open': [1.0] * 25, 'high': [2.0] * 25, 'low': [0.5] * 25, 'close': [1.5] * 25})
    assert svc._validate_kdata(ok) is True
    bad = ok.copy(); bad.loc[0, 'close'] = float('nan')
    assert svc._validate_kdata(bad) is False
    fb = svc._get_fallback_pattern_prediction()
    assert fb['direction'] is None and fb['insufficient_data'] is True
