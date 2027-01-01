"""迭代143 回归:错边止损/回执洗白/身份核对/禁用复活/预算绕过。"""
import math
import pandas as pd
import pytest


def test_wrong_side_stop_degrades():
    from core.trading.position_risk_monitor import PositionRiskMonitor
    m = PositionRiskMonitor.__new__(PositionRiskMonitor)
    m._disposed = False; m.last_degraded = None; m.last_components = []
    class Stub:
        last_components = []; last_degraded = None
        def calculate_stop_price(self, k, p, info): return 11.0
        def get_param(self, k, d=None): return 0.02
    m._stop_loss = Stub(); m._take_profit = None
    dates = pd.date_range(end=pd.Timestamp.now().normalize(), periods=30)
    df = pd.DataFrame({'date': dates, 'code': ['600000']*30,
                      'open': 10.0, 'high': 10.5, 'low': 9.5, 'close': 10.0, 'volume': 100})
    out = m.get_dynamic_stop_price('600000', 10.0, position=100, data=df)
    assert out == pytest.approx(9.8)
    df2 = df.copy(); df2['code'] = '999999'
    assert m._kdata_usable(df2, '600000') is False
    assert m.get_dynamic_stop_price('600000', 10.0, position=0, data=df) == 0.0


def test_validate_data_fake_valid_rejected():
    from core.strategy.builtin_strategies import MAStrategy
    s = MAStrategy()
    df = pd.DataFrame({'open': [10, 10], 'high': [9, 9], 'low': [11, 11],
                       'close': [10, 10], 'volume': [1, 1]}, index=['aaa', 'bbb'])
    ok, errs = s.validate_data(df)
    assert not ok and errs
    assert s.set_parameter('short_period', 100) is False  # short>=long跨字段拒绝
    assert s.get_parameter('short_period') == 5


def test_parameter_grid_nan_cap_rejected():
    from backtest.strategy_optimizer import ParameterGrid
    with pytest.raises(ValueError):
        ParameterGrid({'a': [1, 2]}).generate(float('nan'))
    with pytest.raises(ValueError):
        ParameterGrid({'a': {'values': 'abc'}}).generate(10)


def test_benchmark_identity_and_impact():
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    b = ExecutionBenchmarks()
    df = pd.DataFrame({'code': [None, None]})
    assert b._identity_bad(df, '600000') is True
    r = b.calculate_market_impact(1e-308, 1e308, 10**18, 1)
    assert r['market_impact'] is None
    assert b.calculate_execution_deviation(True, True) is None


def test_exorde_empty_emotions_no_success_data():
    from plugins.sentiment_data_sources.exorde_sentiment_plugin import ExordeSentimentPlugin
    p = ExordeSentimentPlugin.__new__(ExordeSentimentPlugin)
    p.get_config = lambda k, d=None: d
    assert p._create_sentiment_data_from_emotions({k: 0.0 for k in
        ('joy','anger','fear','sadness','surprise','disgust','trust','anticipation')}, 'x') == []
    assert p._create_sentiment_data_from_emotions({'joy': 2.0}, 'x') == []


def test_sentiment_initialize_disabled_syncs():
    from plugins.sentiment_data_sources.exorde_sentiment_plugin import ExordeSentimentPlugin
    p = ExordeSentimentPlugin()
    assert p.initialize({'enabled': False, 'cache_timeout': 60}) is True
    assert p.is_enabled() is False
    assert p.cache_timeout == 60
    p.cleanup()
    assert p.fetch_sentiment_data().success is False


def test_mean_reversion_status():
    from plugins.strategies.mean_reversion_strategy import MeanReversionStrategyPlugin
    from core.strategy_extensions import Signal, SignalType, StrategyContext, TradeStatus
    from datetime import datetime
    p = MeanReversionStrategyPlugin.__new__(MeanReversionStrategyPlugin)
    import logging
    p.logger = logging.getLogger('t'); p._trade_history = []
    class Cfg: position_size_pct = 0.1
    p._config = Cfg()
    ctx = StrategyContext.__new__(StrategyContext)
    ctx.initial_capital = 100000; ctx.commission_rate = 0.0003
    sig = Signal(symbol='600000', signal_type=SignalType.BUY, price=10.0, strength=0.8,
                 timestamp=datetime.now(), reason='t')
    r = p.execute_trade(sig, ctx)
    assert r.status == TradeStatus.SIMULATED
    sig2 = Signal(symbol='600000', signal_type=SignalType.SELL, price=-1.0, strength=0.8,
                  timestamp=datetime.now(), reason='t')
    assert p.execute_trade(sig2, ctx).status == TradeStatus.ERROR


def test_quality_trend_nan_unevaluated():
    from core.risk.data_quality_monitor import DataQualityMonitor
    m = DataQualityMonitor.__new__(DataQualityMonitor)
    out = m._analyze_trend([{'score': float('nan')}, {'score': float('nan')}])
    assert out['trend'] == 'unevaluated' and out['current_score'] is None
    assert m.get_quality_trends(days=float('nan')).get('degraded') is True


def test_panel_alias_duplicate_rejected():
    import numpy as np
    from backtest.panel_engine import run_panel_backtest
    z = np.ones((3, 2)) * 10; sig = np.zeros((3, 2))
    with pytest.raises(ValueError):
        run_panel_backtest(['600000', '600000.SH'], z, z, sig)


def test_resource_estimate_recursive():
    from backtest.resource_manager import SmartDataManager
    assert SmartDataManager._estimate_bytes([bytearray(5000)] * 100) > 400000


def test_mode_context_missing_start_rejected():
    from core.trading.trading_mode import ModeContext
    with pytest.raises(ValueError):
        ModeContext.from_dict({'mode': 'live', 'config': {}})


def test_signal_generator_wrong_symbol_rejected():
    from backtest.strategy.signal_generator import SignalGenerator
    from types import SimpleNamespace
    from core.strategy.base_strategy import SignalType
    g = SignalGenerator()
    dates = pd.date_range('2026-01-01', periods=3)
    k = pd.DataFrame({'close': [10.0]*3, 'code': ['600000']*3}, index=dates)
    sig = SimpleNamespace(timestamp=dates[1], signal_type=SignalType.BUY,
                          metadata={'symbol': '999999'}, strategy_name='S',
                          confidence=float('nan'), price=999.0)
    g._registry = object()
    g._engine = SimpleNamespace(execute_strategy=lambda *a, **kw: ([sig], {'success': 'false'}))
    with pytest.raises(RuntimeError):
        g.generate_signals(k, 'S')
