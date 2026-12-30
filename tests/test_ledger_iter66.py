import os, sys
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, '.')
import numpy as np
import pandas as pd
import pytest
from decimal import Decimal
from types import SimpleNamespace


def _ai():
    from core.services.ai_prediction_service import AIPredictionService
    svc = AIPredictionService.__new__(AIPredictionService)
    svc._models = {}
    svc._model_metadata = {}
    svc._predictions_cache = {}
    svc._cache_timestamps = {}
    svc._cache_hits = 0
    svc._cache_misses = 0
    return svc


def test_ai_prediction_no_data_direction_unknown():
    svc = _ai()
    empty = pd.DataFrame(columns=['open', 'high', 'low', 'close', 'volume'])
    for fn in (svc.predict_trend, svc.predict_sentiment, svc.predict_price):
        r = fn(empty)
        assert r['direction'] is None, r
        assert r['degraded'] is True and r['insufficient_data'] is True
        assert r['score'] is None
    price = svc.predict_price(empty)
    assert price['target_low'] is None and price['target_high'] is None


def test_ai_ensemble_zero_and_tie_not_bullish():
    svc = _ai()
    zero = [{'direction': '上涨', 'score': 0.0}, {'direction': '下跌', 'score': 0.0},
            {'direction': None, 'score': None, 'degraded': True}]
    direction, score, votes, degraded = svc._ensemble_vote([(r, 1 / 3) for r in zero])
    assert direction is None and degraded is True
    tie = [{'direction': '上涨', 'score': 0.6}, {'direction': '下跌', 'score': 0.6}]
    direction, *_ = svc._ensemble_vote([(r, 0.5) for r in tie])
    assert direction is None
    ok = [{'direction': '上涨', 'score': 0.6}, {'direction': '下跌', 'score': 0.2}]
    direction, score, votes, degraded = svc._ensemble_vote([(r, 0.5) for r in ok])
    assert direction == '上涨' and degraded is False


def test_ai_statistical_rules_invalid_features_unknown():
    from core.services.ai_prediction_service import PredictionType
    svc = _ai()
    for feats in (np.array([]), np.array([np.nan, 1.0]), np.zeros(4)):
        r = svc._predict_with_statistical_model(feats, PredictionType.TREND)
        assert r['direction'] is None and r['degraded'] is True
    short = pd.DataFrame({'close': [10.0, 10.1, 10.2]})
    r = svc._predict_with_rules(short, PredictionType.TREND)
    assert r['direction'] is None and r['insufficient_data'] is True
    r = svc._predict_price_with_rules(short, 5)
    assert r['direction'] is None and r['target_low'] is None
    r = svc._format_prediction_result(5, 0.9, PredictionType.TREND)
    assert r['direction'] is None and r['degraded'] is True
    r = svc._format_prediction_result(2, float('nan'), PredictionType.TREND)
    assert r['direction'] is None


def test_ai_seasonality_no_real_dates_unknown():
    svc = _ai()
    n = 80
    df = pd.DataFrame({
        'open': np.linspace(10, 11, n), 'high': np.linspace(10.1, 11.1, n),
        'low': np.linspace(9.9, 10.9, n), 'close': np.linspace(10, 11, n),
        'volume': [1000] * n})
    r = svc.predict_seasonality(df)
    assert r['seasonality_score'] is None and r['degraded'] is True


def test_trading_controller_unknown_portfolio_fail_closed():
    from core.trading_controller import TradingController
    ctl = TradingController.__new__(TradingController)
    ctl.log_updated = SimpleNamespace(emit=lambda *a: None)
    ctl.risk_updated = SimpleNamespace(emit=lambda *a: None)
    ctl._trading_service = SimpleNamespace(get_portfolio=lambda: None, last_query_error='db down')
    assert ctl.check_risk(object()) is False
    ctl._trading_service = SimpleNamespace(
        get_portfolio=lambda: SimpleNamespace(total_assets=Decimal('0'), market_value=Decimal('0')),
        last_query_error=None)
    assert ctl.check_risk(object()) is False
    ctl._trading_service = SimpleNamespace(
        get_portfolio=lambda: SimpleNamespace(total_assets=Decimal('100'), market_value=Decimal('50')),
        last_query_error=None)
    assert ctl.check_risk(object()) is True


