# -*- coding: utf-8 -*-
"""iter208B: 别名互核/假停generation/NaN未评估/垃圾bool/身份冲突/死周期。
GUI offscreen,未真跑界面交互。"""
import os
import sys
import threading
import time
import types

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import pytest


def _app():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


# ---- 1. 价值策略别名统一+冲突互核 ----
def _value(fd_map):
    from core.services.ai_selection_integration_service import (
        AISelectionIntegrationService, StockSelectionCriteria)
    svc = AISelectionIntegrationService.__new__(AISelectionIntegrationService)
    return svc, svc._value_strategy(
        {k: {'fundamental_data': v} for k, v in fd_map.items()},
        StockSelectionCriteria(max_stocks=10))


def test_value_alias_only_scores_like_main():
    svc, (sel, scores) = _value({'600000': {'pe': 8, 'pb': 0.8}})
    assert sel == ['600000'] and scores['600000'] > 90
    assert svc.last_value_coverage['600000'] == pytest.approx(0.55)
    _, (sel2, scores2) = _value({'600000': {'pe_ratio': 8, 'pb_ratio': 0.8}})
    assert sel2 == sel and scores2['600000'] == pytest.approx(scores['600000'])


def test_value_alias_equal_and_string_numeric_ok():
    _, (sel, _) = _value({'600000': {'pe_ratio': 8, 'pe': '8.0',
                                     'pb_ratio': None, 'pb': 0.8}})
    assert sel == ['600000']


def test_value_alias_conflict_excluded_not_silent_pick():
    _, (sel, _) = _value({
        '600000': {'pe_ratio': 8, 'pe': 80, 'pb_ratio': 0.8, 'pb': 8},
        '000001': {'pe': 8, 'pb': 0.8}})
    assert sel == ['000001']
    with pytest.raises(ValueError):
        _value({'600000': {'pe_ratio': '垃圾', 'pe': 8, 'pb': 0.8}})


# ---- 4. 自适应止盈 NaN 未评估 ----
def test_adaptive_take_profit_nonfinite_none():
    from plugins.strategies.adaptive_strategy import AdaptivePandasStrategy
    a = AdaptivePandasStrategy()
    for rsi, macd in [(float('nan'), 1), (50, float('nan')),
                      (float('inf'), 1), (50, float('-inf')),
                      (True, 1), (None, 1), ('x', 1)]:
        assert a._calculate_adaptive_take_profit(rsi, macd) is None
    assert a._calculate_adaptive_take_profit(50, 1) == pytest.approx(0.06)
    assert a._calculate_adaptive_take_profit(20, -1) == pytest.approx(0.0675)


def test_adaptive_vectorized_nan_rsi_no_signal():
    import pandas as pd
    from plugins.strategies.adaptive_strategy import AdaptivePandasStrategy
    n = 30
    idx = pd.date_range('2026-01-01', periods=n)
    close = [10.0 + i * 0.1 for i in range(n)]
    data = pd.DataFrame({'close': close}, index=idx)
    ind = pd.DataFrame({
        'ma_20': [c - 1 for c in close], 'ma_50': [c - 2 for c in close],
        'macd': [-1.0] * 5 + [1.0] * (n - 5), 'macd_signal': [0.0] * n,
        'rsi_14': [float('nan')] * n, 'atr_14': [0.2] * n,
        'boll_upper': [c + 5 for c in close],
        'boll_lower': [c + 1 for c in close]}, index=idx)
    a = AdaptivePandasStrategy()
    assert a._vectorized_generate_signals(data, ind, check_mode='backtest',
                                          signal_threshold=0.45) == []
    ind2 = ind.copy(); ind2['rsi_14'] = 50.0
    sigs = a._vectorized_generate_signals(data, ind2, check_mode='backtest',
                                          signal_threshold=0.45)
    assert sigs and all(s.take_profit is not None for s in sigs)


# ---- 2. GUI 批量假停旧 worker 串批 ----
def test_batch_stop_then_restart_old_result_discarded():
    _app()
    from gui.enhanced_batch_analysis_methods import EnhancedBatchAnalysisMixin
    m = EnhancedBatchAnalysisMixin()
    class Btn:
        def __init__(s): s.en = None
        def setEnabled(s, v): s.en = v
    m.batch_start_btn, m.batch_stop_btn = Btn(), Btn()
    m.enhanced_batch_results = []
    m._batch_results_lock = threading.Lock()
    m.logs = []; m._add_batch_log = lambda msg: m.logs.append(msg)
    m._update_batch_results_statistics = lambda: None
    m.batch_tabs = types.SimpleNamespace(setCurrentIndex=lambda i: None)
    release, started = threading.Event(), threading.Event()
    def fake(stock, strategy):
        if stock['code'] == 'OLD':
            started.set(); release.wait(5)
        return {'stock_code': stock['code'], 'stock_name': 'x',
                'strategy': strategy, 'return_rate': 0.1, 'sharpe_ratio': 1,
                'max_drawdown': 0, 'win_rate': .5, 'total_trades': 1,
                'analysis_time': 't'}
    m._run_real_backtest_analysis_safe = fake
    m.enhanced_batch_analysis_config = {'stocks': [{'code': 'OLD'}],
                                        'strategies': ['s']}
    m._run_enhanced_batch_analysis(); assert started.wait(5)
    assert m.stop_enhanced_batch_analysis() is True
    assert any('停止已请求' in x for x in m.logs)
    assert not any(x.endswith('批量分析已停止') for x in m.logs)
    m.enhanced_batch_results.clear()
    m.enhanced_batch_analysis_config = {'stocks': [{'code': 'NEW'}],
                                        'strategies': ['s']}
    m._run_enhanced_batch_analysis(); time.sleep(0.5); release.set()
    time.sleep(1.0); m._drain_batch_ui_queue()
    assert [r['stock_code'] for r in m.enhanced_batch_results] == ['NEW']


