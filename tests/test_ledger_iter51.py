"""迭代51回归: 行业部分失败/进度恢复/零行假成功/空选股/扫描器逃逸。"""
import asyncio
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest


def test_industry_partial_does_not_overwrite_cache():
    from core.industry_manager import IndustryManager
    mgr = IndustryManager.__new__(IndustryManager)
    mgr.industry_data = {'old': {'code': 'old'}}
    mgr.last_update_time = None
    mgr.update_interval = __import__('datetime').timedelta(days=1)
    mgr.last_fetch_error = None
    mgr.last_fetch_partial = False
    mgr.industry_updated = MagicMock()
    mgr.update_error = MagicMock()
    mgr.save_cache = MagicMock()
    def fake_east():
        mgr.last_fetch_partial = True
        mgr.last_fetch_error = 'partial:eastmoney_incomplete_coverage'
        return {'600519': {'code': '600519', 'market': 'OTHER'}}
    mgr._get_eastmoney_industry_data = fake_east
    assert mgr.update_industry_data(force=True) is False
    assert mgr.industry_data == {'old': {'code': 'old'}}
    mgr.save_cache.assert_not_called()


def test_cancel_all_exception_returns_unknown():
    from core.trading.order_service import OrderService
    svc = OrderService.__new__(OrderService)
    svc.last_active_orders_error = None
    order = MagicMock(); order.order_id = 'o1'
    svc.get_active_orders = lambda account_id=None: [order]
    svc.cancel_order = MagicMock(side_effect=RuntimeError('boom'))
    assert svc.cancel_all_active_orders() == -1


def test_progress_partial_enum_and_db_readback(tmp_path):
    from core.importdata.import_config_manager import (
        ImportConfigManager, ImportProgress, ImportStatus)
    assert ImportStatus.PARTIAL.value == 'partial'
    mgr = ImportConfigManager(db_path=str(tmp_path / 't.sqlite'))
    prog = ImportProgress(task_id='t1', status=ImportStatus.RUNNING,
                          enqueued_symbols_list=['600519'])
    assert mgr.update_progress(prog) is True
    mgr._progress.clear()  # 模拟重启内存丢失
    back = mgr.get_progress('t1')
    assert back is not None and back.enqueued_symbols_list == ['600519']
    assert mgr.remove_import_task('nonexistent') is False


def test_complete_task_default_not_success():
    import inspect
    from core.services.progress_persistence_manager import ProgressPersistenceManager
    sig = inspect.signature(ProgressPersistenceManager.complete_task)
    assert sig.parameters['success'].default is False


def test_uni_persist_empty_not_success():
    from core.services.uni_plugin_data_manager import UniPluginDataManager
    mgr = UniPluginDataManager.__new__(UniPluginDataManager)
    ctx = MagicMock()
    assert mgr._persist_fetched_data(ctx, {}, pd.DataFrame(), MagicMock()) is False


def test_ai_selection_severe_error_not_completed():
    from core.services.ai_selection_integration_service import (
        AISelectionIntegrationService, SelectionStatus, StockSelectionCriteria)
    from core.utils.error_collector import ErrorCollector, ErrorSeverity, ErrorType
    svc = AISelectionIntegrationService.__new__(AISelectionIntegrationService)
    svc._last_candidate_pool_source = 'unknown'
    collector = ErrorCollector()
    collector.add_error(ErrorType.DATA_FETCH, '行业成分空', severity=ErrorSeverity.HIGH)
    async def fake_candidates(criteria, ec):
        return []
    svc._get_candidate_stocks = fake_candidates
    criteria = StockSelectionCriteria.__new__(StockSelectionCriteria)
    criteria.selection_date = '2026-12-30'
    result = asyncio.run(svc._execute_selection('s1', criteria, collector))
    assert result.status == SelectionStatus.FAILED


def test_backtest_delete_db_failure_not_success():
    from core.services.backtest_result_manager import BacktestResultManager
    mgr = BacktestResultManager.__new__(BacktestResultManager)
    import threading
    mgr._lock = threading.RLock()
    mgr._results = {'600519': [MagicMock()]}
    mgr._duckdb_available = True
    mgr._delete_from_db = lambda code: False
    mgr._save_to_json = lambda code: True
    assert mgr.delete_result('600519', 0) is False


def test_scanner_assertin_and_with_open_helper_escape_closed(tmp_path):
    import importlib.util, pathlib
    spec = importlib.util.spec_from_file_location(
        'audit_tq', pathlib.Path(__file__).parents[1] / 'scripts' / 'audit_test_quality.py')
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    tests = tmp_path / 'tests'; tests.mkdir()
    (tests / 'test_escape.py').write_text(
        "import unittest\n"
        "def _read(p):\n"
        "    with open(p) as f:\n"
        "        return f.read()\n"
        "class TestX(unittest.TestCase):\n"
        "    def test_src(self):\n"
        "        self.assertIn('foo', _read('x.py'))\n"
        "    def test_weak(self):\n"
        "        self.assertIsNotNone(object())\n")
    data = mod.scan(tmp_path)
    assert any('test_src' in n for n in data['T4_source_only'])
    assert any('test_weak' in n for n in data['T5_weak_only'])


def test_macd_guard_checks_macd_signal():
    from gui.enhanced_batch_analysis_methods import EnhancedBatchAnalysisMixin
    mixin = EnhancedBatchAnalysisMixin.__new__(EnhancedBatchAnalysisMixin)
    df = pd.DataFrame({'close': [1.0, 2.0], 'macd': [0.1, 0.2]})  # 无macd_signal
    out = mixin._generate_technical_signals(df, 'MACD')
    assert list(out['signal']) == [0, 0]
    df2 = pd.DataFrame({'close': [1.0, 2.0], 'macd': [0.2, 0.1],
                        'macd_signal': [0.1, 0.2]})
    out2 = mixin._generate_technical_signals(df2, 'MACD')
    assert list(out2['signal']) == [1, -1]
