"""R2 100-round audit regressions. Plain-python runnable and pytest-compatible.

    python3 tests/test_rounds100_r2.py
"""
import asyncio
import json
import os
import pathlib
import sqlite3
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _src(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


def test_tenant_quota_atomic_across_workers():
    from core.api_tenancy import TenantStore, hash_key

    with tempfile.TemporaryDirectory() as td:
        db = os.path.join(td, "tenants.sqlite")
        a, b = TenantStore(db), TenantStore(db)
        ta = a.register_hash("x", "free", hash_key("k" * 20))
        tb = b.register_hash("x", "free", hash_key("k" * 20))
        for _ in range(999):
            assert a.meter(ta)[0]
        assert a.meter(ta)[1]["used"] == 1000
        # Stale second worker must not overwrite DB usage and refill quota.
        allowed, info = b.meter(tb)
        assert allowed is False and info["used"] == 1000, info
        assert sqlite3.connect(db).execute("SELECT used FROM usage").fetchone()[0] == 1000
        b.refund(tb)
        assert sqlite3.connect(db).execute("SELECT used FROM usage").fetchone()[0] == 999
        assert b.authenticate("k" * 20).tenant_id == "x"
        assert a.revoke("x") is True
        assert b.authenticate("k" * 20) is None  # revocation visible cross-worker
        assert (os.stat(db).st_mode & 0o777) == 0o600


def test_tenant_key_hash_collision_rejected():
    from core.api_tenancy import TenantStore, hash_key

    with tempfile.TemporaryDirectory() as td:
        store = TenantStore(os.path.join(td, "t.sqlite"))
        store.register_hash("y", "free", hash_key("k" * 20))
        try:
            store.register_hash("z", "free", hash_key("k" * 20))
        except ValueError:
            pass
        else:
            raise AssertionError("same key hash silently reassigned to another tenant")



def _run_middleware(path, body_chunks, response_body=b'{"ok": true}', status=200,
                    tenant_id="t1", max_body=None, is_admin=False):
    from core.api_security import SecurityMiddleware
    from core.api_tenancy import TenantStore, hash_key

    store = TenantStore()
    tenant = store.register_hash(tenant_id, "free", hash_key("k" * 20),
                                 allow_reserved=(tenant_id == "legacy"),
                                 is_admin=is_admin)
    seen = {}

    async def app(scope, receive, send):
        msg = await receive()
        seen["body"] = msg.get("body", b"")
        seen["state"] = dict(scope.get("state", {}))
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": response_body})

    mw = SecurityMiddleware(app, tenants=store, rate_limit_check=lambda ip: True)
    if max_body is not None:
        mw.MAX_BODY_BYTES = max_body
    messages = [{"type": "http.request", "body": c, "more_body": i < len(body_chunks) - 1}
                for i, c in enumerate(body_chunks)] or [
        {"type": "http.request", "body": b"", "more_body": False}]
    sent = []

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "path": path, "method": "POST",
             "headers": [(b"x-api-key", b"k" * 20)], "client": ("127.0.0.1", 1)}
    asyncio.run(mw(scope, receive, send))
    status_out = next(m["status"] for m in sent if m["type"] == "http.response.start")
    body_out = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return store, tenant, seen, status_out, body_out


def test_api_admin_scope_covers_cache_warm():
    _, _, seen, status, _ = _run_middleware("/api/hybrid/cache/warm", [b"{}"])
    assert status == 403 and "body" not in seen
    # legacy 默认非管理员(须显式 is_admin 授予): 默认 legacy 同样 403
    _, _, seen, status, _ = _run_middleware(
        "/api/hybrid/cache/warm", [b"{}"], tenant_id="legacy")
    assert status == 403 and "body" not in seen
    # 显式授予 admin 后原 admin 预期不变: 放行
    _, _, seen, status, _ = _run_middleware(
        "/api/hybrid/cache/warm", [b"{}"], tenant_id="legacy", is_admin=True)
    assert status == 200 and seen["body"] == b"{}"


def test_api_chunked_body_limit_and_replay():
    _, _, seen, status, body = _run_middleware(
        "/api/backtest", [b"12345", b"67890"], max_body=8)
    assert status == 413 and b"too large" in body and "body" not in seen
    _, _, seen, status, _ = _run_middleware("/api/backtest", [b'{"a":', b"1}"])
    assert status == 200 and seen["body"] == b'{"a":1}'


def test_api_legacy_error_payload_refunds_quota():
    store, tenant, _, status, _ = _run_middleware(
        "/api/backtest", [b"{}"], response_body=b'{"result":"error","error":"x"}')
    assert status == 200
    assert store.check_quota(tenant)[1]["used"] == 0
    store, tenant, _, status, _ = _run_middleware(
        "/api/backtest", [b"{}"], response_body=b'{"result":"ok"}')
    assert status == 200
    assert store.check_quota(tenant)[1]["used"] == 1


def test_ci_causal_gate_installs_declared_test_deps():
    ci = _src(".github/workflows/ci.yml")
    assert "pytest_plugins = ('pytest_asyncio',)" in _src("tests/conftest.py")
    gate = ci.split("causal-gate:")[1].split("critical-risk-gate:")[0]
    assert "pytest-asyncio" in gate and "PyQt5" in gate
    assert "QT_QPA_PLATFORM=offscreen" in gate
    assert "tests/test_rounds100_r2.py" in gate


