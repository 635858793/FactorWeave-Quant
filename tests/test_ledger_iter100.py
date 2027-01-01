import numpy as np, pandas as pd, pytest
from datetime import datetime, timedelta

def test_validator_min_qty_by_asset_and_day_start_no_date():
    from core.trading.order_validator import OrderValidator
    from core.trading.order_models import OrderRequest, OrderType, OrderCategory
    from core.plugin_types import AssetType
    v = OrderValidator.__new__(OrderValidator); v._config = v._load_config()
    def req(at, qty, side=OrderType.BUY):
        return OrderRequest(strategy_id='s', asset_type=at, stock_code='AAPL',
                            order_type=side, order_category=OrderCategory.MARKET,
                            order_price=10.0, order_quantity=qty, account_id='a1')
    assert v._validate_basic_params(req(AssetType.STOCK_US, 1)).passed
    assert not v._validate_basic_params(req(AssetType.STOCK_A, 50)).passed
    assert v._validate_basic_params(req(AssetType.STOCK_A, 50, OrderType.SELL)).passed

def test_sentiment_kwargs_rejected_and_cleanup_clears_connection():
    from plugins.sentiment_data_sources.base_sentiment_plugin import BaseSentimentPlugin, SentimentResponse
    from plugins.sentiment_data_source_interface import SentimentData
    class P(BaseSentimentPlugin):
        def _fetch_raw_sentiment_data(self, **kw):
            return SentimentResponse(success=True, data=[SentimentData(
                'x', 1.0, 'ok', 0.0, 'hold', '', datetime.now(), 'test')],
                composite_score=0.1,
                                     data_quality='real', update_time=datetime.now())
        def get_plugin_info(self): raise RuntimeError('x')
    P.__abstractmethods__ = frozenset()
    p = object.__new__(P); p.cache = {}; p.config = {}; p.context = None
    p._last_fetch_ok_at = None; p.last_update = None
    r = p.fetch_sentiment_data(symbol='600519')
    assert r.success is False and 'unsupported_kwargs' in r.error_message
    assert p.initialize(config={'api_key': 'k'}) is True and p.config == {'api_key': 'k'}
    assert p.fetch_sentiment_data(use_cache=False).success is True
    assert p.is_connected() is True
    p.cleanup(); assert p.is_connected() is False

def test_standard_plugin_empty_not_success_and_config_atomic():
    from plugins.templates.standard_data_source_plugin import StandardDataSourcePlugin, PluginConfig
    from core.plugin_types import AssetType
    class SP(StandardDataSourcePlugin):
        def _internal_get_asset_list(self, asset_type, market=None): return []
        def _internal_get_kdata(self, **kw): return None
        def _internal_get_real_time_quotes(self, symbols): return []
        def is_connected(self): return True
    SP.__abstractmethods__ = frozenset()
    sp = object.__new__(SP); sp.plugin_name = 't'; sp.config = PluginConfig()
    sp._stats = {"total_requests": 0, "successful_requests": 0, "failed_requests": 0}
    sp._last_health_check = None; sp._last_health_result = None
    import logging; sp.logger = logging.getLogger('t')
    sp._update_avg_response_time = lambda t: None
    sp._update_quality_stats = lambda s, ok: None
    assert sp.get_asset_list(AssetType.STOCK_A) == []
    assert sp._stats["successful_requests"] == 0 and sp._stats["degraded_requests"] == 1
    assert sp.update_config({'enable_cache': 'false'}) is False
    assert sp.config.enable_cache is True
    assert sp.update_config({'unknown_key': 1}) is False
    assert sp.update_config({'enable_cache': False}) is True and sp.config.enable_cache is False

def test_vectorized_empty_and_negative_cash():
    from backtest.backtest_optimizer import VectorizedBacktestEngine
    o = VectorizedBacktestEngine()
    assert len(o.run_vectorized_backtest(pd.DataFrame({'close': [], 'signal': []}))) == 0
    assert len(o.run_vectorized_backtest_with_risk(pd.DataFrame({'close': [], 'signal': []}))) == 0
    with pytest.raises(ValueError):
        o.run_vectorized_backtest(pd.DataFrame({'close': [10., 11.], 'signal': [1., 0.]}), init_cash=-5)

def test_data_quality_timeliness_and_ratio():
    from gui.widgets.enhanced_ui.data_quality_monitor_tab_real_data import RealDataQualityProvider
    p = object.__new__(RealDataQualityProvider)
    future = {'last_update_time': datetime.now() + timedelta(hours=1)}
    assert p._calculate_timeliness(future) is None
    stale = {'last_update_time': datetime.now() - timedelta(days=2)}
    assert p._calculate_timeliness(stale) == 0.0
    assert p._calculate_accuracy({'total_count': 100}) is None  # 缺error_count不默认满分
    assert p._calculate_accuracy({'total_count': 100, 'error_count': 150}) is None
    assert p._calculate_accuracy({'total_count': 100, 'error_count': 5}) == pytest.approx(0.95)

def test_signal_weights_validation():
    from core.services.integrated_signal_aggregator_service import IntegratedSignalAggregatorService
    s = IntegratedSignalAggregatorService.__new__(IntegratedSignalAggregatorService)
    class Agg: signal_weights = {'a': 1.0}
    s.signal_aggregator = Agg()
    assert s.set_signal_weights({'a': float('nan')}) is False
    assert s.signal_aggregator.signal_weights == {'a': 1.0}
    assert s.set_signal_weights({'b': 0.5}) is False  # iter203 未知键拒绝
    assert s.set_signal_weights({'a': 0.5}) is True

def test_queue_put_only_and_bounded():
    from backtest.real_time_backtest_monitor import RealTimeBacktestMonitor
    m = RealTimeBacktestMonitor.__new__(RealTimeBacktestMonitor)
    import queue as q
    m.data_queue = q.Queue(maxsize=1); m.dropped_data_count = 0
    proxy = m.get_data_queue()
    assert not hasattr(proxy, 'get') and not hasattr(proxy, 'queue')
    assert proxy.put(1) is True and proxy.put(2) is False
    assert m.dropped_data_count == 1

def test_strategy_export_includes_disabled(tmp_path):
    from core.strategy.strategy_database import StrategyDatabaseManager
    from types import SimpleNamespace
    import sqlite3
    db = StrategyDatabaseManager.__new__(StrategyDatabaseManager)
    from loguru import logger as _lg; db.logger = _lg
    db.validator = SimpleNamespace(validate_strategy_data=lambda d: bool(d.get('name')))
    _conn = sqlite3.connect(str(tmp_path/'s.db')); _conn.row_factory = sqlite3.Row
    db._get_connection = lambda: _conn
    db._init_database()
    data = [{'name': 'S1', 'strategy_type': 'CUSTOM', 'class_path': 'strategies.x.Y', 'is_active': False}]
    assert db.import_strategies(data) == (1, 0)
    out = db.export_strategies()  # 全量导出含禁用,不丢
    assert [o['name'] for o in out] == ['S1'] and not out[0]['is_active']
    # 导入旧备份(is_active=True)不复活已禁用
    data[0]['is_active'] = True
    assert db.import_strategies(data) == (1, 0)
    assert not db.export_strategies()[0]['is_active']
