"""迭代175行为级回归:回执/身份/断开复活/未来信号/坏值门/SSRF/状态契约。"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest


def _signal(metadata):
    from analysis.pattern_base import SignalType
    from core.strategy.base_strategy import StrategySignal
    return StrategySignal(
        timestamp=datetime.now(), signal_type=SignalType.BUY, price=10.0,
        confidence=0.8, strategy_name='s1', reason='r', metadata=metadata,
        stop_loss=9.0, take_profit=11.0, position_size=100)


def test_converter_no_fabricated_system_user():
    from core.trading.signal_adapters import SignalToOrderConverter
    base = {'stock_code': '600000.SH', 'account_id': 'a1'}
    assert SignalToOrderConverter.convert(_signal(dict(base))) is None
    assert SignalToOrderConverter.convert(
        _signal({**base, 'user_id': {'x': 1}})) is None
    out = SignalToOrderConverter.convert(_signal({**base, 'user_id': 'u1'}))
    assert out is not None and out.user_id == 'u1' and out.account_id == 'a1'


def test_repository_receipt_identity_and_batch_type():
    from core.data.repository import StockRepository

    class Mgr:
        def __init__(self, receipt):
            self.receipt = receipt
            self.deleted = []
        def update_stock(self, code, data):
            return self.receipt
        def delete_stock(self, code):
            self.deleted.append(code)
            return self.receipt
        def get_stock_info(self, code):
            return {'code': code, 'name': 'n'}

    repo = StockRepository(data_manager=Mgr('false'))
    assert repo.update_stock('600000.SH', {'name': 'x'}) is False
    assert repo.delete_stock('600000.SH') is False
    assert repo.batch_delete_stocks('600000.SH') == (0, 1)
    repo2 = StockRepository(data_manager=Mgr(True))
    assert repo2.update_stock('600000.SH', {'code': '000001.SZ'}) is False
    assert repo2.update_stock('600000.SH', {'name': 'x'}) is True


def test_repository_disconnect_no_cache_resurrection_and_quality():
    from core.data.repository import KlineRepository
    repo = KlineRepository.__new__(KlineRepository)
    repo._explicitly_disconnected = True
    from loguru import logger as _lg
    repo.logger = _lg
    repo._unified_cache = SimpleNamespace(
        get=lambda *a, **k: (_ for _ in ()).throw(AssertionError('cache read')))
    repo._cache_namespace = 'kline_repository'
    params = SimpleNamespace(
        validate=lambda: True, get_validation_errors=lambda: [],
        asset_type=None, stock_code='600000.SH', period='D',
        start_date=None, end_date=None, count=10, adjustment=None,
        data_source=None)
    assert repo.get_kline_data(params) is None
    bad = pd.DataFrame({'open': [10.0, True], 'high': [11.0, 11.0],
                        'low': [9.0, 9.0], 'close': [10.5, 10.5],
                        'volume': [100, 100]}, dtype=object)
    assert repo._kline_df_quality_ok(bad) is False
    inconsistent = pd.DataFrame({'open': [10.0], 'high': [9.0], 'low': [8.0],
                                 'close': [10.5], 'volume': [100]})
    assert repo._kline_df_quality_ok(inconsistent) is False


def test_market_quote_rejects_bool_none_ts_nan_change():
    from core.services.market_service import MarketQuote, MarketService
    svc = MarketService.__new__(MarketService)
    import threading
    svc._quote_lock = threading.Lock()
    svc._quotes = {}
    svc._market_metrics = SimpleNamespace(quote_updates=0)

    def quote(**kw):
        d = dict(symbol='600000.SH', name='n', current_price=Decimal('10'),
                 open_price=Decimal('10'), high_price=Decimal('10'),
                 low_price=Decimal('10'), prev_close=Decimal('10'), volume=1,
                 amount=Decimal('10'), change=Decimal('0'),
                 change_percent=0.0, timestamp=datetime.now())
        d.update(kw)
        return MarketQuote(**d)

    assert svc.update_quote(quote(symbol=' ')) is False
    assert svc.update_quote(quote(current_price=True)) is False
    assert svc.update_quote(quote(timestamp=None)) is False
    assert svc.update_quote(quote(change_percent=float('nan'))) is False
    assert svc.update_quote(quote()) is True


def test_enhanced_future_tz_and_ml_int64_classes():
    from core.signal.enhanced import EnhancedSignal
    sig = EnhancedSignal()
    idx = pd.date_range('2099-01-01', periods=40, freq='D', tz='Asia/Shanghai')
    df = pd.DataFrame({'close': np.linspace(10, 11, 40)}, index=idx)
    assert sig.calculate(df, symbol='600000.SH') == []
    assert sig.last_error == 'future_timestamp'

    class Model:
        classes_ = np.array([0, 1], dtype=np.int64)
        def predict_proba(self, x):
            return np.array([[0.2, 0.8]])
    sig2 = EnhancedSignal(params={'enable_ml': True, 'ml_threshold': 0.6, 'ml_features': ['close', 'volume']})
    sig2.ml_model = Model()
    data = pd.DataFrame({'close': np.linspace(10, 11, 40),
                         'volume': np.full(40, 1000.0)})
    assert sig2._calculate_ml_signal(data) == pytest.approx(0.8)
    assert sig2.last_ml_degraded is False

    class BadModel:
        classes_ = np.array([1, 1], dtype=np.int64)
        def predict_proba(self, x):
            return np.array([[0.2, 0.8]])
    sig2.ml_model = BadModel()
    assert sig2._calculate_ml_signal(data) == 0.0
    assert sig2.last_ml_degraded is True


def test_position_risk_object_bool_and_ohlc_inconsistent():
    from core.trading.position_risk_monitor import PositionRiskMonitor
    mon = PositionRiskMonitor.__new__(PositionRiskMonitor)
    dates = pd.date_range(end=pd.Timestamp.now().normalize(), periods=30)
    df = pd.DataFrame({'date': dates, 'code': ['600000.SH'] * 30,
                       'open': 10.0, 'high': 11.0, 'low': 9.0,
                       'close': 10.5})
    assert mon._kdata_usable(df, '600000.SH') is True
    bad = df.copy()
    bad['close'] = [10.5] * 29 + [True]
    bad['close'] = bad['close'].astype(object)
    assert mon._kdata_usable(bad, '600000.SH') is False
    bad2 = df.copy()
    bad2.loc[0, 'high'] = 10.0
    assert mon._kdata_usable(bad2, '600000.SH') is False


def test_legacy_regime_identity_and_unknown_state():
    from signals.market_regime import detect_market_regime
    from signals.signal_generation import generate_enhanced_trading_signals
    df = pd.DataFrame({'symbol': ['000001.SZ'] * 60,
                       'ts_code': ['600000.SH'] * 60,
                       'close': np.linspace(10, 12, 60)})
    with pytest.raises(Exception):
        detect_market_regime(df, window=20, regime_window=5)
    df2 = pd.DataFrame({'predictions': [1, 1, 1, 1],
                        'market_state': [np.nan, 2, -1, 1]})
    out = generate_enhanced_trading_signals(df2)
    assert out['signal'].tolist()[:3] == [0, 0, 0]


def test_ultra_object_bool_and_trade_date_future():
    from backtest.ultra_performance_optimizer import UltraPerformanceOptimizer
    opt = UltraPerformanceOptimizer.__new__(UltraPerformanceOptimizer)
    opt.cache = {}
    opt.cache_stats = {'hits': 0, 'misses': 0}
    import threading
    opt._cache_lock = threading.Lock()
    opt._cache_bytes = 0
    opt.config = {'cache_size': 10, 'cache_max_bytes': 10_000_000}
    df = pd.DataFrame({'close': pd.Series([10.0, True], dtype=object),
                       'signal': [0, 1],
                       'trade_date': pd.date_range('2026-01-01', periods=2)})
    with pytest.raises(ValueError):
        opt._preprocess_data(df)
    df2 = pd.DataFrame({'close': [10.0, 10.1], 'signal': [0, 1],
                        'date': pd.date_range('2026-01-01', periods=2),
                        'trade_date': [pd.Timestamp('2026-01-01'),
                                       pd.Timestamp('2099-01-01')]})
    with pytest.raises(ValueError):
        opt._preprocess_data(df2)


def test_validator_garbage_trades_not_valid():
    from backtest.backtest_validator import ProfessionalBacktestValidator
    v = ProfessionalBacktestValidator()
    results = pd.DataFrame({
        'date': pd.date_range('2026-01-01', periods=30),
        'equity': np.linspace(100000, 101000, 30),
        'symbol': ['600000.SH'] * 30, 'ts_code': ['000001.SZ'] * 30})
    trades = [{'symbol': '', 'side': 'hold', 'price': '10',
               'quantity': '100', 'timestamp': '2026-01-02'}] * 5
    out = v.validate_backtest_results(results, trades)
    assert out.is_valid is False
    assert any('trades' in e or '身份' in e for e in out.errors)


def test_task_result_bool_and_completed_empty():
    from distributed_node.api.models import TaskResult
    with pytest.raises(Exception):
        TaskResult(task_id='t1', status='completed', result={'ok': 1},
                   execution_time=True)
    with pytest.raises(Exception):
        TaskResult(task_id='t2', status='completed', result=None)
    with pytest.raises(Exception):
        TaskResult(task_id='t3', status='completed',
                   result={'success': 'false'})
    ok = TaskResult(task_id='t4', status='completed', result={'ok': 1},
                    execution_time=1.5)
    assert ok.execution_time == 1.5


def test_yahoo_shutdown_no_resurrection():
    from plugins.data_sources.stock_international.yahoo_finance_plugin import (
        YahooFinanceDataSourcePlugin)
    p = YahooFinanceDataSourcePlugin()
    assert p.initialize({}) is True
    p.shutdown()
    assert p.initialized is False and p.session is None
    assert p.get_real_time_quotes(['AAPL']) == []
    df = p.get_kdata('AAPL')
    assert df.empty and df.attrs.get('error')


def test_tongdaxin_ssrf_and_add_server_quality():
    from plugins.data_sources.stock.tongdaxin_plugin import TongdaxinStockPlugin
    p = TongdaxinStockPlugin.__new__(TongdaxinStockPlugin)
    p.config = {'server_endpoints': ['http://127.0.0.1:8080/list',
                                     'http://169.254.169.254/latest',
                                     'file:///etc/passwd',
                                     'http://localhost/list']}
    assert p._load_servers_from_endpoints() == []
    p.server_list = []
    p._server_status_cache = {}
    p._validate_ip_address = lambda host: True
    p._test_server_quality = lambda server: {'available': 'false'}
    assert p.add_server(' 1.2.3.4 ', 7709) is False
    assert p.add_server('bad host!', True) is False


def test_api_param_whitelist_and_bool_rejected():
    import api_server
    df = pd.DataFrame({'close': np.linspace(10, 11, 60)})
    with pytest.raises(ValueError):
        api_server._generate_strategy_signals(df, 'ma', {'fastt': 5}, 'ma')
    with pytest.raises(ValueError):
        api_server._generate_strategy_signals(
            df, 'rsi', {'oversold': True}, 'rsi')
    out = api_server._generate_strategy_signals(
        df, 'ma', {'fast': 5, 'slow': 20}, 'ma')
    assert set(out['signal'].unique()) <= {-1, 0, 1}


def test_risk_mitigation_constraints_enforced_and_disclosed():
    from core.services.ai_selection_risk_control_service import (
        AISelectionRiskControlService)
    svc = AISelectionRiskControlService.__new__(AISelectionRiskControlService)
    recs = [{'category': 'market_risk', 'priority': 1, 'title': 't',
             'actions': ['x'], 'expected_risk_reduction': 0.1}]
    out = svc.execute_risk_mitigation(
        recs, execution_constraints={'allow_position_changes': 'false',
                                     'max_execution_budget': 1})
    assert out['success'] is False and out['executed_actions'] == []
    assert 'max_execution_budget' in out['unused_constraints']
    out2 = svc.execute_risk_mitigation(
        recs, execution_constraints={'max_actions_per_category': -1})
    assert out2['success'] is False


def test_resource_cleanup_no_del_fake_success():
    from backtest.resource_manager import BacktestResourceManager
    mgr = BacktestResourceManager.__new__(BacktestResourceManager)
    mgr._resources = []
    mgr._temp_files = []
    mgr.last_cleanup_errors = []
    import threading
    mgr._lock = threading.Lock()
    # iter207: 注册期已拒绝无 cleanup 资源;直注模拟存量毒化测清理不假成功
    mgr._resources.append({'resource': object(), 'cleanup_func': None})
    mgr._cleanup_resources()
    assert len(mgr._resources) == 1
    assert mgr.last_cleanup_errors


def test_strategy_history_invalid_limit():
    from core.strategy.strategy_engine import StrategyEngine
    eng = StrategyEngine.__new__(StrategyEngine)
    import logging
    eng.logger = logging.getLogger('t')
    assert eng.get_execution_history('s', limit=-1) is None
    assert eng.last_history_error == 'invalid_limit'
    assert eng.get_execution_history('s', limit=True) is None
