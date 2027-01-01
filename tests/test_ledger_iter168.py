"""迭代168行为回归:身份规范化/假启用/回执/未来泄漏/节点身份。"""
import asyncio
from datetime import datetime, timedelta

import pandas as pd
import pytest


def test_receipt_delivered():
    from core.bool_parsing import receipt_delivered
    assert receipt_delivered({'published': True, 'handlers': 1})
    assert not receipt_delivered({'published': True, 'handlers': 0, 'handled': 0})
    assert not receipt_delivered({'published': 'false', 'handlers': 1})
    assert receipt_delivered({'published': True, 'handlers': 0, 'deduplicated': True})
    assert not receipt_delivered(None)


def test_enhanced_ml_and_params():
    from core.signal.enhanced import EnhancedSignal
    s = EnhancedSignal(params={'enable_ml': True, 'ml_model_path': '/nonexistent/model.pkl'})
    assert s.ml_model is None and s.last_ml_degraded is True and s.degraded is True
    with pytest.raises(ValueError):
        s.set_param('bogus_param', 1)
    with pytest.raises(ValueError):
        s.set_param('kdj_n', 999)
    s.set_param('enable_ml', 'false')
    assert s.get_param('enable_ml') is False
    with pytest.raises(ValueError):
        s.update_params(kdj_n=5)


def test_signal_strength_validation():
    from core.signal.base import Signal
    with pytest.raises(ValueError):
        Signal('600000', datetime.now(), 'buy', 10.0, float('nan'), 0.5)
    with pytest.raises(ValueError):
        Signal('600000', datetime.now(), 'buy', 10.0, 0.5, 2.0)


def test_signal_factory_no_override():
    from core.signal.factory import SignalFactory
    from core.signal.base import BaseSignal
    with pytest.raises(ValueError):
        SignalFactory.register_signal_type('base', BaseSignal)
    with pytest.raises(ValueError):
        SignalFactory.create_signal_from_config({'typ': 'enhanced'})


def test_dependency_blank_and_tombstone():
    from core.strategy.strategy_dependency_manager import StrategyDependencyManager
    m = StrategyDependencyManager()
    m.register_strategy('A'); m.register_strategy('B', '0.5.0')
    m.add_dependency('A', 'B', version_requirement='>=1.0.0')
    ok, errs = m.validate_strategies([' A ', 'B'])
    assert not ok and errs
    m.remove_strategy(' A ')
    assert 'A' not in m.get_all_strategies()
    assert not m.graph._dependencies


def test_validator_bare_and_suffix_same_stock():
    from backtest.backtest_validator import ProfessionalBacktestValidator as BacktestValidator
    n = 60
    df = pd.DataFrame({
        'date': pd.date_range('2024-01-01', periods=n),
        'open': 10.0, 'high': 10.5, 'low': 9.5, 'close': 10.2, 'volume': 1000,
        'signal': 0, 'code': '600000', 'ts_code': '600000.SH'})
    r = BacktestValidator().validate_backtest_data(df, stock_code='600000')
    assert not any('身份' in e for e in r.errors), r.errors


def test_selection_bogus_and_future():
    from core.selection_strategies.stock_value_strategy import StockValueStrategy
    from core.selection_strategies.selection_strategy_base import SelectionCriteria, StrategyType
    from core.plugin_types import AssetType
    s = StockValueStrategy()
    c = SelectionCriteria(AssetType.STOCK_A, StrategyType.VALUE, custom_params={'bogus_key': 1})
    assert not s.validate_criteria(c)
    c2 = SelectionCriteria(AssetType.STOCK_A, StrategyType.VALUE,
                           selection_date=datetime.now() + timedelta(days=365))
    assert not s.validate_criteria(c2)


