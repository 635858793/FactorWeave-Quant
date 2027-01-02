"""iter221B 回归:未来门残留/身份互核/假零/回执/缓存披露等14项。"""
import json
import os
import time
from datetime import date, datetime, timedelta

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
os.environ.setdefault('TZ', 'Asia/Shanghai')

import pandas as pd
import pytest


def _now():
    return pd.Timestamp.now()


# ---- 1 未来门 ----
def test_1_future_gate_core():
    from core.future_gate import axis_has_future, future_mask, moment_is_future
    now = _now()
    assert not axis_has_future(pd.DatetimeIndex([now.normalize()]))  # 今天午夜日线合法
    assert axis_has_future(pd.DatetimeIndex([now.normalize() + pd.Timedelta(days=1)]))
    assert axis_has_future(pd.Series([now + pd.Timedelta(hours=2)]))  # 旧1天容差放行
    assert not axis_has_future(pd.Series([now + pd.Timedelta(minutes=3)]))
    assert not axis_has_future(pd.Series([now - pd.Timedelta(days=30)]))
    assert future_mask(pd.Series([now + pd.Timedelta(hours=2), now])).tolist() == [True, False]
    assert moment_is_future(date.today() + timedelta(days=1))
    assert not moment_is_future(date.today())
    assert moment_is_future(datetime.now() + timedelta(hours=2))
    assert moment_is_future(now.normalize() + pd.Timedelta(days=1), date_only=True)


def test_1_future_gate_entries():
    from data.data_preprocessing import _validate_date_aliases
    now = _now()
    with pytest.raises(ValueError):
        _validate_date_aliases(pd.DataFrame(
            {'date': [now.normalize() + pd.Timedelta(days=1)]}))
    _validate_date_aliases(pd.DataFrame({'date': [now.normalize()]}))  # 合法
    with pytest.raises(ValueError):
        _validate_date_aliases(pd.DataFrame(
            {'datetime': [now + pd.Timedelta(hours=2)]}))

    from core.ai.intelligent_selection.market_detector import _panel_ok
    fut = pd.DataFrame({'date': [now.normalize() - pd.Timedelta(days=1),
                                 now.normalize() + pd.Timedelta(days=1)],
                        'close': [1.0, 2.0]})
    assert _panel_ok(fut) is False
    ok = pd.DataFrame({'date': [now.normalize() - pd.Timedelta(days=1),
                                now.normalize()], 'close': [1.0, 2.0]})
    assert _panel_ok(ok) is True

    from data.data_loader import _time_series_problems, align_and_process_data
    problems, _ = _time_series_problems(pd.DataFrame(
        {'date': [now.normalize() + pd.Timedelta(days=1)], 'close': [1.0]}))
    assert any('future' in p for p in problems)
    kdata = pd.DataFrame(
        {'close': [1.0, 2.0]},
        index=pd.DatetimeIndex([now.normalize() - pd.Timedelta(days=1),
                                now.normalize() + pd.Timedelta(days=1)]))
    with pytest.raises(ValueError):
        align_and_process_data(kdata)
    # lag 推到未来:剔除计数 degraded,不进网格
    k2 = pd.DataFrame({'close': [1.0]},
                      index=pd.DatetimeIndex([now.normalize()]))
    out = align_and_process_data(k2, availability_lag_days=5)
    assert out.attrs.get('future_lag_rows_dropped') == 1
    assert out.attrs.get('degraded') is True

    from plugins.data_sources.crypto._kline_validation import validate_kline_df
    df = pd.DataFrame(
        {'open': [1.0], 'high': [1.0], 'low': [1.0], 'close': [1.0],
         'volume': [1.0]},
        index=pd.DatetimeIndex([now + pd.Timedelta(hours=2)]))
    assert validate_kline_df(df).attrs.get('error')
    df_ok = df.copy()
    df_ok.index = pd.DatetimeIndex([now.normalize()])
    assert not validate_kline_df(df_ok).attrs.get('error')


