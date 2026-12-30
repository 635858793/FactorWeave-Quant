"""迭代13回归：编造指标/假成功新切片 + G12返回值。"""
import pandas as pd
import pytest


def test_validate_data_quality_no_fabricated_scores():
    from core.services.enhanced_data_manager import DataQualityMonitor
    mgr = object.__new__(DataQualityMonitor)
    r = mgr.validate_data_quality({'records': [{'a': 1}, {'a': 2}]})
    assert r['overall_quality'] == 'unknown'
    assert r['accuracy'] is None and r['consistency'] is None
    assert r['completeness'] == 1.0
    r2 = mgr.validate_data_quality({})
    assert r2['overall_quality'] == 'poor' and r2['completeness'] == 0.0
    assert mgr.start_monitoring() is False


def test_market_environment_fail_closed():
    from core.market_environment import MarketEnvironment
    a = MarketEnvironment()
    assert a.analyze(pd.DataFrame({'x': [1]})) is False
    assert a.analyze(None) is False


def test_fault_tolerance_default_callbacks_not_fake_success():
    from core.services.fault_tolerance_manager import FaultToleranceManager, FailureEvent, RecoveryAction
    mgr = FaultToleranceManager()
    from datetime import datetime
    ev = FailureEvent(node_id='n1', failure_type='x', severity='high',
                      timestamp=datetime.now(), description='x')
    for action in RecoveryAction:
        cb = mgr.recovery_engine.recovery_callbacks.get(action)
        if cb is not None:
            assert cb(ev) is False


def _can_make(cls):
    try:
        cls(node_id='n1', description='x')
        return True
    except Exception:
        return False


def test_legacy_adapter_config_not_fake():
    from core.services.legacy_datasource_adapter import LegacyDataSourceAdapter
    ad = LegacyDataSourceAdapter(object(), 'sina')
    assert ad.update_config({'timeout': 5}) is False
    ok, msg = ad.validate_config({'timeout': 5})
    assert ok is False and msg

    class Src:
        def update_config(self, c):
            return True
        def validate_config(self, c):
            return True, ''
    ad2 = LegacyDataSourceAdapter(Src(), 'sina')
    assert ad2.update_config({}) is True
    assert ad2.validate_config({}) == (True, '')


def test_plugin_manager_config_rejection_propagates():
    from core.plugin_manager import PluginManager
    pm = object.__new__(PluginManager)
    class P:
        def update_config(self, c):
            return False
    pm.plugin_instances = {'p': P()}
    pm.plugin_metadata = {}
    pm.enhanced_plugins = {}
    assert pm.update_plugin_config('p', {}) is False


def test_cache_clear_namespace_error_distinguished():
    from core.services.cache_service import CacheService
    svc = object.__new__(CacheService)
    import threading
    svc._namespace_lock = threading.RLock()
    svc._namespaces = {'ns': object()}  # 无keys属性触发异常
    assert svc.clear_namespace('ns') == -1
    assert svc.clear_namespace('missing') == 0


def test_model_activation_failure_blocks_switch(tmp_path):
    from core.services.model_training_service import ModelTrainingService
    svc = object.__new__(ModelTrainingService)
    import threading
    svc._version_lock = threading.RLock()
    svc._model_versions = {
        'v1': {'is_current': True, 'model_file_path': str(tmp_path / 'gone.pkl'), 'model_type': 'x'},
        'v2': {'is_current': False, 'model_file_path': str(tmp_path / 'gone2.pkl'), 'model_type': 'x'},
    }
    svc._model_storage_path = tmp_path
    svc._database_service = None
    class Bus:
        def publish(self, *a, **k):
            pass
    svc._event_bus = Bus()
    with pytest.raises(RuntimeError):
        svc.set_current_version('v2')
    assert svc._model_versions['v1']['is_current'] is True
    assert svc._model_versions['v2']['is_current'] is False
