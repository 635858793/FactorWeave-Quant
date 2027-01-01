"""iter186 行为回归：回执假成功/身份串号/假健康/配置假应用/容量上限。"""
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _ctx(symbol="600000.SH"):
    from datetime import datetime, timedelta

    from core.strategy_extensions import StrategyContext, TimeFrame
    now = datetime.now()
    return StrategyContext(symbol=symbol, timeframe=TimeFrame.DAILY,
                           start_date=now - timedelta(days=60), end_date=now)


def test_unified_add_kline_fake_receipt_falls_back():
    from core.services.unified_data_manager import UnifiedDataManager
    mgr = object.__new__(UnifiedDataManager)
    mgr._quality_ok_df = lambda data, code: True
    mgr.duckdb_available = True
    mgr.duckdb_operations = SimpleNamespace(
        insert_kline_data=lambda *a, **k: SimpleNamespace(success="false"))
    mgr.asset_identifier = SimpleNamespace(identify_asset_type=lambda c: "stock")
    mgr.asset_manager = SimpleNamespace(get_database_path=lambda t: "/tmp/x.db")
    executed = []

    class _Cursor:
        def execute(self, *a, **k):
            executed.append(a)

        def executemany(self, *a, **k):
            executed.append(a)

    class _Conn:
        def cursor(self):
            return _Cursor()

        def commit(self):
            executed.append("commit")

    @contextmanager
    def _get_conn():
        yield _Conn()

    mgr.db_access = SimpleNamespace(get_connection=_get_conn)
    mgr._db_lock = threading.RLock()
    mgr.clear_cache = lambda **k: None
    df = pd.DataFrame({"date": ["2026-12-30"], "open": [10.0], "high": [11.0],
                       "low": [9.0], "close": [10.5], "volume": [100]})
    mgr.add_kline("600000.SH", "daily", df)
    assert len(executed) >= 1, "假成功回执不得跳过落库兜底"


def test_data_service_wrong_symbol_rejected():
    from core.services.data_service import DataService
    df = pd.DataFrame({"symbol": ["000001.SZ"], "close": [1.0]})
    assert DataService._identity_matches(df, "600000.SH") is False
    assert DataService._identity_matches(
        pd.DataFrame({"close": [1.0]}), "600000.SH",
        SimpleNamespace(symbol="000001.SZ")) is False
    ok = pd.DataFrame({"symbol": ["600000.SH"], "close": [1.0]})
    assert DataService._identity_matches(ok, "600000.SH") is True


def test_mean_reversion_bad_params_rejected():
    from plugins.strategies.mean_reversion_strategy import (
        MeanReversionStrategyPlugin)
    for bad in ({"entry_threshol": 2.0}, {"stop_loss_pct": float("nan")},
                {"position_size_pct": 10}, {"lookback_period": True},
                {"entry_threshold": float("inf")}):
        s = MeanReversionStrategyPlugin()
        assert s.initialize_strategy(_ctx(), bad) is False, bad
        assert getattr(s, "_initialized", False) is not True, bad


def test_vwap_uninitialized_no_signal_no_mutation():
    from plugins.strategies.vwap_reversion_plugin import VWAPReversionPlugin
    p = VWAPReversionPlugin()
    df = pd.DataFrame(
        {"close": [10.0] * 30, "volume": [1000] * 30,
         "symbol": ["600000.SH"] * 30},
        index=pd.date_range(end=pd.Timestamp.now().normalize(), periods=30))
    before = list(df.columns)
    signals = p.generate_signals(df, _ctx())
    assert signals == []
    assert list(df.columns) == before


def test_adaptive_unknown_param_rejected():
    from plugins.strategies.adaptive_strategy import AdaptivePandasStrategy
    s = AdaptivePandasStrategy()
    assert s.initialize_strategy(_ctx(), {"no_such_param_xyz": 1}) is False


def test_cache_service_config_caps():
    from core.services.cache_service import CacheService
    svc = object.__new__(CacheService)
    svc._config = {}
    svc._lock = threading.RLock()
    for bad in ({"max_size": 10**12}, {"default_ttl_minutes": 10**12}):
        assert svc.update_config(bad) is False, bad


def test_ai_prediction_confidence_domain():
    from core.services.ai_prediction_service import AIPredictionService
    svc = object.__new__(AIPredictionService)
    for bad_conf in (2.5, -0.5, True):
        from core.services.ai_prediction_service import PredictionType
        out = svc._format_prediction_result(1, bad_conf, PredictionType.TREND)
        assert out.get("score") is None, out


def test_auto_ml_parameter_space_validation():
    from core.services.auto_ml_optimizer import ParameterSpace
    for kw in (dict(name="x", param_type="uniform",
                    low=float("nan"), high=1.0),
               dict(name="x", param_type="uniform", low=2.0, high=1.0),
               dict(name="x", param_type="nope", low=0.0, high=1.0)):
        with pytest.raises(Exception):
            ParameterSpace(**kw)


def test_risk_metrics_empty_not_zero():
    import math

    from core import risk_metrics as rm
    for fn in (rm.annualized_return, rm.volatility, rm.sharpe_ratio,
               rm.max_drawdown):
        v = fn([])
        assert v is None or (isinstance(v, float) and math.isnan(v)), fn


def test_cost_model_bad_direction_rejected():
    from core.cost_model import CostModel
    with pytest.raises(Exception):
        CostModel().cash_delta(1000, 10.0, is_buy="yes")


def test_trading_engine_future_signal_rejected():
    from datetime import datetime, timedelta

    from core.trading_engine import TradingSignal
    with pytest.raises(Exception):
        TradingSignal(symbol="600000.SH", signal_type="buy", price=10.0,
                      quantity=100,
                      timestamp=datetime.now() + timedelta(days=365))


def test_backtest_result_model_validation():
    from datetime import datetime, timedelta

    from core.services.backtest_result_manager import BacktestResult
    with pytest.raises(Exception):
        BacktestResult(stock_code="", stock_name="x", strategy_name="s",
                       backtest_time=datetime.now() + timedelta(days=30),
                       results={"x": float("nan")}, trades=[123])


def test_moving_average_bool_period_rejected():
    from plugins.strategies.moving_average_strategy import (
        MovingAverageStrategyPlugin)
    s = MovingAverageStrategyPlugin()
    assert s.initialize_strategy(_ctx(), {"fast_period": True}) is False
    assert getattr(s, "_initialized", False) is not True


def test_continuous_learning_terminal_not_rerun():
    from core.ai.continuous_learning_manager import ContinuousLearningManager
    mgr = object.__new__(ContinuousLearningManager)
    mgr.active_tasks = {}
    mgr._lock = threading.RLock()
    task = SimpleNamespace(task_id="t1", status="completed")
    mgr.tasks = {"t1": task}
    out = mgr._execute_learning_task(task)
    assert out["success"] is False and out["terminal"] is True
