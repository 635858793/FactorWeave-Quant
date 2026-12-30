"""批次8: API计量口径与SSRF端口。"""
import json
from core.api_security import SecurityMiddleware
from core.security.url_validator import validate_url


def test_meter_hybrid_and_recommend():
    body = json.dumps({'stock_codes': ['x'] * 500}).encode()
    assert SecurityMiddleware._meter_units('/api/hybrid/recommendation', body) == 50
    assert SecurityMiddleware._meter_units('/api/ai/recommend_strategy', b'{}') == 20
    body2 = json.dumps({'candidate_strategies': ['a'] * 50}).encode()
    assert SecurityMiddleware._meter_units('/api/ai/recommend_strategy', body2) == 5


def test_meter_param_space_key_cap():
    body = json.dumps({'param_space': {f'k{i}': [1] for i in range(100)},
                       'data': []}).encode()
    assert SecurityMiddleware._meter_units('/api/ai/optimize_params', body) == 1


def test_validate_url_bad_port_no_crash():
    ok, reason = validate_url('https://example.com:99999/x', dns_resolve=False)
    assert ok is False and '端口' in reason
