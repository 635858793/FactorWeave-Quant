"""iter75: 特征选择失败冒充/缓存失效键/分红缓存毒化/选股假过滤回归。"""
import numpy as np
import pandas as pd
import pytest


def test_feature_engineer_unknown_and_failure_not_fake_selected():
    from core.services.feature_engineering import FeatureEngineer
    fe = FeatureEngineer()
    X = pd.DataFrame({'a': [1.0, 2.0, 3.0], 'b': [3.0, 2.0, 1.0]})
    y = pd.Series([0, 1, 0])
    with pytest.raises(ValueError):
        fe.select_features(X, y, method='bogus')
    assert fe.selected_features == [] and fe.last_selection_error
    # 相关性全非有限(常量列)不得冒充选中
    Xc = pd.DataFrame({'a': [1.0, 1.0, 1.0], 'b': [2.0, 2.0, 2.0]})
    with pytest.raises(RuntimeError):
        fe.select_features(Xc, y, method='correlation')
    assert fe.selected_features == []


def test_feature_selection_nan_scores_not_selected():
    from features.feature_selection import select_features_importance
    rng = np.random.RandomState(0)
    X = pd.DataFrame({'const': np.ones(40), 'sig': rng.randn(40)})
    y = (X['sig'] > 0).astype(int)
    sel = select_features_importance(X, y, n_features=2, model_type='f_classif')
    assert 'const' not in sel and 'sig' in sel
    with pytest.raises(RuntimeError):
        select_features_importance(
            pd.DataFrame({'const': np.ones(40)}), y, model_type='f_classif')


def test_indicator_cache_invalidate_composite_key():
    from core.services.indicator_dependency_manager import IndicatorDependencyManager
    m = IndicatorDependencyManager.__new__(IndicatorDependencyManager)
    m.compute_cache = {'rsi_600519_1d_2026-01-01': object(),
                       'rsi_000001_1d_2026-01-01': object(),
                       'rsi_14_600519_1d_2026-01-01': object()}
    m.compute_nodes = {}
    m.invalidate_cache('rsi', '600519')
    assert 'rsi_600519_1d_2026-01-01' not in m.compute_cache
    assert 'rsi_000001_1d_2026-01-01' in m.compute_cache
    # 清 rsi 不连带 rsi_14
    m.compute_nodes = {'rsi': object(), 'rsi_14': object()}
    m._clear_indicator_cache('rsi')
    assert 'rsi_14_600519_1d_2026-01-01' in m.compute_cache


def test_dividend_cache_copy_and_clear_normalized():
    from core.services.dividend_data_service import DividendDataService
    svc = DividendDataService.__new__(DividendDataService)
    svc._memory_cache = {'600519': ['ev1']}
    svc._memory_cache_time = {'600519': 9999999999}
    svc._cache_ttl = 10 ** 9
    svc._errors = {}; svc._incomplete = {}
    got = svc.get_dividend_data('sh600519')
    got.append('poison')
    assert svc._memory_cache['600519'] == ['ev1']
    svc.clear_cache('sh600519')
    assert '600519' not in svc._memory_cache


def test_ai_selector_missing_filter_column_and_model_failure():
    from core.services.ai_stock_selector_service import AIStockSelector
    sel = AIStockSelector.__new__(AIStockSelector)
    sel.model = None; sel.is_trained = False; sel.last_selection_error = None
    df = pd.DataFrame({'code': ['600519'], 'close': [10.0]})
    with pytest.raises(ValueError):
        sel.select_stocks(df, {'pe_max': 20})
    assert 'missing_filter_column:pe' in sel.last_selection_error
    # 模型失败不返规则结果冒充
    sel.model = object(); sel.is_trained = True
    sel.predict = lambda X: (_ for _ in ()).throw(RuntimeError('boom'))
    df2 = pd.DataFrame({'code': ['600519'], 'pe': [10.0]})
    with pytest.raises(RuntimeError):
        sel.select_stocks(df2, {'pe_max': 20})


def test_config_target_nan_not_filled_zero():
    import numpy as np, pandas as pd
    from core.ai.config_recommendation_engine import ConfigRecommendationEngine
    from sklearn.preprocessing import StandardScaler
    eng = ConfigRecommendationEngine.__new__(ConfigRecommendationEngine)
    eng.historical_data = pd.DataFrame({'f': range(20), 'success_rate': [np.nan]*20})
    eng._prepare_features = lambda d: (np.arange(20, dtype=float).reshape(-1,1), {'feature_names':['f']})
    eng.scalers = {'success_rate': StandardScaler()}
    class M:
        def fit(self, X, y): raise AssertionError('NaN目标不得填0训练')
    eng.models = {'success_rate': M()}; eng.trained_targets = set(); eng.feature_importance = {}; eng._models_trained = False
    import threading as _th; eng._model_lock = _th.RLock(); eng._save_models = lambda: None
    eng._train_models()
    assert 'success_rate' not in eng.trained_targets


