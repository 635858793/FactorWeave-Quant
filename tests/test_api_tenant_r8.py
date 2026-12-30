"""R8 回归: API/租户 —— 持久化假成功、重启列序、user_id 冒充、配额、legacy 默认非 admin。

真跑行为测试为主(fake sqlite DB 服务注入 StrategyService._database_service)。
"""
import asyncio
import json
import os
import pathlib
import sqlite3
import sys
import threading
from contextlib import contextmanager

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("FACTOR_TENANT_DB", "/tmp/factorweave-r8-tenants.sqlite")


# ---------- fake DB ----------
class _FakeConn:
    def __init__(self, raw, db):
        self._raw, self._db = raw, db

    def execute(self, sql, params=None):
        if self._db.fail:
            raise sqlite3.OperationalError("injected db failure")
        cur = self._raw.execute(sql, params or ())
        return cur.fetchall() if sql.strip().upper().startswith("SELECT") else None

    def commit(self):
        self._raw.commit()

    def rollback(self):
        self._raw.rollback()


class _FakeDB:
    """strategy_sqlite 替身: 真 sqlite, 可注入失败。表首列 owner_id(现行 schema)。"""

    def __init__(self):
        self.raw = sqlite3.connect(":memory:")
        self.fail = False
        self.raw.execute(
            "CREATE TABLE strategy_configs ("
            "owner_id VARCHAR(128) NOT NULL DEFAULT '',"
            "strategy_id VARCHAR(36) NOT NULL,"
            "plugin_type VARCHAR(50) NOT NULL,"
            "parameters JSON NOT NULL,"
            "enabled BOOLEAN DEFAULT TRUE,"
            "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
            "updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
            "metadata JSON DEFAULT '{}',"
            "PRIMARY KEY (owner_id, strategy_id))")
        self.raw.execute(
            "CREATE TABLE strategies (id TEXT, name TEXT, strategy_type TEXT,"
            "version TEXT, author TEXT, description TEXT, category TEXT,"
            "created_at TEXT, updated_at TEXT, is_active INTEGER,"
            "metadata TEXT, class_path TEXT)")
        self.raw.commit()

    @contextmanager
    def get_connection(self, pool_name="strategy_sqlite"):
        yield _FakeConn(self.raw, self)

    def rows(self):
        return self.raw.execute(
            "SELECT owner_id, strategy_id, parameters, metadata "
            "FROM strategy_configs ORDER BY owner_id, strategy_id").fetchall()


def _svc(db=None):
    from core.services.strategy_service import StrategyService
    svc = object.__new__(StrategyService)
    svc._strategy_configs = {}
    svc._strategy_templates = {}
    svc._strategy_groups = {}
    svc._template_store_path = None
    svc._template_lock = threading.RLock()
    svc._plugin_factories = {"factorweave": object}
    svc._backtest_tasks = {}
    svc._optimization_tasks = {}
    svc._database_service = db if db is not None else _FakeDB()
    svc._load_builtin_groups()
    return svc


# ---------- 1 持久化假成功 ----------
def test_config_crud_db_failure_rolls_back_memory():
    db = _FakeDB()
    svc = _svc(db)
    assert svc.create_strategy_config("s1", "factorweave", {"a": 1}, owner_id="alice")
    assert db.rows()[0][:2] == ("alice", "s1")  # 真落库

    db.fail = True
    assert not svc.create_strategy_config("s2", "factorweave", {}, owner_id="alice")
    assert svc.get_strategy_config("s2", owner_id="alice") is None  # 内存回滚
    assert not svc.update_strategy_config("s1", parameters={"a": 9}, owner_id="alice")
    assert svc.get_strategy_config("s1", owner_id="alice").parameters == {"a": 1}
    assert not svc.delete_strategy_config("s1", owner_id="alice")
    assert svc.get_strategy_config("s1", owner_id="alice") is not None  # 不假删

    db.fail = False
    assert svc.update_strategy_config("s1", parameters={"a": 9}, owner_id="alice")
    assert json.loads(db.rows()[0][2]) == {"a": 9}
    assert svc.delete_strategy_config("s1", owner_id="alice")
    assert db.rows() == []


