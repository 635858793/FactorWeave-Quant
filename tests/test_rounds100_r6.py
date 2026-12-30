"""R6 回归: (owner,id) 复合键等。真跑行为测试为主。"""
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def src(p):
    return (ROOT / p).read_text(errors='ignore')


def _svc():
    from core.services.strategy_service import StrategyService
    svc = object.__new__(StrategyService)
    svc._strategy_configs = {}
    svc._strategy_templates = {}
    svc._strategy_groups = {}
    svc._template_store_path = None
    import threading
    svc._template_lock = threading.RLock()
    svc._plugin_factories = {'factorweave': object}
    svc._backtest_tasks = {}
    svc._optimization_tasks = {}
    # R8: 配置持久化失败不再假成功, 裸 svc 须注入真 sqlite 替身 DB
    # (此前靠 DB 失败被吞才通过)。表首列 owner_id 与现行 schema 一致。
    import sqlite3
    from contextlib import contextmanager
    _raw = sqlite3.connect(":memory:")
    _raw.execute(
        "CREATE TABLE strategy_configs (owner_id TEXT NOT NULL DEFAULT '',"
        "strategy_id TEXT NOT NULL, plugin_type TEXT NOT NULL,"
        "parameters TEXT NOT NULL, enabled BOOLEAN DEFAULT TRUE,"
        "created_at TEXT, updated_at TEXT, metadata TEXT DEFAULT '{}',"
        "PRIMARY KEY (owner_id, strategy_id))")
    _raw.execute(
        "CREATE TABLE strategies (id TEXT, name TEXT, strategy_type TEXT,"
        "version TEXT, author TEXT, description TEXT, category TEXT,"
        "created_at TEXT, updated_at TEXT, is_active INTEGER,"
        "metadata TEXT, class_path TEXT)")

    class _Conn:
        def execute(self, sql, params=None):
            cur = _raw.execute(sql, params or ())
            return cur.fetchall() if sql.strip().upper().startswith("SELECT") else None
        def commit(self): _raw.commit()
        def rollback(self): _raw.rollback()

    class _DB:
        @contextmanager
        def get_connection(self, pool_name="strategy_sqlite"):
            yield _Conn()

    svc._database_service = _DB()
    return svc


def test_r6_composite_key_templates_groups():
    from core.services.strategy_service import StrategyTemplate, StrategyGroup
    svc = _svc()
    svc._load_builtin_groups()
    for owner, name in (('alice', 'A模板'), ('bob', 'B模板')):
        t = StrategyTemplate(template_id='same', name=name, description='',
                             plugin_type='factorweave', default_parameters={})
        assert svc.create_template(t, owner_id=owner), owner
        g = StrategyGroup(group_id='trend', name=f'{owner}趋势')
        assert svc.create_group(g, owner_id=owner), owner  # 与内置 trend 同名不撞
    assert svc.get_template('same', owner_id='alice').name == 'A模板'
    assert svc.get_template('same', owner_id='bob').name == 'B模板'
    assert svc.get_template('same', owner_id='carol') is None
    assert svc.get_group('trend', owner_id='alice').name == 'alice趋势'
    assert svc.get_group('trend').is_builtin  # 本地仍见内置
    assert svc.delete_template('same', owner_id='alice')
    assert svc.get_template('same', owner_id='bob') is not None  # 不误删他人


def test_r6_composite_key_configs():
    svc = _svc()
    assert svc.create_strategy_config('s1', 'factorweave', {'a': 1}, owner_id='alice')
    assert svc.create_strategy_config('s1', 'factorweave', {'a': 2}, owner_id='bob')
    assert not svc.create_strategy_config('s1', 'factorweave', {}, owner_id='alice')
    assert svc.get_strategy_config('s1', owner_id='alice').parameters == {'a': 1}
    assert svc.get_strategy_config('s1', owner_id='bob').parameters == {'a': 2}
    assert svc.update_strategy_config('s1', parameters={'a': 9}, owner_id='bob')
    assert svc.get_strategy_config('s1', owner_id='alice').parameters == {'a': 1}
    assert svc.delete_strategy_config('s1', owner_id='alice')
    assert svc.get_strategy_config('s1', owner_id='bob') is not None


