# 迭代87回归: 消费层UNKNOWN去重/改单继承/cover/情绪假活/降级标记
import math
from types import SimpleNamespace
import pandas as pd
import pytest


def test_close_short_maps_cover_and_strips_internal_metadata():
    from core.trading.signal_adapters import SignalToOrderConverter
    from analysis.pattern_base import SignalType
    sig = SimpleNamespace(signal_type=SignalType.CLOSE_SHORT, position_size=100,
                          price=10.0, metadata={'stock_code': '600519',
                          'reserved_amount': 999, 'exchange_order_id': 'X1'},
                          strategy_name='s', confidence=0.5, stop_loss=None)
    req = SignalToOrderConverter.convert(sig, 's')
    assert req.order_type.value == 'cover'
    assert 'reserved_amount' not in req.metadata
    assert 'exchange_order_id' not in req.metadata


def test_convert_strategy_signal_rejects_fabricated_volume():
    from core.trading.signal_adapters import convert_strategy_to_trading_signal
    sig = SimpleNamespace(metadata={}, strategy_name='s', confidence=0.5,
                          stop_loss=None, take_profit=None, position_size=None,
                          signal_type='buy', timestamp=None, price=10.0, reason='')
    with pytest.raises(ValueError):
        convert_strategy_to_trading_signal(sig, symbol='600519')
    sig.position_size = 100
    with pytest.raises(ValueError):
        convert_strategy_to_trading_signal(sig, symbol='')


def test_win_rate_no_closed_trades_none():
    from backtest.backtest_optimizer import ParallelBacktestEngine
    df = pd.DataFrame({'position': [0, 0], 'capital': [100.0, 100.0]})
    assert ParallelBacktestEngine._closed_trade_win_rate(df) is None


def test_enhanced_risk_nan_price_not_passed():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    m = EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    m._current_positions = []
    r = m.check_order_risk({'stock_code': '600519', 'price': float('nan'),
                            'quantity': 100, 'order_type': 'buy'})
    assert r['passed'] is False


def test_ai_prediction_short_kdata_insufficient():
    from core.services.ai_prediction_service import AIPredictionService
    s = AIPredictionService.__new__(AIPredictionService)
    df = pd.DataFrame({'close': [10.0], 'volume': [100]})
    with pytest.raises(ValueError):
        s._pattern_feature_dict(df)


def test_sentiment_fetch_not_none():
    from plugins.sentiment_data_sources.base_sentiment_plugin import BaseSentimentPlugin
    from plugins.sentiment_data_source_interface import SentimentResponse
    from datetime import datetime

    class P(BaseSentimentPlugin):
        def get_available_indicators(self):
            return []
        def _fetch_raw_sentiment_data(self, **kw):
            return SentimentResponse(success=True, data=[],
                                     composite_score=0.1, update_time=datetime.now())
    p = P()
    r = p.fetch_sentiment_data()
    assert r is not None and r.success is True


def test_momentum_confidence_no_keyerror():
    from plugins.strategies.trend_following import MomentumStrategy
    s = MomentumStrategy.__new__(MomentumStrategy)
    data = pd.DataFrame({'close': [10.0] * 30})
    mom = pd.Series([0.01] * 30)
    rsi = pd.Series([20.0] * 30)
    assert 0 <= s.calculate_confidence(data, 29, mom, rsi) <= 0.9
    assert s.calculate_confidence(data, 29) == 0.0


def test_router_unmeasured_quality_not_filtered():
    from core.services.intelligent_data_router import DataSourceMetrics
    m = DataSourceMetrics(plugin_id='p')
    m.update_metrics(0.1, True)  # 不传quality
    assert m.quality_measured is False
    m.update_metrics(0.1, True, quality_score=0.9)
    assert m.quality_measured is True


def test_denormalize_nan_rejected():
    from core.services.strategy_service import StrategyService
    import numpy as np
    s = StrategyService.__new__(StrategyService)
    with pytest.raises(ValueError):
        s._denormalize_params(np.array([float('nan')]), {'a': {'min': 0, 'max': 1}})


def test_backtest_disposed_refused():
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    e = UnifiedBacktestEngine.__new__(UnifiedBacktestEngine)
    e._disposed = True
    with pytest.raises(RuntimeError):
        e.run_backtest(pd.DataFrame({'close': [1.0], 'signal': [0]}))
