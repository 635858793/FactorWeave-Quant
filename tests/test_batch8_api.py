"""批次8 API/部署高危回归。"""
import asyncio
import json
import os
import stat

import pytest
from fastapi import HTTPException


def test_production_config_redacts_and_0600(tmp_path, monkeypatch):
    monkeypatch.setenv('API_KEY', 'super-secret-value-xyz')
    monkeypatch.setenv('ENCRYPTION_KEY', 'another-secret-abc')
    from deployment.production_config import ProductionConfig, Environment
    c = ProductionConfig(Environment.PRODUCTION)
    cfg = c.get_complete_config()
    assert cfg['security']['api_key'] == '***REDACTED***'
    p = tmp_path / 'cfg.json'
    c.save_config(str(p))
    text = p.read_text()
    assert 'super-secret' not in text and 'another-secret' not in text
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert c.ui.host == '127.0.0.1'


def test_start_production_default_env():
    src = open('deployment/scripts/start_production.py').read()
    assert "os.getenv('ENVIRONMENT', 'production')" in src


def test_meter_units_expensive_pricing():
    from core.api_security import SecurityMiddleware as M
    body = json.dumps({'data': [{'close': 1}] * 20000}).encode()
    assert M._meter_units('/api/backtest', body) == 4
    body = json.dumps({'stock_codes': ['000001'] * 50}).encode()
    assert M._meter_units('/api/hybrid/recommendation', body) == 5
    assert M._meter_units('/api/usage', b'{}') == 1


def test_per_tenant_concurrency_cap():
    from core.api_security import SecurityMiddleware as M
    from core.api_tenancy import Tenant
    mw = M(app=None, tenants=None, rate_limit_check=lambda k: True)
    t = Tenant('t1', 'free', 'x' * 64)
    assert mw._acquire(t, '/api/backtest')
    assert mw._acquire(t, '/api/backtest')
    assert not mw._acquire(t, '/api/backtest')  # free 上限2
    mw._release(t, '/api/backtest')
    assert mw._acquire(t, '/api/backtest')
    assert mw._acquire(t, '/api/usage')  # 非贵计算不限


def test_endpoint_error_codes_not_200():
    import api_server as api
    with pytest.raises(HTTPException) as e:
        api.run_backtest({'data': []})
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        api.run_backtest({'data': [{'open': 1}]})
    assert e.value.status_code == 400  # 缺 close, 且 compute 未标记可退款
    with pytest.raises(HTTPException) as e:
        api.ai_select_stocks({'stock_data': []})
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        api.ai_diagnosis({'result': {}})
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        api.ai_optimize_params({'data': []})
    assert e.value.status_code == 400


def test_legacy_key_entropy():
    import api_server as api
    assert not api._key_entropy_ok('a' * 40)
    assert not api._key_entropy_ok('short-key-123456')
    assert api._key_entropy_ok('Xk9$mQ2!vR7#zL4&pW8@nB3%tY6^hJ5*')


def test_readiness_and_health():
    import api_server as api
    assert api.health_check()['status'] in ('healthy', 'degraded')
    try:
        r = api.readiness_check()
        assert r['status'] == 'ready'
    except HTTPException as e:
        assert e.status_code == 503


def test_cache_warm_validation():
    import api_server as api
    # engine 不可用时先 503; 有 engine 时参数校验 400。二者都不假成功。
    with pytest.raises(HTTPException) as e:
        asyncio.run(api.warm_hybrid_cache({'user_ids': 'notalist'}))
    assert e.value.status_code == 400
