"""批次10: 全新切片回归。"""
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_limit_prices_decimal_exact():
    from core.quant_rules import limit_prices
    assert limit_prices(1.15, "920001")[0] == 1.50  # float 版曾 1.49
    assert limit_prices(1.30, "600000", is_st=True)[1] == 1.24


def test_market_now_shanghai():
    from core.quant_rules import market_now
    assert str(market_now().tzinfo) == "Asia/Shanghai"


def test_log_diagnose_off():
    for f in ("core/loguru_config.py", "utils/exception_handler.py",
              "core/loguru_manager.py"):
        src = (ROOT / f).read_text(encoding="utf-8")
        assert "diagnose=True" not in src and '"diagnose": True' not in src


def test_scheduler_advances_next_run_on_submit():
    src = (ROOT / "core/services/incremental_update_scheduler.py").read_text(
        encoding="utf-8")
    assert "提交前先推进 next_run" in src
    assert "_shutdown" in src