def test_assign_tags_batch_persist_and_rollback():
    db = _FakeDB()
    svc = _svc(db)
    assert svc.create_strategy_config("s1", "factorweave", {}, owner_id="alice")
    assert svc.create_strategy_config("s2", "factorweave", {}, owner_id="alice")

    assert svc.assign_strategy_to_group("s1", "trend", owner_id="alice")
    assert svc.add_strategy_tags("s1", ["x", "y"], owner_id="alice")
    assert svc.batch_add_strategy_tags(["s1", "s2"], ["z"], owner_id="alice") == 2
    assert svc.batch_update_strategy_group(["s1", "s2"], "momentum",
                                           owner_id="alice") == 2
    metas = {r[1]: json.loads(r[3]) for r in db.rows()}
    assert metas["s1"]["group"] == "momentum" and metas["s1"]["tags"] == ["x", "y", "z"]
    assert metas["s2"]["tags"] == ["z"]

    db.fail = True
    assert not svc.assign_strategy_to_group("s1", "trend", owner_id="alice")
    assert svc.get_strategy_config("s1", owner_id="alice").group == "momentum"
    assert not svc.add_strategy_tags("s1", ["nope"], owner_id="alice")
    assert "nope" not in svc.get_strategy_config("s1", owner_id="alice").tags
    assert not svc.remove_strategy_tags("s1", ["x"], owner_id="alice")
    assert "x" in svc.get_strategy_config("s1", owner_id="alice").tags
    # batch 失败报 -1 且全量回滚(不部分写入)
    assert svc.batch_add_strategy_tags(["s1", "s2"], ["boom"], owner_id="alice") == -1
    assert svc.batch_update_strategy_group(["s1", "s2"], "trend", owner_id="alice") == -1
    for sid in ("s1", "s2"):
        cfg = svc.get_strategy_config(sid, owner_id="alice")
        assert "boom" not in cfg.tags and cfg.group == "momentum"


# ---------- 2 重启加载列序 ----------
def test_reload_configs_by_column_name_owner_first():
    db = _FakeDB()
    db.raw.execute(
        "INSERT INTO strategy_configs VALUES (?,?,?,?,?,?,?,?)",
        ("alice", "s1", "factorweave", json.dumps({"a": 1}), 0,
         "2026-01-01T00:00:00", "2026-01-02T00:00:00",
         json.dumps({"group": "trend", "tags": ["t"]})))
    db.raw.execute(
        "INSERT INTO strategy_configs VALUES (?,?,?,?,?,?,?,?)",
        ("bob", "s1", "factorweave", json.dumps({"a": 2}), 1,
         "2026-01-01T00:00:00", "2026-01-02T00:00:00", "{}"))
    db.raw.commit()
    svc = _svc(db)  # 模拟重启: 空内存从 DB 加载
    svc._load_strategy_configs()
    alice = svc.get_strategy_config("s1", owner_id="alice")
    bob = svc.get_strategy_config("s1", owner_id="bob")
    assert alice is not None and alice.parameters == {"a": 1}
    assert alice.enabled is False and alice.group == "trend" and alice.tags == ["t"]
    assert alice.metadata["owner_id"] == "alice"
    assert bob is not None and bob.parameters == {"a": 2} and bob.enabled is True
    assert svc.get_strategy_config("s1", owner_id="carol") is None


# ---------- 4 租户存储 cap ----------
def test_tenant_storage_caps():
    from core.services.strategy_service import StrategyTemplate, StrategyGroup
    svc = _svc()
    big = {"blob": "a" * (svc.MAX_CONFIG_BYTES + 1)}
    assert not svc.create_strategy_config("big", "factorweave", big, owner_id="alice")
    assert svc.get_strategy_config("big", owner_id="alice") is None
    assert svc.create_strategy_config("s1", "factorweave", {}, owner_id="alice")
    assert not svc.update_strategy_config("s1", parameters=big, owner_id="alice")
    assert svc.get_strategy_config("s1", owner_id="alice").parameters == {}
    # tags 数量/长度
    assert not svc.add_strategy_tags(
        "s1", [f"t{i}" for i in range(svc.MAX_TAGS_PER_CONFIG + 1)], owner_id="alice")
    assert not svc.add_strategy_tags("s1", ["x" * (svc.MAX_TAG_CHARS + 1)],
                                     owner_id="alice")
    assert svc.add_strategy_tags(
        "s1", [f"t{i}" for i in range(svc.MAX_TAGS_PER_CONFIG)], owner_id="alice")
    assert not svc.add_strategy_tags("s1", ["one-more"], owner_id="alice")  # 总数超限
    # batch 数量
    assert svc.batch_add_strategy_tags(
        [f"s{i}" for i in range(svc.MAX_BATCH_IDS + 1)], ["z"], owner_id="alice") == -1
    assert svc.batch_update_strategy_group(
        [f"s{i}" for i in range(svc.MAX_BATCH_IDS + 1)], "trend",
        owner_id="alice") == -1
    # 模板/分组单项字节
    tpl = StrategyTemplate(template_id="t1", name="x", description="a" * 300_000,
                           plugin_type="factorweave", default_parameters={})
    assert not svc.create_template(tpl, owner_id="alice")
    grp = StrategyGroup(group_id="g1", name="x", description="a" * 100_000)
    assert not svc.create_group(grp, owner_id="alice")