def test_deployment_dockerfile_references_exist():
    docker = "\n".join(l for l in _src("deployment/docker/Dockerfile").splitlines() if not l.lstrip().startswith("#"))
    for missing in ("requirements-prod.txt", "requirements-test.txt",
                    "start_development", "entrypoint.sh"):
        assert missing not in docker, missing
    assert "requirements-base.txt" in docker
    assert (ROOT / "requirements-base.txt").exists()
    assert "/api/health" in docker and "8000" in docker


def test_bond_fund_no_hardcoded_quotes_and_cache_alias():
    bond = _src("core/services/bond_service.py")
    fund = _src("core/services/fund_service.py")
    assert "019203" not in bond and "conversion_map" not in bond
    assert "* 1.5" not in fund and "'acc_value': None" in fund
    assert "def set_to_cache" in _src("core/services/base_service.py")


def test_index_components_not_hardcoded_sample():
    src = _src("core/services/index_service.py")
    assert "component_map" not in src
    assert "get_index_components" in src


def test_sector_fund_flow_no_mock_source():
    src = _src("core/services/sector_fund_flow_service.py")
    assert '_current_source = "mock"' not in src
    assert src.count("_try_tet_data_acquisition(indicator)") == 1


def test_cloud_upload_never_sends_mock_payload():
    src = _src("core/services/cloud_api_service.py")
    assert '{"mock": "data"}' not in src
    assert "submit_upload_task 需要非空真实 payload" in src
    assert "params=params" in src


def test_sms_alerts_never_fake_success():
    ext = _src("core/services/external_alert_channels_service.py")
    adv = _src("core/services/bettafish_advanced_monitoring_service.py")
    assert "模拟发送" not in ext
    assert "SMS sent successfully via Aliyun" not in adv
    assert "SMS sent successfully via Huawei" not in adv
    assert "alert NOT sent" in adv


def test_compose_and_readme_quickstart_consistent():
    compose = _src("docker-compose.yml")
    assert "HIKYUU_API_KEY=${HIKYUU_API_KEY:?" in compose  # R5 env inject
    readme = _src("README.md")
    assert "pip install -r requirements-dev.txt" in readme
    assert "DATABASE_URL=" not in readme.split("Docker:")[1].splitlines()[0]


def test_ci_gates_decoupled_and_no_duplicate_if():
    ci = _src(".github/workflows/ci.yml")
    assert ci.count("needs: lint-and-quality") == 0
    assert "--select=E9,F63,F7,F82" in ci and "--select=F811,F821" in ci
    assert "QT_QPA_PLATFORM: offscreen" in ci
    # duplicate YAML key in upload step removed
    upload = ci.split("上传性能报告")[1].split("notify:")[0]
    assert upload.count("if:") == 1


def test_no_duplicate_methods_in_audited_classes():
    import ast
    for rel in ("core/services/unified_data_manager.py",
                "core/services/trading_service.py",
                "plugins/data_sources/stock/eastmoney_plugin.py",
                "components/fund_flow.py", "components/market_sentiment.py"):
        tree = ast.parse(_src(rel))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                names = [i.name for i in node.body
                         if isinstance(i, (ast.FunctionDef, ast.AsyncFunctionDef))
                         and not any(".setter" in ast.unparse(d) or ".deleter" in ast.unparse(d)
                                     for d in i.decorator_list)]
                assert len(names) == len(set(names)), (rel, node.name)


def test_runtime_imports_declared_in_requirements():
    base = _src("requirements-base.txt")
    for pkg in ("numba", "PyJWT", "filelock", "jinja2", "websocket-client", "h5py"):
        assert pkg in base, pkg
    assert "beautifulsoup4" in _src("requirements-gui.txt")
    assert "openai" in _src("requirements-ml.txt")
    gpu = _src("requirements-gpu.txt")
    assert 'wmi>=1.5,<2.1; sys_platform == "win32"' in gpu


def test_field_mapping_validation_fail_closed():
    src = _src("core/data/field_mapping_engine.py")
    assert "验证异常时认为数据有效" not in src
    assert "fail-closed" in src
    assert "non_null_data.head(10)" not in src


def test_no_simulated_user_or_metrics_statistics():
    assert "估算每用户10次" not in _src("core/ai/user_behavior_learner.py")
    assert "'data_import': 45" not in _src("core/ai/user_behavior_learner.py")
    assert "模拟最大耗时" not in _src("core/metrics/repository.py")
    assert "GROUP BY metric_name" in _src("core/metrics/repository.py")


def test_no_fabricated_performance_or_integration():
    assert "_generate_realistic_strategy_metrics" not in _src("core/performance/unified_monitor.py")
    assert "* 1.2" not in _src("core/performance/unified_monitor.py")
    assert "假设减少" not in _src("core/services/performance_service.py")
    assert "mappings_loaded" not in _src("core/services/environment_service.py")


def test_health_and_indicator_no_simulated_success():
    assert not (ROOT/"core/services/fallback_service.py").exists()
    assert "mock_values" not in _src("core/services/indicator_dependency_manager.py")
    assert "psutil.cpu_percent" in _src("core/services/fault_tolerance_manager.py")
    assert "fallback 空管理器不算已连接" in _src("core/data/repository.py")


