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
        self._max_workers = (
            config.max_workers if config and hasattr(config, 'max_workers') else 4)
        self._semaphore: asyncio.Semaphore = asyncio.Semaphore(self._max_workers)
        self._scheduler_task: Optional[asyncio.Task] = None
        self._bound_loop: Optional[asyncio.AbstractEventLoop] = None
        # 排队任务原件: loop 更换 (如 TestClient 每请求新 loop / 服务重启
        # 同进程复用 executor) 时据此重建队列, 任务不丢不假 pending。
        self._pending_items: Dict[str, tuple] = {}
        self._child_tasks=set()
        self._child_by_id={}
        from collections import OrderedDict as _OD
        self._cancel_requested=_OD()  # 有界墓碑,与_seen_ids同窗口防ID复用误杀
        self._stopping=False
        
        # 统计信息
        self.total_executed = 0
        self.total_failed = 0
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
        """终态统一写入+修剪:多路径直写曾绕过容量修剪无界增长"""
        if task_id not in self.completed_tasks:
            self.completed_tasks[task_id] = result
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
        return self.completed_tasks.get(task_id, result)
    
    def start_scheduler(self):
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
                    self.total_failed += 1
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
            self._scheduler_task = asyncio.create_task(self._priority_scheduler())
            logger.info("优先级任务调度器已启动")
        elif self._scheduler_task.cancelling():
            # stop->start竞态:旧调度器取消中未done,挂回调续建防任务假PENDING
            _old = self._scheduler_task
            def _restart(_t, _self=self):
                if not _self._stopping and _self._scheduler_task is _t:
                    _self._scheduler_task = None
                    _self.start_scheduler()
            _old.add_done_callback(_restart)
    
    def stop_scheduler(self):
        """停止调度器: 取消子任务/排队等待者, 不假报已停(子任务终态由其回调落)"""
        self._stopping=True
        for _t in list(self._child_tasks):
            _t.cancel()
        for _tid,_item in list(self._pending_items.items()):
            _fut=_item[6]
            if _fut is not None and not _fut.done():
                _fut.set_result(TaskResult(task_id=_tid,status=TaskStatus.CANCELLED,
                    error="scheduler stopped",completed_at=datetime.now()))
            self._remember_cancel(_tid)
            self._store_completed(_tid,TaskResult(task_id=_tid,status=TaskStatus.CANCELLED,
                error="scheduler stopped",completed_at=datetime.now()))
            self.queued_tasks.pop(_tid,None); self._pending_items.pop(_tid,None)
        if self._scheduler_task and not self._scheduler_task.done():
            self._scheduler_task.cancel()
        logger.info("优先级任务调度器停止已请求(子任务取消中)")

    def enqueue_task(self, task_id: str, task_type: TaskType,
                     task_data: Dict[str, Any], priority: int = 5,
                     timeout: int = 300,
                     future: Optional["asyncio.Future"] = None) -> None:
        """
        同步校验并入队 (R8)。校验/重复/队列满当场抛错, 调用方不得假报
        已接收; 成功返回时任务已登记为 PENDING 且可查状态。
        """
        if not isinstance(task_id, str) or not task_id or len(task_id) > MAX_TASK_ID_LEN:
            raise ValueError(f"duplicate/empty task_id: {task_id!r}")
        if task_id not in self._seen_ids:
            # ID已淘汰出幂等窗口合法复用:旧取消墓碑不得幽灵误杀
            _cr = getattr(self, '_cancel_requested', None)
            if _cr is not None:
                _cr.pop(task_id, None)
            self.completed_tasks.pop(task_id, None)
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
        return await future

    async def _priority_scheduler(self):
        """优先级调度器主循环"""
        while True:
            try:
                priority, _seq, task_id, task_type, task_data, timeout, future = await self._task_queue.get()
                # 取消 tombstone:排队取消后item仍在队列,调度器不得再执行
                if task_id in self._cancel_requested or task_id in self.completed_tasks \
                        or task_id not in self._pending_items:
                    _res = self.completed_tasks.get(task_id) or TaskResult(
                        task_id=task_id, status=TaskStatus.CANCELLED,
                        error='cancelled while queued', completed_at=datetime.now())
                    self._store_completed(task_id, _res)
                    if future is not None and not future.done():
                        future.set_result(_res)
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
                                self._store_completed(task_id,result); self.total_failed+=1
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
                            future.set_result(result)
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
                        future.set_result(result)
                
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
                    # 等真结束再释放信号量/落终态, 不假终止
                    try:
                        await _inner
                    except Exception:
                        pass
                raise

            completed_at = datetime.now()
            execution_time = (completed_at - started_at).total_seconds()

            # 内层状态向上传播 (R8): degraded/failed/service_unavailable 等
            # 非 completed 内层结果不得外层报 COMPLETED、不得计成功。
            inner_status = result.get("status") if isinstance(result, dict) else None
            inner_error = result.get("error") if isinstance(result, dict) else None
            not_saved = isinstance(result, dict) and result.get("saved_to_db") is False
            if inner_error or not_saved or (
                    inner_status is not None and inner_status != "completed"):
                error_msg = str(inner_error or (
                    "saved_to_db=False" if not_saved
                    else f"inner status: {inner_status}"))
                task_result = TaskResult(
                    task_id=task_id,
                    status=TaskStatus.FAILED,
                    result=result if isinstance(result, dict) else None,
                    error=error_msg,
                    started_at=started_at,
                    completed_at=completed_at,
                    execution_time=execution_time
                )
                self.total_failed += 1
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
                self.total_executed += 1
                self.total_time += execution_time
                logger.info(f"任务完成: {task_id}, 耗时: {execution_time:.2f}秒")
            
        except asyncio.TimeoutError:
            completed_at = datetime.now()
            execution_time = (completed_at - started_at).total_seconds()
            
            error_msg = f"任务执行超时（{timeout}秒）"
            logger.error(f"任务超时: {task_id}")
            
            task_result = TaskResult(
                task_id=task_id,
                status=TaskStatus.TIMEOUT_UNKNOWN,
                error=error_msg+"(底层已结束,结果未知禁止自动重跑)",
                started_at=started_at,
                completed_at=completed_at,
                execution_time=execution_time
            )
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
        
        return task_result
    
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
        symbols = task_data.get("symbols", [])
        if isinstance(symbols, (str, bytes)) or not isinstance(symbols, (list, tuple)):
            return {"task_type": "data_import", "status": "failed",
                    "error": "symbols须为代码列表", "imported_count": 0, "total_records": 0}
        # 去重保序:重复导入重复计数/重复行;上限防无界任务
        symbols = list(dict.fromkeys(str(x).strip() for x in symbols if str(x).strip()))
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
            failed_symbols = []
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
                        freq='1d',
                        start_date=start_date,
                        end_date=end_date,
                        count=_budget,
                        data_source=data_source
                    )
                    if kdata is None or kdata.empty:
                        failed_symbols.append(symbol)
                    elif total_records + len(kdata) > 200000:
                        failed_symbols.append(symbol)
                        logger.warning(f"导入{symbol}超总行数上限200000拒绝物化")
                    else:
                        # 验标的:provider返错票不得覆写symbol列贴对票标签入库
                        _sc = next((c for c in ('symbol', 'code', 'stock_code') if c in kdata.columns), None)
                        if _sc is not None:
                            _syms = {str(v).strip().split('.')[0].split('_')[0] for v in kdata[_sc].dropna().unique()}
                            if _syms and _syms != {str(symbol).strip().split('.')[0].split('_')[0]}:
                                failed_symbols.append(symbol)
                                logger.warning(f"导入{symbol}标的不一致拒绝: {_syms}")
                                continue
                        _at=getattr(kdata,'attrs',{}) or {}
                        from core.bool_parsing import strict_bool as _sb
                        if _at.get('error') or _sb(_at.get('degraded')) or _sb(_at.get('partial')) or _sb(_at.get('stale')) or _at.get('complete') is False:
                            failed_symbols.append(symbol); logger.warning(f"导入{symbol}降级数据拒绝completed: {_at}"); continue
                        _tc=next((c for c in ('datetime','date','timestamp') if c in kdata.columns),None)
                        _times=pd.to_datetime(kdata[_tc],errors='coerce') if _tc else (pd.Series(kdata.index) if isinstance(kdata.index,pd.DatetimeIndex) else None)
                        _ohlc=[c for c in ('open','high','low','close') if c in kdata.columns]
                        import numpy as _np
                        if _times is None or _times.isna().any() or _times.duplicated().any() or (_times>pd.Timestamp.now()+pd.Timedelta(days=1)).any() or len(_ohlc)<4 or any(not (pd.to_numeric(kdata[c],errors='coerce').notna() & _np.isfinite(pd.to_numeric(kdata[c],errors='coerce')) & (pd.to_numeric(kdata[c],errors='coerce')>0)).all() for c in _ohlc) or (_sc is not None and not _syms):
                            failed_symbols.append(symbol); logger.warning(f"导入{symbol}坏行/未来/重复拒绝"); continue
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
                logger.info(f"准备返回{len(serializable_data)}条记录给主系统保存")
            
            # 无一导入成功=failed; 部分失败=degraded (外层传播为 FAILED,
            # 但 kdata 仍随结果返回供主系统保存已到手部分)。
            if not symbols or imported_count == 0:
                inner_status = "failed"
            elif failed_symbols:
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
                "total_records": total_records,
                "data_source": data_source,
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
        stock_code = task_data.get("stock_code", task_data.get("symbol", "000001"))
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
        stock_code = task_data.get("stock_code", "000001")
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
        """真取消: 排队移除落 cancelled; 运行中取消子任务标 cancelling,
        终态由执行路径落; 已终态/不存在如实返回不报成功。"""
        if task_id in self.completed_tasks:
            return {"cancelled": False, "status": str(self.completed_tasks[task_id].status.value if hasattr(self.completed_tasks[task_id].status,'value') else self.completed_tasks[task_id].status), "reason": "already_terminal"}
        child=self._child_by_id.get(task_id)
        if task_id in self.running_tasks or (child is not None and not child.done()):
            self._remember_cancel(task_id)
            if task_id in self.running_tasks:
                self.running_tasks[task_id]['status']='cancelling'
            if child is not None and not child.done():
                child.cancel()
            return {"cancelled": True, "status": "cancelling", "confirmed": False}
        if task_id in self.queued_tasks or task_id in self._pending_items:
            self._remember_cancel(task_id)
            item=self._pending_items.pop(task_id,None)
            self.queued_tasks.pop(task_id,None)
            result=TaskResult(task_id=task_id,status=TaskStatus.CANCELLED,
                error='cancelled while queued',completed_at=datetime.now())
            self._store_completed(task_id,result)
            if item is not None and item[6] is not None and not item[6].done():
                item[6].set_result(result)
            return {"cancelled": True, "status": "cancelled", "confirmed": True}
        return {"cancelled": False, "status": "not_found", "reason": "unknown_task"}

    def get_task_status(self, task_id: str) -> Optional[TaskResult]:
        """获取任务状态"""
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
            return TaskResult(
                task_id=task_id,
                status=TaskStatus.PENDING,
                started_at=None,
                completed_at=None,
                execution_time=0.0
            )
        elif task_id in self.completed_tasks:
            return __import__("copy").deepcopy(self.completed_tasks[task_id])
        else:
            return None
    
    def get_statistics(self) -> Dict[str, Any]:
        """获取统计信息"""
        return {
            "total_executed": self.total_executed,
            "total_failed": self.total_failed,
            "success_rate": self.total_executed / (self.total_executed + self.total_failed)
                          if (self.total_executed + self.total_failed) > 0 else None,
            "average_time": self.total_time / self.total_executed
                          if self.total_executed > 0 else None,
            "active_tasks": len(self.running_tasks),
            "queued_tasks": len(self.queued_tasks),
            "pending_tasks": len(self.queued_tasks),
            "completed_tasks_cached": len(self.completed_tasks)
        }

