import asyncio
import math
from datetime import datetime, timedelta

import pandas as pd
import pytest


def test_pending_exposure_negative_price_rejected():
    from core.trading.order_executor import OrderExecutor
    ex = OrderExecutor.__new__(OrderExecutor)

    class O:
        order_status = 'submitted'; order_type = 'buy'
        order_quantity = 10000; filled_quantity = 0
        order_price = -10; stock_code = '600000.SH'
    class Repo:
        def get_active_orders(self, account_id):
            return [O()]
    ex.repository = Repo()
    with pytest.raises(Exception):
        ex._pending_exposures('a1')


def test_money_manager_account_switch_resets_fed():
    from core.money_manager import MoneyManager
    mm = MoneyManager()
    mm.update_portfolio_state(equity=100000, positions={}, account_id='A')
    assert mm._state_fed is True
    mm.update_portfolio_state(account_id='B')
    assert mm._state_fed is False
    assert mm._peak_identity_unverified is False


def test_unified_bare_key_mixed_suffix_rejected():
    from backtest.unified_backtest_engine import PortfolioBacktestEngine
    idx = pd.date_range('2024-01-01', periods=30, freq='B')
    df = pd.DataFrame({'close': [10.0]*30,
                       'code': ['000001.SZ']*15 + ['000001.SH']*15}, index=idx)
    eng = PortfolioBacktestEngine.__new__(PortfolioBacktestEngine)
    with pytest.raises(ValueError):
        eng.run_portfolio_backtest({'000001': df}, {'000001': 1.0})


def test_summarize_returns_coverage_gate():
    from core.risk_metrics import summarize_returns
    out = summarize_returns([0.01, float('inf'), -0.01, float('nan')])
    assert out['assessed'] is False
    assert out['degraded'] is True
    assert out['coverage'] == 0.5


def test_validator_date_column_conflict():
    from backtest.backtest_validator import ProfessionalBacktestValidator
    idx = pd.date_range('2024-01-01', periods=5, freq='B')
    df = pd.DataFrame({'close': [1.0]*5,
                       'date': pd.date_range('2020-01-01', periods=5, freq='B')},
                      index=idx)
    v = ProfessionalBacktestValidator.__new__(ProfessionalBacktestValidator)
    errors, warnings = [], []
    score = v._validate_timeseries(df, errors, warnings)
    assert score < 100 and errors


def test_bridge_coverage_and_future_timestamp():
    from core.services.distributed_http_bridge import DistributedHTTPBridge
    b = DistributedHTTPBridge.__new__(DistributedHTTPBridge)
    row = {'symbol': '000001', 'open': 1, 'high': 1, 'low': 1, 'close': 1,
           'volume': 1, 'date': '2026-12-31'}
    assert b._save_kdata_to_db([row], ['000001.SH', '000001.SZ', '600000.SH']) is False
    row2 = dict(row, symbol='600000.SH', timestamp='2999-01-01')
    assert b._save_kdata_to_db([row2], ['600000.SH']) is False


def test_task_executor_terminal_no_side_effect():
    from distributed_node.task_executor import TaskExecutor, TaskResult, TaskStatus, TaskType
    ex = TaskExecutor.__new__(TaskExecutor)
    ex.completed_tasks = {'t1': TaskResult(task_id='t1', status=TaskStatus.CANCELLED)}
    ex.queued_tasks = {}; ex._pending_items = {}; ex.running_tasks = {}
    ex.total_executed = 0; ex.total_failed = 0; ex.total_time = 0
    ran = []
    async def fake(task_id, task_data):
        ran.append(task_id); return {'status': 'completed'}
    ex._execute_custom = fake
    res = asyncio.run(ex._execute_task_internal('t1', TaskType.CUSTOM, {}))
    assert ran == [] and res.status == TaskStatus.CANCELLED
    assert ex.total_executed == 0


def test_merge_chunk_duplicate_source_rejected():
    from data.data_loader import merge_chunk_data
    chunk = pd.DataFrame({'symbol': ['000001.SZ'], 'close': [1.0]},
                         index=pd.to_datetime(['2026-12-31']))
    src = pd.DataFrame({'symbol': ['000001.SZ', '000001.SZ'], 'roe': [0.1, 0.2]},
                       index=pd.to_datetime(['2026-12-31', '2026-12-31']))
    with pytest.raises(ValueError):
        merge_chunk_data(chunk, src, 'fund_')


def test_preprocess_panel_nondate_index_keeps_stocks():
    from data.data_preprocessing import preprocess_data
    df = pd.DataFrame({'symbol': ['000001.SZ', '600000.SH'],
                       'open': [1.0, 2.0], 'high': [1.0, 2.0],
                       'low': [1.0, 2.0], 'close': [1.0, 2.0],
                       'volume': [1, 1]}, index=['x', 'x'])
    out = preprocess_data(df)
    assert len(out) == 2


def test_quality_timeliness_batch_stale_and_overall_cap():
    from core.services.enhanced_data_quality_monitor import (
        EnhancedDataQualityMonitor, QualityDimension)
    mon = EnhancedDataQualityMonitor.__new__(EnhancedDataQualityMonitor)
    now = datetime.now()
    df = pd.DataFrame({'date': [now - timedelta(days=3650)]*99 + [now]})
    score = mon._calculate_timeliness(df, 'realtime_quote')
    assert score is not None and score < 0.1
    overall = mon._calculate_overall_score({
        QualityDimension.COMPLETENESS: 1.0,
        QualityDimension.ACCURACY: 1.0,
        QualityDimension.TIMELINESS: 1.0})
    assert overall < 1.0


def test_performance_summary_unassessed_bool_excluded():
    from core.ai.intelligent_selection.performance_evaluator import ModelPerformanceEvaluator
    ev = ModelPerformanceEvaluator.__new__(ModelPerformanceEvaluator)
    class P:
        assessed = False; composite_score = True
        reliability_score = True; sample_size = 0
    class DB:
        def get_performance_history(self, model_type, days=30):
            return [P()]
    ev.performance_db = DB()
    out = ev.get_performance_summary('m')
    assert out['available'] is False


def test_exorde_composite_not_none():
    from plugins.sentiment_data_sources.exorde_sentiment_plugin import ExordeSentimentPlugin
    p = ExordeSentimentPlugin.__new__(ExordeSentimentPlugin)
    p.get_config = lambda k, d=None: d
    data = p._create_sentiment_data_from_emotions(
        {'joy': 0.9, 'fear': 0.1}, 'test')
    assert data and all(d.score > 0 for d in data)
    assert p._calculate_exorde_composite_score(data) is not None


def test_lifecycle_initialize_downgrades_running():
    from core.strategy import lifecycle_manager as lm
    mgr = lm.initialize_lifecycle_manager()
    class Fake:
        name = 's163'; metadata = {}
        def get_parameters_dict(self): return {}
    assert mgr.register_strategy_instance(Fake()) is True
    from core.strategy.lifecycle_manager import LifecycleStage
    target = mgr._strategy_instances['s163']
    target.current_stage = LifecycleStage.RUNNING
    mgr2 = lm.initialize_lifecycle_manager()
    stages = [v.current_stage for v in mgr2._strategy_instances.values()]
    assert LifecycleStage.RUNNING not in stages
