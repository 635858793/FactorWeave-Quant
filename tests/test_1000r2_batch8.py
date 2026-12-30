"""批次8: 数据层 P0 回归。"""
import inspect
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_adjustment_types_local_calc_not_gated():
    from core.real_data_provider import RealDataProvider
    obj = RealDataProvider.__new__(RealDataProvider)
    assert obj._get_plugin_adjustment_types("通达信") == ["none", "qfq", "hfq"]


def test_specified_source_skips_db_priority():
    src = (ROOT / "core/services/uni_plugin_data_manager.py").read_text(
        encoding="utf-8")
    assert "and not params.get('data_source')" in src


def test_incremental_adjustment_threaded():
    from core.services.unified_data_manager import UnifiedDataManager
    sig = inspect.signature(UnifiedDataManager._incremental_fill_kdata)
    assert "adjustment" in sig.parameters
    src = (ROOT / "core/services/unified_data_manager.py").read_text(
        encoding="utf-8")
    assert "{freq}|{adjustment}|{count}" in src