# ---- 3/7. backtest 假停 + 死周期 ----
def _bt_widget():
    _app()
    from PyQt5.QtCore import QObject
    from gui.widgets.backtest_widget import ProfessionalBacktestWidget
    w = ProfessionalBacktestWidget.__new__(ProfessionalBacktestWidget)
    QObject.__init__(w)
    w._is_closing = False; w.is_monitoring = False
    w.monitoring_thread = None; w._backtest_generation = 0
    w.current_results = None; w._monitoring_data = {}
    w.alerts = []
    w.alerts_panel = types.SimpleNamespace(
        add_alert=lambda lvl, msg: w.alerts.append((lvl, msg)))
    w.progress = []
    class Btn:
        def __init__(s): s.en = None
        def setEnabled(s, v): s.en = v
    w.control_panel = types.SimpleNamespace(
        on_stop_backtest=lambda: setattr(w, 'stopped_ui', True),
        reset_progress=lambda: None,
        update_progress=lambda *a: w.progress.append(a),
        start_button=Btn(),
        status_label=types.SimpleNamespace(setText=lambda t: None))
    w.stopped_ui = False
    return w


def test_backtest_cleanup_timeout_not_reported_stopped():
    w = _bt_widget()
    class FakeThread:
        ident = 123
        def is_alive(s): return True
        def join(s, timeout=None): pass
    w.monitoring_thread = FakeThread()
    assert w._cleanup_thread_sync() is False
    assert w.stopped_ui is False
    assert w.monitoring_thread is not None  # 引用保留,禁新启动
    assert w.control_panel.start_button.en is False
    assert any('停止超时' in msg for _, msg in w.alerts)
    assert w.start_monitoring(None, {}) is False


def test_backtest_old_thread_result_discarded_after_stop(monkeypatch):
    import pandas as pd
    import gui.widgets.backtest_widget as bw
    w = _bt_widget()
    df = pd.DataFrame({'close': [1.0, 2.0, 3.0]})
    w.current_data = df
    entered, release = threading.Event(), threading.Event()
    class Engine:
        def run_backtest(self, **kw):
            entered.set(); release.wait(5)
            return {'equity_curve': [1, 2], 'total_trades': 1,
                    'total_return': 0.1}
    w._get_engine = lambda cfg: Engine()
    w._validate_backtest_results = lambda r: r
    ui_updates = []; w.request_ui_update.connect(ui_updates.append)
    monkeypatch.setattr(bw, 'QMessageBox', types.SimpleNamespace(
        question=lambda *a, **k: bw.QMessageBox.Yes if hasattr(bw.QMessageBox, 'Yes') else 1,
        Yes=1, No=0))
    # 上面 monkeypatch 后 question 返回 1 == Yes
    assert w.start_monitoring(df, {}) is True
    assert entered.wait(5)
    assert w.start_monitoring(df, {}) is False  # 旧线程活着禁启动
    assert w.stop_backtest() is True
    release.set()
    w.monitoring_thread.join(5) if w.monitoring_thread else None
    time.sleep(0.3)
    assert ui_updates == [] and w.current_results is None
    # 线程真结束后合法新跑不误杀
    w.monitoring_thread = None
    release.clear(); entered.clear()
    assert w.start_monitoring(df, {}) is True
    assert entered.wait(5); release.set()
    from PyQt5.QtWidgets import QApplication
    for _ in range(50):
        QApplication.processEvents()
        if ui_updates: break
        time.sleep(0.1)
    assert ui_updates and w.current_results is not None
    # 等异步清理 QThread 真结束,防退出时 Destroyed while running
    for _ in range(50):
        QApplication.processEvents()
        ct = getattr(w, '_cleanup_thread', None)
        if ct is None or not ct.isRunning():
            break
        time.sleep(0.1)


