"""迭代201行为回归:保证金冻结核对/终态保护键/身份全键互核/回执深查/脱敏。"""
import math

import pytest


def test_margin_settle_requires_full_reserved_frozen():
    import threading
    from types import SimpleNamespace
    from core.trading.account_manager import AccountManager
    am = object.__new__(AccountManager)
    am._shutdown = False; am._account_lock = threading.RLock()
    am.last_save_account_error = None
    acct = SimpleNamespace(account_id='A', status='active', balance=1000.,
                           available_balance=990., frozen_balance=10.,
                           update_time=None)
    am._accounts = {'A': acct}
    am.repository = SimpleNamespace(save_account=lambda a: True)
    am._publish_safe = lambda *a, **k: None
    # 冻结10 < 预留1010(保证金1000+费用10):拒绝且余额不动
    assert am.settle_margin_open('A', 1010., 5., 1000., 0.) is False
    assert (acct.frozen_balance, acct.available_balance, acct.balance) == (10., 990., 1000.)


def test_suspended_unknown_fail_closed():
    from core.quant_rules import is_suspended
    assert is_suspended(None, float('nan')) is True
    assert is_suspended(None, 2) is True
    assert is_suspended(None, 1) is False
    assert is_suspended(None, 0) is True


def test_closing_aliases_pass_circuit_gate():
    from core.quant_rules import risk_gate
    for side in ('sell_to_close', 'buy_to_cover', 'buy_to_close'):
        ok, _ = risk_gate(side, True)
        assert ok is True, side
    ok, _ = risk_gate('sell_to_open', True)
    assert ok is False


def test_idempotency_key_no_sentinel_collision():
    from core.quant_rules import IdempotencyRegistry
    a = IdempotencyRegistry.derive_key(None, '000001.SZ', 'buy', 100, 10.0, 'n')
    b = IdempotencyRegistry.derive_key('\x00None', '000001.SZ', 'buy', 100, 10.0, 'n')
    assert a != b


def test_stamp_tax_rejects_str_container_and_nan():
    from core.cost_model import stamp_tax_rates_for_dates
    with pytest.raises((ValueError, TypeError)):
        stamp_tax_rates_for_dates('20200101', 0.0005)
    with pytest.raises((ValueError, TypeError)):
        stamp_tax_rates_for_dates(['2020-01-01'], float('nan'))


def test_parameter_range_empty_values_rejected_and_copied():
    from core.strategy.parameter_manager import ParameterRange
    with pytest.raises((ValueError, TypeError)):
        ParameterRange(1, 10, values=[])
    vals = [1, 2, 3]
    pr = ParameterRange(1, 10, values=vals)
    vals.append(9)
    assert 9 not in pr.generate_values(10, deterministic=True)


def test_fundamental_identity_no_default_pass():
    from core.services.fundamental_data_manager import _identity_ok
    assert _identity_ok({}, '000001.SZ') is False


def test_node_config_host_injection_rejected():
    from distributed_node.node_config import NodeConfig
    for bad in ('127.0.0.1@evil.example', 'a b', 'x/y'):
        with pytest.raises(Exception):
            NodeConfig(master_host=bad)


def test_api_response_nonfinite_rejected():
    from distributed_node.api.models import APIResponse
    with pytest.raises(Exception):
        APIResponse(success=True, data={'x': float('nan')})


def test_quality_report_bool_price_invalid():
    import pandas as pd
    from data.data_loader import generate_quality_report
    df = pd.DataFrame({'open': [True], 'high': [True], 'low': [True],
                       'close': [True], 'volume': [True]})
    rep = generate_quality_report(df)
    assert rep['is_valid'] is False and rep['errors']
