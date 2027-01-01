# iter197b 行为回归:情绪量纲统一/lifecycle计数/插值假修复/symbol身份规格/
# node重定向/HTTP封顶/config路径穿越/P3 services(GUI仅代码检查+py_compile未真跑)
import asyncio
import logging
from datetime import datetime
from types import SimpleNamespace

import pandas as pd
import pytest


def _mk_data(value, score=1.0, metadata=None):
    from plugins.sentiment_data_source_interface import SentimentData
    return SentimentData(indicator_name='x', value=value, status='s', change=0,
                         signal='s', suggestion='s', timestamp=datetime.now(),
                         source='t', score=score, metadata=metadata or {})


def _stub_plugin(cls, cfg):
    p = cls.__new__(cls)
    p.is_enabled = lambda: True
    p._safe_log = lambda *a, **k: None
    p.get_config = lambda k, d=None: cfg.get(k, d)
    return p


def test_sentiment_composite_scale_unified():
    # P1: 三插件0..100分映射score/50-1后传入,构造不再抛,量纲[-1,1]
    from plugins.sentiment_data_sources.vix_sentiment_plugin import VIXSentimentPlugin
    p = _stub_plugin(VIXSentimentPlugin, {})
    p._fetch_real_vix_data_yahoo = lambda: [_mk_data(75.0)]
    r = p._fetch_raw_sentiment_data()
    assert r.success is True and r.composite_score == pytest.approx(0.5)

    from plugins.sentiment_data_sources.fmp_sentiment_plugin import FMPSentimentPlugin
    p = _stub_plugin(FMPSentimentPlugin, {'api_key': 'k', 'symbols': ['AAPL'],
                                          'max_symbols': 1, 'use_free_tier': False})
    p._fetch_real_fmp_data = lambda k, s: [_mk_data(25.0, metadata={'symbol': 'AAPL'})]
    r = p._fetch_raw_sentiment_data()
    assert r.success is True and r.composite_score == pytest.approx(-0.5)

    from plugins.sentiment_data_sources.exorde_sentiment_plugin import ExordeSentimentPlugin
    p = _stub_plugin(ExordeSentimentPlugin, {})
    p._fetch_simulated_exorde_data = lambda: [_mk_data(100.0)]
    r = p._fetch_raw_sentiment_data()
    assert r.success is True and r.composite_score == pytest.approx(1.0)


def test_lifecycle_failed_counts_and_list_receipts():
    from core.services.lifecycle_service import _inner_result_status as f
    for bad in ({'success': True, 'failed_count': 2}, {'error_count': 1},
                {'failure_count': 3}, {'failed_count': '2'},
                {'failed_count': True}, {'failed_count': -1},
                [False], [True, {'success': False}], (True, None),
                [{'failed_count': 1}]):
        assert f(bad) == 'failed', bad
    assert f({'success': True, 'failed_count': 0}) is None
    assert f([True, {'success': True}]) is None
    assert f({'status': 'completed'}) is None


def _anomaly(series, raw):
    return SimpleNamespace(anomaly_id='a1', raw_data=raw,
                           context_data={'data_series': series})


def test_interpolation_no_fake_repair():
    from core.ai.data_anomaly_detector import DataAnomalyDetector
    det = DataAnomalyDetector.__new__(DataAnomalyDetector)
    sug = SimpleNamespace(parameters={'method': 'linear'})
    # 越界索引:无实际修复不得报repaired
    ok, after, _ = det._perform_interpolation(
        _anomaly([1.0, 2.0, 3.0], {'missing_indices': [99]}), sug)
    assert ok is False and after['status'] == 'degraded'
    assert after['target_invalid'] and after['filled_count'] == 0
    # 无目标无缺失:filled=0不关异常
    ok, after, _ = det._perform_interpolation(_anomaly([1.0, 2.0], {}), sug)
    assert ok is False and after['filled_count'] == 0
    # 部分越界:披露degraded
    ok, after, _ = det._perform_interpolation(
        _anomaly([1.0, 9.0, 3.0], {'missing_indices': [1, 50]}), sug)
    assert ok is False and after['status'] == 'degraded' and after['filled_count'] == 1
    # 正常修复
    ok, after, _ = det._perform_interpolation(
        _anomaly([1.0, 9.0, 3.0], {'missing_indices': [1]}), sug)
    assert ok is True and after['status'] == 'repaired' and after['filled_count'] == 1