def test_backtest_dead_periods_explicit_reject():
    import pandas as pd
    w = _bt_widget()
    w.stock_data_cache = {}; w.cache_lock = threading.Lock()
    w.cache_max_size = 10
    for per in ('1m', '3m', '6m', '1y', '2y', '5y', '2w'):
        with pytest.raises(ValueError, match='语义待主人确认'):
            w._get_stock_data('600000', per)
        assert w._get_benchmark_data('沪深300', '600000', per) is None
    # 默认 period=1y 明确未启动,不进取数
    w._get_stock_data = lambda *a, **k: (_ for _ in ()).throw(AssertionError)
    w.start_backtest({'stock_code': '600000'})
    assert w.progress and w.progress[-1][1] == '回测未启动'
    assert '1y' in w.progress[-1][2]
    # 合法日线不误杀
    w2 = _bt_widget(); w2.stock_data_cache = {}
    w2.cache_lock = threading.Lock(); w2.cache_max_size = 10
    df = pd.DataFrame({'close': [1.0, 2.0]})
    w2._get_stock_service = lambda: types.SimpleNamespace(
        get_kdata=lambda code, period, count: df.copy())
    out = w2._get_stock_data('600000', '日线')
    assert len(out) == 2


# ---- 5. trend_tab 垃圾 bool 默认 True ----
def test_trend_config_bool_garbage_and_missing_false():
    _app()
    from gui.widgets.analysis_tabs.trend_tab import TrendAnalysisTab
    t = TrendAnalysisTab.__new__(TrendAnalysisTab)
    for garbage in ('yes', 2, None, float('nan'), [], 'on'):
        assert t._config_bool({'auto_update': garbage}, 'auto_update') is False
    assert 'auto_update' in t._bool_config_errors
    assert t._config_bool({}, 'auto_update') is False
    assert t._config_bool({'auto_update': True}, 'auto_update') is True
    assert t._config_bool({'auto_update': 'true'}, 'auto_update') is True
    assert t._config_bool({'auto_update': 1}, 'auto_update') is True
    assert t._config_bool({'auto_update': 'false'}, 'auto_update') is False
    # loader 默认统一 False(auto_update 不再翻转 True)
    t._database_service = None
    assert t._load_advanced_options_from_db() == {
        'enable_prediction': False, 'enable_alerts': False,
        'auto_update': False}
    assert t._load_alert_settings_from_db_safe()['trend_reversal'] is False
    # 垃圾开关不生成预警,合法 True 生成
    t.trend_alert = types.SimpleNamespace(emit=lambda *a: None)
    t.trend_reversal_detected = types.SimpleNamespace(emit=lambda *a: None)
    trend = [{'confidence': 90, 'strength': 80, 'direction': '上升',
              'type': 'x', 'recommendation': '反转'}]
    t.alert_settings = {'high_confidence': 'yes', 'trend_reversal': 2}
    assert t._generate_trend_alerts(trend) == []
    t.alert_settings = {'high_confidence': True, 'trend_reversal': True}
    assert len(t._generate_trend_alerts(trend)) == 2


# ---- 6. trading_widget 身份别名/入参/safe_float ----
def _trading():
    _app()
    from PyQt5.QtWidgets import QWidget
    if 'gui.widgets.trading_widget' not in sys.modules:
        stub = types.ModuleType('PyQt5.QtWebEngineWidgets')
        stub.QWebEngineView = QWidget
        sys.modules.setdefault('PyQt5.QtWebEngineWidgets', stub)
    from gui.widgets.trading_widget import TradingWidget
    import pandas as pd
    t = TradingWidget.__new__(TradingWidget)
    t.set_status_message = lambda *a, **k: None
    df = pd.DataFrame({'close': [float(i) for i in range(1, 80)]})
    t._kdata_cache = {'000001_D_None_None_': (df, time.time())}
    return t


def test_trading_identity_conflict_and_no_code_rejected_no_mutation():
    t = _trading()
    p = {'stock': {'name': '平安银行', 'code': '000001', 'stock': '600000'}}
    r = t._execute_analysis('RSI策略', p)
    assert r['error'] and '冲突' in r['error'] and r['signals'] is None
    assert p == {'stock': {'name': '平安银行', 'code': '000001',
                           'stock': '600000'}}  # 入参未改
    p2 = {'stock': {'name': '平安银行'}}
    r2 = t._execute_analysis('RSI策略', p2)
    assert r2['error'] and '缺失' in r2['error']
    assert p2 == {'stock': {'name': '平安银行'}}
    # 合法等价别名不误杀
    p3 = {'stock': {'code': '000001', 'stock': '000001.SZ'}}
    r3 = t._execute_analysis('RSI策略', p3)
    assert r3['error'] is None and r3['signals'] is not None
    assert p3 == {'stock': {'code': '000001', 'stock': '000001.SZ'}}


def test_trading_safe_float_nan_inf_bool_rejected():
    t = _trading()
    for bad in (float('nan'), float('inf'), float('-inf'), True, '垃圾'):
        r = t._execute_analysis('RSI策略',
                                {'stock': '000001', '超买阈值': bad})
        assert r['error'], bad
    r = t._execute_analysis('RSI策略',
                            {'stock': '000001', '超买阈值': '70',
                             '超卖阈值': 30})
    assert r['error'] is None and r['signals'] is not None
