"""
任务执行器

负责接收任务并执行，支持多种任务类型
"""

import sys
import time
import asyncio
import copy
import traceback
from typing import Dict, Any, Optional
from datetime import datetime
from pathlib import Path
from loguru import logger

# 添加项目根目录到路径
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from distributed_node.api.models import (
    TaskType, TaskStatus, TaskResult,
    MAX_TASK_ID_LEN, MAX_TIMEOUT_SECONDS, validate_task_data_caps,
    _result_marker_error, _strict_bool_value,
)


class DuplicateTaskError(ValueError):
    """task_id 已存在 (排队/运行/已完成), 同步拒绝入队。"""


class TaskQueueFullError(RuntimeError):
    """任务队列已满, 同步拒绝入队 (不假报已接收)。"""


# 排队(含等信号量)任务总数上限: 调度器会立即把队列抽成等待协程,
# 只靠 PriorityQueue maxsize 封不住内存, 以 queued_tasks 计数为准。
MAX_QUEUED_TASKS = 1000


class TaskExecutor:
    """任务执行器"""
    
    def __init__(self, config: Optional[Any] = None):
        """
        初始化任务执行器
        
        Args:
            config: 节点配置
        """
        self.config = config
        self.running_tasks: Dict[str, Dict[str, Any]] = {}
        # 排队中 (含等信号量) 任务: 入队即登记, 状态可查为 PENDING,
        # 真正开始执行时才移入 running_tasks。旧实现排队任务查无此任务(404)。
        self.queued_tasks: Dict[str, Dict[str, Any]] = {}
        self.completed_tasks: Dict[str, TaskResult] = {}
        
        # 优先级队列 (priority, task_id, task_future)
        self._task_queue: asyncio.PriorityQueue = asyncio.PriorityQueue(maxsize=1000)
        self._seq=__import__('itertools').count()
        self._seen_ids={}  # 有序dict作幂等窗口,按入队序淘汰
        _mw = config.max_workers if config and hasattr(config, 'max_workers') else 4
        if isinstance(_mw,bool) or not isinstance(_mw,int) or not (1<=_mw<=64):
            raise ValueError(f'max_workers 须为1-64整数: {_mw!r}')
        self._max_workers = _mw
        self._semaphore: asyncio.Semaphore = asyncio.Semaphore(self._max_workers)
        self._scheduler_task: Optional[asyncio.Task] = None
        # 调度循环真心跳:未启动为 None(不编造),启动/每轮空闲等待都刷新,
        # 健康端点 active 须有心跳才不 500。
        self.last_heartbeat: Optional[datetime] = None
        self._bound_loop: Optional[asyncio.AbstractEventLoop] = None
        # 排队任务原件: loop 更换 (如 TestClient 每请求新 loop / 服务重启
        # 同进程复用 executor) 时据此重建队列, 任务不丢不假 pending。
        self._pending_items: Dict[str, tuple] = {}
        self._child_tasks=set()
        self._child_by_id={}
        from collections import OrderedDict as _OD
        self._cancel_requested=_OD()  # 有界墓碑,与_seen_ids同窗口防ID复用误杀
        self._stopping=False
        import threading as _th
        self._state_lock=_th.RLock()  # enqueue/start/stop共用状态锁,停机TOCTOU不假PENDING
        self._generation=0  # stop递增;旧调度器取消回调凭generation防复活关停中调度器
        
        # 统计信息
        self.total_executed = 0
        self.total_failed = 0
        self.total_cancelled = 0
        self.total_time = 0.0
        
        logger.info("任务执行器初始化完成")

    def _remember_cancel(self, task_id, cap=10000):
        from collections import OrderedDict
        reg = getattr(self, '_cancel_requested', None)
        if not isinstance(reg, OrderedDict):
            reg = self._cancel_requested = OrderedDict(
                (k, True) for k in (reg or []))
        reg[task_id] = True; reg.move_to_end(task_id)
        while len(reg) > cap:
            reg.popitem(last=False)

    def _store_completed(self, task_id, result, cap=1000):
        """终态统一写入+修剪:存深拷贝,出口亦深拷贝,活引用改写不得复活终态"""
        if task_id not in self.completed_tasks:
            self.completed_tasks[task_id] = copy.deepcopy(result)
            _st = getattr(result, 'status', None)
            if str(getattr(_st,'value',_st)) == 'cancelled':
                self.total_cancelled = getattr(self,'total_cancelled',0) + 1  # 终态恰好计一次,运行中取消不假零
        while len(self.completed_tasks) > cap:
            self.completed_tasks.pop(next(iter(self.completed_tasks)), None)
        # 按结果规模再修剪:大kdata结果不得按条数长期驻留
        def _sz(r):
            try:
                _d = getattr(r,'result',None) or {}
                return len(_d.get('kdata') or []) if isinstance(_d,dict) else 0
            except Exception: return 0
        while len(self.completed_tasks)>1 and sum(_sz(r) for r in self.completed_tasks.values())>200000:
            self.completed_tasks.pop(next(iter(self.completed_tasks)), None)
        _stored = self.completed_tasks.get(task_id)
        return copy.deepcopy(_stored) if _stored is not None else copy.deepcopy(result)
    
    def start_scheduler(self):
        with self._state_lock:
            return self._start_scheduler_locked()

    def _start_scheduler_locked(self):
        """启动优先级调度器; 无运行 loop 时延迟到 submit_task (同步依赖在线程池执行)。
        loop 已更换时重建队列/信号量并把排队任务重新入队 (旧队列绑死旧 loop,
        直接复用会让调度器紧循环报错、任务永 pending)。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._bound_loop is not None and self._bound_loop is not loop:
            self._task_queue = asyncio.PriorityQueue(maxsize=1000)
            self._semaphore = asyncio.Semaphore(self._max_workers)
            self._scheduler_task = None
            # 旧 loop 上 running 的任务已随 loop 消亡: 降回排队重跑
            for tid in list(self.running_tasks):
                if tid in self._pending_items:
                    self.queued_tasks.setdefault(tid, {
                        "task_type": self._pending_items[tid][3],
                        "queued_at": datetime.now(),
                        "priority": self._pending_items[tid][0],
                        "timeout": self._pending_items[tid][5]})
                else:
                    # 已在旧 loop 真正开跑的任务随 loop 消亡: 落 cancelled,
                    # 不留假 running。
                    self._store_completed(tid, TaskResult(
                        task_id=tid, status=TaskStatus.CANCELLED,
                        error="event loop replaced",
                        completed_at=datetime.now()))
                del self.running_tasks[tid]
            for tid, item in list(self._pending_items.items()):
                if tid not in self.queued_tasks:
                    continue
                future = item[6]
                if future is not None and future.get_loop() is not loop:
                    item = item[:6] + (None,)
                    self._pending_items[tid] = item
                self._task_queue.put_nowait(item)
            logger.info("事件循环已更换, 任务队列已重建并重新入队")
        self._bound_loop = loop
        self._stopping = False  # 真重启:旧子任务已在stop时取消登记
        if self._scheduler_task is None or self._scheduler_task.done():
            self.last_heartbeat = datetime.now()  # 同步置心跳,健康端点不抢跑 500
            self._scheduler_task = asyncio.create_task(self._priority_scheduler())
            logger.info("优先级任务调度器已启动")
        elif self._scheduler_task.cancelling():
            # stop->start竞态:旧调度器取消中未done,挂回调续建防任务假PENDING
            _old = self._scheduler_task
            _gen = self._generation
            def _restart(_t, _self=self, _gen=_gen):
                # generation 已变=期间 stop 过,旧回调不得复活关停中调度器
                if not _self._stopping and _self._generation == _gen \
                        and _self._scheduler_task is _t:
                    _self._scheduler_task = None
                    _self.start_scheduler()
            _old.add_done_callback(_restart)
    
    def stop_scheduler(self):
        with self._state_lock:
            return self._stop_scheduler_locked()

    def _stop_scheduler_locked(self):
        """停止调度器: 取消子任务/排队等待者, 不假报已停(子任务终态由其回调落)"""
        self._generation = getattr(self, '_generation', 0) + 1
        self._stopping=True
        for _t in list(self._child_tasks):
            _t.cancel()
        for _tid,_item in list(self._pending_items.items()):
            _fut=_item[6]
            self._remember_cancel(_tid)
            _stored=self._store_completed(_tid,TaskResult(task_id=_tid,status=TaskStatus.CANCELLED,
                error="scheduler stopped",completed_at=datetime.now()))
            if _fut is not None and not _fut.done():
                _fut.set_result(copy.deepcopy(_stored))
            self.queued_tasks.pop(_tid,None); self._pending_items.pop(_tid,None)
        if self._scheduler_task and not self._scheduler_task.done():
            self._scheduler_task.cancel()
        logger.info("优先级任务调度器停止已请求(子任务取消中)")

    def enqueue_task(self, task_id: str, task_type: TaskType,
                     task_data: Dict[str, Any], priority: int = 5,
                     timeout: int = 300,
                     future: Optional["asyncio.Future"] = None) -> None:
        task_id = task_id.strip() if isinstance(task_id, str) else task_id
        with self._state_lock:
            return self._enqueue_task_locked(task_id, task_type, task_data, priority, timeout, future)

    def _enqueue_task_locked(self, task_id: str, task_type: TaskType,
                     task_data: Dict[str, Any], priority: int = 5,
                     timeout: int = 300,
                     future: Optional["asyncio.Future"] = None) -> None:
        """
        同步校验并入队 (R8)。校验/重复/队列满当场抛错, 调用方不得假报
        已接收; 成功返回时任务已登记为 PENDING 且可查状态。
        """
        if not isinstance(task_id, str) or not task_id.strip() or len(task_id) > MAX_TASK_ID_LEN:
            raise ValueError(f"duplicate/empty task_id: {task_id!r}")
        if not isinstance(task_type, TaskType):
            raise ValueError(f"task_type 须为TaskType枚举: {task_type!r}")
        if task_id in self._seen_ids or task_id in self.queued_tasks \
                or task_id in self.running_tasks:
            raise DuplicateTaskError(f"duplicate/empty task_id: {task_id!r}")
        if isinstance(priority, bool) or not isinstance(priority, int) \
                or not (1 <= priority <= 10):
            raise ValueError("priority 1-10")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) \
                or not (1 <= float(timeout) <= MAX_TIMEOUT_SECONDS):
            raise ValueError(f"timeout 1-{MAX_TIMEOUT_SECONDS}")
        if self._stopping:
            raise RuntimeError('scheduler stopping, 不接受新任务')
        validate_task_data_caps(task_data)
        task_data = copy.deepcopy(task_data)  # 入队快照,外部改写不得毒化执行
        if len(self.queued_tasks) >= MAX_QUEUED_TASKS:
            raise TaskQueueFullError("task queue full")
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            if getattr(self, '_scheduler_task', None) is None:
                raise RuntimeError('无运行事件循环且调度器未启动,拒绝入队假pending')
        self.start_scheduler()
        self._seen_ids[task_id]=True
        while len(self._seen_ids) > 10000:
            self._seen_ids.pop(next(iter(self._seen_ids)))
        item = (int(priority), next(self._seq), task_id, task_type,
                task_data, timeout, future)
        try:
            self._task_queue.put_nowait(item)
        except asyncio.QueueFull:
            self._seen_ids.pop(task_id,None)
            raise TaskQueueFullError("task queue full") from None
        # 校验全过且真入队后才清旧终态/墓碑,入队失败不销毁历史
        _cr = getattr(self, '_cancel_requested', None)
        if _cr is not None: _cr.pop(task_id, None)
        self.completed_tasks.pop(task_id, None)
        self._pending_items[task_id] = item
        self.queued_tasks[task_id] = {
            "task_type": task_type,
            "queued_at": datetime.now(),
            "priority": priority,
            "timeout": timeout,
            "deadline": time.monotonic() + float(timeout),
        }

    async def submit_task(self, task_id: str, task_type: TaskType,
                          task_data: Dict[str, Any], priority: int = 5,
                          timeout: int = 300) -> TaskResult:
        """提交任务到优先级队列并等待结果 (校验/重复/满队列同步抛错)。"""
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self.enqueue_task(task_id, task_type, task_data, priority, timeout,
                          future=future)
        return copy.deepcopy(await future)

    async def _priority_scheduler(self):
        """优先级调度器主循环"""
        async def _heartbeat_loop():
            while True:
                self.last_heartbeat = datetime.now()
                await asyncio.sleep(5.0)
        _hb = asyncio.create_task(_heartbeat_loop())
        try:
            await self._scheduler_loop()
        finally:
            _hb.cancel()

    async def _scheduler_loop(self):
        while True:
            try:
                self.last_heartbeat = datetime.now()
                priority, _seq, task_id, task_type, task_data, timeout, future = await self._task_queue.get()
                self.last_heartbeat = datetime.now()
                # 取消 tombstone:排队取消后item仍在队列,调度器不得再执行
                if task_id in self._cancel_requested or task_id in self.completed_tasks \
                        or task_id not in self._pending_items:
                    _res = self.completed_tasks.get(task_id) or TaskResult(
                        task_id=task_id, status=TaskStatus.CANCELLED,
                        error='cancelled while queued', completed_at=datetime.now())
                    self._store_completed(task_id, _res)
                    if future is not None and not future.done():
                        future.set_result(copy.deepcopy(_res))
                    continue

                _deadline=(self.queued_tasks.get(task_id) or {}).get('deadline')
                async def _execute_with_semaphore(task_id=task_id,task_type=task_type,task_data=task_data,timeout=timeout,future=future,_deadline=_deadline):
                    try:
                        async with self._semaphore:
                            _remain=timeout if _deadline is None else _deadline-time.monotonic()
                            if _remain<=0:
                                self.queued_tasks.pop(task_id,None); self._pending_items.pop(task_id,None)
                                result=TaskResult(task_id=task_id,status=TaskStatus.CANCELLED,
                                    error='queue deadline expired',completed_at=datetime.now())
                                self._store_completed(task_id,result)
                            else:
                                result = await self._execute_task_internal(
                                    task_id, task_type, task_data, _remain
                                )
                    except asyncio.CancelledError:
                        self.queued_tasks.pop(task_id,None); self._pending_items.pop(task_id,None)
                        self.running_tasks.pop(task_id,None)
                        result=self.completed_tasks.get(task_id) or TaskResult(
                            task_id=task_id,status=TaskStatus.CANCELLED,
                            error='cancelled',completed_at=datetime.now())
                        self._store_completed(task_id,result)
                        if future is not None and not future.done():
                            future.set_result(copy.deepcopy(result))
                        raise
                    except Exception as e:  # internal 本应自兜底; 这里防 future 悬挂/状态消失
                        logger.exception("queued task crashed outside internal handler")
                        self.queued_tasks.pop(task_id, None)
                        self._pending_items.pop(task_id, None)
                        self.running_tasks.pop(task_id, None)
                        result = TaskResult(
                            task_id=task_id, status=TaskStatus.FAILED,
                            error=type(e).__name__,
                            completed_at=datetime.now())
                        self._store_completed(task_id, result)
                        self.total_failed += 1
                    if future is not None and not future.done():
                        future.set_result(copy.deepcopy(result))
                
                _child=asyncio.create_task(_execute_with_semaphore())
                self._child_tasks.add(_child)
                self._child_by_id[task_id]=_child
                def _child_done(_t,_tid=task_id):
                    self._child_tasks.discard(_t)
                    if self._child_by_id.get(_tid) is _t:
                        self._child_by_id.pop(_tid,None)
                _child.add_done_callback(_child_done)
                
            except asyncio.CancelledError:
                logger.info("优先级调度器已取消")
                break
            except Exception as e:
                logger.error(f"优先级调度器异常: {e}")
                await asyncio.sleep(0.1)  # 退避, 防异常紧循环刷爆 CPU/日志

    async def _execute_task_internal(self, task_id: str, task_type: TaskType,
                                     task_data: Dict[str, Any],
                                     timeout: int = 300) -> TaskResult:
        """内部任务执行（被调度器调用）"""
        with self._state_lock:
            if task_id in self.completed_tasks:
                return copy.deepcopy(self.completed_tasks[task_id])  # 已终态不执行副作用,出口深拷贝
            started_at = datetime.now()
            self.queued_tasks.pop(task_id, None)
            self._pending_items.pop(task_id, None)
            self.running_tasks[task_id] = {
                "task_type": task_type,
                "started_at": started_at,
                "timeout": timeout
            }
        
        try:
            logger.info(f"开始执行任务: {task_id} (类型: {task_type.value}, 优先级队列)")
            
            # 根据任务类型调用不同的执行器，带超时控制
            async def _run_task():
                if task_type == TaskType.DATA_IMPORT:
                    return await self._execute_data_import(task_id, task_data)
                elif task_type == TaskType.ANALYSIS:
                    return await self._execute_analysis(task_id, task_data)
                elif task_type == TaskType.BACKTEST:
                    return await self._execute_backtest(task_id, task_data)
                elif task_type == TaskType.OPTIMIZATION:
                    return await self._execute_optimization(task_id, task_data)
                elif task_type == TaskType.CUSTOM:
                    return await self._execute_custom(task_id, task_data)
                else:
                    raise ValueError(f"不支持的任务类型: {task_type}")
            
            _inner=asyncio.create_task(_run_task())
            try:
                result = await asyncio.wait_for(asyncio.shield(_inner), timeout=timeout)
            except asyncio.CancelledError:
                # 取消对齐超时: shield内层继续产生副作用,持有信号量等真结束再落终态
                if task_id in self.running_tasks:
                    self.running_tasks[task_id]['status']='cancelling'
                while not _inner.done():
                    try: await asyncio.shield(_inner)
                    except asyncio.CancelledError: continue
                    except Exception: break
                raise
            except asyncio.TimeoutError:
                if not _inner.done():
                    # 底层线程不可强杀: 标记僵尸占位, 信号量由外层持有至真结束
                    self.running_tasks[task_id]={'task_type':task_type,'started_at':started_at,
                        'timeout':timeout,'zombie':True,'status':'timeout_unknown'}
                    def _zombie_done(_t,_tid=task_id):
                        self.running_tasks.pop(_tid,None)
                        logger.warning(f"僵尸任务真结束: {_tid}")
                    _inner.add_done_callback(_zombie_done)
                    # 等真结束再释放信号量/落终态, 不假终止;取消不得打断等待提前释放
                    while not _inner.done():
                        try: await asyncio.shield(_inner)
                        except asyncio.CancelledError: continue
                        except Exception: break
                raise

            completed_at = datetime.now()
            execution_time = (completed_at - started_at).total_seconds()

            # 内层状态向上传播 (R8): degraded/failed/service_unavailable 等
            # 非 completed 内层结果不得外层报 COMPLETED、不得计成功。
            inner_status = result.get("status") if isinstance(result, dict) else None
            inner_error = result.get("error") if isinstance(result, dict) else None
            _sv=result.get("saved_to_db") if isinstance(result,dict) else None
            not_saved = isinstance(result, dict) and "saved_to_db" in result and not __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(_sv)
            _succ=result.get("success") if isinstance(result,dict) else None
            _inner_failed=_succ is not None and _strict_bool_value(_succ) is not True
            # degraded/partial/stale/complete歧义、计数非真int/失败计数>0不得COMPLETED
            _marker_err = _result_marker_error(result, completed=True) if isinstance(result, dict) else 'result非dict'
            _ok_status = inner_status is None or str(inner_status).strip().lower() in ('completed','success','ok','done','complete')
            if inner_error or (isinstance(result, dict) and result.get('errors')) or not_saved or _inner_failed or _marker_err or not _ok_status:
                error_msg = str(inner_error or (
                    "saved_to_db=False" if not_saved else "inner success=False" if _inner_failed
                    else _marker_err or f"inner status: {inner_status}"))
                task_result = TaskResult(
                    task_id=task_id,
                    status=TaskStatus.FAILED,
                    result=result if isinstance(result, dict) else None,
                    error=error_msg,
                    started_at=started_at,
                    completed_at=completed_at,
                    execution_time=execution_time
                )
                if task_id not in self.completed_tasks: self.total_failed += 1
                logger.warning(f"任务内层未成功: {task_id}, {error_msg}")
            else:
                task_result = TaskResult(
                    task_id=task_id,
                    status=TaskStatus.COMPLETED,
                    result=result,
                    started_at=started_at,
                    completed_at=completed_at,
                    execution_time=execution_time
                )
                if task_id not in self.completed_tasks:
                    self.total_executed += 1
                    self.total_time += execution_time
                logger.info(f"任务完成: {task_id}, 耗时: {execution_time:.2f}秒")
            
        except asyncio.TimeoutError:
            completed_at = datetime.now()
            execution_time = (completed_at - started_at).total_seconds()
            
            error_msg = f"任务执行超时（{timeout}秒）"
            logger.error(f"任务超时: {task_id}")
            
            # 模型契约:timeout_unknown 不得带 completed_at(结果未知,非真完成时刻);
            # 带 completed_at 会被校验器拒绝抛 ValidationError,finally 误落 CANCELLED
            task_result = TaskResult(
                task_id=task_id,
                status=TaskStatus.TIMEOUT_UNKNOWN,
                error=error_msg+"(底层已结束,结果未知禁止自动重跑)",
                started_at=started_at,
                completed_at=None,
                execution_time=execution_time
            )
            if task_id not in self.completed_tasks:
                self.total_failed += 1
        except Exception as e:
            completed_at = datetime.now()
            execution_time = (completed_at - started_at).total_seconds()
            
            logger.exception("task failed")
            error_msg = type(e).__name__
            logger.error(f"任务执行失败: {task_id}, 错误: {error_msg}")
            
            task_result = TaskResult(
                task_id=task_id,
                status=TaskStatus.FAILED,
                error=error_msg,
                started_at=started_at,
                completed_at=completed_at,
                execution_time=execution_time
            )
            if task_id not in self.completed_tasks:
                self.total_failed += 1
        
        finally:
            # 清理运行中的任务
            self.queued_tasks.pop(task_id, None)
            self._pending_items.pop(task_id, None)
            if task_id in self.running_tasks:
                del self.running_tasks[task_id]
            if 'task_result' not in locals():  # CancelledError 等未落终态路径
                task_result = TaskResult(
                    task_id=task_id, status=TaskStatus.CANCELLED,
                    error="cancelled", started_at=started_at,
                    completed_at=datetime.now(),
                    execution_time=(datetime.now() - started_at).total_seconds())
            
            # 终态CAS:已有终态(如排队取消)不被执行结果覆盖
            task_result = self._store_completed(task_id, task_result)
        
        return copy.deepcopy(task_result)
    
    async def execute_task(self, task_id: str, task_type: TaskType, task_data: Dict[str, Any],
                          timeout: int = 300, priority: int = 5) -> TaskResult:
        """
        执行任务（异步，兼容旧接口）
        
        Args:
            task_id: 任务ID
            task_type: 任务类型
            task_data: 任务数据
            timeout: 超时时间（秒）
            priority: 任务优先级（1-10，数字越小优先级越高）
        
        Returns:
            任务结果
        """
        return await self.submit_task(task_id, task_type, task_data, priority, timeout)
    
    async def _execute_data_import(self, task_id: str, task_data: Dict[str, Any]) -> Dict[str, Any]:
        """数据导入: 同步 provider 循环放线程, 不阻塞事件循环
        (旧实现 async 里同步逐股拉取, 健康检查/其他任务全卡)。
        超时由上层 wait_for 截止等待; 线程本身不可强杀。"""
        return await asyncio.to_thread(
            self._execute_data_import_sync, task_id, task_data)

    def _execute_data_import_sync(self, task_id: str, task_data: Dict[str, Any]) -> Dict[str, Any]:
        # task_data 白名单:未知键明确 failed,不静默忽略后报 completed
        _allowed = {'symbols', 'data_source', 'start_date', 'end_date',
                    'freq', 'period', 'adjustment', 'adjust', 'count'}
        if not isinstance(task_data, dict):
            return {"task_type": "data_import", "status": "failed",
                    "error": "task_data须为对象", "imported_count": 0, "total_records": 0}
        _unknown = sorted(set(task_data) - _allowed)
        if _unknown:
            return {"task_type": "data_import", "status": "failed",
                    "error": f"未知task_data键拒绝忽略: {_unknown}",
                    "imported_count": 0, "total_records": 0}
        # freq/period 别名互核并真透传(旧实现硬编码1d忽略请求)
        _freq_map = {'d': 'D', '1d': 'D', 'daily': 'D', 'w': 'W', 'weekly': 'W',
                     'm': 'M', 'monthly': 'M', '60m': '60', '60min': '60', '1h': '60',
                     '30m': '30', '30min': '30', '15m': '15', '15min': '15',
                     '5m': '5', '5min': '5', '1m': '1', '1min': '1',
                     '60': '60', '30': '30', '15': '15', '5': '5', '1': '1'}
        _freq_raw = [task_data[k] for k in ('freq', 'period') if task_data.get(k) is not None]
        _freqs = set()
        for _fr in _freq_raw:
            _norm = _freq_map.get(str(_fr).strip().lower()) if isinstance(_fr, str) else None
            if _norm is None:
                return {"task_type": "data_import", "status": "failed",
                        "error": f"不支持freq/period拒绝忽略: {_fr!r}",
                        "imported_count": 0, "total_records": 0}
            _freqs.add(_norm)
        if len(_freqs) > 1:
            return {"task_type": "data_import", "status": "failed",
                    "error": f"freq与period冲突: {_freq_raw!r}",
                    "imported_count": 0, "total_records": 0}
        freq = _freqs.pop() if _freqs else 'D'
        _adj_map = {'': 'none', 'none': 'none', 'qfq': 'qfq', 'hfq': 'hfq',
                    '前复权': 'qfq', '后复权': 'hfq', '不复权': 'none'}
        _adj_raw = [task_data[k] for k in ('adjustment', 'adjust') if task_data.get(k) is not None]
        _adjs = set()
        for _ar in _adj_raw:
            _norm = _adj_map.get(str(_ar).strip().lower()) if isinstance(_ar, str) else None
            if _norm is None:
                return {"task_type": "data_import", "status": "failed",
                        "error": f"不支持adjustment拒绝忽略: {_ar!r}",
                        "imported_count": 0, "total_records": 0}
            _adjs.add(_norm)
        if len(_adjs) > 1:
            return {"task_type": "data_import", "status": "failed",
                    "error": f"adjustment与adjust冲突: {_adj_raw!r}",
                    "imported_count": 0, "total_records": 0}
        adjustment = _adjs.pop() if _adjs else 'none'
        _count_req = task_data.get('count')
        if _count_req is not None and (isinstance(_count_req, bool)
                or not isinstance(_count_req, int) or not (1 <= _count_req <= 200000)):
            return {"task_type": "data_import", "status": "failed",
                    "error": f"count须1..200000整数: {_count_req!r}",
                    "imported_count": 0, "total_records": 0}
        for _dk in ('start_date', 'end_date', 'data_source'):
            if task_data.get(_dk) is not None and not isinstance(task_data[_dk], str):
                return {"task_type": "data_import", "status": "failed",
                        "error": f"{_dk}须字符串", "imported_count": 0, "total_records": 0}
        symbols = task_data.get("symbols", [])
        if isinstance(symbols, (str, bytes)) or not isinstance(symbols, (list, tuple)):
            return {"task_type": "data_import", "status": "failed",
                    "error": "symbols须为代码列表", "imported_count": 0, "total_records": 0}
        # 去重保序:重复导入重复计数/重复行;上限防无界任务
        if any(not isinstance(x,str) or not x.strip() for x in symbols):
            return {"task_type":"data_import","status":"failed","error":"symbols须非空字符串列表拒绝字符串化造假","imported_count":0,"total_records":0}
        # 规范身份去重:大小写/裸码与带市场同票只计一次
        from core.symbol_identity import parse_symbol as _ps
        _deduped = []
        _by_code = {}
        for _x in symbols:
            _s = _x.strip()
            _mkt, _code = _ps(_s)
            if not _code or _mkt == 'CONFLICT':
                return {"task_type": "data_import", "status": "failed",
                        "error": f"symbols含无效身份: {_s!r}",
                        "imported_count": 0, "total_records": 0}
            _markets = _by_code.setdefault(_code, set())
            if _mkt is None:
                if _markets:
                    continue
                _markets.add(None)
            else:
                if None in _markets or _mkt in _markets:
                    continue
                _markets.add(_mkt)
            _deduped.append(_s.upper())
        symbols = _deduped
        if len(symbols) > 5000:
            return {"task_type": "data_import", "status": "failed",
                    "error": f"symbols超上限5000: {len(symbols)}",
                    "imported_count": 0, "total_records": 0}
        data_source = task_data.get("data_source", "tongdaxin")
        start_date = task_data.get("start_date")
        end_date = task_data.get("end_date")
        
        logger.info(f"数据导入任务: {len(symbols)}只股票, 数据源: {data_source}")
        
        # 真实实现：调用实际的数据导入逻辑
        try:
            # 导入必要的模块
            from core.real_data_provider import RealDataProvider
            from core.asset_database_manager import get_asset_separated_database_manager, AssetType, DataType
            import pandas as pd
            
            provider = RealDataProvider()
            asset_manager = get_asset_separated_database_manager()
            
            imported_count = 0
            total_records = 0
            total_cells = 0
            failed_symbols = []
            partial_symbols = []
            all_kdata_list = []
            
            for symbol in symbols:
                try:
                    # 获取K线数据
                    # 按剩余行数预算限行取数,不先全量物化再查上限
                    _budget = 200000 - total_records
                    if _budget <= 0:
                        failed_symbols.append(symbol)
                        continue
                    kdata = provider.get_real_kdata(
                        code=symbol,
                        freq=freq,
                        start_date=start_date,
                        end_date=end_date,
                        count=min(_budget, _count_req) if _count_req else _budget,
                        data_source=data_source,
                        adjustment=adjustment
                    )
                    if kdata is None or kdata.empty:
                        failed_symbols.append(symbol)
                    elif total_records + len(kdata) > 200000:
                        failed_symbols.append(symbol)
                        logger.warning(f"导入{symbol}超总行数上限200000拒绝物化")
                    else:
                        # 验标的:provider返错票不得覆写symbol列贴对票标签入库
                        _idcols = [c for c in ('symbol', 'code', 'stock_code', 'ts_code') if c in kdata.columns]
                        if not _idcols:
                            failed_symbols.append(symbol); logger.warning(f"导入{symbol}无标的列身份不可证拒绝"); continue
                        from core.symbol_identity import symbols_match as _sm
                        if any(not _sm(v, symbol) for c in _idcols for v in kdata[c]):
                            failed_symbols.append(symbol)
                            logger.warning(f"导入{symbol}身份列冲突/错票/无身份行拒绝")
                            continue
                        if 'adj_type' in kdata.columns and any(
                                str(v).strip().lower() != adjustment for v in kdata['adj_type']):
                            failed_symbols.append(symbol); logger.warning(f"导入{symbol}复权标记与请求不符拒绝"); continue
                        _numcols=[c for c in ('open','high','low','close','volume','amount','turnover') if c in kdata.columns]
                        if any(str(kdata[c].dtype)=='bool' or any(isinstance(v,bool) for v in kdata[c]) for c in _numcols):
                            failed_symbols.append(symbol); logger.warning(f"导入{symbol}bool数值列拒绝冒充1.0"); continue
                        if len(kdata.columns) > 64 or len(kdata) * len(kdata.columns) > 2_000_000 or total_cells + len(kdata)*len(kdata.columns) > 2_000_000:
                            failed_symbols.append(symbol); logger.warning(f"导入{symbol}列数/单元格超预算拒绝"); continue
                        _at=getattr(kdata,'attrs',{}) or {}
                        _attr_bad = bool(_at.get('error') or _at.get('errors')) or any(
                            _k in _at and _at[_k] is not None and _strict_bool_value(_at[_k]) is not False
                            for _k in ('degraded','partial','stale')) or (
                            'complete' in _at and _at['complete'] is not None
                            and _strict_bool_value(_at['complete']) is not True)
                        if _attr_bad:
                            failed_symbols.append(symbol); logger.warning(f"导入{symbol}降级数据拒绝completed: {_at}"); continue
                        # 全时间列互核:datetime/date/timestamp/trade_date 与
                        # DatetimeIndex 任一存在都须可解析且彼此一致,
                        # 不只查首列放行其余列未来/错位
                        _time_sources={}; _tz_sources=set()
                        for _c in ('datetime','date','timestamp','trade_date'):
                            if _c in kdata.columns:
                                _parsed=pd.to_datetime(kdata[_c],errors='coerce')
                                if getattr(_parsed.dtype,'tz',None) is not None:
                                    _tz_sources.add(_c)
                                    _parsed=_parsed.dt.tz_convert('UTC').dt.tz_localize(None)
                                _time_sources[_c]=_parsed.reset_index(drop=True)
                        if isinstance(kdata.index,pd.DatetimeIndex):
                            _idx=pd.Series(kdata.index)
                            if getattr(_idx.dtype,'tz',None) is not None:
                                _tz_sources.add('__index__')
                                _idx=_idx.dt.tz_convert('UTC').dt.tz_localize(None)
                            _time_sources['__index__']=_idx.reset_index(drop=True)
                        _tc=next((c for c in ('datetime','date','timestamp','trade_date') if c in _time_sources),None)
                        _times=_time_sources.get(_tc) if _tc else _time_sources.get('__index__')
                        _time_bad=False
                        if not _time_sources or _times is None:
                            _time_bad=True
                        else:
                            for _name,_src in _time_sources.items():
                                if _src.isna().any() or _src.duplicated().any() or not _src.is_monotonic_increasing:
                                    _time_bad=True; break
                                # 未来容忍收紧至300s(仓内口径),不再容忍1天;
                                # tz 源已归一 UTC naive 用 UTC now,naive 源用本地 now
                                _now=pd.Timestamp.now(tz='UTC').tz_localize(None) if _name in _tz_sources else pd.Timestamp.now()
                                if (_src>_now+pd.Timedelta(seconds=300)).any():
                                    _time_bad=True; break
                            if not _time_bad and len(_time_sources)>1:
                                _ref=_times
                                for _name,_src in _time_sources.items():
                                    if _src is _ref:
                                        continue
                                    _ref_midnight=bool((_ref==_ref.dt.normalize()).all())
                                    _src_midnight=bool((_src==_src.dt.normalize()).all())
                                    if _ref_midnight or _src_midnight:
                                        _same=(_ref.dt.normalize().values==_src.dt.normalize().values).all()
                                    else:
                                        _same=(_ref.values==_src.values).all()
                                    if not _same:
                                        _time_bad=True; break
                        _ohlc=[c for c in ('open','high','low','close') if c in kdata.columns]
                        _va=[c for c in ('volume','amount','turnover') if c in kdata.columns]
                        if any(not (pd.to_numeric(kdata[c],errors='coerce').notna() & __import__('numpy').isfinite(pd.to_numeric(kdata[c],errors='coerce')) & (pd.to_numeric(kdata[c],errors='coerce')>=0)).all() for c in _va):
                            failed_symbols.append(symbol); logger.warning(f"导入{symbol}量额坏行拒绝"); continue
                        import numpy as _np
                        if _time_bad or _times is None or _times.isna().any() or _times.duplicated().any() or len(_ohlc)<4 or any(not (pd.to_numeric(kdata[c],errors='coerce').notna() & _np.isfinite(pd.to_numeric(kdata[c],errors='coerce')) & (pd.to_numeric(kdata[c],errors='coerce')>0)).all() for c in _ohlc):
                            failed_symbols.append(symbol); logger.warning(f"导入{symbol}坏行/未来/重复拒绝"); continue
                        _o,_h,_l,_c=(pd.to_numeric(kdata[x],errors='coerce') for x in ('open','high','low','close'))
                        if not ((_h>=_l)&(_h>=_o)&(_h>=_c)&(_l<=_o)&(_l<=_c)).all():
                            failed_symbols.append(symbol); logger.warning(f"导入{symbol}OHLC关系坏行拒绝"); continue
                        if start_date or end_date:
                            _lo=pd.to_datetime(start_date,errors='coerce') if start_date else None
                            _hi=pd.to_datetime(end_date,errors='coerce') if end_date else None
                            if (start_date and pd.isna(_lo)) or (end_date and pd.isna(_hi)):
                                failed_symbols.append(symbol); continue
                            _mask=pd.Series(True,index=kdata.index)
                            if _lo is not None: _mask &= (_times.values>=_lo)
                            if _hi is not None: _mask &= (_times.values<=_hi+pd.Timedelta(days=1)-pd.Timedelta(seconds=1))
                            if not _mask.all():
                                kdata=kdata[_mask.values]; _times=_times[_mask.values]
                                if kdata.empty:
                                    failed_symbols.append(symbol); continue
                        if start_date or end_date:
                            _actual_lo=_times.min(); _actual_hi=_times.max()
                            _gap_lo=(_actual_lo-_lo).days if _lo is not None and pd.notna(_lo) else 0
                            _gap_hi=(_hi-_actual_hi).days if _hi is not None and pd.notna(_hi) else 0
                            if _gap_lo>15 or _gap_hi>15:
                                partial_symbols.append({'symbol':symbol,'requested_start':str(start_date),'requested_end':str(end_date),'actual_start':str(_actual_lo)[:10],'actual_end':str(_actual_hi)[:10]})
                        kdata_with_meta = kdata.copy()
                        kdata_with_meta['symbol'] = symbol
                        kdata_with_meta['data_source'] = data_source
                        
                        # 如果datetime是索引，转为列
                        if isinstance(kdata_with_meta.index, pd.DatetimeIndex):
                            kdata_with_meta = kdata_with_meta.reset_index()
                            if 'index' in kdata_with_meta.columns:
                                kdata_with_meta = kdata_with_meta.rename(columns={'index': 'datetime'})
                        
                        all_kdata_list.append(kdata_with_meta)
                        imported_count += 1
                        total_records += len(kdata)
                        total_cells += len(kdata) * len(kdata.columns)
                        logger.debug(f"导入 {symbol}: {len(kdata)}条记录")
                
                except Exception as e:
                    failed_symbols.append(symbol)
                    logger.warning(f"导入{symbol}失败: {e}")
            
            # 关键：返回数据给主系统（由主系统统一保存）
            # 将数据转换为可序列化的格式
            serializable_data = []
            if all_kdata_list:
                combined_data = pd.concat(all_kdata_list, ignore_index=True)
                
                # 转换为dict列表（可JSON序列化）
                # 注意：大数据量时可能需要分批返回或使用其他传输方式
                serializable_data = combined_data.to_dict('records')
                import math as _m
                _nan_cleaned=0
                for _row in serializable_data:
                    for _k,_v in list(_row.items()):
                        if isinstance(_v,float) and not _m.isfinite(_v):
                            _row[_k]=None; _nan_cleaned+=1
                if _nan_cleaned and not partial_symbols:
                    partial_symbols.append({'symbol':'*','nonfinite_cells_cleaned':_nan_cleaned})
                logger.info(f"准备返回{len(serializable_data)}条记录给主系统保存")
            
            # 无一导入成功=failed; 部分失败=degraded (外层传播为 FAILED,
            # 但 kdata 仍随结果返回供主系统保存已到手部分)。
            if not symbols or imported_count == 0:
                inner_status = "failed"
            elif failed_symbols or partial_symbols:
                inner_status = "degraded"
            else:
                inner_status = "completed"
            return {
                "task_type": "data_import",
                "symbols_count": len(symbols),
                "imported_count": imported_count,
                "failed_count": len(failed_symbols),
                "failed_symbols": failed_symbols[:100],
                "failed_symbols_truncated": len(failed_symbols) > 100,
                "partial_symbols": partial_symbols[:100],
                "degraded": bool(failed_symbols or partial_symbols),
                "total_records": total_records,
                "data_source": data_source,
                "freq": freq,
                "adjustment": adjustment,
                "status": inner_status,
                **({"error": "no symbols imported"} if inner_status == "failed" else {}),
                # 返回实际数据，由主系统保存
                "kdata": serializable_data,
                "first_symbol": symbols[0] if symbols else None
            }
            
        except ImportError as e:
            logger.error(f"无法导入RealDataProvider: {e}")
            # 返回错误而非模拟数据
            return {
                "task_type": "data_import",
                "symbols_count": len(symbols),
                "imported_count": 0,
                "total_records": 0,
                "data_source": data_source,
                "status": "failed",
                "error": f"数据提供者未配置: {str(e)}",
                "is_mock": False
            }
        except Exception as e:
            logger.error(f"数据导入任务异常: {e}")
            return {
                "task_type": "data_import",
                "status": "failed",
                "error": str(e),
                "is_mock": False
            }
    
    async def _execute_analysis(self, task_id: str, task_data: Dict[str, Any]) -> Dict[str, Any]:
        """执行真实分析任务（节点侧）"""
        _sc, _sy = task_data.get("stock_code"), task_data.get("symbol")
        if _sc and _sy and str(_sc).strip().upper() != str(_sy).strip().upper():
            return {"task_type":"analysis","status":"failed","error":"stock_code与symbol冲突拒绝","is_mock":False}
        stock_code = _sc or _sy
        if not isinstance(stock_code,str) or not stock_code.strip():
            return {"task_type":"analysis","status":"failed","error":"缺stock_code拒绝编造默认标的","is_mock":False}  # iter178
        analysis_type = task_data.get("analysis_type", "technical")

        try:
            logger.info(f"节点执行分析: {stock_code}, 类型: {analysis_type}")

            raise NotImplementedError("analysis engine not integrated")

        except NotImplementedError:
            logger.warning(f"分析引擎未集成，使用降级处理: {stock_code}")
            return {
                "task_type": "analysis",
                "stock_code": stock_code,
                "analysis_type": analysis_type,
                "status": "degraded",
                "message": "分析引擎未集成，节点使用降级模式返回基础数据",
                "is_mock": False
            }
        except Exception as e:
            logger.error(f"节点分析任务失败: {e}")
            return {
                "task_type": "analysis",
                "error": str(e),
                "status": "failed",
                "is_mock": False
            }
    
    async def _execute_backtest(self, task_id: str, task_data: Dict[str, Any]) -> Dict[str, Any]:
        """执行真实回测任务（节点侧）"""
        _sc, _sy = task_data.get("stock_code"), task_data.get("symbol")
        if _sc and _sy and str(_sc).strip().upper() != str(_sy).strip().upper():
            return {"task_type":"backtest","status":"failed","error":"stock_code与symbol冲突拒绝","is_mock":False}
        stock_code = _sc or _sy
        if not isinstance(stock_code,str) or not stock_code.strip():
            return {"task_type":"backtest","status":"failed","error":"缺stock_code拒绝编造默认标的","is_mock":False}
        strategy = task_data.get("strategy", "ma_cross")
        period = task_data.get("period", "1y")

        try:
            logger.info(f"节点执行回测: {stock_code}, 策略: {strategy}")

            raise NotImplementedError("backtest engine not integrated")

        except NotImplementedError:
            logger.warning(f"回测引擎未集成，使用降级处理: {stock_code}")
            return {
                "task_type": "backtest",
                "stock_code": stock_code,
                "strategy": strategy,
                "period": period,
                "status": "degraded",
                "message": "回测引擎未集成，节点使用降级模式返回基础数据",
                "is_mock": False
            }
        except Exception as e:
            logger.error(f"节点回测任务失败: {e}")
            return {
                "task_type": "backtest",
                "error": str(e),
                "status": "failed",
                "is_mock": False
            }
    
    async def _execute_optimization(self, task_id: str, task_data: Dict[str, Any]) -> Dict[str, Any]:
        """执行真实优化任务（节点侧）"""
        pattern = task_data.get("pattern", "head_shoulders")
        method = task_data.get("method", "genetic")

        try:
            logger.info(f"节点执行优化: {pattern}, 方法: {method}")

            raise NotImplementedError("optimization engine not integrated")

        except NotImplementedError:
            logger.warning(f"优化引擎未集成，使用降级处理: {pattern}")
            return {
                "task_type": "optimization",
                "pattern": pattern,
                "method": method,
                "status": "degraded",
                "message": "优化引擎未集成，节点使用降级模式返回基础数据",
                "is_mock": False
            }
        except Exception as e:
            logger.error(f"节点优化任务失败: {e}")
            return {
                "task_type": "optimization",
                "error": str(e),
                "status": "failed",
                "is_mock": False
            }
    
    async def _execute_custom(self, task_id: str, task_data: Dict[str, Any]) -> Dict[str, Any]:
        """执行自定义任务: 未集成执行器, 诚实 degraded 不假完成"""
        return {
            "task_type": "custom",
            "status": "degraded",
            "message": "custom executor not integrated",
            "is_mock": False
        }
    
    def cancel_task(self, task_id: str) -> dict:
        with self._state_lock:
            return self._cancel_task_locked(task_id)

    def _cancel_task_locked(self, task_id: str) -> dict:
        """真取消: 排队移除落 cancelled; 运行中取消子任务标 cancelling,
        终态由执行路径落; 已终态/不存在如实返回不报成功。"""
        if not isinstance(task_id, str) or not task_id.strip():
            return {"task_id": task_id if isinstance(task_id, str) else None, "cancelled": False, "status": "not_found", "reason": "unknown_task", "confirmed": False}
        task_id = task_id.strip()  # 首尾空格规范化,不因空格查无此任务
        if task_id in self.completed_tasks:
            return {"task_id": task_id, "cancelled": False, "status": str(self.completed_tasks[task_id].status.value if hasattr(self.completed_tasks[task_id].status,'value') else self.completed_tasks[task_id].status), "reason": "already_terminal", "confirmed": False}
        child=self._child_by_id.get(task_id)
        if task_id in self.running_tasks or (child is not None and not child.done()):
            self._remember_cancel(task_id)
            if task_id in self.running_tasks:
                self.running_tasks[task_id]['status']='cancelling'
            if child is not None and not child.done():
                child.cancel()
            return {"task_id": task_id, "cancelled": True, "status": "cancelling", "confirmed": False}
        if task_id in self.queued_tasks or task_id in self._pending_items:
            self._remember_cancel(task_id)
            item=self._pending_items.pop(task_id,None)
            self.queued_tasks.pop(task_id,None)
            result=TaskResult(task_id=task_id,status=TaskStatus.CANCELLED,
                error='cancelled while queued',completed_at=datetime.now())
            self._store_completed(task_id,result)
            if item is not None and item[6] is not None and not item[6].done():
                item[6].set_result(copy.deepcopy(result))
            return {"task_id": task_id, "cancelled": True, "status": "cancelled", "confirmed": True}
        return {"task_id": task_id if isinstance(task_id, str) else None, "cancelled": False, "status": "not_found", "reason": "unknown_task", "confirmed": False}

    def get_task_status(self, task_id: str) -> Optional[TaskResult]:
        """获取任务状态:排队过deadline落cancelled终态,不恒PENDING。"""
        if not isinstance(task_id, str) or not task_id.strip():
            return None
        task_id = task_id.strip()
        with self._state_lock:
            if task_id in self.running_tasks:
                info = self.running_tasks[task_id]
                _st = info.get('status')
                _status = (TaskStatus.TIMEOUT_UNKNOWN if _st == 'timeout_unknown'
                           else TaskStatus.CANCELLING if _st == 'cancelling'
                           else TaskStatus.RUNNING)
                return TaskResult(
                    task_id=task_id,
                    status=_status,
                    started_at=info["started_at"],
                    completed_at=None,
                    execution_time=max(0.0, (datetime.now() - info["started_at"]).total_seconds())
                )
            elif task_id in self.queued_tasks:
                info = self.queued_tasks[task_id]
                _deadline = info.get('deadline')
                _queued_at = info.get('queued_at')
                _age = (max(0.0, (datetime.now() - _queued_at).total_seconds())
                        if isinstance(_queued_at, datetime) else 0.0)
                if _deadline is not None and time.monotonic() >= _deadline:
                    # 过deadline:落终态+唤醒等待者,调度器后续凭终态跳过执行
                    _item = self._pending_items.pop(task_id, None)
                    self.queued_tasks.pop(task_id, None)
                    _result = TaskResult(
                        task_id=task_id, status=TaskStatus.CANCELLED,
                        error='queue deadline expired',
                        completed_at=datetime.now(), execution_time=_age)
                    _stored = self._store_completed(task_id, _result)
                    if _item is not None and _item[6] is not None \
                            and not _item[6].done():
                        _item[6].set_result(copy.deepcopy(_stored))
                    return copy.deepcopy(_stored)
                return TaskResult(
                    task_id=task_id,
                    status=TaskStatus.PENDING,
                    started_at=None,
                    completed_at=None,
                    execution_time=0.0,  # 模型契约pending不得带execution_time
                    result={'queued_age_seconds': _age,
                            'queued_at': _queued_at.isoformat()
                            if isinstance(_queued_at, datetime) else None},
                )
            elif task_id in self.completed_tasks:
                return copy.deepcopy(self.completed_tasks[task_id])
            else:
                return None

    def get_statistics(self) -> Dict[str, Any]:
        """获取统计信息"""
        return {
            "total_executed": self.total_executed,
            "total_failed": self.total_failed,
            "total_cancelled": getattr(self,'total_cancelled',0),
            "success_rate": self.total_executed / (self.total_executed + self.total_failed + getattr(self,'total_cancelled',0))
                          if (self.total_executed + self.total_failed + getattr(self,'total_cancelled',0)) > 0 else None,
            "average_time": self.total_time / self.total_executed
                          if self.total_executed > 0 else None,
            "active_tasks": len(self.running_tasks),
            "queued_tasks": len(self.queued_tasks),
            "pending_tasks": len(self.queued_tasks),
            "completed_tasks_cached": len(self.completed_tasks)
        }

