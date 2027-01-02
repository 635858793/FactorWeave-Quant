"""iter216 B路16项回归:面板串号/陈旧警报/同源冒充/回读校验/错票/
清旧/严格JSON/配置填充/流动性披露/未来网格/limit/finally/类型/tz/NaN排名。"""
import asyncio
import math
import os
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')


@pytest.fixture(scope='session')
def qapp():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _panel():
    def mk(sym, lo, hi, n=30):
        c = np.linspace(lo, hi, n)
        return pd.DataFrame({'symbol': sym,
                             'date': pd.date_range('2026-01-01', periods=n),
                             'open': c, 'high': c + 1, 'low': c - 1,
                             'close': c, 'volume': 100.0})
    return mk('A', 10, 20), mk('B', 100, 90)


# 1 basic_indicators 面板不串号
def test_01_panel_no_cross_symbol():
    from features.basic_indicators import add_basic_indicators
    a, b = _panel()
    out = add_basic_indicators(pd.concat([a, b], ignore_index=True))
    assert out['symbol'].tolist() == ['A'] * 30 + ['B'] * 30
    ma5 = out.groupby('symbol')['MA5'].apply(lambda s: s.iloc[4])
    assert ma5['A'] < 20 and ma5['B'] > 90
    # B 首行 roc 不得用 A 尾价算
    assert out[out.symbol == 'B']['roc_5'].iloc[:5].isna().all()
    # 身份缺失拒绝,不被上一票填充
    b2 = b.copy(); b2.loc[0, 'symbol'] = None
    with pytest.raises(ValueError):
        add_basic_indicators(pd.concat([a, b2], ignore_index=True))
    # 合法单票不误杀
    single = add_basic_indicators(a.drop(columns=['symbol']))
    assert 'MA5' in single.columns and len(single) == 30


# 2 signal_aggregator 特殊组合陈旧
def test_02_special_combo_stale_not_now(qapp):
    from gui.widgets.signal_aggregator import (
        SignalAggregator, TradingSignal, SignalSourceType, SignalStrength)
    agg = SignalAggregator()
    old = datetime.now() - timedelta(days=3)
    def sig(stype, direction, msg, ts):
        return TradingSignal(signal_id=msg, signal_type=stype,
                             direction=direction,
                             strength=SignalStrength.STRONG, score=0.9,
                             message=msg, details={}, timestamp=ts,
                             source_data={}, symbol='600000')
    alerts = agg._generate_aggregated_alerts([
        sig(SignalSourceType.TECHNICAL, 'sell', 'RSI超买', old),
        sig(SignalSourceType.SENTIMENT, 'sell', '极度贪婪', old)])
    combo = [x for x in alerts if 'combo' in x.alert_id]
    assert combo and combo[0].timestamp == old
    assert combo[0].stale is True and combo[0].degraded is True
    assert combo[0].stale_reason
    # 新鲜信号不误标
    now = datetime.now()
    alerts2 = agg._generate_aggregated_alerts([
        sig(SignalSourceType.TECHNICAL, 'sell', 'RSI超买', now),
        sig(SignalSourceType.SENTIMENT, 'sell', '极度贪婪', now)])
    combo2 = [x for x in alerts2 if 'combo' in x.alert_id]
    assert combo2 and combo2[0].stale is False
    assert abs((combo2[0].timestamp - now).total_seconds()) < 5


