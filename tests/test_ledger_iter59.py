"""iter59: 缺失填0排名/策略列表故障/推荐typed/板块占位 回归(行为化)"""
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest


def _perf(**kw):
    base = dict(total_return=0.1, annual_return=0.1, sharpe_ratio=1.0,
                max_drawdown=0.05, win_rate=0.5, profit_factor=1.2)
    base.update(kw)
    return SimpleNamespace(**base)


def test_evaluate_missing_drawdown_not_full_marks():
    from core.services.strategy_service import StrategyService
    svc = StrategyService.__new__(StrategyService)
    assert svc._evaluate_performance(_perf(max_drawdown=None), 'max_drawdown') is None
    assert svc._evaluate_performance(_perf(max_drawdown=0.05), 'max_drawdown') == -0.05
    assert svc._evaluate_performance(_perf(total_return=None), 'total_return') is None
    assert svc._evaluate_performance(_perf(total_return=float('nan')), 'total_return') is None
    assert svc._evaluate_performance(_perf(total_return=float('inf')), 'total_return') is None
    with pytest.raises(ValueError):
        svc._evaluate_performance(_perf(), 'sharpe_typo')


def test_list_strategies_fault_none_not_empty():
    from core.services.database_service import DatabaseService
    svc = DatabaseService.__new__(DatabaseService)
    svc.get_connection = MagicMock(side_effect=RuntimeError('db down'))
    assert svc.list_strategies() is None
    assert 'db down' in svc.last_list_strategies_error
    assert svc.get_execution_history(1, 10) is None


def test_sector_flow_placeholder_attrs():
    from core.services.sector_fund_flow_service import SectorFundFlowService
    svc = SectorFundFlowService.__new__(SectorFundFlowService)
    svc.error_occurred = MagicMock()
    df = svc.get_sector_flow_history('半导体')
    assert df.empty and df.attrs['status'] == 'not_implemented'
    df2 = svc.get_concept_flow_history('AI')
    assert df2.attrs['status'] == 'not_implemented'


def test_sector_cache_hit_no_crash():
    from core.services.sector_fund_flow_service import SectorFundFlowService
    svc = SectorFundFlowService.__new__(SectorFundFlowService)
    svc.config = SimpleNamespace(enable_cache=True, cache_duration_minutes=5)
    svc._cache_namespace = 'sector'
    cached = pd.DataFrame({'板块名称': ['半导体'], '净流入': [1.0]})
    svc._unified_cache = MagicMock()
    svc._unified_cache.get.return_value = cached
    svc.error_occurred = MagicMock(); svc.data_updated = MagicMock()
    out = svc.get_sector_flow_rank('今日')
    assert len(out) == 1 and out.attrs['source'] == 'cache'
    assert svc._is_cache_valid('k') is True


def test_hybrid_partial_and_error_status():
    from core.services.hybrid_recommendation_engine import HybridRecommendationEngine
    eng = HybridRecommendationEngine.__new__(HybridRecommendationEngine)
    eng.traditional_engine = None
    eng.bettafish_agent = None
    eng._get_cached_traditional_recommendations = MagicMock(
        side_effect=lambda *a, **k: asyncio.sleep(0, result=None))
    eng._get_cached_bettafish_signals = MagicMock(
        side_effect=lambda *a, **k: asyncio.sleep(0, result=None))
    items, status, err = asyncio.run(
        eng._get_traditional_recommendations('u', {}, []))
    assert items == [] and status == 'unavailable' and err
    items, status, err = asyncio.run(
        eng._get_bettafish_recommendations('u', [], {}))
    assert items == [] and status == 'unavailable' and err


def test_smart_status_reset_and_error():
    from core.services.smart_recommendation_engine import SmartRecommendationEngine
    eng = SmartRecommendationEngine.__new__(SmartRecommendationEngine)
    eng.last_recommendation_status = 'error'
    eng.last_recommendation_error = 'old'
    eng._subroute_errors = []
    eng.recommendation_stats = {'cache_hits': 0, 'cache_misses': 0}
    eng._model_trained = True
    eng._get_cached_recommendations = lambda k: []
    async def boom(*a, **k):
        eng._subroute_errors.append('cf:down')
        return []
    eng._generate_recommendations = boom
    eng._cache_recommendations = lambda k, r: None
    eng._update_recommendation_stats = lambda t: None
    out = asyncio.run(eng.get_recommendations('u1'))
    assert out == []
    assert eng.last_recommendation_status == 'error'
    assert 'cf:down' in eng.last_recommendation_error


def test_disabled_plugin_not_available_via_center():
    from core.plugin_center import PluginCenter, PluginStatus
    center = PluginCenter.__new__(PluginCenter)
    center.plugin_status = {'p1': PluginStatus.ACTIVE}
    center.plugin_health = {}
    center.health_check_interval = 300
    center.data_source_plugins = {'p1': SimpleNamespace(enabled=False)}
    center.plugin_manager = None
    assert center._is_plugin_available('p1') is False
    assert center.plugin_status['p1'] == PluginStatus.DISABLED


def test_normalize_fund_empty_dict_rejected():
    from core.trading.account_manager import AccountManager
    mgr = AccountManager.__new__(AccountManager)
    acct = SimpleNamespace(account_id='a1')
    assert mgr._normalize_broker_fund(acct, {}) is None
    assert mgr._normalize_broker_fund(acct, {'is_simulated': True,
                                             'total_assets': 100}) is None
    ok = mgr._normalize_broker_fund(acct, {'total_assets': 100,
                                           'available_balance': 50})
    assert ok is not None and ok.total_assets == 100
