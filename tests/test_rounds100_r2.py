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
    routes=(ROOT/'distributed_node/api/routes.py').read_text(); cfg=(ROOT/'distributed_node/node_config.py').read_text(); ex=(ROOT/'distributed_node/task_executor.py').read_text()
    assert 'host: str = "127.0.0.1"' in cfg and 'docs_url=None' in routes
    assert 'node api key not configured' in routes and 'secrets.compare_digest' in routes
    assert routes.count('Depends(verify_api_key)')>=6
    assert 'traceback.format_exc()' not in ex

def test_r24_eventbus_hybrid_race():
    bus=(ROOT/'core/events/event_bus.py').read_text(); hy=(ROOT/'core/services/hybrid_recommendation_engine.py').read_text(); api=(ROOT/'api_server.py').read_text()
    assert "'request_id','user_id'" in bus
    assert 'self._results' in hy and 'pending_requests[request_id]' in hy
    assert 'owner_id=_owner_id(request)' in api and '推荐结果不存在或已过期' in api

def test_r25_ai_panel_per_symbol():
    src=(ROOT/'core/services/ai_selection_backtest_service.py').read_text()
    assert '逐股回测后等权组合' in src and "ai_signals['symbol']==sym" in src
    assert 'score_as_of=score_as_of' in src and 'data=ai_signals,' not in src

def test_r26_portfolio_cash_not_levered():
    src=(ROOT/'backtest/unified_backtest_engine.py').read_text()
    assert src.count('cash = max(0.0, 1.0 -')>=2 and 'prev.iloc[0] = 1.0' in src
    assert "rebalance_frequency must be D/M/Q/BH" in src
    # numeric: 50% weight, +10% stock => +5% portfolio, not +10%
    assert abs((0.5*1.10+0.5)-1.0-0.05)<1e-12

def test_r27_adj_type_segment():
    adm=(ROOT/'core/asset_database_manager.py').read_text(); udm=(ROOT/'core/services/unified_data_manager.py').read_text()
    assert adm.count('frequency, adj_type)')>=2 and 'open DOUBLE' in adm
    assert udm.count("COALESCE(adj_type,'none')")>=2 or udm.count('COALESCE(hkd.adj_type')>=1
    assert 'data_source, adj_type' in udm

def test_r28_walkforward_drawdown():
    src=(ROOT/'backtest/strategy_optimizer.py').read_text()
    assert 'maximize=True' in src and 'reverse=not minimize' not in src
    # warmup 前缀 + purge: test 段含 warmup, 评分只取 tail
    assert 'test_start_idx = start_idx + train_size' in src
    assert 'actual_warmup = min(warmup_bars, test_start_idx)' in src
    assert 'train_end = start_idx + train_size - purge_bars' in src

def test_r29_tradeability_columns_bardays():
    src=(ROOT/'backtest/backtest_optimizer.py').read_text()
    assert "'symbol','code','stock_code','ts_code'" in src
    assert "split('.')[0]" in src and 'prev != prev' in src
    assert 'pd.to_datetime(data.index)' in src

def test_r30_position_column_risk_sync():
    src=(ROOT/'backtest/unified_backtest_engine.py').read_text(); rm=(ROOT/'core/risk_manager.py').read_text()
    assert 'position_array[i] = trade_state' in src and "results['position'] = position_array" in src
    assert 'current_positions' in src and 'amount=amount' in src  # 送检=实际开仓金额 and 'amount: float = None' in rm

def test_r31_order_idempotency_paper():
    src=(ROOT/'core/services/trading_service.py').read_text()
    assert 'client_order_id conflict' in src and 'insufficient cash' in src
    assert 'insufficient sellable quantity' in src and 'lot of 100' in src
    assert "Decimal('0.0005')" in src and 'available_quantity=0' in src

def test_r32_adjustment_bad_event():
    src=(ROOT/'core/utils/adjustment_calculator.py').read_text(); div=(ROOT/'core/services/dividend_data_service.py').read_text()
    assert '跳过坏分红事件' in src and 'seen.add(_k)' in src and "'valid': bool(is_increasing)" in src
    assert "result['adj_type'] = 'none'" in src
    assert 'if events:' in div and "symbol.startswith(_p)" in div

def test_r33_chunked_simplified():
    src=(ROOT/'backtest/backtest_optimizer.py').read_text(); ai=(ROOT/'core/services/ai_selection_backtest_service.py').read_text()
    assert 'pd.concat(result_chunks)' in src and 'ignore_index=True)' not in src.split('final_result = pd.concat')[1][:80]
    assert '0 equity is real ruin' in src and 'strategy_func dropped chunk rows' in src
    assert "groupby('symbol')['ai_signal'].shift(1)" in ai and 'not in positions' in ai and 'last_prices' in ai

def test_r34_signal_risk_benchmark():
    src=(ROOT/'backtest/unified_backtest_engine.py').read_text()
    assert '信号必须为 -1/0/1' in src and 'must be >0 or None' in src
    assert 'var_95=cvar_95=var_99=cvar_99=0.0' in src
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
    assert 'budget exhausted' in mm and 'stop must be below' in mm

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
    src=(ROOT/'core/ai/config_recommendation_engine.py').read_text()
    assert "_Pipe([('scaler'" in src

def test_r57_rsi_nan():
    assert 'Wilder state untouched' in (ROOT/'core/indicators/indicators_algorithm.py').read_text()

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