# 3 fund_flow 分源+别名冲突
def test_03_fund_flow_source_and_alias(qapp):
    import sys, types
    if 'PyQt5.QtChart' not in sys.modules:
        _stub = types.ModuleType('PyQt5.QtChart')
        for _n in ('QChart', 'QChartView', 'QLineSeries', 'QBarSeries',
                   'QBarSet'):
            setattr(_stub, _n, type(_n, (), {}))
        sys.modules['PyQt5.QtChart'] = _stub
    from components.fund_flow import FlowDataCalculationWorker
    w = FlowDataCalculationWorker.__new__(FlowDataCalculationWorker)
    df = pd.DataFrame({'sector_name': ['银行', '医药'],
                       'main_net_inflow': [10.0, 5.0]})
    assert w._convert_ranking_to_flow_result('industry', df) is not None
    # 概念无类型证据不得同源冒充
    assert w._convert_ranking_to_flow_result('concept', df) is None
    typed = df.assign(flow_type=['concept', 'industry'])
    out = w._convert_ranking_to_flow_result('concept', typed)
    assert out['table_data']['concepts'] == ['银行']
    # 别名列冲突整批拒绝
    conflict = pd.DataFrame({'sector_name': ['银行'], 'name': ['医药'],
                             'main_net_inflow': [10.0]})
    assert w._convert_ranking_to_flow_result('industry', conflict) is None
    conflict2 = pd.DataFrame({'sector_name': ['银行'],
                              'main_net_inflow': [10.0], '净流入': [999.0]})
    assert w._convert_ranking_to_flow_result('industry', conflict2) is None
    # 别名一致不误杀
    ok = pd.DataFrame({'sector_name': ['银行'], 'name': ['银行'],
                       'main_net_inflow': [10.0], '净流入': [10.0]})
    assert w._convert_ranking_to_flow_result('industry', ok) is not None


# 4 macro DB回读校验
def test_04_macro_db_read_validation():
    from core.services.macro_economic_data_manager import (
        MacroEconomicDataManager, EconomicIndicatorType)
    mgr = object.__new__(MacroEconomicDataManager)
    rows = pd.DataFrame([
        ('gdp', 'CN', 5.0, '2026-01', 'monthly', '%', 's', None, False, 0,
         False, False, 0.9, None, None),
        ('gdp', 'CN', float('nan'), '2026-02', 'monthly', '%', 's', None,
         False, 0, False, False, 0.9, None, None),
        ('gdp', 'CN', 6.0, '2026-03', 'monthly', '%', 's', None, False, 0,
         False, False, 1.5, None, None),
        ('gdp', 'CN', float('inf'), '2026-04', 'monthly', '%', 's', None,
         False, 0, False, False, None, None, None),
    ])
    mgr.duckdb_manager = type('D', (), {'query': lambda s, q, p=None: rows})()
    out = asyncio.run(mgr._query_indicators_from_db(
        EconomicIndicatorType.GDP, 'CN',
        datetime(2026, 1, 1), datetime(2026, 12, 31)))
    assert [x.value for x in out] == [5.0]
    assert mgr.last_query_dropped == 3


# 5 sentiment selector 错票/NaN/top_n
def test_05_momentum_identity_nan_topn(qapp, monkeypatch):
    import core.real_data_provider as rdp
    from components.sentiment_stock_selector import SentimentStockSelectorDialog
    dlg = SentimentStockSelectorDialog.__new__(SentimentStockSelectorDialog)
    pool = pd.DataFrame({'code': ['600000', '000001', '300001'],
                         'name': ['浦发', '平安', '特锐德']})
    def kdata(code, count=30):
        if code == '600000':  # 错票:返回别票数据
            return pd.DataFrame({'code': '000001', 'name': '平安',
                                 'close': np.linspace(10, 20, 15)})
        if code == '000001':  # NaN 动量
            c = np.linspace(10, 11, 15); c[-1] = np.nan
            return pd.DataFrame({'code': code, 'name': '平安', 'close': c})
        return pd.DataFrame({'code': code, 'name': '特锐德',
                             'close': np.linspace(10, 12, 15)})
    monkeypatch.setattr(rdp, 'get_real_data_provider',
                        lambda: type('P', (), {'get_real_kdata':
                                               staticmethod(kdata)})())
    out = dlg._select_by_real_momentum(pool, '', top_n=3)
    assert out == ['300001 特锐德']
    assert dlg.last_momentum_dropped == 2
    with pytest.raises(ValueError):
        dlg._select_by_real_momentum(pool, '', top_n=-1)
    with pytest.raises(ValueError):
        dlg._select_by_real_momentum(pool, '', top_n=0)


