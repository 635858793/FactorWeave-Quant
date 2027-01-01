import math
from datetime import datetime, timedelta

import pandas as pd
import pytest


def test_take_profit_adaptive_not_nameerror():
    from core.trading.position_risk_monitor import PositionRiskMonitor
    m = PositionRiskMonitor()
    dates = pd.date_range(end=pd.Timestamp.now().normalize(), periods=30)
    k = pd.DataFrame({'date': dates, 'open': [9.5]*30, 'high': [10.2]*30,
                      'low': [9.0]*30, 'close': [9 + i/29 for i in range(30)],
                      'volume': [1000]*30, 'symbol': ['600000.SH']*30})
    tp = m.get_dynamic_take_profit('600000.SH', 10.0, position=100, data=k)
    assert tp > 10.0
    assert m.last_degraded != 'stale_or_insufficient_kline' or tp != pytest.approx(10.2)


def test_signal_panel_shared_dates_and_string_market_state():
    from signals.signal_generation import generate_enhanced_trading_signals, optimize_signal_generation
    df = pd.DataFrame({'date': ['2026-01-01', '2026-01-02', '2026-01-03']*2,
                       'symbol': ['600000.SH']*3 + ['000001.SZ']*3,
                       'buy_prob': [0.9]*6, 'sell_prob': [0.05]*6,
                       'market_state': ['-1']*6})
    out = generate_enhanced_trading_signals(df)
    assert (out['signal'] == 0).all()  # 字符串熊市也过滤买入,panel共享日期不误杀
    with pytest.raises(ValueError):
        optimize_signal_generation(pd.DataFrame({
            'date': ['2099-01-03', '2099-01-02'], 'buy_prob': [.9, .9],
            'sell_prob': [.05, .05], 'hold_prob': [.05, .05]}))
    warm = optimize_signal_generation(pd.DataFrame({
        'buy_prob': [.9]*10, 'sell_prob': [.05]*10, 'hold_prob': [.05]*10,
        'volatility_20d': [.2]*10}))
    assert 'volatility_warmup_unassessed' in warm.attrs.get('degraded', '')


def test_signal_filters_bool_prob_and_missing_col():
    from signals.signal_filters import filter_signals_by_volatility, combine_signal_filters
    df = pd.DataFrame({'signal': [1, -1], 'volatility': [9, 9],
                       'buy_prob': [True, 0], 'sell_prob': [0, True]})
    out = filter_signals_by_volatility(df, threshold=1.5)
    assert list(out['filtered_by_volatility']) == [0, 0]
    df2 = pd.DataFrame({'signal': [1, -1], 'filtered_a': [1, -1]})
    out2 = combine_signal_filters(df2, filter_cols=['filtered_a', 'filtered_missing'])
    assert out2.attrs.get('partial') is True


def test_market_regime_future_rejected():
    from signals.market_regime import detect_market_volatility, identify_trend_reversal
    df = pd.DataFrame({'date': ['2099-01-03', '2099-01-02', '2099-01-01'],
                       'close': [10.0, 10.1, 10.2]})
    with pytest.raises(ValueError):
        detect_market_volatility(df)
    with pytest.raises(ValueError):
        identify_trend_reversal(df)


def test_benchmark_single_bar_partial():
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    b = ExecutionBenchmarks()
    now = datetime.now()
    k = pd.DataFrame({'datetime': [now - timedelta(minutes=30)], 'high': [10.0],
                      'low': [10.0], 'close': [10.0], 'volume': [100], 'symbol': ['600000.SH']})
    v = b.calculate_twap(k, now - timedelta(hours=1), now)
    assert v == 10.0 and b.last_twap_coverage <= 0.5
    assert b.last_twap_degraded == 'single_bar_partial'


def test_compliance_simulated_preserved(tmp_path):
    from core.risk.compliance_audit_logger import ComplianceAuditLogger
    from types import SimpleNamespace
    logger = ComplianceAuditLogger(db_path=str(tmp_path / 'audit.db'))
    captured = []
    logger._log_record = captured.append
    logger._on_order_submitted_success(SimpleNamespace(
        order_id='o1', exchange_order_id='e1', asset_type='stock',
        account_id='a1', simulated=True))
    assert captured and captured[0].context['simulated'] is True


def test_config_unknown_keys_rejected():
    from core.trading.simnow_config import SimNowConfig
    with pytest.raises(ValueError):
        SimNowConfig(environment=123)
    from core.trading.interfaces.ctp_config import CTPConfigManager
    with pytest.raises(ValueError):
        CTPConfigManager().load_from_dict({'use_simulaton': False})
    from core.services.gpu_acceleration_manager import GPUAccelerationConfig
    with pytest.raises(ValueError):
        GPUAccelerationConfig.from_dict({'memory_limit_mb': -5})
    with pytest.raises(ValueError):
        GPUAccelerationConfig.from_dict({'typo_key': 1})


def test_quote_bool_and_volume_and_future():
    from plugins.data_sources.stock.miniqmt_plugin import _pos, _nonneg, _stale_unknown
    assert _pos(True) is None and _nonneg(True) is None
    assert _nonneg(float('nan')) is None and _nonneg(-5) is None and _nonneg(None) is None
    assert _stale_unknown(datetime(2099, 1, 1)) is True


def test_distributed_models_consistency():
    from distributed_node.api.models import TaskResult, TaskStatus, APIResponse, NodeHealth, TaskRequest
    with pytest.raises(Exception):
        TaskResult(task_id='t1', status=TaskStatus.COMPLETED, result={},
                   completed_at=datetime.now())
    with pytest.raises(Exception):
        TaskResult(task_id='t1', status=TaskStatus.FAILED, result={'success': True}, error='x')
    with pytest.raises(Exception):
        TaskResult(task_id='t1', status=TaskStatus.PENDING, completed_at=datetime.now())
    with pytest.raises(Exception):
        APIResponse(success=True, error='boom')
    with pytest.raises(Exception):
        NodeHealth(node_id=' ', node_name='n', status='healthy',
                   last_heartbeat=datetime.now() + timedelta(days=365))
    with pytest.raises(Exception):
        TaskRequest(task_id='   ', task_type='custom')


def test_disk_cache_ttl_and_index_poison(tmp_path):
    from core.services.cache_service import DiskCache, CacheConfig
    c = DiskCache(CacheConfig(), str(tmp_path))
    assert c.set('k', {'a': 1}, ttl=60) is True
    assert c.get('k') == {'a': 1}
    assert c.set('bad', 1, ttl=-5) is False
    assert c.set('bad2', 1, ttl=float('inf')) is False
    c._index['k']['access_count'] = 'bad'
    assert c.get('k') == {'a': 1}  # 坏字段不删有效值


def test_outliers_int_and_flat_spike():
    from data.data_loader import handle_outliers
    from data.data_preprocessing import detect_and_handle_outliers
    df = pd.DataFrame({'feat': [1]*7 + [1000]})
    out = handle_outliers(df)
    assert out['feat'].iloc[-1] < 1000
    s = detect_and_handle_outliers(pd.Series([1.0]*7 + [1000.0]))
    assert s.iloc[-1] < 1000


def test_sector_safe_float_nan():
    from core.services.sector_data_service import SectorDataService
    svc = SectorDataService.__new__(SectorDataService)
    assert math.isnan(svc._safe_float_convert(True))
    assert math.isnan(svc._safe_float_convert('--'))
    assert math.isnan(svc._safe_float_convert('inf'))