def test_r6_db_composite_pk_source():
    s = src('core/services/database_service.py')
    assert 'PRIMARY KEY (owner_id, strategy_id)' in s
    assert 'strategy_configs_old_r6' in s  # 存量迁移



def test_r6_dependency_caps_and_lock():
    for f in ('requirements-base.txt', 'requirements-dev.txt',
              'requirements-gui.txt', 'requirements-ml.txt'):
        for line in src(f).splitlines():
            line = line.strip()
            if '>=' in line and not line.startswith('#'):
                assert '<' in line, (f, line)
    assert 'numpy==2.5.5' in src('requirements-lock-r6.txt')


def test_r6_ui_no_fake_formulas_or_sample_rules():
    a = src('gui/widgets/performance/workers/async_workers.py')
    assert '70 + (100 - cpu_usage)' not in a and '算法指标未接入' in a
    q = src('gui/widgets/data_quality_control_center.py')
    assert '发现3条记录价格超出' not in q and '质量规则源未接入' in q
    for f in ('gui/widgets/task_dependency_visualizer.py',
              'gui/widgets/task_scheduler_control.py'):
        assert '不加载示例任务' in src(f), f



def test_r6_compose_env_injection_wellformed():
    import yaml
    d = yaml.safe_load(src('docker-compose.yml'))
    env = d['services']['backend']['environment']
    hik = [e for e in env if e.startswith('HIKYUU_API_KEY=')]
    assert len(hik) == 1 and hik[0].count('${') == 1 and hik[0].endswith('}')



def test_r6_tenancy_reserved_refund_identity():
    from core.api_tenancy import TenantStore, hash_key
    st = TenantStore()
    try:
        st.register_hash('legacy', 'free', hash_key('k' * 20)); assert False
    except ValueError:
        pass
    t, raw = st.create('bob', 'free')
    assert st.meter(t)[0] and st.check_quota(t)[1]['used'] == 1
    st.revoke('bob')
    assert not st.meter(t)[0]  # 撤销后内存模式不放行
    t2, _ = st.create('bob', 'free')
    st.meter(t2); st.meter(t2)
    st.refund(t)  # 旧对象迟到退款不扣新用量
    assert st.check_quota(t2)[1]['used'] == 2


def test_r6_security_error_shapes_and_legacy_exempt():
    # 注: legacy 默认非 admin/正常计量已改, 见 test_api_tenant_r8; 此处只验错误形状
    from core.api_security import SecurityMiddleware as SM
    assert SM._is_error_payload(b'{"error": "boom"}')
    assert SM._is_error_payload(b'{"status": "degraded"}')
    assert not SM._is_error_payload(b'{"error": null, "data": 1}')
    assert 'tenant:{tenant.tenant_id}' in src('core/api_security.py')
    assert 'status_holder["status"] >= 300' in src('core/api_security.py')


def test_r6_empty_id_and_persist_rollback():
    from core.services.strategy_service import StrategyTemplate
    svc = _svc()
    bad = StrategyTemplate(template_id='', name='x', description='',
                           plugin_type='factorweave', default_parameters={})
    assert not svc.create_template(bad, owner_id='alice')
    good = StrategyTemplate(template_id='t1', name='x', description='',
                            plugin_type='factorweave', default_parameters={})
    assert svc.create_template(good, owner_id='alice')
    svc._template_store_path = pathlib.Path('/proc/nope/store.json')
    upd = StrategyTemplate(template_id='t1', name='y', description='',
                           plugin_type='factorweave', default_parameters={})
    assert not svc.update_template('t1', upd, owner_id='alice')
    assert svc.get_template('t1', owner_id='alice').name == 'x'
    assert not svc.delete_template('t1', owner_id='alice')
    assert svc.get_template('t1', owner_id='alice') is not None



