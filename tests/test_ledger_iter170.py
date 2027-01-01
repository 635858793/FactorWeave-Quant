# iter170 行为级回归：假投递/假提交/身份冲突/容量/配置假应用/GUI假零
import math
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest


def test_receipt_dead_handler_not_delivered():
    from core.bool_parsing import receipt_delivered
    assert receipt_delivered({'published': True, 'handlers': 1, 'handled': 0,
                              'async_pending': 0, 'errors': 0}) is False
    assert receipt_delivered({'published': True, 'handlers': 1, 'handled': 0,
                              'async_pending': '1', 'errors': 0}) is False
    assert receipt_delivered({'published': True, 'handlers': 1, 'handled': 1,
                              'async_pending': 0, 'errors': 0}) is True
    assert receipt_delivered({'published': True, 'handlers': 0, 'handled': 0,
                              'async_pending': 1, 'errors': 0}) is True


def test_execution_boundary_simulated_string_and_pseudo_id():
    from core.execution_boundary import ExecutionStatus, receipt_for_result
    order = SimpleNamespace(stock_code='600000.SH', order_type=SimpleNamespace(value='buy'),
                            order_quantity=100, order_price=10.0, strategy_id='s',
                            client_order_id='c1', metadata={})
    def result(**kw):
        base = dict(status=SimpleNamespace(value='SUCCESS'), exchange_order_id='123456',
                    simulated=False, details={}, message='')
        base.update(kw); return SimpleNamespace(**base)
    assert receipt_for_result(order, result(simulated='true')).status is ExecutionStatus.SIMULATED
    assert receipt_for_result(order, result(details={'simulated': 'true'})).status is ExecutionStatus.SIMULATED
    assert receipt_for_result(order, result(exchange_order_id='mock-123')).status is ExecutionStatus.SIMULATED
    assert receipt_for_result(order, result(exchange_order_id='-5')).status is ExecutionStatus.NOT_SUBMITTED
    assert receipt_for_result(order, result(exchange_order_id='none')).status is ExecutionStatus.NOT_SUBMITTED
    ok = receipt_for_result(order, result())
    assert ok.status is ExecutionStatus.SUBMITTED and ok.exchange_order_id == '123456'


def test_identity_single_conflict_and_nan_row():
    from core.symbol_identity import identity_conflict, validate_identity_columns
    assert identity_conflict(['SH600000']) is False
    assert identity_conflict(['600000.SZ']) is True
    assert identity_conflict(['SH600000.SZ']) is True
    assert identity_conflict(['600000.SH', '600000.SH']) is False
    with pytest.raises(ValueError):
        validate_identity_columns(pd.DataFrame({'symbol': ['600000.SH', None]}))
    validate_identity_columns(pd.DataFrame({'symbol': ['600000.SH', '600000.SH']}))


def test_unified_enforce_risk_limits_strict_bool():
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    assert UnifiedBacktestEngine(enforce_risk_limits='false')._enforce_risk_limits is False
    assert UnifiedBacktestEngine(enforce_risk_limits='true')._enforce_risk_limits is True
    with pytest.raises((ValueError, TypeError)):
        UnifiedBacktestEngine(enforce_risk_limits='yes')


def test_portfolio_prefix_suffix_identity_conflict():
    from backtest.unified_backtest_engine import PortfolioBacktestEngine
    idx = pd.date_range('2026-01-01', periods=3, freq='D')
    df = pd.DataFrame({'symbol': ['600000.SZ'] * 3, 'open': [10., 10., 10.],
                       'close': [10., 10., 10.], 'volume': [1000.] * 3}, index=idx)
    with pytest.raises(ValueError):
        PortfolioBacktestEngine().run_portfolio_backtest({'SH600000': df}, {'SH600000': 1.0})


def test_fill_probability_failed_in_denominator():
    from core.trading.order_analyzer import OrderAnalyzer, OrderStatus
    analyzer = object.__new__(OrderAnalyzer)
    def order(status):
        return SimpleNamespace(stock_code='600000.SH', order_type=SimpleNamespace(value='buy'),
                               asset_type=SimpleNamespace(value='stock'), order_status=status,
                               fill_ratio=1.0 if status is OrderStatus.FILLED else 0.0)
    analyzer._query_orders_paged = lambda *a, **k: [order(OrderStatus.FILLED)] + [order(OrderStatus.FAILED)] * 9
    out = analyzer.predict_order_fill_probability(
        {'stock_code': '600000.SH', 'order_type': 'buy', 'asset_type': 'stock'})
    assert out['probability'] == pytest.approx(0.1)
    assert out['calibrated'] is False


