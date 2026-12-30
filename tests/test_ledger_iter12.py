"""台账迭代12: 编造指标清理回归。"""
import numpy as np


def test_data_router_cache_ratio_real():
    from core.data_router import DataRouter
    r = DataRouter.__new__(DataRouter)
    r._cache_hits = 0
    r._cache_misses = 0
    r._route_cache = {"k": object()}
    assert r._calculate_cache_hit_ratio() == 0.0  # 有缓存条目不再编造0.8
    r._cache_hits = 3
    r._cache_misses = 1
    assert r._calculate_cache_hit_ratio() == 0.75


def test_data_router_prior_not_measured():
    from core.data_router import DataSourceInfo, DataSource, AssetType, DataType
    info = DataSourceInfo(source=DataSource.SINA, asset_types=[AssetType.STOCK_A],
                          data_types=[DataType.HISTORICAL_KLINE], success_rate=0.88)
    assert info.health_samples == 0  # 先验权重未实测


def test_selection_default_metrics_zero():
    from core.ai.intelligent_selection.selection_strategy import ModelSelectionStrategy
    m = ModelSelectionStrategy._create_default_metrics.__wrapped__ if hasattr(
        ModelSelectionStrategy._create_default_metrics, "__wrapped__") else None
    strat = object.__new__(ModelSelectionStrategy)
    metrics = strat._create_default_metrics()
    assert metrics.accuracy == 0.0
    assert metrics.precision == 0.0
    assert metrics.f1_score == 0.0


def test_forecast_accuracy_not_fabricated():
    from core.advanced_optimization.performance.advanced_performance_analytics import (
        TrendPredictor)
    a = object.__new__(TrendPredictor)
    vals = list(100 + np.cumsum(np.random.RandomState(1).randn(30)))
    ma = a._moving_average_prediction("m", vals, list(range(30)), 10)
    assert ma.forecast_accuracy == 0.0
    assert ma.change_probability == 0.0
    poly = a._polynomial_prediction("m", vals, list(range(30)), 10)
    assert 0.0 <= poly.forecast_accuracy <= 1.0  # R2拟合优度