def test_r6_headless_api_import_guards():
    # Docker backend 只装 base: 顶层不得硬依赖 PyQt/matplotlib/aiohttp
    assert 'import aiohttp' not in src('core/services/asset_fallback_loader.py').split('class ')[0]
    assert 'matplotlib' not in src('backtest/unified_backtest_engine.py').split('def ')[0]
    assert 'except ImportError' in src('core/performance/resource_monitor.py')
    assert '__getattr__' in src('utils/__init__.py')


def test_r6_quant_no_code_etf_and_st():
    import pandas as pd
    from core.quant_rules import infer_market, parse_is_st, price_limit_pct
    assert infer_market('510300') == 'SH' and infer_market('159915') == 'SZ'
    assert price_limit_pct('588000') == 0.20
    assert parse_is_st('*ST') and parse_is_st('ST股') and not parse_is_st('false')
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    dates = pd.bdate_range('2026-01-05', periods=8)
    df = pd.DataFrame({'open': 10., 'high': 10.1, 'low': 9.9,
                       'close': [10, 10, 11, 11, 12, 12, 12, 12],
                       'volume': 100000, 'signal': [1, 0, 0, -1, 0, 0, 0, 0]},
                      index=dates)
    for vec in (True, False):
        r = UnifiedBacktestEngine(use_vectorized_engine=vec,
                                  auto_select_engine=False).run_backtest(
            df.copy(), initial_capital=100000)
        assert r['total_trades'] >= 1 and r['final_equity'] > 100000, (vec, r)
        assert r['warnings'] and r['execution_timing'].endswith('t_plus_1_close')
    etf = df.copy(); etf['code'] = '510300'
    r = UnifiedBacktestEngine(use_vectorized_engine=True,
                              auto_select_engine=False).run_backtest(
        etf, initial_capital=100000)
    assert r['total_trades'] >= 1


def test_r6_quant_pending_unaffordable_rangeindex_chunk():
    import pandas as pd
    from backtest.backtest_optimizer import VectorizedBacktestEngine
    eng = VectorizedBacktestEngine()
    dates = pd.bdate_range('2026-01-05', periods=7)
    # 买不起一手不挂 pending: 价格跌下来也不偷袭买入
    df = pd.DataFrame({'close': [10, 10, 10, 10, 8.5, 8.5, 8.5],
                       'volume': 100000, 'code': '600000',
                       'signal': [1, 0, 0, 0, 0, 0, 0]}, index=dates)
    out = eng.run_vectorized_backtest(df, initial_capital=900)
    assert (out['position'] == 0).all(), out['position'].tolist()
    # RangeIndex 不锁 T+1
    df2 = pd.DataFrame({'close': [10, 10, 11, 11, 12, 12, 12, 12],
                        'volume': 100000, 'code': '600000',
                        'signal': [1, 0, 0, -1, 0, 0, 0, 0]})
    out2 = eng.run_vectorized_backtest(df2, initial_capital=100000)
    assert out2['position'].iloc[1] > 0 and out2['position'].iloc[-1] == 0
    # 分块 prev_price 携带: 块首可买 (整段 vs 分块一致)
    df3 = pd.DataFrame({'close': [10.] * 10, 'volume': 100000,
                        'code': '600000',
                        'signal': [0, 0, 0, 0, 1, 0, 0, 0, 0, 0]},
                       index=pd.bdate_range('2026-01-05', periods=10))
    whole = eng.run_vectorized_backtest(df3, initial_capital=100000)
    first, state = eng.run_vectorized_backtest(
        df3.iloc[:5], initial_capital=100000, return_state=True)
    second = eng.run_vectorized_backtest(
        df3.iloc[5:], init_cash=state[0], init_position=state[1],
        init_buy_day=state[2], prev_signal=1.0, init_pending=state[3],
        prev_price=10.0)
    assert second['position'].iloc[0] == whole['position'].iloc[5] > 0


