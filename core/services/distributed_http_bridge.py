"""
分布式HTTP桥接模块

提供HTTP远程调用和本地fallback机制
当有可用节点时通过HTTP调用，否则本地执行

作者: FactorWeave-Quant团队
版本: 1.0.0
日期: 2025-10-23
"""

import asyncio
import time
import os
from typing import Dict, Any, Optional, List
from datetime import datetime
from loguru import logger

# HTTP客户端
try:
    import httpx
    HTTP_AVAILABLE = True
except ImportError:
    logger.warning("httpx未安装，仅支持本地执行模式")
    HTTP_AVAILABLE = False

# R240-P0: CWE-918 SSRF 防御接入 (节点健康检查 sink L447)
from core.security.url_validator import SSRFBlockedError, assert_safe_url as _uv_assert


def _assert_node_url_safe(url: str) -> bool:
    """节点健康检查 URL 安全校验 (R240-P0, L447 sink 接入)

    与 distributed_service 一致: mode="lan_ok" 允许内网 (集群节点),
    仍拦截回环/链路本地/元数据 — 防伪节点将请求指向本机/云元数据.
    """
    _uv_assert(url, dns_resolve=True, mode="lan_ok")
    return True

from distributed_node.api.models import (
    TaskType, TaskRequest, TaskResult, NodeHealth, TaskStatus, TaskResponse)


def _validate_task_ack(body, task_id) -> TaskResponse:
    """入队ack严格校验:strict JSON对象、task_id一致、status已接受
    (pending/running)、无error字段;旧任务completed/串号/坏body一律拒绝,
    调用方按RemoteResultUnknownError处理(POST已发出结果未知)。"""
    from core.strict_json import strict_json_loads as _sj
    if isinstance(body, (bytes, bytearray)):
        body = bytes(body).decode('utf-8')
    data = _sj(body)
    if not isinstance(data, dict):
        raise ValueError('入队ack非JSON对象')
    for _k in ('error', 'errors', 'error_message'):
        if data.get(_k):
            raise ValueError(f'入队ack带{_k}拒绝: {data.get(_k)!r}')
    ack = TaskResponse(**data)
    if ack.task_id != str(task_id):
        raise ValueError(f'入队ack task_id不符: {ack.task_id}!={task_id}')
    if ack.status not in (TaskStatus.PENDING, TaskStatus.RUNNING):
        raise ValueError(f'入队ack状态未接受: {ack.status}')
    return ack


def _downgrade_if_not_saved(result: TaskResult) -> TaskResult:
    """saved_to_db=False 不得报 completed (R8): 数据没落库就是没完成。
    内层 status 同步改 failed, 保留其余结果供排查。"""
    from core.bool_parsing import strict_bool as _sb
    if isinstance(result.result, dict) and "saved_to_db" in result.result \
            and not _sb(result.result.get("saved_to_db"), default=False) \
            and result.status == TaskStatus.COMPLETED:
        result.status = TaskStatus.FAILED
        result.error = result.error or "saved_to_db=False: data not persisted"
        result.result["status"] = "failed"
        result.result["error"] = result.result.get("error") or result.error
    return result


def _valid_symbols(symbols):
    if not isinstance(symbols,(list,tuple)) or not symbols or len(symbols)>10000: return None
    out=[]
    for s in symbols:
        if not isinstance(s,str) or not s.strip() or len(s)>32: return None
        if s.strip() not in out: out.append(s.strip())
    return out

def _count(v):
    import math
    if isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) or v<0 or int(v)!=v: return None
    return int(v)

class RemoteNotAcceptedError(RuntimeError):
    """远程未接单 (无节点/配置错误/选节点失败): 可安全本地执行。"""


class RemoteResultUnknownError(RuntimeError):
    """已向节点发出执行请求但结果未知 (超时/断连/轮询失败):
    节点可能已接单执行, 本地重跑会双跑, 必须如实报失败待核。"""


def _receipt_contradiction(tr):
    """completed矛盾回执判定:内层failed/error/未来倒序时间/负耗时。"""
    import math as _m
    from datetime import datetime as _dt, timezone as _tz
    _st = str(getattr(getattr(tr, 'status', ''), 'value', getattr(tr, 'status', '')) or '')
    _res = getattr(tr, 'result', None)
    if _st == 'completed':
        if getattr(tr, 'error', None):
            return 'completed_with_error'
        if isinstance(_res, dict) and str(_res.get('status', '')).lower() in ('failed', 'error', 'cancelled', 'degraded'):
            return 'inner_failed'
        if isinstance(_res, dict) and _res.get('degraded') is True:
            return 'completed_degraded'
    _et = getattr(tr, 'execution_time', 0)
    if isinstance(_et, bool) or not isinstance(_et, (int, float)) or not _m.isfinite(float(_et)) or float(_et) < 0:
        return 'bad_execution_time'
    _sa, _ca = getattr(tr, 'started_at', None), getattr(tr, 'completed_at', None)
    _now = _dt.now(_tz.utc)
    for _t in (_sa, _ca):
        if _t is not None:
            _tt = _t if _t.tzinfo else _t.replace(tzinfo=_tz.utc)
            if (_tt - _now).total_seconds() > 3600:
                return 'future_timestamp'
    if _sa is not None and _ca is not None:
        _a = _sa if _sa.tzinfo else _sa.replace(tzinfo=_tz.utc)
        _b = _ca if _ca.tzinfo else _ca.replace(tzinfo=_tz.utc)
        if _b < _a:
            return 'time_order'
    return None


