"""
FastAPI路由定义

提供节点的HTTP API接口
"""

import json
import threading
import time

import psutil
import secrets
from datetime import datetime
from typing import Dict, Any
from fastapi import FastAPI, HTTPException, Header, Depends
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from loguru import logger

from distributed_node.api.models import (
    TaskRequest, TaskResponse, TaskResult,
    NodeHealth, APIResponse, TaskStatus, MAX_TASK_DATA_BYTES
)
from distributed_node.task_executor import (
    TaskExecutor, DuplicateTaskError, TaskQueueFullError)
from distributed_node.node_config import get_node_config, is_strong_api_key


from contextlib import asynccontextmanager as _asynccontextmanager


@_asynccontextmanager
async def _lifespan(_app):
    """lifespan 内(事件循环中)创建并启动调度器;health 只读不造半成品。

    此前 get_task_executor 是同步依赖,FastAPI 在线程池执行,无运行
    loop,start_scheduler 静默返回,探活造出无调度器的半成品执行器。
    """
    global _node_stopping, _task_executor
    # 新一轮服务启动(同进程重启/TestClient 再入):旧执行器已停则清掉重建
    _ex = globals().get('_task_executor')
    if _node_stopping:
        _sched = getattr(_ex, '_scheduler_task', None) if _ex is not None else None
        if _ex is None or getattr(_ex, '_stopping', False) or (_sched is not None and _sched.done()):
            _task_executor = None  # 旧执行器已停/调度器已死,重建
        # 注入的新执行器(未启动)保留,由 get_task_executor 在 loop 内启动
        _node_stopping = False
    try:
        await get_task_executor()
    except Exception as _e:  # 启动失败不假装健康,health 报 unavailable
        logger.error(f"节点调度器启动失败: {_e}")
    try:
        yield
    finally:
        globals()['_node_stopping'] = True
        _ex = globals().get('_task_executor')
        if _ex is not None:
            try:
                _ex.stop_scheduler()
            except Exception:
                pass


# 创建FastAPI应用
app = FastAPI(title="Distributed Node API", version="1.0.0", docs_url=None, redoc_url=None, openapi_url=None, lifespan=_lifespan)

# 请求体上限: task_data cap + 信封余量。
MAX_REQUEST_BYTES = MAX_TASK_DATA_BYTES + 65_536
# 批次4 限流: 每 IP 60 次/分钟 (此前节点 API 无限流, 弱 key 可爆破)
RATE_LIMIT_MAX = 60
RATE_LIMIT_WINDOW = 60.0
_rate_store: Dict[str, list] = {}
_rate_lock = threading.Lock()


def _rate_limit_ok(client_ip: str) -> bool:
    now = time.monotonic()  # 单调时钟:墙钟回拨不清空窗,未来戳不锁死
    with _rate_lock:
        if len(_rate_store) > 10000:
            for ip in [k for k, v in _rate_store.items()
                       if not v or now - v[-1] >= RATE_LIMIT_WINDOW]:
                del _rate_store[ip]
            while len(_rate_store) > 10000:  # 窗口内轮换IP硬上限,淘汰最旧
                _oldest = min(_rate_store, key=lambda k: _rate_store[k][-1] if _rate_store[k] else 0)
                del _rate_store[_oldest]
        hits = [t for t in _rate_store.get(client_ip, [])
                if 0 <= now - t < RATE_LIMIT_WINDOW]
        if len(hits) >= RATE_LIMIT_MAX:
            _rate_store[client_ip] = hits
            return False
        hits.append(now)
        _rate_store[client_ip] = hits
        return True


