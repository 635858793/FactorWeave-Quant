"""Quant/architecture/product guards (stdlib+pandas only, CI-light)."""
import pathlib
from datetime import date

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_price_limits_by_board():
    from core.quant_rules import price_limit_pct, limit_prices
    assert price_limit_pct("600000") == 0.10
    assert price_limit_pct("300750") == 0.20
    assert price_limit_pct("688981") == 0.20
    assert price_limit_pct("920001") == 0.30
    assert price_limit_pct("600000", is_st=True) == 0.05
    assert limit_prices(10.0, "600000") == (11.0, 9.0)


def test_tradeability_limit_suspension_t1():
    from core.quant_rules import tradeability, sellable_quantity
    assert not tradeability("600000", 11.0, 10.0, 1000).can_buy      # limit up
    assert not tradeability("600000", 9.0, 10.0, 1000).can_sell      # limit down
    t = tradeability("600000", 10.0, 10.0, 0)
    assert not t.can_buy and not t.can_sell                          # suspended
    assert not tradeability("600000", 10.0, 10.0, 1000, sellable_qty=0).can_sell
    assert sellable_quantity([(date(2026, 1, 1), 100), (date(2026, 1, 2), 50)],
                             date(2026, 1, 2)) == 100                # T+1


def test_adjustment_applied_once_not_compounded():
    from core.quant_rules import CorpAction, adjustment_factors
    dates = [date(2026, 1, d) for d in range(1, 8)]
    acts = [CorpAction(date(2026, 1, 3), bonus_ratio=0.5)]           # 10送5
    hfq = adjustment_factors(dates, acts, "hfq")
    assert hfq[:2] == [1.0, 1.0] and all(abs(f - 1.5) < 1e-9 for f in hfq[2:])
    qfq = adjustment_factors(dates, acts, "qfq")
    assert abs(qfq[-1] - 1.0) < 1e-9 and abs(qfq[0] - 2 / 3) < 1e-9   # latest unchanged
    cash = adjustment_factors(dates, [CorpAction(date(2026, 1, 3),
                              cash_per_share=1.0, ref_close=11.0)], "hfq")
    assert abs(cash[-1] - 1.1) < 1e-9                                 # 11/(11-1)


def test_adjustment_calculator_source_fixed():
    src = (ROOT / "core/utils/adjustment_calculator.py").read_text(errors="ignore")
    assert "cumulative_factor *=" not in src
    assert "adjustment_factors" in src


def test_point_in_time_and_panel():
    from core.quant_rules import point_in_time_score, assert_panel_grouped
    assert point_in_time_score(0.9, None, date(2020, 1, 1)) is None   # no backfill
    assert point_in_time_score(0.9, date(2026, 1, 2), date(2026, 1, 1)) is None
    assert point_in_time_score(0.9, date(2026, 1, 1), date(2026, 1, 2)) == 0.9
    assert_panel_grouped([{"symbol": "a", "date": 1}, {"symbol": "a", "date": 2},
                          {"symbol": "b", "date": 1}])
    try:
        assert_panel_grouped([{"symbol": "a", "date": 1}, {"symbol": "b", "date": 1},
                              {"symbol": "a", "date": 2}])
        raise AssertionError("interleaved panel accepted")
    except ValueError:
        pass
    src = (ROOT / "core/services/ai_selection_backtest_service.py").read_text(errors="ignore")
    assert "pit_flag" in src and "score_as_of" in src


def test_risk_never_blocks_closing_and_idempotency():
    from core.quant_rules import risk_gate, IdempotencyRegistry
    assert risk_gate("sell", True)[0] and risk_gate("cover", True)[0]
    assert not risk_gate("buy", True)[0] and not risk_gate("short", True)[0]
    src = (ROOT / "core/trading/order_validator.py").read_text(errors="ignore")
    assert "is_closing_order" in src
    reg = IdempotencyRegistry()
    oid, new = reg.claim("k1", "order-1")
    oid2, new2 = reg.claim("k1", "order-2")
    assert new and not new2 and oid == oid2 == "order-1"
    src = (ROOT / "core/services/trading_service.py").read_text(errors="ignore")
    assert "client_order_id" in src


def test_chunk_carry_and_tradeability_wired():
    src = (ROOT / "backtest/backtest_optimizer.py").read_text(errors="ignore")
    for token in ("_core_state", "carry_cash", "can_buy", "prev_signal", "warmup"):
        assert token in src, token


def test_sql_identifier_and_no_unvalidated_fallback():
    from core.quant_rules import validate_sql_identifier
    assert validate_sql_identifier("kline_daily") == "kline_daily"
    for bad in ("a;DROP TABLE x", 'a"b', "1abc", "a b"):
        try:
            validate_sql_identifier(bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    src = (ROOT / "core/utils/database_utils.py").read_text(errors="ignore")
    assert "DEFAULT VALUES" not in src and "SET id = id" not in src


def test_tenancy_quota_and_key_not_stored():
    from core.api_tenancy import TenantStore, PLANS
    store = TenantStore()
    tenant, raw = store.create("t1", "free")
    assert raw not in tenant.key_hash and store.authenticate(raw) is tenant
    assert store.authenticate("wrong") is None
    tenant.usage["2026-01"] = PLANS["free"]["monthly_requests"]
    from datetime import datetime, timezone
    allowed, info = store.meter(tenant, datetime(2026, 1, 15, tzinfo=timezone.utc))
    assert not allowed and info["quota"] == PLANS["free"]["monthly_requests"]
    src = (ROOT / "api_server.py").read_text(errors="ignore")
    assert "auto-generated key:" not in src and "/api/usage" in src


def test_core_gui_coupling_ratchet_and_headless_import():
    import re
    # Honest ratchet: count ALL gui/PyQt refs (incl. indented lazy) and
    # top-level refs outside the presentation dirs misplaced under core/.
    total = top_nonui = 0
    for f in (ROOT / "core").rglob("*.py"):
        src = f.read_text(errors="ignore")
        total += len(re.findall(r"(from gui|import gui|from PyQt5|import PyQt5)", src))
        if not any(x in str(f) for x in ("coordinators", "core/ui", "ui_integration")):
            top_nonui += len(re.findall(
                r"^(from gui|import gui|from PyQt5|import PyQt5)", src, re.M))
    assert total <= 265, f"core gui/PyQt refs grew: {total} > 265 (ratchet)"
    assert top_nonui <= 44, f"non-UI core top-level Qt/gui grew: {top_nonui} > 44"
    # Real headless import of pure modules (not string assertions).
    import core.cost_model, core.api_tenancy, core.risk_metrics  # noqa: F401


def test_docker_and_coverage_config():
    backend = (ROOT / "Dockerfile.backend").read_text()
    assert "api_server:app" in backend and "web.backend" not in backend
    assert "requirements-base.txt" in backend
    frontend = (ROOT / "Dockerfile.frontend").read_text()
    assert "COPY package" not in frontend
    assert (ROOT / ".coveragerc").exists()
    assert "[coverage:" not in (ROOT / "pytest.ini").read_text()
    compose = (ROOT / "docker-compose.yml").read_text()
    assert "postgres" not in compose and "redis" not in compose  # unused services removed
    assert "nginx/ssl" not in compose  # missing ssl dir broke startup


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(ROOT))
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"{len(fns)}/{len(fns)} PASS")
