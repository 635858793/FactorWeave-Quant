# -*- coding: utf-8 -*-
"""迭代53: except长尾P0簇 - CTP假空仓/账户刷新删内存/基本面落盘/云回调传播"""
from unittest.mock import MagicMock
import pytest


def _ctp():
    from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
    obj = CTPTradingInterface.__new__(CTPTradingInterface)
    obj._api = None
    obj._logged_in = False
    return obj


def test_ctp_not_logged_in_positions_none_not_empty():
    obj = _ctp()
    assert obj.get_position() is None
    assert obj.get_account() is None
    assert obj.query_positions('a1') is None  # 不是 [] 真空仓


def test_ctp_logged_in_empty_is_empty():
    from datetime import datetime
    obj = _ctp()
    obj._logged_in = True
    api = MagicMock()
    api.center.positions = {}
    obj._api = api
    obj.bound_account_id = 'a1'
    obj._session_generation = 0
    obj._session_started_at = datetime.now()
    # 快照完成信号未到不冒充空仓;就绪+同世代+新鲜后空仓才是真空仓
    assert obj.get_position() is None
    obj._position_snapshot_ready = True
    obj._position_snapshot_generation = 0
    obj._position_snapshot_at = datetime.now()
    assert obj.get_position() == {}
    assert obj.query_positions('a1') == []
    obj._position_snapshot_generation = 99  # 旧世代ready不认
    assert obj.get_position() is None


def _account_repo_failing():
    from core.trading.account_repository import AccountRepository
    repo = AccountRepository.__new__(AccountRepository)
    repo._get_database_service = MagicMock(side_effect=RuntimeError('db down'))
    return repo


def test_account_repo_raise_on_error():
    repo = _account_repo_failing()
    assert repo.get_account('a1') is None
    with pytest.raises(RuntimeError):
        repo.get_account('a1', raise_on_error=True)
    with pytest.raises(RuntimeError):
        repo.get_fund_info('a1', raise_on_error=True)


def test_refresh_account_db_failure_keeps_memory():
    from core.trading.account_manager import AccountManager
    import threading
    mgr = AccountManager.__new__(AccountManager)
    mgr._account_lock = threading.RLock()
    mgr._accounts = {'a1': object()}
    mgr.repository = MagicMock()
    mgr.repository.get_account.side_effect = RuntimeError('db down')
    assert mgr.refresh_account('a1') is False
    assert 'a1' in mgr._accounts  # DB故障不得删内存账户
    mgr.repository.get_account.assert_called_with('a1', raise_on_error=True)


def test_fundamental_save_failure_not_reported_saved():
    from core.importdata.import_execution_engine import DataImportExecutionEngine
    eng = DataImportExecutionEngine.__new__(DataImportExecutionEngine)
    eng._ensure_data_manager = lambda: None
    eng.data_manager = MagicMock()
    eng.data_manager.get_fundamental_data.return_value = {'pe': 10}
    eng._save_fundamental_data_to_database = MagicMock(return_value=False)
    cfg = MagicMock()
    assert eng._download_and_save_fundamental_data('600519', cfg) is False
    eng._save_fundamental_data_to_database = MagicMock(return_value=True)
    assert eng._download_and_save_fundamental_data('600519', cfg) is True


def test_cloud_sync_callback_failure_propagates():
    from core.services.cloud_api_service import CloudSyncManager
    svc = CloudSyncManager.__new__(CloudSyncManager)
    svc.client = MagicMock()
    svc.client.download_config.return_value = {'k': 1}
    svc.sync_callbacks = [lambda *a: (_ for _ in ()).throw(RuntimeError('apply fail'))]
    assert svc.sync_config() is False
    svc.sync_callbacks = [lambda *a: None]
    assert svc.sync_config() is True


def test_cloud_download_callback_failure_raises():
    from core.services.cloud_api_service import CloudSyncManager, SyncTask
    svc = CloudSyncManager.__new__(CloudSyncManager)
    svc.client = MagicMock()
    svc.client.download_config.return_value = {'k': 1}
    svc.sync_callbacks = [lambda *a: (_ for _ in ()).throw(RuntimeError('apply fail'))]
    task = SyncTask(task_id='t1', task_type='download', resource_type='config', resource_id='r1')
    with pytest.raises(Exception):
        svc._execute_download_task(task)