# ---------- 4/5 配额 units + is_admin 持久化 ----------
def test_tenant_meter_units_atomic_and_admin_persisted(tmp_path):
    from core.api_tenancy import TenantStore, hash_key
    db = str(tmp_path / "tenants.sqlite")
    st = TenantStore(db)
    t, _ = st.create("alice", "free")  # quota 1000
    assert not t.is_admin
    assert st.meter(t, units=999)[1]["used"] == 999
    allowed, info = st.meter(t, units=2)  # 超额整笔不扣
    assert not allowed and info["used"] == 999
    st.refund(t, units=9)
    assert st.check_quota(t)[1]["used"] == 990
    # is_admin 只能显式授予且落库, 重启后 authenticate 仍认
    try:
        st.register_hash("mallory", "free", hash_key("m" * 20), is_admin=True)
        raise AssertionError("is_admin without allow_reserved accepted")
    except ValueError:
        pass
    st.register_hash("legacy", "free", hash_key("k" * 20),
                     allow_reserved=True, is_admin=True)
    st2 = TenantStore(db)
    assert st2.authenticate("k" * 20).is_admin is True
    st2.register_hash("legacy", "free", hash_key("k" * 20), allow_reserved=True)
    assert TenantStore(db).authenticate("k" * 20).is_admin is False  # 默认非 admin


def _run_mw(path, body, tenant_id="t1", is_admin=False, response=b'{"ok": true}',
            status=200, compute_started=False, preset_used=0):
    from core.api_security import SecurityMiddleware
    from core.api_tenancy import TenantStore, hash_key
    store = TenantStore()
    tenant = store.register_hash(tenant_id, "free", hash_key("k" * 20),
                                 allow_reserved=True, is_admin=is_admin)
    if preset_used:
        store.meter(tenant, units=preset_used)
    seen = {}

    async def app(scope, receive, send):
        seen["called"] = True
        if compute_started:
            scope["state"]["compute_started"] = True
        await receive()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": response})

    mw = SecurityMiddleware(app, tenants=store, rate_limit_check=lambda ip: True)
    messages = [{"type": "http.request", "body": body, "more_body": False}]
    sent = []

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(m):
        sent.append(m)

    scope = {"type": "http", "path": path, "method": "POST",
             "headers": [(b"x-api-key", b"k" * 20)], "client": ("127.0.0.1", 1)}
    asyncio.run(mw(scope, receive, send))
    out = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return store, tenant, seen, out


def test_legacy_default_non_admin_metered_admin_exempt():
    store, tenant, _, status = _run_mw("/api/backtest", b"{}", tenant_id="legacy")
    assert status == 200
    assert store.check_quota(tenant)[1]["used"] == 1  # 正常计量
    _, _, seen, status = _run_mw("/api/hybrid/cache/warm", b"{}", tenant_id="legacy")
    assert status == 403 and not seen.get("called")  # 默认非 admin
    store, tenant, seen, status = _run_mw(
        "/api/hybrid/cache/warm", b"{}", tenant_id="legacy", is_admin=True)
    assert status == 200 and seen["called"]  # 显式 admin 原预期不变
    assert store.check_quota(tenant)[1]["used"] == 0  # admin 免计量


