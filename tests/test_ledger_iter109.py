"""迭代109回归:跨池查单/台账损坏/分块状态/胜率合并/信号清理/
服务复活/性能假零/配置校验/截断标记。行为级,非源码字符串。"""
import sqlite3
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest


def test_order_asset_types_only_pooled():
    from core.services.database_service import DatabaseService
    from core.trading.order_repository import OrderRepository
    from core.plugin_types import AssetType
    _old = DatabaseService._ORDER_SUPPORTED_ASSET_TYPES
    try:
        DatabaseService._ORDER_SUPPORTED_ASSET_TYPES = {
            AssetType.STOCK_A, AssetType.FUTURES}
        types = OrderRepository._order_asset_types()
        assert types == [AssetType.STOCK_A, AssetType.FUTURES]
        assert AssetType.STOCK_H not in types
    finally:
        DatabaseService._ORDER_SUPPORTED_ASSET_TYPES = _old


def test_ledger_metadata_corrupt_not_zeroed():
    from core.trading.order_repository import OrderRepository
    repo = OrderRepository.__new__(OrderRepository)
    repo.last_query_error = None
    executed = []

    class _DB:
        def fetch_all(self, sql, params, pool_name=None):
            return [{'metadata': '{corrupt json'}]

        def execute_query(self, sql, params, pool_name=None):
            executed.append(sql)
            return 1

    repo.service_container = SimpleNamespace(resolve=lambda cls: _DB())
    order = SimpleNamespace(order_id='O1', asset_type=SimpleNamespace(value='stock_a'),
                            metadata={'reserved_released': 5.0})
    assert repo.update_order_ledger_metadata(order) is False
    assert executed == []  # 不覆写清零
    assert repo.last_query_error == 'ledger_metadata_corrupt'


def test_chunked_no_date_position_can_sell_next_chunk():
    from backtest.backtest_optimizer import MemoryOptimizedBacktestEngine
    n = 30
    df = pd.DataFrame({'close': [10.0] * n, 'volume': [100000] * n,
                       'code': ['600000'] * n,
                       'signal': [0] * 9 + [1] + [0] * 5 + [-1] + [0] * 14})
    eng = MemoryOptimizedBacktestEngine(chunk_size=10)
    out = eng.run_chunked_backtest(
        df, lambda d, **k: d, signal_col='signal', price_col='close',
        initial_capital=100000)
    assert out['position'].iloc[11] > 0  # 次块已开仓
    assert out['position'].iloc[-1] == 0  # 无日期跨块仍可卖出,不卡死


def test_pending_age_carried_across_chunks():
    from backtest.backtest_optimizer import VectorizedBacktestEngine
    eng = VectorizedBacktestEngine()
    n = 5
    prices = np.full(n, 10.0)
    signals = np.zeros(n)
    can = np.ones(n, dtype=np.bool_)
    days = np.arange(n, dtype=np.float64)
    # init_pending_age=20:首bar age=21>20过期,不按陈旧信号成交
    pos, cap, ret, cash, end_pos, buy_day, pending, age = \
        VectorizedBacktestEngine._core_state(
            prices, signals, can, can, days, 100000.0, 0.0, -1.0, 1.0,
            init_pending=1.0, init_pending_age=20,
            lot_size=1.0, lot_step=1.0)
    assert pending == 0.0
    assert all(p == 0 for p in pos)


def test_win_rate_trade_id_no_collision_and_partial_not_counted():
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    eng = UnifiedBacktestEngine.__new__(UnifiedBacktestEngine)
    eng.results = None
    eng.logger = SimpleNamespace(error=lambda *a, **k: None)
    # 同日同价同向两笔独立round-trip:一盈一亏,胜率应0.5非合并一笔
    eng.trades = [
        {'trade_id': 1, 'entry_date': '2026-01-05', 'entry_price': 10.0,
         'position': 1, 'exit_date': '2026-01-06', 'trade_profit': 100.0},
        {'trade_id': 2, 'entry_date': '2026-01-05', 'entry_price': 10.0,
         'position': 1, 'exit_date': '2026-01-06', 'trade_profit': -50.0},
        # 残仓未平完:partial切片不提前计数
        {'trade_id': 3, 'entry_date': '2026-01-05', 'entry_price': 10.0,
         'position': 1, 'exit_date': '2026-01-06', 'trade_profit': 999.0,
         'partial_close': True},
    ]
    stats = eng._calculate_trade_statistics()
    assert stats['win_rate'] == 0.5
    assert stats['profit_factor'] == 2.0