# ---- 2 股票池身份 ----
def test_2_stock_pool_identity():
    from core.services.market_service import _parse_stock_pool_rows
    rows = [
        {'code': '600000.SH', 'name': 'a', 'market': 'SZ', 'is_active': True},
        {'code': '600001', 'name': 'b', 'market': 'SH',
         'is_active': True, 'active': False},
        {'code': '000001', 'name': 'c', 'market': 'SZ', 'status': 'active'},
        {'code': '000001.SZ', 'name': 'c2', 'market': 'SZ', 'is_active': True},
        {'code': '600002', 'name': 'd', 'market': '上海',
         'status': 'listed', 'is_active': 'true'},
        {'code': '600002.SH', 'name': 'd', 'market': 'SH', 'is_active': True},
        {'code': '600003', 'name': 'e', 'market': 'SH',
         'is_active': True, 'status': 'delisted'},
    ]
    stocks, _ind, rejected, reasons = _parse_stock_pool_rows(rows)
    assert set(stocks) == {'600002.SH'}  # 合法行不误杀
    assert stocks['600002.SH'].is_active is True
    assert rejected == 6
    assert reasons['code_market_conflict'] == 1
    assert reasons['active_alias_conflict'] == 2
    assert reasons['duplicate_conflict'] == 2
    assert reasons['duplicate_identical'] == 1


# ---- 3+14 形态 ----
def _pattern_tab():
    from gui.widgets.analysis_tabs.pattern_tab_pro import PatternAnalysisTabPro
    from PyQt5.QtWidgets import QApplication, QWidget
    QApplication.instance() or QApplication([])
    tab = PatternAnalysisTabPro.__new__(PatternAnalysisTabPro)
    QWidget.__init__(tab)
    tab.sensitivity_slider = type('S', (), {'value': lambda self: 70})()
    tab.min_confidence = type('S', (), {'value': lambda self: 0.5})()
    tab._get_pattern_start_date = lambda: '2026-01-01'
    tab._get_pattern_end_date = lambda: '2026-01-02'
    tab._calculate_price_change = lambda: '+0.00%'
    tab._calculate_target_price = lambda *a: 'N/A'
    tab._get_recommendation = lambda *a: '继续观察'
    return tab


def test_3_pattern_sort_and_error(monkeypatch):
    import gui.widgets.analysis_tabs.pattern_tab_pro as mod
    tab = _pattern_tab()
    kdata = pd.DataFrame({'close': [1.0, 2.0]})
    kdata.attrs['is_real'] = True
    tab.current_kdata = kdata

    class _Rec:
        def __init__(self, **kw):
            pass

        def identify_patterns(self, df, **kw):
            return [{'pattern_name': '低分', 'score': 0.3},
                    {'pattern_name': '高分', 'score': 0.9}]

    monkeypatch.setattr(mod, 'EnhancedPatternRecognizer', _Rec)
    out = tab._detect_patterns_with_real_algorithm()  # ≥2 不崩
    assert [p['name'] for p in out] == ['高分', '低分']
    assert out[0]['confidence'] is None and out[0]['real_data'] is True

    class _Boom:
        def __init__(self, **kw):
            raise RuntimeError('recognizer boom')

    monkeypatch.setattr(mod, 'EnhancedPatternRecognizer', _Boom)
    err = tab._detect_patterns_with_real_algorithm()
    assert err != [] and err[0]['error'] and err[0]['degraded'] is True
    assert tab.last_pattern_error


def test_14_pattern_table_extract():
    from PyQt5.QtWidgets import QApplication, QTableWidget, QTableWidgetItem
    QApplication.instance() or QApplication([])
    tab = _pattern_tab()
    table = QTableWidget(4, 3)
    rows = [('形态A', '反转', '150%'), ('', '反转', '50%'),
            ('形态B', '持续', '-20%'), ('形态C', '持续', '0.750')]
    for r, (n, c, v) in enumerate(rows):
        table.setItem(r, 0, QTableWidgetItem(n))
        table.setItem(r, 1, QTableWidgetItem(c))
        table.setItem(r, 2, QTableWidgetItem(v))
    tab.patterns_table = table
    tab.analysis_results = {'patterns': [
        {'name': '形态C', 'real_data': True}]}
    out = tab._extract_patterns_from_table()
    assert [p['name'] for p in out] == ['形态A', '形态B', '形态C']  # 空名剔除
    assert out[0]['confidence'] is None
    assert out[0]['confidence_status'] == 'invalid_out_of_range'
    assert out[1]['confidence'] is None
    assert out[2]['confidence'] == 0.75 and out[2]['real_data'] is True
    assert out[0]['real_data'] is False  # 无来源不硬编码 True


