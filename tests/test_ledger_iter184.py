"""iter184 行为回归：异步死锁/聚合跨票/基本面假满分/直构绕校验/回执假成功长尾。"""
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_resource_allocate_no_deadlock_and_negative_rejected():
    from core.async_management.enhanced_async_manager import (
        ResourceManager, ResourceRequirement)
    rm = ResourceManager()
    req = ResourceRequirement(cpu_cores=1, memory_mb=128, disk_mb=0,
                              network_mbps=0, gpu_memory_mb=0)
    out = {}
    t = threading.Thread(
        target=lambda: out.setdefault('ok', rm.allocate_resources('t1', req)))
    t.start(); t.join(timeout=5)
    assert not t.is_alive() and out.get('ok') is True
    bad = ResourceRequirement(cpu_cores=-100, memory_mb=-99999, disk_mb=0,
                              network_mbps=0, gpu_memory_mb=0)
    assert rm.can_allocate(bad) is False
    assert rm.allocate_resources('t2', bad) is False


def test_signal_aggregator_no_cross_symbol_replace():
    from core.events.aggregators import SignalAggregator
    agg = SignalAggregator(window_ms=60000, max_signals=100)
    s1 = SimpleNamespace(symbol='000001.SZ', signal_type='buy', strength=0.5,
                         strategy_id='s')
    s2 = SimpleNamespace(symbol='600000.SH', signal_type='buy', strength=0.9,
                         strategy_id='s')
    agg.add_signal(SimpleNamespace(signals=[s1], strategy_id='s'))
    agg.add_signal(SimpleNamespace(signals=[s2], strategy_id='s'))
    result = agg.flush()
    symbols = {getattr(s, 'symbol', None) for s in result.events} \
        if result is not None else set()
    assert {'000001.SZ', '600000.SH'} <= symbols


def test_fundamental_bool_pe_and_low_coverage_not_excellent():
    from core.fundamental_data.stock_fundamental_data import StockFundamentalData
    d = StockFundamentalData('600000.SH', {'pe_ratio': True})
    score = d.get_score()
    assert score is None or score < 100
    d2 = StockFundamentalData('600000.SH', {'market_cap': 1e12})
    assert d2.get_score() is None  # 覆盖率不足未评估,不假满分


def test_fundinfo_direct_construct_validated():
    from core.trading.account_models import FundInfo
    with pytest.raises(ValueError):
        FundInfo(account_id='', total_balance=float('inf'),
                 available_balance=1e9, frozen_balance=-5, market_value=0,
                 total_assets=0, profit_loss=0, profit_loss_ratio=0,
                 margin_used=0, margin_available=0, maintenance_margin=0,
                 update_time=datetime.now() + timedelta(days=365))
    ok = FundInfo(account_id='a1', total_balance=1000, available_balance=800,
                  frozen_balance=200, market_value=0, total_assets=1000,
                  profit_loss=0, profit_loss_ratio=0, margin_used=0,
                  margin_available=0, maintenance_margin=0,
                  update_time=datetime.now())
    assert ok.account_id == 'a1'


def test_analysis_nan_strength_not_hold_half():
    from core.business.analysis_manager import AnalysisManager
    from core.business.analysis_manager import TechnicalSignal
    am = AnalysisManager.__new__(AnalysisManager)
    import logging; am.logger = logging.getLogger('t')
    sig = lambda st: TechnicalSignal('buy', st, 'rsi', 'x', datetime.now())
    assert am._generate_recommendation([sig(float('nan'))]) == ('unknown', 0.0)
    assert am._generate_recommendation([sig(True)])[0] != 'strong_buy'


def test_metrics_repository_limit_and_cleanup_domain(tmp_path):
    from core.metrics.repository import MetricsRepository
    repo = MetricsRepository(str(tmp_path / 'm.db'))
    assert repo.store_metric('cpu', 1.0) is True
    assert repo.store_metric('cpu', float('nan')) is False
    assert repo.store_metric('cpu', True) is False
    with pytest.raises((ValueError, TypeError)):
        repo.query_metrics('cpu', limit=-1)
    with pytest.raises((ValueError, TypeError)):
        repo.cleanup_old_data(days=-3650)
    assert len(repo.query_metrics('cpu')) == 1


def test_app_metrics_false_string_not_success():
    from core.metrics.app_metrics_service import ApplicationMetricsService
    svc = ApplicationMetricsService.__new__(ApplicationMetricsService)
    svc.__init__()
    try:
        svc.record_operation('op', 0.1, success='false')
        m = svc.get_metrics('op')
        assert m['success_rate'] < 1.0
    finally:
        svc.dispose() if hasattr(svc, 'dispose') else None


def test_singleton_dict_failure_receipt_retries():
    from core.services.singleton_protection import ensure_single_initialization
    calls = {'n': 0}

    @ensure_single_initialization('iter184_probe')
    def init():
        calls['n'] += 1
        return {'success': False} if calls['n'] == 1 else {'success': True}

    init(); init(); init()
    assert calls['n'] == 2  # 失败可重试,成功后不再执行


def test_available_strategies_copy_not_live():
    from plugins.strategies.custom_strategy_plugin import get_available_strategies
    a = get_available_strategies()
    a['evil'] = object()
    assert 'evil' not in get_available_strategies()


def test_legacy_adapter_false_string_not_connected():
    from core.services.legacy_datasource_adapter import LegacyDataSourceAdapter
    legacy = SimpleNamespace(connect=lambda: 'false',
                             disconnect=lambda: {'success': False},
                             is_connected=lambda: 'false')
    ad = LegacyDataSourceAdapter(legacy, 'sina')
    assert ad.connect() is False
    assert ad.is_connected() is False


def test_preprocessing_ticker_not_cross_fill():
    import pandas as pd
    from data.data_preprocessing import optimize_data_quality
    df = pd.DataFrame({'ticker': ['600000.SH', '000001.SZ'],
                       'date': ['2026-01-01', '2026-01-02'],
                       'feat': [111.0, float('nan')]})
    frame = optimize_data_quality(df.copy())
    row = frame[frame['ticker'] == '000001.SZ']
    assert row['feat'].isna().all() or (row['feat'] != 111.0).all()


def test_thread_pool_failed_init_not_bricked():
    from core.performance import thread_pool_manager as tpm
    tpm.UnifiedThreadPoolManager._instance = None
    tpm.UnifiedThreadPoolManager._initialized = False
    with pytest.raises((ValueError, TypeError)):
        tpm.UnifiedThreadPoolManager(max_workers=0)
    mgr = tpm.UnifiedThreadPoolManager(max_workers=2)
    assert getattr(mgr, '_executor', None) is not None
    mgr.shutdown() if hasattr(mgr, 'shutdown') else None
    tpm.UnifiedThreadPoolManager._instance = None
    tpm.UnifiedThreadPoolManager._initialized = False


def test_event_filter_missing_identity_fail_closed():
    from core.events.types import EventFilter
    f = EventFilter(strategy_ids=['s1'])
    assert f.matches(SimpleNamespace()) is False


def test_selection_scores_domain():
    from core.selection_strategies.selection_strategy_base import (
        SelectionResult)
    with pytest.raises((ValueError, TypeError)):
        SelectionResult(symbol='', score=150)
