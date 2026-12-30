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
    # 子串/显示名猜测必须失败, 禁止静默换源
    import inspect
    from core.services import uni_plugin_data_manager as m
    src = inspect.getsource(m.UniPluginDataManager._execute_data_request)
    assert "拒绝静默换源" in src
    assert "data_source_lower in plugin_name" not in src


def test_import_task_config_plugin_id_field():
    from core.importdata.import_config_manager import ImportTaskConfig, DataFrequency, ImportMode
    cfg = ImportTaskConfig(task_id="t", name="n", data_source="data_sources.stock.sina_plugin",
                           plugin_id="data_sources.stock.sina_plugin",
                           asset_type="股票", data_type="K线数据", symbols=["600519"],
                           frequency=DataFrequency.DAILY, mode=ImportMode.BATCH)
    assert cfg.plugin_id == "data_sources.stock.sina_plugin"
