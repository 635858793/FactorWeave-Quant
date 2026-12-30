# -*- coding: utf-8 -*-
"""台账迭代33: 基础表混源去重/批量伪源/market_fit先验/legacy降级与可用量。"""
import asyncio
import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _make_db(tmp_path):
    import duckdb
    db = str(tmp_path / "t.duckdb")
    conn = duckdb.connect(db)
    conn.execute("""CREATE TABLE historical_kline_data (
        symbol VARCHAR, data_source VARCHAR, timestamp TIMESTAMP, frequency VARCHAR,
        adj_type VARCHAR, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
        volume BIGINT, amount DOUBLE, adj_close DOUBLE, adj_factor DOUBLE,
        adj_source VARCHAR, prev_close DOUBLE, is_st BOOLEAN, tradestatus SMALLINT,
        updated_at TIMESTAMP)""")
    rows = []
    for day in range(1, 6):
        ts = f"2026-01-0{day} 00:00:00"
        # 同日双源 none + 一源 qfq:交付须每日一行且整段单一 adj
        rows.append(('600519', 'eastmoney', ts, '1d', 'none', 10, 11, 9, 10 + day, 1000, 10000, 10 + day, 1.0, 'eastmoney', 10, False, 1, '2026-02-01'))
        rows.append(('600519', 'sina', ts, '1d', 'none', 10, 11, 9, 10 + day, 1000, 10000, 10 + day, 1.0, 'sina', 10, False, 1, '2026-01-15'))
        rows.append(('600519', 'eastmoney', ts, '1d', 'qfq', 5, 6, 4, 5 + day, 1000, 5000, 5 + day, 0.5, 'eastmoney', 5, False, 1, '2026-03-01'))
    conn.executemany("INSERT INTO historical_kline_data VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.close()
    return db


def _udm():
    from core.services.unified_data_manager import UnifiedDataManager
    udm = UnifiedDataManager.__new__(UnifiedDataManager)
    udm._ensure_kline_columns = lambda path: None
    udm._db_read_quality_ok = lambda *a, **k: True
    udm._filter_quality_dict = lambda d, *a, **k: d

    class _Ops:
        def execute_query(self, database_path, query, params=None):
            import duckdb
            conn = duckdb.connect(database_path, read_only=True)
            try:
                df = conn.execute(query, params or []).df()
            finally:
                conn.close()
            return SimpleNamespace(success=True, data=df)
    udm.duckdb_operations = _Ops()
    return udm


def test_base_table_single_dedup_single_adj(tmp_path):
    udm = _udm()
    df = asyncio.run(udm._get_kdata_from_base_table(_make_db(tmp_path), '600519', '1d', count=5))
    assert len(df) == 5
    assert df['datetime'].nunique() == 5
    assert set(df['adj_type']) == {'none'}  # 整段单一口径,不逐日翻
    assert set(df['data_source']) == {'eastmoney'}  # updated_at 最新胜出


def test_base_table_batch_dedup_single_adj(tmp_path):
    udm = _udm()
    out = asyncio.run(udm._batch_query_from_base_table(
        _make_db(tmp_path), ['600519'], '1d', count=5))
    df = out['600519']
    assert len(df) == 5 and df['datetime'].nunique() == 5
    assert set(df['adj_type']) == {'none'}
    assert 'best_quality' not in set(df['data_source'])


def test_selection_fallback_degraded_and_prior_labels():
    from core.ai.intelligent_selection.selection_strategy import (
        ModelSelectionStrategy, SelectionCriteria)
    from core.ai.intelligent_selection.config.selector_config import SelectionStrategyConfig
    strat = ModelSelectionStrategy(SelectionStrategyConfig())
    crit = SelectionCriteria(prediction_type='price', market_state={},
                             data_quality='good', latency_requirement=1000,
                             accuracy_requirement=0.5,
                             available_models=['linear_regression', 'random_forest'])
    sels = strat.select_optimal_models(crit)  # 无 evaluator 实测 -> fallback
    assert sels and all(s.degraded and s.selection_mode == 'fallback' for s in sels)
    assert sels[0].to_dict()['degraded'] is True
    # market_fit 先验标注进决策矩阵
    from core.ai.intelligent_selection.performance_evaluator import ModelPerformance, ModelMetrics
    from datetime import datetime
    perf = {'lstm': ModelPerformance(
        model_type='lstm',
        metrics=ModelMetrics(0, 0, 0, 0, 0, 0, datetime.now()),
        composite_score=0.5, reliability_score=0.5, sample_size=10,
        evaluation_timestamp=datetime.now())}
    crit2 = SelectionCriteria(prediction_type='price',
                              market_state={'volatility': {'level': 'high'}},
                              data_quality='good', latency_requirement=1000,
                              accuracy_requirement=0.5, available_models=['lstm'])
    matrix = strat._build_decision_matrix(crit2, perf)
    assert matrix[0]['market_fit_score'] == 0.8
    assert matrix[0]['market_fit_source'] == 'prior_unvalidated'
    assert matrix[0]['accuracy_source'] == 'unavailable_zero'


def test_selector_injects_evaluator():
    from core.ai.intelligent_selection.intelligent_selector import IntelligentModelSelector
    sel = IntelligentModelSelector()
    assert sel.selection_strategy.performance_evaluator is sel.performance_evaluator


def test_account_manager_missing_avail_not_all_sellable():
    from core.trading.account_manager import AccountManager
    mgr = AccountManager.__new__(AccountManager)
    account = SimpleNamespace(account_id='a1')
    pos = mgr._normalize_broker_position(account, {'symbol': '600519', 'quantity': 1000,
                                        'avg_price': 10.0})
    assert pos is not None and pos.available_quantity == 0
    pos2 = mgr._normalize_broker_position(account, {'symbol': '600519', 'quantity': 1000,
                                         'can_use_volume': 300, 'avg_price': 10.0})
    assert pos2.available_quantity == 300


def test_risk_metrics_no_benchmark_none_not_zero():
    import logging
    import pandas as pd
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    eng = UnifiedBacktestEngine.__new__(UnifiedBacktestEngine)
    eng.logger = logging.getLogger('t')
    eng.trades = []
    idx = pd.date_range('2026-01-01', periods=30, freq='D')
    rets = pd.Series([0.01, -0.005] * 15, index=idx)
    results = pd.DataFrame({'returns': rets, 'equity': 100000 * (1 + rets).cumprod(),
                            'capital': 100000.0}, index=idx)
    m = eng._calculate_unified_risk_metrics(results, benchmark_data=None)
    assert m.beta is None and m.alpha is None and m.information_ratio is None
    assert m.max_drawdown is not None and m.max_drawdown > 0  # 正值幅度口径
    empty = eng._calculate_unified_risk_metrics(pd.DataFrame())
    assert empty.beta is None and empty.sortino_ratio is None