def test_random_params_range_cap_and_deepcopy():
    from backtest.strategy_optimizer import StrategyParameterOptimizer
    opt = StrategyParameterOptimizer()
    with pytest.raises(ValueError):
        opt._generate_random_params({'x': {'values': range(2_000_000)}}, 2)
    nested = {'x': {'values': [{'a': [1]}, {'a': [2]}, {'a': [3]}]},
              'y': {'values': list(range(20))}}
    out = opt._generate_random_params(nested, 3)
    assert len(out) == 3
    out[0]['x']['a'].append(99)
    assert all(99 not in v['a'] for v in nested['x']['values'])


def test_panel_notes_not_degraded():
    from backtest.panel_engine import run_panel_backtest
    n = 5
    open_p = np.full((n, 1), 10.0); close_p = np.full((n, 1), 10.0)
    signals = np.zeros((n, 1)); signals[0, 0] = 1
    dates = pd.date_range('2026-01-01', periods=n, freq='D')
    result = run_panel_backtest(['600000.SH'], open_p, close_p, signals, dates=dates)
    perf = result.performance(100000)
    assert any('pending_semantics' in note for note in perf['notes'])
    assert not any('pending_semantics' in w for w in perf['warnings'])
    assert perf['degraded'] is False


def test_risk_metrics_drawdown_and_beta_alignment():
    from core.risk_metrics import beta_alpha, drawdown_series
    with pytest.raises(ValueError):
        drawdown_series([0.1, -1.5])
    assert drawdown_series([0.1, -0.1]).shape == (2,)
    r = pd.Series([0.01, 0.02], index=[1, 2])
    b = pd.Series([0.01, 0.02], index=[2, 3])
    with pytest.raises(ValueError):
        beta_alpha(r, b)
    with pytest.raises(ValueError):
        beta_alpha([0.01, float('nan')], [0.01, 0.02])


def test_idempotency_key_normalization():
    from core.quant_rules import IdempotencyRegistry
    a = IdempotencyRegistry.derive_key('acc', '600000.SH', 'BUY', 100, 10, 'n1')
    b = IdempotencyRegistry.derive_key('acc', 'SH600000', 'buy', 100.0, 10.0, 'n1')
    assert a == b
    with pytest.raises(ValueError):
        IdempotencyRegistry.derive_key('acc', '600000.SH', 'buy', True, 10, 'n1')


def test_cache_freshness_skew_fail_closed():
    from core.cache_freshness import is_fresh_age
    assert is_fresh_age(-100, 60, skew_seconds=float('nan')) is False
    assert is_fresh_age(-100, 60, skew_seconds=-1) is False
    assert is_fresh_age(-5, 60, skew_seconds=10) is True
    assert is_fresh_age(-100, 60, skew_seconds=10) is False


def test_benchmarks_degraded_markers():
    from datetime import datetime, timedelta
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    bench = ExecutionBenchmarks()
    now = datetime.now()
    assert bench.calculate_vwap(pd.DataFrame(), now, now + timedelta(hours=1)) is None
    assert bench.last_vwap_degraded == 'empty_data'
    df = pd.DataFrame({'close': [10.0], 'volume': [100.0]})
    assert bench.calculate_vwap(df, now, now + timedelta(hours=1), expected_bars='false') is None
    assert bench.last_vwap_degraded == 'invalid_expected_bars'


def test_money_manager_canonical_aggregation():
    from core.money_manager import EnhancedMoneyManager
    mm = EnhancedMoneyManager()
    mm.update_portfolio_state(equity=100000, positions={'600000.SH': 10000, 'SH600000': 5000},
                    risk_budget_used=0)
    assert mm.position_count == 1
    assert list(mm.positions.values()) == [15000]


def test_risk_manager_backend_error_not_fake_healthy(monkeypatch):
    import core.risk_manager as rm
    monkeypatch.setattr(rm.config_manager, 'get',
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError('backend down')))
    manager = rm.RiskManager()
    assert manager.initialize() is False
    assert manager.initialized is False


def test_model_explainer_permutation_and_fallback_metadata():
    from core.services.model_explainer import ModelExplainer
    from sklearn.ensemble import RandomForestRegressor
    X = pd.DataFrame({'a': [0., 1., 2., 3., 4., 5.], 'b': [1., 1., 2., 2., 3., 3.]})
    y = np.array([0., 1., 2., 3., 4., 5.])
    model = RandomForestRegressor(n_estimators=5, random_state=0).fit(X, y)
    explainer = ModelExplainer(model, ['a', 'b'])
    result = explainer.explain_with_permutation(X, y)
    assert result.method == 'permutation'
    assert len(result.feature_explanations) == 2
    fallback = explainer._fallback(X, 'shap', 'shap_unavailable')
    assert fallback.metadata['requested_method'] == 'shap'
    assert fallback.metadata['status'] == 'degraded'


