"""Pure-ASGI API security middleware (no FastAPI/GUI imports).

Counts streamed request-body bytes (chunked-safe), enforces admin scope
on the whole hybrid-cache subtree, meters tenant quota before handling
(optimize_params 预扣组合数个单位) and refunds on HTTP errors and legacy
HTTP-200 error payloads -- but only before compute starts: handler 置
state["compute_started"]=True 后失败不再退款, 防跑完贵计算再报错白嫖配额。
Admin scope/免计量只认 tenant.is_admin(显式授予), legacy 默认普通租户。
"""
import asyncio
import json
import os
import threading


class SecurityMiddleware:
    """Pure ASGI security middleware.

    BaseHTTPMiddleware + Content-Length alone let chunked bodies bypass the
    size cap, and exact-path admin checks let /api/hybrid/cache/warm through
    for non-admin tenants. This counts streamed body bytes, applies admin
    scope to the whole cache subtree, and refunds quota for legacy
    HTTP-200 error payloads ({result|status: "error"} / {success: false}).
    """

    MAX_BODY_BYTES = 32 * 1024 * 1024
    MAX_INSPECT_BYTES = 2 * 1024 * 1024
    MAX_OPTIMIZE_COMBINATIONS = 10000  # 与 api_server optimize 上限一致

    # per-tenant 并发上限 (贵计算): 旧版只有 60/min 速率, 单租户可并行
    # 占满全部 worker。按 plan 分档, 超限 429 不扣配额。
    CONCURRENCY = {"free": 2, "starter": 4, "pro": 8}
    # 全局贵计算上限: 多租户各占满per-tenant可占满anyio线程池(默认40);
    # admin计全局不计per-tenant。env可调, 默认24给廉价端点留线程。
    try:
        GLOBAL_EXPENSIVE = min(64, max(1, int(os.environ.get(
            "FACTOR_GLOBAL_EXPENSIVE_CONCURRENCY", "24"))))
    except (TypeError, ValueError):
        GLOBAL_EXPENSIVE = 24
    EXPENSIVE = {"/api/backtest", "/api/analyze", "/api/ai/select_stocks",
                 "/api/ai/recommend_strategy", "/api/ai/optimize_params",
                 "/api/hybrid/recommendation"}

    def __init__(self, app, tenants, rate_limit_check):
        self.app = app
        self._tenants = tenants
        self._rate_limit_check = rate_limit_check
        self._inflight = {}
        self._global_inflight = 0
        self._inflight_lock = threading.Lock()

    def _acquire(self, tenant, path):
        if path not in self.EXPENSIVE:
            return True
        is_admin = getattr(tenant, 'is_admin', False) is True
        cap = self.CONCURRENCY.get(getattr(tenant, 'plan', 'free'), 2)
        with self._inflight_lock:
            if self._global_inflight >= self.GLOBAL_EXPENSIVE:
                return False
            cur = self._inflight.get(tenant.tenant_id, 0)
            if not is_admin and cur >= cap:
                return False
            self._inflight[tenant.tenant_id] = cur + 1
            self._global_inflight += 1
            return True

    def _release(self, tenant, path):
        if path not in self.EXPENSIVE:
            return
        self._release_id(tenant.tenant_id)

    def _release_id(self, tenant_id):
        with self._inflight_lock:
            cur = self._inflight.get(tenant_id, 0)
            if cur <= 0:
                return
            if cur <= 1:
                self._inflight.pop(tenant_id, None)
            else:
                self._inflight[tenant_id] = cur - 1
            self._global_inflight = max(0, self._global_inflight - 1)

    @staticmethod
    def _header(scope, name: bytes):
        for k, v in scope.get("headers", []):
            if k.lower() == name:
                return v.decode("latin-1")
        return None

    @staticmethod
    async def _send_json(send, status: int, payload: dict):
        body = json.dumps(payload).encode("utf-8")
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})

    @staticmethod
    def _is_error_payload(body: bytes) -> bool:
        try:
            data = json.loads(body.decode("utf-8"))
        except Exception:
            return False
        if not isinstance(data, dict):
            return False
        if data.get("success") is False or data.get("degraded") is True:
            return True
        if data.get("error"):
            return True  # R6: {error: ...} 形状
        return (data.get("result") == "error"
                or data.get("status") in ("error", "degraded", "unavailable"))

    MAX_OPTIMIZE_ROWS = 200000
    BODY_RECEIVE_TIMEOUT = 30  # 秒, 防慢速连接长期占缓冲
    COMPUTE_TIMEOUT = 120  # 秒, 贵计算超时回 504 (线程无法强杀, 见 __call__)

    @classmethod
    def _data_rows(cls, data) -> int:
        # 列式 dict 取最长列;迭代+深度上限,深嵌套不爆递归
        _best = 0
        _stack = [(data, 0)]
        while _stack:
            _v, _d = _stack.pop()
            if isinstance(_v, dict):
                if _d < 32:
                    _stack.extend((x, _d + 1) for x in _v.values())
                else:
                    _best = max(_best, 1000000)  # 超深按上限计量fail-closed
            elif isinstance(_v, (list, tuple)):
                _best = max(_best, len(_v))
        return _best

    @classmethod
    def _meter_units(cls, path: str, body: bytes) -> int:
        """optimize_params 按 组合数 × 数据行数因子 预扣; 其余 1/请求。

        批次4: 此前只算组合数, 1 组合 × 20 万行与 1 组合 × 10 行同价,
        配额与实际计算量脱钩。行数因子 = ceil(rows/1000)。
        组合/行数超上限或参数不合法时只扣 1: handler 校验即报错退款。
        """
        path = path.rstrip("/")
        if path in ("/api/backtest", "/api/analyze", "/api/ai/select_stocks"):
            # 贵计算按数据行数定价: ceil(rows/5000), 上限行数由 handler 校验退款
            try:
                data = json.loads(body.decode("utf-8")) if body else {}
                if isinstance(data, dict):
                    rows = 0
                    for key in ("data", "kline_data", "stock_data"):
                        rows = max(rows, cls._data_rows(data.get(key)))
                    pd_ = data.get("portfolio_data")
                    if isinstance(pd_, dict):
                        rows = max(rows, sum(cls._data_rows(
                            v.get("data", v) if isinstance(v, dict) else v)
                            for v in pd_.values()))
                    if rows > 1000000:  # 超限按上限计量,不回1便宜
                        rows = 1000000
                    # select_stocks含逐股解释计算,行数因子更密(迭代102)
                    _div = 1000 if path == "/api/ai/select_stocks" else 5000
                    return max(1, -(-rows // _div))
            except Exception:
                return 1
            return 1
        if path in ("/api/ai/recommend_strategy", "/api/hybrid/recommendation"):
            try:
                data = json.loads(body.decode("utf-8")) if body else {}
                n = 0
                if isinstance(data, dict):
                    for key in ("candidate_strategies", "stock_codes"):
                        v = data.get(key)
                        if isinstance(v, (list, tuple)):
                            n = max(n, len(v))
                # hybrid stock_codes 上限500不截断50; recommend省略候选评估全部(≤200)
                if path == "/api/hybrid/recommendation":
                    _ctx = data.get("context") if isinstance(data, dict) else None
                    _ctx_units = 0
                    try:
                        _ctx_units = len(json.dumps(_ctx, default=str)) // 65536
                    except Exception:
                        _ctx_units = 0
                    return max(1, -(-min(n, 500) // 10)) + min(_ctx_units, 32)
                if n == 0:
                    return 20  # 省略候选=评估全部策略上限200
                return max(1, -(-min(n, 50) // 10))
            except Exception:
                return 1
        if path != "/api/ai/optimize_params":
            return 1
        try:
            data = json.loads(body.decode("utf-8")) if body else {}
            if not isinstance(data, dict):
                return 1
            space = data.get("param_space", {"fast": [5, 10], "slow": [20, 50]})
            if not isinstance(space, dict) or not space:
                return 1
            if len(space) > 20:
                return 1
            combos = 1
            for values in space.values():
                if not isinstance(values, (list, tuple)) or not values:
                    return 1
                combos *= len(values)
                if combos > cls.MAX_OPTIMIZE_COMBINATIONS:
                    return 1
            rows = cls._data_rows(data.get("data"))
            if rows > cls.MAX_OPTIMIZE_ROWS:
                rows = cls.MAX_OPTIMIZE_ROWS
            row_factor = max(1, -(-rows // 5000))  # 与 backtest 行数定价同口径
            return max(1, combos * row_factor)
        except Exception:
            return 1

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if not (path.startswith("/api/") and path not in ("/api/health", "/api/readiness")):
            await self.app(scope, receive, send)
            return

        _cl = self._header(scope, b"content-length")
        if _cl and _cl.isdigit() and int(_cl) > self.MAX_BODY_BYTES:
            await self._send_json(send, 413, {"detail": "Request body too large"})
            return
        tenant = await asyncio.to_thread(
            self._tenants.authenticate, self._header(scope, b"x-api-key"))
        # R6: 限流按租户(反代后全体共享 IP 桶会互相 DoS); 未鉴权按 IP 单独桶
        client = scope.get("client") or ("unknown", 0)
        _rl_key = (f"tenant:{tenant.tenant_id}" if tenant is not None
                   else f"ip:{client[0] if client else 'unknown'}")
        if not self._rate_limit_check(_rl_key):
            await self._send_json(send, 429, {"detail": "Rate limit exceeded. Max 60 requests per minute."})
            return
        if tenant is None:
            await self._send_json(send, 401, {"detail": "Invalid or missing API key"})
            return
        _norm = path.rstrip("/") or "/"  # R6: 尾斜杠归一, 防 307 绕检查/误扣
        is_admin_path = (_norm == "/api/sector/fund-flow/import"
                         or _norm == "/api/hybrid/cache"
                         or _norm.startswith("/api/hybrid/cache/")
                         or _norm.startswith("/api/strategy/performance/"))
        is_admin = getattr(tenant, "is_admin", False) is True
        if is_admin_path and not is_admin:
            await self._send_json(send, 403, {"detail": "Admin scope required"})
            return

        # 并发闸必须在缓冲请求体之前: 否则慢速连接在缓冲期不受
        # 并发上限约束, 单租户可驻留 60 x 32MB。
        if not self._acquire(tenant, _norm):
            await self._send_json(send, 429, {"detail": "Too many concurrent expensive requests for tenant"})
            return
        # 计数身份在 acquire 时刻冻结: authenticate 原地改共享 Tenant,
        # 请求中途 is_admin 翻转会让 _release 提前返回致计数永泄漏
        _counted = _norm in self.EXPENSIVE
        _tid = tenant.tenant_id
        if _norm not in self.EXPENSIVE:
            try:
                await self._buffer_and_dispatch(scope, receive, send, tenant, _norm)
            finally:
                if _counted:
                    self._release_id(_tid)
            return
        # 贵计算超时: 同步 handler 在线程池无法强杀。超时先回 504 并
        # 抑制迟到响应, 但并发槽持有到任务真结束才释放, 防超时后
        # 立刻再占满 worker 绕过并发上限。配额不退 (计算已消耗)。
        timed_out = {"v": False}

        async def guarded_send(message):
            if not timed_out["v"]:
                await send(message)

        task = asyncio.ensure_future(
            self._buffer_and_dispatch(scope, receive, guarded_send, tenant, _norm))
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=self.COMPUTE_TIMEOUT)
        except asyncio.TimeoutError:
            timed_out["v"] = True
            task.add_done_callback(lambda _t: _counted and self._release_id(_tid))
            await self._send_json(send, 504, {
                "detail": f"Expensive request timed out after {self.COMPUTE_TIMEOUT}s"})
            return
        except BaseException:
            # 断开/取消: shield计算仍占worker,槽持有到真结束
            if _counted:
                if task.done(): self._release_id(_tid)
                else: task.add_done_callback(lambda _t: self._release_id(_tid))
            raise
        if _counted:
            self._release_id(_tid)

    async def _buffer_and_dispatch(self, scope, receive, send, tenant, _norm):
        # Buffer/count the request body (chunked-safe) and replay it.
        body_parts = []
        body_size = 0
        # 总时限而非每 chunk: 滴漏发送此前可无限期占并发槽+缓冲
        _deadline = asyncio.get_event_loop().time() + self.BODY_RECEIVE_TIMEOUT
        while True:
            try:
                _remain = _deadline - asyncio.get_event_loop().time()
                if _remain <= 0:
                    raise asyncio.TimeoutError()
                message = await asyncio.wait_for(receive(), timeout=_remain)
            except asyncio.TimeoutError:
                await self._send_json(send, 408, {"detail": "Request body receive timeout"})
                return
            if message["type"] == "http.disconnect":
                return
            if message["type"] != "http.request":
                continue
            chunk = message.get("body", b"")
            body_size += len(chunk)
            if body_size > self.MAX_BODY_BYTES:
                await self._send_json(send, 413, {"detail": "Request body too large"})
                return
            body_parts.append(chunk)
            if not message.get("more_body", False):
                break
        replayed = False

        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": b"".join(body_parts),
                        "more_body": False}
            return await receive()

        await self._dispatch(scope, receive, send, tenant, _norm, body_parts, replay_receive)

    async def _dispatch(self, scope, receive, send, tenant, _norm, body_parts, replay_receive):
        is_admin = getattr(tenant, "is_admin", False) is True
        # 免计量: usage 查询 + 显式 admin; legacy 默认非 admin, 正常计量
        is_exempt = _norm == "/api/usage" or is_admin
        units = 1 if is_exempt else self._meter_units(_norm, b"".join(body_parts))
        # 同步SQLite(busy_timeout可达30s)移出事件循环, 防冻住全站
        if is_exempt:
            _allowed, usage = await asyncio.to_thread(
                self._tenants.check_quota, tenant)
        else:
            _allowed, usage = await asyncio.to_thread(
                self._tenants.meter, tenant, units=units)
        state = scope.setdefault("state", {})
        state["tenant"] = tenant
        state["usage"] = usage
        state["meter_units"] = units
        state["compute_started"] = False
        if not _allowed and not is_exempt:
            await self._send_json(send, 429, {"detail": "Monthly quota exceeded", "usage": usage})
            return

        status_holder = {"status": 500}
        refunded = {"done": False}

        async def _refund_once():
            # R5: error-payload refund in send_wrapper + exception/status
            # refund below could double-refund one metered request.
            # 计算已启动(state.compute_started)后失败不退款: 计算资源已
            # 消耗, 全额退款等于免费跑贵计算; 校验期失败仍全额退 units。
            if state.get("compute_started"):
                refunded["done"] = True
                return
            if not is_exempt and not refunded["done"]:
                refunded["done"] = True
                await asyncio.to_thread(
                    self._tenants.refund, tenant,
                    month=usage.get("month"), units=units)
        response_parts = []
        response_size = 0
        buffered_start = None
        streaming = False

        async def send_wrapper(message):
            nonlocal buffered_start, response_size, streaming
            if message["type"] == "http.response.start":
                status_holder["status"] = message.get("status", 500)
                buffered_start = message
                return
            if message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                if streaming:
                    await send(message)
                    return
                response_parts.append(chunk)
                response_size += len(chunk)
                if response_size > self.MAX_INSPECT_BYTES:
                    # Too large to inspect for legacy error payloads; flush
                    # and stream the rest (status-based refund still applies).
                    streaming = True
                    if buffered_start is not None:
                        await send(buffered_start)
                        buffered_start = None
                    for part in response_parts:
                        await send({"type": "http.response.body", "body": part,
                                    "more_body": True})
                    response_parts.clear()
                    if not message.get("more_body", False):
                        await send({"type": "http.response.body", "body": b"",
                                    "more_body": False})
                    return
                if message.get("more_body", False):
                    return
                body = b"".join(response_parts)
                if (not is_exempt and status_holder["status"] < 400
                        and self._is_error_payload(body)):
                    await _refund_once()
                if buffered_start is not None:
                    await send(buffered_start)
                await send({"type": "http.response.body", "body": body,
                            "more_body": False})
                return
            await send(message)

        try:
            await self.app(scope, replay_receive, send_wrapper)
        except Exception:
            await _refund_once()
            raise
        if status_holder["status"] >= 300:  # R6: 3xx 重定向也退款, 只对 2xx 计费
            await _refund_once()

