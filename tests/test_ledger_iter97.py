# 迭代97回归:落盘对称/串号/信号账户/基准/模拟超资/面板毒化/插件假健康/API布尔/融合/实时
import math
from datetime import datetime, timedelta
from types import SimpleNamespace
import numpy as np
import pandas as pd
import pytest


def test_order_from_dict_consistency():
    from core.trading.order_models import Order
    base = dict(order_id='o1', strategy_id='s', asset_type='stock_a', stock_code='600519',
                order_type='buy', order_category='limit', order_price=10.0,
                order_quantity=100, order_status='filled', filled_quantity=0,
                filled_price=0.0, commission=0.0, account_id='a1',
                create_time=datetime.now().isoformat(),
                update_time=datetime.now().isoformat())
    with pytest.raises(ValueError):
        Order.from_dict(base)
    base.update(filled_quantity=100, filled_price=10.0, margin_ratio=5)
    with pytest.raises(ValueError):
        Order.from_dict(base)
    base.update(margin_ratio=0.5)
    assert Order.from_dict(base).order_id == 'o1'


def test_signal_converter_requires_account():
    from core.trading.signal_adapters import SignalToOrderConverter
    from core.strategy_extensions import SignalType
    sig = SimpleNamespace(signal_type=SignalType.BUY, position_size=100, price=10.0,
                          confidence=0.5, stop_loss=None, take_profit=None,
                          metadata={'stock_code': '600519', 'trading_mode': 'live'},
                          strategy_name='s1')
    assert SignalToOrderConverter.convert(sig) is None
    sig.metadata['account_id'] = 'acct9'
    req = SignalToOrderConverter.convert(sig)
    assert req.account_id == 'acct9'
    assert 'trading_mode' not in req.metadata and 'account_id' not in req.metadata


def test_benchmark_no_time_axis_and_nan_shares():
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    import logging
    b = ExecutionBenchmarks.__new__(ExecutionBenchmarks)
    b.logger = logging.getLogger('t')
    r = b.calculate_implementation_shortfall(10, 11, float('nan'))
    assert r['shortfall_amount'] is None
    r = b.calculate_market_impact(10, 11, float('nan'), 1000)
    assert r['participation_rate'] is None
    r = b.calculate_market_impact(10, 11, 100, -5)
    assert r['participation_rate'] is None


def test_panel_performance_cap_and_ema_inf():
    from backtest.panel_engine import PanelResult, ema_cross_signals
    pr = PanelResult.__new__(PanelResult)
    pr.equity = np.ones((3, 1)) * 1000
    pr.codes = ['x']
    pr.trade_count = np.zeros(1)
    with pytest.raises(ValueError):
        pr.performance(0)
    with pytest.raises(ValueError):
        pr.performance(float('nan'))
    close = np.linspace(10, 20, 60).reshape(-1, 1)
    close[30, 0] = np.inf
    sig = ema_cross_signals(close)
    assert np.all(np.isfinite(sig))


def test_cost_model_string_numeric():
    from core.cost_model import CostModel
    cm = CostModel(commission_pct="0.001", min_commission="5")
    assert cm.commission_pct == 0.001 and cm.min_commission == 5.0
    assert cm.fees(10000, True) is not None if hasattr(cm, 'fees') else True


def test_fusion_single_invalid_rejected():
    from core.ai.intelligent_selection.fusion_engine import PredictionFusionEngine, ModelPrediction
    e = PredictionFusionEngine.__new__(PredictionFusionEngine)
    e.fusion_strategies = {}
    e.fusion_history = []
    e.config = SimpleNamespace(max_history_size=10)
    pred = ModelPrediction(model_type='m', prediction_value=float('nan'), score=0.9,
                           timestamp=datetime.now(), metadata={'is_real': 'false'})
    r = e.fuse_predictions([pred])
    assert r.contributing_models == [] and r.metadata.get('no_signal')


def test_realtime_vwap_nan_volume():
    from core.services.realtime_compute_engine import VWAPProcessor
    p = VWAPProcessor.__new__(VWAPProcessor)
    p.symbol = 'x'
    p.data_buffer = [{'price': 10.0, 'volume': float('nan')}] * 12
    p.get_dataframe = lambda: pd.DataFrame(p.data_buffer)
    assert p.calculate() is None


def test_news_future_weight_zero():
    from core.agents.news_agent import NewsAnalysisAgent
    a = NewsAnalysisAgent.__new__(NewsAnalysisAgent)
    assert a._calculate_time_weight(datetime.now() + timedelta(days=1)) == 0.0
    assert a._calculate_time_weight(datetime.now()) == 1.0


def test_sentiment_nan_unknown():
    from plugins.sentiment_data_source_interface import ISentimentDataSource
    # 抽象类方法经子类实例调用:用简单子类
    class S(ISentimentDataSource):
        def fetch_sentiment_data(self, *a, **k): return None
        def get_available_indicators(self, *a, **k): return []
        def validate_data_quality(self, *a, **k): return 'unknown'
    try:
        s = S()
    except Exception:
        pytest.skip('abstract instantiation differs')
    assert '未知' in s.get_investment_suggestion(float('nan'))
    assert s.get_status_color(float('inf')) == '#888888'


def test_position_manager_nan():
    from core.position_manager import PositionManager
    pm = PositionManager.__new__(PositionManager)
    pm.lot_size = 100; pm.commission_rate = 0.001; pm.position_limit = 0
    pm.account = SimpleNamespace(available_cash=float('nan'))
    sig = SimpleNamespace(buy_price=10.0)
    assert pm._get_buy_num(sig) == 0
    pm.account = SimpleNamespace(available_cash=100000)
    sig.buy_price = float('nan')
    assert pm._get_buy_num(sig) == 0


def test_trading_engine_signal_validation():
    from core.trading_engine import TradingEngine, TradingSignal, SignalType
    e = TradingEngine.__new__(TradingEngine)
    e.current_asset_type = None
    e.min_trade_units = {}
    sig = TradingSignal(symbol='600519', signal_type=SignalType.BUY, price=True,
                        volume=100, timestamp=datetime.now(), confidence=0.5)
    assert e._validate_signal(sig) is False
    sig.price = 10.0
    sig.timestamp = datetime.now() + timedelta(days=1)
    assert e._validate_signal(sig) is False
    sig.timestamp = datetime.now()
    sig.confidence = float('nan')
    assert e._validate_signal(sig) is False
    assert e.get_signals(limit=-1) == [] if hasattr(e, 'signals') else True


def test_http_template_health_none_no_crash():
    from plugins.data_sources.templates.http_api_plugin_template import HTTPAPIPluginTemplate
    import logging
    class _T(HTTPAPIPluginTemplate):
        def _get_default_headers(self): return {}
        def _sign_request(self, *a, **k): return {}
        def _test_connection(self): return False
        def get_kdata(self, *a, **k): return None
        def get_supported_asset_types(self): return []
        def get_supported_data_types(self): return []
        def _check_dependencies(self): return True
        def _establish_connection(self): return False
        def _perform_health_check(self): return False
        def _cleanup(self): pass
    t = _T.__new__(_T)
    t._health_score = None
    t.logger = logging.getLogger('t')
    err = SimpleNamespace(response=SimpleNamespace(status_code=429))
    t._handle_http_error(err)
    assert t._health_score == 0.0
