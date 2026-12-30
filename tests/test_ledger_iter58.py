"""迭代58: 清缓存扫实际键/推荐typed与恒空/训练假成功。"""
import asyncio
import types


class _FakeUnified:
    def __init__(self):
        self.store = {}

    def set(self, k, v, ttl=None, namespace=None):
        self.store[(namespace, k)] = v
        return True

    def get(self, k, namespace=None):
        return self.store.get((namespace, k))

    def delete(self, k, namespace=None):
        return self.store.pop((namespace, k), None) is not None

    def get_namespace_keys(self, ns):
        return [k for (n, k) in self.store if n == ns]

    def clear_namespace(self, ns):
        keys = self.get_namespace_keys(ns)
        for k in keys:
            del self.store[(ns, k)]
        return len(keys)


def _kline_repo():
    from core.data.repository import KlineRepository
    repo = KlineRepository.__new__(KlineRepository)
    repo._cache = {}
    repo._unified_cache = _FakeUnified()
    repo._cache_namespace = 'kline_repository'
    repo.logger = types.SimpleNamespace(
        debug=lambda *a: None, info=lambda *a: None,
        warning=lambda *a: None, error=lambda *a: None)
    return repo


def test_kline_clear_scans_actual_keys():
    repo = _kline_repo()
    repo._unified_cache.set('stock_a_600000_D_None_None_365', object(),
                            namespace='kline_repository')
    assert repo.get_cached_symbols() == ['600000']
    assert repo.clear_cache() == 1
    assert repo.get_cached_symbols() == []


def test_kline_refresh_and_delete_actual():
    repo = _kline_repo()
    for code in ('600000', '000001'):
        repo._unified_cache.set(f'stock_a_{code}_D_None_None_365', object(),
                                namespace='kline_repository')
    assert repo.refresh_data(stock_code='600000') == 1
    assert repo.get_cached_symbols() == ['000001']


def test_data_service_clear_exact_type_no_substring():
    from core.services.data_service import DataService
    svc = DataService.__new__(DataService)
    import threading
    svc._cache_lock = threading.Lock()
    svc._cache_metadata = {}
    svc._cache_namespace = 'data_service'
    svc._unified_cache = _FakeUnified()
    svc._unified_cache.set('stock_a|sector_fund_flow|600000|D||', 1, namespace='data_service')
    svc._unified_cache.set('stock_a|fund_flow|600000|D||', 1, namespace='data_service')
    dt = types.SimpleNamespace(value='fund_flow')
    assert svc.clear_cache(dt) == 1
    assert svc._unified_cache.get_namespace_keys('data_service') == [
        'stock_a|sector_fund_flow|600000|D||']


def test_smart_content_similarity_not_capped_01():
    from core.services.smart_recommendation_engine import (
        ContentItem, RecommendationType, SmartRecommendationEngine)
    eng = SmartRecommendationEngine.__new__(SmartRecommendationEngine)
    item = ContentItem(item_id='600000', item_type=RecommendationType.STOCK_A,
                       title='t', tags=['a'], categories=[])
    score = eng._calculate_content_similarity({'tag_a': 10.0}, item)
    assert score == 1.0 and score > eng.__dict__.get('similarity_threshold', 0.1)


def test_smart_train_empty_matrix_not_trained():
    from core.services.smart_recommendation_engine import SmartRecommendationEngine
    eng = SmartRecommendationEngine.__new__(SmartRecommendationEngine)
    eng._training_active = False
    eng._model_trained = False
    eng.interactions = []
    eng.user_item_matrix = None
    asyncio.run(eng._train_models())
    assert eng._model_trained is False
    assert eng.last_train_error


def test_hybrid_signal_fields_not_neutralized():
    from core.services.hybrid_recommendation_engine import HybridRecommendationEngine, RecommendationFusionEngine
    eng = HybridRecommendationEngine.__new__(HybridRecommendationEngine)
    sig = types.SimpleNamespace(
        stock_code='600000', score=0.9, strength=0.8,
        reasoning={'summary': '强势'}, signal_type='BUY',
        risk_level='HIGH', target_price=None, stop_loss=None, take_profit=None)
    d = eng._convert_signal_to_dict(sig)
    assert d['risk_level'] == 'HIGH' and d['signal_type'] == 'BUY'
    assert d['reasoning'] == '强势'
    fusion = RecommendationFusionEngine.__new__(RecommendationFusionEngine)
    recs = fusion._convert_bettafish_signals_to_recommendations([d])
    assert recs[0]['recommendation_type'] == 'BUY'
    # HIGH风险折扣真实生效:同强度LOW分更高
    low = dict(d, risk_level='LOW')
    assert fusion._calculate_score_from_signal(d) < fusion._calculate_score_from_signal(low)
    # 未知风险不落MEDIUM
    unk = dict(d, risk_level=None, metadata={})
    med = dict(d, risk_level='MEDIUM')
    assert fusion._calculate_score_from_signal(unk) < fusion._calculate_score_from_signal(med)


def test_adj_types_exception_not_shrunk_to_none():
    from core.importdata.import_execution_engine import DataImportExecutionEngine
    eng = DataImportExecutionEngine.__new__(DataImportExecutionEngine)
    eng._real_data_provider_initialized = True
    eng.real_data_provider = types.SimpleNamespace(
        _get_plugin_adjustment_types=lambda ds=None: (_ for _ in ()).throw(RuntimeError('boom')))
    assert eng._get_plugin_adjustment_types('x') == ['none', 'qfq', 'hfq']
    assert eng.last_adj_types_error == 'boom'


def test_stock_list_failure_marker():
    from core.data.repository import StockRepository
    repo = StockRepository.__new__(StockRepository)
    repo.logger = types.SimpleNamespace(
        debug=lambda *a: None, info=lambda *a: None,
        warning=lambda *a: None, error=lambda *a: None)
    repo.data_manager = types.SimpleNamespace(
        get_stock_list=lambda market=None: (_ for _ in ()).throw(RuntimeError('db down')))
    repo.is_connected = lambda: True
    assert repo.get_stock_list() == []
    assert repo.last_stock_list_error == 'db down'


def test_ui_stale_cache_marked():
    from core.ui_integration.ui_business_logic_adapter import UIBusinessLogicAdapter
    ad = types.SimpleNamespace()
    import threading
    from datetime import datetime, timedelta
    ad._cache = {'k': 'old'}
    ad._cache_expiry = {'k': datetime.now() - timedelta(hours=1)}
    ad._cache_duration = timedelta(minutes=5)
    out = UIBusinessLogicAdapter._get_cached_or_fetch(ad, 'k', lambda: (_ for _ in ()).throw(RuntimeError('down')))
    assert out == 'old' and ad._cache_stale['k'] is True
    assert ad.last_fetch_error == 'down'


def test_trend_failure_none_not_neutral():
    import pandas as pd
    from core.stop_loss import AdaptiveStopLoss
    calc = object.__new__(AdaptiveStopLoss)
    calc.get_param = lambda k: 5
    assert calc._calculate_trend(pd.DataFrame({'close': [float('nan')] * 3})) is None
