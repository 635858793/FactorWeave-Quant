"""Pure-ASGI API security middleware (no FastAPI/GUI imports).

Counts streamed request-body bytes (chunked-safe), enforces admin scope
on the whole hybrid-cache subtree, meters tenant quota before handling
and refunds on HTTP errors and legacy HTTP-200 error payloads.
"""
import json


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

    def __init__(self, app, tenants, rate_limit_check):
        self.app = app
        self._tenants = tenants
        self._rate_limit_check = rate_limit_check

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
        if data.get("success") is False:
            return True
        if data.get("error"):
            return True  # R6: {error: ...} 形状
        return (data.get("result") == "error"
                or data.get("status") in ("error", "degraded", "unavailable"))

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if not (path.startswith("/api/") and path != "/api/health"):
            await self.app(scope, receive, send)
            return

        _cl = self._header(scope, b"content-length")
        if _cl and _cl.isdigit() and int(_cl) > self.MAX_BODY_BYTES:
            await self._send_json(send, 413, {"detail": "Request body too large"})
            return
        tenant = self._tenants.authenticate(self._header(scope, b"x-api-key"))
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
        if is_admin_path and getattr(tenant, "tenant_id", None) != "legacy":
            await self._send_json(send, 403, {"detail": "Admin scope required"})
            return

        # Buffer/count the request body (chunked-safe) and replay it.
        body_parts = []
        body_size = 0
        while True:
            message = await receive()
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

        is_usage = _norm == "/api/usage" or tenant.tenant_id == "legacy"  # R6: 管理员豁免计量
        if is_usage:
            _allowed, usage = self._tenants.check_quota(tenant)
        else:
            _allowed, usage = self._tenants.meter(tenant)
        state = scope.setdefault("state", {})
        state["tenant"] = tenant
        state["usage"] = usage
        if not _allowed and not is_usage:
            await self._send_json(send, 429, {"detail": "Monthly quota exceeded", "usage": usage})
            return

        status_holder = {"status": 500}
        refunded = {"done": False}

        def _refund_once():
            # R5: error-payload refund in send_wrapper + exception/status
            # refund below could double-refund one metered request.
            if not is_usage and not refunded["done"]:
                refunded["done"] = True
                self._tenants.refund(tenant, month=usage.get("month"))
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
                if (not is_usage and status_holder["status"] < 400
                        and self._is_error_payload(body)):
                    _refund_once()
                if buffered_start is not None:
                    await send(buffered_start)
                await send({"type": "http.response.body", "body": body,
                            "more_body": False})
                return
            await send(message)

        try:
            await self.app(scope, replay_receive, send_wrapper)
        except Exception:
            _refund_once()
            raise
        if status_holder["status"] >= 300:  # R6: 3xx 重定向也退款, 只对 2xx 计费
            _refund_once()

