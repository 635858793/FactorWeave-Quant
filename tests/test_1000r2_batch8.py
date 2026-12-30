"""批次8: 数据层 P0 回归。"""
import inspect
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_adjustment_types_local_calc_not_gated():
    from core.real_data_provider import RealDataProvider
    obj = RealDataProvider.__new__(RealDataProvider)
    assert obj._get_plugin_adjustment_types("通达信") == ["none", "qfq", "hfq"]


def test_specified_source_skips_db_priority():
    # 指定源时DB优先不得截胡:DB loader抛错也不应被调用,应直达指定源匹配失败
    from types import SimpleNamespace
    import pytest
    from core.plugin_types import AssetType, DataType
    from core.services.uni_plugin_data_manager import (
        RequestContext, UniPluginDataManager)
    mgr = UniPluginDataManager.__new__(UniPluginDataManager)
    mgr.stats = {"total_requests": 0, "cache_hits": 0, "failed_requests": 0, "successful_requests": 0}
    mgr._update_avg_response_time = lambda t: None
    mgr._generate_cache_key = lambda *a, **k: "k"
    mgr._get_from_cache = lambda k: None
    def _boom(*a, **k):
        raise AssertionError("指定源时不应走DB优先")
    mgr._load_kline_from_database = _boom
    mgr.plugin_center = SimpleNamespace(
        data_source_plugins={},
        get_available_plugins=lambda *a: [],
        get_plugin=lambda pid: None)
    ctx = RequestContext(asset_type=AssetType.STOCK_A,
                         data_type=DataType.HISTORICAL_KLINE, symbol="600519")
    with pytest.raises(RuntimeError, match="拒绝静默换源"):
        mgr._execute_data_request(ctx, "get_kline_data", data_source="sina_plugin")


def test_incremental_adjustment_threaded():
    from core.services.unified_data_manager import UnifiedDataManager
    sig = inspect.signature(UnifiedDataManager._incremental_fill_kdata)
    assert "adjustment" in sig.parameters
    src = (ROOT / "core/services/unified_data_manager.py").read_text(
        encoding="utf-8")
    assert "{freq}|{adjustment}|{count}" in src