def _sym_plugin(cls, method, payload):
    p = cls.__new__(cls)
    p.logger = logging.getLogger('t')
    p.last_error = None
    setattr(p, method, lambda *a, **k: payload)
    return p


def test_symbol_list_identity_and_specs():
    from plugins.data_sources.crypto.coinbase_plugin import CoinbasePlugin
    rows = [
        {'id': 'BTC-USD', 'base_currency': 'BTC', 'quote_currency': 'USD',
         'status': 'online', 'base_min_size': '0.001'},  # 其余规格缺失->None
        {'id': 'ETH-USD', 'base_currency': 'ETH', 'quote_currency': 'USD',
         'status': 'online', 'base_min_size': True},  # bool规格->None披露
        {'id': 'BTC-USD', 'base_currency': 'BTC', 'quote_currency': 'EUR',
         'status': 'online'},  # 同身份冲突->整组拒绝
        {'id': '', 'base_currency': 'X', 'quote_currency': 'USD', 'status': 'online'},
    ]
    df = _sym_plugin(CoinbasePlugin, 'get_products_info', rows).get_symbol_list()
    assert list(df['symbol']) == ['ETH-USD']
    assert df.attrs['conflict_symbols'] == ['BTC-USD'] and df.attrs['degraded']
    assert df.iloc[0]['base_min_size'] is None
    assert df.attrs['missing_spec_count'] > 0 and df.attrs['invalid_spec_count'] == 1

    from plugins.data_sources.crypto.binance_plugin import BinancePlugin
    payload = {'symbols': [
        {'symbol': 'BTCUSDT', 'baseAsset': 'BTC', 'quoteAsset': 'USDT',
         'status': 'TRADING'},  # 精度缺失->None不填8
        {'symbol': 'ETHUSDT', 'baseAsset': '', 'quoteAsset': 'USDT',
         'status': 'TRADING'}]}  # base空拒绝
    df = _sym_plugin(BinancePlugin, 'get_exchange_info', payload).get_symbol_list()
    assert list(df['symbol']) == ['BTCUSDT']
    assert df.iloc[0]['base_precision'] is None and df.iloc[0]['quote_precision'] is None

    from plugins.data_sources.crypto.huobi_plugin import HuobiPlugin
    payload = {'data': [
        {'symbol': 'btcusdt', 'base-currency': 'btc', 'quote-currency': 'usdt',
         'state': 'online', 'price-precision': 2},
        {'symbol': 'btcusdt', 'base-currency': 'btc', 'quote-currency': 'usdt',
         'state': 'online', 'price-precision': 4}]}  # 规格冲突
    df = _sym_plugin(HuobiPlugin, 'get_symbols_info', payload).get_symbol_list()
    assert df.empty and df.attrs.get('error')

    from plugins.data_sources.futures.wenhua_plugin import WenhuaPlugin
    payload = {'data': [
        {'symbol': 'CU2506', 'exchange': 'SHFE'},  # 规格全缺失->None不填10/1/0.1
        {'symbol': 'CU2506', 'exchange': ''}]}  # exchange空拒绝
    df = _sym_plugin(WenhuaPlugin, 'get_instruments_info', payload).get_symbol_list()
    assert list(df['symbol']) == ['CU2506']
    assert df.iloc[0]['multiplier'] is None
    assert df.iloc[0]['price_tick'] is None
    assert df.iloc[0]['margin_rate'] is None
    assert df.iloc[0]['status'] == ''  # 不编造trading


