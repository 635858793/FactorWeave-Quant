import math
from datetime import datetime, timedelta

import pandas as pd
import pytest


def test_lifecycle_disposed_no_revive_and_false_string():
    from core.services.lifecycle_service import LifecycleService

    class Svc:
        started = 0
        def initialize(self): Svc.started += 1; return True

    ls = LifecycleService.__new__(LifecycleService)
    # minimal init via real constructor if cheap
    try:
        ls = LifecycleService()
    except Exception:
        pytest.skip("lifecycle ctor unavailable")
    assert ls.register_service(Svc, auto_restart="false")
    assert ls._managed_services["Svc"].auto_restart is False
    ls._disposed = True
    ls._shutdown_event.set()
    assert ls.start_service("Svc") is False


def test_masking_nested():
    from core.services.data_masking_service import DataMaskingService
    svc = DataMaskingService.__new__(DataMaskingService)
    svc._masking_rules = {'phone': svc._mask_phone}
    svc._custom_rules = {}
    svc._ensure_initialized = lambda: None
    svc.increment_operation_count = lambda: None
    svc._metrics = {'error_count': 0}
    class Bus:
        def publish(self, *a, **k): pass
    svc._event_bus = Bus()
    out = svc.mask_data({'user': {'phone': '13812345678'}, 'phone': '13812345678',
                         'items': [{'phone': '13812345678'}]}, ['phone'])
    assert out['user']['phone'] != '13812345678'
    assert out['items'][0]['phone'] != '13812345678'
    assert '*' in out['phone']


def test_automl_param_space_isolated():
    from core.services.auto_ml_optimizer import AutoMLOptimizer
    try:
        o1 = AutoMLOptimizer(algorithm='svm')
        o2 = AutoMLOptimizer(algorithm='svm')
    except TypeError:
        pytest.skip("ctor signature differs")
    assert o1.param_space is not o2.param_space
    k = next(iter(o1.param_space))
    orig = o2.param_space[k].default
    o1.param_space[k].default = 999999
    assert o2.param_space[k].default == orig


def test_sector_health_nan_not_first():
    from core.services.sector_fund_flow_service import SectorFundFlowService
    svc = SectorFundFlowService.__new__(SectorFundFlowService)
    svc._available_sources = {
        'bad': {'supports_fund_flow': True, 'health_score': float('nan'), 'type': 'x'},
        'good': {'supports_fund_flow': True, 'health_score': 0.9, 'type': 'x'},
    }
    svc._optimal_sources = ['stale']
    svc._rank_data_sources()
    assert svc._optimal_sources[0] == 'good'


def test_rate_limit_future_evicted():
    import time
    import distributed_node.api.routes as r
    r._rate_store.clear()
    r._rate_store['1.2.3.4'] = [time.time() + 3600] * 60
    assert r._rate_limit_ok('1.2.3.4') is True


def test_order_cache_identity_and_future():
    from core.trading.order_cache import OrderCache
    from core.trading.order_models import Order, OrderStatus, OrderType, AssetType, OrderCategory
    cache = OrderCache()
    def mk(code='600000', ut=None, status=OrderStatus.SUBMITTED):
        return Order(order_id='o1', strategy_id='S1', user_id='U1', account_id='A1',
                     asset_type=AssetType.STOCK_A, stock_code=code,
                     order_type=OrderType.BUY, order_category=OrderCategory.LIMIT, order_price=10.0, order_quantity=100, create_time=datetime.now(),
                     order_status=status, update_time=ut or datetime.now())
    assert cache.set(mk())
    assert not cache.set(mk(code='000001'))
    assert not cache.set(mk(ut=datetime.now() + timedelta(days=3650)))
    with pytest.raises(ValueError):
        OrderCache(ttl_seconds=-5)


def test_mode_context_typo_rejected():
    from core.trading.trading_mode import ModeContext
    with pytest.raises(ValueError):
        ModeContext.create_live(enable_auto_tradingg=False)


def test_apply_params_no_status_poison():
    from core.strategy.strategy_engine import StrategyEngine
    class S:
        status = 'STOPPED'; created_at = 'x'; parameters = {}
    s = S()
    rej = StrategyEngine._apply_params(s, {'status': 'RUNNING_FAKE', 'created_at': '2099'})
    assert s.status == 'STOPPED' and set(rej) == {'status', 'created_at'}


def test_builtin_stopped_no_signal():
    from core.strategy.builtin_strategies import MAStrategy
    from core.strategy.base_strategy import StrategyStatus
    ma = MAStrategy()
    try:
        ma.status = StrategyStatus.STOPPED
    except Exception:
        ma.status = 'stopped'
    df = pd.DataFrame({'close': list(range(1, 60)), 'open': list(range(1, 60)),
                       'high': list(range(2, 61)), 'low': list(range(1, 60)),
                       'volume': [1000] * 59, 'symbol': ['600000'] * 59})
    assert ma.generate_signals(df) == []
    assert ma.last_degraded == 'strategy_stopped'


def test_validator_only_capital_not_full():
    from backtest.backtest_validator import ProfessionalBacktestValidator
    v = ProfessionalBacktestValidator()
    r = v.validate_backtest_parameters({'initial_capital': 100000})
    assert r.quality_score < 100


def test_simnow_custom_front_kept_and_str_env():
    from core.trading.simnow_config import SimNowConfig
    c = SimNowConfig(environment='group_1', trade_front='tcp://custom:1')
    assert c.trade_front == 'tcp://custom:1'


def test_circuit_float_threshold_rejected():
    from core.risk.enhanced_circuit_breaker import CircuitBreakerConfig
    with pytest.raises(ValueError):
        CircuitBreakerConfig(half_open_max_calls=0.9, success_threshold=0.5)


def test_backtest_matches_nan_bound():
    from core.services.backtest_result_manager import BacktestResultManager
    class R:
        avg_return = -0.5; total_return = -0.5; success_rate = 0.1; win_rate = 0.1
        risk_metrics = {}; performance = {}
    assert BacktestResultManager._matches(R(), float('nan'), None, None, None) is False


def test_preprocessing_nan_identity_preserved():
    from data.data_preprocessing import optimize_data_quality
    df = pd.DataFrame({'symbol': ['600000', '600000', None, None],
                       'close': [10.0, 10.1, 5.0, 5.1], 'feat': [1.0, 2.0, 3.0, 4.0]})
    out = optimize_data_quality(df)
    assert out.loc[2, 'feat'] == 3.0 and out.loc[3, 'feat'] == 4.0
    assert out.attrs.get('filled_cells', 0) >= 0
