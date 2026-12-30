"""迭代29: 增量合并整表复检、质量分陈旧分龄、T6清零。"""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pandas as pd


def _bare_udm(monkeypatch, db_score, check_date, assessed):
    from core.services.unified_data_manager import UnifiedDataManager
    udm = UnifiedDataManager.__new__(UnifiedDataManager)
    udm._quality_score_dates = {"600519_1d": check_date}
    monkeypatch.setattr(udm, "_get_db_quality_score", lambda *a, **k: db_score)
    monkeypatch.setattr(udm, "_assess_kline_quality", lambda df: assessed)
    return udm


def test_stale_quality_score_reassessed(monkeypatch):
    # 旧高分(评估日早于数据最新日)不得给增量新行背书:现场低分则不放行
    df = pd.DataFrame({"datetime": pd.to_datetime(["2026-12-29", "2026-12-30"]),
                       "close": [10.0, 10.1]})
    udm = _bare_udm(monkeypatch, 95.0, "2026-12-01", 30.0)
    assert udm._db_read_quality_ok(df, "600519", "1d", None) is False
    # 现场复评高分才放行
    udm = _bare_udm(monkeypatch, 95.0, "2026-12-01", 88.0)
    assert udm._db_read_quality_ok(df, "600519", "1d", None) is True
    # 复评不出 fail-closed
    udm = _bare_udm(monkeypatch, 95.0, "2026-12-01", None)
    assert udm._db_read_quality_ok(df, "600519", "1d", None) is False


def test_fresh_quality_score_trusted(monkeypatch):
    # 评估日覆盖数据最新日:用存量分,不现场复评(assessed低分也不影响)
    df = pd.DataFrame({"datetime": pd.to_datetime(["2026-12-29", "2026-12-30"]),
                       "close": [10.0, 10.1]})
    udm = _bare_udm(monkeypatch, 95.0, "2026-12-30", 0.0)
    assert udm._db_read_quality_ok(df, "600519", "1d", None) is True
    udm = _bare_udm(monkeypatch, 40.0, "2026-12-30", 99.0)
    assert udm._db_read_quality_ok(df, "600519", "1d", None) is False


def _merged_udm(monkeypatch, quality_ok, persisted):
    from core.services.unified_data_manager import UnifiedDataManager
    udm = UnifiedDataManager.__new__(UnifiedDataManager)
    udm._kdata_incremental_checked = {}
    udm._kdata_history_exhausted = {}
    udm._kdata_incremental_ttl = 6 * 3600
    new_df = pd.DataFrame({
        "datetime": pd.to_datetime(["2020-01-03"]),
        "open": [10.0], "high": [10.5], "low": [9.9], "close": [10.2],
        "volume": [1000.0], "symbol": ["600519"],
        "data_source": ["eastmoney"], "adj_type": ["none"]})
    monkeypatch.setattr(udm, "_fetch_kdata_from_tet",
                        lambda *a, **k: (new_df.copy(), "eastmoney"))
    monkeypatch.setattr(udm, "_quality_ok_df",
                        lambda df, symbol="": quality_ok)
    monkeypatch.setattr(
        udm, "_persist_kdata_to_duckdb",
        lambda *a, **k: persisted.append(len(a[0]) if a else 0))
    return udm


def _db_df():
    return pd.DataFrame({
        "datetime": pd.to_datetime(["2020-01-02"]),
        "open": [9.8], "high": [10.1], "low": [9.7], "close": [10.0],
        "volume": [900.0], "symbol": ["600519"],
        "data_source": ["eastmoney"], "adj_type": ["none"]})


def test_incremental_merged_whole_table_recheck(monkeypatch):
    from core.plugin_types import AssetType
    persisted = []
    udm = _merged_udm(monkeypatch, quality_ok=False, persisted=persisted)
    out = udm._incremental_fill_kdata(
        "600519", "1d", 1, _db_df(), AssetType.STOCK_A)
    assert out is None, "整表质量门未过不得交付合并结果"
    assert persisted == [], "整表质量门未过不得落库"