def test_node_server_no_redirect_with_api_key(monkeypatch):
    import distributed_node.node_server as ns
    calls = []

    class Resp:
        status_code = 302
        text = 'redirect'

        def json(self):
            return {}

    def fake_post(url, **kw):
        calls.append(kw)
        return Resp()

    monkeypatch.setattr('requests.post', fake_post)
    cfg = SimpleNamespace(auto_register=True, master_host='127.0.0.1',
                          master_port=9, node_id='n1', node_name='n',
                          host='127.0.0.1', port=1, max_workers=1,
                          capabilities=[], api_key='secret')
    monkeypatch.setattr(ns, '_advertise_host', lambda c: '127.0.0.1')
    monkeypatch.setattr(ns, '_node_status', lambda c: 'active')
    assert ns.register_with_master(cfg) is False  # 3xx判失败
    assert calls and calls[0].get('allow_redirects') is False


def test_http_response_cap_streaming():
    from plugins.http_response_cap import response_json_capped

    class Big:
        encoding = 'utf-8'
        closed = False

        def iter_content(self, chunk_size=65536):
            yield b'{"a": "'
            yield b'x' * 100
            yield b'"}'

        def close(self):
            self.closed = True

    big = Big()
    with pytest.raises(ValueError):
        response_json_capped(big, cap=50)
    assert big.closed is True  # 超限关闭

    class Small:
        encoding = 'utf-8'

        def iter_content(self, chunk_size=65536):
            yield b'{"a": 1}'

        def close(self):
            pass

    assert response_json_capped(Small(), cap=50) == {'a': 1}
    # 无字节流替身回退.json()
    assert response_json_capped(SimpleNamespace(json=lambda: {'b': 2})) == {'b': 2}


def test_config_path_traversal_blocked():
    from plugins.sentiment_data_sources.config_base import create_config_file_path
    for bad in ('../../evil', 'a/b', '', '..', 'x.json', None):
        with pytest.raises(ValueError):
            create_config_file_path(bad)
    p = create_config_file_path('vix_sentiment')
    assert p.endswith('sentiment_plugins/vix_sentiment.json') or \
        p.endswith('sentiment_plugins\\vix_sentiment.json')


def test_p3_services_disclosure():
    # feature: n_features>列数保留交付+披露
    from core.services.feature_engineering import FeatureEngineer
    svc = FeatureEngineer.__new__(FeatureEngineer)
    X = pd.DataFrame({'a': [1.0, 2.0, 3.0, 4.0], 'b': [4.0, 3.0, 2.0, 1.0]})
    y = pd.Series([0, 1, 0, 1])
    selected = svc.select_features(X, y, method='correlation', n_features=10)
    assert len(selected) == 2
    assert 'partial_selection:requested=10,selected=2,available=2' in \
        svc.last_selection_error

    # smart: 双参同时传入报错披露
    from core.services.smart_recommendation_engine import SmartRecommendationEngine
    eng = SmartRecommendationEngine.__new__(SmartRecommendationEngine)
    out = asyncio.run(eng.get_recommendations(
        'u1', recommendation_type=object(), asset_type=object()))
    assert out == [] and eng.last_recommendation_status == 'conflicting_asset_type'
    assert eng.last_recommendation_error

    # enhanced: 历史按name精确过滤不串号
    import threading
    from collections import OrderedDict, deque
    from core.services.enhanced_indicator_service import EnhancedIndicatorService
    svc2 = EnhancedIndicatorService.__new__(EnhancedIndicatorService)
    svc2._lock = threading.Lock()
    r1 = SimpleNamespace(name='RSI', symbol='S', timestamp=datetime.now())
    r2 = SimpleNamespace(name='RSI_14', symbol='S', timestamp=datetime.now())
    svc2._results_cache = OrderedDict([
        ('RSI_S_fp_h', deque([r1])), ('RSI_14_S_fp_h', deque([r2]))])
    hist = svc2.get_indicator_history('RSI')
    assert [r.name for r in hist] == ['RSI']
