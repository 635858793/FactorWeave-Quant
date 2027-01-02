"""iter199 B路:调度保存竞态/插件打包/AI混票缓存/警报回执/扩展依赖/
预处理别名/基本面身份/规则重名/MC上限/分布式deadline 行为回归。
GUI offscreen 真构造行为回归。"""
import json
import os
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')


def _raises(fn):
    try:
        fn()
        return False
    except Exception:
        return True


def _qapp():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


# ---- P1-1 调度保存锁 ----
def test_incremental_delete_serialized_with_save(tmp_path):
    _qapp()
    from PyQt5.QtCore import QObject
    from core.services.incremental_data_analyzer import DownloadStrategy
    from core.services.incremental_update_scheduler import (
        IncrementalUpdateScheduler, ScheduledTask, ScheduleType)
    s = IncrementalUpdateScheduler.__new__(IncrementalUpdateScheduler)
    QObject.__init__(s)
    s.tasks = {'t1': ScheduledTask(
        't1', 'n', ['600000'], 'K', '日', '09:30', ['monday'],
        ScheduleType.WEEKLY, 7, 30, DownloadStrategy.LATEST_ONLY, True)}
    s._lock = threading.RLock()
    s._load_incomplete = False
    s.last_save_error = None
    s._tasks_file = tmp_path / 'tasks.json'
    assert s._save_tasks() is True
    # 持保存锁时 delete 不得中途变更/落盘;释放后删除真落盘不复活
    lock = s._get_save_lock()
    result = []
    with lock:
        th = threading.Thread(target=lambda: result.append(s.delete_task('t1')))
        th.start()
        th.join(0.3)
        assert th.is_alive() and 't1' in s.tasks
    th.join(5)
    assert result == [True]
    assert json.loads(s._tasks_file.read_text()) == []
    # 并发 save+delete 最终文件无已删任务
    s.tasks = {'t2': ScheduledTask(
        't2', 'n', ['600000'], 'K', '日', '09:30', ['monday'],
        ScheduleType.WEEKLY, 7, 30, DownloadStrategy.LATEST_ONLY, True)}
    threads = [threading.Thread(target=s._save_tasks) for _ in range(5)]
    threads.append(threading.Thread(target=lambda: s.delete_task('t2')))
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert json.loads(s._tasks_file.read_text()) == []


def test_task_scheduler_cancel_serialized(tmp_path):
    _qapp()
    from PyQt5.QtCore import QObject
    from core.services.task_scheduler import (
        ScheduledTask, TaskScheduler, TaskStatus, TaskType)
    ts = TaskScheduler.__new__(TaskScheduler)
    QObject.__init__(ts)
    ts.tasks = {}
    ts.task_timers = {}
    ts.scheduler_timer = None
    ts.save_timer = None
    ts._load_incomplete = False
    ts.last_save_error = None
    ts.storage_path = tmp_path / 't.json'
    task = ScheduledTask(task_id='a', name='n', task_type=TaskType.ONE_TIME,
                         task_function='f', task_data={},
                         next_execution_at=(__import__('datetime').datetime.now()+__import__('datetime').timedelta(days=1)).isoformat())
    assert ts._add_task(task) is True
    result = []
    with ts._get_save_lock():
        th = threading.Thread(target=lambda: result.append(ts.cancel_task('a')))
        th.start()
        th.join(0.3)
        assert th.is_alive() and ts.tasks['a'].status == TaskStatus.PENDING
    th.join(5)
    assert result == [True]
    saved = json.loads(ts.storage_path.read_text())
    assert saved['tasks'][0]['status'] == 'cancelled'