def test_system_optimizer_config_strict_bool():
    from core.services.system_optimizer import OptimizationConfig
    assert OptimizationConfig(clean_logs='false').clean_logs is False
    with pytest.raises(ValueError):
        OptimizationConfig(clean_logs='yes')
    with pytest.raises(ValueError):
        OptimizationConfig(level='bogus')


def test_enhanced_query_strict_and_filters_copy():
    from core.services.enhanced_data_manager import EnhancedStandardQuery
    from core.tet_data_pipeline import AssetType, DataType
    filters = {'x': [1]}
    q = EnhancedStandardQuery(symbol='600000.SH', asset_type=AssetType.STOCK_A,
                              data_type=DataType.HISTORICAL_KLINE, enable_cache='false', filters=filters)
    assert q.enable_cache is False
    filters['x'].append(2)
    assert q.filters == {'x': [1]}
    with pytest.raises(ValueError):
        EnhancedStandardQuery(symbol='600000.SH', asset_type=AssetType.STOCK_A,
                              data_type=DataType.HISTORICAL_KLINE, data_quality_threshold=2)
    with pytest.raises(ValueError):
        EnhancedStandardQuery(symbol='600000.SH', asset_type=AssetType.STOCK_A,
                              data_type=DataType.HISTORICAL_KLINE, limit=0)


def test_enhanced_quality_bad_row_cap_and_bad_date():
    from core.services.enhanced_data_manager import DataQualityMonitor
    monitor = object.__new__(DataQualityMonitor)
    df = pd.DataFrame({'open': [10., -1.], 'high': [10., 10.], 'low': [10., 10.],
                       'close': [10., 10.], 'volume': [100., 100.]})
    assert monitor._check_accuracy(df, "kline") <= 0.5
    dated = pd.DataFrame({'datetime': ['2026-01-01', 'not-a-date', '2026-01-03']})
    assert monitor._check_consistency(dated, "kline") < 1.0
    assert monitor._check_timeliness(pd.DataFrame({'datetime': ['not-a-date']})) is None


def test_selector_nested_config_no_live_reference():
    from core.ai.intelligent_selection.config.selector_config import MarketDetectionConfig
    nested = {'high_vol_threshold': 0.3, 'low_vol_threshold': 0.1, 'window_size': 20}
    cfg = MarketDetectionConfig(volatility=nested)
    nested['window_size'] = 999
    assert cfg.volatility['window_size'] == 20
    with pytest.raises(ValueError):
        MarketDetectionConfig(volatility={'bogus': 1})
    with pytest.raises(ValueError):
        MarketDetectionConfig(volatility={'high_vol_threshold': 0.1,
                                           'low_vol_threshold': 0.3, 'window_size': 20})


def test_data_loader_identity_fill_merge_and_size(tmp_path):
    from data.data_loader import DataLoadError, handle_missing_data, load_stock_data, merge_chunk_data
    df = pd.DataFrame({'symbol': [600000.0, np.nan], 'close': [10., 11.], 'extra': [1., np.nan]})
    out = handle_missing_data(df)
    assert pd.isna(out.loc[1, 'symbol'])
    chunk = pd.DataFrame({'symbol': ['600000.SH'], 'code': ['000001.SZ'], 'close': [10.]})
    source = pd.DataFrame({'symbol': ['600000.SH'], 'close': [10.]})
    with pytest.raises(ValueError):
        merge_chunk_data(chunk, source, 'x')
    big = tmp_path / 'big.csv'
    with open(big, 'wb') as fh:
        fh.seek(50 * 1024 * 1024)
        fh.write(b'x')
    with pytest.raises(DataLoadError):
        load_stock_data(str(big))


def test_eastmoney_format_and_disconnect_tombstone():
    from plugins.data_sources.eastmoney_unified_plugin import EastmoneyUnifiedPlugin
    from core.tet_data_pipeline import AssetType
    plugin = object.__new__(EastmoneyUnifiedPlugin)
    plugin._disconnected = False; plugin.last_error = None; plugin.last_partial = False
    assert plugin._format_symbol('600000.SH', AssetType.STOCK_A) == '1.600000'
    assert plugin._format_symbol('920799.BJ', AssetType.STOCK_A) == '2.920799'
    assert plugin._format_symbol('000001.SH', AssetType.INDEX) == '1.000001'
    with pytest.raises(ValueError):
        plugin._format_symbol('garbage', AssetType.STOCK_A)
    plugin._disconnected = True
    plugin.logger = SimpleNamespace(error=lambda *a, **k: None, warning=lambda *a, **k: None,
                                    info=lambda *a, **k: None, debug=lambda *a, **k: None)
    health = plugin.health_check()
    assert getattr(health, 'healthy', getattr(health, 'is_healthy', False)) is False