def test_r6_quant_standard_pending_superseded():
    import pandas as pd
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    dates = pd.bdate_range('2026-01-05', periods=6)
    # 涨停挡买 -> 新信号 -1 (空仓) -> 0: 旧买单不得复活
    df = pd.DataFrame({'open': [10, 11, 11, 11, 11, 11],
                       'high': [10, 11, 11, 11, 11, 11],
                       'low': [10, 11, 11, 11, 11, 11],
                       'close': [10, 11, 11, 11, 11, 11],
                       'volume': 100000, 'code': '600000',
                       'signal': [1, -1, 0, 0, 0, 0]}, index=dates)
    r = UnifiedBacktestEngine(use_vectorized_engine=False,
                              auto_select_engine=False).run_backtest(
        df, initial_capital=100000)
    assert r['total_trades'] == 0 and r['final_equity'] == 100000, r


def test_r6_strategy_performance_real_and_indicators():
    import numpy as np, pandas as pd
    svc = _svc()
    from core.strategy_extensions import StandardMarketData, StrategyContext, TimeFrame
    dates = pd.bdate_range('2026-01-05', periods=10)
    close = pd.Series([10, 10, 11, 11, 12, 12, 12, 12, 12, 12], index=dates, dtype=float)
    md = StandardMarketData(symbol='600000', datetime=dates.to_series(),
                            open=close, high=close, low=close, close=close,
                            volume=pd.Series(100000, index=dates))
    ctx = StrategyContext(symbol='600000', timeframe=TimeFrame.DAY_1,
                          start_date=dates[0], end_date=dates[-1],
                          initial_capital=100000)
    from types import SimpleNamespace
    sigs = [SimpleNamespace(timestamp=dates[0], signal_type='buy'),
            SimpleNamespace(timestamp=dates[3], signal_type='sell')]
    perf = svc._performance_from_signals(md, ctx, sigs)
    assert perf.total_return > 0 and perf.equity_curve is not None
    assert perf.metadata['source'] == 'unified_engine_signals'
    assert svc._calculate_equity_curves(md, ctx, perf)[0] is not None
    from core.indicators.indicators_algorithm import calc_rsi
    vals = pd.Series([10.] * 5 + [float('nan')] + [10. + i * 0.1 for i in range(30)])
    rsi = calc_rsi(vals, 14)
    assert rsi.iloc[-1] == rsi.iloc[-1] and rsi.iloc[-1] > 50
    from utils.data_preprocessing import calculate_basic_indicators
    flat = calculate_basic_indicators(pd.DataFrame({'close': [10.] * 40}))
    assert flat['rsi'].iloc[-1] == 50.0
    assert flat['macd'].iloc[:33].isna().all()
    from core.indicators.jit_indicators import calculate_ema_jit, calculate_macd_jit
    ema = calculate_ema_jit(np.arange(1., 31.), 10)
    assert np.isnan(ema[:9]).all() and ema[-1] == ema[-1]
    macd, sig_line, hist = calculate_macd_jit(np.arange(1., 61.))
    assert np.isnan(macd[:33]).all() and macd[-1] == macd[-1]


def test_r6_builtin_first_entry_and_no_fake_sources():
    import pandas as pd
    from core.strategy.builtin_strategies import MAStrategy
    dates = pd.bdate_range('2026-01-05', periods=60)
    data = pd.DataFrame({'close': [10 + i * 0.1 for i in range(60)],
                         'volume': 100000}, index=dates)
    strat = MAStrategy(); strat.set_parameter('min_confidence', 0.0)
    sigs = strat.generate_signals(data)
    assert sigs and str(sigs[0].signal_type).lower().find('buy') >= 0
    assert 'recognize_all(data)' not in src('core/strategy/builtin_strategies.py')
    assert 'plugin.calculate_performance' not in src('core/services/strategy_service.py')
    assert "_code}_{len(kdata)}_{_fp}" in src('gui/widgets/backtest_widget.py')
    assert "stock_data['signal'] = 0.0" not in src('gui/widgets/backtest_widget.py')