# ---- 4 LLM 配置 ----
def test_4_llm_config_validation():
    from core.services.llm_config_service import LLMConfig, LLMProvider
    ok = LLMConfig(provider='openai', model='gpt-4', temperature=1,
                   extra_params={'a': {'b': 1}})
    assert ok.provider is LLMProvider.OPENAI and ok.temperature == 1.0
    for kw in ({'temperature': 2.5}, {'temperature': float('nan')},
               {'max_tokens': 0}, {'max_tokens': 10 ** 9},
               {'timeout': -1}, {'timeout': 1.5},
               {'model': ''}, {'model': 123}, {'provider': 'nope'},
               {'provider': 123}, {'extra_params': []},
               {'enabled': 'false'}):
        base = {'provider': 'openai'}
        base.update(kw)
        with pytest.raises(ValueError):
            LLMConfig(**base)
    # extra_params 深拷贝隔离
    src = {'a': {'b': 1}}
    cfg = LLMConfig(provider='openai', extra_params=src)
    src['a']['b'] = 99
    assert cfg.extra_params['a']['b'] == 1
    with pytest.raises(ValueError):
        LLMConfig.from_dict({'provider': 'openai', 'unknown_key': 1})
    with pytest.raises(ValueError):
        LLMConfig.from_dict({'provider': 'openai', 'enabled': 'maybe'})


def test_4_llm_load_identity_mismatch():
    from core.services.llm_config_service import LLMConfigService
    svc = LLMConfigService.__new__(LLMConfigService)
    svc._configs, svc._current_provider = {}, None

    class _Mgr:
        def get_all_configs(self):
            return {'openai': {'provider': 'anthropic', 'model': 'x'}}

        def get_current_provider(self):
            return None

    svc._config_manager = _Mgr()
    assert svc._load_configs() is False
    assert svc.last_load_error and '串绑' in svc.last_load_error
    assert svc._configs == {}

    class _Mgr2:
        def get_all_configs(self):
            return {'openai': {'model': 'gpt-4'}}  # 缺provider按key补

        def get_current_provider(self):
            return 'openai'

    svc._config_manager = _Mgr2()
    assert svc._load_configs() is True
    assert list(svc._configs)[0].value == 'openai'


# ---- 5 JIT 页 ----
def test_5_jit_fake_zero():
    from gui.widgets.performance.tabs.algorithm_optimization_tab import (
        ModernAlgorithmOptimizationTab)
    from PyQt5.QtWidgets import QApplication, QWidget
    QApplication.instance() or QApplication([])
    tab = ModernAlgorithmOptimizationTab.__new__(ModernAlgorithmOptimizationTab)
    QWidget.__init__(tab)

    class _Card:
        def __init__(self):
            self.value = None

        def update_value(self, v, trend='neutral'):
            self.value = v

    names = ["活跃线程", "JIT编译次数", "编译总时间", "性能提升", "编译状态",
             "缓存命中", "优化等级", "执行效率", "JIT函数数", "JIT调用次数",
             "最常用函数", "最近使用", "AutoJIT函数数", "AutoJIT总调用",
             "AutoJIT调用", "原始调用", "AutoJIT使用率", "AutoJIT状态"]
    tab.jit_cards = {n: _Card() for n in names}
    tab.active_threads = 0
    # 'false' 裸真值不得启用;空统计不显0/空闲
    tab._update_jit_stats_with_data(
        {'active_threads': 3, 'jit_available': 'false', 'jit_stats': {}})
    assert tab.jit_cards["JIT编译次数"].value == '--'
    assert tab.jit_cards["编译状态"].value == '--'
    assert tab.jit_cards["活跃线程"].value == '3'
    # NaN/inf/9999 不直显
    tab._update_jit_stats_with_data({
        'active_threads': 'x', 'jit_available': True,
        'jit_stats': {'compile_count': 5, 'compile_time': float('inf'),
                      'performance_boost': 9999},
        'cache_stats': {'hit_rate': float('nan')},
        'optimization_level': 99, 'execution_efficiency': 150})
    assert tab.jit_cards["JIT编译次数"].value == '5'
    assert tab.jit_cards["编译状态"].value == '活跃'
    assert tab.jit_cards["编译总时间"].value == '--'
    assert tab.jit_cards["性能提升"].value == '--'
    assert tab.jit_cards["缓存命中"].value == '--'
    assert tab.jit_cards["优化等级"].value == '--'
    assert tab.jit_cards["执行效率"].value == '--'
    # 合法真零:compile_count=0 显0/空闲
    tab._update_jit_stats_with_data({
        'active_threads': 1, 'jit_available': True,
        'jit_stats': {'compile_count': 0, 'compile_time': 0.0,
                      'performance_boost': 0.0}})
    assert tab.jit_cards["JIT编译次数"].value == '0'
    assert tab.jit_cards["编译状态"].value == '空闲'


