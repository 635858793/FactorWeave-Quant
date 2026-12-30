"""第三轮1000批次4: 指定源精确匹配/逐根溯源保留回归。"""
import pandas as pd
import pytest


def test_per_bar_data_source_preserved():
    from core.importdata.import_execution_engine import DataImportExecutionEngine
    eng = DataImportExecutionEngine.__new__(DataImportExecutionEngine)
    df = pd.DataFrame({
        "symbol": ["600519"] * 4,
        "datetime": pd.date_range("2026-01-01", periods=4),
        "open": [1.0] * 4, "high": [1.0] * 4, "low": [1.0] * 4,
        "close": [1.0] * 4, "volume": [100] * 4,
        "data_source": ["src_a", "src_a", "src_b", "unknown"],
    })
    out = eng._standardize_kline_data_fields(df, data_source="src_a")
    assert list(out["data_source"]) == ["src_a", "src_a", "src_b", "src_a"]


def test_specified_source_no_exact_match_fails_closed():
    # 子串猜测必须失败,禁止静默换源:真跑_execute_data_request
    from types import SimpleNamespace
    from core.plugin_types import AssetType, DataType
    from core.services.uni_plugin_data_manager import (
        RequestContext, UniPluginDataManager)
    mgr = UniPluginDataManager.__new__(UniPluginDataManager)
    mgr.stats = {"total_requests": 0, "cache_hits": 0, "failed_requests": 0, "successful_requests": 0}
    mgr._update_avg_response_time = lambda t: None
    mgr._generate_cache_key = lambda *a, **k: "k"
    mgr._get_from_cache = lambda k: None
    plugin = SimpleNamespace(
        plugin_info=SimpleNamespace(name="sina_plugin", chinese_name="新浪"),
        name="sina_plugin")
    mgr.plugin_center = SimpleNamespace(
        data_source_plugins={"sina_plugin": plugin},
        get_available_plugins=lambda *a: ["sina_plugin"],
        get_plugin=lambda pid: plugin)
    ctx = RequestContext(asset_type=AssetType.STOCK_A,
                         data_type=DataType.HISTORICAL_KLINE, symbol="600519")
    with pytest.raises(RuntimeError, match="拒绝静默换源"):
        mgr._execute_data_request(ctx, "get_kline_data", data_source="sina")


def test_import_task_config_plugin_id_field():
    from core.importdata.import_config_manager import ImportTaskConfig, DataFrequency, ImportMode
    cfg = ImportTaskConfig(task_id="t", name="n", data_source="data_sources.stock.sina_plugin",
                           plugin_id="data_sources.stock.sina_plugin",
                           asset_type="股票", data_type="K线数据", symbols=["600519"],
                           frequency=DataFrequency.DAILY, mode=ImportMode.BATCH)
    assert cfg.plugin_id == "data_sources.stock.sina_plugin"