def test_signal_cleanup_orphans_and_utc_stock_rows(tmp_path):
    from core.strategy.strategy_database import StrategyDatabaseManager
    db_path = tmp_path / 's.sqlite'

    class _Conn:
        def __init__(self, c): self._c = c
        def __enter__(self): return self._c
        def __exit__(self, *a): self._c.close()

    mgr = StrategyDatabaseManager.__new__(StrategyDatabaseManager)
    mgr.logger = SimpleNamespace(info=lambda *a, **k: None,
                                 error=lambda *a, **k: None)
    mgr._lock = __import__('threading').RLock()
    mgr._writes_since_cleanup = 0
    mgr.last_cleanup_error = None
    mgr._get_connection = lambda: _Conn(sqlite3.connect(str(db_path)))
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE strategy_executions (id INTEGER PRIMARY KEY, execution_time TEXT)")
    conn.execute("CREATE TABLE strategy_signals (id INTEGER PRIMARY KEY, execution_id INTEGER)")
    from datetime import datetime, timedelta, timezone
    recent_local = datetime.now().isoformat()
    old_local = (datetime.now() - timedelta(days=40)).isoformat()
    recent_utc = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    old_utc = (datetime.now(timezone.utc) - timedelta(days=40)).strftime('%Y-%m-%d %H:%M:%S')
    conn.executemany("INSERT INTO strategy_executions VALUES (?,?)",
                     [(1, recent_local), (2, old_local), (3, recent_utc), (4, old_utc)])
    conn.executemany("INSERT INTO strategy_signals VALUES (?,?)",
                     [(1, 1), (2, 2), (3, 999)])  # 999孤儿
    conn.commit(); conn.close()
    mgr.cleanup_old_data(30)
    conn = sqlite3.connect(str(db_path))
    exec_ids = [r[0] for r in conn.execute("SELECT id FROM strategy_executions ORDER BY id")]
    sig_ids = [r[0] for r in conn.execute("SELECT id FROM strategy_signals ORDER BY id")]
    conn.close()
    assert exec_ids == [1, 3]  # 近期本地/UTC行保留,过期删
    assert sig_ids == [1]  # 过期信号+孤儿删


def test_base_service_revival_true_reinit():
    from core.services.base_service import BaseService

    class _Svc(BaseService):
        def __init__(self):
            super().__init__(None)
            self.inits = 0
            self.fail = False

        def _do_initialize(self):
            self.inits += 1
            if self.fail:
                raise RuntimeError('boom')

    svc = _Svc()
    svc.initialize(); svc.dispose()
    assert svc._disposed and not svc._initialized
    svc.initialize()  # 真重初始化,不并存矛盾状态
    assert svc._initialized and not svc._disposed and svc.inits == 2
    svc.dispose()
    svc.fail = True
    with pytest.raises(RuntimeError):
        svc.initialize()
    assert svc._disposed and not svc._initialized  # 失败恢复终态


def test_performance_service_fake_zero_and_config_validation():
    from core.services.performance_service import PerformanceService
    svc = PerformanceService.__new__(PerformanceService)
    svc._config = {"monitoring_interval": 5, "optimization_interval": 300,
                   "alert_thresholds": {"cpu_usage": {"warning": 80, "critical": 95},
                                        "memory_usage": {"warning": 85, "critical": 95}},
                   "auto_optimization": True, "max_history_hours": 24}
    import threading
    svc._config_lock = threading.RLock()
    svc._alerts_lock = threading.RLock()
    svc._alerts = []
    svc.last_threshold_error = None
    # 采集失败:不假零、不假安全
    svc._check_thresholds({"system": {"error": "psutil down"}})
    assert svc.last_threshold_error
    assert svc._alerts == []
    # 配置校验:interval<=0/未知键拒绝,部分thresholds深合并保留旧键
    with pytest.raises(ValueError):
        svc.update_config({"monitoring_interval": 0})
    with pytest.raises(ValueError):
        svc.update_config({"bogus": 1})
    svc.update_config({"alert_thresholds": {"cpu_usage": {"warning": 70}}})
    assert svc._config["alert_thresholds"]["cpu_usage"] == {"warning": 70, "critical": 95}
    assert svc._config["alert_thresholds"]["memory_usage"]["warning"] == 85


def test_config_validations():
    from core.gui.rendering.performance_optimizer import PerformanceConfig
    with pytest.raises(ValueError):
        PerformanceConfig(max_fps=0)
    with pytest.raises(ValueError):
        PerformanceConfig(sampling_rate=0)
    from core.webgpu.crosshair_engine import CrosshairConfig
    with pytest.raises(ValueError):
        CrosshairConfig(max_fps=-1)
    from distributed_node.node_config import NodeConfig
    with pytest.raises(ValueError):
        NodeConfig(max_workers=0)
    with pytest.raises(ValueError):
        NodeConfig(port=70000)


def test_es_5d_same_caliber():
    from core.services.advanced_risk_control_service import AdvancedRiskControlService
    svc = AdvancedRiskControlService.__new__(AdvancedRiskControlService)
    rng = np.random.default_rng(7)
    prices = 100 * np.exp(np.cumsum(rng.normal(0, 0.02, 200)))
    import asyncio
    m = asyncio.run(svc._calculate_basic_risk_metrics(
        {'prices': list(prices), 'prices_basis': 'time_series'}))
    if m:
        assert abs(m['expected_shortfall_5d']
                   - m['expected_shortfall_1d'] * np.sqrt(5)) < 1e-12