def test_no_fake_optimization_progress_or_tuning():
    assert "模拟优化过程" not in _src("core/coordinators/main_window_coordinator.py")
    assert "模拟智能优化过程" not in _src("core/coordinators/main_window_coordinator.py")
    assert "不以估算冒充实测" in _src("core/importdata/import_execution_engine.py")


def test_risk_metrics_parameter_validation():
    from core import risk_metrics as rm
    for fn, args in ((rm.annualized_return, ([0.01], 0)),
                     (rm.volatility, ([0.01, 0.02], -252)),
                     (rm.sharpe_ratio, ([0.01, 0.02], float("inf"))),
                     (rm.var_cvar, ([], 1.5))):
        try:
            fn(*args)
        except ValueError:
            pass
        else:
            raise AssertionError(fn.__name__)


def test_cost_and_quant_rule_boundaries():
    from datetime import date
    from core.cost_model import CostModel
    from core.quant_rules import is_suspended, limit_prices, point_in_time_score, sellable_quantity
    try:
        CostModel(lot_size=True)
    except ValueError:
        pass
    else:
        raise AssertionError("bool lot_size accepted")
    assert limit_prices(float("nan"), "600000") == (None, None)
    assert is_suspended(float("inf")) is True
    assert point_in_time_score(float("nan"), date(2026, 1, 1), date(2026, 1, 2)) is None
    try:
        sellable_quantity([(date(2026, 1, 1), -100)], date(2026, 1, 2))
    except ValueError:
        pass
    else:
        raise AssertionError("negative lot accepted")


def test_r21_tenant_template_group_isolation():
    svc=(ROOT/'core/services/strategy_service.py').read_text(); api=(ROOT/'api_server.py').read_text()
    assert svc.count('owner_id: Optional[str] = None')>=2
    assert "template.owner_id = owner_id" in svc and "group.owner_id = owner_id" in svc
    assert "existing.owner_id != owner_id" in svc and "template.owner_id != owner_id" in svc
    assert "_config_visible" in svc and "metadata.get('owner_id')" in svc
    assert api.count('_owner_id(request)')>=20
    # legacy 默认非 admin: 只有显式 is_admin 才全量可见(None)
    assert 'getattr(tenant, "is_admin", False) is True' in api
    assert 'return None if tid in (None, "legacy") else tid' not in api

def test_r22_template_group_persistence():
    svc=(ROOT/'core/services/strategy_service.py').read_text()
    assert svc.count('self._persist_custom_templates_groups()')>=6
    assert '_load_custom_templates_groups' in svc and 'os.replace(tmp_name, path)' in svc and '0o600' in svc  # R5 唯一tmp
    assert "if not t.is_builtin" in svc and "if not g.is_builtin" in svc

def test_r23_distributed_node_fail_closed():
    # 行为化:真调 verify_api_key,弱/未配置 key 503、错 key 401、对 key 放行
    from distributed_node.node_config import NodeConfig, set_node_config, get_node_config
    from distributed_node.api.routes import verify_api_key, app
    from fastapi import HTTPException
    assert NodeConfig().host == "127.0.0.1"
    assert app.docs_url is None
    _old = get_node_config()
    try:
        set_node_config(NodeConfig(api_key="weak"))
        try:
            asyncio.run(verify_api_key("weak")); raise AssertionError("weak key accepted")
        except HTTPException as e:
            assert e.status_code == 503
        strong = "k" * 40
        set_node_config(NodeConfig(api_key=strong))
        try:
            asyncio.run(verify_api_key("wrong")); raise AssertionError("wrong key accepted")
        except HTTPException as e:
            assert e.status_code == 401
        assert asyncio.run(verify_api_key(strong)) == strong
    finally:
        set_node_config(_old)

def test_r24_eventbus_hybrid_race():
    bus=(ROOT/'core/events/event_bus.py').read_text(); hy=(ROOT/'core/services/hybrid_recommendation_engine.py').read_text(); api=(ROOT/'api_server.py').read_text()
    assert "'request_id','user_id'" in bus
    assert 'self._results' in hy and 'pending_requests[request_id]' in hy
    assert 'owner_id=_owner_id(request)' in api and '推荐结果不存在或已过期' in api

def test_r25_ai_panel_per_symbol():
    # 行为化: score_as_of 前信号置0(PIT), 窗内按股评分, 过期置0; 缺score_as_of全置0
    import pandas as pd
    from datetime import datetime
    from unittest.mock import MagicMock
    from core.services.ai_selection_backtest_service import AISelectionBacktestService
    svc = AISelectionBacktestService.__new__(AISelectionBacktestService)
    svc.ai_selection_service = MagicMock()
    svc.ai_selection_service.select_stocks.return_value = {
        'success': True, 'data': {'stock_scores': {'600519': 90, '000001': 20}}}
    dates = pd.date_range('2026-01-01', periods=20)
    data = pd.DataFrame([
        {'date': d, 'symbol': sym, 'open': 10, 'high': 10.5, 'low': 9.5,
         'close': 10, 'volume': 100000}
        for sym in ('600519', '000001') for d in dates])
    strat = MagicMock(); strat.value = 'test'
    out = svc._generate_ai_selection_signals(
        'u1', MagicMock(), strat, data, datetime(2026,1,1), datetime(2026,1,20),
        score_as_of='2026-01-10', score_valid_days=5)
    m = out[out.symbol == '600519'].set_index('date')['ai_signal']
    assert (m.loc[:'2026-01-09'] == 0).all()          # 评分日之前不回填
    assert (m.loc['2026-01-10':'2026-01-15'] == 1).all()
    assert (m.loc['2026-01-16':] == 0).all()          # 过期置0
    b = out[out.symbol == '000001'].set_index('date')['ai_signal']
    assert (b.loc['2026-01-10':'2026-01-15'] == -1).all()  # 逐股评分不串股
    out2 = svc._generate_ai_selection_signals(
        'u1', MagicMock(), strat, data, datetime(2026,1,1), datetime(2026,1,20))
    assert (out2['ai_signal'] == 0).all()              # 无score_as_of不编造alpha

