import math
import numpy as np, pandas as pd, pytest

def test_risk_rule_manager_importable_and_normalize():
    from core.risk_rule_manager import RiskRule, RiskRuleManager
    mgr = RiskRuleManager.__new__(RiskRuleManager)
    with pytest.raises(ValueError):
        mgr._normalize_rule(RiskRule(name='x', metric_name='m', threshold_value='false'))
    with pytest.raises(ValueError):
        mgr._normalize_rule(RiskRule(name='x', metric_name='', threshold_value=1.0))
    with pytest.raises(ValueError):
        mgr._normalize_rule(RiskRule(name='x', metric_name='m', threshold_value=1.0, max_alerts=float('nan')))

def test_money_manager_dispose_no_revive():
    from core.money_manager import EnhancedMoneyManager
    mm = EnhancedMoneyManager()
    assert mm.calculate_position_size(None, 10.0, 9.8, 100000.0) > 0
    assert mm.last_position_size_degraded == 'portfolio_state_unfed'
    mm.dispose()
    assert mm.calculate_position_size(None, 10.0, 9.8, 100000.0) == 0
    with pytest.raises(RuntimeError):
        mm.set_param('risk_per_trade', 0.02)

def test_position_manager_negative_lot():
    from core.position_manager import PositionManager
    from types import SimpleNamespace
    pm = PositionManager(account=SimpleNamespace(available_cash=100000.0))
    pm.lot_size = -100
    assert pm._get_buy_num(SimpleNamespace(buy_price=10.0)) == 0
    pm.lot_size = 100; pm.commission_rate = -2
    assert pm._get_buy_num(SimpleNamespace(buy_price=10.0)) == 0

def test_stop_loss_zero_ratio_and_method():
    from core.stop_loss import AdaptiveStopLoss
    with pytest.raises(ValueError):
        AdaptiveStopLoss({'min_stop_loss': 0})
    with pytest.raises(ValueError):
        AdaptiveStopLoss({'atr_method': 'false'})
    with pytest.raises(ValueError):
        AdaptiveStopLoss({'atr_period': 2.5})

def test_adj_vwap_time_identity_and_caps():
    from strategies.adj_vwap_strategies import _time_identity_ok, _valid_trade_inputs
    from types import SimpleNamespace
    idx = pd.date_range('2999-01-01', periods=3)
    df = pd.DataFrame({'close': [1, 2, 3]}, index=idx)
    assert _time_identity_ok(df, '600000.SH') is False
    idx2 = pd.date_range('2026-12-01', periods=3)
    df2 = pd.DataFrame({'close': [1, 2, 3], 'symbol': ['000001.SZ'] * 3}, index=idx2)
    assert _time_identity_ok(df2, '600000.SH') is False
    sig = SimpleNamespace(price=10.0, volume=100)
    assert _valid_trade_inputs(sig, SimpleNamespace(commission_rate=5, slippage=0.001)) is False

def test_validator_bool_signal_and_dup_future_trades():
    from backtest.backtest_validator import ProfessionalBacktestValidator as BacktestValidator
    v = BacktestValidator()
    df = pd.DataFrame({'open': [10.0]*30, 'high': [11.0]*30, 'low': [9.0]*30,
                       'close': [10.0]*30, 'volume': [1000]*30,
                       'signal': [True, False]*15, 'code': ['600000']*29 + [None]})
    r = v.validate_backtest_data(df)
    assert r.is_valid is False
    results = pd.DataFrame({'equity': np.linspace(100, 110, 40)})
    trades = [{'price': 10.0, 'quantity': 100, 'timestamp': '2999-01-01'}] * 10
    r2 = v.validate_backtest_results(results, trades)
    assert r2.is_valid is False

def test_parameter_range_nan_and_string():
    from core.strategy.parameter_manager import ParameterRange
    assert ParameterRange(5, 5, distribution='normal').generate_values(3, deterministic=True) == [5, 5, 5]
    with pytest.raises(ValueError):
        ParameterRange(0, 1, values=['false', 0.5]).generate_values(2)
    with pytest.raises(ValueError):
        ParameterRange(0, 1, step=-3).generate_values(2)
    assert ParameterRange(0, 1).generate_values(2, deterministic='false') is not None