def test_optimize_combinations_pre_deduct_and_refund_rules():
    body = json.dumps({"param_space": {"fast": [5, 10], "slow": [20, 50, 100]},
                       "data": [{"close": 1}]}).encode()  # 6 组合
    store, tenant, _, status = _run_mw("/api/ai/optimize_params", body)
    assert status == 200 and store.check_quota(tenant)[1]["used"] == 6  # 按组合预扣
    # 校验期失败(计算未启动): 全额退款
    store, tenant, _, _ = _run_mw("/api/ai/optimize_params", body,
                                  response=b'{"result": "error", "error": "bad"}')
    assert store.check_quota(tenant)[1]["used"] == 0
    # 计算已启动后失败: 不退款(防跑完贵计算报错白嫖)
    store, tenant, _, _ = _run_mw("/api/ai/optimize_params", body,
                                  response=b'{"result": "error", "error": "boom"}',
                                  compute_started=True)
    assert store.check_quota(tenant)[1]["used"] == 6
    store, tenant, _, status = _run_mw("/api/ai/optimize_params", body, status=500,
                                       response=b'{"detail": "x"}',
                                       compute_started=True)
    assert status == 500 and store.check_quota(tenant)[1]["used"] == 6
    # 配额不足以覆盖组合数: 429 且不扣、不进 handler
    store, tenant, seen, status = _run_mw("/api/ai/optimize_params", body,
                                          preset_used=998)
    assert status == 429 and not seen.get("called")
    assert store.check_quota(tenant)[1]["used"] == 998
    # 超组合上限: 只扣 1, handler 校验报错后退款 -> 0
    big = json.dumps({"param_space": {"a": list(range(200)),
                                      "b": list(range(200))}}).encode()
    store, tenant, _, _ = _run_mw("/api/ai/optimize_params", big,
                                  response=b'{"result": "error", "error": "cap"}')
    assert store.check_quota(tenant)[1]["used"] == 0


# ---------- 3 user_id 冒充 + 行数 cap + owner ----------
def test_hybrid_user_id_server_derived_and_row_caps():
    import api_server as api

    captured = {}

    class _Engine:
        is_initialized = True

        async def request_hybrid_recommendation(self, user_id, context,
                                                stock_codes, owner_id=None):
            captured.update(user_id=user_id, context=context, owner_id=owner_id)
            return "req-1"

        async def get_recommendation_by_request_id(self, rid, timeout=30,
                                                   owner_id=None):
            return {"ok": True}

    async def fake_engine():
        return _Engine()

    class _State:
        pass

    class _Req:
        def __init__(self, tenant):
            self.state = _State()
            self.state.tenant = tenant

    from core.api_tenancy import Tenant
    orig = api.get_hybrid_engine
    api.get_hybrid_engine = fake_engine
    try:
        req = _Req(Tenant("alice", "free", "h"))
        out = asyncio.run(api.get_hybrid_recommendation(
            {"user_id": "bob:victim", "context": {"user_id": "bob:victim"},
             "stock_codes": []}, req))
        assert out["status"] == "success"
        # 服务端派生: 冒充的 bob:victim 被锁进 alice 命名空间
        assert captured["user_id"] == "5:alice:bob:victim"  # 批次4 长度前缀防冒号碰撞
        assert captured["context"]["user_id"] == "5:alice:bob:victim"
        assert captured["owner_id"] == "alice"
        assert req.state.compute_started is True
    finally:
        api.get_hybrid_engine = orig

    # owner 隔离: legacy 非 admin 按租户隔离, admin 全量, 无租户 fail-closed
    assert api._owner_id(_Req(Tenant("legacy", "free", "h"))) == "legacy"
    assert api._owner_id(_Req(Tenant("legacy", "free", "h", is_admin=True))) is None
    assert api._owner_id(_Req(None)) == "__unauthenticated__"

    # analyze / select_stocks 行数 cap(列式 dict 也拦)
    # 批次8 错误契约: 超限抛 HTTPException 413, 不再返回 error dict 假成功
    import pytest
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        api.run_analysis({"stock_code": "x",
                          "kline_data": [{"close": 1}] * 200001})
    assert ei.value.status_code == 413 and "200000" in ei.value.detail
    with pytest.raises(HTTPException) as ei:
        api.run_analysis({"stock_code": "x",
                          "kline_data": {"close": [1] * 200001}})
    assert ei.value.status_code == 413 and "200000" in ei.value.detail
    with pytest.raises(HTTPException) as ei:
        api.ai_select_stocks({"stock_data": [{"close": 1}] * 20001})
    assert ei.value.status_code == 413 and "20000" in ei.value.detail
    with pytest.raises(HTTPException):
        api.ai_optimize_params({"data": [{"close": 1}],
                                "param_space": {"fast": 5}})  # 非列表校验期报错
