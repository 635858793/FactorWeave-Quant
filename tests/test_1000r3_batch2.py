"""第三轮1000批次2: API并发闸前置/分页/计量同口径回归。"""
import asyncio
import json

from core.api_security import SecurityMiddleware


class _Tenant:
    tenant_id = "t1"
    plan = "free"
    is_admin = False


class _Tenants:
    def authenticate(self, key):
        return _Tenant() if key == "k" else None

    def check_quota(self, t):
        return True, {"month": "2026-12"}

    def meter(self, t, units=1):
        return True, {"month": "2026-12"}

    def refund(self, t, month=None, units=1):
        pass


def _scope(path="/api/backtest"):
    return {"type": "http", "path": path, "headers": [(b"x-api-key", b"k")],
            "client": ("127.0.0.1", 1)}


def test_concurrency_gate_before_body_buffering():
    """慢速未完成 body 也占并发名额: 第3个贵请求直接429。"""
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    mw = SecurityMiddleware(app, _Tenants(), lambda k: True)
    sent = []

    async def send(msg):
        sent.append(msg)

    async def slow_receive():
        await asyncio.sleep(10)
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def run():
        tasks = [asyncio.create_task(mw(_scope(), slow_receive, send))
                 for _ in range(2)]
        await asyncio.sleep(0.05)
        assert mw._inflight.get("t1") == 2  # 缓冲期已占名额
        await mw(_scope(), slow_receive, send)  # 第3个应立即429
        for t in tasks:
            t.cancel()

    asyncio.run(run())
    statuses = [m["status"] for m in sent if m["type"] == "http.response.start"]
    assert 429 in statuses


def test_metering_recommend_capped_at_handler_truncation():
    body = json.dumps({"candidate_strategies": list(range(5000))}).encode()
    assert SecurityMiddleware._meter_units("/api/ai/recommend_strategy", body) == 5


def test_metering_optimize_row_factor_aligned_with_backtest():
    body = json.dumps({"param_space": {"fast": [5]},
                       "data": [[1]] * 200000}).encode()
    # 1组合 x ceil(200000/5000)=40, 与 backtest 同口径(此前200)
    assert SecurityMiddleware._meter_units("/api/ai/optimize_params", body) == 40


def test_paginate_helper():
    import api_server
    page, total = api_server._paginate(list(range(250)), 100, 200)
    assert page == list(range(200, 250)) and total == 250
