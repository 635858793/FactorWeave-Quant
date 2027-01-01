"""iter187 行为回归：别名冲突伪装平仓/回执假成功/身份重复列/模型直构/节点复活。"""
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_risk_alias_conflict_not_closing_exempt():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    mon = EnhancedRiskMonitor()
    order = {'stock_code': '600000', 'code': '000001', 'order_type': 'sell',
             'side': 'buy', 'price': 100, 'quantity': 100000,
             'total_assets': 1000000}
    r = mon.check_order_risk(order)
    passed = r.get('passed') if isinstance(r, dict) else getattr(r, 'passed', None)
    assert passed is not True


def test_circuit_breaker_failure_receipt_counts_failure():
    from core.risk.enhanced_circuit_breaker import (
        CircuitBreakerConfig, EnhancedCircuitBreaker)
    cb = EnhancedCircuitBreaker('t', CircuitBreakerConfig(failure_threshold=2))
    for _ in range(2):
        assert cb.call(lambda: {'success': False}) == {'success': False}
    assert str(getattr(cb.state, 'value', cb.state)).lower() != 'closed'


def test_execution_benchmark_duplicate_identity_column_rejected():
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    bench = ExecutionBenchmarks()
    now = datetime.now()
    dup = pd.DataFrame(
        [['600000', '000001', 10.0, 10.0, 10.0, 10.0, 100]] * 3,
        columns=['symbol', 'symbol', 'open', 'high', 'low', 'close', 'volume'])
    r = bench.calculate_twap(dup, now - timedelta(days=1), now)
    val = r.get('twap') if isinstance(r, dict) else getattr(r, 'twap', r)
    assert val is None or (isinstance(r, dict) and r.get('degraded'))


def test_parameter_grid_set_spec_rejected():
    from backtest.strategy_optimizer import ParameterGrid
    with pytest.raises(Exception):
        ParameterGrid({'x': {5, 50}})
    assert ParameterGrid({'x': [5, 50]}).total_count() == 2


def _account(**kw):
    from core.trading.account_models import Account, AccountStatus
    base = dict(account_id='a1', account_name='n', account_type='stock',
                status=AccountStatus.ACTIVE, balance=100.0,
                available_balance=100.0, frozen_balance=0.0, market_value=0.0,
                total_assets=100.0, profit_loss=0.0, profit_loss_ratio=0.0,
                create_time=datetime.now(), update_time=datetime.now())
    base.update(kw)
    return Account(**base)


def test_account_direct_construct_validation():
    with pytest.raises(Exception):
        _account(account_id='', balance=float('nan'))
    with pytest.raises(Exception):
        _account(available_balance=1e9)
    a = _account(metadata={'nested': {'x': 1}})
    assert a.metadata['nested']['x'] == 1


def test_quality_from_score_domain():
    from core.data.unified_quality_models import DataQuality
    assert DataQuality.from_score(float('inf')) != DataQuality.EXCELLENT
    assert DataQuality.from_score(True) != DataQuality.EXCELLENT
    assert DataQuality.from_score(0.99) == DataQuality.EXCELLENT


def test_data_models_direct_construct_validation():
    from core.data.models import MarketData, StockInfo
    with pytest.raises(Exception):
        StockInfo(code='', market_cap=float('nan'))
    with pytest.raises(Exception):
        MarketData(open=True, close=float('inf'), volume=-1)


def test_industry_update_fake_receipt_returns_false():
    from core.services.industry_service import IndustryService
    svc = object.__new__(IndustryService)
    svc._initialized = True
    svc._disposed = False
    svc._industry_manager = SimpleNamespace(
        update_industry_data=lambda force=False: 'false', last_fetch_error=None)
    svc.clear_cache = lambda: None
    assert svc.update_industry_data() is False


def test_node_unavailable_bare_heartbeat_not_revived():
    from core.services.distributed_service import DistributedTaskScheduler
    svc = DistributedTaskScheduler()
    svc.register_node({'node_id': 'n1', 'host': '127.0.0.1', 'port': 9001,
                       'status': 'unavailable', 'capabilities': ['data_import']})
    svc.node_heartbeat({'node_id': 'n1'})
    node = svc.nodes['n1']
    assert str(getattr(node.status, 'value', node.status)) != 'active'