def test_preprocessing_descending_index_no_future_fill():
    from data.data_preprocessing import optimize_data_quality, prepare_features_and_labels
    df = pd.DataFrame({'close': [30.0, 20.0, 10.0], 'feat': [30.0, None, 10.0]},
                      index=pd.to_datetime(['2024-01-03', '2024-01-02', '2024-01-01']))
    out = optimize_data_quality(df)
    assert list(out.index) == sorted(out.index)
    assert out.loc['2024-01-01', 'feat'] == 10.0
    assert out.loc['2024-01-02', 'feat'] == 10.0  # 过去值填充,非未来30
    dup = pd.DataFrame({'symbol': ['600000', '600000', '600000'],
                        'close': [10.0, 11.0, 12.0]},
                       index=pd.to_datetime(['2024-01-01', '2024-01-01', '2024-01-02']))
    with pytest.raises(ValueError):
        prepare_features_and_labels(dup, future_period=1)


def test_reduce_noise_identity_and_close_untouched():
    from data.data_preprocessing import reduce_noise_with_filtering
    df = pd.DataFrame({'symbol': ['600000'] * 3, 'close': [10.0, 20.0, 30.0],
                       'feat': [1.0, 2.0, 3.0]},
                      index=pd.date_range('2024-01-01', periods=3))
    out = reduce_noise_with_filtering(df, columns=['symbol', 'close', 'feat'], window=2)
    assert list(out['symbol']) == ['600000'] * 3
    assert list(out['close']) == [10.0, 20.0, 30.0]


def test_node_id_rerun_post_init_keeps_saved(tmp_path, monkeypatch):
    from distributed_node.node_config import NodeConfig
    monkeypatch.setenv('NODE_ID_FILE', str(tmp_path / 'node_id'))
    monkeypatch.delenv('NODE_ID', raising=False)
    (tmp_path / 'node_id').write_text('saved-node-1')
    cfg = NodeConfig(data_dir=str(tmp_path))
    cfg.__post_init__()
    assert cfg.persist_node_id() == 'saved-node-1'
    assert (tmp_path / 'node_id').read_text() == 'saved-node-1'
    with pytest.raises(ValueError):
        NodeConfig(log_level='BOGUS')


def test_cron_impossible_date():
    from core.services.cron_match import is_valid
    assert not is_valid('0 0 31 2 *')
    assert is_valid('0 9 * * 1-5')


def test_benchmark_future_window():
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    b = ExecutionBenchmarks()
    r = b.get_benchmark_prices('600000', datetime.now() - timedelta(days=1),
                               datetime.now() + timedelta(days=30))
    assert r['close'] is None and r['degraded'] == 'future_window'


def test_quality_trends_future_dropped():
    from core.services.enhanced_data_quality_monitor import EnhancedDataQualityMonitor
    mon = EnhancedDataQualityMonitor.__new__(EnhancedDataQualityMonitor)
    from types import SimpleNamespace
    mon._quality_history = [SimpleNamespace(
        data_source='x', measurement_time=datetime(2036, 1, 1),
        overall_score=100, completeness_score=100, accuracy_score=100,
        timeliness_score=100)]
    r = mon.get_quality_trends('x', days=7)
    assert r['timestamps'] == [] and r['future_points_dropped'] == 1
    assert mon.get_quality_trends('x', days=-1).get('degraded')


def test_distributed_timeout_cancel_holds():
    import asyncio, time
    from types import SimpleNamespace
    from distributed_node.task_executor import TaskExecutor, TaskType
    ex = TaskExecutor(SimpleNamespace(max_workers=1))
    async def slow(task_id, task_data):
        await asyncio.sleep(0.6)
        return {"status": "completed"}
    ex._execute_data_import = slow
    async def run():
        task = asyncio.create_task(ex._execute_task_internal("t1", TaskType.DATA_IMPORT, {}, timeout=0.2))
        await asyncio.sleep(0.3)
        task.cancel()
        await asyncio.sleep(0.15)
        assert not task.done(), "超时后取消提前释放/落终态"
        result = await task
        assert result is not None
    asyncio.run(run())