class _NodeSecurityMiddleware:
    """纯 ASGI: 限流 + 流式计数 body 上限 (批次4 chunked 绕过修复)。

    此前仅看 Content-Length, chunked 编码无长度头可绕过上限把超大
    body 灌进 JSON 解析。现逐块计数, 超限 413, 合法 body 回放下游。
    """

    def __init__(self, app):
        self.app = app

    @staticmethod
    async def _send_json(send, status, payload):
        body = json.dumps(payload).encode("utf-8")
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        client = scope.get("client") or ("unknown", 0)
        if not _rate_limit_ok(str(client[0] if client else "unknown")):
            await self._send_json(send, 429, {"detail": "rate limit exceeded"})
            return
        _cls = [v for k, v in scope.get("headers", []) if k.lower() == b"content-length"]
        if len(_cls) > 1:
            await self._send_json(send, 400, {"detail": "duplicate content-length"})
            return
        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        length = headers.get(b"content-length")
        if length is not None:
            try:
                if int(length) < 0:
                    await self._send_json(send, 400, {"detail": "invalid content-length"})
                    return
                if int(length) > MAX_REQUEST_BYTES:
                    await self._send_json(
                        send, 413, {"detail": "request body too large"})
                    return
            except ValueError:
                await self._send_json(
                    send, 400, {"detail": "invalid content-length"})
                return
        parts, size, _chunks = [], 0, 0
        import asyncio as _aio, time as _time
        _deadline = _time.monotonic() + 60  # 总截止:逐块29s滴流不得无限占槽
        while True:
            _remain = _deadline - _time.monotonic()
            if _remain <= 0:
                await self._send_json(send, 408, {"detail": "request body total timeout"})
                return
            try:
                message = await _aio.wait_for(receive(), timeout=min(30, _remain))
            except _aio.TimeoutError:
                await self._send_json(send, 408, {"detail": "request body timeout"})
                return
            if message["type"] == "http.disconnect":
                return
            if message["type"] != "http.request":
                continue
            chunk = message.get("body", b"")
            _chunks += 1
            if _chunks > 10000:
                await self._send_json(send, 413, {"detail": "too many body chunks"}); return
            size += len(chunk)
            if size > MAX_REQUEST_BYTES:
                await self._send_json(
                    send, 413, {"detail": "request body too large"})
                return
            parts.append(chunk)
            if not message.get("more_body", False):
                break
        replayed = False

        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request",
                        "body": b"".join(parts), "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)


app.add_middleware(_NodeSecurityMiddleware)