def test_sina_bj_and_fund_flow_days():
    from plugins.data_sources.stock.sina_plugin import SinaPlugin
    plugin = object.__new__(SinaPlugin)
    plugin.config = SimpleNamespace(market_prefix_map={'SH': 'sh', 'SZ': 'sz', 'BJ': 'bj'},
                                    timeout=1)
    plugin.logger = SimpleNamespace(error=lambda *a, **k: None, warning=lambda *a, **k: None,
                                    info=lambda *a, **k: None, debug=lambda *a, **k: None)
    plugin.last_error = None; plugin.last_partial = False
    assert plugin._convert_to_sina_symbol('920799.BJ') == 'bj920799'
    assert plugin._convert_from_sina_symbol('bj920799') == '920799.BJ'
    assert plugin._get_market_from_sina_symbol('bj920799') == 'BJ'
    assert plugin._convert_to_sina_symbol('garbage') is None
    out = plugin._internal_get_fund_flow_data('600000.SH', days='false')
    assert out.empty and out.attrs.get('degraded') is True
    assert plugin.last_error.startswith('invalid_days')


def test_gui_chart_clean_metrics_no_demo_values():
    from gui.widgets.enhanced_ui.smart_recommendation_panel import UserBehaviorChart
    cleaned = UserBehaviorChart._clean_metrics(
        {'ok': 3, 'bool': True, 'nan': float('nan'), 'neg': -1, 'text': '5'})
    assert cleaned == {'ok': 3.0}
    assert UserBehaviorChart._clean_metrics({'rate': 1.5}, upper=1) == {}


def test_gui_feedback_stats_persistence_and_export(tmp_path, monkeypatch):
    import gui.widgets.enhanced_ui.smart_recommendation_panel as panel_mod
    panel = panel_mod.SmartRecommendationPanel.__new__(panel_mod.SmartRecommendationPanel)
    panel._database_service = SimpleNamespace(fetch_all=lambda *a, **k: [{
        'total_feedback': 0, 'positive_feedback': 0, 'negative_feedback': 0,
        'average_rating': None, 'rating_count': 0}])
    panel._get_current_user_id = lambda: 'u1'
    labels = {k: SimpleNamespace(text='x', setText=lambda v, k=k: labels[k].__setattr__('text', v))
              for k in ('total_feedback', 'positive_feedback', 'negative_feedback',
                        'average_rating', 'accuracy_rate', 'satisfaction_rate')}
    panel.feedback_stats = labels
    panel.feedback_data_source_label = SimpleNamespace(setText=lambda v: None)
    assert panel._update_feedback_stats() is True
    assert labels['total_feedback'].text == '0'
    assert labels['average_rating'].text == '--'
    assert labels['satisfaction_rate'].text == '--'
    assert labels['accuracy_rate'].text == '--'

    calls = []
    class Conn:
        def execute(self, sql, params=None):
            calls.append((sql, params))
            if 'INSERT INTO user_feedback' in sql:
                raise RuntimeError('insert failed')
        def commit(self): calls.append(('COMMIT', None))
        def rollback(self): calls.append(('ROLLBACK', None))
    from contextlib import contextmanager
    @contextmanager
    def get_conn(pool_name=None):
        yield Conn()
    panel._database_service = SimpleNamespace(get_connection=get_conn)
    panel.user_preferences = {'filter.similarity_threshold': 0.2}
    panel.feedback_history = [{'recommendation_id': 'stock_600000', 'feedback_type': 'like',
                               'rating': 5, 'comment': 'good', 'timestamp': '2026-01-01 10:00:00'}]
    result = panel._save_persistent_data()
    assert result['success'] is False and 'insert failed' in result['error']
    assert calls[0][0] == 'BEGIN IMMEDIATE'
    assert calls[-1][0] == 'ROLLBACK'
    insert = [c for c in calls if 'INSERT INTO user_feedback' in c[0]][0]
    assert insert[1][4] == 'good'

    panel.feedback_history = [
        {'id': 1, 'recommendation_id': 'stock_600000', 'feedback_type': 'like',
         'rating': 5, 'comment': 'a', 'timestamp': '2026-01-01'},
        {'id': 2, 'recommendation_id': 'strategy_x', 'feedback_type': 'dislike',
         'rating': 1, 'comment': 'b', 'timestamp': '2026-01-02'}]
    panel.feedback_type_filter = SimpleNamespace(currentText=lambda: '正面')
    panel.feedback_rec_type_filter = SimpleNamespace(currentText=lambda: '股票')
    assert [r['id'] for r in panel._filtered_feedback_rows()] == [1]
    target = tmp_path / 'feedback.csv'
    monkeypatch.setattr(panel_mod.QFileDialog, 'getSaveFileName',
                        staticmethod(lambda *a, **k: (str(target), 'CSV')))
    exported = panel._export_feedback()
    assert exported == {'success': True, 'path': str(target), 'count': 1, 'error': None}
    assert 'stock_600000' in target.read_text(encoding='utf-8-sig')
