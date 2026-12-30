"""R8 首批回归：akshare 改名兼容、公式 AST、假数据清理、huobi 恢复。"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_akshare_renamed_apis_have_fallback():
    for rel in [
        "plugins/data_sources/stock/akshare_plugin.py",
        "core/services/sector_fund_flow_service.py",
        "core/services/unified_data_manager.py",
        "gui/widgets/analysis_tabs/sector_flow_tab_pro.py",
    ]:
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "ak.stock_sector_fund_flow_rank(" not in text, rel
        assert "ak.stock_zh_a_hist(" not in text, rel
    wrapper = (ROOT / "plugins/data_sources/utils/akshare_wrapper.py").read_text(
        encoding="utf-8")
    assert "stock_zh_a_hist_em" in wrapper


def test_level2_formula_test_path_has_ast_whitelist():
    text = (ROOT / "gui/widgets/enhanced_ui/level2_data_panel.py").read_text(
        encoding="utf-8")
    # 两条 eval 路径都必须有 AST 属性/名称白名单
    assert text.count("_ast.Attribute") >= 2


def test_simulated_data_generators_removed():
    text = (ROOT / "data/data_loader.py").read_text(encoding="utf-8")
    assert "create_simulated" not in text


def test_huobi_plugin_restored():
    assert (ROOT / "plugins/data_sources/crypto/huobi_plugin.py").exists()


def test_ema_nan_head_does_not_poison():
    import numpy as np
    from backtest.panel_engine import ema_cross_signals
    v = np.concatenate([np.linspace(20, 10, 60),
                        np.linspace(10, 25, 60)]).reshape(-1, 1)
    w = np.vstack([np.full((10, 1), np.nan), v])
    assert int((ema_cross_signals(w) != 0).sum()) >= 1


def test_evaluate_filters_tasks_by_owner():
    text = (ROOT / "core/services/strategy_service.py").read_text(
        encoding="utf-8")
    assert "_config_visible(owner_id, task.strategy_config)" in text


def test_panel_param_validation():
    import numpy as np
    import pytest
    from backtest.panel_engine import run_panel_backtest
    p = np.full((10, 1), 10.0)
    with pytest.raises(ValueError):
        run_panel_backtest(["600519"], p, p, np.zeros_like(p),
                           position_size=2.0)
    with pytest.raises(ValueError):
        run_panel_backtest(["600519"], p, p, np.zeros_like(p),
                           volume=np.zeros((5, 1)))


def test_api_rows_cap_column_dict():
    text = (ROOT / "api_server.py").read_text(encoding="utf-8")
    assert "_rows_exceeds(stock_data)" in text
    assert "组合总行数" in text
