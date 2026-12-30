"""多资产类型支持测试 (真断言版)。

原文件 5 个 print/log 脚本式假测试 (含纯伪代码视图/数据流说明) 已清理:
路由与缓存键隔离改走生产代码断言, 伪代码说明不冒充测试。
"""
import inspect
import sys
from pathlib import Path

import pandas as pd

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from core.plugin_types import AssetType
from core.asset_database_manager import AssetSeparatedDatabaseManager
from core.services.unified_data_manager import UnifiedDataManager

SIX_ASSETS = [AssetType.STOCK_A, AssetType.CRYPTO, AssetType.FUTURES,
              AssetType.FOREX, AssetType.INDEX, AssetType.FUND]


def test_database_routing():
    """6 种资产路由到互不相同的库路径, 且同资产路由确定。"""
    manager = AssetSeparatedDatabaseManager.get_instance()
    paths = [manager.get_database_path(a) for a in SIX_ASSETS]
    assert len(set(paths)) == len(SIX_ASSETS), paths
    for asset, path in zip(SIX_ASSETS, paths):
        assert path.endswith(".duckdb"), path
        assert manager.get_database_path(asset) == path


def test_kdata_query_with_asset_type():
    """request_data 契约含 asset_type 且默认 STOCK_A (参数透传入口)。"""
    sig = inspect.signature(UnifiedDataManager.request_data)
    assert "asset_type" in sig.parameters
    assert sig.parameters["asset_type"].default is AssetType.STOCK_A
    get_kdata_sig = inspect.signature(UnifiedDataManager.get_kdata)
    assert get_kdata_sig.parameters["asset_type"].default is AssetType.STOCK_A


def test_cache_key_isolation():
    """同代码不同资产类型走生产 get_kdata 时缓存键必须不同。"""
    udm = UnifiedDataManager.__new__(UnifiedDataManager)
    seen_keys = []
    cached = pd.DataFrame({"close": [1.0]})

    def fake_get_cached(key):
        seen_keys.append(key)
        return cached

    udm._get_cached_data = fake_get_cached
    out_a = udm.get_kdata("000001", asset_type=AssetType.STOCK_A)
    out_i = udm.get_kdata("000001", asset_type=AssetType.INDEX)
    assert out_a is cached and out_i is cached
    assert len(seen_keys) == 2
    assert seen_keys[0] != seen_keys[1], seen_keys
    assert AssetType.STOCK_A.value in seen_keys[0]
    assert AssetType.INDEX.value in seen_keys[1]