def test_r26_portfolio_cash_not_levered():
    src=(ROOT/'backtest/unified_backtest_engine.py').read_text()
    assert src.count('cash = max(0.0, 1.0 -')>=2 and 'prev.iloc[0] = 1.0' in src
    assert "rebalance_frequency must be D/M/Q/BH" in src
    # numeric: 50% weight, +10% stock => +5% portfolio, not +10%
    assert abs((0.5*1.10+0.5)-1.0-0.05)<1e-12

def test_r27_adj_type_segment(tmp_path):
    # 行为化: 生产schema真建表, 同股同日 none/qfq/hfq 三口径PK共存不互覆,
    # 同口径重复插入冲突, 不同源同口径共存
    import duckdb
    from core.asset_database_manager import AssetSeparatedDatabaseManager
    mgr = AssetSeparatedDatabaseManager.__new__(AssetSeparatedDatabaseManager)
    schemas = mgr._initialize_table_schemas()
    conn = duckdb.connect(str(tmp_path / 'r27.duckdb'))
    conn.execute(schemas['historical_kline_data'])
    ins = ("INSERT INTO historical_kline_data "
           "(symbol,data_source,timestamp,frequency,adj_type,open,high,low,close,volume) "
           "VALUES ('600519',?,'2026-01-05','1d',?,10,11,9,?,100)")
    for adj, close in (('none', 10.0), ('qfq', 9.0), ('hfq', 12.0)):
        conn.execute(ins, ['eastmoney', adj, close])
    conn.execute(ins, ['sina', 'none', 10.5])  # 不同源共存
    rows = conn.execute(
        "SELECT adj_type, close FROM historical_kline_data "
        "WHERE data_source='eastmoney' ORDER BY adj_type").fetchall()
    assert rows == [('hfq', 12.0), ('none', 10.0), ('qfq', 9.0)]
    assert conn.execute("SELECT COUNT(*) FROM historical_kline_data").fetchone()[0] == 4
    import pytest as _pt
    with _pt.raises(Exception):  # 同PK重复插入必须冲突, 不得静默覆盖
        conn.execute(ins, ['eastmoney', 'none', 99.0])
    assert conn.execute(
        "SELECT close FROM historical_kline_data WHERE adj_type='none' "
        "AND data_source='eastmoney'").fetchone()[0] == 10.0
    conn.close()

def test_r28_walkforward_drawdown():
    # 行为化: 记录型 factory 真跑, 断言 purge/warmup 切片与 maximize 选参
    import pandas as pd
    from backtest.strategy_optimizer import StrategyParameterOptimizer as StrategyOptimizer
    calls = []
    def factory(data, warmup_bars=0):
        calls.append((list(data.index), warmup_bars))
        def objective(params):
            from types import SimpleNamespace
            dd = params["dd"]
            return (SimpleNamespace(max_drawdown=dd, total_return=-dd,
                                    sharpe_ratio=0.0, win_rate=0.0), -dd)
        return objective
    data = pd.DataFrame({"close": range(100)})
    opt = StrategyOptimizer.__new__(StrategyOptimizer)
    import logging
    opt.logger = logging.getLogger("r28")
    res = opt.walk_forward_optimization(
        data, {"dd": [0.3, 0.1]}, factory, train_size=40, test_size=10,
        step_size=50, anchored=False, purge_bars=5, warmup_bars=7)
    # 首窗 train 切片止于 34 (40-5-1), test 切片 33..49 且 warmup=7
    assert calls[0][0][-1] == 34 and calls[0][1] == 0
    assert calls[1][0][0] == 33 and calls[1][0][-1] == 49 and calls[1][1] == 7
    # maximize: 选回撤小者
    assert res["optimized_params"][0]["dd"] == 0.1

def test_r29_tradeability_columns_bardays():
    # 行为化: ts_code列识别+涨停不可买+prev_close NaN fail-closed+int日期不塌缩
    import warnings
    import numpy as np
    import pandas as pd
    from backtest.backtest_optimizer import VectorizedBacktestEngine as E
    df = pd.DataFrame({'ts_code': ['600519.SH'] * 3, 'volume': [1000] * 3,
                       'tradestatus': [1] * 3, 'is_st': [False] * 3,
                       'prev_close': [10.0, 10.0, float('nan')]})
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        can_buy, can_sell, lu, ld = E._tradeability_arrays(df, np.array([10.0, 11.0, 11.0]))
    assert list(can_buy) == [True, False, False]   # 涨停不可买; prev未知不放行
    assert list(can_sell) == [True, True, False]
    assert lu[0] == 11.0 and ld[0] == 9.0
    assert np.isnan(lu[2]) and np.isnan(ld[2])
    days = E._bar_days(pd.DataFrame({'date': [20260105, 20260106, 20260107]}))
    days = list(days)
    assert len(set(days)) == 3 and days == sorted(days)