# ---- P2-5/6 功能控制 ----
def test_feature_core_status_and_nan(tmp_path):
    from core.services.feature_control_service import (
        FeatureControlService, FeatureStatus)
    cfg = tmp_path / 'feature.json'
    svc = FeatureControlService(str(cfg))
    svc.available_dependencies = {'portfolio_data'}
    core = svc.features['risk_management']
    for st in (FeatureStatus.DISABLED, FeatureStatus.MAINTENANCE,
               FeatureStatus.UNAVAILABLE):
        core.status = st
        assert svc.is_feature_enabled('risk_management') is False
    core.status = FeatureStatus.ENABLED
    assert svc.is_feature_enabled('risk_management') is True
    # NaN last_updated 拒绝落盘,原文件不写非法JSON
    assert svc._save_feature_configs() is True
    before = cfg.read_text()
    core.last_updated = float('nan')
    assert svc._save_feature_configs() is False
    assert cfg.read_text() == before
    core.last_updated = time.time() + 100000
    assert svc._save_feature_configs() is False
    # 加载 NaN 时间戳被净化,保存后严格JSON可解析
    data = json.loads(before)
    data['risk_management']['last_updated'] = float('nan')
    cfg.write_text(json.dumps(data))  # 写出 NaN 字面量
    svc2 = FeatureControlService(str(cfg))
    assert svc2.config_degraded is True
    assert svc2._save_feature_configs() is True
    json.loads(cfg.read_text(),
               parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)))
    # 配置损坏 fail-closed 含CORE禁用+报错披露
    cfg.write_text('{broken')
    svc3 = FeatureControlService(str(cfg))
    assert svc3.config_load_error
    assert all(not svc3.is_feature_enabled(n) for n in svc3.features)
    # 并发保存唯一临时名不竞态
    results = []
    threads = [threading.Thread(
        target=lambda: results.append(svc2._save_feature_configs()))
        for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert results == [True] * 8


# ---- P1-2 插件打包 ----
def _make_plugin(tmp_path):
    proj = tmp_path / 'proj'
    (proj / 'resources').mkdir(parents=True)
    (proj / 'plugin.json').write_text(json.dumps({
        'name': 'demo', 'version': '1.0.0',
        'main_module': 'main', 'main_class': 'Demo'}))
    (proj / 'main.py').write_text('class Demo:\n    pass\n')
    (proj / 'resources' / 'icon.txt').write_text('icon')
    return proj


def test_plugin_sdk_symlink_rejected_and_build_ok(tmp_path):
    from plugins.development.plugin_sdk import PluginSDK
    sdk = PluginSDK(str(tmp_path / 'ws'))
    proj = _make_plugin(tmp_path)
    outside = tmp_path / 'secret.txt'
    outside.write_text('secret')
    os.symlink(outside, proj / 'resources' / 'evil.txt')
    result = sdk.validate_plugin_project(str(proj))
    assert result['valid'] is False
    assert _raises(lambda: sdk.build_plugin(str(proj), str(tmp_path / 'out')))
    (proj / 'resources' / 'evil.txt').unlink()
    assert sdk.validate_plugin_project(str(proj))['valid'] is True
    zip_path = sdk.build_plugin(str(proj), str(tmp_path / 'out'))
    assert Path(zip_path).is_file() and Path(zip_path).stat().st_size > 0
    import hashlib
    digest = hashlib.sha256(Path(zip_path).read_bytes()).hexdigest()
    assert digest in Path(zip_path + '.sha256').read_text()
    # 文件数上限
    import plugins.development.plugin_sdk as sdk_mod
    orig = sdk_mod._MAX_PLUGIN_FILES
    sdk_mod._MAX_PLUGIN_FILES = 1
    try:
        assert sdk.validate_plugin_project(str(proj))['valid'] is False
    finally:
        sdk_mod._MAX_PLUGIN_FILES = orig


# ---- P2-3/4 AI预测 ----
def _kdata(n=25, **over):
    dates = pd.bdate_range(end=pd.Timestamp.now().normalize(), periods=n)
    df = pd.DataFrame({
        'date': dates, 'symbol': ['600000'] * n,
        'open': [10.0] * n, 'high': [11.0] * n,
        'low': [9.0] * n, 'close': [10.5] * n, 'volume': [1000] * n})
    for k, v in over.items():
        df[k] = v
    return df


def _ai_svc():
    from core.services.ai_prediction_service import AIPredictionService
    svc = AIPredictionService.__new__(AIPredictionService)
    svc._models = {}
    svc._model_metadata = {}
    svc.model_config = {'model_type': 'rule'}
    svc.cache_config = {'enable_cache': True}
    svc._predictions_cache = {}
    svc._cache_timestamps = {}
    svc._cache_hits = 0
    svc._cache_misses = 0
    return svc


def test_ai_validate_kdata_identity_date_ohlc_bool():
    svc = _ai_svc()
    assert svc._validate_kdata(_kdata()) is True
    alias = _kdata(symbol=['600000', '600000.SH', 'SH600000'] * 8 + ['600000'])
    assert svc._validate_kdata(alias) is True  # alias同股不误杀
    mixed = _kdata()
    mixed.loc[3, 'symbol'] = '000001'
    assert _raises(lambda: svc._validate_kdata(mixed))
    conflict = _kdata()
    conflict['code'] = '000001'
    assert _raises(lambda: svc._validate_kdata(conflict))
    future = _kdata()
    future.loc[24, 'date'] = pd.Timestamp.now() + pd.Timedelta(days=30)
    assert _raises(lambda: svc._validate_kdata(future))
    reversed_df = _kdata().iloc[::-1].reset_index(drop=True)
    assert _raises(lambda: svc._validate_kdata(reversed_df))
    dup = _kdata()
    dup.loc[5, 'date'] = dup.loc[4, 'date']
    assert _raises(lambda: svc._validate_kdata(dup))
    bad_ohlc = _kdata()
    bad_ohlc.loc[0, 'open'] = 99.0
    assert _raises(lambda: svc._validate_kdata(bad_ohlc))
    bool_df = _kdata()
    bool_df['close'] = [True] * 25
    assert _raises(lambda: svc._validate_kdata(bool_df))


def test_ai_cache_key_attrs_model_kwargs_and_degraded_stamp():
    svc = _ai_svc()
    df = _kdata()
    k1 = svc._generate_cache_key(df, 'm')
    df2 = _kdata()
    df2.attrs['stale'] = True
    df2.attrs['as_of'] = '2026-01-01'
    assert svc._generate_cache_key(df2, 'm') != k1
    # kwargs 拼接碰撞
    assert svc._generate_cache_key(df, 'm', a='1_b_2') != \
        svc._generate_cache_key(df, 'm', a=1, b=2)
    assert svc._generate_cache_key(df, 'm', a=1) != \
        svc._generate_cache_key(df, 'm', a=True)
    # 模型身份变化换键
    from core.services.ai_prediction_service import PredictionType
    svc._models = {PredictionType.TREND: 'statistical'}
    k_model = svc._generate_cache_key(df, 'm')
    assert k_model != k1
    svc._model_metadata = {PredictionType.TREND: {'version': 'v2'}}
    assert svc._generate_cache_key(df, 'm') != k_model
    # attrs degraded 透传到预测结果
    stale = _kdata()
    stale.attrs['stale'] = True
    stale.attrs['partial'] = True
    stale.attrs['as_of'] = '2026-01-01'
    r = svc.predict_trend(stale)
    assert r['degraded'] is True
    assert 'data_stale' in r['degraded_reasons']
    assert r['data_as_of'] == '2026-01-01'


# ---- P2-7/8/9 警报/故障/异常回执 ----
def test_performance_alert_duplicate_and_live_ref():
    from core.services.performance_service import (
        PerformanceAlert, PerformanceService)
    svc = PerformanceService.__new__(PerformanceService)
    svc._alerts_lock = threading.RLock()
    svc._alerts = [
        PerformanceAlert('dup', 'cpu', 99, 95, 'critical', 'x'),
        PerformanceAlert('dup', 'cpu', 98, 95, 'critical', 'y'),
        PerformanceAlert('one', 'cpu', 90, 95, 'warning', 'z')]
    active = svc.get_active_alerts()
    active[0].resolved = True  # 活引用篡改不得影响内部
    assert svc._alerts[0].resolved is False
    assert svc.resolve_alert('dup') is True
    assert all(a.resolved for a in svc._alerts if a.alert_id == 'dup')
    assert svc.resolve_alert('dup') is False  # 已解决不报成功
    assert svc.resolve_alert('nope') is False


def test_fault_resolve_receipt():
    from core.services.fault_tolerance_manager import (
        FailureDetector, FailureEvent, HealthMetrics)
    det = FailureDetector()
    r = det.resolve_failure('n1', 'high_error_rate', 'critical')
    assert r['status'] == 'not_found' and r['resolved'] is False
    assert 'n1' not in det.active_failures  # 无匹配不建账
    det.active_failures['n1'].add('high_error_rate_critical')
    det.detection_history['n1'].append(FailureEvent(
        node_id='n1', failure_type='high_error_rate', severity='critical',
        timestamp=datetime.now(), description='x', metrics=HealthMetrics()))
    r = det.resolve_failure('n1', 'high_error_rate', 'critical')
    assert r['status'] == 'resolved' and r['resolved_count'] == 1
    r = det.resolve_failure('n1', 'high_error_rate', 'critical')
    assert r['status'] == 'already_resolved' and r['resolved'] is False


def test_bridge_anomaly_and_apply_executor():
    from core.services.enhanced_performance_bridge import (
        EnhancedPerformanceBridge, PerformanceAnomaly,
        PerformanceAnomalyType, PerformanceOptimizationSuggestion)
    bridge = EnhancedPerformanceBridge.__new__(EnhancedPerformanceBridge)
    bridge.anomalies = [
        PerformanceAnomaly('dup', PerformanceAnomalyType.SPIKE, 'cpu',
                           1, 1, 1, 'high', 'x'),
        PerformanceAnomaly('dup', PerformanceAnomalyType.SPIKE, 'cpu',
                           1, 1, 1, 'high', 'y')]
    assert bridge.resolve_anomaly('dup') is True
    assert all(a.resolved_at is not None for a in bridge.anomalies)
    assert bridge.resolve_anomaly('dup') is False
    bridge.optimization_suggestions = [PerformanceOptimizationSuggestion(
        's1', 'cpu', 1, 1, 0.5, ['act'], {}, 'easy', 'high')]
    bridge.suggestion_executor = None
    assert bridge.apply_optimization_suggestion('s1') is False
    assert len(bridge.optimization_suggestions) == 1  # 无执行器保留条目
    assert bridge.last_apply_receipt['degraded'] is True
    assert bridge.register_suggestion_executor(lambda s: 'false') is True
    assert bridge.apply_optimization_suggestion('s1') is False
    assert len(bridge.optimization_suggestions) == 1
    assert bridge.register_suggestion_executor(lambda s: True) is True
    assert bridge.apply_optimization_suggestion('s1') is True
    assert bridge.optimization_suggestions == []
    assert bridge.apply_optimization_suggestion('s1') is False


# ---- P2-10 扩展依赖/中途禁用 ----
def test_extension_mid_disable_and_dependencies():
    from core.services.extension_service import ExtensionPoint, ExtensionService
    svc = ExtensionService()
    ran = []
    svc.register_extension('first', ExtensionPoint.DATA_LOAD,
                           lambda: svc.disable_extension_point(
                               ExtensionPoint.DATA_LOAD) or ran.append('first'))
    svc.register_extension('second', ExtensionPoint.DATA_LOAD,
                           lambda: ran.append('second'))
    svc.execute_extension_point(ExtensionPoint.DATA_LOAD)
    assert ran == ['first']  # 中途禁用后后续不执行
    svc.enable_extension_point(ExtensionPoint.DATA_LOAD)
    svc2 = ExtensionService()
    ran2 = []
    svc2.register_extension('needy', ExtensionPoint.DATA_LOAD,
                            lambda: ran2.append('needy'),
                            dependencies=['ghost'])
    svc2.execute_extension_point(ExtensionPoint.DATA_LOAD)
    assert ran2 == []
    assert svc2.get_extension_metrics()['degraded_extensions']
    svc2.register_extension('ghost', ExtensionPoint.DATA_LOAD,
                            lambda: ran2.append('ghost'))
    svc2.execute_extension_point(ExtensionPoint.DATA_LOAD)
    assert 'needy' in ran2 and 'ghost' in ran2
    assert svc2.register_extension('selfdep', ExtensionPoint.DATA_LOAD,
                                   lambda: None,
                                   dependencies=['selfdep']) is False


# ---- P2-11 预处理别名 ----
def test_preprocessing_alias_dup_and_grouping():
    from data.data_preprocessing import (
        optimize_data_quality, prepare_features_and_labels, preprocess_data)
    dates = pd.bdate_range(end=pd.Timestamp.now().normalize(), periods=6)
    # alias同股同日重复:标签生成整批拒绝
    dup = pd.DataFrame({
        'date': list(dates) + [dates[0]],
        'symbol': ['600000'] * 6 + ['600000.SH'],
        'open': 10.0, 'high': 11.0, 'low': 9.0,
        'close': [10, 11, 12, 13, 14, 15, 99], 'volume': 100})
    assert _raises(lambda: prepare_features_and_labels(dup, future_period=2))
    # preprocess alias同日去重keep-last+degraded披露
    out = preprocess_data(dup.copy())
    assert len(out) == 6
    assert out.attrs.get('degraded') is True
    # alias交替同一序列:returns跨别名连续计算不拆组
    alt = pd.DataFrame({
        'date': dates,
        'symbol': ['600000', '600000.SH', 'SH600000'] * 2,
        'open': 10.0, 'high': 20.0, 'low': 5.0,
        'close': [10.0, 11.0, 12.1, 13.31, 14.641, 16.1051],
        'volume': 100})
    out2 = preprocess_data(alt.copy())
    assert out2['returns'].iloc[1] == pytest.approx(0.1)
    assert out2['returns'].iloc[2] == pytest.approx(0.1)
    # 填充跨别名同组且不串另一只股
    fill = pd.DataFrame({
        'date': list(dates[:4]) * 2,
        'symbol': ['600000', '600000.SH', 'SH600000', '600000'] + ['000001'] * 4,
        'open': 10.0, 'high': 20.0, 'low': 5.0, 'close': 10.0, 'volume': 100,
        'feat': [1.0, None, None, None] + [100.0] * 4})
    out3 = optimize_data_quality(fill)
    a_rows = out3[out3['symbol'].str.contains('600000')]
    b_rows = out3[out3['symbol'] == '000001']
    assert list(a_rows['feat']) == [1.0] * 4
    assert list(b_rows['feat']) == [100.0] * 4


# ---- P2-12 akshare基本面身份 ----
def test_akshare_fundamental_identity_gate(monkeypatch):
    import plugins.data_sources.stock.akshare_plugin as plug
    from loguru import logger
    p = plug.AKSharePlugin.__new__(plug.AKSharePlugin)
    p.logger = logger
    p.cached_fundamental_data = {}
    p.cache_duration = 3600
    for bad in ('garbage!!', '000001.SH', '', '12345'):
        r = p.get_fundamental_data(bad)
        assert r.get('error') == 'invalid_symbol' and r.get('degraded') is True
    assert p.cached_fundamental_data == {}
    calls = []
    info = pd.DataFrame({'item': ['股票代码', '总股本', '流通股', '总市值',
                                  '流通市值', '行业', '上市时间'],
                         'value': ['600000', 1e10, 8e9, 1e12, 8e11,
                                   '银行', '19991110']})
    fake_ak = SimpleNamespace(
        stock_individual_info_em=lambda symbol: calls.append(symbol) or info,
        stock_financial_abstract=lambda symbol: pd.DataFrame(),
        stock_zh_a_spot_em=lambda: pd.DataFrame(
            {'代码': ['600000'], '市盈率-动态': [5.0], '市净率': [0.5]}))
    monkeypatch.setattr(plug, 'ak', fake_ak)
    monkeypatch.setattr(plug, 'AKSHARE_AVAILABLE', True)
    monkeypatch.setattr(plug.time, 'sleep', lambda *_: None)
    r = p.get_fundamental_data('SH600000')
    assert r['symbol'] == '600000.SH' and r['code'] == '600000'
    assert r['market'] == 'SH' and not r.get('degraded')
    assert list(p.cached_fundamental_data) == ['fundamental_600000.SH']
    r2 = p.get_fundamental_data('600000')  # alias同缓存键,不再调API
    assert r2['symbol'] == '600000.SH' and len(calls) == 1


# ---- P3-13 动态风控规则/hours ----
def test_dynamic_risk_rule_unique_and_hours():
    from core.services.dynamic_risk_adjustment_service import (
        AdjustmentRule, AdjustmentTrigger, DynamicRiskAdjustmentEngine)
    eng = DynamicRiskAdjustmentEngine.__new__(DynamicRiskAdjustmentEngine)
    eng.adjustment_rules = []
    eng.adjustment_history = deque()
    rule = AdjustmentRule('r1', AdjustmentTrigger.TIME_BASED,
                         lambda m: True, lambda m: {})
    assert eng.add_custom_rule(rule) is True
    assert eng.add_custom_rule(AdjustmentRule(
        'r1', AdjustmentTrigger.TIME_BASED, lambda m: True,
        lambda m: {})) is False
    assert eng.enable_rule('unknown') is False
    assert eng.enable_rule('r1', 'garbage') is False
    assert rule.enabled is True
    assert eng.enable_rule('r1', False) is True and rule.enabled is False
    # 存量同名多条全改
    eng.adjustment_rules.append(AdjustmentRule(
        'r1', AdjustmentTrigger.TIME_BASED, lambda m: True, lambda m: {}))
    assert eng.enable_rule('r1', True) is True
    assert all(r.enabled for r in eng.adjustment_rules)
    for bad_hours in (float('nan'), -1, 0, float('inf'), '24'):
        assert _raises(lambda h=bad_hours: eng.export_adjustment_history(h))
    assert eng.export_adjustment_history(24) == []


# ---- P3-14 蒙特卡洛上限/block/预算 ----
def test_monte_carlo_caps():
    from core.services.ai_selection_backtest_service import (
        AISelectionBacktestConfig, AISelectionBacktestService)
    assert _raises(lambda: AISelectionBacktestConfig(
        monte_carlo_simulations=10001))
    assert AISelectionBacktestConfig(
        monte_carlo_simulations=10000).monte_carlo_simulations == 10000
    svc = AISelectionBacktestService.__new__(AISelectionBacktestService)
    signals = pd.DataFrame({'symbol': ['600000'] * 10,
                            'date': pd.bdate_range('2026-01-01', periods=10),
                            'ai_signal': [1.0] * 10})
    cfg = SimpleNamespace(monte_carlo_simulations=5, mc_noise_block_bars=0,
                          benchmark_symbol='000300')
    r = svc._run_monte_carlo_simulation(signals, cfg, pd.DataFrame())
    assert r['available'] is False and 'mc_noise_block_bars' in r['error']
    cfg2 = SimpleNamespace(monte_carlo_simulations=10000,
                           mc_noise_block_bars=5, benchmark_symbol='000300')
    big = pd.DataFrame({'symbol': ['600000'] * 6000,
                        'date': pd.bdate_range('2000-01-01', periods=6000),
                        'ai_signal': [1.0] * 6000})
    r2 = svc._run_monte_carlo_simulation(big, cfg2, pd.DataFrame())
    assert r2['available'] is False and '预算超限' in r2['error']


# ---- P3-15 分布式deadline/cancel锁 ----
def test_distributed_deadline_and_cancel_lock():
    import asyncio
    from distributed_node.api.models import TaskStatus, TaskType
    from distributed_node.task_executor import TaskExecutor
    ex = TaskExecutor()
    loop = asyncio.new_event_loop()
    try:
        fut = loop.create_future()
        ex.queued_tasks['q1'] = {
            'task_type': TaskType.CUSTOM,
            'queued_at': datetime.now() - timedelta(seconds=60),
            'priority': 5, 'timeout': 10,
            'deadline': time.monotonic() - 1}
        ex._pending_items['q1'] = (5, 0, 'q1', TaskType.CUSTOM, {}, 10, fut)
        status = ex.get_task_status('q1')
        assert status.status == TaskStatus.CANCELLED
        assert 'q1' not in ex.queued_tasks
        assert fut.done() and fut.result().status == TaskStatus.CANCELLED
        # 未过期排队披露年龄
        ex.queued_tasks['q2'] = {
            'task_type': TaskType.CUSTOM,
            'queued_at': datetime.now() - timedelta(seconds=30),
            'priority': 5, 'timeout': 300,
            'deadline': time.monotonic() + 300}
        st2 = ex.get_task_status('q2')
        assert st2.status == TaskStatus.PENDING
        assert st2.result['queued_age_seconds'] >= 29
        # cancel 持状态锁
        result = []
        with ex._state_lock:
            th = threading.Thread(
                target=lambda: result.append(ex.cancel_task('q2')))
            th.start()
            th.join(0.3)
            assert th.is_alive() and 'q2' in ex.queued_tasks
        th.join(5)
        assert result[0]['cancelled'] is True
    finally:
        loop.close()


# ---- P3-16/17 GUI 回执(offscreen 真构造+行为) ----
def test_gui_dialogs_receipt_ok_offscreen(monkeypatch):
    _qapp()
    import gui.dialogs.ai_prediction_config_dialog as ai_mod
    from gui.dialogs.ai_prediction_config_dialog import AIPredictionConfigDialog
    from gui.dialogs.connection_pool_manager_dialog import (
        ConnectionPoolManagerDialog)
    dlg = AIPredictionConfigDialog()
    pool = ConnectionPoolManagerDialog()
    assert pool is not None
    infos = []
    monkeypatch.setattr(ai_mod.QMessageBox, 'information',
                        staticmethod(lambda *a, **k: infos.append(a)))
    monkeypatch.setattr(ai_mod, 'show_user_error', lambda *a, **k: None)
    dlg.config_manager = SimpleNamespace(
        update_config=lambda *a, **k: 'false')
    dlg.apply_config()
    assert infos == []  # "false" 回执不得报成功
    assert '失败' in dlg.status_label.text()
    dlg.config_manager = SimpleNamespace(
        update_config=lambda *a, **k: None,
        get_config_history=lambda limit=20: [])
    dlg.apply_config()
    assert infos  # void None 回执真成功才报成功
    assert '已保存' in dlg.status_label.text()
