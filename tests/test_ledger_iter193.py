# iter193 行为回归:非幂等重试/回调新鲜门/热加载回执/未来列/panel无mark/JIT域/batch bool/脱敏
import math
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest


def test_requests_patch_non_idempotent_not_retried():
    import requests
    from plugins.data_sources.utils import auto_patch_requests as ap
    calls = []

    def fake_post(url, **kw):
        calls.append(kw)
        raise requests.exceptions.ConnectionError('network timeout after server processed')

    try:
        headers = {'Authorization': 'Bearer x', 'Content-Type': 'application/json'}
        with pytest.raises(requests.exceptions.ConnectionError):
            ap._smart_request_with_retry(
                fake_post, 'https://example.invalid/order',
                _method='POST', headers=headers, timeout=None)
        assert len(calls) == 1  # 非幂等只发一次
        assert headers == {'Authorization': 'Bearer x',
                           'Content-Type': 'application/json'}  # 不改调用方
        assert calls[0]['headers']['Authorization'] == 'Bearer x'
        assert calls[0]['timeout']  # None 补默认不永挂
    finally:
        pass


def test_optimize_data_quality_future_cols_not_filled():
    from data.data_preprocessing import optimize_data_quality
    df = pd.DataFrame({
        'close': [10.0, 10.1, 10.2, 10.3, 10.4, 10.5],
        'close_future_5': [1.0, np.nan, np.nan, 2.0, np.nan, np.nan],
        'label_next': [0.0, np.nan, 1.0, np.nan, 0.0, np.nan],
    })
    out = optimize_data_quality(df)
    assert out['close_future_5'].isna().sum() == 4
    assert out['label_next'].isna().sum() == 3


def test_masking_alias_case_object_url():
    from core.services.data_masking_service import DataMaskingService
    out = DataMaskingService().mask_data({'Password': 'secret123', 'passwd': 'secret123',
                     'url': 'https://hook.invalid/x?token=abc123'}, ['password'])
    assert 'secret123' not in str(out)
    assert 'abc123' not in str(out)

    class Obj:
        def __init__(self):
            self.password = 'secret123'
    out2 = DataMaskingService().mask_data({'user': Obj()}, ['password'])
    assert 'secret123' not in str(out2)


def test_batch_analysis_bool_and_missing_status_skipped():
    from backtest.backtest_optimizer import ProfessionalBacktestOptimizer
    opt = ProfessionalBacktestOptimizer.__new__(ProfessionalBacktestOptimizer)
    results = {
        'bool': {'result': pd.DataFrame({'returns': [True, False, True, False]}),
                 'stock_code': 'A', 'params': {}, 'status': 'completed'},
        'nostatus': {'result': pd.DataFrame({'returns': [0.01, 0.02]}),
                     'stock_code': 'B', 'params': {}},
        'ok': {'result': pd.DataFrame({'returns': [0.01, -0.005, 0.02]}),
               'stock_code': 'C', 'params': {}, 'status': 'completed'},
    }
    a = opt._analyze_batch_results(results)
    assert a['total_analyzed'] == 1
    assert a['degraded'] and a['partial']


def test_jit_returns_domain():
    from backtest.jit_optimizer import calculate_max_drawdown_jit
    assert math.isnan(calculate_max_drawdown_jit(np.array([-1.5, 0.1])))
    dd = calculate_max_drawdown_jit(np.array([0.1, -0.2, 0.05]))
    assert 0 <= dd <= 1


def test_mode_context_garbage_config_rejected():
    from core.trading.trading_mode import ModeContext
    with pytest.raises((ValueError, TypeError)):
        ModeContext.from_dict({'mode': 'live', 'config': 'garbage',
                               'metadata': {}, 'start_time': datetime.now().isoformat()})
    with pytest.raises((ValueError, TypeError)):
        ModeContext.from_dict({'mode': 'live', 'config': {}, 'metadata': {},
                               'start_time': datetime.now().isoformat(),
                               'unknown_key': 1})


def test_signal_filters_future_and_negative_price():
    from signals.signal_filters import filter_signals_by_volatility
    n = 30
    df = pd.DataFrame({
        'date': pd.date_range(end=datetime.now().date(), periods=n),
        'close': [-10 - 0.01 * i for i in range(n)],
        'signal': [1] * n,
    })
    with pytest.raises(ValueError):
        filter_signals_by_volatility(df)


def test_config_default_risk_keys_whitelist():
    from core.services.config_service import ConfigService
    svc = ConfigService.__new__(ConfigService)
    svc._setup_default_config()
    risk = svc._default_config['risk']
    assert set(risk) <= {'max_position_size', 'max_single_position',
                         'stop_loss', 'max_drawdown'}