def test_portfolio_cash_not_double_counted():
    from core.services.trading_service import Portfolio, Position
    pf = Portfolio('p1', 'test', cash=Decimal('30'))
    pf.positions['600519'] = Position(
        symbol='600519', symbol_name='x', quantity=7,
        cost_price=Decimal('10'), current_price=Decimal('10'),
        market_value=Decimal('70'))
    pf._recalculate()
    assert pf.total_market_value == Decimal('70')
    assert pf.total_assets == Decimal('100')
    assert pf.total_profit_loss == Decimal('0')


def test_order_executor_clear_and_disconnected_cache():
    from core.trading.order_executor import OrderExecutor
    ex = OrderExecutor.__new__(OrderExecutor)
    iface = SimpleNamespace(_connected=True, _logged_in=True)
    ex.trading_interface = iface
    ex._account_interface_cache = {'acc1': iface}
    assert ex.clear_trading_interface('acc1') is True
    assert ex.trading_interface is None and 'acc1' not in ex._account_interface_cache
    # disconnected cached interface evicted, not reused
    dead = SimpleNamespace(_connected=False, _logged_in=False)
    ex.trading_interface = dead
    ex._account_interface_cache = {'acc1': dead}
    acct = SimpleNamespace(account_id='acc1')
    assert ex._get_trading_interface_for_account(acct) is None
    assert 'acc1' not in ex._account_interface_cache


def test_auto_tuner_batch_waits_all_tasks():
    from optimization.auto_tuner import AlgorithmAutoTuner, TuningTask
    tuner = AlgorithmAutoTuner.__new__(AlgorithmAutoTuner)
    tuner.task_queue = []
    tuner.running_tasks = {}
    tuner.completed_tasks = []
    tuner.max_workers = 2
    tuner.is_running = False
    tuner.debug_mode = False
    tuner.completion_callback = None
    from concurrent.futures import ThreadPoolExecutor
    tuner.executor = ThreadPoolExecutor(max_workers=2)
    tuner._run_single_task = lambda task: {'pattern': task.pattern_name}
    for i in range(7):
        tuner.task_queue.append(TuningTask(pattern_name=f'p{i}', status='pending'))
    results = tuner.run_batch_optimization()
    tuner.executor.shutdown()
    assert len(results) == 7
    assert tuner.last_batch_summary == {
        'total': 7, 'completed': 7, 'failed': 0, 'dropped': 0, 'partial': False}


def test_strategy_optimizer_all_fail_not_completed():
    from backtest.strategy_optimizer import StrategyParameterOptimizer, OptimizationConfig
    opt = StrategyParameterOptimizer.__new__(StrategyParameterOptimizer)
    from loguru import logger as _lg
    opt.logger = _lg
    opt._current_run = None

    def boom(params):
        raise RuntimeError('boom')

    run = opt.optimize(boom, {'a': [1, 2, 3]}, OptimizationConfig(verbose=False))
    assert run.status == 'failed' and run.best_result is None
    assert run.failed_combinations == 3

    def half(params):
        if params['a'] == 2:
            raise RuntimeError('boom')
        return SimpleNamespace(sharpe_ratio=1.0), 1.0

    run = opt.optimize(half, {'a': [1, 2]}, OptimizationConfig(verbose=False))
    assert run.status == 'partial' and run.failed_combinations == 1


def test_base_service_metrics_only_not_healthy():
    from core.services.base_service import BaseService

    class MetricsOnly(BaseService):
        def _do_initialize(self):
            pass

        def _do_health_check(self):
            return {'some_metric': 1}

    class ErrorProbe(BaseService):
        def _do_initialize(self):
            pass

        def _do_health_check(self):
            return {'health_check_error': 'probe down'}

    for cls in (MetricsOnly, ErrorProbe):
        svc = cls.__new__(cls)
        svc._name = 't'; svc._service_id = 't1'
        svc._initialized = True; svc._disposed = False
        svc._initialization_time = None
        svc._metrics = {'error_count': 0}
        import threading
        svc._lock = threading.Lock()
        health = svc.perform_health_check()
        assert health['status'] == 'degraded', health


