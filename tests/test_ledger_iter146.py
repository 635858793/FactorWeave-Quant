"""迭代146:身份全行校验/容量乘积/就绪诚实/终态单调回归。"""
import math
from datetime import datetime, timedelta

import pandas as pd
import pytest


def test_kline_identity_full_row():
    from core.data.repository import _validate_kline_identity as repo_validate
    class R:
        _validate_kline_identity = staticmethod(lambda df, code: repo_validate(df, code, 'daily'))
    repo = R()
    df = pd.DataFrame({'date': ['2026-01-01', '2026-01-02'],
                       'symbol': ['600519.SH', '000001.SZ'],
                       'close': [1.0, 2.0]})
    assert repo._validate_kline_identity(df, '600519.SH') is False
    bare = pd.DataFrame({'date': ['2026-01-01'], 'symbol': ['000001'], 'close': [1.0]})
    assert repo._validate_kline_identity(bare, '000001.SZ') is True
    assert repo._validate_kline_identity(bare, '000001.SH') is False
    noid = pd.DataFrame({'date': ['2026-01-01'], 'close': [1.0]})
    assert repo._validate_kline_identity(noid, '600519.SH') is False


def test_param_opt_strategy_routing_macd_not_ma():
    import api_server
    df = pd.DataFrame({'close': [float(i) for i in range(1, 60)]})
    out = api_server._generate_strategy_signals(df, 'macd', {}, 'macd')
    assert 'macd_line' in out.columns and 'ma_fast' not in out.columns
    with pytest.raises(ValueError):
        api_server._generate_strategy_signals(df, 'smart', {}, 'smart')


def test_node_config_worker_cap():
    from distributed_node.node_config import NodeConfig
    with pytest.raises(Exception):
        NodeConfig(max_workers=100)


def test_cache_hot_key_bounded():
    from core.services.cache_service import CacheService
    svc = CacheService.__new__(CacheService)
    from collections import defaultdict, deque
    svc._access_patterns = defaultdict(deque)
    svc._pattern_lock = __import__('threading').RLock()
    svc._config = {'enable_access_pattern_analysis': True, 'hot_key_threshold': 10, 'cold_key_threshold': 2}
    svc._hot_keys = set(); svc._cold_keys = set()
    for _ in range(5000):
        svc._record_access_pattern('hot')
    assert len(svc._access_patterns['hot']) <= 1000


def test_crypto_symbol_identity():
    from plugins.data_sources.crypto.crypto_universal_plugin import CryptoUniversalPlugin
    p = CryptoUniversalPlugin.__new__(CryptoUniversalPlugin)
    assert p._build_symbol('okx', 'BTCUSDT') == 'BTC-USDT'
    assert p._build_symbol('coinbase', 'BTC') == 'BTC-USD'
    with pytest.raises(ValueError):
        p._build_symbol('coinbase', 'BTCUSDT')


def test_risk_manager_oversell_and_bool():
    from core.risk_manager import RiskManager
    rm = RiskManager(); rm.initialize()
    rm.current_positions = {'600000': {'amount': 1000}}
    assert rm.check_trade(-1, 10, 100000, stock_code='600000', amount=10_000_000) is False
    assert rm.check_trade(True, 10, True, stock_code='000001', amount=100) is False
    assert rm.check_trade(-1, 10, 100000, stock_code='600000', amount=1000) is True


def test_account_simulation_string_false():
    from core.trading.account_models import Account, AccountStatus
    a = Account(account_id='a1', account_name='a', account_type='stock',
                status=AccountStatus.ACTIVE, balance=0, available_balance=0,
                frozen_balance=0, market_value=0, total_assets=0,
                profit_loss=0, profit_loss_ratio=0,
                create_time=datetime.now(), update_time=datetime.now(),
                ctp_use_simulation='false')
    assert a.ctp_use_simulation is False
    assert a.to_dict()['ctp_use_simulation'] is False


def test_account_merge_terminal_monotonic():
    from core.trading.account_manager import AccountManager
    now = datetime.now()
    class Obj:
        def __init__(self, status, t):
            self.status = status; self.update_time = t
    old = {'a': Obj('active', now)}
    new = {'a': Obj('closed', now - timedelta(hours=1))}
    merged = AccountManager._merge_newer(old, new)
    assert merged['a'].status == 'closed'


def test_risk_control_bad_price_and_bool_level():
    from core.risk_control import RiskControlStrategy
    rc = RiskControlStrategy()
    rc.stop_loss_levels = {}; rc.take_profit_levels = {}
    trig, _ = rc.check_stop_loss_trigger('600000', 100, 10, 0)
    assert trig is True
    assert rc.set_stop_loss_level('600000', 100, 10, True) is False