@app.exception_handler(RequestValidationError)
async def _validation_handler(request, exc):
    """批次4: 422 不回显输入 (FastAPI 默认 detail 含 input 原文,
    可把任务数据/密钥片段反射回响应)。只回字段路径与错误类型。"""
    errors = [{"loc": [str(x) for x in e.get("loc", [])],
               "type": e.get("type", "validation_error")}
              for e in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": errors})


# 全局任务执行器
_task_executor: TaskExecutor = None
_node_start_time = datetime.now()
_node_stopping = False  # shutdown 后心跳不得继续报 active


_executor_lock = threading.Lock()
_executor_generation = 0  # shutdown 递增,防关停中被并发创建复活


async def get_task_executor() -> TaskExecutor:
    """async 依赖:在事件循环中创建并启动调度器(同步依赖在线程池无 loop)。

    创建后核验调度任务真存在;起不来回滚不留半成品。
    """
    global _task_executor
    if _node_stopping:
        raise HTTPException(status_code=503, detail="node shutting down")
    _gen = _executor_generation
    with _executor_lock:
        if _node_stopping or _gen != _executor_generation:
            raise HTTPException(status_code=503, detail="node shutting down")
        if _task_executor is None:
            config = get_node_config()
            _ex = TaskExecutor(config)
            _ex.start_scheduler()
            _sched = getattr(_ex, '_scheduler_task', None)
            if _sched is None or _sched.done():
                try:
                    _ex.stop_scheduler()
                except Exception:
                    pass
                raise HTTPException(status_code=503, detail="scheduler failed to start")
            _task_executor = _ex
        else:
            _sched = getattr(_task_executor, '_scheduler_task', None)
            if (_sched is None or _sched.done()) and not getattr(_task_executor, '_stopping', False):
                _task_executor.start_scheduler()  # 调度器死了尝试真重启
    return _task_executor


async def verify_api_key(x_api_key: str = Header(default="")):
    config = get_node_config()
    if not is_strong_api_key(config.api_key):
        # 弱 key 等同未配置, fail-closed (不给爆破面)
        raise HTTPException(status_code=503, detail="node api key not configured")
    if not secrets.compare_digest((x_api_key or "").encode('utf-8'), str(config.api_key).encode('utf-8')):
        raise HTTPException(status_code=401, detail="Invalid API key")
    return x_api_key


@app.get("/")
async def root():
    """根路径: 未鉴权只回存活状态, 不泄露 node_id/name/版本 (去标识)。
    节点身份与状态走带 X-API-Key 的 /api/v1/health。"""
    return {"status": "ok"}


@app.get("/api/v1/health", response_model=NodeHealth)
async def health_check(api_key: str = Depends(verify_api_key)):
    """健康检查(只读:不副作用创建执行器;未启动如实 unavailable)。"""
    executor = globals().get('_task_executor')
    config = get_node_config()

    # 获取系统资源使用情况
    cpu_percent = psutil.cpu_percent(interval=0.05)  # interval=None首调恒0冒充空闲
    memory = psutil.virtual_memory()
    memory_percent = memory.percent

    # 计算运行时间
    uptime = (datetime.now() - _node_start_time).total_seconds()

    # 获取任务统计(执行器未建时计数未知,不编造 0)
    stats = executor.get_statistics() if executor is not None else {
        "active_tasks": None, "total_executed": None, "total_failed": None}

    _sched = getattr(executor, '_scheduler_task', None)
    _stopping = bool(globals().get('_node_stopping')) or getattr(executor, '_stopping', False) or executor is None
    _hb = getattr(executor, 'last_heartbeat', None)
    if isinstance(_hb, datetime):
        from datetime import timezone as _tz
        _hb_utc = _hb.astimezone(_tz.utc) if _hb.tzinfo else \
            _hb.replace(tzinfo=datetime.now().astimezone().tzinfo).astimezone(_tz.utc)
        _hb_age = (datetime.now(_tz.utc) - _hb_utc).total_seconds()
    else:
        _hb_age = None
    _hb_stale = _hb_age is None or _hb_age > 30 or _hb_age < -60  # 未来心跳容忍收紧至60s
    if _stopping or _sched is None or _sched.done():
        status = "unavailable"
    elif _hb_stale:
        status = "degraded"  # 无/陈旧心跳不报 active,也不 500
    elif cpu_percent > config.max_cpu_percent or memory_percent > 90 or \
            memory.used / (1024 * 1024) > config.max_memory_mb:
        status = "overloaded"
    elif stats["active_tasks"] is not None and stats["active_tasks"] >= config.max_workers:
        status = "busy"
    else:
        status = "active"

    return NodeHealth(
        node_id=config.node_id,
        node_name=config.node_name,
        status=status,
        cpu_percent=cpu_percent,
        memory_percent=memory_percent,
        active_tasks=stats["active_tasks"],
        completed_tasks=stats["total_executed"],
        failed_tasks=stats["total_failed"],
        uptime_seconds=uptime,
        last_heartbeat=getattr(executor, 'last_heartbeat', None),  # 无真实心跳记录不编造刚刚
        capabilities=config.capabilities or [],
        cpu_count=psutil.cpu_count(),
        memory_total=float(memory.total)
    )


@app.post("/api/v1/task/execute", response_model=TaskResponse)
async def execute_task(
    task_request: TaskRequest,
    api_key: str = Depends(verify_api_key), executor: TaskExecutor = Depends(get_task_executor)
):
    """
    接收任务: 同步校验并入队后才回 PENDING (R8)。
    重复 task_id -> 409, 队列满 -> 503, 入参超限 -> 422 (模型层) /
    ValueError -> 422; 不再 create_task 后台吞错假报 RUNNING。
    节点繁忙不再拒收: 任务排队, 状态可查 pending->running->终态。
    """
    if globals().get('_node_stopping'):
        raise HTTPException(status_code=503, detail="node stopping, refuse new tasks")
    config = get_node_config()
    logger.info(f"接收任务请求: {task_request.task_id} (类型: {task_request.task_type.value})")
    try:
        executor.enqueue_task(
            task_request.task_id,
            task_request.task_type,
            task_request.task_data,
            task_request.priority,
            min(task_request.timeout, config.task_timeout),  # 节点配置作上限真消费
        )
    except DuplicateTaskError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except TaskQueueFullError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    return TaskResponse(
        task_id=task_request.task_id,
        status=TaskStatus.PENDING,
        message="任务已入队",
        started_at=None
    )


@app.get("/api/v1/statistics")
async def get_statistics(api_key: str = Depends(verify_api_key), executor: TaskExecutor = Depends(get_task_executor)):
    """获取节点统计信息"""
    try:
        stats = executor.get_statistics()
        _stopping = bool(globals().get('_node_stopping')) or getattr(executor, '_stopping', False)
        _sched = getattr(executor, '_scheduler_task', None)
        _dead = _sched is None or _sched.done()
        _deg = _stopping or _dead
        return APIResponse(
            success=not _deg,
            message="节点停机/调度器不可用,统计降级" if _deg else "获取统计信息成功",
            data={**stats, 'degraded': _deg,
                  'scheduler_status': 'stopping' if _stopping else ('unavailable' if _dead else 'running')}
        )
    except Exception as e:
        logger.error(f"获取统计信息失败: {e}")
        # 迭代121: 统计失败不得 HTTP 200 冒充成功
        raise HTTPException(status_code=503,
                            detail=f"获取统计信息失败: {e}") from e


@app.get("/api/v1/task/{task_id}/status", response_model=TaskResult)
async def get_task_status(task_id: str, api_key: str = Depends(verify_api_key), executor: TaskExecutor = Depends(get_task_executor)):
    """查询任务状态"""
    result = executor.get_task_status(task_id)

    if result is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")

    return result


@app.get("/api/v1/node/stats")
async def get_node_stats(api_key: str = Depends(verify_api_key), executor: TaskExecutor = Depends(get_task_executor)):
    """获取节点统计信息"""
    config = get_node_config()
    stats = executor.get_statistics()

    _stopping=bool(globals().get('_node_stopping')) or getattr(executor, '_stopping', False)
    _sched = getattr(executor, '_scheduler_task', None)
    _dead = _sched is None or _sched.done()
    _deg = _stopping or _dead
    return APIResponse(
        success=not _deg,
        message="节点停机/调度器不可用,统计降级" if _deg else "获取统计信息成功",
        data={
            "scheduler_status": "stopping" if _stopping else ("unavailable" if _dead else "running"),
            "degraded": _deg,
            "node_info": {
                "node_id": config.node_id,
                "node_name": config.node_name,
                "max_workers": config.max_workers,
                "uptime_seconds": (datetime.now() - _node_start_time).total_seconds()
            },
            "task_stats": stats,
            "system_info": {
                "cpu_count": psutil.cpu_count(),
                "memory_total_gb": psutil.virtual_memory().total / (1024**3),
                "disk_usage_percent": psutil.disk_usage('/').percent
            }
        }
    )


@app.post("/api/v1/task/{task_id}/cancel")
async def cancel_task(task_id: str, api_key: str = Depends(verify_api_key), executor: TaskExecutor = Depends(get_task_executor)):
    """远程取消: 以执行器回执为准, 运行中只报 cancelling 未确认。"""
    result = dict(executor.cancel_task(task_id) or {})
    from core.bool_parsing import strict_bool as _sb_cancel
    # 回执身份强制与路径一致:执行器缺 task_id 时补齐,串号则不报已取消
    if result.get("task_id") is not None and str(result["task_id"]) != str(task_id):
        result = {"task_id": task_id, "cancelled": False,
                  "status": "task_id_mismatch", "confirmed": False}
    else:
        result["task_id"] = task_id
    if result.get("status") == "not_found":
        raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
    # cancelled/confirmed 归一 strict_bool 且互核:'false' 不得 confirmed=True
    _cancelled = _sb_cancel(result.get("cancelled"))
    result["cancelled"] = _cancelled
    result["confirmed"] = bool(
        _cancelled and result.get("status") == "cancelled"
        and _sb_cancel(result.get("confirmed", True)))
    return APIResponse(success=result["confirmed"],
        message="取消已请求(运行中未确认)" if result.get("status")=="cancelling" else ("已取消" if result["confirmed"] else "任务已终态/未确认,未取消"),
        data=result)


@app.post("/api/v1/node/shutdown")
async def shutdown_node(api_key: str = Depends(verify_api_key)):
    """关闭节点（需要API密钥）"""
    logger.warning("接收到关闭节点请求")
    globals()['_node_stopping'] = True
    globals()['_executor_generation'] = globals().get('_executor_generation', 0) + 1

    # 这里可以添加优雅关闭的逻辑
    import asyncio
    asyncio.create_task(_shutdown())

    import os as _os
    _standalone = _os.environ.get('FACTOR_NODE_STANDALONE')=='1'
    return APIResponse(
        success=False,
        message="关闭已受理(accepted), 排空后退出, 非已关闭" if _standalone else "调度器停止已请求; 嵌入式宿主退出不受支持(unsupported), 节点进程不会自行退出",
        data={"status": "accepted" if _standalone else "scheduler_stopping_host_exit_unsupported", "shutdown_in_seconds": 5, "standalone": _standalone}
    )


async def _shutdown():
    """延迟关闭: 先停调度排空, 再请求宿主退出(不 sys.exit 杀嵌入宿主)"""
    import asyncio, os, signal
    try:
        from distributed_node.task_executor import TaskExecutor
        _ex=globals().get('_task_executor')
        if _ex is not None:
            _ex.stop_scheduler()
    except Exception:
        pass
    await asyncio.sleep(5)
    # 仅独立进程形态发 SIGTERM 走宿主优雅退出; 嵌入式由宿主决定
    if os.environ.get('FACTOR_NODE_STANDALONE')=='1':
        os.kill(os.getpid(), signal.SIGTERM)


# 错误处理器
@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    """全局异常处理"""
    logger.error(f"未处理的异常: {exc}")
    return JSONResponse(
        status_code=500,
        content={
            "success": False,
            "message": "服务器内部错误",
            "error": "internal error"
        }
    )