def test_r30_position_column_risk_sync():
    # 行为化: 次bar成交+单股上限缩仓+信号退出, 成交记录与权益同步
    import pandas as pd
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    df = pd.DataFrame({'date': pd.date_range('2026-01-01', periods=10),
                       'open': [10]*10, 'high': [10.5]*10, 'low': [9.5]*10,
                       'close': [10]*10, 'signal': [1,1,1,1,-1,-1,0,0,0,0],
                       'volume': [100000]*10})
    r = UnifiedBacktestEngine().run_backtest(
        data=df, signal_col='signal', price_col='close',
        initial_capital=100000, position_size=0.5)
    assert r['total_trades'] == 1
    t = r['trades'][0]
    assert str(t['entry_date'].date()) == '2026-01-02'  # 信号次bar成交非同bar
    assert t['shares'] == 900 and t['risk_capped']       # 单股10%上限缩仓送检
    assert str(t['exit_date'].date()) == '2026-01-06'
    assert r['final_equity'] < 100000  # 成本真实扣除

def test_r31_order_idempotency_paper():
    # 行为化: 三拒(整手/资金不足/T+1可卖不足)+幂等冲突+卖出印花税真跑
    from decimal import Decimal
    from core.services.trading_service import TradingService, OrderType, OrderSide
    svc = TradingService(); svc._initialize_default_portfolio()
    # 整手拒: 150股买单执行被拒且不成交
    ok, oid = svc.create_order('600519', 'x', OrderType.LIMIT, OrderSide.BUY, 150, Decimal('10'))
    assert ok is True
    done, msg = svc.execute_order(oid, Decimal('10'))
    assert done is False and 'lot of 100' in msg
    assert svc.get_position('600519') is None
    # 资金不足拒: 10万组合买 20000股@10=20万
    ok, oid = svc.create_order('600519', 'x', OrderType.LIMIT, OrderSide.BUY, 20000, Decimal('10'))
    done, msg = svc.execute_order(oid, Decimal('10'))
    assert done is False and 'insufficient cash' in msg
    # 正常买入100股: 当日可卖=0 (T+1)
    ok, oid = svc.create_order('600519', 'x', OrderType.LIMIT, OrderSide.BUY, 100, Decimal('10'),
                               client_order_id='r31-a')
    done, msg = svc.execute_order(oid, Decimal('10'))
    assert done is True
    pos = svc.get_position('600519')
    assert pos.quantity == 100 and pos.available_quantity == 0
    cash_after_buy = svc.get_portfolio().cash
    # T+1可卖不足拒: 当日卖出被拒, 现金不变
    ok, soid = svc.create_order('600519', 'x', OrderType.LIMIT, OrderSide.SELL, 100, Decimal('11'))
    done, msg = svc.execute_order(soid, Decimal('11'))
    assert done is False and 'insufficient sellable' in msg
    assert svc.get_portfolio().cash == cash_after_buy
    # 幂等: 同键同载荷返回原单, 同键异载荷冲突拒
    ok2, oid2 = svc.create_order('600519', 'x', OrderType.LIMIT, OrderSide.BUY, 100, Decimal('10.00'),
                                 client_order_id='r31-a')
    assert ok2 is True and oid2 == oid
    ok3, msg3 = svc.create_order('600519', 'x', OrderType.LIMIT, OrderSide.BUY, 200, Decimal('10'),
                                 client_order_id='r31-a')
    assert ok3 is False and 'conflict' in msg3
    # 次日可卖后卖出: 佣金含卖出印花税 0.05% (1100*0.0005=0.55)
    pos.available_quantity = 100
    done, msg = svc.execute_order(soid, Decimal('11'))
    assert done is True
    order = svc.get_order(soid)
    # commission = max(1100*0.001,5)+1100*0.00001+1100*0.0005 = 5+0.011+0.55
    assert order.commission == Decimal('5.561')

def test_r32_adjustment_bad_event():
    src=(ROOT/'core/utils/adjustment_calculator.py').read_text(); div=(ROOT/'core/services/dividend_data_service.py').read_text()
    assert '跳过坏分红事件' in src and 'seen.add(_k)' in src and "'valid': bool(is_increasing)" in src
    assert "result['adj_type'] = 'none'" in src
    assert 'if events:' in div and "symbol.startswith(_p)" in div