class DistributedHTTPBridge:
    """分布式HTTP桥接器"""

    def __init__(self, api_key: Optional[str] = None):
        """初始化HTTP桥接器。R5: 节点端强制X-API-Key,桥接必须带key
        (每节点api_key优先,其次构造参数/环境NODE_API_KEY),无key远程
        请求fail-closed,不静默无鉴权调用。"""
        self._api_key = api_key or os.environ.get('NODE_API_KEY')
        self.http_client: Optional[httpx.AsyncClient] = None
        self.available_nodes: Dict[str, Dict[str, Any]] = {}
        self.node_health_cache: Dict[str, NodeHealth] = {}
        self._health_fetched_at: Dict[str, float] = {}  # 本地monotonic抓取时间,节点自报心跳不作TTL
        self._health_inflight: Dict[str, asyncio.Task] = {}
        self._closed=False

        if HTTP_AVAILABLE:
            self.http_client = httpx.AsyncClient(timeout=300.0, follow_redirects=False)
            logger.info("HTTP桥接器初始化成功")
        else:
            logger.warning("HTTP桥接器以本地模式运行")

    def _headers(self, node: Dict[str, Any]) -> Dict[str, str]:
        key = node.get('api_key') or self._api_key
        if not key:
            raise RuntimeError('node api key not configured (NODE_API_KEY)')
        return {'X-API-Key': key}

    async def _pinned(self, url, method='GET', headers=None, json_body=None,
                      timeout=10.0, max_bytes=8*1024*1024):
        """钉IP请求(lan_ok):校验与连接同一次解析,杜绝httpx二次解析DNS重绑定。
        返回(status, body_bytes);3xx抛HTTPError不跟随。"""
        from core.security.url_validator import safe_http_request
        return await asyncio.to_thread(
            safe_http_request, url, method, headers, json_body,
            timeout, 'lan_ok', max_bytes)

    async def execute_task(self,
                           task_id: str,
                           task_type: str,
                           task_data: Dict[str, Any],
                           priority: int = 5,
                           timeout: int = 300) -> TaskResult:
        """
        执行任务（自动选择远程或本地）

        支持任务自动拆分到多个节点并行执行

        Args:
            task_id: 任务ID
            task_type: 任务类型
            task_data: 任务数据
            priority: 优先级
            timeout: 超时时间

        Returns:
            任务结果
        """
        if getattr(self,'_closed',False):
            return TaskResult(task_id=task_id,status=TaskStatus.FAILED,result={'status':'failed'},error='bridge_closed',started_at=datetime.now(),completed_at=datetime.now())
        if task_type=="data_import" and isinstance(task_data,dict) and "symbols" in task_data:
            _syms=_valid_symbols(task_data.get("symbols"))
            if _syms is None:
                return TaskResult(task_id=task_id,status=TaskStatus.FAILED,result={'status':'failed'},error='symbols须为非空去重字符串列表',started_at=datetime.now(),completed_at=datetime.now())
            task_data={**task_data,"symbols":_syms}
        # 检查是否有可用节点
        if self.has_available_nodes():
            try:
                # 新逻辑：支持任务拆分到多个节点
                return await self._execute_distributed(
                    task_id, task_type, task_data, priority, timeout
                )
            except RemoteResultUnknownError as e:
                # 已接单/结果未知: 不本地重跑 (双跑), 如实失败
                logger.error(f"远程结果未知, 不本地重跑: {e}")
                return TaskResult(
                    task_id=task_id, status=TaskStatus.FAILED,
                    result={'status': 'failed', 'result_unknown': True},
                    error=f"remote result unknown: {e}",
                    started_at=datetime.now(), completed_at=datetime.now())
            except Exception as e:
                logger.warning(f"分布式未接单 ({e})，切换到本地执行")
                return await self._execute_locally(task_id, task_type, task_data, timeout)
        else:
            logger.info("无可用节点，使用本地执行")
            return await self._execute_locally(task_id, task_type, task_data, timeout)

    async def _execute_distributed(self,
                                   task_id: str,
                                   task_type: str,
                                   task_data: Dict[str, Any],
                                   priority: int,
                                   timeout: int) -> TaskResult:
        """
        分布式执行任务（支持任务拆分和多节点并行）

        逻辑：
        1. 如果任务可拆分（如多个股票），拆分到多个节点并行
        2. 如果任务不可拆分，选择单个最佳节点
        3. 收集所有节点的结果并合并
        """
        if getattr(self,'_closed',False):
            raise RemoteNotAcceptedError('bridge_closed')
        # 检查任务是否可拆分（当前支持data_import类型的股票列表拆分）
        if task_type == "data_import" and "symbols" in task_data:
            symbols = task_data["symbols"]
            available_nodes = self.get_available_nodes()

            # 如果有多只股票且有多个节点，进行拆分
            if len(symbols) > 1 and len(available_nodes) > 1:
                logger.info(f"任务拆分：{len(symbols)}只股票 → {len(available_nodes)}个节点")
                return await self._execute_split_task(
                    task_id, task_type, task_data, priority, timeout
                )

        # 不可拆分或单节点，使用原有逻辑
        return await self._execute_on_single_node(
            task_id, task_type, task_data, priority, timeout
        )

    def _save_kdata_to_db(self, kdata: list, symbols: list) -> bool:
        """主系统统一保存节点返回的 kdata; 无数据/保存失败/异常一律 False。"""
        if not kdata:
            return False
        try:
            from core.asset_database_manager import (
                get_asset_separated_database_manager, AssetType, DataType)
            import pandas as pd
            if len(kdata)>200000: return False
            combined_data = pd.DataFrame(kdata)
            if len(combined_data.columns)>64: return False
            _req={str(s).strip().upper() for s in (symbols or [])}
            _idcols=[c for c in ('symbol','stock_code','code','ts_code') if c in combined_data.columns]
            if not _req or not _idcols: return False
            # 全身份列互核:每列每值都须与请求一致;双方带后缀时后缀必须相同
            # (000001.SH 不得冒充 000001.SZ),仅裸代码可补后缀
            def _match(i):
                i=i.strip().upper()
                for r in _req:
                    if i==r: return True
                    if '.' not in i and i==r.split('.')[0]: return True
                    if '.' not in r and r==i.split('.')[0]: return True
                return False
            for _col in _idcols:
                _vals=combined_data[_col]
                if _vals.isna().any(): return False
                _ids={str(v).strip() for v in _vals.unique()}
                if not _ids or not all(_match(i) for i in _ids): return False
            # 覆盖完整性:每个请求标的须有行覆盖;同裸码多市场时裸行不可冒充任一
            from collections import Counter as _Counter
            _bare_counts=_Counter(r.split('.')[0] for r in _req)
            _covered=set()
            for _, _row in combined_data.iterrows():
                _row_ids=[str(_row[_c]).strip().upper() for _c in _idcols]
                for _r in _req:
                    if all(_match(_i) and (_i==_r or ('.' not in _i and _bare_counts[_r.split('.')[0]]==1 and _i==_r.split('.')[0]) or ('.' not in _r and _r==_i.split('.')[0])) for _i in _row_ids):
                        _covered.add(_r)
            if _covered != _req: return False
            import math as _math
            for _c in ('open','high','low','close'):
                if _c not in combined_data.columns: return False
                _v=pd.to_numeric(combined_data[_c],errors='coerce')
                if _v.isna().any() or (_v<=0).any() or not _v.map(_math.isfinite).all(): return False
            _o=pd.to_numeric(combined_data['open'],errors='coerce'); _h=pd.to_numeric(combined_data['high'],errors='coerce')
            _l=pd.to_numeric(combined_data['low'],errors='coerce'); _cl=pd.to_numeric(combined_data['close'],errors='coerce')
            if ((_h<_o)|(_h<_cl)|(_l>_o)|(_l>_cl)|(_h<_l)).any(): return False  # OHLC关系坏行拒绝落库
            for _c in ('volume','amount'):
                if _c in combined_data.columns:
                    _v=pd.to_numeric(combined_data[_c],errors='coerce')
                    if _v.isna().any() or (_v<0).any() or not _v.map(_math.isfinite).all(): return False
            _datecols=[c for c in ('date','trade_date','datetime','timestamp') if c in combined_data.columns]
            if not _datecols: return False  # 无日期列不得落库报saved
            _parsed={}
            for _c in _datecols:
                _d=pd.to_datetime(combined_data[_c],errors='coerce')
                from core.future_gate import axis_has_future as _ahf221
                if _d.isna().any() or _ahf221(_d, date_only=_c in ('date','trade_date','report_date')): return False
                _parsed[_c]=_d
            _first=_parsed[_datecols[0]]
            for _c in _datecols[1:]:
                if not (_parsed[_c]==_first).all(): return False  # 多日期列冲突
            _key=pd.DataFrame({'_id':combined_data[_idcols[0]].astype(str).str.strip().str.upper(),'_d':_first})
            if _key.duplicated().any(): return False  # 同标的同日期重复/冲突拒绝
            asset_manager = get_asset_separated_database_manager()
            success = asset_manager.store_standardized_data(
                data=combined_data,
                asset_type=AssetType.STOCK_A,
                data_type=DataType.HISTORICAL_KLINE)
            from core.bool_parsing import receipt_ok as _rok
            _ok = _rok(success)
            if _ok:
                logger.info(f"主系统已保存数据: {len(combined_data)}条记录")
            else:
                logger.error(f"主系统数据保存失败(回执未确认): {success!r}")
            return _ok
        except Exception as e:
            logger.error(f"主系统保存数据异常: {e}")
            return False

    async def _execute_split_task(self,
                                  task_id: str,
                                  task_type: str,
                                  task_data: Dict[str, Any],
                                  priority: int,
                                  timeout: int) -> TaskResult:
        """拆分任务到多个节点并行执行"""
        symbols = task_data["symbols"]
        # 迭代125: 拆分前逐节点健康过滤,死/过载节点不派单
        available_nodes = []
        for _n in self.get_available_nodes():
            _full = self.available_nodes.get(_n.get('node_id'), _n)
            _h = await self._get_node_health(_full)
            _caps=_full.get('capabilities')
            if not _caps or 'data_import' not in _caps: continue  # iter178 未知能力不当全能
            if _h and _h.status in ("healthy", "active", "busy"):
                available_nodes.append(_full)  # 内部派单保留per-node api_key,仅对外展示脱敏
        if not available_nodes:
            return await self._execute_on_single_node(task_id, task_type, task_data, priority, timeout)

        # 将股票列表分配到各个节点
        import math
        symbols_per_node = math.ceil(len(symbols) / len(available_nodes))

        sub_tasks = []; _sub_meta=[]
        for i, node in enumerate(available_nodes):
            start_idx = i * symbols_per_node
            end_idx = min(start_idx + symbols_per_node, len(symbols))

            if start_idx >= len(symbols):
                break

            sub_symbols = symbols[start_idx:end_idx]
            sub_task_id = f"{task_id}_node{i}_{node['node_id']}"

            # 创建子任务数据
            sub_task_data = task_data.copy()
            sub_task_data["symbols"] = sub_symbols

            logger.info(f"子任务 {sub_task_id}: {len(sub_symbols)}只股票 → 节点 {node['node_id']}")

            # 创建异步任务
            sub_task = self._execute_on_specific_node(
                node, sub_task_id, task_type, sub_task_data, priority, timeout
            )
            sub_tasks.append(sub_task); _sub_meta.append((sub_task_id,list(sub_symbols)))

        # 并行等待所有子任务完成
        logger.info(f"并行执行 {len(sub_tasks)} 个子任务...")
        results = await asyncio.gather(*sub_tasks, return_exceptions=True)

        # 合并结果并收集所有节点返回的数据
        total_imported = 0
        total_records = 0
        failed_nodes = []
        all_kdata = []  # 收集所有节点的数据

        for i, result in enumerate(results):
            if isinstance(result, Exception):
                logger.error(f"子任务 {i} 失败: {result}")
                failed_nodes.append(i)
            else:
                if result.status != "completed":
                    failed_nodes.append(i)
                _exp_id,_exp_syms=_sub_meta[i] if i<len(_sub_meta) else (None,[])
                if str(getattr(result,'task_id','')) != str(_exp_id):
                    failed_nodes.append(i)  # 子任务回执串号不计入
                    continue
                if result.result:
                    _ic=_count(result.result.get("imported_count",0)); _tr=_count(result.result.get("total_records",0))
                    _kd=result.result.get("kdata",[])
                    if _ic is None or _tr is None or _ic>len(_exp_syms) or not isinstance(_kd,(list,tuple)) or _tr!=len(_kd):
                        failed_nodes.append(i)
                    else:
                        total_imported += _ic; total_records += _tr
                    # 部分失败 (degraded->failed) 也保存已到手数据, 不因
                    # 外层失败把 kdata 一起丢掉; 总状态仍如实报 failed。
                    node_kdata = result.result.get("kdata", [])
                    if node_kdata:
                        all_kdata.extend(node_kdata)

        # 关键：主系统统一保存所有节点返回的数据
        saved_to_db = self._save_kdata_to_db(all_kdata, symbols)

        # 任一节点失败或数据未落库 => failed, 不报 completed
        # (旧 "partial_completed" 不在 TaskStatus 枚举内, 构造即抛错)。
        overall_ok = not failed_nodes and saved_to_db and total_imported<=len(symbols) and total_records==len(all_kdata)
        merged_result = TaskResult(
            task_id=task_id,
            status=TaskStatus.COMPLETED if overall_ok else TaskStatus.FAILED,
            result={
                "task_type": "data_import",
                "symbols_count": len(symbols),
                "imported_count": total_imported,
                "total_records": total_records,
                "data_source": task_data.get("data_source"),
                "distributed": True,
                "nodes_used": len(sub_tasks),
                "failed_nodes": len(failed_nodes),
                "saved_to_db": saved_to_db,
                "status": "completed" if overall_ok else "failed",
            },
            error=None if overall_ok else (
                f"failed_nodes={len(failed_nodes)} saved_to_db={saved_to_db}"),
            started_at=datetime.now(),
            completed_at=datetime.now(),
            execution_time=0.0
        )

        logger.info(f"分布式任务完成: {total_imported}/{len(symbols)}只股票, {total_records}条记录, "
                    f"使用{len(sub_tasks)}个节点, 失败{len(failed_nodes)}个, 数据已保存: {saved_to_db}")

        return merged_result

    async def _execute_on_specific_node(self,
                                        node: Dict[str, Any],
                                        task_id: str,
                                        task_type: str,
                                        task_data: Dict[str, Any],
                                        priority: int,
                                        timeout: int) -> TaskResult:
        """在指定节点上执行任务"""
        logger.info(f"节点 {node['node_id']} 执行任务 {task_id}")

        # 构建任务请求
        task_request = TaskRequest(
            task_id=task_id,
            task_type=TaskType(task_type),
            task_data=task_data,
            priority=priority,
            timeout=timeout
        )

        # 发送HTTP请求
        url = f"http://{node['host']}:{node['port']}/api/v1/task/execute"

        try:
            _assert_node_url_safe(url)
            headers = self._headers(node)
        except Exception as e:
            raise RemoteNotAcceptedError(str(e)) from e
        _deadline=time.monotonic()+float(timeout)
        try:
            _status, _body = await self._pinned(
                url, 'POST', headers, task_request.dict(),
                timeout=max(0.1,_deadline-time.monotonic()))
            if _status >= 400:
                raise RuntimeError(f'HTTP {_status}')
            _validate_task_ack(_body, task_id)
            _remain=_deadline-time.monotonic()
            if _remain<=0:
                raise TimeoutError(f"任务 {task_id} 执行超时(单一deadline)")
            task_result = await self._wait_for_task_completion(
                node, task_id, _remain)
            logger.info(f"任务 {task_id} 在节点 {node['node_id']} 上完成")
            return task_result
        except Exception as e:
            # POST 已发出: 节点可能已接单, 结果未知
            raise RemoteResultUnknownError(
                f"node {node['node_id']}: {e}") from e

    async def _execute_on_single_node(self,
                                      task_id: str,
                                      task_type: str,
                                      task_data: Dict[str, Any],
                                      priority: int,
                                      timeout: int) -> TaskResult:
        """在远程节点上执行任务"""
        # 选择最佳节点
        node = await self._select_best_node(capability=task_type)

        if not node:
            raise RemoteNotAcceptedError("没有可用节点")

        logger.info(f"选择节点 {node['node_id']} 执行任务 {task_id}")

        # 构建任务请求
        task_request = TaskRequest(
            task_id=task_id,
            task_type=TaskType(task_type),
            task_data=task_data,
            priority=priority,
            timeout=timeout
        )

        # 发送HTTP请求
        url = f"http://{node['host']}:{node['port']}/api/v1/task/execute"

        try:
            _assert_node_url_safe(url)
            headers = self._headers(node)
        except Exception as e:
            raise RemoteNotAcceptedError(str(e)) from e
        _deadline=time.monotonic()+float(timeout)
        try:
            _status, _body = await self._pinned(
                url, 'POST', headers, task_request.dict(),
                timeout=max(0.1,_deadline-time.monotonic()))
            if _status >= 400:
                raise RuntimeError(f'HTTP {_status}')
            _validate_task_ack(_body, task_id)
            _remain=_deadline-time.monotonic()
            if _remain<=0:
                raise TimeoutError(f"任务 {task_id} 执行超时(单一deadline)")
            task_result = await self._wait_for_task_completion(
                node, task_id, _remain)

            # data_import 单节点路径同样要落库 (旧实现 kdata 直接丢弃
            # 还报 completed); 未落库降级 failed。
            if task_type == "data_import" and isinstance(task_result.result, dict):
                kdata = task_result.result.get("kdata", [])
                task_result.result["saved_to_db"] = self._save_kdata_to_db(
                    kdata, task_data.get("symbols", []))
                _downgrade_if_not_saved(task_result)

            logger.info(f"任务 {task_id} 在节点 {node['node_id']} 上完成: {task_result.status}")
            return task_result

        except Exception as e:
            logger.error(f"HTTP调用失败 (结果未知): {e}")
            raise RemoteResultUnknownError(str(e)) from e

    async def _wait_for_task_completion(self,
                                        node: Dict[str, Any],
                                        task_id: str,
                                        timeout: int) -> TaskResult:
        """等待任务完成"""
        from urllib.parse import quote as _q
        url = f"http://{node['host']}:{node['port']}/api/v1/task/{_q(str(task_id),safe='')}/status"

        start_time = datetime.now()
        poll_interval = 1.0  # 1秒轮询一次

        while (datetime.now() - start_time).total_seconds() < timeout:
            try:
                _status, _body = await self._pinned(
                    url, 'GET', self._headers(node), timeout=10.0)
                if _status >= 400:
                    raise RuntimeError(f'HTTP {_status}')
                from core.strict_json import strict_json_loads as _sj214
                try:
                    result_data = _sj214(_body.decode('utf-8'))
                    if not isinstance(result_data, dict):
                        raise ValueError('任务回执非对象')
                    task_result = TaskResult(**result_data)
                except Exception as _ve:
                    # 矛盾/非法回执直接降级failed,不轮询到超时冒充未知
                    return TaskResult(task_id=task_id, status=TaskStatus.FAILED,
                                      result={'status': 'failed'},
                                      error=f'回执校验失败降级:{_ve}')
                if str(task_result.task_id) != str(task_id):
                    raise RuntimeError(f"任务回执task_id不符: {task_result.task_id}!={task_id}")
                if task_result.status in ["completed", "degraded", "failed", "cancelled", "timeout_unknown"]:
                    _bad = _receipt_contradiction(task_result)
                    if _bad:
                        task_result.status = TaskStatus.FAILED
                        task_result.error = f"回执矛盾降级:{_bad}"
                    return task_result

                await asyncio.sleep(poll_interval)

            except Exception as e:
                logger.warning(f"轮询任务状态失败: {e}")
                await asyncio.sleep(poll_interval)

        # 超时
        raise TimeoutError(f"任务 {task_id} 执行超时")

    async def _execute_locally(self,
                               task_id: str,
                               task_type: str,
                               task_data: Dict[str, Any],
                               timeout: int) -> TaskResult:
        """本地执行任务（fallback模式）"""
        if getattr(self,'_closed',False):
            return TaskResult(task_id=task_id,status=TaskStatus.FAILED,result={'status':'failed'},error='bridge_closed',started_at=datetime.now(),completed_at=datetime.now())
        logger.info(f"本地执行任务: {task_id} (类型: {task_type})")

        # 导入本地执行器
        from distributed_node.task_executor import TaskExecutor

        executor = TaskExecutor()

        try:
            result = await executor.execute_task(
                task_id,
                TaskType(task_type),
                task_data,
                timeout
            )

            # 本地执行时也需要保存数据到主系统数据库
            if task_type == "data_import" and isinstance(result.result, dict):
                kdata = result.result.get("kdata", [])
                result.result["saved_to_db"] = self._save_kdata_to_db(
                    kdata, task_data.get("symbols", []))
                _downgrade_if_not_saved(result)
            if not isinstance(result.result, dict):
                result.result = {'status': str(getattr(result.status, 'value', result.status))}
            result.result['distributed'] = False  # 本地降级标注
            result.result['degraded'] = True
            result.result['degraded_reason'] = 'local_fallback'
            if result.status == TaskStatus.COMPLETED:
                # 外层 completed + 内层 degraded=True 矛盾回执:统一降 degraded,
                # 调用方不得当分布式完整完成消费
                result.result['inner_status'] = result.result.get('status')
                result.result['status'] = 'degraded'
                result.status = TaskStatus.DEGRADED
                result.error = result.error or 'local_fallback_degraded'
                if result.completed_at is None:
                    result.completed_at = datetime.now()

            logger.info(f"本地任务完成(降级披露): {task_id} status={result.status}")
            return result
        except Exception as e:
            logger.error(f"本地执行失败: {e}")
            raise
        finally:
            try:
                _r=executor.stop_scheduler()
                if asyncio.iscoroutine(_r): await _r
            except Exception: pass

    async def _select_best_node(self, capability: str = None) -> Optional[Dict[str, Any]]:
        """选择最佳节点（基于负载和健康状态）"""
        if not self.available_nodes:
            return None

        best_node = None
        best_score = -1

        # 快照迭代: _get_node_health 失败会删 available_nodes,
        # 旧实现迭代中删字典抛 RuntimeError
        for node_id, node in list(self.available_nodes.items()):
            # 获取节点健康状态
            health = await self._get_node_health(node)

            if capability:
                _caps=node.get('capabilities')
                if not _caps or capability not in _caps: continue  # iter178
            if not health or health.status not in ("healthy", "active", "busy"):
                continue
            if any(isinstance(getattr(health,f,None),bool) or not isinstance(getattr(health,f,None),(int,float)) for f in ('cpu_percent','memory_percent','active_tasks')):
                continue
            # 负载硬门(与routes/NodeHealth阈值对齐):满载节点即使自报
            # healthy也不选,防100% cpu/mem节点被路由压垮
            import math as _math_gate
            if not (_math_gate.isfinite(health.cpu_percent)
                    and _math_gate.isfinite(health.memory_percent)) \
                    or health.cpu_percent > 80.0 or health.memory_percent > 90.0 \
                    or health.cpu_percent < 0 or health.memory_percent < 0 \
                    or health.active_tasks < 0:
                continue

            # 计算评分（负载越低越好）
            score = 100.0 - (health.cpu_percent * 0.5 + health.memory_percent * 0.3 +
                             health.active_tasks * 10)

            if score > best_score:
                best_score = score
                best_node = node

        return best_node

    async def _get_node_health(self, node: Dict[str, Any]) -> Optional[NodeHealth]:
        """获取节点健康状态 (同节点并发探测单飞合并)。"""
        node_id = node['node_id']
        _key=f"{len(str(node_id))}:{node_id}@{node.get('host')}:{node.get('port')}"  # iter178
        inflight = self._health_inflight.get(_key)
        if inflight is not None and not inflight.done():
            return await inflight
        task = asyncio.ensure_future(self._probe_node_health(node))
        self._health_inflight[_key] = task
        try:
            return await task
        finally:
            if self._health_inflight.get(_key) is task:
                del self._health_inflight[_key]

    async def _probe_node_health(self, node: Dict[str, Any]) -> Optional[NodeHealth]:
        node_id = node['node_id']

        # 检查缓存（30秒有效期）;键含端点,同id换host不得复用旧健康
        _ck = f"{len(str(node_id))}:{node_id}@{node.get('host')}:{node.get('port')}"  # iter178
        if _ck in self.node_health_cache:
            import time as _time
            if _time.monotonic() - self._health_fetched_at.get(_ck, 0.0) < 30:
                return __import__('copy').deepcopy(self.node_health_cache[_ck])

        # 请求健康状态
        url = f"http://{node['host']}:{node['port']}/api/v1/health"
        # R240-P0: SSRF 校验节点 URL (lan_ok: 允许内网, 拦回环/元数据)
        _assert_node_url_safe(url)

        try:
            _status, _body = await self._pinned(
                url, 'GET', self._headers(node), timeout=5.0,
                max_bytes=1024*1024)
            if _status >= 400:
                raise RuntimeError(f'HTTP {_status}')
            from core.strict_json import strict_json_loads as _sj214
            health_data = _sj214(_body.decode('utf-8'))
            health = NodeHealth(**health_data)
            if str(health.node_id) != str(node_id):
                raise RuntimeError(f"健康回执node_id不符拒绝缓存路由:{health.node_id}!={node_id}")

            # 更新缓存
            self.node_health_cache[_ck] = health
            import time as _time
            self._health_fetched_at[_ck] = _time.monotonic()
            while len(self.node_health_cache) > 512:
                _old = next(iter(self.node_health_cache))
                del self.node_health_cache[_old]; self._health_fetched_at.pop(_old, None)

            return __import__('copy').deepcopy(health)

        except Exception as e:
            logger.warning(f"获取节点健康状态失败 {node_id}: {e}")
            # 从可用节点列表中移除并失效健康缓存,防旧健康复活路由
            _cur=self.available_nodes.get(node_id)
            if _cur and _cur.get('host')==node.get('host') and _cur.get('port')==node.get('port'):
                del self.available_nodes[node_id]
            self.node_health_cache.pop(_ck, None)
            self._health_fetched_at.pop(_ck, None)
            return None

    async def cancel_task(self, task_id: str, node_id: Optional[str] = None) -> Dict[str, Any]:
        """向节点发真取消并以回执为准; 无节点/无回执不报已取消。"""
        nodes = [self.available_nodes[node_id]] if node_id and node_id in self.available_nodes else ([] if node_id else list(self.available_nodes.values()))
        if not nodes:  # 钉IP路径不依赖httpx客户端
            return {"cancelled": False, "status": "unconfirmed", "reason": "no_node_or_client"}
        if getattr(self,'_closed',False):
            return {"cancelled": False, "status": "unconfirmed", "reason": "bridge_closed"}
        last = None; _results=[]
        for node in nodes:
            from urllib.parse import quote as _q
            _url = f"http://{node['host']}:{node['port']}/api/v1/task/{_q(str(task_id),safe='')}/cancel"
            try:
                _assert_node_url_safe(_url)
                _status, _body = await self._pinned(
                    _url, 'POST', self._headers(node), timeout=10.0,
                    max_bytes=1024*1024)
                if _status == 404:
                    last = {"task_id": task_id, "cancelled": False, "status": "not_found", "confirmed": False}
                    _results.append(last); continue
                if _status >= 400:
                    raise RuntimeError(f'HTTP {_status}')
                from core.strict_json import strict_json_loads as _sj214
                data = _sj214(_body.decode('utf-8'))
                if not isinstance(data, dict):
                    last={"task_id": task_id, "cancelled":False,"status":"result_unknown","confirmed":False}
                    _results.append(last); continue
                _d = data.get("data") if isinstance(data.get("data"), dict) else {}
                _tids = {str(v) for v in (data.get('task_id'), _d.get('task_id'))
                         if v is not None}
                if not _tids:
                    last={"task_id": task_id, "cancelled":False,"status":"result_unknown","confirmed":False}
                    _results.append(last); continue
                if _tids != {str(task_id)}:
                    last={"task_id": task_id, "cancelled":False,"status":"task_id_mismatch","confirmed":False}
                    _results.append(last); continue
                from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
                _out = dict(_d) if _d else {}
                _out['task_id'] = task_id
                _claim = _sb(_out.get('cancelled')) if 'cancelled' in _out else False
                _confirmed = _out.get('confirmed') is True
                _st = str(_out.get('status') or 'unknown').strip().lower()
                # 已取消须四重互核:cancelled+confirmed+status=cancelled+外层success;
                # cancelling/confirmed=False 只报未确认,不报已取消
                _outer_ok = _sb(data.get('success')) if 'success' in data else _confirmed
                _out['confirmed'] = bool(_confirmed and _claim and _st == 'cancelled' and _outer_ok)
                _out['cancelled'] = _out['confirmed']
                if _claim and not _out['cancelled']:
                    _out['status'] = _st if _st in ('cancelling', 'cancelled') else 'unconfirmed'
                    if _out['status'] == 'cancelled':
                        _out['status'] = 'unconfirmed'
                else:
                    _out['status'] = _st
                _results.append(_out); last=_out; continue
            except Exception as e:
                last = {"cancelled": False, "status": "unconfirmed", "reason": type(e).__name__}
                _results.append(last)
        # 多节点(split)须逐节点确认:任一未确认/串号不报已取消;
        # not_found节点视为该节点无此任务,不阻断其余已确认取消
        _confirmed=[r for r in _results if r.get('cancelled') is True]
        _blocking=[r for r in _results if r.get('cancelled') is not True and r.get('status')!='not_found']
        if _confirmed and not _blocking:
            return {"cancelled": True, "status": "cancelled", "nodes": _results}
        if _blocking:
            return {"cancelled": False, "status": "partial_unconfirmed" if _confirmed else (_blocking[0].get('status') or 'unconfirmed'), "nodes": _results}
        return last or {"cancelled": False, "status": "unconfirmed", "nodes": _results}

    def _invalidate_health(self, node_id: str):
        # iter178: 键为 len:node_id@host:port,精确匹配防含@串号误清/漏清
        def _match(k):
            try:
                _n,_rest=k.split(':',1); return _rest[:int(_n)]==node_id and _rest[int(_n):int(_n)+1]=='@'
            except Exception:
                return k.split('@')[0]==node_id
        for _k in [k for k in self.node_health_cache if _match(k)]:
            del self.node_health_cache[_k]
            self._health_fetched_at.pop(_k, None)

    def add_node(self, node_id: str, host: str, port: int, **kwargs):
        """添加节点"""
        if self._closed: return False
        if not isinstance(node_id,str) or not node_id.strip() or len(node_id)>128: return False
        if not isinstance(host,str) or not host.strip() or len(host)>255 or any(c in host for c in ' /\\@'): return False
        if isinstance(port,bool) or not isinstance(port,int) or not (1<=port<=65535): return False
        _caps=kwargs.get('capabilities')
        if _caps is not None and (not isinstance(_caps,(list,tuple,set)) or len(_caps)>64 or any(not isinstance(c,str) or len(c)>64 for c in _caps)): return False
        self._invalidate_health(node_id)  # 同id换端点旧健康失效
        if node_id not in self.available_nodes and len(self.available_nodes) >= 1000:
            logger.warning("bridge节点注册表已达上限1000,拒绝新增"); return False
        _extra = {k: v for k, v in kwargs.items() if k in ('api_key','capabilities','node_type')}
        self.available_nodes[node_id] = {
            'node_id': node_id,
            'host': host,
            'port': port,
            **_extra
        }
        logger.info(f"添加节点: {node_id} ({host}:{port})")
        return True

    def remove_node(self, node_id: str):
        """移除节点"""
        self._invalidate_health(node_id)
        if node_id in self.available_nodes:
            del self.available_nodes[node_id]
            logger.info(f"移除节点: {node_id}")

    def has_available_nodes(self) -> bool:
        """是否有可用节点"""
        return not self._closed and len(self.available_nodes) > 0 and HTTP_AVAILABLE

    def get_available_nodes(self) -> List[Dict[str, Any]]:
        """获取可用节点列表(深拷贝,剔除api_key)"""
        import copy as _c
        return [{k: _c.deepcopy(v) for k, v in n.items() if k != 'api_key'}
                for n in self.available_nodes.values()]

    async def close(self):
        """关闭HTTP客户端(终态,工厂重建新实例)"""
        self._closed=True
        if self.http_client:
            await self.http_client.aclose()
            self.http_client=None
            logger.info("HTTP桥接器已关闭")


# 全局实例
_global_bridge: Optional[DistributedHTTPBridge] = None


def get_distributed_bridge() -> DistributedHTTPBridge:
    """获取全局HTTP桥接器实例"""
    global _global_bridge
    if _global_bridge is None or getattr(_global_bridge,'_closed',False):
        _global_bridge = DistributedHTTPBridge()
    return _global_bridge