def test_resource_manager_negative_nbytes_and_cycle():
    from backtest.resource_manager import SmartDataManager
    class Obj: nbytes = -10**9
    assert SmartDataManager._estimate_bytes(Obj()) >= 10**17
    a = []; a.append(a)
    assert SmartDataManager._estimate_bytes(a) >= 10**17

def test_dependency_string_input_and_long_chain():
    from core.strategy.strategy_dependency_manager import StrategyDependencyManager
    m = StrategyDependencyManager()
    ok, _ = m.validate_strategies('ABC')
    assert ok is False
    ok, _ = m.get_execution_order('ABC')
    assert ok is False

def test_cleanup_negative_days():
    from core.ai.data_anomaly_detector import DataAnomalyDetector
    d = DataAnomalyDetector.__new__(DataAnomalyDetector)
    with pytest.raises(ValueError):
        d.cleanup_old_records(days=-1)
    from core.ai.personalized_stock_selection_engine import PersonalizedStockSelectionEngine
    e = PersonalizedStockSelectionEngine.__new__(PersonalizedStockSelectionEngine)
    with pytest.raises(ValueError):
        e.cleanup_old_data(days_to_keep=-1)

def test_crypto_kline_validation():
    from plugins.data_sources.crypto._kline_validation import validate_kline_df
    idx = pd.date_range('2026-12-01', periods=2)
    df = pd.DataFrame({'open': [-5.0, 10], 'high': [11.0, 11], 'low': [9.0, 9],
                       'close': [float('nan'), 10], 'volume': [-3.0, 100]}, index=idx)
    out = validate_kline_df(df)
    assert out.empty and out.attrs.get('error')
    good = pd.DataFrame({'open': [10.0, 10], 'high': [11.0, 11], 'low': [9.0, 9],
                         'close': [10.0, 10], 'volume': [100.0, 100]}, index=idx)
    assert len(validate_kline_df(good)) == 2
    assert validate_kline_df(good, limit=-1).empty

def test_data_service_cache_key_no_collision():
    from core.services.data_service import DataService
    from types import SimpleNamespace
    svc = DataService.__new__(DataService)
    def req(sym, freq, params=None):
        return SimpleNamespace(asset_type='stock', data_type='kline', symbol=sym,
                               frequency=freq, start_date=None, end_date=None, parameters=params)
    assert svc._generate_cache_key(req('A', '1d|x')) != svc._generate_cache_key(req('A|1d', 'x'))
    assert svc._generate_cache_key(req('A', '1d', {1: 'x'})) != svc._generate_cache_key(req('A', '1d', {'1': 'x'}))

def test_falsy_clear_not_all():
    from core.services.dividend_data_service import DividendDataService
    svc = DividendDataService.__new__(DividendDataService)
    svc._memory_cache = {'600519': 1}; svc._memory_cache_time = {}; svc._errors = {}; svc._incomplete = {}
    with pytest.raises(ValueError):
        svc.clear_cache('')
    assert svc._memory_cache == {'600519': 1}

def test_alert_engine_metrics_cap_and_reset():
    from core.services.alert_rule_engine import AlertRuleEngine, AlertRule
    eng = AlertRuleEngine.__new__(AlertRuleEngine)
    import threading
    eng._cache_lock = threading.Lock(); eng._metrics_cache = {}; eng._metrics_ts = {}; eng._historical_cache = {}
    eng.update_metrics({f'k{i}': i for i in range(2000)})
    assert len(eng._metrics_cache) <= 512 and len(eng._historical_cache) <= 512
    with pytest.raises(ValueError):
        eng._monitoring = False; eng.start(monitor_interval=float('nan'))

def test_sector_rows_validation():
    import api_server
    from fastapi import HTTPException
    df = pd.DataFrame({'sector_id': ['BK1', 'BK1'], 'date': ['2099-01-01', '2099-01-02'],
                       'main_net_inflow': [float('nan'), float('inf')]})
    with pytest.raises(HTTPException):
        api_server._validate_sector_rows(df, period=30)
    df2 = pd.DataFrame({'sector_id': ['BK1'], 'date': ['2020-01-01'], 'main_net_inflow': [1.0]})
    with pytest.raises(HTTPException):
        api_server._validate_sector_rows(df2, date='2026-12-31')
