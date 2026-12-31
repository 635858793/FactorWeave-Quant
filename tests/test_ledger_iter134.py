import types
import pytest


def test_circuit_peek_pure_and_reserved():
    from core.risk.enhanced_circuit_breaker import EnhancedCircuitBreaker, CircuitBreakerConfig, CircuitState
    from datetime import datetime, timedelta
    cb = EnhancedCircuitBreaker('t134', CircuitBreakerConfig(half_open_max_calls=1, success_threshold=1))
    cb.state = CircuitState.OPEN
    cb.last_failure_time = datetime.now() - timedelta(seconds=10000)
    assert cb.peek_can_execute() is True
    assert cb.state == CircuitState.OPEN  # peek不迁移
    # call路径预留:半开名额1,阻塞探针在途时第二call拒绝
    cb.state = CircuitState.HALF_OPEN; cb.half_open_calls = 0
    seen = []
    def probe():
        try:
            cb.call(lambda: 1)
        except Exception as e:
            seen.append(type(e).__name__)
        return 2
    assert cb.call(probe) == 2
    assert seen  # 第二探针被拒,不重置名额
    assert cb._half_open_reserved == 0


def test_compliance_event_id_unique_and_limit():
    from core.risk.compliance_audit_logger import AuditRecord, EventType
    from datetime import datetime
    ts = datetime(2026, 1, 1)
    a = AuditRecord(event_id='', timestamp=ts, event_type=EventType.DATA_ACCESS, user_id='u', operation='a')
    b = AuditRecord(event_id='', timestamp=ts, event_type=EventType.DATA_ACCESS, user_id='u', operation='b')
    assert a.event_id != b.event_id
    c = AuditRecord(event_id='', timestamp=ts, event_type=EventType.DATA_ACCESS, user_id='u', success='false')
    assert c.success is False


def test_lifecycle_tombstone_and_stage_type():
    from core.strategy.lifecycle_manager import StrategyLifecycleManager, LifecycleStage
    m = StrategyLifecycleManager.__new__(StrategyLifecycleManager)
    import threading
    m._lock = threading.RLock(); m._shutdown = False
    m._strategy_instances = {}; m._terminal_tombstones = {}
    m._lifecycle_stats = {'active_instances': 1}
    from loguru import logger; m.logger=logger
    inst = types.SimpleNamespace(current_stage=LifecycleStage.RUNNING,
                                 add_event=lambda *a, **k: None)
    m._strategy_instances['s'] = inst
    assert m.update_strategy_stage('s', 'terminated', success=True) is False
    assert m.remove_strategy_instance('s') is True
    assert m._terminal_tombstones.get('s') is True


def test_version_parse_fail_closed():
    from core.strategy.strategy_dependency_manager import _version_satisfies
    assert _version_satisfies('1.2', '>=abc') is False
    assert _version_satisfies('1.2', '>=1.0') is True
    assert _version_satisfies('abc', '>=1.0') is False


def test_limit_zero_empty_cluster():
    from core.ai.data_anomaly_detector import DataAnomalyDetector
    d = DataAnomalyDetector.__new__(DataAnomalyDetector)
    from datetime import datetime
    d.anomaly_records = {i: types.SimpleNamespace(detection_time=datetime.now()) for i in range(3)}
    assert d.get_recent_anomalies(limit=-1) == []
    assert len(d.get_recent_anomalies(limit=2)) == 2
    from plugins.data_sources.crypto.crypto_universal_plugin import CryptoUniversalPlugin
    import pandas as pd
    df = pd.DataFrame({'close': [1, 2, 3]}, index=pd.date_range('2026-01-01', periods=3))
    assert len(CryptoUniversalPlugin._finalize_kline(df.copy(), None, None, 0)) == 0
    assert len(CryptoUniversalPlugin._finalize_kline(df.copy(), None, None, -1)) == 0


def test_feature_select_invalid_n():
    from core.services.feature_engineering import FeatureEngineer
    import pandas as pd
    fe = FeatureEngineer.__new__(FeatureEngineer)
    with pytest.raises(ValueError):
        fe.select_features(pd.DataFrame({'a': [1]}), pd.Series([1]), n_features=0)
    with pytest.raises(ValueError):
        fe.select_features(pd.DataFrame({'a': [1]}), pd.Series([1]), n_features=-1)


def test_validator_nat_penalized():
    from backtest.backtest_validator import ProfessionalBacktestValidator
    import pandas as pd, numpy as np
    idx = list(pd.date_range('2025-01-01', periods=10)) + [pd.NaT]
    df = pd.DataFrame({'open': 1.0, 'high': 1.0, 'low': 1.0, 'close': 1.0, 'volume': 1.0}, index=pd.DatetimeIndex(idx))
    v = ProfessionalBacktestValidator.__new__(ProfessionalBacktestValidator)
    errors, warnings = [], []
    score = v._validate_timeseries(df, errors, warnings)
    assert score < 100 and any('NaT' in e for e in errors)


def test_parallel_empty_rejected_and_param_grid():
    from backtest.backtest_optimizer import ParallelBacktestEngine
    e = ParallelBacktestEngine.__new__(ParallelBacktestEngine)
    e.max_workers = 2
    from loguru import logger
    e.logger = logger
    with pytest.raises(ValueError):
        e.run_parallel_backtest({}, lambda d: d, [{}])
    with pytest.raises(ValueError):
        e.optimize_strategy_parameters(None, lambda d: d, {'a': 'xy'})