# 6 smart recommendation 加载失败/空清旧
def test_06_smart_load_clears_stale():
    from core.services.smart_recommendation_engine import SmartRecommendationEngine
    eng = object.__new__(SmartRecommendationEngine)
    eng.interactions = ['old']; eng.content_items = {'a': 1}
    eng.user_profiles = {'u': 1}; eng.recommendation_cache = {'k': [1]}
    eng._model_trained = True; eng._data_version = 0
    assert eng.load_interactions_from_database(db_manager=None) == 0
    assert eng.interactions == [] and eng._model_trained is False
    assert eng.last_load_degraded is True and eng.last_load_partial is True
    assert eng.recommendation_cache == {}
    empty = type('DB', (), {'execute_query': lambda s, q: []})()
    eng.content_items = {'a': 1}; eng._model_trained = True
    assert eng.load_content_items_from_database(db_manager=empty) == 0
    assert eng.content_items == {} and eng._model_trained is False
    boom = type('DB', (), {'execute_query': lambda s, q: (_ for _ in ()).throw(RuntimeError('x'))})()
    eng.user_profiles = {'u': 1}; eng._model_trained = True
    assert eng.load_user_profiles_from_database(db_manager=boom) == 0
    assert eng.user_profiles == {} and eng._model_trained is False


# 7 http cap 严格JSON+cap校验
def test_07_http_cap_strict():
    from plugins.http_response_cap import response_json_capped, read_capped_bytes
    class Resp:
        encoding = 'utf-8'
        def __init__(self, raw): self._raw = raw
        def iter_content(self, chunk_size=65536): yield self._raw
        def close(self): pass
    assert response_json_capped(Resp(b'{"a": 1}')) == {'a': 1}
    with pytest.raises(ValueError):
        response_json_capped(Resp(b'{"a": 1, "a": 2}'))
    with pytest.raises(ValueError):
        response_json_capped(Resp(b'{"a": NaN}'))
    with pytest.raises(ValueError):
        response_json_capped(Resp(b'{"a": 1e999}'))
    for bad_cap in (float('inf'), float('nan'), -1, 0, True, 1.5):
        with pytest.raises(ValueError):
            read_capped_bytes(Resp(b'x'), cap=bad_cap)


# 8 backtest manager DB回读严格JSON坏行跳过
def test_08_backtest_db_strict_skip():
    from core.services.backtest_result_manager import BacktestResultManager
    mgr = object.__new__(BacktestResultManager)
    mgr.degraded = False; mgr.last_query_error = None
    mgr.last_query_dropped = 0
    cols = ['stock_code', 'stock_name', 'strategy_name', 'backtest_time',
            'backtest_results', 'trades', 'duration', 'is_professional']
    good = ('600000', '浦发', 's1', 1700000000.0,
            '{"total_return": 0.1}', '[]', 1.0, False)
    dup = ('000001', '平安', 's1', 1700000000.0,
           '{"total_return": 0.1, "total_return": 9.9}', '[]', 1.0, False)
    nan_row = ('300001', '特', 's1', 1700000000.0,
               '{"total_return": NaN}', '[]', 1.0, False)
    calls = {'n': 0}
    def fake_sql(sql, params=None):
        calls['n'] += 1
        if 'COUNT' in sql:
            return ['c'], [(3,)]
        return cols, [good, dup, nan_row]
    mgr._execute_sql = fake_sql
    results, total = mgr._get_filtered_from_db(
        None, None, None, None, None, None, None, None, 1, 10)
    assert [r.stock_code for r in results] == ['600000']
    assert mgr.last_query_dropped == 2 and total == 1
    assert mgr.degraded is True


# 9 adaptive pool 配置填充
def test_09_adaptive_pool_fill(qapp, monkeypatch):
    import gui.widgets.adaptive_pool_config_widget_v2 as ap_mod
    monkeypatch.setattr(ap_mod.QMessageBox, 'warning',
                        staticmethod(lambda *a, **k: None))
    w = ap_mod.AdaptivePoolConfigWidget()
    before = w.min_pool_spin.value()
    errors = w._apply_pool_config(
        {'enabled': True, 'min_pool_size': float('nan'),
         'max_pool_size': 999999, 'scale_up_usage_threshold': 'bad'})
    assert 'min_pool_size' in errors and 'max_pool_size' in errors
    assert w.min_pool_spin.value() == before  # 坏值不覆盖/不钳制
    assert w.save_button.isEnabled() is False
    w._save_config()  # 禁保存:不抛错不落盘(直接返回)
    errors2 = w._apply_pool_config(
        {'enabled': True, 'min_pool_size': 5, 'max_pool_size': 60,
         'scale_up_usage_threshold': 0.9, 'scale_down_usage_threshold': 0.2,
         'scale_up_overflow_threshold': 0.5, 'scale_up_factor': 1.5,
         'scale_down_factor': 0.8, 'metrics_window_seconds': 60,
         'cooldown_seconds': 60, 'collection_interval': 10})
    assert errors2 == [] and w.min_pool_spin.value() == 5
    assert w.scale_up_threshold_spin.value() == 90
    assert w.save_button.isEnabled() is True


