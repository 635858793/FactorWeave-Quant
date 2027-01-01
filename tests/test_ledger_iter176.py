"""迭代176回归:异步缓存/SSRF钉IP/策略历史身份/信号守卫/API校验/crypto/data_loader"""
import asyncio
import math
import os
import time

import numpy as np
import pandas as pd
import pytest


def test_async_cache_write_read():
    from backtest.async_io_manager import AsyncIOManager
    m = AsyncIOManager()
    m._put_to_cache('k1', {'a': [1, 2]})
    assert 'k1' in m.cache  # 写入不NameError
    # 深拷贝隔离:改原对象不毒化缓存
    src = {'x': [1]}
    m._put_to_cache('k2', src)
    src['x'].append(99)
    assert m.cache['k2'] == {'x': [1]}


def test_ssrf_nonstandard_ip_rejected():
    from core.security.url_validator import validate_url
    for bad in ('http://2130706433/', 'http://0x7f000001/', 'http://0177.0.0.1/',
                'http://127.1/', 'http://127.0.0.1:6379/', 'http://user@8.8.8.8/'):
        ok, _ = validate_url(bad, mode='strict', dns_resolve=False)
        assert not ok, bad


def test_tongdaxin_ip_canonical_only():
    from plugins.data_sources.stock.tongdaxin_plugin import TongdaxinStockPlugin
    p = TongdaxinStockPlugin.__new__(TongdaxinStockPlugin)
    assert p._validate_ip_address('8.8.8.8')
    for bad in ('0177.0.0.1', '127.1', '2130706433', '0x7f000001', '256.1.1.1', ''):
        assert not p._validate_ip_address(bad), bad


def test_execution_history_id_semantics():
    from core.services.database_service import DatabaseService
    svc = DatabaseService.__new__(DatabaseService)
    svc.last_execution_history_error = None
    assert svc.get_execution_history('600000') is None  # 名称/字符串ID拒绝不串号
    assert svc.last_execution_history_error


def _ohlc(n=60, code=None, end='2025-06-01'):
    idx = pd.bdate_range(end=end, periods=n)
    close = 100 + np.cumsum(np.random.default_rng(1).normal(0, 0.5, n))
    df = pd.DataFrame({'date': idx, 'open': close, 'high': close + 1,
                       'low': close - 1, 'close': close, 'volume': 1000.0})
    if code:
        df['code'] = code
    return df


def test_enhanced_signal_panel_and_identity_reject():
    from core.signal.enhanced import EnhancedSignal
    es = EnhancedSignal()
    panel = pd.concat([_ohlc(code='600000'), _ohlc(code='000001')])
    assert es.calculate_signal(panel)['signal'] == 0.0
    assert es.degraded
    es2 = EnhancedSignal()
    out = es2.calculate_signals_batch(panel)
    assert (out == 0).all()
    # 身份冲突:请求600000数据000001
    es3 = EnhancedSignal()
    assert es3.calculate_signal(_ohlc(code='000001'), symbol='600000')['signal'] == 0.0


def test_enhanced_signal_stale_disclosed_not_silent():
    from core.signal.enhanced import EnhancedSignal
    es = EnhancedSignal()
    r = es.calculate_signal(_ohlc(end='2020-01-01', code='600000'))
    assert es.degraded and es.last_error == 'stale_data'


def test_optimize_signal_bad_values():
    from signals.signal_generation import optimize_signal_generation
    df = _ohlc()
    df['signal'] = 1
    df['buy_prob'] = 0.6; df['sell_prob'] = 0.2; df['hold_prob'] = 0.2
    df['volatility_20d'] = 0.02
    df.loc[df.index[5], 'volatility_20d'] = np.nan
    out = optimize_signal_generation(df.copy())
    assert out.attrs.get('partial') or out.attrs.get('degraded')
    with pytest.raises((ValueError, TypeError)):
        bad = df.copy(); bad['volatility_20d'] = True
        optimize_signal_generation(bad)


def test_risk_limit_validation():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    mon = EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    mon.last_monitor_error = None
    assert mon._get_metric_history('var', limit=-1) is None
    assert mon._get_metric_history('var', limit=10**9) is None
    assert mon.last_monitor_error


