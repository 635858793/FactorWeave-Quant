"""批次10回归: 假健康/假连接/静默死按钮不得回归。"""
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_duckdb_health_status_matches_rw_result(tmp_path):
    from core.database.duckdb_manager import DuckDBConnectionPool as DuckDBManager
    mgr = DuckDBManager(str(tmp_path / "h.duckdb"), pool_size=2)
    try:
        stats = mgr.health_check()
    finally:
        mgr.close_all_connections() if hasattr(mgr, "close_all_connections") else None
    # status 必须与读写测试结果一致, 不得硬编码 healthy
    assert (stats["status"] == "healthy") == bool(stats["rw_test_passed"])
    if not stats["rw_test_passed"]:
        assert stats["status"] == "degraded" and stats["rw_test_error"]


def test_kline_repository_fallback_is_not_connected():
    src = (ROOT / "core/data/repository.py").read_text(encoding="utf-8")
    seg = src[src.index("class KlineRepository"):src.index("class MarketRepository")] \
        if "class MarketRepository" in src else src[src.index("class KlineRepository"):]
    # fallback 空管理器后必须 return False(与 MarketRepository 一致)
    assert "_create_fallback_data_manager()\n                    return False" in seg
    assert "_create_fallback_data_manager()\n            return True" not in seg


def test_analysis_widget_unimplemented_shows_message():
    src = (ROOT / "gui/widgets/analysis_widget.py").read_text(encoding="utf-8")
    for name in ["趋势分析", "波浪分析", "情绪分析", "板块资金流分析", "热点分析"]:
        assert f'QMessageBox.information(self, "提示", "{name}功能暂未实现")' in src