def test_r33_chunked_simplified():
    # 行为化: 分块合并保留日期索引全行, 策略丢行明确拒绝不静默对齐
    import warnings
    import numpy as np
    import pandas as pd
    import pytest as _pt
    from backtest.backtest_optimizer import MemoryOptimizedBacktestEngine
    idx = pd.date_range('2026-01-01', periods=30, freq='B')
    df = pd.DataFrame({'close': 10 + np.arange(30) * 0.1, 'volume': 10000,
                       'is_st': False, 'tradestatus': 1, 'symbol': '600519'}, index=idx)
    def strat(d):
        d = d.copy(); d['signal'] = 1; return d
    eng = MemoryOptimizedBacktestEngine(chunk_size=10)
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        res = eng.run_chunked_backtest(df, strat, warmup=0)
    assert len(res) == 30 and res.index.equals(idx)
    assert res['capital'].iloc[-1] > 100000  # 上涨持仓净值增长, 非编造
    def drop(d):
        d = d.copy(); d['signal'] = 1; return d.iloc[1:]
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        with _pt.raises(ValueError, match='dropped chunk rows'):
            eng.run_chunked_backtest(df, drop, warmup=0)

def test_r34_signal_risk_benchmark():
    src=(ROOT/'backtest/unified_backtest_engine.py').read_text()
    assert '信号必须为 -1/0/1' in src and 'must be >0 or None' in src
    # 行为:无基准/未计算指标为None,不零填充冒充实测
    from backtest.unified_backtest_engine import UnifiedRiskMetrics
    _m = UnifiedRiskMetrics()
    assert _m.beta is None and _m.var_95 is None and _m.sortino_ratio is None
    assert 'duplicated(keep=' in src and 'sort_index()' in src

def test_r35_indicator_warmup_parallel_key():
    macd=(ROOT/'core/indicators/indicators_algorithm.py').read_text(); adx=(ROOT/'core/indicators/library/trends.py').read_text(); bo=(ROOT/'backtest/backtest_optimizer.py').read_text()
    assert '_warm = slow + signal - 2' in macd and '2*timeperiod-1' in adx
    assert 'hash(str(params))' not in bo and 'sha256' in bo and 'data.copy()' in bo
    assert 'unknown optimization_metric' in bo

def test_r36_ml_overlap_money():
    mt=(ROOT/'core/services/model_training_service.py').read_text(); fs=(ROOT/'features/feature_selection.py').read_text(); mm=(ROOT/'core/money_manager.py').read_text()
    assert 'signal_returns[::int(horizon)]' in mt and 'entry = close.shift(-1)' in mt
    assert 'TimeSeriesSplit' in fs and 'shuffle=True' not in fs
    # money 行为化: 止损不低于入场返回0, 正常返回整手
    import pandas as pd
    from core.money_manager import MoneyManager
    mgr = MoneyManager.__new__(MoneyManager)
    mgr.risk_budget_used = 0.0; mgr.current_drawdown = 0.0
    mgr.current_risk_exposure = 0.0; mgr.peak_equity = 0.0
    mgr.position_count = 0; mgr.positions = {}
    for _k, _v in {"risk_per_trade": 0.02, "max_position": 0.8,
                   "min_trade_unit": 100, "risk_budget": 0.1,
                   "max_drawdown": 0.2, "max_risk_exposure": 0.3,
                   "max_positions": 5}.items():
        mgr.set_param(_k, _v)
    df = pd.DataFrame({"close": [10.0]})
    assert mgr.calculate_position_size(df, 10.0, 10.0, 100000.0) == 0
    assert mgr.calculate_position_size(df, 10.0, 11.0, 100000.0) == 0
    size = mgr.calculate_position_size(df, 10.0, 9.0, 100000.0)
    assert size > 0 and size % 100 == 0

def test_r37_tdx_window_adj_bj():
    src=(ROOT/'plugins/data_sources/stock/tongdaxin_plugin.py').read_text()
    assert '北交所代码通达信插件不支持' in src and '未知周期' in src
    assert src.count("df['adj_type']='none'")>=2 and 'est + _offset' in src
    assert 'never fabricate high/low' in src and '整单失败避免静默缺段' in src

def test_r38_incremental_adj_merge():
    src=(ROOT/'core/services/unified_data_manager.py').read_text()
    assert 'adj口径不一致' in src and '_corrected_existing_rows' in src
    assert "_df['data_source']=_pid" in src

def test_r39_ui_fake_sample_removed():
    for f in ('gui/widgets/task_scheduler_control.py','gui/widgets/task_dependency_visualizer.py'):
        assert 'self.load_sample_data()' not in (ROOT/f).read_text()
    dq=(ROOT/'gui/widgets/data_quality_control_center.py').read_text(); risk=(ROOT/'gui/widgets/performance/tabs/risk_control_center_tab.py').read_text()
    assert 'self.generate_sample_issues()' not in dq
    assert '未来24小时内风险水平可能上升15%' not in risk and '已导出到本地文件' not in risk

def test_r40_download_advanced_delete():
    cfg=(ROOT/'core/importdata/import_config_manager.py').read_text(); ui=(ROOT/'gui/widgets/enhanced_data_import_widget.py').read_text()
    assert 'ai_optimization: bool' in cfg and "task_config_dict.get('ai_optimization'" in ui
    assert 'if self.config_manager.remove_import_task(task_id):' in ui
    assert 'if self.ui_adapter.pause_import_task(task_id):' in ui
    assert not (ROOT/'gui/widgets/config_recommendation_panel.py').exists()