def test_strategy_signal_gates():
    from core.strategy.base_strategy import StrategySignal, SignalType
    from datetime import datetime
    base = dict(timestamp=datetime.now(), signal_type=SignalType.BUY,
                confidence=0.5, reason='t')
    with pytest.raises((ValueError, TypeError)):
        StrategySignal(strategy_name='s', price=-1, **base)
    with pytest.raises((ValueError, TypeError)):
        StrategySignal(strategy_name='', price=10, **base)
    ok = StrategySignal(strategy_name='s', price=10,
                        stop_loss=9, take_profit=12, **base)
    ok.price = -5  # 构造后篡改
    with pytest.raises((ValueError, TypeError)):
        ok.to_dict()


def test_ultra_cleanup_receipt():
    from backtest.ultra_performance_optimizer import UltraPerformanceOptimizer
    opt = UltraPerformanceOptimizer.__new__(UltraPerformanceOptimizer)
    import threading
    opt._backend_lock = threading.RLock()
    opt._cleanup_pending = set()
    opt._disposed = False
    assert opt.cleanup() is True
    assert opt._disposed is True


def test_crypto_symbols_string_rejected():
    from plugins.data_sources.crypto.crypto_universal_plugin import CryptoUniversalPlugin
    p = CryptoUniversalPlugin.__new__(CryptoUniversalPlugin)
    p.last_error = None
    import logging
    p.logger = logging.getLogger('t')
    df = p.get_real_time_price(symbols='BTC')
    assert df.empty and df.attrs.get('error') == 'symbols_must_be_list'


def test_data_loader_filled_categorical_counted():
    from data.data_loader import handle_missing_data
    df = pd.DataFrame({'close': [1.0, 2.0, 3.0],
                       'industry': ['bank', None, None]})
    out = handle_missing_data(df)
    assert out.attrs.get('filled_categorical_cells', 0) >= 1
    assert out.attrs.get('degraded')


def test_data_loader_content_hash_not_mtime(tmp_path):
    from data.data_loader import load_stock_data
    f = tmp_path / 's.csv'
    rows = '\n'.join(f'2025-01-{d:02d},10,11,9,{10+d*0.01:.2f},1000' for d in range(1, 29))
    f.write_text('date,open,high,low,close,volume\n' + rows + '\n')
    a = load_stock_data(str(f))
    st = os.stat(f)
    rows2 = '\n'.join(f'2025-01-{d:02d},20,21,19,{20+d*0.01:.2f},1000' for d in range(1, 29))
    f.write_text('date,open,high,low,close,volume\n' + rows2 + '\n')
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))  # 同mtime同size改内容
    b = load_stock_data(str(f))
    assert float(b['close'].iloc[0]) != float(a['close'].iloc[0])


def test_memory_cache_int_ttl():
    from core.services.cache_service import MemoryCache, CacheConfig
    c = MemoryCache(CacheConfig())
    assert c.set('k', 123, ttl=60)
    assert c.get('k') == 123
    assert not c.set('k2', 1, ttl=True)


def test_api_validation_400s():
    from fastapi.testclient import TestClient
    import api_server
    client = TestClient(api_server.app, raise_server_exceptions=False,
                        headers={'X-API-Key': api_server.API_KEY})
    rows = [{'date': f'2025-01-{d:02d}', 'open': 10, 'high': 11, 'low': 9,
             'close': 10 + d * 0.01, 'volume': 1000, 'signal': 1, 'code': '999999'}
            for d in range(1, 29)]
    r = client.post('/api/backtest', json={'data': rows, 'code': '600000'})
    assert r.status_code == 400, r.text  # 身份不一致
    rows2 = [dict(x, code='600000') for x in rows]
    r = client.post('/api/backtest', json={'data': rows2, 'code': '600000',
                                           'initial_capital': True})
    assert r.status_code == 400
    r = client.post('/api/backtest', json={'data': rows2, 'price_col': 'nope'})
    assert r.status_code == 400
    r = client.post('/api/backtest', json={
        'portfolio_mode': True,
        'portfolio_data': {'600000': rows2},
        'portfolio_weights': {'600000': 0.5, '000001': 0.5},
        'initial_capital': True})
    assert r.status_code == 400
    r = client.post('/api/ai/select_stocks', json={
        'stock_data': [{'pe': 10}], 'criteria': {'pe_min': 'abc'}})
    assert r.status_code in (400, 422)
    r = client.post('/api/analyze', json={'stock_code': ['600000']})
    assert r.status_code == 400