def test_freeze_cash_persist_failure_rolls_back():
    from core.trading.account_manager import AccountManager
    import threading
    mgr = AccountManager.__new__(AccountManager)
    mgr._account_lock = threading.RLock()
    acct = MagicMock(); acct.available_balance = 1000.0; acct.frozen_balance = 0.0
    mgr._accounts = {'a1': acct}
    mgr.repository = MagicMock(); mgr.repository.save_account.return_value = False
    mgr.event_bus = MagicMock()
    assert mgr.freeze_cash('a1', 300.0) is False
    assert acct.available_balance == 1000.0 and acct.frozen_balance == 0.0
    mgr.event_bus.publish.assert_not_called()


def test_ctp_no_center_positions_none():
    obj = _ctp(); obj._logged_in = True; obj._api = object()
    assert obj.get_position() is None
    assert obj.get_account() is None
    assert obj.query_positions('a1') is None


def test_udm_asset_filter_no_match_not_full_pool():
    import pandas as pd
    from core.services.unified_data_manager import UnifiedDataManager
    from core.plugin_types import AssetType
    udm = UnifiedDataManager.__new__(UnifiedDataManager)
    df = pd.DataFrame({'code': ['AAPL'], 'market': ['US']})
    out = udm._filter_stocks_by_asset_type(df, AssetType.STOCK_A)
    assert out.empty and out.attrs.get('error')


def test_risk_check_trade_amount_none_rejected():
    from core.risk_manager import RiskManager
    rm = RiskManager()
    assert rm.check_trade(1, 10, 100000) is False
    assert rm.check_trade(1, 10, 100000, amount=100000) is False
    assert rm.check_trade(1, 10, 100000, amount=5000) is True


def test_cloud_download_success_false_and_empty_list():
    from core.services.cloud_api_service import CloudAPIClient, CloudSyncManager, SyncTask
    cli = CloudAPIClient.__new__(CloudAPIClient)
    cli._make_request = lambda *a, **k: {'success': False, 'data': {'stale': 1}}
    assert cli.download_config() is None
    svc = CloudSyncManager.__new__(CloudSyncManager)
    svc.client = MagicMock(); svc.client.download_strategies.return_value = []
    seen = []
    svc.sync_callbacks = [lambda ev, d: seen.append((ev, d))]
    task = SyncTask(task_id='t', task_type='download', resource_type='strategy', resource_id='r')
    svc._execute_download_task(task)  # 空列表合法+单数别名,不抛
    assert seen and seen[0][1] == []
    svc.sync_callbacks = []
    with pytest.raises(Exception):
        svc._execute_download_task(task)  # 无回调不得假完成


def test_cache_delete_partial_failure_not_success():
    from core.services.cache_service import CacheService
    svc = CacheService.__new__(CacheService)
    svc._default_namespace = 'default'
    svc._l1_cache = MagicMock(); svc._l1_cache._cache = {'default:k': 1}
    svc._l1_cache.delete.return_value = True
    svc._l2_cache = MagicMock(); svc._l2_cache._index = {'default:k': {}}
    svc._l2_cache.delete.return_value = False
    svc._update_metrics = MagicMock()
    import threading
    svc._namespace_lock = threading.RLock(); svc._namespaces = {}
    assert svc.delete('k') is False


def test_ai_backtest_save_config_serializes():
    from core.services.ai_selection_backtest_service import (
        AISelectionBacktestService, AISelectionBacktestConfig)
    from types import SimpleNamespace
    import pandas as pd
    from datetime import datetime
    svc = AISelectionBacktestService.__new__(AISelectionBacktestService)
    svc.database_service = MagicMock()
    svc.database_service.save_backtest_result.return_value = 42
    metrics = SimpleNamespace(total_return=0.1, annualized_return=0.1, volatility=0.1,
        sharpe_ratio=1.0, max_drawdown=0.05, win_rate=0.5, profit_factor=1.2,
        calmar_ratio=1.0, sortino_ratio=1.0, beta=1.0, alpha=0.0,
        information_ratio=0.5, tracking_error=0.1, benchmark_return=0.05,
        excess_return=0.05)
    result = SimpleNamespace(backtest_config=AISelectionBacktestConfig(),
        unified_risk_metrics=metrics,
        backtest_result=pd.DataFrame({'returns': [0.01, -0.01]}),
        ai_selection_metrics={}, personalization_impact=None,
        monte_carlo_results=None, stress_test_results=None,
        factor_attribution=None, calculation_timestamp=datetime.now(),
        execution_time=1.0, total_simulations=0)
    assert svc._save_backtest_result('u1', result) is True
    svc.database_service.save_backtest_result.assert_called_once()