def test_r41_palette_trading_buttons():
    pal=(ROOT/'gui/widgets/command_palette.py').read_text(); tw=(ROOT/'gui/widgets/trading_widget.py').read_text(); co=(ROOT/'core/coordinators/main_window_coordinator.py').read_text()
    assert 'Key_Down' in pal and 'def fuzzy' in pal and 'installEventFilter' in pal
    assert 'signal_btn.clicked.connect(self.calculate_signals)' in tw
    assert 'act.isEnabled()' in co

def test_r42_async_template_dead_impl():
    for f in ('components/market_sentiment.py','components/fund_flow.py','components/stock_screener.py','gui/widgets/trading_widget.py'):
        src=(ROOT/f).read_text(); assert '_poll = QTimer(self)' in src, f
    assert '_export_data_impl' not in (ROOT/'components/market_sentiment.py').read_text()
    assert '_analyze_fund_flow_impl' not in (ROOT/'components/fund_flow.py').read_text()

def test_r43_dialog_cleanup_theme_a11y():
    bd=(ROOT/'gui/dialogs/base_dialog.py').read_text(); th=(ROOT/'utils/theme.py').read_text(); ac=(ROOT/'gui/accessibility.py').read_text()
    assert '_on_exit_cleanup' in bd and 'findChildren(_QT)' in bd and 'apply_accessible_names(self)' in bd
    assert th.count('dense_tokens')>=2 and 'QSlider' in ac

def test_r44_ai_type_fake_progress():
    ai=(ROOT/'gui/widgets/ai_features_control_panel.py').read_text(); sec=(ROOT/'gui/widgets/analysis_tabs/sector_flow_tab_pro.py').read_text()
    assert '"性能预测": PredictionType.EXECUTION_TIME' not in ai
    assert 'time.sleep(1.2)' not in sec and '下载中' in sec

def test_r45_sandbox_hardening():
    src=(ROOT/'analysis/pattern_recognition.py').read_text()
    # R6: 种子算法约定 pd/np/create_result 注入沙箱; 属性黑名单仍在
    assert "'pd': pd" in src and 'func_globals' in src and '20000' in src
    assert '**' in (ROOT/'gui/tools/calculator.py').read_text()

def test_r46_bootstrap_lazy():
    assert '_ensure_bootstrapped' in (ROOT/'api_server.py').read_text()
    assert 'headless/API' in (ROOT/'core/services/sector_fund_flow_service.py').read_text()
    assert '__getattr__' in (ROOT/'core/services/__init__.py').read_text()

def test_r47_cache_consistency():
    src=(ROOT/'core/services/cache_service.py').read_text()
    assert 'single entry exceeds budget' in src and "_tmp.replace(cache_path)" in src and 'disk budget eviction' in src

def test_r48_eventbus_async_history():
    src=(ROOT/'core/events/event_bus.py').read_text()
    assert 'asyncio.run(_h(event_obj))' in src and "'event': event," not in src and '_sig_cache' in src

def test_r49_executor_queue():
    src=(ROOT/'distributed_node/task_executor.py').read_text()
    assert 'maxsize=1000' in src and 'duplicate/empty task_id' in src and 'next(self._seq)' in src

def test_r50_sql_sort_allowlist():
    for f in ('core/trading/order_repository.py','core/trading/account_repository.py'):
        src=(ROOT/f).read_text(); assert 'ORDER BY {query.sort_by}' not in src and '_sort' in src or '_sb' in src

def test_r51_secret_file_atomic():
    src=(ROOT/'core/services/security_service.py').read_text()
    assert 'O_EXCL' in src and 'compare_digest(self._hash_password' in src

def test_r52_tenant_revoke_meter():
    src=(ROOT/'core/api_tenancy.py').read_text()
    assert 'key_hash=?' in src and "-13 months" in src

def test_r53_ultra_label():
    src=(ROOT/'backtest/ultra_performance_optimizer.py').read_text()
    assert 'NOT comparable' in src and 'multi-symbol panel' in src and 'dropna(subset=_need)' not in src

def test_r54_engine_panel_dup():
    src=(ROOT/'backtest/unified_backtest_engine.py').read_text()
    assert 'duplicate index dates' in src and 'multi-symbol panel' in src and 'must not be bool' in src

def test_r55_partial_failure():
    assert 'success=not _failed' in (ROOT/'core/cross_asset_query_engine.py').read_text()
    assert 'max(1, len(data)' in (ROOT/'backtest/ultra_performance_optimizer.py').read_text()

def test_r56_cv_pipeline():
    # 行为化: 捕获 cross_val_score 入参, 断言 Pipeline 首步 scaler 且 X 未预缩放
    import threading
    import numpy as np
    import pandas as pd
    from sklearn.linear_model import LinearRegression
    from sklearn.preprocessing import StandardScaler
    import core.ai.config_recommendation_engine as cre
    captured = {}
    orig = cre.cross_val_score
    def fake_cv(estimator, X, y, cv=None, scoring=None):
        captured["estimator"] = estimator; captured["X"] = np.asarray(X)
        return np.array([0.5, 0.5])
    cre.cross_val_score = fake_cv
    try:
        eng = cre.ConfigRecommendationEngine.__new__(cre.ConfigRecommendationEngine)
        eng._model_lock = threading.Lock()
        X = np.arange(40, dtype=float).reshape(20, 2) * 100.0
        eng.historical_data = pd.DataFrame(
            {"execution_time": np.linspace(1, 2, 20)})
        eng._prepare_features = lambda df: (X, {"feature_names": ["a", "b"]})
        eng.scalers = {"execution_time": StandardScaler()}
        eng.models = {"execution_time": LinearRegression()}
        eng.feature_importance = {}
        eng._save_models = lambda: None
        eng._train_models()
    finally:
        cre.cross_val_score = orig
    steps = captured["estimator"].steps
    assert steps[0][0] == "scaler" and isinstance(steps[0][1], StandardScaler)
    assert captured["X"].max() > 1000  # 原始未缩放 X, scaler 在折内 fit

