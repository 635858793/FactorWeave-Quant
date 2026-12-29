"""Rounds100 API/arch regression (plain python runnable)."""
import pathlib, sys, tempfile, os
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from core.api_tenancy import TenantStore

def test_refund_cross_month():
    with tempfile.TemporaryDirectory() as d:
        st = TenantStore(db_path=os.path.join(d, "t.sqlite"))
        t, raw = st.create("u1", "free")
        ok, info = st.meter(t)
        assert ok and info["used"] == 1
        st.refund(t, month=info["month"])
        assert t.usage[info["month"]] == 0
        # refund with wrong month must not touch reservation month
        st.meter(t)
        st.refund(t, month="1999-01")
        assert t.usage[info["month"]] == 1

def test_revoke_clears_usage():
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "t.sqlite")
        st = TenantStore(db_path=db)
        t, raw = st.create("u2", "free"); st.meter(t)
        assert st.revoke("u2")
        st2 = TenantStore(db_path=db)
        assert st2.authenticate(raw) is None

def test_static_guards():
    root = pathlib.Path(__file__).resolve().parents[1]
    api = (root / "api_server.py").read_text()
    assert "AnalysisService" in api and "get_service('analysis_service')" not in api
    sec = (root / "core/api_security.py").read_text()
    assert "Admin scope required" in sec
    assert "Request body too large" in sec
    assert "SecurityMiddleware" in api
    assert api.count("except HTTPException:") >= 10
    hybrid = (root / "core/services/hybrid_recommendation_engine.py").read_text()
    assert "secrets.token_urlsafe" in hybrid
    duck = (root / "core/database/duckdb_manager.py").read_text()
    assert "db_file.unlink" not in duck and "wal_file.unlink" not in duck

if __name__ == "__main__":
    test_refund_cross_month(); test_revoke_clears_usage(); test_static_guards()
    print("rounds100_api 3/3 PASS")
