import math
import pandas as pd
import pytest


def test_breaker_forged_rate_limit_cannot_clear_cooldown():
    from core.risk.enhanced_circuit_breaker import EnhancedCircuitBreaker, CircuitBreakerConfig
    cb = EnhancedCircuitBreaker('t', CircuitBreakerConfig(timeout_seconds=3600, rate_limit_cooldown_seconds=0))
    cb.force_open('auth')
    assert cb.peek_can_execute() is False
    cb.record_failure('429 rate limit')
    assert cb.peek_can_execute() is False


def test_breaker_force_open_clears_old_short_cooldown():
    from core.risk.enhanced_circuit_breaker import EnhancedCircuitBreaker, CircuitBreakerConfig
    cb = EnhancedCircuitBreaker('t', CircuitBreakerConfig(timeout_seconds=3600))
    cb.force_open('x', cooldown_seconds=0)
    cb.force_open('manual long')
    assert cb.peek_can_execute() is False


def test_strict_bool_numpy_decimal():
    import numpy as np
    from decimal import Decimal
    from core.bool_parsing import strict_bool, is_valid_bool_value
    assert strict_bool(np.bool_(False), default=True) is False
    assert strict_bool(np.int64(0), default=True) is False
    assert strict_bool(Decimal(0), default=True) is False
    assert is_valid_bool_value(np.bool_(True))


def test_vectorized_identity_suffix_conflict_rejected():
    from backtest.backtest_optimizer import VectorizedBacktestEngine as V
    with pytest.raises(ValueError):
        V._validate_single_symbol(pd.DataFrame({'symbol': ['600000.SH', '600000.SZ']}))
    with pytest.raises(ValueError):
        V._validate_single_symbol(pd.DataFrame({'symbol': ['600000.SH'], 'ts_code': ['600000.SZ']}), '600000.SZ')
    with pytest.raises(ValueError):
        V._validate_single_symbol(pd.DataFrame({'symbol': ['600000.XX']}))
    V._validate_single_symbol(pd.DataFrame(
        {'symbol': ['600000.SH', '600000.SH'], 'date': ['2026-01-01', '2026-01-02']}), '600000')


def test_handle_missing_identity_not_filled():
    from data.data_loader import handle_missing_data
    out = handle_missing_data(pd.DataFrame([
        {'symbol': '600000.SH', 'Close': 10.0, 'amount': 100.0, 'feat': 1.0},
        {'symbol': None, 'Close': None, 'amount': None, 'feat': None}]))
    assert pd.isna(out.iloc[1]['symbol'])
    assert pd.isna(out.iloc[1]['Close'])
    assert pd.isna(out.iloc[1]['amount'])


def test_param_grid_no_shared_nested():
    from backtest.strategy_optimizer import ParameterGrid
    g = ParameterGrid({'a': [[1, 2]], 'b': [10, 20]}).generate()
    g[0]['a'].append(99)
    assert g[1]['a'] == [1, 2]


def test_ticker_cleaner_filters_and_partial():
    from plugins.data_sources.crypto._kline_validation import clean_ticker_df, validate_symbols_arg
    df = pd.DataFrame({'symbol': ['BTCUSDT', 'ETHUSDT', 'DOGEUSDT'],
                       'price': [100.0, float('nan'), 5.0]})
    out = clean_ticker_df(df, ['BTCUSDT', 'ETHUSDT'])
    assert list(out['symbol']) == ['BTCUSDT']
    assert out.attrs.get('partial') is True
    assert out.attrs.get('missing_symbols') == ['ETHUSDT']
    with pytest.raises(ValueError):
        validate_symbols_arg('BTCUSDT')
    bad = clean_ticker_df(pd.DataFrame({'symbol': ['ETHUSDT'], 'price': [True]}), ['BTCUSDT'])
    assert bad.empty and bad.attrs.get('error')


def test_selector_fusion_config_domain():
    from core.ai.intelligent_selection.config.selector_config import IntelligentSelectorConfig, FusionConfig
    with pytest.raises(ValueError):
        IntelligentSelectorConfig(cache_ttl=float('inf'))
    with pytest.raises(ValueError):
        IntelligentSelectorConfig(max_cache_size=-5)
    with pytest.raises(ValueError):
        FusionConfig(max_history_size=float('inf'))
    with pytest.raises(ValueError):
        FusionConfig(confidence_threshold=float('nan'))


def test_fusion_empty_no_signal_metadata():
    from core.ai.intelligent_selection.fusion_engine import PredictionFusionEngine
    r = PredictionFusionEngine().fuse_predictions([])
    assert r.metadata and r.metadata.get('no_signal') is True


def test_resource_cleanup_zero_and_error_fail():
    from backtest.resource_manager import BacktestResourceManager as ResourceManager
    for ret in ({'success': 0}, {'error': 'boom'}, 0):
        rm = ResourceManager()
        rm.register_cleanup_callback(lambda ret=ret: ret)
        assert rm.cleanup_all() is False
        assert rm.last_cleanup_errors


def test_jit_inner_typo_rejected(tmp_path):
    from backtest.jit_config_manager import JITConfigManager
    p = tmp_path / 'jit.yaml'
    p.write_text("global:\n  enabeld: true\n")
    m = JITConfigManager(str(p))
    assert m.is_jit_enabled() is False
    assert m.last_config_error
    assert m.is_cache_enabled() is False


def test_compliance_empty_user_filter_rejected(tmp_path):
    from core.risk.compliance_audit_logger import ComplianceAuditLogger, AuditRecord
    with pytest.raises(ValueError):
        AuditRecord(event_id='1', timestamp=pd.Timestamp.now().to_pydatetime(),
                    event_type=None, context=['not', 'dict'])


def test_market_service_same_code_two_markets():
    from core.services.market_service import MarketService, StockInfo, MarketType, StockType
    ms = MarketService.__new__(MarketService)
    import threading
    from collections import defaultdict
    ms._stocks = {}; ms._industry_stocks = defaultdict(set)
    ms._stock_lock = threading.RLock()
    class _M:
        total_stocks=0; active_stocks=0; cache_hits=0; cache_misses=0
    ms._market_metrics = _M()
    assert ms.add_stock(StockInfo(symbol='000001', name='上证指数', market=MarketType.SHANGHAI, stock_type=StockType.INDEX))
    assert ms.add_stock(StockInfo(symbol='000001', name='平安银行', market=MarketType.SHENZHEN, stock_type=StockType.STOCK))
    assert len(ms._stocks) == 2
    assert ms.get_stock_info('000001.SH').name == '上证指数'
    assert ms.get_stock_info('000001') is None  # 裸码歧义不猜


def test_sentiment_config_roundtrip(tmp_path):
    from plugins.sentiment_data_sources.vix_sentiment_plugin import VIXSentimentPlugin
    cfg = tmp_path / 'vix.json'
    p = VIXSentimentPlugin()
    p._config_file = str(cfg)
    assert p.save_config() is True
    loaded = p.load_config(str(cfg))
    assert loaded.get('enabled', True) is not False or not loaded.get('load_error')
    assert not getattr(p, 'load_error', None)