# 10 liquidity 披露/覆盖不足
def test_10_liquidity_disclosure():
    from evaluation.risk_evaluation import RiskEvaluator, RiskLevel
    ev = RiskEvaluator.__new__(RiskEvaluator)
    ev.risk_thresholds = ev._load_risk_thresholds()
    # 覆盖不足未评估,不报LOW
    bad = pd.Series([100.0] * 4 + [np.nan] * 6)
    assert ev.evaluate_liquidity_risk(bad) == {}
    assert ev.last_liquidity_dropped == 6
    assert ev.last_liquidity_coverage == pytest.approx(0.4)
    # 部分剔除:披露+不落LOW
    mixed = pd.Series([100.0] * 17 + [np.nan] * 3)
    m = ev.evaluate_liquidity_risk(mixed)
    assert m and all(x.level != RiskLevel.LOW for x in m.values())
    assert any('剔除坏样本3/20' in x.description for x in m.values())
    # 全好不误杀
    good = pd.Series([100.0] * 20)
    m2 = ev.evaluate_liquidity_risk(good)
    assert m2['liquidity_ratio'].level == RiskLevel.LOW


# 11 align lag 不推未来
def test_11_align_lag_no_future():
    from data.data_loader import align_and_process_data
    today = pd.Timestamp.now().normalize()
    idx = pd.date_range(today - pd.Timedelta(days=10), periods=5, freq='D')
    df = pd.DataFrame({'value': [1.0, 2, 3, 4, 5]}, index=idx)
    out = align_and_process_data(df, availability_lag_days=30)
    assert out is not None
    assert len(out) == 0 or out.index.max() <= today
    assert out.attrs.get('future_lag_rows_dropped', 0) >= 1
    # 历史数据 lag 后仍在过去:正常对齐不误杀
    idx2 = pd.date_range('2025-01-01', periods=5, freq='D')
    out2 = align_and_process_data(
        pd.DataFrame({'value': [1.0, 2, 3, 4, 5]}, index=idx2),
        availability_lag_days=30)
    assert out2.index.min() == pd.Timestamp('2025-01-31')
    assert out2['value'].iloc[0] == 1.0


# 12 database_schema limit/is_active
def test_12_db_schema_limit_active(tmp_path, monkeypatch):
    from optimization.database_schema import OptimizationDatabaseManager
    mgr = object.__new__(OptimizationDatabaseManager)
    mgr.db_path = str(tmp_path / 'opt.sqlite')
    mgr.init_tables()
    mgr.save_algorithm_version(1, 'p', 'code', {'a': 1})
    for bad in (-1, 0, True, 1.5, '10'):
        with pytest.raises(ValueError):
            mgr.get_algorithm_versions('p', limit=bad)
        with pytest.raises(ValueError):
            mgr.get_performance_history('p', limit=bad)
    assert len(mgr.get_algorithm_versions('p', limit=10 ** 9)) == 1  # 封顶不全表报错
    # is_active='false' 文本不假启用
    from core.database.unified_sqlite_access import UnifiedSQLiteAccess
    db = UnifiedSQLiteAccess.get_instance(mgr.db_path)
    with db.get_connection() as conn:
        conn.execute("UPDATE algorithm_versions SET is_active='false'")
        conn.commit()
    assert mgr.get_algorithm_versions('p')[0]['is_active'] is False
    assert mgr.get_optimization_statistics()['active_versions'] == 0
    with pytest.raises(ValueError):
        mgr.cleanup_old_versions('p', keep_count=-1)