def test_indicator_none_not_lru_cached():
    from core.unified_indicator_service import UnifiedIndicatorService
    svc = UnifiedIndicatorService.__new__(UnifiedIndicatorService)
    svc._indicators_cache = {}
    calls = {'n': 0}

    class Cursor:
        def execute(self, *a):
            calls['n'] += 1

        def fetchone(self):
            return None

    svc.conn = SimpleNamespace(cursor=lambda: Cursor())
    assert svc.get_indicator('NOPE') is None
    assert svc.get_indicator('NOPE') is None
    assert calls['n'] == 2  # None not permanently cached


def test_distributed_remove_node_clears_bridge():
    from core.services.distributed_service import DistributedTaskScheduler
    svc = DistributedTaskScheduler.__new__(DistributedTaskScheduler)
    svc.nodes = {'n1': object()}
    svc.node_health_cache = {'n1': {'ok': True}}
    removed = []
    svc.http_bridge = SimpleNamespace(
        available_nodes={'n1': {}},
        remove_node=lambda nid: removed.append(nid))
    assert svc.remove_node('n1') is True
    assert removed == ['n1'] and 'n1' not in svc.node_health_cache
    assert svc.remove_node('ghost') is False


def test_signal_fault_not_empty_success():
    from core.services.strategy_service import StrategyService
    plugin = SimpleNamespace(last_signal_error='insufficient_data')
    with pytest.raises(RuntimeError):
        StrategyService._check_signal_result(plugin, [])
    plugin.last_signal_error = None
    assert StrategyService._check_signal_result(plugin, []) == []
    from plugins.strategies.mean_reversion_strategy import MeanReversionStrategyPlugin
    strat = MeanReversionStrategyPlugin.__new__(MeanReversionStrategyPlugin)
    strat._initialized = False
    strat._config = None
    assert strat.generate_signals(None, None) == []
    assert strat.last_signal_error == 'strategy_not_initialized'


def test_selection_appropriateness_denominator_selected():
    from core.services.ai_selection_risk_control_service import AISelectionRiskControlService
    svc = AISelectionRiskControlService.__new__(AISelectionRiskControlService)
    # 10 selected, only 1 returned and appropriate -> 0.1 not 1.0
    svc._database_service = SimpleNamespace(
        execute_query=lambda q, params: [('600519', 0.1, 0.5)])
    profile = SimpleNamespace(risk_tolerance='MODERATE')
    stocks = [f'60000{i}' for i in range(10)]
    val = svc._assess_risk_appropriateness(profile, stocks)
    assert val == pytest.approx(0.1)


def test_selection_score_failure_excluded():
    from core.selection_strategies.selection_strategy_base import SelectionStrategyBase

    class S(SelectionStrategyBase):
        def calculate_score(self, fundamental_data):
            if fundamental_data.symbol == 'BAD':
                return None
            return 80.0

        def select_assets(self, fundamental_data_list, criteria):
            raise NotImplementedError

        def get_description(self):
            return 't'

        def validate_criteria(self, criteria):
            return True

    strat = object.__new__(S)
    data = [SimpleNamespace(symbol='GOOD'), SimpleNamespace(symbol='BAD')]
    scores = strat.calculate_scores(data)
    assert scores == {'GOOD': 80.0}
    assert strat.last_failed_scores == ['BAD']
    assert strat.select_top_assets({'GOOD': 80.0, 'BAD': None}, 2) == ['GOOD']


def test_plugin_stats_db_failure_not_fake_zero():
    from core.services.plugin_database_service import PluginDatabaseService
    svc = PluginDatabaseService.__new__(PluginDatabaseService)

    class BadDB:
        def get_plugins_by_status(self, status):
            raise RuntimeError('db down')

    svc.db_manager = BadDB()
    stats = svc.get_status_statistics()
    assert stats['total'] is None and stats['degraded'] is True


def test_table_cache_negative_ttl():
    from core.database.table_manager import DynamicTableManager as TableManager
    import time
    tm = TableManager.__new__(TableManager)
    tm._table_cache = {'/nonexistent/x.duckdb:t': False}
    tm._table_cache_ts = {'/nonexistent/x.duckdb:t': time.time() - 100}
    # expired negative cache rechecked (file still missing -> False, ts refreshed)
    assert tm.table_exists('/nonexistent/x.duckdb', 't') is False
    assert time.time() - tm._table_cache_ts['/nonexistent/x.duckdb:t'] < 5