def test_data_quality_future_and_thresholds():
    from core.data_quality_risk_manager import DataQualityRiskManager, RiskThresholds
    mgr = DataQualityRiskManager.__new__(DataQualityRiskManager)
    mgr.thresholds = RiskThresholds()
    hist = [{'timestamp': datetime.now() + timedelta(days=365),
             'risk_level': 'critical', 'risk_score': 1.0}]
    assert mgr._calculate_recent_failure_rate(hist) == 0.0
    assert mgr._calculate_risk_trend(
        [{'risk_score': float('nan')}, {'risk_score': float('nan')}]) == 'unknown'
    with pytest.raises(ValueError):
        RiskThresholds(quality_critical_threshold=float('nan'))


def test_validator_identity_conflict_and_empty_trades():
    from backtest.backtest_validator import ProfessionalBacktestValidator
    v = ProfessionalBacktestValidator()
    df = pd.DataFrame({'date': pd.date_range('2025-01-01', periods=300),
                       'open': 10.0, 'high': 11.0, 'low': 9.0, 'close': 10.5,
                       'volume': 1000, 'signal': 0,
                       'code': '600000', 'symbol': '000001'})
    res = v.validate_backtest_data(df)
    assert res.is_valid is False
    eq = pd.DataFrame({'equity': [100.0, 101.0]})
    res2 = v.validate_backtest_results(eq, [{}] * 20)
    assert res2.is_valid is False


def test_dependency_tree_diamond_and_version():
    from core.strategy.strategy_dependency_manager import (
        StrategyDependencyGraph, StrategyDependency, DependencyType,
        _version_satisfies)
    assert _version_satisfies('1.0', ' ') is False
    assert _version_satisfies('1.0', '>=1.0,') is False
    g = StrategyDependencyGraph()
    prev = ['a0', 'b0']
    for layer in range(1, 15):
        cur = [f'a{layer}', f'b{layer}']
        for name in cur:
            for dep in prev:
                g.add_dependency(StrategyDependency(name, dep, DependencyType.REQUIRED))
        prev = cur
    for dep in prev:
        g.add_dependency(StrategyDependency('root', dep, DependencyType.REQUIRED))
    tree = g.get_dependency_tree('root')
    assert len(tree) < 200


def test_risk_metrics_bool_and_2d():
    from core.risk_metrics import clean_returns, omega_ratio
    with pytest.raises(ValueError):
        clean_returns([True, True])
    with pytest.raises(ValueError):
        clean_returns([[0.1, 0.2], [0.3, 0.4]])
    with pytest.raises(ValueError):
        omega_ratio([0.01, -0.01], threshold=float('inf'))


def test_walk_forward_duplicate_dates():
    from backtest.strategy_optimizer import StrategyParameterOptimizer as StrategyOptimizer
    idx = list(pd.date_range('2026-01-01', periods=3))
    s = pd.Series([0.1, 0.1, 0.1], index=[idx[0], idx[0], idx[1]])

    class M:
        daily_returns = s
    assert StrategyOptimizer._extract_daily_returns(M(), idx, 3) is None


def test_lifecycle_terminal_not_revived():
    from core.strategy.lifecycle_manager import StrategyInstance, LifecycleStage
    inst = StrategyInstance.__new__(StrategyInstance)
    inst.name = 's'; inst.current_stage = LifecycleStage.TERMINATED
    inst.lifecycle_events = []; inst.execution_history = []
    inst.last_updated = datetime.now()
    inst.add_event(LifecycleStage.RUNNING, 'restart', success=True)
    assert inst.current_stage == LifecycleStage.TERMINATED


def test_hot_reloader_listener_no_name():
    from core.strategy.strategy_hot_reloader import StrategyHotReloader
    hr = StrategyHotReloader.__new__(StrategyHotReloader)
    hr._lock = __import__('threading').RLock()
    hr._reload_listeners = []
    class Listener:
        def __call__(self, r):
            pass
    fn = Listener()
    hr.add_reload_listener(fn)
    assert fn in hr._reload_listeners
    hr.remove_reload_listener(fn)
    assert fn not in hr._reload_listeners
    with pytest.raises(TypeError):
        hr.add_reload_listener(object())


def test_jit_core_domain():
    import numpy as np
    from backtest.jit_optimizer import optimized_backtest_core
    prices = np.array([10.0, 10.0, 10.0])
    signals = np.array([1.0, 0.0, -1.0])
    pos, cap, ret = optimized_backtest_core(prices, signals, -10000.0, 2.0)
    assert len(pos) == 0
    pos, cap, ret = optimized_backtest_core(prices, signals, 10000.0, 0.5)
    assert len(pos) == 3
