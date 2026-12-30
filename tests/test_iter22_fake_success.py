"""台账迭代22回归: 假成功/假设健康/未知满分/response_time占位。"""
import pandas as pd


def test_cross_asset_all_failed_not_success():
    from core.cross_asset_query_engine import CrossAssetQueryEngine, QueryExecutionPlan
    from core.plugin_types import AssetType
    eng = CrossAssetQueryEngine.__new__(CrossAssetQueryEngine)
    from concurrent.futures import ThreadPoolExecutor
    eng.executor = ThreadPoolExecutor(max_workers=2)
    eng._execute_single_asset_query = lambda a, q: (_ for _ in ()).throw(RuntimeError("boom"))
    plan = QueryExecutionPlan(request=None, asset_queries={AssetType.STOCK_A: "select 1"},
                              execution_order=[AssetType.STOCK_A],
                              estimated_cost=0.0, parallel_execution=True)
    try:
        r = eng._execute_parallel_query(plan)
        assert r.success is False and r.errors
        r2 = eng._execute_sequential_query(plan)
        assert r2.success is False and r2.errors
    finally:
        eng.executor.shutdown(wait=False)


def test_enhanced_quality_garbage_not_high():
    from core.services.enhanced_data_quality_monitor import EnhancedDataQualityMonitor
    mon = EnhancedDataQualityMonitor.__new__(EnhancedDataQualityMonitor)
    mon.quality_thresholds = {}
    df = pd.DataFrame([{'x': 'garbage'}])
    assert mon._calculate_accuracy(df, 's', 'unknown') is None
    assert mon._calculate_timeliness(df, 'unknown') is None
    assert mon._calculate_validity(df, 'unknown') is None
    from core.services.enhanced_data_quality_monitor import QualityDimension
    overall = mon._calculate_overall_score({
        QualityDimension.COMPLETENESS: 1.0, QualityDimension.ACCURACY: None,
        QualityDimension.TIMELINESS: None, QualityDimension.CONSISTENCY: 1.0,
        QualityDimension.VALIDITY: None, QualityDimension.UNIQUENESS: 1.0})
    assert overall == 0.0


def test_enhanced_manager_non_kline_unknown():
    from core.services.enhanced_data_manager import DataQualityMonitor
    mgr = DataQualityMonitor.__new__(DataQualityMonitor)
    df = pd.DataFrame([{'x': 'garbage'}])
    assert mgr._check_accuracy_enhanced(df, 'unknown') is None
    assert mgr.calculate_quality_score(df, 'unknown') == 0.0


def test_health_result_defaults_unmeasured():
    from core.data_source_extensions import HealthCheckResult
    r = HealthCheckResult(is_healthy=False, message="x")
    assert r.response_time is None and r.status_code is None


def test_success_defaults_false():
    from core.tet_data_pipeline import StandardData
    from core.database.duckdb_operations import QueryResult
    import inspect
    assert inspect.signature(StandardData).parameters['success'].default is False
    assert inspect.signature(QueryResult).parameters['success'].default is False
    from core.migration.migration_monitor import MigrationMonitor
    assert inspect.signature(MigrationMonitor.complete_migration).parameters['success'].default is False


def test_plugin_network_unimplemented_not_success():
    from core.network.plugin_network_registry import PluginNetworkRegistry
    reg = PluginNetworkRegistry.__new__(PluginNetworkRegistry)
    reg.registered_plugins = {}
    reg.known_endpoints = {}

    class Fake:
        def get_default_endpoints(self):
            return []
        def get_network_config_schema(self):
            return {}
    assert reg.register_plugin_network_config('p1', 'P', Fake()) is False
    assert reg.registered_plugins['p1']['network_registered'] is False


def test_endpoint_probe_unreachable():
    from core.network.plugin_network_registry import PluginNetworkRegistry
    from core.network.universal_network_config import NetworkEndpoint
    ep = NetworkEndpoint(name='x', url='http://127.0.0.1:9/', timeout=1)
    assert PluginNetworkRegistry._probe_endpoint(ep) is False
    assert PluginNetworkRegistry._probe_endpoint(
        NetworkEndpoint(name='y', url='not-a-url')) is False


def test_template_cached_health_replays_last():
    from plugins.data_sources.templates.base_plugin_template import BasePluginTemplate

    class Fake(BasePluginTemplate):
        def _get_default_config(self):
            return {}
        def _check_dependencies(self):
            return True
        def _establish_connection(self):
            return False
        def _perform_health_check(self):
            return False
        def _cleanup(self):
            pass
        def get_supported_asset_types(self):
            return []
        def get_supported_data_types(self):
            return []
        def get_kdata(self, *a, **k):
            return None

    plugin = Fake()
    assert plugin._health_score is None
    first = plugin.health_check()
    assert first.is_healthy is False
    cached = plugin.health_check()  # 缓存窗内不得翻成健康
    assert cached.is_healthy is False
    assert cached.extra_info.get('cached') is True
