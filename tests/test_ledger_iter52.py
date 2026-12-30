# -*- coding: utf-8 -*-
"""迭代52: T4S登记表校验 + order查询簇错误标记"""
import json
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]


def test_static_guard_registry_subset_and_cap():
    reg = json.loads((ROOT / 'tests/test_quality_static_guards.json').read_text())
    base = json.loads((ROOT / 'tests/test_quality_baseline.json').read_text())
    t4 = set(base['categories']['T4_source_only'])
    ids = [e['nodeid'] for e in reg['entries']]
    assert len(ids) == len(set(ids)) == 90
    assert set(ids) <= t4  # 登记不移除基线
    assert len(ids) <= reg['cap'] == 90
    for e in reg['entries']:
        assert e['class'] == 'S' and e['why_static'] and e['review_by'] >= '2026-12-30'


def _repo_with_failing_db():
    from core.trading.order_repository import OrderRepository
    repo = OrderRepository.__new__(OrderRepository)
    repo.cache = MagicMock()
    repo.cache.get.return_value = None
    repo.last_query_error = None
    container = MagicMock()
    container.resolve.side_effect = RuntimeError('db down')
    repo.service_container = container
    return repo


def test_order_repo_query_failure_marked_not_empty():
    repo = _repo_with_failing_db()
    assert repo.get_order('X1', use_cache=False) is None
    assert repo.last_query_error and 'db down' in repo.last_query_error
    try:
        repo.get_order('X1', use_cache=False, raise_on_error=True)
        assert False, 'should raise'
    except RuntimeError:
        pass
    from core.plugin_types import AssetType
    assert repo.get_order_fills('X1', AssetType.STOCK_A) == []
    assert repo.last_query_error
    from core.trading.order_models import OrderQuery
    assert repo.get_order_statistics(OrderQuery()) == {}
    assert repo.last_query_error
    assert repo.get_orders_by_stock('600519') == []
    assert repo.last_query_error


def test_order_service_query_failure_marked():
    from core.trading.order_service import OrderService
    from core.trading.order_models import OrderQuery
    svc = OrderService.__new__(OrderService)
    svc.last_query_error = None
    svc.repository = MagicMock()
    svc.repository.query_orders.side_effect = RuntimeError('db down')
    assert svc.query_orders(OrderQuery()) == []
    assert svc.last_query_error and 'db down' in svc.last_query_error
    svc.repository.query_orders.side_effect = None
    svc.repository.query_orders.return_value = []
    assert svc.query_orders(OrderQuery()) == []
    assert svc.last_query_error is None  # 真空与故障区分


def test_ai_risk_empty_data_highest():
    from core.services.ai_selection_risk_control_service import AISelectionRiskControlService
    svc = AISelectionRiskControlService.__new__(AISelectionRiskControlService)
    svc._database_service = None
    assert svc._assess_market_risk(['600519'], None) == 1.0
    assert svc._assess_liquidity_risk(['600519'], None) == 1.0
    assert svc._assess_concentration_risk(['600519'] * 20, None) == 1.0


def test_task_scheduler_inner_failure_propagates():
    from core.services.task_scheduler import TaskScheduler
    sch = TaskScheduler.__new__(TaskScheduler)
    sch.task_executors = {'f': lambda data: {'success': False, 'error': 'boom'},
                          'g': lambda data: False, 'h': lambda data: {'ok': 1}}
    for name in ('f', 'g'):
        task = MagicMock(); task.task_function = name; task.task_data = {}
        ok, _, err = sch._run_task_function(task)
        assert ok is False and err
    task = MagicMock(); task.task_function = 'h'; task.task_data = {}
    assert sch._run_task_function(task)[0] is True