# ---- 6 多源情绪 ----
def test_6_multi_source_sentiment():
    from plugins.sentiment_data_sources.multi_source_sentiment_plugin import (
        MultiSourceSentimentPlugin)
    from plugins.sentiment_data_source_interface import SentimentData
    plugin = MultiSourceSentimentPlugin.__new__(MultiSourceSentimentPlugin)

    def _d(source, value, score=1.0, ts=None, name='情绪'):
        return SentimentData(
            indicator_name=name, value=value, status='x', change=None,
            signal='x', suggestion='x', timestamp=ts or datetime.now(),
            source=source, score=score)

    assert plugin._calculate_composite_score(
        [_d('VIX-模拟', -5, name='VIX')]) is None  # VIX负不判乐观80
    assert plugin._calculate_composite_score(
        [_d('FMP-社交', 10000)]) is None  # 量程外不钳满分
    stale = _d('FMP-社交', 90, ts=datetime(2020, 1, 1))
    assert plugin._calculate_composite_score([stale]) is None
    assert plugin.last_composite_stale == 1
    # 同源重复不双计:相同重复只计一次
    out = plugin._calculate_composite_score(
        [_d('FMP-社交', 80), _d('FMP-社交', 80), _d('新闻-财经新闻', 40)])
    assert out is not None and plugin.last_composite_dropped == 1
    # 同源冲突整组剔除
    out2 = plugin._calculate_composite_score(
        [_d('FMP-社交', 80), _d('FMP-社交', 20), _d('新闻-财经新闻', 40)])
    assert out2 == 40.0
    # 合法 VIX
    assert plugin._calculate_composite_score(
        [_d('VIX-模拟', 12, name='VIX')]) == 80.0


# ---- 7 调度回读 ----
def test_7_scheduled_task_readback(tmp_path):
    from core.services.task_scheduler import ScheduledTask, TaskScheduler
    base = {'task_id': 't1', 'name': 'n', 'task_type': 'interval',
            'task_function': 'f', 'task_data': {}, 'interval_seconds': 60,
            'status': 'pending'}
    assert ScheduledTask.from_dict(dict(base)).interval_seconds == 60
    for patch in ({'interval_seconds': -5}, {'max_executions': -1},
                  {'execution_count': -100},
                  {'next_execution_at': '2999-01-01T00:00:00'},
                  {'unknown': 1}, {'cancel_requested': 'maybe'}):
        bad = dict(base)
        bad.update(patch)
        with pytest.raises(ValueError):
            ScheduledTask.from_dict(bad)
    # 文件回读:坏记录计数披露,好记录保留
    path = tmp_path / 'tasks.json'
    path.write_text(json.dumps({'tasks': [
        base, {**base, 'task_id': 'bad', 'interval_seconds': -5}]}),
        encoding='utf-8')
    from PyQt5.QtCore import QObject
    from PyQt5.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    sched = TaskScheduler.__new__(TaskScheduler)
    QObject.__init__(sched)
    sched.storage_path = path
    sched.tasks, sched.task_timers = {}, {}
    sched._load_incomplete = False
    sched.last_load_bad_count = 0
    sched._load_tasks()
    assert set(sched.tasks) == {'t1'}
    assert sched.last_load_bad_count == 1 and sched._load_incomplete is True