def test_incremental_merged_passes_recheck(monkeypatch):
    from core.plugin_types import AssetType
    persisted = []
    udm = _merged_udm(monkeypatch, quality_ok=True, persisted=persisted)
    out = udm._incremental_fill_kdata(
        "600519", "1d", 1, _db_df(), AssetType.STOCK_A)
    assert out is not None and len(out) == 2
    assert persisted and persisted[0] >= 1


def test_compliance_zero_checks_not_pass():
    from core.services.ai_selection_risk_control_service import (
        ComplianceCheckResult, ComplianceCheckType, RiskControlReport)
    r = ComplianceCheckResult(check_type=ComplianceCheckType.REGULATORY)
    assert r.passed is False and r.compliance_score == 0.0
    assert RiskControlReport().overall_compliance_score == 0.0


def test_hybrid_missing_score_not_neutral():
    from core.services.hybrid_recommendation_engine import (
        RecommendationFusionEngine, ResultComparisonAnalyzer)
    eng = RecommendationFusionEngine.__new__(RecommendationFusionEngine)
    eng.weights = {'traditional': 0.5, 'bettafish': 0.5}
    out = eng._fuse_single_recommendation(
        {'stock_code': '600519', 'score': 0.9}, {'stock_code': '600519'})
    assert out['score'] == 0.9  # 缺失一路归一,不被0.5中性分拉低
    assert out['metadata']['missing_scores'] == ['bettafish']
    out2 = eng._fuse_single_recommendation({'stock_code': 'x'}, {'stock_code': 'x'})
    assert out2['score'] == 0.0
    assert ResultComparisonAnalyzer()._calculate_consistency_score([], []) is None


def _kline_df(symbol, ohlc, n=50):
    return pd.DataFrame({
        "datetime": pd.date_range("2026-01-01", periods=n, freq="D"),
        "open": [ohlc[0]] * n, "high": [ohlc[1]] * n,
        "low": [ohlc[2]] * n, "close": [ohlc[3]] * n,
        "volume": [1000.0] * n, "symbol": [symbol] * n,
        "data_source": ["eastmoney"] * n, "frequency": ["1d"] * n})


def test_quality_scorer_caps_zero_and_inverted():
    from core.data_quality_risk_manager import DataQualityRiskManager
    m = DataQualityRiskManager()
    good = m.assess_quality(_kline_df("600519", (10, 10.5, 9.9, 10.2)),
                            "kline", {"backfill": True})["quality_score"]
    zero = m.assess_quality(_kline_df("600519", (0, 0, 0, 0)),
                            "kline", {"backfill": True})["quality_score"]
    inv = m.assess_quality(_kline_df("600519", (10, 9, 11, 10)),
                           "kline", {"backfill": True})["quality_score"]
    assert good >= 60 and zero < 60 and inv < 60


def test_per_symbol_quality_no_dilution(monkeypatch):
    from core.asset_database_manager import AssetSeparatedDatabaseManager
    mgr = object.__new__(AssetSeparatedDatabaseManager)
    df = pd.concat([_kline_df("600519", (10, 10.5, 9.9, 10.2)),
                    _kline_df("000001", (0, 0, 0, 0))], ignore_index=True)
    records = mgr._evaluate_quality_per_symbol(df)
    by_sym = {r["symbol"]: r["score"] for r in records}
    assert by_sym["600519"] >= 60 and by_sym["000001"] < 60
    # 被拒批次不写信任分:store拒绝时_record不被调用
    import threading
    from unittest.mock import MagicMock
    mgr._write_lock = threading.Lock()
    mgr._reject_low_quality_kline_enabled = lambda: True
    recorded = []
    monkeypatch.setattr(mgr, "_record_quality_scores",
                        lambda recs, at: recorded.append(recs))
    from core.plugin_types import AssetType, DataType
    ok = mgr.store_standardized_data(df, AssetType.STOCK_A,
                                     DataType.HISTORICAL_KLINE)
    assert ok is False and recorded == []