def test_warm_cache_truncation_disclosed():
    import asyncio
    from core.services.hybrid_recommendation_engine import HybridRecommendationEngine
    eng = HybridRecommendationEngine.__new__(HybridRecommendationEngine)
    async def _preload(uid, ctx, codes):
        return True
    eng._preload_user_recommendations = _preload
    r = asyncio.run(eng.warm_cache([f'u{i}' for i in range(15)],
                                   [f's{i}' for i in range(30)]))
    assert r['partial'] is True and r['success'] is False
    assert r['truncated_users'] == 5 and r['truncated_stocks'] == 10
    assert r['requested_users'] == 15


def test_market_metrics_read_does_not_refresh_timestamp():
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    import threading
    from core.services.market_service import MarketService
    svc = MarketService.__new__(MarketService)
    svc._service_lock = threading.Lock()
    old = datetime.now() - timedelta(days=3)
    svc._market_metrics = SimpleNamespace(last_update=old)
    assert svc.get_market_metrics().last_update == old


def test_ultra_nan_signal_rejected():
    from backtest.ultra_performance_optimizer import UltraPerformanceOptimizer
    opt = UltraPerformanceOptimizer.__new__(UltraPerformanceOptimizer)
    opt.cache = {}; opt.cache_stats = {'hits': 0, 'misses': 0}
    import threading; opt._cache_lock = threading.Lock()
    opt.config = {'cache_size': 10}
    df = pd.DataFrame({'close': [10.0, 11.0], 'signal': [1.0, np.nan]})
    with pytest.raises(ValueError):
        opt._preprocess_data(df)


def test_validator_empty_not_excellent():
    from backtest.backtest_validator import ProfessionalBacktestValidator as BacktestValidator
    v = BacktestValidator()
    r = v.validate_backtest_parameters({})
    assert not r.is_valid and r.quality_score < 100
    r2 = v.validate_backtest_parameters({'initial_capital': float('nan')})
    assert not r2.is_valid
    r3 = v.validate_backtest_results(pd.DataFrame(), [])
    assert not r3.is_valid
    r4 = v.validate_backtest_results(
        pd.DataFrame({'equity': [np.nan, np.nan]}), [{'x': 1}] * 10)
    assert not r4.is_valid


def test_panel_illegal_date_and_empty_rejected():
    from backtest.panel_engine import run_panel_backtest
    arr = np.ones((3, 1)) * 10
    sig = np.zeros((3, 1))
    with pytest.raises(ValueError):
        run_panel_backtest(['600519'], arr, arr, sig,
                           dates=['2026-01-01', 'bogus', '2026-01-03'])
    with pytest.raises(ValueError):
        run_panel_backtest([], np.empty((3, 0)), np.empty((3, 0)),
                           np.empty((3, 0)))


def test_optimizer_nonfinite_best_rejected():
    from backtest.strategy_optimizer import StrategyParameterOptimizer as StrategyOptimizer
    from types import SimpleNamespace
    opt = StrategyOptimizer.__new__(StrategyOptimizer)
    opt._current_run = SimpleNamespace(
        status='completed',
        results=[SimpleNamespace(score=float('-inf'), parameters={'a': 1}),
                 SimpleNamespace(score=float('nan'), parameters={'a': 2})])
    assert opt.get_best_parameters() == []
    opt._current_run.status = 'failed'
    opt._current_run.results = [SimpleNamespace(score=1.0, parameters={'a': 1})]
    assert opt.get_best_parameters() == []


def test_monitor_flat_contract_and_store_receipt():
    from backtest.real_time_backtest_monitor import RealTimeBacktestMonitor
    import time as _t
    mon = RealTimeBacktestMonitor.__new__(RealTimeBacktestMonitor)
    mon.last_store_error = None
    m = mon._calculate_real_time_metrics(
        {'total_return': 0.12, 'max_drawdown': 0.05, 'sharpe_ratio': 1.2,
         'volatility': 0.2, 'var_95': -0.02, 'win_rate': 0.6,
         'profit_factor': 1.5, 'total_trades': 7}, _t.time())
    assert m.cumulative_return == 0.12 and m.trade_count == 7
    assert m.sharpe_ratio == 1.2


def test_empty_quality_and_fundamental_validation():
    from data.data_loader import generate_quality_report, validate_stock_data
    df = pd.DataFrame(columns=['open', 'high', 'low', 'close', 'volume',
                               'datetime', 'code'])
    assert generate_quality_report(df)['quality_score'] == 0
    assert not validate_stock_data(df).is_valid