# ---- 8 分布式节点 ----
def test_8_distributed_alias_caps():
    import threading
    from core.services.distributed_service import DistributedTaskScheduler
    svc = DistributedTaskScheduler.__new__(DistributedTaskScheduler)
    svc.nodes, svc._lock = {}, threading.RLock()
    svc._probe_inflight = set()
    payload = {'node_id': 'n1', 'host': '127.0.0.1', 'port': 9000,
               'status': 'unknown', 'capabilities': ['analysis'],
               'memory_total': 16 * 1024 ** 3, 'memory_total_gb': 8}
    with pytest.raises(ValueError):
        svc.register_node(payload)  # 双别名冲突拒绝
    payload['memory_total_gb'] = 16
    node = svc.register_node(payload)
    assert node.capabilities == ['analysis']
    # 空 caps 重注册保留旧能力并披露
    node2 = svc.register_node({**payload, 'capabilities': []})
    assert node2.capabilities == ['analysis']
    assert node2.capabilities_retained is True
    # 心跳双别名冲突拒绝
    assert svc.node_heartbeat(
        {'node_id': 'n1', 'memory_total': 1024 ** 3,
         'memory_total_gb': 16}) is False


# ---- 9 备份/优化回执 ----
def test_9_backup_receipt_missing_fields(monkeypatch):
    from PyQt5.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    # conftest mock 了该模块,按文件路径加载真模块真跑
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location(
        'gui.dialogs.data_management_dialog_unified_real221',
        'gui/dialogs/data_management_dialog_unified.py')
    mod = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(mod)
    messages = []

    class _Box:
        @staticmethod
        def warning(parent, title, text):
            messages.append(('warning', text))

        @staticmethod
        def information(parent, title, text):
            messages.append(('info', text))

    monkeypatch.setattr(mod, 'QMessageBox', _Box)
    dialog = mod.UnifiedDataManagementDialog.__new__(mod.UnifiedDataManagementDialog)

    class _Svc:
        def backup_now(self):
            return {'ok': 1}  # 缺 failed/missing

        def optimize_now(self):
            return {}

    class _Container:
        def is_registered(self, cls):
            return True

        def resolve(self, cls):
            return _Svc()

    import core.containers as containers
    monkeypatch.setattr(containers, 'get_service_container',
                        lambda: _Container())
    dialog._backup_database()
    dialog._optimize_database()
    assert len(messages) == 2
    assert all(kind == 'warning' and '回执不完整' in text
               for kind, text in messages)


# ---- 10 盘口别名/序列号 ----
def test_10_depth_alias_and_sequence():
    from loguru import logger
    from plugins.data_sources.crypto.binance_plugin import BinancePlugin
    p = BinancePlugin.__new__(BinancePlugin)
    p.config = {'api_endpoints': {'depth': '/depth'}}
    p.logger, p.last_error = logger, None
    now_ms = int(time.time() * 1000)
    p._request = lambda *a, **k: {
        'bids': [['100', '1']], 'asks': [['101', '1']],
        'timestamp': now_ms, 'ts': now_ms - 3600_000,  # 别名冲突
        'lastUpdateId': -3}
    out = p.get_market_depth('BTCUSDT')
    assert out['degraded'] is True and out['stale_unknown'] is True
    assert out['timestamp_status'] == 'timestamp_alias_conflict'
    assert out['last_update_id'] is None
    assert out['sequence_status'] == 'invalid_or_conflict'
    p._request = lambda *a, **k: {
        'bids': [['100', '1']], 'asks': [['101', '1']],
        'timestamp': now_ms, 'ts': now_ms, 'lastUpdateId': 42}
    ok = p.get_market_depth('BTCUSDT')
    assert ok['degraded'] is False and ok['last_update_id'] == 42

    from plugins.data_sources.crypto.coinbase_plugin import CoinbasePlugin
    c = CoinbasePlugin.__new__(CoinbasePlugin)
    c.config = {'api_endpoints': {'book': '/book/{product_id}'}}
    c.logger, c.last_error = logger, None
    iso = datetime.now().astimezone().isoformat()
    old_iso = (datetime.now() - timedelta(hours=1)).astimezone().isoformat()
    c._request = lambda *a, **k: {
        'bids': [['100', '1']], 'asks': [['101', '1']],
        'time': iso, 'timestamp': old_iso, 'sequence': 'bad'}
    out_c = c.get_market_depth('BTC-USD')
    assert out_c['degraded'] is True
    assert out_c['timestamp_status'] == 'timestamp_alias_conflict'
    assert out_c['sequence'] is None