# 13 stock_screener finally守卫+取消partial
def test_13_screener_finally_cancel(qapp, monkeypatch):
    import components.stock_screener as ss_mod
    from components.stock_screener import StockScreenerWidget
    monkeypatch.setattr(ss_mod.QMessageBox, 'warning',
                        staticmethod(lambda *a, **k: None))
    w = StockScreenerWidget.__new__(StockScreenerWidget)
    w.conditions = []
    # 无条件早返回:finally 不得因 progress 未定义崩
    StockScreenerWidget.screen_stocks(w)
    assert w.last_screening_partial is False
    # 取消路径标 partial
    import core.utils.data_standardizer as ds_mod
    class FakeProgress:
        def __init__(self, *a): pass
        def setWindowModality(self, *a): pass
        def setWindowTitle(self, *a): pass
        def setAutoClose(self, *a): pass
        def setAutoReset(self, *a): pass
        def setMaximum(self, *a): pass
        def wasCanceled(self): return True
        def setValue(self, *a): pass
        def setLabelText(self, *a): pass
        def close(self): pass
    monkeypatch.setattr('components.stock_screener.QProgressDialog', FakeProgress)
    monkeypatch.setattr(ds_mod.DataStandardizer, 'get_stock_list',
                        lambda s: [{'code': '600000', 'name': '浦发'}],
                        raising=False)
    w.conditions = [{'type': '技术指标', 'params': {}}]
    captured = {}
    w.update_result_table = lambda results: captured.update(r=results)
    StockScreenerWidget.screen_stocks(w)
    assert w.last_screening_cancelled is True
    assert w.last_screening_partial is True


# 14 news active_sources list[str]
def test_14_active_sources_type():
    from plugins.sentiment_data_sources.news_sentiment_plugin import (
        NewsSentimentPlugin)
    with pytest.raises(ValueError):
        NewsSentimentPlugin._validate_active_sources('财经新闻')
    with pytest.raises(ValueError):
        NewsSentimentPlugin._validate_active_sources(['财经新闻', 3])
    assert NewsSentimentPlugin._validate_active_sources(
        ['财经新闻']) == ['财经新闻']
    plugin = object.__new__(NewsSentimentPlugin)
    plugin._config = {'active_sources': '财经新闻',
                      'enable_trend_analysis': False}
    with pytest.raises(ValueError):
        plugin.get_available_indicators()
    ok, _ = NewsSentimentPlugin.validate_config(
        plugin, {'active_sources': '财经新闻'})
    assert ok is False


# 15 base sentiment tz-aware
def test_15_validate_quality_tz():
    from plugins.sentiment_data_sources.news_sentiment_plugin import (
        NewsSentimentPlugin)
    from plugins.sentiment_data_source_interface import SentimentData
    plugin = object.__new__(NewsSentimentPlugin)
    def mk(ts):
        return SentimentData(indicator_name='x', value=50.0, status='中性',
                             change=0.0, signal='hold', suggestion='',
                             timestamp=ts, source='t', score=0.8)
    aware = mk(datetime.now(timezone.utc))
    naive = mk(datetime.now())
    score = plugin.validate_data_quality([aware, naive])
    assert 0 < score <= 1 and math.isfinite(score)
    # 未知时间戳类型标未知不崩
    weird = mk(datetime.now()); weird.timestamp = '2026-01-01'
    score2 = plugin.validate_data_quality([weird])
    assert math.isfinite(score2)
    assert plugin.last_quality_unknown_ts == 1


# 16 feature importance NaN
def test_16_feature_importance_nan():
    import importlib.util, pathlib
    _spec = importlib.util.spec_from_file_location(
        'model_evaluation_216b',
        pathlib.Path(__file__).parent.parent / 'models' / 'model_evaluation.py')
    _mod = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(_mod)
    analyze_feature_importance = _mod.analyze_feature_importance
    class M:
        feature_importances_ = np.array([0.5, np.nan, 0.3])
    with pytest.raises(ValueError):
        analyze_feature_importance(M(), ['a', 'b', 'c'])
    class M2:
        feature_importances_ = np.array([0.5, float('inf'), 0.3])
    with pytest.raises(ValueError):
        analyze_feature_importance(M2(), ['a', 'b', 'c'])
    class M3:
        feature_importances_ = np.array([0.5, 0.2, 0.3])
    out = analyze_feature_importance(M3(), ['a', 'b', 'c'])
    assert out.iloc[0]['feature'] == 'a'