def test_r6_ui_fake_success_long_tail():
    assert "'排名百分位': 75.0" not in src('gui/widgets/performance/unified_performance_widget.py')
    assert '订阅中' in src('gui/widgets/enhanced_ui/level2_data_panel.py')
    assert '模拟模式' not in src('gui/widgets/data_quality_control_center.py')
    assert '未应用任何建议' in src('gui/widgets/performance/tabs/system_monitor_tab.py')
    assert '性能评估完成！' not in src('gui/dialogs/performance_evaluation_dialog.py')
    assert 'server_addresses.json' in src('gui/dialogs/data_source_plugin_config_dialog.py')
    assert 'success_rate * 0.95' not in src('gui/widgets/analysis_tabs/pattern_tab_pro.py')
    assert 'cache_hits * 1.1' not in src('gui/widgets/enhanced_ui/data_quality_monitor_tab.py')
    assert '范围中点（非优化）' in src('gui/widgets/parameter_editor.py')
    assert '逐只执行日志未接入' in src('gui/widgets/incremental_update_history_widget.py')
    assert '内容打开/编辑功能未接入' in src('gui/tool_bar.py')
    assert '暂无可用策略' in src('gui/ui_components.py')
    assert 'estimated_flow * 0.7' not in src('gui/widgets/analysis_tabs/hotspot_tab.py')
    import subprocess
    out = subprocess.run(['grep', '-rn', 'await .*event_bus.publish',
                          'core/services', 'gui'], capture_output=True, text=True)
    assert out.stdout.strip() == '', out.stdout


def test_r6_sanitize_and_ai_alert_none():
    from core.utils.user_error import sanitize
    t = sanitize('Authorization: Token abc123 /opt/app/secret.yaml 192.168.1.5:3306 SELECT * FROM users')
    assert 'abc123' not in t and '/opt/app' not in t and '192.168' not in t
    assert 'SELECT' not in t
    from components.ai_alert import AIAlert
    obj = object.__new__(AIAlert)
    obj.data_manager = None
    obj._fetch_ai_predicted_value = lambda indicator: None
    assert obj._fetch_indicator_value('price', '600000') is None
    res = obj._check_condition({'indicator': 'price', 'threshold': 10,
                                'operator': '<', 'stock_code': '600000'})
    assert res['triggered'] is False and res['value'] is None



def test_r6_engineering_guards():
    assert 'COPY tests/ ./tests/' in src('deployment/docker/Dockerfile')
    assert '!config/app_config.json' in src('.dockerignore')
    assert 'factorweave-api' not in src('pyproject.toml')
    assert '>=3.11,<3.13' in src('pyproject.toml')
    assert 'benchmark:' in src('pytest.ini')
    assert 'test_comprehensive_validation' not in src('pytest.ini')
    compile(src('tests/test_comprehensive_validation.py'),
            'test_comprehensive_validation.py', 'exec')
    for f in ('requirements-base.txt', 'requirements-dev.txt',
              'requirements-gui.txt', 'requirements-ml.txt',
              'requirements.txt', 'requirements-gpu.txt'):
        for line in src(f).splitlines():
            line = line.strip()
            if '>=' in line and not line.startswith('#'):
                assert '<' in line, (f, line)
    assert 'pytdx' in src('requirements-base.txt')
    assert 'defusedxml' in src('requirements-base.txt')
    ci = src('.github/workflows/ci.yml')
    assert 'test_rounds100_r6.py' in ci
    assert '--collect-only' in ci
    assert ci.count('pytest tests/ -v') == 1  # single test+coverage pass



if __name__ == '__main__':
    fns = [(k, v) for k, v in sorted(globals().items()) if k.startswith('test_')]
    passed = 0
    for name, fn in fns:
        try:
            fn(); print(f'PASS {name}'); passed += 1
        except Exception as e:
            print(f'FAIL {name}: {e!r}')
    print(f'{passed}/{len(fns)} PASS')
    sys.exit(0 if passed == len(fns) else 1)