# ---- 11 插件市场缓存披露 ----
def test_11_plugin_market_cache_disclosure(tmp_path):
    import threading
    from collections import OrderedDict
    from plugins.plugin_market import PluginMarket
    market = PluginMarket.__new__(PluginMarket)
    market.cache, market._cache_lock = OrderedDict(), threading.RLock()

    class _API:
        def __init__(self):
            self.calls = 0
            self.last_search_degraded = True
            self.last_search_dropped = 2
            self.last_search_mismatch = 1
            self.last_search_duplicates = 0
            self.last_search_excess = 0
            self.last_featured_degraded = True
            self.last_featured_dropped = 3

        def search_plugins(self, **kw):
            self.calls += 1
            return [{'name': 'p'}], 1

        def get_featured_plugins(self):
            self.calls += 1
            return [{'name': 'f'}]

    market.api = _API()
    market.search_plugins(query='x')
    assert market.last_search_degraded is True
    # 模拟 API 层披露被后续调用洗掉,缓存命中须回放
    market.api.last_search_degraded = False
    market.api.last_search_dropped = 0
    market.last_search_degraded = False
    plugins, total = market.search_plugins(query='x')
    assert market.api.calls == 1  # 真缓存命中
    assert market.last_search_degraded is True
    assert market.last_search_dropped == 2
    assert market.last_cache_hit_degraded is True
    market.get_featured_plugins()
    market.api.last_featured_degraded = False
    market.get_featured_plugins()
    assert market.last_featured_degraded is True
    assert market.last_featured_dropped == 3


# ---- 12 配置文件上限 ----
def test_12_config_file_caps(tmp_path):
    big = tmp_path / 'big.json'
    big.write_text('{"x": "' + 'a' * (1024 * 1024) + '"}', encoding='utf-8')
    from core.services.gpu_acceleration_manager import GPUAccelerationConfig
    cfg = GPUAccelerationConfig.from_file(big)
    assert cfg.enabled is False and cfg.load_degraded is True
    assert '过大' in cfg.load_error
    from core.ai.intelligent_selection.config.selector_config import (
        IntelligentSelectorConfig)
    with pytest.raises(ValueError):
        IntelligentSelectorConfig.load_from_file(str(big))
    # 合法小文件不误杀
    small = tmp_path / 'small.json'
    small.write_text('{"gpu_acceleration": {"enabled": false}}',
                     encoding='utf-8')
    cfg2 = GPUAccelerationConfig.from_file(small)
    assert cfg2.load_degraded is False


# ---- 13 融合冲突/历史副本 ----
def test_13_fusion_duplicate_conflict_and_history():
    from core.ai.intelligent_selection.fusion_engine import (
        ModelPrediction, PredictionFusionEngine)
    engine = PredictionFusionEngine()

    def _pred(model, value, score=0.8):
        return ModelPrediction(
            model_type=model, prediction_value=value, score=score,
            timestamp=datetime.now(),
            metadata={'is_real': True, 'using_fallback': False})

    # 同模型冲突:整组剔除不挑最高分,只剩另一模型
    result = engine.fuse_predictions(
        [_pred('a', 1.0, 0.9), _pred('a', 2.0, 0.5), _pred('b', 3.0)])
    assert result.contributing_models == ['b']
    assert result.metadata['excluded_reasons']['a'] == 'duplicate_conflict'
    # 历史存副本:改返回值不毒化
    result.final_prediction = 999.0
    result.individual_predictions[0].prediction_value = 999.0
    history = engine.get_fusion_history()
    assert history[-1].final_prediction != 999.0
    # 完全相同重复只计一次
    result2 = engine.fuse_predictions(
        [_pred('a', 1.0), _pred('a', 1.0), _pred('b', 3.0)])
    assert sorted(result2.contributing_models) == ['a', 'b']
    assert result2.metadata['excluded_reasons']['a'] == 'duplicate_identical'


# ---- 14 订单簿溢出/封顶 ----
def test_14_order_book_overflow_cap():
    from gui.widgets.enhanced_ui.order_book_widget import _norm_levels
    big = 1e308
    assert _norm_levels([{'price': 10.0, 'volume': big},
                         {'price': 10.0, 'volume': big}]) is None
    assert _norm_levels(
        [{'price': float(i + 1), 'volume': 1.0}
         for i in range(200000)]) is None
    ok = _norm_levels([{'price': 10.0, 'volume': 1.5},
                       {'price': 10.0, 'volume': 2.5},
                       {'price': 9.0, 'volume': 1.0}], reverse=True)
    assert ok == [{'price': 10.0, 'volume': 4.0},
                  {'price': 9.0, 'volume': 1.0}]