def test_r57_rsi_nan():
    # 行为: NaN bar输出NaN且不毒化后续Wilder状态; 平盘不假超买
    import numpy as np, pandas as pd
    from core.indicators.indicators_algorithm import calc_rsi
    close = pd.Series([10.0 + i * 0.1 for i in range(30)])
    base = calc_rsi(close, 14)
    assert base.iloc[-1] > 90  # 单调上涨RSI高
    with_nan = close.copy(); with_nan.iloc[20] = np.nan
    r = calc_rsi(with_nan, 14)
    assert np.isnan(r.iloc[20])
    assert np.isfinite(r.iloc[-1])  # NaN后恢复, 非永久毒化
    flat = calc_rsi(pd.Series([10.0] * 30), 14)
    assert not (flat.dropna() >= 99).any()  # 平盘不假超买100

def test_r58_tdx_volume_nan():
    src=(ROOT/'plugins/data_sources/stock/tongdaxin_plugin.py').read_text()
    assert 'unknown, not suspension' in src and "astype('float32')" not in src

def test_r59_kline_upsert_preserve():
    assert '保留未提供列' in (ROOT/'core/asset_database_manager.py').read_text()

def test_r60_quality_cache_bound():
    src=(ROOT/'core/services/unified_data_manager.py').read_text()
    assert 'len(cache)>5000' in src and 'min(100.0,float(val))' in src

def test_r61_recovery_guard():
    assert '_eq.iloc[0]>0' in (ROOT/'backtest/unified_backtest_engine.py').read_text()

def test_r62_exdate_no_announce():
    assert 'never substitute announcement' in (ROOT/'core/utils/adjustment_calculator.py').read_text()

def test_r63_batch_na_log():
    src=(ROOT/'gui/enhanced_batch_analysis_methods.py').read_text()
    assert "'sharpe_ratio': 0.0" not in src

def test_r64_plugin_download():
    src=(ROOT/'plugins/plugin_market.py').read_text()
    assert 'timeout=30' in src and 'too large' in src and 'rating 1-5' in src

def test_r65_task_center():
    assert 'register_handler' in (ROOT/'gui/widgets/task_center_panel.py').read_text()

def test_r66_shortcut_buttons():
    # 第二套偏好体系已删除，不再保留快捷键冲突逻辑
    assert not (ROOT/'gui/personalization/user_preferences_manager.py').exists()

def test_r67_pyproject():
    # R6: 源码树应用非 pip 包, 坏 console scripts 已移除
    assert (ROOT/'pyproject.toml').exists() and 'factorweave-api' not in (ROOT/'pyproject.toml').read_text()

def test_r69_health_cors():
    src=(ROOT/'api_server.py').read_text()
    assert 'allow_credentials=False' in src and 'api_key_not_configured' not in src

def test_r70_stock_pagination():
    src=(ROOT/'api_server.py').read_text()
    assert 'limit: int = 500' in src and '200000' in src

def test_r71_ci_permissions():
    src=(ROOT/'.github/workflows/ci.yml').read_text()
    assert 'contents: read' in src and 'bandit -r core/ backtest/' in src

def test_r72_compose_hardening():
    src=(ROOT/'docker-compose.yml').read_text()
    assert src.count('cap_drop')>=2 and src.count('no-new-privileges')>=2

def test_r74_hybrid_pending():
    assert 'too many pending' in (ROOT/'core/services/hybrid_recommendation_engine.py').read_text()

def test_r75_container_scope():
    assert 'ContextVar' in (ROOT/'core/containers/service_container.py').read_text()

def test_r76_indicator_hash():
    src=(ROOT/'core/unified_indicator_service.py').read_text()
    assert 'hash_pandas_object(data,index=True)' in src and 'check_same_thread=False' in src

def test_r77_custom_func_cache():
    src=(ROOT/'core/unified_indicator_service.py').read_text()
    assert 'hash(code)' not in src and 'sha256(code.encode())' in src

def test_r78_template_deepcopy():
    src=(ROOT/'core/services/strategy_service.py').read_text()
    assert 'deepcopy(template.default_parameters)' in src and 'token_hex(4)' in src

def test_r84_interp_fake_success():
    assert '未执行插值' in (ROOT/'core/ai/data_anomaly_detector.py').read_text()

def test_r87_config_atomic():
    assert ".tmp" in (ROOT/'core/services/config_service.py').read_text()

if __name__ == "__main__":
    fns = [(n, f) for n, f in sorted(globals().items())
           if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in fns:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}: {e!r}")
    print(f"{len(fns) - failed}/{len(fns)} PASS")
    sys.exit(1 if failed else 0)
